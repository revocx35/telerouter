"""MCP server: JSON-RPC handling, token scopes, contact/speaker allow-lists, origin check."""

import json
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from telerouter.mcp import McpServer
from telerouter.models import Config, Contact, McpToken, Speaker
from telerouter.security import new_token, token_hash


class FakeStore:
    def __init__(self):
        self.config = Config()

    def save(self):
        pass

    def agent(self, aid):
        return None

    def contact(self, cid):
        return next((c for c in self.config.contacts if c.id == cid), None)

    def client(self, cid):
        return next((c for c in self.config.clients if c.id == cid), None)


class FakeCalls:
    """Records what connect_call did instead of dialling."""

    def __init__(self):
        self.ring, self.to_speaker, self.bridged = [], [], []

    async def ring_bridge(self, contact, me, token_id="", agent_id=""):
        self.ring.append((contact.id, me.id))
        return SimpleNamespace(id="rb")

    def call_to_speaker(self, contact, conn):
        self.to_speaker.append((contact.id, conn.id))
        return SimpleNamespace(id="sp")

    def get(self, sid):
        return None

    def bridge_to(self, inbound, contact):
        self.bridged.append(contact.id)
        return SimpleNamespace(id="br")

    async def phone_message(self, contact, message, wait_reply, repeat, token_id, agent_id, intro, language=""):
        self.messages = getattr(self, "messages", []) + [(contact.id, intro, message, language)]
        return {"answered": True, "reply": ""}


class FakeMic:                                  # a device (ClientConn) as far as platform goes
    def __init__(self, platform):
        self.cfg = SimpleNamespace(platform=platform)


class FakeSpeaker:
    state = "idle"

    def __init__(self, sid, name, platform):
        self.id, self.name = sid, name
        self.mic_dev = FakeMic(platform)


class FakeRt:
    def __init__(self, source):
        self.current_source = source


class FakeEngine:
    def __init__(self):
        self.store = FakeStore()
        self.speakers = {}
        self.agent_rts = {}
        self.machine_rts = {}
        self.calls = FakeCalls()
        self.rts = {}
        self.clients = {}

    def speaker_for_mic(self, client_id):
        return None

    @property
    def agents(self):
        return self

    def get(self, aid):
        return self.rts.get(aid)

    def same_origin(self, origin, request):
        return origin == "https://telerouter.lan"

    class quiet:                       # quiet hours off
        @staticmethod
        async def calls_allowed():
            return True, ""


def req(body, token="", origin=None):
    headers = [(b"content-type", b"application/json")]
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    if origin:
        headers.append((b"origin", origin.encode()))
    data = json.dumps(body).encode()

    async def receive():
        return {"type": "http.request", "body": data, "more_body": False}
    return Request({"type": "http", "method": "POST", "path": "/mcp", "headers": headers}, receive)


@pytest.fixture()
def mcp():
    e = FakeEngine()
    cfg = e.store.config
    cfg.contacts = [Contact(id="c1", kind="pbx", name="Desk", alias="dad", number="1005"),
                    Contact(id="c2", kind="whatsapp", name="Ayşe", number="905551112233"),
                    Contact(id="c3", kind="camera", name="Front door", enabled=False)]
    cfg.speakers = [Speaker(id="k1", name="Kitchen", mic="0000000a"), Speaker(id="k2", name="Office")]
    full, limited = new_token("trm_"), new_token("trm_")
    cfg.mcp_tokens = [McpToken(name="full", token_hash=token_hash(full)),
                      McpToken(name="limited", token_hash=token_hash(limited), scopes=["contacts"], contacts=["c2"])]
    cfg.calls.confirm_calls = False             # the approval step has its own tests below
    server = McpServer(e)
    server.full, server.limited = full, limited
    return server


async def call(mcp, body, token=None, origin=None):
    r = await mcp.handle(req(body, mcp.full if token is None else token, origin))
    return r.status_code, (json.loads(r.body) if r.body else None)


async def test_initialize_negotiates_the_protocol(mcp):
    st, r = await call(mcp, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                             "params": {"protocolVersion": "2025-06-18", "capabilities": {}}})
    assert st == 200 and r["result"]["protocolVersion"] == "2025-06-18"
    assert r["result"]["capabilities"] == {"tools": {"listChanged": False}}
    st, r = await call(mcp, {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "1999"}})
    assert r["result"]["protocolVersion"] == "2025-11-25"
    st, r = await call(mcp, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert st == 202 and r is None


async def test_large_bodies_pass_up_to_the_limit(mcp, monkeypatch):
    import telerouter.mcp as m
    big = {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"pad": "A" * (1024 * 1024)}}
    st, r = await call(mcp, big)                       # a 1 MB file argument is fine
    assert st == 200 and r["result"] == {}
    assert m.MAX_BODY >= 28 * 1024 * 1024              # a 20 MB PDF as base64 fits
    monkeypatch.setattr(m, "MAX_BODY", 1000)
    st, r = await call(mcp, big)
    assert st == 413
    st, _ = await call(mcp, big, token="")             # auth is checked before the body is read
    assert st == 401


async def test_auth_and_origin(mcp):
    st, _ = await call(mcp, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, token="")
    assert st == 401
    st, _ = await call(mcp, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, token="trm_wrong")
    assert st == 401
    st, _ = await call(mcp, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, origin="https://evil.example")
    assert st == 403
    st, r = await call(mcp, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, origin="https://telerouter.lan")
    assert st == 200 and r["result"] == {}


async def test_scopes_limit_tools_and_contacts(mcp):
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = {t["name"] for t in r["result"]["tools"]}
    assert {"list_contacts", "connect_call", "phone_message", "say", "announce", "list_speakers"} <= names
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token=mcp.limited)
    assert [t["name"] for t in r["result"]["tools"]] == ["list_contacts"]
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                            "params": {"name": "list_contacts", "arguments": {}}})
    got = r["result"]["structuredContent"]["contacts"]
    assert [c["name"] for c in got] == ["dad", "Ayşe"]             # hidden contacts are not listed
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                            "params": {"name": "list_contacts", "arguments": {}}}, token=mcp.limited)
    assert [c["name"] for c in r["result"]["structuredContent"]["contacts"]] == ["Ayşe"]
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                            "params": {"name": "connect_call", "arguments": {"contact": "dad"}}}, token=mcp.limited)
    assert r["error"]["code"] == -32602                                 # not in its scopes


async def test_tool_argument_validation_and_errors(mcp):
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": "list_contacts", "arguments": {"evil": 1}}})
    assert r["error"]["code"] == -32602
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                            "params": {"name": "connect_call", "arguments": {}}})
    assert "missing argument" in r["error"]["message"]
    # no voice request in progress and no speaker named: a readable tool error, not a crash
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                            "params": {"name": "connect_call", "arguments": {"contact": "dad"}}})
    assert r["result"]["isError"] and "speaker" in r["result"]["content"][0]["text"]
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                            "params": {"name": "connect_call", "arguments": {"contact": "nobody"}}})
    assert r["result"]["isError"] and "no contact" in r["result"]["content"][0]["text"]
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                            "params": {"name": "announce", "arguments": {"speaker": "kitchen", "text": "hi"}}})
    assert r["result"]["isError"] and "offline" in r["result"]["content"][0]["text"]
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 6, "method": "nope"})
    assert r["error"]["code"] == -32601


async def test_contact_lookup_is_forgiving_but_not_ambiguous(mcp):
    tok = mcp.engine.store.config.mcp_tokens[0]
    assert mcp._find_contact(tok, "Dad").id == "c1"
    assert mcp._find_contact(tok, "1005").id == "c1"
    assert mcp._find_contact(tok, "ayş").id == "c2"
    mcp.engine.store.config.contacts.append(Contact(id="c4", kind="pbx", name="Dad mobile", number="1006"))
    from telerouter.mcp import ToolError
    assert mcp._find_contact(tok, "dad").id == "c1"            # exact referred name wins
    with pytest.raises(ToolError):
        mcp._find_contact(tok, "ad")                             # substring of two contacts


async def test_list_contacts_filters_by_kind_and_kind_words(mcp):
    mcp.engine.store.config.contacts.append(Contact(id="c5", kind="camera", name="C212"))
    for args in ({"query": "camera"}, {"query": "cameras"}, {"kind": "camera"}):
        _, r = await call(mcp, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": "list_contacts", "arguments": args}})
        assert [c["name"] for c in r["result"]["structuredContent"]["contacts"]] == ["C212"], args


async def test_context_tools_only_for_agent_tokens(mcp):
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = {t["name"] for t in r["result"]["tools"]}
    assert "reset_context" not in names and "context_status" not in names      # a normal user token
    agent_tok = new_token("trm_")
    mcp.engine.store.config.mcp_tokens.append(McpToken(name="agent", token_hash=token_hash(agent_tok), agent_id="a1"))
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, token=agent_tok)
    assert {"reset_context", "context_status"} <= {t["name"] for t in r["result"]["tools"]}
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                            "params": {"name": "reset_context", "arguments": {"mode": "clear"}}}, token=agent_tok)
    assert r["result"]["isError"]                     # the fake engine runs no agent a1


async def test_garbled_spoken_names_find_the_connection(mcp):
    from telerouter.mcp import fuzzy_pick
    cs = [Contact(id=f"t{i}", kind="tmux", name=n) for i, n in enumerate(
        ["telerouter", "wa_logger", "pokerbalance", "truenas", "calls", "checker", "insta_logger"])]
    for said, want in (("Tether Outer T-Max", "telerouter"), ("Teller Outer", "telerouter"), ("WA logger", "wa_logger"),
                       ("poker balance session", "pokerbalance"), ("the true NAS tmux", "truenas")):
        got = fuzzy_pick(said, cs)
        assert got and got.name == want, (said, got and got.name)
    assert fuzzy_pick("kitchen lights", cs) is None
    mcp.engine.store.config.contacts = cs
    tok = mcp.engine.store.config.mcp_tokens[0]
    assert mcp._find_contact(tok, "Tether Outer T-Max").name == "telerouter"


def test_speakers_by_room_or_loose_name():
    from telerouter.mcp import pick_speaker
    cs = [Speaker(id="k1", name="Kitchen", room="kitchen"), Speaker(id="k2", name="Bedroom speaker", room="my room"),
          Speaker(id="k3", name="Office", room="office"), Speaker(id="k4", name="odam")]
    assert pick_speaker("the speaker in my room", cs).id == "k2"
    assert pick_speaker("bedroom", cs).id == "k2"
    assert pick_speaker("Kitchen speaker", cs).id == "k1"
    assert pick_speaker("k3", cs).id == "k3"
    assert pick_speaker("garage", cs) is None
    assert pick_speaker("Odam", cs).id == "k4"


async def test_new_session_is_only_for_telerouters_agents(mcp):
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert "new_session" not in {t["name"] for t in r["result"]["tools"]}       # a plain token doesn't see it
    from telerouter.models import Machine

    class Rt:
        def __init__(self, name, allow):
            self.machine = Machine(name=name, host=name.replace(" ", "-") + ".lan", username="u", allow_new_sessions=allow)
    mcp.engine.machine_rts = {"a": Rt("claude lxc", True), "b": Rt("laptop", False)}
    assert mcp._session_machine("").machine.name == "claude lxc"
    assert mcp._session_machine("Claude LXC").machine.name == "claude lxc"
    from telerouter.mcp import ToolError
    with pytest.raises(ToolError, match="allows new sessions"):
        mcp._session_machine("laptop")



async def test_connect_call_rings_you_first_when_asked_from_the_phone(mcp):
    """"Hey Jarvis, call my mom" on the phone: ring my extension, connect mom when I answer."""
    from telerouter.agents.runtime import Source
    cfg = mcp.engine.store.config
    cfg.contacts += [Contact(id="me", kind="pbx", name="Salih", number="1005"),
                     Contact(id="mom", kind="pbx", name="Anne", alias="mom", number="1006")]
    cfg.calls.ring_first_contact = "me"
    cfg.speakers += [Speaker(id="0badc0de", name="Zfold7", mic="0badc0de", output="client:0badc0de")]
    mcp.engine.speakers["0badc0de"] = FakeSpeaker("0badc0de", "Zfold7", "android")
    mcp.engine.speakers["k1"] = FakeSpeaker("k1", "Kitchen", "Linux x86_64")
    tok = new_token("trm_")
    cfg.mcp_tokens.append(McpToken(name="jarvis", token_hash=token_hash(tok), agent_id="a1"))

    async def ask_from(platform, contact="mom", **args):
        src = Source("speaker", f"{platform} speaker", speaker_id="0badc0de")
        mcp.engine.rts["a1"] = FakeRt(src)
        mcp.engine.speakers["0badc0de"].mic_dev = FakeMic(platform)
        _, r = await call(mcp, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": "connect_call",
                                           "arguments": {"contact": contact, **args}}}, token=tok)
        return r["result"]

    r = await ask_from("android")
    assert r["isError"] is False and r["structuredContent"]["status"] == "ringing Salih first"
    assert mcp.engine.calls.ring == [("mom", "me")]           # my extension first, then mom
    assert not mcp.engine.calls.to_speaker

    # the same request from a home speaker stays on the speaker
    await ask_from("Linux x86_64")
    assert mcp.engine.calls.to_speaker == [("mom", "0badc0de")]
    assert len(mcp.engine.calls.ring) == 1

    # a named speaker wins over the phone rule, and ring_first: false keeps it on the speaker
    await ask_from("android", speaker="Kitchen")
    assert mcp.engine.calls.to_speaker[-1] == ("mom", "k1")
    assert len(mcp.engine.calls.ring) == 1
    await ask_from("android", ring_first=False)
    assert mcp.engine.calls.to_speaker[-1] == ("mom", "0badc0de")
    assert len(mcp.engine.calls.ring) == 1

    # ring_first: true works from any speaker; turning the setting off needs the flag
    await ask_from("Linux x86_64", ring_first=True)
    assert mcp.engine.calls.ring[-1] == ("mom", "me")
    cfg.calls.ring_first_on_phone = False
    await ask_from("android")
    assert mcp.engine.calls.to_speaker[-1] == ("mom", "0badc0de")


async def test_connect_call_ring_first_needs_a_configured_extension(mcp):
    from telerouter.agents.runtime import Source
    cfg = mcp.engine.store.config
    cfg.contacts.append(Contact(id="mom", kind="pbx", name="Anne", alias="mom", number="1006"))
    mcp.engine.speakers["0badc0de"] = FakeSpeaker("0badc0de", "Zfold7", "android")
    tok = new_token("trm_")
    cfg.mcp_tokens.append(McpToken(name="jarvis", token_hash=token_hash(tok), agent_id="a1"))
    mcp.engine.rts["a1"] = FakeRt(Source("speaker", "Zfold7 speaker", speaker_id="0badc0de"))
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": "connect_call",
                                       "arguments": {"contact": "mom", "ring_first": True}}}, token=tok)
    assert r["result"]["isError"] and "ring me first" in r["result"]["content"][0]["text"]
    assert not mcp.engine.calls.ring


async def test_list_speakers_reports_whether_the_apps_assistant_is_open(mcp):
    from telerouter.models import Client
    cfg = mcp.engine.store.config
    cfg.clients = [Client(id="0000000a", name="Zfold7", platform="android", assistant_open=False,
                          assistant_changed=1_700_000_000.0)]
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": "list_speakers", "arguments": {}}})
    by = {s["name"]: s for s in r["result"]["structuredContent"]["speakers"]}
    assert by["Kitchen"]["assistant_open"] is False                   # the phone said the sheet is closed
    assert by["Kitchen"]["assistant_changed_at"] == "2023-11-14T22:13:20Z"
    assert by["Office"]["assistant_open"] is None                     # no device behind it: never said
    cfg.clients[0].assistant_open = True
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                            "params": {"name": "list_speakers", "arguments": {}}})
    # it last said open, but the device is not connected now: unknown rather than a stale "true"
    assert {s["name"]: s for s in r["result"]["structuredContent"]["speakers"]}["Kitchen"]["assistant_open"] is None
    mcp.engine.speakers["k1"] = FakeSpeaker("k1", "Kitchen", "android")
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                            "params": {"name": "list_speakers", "arguments": {}}})
    assert {s["name"]: s for s in r["result"]["structuredContent"]["speakers"]}["Kitchen"]["assistant_open"] is True


async def test_an_offline_speaker_says_when_the_assistant_was_closed(mcp):
    from telerouter.models import Client
    cfg = mcp.engine.store.config
    cfg.contacts.append(Contact(id="mom", kind="pbx", name="Anne", alias="mom", number="1006"))
    cfg.clients = [Client(id="0000000a", name="Zfold7", platform="android", assistant_open=False,
                          assistant_changed=__import__("time").time() - 120)]
    # not connected: the speaker is offline because the app's assistant was closed
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": "connect_call",
                                       "arguments": {"contact": "mom", "speaker": "Kitchen"}}})
    text = r["result"]["content"][0]["text"]
    assert r["result"]["isError"] and "voice assistant was closed" in text and "phone_message" in text
    cfg.clients[0].assistant_open = True                              # a plain network drop says nothing extra
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                            "params": {"name": "connect_call",
                                       "arguments": {"contact": "mom", "speaker": "Kitchen"}}})
    assert r["result"]["content"][0]["text"].endswith("is offline")


async def test_phone_message_passes_on_a_message_to_a_whatsapp_friend_in_their_language(mcp):
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": "phone_message",
                                       "arguments": {"contact": "Ayşe", "sender": "Salih", "language": "Turkish",
                                                     "message": "Salih oyuna katılmanı bekliyor."}}})
    assert not r["result"].get("isError"), r
    assert r["result"]["structuredContent"]["language"] == "tr"
    cid, intro, msg, lang = mcp.engine.calls.messages[-1]
    assert (cid, lang) == ("c2", "tr") and "Salih adına" in intro and msg.startswith("Salih oyuna")


async def test_phone_message_refuses_an_unknown_language_before_dialling(mcp):
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": "phone_message",
                                       "arguments": {"contact": "Ayşe", "message": "hi", "language": "klingon"}}})
    assert r["result"]["isError"] and "unsupported language" in r["result"]["content"][0]["text"]
    assert not getattr(mcp.engine.calls, "messages", [])


# -- call approval (0.35): nothing rings for anyone but the owner until the owner said yes --------------------

class FakeDisplay:
    display = True
    name = "iMac"

    def __init__(self):
        self.sent, self.texts = [], []

    async def send_json(self, obj):
        self.sent.append(obj)

    def send_text(self, role, text, say=""):
        self.texts.append((role, text))


def _agent_token(mcp, agent_id="a1"):
    raw = new_token("trm_")
    mcp.engine.store.config.mcp_tokens.append(McpToken(name="agent Jarvis", token_hash=token_hash(raw),
                                                       agent_id=agent_id))
    return raw


def _turn(text, kind="speaker", started=None, call_id=""):
    from telerouter.agents.runtime import Source
    import time as _t
    return SimpleNamespace(text=text, started=started or _t.time() + 1, source=Source(kind, "x", call_id=call_id))


async def _pm(mcp, token, **args):
    _, r = await call(mcp, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": "phone_message",
                                       "arguments": {"contact": "Ayşe", "message": "Salih is waiting.", **args}}},
                      token=token)
    return r["result"], r["result"]["content"][0]["text"]


def _approval_id(text):
    import re as _re
    return _re.search(r"approval='([0-9a-f]+)'", text).group(1)


async def test_a_call_to_a_friend_waits_for_the_owners_yes(mcp):
    mcp.engine.store.config.calls.confirm_calls = True
    tok = _agent_token(mcp)
    rt = FakeRt(None)
    rt.pending = None
    mcp.engine.rts["a1"] = rt
    res, text = await _pm(mcp, tok)
    assert res["isError"] and text.startswith("approval needed, nothing was dialled")
    assert '"Calling Ayşe (+905551112233) on WhatsApp. Do you approve?"' in text
    assert not getattr(mcp.engine.calls, "messages", [])
    aid = _approval_id(text)
    # the agent tries again in the same turn, without asking: refused
    rt.pending = _turn("call Ayşe and tell her I'm waiting", started=1.0)
    res, text = await _pm(mcp, tok, approval=aid)
    assert res["isError"] and text.startswith("no yes from the owner yet")
    # a scheduled task's turn or another caller's phone call can't say yes for the owner
    rt.pending = _turn("yes", kind="schedule")
    assert (await _pm(mcp, tok, approval=aid))[0]["isError"]
    # a made-up id, or one for another contact, is refused
    assert "unknown or expired" in (await _pm(mcp, tok, approval="deadbeef"))[1]
    # the owner's next message says yes (in Turkish): the call goes out, once
    rt.pending = _turn("evet")
    res, _ = await _pm(mcp, tok, approval=aid)
    assert not res.get("isError"), res
    assert [m[0] for m in mcp.engine.calls.messages] == ["c2"]
    assert "unknown or expired" in (await _pm(mcp, tok, approval=aid))[1]    # used up


async def test_the_owner_saying_no_stops_the_call(mcp):
    mcp.engine.store.config.calls.confirm_calls = True
    tok = _agent_token(mcp)
    rt = FakeRt(None)
    rt.pending = None
    mcp.engine.rts["a1"] = rt
    aid = _approval_id((await _pm(mcp, tok))[1])
    rt.pending = _turn("no, don't call her")
    res, text = await _pm(mcp, tok, approval=aid)
    assert res["isError"] and "the owner said no" in text
    assert not getattr(mcp.engine.calls, "messages", [])


async def test_the_owners_own_phone_and_feature_codes_need_no_approval(mcp):
    cfg = mcp.engine.store.config
    cfg.calls.confirm_calls = True
    cfg.calls.ring_first_contact = "c1"                     # "dad" here plays the owner's own extension
    cfg.contacts.append(Contact(id="c9", kind="pbx", name="echo test", number="*43"))
    for who in ("dad", "echo test"):
        _, r = await call(mcp, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": "phone_message", "arguments": {"contact": who, "message": "hi"}}})
        assert not r["result"].get("isError"), r
    assert [m[0] for m in mcp.engine.calls.messages] == ["c1", "c9"]
    cfg.calls.confirm_calls = False                          # switched off: no question at all
    assert not (await _pm(mcp, mcp.full))[0].get("isError")


async def test_connect_call_and_start_voice_call_ask_too(mcp):
    mcp.engine.store.config.calls.confirm_calls = True
    for name, args in (("connect_call", {"contact": "Ayşe", "speaker": "Kitchen"}),
                       ("start_voice_call", {"contact": "Ayşe"})):
        _, r = await call(mcp, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": name, "arguments": args}})
        assert r["result"]["isError"] and "approval needed" in r["result"]["content"][0]["text"]
    assert mcp.engine.calls.to_speaker == []


async def test_smart_screens_show_the_question_and_a_tap_answers_it(mcp):
    mcp.engine.store.config.calls.confirm_calls = True
    tok = _agent_token(mcp)
    rt = FakeRt(None)
    rt.pending = None
    asked = []

    async def ask(text, source, on_note=None, timeout=None):
        asked.append((text, source.kind))
        return "Calling Ayşe now."
    rt.ask = ask
    mcp.engine.rts["a1"] = rt
    screen = FakeDisplay()
    mcp.engine.clients["d1"] = screen
    import asyncio as _a
    aid = _approval_id((await _pm(mcp, tok))[1])
    await _a.sleep(0)
    shown = [m for m in screen.sent if m["type"] == "approval"]
    assert shown and shown[0]["id"] == aid and shown[0]["question"].startswith("Calling Ayşe (+905551112233)")
    token = shown[0]["token"]
    assert len(token) >= 20
    # a display that connects later still gets the open question
    late = FakeDisplay()
    await mcp.show_open_approvals(late)
    assert late.sent[0]["id"] == aid
    # a wrong token or answer does nothing
    assert not mcp.screen_answer("d1", {"id": aid, "token": "x" * 22, "answer": "yes"})
    assert not mcp.screen_answer("d1", {"id": aid, "token": token, "answer": "maybe"})
    assert mcp.screen_answer("d1", {"id": aid, "token": token, "answer": "yes"})
    assert not mcp.screen_answer("d1", {"id": aid, "token": token, "answer": "no"})     # once only
    await _a.sleep(0.05)
    assert {"type": "approval_done", "id": aid} in screen.sent
    assert asked and asked[0][0].startswith("Yes, call Ayşe.") and asked[0][1] == "message"   # the agent is told
    assert ("assistant", "Calling Ayşe now.") in screen.texts
    res, _ = await _pm(mcp, tok, approval=aid)              # its retry goes through on the tap alone
    assert not res.get("isError"), res
    assert [m[0] for m in mcp.engine.calls.messages] == ["c2"]


async def test_a_no_tapped_on_the_screen_refuses_the_call(mcp):
    mcp.engine.store.config.calls.confirm_calls = True
    tok = _agent_token(mcp)
    rt = FakeRt(None)
    rt.pending = None

    async def ask(text, source, on_note=None, timeout=None):
        return ""
    rt.ask = ask
    mcp.engine.rts["a1"] = rt
    screen = FakeDisplay()
    mcp.engine.clients["d1"] = screen
    import asyncio as _a
    aid = _approval_id((await _pm(mcp, tok))[1])
    await _a.sleep(0)
    token = screen.sent[0]["token"]
    assert mcp.screen_answer("d1", {"id": aid, "token": token, "answer": "no"})
    rt.pending = _turn("yes")                               # a later "yes" can't undo the tapped No
    res, text = await _pm(mcp, tok, approval=aid)
    assert res["isError"] and "the owner said no" in text
