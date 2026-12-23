"""Calls the phone makes from its own SIM: its contact list, who may use it, the owner's yes, the phone's answer."""

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

from telerouter import phonecalls
from telerouter.agents.runtime import Source
from telerouter.models import Client, Integration
from telerouter.voice.client_conn import ClientConn

from .test_mcp import FakeRt, _agent_token, _approval_id, _turn, call, mcp  # noqa: F401 (fixture)

DAD = {"id": "p1", "name": "Dad", "number_type": "mobile"}


def test_contact_list_is_cleaned_and_never_carries_numbers():
    got = phonecalls.parse([DAD, {**DAD, "name": "again"}, {"id": "no spaces!", "name": "x"}, {"id": "p2"}, "x",
                            {"id": "p3", "name": " A\n<b>unt ", "number": "+905550000000"}])
    assert [(c.id, c.label, c.name, c.number) for c in got] == \
        [("p1", "Dad", "Dad mobile", ""), ("p3", "A b unt", "A b unt", "")]
    assert phonecalls.parse({"a": 1}) == []
    assert len(phonecalls.parse([{"id": f"p{i}", "name": "x"} for i in range(500)])) == phonecalls.MAX_CONTACTS


def _phone(m, answer=(True, "")):
    """A phone app connected as a speaker; it answers place_call like the app does."""
    sent = []

    async def send_text(text):
        obj = json.loads(text)
        sent.append(obj)
        if obj["type"] == "place_call" and answer:
            conn.call_result({"id": "someone else's", "ok": True})
            conn.call_result({"id": obj["id"], "ok": answer[0], "error": answer[1]})
    conn = ClientConn(Client(id="0000000a", name="Fold", platform="android"), None, send_text)
    conn.phone_contacts = phonecalls.parse([DAD, {"id": "p2", "name": "Dad", "number_type": "home"},
                                            {"id": "p3", "name": "Deniz"}])
    m.engine.speakers["5bea0001"] = SimpleNamespace(id="5bea0001", name="Fold", mic_dev=conn)
    return conn, sent


def _asked_from(m, source):
    tok = _agent_token(m)
    rt = m.engine.rts["a1"] = FakeRt(source)
    rt.pending = None
    return tok, rt


async def _tool(m, tok, name, **args):
    _, r = await call(m, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": name, "arguments": args}}, token=tok)
    return r["result"], r["result"]["content"][0]["text"]


PHONE = Source("speaker", "Fold phone app", speaker_id="5bea0001")


async def test_the_phone_calls_its_own_contact_after_the_owners_yes(mcp):  # noqa: F811
    mcp.engine.store.config.calls.confirm_calls = True
    _, sent = _phone(mcp)
    tok, rt = _asked_from(mcp, PHONE)
    _, listed = await _tool(mcp, tok, "list_phone_contacts")
    assert "Dad" in listed and "Deniz" in listed
    res, text = await _tool(mcp, tok, "call_from_phone", contact="dad mobile")
    assert res["isError"] and '"Calling Dad (mobile) from your phone. Do you approve?"' in text and not sent
    aid = _approval_id(text)
    # a yes for one number does not count for another one
    rt.pending = _turn("yes")
    assert (await _tool(mcp, tok, "call_from_phone", contact="p2", approval=aid))[0]["isError"] and not sent
    res, text = await _tool(mcp, tok, "call_from_phone", contact="dad mobile", approval=aid)
    assert not res.get("isError"), text
    assert [(m["type"], m["contact"]) for m in sent] == [("place_call", "p1")]


async def test_only_a_request_from_the_phone_app_reaches_its_contacts(mcp):  # noqa: F811
    _, sent = _phone(mcp)
    other = SimpleNamespace(id="5bea0002", name="iMac", mic_dev=ClientConn(Client(id="0000000b", name="iMac"), None, None))
    mcp.engine.speakers["5bea0002"] = other
    for src in (None, Source("speaker", "iMac speaker", speaker_id="5bea0002"), Source("phone", "a caller", call_id="x"),
                Source("schedule", "task", speaker_id="5bea0001"), Source("message", "Telegram")):
        tok, _ = _asked_from(mcp, src)
        for name, args in (("list_phone_contacts", {}), ("call_from_phone", {"contact": "Deniz"})):
            res, text = await _tool(mcp, tok, name, **args)
            assert res["isError"] and "talking from the phone app" in text, src
    # a token that isn't an agent's has no request from the phone behind it
    assert (await _tool(mcp, mcp.full, "call_from_phone", contact="Deniz"))[0]["isError"]
    assert sent == []
    # and the phone's people are not among telerouter's own contacts, even when asked from the phone
    tok, _ = _asked_from(mcp, PHONE)
    assert "Deniz" not in (await _tool(mcp, tok, "list_contacts"))[1]
    assert (await _tool(mcp, tok, "connect_call", contact="Deniz"))[0]["isError"]


async def test_two_numbers_for_one_name_are_asked_about_and_unknown_names_refused(mcp):  # noqa: F811
    _, sent = _phone(mcp)
    tok, _ = _asked_from(mcp, PHONE)
    _, text = await _tool(mcp, tok, "call_from_phone", contact="dad")
    assert "several" in text and "Dad mobile (p1)" in text and "Dad home (p2)" in text
    assert "list_phone_contacts" in (await _tool(mcp, tok, "call_from_phone", contact="Zebra"))[1]
    assert sent == []


async def test_the_agent_hears_why_the_phone_did_not_call(mcp, monkeypatch):  # noqa: F811
    _phone(mcp, (False, "allow phone calls in the app first"))
    tok, _ = _asked_from(mcp, PHONE)
    assert "allow phone calls in the app first" in (await _tool(mcp, tok, "call_from_phone", contact="Deniz"))[1]
    monkeypatch.setattr("telerouter.voice.client_conn.RESULT_TIMEOUT_S", 0.05)
    _phone(mcp, None)                                        # it never answers
    res, text = await _tool(mcp, tok, "call_from_phone", contact="Deniz")
    assert res["isError"] and "may be calling anyway" in text


async def test_a_phone_that_disconnects_ends_the_wait_at_once():
    async def send_text(_):
        pass
    conn = ClientConn(Client(id="0000000a", name="Fold"), None, send_text)
    wait = asyncio.create_task(conn.place_call("p1"))
    await asyncio.sleep(0)
    await conn.close()
    ok, error = await asyncio.wait_for(wait, 1)
    assert not ok and "may be calling anyway" in error


def test_new_whatsapp_contacts_start_hidden_and_a_choice_survives_the_next_sync():
    from telerouter.engine import Engine
    from telerouter.models import Config
    cfg = Config()
    eng = SimpleNamespace(store=SimpleNamespace(config=cfg))
    wa = Integration(id="aaaa0001", kind="wa2sip", url="https://wa.example")
    cam = Integration(id="aaaa0002", kind="cam2sip", url="https://cam.example")
    dad = {"id": "1", "kind": "contact", "name": "Baba", "number": "905550000000"}
    Engine._merge_targets(eng, wa, [dad])
    Engine._merge_targets(eng, cam, [{"id": "c", "kind": "camera", "name": "Door"}])
    assert [(c.kind, c.enabled) for c in cfg.contacts] == [("whatsapp", False), ("camera", True)]
    cfg.contacts[0].enabled = True
    Engine._merge_targets(eng, wa, [{**dad, "name": "Babam"}, {"id": "2", "kind": "contact", "name": "New"}])
    assert [(c.name, c.enabled) for c in cfg.contacts if c.kind == "whatsapp"] == [("Babam", True), ("New", False)]


def test_the_phone_sends_its_contacts_over_its_connection(settings):
    from fastapi.testclient import TestClient

    from telerouter import tls
    from telerouter.web.app import create_app

    from .test_web import setup_admin
    public, _ = create_app(settings, tls.ensure(settings.data_dir, []))
    with TestClient(public, base_url="https://testserver") as c:
        code = c.post("/api/clients/enroll", json={"name": "Fold"}, headers={"X-CSRF-Token": setup_admin(c)}).json()["code"]
        got = c.post("/api/client/enroll", json={"code": code, "platform": "android"}).json()
        with c.websocket_connect("/ws/client", headers={"X-Telerouter-Token": got["token"]}) as ws:
            assert phonecalls.FEATURE in json.loads(ws.receive_text())["features"]
            full = [{"id": f"p{i:07d}", "name": "N" * 60, "number_type": "mobile"} for i in range(phonecalls.MAX_CONTACTS)]
            ws.send_text(json.dumps({"type": "phone_contacts", "contacts": full}))
            conn = c.app.state.engine.clients[got["client_id"]]
            for _ in range(50):
                if conn.phone_contacts:
                    break
                time.sleep(0.02)
            assert len(conn.phone_contacts) == phonecalls.MAX_CONTACTS
        assert "NNNN" not in (Path(settings.data_dir) / "config.json").read_text()        # kept in memory only
