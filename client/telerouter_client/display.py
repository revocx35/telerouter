"""Smart display: a full-screen page that shows the conversation on this speaker.

`telerouter-client run --display 8770` serves a small page on 127.0.0.1:8770 for a kiosk browser on the same
machine (e.g. a wall screen): a clock while idle, and during a turn what was heard ("You") and what the agent
answered, with the listening / thinking / speaking state - like the phone app's assistant sheet.

The data comes from the speaker's own WebSocket session (hello `"transcript": true`, the server's `state` and
`transcript` messages); nothing else is fetched. The listener is loopback-only and read-only:

* it binds only to a loopback address (transcripts are private: no plain-HTTP LAN listener),
* the Host header must name that loopback address (DNS rebinding: a web page elsewhere can't read it),
* GET/HEAD only, 8 KiB request head, 5 s to send it, at most 8 open connections / 4 event streams,
* strict CSP (no inline script or style), the page builds its DOM with textContent only.

Home screen (client 0.12, server 0.23): the server sends the screen's settings and layout (`display` message:
clock position/size/font, sections showing a website, a VNC server, a scheduled task's last summary or (client
0.15, server 0.30) a Calendula agenda or (client 0.19, server 0.45) the usage of Claude Code and Codex, which the
server reads and sends as plain data). Website
sections are frames: only their origins are allowed (`frame-src`), sandboxed, no referrer. VNC and camera (RTSP)
sections are viewed by this client itself (vnc.py, camera.py) and handed to the page as PNG/JPEG pictures on
`/feed/<section id>`; their credentials never reach the page. The VNC
password never reaches the page. The page reports its size on `/size` so the editor in the web UI can match it.

Call approval (client 0.17, server 0.35): when an agent asks the owner's OK to call someone, the server sends the
question (`approval`); the page shows it with Yes / No. The one state-changing request this listener takes is
`POST /approval` with {id, token, answer}: it must carry the per-question random token the page got over `/events`,
an Origin of this listener and `Content-Type: application/json` (so a web page elsewhere can neither read the token
nor send a simple cross-site POST); the body is at most 512 bytes. The answer goes to the server over the client's
own authenticated WebSocket, where the token is checked again.
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import shlex
import subprocess
import time
import re
from urllib.parse import parse_qs, urlsplit

log = logging.getLogger("telerouter_client")

MAX_HEAD = 8192
MAX_CONNS = 8
MAX_STREAMS = 4
KEEP_TURNS = 6
KEEPALIVE_S = 15.0
ON_LISTEN_MIN_GAP_S = 5.0
MAX_PANELS = 12
PANEL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
ORIGIN_RE = re.compile(r"^https?://[A-Za-z0-9.\-\[\]:]{1,300}$")


def frame_origin(url: str) -> str:
    """The origin of a website section's address for frame-src ("" if it is not a plain http(s) URL)."""
    try:
        u = urlsplit(str(url))
    except ValueError:
        return ""
    if u.scheme not in ("http", "https") or not u.hostname or "@" in u.netloc:
        return ""
    origin = f"{u.scheme}://{u.netloc}"
    return origin if ORIGIN_RE.match(origin) else ""


def _num(v, lo: float, hi: float, default: float) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return default if f != f else min(hi, max(lo, f))


def clean_screen(sc) -> dict | None:
    """What the page may see of the server's screen: no VNC/camera credentials; numbers clamped, kinds known."""
    if not isinstance(sc, dict):
        return None
    clock = sc.get("clock") if isinstance(sc.get("clock"), dict) else {}
    out = {
        "background": str(sc.get("background") or "#05080f")[:7], "accent": str(sc.get("accent") or "#5aa2ff")[:7],
        "header": sc.get("header") is not False, "conversation": sc.get("conversation") is not False,
        "idle_after_s": _num(sc.get("idle_after_s"), 5, 3600, 45),
        "clock": {"show": clock.get("show") is not False, "x": _num(clock.get("x"), 0, 100, 50),
                  "y": _num(clock.get("y"), 0, 100, 45), "size": _num(clock.get("size"), 2, 60, 22),
                  "weight": int(_num(clock.get("weight"), 100, 900, 200)),
                  "color": str(clock.get("color") or "#e8eef8")[:7], "seconds": clock.get("seconds") is True,
                  "hour12": clock.get("hour12") is True, "date": clock.get("date") is not False},
        "panels": [],
    }
    for p in (sc.get("panels") or [])[:MAX_PANELS]:
        if not isinstance(p, dict) or p.get("kind") not in ("web", "vnc", "rtsp", "task", "calendar", "usage"):
            continue
        pid = str(p.get("id") or "")
        if not PANEL_ID_RE.match(pid):
            continue
        q = {"id": pid, "kind": p["kind"], "title": str(p.get("title") or "")[:64],
             "x": _num(p.get("x"), 0, 100, 0), "y": _num(p.get("y"), 0, 100, 0),
             "w": _num(p.get("w"), 3, 100, 30), "h": _num(p.get("h"), 3, 100, 30),
             "font_size": _num(p.get("font_size"), 0.8, 10, 2.4)}
        if p["kind"] == "web":
            if not frame_origin(p.get("url") or ""):
                continue
            q.update(url=str(p["url"])[:2000], refresh_minutes=_num(p.get("refresh_minutes"), 0, 1440, 0),
                     zoom=_num(p.get("zoom"), 25, 400, 100))
        elif p["kind"] in ("vnc", "rtsp"):
            q.update(fps=_num(p.get("fps"), 0.2, 10, 2), fit=p.get("fit") if p.get("fit") in ("contain", "cover", "fill")
                     else "contain")
        elif p["kind"] == "calendar":
            q.update(days=int(_num(p.get("days"), 1, 31, 7)), show_todo=p.get("show_todo") is not False,
                     view="month" if p.get("view") == "month" else "agenda")
        elif p["kind"] == "usage":
            q.update(usage_show=p.get("usage_show") if p.get("usage_show") in ("limits", "history") else "both")
        else:
            q.update(task_id=str(p.get("task_id") or "")[:32])
        out["panels"].append(q)
    return out


def _s(v, n: int) -> str:
    return str(v)[:n] if isinstance(v, (str, int, float)) and not isinstance(v, bool) else ""


def _color(v) -> str:
    return v if isinstance(v, str) and re.match(r"^#[0-9a-fA-F]{6}$", v) else ""


def clean_calendars(cals) -> dict:
    """The server's agenda per calendar section, reduced to the plain fields the page draws."""
    out = {}
    for k, v in list(cals.items())[:MAX_PANELS] if isinstance(cals, dict) else []:
        if not isinstance(v, dict) or not PANEL_ID_RE.match(str(k)):
            continue
        days = []
        for d in (v.get("days") or [])[:42] if isinstance(v.get("days"), list) else []:
            if not isinstance(d, dict) or not re.match(r"^\d{4}-\d{2}-\d{2}$", str(d.get("date") or "")):
                continue
            items = [{"kind": x.get("kind") if x.get("kind") in ("event", "task", "deadline") else "event",
                      "title": _s(x.get("title"), 200), "time": _s(x.get("time"), 5), "end": _s(x.get("end"), 5),
                      "calendar": _s(x.get("calendar"), 60), "color": _color(x.get("color")),
                      "location": _s(x.get("location"), 100), "all_day": x.get("all_day") is True,
                      "done": x.get("done") is True, "continued": x.get("continued") is True}
                     for x in (d.get("items") or [])[:200] if isinstance(x, dict)]
            days.append({"date": d["date"], "items": items})
        todo = [{"title": _s(x.get("title"), 200), "color": _color(x.get("color")), "calendar": _s(x.get("calendar"), 60),
                 "deadline": _s(x.get("deadline"), 16)}
                for x in (v.get("todo") or [])[:30] if isinstance(v.get("todo"), list) and isinstance(x, dict)]
        out[str(k)] = {"status": _s(v.get("status"), 20), "error": _s(v.get("error"), 300),
                       "server": _s(v.get("server"), 64), "today": _s(v.get("today"), 10), "now": _s(v.get("now"), 16),
                       "month": _s(v.get("month"), 7) if re.match(r"^\d{4}-\d{2}$", _s(v.get("month"), 7)) else "",
                       "days": days, "todo": todo}
    return out


def _ms(v) -> int | None:
    return int(v) if type(v) in (int, float) and 0 < v < 1e14 else None


def clean_usage(usage) -> dict:
    """The server's usage per section, reduced to the plain fields the page draws."""
    def rows(v, n):
        return [x for x in v[:n] if isinstance(x, dict)] if isinstance(v, list) else []

    def tool(x):
        return {"provider": x["provider"], "name": _s(x.get("name"), 40)}

    out = {}
    for k, v in list(usage.items())[:MAX_PANELS] if isinstance(usage, dict) else []:
        if not isinstance(v, dict) or not PANEL_ID_RE.match(str(k)):
            continue
        accounts, history = None, None
        if isinstance(v.get("accounts"), list):
            accounts = [{**tool(a), "plan": _s(a.get("plan"), 60), "credits": int(_num(a.get("credits"), 0, 99, 0)),
                         "stale": a.get("stale") is True, "error": _s(a.get("error"), 200),
                         "windows": [{"label": _s(w.get("label"), 60), "used": _num(w.get("used"), 0, 100, 0),
                                      "resets_at": _ms(w.get("resets_at")), "minutes": _ms(w.get("minutes"))}
                                     for w in rows(a.get("windows"), 8)]}
                        for a in rows(v["accounts"], 8) if a.get("provider") in ("codex", "claude", "antigravity")]
        h = v.get("history")
        if isinstance(h, dict):
            ends = {e: h.get(e) if _ms(h.get(e)) or re.match(r"^\d{4}-\d{2}-\d{2}$", _s(h.get(e), 11)) else None
                    for e in ("first", "last")}
            history = {**ends, "days": int(_num(h.get("days"), 1, 90, 7)),
                       "metric": "tokens" if h.get("metric") == "tokens" else "cost",
                       "tools": [{**tool(t), "cost": _num(t.get("cost"), 0, 1e12, 0), "tokens": _num(t.get("tokens"), 0, 1e18, 0),
                                  "unpriced": t.get("unpriced") is True,
                                  "series": [_num(x, 0, 1e18, 0) for x in t["series"][:90]]
                                  if isinstance(t.get("series"), list) else []}
                                 for t in rows(h.get("tools"), 3) if t.get("provider") in ("codex", "claude", "antigravity")]}
        out[str(k)] = {"enabled": v.get("enabled") is True, "accounts": accounts, "history": history}
    return out


def loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def parse_listen(spec: str) -> tuple[str, int]:
    """"8770" | "127.0.0.1:8770" | "[::1]:8770" -> (host, port). Only loopback hosts are accepted."""
    spec = str(spec).strip()
    host = "127.0.0.1"
    if spec.startswith("["):
        host, _, rest = spec[1:].partition("]")
        port = rest.lstrip(":")
    elif spec.count(":") == 1:
        host, port = spec.split(":")
    else:
        port = spec
    try:
        p = int(port)
    except ValueError:
        raise ValueError(f"display: bad port in {spec!r}") from None
    if not 1 <= p <= 65535:
        raise ValueError(f"display: bad port in {spec!r}")
    if not loopback(host):
        raise ValueError("display: only a loopback address is allowed (the page shows private transcripts)")
    return host, p


class Display:
    """Holds what the screen shows and pushes changes to the open pages (Server-Sent Events)."""

    def __init__(self, host: str = "127.0.0.1", port: int = 8770, on_listen: str = ""):
        self.host, self.port = host, port
        self.on_listen = shlex.split(on_listen) if on_listen else []
        self._last_on_listen = 0.0
        self.name = ""
        self.assistant = ""
        self.connected = False
        self.state = "offline"
        self.turns: list[dict] = []
        self.partial = ""                     # the words so far while the person speaks
        self._streams: set[asyncio.Queue] = set()
        self._conns = 0
        self._server: asyncio.AbstractServer | None = None
        self.screen: dict | None = None          # what the page shows on the home screen (no secrets)
        self.font_family = ""
        self.tasks: dict = {}
        self.calendars: dict = {}
        self.usage: dict = {}
        self._feed_cfg: dict[str, tuple] = {}    # section id -> viewer key (with credentials): stays in this process
        self.feeds: dict = {}                    # section id -> VncViewer / RtspViewer (only while a page is open)
        self.size: tuple[int, int] | None = None
        self.on_size = None                      # callback(width, height): the session tells the server
        self.activities = {}
        self.approval: dict | None = None        # {id, question, token, until}: an agent asks to call someone
        self.on_approval = None                  # callback(id, token, answer): the session tells the server
        names = {host, "localhost", "127.0.0.1", "[::1]"} if loopback(host) else {host}
        self._hosts = {f"{n}:{port}" for n in names}

    # -- what the session reports -----------------------------------------------------------------
    def snapshot(self) -> dict:
        return {"type": "snapshot", "name": self.name, "assistant": self.assistant, "connected": self.connected,
                "state": self.state, "turns": self.turns, "partial": self.partial, "screen": self.screen, "font_family": self.font_family,
                "tasks": self.tasks, "calendars": self.calendars, "usage": self.usage, "frames": self.frame_origins(),
                "approval": self._approval_ev(), "activity": self.activity_rows()}

    # -- call approval -----------------------------------------------------------------------------
    def _approval_ev(self) -> dict | None:
        a = self.approval
        if a and time.time() >= a["until"]:
            self.approval = a = None
        if not a:
            return None
        return {"id": a["id"], "question": a["question"], "token": a["token"],
                "expires_in": max(1, int(a["until"] - time.time()))}

    def set_approval(self, msg: dict) -> None:
        aid, token = str(msg.get("id") or ""), str(msg.get("token") or "")
        if not PANEL_ID_RE.match(aid) or not re.match(r"^[A-Za-z0-9_-]{16,64}$", token):
            return
        self.approval = {"id": aid, "question": str(msg.get("question") or "")[:300], "token": token,
                         "until": time.time() + _num(msg.get("expires_in"), 1, 600, 300)}
        self._wake_screen(force=True)
        self._push({"type": "approval", "approval": self._approval_ev()})

    def clear_approval(self, aid: str) -> None:
        if self.approval and self.approval["id"] == str(aid):
            self.approval = None
            self._push({"type": "approval", "approval": None})

    def answer_approval(self, aid: str, token: str, answer: str) -> bool:
        a = self.approval
        if not a or answer not in ("yes", "no") or a["id"] != aid or time.time() >= a["until"] or \
                not hmac.compare_digest(a["token"].encode(), token.encode()) or self.on_approval is None:
            return False
        try:
            self.on_approval(aid, token, answer)
        except Exception:
            log.exception("display: could not send the answer")
            return False
        self.approval = None
        self._push({"type": "approval", "approval": None})
        return True

    def set_screen(self, msg: dict) -> None:
        """The server's `display` message: settings + home-screen layout (+ VNC/camera credentials, kept here)."""
        sc = msg.get("screen") if isinstance(msg, dict) else None
        self.screen = clean_screen(sc)
        ff = str(msg.get("font_family") or "")[:200]
        self.font_family = ff if re.match(r"^[A-Za-z0-9 ,\"'._-]*$", ff) else ""
        tasks = msg.get("tasks") if isinstance(msg.get("tasks"), dict) else {}
        self.tasks = {str(k)[:32]: {"name": str(v.get("name") or "")[:80], "status": str(v.get("status") or "")[:20],
                                    "ended": v.get("ended") if isinstance(v.get("ended"), (int, float)) else None,
                                    "text": str(v.get("text") or "")[:6000], "error": str(v.get("error") or "")[:300],
                                    "running": v.get("running") is True}
                      for k, v in list(tasks.items())[:MAX_PANELS] if isinstance(v, dict)}
        self.calendars = clean_calendars(msg.get("calendars"))
        self.usage = clean_usage(msg.get("usage"))
        cfg = {}
        for p in (sc.get("panels") or [])[:MAX_PANELS] if isinstance(sc, dict) else []:
            if not isinstance(p, dict) or not PANEL_ID_RE.match(str(p.get("id") or "")):
                continue
            fps = _num(p.get("fps"), 0.2, 10, 2)
            if p.get("kind") == "vnc" and p.get("host"):
                cfg[str(p["id"])] = ("vnc", str(p["host"])[:253], int(_num(p.get("port"), 1, 65535, 5900)),
                                     str(p.get("password") or "")[:64], fps)
            elif p.get("kind") == "rtsp" and re.match(r"^rtsps?://", str(p.get("rtsp_url") or "")):
                cfg[str(p["id"])] = ("rtsp", str(p["rtsp_url"])[:1300], str(p.get("username") or "")[:128],
                                     str(p.get("password") or "")[:256], fps)
        self._feed_cfg = cfg
        self._sync_feeds()
        self._push({"type": "screen", "screen": self.screen, "font_family": self.font_family, "tasks": self.tasks,
                    "calendars": self.calendars, "usage": self.usage, "frames": self.frame_origins()})

    def _sync_feeds(self) -> None:
        """Run a viewer per VNC/camera section while a page is open; stop the others."""
        want = self._feed_cfg if self._streams else {}
        for pid in list(self.feeds):
            if pid not in want or self.feeds[pid].key() != want[pid]:
                self.feeds.pop(pid).stop()
        if not want:
            return
        from .camera import RtspViewer
        from .vnc import VncViewer
        for pid, k in want.items():
            if pid not in self.feeds:
                v = VncViewer(*k[1:]) if k[0] == "vnc" else RtspViewer(*k[1:])
                self.feeds[pid] = v
                try:
                    v.start()
                except RuntimeError:                 # no running loop (unit tests that set a screen synchronously)
                    pass

    def frame_origins(self) -> list[str]:
        out = []
        for p in (self.screen or {}).get("panels", []):
            o = frame_origin(p.get("url") or "") if p.get("kind") == "web" else ""
            if o and o not in out:
                out.append(o)
        return out

    def set_name(self, name: str, assistant: str = "") -> None:
        name, assistant = str(name or "")[:80], str(assistant or "")[:80]
        if (name, assistant) != (self.name, self.assistant):
            self.name, self.assistant = name, assistant
            self._push({"type": "name", "name": name, "assistant": assistant})

    def activity_rows(self) -> list[dict]:
        """telerouter's own agents first (the newest on top), then T3 Code threads, those that wait for the owner first."""
        rows = list(self.activities.values())
        agents = [r for r in reversed(rows) if not r["t3"]]
        return agents + sorted((r for r in rows if r["t3"]), key=lambda r: not r["waiting"])

    def activity(self, msg):
        uid = str(msg.get("id", ""))[:32]
        t3 = msg.get("kind") == "t3"
        if msg.get("done") or not t3:            # a thread keeps its place when its state changes
            self.activities.pop(uid, None)
        if not msg.get("done"):
            text = str(msg.get("text", ""))[:80]
            self.activities[uid] = {"label": str(msg.get("label", ""))[:64], "text": text, "t3": t3,
                                    "waiting": text.startswith("Waiting")}
        self._push({"type": "activity", "activity": self.activity_rows()})

    def set_connected(self, up: bool) -> None:
        if up != self.connected:
            self.connected = up
            if not up:
                self.activities.clear()
                self.approval = None
            # the server sends `state` only when it changes, so a fresh connection starts out idle
            self.state = "idle" if up else "offline"
            self._push({"type": "connected", "connected": up, "state": self.state})

    def set_state(self, state: str) -> None:
        state = str(state or "")[:20]
        if state == self.state:
            return
        self.state = state
        if state == "listening":
            self._wake_screen()
        if state in ("idle", "offline"):
            self.partial = ""
        self._push({"type": "state", "state": state, "t": time.time()})

    def set_partial(self, text: str) -> None:
        """The words so far while the person speaks (replaced by the "user" transcript)."""
        if self.state != "listening":
            return
        text = str(text or "").strip()[:4000]
        if text != self.partial:
            self.partial = text
            self._push({"type": "partial", "text": text})

    def add_transcript(self, role: str, text: str) -> None:
        if role not in ("user", "assistant"):
            return
        text = str(text or "").strip()[:4000]
        if not text:
            return
        turn = {"role": role, "text": text, "t": time.time()}
        if role == "user":
            self.partial = ""
        self.turns = (self.turns + [turn])[-KEEP_TURNS:]
        self._push({"type": "transcript", **turn})

    def _wake_screen(self, force: bool = False) -> None:
        """Run the --display-on-listen command (e.g. switch the panel on) when a turn starts listening."""
        if not self.on_listen:
            return
        now = time.monotonic()
        if not force and now - self._last_on_listen < ON_LISTEN_MIN_GAP_S:
            return
        self._last_on_listen = now
        try:
            subprocess.Popen(self.on_listen, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as e:
            log.warning("display: --display-on-listen failed: %s", e)

    def _push(self, ev: dict) -> None:
        for q in list(self._streams):
            if q.full():                       # a stalled page: end its stream, it reconnects and gets a snapshot
                self._streams.discard(q)
                while not q.empty():
                    q.get_nowait()
                q.put_nowait(None)
                continue
            q.put_nowait(ev)

    # -- HTTP --------------------------------------------------------------------------------------
    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, self.host, self.port, limit=MAX_HEAD)
        log.info("smart display on http://%s:%d/", self.host if ":" not in self.host else f"[{self.host}]",
                 self.port)

    async def stop(self) -> None:
        for v in list(self.feeds.values()):
            v.stop()
        self.feeds.clear()
        if self._server:
            self._server.close()
            for q in list(self._streams):
                self._streams.discard(q)
                while not q.empty():
                    q.get_nowait()
                q.put_nowait(None)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._conns >= MAX_CONNS:
            writer.close()
            return
        self._conns += 1
        try:
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5.0)
            except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
                return
            lines = head.decode("latin-1").split("\r\n")
            parts = lines[0].split(" ")
            if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
                return await self._send(writer, 400, b"bad request")
            method, target = parts[0], parts[1]
            headers = {}
            for ln in lines[1:]:
                k, sep, v = ln.partition(":")
                if sep:
                    headers[k.strip().lower()] = v.strip()
            if headers.get("host", "") not in self._hosts:
                return await self._send(writer, 403, b"forbidden")
            path, _, query = target.partition("?")
            if method == "POST" and path == "/approval":
                return await self._approval_post(reader, writer, headers)
            if method not in ("GET", "HEAD"):
                return await self._send(writer, 405, b"method not allowed", extra={"Allow": "GET, HEAD"})
            if path == "/events" and method == "GET":
                return await self._events(writer)
            if path.startswith(("/feed/", "/vnc/")):
                return await self._feed(writer, path.split("/", 2)[2], query, method == "HEAD")
            if path == "/size":
                q = parse_qs(query[:200])
                self._report_size(q.get("w", [""])[0], q.get("h", [""])[0])
                return await self._send(writer, 204, b"")
            asset = ASSETS.get(path)
            if asset is None:
                return await self._send(writer, 404, b"not found")
            ctype, body = asset
            extra = None
            if path == "/" and self.frame_origins():
                extra = {"Content-Security-Policy": self._csp(" ".join(self.frame_origins()))}
            await self._send(writer, 200, body, ctype, head_only=method == "HEAD", extra=extra)
        finally:
            self._conns -= 1
            try:
                writer.close()
            except Exception:
                pass

    async def _approval_post(self, reader, writer, headers: dict) -> None:
        """Yes / No tapped on the page. Same-origin JSON only, with the question's token (see the module doc)."""
        if headers.get("origin", "") not in {f"http://{h}" for h in self._hosts}:
            return await self._send(writer, 403, b"forbidden")
        if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return await self._send(writer, 415, b"json only")
        try:
            n = int(headers.get("content-length", ""))
        except ValueError:
            return await self._send(writer, 411, b"length required")
        if not 0 < n <= 512:
            return await self._send(writer, 413, b"too large")
        try:
            body = json.loads(await asyncio.wait_for(reader.readexactly(n), 5.0))
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ValueError, ConnectionError):
            return await self._send(writer, 400, b"bad request")
        if not isinstance(body, dict):
            return await self._send(writer, 400, b"bad request")
        ok = self.answer_approval(str(body.get("id") or "")[:32], str(body.get("token") or "")[:64],
                                  str(body.get("answer") or ""))
        await self._send(writer, 204 if ok else 409, b"" if ok else b"no such question")

    def _report_size(self, w: str, h: str) -> None:
        try:
            size = (int(w), int(h))
        except ValueError:
            return
        if not all(100 <= v <= 16384 for v in size) or size == self.size:
            return
        self.size = size
        if self.on_size:
            try:
                self.on_size(*size)
            except Exception:
                log.exception("display: could not report the size")

    async def _feed(self, writer, pid: str, query: str, head_only: bool) -> None:
        v = self.feeds.get(pid)
        if v is None:
            return await self._send(writer, 404, b"not found")
        st = {"X-Feed-Status": v.status}
        if v.fb is None or v.seq == 0:
            body = json.dumps({"status": v.status, "error": v.error}).encode()
            return await self._send(writer, 503, body, "application/json", head_only, st)
        since = parse_qs(query[:100]).get("since", [""])[0]
        if since == str(v.seq):
            return await self._send(writer, 204, b"", extra={**st, "X-Seq": str(v.seq)})
        seq, img, ctype = await v.image()
        await self._send(writer, 200, img, ctype, head_only, {**st, "X-Seq": str(seq)})

    @staticmethod
    def _csp(frames: str = "") -> str:
        return ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' blob:; "
                + (f"frame-src {frames}; " if frames else "")
                + "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")

    @staticmethod
    def _headers(status: int, ctype: str, length: int | None, extra: dict | None = None) -> bytes:
        reason = {200: "OK", 204: "No Content", 400: "Bad Request", 403: "Forbidden", 404: "Not Found",
                  405: "Method Not Allowed", 409: "Conflict", 411: "Length Required", 413: "Content Too Large",
                  415: "Unsupported Media Type", 503: "Service Unavailable"}.get(status, "OK")
        h = {
            "Content-Type": ctype,
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": Display._csp(),
            "Connection": "close",
        }
        if length is not None:
            h["Content-Length"] = str(length)
        h.update(extra or {})
        return (f"HTTP/1.1 {status} {reason}\r\n" + "".join(f"{k}: {v}\r\n" for k, v in h.items())
                + "\r\n").encode()

    async def _send(self, writer, status: int, body: bytes, ctype: str = "text/plain; charset=utf-8",
                    head_only: bool = False, extra: dict | None = None) -> None:
        try:
            writer.write(self._headers(status, ctype, len(body), extra) + (b"" if head_only else body))
            await writer.drain()
        except (ConnectionError, RuntimeError):
            pass

    async def _events(self, writer) -> None:
        if len(self._streams) >= MAX_STREAMS:
            return await self._send(writer, 503, b"too many displays")
        q: asyncio.Queue = asyncio.Queue(maxsize=200)
        self._streams.add(q)
        self._sync_feeds()
        try:
            writer.write(self._headers(200, "text/event-stream; charset=utf-8", None))
            writer.write(b"retry: 2000\n\n" + _sse(self.snapshot()))
            await writer.drain()
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), KEEPALIVE_S)
                except asyncio.TimeoutError:
                    writer.write(b": keep-alive\n\n")
                    await writer.drain()
                    continue
                if ev is None:
                    return
                writer.write(_sse(ev))
                await writer.drain()
        except (ConnectionError, RuntimeError):
            return
        finally:
            self._streams.discard(q)
            self._sync_feeds()


def _sse(ev: dict) -> bytes:
    # Old kiosk pages compare this SSE list on reconnect to decide whether to reload.
    # Add a page revision only to that cache key, never to the CSP origins.
    if "frames" in ev:
        ev = dict(ev, frames=[*ev["frames"], "ui-0.22.3"])
    return b"data: " + json.dumps(ev, separators=(",", ":")).encode() + b"\n\n"


# -- the page (no build step, no inline script/style) ------------------------------------------------------
PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>telerouter display</title>
<link rel="stylesheet" href="/display.css">
<script src="/display.js" defer></script>
</head>
<body class="idle">
<header id="header"><span id="dot" class="dot"></span><span id="name">telerouter</span></header>
<main>
  <section id="home">
    <div id="panels"></div>
    <div id="clock" aria-live="off"><div id="time"></div><div id="date"></div></div>
  </section>
  <section id="talk" aria-live="polite">
    <div id="orb" class="orb"><span></span><span></span><span></span></div>
    <div id="status"></div>
    <div id="turns"></div>
  </section>
  <div id="liveActivity" role="status" hidden></div>
  <section id="ask" hidden role="alertdialog" aria-labelledby="askq">
    <div class="askbox">
      <div id="askq"></div>
      <div class="askbtns"><button id="askyes" type="button">Yes</button><button id="askno" type="button">No</button></div>
      <div id="askleft"></div>
    </div>
  </section>
</main>
</body>
</html>
"""

CSS = """
:root { --bg:#05080f; --fg:#e8eef8; --dim:#7c8aa3; --you:#1d2a44; --bot:#0f1a2c; --accent:#5aa2ff;
        --listen:#5aa2ff; --think:#f4b740; --speak:#3ddc97; --off:#e5484d; }
* { box-sizing:border-box; margin:0; padding:0; }
html, body { height:100%; background:var(--bg); color:var(--fg); overflow:hidden; cursor:none;
  font-family:"Inter","Segoe UI",system-ui,-apple-system,sans-serif; }
header { position:fixed; top:2.2vh; left:2.5vw; display:flex; align-items:center; gap:.7em;
  font-size:2.1vh; color:var(--dim); letter-spacing:.04em; z-index:3; }
header[hidden] { display:none; }
.dot { width:1.1vh; height:1.1vh; border-radius:50%; background:var(--off); }
.dot.on { background:var(--speak); }
main { height:100%; position:relative; }
#home { position:absolute; inset:0; transition:opacity .8s ease; }
body.active #home { opacity:0; }
#clock { position:absolute; left:50%; top:45%; transform:translate(-50%,-50%); text-align:center; white-space:nowrap;
  z-index:2; pointer-events:none; }
#clock[hidden] { display:none; }
#clock { font-size:22vh; }
#time { font-size:1em; font-weight:200; letter-spacing:-.02em; line-height:1; font-variant-numeric:tabular-nums; }
#date { margin-top:.11em; font-size:.18em; color:var(--dim); font-weight:300; letter-spacing:0; }
#panels { position:absolute; inset:0; }
.panel { position:absolute; display:flex; flex-direction:column; overflow:hidden; border-radius:1.4vh;
  background:rgba(255,255,255,.035); border:1px solid rgba(255,255,255,.07); }
.panel > h3 { flex:none; display:flex; gap:1em; justify-content:space-between; align-items:baseline;
  padding:1vh 1.6vh .6vh; font-size:1.8vh; font-weight:500; color:var(--dim); letter-spacing:.08em;
  text-transform:uppercase; white-space:nowrap; overflow:hidden; }
.panel > h3 small { font-size:1.5vh; letter-spacing:.02em; text-transform:none; font-weight:400; }
.panel .body { flex:1; position:relative; overflow:hidden; min-height:0; }
.panel iframe { position:absolute; left:0; top:0; width:100%; height:100%; border:0; transform-origin:0 0;
  background:#fff; }
.panel img.feed { position:absolute; inset:0; width:100%; height:100%; object-fit:contain; display:block; }
.panel img.fit-cover { object-fit:cover; }
.panel img.fit-fill { object-fit:fill; }
.note { position:absolute; inset:0; display:flex; align-items:center; justify-content:center; text-align:center;
  padding:2vh; color:var(--dim); font-size:2vh; }
.note[hidden], .badge[hidden] { display:none; }
.badge { position:absolute; right:1vh; bottom:1vh; padding:.4vh 1vh; border-radius:.8vh; font-size:1.5vh;
  background:rgba(0,0,0,.6); color:var(--think); }
.task .text { position:absolute; inset:0; padding:.4vh 1.6vh 1.6vh; overflow:hidden; line-height:1.4;
  overflow-wrap:anywhere; }
.task .h { font-weight:600; margin:.7em 0 .25em; color:var(--fg); }
.task .h:first-child { margin-top:0; }
.task .p { margin:.2em 0; }
.task .li { margin:.15em 0; padding-left:1.1em; position:relative; }
.task .li::before { content:"•"; position:absolute; left:.2em; color:var(--accent); }
.task .li.num::before { content:none; }
.task .li.num { padding-left:0; }
.task .err { color:var(--off); margin-top:.5em; font-size:.85em; }
.task .empty { color:var(--dim); }
.running { color:var(--think); }
.calendar .text { position:absolute; inset:0; padding:.4vh 1.6vh 1.6vh; overflow:hidden; line-height:1.35; }
.cal-day { margin:0 0 .7em; }
.cal-dh { display:flex; gap:.6em; align-items:baseline; font-weight:600; margin-bottom:.3em; color:var(--fg); }
.cal-dh small { font-weight:400; color:var(--dim); font-size:.8em; }
.cal-day.today .cal-dh { color:var(--accent); }
.cal-it { display:flex; gap:.6em; align-items:baseline; margin:.18em 0; }
.cal-t { flex:none; width:3.2em; color:var(--dim); font-variant-numeric:tabular-nums; font-size:.9em; }
.cal-dot { flex:none; width:.55em; height:.55em; border-radius:50%; background:var(--accent); align-self:center; }
.cal-dot.task { border-radius:.12em; background:transparent; border:.12em solid var(--accent); }
.cal-dot.deadline { border-radius:0; transform:rotate(45deg); }
.cal-x { flex:1; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.cal-x small { color:var(--dim); font-size:.8em; margin-left:.5em; }
.cal-it.past { opacity:.45; }
.cal-it.done .cal-x { text-decoration:line-through; opacity:.55; }
.cal-it.deadline .cal-x::before { content:"Due: "; color:var(--think); }
.cal-none { color:var(--dim); font-size:.9em; margin:.1em 0 .2em; }
.cal-err { color:var(--off); font-size:.85em; margin-bottom:.5em; }
.mon-day:not(.blank), .calendar .text .cal-day:has(.cal-dh small), .usage.switchable, .us-chart svg { touch-action:manipulation; }
.day-detail { position:absolute; inset:0; z-index:1; background:#10202d; font-size:max(16px,2.2vh); display:flex; flex-direction:column; }
.day-detail[hidden] { display:none; }
.day-bar { display:flex; gap:.35em; align-items:center; padding:.4em; }
.day-bar strong { flex:1; text-align:center; }
.day-bar button, .us-toggle { font:inherit; color:var(--accent); background:#ffffff10; border:0; border-radius:.6em;
  min-width:44px; min-height:44px; cursor:none; padding:0 .65em; }
.day-bar button:disabled { opacity:.3; }
.day-list { overflow:auto; padding:.4em 1em; }
.day-list .cal-it { margin:.65em 0; }
.day-list .cal-x { white-space:normal; overflow-wrap:anywhere; }
.day-list .cal-x small { display:block; margin:0; }
.day-list .cal-t { width:6.5em; }
.us-footer { display:flex; flex:none; align-items:center; justify-content:space-between; gap:.4em; flex-wrap:wrap; }
.us-footer[hidden] { display:none; }
.us-tabs { display:flex; gap:.4em; margin-left:auto; }
.us-toggle { position:relative; min-width:96px; min-height:36px; font-size:.9em; touch-action:none; color:var(--fg); user-select:none; }
.us-toggle::after { content:""; position:absolute; inset:-4px 0; }
.us-toggle[aria-pressed="true"] { background:var(--accent); color:var(--bg); }
.us-content { flex:1; min-height:0; display:flex; flex-direction:column; gap:.5em; overflow:auto; }
.us-content strong, .us-footer strong { font-size:.9em; font-weight:500; color:var(--dim); }
.us-summary { display:flex; flex-wrap:wrap; gap:.25em 1em; justify-content:space-between; }
.us-summary .us-head { gap:.3em; font-size:.9em; }
.us-summary .us-head small { display:block; }
.us-summary .sum { margin:0; }
.us-chart .probe { stroke:var(--accent); stroke-width:2; stroke-dasharray:4 3; }
/* usage: limits (a line per window) and history (totals + a chart) of Claude Code, Codex and Antigravity */
.usage { --claude:#d97757; --codex:#fff; --antigravity:#60a5fa; }
.usage .wrap { position:absolute; inset:0; padding:.7em 1em; display:flex; flex-direction:column; gap:.5em; overflow:auto;
  line-height:1.3; }
.us-cols { flex:none; display:grid; grid-template-columns:repeat(auto-fit, minmax(min(100%, 18em), 1fr)); gap:.65em 1em; }
.us-head { display:flex; align-items:center; gap:.5em; font-weight:600; white-space:nowrap; overflow:hidden; margin-bottom:.15em; }
.us-head small { font-weight:400; font-size:.8em; color:var(--dim); overflow:hidden; text-overflow:ellipsis; }
.us-head small.warn { color:var(--think); }
.us-head .sum { margin-left:auto; font-variant-numeric:tabular-nums; }
.us-mark { flex:none; width:1em; height:1em; }
.us-mark.claude { fill:var(--claude); }
.us-mark.codex { fill:var(--codex); }
.us-mark.antigravity { fill:var(--antigravity); }
.us-win { display:grid; grid-template-columns:4.6em minmax(2em, 1fr) 4.6em 4.4em; align-items:center; gap:.5em;
  font-variant-numeric:tabular-nums; white-space:nowrap; }
.us-cols .antigravity { grid-column:1 / -1; }
.antigravity .us-win { grid-template-columns:minmax(5em, 10em) minmax(2em, 1fr) 4.6em 4.4em; }
.antigravity .us-win .l { white-space:normal; }
.us-win .l { color:var(--dim); font-size:.9em; overflow:hidden; text-overflow:ellipsis; }
.us-win b { text-align:right; font-weight:600; }
.us-win b.low { color:var(--think); }
.us-win b.out { color:var(--off); }
.us-win small { color:var(--dim); font-size:.85em; text-align:right; }
.us-bar { position:relative; height:.7em; border-radius:.35em; background:rgba(255,255,255,.1); overflow:hidden; }
.us-bar i { position:absolute; left:0; top:0; bottom:0; border-radius:.35em; }
.us-bar i.claude { background:var(--claude); }
.us-bar i.codex { background:var(--codex); }
.us-bar i.antigravity { background:var(--antigravity); }
.us-bar u { position:absolute; top:0; bottom:0; width:.2em; margin-left:-.1em; background:var(--accent); }
.us-note { color:var(--dim); }
.us-chart { flex:1; min-height:5em; display:flex; flex-direction:column; overflow:hidden; }
.us-chart svg { flex:1; min-height:0; width:100%; display:block; }
.us-chart path { stroke-width:.2vh; stroke-linejoin:round; }
.us-chart .claude { stroke:var(--claude); fill:var(--claude); }
.us-chart .codex { stroke:var(--codex); fill:var(--codex); }
.us-chart .antigravity { stroke:var(--antigravity); fill:var(--antigravity); }
.us-chart .line { fill:none; }
.us-chart .area { stroke:none; fill-opacity:.12; }
.us-axis { flex:none; display:flex; justify-content:space-between; color:var(--dim); font-size:.8em; }
/* month grid: Calendula's month view (dark theme) */
.panel.mview > h3 { text-transform:none; letter-spacing:0; font-size:2.6vh; font-weight:600; color:var(--fg);
  padding:1.2vh 1.6vh 1vh; }
.mon { position:absolute; inset:0; display:flex; flex-direction:column; font-size:1.3vh; }
.mon .cal-err { position:absolute; left:.6em; right:.6em; bottom:.4em; z-index:1; background:rgba(0,0,0,.7);
  padding:.2em .5em; border-radius:.3em; margin:0; }
.mon-dow { flex:none; display:grid; grid-template-columns:repeat(7, 1fr); border-bottom:1px solid #2e2c29; }
.mon-dow div { padding:.55em .8em; font-size:.85em; font-weight:700; color:#8f897f; text-transform:uppercase;
  letter-spacing:.08em; }
.mon-grid { flex:1; display:grid; grid-template-columns:repeat(7, 1fr); grid-auto-rows:1fr; min-height:0; }
.mon-day.blank { background:transparent; }
.mon-day { border-right:1px solid #2e2c29; border-bottom:1px solid #2e2c29; padding:.3em .3em .15em; min-height:0;
  min-width:0; overflow:hidden; display:flex; flex-direction:column; gap:.15em; background:#1c1b19; }
.mon-day:nth-child(7n) { border-right:0; }
.mon-day.lastrow { border-bottom:0; }
.mon-day.wk { background:#191816; }
.mon-day.out { background:#141311; }
.mon-day.out .mon-n { color:#8f897f; font-weight:500; }
.mon-n { flex:none; align-self:flex-start; display:inline-grid; place-items:center; min-width:2em; height:2em;
  padding:0 .45em; border-radius:1em; font-size:1em; font-weight:600; color:#edeae4; font-variant-numeric:tabular-nums; }
.mon-day.today .mon-n { background:#ff7a33; color:#1a0e05; }
.mon-items { flex:1; min-height:0; overflow:hidden; display:flex; flex-direction:column; gap:.15em; }
.ev { flex:none; display:flex; align-items:center; gap:.45em; min-height:1.75em; padding:.08em .45em; border-radius:.38em;
  font-size:.96em; line-height:1.25; white-space:nowrap; overflow:hidden; color:#edeae4; }
.ev .tt { overflow:hidden; text-overflow:ellipsis; min-width:0; }
.ev .tm { flex:none; color:#8f897f; font-size:.94em; font-variant-numeric:tabular-nums; }
.ev .dt { flex:none; width:.62em; height:.62em; border-radius:50%; background:#ff7a33; }
.ev.allday { background:#ff7a33; color:#fff; font-weight:600; }
.ev.task { font-weight:550; }
.ev .box { flex:none; width:1em; height:1em; border-radius:50%; border:.14em solid #c9c4ba; }
.ev.task.done .tt { text-decoration:line-through; color:#8f897f; }
.ev.task.done .box { background:#8f897f; border-color:#8f897f; }
.ev.deadline { color:#ff6b5e; font-weight:600; font-size:.92em; }
.ev .flag { flex:none; width:.75em; height:.9em; border-left:.13em solid #8f897f; position:relative; }
.ev .flag::after { content:""; position:absolute; left:0; top:0; width:.62em; height:.45em; border:.12em solid #8f897f;
  border-left:0; }
.mon-more { flex:none; color:#8f897f; font-size:.92em; font-weight:600; padding:.05em .45em; }
#talk { position:absolute; inset:0; padding:10vh 7vw 6vh; display:flex; flex-direction:column; align-items:center;
  opacity:0; pointer-events:none; transition:opacity .5s ease; z-index:2; }
body.active #talk { opacity:1; background:var(--bg); }
#status { margin-top:1.6vh; font-size:2.6vh; color:var(--dim); min-height:3.2vh; letter-spacing:.05em; }
#turns { width:100%; max-width:120vh; margin-top:3vh; flex:1; overflow:hidden; display:flex; flex-direction:column;
  justify-content:flex-start; gap:2.2vh; }
.turn { max-width:85%; padding:2vh 2.6vh; border-radius:2.6vh; font-size:3.6vh; line-height:1.35;
  white-space:pre-wrap; overflow-wrap:anywhere; animation:rise .35s ease; }
.turn.user { align-self:flex-end; background:var(--you); border-bottom-right-radius:.8vh; }
.turn.assistant { align-self:flex-start; background:var(--bot); border:1px solid #1c2a44;
  border-bottom-left-radius:.8vh; }
.turn.old { opacity:.45; font-size:2.6vh; }
.turn.live, .turn.still { animation:none; }
.turn.live { opacity:.8; }
.turn.long { font-size:2.8vh; }
.who { display:block; font-size:1.7vh; color:var(--dim); margin-bottom:.6vh; letter-spacing:.08em;
  text-transform:uppercase; }
.orb { position:relative; width:12vh; height:12vh; flex:none; }
.orb span { position:absolute; inset:0; border-radius:50%; border:.5vh solid var(--accent); opacity:.0; }
body.s-listening .orb span { border-color:var(--listen); animation:pulse 1.6s ease-out infinite; }
body.s-listening .orb span:nth-child(2) { animation-delay:.53s; }
body.s-listening .orb span:nth-child(3) { animation-delay:1.06s; }
body.s-thinking .orb span:first-child { opacity:1; border-color:var(--think); border-right-color:transparent;
  border-bottom-color:transparent; animation:spin 1s linear infinite; }
body.s-thinking .orb span:nth-child(2) { opacity:.25; border-color:var(--think); }
body.s-speaking .orb span { border-color:var(--speak); animation:wave 1.2s ease-in-out infinite; }
body.s-speaking .orb span:nth-child(2) { animation-delay:.2s; }
body.s-speaking .orb span:nth-child(3) { animation-delay:.4s; }
body.s-call .orb span:first-child, body.s-ringing .orb span:first-child { opacity:1; border-color:var(--speak);
  animation:pulse 2s ease-out infinite; }
@keyframes pulse { 0% { transform:scale(.55); opacity:.9; } 100% { transform:scale(1.25); opacity:0; } }
@keyframes spin { to { transform:rotate(360deg); } }
@keyframes wave { 0%,100% { transform:scale(.7); opacity:.25; } 50% { transform:scale(1); opacity:.9; } }
@keyframes rise { from { transform:translateY(1.5vh); opacity:0; } to { transform:none; opacity:1; } }
#liveActivity { position:fixed; bottom:4vh; left:50%; transform:translateX(-50%); z-index:9;
  padding:1.5vh 3vh; border-radius:3vh; max-width:90vw; font-size:2.6vh; color:#fff;
  background:#10293b; box-shadow:0 0.5vh 3vh #0005; pointer-events:none; }
.act { display:flex; align-items:center; white-space:nowrap; }
.act + .act { margin-top:.8vh; }
.act::before { content:""; flex:none; height:1.2vh; width:1.2vh; border-radius:50%; margin-right:1.3vh; background:#55e8c4; }
.act .what { overflow:hidden; text-overflow:ellipsis; min-width:0; }
.act .how { flex:none; margin-left:auto; padding-left:2vh; color:#a9c3d4; }
.act.t3 { font-size:2.1vh; }
.act.waiting::before { background:var(--think); }
.act.waiting .how { color:var(--think); }
.act.more { font-size:1.9vh; color:#a9c3d4; }
.act.more::before { visibility:hidden; }
#ask { position:fixed; inset:0; z-index:10; display:flex; align-items:center; justify-content:center;
  background:rgba(3,5,10,.94); cursor:auto; }
#ask[hidden] { display:none; }
.askbox { background:var(--bot); border:.25vh solid var(--accent); border-radius:3vh; padding:5vh 5vw;
  max-width:80vw; text-align:center; }
#askq { max-height:55vh; overflow:auto; font-size:3.5vh; line-height:1.3; margin-bottom:5vh; overflow-wrap:break-word; }
.askbtns { display:flex; gap:4vw; justify-content:center; }
.askbtns button { font:inherit; font-size:4.4vh; font-weight:600; min-width:22vw; padding:2.6vh 3vw; border:0;
  border-radius:2vh; cursor:pointer; color:#04110b; background:var(--speak); }
.askbtns button#askno { background:var(--off); color:#fff; }
.askbtns button:disabled { opacity:.5; cursor:default; }
#askleft { margin-top:3vh; font-size:2.2vh; color:var(--dim); }
"""

JS = r"""
"use strict";
(function () {
  var LABEL = { listening: "Listening…", thinking: "Thinking…", speaking: "", ringing: "Ringing…",
                call: "On a call", idle: "", offline: "Not connected" };
  var DEFAULT = { background: "#05080f", accent: "#5aa2ff", header: true, conversation: true, idle_after_s: 45,
                  clock: { show: true, x: 50, y: 45, size: 22, weight: 200, color: "#e8eef8", seconds: false,
                           hour12: false, date: true }, panels: [] };
  var body = document.body, turnsEl = document.getElementById("turns"), statusEl = document.getElementById("status");
  var nameEl = document.getElementById("name"), dot = document.getElementById("dot");
  var askEl = document.getElementById("ask"), askQ = document.getElementById("askq"),
      askLeft = document.getElementById("askleft"), askYes = document.getElementById("askyes"),
      askNo = document.getElementById("askno");
  var ask = null, askTimer = 0;
  var clockEl = document.getElementById("clock"), panelsEl = document.getElementById("panels");
  var state = "offline", turns = [], lastActivity = 0, assistant = "Assistant", partial = "";
  var screen = DEFAULT, tasks = {}, calendars = {}, usage = {}, built = {};          // built: section id -> { key, root, update, stop }
  var frames = null;           // the websites' origins this page's CSP (frame-src) was served with

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }

  // ---- conversation ----------------------------------------------------------------------------------------
  function renderTurns() {
    while (turnsEl.firstChild) turnsEl.removeChild(turnsEl.firstChild);
    var lastUser = -1;
    for (var i = 0; i < turns.length; i++) if (turns[i].role === "user") lastUser = i;
    var shown = turns.slice();
    if (partial) {
      // the words so far: a "You" bubble that grows in place (no entry animation on each update)
      shown.push({ role: "user", text: partial, live: true });
      lastUser = shown.length - 1;
    }
    shown.forEach(function (t, i) {
      var cls = "turn " + t.role + (i < lastUser ? " old" : "") + (t.text.length > 280 ? " long" : "") +
        (t.live ? " live" : "") + (t.still || t.shown ? " still" : "");
      t.shown = true;                  // animate a bubble only the first time it appears
      var b = el("div", cls);
      b.appendChild(el("span", "who", t.role === "user" ? "You" : assistant));
      b.appendChild(document.createTextNode(t.text));
      turnsEl.appendChild(b);
    });
    // keep the newest bubble visible: drop the oldest ones that don't fit (measured by layout height, not
    // scrollHeight: the entry animation's transform would count as overflow)
    function used() {
      var h = 0, kids = turnsEl.children, gap = parseFloat(getComputedStyle(turnsEl).rowGap) || 0;
      for (var k = 0; k < kids.length; k++) h += kids[k].offsetHeight + (k ? gap : 0);
      return h;
    }
    while (turnsEl.children.length > 1 && used() > turnsEl.clientHeight) {
      turnsEl.removeChild(turnsEl.firstChild);
    }
  }

  function setState(s) {
    state = s || "idle";
    body.className = body.className.replace(/\bs-\S+/g, "").trim() + " s-" + state;
    statusEl.textContent = LABEL[state] !== undefined ? LABEL[state] : "";
    if (state !== "idle" && state !== "offline") lastActivity = Date.now();
    tick();
  }

  function pad(n) { return (n < 10 ? "0" : "") + n; }

  function tick() {
    var now = new Date(), c = screen.clock;
    var opt = { hour: "2-digit", minute: "2-digit", hour12: !!c.hour12 };
    if (c.seconds) opt.second = "2-digit";
    document.getElementById("time").textContent = now.toLocaleTimeString([], opt);
    document.getElementById("date").textContent =
      now.toLocaleDateString([], { weekday: "long", day: "numeric", month: "long" });
    var busy = state !== "idle" && state !== "offline";
    var recent = Date.now() - lastActivity < screen.idle_after_s * 1000;
    var active = screen.conversation && (busy || (recent && turns.length > 0));
    body.classList.toggle("active", active);
    body.classList.toggle("idle", !active);
  }

  // ---- home screen -------------------------------------------------------------------------------------------
  function applyScreen(fontFamily) {
    var root = document.documentElement.style, c = screen.clock;
    root.setProperty("--bg", screen.background);
    root.setProperty("--accent", screen.accent);
    root.setProperty("--listen", screen.accent);
    document.getElementById("header").hidden = !screen.header;
    clockEl.hidden = !c.show;
    clockEl.style.left = c.x + "%";
    clockEl.style.top = c.y + "%";
    clockEl.style.color = c.color;
    clockEl.style.fontFamily = fontFamily || "";
    clockEl.style.fontSize = c.size + "vh";
    document.getElementById("time").style.fontWeight = String(c.weight);
    document.getElementById("date").hidden = !c.date;
    renderPanels();
    tick();
  }

  function place(node, p) {
    node.style.left = p.x + "%";
    node.style.top = p.y + "%";
    node.style.width = p.w + "%";
    node.style.height = p.h + "%";
  }

  function renderPanels() {
    var keep = {};
    screen.panels.forEach(function (p) {
      var key = JSON.stringify(p), b = built[p.id];
      if (b && b.key !== key) { b.stop(); panelsEl.removeChild(b.root); b = null; }
      if (!b) {
        b = build(p);
        b.key = key;
        built[p.id] = b;
        panelsEl.appendChild(b.root);
      }
      if (b.update) b.update();
      keep[p.id] = true;
    });
    Object.keys(built).forEach(function (id) {
      if (!keep[id]) { built[id].stop(); panelsEl.removeChild(built[id].root); delete built[id]; }
    });
  }

  function build(p) {
    var root = el("div", "panel " + p.kind), head = null, small = null;
    place(root, p);
    if (p.title || p.kind === "task" || p.kind === "calendar") {
      head = el("h3", "", "");
      head.appendChild(el("span", "", p.title));
      small = el("small", "");
      head.appendChild(small);
      root.appendChild(head);
    }
    var bodyEl = el("div", "body");
    root.appendChild(bodyEl);
    if (p.kind === "web") return web(p, root, bodyEl);
    if (p.kind === "vnc" || p.kind === "rtsp") return feed(p, root, bodyEl);
    if (p.kind === "calendar") return calendar(p, root, bodyEl, head, small);
    if (p.kind === "usage") return usageSection(p, root, bodyEl);
    return task(p, root, bodyEl, head, small);
  }

  function web(p, root, box) {
    var f = el("iframe");
    f.setAttribute("sandbox", "allow-scripts allow-same-origin allow-forms");
    f.setAttribute("referrerpolicy", "no-referrer");
    f.setAttribute("title", p.title || "website");
    var z = (p.zoom || 100) / 100;
    if (z !== 1) {
      f.style.width = (100 / z) + "%";
      f.style.height = (100 / z) + "%";
      f.style.transform = "scale(" + z + ")";
    }
    if (/^https?:\/\//i.test(p.url)) f.src = p.url;
    box.appendChild(f);
    var timer = p.refresh_minutes > 0 ? setInterval(function () { f.src = p.url; }, p.refresh_minutes * 60000) : 0;
    return { root: root, stop: function () { clearInterval(timer); f.src = "about:blank"; } };
  }

  function feed(p, root, box) {
    var what = p.kind === "vnc" ? "VNC" : "the camera", label = p.kind === "vnc" ? "VNC: " : "Camera: ";
    var img = el("img", "feed fit-" + (p.fit || "contain")), note = el("div", "note", "Connecting to " + what + "…");
    var badge = el("div", "badge", "reconnecting…"), seq = "", url = null, alive = true, timer = 0;
    img.alt = "";
    badge.hidden = true;
    box.appendChild(img); box.appendChild(note); box.appendChild(badge);
    var every = Math.max(100, 1000 / (p.fps || 2));
    function later(ms) { if (alive) timer = setTimeout(step, ms); }
    function step() {
      fetch("/feed/" + encodeURIComponent(p.id) + "?since=" + encodeURIComponent(seq), { cache: "no-store" })
        .then(function (r) {
          badge.hidden = (r.headers.get("X-Feed-Status") || "connected") === "connected" || r.status === 503;
          if (r.status === 200) {
            seq = r.headers.get("X-Seq") || "";
            return r.blob().then(function (b) {
              var u = URL.createObjectURL(b);
              img.onload = function () { if (url) URL.revokeObjectURL(url); url = u; };
              img.src = u;
              note.hidden = true;
              later(every);
            });
          }
          if (r.status === 204) { later(every); return; }
          if (r.status === 503) {
            return r.json().then(function (j) {
              note.textContent = j.error ? label + j.error : "Connecting to " + what + "…";
              note.hidden = false;
              later(2000);
            });
          }
          later(3000);
        })
        .catch(function () { later(3000); });
    }
    step();
    return { root: root, stop: function () { alive = false; clearTimeout(timer); if (url) URL.revokeObjectURL(url); } };
  }

  function inline(text, parent) {
    // **bold** becomes <b>; links [text](url) keep their text; `code` and __x__ lose their marks
    text = text.replace(/\[([^\]]+)\]\([^)]*\)/g, "$1").replace(/`([^`]+)`/g, "$1").replace(/__(.+?)__/g, "$1");
    text.split("**").forEach(function (part, i) {
      if (!part) return;
      parent.appendChild(i % 2 ? el("b", "", part) : document.createTextNode(part));
    });
    return parent;
  }

  function markdown(text, box) {
    text.split(/\r?\n/).forEach(function (ln) {
      var t = ln.trim(), m;
      if (!t || /^(-{3,}|\*{3,}|_{3,})$/.test(t)) return;
      if ((m = t.match(/^#{1,6}\s+(.*)$/))) box.appendChild(inline(m[1], el("div", "h")));
      else if ((m = t.match(/^[-*•+]\s+(.*)$/))) box.appendChild(inline(m[1], el("div", "li")));
      else if ((m = t.match(/^(\d+[.)])\s+(.*)$/))) box.appendChild(inline(m[1] + " " + m[2], el("div", "li num")));
      else box.appendChild(inline(t, el("div", "p")));
    });
  }

  function whenText(ts) {
    if (!ts) return "";
    var d = new Date(ts * 1000), now = new Date();
    var hm = pad(d.getHours()) + ":" + pad(d.getMinutes());
    if (d.toDateString() === now.toDateString()) return hm;
    return d.toLocaleDateString([], { weekday: "short", day: "numeric", month: "short" }) + " " + hm;
  }

  function task(p, root, box, head, small) {
    var text = el("div", "text");
    text.style.fontSize = p.font_size + "vh";
    box.appendChild(text);
    var last = "";
    function update() {
      var t = tasks[p.task_id] || { name: "", status: "missing", text: "", error: "this task is not available" };
      if (!p.title && head) head.firstChild.textContent = t.name || "Scheduled task";
      small.textContent = t.running ? "running…" : t.ended ? "updated " + whenText(t.ended) : "";
      small.className = t.running ? "running" : "";
      var sig = t.text + "\u0000" + t.error + "\u0000" + t.status;
      if (sig === last) return;
      last = sig;
      while (text.firstChild) text.removeChild(text.firstChild);
      text.scrollTop = 0;
      if (t.text) markdown(t.text, text);
      else text.appendChild(el("div", "empty", t.status === "never" ? "No summary yet: the task has not run." :
                                                 t.status === "missing" ? "" : "No summary yet."));
      if (t.error) text.appendChild(el("div", "err", "Last run failed: " + t.error));
    }
    return { root: root, update: update, stop: function () {} };
  }

  function dayName(iso, today) {
    var d = new Date(iso + "T12:00:00"), t = new Date(today + "T12:00:00");
    var n = Math.round((d - t) / 86400000);
    if (n === 0) return "Today";
    if (n === 1) return "Tomorrow";
    return d.toLocaleDateString([], { weekday: "long" });
  }

  function dayRows(wrap, d, now, full) {
    d.items.forEach(function (it) {
      var end = it.end || it.time;
      var past = !!now && !it.all_day && d.date + "T" + (end || "99:99") <= now;
      var row = el("div", "cal-it " + it.kind + (it.done ? " done" : "") + (past ? " past" : ""));
      var time = it.time + (full && end !== it.time ? "–" + end : "");
      row.appendChild(el("span", "cal-t", it.all_day ? (it.kind === "event" ? "all day" : "") : time));
      var dotEl = el("span", "cal-dot " + it.kind);
      if (it.color) { if (it.kind === "task") dotEl.style.borderColor = it.color; else dotEl.style.background = it.color; }
      row.appendChild(dotEl);
      var x = el("span", "cal-x", it.title);
      if (it.location) x.appendChild(el("small", "", it.location));
      row.appendChild(x);
      wrap.appendChild(row);
    });
  }

  function dayDetail(p, box) {
    var date = "", panel = el("div", "day-detail"), bar = el("div", "day-bar"), list = el("div", "day-list");
    panel.hidden = true;
    panel.appendChild(bar);
    panel.appendChild(list);
    box.appendChild(panel);
    function open(value) {
      date = value;
      list.scrollTop = 0;
      update();
    }
    function update() {
      var c = calendars[p.id], days = c ? c.days : [];
      var i = days.findIndex(function (d) { return d.date === date; });
      panel.hidden = i < 0;
      if (i < 0) { date = ""; return; }
      bar.textContent = list.textContent = "";
      function button(label, target, description) {
        var b = el("button", "", label);
        b.setAttribute("aria-label", description || label);
        b.disabled = target === undefined;
        b.onclick = function () { open(target); };
        bar.appendChild(b);
      }
      button("‹", days[i - 1] && days[i - 1].date, "Previous day");
      bar.appendChild(el("strong", "", new Date(date + "T12:00:00").toLocaleDateString([], {
        weekday: "short", month: "short", day: "numeric" })));
      button("›", days[i + 1] && days[i + 1].date, "Next day");
      button("Back", "");
      if (c.error) list.appendChild(el("div", "cal-err", c.error));
      if (!days[i].items.length) list.appendChild(el("div", "cal-none", "Nothing planned"));
      dayRows(list, days[i], localNow(), true);
    }
    return { open: open, update: update };
  }

  function calendar(p, root, box, head, small) {
    if (p.view === "month") { root.classList.add("mview"); return month(p, root, box, head, small); }
    var text = el("div", "text");
    text.style.fontSize = p.font_size + "vh";
    box.appendChild(text);
    var detail = dayDetail(p, box);
    var last = "";
    function update() {
      var c = calendars[p.id] || { status: "loading", error: "", days: [], todo: [] };
      if (!p.title && head) head.firstChild.textContent = "Calendar";
      small.textContent = c.status === "stale" ? "not updated" : "";
      small.className = c.status === "stale" ? "running" : "";
      // the current minute decides what is past: redraw when it (or the data) changes
      var now = c.now ? localNow() : "", sig = JSON.stringify(c) + now;
      if (sig === last) return;
      last = sig;
      detail.update();
      while (text.firstChild) text.removeChild(text.firstChild);
      if (c.error) text.appendChild(el("div", "cal-err", c.error));
      if (c.status === "loading") { text.appendChild(el("div", "cal-none", "Loading the calendar…")); return; }
      var today = c.today || (c.days[0] || {}).date || "";
      c.days.forEach(function (d) {
        var wrap = el("div", "cal-day" + (d.date === today ? " today" : ""));
        var dh = el("div", "cal-dh", dayName(d.date, today));
        dh.appendChild(el("small", "", new Date(d.date + "T12:00:00").toLocaleDateString([], { day: "numeric", month: "long" })));
        wrap.appendChild(dh);
        if (!d.items.length) {
          if (d.date === today || c.days.length <= 3) wrap.appendChild(el("div", "cal-none", "Nothing planned"));
          else return;
        }
        dayRows(wrap, d, now);
        wrap.onclick = function () { detail.open(d.date); };
        text.appendChild(wrap);
      });
      if (p.show_todo && c.todo.length) {
        var tw = el("div", "cal-day");
        tw.appendChild(el("div", "cal-dh", "To do"));
        c.todo.forEach(function (t) {
          var row = el("div", "cal-it task");
          row.appendChild(el("span", "cal-t", t.deadline ? new Date(t.deadline.slice(0, 10) + "T12:00:00")
            .toLocaleDateString([], { day: "numeric", month: "short" }) : ""));
          var dotEl = el("span", "cal-dot task");
          if (t.color) dotEl.style.borderColor = t.color;
          row.appendChild(dotEl);
          row.appendChild(el("span", "cal-x", t.title));
          tw.appendChild(row);
        });
        text.appendChild(tw);
      }
    }
    var timer = setInterval(update, 30000);
    return { root: root, update: update, stop: function () { clearInterval(timer); } };
  }

  // the month grid, drawn like Calendula's month view: Mon-Sun columns, 6 weeks, "+N more" when a day is full
  function month(p, root, box, head, small) {
    var wrap = el("div", "mon");
    wrap.style.fontSize = p.font_size + "vh";
    box.appendChild(wrap);
    var last = "";
    var detail = dayDetail(p, box);
    function chip(it) {
      var row = el("div", "ev " + (it.kind === "event" && it.all_day ? "allday" : it.kind) + (it.done ? " done" : ""));
      if (it.kind === "event" && it.all_day) {
        if (it.color) row.style.background = it.color;
      } else if (it.kind === "event") {
        var dt = el("span", "dt");
        if (it.color) dt.style.background = it.color;
        row.appendChild(dt);
        if (it.time) row.appendChild(el("span", "tm", it.time));
      } else if (it.kind === "task") {
        var bx = el("span", "box");
        if (it.color && !it.done) bx.style.borderColor = it.color;
        row.appendChild(bx);
      } else {
        row.appendChild(el("span", "flag"));
      }
      row.appendChild(el("span", "tt", it.title));
      return row;
    }
    function fit(items, all) {
      // keep what fits, leaving room for "+N more" (measured after layout, like Calendula's fitMonth)
      var avail = items.clientHeight, kids = items.children, used = 0, shown = 0;
      if (!avail || items.scrollHeight <= avail + 1) return;
      var gap = parseFloat(getComputedStyle(items).rowGap) || 0;
      var moreH = parseFloat(getComputedStyle(items).fontSize) * 1.5 + gap;
      for (var i = 0; i < kids.length; i++) {
        var hgt = kids[i].offsetHeight + gap;
        if (used + hgt > avail - moreH) break;
        used += hgt; shown++;
      }
      while (kids.length > shown) items.removeChild(items.lastChild);
      items.appendChild(el("div", "mon-more", "+" + (all - shown) + " more"));
    }
    function update(force) {
      var c = calendars[p.id] || { status: "loading", error: "", days: [], todo: [] };
      var today = c.today || "";
      var now = localNow();
      if (head) {
        var t = c.month ? new Date(c.month + "-15T12:00:00") : today ? new Date(today + "T12:00:00") : new Date();
        head.firstChild.textContent = p.title || t.toLocaleDateString([], { month: "long", year: "numeric" });
        small.textContent = c.status === "stale" ? "not updated" : "";
        small.className = c.status === "stale" ? "running" : "";
      }
      var sig = JSON.stringify(c) + now.slice(0, 13);
      if (sig === last && force !== true) return;
      last = sig;
      while (wrap.firstChild) wrap.removeChild(wrap.firstChild);
      detail.update();
      var dow = el("div", "mon-dow"), base = new Date(2024, 0, 1);    // a Monday
      for (var k = 0; k < 7; k++) {
        dow.appendChild(el("div", "", new Date(base.getTime() + k * 86400000).toLocaleDateString([], { weekday: "short" })));
      }
      wrap.appendChild(dow);
      var grid = el("div", "mon-grid");
      wrap.appendChild(grid);
      if (c.error) wrap.appendChild(el("div", "cal-err", c.error));
      var mon = c.month || today.slice(0, 7), cells = [], days = c.days.slice(0, 42);
      var rows = Math.max(1, Math.ceil(days.length / 7)), lastRow = (rows - 1) * 7;
      grid.style.gridTemplateRows = "repeat(" + rows + ", 1fr)";
      days.forEach(function (d, i) {
        var cell = el("div", "mon-day" + (d.date.slice(0, 7) !== mon && d.date !== today ? " out" : "") + (d.date === today ? " today" : "") +
                              (i % 7 >= 5 ? " wk" : "") + (i >= lastRow ? " lastrow" : ""));
        cell.appendChild(el("span", "mon-n", String(Number(d.date.slice(8, 10)))));
        var items = el("div", "mon-items");
        d.items.forEach(function (it) {
          items.appendChild(chip(it));
        });
        cell.onclick = function () { detail.open(d.date); };
        cell.appendChild(items);
        grid.appendChild(cell);
        cells.push([items, d.items.length]);
      });
      for (var b = days.length; b < rows * 7; b++) grid.appendChild(el("div", "mon-day blank lastrow"));   // after the month's end
      if (c.status === "loading") wrap.appendChild(el("div", "note", "Loading the calendar…"));
      cells.forEach(function (x) { fit(x[0], x[1]); });
    }
    var timer = setInterval(update, 60000);
    var onResize = function () { update(true); };
    window.addEventListener("resize", onResize);
    return { root: root, update: update, stop: function () { clearInterval(timer); window.removeEventListener("resize", onResize); } };
  }

  // ---- usage of Claude Code and Codex: marks, colors and wording as on the web UI's Usage page (after T3 Code's)
  var MARKS = { codex: ["100 100 411 411", "M252.794 108.802C289.191 99.0484 326.265 110.305 351.148 135.135C385.113 126.072 422.85 134.862 449.492 161.505C476.136 188.149 484.925 225.888 475.862 259.85V259.854C500.696 284.735 511.95 321.81 502.198 358.207C492.447 394.602 464.161 421.084 430.215 430.217C421.083 464.162 394.603 492.448 358.206 502.199C321.812 511.951 284.734 500.693 259.852 475.864C225.887 484.927 188.15 476.137 161.507 449.495C134.864 422.851 126.073 385.111 135.136 351.149C110.304 326.266 99.0496 289.192 108.801 252.795C118.552 216.4 146.84 189.918 180.784 180.785C189.917 146.841 216.396 118.553 252.794 108.802ZM374.292 407.145C374.292 411.271 372.092 415.086 368.517 417.148L283.723 466.102C302.487 480.585 327.555 486.459 352.217 479.852C386.997 470.532 410.068 439.312 410.555 405.006V317.717C410.555 315.08 409.125 312.621 406.843 311.303L374.292 292.509V407.145ZM251.868 415.897C248.296 417.959 243.893 417.959 240.317 415.897L155.526 366.942C152.366 390.436 159.811 415.08 177.866 433.136H177.863C203.325 458.594 241.896 462.962 271.85 446.232L347.449 402.586C349.735 401.268 351.148 398.8 351.148 396.163V358.579L251.868 415.897ZM368.602 220.628C366.319 219.309 363.474 219.318 361.191 220.637L328.641 239.431L427.921 296.749C431.496 298.811 433.697 302.627 433.697 306.752V404.661C455.622 395.654 473.244 376.881 479.851 352.218C489.169 317.442 473.668 281.85 444.201 264.274L368.602 220.628ZM177.303 206.34C155.377 215.348 137.756 234.122 131.148 258.783C121.832 293.561 137.331 329.153 166.799 346.727L242.398 390.373C244.68 391.692 247.525 391.684 249.807 390.366L282.357 371.572L183.078 314.253C179.504 312.189 177.303 308.375 177.303 304.251V206.34ZM259.849 279.145V331.858L305.5 358.213L351.15 331.858V279.145L305.5 252.789L259.849 279.145ZM327.276 144.9C308.512 130.418 283.445 124.543 258.782 131.15C224.002 140.471 200.931 171.691 200.445 205.995V293.286C200.445 295.923 201.875 298.381 204.158 299.7L236.707 318.493V203.856C236.707 199.731 238.909 195.916 242.483 193.853L327.276 144.9ZM433.137 177.867C407.675 152.407 369.103 148.038 339.149 164.769L263.55 208.415C261.265 209.734 259.852 212.202 259.852 214.838V252.423L359.132 195.105C362.703 193.041 367.108 193.041 370.682 195.105L455.473 244.06C458.635 220.567 451.189 195.922 433.135 177.867H433.137Z"],
                claude: ["0 0 256 257", "m50.228 170.321 50.357-28.257.843-2.463-.843-1.361h-2.462l-8.426-.518-28.775-.778-24.952-1.037-24.175-1.296-6.092-1.297L0 125.796l.583-3.759 5.12-3.434 7.324.648 16.202 1.101 24.304 1.685 17.629 1.037 26.118 2.722h4.148l.583-1.685-1.426-1.037-1.101-1.037-25.147-17.045-27.22-18.017-14.258-10.37-7.713-5.25-3.888-4.925-1.685-10.758 7-7.713 9.397.649 2.398.648 9.527 7.323 20.35 15.75L94.817 91.9l3.889 3.24 1.555-1.102.195-.777-1.75-2.917-14.453-26.118-15.425-26.572-6.87-11.018-1.814-6.61c-.648-2.723-1.102-4.991-1.102-7.778l7.972-10.823L71.42 0 82.05 1.426l4.472 3.888 6.61 15.101 10.694 23.786 16.591 32.34 4.861 9.592 2.592 8.879.973 2.722h1.685v-1.556l1.36-18.211 2.528-22.36 2.463-28.776.843-8.1 4.018-9.722 7.971-5.25 6.222 2.981 5.12 7.324-.713 4.73-3.046 19.768-5.962 30.98-3.889 20.739h2.268l2.593-2.593 10.499-13.934 17.628-22.036 7.778-8.749 9.073-9.657 5.833-4.601h11.018l8.1 12.055-3.628 12.443-11.342 14.388-9.398 12.184-13.48 18.147-8.426 14.518.778 1.166 2.01-.194 30.46-6.481 16.462-2.982 19.637-3.37 8.88 4.148.971 4.213-3.5 8.62-20.998 5.184-24.628 4.926-36.682 8.685-.454.324.519.648 16.526 1.555 7.065.389h17.304l32.21 2.398 8.426 5.574 5.055 6.805-.843 5.184-12.962 6.611-17.498-4.148-40.83-9.721-14-3.5h-1.944v1.167l11.666 11.406 21.387 19.314 26.767 24.887 1.36 6.157-3.434 4.86-3.63-.518-23.526-17.693-9.073-7.972-20.545-17.304h-1.36v1.814l4.73 6.935 25.017 37.59 1.296 11.536-1.814 3.76-6.481 2.268-7.13-1.297-14.647-20.544-15.1-23.138-12.185-20.739-1.49.843-7.194 77.448-3.37 3.953-7.778 2.981-6.48-4.925-3.436-7.972 3.435-15.749 4.148-20.544 3.37-16.333 3.046-20.285 1.815-6.74-.13-.454-1.49.194-15.295 20.999-23.267 31.433-18.406 19.702-4.407 1.75-7.648-3.954.713-7.064 4.277-6.286 25.47-32.405 15.36-20.092 9.917-11.6-.065-1.686h-.583L44.07 198.125l-12.055 1.555-5.185-4.86.648-7.972 2.463-2.593 20.35-13.999-.064.065Z"],
                antigravity: ["0 0 24 24", "M12 2C12.8 7.6 16.4 11.2 22 12C16.4 12.8 12.8 16.4 12 22C11.2 16.4 7.6 12.8 2 12C7.6 11.2 11.2 7.6 12 2Z"] };
  function svg(tag, attrs) {
    var e = document.createElementNS("http://www.w3.org/2000/svg", tag);
    Object.keys(attrs).forEach(function (k) { e.setAttribute(k, attrs[k]); });
    return e;
  }
  function usageHead(t) {
    var h = el("div", "us-head"), m = svg("svg", { viewBox: MARKS[t.provider][0], "class": "us-mark " + t.provider });
    m.appendChild(svg("path", { d: MARKS[t.provider][1], "fill-rule": "evenodd" }));
    h.appendChild(m);
    h.appendChild(el("span", "", t.name));
    return h;
  }
  function short(v) {
    if (v < 1000) return String(Math.round(v));
    var s = v / 1000, i = 0;
    while (Number(s.toFixed(s >= 100 ? 0 : 1)) >= 1000 && i < 3) { s /= 1000; i++; }
    return s.toFixed(s >= 100 ? 0 : 1).replace(/\.0$/, "") + "KMBT"[i];
  }
  function usd(v) { return "$" + v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
  function duration(ms) {
    var m = Math.max(1, Math.floor(ms / 60000)), d = Math.floor(m / 1440), h = Math.floor(m % 1440 / 60);
    return d ? d + "d " + h + "h" : h ? h + "h " + m % 60 + "m" : m + "m";
  }

  function usageLimits(accounts, now) {
    var cols = el("div", "us-cols");
    accounts.forEach(function (a) {
      var box = el("div", a.provider), h = usageHead(a);
      var extra = [a.plan, a.credits ? a.credits + (a.credits === 1 ? " reset credit" : " reset credits") : ""];
      h.appendChild(el("small", a.stale ? "warn" : "", a.stale ? "not updated" : extra.filter(Boolean).join(" · ")));
      box.appendChild(h);
      if (!a.windows.length) box.appendChild(el("div", "us-note", a.error || "No limits reported."));
      a.windows.forEach(function (w) {
        var left = Math.round(100 - w.used), row = el("div", "us-win"), bar = el("div", "us-bar"), fill = el("i", a.provider);
        row.appendChild(el("span", "l", w.label));
        fill.style.width = left + "%";
        bar.appendChild(fill);
        if (w.resets_at && w.minutes && w.resets_at > now) {      // where an even pace would be now
          var even = el("u", "");
          even.style.left = Math.min(99, Math.max(1, (w.resets_at - now) / (w.minutes * 600))) + "%";
          bar.appendChild(even);
        }
        row.appendChild(bar);
        row.appendChild(el("b", left <= 0 ? "out" : left <= 15 ? "low" : "", left + "% left"));
        row.appendChild(el("small", "", !w.resets_at ? "" : w.resets_at <= now ? "resets now" : duration(w.resets_at - now)));
        box.appendChild(row);
      });
      cols.appendChild(box);
    });
    return cols;
  }

  function usageHistory(h, wrap, openLimits) {
    var cols = el("div", "us-summary"), peak = 0, fmt = h.metric === "tokens" ? short : usd;
    h.tools.forEach(function (t) {
      var head = usageHead(t);
      var label = head.lastChild;
      label.appendChild(el("small", "", usd(t.cost) + (t.unpriced ? "*" : "") + " · " + short(t.tokens) + " tokens"));
      cols.appendChild(head);
      peak = Math.max.apply(null, t.series.concat(peak));
    });
    wrap.appendChild(cols);
    if (!h.tools.length) cols.appendChild(el("div", "us-note", "No usage in this time."));
    if (h.tools.some(function (t) { return t.unpriced; })) wrap.appendChild(el("small", "us-note", "* Some usage has no price"));
    if (!peak) return;
    var chart = el("div", "us-chart"), g = svg("svg", { viewBox: "0 0 100 100", preserveAspectRatio: "none" });
    h.tools.forEach(function (t) {
      var n = t.series.length, line = t.series.map(function (v, i) {
        return (i ? "L" : "M") + (n > 1 ? i / (n - 1) * 100 : 50).toFixed(2) + " " + (98 - v / peak * 95).toFixed(2);
      }).join("");
      if (n < 2) return;
      g.appendChild(svg("path", { d: line + "L100 98L0 98Z", "class": "area " + t.provider }));
      g.appendChild(svg("path", { d: line, "class": "line " + t.provider, "vector-effect": "non-scaling-stroke" }));
    });
    function name(x) {
      return typeof x === "number" ? pad(new Date(x).getHours()) + ":" + pad(new Date(x).getMinutes())
        : x ? new Date(x + "T12:00:00").toLocaleDateString([], { day: "numeric", month: "short" }) : "";
    }
    var axis = el("div", "us-axis");
    axis.appendChild(el("span", "", name(h.first)));
    axis.appendChild(el("span", "", "peak " + fmt(peak) + (h.days === 1 ? " in an hour" : " in a day")));
    axis.appendChild(el("span", "", h.days === 1 ? "now" : "today"));
    var probe = svg("line", { y1: 0, y2: 100, "class": "probe", "vector-effect": "non-scaling-stroke" });
    var peakLabel = axis.children[1], original = peakLabel.textContent, selected = -1;
    g.onclick = function (event) {
      event.stopPropagation();
      var rect = g.getBoundingClientRect(), n = h.tools[0].series.length;
      var i = Math.round(Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width)) * (n - 1));
      if (selected === i && openLimits) { openLimits(); return; }
      selected = selected === i ? -1 : i;
      if (selected < 0) {
        probe.remove();
        peakLabel.textContent = original;
      } else {
        var x = n > 1 ? i * 100 / (n - 1) : 50;
        probe.setAttribute("x1", x);
        probe.setAttribute("x2", x);
        g.appendChild(probe);
        var date = new Date(typeof h.first === "number" ? h.first + i * 3600000 : h.first + "T12:00:00");
        if (typeof h.first !== "number") date.setDate(date.getDate() + i);
        peakLabel.textContent = date.toLocaleDateString([], { day:"numeric", month:"short" }) +
          (h.days === 1 ? " · " + name(date.getTime()) : "");
      }
      h.tools.forEach(function (t, j) {
        var label = cols.children[j].querySelector("small"), v = t.series[i] || 0;
        if (!label.dataset.total) label.dataset.total = label.textContent;
        label.textContent = selected < 0 ? label.dataset.total : h.metric === "tokens" ?
          v.toLocaleString() + " tokens" : usd(v) + (t.unpriced ? "*" : "");
      });
    };
    chart.appendChild(g);
    chart.appendChild(axis);
    wrap.appendChild(chart);
  }

  function usageSection(p, root, box) {
    var frame = el("div", "wrap"), wrap = el("div", "us-content"), last = "", limits = p.usage_show === "limits";
    var caption = el("strong", ""), tabs = el("div", "us-tabs"), footer = el("div", "us-footer");
    frame.style.fontSize = p.font_size + "vh";
    frame.appendChild(wrap);
    box.appendChild(frame);
    function openLimits() { select(true); }
    function select(showLimits) {
      if (limits === showLimits) return;
      limits = showLimits;
      last = "";
      wrap.scrollTop = 0;
      update();
    }
    if (p.usage_show === "both") {
      root.classList.add("switchable");
      root.onclick = function () { select(!limits); };
      // Keep the targets fixed across redraws. A compatibility click after a tap selects the same view.
      tabs.onclick = function (e) { e.stopPropagation(); };
      ["History", "Limits"].forEach(function (label, i) {
        var button = el("button", "us-toggle", label);
        button.onclick = function () { select(i === 1); };
        button.onpointerdown = function (e) {
          if (e.isPrimary && e.button === 0) select(i === 1);
        };
        tabs.appendChild(button);
      });
      footer.appendChild(caption);
      footer.appendChild(tabs);
      frame.appendChild(footer);
    }
    function update() {
      var u = usage[p.id] || { enabled: true, accounts: null, history: null }, now = Date.now();
      var sig = JSON.stringify(u) + (limits ? Math.floor(now / 30000) : "");       // the countdowns move on
      if (sig === last) return;
      last = sig;
      wrap.textContent = "";
      footer.hidden = !u.enabled;
      if (!u.enabled) { wrap.appendChild(el("div", "us-note", "Usage tracking is off in telerouter.")); return; }
      if (!tabs.children.length) wrap.appendChild(caption);
      var h = u.history;
      if (tabs.children.length) {
        tabs.children[0].setAttribute("aria-pressed", String(!limits));
        tabs.children[1].setAttribute("aria-pressed", String(limits));
      }
      caption.textContent = limits ? "Limits remaining" : !h ? "History" :
        (h.days === 1 ? "Last 24 hours" : "Last " + h.days + " days") + " · " + (h.metric === "tokens" ? "Tokens" : "Cost");
      if (limits) {
        if (!u.accounts) wrap.appendChild(el("div", "us-note", "Reading the limits…"));
        else if (!u.accounts.length) wrap.appendChild(el("div", "us-note", "No limits: no connected machine has Claude Code, Codex or Antigravity."));
        else wrap.appendChild(usageLimits(u.accounts, now));
      } else {
        if (u.history) usageHistory(u.history, wrap, p.usage_show === "both" ? openLimits : null);
        else wrap.appendChild(el("div", "us-note", "Loading the history…"));
      }
    }
    var timer = setInterval(update, 30000);
    return { root: root, update: update, stop: function () { clearInterval(timer); } };
  }

  function localNow() {
    var d = new Date();
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + "T" + pad(d.getHours()) + ":" + pad(d.getMinutes());
  }

  // long summaries scroll slowly, pause at the end, and start over
  var scrollWait = new WeakMap();
  setInterval(function () {
    if (body.classList.contains("active")) return;
    var boxes = panelsEl.querySelectorAll(".task .text, .calendar .text"), now = Date.now();
    for (var i = 0; i < boxes.length; i++) {
      var b = boxes[i], max = b.scrollHeight - b.clientHeight;
      if (max <= 2) { b.scrollTop = 0; continue; }
      var w = scrollWait.get(b);
      if (w === undefined) { scrollWait.set(b, now + 6000); continue; }
      if (now < w) continue;
      if (b.scrollTop >= max - 1) {
        if (w === 0) { scrollWait.set(b, now + 6000); continue; }
        b.scrollTop = 0;
        scrollWait.set(b, now + 6000);
      } else {
        b.scrollTop += 1;
        if (b.scrollTop >= max - 1) scrollWait.set(b, 0);
      }
    }
  }, 50);

  function setScreen(sc, fontFamily, tk, cals, us) {
    screen = sc || DEFAULT;
    tasks = tk || {};
    calendars = cals || {};
    usage = us || {};
    applyScreen(fontFamily);
  }

  // ---- call approval: "Calling X (number)... Do you approve?" with Yes / No ---------------------------------
  function showAsk(a) {
    clearInterval(askTimer);
    ask = a ? { id: a.id, token: a.token, until: Date.now() + a.expires_in * 1000 } : null;
    if (!ask) { askEl.hidden = true; return; }
    askQ.textContent = a.question || "";
    askYes.disabled = askNo.disabled = false;
    askEl.hidden = false;
    function left() {
      var s = Math.round((ask.until - Date.now()) / 1000);
      if (s <= 0) { showAsk(null); return; }
      askLeft.textContent = "Expires in " + Math.floor(s / 60) + ":" + pad(s % 60);
    }
    left();
    askTimer = setInterval(left, 1000);
  }
  function answer(yes) {
    if (!ask) return;
    askYes.disabled = askNo.disabled = true;
    fetch("/approval", { method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" },
                         body: JSON.stringify({ id: ask.id, token: ask.token, answer: yes ? "yes" : "no" }) })
      .then(function (r) {
        if (r.ok || r.status === 409) showAsk(null);
        else askYes.disabled = askNo.disabled = false;
      })
      .catch(function () { askYes.disabled = askNo.disabled = false; });
  }
  askYes.addEventListener("click", function () { answer(true); });
  askNo.addEventListener("click", function () { answer(false); });

  var ACT_MAX = 5;                                     // rows of the activity pill

  // ---- events ------------------------------------------------------------------------------------------------
  function handle(ev) {
    if (ev.type === "snapshot" || ev.type === "activity" || (ev.type === "connected" && !ev.connected)) {
      var live = document.getElementById("liveActivity");
      var acts = ev.activity || [], fits = acts.length > ACT_MAX ? ACT_MAX - 1 : acts.length;
      live.hidden = !acts.length;
      live.textContent = "";
      acts.slice(0, fits).forEach(function (a) {
        var row = el("div", "act" + (a.t3 ? " t3" : "") + (a.waiting ? " waiting" : ""));
        row.appendChild(el("span", "what", a.label));
        row.appendChild(el("span", "how", a.text));
        live.appendChild(row);
      });
      if (acts.length > fits) live.appendChild(el("div", "act more", "+" + (acts.length - fits) + " more"));
      if (ev.type === "connected") showAsk(null);
    }
    if (ev.type === "snapshot") {
      nameEl.textContent = ev.name || "telerouter";
      assistant = ev.assistant || "Assistant";
      dot.classList.toggle("on", !!ev.connected);
      turns = ev.turns || [];
      partial = ev.partial || "";
      if (frames === null) frames = (ev.frames || []).join(" ");
      else if ((ev.frames || []).join(" ") !== frames) { location.reload(); return; }
      setScreen(ev.screen, ev.font_family, ev.tasks, ev.calendars, ev.usage);
      renderTurns();
      setState(ev.connected ? ev.state : "offline");
      showAsk(ev.approval || null);
    } else if (ev.type === "approval") {
      showAsk(ev.approval || null);
    } else if (ev.type === "screen") {
      // a website from a new origin needs a new CSP: load the page again (it is served with the new one)
      if (frames !== null && (ev.frames || []).join(" ") !== frames) { location.reload(); return; }
      setScreen(ev.screen, ev.font_family, ev.tasks, ev.calendars, ev.usage);
    } else if (ev.type === "name") {
      nameEl.textContent = ev.name || "telerouter";
      assistant = ev.assistant || "Assistant";
      renderTurns();
    } else if (ev.type === "connected") {
      dot.classList.toggle("on", !!ev.connected);
      setState(ev.connected ? "idle" : "offline");
    } else if (ev.type === "state") {
      if (ev.state === "listening" && turns.length) {
        // a new turn starts: keep only the last exchange as faded context
        turns = turns.slice(-2);
        renderTurns();
      }
      if ((ev.state === "idle" || ev.state === "offline") && partial) {
        partial = "";
        renderTurns();
      }
      setState(ev.state);
    } else if (ev.type === "partial") {
      partial = ev.text || "";
      lastActivity = Date.now();
      renderTurns();
      tick();
    } else if (ev.type === "transcript") {
      // the final words replace the live bubble in place (no second entry animation)
      var still = ev.role === "user" && !!partial;
      if (ev.role === "user") partial = "";
      turns.push({ role: ev.role, text: ev.text, t: ev.t, still: still });
      if (turns.length > 6) turns = turns.slice(-6);
      lastActivity = Date.now();
      renderTurns();
      tick();
    }
  }

  function connect() {
    var es = new EventSource("/events");
    es.onmessage = function (m) {
      try { handle(JSON.parse(m.data)); } catch (e) { /* ignore a bad frame */ }
    };
    es.onerror = function () {
      dot.classList.remove("on");
    };
  }

  // tell the client (and so the layout editor) how big this screen is
  var sizeTimer = 0;
  function reportSize() {
    clearTimeout(sizeTimer);
    sizeTimer = setTimeout(function () {
      fetch("/size?w=" + Math.round(window.innerWidth) + "&h=" + Math.round(window.innerHeight),
            { cache: "no-store" }).catch(function () {});
    }, 500);
  }
  window.addEventListener("resize", reportSize);

  setInterval(tick, 1000);
  applyScreen("");
  connect();
  reportSize();
})();
"""

ASSETS = {
    "/": ("text/html; charset=utf-8", PAGE.encode()),
    "/display.css": ("text/css; charset=utf-8", CSS.encode()),
    "/display.js": ("text/javascript; charset=utf-8", JS.encode()),
}
