"""A machine reached over SSH: lists its tmux sessions and lets a speaker or caller talk to the agent in one.

Sessions telerouter did not start have none of its own hooks, so replies come from the agent's own records:

* Claude Code: `~/.claude/sessions/<pid>.json` (pid of the claude process in the pane) names the live
  session id; its transcript `~/.claude/projects/*/<id>.jsonl` gets our prompt (with a nonce) and, when the
  turn is over, a `system`/`turn_duration` entry. The last assistant text of that turn is the answer.
* Hermes: its hooks (`post_llm_call`, installed by telerouter for the agent on that machine) append events
  to `~/.telerouter/<agent>/events.jsonl` for every session on the host, ours or not. `post_llm_call`
  carries the turn's final answer and the prompt that started it (our nonce); its reasoning, tool calls and
  TUI belong to the intermediate steps and must never be read as the answer.
* Anything else, and Hermes hosts without telerouter's hooks: the pane itself - wait until it stops
  changing, take the new lines. That cuts reasoning, tool calls and the TUI chrome into the answer, so it
  is the last resort.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import time
from typing import TYPE_CHECKING

import asyncssh

from ..models import MODEL_RE, Machine
from .. import tmux as tmuxmod
from . import ssh
from .drivers import claude_dialog_keys, claude_reset_keys, hermes_context_size, hermes_reset_keys
from .runtime import AgentError, TurnWatch, _paths, _short, context_size

if TYPE_CHECKING:
    from ..engine import Engine

log = logging.getLogger("telerouter.machine")

LIST_INTERVAL = 60
SESSION_RE = tmuxmod.SESSION_RE
INTERNAL_PREFIX = tmuxmod.INTERNAL_PREFIX      # sessions of telerouter's own agents
NEW_NAME_RE = tmuxmod.NEW_NAME_RE
WORKDIR_RE = tmuxmod.WORKDIR_RE

# Runs on the machine with Hermes' hook events on stdin: prints the answer of the turn that carried our nonce.
# Kept on the machine so a turn's event (its conversation_history makes it ~1 MB) is filtered there.
# offered in the model picker of Claude Code machines (Mythos is for verified organizations only: left out)
CLAUDE_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2", "claude-fable-5-1",
                 "claude-fable-5", "claude-opus-5", "claude-sonnet-5", "claude-opus-4-8", "claude-opus-4-7",
                 "claude-opus-4-6", "claude-sonnet-4-6", "claude-haiku-4-5", "opus", "sonnet", "haiku", "fable")
MODELS_TTL = 600
MODELS_MAX = 3000
_PROVIDER_RE = re.compile(r"^([A-Za-z0-9_-]{1,40}):(.+)$")

# Read only the top-level model and visible slugs. Never send CLI configuration over SSH.
CODEX_MODELS = r'''import json, os, re
h = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
try:
    with open(os.path.join(h, "models_cache.json")) as f:
        models = [m["slug"] for m in json.load(f)["models"] if m.get("visibility") == "list"]
except (OSError, ValueError, KeyError):
    models = []
default = ""
try:
    with open(os.path.join(h, "config.toml")) as f:
        for line in f:
            if line.lstrip().startswith("["):
                break
            m = re.match(r'^\s*model\s*=\s*["\x27]([a-zA-Z0-9._:/-]+)["\x27]', line)
            if m:
                default = m.group(1)
except OSError:
    pass
print(json.dumps([models[:24], default]))
'''


# Hermes' own model lists: the live /models answers it caches per provider (provider_models_cache.json); a
# custom provider's cache key is its URL, named after the config.yaml `providers:` entry with that base_url.
# The configured default comes first. Prints a JSON list of "provider:model".
HERMES_MODELS = r'''import json, os, re
h = os.path.expanduser("~/.hermes")
try:
    cfg = open(h + "/config.yaml").read()
except OSError:
    cfg = ""
names, cur, out = {}, None, []
m = re.search(r"^providers:[ \t]*\n((?:[ \t]+.*\n?|[ \t]*\n)*)", cfg, re.M)
for line in (m.group(1).splitlines() if m else []):
    k = re.match(r"^  ([A-Za-z0-9_.-]+):\s*$", line)
    if k:
        cur = k.group(1)
        continue
    u = re.match(r"^    base_url:\s*[\x22\x27]?([^\x22\x27\s]+)", line)
    if u and cur:
        names[u.group(1).rstrip("/")] = cur
d = re.search(r"^model:[ \t]*\n((?:[ \t]+.*\n?)*)", cfg, re.M)
if d:
    dm = re.search(r"^\s+default:\s*[\x22\x27]?([^\x22\x27\s]+)", d.group(1), re.M)
    dp = re.search(r"^\s+provider:\s*[\x22\x27]?([^\x22\x27\s]+)", d.group(1), re.M)
    if dm:
        out.append((dp.group(1) + ":" if dp else "") + dm.group(1))
try:
    cache = json.load(open(h + "/provider_models_cache.json"))
except Exception:
    cache = {}
for key, v in (cache.items() if isinstance(cache, dict) else []):
    p = key
    if key.startswith("custom:"):
        p = names.get(key[7:].split("#")[0].rstrip("/"))
        if not p:
            continue
    for x in (v.get("models") or []) if isinstance(v, dict) else []:
        x = x.get("id", "") if isinstance(x, dict) else str(x)
        if x:
            out.append(p + ":" + x)
print(json.dumps(out))
'''


def split_provider(model: str) -> tuple[str, str]:
    """Hermes models are offered as "provider:model" (Hermes' own /model syntax): ("provider", "model"), or
    ("", model) for a bare name."""
    m = _PROVIDER_RE.match(model or "")
    return (m.group(1), m.group(2)) if m else ("", model or "")


def model_ok(v: str) -> bool:
    return bool(v) and bool(MODEL_RE.match(v)) and not v.startswith("-")


HERMES_EVENT_READER = r'''import json, sys
nonce = "#" + sys.argv[1]
for line in sys.stdin:
    if nonce not in line:
        continue
    try:
        ev = json.loads(line)
    except ValueError:
        continue
    extra = ev.get("extra") or {}
    if ev.get("hook_event_name") != "post_llm_call":
        continue
    if nonce not in str(extra.get("user_message") or ""):
        continue
    print(json.dumps({"reply": str(extra.get("assistant_response") or "")}))
    break
'''


# Lines longer than this are base64 images or huge tool results: nothing a turn's end is read from. They are
# sent as empty lines so the line count stays right; one poll sends at most ~4 MB of whole lines.
TRANSCRIPT_LINE_MAX = 512 * 1024
TRANSCRIPT_POLL_MAX = 4_000_000


def transcript_lines_cmd(path: str, start: int) -> str:
    """Shell command: the transcript's lines after the first `start` ones (whole lines only)."""
    prog = (f"length($0) > {TRANSCRIPT_LINE_MAX} {{ print \"\"; next }} "
            f"{{ print; n += length($0) + 1; if (n > {TRANSCRIPT_POLL_MAX}) exit }}")
    return f"tail -n +{int(start) + 1} {ssh.q(path)} 2>/dev/null | awk {ssh.q(prog)}"


def new_transcript_lines(out: str) -> list[str]:
    """The complete lines of one poll; a last line Claude Code is still writing is left for the next."""
    lines = out.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if lines and lines[-1].strip():
        try:
            json.loads(lines[-1])
        except ValueError:
            lines.pop()
    return lines


class MachineRuntime:
    def __init__(self, engine: "Engine", machine: Machine):
        self.engine = engine
        self.machine = machine
        self.state = "stopped"
        self.error = ""
        self.sessions: list[dict] = []        # [{"name", "command", "path"}]
        self.conn: asyncssh.SSHClientConnection | None = None
        self.home = ""
        self._task: asyncio.Task | None = None
        self._locks: dict[str, asyncio.Lock] = {}
        self._refresh = asyncio.Event()
        self._procs: dict[int, tuple[int, str]] = {}
        self._procs_at = 0.0
        self._bg: set[asyncio.Task] = set()
        self.managed = {}
        self._api_default = ""
        self._api_checked = 0.0
        self._models: tuple[float, list[str]] = (0.0, [])

    @property
    def registry(self):
        import hashlib
        m = self.machine
        key = hashlib.sha256(json.dumps([m.id, m.host_key, m.username]).encode()).hexdigest()
        return self.engine.store.dir / ("sessions-" + key + ".json")

    def _save_sessions(self):
        from ..store import write_private
        write_private(self.registry, json.dumps(self.managed))

    def start(self) -> None:
        if not self._task:
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
        await self._close()
        self.state = "stopped"

    async def _close(self) -> None:
        if self.conn:
            self.conn.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.conn.wait_closed(), 5)
            self.conn = None

    async def _run(self) -> None:
        backoff = 5.0
        while True:
            m = self.machine
            try:
                self.state, self.error = "connecting", ""
                self.conn = await ssh.connect(m.host, m.port, m.username, self.engine.ssh_keys, m.host_key)
                self.home = (await self._sh('printf %s "$HOME"')).strip()
                if self.registry.exists():
                    self.managed = json.loads(self.registry.read_text())
                self.state = "ready"
                backoff = 5.0
                while True:
                    if self.conn.is_closed():
                        raise AgentError("SSH disconnected")
                    if self.machine.list_tmux or self.managed or self.sessions:
                        await self.list_sessions()
                    self._refresh.clear()
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._refresh.wait(), LIST_INTERVAL)
            except asyncio.CancelledError:
                raise
            except PermissionError as e:
                self.state, self.error = "error", str(e)
            except Exception as e:
                self.state, self.error = "error", _short(e)
                log.warning("[%s] %s", m.name, self.error)
            await self._close()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 300.0)

    def refresh(self) -> None:
        self._refresh.set()

    async def _sh(self, cmd: str, input: str | None = None, timeout: float = 30) -> str:
        if not self.conn:
            raise AgentError(f"{self.machine.name} is not connected")
        res = await asyncio.wait_for(self.conn.run(cmd, input=input, check=False), timeout)
        return str(res.stdout or "")

    async def _poll(self, cmd: str, timeout: float = 30) -> str | None:
        """One poll of a wait loop: a command that hangs on a busy host is skipped, not fatal (only the
        caller's own deadline ends the wait). A bare TimeoutError used to fail whole scheduled runs.
        None = this poll saw nothing (hung, or the connection is being re-made): don't conclude anything
        from it. A backup in suspend mode freezes the whole container for a minute or more."""
        try:
            return await self._sh(cmd, timeout=timeout)
        except asyncio.TimeoutError:
            log.info("[%s] a poll took over %d s (busy host?) - trying again", self.machine.name, timeout)
        except (asyncssh.Error, OSError, AgentError) as e:
            log.info("[%s] a poll failed (%s) - trying again", self.machine.name, _short(e))
            await asyncio.sleep(3)                    # give _run time to reconnect
        return None

    def _tmux(self, *args: str) -> str:
        return f"{_paths()}; tmux " + " ".join(ssh.q(x) for x in args)

    async def list_sessions(self) -> list[dict]:
        # printable separator: without a terminal tmux turns control characters (tabs) into "_"
        out = await self._sh(self._tmux("list-sessions", "-F",
                                        "#{session_name}|~|#{pane_current_command}|~|#{pane_current_path}")
                             + " 2>/dev/null") if self.machine.list_tmux else ""
        found = []
        for line in out.splitlines():
            parts = line.split("|~|")
            if len(parts) != 3 or not SESSION_RE.match(parts[0]) or parts[0].startswith(INTERNAL_PREFIX):
                continue
            found.append({"name": parts[0], "command": parts[1], "path": parts[2]})
        found = [item for item in found if item["name"] not in self.managed]
        for name, record in self.managed.items():
            if not record["api"]:
                found.append({"name": name, "command": record["kind"], "path": record["path"]})
        self.sessions = found
        self.engine.merge_tmux_sessions(self.machine, found)
        return found

    # -- the tmux page: every session on the machine, as text -------------------------------------------
    def agent_sessions(self) -> dict[str, dict]:
        """tmux session name -> the agent telerouter runs in it (its own agents on this machine)."""
        cfg = getattr(getattr(self.engine, "store", None), "config", None)
        out: dict[str, dict] = {}
        for a in getattr(cfg, "agents", None) or []:
            if a.machine_id != self.machine.id:
                continue
            out[a.tmux_session or f"{INTERNAL_PREFIX}{a.id}"] = {"id": a.id, "name": a.name, "kind": a.kind}
        return out

    async def processes(self) -> dict[int, tuple[int, str]]:
        """The machine's process table, cached for a few seconds (a tmux listing is polled)."""
        now = time.monotonic()
        if self._procs and now - self._procs_at < 3:
            return self._procs
        self._procs = tmuxmod.parse_processes(await self._sh(tmuxmod.processes_cmd(), timeout=20))
        self._procs_at = now
        return self._procs

    async def tmux_list(self) -> list[dict]:
        """Every session on the machine (telerouter's own agent sessions too) with the agent inside it.

        Read-only: one `list-sessions` plus a cached `ps`, so the page can poll it.
        """
        out = await self._sh(f"{_paths()}; {tmuxmod.list_cmd()}", timeout=20)
        sessions = tmuxmod.parse_sessions(out)
        if not sessions:
            return []
        procs = await self.processes()
        mine = self.agent_sessions()
        tasks = (self.engine.task_sessions(self.machine.id)
                 if hasattr(self.engine, "task_sessions") else {})
        for s in sessions:
            found = tmuxmod.agents_in_tree(s["pid"], procs)
            agent = mine.get(s["name"])
            s["kind"] = agent["kind"] if agent else tmuxmod.classify(s, found)
            s["agent"] = agent
            s["task"] = tasks.get(s["name"])
            s["agents"] = [tmuxmod.AGENT_LABELS.get(a, a) for a in found] or (
                [tmuxmod.AGENT_LABELS.get(s["kind"], "")] if s["kind"] in tmuxmod.AGENT_BINS else [])
        sessions.sort(key=lambda x: (not x["agent"], x["name"].lower()))
        return sessions

    async def tmux_screen(self, session: str, history: int = 0) -> str:
        """The pane as text with its colour escapes; `history` scrollback lines above the visible screen."""
        if not tmuxmod.session_ok(session):
            raise AgentError("invalid session name")
        if self.state != "ready":
            raise AgentError(f"{self.machine.name} is not reachable ({self.state})")
        cmd = (f"{_paths()}; if tmux has-session -t {ssh.q('=' + session)} 2>/dev/null; then printf 'ok\\n'; "
               f"{tmuxmod.capture_cmd(session, history)}; else printf 'gone\\n'; fi")
        out = await self._sh(cmd, timeout=25)
        head, _, rest = out.partition("\n")
        if head.strip() != "ok":
            raise AgentError(f"the session {session} is not running any more")
        return rest

    async def tmux_send(self, session: str, text: str = "", key: str = "", enter: bool = False) -> None:
        """Type into a pane: `text` (pasted, so multi-line input arrives whole) and/or one keysym."""
        if not tmuxmod.session_ok(session):
            raise AgentError("invalid session name")
        if self.state != "ready":
            raise AgentError(f"{self.machine.name} is not reachable ({self.state})")
        if key:
            if not tmuxmod.KEYS_RE.match(key):
                raise AgentError("that key can't be sent")
            await self._sh(f"{_paths()}; {tmuxmod.send_key_cmd(session, key)}", timeout=15)
            return
        text = (text or "").replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
        if not text and not enter:
            raise AgentError("nothing to send")
        if not text:
            await self._sh(f"{_paths()}; {tmuxmod.send_key_cmd(session, 'Enter')}", timeout=15)
            return
        buf = f"tr{secrets.token_hex(3)}"
        await self._sh(f"{_paths()}; {tmuxmod.send_text_cmd(session, text, buf, enter)}", timeout=25)

    async def tmux_new(self, name: str, folder: str = "~", run: str = "agent") -> dict:
        """Start a session from the tmux page: `run` = agent (the machine's type), claude, hermes or shell."""
        m = self.machine
        name = (name or "").strip()
        if not tmuxmod.new_name_ok(name):
            raise AgentError("session names: letters, digits, - _ . (up to 40), not starting with telerouter-")
        folder = " ".join((folder or "~").split()) or "~"
        if not tmuxmod.folder_ok(folder):
            raise AgentError("the folder must be a plain path (letters, digits, _ . / - and spaces)")
        if self.state != "ready":
            raise AgentError(f"{m.name} is not reachable ({self.state}{': ' + self.error if self.error else ''})")
        if name in self.managed or any(x["name"] == name for x in await self.tmux_list()):
            raise AgentError(f"a session called {name} already exists on {m.name}")
        kind = m.agent_kind if run == "agent" else run
        if kind == "shell":
            inner = ""
        else:
            launch = (self.launch_command(name) if kind == m.agent_kind
                      else ("hermes" if kind == "hermes" else "agy" if kind == "antigravity"
                            else "claude -n " + ssh.q(name)))
            inner = f'{_paths()}; {launch}; echo; echo "the agent exited"; exec "${{SHELL:-sh}}" -l'
        out = await self._sh(f"{tmuxmod.mkdir_cmd(folder)} && {tmuxmod.new_session_cmd(name, folder, inner)} "
                             f"&& printf ok 2>&1", timeout=30)
        if "ok" not in out:
            raise AgentError(f"could not start the session: {out.strip()[:200] or 'tmux failed'}")
        log.info("[%s] started the tmux session %s (%s) in %s", m.name, name, kind, folder)
        self._procs_at = 0.0                       # a new pane: the process table is stale now
        if kind in ("claude", "hermes"):
            # the start-up dialog (workspace trust, auto mode) is answered in the background while the
            # page shows the pane; it is the same routine telerouter's own agent sessions go through
            task = asyncio.create_task(self._settle_new(name, kind))
            self._bg.add(task)
            task.add_done_callback(self._bg.discard)
        found = await self.tmux_list()
        return next((x for x in found if x["name"] == name), {"name": name, "kind": kind, "path": folder})

    async def _settle_new(self, session: str, kind: str) -> None:
        try:
            if kind == "claude":
                await self._settle(session)
            else:
                await self._settle_hermes(session)
        except Exception as e:                      # the user is watching the pane anyway
            log.warning("[%s] %s: start-up handling stopped: %s", self.machine.name, session, _short(e))

    async def tmux_kill(self, session: str) -> None:
        """Close a session. An agent's own session is left to the Agents page (it would just come back)."""
        if not tmuxmod.session_ok(session):
            raise AgentError("invalid session name")
        if session in self.agent_sessions():
            raise AgentError(f"{session} is the session of an agent: stop or restart the agent under "
                             f"Agents & machines")
        cmd = (f"{_paths()}; if tmux has-session -t {ssh.q('=' + session)} 2>/dev/null; then "
               f"{tmuxmod.kill_cmd(session)} && printf ok; else printf gone; fi")
        out = await self._sh(cmd, timeout=20)
        if "ok" not in out and "gone" not in out:
            raise AgentError("could not close the session")
        log.info("[%s] closed the tmux session %s", self.machine.name, session)
        self._procs_at = 0.0
        self.refresh()

    # -- starting a session ---------------------------------------------------------------------------
    def launch_command(self, name: str, files_dir: str = "", model: str = "", resume: str = "", effort: str = "") -> str:
        """The agent's command line. `files_dir` (Sessions API): a folder on the machine holding settings.json,
        mcp.json and extra-ca.pem for this session only (Claude Code). `model` (Sessions API, scheduled tasks)
        overrides the machine's new-session model. `resume` (Claude Code): a conversation id to continue."""
        m = self.machine
        if m.agent_kind == "codex":
            return "codex" + (" --model " + ssh.q(model) if model else "")
        if m.agent_kind == "antigravity":
            return "agy" + (" --model " + ssh.q(model) if model else "")
        if m.agent_kind == "hermes":     # only an explicit request: the machine's model field has always been Claude's
            if not model:
                return "hermes"
            provider, name = split_provider(model)
            return "hermes" + (f" --provider {ssh.q(provider)}" if provider else "") + f" --model {ssh.q(name)}"
        model = model or m.new_session_model
        args = ["claude", "-n", name]
        if resume:
            args += ["--resume", resume]
        if files_dir:
            args += ["--settings", f"{files_dir}/settings.json", "--mcp-config", f"{files_dir}/mcp.json"]
        if model:
            args += ["--model", model]
        if effort in ("low", "medium", "high"):
            args += ["--effort", effort]
        if m.new_session_permission_mode != "default":
            args += ["--permission-mode", m.new_session_permission_mode]
        cmd = " ".join(ssh.q(a) for a in args)
        if files_dir:      # private CAs of the session's MCP servers (Claude Code adds them to the public ones)
            ca = ssh.q(f"{files_dir}/extra-ca.pem")
            cmd = f'if [ -s {ca} ]; then export NODE_EXTRA_CA_CERTS={ca}; fi; {cmd}'
        return cmd

    async def new_session(self, name: str, workdir: str = "~", by_admin: bool = False, by_api: bool = False,
                          files_dir: str = "", model: str = "", resume: str = "", job_servers=(), effort: str = "") -> dict:
        """Start a tmux session `name` with a fresh agent in `workdir` (created if missing); returns its listing.
        Agents need the machine's allow_new_sessions; the admin's scheduled tasks (`by_admin`) do not; the
        Sessions API (`by_api`) needs allow_api_sessions instead."""
        m = self.machine
        if by_api:
            if not m.allow_api_sessions:
                raise AgentError(f"API sessions are not allowed on {m.name} (Agents & machines -> edit the machine)")
        elif not m.allow_new_sessions and not by_admin:
            raise AgentError(f"starting new sessions on {m.name} is not allowed (Agents & machines -> edit the machine)")
        name = name.strip()
        if not NEW_NAME_RE.match(name) or name.startswith(INTERNAL_PREFIX):
            raise AgentError("session names: letters, digits, - _ . (up to 40), not starting with telerouter-")
        workdir = " ".join((workdir or "~").split()) or "~"
        if not WORKDIR_RE.match(workdir) or ".." in workdir.split("/"):
            raise AgentError("the folder must be a plain path (letters, digits, _ . / - and spaces)")
        if self.state != "ready":
            raise AgentError(f"{m.name} is not reachable ({self.state}{': ' + self.error if self.error else ''})")
        if name in self.managed or any(x["name"] == name for x in await self.list_sessions()):
            raise AgentError(f"a session called {name} already exists on {m.name}")
        if m.native or m.agent_kind in ("codex", "antigravity") or (by_api and job_servers and m.agent_kind == "hermes"):
            if job_servers and m.agent_kind != "claude":
                check = "python3 -I " + ssh.q(files_dir + "/session_mcp.py") + " --check"
                if (await self._sh(check, timeout=30)).strip() != "ok":
                    raise AgentError("MCP connection failed. Check token, TLS certificate and endpoint.")
            path = ssh.remote_path(self.home, workdir)
            if not path.startswith("/"):
                path = self.home + "/" + path
            writable = by_api and m.agent_kind == "codex" and bool(m.api_codex_root)
            if writable:
                root = ssh.remote_path(self.home, m.api_codex_root)
                if os.path.dirname(path) != root or not NEW_NAME_RE.fullmatch(os.path.basename(path)):
                    raise AgentError("Codex API jobs need a direct subfolder of the configured job folder")
                # Refuse symlink aliases and recheck the physical directory at process launch.
                prepare = (f"mkdir -p -- {ssh.q(root)} && cd -- {ssh.q(root)} && "
                           f'[ "$(pwd -P)" = {ssh.q(root)} ] && mkdir -p -- {ssh.q(path)} && '
                           f"cd -- {ssh.q(path)} && pwd -P")
                if await self._sh(prepare) != path + "\n":
                    raise AgentError("use a physical Codex job folder")
            elif await self._sh("mkdir -p -- " + ssh.q(path) + " && printf ok") != "ok":
                raise AgentError("could not prepare the session folder")
            if name in self.managed:
                raise AgentError("session already exists")
            self.managed[name] = {"kind": m.agent_kind, "path": path, "api": by_api,
                                  "files": files_dir, "sid": resume, "model": model, "effort": "",
                                  "api_workspace": writable,
                                  "job_servers": list(job_servers) if m.agent_kind != "claude" else []}
            self._save_sessions()
            if not by_api:
                await self.list_sessions()
            return {"name": name, "command": m.agent_kind, "path": path}
        rest = workdir[1:].lstrip("/") if workdir.startswith("~") else ""
        target = ('"$HOME"' + (f"/{ssh.q(rest)}" if rest else "")) if workdir.startswith("~") else ssh.q(workdir)
        inner = (f'{_paths()}; {self.launch_command(name, files_dir, model, resume, effort)}; echo; echo "the agent exited"; '
                 f'exec "${{SHELL:-sh}}" -l')
        out = await self._sh(f'{_paths()}; D={target}; {{ mkdir -p "$D" && tmux new-session -d -s {ssh.q(name)} '
                             f'-c "$D" {ssh.q(inner)} && printf "ok %s" "$D"; }} 2>&1')
        if not out.startswith("ok "):
            raise AgentError(f"could not start the session: {out.strip()[:200] or 'tmux failed'}")
        path = out[3:].strip()
        log.info("[%s] started a new %s session %s in %s", m.name, m.agent_kind, name, path)
        if m.agent_kind == "claude":
            await self._settle(name)
        else:
            await self._settle_hermes(name)
        found = await self.list_sessions()
        return next((x for x in found if x["name"] == name), {"name": name, "command": m.agent_kind, "path": path})

    async def _settle_hermes(self, session: str, timeout: int = 45) -> None:
        """Wait until Hermes' TUI has drawn and stopped changing: a prompt typed into a booting screen is lost
        (and its banner is what a screen reader would call the answer)."""
        pane = f"={session}:"
        stable, last = 0, ""
        for _ in range(timeout):
            await asyncio.sleep(1)
            screen = await self._sh(self._tmux("capture-pane", "-p", "-t", pane), timeout=10)
            if "the agent exited" in screen:
                log.warning("[%s] %s: hermes exited during start-up", self.machine.name, session)
                return
            stable = stable + 1 if screen.strip() and screen == last else 0
            last = screen
            if stable >= 3:
                return
        log.warning("[%s] %s: the Hermes UI did not settle within %d s", self.machine.name, session, timeout)

    async def _settle(self, session: str, timeout: int = 45) -> None:
        """Answer Claude Code's start-up dialogs (workspace trust, auto mode) and wait until the UI is still."""
        pane = f"={session}:"
        stable, last, answered, waited = 0, "", "", 0
        for _ in range(timeout):
            await asyncio.sleep(1)
            screen = await self._sh(self._tmux("capture-pane", "-p", "-t", pane), timeout=10)
            tail = "\n".join([ln for ln in screen.splitlines() if ln.strip()][-14:])
            if "the agent exited" in tail:          # launch line in new_session; don't type into the shell
                log.warning("[%s] %s: claude exited during start-up", self.machine.name, session)
                return
            # the same screen again: the keys did nothing yet; send them again after a few seconds
            waited = waited + 1 if screen == answered else 0
            keys = claude_dialog_keys(tail) if screen != answered or waited >= 3 else None
            if keys:
                answered, waited = screen, 0
                log.info("[%s] %s: answering a start-up dialog", self.machine.name, session)
                for k in keys:
                    await self._sh(self._tmux("send-keys", "-t", pane, k))
                    await asyncio.sleep(0.3)
                stable = 0
                continue
            stable = stable + 1 if screen == last and screen.strip() else 0
            last = screen
            if stable >= 3 and await self.claude_transcript(session):
                return
        log.warning("[%s] %s: the new session did not settle within %d s", self.machine.name, session, timeout)

    # -- talking to a session ------------------------------------------------------------------------
    async def has_session(self, session: str) -> bool:
        return session in self.managed or any(x["name"] == session for x in await self.list_sessions())

    async def kill_session(self, session: str) -> None:
        if not SESSION_RE.match(session) or session.startswith(INTERNAL_PREFIX):
            raise AgentError("invalid session name")
        if session in self.managed:
            del self.managed[session]
            self._save_sessions()
            self.refresh()
            return
        await self._sh(self._tmux("kill-session", "-t", "=" + session) + " 2>/dev/null")
        log.info("[%s] closed the tmux session %s", self.machine.name, session)
        self.refresh()

    async def adopt_task(self, name, model):
        """Import only a scheduler-owned, existing Claude session, without typing into its terminal."""
        if not self.machine.native or self.machine.agent_kind != "claude" or name in self.managed:
            return
        item = next((s for s in await self.list_sessions() if s["name"] == name), None)
        if not item:
            return
        transcript = await self.claude_transcript(name)
        if not transcript:
            raise AgentError("cannot identify the kept Claude conversation")
        self.managed[name] = {"kind": "claude", "path": item["path"], "api": False,
                              "files": "", "model": model, "sid": os.path.basename(transcript)[:-6]}
        self._save_sessions()

    async def switch_model(self, session: str, workdir: str, model: str) -> str:
        """Put the agent in an existing session on `model` ("" = the default), keeping its conversation; returns
        what was done. Hermes: `/model <m> --session` (session-scoped; without --session it may be saved as the
        default). Claude Code: its /model always saves the choice as the owner's default for every new session,
        so the session is restarted with `--resume <conversation> --model <m>` instead."""
        if not SESSION_RE.match(session) or not MODEL_RE.match(model) or model.startswith("-"):
            raise AgentError("invalid session or model name")
        if session in self.managed:
            self.managed[session]["model"] = model
            self._save_sessions()
            return "native model updated"
        if self.machine.agent_kind == "hermes":
            provider, target = split_provider(model) if model else await self.hermes_default_model()
            if not target:
                return "Hermes' default model is not known: it applies when the session starts again"
            cmd = f"/model {target}" + (f" --provider {provider}" if provider else "") + " --session"
            pane = f"={session}:"
            capture = self._tmux("capture-pane", "-p", "-t", pane)
            async with self._locks.setdefault(session, asyncio.Lock()):
                await asyncio.sleep(1.5)                 # let the TUI return to its prompt
                before = (await self._poll(capture, timeout=10) or "").count("Model switched")
                await self._sh(self._tmux("send-keys", "-t", pane, "-l", "--", cmd))
                await asyncio.sleep(0.5)
                await self._sh(self._tmux("send-keys", "-t", pane, "Enter"))
                # a custom provider's catalog fetch takes ~20 s; a prompt typed meanwhile would be rejected
                for _ in range(SWITCH_WAIT_S):
                    await asyncio.sleep(1)
                    if (await self._poll(capture, timeout=10) or "").count("Model switched") > before:
                        break
                else:
                    log.warning("[%s] %s: no 'Model switched' after %d s", self.machine.name, session, SWITCH_WAIT_S)
                    return f"typed /model {target}, but Hermes did not confirm the switch"
            log.info("[%s] %s: model switched to %s", self.machine.name, session, target)
            return f"switched to {(provider + ':') if provider else ''}{target} (/model)"
        path = await self.claude_transcript(session)
        sid = path.rsplit("/", 1)[-1][:-len(".jsonl")] if path else ""
        if sid and not await self._sh(f"[ -s {ssh.q(path)} ] && printf y", timeout=15):
            sid = ""                                    # no message yet: nothing to resume
        await self.kill_session(session)
        await self.new_session(session, workdir, by_admin=True, model=model, resume=sid)
        log.info("[%s] %s: restarted on model %s%s", self.machine.name, session, model or "default",
                 " (same conversation)" if sid else "")
        return f"restarted on {model or 'the default model'}" + (", same conversation" if sid else "")

    async def antigravity_models(self) -> list[str]:
        out = await self._sh(f"{_paths()}; agy models 2>/dev/null", timeout=15)
        found = [ln.split()[0] for ln in out.splitlines() if ln.strip()]
        return list(dict.fromkeys(x for x in found if model_ok(x)))[:MODELS_MAX]

    async def codex_models(self):
        raw = await self._sh("python3 -I -c " + ssh.q(CODEX_MODELS), timeout=2)
        found, default = json.loads(raw or '[[], ""]')
        return [x for x in found if isinstance(x, str) and model_ok(x)], default

    async def api_models(self):
        m = self.machine
        if m.agent_kind == "claude":
            return list(CLAUDE_MODELS), m.new_session_model
        if self._api_checked and time.time() - self._api_checked < MODELS_TTL:
            return self._models[1], self._api_default
        if m.agent_kind == "hermes":
            models = await self.list_models()
            provider, model = await self.hermes_default_model()
            self._api_default = f"{provider}:{model}" if provider and model else model
        elif m.agent_kind == "antigravity":
            models = await self.list_models()
            self._api_default = m.new_session_model
        else:
            models, default = await self.codex_models()
            self._models = (time.time(), models)
            self._api_default = m.new_session_model or (default if model_ok(default) else "")
        self._api_checked = time.time()
        return models, self._api_default

    async def list_models(self, kind=None) -> list[str]:
        """Model names to offer for new sessions: Claude Code's from CLAUDE_MODELS, Hermes' from its own cached
        provider lists ("provider:model"), Antigravity's from `agy models`. Cached for 10 minutes."""
        kind = kind or self.machine.agent_kind
        if kind == "codex":
            try:
                return (await self.codex_models())[0] if self.state == "ready" else []
            except (AgentError, OSError, TimeoutError, ValueError):
                return []
        if kind == "antigravity":
            at, cached = self._models if kind == self.machine.agent_kind else (0, [])
            if cached and time.time() - at < MODELS_TTL:
                return cached
            if self.state != "ready":
                return cached
            try:
                models = await self.antigravity_models()
            except (AgentError, OSError, asyncio.TimeoutError, ValueError) as e:
                log.info("[%s] Antigravity's model list could not be read: %s", self.machine.name, _short(e))
                return cached
            if kind == self.machine.agent_kind:
                self._models = (time.time(), models)
            return models
        if kind != "hermes":
            return list(CLAUDE_MODELS)
        at, cached = self._models if kind == self.machine.agent_kind else (0, [])
        if cached and time.time() - at < MODELS_TTL:
            return cached
        if self.state != "ready":
            return cached
        try:
            out = await self._sh(f"python3 -I -c {ssh.q(HERMES_MODELS)} 2>/dev/null", timeout=20)
            found = json.loads(out.strip() or "[]")
        except (AgentError, OSError, asyncio.TimeoutError, ValueError) as e:
            log.info("[%s] Hermes' model list could not be read: %s", self.machine.name, _short(e))
            return cached
        models = list(dict.fromkeys(x for x in found if isinstance(x, str) and model_ok(x)))[:MODELS_MAX]
        if kind == self.machine.agent_kind:
            self._models = (time.time(), models)
        return models

    async def hermes_default_model(self) -> tuple[str, str]:
        """(model.provider, model.default) from ~/.hermes/config.yaml ("" where not found)."""
        out = await self._sh("awk '/^model:/{m=1;next} m&&/^[^ ]/{exit} m&&($1==\"default:\"||$1==\"provider:\")"
                             "{print $1, $2}' \"$HOME/.hermes/config.yaml\" 2>/dev/null", timeout=15)
        model, provider = hermes_model_config(out)
        return provider, model

    async def context_tokens(self, session: str) -> int | None:
        """Context size of the agent's conversation in `session` after its last turn (None: unknown).
        Claude Code: the transcript's last usage. Hermes: its status bar (its hooks and session DB carry
        only cumulative token counts)."""
        if session in self.managed:
            return self.managed[session].get("tokens") or None
        if self.machine.agent_kind == "hermes":
            await asyncio.sleep(1)                      # the bar redraws just after the turn's hook
            return hermes_context_size(await self._sh(self._tmux("capture-pane", "-p", "-t", f"={session}:"),
                                                      timeout=10))
        path = await self.claude_transcript(session)
        if not path:
            return None
        return context_size(await self._sh(f"tail -n 80 {ssh.q(path)} 2>/dev/null", timeout=15))

    async def reset_context(self, session: str, mode: str, keep: str = "") -> None:
        """Type /clear or /compact (Hermes: /new or /compress) into an idle agent session."""
        if session in self.managed:
            from .native import compact
            async with self._locks.setdefault(session, asyncio.Lock()):
                record = self.managed.get(session)
                if not record or mode not in ("compact", "clear"):
                    raise AgentError("Unknown session or context action")
                summary = ""
                if mode == "compact":
                    summary = await compact(self.conn, record["kind"], record["path"], record["sid"],
                                            record["model"] or self.machine.new_session_model, keep,
                                            getattr(self.engine, "events", None), session)
                record.update(sid="", tokens=0, summary=summary)
                self._save_sessions()
            return
        keys = (hermes_reset_keys(mode, keep) if self.machine.agent_kind == "hermes"
                else claude_reset_keys(mode, keep))
        if not keys or not SESSION_RE.match(session):
            raise AgentError(f"can't {mode} that session")
        pane = f"={session}:"
        async with self._locks.setdefault(session, asyncio.Lock()):
            await asyncio.sleep(1.5)                     # let the TUI return to its prompt
            for k in keys:
                if k == "Enter":
                    await self._sh(self._tmux("send-keys", "-t", pane, "Enter"))
                else:
                    await self._sh(self._tmux("send-keys", "-t", pane, "-l", "--", k))
                    await asyncio.sleep(0.5)
            log.info("[%s] %s: context %s", self.machine.name, session, mode)
            await asyncio.sleep(3 if mode == "clear" else 30)   # /compact takes a while

    async def ask(self, session: str, text: str, label: str, on_wait=None, header: str = "",
                  timeout: float | None = None, effort: str = "", model: str = "") -> str:
        """Type a spoken request into `session` and return the agent's answer when its turn is over.
        With `header` the text is not a spoken request (a scheduled task): "[telerouter #nonce · header] text"."""
        if not SESSION_RE.match(session):
            raise AgentError("invalid session name")
        if self.state != "ready":
            raise AgentError(f"{self.machine.name} is not reachable ({self.state}{': ' + self.error if self.error else ''})")
        lock = self._locks.setdefault(session, asyncio.Lock())
        async with lock:
            nonce = secrets.token_hex(3)
            if header:
                prompt = f"[telerouter #{nonce} · {header}] {text.strip()}"
            else:
                prompt = (f"[telerouter #{nonce} · {label}: spoken request, answer in a few plain sentences for "
                          f"text-to-speech, no markdown] {' '.join(text.split())}")
            timeout = timeout or self.machine.reply_timeout
            if session in self.managed:
                from .native import Session, with_summary
                record = self.managed[session]
                def remember(sid):
                    record["sid"] = sid
                    self._save_sessions()
                workspace = record.get("api") and record["kind"] == "codex" and record.get("api_workspace")
                if workspace:
                    m = self.machine
                    path = record["path"]
                    if (not m.enabled or not m.allow_api_sessions or m.agent_kind != "codex" or not m.api_codex_root
                            or os.path.dirname(path) != ssh.remote_path(self.home, m.api_codex_root)):
                        raise AgentError("Codex API workspace changed or is unavailable")
                turn = Session(record["kind"], record["path"], remember, sid=record["sid"],
                               api_workspace=bool(workspace),
                               job_servers=record.get("job_servers", ()), files=record["files"], model=model or record["model"] or (
                                   self.machine.new_session_model if record["kind"] != "hermes" else ""),
                               effort=effort or record.get("effort", ""),
                               permissions=self.machine.new_session_permission_mode,
                               events=None if record.get("api") else getattr(self.engine, "events", None), label=session)
                prompt = with_summary(prompt, record.get("summary"))
                answer = await turn.ask(self.conn, prompt, timeout)
                record.pop("summary", None)
                record["tokens"] = turn.tokens or record.get("tokens", 0) + max(1, (len(prompt) + len(answer)) // 3)
                self._save_sessions()
                return answer
            if self.machine.agent_kind in ("codex", "antigravity"):
                raise AgentError(f"only native {self.machine.agent_kind} sessions accept messages")
            if self.machine.agent_kind == "claude":
                try:
                    return await self._ask_claude(session, prompt, nonce, timeout)
                except asyncio.CancelledError:
                    if header:
                        with contextlib.suppress(Exception):
                            await self._sh(self._tmux("send-keys", "-t", f"={session}:", "Escape"))
                    raise
            events = await self._hermes_events()
            if events:
                return await self._ask_hermes(session, prompt, nonce, timeout, events)
            log.warning("[%s] %s: no Hermes hook events on this machine - reading the screen instead",
                        self.machine.name, session)
            return await self._ask_screen(session, prompt, timeout)

    async def _type(self, session: str, text: str) -> None:
        pane = f"={session}:"
        buf = f"tr{secrets.token_hex(3)}"
        await self._sh(self._tmux("set-buffer", "-b", buf, "--", text) + " && " +
                       self._tmux("paste-buffer", "-d", "-p", "-b", buf, "-t", pane))
        await asyncio.sleep(0.4)
        await self._sh(self._tmux("send-keys", "-t", pane, "Enter"))

    async def claude_transcript(self, session: str) -> str:
        """Transcript file of the Claude Code process running in `session` ("" if none)."""
        script = (f"{_paths()}; p=$(tmux display -p -t {ssh.q('=' + session + ':')} '#{{pane_pid}}' 2>/dev/null) || exit 0; "
                  "for c in $p $(pgrep -P $p 2>/dev/null); do f=\"$HOME/.claude/sessions/$c.json\"; "
                  "[ -f \"$f\" ] && { cat \"$f\"; exit 0; }; done")
        info = await self._sh(script)
        try:
            d = json.loads(info)
        except ValueError:
            return ""
        sid, cwd = str(d.get("sessionId") or ""), str(d.get("cwd") or "")
        if not re.match(r"^[0-9a-f-]{36}$", sid):
            return ""
        path = (await self._sh(f'ls -t "$HOME"/.claude/projects/*/{sid}.jsonl 2>/dev/null | head -1')).strip()
        if not path and cwd.startswith("/") and self.home:
            # no message yet: the file appears with the first one, in the folder named after the cwd
            path = f"{self.home}/.claude/projects/{claude_project_dir(cwd)}/{sid}.jsonl"
        return path if re.match(r"^[A-Za-z0-9_./~ -]+\.jsonl$", path) else ""

    async def _answer_dialog(self, session: str) -> bool:
        """Answer a Claude Code dialog showing in `session` (one we know), so a prompt isn't typed into it."""
        pane = f"={session}:"
        screen = await self._poll(self._tmux("capture-pane", "-p", "-t", pane), timeout=15) or ""
        tail = "\n".join([ln for ln in screen.splitlines() if ln.strip()][-14:])
        keys = claude_dialog_keys(tail) if tail else None
        if not keys:
            return False
        log.info("[%s] %s: answering a Claude Code dialog before typing", self.machine.name, session)
        for k in keys:
            await self._sh(self._tmux("send-keys", "-t", pane, k))
            await asyncio.sleep(0.3)
        await asyncio.sleep(1)
        return True

    async def _ask_claude(self, session: str, prompt: str, nonce: str, timeout: float) -> str:
        path = await self.claude_transcript(session)
        if not path:
            raise AgentError(f"no Claude Code is running in the {session} session")
        start = int((await self._sh(f"wc -l < {ssh.q(path)} 2>/dev/null || echo 0")).strip() or 0)
        await self._answer_dialog(session)
        await self._type(session, prompt)
        retyped = False
        watch = TurnWatch(nonce)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(2)
            out = await self._poll(transcript_lines_cmd(path, start))
            if out is None:
                continue                              # saw nothing: not a sign the prompt was lost
            lines = new_transcript_lines(out)
            for ln in lines:
                watch.feed(ln)
            start += len(lines)
            if watch.reply is not None:
                return watch.reply or "Done."
            if not watch.seen and not retyped and time.monotonic() > deadline - timeout + 15:
                # not accepted yet: a dialog Claude Code opened on its own may have taken the keys
                if await self._answer_dialog(session):
                    retyped = True
                    await self._type(session, prompt)
                    continue
            if not watch.seen and time.monotonic() > deadline - timeout + 30:
                # never accepted (e.g. the session was cleared and the file changed): look again once
                try:
                    newer = await self.claude_transcript(session)
                except (asyncio.TimeoutError, asyncssh.Error, OSError, AgentError):
                    continue                          # the host froze between two polls: look next time
                if newer and newer != path:
                    path, start, watch = newer, 0, TurnWatch(nonce)
        raise AgentError(f"the {session} session is still working; I stopped waiting")

    async def _ask_hermes(self, session: str, prompt: str, nonce: str, timeout: float, path: str) -> str:
        """Type the prompt and wait for Hermes' own turn-end event carrying that nonce (never the screen)."""
        home = self.home or (await self._sh('printf %s "$HOME"')).strip()
        reader = f"{home}/.telerouter/hermes-event-reader.py"
        if not re.match(r"^/[A-Za-z0-9_./-]+\.py$", reader):
            raise AgentError(f"could not place the event reader on {self.machine.name} (home {home!r})")
        if not await self._write_remote(reader, HERMES_EVENT_READER):
            raise AgentError(f"could not write {reader} on {self.machine.name}")
        start = int((await self._sh(f"wc -c < {ssh.q(path)} 2>/dev/null || echo 0")).strip() or 0)
        await self._type(session, prompt)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(2)
            out = await self._poll(
                f"F={start}; S=$(wc -c < {ssh.q(path)} 2>/dev/null || echo 0); "
                f"[ \"${{S:-0}}\" -lt \"$F\" ] && F=0; "
                f"tail -c +$((F + 1)) {ssh.q(path)} 2>/dev/null | python3 {ssh.q(reader)} {ssh.q(nonce)}")
            line = out.strip().splitlines()[-1].strip() if out and out.strip() else ""
            if not line:
                continue
            try:
                reply = json.loads(line).get("reply")
            except ValueError:
                continue
            return (str(reply or "").strip() or "Done.")
        raise AgentError(f"the {session} session is still working; I stopped waiting")

    async def _write_remote(self, path: str, content: str) -> bool:
        tmp = f"{path}.tmp{secrets.token_hex(3)}"
        out = await self._sh(f"umask 077; mkdir -p {ssh.q(os.path.dirname(path))} && cat > {ssh.q(tmp)} && "
                             f"chmod 600 {ssh.q(tmp)} && mv -f {ssh.q(tmp)} {ssh.q(path)} && echo ok",
                             input=content)
        return "ok" in out

    async def _hermes_events(self) -> str:
        """The Hermes hook-event file on this machine ("" when telerouter's hooks are not installed there).

        Hermes hooks are global to the host's install, so any of telerouter's Hermes agents there records the
        events of every session - including task sessions and sessions other people started.
        """
        out = await self._sh(f"{_paths()}; ls -t \"$HOME\"/.telerouter/*/events.jsonl 2>/dev/null | head -1")
        path = out.strip().splitlines()[0].strip() if out.strip() else ""
        return path if re.match(r"^[A-Za-z0-9_./ -]+\.jsonl$", path) else ""

    async def _ask_screen(self, session: str, prompt: str, timeout: float) -> str:
        pane = f"={session}:"
        before = await self._sh(self._tmux("capture-pane", "-p", "-t", pane))
        await self._type(session, prompt)
        last, stable, changed = "", 0, False
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(2)
            now = await self._poll(self._tmux("capture-pane", "-p", "-t", pane))
            if not now:
                continue
            changed = changed or now != before
            stable = stable + 1 if now == last else 0
            last = now
            if changed and stable >= 3:
                old = set(before.splitlines())
                new = [ln for ln in now.splitlines() if ln.strip() and ln not in old and "telerouter #" not in ln]
                return "\n".join(new[-15:]) or "Done."
        raise AgentError(f"the {session} session is still working; I stopped waiting")

    def info(self) -> dict:
        return {"id": self.machine.id, "state": self.state, "error": self.error, "sessions": self.sessions}


ROUTE_IDLE_S = 15 * 60
SWITCH_WAIT_S = 45
_EXIT = re.compile(r"\b(disconnect|(leave|exit|end|close|quit) (the |this )?(session|tmux|connection)|"
                   r"stop talking to (it|the session)|that'?s all for (the|this) session)\b", re.I)


class Route:
    """A speaker or phone call that talks to a tmux session instead of its agent."""

    def __init__(self, machine_id: str, session: str, label: str):
        self.machine_id = machine_id
        self.session = session
        self.label = label
        self.last = time.time()

    def expired(self) -> bool:
        return time.time() - self.last > ROUTE_IDLE_S


def is_exit(text: str, agent_name: str = "") -> bool:
    """A short sentence that leaves the session ("back to Jarvis", "disconnect", "leave the session")."""
    t = " ".join(re.sub(r"[^\w' ]", " ", (text or "").lower()).split())
    if not t or len(t.split()) > 7:                 # longer sentences are meant for the session
        return False
    names = {"jarvis", "the assistant", "assistant"} | ({agent_name.lower()} if agent_name else set())
    return any(f"back to {n}" in t for n in names) or bool(_EXIT.search(t))


def claude_project_dir(cwd: str) -> str:
    """Claude Code's folder name for a working directory: every non-alphanumeric character becomes '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def hermes_model_config(text: str) -> tuple[str, str]:
    """(model, provider) from awk's "default: x" / "provider: y" lines; unsafe values are dropped."""
    found = {}
    for line in text.splitlines():
        k, _, v = line.strip().partition(" ")
        v = v.strip().strip("\"'")
        if k in ("default:", "provider:") and v and MODEL_RE.match(v) and not v.startswith("-"):
            found.setdefault(k[:-1], v)
    return found.get("default", ""), found.get("provider", "")
