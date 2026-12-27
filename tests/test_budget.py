import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from telerouter.budget import Budget, BudgetStop, allowance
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


def test_spike_requires_stable_history():
    assert allowance([5] * 19, 10, 12) == 0
    assert allowance([1, 9] * 10, 10, 12) == 0
    assert allowance([6] * 20, 10, 10) == 0
    assert allowance([6] * 20, 10, 12) == 5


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
