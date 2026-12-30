"""No waste tasks: when a round starts, when it does not, whose turn it is, and the API."""
import datetime as dt
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from telerouter.cron import describe
from telerouter.models import Machine, NoWasteRule, NoWasteSettings, ScheduledTask
from telerouter.nowaste import NoWaste, effective_keep, next_resume, panic_plan, period_start
from telerouter.scheduler import Scheduler

from .test_tasks import _Eng, _settle
from .test_web import app, c, setup_admin  # noqa: F401

TZ = "Europe/Istanbul"


def at(s: str) -> float:
    return dt.datetime.fromisoformat(s).replace(tzinfo=ZoneInfo(TZ)).timestamp()


RESET = at("2026-12-27T09:00")                                             # a Sunday
SAT = at("2026-12-26T00:00")


class _Usage:
    """Limits as the machine would report them; `used` None: it does not answer."""
    def __init__(self, source, prov="claude"):
        self.key, self.used, self.session, self.reads, self.now = (source, prov), 50.0, 0.0, 0, 0.0
        self.resets, self.limits, self.read_at = RESET, {}, {}

    async def read_limits(self, refresh):
        self.reads += 1
        if self.used is None:
            return
        self.limits[self.key] = {"email": "a@b", "error": "", "windows": [
            {"id": "five_hour", "kind": "session", "used": self.session, "resets_at": None},
            {"id": "seven_day", "kind": "weekly", "used": self.used, "resets_at": self.resets and self.resets * 1000}]}
        self.read_at[self.key] = self.now


def setup(tmp_path, *tasks, **rule):
    e = _Eng(tmp_path)
    m = e.store.config.machines[0]
    e.usage = _Usage("u@h:22")
    e.scheduler = Scheduler(e)
    e.store.config.usage.no_waste = NoWasteSettings(timezone=TZ, claude={"enabled": True, **rule})
    for name, kw in tasks:
        e.store.config.tasks.append(ScheduledTask(**{"name": name, "prompt": "p", "schedule": "nowaste",
                                                     "target": "new_session", "machine_id": m.id, **kw}))
    nw = NoWaste(e)
    e.no_waste = nw
    return e, nw


async def tick(e, nw, when: float) -> list[str]:
    """One look at `when`; the names of the tasks it started."""
    e.usage.now = when
    before = {t.id: len(e.scheduler.st(t.id)["runs"]) for t in e.store.config.tasks}
    await nw.tick(when)
    out = []
    for t in e.store.config.tasks:
        for r in e.scheduler.st(t.id)["runs"][before[t.id]:]:
            assert r["trigger"] == "nowaste"
            r["started"] = when
            out.append(t.name)
    await _settle(e.scheduler)
    for t in e.store.config.tasks:                                         # runs end at once
        for r in e.scheduler.st(t.id)["runs"][before[t.id]:]:
            r["ended"] = when
    return out


def test_period_starts_on_the_last_chosen_day_before_the_reset():
    r = lambda day, time="00:00": period_start(RESET, NoWasteRule(day=day, time=time), TZ)      # noqa: E731
    assert r(5) == SAT and r(5, "18:30") == at("2026-12-26T18:30")
    assert r(6, "08:00") == at("2026-12-27T08:00")                          # the reset's own day, before it
    assert r(6, "10:00") == r(6, "10:00") == at("2026-12-20T10:00")         # after it: the Sunday before
    assert r(0) == at("2026-12-21T00:00")


async def test_rounds_run_from_the_start_day_until_the_share_is_reached(tmp_path):
    e, nw = setup(tmp_path, ("a", {}), ("b", {}))
    assert await tick(e, nw, SAT - 7200) == [] and e.usage.reads == 1
    assert await tick(e, nw, SAT - 30) == []
    assert await tick(e, nw, SAT + 5) == ["a"]                              # 50% left, more than the 20% to keep
    assert await tick(e, nw, SAT + 1800) == []                              # not an hour yet
    assert await tick(e, nw, SAT + 3700) == ["b"]                           # they take turns
    assert await tick(e, nw, SAT + 7400) == ["a"]
    e.usage.used = 80.0                                                     # 20% left
    assert await tick(e, nw, SAT + 11100) == []
    assert nw.look("claude", nw.accounts("claude")[("claude", "a@b")], SAT + 11100)["state"] == "reached"
    e.usage.used, e.usage.resets = 0.0, RESET + 7 * 86400                   # the new week waits for its Saturday
    assert await tick(e, nw, RESET + 60) == [] and await tick(e, nw, RESET + 86400) == []
    assert await tick(e, nw, SAT + 7 * 86400 + 60) == ["b"]


async def test_nothing_starts_without_a_fresh_limit(tmp_path):
    e, nw = setup(tmp_path, ("a", {}))
    e.usage.used = None
    assert await tick(e, nw, SAT + 60) == []                                # never answered
    e.usage.used = 50.0
    assert await tick(e, nw, SAT + 120) == []                               # it waits before it asks again
    assert await tick(e, nw, SAT + 700) == ["a"]
    e.usage.used = None
    assert await tick(e, nw, SAT + 4400) == []                              # an old answer is not enough
    e.usage.used, e.usage.resets = 50.0, None
    assert await tick(e, nw, SAT + 9000) == []                              # the week has not begun


async def test_other_reasons_not_to_start(tmp_path):
    e, nw = setup(tmp_path, ("a", {}))
    e.usage.session = 95.0
    assert await tick(e, nw, SAT + 60) == []                                # keep the owner's session usable
    e.usage.session = 10.0
    e.machine_rts[e.store.config.machines[0].id].state = "connecting"
    assert await tick(e, nw, SAT + 1000) == []
    e.machine_rts[e.store.config.machines[0].id].state = "ready"
    e.store.config.tasks[0].enabled = False
    assert await tick(e, nw, SAT + 2000) == []
    e.store.config.tasks[0].enabled = True
    e.store.config.usage.no_waste.claude.enabled = False
    assert await tick(e, nw, SAT + 3000) == []
    e.store.config.usage.no_waste.claude.enabled = True
    e.store.config.machines[0].agent_kind = "hermes"                        # no subscription week
    assert await tick(e, nw, SAT + 4000) == []
    e.store.config.machines[0].agent_kind = "claude"
    assert await tick(e, nw, SAT + 5000) == ["a"]


async def test_how_often_and_how_many(tmp_path):
    e, nw = setup(tmp_path, ("once", {"repeat": "once"}), ("weekly", {"repeat": "week"}), ("always", {}), count=2)
    assert await tick(e, nw, SAT + 60) == ["once", "weekly"]
    assert not e.store.config.tasks[0].enabled and e.store.saves
    assert await tick(e, nw, SAT + 3700) == ["always"] and await tick(e, nw, SAT + 7400) == ["always"]
    e.usage.resets += 7 * 86400
    assert await tick(e, nw, SAT + 7 * 86400 + 60) == ["weekly", "always"]


async def test_continuous_tasks_do_not_wait_for_the_interval(tmp_path):
    e, nw = setup(tmp_path, ("video", {"repeat": "continuous"}), ("a", {}))
    assert await tick(e, nw, SAT - 30) == []
    assert await tick(e, nw, SAT + 60) == ["video"]                         # one place
    assert await tick(e, nw, SAT + 90) == ["a"]                             # its round is due and it waited longer
    reads = e.usage.reads
    assert await tick(e, nw, SAT + 200) == [] and e.usage.reads == reads    # too soon, and no limit read for it
    assert await tick(e, nw, SAT + 400) == ["video"]
    assert await tick(e, nw, SAT + 720) == ["video"]
    assert await tick(e, nw, SAT + 3695) == ["a"]                           # video's runs did not push a's round back
    e.usage.used = 85.0
    assert await tick(e, nw, SAT + 4100) == []                              # the share holds for them too


async def test_a_failing_continuous_task_backs_off(tmp_path):
    e, nw = setup(tmp_path, ("video", {"repeat": "continuous"}))
    ask = e.machine_rts[e.store.config.machines[0].id].ask

    async def fail(*a, **kw):
        raise OSError("no")
    e.machine_rts[e.store.config.machines[0].id].ask = fail
    started = [m for m in range(1, 200) if await tick(e, nw, SAT + m * 60)]
    assert started == [1, 11, 31, 71, 151]
    e.machine_rts[e.store.config.machines[0].id].ask = ask
    assert await tick(e, nw, SAT + 271 * 60) == ["video"] and await tick(e, nw, SAT + 277 * 60) == ["video"]


async def test_how_many_at_the_same_time(tmp_path):
    e, nw = setup(tmp_path, *((n, {}) for n in "abc"), ("video", {"repeat": "continuous"}), count=1, concurrent=2)
    ids = {t.name: t.id for t in e.store.config.tasks}
    busy = SimpleNamespace(cancel=lambda: None)
    assert await tick(e, nw, SAT + 60) == ["a", "video"]                    # one per round, and the free place
    e.scheduler.running[ids["video"]] = busy
    e.usage.now = SAT + 3700
    await nw.tick(SAT + 3700)
    assert [len(e.scheduler.st(ids[n])["runs"]) for n in "abc"] == [1, 1, 0]
    e.scheduler.running[ids["b"]] = busy
    e.usage.now = SAT + 7400
    await nw.tick(SAT + 7400)                                               # both places taken
    assert [len(e.scheduler.st(ids[n])["runs"]) for n in "abc"] == [1, 1, 0]


async def test_a_task_turned_off_while_the_limits_are_read_does_not_start(tmp_path):
    e, nw = setup(tmp_path, ("a", {}))
    read = e.usage.read_limits

    async def slow(refresh):
        await read(refresh)
        e.store.config.tasks[0] = e.store.config.tasks[0].model_copy(update={"enabled": False})   # as the API does
    e.usage.read_limits = slow
    assert await tick(e, nw, SAT + 60) == []


def test_old_rules_keep_their_most_at_once():
    assert NoWasteRule(count=3).concurrent == 3 and NoWasteRule().concurrent == 1
    assert NoWasteRule(count=1, concurrent=4).concurrent == 4


def test_a_continuous_task_is_told_to_do_one_round(tmp_path):
    e, _ = setup(tmp_path, ("video", {"repeat": "continuous"}), ("a", {}))
    video, a = [e.scheduler._header(t, {"started": SAT}) for t in e.store.config.tasks]
    assert "one complete round" in video and "round" not in a
    assert describe(e.store.config.tasks[0]) == "no waste, continuously"


async def test_a_running_task_holds_its_place(tmp_path):
    e, nw = setup(tmp_path, ("a", {}), ("b", {}))
    e.scheduler.running["x"] = e.scheduler.running[e.store.config.tasks[0].id] = SimpleNamespace(cancel=lambda: None)
    e.usage.now = SAT + 60
    await nw.tick(SAT + 60)
    assert not e.scheduler.st(e.store.config.tasks[1].id)["runs"]
    assert nw.look("claude", next(iter(nw.accounts("claude").values())), SAT + 60)["running"] == ["a"]


async def test_one_subscription_on_two_machines_is_one_week(tmp_path):
    e, nw = setup(tmp_path, ("a", {}))
    m = Machine(name="two", host="h2", username="u")
    e.store.config.machines.append(m)
    e.store.config.tasks.append(ScheduledTask(name="b", prompt="p", schedule="nowaste", target="new_session", machine_id=m.id))
    assert len(nw.accounts("claude")) == 2
    e.usage.limits = {(s, "claude"): {"email": x} for s, x in (("u@h:22", "A@b"), ("u@h2:22", "a@b"))}
    assert [a["sources"] for a in nw.accounts("claude").values()] == [["u@h:22", "u@h2:22"]]


def test_no_waste_tasks_need_a_session():
    with pytest.raises(ValueError, match="session"):
        ScheduledTask(name="x", prompt="y", schedule="nowaste")
    for bad in ({"keep": 96}, {"day": 7}, {"time": "24:00"}, {"every_minutes": 5}, {"count": 0},
                {"concurrent": 0}, {"concurrent": 11}, {"day_keep": {7: 30}}, {"day_keep": {-1: 30}},
                {"day_keep": {4: 101}}, {"day_keep": {4: -1}}, {"day_keep": {4: 10}},
                {"day_keep": {4: True}}, {"day_keep": {4: 30.5}}, {"day_keep": {4.5: 30}},
                {"day_keep": {"04": 30}}, {"day_keep": {"+4": 30}}, {"day_keep": {"99": ""}},
                {"day_keep": {4: 50, "4": 30}}):
        with pytest.raises(ValueError):
            NoWasteRule(**bad)
    ok = NoWasteRule(keep=10, day_keep={"4": 50, "5": None, "6": ""})
    assert ok.day_keep == {4: 50}
    assert NoWasteRule(keep=0, day_keep={0: 0, 5: 100}).day_keep == {0: 0, 5: 100}


def test_api(c):  # noqa: F811
    url, body = "/api/usage/no-waste", {"timezone": TZ, "claude": {"enabled": True, "keep": 30}}
    assert c.get(url).status_code == 401
    h = {"X-CSRF-Token": setup_admin(c)}
    assert c.put(url, json=body).status_code == 403
    assert c.get(url).json()["rules"]["claude"]["enabled"] is False         # off until the owner turns it on
    assert c.put(url, json=body, headers=h).json()["rules"]["claude"]["keep"] == 30
    saved = c.put(url, json={"timezone": TZ, "claude": {"enabled": True, "keep": 10, "day": 4,
                                                        "day_keep": {"4": 50, "5": 30, "6": 10},
                                                        "model": "claude-sonnet-5-5", "panic": True, "panic_max": 4}}, headers=h)
    assert saved.status_code == 200
    assert saved.json()["rules"]["claude"]["day_keep"] == {"4": 50, "5": 30, "6": 10}
    assert saved.json()["rules"]["claude"]["model"] == "claude-sonnet-5-5"
    assert saved.json()["rules"]["claude"]["panic"] is True and saved.json()["rules"]["claude"]["panic_max"] == 4
    assert "machine_ids" in saved.json()
    bad_ag = c.put(url, json={"timezone": TZ, "antigravity": {"model": "claude-sonnet"}}, headers=h)
    assert bad_ag.status_code == 422
    bad_3p = c.put(url, json={"timezone": TZ, "antigravity_3p": {"model": "gemini-pro"}}, headers=h)
    assert bad_3p.status_code == 422
    bad = c.put(url, json={"timezone": TZ, "claude": {"enabled": True, "keep": 20, "day_keep": {"6": 10}}}, headers=h)
    assert bad.status_code == 422 and isinstance(bad.json()["detail"], str) and "Sunday" in bad.json()["detail"]
    assert c.put(url, json={"timezone": "Mars/Base"}, headers=h).status_code == 422
    kinds = {k: c.post("/api/machines", json={"name": k, "host": "192.0.2.1", "username": "root", "agent_kind": k},
                       headers=h).json()["id"] for k in ("claude", "hermes", "antigravity")}
    task = {"name": "Tidy", "prompt": "y", "schedule": "nowaste", "target": "new_session"}
    assert c.post("/api/tasks", json={**task, "machine_id": kinds["hermes"]}, headers=h).status_code == 422
    t = c.post("/api/tasks", json={**task, "machine_id": kinds["claude"], "repeat": "week"}, headers=h).json()
    assert t["next"] is None and t["schedule_text"] == "no waste, once a week"
    a = c.get(url).json()["accounts"]
    assert [(x["provider"], x["state"], x["tasks_on"]) for x in a] == [("claude", "unknown", 1)]
    ag = {**task, "machine_id": kinds["antigravity"]}
    assert c.post("/api/tasks", json=ag, headers=h).status_code == 422
    def add(model):
        return c.post("/api/tasks", json={**ag, "model": model}, headers=h).json()
    x, y, z = add("claude-sonnet"), add("gemini-test"), add("gpt-test")
    assert [v["queue"] for v in (x, y, z)] == ["antigravity_3p", "antigravity", "antigravity_3p"]
    order = url + "/antigravity_3p/order"
    assert c.put(order, json=[x["id"], y["id"]], headers=h).status_code == 409
    assert c.put(order, json=[z["id"], x["id"]], headers=h).status_code == 200
    assert [r["id"] for r in c.get("/api/tasks").json()["tasks"]] == [v["id"] for v in (t, z, y, x)]
    c.cookies.clear()
    assert c.put(url, json=body, headers=h).status_code == 401


async def test_antigravity_quotas_are_independent(tmp_path):
    e, nw = setup(tmp_path, ("gem", {"model": "gemini-test"}), ("third", {"model": "claude-test"}))
    e.store.config.machines[0].agent_kind = "antigravity"
    nw.cfg.antigravity.enabled = nw.cfg.antigravity_3p.enabled = True
    e.store.config.usage.antigravity_gemini_only = True
    key = ("u@h:22", "antigravity")
    windows = [{"group": group, "id": prefix + "-" + kind, "kind": kind, "used": 0, "resets_at": RESET * 1000}
               for group, prefix in (("gemini", "gemini"), ("other", "3p")) for kind in ("weekly", "session")]
    e.usage.limits[key] = {"windows": windows, "error": "", "email": ""}
    e.usage.read_at[key] = SAT
    windows[0]["used"] = 99
    assert await tick(e, nw, SAT + 10) == ["third"]
    windows[0]["used"], windows[3]["used"] = 0, 95
    e.usage.read_at[key] = SAT + 3700
    assert await tick(e, nw, SAT + 3700) == ["gem"]


async def test_saved_order_overrides_previous_runs(tmp_path):
    e, nw = setup(tmp_path, ("a", {}), ("b", {"repeat": "once"}))
    assert await tick(e, nw, SAT + 60) == ["a"]
    assert [t.name for t in e.store.config.tasks] == ["b", "a"]
    e.store.config.tasks.reverse()
    assert await tick(e, nw, SAT + 3700) == ["a"]
    assert await tick(e, nw, SAT + 7400) == ["b"]


async def test_weekly_budget_skips_exhausted_queue_entry(tmp_path):
    from telerouter.nowaste import quota_key

    e, nw = setup(tmp_path, ("full", {"week_limit_pct": 10}), ("next", {}))
    first = e.store.config.tasks[0]
    e.scheduler.st(first.id)["budgets"] = {quota_key("claude", "a@b"): {"reset": RESET, "week": 10}}
    e.usage.now = SAT
    await e.usage.read_limits(True)
    assert [t.name for t in nw._due(e.store.config.tasks, RESET)] == ["next"]
    assert len(nw._due(e.store.config.tasks, RESET + 604800)) == 2


async def test_day_keep_limits_each_day_and_resumes_at_midnight(tmp_path):
    mon_reset = at("2026-12-28T09:00")
    fri = at("2026-12-25T00:00")
    sat = at("2026-12-26T00:00")
    sun = at("2026-12-27T00:00")
    e, nw = setup(tmp_path, ("a", {}), ("b", {}),
                  day=4, time="00:00", keep=10, day_keep={4: 50, 5: 30, 6: 10})
    e.usage.resets, e.usage.used = mon_reset, 40.0                          # 60% left on Friday
    assert await tick(e, nw, fri + 300) == ["a"]
    e.usage.used = 50.0                                                     # 50% left -> Friday limit reached
    assert await tick(e, nw, fri + 4000) == []
    st = nw.look("claude", nw.accounts("claude")[("claude", "a@b")], fri + 4000)
    assert (st["state"], st["keep"], st["resume"], st["resume_keep"]) == ("day_reached", 50, sat, 30)
    assert await tick(e, nw, sat - 1800) == []                              # Friday 23:30: sleeps until Sat 00:00
    assert await tick(e, nw, sat) == ["b"]                                  # Saturday 00:00: resumes immediately (keep 30%)
    e.usage.used = 70.0                                                     # 30% left -> Saturday limit reached
    assert await tick(e, nw, sat + 3700) == []
    st = nw.look("claude", nw.accounts("claude")[("claude", "a@b")], sat + 3700)
    assert (st["state"], st["keep"], st["resume"], st["resume_keep"]) == ("day_reached", 30, sun, 10)
    assert await tick(e, nw, sun - 1200) == []
    assert await tick(e, nw, sun) == ["a"]                                  # Sunday 00:00: resumes (keep 10%)
    e.usage.used = 90.0                                                     # 10% left -> weekly end goal reached
    assert await tick(e, nw, sun + 3700) == []
    st = nw.look("claude", nw.accounts("claude")[("claude", "a@b")], sun + 3700)
    assert (st["state"], st["keep"], st["resume"], st["resume_keep"]) == ("reached", 10, None, None)


async def test_day_keep_skips_paused_days_and_falls_back_to_end_goal(tmp_path):
    mon_reset = at("2026-12-28T09:00")
    fri = at("2026-12-25T12:00")
    sun = at("2026-12-27T00:00")
    mon = at("2026-12-28T00:00")
    rule = NoWasteRule(enabled=True, day=4, keep=10, day_keep={4: 50, 5: 100, 6: 20})
    assert effective_keep(rule, fri, TZ) == 50
    assert effective_keep(rule, at("2026-12-26T12:00"), TZ) == 100
    assert effective_keep(rule, mon + 60, TZ) == 10                         # unset weekday falls back to end goal
    assert next_resume(mon_reset, fri, 45.0, rule, TZ) == (sun, 20)         # skips paused Saturday (100%)
    assert next_resume(mon_reset, fri, 15.0, rule, TZ) == (mon, 10)         # skips Sat (100%) and Sun (20%)
    assert next_resume(at("2026-12-27T23:00"), sun + 3600, 20.0, rule, TZ) is None  # reset before Monday
    e, nw = setup(tmp_path, ("a", {}), day=4, keep=10, day_keep={4: 50, 5: 100, 6: 20})
    e.usage.resets, e.usage.used = mon_reset, 85.0                          # 15% left on Sunday -> waits for Monday
    assert await tick(e, nw, sun + 3600) == []
    st = nw.look("claude", nw.accounts("claude")[("claude", "a@b")], sun + 3600)
    assert (st["state"], st["resume"], st["resume_keep"]) == ("day_reached", mon, 10)
    assert await tick(e, nw, mon + 60) == ["a"]                             # Monday before reset uses end goal 10%


async def test_slow_probe_crossing_midnight_respects_new_day_and_reset(tmp_path):
    mon_reset = at("2026-12-28T09:00")
    fri_late = at("2026-12-25T23:59:55")
    sat_early = at("2026-12-26T00:00:05")
    e, nw = setup(tmp_path, ("once", {"repeat": "once"}),
                  day=4, time="00:00", keep=10, day_keep={4: 20, 5: 100})
    e.usage.resets, e.usage.used = mon_reset, 0.0                           # 100% left; Saturday 100% still pauses
    clock = [fri_late]
    nw._now = lambda: clock[0]
    read = e.usage.read_limits

    async def cross_midnight(refresh):
        clock[0] = sat_early
        e.usage.now = sat_early
        await read(refresh)

    e.usage.read_limits = cross_midnight
    await nw.tick()
    await _settle(e.scheduler)
    assert not e.scheduler.st(e.store.config.tasks[0].id)["runs"]
    assert e.store.config.tasks[0].enabled is True                          # one-time task was not consumed

    # Also: probe returning a reading older than FRESH_S after the await must not start.
    nw.changed()
    clock[0] = at("2026-12-27T01:00:00")

    async def stale_probe(refresh):
        e.usage.now = clock[0] - 5
        await read(refresh)
        clock[0] += 70                                                      # 75 s old by the time read returns

    e.usage.read_limits = stale_probe
    await nw.tick()
    await _settle(e.scheduler)
    assert not e.scheduler.st(e.store.config.tasks[0].id)["runs"]


async def test_antigravity_remaining_fraction_exact_threshold(tmp_path):
    from telerouter.usage import antigravity_limits

    mon_reset = at("2026-12-28T09:00")
    fri = at("2026-12-25T12:00")
    e, nw = setup(tmp_path, ("gem", {"model": "gemini-pro"}))
    e.store.config.machines[0].agent_kind = "antigravity"
    nw.cfg.antigravity = NoWasteRule(enabled=True, day=4, keep=10, day_keep={4: 55})
    iso = dt.datetime.fromtimestamp(mon_reset, dt.timezone.utc).isoformat()
    parsed = antigravity_limits({"status": "SUCCESS", "command": {"data": {"groups": [{"name": "Gemini", "buckets": [
        {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.9, "reset_time": iso},
        {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.55, "reset_time": iso}]}]}}})
    key = ("u@h:22", "antigravity")
    e.usage.limits[key], e.usage.read_at[key] = parsed, fri
    st = nw.look("antigravity", next(iter(nw.accounts("antigravity").values())), fri)
    assert st["left"] == 55.0 and st["state"] == "day_reached"
    assert await tick(e, nw, fri) == []


async def test_reached_backoff_caps_at_reset_and_done_beats_day_reached(tmp_path):
    # Reset at Sunday 09:00 with start also Sunday 09:00: a check at 08:59 must wake at 09:00, not 09:59.
    e, nw = setup(tmp_path, ("a", {}), day=6, time="09:00", keep=10)
    e.usage.resets, e.usage.used = RESET, 90.0
    assert await tick(e, nw, RESET - 60) == []
    assert next(iter(nw.again.values())) == RESET
    e.usage.resets, e.usage.used = RESET + 7 * 86400, 0.0
    assert await tick(e, nw, RESET + 5) == ["a"]

    # A weekly-only task that already ran this week must report "done", not promise a midnight resume.
    mon_reset = at("2026-12-28T09:00")
    fri = at("2026-12-25T12:00")
    e2, nw2 = setup(tmp_path, ("weekly", {"repeat": "week"}), day=4, keep=10, day_keep={4: 50, 5: 30})
    e2.usage.resets, e2.usage.used = mon_reset, 40.0
    assert await tick(e2, nw2, fri) == ["weekly"]
    e2.usage.used = 50.0
    st = nw2.look("claude", nw2.accounts("claude")[("claude", "a@b")], fri + 60)
    assert st["state"] == "done" and st["resume"] is None

    # Reset exactly at midnight: next_resume stops at resets and keep=0 allows running down to 0%.
    sun_mid = at("2026-12-27T00:00")
    rule = NoWasteRule(enabled=True, day=4, keep=0, day_keep={4: 20, 5: 0})
    assert next_resume(sun_mid, at("2026-12-26T12:00"), 0.0, rule, TZ) is None
    assert next_resume(sun_mid, at("2026-12-25T12:00"), 20.0, rule, TZ) == (at("2026-12-26T00:00"), 0)


async def test_daily_goal_continues_through_reset_and_unstarted_week(tmp_path):
    # Saturday has daily goal 20%, Sunday 10%; a reset on Saturday shifts resets_at +7d (next Saturday)
    # so period_start(next Sat, Fri) jumps to next Friday, yet Saturday and Sunday stay active for their daily goals.
    sat_reset = at("2026-12-26T14:00")
    next_sat_reset = sat_reset + 7 * 86400
    e, nw = setup(tmp_path, ("a", {}), day=4, time="00:00", keep=10, day_keep={4: 50, 5: 20, 6: 10})
    e.usage.resets, e.usage.used = next_sat_reset, 0.0                      # reset just happened -> 100% left
    assert await tick(e, nw, sat_reset + 300) == ["a"]                      # Saturday keeps going toward 20%
    e.usage.used = 80.0                                                     # Saturday 20% reached
    assert await tick(e, nw, sat_reset + 4000) == []
    st = nw.look("claude", nw.accounts("claude")[("claude", "a@b")], sat_reset + 4000)
    assert (st["state"], st["keep"], st["resume"], st["resume_keep"]) == ("day_reached", 20, at("2026-12-27T00:00"), 10)
    assert await tick(e, nw, at("2026-12-27T00:05")) == ["a"]               # Sunday keeps going toward 10%
    e.usage.used = 90.0                                                     # Sunday 10% reached -> Monday waits
    assert await tick(e, nw, at("2026-12-28T01:00")) == []
    st_mon = nw.look("claude", nw.accounts("claude")[("claude", "a@b")], at("2026-12-28T01:00"))
    assert st_mon["state"] == "waiting"

    # Also when resets_at is None (fresh unused week after a reset) on a day with an explicit daily goal:
    e2, nw2 = setup(tmp_path, ("a", {}), day=4, time="12:00", keep=10, day_keep={4: 50, 5: 20})
    e2.usage.resets, e2.usage.used = None, 0.0
    assert await tick(e2, nw2, at("2026-12-25T10:00")) == []                # Friday before 12:00 start time waits
    assert await tick(e2, nw2, at("2026-12-26T14:00")) == ["a"]             # Saturday (day_keep 20%) runs even with resets=None


def test_panic_plan_scales_parallelism_and_caps_effort_at_high():
    rule = NoWasteRule(enabled=True, keep=10, every_minutes=60, count=1, concurrent=1, panic=True, panic_max=5)
    # On pace (20h left, 12% surplus = 3 runs of 4%): no panic, empty effort.
    assert panic_plan(12.0, 20 * 3600, 4.0, 30 * 60, rule, False) == (False, 1, 3, "")
    # Behind interval pace (10h left, 40% surplus = 10 runs of 4%): drops interval wait, medium effort.
    assert panic_plan(40.0, 10 * 3600, 4.0, 30 * 60, rule, False) == (True, 1, 10, "medium")
    # User's example: 4% avg usage, 12% surplus, 45m left, 30m/run -> predicts 3 parallel sessions, high effort.
    assert panic_plan(12.0, 45 * 60, 4.0, 30 * 60, rule, False) == (True, 3, 3, "high")
    # Ramps up as reset approaches (40% surplus, 4% / 30m): 4h -> 2, 2h -> 4, 1h -> 5 (panic_max), never > high.
    s4 = panic_plan(40.0, 4 * 3600, 4.0, 30 * 60, rule, False)
    s2 = panic_plan(40.0, 2 * 3600, 4.0, 30 * 60, rule, False)
    s1 = panic_plan(40.0, 1 * 3600, 4.0, 30 * 60, rule, False)
    assert (s4[1], s2[1], s1[1]) == (2, 4, 5)
    assert {s4[3], s2[3], s1[3]} == {"high"}
    # Panic disabled: never panics.
    off = rule.model_copy(update={"panic": False})
    assert panic_plan(40.0, 30 * 60, 4.0, 30 * 60, off, False) == (False, 1, 0, "")


async def test_panic_runs_persistent_task_in_parallel_with_prediction_and_effort(tmp_path):
    import asyncio
    from telerouter.nowaste import quota_key

    mon_reset = at("2026-12-28T09:00")
    sat_late = at("2026-12-26T23:15")                                       # 45 min before Saturday midnight
    e, nw = setup(tmp_path, ("video", {"repeat": "always", "keep_sessions": 2}),
                  day=4, keep=10, day_keep={4: 50, 5: 20, 6: 10},
                  concurrent=1, panic=True, panic_max=5, model="claude-sonnet-5-5")
    t = e.store.config.tasks[0]
    mrt = e.machine_rts[e.store.config.machines[0].id]
    # Seed measured 4% average usage and 30m duration history for this task.
    qkey = quota_key("claude", "a@b")
    st_t = e.scheduler.st(t.id)
    st_t["nw_usage"] = {qkey: {"model": "claude-sonnet-5-5", "samples": [4.0, 4.0, 4.0]}}
    st_t["runs"] = [{"id": "old1", "trigger": "nowaste", "status": "ok", "model": "claude-sonnet-5-5",
                     "started": sat_late - 7200, "ended": sat_late - 5400}]  # 30 min

    release = asyncio.Event()
    started_sessions = []

    async def slow_ask(session, text, label, on_wait=None, header="", timeout=None, effort=""):
        started_sessions.append((session, effort, header))
        await release.wait()
        return "ok"

    mrt.ask = slow_ask
    e.usage.resets, e.usage.used, e.usage.now = mon_reset, 68.0, sat_late   # 32% left vs 20% goal -> 12% surplus
    await nw.tick(sat_late)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    # Predicted 3 parallel sessions of "video", all at high effort, with distinct session names & queue default model.
    assert e.scheduler.running_count(t.id) == 3
    assert len(started_sessions) == 3
    assert len({s for s, _, _ in started_sessions}) == 3
    assert all(eff == "high" for _, eff, _ in started_sessions)
    assert all(mrt.models[s] == "claude-sonnet-5-5" for s, _, _ in started_sessions)
    assert sum("in parallel" in h for _, _, h in started_sessions) == 3     # all 3 parallel siblings carry hint
    assert mrt.killed == []                                                 # _prune did NOT kill active sessions despite keep_sessions=2

    # Next tick while 3 are running: free == 0, does not spawn a 4th.
    await nw.tick(sat_late + 30)
    assert e.scheduler.running_count(t.id) == 3

    # Finish all 3 runs and verify automatic batch usage measurement records a new distinguishable sample (6.0%)
    # and post-run pruning trims finished sessions back to keep_sessions=2.
    release.set()
    await _settle(e.scheduler)
    assert e.scheduler.running_count(t.id) == 0
    assert len(e.scheduler.st(t.id)["sessions"]) == 2
    assert len(mrt.killed) == 1
    e.usage.used = 86.0                                                     # +18% across 3 runs -> 6.0% each
    end_ts = max(r["ended"] for r in e.scheduler.st(t.id)["runs"] if r.get("ended"))
    e.usage.now = end_ts + 120
    await nw.tick(end_ts + 120)
    assert len(st_t["nw_usage"][qkey]["samples"]) == 4 and st_t["nw_usage"][qkey]["samples"][-1] == 6.0


async def test_panic_never_duplicates_once_week_or_task_session(tmp_path):
    import asyncio

    mon_reset = at("2026-12-28T09:00")
    sat_late = at("2026-12-26T23:30")                                       # 30 min left, 40% surplus -> wants 5 slots
    e, nw = setup(tmp_path,
                  ("once_t", {"repeat": "once"}),
                  ("week_t", {"repeat": "week"}),
                  ("kept_t", {"repeat": "always", "target": "task_session"}),
                  day=4, keep=10, day_keep={5: 20}, concurrent=1, panic=True, panic_max=5)
    mrt = e.machine_rts[e.store.config.machines[0].id]
    release = asyncio.Event()

    async def hold(session, text, label, on_wait=None, header="", timeout=None, effort=""):
        await release.wait()
        return "ok"

    mrt.ask = hold
    e.usage.resets, e.usage.used, e.usage.now = mon_reset, 40.0, sat_late   # 60% left vs 20% goal -> panic 5 slots
    await nw.tick(sat_late)
    await asyncio.sleep(0)
    # Only 1 run each of once_t, week_t, kept_t (3 total, NOT 5) because none may run parallel copies of itself.
    assert [e.scheduler.running_count(t.id) for t in e.store.config.tasks] == [1, 1, 1]
    release.set()
    await _settle(e.scheduler)


async def test_session_reserve_and_sleep_burn_window(tmp_path):
    mon_reset = at("2026-12-28T09:00")
    e, nw = setup(tmp_path, ("a", {}), day=4, keep=10, session_keep=25,
                  session_burn=True, session_burn_start="23:00", session_burn_end="07:00", panic=False)
    e.usage.resets, e.usage.used, e.usage.session = mon_reset, 40.0, 80.0   # 20% session left (< 25% reserve)
    t_2255 = at("2026-12-26T22:55")
    t_2300 = at("2026-12-26T23:00")
    assert await tick(e, nw, t_2255) == []
    st = nw.look("claude", nw.accounts("claude")[("claude", "a@b")], t_2255)
    assert st["state"] == "session" and st["session_keep"] == 25 and st["session_resume"] == t_2300
    assert next(iter(nw.again.values())) == t_2300
    # At 23:05 (inside sleep burn window): session_keep drops to 0% -> runs!
    assert await tick(e, nw, at("2026-12-26T23:05")) == ["a"]
    st_burn = nw.look("claude", nw.accounts("claude")[("claude", "a@b")], at("2026-12-26T23:05"))
    assert st_burn["session_burning"] is True and st_burn["session_keep"] == 0
    # At 00:10 with 5% session left: still allowed inside sleep window.
    e.usage.session = 95.0
    assert await tick(e, nw, at("2026-12-27T00:10")) == ["a"]
    # At 01:15 with 0% session left: exhausted, stops even in sleep window.
    e.usage.session = 100.0
    assert await tick(e, nw, at("2026-12-27T01:15")) == []
    # At 07:05 (after sleep window ends) with 20% session left: blocked again by 25% reserve.
    e.usage.session = 80.0
    assert await tick(e, nw, at("2026-12-27T07:05")) == []


async def test_review_regressions_effort_merge_pruning_and_bounds(tmp_path):
    import asyncio
    from telerouter.agents.machine import NEW_NAME_RE
    from telerouter.scheduler import _panic_model_for

    # 1. Antigravity -xhigh / -low models rewrite to medium/high during panic (never xhigh).
    assert _panic_model_for("antigravity", "gemini-4-neon-xhigh", "high") == "gemini-4-neon-high"
    assert _panic_model_for("antigravity", "gemini-4-neon-low", "medium") == "gemini-4-neon-medium"
    assert _panic_model_for("claude", "claude-opus-5-5", "high") == "claude-opus-5-5"

    # 2. Legacy enabled rules default panic=False on upgrade.
    assert NoWasteRule.model_validate({"enabled": True, "keep": 20, "concurrent": 1}).panic is False

    # 3. Weekly panic bounded by today's reserve (51% left, 50% daily floor, 10% weekly -> max 1 session, not 4).
    mon_reset = at("2026-12-27T01:30")
    sat_late = at("2026-12-26T23:30")
    e, nw = setup(tmp_path, ("p", {}), day=4, keep=10, day_keep={5: 50}, panic=True, panic_max=5)
    e.usage.resets, e.usage.used, e.usage.now = mon_reset, 49.0, sat_late
    await e.usage.read_limits(True)
    st = nw.look("claude", nw.accounts("claude")[("claude", "a@b")], sat_late)
    assert st["panic"]["slots"] <= 1

    # 4. panic_plan honors panic_max and never inflates above runs_needed or panic_max.
    r10 = NoWasteRule(enabled=True, keep=10, count=1, concurrent=10, panic=True, panic_max=5)
    assert panic_plan(10.0, 1800, 5.0, 900, r10, False, normal_slots=1)[1] == 2
    r2 = NoWasteRule(enabled=True, keep=10, count=1, concurrent=4, panic=True, panic_max=2)
    assert panic_plan(40.0, 1800, 5.0, 900, r2, False, normal_slots=1)[1] == 2
    # 5 min before reset with 30m avg run: refuses to burst into new week.
    assert panic_plan(40.0, 300, 4.0, 1800, r10, False, is_reset_deadline=True)[0] is False

    # 5. Weekly task runs at most ONCE when resets_at is None.
    e_wk, nw_wk = setup(tmp_path, ("wk", {"repeat": "week"}), day=4, keep=10, day_keep={5: 20}, panic=True)
    e_wk.usage.resets, e_wk.usage.used = None, 0.0
    assert await tick(e_wk, nw_wk, at("2026-12-26T23:30")) == ["wk"]
    assert await tick(e_wk, nw_wk, at("2026-12-26T23:30:30")) == []

    # 6. Cold-start two machines sharing one subscription merge BEFORE launching (panic_max=3 -> 3 total, not 6).
    e2, nw2 = setup(tmp_path, ("t1", {}), day=4, keep=10, day_keep={5: 20}, panic=True, panic_max=3)
    m2 = Machine(name="two", host="h2", username="u")
    e2.store.config.machines.append(m2)
    e2.machine_rts[m2.id] = type(next(iter(e2.machine_rts.values())))(m2)
    e2.store.config.tasks.append(ScheduledTask(name="t2", prompt="p", schedule="nowaste", target="new_session", machine_id=m2.id))
    rel = asyncio.Event()
    for mrt in e2.machine_rts.values():
        async def hold(session, text, label, on_wait=None, header="", timeout=None, effort="", _rel=rel):
            await _rel.wait()
            return "ok"
        mrt.ask = hold
    async def dual_read(refresh):
        for src in ("u@h:22", "u@h2:22"):
            e2.usage.limits[(src, "claude")] = {"email": "shared@x", "error": "", "windows": [
                {"id": "five_hour", "kind": "session", "used": 0.0, "resets_at": None},
                {"id": "seven_day", "kind": "weekly", "used": 40.0, "resets_at": at("2026-12-28T09:00") * 1000}]}
            e2.usage.read_at[(src, "claude")] = at("2026-12-26T23:30")
    e2.usage.read_limits = dual_read
    await nw2.tick(at("2026-12-26T23:30"))
    await asyncio.sleep(0)
    assert sum(e2.scheduler.running_count(t.id) for t in e2.store.config.tasks) == 3
    rel.set()
    await _settle(e2.scheduler)

    # 7. Long task name parallel sessions <= 40 chars (NEW_NAME_RE) and concurrent _prune never raises ValueError.
    e3, nw3 = setup(tmp_path, ("Find untested code and write thorough tests", {"keep_sessions": 1}),
                    day=4, keep=10, day_keep={5: 20}, panic=True, panic_max=3)
    t3 = e3.store.config.tasks[0]
    mrt3 = e3.machine_rts[e3.store.config.machines[0].id]
    e3.scheduler.st(t3.id)["sessions"] = ["old1", "old2", "old3"]
    mrt3.sessions.extend(["old1", "old2", "old3"])
    orig_kill = mrt3.kill_session
    async def slow_kill(name):
        await asyncio.sleep(0.01)
        await orig_kill(name)
    mrt3.kill_session = slow_kill
    e3.usage.resets, e3.usage.used, e3.usage.now = at("2026-12-28T09:00"), 40.0, at("2026-12-26T23:30")
    await nw3.tick(at("2026-12-26T23:30"))
    await _settle(e3.scheduler)
    runs3 = e3.scheduler.st(t3.id)["runs"]
    assert len(runs3) == 3 and all(r["status"] == "ok" for r in runs3)
    assert all(NEW_NAME_RE.fullmatch(r["session"]) for r in runs3)

    # 8. next_resume finds intraday start (Friday 12:00) instead of skipping to Saturday.
    fri_noon = at("2027-01-01T12:00")
    r_noon = NoWasteRule(enabled=True, day=4, time="12:00", keep=10, day_keep={5: 20})
    assert next_resume(at("2027-01-03T09:00"), at("2026-12-26T15:00"), 20.0, r_noon, TZ) == (fri_noon, 10)
