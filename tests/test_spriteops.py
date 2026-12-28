import json, os, sys, tempfile, unittest
from pathlib import Path
os.environ["SPRITEOPS_DATA"] = tempfile.mkdtemp()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from spriteops import core

class T(unittest.TestCase):
    def test_no_mock_watch_without_connector(self):
        self.assertEqual(core.connector_mode(), "not-connected")
        with self.assertRaises(RuntimeError):
            core.watch("demo/spriteops-sample")
    def test_diff_detects_close_and_change(self):
        old = [{"repo":"o/r","kind":"issue","number":1,"title":"T","state":"open","labels":[],"author":"a","updated_at":"2026-01-01","url":"u"}]
        new = [dict(old[0], state="closed", title="Fixed")]
        d = core.diff_items(old, new)
        self.assertEqual(len(d["closed"]), 1); self.assertEqual(len(d["changed"]), 1)
    def test_thread_draft(self):
        r = {"thread": core.make_thread("demo/spriteops-sample", {"new":[],"changed":[],"closed":[],"gone":[]})}
        self.assertTrue(any("@flydotio" in p for p in r["thread"]))
    def test_repro_isolated_no_secrets(self):
        os.environ["FAKE_SECRET"] = "should-not-leak"
        r = core.run_repro("leak-check", "import os; print(os.environ.get('FAKE_SECRET'))")
        self.assertIn("None", r["output"]); self.assertNotIn("should-not-leak", r["output"])
    def test_repro_timeout(self):
        r = core.run_repro("slow", "import time; time.sleep(5)", timeout=1)
        self.assertEqual(r["exit"], -1)
    def test_patch_draft_not_applied(self):
        r = core.draft_patch("fix", "a=1\n", "a=2\n")
        self.assertIn("-a=1", r["diff"]); self.assertIn("+a=2", r["diff"])
        self.assertTrue(Path(r["artifact"]).exists())
    def test_watchlist_validation(self):
        self.assertEqual(core.add_watch("owner/repo"), "owner/repo")
        with self.assertRaises(ValueError): core.add_watch("not a repo")
    def test_z_ask_wakes_and_status_not_sleeping(self):
        core.set_phase("sleeping", "Idle")
        r = core.ask("status report")
        self.assertNotIn("I'm sleeping", r["answer"])
        # scan fails without connector: phase must stay truthful error, not awake
        self.assertEqual(r["phase"]["name"], "error")
        r = core.ask("what are you doing?")
        self.assertIn("awake", r["answer"].lower())
    def test_ask_sleep_and_handsfree_actions(self):
        r=core.ask("sleep now"); self.assertEqual(r["action"],"sleep")
        self.assertEqual(r["phase"]["name"],"sleeping")
        r=core.ask("open digest")
        self.assertEqual(r["actions"],[{"type":"navigate","view":"digest"}])
        r=core.ask("turn sweater on")
        self.assertEqual(r["actions"],[{"type":"sweater","on":True}])
        r=core.ask("what is the capital of France")
        self.assertEqual(r["action"],"clarify"); self.assertNotIn("run(s)",r["answer"])
        r=core.ask("mumble",confidence=0.2); self.assertEqual(r["action"],"clarify")
    def test_ask_explain_how_it_works(self):
        for q in ("explain how it works", "explain how you work",
                  "how does spriteops work", "tell me how it works",
                  "what do you do"):
            r = core.ask(q)
            self.assertNotIn("don't have a live answer", r["answer"], q)
            self.assertIn("Sprite", r["answer"], q)
            self.assertIn("watchlist", r["answer"], q)
    def test_spoken_input_never_types_into_ask_box(self):
        html = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text()
        self.assertIn('id="heardStatus"', html)
        self.assertIn("showHeard(pick.text)", html)
        self.assertNotIn("voiceInput').value=pick.text", html)
        self.assertNotIn("voiceInput').value=clean", html)
        self.assertIn("spoken:true", html)
    def test_mascot_plain_black_background_all_placements(self):
        root = Path(__file__).resolve().parent.parent
        html = (root / "static" / "index.html").read_text()
        self.assertIn(".mascot,.avatar{background:#000}", html)
        for name in ("state-awake2-black.jpg", "state-sleeping-black.jpg",
                     "state-running-black.jpg", "state-error-black.jpg",
                     "mascot-loop-black.mp4"):
            self.assertIn(name, html)
            self.assertTrue((root / "static" / "assets" / name).exists(), name)
        for old in ("assets/state-awake2.jpg", "assets/state-sleeping.jpg",
                    "assets/state-running.jpg", "assets/state-error.jpg",
                    "assets/mascot-loop.mp4"):
            self.assertNotIn(old, html)
    def test_log_backfill_labelled_and_phase_persisted(self):
        c = core.db(); c.execute("INSERT INTO runs(ts,source,summary,artifact) VALUES(1000,'manual','o/r: 0 change(s)','')"); c.execute("DELETE FROM meta WHERE key='events_backfilled_v2'"); c.commit(); c.close()
        s = core.state()
        c = core.db(); n = c.execute("SELECT COUNT(*) FROM events WHERE detail LIKE '%backfilled%'").fetchone()[0]; c.close(); self.assertGreater(n, 0)
        self.assertIsNotNone(s["events_since"])
        core.set_phase("sleeping", "Idle")
        self.assertEqual(core.phase()["name"], "sleeping")
        self.assertTrue(any(e["kind"] == "sleeping" for e in core.state()["events"]))
    def test_hackathon_sweep_exact_phrasing_and_context(self):
        repos = [
            {"full_name": "CrypJoHub/aegis-stream", "name": "aegis-stream", "private": False,
             "description": "Built for Stellar Hacks hackathon", "topics": [], "homepage": "",
             "fork": False, "archived": False, "pushed_at": "2026-12-26", "open_issues": 1},
            {"full_name": "CrypJoHub/veilprime", "name": "veilprime", "private": False,
             "description": "Privacy vault", "topics": ["fhe"], "homepage": "",
             "fork": False, "archived": False, "pushed_at": "2026-12-25", "open_issues": 0},
            {"full_name": "CrypJoHub/tailscout", "name": "tailscout", "private": False,
             "description": "Token scout", "topics": [], "homepage": "",
             "fork": False, "archived": False, "pushed_at": "2026-12-24", "open_issues": 2},
            {"full_name": "CrypJoHub/notes", "name": "notes", "private": False,
             "description": "", "topics": [], "homepage": "",
             "fork": False, "archived": False, "pushed_at": "2026-12-20", "open_issues": 0},
        ]
        readmes = {"CrypJoHub/aegis-stream": "Aegis Stream, Stellar Hacks hackathon submission https://dorahacks.io/build/1",
                   "CrypJoHub/veilprime": "VeilPrime submitted to the BNB Privacy Hackathon. dorahacks.io",
                   "CrypJoHub/tailscout": "Scout tokens.", "CrypJoHub/notes": "went to a hackathon once"}
        orig_list, orig_readme = core.list_repos, core.fetch_readme
        core.list_repos = lambda token=None: repos
        core.fetch_readme = lambda repo, user=None: readmes.get(repo, "")
        user = {"login": "CrypJoHub", "token": "test"}
        try:
            r = core.ask("look through my github repos and sort the ones linked to a hackathon",
                         user=user)
            self.assertIn("2 hackathon-linked", r["answer"]); self.assertIn("veilprime", r["answer"])
            self.assertNotIn("Added", r["answer"])
            r = core.ask("add them to watch", user=user)
            self.assertIn("Added 2 new", r["answer"]); self.assertIn("Verified", r["answer"])
            watched = {w["repo"] for w in core.state()["watchlist"]}
            self.assertTrue({"CrypJoHub/aegis-stream", "CrypJoHub/veilprime"} <= watched)
            self.assertNotIn("CrypJoHub/tailscout", watched)
            for q in ("look through my github repos, sort the ones linked to a hackathon and add them to watch",
                      "find my hackathon repos and add them to the watchlist",
                      "which of my repositories are hackathon projects, watch those",
                      "go through my repos pick the hackathon ones and track them"):
                r = core.ask(q, user=user)
                self.assertIn("Checked 4 repos", r["answer"], q)
                self.assertIn("2 hackathon-linked", r["answer"], q)
                self.assertNotEqual(r["answer"].strip(), "I'm watching CrypJoHub/aegis-stream. Opening Watchlist.", q)
        finally:
            core.list_repos, core.fetch_readme = orig_list, orig_readme
    def test_connector_status_and_fallback_and_multistep(self):
        orig_cat, orig_gw, orig_probe, orig_list = (core.connectors_catalog, core.gateway_list,
                                                    core._probe, core.list_repos)
        core.connectors_catalog = lambda: {"connectors": [
            {"provider": "github", "name": "GitHub", "connected": True, "account": "CrypJoHub"},
            {"provider": "slack", "name": "Slack", "connected": True, "account": "team"},
            {"provider": "notion", "name": "Notion", "connected": False, "account": None}],
            "connected": [{"provider": "github"}, {"provider": "slack"}]}
        core.gateway_list = lambda: {"connections": [
            {"provider": "slack", "gateway_base_url": "https://slack.example/api"},
            {"provider": "github", "gateway_base_url": "https://gh.example"}]}
        def fake_probe(base, method, path, body, headers=None):
            if "auth.test" in path:
                return {"ok": True, "headers": {"x-ratelimit-remaining": "99"},
                        "data": {"ok": True, "user": "sethman", "team": "SpriteOps"}}
            if "conversations" in path:
                return {"ok": True, "headers": {}, "data": {"channels": [{"name": "general"}, {"name": "builds"}]}}
            if path == "/user":
                return {"ok": True, "headers": {}, "data": {"login": "CrypJoHub", "public_repos": 23}}
            return {"ok": True, "headers": {}, "data": {"resources": {"core": {"remaining": 4990, "limit": 5000}}}}
        core._probe = fake_probe
        core.list_repos = lambda token=None: [
            {"full_name": "CrypJoHub/aegis-stream", "pushed_at": "2026-12-26", "open_issues": 1}]
        try:
            r = core.ask("status report on my slack connector")
            self.assertIn("Slack status: connected", r["answer"])
            self.assertIn("channels 2", r["answer"]); self.assertIn("No errors", r["answer"])
            r = core.ask("give me an account status report for github")
            self.assertIn("GitHub status", r["answer"]); self.assertIn("1 repos", r["answer"])
            self.assertIn("4990/5000", r["answer"])
            r = core.ask("status report on notion")
            self.assertIn("not connected yet", r["answer"])
            r = core.ask("what is the capital of France")
            self.assertTrue(r["answer"].startswith(
                "Sorry, I can't help with that. You can ask me to do something else like"), r["answer"])
            self.assertNotIn("watching CrypJoHub", r["answer"])
            r = core.ask("open the digest then turn sweater on")
            self.assertEqual(r["action"], "multi_step"); self.assertEqual(len(r["steps"]), 2)
        finally:
            core.connectors_catalog, core.gateway_list = orig_cat, orig_gw
            core._probe, core.list_repos = orig_probe, orig_list
    def test_persistence(self):
        core.save_artifact("digest", "t", "body")
        c = core.db(); c.execute("INSERT INTO runs(ts,source,summary,artifact) VALUES(0,'test','s','a')"); c.commit(); c.close()
        s = core.state(); self.assertTrue(s["runs"]); self.assertTrue(s["artifacts"])

if __name__ == "__main__":
    unittest.main()

class FlyControlTests(unittest.TestCase):
    def test_redact_env_and_tokens(self):
        from spriteops import flycontrol as fc
        out = fc.redact({"services": {"http": {"env": {"A": "x", "B": "y"}}},
                         "access_token": "abc", "name": "spriteops",
                         "note": "tok fm2_abcdefgh12345678 end"})
        self.assertEqual(out["services"]["http"]["env"], {"A": "[redacted]", "B": "[redacted]"})
        self.assertEqual(out["access_token"], "[redacted]")
        self.assertNotIn("fm2_abcdefgh", out["note"])
        self.assertEqual(out["name"], "spriteops")

    def test_owner_only(self):
        from spriteops import flycontrol as fc
        self.assertTrue(fc.is_owner({"login": "CrypJoHub"}))
        self.assertFalse(fc.is_owner({"login": "someone"}))
        self.assertFalse(fc.is_owner(None))

    def test_destructive_needs_typed_confirm(self):
        from spriteops import flycontrol as fc
        with self.assertRaises(ValueError):
            fc.action("checkpoint_restore", {"id": "v1"})
        with self.assertRaises(ValueError):
            fc.action("sprite_delete", {"sprite": "other", "confirm": "nope"})
        with self.assertRaises(ValueError):
            fc.action("sprite_delete", {"sprite": fc.SPRITE, "confirm": fc.SPRITE})

class RotateSecretTests(unittest.TestCase):
    def setUp(self):
        import hashlib, tempfile, time
        from pathlib import Path
        from spriteops import rotate_secret as rs
        self.rs = rs
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_state = rs.STATE_FILE
        rs.STATE_FILE = Path(self.tmp.name) / "rotate.json"
        self.token = "test-one-time-token"
        rs.STATE_FILE.write_text(json.dumps({
            "token_hash": hashlib.sha256(self.token.encode()).hexdigest(),
            "expires_at": time.time() + 600}))

    def tearDown(self):
        self.rs.STATE_FILE = self.orig_state
        self.tmp.cleanup()

    def test_token_gate_and_self_disable(self):
        rs = self.rs
        code, _ = rs.handle_get()
        self.assertEqual(code, 200)
        code, _, restart = rs.handle_post({"token": "wrong", "secret": "x" * 40})
        self.assertEqual((code, restart), (403, False))
        self.assertTrue(rs.active())  # failed token does not consume it
        orig = rs.flycontrol.rotate_github_oauth_secret
        seen = {}
        rs.flycontrol.rotate_github_oauth_secret = lambda s: seen.update(secret=s)
        try:
            code, page, restart = rs.handle_post(
                {"token": self.token, "secret": "n" * 40})
        finally:
            rs.flycontrol.rotate_github_oauth_secret = orig
        self.assertEqual((code, restart), (200, True))
        self.assertEqual(seen["secret"], "n" * 40)
        self.assertNotIn("n" * 40, page)  # secret never echoed
        self.assertFalse(rs.active())  # self-disabled
        code, _, restart = rs.handle_post(
            {"token": self.token, "secret": "n" * 40})
        self.assertEqual((code, restart), (410, False))  # one-time only

    def test_expired_is_gone(self):
        import hashlib, time
        self.rs.STATE_FILE.write_text(json.dumps({
            "token_hash": hashlib.sha256(self.token.encode()).hexdigest(),
            "expires_at": time.time() - 1}))
        self.assertEqual(self.rs.handle_get()[0], 410)

    def test_env_preserved_exactly(self):
        from spriteops import flycontrol as fc
        svc = {"name": "http", "cmd": "python3", "args": ["-m", "spriteops.server"],
               "dir": "/home/sprite/app", "http_port": 8080, "needs": None,
               "state": {"status": "running"},
               "env": {"PORT": "8080", "SPRITEOPS_SECRET": "keep-me",
                       "GITHUB_OAUTH_CLIENT_SECRET": "old"}}
        store = {"svc": json.loads(json.dumps(svc)), "put": None}
        def fake_raw(method, path, body=None, timeout=25):
            if method == "GET":
                return json.loads(json.dumps(store["svc"]))
            store["put"] = body
            store["svc"] = {**body, "state": {"status": "running"}}
            return {"ok": True}
        orig = fc._raw_api
        fc._raw_api = fake_raw
        try:
            out = fc.rotate_github_oauth_secret("new-secret-value")
        finally:
            fc._raw_api = orig
        self.assertEqual(out, {"updated": True, "env_keys_preserved": 3})
        self.assertNotIn("state", store["put"])
        self.assertEqual(store["put"]["env"]["SPRITEOPS_SECRET"], "keep-me")
        self.assertEqual(store["put"]["env"]["GITHUB_OAUTH_CLIENT_SECRET"],
                         "new-secret-value")
        self.assertEqual(store["put"]["args"], ["-m", "spriteops.server"])

    def test_versioned_service_shape_normalized(self):
        # Sprites-Api-Version 2026-12-01 wraps GET as
        # {data:{process:{argv,cwd,env},endpoint:{port}}} — the live 502.
        from spriteops import flycontrol as fc
        svc = {"data": {"desired_state": "running", "restart": "always",
                        "endpoint": {"port": 8080, "protocol": "http"},
                        "process": {"argv": ["python3", "-m", "spriteops.server"],
                                    "cwd": "/home/sprite/app",
                                    "env": {"PORT": "8080",
                                            "GITHUB_OAUTH_CLIENT_SECRET": "old"}},
                        "runtime": {"status": "running"}}}
        flat = fc._flat_service(svc)
        self.assertEqual(flat["cmd"], "python3")
        self.assertEqual(flat["args"], ["-m", "spriteops.server"])
        self.assertEqual(flat["http_port"], 8080)
        self.assertEqual(flat["env"]["PORT"], "8080")
        self.assertIsNone(fc._flat_service({"data": {}}))
        self.assertIsNone(fc._flat_service(None))

    def test_ndjson_write_response_shape(self):
        # Live service PUT streams NDJSON progress, not one JSON document;
        # that shape caused the rotate form 502.
        from spriteops import flycontrol as fc
        raw = b'{"timestamp":1,"type":"started"}\n{"timestamp":1,"type":"complete"}\n'
        self.assertEqual(fc._parse_json_body(raw),
                         {"events": [{"timestamp": 1, "type": "started"},
                                     {"timestamp": 1, "type": "complete"}]})
        self.assertEqual(fc._parse_json_body(b'{"env":{}}'), {"env": {}})
        self.assertEqual(fc._parse_json_body(b""), {})
