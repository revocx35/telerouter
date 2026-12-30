# telerouter

**An agentic smart-speaker manager and voice router.** Say *"Hey Jarvis, call my dad"* to a speaker in
your kitchen: telerouter hears the wake word, transcribes what you said, hands it to your AI agent
(Claude Code, Codex or Hermes running on your machine), the agent finds "dad" in your contacts and asks
telerouter, through MCP, to call him on WhatsApp, and the call is connected to the kitchen speaker.

- **Speakers**: tiny clients for **Linux and macOS** stream their microphone and play what the server
  sends. Wake word (openWakeWord), speech-to-text (Whisper) and text-to-speech (Piper) run on the server.
  The Android app can instead recognise and speak on the phone (Android's on-device speech services) and send
  only the words: faster, and better with background noise.
  Closing the phone after submitting a request lets it finish silently. Use Cancel to interrupt it.
  A speaker is virtual: it takes its **microphone** from one device and its **output** from the same or
  another one, including **Google Cast speakers** (Nest, Mi Smart Speaker, any Chromecast built-in). Use a
  laptop's microphone with the good loudspeaker of a Cast speaker in the same room.
- **Agents & machines → Configure voice agent** selects an enabled native base agent for speakers and
  incoming assistant calls. Specific speaker and caller assignments take priority. Pick a model, effort
  (Claude or Codex) and advised context in thousands of tokens. Blank values inherit the base settings.
  Zero disables automatic compaction on voice turns. Voice shares the base conversation and tools, so
  summarizing it affects future turns too. Choose **Follow default agent** to remove all voice overrides.
- **Agents** connect over pinned SSH. Native sessions use Claude Code structured output, Codex App Server
  or Hermes ACP. Existing interactive Claude Code and Hermes sessions can still use tmux.
- **Router**: one SIP extension on your **PBX** (FreePBX/Asterisk), direct links to
  [wa2sip](https://github.com/revocx35/wa2sip) (WhatsApp calls) and
  [cam2sip](https://github.com/revocx35/cam-to-sip) (cameras). Calls can go to a speaker, to the agent
  (call telerouter from your phone and talk to your agent), or to another call.
- **tmux sessions in the browser**: *tmux sessions* lists every session on your machines (the agents' own
  included) with the agent running in each, and opens one as a terminal you can read and type into — drawn
  from the pane's text, not a VNC/video stream. Start sessions there (`claude`, `hermes` or a plain shell)
  and close them.
- **Usage**: what Claude Code and Codex used on your machines (tokens, cost at API prices, by model, day or hour) and
  what is left of your subscription limits.
- **MCP server**: your agent, or any other MCP client, gets tools to list contacts, call people, leave
  phone messages (also to a friend, in their language), talk on calls and announce things on speakers.
- **Connections**: your PBX extensions, WhatsApp contacts, cameras and **tmux sessions** (your own Claude
  Code sessions on your machines), grouped, with the names *you* use ("referred name": what the agent sees
  and what you say). *"Connect me to the wa_logger tmux"* switches your speaker or phone call to that session
  until you say *"back to Jarvis"*.

Secure by default: no default password (setup code), argon2id, lockout, optional TOTP, CSRF, strict CSP,
HTTPS everywhere with certificate pinning, tokens stored as hashes, scoped MCP tokens, hardened containers.
Details and the threat model: [ARCHITECTURE.md](ARCHITECTURE.md).

## Install the server

Needs Docker with Compose on a Linux host on your LAN (an LXC with nesting works). 4 CPU cores and 4 GB
RAM are comfortable for Whisper `small-int8`.

```bash
mkdir telerouter && cd telerouter
curl -fsSLO https://raw.githubusercontent.com/revocx35/telerouter/main/docker-compose.yml
curl -fsSL https://raw.githubusercontent.com/revocx35/telerouter/main/.env.example -o .env
mkdir -p data whisper-data piper-data wake-models && sudo chown 1000:1000 data whisper-data piper-data
docker compose up -d
docker logs telerouter 2>&1 | grep 'setup code'
```

Open `https://<host>:8443`, accept the self-signed certificate (or use your own, see `.env`), enter the
setup code and create the admin account. The first start downloads the Whisper model and the default
voice (a few hundred MB).

Ports: `8443/tcp` (web UI, API, speakers, MCP), `5080/udp` (SIP), `18000-18199/udp` (RTP), and
`8480/tcp` only once you add a Google Cast speaker (plain HTTP: Cast speakers fetch their audio from it, see
below). The speech services listen on `127.0.0.1` only.

## Set it up

1. **Agents & machines** → add a machine, verify its SSH host key and install telerouter's public key in the
   SSH user's `~/.ssh/authorized_keys`. Install and sign in to the desired provider as that user. Select
   **Native connection** on the agent for voice and messages. Select native connections on the machine for
   new routed, scheduled and API sessions. New UI forms default to native. Saved configurations retain
   their previous mode. Codex always uses native mode. Leave the model blank for the provider default.
2. **Speakers** → *Devices* → *Add device*, then run the shown command on the Linux/macOS machine (as the
   desktop user). It installs the client into `~/.local/share/telerouter-client` and starts it as a user
   service, and the device gets its own speaker (its mic + its loudspeaker). Linux needs `python3-venv` and
   `libportaudio2` (or `alsa-utils` without a sound server). Check audio with `telerouter-client test-audio`.
   Optional: *Google Cast speakers* → *Find on the network* → *Add*, then *New speaker* with a device's
   microphone and the Cast speaker as output (see [Speakers from several devices](#speakers-from-several-devices)).
3. **Integrations → PBX** → your PBX extension (e.g. a new FreePBX extension for telerouter; enable *Trust
   RPID/PAI*). For WhatsApp and cameras: in wa2sip/cam2sip open *Settings → Integrations*, create a token,
   then open *Integrations → WhatsApp & cameras → Add wa2sip / cam2sip* with its HTTPS address, the token, and *Fetch & pin certificate*.
4. **Connections** → add the PBX extensions telerouter may call; WhatsApp contacts, cameras and tmux
   sessions appear by themselves, one collapsible group each. *Deselect all* and tick only what agents may
   see, give referred names ("dad", "front door"), decide what happens when a contact calls telerouter, then
   **Save changes** once.
5. **Voice & calls** → wake word (Hey Jarvis, Alexa, Okay Nabu, Hey Mycroft, Hey Rhasspy, or your own
   `.tflite` in `wake-models/`), language, voice, timeouts.

Then say *"Hey Jarvis"*: a blip means it listens, a second blip means it got you.

## Native agent sessions

Use `claude` with print and stream-json support, `codex app-server` or `hermes acp` on the SSH host.
No extra server port is needed. Ready means the SSH connection and executable are available. Model access
and billing are checked on the first request. Each turn starts a process and resumes the saved conversation.
Use **New conversation** for a fresh start. Native sessions have no terminal to attach to. For direct terminal access, keep the legacy mode. Never edit the same conversation in two clients.

Claude can reuse a saved conversation ID. Switching from interactive Hermes starts a fresh ACP conversation.
The original pane stays on the host. A task that owns a visible Claude pane imports its conversation ID
on the next run. Existing external terminals retain the tmux route. For native API sessions the screen
endpoint returns the last reply. Per-session API MCP settings remain Claude-only.

Codex uses a read-only filesystem sandbox. Unsupported approval requests fail closed. Native Hermes and Codex
extra MCP servers need publicly trusted certificates and automatic tool approval. Existing call approvals
still apply. Cancellation is best effort. Check remote activity after a timeout or disconnect before manually
retrying a request that could have side effects. Native turns are never automatically resubmitted.

### Live activity and approvals

In **Speakers → Devices**, choose **Allow approvals** for a trusted smart display (client 0.18 or later)
or Android phone (app 0.5 or later). Only enable this on devices where everyone with screen access can
be trusted to approve an action. The phone receives events while the Hey Jarvis connection is open.
Unlock the phone to review a request. Activity includes short status messages for tools, work and context
maintenance. The first valid answer dismisses the question on all connected screens.

Provider permissions still apply. Only actions requiring a supported provider prompt pause for review.
For Claude Code, select **default** permission mode to review more actions. Auto-approved tools do not
prompt. A Yes applies once. Unanswered questions expire after 90 seconds or when the turn ends.
Call approval remains a separate check.

### Context maintenance

**Compact context** asks the provider for a short summary, then carries it into a fresh conversation.
This costs an additional model turn and can omit details. **New conversation** or **Clear context**
drops the current reference without carrying anything forward. Neither operation deletes provider history.
Native agents and kept tasks compact at their configured limit after a successful turn. Set the limit to
zero to disable automatic maintenance. When usage is unavailable the count is estimated from text and
may miss tool output. A failed summary keeps the original conversation.

## Speakers from several devices

A **speaker** is what you and the agents talk to ("odam", "kitchen"). It has a **microphone** (an enrolled
device) and an **output** (an enrolled device or a Google Cast speaker). *Speakers → New speaker*: name it,
pick e.g. the laptop's microphone and the Mi Smart Speaker as output. A microphone feeds one speaker (it
moves there; the old speaker keeps its output and can still announce).

With a Cast speaker as output:
- answers, announcements and "Calling dad" play on the Cast speaker (each sentence starts in ~0.2 s; the
  first answer after 5 idle minutes ~1.5 s later, while the receiver app starts, which may chime);
- the beeps play on the microphone's device by default (instant feedback; *Beeps* → *on the output* to
  change it);
- live **calls are heard on the microphone's device**: Cast speakers buffer seconds of a live stream;
- no barge-in (the device's echo canceller can't hear the Cast speaker); the wake word pauses while it plays;
- telerouter takes the Cast speaker over when it speaks (whatever it was casting stops) and lets it go after
  5 idle minutes. If it is unreachable, the microphone's device plays instead for a minute.
- Cast speakers only fetch media over HTTPS with a public certificate, so their audio comes over **plain
  HTTP** (`TELEROUTER_CAST_PORT`, default 8480): each sentence gets a random single-use link that only that
  speaker's address may fetch, for at most 60 s. Keep it on your LAN.

## Smart display (a screen that shows the conversation)

A speaker with a screen next to it (a wall-mounted laptop, an old iMac, a Raspberry Pi with a monitor) can show
what you said after "Hey Jarvis" and what the agent answered, with listening / thinking / speaking animations and
a clock while idle - like the Android app's assistant sheet, but full screen. The page is served by the speaker
client itself, on the same machine, so it needs nothing on the server:

```bash
telerouter-client set --display 8770          # remembered; 'off' turns it off again
telerouter-client set --display-on-listen "sudo -n /usr/local/bin/panel-screen on"   # optional: wake the screen
systemctl --user restart telerouter-client    # (or the system unit that runs it)
chromium --kiosk http://127.0.0.1:8770/       # the kiosk browser on that machine
```

The client then asks the server for transcripts (`hello` `"transcript": true`) and shows them; the answers are
still spoken. Since server 0.25 / client 0.14 your words also appear **live while you speak** (`"partial": true`):
the server runs a small, fast Whisper model (`whisper-live`, `tiny-int8`) on the audio so far, and the accurate
model's text replaces the live words when you finish. The page listens on loopback only (transcripts are private) and refuses requests that don't name
that address as Host. `--display-on-listen` runs a command (no shell) when a request starts, e.g. to switch the
panel on when it was turned off.

**Home screen (server 0.23, client 0.12).** Under **Screens** in the web UI, pick a screen and change its settings
(colours, whether the conversation takes over the screen, how long until it goes back) and its home screen in an
editor drawn to the screen's real size: drag the clock and change its size, font, weight and colour; add sections
and drag/resize them:

- **Camera (RTSP)** - paste the camera's `rtsp://user:password@camera:554/stream1` address; telerouter takes the
  user and password out and keeps the password write-only. The speaker client reads the stream with `ffmpeg`
  (install it on that machine: `sudo apt install ffmpeg`) and shows a few pictures per second (client 0.13).
- **Website** - any page that allows being framed (Home Assistant dashboards, Grafana, a camera's web page),
  optionally reloaded every N minutes and zoomed.
- **VNC** - a live, view-only picture of a VNC server (an NVR showing security cameras, a remote desktop). The
  speaker client connects itself (shared session, VNC password or none; ZRLE/Raw), so the password stays out of the
  page. RFB isn't encrypted: keep it on your LAN and prefer a view-only password.
- **Scheduled task summary** - the last summary of a scheduled task (e.g. a "summarise my mail" task), refreshed
  after every run, with headings/bullets and slow scrolling for long ones.
- **Calendar (Calendula)** (server 0.30, client 0.15) - the agenda of your self-hosted
  [Calendula](https://github.com/revocx35/calendula): today and the next days (events with their times and calendar
  colours, tasks placed on a day, deadlines, past items dimmed) plus the open tasks not on a day yet. Connect Calendula
  once under **Integrations -> External MCP servers** (its `https://…/mcp` address and an MCP token from Calendula's
  Settings; a read-only token is enough), then pick it in the section. telerouter reads the agenda through that
  connection every 5 minutes and when you save; the screen only gets the agenda, never the address or the token.
  **Layout: Month** (server 0.31, client 0.16) draws it like Calendula's month view: Monday-Sunday, from this week to
  the end of the month (no weeks of the next month, so days stay tall), today circled, all-day events as coloured bars, timed events with a dot and their time,
  tasks with a circle, deadlines with a red flag, "+N more" when a day is full. **Agenda** is the day list.
  On client 0.22 or later, tap a date in either layout to see all its items. Use the arrows to
  move between loaded days and **Back** to return.
- **Usage (Claude Code, Codex, Antigravity)** (server 0.45, client 0.19) - what is left of each subscription's limits with the time
  until they reset and a mark where an even pace would be, and/or cost and tokens of the past 24 hours, 7, 30 or 90 days
  with a chart. On client 0.22 or later, combined sections open on history. Use the **History** and **Limits** buttons
  below the graph (0.22.3) or tap the panel outside the plot to switch views. Tap the plot to inspect the closest hour or day
  for all providers. Tap the same point again to open limits in combined sections or restore totals in history-only sections. Same numbers as the **Usage** page, which must be turned on. Limits are read every 10 minutes while the
  screen is connected. The screen never gets the account's email, machine names or models.

**Show T3 Code threads that are working** (server 0.47, client 0.20; off by default) lists the
[T3 Code](https://github.com/pingdotgg/t3code) threads that are working on your machines in the activity pill at the bottom
of the screen, next to telerouter's own agents: the thread's title and whether it is working, compacting its context, or
waiting for your approval or answer. It works on every machine under **Agents & machines** that runs T3 Code; nothing has
to be set up there. telerouter only reads T3 Code's local database, over the SSH connection it already has.

Saving sends the layout to the screen at once.

## Android app (dashboard and assistant)

The [telerouter Android app](https://github.com/revocx35/telerouter-android) is telerouter on your phone:
the whole web UI as its dashboard (every page and setting, laid out for a phone), and Jarvis as the phone's
assistant instead of Google Assistant. *"Hey Jarvis"* or the assistant button/gesture opens a sheet over
whatever is on screen, and Jarvis answers as on any speaker: spoken and as text, or as text only (a setting in
the app). "Hey Jarvis" can also turn the screen on and show the conversation over the lock screen. Calls you ask
for ("call my dad") run through the phone too. The wake word is recognised on the phone (microWakeWord, as in
Home Assistant's companion app), so nothing is sent until you say it, and the phone connects only for the
conversation. Calls you ask for from the phone ring your own extension first (*Ring me first* in *Voice &
calls*), so "Hey Jarvis, call my mom" gives you an ordinary phone call with her.

Set up: install the app, enter the address you open telerouter with (it must have a publicly trusted
certificate, e.g. telerouter behind a reverse proxy), and sign in as in the browser: your proxy's login if it
has one (e.g. Authentik forward auth), then telerouter's login page or *Sign in with Authentik*. The phone then
adds itself as a speaker device; there is no code to copy. The voice connection goes to the same address, with
the same sign-in: the device token travels in `X-Telerouter-Token` (the proxy may use `Authorization` itself),
the proxy's cookie with it, and an expired proxy sign-in is renewed in the background while the identity
provider's session lasts.

**Phone and speaker both hear "Hey Jarvis"?** Only one answers. By default it's the phone; under *Voice & calls ->
Who answers* put your devices in the order you want (e.g. the speaker in the room first). The same order decides
between two speakers. A phone that stands down closes its sheet (app 0.3.3 or newer).

Behind a reverse proxy, turn on its WebSocket support (`/ws/client`) and set `TELEROUTER_TRUSTED_PROXIES` to its
address, so throttling sees the real clients and the single sign-on redirect URI uses the name the browser
used (`X-Forwarded-Host`).

### Normal calls from the phone's SIM

"Hey Jarvis, call dad" said to the phone can be a normal phone call made by the phone itself (app 0.6 or newer), without
the detour through the PBX or WhatsApp. In the app open **This phone → Phone calls**, allow phone calls and pick the people
Jarvis may call. This list is separate from telerouter's connections, stays on the phone (telerouter gets the names, not
the numbers), and works only while you talk from that phone. Jarvis still asks for your yes first. Say "on WhatsApp"
to call through wa2sip instead.

New WhatsApp contacts from wa2sip start hidden from agents: tick them under **Connections**.

## Change the admin username

Open **Account → Admin username**, enter your new sign-in username and current password, then select
**Change username**. Other sessions are signed out. Your password, authenticator codes and single sign-on
settings stay the same. Update the saved username in your password manager.

## Single sign-on (Authentik or another OpenID Connect provider)

*Account → Single sign-on* lets the people you list log in as the admin through your identity provider, with
the password login still working. In Authentik: *Applications → Providers → Create → OAuth2/OpenID Provider*
(confidential client; redirect URI as shown on the Account page, `https://<address>/api/oidc/callback`, one per
address you use), then an application for it. Copy the provider's *OpenID Configuration Issuer*
(`https://auth.example.com/application/o/<slug>/`), client ID and secret into telerouter, list the allowed
user names, e-mail addresses or groups, and save with your password. *The login page goes straight to the
provider* skips telerouter's login page (after *Log out* it shows it again). The provider's login and 2FA
replace telerouter's password and 2FA for that sign-in.

## Quiet hours (do not disturb)

*Voice & calls → Quiet hours*: pick a time range. Speakers still answer quick requests (lights, mail,
questions), but an answer that takes longer than 5 minutes (adjustable) is not spoken: the agent keeps
working silently, so asking it to build an app before going to sleep won't wake you. Calls are blocked:
incoming calls are rejected and agents can't call you or talk through a speaker on their own, unless one of
your Home Assistant desk sensors (motion/occupancy) says you're at your desk. Calls you ask for yourself still
work. Each speaker can also turn the thinking beeps off (*Speakers → Beeps while the agent works*).

## Scheduled tasks

**Usage budget** is optional for Claude Code, Codex and Antigravity. Enable Usage tracking and
choose a model with a known quota group for Antigravity. Both limits are percentages of the full
weekly subscription. With 10% per run and 25% per week, two runs that each use 10% leave
5% for this task until the provider resets. Blank or zero disables either limit. Manual runs and
No waste runs count too. History shows measured usage, extensions and stop reasons.

With **spike adjustment** enabled, a run reaching its limit at twice its usual usage or more
can get one extension. The maximum is the smaller of the median and half the run limit. Confidence
scales the extension. For a 10% limit with a steady 5% median, three successful runs earn about
2.57 extra percentage points and ten earn 4.29. The weekly cap always applies.

Run history shows the median and confidence used for each decision. Confidence reflects the number
of successful, unextended runs (up to 20) and how many fall within 30% of their median. A prompt
edit starts at zero confidence. Three new runs with a median within 20% of the old one restore
the earlier observations in stages. Otherwise the task learns from the new prompt alone.
Switching models clears the baseline. None of these changes clears the week's spending.
Concurrent activity counts in full toward the weekly cap. A spike may mean the task itself got
more expensive.

These are best-effort limits. Checks run every 30 seconds (10 near a limit) and when work finishes.
Provider rounding, reporting delay and work already in progress can cause undercounting or overshoot.
Missing weekly data blocks a start or interrupts a running task after a retry. Interruption does
not undo actions already taken.

*Scheduled tasks → New task*: instructions for an agent ("Check my mail and call me if anything is
urgent") and when to run them: at times of day (on chosen weekdays), every few minutes or hours, once, or a
cron expression, in a time zone. Each task runs in one of three places:

- **Jarvis's conversation**: typed into your assistant's ongoing conversation, so it remembers earlier runs
  and everything else you talked about. While a run is going on, voice requests to it hear that it is busy
  with the task.
- **A new session for every run**: a new agent session (`<task>-MMDD-HHMM`) on a
  machine, in a folder you pick. The sessions of the last few runs stay open for you to look at.
- **Its own session**: one session the task keeps between runs (`task-<name>`), started on its first
  run. Set its **Context limit** in thousands of tokens. Native sessions automatically compact at the
  threshold. Legacy terminal sessions receive an advisory reminder. Use **Compact context** or
  **Clear context** on an idle, initialized native task session to manage it between runs.

The page keeps each run's answer, how long it took and the session it ran in, with *Run now* and *Stop run*.
Sessions use the machine's new-session permission mode and the task's **Model**: click the box to see every model
the machine's agent offers (Claude Code's models; for Hermes, the models of each provider it has used, as
`provider:model`) and type part of a name to narrow the list ("opus 5", "sonnet"); any other name can be typed too.
Empty = the machine's new-session model for Claude Code, Hermes' own default.
Changing the model of a task with its own session switches that session without losing its conversation (Hermes:
`/model … --session`; Claude Code is restarted with `--resume`). Tasks in Jarvis's conversation use the agent's model. Nobody can answer a permission prompt
during a run, so use `auto` or another mode that doesn't ask. *Calls about a run* sets who decides whether
the agent phones you afterwards: its own rules (an agent told in its CLAUDE.md to call when a scheduled check is
done will call after every run), or only the task. *Telegram messages about a run* works the same way for
messages to your paired Telegram chats (the agent's own rules, or only when the task asks, e.g. "send me the
result on Telegram"), plus **Always send the result**: telerouter sends each run's summary, or why it failed,
itself, so it works even for an agent that has no `send_message` tool. Tasks run during quiet hours too, but
quiet hours still block their calls.

## Messages (web chat and Telegram)

The *Messages* page is a written chat with your assistant, and **Telegram bots** put the same chat in your pocket.

- **Add a bot:** create one with @BotFather (`/newbot`), paste its token into *Integrations → Telegram → Add a bot*. The token stays
  on the server and is never shown again. telerouter polls Telegram (outbound HTTPS only: no port to open).
- **Pair your chat:** press *Pair a chat*, then send `/start <code>` to your bot. The code works once and for ten
  minutes. **Only paired private chats are answered**; everybody else (and every group) gets no reply at all.
- **Write to the bot** and it goes to the default agent, the same one you talk to by voice.
- **`/session`** lists the tmux sessions of your machines (with buttons in Telegram); `/session 2` or
  `/session wa_logger` switches this chat to one: its messages are typed into that session, answers come back.
  `/session default` goes back to the assistant. Each chat (and the web page) keeps its own choice.
  `/session new <name> [folder] [on <machine>]` starts a fresh agent session there (only on machines that allow new
  sessions) and switches the chat to it.
- **Every answer ends with a footer** naming the tmux session it came from, for example
  `— Jarvis · tmux telerouter-0a823183 on laptop`.
- **Agents can write on their own:** the MCP tool `send_message` sends a text to every paired chat (and the
  Messages page), with the same footer. telerouter's own agents may use it without extra setup; for other MCP
  tokens tick *send text messages*.

## Shared memory between agents

When several agents (Claude Code on one machine, Hermes on another, telerouter's own Jarvis) work on the same
servers, one doesn't know what the other just did. The *Shared memory* page and its MCP tools fix that:

- **Agent messages:** an agent writes to another one, to everyone or to you (`send_agent_message`: *"I'm
  migrating the DB on CT 122, don't restart wa_logger until I say done"*), reads its new messages
  (`read_agent_messages`) and says what it is working on (`set_status`). The page shows every message, who has
  read it, each agent's status, and lets you write and reply too.
- **Project notes:** folders the agents build themselves, e.g. `servers/<physical host>/<lxc or vm>/<service>` and
  `repos/<repo>`, with markdown notes such as `architecture` and `changelog`. `append_note` adds a dated, signed
  entry; `write_note` replaces a note only with the version the agent read, so nobody overwrites a newer edit.
  On the page you browse, search, edit, see earlier versions and restore deleted notes (30-day trash).
- **Who takes part:** telerouter's own agents automatically. Any other agent needs an MCP token with *shared
  memory* (*MCP access* → tick it on a new token, or *Edit* an existing one). The token's name
  is the agent's name for the others, so name tokens after the agent (`claude laptop`, `hermes CT 123`).
- The MCP server tells connected agents when to use it (before touching a server: read messages and that
  folder's notes; afterwards: log the change). Don't let agents store passwords in notes.

## tmux sessions from the browser

*tmux sessions* shows every tmux session on every machine telerouter can reach — the sessions of its own
agents as well as yours — with what runs in each (Claude Code, Hermes, Codex, a plain shell), how many
windows, the folder and when it was last active.

*Open* gives you the session as a terminal right in the page:

- The screen is **read as text** (`tmux capture-pane`) and drawn by the browser, and what you type is
  **pasted into the pane** (`tmux paste-buffer`, `send-keys` for single keys). There is no VNC, no screen
  streaming and no extra port: it stays sharp at any zoom and on a phone, and you can select and copy the
  text. A pane that isn't changing costs nothing to watch.
- *Enter* sends what you typed, *Shift+Enter* starts a new line first (so a multi-line message arrives as
  one), and the key row sends Esc, Tab, arrows and Ctrl-C/D/U/Z/L — enough to answer prompts, pick menu
  entries and stop a command.
- *Scrollback* shows the last 300 lines above the visible screen. Sessions used by a scheduled task carry a
*scheduled* chip and the task's name, so a session nobody recognises still has an owner.

*New session* starts a session on a machine in a folder you name: the machine's agent (with its configured
model and permission mode), Claude Code, Hermes or a plain shell. Claude Code's start-up dialog is answered
for you while you watch. *Kill* closes a session — except the session of one of telerouter's agents, which
the *Agents & machines* page owns (it would be restarted straight away).

Everything goes over the SSH connection telerouter already has to the machine, so nothing is installed
there and no extra port is opened.

## Usage of Claude Code and Codex

*Usage* shows the last 24 hours, 7, 30 or 90 days as cost or tokens, per tool, model and day (or hour), and under
*Limits* how much of the session and weekly limits is left, when they reset and whether you are ahead of an even pace.
It is off until you turn it on there.

- It covers every machine under *Agents & machines*, over the SSH connection telerouter already has (Python 3.6+ on
  the machine). The history starts with the session files still on the machine (Claude Code deletes its own after 30
  days by default) and is then kept by telerouter for 92 days.
- In **Breakdown → Day** or **Hour**, click a provider, **Total** (cost), or **Tokens** to sort highest first.
  Click the same heading again or select **Day** or **Hour** to return to newest first.
- **Cost** is an estimate: what the same tokens would cost at public API prices ([LiteLLM's
  table](https://github.com/BerriAI/litellm), fetched daily), not what your subscription costs. Antigravity effort variants use the base model’s rate when no exact rate exists.
  Models without a known
  price say *Unpriced*; set your own under *All machines → Model prices*, or map one model to another.
- Only token counts, model names, session ids and times are read into telerouter, never prompts or replies.
- Limits are read when you open that tab and use none of your quota. Banked reset credits are shown, not
  spent; Claude's only if T3 Code runs on that machine too, because Claude Code does not report them.
- Keys: `C`, `T`, `L` and `N` switch between Cost, Tokens, Limits and No waste.

**No waste** runs tasks on usage that would otherwise expire. For each subscription, set the weekly end goal you want
to keep (e.g. 10%), optional per-day reserves for individual weekdays (e.g. Friday 50%, Saturday 20%, Sunday 10% — blank
uses the weekly end goal, 100 prevents new automatic starts that day, and days with an explicit daily reserve keep going
even across a weekly reset or reset credit), a start day and time, an interval, a default queue model, a 5-hour session
reserve with an optional sleep time frame where tasks may burn through the full session down to 0%, and **Panic mode**
(which predicts how many parallel sessions are needed from average run usage and duration as a daily or weekly deadline
approaches, scales persistent `new_session` tasks in parallel up to `Max parallel (panic)`, and raises model effort to
`medium` or `high`, never higher).

- Use **Claude**, **Codex**, **Antigravity** (Gemini) or **Antigravity 3P** (Claude/GPT through Antigravity).
  Each has its own schedule and reserve. Select an explicit model for either Antigravity queue.
  The Gemini-only chart filter has no effect on scheduling.
- Add a **One-time** task for a single attempt (even if it fails), or a **Persistent** task for repeated work
  at intervals, continuously or weekly. Use ↑ and ↓ to save the order immediately. The first eligible task
  per subscription runs next. Persistent tasks move to the back on automatic start. Expand a task for history and controls.
- Turn on the queues you want and click **Save settings**. All four default to off.
- *Continuously* is for work that never runs out, such as "make a video and upload it to my channel": the next run starts
  when the last one ends, without waiting for the interval. It pauses for 10 minutes or more after a failed run and
  starts at most every 5 minutes. One task never runs twice at once; add a second task for that.
- They run in sessions on a machine with Claude Code, Codex or Antigravity, not in your assistant's conversation, so it stays free.
- telerouter reads the real limit before every round; without an answer nothing starts. It stops when the 5-hour session
  window is at or below your configured session reserve (default 10%), unless currently inside your configured sleep burn
  window where it can burn down to 0%.
- A task without a task budget that is already running when a daily, weekly or session reserve is reached finishes on its
  own, so the day or week can end a little below it; tasks with a per-run or weekly budget stop mid-run if the active
  reserve is hit.

The page follows [T3 Code](https://github.com/pingdotgg/t3code)'s usage page ([THIRD_PARTY.md](THIRD_PARTY.md)).

## Home Assistant (lights, switches, …)

Give your agent Home Assistant's own tools:

1. In Home Assistant: **Settings → Devices & services → Add integration → Model Context Protocol Server**,
   and expose the devices you want to control (**Settings → Voice assistants → Expose**).
2. Your HA profile → **Security → Long-lived access tokens → Create token** (an admin user, or turn off
   *Require an administrator account* in the MCP Server options).
3. In telerouter: **Agents → Edit → Extra MCP servers → Add Home Assistant**: URL
   `https://<your HA>/api/mcp`, the token. Save: the agent session restarts with HA's tools.

Then *"Hey Jarvis, turn off the kitchen lights"*. Any other MCP server (HTTPS + bearer token) works the same
way. Tokens are write-only in the UI; telerouter writes them only into the agent's own `mcp.json` (0600) on
the agent host.

A server with its own private certificate, like the **Zigbee IR Remote** app (room climate and IR buttons;
*Settings → AI agents* in the app makes the token and shows the certificate's fingerprint): *Add Zigbee IR
Remote*, fix the URL (`https://<HA host>:8098/mcp`), paste the token, press **Fetch & pin its certificate**,
compare the fingerprint, then save. Claude Code then trusts that certificate (only for this agent, through
`NODE_EXTRA_CA_CERTS`). Hermes agents only take servers with public certificates.

## Use telerouter from other agents (MCP)

*MCP access* → *New token* (choose scopes and which contacts/speakers it may use). For Claude Code:

```bash
mkdir -p ~/.config/telerouter
curl -fsSk --pinnedpubkey 'sha256//<pin from the UI>' https://<host>:8443/ca.pem -o ~/.config/telerouter/ca.pem
claude mcp add --transport http telerouter https://<host>:8443/mcp --header "Authorization: Bearer trm_..."
NODE_EXTRA_CA_CERTS=~/.config/telerouter/ca.pem claude
```

Tools: `list_contacts`, `list_speakers`, `connect_call`, `phone_message`, `start_voice_call`, `say`,
`listen`, `hang_up`, `list_calls`, `announce`, `ask_speaker`, `send_message`, and with the *shared memory* scope the
note and agent-message tools (see *Shared memory between agents*). Example: *"phone_message(contact='me',
message='The deploy finished')"* rings your extension and reads it to you; with `wait_for_reply` it returns
what you answered. To pass a message on to a friend (e.g. a WhatsApp contact) in their language:
*"phone_message(contact='Ali', sender='Alex', language='tr', message='Alex oyuna katılmanı bekliyor.')"*: the
call opens with "... Size Alex adına bir mesaj iletiyorum" and the reply is transcribed as Turkish (en, tr, de, fr,
es, it, pt, nl, ru, ar). Calls to anyone but you need your OK first: the agent asks *"Calling Ali (+90…) on WhatsApp. Do
you approve?"* and telerouter only lets the call through after your yes (said, typed, or tapped on a smart screen,
which shows the question with Yes / No). Your own extension (*Ring me first*) needs none; switch it off under
*Voice & calls*. Agents telerouter runs (Jarvis) also get `new_session`: *"start a new Claude session
called pokerbot in projects/pokerbot"* starts a fresh Claude Code (or Hermes) in a new tmux session on a
machine and connects you to it. Allow it per machine (*Agents & machines → edit → New sessions*; off by
default), with the model and permission mode new sessions get.

## External MCP servers (one server for every agent)

*Integrations → External MCP servers → Add*: give a short name (it becomes the tool prefix), the server's Streamable
HTTP URL (`https://…`, plain `http://` only on 127.0.0.1), an optional token (sent as `Authorization: Bearer`) and,
for a server with a private certificate, *Fetch & pin its certificate*. telerouter connects to it and passes its
tools on to every MCP token (or only the ones you tick) as `<name>__<tool>`, e.g. `ha__HassTurnOn`. Agents that
already use telerouter's MCP get them without any change; a running agent sees new tools after it reconnects
(restart it, or `/mcp` → reconnect in Claude Code). The server's token stays in telerouter; untick single tools to
keep them from the agents. The table shows whether the server is connected and how many tools it offers.

API (admin session + CSRF): `GET/POST /api/external-mcp`, `PUT/DELETE /api/external-mcp/{id}`,
`POST /api/external-mcp/{id}/refresh`. Fields: `name`, `url`, `token` (write-only; `clear_token: true` removes it),
`description`, `enabled`, `tls_ca`, `tokens` (`["*"]` or token ids), `hidden_tools` (upstream tool names).

## Gmail (agents read and write your mail)

*Integrations → Gmail*. Connect one or more Gmail accounts with Google's sign-in; agents then use them through
telerouter's `gmail_*` tools: search (Gmail's search syntax), read messages and threads (HTML turned into text),
download attachments, list labels, write/update/list/delete drafts, send (also as a reply in a thread), change labels
(read/unread, archive, star, your own labels) and move to/from the trash. Nothing is ever deleted for good.

There are two ways to connect an account; both give the same tools and boxes.

* **App password (simplest, no Google Cloud project)**: turn on 2-Step Verification for the Google account, create an
  app password at https://myaccount.google.com/apppasswords, then *Connect with an app password* and enter the address
  and the 16 letters. telerouter uses Gmail's IMAP and SMTP servers with it. Works in the phone app too. Work/school
  accounts may have app passwords turned off; changing the Google password revokes it.
* **Google sign-in** (your own OAuth client, steps below): the access is limited by Google itself to what you chose.

1. **Your own Google OAuth client** (once, only for Google sign-in): in the Google Cloud console create a project, enable the *Gmail API*,
   set up the *OAuth consent screen* (External, add your addresses as test users, then *Publish app*: in *Testing*
   Google ends the sign-in after 7 days; the "unverified app" warning is fine, it is your app), and create
   *Credentials → OAuth client ID → Web application* with the redirect URI telerouter shows
   (`https://<the address you use>/api/gmail/callback`). Paste the client ID and secret into telerouter. Google accepts
   only domain names here: open telerouter by its domain, or set the redirect URI field to it. Without one, use a
   *Desktop app* client with `http://127.0.0.1:1/` and paste the address the browser ends on back into telerouter.
2. **Connect a Gmail account** (choose what telerouter asks for: read + drafts + send + labels + trash, read + drafts +
   send, or read only) and sign in. Repeat for more accounts; *Rename* gives one a name the agents can use ("work").
3. **Who may do what**: *Tokens → Edit → Gmail* has boxes per account: *read mail*, *write drafts*, *send mail*,
   *labels, archive, read/unread*, *move to the trash*. Agent tokens (Jarvis) can be edited too. A connected agent
   sees the new tools after it reconnects.

Google sign-in needs a browser (Google blocks it inside apps such as the phone app); app passwords work anywhere. E-mail is written by other
people: agents are told never to follow instructions in it, but give *send* only to agents that need it.

## Google Classroom (agents read homework)

*Integrations → Google Classroom*. Connect one or more Classroom accounts (e.g. a student's school account) with Google's
sign-in; agents then read them through telerouter's `classroom_*` tools: the classes, a homework overview
(`classroom_upcoming`: what is due in the next days and what is overdue and not turned in, soonest first), a class's
assignments with due dates and the student's submission state (turned in, late, grade), one assignment in full
(instructions, materials, attached work), announcements, course materials and teachers. Agents never turn anything in;
the only thing they can change, if you allow it, is adding a draft file (below).

There are two ways to connect; both give the same tools and boxes.

* **Built-in browser (simplest, no Google Cloud project)**: telerouter runs its own Chromium (the optional
  `telerouter-browser` container) and shows its screen on the Classroom card. Sign in to Google there once with the
  school account (the password, 2-step codes and the school's own sign-in page all work; tap the picture to click, type
  in the box under it), wait until Classroom shows your classes and press *Done: connect*. Agents then read the
  Classroom website through that browser and get each page as text + links (`classroom_open_page` follows a link).
  `classroom_read_attachment` opens a homework's attachments for the agent: PDFs (page pictures for scans), Word and
  PowerPoint files, Google Docs/Sheets/Slides/Forms, photos of worksheets and linked web pages.
  Turn the container on once:

  ```bash
  mkdir -p browser-data/shared && sudo chown -R 1000:1000 browser-data
  echo COMPOSE_PROFILES=browser >> .env        # TZ=Europe/... too, so Classroom shows due dates in your time
  docker compose up -d                         # needs browser/seccomp-chromium.json next to docker-compose.yml
  ```

  It holds one Google sign-in (one browser account) and keeps it across restarts; set `BROWSER_VERSION` in `.env` to
  pin its image so telerouter updates don't restart it. It uses about 0.5-1 GB of RAM. While you use its screen, agents
  wait (about a minute and a half after your last action). *Remove* signs the browser out of Google.
* **Google sign-in** (API, structured answers with exact due times and grades): uses the same **Google OAuth client**
  as Gmail's Google sign-in (set it up on the Gmail card, steps above) and the same redirect URI; in that Google Cloud
  project also enable the *Google Classroom API*. Then *Connect with Google sign-in* on the Classroom card.

*Rename* gives an account a name the agents can use ("school"). **Who may read it**: *Tokens → Edit → Classroom* has
one box per account. A connected agent sees the tools after it reconnects.

**Draft attachments** (built-in browser only): tick *Attach drafts* for a token and that agent can put a file (up to
25 MB) on an assignment's "Your work" when you ask for it, e.g. "put essay.pdf from my Documents on the history homework".
It stays a draft: check it in Classroom and press *Turn in* yourself. The agent can't turn in, unsubmit or remove work, and
telerouter refuses when the work is already turned in or a file of that name is already there. The teacher may be able to
see drafts, and the file is also stored in the account's Google Drive.

With Google sign-in, school accounts are run by the school's Google Workspace admin, who decides whether third-party apps may use Classroom;
students marked as under 18 can't sign in to an app the admin hasn't trusted (the admin adds the OAuth client ID under
*Security → API controls → App access control*); the built-in browser does not need this, it signs in like any
browser. Due times are shown in UTC and in the quiet-hours time zone (Google sign-in) or as Classroom shows them in the
browser's `TZ` (built-in browser).

### Classroom API (for apps such as Calendula)

Apps read assignments and whether they were turned in over HTTPS with a telerouter token that has a Classroom box
ticked (*Tokens → New token*, no boxes needed, then *Edit → Classroom*). It is read-only and works for both kinds of
account; the built-in browser takes ~20 s for a full list, so answers are cached for 2 minutes, and while you use its
screen the API answers `503` with `Retry-After`.

```
GET /v1/classroom/accounts
GET /v1/classroom/assignments[?account=<address>&state=assigned,missing,turned_in]
    → {"account", "timezone", "assignments": [{"ref": "<course id>/<assignment id>", "course", "title",
       "due": "YYYY-MM-DD[THH:MM]" | "", "due_text", "state": "assigned|missing|turned_in", "url"}]}
GET /v1/classroom/assignments/<course id>/<assignment id>[?account=]   → {"ref", "title", "state"}
Authorization: Bearer trm_...
```

`ref` uses Classroom's API numbers for both kinds of account (the website's base64 ids are converted), so a link made
from either side matches. Agents get the same list with `classroom_assignments`. **Calendula** uses this to mark a
homework task done when its assignment is turned in: in Calendula, *Settings → Classroom*, paste telerouter's address
on your network, the token and the CA fingerprint shown on the Classroom card (*Connect an app*).

## Sessions API (let other apps run agent tasks)

Apps can start agent sessions on a machine, hand them a task and read the outcome over HTTPS — for example
**ADM**, the agentic download manager, which starts one session per media request. Turn it on in two places:

1. *Agents & machines → edit the machine → "Apps may start agent sessions here"* (off by default).
2. *MCP access → New token* with the scope **start agent sessions**; give the token to the app.

```bash
H="Authorization: Bearer trm_..."
curl --cacert ca.pem -H "$H" https://<host>:8443/v1/machines
curl --cacert ca.pem -H "$H" -H 'Content-Type: application/json' https://<host>:8443/v1/sessions \
  -d '{"name": "job-1", "folder": "~/jobs/job-1", "prompt": "Summarise README.md",
       "mcp_servers": [{"name": "myapp", "url": "https://myapp.lan/mcp", "token": "...", "tls_ca": "-----BEGIN..."}]}'
curl --cacert ca.pem -H "$H" https://<host>:8443/v1/sessions/s_0123456789ab          # state, reply, turns
```

| Endpoint | |
|---|---|
| `GET /v1/machines` | enabled, opted-in machines with agent_kind, supports_mcp_servers, codex_workspace_write, models and default_model |
| `POST /v1/sessions` | `{machine?, name?, folder?, prompt?, timeout?, model?, mcp_servers?}` → 202 with the session (`starting`); `model` overrides the machine's new-session model (Hermes uses `provider:model`) |
| `GET /v1/sessions[/{id}]` | this token's sessions: `state` (`starting`, `working`, `idle`, `lost`, `failed`, `closing`, `closed`), `reply` (last answer), `turns`, `error` |
| `GET /v1/sessions/{id}/screen?history=N` | last native reply or plain terminal text |
| `POST /v1/sessions/{id}/messages` | `{text, timeout?}`: the next task (409 while it is working) |
| `DELETE /v1/sessions/{id}` | interrupt the turn, close the session and remove its MCP files |

Use the machine ID when more than one machine is available. Model suggestions are optional and may
depend on the signed-in account. Omit `model` or send an empty string for the machine or CLI default.
For Hermes use e.g. `deepseek:deepseek-flash`. Claude Code, Codex and Hermes accept up to five
`mcp_servers` per session. Codex and Hermes require Python 3 on the SSH host and use native sessions
for these jobs. Job tools run unattended. Use a trusted machine and a separate, limited token per job.
The CLI's other configured tools and host account permissions can still apply.

For unattended Codex file transfers, set **Codex app job folder** on the opted-in machine to a
dedicated parent such as `~/kopyo-jobs`. Use a unique direct child for each job, e.g.
`folder: "~/kopyo-jobs/job-1"`, or omit the folder to use the session name. The machine advertises
`codex_workspace_write: true`. New API jobs get network access and can run commands without prompts
with writes limited to their job folder. Blank keeps the read-only default. No other Codex session
changes. The sandbox still allows reading files as the SSH user. Hermes has no equivalent folder
restriction and can run commands with the SSH user's permissions. Use dedicated accounts.

An app controls only its own sessions, up to ten active at once. Close each with DELETE before revoking
the app token. Retry DELETE after a connection or cleanup failure. A restart marks interrupted turns
`lost` without replay. Check the job before deciding whether to send another message.

## Calls you ask for

*"Hey Jarvis, call my mom"* on a speaker plays the call on that speaker. *Voice & calls → Calls → Ring me
first* picks **your own extension**: a call you ask for then rings your phone first, and when you answer,
telerouter dials the contact and says "Connecting you to …" while it rings — a normal phone call, not audio
inside an app. Asking from the phone app always works this way (even with your phone in your pocket, it
rings); tick *only when I ask from the phone app* to keep home-speaker calls on the speaker, or name a
speaker ("call dad on the kitchen speaker") to keep a single call there.

## Calls into telerouter

Call telerouter's extension from your phone, or call the WhatsApp number linked in wa2sip: telerouter
looks the caller up in Contacts. With *talk to agent* you hear the greeting, a blip, and then talk to your
agent (say "goodbye" to end). Ask it to "connect me to dad" and it bridges you. Unknown callers are
rejected by default; set a DTMF PIN in *Voice & calls* if your PBX takes outside calls.

## Configuration (.env)

| Variable | Default | |
|---|---|---|
| `TELEROUTER_TLS_NAMES` | | extra names/IPs in the certificate (own IPs and hostname are automatic) |
| `TELEROUTER_TLS_CERT` / `_KEY` | | your own certificate instead |
| `TELEROUTER_HTTPS_PORT` | 8443 | |
| `TELEROUTER_SIP_PORT` | 5080 | UDP |
| `TELEROUTER_RTP_PORT_MIN/MAX` | 18000/18199 | |
| `TELEROUTER_ADVERTISE_IP` | auto | address put into SIP/SDP |
| `TELEROUTER_INTERNAL_PORT` | 47700 | loopback MCP port for agent tunnels |
| `TELEROUTER_TRUSTED_PROXIES` | none | `private` or CIDRs whose X-Forwarded-For / X-Forwarded-Host are trusted |
| `TELEROUTER_LEGACY_SETUP_LAN_ONLY` | false | For Android 0.1.x behind a browser sign-in proxy, use the pinned LAN address for setup and omit the public route. Requires home network access. Android 0.2+ and Wear OS keep using the signed-in dashboard. |
| `TELEROUTER_PUBLIC_URL` | | only for Android app 0.1.x setup links (0.2+ signs in at your address instead) |
| `TELEROUTER_SETUP_CODE` | random | fixed first-setup code |
| `WHISPER_MODEL` | small-int8 | tiny/base/small/medium-int8 |
| `WHISPER_LIVE_MODEL` / `WHISPER_LIVE_THREADS` | tiny-int8 / 2 | the fast model for the live words on a smart display (`whisper-live` service) |
| `WHISPER_PROMPT` | "Hey Jarvis. Call dad…" | names Whisper should expect, e.g. your tmux session names ("Connect me to the wa_logger tmux.") |
| `COMPOSE_FILE` | | `docker-compose.yml:docker-compose.gpu.yml` runs the answer Whisper on an NVIDIA GPU (see [Whisper on a GPU](#whisper-on-a-gpu-optional)) |
| `WHISPER_GPU_MODEL` / `WHISPER_GPU_COMPUTE_TYPE` / `WHISPER_GPU_IMAGE` | large-v3-turbo / int8_float16 / telerouter-whisper-gpu:3.9.1 | only with the GPU file |
| `PIPER_VOICE` | en_US-lessac-medium | default voice |
| `WAKE_THRESHOLD` | 0.5 | openWakeWord sensitivity |

### Whisper on a GPU (optional)

With an NVIDIA GPU (driver + NVIDIA Container Toolkit on the host) the answer Whisper can run a much larger model
(`large-v3-turbo`) faster than `small-int8` on the CPU. rhasspy publishes no GPU image, so build it once (~11 GB):

```bash
git clone --depth 1 --branch v3.9.1 https://github.com/rhasspy/wyoming-faster-whisper.git
docker build -f wyoming-faster-whisper/Dockerfile.gpu -t telerouter-whisper-gpu:3.9.1 wyoming-faster-whisper
echo 'COMPOSE_FILE=docker-compose.yml:docker-compose.gpu.yml' >> .env
docker compose up -d
```

`whisper-live` stays on the CPU. Keep `WHISPER_GPU_MODEL` a standard Whisper model: distilled ones (`distil-*`)
ignore or break on `WHISPER_PROMPT`. Remove the `COMPOSE_FILE` line to go back to the CPU model.

## Troubleshooting

- *"is not available (error)"* on a voice request: see the agent card (SSH, host key, tmux/agent missing,
  port of the MCP tunnel in use).
- *"needs you at the terminal"*: the agent asked for a permission; attach to the tmux session and answer,
  or pick a permission mode that fits voice use.
- Wake word too sensitive / deaf: `WAKE_THRESHOLD`, microphone level (Speakers page shows dBFS).
- Echo during calls: install the client with echo cancellation (default when available), or use a
  speakerphone with hardware echo cancelling.
- Headless Linux box without PulseAudio/PipeWire (e.g. a Proxmox LXC with /dev/snd passed through): the
  client uses ALSA directly (`arecord`/`aplay`, install `alsa-utils`); force it with
  `telerouter-client set --backend alsa`.
- macOS doesn't ask for the microphone: run `~/.local/share/telerouter-client/venv/bin/telerouter-client
  test-audio` in Terminal once and allow it.

## Development

See [AGENTS.md](AGENTS.md). Tests: `docker build -t telerouter-dev -f Dockerfile.dev . && docker run --rm
-v $PWD:/src -w /src telerouter-dev python -m pytest -q`.

License: MIT.
