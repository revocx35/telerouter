"""One connected speaker device (client): paced audio out, microphone in, state shown on the device.

The device is not the speaker agents see: a `VirtualSpeaker` (speaker.py) takes its microphone and/or uses it
as its output (`play` gets audio the speaker already scaled to its volume).

Wire protocol (WebSocket, wss://.../ws/client, `Authorization: Bearer <client token>` or `X-Telerouter-Token:
<client token>` when a reverse proxy in front uses the Authorization header itself):

  client -> server  text   {"type": "hello", "name", "version", "platform", "aec": bool, "transcript": bool,
                            "partial": bool, "speech": bool, "stt": "device"}   speech false = show answers as text only, don't
                           speak them (the phone reads them itself, or shows text only); stt "device" = the
                           phone recognises speech itself and sends utterances instead of listening audio
                    binary 16 kHz mono PCM16 LE microphone audio (any size up to 64 KiB, usually 20 ms)
                    text   {"type": "pong"} / {"type": "button", "action": "talk"|"cancel", "cue": bool}
                           talk with "cue": false = the device played its own start sound (on-device wake
                           word): listening starts at once, audio sent right after the message counts
                    text   {"type": "utterance", "text"}   what the person said, recognised on the device
                           (stt "device"): answers a listen (follow-up, ask_speaker) or, when idle, starts a
                           turn; "" = nothing was said. Sent while busy it is dropped (cancel, wait for idle)
                    text   {"type": "wake"}   (stt "device") the phone started listening itself on an open
                           connection (wake word, tap); its hello counts the same. A speaker that the same
                           "Hey Jarvis" woke a moment earlier stands down, so only the phone answers
                    text   {"type": "assistant", "open": bool}   its assistant sheet opened/closed, so an
                           agent that is still working knows the person stopped listening (and can call)
  server -> client  binary 16 kHz mono PCM16 LE audio to play
                    text   {"type": "state", "state": "idle|listening|thinking|speaking|ringing|call"}
                           {"type": "flush"}   drop everything queued for playback now
                           {"type": "ping"}    {"type": "config", "volume": 100, "server_version", "client_id", "name",
                                                "language", "features": ["utterance"]}
                           {"type": "transcript", "role": "user"|"assistant", "text", "say"}  (hello transcript:
                           true; "say" = the answer as a voice reads it: no markdown, code or links)
                           {"type": "stand_down", "by"}  (0.26) another device that heard the same "Hey Jarvis"
                           answers (Voice -> Who answers): stop listening; what this device sends for it is dropped
                           {"type": "partial", "text"}  (hello "partial": true, 0.25) the words so far while
                           the person speaks (fast model, may change); the "user" transcript replaces them
                           {"type": "display", "screen", "font_family", "tasks"}  (hello "display": true, 0.23):
                           the smart display's settings + home-screen layout (screens.py)
  client -> server  text   {"type": "display_size", "width", "height"}  (display clients) the page's size
  server -> client  text   {"type": "approval", "id", "question", "token", "expires_in"} / {"type": "approval_done",
                           "id"}  (display clients, 0.35) an agent asks the owner's OK for a call: show Yes / No
  client -> server  text   {"type": "approval_answer", "id", "token", "answer": "yes"|"no"}  the owner tapped it
  client -> server  text   {"type": "phone_contacts", "contacts": [{"id", "name", "number_type"}]}  (0.42, only when
                           config.features has "phone_calls") people this phone may call from its own SIM; the
                           numbers stay on the phone (phonecalls.py)
  server -> client  text   {"type": "place_call", "id", "contact"}  call that contact from the phone's SIM
  client -> server  text   {"type": "call_result", "id", "ok": bool, "error"}  it is dialling, or why not
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from collections.abc import Callable

from ..media import pcm as pcmmod
from ..models import Client
from ..phonecalls import RESULT_TIMEOUT_S, PhoneContact

log = logging.getLogger("telerouter.client")

LEAD_S = 0.25          # audio sent ahead of real time (client jitter buffer covers it)
CHUNK_BYTES = pcmmod.FRAME_BYTES * 5      # 100 ms per message
LOST = "the phone didn't confirm it; it may be calling anyway, so don't try again on your own"


class ClientConn:
    kind = "client"
    live_ok = True                      # plays live call audio with ~250 ms delay

    def __init__(self, client: Client, send_bytes, send_text, aec: bool = False):
        self.client = client
        self.id = client.id
        self._send_bytes = send_bytes
        self._send_text = send_text
        self.aec = aec
        self.state = "idle"
        self.connected_at = time.time()
        self.on_mic: Callable[[bytes], None] | None = None   # set by the speaker that uses this microphone
        self._out = bytearray()
        self._out_event = asyncio.Event()
        self._play_until = 0.0              # monotonic time when sent audio finishes playing
        self._drained = asyncio.Event()
        self._drained.set()
        self._task: asyncio.Task | None = None
        self.closed = asyncio.Event()
        self.mic_bytes = 0
        self.mic_level = -120.0
        self.wants_text = False             # hello "transcript": true (a device with a screen)
        self.wants_partial = False          # hello "partial": true (shows the words live while someone speaks)
        self.speech = True                  # hello "speech": false = answers as text only (with wants_text)
        self.device_stt = False             # hello "stt": "device" = sends utterances (text), not listening audio
        self.display = False                # hello "display": true = serves a smart display page (screens.py)
        self.phone_contacts: list[PhoneContact] | None = None   # None = this device can't make calls itself
        self._call_results: dict[str, asyncio.Future] = {}

    @property
    def name(self) -> str:
        return self.client.name

    def start(self) -> None:
        self._task = asyncio.create_task(self._sender())

    async def close(self) -> None:
        self.closed.set()
        for fut in self._call_results.values():
            if not fut.done():
                fut.set_result((False, LOST))
        if self._task:
            self._task.cancel()

    # -- calls from the phone's own SIM (phonecalls.py) ------------------------------------------------------
    async def place_call(self, contact_id: str) -> tuple[bool, str]:
        """Have the phone call one of its own contacts; (dialling, why not). Never retried: an answer that got
        lost may still mean a phone that rings."""
        rid = secrets.token_hex(8)
        fut = self._call_results[rid] = asyncio.get_running_loop().create_future()
        try:
            await self.send_json({"type": "place_call", "id": rid, "contact": contact_id})
            return await asyncio.wait_for(fut, RESULT_TIMEOUT_S)
        except TimeoutError:
            return False, LOST
        finally:
            self._call_results.pop(rid, None)

    def call_result(self, obj: dict) -> None:
        fut = self._call_results.get(str(obj.get("id") or "")[:32])
        if fut is not None and not fut.done():
            error = obj.get("error")
            fut.set_result((obj.get("ok") is True, " ".join(error.split())[:200] if isinstance(error, str) else ""))

    # -- state ----------------------------------------------------------------------------------
    def set_state(self, state: str) -> None:
        if state != self.state:
            self.state = state
            asyncio.create_task(self.send_json({"type": "state", "state": state}))

    async def send_json(self, obj: dict) -> None:
        try:
            await self._send_text(json.dumps(obj))
        except Exception:
            pass

    def send_text(self, role: str, text: str, say: str = "") -> None:
        msg = {"type": "transcript", "role": role, "text": text[:4000]}
        if say:
            msg["say"] = say[:4000]
        asyncio.create_task(self.send_json(msg))

    def send_partial(self, text: str) -> None:
        asyncio.create_task(self.send_json({"type": "partial", "text": text[:4000]}))

    # -- microphone ------------------------------------------------------------------------------
    def mic(self, data: bytes) -> None:
        self.mic_bytes += len(data)
        if self.mic_bytes % 16000 < len(data):          # cheap level meter, a few times a second
            self.mic_level = pcmmod.rms_dbfs(data)
        if self.on_mic:
            try:
                self.on_mic(data)
            except Exception:
                log.exception("mic handler failed")

    # -- loudspeaker ---------------------------------------------------------------------------
    def play(self, audio: bytes) -> None:
        """Queue PCM16 audio for playback (after anything already queued)."""
        if not audio:
            return
        self._out += audio
        self._drained.clear()
        self._out_event.set()

    def flush(self) -> None:
        """Stop playback now (queued here and buffered on the client)."""
        self._out.clear()
        self._play_until = time.monotonic()
        self._drained.set()
        asyncio.create_task(self.send_json({"type": "flush"}))

    @property
    def playing(self) -> bool:
        return bool(self._out) or time.monotonic() < self._play_until

    def prepare(self) -> None:
        """Audio is about to come (Cast outputs launch their receiver); nothing to do for a client."""

    async def drained(self, extra: float = 0.0) -> None:
        """Wait until everything queued has been played on the client."""
        await self._drained.wait()
        wait = self._play_until - time.monotonic() + extra
        if wait > 0:
            await asyncio.sleep(wait)

    async def _sender(self) -> None:
        while True:
            if not self._out:
                if time.monotonic() >= self._play_until:
                    self._drained.set()
                self._out_event.clear()
                try:
                    await asyncio.wait_for(self._out_event.wait(), 0.1)
                except TimeoutError:
                    pass
                continue
            now = time.monotonic()
            if self._play_until < now:
                self._play_until = now
            ahead = self._play_until - now
            if ahead > LEAD_S:
                await asyncio.sleep(min(ahead - LEAD_S, 0.1))
                continue
            chunk = bytes(self._out[:CHUNK_BYTES])
            del self._out[:CHUNK_BYTES]
            self._play_until += len(chunk) / (2 * pcmmod.RATE)
            try:
                await self._send_bytes(chunk)
            except Exception:
                self.closed.set()
                return

    def info(self) -> dict:
        return {"id": self.id, "name": self.name, "state": self.state, "aec": self.aec,
                "connected_at": self.connected_at, "mic_level": round(self.mic_level, 1)}
