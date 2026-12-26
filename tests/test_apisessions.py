"""Sessions API (/v1): token scope, machine opt-in, ownership, per-session MCP files, turn states, throttling."""

import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from telerouter import tls
from telerouter.agents.machine import MachineRuntime
from telerouter.agents.runtime import AgentError
from telerouter.apisessions import ApiSessions, NewSession, SessionMcpServer, session_files, strip_ansi
from telerouter.models import Machine
from telerouter.web.app import create_app

PW = "correct horse battery"


class FakeRT:
    """A machine runtime without SSH: records what the Sessions API asks it to do."""

    def __init__(self, machine):
        self.machine = machine
        self.state = "ready"
        self.home = "/home/u"
        self.managed = {}
        self.written: dict[str, str] = {}
        self.started: list[tuple] = []
        self.killed: list[str] = []
        self.shell: list[str] = []
        self.asked: list[tuple] = []
        self.reply = "found it, imported"
        self.gate: asyncio.Event | None = None

    async def _sh(self, cmd, input=None, timeout=30):
        self.shell.append(cmd)
        if "printf ok" in cmd:
            return "ok"
        return ""

    async def _write_remote(self, path, content):
        self.written[path] = content
        return True

    async def new_session(self, name, workdir="~", by_admin=False, by_api=False, files_dir="", model="", job_servers=()):
        assert by_api
        if not self.machine.allow_api_sessions:
            raise AgentError("not allowed")
        self.started.append((name, workdir, files_dir))
        self.managed[name] = job_servers
        self.model = model
        return {"name": name, "path": "/home/u/" + workdir.lstrip("~/")}

    async def ask(self, session, text, label, on_wait=None, header="", timeout=None):
        self.asked.append((session, text, header, timeout))
        if self.gate:
            await self.gate.wait()
        return self.reply

    async def tmux_screen(self, session, history=0):
        return "\x1b[1mhello\x1b[0m from " + session

    async def kill_session(self, session):
        self.killed.append(session)

    def info(self):
        return {"id": self.machine.id, "state": self.state, "error": "", "sessions": []}

    async def stop(self):
        pass

    def start(self):
        pass


@pytest.fixture()
def env(settings):
    files = tls.ensure(settings.data_dir, [])
    public, _internal = create_app(settings, files)
    with TestClient(public, base_url="https://testserver") as c:
        eng = public.state.engine
        r = c.post("/api/setup", json={"setup_code": "ABCD-EFGH", "username": "admin", "password": PW})
        assert r.status_code == 200
        h = {"X-CSRF-Token": c.get("/api/session").json()["csrf"]}
        m = Machine(name="agents", host="h", username="u", allow_api_sessions=True)
        eng.store.config.machines.append(m)
        rt = FakeRT(m)
        eng.machine_rts = {m.id: rt}

        def token(scopes, name="adm"):
            out = c.post("/api/mcp-tokens", json={"name": name, "scopes": scopes}, headers=h).json()
            return out["token"], out["id"]

        yield c, eng, rt, token, h


def wait_for(cond, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def auth(tok):
    return {"Authorization": f"Bearer {tok}"}


def test_needs_a_token_with_the_sessions_scope(env):
    c, eng, rt, token, h = env
    assert c.get("/v1/machines").status_code == 401
    plain, _ = token(["contacts"], "laptop")
    assert c.get("/v1/machines", headers=auth(plain)).status_code == 401
    good, _ = token(["sessions"])
    r = c.get("/v1/machines", headers=auth(good))
    assert r.status_code == 200 and r.json()["machines"][0]["name"] == "agents"
    assert r.headers["cache-control"] == "no-store"
    # the token is no admin login, and an admin cookie is no credential here
    c2 = TestClient(c.app, base_url="https://testserver")
    assert c2.get("/api/status", headers=auth(good)).status_code == 401
    assert c.get("/v1/sessions").status_code == 401


def test_bad_tokens_are_throttled(env):
    c, *_ = env
    codes = [c.get("/v1/sessions", headers=auth(f"trm_wrong{i}")).status_code for i in range(9)]
    assert 429 in codes


def test_machine_must_allow_api_sessions(env):
    c, eng, rt, token, h = env
    good, _ = token(["sessions"])
    rt.machine.allow_api_sessions = False
    r = c.post("/v1/sessions", json={"prompt": "hi"}, headers=auth(good))
    assert r.status_code == 409 and "allows API sessions" in r.json()["detail"]
    assert c.get("/v1/machines", headers=auth(good)).json()["machines"] == []


def test_session_runs_the_task_and_reports_the_answer(env):
    c, eng, rt, token, h = env
    good, _ = token(["sessions"])
    r = c.post("/v1/sessions", headers=auth(good), json={
        "name": "adm-job-1", "folder": "~/adm/job-1", "prompt": "find the book",
        "mcp_servers": [{"name": "adm", "url": "https://adm.lan:8450/mcp", "token": "adj_secret123"}]})
    assert r.status_code == 202, r.text
    sid = r.json()["id"]
    assert r.json()["state"] == "starting" and "token" not in json.dumps(r.json())
    assert wait_for(lambda: c.get(f"/v1/sessions/{sid}", headers=auth(good)).json()["state"] == "idle")
    s = c.get(f"/v1/sessions/{sid}", headers=auth(good)).json()
    assert s["reply"] == "found it, imported" and s["turns"] == 1 and s["mcp_servers"] == ["adm"]
    name, folder, files_dir = rt.started[0]
    assert name == "adm-job-1" and files_dir == "/home/u/.telerouter/api/adm-job-1"
    mcp = json.loads(rt.written[f"{files_dir}/mcp.json"])
    assert mcp["mcpServers"]["adm"]["headers"]["Authorization"] == "Bearer adj_secret123"
    assert json.loads(rt.written[f"{files_dir}/settings.json"])["permissions"]["allow"] == ["mcp__adm"]
    session, text, header, timeout = rt.asked[0]
    assert text == "find the book" and 'app "adm"' in header and timeout == rt.machine.reply_timeout
    # the record on disk has no secrets
    assert "adj_secret123" not in (eng.store.dir / "api_sessions.json").read_text()
    # screen as plain text
    assert c.get(f"/v1/sessions/{sid}/screen", headers=auth(good)).json()["screen"] == "hello from adm-job-1"
    # follow-up message
    r = c.post(f"/v1/sessions/{sid}/messages", json={"text": "and the sequel"}, headers=auth(good))
    assert r.status_code == 202
    assert wait_for(lambda: len(rt.asked) == 2 and
                    c.get(f"/v1/sessions/{sid}", headers=auth(good)).json()["turns"] == 2)
    # close: tmux session killed and the per-session folder removed
    r = c.delete(f"/v1/sessions/{sid}", headers=auth(good))
    assert r.status_code == 200 and r.json()["state"] == "closed"
    assert rt.killed == ["adm-job-1"] and any("rm -rf" in x and files_dir in x for x in rt.shell)
    assert c.post(f"/v1/sessions/{sid}/messages", json={"text": "x"}, headers=auth(good)).status_code == 409


def test_other_apps_cannot_see_or_touch_a_session(env):
    c, eng, rt, token, h = env
    a, _ = token(["sessions"], "adm")
    b, _ = token(["sessions"], "other")
    sid = c.post("/v1/sessions", json={"prompt": "x"}, headers=auth(a)).json()["id"]
    assert wait_for(lambda: c.get(f"/v1/sessions/{sid}", headers=auth(a)).json()["state"] == "idle")
    for call in (lambda: c.get(f"/v1/sessions/{sid}", headers=auth(b)),
                 lambda: c.get(f"/v1/sessions/{sid}/screen", headers=auth(b)),
                 lambda: c.post(f"/v1/sessions/{sid}/messages", json={"text": "x"}, headers=auth(b)),
                 lambda: c.delete(f"/v1/sessions/{sid}", headers=auth(b))):
        assert call().status_code == 404
    assert c.get("/v1/sessions", headers=auth(b)).json()["sessions"] == []
    assert rt.killed == []


def test_busy_session_refuses_a_second_message(env):
    c, eng, rt, token, h = env
    good, _ = token(["sessions"])
    rt.gate = asyncio.Event()
    sid = c.post("/v1/sessions", json={"prompt": "long job"}, headers=auth(good)).json()["id"]
    assert wait_for(lambda: c.get(f"/v1/sessions/{sid}", headers=auth(good)).json()["state"] == "working")
    r = c.post(f"/v1/sessions/{sid}/messages", json={"text": "hurry"}, headers=auth(good))
    assert r.status_code == 409
    c.delete(f"/v1/sessions/{sid}", headers=auth(good))


def test_validation(env):
    c, eng, rt, token, h = env
    good, _ = token(["sessions"])
    bad = [{"name": "telerouter-x"}, {"name": "a b"}, {"name": "../x"},
           {"mcp_servers": [{"name": "adm", "url": "http://evil.example/mcp"}]},
           {"mcp_servers": [{"name": "telerouter", "url": "https://x/mcp"}]},
           {"mcp_servers": [{"name": "a", "url": "https://x/mcp"}, {"name": "a", "url": "https://y/mcp"}]},
           {"mcp_servers": [{"name": "a", "url": "https://x/mcp", "token": "has space"}]},
           {"mcp_servers": [{"name": "a", "url": "https://x/mcp", "tls_ca": "not a cert"}]}]
    for body in bad:
        r = c.post("/v1/sessions", json=body, headers=auth(good))
        assert r.status_code == 422, (body, r.text)
    assert c.post("/v1/sessions", content=b"[1]", headers=auth(good)).status_code == 400
    assert c.post("/v1/sessions", content=b"x" * 400_000, headers=auth(good)).status_code == 413
    rt.machine.agent_kind = "hermes"
    r = c.post("/v1/sessions", json={"mcp_servers": [{"name": "adm", "url": "https://x/mcp"}]}, headers=auth(good))
    assert r.status_code == 202


def test_open_session_cap_per_app(env):
    c, eng, rt, token, h = env
    good, _ = token(["sessions"])
    codes = [c.post("/v1/sessions", json={}, headers=auth(good)).status_code for _ in range(11)]
    assert codes[:10] == [202] * 10 and codes[10] == 429


def test_revoking_the_token_detaches_its_sessions(env):
    c, eng, rt, token, h = env
    good, tid = token(["sessions"])
    sid = c.post("/v1/sessions", json={}, headers=auth(good)).json()["id"]
    assert c.delete(f"/api/mcp-tokens/{tid}", headers=h).status_code == 200
    assert c.get(f"/v1/sessions/{sid}", headers=auth(good)).status_code == 401
    assert eng.api_sessions.records[sid]["token_id"] == ""


def test_restart_marks_running_turns_lost(tmp_path):
    p = tmp_path / "api_sessions.json"
    p.write_text(json.dumps({"sessions": [
        {"id": "s_0123456789ab", "token_id": "t", "state": "working", "name": "x", "created": 1},
        {"id": "s_0123456789ac", "token_id": "t", "state": "idle", "name": "y", "created": 2},
        {"id": "bad", "state": "idle"}]}))
    s = ApiSessions(object(), p)
    assert s.records["s_0123456789ab"]["state"] == "lost" and "restarted" in s.records["s_0123456789ab"]["error"]
    assert s.records["s_0123456789ac"]["state"] == "idle" and "bad" not in s.records


def test_session_files_and_ansi():
    servers = [SessionMcpServer(name="ADM", url="https://adm.lan/mcp", token="adj_x")]
    files = session_files(servers)
    assert json.loads(files["mcp.json"])["mcpServers"]["adm"]["url"] == "https://adm.lan/mcp"
    assert files["extra-ca.pem"] == ""
    assert strip_ansi("\x1b[31mred\x1b[0m \x1b]0;title\x07ok") == "red ok"
    assert NewSession().timeout == 0


def test_launch_command_points_claude_at_the_session_files():
    rt = MachineRuntime(object(), Machine(name="m", host="h", username="u", new_session_model="claude-sonnet-5-5"))
    cmd = rt.launch_command("adm-1", "/home/u/.telerouter/api/adm-1")
    assert "--mcp-config /home/u/.telerouter/api/adm-1/mcp.json" in cmd
    assert "--settings /home/u/.telerouter/api/adm-1/settings.json" in cmd
    assert "NODE_EXTRA_CA_CERTS=/home/u/.telerouter/api/adm-1/extra-ca.pem" in cmd
    assert "--mcp-config" not in rt.launch_command("plain")


async def test_new_session_by_api_needs_the_machine_switch():
    class _E:
        store = None
    rt = MachineRuntime(_E(), Machine(name="m", host="h", username="u", allow_new_sessions=True))
    rt.state = "ready"
    with pytest.raises(AgentError, match="API sessions are not allowed"):
        await rt.new_session("x", "~", by_api=True)


def test_model_per_session(env):
    c, eng, rt, token, h = env
    good, _ = token(["sessions"])
    assert c.post("/v1/sessions", json={"model": "x; rm -rf /"}, headers=auth(good)).status_code == 422
    sid = c.post("/v1/sessions", json={"model": "claude-opus-5-5"}, headers=auth(good)).json()["id"]
    assert wait_for(lambda: c.get(f"/v1/sessions/{sid}", headers=auth(good)).json()["state"] == "idle")
    assert rt.model == "claude-opus-5-5"
    assert c.get(f"/v1/sessions/{sid}", headers=auth(good)).json()["model"] == "claude-opus-5-5"


def test_launch_command_model_override():
    rt = MachineRuntime(object(), Machine(name="m", host="h", username="u", new_session_model="claude-sonnet-5-5"))
    assert "--model claude-opus-5-5" in rt.launch_command("x", "", "claude-opus-5-5")
    assert "--model claude-sonnet-5-5" in rt.launch_command("x")
    rt.machine.agent_kind = "hermes"
    assert rt.launch_command("x", "", "anthropic/claude-opus-5-5") == "hermes --model anthropic/claude-opus-5-5"
    assert rt.launch_command("x") == "hermes"               # the machine's (Claude) model is not passed to Hermes


def test_launch_command_resumes_a_conversation():
    rt = MachineRuntime(object(), Machine(name="m", host="h", username="u"))
    cmd = rt.launch_command("task-x", "", "claude-haiku-5-5", "0123abcd-0000-0000-0000-000000000000")
    assert "--resume 0123abcd-0000-0000-0000-000000000000" in cmd and "--model claude-haiku-5-5" in cmd


def test_hermes_model_config():
    from telerouter.agents.machine import hermes_model_config
    assert hermes_model_config("default: deepseek-flash\nprovider: deepseek\n") == ("deepseek-flash", "deepseek")
    assert hermes_model_config('default: "a/b"\n') == ("a/b", "")
    assert hermes_model_config("default: $(id)\nprovider: -x\n") == ("", "")


class _Sh(MachineRuntime):
    """A MachineRuntime whose shell commands are recorded instead of run."""
    def __init__(self, kind):
        super().__init__(object(), Machine(name="m", host="h", username="u", agent_kind=kind))
        self.state, self.cmds, self.started = "ready", [], []
        self.switches, self.confirms = 0, True
        self.models_json = '["deepseek:deepseek-flash", "copilot:gpt-5.4", "deepseek:deepseek-flash", "x; rm -rf /"]'

    async def _sh(self, cmd, timeout=30):
        self.cmds.append(cmd)
        if "send-keys" in cmd and "Enter" in cmd and self.confirms:
            self.switches += 1
        if "capture-pane" in cmd:
            return "old line\n" + "  ✓ Model switched: x\n" * self.switches
        if "python3 -I -c" in cmd:
            return self.models_json
        if "awk" in cmd:
            return "default: deepseek-flash\nprovider: deepseek\n"
        if "[ -s" in cmd:
            return "y"
        return ""

    async def claude_transcript(self, session):
        return "/root/.claude/projects/-root/0123abcd-0000-0000-0000-000000000000.jsonl"

    async def kill_session(self, session):
        self.cmds.append(f"kill {session}")

    async def new_session(self, name, workdir="~", by_admin=False, by_api=False, files_dir="", model="", resume=""):
        self.started.append((name, workdir, model, resume))


async def test_switch_model_hermes_types_a_session_scoped_model(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    rt = _Sh("hermes")
    assert await rt.switch_model("task-x", "~", "kimi-k2") == "switched to kimi-k2 (/model)"
    assert any("/model kimi-k2 --session" in c for c in rt.cmds)
    rt.cmds.clear()
    assert await rt.switch_model("task-x", "~", "explabs:claude-opus-5.5") == "switched to explabs:claude-opus-5.5 (/model)"
    assert any("/model claude-opus-5.5 --provider explabs --session" in c for c in rt.cmds)
    rt.cmds.clear()
    await rt.switch_model("task-x", "~", "")                      # back to Hermes' default from its config
    assert any("/model deepseek-flash --provider deepseek --session" in c for c in rt.cmds)
    assert not rt.started


async def test_switch_model_claude_restarts_and_resumes(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    rt = _Sh("claude")
    note = await rt.switch_model("task-x", "~/w", "claude-haiku-5-5")
    assert note == "restarted on claude-haiku-5-5, same conversation"
    assert "kill task-x" in rt.cmds and not any("/model" in c for c in rt.cmds)   # never Claude's /model
    assert rt.started == [("task-x", "~/w", "claude-haiku-5-5", "0123abcd-0000-0000-0000-000000000000")]
    with pytest.raises(AgentError):
        await rt.switch_model("task-x", "~", "--bad")


_real_sleep = asyncio.sleep


async def _no_sleep(_s):
    await _real_sleep(0)


async def test_switch_model_hermes_says_when_the_switch_was_not_confirmed(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    rt = _Sh("hermes")
    rt.switches, rt.confirms = 2, False                        # earlier switches are on screen, no new one
    assert "did not confirm" in await rt.switch_model("task-x", "~", "kimi-k2")


def test_hermes_provider_models_launch_with_provider():
    rt = MachineRuntime(object(), Machine(name="m", host="h", username="u", agent_kind="hermes"))
    assert rt.launch_command("x", "", "explabs:claude-opus-5.5") == "hermes --provider explabs --model claude-opus-5.5"
    assert rt.launch_command("x", "", "deepseek-flash") == "hermes --model deepseek-flash"


async def test_list_models():
    rt = _Sh("claude")
    assert "claude-opus-5-5" in await rt.list_models() and not rt.cmds          # Claude Code: the known list
    rt = _Sh("hermes")
    assert await rt.list_models() == ["deepseek:deepseek-flash", "copilot:gpt-5.4"]   # deduplicated, unsafe dropped
    n = len(rt.cmds)
    await rt.list_models()
    assert len(rt.cmds) == n                                                  # cached
    rt = _Sh("hermes")
    rt.models_json = "Traceback ..."
    assert await rt.list_models() == []


def test_hermes_models_script_reads_the_cache(tmp_path, monkeypatch):
    """The script that runs on the Hermes machine, against a fake ~/.hermes."""
    import subprocess, sys
    from telerouter.agents.machine import HERMES_MODELS
    h = tmp_path / ".hermes"
    h.mkdir()
    (h / "config.yaml").write_text("model:\n  default: deepseek-flash\n  provider: deepseek\nproviders:\n  explabs:\n"
                                   "    base_url: https://api.example.test/v1\n    api_mode: chat_completions\n"
                                   "toolsets: []\n")
    (h / "provider_models_cache.json").write_text(json.dumps({
        "deepseek": {"models": ["deepseek-flash", "deepseek-v4-pro"]},
        "custom:https://api.example.test/v1#ab12": {"models": ["claude-opus-5.5", {"id": "glm-5"}]},
        "custom:https://unnamed.test/v1#cd34": {"models": ["lost"]}}))
    out = subprocess.run([sys.executable, "-I", "-c", HERMES_MODELS], capture_output=True, text=True,
                         env={"HOME": str(tmp_path)}, check=True).stdout
    assert json.loads(out) == ["deepseek:deepseek-flash", "deepseek:deepseek-flash", "deepseek:deepseek-v4-pro",
                               "explabs:claude-opus-5.5", "explabs:glm-5"]


@pytest.mark.parametrize("kind", ["codex", "hermes"])
def test_job_tools_followups_and_close(env, kind):
    c, eng, rt, token, _ = env
    rt.machine.agent_kind = kind
    key, _ = token(["sessions"], "app")
    headers = auth(key)
    model = "provider:model" if kind == "hermes" else "model"
    many = [f"provider:m{n}" for n in range(400)]           # Hermes offers hundreds: none may be cut off
    async def suggestions():
        return [model, *many], model
    rt.api_models = suggestions
    machine = c.get("/v1/machines", headers=headers).json()["machines"][0]
    assert machine["supports_mcp_servers"] and machine["agent_kind"] == kind
    assert machine["models"] == [model, *many] and machine["default_model"] == model
    body = {"prompt": "probe", "model": model, "mcp_servers": [
        {"name": "adm", "url": "https://example.org/mcp", "token": "private_value"}]}
    result = c.post("/v1/sessions", headers=headers, json=body)
    assert result.status_code == 202
    path = "/v1/sessions/" + result.json()["id"]
    assert wait_for(lambda: c.get(path, headers=headers).json()["turns"] == 1)
    name, _, folder = rt.started[0]
    assert rt.model == model and rt.managed[name] == ["adm"]
    assert "private_value" in rt.written[folder + "/servers.json"]
    assert "private_value" not in str(rt.shell) + (eng.store.dir / "api_sessions.json").read_text()
    assert c.get(path + "/screen", headers=headers).json()["screen"] == rt.reply
    assert c.post(path + "/messages", headers=headers, json={"text": "again"}).status_code == 202
    assert wait_for(lambda: c.get(path, headers=headers).json()["turns"] == 2)
    rt.machine.allow_api_sessions = False
    assert c.post(path + "/messages", headers=headers, json={"text": "again"}).status_code == 403
    assert c.delete(path, headers=headers).json()["state"] == "closed"
    assert rt.killed == [name] and folder in rt.shell[-1]


def test_close_during_start(env):
    c, eng, rt, token, _ = env
    rt.machine.agent_kind = "codex"
    key, _ = token(["sessions"], "app")
    order = []
    async def writing(path, content):
        order.append("writing")
        try:
            await asyncio.sleep(30)
        finally:
            order.append("cancelled")
    rt._write_remote = writing
    result = c.post("/v1/sessions", headers=auth(key), json={
        "mcp_servers": [{"name": "adm", "url": "https://example.org/mcp"}]})
    assert wait_for(lambda: order)
    path = "/v1/sessions/" + result.json()["id"]
    assert c.delete(path, headers=auth(key)).json()["state"] == "closed"
    assert order == ["writing", "cancelled"] and not rt.started and "rm -rf" in rt.shell[-1]


def test_failed_cleanup_can_retry_after_restart(env):
    c, eng, rt, token, _ = env
    rt.machine.agent_kind = "codex"
    key, _ = token(["sessions"], "app")
    result = c.post("/v1/sessions", headers=auth(key), json={
        "mcp_servers": [{"name": "adm", "url": "https://example.org/mcp"}]})
    path = "/v1/sessions/" + result.json()["id"]
    assert wait_for(lambda: c.get(path, headers=auth(key)).json()["state"] == "idle")
    rt.state = "stopped"
    assert c.delete(path, headers=auth(key)).status_code == 502
    eng.api_sessions = ApiSessions(eng, eng.store.dir / "api_sessions.json")
    rt.state = "ready"
    assert c.post(path + "/messages", headers=auth(key), json={"text": "again"}).status_code == 409
    assert c.delete(path, headers=auth(key)).json()["state"] == "closed"


def test_codex_workspace_is_admin_only(env):
    c, eng, rt, token, admin = env
    key, _ = token(["sessions"], "app")
    rt.machine.agent_kind = "codex"
    headers = auth(key)
    assert not c.get("/v1/machines", headers=headers).json()["machines"][0]["codex_workspace_write"]
    assert c.post("/v1/sessions", json={"api_codex_root": "~/jobs"}, headers=headers).status_code == 202
    assert wait_for(lambda: rt.started)
    assert rt.started[0][1].startswith("~/telerouter-api/")
    rt.machine.api_codex_root = "~/jobs"
    assert c.get("/v1/machines", headers=headers).json()["machines"][0]["codex_workspace_write"]
    assert c.post("/v1/sessions", json={"name": "a"}, headers=headers).status_code == 202
    assert wait_for(lambda: len(rt.started) == 2)
    assert rt.started[1][1] == "~/jobs/a"


async def test_voice_models_use_agent_kind_on_shared_machine():
    rt = _Sh("claude")
    rt.models_json = '[["gpt-5.4"], "gpt-5.4"]'
    assert await rt.list_models("codex") == ["gpt-5.4"]
    assert "claude-opus-5-5" in await rt.list_models()
