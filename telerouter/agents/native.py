"""One structured provider turn per SSH channel. Only the provider conversation id survives."""
import asyncio
import contextlib
import json
import shlex

import asyncssh

from .runtime import AgentError, _paths


class Session:
    def __init__(self, kind, cwd, remember, *, sid="", model="", effort="", permissions="default",
                 files="", instructions="", servers=None):
        self.kind, self.cwd, self.remember = kind, cwd, remember
        self.sid, self.model, self.effort = sid, model, effort
        self.permissions, self.files = permissions, files
        self.instructions, self.servers = instructions, servers or {}
        self.proc = self.turn = None
        self.tokens = 0
        self.seq = 0
        self.parts = []
        self.interrupted = False

    def command(self):
        args = {"codex": ["codex", "app-server"], "hermes": ["hermes", "acp"],
                "claude": ["claude", "-p", "--output-format", "stream-json", "--verbose"]}[self.kind]
        prefix = f"{_paths()}; cd {shlex.quote(self.cwd)} || exit 1; "
        if self.kind == "codex" and self.files:
            prefix += f'D={shlex.quote(self.files)}; export TR_MCP_TOKEN="$(cat "$D/mcp-token")"; '
            for i, server in enumerate(list(self.servers.values())[1:]):
                if server.get("bearer_token_env_var"):
                    prefix += f'export TR_EXTRA_{i}="$(cat "$D/codex-{i}")"; '
        if self.kind == "claude":
            if self.sid:
                args += ["--resume", self.sid]
            for flag, val in [("--model", self.model), ("--effort", self.effort),
                              ("--permission-mode", self.permissions)]:
                if val:
                    args += [flag, val]
            if self.files:
                prefix += f'D={shlex.quote(self.files)}; [ ! -s "$D/extra-ca.pem" ] || export NODE_EXTRA_CA_CERTS="$D/extra-ca.pem"; '
                args += ["--settings", self.files + "/settings.json", "--mcp-config", self.files + "/mcp.json"]
            if self.instructions:
                prefix += 'SNAP=""; claude --help | grep -q -- --system-prompt-snapshot && SNAP="--system-prompt-snapshot off"; '
                return prefix + "exec " + shlex.join(args) + ' $SNAP --append-system-prompt "$(cat "$D/instructions.md")"'
        return prefix + "exec " + shlex.join(args)

    async def ask(self, conn, prompt, timeout):
        if self.proc or not conn:
            raise AgentError("session busy or disconnected")
        try:
            async with asyncio.timeout(timeout):
                self.proc = await conn.create_process(self.command(), stderr=asyncssh.DEVNULL)
                if self.kind == "claude":
                    return await self.claude(prompt)
                if self.kind == "codex":
                    return await self.codex(prompt)
                return await self.hermes(prompt)
        except TimeoutError as exc:
            await self.interrupt()
            raise AgentError(f"{self.kind} timed out, interruption requested, outcome unknown") from exc
        except asyncio.CancelledError:
            await self.interrupt()
            raise
        except (ValueError, TypeError, KeyError, AttributeError, OSError, asyncssh.Error) as exc:
            raise AgentError(f"{self.kind} protocol or connection failure, outcome unknown") from exc
        finally:
            if self.proc:
                self.proc.close()
                self.proc = None

    async def interrupt(self):
        self.interrupted = True
        if not self.proc:
            return
        with contextlib.suppress(Exception):
            if self.kind == "codex" and self.turn:
                self.send("turn/interrupt", {"threadId": self.sid, "turnId": self.turn}, self.seq + 1)
            elif self.kind == "hermes" and self.sid:
                self.send("session/cancel", {"sessionId": self.sid})
            else:
                self.proc.terminate()
            await asyncio.sleep(.15)
        if self.proc:
            self.proc.close()

    async def read(self):
        line = await self.proc.stdout.readline()
        if self.interrupted:
            raise AgentError("interruption requested")
        if not line:
            raise AgentError(f"{self.kind} disconnected, outcome unknown. Check sign-in and CLI version.")
        if len(line) > 32 << 20:
            raise AgentError("provider event too large")
        return json.loads(line)

    def save(self, sid):
        if not isinstance(sid, str) or not sid or len(sid) > 256:
            raise AgentError("invalid provider session id")
        if self.sid and sid != self.sid:
            raise AgentError("provider returned a different conversation")
        if not self.sid:
            self.sid = sid
            self.remember(sid)

    async def claude(self, prompt):
        self.proc.stdin.write(prompt)
        self.proc.stdin.write_eof()
        while True:
            event = await self.read()
            if event.get("type") == "assistant":
                usage = event.get("message", {}).get("usage", {})
                self.tokens = sum(usage.get(k, 0) for k in ("input_tokens", "cache_creation_input_tokens",
                                                           "cache_read_input_tokens", "output_tokens"))
            if event.get("type") == "result":
                if event.get("is_error") or event.get("subtype") != "success":
                    raise AgentError("Claude Code failed. Check sign-in, session history and model access.")
                self.save(event["session_id"])
                return event.get("result") or "(no text reply)"

    def send(self, method, params, seq=None):
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        if seq is not None:
            msg["id"] = seq
        self.proc.stdin.write(json.dumps(msg) + "\n")

    async def rpc(self, method, **params):
        self.seq += 1
        self.send(method, params, self.seq)
        while True:
            msg = await self.read()
            if "method" in msg:
                self.event(msg)
            elif msg.get("id") == self.seq:
                if "error" in msg:
                    raise AgentError(f"{self.kind} rejected {method}. Check version, permissions and session.")
                return msg["result"]

    def event(self, msg):
        if "id" in msg:
            # Never grant a tool/permission request on behalf of a user.
            raise AgentError(f"{self.kind} requires interactive approval")
        p = msg.get("params", {})
        if self.kind == "hermes":
            update = p.get("update", {})
            if (msg["method"] == "session/update" and p.get("sessionId") == self.sid
                    and update.get("sessionUpdate") == "agent_message_chunk"):
                self.parts.append(update["content"].get("text", ""))
        elif p.get("threadId") == self.sid:
            if msg["method"] == "thread/tokenUsage/updated":
                self.tokens = p["tokenUsage"]["last"]["totalTokens"]
            if msg["method"] == "item/completed" and p.get("turnId") == self.turn:
                item = p["item"]
                if item["type"] == "agentMessage" and item.get("phase") != "commentary":
                    self.parts.append(item["text"])

    async def codex(self, prompt):
        await self.rpc("initialize", clientInfo={"name": "telerouter", "version": "1"})
        self.send("initialized", {})
        opts = {"cwd": self.cwd, "approvalPolicy": "untrusted", "sandbox": "read-only"}
        if self.model:
            opts["model"] = self.model
        if self.instructions:
            opts["developerInstructions"] = self.instructions
        if self.servers:
            opts["config"] = {"mcp_servers": self.servers}
        if self.sid:
            opts["threadId"] = self.sid
        result = await self.rpc("thread/resume" if self.sid else "thread/start", **opts)
        self.save(result["thread"]["id"])
        turn = await self.rpc("turn/start", threadId=self.sid, input=[{"type": "text", "text": prompt}],
                              **({"effort": self.effort} if self.effort else {}))
        self.turn = turn["turn"]["id"]
        while True:
            msg = await self.read()
            if "method" not in msg:
                continue
            self.event(msg)
            p = msg.get("params", {})
            if (msg["method"] == "turn/completed" and p.get("threadId") == self.sid
                    and p["turn"]["id"] == self.turn):
                if p["turn"]["status"] != "completed":
                    raise AgentError("Codex turn failed or interrupted")
                return "\n".join(self.parts).strip() or "(no text reply)"

    async def hermes(self, prompt):
        await self.rpc("initialize", protocolVersion=1, clientCapabilities={})
        opts = {"cwd": self.cwd, "mcpServers": [
            {"name": name, "type": "http", "url": s["url"],
             "headers": [{"name": k, "value": v} for k, v in s.get("http_headers", {}).items()]}
            for name, s in self.servers.items()]}
        if self.sid:
            await self.rpc("session/load", sessionId=self.sid, **opts)
        else:
            self.save((await self.rpc("session/new", **opts))["sessionId"])
        if self.model:
            await self.rpc("session/set_model", sessionId=self.sid, modelId=self.model)
        self.parts.clear()  # load can replay previous turns
        result = await self.rpc("session/prompt", sessionId=self.sid,
                                prompt=[{"type": "text", "text": prompt}])
        if result["stopReason"] != "end_turn":
            raise AgentError("Hermes turn did not complete")
        return "".join(self.parts).strip() or "(no text reply)"
