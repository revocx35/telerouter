"""Usage page (usage.py, usage_scan.py, usage_prices.py): reading session files, prices, windows, limits, the API."""

import asyncio
import datetime as dt
import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import ValidationError

from telerouter import usage, usage_prices, usage_scan
from telerouter.models import Machine, UsagePrice, UsagePrices
from telerouter.usage import (UsageDb, aggregate, antigravity_limits, claude_limits, codex_limits,
                              filter_antigravity_account, is_gemini_model, window)
from telerouter.usage_prices import Prices, compact, model_rate, own_rate, price

from .test_web import app, c, setup_admin  # noqa: F401

NOW = 1_797_000_000_000


def iso(ms):
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def claude(mid="m1", out=5, ts=NOW, **kw):
    return {"type": "assistant", "timestamp": iso(ts), "sessionId": "s1", "requestId": "r1", "message": {
        "id": mid, "model": "claude-x", "content": "SECRET REPLY", "usage": {
            "input_tokens": 10, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 20,
            "cache_creation": {"ephemeral_1h_input_tokens": 20}, "output_tokens": out, **kw}}}


def counts(i, o, cached=0):
    return {"input_tokens": i, "cached_input_tokens": cached, "output_tokens": o, "reasoning_output_tokens": 0,
            "total_tokens": i + o}


def codex(kind, ts=NOW, **payload):
    return {"type": kind, "timestamp": iso(ts), "payload": payload}


def snap(total, last, ts):
    return codex("event_msg", ts, type="token_count", info={"total_token_usage": total, "last_token_usage": last})


def replay(*lines):
    x = usage_scan.Codex("file.jsonl")
    return [r for o in lines for r in x.line(o)]


# -- the scanner ----------------------------------------------------------------------------------------------
def scan(home, files=None, most=1000, since=NOW - 86400_000):
    env = {"HOME": str(home), "PATH": os.environ["PATH"]}
    p = subprocess.run([sys.executable, "-I", "-c", usage.SCANNER], env=env, text=True, capture_output=True, check=True,
                       input=json.dumps({"since": since, "files": files or {}, "max": most, "seconds": 20}))
    assert "SECRET" not in p.stdout
    *got, end = [json.loads(x) for x in p.stdout.splitlines()]
    return got, end


def test_scan_reads_only_new_claude_lines_and_never_the_text(tmp_path):
    d = tmp_path / ".claude/projects/p"
    d.mkdir(parents=True)
    f = d / "a.jsonl"
    line = json.dumps(claude()) + "\n"
    f.write_text(json.dumps({"type": "user", "message": {"content": 'SECRET "usage"'}}) + "\n" + line + line[:40])
    os.utime(f, (NOW / 1000, NOW / 1000))
    (got,), end = scan(tmp_path)
    assert end == {"done": True, "more": False}
    assert got["r"] == [["m1:r1", NOW, "claude-x", "s1", 10, 100, 20, 20, 5, 0, None, "standard"]]
    known = {got["f"]: [got["s"], got["m"], got["o"]]}
    assert scan(tmp_path, known)[0] == []                                  # unchanged
    f.write_text(f.read_text() + line[40:] + json.dumps(claude("m2")) + "\n")
    os.utime(f, (NOW / 1000 + 5, NOW / 1000 + 5))
    assert [r[0] for r in scan(tmp_path, known)[0][0]["r"]] == ["m1:r1", "m2:r1"]   # from the unfinished line on


def test_scan_stops_at_the_batch_size_and_says_so(tmp_path):
    d = tmp_path / ".claude/projects/p"
    d.mkdir(parents=True)
    for n in "ab":
        (d / f"{n}.jsonl").write_text(json.dumps(claude(n)) + "\n")
    got, end = scan(tmp_path, most=1, since=0)
    assert len(got) == 1 and end["more"] is True


def test_claude_skips_synthetic_and_reads_fast_and_advisor():
    assert usage_scan.claude_line({"type": "assistant", "timestamp": iso(NOW), "message": {
        "model": "<synthetic>", "usage": {}}}) == []
    o = claude(speed="fast", iterations=[{"type": "advisor_message", "model": "claude-y", "output_tokens": 7}, "junk"])
    a, b = usage_scan.claude_line(o)
    assert a[-1] == "fast" and b[2] == "claude-y" and b[8] == 7 and b[0] != a[0]


def test_codex_requests_beat_snapshots():
    got = replay(codex("session_meta", id="S"), codex("turn_context", model="gpt-x"),
                 codex("token_usage_record", NOW, response_id="r1", usage=counts(100, 10, 60)),
                 snap(counts(100, 10, 60), counts(100, 10, 60), NOW + 1),
                 codex("token_usage_record", NOW + 2, response_id="r2", usage=counts(50, 5)))
    assert [(r[0], r[4], r[5], r[8]) for r in got] == [("S:r1", 40, 60, 10), ("S:r2", 50, 0, 5)]


def test_codex_snapshots_count_repeats_once_and_survive_a_rewind():
    a, b = counts(100, 10), counts(50, 5)
    got = replay(codex("session_meta", id="S"), codex("turn_context", model="gpt-x"),
                 snap(a, a, NOW), snap(a, a, NOW + 5), snap(counts(150, 15), b, NOW + 10),
                 snap(counts(150, 15), b, NOW + 12), snap(b, b, NOW + 9000))
    assert [r[4] for r in got] == [100, 50, 50]


def test_codex_fork_does_not_bill_the_parents_history_again():
    a, b = counts(100, 10), counts(30, 3)
    got = replay(codex("session_meta", NOW, id="F", forked_from_id="S"), codex("turn_context", NOW, model="gpt-x"),
                 snap(a, a, NOW + 10), snap(counts(130, 13), b, NOW + 60_000))
    assert [(r[0].split(":")[0], r[4]) for r in got] == [("F", 30)]


def ag_step(step=1, model="gemini-4-neon-medium", inp=100, read=50, out=20, ts=NOW, kind="PLANNER_RESPONSE"):
    return {"step_index": step, "type": kind, "created_at": iso(ts), "model": model,
            "input_tokens": inp, "cache_read_tokens": read, "output_tokens": out, "thinking": "SECRET THOUGHT"}


def test_scan_reads_antigravity_transcripts_and_skips_full_copies(tmp_path):
    cli = tmp_path / ".gemini/antigravity-cli/brain/conv-1/.system_generated/logs"
    cli.mkdir(parents=True)
    f1 = cli / "transcript.jsonl"
    f1.write_text(json.dumps(ag_step(0, kind="USER_INPUT")) + "\n"
                  + json.dumps(ag_step(1)) + "\n"
                  + json.dumps(ag_step(2, inp=0, read=0, out=0)) + "\n")
    (cli / "transcript_full.jsonl").write_text(json.dumps(ag_step(1)) + "\n")
    os.utime(f1, (NOW / 1000, NOW / 1000))

    acp = tmp_path / ".t3/userdata/providers/antigravity/prof1/antigravity-acp/brain/conv-2/.system_generated/logs"
    acp.mkdir(parents=True)
    f2 = acp / "transcript.jsonl"
    f2.write_text(json.dumps(ag_step(3, model="claude-opus-5-5-medium", inp=40, read=10, out=5)) + "\n")
    os.utime(f2, (NOW / 1000, NOW / 1000))

    got, end = scan(tmp_path)
    assert end == {"done": True, "more": False}
    assert len(got) == 2 and all(x["p"] == "antigravity" for x in got)
    by_sid = {x["r"][0][3]: x["r"] for x in got}
    assert by_sid["conv-1"] == [["conv-1:1", NOW, "gemini-4-neon-medium", "conv-1", 100, 50, 0, 0, 20, 0, None, "standard"]]
    assert by_sid["conv-2"] == [["conv-2:3", NOW, "claude-opus-5-5-medium", "conv-2", 40, 10, 0, 0, 5, 0, None, "standard"]]
    # incremental read picks up only appended lines
    known = {x["f"]: [x["s"], x["m"], x["o"]] for x in got}
    f1.write_text(f1.read_text() + json.dumps(ag_step(4, out=99)) + "\n")
    os.utime(f1, (NOW / 1000 + 5, NOW / 1000 + 5))
    got2, _ = scan(tmp_path, known)
    assert len(got2) == 1 and [r[0] for r in got2[0]["r"]] == ["conv-1:4"]


# -- storage --------------------------------------------------------------------------------------------------
def rec(key="k", ts=NOW, model="m", session="s", counts=(1, 2, 3, 0, 4, 0), cost=None, speed="standard"):
    return [key, ts, model, session, *counts, cost, speed]


def file(*records, p="claude", f="/x"):
    return {"f": f, "p": p, "s": 1, "m": NOW, "o": 1, "r": list(records)}


def test_db_counts_a_message_once_and_drops_bad_rows(tmp_path):
    db = UsageDb(tmp_path / "u.db")
    assert oct((tmp_path / "u.db").stat().st_mode & 0o777) == "0o600"
    db.add("h1", [file(rec(counts=(1, 2, 3, 0, 4, 0)))])
    db.add("h2", [file(rec(ts=NOW + 1, session="copy", counts=(1, 2, 3, 0, 9, 0)))])      # a resumed session's copy
    bad = [rec(key=""), rec(key=5), rec(counts=(-1, 0, 0, 0, 0, 0)), rec(counts=(True, 0, 0, 0, 0, 0)),
           rec(cost=float("inf")), rec(speed="warp"), rec(model="x" * 500), "nope", [1]]
    assert db.add("h1", [file(*bad), {"f": "/y"}, file(rec("z"), p="grok"), file(rec("z"), f=7)]) == 0
    (row,) = db.rows(0, NOW * 2)
    assert row[2] == NOW and row[4] == "s" and row[9] == 9
    db.scanned("h1", "host", NOW + 5)
    assert db.rows(0, NOW * 2) == [] and db.files("h1") == {}
    db.close()


def test_windows_follow_the_viewers_time_zone():
    ist = ZoneInfo("Europe/Istanbul")
    now = dt.datetime(2026, 12, 1, 22, 30, tzinfo=dt.timezone.utc).timestamp()             # already Dec 2 in Istanbul
    w = window(7, ist, now)
    assert w["periods"][0] == "2026-11-26" and w["periods"][-1] == "2026-12-02" and len(w["periods"]) == 7
    h = window(1, ist, now)
    assert len(h["periods"]) == 24 and h["until"] - h["since"] == 86400_000
    ms = int(now * 1000)
    rows = [("claude", "h", ms - 1000, "a", "s", 1, 0, 0, 0, 0, 0, None, "standard"),
            ("claude", "h", ms - 2 * 3600_000, "b", "s", 1, 0, 0, 0, 0, 0, None, "standard")]
    b, sessions = aggregate(rows, w, ist, lambda m: (None, False), {"b": "a"})
    assert {x["period"] for x in b} == {"2026-12-02", "2026-12-01"} and {x["model"] for x in b} == {"a"}
    assert sessions == [{"source": "h", "provider": "claude", "count": 1}] and sum(x["unpriced"] for x in b) == 2


# -- prices ---------------------------------------------------------------------------------------------------
ENTRY = {"litellm_provider": "anthropic", "input_cost_per_token": 1e-6, "output_cost_per_token": 5e-6,
         "cache_read_input_token_cost": 1e-7, "cache_creation_input_token_cost": 1.25e-6,
         "cache_creation_input_token_cost_above_1hr": 2e-6, "input_cost_per_token_above_200k_tokens": 2e-6,
         "output_cost_per_token_above_200k_tokens": 1e-5, "provider_specific_entry": {"fast": 6}}


def test_price_of_caches_long_context_and_fast_mode():
    r = model_rate(ENTRY)
    cost, parts, premium, savings = price(r, (1000, 10_000, 2000, 1000, 100))
    assert parts == pytest.approx([.001, .001, .00325, .0005]) and cost == pytest.approx(sum(parts))
    assert premium == 0 and savings == pytest.approx(.009)
    assert price(r, (300_000, 0, 0, 0, 0))[0] == pytest.approx(.6)
    fast = price(r, (1000, 0, 0, 0, 0), "fast")
    assert fast[0] == pytest.approx(.006) and fast[2] == pytest.approx(.005)
    assert price(r, (1000, 0, 0, 0, 0), reported=.5)[0] == pytest.approx(.5)
    assert price(None, (1, 0, 0, 0, 0)) is None and price(None, (1, 0, 0, 0, 0), reported=.2)[0] == .2
    own = own_rate(UsagePrice(input=2, output=4, cache_read=0))
    assert price(own, (10**6, 10**6, 10**6, 0, 10**6))[1] == pytest.approx([2, 0, 2, 4])


def test_antigravity_effort_prices(tmp_path):
    prices = Prices(tmp_path / "prices.json")
    for base, suffix in (("gemini-4-neon", "-medium"), ("gemini-4-hydrogen", "-tiered-high"),
                         ("gemini-helium", "-low"), ("claude-opus-5-5", "-high")):
        prices.table[base] = model_rate(ENTRY)
        assert prices.lookup(base + suffix) is prices.table[base]
        assert not prices.unlisted(base + suffix)
        prices.table[base + suffix] = model_rate(ENTRY)
        assert prices.lookup(base + suffix) is prices.table[base + suffix]
    assert prices.lookup("gemini-4-neon-preview-high") is None
    assert prices.lookup("gemini-4-neon-high-extra") is None


def test_price_table_keeps_only_the_supported_makers():
    t = compact({"claude-x": ENTRY, "openai/gpt-x": ENTRY | {"litellm_provider": "openai"},
                 "gemini/gemini-2.5-pro": ENTRY | {"litellm_provider": "gemini"},
                 "other": ENTRY | {"litellm_provider": "bedrock"}, "bad": 3, "free": {"litellm_provider": "openai"}})
    assert set(t) == {"claude-x", "gpt-x", "gemini-2.5-pro"}
    for junk in ([], {}, {"a": 1}):
        with pytest.raises(ValueError):
            compact(junk)


async def test_price_fetch_is_plain_bounded_and_not_repeated(tmp_path, monkeypatch):
    seen = []

    def answer(req):
        seen.append(req)
        return httpx.Response(200, json={"claude-x": ENTRY})
    p = Prices(tmp_path / "p.json", httpx.MockTransport(answer))
    assert await p.refresh(["my-model"]) and p.missing == {"my-model"}
    assert str(seen[0].url) == usage_prices.URL and seen[0].content == b"" and "my-model" not in str(seen[0].headers)
    p.tried_at = 0
    p.fetched_at -= 7200
    assert not await p.refresh(["my-model"])                               # known not to be in the table
    assert p.lookup("anthropic/Claude-X[1m]") and p.lookup("opus") is None
    again = Prices(tmp_path / "p.json", httpx.MockTransport(lambda r: httpx.Response(302, headers={"location": "http://x"})))
    assert again.lookup("claude-x")
    assert not await again.refresh(["new-one"])                            # fetched a moment ago
    again.tried_at = again.fetched_at = 0
    assert not await again.refresh([]) and again.error and again.lookup("claude-x")   # the old table stays
    monkeypatch.setattr(usage_prices, "MAX_BYTES", 10)
    p.tried_at = p.fetched_at = 0
    assert not await p.refresh([])


def test_own_prices_are_checked():
    UsagePrices(prices={"m": {"input": 1, "output": 2}}, aliases={"a": "b"})
    for bad in ({"prices": {"m": {"input": -1, "output": 1}}}, {"prices": {"m": {"input": float("nan"), "output": 1}}},
                {"prices": {" ": {"input": 1, "output": 1}}}, {"aliases": {"a": "b", "b": "c"}}, {"aliases": {"a": "a"}},
                {"prices": {"a": {"input": 1, "output": 1}}, "aliases": {"a": "b"}}):
        with pytest.raises(ValidationError):
            UsagePrices(**bad)


# -- limits ---------------------------------------------------------------------------------------------------
def test_claude_limits():
    a = claude_limits({"account": {"email": "a@b", "subscriptionType": "Claude Max"}}, {
        "rate_limits": {"five_hour": {"utilization": 7, "resets_at": "2026-12-23T12:00:00+00:00"},
                        "seven_day": {"utilization": 140, "resets_at": "junk"},
                        "model_scoped": [{"display_name": "Opus", "utilization": 3}, None],
                        "extra_usage": {"is_enabled": True, "monthly_limit": 200, "used_credits": 50}}})
    assert a["plan"] == "Max" and [(w["id"], w["used"]) for w in a["windows"]] == [
        ("five_hour", 7), ("seven_day", 100), ("scoped:Opus", 3), ("monthly_spend", 25)]
    assert a["windows"][0]["resets_at"] == 1798027200000 and a["windows"][1]["resets_at"] is None
    assert claude_limits({}, {"rate_limits_available": False})["error"]
    assert claude_limits({"account": 3}, {"rate_limits": []})["error"]


def test_codex_limits():
    a = codex_limits({"account": {"email": "a@b", "planType": "plus"}}, {
        "rateLimits": {"primary": {"usedPercent": 1, "windowDurationMins": 300, "resetsAt": 1798000000},
                       "secondary": {"usedPercent": 63, "windowDurationMins": 10080}},
        "rateLimitResetCredits": {"availableCount": 2, "credits": [{"status": "available", "expiresAt": 1798000000}]}})
    assert a["plan"] == "ChatGPT Plus" and [(w["kind"], w["used"]) for w in a["windows"]] == [("session", 1), ("weekly", 63)]
    assert a["credits"] == 2 and a["credits_expire"] == 1798000000000
    assert codex_limits({}, {"rateLimits": "x"})["error"]


AG_LIMITS_PAYLOAD = {
    "status": "SUCCESS",
    "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.96, "reset_time": "2027-01-03T14:06:37Z"},
            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.88, "reset_time": "2026-12-27T19:06:37Z"}]},
        {"name": "Claude and GPT models", "buckets": [
            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0},
            {"id": "3p-5h", "window": "5h", "remaining_fraction": 0.5}]}]}}}


def test_antigravity_limits_and_gemini_only_filter():
    a = antigravity_limits(AG_LIMITS_PAYLOAD)
    assert a["provider"] == "antigravity" and not a["error"]
    assert [(w["id"], w["label"], w["kind"], round(w["used"], 1), w["group"]) for w in a["windows"]] == [
        ("gemini-weekly", "Gemini Weekly", "weekly", 4.0, "gemini"),
        ("gemini-5h", "Gemini Session", "session", 12.0, "gemini"),
        ("3p-weekly", "Claude & GPT Weekly", "weekly", 0.0, "other"),
        ("3p-5h", "Claude & GPT Session", "session", 50.0, "other"),
    ]
    gem = filter_antigravity_account(a, True)
    assert [(w["id"], w["label"]) for w in gem["windows"]] == [
        ("gemini-weekly", "Weekly"), ("gemini-5h", "Session")]
    assert filter_antigravity_account(a, False) is a
    assert antigravity_limits({"status": "ERROR"})["error"]
    assert antigravity_limits({"status": "SUCCESS", "command": {"data": {"groups": []}}})["error"]
    assert is_gemini_model("gemini-4-neon-medium") and is_gemini_model("google/Gemini-2.5-Pro")
    assert not is_gemini_model("claude-opus-5-5-medium") and not is_gemini_model("gpt-5")


def test_claude_reset_credits_come_from_t3_codes_cache(tmp_path):
    now = 1798000000.0
    ok = {"email": "A@b", "at": "2026-12-23T04:20:00.000Z", "count": 1, "ends": "2026-12-25T07:59:00.000Z"}
    assert usage.t3_credits(ok, "a@B", now) == {"credits": 1, "credits_expire": 1798185540000}
    assert usage.t3_credits(ok | {"ends": None}, "a@b", now) == {"credits": 1, "credits_expire": None}
    for bad in ({"email": "x@y"}, {"email": None}, {"count": 0}, {"count": True}, {"count": "1"}, {"at": None},
                {"at": "2026-12-20T00:00:00Z"}, {"ends": "2026-12-23T00:00:00Z"}):
        assert usage.t3_credits(ok | bad, "a@b", now) == {}
    assert usage.t3_credits(ok, "", now) == usage.t3_credits([], "a@b", now) == {}

    def run():
        out = subprocess.run([sys.executable, "-I", "-c", usage.T3_CREDITS], capture_output=True, text=True,
                             env={"T3CODE_HOME": str(tmp_path)})
        return json.loads(out.stdout)
    assert run() == {}                                                     # T3 Code is not installed
    (tmp_path / "caches").mkdir()
    cache = tmp_path / "caches/claudeAgent.json"
    cache.write_text(json.dumps({"auth": {"email": "a@b", "workspaceId": "w"}, "usageLimits": {
        "checkedAt": "t", "resetCredits": {"availableCount": 1, "nextExpiresAt": "e", "nextCreditId": "id"}}}))
    assert run() == {"email": "a@b", "at": "t", "count": 1, "ends": "e"}
    for junk in ("[]", "{", '{"auth": 1, "usageLimits": {"resetCredits": []}}'):
        cache.write_text(junk)
        assert run() == {}


async def test_limits_stand_when_the_credits_cannot_be_read():
    class Broken:
        async def run(self, cmd, check):
            raise OSError("gone")
    assert await usage.Usage._claude_credits(Broken(), "a@b") == {}


# -- hosts and the scan task ----------------------------------------------------------------------------------
class Conn:
    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    def is_closed(self):
        return False

    async def run(self, cmd, input, check):
        self.asked.append(json.loads(input))
        out, status = self.answers.pop(0)
        return SimpleNamespace(stdout=out, exit_status=status)


def tracker(settings, tmp_path, conn, **machines):
    from telerouter.store import Store
    store = Store(settings.data_dir)
    store.config.usage.enabled = True
    store.config.machines = [Machine(name=n, host="192.0.2.1", username=u, tool="claude") for n, u in machines.items()]
    rts = {m.id: SimpleNamespace(conn=conn) for m in store.config.machines}
    e = SimpleNamespace(store=store, machine_rts=rts, _spawn=lambda x: asyncio.get_running_loop().create_task(x))
    u = usage.Usage(e)
    u.prices = Prices(tmp_path / "p.json", httpx.MockTransport(lambda r: httpx.Response(200, json={"m": ENTRY})))
    return u


async def test_scan_groups_a_host_goes_on_and_reports_failures(settings, tmp_path):
    ts = int(time.time() * 1000) - 60_000
    done = '{"done": true, "more": false}'
    conn = Conn((json.dumps(file(rec(ts=ts))) + '\n{"done": true, "more": true}', 0),
                (json.dumps(file(rec("k2", ts=ts), f="/y")) + "\n" + done, 0))
    u = tracker(settings, tmp_path, conn, one="root", two="root")
    assert [h["label"] for h in u.hosts().values()] == ["one · two"]
    u.refresh()
    await u._scan
    assert conn.asked[1]["files"] == {"/x": [1, NOW, 1]}                   # the second round skips the first's file
    s = await u.summary(7, "Not/AZone")
    assert s["window"]["timezone"] == "UTC" and sum(b["records"] for b in s["buckets"]) == 2 and s["buckets"][0]["cost"] > 0
    u.refresh(automatic=True)                                              # just scanned
    assert u._scan.done()
    for answer, want in ((("", 127), "Python 3"), (("junk", 0), "Could not read"), (("{}", 0), "did not finish")):
        conn.answers = [answer]
        u.refresh()
        await u._scan
        assert want in (await u.summary(7, "UTC"))["sources"][0]["error"]
    u.engine.machine_rts.clear()
    u.refresh()
    await u._scan
    assert (await u.summary(7, "UTC"))["sources"][0]["error"] == "Not connected."
    u.db.close()


async def test_one_account_on_two_hosts_is_shown_once(settings, tmp_path):
    u = tracker(settings, tmp_path, Conn(), one="root", two="other")
    good = claude_limits({"account": {"email": "A@b"}}, {"rate_limits": {"five_hour": {"utilization": 1}}})

    async def yes(conn):
        return dict(good)

    async def none(conn):
        return None

    async def broken(conn):
        raise ValueError("no")
    u._claude, u._codex, u._antigravity = yes, broken, none
    got = await u.read_limits(True)
    assert [(a["provider"], len(a["sources"]), bool(a["error"])) for a in got["accounts"]] == [
        ("claude", 2, False), ("codex", 1, True), ("codex", 1, True)]
    u._codex, u.limits_at = none, 0
    assert len((await u.read_limits(True))["accounts"]) == 1               # not installed: not shown
    u.db.close()


async def test_antigravity_gemini_only_filters_summary_and_limits(settings, tmp_path):
    ts = int(time.time() * 1000) - 60_000
    u = tracker(settings, tmp_path, Conn(), one="root")
    u.db.add("root@192.0.2.1:22", [
        file(rec("a1", ts=ts, model="gemini-4-neon-medium", counts=(10, 0, 0, 0, 5, 0)),
             rec("a2", ts=ts, model="claude-opus-5-5-medium", counts=(20, 0, 0, 0, 5, 0)), p="antigravity", f="/ag"),
        file(rec("c1", ts=ts, model="claude-opus-5-5-medium", counts=(30, 0, 0, 0, 5, 0)), p="claude", f="/cl")])

    async def none(conn):
        return None

    async def ag(conn):
        return antigravity_limits(AG_LIMITS_PAYLOAD)
    u._claude, u._codex, u._antigravity = none, none, ag

    s_all = await u.summary(7, "UTC")
    assert s_all["antigravity_gemini_only"] is False
    assert {(b["provider"], b["model"]) for b in s_all["buckets"]} == {
        ("antigravity", "gemini-4-neon-medium"), ("antigravity", "claude-opus-5-5-medium"),
        ("claude", "claude-opus-5-5-medium")}
    l_all = await u.read_limits(True)
    assert len(l_all["accounts"][0]["windows"]) == 4

    u.engine.store.config.usage.antigravity_gemini_only = True
    s_gem = await u.summary(7, "UTC")
    assert s_gem["antigravity_gemini_only"] is True
    assert {(b["provider"], b["model"]) for b in s_gem["buckets"]} == {
        ("antigravity", "gemini-4-neon-medium"), ("claude", "claude-opus-5-5-medium")}
    l_gem = await u.read_limits(False)
    assert [(w["id"], w["label"]) for w in l_gem["accounts"][0]["windows"]] == [
        ("gemini-weekly", "Weekly"), ("gemini-5h", "Session")]
    u.db.close()


# -- the API --------------------------------------------------------------------------------------------------
CALLS = (("post", "/api/usage/refresh", {}), ("post", "/api/usage/limits", {}),
         ("put", "/api/usage/enabled", {"enabled": True}), ("put", "/api/usage/prices", {"prices": {}}),
         ("put", "/api/usage/options", {"antigravity_gemini_only": True}))


def test_api_needs_a_login_and_the_csrf_token(c):  # noqa: F811
    setup_admin(c)
    for method, path, body in CALLS:
        assert getattr(c, method)(path, json=body).status_code == 403
    assert c.get("/api/usage").json()["enabled"] is False
    c.cookies.clear()
    assert c.get("/api/usage").status_code == 401
    for method, path, body in CALLS:
        assert getattr(c, method)(path, json=body).status_code == 401


def test_api_is_off_until_turned_on_and_checks_its_input(c):  # noqa: F811
    h = {"X-CSRF-Token": setup_admin(c)}
    assert "buckets" not in c.get("/api/usage").json()
    assert c.post("/api/usage/refresh", json={}, headers=h).status_code == 409
    assert c.post("/api/usage/limits", json={}, headers=h).status_code == 409
    assert c.put("/api/usage/enabled", json={"enabled": True}, headers=h).status_code == 200
    d = c.get("/api/usage?days=7&tz=Europe/Istanbul").json()
    assert d["enabled"] and len(d["window"]["periods"]) == 7 and d["buckets"] == []
    assert c.get("/api/usage?tz=../../etc/passwd").json()["window"]["timezone"] == "UTC"
    assert c.get("/api/usage?days=8").status_code == 422 and c.get("/api/usage?tz=" + "x" * 65).status_code == 422
    put = lambda b: c.put("/api/usage/prices", json=b, headers=h).status_code       # noqa: E731
    assert put({"prices": {"m": {"input": 1, "output": 2}}, "aliases": {"a": "m"}}) == 200
    assert put({"prices": {"m": {"input": -1, "output": 2}}}) == 422
    assert c.get("/api/usage").json()["prices"]["m"]["output"] == 2 and c.get("/api/usage").json()["aliases"] == {"a": "m"}
    assert c.get("/api/usage").json()["antigravity_gemini_only"] is False
    assert c.put("/api/usage/options", json={"antigravity_gemini_only": True}, headers=h).status_code == 200
    assert c.get("/api/usage").json()["antigravity_gemini_only"] is True
