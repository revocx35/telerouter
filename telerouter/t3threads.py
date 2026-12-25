"""T3 Code threads on smart screens (0.47): the threads that are working now, in the same activity pill as
telerouter's own agents.

t3_watch.py runs on each machine over the SSH connection that is already there, but only while a connected screen has
"T3 Code threads" on (`Screen.t3_threads`). Only displays get them: a phone keeps its assistant sheet open while there
is activity, and T3 Code threads can work for hours.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING

import asyncssh

from .agents.runtime import _paths
from .agents.ssh import q
from .screens import screen_for

if TYPE_CHECKING:
    from .engine import Engine

log = logging.getLogger("telerouter.t3threads")

TICK_S = 5
RETRY_S = 10
RETRY_BAD_S = 60             # it never answered: no python3 there, or it cannot start
MAX_THREADS = 30
WATCHER = Path(__file__).with_name("t3_watch.py").read_text()
STATES = {"working": "Working", "starting": "Starting", "compacting": "Compacting context",
          "approval": "Waiting for approval", "answer": "Waiting for your answer"}


def parse(host: str, line: str) -> dict[str, dict] | None:
    """One line of the watcher -> {id: activity message}. It comes from another host, so it is checked."""
    try:
        rows = json.loads(line)
    except ValueError:
        return None
    if not isinstance(rows, list):
        return None
    out = {}
    for r in rows[:MAX_THREADS]:
        if not (isinstance(r, list) and len(r) == 3 and all(isinstance(x, str) for x in r)) or r[2] not in STATES:
            continue
        uid = "t3-" + hashlib.sha256(f"{host}\n{r[0]}".encode()).hexdigest()[:24]
        title = " ".join("".join(c if c.isprintable() else " " for c in r[1]).split()) or "Untitled thread"
        label = "T3 · " + (title if len(title) <= 59 else title[:58] + "…")
        out[uid] = {"type": "activity", "kind": "t3", "id": uid, "label": label, "text": STATES[r[2]], "done": False}
    return out


class T3Threads:
    def __init__(self, engine: "Engine"):
        self.engine = engine
        self.hosts: dict[str, dict[str, dict]] = {}          # host -> {id: message}
        self._watch: dict[str, asyncio.Task] = {}
        self._sent: dict[str, tuple] = {}                    # device -> (its connection, {id: message})
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()

    def soon(self) -> None:
        """A screen connected or was saved."""
        self._wake.set()

    def _screens(self) -> dict:
        cfg = self.engine.store.config
        return {cid: c for cid, c in list(self.engine.clients.items())
                if getattr(c, "display", False) and screen_for(cfg, cid).t3_threads}

    async def loop(self) -> None:
        try:
            while True:
                try:
                    await self.tick()
                except Exception:
                    log.exception("T3 Code threads: update failed")
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), TICK_S)
                self._wake.clear()
        finally:
            for t in self._watch.values():
                t.cancel()

    async def tick(self) -> None:
        want = set(self.engine.usage.hosts()) if self._screens() else set()
        for host in set(self._watch) - want:
            self._watch.pop(host).cancel()
            self.hosts.pop(host, None)
        for host in want - set(self._watch):
            self._watch[host] = asyncio.create_task(self._follow(host))
        await self.sync()

    async def _follow(self, host: str) -> None:
        while True:
            conn = (self.engine.usage.hosts().get(host) or {}).get("conn")
            answered = False
            if conn is not None and not conn.is_closed():
                try:
                    async with conn.create_process(f"{_paths()}; exec python3 -I -c {q(WATCHER)}",
                                                   stderr=asyncssh.DEVNULL) as proc:
                        async for line in proc.stdout:
                            got = parse(host, line)
                            if got is None:
                                break
                            answered = True
                            if got != self.hosts.get(host):
                                self.hosts[host] = got
                                await self.sync()
                        proc.close()
                except (OSError, asyncssh.Error, ValueError) as e:
                    log.debug("T3 Code threads: %s", type(e).__name__)
                if self.hosts.pop(host, None):
                    await self.sync()
                await asyncio.sleep(RETRY_S if answered else RETRY_BAD_S)
            else:
                await asyncio.sleep(RETRY_S)

    async def sync(self) -> None:
        """Send every screen what changed since what it was sent last."""
        async with self._lock:
            now = {uid: m for h in list(self.hosts.values()) for uid, m in h.items()}
            shown = self._screens()
            for cid, conn in list(self.engine.clients.items()):
                was = self._sent.get(cid)
                had = was[1] if was and was[0] is conn else {}      # a new connection starts out empty
                want = now if cid in shown else {}
                if had == want:
                    continue
                msgs = [{"type": "activity", "kind": "t3", "id": uid, "done": True} for uid in had if uid not in want]
                msgs += [m for uid, m in want.items() if had.get(uid) != m]
                self._sent[cid] = (conn, dict(want))
                try:
                    async with asyncio.timeout(5):
                        for m in msgs:
                            await conn.send_json(m)
                except Exception as e:                       # it is going away; the next connection starts over
                    log.debug("T3 Code threads: screen %s: %s", cid, type(e).__name__)
                    self._sent.pop(cid, None)
            for cid in set(self._sent) - set(self.engine.clients):
                del self._sent[cid]
