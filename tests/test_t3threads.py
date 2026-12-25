"""T3 Code threads on smart screens (0.47): the watcher on the host, what it may send, and who gets it."""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

from telerouter import t3_watch, t3threads
from telerouter.models import Screen
from telerouter.t3threads import T3Threads, parse

T = "orchestration_v2_projection_"


def database(folder):
    db = sqlite3.connect(str(folder / "statev2.sqlite"), isolation_level=None)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute(f"CREATE TABLE {T}threads (thread_id, title, deleted_at, payload_json)")
    db.execute(f"CREATE TABLE {T}runs (run_id, thread_id, status, requested_at)")
    db.execute(f"CREATE TABLE {T}runtime_requests (thread_id, kind, status)")
    db.execute(f"CREATE TABLE {T}turn_items (thread_id, run_id, type, status, payload_json)")
    return db


def thread(db, tid, status="running", parent=None, deleted=None):
    db.execute(f"INSERT INTO {T}threads VALUES (?,?,?,?)",
               (tid, "Title " + tid, deleted, json.dumps({"lineage": {"relationshipToParent": parent}})))
    db.execute(f"INSERT INTO {T}runs VALUES (?,?,?,?)", ("run-" + tid, tid, status, tid))


def test_which_threads_and_states(tmp_path):
    db = database(tmp_path)
    thread(db, "a")
    thread(db, "b", "completed")
    thread(db, "c", parent="subagent")
    thread(db, "d", deleted="2026")
    thread(db, "e", "starting")
    for tid in ("f", "g", "h", "i"):
        thread(db, tid)
    db.execute(f"INSERT INTO {T}runtime_requests VALUES ('f','command','pending'), ('g','user_input','pending'),"
               " ('a','command','resolved')")
    db.execute(f"INSERT INTO {T}turn_items VALUES ('h','run-h','compaction','running','private'),"
               " ('i','run-i','secret_request','waiting','private'), ('a','run-a','compaction','completed','private')")
    got = t3_watch.threads(str(tmp_path / "statev2.sqlite"))
    assert {t[0]: t[2] for t in got} == {"a": "working", "e": "starting", "f": "approval", "g": "answer",
                                         "h": "compacting", "i": "answer"}
    assert {t[2] for t in got} <= set(t3threads.STATES)
    assert "private" not in json.dumps(got)


def test_leftovers_of_a_stopped_t3_code(tmp_path):
    gone = subprocess.Popen(["true"])
    gone.wait()
    f = tmp_path / "server-runtime.json"
    assert t3_watch.alive(str(tmp_path))
    f.write_text(json.dumps({"pid": gone.pid}))
    assert not t3_watch.alive(str(tmp_path))
    f.write_text(json.dumps({"pid": os.getpid()}))
    assert t3_watch.alive(str(tmp_path))


async def test_watcher_process_prints_changes_and_ends_with_stdin(tmp_path):
    (tmp_path / "userdata").mkdir()
    db = database(tmp_path / "userdata")
    thread(db, "a")
    p = await asyncio.create_subprocess_exec(sys.executable, "-I", "-c", t3threads.WATCHER, stdin=asyncio.subprocess.PIPE,
                                             stdout=asyncio.subprocess.PIPE, env={"T3CODE_HOME": str(tmp_path)})
    try:
        async with asyncio.timeout(15):
            assert json.loads(await p.stdout.readline()) == [["a", "Title a", "working"]]
            db.execute(f"UPDATE {T}runs SET status='completed'")
            assert json.loads(await p.stdout.readline()) == []
            p.stdin.close()
            assert await p.wait() == 0
    finally:
        if p.returncode is None:
            p.kill()


def test_parse_checks_what_a_host_sends():
    out = list(parse("h", json.dumps([["1", "A\n\x1b[31m  b", "working"], ["2", "x" * 200, "answer"], ["3", "", "approval"],
                                      ["4", "t", "nonsense"], ["5", 6, "working"], "x"])).values())
    assert [m["label"] for m in out] == ["T3 · A [31m b", "T3 · " + "x" * 58 + "…", "T3 · Untitled thread"]
    assert all(len(m["label"]) <= 64 and len(m["id"]) <= 32 for m in out)
    assert out[1]["text"] == "Waiting for your answer"
    assert parse("h", "oops") is None and parse("h", "{}") is None
    assert len(parse("h", json.dumps([[str(i), "t", "working"] for i in range(99)]))) == t3threads.MAX_THREADS


class Device:
    def __init__(self, display=True):
        self.display, self.sent = display, []

    async def send_json(self, m):
        self.sent.append(m)


def setup(on=True):
    d, phone = Device(), Device(display=False)
    cfg = SimpleNamespace(screens=[Screen(client_id="d", t3_threads=on), Screen(client_id="p", t3_threads=True)])
    e = SimpleNamespace(clients={"d": d, "p": phone}, store=SimpleNamespace(config=cfg),
                        usage=SimpleNamespace(hosts=lambda: {}))
    return T3Threads(e), e, d, phone


async def test_only_changes_and_only_to_screens_that_want_them():
    t, e, d, phone = setup()
    t.hosts["h"] = parse("h", '[["1","One","working"],["2","Two","working"]]')
    await t.sync()
    await t.sync()
    assert [m["label"] for m in d.sent] == ["T3 · One", "T3 · Two"]
    d.sent.clear()
    t.hosts["h"] = parse("h", '[["2","Two","approval"]]')
    await t.sync()
    assert [(m["done"], m.get("text")) for m in d.sent] == [(True, None), (False, "Waiting for approval")]
    d2 = e.clients["d"] = Device()                       # it connected again: everything once more
    await t.sync()
    assert [m["label"] for m in d2.sent] == ["T3 · Two"]
    e.store.config.screens[0].t3_threads = False
    await t.sync()
    assert d2.sent[-1]["done"] and len(d2.sent) == 2
    assert not phone.sent and not Screen(client_id="x").t3_threads


async def test_watches_only_while_a_screen_shows_them_and_clears_on_a_lost_connection():
    t, e, d, _ = setup(on=False)
    lines, ended = asyncio.Queue(), []

    class Proc:
        async def __aenter__(self):
            return SimpleNamespace(stdout=self, close=lambda: None)

        async def __aexit__(self, *a):
            ended.append(1)

        def __aiter__(self):
            return self

        async def __anext__(self):
            line = await lines.get()
            if line is None:
                raise StopAsyncIteration
            return line

    conn = SimpleNamespace(is_closed=lambda: False, create_process=lambda *a, **k: Proc())
    e.usage.hosts = lambda: {"h": {"conn": conn}}
    await t.tick()
    assert not t._watch
    e.store.config.screens[0].t3_threads = True
    await t.tick()
    lines.put_nowait('[["1","One","working"]]\n')
    await asyncio.sleep(0.05)
    assert d.sent[-1]["label"] == "T3 · One"
    lines.put_nowait(None)                               # the SSH connection ended
    await asyncio.sleep(0.05)
    assert d.sent[-1]["done"] and ended
    task = t._watch["h"]
    e.store.config.screens[0].t3_threads = False
    await t.tick()
    await asyncio.sleep(0)
    assert not t._watch and task.cancelled()
