"""Per-task budgets in percentage points of the provider's weekly window."""
import asyncio
import statistics
import time

from .nowaste import AG_GROUPS, quota_group, quota_key, quota_windows


class BudgetStop(Exception):
    pass


def target(store, task):
    if task.target == "agent":
        obj = store.agent(task.agent_id) if task.agent_id else store.default_agent()
        group = obj and quota_group(obj.kind, obj.model)
    else:
        obj = store.machine(task.machine_id)
        group = obj and quota_group(obj.agent_kind, task.model or obj.new_session_model)
    if not group:
        raise BudgetStop("Choose Claude, Codex or Antigravity with a known Gemini, Claude or GPT model.")
    return obj, group


def allowance(history, limit, used):
    """One bounded extension for a clear outlier against a stable recent baseline."""
    if len(history) < 20 or not limit or used < limit:
        return 0
    typical = statistics.median(history)
    if typical <= 0 or used < 2 * typical:
        return 0
    if sum(abs(x - typical) <= typical * .3 for x in history) < 16:
        return 0
    return min(typical, limit / 2, 100 - limit)


class Budget:
    def __init__(self, scheduler, task, run):
        self.scheduler, self.task, self.run = scheduler, task, run
        engine = scheduler.engine
        obj, self.group = target(engine.store, task)
        self.provider = "antigravity" if self.group in AG_GROUPS else self.group
        self.runtime = (engine.agents if task.target == "agent" else engine.machine_rts).get(obj.id)
        self.source = f"{obj.username}@{obj.host}:{obj.port}"
        self.model = obj.model if task.target == "agent" else task.model or obj.new_session_model
        self.key = None
        self.used = self.extra = 0

    async def read(self):
        usage = self.scheduler.engine.usage
        if not usage.cfg.enabled:
            raise BudgetStop("Usage tracking is disabled.")
        for attempt in range(2):
            try:
                conn = self.runtime.conn
                data = await asyncio.wait_for(usage.task_limits(conn, self.provider), 15)
                week, session = quota_windows(self.group, data["windows"])
                if data.get("error") or not week or (self.group in AG_GROUPS and not session):
                    raise ValueError
                used = week["used"]
                reset = (week["resets_at"] or 0) / 1000
                if not 0 <= used <= 100 or (reset <= time.time() and (reset or used)):
                    raise ValueError
                account = data.get("email", "").lower() or self.source
                key = quota_key(self.group, account)
                return key, used, reset
            except Exception:
                if attempt:
                    raise BudgetStop("Weekly quota unavailable after two checks.") from None
                await asyncio.sleep(2)

    async def sample(self, final=False):
        key, value, reset = await self.read()
        t, r = self.task, self.run
        first = self.key is None
        if not first and key != self.key:
            raise BudgetStop("Subscription changed during the run.")
        self.key = key
        ledger = self.scheduler.st(t.id).setdefault("budgets", {}).setdefault(key, {})
        old_reset = ledger.get("reset", 0)
        if old_reset and old_reset <= time.time() and reset != old_reset:
            ledger.update(week=0, last=value if first else 0)
        elif old_reset and not reset:
            raise BudgetStop("Weekly reset time unavailable.")
        ledger["reset"] = reset
        # A missing final sample or a restart leaves an open interval. Reconcile
        # it conservatively on the next start, without charging ordinary idle gaps.
        last = ledger.get("last", value)
        delta = round(max(0, value - last), 6)
        ledger["week"] = round(ledger.get("week", 0) + delta, 6)
        ledger["last"] = max(value, last)
        if not first:
            self.used = round(self.used + delta, 6)
        if ledger.get("model") != self.model:
            ledger.update(model=self.model, history=[])
        history = ledger.setdefault("history", [])
        self.history = history
        room = not t.week_limit_pct or ledger["week"] < t.week_limit_pct
        if not final and t.adaptive_budget and not self.extra and room:
            self.extra = allowance(history, t.run_limit_pct, self.used)
        r.update(run_used=self.used, week_used=ledger["week"], week_reset=reset, budget_extra=self.extra)
        remaining = []
        reason = ""
        if t.run_limit_pct:
            remaining.append(t.run_limit_pct + self.extra - self.used)
            if remaining[-1] <= 0:
                reason = "Run budget reached"
        if t.week_limit_pct:
            remaining.append(t.week_limit_pct - ledger["week"])
            if not room:
                reason = "Weekly task budget reached"
        if t.schedule == "nowaste":
            rule = getattr(self.scheduler.engine.store.config.usage.no_waste, self.group)
            if rule.enabled and 100 - value <= rule.keep:
                reason = "No waste reserve reached"
        if value >= 100:
            reason = "Subscription quota exhausted"
        if final and reason:
            r["budget_note"] = reason + " at the final check."
        if final or (first and reason):
            ledger.pop("last", None)
        self.scheduler._save()
        if reason and not final:
            raise BudgetStop(reason)
        return 10 if min(remaining) <= 2 else 30

    async def execute(self):
        delay = await self.sample()
        work = asyncio.create_task(self.scheduler._execute(self.task, self.run))
        try:
            while not work.done():
                done, _ = await asyncio.wait([work], timeout=delay)
                if not done:
                    try:
                        delay = await self.sample()
                    except BudgetStop:
                        # A reply may have arrived while the provider was answering.
                        if not work.done():
                            raise
            result = work.result()
        finally:
            if not work.done():
                work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            try:
                if self.task.id in self.scheduler.state:
                    await self.sample(final=True)
            except BudgetStop as exc:
                self.run["budget_note"] = str(exc) + " Final usage unconfirmed."
        if not self.extra and not self.run.get("budget_note"):
            self.history.append(self.used)
            del self.history[:-20]
        return result
