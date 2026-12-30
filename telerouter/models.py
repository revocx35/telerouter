"""Persistent configuration (pydantic). Secrets are write-only in the API (see web/app.py `redact`)."""

from __future__ import annotations

import os
import re
import secrets
import time
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator


def new_id() -> str:
    return secrets.token_hex(4)


NAME_RE = re.compile(r"^[^\x00-\x1f<>]{1,64}$")
TMUX_RE = re.compile(r"^[A-Za-z0-9_.-]{1,48}$")
HOST_RE = re.compile(r"^[A-Za-z0-9.:\[\]_-]{1,253}$")
USER_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9._:/\[\]-]{0,80}$")
WAKE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

SECRET_FIELDS = {"context_summary", "password", "token", "password_hash", "totp_secret", "token_hash", "code_hash", "client_secret",
                 "refresh_token", "app_password"}


def _name(v: str) -> str:
    v = " ".join(v.split())
    if not NAME_RE.match(v):
        raise ValueError("1-64 characters, no control characters or < >")
    return v


class Admin(BaseModel):
    username: str
    password_hash: str
    totp_secret: str = ""
    totp_enabled: bool = False
    created: float = Field(default_factory=time.time)


class Pbx(BaseModel):
    """The PBX account telerouter registers (one extension)."""
    enabled: bool = False
    host: str = ""
    port: int = Field(default=5060, ge=1, le=65535)
    username: str = ""                # the extension
    password: str = ""
    auth_username: str = ""
    domain: str = ""
    display_name: str = "Telerouter"
    expires: int = Field(default=300, ge=60, le=3600)
    contact_user: str = Field(default_factory=lambda: "tr-" + secrets.token_hex(4))

    @field_validator("host")
    @classmethod
    def _host(cls, v: str) -> str:
        v = v.strip()
        if v and not HOST_RE.match(v):
            raise ValueError("invalid host")
        return v


class Integration(BaseModel):
    """A linked wa2sip or cam2sip instance (its integration API v1)."""
    id: str = Field(default_factory=new_id)
    kind: Literal["wa2sip", "cam2sip"]
    name: str = ""
    url: str                          # https://host:port of its web UI/API
    token: str = ""                   # its integration token (we are the client: stored, write-only in our API)
    tls_fingerprint: str = ""         # sha256 of its certificate (hex); "" = verify against system CAs
    tls_cert: str = ""                # the pinned certificate (PEM), the trust anchor for this link
    enabled: bool = True
    inbound: bool = True              # wa2sip: let it ring telerouter for incoming WhatsApp calls
    last_sync: float = 0.0
    last_error: str = ""

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if not re.match(r"^https://[A-Za-z0-9.:\[\]_-]+(:\d+)?$", v):
            raise ValueError("must be https://host[:port] (no path)")
        return v


ContactKind = Literal["pbx", "whatsapp", "camera", "tmux"]
InboundPolicy = Literal["default", "agent", "client", "reject"]


class Contact(BaseModel):
    id: str = Field(default_factory=new_id)
    kind: ContactKind
    source: str = "manual"            # "manual" or an integration id
    source_ref: str = ""              # the target id at the source (wa2sip contact / cam2sip camera)
    name: str                         # name at the source
    alias: str = ""                   # "referred name": what agents see and what you say ("dad")
    description: str = ""             # extra hint for agents ("my father, lives in Izmir")
    number: str = ""                  # extension / phone number (pbx, whatsapp)
    enabled: bool = True              # visible to agents (MCP) and callable
    inbound: InboundPolicy = "default"
    inbound_client: str = ""          # speaker id when inbound == "client" (ring a speaker)
    inbound_agent: str = ""           # agent id when inbound == "agent" ("" = default agent)
    missing: bool = False             # gone at the source on the last sync

    @property
    def label(self) -> str:
        return self.alias or self.name

    @field_validator("name")
    @classmethod
    def check_name(cls, v: str) -> str:
        return _name(v)

    @field_validator("alias", "description")
    @classmethod
    def _text(cls, v: str) -> str:
        v = " ".join(v.split())
        if len(v) > 200 or any(c in v for c in "<>"):
            raise ValueError("max 200 characters, no < >")
        return v

    @field_validator("number")
    @classmethod
    def _number(cls, v: str) -> str:
        v = v.strip()
        if v and not re.match(r"^\+?[0-9*#]{1,32}$", v):
            raise ValueError("digits only (optional leading +)")
        return v


class Client(BaseModel):
    """An enrolled speaker device (Linux/macOS client): a microphone and a loudspeaker on one machine.
    What agents and you talk to is a `Speaker`, which takes its microphone and its output from devices."""
    id: str = Field(default_factory=new_id)
    name: str
    room: str = ""
    token_hash: str = ""
    created: float = Field(default_factory=time.time)
    last_seen: float = 0.0
    platform: str = ""
    client_version: str = ""
    enabled: bool = True
    # the app's voice assistant sheet, as the device reported it: True open, False closed, None never said.
    # A closed sheet means the person cannot hear an answer there (and it usually makes the device
    # disconnect), so an agent that finishes late can decide to phone them instead (mcp.list_speakers).
    agent_approvals: bool = False
    assistant_open: bool | None = None
    assistant_changed: float = 0.0            # when the device last opened or closed it
    display: bool = False                     # its client serves a smart display page (hello "display": true)

    @field_validator("name")
    @classmethod
    def check_name(cls, v: str) -> str:
        return _name(v)


class CastDevice(BaseModel):
    """A Google Cast speaker (Chromecast built-in): an output only (it has no microphone telerouter can use)."""
    id: str = Field(default_factory=new_id)
    name: str
    host: str                         # its address (updated from mDNS when DHCP moves it)
    port: int = Field(default=8009, ge=1, le=65535)
    uuid: str = ""                    # mDNS id: finds the device again under a new address
    model: str = ""
    enabled: bool = True

    @field_validator("name")
    @classmethod
    def check_name(cls, v: str) -> str:
        return _name(v)

    @field_validator("host")
    @classmethod
    def _host(cls, v: str) -> str:
        v = v.strip()
        if not HOST_RE.match(v):
            raise ValueError("invalid host")
        return v

    @field_validator("uuid", "model")
    @classmethod
    def _text(cls, v: str) -> str:
        v = " ".join(v.split())[:64]
        if any(c in v for c in "<>"):
            raise ValueError("no < >")
        return v


class Speaker(BaseModel):
    """A speaker as agents and you see it ("odam"): a microphone from one device and an output from another
    (or the same) device. `mic` is a client id; `output` is "client:<id>" or "cast:<id>"."""
    id: str = Field(default_factory=new_id)
    name: str
    room: str = ""
    enabled: bool = True
    mic: str = ""                     # client id ("" = no microphone: announcements only)
    output: str = ""                  # "client:<id>" | "cast:<id>" ("" = none)
    cues: Literal["auto", "output", "mic"] = "auto"   # beeps: auto = on the mic device when the output is a Cast speaker
    agent_id: str = ""                # "" = default agent
    wake_words: list[str] = Field(default_factory=list)   # [] = global setting
    volume: int = Field(default=100, ge=0, le=200)
    visible_to_agents: bool = True
    thinking_cue: Literal["default", "on", "off"] = "default"   # ticks while the agent works ("default" = Voice setting)

    @field_validator("name")
    @classmethod
    def check_name(cls, v: str) -> str:
        return _name(v)

    @field_validator("room")
    @classmethod
    def _room(cls, v: str) -> str:
        v = " ".join(v.split())
        if len(v) > 64 or any(c in v for c in "<>"):
            raise ValueError("max 64 characters, no < >")
        return v

    @field_validator("mic")
    @classmethod
    def _mic(cls, v: str) -> str:
        if v and not re.match(r"^[0-9a-f]{8}$", v):
            raise ValueError("invalid microphone device")
        return v

    @field_validator("output")
    @classmethod
    def _output(cls, v: str) -> str:
        if v and not re.match(r"^(client|cast):[0-9a-f]{8}$", v):
            raise ValueError("invalid output device")
        return v

    @field_validator("wake_words")
    @classmethod
    def _ww(cls, v: list[str]) -> list[str]:
        for w in v:
            if not WAKE_RE.match(w):
                raise ValueError("invalid wake word model name")
        return v[:4]


class Enrollment(BaseModel):
    id: str = Field(default_factory=new_id)
    name: str
    code_hash: str
    expires: float


class ExtraMcpServer(BaseModel):
    """Another MCP server the agent gets (e.g. Home Assistant's /api/mcp), next to telerouter's own."""
    name: str                          # tool prefix for the agent, e.g. "home-assistant"
    url: str                           # https://... (plain http only on loopback)
    token: str = ""                    # sent as "Authorization: Bearer <token>"; write-only in the API
    description: str = ""              # what it is for, told to the agent ("lights, switches, sensors")
    enabled: bool = True
    auto_approve: bool = True          # allow its tools without permission prompts (voice can't answer them)
    # its own CA (PEM) for servers with a private certificate (e.g. the Zigbee IR Remote app); "" = public CAs
    tls_ca: str = ""

    @field_validator("tls_ca")
    @classmethod
    def _ca(cls, v: str) -> str:
        v = v.strip()
        if not v:
            return ""
        import ssl
        if len(v) > 8000 or v.count("-----BEGIN CERTIFICATE-----") != 1:
            raise ValueError("one PEM certificate")
        try:
            ssl.create_default_context(cadata=v)       # parses it for real (base64 alone is not enough)
        except (ValueError, ssl.SSLError) as e:
            raise ValueError("not a PEM certificate") from e
        return v + "\n"

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = v.strip().lower()
        if not re.match(r"^[a-z0-9][a-z0-9_-]{0,31}$", v) or v == "telerouter":
            raise ValueError("lower-case letters, digits, - and _ (not 'telerouter')")
        return v

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        v = v.strip()
        if not re.match(r"^(https://[A-Za-z0-9.\-\[\]:]+|http://(127\.0\.0\.1|localhost)(:\d+)?)(/[A-Za-z0-9._~/%-]*)?$", v):
            raise ValueError("must be an https:// URL (plain http only for 127.0.0.1)")
        return v

    @field_validator("description")
    @classmethod
    def _desc(cls, v: str) -> str:
        v = " ".join(v.split())
        if len(v) > 300:
            raise ValueError("max 300 characters")
        return v


class ExternalMcpServer(ExtraMcpServer):
    """An MCP server telerouter itself connects to and re-serves on its /mcp as '<name>__<tool>' tools, to every
    MCP token it is shared with (gateway.py). `auto_approve` is unused here."""
    id: str = Field(default_factory=new_id)
    tokens: list[str] = Field(default_factory=lambda: ["*"], max_length=200)   # MCP token ids, "*" = all
    hidden_tools: list[str] = Field(default_factory=list, max_length=300)      # upstream tool names not passed on

    @field_validator("tokens", "hidden_tools")
    @classmethod
    def _names(cls, v: list[str]) -> list[str]:
        if any(not isinstance(x, str) or not x or len(x) > 128 for x in v):
            raise ValueError("invalid entry")
        return list(dict.fromkeys(v))


AgentKind = Literal["claude", "hermes", "codex", "antigravity"]


class Machine(BaseModel):
    """A host telerouter reaches over SSH: runs telerouter's agents and/or your own agent tmux sessions."""
    id: str = Field(default_factory=new_id)
    name: str
    host: str
    port: int = Field(default=22, ge=1, le=65535)
    username: str
    host_key: str = ""                # pinned OpenSSH public host key
    enabled: bool = True
    native: bool = False
    agent_kind: AgentKind = "claude"   # what runs in its tmux sessions
    list_tmux: bool = True            # list its tmux sessions as connections
    reply_timeout: int = Field(default=600, ge=30, le=7200)   # tmux sessions can work for a while
    # agents telerouter runs may start new tmux sessions with a fresh agent here (MCP new_session)
    allow_new_sessions: bool = False
    new_session_model: str = ""        # "" = the agent's own default
    new_session_permission_mode: Literal["default", "acceptEdits", "auto", "bypassPermissions", "dontAsk", "plan"] = "auto"
    # apps with an MCP token that has the "sessions" scope may start agent sessions here (Sessions API, /v1)
    allow_api_sessions: bool = False
    api_codex_root: str = ""  # empty = read-only, otherwise one writable child per app job

    @field_validator("api_codex_root")
    @classmethod
    def _api_root(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if value and (not re.fullmatch(r"~?/[A-Za-z0-9_./ -]{1,170}", value)
                      or any(part in ("", ".", "..") for part in value.split("/")[1:])):
            raise ValueError("Use a dedicated path such as ~/jobs, or leave blank for read-only")
        return value

    @field_validator("new_session_model")
    @classmethod
    def _model(cls, v: str) -> str:
        if not MODEL_RE.match(v):
            raise ValueError("invalid model name")
        return v

    @field_validator("name")
    @classmethod
    def check_name(cls, v: str) -> str:
        return _name(v)

    @field_validator("host")
    @classmethod
    def _host(cls, v: str) -> str:
        v = v.strip()
        if not HOST_RE.match(v):
            raise ValueError("invalid host")
        return v

    @field_validator("username")
    @classmethod
    def _user(cls, v: str) -> str:
        if not USER_RE.match(v):
            raise ValueError("invalid user name")
        return v


class Agent(BaseModel):
    id: str = Field(default_factory=new_id)
    name: str = "Jarvis"              # how it introduces itself on calls
    kind: AgentKind = "claude"
    native: bool = False
    enabled: bool = True
    autostart: bool = True
    machine_id: str = ""              # the Machine it runs on (host/port/user/key are copied from it)
    host: str = ""
    port: int = Field(default=22, ge=1, le=65535)
    username: str = ""
    host_key: str = ""                # pinned OpenSSH public host key ("ssh-ed25519 AAAA...")
    workdir: str = "~"
    tmux_session: str = ""
    model: str = Field(default_factory=lambda data: "claude-sonnet-5-5" if data.get("kind") == "claude" else "")
    effort: Literal["low", "medium", "high", "xhigh", "max", ""] = "medium"
    permission_mode: Literal["default", "acceptEdits", "auto", "bypassPermissions", "dontAsk", "plan"] = "auto"
    hermes_provider: str = ""
    extra_instructions: str = ""      # appended to the voice instructions
    mcp_remote_port: int = Field(default=47801, ge=1024, le=65535)
    context_summary: str = ""
    session_uuid: str = ""            # Claude Code --session-id (kept across restarts with --resume)
    mcp_token_id: str = ""
    reply_timeout: int = Field(default=300, ge=10, le=3600)
    context_limit_k: int = Field(default=200, ge=0, le=2000)  # above this the header asks it to compact itself; 0 = off
    mcp_servers: list[ExtraMcpServer] = Field(default_factory=list, max_length=10)

    @field_validator("mcp_servers")
    @classmethod
    def _unique(cls, v: list[ExtraMcpServer]) -> list[ExtraMcpServer]:
        names = [s.name for s in v]
        if len(names) != len(set(names)):
            raise ValueError("MCP server names must be unique")
        return v

    @field_validator("name")
    @classmethod
    def check_name(cls, v: str) -> str:
        return _name(v)

    @field_validator("host")
    @classmethod
    def _host(cls, v: str) -> str:
        v = v.strip()
        if v and not HOST_RE.match(v):
            raise ValueError("invalid host")
        return v

    @field_validator("username")
    @classmethod
    def _user(cls, v: str) -> str:
        if v and not USER_RE.match(v):
            raise ValueError("invalid user name")
        return v

    @field_validator("tmux_session")
    @classmethod
    def _tmux(cls, v: str) -> str:
        if v and not TMUX_RE.match(v):
            raise ValueError("letters, digits, . _ - only")
        return v

    @field_validator("model", "hermes_provider")
    @classmethod
    def _model(cls, v: str) -> str:
        if not MODEL_RE.match(v):
            raise ValueError("invalid model/provider name")
        return v

    @field_validator("workdir")
    @classmethod
    def _workdir(cls, v: str) -> str:
        v = v.strip() or "~"
        if not re.match(r"^~?[A-Za-z0-9_./ -]{0,200}$", v) or ".." in v.split("/"):
            raise ValueError("plain path (letters, digits, _ . / - and spaces)")
        return v

    @field_validator("extra_instructions")
    @classmethod
    def _extra(cls, v: str) -> str:
        if len(v) > 4000:
            raise ValueError("max 4000 characters")
        return v

    @property
    def session_name(self) -> str:
        return self.tmux_session or f"telerouter-{self.id}"


McpScope = Literal["contacts", "calls", "speak", "clients", "messaging", "memory", "sessions"]
# What a token may do in a connected Gmail account (gmail.py): read mail, write drafts, send, labels/archive/read
# state, move to the trash. Granted per account, so one agent can e.g. read work mail but send only from home.
GmailPerm = Literal["read", "draft", "send", "organize", "trash"]
GMAIL_PERMS: tuple[str, ...] = ("read", "draft", "send", "organize", "trash")


class McpToken(BaseModel):
    id: str = Field(default_factory=new_id)
    name: str
    token_hash: str = ""
    created: float = Field(default_factory=time.time)
    last_used: float = 0.0
    scopes: list[McpScope] = Field(default_factory=lambda: ["contacts", "calls", "speak", "clients"])
    contacts: list[str] = Field(default_factory=lambda: ["*"])    # contact ids or "*"
    clients: list[str] = Field(default_factory=lambda: ["*"])     # speaker ids or "*"
    agent_id: str = ""               # set for the token telerouter made for one of its agents
    gmail: dict[str, list[GmailPerm]] = Field(default_factory=dict)   # Gmail account id -> what it may do there
    classroom: list[str] = Field(default_factory=list)   # Google Classroom account ids it may read (classroom.py)
    classroom_draft: list[str] = Field(default_factory=list)   # ... and where it may attach draft files (0.33)

    @field_validator("name")
    @classmethod
    def check_name(cls, v: str) -> str:
        return _name(v)

    @field_validator("gmail")
    @classmethod
    def _gmail(cls, v: dict[str, list[str]]) -> dict[str, list[str]]:
        if len(v) > 20 or any(not re.match(r"^[A-Za-z0-9_-]{1,32}$", k) for k in v):
            raise ValueError("invalid Gmail account ids")
        return {k: [p for p in GMAIL_PERMS if p in perms] for k, perms in v.items() if perms}

    @field_validator("classroom", "classroom_draft")
    @classmethod
    def _classroom(cls, v: list[str]) -> list[str]:
        if len(v) > 20 or any(not re.match(r"^[A-Za-z0-9_-]{1,32}$", k) for k in v):
            raise ValueError("invalid Classroom account ids")
        return list(dict.fromkeys(v))

    def gmail_allows(self, account_id: str, perm: str) -> bool:
        return perm in self.gmail.get(account_id, [])

    def allows_contact(self, cid: str) -> bool:
        return "*" in self.contacts or cid in self.contacts

    def allows_client(self, cid: str) -> bool:
        return "*" in self.clients or cid in self.clients


class VoiceSettings(BaseModel):
    wake_words: list[str] = Field(default_factory=lambda: ["hey_jarvis"])
    language: str = "en"             # Whisper language ("" = auto-detect)
    tts_voice: str = "en_US-lessac-medium"
    beep_volume: int = Field(default=40, ge=0, le=100)
    listen_timeout: float = Field(default=6.0, ge=2, le=30)     # wait for speech after the start beep
    max_utterance: float = Field(default=45.0, ge=3, le=120)
    end_silence_ms: int = Field(default=1000, ge=300, le=4000)        # speakers (same pause as the phone app)
    phone_end_silence_ms: int = Field(default=1000, ge=300, le=4000)  # phone calls
    vad_threshold: float = Field(default=0.5, ge=0.1, le=0.95)
    follow_up: bool = False           # listen again (no wake word) right after a reply
    thinking_cue: bool = True         # soft tick while the agent works (every few seconds)
    # a phone call's audio (e.g. telerouter itself saying "Hey Jarvis" on your phone) must not start a turn
    # on a speaker that hears it: no new turns while a call that isn't on that speaker is going on
    wake_during_calls: bool = False
    # one "Hey Jarvis" heard by several devices: the first of these speaker ids answers, the others stand down;
    # speakers not listed come after them, phones (the app) before the others
    wake_order: list[str] = Field(default_factory=list, max_length=100)
    pause_defaults: int = 0           # store.migrate: which default pauses were applied (2 = 0.25's 1 s)

    @field_validator("wake_order")
    @classmethod
    def _wo(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for x in v:
            if not isinstance(x, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", x):
                raise ValueError("invalid speaker id")
            if x not in out:
                out.append(x)
        return out

    @field_validator("wake_words")
    @classmethod
    def _ww(cls, v: list[str]) -> list[str]:
        for w in v:
            if not WAKE_RE.match(w):
                raise ValueError("invalid wake word model name")
        if not v:
            raise ValueError("pick at least one wake word")
        return v[:4]

    @field_validator("language")
    @classmethod
    def _lang(cls, v: str) -> str:
        if v and not re.match(r"^[a-z]{2,3}$", v):
            raise ValueError("two- or three-letter language code, or empty for auto")
        return v

    @field_validator("tts_voice")
    @classmethod
    def _voice(cls, v: str) -> str:
        if not re.match(r"^[A-Za-z0-9_.-]{1,80}$", v):
            raise ValueError("invalid voice name")
        return v


class CallSettings(BaseModel):
    ring_timeout: int = Field(default=45, ge=5, le=180)
    inbound_default: Literal["agent", "client", "reject"] = "reject"   # known contacts with policy "default"
    inbound_default_client: str = ""
    unknown_callers: Literal["reject", "agent"] = "reject"
    agent_greeting: str = "Hello, this is {agent}. How can I help?"
    agent_call_pin: str = ""          # DTMF PIN asked before an inbound caller talks to an agent
    max_call_minutes: int = Field(default=60, ge=1, le=600)
    announce_calls: bool = True       # say "Calling Dad" on the speaker before ringing
    # "ring me first": asking for a call rings this contact (your own extension), and the person you asked
    # for is dialled and bridged in when you answer, so a request from the phone app is a normal phone call.
    ring_first_contact: str = ""      # contact id ("" = off)
    ring_first_on_phone: bool = True  # do it by itself when the request came from the phone app
    # agents must get the owner's yes to "Calling X (number)?" before calling anyone but the ring-first contact
    confirm_calls: bool = True

    @field_validator("agent_call_pin")
    @classmethod
    def _pin(cls, v: str) -> str:
        if v and not re.match(r"^[0-9]{4,12}$", v):
            raise ValueError("4-12 digits")
        return v

    @field_validator("ring_first_contact")
    @classmethod
    def _rf(cls, v: str) -> str:
        v = v.strip()
        if len(v) > 32 or any(c in v for c in "<>\"'"):
            raise ValueError("invalid contact id")
        return v


HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
ENTITY_RE = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")


class QuietHours(BaseModel):
    """Do-not-disturb: quiet speakers for long tasks and no calls, unless you're at your desk."""
    enabled: bool = False
    start: str = "23:00"
    end: str = "08:00"
    timezone: str = Field(default_factory=lambda: os.environ.get("TZ") or "UTC")
    long_task_minutes: int = Field(default=5, ge=1, le=240)   # longer answers are not spoken on speakers
    block_calls: bool = True
    desk_sensors: list[str] = Field(default_factory=list)     # Home Assistant entity ids ("binary_sensor.desk_motion")
    desk_hold_minutes: int = Field(default=10, ge=0, le=240)  # motion seen this recently = still at the desk
    ha_url: str = ""          # Home Assistant base URL; "" = taken from an agent's Home Assistant MCP server
    token: str = ""           # its long-lived token (write-only); "" = from that MCP server

    @field_validator("start", "end")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        if not HHMM_RE.match(v.strip()):
            raise ValueError("HH:MM (24 h)")
        return v.strip()

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        from zoneinfo import ZoneInfo
        try:
            ZoneInfo(v)
        except Exception as e:
            raise ValueError("unknown time zone (e.g. Europe/Istanbul)") from e
        return v

    @field_validator("desk_sensors")
    @classmethod
    def _sensors(cls, v: list[str]) -> list[str]:
        v = [x.strip() for x in v if x.strip()]
        for x in v:
            if not ENTITY_RE.match(x):
                raise ValueError(f"invalid entity id: {x}")
        return v[:20]

    @field_validator("ha_url")
    @classmethod
    def _url(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if v and not re.match(r"^https://[A-Za-z0-9.\-\[\]:]+(:\d+)?$", v):
            raise ValueError("https://host[:port] (no path)")
        return v


TASK_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")


class ScheduledTask(BaseModel):
    """A prompt that runs on a schedule: in an agent's conversation (Jarvis), in a new tmux session each run,
    or in one tmux session the task keeps (with an advised context size)."""
    id: str = Field(default_factory=new_id)
    name: str
    enabled: bool = True
    prompt: str
    target: Literal["agent", "new_session", "task_session"] = "agent"
    agent_id: str = ""                # agent: "" = the default agent
    machine_id: str = ""              # sessions: where they start (as the machine's SSH user)
    folder: str = "~"                 # sessions: working folder (created if missing)
    session_name: str = ""            # task_session: its tmux session ("" = task-<name>)
    run_limit_pct: float = Field(default=0, ge=0, le=100)
    week_limit_pct: float = Field(default=0, ge=0, le=100)
    adaptive_budget: bool = False
    keep_sessions: int = Field(default=3, ge=1, le=20)        # new_session: the last runs' sessions kept
    context_limit_k: int = Field(default=0, ge=0, le=2000)    # task_session: gentle reminder above this (k tokens)
    # sessions: the model the agent runs on ("" = the machine's new-session model for Claude Code, Hermes' own
    # default). agent: unused, the agent keeps its own model (its conversation is shared with voice requests)
    model: str = ""
    # "nowaste": no clock, nowaste.py starts it when the subscription's week has enough left (sessions only)
    schedule: Literal["daily", "interval", "once", "cron", "nowaste"] = "daily"
    # nowaste: in turn again and again, the next run as soon as the last one ended, once a week, or once
    repeat: Literal["always", "continuous", "week", "once"] = "always"
    times: list[str] = Field(default_factory=lambda: ["09:00"], max_length=24)   # daily: HH:MM
    days: list[int] = Field(default_factory=list)            # daily: 0 = Monday; empty = every day
    every_minutes: int = Field(default=60, ge=5, le=60 * 24 * 31)
    at: str = ""                      # once: local date and time ("2026-10-20T09:00")
    cron: str = ""
    timezone: str = Field(default_factory=lambda: os.environ.get("TZ") or "UTC")
    timeout_minutes: int = Field(default=60, ge=1, le=24 * 60)
    # "agent": the agent's own rules decide whether it phones you about a run (e.g. your CLAUDE.md);
    # "task": it is told not to phone or announce anything unless the task asks for it
    calls: Literal["agent", "task"] = "agent"
    # Telegram messages (send_message) about a run: "agent" / "task" as above; "always": telerouter itself
    # sends the run's summary (or its error) to the paired Telegram chats and the agent is told not to
    messages: Literal["agent", "task", "always"] = "agent"

    @model_validator(mode="before")
    @classmethod
    def _old_calls(cls, data):
        # before 0.15 `calls: "task"` also meant "no messages": keep that for tasks saved without `messages`
        if isinstance(data, dict) and "messages" not in data and data.get("calls") == "task":
            data = {**data, "messages": "task"}
        return data

    @field_validator("model")
    @classmethod
    def _model(cls, v: str) -> str:
        v = v.strip()
        if not MODEL_RE.match(v) or v.startswith("-"):
            raise ValueError("invalid model name")
        return v

    @field_validator("name")
    @classmethod
    def check_name(cls, v: str) -> str:
        return _name(v)

    @field_validator("prompt")
    @classmethod
    def _prompt(cls, v: str) -> str:
        v = v.strip()
        if not v or len(v) > 8000:
            raise ValueError("1-8000 characters")
        return v

    @field_validator("folder")
    @classmethod
    def _folder(cls, v: str) -> str:
        v = " ".join(v.split()) or "~"
        if not re.match(r"^~?[A-Za-z0-9_./ -]{0,200}$", v) or ".." in v.split("/"):
            raise ValueError("plain path (letters, digits, _ . / - and spaces)")
        return v

    @field_validator("session_name")
    @classmethod
    def _session(cls, v: str) -> str:
        v = v.strip()
        if v and (not TASK_SESSION_RE.match(v) or v.startswith("telerouter-")):
            raise ValueError("letters, digits, - _ . (up to 40), not starting with telerouter-")
        return v

    @field_validator("times")
    @classmethod
    def _times(cls, v: list[str]) -> list[str]:
        v = [t.strip() for t in v if t.strip()]
        for t in v:
            if not HHMM_RE.match(t):
                raise ValueError("times as HH:MM (24 h)")
        return sorted(set(v))

    @field_validator("days")
    @classmethod
    def _days(cls, v: list[int]) -> list[int]:
        if any(d < 0 or d > 6 for d in v):
            raise ValueError("weekdays are 0 (Monday) to 6 (Sunday)")
        return sorted(set(v))

    @field_validator("at")
    @classmethod
    def _at(cls, v: str) -> str:
        v = v.strip()
        if v:
            import datetime as dt
            try:
                v = dt.datetime.fromisoformat(v).replace(tzinfo=None, second=0, microsecond=0).isoformat(timespec="minutes")
            except ValueError as e:
                raise ValueError("date and time like 2026-10-20T09:00") from e
        return v

    @field_validator("cron")
    @classmethod
    def _cron(cls, v: str) -> str:
        v = " ".join(v.split())
        if v:
            from .cron import Cron
            Cron(v)
        return v

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        return _check_tz(v)

    @model_validator(mode="after")
    def _schedule(self):
        if self.schedule == "daily" and not self.times:
            raise ValueError("pick at least one time of day")
        if self.schedule == "once" and not self.at:
            raise ValueError("pick the date and time")
        if self.schedule == "cron" and not self.cron:
            raise ValueError("enter the cron expression")
        if self.schedule == "nowaste" and self.target == "agent":
            raise ValueError("a no waste task runs in a session on a machine")
        return self

    @property
    def tmux_name(self) -> str:
        """task_session: the session it keeps."""
        return self.session_name or task_slug("task-" + self.name)


def task_slug(text: str, n: int = 40) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:n].strip("-")
    return s or "task"


def _check_tz(v: str) -> str:
    from zoneinfo import ZoneInfo
    try:
        ZoneInfo(v)
    except Exception as e:
        raise ValueError("unknown time zone (e.g. Europe/Istanbul)") from e
    return v


class SecuritySettings(BaseModel):
    session_idle_minutes: int = Field(default=30, ge=5, le=24 * 60)
    session_absolute_hours: int = Field(default=12, ge=1, le=24 * 30)


class SsoSettings(BaseModel):
    """Single sign-on for the admin UI with an OpenID Connect provider (e.g. Authentik): authorization code flow
    with PKCE. Only the people listed here may log in, as the admin."""
    enabled: bool = False
    label: str = Field(default="Authentik", max_length=40)      # "Sign in with <label>"
    issuer: str = ""                  # e.g. https://auth.example.com/application/o/telerouter/
    client_id: str = Field(default="", max_length=200)
    client_secret: str = Field(default="", max_length=400)
    scopes: str = Field(default="openid profile email", max_length=200)
    allowed_users: list[str] = Field(default_factory=list)      # user names or e-mail addresses
    allowed_groups: list[str] = Field(default_factory=list)
    auto_redirect: bool = False       # the login page goes straight to the provider

    @field_validator("issuer")
    @classmethod
    def _issuer(cls, v: str) -> str:
        v = v.strip()
        if v and not re.match(r"^https://[A-Za-z0-9.\-\[\]:]+(/[A-Za-z0-9._~/%-]*)?$", v):
            raise ValueError("must be an https:// URL (the provider's issuer, no query)")
        return v

    @field_validator("label")
    @classmethod
    def _label(cls, v: str) -> str:
        return _name(v) if v.strip() else "single sign-on"

    @field_validator("allowed_users", "allowed_groups")
    @classmethod
    def _names(cls, v: list[str]) -> list[str]:
        out = [" ".join(x.split()) for x in v if x.strip()]
        if any(len(x) > 120 or not NAME_RE.match(x) for x in out):
            raise ValueError("names of 1-120 characters")
        return out[:50]

    @field_validator("scopes")
    @classmethod
    def _scopes(cls, v: str) -> str:
        parts = v.split()
        if "openid" not in parts:
            parts.insert(0, "openid")
        if any(not re.match(r"^[A-Za-z0-9_:.-]{1,60}$", p) for p in parts):
            raise ValueError("space-separated scope names")
        return " ".join(parts)

    @model_validator(mode="after")
    def _complete(self):
        if self.enabled:
            if not self.issuer or not self.client_id:
                raise ValueError("single sign-on needs the issuer and the client ID")
            if not self.allowed_users and not self.allowed_groups:
                raise ValueError("list at least one allowed user or group")
        return self


GMAIL_ACCESS = ("full", "compose", "read")      # what telerouter asks Google for when an account is connected


class GmailAccount(BaseModel):
    """A Gmail mailbox, connected with Google's OAuth consent or with an app password; agents reach it through
    telerouter's MCP tools. The refresh token / app password is write-only (SECRET_FIELDS), never leaves telerouter."""
    id: str = Field(default_factory=new_id)
    email: str
    name: str = ""                    # optional label ("work", "home"), told to agents
    # "oauth" = Google sign-in with the owner's OAuth client (Gmail REST API); "app_password" = IMAP + SMTP with a
    # Google app password (gmail_imap.py), no Google Cloud project needed
    kind: Literal["oauth", "app_password"] = "oauth"
    access: Literal["full", "compose", "read"] = "full"
    scopes: list[str] = Field(default_factory=list)      # what Google granted (oauth) / what the admin allowed (app pw)
    refresh_token: str = ""
    app_password: str = ""
    added: float = Field(default_factory=time.time)
    last_used: float = 0.0
    error: str = ""                   # set when Google refuses the stored sign-in ("reconnect")

    @field_validator("name")
    @classmethod
    def _n(cls, v: str) -> str:
        v = " ".join(v.split())
        if v and not NAME_RE.match(v):
            raise ValueError("1-64 characters, no control characters or < >")
        return v

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        v = v.strip().lower()
        if not re.match(r"^[^@\s<>\x00-\x1f]{1,64}@[A-Za-z0-9.-]{1,253}$", v):
            raise ValueError("not an e-mail address")
        return v


class ClassroomAccount(BaseModel):
    """A Google Classroom account (usually a student's school account), connected with Google's OAuth consent using
    the same Google OAuth client as Gmail's sign-in, or through the built-in browser; read-only. The refresh token is
    write-only (SECRET_FIELDS)."""
    id: str = Field(default_factory=new_id)
    email: str
    name: str = ""                    # optional label ("school"), told to agents
    # "oauth" = Google sign-in with the owner's OAuth client (Classroom REST API); "browser" = the built-in Chromium
    # (browser.py, telerouter-browser container) the owner signed in to: pages read as text, no Google Cloud project
    kind: Literal["oauth", "browser"] = "oauth"
    scopes: list[str] = Field(default_factory=list)      # what Google granted
    refresh_token: str = ""
    added: float = Field(default_factory=time.time)
    last_used: float = 0.0
    error: str = ""                   # set when Google refuses the stored sign-in ("reconnect")

    _n = field_validator("name")(GmailAccount._n.__func__)
    _email = field_validator("email")(GmailAccount._email.__func__)


class ClassroomSettings(BaseModel):
    """Connected Classroom accounts. The OAuth client (ID, secret, redirect URI) is GmailSettings'."""
    accounts: list[ClassroomAccount] = Field(default_factory=list, max_length=20)


class GmailSettings(BaseModel):
    """The owner's own Google OAuth client (Google Cloud console, type "Web application") and the accounts."""
    client_id: str = Field(default="", max_length=200)
    client_secret: str = Field(default="", max_length=200)
    redirect_uri: str = ""            # "" = this page's address + /api/gmail/callback
    accounts: list[GmailAccount] = Field(default_factory=list, max_length=20)

    @field_validator("client_id")
    @classmethod
    def _cid(cls, v: str) -> str:
        v = v.strip()
        if v and not re.match(r"^[A-Za-z0-9._-]{1,180}\.apps\.googleusercontent\.com$", v):
            raise ValueError("a Google client ID ends in .apps.googleusercontent.com")
        return v

    @field_validator("client_secret")
    @classmethod
    def _secret(cls, v: str) -> str:
        v = v.strip()
        if v and not re.match(r"^[A-Za-z0-9_-]{8,120}$", v):
            raise ValueError("that does not look like a Google client secret")
        return v

    @field_validator("redirect_uri")
    @classmethod
    def _redirect(cls, v: str) -> str:
        v = v.strip()
        if v and not re.match(r"^(https://[A-Za-z0-9.\-\[\]:]+|http://(127\.0\.0\.1|localhost)(:\d{1,5})?)"
                              r"(/[A-Za-z0-9._~/%-]*)?$", v):
            raise ValueError("an https:// address (or http://127.0.0.1... for the copy-the-address way), no query")
        return v


BOT_TOKEN_RE = re.compile(r"^\d{5,15}:[A-Za-z0-9_-]{30,60}$")


class TelegramChat(BaseModel):
    """A private chat that may talk to the bot (added by pairing: `/start <code>`)."""
    id: int
    name: str = ""
    added: float = Field(default_factory=time.time)

    @field_validator("name")
    @classmethod
    def _n(cls, v: str) -> str:
        return " ".join(v.split())[:64]


class TelegramBot(BaseModel):
    """A Telegram bot the owner made with @BotFather. Only paired chats are answered, everyone else is ignored."""
    id: str = Field(default_factory=new_id)
    name: str = "Telegram bot"
    token: str = ""                   # write-only (SECRET_FIELDS)
    enabled: bool = True
    allowed_chats: list[TelegramChat] = Field(default_factory=list, max_length=20)

    @field_validator("name")
    @classmethod
    def check_name(cls, v: str) -> str:
        return _name(v)

    @field_validator("token")
    @classmethod
    def _token(cls, v: str) -> str:
        v = v.strip()
        if v and not BOT_TOKEN_RE.match(v):
            raise ValueError("that is not a Telegram bot token (it looks like 123456789:AA...)")
        return v


# -- smart display screens (0.23) -------------------------------------------------------------------------------
# A screen is a speaker device whose client serves the smart display page (client 0.12, hello "display": true).
# Its home screen is a layout of a clock and sections (website / VNC viewer / a scheduled task's last summary),
# positioned in percent of the screen so it fits any resolution. The client renders it; telerouter only stores it.
FONTS = {
    "system": 'system-ui, -apple-system, "Segoe UI", sans-serif',
    "inter": '"Inter", "Helvetica Neue", Arial, sans-serif',
    "serif": 'Georgia, "DejaVu Serif", "Times New Roman", serif',
    "mono": '"DejaVu Sans Mono", "SF Mono", Menlo, Consolas, monospace',
    "rounded": '"Nunito", "Varela Round", "Arial Rounded MT Bold", system-ui, sans-serif',
    "condensed": '"Roboto Condensed", "Arial Narrow", "DejaVu Sans Condensed", sans-serif',
    "custom": "",
}
FONT_NAME_RE = re.compile(r"^[A-Za-z0-9 _.-]{0,40}$")
COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
URL_RE = re.compile(r"^https?://[^\s<>\"'`\\]{1,2000}$")
RTSP_RE = re.compile(r"^rtsps?://[A-Za-z0-9.\-\[\]:]{1,300}(/[^\s<>\"'`\\@]{0,1000})?$")


def _color(v: str) -> str:
    if not COLOR_RE.match(v):
        raise ValueError("a colour like #1a2b3c")
    return v.lower()


class ScreenClock(BaseModel):
    show: bool = True
    x: float = Field(default=50.0, ge=0, le=100)        # centre of the clock, % of the screen
    y: float = Field(default=45.0, ge=0, le=100)
    size: float = Field(default=22.0, ge=2, le=60)       # height of the time, % of the screen height
    font: str = "system"
    font_name: str = ""                                  # font: "custom" = a font installed on the screen's machine
    weight: int = Field(default=200, ge=100, le=900)
    color: str = "#e8eef8"
    seconds: bool = False
    hour12: bool = False
    date: bool = True

    @field_validator("color")
    @classmethod
    def _color_ok(cls, v: str) -> str:
        return _color(v)

    @field_validator("font")
    @classmethod
    def _font(cls, v: str) -> str:
        if v not in FONTS:
            raise ValueError("unknown font")
        return v

    @field_validator("font_name")
    @classmethod
    def _font_name(cls, v: str) -> str:
        v = " ".join(v.split())
        if not FONT_NAME_RE.match(v):
            raise ValueError("a font name: letters, digits, spaces, _ . - (up to 40)")
        return v


class ScreenPanel(BaseModel):
    """One section of the home screen."""
    id: str = Field(default_factory=new_id)
    kind: Literal["web", "vnc", "rtsp", "task", "calendar", "usage"] = "web"
    title: str = ""                                      # shown above the section ("" = none)
    x: float = Field(default=5.0, ge=0, le=100)          # top-left corner and size, % of the screen
    y: float = Field(default=5.0, ge=0, le=100)
    w: float = Field(default=40.0, ge=3, le=100)
    h: float = Field(default=40.0, ge=3, le=100)
    font_size: float = Field(default=2.4, ge=0.8, le=10)  # text sections: % of the screen height
    # web: a page in a frame (the site must allow being framed)
    url: str = ""
    refresh_minutes: int = Field(default=0, ge=0, le=24 * 60)   # 0 = never reload
    zoom: int = Field(default=100, ge=25, le=400)
    # vnc: a view-only VNC (RFB) viewer that the speaker client runs itself (e.g. a camera's or NVR's screen)
    host: str = ""
    port: int = Field(default=5900, ge=1, le=65535)
    password: str = ""                                   # secret: write-only in the API, sent only to the client
    fps: float = Field(default=2.0, ge=0.2, le=10)
    fit: Literal["contain", "cover", "fill"] = "contain"   # vnc + rtsp
    # rtsp: a camera stream the speaker client reads with ffmpeg (credentials kept apart from the address)
    rtsp_url: str = ""
    username: str = ""
    # task: the last summary of a scheduled task
    task_id: str = ""
    # calendar: the agenda of a Calendula server connected under MCP access -> External MCP servers (screens.py)
    mcp_server: str = ""                                 # ExternalMcpServer.id
    days: int = Field(default=7, ge=1, le=31)            # today and the days after it
    show_todo: bool = True                               # also list open tasks that are not on a day yet
    view: Literal["agenda", "month"] = "agenda"          # a day list, or the month grid (Calendula's month view)
    # usage: what is left of the Claude Code / Codex limits and what was used (usage.py)
    usage_show: Literal["both", "limits", "history"] = "both"
    usage_days: Literal[1, 7, 30, 90] = 7
    usage_metric: Literal["cost", "tokens"] = "cost"     # what the chart draws

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not re.match(r"^[A-Za-z0-9_-]{1,32}$", v):
            raise ValueError("letters, digits, _ -")
        return v

    @field_validator("title")
    @classmethod
    def _title(cls, v: str) -> str:
        v = " ".join(v.split())
        if v and not NAME_RE.match(v):
            raise ValueError("1-64 characters, no control characters or < >")
        return v

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        v = v.strip()
        if v and not URL_RE.match(v):
            raise ValueError("an http:// or https:// address")
        return v

    @model_validator(mode="before")
    @classmethod
    def _split_rtsp(cls, data):
        """rtsp://user:password@host/path pasted whole: keep the user and password apart (password = a secret)."""
        if isinstance(data, dict) and isinstance(data.get("rtsp_url"), str):
            from urllib.parse import unquote, urlsplit
            url = data["rtsp_url"].strip()
            try:
                u = urlsplit(url)
            except ValueError:
                return data
            if u.scheme in ("rtsp", "rtsps") and "@" in u.netloc:
                cred, _, hostport = u.netloc.rpartition("@")
                user, sep, pw = cred.partition(":")
                data = {**data, "rtsp_url": f"{u.scheme}://{hostport}{u.path}" + (f"?{u.query}" if u.query else ""),
                        "username": unquote(user)}
                if sep:
                    data["password"] = unquote(pw)
        return data

    @field_validator("rtsp_url")
    @classmethod
    def _rtsp(cls, v: str) -> str:
        v = v.strip()
        if v and not RTSP_RE.match(v):
            raise ValueError("an rtsp:// address (host, port, path)")
        return v

    @field_validator("username")
    @classmethod
    def _user(cls, v: str) -> str:
        if len(v) > 128 or any(ord(ch) < 32 for ch in v):
            raise ValueError("up to 128 characters")
        return v

    @field_validator("host")
    @classmethod
    def _host(cls, v: str) -> str:
        v = v.strip()
        if v and not HOST_RE.match(v):
            raise ValueError("a host name or IP address")
        return v

    @model_validator(mode="after")
    def _kind(self):
        if self.kind == "web" and not self.url:
            raise ValueError("a website section needs its address")
        if self.kind == "vnc" and not self.host:
            raise ValueError("a VNC section needs the VNC server's address")
        if self.kind == "rtsp" and not self.rtsp_url:
            raise ValueError("a camera section needs the camera's rtsp:// address")
        if self.kind == "task" and not self.task_id:
            raise ValueError("pick the scheduled task to show")
        if self.kind == "calendar" and not self.mcp_server:
            raise ValueError("pick the calendar server to show")
        self.w = min(self.w, 100 - self.x) if self.x + self.w > 100 else self.w
        self.h = min(self.h, 100 - self.y) if self.y + self.h > 100 else self.h
        return self


class Screen(BaseModel):
    """Settings and home screen of one smart display (keyed by its device = `Client.id`)."""
    client_id: str
    background: str = "#05080f"
    accent: str = "#5aa2ff"
    header: bool = True                                  # device name + connection dot in the corner
    conversation: bool = True                            # show what is heard / answered during a turn
    idle_after_s: int = Field(default=45, ge=5, le=3600)  # back to the home screen this long after the answer
    t3_threads: bool = False                             # list the T3 Code threads that are working (t3threads.py)
    clock: ScreenClock = Field(default_factory=ScreenClock)
    panels: list[ScreenPanel] = Field(default_factory=list, max_length=12)
    # what the page last reported (for the editor's aspect ratio); not settings
    width: int = 0
    height: int = 0

    @field_validator("background", "accent")
    @classmethod
    def _colors_ok(cls, v: str) -> str:
        return _color(v)

    @field_validator("panels")
    @classmethod
    def _ids(cls, v: list[ScreenPanel]) -> list[ScreenPanel]:
        if len({p.id for p in v}) != len(v):
            raise ValueError("section ids must be unique")
        return v


class UsagePrice(BaseModel):
    """The owner's own price of a model, USD per million tokens (None: the input price)."""
    input: float = Field(ge=0, le=100_000, allow_inf_nan=False)
    output: float = Field(ge=0, le=100_000, allow_inf_nan=False)
    cache_read: float | None = Field(default=None, ge=0, le=100_000, allow_inf_nan=False)
    cache_write: float | None = Field(default=None, ge=0, le=100_000, allow_inf_nan=False)


UsageModel = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120,
                                              pattern=r"^[^\x00-\x1f<>]+$")]


class UsagePrices(BaseModel):
    prices: dict[UsageModel, UsagePrice] = Field(default_factory=dict, max_length=200)
    aliases: dict[UsageModel, UsageModel] = Field(default_factory=dict, max_length=200)   # counted as another model

    @model_validator(mode="after")
    def _one_step(self):
        for model, target in self.aliases.items():
            if target in self.aliases:
                raise ValueError(f"{model} maps to {target}, which is mapped itself")
            if model in self.prices:
                raise ValueError(f"{model} has a price and a mapping; keep one")
        return self


class NoWasteRule(BaseModel):
    """When the no waste tasks of one subscription run (nowaste.py)."""
    enabled: bool = False
    keep: int = Field(default=20, ge=0, le=95)                 # % of the week to leave (end goal)
    day_keep: dict[int, int] = Field(default_factory=dict)     # optional weekday (0 = Mon .. 6 = Sun) -> min % left
    day: int = Field(default=5, ge=0, le=6)                    # 0 = Monday
    time: str = "00:00"
    every_minutes: int = Field(default=60, ge=15, le=24 * 60)
    count: int = Field(default=1, ge=1, le=5)                  # tasks started per round
    concurrent: int = Field(default=1, ge=1, le=10)            # tasks running at the same time, continuous ones included
    model: str = ""                                            # optional default model for tasks in this queue
    panic: bool = True                                         # ramp parallelism & duplicate persistent new_session tasks when behind goal
    panic_max: int = Field(default=5, ge=1, le=10)             # ceiling on parallel sessions during panic mode
    session_keep: int = Field(default=10, ge=0, le=95)         # % of the 5-hour session to leave outside sleep burn hours
    session_burn: bool = False                                 # allow burning session down to 0% during sleep window
    session_burn_start: str = "23:00"                          # HH:MM (24 h) in NoWasteSettings.timezone
    session_burn_end: str = "07:00"                            # HH:MM (24 h) in NoWasteSettings.timezone

    @field_validator("model")
    @classmethod
    def _model(cls, v: str) -> str:
        v = v.strip()
        if not MODEL_RE.match(v) or v.startswith("-"):
            raise ValueError("invalid model name")
        return v

    @model_validator(mode="before")
    @classmethod
    def _old_count(cls, data):
        if isinstance(data, dict):
            # before 0.49 `count` was also the most at once: keep that for rules saved without `concurrent`
            if "count" in data and "concurrent" not in data:
                data = {**data, "concurrent": data["count"]}
            # before 0.56 rules had no `panic`: don't silently turn on unattended parallel runs for already-enabled rules
            if data.get("enabled") and "panic" not in data and ("keep" in data or "day" in data):
                data = {**data, "panic": False}
        return data

    @field_validator("day_keep", mode="before")
    @classmethod
    def _day_keep_raw(cls, v):
        if v is None:
            return {}
        if not isinstance(v, dict):
            raise ValueError("per-day limits must be a mapping of weekday to percent")
        out: dict[int, int] = {}
        seen: set[int] = set()
        for k, val in v.items():
            if isinstance(k, bool) or not (
                (isinstance(k, int) and 0 <= k <= 6)
                or (isinstance(k, str) and len(k) == 1 and "0" <= k <= "6")
            ):
                raise ValueError("weekdays must be 0 (Monday) to 6 (Sunday)")
            day = int(k)
            if day in seen:
                raise ValueError("duplicate weekday in per-day limits")
            seen.add(day)
            if val is None or val == "":
                continue
            if isinstance(val, bool):
                raise ValueError("per-day limits must be whole percentages (0-100)")
            if isinstance(val, float) and not val.is_integer():
                raise ValueError("per-day limits must be whole percentages (0-100)")
            try:
                pct = int(val)
            except (TypeError, ValueError) as e:
                raise ValueError("per-day limits must be whole percentages (0-100)") from e
            if not 0 <= pct <= 100:
                raise ValueError("per-day limits must be between 0 and 100")
            out[day] = pct
        return dict(sorted(out.items()))

    @model_validator(mode="after")
    def _day_keep_floor(self):
        days = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
        for d, pct in self.day_keep.items():
            if pct < self.keep:
                raise ValueError(f"{days[d]} keep ({pct}%) cannot be lower than the end goal ({self.keep}%)")
        return self

    @field_validator("time", "session_burn_start", "session_burn_end")
    @classmethod
    def _time(cls, v: str) -> str:
        if not HHMM_RE.match(v.strip()):
            raise ValueError("a time as HH:MM (24 h)")
        return v.strip()


class NoWasteSettings(BaseModel):
    timezone: str = Field(default_factory=lambda: os.environ.get("TZ") or "UTC")
    claude: NoWasteRule = Field(default_factory=NoWasteRule)
    codex: NoWasteRule = Field(default_factory=NoWasteRule)
    antigravity: NoWasteRule = Field(default_factory=NoWasteRule)
    antigravity_3p: NoWasteRule = Field(default_factory=NoWasteRule)

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        return _check_tz(v)

    @model_validator(mode="after")
    def _ag_models(self):
        if self.antigravity.model:
            name = self.antigravity.model.lower().rsplit("/", 1)[-1]
            if not name.startswith("gemini"):
                raise ValueError("Antigravity default model must be a Gemini model")
        if self.antigravity_3p.model:
            name = self.antigravity_3p.model.lower().rsplit("/", 1)[-1]
            if not name.startswith(("claude", "gpt")):
                raise ValueError("Antigravity 3P default model must be a Claude or GPT model")
        return self


class UsageSettings(UsagePrices):
    """Usage page (0.43): token history and subscription limits of Claude Code, Codex and Antigravity on the machines."""
    enabled: bool = False
    antigravity_gemini_only: bool = False
    no_waste: NoWasteSettings = Field(default_factory=NoWasteSettings)


class VoiceAgent(BaseModel):
    agent_id: str = ""
    model: str = ""
    effort: Literal["", "low", "medium", "high", "xhigh", "max"] = ""
    context_limit_k: int | None = Field(default=None, ge=0, le=2000)

    @field_validator("model")
    @classmethod
    def valid_model(cls, v: str) -> str:
        if not MODEL_RE.fullmatch(v) or v.startswith("-"):
            raise ValueError("invalid model name")
        return v


class Config(BaseModel):
    version: int = 1
    admin: Admin | None = None
    pbx: Pbx = Field(default_factory=Pbx)
    integrations: list[Integration] = Field(default_factory=list)
    machines: list[Machine] = Field(default_factory=list)
    contacts: list[Contact] = Field(default_factory=list)
    clients: list[Client] = Field(default_factory=list)          # speaker devices (enrolled clients)
    casts: list[CastDevice] = Field(default_factory=list)        # Google Cast speakers (outputs)
    speakers: list[Speaker] = Field(default_factory=list)        # virtual speakers built from devices
    enrollments: list[Enrollment] = Field(default_factory=list)
    agents: list[Agent] = Field(default_factory=list)
    default_agent_id: str = ""
    voice_agent: VoiceAgent = Field(default_factory=VoiceAgent)
    mcp_tokens: list[McpToken] = Field(default_factory=list)
    voice: VoiceSettings = Field(default_factory=VoiceSettings)
    calls: CallSettings = Field(default_factory=CallSettings)
    security: SecuritySettings = Field(default_factory=SecuritySettings)
    quiet: QuietHours = Field(default_factory=QuietHours)
    sso: SsoSettings = Field(default_factory=SsoSettings)
    tasks: list[ScheduledTask] = Field(default_factory=list)
    telegram_bots: list[TelegramBot] = Field(default_factory=list, max_length=5)
    external_mcp: list[ExternalMcpServer] = Field(default_factory=list, max_length=20)   # MCP gateway
    gmail: GmailSettings = Field(default_factory=GmailSettings)
    classroom: ClassroomSettings = Field(default_factory=ClassroomSettings)   # Google Classroom (0.27)
    screens: list[Screen] = Field(default_factory=list, max_length=50)   # smart displays (0.23)
    usage: UsageSettings = Field(default_factory=UsageSettings)
    # Contact user of telerouter's direct SIP address (wa2sip rings sip:<this>@telerouter:5080)
    inbound_secret: str = Field(default_factory=lambda: "in-" + secrets.token_urlsafe(18).replace("-", "x").replace("_", "y"))
