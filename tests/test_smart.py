import json, os, sys, tempfile, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ["SPRITEOPS_DATA"] = tempfile.mkdtemp()
os.environ["SPRITEOPS_KEYLESS_BRAIN"] = "0"
from spriteops import brain, builder, core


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
    feed = core.activity_feed()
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
    feed = core.activity_feed()
    assert any(a["kind"] == "auto-stop" for a in feed["activity"])


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn(); print("PASS", name)
    print("all smart tests pass")
