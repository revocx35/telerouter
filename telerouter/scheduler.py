"""Scheduled tasks: a prompt that runs on a schedule, in one of three places.

* agent:        typed into an agent telerouter runs (Jarvis), in its ongoing conversation.
* new_session:  a new tmux session with a fresh agent for every run (`<task>-MMDD-HHMM`); the sessions of
                the last `keep_sessions` runs stay open for the owner to look at, older ones are closed.
* task_session: one tmux session the task keeps (`task-<name>`), started on the first run. Above the
                task's advised context size the agent gets a gentle reminder after a run: it may answer
                TELEROUTER_CLEAR / TELEROUTER_COMPACT: <keep>, and telerouter types /clear or /compact
                (Hermes: /new or /compress).

Run state (next run, recent runs, the task's sessions) lives in /data/tasks.json, not in config.json.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
import secrets
import time
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from .agents.runtime import AgentError, Source
from .budget import Budget, BudgetStop
from .cron import describe, next_run
from .models import ScheduledTask, task_slug
from .store import write_private

if TYPE_CHECKING:
    from .engine import Engine

log = logging.getLogger("telerouter.tasks")

TICK_S = 15
CATCHUP_S = 15 * 60          # a run missed while telerouter was down runs late if it is this recent
RUNS_KEPT = 20
REPLY_MAX = 4000
REMIND_AGAIN = 0.1           # after "keep it", remind again once the context grew by 10% of the limit
REMINDER_TIMEOUT = 300

REMINDER = (
    "Just a gentle note from telerouter, nothing you have to do: your context is now about {now}k tokens, "
    "above the {limit}k advised for this scheduled task. If you are not in the middle of something and you "
    "don't think you need the earlier conversation any more, you can free it up: reply with a line that says "
    "only TELEROUTER_CLEAR to start fresh, or TELEROUTER_COMPACT: <what to keep> to keep a summary. Save "
    "anything worth remembering (for example in a notes file in this folder) before clearing. If you would "
    "rather keep your context, that's completely fine: just reply \"keeping it\". No need to tell anyone about "
    "this note.")
_CLEAR_RE = re.compile(r"^\W*TELEROUTER_CLEAR\W*$", re.M)
_COMPACT_RE = re.compile(r"^\W*TELEROUTER_COMPACT\b[:\s]*(.*)$", re.M)


def _why(e: BaseException) -> str:
    """A readable error: asyncio's TimeoutError has no message (the run page used to say just "TimeoutError")."""
    if isinstance(e, asyncio.TimeoutError):
        return "the machine did not answer an SSH command in time (busy, frozen by a backup, or unreachable)"
    return str(e) or e.__class__.__name__


def reminder_answer(reply: str) -> tuple[str, str]:
    """('clear' | 'compact' | 'keep', what to keep) from the agent's answer to the reminder."""
    if _CLEAR_RE.search(reply or ""):
        return "clear", ""
    m = _COMPACT_RE.search(reply or "")
    if m:
        return "compact", m.group(1).strip().strip("`*").strip()[:500]
    return "keep", ""


_AG_EFFORT_RE = re.compile(r"-(low|medium|high|xhigh)$", re.I)
_UNSET = object()


def _panic_model_for(kind: str, model: str, effort: str) -> str:
    """For Antigravity models carrying an explicit effort suffix (e.g. -xhigh or -low), rewrite it to the
    requested panic effort (`medium` or `high`) so the effort ceiling is strictly enforced."""
    if kind == "antigravity" and effort in ("medium", "high") and model and _AG_EFFORT_RE.search(model):
        return _AG_EFFORT_RE.sub(f"-{effort}", model)
    return model


class Scheduler:
    def __init__(self, engine: "Engine"):
        self.engine = engine
        self.path = engine.store.dir / "tasks.json"
        self.state: dict[str, dict] = self._load()
        self.running: dict[str, asyncio.Task] = {}
        self.active_runs: dict[str, set[asyncio.Task]] = {}
        self._claimed_sessions: set[str] = set()
        self._live_sessions: dict[str, set[str]] = {}
        self._live_runs: dict[str, set[str]] = {}
        self._prune_locks: dict[str, asyncio.Lock] = {}

    def running_count(self, tid: str) -> int:
        active = self.active_runs.get(tid)
        if active:
            return len(active)
        return 1 if tid in self.running else 0

    def active_sessions(self, tid: str) -> set[str]:
        return set(self._live_sessions.get(tid, ())) | {
            r["session"] for r in self.st(tid)["runs"]
            if r.get("status") == "running" and r.get("session")}

    def _drop_running(self, tid: str, task: asyncio.Task | None) -> None:
        runs = self.active_runs.get(tid)
        if runs is not None:
            if task is not None:
                runs.discard(task)
            if runs:
                self.running[tid] = next(iter(runs))
                return
            self.active_runs.pop(tid, None)
        if task is None or self.running.get(tid) is task:
            self.running.pop(tid, None)

    # -- state ------------------------------------------------------------------------------------------
    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        try:
            write_private(self.path, json.dumps(self.state))
        except OSError as e:
            log.warning("could not write tasks.json: %s", e)

    def st(self, tid: str) -> dict:
        s = self.state.setdefault(tid, {})
        s.setdefault("runs", [])
        s.setdefault("sessions", [])
        s.setdefault("next", None)
        s.setdefault("reminded", 0)
        return s

    @property
    def tasks(self) -> list[ScheduledTask]:
        return self.engine.store.config.tasks

    def task(self, tid: str) -> ScheduledTask | None:
        return next((t for t in self.tasks if t.id == tid), None)

    # -- planning ---------------------------------------------------------------------------------------
    def plan(self, t: ScheduledTask, after: float | None = None) -> None:
        """Set the next run from `after` (now) on; called when a task is created or changed."""
        s = self.st(t.id)
        s["next"] = next_run(t, after or time.time()) if t.enabled else None
        self._save()

    def forget(self, tid: str) -> None:
        self.state.pop(tid, None)
        self._save()

    def resume(self) -> None:
        """At start-up: forget removed tasks, close runs a restart cut off, re-plan missed runs."""
        now = time.time()
        known = {t.id for t in self.tasks}
        for tid in list(self.state):
            if tid not in known:
                self.state.pop(tid)
        for t in self.tasks:
            s = self.st(t.id)
            for r in s["runs"]:
                if r.get("status") == "running":            # telerouter restarted during that run
                    r.update(status="error", error="telerouter restarted during the run", ended=now)
            nxt = s["next"]
            if not t.enabled:
                s["next"] = None
            elif nxt is None or now - nxt > CATCHUP_S:
                if nxt is not None:
                    log.info("task %s: the run due %s was missed", t.name, _local(nxt, t))
                s["next"] = next_run(t, now)
        self._save()

    async def loop(self) -> None:
        while True:
            try:
                self.tick()
            except Exception:
                log.exception("scheduler tick failed")
            await asyncio.sleep(TICK_S)

    def tick(self, now: float | None = None) -> None:
        now = now or time.time()
        for t in list(self.tasks):
            s = self.st(t.id)
            if not t.enabled or s["next"] is None or s["next"] > now:
                continue
            due = s["next"]
            s["next"] = next_run(t, max(now, due))
            if t.schedule == "once":
                t.enabled = False
                self.engine.store.save()
            if t.id in self.running:
                self._record(t, {"trigger": "schedule", "status": "skipped", "started": now, "ended": now,
                                 "error": "the previous run was still going"})
                log.info("task %s: skipped, the previous run is still going", t.name)
                continue
            self.run_now(t, "schedule")
        self._save()

    def task_model(self, t: ScheduledTask) -> str:
        """Effective model for a session task: task model, else No Waste queue default model."""
        if t.model:
            return t.model
        if t.schedule == "nowaste":
            from .nowaste import quota_group
            m = self.engine.store.machine(t.machine_id)
            group = quota_group(m.agent_kind, t.model) if m else None
            if group:
                return getattr(self.engine.store.config.usage.no_waste, group).model
        return ""

    # -- running ----------------------------------------------------------------------------------------
    def run_now(self, t: ScheduledTask, trigger: str = "manual", *, allow_parallel: bool = False,
                effort: str = "", nw_reset=_UNSET) -> dict:
        existing = self.running_count(t.id)
        if existing > 0 and (not allow_parallel or t.target != "new_session"):
            raise AgentError("it is running right now")
        run = {"id": secrets.token_hex(3), "trigger": trigger, "status": "running", "started": time.time(),
               "ended": None, "where": self.where(t), "reply": "", "error": ""}
        if nw_reset is not _UNSET:
            run["nw_reset"] = nw_reset
        if existing > 0:
            run["parallel"] = True
            # Mark already-running siblings as parallel too so adaptive budget history is never contaminated.
            for r in self.st(t.id)["runs"]:
                if r.get("status") == "running":
                    r["parallel"] = True
        if effort in ("medium", "high"):
            run["effort"] = effort
        if t.target != "agent":
            m = self.engine.store.machine(t.machine_id)
            base_model = self.task_model(t)
            run["model"] = _panic_model_for(m.agent_kind if m else "", base_model, run.get("effort", ""))
        self._live_runs.setdefault(t.id, set()).add(run["id"])
        self._record(t, run)
        task = asyncio.create_task(self._run(t, run))
        self.active_runs.setdefault(t.id, set()).add(task)
        self.running[t.id] = task
        task.add_done_callback(lambda done, tid=t.id: self._drop_running(tid, done))
        self._screens(t.id)
        return run

    def _screens(self, tid: str) -> None:
        """Smart displays that show this task's summary get the new state."""
        try:
            from . import screens
            screens.task_changed(self.engine, tid)
        except Exception:
            log.exception("could not update the screens")

    def _record(self, t: ScheduledTask, run: dict) -> None:
        s = self.st(t.id)
        run.setdefault("id", secrets.token_hex(3))
        s["runs"].append(run)
        if len(s["runs"]) > RUNS_KEPT:
            # Never trim still-running entries out of history.
            active_ids = self._live_runs.get(t.id, set())
            kept_active = [r for r in s["runs"] if r.get("status") == "running" or r.get("id") in active_ids]
            finished = [r for r in s["runs"] if r not in kept_active]
            budget = max(0, RUNS_KEPT - len(kept_active))
            kept_finished = finished[-budget:] if budget else []
            keep_ids = {id(r) for r in kept_active} | {id(r) for r in kept_finished}
            s["runs"] = [r for r in s["runs"] if id(r) in keep_ids]
        self._save()

    async def _run(self, t: ScheduledTask, run: dict) -> None:
        log.info("task %s: running (%s) in %s", t.name, run["trigger"], run["where"])
        try:
            if t.run_limit_pct or t.week_limit_pct:
                reply = await Budget(self, t, run).execute()
            else:
                reply = await self._execute(t, run)
            run.update(status="ok", reply=(reply or "")[:REPLY_MAX])
            log.info("task %s: done: %s", t.name, (reply or "")[:120].replace("\n", " "))
        except BudgetStop as exc:
            if run.get("reply"):
                run.update(status="ok", context_note=f"Context maintenance stopped. {exc}")
            else:
                run.update(status="budget", error=str(exc))
        except asyncio.CancelledError:
            run.update(status="stopped", error="stopped")
            raise
        except (AgentError, OSError, asyncio.TimeoutError) as e:
            run.update(status="error", error=_why(e)[:500])
            log.warning("task %s: failed: %s", t.name, run["error"])
        except Exception as e:
            run.update(status="error", error=str(e)[:500] or e.__class__.__name__)
            log.exception("task %s: failed", t.name)
        finally:
            run["ended"] = time.time()
            self._live_runs.get(t.id, set()).discard(run.get("id", ""))
            sess = run.get("session")
            if sess and t.target == "new_session":
                self._live_sessions.get(t.id, set()).discard(sess)
            self._save()
            self._drop_running(t.id, asyncio.current_task())
            if t.target == "new_session" and len(self.st(t.id)["sessions"]) > t.keep_sessions:
                mrt = self.engine.machine_rts.get(t.machine_id)
                if mrt and mrt.state == "ready":
                    try:
                        await self._prune(t, mrt)
                    except Exception:
                        log.debug("post-run prune skipped for %s", t.name)
            nw = getattr(self.engine, "no_waste", None)
            if nw and run.get("trigger") == "nowaste" and hasattr(nw, "on_run_done"):
                nw.on_run_done(t, run)
            self._screens(t.id)
        if t.messages == "always" and run.get("status") in ("ok", "error", "budget"):
            await self._send_result(t, run)

    async def _send_result(self, t: ScheduledTask, run: dict) -> None:
        """messages: "always": the run's summary (or why it failed) to the owner's Telegram."""
        messaging = getattr(self.engine, "messaging", None)
        if not messaging:
            return
        if run["status"] == "ok":
            text = run.get("reply", "").strip() or "(the run ended without a summary)"
        elif run["status"] == "budget":
            text = run["error"]
        else:
            text = f"The run failed: {run.get('error') or 'unknown error'}"
        try:
            n = await messaging.notify(f"Scheduled task \"{t.name}\":\n{text}",
                                       f"— scheduled task · {self.where(t)}")
            run["messaged"] = n
            log.info("task %s: result sent to %d Telegram chat(s)", t.name, n)
        except Exception as ex:                     # never fail the run because the message could not go out
            run["messaged_error"] = ex.__class__.__name__   # never str(ex): a bot token can be in its URL
            log.warning("task %s: result not sent: %s", t.name, ex.__class__.__name__)
        self._save()

    def where(self, t: ScheduledTask) -> str:
        store = self.engine.store
        if t.target == "agent":
            a = store.agent(t.agent_id) if t.agent_id else store.default_agent()
            return f"{a.name if a else 'the agent'}'s conversation"
        m = store.machine(t.machine_id)
        mname = m.name if m else "?"
        if m and (getattr(m, "native", False) or m.agent_kind in ("codex", "antigravity")):
            return f"{t.tmux_name} on {mname}" if t.target == "task_session" else f"a new session on {mname}"
        if t.target == "task_session":
            return f"tmux {t.tmux_name} on {mname}"
        return f"a new tmux session on {mname}"

    def _header(self, t: ScheduledTask, run: dict) -> str:
        at = dt.datetime.fromtimestamp(run["started"], ZoneInfo(t.timezone)).strftime("%Y-%m-%d %H:%M")
        text = (f"scheduled task \"{t.name}\" ({at}): an automatic run nobody is watching. Do the task, then "
                f"end with a short summary of the result (telerouter keeps it)")
        if t.schedule == "nowaste" and t.repeat == "continuous":
            text += (". It is started again after you finish: do one complete round of it, not several, and don't "
                     "redo what an earlier round already did")
        if run.get("parallel"):
            text += (". Other sessions of this task are running in parallel: pick an independent item and avoid "
                     "editing the same files")
        rules = _rules(t)
        return text + (". " + ". ".join(rules) if rules else "")

    async def _execute(self, t: ScheduledTask, run: dict) -> str:
        e = self.engine
        timeout = t.timeout_minutes * 60
        if t.target == "agent":
            a = e.store.agent(t.agent_id) if t.agent_id else e.store.default_agent()
            rt = e.agents.get(a.id) if a else None
            if not rt:
                raise AgentError("the agent is not running")
            text = t.prompt
            rules = _rules(t, above=True)
            if rules:
                text += "\n\n(" + ". ".join(rules) + ".)"
            return await rt.ask(text, Source("schedule", f"scheduled task \"{t.name}\""), timeout=timeout)
        mrt = e.machine_rts.get(t.machine_id)
        if not mrt:
            raise AgentError("the machine is disabled or not set up")
        if mrt.state != "ready":
            raise AgentError(f"{mrt.machine.name} is not reachable ({mrt.state}{': ' + mrt.error if mrt.error else ''})")
        s = self.st(t.id)
        eff_effort = run.get("effort", "")
        base_model = run.get("model") if run.get("model") is not None else self.task_model(t)
        eff_model = _panic_model_for(mrt.machine.agent_kind, base_model, eff_effort)
        effort_kw = {"effort": eff_effort} if eff_effort else {}
        if t.target == "new_session":
            stamp = dt.datetime.fromtimestamp(run["started"], ZoneInfo(t.timezone)).strftime("%m%d-%H%M")
            base = f"{task_slug(t.name, 25)}-{stamp}"
            name = f"{base}-{run['id'][:4]}" if run.get("parallel") or base in self._claimed_sessions else base
            claimed = False
            try:
                while True:
                    while name in self._claimed_sessions:
                        name = f"{base}-{secrets.token_hex(2)}"
                    self._claimed_sessions.add(name)
                    claimed = True
                    if not await mrt.has_session(name):
                        break
                    self._claimed_sessions.discard(name)
                    claimed = False
                    name = f"{base}-{secrets.token_hex(2)}"
                await mrt.new_session(name, t.folder, by_admin=True, model=eff_model, **effort_kw)
            finally:
                if claimed:
                    self._claimed_sessions.discard(name)
            run["session"] = name
            self._live_sessions.setdefault(t.id, set()).add(name)
            s["sessions"].append(name)
            self._save()
            await self._prune(t, mrt)
        else:
            name = t.tmux_name
            base_task_model = self.task_model(t)
            if name in s["sessions"] and getattr(mrt.machine, "native", False) and hasattr(mrt, "adopt_task"):
                await mrt.adopt_task(name, base_task_model)
            if (name not in getattr(mrt, "managed", {}) and name in s["sessions"] and mrt.machine.agent_kind == "claude" and await mrt.has_session(name)
                    and not await mrt.claude_transcript(name)):
                # our session, but claude in it has exited (left at its shell): start it again
                log.info("task %s: no Claude Code is running in %s - starting it again", t.name, name)
                await mrt.kill_session(name)
            if not await mrt.has_session(name):
                await mrt.new_session(name, t.folder, by_admin=True, model=base_task_model, **effort_kw)
                s["reminded"] = 0
                s["model"] = base_task_model
                if name not in s["sessions"]:
                    s["sessions"] = [name]
                self._save()
            elif s.get("model", "") != base_task_model and (base_task_model or "model" in s):
                # the task's model changed since the session started (no record = started on the default)
                run["model_note"] = await mrt.switch_model(name, t.folder, base_task_model)
                s["model"] = base_task_model
                self._save()
                log.info("task %s: %s", t.name, run["model_note"])
        run["session"] = name
        ask_kw = dict(effort_kw)
        if eff_model and eff_model != base_model and t.target == "task_session":
            ask_kw["model"] = eff_model
        reply = await mrt.ask(name, t.prompt, "", header=self._header(t, run), timeout=timeout, **ask_kw)
        if t.target == "task_session" and t.context_limit_k:
            run["reply"] = (reply or "")[:REPLY_MAX]
            try:
                await self._context_check(t, mrt, name, run)
            except (AgentError, OSError, asyncio.TimeoutError) as ex:   # never lose the run's own answer
                run["context_note"] = f"context check failed: {_why(ex)}"
                log.warning("task %s: %s", t.name, run["context_note"])
        return reply

    async def _prune(self, t: ScheduledTask, mrt) -> None:
        """new_session: close the sessions of older finished runs, keeping the last keep_sessions."""
        async with self._prune_locks.setdefault(t.id, asyncio.Lock()):
            s = self.st(t.id)
            busy = self.active_sessions(t.id) | self._claimed_sessions
            excess = len(s["sessions"]) - t.keep_sessions
            if excess <= 0:
                return
            to_kill = [name for name in s["sessions"] if name not in busy][:excess]
            if not to_kill:
                return
            for old in to_kill:
                if old in s["sessions"]:
                    s["sessions"].remove(old)
            self._save()
            for old in to_kill:
                try:
                    await mrt.kill_session(old)
                except AgentError as ex:
                    log.warning("task %s: could not close %s: %s", t.name, old, ex)

    async def _context_check(self, t: ScheduledTask, mrt, session: str, run: dict) -> None:
        """After a run: above the advised context size, a gentle reminder; the agent decides."""
        s = self.st(t.id)
        tokens = await mrt.context_tokens(session)
        if tokens is None:
            return
        run["context_k"] = round(tokens / 1000)
        limit = t.context_limit_k * 1000
        if tokens < limit:
            s["reminded"] = 0
            return
        if session in getattr(mrt, "managed", {}):
            await mrt.reset_context(session, "compact")
            s["reminded"] = 0
            run["context_note"] = "Compacted automatically. The next run will start with a summary."
            self._save()
            return
        if s["reminded"] and tokens < s["reminded"] + limit * REMIND_AGAIN:
            return                                    # it chose to keep it; don't nag after every run
        log.info("task %s: context %dk is above the advised %dk - reminding the agent", t.name, tokens // 1000,
                 t.context_limit_k)
        header = f"scheduled task \"{t.name}\": context reminder"
        text = REMINDER.format(now=round(tokens / 1000), limit=t.context_limit_k)
        try:
            answer = await mrt.ask(session, text, "", header=header, timeout=REMINDER_TIMEOUT)
        except (AgentError, OSError, asyncio.TimeoutError) as ex:   # the run itself succeeded: keep its result
            run["context_note"] = f"reminder not answered: {_why(ex)}"
            return
        choice, keep = reminder_answer(answer)
        if choice == "keep":
            s["reminded"] = tokens
            run["context_note"] = "reminded; the agent kept its context"
        else:
            try:
                await mrt.reset_context(session, choice, keep)
            except (AgentError, OSError, asyncio.TimeoutError) as ex:
                run["context_note"] = f"the agent chose to {choice}, but it could not be typed: {_why(ex)}"
                log.warning("task %s: %s", t.name, run["context_note"])
                return
            s["reminded"] = 0
            run["context_note"] = "reminded; the agent " + ("cleared its context" if choice == "clear"
                                                            else "compacted its context")
        log.info("task %s: %s", t.name, run["context_note"])
        self._save()

    def stop(self) -> None:
        seen = set()
        for runs in list(self.active_runs.values()):
            for task in list(runs):
                seen.add(task)
                task.cancel()
        for task in list(self.running.values()):
            if task not in seen:
                task.cancel()

    def stop_run(self, tid: str) -> bool:
        tasks = list(self.active_runs.get(tid, ()))
        top = self.running.get(tid)
        if top and top not in tasks:
            tasks.append(top)
        if not tasks:
            return False
        for task in tasks:
            task.cancel()
        return True

    # -- UI -----------------------------------------------------------------------------------------------
    def info(self, t: ScheduledTask) -> dict:
        s = self.st(t.id)
        rc = self.running_count(t.id)
        return {"next": s["next"], "next_local": _local(s["next"], t) if s["next"] else "",
                "running": rc > 0, "running_count": rc, "schedule_text": describe(t),
                "where": self.where(t), "sessions": list(s["sessions"]), "runs": list(reversed(s["runs"][-10:]))}


def _rules(t: ScheduledTask, above: bool = False) -> list[str]:
    """What the agent is told about phoning and messaging the owner after a run."""
    task = "the task above" if above else "the task"
    out = []
    if t.run_limit_pct or t.week_limit_pct:
        out.append(f"Weekly quota limits for this task (0 means off): {t.run_limit_pct:g}% per run, "
                   f"{t.week_limit_pct:g}% total per week. Save progress incrementally in case of interruption")
    if t.calls == "task" and t.messages == "task":
        out.append(f"Don't phone, message or announce anything about this run unless {task} asks you to")
    elif t.calls == "task":
        out.append(f"Don't phone or announce anything about this run unless {task} asks you to")
    elif t.messages == "task":
        out.append(f"Don't send Telegram messages about this run unless {task} asks you to")
    if t.messages == "always":
        out.append("telerouter sends your summary to the owner's Telegram itself, so don't send it with "
                   "send_message")
    return out


def _local(ts: float, t: ScheduledTask) -> str:
    return dt.datetime.fromtimestamp(ts, ZoneInfo(t.timezone)).strftime("%a %Y-%m-%d %H:%M")
