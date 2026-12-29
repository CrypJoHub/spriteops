"""Audit 2026-12-29 regressions: sandbox preferences + ask truthfulness."""
import os, tempfile, unittest

os.environ.setdefault("SPRITEOPS_DATA",
                      tempfile.mkdtemp(prefix="spriteops-audit-test-"))
os.environ.setdefault("SPRITEOPS_SECRET", "test-secret-audit")
os.environ["SPRITEOPS_KEYLESS_BRAIN"] = "0"

from spriteops import core, sandboxes  # noqa: E402

ADMIN = {"role": "member", "scope": "ws_pref", "workspace_id": "ws_pref",
         "workspace_role": "admin", "actor_id": "admin1",
         "github_login": "admin1", "github_connected": True}
MEMBER = {**ADMIN, "workspace_role": "member", "actor_id": "member1"}
VIEWER = {**ADMIN, "workspace_role": "viewer", "actor_id": "viewer1"}
OTHER = {**ADMIN, "scope": "ws_pref2", "workspace_id": "ws_pref2",
         "actor_id": "admin2"}
ANON = {"role": "anonymous", "scope": None}


class Preferences(unittest.TestCase):
    def test_save_persist_prefill_isolation(self):
        sandboxes.save_preferences(ADMIN, count=2, ttl_minutes=15,
                                   budget_usd=0.5, require_approval=False)
        pref = sandboxes.get_preferences(MEMBER)
        self.assertEqual((pref["count"], pref["ttl_minutes"],
                          pref["budget_usd"], pref["require_approval"],
                          pref["saved"]), (2, 15, 0.5, False, True))
        self.assertFalse(pref["editable"])  # member cannot change policy
        other = sandboxes.get_preferences(OTHER)
        self.assertEqual((other["count"], other["saved"]), (3, False))
        data = sandboxes.create_plan(MEMBER, "fix nav, test it, document it", repo="acme/app")
        run = data["runs"][0]
        self.assertEqual((run["count"], run["ttl_minutes"],
                          run["budget_usd"], run["status"]),
                         (2, 15, 0.5, "planned"))

    def test_role_gates_and_validation(self):
        with self.assertRaises(PermissionError):
            sandboxes.save_preferences(MEMBER, count=1)
        with self.assertRaises(PermissionError):
            sandboxes.save_preferences(VIEWER, count=1)
        with self.assertRaises(PermissionError):
            sandboxes.save_preferences(ANON, count=1)
        with self.assertRaises(ValueError):
            sandboxes.save_preferences(ADMIN, ttl_minutes=45)
        anon = sandboxes.payload(ANON)
        self.assertEqual(anon["runs"], [])
        self.assertFalse(anon["capability"]["preferences"]["editable"])

    def test_blocker_wording_no_env_leak(self):
        text = " ".join(sandboxes.blockers_for(3, 30, 1.0))
        self.assertNotIn("SPRITEOPS_", text)
        self.assertNotIn("Sethman", text)
        self.assertIn("workspace preferences", text)
        self.assertIn("platform harness template", text)
        cap = sandboxes.capability(ANON)
        self.assertIn("per-workspace preferences", cap["preference_model"])


class AskTruth(unittest.TestCase):
    def ask(self, q):
        return core.ask(q, actor_role="anonymous")["answer"]

    def test_whats_left_remaining_actions(self):
        a = self.ask("what's left before submission?")
        self.assertIn("Still to do", a)
        self.assertIn("record the 60-90s demo", a)
        self.assertNotIn("Code link ready; Demo recorded", a)

    def test_anonymous_forget_deterministic(self):
        a = self.ask("forget short answers")
        self.assertIn("Nothing to forget", a)

    def test_explain_roles_and_sandbox_preferences(self):
        self.assertIn("Viewer:", self.ask("explain WorkOS workspace roles"))
        a = self.ask("can I change sandbox budget and harness preferences?")
        self.assertIn("per-workspace preferences", a)
        self.assertIn("platform-preconfigured", a)

    def test_stop_sandboxes_plural_deterministic(self):
        r = core.ask("stop the sandboxes", actor_role="anonymous")
        self.assertEqual(r["action"], "sandboxes")

    def test_submission_draft_flow_in_sync(self):
        a = self.ask("make a draft for the SpriteOps submission")
        self.assertIn("ephemeral subagent sandboxes", a)
        self.assertIn("per-workspace count/TTL/budget", a)
        self.assertIn("not posted, not submitted", a)
        self.assertNotIn("SPRITEOPS_", a)

    def test_anonymous_sandbox_status_summary(self):
        a = self.ask("sandbox status")
        self.assertIn("read-only", a)
        self.assertIn("workspace preferences", a)
        self.assertNotIn("SPRITEOPS_", a)


if __name__ == "__main__":
    unittest.main()
