import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from telerouter.budget import Budget, BudgetStop, allowance, baseline, training
from telerouter.scheduler import Scheduler
from .test_tasks import _Eng, _settle, task


def fixture(path, *values):
    e = _Eng(path)
    e.jarvis.conn = object()
    reset = int(time.time() + 3600) * 1000
    e.usage = SimpleNamespace(cfg=SimpleNamespace(enabled=True), task_limits=AsyncMock(side_effect=[
        {"windows": [{"id": "seven_day", "kind": "weekly", "used": v, "resets_at": reset}]} for v in values]))
    return Scheduler(e)


async def test_week_persists_ignores_idle_usage_and_blocks_manual_run(tmp_path):
    t = task(run_limit_pct=10, week_limit_pct=8)
    s = fixture(tmp_path, 42, 46, 57, 61, 65)
    for trigger in ("manual", "schedule"):
        r = s.run_now(t, trigger)
        await _settle(s)
        assert r["status"] == "ok" and r["run_used"] == 4
        s = Scheduler(s.engine)
    r = s.run_now(t)
    await _settle(s)
    assert r["status"] == "budget" and r["week_used"] == 8
    assert len(s.engine.jarvis.asked) == 2


async def test_disabled_tracking(tmp_path):
    s = fixture(tmp_path)
    s.engine.usage.cfg.enabled = False
    r = s.run_now(task(run_limit_pct=1))
    await _settle(s)
    assert r["status"] == "budget" and not s.engine.jarvis.asked


async def test_adaptive_and_reset(tmp_path):
    s = fixture(tmp_path, 40, 52, 53, 2, 3)
    t = task(run_limit_pct=10, week_limit_pct=20, adaptive_budget=True)
    r = {}
    budget = Budget(s, t, r)
    await budget.sample()
    budget.history.extend([4, 6] * 10)
    await budget.sample()
    assert r["budget_extra"] == 5 and r["week_used"] == 12
    await budget.sample()
    s.st(t.id)["budgets"][budget.key]["reset"] = time.time() - 1
    with pytest.raises(BudgetStop, match="Run budget"):
        await budget.sample()
    assert r["run_used"] == 15 and r["week_used"] == 2
    await budget.sample(final=True)


async def test_interrupt(tmp_path, monkeypatch):
    s = fixture(tmp_path, 40, 50, 51)
    stopped = asyncio.Event()

    async def work(*args):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def poll(*args, **kwargs):
        await asyncio.sleep(0)
        return set(), set()

    monkeypatch.setattr(asyncio, "wait", poll)
    s._execute = work
    r = s.run_now(task(run_limit_pct=10))
    await _settle(s)
    assert stopped.is_set() and r["status"] == "budget" and r["week_used"] == 11


def test_spike_scales_with_evidence():
    bonuses = [allowance(*baseline([5] * count), 10, 10) for count in (2, 3, 5, 10, 20)]
    assert bonuses[0] == 0 and bonuses[-1] == 5
    assert all(a < b for a, b in zip(bonuses, bonuses[1:]))
    assert baseline([1, 9] * 10)[1] == 0
    assert baseline([0] * 10)[1] == 0
    assert baseline([5] * 8 + [9, 10])[1] < baseline([5] * 10)[1]
    assert allowance(*baseline([6] * 20), 10, 10) == 0
    assert allowance(*baseline([6] * 20), 10, 12) == 5


@pytest.mark.parametrize("cost", [5, 9])
async def test_edit_recovers_or_relearns_without_resetting_week(tmp_path, cost):
    s = fixture(tmp_path, 0, 5, 5, 5 + cost, 20, 20 + cost, 40, 40 + cost, 60, 60 + cost)
    t = task(week_limit_pct=80, adaptive_budget=True)
    s.run_now(t)
    await _settle(s)
    ledger = next(iter(s.st(t.id)["budgets"].values()))
    ledger["history"] = [5] * 20
    s._save()
    t.prompt = "New instructions"
    scores = []
    for i in range(4):
        s = Scheduler(s.engine)
        r = s.run_now(t)
        await _settle(s)
        scores.append(r["budget_confidence"])
        assert r["week_used"] == 5 + (i + 1) * cost
    assert scores[0] == 0
    assert r["budget_median"] == cost
    if cost == 5:
        assert 0 < scores[1] < scores[2] < scores[3] == 100
    else:
        assert scores == [0, 0, 0, 51]
    assert t.prompt not in s.path.read_text()


def test_old_history_and_model_change():
    ledger = {"model": "m", "history": [5] * 20}
    assert training(ledger, "m", "edited") == ([], [5] * 20)
    assert training(ledger, "other", "edited") == ([], [])


async def test_weekly_cap_wins_over_spike(tmp_path):
    s = fixture(tmp_path, 40, 52)
    r = {}
    b = Budget(s, task(run_limit_pct=10, week_limit_pct=12, adaptive_budget=True), r)
    await b.sample()
    b.history.extend([5] * 20)
    with pytest.raises(BudgetStop, match="Weekly task"):
        await b.sample()
    assert not r["budget_extra"]


async def test_reset_between_runs(tmp_path):
    s = fixture(tmp_path, 10, 18, 22, 25)
    t = task(week_limit_pct=8)
    b = Budget(s, t, {})
    await b.sample()
    await b.sample(final=True)
    s.st(t.id)["budgets"][b.key]["reset"] = time.time() - 1
    r = s.run_now(t)
    await _settle(s)
    assert r["status"] == "ok" and r["week_used"] == 3


@pytest.mark.parametrize("model,expected", [("gemini-pro", 3), ("claude-opus", 7), ("gpt-x", 7)])
async def test_antigravity_group(tmp_path, model, expected):
    s = fixture(tmp_path)
    m = s.engine.store.config.machines[0]
    m.agent_kind = "antigravity"
    s.engine.machine_rts[m.id].conn = object()
    s.engine.usage.task_limits = AsyncMock(return_value={"windows": [
        {"id": prefix + kind, "group": group, "kind": kind, "used": value,
         "resets_at": (time.time() + 3600) * 1000}
        for prefix, group, value in [("gemini-", "gemini", 3), ("3p-", "other", 7)]
        for kind in ("session", "weekly")]})
    t = task(target="new_session", machine_id=m.id, model=model, week_limit_pct=10)
    assert (await Budget(s, t, {}).read())[1] == expected


async def test_nowaste_budget_respects_day_keep_and_antigravity_rounding(tmp_path, monkeypatch):
    import datetime as dt
    from zoneinfo import ZoneInfo

    fri = dt.datetime(2026, 12, 25, 23, 55, tzinfo=ZoneInfo("UTC")).timestamp()
    sat = dt.datetime(2026, 12, 26, 0, 5, tzinfo=ZoneInfo("UTC")).timestamp()
    now = [fri]
    monkeypatch.setattr(time, "time", lambda: now[0])

    # 1. Friday keep 55% with Antigravity float noise ((1 - 0.55) * 100 = 44.99999999999999).
    ag_used_55_left = (1.0 - 0.55) * 100.0
    s = fixture(tmp_path, 40.0, ag_used_55_left)
    m = s.engine.store.config.machines[0]
    s.engine.machine_rts[m.id].conn = object()
    nw = s.engine.store.config.usage.no_waste
    nw.timezone = "UTC"
    nw.claude.enabled = True
    nw.claude.keep = 10
    nw.claude.day_keep = {4: 55, 5: 30}
    t = task(schedule="nowaste", target="new_session", machine_id=m.id, run_limit_pct=30)
    b = Budget(s, t, {})
    await b.sample()
    with pytest.raises(BudgetStop, match="No waste reserve"):
        await b.sample()

    # 2. Crossing midnight into Saturday (keep 30%): 55% left is now well above reserve.
    now[0] = sat
    s2 = fixture(tmp_path, ag_used_55_left, 70.0)
    m2 = s2.engine.store.config.machines[0]
    s2.engine.machine_rts[m2.id].conn = object()
    nw2 = s2.engine.store.config.usage.no_waste
    nw2.timezone = "UTC"
    nw2.claude.enabled = True
    nw2.claude.keep = 10
    nw2.claude.day_keep = {4: 55, 5: 30}
    b2 = Budget(s2, task(schedule="nowaste", target="new_session", machine_id=m2.id, run_limit_pct=50), {})
    await b2.sample()
    with pytest.raises(BudgetStop, match="No waste reserve"):
        await b2.sample()


async def test_budget_session_reserve_sleep_window_and_early_reset(tmp_path, monkeypatch):
    import datetime as dt
    from zoneinfo import ZoneInfo

    t_2230 = dt.datetime(2026, 12, 26, 22, 30, tzinfo=ZoneInfo("UTC")).timestamp()
    t_2315 = dt.datetime(2026, 12, 26, 23, 15, tzinfo=ZoneInfo("UTC")).timestamp()
    now = [t_2230]
    monkeypatch.setattr(time, "time", lambda: now[0])

    s = _Eng(tmp_path)
    m = s.store.config.machines[0]
    s.machine_rts[m.id].conn = object()
    reset = int(t_2230 + 36000) * 1000
    s.usage = SimpleNamespace(cfg=SimpleNamespace(enabled=True), task_limits=AsyncMock(side_effect=[
        {"windows": [{"id": "five_hour", "kind": "session", "used": 80.0, "resets_at": None},
                     {"id": "seven_day", "kind": "weekly", "used": 20.0, "resets_at": reset}]},
        {"windows": [{"id": "five_hour", "kind": "session", "used": 80.0, "resets_at": None},
                     {"id": "seven_day", "kind": "weekly", "used": 20.0, "resets_at": reset}]},
        # Early reset credit clears resets_at to None and used to 0:
        {"windows": [{"id": "five_hour", "kind": "session", "used": 0.0, "resets_at": None},
                     {"id": "seven_day", "kind": "weekly", "used": 0.0, "resets_at": None}]},
    ]))
    sched = Scheduler(s)
    nw = s.store.config.usage.no_waste
    nw.timezone = "UTC"
    nw.claude.enabled = True
    nw.claude.keep = 10
    nw.claude.session_keep = 25
    nw.claude.session_burn = True
    nw.claude.session_burn_start = "23:00"
    nw.claude.session_burn_end = "07:00"
    t = task(schedule="nowaste", target="new_session", machine_id=m.id, week_limit_pct=50)
    with pytest.raises(BudgetStop, match="Session reserve"):
        await Budget(sched, t, {}).sample()
    # Inside sleep burn window (23:15): 20% session left is allowed, and subsequent early reset to 0%/None succeeds.
    now[0] = t_2315
    b = Budget(sched, t, {})
    await b.sample()
    await b.sample()
    assert sched.st(t.id)["budgets"][b.key]["week"] == 0


async def test_parallel_budget_workers_track_reset_independently(tmp_path, monkeypatch):
    t0 = 1_800_000_000.0
    now = [t0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    s = fixture(tmp_path)
    r1 = (t0 + 60) * 1000
    r2 = (t0 + 7 * 86400) * 1000
    s.engine.usage.task_limits = AsyncMock(side_effect=[
        {"windows": [{"id": "seven_day", "kind": "weekly", "used": 70.0, "resets_at": r1}]},
        {"windows": [{"id": "seven_day", "kind": "weekly", "used": 70.0, "resets_at": r1}]},
        {"windows": [{"id": "seven_day", "kind": "weekly", "used": 4.0, "resets_at": r2}]},
        {"windows": [{"id": "seven_day", "kind": "weekly", "used": 4.0, "resets_at": r2}]},
    ])
    t = task(run_limit_pct=10)
    b1, b2 = Budget(s, t, {}), Budget(s, t, {})
    await b1.sample()
    await b2.sample()
    now[0] = t0 + 120
    await b1.sample()
    await b2.sample()
    assert b1.used == 4.0 and b2.used == 4.0
