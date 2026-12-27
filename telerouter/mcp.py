"""telerouter as an MCP server: Streamable HTTP transport, JSON responses, tools only, stateless.

Served at POST /mcp on the HTTPS port (any MCP client with a token) and on the loopback listener that
the SSH reverse tunnels of telerouter's own agents reach. Every request needs `Authorization: Bearer
trm_...`; the token's scopes and contact/speaker lists limit what its tools see and do.
"""

from __future__ import annotations

import asyncio
import base64
import difflib
import hmac
import json
import re
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import __version__
from .approval import Approvals, answer as approval_answer, spoken_number
from .classroom import CLASSROOM_INSTRUCTIONS, DRAFT_INSTRUCTIONS
from .gmail import EMAIL_INSTRUCTIONS
from .memory import MemError, Who
from .models import Contact, McpToken
from .router.calls import CallError
from .voice import languages
from .security import bearer, token_matches

if TYPE_CHECKING:
    from .engine import Engine

log = logging.getLogger("telerouter.mcp")

PROTOCOL_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
# One request. Tool arguments can carry a whole file as base64 (e.g. a homework PDF of up to 20 MB for an external
# MCP server), so allow ~27 MB of base64 plus JSON. Checked after authentication, before parsing.
MAX_BODY = 32 * 1024 * 1024


def _utc(ts: float) -> str | None:
    """A stored timestamp as an agent-readable UTC string; None when it was never set."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) if ts else None


def _ago(ts: float) -> str:
    """How long ago a timestamp was, in words ("3 min ago"), for a message read out loud."""
    if not ts:
        return "a while ago"
    d = max(0, int(time.time() - ts))
    if d < 90:
        return f"{d} s ago"
    if d < 5400:
        return f"{round(d / 60)} min ago"
    return f"{round(d / 3600)} h ago"

INSTRUCTIONS = (
    "telerouter routes voice: speakers in the home, phone extensions on a PBX, WhatsApp contacts (wa2sip) and "
    "cameras (cam2sip). Contacts have a referred name (e.g. 'dad'); use list_contacts to find them. "
    "connect_call links a contact to a speaker (or to the phone caller who asked you); when the person asked "
    "from their phone app it rings their own extension first and bridges the call to them when they answer. "
    "phone_message and "
    "start_voice_call/say/listen/hang_up let you talk on the phone yourself; phone_message with sender and "
    "language also passes on a message from the owner to a friend (e.g. on WhatsApp) in that friend's language. "
    "announce/ask_speaker use a speaker. "
    "send_message writes a text message to the owner's Telegram. "
    "Only call people the user asked you to call. Calling someone other than the owner needs the owner's yes: the "
    "call tool then fails with the question to ask ('Calling X (number)... Do you approve?') and an approval id; ask "
    "it, wait for their answer, and only after a yes repeat the call with approval=<id>.")

MEMORY_INSTRUCTIONS = (
    "Shared memory: the owner runs several agents (Claude Code, Hermes, ...) on the same servers and repos, and "
    "they don't see each other's conversations. telerouter's memory tools are how you stay in step. "
    "BEFORE you change a server, container, service or repo: read_agent_messages, list_peer_agents (who is "
    "working on what right now) and the notes in its folder (search_notes / list_folder). Folder layout: "
    "servers/<physical host>/<lxc or vm>/<service>, repos/<repo name>; create a missing folder the same way. "
    "WHILE you work on it: set_status to what you are doing; if another agent's status or a message says it works "
    "on the same thing, send_agent_message it and agree before touching it. AFTER a change: append_note to a note "
    "named 'changelog' in that folder (what you changed, why, how to undo it) and keep an 'architecture' note "
    "current (write_note with the version you read); then clear your status. Reply to a message with reply_to. "
    "Never put passwords, tokens or private keys in notes or messages: say where the secret lives instead.")


class ToolError(Exception):
    pass


@dataclass
class Tool:
    name: str
    scope: str
    description: str
    schema: dict
    fn: Callable[..., Awaitable[Any]]


def _obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or [], "additionalProperties": False}


S = {"type": "string"}
APPROVAL = {"type": "string", "maxLength": 16,
            "description": "the approval id telerouter gave when it asked for the owner's OK to call this contact; "
                           "pass it only after the owner said yes to that question"}
KIND_WORDS = {"pbx": "extension phone desk", "whatsapp": "whatsapp wa mobile", "camera": "camera cameras cam intercom door",
              "tmux": "tmux session terminal project agent claude code"}


class McpServer:
    def __init__(self, engine: "Engine"):
        self.engine = engine
        self.tools: dict[str, Tool] = {}
        self.approvals = Approvals()
        self._define()

    # -- auth / context -------------------------------------------------------------------------------
    def authenticate(self, request: Request) -> McpToken | None:
        tok = bearer(request.headers)
        if not tok.startswith("trm_"):
            return None
        for t in self.engine.store.config.mcp_tokens:
            if token_matches(tok, t.token_hash):
                if time.time() - t.last_used > 60:
                    t.last_used = time.time()
                    self.engine.store.save()
                return t
        return None

    def _contacts(self, tok: McpToken) -> list[Contact]:
        return [c for c in self.engine.store.config.contacts
                if c.enabled and not c.missing and tok.allows_contact(c.id)]

    def _needs_approval(self, c: Contact) -> bool:
        cfg = self.engine.store.config.calls
        if not cfg.confirm_calls or c.kind not in ("pbx", "whatsapp", "phone"):
            return False
        if cfg.ring_first_contact and c.id == cfg.ring_first_contact:      # the owner's own phone
            return False
        return not (c.kind == "pbx" and c.number.strip().startswith("*"))  # PBX feature codes (echo test)

    def _owner_said(self, tok: McpToken, since: float) -> str:
        """The owner's answer in the turn the agent works on now: 'yes', 'no' or '' (no answer yet)."""
        rt = self.engine.agents.get(tok.agent_id) if tok.agent_id else None
        if rt is None:
            return "yes"          # a client the person uses directly: nothing telerouter can check (documented)
        p = rt.pending
        if p is None or p.started <= since or p.source.kind == "schedule":
            return ""
        if p.source.kind == "phone":                 # only the owner's own phone, not another caller
            me = self.engine.store.config.calls.ring_first_contact
            call = self.engine.calls.get(p.source.call_id) if p.source.call_id else None
            if me and (not call or not call.contact or call.contact.id != me):
                return ""
        return approval_answer(p.text)

    def _approval_gate(self, tok: McpToken, c: Contact, approval: str, tool: str) -> None:
        """Nothing rings for someone other than the owner until the owner said yes to 'Calling X (number)?'."""
        if not self._needs_approval(c):
            return
        if approval:
            a = self.approvals.get(approval.strip(), tok.id, c.id)
            if a is None:
                raise ToolError(f"approval '{approval}' is unknown or expired for {c.label}; call {tool} again "
                                "without approval to ask the owner again")
            said = a.answer or self._owner_said(tok, a.created)       # a tap on a smart screen counts first
            if said == "yes":
                self.approvals.drop(a.id)
                self._hide_approval(a.id)
                log.info("call to %s approved by the owner (%s)", c.label, tool)
                return
            if said == "no":
                self.approvals.drop(a.id)
                self._hide_approval(a.id)
                raise ToolError(f"the owner said no: do not call {c.label}")
            raise ToolError(f"no yes from the owner yet. Ask them: \"{a.question}\" and wait for their answer "
                            f"(a new message from them); call {tool} with approval='{a.id}' only after they say yes")
        number = spoken_number(c)
        how = {"whatsapp": "on WhatsApp", "phone": "from your phone"}.get(c.kind, "on the phone")
        if c.kind == "phone" and c.number_type:
            how = f"({c.number_type}) {how}"
        question = f"Calling {c.label} ({number}) {how}. Do you approve?" if number else \
            f"Calling {c.label} {how}. Do you approve?"
        a, replaced = self.approvals.new(tok.id, c.id, question, c.label)
        for old in replaced:
            self._hide_approval(old)
        self._show_approval(a)
        raise ToolError(f"approval needed, nothing was dialled. Ask the owner exactly this (say the number digit by "
                        f"digit when speaking): \"{question}\" Then end your turn and wait. Only if they answer yes, "
                        f"call {tool} again with the same arguments plus approval='{a.id}'. If they say no, don't call.")

    # -- the question on smart screens (Yes / No) ----------------------------------------------------------
    def _displays(self):
        return [c for c in self.engine.clients.values() if getattr(c, "display", False) or
                (getattr(c, "agent_events", False) and c.client.agent_approvals)]

    def _send_displays(self, msg: dict) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        for conn in self._displays():
            loop.create_task(conn.send_json(msg))

    def _show_approval(self, a) -> None:
        self._send_displays(a.display_msg())

    def _hide_approval(self, aid: str) -> None:
        self._send_displays({"type": "approval_done", "id": aid})

    async def show_open_approvals(self, conn) -> None:
        """A display connected: show the questions still waiting for an answer."""
        for a in self.approvals.open():
            await conn.send_json(a.display_msg())

    def screen_answer(self, client_id: str, obj: dict) -> bool:
        """The owner tapped Yes/No on a smart screen (message from that display's own authenticated connection)."""
        aid, token, ans = str(obj.get("id") or "")[:16], str(obj.get("token") or "")[:64], obj.get("answer")
        a = self.approvals.by_id(aid)
        if a is None or a.answer or ans not in ("yes", "no") or not token or \
                not hmac.compare_digest(a.screen_token.encode(), token.encode()):
            return False
        a.answer = ans
        self._hide_approval(a.id)
        e = self.engine
        log.info("call to %s %s on a smart screen", a.label, "approved" if ans == "yes" else "refused")
        tok = next((t for t in e.store.config.mcp_tokens if t.id == a.token_id), None)
        agent_id = tok.agent_id if tok else ""
        if not agent_id:
            return True                  # a client used directly: its retry with the id is decided by a.answer
        text = f"Yes, call {a.label}." if ans == "yes" else f"No, don't call {a.label}."
        fed = next((s for s in e.store.config.speakers if s.mic == client_id), None)
        agent = e.store.agent_for_speaker(fed) if fed else None
        vs = e.speaker_for_mic(client_id)
        if vs is not None and agent is not None and agent.id == agent_id and e.voice.utterance(vs, text):
            return True                  # the owner's words on that screen's speaker; the answer is spoken there
        rt = e.agents.get(agent_id)
        conn = e.clients.get(client_id)
        if rt is None:
            return True

        async def tell():
            from .agents.runtime import Source
            name = conn.name if conn else "smart"
            try:
                reply = await rt.ask(f"{text} (the owner tapped it on the {name} screen)",
                                     Source("message", f"tap on the {name} screen"))
            except Exception as ex:      # noqa: BLE001 - the answer is stored; the agent sees it on its retry
                log.warning("could not tell the agent about the screen answer: %s", ex)
                return
            if conn and reply:
                conn.send_text("assistant", reply)
        asyncio.get_running_loop().create_task(tell())
        return True

    @staticmethod
    def _language(ref: str) -> str:
        try:
            return languages.normalize(ref)
        except languages.UnknownLanguage as ex:
            raise ToolError(str(ex)) from None

    def _find_contact(self, tok: McpToken, ref: str) -> Contact:
        return self._match(ref, self._contacts(tok), "list_contacts")

    @staticmethod
    def _match(ref: str, cs: list, lister: str):
        ref_l = " ".join(ref.lower().split())
        for pred in (lambda c: c.id == ref,
                     lambda c: c.label.lower() == ref_l,
                     lambda c: c.alias.lower() == ref_l or c.name.lower() == ref_l,
                     lambda c: c.number and c.number.lstrip("+") == ref_l.lstrip("+"),
                     lambda c: ref_l in c.label.lower() or ref_l in c.name.lower()):
            hits = [c for c in cs if pred(c)]
            if len(hits) == 1:
                return hits[0]
            if len(hits) > 1:
                raise ToolError(f"'{ref}' matches several contacts: " + ", ".join(f"{c.name if c.kind == 'phone' else c.label} ({c.id})" for c in hits)
                                + ". Use the id.")
        best = fuzzy_pick(ref, cs)
        if best is not None:
            return best
        raise ToolError(f"no contact '{ref}' (see {lister})")

    def _asking_phone(self, tok: McpToken):
        """The phone the owner is talking from right now, if it can make calls itself; its contacts are only for that."""
        src = self._source(tok)
        vs = self.engine.speakers.get(src.speaker_id) if src and src.kind == "speaker" and src.speaker_id else None
        dev = getattr(vs, "mic_dev", None)
        if dev is None or getattr(dev, "phone_contacts", None) is None:
            raise ToolError("the phone's own contacts can only be used while the owner is talking from the phone app "
                            "(0.6 or newer); for this request use list_contacts and connect_call")
        if not tok.allows_client(vs.id):
            raise ToolError("this token may not use that speaker")
        return dev

    def _find_speaker(self, tok: McpToken, ref: str):
        e = self.engine
        cands = [c for c in e.store.config.speakers if c.visible_to_agents and tok.allows_client(c.id)]
        c = pick_speaker(ref, cands)
        if c is None:
            raise ToolError(f"no speaker '{ref}' (see list_speakers)")
        conn = e.speakers.get(c.id)
        if not conn:
            dev = e.store.client(c.mic) if c.mic else None
            if dev is not None and dev.assistant_open is False:
                raise ToolError(f"speaker '{c.name}' is offline (its app's voice assistant was closed "
                                f"{_ago(dev.assistant_changed)}) - call the person with phone_message instead")
            raise ToolError(f"speaker '{c.name}' is offline")
        return conn

    def _source(self, tok: McpToken):
        """The person's request the agent works on now; None when it acts on its own (or on a scheduled task)."""
        rt = self.engine.agents.get(tok.agent_id) if tok.agent_id else None
        src = rt.current_source if rt else None
        return None if src is None or src.kind == "schedule" else src

    # -- tools ------------------------------------------------------------------------------------------
    def _define(self) -> None:
        def tool(name, scope, desc, schema):
            def deco(fn):
                self.tools[name] = Tool(name, scope, desc, schema, fn)
                return fn
            return deco

        @tool("list_contacts", "contacts",
              "List the people/places you may call: referred name, kind (pbx = phone extension, whatsapp, camera), "
              "notes. Filter by kind and/or text (matches names, notes and the kind).",
              _obj({"query": {**S, "description": "optional filter text"},
                    "kind": {"type": "string", "enum": ["pbx", "whatsapp", "camera", "tmux"]}}))
        async def list_contacts(tok, query: str = "", kind: str = ""):
            q = query.lower().strip()
            out = []
            for c in self._contacts(tok):
                if kind and c.kind != kind:
                    continue
                hay = " ".join((c.label, c.name, c.description, c.kind, KIND_WORDS.get(c.kind, ""))).lower()
                if q and not all(w in hay for w in q.split()):
                    continue
                out.append({"id": c.id, "name": c.label, "kind": c.kind, "notes": c.description,
                            "number": c.number if c.kind != "camera" else ""})
            return {"contacts": out}

        @tool("list_speakers", "clients", "List the speakers and whether they are online (a speaker without a "
              "microphone can only announce). assistant_open is the app's voice assistant sheet as the device "
              "reported it: false = the person closed it and will not hear an answer there, so call them "
              "(phone_message) instead of answering to that speaker; null = the device never said.", _obj({}))
        async def list_speakers(tok):
            e = self.engine
            out = []
            for c in e.store.config.speakers:
                if c.visible_to_agents and tok.allows_client(c.id):
                    conn = e.speakers.get(c.id)
                    dev = e.store.client(c.mic) if c.mic else None
                    open_state = dev.assistant_open if dev else None
                    if open_state and not conn:
                        open_state = None            # it said the sheet was open, but the device is gone now
                    out.append({"id": c.id, "name": c.name, "room": c.room, "online": bool(conn),
                                "state": conn.state if conn else "offline", "microphone": bool(c.mic),
                                "assistant_open": open_state,
                                "assistant_changed_at": _utc(dev.assistant_changed) if dev else None,
                                "device_last_seen_at": _utc(dev.last_seen) if dev else None})
            src = self._source(tok)
            return {"speakers": out, "current_request_from": src.label if src else None}

        @tool("connect_call", "calls",
              "Call a contact and connect them for a live conversation with a person: by default the speaker the "
              "current voice request came from (or the phone caller who asked). Returns when the call is dialing. "
              "With ring_first the person's own extension rings first and the contact is dialled and bridged in "
              "when they answer (a normal phone call); that is the default when they asked from the phone app. "
              "For a tmux contact (an agent session on a machine) the person is switched to talk to that session "
              "until they say 'back to <your name>'.",
              _obj({"contact": {**S, "description": "referred name or id"},
                    "speaker": {**S, "description": "speaker name, room or id ('the speaker in my room'); omit to use the "
                                                  "requesting speaker. Ring a speaker even when the request came by phone."},
                    "ring_first": {"type": "boolean",
                                   "description": "ring 'me first' (the person's own extension) and bridge them to the "
                                                  "contact when they answer; omit to let telerouter decide from the "
                                                  "Calls setting and where the request came from"},
                    "approval": APPROVAL},
                   ["contact"]))
        async def connect_call(tok, contact: str, speaker: str = "", ring_first: bool | None = None,
                               approval: str = ""):
            e = self.engine
            c = self._find_contact(tok, contact)
            src = self._source(tok)
            if c.kind == "tmux":
                return self._connect_tmux(tok, c, src, speaker)
            if not src:                                   # placed by an agent on its own, not asked by voice now
                await self._quiet_gate("calls")
            self._approval_gate(tok, c, approval, "connect_call")
            conn = None
            if speaker:
                conn = self._find_speaker(tok, speaker)
            elif src and src.kind == "speaker" and src.speaker_id:
                conn = e.speakers.get(src.speaker_id)
                if not conn:
                    raise ToolError("the requesting speaker went offline")
                if not tok.allows_client(conn.id):
                    raise ToolError("this token may not use that speaker")
            cfg = e.store.config.calls
            me = e.store.contact(cfg.ring_first_contact) if cfg.ring_first_contact else None
            ring = ring_first
            if ring is None:
                ring = bool(me and me.enabled and not speaker and cfg.ring_first_on_phone
                            and asked_on_a_phone(src, conn))
            if ring:
                if not me or not me.enabled:
                    raise ToolError("no 'ring me first' extension is set (telerouter → Voice & calls → Calls)")
                if c.id == me.id or (c.number and c.number == me.number and c.kind == me.kind):
                    raise ToolError(f"that is the extension it rings first ({me.label})")
                s = await e.calls.ring_bridge(c, me, tok.id, tok.agent_id)
                return {"call_id": s.id, "status": f"ringing {me.label} first", "to": c.label,
                        "note": f"{me.label} is ringing; {c.label} is dialled and connected when they answer."}
            if conn is not None:
                s = e.calls.call_to_speaker(c, conn)
                return {"call_id": s.id, "status": "dialing", "to": c.label, "speaker": conn.name}
            if src and src.kind == "phone" and src.call_id:
                inbound = e.calls.get(src.call_id)
                if not inbound:
                    raise ToolError("the phone call has ended")
                s = e.calls.bridge_to(inbound, c)
                return {"call_id": s.id, "status": "connecting the phone caller", "to": c.label}
            raise ToolError("which speaker? (no voice request in progress; pass speaker)")

        @tool("list_phone_contacts", "calls",
              "The people the owner's phone may call itself, from its own SIM (picked in the phone app; separate from "
              "list_contacts). Only while the owner is talking from the phone app.", _obj({}))
        async def list_phone_contacts(tok):
            dev = self._asking_phone(tok)
            return {"phone_contacts": [{"id": c.id, "name": c.label, "number_type": c.number_type}
                                       for c in dev.phone_contacts]}

        @tool("call_from_phone", "calls",
              "Make the phone the owner is talking from call someone itself: a normal call from its own SIM. Use this "
              "first when they ask from the phone app to call a person (\"call dad\", \"call dad on mobile\"); use "
              "connect_call when they say WhatsApp, an extension or a camera, or when it isn't one of the phone's "
              "contacts. The conversation closes as soon as the phone dials.",
              _obj({"contact": {**S, "description": "name or id from list_phone_contacts"}, "approval": APPROVAL},
                   ["contact"]))
        async def call_from_phone(tok, contact: str, approval: str = ""):
            dev = self._asking_phone(tok)
            if not dev.phone_contacts:
                raise ToolError("no phone contacts are picked yet (phone app → This phone → Phone calls)")
            c = self._match(contact, dev.phone_contacts, "list_phone_contacts")
            self._approval_gate(tok, c, approval, "call_from_phone")
            ok, error = await dev.place_call(c.id)
            if not ok:
                raise ToolError(f"the phone did not call {c.label}: {error or 'unknown error'}")
            log.info("%s is calling one of its own contacts", dev.name)
            return {"status": "the phone is calling", "to": c.label}

        @tool("phone_message", "calls",
              "Phone a contact and speak a message to them (text-to-speech), optionally wait for a spoken reply, "
              "then hang up. Blocks until done (up to ~2 minutes). Use for notifications and quick questions, "
              "also to pass on a message from the owner to someone else (a friend on WhatsApp): then set `sender` "
              "and write `message` to that person, in their `language`.",
              _obj({"contact": S, "message": S,
                    "sender": {"type": "string", "maxLength": 60,
                               "description": "who the message is from (e.g. the owner's first name) when you pass "
                                              "it on for someone; the call then opens with '... a message from "
                                              "<sender>'. Leave empty for your own notifications."},
                    "language": {"type": "string", "maxLength": 32,
                                 "description": "language to speak and to understand the reply in, e.g. 'tr' or "
                                                "'Turkish' (" + languages.supported() + "). Write `message` in it. "
                                                "Default: telerouter's own language."},
                    "approval": APPROVAL,
                    "wait_for_reply": {"type": "boolean", "default": False},
                    "repeat": {"type": "integer", "minimum": 1, "maximum": 3,
                               "description": "how often to read it; default 1 when waiting for a reply, else 2"}},
                   ["contact", "message"]))
        async def phone_message(tok, contact: str, message: str, wait_for_reply: bool = False, repeat: int = 0,
                                sender: str = "", language: str = "", approval: str = ""):
            await self._quiet_gate("calls")
            lang = self._language(language)
            repeat = repeat or (1 if wait_for_reply else 2)
            e = self.engine
            c = self._find_contact(tok, contact)
            if c.kind == "camera":
                raise ToolError("cameras can't take phone messages; use start_voice_call")
            self._approval_gate(tok, c, approval, "phone_message")
            agent = e.store.agent(tok.agent_id) if tok.agent_id else None
            intro = languages.intro(lang, agent.name if agent else "telerouter", sender)
            res = await e.calls.phone_message(c, message[:2000], wait_for_reply, repeat, tok.id, tok.agent_id, intro,
                                              lang)
            return {"to": c.label, **({"language": lang} if lang else {}), **res}

        @tool("start_voice_call", "calls",
              "Call a contact and keep the line open for you to talk: then use say / listen / hang_up. "
              "Returns once answered.",
              _obj({"contact": S,
                    "language": {"type": "string", "maxLength": 32,
                                 "description": "language to speak and listen in on this call, e.g. 'tr' ("
                                                + languages.supported() + "). Default: telerouter's own."},
                    "approval": APPROVAL},
                   ["contact"]))
        async def start_voice_call(tok, contact: str, language: str = "", approval: str = ""):
            await self._quiet_gate("calls")
            lang = self._language(language)
            c = self._find_contact(tok, contact)
            self._approval_gate(tok, c, approval, "start_voice_call")
            s = await self.engine.calls.start_voice_call(c, tok.id, tok.agent_id, lang)
            return {"call_id": s.id, "status": "answered", "to": c.label}

        @tool("say", "calls",
              "Speak text in a call you started; with listen (default) waits for the reply and returns the transcript.",
              _obj({"call_id": S, "text": S, "listen": {"type": "boolean", "default": True},
                    "listen_timeout": {"type": "number", "minimum": 2, "maximum": 60, "default": 12}},
                   ["call_id", "text"]))
        async def say(tok, call_id: str, text: str, listen: bool = True, listen_timeout: float = 12):
            s = self._own_call(tok, call_id)
            return await self.engine.calls.say(s, text[:2000], listen, listen_timeout)

        @tool("listen", "calls", "Wait for the other side to say something and return the transcript.",
              _obj({"call_id": S, "timeout": {"type": "number", "minimum": 2, "maximum": 60, "default": 12}},
                   ["call_id"]))
        async def listen(tok, call_id: str, timeout: float = 12):
            return await self.engine.calls.listen(self._own_call(tok, call_id), timeout)

        @tool("hang_up", "calls", "End a call (one you started, or a speaker call).", _obj({"call_id": S}, ["call_id"]))
        async def hang_up(tok, call_id: str):
            s = self.engine.calls.get(call_id)
            if not s or (s.token_id and s.token_id != tok.id) or \
                    (s.contact and not tok.allows_contact(s.contact.id)):
                raise ToolError("no such call")
            await self.engine.calls.hangup(s, "hung up by agent")
            return {"ok": True}

        @tool("list_calls", "calls", "Calls in progress.", _obj({}))
        async def list_calls(tok):
            out = []
            for s in self.engine.calls.active():
                if s.contact and not tok.allows_contact(s.contact.id):
                    continue
                out.append({"call_id": s.id, "with": s.label, "mode": s.mode, "state": s.state,
                            "direction": s.direction})
            return {"calls": out}

        @tool("new_session", "agent",
              "Start a fresh agent session (Claude Code, Codex or Hermes) on a machine "
              "and connect the person who asked to it: from their next sentence on they talk to that session until "
              "they say 'back to <your name>'. Only on machines where the owner allowed new sessions.",
              _obj({"name": {**S, "description": "session name: letters, digits, - _ . (e.g. pokerbot)"},
                    "folder": {**S, "description": "working directory, e.g. ~/projects/pokerbot (created if missing); "
                                                 "default the home folder"},
                    "machine": {**S, "description": "machine name; omit when only one machine allows new sessions"},
                    "connect": {"type": "boolean", "default": True, "description": "connect the person to it now"}},
                   ["name"]))
        async def new_session(tok, name: str, folder: str = "~", machine: str = "", connect: bool = True):
            from .agents.runtime import AgentError
            e = self.engine
            if "*" not in tok.contacts:
                raise ToolError("this token may only use the contacts it lists")
            rt = self._session_machine(machine)
            try:
                info = await rt.new_session(name, folder or "~")
            except AgentError as ex:
                raise ToolError(str(ex)) from ex
            started = {"started": info["name"], "machine": rt.machine.name, "folder": info.get("path", "")}
            c = next((c for c in e.store.config.contacts if c.kind == "tmux" and c.source == rt.machine.id
                      and c.source_ref == info["name"]), None)
            src = self._source(tok)
            if not connect or c is None or not src:
                return started
            return {**started, **self._connect_tmux(tok, c, src, "")}

        @tool("context_status", "agent",
              "Your own conversation size in tokens (measured after your last finished turn) and whether a "
              "context reset is already scheduled.", _obj({}))
        async def context_status(tok):
            rt = self._own_agent(tok)
            return {"context_tokens": rt.context_tokens, "reset_scheduled": bool(rt.pending_reset),
                    "note": "0 means not measured yet"}

        @tool("reset_context", "agent",
              "Empty your own conversation right after your current reply, like typing /compact or /clear in your "
              "terminal. mode 'compact' summarizes and keeps what `keep` names (projects in progress, open tasks); "
              "mode 'clear' drops everything. Only do this when the user asked you to manage your context.",
              _obj({"mode": {"type": "string", "enum": ["compact", "clear"]},
                    "keep": {**S, "description": "compact: what the summary must keep (e.g. 'the Proxmox backup work in progress')"}},
                   ["mode"]))
        async def reset_context(tok, mode: str, keep: str = ""):
            rt = self._own_agent(tok)
            from .agents.runtime import AgentError
            try:
                when = rt.request_reset(mode, keep)
            except AgentError as ex:
                raise ToolError(str(ex)) from ex
            return {"scheduled": mode, "when": when,
                    "note": "Finish your reply normally; the reset happens right after it."}

        @tool("send_message", "messaging",
              "Write a text message to the owner on their paired Telegram chats (and the Messages page of "
              "telerouter): a finished job, a result, a question. Use it only when it is worth interrupting them. "
              "The message gets a footer saying which tmux session it came from.",
              _obj({"text": {**S, "description": "the message, plain text, up to 4000 characters"}}, ["text"]))
        async def send_message(tok, text: str):
            e = self.engine
            text = (text or "").strip()
            if not text:
                raise ToolError("the message is empty")
            if len(text) > 4000:
                raise ToolError("the message is longer than 4000 characters")
            from .messaging import footer_text
            agent = e.store.agent(tok.agent_id) if tok.agent_id else None
            if agent:
                m = e.store.machine(agent.machine_id)
                native = agent.native or agent.kind in ("codex", "antigravity")
                footer = footer_text(agent.kind if native else agent.session_name, m.name if m else "", agent.name, native)
            else:
                footer = f"— {tok.name}"
            if not e.messaging.rate_ok(tok.id):
                raise ToolError("too many messages in a minute; send fewer, longer ones")
            sent = await e.messaging.notify(text, footer)
            return {"ok": True, "delivered_to_telegram_chats": sent,
                    "note": "" if sent else "no paired Telegram chat is online; it is in telerouter's Messages page"}

        # -- shared memory: messages between agents and project notes ----------------------------------------
        def memtool(name, desc, schema):
            def deco(fn):
                async def wrapped(tok, **kw):
                    mem, who = self.engine.memory, self._who(tok)
                    try:
                        await mem.run(mem.touch, who)
                        out = await fn(tok, who, **kw)
                    except MemError as ex:
                        raise ToolError(str(ex)) from ex
                    if name != "read_agent_messages":
                        n = await mem.run(mem.unread, who)
                        if n:
                            out = {**out, "unread_agent_messages": n,
                                   "hint": "other agents wrote to you: read_agent_messages"}
                    return out
                self.tools[name] = Tool(name, "memory", desc, schema, wrapped)
                return fn
            return deco

        PATH = {**S, "description": "folder path, e.g. servers/pve1/ct-118-telerouter/telerouter or repos/telerouter; "
                                    "'' = top level"}

        @memtool("list_folder",
                 "Shared notes: a folder's description, its notes (titles, versions, who changed them when) and its "
                 "sub-folders. Start at the top level ('') to see the layout.",
                 _obj({"path": PATH, "depth": {"type": "integer", "minimum": 1, "maximum": 6, "default": 2,
                                               "description": "how many folder levels to show"}}))
        async def list_folder(tok, who, path: str = "", depth: int = 2):
            mem = self.engine.memory
            return await mem.run(mem.list_folder, path, depth)

        @memtool("create_folder",
                 "Create a folder in the shared notes (parents too) or change its description (say what it holds, "
                 "e.g. 'CT 118 on pve1, 192.168.x.x: telerouter in Docker').",
                 _obj({"path": PATH, "description": S}, ["path"]))
        async def create_folder(tok, who, path: str, description: str | None = None):
            mem = self.engine.memory
            return await mem.run(mem.create_folder, who, path, description)

        @memtool("move_folder", "Rename or move a folder with everything in it.",
                 _obj({"path": PATH, "new_path": S}, ["path", "new_path"]))
        async def move_folder(tok, who, path: str, new_path: str):
            mem = self.engine.memory
            return await mem.run(mem.move_folder, who, path, new_path)

        @memtool("delete_folder", "Delete an empty folder.", _obj({"path": PATH}, ["path"]))
        async def delete_folder(tok, who, path: str):
            mem = self.engine.memory
            return await mem.run(mem.delete_folder, who, path)

        @memtool("read_note", "Read a shared note by id, or by folder + title. Returns its version (needed to "
                 "replace it).", _obj({"note_id": S, "folder": PATH, "title": S}))
        async def read_note(tok, who, note_id: str = "", folder: str = "", title: str = ""):
            if not note_id and not title:
                raise ToolError("pass note_id, or folder and title")
            mem = self.engine.memory
            return await mem.run(mem.read_note, note_id, folder, title)

        @memtool("write_note",
                 "Create a shared note (markdown), or replace one: then pass the version you read, so another "
                 "agent's newer edit is never overwritten (a stale version is refused). To add to a log, use "
                 "append_note instead.",
                 _obj({"folder": PATH, "title": {**S, "description": "e.g. architecture, changelog, todo"},
                       "body": S, "version": {"type": "integer", "description": "the version you read; omit to create"}},
                      ["folder", "title", "body"]))
        async def write_note(tok, who, folder: str, title: str, body: str, version: int | None = None):
            mem = self.engine.memory
            return await mem.run(mem.write_note, who, folder, title, body, version)

        @memtool("append_note",
                 "Add a dated entry signed with your name to the end of a shared note (created if missing). The "
                 "way to log what you did: folder of the server/service/repo, title 'changelog'.",
                 _obj({"folder": PATH, "title": S, "text": S}, ["folder", "title", "text"]))
        async def append_note(tok, who, folder: str, title: str, text: str):
            mem = self.engine.memory
            return await mem.run(mem.append_note, who, folder, title, text)

        @memtool("move_note", "Move a shared note to another folder and/or rename it.",
                 _obj({"note_id": S, "version": {"type": "integer"}, "folder": PATH, "title": S},
                      ["note_id", "version"]))
        async def move_note(tok, who, note_id: str, version: int, folder: str | None = None, title: str | None = None):
            mem = self.engine.memory
            return await mem.run(mem.update_note, who, note_id, version, None, title, folder)

        @memtool("delete_note", "Delete a shared note (it stays in the owner's trash for a while).",
                 _obj({"note_id": S}, ["note_id"]))
        async def delete_note(tok, who, note_id: str):
            mem = self.engine.memory
            return await mem.run(mem.delete_note, who, note_id)

        @memtool("search_notes", "Find shared notes containing all the words (title, folder or text), newest first.",
                 _obj({"query": S, "folder": {**PATH, "description": "only inside this folder"},
                       "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20}}, ["query"]))
        async def search_notes(tok, who, query: str, folder: str = "", limit: int = 20):
            mem = self.engine.memory
            return {"notes": await mem.run(mem.search, query, folder, limit)}

        @memtool("recent_changes", "Shared notes changed recently (by anyone), newest first: what other agents did.",
                 _obj({"folder": PATH, "hours": {"type": "number", "minimum": 1, "maximum": 2160, "default": 72},
                       "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 30}}))
        async def recent_changes(tok, who, folder: str = "", hours: float = 72, limit: int = 30):
            mem = self.engine.memory
            return {"notes": await mem.run(mem.recent, folder, time.time() - hours * 3600, limit)}

        @memtool("list_peer_agents",
                 "The owner's agents that share this memory (and the owner): what each says it is working on "
                 "(status) and when it last used the shared memory.", _obj({}))
        async def list_peer_agents(tok, who):
            return {"you": who.name, "agents": await self._peer_list(who)}

        @memtool("set_status",
                 "Tell the other agents what you are working on now (e.g. 'upgrading Docker on CT 118, don't "
                 "deploy there until ~15:00'); an empty text clears it. Clear it when you are done.",
                 _obj({"text": S}, ["text"]))
        async def set_status(tok, who, text: str):
            mem = self.engine.memory
            return await mem.run(mem.set_status, who, text)

        @memtool("send_agent_message",
                 "Write to another of the owner's agents (see list_peer_agents), to 'everyone', or to 'owner' (shown "
                 "in telerouter's Shared memory page, not sent to the phone; use send_message for that). E.g. "
                 "'I'm migrating the DB on CT 122, please don't restart wa_logger until I say done'.",
                 _obj({"to": {**S, "description": "agent name, 'everyone' or 'owner'"}, "text": S,
                       "project": {**S, "description": "what it is about: a folder path, server or repo"},
                       "reply_to": {"type": "integer", "description": "id of the message you answer"}},
                      ["to", "text"]))
        async def send_agent_message(tok, who, to: str, text: str, project: str = "", reply_to: int | None = None):
            mem = self.engine.memory
            target = self.find_peer(to, who)
            return await mem.run(mem.send, who, target, text, project, reply_to)

        @memtool("read_agent_messages",
                 "Messages other agents (or the owner) wrote to you or to everyone. By default only new ones, which "
                 "are then marked read.",
                 _obj({"include_read": {"type": "boolean", "default": False},
                       "project": {**S, "description": "only messages about this"},
                       "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}}))
        async def read_agent_messages(tok, who, include_read: bool = False, project: str = "", limit: int = 20):
            mem = self.engine.memory
            msgs = await mem.run(mem.inbox, who, include_read, limit, project)
            return {"you": who.name, "messages": msgs,
                    **({} if msgs else {"note": "no new messages"})}

        @tool("announce", "speak", "Say something out loud on a speaker (e.g. a reminder or a notification).",
              _obj({"speaker": S, "text": S}, ["speaker", "text"]))
        async def announce(tok, speaker: str, text: str):
            await self._quiet_gate("speaker announcements")
            conn = self._find_speaker(tok, speaker)
            try:
                await self.engine.voice.announce(conn, text[:2000])
            except RuntimeError as ex:
                raise ToolError(str(ex)) from ex
            return {"ok": True, "speaker": conn.name}

        @tool("ask_speaker", "speak",
              "Ask a question out loud on a speaker and return what the person answers (after a beep).",
              _obj({"speaker": S, "question": S,
                    "timeout": {"type": "number", "minimum": 3, "maximum": 30, "default": 8}},
                   ["speaker", "question"]))
        async def ask_speaker(tok, speaker: str, question: str, timeout: float = 8):
            await self._quiet_gate("speaker questions")
            conn = self._find_speaker(tok, speaker)
            try:
                heard = await self.engine.voice.ask_speaker(conn, question[:1000], timeout)
            except RuntimeError as ex:
                raise ToolError(str(ex)) from ex
            return {"heard": heard}

        from .gmail import define_tools as gmail_tools      # gmail_* (per account and permission, gmail.py)
        gmail_tools(tool, self)
        from .classroom import define_tools as classroom_tools   # classroom_* (per account, classroom.py)
        classroom_tools(tool, self)

    def _connect_tmux(self, tok: McpToken, c: Contact, src, speaker: str) -> dict:
        e = self.engine
        try:
            route = e.route_for(c)
        except ValueError as ex:
            raise ToolError(str(ex)) from ex
        agent = e.store.agent(tok.agent_id) if tok.agent_id else None
        back = f"back to {agent.name}" if agent else "back"
        if speaker or (src and src.kind == "speaker"):
            conn = self._find_speaker(tok, speaker) if speaker else e.speakers.get(src.speaker_id)
            if not conn:
                raise ToolError("the requesting speaker went offline")
            conn.route = route
            where = f"the {conn.name} speaker"
        elif src and src.kind == "phone" and src.call_id and e.calls.get(src.call_id):
            e.calls.get(src.call_id).route = route   # type: ignore[union-attr]
            where = "this phone call"
        else:
            raise ToolError("which speaker? (no voice request in progress; pass speaker)")
        return {"connected": c.label, "where": where,
                "note": f"From the next sentence on, the person talks to the {c.label} session directly. Tell them "
                        f"in a few words, and that saying '{back}' returns to you."}

    # -- shared memory identities ------------------------------------------------------------------------------
    def _who(self, tok: McpToken) -> Who:
        agent = self.engine.store.agent(tok.agent_id) if tok.agent_id else None
        if agent:
            return Who(f"agent:{agent.id}", agent.name)
        return Who(f"token:{tok.id}", tok.name)

    def peer_identities(self) -> list[Who]:
        """Everyone who can use the shared memory: telerouter's agents, tokens with the memory scope, the owner."""
        cfg = self.engine.store.config
        out = [Who(f"agent:{a.id}", a.name) for a in cfg.agents]
        out += [Who(f"token:{t.id}", t.name) for t in cfg.mcp_tokens if not t.agent_id and "memory" in t.scopes]
        return out + [Who("owner", "owner")]

    def find_peer(self, ref: str, me: Who | None = None) -> Who | None:
        """'everyone' -> None; else the identity named `ref` (exact, then a unique substring)."""
        r = " ".join(str(ref or "").lower().split())
        if r in ("everyone", "all", "*", "everybody", "all agents"):
            return None
        peers = [p for p in self.peer_identities() if not me or p.key != me.key]
        for pred in (lambda p: p.key == ref or p.name.lower() == r,
                     lambda p: r and r in p.name.lower()):
            hits = [p for p in peers if pred(p)]
            if len(hits) == 1:
                return hits[0]
            if len(hits) > 1:
                raise MemError(f"'{ref}' matches several agents: " + ", ".join(p.name for p in hits))
        raise MemError(f"no agent '{ref}'; these share the memory: " + ", ".join(p.name for p in peers) + ", everyone")

    async def _peer_list(self, me: Who | None = None) -> list[dict]:
        mem = self.engine.memory
        seen = await mem.run(mem.peers)
        out = []
        for p in self.peer_identities():
            row = seen.get(p.key, {})
            out.append({"name": p.name, "key": p.key, "is_you": bool(me and me.key == p.key),
                        "status": row.get("status", ""), "status_at": _utc(row.get("status_at", 0)),
                        "last_seen": _utc(row.get("seen", 0))})
        return out

    def instructions(self, tok: McpToken) -> str:
        text = INSTRUCTIONS
        visible = self._visible(tok)
        if any(t.scope == "memory" for t in visible):
            text += " " + MEMORY_INSTRUCTIONS
        if any(t.scope.startswith("gmail:") for t in visible):
            text += " " + EMAIL_INSTRUCTIONS
        if any(t.scope == "classroom" for t in visible):
            text += " " + CLASSROOM_INSTRUCTIONS
        if any(t.scope == "classroom:draft" for t in visible):
            text += " " + DRAFT_INSTRUCTIONS
        gw = getattr(self.engine, "gateway", None)
        if gw is not None and (extra := gw.instructions(tok)):
            text += " " + extra
        return text

    def _external(self, tok: McpToken) -> list[dict]:
        gw = getattr(self.engine, "gateway", None)
        return gw.tools_for(tok) if gw is not None else []

    def _session_machine(self, ref: str):
        rts = [rt for rt in self.engine.machine_rts.values() if rt.machine.allow_new_sessions]
        if ref:
            r = " ".join(ref.lower().split())
            hits = [rt for rt in rts if r in (rt.machine.id, rt.machine.name.lower())] or \
                   [rt for rt in rts if r in rt.machine.name.lower() or r in rt.machine.host.lower()]
            if len(hits) == 1:
                return hits[0]
            if not hits:
                raise ToolError(f"no machine '{ref}' allows new sessions"
                                + (f" (these do: {', '.join(rt.machine.name for rt in rts)})" if rts else ""))
            rts = hits
        if not rts:
            raise ToolError("no machine allows new sessions; the owner can turn it on under Agents & machines")
        if len(rts) > 1:
            raise ToolError("which machine? " + ", ".join(rt.machine.name for rt in rts))
        return rts[0]

    async def _quiet_gate(self, what: str) -> None:
        allowed, why = await self.engine.quiet.calls_allowed()
        if not allowed:
            raise ToolError(f"quiet hours: no {what} now ({why}). Don't retry until the quiet hours end; "
                            "tell the person later instead.")

    def _own_agent(self, tok: McpToken):
        rt = self.engine.agents.get(tok.agent_id) if tok.agent_id else None
        if not rt:
            raise ToolError("only agents that telerouter runs can manage their context")
        return rt

    def _own_call(self, tok: McpToken, call_id: str):
        s = self.engine.calls.get(call_id)
        if not s or s.mode != "mcp" or s.token_id != tok.id:
            raise ToolError("no such call (or it has ended)")
        return s

    # -- JSON-RPC -------------------------------------------------------------------------------------------
    def _allowed(self, t: Tool, tok: McpToken) -> bool:
        if t.scope.startswith("gmail:"):           # granted per connected account (McpToken.gmail), not by scopes
            gm = getattr(self.engine, "gmail", None)
            return gm is not None and bool(gm.accounts_for(tok, t.scope[6:]))
        if t.scope == "classroom":                 # granted per connected account (McpToken.classroom)
            cr = getattr(self.engine, "classroom", None)
            return cr is not None and bool(cr.accounts_for(tok))
        if t.scope == "classroom:draft":           # its own box (McpToken.classroom_draft)
            cr = getattr(self.engine, "classroom", None)
            return cr is not None and bool(cr.drafts_for(tok))
        return t.scope in tok.scopes or (t.scope in ("agent", "messaging", "memory") and bool(tok.agent_id))

    def _visible(self, tok: McpToken) -> list[Tool]:
        return [t for t in self.tools.values() if self._allowed(t, tok)]

    async def handle(self, request: Request) -> Response:
        if request.method != "POST":
            return Response(status_code=405, headers={"Allow": "POST"})
        origin = request.headers.get("origin")
        if origin and not self.engine.same_origin(origin, request):
            return JSONResponse({"error": "origin not allowed"}, status_code=403)
        tok = self.authenticate(request)
        if not tok:
            return JSONResponse({"error": "unauthorized"}, status_code=401,
                                headers={"WWW-Authenticate": 'Bearer realm="telerouter"'})
        body = await request.body()
        if len(body) > MAX_BODY:
            return JSONResponse({"error": "too large"}, status_code=413)
        try:
            msg = json.loads(body)
        except ValueError:
            return JSONResponse(_err(None, -32700, "parse error"), status_code=400)
        if isinstance(msg, list):
            results = [r for r in [await self._one(tok, m) for m in msg[:20]] if r is not None]
            return JSONResponse(results) if results else Response(status_code=202)
        res = await self._one(tok, msg)
        if res is None:
            return Response(status_code=202)
        return JSONResponse(res)

    async def _one(self, tok: McpToken, msg: Any) -> dict | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return _err(None, -32600, "invalid request")
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        if mid is None:                   # notification (initialized, cancelled, ...)
            return None
        if method == "initialize":
            want = str(params.get("protocolVersion") or "")
            return _ok(mid, {"protocolVersion": want if want in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                             "capabilities": {"tools": {"listChanged": False}},
                             "serverInfo": {"name": "telerouter", "version": __version__},
                             "instructions": self.instructions(tok)})
        if method == "ping":
            return _ok(mid, {})
        if method == "tools/list":
            return _ok(mid, {"tools": [{"name": t.name, "description": t.description, "inputSchema": t.schema}
                                       for t in self._visible(tok)] + self._external(tok)})
        if method == "tools/call":
            name = str(params.get("name") or "")
            args = params.get("arguments") or {}
            t = self.tools.get(name)
            if not t:
                return await self._call_external(mid, tok, name, args)
            if not self._allowed(t, tok):
                return _err(mid, -32602, f"unknown tool: {name}")
            if not isinstance(args, dict) or set(args) - set(t.schema["properties"]):
                return _err(mid, -32602, "invalid arguments")
            for k in t.schema.get("required", []):
                if k not in args:
                    return _err(mid, -32602, f"missing argument: {k}")
            if name.startswith(("gmail_", "classroom_")):   # addresses, texts and ids stay out of the log
                log.info("MCP %s by '%s' (args: %s)", name, tok.name, ", ".join(sorted(args))[:200])
            else:
                log.info("MCP %s by '%s': %s", name, tok.name, _brief(args))
            try:
                result = await asyncio.wait_for(t.fn(tok, **args), 240)
                images = result.pop("_images", None) if isinstance(result, dict) else None
                content = [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]
                for im in images or []:                     # pictures (classroom_read_attachment): image content
                    content.append({"type": "image", "data": base64.b64encode(im["data"]).decode(),
                                    "mimeType": im["mimeType"]})
                if images:
                    result["images"] = len(images)
                    content[0]["text"] = json.dumps(result, ensure_ascii=False)
                return _ok(mid, {"content": content, "structuredContent": result, "isError": False})
            except (ToolError, CallError) as ex:
                return _ok(mid, {"content": [{"type": "text", "text": str(ex)}], "isError": True})
            except TimeoutError:
                return _ok(mid, {"content": [{"type": "text", "text": "timed out"}], "isError": True})
            except TypeError as ex:
                return _err(mid, -32602, f"invalid arguments: {ex}")
            except Exception as ex:
                log.exception("MCP tool %s failed", name)
                return _ok(mid, {"content": [{"type": "text", "text": f"failed: {ex.__class__.__name__}"}],
                                 "isError": True})
        return _err(mid, -32601, f"method not found: {method}")

    async def _call_external(self, mid, tok: McpToken, name: str, args: Any) -> dict:
        """A tool of an external MCP server (gateway.py), forwarded with its result unchanged."""
        gw = getattr(self.engine, "gateway", None)
        hit = gw.find(tok, name) if gw is not None else None
        if not hit:
            return _err(mid, -32602, f"unknown tool: {name}")
        if not isinstance(args, dict):
            return _err(mid, -32602, "invalid arguments")
        up, upstream_name = hit
        # argument values can be anything the upstream takes (texts, ids...): log only their names
        log.info("MCP %s by '%s' -> %s (args: %s)", name, tok.name, up.srv.name, ", ".join(sorted(args))[:200])
        return _ok(mid, await gw.call(up, upstream_name, args))


def _ok(mid, result) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _err(mid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def _brief(args: dict) -> str:
    s = json.dumps(args, ensure_ascii=False)
    return s if len(s) < 200 else s[:200] + "..."


_FILLER = {"the", "my", "a", "tmux", "t", "max", "session", "sessions", "terminal", "project", "contact", "please",
           "to", "me", "connect", "call", "with"}


def _squash(text: str) -> str:
    words = re.findall(r"[a-z0-9]+", text.lower().replace("_", " "))
    return "".join(w for w in words if w not in _FILLER)


def asked_on_a_phone(src, conn) -> bool:
    """A voice request from the phone app: its device reports platform 'android' (or 'ios')."""
    if not src or src.kind != "speaker" or conn is None:
        return False
    dev = getattr(conn, "mic_dev", None)
    platform = (getattr(getattr(dev, "cfg", None), "platform", "") or "").lower()
    return "android" in platform or "ios" in platform


def fuzzy_pick(ref: str, contacts: list[Contact]) -> Contact | None:
    """Speech recognition mangles names ("Tether Outer T-Max" for the telerouter tmux): the closest name
    wins when it is clearly closer than the next one."""
    target = _squash(ref)
    if len(target) < 3:
        return None
    scored = []
    for c in contacts:
        best = max(difflib.SequenceMatcher(None, target, _squash(n)).ratio() for n in {c.label, c.name} if _squash(n))\
            if _squash(c.label) or _squash(c.name) else 0.0
        scored.append((best, c))
    scored.sort(key=lambda x: -x[0])
    if not scored or scored[0][0] < 0.72:
        return None
    if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.08:
        return None
    return scored[0][1]


_SPEAKER_FILLER = {"the", "a", "speaker", "speakers", "in", "on", "at", "of", "from", "please"}


def _speaker_words(text: str) -> str:
    return " ".join(w for w in re.findall(r"[a-z0-9']+", text.lower()) if w not in _SPEAKER_FILLER)


def pick_speaker(ref, clients):
    """'the speaker in my room' -> the speaker named/roomed 'my room' (or the one clearly closest)."""
    r = _speaker_words(ref)
    for c in clients:                                   # exact id, name or room
        if ref.strip().lower() in (c.id, c.name.lower(), c.room.lower()) or (r and r in (_speaker_words(c.name), _speaker_words(c.room))):
            return c
    hits = [c for c in clients if r and (r in _speaker_words(c.name + " " + c.room) or
                                         any(_speaker_words(x) and _speaker_words(x) in r for x in (c.name, c.room)))]
    if len(hits) == 1:
        return hits[0]
    scored = sorted(((max(difflib.SequenceMatcher(None, r, _speaker_words(x)).ratio() for x in (c.name, c.room)), c)
                     for c in clients), key=lambda x: -x[0])
    if scored and scored[0][0] >= 0.75 and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.1):
        return scored[0][1]
    return None
