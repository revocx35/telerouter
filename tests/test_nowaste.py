"""No waste tasks: when a round starts, when it does not, whose turn it is, and the API."""
import datetime as dt
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from telerouter.cron import describe
from telerouter.models import Machine, NoWasteRule, NoWasteSettings, ScheduledTask
from telerouter.nowaste import NoWaste, period_start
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
        e.store.config.tasks.append(ScheduledTask(name=name, prompt="p", schedule="nowaste", target="new_session",
                                                  machine_id=m.id, **kw))
    return e, NoWaste(e)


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
                {"concurrent": 0}, {"concurrent": 11}):
        with pytest.raises(ValueError):
            NoWasteRule(**bad)


def test_api(c):  # noqa: F811
    url, body = "/api/usage/no-waste", {"timezone": TZ, "claude": {"enabled": True, "keep": 30}}
    assert c.get(url).status_code == 401
    h = {"X-CSRF-Token": setup_admin(c)}
    assert c.put(url, json=body).status_code == 403
    assert c.get(url).json()["rules"]["claude"]["enabled"] is False         # off until the owner turns it on
    assert c.put(url, json=body, headers=h).json()["rules"]["claude"]["keep"] == 30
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
