"""No waste tasks: spend what is left of a weekly subscription limit on tasks the owner parked for it.

From a chosen weekday and time until the week resets, the next parked tasks start every so often while more than
the share the owner wants to keep is left. Each quota has its own rule: their weeks reset at different
times. A continuous task does not wait for the interval: its next run starts when the last one ended and a place is
free. The tasks are `ScheduledTask`s with `schedule: "nowaste"`; the scheduler runs them and keeps their history,
this module only decides when. Nothing starts without a limit read in the last minute. A run that is going on is not
stopped when the share is reached: that would leave half-finished work.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
import time
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from .models import NoWasteRule, ScheduledTask

if TYPE_CHECKING:
    from .engine import Engine

log = logging.getLogger("telerouter.nowaste")

AG_GROUPS = {"antigravity": "gemini", "antigravity_3p": "other"}
PROVIDERS = ("claude", "codex", *AG_GROUPS)
TICK_S = 30
FRESH_S = 60                 # a round starts only on limits this new
KNOWN_S = 3600               # outside a round: read again after this long
RETRY_S = 600                # after a round that could not start
SESSION_MIN = 10             # % of the short session window that must be left, so the owner is not locked out
WEEK_S = 7 * 86400
GAP_S = 300                  # continuous: at least this between two starts, for runs that find nothing to do
PAUSE_MAX_S = 7200           # continuous: failed runs in a row wait RETRY_S, then twice as long each time, up to this


def quota_key(group: str, account: str) -> str:
    return hashlib.sha256(f"{group}:{account}".encode()).hexdigest()


def quota_group(kind, model):
    if kind == "antigravity":
        name = model.lower().rsplit("/", 1)[-1]
        if name.startswith("gemini"):
            return "antigravity"
        if name.startswith(("claude", "gpt")):
            return "antigravity_3p"
        return None
    return kind if kind in ("claude", "codex") else None


def quota_windows(prov, windows):
    if prov in AG_GROUPS:
        windows = [w for w in windows if w.get("group") == AG_GROUPS[prov]
                   and (prov != "antigravity_3p" or w["id"].startswith("3p-"))]
        week = next((w for w in windows if w["kind"] == "weekly"), None)
    else:
        week = next((w for w in windows if w["id"] in ("seven_day", "weekly")), None)
    return week, next((w for w in windows if w["kind"] == "session"), None)


def period_start(resets: float, rule: NoWasteRule, tz: str) -> float:
    """The last start day and time before the week resets."""
    zone = ZoneInfo(tz)
    end = dt.datetime.fromtimestamp(resets, zone)
    h, m = map(int, rule.time.split(":"))
    for back in range(8):
        d = end.date() - dt.timedelta(days=back)
        at = dt.datetime(d.year, d.month, d.day, h, m, tzinfo=zone).timestamp()
        if d.weekday() == rule.day and at < resets:
            return at
    raise AssertionError("a week has every weekday")


def remaining_pct(used: float) -> float:
    """Remaining quota percent, rounded so IEEE-754 noise (e.g. 100 - (1 - 0.55) * 100) stays exact."""
    return round(100.0 - used, 6)


def day_keep_for(rule: NoWasteRule, weekday: int) -> int:
    """Minimum % of the week to leave on `weekday` (0 = Monday)."""
    return max(rule.keep, rule.day_keep.get(weekday, rule.keep))


def effective_keep(rule: NoWasteRule, now: float, tz: str) -> int:
    """Minimum % of the week to leave right now, in `tz`."""
    return day_keep_for(rule, dt.datetime.fromtimestamp(now, ZoneInfo(tz)).weekday())


def next_resume(resets: float, now: float, left: float, rule: NoWasteRule, tz: str) -> tuple[float, int] | None:
    """Next local midnight before `resets` whose daily keep is below `left`, or None."""
    if not rule.day_keep:
        return None
    zone = ZoneInfo(tz)
    cur = dt.datetime.fromtimestamp(now, zone).date()
    for offset in range(1, 8):
        d = cur + dt.timedelta(days=offset)
        ts = dt.datetime(d.year, d.month, d.day, 0, 0, tzinfo=zone).timestamp()
        if ts >= resets:
            break
        k = day_keep_for(rule, d.weekday())
        if k < left:
            return ts, k
    return None


class NoWaste:
    def __init__(self, engine: "Engine"):
        self.engine = engine
        self.again: dict[tuple, float] = {}            # account -> do not look before
        self.lock = asyncio.Lock()
        self._now = time.time

    @property
    def cfg(self):
        return self.engine.store.config.usage.no_waste

    def changed(self) -> None:
        """The rules or tasks changed: look at them on the next tick."""
        self.again.clear()

    async def loop(self) -> None:
        while True:
            await asyncio.sleep(TICK_S)
            if self.engine.store.config.usage.enabled:
                try:
                    await self.tick()
                except Exception:
                    log.exception("no waste tick failed")

    # -- accounts -----------------------------------------------------------------------------------------
    def queue(self, t: ScheduledTask) -> str | None:
        m = self.engine.store.machine(t.machine_id)
        if t.schedule != "nowaste" or not m:
            return None
        return quota_group(m.agent_kind, t.model)

    def _source(self, t: ScheduledTask, prov: str) -> str | None:
        m = self.engine.store.machine(t.machine_id)
        return f"{m.username}@{m.host}:{m.port}" if m and m.enabled and self.queue(t) == prov else None

    def accounts(self, prov: str) -> dict[tuple, dict]:
        """The no waste tasks per subscription: one account signed in on two machines has one week."""
        probe = "antigravity" if prov in AG_GROUPS else prov
        limits, out = self.engine.usage.limits, {}
        for t in self.engine.store.config.tasks:
            if t.schedule != "nowaste" or not (source := self._source(t, prov)):
                continue
            email = (limits.get((source, probe)) or {}).get("email", "").lower()
            a = out.setdefault((prov, email or source), {"sources": [], "tasks": []})
            a["tasks"].append(t)
            if source not in a["sources"]:
                a["sources"].append(source)
        return out

    def _runs(self, t: ScheduledTask) -> list[dict]:
        return [r for r in self.engine.scheduler.st(t.id)["runs"] if r.get("trigger") == "nowaste"]

    def _last(self, t: ScheduledTask) -> float:
        return max((r["started"] for r in self._runs(t)), default=0.0)

    def _again_at(self, t: ScheduledTask) -> float:
        """When a continuous task may start again."""
        runs, failed = self._runs(t), 0
        for r in reversed(runs):
            if r["status"] != "error":
                break
            failed += 1
        if failed:
            return (runs[-1]["ended"] or runs[-1]["started"]) + min(RETRY_S * 2 ** (failed - 1), PAUSE_MAX_S)
        return self._last(t) + GAP_S if runs else 0.0

    def look(self, prov: str, account: dict, now: float) -> dict:
        """What the last reading says: {"state", "left", "session_left", "start", "resets", "next", "read", "running",
        "keep", "resume", "resume_keep"}."""
        usage, rule = self.engine.usage, getattr(self.cfg, prov)
        running = [t for t in account["tasks"] if t.id in self.engine.scheduler.running]
        out = {"state": "unknown", "left": None, "session_left": None, "start": None, "resets": None, "next": None,
               "read": 0.0, "running": [t.name for t in running], "keep": rule.keep, "resume": None, "resume_keep": None}
        probe = "antigravity" if prov in AG_GROUPS else prov
        for source in account["sources"]:
            info, read = usage.limits.get((source, probe)), usage.read_at.get((source, probe), 0.0)
            if not info or info["error"] or read <= out["read"]:
                continue
            week, session = quota_windows(prov, info["windows"])
            if not week:
                out.update(state="no_week", read=read, left=None, resets=None, session_left=None)
                continue
            if prov in AG_GROUPS and not session:
                out.update(read=read, state="unknown", left=None, resets=None, session_left=None)
                continue
            out.update(read=read, left=remaining_pct(week["used"]), state="unknown",
                       session_left=remaining_pct(session["used"]) if session else None,
                       resets=week["resets_at"] / 1000 if week["resets_at"] else None)
        if out["left"] is None:
            return out
        if out["resets"] is None:                      # an unused week has not begun: nothing to lose yet
            return out | {"state": "not_begun"}
        if out["resets"] <= now:                       # this reading is of the week before
            return out
        out["start"] = period_start(out["resets"], rule, self.cfg.timezone)
        out["keep"] = effective_keep(rule, max(now, out["start"]), self.cfg.timezone)
        last = max((self._last(t) for t in account["tasks"] if t.repeat != "continuous"), default=0.0)
        out["next"] = max(out["start"], last + rule.every_minutes * 60)
        if not rule.enabled:
            out["state"] = "off"
        elif now < out["start"]:
            out["state"] = "waiting"
        elif out["left"] <= out["keep"]:
            nxt = next_resume(out["resets"], now, out["left"], rule, self.cfg.timezone)
            if nxt:
                if not self._due(account["tasks"], out["resets"]) and not running:
                    out["state"] = "done"
                else:
                    out["state"] = "day_reached"
                    out["resume"], out["resume_keep"] = nxt
            else:
                out["state"] = "reached"
        elif out["session_left"] is not None and out["session_left"] < SESSION_MIN:
            out["state"] = "session"
        elif not self._due(account["tasks"], out["resets"]) and not running:
            out["state"] = "done"
        else:
            out["state"] = "active"
        return out

    def _due(self, tasks: list[ScheduledTask], resets: float) -> list[ScheduledTask]:
        """Tasks that may start now, in saved queue order."""
        e, out = self.engine, []
        for t in tasks:
            if t.week_limit_pct and (group := self.queue(t)):
                source = self._source(t, group)
                probe = "antigravity" if group in AG_GROUPS else group
                info = e.usage.limits.get((source, probe)) or {}
                key = quota_key(group, info.get("email", "").lower() or source)
                ledger = e.scheduler.st(t.id).get("budgets", {}).get(key, {})
                if ledger.get("reset") == resets and ledger.get("week", 0) >= t.week_limit_pct:
                    continue
            rt = e.machine_rts.get(t.machine_id)
            if (t.enabled and t.id not in e.scheduler.running and rt and rt.state == "ready"
                    and not (t.repeat == "week" and self._last(t) >= resets - WEEK_S)):
                out.append(t)
        return out

    def _picks(self, account: dict, s: dict, rule: NoWasteRule, now: float) -> list[ScheduledTask]:
        """What to start now: up to `count` tasks when a round is due, continuous ones at any time, in free places."""
        if s["start"] is None or now < s["start"]:
            return []
        free, turns, out = rule.concurrent - len(s["running"]), rule.count if now >= s["next"] else 0, []
        for t in self._due(account["tasks"], s["resets"]):
            if len(out) >= free:
                break
            if t.repeat == "continuous":
                if now < self._again_at(t):
                    continue
            elif turns:
                turns -= 1
            else:
                continue
            out.append(t)
        return out

    # -- rounds -------------------------------------------------------------------------------------------
    async def tick(self, now: float | None = None) -> None:
        async with self.lock:
            for prov in PROVIDERS:
                if getattr(self.cfg, prov).enabled:
                    for key, account in self.accounts(prov).items():
                        if any(t.enabled for t in account["tasks"]):
                            await self._round(prov, key, account, now)

    async def _round(self, prov: str, key: tuple, account: dict, fixed_now: float | None) -> None:
        now = self._now() if fixed_now is None else fixed_now
        if self.again.get(key, 0) > now:
            return
        rule = getattr(self.cfg, prov)
        s = self.look(prov, account, now)
        picks = self._picks(account, s, rule, now)
        if now - s["read"] > (FRESH_S if picks else KNOWN_S) or (s["resets"] or now + 1) <= now:
            await self.engine.usage.read_limits(True)
            if fixed_now is None:
                now = self._now()
            # rules and tasks may have changed meanwhile (that takes up to 90 s): use the current ones
            ids, rule = {t.id for t in account["tasks"]}, getattr(self.cfg, prov)
            account = account | {"tasks": [t for t in self.engine.store.config.tasks if t.id in ids
                                           and t.schedule == "nowaste" and self._source(t, prov) in account["sources"]]}
            s = self.look(prov, account, now)
            picks = self._picks(account, s, rule, now)
            if now - s["read"] > FRESH_S:              # the machine did not answer: never start blind
                self.again[key] = now + RETRY_S
                return
        if not rule.enabled:                           # turned off while the limits were read
            return
        if s["state"] != "active":
            wait = KNOWN_S if s["state"] in ("waiting", "reached", "day_reached") else RETRY_S
            until = None
            if s["state"] == "waiting":
                until = s["start"]
            elif s["state"] == "day_reached":
                until = s["resume"]
            elif s["resets"] and s["resets"] > now:
                until = s["resets"]
            self.again[key] = min(now + wait, until) if until else now + wait
            return
        for t in picks:
            log.info("no waste: %s has %.0f%% of the week left (keep %d%%), starting %s", prov, s["left"], s["keep"], t.name)
            if t.repeat == "once":
                t.enabled = False
                self.engine.store.save()
            else:
                # Rotate within this account only. Keep other queues and clock tasks in place.
                tasks = self.engine.store.config.tasks
                ids = {x.id for x in account["tasks"] if x.enabled}
                slots = [i for i, x in enumerate(tasks) if x.id in ids]
                if slots and tasks[slots[-1]] is not t:
                    rest = [tasks[i] for i in slots if tasks[i] is not t]
                    for i, x in zip(slots, [*rest, t]):
                        tasks[i] = x
                    self.engine.store.save()
            self.engine.scheduler.run_now(t, "nowaste")

    # -- UI -----------------------------------------------------------------------------------------------
    def info(self) -> dict:
        now, hosts = self._now(), self.engine.usage.hosts()
        return {"rules": self.cfg.model_dump(), "session_min": SESSION_MIN, "accounts": [
            {"provider": prov, "continuous": any(t.enabled and t.repeat == "continuous" for t in a["tasks"]),
             "rounds": any(t.enabled and t.repeat != "continuous" for t in a["tasks"]),
             "machines": [hosts[s]["label"] for s in a["sources"] if s in hosts],
             "tasks_on": sum(t.enabled for t in a["tasks"]), **self.look(prov, a, now)}
            for prov in PROVIDERS for a in self.accounts(prov).values()]}
