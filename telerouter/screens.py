"""Smart display screens (0.23): what telerouter sends a display client about its home screen.

A screen is a speaker device whose client serves the smart display page (client >= 0.12 says hello
`"display": true`). Its settings and home-screen layout are `models.Screen` (config.json, keyed by the device's
`Client.id`). telerouter sends them to the device as one `display` message when it connects, whenever the admin
saves them, and again when a scheduled task shown on it finishes a run:

  {"type": "display", "screen": {...Screen, VNC and camera passwords included...}, "font_family": "<css stack>",
   "tasks": {"<task id>": {"name", "status", "ended", "text", "error", "running"}},
   "calendars": {"<section id>": {"status", "error", "today", "now", "days": [{"date", "items"}], "todo"}},
   "usage": {"<section id>": {"enabled", "accounts": [...] | null, "history": {...} | null}}}

Usage sections (0.45) show the Usage page's data (usage.py): subscription limits, read about every `USAGE_REFRESH_S` while
a screen that shows them is connected, and token history from the database. The device gets percentages, reset times, plan
names and sums only: no account email, machine name, model or session.

Calendar sections (0.30) show the agenda of a Calendula server that is connected under MCP access -> External MCP
servers (gateway.py): telerouter calls its read-only tools (get_context, get_agenda, list_calendars, list_tasks) with
the connection that is already there, every `CAL_REFRESH_S` and when a screen is saved or connects, and sends the
result as plain data. The device never gets the Calendula address or token.

VNC and camera passwords go only to that device over its own authenticated TLS connection (the client keeps them in memory
and never hands them to the page). Everything else here is pure data shaping, no I/O.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import date, timedelta
from typing import TYPE_CHECKING

from .models import FONTS, Config, Screen

if TYPE_CHECKING:
    from .engine import Engine

log = logging.getLogger("telerouter.screens")

SUMMARY_MAX = 6000


def screen_for(cfg: Config, client_id: str) -> Screen:
    """The stored screen of a device, or the defaults (not stored)."""
    return next((s for s in cfg.screens if s.client_id == client_id), None) or Screen(client_id=client_id)


def font_family(sc: Screen) -> str:
    c = sc.clock
    if c.font == "custom":
        return f'"{c.font_name}", system-ui, sans-serif' if c.font_name else FONTS["system"]
    return FONTS.get(c.font) or FONTS["system"]


def task_summary(engine: "Engine", task_id: str) -> dict:
    """The task's newest summary for the screen: the last successful run's answer, plus the latest error."""
    sched = getattr(engine, "scheduler", None)
    t = sched.task(task_id) if sched else None
    if t is None:
        return {"name": "", "status": "missing", "ended": None, "text": "", "error": "this task was removed",
                "running": False}
    runs = list(sched.st(t.id)["runs"])
    ok = next((r for r in reversed(runs) if r.get("status") == "ok"), None)
    last = next((r for r in reversed(runs) if r.get("status") in ("ok", "error")), None)
    out = {"name": t.name, "status": "ok" if ok else (last or {}).get("status", "never"),
           "ended": (ok or {}).get("ended"), "text": ((ok or {}).get("reply") or "").strip()[:SUMMARY_MAX],
           "error": "", "running": t.id in sched.running}
    if last is not None and last.get("status") == "error" and last is not ok:
        out["error"] = str(last.get("error") or "the last run failed")[:300]
        out["error_at"] = last.get("ended")
    return out


def message(engine: "Engine", client_id: str) -> dict:
    sc = screen_for(engine.store.config, client_id)
    tasks = {p.task_id: task_summary(engine, p.task_id) for p in sc.panels if p.kind == "task"}
    cache = _cal_cache(engine)
    cals = {p.id: cache.get(cal_key(p)) or {"status": "loading", "error": "", "days": [], "todo": []}
            for p in sc.panels if p.kind == "calendar"}
    usage = {p.id: usage_view(engine, p) for p in sc.panels if p.kind == "usage"}
    return {"type": "display", "screen": sc.model_dump(), "font_family": font_family(sc), "tasks": tasks,
            "calendars": cals, "usage": usage}


async def push(engine: "Engine", client_id: str) -> bool:
    """Send the screen to its device if it is connected and has a display."""
    conn = engine.clients.get(client_id)
    if conn is None or not getattr(conn, "display", False):
        return False
    await conn.send_json(message(engine, client_id))
    return True


def task_changed(engine: "Engine", task_id: str) -> None:
    """A scheduled task started or finished a run (or changed): refresh the screens that show it."""
    for sc in engine.store.config.screens:
        if any(p.kind == "task" and p.task_id == task_id for p in sc.panels):
            try:
                asyncio.get_running_loop().create_task(push(engine, sc.client_id))
            except RuntimeError:            # no loop (tests that call the scheduler synchronously)
                return


def merge_secrets(new: Screen, old: Screen | None) -> Screen:
    """An empty VNC/camera password keeps the stored one of the same section, while it points at the same server
    (and, for a camera, the same user)."""
    if old is None:
        return new
    prev = {p.id: p for p in old.panels}
    for p in new.panels:
        o = prev.get(p.id)
        if p.password or o is None or o.kind != p.kind:
            continue
        if p.kind == "vnc" and (o.host, o.port) == (p.host, p.port):
            p.password = o.password
        elif p.kind == "rtsp" and _netloc(o.rtsp_url) == _netloc(p.rtsp_url) and o.username == p.username:
            p.password = o.password
    return new


def _netloc(url: str) -> str:
    from urllib.parse import urlsplit
    try:
        return urlsplit(url).netloc.lower()
    except ValueError:
        return ""


def set_size(engine: "Engine", client_id: str, width, height) -> bool:
    """The page reported its size (CSS pixels): kept for the editor's aspect ratio. True if it changed."""
    try:
        w, h = int(width), int(height)
    except (TypeError, ValueError):
        return False
    if not (100 <= w <= 16384 and 100 <= h <= 16384):
        return False
    cfg = engine.store.config
    sc = next((s for s in cfg.screens if s.client_id == client_id), None)
    if sc is None:
        if len(cfg.screens) >= 50:
            return False
        sc = Screen(client_id=client_id)
        cfg.screens.append(sc)
    if (sc.width, sc.height) == (w, h):
        return False
    sc.width, sc.height = w, h
    engine.store.save()
    return True


# -- calendar sections (0.30) ------------------------------------------------------------------------------------
CAL_REFRESH_S = 300          # how often the agenda is read again (changes made in Calendula show within this)
CAL_RETRY_S = 60             # sooner while the server is not connected (e.g. right after telerouter started)
CAL_MAX_ITEMS = 200
CAL_MAX_TODO = 30
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


class CalendarError(Exception):
    pass


def cal_key(p) -> str:
    if p.view == "month":
        return f"{p.mcp_server}|month"
    return f"{p.mcp_server}|{p.days}|{int(p.show_todo)}"


def month_start(today: date) -> date:
    return today - timedelta(days=today.weekday())


def month_range(today: date) -> tuple[date, date, str]:
    """The month grid: from this week's Monday to the last day of the month this week ends in (no weeks of the next
    month: the owner's portrait screen got too crowded with six rows). Returns (first, last, "YYYY-MM")."""
    first = month_start(today)
    sunday = first + timedelta(days=6)
    nxt = (sunday.replace(day=28) + timedelta(days=4)).replace(day=1)
    return first, nxt - timedelta(days=1), sunday.isoformat()[:7]


def _cal_cache(engine: "Engine") -> dict:
    c = getattr(engine, "screen_calendars", None)
    if c is None:
        c = engine.screen_calendars = {}
    return c


def _text(v, n: int) -> str:
    return " ".join(str(v).split())[:n] if isinstance(v, (str, int, float)) and not isinstance(v, bool) else ""


async def _call(engine: "Engine", up, name: str, args: dict) -> dict:
    res = await engine.gateway.call(up, name, args)
    text = " ".join(str(c.get("text") or "") for c in res.get("content") or [] if isinstance(c, dict))
    if res.get("isError"):
        raise CalendarError(text[:200] or f"{name} failed")
    data = res.get("structuredContent")
    if not isinstance(data, dict):
        try:
            data = json.loads(text)
        except ValueError:
            data = None
    if not isinstance(data, dict):
        raise CalendarError(f"{name} did not answer with data (is this a Calendula server?)")
    return data


def _day(v) -> date | None:
    if isinstance(v, str) and DATE_RE.match(v):
        try:
            return date.fromisoformat(v[:10])
        except ValueError:
            return None
    return None


def _hm(v) -> str:
    return v[11:16] if isinstance(v, str) and len(v) >= 16 and v[10] == "T" else ""


def agenda_view(agenda: dict, colors: dict, today: date, days: int, now: str = "", todo: list | None = None,
                first: date | None = None) -> dict:
    """Calendula's get_agenda (+ list_tasks) answer -> what the screen draws: one entry per day from `first` (default
    today), plain fields only."""
    first = first or today
    last = first + timedelta(days=days - 1)
    out: dict[date, list] = {first + timedelta(days=i): [] for i in range(days)}

    def color(it):
        c = colors.get(it.get("calendar"))
        return c if isinstance(c, str) and COLOR_RE.match(c) else ""

    def entry(it, kind, d0=None):
        start = it.get("deadline") if kind == "deadline" else it.get("start")
        e = {"kind": kind, "title": _text(it.get("title"), 200) or "(untitled)", "time": _hm(start),
             "end": _hm(it.get("end")) if kind != "deadline" else "", "calendar": _text(it.get("calendar"), 60),
             "color": color(it), "location": _text(it.get("location"), 100),
             "all_day": bool(it.get("all_day")) or not _hm(start), "done": it.get("done") is True}
        if d0 is not None and _day(start) and _day(start) < d0:     # started on an earlier day: no start time
            e["time"], e["continued"] = "", True
        return e

    n = 0
    for it in agenda.get("events") or []:
        if not isinstance(it, dict) or n >= CAL_MAX_ITEMS:
            continue
        s, e = _day(it.get("start")), _day(it.get("end")) or _day(it.get("start"))
        if s is None:
            continue
        if not _hm(it.get("start")) and e and e > s:                # all-day over several days: on each of them
            d = max(s, first)
            while d <= min(e, last):
                out[d].append(entry(it, "event", d))
                n += 1
                d += timedelta(days=1)
        else:
            d = max(s, first)
            if d <= last:
                out[d].append(entry(it, "event", d))
                n += 1
    placed = set()
    for it in agenda.get("placed_tasks") or []:
        d = _day(it.get("start")) if isinstance(it, dict) else None
        if d is not None and first <= d <= last and n < CAL_MAX_ITEMS:
            out[d].append(entry(it, "task"))
            placed.add((it.get("id"), d))
            n += 1
    for it in agenda.get("deadlines") or []:
        d = _day(it.get("deadline")) if isinstance(it, dict) else None
        if d is not None and first <= d <= last and (it.get("id"), d) not in placed and n < CAL_MAX_ITEMS:
            out[d].append(entry(it, "deadline"))
            n += 1
    view = []
    for d, items in out.items():
        items.sort(key=lambda x: (not x["all_day"], x["time"]))
        view.append({"date": d.isoformat(), "items": items})
    tasks = []
    for it in (todo or [])[:CAL_MAX_TODO]:
        if isinstance(it, dict) and it.get("done") is not True:
            dl = it.get("deadline")
            tasks.append({"title": _text(it.get("title"), 200) or "(untitled)", "color": color(it),
                          "calendar": _text(it.get("calendar"), 60),
                          "deadline": dl[:16] if isinstance(dl, str) and DATE_RE.match(dl) else ""})
    return {"status": "ok", "error": "", "today": today.isoformat(), "now": now[:16] if isinstance(now, str) else "",
            "days": view, "todo": tasks}


async def fetch_calendar(engine: "Engine", server_id: str, days: int, todo: bool, view: str = "agenda") -> dict:
    """Read the agenda through the gateway's existing connection (read-only tools only)."""
    srv = next((s for s in engine.gateway.servers if s.id == server_id), None)
    if srv is None:
        raise CalendarError("this calendar server was removed from External MCP servers")
    up = engine.gateway.ups.get(server_id)
    if not srv.enabled or up is None:
        raise CalendarError(f"{srv.name} is turned off under External MCP servers")
    if up.status != "connected":
        raise CalendarError(f"{srv.name} is not connected" + (f": {up.error}" if up.error else ""))
    tools = {t["name"] for t in up.tools}
    if "get_agenda" not in tools:
        raise CalendarError(f"{srv.name} has no get_agenda tool (is it a Calendula server?)")
    ctx = await _call(engine, up, "get_context", {}) if "get_context" in tools else {}
    today = _day(ctx.get("today")) or date.today()
    first = today
    if view == "month":
        first, end, month = month_range(today)
        days, todo = (end - first).days + 1, False
    agenda = await _call(engine, up, "get_agenda",
                         {"start": first.isoformat(), "end": (first + timedelta(days=days - 1)).isoformat()})
    colors = {}
    if "list_calendars" in tools:
        cals = (await _call(engine, up, "list_calendars", {})).get("calendars") or []
        colors = {c.get("name"): c.get("color") for c in cals if isinstance(c, dict)}
    open_tasks = []
    if todo and "list_tasks" in tools:
        open_tasks = (await _call(engine, up, "list_tasks", {"status": "unplaced", "limit": CAL_MAX_TODO})).get("tasks")
    out = agenda_view(agenda, colors, today, days, ctx.get("now") or "",
                      open_tasks if isinstance(open_tasks, list) else [], first)
    out["server"] = srv.name[:64]
    if view == "month":
        out["month"] = month
    return out


def _cal_sig(v: dict | None) -> str:
    return json.dumps({k: x for k, x in (v or {}).items() if k != "updated"}, sort_keys=True)


async def refresh_calendars(engine: "Engine", client_id: str | None = None) -> None:
    """Read the agendas the screens show (one read per server + range), then push the screens that changed."""
    lock = getattr(engine, "_cal_lock", None)
    if lock is None:
        lock = engine._cal_lock = asyncio.Lock()
    async with lock:
        cache = _cal_cache(engine)
        screens = [s for s in engine.store.config.screens if client_id is None or s.client_id == client_id]
        wanted: dict[str, tuple] = {}
        for sc in screens:
            for p in sc.panels:
                if p.kind == "calendar":
                    wanted[cal_key(p)] = (p.mcp_server, p.days, p.show_todo, p.view)
        changed = set()
        for key, (sid, days, todo, view) in wanted.items():
            old = cache.get(key)
            try:
                new = await fetch_calendar(engine, sid, days, todo, view)
            except CalendarError as e:
                new = dict(old) if old and old.get("status") in ("ok", "stale") else \
                    {"status": "error", "days": [], "todo": []}
                if new["status"] == "ok":
                    new["status"] = "stale"
                new["error"] = str(e)[:300]
            except Exception as e:                       # never let the loop die on an odd answer
                log.exception("calendar section: reading %s failed", sid)
                new = {"status": "error", "error": f"reading the calendar failed ({type(e).__name__})",
                       "days": [], "todo": []}
            new["updated"] = time.time()
            if _cal_sig(new) != _cal_sig(old):
                changed.add(key)
            cache[key] = new
        if client_id is None:                            # forget ranges no screen shows any more
            for key in [k for k in cache if k not in wanted]:
                cache.pop(key, None)
    for sc in screens:
        if client_id is not None or any(p.kind == "calendar" and cal_key(p) in changed for p in sc.panels):
            await push(engine, sc.client_id)


def calendar_soon(engine: "Engine", client_id: str) -> None:
    """A screen was saved or connected: read its calendars now (in the background) if it shows any."""
    sc = screen_for(engine.store.config, client_id)
    if any(p.kind == "calendar" for p in sc.panels):
        try:
            asyncio.get_running_loop().create_task(refresh_calendars(engine, client_id))
        except RuntimeError:
            pass


async def calendar_loop(engine: "Engine") -> None:
    await asyncio.sleep(10)                              # let the gateway connect first
    while True:
        try:
            await refresh_calendars(engine)
        except Exception:
            log.exception("calendar sections: refresh failed")
        cache = _cal_cache(engine)
        bad = any(v.get("status") != "ok" for v in cache.values())
        await asyncio.sleep(CAL_RETRY_S if bad else CAL_REFRESH_S)


# -- usage sections (0.45) ---------------------------------------------------------------------------------------
USAGE_REFRESH_S = 600        # each read of the limits starts both CLIs on the host, so not more often
USAGE_RETRY_S = 60           # while nothing was read because a machine is not connected yet
USAGE_NAMES = {"codex": "Codex", "claude": "Claude Code", "antigravity": "Antigravity"}       # the Usage page's order


def _usage_cache(engine: "Engine") -> dict:
    c = getattr(engine, "screen_usage", None)
    if c is None:
        c = engine.screen_usage = {}
    c.setdefault("accounts", None)
    c.setdefault("history", {})
    return c


def usage_accounts(accounts: list[dict], old: list[dict] | None = None) -> list[dict]:
    """read_limits()' accounts -> one block each for the screen, without email and machine names. When a tool's limits
    could not be read this time, its last known ones stay, marked stale."""
    out = []
    for prov, name in USAGE_NAMES.items():
        mine = [a for a in accounts if a["provider"] == prov]
        good = [a for a in mine if a["windows"]]
        if mine and not good:
            kept = [{**a, "stale": True} for a in old or [] if a["provider"] == prov and a["windows"]]
            out += kept or [{"provider": prov, "name": name, "plan": "", "credits": 0, "windows": [], "stale": False,
                             "error": mine[0]["error"] or "No limits reported."}]
            continue
        for n, a in enumerate(good, 1):
            # a spent week blocks the session too, until the week resets (as on the Usage page)
            week = next((w for w in a["windows"] if w["id"] in ("seven_day", "weekly") and w["used"] >= 100), None)
            windows = []
            for w in a["windows"][:8]:
                v = {k: w[k] for k in ("label", "used", "resets_at", "minutes")}
                w_week = week
                if not w_week and w["kind"] == "session" and w["id"].endswith("-5h"):
                    pair = w["id"][:-3] + "-weekly"
                    w_week = next((x for x in a["windows"] if x["id"] == pair and x["used"] >= 100), None)
                if w_week and w["kind"] == "session":
                    own = (w["resets_at"] or 0) if w["used"] >= 100 else 0
                    v.update(used=100.0, resets_at=max(w_week["resets_at"] or 0, own) or None, minutes=None)
                windows.append(v)
            out.append({"provider": prov, "name": f"{name} {n}" if len(good) > 1 else name, "plan": a["plan"],
                        "credits": a["credits"], "windows": windows, "stale": False, "error": ""})
    return out[:8]


def usage_history(summary: dict, metric: str) -> dict:
    """usage.summary() -> totals per tool and one series each for the chart."""
    win = summary["window"]
    at = {p: i for i, p in enumerate(win["periods"])}
    tools: dict[str, dict] = {}
    for b in summary["buckets"]:
        t = tools.setdefault(b["provider"], {"cost": 0.0, "tokens": 0, "unpriced": False, "series": [0] * len(at)})
        tokens = sum(b["tokens"][:4])                    # thinking is part of the output
        t["cost"] += b["cost"]
        t["tokens"] += tokens
        t["unpriced"] = t["unpriced"] or b["unpriced"] > 0
        if b["period"] in at:
            t["series"][at[b["period"]]] += tokens if metric == "tokens" else b["cost"]
    return {"days": win["days"], "metric": metric, "first": win["periods"][0], "last": win["periods"][-1],
            "tools": [{"provider": p, "name": n, **tools[p]} for p, n in USAGE_NAMES.items() if p in tools]}


def usage_view(engine: "Engine", p) -> dict:
    """What one section shows now, from what was read last (null: not read yet)."""
    if not engine.store.config.usage.enabled:
        return {"enabled": False, "accounts": None, "history": None}
    c = _usage_cache(engine)
    return {"enabled": True, "accounts": c["accounts"] if p.usage_show != "history" else None,
            "history": c["history"].get((p.usage_days, p.usage_metric)) if p.usage_show != "limits" else None}


def _usage_screens(engine: "Engine", client_id: str | None) -> list[Screen]:
    """The connected screens with a usage section."""
    return [s for s in engine.store.config.screens if (client_id is None or s.client_id == client_id)
            and getattr(engine.clients.get(s.client_id), "display", False) and any(p.kind == "usage" for p in s.panels)]


async def refresh_usage(engine: "Engine", client_id: str | None = None) -> None:
    """Read what the connected screens show and push it where it changed: history first, the limits take a while."""
    from .usage import UsageError
    lock = getattr(engine, "_usage_lock", None)
    if lock is None:
        lock = engine._usage_lock = asyncio.Lock()
    async with lock:
        c, sent = _usage_cache(engine), {}

        async def show():
            for sc in _usage_screens(engine, client_id):
                sig = json.dumps(message(engine, sc.client_id)["usage"], sort_keys=True)
                if sent.get(sc.client_id) != sig:
                    sent[sc.client_id] = sig
                    await push(engine, sc.client_id)

        for sc in _usage_screens(engine, client_id):     # what they have now
            sent[sc.client_id] = json.dumps(message(engine, sc.client_id)["usage"], sort_keys=True)
        cfg = engine.store.config.usage
        if not cfg.enabled:
            if c["accounts"] is not None or c["history"]:                # just turned off: say so once
                c.update(accounts=None, history={})
                sent.clear()
            return await show()
        panels = [p for sc in _usage_screens(engine, client_id) for p in sc.panels if p.kind == "usage"]
        wanted = {(p.usage_days, p.usage_metric) for p in panels if p.usage_show != "limits"}
        if client_id is None:                            # forget what no screen shows any more
            c["history"] = {k: v for k, v in c["history"].items() if k in wanted}
        for days in {d for d, _ in wanted}:
            summary = await engine.usage.summary(days, cfg.no_waste.timezone)
            if summary["enabled"]:
                c["history"].update({(d, m): usage_history(summary, m) for d, m in wanted if d == days})
        await show()
        if any(p.usage_show != "history" for p in panels):
            try:
                got = await engine.usage.read_limits(True, automatic=bool(engine.usage.limits))
            except UsageError:                           # turned off meanwhile
                return
            c["accounts"] = usage_accounts(got["accounts"], c["accounts"])
            await show()


async def _refresh_usage_safely(engine: "Engine", client_id: str | None = None) -> None:
    try:
        await refresh_usage(engine, client_id)
    except Exception:
        log.exception("usage sections: refresh failed")


def usage_soon(engine: "Engine", client_id: str | None = None) -> None:
    """A screen was saved or connected, or usage tracking was switched: refresh in the background."""
    if _usage_screens(engine, client_id):
        engine._spawn(_refresh_usage_safely(engine, client_id))


async def usage_loop(engine: "Engine") -> None:
    await asyncio.sleep(20)                              # let the machines connect first
    while True:
        await _refresh_usage_safely(engine)
        waiting = (engine.store.config.usage.enabled and not engine.usage.limits and _usage_screens(engine, None)
                   and any(h["conn"] is None or h["conn"].is_closed() for h in engine.usage.hosts().values()))
        await asyncio.sleep(USAGE_RETRY_S if waiting else USAGE_REFRESH_S)
