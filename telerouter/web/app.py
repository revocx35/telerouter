"""Web UI + API (HTTPS), speaker WebSocket, client installer, MCP endpoint."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import re
import secrets
import tarfile
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel, Field, ValidationError
from starlette.middleware.base import BaseHTTPMiddleware

from .. import browser as browsermod
from .. import gmail as gmailmod
from ..browser import BrowserError
from .. import phonecalls
from .. import screens as screensmod
from .. import security
from .. import sso as ssomod
from .. import tmux as tmuxmod
from ..agents import ssh as sshmod
from ..agents.machine import CLAUDE_MODELS
from ..agents.runtime import AgentError
from ..engine import Engine
from ..logbuffer import LogBuffer
from ..memory import MemError, Who
from ..models import (SECRET_FIELDS, TelegramBot, Admin, Agent, VoiceAgent, CallSettings, CastDevice, Client, Contact, Enrollment, ExternalMcpServer,
                      GmailSettings, Integration, Machine, McpToken, Pbx, QuietHours, NoWasteSettings, ScheduledTask, SecuritySettings, Speaker, SsoSettings,
                      UsagePrices, VoiceSettings, FONTS, Screen)
from ..router.calls import CallError
from ..router.integrations import IntegrationError, fetch_ca, fetch_certificate
from ..settings import Settings
from ..store import Store, write_private
from ..tls import TlsFiles
from ..usage import UsageError
from ..voice import cast as castmod
from ..voice.client_conn import ClientConn
from ..voice.speaker import VirtualSpeaker

log = logging.getLogger("telerouter.web")

STATIC = Path(__file__).parent / "static"
CLIENT_SRC = Path(__file__).resolve().parents[2] / "client"
MAX_WS_BINARY = 64 * 1024
MAX_WS_TEXT = 16 * 1024         # a phone's contact list (phonecalls.py) is the largest message

CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "font-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")


# -- request bodies ---------------------------------------------------------------------------------------
class UsageRefresh(BaseModel):
    automatic: bool = False


class UsageEnabled(BaseModel):
    enabled: bool


class UsageOptions(BaseModel):
    antigravity_gemini_only: bool


class AdminUsername(BaseModel):
    username: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._@-]+$")


class UsernameChange(AdminUsername):
    current: str = Field(max_length=256)


class SetupBody(AdminUsername):
    setup_code: str = Field(max_length=64)
    password: str = Field(max_length=256)


class LoginBody(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=256)


class CodeBody(BaseModel):
    code: str = Field(max_length=16)


class PasswordChange(BaseModel):
    current: str = Field(max_length=256)
    new: str = Field(max_length=256)


class EnrollStart(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    room: str = Field(default="", max_length=64)


class EnrollBody(BaseModel):
    code: str = Field(max_length=16)
    name: str = Field(default="", max_length=64)
    platform: str = Field(default="", max_length=64)


class SsoBody(BaseModel):
    password: str = Field(max_length=256)
    sso: dict


class TextBody(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class CallBody(BaseModel):
    speaker_id: str = Field(max_length=16)


class HostKeyBody(BaseModel):
    host: str = Field(max_length=253)
    port: int = Field(default=22, ge=1, le=65535)


class UrlBody(BaseModel):
    url: str = Field(max_length=300)


class TmuxSend(BaseModel):
    """What the tmux page types into a pane: some text (pasted) and/or one key, then optionally Enter."""
    text: str = Field(default="", max_length=4000)
    key: str = Field(default="", max_length=16)
    enter: bool = False


class TmuxNew(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    folder: str = Field(default="~", max_length=200)
    run: Literal["agent", "claude", "hermes", "antigravity", "shell"] = "agent"


class MemFolder(BaseModel):
    path: str = Field(max_length=400)
    new_path: str | None = Field(default=None, max_length=400)
    description: str | None = Field(default=None, max_length=2000)


class MemNote(BaseModel):
    folder: str | None = Field(default=None, max_length=400)
    title: str | None = Field(default=None, max_length=200)
    body: str | None = Field(default=None, max_length=100_000)
    version: int | None = None


class MemMessage(BaseModel):
    to: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=4000)
    project: str = Field(default="", max_length=120)
    reply_to: int | None = None


# -- helpers --------------------------------------------------------------------------------------------------
def redact(obj: Any) -> Any:
    """Secrets become "" plus "<field>_set": true. Never send a secret back to the browser."""
    if isinstance(obj, BaseModel):
        obj = obj.model_dump()
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in SECRET_FIELDS:
                out[k] = ""
                out[f"{k}_set"] = bool(v)
            else:
                out[k] = redact(v)
        return out
    if isinstance(obj, list):
        return [redact(x) for x in obj]
    return obj


def merge(model_cls, existing: BaseModel | None, payload: dict, protected: set[str] = frozenset()):
    """Validate an update; an empty secret keeps the stored one; `protected` fields can't be set."""
    data = existing.model_dump() if existing else {}
    for k, v in payload.items():
        if k.endswith("_set") or k in protected:
            continue
        if k in SECRET_FIELDS and v in ("", None) and existing is not None:
            continue
        data[k] = v
    try:
        return model_cls.model_validate(data)
    except ValidationError as e:
        msg = "; ".join(f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors())
        raise HTTPException(422, msg) from e


def find(items: list, oid: str):
    for x in items:
        if x.id == oid:
            return x
    raise HTTPException(404, "not found")


def replace(items: list, item) -> None:
    for i, x in enumerate(items):
        if x.id == item.id:
            items[i] = item
            return


def _networks(spec: str) -> list:
    nets = []
    for part in spec.split(","):
        part = part.strip()
        if part == "private":
            nets += [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                                                       "127.0.0.0/8", "::1/128", "fc00::/7")]
        elif part:
            nets.append(ipaddress.ip_network(part, strict=False))
    return nets


def cross_site(headers) -> bool:
    """A browser request started by another site (Fetch Metadata)."""
    return headers.get("sec-fetch-site", "") in ("cross-site", "same-site")


def setup_logging(settings: Settings, buffer: LogBuffer) -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not any(type(h) is logging.StreamHandler for h in root.handlers):
        sh = logging.StreamHandler()
        sh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
        root.addHandler(sh)
    buffer.setLevel(logging.INFO)
    root.addHandler(buffer)
    logging.getLogger("telerouter").setLevel(settings.log_level)
    for noisy in ("httpx", "uvicorn.access", "asyncssh"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def client_tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for p in sorted(CLIENT_SRC.rglob("*")):
            rel = p.relative_to(CLIENT_SRC)
            if any(part in ("__pycache__", ".pytest_cache") or part.endswith(".egg-info") for part in rel.parts):
                continue
            if p.is_file() and p.name != "install.sh":
                tar.add(p, arcname=f"telerouter-client/{rel}")
    return buf.getvalue()


# =============================================================================================================
def create_app(settings: Settings, tls: TlsFiles, logbuf: LogBuffer | None = None,
               store: Store | None = None, engine: Engine | None = None) -> tuple[FastAPI, FastAPI]:
    """Returns (public HTTPS app, loopback MCP app)."""
    logbuf = logbuf or LogBuffer()
    store = store or Store(settings.data_dir)
    engine = engine or Engine(settings, store)
    cfg = store.config
    trusted = _networks(settings.trusted_proxies)
    throttle = security.LoginThrottle()
    totp_replay = security.TotpReplay()
    sec = cfg.security
    sessions = security.SessionStore(sec.session_idle_minutes * 60, sec.session_absolute_hours * 3600)
    hash_slots = asyncio.Semaphore(2)
    tarball = client_tarball() if CLIENT_SRC.exists() else b""
    setup_code_path = Path(settings.data_dir) / "setup-code"
    sso = ssomod.Sso(lambda: cfg.sso)

    def setup_code() -> str:
        if settings.setup_code:
            return settings.setup_code
        if not setup_code_path.exists():
            write_private(setup_code_path, security.new_enrollment_code())
        return setup_code_path.read_text().strip()

    if cfg.admin is None:
        log.warning("first start: open the web UI and create the admin account with setup code %s", setup_code())

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        log.info("telerouter %s starting (https :%d, sip udp :%d, rtp %d-%d)", settings.version,
                 settings.https_port, settings.sip_port, settings.rtp_port_min, settings.rtp_port_max)
        await engine.start()
        yield
        await engine.stop()

    app = FastAPI(title="telerouter", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.engine = engine
    app.state.store = store
    app.state.sessions = sessions
    app.state.throttle = throttle
    app.state.sso = sso

    # -- client IP / security headers / auth ---------------------------------------------------------------
    def client_ip(request: Request | WebSocket) -> str:
        peer = request.client.host if request.client else "unknown"
        try:
            ip = ipaddress.ip_address(peer)
        except ValueError:
            return peer
        if not any(ip in n for n in trusted):
            return peer
        for hop in reversed([h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]):
            try:
                if not any(ipaddress.ip_address(hop) in n for n in trusted):
                    return hop
            except ValueError:
                return peer
        return peer

    PUBLIC = {"/api/health", "/api/session", "/api/setup", "/api/login", "/api/login/totp", "/api/logout",
              "/api/client/enroll", "/api/oidc/start", "/api/oidc/callback", "/api/gmail/callback"}

    class Guard(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            path = request.url.path
            if path.startswith("/api/"):
                if path not in PUBLIC:
                    s = sessions.get(request.cookies.get(security.COOKIE))
                    if not s or s.pending_totp:
                        return JSONResponse({"detail": "login required"}, status_code=401)
                    request.state.session = s
                    if request.method not in ("GET", "HEAD", "OPTIONS"):
                        sent = request.headers.get("x-csrf-token", "")
                        if cross_site(request.headers) or not hmac.compare_digest(sent, s.csrf):
                            return JSONResponse({"detail": "CSRF check failed"}, status_code=403)
                elif request.method == "POST" and path != "/api/client/enroll" and cross_site(request.headers):
                    return JSONResponse({"detail": "cross-site request refused"}, status_code=403)
            resp = await call_next(request)
            h = resp.headers
            h["Content-Security-Policy"] = CSP
            h["X-Frame-Options"] = "DENY"
            h["X-Content-Type-Options"] = "nosniff"
            h["Referrer-Policy"] = "no-referrer"
            h["Strict-Transport-Security"] = "max-age=31536000"
            h["Cross-Origin-Opener-Policy"] = "same-origin"
            h["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
            if path.startswith(("/api/", "/v1/")) or path == "/":
                h["Cache-Control"] = "no-store"
            elif path.startswith("/static/"):
                h["Cache-Control"] = "no-cache"      # revalidate (ETag): a WebView otherwise keeps an old app.js for days
            return resp

    app.add_middleware(Guard)

    async def check_password(password: str, stored: str | None) -> bool:
        async with hash_slots:
            return await asyncio.to_thread(security.verify_password, password, stored)

    def charge(*keys: str) -> None:
        try:
            throttle.begin(*keys)
        except security.Locked as e:
            raise HTTPException(429, "too many attempts, try again later",
                                headers={"Retry-After": str(int(e.retry_after) + 1)}) from e

    def start_session(request: Request, response: Response, username: str, pending: bool = False) -> security.Session:
        sessions.delete(request.cookies.get(security.COOKIE))        # rotate on login
        sid, s = sessions.create(username, pending_totp=pending)
        response.set_cookie(security.COOKIE, sid, httponly=True, secure=True, samesite="strict", path="/")
        return s

    # -- auth endpoints ------------------------------------------------------------------------------------------
    @app.get("/api/health")
    async def health():
        return {"ok": True}

    @app.get("/api/session")
    async def session(request: Request):
        s = sessions.get(request.cookies.get(security.COOKIE))
        return {"setup_needed": cfg.admin is None, "logged_in": bool(s and not s.pending_totp),
                "totp_needed": bool(s and s.pending_totp), "username": s.username if s else "",
                "csrf": s.csrf if s and not s.pending_totp else "", "version": settings.version,
                "sso": {"label": cfg.sso.label, "auto": cfg.sso.auto_redirect} if cfg.sso.enabled and cfg.admin else None}

    @app.post("/api/setup")
    async def setup(body: SetupBody, request: Request, response: Response):
        if cfg.admin is not None:
            raise HTTPException(409, "already set up")
        ip = client_ip(request)
        charge(f"ip:{ip}", "setup")
        if not hmac.compare_digest(body.setup_code.strip().upper().encode(), setup_code().upper().encode()):
            log.warning("wrong setup code from %s", ip)
            raise HTTPException(401, "wrong setup code")
        problem = security.password_problem(body.password, body.username)
        if problem:
            throttle.success(f"ip:{ip}", "setup")
            raise HTTPException(422, problem)
        throttle.success(f"ip:{ip}", "setup")
        cfg.admin = Admin(username=body.username, password_hash=await asyncio.to_thread(security.hash_password,
                                                                                        body.password))
        store.save()
        setup_code_path.unlink(missing_ok=True)
        log.info("admin account '%s' created from %s", body.username, ip)
        start_session(request, response, body.username)
        return {"ok": True}

    @app.post("/api/login")
    async def login(body: LoginBody, request: Request, response: Response):
        ip = client_ip(request)
        user = body.username.strip().lower()
        charge(f"ip:{ip}", f"user:{user}")
        admin = cfg.admin
        ok = await check_password(body.password, admin.password_hash if admin else None)
        if not ok or not admin or not hmac.compare_digest(user.encode(), admin.username.lower().encode()):
            log.warning("failed login for '%s' from %s", body.username[:64], ip)
            raise HTTPException(401, "wrong user name or password")
        throttle.success(f"ip:{ip}", f"user:{user}")
        pending = admin.totp_enabled
        start_session(request, response, admin.username, pending=pending)
        if not pending:
            log.info("admin login from %s", ip)
        return {"ok": True, "totp_needed": pending}

    @app.post("/api/login/totp")
    async def login_totp(body: CodeBody, request: Request, response: Response):
        s = sessions.get(request.cookies.get(security.COOKIE))
        if not s or not s.pending_totp or not cfg.admin:
            raise HTTPException(401, "log in first")
        ip = client_ip(request)
        charge(f"ip:{ip}", "totp")
        if not totp_replay.verify(cfg.admin.totp_secret, body.code):
            log.warning("wrong 2FA code from %s", ip)
            raise HTTPException(401, "wrong code")
        throttle.success(f"ip:{ip}", "totp")
        start_session(request, response, s.username)
        log.info("admin login (2FA) from %s", ip)
        return {"ok": True}

    @app.post("/api/logout")
    async def logout(request: Request, response: Response):
        sessions.delete(request.cookies.get(security.COOKIE))
        response.delete_cookie(security.COOKIE, path="/", secure=True, httponly=True, samesite="strict")
        return {"ok": True}

    @app.post("/api/account/username")
    async def change_username(body: UsernameChange, request: Request, response: Response):
        admin = cfg.admin
        assert admin
        ip = client_ip(request)
        keys = (f"ip:{ip}", f"user:{admin.username.lower()}")
        charge(*keys)
        if not await check_password(body.current, admin.password_hash):
            raise HTTPException(401, "current password is wrong")
        if sessions.get(request.cookies.get(security.COOKIE)) is not request.state.session:
            raise HTTPException(401, "please log in again")
        throttle.success(*keys)
        if body.username == admin.username:
            raise HTTPException(422, "enter a different user name")
        problem = security.password_problem(body.current, body.username)
        if problem:
            raise HTTPException(422, problem)
        admin.username = body.username
        store.save()
        sessions.clear()
        start_session(request, response, admin.username)
        log.info("admin user name changed from %s", ip)
        return {"ok": True}

    @app.post("/api/account/password")
    async def change_password(body: PasswordChange, request: Request, response: Response):
        admin = cfg.admin
        assert admin
        ip = client_ip(request)
        charge(f"ip:{ip}", f"user:{admin.username.lower()}")
        if not await check_password(body.current, admin.password_hash):
            raise HTTPException(401, "current password is wrong")
        throttle.success(f"ip:{ip}", f"user:{admin.username.lower()}")
        problem = security.password_problem(body.new, admin.username)
        if problem:
            raise HTTPException(422, problem)
        admin.password_hash = await asyncio.to_thread(security.hash_password, body.new)
        store.save()
        sessions.clear()                       # everyone else is logged out
        start_session(request, response, admin.username)
        log.info("admin password changed from %s", ip)
        return {"ok": True}

    @app.post("/api/account/totp/setup")
    async def totp_setup(request: Request):
        admin = cfg.admin
        assert admin
        if admin.totp_enabled:
            raise HTTPException(409, "2FA is already on")
        secret = security.new_totp_secret()
        request.state.session.totp_candidate = secret     # type: ignore[attr-defined]
        uri = security.totp_uri(secret, admin.username)
        return {"secret": secret, "uri": uri, "qr": _qr_data_url(uri)}

    @app.post("/api/account/totp/enable")
    async def totp_enable(body: CodeBody, request: Request):
        admin = cfg.admin
        assert admin
        secret = getattr(request.state.session, "totp_candidate", "")
        if not secret or not totp_replay.verify(secret, body.code):
            raise HTTPException(401, "wrong code - check the time on your phone")
        admin.totp_secret, admin.totp_enabled = secret, True
        store.save()
        log.info("2FA enabled for %s", admin.username)
        return {"ok": True}

    @app.post("/api/account/totp/disable")
    async def totp_disable(body: LoginBody, request: Request):
        admin = cfg.admin
        assert admin
        ip = client_ip(request)
        charge(f"ip:{ip}", f"user:{admin.username.lower()}")
        if not await check_password(body.password, admin.password_hash):
            raise HTTPException(401, "wrong password")
        throttle.success(f"ip:{ip}", f"user:{admin.username.lower()}")
        admin.totp_secret, admin.totp_enabled = "", False
        store.save()
        log.info("2FA disabled for %s", admin.username)
        return {"ok": True}

    # -- single sign-on (OpenID Connect, e.g. Authentik) ---------------------------------------------------------
    SSO_COOKIE = "__Host-telerouter-sso"

    def from_proxy(request: Request) -> bool:
        try:
            ip = ipaddress.ip_address(request.client.host if request.client else "")
        except ValueError:
            return False
        return any(ip in n for n in trusted)

    def callback_url(request: Request, path: str = "/api/oidc/callback") -> str:
        """The address the browser used: Host, or X-Forwarded-Host from a trusted proxy (some proxies, e.g. Caddy
        towards an https upstream, send the upstream's address as Host)."""
        fwd = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
        host = fwd if fwd and from_proxy(request) else request.headers.get("host", "")
        if not re.fullmatch(r"([A-Za-z0-9.-]{1,253}|\[[0-9A-Fa-f:.]{2,45}\])(:\d{1,5})?", host):
            raise HTTPException(400, "bad Host header")
        return f"https://{host}{path}"

    def sso_failed() -> Response:
        r = RedirectResponse("/?sso=failed", status_code=303)
        r.delete_cookie(SSO_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
        return r

    @app.get("/api/oidc/start")
    async def oidc_start(request: Request):
        ip = client_ip(request)
        if not cfg.sso.enabled or cfg.admin is None:
            raise HTTPException(404, "single sign-on is off")
        try:
            throttle.check(f"ip:{ip}")
            url, binding = await sso.start(callback_url(request))
        except security.Locked:
            return sso_failed()
        except ssomod.SsoError as e:
            log.warning("single sign-on could not start: %s", e)
            return sso_failed()
        r = RedirectResponse(url, status_code=303)
        # SameSite=Lax: the provider's redirect back is a cross-site top-level navigation
        r.set_cookie(SSO_COOKIE, binding, max_age=sso.TTL, httponly=True, secure=True, samesite="lax", path="/")
        return r

    @app.get("/api/oidc/callback")
    async def oidc_callback(request: Request, state: str = "", code: str = "", error: str = ""):
        ip = client_ip(request)
        try:
            throttle.check(f"ip:{ip}")
        except security.Locked:
            return sso_failed()
        try:
            if cfg.admin is None:
                raise ssomod.SsoError("no admin account yet")
            claims = await sso.finish(state[:200], code[:2000], request.cookies.get(SSO_COOKIE, "")[:200], error)
            who = sso.allowed(claims)
            if not who:
                raise ssomod.SsoError(f"'{sso.who(claims)}' is not in the allowed users or groups")
        except ssomod.SsoError as e:
            with contextlib.suppress(security.Locked):
                throttle.begin(f"ip:{ip}")
            log.warning("single sign-on failed from %s: %s", ip, e)
            return sso_failed()
        throttle.success(f"ip:{ip}")
        r = RedirectResponse("/", status_code=303)
        r.delete_cookie(SSO_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
        start_session(request, r, cfg.admin.username)
        log.info("admin login via single sign-on (%s) from %s", who, ip)
        return r

    @app.get("/api/account/sso")
    async def get_sso(request: Request):
        return {"sso": redact(cfg.sso), "redirect_uri": callback_url(request)}

    @app.put("/api/account/sso")
    async def put_sso(body: SsoBody, request: Request):
        admin = cfg.admin
        assert admin
        ip = client_ip(request)
        charge(f"ip:{ip}", f"user:{admin.username.lower()}")
        if not await check_password(body.password, admin.password_hash):
            raise HTTPException(401, "wrong password")
        throttle.success(f"ip:{ip}", f"user:{admin.username.lower()}")
        new = merge(SsoSettings, cfg.sso, body.sso)
        if new.enabled:
            try:
                await sso.discovery(new)
            except ssomod.SsoError as e:
                raise HTTPException(422, f"the provider does not answer as expected: {e}") from e
        cfg.sso = new
        store.save()
        sso.forget()
        log.info("single sign-on %s (issuer %s) from %s", "on" if new.enabled else "off", new.issuer or "-", ip)
        return {"sso": redact(new), "redirect_uri": callback_url(request)}

    @app.get("/api/account")
    async def account():
        return {"username": cfg.admin.username if cfg.admin else "", "totp_enabled": bool(cfg.admin and cfg.admin.totp_enabled)}

    # -- status / logs / settings ---------------------------------------------------------------------------
    @app.get("/api/status")
    async def status():
        return engine.status()

    @app.get("/api/logs")
    async def logs(after: int = 0):
        return {"records": logbuf.since(after)}

    @app.get("/api/history")
    async def history():
        return {"history": list(reversed(store.history[-200:]))}

    @app.get("/api/settings")
    async def get_settings():
        return {"voice": cfg.voice.model_dump(), "calls": cfg.calls.model_dump(),
                "security": cfg.security.model_dump(), "default_agent_id": cfg.default_agent_id,
                "quiet": redact(cfg.quiet),
                "sip_port": settings.sip_port}

    @app.put("/api/settings")
    async def put_settings(payload: dict):
        if "voice" in payload:
            cfg.voice = merge(VoiceSettings, cfg.voice, payload["voice"])
        if "calls" in payload:
            cfg.calls = merge(CallSettings, cfg.calls, payload["calls"])
        if "quiet" in payload:
            cfg.quiet = merge(QuietHours, cfg.quiet, payload["quiet"])
        if "security" in payload:
            cfg.security = merge(SecuritySettings, cfg.security, payload["security"])
            sessions.idle_s = cfg.security.session_idle_minutes * 60
            sessions.absolute_s = cfg.security.session_absolute_hours * 3600
        if "default_agent_id" in payload:
            aid = str(payload["default_agent_id"] or "")
            if aid and not store.agent(aid):
                raise HTTPException(422, "unknown agent")
            cfg.default_agent_id = aid
        store.save()
        await engine.apply_config()
        return await get_settings()

    @app.get("/api/quiet/status")
    async def quiet_status():
        return await engine.quiet.status()

    @app.get("/api/quiet/sensors")
    async def quiet_sensors():
        try:
            return {"sensors": await engine.quiet.sensors()}
        except Exception as e:
            raise HTTPException(502, f"Home Assistant: {e}") from e

    @app.get("/api/speech")
    async def speech_info():
        h, wake, voices = await asyncio.gather(engine.speech.health(), engine.speech.wake_models(),
                                               engine.speech.voices())
        return {"health": h, "wake_models": wake, "voices": voices}

    @app.post("/api/speech/preview")
    async def speech_preview(body: TextBody):
        from ..media import pcm as pcmmod
        try:
            audio = await engine.speech.synthesize_all(body.text, cfg.voice.tts_voice)
        except Exception as e:
            raise HTTPException(503, f"text-to-speech failed: {e}") from e
        return Response(pcmmod.to_wav(audio), media_type="audio/wav")

    # -- speaker devices (clients) ------------------------------------------------------------------------------
    def own_address(request: Request) -> str:
        """An https address telerouter's own certificate covers: the one the page was opened with, unless that
        went through a reverse proxy with another certificate (e.g. a public name); then the LAN address.
        Clients that pin telerouter's CA need it (a proxy's certificate would rightly fail the pin)."""
        host = request.headers.get("host", f"localhost:{settings.https_port}")
        name = host[1:host.index("]")] if host.startswith("[") else host.rsplit(":", 1)[0]
        if name in tls.names:
            return f"https://{host}"
        lan = [n for n in tls.names if re.match(r"^\d+\.\d+\.\d+\.\d+$", n) and not n.startswith("127.")]
        if settings.advertise_ip in lan:
            lan.insert(0, settings.advertise_ip)
        return f"https://{lan[0]}:{settings.https_port}" if lan else f"https://{host}"

    def install_command(request: Request, code: str) -> dict:
        server = own_address(request)
        pin = f"sha256//{tls.server_spki}"
        cmd = (f"curl -fsSk --pinnedpubkey '{pin}' {server}/client/install.sh | "
               f"sh -s -- --server {server} --ca-sha256 {tls.ca_sha256} --code {code}")
        # the Android app: the internet address first (public certificate), the page's address, and telerouter's
        # own address with its CA fingerprint as the LAN backup
        host = request.headers.get("host", f"localhost:{settings.https_port}")
        q = {"v": "1", "server": f"https://{host}", "lan": server, "ca": tls.ca_sha256, "code": code}
        # Old clients also try the dashboard host when "public" is absent.
        # Behind browser-only authentication both routes must point to LAN.
        if settings.legacy_setup_lan_only:
            q["server"] = server
        public = "" if settings.legacy_setup_lan_only else settings.public_url
        if public and re.match(r"^https://[A-Za-z0-9.-]+(:\d{1,5})?$", public):
            q["public"] = public
        link = "telerouter://setup?" + urlencode(q)
        return {"server": server, "command": cmd, "ca_sha256": tls.ca_sha256, "spki_pin": pin, "app_link": link,
                "public_url": q.get("public", "")}

    @app.get("/api/clients")
    async def list_clients():
        now = time.time()
        return {"clients": redact(cfg.clients),
                "enrollments": [{"id": e.id, "name": e.name, "expires": e.expires} for e in cfg.enrollments
                                if e.expires > now]}

    @app.post("/api/clients/enroll")
    async def start_enroll(body: EnrollStart, request: Request):
        now = time.time()
        cfg.enrollments = [e for e in cfg.enrollments if e.expires > now][-10:]
        code = security.new_enrollment_code()
        try:
            name = Client(name=body.name).name
        except ValidationError as e:
            raise HTTPException(422, "invalid name") from e
        cfg.enrollments.append(Enrollment(name=name + (f"|{body.room}" if body.room else ""),
                                          code_hash=security.token_hash(code.upper()), expires=now + 900))
        store.save()
        return {"code": code, "expires": now + 900, **install_command(request, code)}

    @app.post("/api/client/enroll")
    async def enroll(body: EnrollBody, request: Request):
        ip = client_ip(request)
        charge(f"ip:{ip}", "enroll")
        now = time.time()
        h = security.token_hash(body.code.strip().upper())
        match = next((e for e in cfg.enrollments if e.expires > now and hmac.compare_digest(e.code_hash, h)), None)
        if not match:
            log.warning("invalid speaker enrollment code from %s", ip)
            raise HTTPException(401, "invalid or expired code")
        throttle.success(f"ip:{ip}", "enroll")
        cfg.enrollments.remove(match)
        name, _, room = match.name.partition("|")
        if len(cfg.clients) >= 100:
            raise HTTPException(409, "too many speakers")
        token = security.new_token("trc_")
        c = Client(name=name, room=room, token_hash=security.token_hash(token), platform=body.platform[:64])
        cfg.clients.append(c)
        if not store.speaker(c.id) and len(cfg.speakers) < 100:     # its own speaker: its mic and loudspeaker
            cfg.speakers.append(Speaker(id=c.id, name=name, room=room, mic=c.id, output=f"client:{c.id}"))
        store.save()
        log.info("speaker '%s' enrolled from %s (%s)", c.name, ip, c.platform)
        return {"client_id": c.id, "name": c.name, "token": token}

    @app.put("/api/clients/{cid}")
    async def update_client(cid: str, payload: dict):
        c = find(cfg.clients, cid)
        new = merge(Client, c, payload, protected={"id", "token_hash", "created", "last_seen", "platform",
                                                    "client_version"})
        replace(cfg.clients, new)
        store.save()
        conn = engine.clients.get(cid)
        if conn:
            conn.client = new
            if c.agent_approvals and not new.agent_approvals:
                for uid in list(engine.events.active):
                    await conn.send_json(dict(type="activity", id=uid, done=True))
                for aid in list(engine.events.pending):
                    await conn.send_json(dict(type="approval_done", id=aid))
            if new.agent_approvals and not c.agent_approvals:
                await engine.events.replay(conn)
            if not new.enabled:
                await engine.detach_client(conn)
        return redact(new)

    @app.delete("/api/clients/{cid}")
    async def delete_client(cid: str):
        c = find(cfg.clients, cid)
        cfg.clients.remove(c)
        cfg.screens = [x for x in cfg.screens if x.client_id != cid]
        drop_device_refs(mic=cid, output=f"client:{cid}")
        store.save()
        conn = engine.clients.get(cid)
        if conn:
            await engine.detach_client(conn)
        engine.sync_speakers()
        log.info("speaker device '%s' removed (its token is revoked)", c.name)
        return {"ok": True}

    def drop_device_refs(mic: str = "", output: str = "") -> None:
        """A device is gone: speakers lose it; a speaker left with neither mic nor output goes too."""
        for sp in list(cfg.speakers):
            if mic and sp.mic == mic:
                sp.mic = ""
            if output and sp.output == output:
                sp.output = ""
            if not sp.mic and not sp.output:
                cfg.speakers.remove(sp)

    # -- Google Cast speakers (outputs) ----------------------------------------------------------------------------
    @app.get("/api/casts")
    async def list_casts():
        return {"casts": [c.model_dump() for c in cfg.casts], "port": settings.cast_port,
                "runtime": {cid: c.info() for cid, c in engine.casts.items()}}

    @app.get("/api/casts/discover")
    async def discover_casts():
        try:
            found = await castmod.discover()
        except OSError as e:
            raise HTTPException(502, f"mDNS discovery failed: {e}") from e
        known = {c.uuid for c in cfg.casts if c.uuid}
        return {"found": [{**vars(f), "added": f.uuid in known} for f in found]}

    @app.post("/api/casts")
    async def add_cast(payload: dict):
        if len(cfg.casts) >= 20:
            raise HTTPException(409, "too many Cast speakers")
        c = merge(CastDevice, None, payload, protected={"id"})
        if c.uuid and any(x.uuid == c.uuid for x in cfg.casts):
            raise HTTPException(409, f"{c.name} is already added")
        cfg.casts.append(c)
        store.save()
        engine.sync_speakers()
        return c.model_dump()

    @app.put("/api/casts/{cid}")
    async def update_cast(cid: str, payload: dict):
        c = find(cfg.casts, cid)
        new = merge(CastDevice, c, payload, protected={"id", "uuid"})
        replace(cfg.casts, new)
        store.save()
        engine.sync_speakers()
        return new.model_dump()

    @app.delete("/api/casts/{cid}")
    async def delete_cast(cid: str):
        c = find(cfg.casts, cid)
        cfg.casts.remove(c)
        drop_device_refs(output=f"cast:{cid}")
        store.save()
        engine.sync_speakers()
        return {"ok": True}

    @app.post("/api/casts/{cid}/test")
    async def test_cast(cid: str):
        c = find(cfg.casts, cid)
        out = engine.casts.get(cid)
        if not out:
            raise HTTPException(409, "the Cast speaker is disabled")
        try:
            audio = await engine.speech.synthesize_all(f"This is {c.name}.", cfg.voice.tts_voice)
        except Exception as e:
            raise HTTPException(503, f"text-to-speech failed: {e}") from e
        out.spill = None
        out.play(audio)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(out.drained(), 30)
        if out.state == "unreachable":
            raise HTTPException(502, f"{c.name}: {out.error}")
        return {"ok": True}

    # -- speakers (virtual: a mic device + an output device) ---------------------------------------------------------
    def check_speaker(sp: Speaker) -> list[str]:
        """Device references must exist; a microphone feeds one speaker (it moves). Returns who lost it."""
        if sp.mic and not store.client(sp.mic):
            raise HTTPException(422, "unknown microphone device")
        kind, _, oid = sp.output.partition(":")
        if sp.output and not (store.client(oid) if kind == "client" else store.cast(oid)):
            raise HTTPException(422, "unknown output device")
        if not sp.mic and not sp.output:
            raise HTTPException(422, "pick a microphone, an output or both")
        moved = []
        for other in cfg.speakers:
            if other.id != sp.id and sp.mic and other.mic == sp.mic:
                other.mic = ""
                moved.append(other.name)
        return moved

    @app.get("/api/speakers")
    async def list_speakers():
        return {"speakers": [sp.model_dump() for sp in cfg.speakers]}

    @app.post("/api/speakers")
    async def create_speaker(payload: dict):
        if len(cfg.speakers) >= 100:
            raise HTTPException(409, "too many speakers")
        sp = merge(Speaker, None, payload, protected={"id"})
        moved = check_speaker(sp)
        cfg.speakers.append(sp)
        store.save()
        engine.sync_speakers()
        return {**sp.model_dump(), "mic_moved_from": moved}

    @app.put("/api/speakers/{sid}")
    async def update_speaker(sid: str, payload: dict):
        sp = find(cfg.speakers, sid)
        new = merge(Speaker, sp, payload, protected={"id"})
        moved = check_speaker(new)
        replace(cfg.speakers, new)
        store.save()
        engine.sync_speakers()
        return {**new.model_dump(), "mic_moved_from": moved}

    @app.delete("/api/speakers/{sid}")
    async def delete_speaker(sid: str):
        sp = find(cfg.speakers, sid)
        cfg.speakers.remove(sp)
        store.save()
        engine.sync_speakers()
        return {"ok": True}

    def online(sid: str) -> VirtualSpeaker:
        conn = engine.speakers.get(sid)
        if not conn:
            raise HTTPException(409, "the speaker is offline")
        return conn

    @app.post("/api/speakers/{sid}/say")
    async def speaker_say(sid: str, body: TextBody):
        conn = online(sid)
        try:
            await engine.voice.announce(conn, body.text)
        except RuntimeError as e:
            raise HTTPException(409, str(e)) from e
        return {"ok": True}

    @app.post("/api/speakers/{sid}/talk")
    async def speaker_talk(sid: str):
        conn = online(sid)
        if not conn.has_mic:
            raise HTTPException(409, "the speaker has no microphone")
        if conn.state != "idle":
            raise HTTPException(409, f"the speaker is {conn.state}")
        engine.voice.start_turn(conn)
        return {"ok": True}

    # -- agents ------------------------------------------------------------------------------------------------
    @app.get("/api/agents")
    async def list_agents():
        return {"agents": [redact({**a.model_dump(), "host_key_fingerprint": sshmod.fingerprint(a.host_key) if a.host_key else ""})
                           for a in cfg.agents],
                "ssh_public_key": engine.ssh_keys.public, "default_agent_id": cfg.default_agent_id,
                "voice_agent": cfg.voice_agent,
                "runtime": {aid: rt.info() for aid, rt in engine.agent_rts.items()}}

    @app.get("/api/agents/{aid}/models")
    async def agent_models(aid: str):
        a = find(cfg.agents, aid)
        rt = engine.machine_rts.get(a.machine_id)
        models = await rt.list_models(a.kind) if rt else (list(CLAUDE_MODELS) if a.kind == "claude" else [])
        return {"models": models}

    @app.put("/api/voice-agent")
    async def set_voice_agent(body: VoiceAgent):
        if body.agent_id:
            a = find(cfg.agents, body.agent_id)
            if not a.enabled or not (a.native or a.kind in ("codex", "antigravity")):
                raise HTTPException(422, "Choose an enabled native agent")
            if (a.kind == "hermes" and body.effort) or (a.kind in ("codex", "antigravity") and body.effort == "max"):
                raise HTTPException(422, "Unsupported effort for this agent")
        cfg.voice_agent = body if body.agent_id else VoiceAgent()
        store.save()
        return cfg.voice_agent

    @app.post("/api/agents/mcp-certificate")
    async def mcp_server_cert(body: UrlBody):
        """The CA of an extra MCP server with a private certificate, to pin after comparing the fingerprint."""
        from ..models import ExtraMcpServer
        try:
            url = ExtraMcpServer(name="x", url=body.url).url
        except ValidationError as e:
            raise HTTPException(422, "use https://host:port/...") from e
        if not url.startswith("https://"):
            raise HTTPException(422, "only https:// servers have certificates")
        try:
            pem, fp = await fetch_ca(url)
        except Exception as e:
            raise HTTPException(502, f"could not fetch the certificate: {e}") from e
        return {"pem": pem, "fingerprint": ":".join(fp[i:i + 2] for i in range(0, len(fp), 2)).upper()}

    @app.post("/api/agents/hostkey")
    async def agent_hostkey(body: HostKeyBody):
        try:
            key = await sshmod.fetch_host_key(body.host.strip(), body.port)
        except Exception as e:
            raise HTTPException(502, f"could not reach {body.host}:{body.port}: {e}") from e
        return {"host_key": key, "fingerprint": sshmod.fingerprint(key)}

    # -- machines ------------------------------------------------------------------------------------------
    @app.get("/api/machines")
    async def list_machines():
        return {"machines": [{**m.model_dump(), "host_key_fingerprint": sshmod.fingerprint(m.host_key) if m.host_key else "",
                              "runtime": engine.machine_rts[m.id].info() if m.id in engine.machine_rts else None,
                              "agents": [a.name for a in cfg.agents if a.machine_id == m.id]}
                             for m in cfg.machines],
                "ssh_public_key": engine.ssh_keys.public}

    @app.get("/api/machines/{mid}/models")
    async def machine_models(mid: str):
        """Models to offer for the machine's sessions (the task form's model picker): the agent's own list
        (Claude Code: the known models; Hermes: its cached provider lists, "provider:model") plus the names
        already used there. Typing any other name works too."""
        m = find(cfg.machines, mid)
        rt = engine.machine_rts.get(mid)
        found = await rt.list_models() if rt else (list(CLAUDE_MODELS) if m.agent_kind == "claude" else [])
        used = [x.model for x in cfg.tasks if x.machine_id == mid and x.target != "agent" and x.model]
        if m.new_session_model and m.agent_kind in ("claude", "antigravity"):
            used.append(m.new_session_model)
        return {"agent_kind": m.agent_kind, "models": list(dict.fromkeys(used + found)),
                "complete": bool(found) or m.agent_kind == "claude"}

    @app.post("/api/machines")
    async def create_machine(payload: dict):
        m = merge(Machine, None, payload, protected={"id"})
        cfg.machines.append(m)
        store.save()
        await engine.apply_config()
        return m.model_dump()

    @app.put("/api/machines/{mid}")
    async def update_machine(mid: str, payload: dict):
        m = find(cfg.machines, mid)
        if payload.get("host", m.host) != m.host or int(payload.get("port", m.port)) != m.port:
            if payload.get("host_key", m.host_key) == m.host_key:
                payload["host_key"] = ""            # a new host needs its key confirmed again
        new = merge(Machine, m, payload, protected={"id"})
        replace(cfg.machines, new)
        store.save()
        await engine.apply_config()
        return new.model_dump()

    @app.delete("/api/machines/{mid}")
    async def delete_machine(mid: str):
        m = find(cfg.machines, mid)
        users = [a.name for a in cfg.agents if a.machine_id == mid]
        if users:
            raise HTTPException(409, f"agents run on it: {', '.join(users)}")
        tasks = [t.name for t in cfg.tasks if t.target != "agent" and t.machine_id == mid]
        if tasks:
            raise HTTPException(409, f"scheduled tasks start sessions on it: {', '.join(tasks)}")
        cfg.machines.remove(m)
        store.save()
        await engine.apply_config()
        return {"ok": True}

    @app.post("/api/machines/{mid}/refresh")
    async def refresh_machine(mid: str):
        find(cfg.machines, mid)
        rt = engine.machine_rts.get(mid)
        if not rt:
            raise HTTPException(409, "the machine is disabled or its host key is not confirmed")
        try:
            sessions = await rt.list_sessions()
        except Exception as e:
            raise HTTPException(502, str(e)) from e
        return {"sessions": sessions}

    # -- tmux sessions: every session on every machine, as text (the tmux page) --------------------------
    def tmux_rt(mid: str):
        m = find(cfg.machines, mid)
        rt = engine.machine_rts.get(mid)
        if not rt:
            raise HTTPException(409, f"{m.name} is disabled or its host key is not confirmed")
        if rt.state != "ready":
            raise HTTPException(502, f"{m.name} is not reachable ({rt.state}{': ' + rt.error if rt.error else ''})")
        return rt

    @app.get("/api/tmux")
    async def tmux_overview():
        """Sessions on every machine, including telerouter's own agent sessions, with the agent in each."""
        async def one(m: Machine) -> dict:
            rt = engine.machine_rts.get(m.id)
            row = {"id": m.id, "name": m.name, "host": m.host, "username": m.username, "agent_kind": m.agent_kind,
                   "state": rt.state if rt else "stopped", "error": rt.error if rt else "", "sessions": []}
            if not rt:
                row["error"] = "disabled, or its host key is not confirmed"
                return row
            if rt.state != "ready":
                return row
            try:
                row["sessions"] = await rt.tmux_list()
            except Exception as e:                       # one unreachable machine must not hide the others
                row["error"] = str(e)[:200]
            return row

        rows = await asyncio.gather(*(one(m) for m in cfg.machines), return_exceptions=True)
        return {"machines": [r if isinstance(r, dict) else {"id": "?", "name": "?", "sessions": [],
                                                            "state": "error", "error": str(r)[:200],
                                                            "host": "", "username": "", "agent_kind": ""}
                             for r in rows]}

    @app.get("/api/tmux/{mid}/{session}")
    async def tmux_screen(mid: str, session: str, history: int = 0, hash: str = ""):
        """The pane as text; `hash` is what the browser drew last time, so a still pane costs no payload."""
        rt = tmux_rt(mid)
        lines = tmuxmod.clamp_history(history)
        try:
            text = await rt.tmux_screen(session, lines)
        except AgentError as e:
            raise HTTPException(502, str(e)) from e
        digest = hashlib.sha1(f"{lines}:{text}".encode()).hexdigest()[:16]
        if hash and hmac.compare_digest(hash, digest):
            return {"same": True, "hash": digest}
        return {"same": False, "hash": digest, "session": session, "history": lines, "screen": text[:400_000]}

    @app.post("/api/tmux/{mid}/{session}/send")
    async def tmux_send(mid: str, session: str, body: TmuxSend):
        rt = tmux_rt(mid)
        try:
            await rt.tmux_send(session, text=body.text, key=body.key, enter=body.enter)
        except AgentError as e:
            raise HTTPException(502, str(e)) from e
        return {"ok": True}

    @app.post("/api/tmux/{mid}")
    async def tmux_new(mid: str, body: TmuxNew):
        rt = tmux_rt(mid)
        try:
            info = await rt.tmux_new(body.name, body.folder, body.run)
        except AgentError as e:
            raise HTTPException(502, str(e)) from e
        return {"session": info}

    @app.delete("/api/tmux/{mid}/{session}")
    async def tmux_kill(mid: str, session: str):
        rt = tmux_rt(mid)
        try:
            await rt.tmux_kill(session)
        except AgentError as e:
            raise HTTPException(502, str(e)) from e
        return {"ok": True}

    # -- scheduled tasks ----------------------------------------------------------------------------------
    def check_task(t: ScheduledTask) -> None:
        if t.run_limit_pct or t.week_limit_pct:
            from ..budget import BudgetStop, target
            try:
                target(store, t)
            except BudgetStop as exc:
                raise HTTPException(422, str(exc)) from None
        if t.target == "agent":
            if t.agent_id and not store.agent(t.agent_id) or not t.agent_id and not store.default_agent():
                raise HTTPException(422, "pick the agent")
            return
        if not store.machine(t.machine_id):
            raise HTTPException(422, "pick the machine its sessions start on")
        if t.schedule == "nowaste" and not engine.no_waste.queue(t):
            raise HTTPException(422, "Choose Claude, Codex or Antigravity with an explicit Gemini, Claude or GPT model")
        if t.target == "task_session":
            for x in cfg.tasks:
                if x.id != t.id and x.target == "task_session" and x.machine_id == t.machine_id \
                        and x.tmux_name == t.tmux_name:
                    raise HTTPException(409, f"the task {x.name} already uses the session {t.tmux_name}")

    def task_out(t: ScheduledTask) -> dict:
        rt = engine.machine_rts.get(t.machine_id)
        managed = getattr(rt, "managed", {}).get(t.tmux_name)
        return {**t.model_dump(), "queue": engine.no_waste.queue(t), "tmux_name": t.tmux_name, **engine.scheduler.info(t),
                "native_context": bool(managed and managed.get("sid") and t.target == "task_session")}

    @app.get("/api/tasks")
    async def list_tasks():
        return {"tasks": [task_out(t) for t in cfg.tasks],
                "agents": [{"id": a.id, "name": a.name} for a in cfg.agents],
                "default_agent_id": getattr(store.default_agent(), "id", ""),
                "machines": [{"id": m.id, "name": m.name, "agent_kind": m.agent_kind,
                              "new_session_model": m.new_session_model,
                              "new_session_permission_mode": m.new_session_permission_mode} for m in cfg.machines],
                "timezone": cfg.quiet.timezone}

    @app.put("/api/usage/no-waste/{provider}/order")
    async def order_queue(provider: str, ids: list[str]):
        slots = [i for i, t in enumerate(cfg.tasks) if engine.no_waste.queue(t) == provider]
        by_id = {cfg.tasks[i].id: cfg.tasks[i] for i in slots}
        if not slots or len(ids) != len(slots) or set(ids) != by_id.keys():
            raise HTTPException(409, "The queue changed. Refresh and try again.")
        for i, tid in zip(slots, ids):
            cfg.tasks[i] = by_id[tid]
        store.save()
        engine.no_waste.changed()
        return {"ok": True}

    @app.post("/api/tasks")
    async def create_task(payload: dict):
        t = merge(ScheduledTask, None, payload, protected={"id"})
        check_task(t)
        cfg.tasks.append(t)
        store.save()
        engine.scheduler.plan(t)
        engine.no_waste.changed()
        return task_out(t)

    @app.put("/api/tasks/{tid}")
    async def update_task(tid: str, payload: dict):
        t = find(cfg.tasks, tid)
        new = merge(ScheduledTask, t, payload, protected={"id"})
        check_task(new)
        replace(cfg.tasks, new)
        store.save()
        engine.scheduler.plan(new)
        engine.no_waste.changed()
        screensmod.task_changed(engine, new.id)
        return task_out(new)

    @app.delete("/api/tasks/{tid}")
    async def delete_task(tid: str):
        t = find(cfg.tasks, tid)
        engine.scheduler.stop_run(tid)
        cfg.tasks.remove(t)
        store.save()
        engine.scheduler.forget(tid)
        screensmod.task_changed(engine, tid)
        return {"ok": True}

    # -- smart display screens (0.23) ----------------------------------------------------------------------
    def screen_out(c: Client) -> dict:
        sc = screensmod.screen_for(cfg, c.id)
        conn = engine.clients.get(c.id)
        return {"client_id": c.id, "name": c.name, "room": c.room, "online": conn is not None,
                "display": bool(c.display or (conn is not None and getattr(conn, "display", False))),
                "client_version": c.client_version, "platform": c.platform, "last_seen": c.last_seen,
                "stored": any(x.client_id == c.id for x in cfg.screens), "screen": redact(sc)}

    @app.get("/api/screens")
    async def list_screens():
        shown = [c for c in cfg.clients if c.display or any(x.client_id == c.id for x in cfg.screens)]
        return {"screens": [screen_out(c) for c in shown],
                "other_devices": [{"id": c.id, "name": c.name} for c in cfg.clients if c not in shown],
                "tasks": [{"id": t.id, "name": t.name} for t in cfg.tasks],
                "calendars": [{"id": x.id, "name": x.name, "enabled": x.enabled,
                               "status": engine.gateway.info(x.id)["status"]} for x in cfg.external_mcp],
                "usage": cfg.usage.enabled,
                "fonts": [{"id": k, "family": v} for k, v in FONTS.items()],
                "defaults": Screen(client_id="").model_dump(exclude={"client_id"})}

    @app.put("/api/screens/{cid}")
    async def save_screen(cid: str, payload: dict):
        c = find(cfg.clients, cid)
        old = next((x for x in cfg.screens if x.client_id == cid), None)
        data = {k: v for k, v in payload.items() if k not in ("client_id", "width", "height")}
        if isinstance(data.get("panels"), list):
            data["panels"] = [{k: v for k, v in p.items() if k != "password_set"} if isinstance(p, dict) else p
                              for p in data["panels"]]
        base = old.model_dump() if old else {}
        try:
            new = Screen.model_validate({**base, **data, "client_id": cid,
                                         "width": old.width if old else 0, "height": old.height if old else 0})
        except ValidationError as e:
            msg = "; ".join(f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors())
            raise HTTPException(422, msg) from e
        known = {t.id for t in cfg.tasks}
        if any(p.kind == "task" and p.task_id not in known for p in new.panels):
            raise HTTPException(422, "a section shows a scheduled task that does not exist")
        servers = {x.id for x in cfg.external_mcp}
        if any(p.kind == "calendar" and p.mcp_server not in servers for p in new.panels):
            raise HTTPException(422, "a calendar section uses an MCP server that does not exist")
        new = screensmod.merge_secrets(new, old)
        if old:
            cfg.screens[cfg.screens.index(old)] = new
        else:
            if len(cfg.screens) >= 50:
                raise HTTPException(422, "too many screens")
            cfg.screens.append(new)
        store.save()
        sent = await screensmod.push(engine, cid)
        screensmod.calendar_soon(engine, cid)
        screensmod.usage_soon(engine, cid)
        engine.t3_threads.soon()
        log.info("screen '%s' saved (%d sections)%s", c.name, len(new.panels), ", sent to the device" if sent else "")
        return {**screen_out(c), "sent": sent}

    @app.delete("/api/screens/{cid}")
    async def reset_screen(cid: str):
        c = find(cfg.clients, cid)
        cfg.screens = [x for x in cfg.screens if x.client_id != cid]
        store.save()
        await screensmod.push(engine, cid)
        engine.t3_threads.soon()
        return screen_out(c)

    @app.post("/api/tasks/{tid}/context/{mode}")
    async def task_context(tid: str, mode: str):
        from ..agents.runtime import AgentError
        t = find(cfg.tasks, tid)
        rt = engine.machine_rts.get(t.machine_id)
        if (mode not in ("clear", "compact") or t.target != "task_session" or not rt
                or tid in engine.scheduler.running or t.tmux_name not in engine.scheduler.st(tid)["sessions"]
                or t.tmux_name not in rt.managed):
            raise HTTPException(409, "An idle native task session is required")
        try:
            await rt.reset_context(t.tmux_name, mode)
        except AgentError as e:
            raise HTTPException(409, str(e)) from e
        return {"ok": True}

    @app.post("/api/tasks/{tid}/run")
    async def run_task(tid: str):
        from ..agents.runtime import AgentError
        t = find(cfg.tasks, tid)
        try:
            run = engine.scheduler.run_now(t)
            if t.schedule == "nowaste" and t.repeat == "once":
                t.enabled = False
                store.save()
                engine.no_waste.changed()
        except AgentError as e:
            raise HTTPException(409, str(e)) from e
        return {"run": run}

    @app.post("/api/tasks/{tid}/stop")
    async def stop_task(tid: str):
        find(cfg.tasks, tid)
        if not engine.scheduler.stop_run(tid):
            raise HTTPException(409, "it is not running")
        return {"ok": True}

    # -- messaging (web chat + Telegram bots) -------------------------------------------------------------
    def bot_out(b: TelegramBot) -> dict:
        return {**redact(b), **engine.messaging.bot_state(b.id)}

    @app.get("/api/messaging")
    async def messaging_state():
        ms = engine.messaging
        return {"bots": [bot_out(b) for b in cfg.telegram_bots],
                "choices": await ms.choices(),
                "target": ms.target_key("web"),
                "messages": ms.since(0)[-200:], "last": ms.seq}

    @app.get("/api/messages")
    async def messages_since(after: int = 0):
        ms = engine.messaging
        return {"messages": ms.since(max(0, after))[-200:], "last": ms.seq, "target": ms.target_key("web")}

    @app.post("/api/messages")
    async def send_web_message(payload: dict):
        text = str(payload.get("text") or "").strip()
        if not text:
            raise HTTPException(422, "write something first")
        if len(text) > 4000:
            raise HTTPException(422, "that message is too long (4000 characters)")
        ms = engine.messaging
        who = "you"
        engine._spawn(ms.incoming("web", who, ms.web_channel(), text))
        return {"ok": True}

    @app.put("/api/messages/target")
    async def set_web_target(payload: dict):
        ms = engine.messaging
        key = str(payload.get("key") or "default")
        choice = next((c for c in await ms.choices(refresh=True) if c["key"] == key), None)
        if choice is None:
            raise HTTPException(404, "no such session")
        ms.set_target("web", choice)
        return {"target": ms.target_key("web")}

    def check_bot(b: TelegramBot) -> None:
        if b.enabled and not b.token:
            raise HTTPException(422, "paste the bot token from @BotFather")

    @app.post("/api/messaging/bots")
    async def create_bot(payload: dict):
        b = merge(TelegramBot, None, {k: v for k, v in payload.items() if k != "allowed_chats"}, protected={"id"})
        check_bot(b)
        if any(x.token == b.token for x in cfg.telegram_bots):
            raise HTTPException(409, "that bot is already added")
        cfg.telegram_bots.append(b)
        store.save()
        await engine.messaging.sync()
        return bot_out(b)

    @app.put("/api/messaging/bots/{bid}")
    async def update_bot(bid: str, payload: dict):
        b = find(cfg.telegram_bots, bid)
        new = merge(TelegramBot, b, {k: v for k, v in payload.items() if k != "allowed_chats"}, protected={"id"})
        new.allowed_chats = b.allowed_chats
        check_bot(new)
        replace(cfg.telegram_bots, new)
        store.save()
        await engine.messaging.sync()
        return bot_out(new)

    @app.delete("/api/messaging/bots/{bid}")
    async def delete_bot(bid: str):
        b = find(cfg.telegram_bots, bid)
        cfg.telegram_bots.remove(b)
        store.save()
        await engine.messaging.sync()
        return {"ok": True}

    @app.post("/api/messaging/bots/{bid}/pair")
    async def pair_bot(bid: str):
        b = find(cfg.telegram_bots, bid)
        if not b.enabled or engine.messaging.bot_state(b.id)["state"] != "ok":
            raise HTTPException(409, "the bot is not connected to Telegram yet")
        code, ttl = engine.messaging.new_pair_code(b.id)
        return {"code": code, "expires_in": ttl, "username": engine.messaging.bot_state(b.id)["username"]}

    @app.delete("/api/messaging/bots/{bid}/chats/{chat_id}")
    async def unpair_chat(bid: str, chat_id: int):
        b = find(cfg.telegram_bots, bid)
        b.allowed_chats = [c for c in b.allowed_chats if c.id != chat_id]
        engine.messaging.targets.pop(f"tg:{bid}:{chat_id}", None)
        store.save()
        return {"ok": True}

    # -- shared memory (agent-to-agent messages + project notes) ----------------------------------------------
    OWNER = Who("owner", "owner")

    async def mem(fn, *args):
        try:
            return await engine.memory.run(fn, *args)
        except MemError as e:
            raise HTTPException(409 if "changed since" in str(e) or "exists" in str(e) or "already" in str(e)
                                else 404 if str(e).startswith("no ") else 422, str(e)) from e

    @app.get("/api/memory")
    async def memory_state():
        m = engine.memory
        return {"folders": await mem(m.folders), "stats": await mem(m.stats),
                "agents": await engine.mcp._peer_list(OWNER)}

    @app.get("/api/memory/folder")
    async def memory_folder(path: str = ""):
        return await mem(engine.memory.list_folder, path, 1)

    @app.post("/api/memory/folders")
    async def memory_create_folder(body: MemFolder):
        return await mem(engine.memory.create_folder, OWNER, body.path, body.description)

    @app.put("/api/memory/folders")
    async def memory_update_folder(body: MemFolder):
        m = engine.memory
        out = {"path": body.path}
        if body.new_path is not None and body.new_path.strip() != body.path.strip():
            out = await mem(m.move_folder, OWNER, body.path, body.new_path)
        if body.description is not None:
            out = await mem(m.create_folder, OWNER, out["path"], body.description)
        return out

    @app.post("/api/memory/folders/delete")
    async def memory_delete_folder(body: MemFolder):
        return await mem(engine.memory.delete_folder, OWNER, body.path, True)

    @app.get("/api/memory/notes/{nid}")
    async def memory_note(nid: str):
        m = engine.memory
        return {**await mem(m.read_note, nid), "revisions": await mem(m.revisions, nid)}

    @app.get("/api/memory/notes/{nid}/revisions/{version}")
    async def memory_revision(nid: str, version: int):
        return await mem(engine.memory.revision, nid, version)

    @app.post("/api/memory/notes")
    async def memory_create_note(body: MemNote):
        return await mem(engine.memory.write_note, OWNER, body.folder, body.title, body.body, None)

    @app.put("/api/memory/notes/{nid}")
    async def memory_update_note(nid: str, body: MemNote):
        if body.version is None:
            raise HTTPException(422, "version missing")
        return await mem(engine.memory.update_note, OWNER, nid, body.version, body.body, body.title, body.folder)

    @app.delete("/api/memory/notes/{nid}")
    async def memory_delete_note(nid: str):
        return await mem(engine.memory.delete_note, OWNER, nid)

    @app.get("/api/memory/trash")
    async def memory_trash():
        return {"notes": await mem(engine.memory.trash)}

    @app.post("/api/memory/notes/{nid}/restore")
    async def memory_restore(nid: str):
        return await mem(engine.memory.restore_note, OWNER, nid)

    @app.get("/api/memory/search")
    async def memory_search(q: str = "", folder: str = ""):
        return {"notes": await mem(engine.memory.search, q[:200], folder, 50)}

    @app.get("/api/memory/messages")
    async def memory_messages(after: int = 0):
        return {"messages": await mem(engine.memory.all_messages, max(0, after), 200),
                "agents": await engine.mcp._peer_list(OWNER)}

    @app.post("/api/memory/messages")
    async def memory_send(body: MemMessage):
        try:
            to = engine.mcp.find_peer(body.to, OWNER)
        except MemError as e:
            raise HTTPException(404, str(e)) from e
        return await mem(engine.memory.send, OWNER, to, body.text, body.project, body.reply_to)

    AGENT_PROTECTED = {"context_summary", "id", "session_uuid", "mcp_token_id", "host", "port", "username", "host_key"}

    def check_machine(a: Agent) -> None:
        if not store.machine(a.machine_id):
            raise HTTPException(422, "pick the machine the agent runs on")

    @app.post("/api/agents")
    async def create_agent(payload: dict):
        a = merge(Agent, None, {k: v for k, v in payload.items() if k not in AGENT_PROTECTED})
        check_machine(a)
        if any(x.mcp_remote_port == a.mcp_remote_port and x.machine_id == a.machine_id for x in cfg.agents):
            a.mcp_remote_port = max(x.mcp_remote_port for x in cfg.agents) + 1
        cfg.agents.append(a)
        if not cfg.default_agent_id:
            cfg.default_agent_id = a.id
        store.save()
        await engine.apply_config()
        return redact(a)

    @app.put("/api/agents/{aid}")
    async def update_agent(aid: str, payload: dict):
        a = find(cfg.agents, aid)
        if isinstance(payload.get("mcp_servers"), list):
            old = {s.name: s for s in a.mcp_servers}
            for s in payload["mcp_servers"]:
                if isinstance(s, dict) and not s.get("token"):          # empty = keep the stored token
                    prev = old.get(str(s.get("name", "")).strip().lower())
                    s["token"] = prev.token if prev else ""
                if isinstance(s, dict):
                    s.pop("token_set", None)
        new = merge(Agent, a, payload, protected=AGENT_PROTECTED)
        check_machine(new)
        if (new.kind, new.machine_id, new.workdir) != (a.kind, a.machine_id, a.workdir) or (
                a.native != new.native and new.kind != "claude"):
            new.session_uuid = ""
            new.context_summary = ""
        if cfg.voice_agent.agent_id == aid and (
                not new.enabled or new.kind != a.kind or not (new.native or new.kind in ("codex", "antigravity"))):
            cfg.voice_agent = VoiceAgent()
        replace(cfg.agents, new)
        store.save()
        await engine.apply_config()
        return redact(new)

    @app.delete("/api/agents/{aid}")
    async def delete_agent(aid: str):
        a = find(cfg.agents, aid)
        rt = engine.agent_rts.get(aid)
        if rt and rt.conn and not rt.native:
            try:
                await rt._kill_session()
            except Exception:
                pass
        cfg.agents.remove(a)
        if cfg.voice_agent.agent_id == aid:
            cfg.voice_agent = VoiceAgent()
        cfg.mcp_tokens = [t for t in cfg.mcp_tokens if t.agent_id != aid]
        if cfg.default_agent_id == aid:
            cfg.default_agent_id = cfg.agents[0].id if cfg.agents else ""
        store.save()
        await engine.apply_config()
        return {"ok": True}

    def runtime(aid: str):
        rt = engine.agent_rts.get(aid)
        if not rt:
            raise HTTPException(409, "the agent is disabled or its host key is not confirmed")
        return rt

    @app.post("/api/agents/{aid}/restart")
    async def agent_restart(aid: str):
        a = find(cfg.agents, aid)
        a.autostart = True
        store.save()
        runtime(aid).request_restart()
        return {"ok": True}

    @app.post("/api/agents/{aid}/stop")
    async def agent_stop(aid: str):
        find(cfg.agents, aid)
        rt = runtime(aid)
        try:
            await rt.stop_session()
        except Exception as e:
            raise HTTPException(502, str(e)) from e
        store.save()
        return {"ok": True}

    @app.post("/api/agents/{aid}/new-conversation")
    async def agent_new_conversation(aid: str):
        a = find(cfg.agents, aid)
        if a.kind == "claude" and not a.native:
            a.session_uuid = str(uuid.uuid4())
            store.save()
        from ..agents.runtime import AgentError
        try:
            runtime(aid).new_conversation()
        except AgentError as e:
            raise HTTPException(409, str(e)) from e
        return {"ok": True}

    @app.post("/api/agents/{aid}/compact")
    async def agent_compact(aid: str):
        from ..agents.runtime import AgentError
        try:
            await runtime(aid).compact_context()
        except AgentError as e:
            raise HTTPException(409, str(e)) from e
        return {"ok": True}

    @app.get("/api/agents/{aid}/screen")
    async def agent_screen(aid: str):
        return {"screen": await runtime(aid).screen()}

    @app.post("/api/agents/{aid}/ask")
    async def agent_ask(aid: str, body: TextBody):
        from ..agents.runtime import AgentError, Source
        try:
            reply = await runtime(aid).ask(body.text, Source("mcp", "telerouter web UI"))
        except AgentError as e:
            raise HTTPException(502, str(e)) from e
        return {"reply": reply}

    # -- contacts -----------------------------------------------------------------------------------------------
    @app.get("/api/contacts")
    async def list_contacts():
        names = {i.id: i.name or i.kind for i in cfg.integrations}
        names.update({m.id: m.name for m in cfg.machines})
        return {"contacts": [{**c.model_dump(), "source_name": names.get(c.source, "manual")} for c in cfg.contacts]}

    @app.post("/api/contacts")
    async def create_contact(payload: dict):
        payload = {**payload, "source": "manual", "source_ref": "", "kind": "pbx"}
        c = merge(Contact, None, payload, protected={"id", "missing"})
        if not c.number:
            raise HTTPException(422, "an extension number is required")
        cfg.contacts.append(c)
        store.save()
        return c.model_dump()

    CONTACT_EDITABLE = {"alias", "description", "enabled", "inbound", "inbound_client", "inbound_agent"}

    @app.put("/api/contacts")
    async def update_contacts(payload: dict):
        """Save many contacts at once: {"changes": [{"id", ...fields}]} (all or nothing)."""
        changes = payload.get("changes")
        if not isinstance(changes, list) or len(changes) > 2000:
            raise HTTPException(422, "changes must be a list")
        updated = []
        for ch in changes:
            if not isinstance(ch, dict):
                raise HTTPException(422, "invalid change")
            c = find(cfg.contacts, str(ch.get("id", "")))
            fields = {k: v for k, v in ch.items() if k in CONTACT_EDITABLE}
            if c.source == "manual":
                fields.update({k: v for k, v in ch.items() if k in ("name", "number")})
            updated.append(merge(Contact, c, fields, protected={"id", "source", "source_ref", "kind", "missing"}))
        for new in updated:
            replace(cfg.contacts, new)
        store.save()
        return {"saved": len(updated)}

    @app.put("/api/contacts/{cid}")
    async def update_contact(cid: str, payload: dict):
        c = find(cfg.contacts, cid)
        locked = {"id", "source", "source_ref", "kind", "missing"}
        if c.source != "manual":
            locked |= {"name", "number"}
        new = merge(Contact, c, payload, protected=locked)
        replace(cfg.contacts, new)
        store.save()
        return new.model_dump()

    @app.delete("/api/contacts/{cid}")
    async def delete_contact(cid: str):
        c = find(cfg.contacts, cid)
        if c.kind == "tmux" and not c.missing:
            raise HTTPException(409, "running tmux sessions can be hidden (untick 'visible'), not deleted")
        if c.source != "manual" and not c.missing:
            raise HTTPException(409, "synced contacts can be hidden (untick 'visible'), not deleted")
        cfg.contacts.remove(c)
        store.save()
        return {"ok": True}

    @app.post("/api/contacts/{cid}/call")
    async def call_contact(cid: str, body: CallBody):
        c = find(cfg.contacts, cid)
        conn = online(body.speaker_id)
        if c.kind == "tmux":
            try:
                conn.route = engine.route_for(c)
            except ValueError as e:
                raise HTTPException(409, str(e)) from e
            agent = store.agent_for_speaker(conn.cfg)
            back = agent.name if agent else "your assistant"
            asyncio.create_task(engine.voice.announce(conn, f"Connected to {c.label}. Say back to {back} to return."))
            return {"connected": c.label}
        try:
            s = engine.calls.call_to_speaker(c, conn)
        except CallError as e:
            raise HTTPException(409, str(e)) from e
        return {"call_id": s.id}

    # -- PBX ---------------------------------------------------------------------------------------------------------
    @app.get("/api/pbx")
    async def get_pbx():
        return redact(cfg.pbx)

    @app.put("/api/pbx")
    async def put_pbx(payload: dict):
        cfg.pbx = merge(Pbx, cfg.pbx, payload, protected={"contact_user"})
        store.save()
        await engine.apply_config()
        return redact(cfg.pbx)

    @app.post("/api/pbx/register")
    async def pbx_register():
        acc = engine.ua.accounts.get("pbx")
        if acc:
            acc.refresh_now()
        return {"ok": bool(acc)}

    # -- integrations ---------------------------------------------------------------------------------------------
    @app.get("/api/integrations")
    async def list_integrations():
        return {"integrations": redact(cfg.integrations)}

    @app.post("/api/integrations/certificate")
    async def integration_cert(body: UrlBody):
        try:
            url = Integration(kind="wa2sip", url=body.url).url
        except ValidationError as e:
            raise HTTPException(422, "use https://host:port") from e
        try:
            pem, fp = await fetch_certificate(url)
        except Exception as e:
            raise HTTPException(502, f"could not fetch the certificate: {e}") from e
        return {"pem": pem, "fingerprint": fp}

    @app.post("/api/integrations")
    async def create_integration(payload: dict):
        i = merge(Integration, None, payload, protected={"id", "last_sync", "last_error"})
        cfg.integrations.append(i)
        store.save()
        await engine.apply_config()
        return redact(i)

    @app.put("/api/integrations/{iid}")
    async def update_integration(iid: str, payload: dict):
        i = find(cfg.integrations, iid)
        new = merge(Integration, i, payload, protected={"id", "kind", "last_sync", "last_error"})
        if new.url != i.url and new.tls_cert == i.tls_cert:
            new.tls_cert, new.tls_fingerprint = "", ""          # a new address needs its certificate confirmed
        replace(cfg.integrations, new)
        store.save()
        await engine.apply_config()
        return redact(new)

    @app.delete("/api/integrations/{iid}")
    async def delete_integration(iid: str):
        i = find(cfg.integrations, iid)
        client = engine.integ_clients.get(iid)
        if client and i.kind == "wa2sip":
            try:
                await client.set_inbound("", False)
            except IntegrationError:
                pass
        cfg.integrations.remove(i)
        for c in cfg.contacts:
            if c.source == iid:
                c.missing = True
        store.save()
        await engine.apply_config()
        return {"ok": True}

    @app.post("/api/integrations/{iid}/sync")
    async def sync_integration(iid: str):
        i = find(cfg.integrations, iid)
        try:
            return await engine.sync_integration(i)
        except IntegrationError as e:
            raise HTTPException(502, str(e)) from e

    # -- calls -----------------------------------------------------------------------------------------------------
    @app.get("/api/calls")
    async def list_calls():
        return {"calls": engine.calls.info()}

    @app.post("/api/calls/{sid}/hangup")
    async def hangup(sid: str):
        s = engine.calls.get(sid)
        if not s:
            raise HTTPException(404, "no such call")
        await engine.calls.hangup(s, "hung up from the web UI")
        return {"ok": True}

    # -- MCP tokens ------------------------------------------------------------------------------------------------
    @app.get("/api/mcp-tokens")
    async def list_tokens(request: Request):
        host = request.headers.get("host", "")
        return {"tokens": redact(cfg.mcp_tokens), "url": f"https://{host}/mcp", "ca_sha256": tls.ca_sha256,
                "spki_pin": f"sha256//{tls.server_spki}"}

    def known_gmail(t: McpToken) -> None:
        ids = {a.id for a in cfg.gmail.accounts}
        t.gmail = {k: v for k, v in t.gmail.items() if k in ids}
        cids = {a.id for a in cfg.classroom.accounts}
        t.classroom = [k for k in t.classroom if k in cids]
        t.classroom_draft = [k for k in t.classroom_draft if k in t.classroom]

    @app.post("/api/mcp-tokens")
    async def create_token(payload: dict):
        t = merge(McpToken, None, payload, protected={"id", "token_hash", "created", "last_used", "agent_id"})
        known_gmail(t)
        token = security.new_token("trm_")
        t.token_hash = security.token_hash(token)
        cfg.mcp_tokens.append(t)
        store.save()
        log.info("MCP token '%s' created", t.name)
        return {"token": token, **redact(t)}

    @app.put("/api/mcp-tokens/{tid}")
    async def update_token(tid: str, payload: dict):
        t = find(cfg.mcp_tokens, tid)
        new = merge(McpToken, t, payload, protected={"id", "token_hash", "created", "last_used", "agent_id"})
        known_gmail(new)
        replace(cfg.mcp_tokens, new)
        store.save()
        return redact(new)

    @app.delete("/api/mcp-tokens/{tid}")
    async def delete_token(tid: str):
        t = find(cfg.mcp_tokens, tid)
        if t.agent_id:
            raise HTTPException(409, "this token belongs to an agent; it is replaced whenever the agent restarts")
        cfg.mcp_tokens.remove(t)
        store.save()
        engine.api_sessions.revoke_token(t.id)
        log.info("MCP token '%s' revoked", t.name)
        return {"ok": True}

    # -- external MCP servers (gateway): telerouter re-serves their tools to its MCP tokens ---------------------------
    def ext_out(s: ExternalMcpServer) -> dict:
        return {**redact(s), **engine.gateway.info(s.id)}

    def check_ext(new: ExternalMcpServer, old: ExternalMcpServer | None, payload: dict) -> None:
        if any(x.name == new.name and x.id != new.id for x in cfg.external_mcp):
            raise HTTPException(409, f"another external MCP server is called '{new.name}'")
        # never send a stored credential to a different address without the admin typing it again
        if old and new.token and not payload.get("token") and new.url != old.url:
            raise HTTPException(422, "enter the token again for the new URL (or clear it)")
        known = {t.id for t in cfg.mcp_tokens}
        new.tokens = [t for t in new.tokens if t == "*" or t in known]

    async def ext_settle(sid: str) -> None:
        up = engine.gateway.ups.get(sid)
        if up and up.task and not up.task.done():
            await asyncio.wait({up.task}, timeout=15)

    @app.get("/api/external-mcp")
    async def list_external():
        return {"servers": [ext_out(s) for s in cfg.external_mcp],
                "tokens": [{"id": t.id, "name": t.name, "agent": bool(t.agent_id)} for t in cfg.mcp_tokens]}

    @app.post("/api/external-mcp")
    async def create_external(payload: dict):
        s = merge(ExternalMcpServer, None, payload, protected={"id", "auto_approve"})
        check_ext(s, None, payload)
        cfg.external_mcp.append(s)
        store.save()
        await engine.gateway.sync()
        await ext_settle(s.id)
        log.info("external MCP server '%s' added", s.name)
        return ext_out(s)

    @app.put("/api/external-mcp/{sid}")
    async def update_external(sid: str, payload: dict):
        old = find(cfg.external_mcp, sid)
        new = merge(ExternalMcpServer, old, payload, protected={"id", "auto_approve"})
        if payload.get("clear_token"):
            new.token = ""
        check_ext(new, old, payload)
        replace(cfg.external_mcp, new)
        store.save()
        await engine.gateway.sync()
        await ext_settle(sid)
        return ext_out(new)

    @app.delete("/api/external-mcp/{sid}")
    async def delete_external(sid: str):
        s = find(cfg.external_mcp, sid)
        cfg.external_mcp.remove(s)
        store.save()
        await engine.gateway.sync()
        log.info("external MCP server '%s' removed", s.name)
        return {"ok": True}

    @app.post("/api/external-mcp/{sid}/refresh")
    async def refresh_external(sid: str):
        s = find(cfg.external_mcp, sid)
        up = engine.gateway.ups.get(sid)
        if up:
            up.status = "connecting" if s.enabled else "off"
            await asyncio.wait({asyncio.ensure_future(engine.gateway.refresh(sid))}, timeout=40)
        return ext_out(s)

    # -- Gmail (gmail.py): the owner's accounts, used by agents through gmail_* MCP tools ---------------------------
    # Connecting is OAuth with the owner's own Google client. The callback is public (Google's redirect is a
    # cross-site navigation, which does not carry the SameSite=Strict session cookie): the single-use random
    # `state` the logged-in admin started is what protects it, plus a throttle on failures.
    GMAIL_CB = "/api/gmail/callback"

    def gmail_redirect(request: Request) -> str:
        return cfg.gmail.redirect_uri or callback_url(request, GMAIL_CB)

    def gmail_out(request: Request) -> dict:
        g = cfg.gmail
        redirect = gmail_redirect(request)
        return {"client_id": g.client_id, "client_secret_set": bool(g.client_secret), "redirect_uri": g.redirect_uri,
                "effective_redirect_uri": redirect, "paste": gmailmod.is_loopback(redirect),
                "suggested_redirect_uri": callback_url(request, GMAIL_CB),
                "accounts": [engine.gmail.info(a) for a in g.accounts],
                "perms": [{"id": k, "label": v} for k, v in gmailmod.PERM_LABEL.items()],
                "access_levels": [{"id": k, "label": v} for k, v in gmailmod.ACCESS_LABEL.items()],
                "tokens": [{"id": t.id, "name": t.name, "agent": bool(t.agent_id), "gmail": t.gmail}
                           for t in cfg.mcp_tokens]}

    def gmail_account(aid: str):
        acc = engine.gmail.account(aid)
        if not acc:
            raise HTTPException(404, "no such account")
        return acc

    async def gmail_finish(request: Request, state: str, code: str, error: str):
        """Finishes a Google consent: Gmail's, or Classroom's (same OAuth client and callback; the state says which)."""
        ip = client_ip(request)
        try:
            throttle.check(f"gmail:{ip}")
        except security.Locked as e:
            raise gmailmod.GmailError("too many attempts, try again later") from e
        flow = engine.classroom if engine.classroom.owns(state[:200]) else engine.gmail
        try:
            acc = await flow.finish(state[:200], code[:2000], error[:100])
        except gmailmod.GmailError as e:
            with contextlib.suppress(security.Locked):
                throttle.begin(f"gmail:{ip}")
            log.warning("Gmail connection failed from %s: %s", ip, e)
            raise
        throttle.success(f"gmail:{ip}")
        return acc

    def gmail_page(ok: bool, text: str, what: str = "Gmail") -> HTMLResponse:
        import html as htmlmod
        title = f"{what} connected" if ok else f"{what} not connected"
        page = ("<!doctype html><html lang=en><head><meta charset=utf-8>"
                "<meta name=viewport content='width=device-width, initial-scale=1'>"
                f"<title>telerouter: {title}</title><link rel=stylesheet href='/static/app.css'></head><body>"
                f"<div class=auth><div class=card><h1>{title}</h1><p>{htmlmod.escape(text)}</p>"
                "<p><a class=button href='/#/mcp'>Back to telerouter</a></p></div></div></body></html>")
        return HTMLResponse(page, status_code=200 if ok else 400)

    @app.get("/api/gmail")
    async def gmail_get(request: Request):
        return gmail_out(request)

    @app.put("/api/gmail/client")
    async def gmail_client(payload: dict, request: Request):
        keep = {k: payload[k] for k in ("client_id", "client_secret", "redirect_uri") if k in payload}
        new = merge(GmailSettings, cfg.gmail, keep)
        if new.client_id != cfg.gmail.client_id and not keep.get("client_secret"):
            new.client_secret = ""            # never send a stored secret along with a different client
        cfg.gmail = new
        store.save()
        engine.gmail.forget()
        engine.classroom.forget()
        log.info("Gmail OAuth client %s", "set" if new.client_id else "cleared")
        return gmail_out(request)

    @app.post("/api/gmail/connect")
    async def gmail_connect(payload: dict, request: Request):
        redirect = gmail_redirect(request)
        try:
            url = engine.gmail.start(redirect, str(payload.get("access") or "full"), str(payload.get("account_id") or ""))
        except gmailmod.GmailError as e:
            raise HTTPException(422, str(e)) from e
        return {"url": url, "paste": gmailmod.is_loopback(redirect), "redirect_uri": redirect}

    @app.get(GMAIL_CB)
    async def gmail_callback(request: Request, state: str = "", code: str = "", error: str = ""):
        what = "Classroom" if engine.classroom.owns(state[:200]) else "Gmail"
        try:
            acc = await gmail_finish(request, state, code, error)
        except gmailmod.GmailError as e:
            return gmail_page(False, str(e), what)
        if what == "Classroom":
            return gmail_page(True, f"{acc.email} is connected to Classroom. Choose which agents may read it under MCP "
                                    "access → Tokens (Edit → Classroom). You can close this tab.", what)
        return gmail_page(True, f"{acc.email} is connected. Choose which agents may use it under MCP access → Tokens "
                                "(Edit → Gmail). You can close this tab.")

    @app.post("/api/gmail/finish")
    async def gmail_finish_pasted(payload: dict, request: Request):
        """The copy-the-address way (a loopback redirect URI): the admin pastes where Google sent the browser."""
        url = str(payload.get("url") or "")
        if len(url) > 4000:
            raise HTTPException(413, "too long")
        state, code, error = gmailmod.Gmail.parse_pasted(url)
        flow = engine.classroom if engine.classroom.owns(state[:200]) else engine.gmail
        try:
            acc = await gmail_finish(request, state, code, error)
        except gmailmod.GmailError as e:
            raise HTTPException(422, str(e)) from e
        return flow.info(acc)

    @app.put("/api/gmail/accounts/{aid}")
    async def gmail_rename(aid: str, payload: dict):
        acc = gmail_account(aid)
        try:
            acc.name = type(acc).model_validate({**acc.model_dump(), "name": str(payload.get("name", ""))}).name
        except ValidationError as e:
            raise HTTPException(422, "name: 1-64 characters, no control characters or < >") from e
        store.save()
        return engine.gmail.info(acc)

    @app.delete("/api/gmail/accounts/{aid}")
    async def gmail_remove(aid: str):
        gmail_account(aid)
        acc = await engine.gmail.remove(aid)
        return {"ok": True, "email": acc.email}

    @app.post("/api/gmail/accounts/{aid}/check")
    async def gmail_check(aid: str):
        acc = gmail_account(aid)
        try:
            prof = await engine.gmail.backend(acc).profile()
        except gmailmod.GmailError as e:
            raise HTTPException(422, str(e)) from e
        return {**engine.gmail.info(acc), **prof}

    @app.post("/api/gmail/app-password")
    async def gmail_app_password(payload: dict, request: Request):
        """The second way to connect: address + Google app password (IMAP + SMTP), no Google Cloud project."""
        ip = client_ip(request)
        try:
            throttle.check(f"gmail:{ip}")
        except security.Locked as e:
            raise HTTPException(429, "too many attempts, try again later",
                                headers={"Retry-After": str(int(e.retry_after) + 1)}) from e
        try:
            acc = await engine.gmail.connect_app_password(
                str(payload.get("email") or "")[:320], str(payload.get("app_password") or "")[:100],
                str(payload.get("name") or "")[:64], str(payload.get("access") or "full"),
                str(payload.get("account_id") or "")[:32])
        except gmailmod.GmailError as e:
            with contextlib.suppress(security.Locked):
                throttle.begin(f"gmail:{ip}")
            log.warning("Gmail app-password connection failed from %s: %s", ip, e)
            raise HTTPException(422, str(e)) from e
        throttle.success(f"gmail:{ip}")
        return engine.gmail.info(acc)

    # -- Google Classroom (classroom.py, 0.27): read-only, Gmail's OAuth client and callback ----------------------
    def classroom_out(request: Request) -> dict:
        g = cfg.gmail
        redirect = gmail_redirect(request)
        return {"client_ready": bool(g.client_id and g.client_secret), "effective_redirect_uri": redirect,
                "browser_ready": engine.browser.configured(), "ca_sha256": tls.ca_sha256,
                "paste": gmailmod.is_loopback(redirect),
                "accounts": [engine.classroom.info(a) for a in cfg.classroom.accounts],
                "tokens": [{"id": t.id, "name": t.name, "agent": bool(t.agent_id), "classroom": t.classroom}
                           for t in cfg.mcp_tokens]}

    def classroom_account(aid: str):
        acc = engine.classroom.account(aid)
        if not acc:
            raise HTTPException(404, "no such account")
        return acc

    @app.get("/api/classroom")
    async def classroom_get(request: Request):
        return classroom_out(request)

    @app.post("/api/classroom/connect")
    async def classroom_connect(payload: dict, request: Request):
        redirect = gmail_redirect(request)
        try:
            url = engine.classroom.start(redirect, str(payload.get("account_id") or "")[:32])
        except gmailmod.GmailError as e:
            raise HTTPException(422, str(e)) from e
        return {"url": url, "paste": gmailmod.is_loopback(redirect), "redirect_uri": redirect}

    @app.put("/api/classroom/accounts/{aid}")
    async def classroom_rename(aid: str, payload: dict):
        acc = classroom_account(aid)
        try:
            acc.name = type(acc).model_validate({**acc.model_dump(), "name": str(payload.get("name", ""))}).name
        except ValidationError as e:
            raise HTTPException(422, "name: 1-64 characters, no control characters or < >") from e
        store.save()
        return engine.classroom.info(acc)

    @app.delete("/api/classroom/accounts/{aid}")
    async def classroom_remove(aid: str):
        classroom_account(aid)
        acc = await engine.classroom.remove(aid)
        return {"ok": True, "email": acc.email}

    # The built-in Google browser (browser.py): its live screen for the owner's sign-in. Admin-only like every /api/
    # route (session + CSRF on the POSTs). What is typed is passed to the page and never logged.
    def browser_err(e: Exception) -> HTTPException:
        return HTTPException(503, str(e))

    @app.get("/api/browser")
    async def browser_get():
        b = engine.browser
        if not b.configured():
            return {"available": False, "reason": "the telerouter-browser container is not set up"}
        try:
            st = await b.state()
        except BrowserError as e:
            return {"available": False, "reason": str(e)}
        return {"available": True, **st, "keys": list(browsermod.KEYS), "places": list(browsermod.PLACES)}

    @app.get("/api/browser/screen")
    async def browser_screen():
        try:
            data = await engine.browser.screenshot()
        except BrowserError as e:
            raise browser_err(e) from e
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.post("/api/browser/input")
    async def browser_input(payload: dict):
        kind = str(payload.get("type") or "")
        args = {k: payload[k] for k in ("x", "y", "dy", "text", "key", "place") if k in payload}
        try:
            await engine.browser.act(kind, **args)
        except BrowserError as e:
            raise HTTPException(422 if "unknown" in str(e) or "invalid" in str(e) or "text:" in str(e) else 503,
                                str(e)) from e
        return {"ok": True}

    @app.post("/api/classroom/browser-connect")
    async def classroom_browser_connect():
        try:
            acc = await engine.classroom.connect_browser()
        except gmailmod.GmailError as e:
            raise HTTPException(422, str(e)) from e
        return engine.classroom.info(acc)

    @app.post("/api/classroom/accounts/{aid}/check")
    async def classroom_check(aid: str):
        acc = classroom_account(aid)
        try:
            courses = await engine.classroom.courses(acc)
        except gmailmod.GmailError as e:
            raise HTTPException(422, str(e)) from e
        return {**engine.classroom.info(acc), "courses": len(courses)}

    # -- Sessions API (/v1): apps with a "sessions" MCP token start agent sessions -----------------------------------
    # Outside /api/ (no cookie, no CSRF): a bearer token in the header is the whole credential. Bad tokens are
    # throttled per IP like logins; only the sessions this token started are visible to it.
    from ..apisessions import ApiError, NewSession, SendText, parse as api_parse

    def api_token(request: Request) -> McpToken:
        ip = client_ip(request)
        try:
            throttle.check(f"v1:{ip}")
        except security.Locked as e:
            raise HTTPException(429, "too many attempts, try again later",
                                headers={"Retry-After": str(int(e.retry_after) + 1)}) from e
        tok = engine.mcp.authenticate(request)
        if not tok or "sessions" not in tok.scopes:
            try:
                throttle.begin(f"v1:{ip}")
            except security.Locked:
                pass
            raise HTTPException(401, "a token with the sessions scope is required",
                                headers={"WWW-Authenticate": 'Bearer realm="telerouter"'})
        return tok

    async def api_body(request: Request, limit: int = 300_000) -> dict:
        raw = await request.body()
        if len(raw) > limit:
            raise HTTPException(413, "request too large")
        try:
            data = json.loads(raw or b"{}")
        except ValueError as e:
            raise HTTPException(400, "invalid JSON") from e
        if not isinstance(data, dict):
            raise HTTPException(400, "a JSON object is expected")
        return data

    async def api_call(coro):
        try:
            return await coro
        except ApiError as e:
            raise HTTPException(e.status, e.detail) from e

    # -- draft attachments (0.33): the file an agent announced with classroom_prepare_upload. The one-time 256-bit code
    # in the header is the whole credential; also on the loopback listener, so agents reach it through their tunnel.
    async def classroom_upload(request: Request):
        from ..classroom import MAX_FILE
        ip = client_ip(request)
        try:
            throttle.check(f"v1:{ip}")
        except security.Locked as e:
            raise HTTPException(429, "too many attempts, try again later",
                                headers={"Retry-After": str(int(e.retry_after) + 1)}) from e
        up = engine.classroom.claim_upload(request.headers.get("x-upload-code", "")[:200])
        if up is None:
            try:
                throttle.begin(f"v1:{ip}")
            except security.Locked:
                pass
            raise HTTPException(401, "unknown, used or expired upload code")
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > MAX_FILE:
                raise HTTPException(413, f"at most {MAX_FILE // (1024 * 1024)} MB")
        if not data:
            raise HTTPException(422, "the file is empty")
        up["data"] = bytes(data)
        return {"ok": True, "file": up["name"], "bytes": len(data)}

    app.post("/v1/classroom/uploads")(classroom_upload)

    # -- Classroom API (/v1/classroom, 0.29): apps (e.g. Calendula) read assignments and their state -------------
    # A bearer token with at least one Classroom box (MCP access → Tokens → Edit → Classroom) is the whole credential;
    # the token's boxes decide which accounts it sees. Read-only. Bad tokens are throttled per IP like the Sessions API.
    def classroom_token(request: Request) -> McpToken:
        ip = client_ip(request)
        try:
            throttle.check(f"v1:{ip}")
        except security.Locked as e:
            raise HTTPException(429, "too many attempts, try again later",
                                headers={"Retry-After": str(int(e.retry_after) + 1)}) from e
        tok = engine.mcp.authenticate(request)
        if not tok or not engine.classroom.accounts_for(tok):
            try:
                throttle.begin(f"v1:{ip}")
            except security.Locked:
                pass
            raise HTTPException(401, "a token with a Classroom account ticked is required",
                                headers={"WWW-Authenticate": 'Bearer realm="telerouter"'})
        return tok

    async def classroom_call(coro):
        try:
            return await coro
        except gmailmod.GmailError as e:
            text = str(e)
            if any(w in text for w in ("using the browser", "cannot reach", "did not answer", "not signed in",
                                       "signed out", "not set up")):
                raise HTTPException(503, text, headers={"Retry-After": "120"}) from e
            raise HTTPException(422, text) from e

    def classroom_states(raw: str) -> tuple[str, ...]:
        from ..classroom import STATES
        want = tuple(s.strip() for s in raw.split(",") if s.strip()) if raw else STATES
        if any(s not in STATES for s in want):
            raise HTTPException(422, f"state: any of {', '.join(STATES)}")
        return want

    @app.get("/v1/classroom/accounts")
    async def v1_classroom_accounts(request: Request):
        tok = classroom_token(request)
        return {"accounts": [{"id": a.id, "email": a.email, "name": a.name, "kind": a.kind,
                              "needs_reconnect": bool(a.error)} for a in engine.classroom.accounts_for(tok)]}

    @app.get("/v1/classroom/assignments")
    async def v1_classroom_assignments(request: Request, account: str = "", state: str = ""):
        tok = classroom_token(request)
        want = classroom_states(state[:100])
        acc = await classroom_call(_pick(tok, account[:320]))
        rows = await classroom_call(engine.classroom.assignments(acc, want))
        return {"account": acc.email, "timezone": engine.classroom.tz, "assignments": rows}

    @app.get("/v1/classroom/assignments/{course_id}/{assignment_id}")
    async def v1_classroom_assignment(request: Request, course_id: str, assignment_id: str, account: str = ""):
        tok = classroom_token(request)
        acc = await classroom_call(_pick(tok, account[:320]))
        return {"account": acc.email,
                **await classroom_call(engine.classroom.assignment_state(acc, course_id[:100], assignment_id[:100]))}

    async def _pick(tok, ref):
        return engine.classroom.pick(tok, ref)

    @app.get("/v1/machines")
    async def v1_machines(request: Request):
        api_token(request)
        return {"machines": await engine.api_sessions.machines()}

    @app.get("/v1/sessions")
    async def v1_sessions(request: Request):
        return {"sessions": engine.api_sessions.list(api_token(request))}

    @app.post("/v1/sessions", status_code=202)
    async def v1_new_session(request: Request):
        tok = api_token(request)
        async def go():
            body = api_parse(NewSession, await api_body(request))
            return await engine.api_sessions.create(tok, body)
        return await api_call(go())

    @app.get("/v1/sessions/{sid}")
    async def v1_session(sid: str, request: Request):
        tok = api_token(request)
        async def go():
            return engine.api_sessions.get(tok, sid)
        return await api_call(go())

    @app.get("/v1/sessions/{sid}/screen")
    async def v1_screen(sid: str, request: Request, history: int = 0):
        tok = api_token(request)
        return {"screen": (await api_call(engine.api_sessions.screen(tok, sid, history)))[-200_000:]}

    @app.post("/v1/sessions/{sid}/messages", status_code=202)
    async def v1_send(sid: str, request: Request):
        tok = api_token(request)
        async def go():
            body = api_parse(SendText, await api_body(request))
            return await engine.api_sessions.send(tok, sid, body)
        return await api_call(go())

    @app.delete("/v1/sessions/{sid}")
    async def v1_close(sid: str, request: Request):
        tok = api_token(request)
        return await api_call(engine.api_sessions.close(tok, sid))

    # -- MCP --------------------------------------------------------------------------------------------------------
    @app.api_route("/mcp", methods=["GET", "POST", "DELETE"])
    async def mcp_endpoint(request: Request):
        return await engine.mcp.handle(request)

    # -- client files ------------------------------------------------------------------------------------------------
    @app.get("/ca.pem")
    async def ca_pem():
        return Response(tls.ca_pem, media_type="application/x-pem-file")

    @app.get("/client/install.sh")
    async def install_sh():
        script = (CLIENT_SRC / "install.sh").read_text()
        script = script.replace("@SPKI_PIN@", f"sha256//{tls.server_spki}").replace("@CA_SHA256@", tls.ca_sha256)
        return PlainTextResponse(script, media_type="text/x-shellscript")

    @app.get("/client/telerouter-client.tar.gz")
    async def client_pkg():
        return Response(tarball, media_type="application/gzip")

    # -- speaker WebSocket ------------------------------------------------------------------------------------------
    @app.websocket("/ws/client")
    async def ws_client(ws: WebSocket):
        ip = client_ip(ws)
        # X-Telerouter-Token: for phones behind a reverse proxy that uses Authorization itself (e.g. Authentik)
        token = ws.headers.get("x-telerouter-token", "").strip() or security.bearer(ws.headers)
        try:
            throttle.check(f"ip:{ip}")
        except security.Locked:
            await ws.close(code=1008)
            return
        client = None
        if token.startswith("trc_"):
            client = next((c for c in cfg.clients if security.token_matches(token, c.token_hash)), None)
        if not client or not client.enabled:
            try:
                throttle.begin(f"ip:{ip}")
            except security.Locked:
                pass
            log.warning("speaker connection with an invalid token from %s", ip)
            await ws.close(code=1008)
            return
        if len(engine.clients) >= settings.max_clients and client.id not in engine.clients:
            await ws.close(code=1013)
            return
        await ws.accept()
        conn = ClientConn(client, ws.send_bytes, ws.send_text)
        client.last_seen = time.time()
        store.save()
        engine.attach_client(conn)
        log.info("speaker '%s' connected from %s", client.name, ip)
        fed = next((s for s in store.config.speakers if s.mic == client.id), None)
        agent = store.agent_for_speaker(fed) if fed else store.voice_agent()
        await conn.send_json({"type": "config", "volume": 100, "server_version": settings.version,
                              "client_id": client.id, "name": client.name,
                              "assistant": agent.name if agent else "",
                              "language": store.config.voice.language, "features": ["utterance", phonecalls.FEATURE]})
        bucket, bucket_t = 0, time.monotonic()

        async def pinger():
            while True:
                await asyncio.sleep(20)
                await conn.send_json({"type": "ping"})

        ping = asyncio.create_task(pinger())
        try:
            while not conn.closed.is_set():
                try:
                    msg = await asyncio.wait_for(ws.receive(), 60)
                except TimeoutError:
                    log.info("speaker '%s' went quiet - closing", client.name)
                    break
                if msg["type"] == "websocket.disconnect":
                    break
                data = msg.get("bytes")
                if data is not None:
                    if len(data) > MAX_WS_BINARY:
                        break
                    now = time.monotonic()
                    if now - bucket_t > 1.0:
                        bucket, bucket_t = 0, now
                    bucket += len(data)
                    if bucket > 96_000:        # 3x the real-time rate of 16 kHz PCM16: drop the excess
                        continue
                    conn.mic(data)
                    continue
                text = msg.get("text") or ""
                if len(text) > MAX_WS_TEXT:
                    break
                try:
                    obj = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                t = obj.get("type")
                if t == "hello":
                    conn.aec = bool(obj.get("aec"))
                    conn.wants_text = obj.get("transcript") is True
                    conn.wants_partial = conn.wants_text and obj.get("partial") is True
                    conn.speech = obj.get("speech") is not False
                    conn.device_stt = obj.get("stt") == "device"
                    client.platform = str(obj.get("platform") or "")[:64]
                    client.client_version = str(obj.get("version") or "")[:32]
                    conn.display = obj.get("display") is True
                    conn.agent_events = obj.get("agent_events") is True
                    if conn.display:
                        client.display = True
                    store.save()
                    if conn.display:
                        await conn.send_json(screensmod.message(engine, client.id))
                        screensmod.calendar_soon(engine, client.id)
                        screensmod.usage_soon(engine, client.id)
                        engine.t3_threads.soon()
                    if conn.display or (conn.agent_events and conn.client.agent_approvals):
                        await engine.mcp.show_open_approvals(conn)
                        await engine.events.replay(conn)
                    vs = engine.speaker_for_mic(client.id)
                    if vs and conn.device_stt:    # the phone connects the moment it hears "Hey Jarvis"
                        engine.voice.phone_woke(vs)
                elif t == "approval_answer":      # the owner tapped Yes/No on the screen (approval.py)
                    if not engine.events.answer(conn, obj) and (conn.display or (getattr(conn, "agent_events", False) and conn.client.agent_approvals)):
                        engine.mcp.screen_answer(client.id, obj)
                elif t == "display_size":         # the smart display page's size, for the layout editor
                    if conn.display:
                        screensmod.set_size(engine, client.id, obj.get("width"), obj.get("height"))
                elif t == "wake":                 # the phone started listening itself on an open connection
                    vs = engine.speaker_for_mic(client.id)
                    if vs and conn.device_stt:
                        engine.voice.phone_woke(vs)
                elif t == "assistant":            # the app's assistant sheet opened/closed (it says so itself)
                    if isinstance(obj.get("open"), bool):
                        client.assistant_open = obj["open"]
                        client.assistant_changed = time.time()
                        store.save()
                        log.info("speaker '%s' assistant %s", client.name, "open" if obj["open"] else "closed")
                elif t == "phone_contacts":       # who this phone may call from its own SIM (kept in memory only)
                    conn.phone_contacts = phonecalls.parse(obj.get("contacts"))
                elif t == "call_result":
                    conn.call_result(obj)
                elif t == "utterance":            # the phone recognised what was said itself
                    vs = engine.speaker_for_mic(client.id)
                    words = obj.get("text")
                    if vs and isinstance(words, str) and conn.device_stt:
                        engine.voice.utterance(vs, words[:4000])
                elif t == "button":               # the device's buttons act on the speaker using its mic
                    vs = engine.speaker_for_mic(client.id)
                    if vs and obj.get("action") == "talk" and vs.state == "idle":
                        engine.voice.start_turn(vs, cue=obj.get("cue") is not False)
                    elif vs and obj.get("action") == "cancel" and vs.busy_task:
                        vs.busy_task.cancel()
                        vs.flush()
        except WebSocketDisconnect:
            pass
        finally:
            ping.cancel()
            client.last_seen = time.time()
            store.save()
            await engine.detach_client(conn)
            log.info("speaker '%s' disconnected", client.name)

    # -- usage of Claude Code and Codex (usage.py) --------------------------------------------------------------------
    @app.get("/api/usage")
    async def usage_summary(days: Literal["1", "7", "30", "90"] = "30", tz: str = Query("UTC", max_length=64)):
        return await engine.usage.summary(int(days), tz)

    @app.post("/api/usage/refresh")
    async def usage_refresh(body: UsageRefresh):
        try:
            engine.usage.refresh(automatic=body.automatic)
        except UsageError as e:
            raise HTTPException(409, str(e)) from e
        return {"scanning": engine.usage.scanning}

    @app.post("/api/usage/limits")
    async def usage_limits(body: UsageRefresh):
        try:
            out = await engine.usage.read_limits(True, automatic=body.automatic)
        except UsageError as e:
            raise HTTPException(409, str(e)) from e
        engine.no_waste.changed()
        return out

    @app.put("/api/usage/enabled")
    async def usage_enabled(body: UsageEnabled):
        cfg.usage.enabled = body.enabled
        store.save()
        log.info("usage tracking turned %s", "on" if body.enabled else "off")
        screensmod.usage_soon(engine)
        return {"ok": True}

    @app.put("/api/usage/options")
    async def usage_options(body: UsageOptions):
        cfg.usage.antigravity_gemini_only = body.antigravity_gemini_only
        store.save()
        log.info("usage options: antigravity_gemini_only=%s", body.antigravity_gemini_only)
        screensmod.usage_soon(engine)
        return {"ok": True, "antigravity_gemini_only": cfg.usage.antigravity_gemini_only}

    @app.put("/api/usage/prices")
    async def usage_prices(body: UsagePrices):
        cfg.usage.prices, cfg.usage.aliases = body.prices, body.aliases
        store.save()
        return {"ok": True}

    @app.get("/api/usage/no-waste")
    async def no_waste():
        return engine.no_waste.info()

    @app.put("/api/usage/no-waste")
    async def no_waste_save(payload: dict):
        body = merge(NoWasteSettings, None, payload)
        cfg.usage.no_waste = body
        store.save()
        engine.no_waste.changed()
        log.info("no waste tasks: %s", ", ".join(
            f"{p} keep {r.keep}%" + (f" ({len(r.day_keep)} daily)" if r.day_keep else "")
            if r.enabled else f"{p} off" for p, r in body if p != "timezone"))
        return engine.no_waste.info()

    # -- static UI ---------------------------------------------------------------------------------------------------
    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/static/{name}")
    async def static(name: str):
        if not re.fullmatch(r"[a-z0-9_-]+\.(js|css|svg|png)", name):
            raise HTTPException(404)
        p = STATIC / name
        if not p.exists():
            raise HTTPException(404)
        return FileResponse(p)

    # -- loopback app for agent tunnels (MCP only) ---------------------------------------------------------------------
    internal = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @internal.api_route("/mcp", methods=["GET", "POST", "DELETE"])
    async def internal_mcp(request: Request):
        return await engine.mcp.handle(request)

    internal.post("/v1/classroom/uploads")(classroom_upload)

    return app, internal


def _qr_data_url(text: str) -> str:
    try:
        import qrcode
        import qrcode.image.svg
    except ImportError:
        return ""
    img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, box_size=8)
    buf = io.BytesIO()
    img.save(buf)
    return "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode()
