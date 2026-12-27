"""Runs on the agent's host, not in telerouter: reads Claude Code's, Codex's and Antigravity's own session files and
prints the token counts in them. Standard library only, Python 3.6+; usage.py sends this file's text to `python3 -I -c`.

stdin:  {"since": ms, "files": {path: [size, mtime_ms, offset]}, "max": records, "seconds": time budget}
stdout: one JSON line per changed file {"f", "p", "s", "m", "o", "r": [record...]}, then {"done": true, "more": bool}
record: [key, ts_ms, model, session, input, cache_read, cache_write, cache_write_1h, output, reasoning,
         reported_cost|null, speed]

Only token counts, model names, ids and times leave the host: never a prompt, a reply or a file's contents.
The Claude and Codex rules follow T3 Code's readers (MIT, (c) 2026 T3 Tools Inc., see THIRD_PARTY.md).
"""
import calendar
import json
import os
import re
import sys
import time

FIELDS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens",
          "reasoning_output_tokens", "total_tokens")
FORK_GAP_MS = 1000
CODEX_MARKS = (b'"token_count"', b'"token_usage_record"', b'"turn_context"', b'"thread_settings_applied"',
               b'"session_meta"')
TIME_RE = re.compile(r"^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)$")


def stamp(v):
    m = TIME_RE.match(v) if isinstance(v, str) else None
    if not m:
        return None
    try:
        t = calendar.timegm(tuple(int(x) for x in m.groups()[:6]) + (0, 0, 0)) * 1000
    except (ValueError, OverflowError):
        return None
    if m.group(7):
        t += int((m.group(7) + "000")[:3])
    z = m.group(8)
    if z != "Z":
        off = (int(z[1:3]) * 60 + int(z[-2:])) * 60000
        t += -off if z[0] == "+" else off
    return t


def count(v):
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e15 else 0


def obj(v):
    return v if isinstance(v, dict) else {}


def text(v):
    return v if isinstance(v, str) else ""


# -- Claude Code --------------------------------------------------------------------------------------------
def claude_totals(u):
    out = count(u.get("output_tokens"))
    return [count(u.get("input_tokens")), count(u.get("cache_read_input_tokens")),
            count(u.get("cache_creation_input_tokens")),
            count(obj(u.get("cache_creation")).get("ephemeral_1h_input_tokens")), out,
            min(out, count(obj(u.get("output_tokens_details")).get("thinking_tokens")))]


def claude_line(o):
    """A message is written once per content block with the same id; the server keeps the largest count of each."""
    msg = obj(o.get("message"))
    u = msg.get("usage")
    ts = stamp(o.get("timestamp"))
    model = text(msg.get("model"))
    if o.get("type") != "assistant" or not isinstance(u, dict) or ts is None or model in ("", "<synthetic>"):
        return []
    sid = text(o.get("sessionId"))
    mid, rid = text(msg.get("id")), text(o.get("requestId"))
    key = mid + ":" + rid if mid or rid else "%s:%s:%s" % (sid, ts, json.dumps(claude_totals(u)))
    cost = o.get("costUSD")
    cost = cost if isinstance(cost, (int, float)) and not isinstance(cost, bool) and 0 <= cost < 1e9 else None
    speed = "fast" if u.get("speed") == "fast" else "standard"
    out = [[key, ts, model, sid] + claude_totals(u) + [cost, speed]]
    its = u.get("iterations")
    for i, it in enumerate(its if isinstance(its, list) else []):     # the advisor runs on another model
        it = obj(it)
        m = text(it.get("model"))
        if it.get("type") == "advisor_message" and m not in ("", "<synthetic>"):
            out.append(["%s:advisor:%d" % (key, i), ts, m, sid] + claude_totals(it) + [None, speed])
    return out


# -- Codex --------------------------------------------------------------------------------------------------
def codex_usage(v):
    if not isinstance(v, dict):
        return None
    i, o = v.get("input_tokens"), v.get("output_tokens")
    if not isinstance(i, int) or not isinstance(o, int):
        return None
    u = {"input_tokens": i, "output_tokens": o, "total_tokens": v.get("total_tokens", i + o)}
    for k in ("cached_input_tokens", "cache_write_input_tokens", "reasoning_output_tokens"):
        u[k] = v.get(k, 0)
    if any(isinstance(x, bool) or not isinstance(x, int) or x < 0 for x in u.values()):
        return None
    if (u["cached_input_tokens"] + u["cache_write_input_tokens"] > i or u["reasoning_output_tokens"] > o
            or u["total_tokens"] < i + o):
        return None
    return u


def plus(a, b, sign=1):
    return codex_usage(dict((k, (a or {}).get(k, 0) + sign * b[k]) for k in FIELDS))


class Codex:
    """One rollout file. Requests with an id are authoritative; older files only have cumulative counters, which
    repeat, rewind after a resume and are copied into forks, so each step is checked against the last total."""

    def __init__(self, name):
        self.sid, self.model, self.speed = "", "", "standard"
        self.name = name
        self.meta = self.ledger = self.fork = False
        self.anchor = 0
        self.total = self.total_at = self.last = self.start = None
        self.pending = []

    def record(self, u, ts, model=None, speed=None, rid=None):
        sid = self.sid or self.name
        key = rid or "%d:%d:%d:%d" % (ts, u["input_tokens"], u["cached_input_tokens"], u["output_tokens"])
        return [sid + ":" + key, ts, model or self.model, sid,
                u["input_tokens"] - u["cached_input_tokens"] - u["cache_write_input_tokens"],
                u["cached_input_tokens"], u["cache_write_input_tokens"], 0, u["output_tokens"],
                u["reasoning_output_tokens"], None, speed or self.speed]

    def dated(self, ts):
        self.total_at = max(self.total_at or ts, ts)

    def rebase(self, total, ts):
        self.total = total
        self.dated(ts)
        self.pending = []
        if total["input_tokens"] + total["output_tokens"] == 0:
            self.start = None

    def copied(self, ts):
        if not self.fork:
            return False
        if ts - self.anchor < FORK_GAP_MS:
            self.anchor = ts
            return True
        self.fork = False
        self.last = None
        return False

    def line(self, o):
        p = o.get("payload")
        if not isinstance(p, dict):
            return []
        kind, ts = o.get("type"), stamp(o.get("timestamp"))
        if kind == "session_meta":
            if not self.meta:
                self.meta = True
                self.sid = text(p.get("id")) or text(p.get("session_id"))
                spawn = obj(obj(obj(p.get("source")).get("subagent")).get("thread_spawn"))
                if ts is not None and (text(p.get("forked_from_id")) or text(spawn.get("parent_thread_id"))):
                    self.fork, self.anchor = True, ts
            return []
        if kind == "turn_context":
            self.ledger = False
            self.model = text(p.get("model")) or self.model
            return []
        if kind == "token_usage_record":
            return self.request(p, ts)
        if p.get("type") == "thread_settings_applied":
            tier = obj(p.get("thread_settings")).get("service_tier")
            self.speed = "fast" if tier in ("priority", "fast") else tier if tier == "ultrafast" else "standard"
            return []
        info = p.get("info")
        if p.get("type") != "token_count" or not isinstance(info, dict) or ts is None or not self.model:
            return []
        return self.snapshot(info, ts)

    def request(self, p, ts):
        u = codex_usage(p.get("usage"))
        if ts is None or u is None or not self.model or self.copied(ts):
            return []
        rid = text(p.get("response_id"))
        if not rid:
            self.ledger = False
            self.pending.append((u, ts, self.model, self.speed))
            return []
        self.ledger = True
        out = [self.record(*x) for x in self.pending]
        for x in self.pending:
            self.total = plus(self.total, x[0])
        self.pending = []
        self.total = plus(self.total, u)
        self.dated(ts)
        return out + [self.record(u, ts, rid=rid)]

    def snapshot(self, info, ts):
        last = codex_usage(info.get("last_token_usage"))
        raw = info.get("total_token_usage")
        total = codex_usage(raw)
        sig = None if last is None else tuple(last[k] for k in FIELDS)
        if self.copied(ts):                       # the parent's history: billed there, but it is our baseline
            if total is not None:
                self.rebase(total, ts)
            elif raw is None and last is not None and sig != self.last:
                self.total = plus(self.total, last)
                self.dated(ts)
            self.last = sig
            return []
        if self.ledger:
            if total is not None:
                self.rebase(total, ts)
            return []
        prev, prev_at, pending = self.total, self.total_at, self.pending
        if total is not None:
            self.rebase(total, ts)
        if last is None or (raw is not None and total is None):
            return []
        if last["input_tokens"] + last["output_tokens"] == 0:       # a context size, not a request
            self.last = None
            return []
        if total is not None and total == prev:
            return []
        if last["total_tokens"] != last["input_tokens"] + last["output_tokens"]:
            return []
        extra = []
        if total is not None:
            restarted = total == last
            start = (ts, sig)
            if restarted and start == self.start:                   # the same event again
                self.total, self.total_at = prev, prev_at
                return []
            lowered = prev is not None and any(total[k] < prev[k] for k in FIELDS)
            rewound = lowered and prev_at is not None and ts > prev_at
            if prev is None or rewound:
                fits = plus(total, last, -1) is not None
            else:
                fits = all(total[k] - prev[k] == last[k] for k in FIELDS)
            if not restarted and not fits:
                extra = self.unreported(prev, total, last, pending)
                if extra is None:
                    if prev_at is not None and (ts < prev_at or (
                            ts == prev_at and lowered and total["input_tokens"] + total["output_tokens"] > 0)):
                        self.total, self.pending = prev, pending     # an old snapshot written again
                    return []
            if restarted:
                self.start = start
        else:
            if sig == self.last:
                return []
            step = plus(prev, last)
            if step is None:
                return []
            self.total = step
            self.dated(ts)
        self.last = sig
        return [self.record(*x) for x in extra] + [self.record(last, ts)]

    @staticmethod
    def unreported(prev, total, last, pending):
        """Requests of an interrupted turn that no snapshot reported, if they explain the whole gap."""
        if prev is None or not pending or any(
                total[k] - prev[k] != sum(x[0][k] for x in pending) for k in FIELDS):
            return None
        rest = plus(pending[-1][0], last, -1)
        if rest is None:
            return None
        return [x for x in pending[:-1] + [(rest,) + pending[-1][1:]] if x[0]["input_tokens"] + x[0]["output_tokens"]]


# -- Antigravity --------------------------------------------------------------------------------------------
def antigravity_sid(path):
    parts = path.replace("\\", "/").split("/")
    for i in range(len(parts) - 2, -1, -1):
        if parts[i] == "brain" and i + 1 < len(parts):
            return parts[i + 1]
    return os.path.basename(os.path.dirname(path))


def antigravity_line(o, sid):
    if o.get("type") != "PLANNER_RESPONSE":
        return []
    ts = stamp(o.get("created_at"))
    model = text(o.get("model"))
    if ts is None or model in ("", "<synthetic>"):
        return []
    inp = count(o.get("input_tokens"))
    read = count(o.get("cache_read_tokens"))
    write = count(o.get("cache_write_tokens"))
    out = count(o.get("output_tokens"))
    if inp + read + write + out == 0:
        return []
    thinking = min(out, count(o.get("thinking_tokens")))
    step = o.get("step_index")
    if isinstance(step, int) and not isinstance(step, bool) and step >= 0:
        key = "%s:%d" % (sid, step)
    else:
        key = "%s:%d:%d:%d" % (sid, ts, inp, out)
    return [[key, ts, model, sid, inp, read, write, 0, out, thinking, None, "standard"]]


# -- files --------------------------------------------------------------------------------------------------
def read(path, kind, offset):
    """(records, offset after the last whole line). A line still being written is left for the next scan."""
    out = []
    codex = Codex(os.path.basename(path)) if kind == "codex" else None
    ag_sid = antigravity_sid(path) if kind == "antigravity" else ""
    with open(path, "rb") as f:
        f.seek(offset)
        for line in f:
            if not line.endswith(b"\n"):
                break
            offset += len(line)
            if codex:
                if not any(m in line for m in CODEX_MARKS):
                    continue
            elif kind == "antigravity":
                if b'"PLANNER_RESPONSE"' not in line:
                    continue
            elif b'"usage"' not in line:
                continue
            try:
                o = json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue
            if isinstance(o, dict):
                if codex:
                    out += codex.line(o)
                elif kind == "antigravity":
                    out += antigravity_line(o, ag_sid)
                else:
                    out += claude_line(o)
    return out, offset


def roots():
    home = os.path.expanduser("~")
    claude = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(home, ".claude")
    codex = os.environ.get("CODEX_HOME") or os.path.join(home, ".codex")
    t3 = os.environ.get("T3CODE_HOME") or os.path.join(home, ".t3")
    out = [("claude", os.path.join(claude, "projects")), ("codex", os.path.join(codex, "sessions")),
           ("codex", os.path.join(codex, "archived_sessions")),
           ("antigravity", os.path.join(home, ".gemini", "antigravity-cli", "brain")),
           ("antigravity", os.path.join(home, ".gemini", "antigravity", "brain"))]
    ag_t3 = os.path.join(t3, "userdata", "providers", "antigravity")
    try:
        for entry in sorted(os.listdir(ag_t3)):
            out.append(("antigravity", os.path.join(ag_t3, entry, "antigravity-acp", "brain")))
    except OSError:
        pass
    return out


def main():
    q = json.load(sys.stdin)
    since, known = q["since"], q["files"]
    left, deadline, more = q["max"], time.time() + q["seconds"], False
    for kind, root in roots():
        for folder, _dirs, names in os.walk(root):
            for name in names:
                if kind == "antigravity":
                    if name != "transcript.jsonl":
                        continue
                elif not name.endswith(".jsonl"):
                    continue
                path = os.path.join(folder, name)
                try:
                    st = os.stat(path)
                    size, mtime = st.st_size, int(st.st_mtime * 1000)
                    had = known.get(path)
                    if mtime < since or (had and had[0] == size and had[1] == mtime):
                        continue
                    if left <= 0 or time.time() > deadline:
                        more = True
                        continue
                    # Claude and Antigravity lines stand alone, so only new lines are read; Codex needs the whole file
                    start = had[2] if had and kind in ("claude", "antigravity") and had[2] <= size else 0
                    recs, end = read(path, kind, start)
                except OSError:
                    continue
                recs = [r for r in recs if r[1] >= since]
                left -= len(recs)
                print(json.dumps({"f": path, "p": kind, "s": size, "m": mtime, "o": end, "r": recs},
                                 separators=(",", ":")))
    print(json.dumps({"done": True, "more": more}))


if __name__ == "__main__":
    main()
