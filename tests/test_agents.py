"""Agent drivers and reply matching (no SSH): launch scripts, hook files, event correlation, Hermes config."""

import asyncio
import json
import os
import subprocess
import sys

import pytest

from telerouter.agents.drivers import HERMES_CONFIGURE, ClaudeDriver, HermesDriver, make_driver
from telerouter.agents.runtime import AgentRuntime, Pending, Source
from telerouter.models import Agent


def agent(**kw):
    base = dict(name="Jarvis", host="10.0.0.5", username="me", host_key="ssh-ed25519 AAAA", session_uuid="u-1")
    base.update(kw)
    return Agent(**base)


def test_claude_launch_uses_model_effort_hooks_and_mcp():
    d = make_driver(agent(), "/home/me/.telerouter/x", "/home/me/proj", "http://127.0.0.1:47801/mcp")
    assert isinstance(d, ClaudeDriver)
    files = d.files("trm_secret")
    script = files["/home/me/.telerouter/x/start.sh"][0]
    assert "--model claude-sonnet-5-5" in script and "--effort medium" in script
    assert "--permission-mode auto" in script and "--session-id u-1" in script and "--resume u-1" in script
    settings = json.loads(files["/home/me/.telerouter/x/settings.json"][0])
    assert set(settings["hooks"]) == {"UserPromptSubmit", "Stop", "Notification", "SessionStart"}
    assert settings["permissions"]["allow"] == ["mcp__telerouter"]
    mcp = json.loads(files["/home/me/.telerouter/x/mcp.json"][0])
    assert mcp["mcpServers"]["telerouter"]["headers"]["Authorization"] == "Bearer trm_secret"
    assert files["/home/me/.telerouter/x/mcp.json"][1] == 0o600
    assert "trm_secret" not in script


def test_hook_script_appends_one_json_line(tmp_path):
    d = ClaudeDriver(agent(), str(tmp_path), str(tmp_path), "http://x")
    hook = tmp_path / "hook.sh"
    hook.write_text(d.hook_script())
    hook.chmod(0o700)
    for ev in ({"hook_event_name": "Stop", "last_assistant_message": "line1\nline2"}, {"a": 1}):
        subprocess.run([str(hook)], input=json.dumps(ev, indent=2).encode(), check=True)
    lines = (tmp_path / "events.jsonl").read_text().splitlines()
    assert len(lines) == 2 and json.loads(lines[0])["last_assistant_message"] == "line1\nline2"


def test_hermes_launch_and_prompt():
    d = make_driver(agent(kind="hermes", model="anthropic/claude-sonnet-5-5", permission_mode="bypassPermissions"),
                    "/h/.telerouter/x", "/h", "http://127.0.0.1:47801/mcp")
    assert isinstance(d, HermesDriver)
    s = d.launch_script()
    assert "hermes chat -c telerouter-" in s          # Hermes 0.22+: the flag lives under `chat`
    assert "hermes -c telerouter-" in s               # older CLIs: top level
    assert "hermes chat --help" in s and "hermes --help" in s
    assert "--create-if-missing" in s and "--accept-hooks" in s and "--yolo" in s
    assert "anthropic/claude-sonnet-5-5" in s
    assert "/h/.telerouter/x/last-exit" in s
    assert d.prompt_text("hi", "telerouter #abc · Kitchen").startswith("[telerouter #abc · Kitchen] hi")
    subprocess.run(["sh", "-n"], input=s.encode(), check=True)   # syntactically valid POSIX sh


def test_hermes_launch_script_sees_a_cli_that_dies(tmp_path):
    """A CLI whose flags are rejected must leave its exit status behind (that is how telerouter notices)."""
    d = make_driver(agent(kind="hermes", name="Hermes"), str(tmp_path), str(tmp_path), "http://127.0.0.1:47801/mcp")
    script = tmp_path / "start.sh"
    script.write_text(d.launch_script())
    fake = tmp_path / ".local" / "bin"                 # first entry of the driver's PATH
    fake.mkdir(parents=True)
    # a modern CLI: `chat --help` advertises the flag, the real launch fails and exits 2
    (fake / "hermes").write_text('#!/bin/sh\nif [ "$1" = chat ] && [ "$2" = --help ]; then\n'
                                 '  echo "  --create-if-missing   With -c/--continue <name>"\n  exit 0\nfi\nexit 2\n')
    (fake / "hermes").chmod(0o755)
    subprocess.run(["sh", str(script)], check=False, timeout=30, cwd=str(tmp_path),
                   env={**os.environ, "HOME": str(tmp_path), "PATH": "/usr/bin:/bin",
                        "TELEROUTER_EXIT_SLEEP": "0"})
    assert (tmp_path / "last-exit").read_text().strip() == "2"


def test_hermes_launch_script_reports_a_cli_with_neither_form(tmp_path):
    """No `chat` flag and no top-level flag: exit 3 with a message, instead of launching something that fails."""
    d = make_driver(agent(kind="hermes"), str(tmp_path), str(tmp_path), "http://127.0.0.1:47801/mcp")
    script = tmp_path / "start.sh"
    script.write_text(d.launch_script())
    fake = tmp_path / ".local" / "bin"
    fake.mkdir(parents=True)
    (fake / "hermes").write_text("#!/bin/sh\nexit 0\n")   # --help succeeds but never lists the flag
    (fake / "hermes").chmod(0o755)
    subprocess.run(["sh", str(script)], check=False, timeout=30, cwd=str(tmp_path),
                   env={**os.environ, "HOME": str(tmp_path), "PATH": "/usr/bin:/bin",
                        "TELEROUTER_EXIT_SLEEP": "0"})
    assert (tmp_path / "last-exit").read_text().strip() == "3"


async def test_agent_that_dies_at_launch_is_reported(monkeypatch):
    import telerouter.agents.runtime as rtmod
    monkeypatch.setattr(rtmod, "START_CHECK_SECONDS", 0.001)
    rt = runtime("hermes")

    async def dead(self, cmd, check=False, timeout=30, input=None):
        return "2" if "last-exit" in cmd else ""

    monkeypatch.setattr(type(rt), "_sh", dead)
    assert await rt._verify_started() == "exit status 2"


async def test_agent_still_up_after_launch_is_accepted(monkeypatch):
    import telerouter.agents.runtime as rtmod
    monkeypatch.setattr(rtmod, "START_CHECK_SECONDS", 0.001)
    rt = runtime("hermes")

    async def alive(self, cmd, check=False, timeout=30, input=None):
        if "last-exit" in cmd:
            return ""
        return "yes" if "has-session" in cmd else ""

    monkeypatch.setattr(type(rt), "_sh", alive)
    assert await rt._verify_started() == ""


def test_hermes_configure_merges_config(tmp_path):
    yaml = pytest.importorskip("yaml")
    home = tmp_path / "hermes"
    home.mkdir()
    (home / "config.yaml").write_text("model: x\nmcp_servers:\n  github:\n    command: npx\n")
    tok = tmp_path / "tok"
    tok.write_text("trm_abc")
    script = tmp_path / "configure.py"
    script.write_text(HERMES_CONFIGURE)
    env = {**os.environ, "HERMES_HOME": str(home)}
    for _ in range(2):           # idempotent
        subprocess.run([sys.executable, str(script), "http://127.0.0.1:47801/mcp", str(tok), "/h/hook.sh"],
                       check=True, env=env, capture_output=True)
    cfg = yaml.safe_load((home / "config.yaml").read_text())
    assert cfg["model"] == "x" and "github" in cfg["mcp_servers"]
    assert cfg["mcp_servers"]["telerouter"]["headers"]["Authorization"] == "Bearer trm_abc"
    assert [h["command"] for h in cfg["hooks"]["post_llm_call"]] == ["/h/hook.sh"]
    allow = json.loads((home / "shell-hooks-allowlist.json").read_text())
    assert {"event": "post_llm_call", "command": "/h/hook.sh"} in allow["approvals"]
    assert list(home.glob("config.yaml.bak-telerouter-*"))


class _Eng:
    pass


def runtime(kind="claude"):
    rt = AgentRuntime(_Engine2(), agent(kind=kind))
    return rt


async def test_claude_reply_matches_only_our_prompt():
    rt = runtime()
    fut = asyncio.get_running_loop().create_future()
    rt.pending = Pending("ab12", "hi", Source("speaker", "Kitchen"), fut)
    await rt._on_event({"hook_event_name": "UserPromptSubmit", "session_id": "S", "prompt": "typed by hand"})
    await rt._on_event({"hook_event_name": "Stop", "session_id": "S", "last_assistant_message": "not ours"})
    assert not fut.done()
    await rt._on_event({"hook_event_name": "UserPromptSubmit", "session_id": "S",
                        "prompt": "[telerouter #ab12 · Kitchen] hi"})
    await rt._on_event({"hook_event_name": "Stop", "session_id": "OTHER", "last_assistant_message": "wrong session"})
    assert not fut.done()
    await rt._on_event({"hook_event_name": "Stop", "session_id": "S", "stop_hook_active": False,
                        "last_assistant_message": "Paris."})
    assert fut.result() == "Paris."


async def test_claude_permission_notification_reaches_the_speaker():
    rt = runtime()
    notes = []

    async def note(msg):
        notes.append(msg)
    fut = asyncio.get_running_loop().create_future()
    rt.pending = Pending("cd34", "x", Source("speaker", "Kitchen"), fut)
    rt.pending.on_note = note
    await rt._on_event({"hook_event_name": "UserPromptSubmit", "session_id": "S", "prompt": "[telerouter #cd34] x"})
    await rt._on_event({"hook_event_name": "Notification", "session_id": "S", "message": "Claude needs permission"})
    assert notes == ["Claude needs permission"]


async def test_hermes_reply_matches_by_nonce():
    rt = runtime("hermes")
    fut = asyncio.get_running_loop().create_future()
    rt.pending = Pending("ef56", "x", Source("phone", "call"), fut)
    await rt._on_event({"hook_event_name": "post_llm_call", "session_id": "T",
                        "extra": {"user_message": "something else", "assistant_response": "no"}})
    assert not fut.done()
    await rt._on_event({"hook_event_name": "post_llm_call", "session_id": "T",
                        "extra": {"user_message": "[telerouter #ef56 · call] x", "assistant_response": "Done."}})
    assert fut.result() == "Done."


def test_trust_dialog_selects_yes_even_when_no_is_preselected():
    screen = """ Accessing workspace:
 /root/jarvis
 Quick safety check: Is this a project you created or one you trust?
 ❯ No, exit
   Yes, I trust this folder
 Enter to confirm · Esc to cancel"""
    d = ClaudeDriver(agent(), "/d", "/w", "http://x")
    # only the move: Enter waits until the screen shows the cursor on "Yes" (a dropped arrow + Enter = "No, exit")
    assert d.dialog_keys(screen) == ["Down"]
    assert d.dialog_keys(screen.replace("❯ No, exit", "  No, exit").replace("   Yes, I trust", " ❯ Yes, I trust")) == ["Enter"]
    assert d.dialog_keys(screen.replace("❯", " ")) == []      # no cursor drawn yet: never a blind Enter
    old_style = "Do you trust the files in this folder?\n ❯ 1. Yes, proceed\n   2. No, exit"
    assert d.dialog_keys(old_style) == ["Enter"]    # older wording: "Yes, proceed" is already selected


def test_extra_mcp_servers_reach_claude_with_permissions_and_instructions():
    from telerouter.models import ExtraMcpServer
    a = agent(mcp_servers=[ExtraMcpServer(name="home-assistant", url="https://ha.example.com/api/mcp", token="llat",
                                          description="lights and switches"),
                           ExtraMcpServer(name="off", url="https://x.example/mcp", enabled=False),
                           ExtraMcpServer(name="ask", url="https://y.example/mcp", auto_approve=False)])
    files = make_driver(a, "/d", "/w", "http://127.0.0.1:47801/mcp").files("trm_x")
    mcp = json.loads(files["/d/mcp.json"][0])["mcpServers"]
    assert mcp["home-assistant"] == {"type": "http", "url": "https://ha.example.com/api/mcp",
                                     "headers": {"Authorization": "Bearer llat"}}
    assert "off" not in mcp and "headers" not in mcp["ask"]
    allow = json.loads(files["/d/settings.json"][0])["permissions"]["allow"]
    assert allow == ["mcp__telerouter", "mcp__home-assistant"]
    instr = files["/d/instructions.md"][0]
    assert '"home-assistant": lights and switches' in instr and "smart-home" in instr and "llat" not in instr


def test_extra_mcp_server_validation():
    from telerouter.models import ExtraMcpServer
    for bad in ({"name": "telerouter", "url": "https://a.b/mcp"}, {"name": "ha", "url": "http://192.168.1.2:8123/api/mcp"},
                {"name": "Bad Name", "url": "https://a.b"}):
        with pytest.raises(ValueError):
            ExtraMcpServer(**bad)
    with pytest.raises(ValueError):
        agent(mcp_servers=[{"name": "ha", "url": "https://a.b"}, {"name": "ha", "url": "https://c.d"}])


def test_hermes_configure_adds_and_removes_extra_servers(tmp_path):
    yaml = pytest.importorskip("yaml")
    home = tmp_path / "hermes"
    home.mkdir()
    (home / "config.yaml").write_text("mcp_servers:\n  mine:\n    command: x\n")
    d = tmp_path / "tr"
    d.mkdir()
    (d / "tok").write_text("trm_abc")
    script = d / "configure.py"
    script.write_text(HERMES_CONFIGURE)
    env = {**os.environ, "HERMES_HOME": str(home)}

    def run(extra):
        (d / "extra.json").write_text(json.dumps(extra))
        subprocess.run([sys.executable, str(script), "http://127.0.0.1:47801/mcp", str(d / "tok"), "/h/hook.sh",
                        str(d / "extra.json")], check=True, env=env, capture_output=True)
        return yaml.safe_load((home / "config.yaml").read_text())["mcp_servers"]

    s = run({"home-assistant": {"url": "https://ha/api/mcp", "headers": {"Authorization": "Bearer t"}}})
    assert set(s) == {"mine", "telerouter", "home-assistant"}
    s = run({})
    assert set(s) == {"mine", "telerouter"}                  # ours removed, the owner's kept


def test_reset_keys():
    c = make_driver(agent(), "/d", "/w", "http://x")
    assert c.reset_keys("clear", "") == ["/clear", "Enter"]
    assert c.reset_keys("compact", "the  Proxmox\nwork") == ["/compact the Proxmox work", "Enter"]
    h = make_driver(agent(kind="hermes"), "/d", "/w", "http://x")
    assert h.reset_keys("compact", "x") == ["/compress x", "Enter"]
    # Hermes' clear is a titled /new: `hermes chat -c telerouter-<id>` then resumes the new conversation
    keys = h.reset_keys("clear", "")
    assert keys[0].startswith(f"/new telerouter-{h.agent.id} #") and keys[0].split("#")[1].isdigit()
    assert keys[1] == "Enter"


def test_hermes_context_size_from_its_status_bar():
    from telerouter.agents.drivers import hermes_context_size
    bar = " \u2624 deepseek-flash \u00b7 ~75.5K/1M \u00b7 [\u2588\u2591\u2591] ~7% \u00b7 \u25ce 98.6% \u00b7 \u2191 143 t..."
    assert hermes_context_size("answer text 12K/40K\n" + bar + "\n") == 75500
    assert hermes_context_size(" \u2624 claude-sonnet-5-5 \u00b7 212K/1M \u00b7 [\u2588\u2588] 21%") == 212000
    assert hermes_context_size(" \u2624 m \u00b7 1.25M/2M") == 1250000
    assert hermes_context_size(" \u2624 m \u00b7 830/200K") == 830
    assert hermes_context_size(" \u2624 deepseek-flash \u00b7 ctx -- \u00b7 [\u2591\u2591] -- \u00b7 1s") is None
    assert hermes_context_size(" \u2624 m \u00b7 4.6s") is None                # narrow pane: no detail
    assert hermes_context_size("no status bar 10K/20K") is None


class _Store:
    def __init__(self):
        self.saved = 0

    def save(self):
        self.saved += 1


class _Engine2:
    def __init__(self):
        self.store = _Store()


async def test_reset_runs_after_the_turn_and_session_id_follows_clear():
    rt = AgentRuntime(_Engine2(), agent())
    rt.driver = make_driver(rt.agent, "/d", "/w", "http://x")
    sent = []

    async def fake_sh(cmd, check=False, input=None, timeout=30):
        sent.append(cmd)
        if cmd.startswith("tail"):
            return json.dumps({"type": "assistant", "message": {"usage": {
                "input_tokens": 10, "cache_read_input_tokens": 100000, "cache_creation_input_tokens": 2000,
                "output_tokens": 300}}}) + "\n"
        return ""
    rt._sh = fake_sh
    rt.request_reset("clear", "")
    assert rt.pending_reset and not any("send-keys" in c for c in sent)      # nothing typed mid-turn
    await rt._on_event({"hook_event_name": "Stop", "session_id": "u-1", "transcript_path": "/r/.claude/x.jsonl",
                        "last_assistant_message": "ok"})
    await asyncio.sleep(2.2)
    typed = [c for c in sent if "send-keys" in c]
    assert any("/clear" in c for c in typed) and typed[-1].endswith("Enter")
    assert rt.pending_reset is None
    # after /clear the agent reports a new session id: resume that one from now on
    await rt._on_event({"hook_event_name": "UserPromptSubmit", "session_id": "u-2", "prompt": "hi"})
    assert rt.agent.session_uuid == "u-2" and rt.engine.store.saved == 1


async def test_context_size_is_measured_after_each_turn():
    rt = AgentRuntime(_Engine2(), agent())
    rt.driver = make_driver(rt.agent, "/d", "/w", "http://x")

    async def fake_sh(cmd, check=False, input=None, timeout=30):
        return json.dumps({"type": "assistant", "message": {"usage": {
            "input_tokens": 5, "cache_read_input_tokens": 111000, "output_tokens": 95}}}) + "\n"
    rt._sh = fake_sh
    await rt._on_event({"hook_event_name": "Stop", "session_id": "u-1", "transcript_path": "/r/.claude/x.jsonl"})
    await asyncio.sleep(0.05)
    assert rt.context_tokens == 111100


def test_turn_end_without_stop_hook_is_noticed():
    from telerouter.agents.runtime import turn_end_without_stop
    L = lambda **e: json.dumps(e)  # noqa: E731
    prompt = L(type="user", message={"content": "[telerouter #ab12 · phone] Turn on the lights."})
    limit = L(type="assistant", message={"content": [{"type": "text", "text": "You've hit your session limit · resets 7:10pm"}]})
    end = L(type="system", subtype="turn_duration", durationMs=705)
    assert turn_end_without_stop("\n".join([prompt, limit]), "ab12") is None            # still running
    assert turn_end_without_stop("\n".join([prompt, limit, end]), "ab12").startswith("You've hit")
    other = L(type="user", message={"content": "[telerouter #zz99] later"})
    assert turn_end_without_stop("\n".join([prompt, end, other, limit, end]), "ab12") == ""
    assert turn_end_without_stop("\n".join([limit, end]), "ab12") is None                # not our prompt


async def test_mid_turn_detection_from_events():
    rt = AgentRuntime(_Engine2(), agent())
    rt.driver = make_driver(rt.agent, "/d", "/w", "http://x")
    lines = {"v": ""}

    async def fake_sh(cmd, check=False, input=None, timeout=30):
        return lines["v"]
    rt._sh = fake_sh
    ev = lambda n: json.dumps({"hook_event_name": n})  # noqa: E731
    lines["v"] = "\n".join([ev("UserPromptSubmit"), ev("Stop"), ev("Notification")])
    assert not await rt._mid_turn()
    lines["v"] = "\n".join([ev("Stop"), ev("UserPromptSubmit")])
    assert await rt._mid_turn()


def _ca_and_chain(tmp_path):
    """A CA and a server certificate for 127.0.0.1 signed by it (openssl CLI)."""
    def ossl(*a):
        subprocess.run(["openssl", *a], check=True, capture_output=True, cwd=tmp_path)
    ossl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", "ca.key",
         "-out", "ca.pem", "-days", "30", "-subj", "/CN=Test CA", "-addext", "basicConstraints=critical,CA:TRUE",
         "-addext", "keyUsage=critical,keyCertSign")
    ossl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", "srv.key",
         "-out", "srv.csr", "-subj", "/CN=127.0.0.1")
    (tmp_path / "ext.cnf").write_text("subjectAltName=IP:127.0.0.1\nbasicConstraints=CA:FALSE\n")
    ossl("x509", "-req", "-in", "srv.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial", "-days", "30",
         "-out", "srv.pem", "-extfile", "ext.cnf")
    (tmp_path / "chain.pem").write_text((tmp_path / "srv.pem").read_text() + (tmp_path / "ca.pem").read_text())
    return (tmp_path / "ca.pem").read_text()


def test_extra_mcp_server_with_a_pinned_ca_reaches_claude(tmp_path):
    from telerouter.models import ExtraMcpServer
    ca = _ca_and_chain(tmp_path)
    s = ExtraMcpServer(name="ir-remote", url="https://192.168.1.20:8098/mcp", token="irr_x", tls_ca=ca)
    files = make_driver(agent(mcp_servers=[s, ExtraMcpServer(name="ha", url="https://ha.example.com/api/mcp")]),
                        "/d", "/w", "http://127.0.0.1:47801/mcp").files("trm_x")
    assert files["/d/extra-ca.pem"] == (ca.strip() + "\n", 0o600)
    assert 'export NODE_EXTRA_CA_CERTS="$DIR/extra-ca.pem"' in files["/d/start.sh"][0]
    assert make_driver(agent(), "/d", "/w", "u").files("t")["/d/extra-ca.pem"][0] == ""   # none: the file is empty
    for bad in ("not a cert", ca + ca, "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----"):
        with pytest.raises(ValueError):
            ExtraMcpServer(name="x", url="https://a.b/mcp", tls_ca=bad)


async def test_fetch_ca_takes_the_top_of_the_presented_chain(tmp_path):
    import ssl

    from telerouter.router.integrations import fetch_ca
    ca = _ca_and_chain(tmp_path)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(tmp_path / "chain.pem", tmp_path / "srv.key")
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0, ssl=ctx)
    port = server.sockets[0].getsockname()[1]
    try:
        pem, fp = await fetch_ca(f"https://127.0.0.1:{port}/mcp")
    finally:
        server.close()
    assert ssl.PEM_cert_to_DER_cert(pem) == ssl.PEM_cert_to_DER_cert(ca) and len(fp) == 64


def test_hook_script_drops_the_conversation_history(tmp_path):
    """The turn's event carries the whole conversation (~1 MB): trimming it keeps every event small, and a
    line that cannot be trimmed is still appended (the hook must never cost the agent its turn)."""
    d = ClaudeDriver(agent(), str(tmp_path), str(tmp_path), "http://x")
    hook = tmp_path / "hook.sh"
    hook.write_text(d.hook_script())
    hook.chmod(0o700)
    ev = {"hook_event_name": "post_llm_call", "session_id": "s",
          "extra": {"user_message": "[telerouter #abc123 · task] go", "assistant_response": "Done.",
                    "conversation_history": [{"role": "user", "content": "x" * 400000}]}}
    subprocess.run([str(hook)], input=json.dumps(ev).encode(), check=True)
    line = (tmp_path / "events.jsonl").read_text().strip()
    assert len(line) < 2000 and "conversation_history" not in line
    assert json.loads(line)["extra"]["assistant_response"] == "Done."
    subprocess.run([str(hook)], input=b'{"broken": ', check=True)
    assert (tmp_path / "events.jsonl").read_text().splitlines()[-1].strip() == '{"broken":'


class _TokenStore:
    def __init__(self, cfg):
        self.config = cfg
        self.saves = 0

    def save(self):
        self.saves += 1

    def mcp_token(self, tid):
        return next((t for t in self.config.mcp_tokens if t.id == tid), None)


def test_start_reuses_the_agents_mcp_token(tmp_path):
    """A (re)start must hand out the token the agent host already has.

    Rotating it on every start left a running agent's gateway holding a dead token: its calls got
    401 until the next config check and the voice answer said the MCP server was down.
    """
    from types import SimpleNamespace

    from telerouter.models import McpToken
    from telerouter.security import token_hash

    cfg = SimpleNamespace(mcp_tokens=[McpToken(id="t1", name="agent Jarvis", agent_id="a1",
                                               token_hash=token_hash("trm_kept"))])
    store = _TokenStore(cfg)
    rt = AgentRuntime(SimpleNamespace(store=store), agent(id="a1", mcp_token_id="t1"))
    rt.home = "/home/me"

    async def host_has(cmd, check=False, input=None, timeout=30):
        return "trm_kept\n" if "/mcp-token" in cmd else ""

    rt._sh = host_has
    assert asyncio.run(rt._issue_mcp_token()) == "trm_kept"
    assert store.saves == 0                      # nothing rotated, nothing written back

    async def host_lost_it(cmd, check=False, input=None, timeout=30):
        return ""

    rt._sh = host_lost_it
    fresh = asyncio.run(rt._issue_mcp_token())
    assert fresh.startswith("trm_") and fresh != "trm_kept"
    assert store.saves == 1 and token_hash(fresh) == cfg.mcp_tokens[0].token_hash


async def test_hermes_clear_after_the_turn_and_context_from_the_status_bar():
    rt = AgentRuntime(_Engine2(), agent(kind="hermes", session_uuid=""))
    rt.driver = make_driver(rt.agent, "/d", "/w", "http://x")
    sent = []

    async def fake_sh(cmd, check=False, input=None, timeout=30):
        sent.append(cmd)
        if "capture-pane" in cmd:
            return "\u276f\n \u2624 deepseek-flash \u00b7 ~143K/1M \u00b7 [\u2588\u2591] ~14%\n"
        return ""
    rt._sh = fake_sh
    rt.request_reset("clear", "")                                # Hermes can clear now
    await rt._on_event({"hook_event_name": "post_llm_call", "session_id": "local-1",
                        "extra": {"assistant_response": "ok"}})
    await rt._on_event({"hook_event_name": "on_session_end", "session_id": "local-1", "extra": {"completed": True}})
    await asyncio.sleep(2.3)
    typed = [c for c in sent if "send-keys" in c]
    assert any(f"/new telerouter-{rt.agent.id} #" in c for c in typed) and typed[-1].endswith("Enter")
    assert rt.pending_reset is None and rt.engine.store.saved == 0   # no Claude session id bookkeeping


async def test_hermes_context_size_is_read_after_each_turn():
    rt = AgentRuntime(_Engine2(), agent(kind="hermes", session_uuid=""))
    rt.driver = make_driver(rt.agent, "/d", "/w", "http://x")

    async def fake_sh(cmd, check=False, input=None, timeout=30):
        return " \u2624 deepseek-flash \u00b7 ~143K/1M \u00b7 [\u2588\u2591] ~14%\n" if "capture-pane" in cmd else ""
    rt._sh = fake_sh
    await rt._on_event({"hook_event_name": "on_session_end", "session_id": "local-1", "extra": {"completed": True}})
    await asyncio.sleep(1.2)
    assert rt.context_tokens == 143000


async def test_new_conversation_on_hermes_types_a_titled_new_instead_of_restarting():
    rt = AgentRuntime(_Engine2(), agent(kind="hermes", session_uuid=""))
    from telerouter.agents.runtime import AgentError
    with pytest.raises(AgentError):
        rt.new_conversation()                                    # not running: nothing to type into
    rt.driver = make_driver(rt.agent, "/d", "/w", "http://x")
    rt._ready.set()
    sent = []

    async def fake_sh(cmd, check=False, input=None, timeout=30):
        sent.append(cmd)
        return ""
    rt._sh = fake_sh
    rt.new_conversation()
    await asyncio.sleep(2.2)
    assert any("/new telerouter-" in c for c in sent) and not rt._restart.is_set()
    c = AgentRuntime(_Engine2(), agent())
    c.new_conversation()
    assert c._restart.is_set()                                   # Claude Code: restart on the new session id


def test_header_asks_to_compact_only_over_the_limit():
    from telerouter.agents.runtime import request_header
    assert request_header("ab12", "iMac speaker", 0, 200) == "telerouter #ab12 · iMac speaker"
    assert request_header("ab12", "x", 150_000, 200).endswith("context 150k tokens")
    over = request_header("ab12", "x", 392_000, 200)
    assert over.endswith("context 392k tokens, over your 200k limit: compact after this reply")
    assert "limit" not in request_header("ab12", "x", 392_000, 0)                # 0 = off


def test_instructions_explain_the_limit_and_live_device_state():
    from telerouter.agents.drivers import voice_instructions
    a = agent()
    assert a.context_limit_k == 200
    text = voice_instructions(a)
    assert "over your <N>k limit: compact after this reply" in text
    assert "never trust a device state from earlier" in text
