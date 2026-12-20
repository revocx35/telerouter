"""Short-lived native turn events. No provider arguments in history or logs."""
import asyncio
import hmac
import re
import secrets
import time


def trusted(conn):
    return (conn.client.enabled and conn.client.agent_approvals and
            (conn.display or getattr(conn, "agent_events", False)))


def safe_action(action):
    # Never offer a blind/truncated approval. Decline sensitive and ambiguous input.
    return (0 < len(action) <= 200 and action.isprintable() and
            not re.search(r"(?i)password|secret|token|bearer|api[_-]?key|authorization|"
                          r"trm_|sk-|[A-Za-z0-9_+/=-]{40,}|https?://\S+[@?]", action))


class Events:
    def __init__(self, engine):
        self.engine = engine
        self.active = {}
        self.pending = {}
        self.lock = asyncio.Lock()

    async def publish(self, msg):
        recipients = [c for c in list(self.engine.clients.values()) if trusted(c)]
        if recipients:
            await asyncio.gather(*(asyncio.wait_for(c.send_json(msg), 2) for c in recipients),
                                 return_exceptions=True)

    async def replay(self, conn):
        if not trusted(conn):
            return
        for msg in list(self.active.values()):
            await conn.send_json(msg)
        for msg, deadline, future in list(self.pending.values()):
            left = int(deadline - time.monotonic())
            if left > 0 and not future.done() and trusted(conn):
                await conn.send_json(dict(msg, expires_in=left))

    async def activity(self, uid, label, text):
        msg = dict(type="activity", id=uid, label=label[:64], text=text, done=not text)
        if not text:
            self.active.pop(uid, None)
        elif self.active.get(uid) == msg:
            return
        else:
            self.active[uid] = msg
        await self.publish(msg)

    async def approve(self, label, action):
        if not safe_action(action):
            return False
        async with self.lock:
            aid = secrets.token_hex(8)
            msg = dict(type="approval", kind="agent", id=aid, token=secrets.token_urlsafe(24),
                       question=f"{label[:60]} · Allow once? {action}", expires_in=90)
            future = asyncio.get_running_loop().create_future()
            self.pending[aid] = (msg, time.monotonic() + 90, future)
            try:
                await self.publish(msg)
                return await asyncio.wait_for(future, 90)
            except TimeoutError:
                return False
            finally:
                self.pending.pop(aid, None)
                await self.publish(dict(type="approval_done", id=aid))

    def answer(self, conn, obj):
        if not trusted(conn) or self.engine.clients.get(conn.id) is not conn:
            return False
        entry = self.pending.get(str(obj.get("id")))
        if not entry or obj.get("answer") not in ("yes", "no"):
            return False
        msg, deadline, future = entry
        if future.done() or deadline <= time.monotonic() or not hmac.compare_digest(
                msg["token"].encode(), str(obj.get("token")).encode()):
            return False
        future.set_result(obj["answer"] == "yes")
        return True
