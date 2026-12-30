"""Per-task budgets in percentage points of the provider's weekly window."""
import asyncio
import hashlib
import statistics
import time

from .nowaste import (AG_GROUPS, effective_keep, effective_session_keep, quota_group, quota_key,
                      quota_windows, remaining_pct)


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


def training(ledger, model, prompt):
    """Keep one previous prompt as a reference without storing request text."""
    digest = hashlib.sha256(prompt.strip().encode()).hexdigest()
    if ledger.get("model") != model:
        ledger.update(model=model, history=[], previous=[])
    if ledger.get("prompt_hash") != digest:
        ledger.update(prompt_hash=digest, previous=ledger.get("history", []), history=[])
    return ledger["history"], ledger.get("previous", [])


def similar(previous, typical):
    old = statistics.median(previous)
    return old > 0 and abs(old - typical) <= old * .2


def baseline(history, previous=()):
    """Return typical usage and a 0–1 confidence score, independent of the current run."""
    if not history:
        return 0, 0
    typical = statistics.median(history)
    if typical <= 0:
        return 0, 0
    # A prompt edit discounts past evidence. Matching results restore it in
    # thirds. A changed median learns entirely from the new prompt.
    weight = 0
    if previous and similar(previous, typical):
        weight = min(1, len(history) / 3)
    count = len(history) + weight * len(previous)
    if count < 3:
        return typical, 0

    def consistent(values):
        return sum(abs(x - typical) <= typical * .3 for x in values)

    share = (consistent(history) + weight * consistent(previous)) / count
    # Reward repeatability and sample size separately. No bonus if at most
    # half the evidence agrees. Diminishing returns up to 20 effective runs.
    confidence = min(1, 1.2 * count / (count + 4)) * max(0, 2 * share - 1)
    if previous and len(history) < 3:
        confidence *= len(history) / 3
    return typical, confidence


def allowance(typical, confidence, limit, used):
    if not limit or used < limit or used < 2 * typical:
        return 0
    maximum = min(typical, limit / 2, 100 - limit)
    bonus = min(maximum, round(maximum * confidence, 3))
    return bonus if used < limit + bonus else 0


class Budget:
    def __init__(self, scheduler, task, run):
        self.scheduler, self.task, self.run = scheduler, task, run
        engine = scheduler.engine
        obj, self.group = target(engine.store, task)
        self.provider = "antigravity" if self.group in AG_GROUPS else self.group
        self.runtime = (engine.agents if task.target == "agent" else engine.machine_rts).get(obj.id)
        self.source = f"{obj.username}@{obj.host}:{obj.port}"
        nw_model = getattr(engine.store.config.usage.no_waste, self.group).model if task.schedule == "nowaste" else ""
        self.model = obj.model if task.target == "agent" else (task.model or nw_model or obj.new_session_model)
        self.key = None
        self.used = self.extra = 0
        self.last = None
        self.reset = None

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
                session_used = session["used"] if session else None
                return key, used, reset, session_used
            except Exception:
                if attempt:
                    raise BudgetStop("Weekly quota unavailable after two checks.") from None
                await asyncio.sleep(2)

    async def sample(self, final=False):
        key, value, reset, session_used = await self.read()
        t, r = self.task, self.run
        if self.scheduler.running_count(t.id) > 1:
            r["parallel"] = True
        first = self.key is None
        if not first and key != self.key:
            raise BudgetStop("Subscription changed during the run.")
        self.key = key
        ledger = self.scheduler.st(t.id).setdefault("budgets", {}).setdefault(key, {})
        old_reset = ledger.get("reset", 0)
        now = time.time()
        early_reset = (
            old_reset
            and reset != old_reset
            and (
                old_reset <= now
                or (reset == 0 and value == 0)
                or (reset > old_reset + 3600 and value < ledger.get("last", value + 1))
            )
        )
        if early_reset:
            ledger.update(week=0, last=value if first else 0)
            if not first:
                self.last = 0
        elif old_reset and not reset:
            raise BudgetStop("Weekly reset time unavailable.")
        if not first and self.reset and reset != self.reset:
            # Another parallel sibling may have already updated ledger["reset"] before we noticed the rollover.
            self.last = 0
        ledger["reset"] = reset
        self.reset = reset
        # A missing final sample or a restart leaves an open interval. Reconcile
        # it conservatively on the next start, without charging ordinary idle gaps.
        last = ledger.get("last", value)
        delta = round(max(0, value - last), 6)
        ledger["week"] = round(ledger.get("week", 0) + delta, 6)
        ledger["last"] = max(value, last)
        if first:
            self.last = value
        else:
            run_delta = round(max(0, value - self.last), 6)
            self.used = round(self.used + run_delta, 6)
            self.last = max(value, self.last)
        if first:
            self.history, self.previous = training(ledger, self.model, t.prompt)
        typical, confidence = baseline(self.history, self.previous)
        if t.adaptive_budget:
            r.update(budget_median=typical, budget_confidence=round(100 * confidence))
        room = not t.week_limit_pct or ledger["week"] < t.week_limit_pct
        if not final and t.adaptive_budget and not self.extra and room:
            self.extra = allowance(typical, confidence, t.run_limit_pct, self.used)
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
            nw = self.scheduler.engine.store.config.usage.no_waste
            rule = getattr(nw, self.group)
            if rule.enabled and remaining_pct(value) <= effective_keep(rule, now, nw.timezone):
                reason = "No waste reserve reached"
            elif rule.enabled and session_used is not None and remaining_pct(session_used) <= effective_session_keep(rule, now, nw.timezone):
                reason = "Session reserve reached"
        if value >= 100:
            reason = "Subscription quota exhausted"
        if final and reason:
            r["budget_note"] = reason + " at the final check."
        if (final or (first and reason)) and self.scheduler.running_count(t.id) <= 1:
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
        if self.task.id in self.scheduler.state and not self.extra and not self.run.get("budget_note") and not self.run.get("parallel"):
            self.history.append(self.used)
            del self.history[:-20]
            ledger = self.scheduler.st(self.task.id)["budgets"][self.key]
            if len(self.history) == 3 and ledger.get("previous"):
                # Settle the comparison once. Don't reintroduce obsolete data
                # if a harder task happens to drift back months later.
                old = ledger.pop("previous")
                typical = statistics.median(self.history)
                if similar(old, typical):
                    self.history[:] = (old + self.history)[-20:]
        return result
