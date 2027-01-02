"""Regression tests from the 2026-12-29 full API sweep.

Covers: POST query strings, bad Content-Length, non-object bodies, HEAD,
tick continuing past a failing repo, invalid-repo validation before fetch,
and type-confused fields returning clean errors instead of raw TypeErrors.
"""
import hashlib, hmac, json, os, socket, sys, tempfile, threading, unittest
import urllib.error, urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("SPRITEOPS_DATA", tempfile.mkdtemp())
os.environ["SPRITEOPS_KEYLESS_BRAIN"] = "0"  # tests never call live LLM endpoints
os.environ.setdefault("SPRITEOPS_SECRET", "test-secret-robustness")
os.environ["SPRITEOPS_WEBHOOK_SECRET"] = "test-webhook-secret"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from spriteops import builder, core, flycontrol
from spriteops.server import H


class CoreRobustness(unittest.TestCase):
    def test_invalid_repo_rejected_before_fetch(self):
        for bad in ("", "nope", "../../etc", "a/b/c", 123, None):
            with self.assertRaises(ValueError):
                core.watch(bad)
            with self.assertRaises(ValueError):
                core.add_watch(bad)
            with self.assertRaises(ValueError):
                core.run_flow(bad)

    def test_type_confused_fields(self):
        with self.assertRaises(ValueError):
            core.run_repro(123, "print(1)")
        with self.assertRaises(ValueError):
            core.run_repro("x", 123)
        self.assertNotEqual(core.phase()["name"], "repro")  # not left stuck
        self.assertIn("diff", core.draft_patch(123, 1, 2))
        self.assertIn("answer", core.ask(123))
        self.assertIn("answer", core.ask("hello", confidence="high", history="nope"))
        h = core.save_hackathon({"repo": "octo/hello", "name": 123,
                                 "checklist": ["plain", {"label": "obj", "done": True}]})
        self.assertEqual([c["label"] for c in h["checklist"]], ["plain", "obj"])
        f = core.save_flow({"repo": "octo/hello", "steps": "all",
                            "destinations": ["slack", {"id": "bip", "target": ""}]})
        self.assertEqual([d["id"] for d in f["destinations"]], ["bip"])
        self.assertEqual(core.plan_build(123)["plan"]["request"], "")
        with self.assertRaises(ValueError):
            core.execute_build("build a page", files="notdict")

    def test_dispatch_creation_logs_event_without_lock_delay(self):
        import time
        flow = {"destinations": [{"id": "bip", "target": ""},
                                 {"id": "slack", "target": "C1"}]}
        t = time.time()
        made = core._create_dispatches(flow, 1, "octo/hello", "digest", ["post"])
        self.assertLess(time.time() - t, 4)  # was 5s lock timeout per dispatch
        self.assertEqual(len(made), 2)
        events = [e for e in core.state({"role":"owner"})["events"] if e["kind"] == "dispatch"]
        self.assertTrue(any(f"#{made[0]}" in e["detail"] for e in events))

    def test_scaffold_cannot_escape_build_dir(self):
        root = Path(tempfile.mkdtemp())
        made = builder.scaffold(root, {"name": "x"},
                                {"../evil.html": "x", "ok.html": "y", "": "z"})
        self.assertEqual(made["files"], ["ok.html"])
        self.assertFalse((root / "builds" / "evil.html").exists())


class HttpRobustness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def req(self, method, path, body=None, raw=None, headers=None):
        data = raw if raw is not None else (
            json.dumps(body).encode() if body is not None else None)
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}",
                                   data=data, method=method,
                                   headers={"Content-Type": "application/json",
                                            **(headers or {})})
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_post_query_string_routes(self):
        code, body = self.req("POST", "/api/ask?x=1", {"question": "hello"})
        self.assertEqual(code, 200)
        self.assertIn("answer", json.loads(body))

    def test_non_object_and_malformed_bodies(self):
        for raw in (b"[1,2]", b'"hi"', b"{not json"):
            code, body = self.req("POST", "/api/ask", raw=raw)
            self.assertEqual(code, 400)
            self.assertIn("error", json.loads(body))

    def test_webhook_repository_type(self):
        raw = json.dumps({"repository": "octo/hello"}).encode()
        sig = "sha256=" + hmac.new(b"test-webhook-secret", raw,
                                    hashlib.sha256).hexdigest()
        code, body = self.req("POST", "/api/webhook", raw=raw,
                              headers={"X-Hub-Signature-256": sig})
        self.assertEqual(code, 400)
        self.assertIn("repository.full_name", json.loads(body)["error"])

    def test_head_health(self):
        code, body = self.req("HEAD", "/health")
        self.assertEqual(code, 200)
        self.assertEqual(body, b"")

    def test_bad_content_length_answered_not_hung(self):
        for cl in (b"-1", b"999999999", b"abc"):
            s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            s.settimeout(5)
            s.sendall(b"POST /api/ask HTTP/1.1\r\nHost: x\r\nContent-Length: "
                      + cl + b"\r\n\r\n{}")
            resp = s.recv(200).decode(errors="replace")
            s.close()
            self.assertIn("HTTP/1.0 4", resp)

    def test_tick_continues_past_failing_repo(self):
        core.add_watch("octo/tick-one")
        core.add_watch("octo/tick-two")
        sid = core.create_session(flycontrol.OWNER, "test-token")
        code, body = self.req("POST", "/api/tick", {},
                              headers={"Cookie": f"spriteops_session={sid}"})
        self.assertEqual(code, 200)
        results = json.loads(body)["results"]
        ticked = {r["repo"] for r in results}
        self.assertTrue({"octo/tick-one", "octo/tick-two"} <= ticked)
        # No connector in tests: each repo reports its own error, none abort.
        for r in results:
            if r["repo"].startswith("octo/tick-"):
                self.assertIn("error", r)


if __name__ == "__main__":
    unittest.main()
