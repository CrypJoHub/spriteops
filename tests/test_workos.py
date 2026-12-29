import base64, json, os, tempfile, time, unittest
from unittest import mock

os.environ["SPRITEOPS_DATA"] = tempfile.mkdtemp(prefix="spriteops-workos-test-")
os.environ["SPRITEOPS_SECRET"] = "test-secret-for-workos"
os.environ["WORKOS_CLIENT_ID"] = "client_test123"
os.environ["WORKOS_API_KEY"] = "sk_test_dummy"

from spriteops import core, flycontrol, server, workos_auth  # noqa: E402


def fake_jwt(claims):
    enc = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")
    return enc(b'{"alg":"none"}') + "." + enc(json.dumps(claims).encode()) + ".sig"


class WorkOSTest(unittest.TestCase):
    def test_authorization_url(self):
        url = workos_auth.authorization_url("state123", "sign-up")
        self.assertIn("api.workos.com/user_management/authorize?", url)
        self.assertIn("client_id=client_test123", url)
        self.assertIn("provider=authkit", url)
        self.assertIn("response_type=code", url)
        self.assertIn("screen_hint=sign-up", url)
        self.assertIn("auth%2Fworkos%2Fcallback", url)

    def test_configured_gate(self):
        self.assertTrue(workos_auth.configured())
        with mock.patch.dict(os.environ, {"WORKOS_API_KEY": ""}):
            self.assertFalse(workos_auth.configured())

    def test_session_lifecycle_and_logout(self):
        auth = {"user": {"id": "user_1", "email": "seth@example.com",
                         "first_name": "Seth", "last_name": "Man"},
                "access_token": fake_jwt({"sid": "session_abc",
                                          "exp": time.time() + 3600}),
                "refresh_token": "refresh_dummy"}
        sid = workos_auth.create_session(auth)
        user = workos_auth.session_user(sid)
        self.assertEqual(user["email"], "seth@example.com")
        self.assertEqual(user["name"], "Seth Man")
        url = workos_auth.logout(sid)
        self.assertIn("sessions/logout?session_id=session_abc", url)
        self.assertIsNone(workos_auth.session_user(sid))

    def test_session_refresh_and_expiry(self):
        auth = {"user": {"id": "user_2", "email": "refresh@example.com",
                         "first_name": "Re", "last_name": "Fresh"},
                "access_token": fake_jwt({"sid": "session_old",
                                          "exp": time.time() - 60}),
                "refresh_token": "refresh_old"}
        sid = workos_auth.create_session(auth)
        renewed = {"user": auth["user"],
                   "access_token": fake_jwt({"sid": "session_new",
                                             "exp": time.time() + 3600}),
                   "refresh_token": "refresh_new"}
        with mock.patch.object(workos_auth, "_authenticate",
                               return_value=renewed) as auth_mock:
            user = workos_auth.session_user(sid)
        self.assertEqual(user["email"], "refresh@example.com")
        self.assertEqual(auth_mock.call_args[0][0]["grant_type"],
                         "refresh_token")
        # 30-day session cap: backdate creation, session must die.
        c = workos_auth._db()
        c.execute("UPDATE workos_sessions SET created=? WHERE id=?",
                  (time.time() - workos_auth.SESSION_TTL - 1, sid))
        c.commit(); c.close()
        self.assertIsNone(workos_auth.session_user(sid))

    def test_logout_unknown_session(self):
        self.assertIsNone(workos_auth.logout(None))
        self.assertIsNone(workos_auth.logout("no-such-session"))

    def test_exchange_code_payload(self):
        captured = {}

        class Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b"{}"

        def fake_urlopen(req, timeout=0):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data)
            return Resp()

        with mock.patch("urllib.request.urlopen", fake_urlopen), \
             mock.patch("json.load", return_value={"user": {"id": "u"}}):
            workos_auth.exchange_code("code123", "192.0.2.1", "UA")
        self.assertTrue(captured["url"].endswith("/user_management/authenticate"))
        self.assertEqual(captured["body"]["grant_type"], "authorization_code")
        self.assertEqual(captured["body"]["code"], "code123")
        self.assertEqual(captured["body"]["client_id"], "client_test123")


class WorkOSSetupTest(unittest.TestCase):
    def setUp(self):
        self.setup_file = core.DATA / server.WORKOS_SETUP_FILE
        self.setup_file.unlink(missing_ok=True)

    def tearDown(self):
        self.setup_file.unlink(missing_ok=True)

    def arm(self, token="one-time-token", exp=None):
        import hashlib
        self.setup_file.write_text(json.dumps({
            "sha256": hashlib.sha256(token.encode()).hexdigest(),
            "exp": exp if exp is not None else time.time() + 3600,
            "attempts": 0}))

    def test_setup_dormant_without_arm(self):
        self.assertFalse(server._workos_setup_authorized("one-time-token", None))
        self.assertFalse(server._workos_setup_authorized("", None))

    def test_setup_token_and_expiry(self):
        self.arm()
        self.assertTrue(server._workos_setup_authorized("one-time-token", None))
        self.assertFalse(server._workos_setup_authorized("wrong", None))
        self.arm(exp=time.time() - 1)
        self.assertFalse(server._workos_setup_authorized("one-time-token", None))

    def test_setup_owner_session_authorized(self):
        # Owner session alone opens the form; no arming file needed.
        self.assertTrue(server._workos_setup_authorized(
            "", {"login": flycontrol.OWNER}))
        self.assertFalse(server._workos_setup_authorized(
            "", {"login": "someone-else"}))
        self.arm()
        self.assertTrue(server._workos_setup_authorized(
            "", {"login": flycontrol.OWNER}))

    def test_setup_owner_post_needs_csrf(self):
        owner = {"login": flycontrol.OWNER}
        csrf = server._workos_setup_csrf("owner-sid")
        self.assertTrue(server._workos_setup_post_authorized(
            csrf, owner, "owner-sid"))
        # Bare owner cookie / wrong-session token cannot submit.
        self.assertFalse(server._workos_setup_post_authorized(
            "", owner, "owner-sid"))
        self.assertFalse(server._workos_setup_post_authorized(
            csrf, owner, "other-sid"))
        # Armed one-time token still submits without a session.
        self.arm()
        self.assertTrue(server._workos_setup_post_authorized(
            "one-time-token", None, None))

    def test_setup_attempt_cap_disarms(self):
        self.arm()
        for _ in range(server.WORKOS_SETUP_MAX_ATTEMPTS):
            server._workos_setup_burn_attempt()
        self.assertFalse(self.setup_file.exists())

    def test_set_workos_env_validation(self):
        with self.assertRaises(flycontrol.FlyError):
            flycontrol.set_workos_env("not-a-client", "sk_dummy123456")
        with self.assertRaises(flycontrol.FlyError):
            flycontrol.set_workos_env("client_dummy123", "not-a-key")

    def test_set_workos_env_merges_and_preserves(self):
        state = {"env": {"KEEP_ME": "1", "WORKOS_CLIENT_ID": "client_old123"}}

        def fake_raw(method, path, body=None, timeout=25):
            if method == "GET":
                return {"name": "http", "cmd": "python3", "args": [],
                        "dir": "/home/sprite/app", "http_port": 8080,
                        "env": dict(state["env"])}
            state["env"] = dict(body["env"])
            return {"ok": True}

        with mock.patch.object(flycontrol, "_raw_api", fake_raw):
            result = flycontrol.set_workos_env("client_new123456",
                                               "sk_newdummy123456")
        self.assertTrue(result["updated"])
        self.assertEqual(result["env_keys_set"],
                         ["WORKOS_API_KEY", "WORKOS_CLIENT_ID"])
        self.assertEqual(state["env"]["KEEP_ME"], "1")
        self.assertEqual(state["env"]["WORKOS_CLIENT_ID"], "client_new123456")
        self.assertNotIn("sk_newdummy123456", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
