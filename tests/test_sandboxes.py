"""Ephemeral subagent sandboxes: lifecycle, gates, fake Fly transport."""
import json, os, tempfile, time, unittest
from unittest import mock

os.environ.setdefault("SPRITEOPS_DATA",
                      tempfile.mkdtemp(prefix="spriteops-sbx-test-"))
os.environ.setdefault("SPRITEOPS_SECRET", "test-secret-sandboxes")
os.environ["SPRITEOPS_KEYLESS_BRAIN"] = "0"

from spriteops import core, sandboxes  # noqa: E402

OWNER = {"role": "owner", "scope": "owner", "workspace_id": None,
         "workspace_role": "owner", "actor_id": "CrypJoHub",
         "github_login": "CrypJoHub", "github_connected": True}
ADMIN = {"role": "member", "scope": "ws_sbx", "workspace_id": "ws_sbx",
         "workspace_role": "admin", "actor_id": "admin1",
         "github_login": "admin1", "github_connected": True}
MEMBER = {**ADMIN, "workspace_role": "member", "actor_id": "member1"}
VIEWER = {**ADMIN, "workspace_role": "viewer", "actor_id": "viewer1"}
ANON = {"role": "anonymous", "scope": None}
OUTSIDER = {**MEMBER, "scope": "ws_other", "workspace_id": "ws_other",
            "actor_id": "outsider"}


class FakeTransport:
    """Fake Fly transport: no real Sprites/Machines, no spend."""

    def __init__(self, fail_first=False):
        self.fail_first = fail_first
        self.spawned, self.paused, self.deleted, self.retried = [], [], [], []
        self._failed = set()

    def spawn(self, run, agent):
        self.spawned.append(agent["id"])
        yield {"type": "resource", "kind": "sprite",
               "name": agent["resource_name"], "checkpoint_id": "v99"}
        yield {"type": "log",
               "line": "forked clean harness checkpoint v99 → ephemeral"}
        yield {"type": "log", "line": "harness booted inside sandbox"}
        if self.fail_first and agent["idx"] == 1 \
                and agent["id"] not in self._failed:
            self._failed.add(agent["id"])
            yield {"type": "log", "line": "tests: overflow check FAILED"}
            yield {"type": "error", "line": "tests failed"}
            return
        yield {"type": "log", "line": "tests: passing"}
        yield {"type": "result", "diff": f"+ change by {agent['name']}",
               "artifacts": [f"{agent['branch']}.patch"],
               "summary": "result streamed to parent"}

    def pause(self, agent):
        self.paused.append(agent["id"]); return {"paused": True}

    def resume(self, agent):
        return {"resumed": True}

    def stop_delete(self, agent):
        self.deleted.append(agent["id"]); return {"deleted": True}

    def retry(self, run, agent):
        self.retried.append(agent["id"])
        yield {"type": "log", "line": "retry in same sandbox"}
        yield {"type": "result", "diff": "+ fixed on retry",
               "artifacts": [], "summary": "retry passed"}

    def collect(self, run, agent):
        yield {"type": "result", "diff": "+ collected diff",
               "artifacts": ["collected.patch"]}


def wait_status(actor, run_id, statuses, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        data = sandboxes.payload(actor, run_id); run = (data["runs"] or data["history"])[0]
        if run["status"] in statuses:
            return run
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} stuck at {run['status']}")


class SandboxTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeTransport()
        sandboxes.set_transport_for_tests(self.fake)
        # Spawnable environment: budget covers estimate, harness set,
        # usage known and under cap. Individual tests override.
        self.env = mock.patch.dict(os.environ, {
            "SPRITEOPS_BUILD_BUDGET_USD": "2",
            "SPRITEOPS_SANDBOX_HARNESS_SPRITE": "spriteops-harness",
            "SPRITEOPS_SANDBOX_HARNESS_CHECKPOINT": "v99",
            "FLY_SPRITES_TOKEN": "test-token-not-real",
        })
        self.env.start()
        self.usage = mock.patch.object(
            sandboxes, "_safe_usage",
            return_value={"sprites": 0, "machines": 0, "credit_usd": 5.0})
        self.usage.start()

    def tearDown(self):
        self.usage.stop(); self.env.stop()
        sandboxes.set_transport_for_tests(None)

    def test_plan_splits_caps_and_roles(self):
        data = sandboxes.create_plan(
            MEMBER, "Fix the webhook retry test, tighten mobile nav, "
                    "document the guardrails", repo="acme/app")
        run = data["runs"][0]
        self.assertEqual(run["status"], "pending_approval")
        self.assertEqual(len(run["agents"]), 3)
        self.assertEqual(run["ttl_minutes"], 30)
        # Member cannot approve own request; admin can.
        with self.assertRaises(PermissionError):
            sandboxes.approve(MEMBER, run["id"])
        with self.assertRaises(PermissionError):
            sandboxes.create_plan(ANON, "fix things")
        # Viewer can request, cannot control.
        v = sandboxes.create_plan(VIEWER, "fix the docs, test it", repo="acme/app")
        self.assertEqual(v["runs"][0]["status"], "pending_approval")
        with self.assertRaises(PermissionError):
            sandboxes.stop_delete(VIEWER, v["runs"][0]["id"])
        # Isolation: outsider cannot see the run.
        with self.assertRaises(PermissionError):
            sandboxes.payload(OUTSIDER, run["id"])
        # Validation: TTL/budget/count caps.
        with self.assertRaises(ValueError):
            sandboxes.create_plan(OWNER, "fix x", ttl_minutes=45)
        with self.assertRaises(ValueError):
            sandboxes.create_plan(OWNER, "fix x", budget_usd=5)
        capped = sandboxes.create_plan(OWNER, "fix x", count=9)
        self.assertEqual(capped["runs"][0]["count"], 3)

    def test_blocked_when_budget_zero_no_fake_running(self):
        with mock.patch.dict(os.environ,
                             {"SPRITEOPS_BUILD_BUDGET_USD": "0"}):
            data = sandboxes.create_plan(OWNER, "fix the retry test")
            run = data["runs"][0]
            out = sandboxes.approve(OWNER, run["id"])
            run = out["runs"][0]
            self.assertEqual(run["status"], "blocked")
            self.assertTrue(any("spend approval" in b
                                for b in run["blockers"]))
            self.assertTrue(all(a["status"] == "blocked"
                                for a in run["agents"]))
            self.assertEqual(self.fake.spawned, [])  # nothing simulated

    def test_blocked_without_clean_harness_checkpoint(self):
        with mock.patch.dict(os.environ, {
                "SPRITEOPS_SANDBOX_HARNESS_SPRITE": "",
                "SPRITEOPS_SANDBOX_HARNESS_CHECKPOINT": ""}):
            blockers = sandboxes.blockers_for(3, 30, 1.0)
            self.assertTrue(any("never the parent" in b
                                for b in blockers))

    def test_lifecycle_spawn_logs_diff_merge_delete(self):
        data = sandboxes.create_plan(
            ADMIN, "Fix the webhook retry test, tighten mobile nav, "
                   "document the guardrails", repo="acme/app")
        run_id = data["runs"][0]["id"]
        sandboxes.approve(ADMIN, run_id)
        run = wait_status(ADMIN, run_id, ("awaiting_merge_review",))
        self.assertEqual(len(self.fake.spawned), 3)
        for a in run["agents"]:
            self.assertEqual(a["status"], "done")
            self.assertTrue(a["diff"])
            self.assertTrue(any("harness booted" in line
                                for line in a["logs"]))
            self.assertTrue(a["grant_ref"].startswith("grant_"))
        # Merge review saves an artifact; approve never pushes.
        out = sandboxes.merge_review(ADMIN, run_id, approve_merge=True)
        self.assertEqual(out["runs"], []); self.assertEqual(out["history"][0]["status"], "merge_approved")
        self.assertIn("merge_artifact", out)
        # Stop/delete revokes grants.
        out = sandboxes.stop_delete(ADMIN, run_id)
        self.assertEqual(out["runs"], [])
        self.assertTrue(all(a["status"] == "deleted"
                            and not a["grant_ref"]
                            for a in out["history"][0]["agents"]))
        self.assertEqual(len(self.fake.deleted), 3)

    def test_failure_retry_pause_collect(self):
        self.fake = FakeTransport(fail_first=True)
        sandboxes.set_transport_for_tests(self.fake)
        data = sandboxes.create_plan(
            OWNER, "Fix the webhook retry test, tighten mobile nav, "
                   "document the guardrails")
        run_id = data["runs"][0]["id"]
        sandboxes.approve(OWNER, run_id)
        run = wait_status(OWNER, run_id, ("failed",))
        failed = [a for a in run["agents"] if a["status"] == "failed"]
        self.assertEqual(len(failed), 1)
        sandboxes.retry(OWNER, run_id, failed[0]["id"])
        run = wait_status(OWNER, run_id, ("awaiting_merge_review",))
        self.assertIn(failed[0]["id"], self.fake.retried)
        # Collect refreshes the diff from the sandbox.
        agent = run["agents"][0]
        out = sandboxes.collect(OWNER, run_id, agent["id"])
        self.assertIn("collected diff",
                      out["runs"][0]["agents"][0]["diff"])

    def test_ttl_and_budget_reaper(self):
        data = sandboxes.create_plan(OWNER, "fix the retry test, test it")
        run_id = data["runs"][0]["id"]
        sandboxes.approve(OWNER, run_id)
        run = wait_status(OWNER, run_id, ("awaiting_merge_review",))
        # Force a running run past TTL: reaper deletes resources.
        sandboxes._set_run(run_id, status="running",
                           expires_at=time.time() - 1,
                           started_at=time.time() - 3600)
        for a in run["agents"]:
            sandboxes._set_agent(a["id"], status="running")
        reaped = sandboxes.reap_due()
        self.assertIn(run_id, reaped)
        run = sandboxes.payload(OWNER, run_id)["history"][0]
        self.assertEqual(run["status"], "expired")
        self.assertTrue(all(a["status"] == "deleted"
                            for a in run["agents"]))

    def test_finished_runs_collapse_to_history_no_litter(self):
        # Many finished runs must not litter the main section.
        for i in range(12):
            d = sandboxes.create_plan(OWNER, f"history litter task {i}",
                                      repo="acme/app", count=1)
            sandboxes._set_run(d["runs"][0]["id"],
                               status=("deleted" if i % 3 == 0 else
                                       "rejected" if i % 3 == 1 else
                                       "merge_approved"))
        active = sandboxes.create_plan(OWNER, "still active task",
                                       repo="acme/app", count=2)
        data = sandboxes.payload(OWNER)
        self.assertTrue(all(r["status"] in sandboxes.MAIN_STATUSES
                            for r in data["runs"]))
        self.assertIn(active["runs"][0]["id"],
                      [r["id"] for r in data["runs"]])
        self.assertGreaterEqual(data["history_count"], 12)
        self.assertTrue(all(r["status"] in sandboxes.HISTORY_STATUSES
                            for r in data["history"]))
        # Diff/audit retained in history; clear is admin/owner only and
        # never touches the active run or another workspace.
        with self.assertRaises(PermissionError):
            sandboxes.clear_history(MEMBER)
        spend_before = sandboxes.spend_total(OWNER)
        out = sandboxes.act(OWNER, {"action": "clear_history"})
        self.assertGreaterEqual(out["cleared_history"], 12)
        self.assertEqual(out["history"], [])
        self.assertIn(active["runs"][0]["id"],
                      [r["id"] for r in out["runs"]])
        self.assertEqual(sandboxes.spend_total(OWNER), spend_before)

    def test_secret_refusal_and_redaction(self):
        with self.assertRaises(ValueError):
            sandboxes.create_plan(
                OWNER, "use my local subscription session token in "
                       "the sandbox")
        self.assertNotIn("ghp_", sandboxes.redact("leaked ghp_1234567890ab"))
        self.assertIn("[redacted", sandboxes.redact("Bearer abcdefghijklmnop"))

    def test_ask_routing(self):
        ident = {"scope": "ws_sbx", "workspace_id": "ws_sbx",
                 "workspace_role": "member", "actor_id": "member1",
                 "github_login": "member1", "github_connected": True}
        r = core.ask("spawn subagents to fix the retry test in sandboxes for acme/app",
                     {"login": "member1", "token": "x"},
                     actor_role="member", identity=ident)
        self.assertEqual(r["action"], "sandboxes")
        self.assertIn("admin/owner must approve", r["answer"])
        r = core.ask("sandbox status", {"login": "member1", "token": "x"},
                     actor_role="member", identity=ident)
        self.assertIn("Sandbox run", r["answer"])
        r = core.ask("spawn subagents to fix things", None,
                     actor_role="anonymous", identity={"scope": None})
        self.assertIn("read-only", r["answer"])


if __name__ == "__main__":
    unittest.main()
