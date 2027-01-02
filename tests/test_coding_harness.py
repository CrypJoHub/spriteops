"""Coding harness: patch validation, context filtering, brain parsing."""
import os, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SPRITEOPS_SECRET", "test-secret-coding")
from spriteops import coding_harness as ch  # noqa: E402


class CodingHarnessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = ch.WORK
        ch.WORK = Path(self.tmp.name)
        (ch.WORK / "README.md").write_text("# hi\n")
        (ch.WORK / ".env").write_text("TOKEN=abc\n")
        (ch.WORK / "app.py").write_text("x = 1\n")

    def tearDown(self):
        ch.WORK = self.old
        self.tmp.cleanup()

    def test_valid_patch(self):
        out = ch.validate_patch(
            {"summary": "s", "files": [
                {"path": "docs/note.md", "content": "# note\n"},
                {"path": "app.py", "content": "x = 2\n"}]},
            {"README.md", "app.py"})
        self.assertEqual([r for r, _ in out], ["docs/note.md", "app.py"])

    def test_rejects_traversal_secret_binary_oversize(self):
        tracked = {"README.md", "app.py"}
        for bad in ("../evil.py", "/etc/passwd", ".env", "keys/id_rsa",
                    "img.png", ".git/config"):
            with self.assertRaises(ValueError, msg=bad):
                ch.validate_patch({"files": [{"path": bad, "content": "x"}]},
                                  tracked)
        with self.assertRaises(ValueError):
            ch.validate_patch({"files": [{"path": "a.md",
                                          "content": "x" * 20001}]}, tracked)
        with self.assertRaises(ValueError):
            ch.validate_patch({"files": [{"path": "a.md",
                                          "content": "Bearer abcdefghijklmnop"}]},
                              tracked)
        with self.assertRaises(ValueError):
            ch.validate_patch({"files": [{"path": f"f{i}.md", "content": "x"}
                                         for i in range(6)]}, tracked)

    def test_symlink_refused(self):
        (ch.WORK / "link.md").symlink_to(ch.WORK / "README.md")
        with self.assertRaises(ValueError):
            ch.validate_patch({"files": [{"path": "link.md", "content": "x"}]},
                              {"link.md"})

    def test_context_excludes_secrets(self):
        tree, body, chosen = ch.repo_context(
            "update readme", ["README.md", ".env", "app.py"])
        self.assertIn("README.md", chosen)
        self.assertNotIn(".env", chosen)
        self.assertNotIn("TOKEN=abc", body)

    def test_parse_fenced_json(self):
        data = ch.parse_brain_json('```json\n{"summary":"s","files":[]}\n```')
        self.assertEqual(data["summary"], "s")

    def test_parse_literal_newlines_in_content(self):
        data = ch.parse_brain_json(
            '{"summary":"s","files":[{"path":"a.md","content":"line1\nline2"}]}'
            .replace("\\n", "\n"))
        self.assertIn("line1", data["files"][0]["content"])

    def test_parse_delimited_patch(self):
        data = ch.parse_patch_text(
            "SUMMARY: add note\nFILE: docs/note.md\n<<<CONTENT\n"
            "# Note\nHe said \"hi\"\nCONTENT>>>\n")
        self.assertEqual(data["files"][0]["path"], "docs/note.md")
        self.assertIn('# Note', data["files"][0]["content"])

    def test_salvage_malformed_json_patch(self):
        data = ch.parse_patch_text(
            '{"summary":"s","files":[{"path":"docs/a.md",'
            '"content":"# A\nHe said "hi"\n"}]}')
        self.assertEqual(data["files"][0]["path"], "docs/a.md")
        self.assertIn("# A", data["files"][0]["content"])

    def test_brain_rate_limit_honest(self):
        import urllib.error
        err = urllib.error.HTTPError("u", 429, "slow", {}, None)
        with mock.patch.object(ch.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(RuntimeError) as cm:
                ch.brain_patch("task", "acme/app", "README.md", "ctx")
        self.assertIn("rate-limited", str(cm.exception))

    def test_emit_result_not_truncated(self):
        # log() truncates to 1000 chars; the result JSON must not go
        # through it or the parent stores an empty diff.
        import contextlib, io, json as _json
        big = "+x" * 2000
        with mock.patch.object(ch, "run_cmd", return_value=(0, big)):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                ch.emit_result("s", ["a.patch"])
        line = buf.getvalue().strip()
        self.assertTrue(line.startswith("SPRITEOPS_RESULT "))
        self.assertEqual(_json.loads(line[17:])["diff"], big)

    def test_command_allowlist(self):
        with self.assertRaises(ValueError):
            ch.run_cmd(["rm", "-rf", "/"])

    def test_parse_truncated_json_reply(self):
        # Live failure 2027-01-02: 380-char Pollinations reply, JSON
        # parse died at char 378 (closing brackets never arrived).
        data = ch.parse_patch_text(
            '{"summary":"add comment","files":[{"path":"index.html",'
            '"content":"<!-- hi -->\\n<html></html>"')
        self.assertEqual(data["files"][0]["path"], "index.html")
        self.assertIn("<!-- hi -->", data["files"][0]["content"])

    def test_brain_parse_failure_retries_same_provider(self):
        import io, json as _json
        replies = [
            {"choices": [{"message": {"content": "not a patch at all"}}]},
            {"choices": [{"message": {"content":
                "SUMMARY: add comment\nFILE: index.html\n<<<CONTENT\n"
                "<!-- hi -->\n<html></html>\nCONTENT>>>\n"}}]},
        ]
        def fake_open(req, timeout=0):
            return io.BytesIO(_json.dumps(replies.pop(0)).encode())
        with mock.patch.object(ch.urllib.request, "urlopen", fake_open):
            name, data = ch.brain_patch("task", "acme/app", "index.html",
                                        "ctx")
        self.assertEqual(name, "pollinations")
        self.assertEqual(data["files"][0]["path"], "index.html")


if __name__ == "__main__":
    unittest.main()
