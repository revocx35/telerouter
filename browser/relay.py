"""telerouter-browser: keeps Xvfb + one headful Chromium running and relays Chrome DevTools Protocol to telerouter.

Chromium's DevTools port has no authentication, so it stays on the container's loopback (127.0.0.1:9222). This relay
listens on :9230 and accepts a WebSocket on /cdp only with `Authorization: Bearer <token>`; the token is made on the
first start (256 bit) in /data/shared/token (0600) and read by telerouter from its read-only mount of /data/shared.
GET /healthz answers 200 while Chromium's DevTools endpoint answers.
"""

from __future__ import annotations

import asyncio
import hmac
import http
import json
import logging
import os
import re
import secrets
import signal
import urllib.request
from pathlib import Path

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

DATA = Path(os.environ.get("DATA_DIR", "/data"))
PROFILE = DATA / "profile"
SHARED = DATA / "shared"
DISPLAY = ":99"
CDP_PORT = 9222
LISTEN = int(os.environ.get("RELAY_PORT", "9230"))
MAX_CLIENTS = 4
MAX_MSG = 64 * 1024 * 1024
log = logging.getLogger("telerouter-browser")


def screen() -> tuple[int, int]:
    m = re.fullmatch(r"(\d{3,4})x(\d{3,4})", os.environ.get("SCREEN", "1280x800"))
    if not m:
        raise SystemExit("SCREEN must look like 1280x800")
    return int(m[1]), int(m[2])


def token() -> str:
    os.umask(0o077)
    SHARED.mkdir(parents=True, exist_ok=True)
    f = SHARED / "token"
    if not f.exists() or len(f.read_text().strip()) < 32:
        tmp = SHARED / "token.tmp"
        tmp.write_text(secrets.token_hex(32))
        tmp.replace(f)
        log.info("made a new relay token")
    os.chmod(f, 0o600)
    return f.read_text().strip()


RUNNING: dict[str, asyncio.subprocess.Process] = {}


async def supervise(name: str, argv, env: dict, ready=None) -> None:
    """Runs a process forever, restarting it (with a growing pause) when it exits. `argv` may be a function (called
    before every start)."""
    pause = 1.0
    while True:
        if ready is not None:
            await ready()
        proc = await asyncio.create_subprocess_exec(*(argv() if callable(argv) else argv), env=env, stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.DEVNULL,
                                                    stderr=asyncio.subprocess.DEVNULL)
        RUNNING[name] = proc
        log.info("%s started (pid %s)", name, proc.pid)
        started = asyncio.get_running_loop().time()
        code = await proc.wait()
        if asyncio.get_running_loop().time() - started > 60:
            pause = 1.0
        log.warning("%s exited (%s); restarting in %.0f s", name, code, pause)
        await asyncio.sleep(pause)
        pause = min(pause * 2, 60)


def chromium_argv(w: int, h: int) -> list[str]:
    for lock in ("SingletonLock", "SingletonSocket", "SingletonCookie"):    # left by a crash / a new container
        try:
            (PROFILE / lock).unlink()
        except FileNotFoundError:
            pass
    args = ["chromium", f"--user-data-dir={PROFILE}", "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={CDP_PORT}", "--remote-allow-origins=http://127.0.0.1",
            "--no-first-run", "--no-default-browser-check", "--password-store=basic", "--lang=en-US",
            "--disable-features=Translate,MediaRouter,DialMediaRouteProvider", "--disable-component-update",
            "--noerrdialogs", "--hide-crash-restore-bubble", "--disable-session-crashed-bubble",
            "--force-device-scale-factor=1", "--ignore-gpu-blocklist",
            "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows", "--window-position=0,0", f"--window-size={w},{h}",
            "--start-maximized", "--restore-last-session"]
    if os.environ.get("CHROMIUM_NO_SANDBOX") == "1":
        log.warning("CHROMIUM_NO_SANDBOX=1: Chromium's sandbox is OFF (fix the seccomp profile instead)")
        args.append("--no-sandbox")
    return args                  # no start URL: the restored tab is the only one (telerouter drives a single tab)


def browser_ws() -> str:
    with urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=3) as r:
        return json.loads(r.read())["webSocketDebuggerUrl"]


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    w, h = screen()
    secret = token()
    for d in (PROFILE, DATA / "home"):
        d.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TZ")}
    env.update({"DISPLAY": DISPLAY, "HOME": str(DATA / "home")})

    async def x_ready():
        for _ in range(100):
            if Path(f"/tmp/.X11-unix/X{DISPLAY[1:]}").exists():
                return
            await asyncio.sleep(0.1)

    tasks = [asyncio.create_task(supervise("Xvfb", ["Xvfb", DISPLAY, "-screen", "0", f"{w}x{h}x24",
                                            "-nolisten", "tcp"], env)),
             asyncio.create_task(supervise("chromium", lambda: chromium_argv(w, h), env, x_ready))]
    clients = 0

    def authorized(request) -> bool:
        got = request.headers.get("Authorization", "")
        return hmac.compare_digest(got.encode(), f"Bearer {secret}".encode())

    async def process_request(conn, request):
        if request.path == "/healthz":
            try:
                await asyncio.to_thread(browser_ws)
            except Exception:
                return conn.respond(http.HTTPStatus.SERVICE_UNAVAILABLE, "chromium is not up\n")
            return conn.respond(http.HTTPStatus.OK, "ok\n")
        if request.path != "/cdp":
            return conn.respond(http.HTTPStatus.NOT_FOUND, "not found\n")
        if not authorized(request):
            await asyncio.sleep(1)                      # slows guessing down; the token has 256 bits anyway
            return conn.respond(http.HTTPStatus.UNAUTHORIZED, "unauthorized\n")
        if clients >= MAX_CLIENTS:
            return conn.respond(http.HTTPStatus.SERVICE_UNAVAILABLE, "too many connections\n")
        return None

    async def relay(client):
        nonlocal clients
        clients += 1
        try:
            try:
                url = await asyncio.to_thread(browser_ws)
            except Exception:
                await client.close(1013, "chromium is not up")
                return
            async with connect(url, max_size=MAX_MSG, open_timeout=10, ping_interval=None) as up:
                async def pipe(a, b):
                    try:
                        async for msg in a:
                            await b.send(msg)
                    except ConnectionClosed:
                        pass
                    finally:
                        await b.close()
                await asyncio.gather(pipe(client, up), pipe(up, client))
        except (OSError, ConnectionClosed) as e:
            log.info("relay ended: %s", type(e).__name__)
        finally:
            clients -= 1

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for s in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(s, stop.set)
    async with serve(relay, "0.0.0.0", LISTEN, process_request=process_request, max_size=MAX_MSG,
                     ping_interval=30, server_header=None):
        log.info("relay on :%d (screen %dx%d)", LISTEN, w, h)
        await stop.wait()
    # Shut Chromium down cleanly before the container stops: Google rotates its sign-in cookies often, and a killed
    # Chromium loses the newest ones (unflushed), which ends the Google session ("choose an account" after a restart).
    for t in tasks:
        t.cancel()
    await shutdown()


async def shutdown() -> None:
    for name in ("chromium", "Xvfb"):
        proc = RUNNING.get(name)
        if proc is None or proc.returncode is not None:
            continue
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), 20)
            log.info("%s stopped cleanly", name)
        except TimeoutError:
            proc.kill()
            log.warning("%s did not stop in 20 s; killed", name)


if __name__ == "__main__":
    asyncio.run(main())
