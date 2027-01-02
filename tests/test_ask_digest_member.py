"""Member Ask rate-limit/stuck + Digest regenerate repo regressions.

Member case (e.g. Sethmqn): several workspace repos, latest digest for
the second one; a stale/foreign selected repo; free brain rate-limiting
after a tool step already produced a live result.
"""
import io, os, sys, tempfile, urllib.error, urllib.request
os.environ.setdefault("SPRITEOPS_DATA", tempfile.mkdtemp(prefix="spriteops-askdigest-"))
os.environ.setdefault("SPRITEOPS_SECRET", "test-secret-askdigest")
os.environ["SPRITEOPS_KEYLESS_BRAIN"] = "0"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from spriteops import brain, core, sandboxes


def test_brain_run_rate_limit_after_tool_returns_result():
    orig = brain.chat
    calls = {"n": 0}
    def fake_chat(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"text": "", "tool_calls": [{"id": "1", "function": {
                "name": "get_state", "arguments": "{}"}}],
                "model": "m", "provider": "pollinations", "via": "t", "cost": 0}
        raise brain.BrainError("free brain is rate-limited right now; "
                               "try again in 47s", status=429, retry_after=47)
    brain.chat = fake_chat
    try:
        r = brain.run("what am I watching?", [], core._tool_specs(),
                      lambda n, a: {"report": "watching member/app, 2 open"})
    finally:
        brain.chat = orig
    assert "member/app" in r["answer"] and "rate-limited" in r["answer"], r
    assert r["tools_used"] == ["get_state"]


def test_brain_chat_cooldown_capped_and_attempt_bounded():
    for k in ("OPENROUTER_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY",
              "OLLAMA_HOST", "OPENROUTER_CONNECTOR_URL"):
        os.environ.pop(k, None)
    os.environ.pop("SPRITEOPS_KEYLESS_BRAIN", None)
    os.environ["SPRITEOPS_BRAIN_MAX_WAIT"] = "1"
    orig_post = brain._post
    brain._cooldowns.clear()
    timeouts = []
    def fake_post(url, payload, key=None, timeout=20):
        timeouts.append(timeout)
        raise brain.BrainError("quota", status=429, retry_after=999999)
    brain._post = fake_post
    try:
        try:
            brain.chat([{"role": "user", "content": "hi"}],
                       deadline_seconds=5)
            raise AssertionError("expected rate-limit")
        except brain.BrainError as e:
            assert "rate-limited" in str(e), e
        assert timeouts and all(0 < t <= 5 for t in timeouts), timeouts
        # A bogus huge retry_after must not bench providers for a day.
        assert all(brain._cooldown_left(p) <= 3600
                   for p in ("pollinations", "llm7"))
    finally:
        brain._post = orig_post
        brain._cooldowns.clear()
        os.environ["SPRITEOPS_KEYLESS_BRAIN"] = "0"


def test_fetch_repo_as_404_is_actionable_repo_error():
    orig = urllib.request.urlopen
    def fake_urlopen(req, timeout=20):
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {},
                                     io.BytesIO(b"{}"))
    urllib.request.urlopen = fake_urlopen
    try:
        try:
            core.fetch_repo_as("someone/else", {"login": "member", "token": "t"})
            raise AssertionError("expected RuntimeError")
        except RuntimeError as e:
            assert "someone/else" in str(e) and "Watchlist" in str(e), e
            assert "HTTP Error" not in str(e)
        try:
            core.fetch_repo_as("", {"login": "member", "token": "t"})
            raise AssertionError("expected ValueError")
        except ValueError as e:
            assert "No repo selected" in str(e), e
    finally:
        urllib.request.urlopen = orig


def test_member_regenerate_digest_uses_latest_snapshot_repo():
    orig = core.fetch_repo_as
    seen = []
    def fake(repo, user):
        seen.append(repo)
        return [{"repo": repo, "kind": "issue", "number": 1,
                 "title": "t", "state": "open", "labels": [],
                 "author": "member", "updated_at": "2027-01-02T00:00:00Z",
                 "url": "https://example.invalid/1"}]
    core.fetch_repo_as = fake
    try:
        member = {"login": "member", "token": "t"}
        core.workspace_watch("member/first", "ws-member", member)
        core.workspace_watch("member/second", "ws-member", member)
        seen.clear()
        r = core.ask("regenerate digest", member, actor_role="member",
                     identity={"scope": "ws-member",
                               "workspace_id": "ws-member"})
        assert seen == ["member/second"], (seen, r)
        assert "member/second" in r["answer"], r
    finally:
        core.fetch_repo_as = orig


def test_frontend_digest_and_ask_guards():
    html = open(os.path.join(os.path.dirname(__file__), "..",
                             "static", "index.html")).read()
    # Regenerate targets this actor's snapshot/watchlist, never stale selection.
    assert "act==='write'?digestRepo()" in html
    assert "const digestRepo=()=>parseRepo(DATA.snapshots[0]" in html
    assert "||repo();" not in html.split("const digestRepo=")[1].split("\n")[0]
    assert "no repo yet. Add one on Watchlist" in html
    # Repeat Ask taps cannot pile up brain calls; pending bubble clears.
    assert "askInFlight" in html and "askSeq" in html  # new Ask supersedes stuck poll
    # Start retries are idempotent: a dropped proxy response must not
    # queue a duplicate brain run behind itself.
    assert "idempotency_key:askKey" in html
    srv = open(os.path.join(os.path.dirname(__file__), "..",
                            "spriteops", "server.py")).read()
    assert "_job.get(\"actor_key\") == actor_key" in srv
    assert "poll_token" in srv and "poll_token" in html
    assert "chatPending=null;renderChat();renderMaxLogs();" in html



def test_brain_runs_serialize_and_wait_out_cooldown():
    import threading, time as _t
    orig = brain.chat
    active = {"n": 0, "max": 0}
    def fake_chat(*a, **k):
        active["n"] += 1; active["max"] = max(active["max"], active["n"])
        _t.sleep(0.05); active["n"] -= 1
        return {"text": "ok", "tool_calls": [], "model": "m",
                "provider": "pollinations", "via": "t", "cost": 0}
    brain.chat = fake_chat
    try:
        ts = [threading.Thread(target=brain.run,
              args=("hi", [], [], lambda n, a: {})) for _ in range(4)]
        [t.start() for t in ts]; [t.join() for t in ts]
        assert active["max"] == 1, active
    finally:
        brain.chat = orig
    # Default wait must cover Pollinations' 46s min gap.
    src = open(os.path.join(os.path.dirname(__file__), "..",
                            "spriteops", "brain.py")).read()
    assert 'SPRITEOPS_BRAIN_MAX_WAIT", "65"' in src
    assert "_RUN_LOCK" in src


def test_member_digest_thread_exposed_and_sandbox_labels():
    member = {"login": "member", "token": "t"}
    st = core.state({"role": "member", "workspace_id": "ws-member",
                     "github_connected": True})
    assert st["snapshots"] and st["snapshots"][0]["thread"], st
    assert "member/second" in st["snapshots"][0]["thread"][0]
    html = open(os.path.join(os.path.dirname(__file__), "..",
                             "static", "index.html")).read()
    assert "snap.thread" in html
    assert "/api/ask/start" in html and "/api/ask/job" in html
    assert "2027-01-02-normal-user-v17" in html
    parts = sandboxes.split_task("fix the login bug", 3)
    assert [p["name"] for p in parts] == [
        "Sandbox A · Implement", "Sandbox B · Tests",
        "Sandbox C · Review"], parts


def test_connected_workspace_question_is_deterministic():
    # "What is connected in my workspace?" must answer from live
    # connector state, never burn a rate-limited brain call.
    r = core.ask("What is connected in my workspace?",
                 {"login": "sethmqn", "token": "t"}, actor_role="member",
                 identity={"scope": "ws-member",
                           "workspace_id": "ws-member"})
    assert "connectors in the catalog" in r["answer"], r
    assert "rate-limited" not in r["answer"], r


def test_brain_deadline_covers_pollinations_gap_and_quota_cooldown():
    src = open(os.path.join(os.path.dirname(__file__), "..",
                            "spriteops", "brain.py")).read()
    # Async Ask job: tool loop deadline must cover first call + 46s
    # Pollinations gap + second call, or it raises "try again in 46s".
    assert "deadline = time.monotonic() + 150" in src
    assert "min(150.0" in src
    # Long quota retry_after (LLM7) respected up to 1h, not retried
    # every 2 minutes wasting the deadline.
    assert "min(float(seconds), 3600)" in src





def test_member_activity_card_backfilled_and_scoped():
    # Existing scoped records (watch/scan/sandbox) must populate the
    # member Activity card; another workspace/owner rows must not leak.
    c = core.db()
    c.execute("INSERT OR IGNORE INTO workspace_watchlist VALUES(?,?,?,?)",
              ("ws-activity", "sethmqn/site", "sethmqn", 1000.0))
    c.execute("INSERT INTO workspace_snapshots"
              "(ts,workspace_id,repo,payload,digest,thread) VALUES(?,?,?,?,?,?)",
              (1001.0, "ws-activity", "sethmqn/site",
               '[{"state":"open"}]', "digest", "[]"))
    c.execute("INSERT OR IGNORE INTO workspace_watchlist VALUES(?,?,?,?)",
              ("ws-other", "other/secret", "other", 1002.0))
    c.commit(); c.close()
    sandboxes._db().close()
    c = core.db()
    c.execute("INSERT OR REPLACE INTO sandbox_runs"
              "(id,scope,workspace_id,repo,status,created,updated) "
              "VALUES(?,?,?,?,?,?,?)",
              ("run-activity", "ws-activity", "ws-activity",
               "sethmqn/site", "blocked", 1003.0, 1003.0))
    c.execute("INSERT INTO sandbox_audit(run_id,scope,actor,action,detail,ts)"
              " VALUES(?,?,?,?,?,?)",
              ("run-activity", "ws-activity", "member", "plan.created",
               "cap reached", 1003.0))
    c.commit(); c.close()
    core.log_workspace_activity("ws-activity", "ask",
                                "Answered · connector status")
    core.log_activity("owner-only", "owner secret")
    st = core.state({"role": "member", "workspace_id": "ws-activity",
                     "scope": "ws-activity", "github_connected": True})
    text = " ".join(a["kind"] + " " + a["detail"] for a in st["activity"])
    assert "Now watching sethmqn/site" in text, st["activity"]
    assert "sethmqn/site checked · digest saved" in text, st["activity"]
    assert "sandbox plan.created" in text, st["activity"]
    assert "Answered · connector status" in text, st["activity"]
    assert "other/secret" not in text and "owner secret" not in text
    assert st["events"] and st["totals"]["events"] == len(st["events"])
    assert st["totals"]["runs"] >= 1 and st["totals"]["snapshots"] >= 1
    feed = core.activity_feed(actor={"role": "member",
                                     "workspace_id": "ws-activity",
                                     "scope": "ws-activity"})
    assert feed["activity"], feed
    anon = core.state({"role": "anonymous"})
    assert anon["activity"] == [] and anon["events"] == []

if __name__ == "__main__":
    test_brain_run_rate_limit_after_tool_returns_result()
    test_brain_chat_cooldown_capped_and_attempt_bounded()
    test_fetch_repo_as_404_is_actionable_repo_error()
    test_member_regenerate_digest_uses_latest_snapshot_repo()
    test_frontend_digest_and_ask_guards()
    test_brain_runs_serialize_and_wait_out_cooldown()
    test_member_digest_thread_exposed_and_sandbox_labels()
    test_connected_workspace_question_is_deterministic()
    test_brain_deadline_covers_pollinations_gap_and_quota_cooldown()
    test_member_activity_card_backfilled_and_scoped()
    print("ask/digest/activity member tests ok")
