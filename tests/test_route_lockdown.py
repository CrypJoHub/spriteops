"""Route lock-down role matrix: anonymous / viewer / member / owner.

Anonymous: read-only state + ask. Signed-in members: workspace-scoped
actions, build plan, TTS. Owner GitHub: global actions. Webhook: secret.
"""
import hashlib, hmac, json, os, sys, tempfile, threading, unittest
import urllib.error, urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("SPRITEOPS_DATA",
                      tempfile.mkdtemp(prefix="spriteops-lock-test-"))
os.environ.setdefault("SPRITEOPS_SECRET", "test-secret-lockdown")
os.environ["SPRITEOPS_KEYLESS_BRAIN"] = "0"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from spriteops import core, flycontrol, workos_auth, workspace  # noqa: E402
from spriteops.server import H  # noqa: E402

OWNER_ROUTES = [
    ("/api/watch", {"repo": "octo/hello"}),
    ("/api/tick", {}),
    ("/api/hackathon", {"repo": "octo/hello", "name": "x"}),
    ("/api/watchlist", {"repo": "octo/lock-probe"}),
    ("/api/repro", {"name": "probe", "script": "print('ok')"}),
    ("/api/patch", {"title": "t", "before": "a", "after": "b"}),
    ("/api/flow", {"repo": "octo/hello", "enabled": False}),
    ("/api/flow/run", {"repo": "octo/hello"}),
    ("/api/dispatch/decide", {"id": 999999, "approve": False}),
    ("/api/build/execute", {"request": "build a hello page"}),
    ("/api/sleep", {}),
]


def _workos_cookie(uid, email):
    sid = workos_auth.create_session(
        {"user": {"id": uid, "email": email, "first_name": "Test",
                  "last_name": "User"}})
    return f"{workos_auth.SESSION_COOKIE}={sid}"


class RouteLockdown(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        owner_sid = core.create_session(flycontrol.OWNER, "owner-token")
        cls.owner = {"Cookie": f"spriteops_session={owner_sid}"}
        # Workspace owner invites a viewer and a member.
        ws_owner = {"id": "lock_ws_owner", "email": "wsowner@example.com",
                    "name": "Ws Owner"}
        ws, _ = workspace.ensure_workspace(ws_owner)
        cls.ws_id = ws["id"]
        workspace.invite(ws_owner, "lockviewer@example.com", "viewer",
                         cls.ws_id)
        workspace.invite(ws_owner, "lockmember@example.com", "member",
                         cls.ws_id)
        cls.viewer = {"Cookie": _workos_cookie("lock_viewer",
                                               "lockviewer@example.com")}
        cls.member = {"Cookie": _workos_cookie("lock_member",
                                               "lockmember@example.com")}

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def req(self, method, path, body=None, headers=None, raw=None):
        data = raw if raw is not None else (
            json.dumps(body).encode() if body is not None else None)
        r = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data, method=method,
            headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(r, timeout=20) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_anonymous_read_only_and_ask(self):
        code, _ = self.req("GET", "/api/state")
        self.assertEqual(code, 200)
        code, body = self.req("POST", "/api/ask", {"question": "hello"})
        self.assertEqual(code, 200)
        self.assertIn("answer", json.loads(body))
        for path, body in OWNER_ROUTES:
            code, _ = self.req("POST", path, body)
            self.assertEqual(code, 401, path)
        # Build plan is plan-only (no execution/owner data), same as Ask.
        code, body = self.req("POST", "/api/build/plan",
                              {"request": "build a page"})
        self.assertEqual(code, 200)
        self.assertIn("plan", json.loads(body))
        for path, body in [("/api/tts", {"text": "hi"}),
                           ("/api/workspace", {"action": "watch_add",
                                                "repo": "octo/hello"})]:
            code, _ = self.req("POST", path, body)
            self.assertEqual(code, 401, path)
        code, _ = self.req("GET", "/api/tts?text=hi")
        self.assertEqual(code, 401)
        code, _ = self.req("GET", "/api/workspace")
        self.assertEqual(code, 401)

    def test_anonymous_ask_cannot_mutate(self):
        for q in ("sleep now", "add octo/evil to watch",
                  "run a repro", "scan octo/hello",
                  "build me a landing page for a bakery"):
            code, body = self.req("POST", "/api/ask", {"question": q})
            self.assertEqual(code, 200, q)
            ans = json.loads(body)["answer"].lower()
            self.assertTrue("owner-only" in ans or "read-only" in ans
                            or "nothing was built" in ans, (q, ans))
        repos = [w["repo"] for w in core.state({"role":"owner"})["watchlist"]]
        self.assertNotIn("octo/evil", repos)

    def test_viewer_and_member_global_denied_workspace_scoped(self):
        for headers in (self.viewer, self.member):
            for path, body in OWNER_ROUTES:
                code, _ = self.req("POST", path, body, headers)
                if path == "/api/watchlist":
                    # Member Manual Wake/watchlist are workspace-scoped now:
                    # never global, and no owner connector/data is used.
                    self.assertNotEqual(code, 403, path)
                else:
                    self.assertEqual(code, 403, path)
            # Signed-in: plan + TTS gate passes (empty TTS then 400s).
            code, _ = self.req("POST", "/api/build/plan",
                               {"request": "build a hello page"}, headers)
            self.assertEqual(code, 200)
            code, _ = self.req("POST", "/api/tts", {"text": ""}, headers)
            self.assertEqual(code, 400)
        # Viewer watch request goes to approvals, not the watchlist.
        code, body = self.req("POST", "/api/workspace",
                              {"action": "watch_add", "repo": "octo/viewer-x",
                               "workspace_id": self.ws_id}, self.viewer)
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body).get("pending_approval"))
        # Member adds directly in the workspace.
        code, body = self.req("POST", "/api/workspace",
                              {"action": "watch_add", "repo": "octo/member-x",
                               "workspace_id": self.ws_id}, self.member)
        self.assertEqual(code, 200)
        repos = [w["repo"] for w in json.loads(body)["watchlist"]]
        self.assertIn("octo/member-x", repos)
        self.assertNotIn("octo/viewer-x", repos)

    def test_owner_global_actions_work(self):
        for path, body in OWNER_ROUTES:
            code, resp = self.req("POST", path, body, self.owner)
            self.assertNotIn(code, (401, 403), (path, code, resp[:200]))
        code, body = self.req("POST", "/api/ask",
                              {"question": "build me a landing page for a bakery"},
                              self.owner)
        self.assertEqual(code, 200)
        self.assertIn("/builds/", json.loads(body)["answer"])

    def test_webhook_secret(self):
        raw = json.dumps({"repository": {"full_name": "octo/hello"}}).encode()
        saved = os.environ.pop("SPRITEOPS_WEBHOOK_SECRET", None)
        try:
            code, _ = self.req("POST", "/api/webhook", raw=raw)
            self.assertEqual(code, 503)  # fail closed until configured
            os.environ["SPRITEOPS_WEBHOOK_SECRET"] = "lock-secret"
            code, _ = self.req("POST", "/api/webhook", raw=raw)
            self.assertEqual(code, 401)
            sig = "sha256=" + hmac.new(b"lock-secret", raw,
                                        hashlib.sha256).hexdigest()
            code, _ = self.req("POST", "/api/webhook", raw=raw,
                               headers={"X-Hub-Signature-256": sig})
            self.assertNotIn(code, (401, 503))  # auth passed; watch may fail
            code, _ = self.req(
                "POST", "/api/webhook", raw=raw,
                headers={"X-SpriteOps-Webhook-Secret": "lock-secret"})
            self.assertNotIn(code, (401, 503))
        finally:
            os.environ.pop("SPRITEOPS_WEBHOOK_SECRET", None)
            if saved is not None:
                os.environ["SPRITEOPS_WEBHOOK_SECRET"] = saved


if __name__ == "__main__":
    unittest.main()
