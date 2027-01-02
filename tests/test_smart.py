import json, os, sys, tempfile, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["SPRITEOPS_DATA"] = tempfile.mkdtemp()
os.environ["SPRITEOPS_KEYLESS_BRAIN"] = "0"
from spriteops import brain, builder, core, flycontrol, tts


def test_free_only_at_zero_cap(monkeypatch=None):
    os.environ.pop("SPRITEOPS_LLM_SPEND_CAP_USD", None)
    assert brain.spend_cap() == 0
    assert brain._is_free_model("openrouter", "openrouter/free")
    assert brain._is_free_model("openrouter", "google/gemma-4-31b-it:free")
    assert not brain._is_free_model("openrouter", "anthropic/claude-sonnet-4")
    assert brain._is_free_model("groq", "openai/gpt-oss-120b")


def test_brain_keyless_free_default_and_optout():
    for k in ("OPENROUTER_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY",
              "OLLAMA_HOST", "OPENROUTER_CONNECTOR_URL"):
        os.environ.pop(k, None)
    os.environ.pop("SPRITEOPS_KEYLESS_BRAIN", None)
    st = brain.status()
    assert st["configured"] and st["providers"][0]["via"] == "keyless-free"
    assert brain._is_free_model("pollinations", "openai")
    os.environ["SPRITEOPS_KEYLESS_BRAIN"] = "0"
    try:
        st = brain.status()
        assert not st["configured"] and "Free options" in st["note"]
        r = core.ask("What is the capital of France and why is the sky blue?")
        assert "brain isn't connected" in r["answer"]
    finally:
        os.environ["SPRITEOPS_KEYLESS_BRAIN"] = "0"


def test_brain_tool_loop(monkeypatch=None):
    calls = []
    orig = brain.chat
    seq = [
        {"text": "", "tool_calls": [{"id": "1", "function": {
            "name": "get_state", "arguments": "{}"}}],
         "model": "openrouter/free", "provider": "openrouter", "via": "test", "cost": 0},
        {"text": "You are watching aegis-stream.", "tool_calls": [],
         "model": "openrouter/free", "provider": "openrouter", "via": "test", "cost": 0},
    ]
    brain.chat = lambda *a, **k: seq.pop(0)
    try:
        r = brain.run("what am I watching?", [], core._tool_specs(),
                      lambda n, a: core._run_tool(n, a, None))
    finally:
        brain.chat = orig
    assert r["answer"].startswith("You are watching")
    assert r["tools_used"] == ["get_state"]


def test_brain_rate_limit_fails_over_and_waits():
    # Pollinations 402 (1 reply/45s) must fail over, not surface raw JSON;
    # when every provider is cooling down briefly, wait and retry.
    for k in ("OPENROUTER_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY",
              "OLLAMA_HOST", "OPENROUTER_CONNECTOR_URL"):
        os.environ.pop(k, None)
    os.environ.pop("SPRITEOPS_KEYLESS_BRAIN", None)
    os.environ["SPRITEOPS_BRAIN_MAX_WAIT"] = "70"
    orig_post, orig_sleep = brain._post, brain.time.sleep
    brain._cooldowns.clear()
    calls, sleeps = [], []

    def fake_post(url, payload, key=None, timeout=35):
        calls.append(url)
        if "pollinations" in url and calls.count(url) == 1:
            raise brain.BrainError("Free limit reached", status=402, retry_after=20)
        if "llm7" in url:
            raise brain.BrainError("quota", status=429, retry_after=99999)
        return {"choices": [{"message": {"content": "ok"}}], "model": "openai"}

    brain._post = fake_post

    def fake_sleep(s):
        sleeps.append(s)
        for k in list(brain._cooldowns):
            brain._cooldowns[k] -= s

    brain.time.sleep = fake_sleep
    try:
        r = brain.chat([{"role": "user", "content": "hi"}])
        assert r["text"] == "ok" and r["provider"] == "pollinations", r
        assert sleeps and 20 <= sleeps[0] <= 22, sleeps
        # success puts Pollinations in its 46s gap; next call skips it
        os.environ["SPRITEOPS_BRAIN_MAX_WAIT"] = "10"
        calls.clear()
        try:
            brain.chat([{"role": "user", "content": "again"}])
            raise AssertionError("expected rate-limit error")
        except brain.BrainError as e:
            assert "rate-limited" in str(e) and "{" not in str(e), e
        assert not any("pollinations" in u for u in calls), calls
    finally:
        brain._post, brain.time.sleep = orig_post, orig_sleep
        brain._cooldowns.clear()
        os.environ["SPRITEOPS_KEYLESS_BRAIN"] = "0"


def test_build_blocked_at_zero_budget():
    os.environ["SPRITEOPS_BUILD_BUDGET_USD"] = "0"
    planned = core.plan_build("build me a website with postgres database")
    assert planned["plan"]["blocked"]
    assert planned["payment_approval"]["executed"] is False
    assert "fly billing credits buy" in planned["payment_approval"]["owner_command"]
    out = core.execute_build("build me a website with postgres database")
    assert out["executed"] is False


def test_build_executes_within_budget_and_activity():
    os.environ["SPRITEOPS_BUILD_BUDGET_USD"] = "5"
    out = core.execute_build("build a hello page",
                             {"index.html": "<h1>hi</h1>"})
    assert out["executed"] and out["url"].startswith("/builds/")
    feed = core.activity_feed(actor={"role":"owner"})
    assert any(a["kind"] == "build" for a in feed["activity"])
    assert feed["builds"] and feed["caps"]["agent_plan"]["max_sprites"] == 3


def test_agent_plan_caps():
    plan = builder.plan_build("deploy a new sprite app",
                              {"machines": 0, "sprites": 3, "credit_usd": 50})
    assert any("max 3 Sprites" in b for b in plan["blocked"])
    plan = builder.plan_build("deploy a machine app",
                              {"machines": 3, "sprites": 0, "credit_usd": 50})
    assert any("max 3 Machines" in b for b in plan["blocked"])


def test_auto_stop():
    os.environ["SPRITEOPS_BUILD_BUDGET_USD"] = "5"
    core.execute_build("build a ttl page", {"index.html": "x"})
    c = core.db()
    c.execute("UPDATE builds SET auto_stop_at=? WHERE status='running'",
              (time.time() - 1,)); c.commit(); c.close()
    stopped = core.auto_stop_due()
    assert stopped and stopped[0]["status"] == "running"
    feed = core.activity_feed(actor={"role":"owner"})
    assert any(a["kind"] == "auto-stop" for a in feed["activity"])


def test_general_questions_reach_brain_not_site_intents():
    # Brain disabled: general questions must reach the brain path (honest
    # "isn't connected"), not be swallowed by site intents sharing a noun.
    os.environ["SPRITEOPS_KEYLESS_BRAIN"] = "0"
    for q in ("how do I build a website with postgres database?",
              "how much does a Tesla cost?",
              "what is a hackathon?",
              "what is the status of the French Revolution?",
              "what time is it in Tokyo?"):
        r = core.ask(q)
        assert "brain isn't connected" in r["answer"], (q, r["answer"])
    # Site intents still work.
    assert "Watching" in core.ask("status")["answer"]
    assert "Idle cost" in core.ask("how much do you cost?")["answer"]


def test_brain_malformed_response_fails_over():
    for k in ("OPENROUTER_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY",
              "OLLAMA_HOST", "OPENROUTER_CONNECTOR_URL"):
        os.environ.pop(k, None)
    os.environ.pop("SPRITEOPS_KEYLESS_BRAIN", None)
    orig_post = brain._post
    brain._cooldowns.clear()

    def fake_post(url, payload, key=None, timeout=35):
        if "pollinations" in url:
            return ["not", "a", "dict"]
        return {"choices": [{"message": {"content": [
            {"type": "text", "text": "ok from llm7"}]}}],
            "model": "default", "usage": {"cost": "bogus"}}

    brain._post = fake_post
    try:
        r = brain.chat([{"role": "user", "content": "hi"}])
        assert r["provider"] == "llm7" and r["text"] == "ok from llm7", r
        assert r["cost"] == 0.0
    finally:
        brain._post = orig_post
        brain._cooldowns.clear()
        os.environ["SPRITEOPS_KEYLESS_BRAIN"] = "0"


def test_brain_dict_tool_arguments():
    seq = [
        {"text": "", "tool_calls": [{"id": "1", "function": {
            "name": "navigate", "arguments": {"view": "runs"}}}],
         "model": "m", "provider": "p", "via": "t", "cost": 0},
        {"text": "done", "tool_calls": [],
         "model": "m", "provider": "p", "via": "t", "cost": 0},
    ]
    orig = brain.chat
    brain.chat = lambda *a, **k: seq.pop(0)
    seen = {}
    try:
        r = brain.run("open runs", [], core._tool_specs(),
                      lambda n, a: seen.update(args=a) or {"ok": True})
    finally:
        brain.chat = orig
    assert seen["args"] == {"view": "runs"}, seen
    assert r["provider"] == "p"


def test_builder_none_usage_and_org_env():
    plan = builder.plan_build("deploy a machine app",
                              {"machines": None, "sprites": None,
                               "credit_usd": None})
    assert plan["target"] == "machine"
    os.environ["FLY_ORG"] = "test-org"
    try:
        approval = builder.payment_approval(plan)
        assert approval["org"] == "test-org"
        assert "-o test-org" in approval["owner_command"]
        assert approval["executed"] is False
    finally:
        os.environ.pop("FLY_ORG", None)


def test_fly_redact_confirm_and_id_quoting():
    red = flycontrol.redact({"token": {"value": "shh"}, "env": {"A": "1"},
                             "token_present": True,
                             "tokens": [{"id": "t1", "token": "shh"}]})
    assert red["token"] == "[redacted]" and red["env"]["A"] == "[redacted]"
    assert red["token_present"] is True
    assert red["tokens"][0]["id"] == "t1"
    assert red["tokens"][0]["token"] == "[redacted]"
    try:
        flycontrol.action("checkpoint_delete", {"id": "x"})
        raise AssertionError("destructive action without confirm must refuse")
    except ValueError as e:
        assert "typed confirmation" in str(e)
    captured = {}
    orig_api = flycontrol.api
    flycontrol.api = lambda m, p, b=None, **k: captured.update(path=p) or {}
    try:
        flycontrol.action("connector_get", {"id": "../tokens"})
    finally:
        flycontrol.api = orig_api
    assert captured["path"] == "/v1/oauth/connections/..%2Ftokens", captured
    saved = {k: os.environ.pop(k, None)
             for k in ("FLY_SPRITES_TOKEN", "SPRITE_TOKEN")}
    try:
        ov = flycontrol.overview("bogus-period")
        assert ov["period"] == "month" and ov["configured"] is False
        assert ov["sections"] and all(not s["ok"]
                                      for s in ov["sections"].values())
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


def test_tts_jenny_default_and_cached_voice_wins():
    assert tts.resolve_voice("jenny-young") == ("en-US-JennyNeural", "-10%", "+2Hz")
    assert tts.resolve_voice("bogus")[0] == "en-US-JennyNeural"
    text = "cached jenny probe"
    path = tts._cache_path("en-US-JennyNeural", tts.clean(text), "-10%", "+2Hz")
    path.write_bytes(b"x" * 2000)
    tts._failed_until["en-US-JennyNeural"] = time.time() + 600
    orig = tts._synth_voice
    tts._synth_voice = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("cache must win over synthesis"))
    try:
        audio, hit = tts.synthesize(text, "jenny-young")
        assert hit and len(audio) == 2000
        assert tts.LAST_VOICE == "en-US-JennyNeural"
    finally:
        tts._synth_voice = orig
        tts._failed_until.clear()
        path.unlink(missing_ok=True)


def test_auto_stop_via_activity_feed():
    os.environ["SPRITEOPS_BUILD_BUDGET_USD"] = "5"
    out = core.execute_build("build a ttl probe page", {"index.html": "x"})
    assert out["executed"]
    c = core.db()
    c.execute("UPDATE builds SET auto_stop_at=? WHERE name=?",
              (time.time() - 1, out["build"])); c.commit(); c.close()
    feed = core.activity_feed(actor={"role":"owner"})  # read path enforces TTL, no manual call
    row = [b for b in feed["builds"] if b["name"] == out["build"]][0]
    assert row["status"] == "stopped", row
    assert core.build_status(out["build"]) == "stopped"


def test_repo_meta_private_not_cached():
    core._REPO_META_CACHE.clear()
    calls = []

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self):
            return json.dumps({
                "full_name": "Owner/secret-repo", "private": True,
                "homepage": "http://example.com",
                "html_url": "https://github.com/Owner/secret-repo",
                "description": "private desc"}).encode()

    def fake_urlopen(req, timeout=0):
        calls.append(req.full_url)
        return Resp()

    orig_urlopen = core.urllib.request.urlopen
    orig_gw = core.gateway_url
    core.urllib.request.urlopen = fake_urlopen
    core.gateway_url = lambda: None
    try:
        first = core.repo_meta("Owner/secret-repo",
                               {"login": "Owner", "token": "dummy"})
        second = core.repo_meta("owner/SECRET-repo", None)
    finally:
        core.urllib.request.urlopen = orig_urlopen
        core.gateway_url = orig_gw
        core._REPO_META_CACHE.clear()
    assert first["homepage"] == "http://example.com"
    assert second["repo"] == "Owner/secret-repo"
    assert len(calls) == 2, "private repo meta must not be served from cache"


def test_hackathon_sweep_show_does_not_add():
    orig = core.find_hackathon_repos
    core.find_hackathon_repos = lambda user=None, st=None: {
        "source": "test", "checked": 3,
        "ranked": [{"full_name": "Owner/hack-thing", "score": 50,
                    "evidence": ["topic: hackathon"]}], "possible": []}
    try:
        r = core.ask("show hackathon repos in my watchlist")
        assert "Say add them" in r["answer"], r["answer"]
        assert "Owner/hack-thing" not in {
            w["repo"] for w in core.state({"role":"owner"})["watchlist"]}
        r = core.ask("look through my repos and add the hackathon ones to watch")
        assert "Added 1 new" in r["answer"], r["answer"]
        assert "Owner/hack-thing" in {
            w["repo"] for w in core.state({"role":"owner"})["watchlist"]}
    finally:
        core.find_hackathon_repos = orig
        c = core.db()
        c.execute("DELETE FROM watchlist WHERE repo='Owner/hack-thing'")
        c.commit(); c.close()


def test_server_smart_routes():
    import threading, urllib.error, urllib.request
    from http.server import ThreadingHTTPServer
    from spriteops import server
    saved = {k: os.environ.pop(k, None)
             for k in ("WORKOS_CLIENT_ID", "WORKOS_API_KEY")}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def req(method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(base + path, data=data, method=method,
                                   headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r, timeout=15) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    try:
        code, _, body = req("GET", "/auth/workos")
        assert code == 503 and b"not configured" in body
        code, _, body = req("GET", "/auth/workos/callback?code=x&state=y")
        assert code == 503, (code, body)
        code, _, body = req("GET", "/api/me")
        assert json.loads(body)["workos"]["configured"] is False
        code, _, _ = req("POST", "/api/tts", {"text": ""})
        assert code == 401  # signed-in only after route lock-down
        code, _, _ = req("GET", "/api/fly")
        assert code == 403
        os.environ["SPRITEOPS_BUILD_BUDGET_USD"] = "5"
        out = core.execute_build("build a server probe page",
                                 {"index.html": "<h1>hi</h1>"})
        code, headers, _ = req("GET", out["url"])
        assert code == 403  # builds are owner/admin only now
        c = core.db()
        c.execute("UPDATE builds SET status='stopped' WHERE name=?",
                  (out["build"],)); c.commit(); c.close()
        code, _, _ = req("GET", out["url"])
        assert code == 403  # admin-only before stopped check
    finally:
        srv.shutdown()
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn(); print("PASS", name)
    print("all smart tests pass")


def test_website_build_no_stall_phase_done_and_real_page():
    os.environ["SPRITEOPS_BUILD_BUDGET_USD"] = "0"
    r = core.ask("build me a landing page for a bakery with menu and contact")
    assert r["action"] == "build", r
    assert r["phase"]["name"] == "done", r["phase"]  # never stuck searching
    assert "/builds/" in r["answer"]
    feed = core.activity_feed(actor={"role":"owner"})
    row = [b for b in feed["builds"]
           if b["name"].startswith("landing-page-for-a-bakery")][0]
    page = (core.DATA / "builds" / row["name"] / "index.html").read_text()
    assert "<title>Bakery</title>" in page and 'id="menu"' in page
    assert 'id="contact"' in page and len(page) > 800


def test_unknown_usage_blocks_paid_targets_and_owner_gate():
    plan = builder.plan_build("deploy a machine app",
                              {"machines": None, "sprites": 1,
                               "credit_usd": 50})
    assert any("count unknown" in b for b in plan["blocked"]), plan
    os.environ["SPRITEOPS_BUILD_BUDGET_USD"] = "5"
    orig = core._fly_usage
    core._fly_usage = lambda: {"machines": 0, "sprites": 1,
                               "volume_gb": 0, "credit_usd": 50}
    try:
        out = core.execute_build("deploy a machine app", {}, None)
        assert out["executed"] is False and out["reason"] == "owner-only", out
        out = core.execute_build("build a site with postgres database", {},
                                 {"login": "CrypJoHub"})
        assert out["executed"] is False
        assert out["reason"] == "postgres not configured", out
    finally:
        core._fly_usage = orig
