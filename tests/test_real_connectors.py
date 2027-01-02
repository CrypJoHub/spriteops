import io, json, os, sys, tempfile, unittest, urllib.error
from unittest import mock

os.environ.setdefault("SPRITEOPS_SECRET", "test-secret-for-encryption")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from spriteops import connectors_real as real, core


class FakeResp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False


class RealConnectors(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        core.DATA = core.Path(self.tmp.name)
        core.DB = core.DATA / "t.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_valid_key_connects_per_user_only(self):
        body = json.dumps({"name": "alice"}).encode()
        with mock.patch.object(real.urllib.request, "urlopen",
                               return_value=FakeResp(body)):
            r = core.connect_api_key("ws:alice", "huggingface", "hf_" + "x" * 20)
        self.assertEqual(r["account"], "alice")
        self.assertIn("huggingface", core.connector_connections("ws:alice"))
        self.assertNotIn("huggingface", core.connector_connections("ws:bob"))
        self.assertEqual(core.connector_connections("owner"), {})

    def test_invalid_key_rejected_not_stored(self):
        err = urllib.error.HTTPError("u", 401, "unauthorized", {}, None)
        with mock.patch.object(real.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(ValueError):
                core.connect_api_key("ws:alice", "openai", "sk-" + "x" * 20)
        self.assertNotIn("openai", core.connector_connections("ws:alice"))

    def test_unwired_provider_refused(self):
        with self.assertRaises(ValueError):
            real.validate_api_key("snowflake", "x" * 30)

    def test_slack_ok_flag_checked(self):
        body = json.dumps({"ok": False, "error": "invalid_auth"}).encode()
        with mock.patch.object(real.urllib.request, "urlopen",
                               return_value=FakeResp(body)):
            with self.assertRaises(ValueError):
                real.validate_api_key("slack", "xoxb-" + "x" * 20)

    def test_oauth_unconfigured_honest(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GITLAB_OAUTH_CLIENT_ID", None)
            os.environ.pop("GITLAB_OAUTH_CLIENT_SECRET", None)
            self.assertFalse(real.oauth_configured("gitlab"))


if __name__ == "__main__":
    unittest.main()
