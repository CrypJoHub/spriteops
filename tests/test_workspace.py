import os, tempfile, time, unittest

os.environ.setdefault("SPRITEOPS_DATA",
                      tempfile.mkdtemp(prefix="spriteops-ws-test-"))
os.environ.setdefault("SPRITEOPS_SECRET", "test-secret-for-workspace")

from spriteops import workspace  # noqa: E402

OWNER = {"id": "user_owner", "email": "owner@example.com", "name": "Owner One"}
TEAM = {"id": "user_team", "email": "team@example.com", "name": "Team Mate"}
VIEWER = {"id": "user_viewer", "email": "viewer@example.com", "name": "View Er"}
OUTSIDER = {"id": "user_out", "email": "out@example.com", "name": "Out Sider"}


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        # Owner workspace with team/viewer already joined (order-proof).
        ws, _ = workspace.ensure_workspace(OWNER)
        self.ws_id = ws["id"]
        workspace.invite(OWNER, "team@example.com", "member")
        workspace.invite(OWNER, "viewer@example.com", "viewer")
        workspace.ensure_workspace(TEAM)
        workspace.ensure_workspace(VIEWER)
        # Reset role a previous test may have raised.
        try:
            workspace.set_role(OWNER, TEAM["id"], "member", self.ws_id)
        except Exception:
            pass

    def test_personal_workspace_idempotent(self):
        ws1, role1 = workspace.ensure_workspace(OWNER)
        ws2, role2 = workspace.ensure_workspace(OWNER)
        self.assertEqual(ws1["id"], ws2["id"])
        self.assertEqual((role1, role2), ("owner", "owner"))
        self.assertTrue(ws1["name"])

    def test_isolation_between_users(self):
        workspace.watch_add(OWNER, "acme/private-thing")
        other = workspace.payload(OUTSIDER)
        self.assertEqual(other["watchlist"], [])
        self.assertNotEqual(other["workspace"]["id"],
                            workspace.payload(OWNER)["workspace"]["id"])
        with self.assertRaises(PermissionError):
            workspace.payload(OUTSIDER,
                              workspace.payload(OWNER)["workspace"]["id"])

    def test_invite_claimed_on_signin_and_roles_gate(self):
        ws_id = workspace.payload(OWNER)["workspace"]["id"]
        workspace.invite(OWNER, "team@example.com", "member")
        workspace.invite(OWNER, "viewer@example.com", "viewer")
        # Claiming happens via ensure_workspace (sign-in / first /api/me).
        team = workspace.payload(TEAM, ws_id)
        self.assertEqual(team["role"], "member")
        # Member adds directly.
        team = workspace.watch_add(TEAM, "acme/team-repo", ws_id)
        self.assertIn("acme/team-repo",
                      [w["repo"] for w in team["watchlist"]])
        # Viewer cannot add directly: request -> pending approval.
        repo = f"acme/viewer-repo-{int(time.time()*1000)}"
        viewer = workspace.watch_add(VIEWER, repo, ws_id)
        self.assertTrue(viewer.get("pending_approval"))
        self.assertNotIn(repo,
                         [w["repo"] for w in viewer["watchlist"]])
        pend = [a for a in viewer["approvals"] if a["status"] == "pending" and a["detail"] == repo]
        self.assertEqual(len(pend), 1)
        # Viewer/member cannot decide; owner approves -> repo lands.
        with self.assertRaises(PermissionError):
            workspace.decide_approval(TEAM, pend[0]["id"], True, ws_id)
        done = workspace.decide_approval(OWNER, pend[0]["id"], True, ws_id)
        self.assertIn(repo,
                      [w["repo"] for w in done["watchlist"]])
        with self.assertRaises(ValueError):  # already decided
            workspace.decide_approval(OWNER, pend[0]["id"], True, ws_id)

    def test_admin_limits_and_owner_protection(self):
        ws_id = workspace.payload(OWNER)["workspace"]["id"]
        workspace.set_role(OWNER, TEAM["id"], "admin", ws_id)
        # Admin cannot grant owner, invite as owner, or remove/demote owner.
        with self.assertRaises(ValueError):
            workspace.invite(TEAM, "x@example.com", "owner", ws_id)
        with self.assertRaises(PermissionError):
            workspace.remove_member(TEAM, OWNER["id"], ws_id)
        with self.assertRaises(PermissionError):
            workspace.set_role(TEAM, OWNER["id"], "viewer", ws_id)
        # Only owner renames.
        with self.assertRaises(PermissionError):
            workspace.rename(TEAM, "Hijacked", ws_id)
        renamed = workspace.rename(OWNER, "Sethman HQ", ws_id)
        self.assertEqual(renamed["workspace"]["name"], "Sethman HQ")
        # Audit recorded the actions.
        actions = [a["action"] for a in renamed["audit"]]
        for expected in ("workspace.renamed", "member.role"):
            self.assertIn(expected, actions)

    def test_validation(self):
        with self.assertRaises(ValueError):
            workspace.watch_add(OWNER, "not-a-repo")
        with self.assertRaises(ValueError):
            workspace.invite(OWNER, "not-an-email")
        with self.assertRaises(PermissionError):
            workspace.payload(None)
        with self.assertRaises(ValueError):
            workspace.act(OWNER, {"action": "explode"})


if __name__ == "__main__":
    unittest.main()
