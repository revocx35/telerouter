"""The speaker conversation: wake word -> start blip -> listen -> end blip -> Whisper -> agent -> Piper.

Microphone audio of every online speaker (a VirtualSpeaker with a mic device) flows through `mic()`:
  idle / speaking*   -> openWakeWord (wake word starts a turn; *barge-in only with client echo cancelling)
  listening          -> endpointer (Silero VAD), then the utterance goes to Whisper
  ringing            -> openWakeWord (the wake word answers the call)
  call               -> the SIP call, plus openWakeWord (the wake word hangs up)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from typing import TYPE_CHECKING

from ..agents.runtime import AgentError, Source
from ..media import pcm as pcmmod
from .speaker import VirtualSpeaker
from .speech import SpeechError, WakeStream
from .live import LiveTranscriber
from .vad import MAX_CONTINUATIONS, EndpointConfig, Endpointer, continuation, looks_unfinished

if TYPE_CHECKING:
    from ..engine import Engine

log = logging.getLogger("telerouter.voice")


def speakable(text: str, limit: int = 900) -> str:
    """Agent output -> something a TTS voice can read (no markdown, code or URLs)."""
    t = text or ""
    t = re.sub(r"```.*?```", " (code omitted) ", t, flags=re.S)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", t)
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"https?://\S+", "a link", t)
    t = re.sub(r"^\s{0,3}#{1,6}\s*", "", t, flags=re.M)
    t = re.sub(r"^\s*[-*+]\s+", "", t, flags=re.M)
    t = re.sub(r"^\s*\d+[.)]\s+", "", t, flags=re.M)
    t = re.sub(r"[*_~|>#]+", " ", t)
    t = re.sub(r"[\U0001F000-\U0001FFFF☀-➿]", "", t)
    t = " ".join(t.split())
    if len(t) > limit:
        cut = t[:limit]
        end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
        t = (cut[: end + 1] if end > limit // 2 else cut) + " That's the short version."
    return t.strip()


def sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+", text)
    out, buf = [], ""
    for p in parts:
        buf = f"{buf} {p}".strip()
        if len(buf) > 40:
            out.append(buf)
            buf = ""
    if buf:
        out.append(buf)
    return out


# a phone and a speaker that heard the same "Hey Jarvis" start their turns within this many seconds
SAME_WAKE_S = 4.0
# ... or later, while the device that answered is still on that turn (listening/thinking): a phone opens its
# connection only once it is reachable (seconds on mobile data) and the owner saw both answer 7-18 s apart (0.32.1)
LATE_WAKE_S = 20.0
# a phone that stood down: its words, recognised on the phone, can still arrive this long after (they are dropped)
STOOD_DOWN_S = 30.0
# a phone with its own speech recognition may still be reading the answer aloud when telerouter listens again
DEVICE_GRACE_S = 120.0
MAX_UTTERANCE_CHARS = 2000


class VoiceAssistant:
    def __init__(self, engine: "Engine"):
        self.engine = engine
        self.wake: dict[str, WakeStream] = {}
        self._listeners: dict[str, Endpointer] = {}
        self._listen_done: dict[str, asyncio.Event] = {}
        # one "Hey Jarvis", several devices: the highest in Voice -> "Who answers" (`wake_order`; unlisted: phones
        # first) answers, the others stand down (see _claim)
        self._wakes: dict[str, float] = {}            # speaker id -> when it claimed the last "Hey Jarvis"
        self._stood_down: dict[str, float] = {}       # phone speaker id -> when it was told to stand down
        # phones that recognise speech themselves (hello "stt": "device") answer a listen with an utterance
        self._utterances: dict[str, asyncio.Future] = {}

    # -- speaker lifecycle -------------------------------------------------------------------------------
    def attach(self, conn: VirtualSpeaker) -> None:
        names = self.wake_words(conn)
        ws = WakeStream(self.engine.settings.wake_uri, names, lambda n: self._on_wake(conn, n), conn.name)
        self.wake[conn.id] = ws
        conn.wake_stream = ws
        ws.start()
        conn.on_mic = lambda pcm: self.mic(conn, pcm)

    def detach(self, conn: VirtualSpeaker) -> None:
        ws = self.wake.get(conn.id)
        if ws and ws is conn.wake_stream:
            del self.wake[conn.id]
            asyncio.create_task(ws.stop())
        self._listeners.pop(conn.id, None)
        fut = self._utterances.pop(conn.id, None)
        if fut and not fut.done():
            fut.cancel()

    def wake_words(self, conn: VirtualSpeaker) -> list[str]:
        return conn.cfg.wake_words or self.engine.store.config.voice.wake_words

    def refresh_wake_words(self) -> None:
        for cid, ws in self.wake.items():
            conn = self.engine.speakers.get(cid)
            if conn:
                ws.set_names(self.wake_words(conn))

    def reset_wake(self, conn: VirtualSpeaker) -> None:
        ws = self.wake.get(conn.id)
        if ws:
            ws.reset()

    # -- audio routing ---------------------------------------------------------------------------------------
    def mic(self, conn: VirtualSpeaker, pcm: bytes) -> None:
        st = conn.state
        ep = self._listeners.get(conn.id)
        if st == "listening" and ep is not None:
            if ep.feed(pcm):
                ev = self._listen_done.get(conn.id)
                if ev:
                    ev.set()
            return
        if st == "call":
            self.engine.calls.speaker_mic(conn, pcm)
        wake_ok = st in ("idle", "ringing", "call") or (st == "speaking" and conn.aec)
        feed = wake_ok and not (st == "idle" and conn.playing and not conn.aec)
        ws = self.wake.get(conn.id)
        if not ws:
            return
        if feed:
            if not conn.wake_fed:
                # feeding resumes after a pause: start a fresh detection, or the wake word that began
                # the last turn (still in the model's window) would fire again
                ws.reset()
            ws.feed(pcm)
        conn.wake_fed = feed

    def _on_wake(self, conn: VirtualSpeaker, name: str) -> None:
        st = conn.state
        log.info("wake word %s on %s (%s)", name, conn.name, st)
        if st == "ringing":
            self.engine.calls.answer_on_speaker(conn)
            return
        if st == "call":
            s = conn.call_session
            if s:
                asyncio.create_task(self.engine.calls.hangup(s, "hung up by voice"))
            return
        if st in ("idle", "speaking") and self._other_call(conn):
            log.info("wake word on %s ignored: a phone call is going on", conn.name)
            return
        if st not in ("idle", "speaking") or (st == "speaking" and not (conn.aec and conn.busy_task)):
            return
        if not self._claim(conn):
            return
        if st == "speaking":
            conn.busy_task.cancel()
            conn.flush()
        self.start_turn(conn)

    def _other_call(self, conn: VirtualSpeaker) -> bool:
        if self.engine.store.config.voice.wake_during_calls:
            return False
        return any(s.state != "ended" and s.client_id != conn.id for s in self.engine.calls.active())

    def start_turn(self, conn: VirtualSpeaker, cue: bool = True, text: str | None = None) -> None:
        """Start a voice turn. cue=False: the device already played its own start sound (the phone app after
        its on-device wake word) and streams what was said right after it, so listening starts at once and
        no audio is lost waiting for the task to run. text: the device recognised the words itself
        (an utterance), so the turn starts with the agent."""
        if not conn.has_mic or (conn.busy_task and not conn.busy_task.done()):
            return
        if (text is not None or not cue) and (self._dropped(conn) or not self._claim(conn)):
            return
        if text is not None:
            conn.phone_request = self.is_phone(conn)
            conn.busy_task = asyncio.create_task(self._turn(conn, False, first_text=text))
            return
        if not cue:
            conn.flush()
            conn.set_state("listening")
            self._listeners[conn.id] = Endpointer(self._endpoint_cfg(None))
        conn.busy_task = asyncio.create_task(self._turn(conn, cue))

    def phone_woke(self, phone: VirtualSpeaker) -> None:
        """A phone that recognises speech itself started listening on its own (its wake word or a tap): it opens
        its connection (hello) or sends "wake" at that moment, while its words reach telerouter only once they
        are recognised, seconds later. Who answers is decided now, while a speaker the same "Hey Jarvis" woke
        is still listening (see _claim)."""
        if phone.has_mic and phone.state in ("idle", "speaking", "listening"):
            self._claim(phone)

    # -- one "Hey Jarvis", several devices --------------------------------------------------------------------
    def is_phone(self, conn: VirtualSpeaker) -> bool:
        if conn.device_stt:
            return True
        client = getattr(conn.mic_dev, "client", None)
        return str(getattr(client, "platform", "") or "").lower().startswith("android")

    def _rank(self, conn: VirtualSpeaker) -> tuple[int, int]:
        """Smaller answers first: the Voice settings' order, then phones, then the other speakers."""
        order = self.engine.store.config.voice.wake_order
        if conn.id in order:
            return (0, order.index(conn.id))
        return (1, 0 if self.is_phone(conn) else 1)

    def _claim(self, conn: VirtualSpeaker) -> bool:
        """conn heard "Hey Jarvis" (or a phone says it did). True: it answers. Devices that claimed the same phrase
        (see _same_wake) stand down if they rank lower; if one ranks higher, or the same and was first, conn
        stands down instead."""
        now = time.monotonic()
        for sid, at in list(self._wakes.items()):
            if not self._same_wake(sid, now - at):
                self._wakes.pop(sid, None)
        if conn.id in self._wakes:                     # the same wake again (e.g. a phone's hello, then "wake")
            return True
        mine = self._rank(conn)
        for sid in self._wakes:
            other = self.engine.speakers[sid]
            if self._rank(other) <= mine:
                log.info("wake word on %s ignored: %s heard it too and answers", conn.name, other.name)
                self._stand_down(conn, other)
                return False
        for sid in list(self._wakes):
            other = self.engine.speakers[sid]
            log.info("%s heard the wake word too: %s answers", other.name, conn.name)
            self._stand_down(other, conn)
            self._wakes.pop(sid, None)
        self._wakes[conn.id] = now
        self._stood_down.pop(conn.id, None)
        return True

    def _same_wake(self, sid: str, age: float) -> bool:
        """Does a claim made `age` seconds ago still cover a new "Hey Jarvis"? Within SAME_WAKE_S always; up to
        LATE_WAKE_S while that device is still listening to / thinking about what it heard."""
        vs = self.engine.speakers.get(sid)
        if vs is None:
            return False
        if age <= SAME_WAKE_S:
            return True
        busy = vs.busy_task is not None and not vs.busy_task.done()
        return age <= LATE_WAKE_S and busy and vs.state in ("listening", "thinking")

    def _stand_down(self, loser: VirtualSpeaker, winner: VirtualSpeaker) -> None:
        if loser.device_stt:
            # the phone listens and recognises by itself: tell it to stop (app 0.3.3) and drop its words if they come
            self._stood_down[loser.id] = time.monotonic()
            dev = loser.mic_dev
            if dev is not None and hasattr(dev, "send_json"):
                asyncio.create_task(dev.send_json({"type": "stand_down", "by": winner.name}))
        if loser.state in ("listening", "thinking") and loser.busy_task and not loser.busy_task.done():
            loser.busy_task.cancel()
            loser.flush()

    def _dropped(self, conn: VirtualSpeaker) -> bool:
        """A phone that stood down for this "Hey Jarvis": what it sends now belongs to it and is dropped."""
        at = self._stood_down.get(conn.id)
        if at is None:
            return False
        if time.monotonic() - at > STOOD_DOWN_S:
            self._stood_down.pop(conn.id, None)
            return False
        log.info("[%s] stood down for another device: its request is dropped", conn.name)
        return True

    def _name(self, sid: str) -> str:
        vs = self.engine.speakers.get(sid)
        return vs.name if vs else sid

    # -- one conversation turn ------------------------------------------------------------------------------
    def utterance(self, conn: VirtualSpeaker, text: str) -> bool:
        """What a phone recognised itself (on-device speech recognition). It answers the listen that is waiting
        for it (a follow-up, an agent's question), or starts a turn when the speaker is idle. "" = nothing
        was said. False: nothing to answer and the speaker is busy (the phone cancels first)."""
        fut = self._utterances.get(conn.id)
        if fut is not None and not fut.done():
            fut.set_result(text)
            return True
        if not text or conn.state != "idle" or (conn.busy_task and not conn.busy_task.done()):
            return False
        if self._dropped(conn):
            return True
        log.info("[%s] utterance from the device", conn.name)
        self.start_turn(conn, text=text)
        return True

    async def _turn(self, conn: VirtualSpeaker, cue: bool = True, first_text: str | None = None) -> None:
        e = self.engine
        try:
            follow = True
            first = True
            while follow:
                follow = False
                if first and first_text is not None:
                    text = self._heard(conn, first_text)
                else:
                    text = await self.listen(conn, None if first else 5.0, cue=cue or not first)
                first = False
                if text is None:
                    return
                if not text:
                    conn.cue(pcmmod.cue("error", e.store.config.voice.beep_volume))
                    await conn.drained()
                    return
                conn.phone_request = self.is_phone(conn)
                try:
                    reply = await self._ask_agent(conn, text)
                finally:
                    conn.phone_request = False
                if conn.closed.is_set():
                    return
                if reply is None or conn.state in ("call", "ringing"):
                    return
                await self.speak(conn, reply)
                follow = e.store.config.voice.follow_up and conn.state == "idle"
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("voice turn on %s failed", conn.name)
        finally:
            conn.phone_request = False
            if not conn.closed.is_set():
                self._listeners.pop(conn.id, None)
                if conn.state not in ("call", "ringing"):
                    conn.set_state("idle")
                self.reset_wake(conn)

    def _endpoint_cfg(self, start_timeout: float | None) -> EndpointConfig:
        v = self.engine.store.config.voice
        return EndpointConfig(start_timeout_ms=int((start_timeout or v.listen_timeout) * 1000),
                              end_silence_ms=v.end_silence_ms, max_ms=int(v.max_utterance * 1000),
                              threshold=v.vad_threshold)

    async def listen(self, conn: VirtualSpeaker, start_timeout: float | None = None, cue: bool = True) -> str | None:
        """Blip, record one utterance, blip, transcribe. None: nothing was said. cue=False: start_turn already
        set up the endpointer (the device played its own start sound)."""
        e = self.engine
        v = e.store.config.voice
        if conn.device_stt and (cue or conn.id not in self._listeners):
            # (a talk with cue false still streams audio: the phone's recogniser wasn't usable this time)
            return await self._listen_device(conn, start_timeout)
        conn.prepare()                 # a Cast output launches its receiver while the person talks
        first = self._listeners.get(conn.id) if not cue else None
        if first is None:
            conn.flush()
            conn.set_state("listening")
            conn.cue(pcmmod.cue("start", v.beep_volume))
            await conn.drained(0.05)
            first = Endpointer(self._endpoint_cfg(start_timeout))
        cfg = self._endpoint_cfg(start_timeout)

        async def record(ep: Endpointer, wait: float) -> Endpointer:
            ev = asyncio.Event()
            self._listen_done[conn.id] = ev
            self._listeners[conn.id] = ep
            if ep.result:                   # it already ended on the audio that came before
                return ep
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(ev.wait(), wait)
            return ep

        lang, names = v.language, e.contact_names()
        show = conn.partial if conn.wants_partial else None
        live = LiveTranscriber(e.speech, first, lang, names, on_partial=show)
        lives = [live]
        try:
            ep = await record(first, v.max_utterance + v.listen_timeout + 5)
            if ep.result == "timeout" or not ep.started:
                conn.set_state("idle")
                return None
            audio = bytes(ep.audio)
            t0 = time.monotonic()
            for rounds in range(MAX_CONTINUATIONS + 1):
                # keep recording while Whisper works: a pause is not always the end of the sentence
                more = continuation(cfg)
                nxt = LiveTranscriber(e.speech, more, lang, names, prefix=audio, on_partial=show)
                lives.append(nxt)
                waiter = asyncio.create_task(record(more, v.max_utterance + 5))
                try:
                    text = await live.final()
                except SpeechError as ex:
                    waiter.cancel()
                    log.warning("speech-to-text failed: %s", ex)
                    await self.say_error(conn, "Speech recognition is not available.")
                    return ""
                if rounds == MAX_CONTINUATIONS or not (looks_unfinished(text) or more.started):
                    waiter.cancel()
                    break
                more = await waiter
                if not more.started:
                    break
                log.info("[%s] the sentence went on after a pause (%s)", conn.name, text[-40:])
                audio += bytes(more.audio)
                live = nxt
        finally:
            for lt in lives:
                lt.close()
            self._listeners.pop(conn.id, None)
            self._listen_done.pop(conn.id, None)
        conn.set_state("thinking")
        conn.cue(pcmmod.cue("end", v.beep_volume))
        log.info("[%s] heard (%.1f s audio, %.2f s stt%s): %s", conn.name, len(audio) / 32000,
                 time.monotonic() - t0, ", early" if live.early_used else "", text)
        conn.last_text = text
        conn.transcript("user", text)
        return text

    def _heard(self, conn: VirtualSpeaker, text: str) -> str:
        text = " ".join(text.split())[:MAX_UTTERANCE_CHARS]
        conn.set_state("thinking")
        log.info("[%s] heard (on the device): %s", conn.name, text)
        conn.last_text = text
        conn.transcript("user", text)
        return text

    async def _listen_device(self, conn: VirtualSpeaker, start_timeout: float | None) -> str | None:
        """The phone listens with its own speech recognition: it plays its own start sound, may still be
        reading the last answer aloud, and sends the words (or "" for nothing). The wait is long for that."""
        v = self.engine.store.config.voice
        fut = asyncio.get_running_loop().create_future()
        old = self._utterances.get(conn.id)
        if old is not None and not old.done():
            old.cancel()
        self._utterances[conn.id] = fut
        conn.flush()
        conn.set_state("listening")
        try:
            text = await asyncio.wait_for(fut, (start_timeout or v.listen_timeout) + v.max_utterance + DEVICE_GRACE_S)
        except TimeoutError:
            text = ""
        finally:
            if self._utterances.get(conn.id) is fut:
                del self._utterances[conn.id]
        if not text.strip():
            conn.set_state("idle")
            return None
        return self._heard(conn, text)

    async def _ask_agent(self, conn: VirtualSpeaker, text: str) -> str | None:
        e = self.engine
        agent = e.store.agent_for_speaker(conn.cfg)
        route = conn.route
        if route is not None and route.expired():
            conn.route = route = None
        if route is not None:
            from ..agents.machine import is_exit
            if is_exit(text, agent.name if agent else ""):
                conn.route = None
                return f"Back to {agent.name if agent else 'your assistant'}."
            conn.set_state("thinking")
            ticker = asyncio.create_task(self._think_ticks(conn))
            try:
                reply = await self._quiet_wait(conn, e.ask_route(route, text, f"{conn.name} speaker"))
            finally:
                ticker.cancel()
            if reply is not None:
                conn.last_reply = reply
            return reply
        rt = e.agents.get(agent.id) if agent else None
        if not agent or not rt:
            await self.say_error(conn, "No assistant is set up yet.")
            return None
        conn.set_state("thinking")
        ticker = asyncio.create_task(self._think_ticks(conn))

        async def note(msg: str) -> None:
            line = f"{agent.name} needs you at the terminal: {msg}"
            if not conn.speaks_answers:          # a phone that reads answers itself (or shows text only)
                conn.transcript("assistant", line)
                return
            conn.play(await e.speech.synthesize_all(speakable(line), e.store.config.voice.tts_voice))
        try:
            kind = "phone app" if getattr(conn.mic_dev, "phone_contacts", None) else "speaker"
            src = Source("speaker", f"{conn.name} {kind}" + (f" in {conn.cfg.room}" if conn.cfg.room else ""),
                         speaker_id=conn.id)
            reply = await self._quiet_wait(conn, rt.ask(text, src, on_note=note))
        except AgentError as ex:
            log.warning("[%s] agent: %s", conn.name, ex)
            reply = f"Sorry, {ex}."
        finally:
            ticker.cancel()
        if reply is not None:
            conn.last_reply = reply
        return reply

    async def _quiet_wait(self, conn: VirtualSpeaker, coro) -> str | None:
        """During quiet hours a long task is not answered on the speaker: stop waiting (and ticking) after
        long_task_minutes and stay silent; the agent keeps working. None = say nothing."""
        q = self.engine.quiet
        if not q.active():
            return await coro
        try:
            return await asyncio.wait_for(coro, q.cfg.long_task_minutes * 60)
        except TimeoutError:
            log.info("[%s] quiet hours: the answer takes longer than %d min - it won't be spoken",
                     conn.name, q.cfg.long_task_minutes)
            return None

    def ticks_on(self, conn: VirtualSpeaker) -> bool:
        pref = conn.cfg.thinking_cue
        return self.engine.store.config.voice.thinking_cue if pref == "default" else pref == "on"

    async def _think_ticks(self, conn: VirtualSpeaker) -> None:
        v = self.engine.store.config.voice
        if not self.ticks_on(conn):
            return
        tick = pcmmod.cue("think", v.beep_volume)
        while True:
            await asyncio.sleep(3.0)
            if conn.closed.is_set():
                return
            if conn.state == "thinking" and not conn.playing:
                conn.cue(tick)

    async def speak(self, conn: VirtualSpeaker, text: str) -> None:
        """Say `text` on the speaker (sentence by sentence, so it starts quickly)."""
        e = self.engine
        shown = text
        text = speakable(text)
        if not text:
            return
        conn.transcript("assistant", shown, say=text)
        conn.set_state("speaking")
        try:
            for part in (sentences(text) if conn.speaks_answers else []):
                async for chunk in e.speech.synthesize(part, e.store.config.voice.tts_voice):
                    conn.play(chunk)
            await conn.drained(0.1)
        except SpeechError as ex:
            log.warning("text-to-speech failed: %s", ex)
            conn.cue(pcmmod.cue("error", e.store.config.voice.beep_volume))
            await conn.drained()
        finally:
            if conn.state == "speaking":
                conn.set_state("idle")

    async def say_error(self, conn: VirtualSpeaker, text: str) -> None:
        with contextlib.suppress(Exception):
            await self.speak(conn, text)
            return
        conn.cue(pcmmod.cue("error", self.engine.store.config.voice.beep_volume))

    # -- used by MCP tools -------------------------------------------------------------------------------------
    async def announce(self, conn: VirtualSpeaker, text: str) -> None:
        if conn.state in ("call", "ringing", "listening"):
            raise RuntimeError(f"{conn.name} is busy ({conn.state})")
        await self.speak(conn, text)

    async def ask_speaker(self, conn: VirtualSpeaker, question: str, timeout: float) -> str:
        if not conn.has_mic:
            raise RuntimeError(f"{conn.name} has no microphone")
        if conn.state not in ("idle", "thinking", "speaking"):
            raise RuntimeError(f"{conn.name} is busy ({conn.state})")
        await self.speak(conn, question)
        try:
            text = await self.listen(conn, timeout)
        finally:
            if conn.state in ("thinking", "listening"):
                conn.set_state("idle")
        return text or ""
