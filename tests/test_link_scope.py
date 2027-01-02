"""Link selection is exact-repo and per-user for everyone.

Regression for the mislinked draft code link, generalized: a draft /
what's-left / hackathon / sandbox answer must derive its repo, demo
and deadline from that actor's own selected repo (exact owner/name),
never another repo's or another user's row, and must ask when the
selection is ambiguous or missing.
"""
import os, tempfile, time, unittest

os.environ.setdefault("SPRITEOPS_DATA",
                      tempfile.mkdtemp(prefix="spriteops-link-test-"))
os.environ.setdefault("SPRITEOPS_SECRET", "test-secret-link-scope")
os.environ["SPRITEOPS_KEYLESS_BRAIN"] = "0"

from spriteops import core, sandboxes  # noqa: E402

CHECK = [{"label": "Code link ready", "done": True},
         {"label": "Demo recorded", "done": False},
         {"label": "Submitted", "done": False}]


def ident(ws, role="member", login=""):
    return {"scope": ws, "workspace_id": ws, "workspace_role": role,
            "actor_id": ws + "-user", "github_login": login,
            "github_connected": bool(login)}


class LinkScope(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Global/owner rows, incl. the historical mislink shape.
        core.save_hackathon({"repo": "CrypJoHub/aegis-stream",
                             "name": "Fly.io Hack-mas",
                             "deadline": "2027-01-02T09:00",
                             "demo_url": "https://spriteops-cal6v.sprites.app",
                             "checklist": CHECK})
        core.save_hackathon({"repo": "CrypJoHub/spriteops",
                             "name": "Fly.io Hack-mas",
                             "deadline": "2027-01-02T09:00",
                             "demo_url": "https://spriteops-cal6v.sprites.app",
                             "checklist": CHECK})
        # Workspace A: two similar repos. Workspace B: same bare name.
        c = core.db()
        for ws, repo in (("ws_a", "alice/app"), ("ws_a", "alice/app-2"),
                         ("ws_b", "bob/app"), ("ws_c", "carol/thing")):
            c.execute("INSERT OR IGNORE INTO workspace_watchlist"
                      " VALUES(?,?,?,?)", (ws, repo, "u", time.time()))
        c.commit(); c.close()
        core.save_workspace_hackathon("ws_a", {
            "repo": "alice/app", "name": "Alice Hack",
            "deadline": "2027-02-01T10:00",
            "demo_url": "https://alice-app.example.com",
            "checklist": CHECK})
        core.save_workspace_hackathon("ws_b", {
            "repo": "bob/app", "name": "Bob Hack",
            "deadline": "2027-03-01T10:00",
            "demo_url": "https://bob-app.example.com",
            "checklist": CHECK})
        # Same exact repo, two workspaces: separate rows.
        core.save_workspace_hackathon("ws_a", {
            "repo": "shared/tool", "name": "A Tool",
            "demo_url": "https://a-tool.example.com",
            "checklist": CHECK})
        core.save_workspace_hackathon("ws_b", {
            "repo": "shared/tool", "name": "B Tool",
            "demo_url": "https://b-tool.example.com",
            "checklist": CHECK})

    def ask(self, q, role="member", ws=None, login=""):
        return core.ask(q, None, [], actor_role=role,
                        identity=ident(ws, login=login) if ws else None)

    def test_owner_and_anonymous_product_draft_exact(self):
        for role, ws in (("owner", None), ("anonymous", None)):
            r = self.ask("Make a draft for the SpriteOps submission",
                         role, ws)
            self.assertIn("github.com/CrypJoHub/spriteops", r["answer"])
            self.assertNotIn("aegis-stream", r["answer"])

    def test_member_ambiguous_asks_no_guess(self):
        r = self.ask("Make a draft for my submission", ws="ws_a")
        self.assertEqual(r["action"], "clarify")
        self.assertIn("alice/app", r["answer"])
        self.assertIn("alice/app-2", r["answer"])
        self.assertNotIn("alice-app.example.com", r["answer"])
        self.assertNotIn("spriteops-cal6v", r["answer"])

    def test_member_named_repo_exact_demo_only(self):
        r = self.ask("Make a draft for my submission for alice/app",
                     ws="ws_a")
        self.assertIn("github.com/alice/app", r["answer"])
        self.assertIn("https://alice-app.example.com", r["answer"])
        self.assertNotIn("bob-app", r["answer"])
        self.assertNotIn("spriteops-cal6v", r["answer"])
        self.assertNotIn("aegis", r["answer"])

    def test_member_single_workspace_repo_and_whats_left(self):
        r = self.ask("Make a draft for my submission", ws="ws_b")
        self.assertIn("github.com/bob/app", r["answer"])
        self.assertIn("https://bob-app.example.com", r["answer"])
        self.assertNotIn("alice", r["answer"])
        r = self.ask("What's left before my submission?", ws="ws_b")
        self.assertIn("bob/app", r["answer"])
        self.assertIn("Demo recorded", r["answer"])
        self.assertNotIn("flydotio", r["answer"])

    def test_member_no_repo_unavailable(self):
        r = self.ask("Make a draft for my submission", ws="ws_empty")
        self.assertEqual(r["action"], "clarify")
        self.assertNotIn("github.com/", r["answer"])

    def test_anonymous_named_other_repo_no_demo_leak(self):
        r = self.ask("Make a draft for the submission for alice/app",
                     role="anonymous")
        self.assertIn("github.com/alice/app", r["answer"])
        self.assertNotIn("alice-app.example.com", r["answer"])
        self.assertIn("not set yet", r["answer"])

    def test_same_repo_two_workspaces_isolated(self):
        a = core._exact_hackathon(core.workspace_hackathon_rows("ws_a"),
                                  "shared/tool")
        b = core._exact_hackathon(core.workspace_hackathon_rows("ws_b"),
                                  "shared/tool")
        self.assertEqual(a["demo_url"], "https://a-tool.example.com")
        self.assertEqual(b["demo_url"], "https://b-tool.example.com")
        # Similar name is not a match.
        self.assertIsNone(core._exact_hackathon(
            core.workspace_hackathon_rows("ws_a"), "alice/app-2x"))
        self.assertIsNone(core._exact_hackathon(
            core.workspace_hackathon_rows("ws_a"), "alice/ap"))

    def test_bare_name_resolves_inside_own_workspace_only(self):
        st = core.state({"role":"owner"})
        repo, amb = core._resolve_repo(
            "report on app", "report on app", st, None,
            actor_role="member", workspace_repos=["bob/app"])
        self.assertEqual((repo, amb), ("bob/app", []))
        repo, amb = core._resolve_repo(
            "report on app", "report on app", st, None,
            actor_role="anonymous", workspace_repos=[])
        self.assertIsNone(repo)

    def test_ask_context_scoped_per_user(self):
        core._save_context({"last_repo": "alice/app"}, "ws_a")
        self.assertEqual(core._load_context("ws_a")["last_repo"],
                         "alice/app")
        self.assertEqual(core._load_context("ws_b"), {})
        self.assertEqual(core._load_context(None), {})

    def test_hackathon_status_member_own_row(self):
        r = self.ask("What is my hackathon deadline and checklist?",
                     ws="ws_b")
        self.assertIn("Bob Hack for bob/app", r["answer"])
        self.assertNotIn("alice", r["answer"])
        r = self.ask("What is the hackathon deadline?",
                     role="anonymous")
        self.assertNotIn("alice", r["answer"])
        self.assertNotIn("bob", r["answer"])

    def test_sandbox_plan_repo_never_owner_default_for_member(self):
        member_a = {"role": "member", "scope": "ws_a",
                    "workspace_id": "ws_a", "workspace_role": "member",
                    "actor_id": "a1"}
        with self.assertRaises(ValueError):
            sandboxes.create_plan(member_a, "fix the nav")
        member_b = {**member_a, "scope": "ws_b", "workspace_id": "ws_b"}
        data = sandboxes.create_plan(member_b, "fix the nav")
        self.assertEqual(data["runs"][0]["repo"], "bob/app")
        owner = {"role": "owner", "scope": "owner",
                 "workspace_id": None, "workspace_role": "owner",
                 "actor_id": "CrypJoHub"}
        data = sandboxes.create_plan(owner, "fix the nav")
        self.assertEqual(data["runs"][0]["repo"], "CrypJoHub/spriteops")


if __name__ == "__main__":
    unittest.main()
