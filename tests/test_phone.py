"""The phone app's side of the speaker protocol: a turn started by the device's own wake word, transcripts."""

import asyncio
import json
import wave
from types import SimpleNamespace

from telerouter.models import Client, Config, Speaker
from telerouter.voice.assistant import VoiceAssistant
from telerouter.voice.client_conn import ClientConn
from telerouter.voice.speaker import VirtualSpeaker

from .conftest import FIXTURES


def phone(wants_text=True):
    sent_text, sent_bytes = [], []

    async def st(t):
        sent_text.append(json.loads(t))

    async def sb(b):
        sent_bytes.append(b)
    dev = ClientConn(Client(id="0000000f", name="Phone"), sb, st)
    dev.wants_text = wants_text
    dev._texts = sent_text
    vs = VirtualSpeaker(Speaker(id="0000000f", name="Phone", mic="0000000f", output="client:0000000f"), dev, dev)
    return vs, dev, sent_text, sent_bytes


def assistant(heard="Turn on the light."):
    async def transcribe(audio, language, names):
        transcribe.audio = audio
        return heard
    eng = SimpleNamespace(store=SimpleNamespace(config=Config()), speech=SimpleNamespace(transcribe=transcribe),
                          calls=SimpleNamespace(active=lambda: []), contact_names=lambda: [])
    va = VoiceAssistant(eng)
    return va, transcribe


async def test_a_turn_started_on_the_phone_keeps_the_audio_sent_right_after_it():
    vs, dev, texts, played = phone()
    va, transcribe = assistant()
    spoken = []

    async def ask(conn, text):
        return "Done, the light is on."

    async def speak(conn, text):
        spoken.append(text)
    va._ask_agent, va.speak = ask, speak
    va.start_turn(vs, cue=False)
    assert vs.state == "listening"                       # at once: no server beep, no waiting for the task
    with wave.open(str(FIXTURES / "speech.wav")) as w:
        speech = w.readframes(w.getnframes())
    for i in range(0, len(speech) + 48000, 640):          # sent before the turn's task ever ran
        va.mic(vs, speech[i:i + 640] or bytes(640))
    await asyncio.wait_for(vs.busy_task, 10)
    assert len(transcribe.audio) > 32000                  # the whole utterance reached speech recognition
    assert spoken == ["Done, the light is on."]
    assert {"type": "transcript", "role": "user", "text": "Turn on the light."} in texts
    starts = [t for t in texts if t.get("type") == "state"]
    assert starts[0] == {"type": "state", "state": "listening"}
    # no start blip was played by the server (the phone played its own); the end blip still is
    assert len(played) == 0 or all(len(b) < 32000 for b in played)


async def test_a_screen_shows_the_words_while_they_are_spoken():
    vs, dev, texts, _ = phone()
    dev.wants_partial = True                              # hello "partial": true (a smart display)
    va, transcribe = assistant()

    async def live(audio, language):
        await asyncio.sleep(0)
        return f"Turn on {len(audio)}"
    va.engine.speech.transcribe_live, va.engine.speech.live_available = live, True

    async def ask(conn, text):
        return "Done."

    async def speak(conn, text):
        pass
    va._ask_agent, va.speak = ask, speak
    va.start_turn(vs, cue=False)
    with wave.open(str(FIXTURES / "speech.wav")) as w:
        speech = w.readframes(w.getnframes())
    for i in range(0, len(speech) + 48000, 640):
        va.mic(vs, speech[i:i + 640] or bytes(640))
        await asyncio.sleep(0)                            # real frames arrive 20 ms apart
    await asyncio.wait_for(vs.busy_task, 10)
    await asyncio.sleep(0.01)
    kinds = [t["type"] for t in texts if t["type"] in ("partial", "transcript")]
    assert kinds[0] == "partial" and "transcript" in kinds
    final = kinds.index("transcript")
    assert "partial" not in kinds[final:]                 # nothing live after the final words
    assert texts[[i for i, t in enumerate(texts) if t["type"] == "transcript"][0]]["text"] == "Turn on the light."
    # a device that did not ask gets no live words, and nothing runs the live model for it
    vs2, dev2, texts2, _ = phone()
    va2, _ = assistant()

    async def no_live(audio, language):
        raise AssertionError("no screen asked for live words")
    va2.engine.speech.transcribe_live, va2.engine.speech.live_available = no_live, True
    va2._ask_agent, va2.speak = ask, speak
    va2.start_turn(vs2, cue=False)
    for i in range(0, len(speech) + 48000, 640):
        va2.mic(vs2, speech[i:i + 640] or bytes(640))
        await asyncio.sleep(0)
    await asyncio.wait_for(vs2.busy_task, 10)
    assert not [t for t in texts2 if t["type"] == "partial"]


async def test_transcripts_only_go_to_devices_that_asked_for_them():
    vs, dev, texts, _ = phone(wants_text=False)
    vs.transcript("assistant", "Hello")
    await asyncio.sleep(0)
    assert not [t for t in texts if t.get("type") == "transcript"]
    vs2, dev2, texts2, _ = phone(wants_text=True)
    vs2.transcript("assistant", "Hello")
    await asyncio.sleep(0)
    assert texts2 == [{"type": "transcript", "role": "assistant", "text": "Hello"}]


def test_device_enrollment_gives_the_android_app_a_setup_link(settings):
    from urllib.parse import parse_qs, urlsplit

    from fastapi.testclient import TestClient

    from telerouter import tls
    from telerouter.web.app import create_app

    from .test_web import setup_admin
    settings.public_url = "https://jarvis.example.org"
    t = tls.ensure(settings.data_dir, ["192.0.2.15"])
    public, _ = create_app(settings, t)
    with TestClient(public, base_url="https://testserver") as c:
        h = {"X-CSRF-Token": setup_admin(c)}
        r = c.post("/api/clients/enroll", json={"name": "Phone"}, headers=h).json()
        u = urlsplit(r["app_link"])
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        assert (u.scheme, u.netloc) == ("telerouter", "setup")
        # the page came through a name telerouter's certificate doesn't cover (a proxy): "server" is that page's
        # address (a public certificate), "lan" an address the own certificate covers (for the pinned CA)
        lan = q.pop("lan")
        assert lan.startswith("https://") and lan.rsplit(":", 1)[1] == str(settings.https_port)
        assert lan[8:].rsplit(":", 1)[0] in t.names
        assert q == {"v": "1", "server": "https://testserver", "ca": r["ca_sha256"], "code": r["code"],
                     "public": "https://jarvis.example.org"}
        assert r["server"] == lan                              # the Linux installer pins too: own address
        # opened with a name the certificate covers: that name is the LAN address as well
        r2 = c.post("/api/clients/enroll", json={"name": "Phone 2"}, headers={**h, "host": "localhost:8443"}).json()
        assert "lan=https%3A%2F%2Flocalhost%3A8443" in r2["app_link"]
        got = c.post("/api/client/enroll", json={"code": q["code"], "platform": "android"}).json()
        assert got["token"].startswith("trc_")
        settings.legacy_setup_lan_only = True
        result = c.post("/api/clients/enroll", json={"name": "Watch"}, headers=h).json()
        link = parse_qs(urlsplit(result["app_link"]).query)
        assert link["server"] == link["lan"] == [lan]
        assert "public" not in link and result["public_url"] == ""
        body = {"code": result["code"], "platform": "wearos"}
        assert c.post("/api/client/enroll", json=body).status_code == 200
        assert c.post("/api/client/enroll", json=body).status_code == 401


def _two_devices():
    phone_vs, _, phone_text, _ = phone()
    phone_vs.mic_dev.client.platform = "android"                  # the app's hello says so
    spk_vs, _, _, spk_played = phone(wants_text=False)
    spk_vs.cfg = Speaker(id="0000000e", name="Raqqa laptop", mic="0000000e", output="client:0000000e")
    spk_vs.id = "0000000e"
    va, _ = assistant()
    va.engine.speakers = {phone_vs.id: phone_vs, spk_vs.id: spk_vs}
    return va, phone_vs, spk_vs


async def test_one_hey_jarvis_two_devices_the_phone_answers():
    import telerouter.voice.assistant as A
    # the speaker reacts first (server-side wake word), the phone's talk arrives a moment later
    va, phone_vs, spk = _two_devices()
    va._on_wake(spk, "hey_jarvis")
    await asyncio.sleep(0.05)
    assert spk.state == "listening"
    va.start_turn(phone_vs, cue=False)
    await asyncio.sleep(0.05)
    assert spk.busy_task.done() and spk.state == "idle"          # the speaker stood down
    assert phone_vs.state == "listening"
    # the other order: the phone first, the speaker's wake word right after is ignored
    va2, phone2, spk2 = _two_devices()
    va2.start_turn(phone2, cue=False)
    va2._on_wake(spk2, "hey_jarvis")
    assert spk2.busy_task is None and spk2.state == "idle"
    # a wake word on the speaker later is a new request: it answers
    va2._wakes = {k: at - A.LATE_WAKE_S - 1 for k, at in va2._wakes.items()}
    va2._on_wake(spk2, "hey_jarvis")
    await asyncio.sleep(0.05)
    assert spk2.state == "listening"
    for t in (phone_vs.busy_task, phone2.busy_task, spk2.busy_task):
        t.cancel()


async def test_a_phone_with_its_own_recognition_wins_when_it_connects_not_when_its_words_arrive():
    # 0.16.0: such a phone sends its words seconds after "Hey Jarvis" (it recognises them first); the speaker that
    # heard the same phrase was past the stand-down window by then and both answered. The phone connects (hello)
    # or says "wake" at the wake word itself, which is when the speaker must stand down.
    va, phone_vs, spk = _two_devices()
    phone_vs.mic_dev.device_stt = True
    va._on_wake(spk, "hey_jarvis")
    await asyncio.sleep(0.05)
    assert spk.state == "listening"
    va.phone_woke(phone_vs)
    await asyncio.sleep(0.05)
    assert spk.busy_task.done() and spk.state == "idle"          # the speaker stood down
    assert phone_vs.state == "idle"                               # the phone's turn starts with its words
    # its words arrive later and start the phone's turn; the speaker stays quiet
    va._ask_agent = lambda conn, text: asyncio.sleep(0, "Done.")

    async def speak(conn, text):
        pass
    va.speak = speak
    assert va.utterance(phone_vs, "Turn on the light.")
    await asyncio.wait_for(phone_vs.busy_task, 5)
    assert spk.state == "idle"
    # the phone first: the speaker's wake word right after the phone connected is ignored
    va2, phone2, spk2 = _two_devices()
    va2.phone_woke(phone2)
    va2._on_wake(spk2, "hey_jarvis")
    assert spk2.busy_task is None and spk2.state == "idle"


async def test_who_answers_follows_the_voice_settings_order():
    import telerouter.voice.assistant as A
    # the speaker is put first: the phone (its own recognition) stands down, whichever woke first
    for phone_first in (False, True):
        va, phone_vs, spk = _two_devices()
        phone_vs.mic_dev.device_stt = True
        sent = phone_vs.mic_dev                                   # the phone's messages: phone()'s list
        va.engine.store.config.voice.wake_order = [spk.id]
        if phone_first:
            va.phone_woke(phone_vs)
            va._on_wake(spk, "hey_jarvis")
        else:
            va._on_wake(spk, "hey_jarvis")
            va.phone_woke(phone_vs)
        await asyncio.sleep(0.05)
        assert spk.state == "listening", phone_first             # the speaker answers
        texts = sent._texts
        assert {"type": "stand_down", "by": spk.name} in texts    # the app closes its sheet
        # the phone's words still arrive a few seconds later: dropped, no second turn
        assert va.utterance(phone_vs, "Turn on the light.") is True
        assert phone_vs.busy_task is None and phone_vs.state == "idle"
        # a new "Hey Jarvis" on the phone later (nothing else heard it) is its own request again
        va._wakes = {k: at - A.LATE_WAKE_S - 1 for k, at in va._wakes.items()}
        va.phone_woke(phone_vs)
        assert not va._dropped(phone_vs)
        spk.busy_task.cancel()
    # two speakers: the one ranked first answers, the other stands down
    va, _, spk = _two_devices()
    other, _, _, _ = phone(wants_text=False)
    other.cfg = Speaker(id="0000000d", name="Kitchen", mic="0000000d", output="client:0000000d")
    other.id = "0000000d"
    va.engine.speakers[other.id] = other
    va.engine.store.config.voice.wake_order = [other.id, spk.id]
    va._on_wake(spk, "hey_jarvis")
    await asyncio.sleep(0.05)
    va._on_wake(other, "hey_jarvis")
    await asyncio.sleep(0.05)
    assert other.state == "listening" and spk.state == "idle"
    other.busy_task.cancel()
    # unlisted speakers: the first one keeps it (both used to answer)
    va, _, spk = _two_devices()
    va.engine.speakers[other.id] = other
    other.busy_task = None
    va._on_wake(spk, "hey_jarvis")
    va._on_wake(other, "hey_jarvis")
    await asyncio.sleep(0.05)
    assert spk.state == "listening" and other.busy_task is None
    spk.busy_task.cancel()


async def test_a_phone_that_connects_seconds_late_still_stands_down():
    import telerouter.voice.assistant as A
    # 0.32.1: on prod the phone (mobile data) connected 7 s and sent its words 18 s after the iMac heard the same
    # "Hey Jarvis"; the 4 s window had passed and both answered although the iMac was ranked first
    for late in ("hello", "talk", "words"):
        va, phone_vs, spk = _two_devices()
        phone_vs.mic_dev.device_stt = late != "talk"
        va.engine.store.config.voice.wake_order = [spk.id, phone_vs.id]
        va._on_wake(spk, "hey_jarvis")
        await asyncio.sleep(0.05)
        va._wakes = {k: at - A.SAME_WAKE_S - 3 for k, at in va._wakes.items()}   # 7 s later, still listening
        if late == "hello":
            va.phone_woke(phone_vs)
            assert va.utterance(phone_vs, "Turn all of the lights off.") is True
            assert phone_vs.busy_task is None
        elif late == "talk":
            va.start_turn(phone_vs, cue=False)
            assert phone_vs.busy_task is None and phone_vs.state == "idle"
        else:
            assert va.utterance(phone_vs, "Turn all of the lights off.") is True
            assert phone_vs.busy_task is None
        assert spk.state == "listening", late
        spk.busy_task.cancel()
    # ranked the other way, the late phone wins and the speaker still listening stops
    va, phone_vs, spk = _two_devices()
    va.engine.store.config.voice.wake_order = [phone_vs.id, spk.id]
    va._on_wake(spk, "hey_jarvis")
    await asyncio.sleep(0.05)
    va._wakes = {k: at - A.SAME_WAKE_S - 3 for k, at in va._wakes.items()}
    va.start_turn(phone_vs, cue=False)
    await asyncio.sleep(0.05)
    assert spk.busy_task.done() and spk.state == "idle" and phone_vs.state == "listening"
    phone_vs.busy_task.cancel()
    # the speaker done with that turn (idle again): a phone's "Hey Jarvis" 7 s later is a new request
    va, phone_vs, spk = _two_devices()
    va.engine.store.config.voice.wake_order = [spk.id, phone_vs.id]
    va._on_wake(spk, "hey_jarvis")
    await asyncio.sleep(0.05)
    spk.busy_task.cancel()
    await asyncio.sleep(0.05)
    va._wakes = {k: at - A.SAME_WAKE_S - 3 for k, at in va._wakes.items()}
    va.start_turn(phone_vs, cue=False)
    assert phone_vs.state == "listening"
    phone_vs.busy_task.cancel()


def test_the_who_answers_order_is_validated():
    import pytest
    from pydantic import ValidationError

    from telerouter.models import VoiceSettings
    assert VoiceSettings(wake_order=["a1", "a1", "b2"]).wake_order == ["a1", "b2"]
    with pytest.raises(ValidationError):
        VoiceSettings(wake_order=["../x"])


def test_the_phone_says_hello_and_wake_and_the_speaker_stands_down(settings):
    from fastapi.testclient import TestClient

    from telerouter import tls
    from telerouter.web.app import create_app

    from .test_web import setup_admin
    public, _ = create_app(settings, tls.ensure(settings.data_dir, []))
    with TestClient(public, base_url="https://testserver") as c:
        h = {"X-CSRF-Token": setup_admin(c)}
        code = c.post("/api/clients/enroll", json={"name": "Zfold"}, headers=h).json()["code"]
        got = c.post("/api/client/enroll", json={"code": code, "platform": "android"}).json()
        va = c.app.state.engine.voice
        woke = []
        va.phone_woke = lambda vs: woke.append(vs.id)
        with c.websocket_connect("/ws/client", headers={"X-Telerouter-Token": got["token"]}) as ws:
            json.loads(ws.receive_text())
            ws.send_text(json.dumps({"type": "hello", "version": "0.3.2", "platform": "android",
                                     "transcript": True, "speech": False, "stt": "device"}))
            ws.send_text(json.dumps({"type": "wake"}))
            ws.send_text(json.dumps({"type": "pong"}))
            import time
            for _ in range(50):
                if len(woke) == 2:
                    break
                time.sleep(0.02)
            assert len(woke) == 2
        # a speaker client (no on-device recognition) connecting is no wake word
        woke.clear()
        code = c.post("/api/clients/enroll", json={"name": "Desk"}, headers=h).json()["code"]
        got = c.post("/api/client/enroll", json={"code": code, "platform": "linux"}).json()
        with c.websocket_connect("/ws/client", headers={"X-Telerouter-Token": got["token"]}) as ws:
            json.loads(ws.receive_text())
            ws.send_text(json.dumps({"type": "hello", "version": "0.16.1", "platform": "linux"}))
            ws.send_text(json.dumps({"type": "wake"}))
            ws.send_text(json.dumps({"type": "pong"}))
            time.sleep(0.2)
        assert woke == []


async def test_a_phone_that_wants_text_only_gets_no_speech():
    async def synthesize(text, voice):
        yield b"\x01\x00" * 1600

    for speech, expect_audio in ((False, False), (True, True)):
        vs, dev, texts, played = phone()
        dev.speech = speech
        dev.start()
        va, _ = assistant()
        va.engine.speech.synthesize = synthesize
        await va.speak(vs, "The lights are on.")
        await asyncio.sleep(0.05)
        await dev.close()
        assert {"type": "transcript", "role": "assistant", "text": "The lights are on.",
                "say": "The lights are on."} in texts
        assert bool(played) is expect_audio
        assert vs.state == "idle"


def test_phone_connects_with_the_token_header_behind_a_proxy(settings):
    from fastapi.testclient import TestClient

    from telerouter import tls
    from telerouter.web.app import create_app

    from .test_web import setup_admin
    public, _ = create_app(settings, tls.ensure(settings.data_dir, []))
    with TestClient(public, base_url="https://testserver") as c:
        h = {"X-CSRF-Token": setup_admin(c)}
        code = c.post("/api/clients/enroll", json={"name": "Zfold"}, headers=h).json()["code"]
        got = c.post("/api/client/enroll", json={"code": code, "platform": "android"}).json()
        # Authorization belongs to the proxy (e.g. Authentik); the device token travels in its own header
        with c.websocket_connect("/ws/client", headers={"X-Telerouter-Token": got["token"],
                                                        "Authorization": "Bearer proxy-session"}) as ws:
            cfg = json.loads(ws.receive_text())
            assert cfg["type"] == "config" and cfg["client_id"] == got["client_id"] and cfg["name"] == "Zfold"
            assert "utterance" in cfg["features"] and cfg["language"] == "en"
            assert cfg["assistant"] == ""            # no agent yet; a smart display labels answers with it
            ws.send_text(json.dumps({"type": "hello", "version": "0.2.0", "platform": "android", "aec": False,
                                     "transcript": True, "speech": False, "stt": "device"}))
            ws.send_text(json.dumps({"type": "pong"}))
            conn = None
            for _ in range(50):
                conn = c.app.state.engine.clients.get(got["client_id"])
                if conn is not None and conn.wants_text:
                    break
                import time
                time.sleep(0.02)
            assert conn is not None and conn.wants_text and conn.speech is False and conn.device_stt


# -- speech recognised on the phone (hello "stt": "device", utterance messages) ------------------------------------

def _no_whisper(va):
    async def transcribe(audio, language, names):
        raise AssertionError("Whisper must not run for a phone that recognises speech itself")
    va.engine.speech.transcribe = transcribe


async def test_an_utterance_from_the_phone_starts_a_turn_without_whisper():
    vs, dev, texts, played = phone()
    dev.device_stt = True
    va, _ = assistant()
    _no_whisper(va)
    asked, spoken = [], []

    async def ask(conn, text):
        asked.append(text)
        return "Done, the light is on."

    async def speak(conn, text):
        spoken.append(text)
    va._ask_agent, va.speak = ask, speak
    assert va.utterance(vs, "  Turn on\nthe light. ")
    await asyncio.wait_for(vs.busy_task, 5)
    assert asked == ["Turn on the light."] and spoken == ["Done, the light is on."]
    assert {"type": "transcript", "role": "user", "text": "Turn on the light."} in texts
    assert not played                                     # no server beeps: the phone plays its own sounds
    assert vs.state == "idle"


async def test_an_empty_or_busy_utterance_does_nothing():
    vs, dev, texts, _ = phone()
    dev.device_stt = True
    va, _ = assistant()
    assert not va.utterance(vs, "")                        # nothing said, nothing waiting
    assert vs.busy_task is None
    vs.state = "thinking"
    assert not va.utterance(vs, "Hello")                   # busy: the phone cancels and waits for idle first
    assert vs.busy_task is None


async def test_a_follow_up_waits_for_the_phone_to_finish_reading_and_listen():
    vs, dev, texts, played = phone()
    dev.device_stt = True
    va, _ = assistant()
    _no_whisper(va)
    va.engine.store.config.voice.follow_up = True
    va.engine.store.config.voice.listen_timeout = 2.0
    asked = []

    async def ask(conn, text):
        asked.append(text)
        return "Sure."

    async def speak(conn, text):
        conn.set_state("idle")
    va._ask_agent, va.speak = ask, speak
    va.utterance(vs, "Turn on the light.")
    for _ in range(50):
        await asyncio.sleep(0.01)
        if vs.state == "listening":
            break
    assert vs.state == "listening"                         # follow-up: telerouter waits for the phone
    await asyncio.sleep(2.5)                               # longer than listen_timeout: the phone may still be reading
    assert not vs.busy_task.done()
    assert va.utterance(vs, "And the fan.")
    for _ in range(50):
        await asyncio.sleep(0.01)
        if len(asked) == 2:
            break
    assert asked == ["Turn on the light.", "And the fan."]
    assert va.utterance(vs, "")                            # nothing said after that: the turn ends
    await asyncio.wait_for(vs.busy_task, 5)
    assert vs.state == "idle" and not played


async def test_ask_speaker_on_a_phone_gets_the_recognised_answer():
    vs, dev, texts, _ = phone()
    dev.device_stt = True
    va, _ = assistant()
    _no_whisper(va)

    async def speak(conn, text):
        pass
    va.speak = speak
    task = asyncio.create_task(va.ask_speaker(vs, "Which room?", 10))
    await asyncio.sleep(0.02)
    assert vs.state == "listening"
    va.utterance(vs, "The kitchen.")
    assert await asyncio.wait_for(task, 5) == "The kitchen."


async def test_a_phone_whose_recogniser_failed_can_still_send_audio():
    vs, dev, texts, _ = phone()
    dev.device_stt = True
    va, transcribe = assistant()

    async def ask(conn, text):
        return "Ok."

    async def speak(conn, text):
        pass
    va._ask_agent, va.speak = ask, speak
    va.start_turn(vs, cue=False)                           # talk + audio, as before: Whisper hears it
    with wave.open(str(FIXTURES / "speech.wav")) as w:
        speech = w.readframes(w.getnframes())
    for i in range(0, len(speech) + 48000, 640):
        va.mic(vs, speech[i:i + 640] or bytes(640))
    await asyncio.wait_for(vs.busy_task, 10)
    assert len(transcribe.audio) > 32000



async def test_submitted_phone_request_survives_disconnect_without_replaying_or_speaking():
    from telerouter.engine import Engine

    for immediate in (True, False):
        va, vs, _ = _two_devices()
        eng = va.engine
        eng.voice, eng.casts, eng._tasks = va, {}, set()
        eng.speakers = {vs.id: vs}
        eng._spawn = lambda coro: Engine._spawn(eng, coro)
        vs.mic_dev.device_stt = True
        started, release = asyncio.Event(), asyncio.Event()
        results = []

        async def ask(conn, text):
            started.set()
            await release.wait()
            results.append(text)
            return "Done"

        async def speak(conn, text):
            results.append(text)

        va._ask_agent, va.speak = ask, speak
        assert va.utterance(vs, "Turn on the light")
        task = vs.busy_task
        if not immediate:
            await asyncio.wait_for(started.wait(), 1)
        Engine.sync_speakers(eng, disconnected=vs.mic_dev)
        assert task in eng._tasks
        await asyncio.sleep(0)
        replacement = va._listeners[vs.id] = object()
        release.set()
        await asyncio.wait_for(task, 1)
        assert results == ["Turn on the light"]
        assert va._listeners[vs.id] is replacement
        assert task not in eng._tasks


async def test_explicit_phone_cancel_still_interrupts_submitted_request():
    va, vs, _ = _two_devices()
    started = asyncio.Event()

    async def ask(conn, text):
        started.set()
        await asyncio.Event().wait()

    va._ask_agent = ask
    assert va.utterance(vs, "Turn on the light")
    await asyncio.wait_for(started.wait(), 1)
    vs.busy_task.cancel()
    await asyncio.gather(vs.busy_task, return_exceptions=True)
    assert vs.busy_task.cancelled() and not vs.phone_request
