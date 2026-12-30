# AGENTS.md

Notes for AI agents (and humans) working on this repository. Read [ARCHITECTURE.md](ARCHITECTURE.md) before
changing voice, agent or call code. Local test-environment details (real PBX, hosts, credentials) belong in
the git-ignored `AGENTS.local.md` / `CLAUDE.local.md`; never commit credentials, phone numbers or tokens.

## What this is

telerouter: Docker Compose app. Speaker clients (Linux/macOS) stream mics to the server; openWakeWord ->
Silero VAD -> Whisper -> agent (Claude Code or Hermes in tmux over SSH) -> Piper. It is also a SIP voice
router (PBX extension, wa2sip WhatsApp, cam2sip cameras) and an MCP server the agents use.

## Commands

```bash
# tests (the dev host has no pip/venv: use the dev image)
docker build -t telerouter-dev -f Dockerfile.dev .
docker run --rm -v $PWD:/src -w /src telerouter-dev python -m pytest -q          # ~15 s

# run the whole stack locally (host networking; needs ports 8443, 5080/udp, 18000-18199/udp, 10200/10300/10400)
mkdir -p data whisper-data piper-data wake-models && sudo chown 1000:1000 data whisper-data piper-data
cp .env.example .env && docker compose up -d --build
docker logs telerouter 2>&1 | grep 'setup code'

# speaker client against a running server, with a WAV as the microphone (no sound card needed)
telerouter-client run --input-wav utt.wav --output-wav out.wav --duration 30

# fake agent host (sshd + tmux + a fake `claude` that fires Claude Code-style hooks and calls MCP)
docker build -t telerouter-fake-agent tools/fake-agent
docker run -d --name trfake -p 127.0.0.1:2222:22 -e AUTHORIZED_KEY="<telerouter's public key>" telerouter-fake-agent

# scriptable SIP phone (register, call/answer, play/record WAV, send DTMF)
docker run --rm --network host -v $PWD:/src -w /src telerouter-dev python tools/sip_phone.py \
  --server 127.0.0.1 --port 5160 --user 2001 --password ... call 1009 --play in.wav --record out.wav

# disposable Asterisk for SIP tests: wa2sip's tools/test-pbx (UDP 5160, 1009/1010/2001/2002, 600 = echo)

# UI screenshots / smoke: mcr.microsoft.com/playwright/python:v1.55.0-noble (pip install playwright==1.55.0)
```

## Conventions

- Task budgets use weekly percentage points. Keep the persistent ledger separate from run history.
  Prompt edits discount prior samples until three runs establish whether the median still matches.
  Keep legacy LAN setup separate from the signed-in Android and watch enrollment paths.
  Share raw quota selection with No waste. Never extend the weekly cap or train the median on extended runs.

- Sort only the filtered Usage table rows. Keep chart periods chronological.
- Keep Antigravity effort suffix handling in price lookup so history retains original model IDs.
- No waste uses config task order within each subscription. Keep Antigravity Gemini and 3P rules
  separate, require explicit models and read both windows from the matching raw quota group.
  The Usage display filter must never change which quota a task spends.
  Optional per-day reserves (`day_keep`, weekdays `0..6`, values `keep..100`) act as daily floors above the weekly end goal (`keep`) and stay active through that weekday across resets; keep scheduling, `next_resume` and `budget.py` on `remaining_pct()` and refresh the clock after `read_limits()` before checking the active weekday or freshness.
  Session reserve (`session_keep`) pauses starts unless inside the optional sleep burn window (`session_burn`, `session_burn_start..end`); panic mode (`panic`, `panic_max`, optional queue `model`) predicts needed parallel sessions from measured average run usage/duration, duplicates only persistent `new_session` tasks without per-run budgets, caps effort strictly to `medium`/`high` (rewriting Antigravity `-low`/`-xhigh` suffixes), and merges cold-start subscriptions before launching. Keep `Scheduler._live_sessions` and `_prune_locks` independent of bounded `runs` history and `task_slug(..., 25)` within the 40-char session limit.

- Keep admin username changes under Account. Reuse setup validation and require the current password.
  Rotate the session and preserve TOTP and SSO settings.

- One asyncio loop (uvicorn's). Never block it: argon2 runs in a thread, SSH and Wyoming are async.
  Media callbacks (`on_audio`, `mic`) run synchronously and must stay cheap (numpy, no per-sample Python).
- Internal audio format: 16 kHz mono PCM16. SIP side: G.711 8 kHz (`router/sipaudio.py` converts).
  `StreamResampler` instances keep filter state: never share one between two streams (prompts use the
  one-shot `pcm.resample`).
- Secrets: tokens are random (`security.new_token`), only `token_hash` is stored; config secrets
  (`password`, `token`) are write-only in the API (`redact()`/`merge()` in web/app.py: an empty value keeps
  the stored one). Add new secret field names to `models.SECRET_FIELDS`.
- Admin navigation groups service setup under Integrations, including Telegram, Gmail, Classroom and external MCP servers. Keep token permissions in MCP access and chat in Messages.
- Web UI: vanilla JS, no build step, **no inline script or style** (CSP). Build DOM with `el()`; never
  `innerHTML` with data.
- Every state-changing admin endpoint is under `/api/` and gets CSRF + session checks from the `Guard`
  middleware automatically; public endpoints are listed in `PUBLIC`.
- MCP tools: add them in `McpServer._define()` with a scope; check contact/speaker allow-lists through
  `_find_contact`/`_find_speaker`; raise `ToolError` for user-facing errors.
- External MCP servers (gateway, 0.20): telerouter's own tools win on a name clash, so external ones always carry
  the `<name>__` prefix; never forward an upstream redirect or put its token in a log/error text; tool arguments
  are logged by name only. Who sees them is `ExternalMcpServer.tokens`, not token scopes.
- Gmail tools (0.21) live in `gmail.define_tools()`, not in `McpServer._define()` itself (the call to it sits at the
  end of `_define`); their scope is `gmail:<perm>` and visibility comes from `McpToken.gmail` (per account), never
  from `scopes`. Raise `GmailError` there; never put a refresh/access token into an error text or log line.
- Native permissions (0.41) use agent_events.py. Require current, admin-trusted devices and expiring
  one-time decisions. Never grant persistent permission or let these decisions satisfy the separate call
  gate. Keep raw provider inputs out of activity events. Validate a compacted summary before dropping
  the old session ID. Failed maintenance must preserve the run result.
- Native providers share agents/native.py through AgentRuntime and MachineRuntime. Keep request text
  and credentials out of argv and errors. Never replay a disconnected turn. Test correlation, cancellation,
  history replay and machine session ownership in tests/test_native.py. Codex and Antigravity (`agy acp`)
  always use native mode.
- Legacy terminal agent kinds: a `Driver` subclass in `agents/drivers.py` (files, launch script, prompt text,
  start-up dialogs) and event matching in `AgentRuntime._on_event`.
- Classroom tools (0.27) live in `classroom.define_tools()` (registered right after Gmail's), scope `classroom`, visibility
  from `McpToken.classroom` (account ids), never from `scopes`. The Google API side is read-only on purpose: only `*.readonly` scopes (+
  `profile.emails`). It reuses Gmail's OAuth client and callback route: a new Google flow must keep `owns(state)`
  dispatching in `gmail_finish` / the callback, not register another redirect URI.
- Data reads of Classroom (`TODO`, `STATUS` scripts) must go through `GoogleBrowser._until` with a `READY` check, not
  `_settle` alone: Classroom draws its menus first and fetches lists afterwards, so a page whose text stopped
  changing can still have an empty or partial list (0.31.2 fix). A new data script needs its own `READY` entry.
- Homework attachments (0.32): `classroom_read_attachment` only opens links listed on the Classroom page it names
  (DETAILS script); keep it that way (prompt-injected agents must not download arbitrary URLs). Drive/Docs go through
  `GoogleBrowser.fetch` (host allow-list `FETCH_URL`, the browser's sign-in), everything else through
  `Classroom.public_get` (no cookies, public addresses only, re-checked per redirect). File parsing is `docread.py`:
  PDFium (`pypdfium2`, needs a thread lock), no Pillow (`png_gray` writes the PNGs). Pictures are returned as
  `_images` and become MCP image content in `McpServer`; never put the bytes into the JSON.
- Draft attachments (0.33, `GoogleBrowser.attach`): the owner wants drafts only. Never add anything that presses "Turn in" /
  "Mark as done", and never click by coordinates there ("Mark as done" is 48 px under "Add or create"): only
  `element.click()` on exactly one checked element. Google's picker draws itself twice (~0.4 s apart): a
  file given to the first copy goes to Drive but is never attached, hence `PICKER_QUIET`. To test the picker without
  side effects, hold uploads with CDP `Fetch.enable` on `*upload/drive*` and never continue them. Scope `classroom:draft` = `McpToken.classroom_draft`. Never test an
  upload on the owner's real assignments without asking (the teacher may see drafts).
- Classroom refs are always `canon(course)/canon(assignment)` (API numbers): never hand out the website's base64 ids,
  or Calendula links made through the other kind of account stop matching. Parse Classroom pages only with `?hl=en`
  (`TODO`/`STATUS` scripts): the owner's UI is Turkish.
- Classroom accounts of kind `browser` (0.28) go through `Classroom.web_page` → `GoogleBrowser.read`: keep every tool
  working for both kinds (the browser kind answers with page text + links). Never widen `read()` beyond
  classroom.google.com or let `go` take a URL; never log `/api/browser/input` payloads (they carry passwords).
- When you change env vars, API or behaviour, update README.md, `.env.example`, `docker-compose.yml`,
  ARCHITECTURE.md and this file.
- Commits end with the Co-Authored-By trailer; commit as the GitHub noreply identity.
- `usage_scan.py` and `t3_watch.py` run on other hosts under their Python: standard library only, Python 3.6 syntax, and it must never
  print anything but counts, ids, model names and times (`t3_watch.py`: thread ids, titles and states). The scanner's rules and the pricing rules mirror T3 Code's (THIRD_PARTY.md):
  keep that notice, and compare totals with a real T3 Code after changing them.
- `usage.js` sets data-driven sizes and colors with `css()` (element.style): the CSP blocks style attributes. Provider
  colors `--u-claude`/`--u-codex` are checked for color blindness and contrast in both themes; don't change them by eye.

## Where things live

`telerouter/` server (web/app.py API + UI routes, web/static/ the UI, voice/, agents/, router/ calls, sip/ + media/,
mcp.py, gateway.py = external MCP servers re-served on /mcp, screens.py = smart display home screens, gmail.py = Gmail accounts + gmail_* tools (gmail_imap.py =
the app-password IMAP/SMTP backend), classroom.py = Google Classroom accounts + classroom_* tools, browser.py = the built-in Google browser (CDP client; the
image is in `browser/`), sso.py, scheduler.py, quiet.py, usage.py + usage_scan.py + usage_prices.py = the Usage page (UI in web/static/usage.js), nowaste.py = its no waste tasks, t3threads.py + t3_watch.py = T3 Code threads on smart screens, tmux.py = the tmux page's commands and parsers), `client/` the Linux/macOS speaker client, `tests/` pytest, `tools/` test
helpers (SIP phone, fake agent, e2e). The full code map is in ARCHITECTURE.md §2. The Android app is a separate repo
(telerouter-android) that shows this web UI.

## Never

- Commit credentials, tokens, phone numbers, LAN addresses or hostnames of the owner's setup (they belong in the
  git-ignored CLAUDE.local.md / AGENTS.local.md).
- Store a secret in plain text in an API answer (use `SECRET_FIELDS` + `redact()`), log tokens, or put tokens in URLs.
- Add inline script/style to the UI or build DOM with `innerHTML` from data (CSP, XSS).
- Add a state-changing endpoint outside `/api/` or to `PUBLIC` without its own protection (throttle, one-time code).
- Trust a proxy's user header for login, or disable certificate verification on outbound calls.
- Answer or log anything for an unpaired Telegram chat, or put a bot token in a log line or exception text
  (it is part of the request URL: report `type(e).__name__`).
- Poll the production API with a stored password, or test-call real WhatsApp contacts or cameras.
- Let a call to someone other than the owner skip `McpServer._approval_gate` (new calling tools must call it), or
  accept an approval from an agent's own words: the yes must be the owner's (a turn telerouter delivered after the
  question, or a tap on a smart screen).

- Smart display touch controls live in the speaker client. Bump the UI revision in `display._sse`
  when changing the page so connected kiosks reload after a client restart.
  Keep History and Limits as fixed targets with extra touch padding below the graph so repeated touch and mouse events select the same view.

## Hard-won facts

- **An agent's `trm_` token is issued once, not per start.** Only its hash is stored, so a (re)start reads the
  plain token back from `<dir>/mcp-token` on the agent host and reuses it while the hash still matches
  (`AgentRuntime._issue_mcp_token`). Rotating it on every start looks harmless but leaves a *running* gateway
  (a Hermes gateway keeps the token it read from config.yaml until its next config check) holding a dead
  token: its MCP calls get 401 for a minute or two and the voice answer says "the MCP server is down" while
  the server is actually fine. Regenerating a token is an explicit UI action (`POST /api/mcp-tokens`).

- **openWakeWord keeps the wake word in its window.** When feeding resumes after a pause (after a turn,
  or when a call starts) send a new AudioStart (`WakeStream.reset()`), or the old "hey jarvis" fires again
  and, e.g., hangs up the call that just started.
- **wyoming-faster-whisper ignores per-request vocabulary** (`transcript_names`); biasing works only with
  `--initial-prompt` (compose `WHISPER_PROMPT`) or its Home Assistant name source. Piper's "Call echo"
  sounds like "Coleco" to Whisper: use distinct names in tests.
- **GPU Whisper is an override file, not a separate compose.** `docker-compose.gpu.yml` only replaces the
  `whisper` service's image/command and adds the NVIDIA device; prod turns it on with `COMPOSE_FILE=...` in
  `.env`. The image is built locally from wyoming-faster-whisper's `Dockerfile.gpu` (no GPU tag on Docker Hub);
  when bumping the CPU image version, rebuild the GPU image from the same tag. Never use a `distil-*` model there:
  it ignores or breaks on `--initial-prompt`.
- **tmux targets**: `-t =name` matches a *session* exactly, but pane commands (`send-keys`, `capture-pane`,
  `paste-buffer`) need `=name:` (session:window), otherwise "can't find pane".
- **The tmux page is text, never a stream** (0.12): `capture-pane -p -e` in, the browser parses the SGR
  escapes itself (`termLines`/`termSpan` in app.js); typing out as `set-buffer` + `paste-buffer` (multi-line
  arrives whole) or `send-keys` for a key from `KEYS_RE` only. Which agent runs in a pane is read from `ps`
  descendants: `pane_current_command` is usually `bash`/`sh`/`node`, Claude Code is a `claude` binary and
  Hermes is `python3 -I -c <launcher>` with `hermes-agent` in argv, so match `AGENT_HINTS` rather than a
  binary name. A telerouter agent's session is labelled from its configured `tmux_session` even when its pane
  looks like `sh`. Never resize the pane from the browser (it scrolls): a resize while Claude Code or Hermes
  is drawing corrupts its layout. Closing an agent's own session is refused — the Agents page owns it.
  `telerouter/tmux.py` has no telerouter imports on purpose (the standalone `tmux_manager` ships the same
  file: change both or neither). Scheduled-task sessions are marked from `Engine.task_sessions`: a
  `task_session`'s `tmux_name` and the per-run sessions a `new_session` task keeps in
  `/data/tasks.json` -> `scheduler.info(t)["sessions"]` (a task that never ran has no session, which only
  means nothing matches its name).
- A tmux pane keeps old dialog text in its history: detect dialogs only in the last lines and never answer
  the same screen twice (`_handle_startup`).
- `asyncssh.get_server_host_key()` has no timeout argument: wrap it in `asyncio.wait_for`.
- Claude Code's Stop hook carries `last_assistant_message`; UserPromptSubmit carries `prompt`. Hooks and
  MCP servers are passed per session (`--settings`, `--mcp-config`) so the owner's `~/.claude` is untouched.
- Hermes registers shell hooks only when approved: `--accept-hooks` / `HERMES_ACCEPT_HOOKS=1` plus the
  allow-list entry `configure.py` writes. Its TLS trust is the OS store (no CA env var), which is why MCP
  goes through the SSH tunnel as plain loopback HTTP.
- `Account.dial()` returns before the INVITE task runs: a fresh call's state can still be `init`.
- Python 3.13 enables `VERIFY_X509_STRICT`: telerouter's CA has SKI and the server cert AKI/SKI/KeyUsage,
  otherwise strict clients refuse them.
- The dev host's port 18443 is taken by another project; the loopback MCP port defaults to 47700.
- MCP SDK 2.x moved FastMCP; telerouter implements the small MCP surface itself (`mcp.py`).
- **Claude Code's workspace-trust dialog preselects "No, exit"** (v2.1.302): pressing Enter quits the agent.
  `drivers.menu_keys()` moves the `❯` cursor to the wanted option first.
- **Claude Code 2.1.306 draws that dialog before it reads keys** (fixed in 0.10.1): an arrow sent the moment
  it appears is dropped, the Enter right after it isn't, so "No, exit" was chosen and the HomeLab task failed
  with "no Claude Code is running". `menu_keys()` now returns only the moves until the screen shows the cursor
  on the target, then Enter; the start-up loops resend keys when the screen didn't change for 3 s, and
  `_settle` stops at "the agent exited". Reproduce: start `claude` in `~` (home-folder trust is never saved)
  in tmux and send Down+Enter as soon as "Yes, I trust" is on screen. tmux `pane_current_command` shows
  `bash` for a running claude after an update; use `claude_transcript()` to tell if claude is alive.
- PBX numbers are dialed exactly as entered: feature codes keep `*`/`#` (`*43` is FreePBX's echo test, a safe
  live target). Stripping non-digits dialed "43".
- Home Assistant's MCP server (`/api/mcp`) answers 404 until the "Model Context Protocol Server"
  integration is added in HA; it accepts a long-lived access token as Bearer. Extra MCP servers are agent
  settings (`Agent.mcp_servers`), not telerouter tools.
- Context management (MCP `reset_context`): typing `/compact <keep>` or `/clear` with `tmux send-keys -l`
  then Enter works in Claude Code 2.1.302. `/compact` keeps the session id (SessionStart source "compact");
  `/clear` starts a new session id (SessionStart source "clear"), which `AgentRuntime._track` stores as
  `session_uuid` so restarts `--resume` the cleared conversation. The reset waits for the turn's Stop hook.
  Agents compact themselves only when the header says they are over `Agent.context_limit_k` (or the user asks):
  it is an instruction, not enforced; an agent that ignores it keeps growing.
- **Scheduled runs failed with a bare "TimeoutError" (0.13.5)**: two causes on 2026-10-31. (1) Every 2 s poll of a
  wait loop is an SSH command with a 30 s limit; one poll that hung on a busy host (CT 123, load 9 on 4 cores)
  raised `asyncio.TimeoutError`, which ended the run, and after a successful run it came from the context
  reminder and threw the run's answer away. Polls now go through `MachineRuntime._poll` (a hung poll is skipped;
  only the task's own timeout ends the wait), a failed context check/reminder/reset is a `context_note` on a run
  that stays "ok", and `scheduler._why` turns a timeout into a readable error. (2) Claude Code 2.1.314 opened
  "Teach auto mode about your environment?" on its own in an idle task session; the run's prompt was typed into
  it and never reached Claude. `claude_dialog_keys` dismisses it with Escape, `_ask_claude` answers known
  dialogs before typing and, if the prompt is not in the transcript after 15 s, once more and retypes it.
- **A finished run looked "still working" forever (0.38.2)**: a Claude Code transcript can grow by megabytes in one turn
  (images read as base64). Never re-read "everything since the prompt" with a byte cap: `_ask_claude` follows the
  transcript incrementally (line offset + `TurnWatch`). When a run seems stuck, check the transcript for `turn_duration`
  before blaming the dialog on screen.
- **Scheduled runs failed every 4 hours at about :12 local time (0.14.1)**: the owner's Proxmox backup job (every 4 h, all
  guests) cannot snapshot `dir`-storage containers, so it falls back to **suspend mode** and freezes each CT for its
  final sync (the agent host's LXC for 76 s on 2026-11-04, about 12 min into the job). The SSH keepalive (20 s x 3) dropped every
  connection to the frozen host, and `_ask_claude`'s "prompt never accepted? look again" step ran
  `claude_transcript` with a plain `_sh`, whose timeout failed the Compatibility run while Claude kept working.
  Now `_poll` also survives a lost or reconnecting connection and returns None ("saw nothing", never "prompt
  lost"), the look-again tolerates a hang, and `ssh.KEEPALIVE_COUNT_MAX = 9` (3 min). Clue for next time: on
  the agent host, `journalctl` shows `server_input_global_request: send reply: ... Broken pipe` from
  telerouter's address at the same time every 4 h; `/var/log/vzdump/lxc-<id>.log` on the Proxmox host shows "suspending guest".
- **Hermes clear/context (0.13.4)**: Hermes has no `/clear` that keeps the session name (its `/clear` is
  "clear screen + new session", same as `/new`). The agent's clear types `/new telerouter-<id> #<unix time>`:
  the gateway's `/new <title>` creates the session and then renames it, and `hermes chat -c telerouter-<id>`
  resumes the newest `"<title> #N"` (`resolve_session_by_title`), so a restart lands in the cleared
  conversation. Task sessions run a bare `hermes` and just get `/new`. Compact is `/compress <keep>`. The web
  UI's "New conversation" on a Hermes agent types that `/new` (a restart would resume the same titled session).
  Context size: Hermes' hooks and `state.db` hold only cumulative token counts, so telerouter reads the status
  bar (`☤ model · ~75.5K/1M · ...`, `hermes_context_size`); Hermes draws that part only in panes >= 76 columns,
  narrower panes give "unknown" and no reminder. Never resize a pane to get it (see the tmux page note).
- **Never type `/model` into a Claude Code session** (2.1.348): it prints "saved as your default for new sessions" and
  writes `"model"` into the owner's `~/.claude/settings.json`, changing every later session on that machine. Switch a
  session's model by restarting it with `--resume <id> --model <m>` (`switch_model`). Hermes' `/model` (0.22.4) is
  session-scoped unless `--global` is given; telerouter still passes `--session` explicitly.
- **Hermes has no non-interactive "list models" command** (0.22.4: `hermes model` is an interactive picker). Its
  picker caches each provider's live list in `~/.hermes/provider_models_cache.json`, which `HERMES_MODELS` reads; a
  provider only appears there after Hermes has listed it once (open `/model` in Hermes, or `hermes model --refresh`).
- **Claude Code ends some turns without the Stop hook**: on a subscription usage limit it prints "You've hit
  your session limit · resets …" and ends the turn (transcript: assistant text + `system`/`turn_duration`).
  `AgentRuntime._watch_turn_end` tails the transcript during a voice request and answers with that text,
  instead of leaving the caller waiting for `reply_timeout`.
- **Claude Code records the system prompt at a conversation's first request and reuses it on every
  `--resume`** (`--system-prompt-snapshot`, default on): changed voice instructions never reached Jarvis's
  existing conversation (verified: APPLE stayed APPLE after resuming with PEAR). start.sh passes
  `--system-prompt-snapshot off` when the installed claude knows the flag.
- Agents had Claude Code's own peer-session tools (ListAgents/SendMessage) and used them for "connect me to the
  X session"; the instructions now say voice goes through telerouter's connect_call. `mcp.fuzzy_pick` matches
  garbled spoken names ("Tether Outer T-Max" -> telerouter).
- **0.9 s of silence cut people off mid-sentence** ("…I usually close my…"). Endpointing now keeps a second
  listener running while Whisper transcribes; if the text looks unfinished (`vad.looks_unfinished`) or more
  speech arrived within 3 s, the parts are joined and re-transcribed (max 2 times). Defaults since 0.25: 1 s on
  speakers and phone calls (the phone app's pause), 45 s per request; old stored defaults are moved once by
  `store.migrate` (`VoiceSettings.pause_defaults`: never re-apply a migration on every start, it would undo the
  owner's own choice).
- **Whisper's cost is fixed, not per second of audio** (0.25): `small-int8` took ~2.2 s for 3 s *and* for 1.5 s
  of audio on prod (30 s window); `tiny-int8` ~0.6 s, `base-int8` ~1.2 s. So latency comes from *when* Whisper
  starts: `voice/live.py` starts it at a 0.35 s pause and reuses that text when nothing was said after it. The
  live words for screens use the separate `whisper-live` container so they never queue in front of the accurate
  request; wyoming-faster-whisper serves one request at a time per model. A cancelled request still finishes on
  the Whisper side (only the connection closes), so don't start requests needlessly.
- **Headless Linux speakers (no PulseAudio/PipeWire)**: Ubuntu's PortAudio includes the PulseAudio host API and
  fails to initialise at all without a sound server (`import sounddevice` raises). The client then falls back
  to `AlsaIO` (arecord/aplay, alsa-utils). Proxmox LXC: pass /dev/snd/controlC0, pcmC0D0p, pcmC0D0c, timer
  with `devN: …,gid=29,mode=0660`; set mixer levels in the service's ExecStartPre (no udev/alsa-restore).
- Foreign tmux sessions (not started by telerouter) have no hooks: `~/.claude/sessions/<pid>.json` (pid of
  the pane's claude, or a child of the pane's shell) gives the session id -> transcript. Read it from the
  line count noted before typing (`tail -n +N`), not a fixed tail: long turns push the prompt out.
- Over SSH (no terminal) tmux prints control characters in `-F` formats as `_`: tab-separated
  `list-sessions` output arrives as `calls_claude_/root`. Use a printable separator (`|~|`).
- **Speakers are virtual** (0.6): `Speaker` = mic device (client id) + output (`client:<id>` | `cast:<id>`);
  `VirtualSpeaker` is what voice/calls/MCP use (`engine.speakers`), `ClientConn` is only the device
  (`engine.clients`). Use `play()` for speech, `cue()` for beeps, `live()` for call audio. 0.5 configs are
  migrated in `store.migrate_raw` (each client -> a speaker with the same id, backup kept).
- **Google Cast**: a live WAV stream does not start before ~7 s is buffered (measured on a Mi Smart Speaker
  Lite), complete WAVs start in ~0.15 s and report FINISHED. Hence one LOAD per segment and no live calls on
  Cast outputs. Cast media is plain HTTP by necessity (receivers need publicly trusted HTTPS). When testing
  on a real Cast speaker at night, mute it (`SET_VOLUME {"muted": true}`) and unmute in a `finally`.
- **new_session** (0.7): `MachineRuntime.new_session` starts `claude -n <name>` in a new tmux session and
  answers the trust dialog with `drivers.claude_dialog_keys` (shared with the agents' start-up). Verified
  with a real Claude Code 2.1.302: trust dialog at 1 s, settled and `~/.claude/sessions/<pid>.json` present
  at 6 s. Off per machine until the admin ticks *New sessions*.
- **A call can trigger a speaker** (0.7.1): telerouter phoned the owner and said "Hey Jarvis" on the IP phone;
  the Raqqa laptop's mic heard it and started a turn. While any call that is not on that speaker is going on,
  the wake word no longer starts a turn there (`VoiceAssistant._other_call`; Voice setting `wake_during_calls`
  turns it back on). The wake word still answers/hangs up a call on the speaker itself.
- **Ringing bridge** (0.11): asking for a call from the phone app rings *your* extension first
  (`CallSettings.ring_first_contact`, a contact id) and dials the contact when you answer — a normal phone
  call instead of audio inside the app. "From the phone" is the requesting speaker's *device* platform
  (`Client.platform`, "android" for the app); an explicit `speaker` or `ring_first: false` keeps the old
  behaviour and `ring_first: true` forces it. The session's own `call` is the target leg, `me_call` is
  yours (both joined with `send_g711`, both hung up by `_cleanup`); `_say`/`_wait_answer` take an optional
  audio/call/extra-events because the person's leg answers before the target leg exists. The phone app
  itself is a plain speaker: nothing tells it a call is going on, so don't route the same call twice.
- **A Hermes turn's answer is its `post_llm_call` event, never the pane** (0.11.1): task sessions and tmux
  sessions telerouter did not start were answered by watching the pane, and a TUI pane contains the
  reasoning, the tool calls ("ran 1 command"), the status bar and - on a fresh session - the skills banner.
  That junk became the run's result ("task completed") and was read out to speakers. Hermes hooks are global
  to the host's install, so `MachineRuntime._hermes_events()` uses any `~/.telerouter/*/events.jsonl` on the
  machine: `_ask_hermes()` records the file size, types the prompt, and takes the `post_llm_call` whose
  `user_message` carries our nonce (`HERMES_EVENT_READER` runs on the machine and prints just the reply).
  The pane path stays for hosts without the hooks. `_settle_hermes()` waits for a new Hermes session's TUI
  to stop changing before typing. Also: `post_llm_call` carries the whole `conversation_history` (~1 MB, and
  `MAX_EVENT_LINE` used to drop those lines silently once the conversation grew), so `hook.sh` now trims that
  field with python and appends the line raw if it cannot.
- **Scheduled tasks** (0.8, `scheduler.py`): run state is in `/data/tasks.json`, not config.json. A
  `task_session` whose claude has exited (bare shell left in the tmux session) is killed and started again,
  but only if the task started it (0.10.1). Prompts
  carry a `scheduled task "X"` header (not "spoken request"), and a Jarvis run uses `Source("schedule", ...)`.
  MCP `_source()` returns None for it, so it counts as the agent acting on its own, and other voice requests
  to Jarvis fail fast with "busy with the scheduled task" instead of queueing behind the lock.
- **The owner's global CLAUDE.md on the agent host says to phone them when "a scheduled/cron check produced
  a result"**: a test run of a scheduled-task prompt in a scratch session phoned the owner twice (unanswered).
  That's why the task setting `calls` exists ("task" = told not to phone unless the task asks). Test
  scheduled-task prompts with `calls: "task"` wording, or on a machine without that CLAUDE.md.
- **Telegram per task (0.15)**: `messages` is separate from `calls` ("agent" / "task" / "always"). Before 0.15
  `calls: "task"` also forbade messages, so a task saved without `messages` and with `calls: "task"` loads as
  `messages: "task"` (`ScheduledTask._old_calls`). "always" = the scheduler itself calls `messaging.notify` after an
  ok or failed run (not on "stopped") and the agent is told not to send the summary too; a send error is recorded
  as the exception's class name only (a Telegram error can carry the bot token in its URL). An agent run by a
  machine session sends only if the MCP token in its own config has the `messaging` scope.
- Real Claude Code 2.1.303 answered the context reminder with exactly `TELEROUTER_CLEAR` in a session with
  nothing in progress; after `/clear`, `~/.claude/sessions/<pid>.json` names the new session id at once.
- **Claude Code honours `NODE_EXTRA_CA_CERTS` for HTTP MCP servers** (2.1.303, a Bun binary): a server signed by a
  private CA is "✘ Failed to connect" without it and "✔ Connected" with it (`claude mcp get <name>` checks
  without spending tokens). Pinned CAs (`ExtraMcpServer.tls_ca`) use this. The Zigbee IR Remote app (1.3.0)
  serves MCP on :8098 with its own CA.
- **Phone SIM calls** (0.42, `phonecalls.py`, app 0.6): the phone's contacts are a list of their own, sent per
  connection and kept in memory. Never store them, merge them into `Config.contacts`, accept a number for them, or let
  a request that isn't from that phone use them (`McpServer._asking_phone`). Send new, larger messages to or from the app only
  behind a `config.features` entry: servers before 0.42 close the socket on a text frame over 4 KiB.
  New WhatsApp contacts from a sync start hidden (`Engine._merge_targets`). Tests: `tests/test_phonecalls.py`.
- A submitted phone request survives transport loss. Keep explicit Cancel and wake arbitration
  effective, never replay the request, and keep stale turns away from replacement speakers.
- **Android app** (0.9, repo telerouter-android): `talk` with `"cue": false` must install the endpointer in
  `start_turn` itself (synchronously). The audio the phone sends right after the message is handled before
  the turn's task runs, and with the old flow it went to the wake word stream and was lost. Transcripts only
  go to devices whose hello said `"transcript": true`. In 0.9.0 the setup link named the page's address
  for pinning; opened through the owner's reverse proxy (a public name), the page presented Let's Encrypt and setup
  failed ("does not match"). Since 0.9.1 the link has `lan` (`own_address`) and the app enrolls through the internet address first.
- **A phone and a speaker both woke on one "Hey Jarvis"** (0.9.2): the owner chose that the phone answers.
  Since 0.26 it's a ranking the owner sets (Voice -> *Who answers*, `wake_order`; unlisted: phones first, so the
  default is unchanged): `VoiceAssistant._claim` decides at every wake, `_stand_down` cancels a speaker's listening
  turn or sends a phone `stand_down` and drops its late words (`_dropped`, 30 s). "Phone" = device stt or an
  `android` platform (the test helpers must set it, or a phone ties with a speaker and the first one wins).
- **The phone app is the web UI** (0.10, app 0.2): it shows `/` in a WebView, so every web UI change reaches the
  phone. Keep pages usable at 360 px wide (the ≤760 px layout: top bar + drawer, `main > h1` hidden because the top
  bar shows the page name). In the app (`APP`, user agent `telerouter-android/`) the UI adds `telerouter-app://talk`
  and `telerouter-app://assistant` links; don't rename them without the app.
- **Behind a sign-in proxy (Authentik forward auth) `Authorization` may belong to the proxy**: phones send the device
  token in `X-Telerouter-Token`. The proxy's cookie expires (Authentik: the provider's token validity); the app
  renews it by following the proxy's redirects for `/api/health`.
- **Caddy sends the upstream's address as Host towards an https upstream**: the SSO redirect URI came out as
  `https://127.0.0.1:8443/...` behind Caddy. `callback_url` uses `X-Forwarded-Host` from trusted proxies (NPM keeps
  Host anyway).
- SSO login CSRF: the start sets a `SameSite=Lax` binding cookie (Strict would not come back with the provider's
  cross-site redirect). Verified in the Android WebView against a fake provider behind Caddy.
- **Smart display page** (client `display.py`): no inline script/style either (CSP) and loopback only; keep the
  page's JS in the `JS` string (no package data: `pyproject` ships only the module). Don't measure overflow with
  `scrollHeight` there: the bubbles' entry animation (`transform`) counts as overflow and dropped the "You" bubble.
- **Screens / home screen (0.23)**: layouts live on the server (`Config.screens`, `models.Screen`), the client only
  renders them; positions are % of the screen (never pixels). The page's CSP `frame-src` is computed per request
  from the website sections, so the page must reload when that set changes (it compares `frames` in the events): a
  site added later showed a blank frame before that. Position things with CSSOM (`el.style.left = …`), which CSP
  allows; never `setAttribute("style")`. VNC passwords must never reach the page (`clean_screen`); VNC viewers run
  only while a page is connected. `vnc.py` was checked against a real TigerVNC `Xvnc` (VncAuth, wrong + right
  password, ZRLE); tests use a fake RFB server that sends every ZRLE tile type (`tests/test_client.py`). Calling
  `screens.task_changed` outside the event loop is a no-op (tests use `c.portal.call`). Client 0.12 is needed for
  screens; older display clients keep the 0.11 page. Live words (0.25, client 0.14): `partial` events grow a "You"
  bubble in place; the page must not re-run the bubbles' entry animation on every update (`t.shown`/`still`), and a
  partial is accepted only while the state is `listening` (a late one after the final words would stick).
- **Calendar sections (0.30)**: read Calendula only through `engine.gateway` (the owner's existing External MCP
  server), only its read tools, and send only the shaped agenda (`screens.agenda_view`) to the device — never the
  server's URL or token. Take "today" from Calendula's `get_context`, not telerouter's clock. The display client must
  accept the kind in `clean_screen` + `clean_calendars` (a 0.14 client silently drops unknown section kinds: update the
  kiosk client to 0.15). Tests: `tests/test_screen_calendar.py` (fake Calendula behind the real gateway).
  The month layout (0.31) starts at this week's Monday on purpose (the owner's Calendula screenshot): don't "fix" it
  to the 1st of the month. It ends at that month's last day (0.31.1, owner: next month's days made it too crowded). Its "+N more" fit must reserve the line before measuring, or the line is clipped.
- **Usage sections (0.45)**: send only what `usage_accounts`/`usage_history` shape (never the account email, machine
  names or models). Reading limits starts `claude` and `codex` on the host: keep it to connected displays that show them.
  A new `display` field must be passed at both `setScreen(...)` calls in the page's JS, in `snapshot()` and in
  `set_screen()`'s push. Client 0.19 is needed; change the `ui-0.xx` revision in `_sse` with every page change, so an
  open kiosk page reloads. Tests: `tests/test_screen_usage.py`.
- **T3 Code threads (0.47, `t3threads.py` + `t3_watch.py`)**: the tables are T3 Code's private ones (checked with v0.1.17,
  `orchestration_v2_projection_*` in `statev2.sqlite`): when threads stop showing after a T3 Code update, check them first
  (`python3 -I telerouter/t3_watch.py` on the host prints what it sees). Open that database with `mode=ro` only, and
  never print a prompt, reply or tool input. A thread whose turn ended but waits on a background command isn't listed. Never send these activities to phones.
- **RTSP cameras (0.24, `camera.py`)**: ffmpeg's stderr and its "Impossible to open '<url>'" line contain the camera
  password: never log stderr, only `_why(redact(...))`. Never put the URL with credentials on ffmpeg's command line:
  it goes through the 0600 ffconcat file (`-f concat -safe 0 -protocol_whitelist file,rtsp,...`). Checked with real
  ffmpeg 7.1 against mediamtx (auth, `@` in the password percent-encoded, wrong password, missing path). mediamtx
  refuses `:` in passwords: test passwords must avoid it. The iMac host needed `apt install ffmpeg`.
- Exit phrases for a tmux route must be short: "go back to the login page" is meant for the session.
- **Messaging** (0.13, `messaging.py`): a chat's footer comes from the target, not from the agent's reply; a text
  message header must contain "text message" (drivers and the agent instructions key off it). Telegram allows one
  poller per bot token (HTTP 409 = another program polls it). Agent tokens get `send_message` implicitly
  (`McpServer._allowed`), other tokens need the `messaging` scope.
- Agents search contacts by words like "camera": `list_contacts` matches the kind and its synonyms too.
- **Shared memory** (0.14, `memory.py`, SQLite `/data/memory.db`): the identity is the MCP *token*, not the
  session (all Claude Code sessions on a host that share the user-scope token are one agent with one inbox).
  Memory tools are registered with `memtool()` in `McpServer._define()`: it maps `MemError` to `ToolError`, records
  "last seen" and adds `unread_agent_messages`. `MemError` is the module's own exception (not the builtin
  `MemoryError`). SQLite calls are sync: call them through `engine.memory.run(...)` from async code. Replacing a
  note needs the version read (a stale one is refused); keep that, it is what stops two agents from overwriting
  each other. The MCP `initialize` instructions include `MEMORY_INSTRUCTIONS` only for tokens that can use the tools.

- **Quiet hours** (`quiet.py`): checked in the agent call path, `on_incoming` (603) and the MCP `_quiet_gate`
  (connect_call/phone_message/start_voice_call/announce/ask_speaker unless the user asked by voice). Blocked
  results start with "quiet hours" - phone-alert relies on that prefix (exit 2, no baresip fallback). Desk
  presence = any selected HA binary sensor `on` or changed within `desk_hold_minutes` (HA REST `/api/states`,
  using the URL+token of an agent's HA extra MCP server unless `quiet.ha_url/token` are set; cached 20 s).
- **Call approval (0.35, `approval.py`)**: the first call tool call files a question and *fails* (nothing dials);
  the retry with `approval=<id>` passes only when `rt.pending` (the turn the agent works on now) started after the
  question, is not a scheduled task, comes from the owner's own phone if it is a phone call, and `approval.answer()`
  reads it as yes ("no" words win: "yes... no wait" = no) — or when a smart screen tap set `Approval.answer`.
  Tokens without a telerouter-run agent can't be checked (their retry is accepted, documented). Approvals live in
  memory for 5 min (a restart drops them: the agent just asks again). The MCP test fixture turns
  `confirm_calls` off; the approval tests turn it on.
- **Calls in other languages (0.34, `voice/languages.py`)**: a call's `CallSession.language`/`tts_voice` override the
  global voice settings only for that call (`_say`/`_listen` read them). A new language needs a Piper voice name that
  exists in wyoming-piper's `voices.json` (check: `docker run --rm --entrypoint grep rhasspy/wyoming-piper:2.5.2 -o
  '"tr_TR[^"]*"' /usr/src/wyoming_piper/voices.json`) and all four phrases; `test_languages.py` checks both.
- `phone_message` with `wait_for_reply`: message read once (repeat defaults to 1), then only the start blip,
  then listen. Reading it twice before the beep confused the user.
- A speaker connected to a tmux session stays connected across wake words: "Hey Jarvis" + a short exit phrase
  (`machine.is_exit`: "back to Jarvis", "disconnect", "leave the session") ends it; also 15 idle min or a restart.
  A phone call on a speaker ends with just the wake word.
- **Deploying while a speaker turn is in flight cuts the spoken answer**: when the request came by voice,
  schedule the deploy (`docker compose pull && up -d` in CT 118) in a background job that starts after replying.
- Never poll the prod API with a stored password in a loop: a stale password locked the admin account. The
  lockout is in memory (`docker compose restart telerouter` clears it). Check prod via `docker logs`.

- **MCP gateway (0.20, `gateway.py`)**: two different "extra MCP" features exist. `Agent.mcp_servers` = one agent talks
  to the server itself (written into its Claude/Hermes config). `Config.external_mcp` = telerouter is the client and
  re-serves the tools to every token it is shared with. The official Python SDK server (mcp 1.x FastMCP,
  streamable-http) answers with SSE and needs `Mcp-Session-Id`; both are handled and were checked against it.
  Claude Code calls `mcp__telerouter__<name>__<tool>` fine (a `__` inside the tool name is OK, verified with a real
  `claude -p`). Agents only see new external tools after reconnecting (we announce `listChanged: false`, stateless).
  The python `mcp` 2.x renamed FastMCP to MCPServer; pin `mcp<2` for quick test servers.

- **Gmail (0.21, `gmail.py`)**: Google's *Web application* OAuth clients take only https redirect URIs with a domain
  name (no IPs; loopback http is for *Desktop* clients), hence `GmailSettings.redirect_uri` and the paste flow. A consent
  screen left in *Testing* makes refresh tokens die after 7 days (`invalid_grant` → `GmailAccount.error`, "reconnect").
  `prompt=consent` + `access_type=offline` is what makes Google send a refresh token every time. The callback is in
  `PUBLIC` because the session cookie is `SameSite=Strict` and Google's redirect is cross-site; the `state` protects it.
  Google blocks OAuth in embedded WebViews (`disallowed_useragent`): the Android app can't connect accounts. Tests use a
  fake Google behind `httpx.MockTransport` (`tests/test_gmail.py`); not yet run against the real Google APIs.
- **Gmail app passwords (0.22, `gmail_imap.py`)**: Gmail lists `MOVE`/`UIDPLUS` only *after* LOGIN and imaplib keeps the
  pre-login list, so `_session` re-reads CAPABILITY (checked against the real imap.gmail.com: pre-login it shows only
  IMAP4rev1 + X-GM-EXT-1). Never fall back to `\Deleted` + `EXPUNGE` (can delete for good). Python 3.13's imaplib quotes
  mailbox args itself but leaves already-quoted ones alone: pass names through `q()` (quoted + modified UTF-7). Folder
  names are localized ("[Gmail]/Tüm Postalar"): find them by special-use flags. Keep REST and IMAP behind the same
  `RestMail`/`ImapMail` methods; tools must not branch on the account kind. Tests: `tests/fake_imap.py` is a Gmail-like
  IMAP server over TCP (so the real imaplib parses real wire data). Not yet run against a real mailbox.
- **Classroom (0.27, `classroom.py`)**: no app-password path exists (no IMAP-like protocol), so it always needs the
  owner's Google OAuth client, and the Classroom API enabled in that project (403 "has not been used ... or it is
  disabled" → a readable message). `turnIn`/`patch` on submissions only work for coursework created by the *same*
  Cloud project, so write tools would be useless for a student: keep it read-only. proto3 JSON drops zero fields: a
  `dueTime` of `{}` is 00:00 UTC. School (Workspace for Education) admins can block unconfigured apps, and users marked
  under 18 are blocked by default: the admin must trust the client ID. Tests: fake Google + Classroom behind
  `httpx.MockTransport` (`tests/test_classroom.py`); not yet run against the real Classroom API.
- **Built-in browser (0.28, `browser/`, `browser.py`)**: Chromium's DevTools port has no auth, hence the relay with a
  token file; `--remote-allow-origins` is set for the loopback only. The sandbox needs `browser/seccomp-chromium.json`
  (copied from insta_logger: Docker's default profile + the clone/unshare calls Chromium's namespace sandbox needs);
  `CHROMIUM_NO_SANDBOX=1` exists only as a last resort. Prod's compose dir is a copy, so the seccomp file must be copied
  there too. One tab serves the owner's screen and the agents' reads (lock + `SCREEN_IDLE`); in a headful window a
  screenshot needs that tab in front, which a single tab guarantees. Classroom renders after `load`: `_settle` waits
  until the text length is stable 3 polls in a row. `navigator.webdriver` stays false (no `--enable-automation`).
  **Google sign-outs on every browser restart (found 2026-11-30)**: Google rotates its sign-in cookies every ~10 min
  while a Google page is open (`accounts.google.com/RotateCookiesPage`) and the rotation leaves a *session-only*
  cookie; Chromium drops session cookies at exit unless startup is "continue where you left off". So a restart after
  the first rotation ended the session (Google shows "choose an account"), a restart before it didn't. Fixed in 0.29.2
  with the managed policy `RestoreOnStartup: 1` + `--restore-last-session` (browser/policies.json): session cookies
  now survive restarts (tested: a session cookie survives a container recreate with the new image, is lost with
  0.29.1). Not the cause, checked: cookie encryption (`v10`, fixed key), lost rotations (clean stop since 0.29.1 did
  not help), device-bound sessions (Debian's Chromium has no field trials). The restored tab is the only tab
  (`_tab()` closes extras). `BROWSER_VERSION` pins the browser image so telerouter updates don't restart it.
  The page mapping was checked on the owner's real (Turkish) school account on 2026-11-30: home 17 `/c/<id>` links,
  to-do/missing/done pages with `/c/<cid>/a/<aid>/details` links, classwork, stream and people pages all load.
  **The UI follows the account's language**: the account button says "Google Hesabı: Name (address)" in Turkish, so
  never match English words in page text; the address is taken from the first aria-label with "(x@y)" (0.28.1 fix:
  0.28.0 looked for "Google Account" and could not connect a Turkish account).
- **Sessions API (0.17, `apisessions.py`)**: `/v1/*` is outside `/api/` on purpose (bearer token, no cookie/CSRF), so
  never add a `/v1` route without `api_token()`. A `sessions` token sees only its own sessions (404 for others). Per-session
  MCP files go through `_write_remote` (stdin) into `~/.telerouter/api/<name>/` (Claude uses `--settings`/`--mcp-config`).
  Never put a server token on a command line. `MachineRuntime.new_session(by_api=True)` checks `allow_api_sessions`,
  not `allow_new_sessions`. Tests: `tests/test_apisessions.py` (FakeRT, no SSH).

- Codex and Hermes job MCP uses standalone stdlib `agents/session_mcp.py` over stdio, including on resume.
  Never put secrets in the registry or change global provider settings. Keep TLS trust per server and retry
  DELETE when remote cleanup fails. Exercise both `tests/test_apisessions.py` and `tests/test_native.py`.

- Keep Codex workspace-write limited to new Sessions API jobs with an admin-set `api_codex_root`.
  Check the physical path and effective sandbox on both start and resume. Do not change voice, task or
  ordinary Codex permissions. Hermes' SSH account is its filesystem boundary.

## Status (v0.50.0, 2026-12-27)

Releases: tag `vX.Y.Z` -> CI builds multi-arch `ghcr.io/revocx35/telerouter:X.Y.Z` and `:X.Y`; prod follows
`TELEROUTER_VERSION=<major.minor>` (CLAUDE.local.md). Commit as `97547472+revocx35@users.noreply.github.com`, run the
leak check (gitleaks + git grep over history) before every push.

0.50.0 + client 0.21.0 (2026-12-27, owner: "add antigravity to telerouters usage tracking also add an option to limit
what it shows so i can select it to only show gemini usage"): Antigravity token history (`usage_scan.py` reads
`transcript.jsonl` from `~/.gemini/antigravity-cli/brain`, `~/.gemini/antigravity/brain`, and T3 Code's
`antigravity-acp/brain`) and subscription limits (`agy usage --json`), LiteLLM `gemini` prices, smart display support
(`client 0.21.0`), and `config.usage.antigravity_gemini_only` (`PUT /api/usage/options`, Providers menu toggle).
`uWaste()` keeps its own `U_WASTE_ORDER = ["codex", "claude"]`. 522 tests pass. ARCHITECTURE §4.6.

0.49.0 (2026-12-26, owner: "add an continuous task option to no waste tasks ... for example make an video and upload to my yt
channel ... select how many no waste tasks can run at the same time"): `repeat: "continuous"` and `NoWasteRule.concurrent`
(ARCHITECTURE §4.6). `count` is now only the number per round. 519 tests pass. UI checked in
Chromium at 1440 and 390 px.

0.48.0 (2026-12-26): Voice agent overrides apply per spoken turn. Keep explicit routes ahead of
Store.voice_agent() and leave Store.default_agent() for nonvoice users. Model lists follow agent kind.

0.47.1 (2026-12-26): `GET /v1/machines` gives every model an agent offers instead of the first 24 (Hermes has hundreds, so
apps such as Kopyo missed most of them). 506 tests pass.

0.47.0 + client 0.20.0 (2026-12-25, owner: "add an t3 code thread tracking in telerouter smart screens ... same way as it
shows for the telerouter agents that are working"): T3 Code threads in the activity pill (ARCHITECTURE §3.3), a checkbox per screen.
The pill now lists several activities. 506 tests pass.

0.46.1 (2026-12-24) Optional Codex app job folder for unattended transfers. 500 tests pass.
Real Sessions API over SSH with a private CA, MCP, a 5 MiB download and curl PUT on Claude Code,
Codex and Hermes. All checksums matched. Codex denied a write in the parent folder.

0.46.0 (2026-12-24) Sessions API model discovery and per-job MCP on Codex and Hermes (ARCHITECTURE §4.3.1).
490 tests pass. Real Claude Code, Codex and Hermes each called a private-CA HTTPS probe on two turns.

0.45.0 + client 0.19.0 (2026-12-23, owner: "add support for usage viewer in smart screens so i can view my codex and
claude usage"): *Usage* section for smart display home screens (ARCHITECTURE §3.3). 6 new tests; 479 pass. Page checked in
Chromium at 1280x800 in six sizes, the editor at 1280 and 390 px.

0.44.0 (2026-12-23, owner: "add an feature called no waste tasks ... the user sets an amount of usage they want to have
left ... at the end of the week and a starting day"): Usage page tab *No waste* (ARCHITECTURE §4.6). The task cards and
form are `taskBoard(noWaste)` in app.js, shared with *Scheduled tasks*. Also fixed: switching the tab while the page was
refreshing left the new tab on "loading". Tests: `tests/test_nowaste.py` (9); 473 tests pass. UI checked in Chromium at
1440, 1000 and 390 px.

0.43.1 (2026-12-23, owner: "make claude orange and codex white just like t3 has"): T3 Code's provider colors and order
(Codex first) on the Usage page; Codex uses the text color in light mode. Claude's banked reset credit, missing before,
is read from T3 Code's cache (ARCHITECTURE §4.6). `tests/test_usage.py` has 20 tests; 464 tests pass.

0.43.0 (2026-12-23, owner: "add usage tracking ... just like in the t3 code, use the same ui with telerouter's colors"):
Usage page (ARCHITECTURE §4.6). Not taken over from T3 Code: redeeming Codex reset credits (spends them) and providers
other than Claude Code and Codex. Tests: `tests/test_usage.py` (18: scanner, storage, windows, prices, limits, API
auth); 462 tests pass. UI checked in Chromium at 1440, 820 and 390 px, light and dark.

0.38.2 (2026-12-20, owner: "a scheduled task got stuck on the 'teach auto mode' prompt"): a Homework run on a
Claude Code machine never finished in telerouter although Claude ended its turn. Its transcript was 10 MB (page images
as base64) and `_ask_claude` re-read everything after the prompt with `head -c 4000000` on every poll, so the
`turn_duration` entry (at 9.8 MB) was never seen; the "Teach auto mode" offer on screen was only a bystander (Claude
Code shows it after 5 auto-mode denials, once the turn ends). Now `_ask_claude` reads only the new lines on each poll
(`transcript_lines_cmd`: `tail -n +N | awk`, lines over 512 KB sent as empty lines so the count stays right, at most
~4 MB of whole lines per poll; `new_transcript_lines` keeps a half-written last line for the next poll) and feeds them to
the stateful `runtime.TurnWatch`. Tests: `test_turn_end_found_in_a_transcript_of_many_megabytes` (real tail|awk on an
11 MB file), `test_transcript_poll_keeps_whole_lines_only`.

0.38.1 (2026-12-20, owner: "raise the telerouter MCP limit"): `mcp.MAX_BODY` 256 KiB -> 32 MiB so an agent can pass a
whole homework PDF (Rubikon `submit_homework`/`revise_homework` `pdf_base64`, up to 20 MB) through the gateway; a
10-page textbook PDF was refused with 413. Auth still runs before the body is read. Test: `test_large_bodies_pass_up_to_the_limit`.

0.38.0 (2026-12-19, owner: "show the matching models while I type, and all models, I don't remember the names"):
the task form's Model box is a searchable list (`modelPicker`, not `<datalist>`) fed by `GET /api/machines/{id}/models`
(Claude Code: `CLAUDE_MODELS`; Hermes: its provider model cache, as `provider:model`, ~330 on prod). Hermes
`provider:model` launches with `--provider/--model` and switches with `/model M --provider P --session`, waiting for
"Model switched". Tests in test_apisessions.py (`_Sh` fake shell) and test_tasks.py.

0.37.0 (2026-12-19, owner: "a model selector for scheduled tasks, for both Hermes and Claude Code"): `ScheduledTask.model`
(sessions only; the form offers a datalist from `/api/tasks` `models`, free text allowed). New sessions start with
`--model`; a kept session whose model changed is switched by `MachineRuntime.switch_model` (Hermes `/model … --session`,
Claude Code restart with `--resume <id> --model`). Agent-conversation tasks keep the agent's model. 407 tests pass.

0.36.0 (2026-12-15, owner: Hermes said the lights "were already on" while they were off, from a 392k-token
conversation; "the agent instructions should make the agent clear itself when it grows too much"): `Agent.context_limit_k`
(default 200, 0 = off; UI "Context limit"). Above it `runtime.request_header` adds ", over your <N>k limit: compact after
this reply" and the voice instructions tell the agent to answer first and then call `reset_context` itself (compact with
`keep`, or clear when nothing is ongoing). The instructions also say never to trust a smart-home state from earlier in
the conversation (check live state first; "on for a minute" = on, verify, wait, off). Changing the limit applies on the
next request (not in `_launch_sig`, no restart). 399 tests pass.

0.35.0 (2026-12-12, owner: "before calling it asks 'calling (name and number), do you approve' and only calls when
I say yes" + "the smart screens should also display yes no"): `approval.py` + `McpServer._approval_gate` on
connect_call / phone_message / start_voice_call (`CallSettings.confirm_calls`, on by default; the ring-first contact
and `*` feature codes are exempt). Smart screens show the question with Yes / No (client 0.17: `POST /approval` on the
display listener, token + Origin + JSON checked; `approval_answer` over the WebSocket). 397 tests pass; the dialog was
checked in headless Chromium at 1280x800 and 390x844.

0.34.0 (2026-12-12, owner: "call my friend and tell him I'm waiting for him to join the game, via wa2sip"):
`phone_message` takes `sender` (the call opens "... with a message from <sender>") and `language` (`voice/languages.py`:
code or name -> Piper voice + Whisper code + the intro/goodbye phrases; 10 languages); `start_voice_call` takes
`language` too, `say`/`listen` then use it. The voice is warmed up before dialling (Piper downloads it on first use,
~3 s). Checked with real wyoming-piper 2.5.2 (tr/de voices downloaded and spoken); 378 tests pass. Not yet
run on a real WhatsApp call (never test-call real contacts: the owner tries it).

0.33.2 (2026-12-08, owner: "i tried again but didnt work"): the real cause of the lost drafts was the picker redrawing
itself (above); 0.33.1's explanation ("Browse" must be pressed) was wrong, its one live success was luck. 10/10 held
test uploads stayed in the picker with the wait. Failed attaches are now logged with their reason.

0.33.1 (2026-12-08, owner: "i tried uploading 2 drafts didnt work"): files went to Drive but not onto the assignment,
because the picker only attaches when its "Browse" opened the file chooser (`GoogleBrowser._choose`). Found and proven
on the owner's account with their OK (a PDF attached as a draft, the picker closes itself).

0.33.0 (2026-12-08, owner: "can you add draft only but not submiting so i can submit my self"): `classroom_prepare_upload`
+ `classroom_attach_draft`, the *Attach drafts* box per token, `POST /v1/classroom/uploads` (ARCHITECTURE §6.3). 6 new
tests (364). Checked on the real account up to the open picker (menu, picker frame, its file input), and the file hand-over
(24 MB, hash equal) in a real Chromium on a stand-in page.

0.32.1 (2026-12-01, owner: "when i say hey jarvis and my phone and an speaker picked it up i could set its priority
that just stopped working"): the phone reached telerouter 7-18 s after the iMac's wake word (mobile data), past
`SAME_WAKE_S`, so both answered. A claim now holds while its device is still listening/thinking on that turn, up to
`LATE_WAKE_S` (20 s) (`_same_wake`). 1 new test (358).

0.32.0 (2026-12-01, owner: "add view homework details support so links added to homeworks homework attachments and
pdfs can be vieved by the agent"): `classroom_read_attachment` + numbered `attachments` in `classroom_get_coursework`
(ARCHITECTURE §6.3); MCP image content; `read()` loads a stuck page once more. 10 new tests (357). Live on the owner's
account: Google Docs, Slides, Forms, Word, PDFs (text + page pictures) and Drive images all read.

0.31.2 (2026-11-30, owner: "even tough i finished my geopgraphy homework due today it still shows its deadline on the
day"): Classroom's to-do lists and an assignment's status are read only once Classroom has drawn them
(`GoogleBrowser._until` + `READY`): a read could come back empty or partial, so a turned-in homework was in no list
and its Calendula task stayed open. 1 new test (empty → partial → full list, status without buttons first; fails on
0.31.1). Live: three full reads in a row identical (8 assigned / 7 missing / 20 turned in).

0.31.1 (2026-11-30, owner: "remove the days from the next month its too crowded"): the month grid ends at the
month's end (5 or fewer rows), client 0.16.1.

0.31.0 (2026-11-30, owner sent a screenshot of Calendula's month view: "i want this look"): calendar section layout
**Month**, client 0.16 (ARCHITECTURE §3.3). Checked in Chromium at 1920x1080 against the screenshot.

0.30.0 (2026-11-30, owner: "add calendular support to telerouter screens so i can put my self hosted calendular in my
telerouter screen"): **Calendar (Calendula)** screen section, client 0.15 (`screens.py` calendar part, ARCHITECTURE
§3.3). Reuses the External MCP server connection. 7 new tests; 345+ pass; display page checked in Chromium at 1920x1080.

0.29.2 (2026-11-30, owner: "why does it keep signing out can you dig into it"): the real cause of the Google
sign-outs (session-only cookie from Google's rotation dropped at every restart; see the browser gotcha) fixed with
`RestoreOnStartup`; password saving, browser sign-in and sync off by policy; `BROWSER_VERSION` decouples the browser
image from telerouter releases.

0.29.1 (2026-11-30): the browser container stops Chromium cleanly (SIGTERM + wait, `stop_grace_period: 40s`) after the
owner's Google session was lost on a restart.

0.29.0 (2026-11-30, owner: "can you also add an clasroom api and also add clasroom connection to calendular ... the
agent can tie an homework task to an homework so when i actualy finish and submit it that task autmaticly gets marked
as done"): **Classroom API** `/v1/classroom` + structured `Classroom.assignments` / `assignment_state` for both kinds
(ARCHITECTURE §6.3) and the `classroom_assignments` MCP tool; the Classroom card shows the CA fingerprint for apps.
Calendula 1.1.0 connects to it (its own repo). The to-do pages are read with `?hl=en`, checked on the owner's real
account: 9 assigned / 7 missing / 19 turned in, every due text parsed, single-assignment state matches the lists.
4 new tests (ids/refs/due parsing, structured lists + state through the fake browser and the fake Google API, the REST
API's auth, states, busy 503); 339 tests pass.

0.28.1 (2026-11-30, owner: "Classroom opened, but the signed-in address could not be read ... i get this even when its
open"): the account address is found in any UI language (the owner's Classroom is Turkish: "Google Hesabı"). Test added.

0.28.0 (2026-11-30, owner: "i cant do o auth can you do an chroimium container just like the apps insta_logger and
tiktok_logger u made"): **built-in Google browser** for Classroom (`browser/` image `telerouter-browser`, compose profile
`browser`; `browser.py`; Classroom accounts of kind `browser`, ARCHITECTURE §6.3): live screen in the UI (pictures +
click/scroll/keys/text), *Done: connect*, all classroom_* tools read the website as text + links, new
`classroom_open_page`. CI builds both images. 6 new tests (fake Chromium over the CDP client: input mapping, URL
allow-list, owner's screen pausing agents, missing token, connect/sign-in checks, every tool for a browser account,
signed-out and wrong-account errors, sign-out on removal, the admin endpoints with CSRF); 335 tests pass. End to end
locally: real browser container + telerouter + Chromium (Playwright) at 390 px: Google's sign-in page on the screen,
tap into the field, typed text arrives, Done before signing in gives a readable error; chrome://sandbox "adequately
sandboxed".

0.27.0 (2026-11-29, owner: "Just like how gmail works can you add google classroom support too to telerouter"):
**Google Classroom** (`classroom.py`, ARCHITECTURE §6.3): *MCP access → Google Classroom* (connect/reconnect/rename/
check/remove accounts with Google sign-in, Gmail's OAuth client and callback), one box per account in the token's Edit
dialog, 8 read-only `classroom_*` tools (incl. `classroom_upcoming`, the homework overview). 7 new tests (OAuth flow,
single-use state, missing boxes revoked, reconnect as another address, client required, due-date parsing, tools following
the token, upcoming/overdue/turned-in, course by name, id validation, per-token accounts, refresh, disabled API, revoked
sign-in, the admin API through Gmail's callback and paste route); 329 tests pass. UI checked in Chromium at 390 px.
Not yet run against the real Classroom API (prod has no Google OAuth client yet: Gmail there uses app passwords).

0.26.0 (2026-11-20, owner: "a priority setting so i can decide when i say hey jarvis and both my phone and an speaker
picks it up which one answers"): **Who answers** card on Voice & calls (`VoiceSettings.wake_order`, up/down list;
unlisted: phones first = the old default). `VoiceAssistant._claim` replaces `_phone_wins`; the loser stands down; a
phone gets `stand_down` (app 0.3.3 closes its sheet) and its late words are dropped. Two speakers no longer both answer.
2 new tests (+ app: 3); 322 tests pass. UI checked in Chromium at 1280 and 360 px.

0.25.0 (2026-11-20, owner: "in the new screens feature ... it only shows what i said after i finish speaking can you make
it so that it shows what im saying live just like on the mobile app" + "the current wait time on android client is great
can you make that wait time on other things like the smart speakers and when i call from phone extension"): **live words
on the smart display** (hello `"partial": true`, client 0.14; `{"type":"partial"}` from the new `whisper-live` service,
tiny-int8) and **shorter waits** (`voice/live.py`: Whisper starts at a 0.35 s pause and its text is reused at the end;
default pause 1 s on speakers and phone calls like the phone app, old defaults moved once). Measured on prod with real
Whisper (host overloaded at the time, swap full): text ready 2.7-3.2 s after the end of speech before, 0.0-0.3 s after.
7 new tests (early request reused / redone after more speech, migration once, partials only for screens and never after
the final words, display partial events + snapshot + session); 320 tests pass. Display page checked in Chromium.

0.24.0 (2026-11-19, owner: "yeah can you add rtsp" after pasting a camera's rtsp:// address): **Camera (RTSP)**
sections (`camera.py`, client 0.13; the display's `/vnc/` endpoint became `/feed/`). 3 new tests (URL building,
redaction and error mapping; the viewer with a fake ffmpeg: password not in argv, 0600 list removed after the first
picture, wrong password; the display hiding camera credentials and starting/stopping the viewer) + RTSP cases in the
screens API test; 316 tests pass. End to end: mediamtx + real ffmpeg + Chromium, address pasted with credentials in
the editor, live picture on the kiosk, password nowhere in either page.
0.23.0 (2026-11-19, owner: "expand the home screen on the new smart display feature ... a screens section where i can
select one and edit its settings ... an edit ui section ... move the clock change its size/font and add sections, in each
section ... vnc ... an website or an scheduled task summary ... the summary of my mails"): **Screens** page + home-screen
editor (`screens.py`, client `vnc.py`, ARCHITECTURE §3.3), client 0.12. 9 new tests (models validation, the screens API
with CSRF/write-only VNC password/kept-or-cleared on server change/task validation/reset/device removal, the `display`
message on hello and on a task run, task summaries with a newer error, DES vector + PNG round trip, the VNC viewer
against a fake RFB server with every ZRLE tile type + Raw + CopyRect + DesktopSize, wrong password and broken ZRLE, the
display's secrets/frame-src/VNC endpoint/size report, the session passing it on); 313 tests pass. End to end locally:
server + real display client + TigerVNC + Chromium (Playwright): layout built in the editor (add, drag, resize, clock
font/size), saved, shown on the kiosk at 1920x1080 with a live VNC picture, a framed site and the mail summary; editor at
360 px without overflow, no console errors.
0.22.0 (2026-11-19, owner: "can you implement the 1st option [IMAP + SMTP with a Google app password] as another way to
connect rather then taking place of the existing setup"): **Gmail app passwords** (`gmail_imap.py`, ARCHITECTURE §6.2):
*Connect with an app password* next to Google sign-in; the tools now go through `RestMail`/`ImapMail`. 7 new tests
against a Gmail-like IMAP server (connect + wrong password, search/read/thread/attachment with a localized All Mail and
non-ASCII labels, labels/read/star/archive, trash + restore with MOVE seen after login, send with Bcc on the envelope,
reply, drafts create/update/send/delete, a revoked password and recovery, the admin API); 304 tests pass. Checked against
the real imap.gmail.com / smtp.gmail.com: TLS, capabilities, a wrong password gives the readable error. Not yet run with
a real mailbox.
0.21.0 (2026-11-19, owner: "add gmail mcp feature to telerouter where i can click an link to authanticate with google
and then agents that have the gmail section or sub boxes like send mail see mails create drafts ... can use the telerouter
mcp to controll my gmail. it should support multiple acounts"): **Gmail** (`gmail.py`, ARCHITECTURE §6.2): *MCP access
→ Gmail* (own Google OAuth client, connect/reconnect/rename/check/remove accounts), per-token per-account boxes (read /
draft / send / organize / trash, agent tokens editable now) and 14 `gmail_*` tools. 12 new tests (OAuth flow with PKCE,
replay/forged state, refused code, multiple accounts, reconnect as another address, tools following the boxes,
search/read/HTML body/attachment, send/reply/header injection/drafts, labels + trash, access level vs. boxes, refresh
and revoked sign-in, MIME/HTML helpers, the admin API with CSRF/write-only secret/public callback/paste flow/removal);
297 tests pass. UI checked in Chromium (desktop and 360 px, no overflow). Not yet run against the real Google APIs.
0.20.0 (2026-11-18, owner: "add external mcp support to telerouter so i can connect an external mcp to telerouter and it
is available to all agents that already have the telerouter mcp"): **MCP gateway** (`gateway.py`, ARCHITECTURE §6.1):
*MCP access → External MCP servers*; telerouter connects as an MCP client (Streamable HTTP, JSON or SSE, sessions,
pinned CA) and re-serves the tools as `<name>__<tool>` to all tokens (or chosen ones), with per-tool hiding. API
`/api/external-mcp`. 9 new tests (listing/calling for every token over JSON and SSE, sharing + hidden tools + off,
bad upstream credentials, redirect refused, expired session re-initialized, oversized answer, removal ends the
session, name cleaning, stateless servers, the admin API with CSRF/write-only token/URL change needs the token
again); 285 tests pass. Checked against the official MCP Python SDK server (mcp 1.x, streamable-http) and Claude Code
calling a `demo__add`-style tool. Not yet run in prod or with the UI in a browser.
0.19.0 (2026-11-18, owner: "make an new smart display feature to telerouter so that when i say hey jarvis and start
speaking it is shown on the screen of the imac and the response the agent gives is also shown just like the telerouter
mobile app"): **smart display** in the speaker client 0.11 (`client/telerouter_client/display.py`, ARCHITECTURE §3.3):
`--display PORT` serves a loopback-only kiosk page (clock when idle, listening/thinking/speaking orb, "You"/agent
bubbles) fed by the session's `state`/`transcript` frames; `--display-on-listen CMD` wakes the panel. Server: `config`
carries `assistant` (agent name). 5 new tests (loopback-only parsing, CSP/Host/method/size refusals, the event stream
with state + transcripts + the wake command, the stream cap, the session feeding the display); layout checked in
Chromium at 1920x1080 (Playwright screenshots); 276 tests pass. Running on a real iMac16,1 kiosk (ALSA backend; its
internal speakers only sound when all 4 channels are fed: an ALSA `plug` with a 1->4 `ttable` + `snd-hda-intel model=mbp11`).
0.18.0 (2026-11-17, owner: "... model selection so i can select which model to use" for ADM): `model` in `POST /v1/sessions`
(MODEL_RE-validated, shown in the session record) replaces the machine's new-session model; Hermes machines get
`hermes --model` only when a model is asked for (their stored new-session model was always Claude's and stays unused).
2 new tests; 271 tests pass.
0.17.0 (2026-11-16, owner: "make an new app named agentic download manager ... ADM connects to telerouter via an api (i want
you to add api support to telerouter) and creates an new tmux session"): **Sessions API** (`/v1`, ARCHITECTURE §4.3.1):
MCP-token scope `sessions`, machine switch *Apps may start agent sessions here*, per-session MCP servers for the agent
(Claude Code). 13 new tests (auth/scope/throttle, machine opt-in, the whole session flow with the MCP files and their
removal, ownership 404s, busy 409, validation, the open-session cap, token revocation, restart → `lost`, launch line);
269 tests pass. The ADM side was run end to end with a real Claude Code 2.1.325 using the same `--settings`/`--mcp-config`/
`NODE_EXTRA_CA_CERTS` launch (`claude -p`, not through tmux). Not yet run against a real machine through telerouter's tmux path.
0.16.2 (2026-11-07, owner: "can you add and edit button"): *MCP access* had no way to change an existing token
except the shared-memory toggle, so adding `messaging` to an existing Claude Code token needed the browser console. The
toggle is now an **Edit** dialog (same fields as *New token*: name, scopes, contacts, speakers) that PUTs
`/api/mcp-tokens/{id}`; the secret is unchanged, and a connected client sees new tools after it reconnects. The tokens
table scrolls inside its card on phones (it overflowed the 390 px viewport). 1 new test; 256 tests pass.

0.16.1 (2026-11-07, owner: "when i say hey jarvis and both my phone and speaker pick it up only the phone picks it up
but the new update broke it. also after listening it doesn't go to thinking"): a device-stt phone's words arrive
seconds after the wake word, past `SAME_WAKE_S`; the stand-down now runs at its `hello`/`wake` (`phone_woke`). Prod
logs showed no on-device utterance ever arrived: Android's on-device recogniser on piped audio never sent its final
result, so app 0.3.1 sat on "Listening…" until its 30 s give-up and then fell back to Whisper. App 0.3.2 takes the
last partial words 0.8 s after asking for the result and sends `wake`. 2 new tests; 255 tests pass (0.16.0 had 253,
not 258).
0.16.0 (2026-11-06, owner: "The telerouter mobile app uses the servers whisper/piper which is slow ... especially if
there are noises in background, can you make it run on the client side on the android"): speaker protocol
`hello.stt = "device"` + `utterance` message + `transcript.say` + `config.features/language` (ARCHITECTURE §3.4);
the phone app 0.3 recognises and speaks on the device. 5 new tests (utterance turn without Whisper, empty/busy
utterances, follow-up waiting for the phone, ask_speaker, audio fallback). 258 tests pass.
0.15.0 (2026-11-06, owner: "in the scheduled tasks section ... calls ... only if task asks for it and global rules.
can you do the same for telegram messages so an scheduled task can send messages to me on telegram"): per-task
*Telegram messages about a run* (agent's rules / only if the task asks / always send the result), split from
*Calls about a run*. 3 new tests. 250 tests pass.
0.14.1 (2026-11-04, owner: "scheduled task compatibility gave this error the machine did not answer an SSH command
in time"): cause was a 4-hourly suspend-mode Proxmox backup freezing the agent host (see gotchas). 2 new tests (a 75 s
freeze with hung polls, a dropped connection and a hung look-again; keepalive >= 150 s); the freeze test fails on
0.14.0. 247 tests pass.
0.14 shared memory (owner: "an shared memory tab ... agent to agent messages ... so they dont crash into each
others work ... project notes ... folders ... repos ... servers/<physical server>/<lxc/vm>/<service> ... agents
should be able to create their own folders"): 20 tests (paths, versions/conflicts, revisions cap, trash + purge,
folder moves/deletes, search, limits, messages/read state/replies, status, MCP scopes and instructions, two
agents coordinating over MCP, the API with login/CSRF). Browser (Playwright, local instance): two MCP tokens with
the scope turned on from the MCP access page, messages + status + reply from the page, notes tree, edit, stale
version refused, history restore, delete + trash restore, search; at 360 px (phone app WebView) no horizontal
overflow. Not yet used by the real Claude Code / Hermes installs.
0.13.6 (2026-11-01, bug hunt): SIP packets whose Via or CSeq does not parse are dropped instead of raising in the UDP
callback; an inbound speaker call cancels its wait on the speaker's connection when ringing ends.

0.13.4 Hermes context (owner: "/clear and advising the agent to clear the context in scheduled tasks only work
for claude code ... add that support to hermes too"): unit tests with fake SSH for the titled `/new`, status-bar
parsing, the reminder on a Hermes task session and "New conversation". The Hermes commands, title resolution and
status-bar format were checked in the Hermes 0.22.4 source and a live pane on CT 123 (read-only); not yet typed
into a real Hermes session.
0.13 messaging (owner: "a new messaging tab where I can send/receive messages from the agent ... telegram bots ...
/session to switch tmux session ... write at the bottom which tmux session the message came from"): tests with a
fake Telegram (httpx MockTransport) for pairing, lockout, strangers, /session, buttons, footers, long answers,
the token never in logs, `send_message` and the API. Not yet run against the real Telegram API or in prod.
0.12 tmux page: 31 unit tests (parsers, command builders, key/name validation, the machine runtime with a
fake SSH layer, and the API with its CSRF/auth paths) plus a local instance against this host's real tmux,
driven in a browser: the session list with agent detection, opening a pane, typing a command through the
page and reading its output back with its colours, Ctrl-C, scrollback, creating a session and closing it (the
agent session offered no Kill). Not yet exercised in production against a real Claude Code session on CT 105;
the panes it was checked on were Hermes sessions (209 to 426 columns wide, with colours and status bars).

0.12.2 assistant-sheet presence (owner: "add a feature to telerouter that lets the agent know if the user
closed the voice assistant menu in the mobile app so the agent can know if it needs to call the user"): a
device may send `{"type":"assistant","open":bool}` and the state is stored on its `Client` (`assistant_open`,
`assistant_changed`), so `list_speakers` answers `assistant_open` (true only while the device is connected, null when it last said
open but is gone, so nobody answers into a dead speaker) / `assistant_changed_at` / `device_last_seen_at`, and
`connect_call` on a speaker that is offline *because the sheet was closed* says so
("...voice assistant was closed 2 min ago) - call the person with phone_message instead"). The agent still
decides; telerouter only reports. Sender side: the Android app (telerouter-android 0.2.2) sends it when its
assistant sheet opens and closes. Tests: the ws message lands on the config, `list_speakers` reports open /
closed / never-said, and the offline hint appears only for a closed sheet. A device that never sends the frame
keeps `assistant_open: null`, so old clients are unaffected.

Verified: 0.11.2 — an agent session restarted while its host's Hermes gateway keeps running no longer gets
401 on every MCP call (the token is reused from `<dir>/mcp-token`; the unit test covers the reuse and the
re-issue when the host copy is gone). Verified: speaker turn end to end with real Whisper/Piper/openWakeWord (WAV-driven client); agent
plumbing over SSH/tmux/hooks/reverse-tunnel MCP with the fake agent; outbound and inbound calls through
Asterisk; wa2sip (simulated WhatsApp) both directions. In production (FreePBX 17, real Claude Code with
Sonnet 5.5): "Hey Jarvis, call the echo test" -> connect_call -> *43 bridged to a speaker; an inbound call
through the PBX talking to the agent; phone_message with a transcribed two-way reply; voice connection to a
foreign tmux Claude session; Home Assistant lights via Jarvis's HA MCP server; the Raqqa speaker LXC (ALSA
backend) in daily use; wa2sip/cam2sip linked and synced (no real WhatsApp contact or camera was called).
0.6 virtual speakers: CastOutput against the real Mi Smart Speaker Lite (muted: launch, LOAD, FINISHED
timing, flush, receiver stop), the rest with a fake Cast device in tests and the UI with Playwright.
Not yet heard on the real speaker: audible quality/latency of answers through Cast.
0.8 scheduled tasks: scheduler logic with fake agents/machines in tests, the UI with Playwright, and the
session side by hand against a real Claude Code 2.1.303 (scheduled-task header, transcript reply,
context size from the transcript, the reminder answered with TELEROUTER_CLEAR, /clear, the next run in the
new conversation). Not yet run end to end in prod through the scheduler.
0.10 (phone dashboard + SSO): tests for the OIDC flow (fake provider: happy path, login CSRF, replay, foreign
tokens, not allowed, password-protected settings), text-only phones and the token header. End to end on an
emulator with the app: Caddy + a fake Authentik outpost (forward auth) + a fake OpenID provider in front of a local
telerouter: proxy login and telerouter login in the WebView, the phone adding itself, voice through the proxy,
silent renewal of an expired proxy cookie, SSO in the WebView, sign-out. Not yet against the real Authentik.
Not verified: macOS client (code paths are cross-platform, untested on a Mac); echo cancellation on real
hardware; quiet hours with real desk sensors (off in prod until the user enables them under Voice & calls ->
Quiet hours). Hermes WAS run against a real install on 2026-10-21 (Hermes 0.22.4, our own CT 123): the CLI
moved `--create-if-missing` under the `chat` subcommand, which the old driver did not handle, so
`start.sh` now probes which form the installed CLI takes (and reports a launch that dies at once).
Open idea (not confirmed by the user, don't build unasked): a distinct listening blip / announcement while a
speaker is routed to a tmux session.
- **Android app showed the old UI after a release (0.13.0)**: `/static/*` had no Cache-Control, so the app's WebView
  heuristically cached `app.js` (Last-Modified) for days. Static files now send `no-cache` (revalidate via ETag).
- **`/session new` asked "which machine?" and the answer went to the agent (0.13.2)**: the question had no state. Now the
  chat remembers the pending (name, folder) in `Messaging._pending_new`; the next message that names a machine (or an
  `n:<machine id>` button) completes it, any other message cancels it and is handled normally.
