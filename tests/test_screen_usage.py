"""Usage sections on smart displays (0.45): limits and history of Claude Code and Codex, without private fields."""

import asyncio
import json

import pytest

from telerouter import screens
from telerouter.models import Screen, ScreenPanel

from .test_usage import NOW, Conn, file, rec, tracker

WEEK = 7 * 24 * 60


def win(wid, kind, used, resets=None, mins=300):
    return {"id": wid, "kind": kind, "label": kind.title(), "used": used, "resets_at": resets, "minutes": mins}


def account(prov="claude", *windows, error="", email="me@example.com"):
    return {"provider": prov, "email": email, "plan": "Max", "windows": list(windows), "credits": 1,
            "credits_expire": None, "error": error, "sources": [{"id": "root@192.0.2.1:22", "label": "box"}]}


def test_panel_settings():
    p = ScreenPanel(kind="usage")
    assert (p.usage_show, p.usage_days, p.usage_metric) == ("both", 7, "cost")
    for bad in ({"usage_days": 8}, {"usage_show": "x"}, {"usage_metric": "x"}):
        with pytest.raises(ValueError):
            ScreenPanel(kind="usage", **bad)


def test_accounts_carry_no_email_and_a_spent_week_blocks_the_session():
    out = screens.usage_accounts([account("claude", win("five_hour", "session", 5.0, NOW),
                                          win("seven_day", "weekly", 100.0, NOW + 9, WEEK)),
                                  account("codex", win("session", "session", 40.0, NOW)),
                                  account("codex", win("weekly", "weekly", 10.0, NOW, WEEK), email="b@example.com")])
    assert [a["name"] for a in out] == ["Codex 1", "Codex 2", "Claude Code"]
    assert out[2]["windows"][0] == {"label": "Session", "used": 100.0, "resets_at": NOW + 9, "minutes": None}
    assert not any(x in json.dumps(out) for x in ("example.com", "192.0.2.1", "box"))


def test_last_known_limits_stay_when_a_read_fails():
    old = screens.usage_accounts([account("claude", win("five_hour", "session", 5.0))])
    bad = [account("claude", error="Could not read limits.")]
    kept = screens.usage_accounts(bad, old)
    assert kept[0]["stale"] and kept[0]["windows"] == old[0]["windows"]
    assert screens.usage_accounts(bad, kept) == kept                       # and after a second failure
    assert screens.usage_accounts(bad)[0]["error"] == "Could not read limits."
    assert screens.usage_accounts([], old) == []                           # signed out or removed: gone


class Display:
    display = True

    def __init__(self):
        self.sent = []

    async def send_json(self, m):
        self.sent.append(m["usage"])


def _engine(settings, tmp_path, *panels):
    u = tracker(settings, tmp_path, Conn(), one="root")
    e, d = u.engine, Display()
    e.usage, e.clients = u, {"dev": d}
    e.store.config.screens = [Screen(client_id="dev", panels=list(panels))]

    async def claude(conn):
        u.reads = getattr(u, "reads", 0) + 1
        return account("claude", win("five_hour", "session", float(u.reads)))

    async def codex(conn):
        return None
    u._claude, u._codex, u._antigravity = claude, codex, codex
    return e, u, d


async def test_refresh_sends_history_then_limits_and_only_changes(settings, tmp_path):
    import time
    e, u, d = _engine(settings, tmp_path, ScreenPanel(id="a", kind="usage", usage_metric="tokens"),
                      ScreenPanel(id="b", kind="usage", usage_show="limits"),
                      ScreenPanel(id="c", kind="usage", usage_show="history", usage_days=1))
    ts = int(time.time() * 1000) - 60_000
    u.db.add("s", [file(rec(ts=ts, cost=1.5))])
    assert screens.message(e, "dev")["usage"]["a"] == {"enabled": True, "accounts": None, "history": None}
    await screens.refresh_usage(e)
    first, last = d.sent
    assert first["a"]["accounts"] is None and first["a"]["history"]["tools"][0]["tokens"] == 10
    assert last["a"]["accounts"][0]["windows"][0]["used"] == 1.0
    assert last["b"]["history"] is None and last["c"]["accounts"] is None
    h = last["a"]["history"]
    assert len(h["tools"][0]["series"]) == 7 and sum(h["tools"][0]["series"]) == 10 and h["tools"][0]["cost"] == 1.5
    assert len(last["c"]["history"]["tools"][0]["series"]) == 24
    u.limits_at = 0
    await screens.refresh_usage(e, "dev")
    assert len(d.sent) == 3 and d.sent[-1]["b"]["accounts"][0]["windows"][0]["used"] == 2.0
    d.sent.clear()
    await screens.refresh_usage(e)                                         # limits are fresh: not read, nothing sent
    assert u.reads == 2 and all(x == screens.message(e, "dev")["usage"] for x in d.sent) and len(d.sent) == 0
    e.store.config.usage.enabled = False
    await screens.refresh_usage(e)
    assert d.sent == [{k: {"enabled": False, "accounts": None, "history": None} for k in "abc"}]
    u.db.close()


async def test_nothing_is_read_while_no_screen_shows_it(settings, tmp_path):
    e, u, d = _engine(settings, tmp_path, ScreenPanel(id="a", kind="usage"))
    e.clients = {}
    await screens.refresh_usage(e)
    screens.usage_soon(e)
    await asyncio.sleep(0)
    assert not hasattr(u, "reads") and e.screen_usage["accounts"] is None
    u.db.close()


def test_the_device_keeps_only_known_fields():
    pytest.importorskip("telerouter_client")
    from telerouter_client.display import JS, Display as Page, clean_usage
    assert JS.count("ev.calendars, ev.usage)") == 2                       # both events hand it to the page
    got = clean_usage({"a": {"enabled": True, "email": "x", "accounts": [
        {"provider": "claude", "name": "Claude Code", "email": "x", "credits": "9999", "windows": [
            {"label": "Session", "used": 400, "resets_at": "soon", "minutes": True}, 3]},
        {"provider": "antigravity", "name": "Antigravity", "windows": [
            {"label": "Weekly", "used": 4, "resets_at": None, "minutes": 10080}]},
        {"provider": "evil"}, None],
        "history": {"days": 7, "metric": "<b>", "first": "2026-12-01<", "last": "2026-12-07", "tools": [
            {"provider": "codex", "cost": float("nan"), "tokens": 5, "series": [1, "x", -3]},
            {"provider": "antigravity", "cost": 0.5, "tokens": 20, "series": [0, 0.5]}, "x"]}},
        "<bad>": {}, "b": 1, "c": {"accounts": "x", "history": []}})
    assert list(got) == ["a", "c"] and got["c"] == {"enabled": False, "accounts": None, "history": None}
    a = got["a"]["accounts"]
    assert len(a) == 2 and "email" not in a[0] and a[0]["credits"] == 99 and a[1]["provider"] == "antigravity"
    assert a[0]["windows"] == [{"label": "Session", "used": 100, "resets_at": None, "minutes": None}]
    h = got["a"]["history"]
    assert (h["first"], h["last"], h["metric"]) == (None, "2026-12-07", "cost")
    assert h["tools"][0]["series"] == [1, 0, 0] and h["tools"][0]["cost"] == 0 and h["tools"][1]["provider"] == "antigravity"
    d = Page()
    d.set_screen({"screen": {"panels": [{"id": "a", "kind": "usage", "usage_show": "limits"}]}, "usage": {"a": {"enabled": True}}})
    assert d.screen["panels"][0]["usage_show"] == "limits" and d.snapshot()["usage"]["a"]["enabled"] is True
