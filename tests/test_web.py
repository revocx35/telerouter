"""Web API auth paths: setup code, login, lockout, CSRF, session expiry, 2FA, headers, secrets, tokens."""

import json
from pathlib import Path

import pyotp
import pytest
from fastapi.testclient import TestClient

from telerouter import security, tls
from telerouter.web.app import create_app

PW = "correct horse battery"


@pytest.fixture()
def app(settings):
    files = tls.ensure(settings.data_dir, [])
    public, _internal = create_app(settings, files)
    return public


@pytest.fixture()
def c(app):
    with TestClient(app, base_url="https://testserver") as client:
        yield client


def use_cookie(c, value):
    c.cookies.clear()
    c.cookies.set(security.COOKIE, value)


def setup_admin(c):
    r = c.post("/api/setup", json={"setup_code": "ABCD-EFGH", "username": "admin", "password": PW})
    assert r.status_code == 200, r.text
    return c.get("/api/session").json()["csrf"]


def test_setup_needs_the_code_and_a_strong_password(c):
    assert c.get("/api/session").json()["setup_needed"] is True
    assert c.get("/api/status").status_code == 401
    r = c.post("/api/setup", json={"setup_code": "WRONG-CODE", "username": "admin", "password": PW})
    assert r.status_code == 401
    r = c.post("/api/setup", json={"setup_code": "ABCD-EFGH", "username": "admin", "password": "short"})
    assert r.status_code == 422
    setup_admin(c)
    r = c.post("/api/setup", json={"setup_code": "ABCD-EFGH", "username": "x", "password": PW})
    assert r.status_code == 409


def test_cookie_flags_and_security_headers(c):
    r = c.post("/api/setup", json={"setup_code": "ABCD-EFGH", "username": "admin", "password": PW})
    cookie = r.headers["set-cookie"]
    assert cookie.startswith("__Host-telerouter=")
    for flag in ("HttpOnly", "Secure", "SameSite=strict", "Path=/"):
        assert flag.lower() in cookie.lower()
    h = c.get("/").headers
    assert "script-src 'self'" in h["content-security-policy"] and "unsafe-inline" not in h["content-security-policy"]
    assert h["x-frame-options"] == "DENY" and h["x-content-type-options"] == "nosniff"
    assert h["referrer-policy"] == "no-referrer" and "max-age" in h["strict-transport-security"]
    assert c.get("/api/status").headers["cache-control"] == "no-store"
    assert c.get("/static/app.js").headers["cache-control"] == "no-cache"


def test_wrong_password_is_generic_and_locks_out(c):
    setup_admin(c)
    c.post("/api/logout", headers={"X-CSRF-Token": ""})
    r1 = c.post("/api/login", json={"username": "admin", "password": "wrong password 1"})
    r2 = c.post("/api/login", json={"username": "nobody", "password": PW})
    assert r1.status_code == r2.status_code == 401
    assert r1.json()["detail"] == r2.json()["detail"]                     # no user enumeration
    codes = [c.post("/api/login", json={"username": "admin", "password": f"wrong {i} password"}).status_code
             for i in range(8)]
    assert 429 in codes
    r = c.post("/api/login", json={"username": "admin", "password": PW})
    assert r.status_code == 429 and "retry-after" in r.headers             # even the right password waits


def test_state_changes_need_the_csrf_token(c):
    csrf = setup_admin(c)
    body = {"name": "Dad", "number": "1005"}
    assert c.post("/api/contacts", json=body).status_code == 403
    assert c.post("/api/contacts", json=body, headers={"X-CSRF-Token": "forged"}).status_code == 403
    assert c.post("/api/contacts", json=body, headers={"X-CSRF-Token": csrf,
                                                       "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert c.post("/api/contacts", json=body, headers={"X-CSRF-Token": csrf}).status_code == 200


def test_logout_and_expired_sessions_are_dead(app, c):
    csrf = setup_admin(c)
    assert c.get("/api/status").status_code == 200
    sessions = app.state.sessions
    real = sessions._clock
    sessions._clock = lambda: real() + sessions.idle_s + 5             # idle too long
    assert c.get("/api/status").status_code == 401
    sessions._clock = real
    c.post("/api/login", json={"username": "admin", "password": PW})
    csrf = c.get("/api/session").json()["csrf"]
    old = c.cookies.get(security.COOKIE)
    c.post("/api/logout", headers={"X-CSRF-Token": csrf})
    use_cookie(c, old)
    assert c.get("/api/status").status_code == 401                     # the old cookie is invalid server-side


def test_login_rotates_the_session(c):
    setup_admin(c)
    before = c.cookies.get(security.COOKIE)
    c.post("/api/login", json={"username": "admin", "password": PW})
    assert c.cookies.get(security.COOKIE) != before


def test_two_factor_login(app, c):
    csrf = setup_admin(c)
    h = {"X-CSRF-Token": csrf}
    secret = c.post("/api/account/totp/setup", headers=h).json()["secret"]
    assert c.post("/api/account/totp/enable", json={"code": "000000"}, headers=h).status_code == 401
    assert c.post("/api/account/totp/enable", json={"code": pyotp.TOTP(secret).now()}, headers=h).status_code == 200
    c.post("/api/logout", headers=h)
    r = c.post("/api/login", json={"username": "admin", "password": PW})
    assert r.json()["totp_needed"] is True
    assert c.get("/api/status").status_code == 401                     # password alone is not enough
    assert c.post("/api/login/totp", json={"code": "123456"}).status_code == 401
    # a fresh code (the enable code was used already in this 30 s step)
    import time
    code = pyotp.TOTP(secret).at(time.time() + 30)
    ok = c.post("/api/login/totp", json={"code": code})
    assert ok.status_code == 200
    assert c.get("/api/status").status_code == 200


def test_secrets_are_write_only(c):
    csrf = setup_admin(c)
    h = {"X-CSRF-Token": csrf}
    r = c.put("/api/pbx", json={"host": "127.0.0.1", "port": 9, "username": "1011", "password": "s3cret!"}, headers=h)
    assert r.json()["password"] == "" and r.json()["password_set"] is True
    c.put("/api/pbx", json={"display_name": "TR", "password": ""}, headers=h)       # empty keeps it
    assert c.app.state.store.config.pbx.password == "s3cret!"
    assert "s3cret!" not in json.dumps(c.get("/api/pbx").json())


def test_speaker_enrollment_code_is_single_use(c):
    csrf = setup_admin(c)
    r = c.post("/api/clients/enroll", json={"name": "Kitchen"}, headers={"X-CSRF-Token": csrf}).json()
    assert "--pinnedpubkey" in r["command"] and r["code"] in r["command"]
    assert c.post("/api/client/enroll", json={"code": "AAAA-BBBB"}).status_code == 401
    ok = c.post("/api/client/enroll", json={"code": r["code"].lower(), "platform": "Linux"})
    assert ok.status_code == 200 and ok.json()["token"].startswith("trc_")
    assert c.post("/api/client/enroll", json={"code": r["code"]}).status_code == 401
    stored = c.app.state.store.config.clients[0]
    assert stored.token_hash == security.token_hash(ok.json()["token"])


def test_speaker_websocket_refuses_bad_tokens(c):
    from starlette.websockets import WebSocketDisconnect
    setup_admin(c)
    for headers in ({}, {"Authorization": "Bearer trc_nope"}):
        with pytest.raises(WebSocketDisconnect):
            with c.websocket_connect("/ws/client", headers=headers) as ws:
                ws.receive_text()


def test_mcp_tokens_shown_once_and_revocable(c):
    csrf = setup_admin(c)
    h = {"X-CSRF-Token": csrf}
    r = c.post("/api/mcp-tokens", json={"name": "laptop", "scopes": ["contacts"]}, headers=h).json()
    tok = r["token"]
    assert tok.startswith("trm_") and "token" not in c.get("/api/mcp-tokens").json()["tokens"][0]
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert c.post("/mcp", json=rpc).status_code == 401
    ok = c.post("/mcp", json=rpc, headers={"Authorization": f"Bearer {tok}"})
    assert [t["name"] for t in ok.json()["result"]["tools"]] == ["list_contacts"]
    c.delete(f"/api/mcp-tokens/{r['id']}", headers=h)
    assert c.post("/mcp", json=rpc, headers={"Authorization": f"Bearer {tok}"}).status_code == 401


def test_mcp_token_edit_keeps_secret_and_changes_tools(c):
    """The UI's Edit dialog PUTs name/scopes/contacts/clients: the same secret keeps working with the new scopes."""
    csrf = setup_admin(c)
    h = {"X-CSRF-Token": csrf}
    r = c.post("/api/mcp-tokens", json={"name": "alerts", "scopes": ["contacts"], "contacts": ["abc"]}, headers=h).json()
    auth = {"Authorization": f"Bearer {r['token']}"}
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    body = {"name": "alerts 2", "scopes": ["contacts", "messaging"], "contacts": ["abc"], "clients": ["*"]}
    assert c.put(f"/api/mcp-tokens/{r['id']}", json=body).status_code == 403          # CSRF still required
    e = c.put(f"/api/mcp-tokens/{r['id']}", json={**body, "token_hash": "x", "agent_id": "y"}, headers=h).json()
    assert e["name"] == "alerts 2" and e["scopes"] == ["contacts", "messaging"] and e["contacts"] == ["abc"]
    assert not e["agent_id"] and not e["token_hash"]                      # write-only in the API
    names = [t["name"] for t in c.post("/mcp", json=rpc, headers=auth).json()["result"]["tools"]]
    assert "send_message" in names and "list_contacts" in names
    bad = c.put(f"/api/mcp-tokens/{r['id']}", json={**body, "scopes": ["root"]}, headers=h)
    assert bad.status_code in (400, 422)


def test_password_change_logs_out_other_sessions(app, c):
    setup_admin(c)
    first = c.cookies.get(security.COOKIE)
    c.post("/api/login", json={"username": "admin", "password": PW})        # a second session
    csrf = c.get("/api/session").json()["csrf"]
    r = c.post("/api/account/password", json={"current": PW, "new": "another long password"},
               headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200
    assert c.get("/api/status").status_code == 200                        # this one got a fresh session
    mine = c.cookies.get(security.COOKIE)
    use_cookie(c, first)
    assert c.get("/api/status").status_code == 401                        # the other one is gone
    use_cookie(c, mine)


def test_agent_extra_mcp_token_is_write_only(c):
    csrf = setup_admin(c)
    h = {"X-CSRF-Token": csrf}
    m = c.post("/api/machines", json={"name": "box", "host": "10.0.0.9", "username": "me"}, headers=h).json()
    a = c.post("/api/agents", json={"name": "Jarvis", "machine_id": m["id"],
                                    "mcp_servers": [{"name": "home-assistant", "url": "https://ha.lan/api/mcp",
                                                     "token": "secret-llat"}]}, headers=h).json()
    assert a["mcp_servers"][0]["token"] == "" and a["mcp_servers"][0]["token_set"] is True
    listed = c.get("/api/agents").json()
    assert "secret-llat" not in json.dumps(listed)
    r = c.put(f"/api/agents/{a['id']}", json={"mcp_servers": [{"name": "home-assistant", "url": "https://ha.lan/api/mcp",
                                                               "token": "", "description": "lights"}]}, headers=h)
    assert r.status_code == 200
    stored = c.app.state.store.config.agents[0].mcp_servers[0]
    assert stored.token == "secret-llat" and stored.description == "lights"     # empty token kept the old one
    bad = c.put(f"/api/agents/{a['id']}", json={"mcp_servers": [{"name": "ha", "url": "http://ha.lan:8123/api/mcp"}]},
                headers=h)
    assert bad.status_code == 422


def test_bulk_contact_save_is_all_or_nothing(c):
    csrf = setup_admin(c)
    h = {"X-CSRF-Token": csrf}
    a = c.post("/api/contacts", json={"name": "Desk", "number": "1005"}, headers=h).json()
    b = c.post("/api/contacts", json={"name": "Echo", "number": "*43"}, headers=h).json()
    r = c.put("/api/contacts", json={"changes": [{"id": a["id"], "alias": "dad", "enabled": False},
                                                 {"id": b["id"], "description": "x" * 500}]}, headers=h)
    assert r.status_code == 422
    assert c.app.state.store.config.contacts[0].alias == ""                  # nothing applied
    r = c.put("/api/contacts", json={"changes": [{"id": a["id"], "alias": "dad", "enabled": False, "kind": "tmux"},
                                                 {"id": b["id"], "description": "echo line"}]}, headers=h)
    assert r.json() == {"saved": 2}
    cs = c.app.state.store.config.contacts
    assert (cs[0].alias, cs[0].enabled, cs[0].kind, cs[1].description) == ("dad", False, "pbx", "echo line")


def test_agents_need_a_machine(c):
    csrf = setup_admin(c)
    h = {"X-CSRF-Token": csrf}
    assert c.post("/api/agents", json={"name": "J"}, headers=h).status_code == 422
    m = c.post("/api/machines", json={"name": "box", "host": "10.0.0.9", "username": "me", "host_key": "ssh-ed25519 AAAA"},
               headers=h).json()
    a = c.post("/api/agents", json={"name": "J", "machine_id": m["id"], "host": "evil", "host_key": "x"}, headers=h).json()
    assert a["host"] == "10.0.0.9" and a["machine_id"] == m["id"]              # SSH target only from the machine
    assert c.delete(f"/api/machines/{m['id']}", headers=h).status_code == 409


def test_external_mcp_servers_api(c):
    csrf = setup_admin(c)
    h = {"X-CSRF-Token": csrf}
    body = {"name": "ha", "url": "https://127.0.0.1:9/api/mcp", "token": "upstream-llat", "description": "lights"}
    assert c.post("/api/external-mcp", json=body).status_code == 403                     # CSRF
    r = c.post("/api/external-mcp", json=body, headers=h)
    assert r.status_code == 200, r.text
    s = r.json()
    assert s["token"] == "" and s["token_set"] is True and s["tokens"] == ["*"]
    assert s["status"] in ("error", "connecting")                                         # nothing listens there
    assert "upstream-llat" not in json.dumps(c.get("/api/external-mcp").json())
    assert c.post("/api/external-mcp", json=body, headers=h).status_code == 409           # same name
    bad = c.post("/api/external-mcp", json={**body, "name": "x", "url": "http://ha.lan/mcp"}, headers=h)
    assert bad.status_code == 422                                                         # plain http off-loopback
    # the stored token is never sent to a new address unless it is typed again
    r = c.put(f"/api/external-mcp/{s['id']}", json={"url": "https://127.0.0.2:9/mcp"}, headers=h)
    assert r.status_code == 422
    r = c.put(f"/api/external-mcp/{s['id']}", json={"url": "https://127.0.0.2:9/mcp", "token": "new-llat",
                                                     "tokens": ["nope", "*"]}, headers=h)
    assert r.status_code == 200 and r.json()["tokens"] == ["*"]
    stored = c.app.state.store.config.external_mcp[0]
    assert stored.token == "new-llat"
    r = c.put(f"/api/external-mcp/{s['id']}", json={"description": "x"}, headers=h)
    assert r.status_code == 200 and c.app.state.store.config.external_mcp[0].token == "new-llat"   # empty keeps it
    r = c.put(f"/api/external-mcp/{s['id']}", json={"clear_token": True}, headers=h)
    assert r.json()["token_set"] is False
    assert c.delete(f"/api/external-mcp/{s['id']}", headers=h).status_code == 200
    assert c.get("/api/external-mcp").json()["servers"] == []
    c.cookies.clear()
    assert c.get("/api/external-mcp").status_code == 401


def test_change_username(c, settings):
    setup_admin(c)
    old = c.cookies.get(security.COOKIE)
    c.cookies.clear()
    c.post("/api/login", json={"username": "admin", "password": PW})
    before = c.get("/api/session").json()["csrf"]
    h = {"X-CSRF-Token": before}
    url = "/api/account/username"
    body = {"username": "new.user-2", "current": PW}
    assert c.post(url, json=body).status_code == 403
    assert c.post(url, json={**body, "current": "wrong"}, headers=h).status_code == 401
    for invalid in ("", "two words", "x" * 65, "horse", "admin"):
        assert c.post(url, json={**body, "username": invalid}, headers=h).status_code == 422
    assert c.get("/api/account").json()["username"] == "admin"
    assert c.post(url, json=body, headers=h).status_code == 200
    session = c.get("/api/session").json()
    assert session["username"] == body["username"] and session["csrf"] != before
    assert json.loads((Path(settings.data_dir) / "config.json").read_text())["admin"]["username"] == body["username"]
    use_cookie(c, old)
    assert c.get("/api/account").status_code == 401
    assert c.post("/api/login", json={"username": "admin", "password": PW}).status_code == 401
    assert c.post("/api/login", json={"username": "NEW.USER-2", "password": PW}).status_code == 200


def test_voice_agent(c):
    h = {"X-CSRF-Token": setup_admin(c)}
    m = c.post("/api/machines", json={"name": "box", "host": "localhost", "username": "me"}, headers=h).json()
    for name in ("Default", "Voice"):
        a = c.post("/api/agents", json={"name": name, "machine_id": m["id"], "native": True}, headers=h).json()
    v = dict(agent_id=a["id"], model="sonnet", effort="low", context_limit_k=0)
    for bad in ({"model": "--flag"}, {"context_limit_k": -1}, {"effort": "invalid"}):
        assert c.put("/api/voice-agent", json=v | bad, headers=h).status_code == 422
    assert c.put("/api/voice-agent", json=v, headers=h).json() == v
    data = c.get("/api/agents").json()
    assert data["voice_agent"] == v and data["default_agent_id"] != a["id"]
    c.delete("/api/agents/" + a["id"], headers=h)
    assert not c.get("/api/agents").json()["voice_agent"]["agent_id"]
