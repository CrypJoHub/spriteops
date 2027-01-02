import datetime as dt
import os
import tempfile
import unittest

os.environ.setdefault("SPRITEOPS_DATA", tempfile.mkdtemp())
os.environ["SPRITEOPS_KEYLESS_BRAIN"] = "0"
from spriteops import core

NOW = dt.datetime(2026, 12, 29, 10, 11, tzinfo=core.WAT)


def gh(commits=0, pushed="2026-12-28T12:51:57Z"):
    return {
        "repo": "CrypJoHub/spriteops", "source": "public GitHub",
        "branch": "main", "private": False, "pushed_at": pushed,
        "updated_at": pushed, "open_issues": 0,
        "commits": [{"sha": "abc1234", "date": "2026-12-28T23:30:00Z",
                     "message": "After Lagos midnight"}] * commits,
        "latest_commit": {"sha": "32fe9ec", "date": pushed,
                          "message": "Delete tts.py"},
        "prs": {"created": 0, "updated": 0, "closed": 0},
        "issues": {"created": 0, "updated": 0, "closed": 0},
    }


class RepoReport(unittest.TestCase):
    def report(self, q="what changed in the SpriteOps repo today?", **kw):
        kw.setdefault("now", NOW)
        kw.setdefault("github_data", gh())
        kw.setdefault("file_mtimes", {})
        kw.setdefault("can_global", True)
        kw.setdefault("checkpoint_data", [
            {"id": "v16", "created_at": "2026-12-29T08:56:30Z",
             "comment": "pre draft-memory fix"}])
        return core.repo_report("CrypJoHub/spriteops", q, **kw)

    def test_lagos_period_boundaries(self):
        start, end, label = core._report_period("today", NOW)
        self.assertEqual(label, "today")
        self.assertEqual(start.isoformat(), "2026-12-29T00:00:00+01:00")
        self.assertEqual(end.isoformat(), "2026-12-30T00:00:00+01:00")
        start, end, label = core._report_period("yesterday", NOW)
        self.assertEqual(start.date().isoformat(), "2026-12-28")
        self.assertEqual(end.date().isoformat(), "2026-12-29")
        start, end, label = core._report_period("this week", NOW)
        self.assertEqual(start.date().isoformat(), "2026-12-28")  # Monday
        self.assertEqual(label, "this week")

    def test_zero_github_but_live_changed_is_unsynced_not_zero(self):
        r = self.report()
        self.assertIn("GitHub (public GitHub, branch main): 0 commit(s)", r)
        self.assertIn("Latest GitHub push 28 Dec 2026 13:51 WAT", r)
        self.assertIn("Live Sprite app: changed in this period", r)
        self.assertIn("Axill design", r)
        self.assertIn("WorkOS multi-user workspace", r)
        self.assertIn("1 Fly checkpoint(s) created (v16)", r)
        self.assertIn("Watch scan", r)
        self.assertIn("issues/PRs only, not commits or live deploys", r)
        self.assertIn("GitHub is unsynced with the live app", r)
        self.assertIn("Public repo sync is pending", r)
        self.assertNotIn("No changes since last wake", r)

    def test_yesterday_counts_github_and_live_separately(self):
        data = gh(commits=34, pushed="2026-12-28T12:51:57Z")
        r = self.report("what changed in the SpriteOps repo yesterday?",
                        github_data=data)
        self.assertIn("yesterday (28 Dec 2026, Africa/Lagos)", r)
        self.assertIn("34 commit(s)", r)
        self.assertIn("public GitHub repo published/cleaned", r)

    def test_github_unavailable_is_not_zero(self):
        orig = core._fetch_repo_github
        core._fetch_repo_github = lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("GitHub HTTP 404"))
        try:
            r = core.repo_report("CrypJoHub/spriteops", "today", now=NOW,
                                 file_mtimes={}, checkpoint_data=[], can_global=True)
        finally:
            core._fetch_repo_github = orig
        self.assertIn("GitHub: unavailable (GitHub HTTP 404)", r)
        self.assertIn("not reporting that as zero", r)
        self.assertIn("Live Sprite app: changed", r)

    def test_ask_routing_anonymous_and_followup(self):
        orig = core.repo_report
        calls = []
        core.repo_report = lambda repo, q, user=None, can_global=False, **kw: (
            calls.append((repo, q, can_global)) or
            f"Report on {repo}: GitHub 0 commits; live changed; sync pending.")
        try:
            r = core.ask("what changed in the SpriteOps repo today?",
                         actor_role="anonymous")
            self.assertEqual(r["action"], "repo_report")
            self.assertIn("live changed", r["answer"])
            r = core.ask("how many commits in CrypJoHub/spriteops today?",
                         actor_role="anonymous")
            self.assertEqual(r["action"], "repo_report")
            hist = [{"role": "user", "text": "report on CrypJoHub/spriteops"},
                    {"role": "assistant", "text": "Report on CrypJoHub/spriteops"}]
            before = len(calls)
            r = core.ask("and yesterday?", history=hist, actor_role="anonymous")
            self.assertNotEqual(r["action"], "repo_report")
            self.assertEqual(len(calls), before)
        finally:
            core.repo_report = orig

    def test_owner_report_runs_watch_scan_and_labels_it(self):
        orig_report, orig_watch = core.repo_report, core.watch
        core.repo_report = lambda repo, q, user=None, can_global=False, **kw: (
            "GitHub: 0 commits. Live Sprite app: changed. Sync pending.")
        core.watch = lambda repo, source="manual": {
            "mode": "sprites-connector",
            "diff": {"new": [], "changed": [], "closed": [], "gone": []}}
        try:
            r = core.ask("report on SpriteOps repo changes today",
                         {"login": "CrypJoHub", "token": "x"},
                         actor_role="owner")
        finally:
            core.repo_report, core.watch = orig_report, orig_watch
        self.assertEqual(r["action"], "repo_report")
        self.assertIn("Watch scan just ran", r["answer"])
        self.assertIn("0 issue/PR change(s)", r["answer"])

    def test_digest_and_brain_tool_labels(self):
        digest = core.make_digest(
            "CrypJoHub/spriteops", [],
            {"new": [], "changed": [], "closed": [], "gone": []},
            "sprites-connector")
        self.assertIn("No issue/PR changes since last wake", digest)
        self.assertIn("does not measure commits or live deploys", digest)
        out = core._run_tool("get_state", {}, None, actor_role="anonymous")
        self.assertIn("watchlist", out)


if __name__ == "__main__":
    unittest.main()
