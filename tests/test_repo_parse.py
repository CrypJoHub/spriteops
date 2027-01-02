import os, sys, tempfile, unittest
from pathlib import Path
os.environ["SPRITEOPS_DATA"] = tempfile.mkdtemp()
os.environ["SPRITEOPS_KEYLESS_BRAIN"] = "0"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from spriteops import core

class RepoParse(unittest.TestCase):
    def test_dropdown_label_suffix_stripped(self):
        # Exact label from the Watchlist dropdown (2027-01-02 bug).
        self.assertEqual(
            core.normalize_repo("sethmqn/spriteops-test-website-x7q9 · 0 open"),
            "sethmqn/spriteops-test-website-x7q9")
        self.assertEqual(core.normalize_repo("sethmqn/Octra · private · 3 open"),
                         "sethmqn/Octra")
    def test_add_watch_accepts_label_stores_clean(self):
        self.assertEqual(core.add_watch("sethmqn/Octra · 0 open"), "sethmqn/Octra")
    def test_urls_and_junk(self):
        self.assertEqual(core.normalize_repo("https://github.com/CrypJoHub/aegis-stream"),
                         "CrypJoHub/aegis-stream")
        for bad in ["No repos match", "Loading your repos…", "", None, 123, "a/b/c"]:
            self.assertEqual(core.normalize_repo(bad), "")
    def test_frontend_parse_repo_wired(self):
        html = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text()
        self.assertIn("const parseRepo=", html)
        self.assertIn("parseRepo(sel&&sel.value)", html)  # Add falls back to dropdown
        self.assertIn("parseRepo(document.getElementById('sbxRepo').value)", html)

if __name__ == "__main__":
    unittest.main()
