"""No waste tasks: spend what is left of a weekly subscription limit on tasks the owner parked for it.

From a chosen weekday and time until the week resets, the next parked tasks start every so often while more than
the share the owner wants to keep is left. Optional per-day reserves (`day_keep`) hold back more quota on earlier
weekdays and stay active through that weekday even if a reset occurs. Session usage stops at `session_keep` %
unless inside the configured full-session burn (sleep) time frame. When panic mode is enabled and normal pace
cannot reach today's reserve or the weekly end goal in time, No Waste drops the interval wait, raises model effort
to medium or high (never above high), and scales parallel sessions — including multiple concurrent `new_session`
runs of persistent tasks — using measured average per-run usage and duration. Nothing starts without a limit read
in the last minute.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
import math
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
SESSION_MIN = 10             # default % of the short session window left outside burn hours
WEEK_S = 7 * 86400
GAP_S = 300                  # continuous / rapid no-op minimum gap between starts
PAUSE_MAX_S = 7200           # failed waves in a row wait RETRY_S, then twice as long each time, up to this
DEFAULT_EST_PCT = 5.0        # assumed weekly % per run before any run is measured
MIN_EST_PCT = 0.5            # floor so tiny/zero-delta tasks cannot request unbounded parallelism
DEFAULT_DUR_S = 15 * 60.0    # assumed run duration (15 min) before any ok run completes
MIN_DUR_S = 60.0             # floor for run duration (1 min)
PANIC_BUFFER = 0.85          # aim to finish within 85% of remaining time before a deadline
MEASURE_WINDOW_S = 600       # minimum post-run measurement window (extended to cover normal interval)
RAPID_RUN_S = 60.0           # completed runs shorter than this respect GAP_S even in panic mode
WAVE_S = 60.0                # failures within 60 s count as one failure wave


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


def _hhmm_mins(hhmm: str) -> int:
    h, m = map(int, hhmm.split(":"))
    return h * 60 + m


def in_burn_window(now: float, rule: NoWasteRule, tz: str) -> bool:
    """True when `now` in `tz` is inside the full-session burn (sleep) window."""
    if not rule.session_burn:
        return False
    start_m, end_m = _hhmm_mins(rule.session_burn_start), _hhmm_mins(rule.session_burn_end)
    if start_m == end_m:
        return False
    local = dt.datetime.fromtimestamp(now, ZoneInfo(tz))
    cur_m = local.hour * 60 + local.minute
    return (start_m <= cur_m < end_m) if start_m < end_m else (cur_m >= start_m or cur_m < end_m)


def effective_session_keep(rule: NoWasteRule, now: float, tz: str) -> int:
    """Minimum % of the 5-hour session window to leave right now (0 during the sleep burn window)."""
    return 0 if in_burn_window(now, rule, tz) else rule.session_keep


def next_burn_start(now: float, rule: NoWasteRule, tz: str) -> float | None:
    """Next timestamp > `now` when the sleep burn window begins, or None if disabled / already active."""
    if not rule.session_burn or in_burn_window(now, rule, tz):
        return None
    if rule.session_burn_start == rule.session_burn_end:
        return None
    zone = ZoneInfo(tz)
    local = dt.datetime.fromtimestamp(now, zone)
    h, m = map(int, rule.session_burn_start.split(":"))
    for offset in (0, 1):
        d = local.date() + dt.timedelta(days=offset)
        ts = dt.datetime(d.year, d.month, d.day, h, m, tzinfo=zone).timestamp()
        if ts > now:
            return ts
    return None


def _day_start_ts(d: dt.date, rule: NoWasteRule, zone: ZoneInfo, use_rule_time: bool) -> float:
    if use_rule_time and d.weekday() == rule.day:
        h, m = map(int, rule.time.split(":"))
        return dt.datetime(d.year, d.month, d.day, h, m, tzinfo=zone).timestamp()
    return dt.datetime(d.year, d.month, d.day, 0, 0, tzinfo=zone).timestamp()


def day_goal_active(now: float, rule: NoWasteRule, tz: str) -> bool:
    """True when today has an explicit `day_keep` entry and (on the start weekday) `rule.time` has passed."""
    zone = ZoneInfo(tz)
    local = dt.datetime.fromtimestamp(now, zone)
    wd = local.weekday()
    if wd not in rule.day_keep:
        return False
    return now >= _day_start_ts(local.date(), rule, zone, use_rule_time=True)


def next_active_start(now: float, start: float | None, resets: float | None, rule: NoWasteRule, tz: str) -> float | None:
    """Earliest timestamp > `now` when the schedule or an explicit daily goal (< 100%) becomes active."""
    best = start if start is not None and start > now else None
    if rule.day_keep:
        zone = ZoneInfo(tz)
        cur = dt.datetime.fromtimestamp(now, zone).date()
        for offset in range(8):
            d = cur + dt.timedelta(days=offset)
            wd = d.weekday()
            if wd not in rule.day_keep or day_keep_for(rule, wd) >= 100:
                continue
            ts = _day_start_ts(d, rule, zone, use_rule_time=True)
            if ts <= now:
                continue
            if resets is not None and ts >= resets:
                break
            if best is None or ts < best:
                best = ts
            break
    return best


def next_resume(resets: float | None, now: float, left: float, rule: NoWasteRule, tz: str,
                start: float | None = None) -> tuple[float, int] | None:
    """Next active day before `resets` whose daily keep is below `left`, or None."""
    if not rule.day_keep:
        return None
    if start is None and resets is not None:
        start = period_start(resets, rule, tz)
    zone = ZoneInfo(tz)
    cur = dt.datetime.fromtimestamp(now, zone).date()
    start_date = dt.datetime.fromtimestamp(start, zone).date() if start is not None else None
    for offset in range(1, 8):
        d = cur + dt.timedelta(days=offset)
        midnight = dt.datetime(d.year, d.month, d.day, 0, 0, tzinfo=zone).timestamp()
        if resets is not None and midnight >= resets:
            break
        starts_today = start is not None and start_date == d and start > now
        in_period = (start is not None and midnight >= start) or starts_today
        if not in_period and d.weekday() not in rule.day_keep:
            continue
        if d.weekday() in rule.day_keep:
            ts = midnight if (start is not None and midnight >= start) else _day_start_ts(d, rule, zone, use_rule_time=True)
        elif starts_today:
            ts = start
        else:
            ts = midnight
        if resets is not None and ts >= resets:
            break
        k = day_keep_for(rule, d.weekday())
        if k < left:
            return ts, k
    return None


def goal_deadline(now: float, resets: float | None, rule: NoWasteRule, tz: str) -> float:
    """Deadline for the active goal: local midnight when today has an explicit `day_keep`, else `resets`."""
    zone = ZoneInfo(tz)
    local = dt.datetime.fromtimestamp(now, zone)
    next_day = local.date() + dt.timedelta(days=1)
    midnight = dt.datetime(next_day.year, next_day.month, next_day.day, 0, 0, tzinfo=zone).timestamp()
    if local.weekday() in rule.day_keep:
        return min(midnight, resets) if resets is not None else midnight
    return resets if resets is not None else midnight


def panic_plan(surplus: float, time_left_s: float, est_pct: float, dur_s: float,
               rule: NoWasteRule, has_continuous: bool, *,
               normal_slots: int | None = None, next_wait_s: float = 0.0,
               is_reset_deadline: bool = False) -> tuple[bool, int, int, str]:
    """Return `(panicking, target_concurrent, runs_needed, effort)` for spending `surplus` % within `time_left_s`.
    Panic effort is strictly `'medium'` or `'high'` (never higher than `'high'`), or `''` when not panicking."""
    if not rule.panic or surplus <= 0 or time_left_s <= 0:
        return False, rule.concurrent, 0, ""
    est_pct = max(MIN_EST_PCT, float(est_pct))
    dur_s = max(MIN_DUR_S, float(dur_s))
    # Don't burst new sessions right before a weekly reset if most of their execution would spill into the new week.
    if is_reset_deadline and time_left_s < dur_s * 0.5:
        return False, rule.concurrent, 0, ""
    runs_needed_f = surplus / est_pct
    runs_needed = max(1, math.ceil(runs_needed_f))
    eff_s = time_left_s * PANIC_BUFFER
    if normal_slots is None:
        normal_slots = rule.concurrent if has_continuous else min(rule.count, rule.concurrent)
    normal_cycle = max(dur_s, GAP_S) if has_continuous else max(dur_s, rule.every_minutes * 60.0)
    avail_normal_s = eff_s if has_continuous else max(0.0, eff_s - max(0.0, next_wait_s))
    if normal_slots <= 0 or (not has_continuous and next_wait_s > 0 and avail_normal_s < dur_s):
        normal_capacity = 0
    else:
        normal_runs_per_slot = 1 + int((avail_normal_s - dur_s) // normal_cycle) if avail_normal_s >= dur_s else 1
        normal_capacity = normal_runs_per_slot * normal_slots
    if runs_needed_f <= normal_capacity:
        return False, rule.concurrent, runs_needed, ""
    panic_runs_per_slot = max(1, int(eff_s // dur_s))
    needed_slots = math.ceil(runs_needed_f / panic_runs_per_slot)
    target = max(1, min(needed_slots, runs_needed, rule.panic_max))
    effort = "high" if needed_slots >= 2 else "medium"
    return True, target, runs_needed, effort


class NoWaste:
    def __init__(self, engine: "Engine"):
        self.engine = engine
        self.again: dict[tuple, float] = {}            # account -> do not look before
        self.lock = asyncio.Lock()
        self._now = time.time
        self._batches: dict[str, dict] = {}            # canonical qkey -> in-flight or ready measurement batch
        self._run_qkey: dict[str, str] = {}            # run_id -> canonical qkey
        self._mixed_samples: dict[str, list[float]] = {}   # canonical qkey -> fallback per-run samples from mixed batches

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

    def task_model(self, t: ScheduledTask) -> str:
        if t.model:
            return t.model
        group = self.queue(t)
        return getattr(self.cfg, group).model if group else ""

    def effective_model(self, t: ScheduledTask) -> str:
        """Resolved model name matching what Budget stores in its ledger (`task -> queue -> machine`)."""
        m = self.engine.store.machine(t.machine_id)
        return self.task_model(t) or (m.new_session_model if m else "")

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

    def _qkey(self, prov: str, account: dict) -> str:
        probe = "antigravity" if prov in AG_GROUPS else prov
        limits = self.engine.usage.limits
        for source in account["sources"]:
            email = (limits.get((source, probe)) or {}).get("email", "").lower()
            if email:
                return quota_key(prov, email)
        return quota_key(prov, account["sources"][0] if account["sources"] else "")

    def _runs(self, t: ScheduledTask) -> list[dict]:
        return [r for r in self.engine.scheduler.st(t.id)["runs"] if r.get("trigger") == "nowaste"]

    def _last(self, t: ScheduledTask) -> float:
        return max((r["started"] for r in self._runs(t)), default=0.0)

    def _is_retryable_failure(self, r: dict) -> bool:
        st = r.get("status")
        if st == "error":
            return r.get("error") != "stopped"
        if st == "budget":
            err = (r.get("error") or "").lower()
            return any(w in err for w in ("unavailable", "disabled", "changed"))
        return False

    def _error_backoff_until(self, t: ScheduledTask) -> float:
        """Backoff timestamp after consecutive failure waves (collapsing correlated parallel failures within 60 s)."""
        runs = self._runs(t)
        waves: list[float] = []
        for r in reversed(runs):
            if r.get("status") in ("running", "stopped"):
                continue
            if not self._is_retryable_failure(r):
                break
            ts = float(r.get("ended") or r.get("started") or 0.0)
            if not waves or abs(waves[-1] - ts) > WAVE_S:
                waves.append(ts)
        if not waves:
            return 0.0
        return waves[0] + min(RETRY_S * 2 ** (len(waves) - 1), PAUSE_MAX_S)

    def _rapid_cooldown_until(self, t: ScheduledTask) -> float:
        """Prevent rapid no-op runs (< 60 s) from spinning tightly even during panic."""
        for r in reversed(self._runs(t)):
            if r.get("status") == "ok" and r.get("ended") and r.get("started"):
                if r["ended"] - r["started"] < RAPID_RUN_S:
                    return r["ended"] + GAP_S
                return 0.0
        return 0.0

    def _again_at(self, t: ScheduledTask) -> float:
        """When a continuous task may start again in normal (non-panic) mode."""
        err_until = self._error_backoff_until(t)
        if err_until:
            return err_until
        runs = self._runs(t)
        return self._last(t) + GAP_S if runs else 0.0

    # -- usage & duration estimation ---------------------------------------------------------------------
    def on_run_done(self, t: ScheduledTask, run: dict) -> None:
        """Called by Scheduler when a nowaste run finishes: finalize batch tracking for usage measurement."""
        qkey = self._run_qkey.pop(run.get("id", ""), None)
        if qkey is None:
            return
        batch = self._batches.get(qkey)
        if not batch:
            return
        batch["active"].discard(run.get("id", ""))
        if run.get("status") != "ok":
            batch["all_ok"] = False
        batch["ended"] = max(batch["ended"], run.get("ended") or self._now())
        if not batch["active"]:
            if batch["all_ok"] and batch["runs"]:
                batch["ready"] = True
            else:
                self._batches.pop(qkey, None)

    def _track_started(self, prov: str, account: dict, t: ScheduledTask, run: dict, s: dict) -> None:
        if s["left"] is None:
            return
        qkey = self._qkey(prov, account)
        batch = self._batches.get(qkey)
        if batch and batch.get("ready"):
            self._batches.pop(qkey, None)
            batch = None
        model = self.effective_model(t)
        if not batch:
            batch = {"start_used": round(100.0 - s["left"], 6), "resets": s["resets"],
                     "runs": [], "active": set(), "task_id": t.id, "model": model,
                     "mixed": False, "all_ok": True, "ended": 0.0, "ready": False}
            self._batches[qkey] = batch
        elif batch["task_id"] != t.id or batch["model"] != model:
            batch["mixed"] = True
        rid = run["id"]
        batch["runs"].append(rid)
        batch["active"].add(rid)
        self._run_qkey[rid] = qkey

    def _settle_batch(self, prov: str, account: dict, rule: NoWasteRule, s: dict, now: float) -> None:
        qkey = self._qkey(prov, account)
        batch = self._batches.get(qkey)
        if not batch or not batch.get("ready"):
            return
        if s["left"] is None or now - s["read"] > FRESH_S:
            return
        # Never attribute a reading captured BEFORE the batch actually finished.
        if s["read"] < batch["ended"]:
            return
        self._batches.pop(qkey, None)
        max_window = max(MEASURE_WINDOW_S, rule.every_minutes * 60 + 600)
        if now - batch["ended"] > max_window:
            return
        if batch["resets"] is not None and s["resets"] != batch["resets"]:
            return
        if batch["resets"] is None and s["resets"] is not None and 100.0 - s["left"] < batch["start_used"]:
            return
        n = len(batch["runs"])
        total_delta = round(100.0 - s["left"] - batch["start_used"], 6)
        if n <= 0 or not 0 <= total_delta <= 100:
            return
        per_run = round(min(50.0, total_delta / n), 4)
        if batch["mixed"]:
            if per_run > 0:
                ms = self._mixed_samples.setdefault(qkey, [])
                ms.append(per_run)
                del ms[:-20]
            return
        st = self.engine.scheduler.st(batch["task_id"])
        entry = st.setdefault("nw_usage", {}).setdefault(qkey, {})
        if entry.get("model") != batch["model"]:
            entry.update(model=batch["model"], samples=[])
        samples = entry.setdefault("samples", [])
        samples.append(per_run)
        del samples[:-20]
        self.engine.scheduler._save()

    def _task_estimate(self, t: ScheduledTask, qkey: str) -> tuple[float, float, bool]:
        """Return `(avg_weekly_pct_per_run, avg_duration_s, measured)` for `t` on `qkey`."""
        st = self.engine.scheduler.st(t.id)
        model = self.effective_model(t)
        raw_model = self.task_model(t)
        samples: list[float] = []
        b_ledger = st.get("budgets", {}).get(qkey, {})
        if b_ledger.get("model") in (model, raw_model) and b_ledger.get("history"):
            samples.extend(min(50.0, float(x)) for x in b_ledger["history"] if isinstance(x, (int, float)) and x >= 0)
        nw_ledger = st.get("nw_usage", {}).get(qkey, {})
        if nw_ledger.get("model") in (model, raw_model) and nw_ledger.get("samples"):
            samples.extend(min(50.0, float(x)) for x in nw_ledger["samples"] if isinstance(x, (int, float)) and x >= 0)
        if samples and any(x > 0 for x in samples):
            est_pct = max(MIN_EST_PCT, min(50.0, sum(samples) / len(samples)))
            measured = True
        else:
            est_pct, measured = DEFAULT_EST_PCT, False
        durs = [r["ended"] - r["started"] for r in st["runs"]
                if r.get("trigger") == "nowaste" and r.get("status") == "ok"
                and r.get("ended") and r["ended"] > r["started"]
                and (not r.get("model") or r.get("model") in (model, raw_model))]
        dur_s = max(MIN_DUR_S, min(t.timeout_minutes * 60.0, sum(durs) / len(durs))) if durs else DEFAULT_DUR_S
        return est_pct, dur_s, measured

    def _queue_estimate(self, prov: str, account: dict, runnable: list[ScheduledTask]) -> tuple[float, float, bool]:
        """Average `(est_pct, dur_s, measured)` across currently runnable tasks (falling back to mixed queue samples)."""
        qkey = self._qkey(prov, account)
        if not runnable:
            return DEFAULT_EST_PCT, DEFAULT_DUR_S, False
        ests = [self._task_estimate(t, qkey) for t in runnable]
        measured = [e for e in ests if e[2]]
        if measured:
            est_pct = sum(e[0] for e in measured) / len(measured)
            has_meas = True
        elif self._mixed_samples.get(qkey):
            ms = self._mixed_samples[qkey]
            est_pct = max(MIN_EST_PCT, min(50.0, sum(ms) / len(ms)))
            has_meas = True
        else:
            est_pct = sum(e[0] for e in ests) / len(ests)
            has_meas = False
        dur_s = sum(e[1] for e in ests) / len(ests)
        return est_pct, dur_s, has_meas

    def _runnable_tasks(self, account: dict, resets: float | None, now: float) -> list[ScheduledTask]:
        due = self._due(account["tasks"], resets, now)
        due_ids = {t.id for t in due}
        running = [t for t in account["tasks"]
                   if t.id not in due_ids and self.engine.scheduler.running_count(t.id) > 0]
        return due + running

    def _compute_panic(self, prov: str, account: dict, rule: NoWasteRule, now: float,
                       left: float, keep: int, resets: float | None, next_round: float | None,
                       running_total: int) -> dict:
        runnable = self._runnable_tasks(account, resets, now)
        est_pct, dur_s, measured = self._queue_estimate(prov, account, runnable)
        has_cont = bool(runnable) and any(t.repeat == "continuous" for t in runnable)
        normal_slots = min(rule.concurrent if has_cont else min(rule.count, rule.concurrent), len(runnable))
        next_wait_s = max(0.0, (next_round or now) - now)
        day_dl = goal_deadline(now, resets, rule, self.cfg.timezone)
        day_surplus = max(0.0, left - keep)
        is_day_reset = resets is not None and day_dl == resets
        p_day, slots_day, runs_day, eff_day = panic_plan(
            day_surplus, day_dl - now, est_pct, dur_s, rule, has_cont,
            normal_slots=normal_slots, next_wait_s=next_wait_s, is_reset_deadline=is_day_reset)
        panicking, slots, runs, effort, deadline = p_day, slots_day, runs_day, eff_day, day_dl
        if resets is not None and resets > day_dl:
            week_surplus = max(0.0, left - rule.keep)
            if week_surplus > day_surplus:
                p_wk, slots_wk, runs_wk, eff_wk = panic_plan(
                    week_surplus, resets - now, est_pct, dur_s, rule, has_cont,
                    normal_slots=normal_slots, next_wait_s=next_wait_s, is_reset_deadline=True)
                if p_wk:
                    panicking = True
                    if not p_day or slots_wk > slots_day:
                        deadline, runs = resets, runs_wk
                    slots = max(slots, slots_wk)
                    effort = "high" if "high" in (effort, eff_wk) else "medium"
        if panicking:
            # Never exceed today's remaining permissible spend (accounting for runs already in flight).
            rem_day = day_surplus - running_total * est_pct
            extra_today = math.ceil(rem_day / est_pct) if rem_day > 0 else 0
            if running_total == 0 and day_surplus > 0:
                extra_today = max(1, extra_today)
            slots = min(slots, running_total + extra_today, rule.panic_max)
            if slots <= 0:
                panicking, effort = False, ""
        return {"active": panicking, "slots": slots, "effort": effort, "est_pct": round(est_pct, 1),
                "est_minutes": max(1, round(dur_s / 60)), "measured": measured,
                "runs_needed": runs, "deadline": deadline if panicking else None}

    def look(self, prov: str, account: dict, now: float) -> dict:
        """What the last reading says: state, quota, schedule window, active reserves, resume targets, and panic plan."""
        usage, rule = self.engine.usage, getattr(self.cfg, prov)
        running_names: list[str] = []
        for t in account["tasks"]:
            rc = self.engine.scheduler.running_count(t.id)
            if rc:
                running_names.extend([t.name] * rc)
        sess_keep = effective_session_keep(rule, now, self.cfg.timezone)
        sess_burning = in_burn_window(now, rule, self.cfg.timezone)
        idle_panic = {"active": False, "slots": rule.concurrent, "effort": "", "est_pct": DEFAULT_EST_PCT,
                      "est_minutes": round(DEFAULT_DUR_S / 60), "measured": False, "runs_needed": 0, "deadline": None}
        out = {"state": "unknown", "left": None, "session_left": None, "session_keep": sess_keep,
               "session_burning": sess_burning, "session_resets": None, "session_resume": None,
               "start": None, "resets": None, "next": None, "read": 0.0, "running": running_names,
               "keep": rule.keep, "resume": None, "resume_keep": None, "panic": idle_panic}
        probe = "antigravity" if prov in AG_GROUPS else prov
        for source in account["sources"]:
            info, read = usage.limits.get((source, probe)), usage.read_at.get((source, probe), 0.0)
            if not info or info["error"] or read <= out["read"]:
                continue
            week, session = quota_windows(prov, info["windows"])
            if not week:
                out.update(state="no_week", read=read, left=None, resets=None, session_left=None, session_resets=None)
                continue
            if prov in AG_GROUPS and not session:
                out.update(read=read, state="unknown", left=None, resets=None, session_left=None, session_resets=None)
                continue
            out.update(read=read, left=remaining_pct(week["used"]), state="unknown",
                       session_left=remaining_pct(session["used"]) if session else None,
                       session_resets=session["resets_at"] / 1000 if session and session.get("resets_at") else None,
                       resets=week["resets_at"] / 1000 if week["resets_at"] else None)
        if out["left"] is None:
            return out
        day_active = day_goal_active(now, rule, self.cfg.timezone)
        if out["resets"] is None:                      # an unused week has not begun unless today has a daily goal
            if not (rule.enabled and day_active):
                return out | {"state": "not_begun"}
            p_start = None
        else:
            if out["resets"] <= now:                   # this reading is of the week before
                return out
            p_start = period_start(out["resets"], rule, self.cfg.timezone)
        in_window = (p_start is not None and now >= p_start) or day_active
        zone = ZoneInfo(self.cfg.timezone)
        if in_window:
            active_start = p_start if (p_start is not None and now >= p_start) else _day_start_ts(
                dt.datetime.fromtimestamp(now, zone).date(), rule, zone, use_rule_time=True)
            out["start"] = active_start
            out["keep"] = effective_keep(rule, now, self.cfg.timezone)
        else:
            nxt_start = next_active_start(now, p_start, out["resets"], rule, self.cfg.timezone)
            out["start"] = nxt_start if nxt_start is not None else p_start
            out["keep"] = effective_keep(rule, out["start"], self.cfg.timezone) if out["start"] else rule.keep
        last = max((self._last(t) for t in account["tasks"] if t.repeat != "continuous"), default=0.0)
        out["next"] = max(out["start"], last + rule.every_minutes * 60) if out["start"] is not None else None
        if not rule.enabled:
            out["state"] = "off"
        elif not in_window:
            out["state"] = "waiting"
        elif out["left"] <= out["keep"]:
            nxt = next_resume(out["resets"], now, out["left"], rule, self.cfg.timezone, start=p_start)
            if nxt:
                if not self._due(account["tasks"], out["resets"], now) and not running_names:
                    out["state"] = "done"
                else:
                    out["state"] = "day_reached"
                    out["resume"], out["resume_keep"] = nxt
            else:
                out["state"] = "reached"
        elif out["session_left"] is not None and out["session_left"] <= out["session_keep"]:
            out["state"] = "session"
            cands = []
            if out["session_resets"] and out["session_resets"] > now:
                cands.append(out["session_resets"])
            if out["session_left"] > 0:
                burn_at = next_burn_start(now, rule, self.cfg.timezone)
                if burn_at:
                    cands.append(burn_at)
            out["session_resume"] = min(cands) if cands else None
        elif not self._due(account["tasks"], out["resets"], now) and not running_names:
            out["state"] = "done"
        else:
            out["state"] = "active"
            out["panic"] = self._compute_panic(prov, account, rule, now, out["left"], out["keep"],
                                               out["resets"], out["next"], len(running_names))
        return out

    def _task_budget_room(self, t: ScheduledTask, resets: float | None, planned_copies: int, est_pct: float) -> bool:
        if not t.week_limit_pct or resets is None:
            return True
        group = self.queue(t)
        if not group:
            return True
        source = self._source(t, group)
        probe = "antigravity" if group in AG_GROUPS else group
        info = self.engine.usage.limits.get((source, probe)) or {}
        key = quota_key(group, info.get("email", "").lower() or source)
        ledger = self.engine.scheduler.st(t.id).get("budgets", {}).get(key, {})
        spent = ledger.get("week", 0) if ledger.get("reset") == resets else 0
        if planned_copies == 0:
            return spent < t.week_limit_pct
        return spent + planned_copies * est_pct < t.week_limit_pct

    def _week_already_ran(self, t: ScheduledTask, resets: float | None, now: float) -> bool:
        if t.repeat != "week":
            return False
        if resets is not None:
            return self._last(t) >= resets - WEEK_S
        # When resets_at is None (fresh unstarted week), allow at most one run in this unstarted week.
        runs = self._runs(t)
        if not runs:
            return False
        last_run = max(runs, key=lambda r: r.get("started", 0.0))
        return last_run.get("nw_reset", False) is None and (now - last_run.get("started", 0.0)) < WEEK_S

    def _due(self, tasks: list[ScheduledTask], resets: float | None, now: float | None = None) -> list[ScheduledTask]:
        """Tasks that may start a first active run now, in saved queue order."""
        e, out = self.engine, []
        now_ts = self._now() if now is None else now
        for t in tasks:
            if not self._task_budget_room(t, resets, 0, 0):
                continue
            rt = e.machine_rts.get(t.machine_id)
            if (t.enabled and e.scheduler.running_count(t.id) == 0 and rt and rt.state == "ready"
                    and not self._week_already_ran(t, resets, now_ts)):
                out.append(t)
        return out

    def _picks(self, prov: str, account: dict, s: dict, rule: NoWasteRule, now: float) -> list[ScheduledTask]:
        """What to start now: normal cadence when on pace, or scaled parallel sessions (incl. duplicated persistent
        `new_session` tasks) when panicking."""
        if s["start"] is None or now < s["start"]:
            return []
        running_total = len(s["running"])
        panic = s["panic"]
        if not panic["active"]:
            free = rule.concurrent - running_total
            if free <= 0:
                return []
            turns, out = rule.count if (s["next"] is not None and now >= s["next"]) else 0, []
            for t in self._due(account["tasks"], s["resets"], now):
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
        # Panic mode: fill up to `panic["slots"]` immediately, starting distinct tasks first then duplicating
        # persistent `new_session` tasks without per-run budgets in queue order.
        free = panic["slots"] - running_total
        if free <= 0:
            return []
        out: list[ScheduledTask] = []
        for t in self._due(account["tasks"], s["resets"], now):
            if len(out) >= free:
                break
            if now < self._error_backoff_until(t) or now < self._rapid_cooldown_until(t):
                continue
            out.append(t)
        if len(out) < free:
            qkey = self._qkey(prov, account)
            pool = [t for t in account["tasks"]
                    if t.enabled and t.target == "new_session" and t.repeat in ("always", "continuous")
                    and not t.run_limit_pct
                    and (rt := self.engine.machine_rts.get(t.machine_id)) and rt.state == "ready"
                    and now >= self._error_backoff_until(t) and now >= self._rapid_cooldown_until(t)]
            planned = {t.id: self.engine.scheduler.running_count(t.id) + sum(1 for x in out if x.id == t.id)
                       for t in pool}
            ests = {t.id: self._task_estimate(t, qkey)[0] for t in pool}
            while len(out) < free and pool:
                added = False
                for t in pool:
                    if len(out) >= free:
                        break
                    if not self._task_budget_room(t, s["resets"], planned[t.id], ests[t.id]):
                        continue
                    out.append(t)
                    planned[t.id] += 1
                    added = True
                if not added:
                    break
        return out

    # -- rounds -------------------------------------------------------------------------------------------
    async def tick(self, now: float | None = None) -> None:
        async with self.lock:
            now_check = self._now() if now is None else now
            # Cold-start merge: if any eligible enabled subscription has uncached limits, read once BEFORE grouping
            # so two machines signed into the same account merge into one subscription before anything starts.
            refreshed = False
            for prov in PROVIDERS:
                if not getattr(self.cfg, prov).enabled:
                    continue
                probe = "antigravity" if prov in AG_GROUPS else prov
                for key, account in self.accounts(prov).items():
                    if not any(t.enabled for t in account["tasks"]) or self.again.get(key, 0) > now_check:
                        continue
                    if any((src, probe) not in self.engine.usage.limits for src in account["sources"]):
                        await self.engine.usage.read_limits(True)
                        refreshed = True
                        break
                if refreshed:
                    break
            for prov in PROVIDERS:
                if getattr(self.cfg, prov).enabled:
                    for key, account in self.accounts(prov).items():
                        if any(t.enabled for t in account["tasks"]):
                            await self._round(prov, key, account, now, already_refreshed=refreshed)

    async def _round(self, prov: str, key: tuple, account: dict, fixed_now: float | None,
                     already_refreshed: bool = False) -> None:
        now = self._now() if fixed_now is None else fixed_now
        if self.again.get(key, 0) > now:
            return
        rule = getattr(self.cfg, prov)
        s = self.look(prov, account, now)
        picks = self._picks(prov, account, s, rule, now)
        expired = s["resets"] is not None and s["resets"] <= now
        stale = now - s["read"] > (FRESH_S if picks else KNOWN_S)
        if not already_refreshed and (stale or expired or (s["resets"] is None and s["state"] == "unknown")):
            await self.engine.usage.read_limits(True)
            if fixed_now is None:
                now = self._now()
            # Re-resolve merged subscription & current rules/tasks after the potentially slow read.
            rule = getattr(self.cfg, prov)
            merged = self.accounts(prov)
            account = merged.get(key) or next(
                (a for a in merged.values() if any(src in a["sources"] for src in account["sources"])),
                account)
            s = self.look(prov, account, now)
            if now - s["read"] > FRESH_S:              # the machine did not answer: never start blind
                self.again[key] = now + RETRY_S
                return
            self._settle_batch(prov, account, rule, s, now)
            s = self.look(prov, account, now)
            picks = self._picks(prov, account, s, rule, now)
        else:
            if already_refreshed and now - s["read"] > FRESH_S:
                self.again[key] = now + RETRY_S
                return
            self._settle_batch(prov, account, rule, s, now)
            s = self.look(prov, account, now)
            picks = self._picks(prov, account, s, rule, now)
        if not rule.enabled:                           # turned off while the limits were read
            return
        if s["state"] != "active":
            wait = KNOWN_S if s["state"] in ("waiting", "reached", "day_reached") else RETRY_S
            until = None
            if s["state"] == "waiting":
                until = s["start"]
            elif s["state"] == "day_reached":
                until = s["resume"]
            elif s["state"] == "session":
                until = s["session_resume"]
            if s["resets"] and s["resets"] > now:
                until = min(until, s["resets"]) if until else s["resets"]
            self.again[key] = min(now + wait, until) if until else now + wait
            return
        panic = s["panic"]
        rotated: set[str] = set()
        for t in picks:
            allow_parallel = panic["active"] and t.target == "new_session" and t.repeat in ("always", "continuous")
            effort = panic["effort"] if panic["active"] else ""
            log.info("no waste: %s has %.0f%% of the week left (keep %d%%%s), starting %s",
                     prov, s["left"], s["keep"],
                     f", panic {panic['slots']}x {effort}" if panic["active"] else "", t.name)
            if t.repeat == "once":
                t.enabled = False
                self.engine.store.save()
            elif t.id not in rotated:
                rotated.add(t.id)
                # Rotate within this account only. Keep other queues and clock tasks in place.
                tasks = self.engine.store.config.tasks
                ids = {x.id for x in account["tasks"] if x.enabled}
                slots = [i for i, x in enumerate(tasks) if x.id in ids]
                if slots and tasks[slots[-1]] is not t:
                    rest = [tasks[i] for i in slots if tasks[i] is not t]
                    for i, x in zip(slots, [*rest, t]):
                        tasks[i] = x
                    self.engine.store.save()
            run = self.engine.scheduler.run_now(t, "nowaste", allow_parallel=allow_parallel,
                                                effort=effort, nw_reset=s["resets"])
            self._track_started(prov, account, t, run, s)

    # -- UI -----------------------------------------------------------------------------------------------
    def info(self) -> dict:
        now, hosts = self._now(), self.engine.usage.hosts()
        machines = self.engine.store.config.machines
        machine_ids = {p: [m.id for m in machines if m.enabled
                           and m.agent_kind == ("antigravity" if p in AG_GROUPS else p)] for p in PROVIDERS}
        return {"rules": self.cfg.model_dump(), "session_min": SESSION_MIN, "machine_ids": machine_ids, "accounts": [
            {"provider": prov, "continuous": any(t.enabled and t.repeat == "continuous" for t in a["tasks"]),
             "rounds": any(t.enabled and t.repeat != "continuous" for t in a["tasks"]),
             "machines": [hosts[s]["label"] for s in a["sources"] if s in hosts],
             "tasks_on": sum(t.enabled for t in a["tasks"]), **self.look(prov, a, now)}
            for prov in PROVIDERS for a in self.accounts(prov).values()]}
