"""Calendar sections on smart displays (0.30): Calendula's agenda read through the MCP gateway's connection."""

import json
from datetime import date

import httpx
import pytest

from telerouter import screens
from telerouter.gateway import Gateway
from telerouter.models import ExternalMcpServer, Screen, ScreenPanel

from .test_mcp import FakeEngine

TOKEN = "cal_secret_token_123"


class FakeCalendula:
    """Calendula's MCP surface as far as the screen uses it (JSON answers, no sessions)."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.fail = False
        self.title = "Dentist"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == f"Bearer {TOKEN}"
        msg = json.loads(request.content)
        mid, method = msg.get("id"), msg.get("method")
        if mid is None:
            return httpx.Response(202)
        if method == "initialize":
            res = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                   "serverInfo": {"name": "calendula", "version": "1.1.0"}}
        elif method == "tools/list":
            res = {"tools": [{"name": n, "inputSchema": {"type": "object"}} for n in
                             ("get_context", "get_agenda", "list_calendars", "list_tasks", "add_event")]}
        else:
            name, args = msg["params"]["name"], msg["params"]["arguments"]
            self.calls.append((name, args))
            if self.fail:
                res = {"content": [{"type": "text", "text": "error: database is locked"}], "isError": True}
            else:
                data = {
                    "get_context": {"today": "2026-12-01", "now": "2026-12-01T10:30", "timezone": "Europe/Istanbul"},
                    "list_calendars": {"calendars": [{"name": "School", "color": "#ff0000"},
                                                     {"name": "Home", "color": "red;}"}]},
                    "get_agenda": {"events": [
                        {"id": 1, "kind": "event", "title": self.title, "start": "2026-12-01T09:00",
                         "end": "2026-12-01T10:00", "calendar": "Home", "location": "Clinic"},
                        {"id": 2, "kind": "event", "title": "Trip", "start": "2026-11-29", "end": "2026-12-02",
                         "all_day": True, "calendar": "Home"},
                        {"id": 3, "kind": "event", "title": "Math exam", "start": "2026-12-03T11:00",
                         "end": "2026-12-03T12:00", "calendar": "School"},
                        {"id": 9, "kind": "event", "title": "Too late", "start": "2026-12-20T11:00"}],
                        "placed_tasks": [{"id": 4, "kind": "task", "title": "Essay", "start": "2026-12-02",
                                          "deadline": "2026-12-02T23:59", "done": False, "calendar": "School"}],
                        "deadlines": [{"id": 4, "kind": "task", "title": "Essay", "deadline": "2026-12-02T23:59"},
                                      {"id": 5, "kind": "task", "title": "<b>Lab</b>",
                                       "deadline": "2026-12-01T17:00", "calendar": "School"}]},
                    "list_tasks": {"tasks": [{"id": 6, "kind": "task", "title": "Read ch. 4", "done": False,
                                              "deadline": "2026-12-09", "calendar": "School"}]},
                }[name]
                res = {"content": [{"type": "text", "text": json.dumps(data)}], "structuredContent": data,
                       "isError": False}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": mid, "result": res})


async def _engine():
    up = FakeCalendula()
    e = FakeEngine()
    e.store.config.external_mcp = [ExternalMcpServer(id="cal", name="calendar", url="https://cal.lan/mcp",
                                                     token=TOKEN)]
    e.gateway = Gateway(e, transport=httpx.MockTransport(up))
    await e.gateway.sync()
    for u in e.gateway.ups.values():
        await u.task
    e.clients = {}
    return e, up


def test_calendar_section_needs_its_server():
    with pytest.raises(ValueError):
        ScreenPanel(kind="calendar")
    for bad in (0, 32):
        with pytest.raises(ValueError):
            ScreenPanel(kind="calendar", mcp_server="cal", days=bad)
    p = ScreenPanel(kind="calendar", mcp_server="cal")
    assert (p.days, p.show_todo) == (7, True)


@pytest.mark.asyncio
async def test_agenda_is_read_with_read_only_tools_and_grouped_by_day():
    e, up = await _engine()
    v = await screens.fetch_calendar(e, "cal", 3, True)
    assert [n for n, _ in up.calls] == ["get_context", "get_agenda", "list_calendars", "list_tasks"]
    assert up.calls[1][1] == {"start": "2026-12-01", "end": "2026-12-03"}     # Calendula's today, not ours
    assert v["status"] == "ok" and v["today"] == "2026-12-01" and v["now"] == "2026-12-01T10:30"
    days = {d["date"]: d["items"] for d in v["days"]}
    assert list(days) == ["2026-12-01", "2026-12-02", "2026-12-03"]
    d1 = days["2026-12-01"]
    # all-day first, then by time; the trip started before today and continues on each day of the range
    assert [(i["kind"], i["title"], i["time"]) for i in d1] == [
        ("event", "Trip", ""), ("event", "Dentist", "09:00"), ("deadline", "<b>Lab</b>", "17:00")]
    assert d1[0]["all_day"] and d1[0]["continued"] and d1[1]["location"] == "Clinic" and d1[1]["end"] == "10:00"
    assert d1[2]["color"] == "#ff0000" and d1[1]["color"] == ""            # a bad colour is dropped
    # a task placed on a day is not listed again as that day's deadline
    assert [(i["kind"], i["title"]) for i in days["2026-12-02"]] == [("event", "Trip"), ("task", "Essay")]
    assert [i["title"] for i in days["2026-12-03"]] == ["Math exam"]        # 12-20 is outside the range
    assert v["todo"] == [{"title": "Read ch. 4", "color": "#ff0000", "calendar": "School", "deadline": "2026-12-09"}]
    assert TOKEN not in json.dumps(v) and "cal.lan" not in json.dumps(v)
    up.calls.clear()
    await screens.fetch_calendar(e, "cal", 1, False)
    assert [n for n, _ in up.calls] == ["get_context", "get_agenda", "list_calendars"]


@pytest.mark.asyncio
async def test_refresh_pushes_changes_keeps_old_data_on_errors_and_explains_missing_servers():
    e, up = await _engine()
    cfg = e.store.config
    cfg.screens = [Screen(client_id="dev", panels=[ScreenPanel(id="cal1", kind="calendar", mcp_server="cal", days=2),
                                                   ScreenPanel(id="cal2", kind="calendar", mcp_server="cal", days=2)])]
    sent = []

    class Conn:
        display = True

        async def send_json(self, m):
            sent.append(m)
    e.clients = {"dev": Conn()}
    assert screens.message(e, "dev")["calendars"]["cal1"]["status"] == "loading"
    await screens.refresh_calendars(e)
    assert len(sent) == 1 and len(up.calls) == 4                           # same range: read once for both
    assert sent[0]["calendars"]["cal1"]["days"][0]["items"][1]["title"] == "Dentist"
    assert sent[0]["calendars"]["cal2"] == sent[0]["calendars"]["cal1"]
    await screens.refresh_calendars(e)
    assert len(sent) == 1                                                  # nothing changed: nothing sent
    up.title = "Dentist (moved)"
    await screens.refresh_calendars(e)
    assert len(sent) == 2 and sent[1]["calendars"]["cal1"]["days"][0]["items"][1]["title"] == "Dentist (moved)"
    up.fail = True
    await screens.refresh_calendars(e)
    c = sent[-1]["calendars"]["cal1"]
    assert c["status"] == "stale" and "database is locked" in c["error"] and c["days"]   # old agenda kept
    # the server turned off / removed: the section says why
    cfg.external_mcp[0].enabled = False
    with pytest.raises(screens.CalendarError, match="turned off"):
        await screens.fetch_calendar(e, "cal", 2, False)
    cfg.external_mcp = []
    with pytest.raises(screens.CalendarError, match="removed"):
        await screens.fetch_calendar(e, "cal", 2, False)
    await e.gateway.close()


@pytest.mark.asyncio
async def test_a_server_without_an_agenda_is_refused():
    e, up = await _engine()
    e.gateway.ups["cal"].tools = [t for t in e.gateway.ups["cal"].tools if t["name"] != "get_agenda"]
    with pytest.raises(screens.CalendarError, match="Calendula"):
        await screens.fetch_calendar(e, "cal", 7, True)
    e.gateway.ups["cal"].status, e.gateway.ups["cal"].error = "error", "401"
    with pytest.raises(screens.CalendarError, match="not connected: 401"):
        await screens.fetch_calendar(e, "cal", 7, True)
    await e.gateway.close()


def test_agenda_view_ignores_junk():
    v = screens.agenda_view({"events": [None, {"title": "x"}, {"start": "bad"}, {"start": "2026-12-01", "title": 5}],
                             "placed_tasks": "nope", "deadlines": [{"deadline": 3}]}, {}, date(2026, 12, 1), 1,
                            todo=[{"title": "t", "done": True}, "x", {"title": None, "deadline": "soon"}])
    assert v["days"][0]["items"] == [{"kind": "event", "title": "5", "time": "", "end": "", "calendar": "", "color": "",
                                      "location": "", "all_day": True, "done": False}]
    assert v["todo"] == [{"title": "(untitled)", "color": "", "calendar": "", "deadline": ""}]


def test_screens_api_checks_the_calendar_server(settings):
    from .test_screens import _app, _device
    from .test_web import setup_admin
    with _app(settings) as c:
        h = {"X-CSRF-Token": setup_admin(c)}
        cfg = c.app.state.engine.store.config
        _device(c, h)
        cid = cfg.clients[0].id
        cfg.external_mcp.append(ExternalMcpServer(id="cal", name="calendar", url="https://cal.lan/mcp", token=TOKEN,
                                                  enabled=False))
        sec = {"id": "c1", "kind": "calendar", "mcp_server": "nope", "days": 5}
        assert c.put(f"/api/screens/{cid}", json={"panels": [sec]}, headers=h).status_code == 422
        r = c.put(f"/api/screens/{cid}", json={"panels": [{**sec, "mcp_server": "cal"}]}, headers=h)
        assert r.status_code == 200, r.text
        assert r.json()["screen"]["panels"][0]["days"] == 5
        lst = c.get("/api/screens").json()
        assert lst["calendars"] == [{"id": "cal", "name": "calendar", "enabled": False, "status": "off"}]
        assert TOKEN not in json.dumps(lst)


@pytest.mark.asyncio
async def test_month_view_reads_six_weeks_from_the_monday_before_the_first():
    e, up = await _engine()
    v = await screens.fetch_calendar(e, "cal", 3, True, "month")
    assert up.calls[1] == ("get_agenda", {"start": "2026-11-30", "end": "2026-12-31"})   # this week's Monday .. month end
    assert v["month"] == "2026-12"
    assert "list_tasks" not in [n for n, _ in up.calls]                   # no To do list under a month grid
    days = {d["date"]: d["items"] for d in v["days"]}
    assert len(days) == 32 and v["today"] == "2026-12-01"
    assert [i["title"] for i in days["2026-11-30"]] == ["Trip"]             # began before today: shown on its days
    assert [i["title"] for i in days["2026-12-20"]] == ["Too late"]
    assert "2027-01-01" not in days                                        # no days of the next month
    assert screens.month_start(date(2026, 3, 1)) == date(2026, 2, 23)      # a Sunday: that week's Monday
    assert screens.month_range(date(2026, 12, 20)) == (date(2026, 12, 14), date(2026, 12, 31), "2026-12")
    # the week of Dec 28 ends in January: that week (Dec 28-31 kept) through January
    assert screens.month_range(date(2026, 12, 29)) == (date(2026, 12, 28), date(2027, 1, 31), "2027-01")
    p = ScreenPanel(kind="calendar", mcp_server="cal", view="month", days=3)
    assert screens.cal_key(p) == screens.cal_key(ScreenPanel(kind="calendar", mcp_server="cal", view="month", days=9))
    await e.gateway.close()
