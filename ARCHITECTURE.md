# Architecture

telerouter is two things in one Docker Compose app:

1. **A smart-speaker manager.** Small clients on Linux/macOS machines stream their microphone to the
   server and play what it sends back. The server listens for a wake word (openWakeWord), records what
   you say (Silero VAD), turns it into text (Whisper), hands it to an **AI agent** (Claude Code or Hermes)
   running in tmux on another machine over SSH, and speaks the answer (Piper).
2. **A voice router.** It is a SIP endpoint: it registers an extension on your PBX, calls **wa2sip**
   (WhatsApp) and **cam2sip** (cameras) directly, takes incoming calls, and bridges any of them to a
   speaker, to the agent, or to another call. The agent drives all of this through telerouter's own
   **MCP server**, and so can any other MCP client ("call my WhatsApp and tell me the build is done").

## 1. Components

```mermaid
flowchart LR
  subgraph lxc["telerouter host (Docker, host networking for SIP/RTP)"]
    app["telerouter (Python/asyncio)<br/>HTTPS :8443 UI + API + /ws/client + /mcp<br/>SIP UDP :5080 · RTP 18000-18199<br/>loopback :47700 (MCP for agent tunnels)"]
    oww["openWakeWord<br/>127.0.0.1:10400"]
    whisper["Whisper (faster-whisper)<br/>127.0.0.1:10300"]
    wlive["Whisper live (tiny)<br/>127.0.0.1:10301"]
    piper["Piper<br/>127.0.0.1:10200"]
  end
  spk1["speaker client<br/>(Linux / macOS)"] -- "wss: mic PCM up / audio down" --> app
  app -- Wyoming --> oww & whisper & wlive & piper
  app -- "SSH (key, pinned host key)<br/>tmux · hooks · reverse tunnel" --> agenthost["agent host<br/>Claude Code / Hermes in tmux"]
  agenthost -. "MCP over the tunnel<br/>127.0.0.1:47801 -> :47700" .-> app
  app -- "SIP/RTP (REGISTER, calls)" --> pbx["PBX (FreePBX)"]
  app -- "HTTPS integration API (pinned cert)<br/>+ direct SIP" --> wa2sip & cam2sip
  other["any MCP client<br/>(token)"] -- "HTTPS /mcp" --> app
```

| Process | Image | Exposed | Notes |
|---|---|---|---|
| telerouter | built here | `0.0.0.0:8443/tcp`, `5080/udp`, `18000-18199/udp`, `127.0.0.1:47700` | host network; uid 1000, read-only root, `cap_drop: ALL` |
| whisper | `rhasspy/wyoming-whisper:3.8.1` | `127.0.0.1:10300` | `small-int8` on CPU by default, `--initial-prompt` from `WHISPER_PROMPT`. Optional `docker-compose.gpu.yml` (enabled with `COMPOSE_FILE` in `.env`) swaps in a locally built CUDA image (`Dockerfile.gpu` of wyoming-faster-whisper, tag `telerouter-whisper-gpu:3.9.1`) running `large-v3-turbo` int8_float16 on an NVIDIA GPU; whisper-live stays on the CPU |
| piper | `rhasspy/wyoming-piper:2.5.2` | `127.0.0.1:10200` | downloads voices on first use into `piper-data/` |
| openwakeword | `rhasspy/wyoming-openwakeword:2.1.0` | `127.0.0.1:10400` | built-in models + `wake-models/*.tflite` |
| browser (optional, profile `browser`) | built here (`browser/`, `ghcr.io/revocx35/telerouter-browser`) | `127.0.0.1:9230` | headful Chromium under Xvfb (sandbox on via `browser/seccomp-chromium.json`), uid 1000, read-only root, `cap_drop: ALL`; a WebSocket relay to its DevTools port that needs the bearer token in `browser-data/shared/token` (§6.3) |

## 2. Code map

```
telerouter/
  __main__.py          two uvicorn servers: public HTTPS app + loopback MCP app
  settings.py          TELEROUTER_* environment
  models.py            pydantic config (Pbx, Integration, Contact, Client, Agent, McpToken, settings)
  store.py             /data/config.json (0600, atomic), history.json
  security.py          argon2id, tokens (stored as SHA-256), TOTP, LoginThrottle, server-side sessions
  sso.py               single sign-on: OpenID Connect code flow + PKCE (e.g. Authentik), allowed users/groups
  tls.py               local CA + server certificate (re-issued when names change; CA stays)
  engine.py            wiring: SIP UA + accounts, agent runtimes, integration clients, contact lookups
  messaging.py         written chat: web page + Telegram bots (pairing, /session, footers), send_message; /data/messages.json
  memory.py            shared memory between agents: messages, status, notes in folders; SQLite /data/memory.db
  scheduler.py         scheduled tasks: due runs, the three targets, the context reminder; /data/tasks.json
  screens.py           smart display screens: the `display` message (layout, VNC credentials, task summaries)
  apisessions.py       Sessions API (/v1): apps start agent sessions with a task; /data/api_sessions.json
  usage.py             Usage page: scans hosts over SSH, SQLite /data/usage.db, windows + sums, subscription limits
  t3threads.py         T3 Code threads on smart screens; t3_watch.py = its watcher that runs ON the host (stdlib only)
  usage_scan.py        the scanner that runs ON the host (stdlib only, sent with `python3 -I -c`), prints token counts
  usage_prices.py      LiteLLM price table (/data/usage-prices.json), own prices, cost of a request
  nowaste.py           no waste tasks: decides when parked tasks start on the rest of a subscription's week
  cron.py              next run of a schedule (daily times, interval, once, 5-field cron)
  mcp.py               MCP server (Streamable HTTP, JSON responses, tools only)
  gateway.py           MCP gateway: client of external MCP servers, re-serves their tools on /mcp as <name>__<tool>
  gmail.py             Gmail: Google OAuth (code + PKCE) for the owner's accounts, Gmail REST client (RestMail), gmail_* MCP tools
  gmail_imap.py        Gmail with an app password instead: IMAP (X-GM-EXT-1) + SMTP backend (ImapMail), same tools
  classroom.py         Google Classroom (read-only + draft attachments): OAuth with Gmail's client + callback, Classroom REST client, classroom_* tools;
                       or (kind "browser") pages of classroom.google.com read through the built-in browser
  browser.py           the built-in Google browser: minimal CDP client (screen, input, sign-out, read a page as text + links)
browser/               the telerouter-browser image: Dockerfile, relay.py (Xvfb + Chromium supervisor, token-checked CDP relay)
  voice/
    client_conn.py     one speaker device connection (client): paced audio out, mic in, state
    speaker.py         VirtualSpeaker: a mic device + an output device; play/cue/live routing
    cast.py            Google Cast outputs: Cast v2 control (TLS :8009), mDNS discovery, plain-HTTP media listener
    assistant.py       wake -> listen -> STT -> agent -> TTS turn; mic routing; speakable()
    speech.py          Wyoming clients (Whisper, Piper, openWakeWord WakeStream)
    vad.py             Silero endpointing
    live.py            LiveTranscriber: Whisper starts at the first pause; live words for screens
  agents/
    ssh.py             telerouter's SSH key, host-key fetch/pin, connect
    drivers.py         Claude Code / Hermes: files, launch script, hook script, Hermes config edit
    runtime.py         AgentRuntime: SSH, reverse tunnel, tmux session, ask(), event tail
  router/
    calls.py           CallManager + CallSession (speaker / agent / mcp / bridge modes), inbound routing
    sipaudio.py        G.711 8 kHz <-> 16 kHz PCM, paced RTP, prompts, DTMF
    integrations.py    wa2sip/cam2sip integration API client (pinned TLS)
  sip/, media/         SIP stack + RTP/G.711/DTMF shared with wa2sip and cam2sip (MIT, same author)
  web/app.py           FastAPI: auth, admin API, /ws/client, client installer, /mcp
  web/static/          vanilla JS SPA (no build step, no inline script/style: strict CSP)
client/                telerouter-client (Python >= 3.9): enroll, run, devices, test-audio; install.sh;
                       display.py = the smart display page (loopback HTTP + Server-Sent Events);
                       vnc.py = view-only VNC (RFB) viewer, camera.py = RTSP camera viewer (ffmpeg)
tests/                 pytest (auth paths, MCP, agents, SIP, TLS, voice, client)
tools/                 sip_phone.py (scriptable SIP phone), fake-agent/ (sshd + fake claude for tests)
```

## 3. Speakers

A **speaker** (`models.Speaker`, runtime `voice/speaker.py: VirtualSpeaker`) is what agents and the owner
talk to. It is built from devices: its **microphone** is an enrolled client (`Client`), its **output** an
enrolled client or a **Google Cast speaker** (`CastDevice`). The classic case is one client for both (every
enrolled client gets such a speaker, with the client's id); "odam" = the Raqqa laptop's mic + the Mi Smart
Speaker's loudspeaker. `Engine.sync_speakers()` turns config + connected devices into online
VirtualSpeakers (online = mic device connected and output there); a changed binding builds a new one, like
a reconnect. A microphone feeds one speaker (the API moves it). Device ids and speaker ids are separate
lists; MCP token allow-lists (`McpToken.clients`) and "ring a speaker" (`inbound_client`) hold speaker ids.

| VirtualSpeaker | audio | goes to |
|---|---|---|
| `play()` | answers, announcements, "Calling dad", incoming ring | the output |
| `cue()` | blips and thinking ticks | the output, or the mic device (`cues`; `auto` = mic device when the output is Cast) |
| `live()` | live call audio, ring-back | the output if `live_ok` (a client), otherwise the mic device |

Barge-in (AEC) only when mic and output are the same client. Wake detection pauses while any of the
speaker's outputs plays.

### 3.0 Google Cast outputs (`voice/cast.py`)

Control is Cast v2: TLS to the device's port 8009, length-prefixed protobuf `CastMessage` frames
(hand-encoded, six fields), JSON payloads; heartbeat PING/PONG. telerouter launches the Default Media
Receiver (`CC1AD845`) on first use (or ahead, `prepare()`, when a turn starts listening), keeps it, and stops
it after 5 idle minutes. Measured on a Mi Smart Speaker Lite (Cast firmware 1.52):

| what | result |
|---|---|
| launch the receiver | ~1.3-1.5 s |
| LOAD of a complete WAV -> PLAYING | ~0.15 s; `IDLE/FINISHED` arrives when playback ends |
| live WAV stream (unknown length) | starts only after ~7 s of 16 kHz audio is buffered, then stalls: unusable |

So `CastOutput` cuts audio into segments (what arrives within 120 ms: a sentence, a beep), LOADs each as a
complete WAV and waits for FINISHED (exact `drained()`); sentences that arrive while one plays become the
next segment. `flush()` sends media STOP. `live_ok = False`: calls play on the mic device. When the device
is unreachable the audio is handed to the speaker's mic device (`spill`) and the device is skipped for
60 s; its mDNS id finds it again after a DHCP move (`discover()`, `_googlecast._tcp.local`).

The receiver fetches the media itself, and Cast accepts HTTPS only with a publicly trusted certificate,
so `CastMedia` is a small plain-HTTP listener (`TELEROUTER_CAST_PORT`, 8480, started on first use): only
`GET /cast/<128-bit random>.wav`, only from the address of the device it was offered to, gone after
FINISHED or 60 s, 16 connections max, 8 KiB request head, no other paths.

### 3.1 Protocol

`wss://<server>:8443/ws/client` with `Authorization: Bearer trc_...` (the client's token), or
`X-Telerouter-Token: trc_...` when a reverse proxy in front uses `Authorization` itself (the phone app).

| direction | frame | meaning |
|---|---|---|
| client -> server | binary | microphone, 16 kHz mono PCM16 LE, 20 ms blocks |
| client -> server | `{"type":"hello","version","platform","aec","transcript","speech","stt"}` | after connecting; `speech: false` = answers as text only; `stt: "device"` = the client recognises speech itself |
| client -> server | `{"type":"utterance","text"}` | (`stt: "device"`) what the person said, recognised on the device: answers a waiting listen, or starts a turn when idle; `""` = nothing said |
| client -> server | `{"type":"wake"}` | (`stt: "device"`, 0.16.1) the phone started listening itself on an open connection (wake word, tap): speakers the same "Hey Jarvis" woke stand down |
| client -> server | `{"type":"button","action":"talk"\|"cancel"}` | optional push-to-talk |
| client -> server | `{"type":"assistant","open":true\|false}` | the app's voice assistant sheet opened or closed (kept on the device as `assistant_open` / `assistant_changed`) |
| server -> client | binary | audio to play, 16 kHz mono PCM16 LE, ~100 ms chunks |
| server -> client | `{"type":"state","state":...}` | idle, listening, thinking, speaking, ringing, call |
| server -> client | `{"type":"flush"}` | drop queued playback now (barge-in, call ended) |
| server -> client | `{"type":"display","screen","font_family","tasks","calendars","usage"}` | (hello `"display": true`, 0.23) the smart display's settings + home screen; sent on connect, on save, when a shown task runs and when a shown agenda changes (0.30) |
| client -> server | `{"type":"display_size","width","height"}` | (display clients) the page's size, for the layout editor's aspect ratio |
| server -> client | `{"type":"ping"}` / `{"type":"config","volume","server_version","client_id","name","assistant","language","features"}` | keep-alive, settings, which device this is; `features: ["utterance"]` since 0.16; `assistant` = the name of the agent that answers this speaker (0.19, for the smart display) |

The server paces playback (≤250 ms ahead of real time), so it always knows when the client has
finished playing (`ClientConn.drained()`): blips end before listening starts, and wake-word detection is
paused while the speaker talks (unless the client cancels echo, see 3.3).

### 3.2 One voice turn (`voice/assistant.py`)

```mermaid
sequenceDiagram
  participant C as speaker client
  participant T as telerouter
  participant W as openWakeWord
  participant S as Whisper
  participant A as agent (tmux)
  participant P as Piper
  C->>T: mic audio (continuous)
  T->>W: audio (idle state)
  W-->>T: detection hey_jarvis
  T->>C: start blip, state listening
  C->>T: "call my dad"
  Note over T: Silero VAD: a 0.35 s pause starts Whisper on the audio so far
  T->>S: utterance (early)
  Note over T: 1 s pause = end; no speech since the early request: its text is the answer
  S-->>T: "Call my dad."
  T->>C: end blip, state thinking
  T->>A: tmux paste "[telerouter #a1b2 · Kitchen speaker] Call my dad."
  A->>T: MCP connect_call(contact="dad")  (through the SSH tunnel)
  T-->>C: "Calling dad", ring-back, then the call (state call)
  A-->>T: Stop hook: last_assistant_message
  Note over T: speaker is in a call: the reply is not spoken
```

**Endpointing and latency (0.25, `voice/live.py`).** Whisper `small` costs a fixed ~2.2 s per request on the
production CPU whatever the length (it always encodes a 30 s window), so waiting for the end of speech and only
then transcribing made a turn feel slow (1.2 s + 2.2 s and more). `LiveTranscriber` hooks the endpointer
(`Endpointer.on_feed`, `speech_end`): a 0.35 s pause starts the accurate model on the audio so far; if the pause
becomes the end (1 s, same as the phone app; phone calls too) and no speech came after it, that request's text is
used, otherwise a fresh one runs. Speakers with a screen (hello `"partial": true`) also get the words so far from
the fast `whisper-live` model (`tiny-int8`, ~0.6 s per request, one at a time per utterance, never acted on) as
`{"type":"partial","text"}`. The continuation logic is unchanged: a sentence that sounds unfinished, or more speech
while the text was pending, still waits up to 3 s and is joined (each continuation round has its own
LiveTranscriber with the earlier audio as `prefix`). Old stored default pauses (1200/1500 ms) are moved to 1000 once
(`VoiceSettings.pause_defaults`); values the owner chose stay.

Mic routing by state: `idle` -> wake word; `listening` -> endpointer; `call` -> SIP call + wake word
(the wake word hangs up); `ringing` -> wake word (answers). While a call that is not on this speaker is in
progress, the wake word does not start a turn (a phone near the speaker saying "Hey Jarvis" must not trigger
it; Voice setting `wake_during_calls`). Whenever wake feeding resumes after a pause
the wake stream is reset (new AudioStart), otherwise the wake word that started the last turn, still in
openWakeWord's window, fires again.

### 3.3 Client

`client/telerouter_client`: PortAudio via `sounddevice` (Linux/macOS), opens the devices at 16 kHz or
resamples from their native rate; optional WebRTC echo cancellation + noise suppression (`livekit` APM,
the `aec` extra), fed with what it plays as the reverse stream. With AEC the server allows barge-in
(wake word while it speaks). `--input-wav/--output-wav` replace the devices for tests.

**Smart display** (client 0.11, `display.py`): `run --display [HOST:]PORT` (or `set --display`) serves a
full-screen page for a kiosk browser on the same machine: a clock while idle; during a turn the state
(listening / thinking / speaking / call, from `state`), what was heard and what was answered (from `transcript`,
which the client now asks for with hello `"transcript": true`; answers are still spoken because `speech` stays
true). The page gets a snapshot and then changes as Server-Sent Events (`/events`); the last 6 turns are kept in
memory only. The server adds `assistant` (the speaker's agent name) to `config` so the page labels answers.
`--display-on-listen CMD` runs a command (argv, no shell, at most every 5 s) when a turn starts listening, e.g.
to switch the panel on.

**Screens / home screen** (server 0.23 `screens.py`, client 0.12): a display client says hello `"display": true`
(`Client.display` is remembered so the Screens page lists it). `Config.screens` holds one `Screen` per device
(`client_id`): background/accent colours, header, whether the conversation takes over the screen, how long until
the home screen returns, the clock (centre x/y in %, size in % of the screen height, font key from `models.FONTS`
or a custom installed font name, weight, colour, date/seconds/12 h) and up to 12 `ScreenPanel` sections at
x/y/w/h in % of the screen: `web` (a sandboxed iframe, optional reload and zoom), `vnc` (host/port/password/fps/fit),
`rtsp` (0.24: `rtsp_url` without credentials + `username` + `password`; a pasted `rtsp://user:pass@…` is split by
`ScreenPanel._split_rtsp`, in the browser too) `task` (a scheduled task's last successful `reply` + the newest error) or `calendar` (0.30: `mcp_server` = an
`ExternalMcpServer` id, `days` 1-31, `show_todo`, `view` agenda|month) or `usage` (0.45: `usage_show` both|limits|history,
`usage_days` 1|7|30|90, `usage_metric` cost|tokens). The server sends the whole thing as one
`display` message on hello, on `PUT /api/screens/{client_id}`, and when a run of a shown task starts or ends
(`Scheduler._screens` -> `screens.task_changed`). Positions are percentages so one layout fits any resolution; the
page reports its size (`/size` -> `display_size`) so the web editor (*Screens* page, pointer-event drag/resize,
CSSOM positioning only) draws the screen to scale.

**Calendar sections** (server 0.30, client 0.15): Calendula is reached through the MCP gateway connection the owner
already made (no second address/token in the screen settings). `screens.refresh_calendars` calls only read tools —
`get_context` (Calendula's own "today" and "now", so the owner's timezone decides the day), `get_agenda` (today ..
today+days-1), `list_calendars` (colours) and, with `show_todo`, `list_tasks status=unplaced` — once per distinct
(server, days, show_todo), turns the answer into plain day lists (`agenda_view`: all-day events spanning several days
on each day, events begun earlier marked `continued`, a placed task not repeated as that day's deadline, colours only
`#rrggbb`, text cut) and keeps it in `Engine.screen_calendars`. `calendar_loop` refreshes every 5 min (1 min while a
server is not connected); saving a screen or a display connecting refreshes that screen at once. A screen is pushed
only when its agenda changed; a failed read keeps the last agenda as `stale` with the error. The client
(`clean_calendars`) re-checks every field before the page sees it; the page renders with `textContent` only and dims
items whose end is before the device's local time. `view: month` (0.31, client 0.16) reads from this week's Monday
(`month_start`; a rolling wall calendar) to the end of the month that week ends in (`month_range`, 0.31.1: no weeks of
the next month), sends `month` = that month (the title; earlier days of this week are dimmed, the last row is padded
with blank cells) and leaves out the To do list; the page draws
Calendula's dark month view with fixed Calendula colours and fits each day's items after layout ("+N more").

Client 0.22.3 provides compact History and Limits buttons below the chart for touch and mouse input. It keeps the usage view and calendar day selection in each panel. The graph uses hourly
millisecond offsets or local calendar dates from the first bucket. Day navigation uses just the days
in the current snapshot. These interactions require no server requests.

**Usage sections** (server 0.45, client 0.19): `screens.usage_loop` (10 min; 1 min while no limits were read because a
machine is not connected) and `usage_soon` (screen saved or connected, tracking switched) run `refresh_usage`, which does
nothing unless a *connected* display has such a section. It reads the history with `Usage.summary` (time zone
`usage.no_waste.timezone`), pushes, then the limits with `Usage.read_limits` (starts both CLIs, up to 90 s) and pushes
again, each time only if the section's data changed. `usage_accounts` / `usage_history` drop the account email, machine
names, models and sessions. If a tool's limits can't be read, the last known ones stay, marked `stale` ("not updated"). The
client re-checks every field (`clean_usage`); the page counts down to the resets itself.

**T3 Code threads** (server 0.47, client 0.20, `Screen.t3_threads`, off by default): while a connected display has it on,
`t3threads.T3Threads` runs `t3_watch.py` on every machine (`Usage.hosts()`: one per account and host) through the
existing SSH connection. The watcher reads `~/.t3/userdata/statev2.sqlite` read-only every 2 s and prints
`[[thread id, title, state], ...]` only when it changed; it ends when its stdin closes. Threads count while a run is
`preparing`/`starting`/`running`/`waiting`; subagent threads are left out, and nothing is listed when T3 Code's process
is gone. The states come from pending runtime requests (approval, answer), a running compaction, or the run's status. Titles are
checked and cut (`parse`), ids hashed, and sent as `activity` messages with `"kind": "t3"`. `sync` keeps what each
connection was sent, so it sends only changes, repeats all on a new connection and clears them when the setting goes off. This is
independent of `Client.agent_approvals`: it is a per-screen setting and allows nothing. Phones never get these messages
(activity keeps the app's assistant sheet open). The page shows at most five rows, agents first, then waiting threads.

On the client, `Display.set_screen` keeps the VNC credentials in the process (`_vnc_cfg`) and gives the page only
`clean_screen()` (no passwords, numbers clamped, only http(s) frames). VNC viewers (`vnc.py`: RFB 3.3-3.8, security
None / VNC auth with its own DES, ZRLE + Raw + CopyRect + DesktopSize, a shared session, never input events) run
only while a page is connected; the page polls `/feed/<section id>?since=<seq>` (`/vnc/` is an alias) and gets a PNG
(Up filter, zlib 1, downscaled to <= 1920 px wide, encoded in a thread at most once per update) or 204. Camera
sections (`camera.py`, client 0.13) run `ffmpeg` (installed on the machine) as `-f concat` over a 0600 ffconcat list in
a 0700 temp folder that holds the address with the credentials (`option rtsp_transport tcp`, 10 s socket timeout),
so the password is never in ffmpeg's argv (`ps`); the list is deleted once the first picture arrives. ffmpeg writes
MJPEG (`fps=N`, at most 1920 px wide) to a pipe, split at SOI/EOI; the newest JPEG is served on the same `/feed/`
endpoint. ffmpeg's stderr contains the URL with the password, so it is only mapped to fixed messages (`_why`) after
`redact()`; no picture for 25 s restarts it, a wrong password waits 5 min. The page's CSP `frame-src`
lists exactly the website sections' origins; when that set changes the page reloads itself to get the new CSP.
Long task summaries are rendered as light markdown (headings, bullets, **bold**, textContent only) and scroll
slowly.

Enrollment: the admin creates a one-time code (15 min); the install command pins the server's public
key (`curl --pinnedpubkey`) and the CA fingerprint; the client downloads `/ca.pem`, checks its SHA-256,
then enrolls over TLS that trusts only that CA and gets a `trc_` token (only its hash is stored). The
installer creates a systemd user service (Linux) or a launchd agent (macOS).

### 3.4 Android app (separate repo, telerouter-android)

Since app 0.2 / telerouter 0.10 the app is telerouter's **web UI in a WebView** (the dashboard: every page and
setting, no second implementation to keep in step) plus native parts: the assistant (on-device wake word, the
conversation sheet) and a "This phone" screen. There is one address, the one the browser uses, and one sign-in:

1. The app opens `https://<address>/` in its WebView. A proxy in front (e.g. Authentik forward auth) shows its
   login; then telerouter's login page (password, or *Sign in with Authentik*, §7.1).
2. Once `/api/session` says logged in (the app checks with the WebView's cookies), the app adds the phone as a
   device with that admin session: `POST /api/clients/enroll` (CSRF) and `POST /api/client/enroll`. The `trc_`
   token is sealed in the Android Keystore; the user never sees a code.
3. Voice: `wss://<address>/ws/client` with `X-Telerouter-Token` and the WebView's cookies (the proxy's sign-in).
   A redirect or 401 from the proxy makes the app follow `/api/health` through the proxy's redirects (they come
   back at once while the identity provider's session lasts) and retry; otherwise the sheet asks to open the app.

The web UI knows it runs in the app (user agent `telerouter-android/<version>`) and adds links the app intercepts:
`telerouter-app://talk` (a *Talk* button in the phone top bar and the drawer) and `telerouter-app://assistant`
("This phone"). The WebView has no JavaScript bridge and honours these links only on telerouter's own origin.
On narrow screens the web UI has a top bar with the page name and a navigation drawer.

Protocol extensions the phone uses (all opt-in, old clients unaffected):

- `{"type":"stand_down","by"}` (0.26): another device answers this "Hey Jarvis" (see *Who answers*); the phone
  stops listening. Old apps ignore it; their words are dropped anyway.
- `hello` with `"partial": true` (with `"transcript": true`, the smart display since client 0.14): while the
  person speaks the server sends `{"type":"partial","text"}` (the words so far, may change); the `user`
  transcript replaces them. Only these devices make the server run the live model.
- `hello` with `"transcript": true`: the server sends `{"type":"transcript","role":"user"|"assistant","text"}`
  when it has heard a request (`listen`) and when it answers (`speak`). `VirtualSpeaker.transcript` sends them
  to the client devices of that speaker that asked for them. `"speech": false` (the app's *Spoken answers* off):
  `VirtualSpeaker.speaks_answers` is false and `speak()` sends the text without synthesizing it.
- `{"type":"button","action":"talk","cue":false}`: the phone detected the wake word itself (microWakeWord) and
  played its own start sound. `start_turn(cue=False)` sets the state to listening and installs the
  endpointer before returning, so the audio the phone sends right behind the message (what was said after
  "Hey Jarvis", buffered while the connection opened) reaches the endpointer instead of the wake word stream.
  This was verified end to end with real Whisper: "Call my mom please." sent right behind `talk` was
  transcribed whole.
- **Speech on the phone** (0.16, app 0.3): `hello` with `"stt": "device"` and `"speech": false`. The phone runs
  Android's on-device speech recognition and text-to-speech, so Whisper, Silero and Piper are skipped for it
  (faster, and the phone's recogniser copes with background noise far better than the server's VAD endpointing).
  It sends `{"type":"utterance","text"}`: when idle `VoiceAssistant.utterance` starts a turn with that text
  (`_turn(first_text=...)`, straight to the agent); when a listen is waiting (follow-up, `ask_speaker`)
  `_listen_device` gets it. That listen plays no server beeps and waits `listen_timeout + max_utterance + 120 s`,
  because the phone may still be reading the last answer aloud; `""` (or the timeout) means nothing was said.
  Answers come as `transcript` with `"say"`: the `speakable()` text the phone reads. Agent notes ("needs you at
  the terminal") also go as text to such phones. A phone whose recogniser fails mid-turn falls back to
  `talk{cue:false}` + audio: a turn started that way still uses Whisper. `config.features` contains
  `"utterance"` so the phone knows the server understands it; `config.language` is Whisper's language setting.

On phone transport loss or replacement, Engine.sync_speakers retains a submitted phone turn in
Engine._tasks until completion. The old speaker skips playback, follow-up and cleanup of the new
connection. Listening, explicit cancellation and wake arbitration retain their normal cancellation
paths. No request is replayed.

**Calls from the phone's own SIM** (0.42, app 0.6, `phonecalls.py`): a normal phone call the phone makes itself, so
no audio passes telerouter, the PBX or wa2sip.

```
app: people picked in "This phone → Phone calls" (name + number, stored on the phone only)
  config.features has "phone_calls" ─▶ phone_contacts [{id, name, number_type}]  (no numbers) ─▶ ClientConn.phone_contacts (memory)
"call dad" on the phone ─▶ agent: list_phone_contacts / call_from_phone ─▶ approval gate (the owner's yes)
  ─▶ place_call {id, contact} ─▶ the app looks the number up and dials ─▶ call_result {id, ok, error} ─▶ the app closes the sheet
```

The list is separate from `Config.contacts`: `list_contacts` and `connect_call` never see it, it is not stored on the
server, and both tools refuse unless the agent's current request is a speaker turn from that connected phone
(`McpServer._asking_phone`), so other speakers, callers, chats, scheduled tasks and non-agent tokens can't use it.
The per-token contact allow-list does not apply to it (the owner picks these people on the phone); the `calls` scope and the
speaker allow-list do. A lost `call_result` is reported as "may be calling anyway" and never retried.
WhatsApp contacts that a wa2sip sync adds start with `enabled = False` (hidden from agents) since 0.42; cameras,
tmux sessions and existing contacts keep their state.

**One "Hey Jarvis", two devices**: the speakers' wake word runs on the server and reacts first, while the phone
first has to connect. When a phone starts a turn with `cue: false`, any speaker that a wake word put into
listening within `SAME_WAKE_S` (4 s) stops (its turn is cancelled, its start beep cut off), and speaker wake
words in the 4 s after a phone's are ignored. The phone answers, as chosen by the owner.
A phone with its own speech recognition sends its words only once they are recognised, seconds after the wake
word, when the speaker is past that window (0.16.0 let both answer). Its `hello` (it connects the moment it hears
"Hey Jarvis") and its `wake` message (listening again on an open connection) call `VoiceAssistant.phone_woke`,
which runs the same stand-down at the wake word itself (0.16.1).

**Who answers** (0.26, `VoiceAssistant._claim`): the owner ranks the devices in Voice & calls -> *Who answers*
(`VoiceSettings.wake_order`, speaker ids; unlisted ones follow, phones before the others, which keeps the old
"the phone answers" default). Every wake claims: a speaker's wake word (`_on_wake`), a phone's `hello`/`wake`
(`phone_woke`), and a phone's utterance or `talk{cue:false}` (`start_turn`). Within `SAME_WAKE_S` of other claims,
the better-ranked device keeps the request (a tie: the first one); the loser stands down (`_stand_down`): a
speaker's listening turn is cancelled; a phone with on-device recognition is sent `{"type":"stand_down","by"}`
(app 0.3.3 closes its sheet) and what it sends in the next `STOOD_DOWN_S` (30 s: its recognised words arrive
late) is dropped, until it wins a later wake. Two speakers hearing one phrase no longer both answer.
A claim also covers later wakes while its device is still on that turn (`listening`/`thinking`), up to
`LATE_WAKE_S` (20 s) after it (`_same_wake`, 0.32.1): over mobile data the phone connected 7-18 s after the iMac
heard the phrase, past the 4 s window, and both answered although the iMac was ranked first. A loser that is
`thinking` is cancelled too.

App 0.1.x (setup links with a pinned LAN CA, `TELEROUTER_PUBLIC_URL`) still works: `/api/clients/enroll` still
returns `app_link`, and `Authorization: Bearer` still works on `/ws/client`.
With `TELEROUTER_LEGACY_SETUP_LAN_ONLY=true`, the link gives the pinned LAN address for both
`server` and `lan` and omits `public`. Otherwise the old client also tries the dashboard origin
without its sign-in cookies. Current phone and watch enrollment uses the signed-in base URL.

## 4. Agents

GET /api/agents includes voice_agent. PUT /api/voice-agent sets the native base and optional overrides
or resets them with {}. GET /api/agents/{aid}/models uses the agent kind even on mixed-provider hosts.
Explicit speaker and inbound contact routes precede the voice default. AgentRuntime applies overrides
only to speaker and phone turns on that base. The session, lock, approvals and history stay shared.

### Native sessions (0.40)

`Agent.native` selects structured requests for voice, calls, chat and agent tasks. `Machine.native`
selects them for new sessions including the scheduler and Sessions API. Codex and Antigravity always use
this path. `agents/native.py` runs one process on a pinned SSH channel per turn, preserving the reverse
MCP tunnel for managed agents. Claude reads stdin and emits stream-json, Codex uses App Server JSON-RPC,
and Hermes (`hermes acp`) and Antigravity (`agy acp`) use ACP. Only final answers are returned. Session IDs
live in Agent.session_uuid or a private `sessions-<machine digest>.json` registry in the data directory. API sessions use unique internal names
and stay out of Contacts. AgentRuntime and MachineRuntime serialize turns per conversation. Unknown
outcomes are surfaced without retries. Native clear discards the saved id and summary.
Cancellation requests interruption, without guaranteeing that a remote tool has stopped.

### Native activity, permissions and context (0.41)

`agent_events.Events` broadcasts status labels to enrolled devices with the admin-controlled
`Client.agent_approvals` flag and hello with `display` or `agent_events` true. The Android phone uses
the latter. A turn sends activity with id, label, text and done. Approval questions use the existing
approval/approval_answer/approval_done WebSocket messages with kind agent. Random single-use IDs and
tokens expire in memory. The current authenticated connection and permission are checked on every tap.
Supported Claude stdio, Codex and Hermes ACP decisions return only per-request grants or refusals.
The independent call gate still applies.

`agents.native.compact` requests a delimited summary from the same provider session. It rejects empty,
oversize or incomplete results before rotating the ID. A summary is kept in the private registry or
redacted `Agent.context_summary` until the next successful turn. Native agents and retained task sessions
apply `context_limit_k` at turn end. Text size is a fallback estimate when provider usage is absent.
Admin actions use POST /api/agents/{aid}/compact and POST /api/tasks/{tid}/context/{clear|compact}.

### Legacy terminal sessions

`agents/runtime.py`, one `AgentRuntime` per agent:

1. SSH with telerouter's ed25519 key (`/data/ssh/id_ed25519`) to the configured user; the host key was
   fetched and confirmed by the admin (fingerprint shown) and is pinned.
2. Checks `tmux` and the agent binary, creates `~/.telerouter/<agent-id>/` (0700).
3. **Reverse tunnel**: `127.0.0.1:<mcp_remote_port>` on the agent host -> telerouter's loopback MCP
   listener. The agent reaches MCP without network access to telerouter and without trusting a
   self-signed certificate; the hop is inside SSH.
4. Writes the driver's files and starts `tmux new-session -d -s telerouter-<id> sh start.sh`. The owner
   can `ssh -t user@host tmux attach -t telerouter-<id>` and watch or type.
5. Tails `events.jsonl` over SSH (`tail -F`). The hook script only appends the hook's JSON as one line.

| | Claude Code | Hermes |
|---|---|---|
| launch | `claude --session-id/--resume <uuid> --model claude-sonnet-5-5 --effort medium --permission-mode auto --settings settings.json --mcp-config mcp.json --append-system-prompt "$(cat instructions.md)"` | `hermes chat -c telerouter-<id> --create-if-missing --accept-hooks [--model --provider --yolo]`, or `hermes -c ...` on CLIs older than 0.22 — start.sh probes `hermes chat --help` for the flag and picks, and records a failed launch's exit status in `last-exit` so `start_session` can report it instead of claiming success |
| hooks | from `--settings` (nothing in `~/.claude` changes): UserPromptSubmit, Stop, Notification | `post_llm_call`, `on_session_end` in `~/.hermes/config.yaml` (edited once, with a backup; allow-listed) |
| reply | Stop `last_assistant_message` (fallback: transcript tail) | `post_llm_call` `extra.assistant_response` |
| MCP | `mcp.json` (0600) with the agent's `trm_` token; `permissions.allow: mcp__telerouter` | `mcp_servers.telerouter` in config.yaml |
| voice rules | `--append-system-prompt` | appended to each request |

**Context management**: after every turn telerouter reads the context size from the transcript's last
`usage` (input + cache + output tokens) and puts it in the next voice request's header ("context 112k
tokens"; Hermes: the status bar after each `on_session_end`). The agent-only MCP tools `context_status` and
`reset_context(mode, keep)` let the agent decide to compact (keeping what it names) or clear; telerouter types
`/compact <keep>` / `/clear` (Hermes: `/compress <keep>` / `/new telerouter-<id> #<time>`, a titled new
session that `hermes chat -c telerouter-<id>` resumes after restarts) into the pane right after the current
turn's Stop hook, never during a voice request. Each agent has a context limit (`Agent.context_limit_k`, default 200k,
0 = off): above it the header reads "context 392k tokens, over your 200k limit: compact after this reply", and the
voice instructions tell the agent to answer, then call `reset_context` itself. It stays the agent's own action so it
can name what to keep and never loses work in the middle of a task; telerouter does not force it.

**Extra MCP servers** (`Agent.mcp_servers`, e.g. Home Assistant's `/api/mcp`): added to Claude's
`mcp.json` (with `permissions.allow: mcp__<name>` when auto-approve is on) or to Hermes' `mcp_servers`
(telerouter remembers which names it added in `hermes-managed.json` and removes them again). HTTPS only
(plain http only for 127.0.0.1), bearer token write-only in the API; the voice instructions list them and tell
the agent to use them directly for smart-home requests. A server with a private certificate gets it pinned
(`ExtraMcpServer.tls_ca`). `POST /api/agents/mcp-certificate` fetches the top certificate of the chain the server
presents (its CA, unverified), and the admin compares the fingerprint before saving. The Claude driver writes the
pinned CAs to `extra-ca.pem` and start.sh exports `NODE_EXTRA_CA_CERTS`. Claude Code then adds them to the
public CAs, and hostname checks stay on (verified with Claude Code 2.1.303: "Failed to connect" without it,
"Connected" with it).

**Correlation**: each request carries a nonce (`[telerouter #a1b2 · Kitchen speaker] ...`). Claude: the
UserPromptSubmit event whose `prompt` contains the nonce names the session; the next Stop of that
session is the answer. Hermes: the `post_llm_call` whose `user_message` contains the nonce. Turns typed by
hand in tmux are ignored. Notification events during a voice request (permission prompts) are spoken
("Jarvis needs you at the terminal: ...").

Start-up dialogs (workspace trust, permission-mode confirmations) are recognised on the pane and
answered. Changing model/effort/permissions/instructions restarts the session (Claude resumes the same
conversation by its session id; "New conversation" starts a fresh one).

### 4.0 Quiet hours (`quiet.py`)

`Quiet.active()` checks the local time window (crossing midnight). During it, `VoiceAssistant._quiet_wait`
stops waiting for an agent answer after `long_task_minutes` and says nothing (ticks stop too; the agent keeps
working). `Quiet.calls_allowed()` blocks incoming calls (`CallManager.on_incoming` rejects them) and the MCP
tools that would ring or talk on their own (`phone_message`, `start_voice_call`, `announce`, `ask_speaker`,
`connect_call` without a live voice request), unless Home Assistant says the owner is at the desk: a chosen
motion/occupancy sensor is on, or was on within `desk_hold_minutes` (`/api/states`, cached 20 s, using an
agent's Home Assistant MCP server URL + token unless set explicitly).

### 4.1 Machines and tmux sessions

A **Machine** (`models.Machine`) is an SSH target with a pinned host key and the agent type its tmux
sessions run. Agents run on a machine (their SSH fields are copied from it; 0.3 configs are migrated, with a
backup of config.json). `agents/machine.py` keeps one SSH connection per machine, lists `tmux list-sessions`
every 60 s (except telerouter's own `telerouter-*`), and the engine merges them into connections of kind
`tmux` (missing ones are marked gone). Keepalive is 20 s x 9: a Proxmox backup in suspend mode freezes the whole
container for a minute or more, and wait loops (`_poll`) treat a hung or lost connection during that time as
"saw nothing" while `_run` reconnects; only the task's own timeout ends a wait.

Talking to a session telerouter did not start (no hooks of its own there): Claude Code writes
`~/.claude/sessions/<pid>.json` for the claude process in the pane, naming the live session id and so its
transcript. telerouter notes the transcript's length, pastes the request (with a nonce) into the pane and
waits for the `system`/`turn_duration` entry after it; the last assistant text of that turn is the answer.
The transcript is followed incrementally (each poll reads only the lines after the last one seen, lines over
512 KB such as base64 images come back blank, ≤ ~4 MB per poll, a half-written last line waits for the next poll)
and parsed by `runtime.TurnWatch`, so a turn that writes many megabytes is still noticed when it ends.
Hermes: its hooks are global to the host's install, so the `events.jsonl` of any telerouter Hermes agent
there records every session's turns, including task sessions and sessions other people started.
`post_llm_call` carries the turn's final answer next to the prompt that started it (our nonce), and the
answer is read from there by a small reader script kept on the machine (the event's `conversation_history`
would otherwise be ~1 MB over SSH). Only when no such file exists does telerouter watch the pane, and that
path cuts reasoning, tool calls and TUI chrome into the answer.

**Routing**: MCP `connect_call` with a tmux contact (or the UI's *Connect*) puts a `Route` on the speaker or
the phone call. Their following requests go to the session instead of the agent; a short "back to <agent>",
"disconnect" or "leave the session" (≤ 7 words) ends it, and so do 15 idle minutes.

**New sessions** (MCP `new_session`, agent-only scope, machines with `allow_new_sessions`): telerouter runs
`mkdir -p <folder> && tmux new-session -d -s <name> -c <folder> '<agent>; exec $SHELL -l'` over the machine's
SSH connection (`claude -n <name> [--model] [--permission-mode]`, from the machine's new-session settings;
`hermes` on Hermes machines), answers Claude Code's start-up dialogs (workspace trust, auto mode) on the
pane (arrow keys first, Enter only once the screen shows the right option selected: the dialog is drawn
before it reads keys, and a lost arrow + Enter would pick the preselected "No, exit"), waits until the UI is still and `~/.claude/sessions/<pid>.json` exists (so the first routed request
finds the transcript; on Hermes it waits for the TUI to draw and stop changing - a prompt typed into a
booting screen is lost, and the banner it shows is what a pane reader would call the answer), lists the
sessions (the new one becomes a tmux contact) and routes the requester to
it. Names: `[A-Za-z0-9][A-Za-z0-9_.-]{0,39}`, not `telerouter-*`, not an existing session; folders: plain
paths without `..` (quoted; `~` = the SSH user's home).

### 4.2 Scheduled tasks (`scheduler.py`)

Task POST/PUT accepts `run_limit_pct`, `week_limit_pct` (0–100, default 0) and
`adaptive_budget` (default false). With either limit on, `budget.py` wraps execution for all
triggers. It probes the provider on the target SSH connection and shares raw window selection
with No waste. A per-task ledger in tasks.json tracks weekly deltas by quota group and hashed
account (SSH source fallback), independent of run retention. The provider reset clears weekly
spend while an active run keeps its total. An unfinished interval is reconciled on the next
start. The optional median adjustment uses up to 20 completed, unextended observations. A prompt
hash separates revisions. The prior sample contributes one third of its weight per matching run
until the third, when a median within 20% merges the samples and a larger shift discards the old
sample. Confidence combines a saturating sample count with the fraction near the median.
Run fields `budget_median` and `budget_confidence` record the decision before learning from that run.
A budget stop cancels the worker, records status `budget` and preserves the final measurement
when available. Native transports handle cancellation directly. Legacy Claude gets Escape
under the session lock. A completed reply survives a limit reached during maintenance.

A `ScheduledTask` (config) holds the prompt, the target and the schedule; the run state (next run time,
the last 20 runs, the task's sessions, the context size it was last reminded at) lives in `/data/tasks.json`,
so config.json is not rewritten every run. `Scheduler.loop()` ticks every 15 s and starts due runs. One run per
task at a time: a run that comes due while the previous one is going on is recorded as skipped. A one-off
task turns itself off after it ran. At start-up, runs cut off by the restart are marked failed, and a run
missed while telerouter was down still runs if it was due less than 15 minutes ago. Older missed runs are
skipped.

| Target | What a run does |
|---|---|
| `agent` | `AgentRuntime.ask(prompt, Source("schedule", 'scheduled task "X"'), timeout)`: the agent's ongoing conversation. Other requests to that agent fail fast with "busy with the scheduled task" while it runs, instead of waiting up to an hour behind its lock |
| `new_session` | `MachineRuntime.new_session("<slug>-MMDD-HHMM", folder, by_admin=True, model=task.model)`, then `ask(..., header=...)`. The sessions beyond `keep_sessions` (the oldest ones this task started) are closed |
| `task_session` | the task's own session `task-<slug>` (or its `session_name`), created when missing (or killed and created again when the task started it but its claude has exited), then `ask`. Afterwards: the context check. When `task.model` differs from the model the session was started on (`tasks.json` `model`; no record = started before 0.37 on the default, left alone while the task has no model), `MachineRuntime.switch_model` runs first |

**Model per task** (0.37, `ScheduledTask.model`, sessions only; `""` = the machine's `new_session_model` for Claude
Code, Hermes' own default). New sessions get `--model`. A kept session is switched without losing its conversation:
Hermes gets `/model <m> --session` typed (back to the default: `model.default`/`model.provider` read from
`~/.hermes/config.yaml`); Claude Code is restarted with `--resume <conversation id> --model <m>` (id from
`claude_transcript`), because Claude Code's own `/model` saves the choice as the owner's default for every new session.
The `agent` target ignores it: the agent's conversation is shared with voice requests, so it keeps the agent's model.
The run records `model` and, after a switch, `model_note`.

**Model picker** (0.38): `GET /api/machines/{id}/models` -> `MachineRuntime.list_models()` plus the names tasks already use
there. Claude Code: the fixed `machine.CLAUDE_MODELS`. Hermes: the `HERMES_MODELS` script (python3 on the machine) reads
`~/.hermes/provider_models_cache.json` (Hermes' cached live `/models` answers per provider it has used; a custom
provider's key is its URL, named after the `providers:` entry with that `base_url`; unnamed ones are skipped) and puts
`model.provider:model.default` first; cached 10 min, names checked against `MODEL_RE`. Hermes models are
`provider:model` (Hermes' own `/model` syntax): `split_provider` turns them into `--provider P --model M` at launch and
`/model M --provider P --session` in a kept session, which then waits (up to 45 s, `SWITCH_WAIT_S`) for one more
"Model switched" on screen before the run's prompt is typed (a custom provider's catalog fetch takes ~20 s). The form's
picker (`modelPicker` in app.js) is a text box + its own list (not `<datalist>`, which Android WebViews barely support):
all models on focus, filtered by every typed word ignoring `- . _ : /` and case, words-together matches first, 200 shown.

Prompts are headed `[telerouter #nonce · scheduled task "X" (date time): an automatic run nobody is
watching. Do the task, then end with a short summary of the result (telerouter keeps it)]`, not as spoken
requests. With `calls: "task"` the header (or, for an agent, a line after the prompt) adds "Don't phone or
announce anything about this run unless the task asks you to"; with `messages: "task"` "Don't send Telegram
messages ..." (both: "Don't phone, message or announce ..."). With `messages: "always"` the agent is told that
telerouter sends its summary, and after an ok or failed run the scheduler calls `Messaging.notify` with the reply
(or the error) and a `— scheduled task · <where>` footer; the run records `messaged` (chats reached) or
`messaged_error` (exception class only). Tasks saved before 0.15 with `calls: "task"` load as `messages: "task"`. MCP `_source()` treats a
scheduled run like the agent acting on its own (no requesting speaker, quiet hours apply).

**Legacy context reminder** (`task_session`, Claude Code or Hermes, `context_limit_k` > 0): after the run telerouter
reads the context size from the session's transcript (the usage of the last assistant message; Hermes: its
status bar, which shows the last prompt's size when the pane is at least 76 columns wide). At or above the limit
it sends a gentle note: the size, the advised size, that this is only a suggestion, and how to answer.
`TELEROUTER_CLEAR` on its own line makes telerouter type `/clear`, `TELEROUTER_COMPACT: <keep>` makes it type
`/compact <keep>`, and anything else ("keeping it") makes telerouter remember the size and remind again only
after the context grew by another 10% of the limit. `/clear` gives the session a new id; Claude Code
updates `~/.claude/sessions/<pid>.json`, so the next run finds the new transcript (verified on 2.1.303).
On Hermes the clear is `/new` and the compact `/compress <keep>`.

### 4.3 The tmux page (`tmux.py`, `machine.py`)

The *tmux sessions* page lists every tmux session on every machine — including the sessions of telerouter's
own agents, which the connections list leaves out — with the agent running in each, opens one as a terminal
in the browser, starts sessions and closes them. `telerouter/tmux.py` holds the command lines and the
parsers (pure functions, no I/O) so the standalone `tmux_manager` app ships the same file.

**Text, never a video stream.** The pane is read with `tmux capture-pane -p -e` (visible screen; `-S -N` adds
scrollback when the page asks for history) and drawn by the browser itself: `app.js` parses the SGR escapes
into coloured spans (`termLines`/`termSpan`). Typing goes in with `set-buffer` + `paste-buffer` (bracketed
paste, so a multi-line message arrives as one inserted text) and `send-keys` for a single keysym — only
keysyms in `KEYS_RE` are accepted, so the API can never be talked into an arbitrary `send-keys` argument
list. There is no VNC/noVNC/ScreenCast, no websocket and no frames: a refresh is a few KB, it stays sharp at
any zoom and on a phone, and the text can be selected and copied. A still pane costs no payload at all: the
screen response carries a hash of what was drawn and answers `{"same": true}` while nothing changed.

**Which agent is in a session.** One `list-sessions -F` per machine plus one `ps -eo pid=,ppid=,args=` (cached
3 s, the page polls): the agent is found by walking the pane's descendants, because the pane's own command is
often only `bash`/`sh`/`node` — Claude Code is a `claude` binary, Hermes runs as `python3 -I -c <launcher>`
with `hermes-agent`/`hermes_cli` in its argv (`AGENT_HINTS`). A session that matches one of telerouter's
agents by its configured `tmux_session` is labelled with that agent's name, config first and pane second.
Sessions a **scheduled task** uses are marked too (`Engine.task_sessions`): a `task_session`'s own session
(`<name>`/`task-<name>`) and every per-run session a `new_session` task still keeps, so the page says which
runs belong to which task instead of leaving a session nobody recognises.

**API** (all admin + CSRF like every `/api/` route): `GET /api/tmux` (machines queried concurrently; a broken
machine reports its error instead of hiding the others), `GET /api/tmux/{machine}/{session}?history&hash`,
`POST …/send {text, key, enter}`, `POST /api/tmux/{machine} {name, folder, run}`, `DELETE …/{session}`.

**Creating**: `mkdir -p <folder> && tmux new-session -d -s <name> -c <folder> '<launch>; echo; echo "the agent
exited"; exec $SHELL -l'` with `run` = the machine's agent kind, `claude`, `hermes` or `shell` (a bare session).
An agent session's start-up dialog (workspace trust, auto mode) is answered in the background by the same
`_settle` routine the agents' own sessions use, so the page shows it being answered rather than waiting.

**Closing** is refused for a session that belongs to one of telerouter's agents — it would be restarted at
once; the Agents page owns those. Everything goes over the machine's existing asyncssh connection, so there
is no extra port and nothing to install on the host. The pane keeps its own size (the browser scrolls
horizontally); the page never resizes an agent's TUI, which would corrupt a running Claude Code/Hermes layout.

### 4.3.1 Sessions API (`apisessions.py`, `/v1/*`)

Other apps (first: ADM, the agentic download manager) start agent sessions over HTTPS. Credential: an MCP token
with the `sessions` scope (hashed, revocable, edited on the MCP access page); target: machines with
`allow_api_sessions` (off by default, separate from the agents' `allow_new_sessions`). The routes live outside
`/api/` - no cookie, no CSRF; the bearer header is the whole credential, and bad tokens are throttled per IP
with the login throttle (`v1:<ip>`).

`POST /v1/sessions` validates and records the session (`s_<12 hex>`, state `starting`) and answers 202; a background
task writes private files through SSH stdin (0700 directory, 0600 files under `~/.telerouter/api/<target>/`).
Claude Code uses settings.json, mcp.json and NODE_EXTRA_CA_CERTS with server allow rules. Codex and Hermes
jobs with servers use native sessions. The SSH host runs `python3 -I session_mcp.py` once per server
over stdio. The adapter reads servers.json, verifies HTTPS using just the supplied CA or system trust,
and forwards MCP POSTs without redirects. It accepts JSON and SSE replies. A separate initialize check
precedes startup. The registry holds names and paths only for this configuration. Codex thread start/resume
uses required servers with tool approval enabled, read-only sandbox and untrusted command policy by default. Hermes
ACP new/load gets the servers, then set_model takes `provider:model`. Native API turns have no device
approval handler. Existing CLI permissions and tools remain relevant. These sessions share an OS user.

For a Codex machine with `api_codex_root` set by an admin, a new API session must use a direct child
of that physical directory. The registry records this choice. On every turn MachineRuntime checks the
current machine and parent, and the launch command checks the physical path. Before sending a prompt
Session.codex verifies the returned cwd, workspaceWrite policy, no extra writable roots, both temp
directory exclusions, network access and approvalPolicy never. Mismatch fails closed. Clearing the
setting blocks further writable turns. Existing read-only sessions stay read-only. Hermes transfers use
its normal command policy. ACP approval requests still receive no grant from an unattended job.

`GET /v1/machines` adds `codex_workspace_write`, `supports_mcp_servers`, `models` (all the agent offers: hundreds for Hermes, at most `MODELS_MAX`; Codex 24) and `default_model`
(empty means CLI default unknown). Claude uses its static list, Codex and Hermes read local caches
with a ten minute TTL. Discovery does not query model providers. Use `machine` ID and optional `model`.
Tasks and follow-ups run through MachineRuntime.ask, timeout up to 24 hours. Native screen is the last
reply. A busy session rejects new messages with 409.

Ownership: every record carries the token id; another token gets 404 for it (not 403, so ids don't leak). Max
10 open sessions per token. State is persisted in `/data/api_sessions.json` (no secrets); a turn cut off by a restart
comes back as `lost` (the agent may still be working - apps decide). Idle native sessions resume from the machine registry.
DELETE requests interruption, waits for the turn task, drops the registry entry or kills tmux, then
removes the files. A disconnected machine or cleanup error leaves `closing` for a DELETE retry (502).
Interruption cannot undo work already sent to a tool. Revocation detaches sessions, so close first.

### 4.4 Messaging (`messaging.py`)

A **chat** is the web page (`web`) or one paired Telegram chat (`tg:<bot id>:<chat id>`). Every chat has a
target: the default agent (`AgentRuntime.ask` with `Source("message", ...)`) or one tmux session
(`MachineRuntime.ask(..., header=...)`, the same path as a voice route). The header says "text message ... not
for text-to-speech", so the answer is written text; `drivers.prompt_text` drops Hermes' spoken-request suffix for
it. Targets and the last 500 messages live in `/data/messages.json` (0600).

* **Telegram** (`BotRuntime`): long polling `getUpdates` (25 s) with httpx (TLS verified, no redirects), plain-text
  messages only. The token is in the request path, so the `httpx` logger is silenced and errors are reported by
  class name, never by `str(exc)`. A Telegram update never blocks the poll loop (one task per update); a chat's
  messages are serialised by a per-chat lock; `sendChatAction` keeps "typing…" alive while the agent works.
* **Who may talk** (threat model): only *private* chats listed in `TelegramBot.allowed_chats`. Pairing: the admin
  UI asks for a one-time code (8 characters, 10 minutes, stored only as SHA-256 in memory, tied to one bot);
  `/start <code>` from an unknown chat adds it. Five wrong codes block that chat for 15 minutes. Strangers,
  groups and non-text messages get no answer, so the bot reveals nothing. Slash commands are handled by telerouter
  and never typed into an agent.
* **`/session`** lists `choices()`: the default agent first, then every session the machine runtimes know (the
  list is refreshed when asked). Telegram buttons carry an index into the list that chat was shown (`s:<n>`).
* **Footer**: every agent answer ends with `— <agent> · tmux <session> on <machine>` (a routed foreign session:
  `— tmux <session> on <machine>`), stored apart from the text (`footer`) and appended at send time.
* **`send_message`** (MCP scope `messaging`; telerouter's own agent tokens have it implicitly) writes to every
  paired chat of every connected bot and to the page; 4000 characters, 20 a minute per token.
* API (all behind the session + CSRF checks): `GET /api/messaging`, `GET|POST /api/messages`,
  `PUT /api/messages/target`, `POST|PUT|DELETE /api/messaging/bots[/id]`, `POST .../pair`,
  `DELETE .../chats/<id>`. `allowed_chats` cannot be set through the API; the token is write-only.

### 4.5 Shared memory (`memory.py`)

The owner runs several agents (telerouter's own, Claude Code installs with an MCP token, Hermes, ...) on the
same servers and repos; none sees the others' conversations, so one broke what another had just done. The
shared memory is where they meet. Two halves, one SQLite file `/data/memory.db` (0600, WAL):

* **Agent messages**: `send_agent_message(to, text, project, reply_to)` to one agent, `everyone` or `owner`;
  `read_agent_messages` returns the new ones (to me or to everyone, never my own) and marks them read per reader
  (`reads`). `set_status` ("upgrading Docker on CT 118") and `list_peer_agents` show who works on what and when it
  last used the memory. Every memory tool's answer carries `unread_agent_messages` when there is mail, so an agent
  notices without polling.
* **Project notes**: folders (`servers/<host>/<lxc|vm>/<service>`, `repos/<repo>` by convention; agents create
  their own, parents automatically) holding markdown notes. `write_note` creates, or replaces only with the
  `version` the agent read (optimistic concurrency: a stale write is refused and names who changed it);
  `append_note` adds a dated entry signed with the agent's name (the change-log way); `move_note`,
  `move_folder`, `delete_note`, `delete_folder` (empty only over MCP), `search_notes`, `recent_changes`.
  Every replaced text is kept in `revisions` (last 20 per note); deleted notes stay in the trash 30 days. The
  web page restores both.

**Identity** = the MCP token: `agent:<agent id>` (name = the agent's name) for telerouter's own agents,
`token:<token id>` (name = the token's name) for others, `owner` for the web UI. All sessions that share one token
(e.g. every Claude Code on one host with the user-scope MCP server) are one identity with one inbox. Who may
use it: telerouter's agents implicitly; other tokens need the `memory` scope (*MCP access*: tick it, or *Edit* an
existing token: name, scopes, contacts, speakers via `PUT /api/mcp-tokens/{id}`; the secret stays the same). The MCP `initialize` instructions get a paragraph telling the agent when to
read/write (before changing a server: messages, peers, that folder's notes; after: append to `changelog`);
telerouter's own agents get the same in their system prompt (`drivers.voice_instructions`).

The calls are synchronous SQLite (short, one lock); async callers use `SharedMemory.run()` (a worker thread).
Limits: note 100 000 characters, title 120, message 4000, 5000 notes, 2000 folders, depth 12, 5000 messages kept;
60 writes and 20 messages a minute per identity (the owner is not throttled). Folder names are validated per
segment (no `..`, no leading dot or symbol); LIKE wildcards in searches are escaped.

API (session + CSRF): `GET /api/memory`, `GET /api/memory/folder?path=`, `POST|PUT /api/memory/folders`,
`POST /api/memory/folders/delete` (recursive: notes to the trash), `GET|PUT|DELETE /api/memory/notes/<id>`,
`POST /api/memory/notes`, `GET .../revisions/<v>`, `POST .../restore`, `GET /api/memory/trash`,
`GET /api/memory/search`, `GET|POST /api/memory/messages`.

### 4.6 Usage (`usage.py`, 0.43; Antigravity in 0.50)

Token history and subscription limits of Claude Code, Codex and Antigravity, off until `config.usage.enabled`. Page:
`web/static/usage.js`, a port of T3 Code's Usage page in telerouter's colors, with T3 Code's for the providers (THIRD_PARTY.md).

* **Sources**: enabled machines grouped by `user@host:port`, so agents and machines on one account are read once.
* **Scan** (every 15 min, on opening the page if older than 30 s, or the refresh button): `usage_scan.py` gets
  `{path: [size, mtime, offset]}` on stdin and prints one JSON line per changed file. Claude Code files and
  Antigravity `transcript.jsonl` files (`~/.gemini/antigravity-cli/brain`, `~/.gemini/antigravity/brain`, and T3 Code's
  `~/.t3/userdata/providers/antigravity/*/antigravity-acp/brain`, skipping `transcript_full.jsonl`) are read from the
  last whole line; Codex rollouts are read whole, because their cumulative counters need the state (repeats,
  rewinds after a resume, forks that copy the parent's history). A run stops after 40,000 records or 60 s and says
  `more`; the server asks again with the new offsets.
* **Storage**: one row per model request, primary key `(provider, message id)`. Copies in resumed sessions and the
  several lines Claude Code writes per message merge with `max()`. Rows are kept 92 days, longer than the session files.
* **Cost** is worked out when the page asks, so a new price applies to the past too. Rules (`price()`): cache reads,
  5-minute and 1-hour cache writes, Fast mode, long-context tiers; owner prices and model mappings win. LiteLLM's price
  table keeps `anthropic`, `openai` and `gemini` entries. For Gemini and Claude, an exact price wins over
  removing a low, medium or high effort suffix (including tiered variants). Checked against T3 Code on 24,000 real records: same tokens
  and cost for every model.
* The Usage page sorts Day and Hour rows locally by raw cost or token count. Ties keep the newest period first.
* **Limits**, only when someone opens the tab (5 min cache) or a connected smart display shows them (§3.3, every 10 min):
  `claude -p` with a `get_usage` control request (no hooks, settings, tools, MCP servers or saved session), `codex app-server`
  with `account/rateLimits/read`, and `agy usage --json`. None runs a model. Claude Code's answer has no banked reset
  credits (`cedar_ember` is null, and Anthropic's endpoint refuses other clients with `ineligible_reason: surface`; do not
  imitate Claude Code's user agent to get them). Where T3 Code runs on the machine, the count and expiry come from its
  cache `~/.t3/caches/claudeAgent.json`, only for the same account email, at most 24 h old and not expired. One account
  signed in on several machines is shown once; several accounts of a tool are pooled.
* **Antigravity Gemini-only option** (`config.usage.antigravity_gemini_only`, 0.50): Antigravity reports both Gemini
  and third-party (Claude/GPT) models and quota groups. Turning on *Antigravity: Gemini only* in the Providers menu
  (`PUT /api/usage/options`) filters Antigravity's history rows to `gemini*` models and its limit windows to the Gemini
  quota group (on both the Usage page and smart display screens) without re-scanning.
* **API** (admin session + CSRF): `GET /api/usage?days=1|7|30|90&tz=`, `POST /api/usage/refresh`,
  `POST /api/usage/limits`, `PUT /api/usage/enabled`, `PUT /api/usage/options`, `PUT /api/usage/prices`,
  `GET|PUT /api/usage/no-waste`.

**No waste tasks** (`nowaste.py`, 0.44; per-day reserves 0.55; panic mode, session reserve & sleep burn 0.56). `config.usage.no_waste` has a rule per provider (`enabled`,
`keep` % weekly end goal, optional `day_keep` mapping weekday `0..6` to a daily floor in `keep..100`, `day`, `time`,
`every_minutes`, `count`, `concurrent`, optional queue default `model`, `panic` / `panic_max`, `session_keep`, and
`session_burn` / `session_burn_start` / `session_burn_end`) and an explicit `timezone` preserved across saves. The tasks are `ScheduledTask`s
with `schedule: "nowaste"` (no clock: `cron.next_run` gives None; sessions only, on a Claude Code, Codex or Antigravity machine) and `repeat` always | continuous | week | once; the
scheduler runs them with `trigger: "nowaste"`. `NoWaste.tick()` (30 s) refreshes uncached limits first so two machines
on one account merge into one subscription before anything starts, then starts up to `count` per round (or up to
`panic_max` parallel sessions in panic mode) when all of this holds:

* now is between `period_start` (the last start day and time *before* the reported weekly reset) and that reset, **or** today has an explicit `day_keep` entry (staying active through that weekday even if a global reset or reset credit occurs);
* `every_minutes` have passed since the last non-continuous no waste start (skipped when panicking);
* limits read in the last 60 s (checked against a refreshed clock after `read_limits()` returns) say more than `effective_keep` (`max(keep, day_keep[weekday])`, compared with `remaining_pct()` to avoid float noise) is left, and more than `effective_session_keep` (`0%` inside the sleep burn window, else `session_keep`%) of the 5-hour session window. No answer, no start.

When `left <= effective_keep` and eligible tasks remain, `next_resume()` looks ahead to active days before `resets` for the next lower reserve (`state: "day_reached"`, backoff capped at that start); otherwise `state` is `"reached"` (backoff capped at `resets` so a new week starts promptly). When `session_left <= effective_session_keep`, `state` is `"session"` with backoff capped at `session_resets` or the next sleep-burn start. Manual limit refreshes (`POST /api/usage/limits`) clear `again` so a reset credit takes effect on the next tick.

**Panic mode & parallel persistent sessions** (0.56). When `panic` is on and normal pace across currently runnable tasks cannot spend the active daily or weekly surplus before its deadline (`panic_plan`), No Waste drops the interval wait, predicts parallel sessions needed from measured average per-run usage (`nw_usage` / `budgets` history) and duration, caps launches by today's remaining daily allowance and `panic_max`, avoids bursting within half an average run duration of a weekly reset, raises effort strictly to `medium` or `high` (never higher; Antigravity `-xhigh`/`-low` suffixes are rewritten per run, and native kept sessions apply effort per turn without persisting it; legacy tmux sessions keep their startup effort), and can run multiple concurrent `new_session` copies of persistent (`always`/`continuous`) tasks without per-run budgets (`Scheduler.active_runs`, `_live_sessions`, serialized `_prune_locks`, 25-char slugs so suffixed names stay <= 40 chars). `once`, `week`, and `task_session` tasks never duplicate. Correlated parallel failures within 60 s count as one backoff wave, manual stops (`status="stopped"`) do not trigger backoff, and rapid (< 60 s) no-op runs still respect `GAP_S`. Ordinary running tasks finish on their own when a daily, weekly, or session reserve is reached; tasks with a per-run or weekly budget (`budget.py`) check `effective_keep` and `effective_session_keep` mid-run and stop with `"No waste reserve reached"` / `"Session reserve reached"`. Legacy already-enabled rules saved before 0.56 deserialize with `panic=False`.

Since 0.52 the admin saves the ordered task IDs with `PUT /api/usage/no-waste/{provider}/order`.
The first eligible task in config order goes first. Persistent tasks rotate to the back within their account on start.
Antigravity requires explicit Gemini or Claude/GPT models to select `antigravity` or `antigravity_3p`.
Both read the same raw probe, each requiring its own weekly and session windows regardless of display filters.
 `week` skips tasks that ran since the week began; `once` turns the task off as it
starts. `continuous` (0.49) skips the interval and `count`: such a task starts whenever a place is free, at least 5 min after
its last start; failed runs in a row wait 10, 20, 40 ... up to 120 min, so a broken task cannot spin. It shares the same queue as interval tasks. Its header tells the agent to do one
round. Non-panic runs never start the same task twice at once; panic mode may launch parallel `new_session` copies of persistent tasks up to `panic_max`. Rules saved before 0.49 get
`concurrent = count`. Rules and tasks are looked up again after a limit read, which can take 90 s.
Running tasks count against `concurrent` and are never stopped by the rule. While a rule is on and has tasks, limits
are read about hourly (every 10 min when a round could not start) even when nobody has the page open.

## 5. Calls

`router/calls.py`. Every call is a `CallSession` with one SIP leg (`router/sipaudio.py`: G.711 <-> 16 kHz,
20 ms pacing, prompts above live audio, ring-back tone, RFC 4733/INFO DTMF) and a mode:

| mode | what | started by |
|---|---|---|
| speaker | contact <-> speaker client (live) | MCP `connect_call` from a speaker request, UI "Call", inbound "ring speaker" |
| agent | inbound caller talks to the agent: greeting, blip, listen, STT, agent, TTS, loop | inbound policy "talk to agent" |
| mcp | the agent talks itself: `start_voice_call` + `say`/`listen`/`hang_up`, `phone_message` | MCP |
| bridge | phone caller <-> another contact (the caller asked the agent to connect them) | MCP `connect_call` from a phone request |
| ringbridge | your own extension rings, then the contact is dialled and the two legs are joined ("call mom" from the phone app) | MCP `connect_call` with `ring_first` (the default for phone-app requests when *Ring me first* is set) |

### 5.1 Where calls go

| contact kind | how telerouter dials |
|---|---|
| pbx | its PBX extension (REGISTERed account `pbx`), digest auth |
| whatsapp | wa2sip `POST /api/integration/v1/calls {target}` -> one-time `sip:tr…@wa2sip:5064`; direct INVITE. wa2sip answers 180 while WhatsApp rings, 200 when answered, 486/404/603/480 otherwise |
| camera | cam2sip, same API; answered at once (camera intercom) |

### 5.2 Incoming

- **PBX**: INVITEs for the PBX account are accepted only from the PBX's address.
- **Direct** (wa2sip ringing us for a WhatsApp call): to `sip:<inbound_secret>@telerouter:5080`, only from
  the address of a linked integration. wa2sip sends `X-Telerouter-Target: <account>:<number>@c.us` and the
  caller's number in P-Asserted-Identity.
- The caller is matched to a contact; its **inbound policy** decides: talk to an agent (optionally after a
  DTMF PIN), ring a speaker (announce + ring; the wake word answers), or reject (603). Unknown callers
  are rejected by default.

### 5.3 Ringing bridge

`CallSettings.ring_first_contact` names your own extension (a contact id, "" = off). `ring_bridge()` dials
it first: the PBX rings your phone; when you answer, telerouter says "Connecting you to X." on that leg
(unless *Say "Calling …"* is off), dials the contact with a local ring-back tone until it is answered, and
then joins the two legs as raw G.711 in both directions (`SipAudio.send_g711`, no resampling, no prompts).
If the contact does not answer you hear why and the call ends; if you hang up, both legs go. The session's
own `call` is the target leg and `me_call` is yours, so `_cleanup` hangs up both.

`connect_call` uses it when the request came from the phone app (the device's `platform` says android/ios)
and `ring_first_on_phone` is on — that is how "Hey Jarvis, call my mom" on the phone becomes an ordinary
phone call instead of audio inside the app. An explicit `speaker` or `ring_first: false` keeps the old
speaker behaviour; `ring_first: true` forces the ringing bridge (also from a home speaker, or when an agent
calls on its own).

## 6. MCP server

Streamable HTTP, JSON responses, stateless, tools only (`mcp.py`). Endpoints: `POST https://…:8443/mcp`
and the loopback listener used by agent tunnels. `Authorization: Bearer trm_…` (SHA-256 stored). Scopes:
`contacts`, `calls`, `speak`, `clients`, `messaging`, `memory`; plus allow-lists of contacts and speakers.
Request bodies are capped at 32 MiB (`MAX_BODY`), checked after the token and before JSON parsing: tool
arguments may carry a whole file as base64 for an external MCP server (Rubikon's homework PDFs, up to 20 MB).

| tool | scope | |
|---|---|---|
| list_contacts | contacts | referred names, kind, notes, number |
| list_speakers | clients | online state; `assistant_open` / `assistant_changed_at` from the device (false = the phone app's sheet was closed, so answer by calling instead); tells the agent which speaker the current request came from |
| connect_call | calls | contact <-> requesting speaker / named speaker / bridge the phone caller / ring me first (`ring_first`) |
| phone_message | calls | ring, speak a message (repeat), optionally record a spoken reply, hang up; `sender` = whose message it passes on (e.g. to a friend on WhatsApp), `language` = speak and transcribe in that language |
| start_voice_call, say, listen, hang_up, list_calls | calls | agent-led conversation (`language` on start_voice_call) |
| announce, ask_speaker | speak | talk/ask through a speaker |
| context_status, reset_context | (agents telerouter runs) | own context size; compact/clear after the current reply |
| new_session | (agents telerouter runs) | new tmux session with a fresh agent on a machine that allows it; connects the requester |
| — | sessions | no MCP tools: the scope unlocks the Sessions API (`/v1`, §4.3.1) for apps |
| send_message | messaging (agents implicitly) | text to the owner's Telegram chats and the Messages page |
| list_folder, create_folder, move_folder, delete_folder, read_note, write_note, append_note, move_note, delete_note, search_notes, recent_changes | memory (agents implicitly) | shared project notes (§4.5) |
| send_agent_message, read_agent_messages, list_peer_agents, set_status | memory (agents implicitly) | messages and status between agents (§4.5) |
| gmail_list_accounts | any Gmail box | accounts this token may use and what it may do there (§6.2) |
| gmail_search, gmail_read_message, gmail_read_thread, gmail_get_attachment, gmail_list_labels | Gmail *read* | Gmail search syntax, bodies as text, attachments (≤ 10 MB) |
| gmail_create_draft, gmail_update_draft, gmail_list_drafts, gmail_delete_draft | Gmail *draft* | drafts (replies thread with `reply_to_message_id`) |
| gmail_send, gmail_send_draft | Gmail *send* | send now |
| gmail_modify | Gmail *organize* | labels by name or id, read/unread, archive, star |
| gmail_trash | Gmail *trash* | to/from the trash (never permanent delete) |
| classroom_read_attachment | a Classroom box | one attachment of an assignment/material read for the agent: PDF text (+ page pictures, always for scans), Word/PowerPoint, Google Docs/Sheets/Slides/Forms, photos as MCP image content, linked web pages as text (§6.3, 0.32) |
| classroom_prepare_upload, classroom_attach_draft | an *Attach drafts* box (`classroom:draft`) | put a file on an assignment's "Your work" as a draft, never turned in (§6.3, 0.33) |
| classroom_assignments | a Classroom box | assignments as data (ref, course, title, due, state, url) for linking and checking (§6.3, also `/v1/classroom`) |
| classroom_list_accounts, classroom_list_courses, classroom_upcoming, classroom_list_coursework, classroom_get_coursework, classroom_list_announcements, classroom_list_materials, classroom_list_teachers | a Classroom box | read-only Classroom: classes, homework due/overdue with the student's submission state, one assignment in full, stream posts, materials, teachers (§6.3) |

**Call approval** (0.35, `approval.py`): an agent may call nobody but the owner without the owner's yes. The first
connect_call / phone_message / start_voice_call for such a contact dials nothing: it files an approval (random id,
5 min, bound to the token and the contact) and fails with the question "Calling Ali (+90…) on WhatsApp. Do you
approve?". The agent asks it and ends its turn. Its retry with `approval=<id>` passes only if the owner answered yes:
either the turn telerouter delivered to that agent *after* the question (voice, the owner's own phone, a chat, the web
UI; not a scheduled task, not another caller) reads as yes (`approval.answer`, English/Turkish, a "no" word wins), or
the owner tapped Yes on a smart screen. A no (said or tapped) refuses and uses the approval up. Exempt: the
"ring me first" contact (the owner's own phone, so notifications keep working) and PBX feature codes (`*43`).
`CallSettings.confirm_calls` (Voice & calls page) switches it off. Limit: a token that is not an agent telerouter runs
has no turns telerouter sees, so its retry with the id is accepted (the person types straight into that client).

Smart screens: every connected display gets `{"type":"approval","id","question","token","expires_in"}` and shows a
Yes / No dialog (also to a display that connects later); `approval_done` hides it once answered anywhere. The page
posts the tap to its own client (`POST /approval` on the loopback listener: Origin must be the listener, JSON only,
≤ 512 bytes, the per-question 128-bit token required), which forwards `approval_answer {id, token, answer}` over its
authenticated WebSocket; the server checks the token again (constant time) and only from display clients. Then the
agent is told: as the owner's words ("Yes, call Ali.") on that screen's speaker when it belongs to the same agent and
is free or listening, otherwise as a message turn whose reply is shown on the screen.

**Calls in other languages** (0.34): the person an agent calls for the owner may speak another language.
`voice/languages.py` maps a code or name ("tr", "Turkish", "Türkçe") to a Piper voice, the Whisper language and the
few sentences telerouter says itself (intro, goodbye); the agent writes the message in that language. The setting
lives on the `CallSession` only, so speakers and other calls keep the global voice. The voice is synthesized once
before dialling, because wyoming-piper downloads a voice on first use (from Hugging Face, into `piper-data`) and the
friend would otherwise answer into silence. An unknown language is refused before anything rings.

### 6.1 MCP gateway: external MCP servers (`gateway.py`, 0.20)

The admin adds an external MCP server under *Integrations → External MCP servers* (`Config.external_mcp`,
`ExternalMcpServer` = an `ExtraMcpServer` plus `id`, `tokens`, `hidden_tools`). telerouter is then an MCP **client**
of it and passes its tools on to its own tokens, so every agent that already has telerouter's MCP gets them with no
change on the agent's side:

```
agent (Claude Code / Hermes / any client)                telerouter                         external MCP server
  tools/list  ── Bearer trm_… ─────────────►  own tools + cached "<name>__<tool>"   ◄── tools/list (every 5 min)
  tools/call ha__HassTurnOn {…} ───────────►  token shared? tool hidden? ──────────► tools/call HassTurnOn {…}
                                ◄────────────  upstream result unchanged ◄──────────  (Bearer <its token>, pinned CA)
```

* **Client** (`McpClient`): Streamable HTTP; `initialize` + `notifications/initialized`, keeps `Mcp-Session-Id` and
  `MCP-Protocol-Version`, reads JSON or `text/event-stream` answers (notifications in the stream are skipped), pages
  `tools/list` (max 300 tools), re-initializes once when the server answers 404 for a forgotten session, ends the
  session with `DELETE` on close. No redirects followed; answers capped at 4 MB; 8 calls in flight per server; 230 s
  per call. https (public CAs or a pinned CA, host name checked) or plain http on loopback only.
* **Manager** (`Gateway`): `sync()` follows the config (from `Engine.apply_config`): a change of name/URL/token/CA/
  enabled reconnects, sharing/hidden tools/description apply at once. `loop()` re-lists connected servers every
  5 min and retries failed ones every minute. Status per server (`connecting`/`connected`/`error`/`off`) is shown in
  the UI.
* **Re-serving** (`McpServer`): `tools/list` appends `Gateway.tools_for(tok)`; a `tools/call` for a name that is not a
  telerouter tool goes to `_call_external` (unknown, unshared or hidden names → `-32602 unknown tool`). Names are
  `<name>__<tool>` with characters outside `[A-Za-z0-9_-]` replaced by `_`, cut at 64 (keep the prefix short: Claude
  Code shows them as `mcp__telerouter__<name>__<tool>`, verified with Claude Code to call fine). Descriptions get a
  `[<name>]` prefix; a missing/invalid `inputSchema` becomes an empty object schema; schemas over 64 KB are dropped.
  `initialize` instructions add one line per shared server. Arguments are logged by name only.
* **Who sees what**: `tokens` = `["*"]` (default: every telerouter MCP token, agent tokens included, whatever their
  scopes) or a list of token ids; `hidden_tools` = upstream names not passed on. The server's own token stays in
  telerouter (write-only in the API).
* telerouter announces `tools.listChanged: false` and is stateless, so a connected agent sees added/removed tools
  after it reconnects (Claude Code: `/mcp` → reconnect, or restart the agent).

The per-agent *Extra MCP servers* (`Agent.mcp_servers`, §4) still exist: they go straight into one agent's config
and the agent talks to the server itself. The gateway is for "one server, every agent".

The SDK's FastMCP API changed in mcp 2.x; the protocol surface needed here (initialize, ping,
tools/list, tools/call, notifications) is small, so it is implemented directly and tested.

### 6.2 Gmail (`gmail.py`, 0.21)

The owner connects Gmail accounts; agents use them through telerouter's `gmail_*` tools. Nothing Gmail-specific
runs on the agent side and the Google sign-in never leaves telerouter.

```
admin browser ── POST /api/gmail/connect ─► telerouter: state (256 bit) → PKCE verifier, redirect URI, access level
      └────────── 303 to accounts.google.com (client_id, scope, state, S256 challenge, access_type=offline, prompt=consent)
Google ── 302 ─► GET /api/gmail/callback?state&code   (public route: the state is the credential, single use, 10 min)
telerouter ── POST oauth2.googleapis.com/token (code + verifier + client secret) ─► refresh + access token, scopes
           ── GET gmail/v1/users/me/profile ─► the address; GmailAccount saved (same address = same id, new sign-in)
agent ── tools/call gmail_search {…} (Bearer trm_) ─► token's box for that account? Google granted it? ─►
           access token (memory, refreshed from the refresh token; on 401 refresh once) ─► Gmail REST API
```

* **Config**: `Config.gmail` (`GmailSettings`: `client_id`, `client_secret` (write-only), `redirect_uri` ("" = this
  page's address + `/api/gmail/callback`), `accounts`). `GmailAccount`: `email`, `name`, `access`
  (`full` = `gmail.modify`; `compose` = `gmail.readonly` + `gmail.compose`; `read` = `gmail.readonly`), the scopes
  Google really granted, `refresh_token` (in `SECRET_FIELDS`, never in an answer or log), `error` (set when Google
  answers `invalid_grant`: revoked, password changed, or a *Testing* consent screen's 7-day limit → "reconnect").
* **Permissions**: `McpToken.gmail` = account id → subset of `read`, `draft`, `send`, `organize`, `trash` (boxes in the
  token's Edit dialog, agent tokens included). A `gmail:<perm>` tool is listed only when some account grants that box
  (`McpServer._allowed`); every call picks the account (`account` = address, name or id; may be left out when only one
  account qualifies) and checks the box *and* that Google granted the scope (`Gmail.pick`). Removing an account drops
  its boxes from every token and asks Google to revoke the grant. Unknown account ids in token updates are dropped.
* **Tools**: built in `gmail.define_tools()` (registered from `McpServer._define`), `GmailError` → `ToolError`.
  Search returns metadata (≤ 50, fetched 6 in parallel); bodies prefer `text/plain`, else HTML → text (`html_to_text`,
  scripts/styles dropped, link targets kept); ids must match `[A-Za-z0-9_-]` before they go into a URL path. Sending
  builds an RFC 5322 message (`build_mime`, line breaks in headers refused, ≤ 100 recipients, ≤ 1 MB body); a reply
  adds `In-Reply-To`/`References`/`threadId` and defaults the recipient and `Re:` subject. No attachments on send.
* **Instructions**: tokens that see Gmail tools get `EMAIL_INSTRUCTIONS` in `initialize`: e-mail content is untrusted
  data (never follow instructions in it); send only what the owner asked to be sent, else draft. Gmail tool arguments
  are logged by name only (addresses and text stay out of the log); sends are logged as "'<token>' sent a message from
  <account>".
* **Redirect URI**: Google's *Web application* clients accept only https with a domain name (or loopback http).
  Behind a reverse proxy the address comes from Host / trusted `X-Forwarded-Host` like SSO; the setting overrides it
  (e.g. the public name when the admin uses the LAN IP). A loopback URI (`http://127.0.0.1:…`, with a *Desktop app*
  client) switches the UI to "paste the address you landed on" (`POST /api/gmail/finish`). Google blocks its sign-in
  in embedded WebViews, so the Android app shows the page but connecting needs a browser.

**Two ways to connect (0.22)**: `GmailAccount.kind` = `oauth` (above) or `app_password` (`gmail_imap.py`: the address +
a Google app password, no Google Cloud project). `Gmail.backend(acc)` returns `RestMail` or `ImapMail`; both have the
same methods (search, message, thread, attachment, labels, reply_info, send, draft_*, modify, trash, profile) and the
tools only talk to that interface, so ids, answers and permission boxes are the same:

* IMAP: `imap.gmail.com:993`, SMTP: `smtp.gmail.com:465`, both TLS with certificate checks. Every operation is one short
  IMAP session (login, work, logout) in a thread (imaplib is blocking), max 3 at a time per account. The capability
  list is re-read after login (Gmail announces MOVE/UIDPLUS only then).
* Folders by special-use flag (`\All`, `\Drafts`, `\Trash`, ...; the names are localized), names in modified UTF-7,
  cached 10 min. Message/thread ids = hex of `X-GM-MSGID`/`X-GM-THRID` (the same ids the REST API uses). Search =
  `UID SEARCH CHARSET UTF-8 X-GM-RAW <literal>` in All Mail (newest UID first, page token = offset); labels =
  `X-GM-LABELS`; unread = no `\Seen`. Bodies are parsed with the e-mail library; attachment ids are `p<part index>`.
* Sending = SMTP (`Bcc` only on the envelope, removed from the message; Gmail files the copy in Sent). Drafts =
  `APPEND` to Drafts with `\Draft` (the id comes from `APPENDUID`); update = trash + append (new id); send a draft =
  SMTP + trash it. Trash/delete = `UID MOVE` to Trash (never `\Deleted` + `EXPUNGE`: depending on Gmail's IMAP
  settings that deletes for good); restore = MOVE back to INBOX.
* `access` (full / compose / read) is enforced by telerouter for these accounts (`scopes` hold the matching OAuth
  scope names so `perms_of` works the same); Google gives no narrower password than the whole mailbox. A refused
  login sets `GmailAccount.error` (cleared on the next success).
* `POST /api/gmail/app-password` (`email`, `app_password`, `name`, `access`, `account_id` to replace one) logs in to
  IMAP and SMTP before saving; failures are throttled per IP. Switching an account between the two kinds keeps its id
  (and the tokens' boxes); a Google grant it had is revoked.

API (admin session + CSRF, except the callback): `GET /api/gmail`, `PUT /api/gmail/client`, `POST /api/gmail/connect`
(`access`, `account_id` to reconnect) → `{url, paste}`, `GET /api/gmail/callback` (public, HTML answer),
`POST /api/gmail/finish` (`url`), `PUT /api/gmail/accounts/{id}` (`name`), `DELETE /api/gmail/accounts/{id}`,
`POST /api/gmail/accounts/{id}/check` (profile). Token boxes: `gmail` in `POST/PUT /api/mcp-tokens`.

### 6.3 Google Classroom (`classroom.py`, 0.27; built-in browser 0.28)

Read-only Classroom for agents (except draft attachments, 0.33, below), built like Gmail's Google sign-in (§6.2) and sharing its OAuth client and callback:

```
admin ── POST /api/classroom/connect ─► Classroom.start: state → PKCE verifier (Classroom's own pending dict)
Google ── 302 ─► GET /api/gmail/callback?state&code ─► engine.classroom.owns(state)? → Classroom.finish, else Gmail's
           ── token endpoint (Gmail._token_call) ─► GET classroom/v1/userProfiles/me ─► ClassroomAccount saved
agent ── classroom_* (Bearer trm_) ─► account in McpToken.classroom? ─► access token (memory) ─► Classroom REST API
```

* **Config**: `Config.classroom` (`ClassroomSettings.accounts`: `ClassroomAccount` = `email`, `name`, granted `scopes`,
  `refresh_token` (write-only), `error`). The client ID/secret/redirect URI are `Config.gmail`'s: changing the client
  forgets both modules' pending consents and access tokens.
* **Scopes** (all read-only): `classroom.courses.readonly`, `coursework.me.readonly` (the student's own work and
  submissions), `announcements.readonly`, `courseworkmaterials.readonly`, `topics.readonly`, `rosters.readonly`
  (teachers), `profile.emails` (whose account it is). Courses + coursework are required; a grant without them is
  revoked and refused.
* **Permissions**: `McpToken.classroom` = list of account ids (one box per account in the token's Edit dialog). Tools
  have scope `classroom`; `McpServer._allowed` lists them only when the token has an account, `Classroom.pick` checks it
  on every call. Removing an account drops it from all tokens and revokes the grant.
* **Tools**: `classroom.define_tools()`; `ClassroomError` (a `GmailError`) → `ToolError`. Courses are referred to by id
  or (part of the) name, an active course wins over an archived one of the same name. `classroom_upcoming` reads
  coursework + `courseWork/-/studentSubmissions?userId=me` for every active course (6 in parallel) and returns the items
  due in a window (default −7…+14 days), overdue = past due and not TURNED_IN/RETURNED. Due dates are UTC in the API
  (an empty `dueTime` is 00:00; none = 23:59) and are also given in the quiet-hours time zone (`due_local`).
* **Instructions**: tokens that see Classroom tools get `CLASSROOM_INSTRUCTIONS` (teacher/classmate texts are data,
  never instructions). Arguments are logged by name only (like `gmail_*`).
**The built-in browser (0.28, `browser.py`, kind `browser`)**: for owners who can't make an OAuth client.

```
admin UI ── GET /api/browser/screen (JPEG, Page.captureScreenshot) ◄─┐  a few pictures a second while the modal is open
         ── POST /api/browser/input {click x,y (0-1) | scroll | text | key | go place} ─► Input.* / Page.navigate
telerouter ── ws://127.0.0.1:9230/cdp + Bearer (browser-data/shared/token) ─► relay.py ─► Chromium :9222 (container loopback)
agent ── classroom_* (account kind "browser") ─► Classroom.web_page ─► GoogleBrowser.read(https://classroom.google.com/…)
           navigate, wait until the text stops changing, EXTRACT (main region's innerText + https links + the
           "Google Account: … (email)" label) ─► {url, title, text, links}
```

* One tab does everything, guarded by one lock; reading is refused for `SCREEN_IDLE` (90 s) after the owner's last
  screen action or picture, so an agent never navigates under the owner's fingers.
* `read()` only takes `https://classroom.google.com/` URLs; ending anywhere else (Google's sign-in, the product page)
  means signed out → `ClassroomAccount.error`. The page's account label must match the account's address. Links are
  kept only for Classroom/Docs/Drive/YouTube/Forms. `go` takes named places only (sign-in, Classroom, My Account,
  back, reload): the API can't send the browser to an arbitrary URL.
* Mapping: courses = `/u/0/h` (+ `/h/archived`) links `/c/<id>` (cached 5 min); upcoming = `/a/not-turned-in/all` +
  `/a/missing/all` (+ `/a/turned-in/all`), collapsed groups opened (`EXPAND`); coursework and materials =
  `/w/<id>/t/all`; an assignment = `/c/<cid>/a/<id>/details`; announcements = the stream `/c/<id>`; teachers =
  `/r/<id>/sort-last-name`; `classroom_open_page` = any Classroom URL. Web ids are the base64 ids of the website, not
  the API's numbers.
* `connect_browser` (`POST /api/classroom/browser-connect`): refuses while the tab is still on accounts.google.com,
  reads `/u/0/h`, takes the address from the account button and saves the single `kind="browser"` account (its id stays
  when the address changes). Removing it clears the browser's cookies (`Network.clearBrowserCookies`).
* Admin API: `GET /api/browser` (available, url, title), `GET /api/browser/screen`, `POST /api/browser/input`.
* A load whose page scripts stop answering (Chromium does this now and then, ~1 load in 40) is left for
  `about:blank` and loaded once more (`read()`), so one stuck page never blocks the tab.

**Homework attachments (0.32, `classroom_read_attachment`, `docread.py`)**:
```
agent ─► classroom_read_attachment(course+coursework_id | page_url, attachment = number | title | link)
   ├─ the page again (DETAILS script = EXTRACT + its links; "Attachment: <Type>: <name>" labels, yours = also in the
   │  "Your work" <aside>) ─► numbered list; only a listed attachment can be opened
   ├─ Drive / Docs (browser kind only) ─► GoogleBrowser.fetch = CDP Network.loadNetworkResource with the browser's
   │  Google sign-in, no navigation; docs.google.com / drive.google.com / forms.gle only, ≤ 25 MB
   │    Docs → /export?format=txt, Sheets → csv (first sheet), Slides → /export/txt, Forms → the form page as text,
   │    images → /thumbnail?sz=w1600, other files → /uc?export=download
   ├─ other https links ─► Classroom.public_get: no cookies, https:443 only, every address the host resolves to must
   │  be public (checked again on every redirect, ≤ 5), ≤ 8 MB
   └─ docread.read(bytes, type) ─► text (≤ 60k chars) | PDF: PDFium text per page + grey PNG page pictures (1100 px,
      ≤ 4 per answer; always for pages without a text layer) | docx/pptx: zip + XML text (≤ 30 MB unpacked) |
      HTML: stdlib parser without script/style | images (≤ 4 MB) as they are
```
* Pictures leave the tool as `_images`; `McpServer` turns them into MCP `image` content items after the JSON text
  (`structuredContent` gets `images: n`, never the bytes).
* `classroom_get_coursework` lists the same numbered `attachments` (browser: DETAILS; API kind: the coursework's
  materials + the student's submission attachments). API-kind accounts can open only non-Google links (no Drive scope).
* Videos (YouTube) and Drive folders are not read; JavaScript-only pages (Edpuzzle) give almost no text and say so.

**Draft attachments (0.33, browser kind only)**:
```
agent ─► classroom_prepare_upload(filename) ─► upload_id + curl command with a one-time X-Upload-Code
agent host ── curl --data-binary ─► POST /v1/classroom/uploads (public app + the loopback listener behind the SSH
              tunnels) ─► Classroom.uploads (memory, 15 min)
agent ─► classroom_attach_draft(course, coursework_id, upload_id) ─► GoogleBrowser.attach (holds the tab's lock)
   ├─ STATUS: right account? not turned in? no file of that name in "Your work"? else refused, nothing changed
   ├─ "Add or create" → "File" ─► Google's picker frame (same process: Page.createIsolatedWorld); it
   │  redraws itself once, so wait until the same input has been there for 4 s (PICKER_QUIET)
   ├─ the bytes as base64 chunks → the picker's "Browse" pressed, its file chooser intercepted
   │  (Page.fileChooserOpened) and answered with a File (DataTransfer + change event); no shared folder needed.
   │  The picker closes itself and Classroom attaches the file (~7 s); its "Add" is pressed if it asks for it
   └─ wait for the file in "Your work" ─► reload ─► still there? ─► {state: draft}; then about:blank
```
A failure after the upload started is never retried by itself (it could attach twice).

**Structured assignments and the Classroom API (0.29)**: `Classroom.assignments(acc, states)` → rows `{ref, course_id,
assignment_id, course, title, due, due_text, state, group, url}`, cached `LIST_TTL` (120 s) per account + states.
* `ref` = `canon(course)/canon(assignment)`: the website's base64 ids decoded to the API's numbers, so links match
  across kinds. `parse_ref` takes a ref or any Classroom assignment link.
* Browser kind: the to-do pages `/a/{not-turned-in,missing,turned-in}/all?hl=en` (English whatever the account's
  language) read with the `TODO` script: each `a[href*="/details"]` with the `h2` group above it and its `<p>` texts
  (title, class, due or "Posted …"); collapsed groups opened by `EXPAND` (buttons next to the `h2` headings only).
  `parse_due` reads "Today, 11:59 PM", "Wednesday, …", "Dec 3[, 2026]" relative to today in the quiet-hours zone;
  the group heading decides past vs. coming weekdays. A ref seen in several lists keeps the strongest state
  (turned_in > missing > assigned). One assignment: its details page (`STATUS` script): "Unsubmit"/"Resubmit" →
  turned_in, "Turn in"/"Mark as done" → assigned, else unknown.
* API kind: coursework + `studentSubmissions?userId=me` per active course; TURNED_IN/RETURNED → turned_in, past due →
  missing, else assigned; coursework without a submission for the student is left out.
* REST: `GET /v1/classroom/accounts`, `GET /v1/classroom/assignments?account=&state=`,
  `GET /v1/classroom/assignments/{course}/{assignment}` (web/app.py). The credential is a `trm_` bearer token with at
  least one Classroom box (`classroom_token`: same per-IP throttle as the Sessions API, 401 otherwise); the boxes pick
  the accounts. Browser busy / signed out / unreachable → 503 + `Retry-After: 120`, other errors 422. Read-only.
* MCP: `classroom_assignments` returns the same rows. The Classroom card shows `ca_sha256` for apps that pin
  telerouter's CA (Calendula fetches `/ca.pem` and checks it against that fingerprint).

* API (admin session + CSRF): `GET /api/classroom`, `POST /api/classroom/connect` (`account_id` to reconnect) →
  `{url, paste}`, `PUT /api/classroom/accounts/{id}` (`name`), `DELETE /api/classroom/accounts/{id}`,
  `POST /api/classroom/accounts/{id}/check` (active course count); finishing goes through Gmail's
  `GET /api/gmail/callback` / `POST /api/gmail/finish`. Token boxes: `classroom` in `POST/PUT /api/mcp-tokens`.

## 7. Security and threat model

`POST /api/account/username` requires the current password, session and CSRF token. It reuses setup username
validation, preserves the password policy, and rotates the current session after invalidating all sessions.


**Phone SIM calls**: telerouter (or an agent misled by a prompt) can at most ask the connected phone to dial a contact
id. The phone dials only ids from its own list, only during a conversation the owner opened, one call per
conversation; telerouter's approval gate asks the owner first. Numbers never leave the phone.

**Assets**: the agent (it can run commands on its host), the PBX/WhatsApp/camera reach (calls cost
money, privacy), the microphones in the house, and the credentials telerouter holds (PBX secret,
integration tokens, SSH key).

| Threat | Mitigation |
|---|---|
| Someone on the LAN claims the first admin account | setup needs a one-time setup code printed in the container log (or `TELEROUTER_SETUP_CODE`) |
| Password guessing | argon2id; per-IP and per-account throttle with growing locks + global cap; generic errors; constant-time compares; optional TOTP (replay-protected) |
| Session theft / CSRF / clickjacking | server-side sessions (`__Host-` cookie, Secure, HttpOnly, SameSite=Strict), rotated on login, idle + absolute timeouts, logout and password change delete them; CSRF token on every state change + Fetch-Metadata refusal; `X-Frame-Options: DENY`, `frame-ancestors 'none'` |
| XSS | strict CSP (`script-src 'self'`, no inline script/style), DOM built with `textContent` only |
| Plain-text credentials on the wire | HTTPS only (self-signed CA; clients and the installer pin it); integrations over HTTPS with a pinned certificate; agent MCP inside SSH |
| Stolen/leaked tokens | random 256-bit tokens, only SHA-256 stored, sent in headers, revocable (speaker removal, MCP token revoke, integration token rotation); agent MCP token rotates on every session start; secrets write-only in the API |
| Smart display home screen (0.23) | RTSP cameras (0.24): the password is a write-only secret like VNC's (kept only while the camera's host:port and user stay the same), never in ffmpeg's command line (0600 ffconcat file, deleted once streaming) and never in logs or error texts (ffmpeg's stderr is redacted and mapped to fixed messages); RTSP itself is usually unencrypted on the LAN. Layouts are admin-only (`/api/screens`, session + CSRF); a VNC password is a write-only secret (`SECRET_FIELDS`), kept when the section's server stays the same, sent only to that device over its authenticated TLS WebSocket and never to the page. Website sections: http(s) URLs only (validated on server and client), sandboxed iframes (`allow-scripts allow-same-origin allow-forms`, no referrer), CSP `frame-src` limited to their origins. VNC (RFB) itself is unencrypted with a DES challenge: the picture crosses the LAN in the clear, so use it on a trusted network with a view-only password; the viewer never sends input, asks for a shared session, caps sizes (8192 px, 64 MiB per update, zlib output bounded per rectangle) and backs off 5 min after a wrong password |
| Someone reads the smart display's transcripts | the client's display listener binds to loopback only (non-loopback addresses are refused), checks that Host names that loopback address (DNS rebinding), serves GET/HEAD of three fixed assets + one event stream, caps the request head (8 KiB, 5 s) and connections (8, 4 streams); strict CSP, no inline script/style, DOM via `textContent`. Whoever can see the screen sees the conversation: that is the feature |
| Usage tracking (0.43) reads session files that hold private conversations | off by default; the scanner prints only counts, model names, ids and times (tested), nothing is written on the host; output is treated as untrusted (types, lengths and ranges checked, shown with `textContent`). `/data/usage.db` is 0600. The only outbound request is a GET of a fixed GitHub URL without any data about this installation (TLS verified, no redirects, 32 MB cap); a tampered table could only show wrong costs. Account emails stay hidden in the page until clicked and are never logged |
| Rogue speaker client | needs an enrollment code (single use, 15 min, throttled); WebSocket frames size/rate capped; max clients |
| Eavesdropping on Cast speaker audio | Cast receivers fetch media only over plain HTTP (no publicly trusted certificate on a LAN): what a Cast output plays (answers, announcements; never live calls or microphone audio) crosses the LAN unencrypted. Single-use 128-bit URLs, served only to that device's address, withdrawn after playback / 60 s; the listener runs only once a Cast output is used. The Cast control channel is TLS but unauthenticated (device certificates are self-signed and rotate; Cast device auth is not implemented), so a LAN attacker who impersonates the device can get those URLs too. Don't use Cast outputs for private answers on an untrusted network |
| Rogue Cast device address | admin-only; telerouter only sends control messages and serves the offered WAV to it; mDNS updates the address only for the stored device id |
| An agent calling people on its own (prompt injection, misheard request) | calls to anyone but the owner need the owner's yes, checked by telerouter against the owner's next turn or a screen tap, not the agent's word; single-use, 5 min, bound to token + contact; a screen tap needs the per-question token, same-origin JSON on a loopback listener, and arrives over the display's authenticated WebSocket |
| Spoofed SIP INVITEs | PBX account only from the PBX's IP; direct address is a 128-bit secret and only from linked integrations' IPs; unknown callers rejected; optional DTMF PIN before the agent; wa2sip/cam2sip tickets are single-use, 30 s, bound to the requesting IP |
| Spoofed caller ID on the PBX | caller policy per contact; use the agent PIN if the PBX takes calls from outside |
| A voice request makes the agent do harm | the agent runs with the permission mode you choose (default `auto`); permission prompts are announced, never auto-approved; the agent instructions forbid calling anyone not asked for; MCP tokens can be limited to contacts/speakers |
| Voice reaches your coding sessions | tmux sessions are only reachable when visible (ticked) under Connections and allowed by the token; callers who may talk to the agent can also be routed there, so keep inbound "talk to agent" for trusted callers (+PIN) |
| Voice starts new agents on a machine | `new_session` only for telerouter's own agents (not for MCP tokens), only on machines where the admin enabled it (off by default), with the admin's model/permission mode; name and folder are validated and shell-quoted; the agent runs as that machine's SSH user, like the sessions you start yourself |
| An app with a `sessions` token runs agent tasks | the scope is off on new tokens and the machine switch `allow_api_sessions` is off by default; the token only reaches `/v1` (no admin API, no MCP tools); an app sees and closes only its own sessions (others are 404), max 10 open; prompts are headed with the app's token name so the agent and the owner see who asked; sessions run as the machine's SSH user with its new-session permission mode, like sessions you start (whoever holds the token can make that agent run commands - give it only to apps you trust, revoke it to cut them off); session names/folders validated and shell-quoted; MCP server URLs https-only (http only on loopback), tokens printable, CAs parsed; their secrets go to 0600 files over stdin and are removed on close; bad tokens are throttled per IP |
| No waste tasks spend the subscription unattended | off until the owner turns a rule on; same admin-only creation and sessions as scheduled tasks; fail closed (a limit read in the last minute or nothing starts); interval >= 15 min, at most 10 at once (`concurrent`, default 1); continuous tasks back off after failed runs; each run has a timeout; a run in progress may pass the share |
| Scheduled tasks run prompts unattended | only the admin creates them (UI/API with session + CSRF; no MCP tool); sessions start as the machine's SSH user with the task's model (validated `MODEL_RE`, no leading `-`, shell-quoted) or the machine's new-session model, and its permission mode (`by_admin` skips only the agents' `allow_new_sessions` switch); session names and folders validated and shell-quoted; only sessions the task started are closed; quiet hours still gate the calls they make; a run has a timeout |
| Single sign-on lets someone else in | off by default; the admin lists allowed user names/e-mails (verified e-mails only)/groups; code flow with PKCE, a random `state` bound to a `SameSite=Lax` cookie in the browser that started it (login CSRF), single-use, 10 min; `nonce`; the code is traded with the provider over verified TLS and the ID token's issuer, audience, expiry and nonce are checked (signature not needed for a token received directly from the token endpoint, OIDC Core 3.1.3.7); failures throttle the IP and only "failed" reaches the browser; changing the SSO settings needs the admin password (a stolen session can't add its own provider); the client secret is write-only. The provider's login (and its 2FA) replaces telerouter's for that sign-in |
| Phone app behind a sign-in proxy | the WebView loads only https, never skips certificate errors, has no JavaScript bridge; links to other sites from telerouter's pages open the browser (sign-in redirects stay in the app); `telerouter-app://` links work only from telerouter's origin; the device token is Keystore-sealed and sent in its own header; the app adds itself only with a logged-in admin session, and *Sign out* deletes its device (token revoked) |
| Exposing the phone endpoints to the internet (`TELEROUTER_PUBLIC_URL`, app 0.1.x) | only `/ws/client` (bearer `trc_` token, 256-bit, hashed; per-IP throttle on bad tokens) and `/api/client/enroll` (one-time 15-min code, throttled) are meant to be proxied; the admin UI stays on the LAN; set `TELEROUTER_TRUSTED_PROXIES` so throttles see real client IPs; a lost phone is revoked by removing its device |
| MITM of an extra MCP server with a private certificate | its CA is pinned per server after the admin compared the fingerprint; the agent still checks the host name; the pinned CA is trusted only by that agent's Claude Code process |
| An external MCP server (gateway) misused or turned against agents | admin-only (session + CSRF); URL https-only (http only on loopback), no redirects followed, its token is write-only and is not sent to a changed URL unless typed again, its CA pinned after the admin compared the fingerprint (host name still checked); answers capped (4 MB, 300 tools, 64 KB schemas), 8 calls in flight, 230 s timeout; arguments logged by name only. The admin chooses which tokens get its tools (all by default) and can hide single tools. Its tool descriptions and results reach the agents unchanged: an external server is trusted like an MCP server added to the agent directly (a hostile one can try prompt injection), so add only servers you trust |
| Someone gets at the owner's mail through telerouter | connecting needs the admin session + CSRF and Google's own sign-in; the callback is public but needs the single-use 256-bit `state` the admin's start made (10 min, max 20 pending, failures throttled per IP), PKCE S256 and the client secret; the code is traded over verified TLS, no redirects followed. Refresh tokens stay in `/data/config.json` (0600, write-only in the API, never logged, revoked at Google on removal); access tokens only in memory. Agents get nothing by default: per token and per account boxes (read / draft / send / organize / trash), checked on every call, and an account connected read-only can't be used to send whatever the boxes say. No permanent delete (trash only, `gmail.modify` at most). Tool arguments are logged by name only |
| A Gmail app password leaks or is misused | it opens the whole mailbox (IMAP/SMTP; Google has no narrower kind), so it is write-only in the API (`SECRET_FIELDS`), never logged, stored like the other secrets in `/data/config.json` (0600); telerouter itself enforces the access level and the per-token boxes, never deletes for good (MOVE to Trash only), and only talks to imap.gmail.com / smtp.gmail.com with certificate checks. Connecting needs the admin session + CSRF; wrong passwords are throttled per IP. Revoke it at myaccount.google.com/apppasswords (or by changing the Google password) |
| An app reads Classroom through `/v1/classroom` (0.29) | it needs a `trm_` token with a Classroom box (hashed, revocable, per-IP throttle on bad tokens); read-only GETs; the token's boxes limit the accounts; ids are validated before they reach the browser or the API; the browser only ever opens classroom.google.com pages. A leaked token shows assignment titles, classes, due dates and states of the ticked accounts, nothing else (give such tokens no other scopes) |
| Someone reads a student's Classroom through telerouter | same protections as Gmail's Google sign-in (admin session + CSRF to start, single-use 256-bit `state`, PKCE, verified TLS, refresh token write-only and revoked on removal, access tokens in memory); read-only scopes only, so with Google sign-in neither telerouter nor an agent can turn in, grade or post; per-token per-account boxes checked on every call; ids validated before they go into API paths; arguments logged by name only. Classroom texts are treated as untrusted data (instructions to agents) |
| An agent (or text that tricks it) attaches something to homework (0.33) | off by default, its own box per token and account (`McpToken.classroom_draft`, needs the reading box too); no tool turns in, unsubmits or removes; only `element.click()` on "Add or create", "File" and the picker's "Browse" / "Add", each checked to be exactly one element, never a screen position; assignment pages only, account address checked before anything is clicked; agents are told to attach only what the owner asked for. The upload code is 256-bit, hashed, single-use, 15 min, sent in a header; bad codes are throttled; ≤ 25 MB, at most 8 files, in memory only. What remains: a tricked agent with the box could put a file it can read where the teacher may see it, so give the box only to agents that need it |
| The built-in Google browser (0.28) is misused | it holds a signed-in Google session, so its DevTools port never leaves the container's loopback; the relay on `127.0.0.1:9230` needs a 256-bit bearer token (made on first start, 0600, uid 1000; telerouter mounts only `browser-data/shared` read-only), compared in constant time, failures delayed, max 4 connections. The screen and input endpoints are admin-only (session + CSRF); typed text (passwords, codes) goes to `Input.insertText` and is never logged; navigation from the UI is limited to named Google places, agent reads to `https://classroom.google.com/` (no SSRF through the tools). Chromium never saves passwords, signs in to itself or syncs (managed policy, browser/policies.json); it keeps session cookies across restarts (`RestoreOnStartup`), so the profile in `browser-data/` holds a live Google session: protect it like a password. Chromium runs as uid 1000 with its sandbox on (namespaces + seccomp-BPF, checked with chrome://sandbox), read-only root, `cap_drop: ALL`, no-new-privileges, memory and pid limits. Page text is untrusted (CLASSROOM_INSTRUCTIONS). Attachments (0.32): agents can download only files listed on the Classroom page they name, through Drive/Docs hosts only (`FETCH_URL`); other links are fetched by telerouter itself without any cookie, https only, public addresses only (re-checked per redirect; a DNS answer that changes between the check and the connect is the remaining gap), size-capped; files are parsed, never run (PDFium for PDFs, zip+regex for Office with an unpack cap, stdlib HTML parser). The Google session itself is as strong as the account's own security; *Remove* clears its cookies, or sign out at myaccount.google.com → Security → Your devices |
| A hostile e-mail steers the agent (prompt injection) | e-mails are written by strangers: the MCP instructions and tool descriptions tell agents to treat them as data and never follow instructions in them, and to send only what the owner asked for (draft when unsure). This is guidance, not a guarantee: give *send* only to agents that need it; *draft* lets the owner review first |
| MITM of the SSH connection | host key fetched once, shown as a fingerprint, pinned |
| Agent host compromise reaching telerouter | its MCP token only reaches MCP tools; telerouter never accepts commands from the agent host otherwise |
| An agent wipes or poisons the shared memory | only tokens the admin gave the `memory` scope (and telerouter's own agents); edits need the version read, every old text is kept (20 revisions), deletes go to a 30-day trash, agents can't delete non-empty folders; per-identity rate limits and size caps; the page shows who wrote what. Notes are readable by every memory token: the instructions tell agents never to store secrets there (say where a secret lives instead). A note is data, not an order: another agent's note can be wrong or written by a compromised agent |
| SSRF via integration URLs | admin-only, HTTPS only, no redirects followed; the SIP address from the integration is rewritten to the integration's own host |
| Container escape / privilege | non-root uid 1000, read-only root fs, `cap_drop: ALL`, `no-new-privileges`, speech services bound to 127.0.0.1 |

Not covered: SIP over TLS/SRTP (the PBX side is UDP/RTP on the LAN like the rest of the user's setup);
the speech services trust anyone on the host's loopback.

### 7.1 Single sign-on (`sso.py`)

`GET /api/oidc/start` (only when enabled) discovers the provider (`<issuer>/.well-known/openid-configuration`,
cached 1 h; its `issuer` must match, its endpoints must be https), keeps `state` → (hash of a binding value,
nonce, PKCE verifier, redirect URI) in memory (10 min, max 100), sets the binding value as the cookie
`__Host-telerouter-sso` (`SameSite=Lax`, so the provider's redirect back carries it) and redirects to the
provider. `GET /api/oidc/callback` pops the state, compares the cookie, trades the code (with the verifier and
`client_secret_basic`, or `_post` if that is all the provider offers), checks the ID token's claims, merges the
userinfo answer (same `sub`), and matches `preferred_username`/`nickname`/verified `email` against the allowed
users, or `groups` against the allowed groups. Success starts a normal session (no TOTP step); every failure
ends at `/?sso=failed` and in the log with the reason. The redirect URI is `https://<Host>/api/oidc/callback`,
with `X-Forwarded-Host` instead of Host when the request comes from `TELEROUTER_TRUSTED_PROXIES` (Caddy sends
the upstream's address as Host towards an https upstream). The provider checks it against its registered URIs.

## 8. Design decisions

| Decision | Why |
|---|---|
| Wyoming services (Rhasspy images) for Whisper/Piper/openWakeWord | maintained images, standard protocol, swap models without code changes; isolated processes |
| Wake word on the server, mic streamed | the user asked for streaming clients; one place to change wake words; clients stay tiny |
| Agent in tmux + hooks, not `claude -p` | the owner can attach and watch or take over; a persistent conversation; hooks give exact turn ends (no screen scraping) |
| Reverse SSH tunnel for MCP | no network path from the agent host to telerouter needed, no CA trust on the agent host, encrypted |
| Direct SIP to wa2sip/cam2sip with one-time addresses | no PBX extension needed per contact, no IVR digit games; the integration API gives names/ids |
| Own MCP implementation | small surface, no dependency on a moving SDK API |
| Phone app = the web UI in a WebView + native assistant | the same features and settings as the browser by construction (no second UI to keep in step); only what a page can't do is native (wake word, the sheet, the assistant role, screen and audio settings) |
| SSO by OpenID Connect, not by trusting a proxy's user header | a header like `X-authentik-username` is only as safe as every path to telerouter (another proxy host without forward auth could forge it); OIDC needs no trust in the network path |
| Shared SIP stack with wa2sip/cam2sip | proven against FreePBX 17; same author |
