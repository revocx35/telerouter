"""The built-in Google browser (0.28): a headful Chromium in the telerouter-browser container (browser/), driven over
the Chrome DevTools Protocol through that container's token-protected relay.

The owner signs in to Google on its live screen in telerouter's web UI (screenshots + clicks/keys/text sent with CDP),
then classroom.py reads classroom.google.com pages with it for agents (accounts of kind "browser"): no Google Cloud
project or OAuth client needed. One tab does both, so a read waits while the owner uses the screen.

What the owner types (passwords, codes) only passes through to `Input.insertText`; it is never logged or stored.
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
import logging
import os
import re
import time
import unicodedata
from typing import Any

log = logging.getLogger("telerouter.browser")

DEFAULT_URL = "ws://127.0.0.1:9230/cdp"
DEFAULT_TOKEN_FILE = "/browser/token"
MAX_MSG = 64 * 1024 * 1024
SCREEN_IDLE = 90             # seconds after the owner's last screen action before agents may read again
FETCH_URL = re.compile(r"^https://(docs\.google\.com|drive\.google\.com|forms\.gle)/[^\s#]*$")
SIGNIN_URL = "https://accounts.google.com/ServiceLogin?continue=https%3A%2F%2Fclassroom.google.com%2Fu%2F0%2Fh"
PLACES = {"signin": SIGNIN_URL, "classroom": "https://classroom.google.com/u/0/h",
          "account": "https://myaccount.google.com/"}
KEYS = {  # name -> (key, code, windowsVirtualKeyCode, text)
    "Enter": ("Enter", "Enter", 13, "\r"), "Tab": ("Tab", "Tab", 9, ""), "Backspace": ("Backspace", "Backspace", 8, ""),
    "Escape": ("Escape", "Escape", 27, ""), "Delete": ("Delete", "Delete", 46, ""),
    "ArrowUp": ("ArrowUp", "ArrowUp", 38, ""), "ArrowDown": ("ArrowDown", "ArrowDown", 40, ""),
    "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37, ""), "ArrowRight": ("ArrowRight", "ArrowRight", 39, ""),
    "Space": (" ", "Space", 32, " "),
}

# Reads the page as text + links (what the agents get); runs in the page, returns a JSON-able value.
EXTRACT = r"""(() => {
  const root = document.querySelector('[role=main]') || document.body;
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const seen = new Set();
  const links = [];
  for (const a of root.querySelectorAll('a[href]')) {
    const href = a.href;
    if (!/^https:\/\//.test(href) || seen.has(href)) continue;
    seen.add(href);
    links.push({text: clean(a.innerText || a.getAttribute('aria-label')).slice(0, 300), href: href.slice(0, 600)});
    if (links.length >= 400) break;
  }
  const labels = [...document.querySelectorAll('[aria-label]')].map(e => e.getAttribute('aria-label') || '');
  // the account button: "Google Account: Name (address)", in the page's language ("Google Hesabı: ...")
  const withMail = labels.filter(s => /\([^()\s]+@[^()\s]+\)/.test(s));
  const acct = withMail.find(s => /^\s*Google\b/i.test(s)) || withMail[0] || '';
  return {url: location.href, title: document.title, text: (root.innerText || '').slice(0, 60000), links, account: acct};
})()"""

# An assignment's (or material's) page: EXTRACT plus its attachments. Classroom labels them "Attachment: <Type>: <name>"
# (in the page's language); the student's own work is the copy in the side panel ("Your work", <aside>), the teacher's
# materials are in the main column. Links back into Classroom and Google's own menus are not attachments.
DETAILS = r"""(() => {
  const base = EXTRACT_FN();
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const skip = /^https:\/\/(classroom\.google\.com|accounts\.google\.com|myaccount\.google\.com|support\.google\.com|policies\.google\.com|www\.google\.com\/intl|gsuite\.google\.com|workspace\.google\.com)\b/;
  const mine = new Set([...document.querySelectorAll('aside a[href]')].map(a => a.href));
  const seen = new Set();
  const items = [];
  for (const a of document.querySelectorAll('[role=main] a[href], aside a[href]')) {
    const href = a.href;
    if (!/^https:\/\//.test(href) || skip.test(href) || seen.has(href)) continue;
    seen.add(href);
    const label = clean(a.getAttribute('aria-label'));
    const lines = (a.innerText || '').split('\n').map(clean).filter(Boolean);
    items.push({label: label.slice(0, 300), text: lines.slice(0, 3).join(' | ').slice(0, 300), href: href.slice(0, 800),
                yours: mine.has(href)});
    if (items.length >= 60) break;
  }
  base.attachments = items;
  return base;
})()""".replace("EXTRACT_FN()", EXTRACT)

# Classroom's to-do pages as items (opened with ?hl=en so the texts are English): the group heading above each
# assignment ("This week", "No due date", ...), its link, and its <p> texts (title, class, due or "Posted ...").
TODO = r"""(() => {
  const out = [];
  let group = '';
  for (const n of document.querySelectorAll('h2, a[href*="/details"]')) {
    if (n.tagName === 'H2') { group = (n.innerText || '').trim().slice(0, 80); continue; }
    if (out.length >= 400) break;
    const ps = [...n.querySelectorAll('p')].map(p => (p.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 300));
    out.push({group, href: n.href.slice(0, 600), ps: ps.slice(0, 8)});
  }
  const labels = [...document.querySelectorAll('[aria-label]')].map(e => e.getAttribute('aria-label') || '');
  const withMail = labels.filter(s => /\([^()\s]+@[^()\s]+\)/.test(s));
  return {url: location.href, items: out, account: withMail.find(s => /^\s*Google\b/i.test(s)) || withMail[0] || ''};
})()"""

# One assignment's page (?hl=en): the student's buttons say whether it is turned in ("Unsubmit"/"Resubmit") or not
# ("Turn in"/"Mark as done"), the heading is its title.
STATUS = r"""(() => {
  const btns = [...document.querySelectorAll('button, [role=button]')]
    .map(e => (e.innerText || e.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim()).filter(s => s && s.length < 40);
  const h = document.querySelector('h1');
  const labels = [...document.querySelectorAll('[aria-label]')].map(e => e.getAttribute('aria-label') || '');
  const withMail = labels.filter(s => /\([^()\s]+@[^()\s]+\)/.test(s));
  return {url: location.href, buttons: btns.slice(0, 80), title: h ? (h.innerText || '').trim().slice(0, 300) : '',
          account: withMail.find(s => /^\s*Google\b/i.test(s)) || withMail[0] || ''};
})()"""

# Opens the collapsed groups of Classroom's to-do pages ("This week", "Later", ...) so their items are in the text.
EXPAND = r"""(() => {
  let n = 0;
  for (const h of document.querySelectorAll('h2')) {
    let box = h.parentElement, b = null;
    for (let i = 0; i < 3 && box && !b; i++, box = box.parentElement) b = box.querySelector('button[aria-expanded="false"]');
    if (b && n < 20) { try { b.click(); n++; } catch (e) {} }
  }
  return n;
})()"""


# -- attaching a file to an assignment as a draft (0.33) --------------------------------------------------------------
# Every click is element.click() on exactly one element that was just checked, never a screen position: "Turn in" /
# "Mark as done" sits right under "Add or create", and nothing here may ever press it. Pages are opened with ?hl=en.
ADD_MENU = r"""(() => {
  const e = [...document.querySelectorAll('aside button[aria-haspopup=menu]')]
    .filter(e => e.offsetParent && /^(add\s*)?Add or create$/.test(e.innerText.trim()));
  if (e.length !== 1) return false;
  e[0].click();
  return true;
})()"""
ADD_FILE = r"""(() => {
  const e = [...document.querySelectorAll('[role=menuitem]')]
    .filter(e => e.offsetParent && /^attach_file\s*File$/.test(e.innerText.trim()));
  if (e.length !== 1) return false;
  e[0].click();
  return true;
})()"""
# The student's own attachments ("Your work" panel); "Assigned"/"Missing" is the panel's text.
MINE = r"""(() => [...document.querySelectorAll('aside a[href]')].filter(a => /^https:\/\/(drive|docs)\.google\.com\//.test(a.href))
  .map(a => ({label: ((a.getAttribute('aria-label') || '') + ' ' + (a.innerText || '')).replace(/\s+/g, ' ').trim().slice(0, 600),
              href: a.href.slice(0, 800)})).slice(0, 60))()"""
# These run in Google's file picker (an isolated world of its frame).
# The picker draws itself, then (within ~0.4 s) throws that away and draws itself again: a file given to the first copy
# is uploaded to Drive but never handed to Classroom (the bug of 0.33.0/0.33.1). So: mark the input, and go on only when
# the same marked input has been there for PICKER_QUIET seconds. "" = not ready.
PICKER_READY = r"""(() => {
  const i = document.querySelectorAll('input[type=file]');
  if (document.readyState !== 'complete' || i.length !== 1) return '';
  return i[0].trId = i[0].trId || String(Math.random());
})()"""
PICKER_QUIET = 4.0
# "Browse" is pressed like a person would (its file chooser is intercepted).
PICKER_BROWSE = r"""(() => {
  const e = document.getElementById('uploadButtonId');
  if (!e || !e.offsetParent || e.innerText.trim() !== 'Browse') return false;
  e.click();
  return true;
})()"""
PICKER_FILE = r"""function (name, type) {
  if (!globalThis.trParts || !globalThis.trParts.length) return false;
  const parts = globalThis.trParts.map(b => Uint8Array.from(atob(b), c => c.charCodeAt(0)));
  globalThis.trParts = [];
  const dt = new DataTransfer();
  dt.items.add(new File(parts, name, {type}));
  this.files = dt.files;
  this.dispatchEvent(new Event('input', {bubbles: true}));
  this.dispatchEvent(new Event('change', {bubbles: true}));
  return true;
}"""
PICKER_ADD = r"""(() => {
  const e = [...document.querySelectorAll('button, [role=button]')]
    .filter(e => e.offsetParent && !e.disabled && e.getAttribute('aria-disabled') !== 'true' && e.innerText.trim() === 'Add');
  if (e.length !== 1) return false;
  e[0].click();
  return true;
})()"""
ASSIGNMENT_URL = re.compile(r"^https://classroom\.google\.com/u/0/c/[A-Za-z0-9_=-]{1,100}/a/[A-Za-z0-9_=-]{1,100}/details\?hl=en$")


class BrowserError(Exception):
    """A readable reason; never contains the relay token or typed text."""


class Cdp:
    """A minimal CDP client over one WebSocket (browser target, flat sessions)."""

    def __init__(self, ws):
        self.ws = ws
        self._ids = itertools.count(1)
        self._wait: dict[int, asyncio.Future] = {}
        self.events: asyncio.Queue = asyncio.Queue(maxsize=200)
        self._reader = asyncio.create_task(self._read())

    @property
    def closed(self) -> bool:
        return self._reader.done()

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                mid = msg.get("id")
                if mid is not None:
                    fut = self._wait.pop(mid, None)
                    if fut and not fut.done():
                        fut.set_result(msg)
                elif not self.events.full():
                    self.events.put_nowait(msg)
        except Exception:
            pass
        finally:
            for fut in self._wait.values():
                if not fut.done():
                    fut.set_exception(BrowserError("the browser connection closed"))
            self._wait.clear()

    async def call(self, method: str, params: dict | None = None, session: str | None = None,
                   timeout: float = 30) -> dict:
        if self.closed:
            raise BrowserError("the browser connection closed")
        mid = next(self._ids)
        fut = asyncio.get_running_loop().create_future()
        self._wait[mid] = fut
        msg: dict[str, Any] = {"id": mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        try:
            await self.ws.send(json.dumps(msg))
            res = await asyncio.wait_for(fut, timeout)
        except TimeoutError as e:
            raise BrowserError(f"the browser did not answer ({method})") from e
        finally:
            self._wait.pop(mid, None)
        if "error" in res:
            raise BrowserError(f"browser: {str(res['error'].get('message', 'error'))[:200]}")
        return res.get("result") or {}

    async def close(self) -> None:
        self._reader.cancel()
        try:
            await self.ws.close()
        except Exception:
            pass


class GoogleBrowser:
    def __init__(self, url: str = "", token_file: str = "", connector=None, clock=time.monotonic):
        self.url = url or os.environ.get("TELEROUTER_BROWSER_URL", DEFAULT_URL)
        self.token_file = token_file or os.environ.get("TELEROUTER_BROWSER_TOKEN_FILE", DEFAULT_TOKEN_FILE)
        self.connector = connector                     # tests: async (url, headers) -> websocket-like
        self.clock = clock
        self.cdp: Cdp | None = None
        self.session = ""                              # flat session id of the one tab
        self.lock = asyncio.Lock()
        self.screen_used = -1e9
        self._shot: tuple[float, bytes] = (-1e9, b"")
        self.poll = 0.5                                # seconds between "has the page settled?" checks (tests: 0)

    # -- connection -----------------------------------------------------------------------------------------
    def configured(self) -> bool:
        return os.path.isfile(self.token_file)

    def _token(self) -> str:
        try:
            with open(self.token_file, encoding="ascii") as f:
                tok = f.read().strip()
        except OSError as e:
            raise BrowserError("the built-in browser is not set up (start the telerouter-browser container: "
                               "COMPOSE_PROFILES=browser, see the README)") from e
        if not re.fullmatch(r"[0-9a-f]{32,128}", tok):
            raise BrowserError("the browser's relay token file is invalid")
        return tok

    async def _connect(self) -> Cdp:
        if self.cdp and not self.cdp.closed:
            return self.cdp
        headers = {"Authorization": f"Bearer {self._token()}"}
        try:
            if self.connector:
                ws = await self.connector(self.url, headers)
            else:
                from websockets.asyncio.client import connect
                ws = await connect(self.url, additional_headers=headers, max_size=MAX_MSG, open_timeout=10,
                                   ping_interval=30)
        except BrowserError:
            raise
        except Exception as e:
            raise BrowserError(f"cannot reach the built-in browser ({type(e).__name__}); is the telerouter-browser "
                               "container running?") from e
        self.cdp = Cdp(ws)
        self.session = ""
        return self.cdp

    async def _tab(self) -> tuple[Cdp, str]:
        cdp = await self._connect()
        if self.session:
            return cdp, self.session
        targets = (await cdp.call("Target.getTargets")).get("targetInfos") or []
        pages = [t for t in targets if t.get("type") == "page"]
        page = pages[0] if pages else None
        for extra in pages[1:]:                    # a restored session can bring more tabs: keep exactly one
            try:
                await cdp.call("Target.closeTarget", {"targetId": extra["targetId"]})
            except BrowserError:
                pass
        tid = page["targetId"] if page else (await cdp.call("Target.createTarget", {"url": "about:blank"}))["targetId"]
        self.session = (await cdp.call("Target.attachToTarget", {"targetId": tid, "flatten": True}))["sessionId"]
        for m in ("Page.enable", "Runtime.enable"):
            await cdp.call(m, session=self.session)
        return cdp, self.session

    async def _do(self, method: str, params: dict | None = None, timeout: float = 30) -> dict:
        for attempt in (0, 1):
            cdp, sid = await self._tab()
            try:
                return await cdp.call(method, params, sid, timeout)
            except BrowserError as e:
                if attempt or not ("closed" in str(e) or "session" in str(e).lower() or "target" in str(e).lower()):
                    raise
                self.session = ""                        # the tab or the connection went away: once more, fresh
                if cdp.closed:
                    self.cdp = None
        raise BrowserError("browser unavailable")

    async def eval(self, expr: str, timeout: float = 20) -> Any:
        res = await self._do("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True},
                             timeout)
        if res.get("exceptionDetails"):
            raise BrowserError("the page refused the script")
        return (res.get("result") or {}).get("value")

    # -- the owner's live screen -----------------------------------------------------------------------------
    async def screenshot(self) -> bytes:
        now = self.clock()
        self.screen_used = now                         # the owner is looking at it: agents wait
        if now - self._shot[0] < 0.25:
            return self._shot[1]
        async with self.lock:
            res = await self._do("Page.captureScreenshot", {"format": "jpeg", "quality": 70}, 15)
        data = base64.b64decode(res.get("data", ""))
        self._shot = (self.clock(), data)
        return data

    async def state(self) -> dict:
        async with self.lock:
            v = await self.eval("({url: location.href, title: document.title})", 10)
        url = str((v or {}).get("url", ""))
        return {"url": url[:500], "title": str((v or {}).get("title", ""))[:200]}

    async def _viewport(self) -> tuple[float, float]:
        m = await self._do("Page.getLayoutMetrics")
        vp = m.get("cssVisualViewport") or m.get("layoutViewport") or {}
        return float(vp.get("clientWidth") or 1280), float(vp.get("clientHeight") or 800)

    async def act(self, kind: str, **a) -> None:
        """One input from the owner's screen. Coordinates are fractions (0-1) of the picture."""
        self.screen_used = self.clock()
        async with self.lock:
            if kind in ("click", "scroll"):
                w, h = await self._viewport()
                x, y = _frac(a.get("x")) * w, _frac(a.get("y")) * h
                if kind == "click":
                    await self._do("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
                    for t in ("mousePressed", "mouseReleased"):
                        await self._do("Input.dispatchMouseEvent", {"type": t, "x": x, "y": y, "button": "left",
                                                                    "clickCount": 1})
                else:
                    dy = max(-3000.0, min(3000.0, float(a.get("dy") or 0)))
                    await self._do("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": x, "y": y,
                                                                "deltaX": 0, "deltaY": dy})
            elif kind == "text":
                text = a.get("text")
                if not isinstance(text, str) or not text or len(text) > 2000 or "\x00" in text:
                    raise BrowserError("text: 1-2000 characters")
                await self._do("Input.insertText", {"text": text})
            elif kind == "key":
                k = KEYS.get(str(a.get("key")))
                if not k:
                    raise BrowserError("unknown key")
                down = {"type": "keyDown" if k[3] else "rawKeyDown", "key": k[0], "code": k[1],
                        "windowsVirtualKeyCode": k[2], "nativeVirtualKeyCode": k[2]}
                if k[3]:
                    down["text"] = k[3]
                await self._do("Input.dispatchKeyEvent", down)
                await self._do("Input.dispatchKeyEvent", {"type": "keyUp", "key": k[0], "code": k[1],
                                                          "windowsVirtualKeyCode": k[2]})
            elif kind == "go":
                where = str(a.get("place"))
                if where == "back":
                    await self.eval("history.back()", 10)
                elif where == "reload":
                    await self._do("Page.reload")
                elif where in PLACES:
                    await self._do("Page.navigate", {"url": PLACES[where]})
                else:
                    raise BrowserError("unknown place")
            else:
                raise BrowserError("unknown action")
        self._shot = (-1e9, b"")

    async def sign_out(self) -> None:
        """Forgets every cookie (and so the Google sign-in) of the browser."""
        async with self.lock:
            await self._do("Network.clearBrowserCookies")
            await self._do("Page.navigate", {"url": "about:blank"})

    # -- reading pages for agents ----------------------------------------------------------------------------
    async def read(self, url: str, expand: bool = False, max_wait: float = 20, script: str = EXTRACT) -> dict:
        if not re.match(r"^https://classroom\.google\.com/[A-Za-z0-9/_\-.=?&%]*$", url) or len(url) > 500:
            raise BrowserError("only classroom.google.com pages can be read")
        if self.clock() - self.screen_used < SCREEN_IDLE:
            raise BrowserError("the owner is using the browser's screen right now; try again in a minute or two")
        async with self.lock:
            for attempt in (0, 1):
                try:
                    return await self._load(url, expand, max_wait, script)
                except BrowserError as e:
                    # Now and then (~1 load in 40) Chromium stops answering scripts on a freshly loaded Classroom
                    # page; leaving the page for a blank one frees the tab, and the second load works.
                    if "did not answer" not in str(e):
                        raise
                    log.warning("the browser's page stopped answering; loading it again")
                    try:
                        await self._do("Page.navigate", {"url": "about:blank"}, 10)
                    except BrowserError:
                        pass
                    if attempt:
                        raise
        raise BrowserError("browser unavailable")

    async def _load(self, url: str, expand: bool, max_wait: float, script: str) -> dict:
        await self._do("Page.navigate", {"url": url}, 30)
        await self._settle(max_wait)
        check = READY.get(script)
        if check is None:                      # free text for agents: the settled page is enough
            if expand and await self.eval(EXPAND, 10):
                await asyncio.sleep(self.poll)
                await self._settle(8)
            page = await self.eval(script, 20) or {}
        else:                                  # data (to-do lists, a status): wait until the answer itself is there
            page = await self._until(script, check, max_wait)
            if expand and await self.eval(EXPAND, 10):
                await asyncio.sleep(self.poll)
                page = await self._until(script, check, 10, at_least=len(page.get("items") or []))
        host = re.match(r"^https://([^/]+)", str(page.get("url", "")))
        if not host or host[1] != "classroom.google.com":
            raise BrowserError("the built-in browser is not signed in to Google Classroom; the owner must sign in "
                               "again under MCP access → Google Classroom (built-in browser)")
        return page

    # -- files behind the Google sign-in (homework attachments) ---------------------------------------------------
    async def fetch(self, url: str, max_bytes: int = 25 * 1024 * 1024) -> tuple[int, dict, bytes]:
        """Downloads a Google Drive / Docs file with the browser's Google sign-in (CDP Network.loadNetworkResource,
        no navigation): (HTTP status, lower-case headers, body). Only docs.google.com and drive.google.com; Google
        redirects to its own download hosts itself."""
        if not FETCH_URL.match(url) or len(url) > 800:
            raise BrowserError("only Google Drive and Docs files can be downloaded")
        if self.clock() - self.screen_used < SCREEN_IDLE:
            raise BrowserError("the owner is using the browser's screen right now; try again in a minute or two")
        async with self.lock:
            tree = await self._do("Page.getFrameTree")
            fid = ((tree.get("frameTree") or {}).get("frame") or {}).get("id")
            if not fid:
                raise BrowserError("the browser has no page open")
            res = (await self._do("Network.loadNetworkResource", {
                "frameId": fid, "url": url, "options": {"disableCache": True, "includeCredentials": True}}, 60)
                   ).get("resource") or {}
            if not res.get("success"):
                raise BrowserError(f"the download failed ({str(res.get('netErrorName') or 'error')[:60]})")
            status = int(res.get("httpStatusCode") or 0)
            headers = {str(k).lower(): str(v)[:500] for k, v in (res.get("headers") or {}).items()}
            stream, chunks, size = res.get("stream"), [], 0
            if stream:
                try:
                    while True:
                        c = await self._do("IO.read", {"handle": stream, "size": 1 << 20}, 60)
                        d = c.get("data") or ""
                        b = base64.b64decode(d) if c.get("base64Encoded") else d.encode("utf-8")
                        size += len(b)
                        if size > max_bytes:
                            raise BrowserError(f"the file is larger than {max_bytes // (1024 * 1024)} MB")
                        chunks.append(b)
                        if c.get("eof"):
                            break
                finally:
                    try:
                        await self._do("IO.close", {"handle": stream}, 10)
                    except BrowserError:
                        pass
        return status, headers, b"".join(chunks)

    # -- a draft attachment (never turns anything in) -----------------------------------------------------------------
    async def attach(self, url: str, email: str, name: str, mime: str, data: bytes, max_wait: float = 120) -> dict:
        """Attaches one file to an assignment's "Your work" through Classroom's own file picker and leaves it there
        as a draft: {title, attached: [...]}. Nothing is changed when the work is already turned in, the browser is
        signed in as someone else, or a file of that name is already attached."""
        if not ASSIGNMENT_URL.match(url):
            raise BrowserError("not an assignment's page")
        if self.clock() - self.screen_used < SCREEN_IDLE:
            raise BrowserError("the owner is using the browser's screen right now; try again in a minute or two")
        async with self.lock:
            try:
                return await self._attach(url, email, name, mime, data, max_wait)
            finally:                              # leave the page (and a half-open picker) behind
                try:
                    await self._do("Page.setInterceptFileChooserDialog", {"enabled": False}, 10)
                except BrowserError:
                    pass
                try:
                    await self._do("Page.navigate", {"url": "about:blank"}, 10)
                except BrowserError:
                    try:                          # "Leave site?"
                        await self._do("Page.handleJavaScriptDialog", {"accept": True}, 5)
                    except BrowserError:
                        pass

    async def _work(self, url: str, email: str) -> tuple[dict, list[dict]]:
        page = await self._load(url, False, 20, STATUS)
        if account_email(str(page.get("account", ""))) != email:
            raise BrowserError(f"the built-in browser is not signed in as {email}")
        return page, await self.eval(MINE) or []

    async def _attach(self, url: str, email: str, name: str, mime: str, data: bytes, max_wait: float) -> dict:
        page, mine = await self._work(url, email)
        if {str(b).strip().lower() for b in page.get("buttons") or []} & TURNED_IN_BUTTONS:
            raise BrowserError("this assignment is already turned in; the owner must unsubmit it first")
        if any(_has_name(m, name) for m in mine):
            raise BrowserError(f"a file named {name} is already attached to this assignment; use another filename, or "
                               "ask the owner to remove it in Classroom")
        if not await self._try(lambda: self.eval(ADD_MENU), 10):
            raise BrowserError("this assignment takes no files (Classroom shows no \"Add or create\" button)")
        if not await self._try(lambda: self.eval(ADD_FILE), 10):
            raise BrowserError("Classroom's \"File\" menu entry was not found; nothing was attached")
        ctx = await self._try(self._picker, 30)
        if not ctx:
            raise BrowserError("Google's file picker did not open; nothing was attached")
        b64 = [base64.b64encode(data[i:i + 3 * (1 << 20)]).decode() for i in range(0, len(data), 3 * (1 << 20))]
        await self._in_picker(ctx, "globalThis.trParts = []; true")
        for part in b64:
            await self._in_picker(ctx, f"globalThis.trParts.push('{part}'); true")
        if not await self._choose(ctx, name, mime):
            raise BrowserError("Google's file picker did not take the file; nothing was attached")

        before = {m.get("href") for m in mine}

        async def saved():                        # (Drive may be set to convert uploads, which drops the extension)
            new = [m for m in await self.eval(MINE) or [] if m.get("href") not in before]
            return any(_has_name(m, name) or _has_name(m, name.rpartition(".")[0]) for m in new)

        async def done():
            if await saved():
                return True
            try:                                  # the picker closes itself, or wants its "Add" button
                await self._in_picker(ctx, PICKER_ADD)
            except BrowserError:
                pass
            return False
        seen = await self._try(done, max_wait)
        page, _ = await self._work(url, email)        # a fresh load: is it really saved, and still not turned in?
        if not await self._try(saved, 8):
            raise BrowserError("the upload did not show up on the assignment" + (" after a reload" if seen else
                               " in time") + "; look at the assignment in Classroom before trying again (the file may "
                               "be in the account's Google Drive)")
        return {"title": str(page.get("title", ""))[:300], "buttons": page.get("buttons") or [],
                "attached": [str(m.get("label", ""))[:300] for m in await self.eval(MINE) or []]}

    async def _try(self, fn, max_wait: float):
        for _ in range(max(1, int(max_wait / 0.5))):
            v = await fn()
            if v:
                return v
            await asyncio.sleep(self.poll)
        return None

    async def _picker(self) -> int | None:
        tree = (await self._do("Page.getFrameTree")).get("frameTree") or {}
        frames = [c.get("frame") or {} for c in tree.get("childFrames") or []]
        ids = [f["id"] for f in frames if re.match(r"^https://(drive|docs)\.google\.com/picker\b", str(f.get("url", "")))]
        if len(ids) != 1:
            return None
        try:
            ctx = (await self._do("Page.createIsolatedWorld", {"frameId": ids[0], "worldName": "telerouter"})
                   )["executionContextId"]
            mark = await self._in_picker(ctx, PICKER_READY)
            for _ in range(int(PICKER_QUIET / 0.5)):
                if not mark:
                    return None
                await asyncio.sleep(self.poll)
                if await self._in_picker(ctx, PICKER_READY) != mark:
                    return None
            return ctx if mark else None
        except BrowserError:                      # still loading
            return None

    async def _choose(self, ctx: int, name: str, mime: str) -> bool:
        """Presses the picker's "Browse" and answers the file chooser it opens with the prepared file."""
        await self._do("Page.setInterceptFileChooserDialog", {"enabled": True})
        cdp = self.cdp
        while not cdp.events.empty():
            cdp.events.get_nowait()
        if not await self._in_picker(ctx, PICKER_BROWSE):
            return False

        async def opened() -> int:
            while True:
                e = await cdp.events.get()
                if e.get("method") == "Page.fileChooserOpened":
                    return (e.get("params") or {}).get("backendNodeId") or 0
        try:
            node = await asyncio.wait_for(opened(), 10)
        except TimeoutError:
            return False
        obj = (await self._do("DOM.resolveNode", {"backendNodeId": node, "executionContextId": ctx})).get("object") or {}
        res = await self._do("Runtime.callFunctionOn", {
            "objectId": obj.get("objectId", ""), "functionDeclaration": PICKER_FILE, "returnByValue": True,
            "arguments": [{"value": name}, {"value": mime}]}, 60)
        return not res.get("exceptionDetails") and (res.get("result") or {}).get("value") is True

    async def _in_picker(self, ctx: int, expr: str) -> Any:
        res = await self._do("Runtime.evaluate", {"expression": expr, "returnByValue": True, "contextId": ctx,
                                                  "userGesture": True}, 60)
        if res.get("exceptionDetails"):
            raise BrowserError("Google's file picker refused the script")
        return (res.get("result") or {}).get("value")

    async def _until(self, script: str, check, max_wait: float, at_least: int = 0) -> dict:
        """Runs `script` until `check(page)` says the answer is real and the same 3 times in a row. Classroom draws
        its menus first and fetches the lists afterwards, so a quiet page is not yet a finished one (an assignment
        missing from a half-drawn list kept a finished homework open in Calendula). Gives up after max_wait and
        returns the last answer."""
        tries = max(3, int(max_wait / 0.5))
        last, same, page = None, 0, {}
        for _ in range(tries):
            page = await self.eval(script, 20) or {}
            good, sig = check(page, at_least)
            same = same + 1 if sig == last else 0
            last = sig
            if good and same >= 2:
                break
            await asyncio.sleep(self.poll)
        return page

    async def _settle(self, max_wait: float) -> None:
        """Waits until the page has loaded and its text stopped changing (Classroom renders after the load)."""
        deadline = self.clock() + max_wait
        last, same = -1, 0
        await asyncio.sleep(self.poll)
        while self.clock() < deadline:
            try:
                v = await self.eval("document.readyState + '|' + (document.body ? document.body.innerText.length : 0)"
                                    , 5)
            except BrowserError:
                v = "loading|0"
            ready, _, n = str(v).partition("|")
            n = int(n) if n.isdigit() else 0
            if ready == "complete" and n == last and n > 0:
                same += 1
                if same >= 3:
                    return
            else:
                same = 0
            last = n
            await asyncio.sleep(self.poll)


TURNED_IN_BUTTONS = {"unsubmit", "resubmit", "undo turn in", "unsubmit assignment"}
STATUS_BUTTONS = TURNED_IN_BUTTONS | {"turn in", "mark as done", "hand in", "submit"}


def _has_name(item: Any, name: str) -> bool:
    """Is it that file? The label holds the whole name ("Attachment: PDF: essay.pdf essay.pdf PDF")."""
    label = str(item.get("label", "")) if isinstance(item, dict) else ""
    label, name = (unicodedata.normalize("NFC", s) for s in (label, name))
    return re.search(r"(?:^|[\s:])" + re.escape(name) + r"(?=\s|$)", label) is not None


def _todo_ready(page: dict, at_least: int = 0) -> tuple[bool, Any]:
    items = page.get("items") or []
    sig = tuple(sorted(str(i.get("href", "")) for i in items if isinstance(i, dict)))
    return len(items) > 0 and len(items) >= at_least, sig


def _status_ready(page: dict, at_least: int = 0) -> tuple[bool, Any]:
    btns = {str(b).strip().lower() for b in page.get("buttons") or []}
    found = tuple(sorted(btns & STATUS_BUTTONS))
    return bool(found), found


READY = {TODO: _todo_ready, STATUS: _status_ready}


def _frac(v: Any) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError) as e:
        raise BrowserError("invalid position") from e
    if not 0 <= f <= 1:
        raise BrowserError("invalid position")
    return f


def account_email(label: str) -> str:
    m = re.search(r"\(?([^\s()<>]+@[^\s()<>]+\.[A-Za-z]{2,})\)?", label or "")
    return m.group(1).lower() if m else ""
