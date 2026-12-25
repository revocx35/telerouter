"""Runs on the agent's host, not in telerouter: follows which T3 Code threads are working there and prints them when
that changes. Standard library only, Python 3.6+; t3threads.py sends this file's text to `python3 -I -c`.

stdout: one JSON line per change, [[thread id, title, state], ...], oldest first. The first line comes at once.
stdin:  nothing is read from it; its end (telerouter closed the connection) ends this process.

T3 Code's database is only ever opened read-only, for one short read at a time. Only thread ids, titles and the states
below leave the host: never a prompt, a reply or a tool's input.
"""
import json
import os
import select
import sqlite3
import sys

EVERY_S = 2
ABSENT_S = 30              # no T3 Code on this host (yet)
MAX_THREADS = 30
T = "orchestration_v2_projection_"
ASKING = ("user_input_request", "secret_request")


def alive(folder):
    """False when T3 Code left its runtime file but its process is gone: "running" rows are then leftovers."""
    try:
        with open(os.path.join(folder, "server-runtime.json"), encoding="utf-8") as f:
            pid = json.load(f)["pid"]
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return True


def threads(path):
    db = sqlite3.connect("file:" + path.replace("%", "%25").replace("?", "%3f").replace("#", "%23") + "?mode=ro",
                         uri=True, timeout=1)
    try:
        rows = db.execute(
            "SELECT t.thread_id, t.title, r.status, r.run_id, t.payload_json FROM " + T + "runs r JOIN " + T +
            "threads t ON t.thread_id = r.thread_id WHERE r.status IN ('preparing', 'starting', 'running', 'waiting')"
            " AND t.deleted_at IS NULL ORDER BY r.requested_at").fetchall()
        out, seen = [], set()
        for tid, title, status, run, payload in rows:
            if tid in seen:
                continue
            seen.add(tid)
            try:
                if json.loads(payload)["lineage"]["relationshipToParent"] == "subagent":
                    continue                       # part of its parent thread, which is listed itself
            except (ValueError, KeyError, TypeError):
                pass
            asked = {k for (k,) in db.execute(
                "SELECT kind FROM " + T + "runtime_requests WHERE thread_id=? AND status='pending'", (tid,))}
            items = {k for (k,) in db.execute(
                "SELECT DISTINCT type FROM " + T + "turn_items WHERE thread_id=? AND run_id=? AND status IN "
                "('pending', 'running', 'waiting')", (tid, run))}
            if "user_input" in asked or items.intersection(ASKING):
                state = "answer"
            elif asked:
                state = "approval"
            elif "compaction" in items:
                state = "compacting"
            else:
                state = "starting" if status in ("preparing", "starting") else "working"
            out.append([tid, title[:200], state])
        return out[:MAX_THREADS]
    finally:
        db.close()


def main():
    folder = os.path.join(os.environ.get("T3CODE_HOME") or os.path.expanduser("~/.t3"), "userdata")
    path = os.path.join(folder, "statev2.sqlite")
    last, failed = None, 0
    while True:
        there = os.path.exists(path)
        now = []
        if there and alive(folder):
            try:
                now, failed = threads(path), 0
            except sqlite3.Error:                  # busy, being migrated, or a version with other tables
                failed += 1
                now = last if last and failed < 5 else []
        if now != last:
            print(json.dumps(now), flush=True)
            last = now
        if select.select([sys.stdin], [], [], EVERY_S if there else ABSENT_S)[0] and not os.read(0, 4096):
            return


if __name__ == "__main__":
    main()
