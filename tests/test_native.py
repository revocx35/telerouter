import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from telerouter.agents.machine import MachineRuntime
from telerouter.agents.native import Session
from telerouter.agents.runtime import AgentError, AgentRuntime, Source
from telerouter.agents.drivers import make_driver
from telerouter.models import Agent, Machine


def connection(*events):
    proc = Mock()
    proc.stdout.readline = AsyncMock(side_effect=[json.dumps(e) + "\n" for e in events] + [""])
    return SimpleNamespace(create_process=AsyncMock(return_value=proc)), proc


def result(i, **data):
    return {"id": i, "result": data}


def chunk(text, sid="h"):
    return {"method": "session/update", "params": {"sessionId": sid, "update": {
        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}}}


async def test_hermes_load_discards_history_and_other_sessions():
    conn, proc = connection(result(1), chunk("old"), result(2), chunk("unrelated", "b"), chunk("new"),
                            chunk(" answer"), result(3, stopReason="end_turn"))
    s = Session("hermes", "/tmp", Mock(), sid="h")
    assert await s.ask(conn, "hi", 3) == "new answer"
    assert "session/load" in proc.stdin.write.call_args_list[1].args[0]
    proc.close.assert_called_once()


async def test_codex_ignores_intermediate_messages_and_wrong_turn():
    def notify(method, **data):
        return {"method": method, "params": {"threadId": "c", **data}}

    conn, proc = connection(result(1), result(2, thread={"id": "c"}), result(3, turn={"id": "t"}),
        notify("item/completed", turnId="t", item={"type": "agentMessage", "phase": "commentary", "text": "wait"}),
        notify("turn/completed", turn={"id": "old", "status": "failed"}),
        notify("item/completed", turnId="t", item={"type": "agentMessage", "text": "ok"}),
        notify("turn/completed", turn={"id": "t", "status": "completed"}))
    saved = []
    s = Session("codex", "/tmp", saved.append)
    assert await s.ask(conn, "hi", 3) == "ok"
    assert saved == ["c"]
    assert Agent(name="C", kind="codex").model == ""


@pytest.mark.parametrize("event", [{"error": {"message": "private"}, "id": 1},
                                   {"method": "requestApproval", "id": 1}, None])
async def test_fail_closed_no_replay(event):
    conn, proc = connection(*([event] if event else []))
    with pytest.raises(AgentError) as err:
        await Session("codex", "/tmp", Mock()).ask(conn, "hi", 2)
    assert "private" not in str(err.value)
    proc.stdin.write.assert_called_once()


@pytest.mark.parametrize("kind,method", [("hermes", "session/cancel"), ("antigravity", "session/cancel"), ("codex", "turn/interrupt")])
async def test_interrupt(kind, method):
    conn, proc = connection()
    s = Session(kind, "/tmp", Mock(), sid="sid")
    s.proc, s.turn = proc, "turn"
    await s.interrupt()
    assert json.loads(proc.stdin.write.call_args.args[0])["method"] == method
    proc.close.assert_called_once()


async def test_claude_managed_source_and_resume():
    a = Agent(name="test", native=True, session_uuid="previous")
    engine = SimpleNamespace(store=Mock())
    rt = AgentRuntime(engine, a)
    rt.driver = make_driver(a, "/home/test", "/tmp", "http://localhost")
    rt.state = "ready"
    rt._ready.set()
    rt.conn, proc = connection({"type": "result", "session_id": "previous", "subtype": "success", "result": "yes"})
    assert await rt.ask("question", Source("speaker", "Kitchen")) == "yes"
    assert not rt.pending and not rt.current_source
    cmd = rt.conn.create_process.call_args.args[0]
    assert "--resume previous" in cmd and "question" not in cmd and "tmux" not in cmd
    rt.new_conversation()
    assert not a.session_uuid


async def test_machine_session_persistence_and_cleanup(tmp_path):
    engine = SimpleNamespace(store=SimpleNamespace(dir=tmp_path), merge_tmux_sessions=Mock())
    m = Machine(name="test", host="localhost", username="tester", native=True, allow_api_sessions=True, list_tmux=False)
    rt = MachineRuntime(engine, m)
    rt.home, rt.state = "/home/test", "ready"
    rt._sh = AsyncMock(return_value="ok")
    await rt.new_session("example", by_api=True)
    rt.conn, proc = connection({"type": "result", "session_id": "saved", "subtype": "success", "result": "yes"})
    assert await rt.ask("example", "private question", "") == "yes"
    assert json.loads(rt.registry.read_text())["example"]["sid"] == "saved"
    assert "private question" not in rt.registry.read_text()
    assert not await rt.list_sessions()
    await rt.kill_session("example")
    assert not json.loads(rt.registry.read_text())


async def test_kept_task_adopts_existing_claude_id(tmp_path):
    engine = SimpleNamespace(store=SimpleNamespace(dir=tmp_path), merge_tmux_sessions=Mock())
    m = Machine(name="test", host="localhost", username="tester", native=True)
    rt = MachineRuntime(engine, m)
    rt._sh = AsyncMock(return_value="kept|~|claude|~|/home/test")
    rt.claude_transcript = AsyncMock(return_value="/home/test/existing.jsonl")
    await rt.adopt_task("kept", "sonnet")
    assert rt.managed["kept"]["sid"] == "existing"
    assert rt.managed["kept"]["path"] == "/home/test"
    await rt.adopt_task("kept", "sonnet")
    rt.claude_transcript.assert_awaited_once()


async def test_deadline_stops_waiting_without_replaying():
    conn, proc = connection()
    proc.stdout.readline = asyncio.Event().wait
    s = Session("claude", "/tmp", Mock())
    with pytest.raises(AgentError, match="outcome unknown"):
        await s.ask(conn, "work", .05)
    proc.terminate.assert_called_once()
    proc.stdin.write.assert_called_once_with("work")


async def test_activity_and_one_shot_approval():
    from telerouter.agent_events import Events

    def device(uid, allowed):
        return SimpleNamespace(id=uid, client=SimpleNamespace(enabled=True, agent_approvals=allowed),
                               display=uid == "display", agent_events=True, send_json=AsyncMock())

    d, p, other = device("display", True), device("phone", True), device("untrusted", False)
    events = Events(SimpleNamespace(clients={c.id: c for c in [d, p, other]}))
    await events.activity("turn", "Agent", "Working")
    await events.activity("turn", "Agent", "Working")
    d.send_json.assert_awaited_once()
    task = asyncio.create_task(events.approve("Agent", "Read: /tmp/note"))
    await asyncio.sleep(0)
    aid, (msg, deadline, future) = next(iter(events.pending.items()))
    obj = dict(msg, answer="yes")
    assert not events.answer(other, obj)
    assert not events.answer(d, dict(obj, token="bad"))
    events.pending[aid] = msg, 0, future
    assert not events.answer(d, obj)
    events.pending[aid] = msg, deadline, future
    await events.replay(p)
    assert p.send_json.call_args.args[0]["id"] == aid
    assert events.answer(p, obj)
    assert not events.answer(d, obj)
    assert await task
    assert not events.pending
    assert d.send_json.call_args.args[0] == {"type": "approval_done", "id": aid}
    await events.activity("turn", "Agent", "")
    assert not events.active
    other.send_json.assert_not_called()
    assert not await events.approve("Agent", "password=private")
    assert not await events.approve("Agent", "x" * 201)


async def test_codex_and_hermes_one_time_decision():
    events = SimpleNamespace(activity=AsyncMock(), approve=AsyncMock(return_value=True))
    s = Session("codex", "/tmp", Mock(), sid="sid", events=events)
    s.proc = Mock()
    s.turn = "turn"
    request = dict(id=3, method="item/commandExecution/requestApproval",
                   params=dict(turnId="turn", threadId="sid", command="pwd"))
    await s.event(request)
    assert json.loads(s.proc.stdin.write.call_args.args[0])["result"] == {"decision": "accept"}
    request["params"]["threadId"] = "other"
    with pytest.raises(AgentError):
        await s.event(request)
    s = Session("hermes", "/tmp", Mock(), sid="sid", events=events)
    s.proc, s.live = Mock(), True
    await s.event(dict(id=2, method="session/request_permission",
                       params=dict(sessionId="sid", toolCall={"rawInput": {"command": "pwd"}},
                                   options=[dict(kind="allow_always", optionId="always"),
                                            dict(kind="allow_once", optionId="single")])))
    assert json.loads(s.proc.stdin.write.call_args.args[0])["result"]["outcome"]["optionId"] == "single"


async def test_claude_host_denial():
    events = SimpleNamespace(activity=AsyncMock(), approve=AsyncMock(return_value=False))
    conn, proc = connection(dict(type="control_request", request_id="q",
                                 request=dict(subtype="can_use_tool", tool_name="Bash", input={"command": "pwd"})),
                            dict(type="result", subtype="success", session_id="sid", result="denied"))
    assert await Session("claude", "/tmp", Mock(), events=events).ask(conn, "test", 2) == "denied"
    assert "--permission-prompt-tool stdio" in conn.create_process.call_args.args[0]
    assert json.loads(proc.stdin.write.call_args.args[0])["response"]["response"]["behavior"] == "deny"
    events.approve.assert_awaited_once()
    assert events.activity.call_args.args[-1] == ""


async def test_native_compaction_keeps_old_id_on_failure_and_seeds_once(tmp_path):
    engine = SimpleNamespace(store=SimpleNamespace(dir=tmp_path))
    rt = MachineRuntime(engine, Machine(name="test", host="localhost", username="tester", native=True))
    rt.state = "ready"
    record = rt.managed["task"] = dict(kind="claude", path="/tmp", sid="original", model="", files="", tokens=900)
    def response(sid, text):
        return connection(dict(type="result", subtype="success", session_id=sid, result=text))
    rt.conn, _ = response("original", "no summary")
    with pytest.raises(AgentError):
        await rt.reset_context("task", "compact")
    assert record["sid"] == "original"
    rt.conn, _ = response("original", "TR_SUMMARY remember project TR_END")
    await rt.reset_context("task", "compact")
    assert not record["sid"] and record["tokens"] == 0
    rt.conn, proc = response("new", "done")
    await rt.ask("task", "next", "test")
    assert "remember project" in proc.stdin.write.call_args.args[0]
    assert record["sid"] == "new" and not record.get("summary")
    await rt.reset_context("task", "clear")
    assert not record["sid"] and not record["summary"]


@pytest.mark.parametrize("kind", ["codex", "hermes", "antigravity"])
async def test_job_model_rejected_without_prompt_or_secret(kind):
    events = [result(1)]
    if kind in ("hermes", "antigravity"):
        events.append(result(2, sessionId="h"))
    conn, proc = connection(*events, {"id": len(events)+1, "error": {"message": "private"}})
    session = Session(kind, "/tmp", Mock(), model="provider:model", files="/job", job_servers=["adm"])
    with pytest.raises(AgentError, match="rejected") as err:
        await session.ask(conn, "never submitted", 3)
    sent = "".join(c.args[0] for c in proc.stdin.write.call_args_list)
    assert "private" not in str(err.value) and "never submitted" not in sent
    assert "provider:model" in sent and "adm" in sent and "/job/session_mcp.py" in sent
    assert "mcp-token" not in session.command()


@pytest.mark.parametrize("fault", ["bad token", "bad CA"])
def test_adapter_fails_closed(monkeypatch, fault):
    from telerouter.agents import session_mcp
    import io
    import ssl
    response = Mock(status=401)
    conn = Mock()
    conn.getresponse.return_value = response
    connect = Mock(return_value=conn)
    monkeypatch.setattr(session_mcp.http.client, "HTTPSConnection", connect)
    config = {"adm": {"url": "https://example.org/mcp", "token": "secret",
                      "tls_ca": "bad" if fault == "bad CA" else ""}}
    monkeypatch.setattr(session_mcp.Path, "read_text", lambda _: json.dumps(config))
    monkeypatch.setattr(session_mcp.sys, "argv", ["bridge", "adm"])
    monkeypatch.setattr(session_mcp.sys, "stdin", io.StringIO('{"id":1,"method":"initialize"}\n'))
    out = io.StringIO()
    monkeypatch.setattr(session_mcp.sys, "stdout", out)
    session_mcp.main()
    assert "error" in json.loads(out.getvalue()) and "secret" not in out.getvalue()
    if fault == "bad CA":
        connect.assert_not_called()
    else:
        assert connect.call_args.kwargs["context"].verify_mode == ssl.CERT_REQUIRED
        assert conn.request.call_args.args[-1]["Authorization"] == "Bearer secret"


async def test_codex_cached_api_models(tmp_path):
    rt = MachineRuntime(SimpleNamespace(store=SimpleNamespace(dir=tmp_path)),
                        Machine(name="job", host="test", username="tester", agent_kind="codex"))
    rt._sh = AsyncMock(return_value='[["gpt-test", "-bad", "invalid space"], "gpt-test"]')
    assert await rt.api_models() == (["gpt-test"], "gpt-test")
    assert await rt.api_models() == (["gpt-test"], "gpt-test")
    rt._sh.assert_awaited_once()


@pytest.mark.parametrize("kind", ["codex", "hermes", "antigravity"])
async def test_native_job_restart_keeps_tools(tmp_path, kind):
    engine = SimpleNamespace(store=SimpleNamespace(dir=tmp_path), merge_tmux_sessions=Mock())
    machine = Machine(name="job", host="test", username="tester", agent_kind=kind,
                      allow_api_sessions=True, list_tmux=False)
    rt = MachineRuntime(engine, machine)
    rt.home, rt.state = "/home/test", "ready"
    rt._sh = AsyncMock(return_value="ok")
    await rt.new_session("job", by_api=True, files_dir="/job", model="chosen", job_servers=["adm"])
    rt = MachineRuntime(engine, machine)
    rt.state = "ready"
    rt.managed = json.loads(rt.registry.read_text())
    assert rt.managed["job"]["job_servers"] == ["adm"]
    assert rt.managed["job"]["model"] == "chosen"
    rt._sh = AsyncMock(return_value="")
    with pytest.raises(AgentError, match="MCP connection failed"):
        await rt.new_session("other", by_api=True, files_dir="/bad", job_servers=["adm"])
    assert "other" not in rt.managed


@pytest.mark.parametrize("sid", ["", "job"])
async def test_codex_job_workspace_confirmed_before_turn(sid):
    policy = {"type": "workspaceWrite", "writableRoots": [], "networkAccess": True,
              "excludeTmpdirEnvVar": True, "excludeSlashTmp": True}
    conn, proc = connection(result(1), result(2, thread={"id": "job"}, cwd="/jobs/a",
                                             approvalPolicy="never", sandbox=policy),
                            result(3, turn={"id": "t"}),
                            {"method": "turn/completed", "params": {
                                "threadId": "job", "turn": {"id": "t", "status": "completed"}}})
    s = Session("codex", "/jobs/a", Mock(), sid=sid, api_workspace=True,
                job_servers=["adm"], files="/private")
    await s.ask(conn, "transfer", 2)
    msg = json.loads(proc.stdin.write.call_args_list[2].args[0])
    assert msg["method"] == ("thread/resume" if sid else "thread/start")
    opts = msg["params"]
    assert opts["approvalPolicy"] == "never" and opts["sandbox"] == "workspace-write"
    assert opts["config"]["sandbox_workspace_write"] == {
        "network_access": True, "writable_roots": [], "exclude_slash_tmp": True, "exclude_tmpdir_env_var": True}
    assert "adm" in opts["config"]["mcp_servers"]
    assert "pwd -P" in s.command()


@pytest.mark.parametrize("change", [{"type": "dangerFullAccess"}, {"writableRoots": ["/elsewhere"]},
                                    {"excludeSlashTmp": False}, {"networkAccess": False}])
async def test_unconfirmed_job_sandbox_never_receives_prompt(change):
    policy = {"type": "workspaceWrite", "writableRoots": [], "networkAccess": True,
              "excludeTmpdirEnvVar": True, "excludeSlashTmp": True, **change}
    conn, proc = connection(result(1), result(2, thread={"id": "job"}, cwd="/jobs/a",
                                             approvalPolicy="never", sandbox=policy))
    with pytest.raises(AgentError, match="sandbox"):
        await Session("codex", "/jobs/a", Mock(), api_workspace=True).ask(conn, "transfer", 2)
    assert "transfer" not in str(proc.stdin.write.call_args_list)


@pytest.mark.parametrize("by_api,root", [(False, "~/jobs"), (True, "")])
async def test_codex_other_sessions_stay_read_only(tmp_path, by_api, root):
    engine = SimpleNamespace(store=SimpleNamespace(dir=tmp_path), merge_tmux_sessions=Mock())
    m = Machine(name="test", host="test", username="user", agent_kind="codex", list_tmux=False,
                allow_api_sessions=True, api_codex_root=root)
    rt = MachineRuntime(engine, m)
    rt.home, rt.state = "/home/test", "ready"
    rt._sh = AsyncMock(return_value="ok")
    await rt.new_session("example", "~/jobs/a", by_api=by_api, by_admin=not by_api)
    rt.conn, proc = connection(result(1), {"id": 2, "error": {}})
    with pytest.raises(AgentError, match="rejected"):
        await rt.ask("example", "text", "")
    opts = json.loads(proc.stdin.write.call_args_list[2].args[0])["params"]
    assert opts["sandbox"] == "read-only" and opts["approvalPolicy"] == "untrusted"


async def test_codex_api_root_and_revoke(tmp_path):
    engine = SimpleNamespace(store=SimpleNamespace(dir=tmp_path), merge_tmux_sessions=Mock())
    m = Machine(name="test", host="test", username="user", agent_kind="codex", list_tmux=False,
                allow_api_sessions=True, api_codex_root="~/jobs")
    rt = MachineRuntime(engine, m)
    rt.home, rt.state = "/home/test", "ready"
    rt._sh = AsyncMock(return_value="/elsewhere\n")
    for folder in ("/", "~", "~/jobs", "~/other/a", "~/jobs/a/b"):
        with pytest.raises(AgentError, match="direct subfolder"):
            await rt.new_session("job", folder, by_api=True)
    rt._sh.assert_not_called()
    with pytest.raises(AgentError, match="physical"):
        await rt.new_session("job", "~/jobs/a", by_api=True)
    rt._sh.return_value = "/home/test/jobs/a\n"
    await rt.new_session("job", "~/jobs/a", by_api=True)
    assert rt.managed["job"]["api_workspace"]
    rt.machine.api_codex_root = ""
    with pytest.raises(AgentError, match="unavailable"):
        await rt.ask("job", "text", "")


@pytest.mark.parametrize("kind", ["speaker", "phone", "schedule", "message"])
async def test_voice_overrides_only_spoken_turns(kind):
    from telerouter.models import Config, VoiceAgent
    a = Agent(name="test", native=True, model="opus", effort="high", context_limit_k=0)
    voice = VoiceAgent(agent_id=a.id, model="sonnet", effort="low", context_limit_k=1)
    rt = AgentRuntime(SimpleNamespace(store=Mock(config=Config(voice_agent=voice))), a)
    rt.driver = make_driver(a, "/home/test", "/tmp", "http://localhost")
    rt.state = "ready"
    rt._ready.set()
    rt.context_tokens = 2000
    rt._reset_native = AsyncMock()
    rt.conn, _ = connection({"type": "result", "session_id": "id", "subtype": "success", "result": "yes"})
    assert await rt.ask("question", Source(kind, "test")) == "yes"
    cmd = rt.conn.create_process.call_args.args[0]
    spoken = kind in ("speaker", "phone")
    assert ("--model sonnet" if spoken else "--model opus") in cmd
    assert ("--effort low" if spoken else "--effort high") in cmd
    assert rt._reset_native.await_count == int(spoken)
    assert (a.model, a.effort, a.context_limit_k) == ("opus", "high", 0)


def test_voice_routing_preserves_speaker_and_nonvoice_defaults(tmp_path):
    from telerouter.models import Speaker, VoiceAgent
    from telerouter.store import Store
    store = Store(str(tmp_path))
    base, voice = Agent(name="general"), Agent(name="spoken", native=True)
    store.config.agents = [base, voice]
    speaker = Speaker(name="test")
    assert store.agent_for_speaker(speaker) == base
    store.config.voice_agent = VoiceAgent(agent_id=voice.id)
    assert store.voice_agent() == store.agent_for_speaker(speaker) == voice
    assert store.default_agent() == base
    speaker.agent_id = base.id
    assert store.agent_for_speaker(speaker) == base


async def test_antigravity_acp_session_mode_effort_and_resume():
    usage = {"method": "session/update", "params": {"sessionId": "ag1", "update": {
        "sessionUpdate": "usage_update", "used": 12345}}}
    conn, proc = connection(result(1), result(2, sessionId="ag1"), result(3), result(4), result(5),
                            usage, chunk("hello ", "ag1"), chunk("world", "ag1"),
                            result(6, stopReason="end_turn"))
    saved = []
    s = Session("antigravity", "/tmp", saved.append, model="gemini-4-neon", effort="medium", permissions="auto")
    assert "exec agy acp" in s.command()
    assert "--dangerously-skip-permissions" not in s.command()
    assert await s.ask(conn, "hi", 3) == "hello world"
    assert saved == ["ag1"] and s.tokens == 12345
    sent = [json.loads(c.args[0]) for c in proc.stdin.write.call_args_list]
    assert [m["method"] for m in sent] == [
        "initialize", "session/new", "session/set_model", "session/set_mode",
        "session/set_config_option", "session/prompt"]
    assert sent[3]["params"] == {"sessionId": "ag1", "modeId": "auto"}
    assert sent[4]["params"] == {"sessionId": "ag1", "configId": "thought_level", "value": "medium"}
    assert Agent(name="A", kind="antigravity").model == ""
    assert "--dangerously-skip-permissions" in Session("antigravity", "/tmp", Mock(), permissions="bypassPermissions").command()

    # Model with explicit thinking-level suffix keeps its own level instead of overwriting with effort.
    conn2, proc2 = connection(result(1), chunk("old", "ag1"), result(2), result(3),
                              chunk("resumed", "ag1"), result(4, stopReason="end_turn"))
    s2 = Session("antigravity", "/tmp", Mock(), sid="ag1", model="gemini-4-neon-xhigh", effort="medium")
    assert await s2.ask(conn2, "next", 3) == "resumed"
    sent2 = [json.loads(c.args[0])["method"] for c in proc2.stdin.write.call_args_list]
    assert sent2 == ["initialize", "session/load", "session/set_model", "session/prompt"]


async def test_antigravity_one_time_permission():
    events = SimpleNamespace(activity=AsyncMock(), approve=AsyncMock(return_value=True))
    s = Session("antigravity", "/tmp", Mock(), sid="ag1", events=events)
    s.proc, s.live = Mock(), True
    await s.event(dict(id=7, method="session/request_permission",
                       params=dict(sessionId="ag1", toolCall={"rawInput": {"CommandLine": "ls -la"}, "title": "ls -la"},
                                   options=[dict(kind="allow_always", optionId="always"),
                                            dict(kind="allow_once", optionId="once")])))
    assert json.loads(s.proc.stdin.write.call_args.args[0])["result"]["outcome"]["optionId"] == "once"
    events.approve.assert_awaited_once_with("antigravity", "Run ls -la")


async def test_antigravity_cached_api_models(tmp_path):
    rt = MachineRuntime(SimpleNamespace(store=SimpleNamespace(dir=tmp_path)),
                        Machine(name="Antigravity", host="test", username="tester", agent_kind="antigravity"))
    rt.state = "ready"
    rt._sh = AsyncMock(return_value="gemini-4-neon-high\tGemini Neon (High)\n-bad\tBad\ngemini-helium-low\tGemini Helium (Low)\n")
    assert await rt.api_models() == (["gemini-4-neon-high", "gemini-helium-low"], "")
    assert await rt.api_models() == (["gemini-4-neon-high", "gemini-helium-low"], "")
    rt._sh.assert_awaited_once()
