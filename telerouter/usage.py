"""Usage: what Claude Code, Codex and Antigravity used on the machines telerouter reaches over SSH, and what is left
of the subscription limits.

* History: usage_scan.py runs on each host and sends the token counts of changed session files. They are kept in
  /data/usage.db (0600), so they outlive the session files (Claude Code deletes its own after 30 days). A message is
  stored under its own id: reading a file again, or finding it in a resumed session, never counts it twice.
* Limits: each CLI reports its account's limits without running a model (Claude Code's `get_usage` control request,
  Codex's `account/rateLimits/read`, Antigravity's `agy usage --json`). Read when someone looks at them, and by
  nowaste.py while no waste tasks are on.
* Off until the owner turns it on, because it reads files on other hosts and fetches a public price table.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import asyncssh

from .agents.runtime import _paths
from .agents.ssh import q
from .usage_prices import Prices, own_rate, price

if TYPE_CHECKING:
    from .engine import Engine

log = logging.getLogger("telerouter.usage")

KEEP_DAYS = 92
WINDOWS = (1, 7, 30, 90)
SCAN_EVERY = 900
SCAN_FRESH = 30              # an automatic refresh (opening the page) reuses a scan this recent
SCAN_BATCH = 40_000          # records per run; a bigger first scan takes several
SCAN_ROUNDS = 100
SCAN_TIMEOUT = 180
LIMITS_FRESH = 300
LIMITS_MIN = 10
PROBE_TIMEOUT = 45
MAX_LINE = 4 << 20
PROVIDERS = ("claude", "codex", "antigravity")
SPEEDS = ("standard", "fast", "ultrafast")
HOUR = 3_600_000
WEEK_MINS = 7 * 24 * 60

SCANNER = (Path(__file__).with_name("usage_scan.py")).read_text()

SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    provider TEXT NOT NULL, key TEXT NOT NULL, source TEXT NOT NULL, ts INTEGER NOT NULL, model TEXT NOT NULL,
    session TEXT NOT NULL, input INTEGER NOT NULL, cache_read INTEGER NOT NULL, cache_write INTEGER NOT NULL,
    cache_write_1h INTEGER NOT NULL, output INTEGER NOT NULL, reasoning INTEGER NOT NULL, cost REAL,
    speed TEXT NOT NULL, PRIMARY KEY (provider, key)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS records_ts ON records(ts);
CREATE TABLE IF NOT EXISTS files (
    source TEXT NOT NULL, path TEXT NOT NULL, size INTEGER NOT NULL, mtime INTEGER NOT NULL, done INTEGER NOT NULL,
    PRIMARY KEY (source, path)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS sources (id TEXT PRIMARY KEY, label TEXT NOT NULL, scanned REAL NOT NULL);
"""

# copies of one message: the largest count of each kind is the finished one
UPSERT = """INSERT INTO records VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(provider, key) DO UPDATE SET source=excluded.source, input=max(input, excluded.input),
 cache_read=max(cache_read, excluded.cache_read), cache_write=max(cache_write, excluded.cache_write),
 cache_write_1h=max(cache_write_1h, excluded.cache_write_1h), output=max(output, excluded.output),
 reasoning=max(reasoning, excluded.reasoning), cost=coalesce(excluded.cost, cost)"""


class UsageError(Exception):
    pass


def _row(source: str, provider: str, r) -> tuple | None:
    """A scanned record, checked: it comes from another host."""
    if not isinstance(r, list) or len(r) != 12:
        return None
    key, ts, model, session, *counts, cost, speed = r
    if not all(isinstance(x, str) for x in (key, model, session)) or not key or not model:
        return None
    if len(key) > 512 or len(model) > 120 or len(session) > 256 or speed not in SPEEDS:
        return None
    if any(type(x) is not int or not 0 <= x < 1 << 50 for x in [ts, *counts]):
        return None
    if cost is not None and (type(cost) not in (int, float) or not 0 <= cost < 1e9):
        return None
    return (provider, key, source, ts, model, session, *counts, cost, speed)


class UsageDb:
    def __init__(self, path: Path):
        self.path = path
        new = not path.exists()
        self._lock = threading.Lock()
        self.db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        if new:
            os.chmod(path, 0o600)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self.db.close()

    def files(self, source: str) -> dict[str, list[int]]:
        with self._lock:
            return {p: [s, m, o] for p, s, m, o in
                    self.db.execute("SELECT path, size, mtime, done FROM files WHERE source=?", (source,))}

    def add(self, source: str, files: list[dict]) -> int:
        n = 0
        with self._lock:
            self.db.execute("BEGIN")
            try:
                for f in files:
                    path, marks = f.get("f"), [f.get(k) for k in ("s", "m", "o")]
                    if (f.get("p") not in PROVIDERS or not isinstance(path, str) or len(path) > 4096
                            or any(type(x) is not int or not 0 <= x < 1 << 60 for x in marks)
                            or not isinstance(f.get("r"), list)):
                        continue
                    rows = [x for r in f["r"] if (x := _row(source, f["p"], r))]
                    self.db.executemany(UPSERT, rows)
                    self.db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?)", (source, path, *marks))
                    n += len(rows)
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
        return n

    def scanned(self, source: str, label: str, before_ms: int) -> None:
        with self._lock:
            self.db.execute("INSERT OR REPLACE INTO sources VALUES (?,?,?)", (source, label, time.time()))
            self.db.execute("DELETE FROM records WHERE ts<?", (before_ms,))
            self.db.execute("DELETE FROM files WHERE mtime<?", (before_ms,))

    def sources(self) -> dict[str, tuple[str, float]]:
        with self._lock:
            return {i: (label, at) for i, label, at in self.db.execute("SELECT id, label, scanned FROM sources")}

    def models(self) -> list[str]:
        with self._lock:
            return [m for (m,) in self.db.execute("SELECT DISTINCT model FROM records ORDER BY model")]

    def rows(self, since: int, until: int) -> list[tuple]:
        with self._lock:
            return self.db.execute(
                "SELECT provider, source, ts, model, session, input, cache_read, cache_write, cache_write_1h, output,"
                " reasoning, cost, speed FROM records WHERE ts>=? AND ts<?", (since, until)).fetchall()


def window(days: int, tz: ZoneInfo, now: float) -> dict:
    """The past 24 hours in 24 rolling hours, or whole calendar days in the viewer's time zone."""
    if days == 1:
        until = int(now // 60) * 60_000
        since = until - 24 * HOUR
        return {"days": 1, "resolution": "hour", "since": since, "until": until,
                "periods": [since + i * HOUR for i in range(24)]}
    today = dt.datetime.fromtimestamp(now, tz).date()
    first = today - dt.timedelta(days=days - 1)
    start = int(dt.datetime.combine(first, dt.time(), tz).timestamp() * 1000)
    return {"days": days, "resolution": "day", "since": start, "until": int(now * 1000) + 1,
            "periods": [(first + dt.timedelta(days=i)).isoformat() for i in range(days)]}


def aggregate(rows: list[tuple], win: dict, tz: ZoneInfo, rate_for, aliases: dict[str, str]) -> tuple[list, list]:
    buckets: dict[tuple, dict] = {}
    sessions: dict[tuple, set] = {}
    days: dict[int, str] = {}
    for prov, source, ts, model, session, inp, read, write, hour1, out, reasoning, reported, speed in rows:
        if win["resolution"] == "hour":
            period = win["since"] + (ts - win["since"]) // HOUR * HOUR
        else:
            quarter = ts // 900_000                    # every UTC offset is a multiple of 15 minutes
            period = days.get(quarter)
            if period is None:
                period = days[quarter] = dt.datetime.fromtimestamp(quarter * 900, tz).date().isoformat()
        model = aliases.get(model, model)
        b = buckets.get((period, source, prov, model))
        if b is None:
            b = buckets[(period, source, prov, model)] = {
                "period": period, "source": source, "provider": prov, "model": model, "tokens": [0] * 5, "cost": 0.0,
                "parts": [0.0] * 4, "fast": 0.0, "ultrafast": 0.0, "premium": 0.0, "savings": 0.0, "records": 0,
                "unpriced": 0, "unpriced_tokens": 0}
        for i, v in enumerate((inp, read, write, out, reasoning)):
            b["tokens"][i] += v
        b["records"] += 1
        if session:
            sessions.setdefault((source, prov), set()).add(session)
        rate, own = rate_for(model)
        p = price(rate, (inp, read, write, hour1, out), speed, None if own else reported)
        if p is None:
            b["unpriced"] += 1
            b["unpriced_tokens"] += inp + read + write + out
            continue
        b["cost"] += p[0]
        for i, v in enumerate(p[1] or ()):
            b["parts"][i] += v
        if speed != "standard":
            b[speed] += p[0]
        b["premium"] += p[2]
        b["savings"] += p[3]
    return list(buckets.values()), [{"source": s, "provider": p, "count": len(v)} for (s, p), v in sessions.items()]


# -- subscription limits ------------------------------------------------------------------------------------
def _pct(v) -> float | None:
    return max(0.0, min(100.0, float(v))) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _iso_ms(v) -> int | None:
    try:
        return int(dt.datetime.fromisoformat(v).timestamp() * 1000) if isinstance(v, str) else None
    except (ValueError, OverflowError):
        return None


def _epoch_ms(v) -> int | None:
    return int(v * 1000) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v < 1e11 else None


def _window(wid, kind, label, used, resets, mins) -> dict:
    return {"id": wid, "kind": kind, "label": label[:60], "used": used, "resets_at": resets, "minutes": mins}


def _text(v, n=200) -> str:
    return v[:n] if isinstance(v, str) else ""


def claude_limits(init: dict, usage: dict) -> dict:
    acc = init.get("account") if isinstance(init.get("account"), dict) else {}
    plan = _text(acc.get("subscriptionType"), 60) or _text(usage.get("subscription_type"), 60).title()
    out = {"provider": "claude", "email": _text(acc.get("email")), "plan": plan.removeprefix("Claude "),
           "windows": [], "credits": 0, "credits_expire": None, "error": ""}
    if usage.get("rate_limits_available") is False:
        return out | {"error": "This account has no subscription limits."}
    r = usage.get("rate_limits")
    if not isinstance(r, dict):
        return out | {"error": "Could not read limits."}
    for wid, kind, label, mins in (("five_hour", "session", "Session", 300), ("seven_day", "weekly", "Weekly", WEEK_MINS)):
        w = r.get(wid)
        if isinstance(w, dict) and (used := _pct(w.get("utilization"))) is not None:
            out["windows"].append(_window(wid, kind, label, used, _iso_ms(w.get("resets_at")), mins))
    for w in r["model_scoped"][:10] if isinstance(r.get("model_scoped"), list) else []:
        if isinstance(w, dict) and (name := _text(w.get("display_name"), 60)) and (
                used := _pct(w.get("utilization"))) is not None:
            out["windows"].append(_window("scoped:" + name, "weekly", name, used, _iso_ms(w.get("resets_at")), WEEK_MINS))
    extra = r.get("extra_usage")
    if isinstance(extra, dict) and extra.get("is_enabled") is True:
        limit, spent = extra.get("monthly_limit"), extra.get("used_credits")
        used = _pct(spent / limit * 100) if (isinstance(limit, (int, float)) and limit > 0
                                             and isinstance(spent, (int, float))) else _pct(extra.get("utilization"))
        if used is not None:
            out["windows"].append(_window("monthly_spend", "monthly", "Monthly spend", used, None, None))
    return out if out["windows"] else out | {"error": "No limits reported."}


def codex_limits(account: dict, limits: dict) -> dict:
    acc = account.get("account") if isinstance(account.get("account"), dict) else {}
    by_id = limits.get("rateLimitsByLimitId")
    r = (by_id.get("codex") if isinstance(by_id, dict) else None) or limits.get("rateLimits")
    r = r if isinstance(r, dict) else {}
    plan = _text(r.get("planType"), 40) or _text(acc.get("planType"), 40)
    out = {"provider": "codex", "email": _text(acc.get("email")), "plan": "ChatGPT " + plan.title() if plan else "",
           "windows": [], "credits": 0, "credits_expire": None, "error": ""}
    monthly = plan in ("free", "go")
    if r.get("limitId") in (None, "", "codex"):
        for wid, fallback in (("primary", 43200 if monthly else 300), ("secondary", WEEK_MINS)):
            w = r.get(wid)
            if not isinstance(w, dict) or (used := _pct(w.get("usedPercent"))) is None:
                continue
            mins = w.get("windowDurationMins")
            mins = mins if type(mins) is int and 0 < mins < 10**6 else fallback
            kind = "monthly" if mins >= 43200 else "weekly" if mins >= WEEK_MINS else "session"
            out["windows"].append(_window(kind, kind, kind.title(), used, _epoch_ms(w.get("resetsAt")), mins))
        w = r.get("individualLimit")
        if isinstance(w, dict) and (left := _pct(w.get("remainingPercent"))) is not None:
            out["windows"].append(_window("individual", "monthly", "Monthly credit limit", 100 - left,
                                          _epoch_ms(w.get("resetsAt")), None))
    credits = limits.get("rateLimitResetCredits")
    if isinstance(credits, dict) and type(credits.get("availableCount")) is int:
        out["credits"] = max(0, credits["availableCount"])
        ends = [e for c in credits.get("credits") or [] if isinstance(c, dict) and c.get("status") == "available"
                and (e := _epoch_ms(c.get("expiresAt")))]
        out["credits_expire"] = min(ends, default=None)
    return out if out["windows"] else out | {"error": "No limits reported."}


def is_gemini_model(model: str) -> bool:
    return model.strip().lower().rsplit("/", 1)[-1].startswith("gemini")


def _ag_group_kind(group_name: str, bucket_id: str) -> str:
    return "gemini" if bucket_id.lower().startswith("gemini") or "gemini" in group_name.lower() else "other"


def antigravity_limits(data: dict) -> dict:
    out = {"provider": "antigravity", "email": "", "plan": "",
           "windows": [], "credits": 0, "credits_expire": None, "error": ""}
    if not isinstance(data, dict) or data.get("status") != "SUCCESS":
        return out | {"error": "Could not read limits."}
    cmd = data.get("command")
    cdata = cmd.get("data") if isinstance(cmd, dict) else None
    groups = cdata.get("groups") if isinstance(cdata, dict) else None
    if not isinstance(groups, list):
        return out | {"error": "No limits reported."}
    for g in groups[:10]:
        if not isinstance(g, dict):
            continue
        gname = _text(g.get("name"), 60)
        short_g = "Gemini" if "gemini" in gname.lower() else ("Claude & GPT" if "claude" in gname.lower() else gname)
        buckets = g.get("buckets")
        if not isinstance(buckets, list):
            continue
        for b in buckets[:10]:
            if not isinstance(b, dict):
                continue
            rem = b.get("remaining_fraction")
            if not isinstance(rem, (int, float)) or isinstance(rem, bool):
                continue
            used = _pct((1.0 - float(rem)) * 100.0)
            if used is None:
                continue
            win_kind = _text(b.get("window"), 20).lower()
            bid = _text(b.get("id"), 60) or f"{short_g}:{win_kind}"
            if win_kind in ("5h", "five_hour", "session"):
                kind, mins, wlabel = "session", 300, "Session"
            elif win_kind in ("weekly", "7d", "seven_day"):
                kind, mins, wlabel = "weekly", WEEK_MINS, "Weekly"
            else:
                kind, mins, wlabel = "monthly", None, _text(b.get("name"), 40) or win_kind.title() or "Limit"
            label = f"{short_g} {wlabel}" if short_g else wlabel
            w = _window(bid, kind, label, used, _iso_ms(b.get("reset_time")), mins)
            w["group"] = _ag_group_kind(gname, bid)
            w["short_label"] = wlabel
            out["windows"].append(w)
    return out if out["windows"] else out | {"error": "No limits reported."}


def filter_antigravity_account(a: dict, gemini_only: bool) -> dict:
    if a.get("provider") != "antigravity" or not gemini_only:
        return a
    wins = [{**w, "label": w.get("short_label") or w["label"]} for w in a["windows"] if w.get("group") == "gemini"]
    if a["error"]:
        return a | {"windows": wins}
    return a | {"windows": wins, "error": "" if wins else "No Gemini limits reported."}


# Claude Code's answer leaves out banked reset credits, and Anthropic gives them only to its own clients. T3 Code keeps
# the last count it saw in its cache; where it is installed, these few fields of that file are read (no sign-in token).
T3_CREDITS = """
import json, os
base = os.environ.get("T3CODE_HOME") or os.path.expanduser("~/.t3")
try:
    with open(os.path.join(base, "caches", "claudeAgent.json"), encoding="utf-8") as f:
        o = json.loads(f.read(8 << 20))
    u = o["usageLimits"]
    c = u["resetCredits"]
    print(json.dumps({"email": o["auth"]["email"], "at": u["checkedAt"], "count": c["availableCount"],
                      "ends": c.get("nextExpiresAt")}))
except (OSError, ValueError, KeyError, TypeError, AttributeError):
    print("{}")
"""
T3_CREDITS_AGE = 24 * 3600


def t3_credits(o, email: str, now: float) -> dict:
    """The credit fields for this account, or {} when T3 Code's copy is another account's, old or expired."""
    if not isinstance(o, dict) or type(o.get("count")) is not int or o["count"] < 1:
        return {}
    at, ends = _iso_ms(o.get("at")), _iso_ms(o.get("ends"))
    if not email or _text(o.get("email")).lower() != email.lower() or at is None:
        return {}
    if abs(now * 1000 - at) > T3_CREDITS_AGE * 1000 or (ends is not None and ends <= now * 1000):
        return {}
    return {"credits": min(o["count"], 99), "credits_expire": ends}


# no hooks, plugins, MCP servers, tools or saved session: only the CLI's own account request
CLAUDE_PROBE = ("env ENABLE_CLAUDEAI_MCP_SERVERS=false claude -p --output-format stream-json --input-format stream-json "
                "--verbose --no-session-persistence --strict-mcp-config --setting-sources '' --tools ''")


class Usage:
    def __init__(self, engine: "Engine"):
        self.engine = engine
        self.db = UsageDb(engine.store.dir / "usage.db")
        self.prices = Prices(engine.store.dir / "usage-prices.json")
        self.status: dict[str, dict] = {}              # source -> {"error", "scanning", "tried"}
        self._scan: asyncio.Task | None = None
        self._probe: asyncio.Task | None = None
        self.limits: dict[tuple[str, str], dict] = {}  # (source, provider) -> account
        self.limits_at = 0.0
        self.read_at: dict[tuple[str, str], float] = {}   # when each of them was read

    @property
    def cfg(self):
        return self.engine.store.config.usage

    # -- hosts --------------------------------------------------------------------------------------------
    def hosts(self) -> dict[str, dict]:
        """One entry per account on a host, however many machines and agents use it: {id: {"label", "conn"}}."""
        out: dict[str, dict] = {}
        e = self.engine
        for m in e.store.config.machines:
            if m.enabled:
                rt = e.machine_rts.get(m.id)
                h = out.setdefault(f"{m.username}@{m.host}:{m.port}", {"names": [], "conn": None})
                h["names"].append(m.name)
                h["conn"] = h["conn"] or (rt.conn if rt else None)
        return {k: {"label": " · ".join(dict.fromkeys(h["names"])), "conn": h["conn"]} for k, h in out.items()}

    # -- history ------------------------------------------------------------------------------------------
    async def loop(self) -> None:
        await asyncio.sleep(60)
        while True:
            if self.cfg.enabled:
                self.refresh(automatic=True)
            await asyncio.sleep(SCAN_EVERY)

    @property
    def scanning(self) -> bool:
        return self._scan is not None and not self._scan.done()

    def refresh(self, automatic: bool = False) -> None:
        if not self.cfg.enabled:
            raise UsageError("usage tracking is off")
        last = min((self.status.get(s, {}).get("tried", 0) for s in self.hosts()), default=0)
        if self.scanning or (automatic and time.time() - last < SCAN_FRESH):
            return
        self._scan = self.engine._spawn(self._scan_all())

    async def _scan_all(self) -> None:
        for source, host in self.hosts().items():
            st = self.status[source] = {"error": "", "scanning": True, "tried": time.time()}
            try:
                await self._scan_host(source, host)
            except (UsageError, OSError, ValueError, asyncssh.Error, sqlite3.Error, asyncio.TimeoutError) as e:
                st["error"] = str(e) if isinstance(e, UsageError) else "Could not read usage from this machine."
                log.warning("usage on %s: %s", host["label"], e or e.__class__.__name__)
            finally:
                st["scanning"] = False
        models = await asyncio.to_thread(self.db.models)
        cfg = self.cfg
        await self.prices.refresh([t for m in models if (t := cfg.aliases.get(m, m)) not in cfg.prices])

    async def _scan_host(self, source: str, host: dict) -> None:
        conn = host["conn"]
        if conn is None or conn.is_closed():
            raise UsageError("Not connected.")
        since = int((time.time() - KEEP_DAYS * 86400) * 1000)
        cmd = f"{_paths()}; command -v python3 >/dev/null || exit 127; exec python3 -I -c {q(SCANNER)}"
        for _ in range(SCAN_ROUNDS):
            known = await asyncio.to_thread(self.db.files, source)
            ask = json.dumps({"since": since, "files": known, "max": SCAN_BATCH, "seconds": SCAN_TIMEOUT // 3})
            res = await asyncio.wait_for(conn.run(cmd, input=ask, check=False), SCAN_TIMEOUT)
            if res.exit_status == 127:
                raise UsageError("Python 3 is not installed on this machine.")
            lines = str(res.stdout or "").splitlines()
            end = json.loads(lines[-1]) if lines else None
            if res.exit_status != 0 or not isinstance(end, dict) or end.get("done") is not True:
                raise UsageError("The usage scan did not finish.")
            files = await asyncio.to_thread(lambda: [f for x in lines[:-1] if isinstance(f := json.loads(x), dict)])
            await asyncio.to_thread(self.db.add, source, files)
            if not end.get("more") or not files:
                break
        await asyncio.to_thread(self.db.scanned, source, host["label"], since)

    def _rate(self, model: str) -> tuple[dict | None, bool]:
        own = self.cfg.prices.get(model)
        return (own_rate(own), True) if own else (self.prices.lookup(model), False)

    async def summary(self, days: int, timezone: str) -> dict:
        cfg = self.cfg
        hosts = self.hosts()
        base = {"enabled": cfg.enabled, "scanning": self.scanning, "machines": [h["label"] for h in hosts.values()]}
        if not cfg.enabled:
            return base
        try:
            tz = ZoneInfo(timezone)
        except (ValueError, OSError, KeyError):
            tz = ZoneInfo("UTC")
        win = window(days, tz, time.time())
        cache: dict[str, tuple] = {}

        def rate_for(model):
            if model not in cache:
                cache[model] = self._rate(model)
            return cache[model]

        def work():
            rows = self.db.rows(win["since"], win["until"])
            if cfg.antigravity_gemini_only:
                rows = [r for r in rows if r[0] != "antigravity" or is_gemini_model(r[3])]
            buckets, sessions = aggregate(rows, win, tz, rate_for, dict(cfg.aliases))
            return buckets, sessions, self.db.sources(), self.db.models()
        buckets, sessions, known, models = await asyncio.to_thread(work)
        sources = []
        for sid in dict.fromkeys([*hosts, *(b["source"] for b in buckets)]):
            st = self.status.get(sid, {})
            label, at = known.get(sid, ("", 0.0))
            sources.append({"id": sid, "label": hosts[sid]["label"] if sid in hosts else f"{label or sid} (removed)",
                            "scanned_at": at, "scanning": bool(st.get("scanning")), "error": st.get("error", "")})
        return base | {"window": win | {"timezone": tz.key}, "buckets": buckets, "sessions": sessions,
                       "sources": sources, "models": models, "prices_at": self.prices.fetched_at,
                       "prices_error": self.prices.error,
                       "antigravity_gemini_only": cfg.antigravity_gemini_only,
                       "prices": {k: v.model_dump() for k, v in cfg.prices.items()}, "aliases": cfg.aliases}

    # -- limits -------------------------------------------------------------------------------------------
    async def read_limits(self, refresh: bool, automatic: bool = False) -> dict:
        if not self.cfg.enabled:
            raise UsageError("usage tracking is off")
        busy = self._probe is not None and not self._probe.done()
        if refresh and not busy and time.time() - self.limits_at >= (LIMITS_FRESH if automatic else LIMITS_MIN):
            self._probe = self.engine._spawn(self._probe_all())
            busy = True
        if refresh and busy:
            await asyncio.wait([self._probe], timeout=PROBE_TIMEOUT * 2)
        hosts = self.hosts()
        accounts: dict[tuple, dict] = {}
        gemini_only = self.cfg.antigravity_gemini_only
        for (source, prov), raw in self.limits.items():
            if source not in hosts:
                continue
            a = filter_antigravity_account(raw, gemini_only)
            # the same account signed in on two machines is one account
            key = (prov, a["email"].lower() or source)
            held = accounts.setdefault(key, a | {"key": f"{prov}:{len(accounts)}", "sources": []})
            if held["error"] and not a["error"]:
                held.update({k: a[k] for k in ("windows", "error", "plan", "credits", "credits_expire")})
            held["sources"].append({"id": source, "label": hosts[source]["label"]})
        return {"accounts": list(accounts.values()), "checked_at": self.limits_at,
                "antigravity_gemini_only": gemini_only,
                "sources": [{"id": k, "label": h["label"], "error": "Not connected." if h["conn"] is None or h["conn"].is_closed() else ""}
                            for k, h in hosts.items()]}

    async def task_limits(self, conn, provider):
        """Fresh single-provider reading on the SSH connection used for the task."""
        if provider == "claude":
            return await self._claude(conn, credits=False)
        probe = {"codex": self._codex, "antigravity": self._antigravity}[provider]
        return await probe(conn)

    async def _probe_all(self) -> None:
        for source, host in self.hosts().items():
            conn = host["conn"]
            if conn is None or conn.is_closed():
                continue
            for prov, probe in (("claude", self._claude), ("codex", self._codex), ("antigravity", self._antigravity)):
                try:
                    a = await asyncio.wait_for(probe(conn), PROBE_TIMEOUT)
                except (OSError, ValueError, TypeError, AttributeError, asyncssh.Error, asyncio.TimeoutError) as e:
                    log.warning("%s limits on %s: %s", prov, host["label"], e or e.__class__.__name__)
                    a = {"provider": prov, "email": "", "plan": "", "windows": [], "credits": 0,
                         "credits_expire": None, "error": "Could not read limits."}
                if a is None:
                    self.limits.pop((source, prov), None)
                else:
                    self.limits[(source, prov)] = a
                    self.read_at[(source, prov)] = time.time()
        self.limits_at = time.time()

    @staticmethod
    async def _talk(conn, name: str, cmd: str, messages: list[dict], reply_id, want: set) -> dict | None:
        """Send JSON lines, collect the answers with the wanted ids. None: the CLI is not on that host."""
        proc = await conn.create_process(
            f'{_paths()}; command -v {name} >/dev/null || exit 127; cd "$HOME" || exit 1; exec {cmd}',
            stderr=asyncssh.DEVNULL)
        got: dict = {}
        try:
            for m in messages:
                proc.stdin.write(json.dumps(m) + "\n")
            while want - got.keys():
                line = await proc.stdout.readline()
                if not line:
                    await proc.wait_closed()
                    if proc.exit_status == 127:
                        return None
                    raise ValueError(f"{name} ended without answering")
                if len(line) > MAX_LINE or not line.lstrip().startswith("{"):
                    continue
                o = json.loads(line)
                if reply_id(o) in want:
                    got[reply_id(o)] = o
            return got
        finally:
            proc.close()

    async def _claude(self, conn, *, credits=True) -> dict | None:
        got = await self._talk(
            conn, "claude", CLAUDE_PROBE,
            [{"type": "control_request", "request_id": i, "request": {"subtype": s}}
             for i, s in (("init", "initialize"), ("usage", "get_usage"))],
            lambda o: (o.get("response") or {}).get("request_id") if o.get("type") == "control_response" else None,
            {"init", "usage"})
        if got is None:
            return None
        init, usage = (got[k]["response"].get("response") or {} for k in ("init", "usage"))
        a = claude_limits(init, usage)
        return a if a["error"] or not credits else a | await self._claude_credits(conn, a["email"])

    @staticmethod
    async def _claude_credits(conn, email: str) -> dict:
        try:
            res = await asyncio.wait_for(conn.run(f"{_paths()}; exec python3 -I -c {q(T3_CREDITS)}", check=False), 10)
            return t3_credits(json.loads(str(res.stdout or "") or "{}"), email, time.time())
        except (OSError, ValueError, asyncssh.Error, asyncio.TimeoutError) as e:
            log.debug("no reset credits from T3 Code: %s", e)                # an extra: the limits stand without it
            return {}

    async def _codex(self, conn) -> dict | None:
        got = await self._talk(
            conn, "codex", "codex app-server",
            [{"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "telerouter", "version": "1"}}},
             {"method": "initialized"}, {"id": 2, "method": "account/read", "params": {}},
             {"id": 3, "method": "account/rateLimits/read"}], lambda o: o.get("id") if "method" not in o else None, {2, 3})
        if got is None:
            return None
        return codex_limits(got[2].get("result") or {}, got[3].get("result") or {})

    async def _antigravity(self, conn) -> dict | None:
        res = await conn.run(
            f'{_paths()}; command -v agy >/dev/null || exit 127; cd "$HOME" || exit 1; exec agy usage --json 2>/dev/null',
            check=False)
        if res.exit_status == 127:
            return None
        text = str(res.stdout or "").strip()
        if res.exit_status != 0 or not text:
            raise ValueError("agy ended without answering")
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{") and len(line) <= MAX_LINE:
                return antigravity_limits(json.loads(line))
        raise ValueError("agy returned no JSON")
