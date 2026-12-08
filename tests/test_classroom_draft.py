"""Draft attachments (0.33): an agent puts a file on an assignment through the built-in browser and never turns it in.
The box per token, the one-time upload code, the refusals (turned in, wrong account, same name) and that nothing
but the checked elements is ever clicked."""

import base64
import json

import pytest

from telerouter import browser as br
from telerouter.classroom import MAX_FILE

from .test_browser import ME, FakeChromium, call, make, web  # noqa: F401  (fixture)
from .test_web import setup_admin

PICKER = "https://drive.google.com/picker?protocol=gadgets"


class DraftChromium(FakeChromium):
    def __init__(self):
        super().__init__()
        self.mine, self.clicks, self.parts, self.sent = [], [], [], []
        self.menu = self.needs_add = True
        self.lose = self.intercept = False
        self.chooser, self.looks = True, 0

    async def connect(self, url, headers):
        self.ws = await super().connect(url, headers)
        return self.ws

    def answer(self, method, p):
        if method == "Page.getFrameTree" and "file" in self.clicks:
            return {"frameTree": {"frame": {"id": "F"}, "childFrames": [{"frame": {"id": "P", "url": PICKER}}]}}
        if method == "Page.createIsolatedWorld":
            assert p["frameId"] == "P"
            return {"executionContextId": 7}
        if method == "Page.setInterceptFileChooserDialog":
            self.intercept = p["enabled"]
        if method == "DOM.resolveNode":
            assert p == {"backendNodeId": 76, "executionContextId": 7}
            return {"object": {"objectId": "input"}}
        if method == "Runtime.callFunctionOn":
            assert p["objectId"] == "input" and p["functionDeclaration"] == br.PICKER_FILE
            self.sent.append(([a["value"] for a in p["arguments"]], b"".join(self.parts)))
            if not self.needs_add:
                self.attach()
            return {"result": {"value": True}}
        if method == "Runtime.evaluate":
            e, val = p["expression"], None
            if p.get("contextId") == 7:
                if e == br.PICKER_READY:                            # drawn twice: the first input is thrown away
                    self.looks += 1
                    val = "first" if self.looks <= 3 else "second"
                elif e.startswith("globalThis.trParts.push('"):
                    self.parts.append(base64.b64decode(e.split("'")[1]))
                    val = True
                elif e == br.PICKER_BROWSE:
                    assert self.looks > 3 + br.PICKER_QUIET / 0.5   # never into the first copy
                    assert self.intercept                           # else a real file dialog would open
                    self.clicks.append("browse")
                    if self.chooser:
                        self.ws.q.put_nowait(json.dumps({"method": "Page.fileChooserOpened",
                                                         "params": {"backendNodeId": 76}}))
                    val = True
                elif e == br.PICKER_ADD and self.sent:
                    self.clicks.append("add")
                    self.attach()
                    val = True
                return {"result": {"value": val}}
            if e == br.MINE:
                return {"result": {"value": list(self.mine)}}
            if e == br.ADD_MENU:
                self.clicks += ["menu"] if self.menu else []
                return {"result": {"value": self.menu}}
            if e == br.ADD_FILE:
                self.clicks.append("file")
                return {"result": {"value": True}}
        return super().answer(method, p)

    def attach(self):
        if not self.lose:
            self.mine.append({"label": "Attachment: PDF: ödev 1.pdf ödev 1.pdf PDF", "href": "https://drive.google.com/file/d/N/view"})


async def ready(tmp_path, drafts=True):
    e, _, server, tok, _ = make(tmp_path)
    ch = DraftChromium()
    e.browser.connector = ch.connect
    acc = await e.classroom.connect_browser()
    t = e.store.config.mcp_tokens[0]
    t.classroom, t.classroom_draft = [acc.id], [acc.id] if drafts else []
    return e, ch, server, tok


async def upload(e, server, tok, data=b"%PDF-1", name="ödev 1.pdf"):
    r = (await call(server, tok, "classroom_prepare_upload", filename=name))["structuredContent"]
    code = r["command"].split("X-Upload-Code: ")[1].split("'")[0]
    up = e.classroom.claim_upload(code)
    up["data"] = data
    assert e.classroom.claim_upload(code) is None                 # once
    return r["upload_id"]


def target(uid):
    return {"course": "Math", "coursework_id": "123", "upload_id": uid}


@pytest.mark.parametrize("needs_add", [True, False])
async def test_attach_stays_a_draft(tmp_path, needs_add):
    e, ch, server, tok = await ready(tmp_path)
    ch.needs_add = needs_add
    data = bytes(range(256)) * 20000                                # > one chunk
    r = (await call(server, tok, "classroom_attach_draft", **target(await upload(e, server, tok, data))))
    out = r["structuredContent"]
    assert out["state"] == "draft" and "NOT turned in" in out["note"] and out["file"] == "ödev 1.pdf"
    assert len(ch.parts) == 2 and ch.sent[0][1] == data and len(ch.sent) == 1 and ch.sent[0][0] == ["ödev 1.pdf", "application/pdf"]
    assert ch.clicks == ["menu", "file", "browse"] + (["add"] if needs_add else [])
    assert not ch.intercept and ch.inputs == [] and ch.url == "about:blank" and not e.classroom.uploads


async def test_box_is_needed(tmp_path):
    e, ch, server, tok = await ready(tmp_path, drafts=False)
    assert "unknown tool" in (await call(server, tok, "classroom_prepare_upload", filename="a.pdf"))["error"]["message"]
    assert "unknown tool" in (await call(server, tok, "classroom_attach_draft", **target("x")))["error"]["message"]
    t = e.store.config.mcp_tokens[0]
    assert "drafts" not in server.instructions(t)
    t.classroom, t.classroom_draft = [], [e.store.config.classroom.accounts[0].id]       # reading is needed too
    assert "error" in await call(server, tok, "classroom_prepare_upload", filename="a.pdf")


async def test_refusals_change_nothing(tmp_path):
    e, ch, server, tok = await ready(tmp_path)

    async def fails(uid, text):
        r = await call(server, tok, "classroom_attach_draft", **target(uid))
        assert r["isError"] and text in r["content"][0]["text"], r
    for bad in ("", "noext", "../a.pdf", "a/b.pdf", "a\n.pdf", ".env", "x" * 200 + ".pdf"):
        assert (await call(server, tok, "classroom_prepare_upload", filename=bad))["isError"]
    await fails("nope", "no such upload")
    empty = (await call(server, tok, "classroom_prepare_upload", filename="b.pdf"))["structuredContent"]["upload_id"]
    await fails(empty, "not arrived")
    uid = await upload(e, server, tok)
    ch.submitted = True
    await fails(uid, "already turned in")
    ch.submitted = False
    ch.mine = [{"label": "Attachment: PDF: ödev 1.pdf", "href": "https://drive.google.com/file/d/O/view"}]
    await fails(uid, "already attached")
    ch.mine = []
    e.browser.screen_used = e.browser.clock()
    await fails(uid, "using the browser")
    e.browser.screen_used = -1e9
    ch.menu = False
    await fails(uid, "takes no files")
    ch.menu = True
    e.classroom.uploads[uid]["token"] = "other"
    await fails(uid, "no such upload")
    e.classroom.uploads[uid]["token"] = "tA"
    assert ch.clicks == [] and ch.sent == []
    with pytest.raises(br.BrowserError, match="not signed in as"):
        await e.browser.attach("https://classroom.google.com/u/0/c/a/a/b/details?hl=en", "x@y.zz", "a.pdf", "", b"1")
    with pytest.raises(br.BrowserError, match="not an assignment"):
        await e.browser.attach("https://classroom.google.com/u/0/h", ME, "a.pdf", "", b"1")
    ch.lose = True
    await fails(uid, "before trying again")
    e.classroom.clock = lambda: 1e12
    await fails(uid, "no such upload")


def test_names_match_whole_files():
    item = {"label": "Attachment: PDF: my essay.pdf my essay.pdf PDF"}
    assert br._has_name(item, "my essay.pdf") and not br._has_name(item, "say.pdf") and not br._has_name(item, "my essay.pd")
    assert br._has_name({"label": "Attachment: PDF: ödev.pdf"}, "ödev.pdf")


def test_upload_endpoint(web):  # noqa: F811
    c, _, app = web
    h = {"X-CSRF-Token": setup_admin(c)}
    cr = app.state.engine.classroom
    app.state.engine.browser.screen_used = -1e9
    acc = c.post("/api/classroom/browser-connect", headers=h).json()
    c.post("/api/mcp-tokens", json={"name": "a", "classroom": [acc["id"]], "classroom_draft": [acc["id"]]}, headers=h)
    c.post("/api/mcp-tokens", json={"name": "b", "classroom": [], "classroom_draft": [acc["id"]]}, headers=h)
    a, b = app.state.engine.store.config.mcp_tokens[-2:]
    assert a.classroom_draft == [acc["id"]] and b.classroom_draft == []
    url = "/v1/classroom/uploads"
    uid, code = cr.prepare_upload(a, "a.pdf")
    assert c.post(url, content=b"x").status_code == 401
    r = c.post(url, content=b"hello", headers={"X-Upload-Code": code})
    assert r.json() == {"ok": True, "file": "a.pdf", "bytes": 5} and cr.uploads[uid]["data"] == b"hello"
    assert c.post(url, content=b"evil", headers={"X-Upload-Code": code}).status_code == 401
    uid, code = cr.prepare_upload(a, "b.pdf")
    assert c.post(url, content=b"x" * (MAX_FILE + 1), headers={"X-Upload-Code": code}).status_code == 413
    assert cr.uploads[uid]["data"] == b""
    for _ in range(40):
        r = c.post(url, content=b"x", headers={"X-Upload-Code": "guess"})
    assert r.status_code == 429
