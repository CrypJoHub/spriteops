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
        if self.fail_first and agent["idx"] == 0 \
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
        self.assertEqual(len(run["agents"]), 1)  # credit guardrail
        self.assertEqual(run["ttl_minutes"], 15)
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
        self.assertEqual(capped["runs"][0]["count"], 1)

    def test_credit_guardrails_clamp_and_daily_cap(self):
        # Selections above platform caps clamp; defaults are tight.
        d = sandboxes.create_plan(OWNER, "guardrail task", repo="acme/app",
                                  count=3, ttl_minutes=60, budget_usd=2.0)
        run = d["runs"][0]
        self.assertEqual((run["count"], run["ttl_minutes"],
                          run["budget_usd"]), (1, 30, 0.5))
        self.assertGreaterEqual(sandboxes.estimate(1, 15), 0.04)
        cap = sandboxes.capability(OWNER)["credit_guardrails"]
        self.assertEqual(cap["global_monthly_cap_usd"], 2.0)
        # Daily cap reached -> transient credit-guardrail blocker.
        with mock.patch.object(sandboxes, "_period_sandbox_spend",
                               return_value=0.5):
            blockers = sandboxes.blockers_for(1, 15, 0.5, actor=OWNER)
        self.assertTrue(any(b.startswith("credit guardrail: daily")
                            for b in blockers), blockers)
        self.assertTrue(sandboxes._all_transient(
            [b for b in blockers if b.startswith("credit guardrail")]))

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
        self.assertEqual(len(self.fake.spawned), 1)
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
        self.assertEqual(len(self.fake.deleted), 1)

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
        # Finished sandbox was deleted to free the slot; retry
        # respawned fresh instead of reusing a dead resource.
        self.assertIn(failed[0]["id"], self.fake.spawned)
        # Collect after cleanup returns the stored final diff.
        agent = run["agents"][0]
        out = sandboxes.collect(OWNER, run_id, agent["id"])
        self.assertTrue(out["runs"][0]["agents"][0]["diff"])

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
        # Owner clear archives owner-scope history only; member
        # workspaces' finished runs stay listed (2027-01-02 fix).
        self.assertEqual(
            [r for r in out["history"] if r["scope"] == "owner"], [])
        self.assertIn(active["runs"][0]["id"],
                      [r["id"] for r in out["runs"]])
        self.assertEqual(sandboxes.spend_total(OWNER), spend_before)

    def test_deleted_member_run_in_history_and_activity(self):
        # Regression: deleting a member plan left no audit/activity
        # row, and the history section only rendered when non-empty,
        # so finished runs looked vanished.
        member = {**MEMBER, "scope": "ws_hist", "workspace_id": "ws_hist",
                  "workspace_role": "owner", "actor_id": "hist1"}
        d = sandboxes.create_plan(member, "history visibility task",
                                  repo="sethmqn/site", count=1)
        run_id = d["runs"][0]["id"]
        out = sandboxes.stop_delete(member, run_id)
        self.assertEqual(out["runs"], [])
        self.assertEqual([r["id"] for r in out["history"]], [run_id])
        actions = [a["action"] for a in out["history"][0]["audit"]]
        self.assertIn("plan.created", actions)
        self.assertIn("run.deleted", actions)
        feed = core.activity_feed(actor=member)
        kinds = [a["kind"] for a in feed["activity"]]
        self.assertIn("sandbox plan.created", kinds)
        self.assertIn("sandbox run.deleted", kinds)
        # Owner (pays Fly / owns cap) sees sandbox lifecycle across
        # workspaces in admin Activity, labelled by repo; other
        # member activity still never enters the owner feed.
        owner_rows = core.activity_feed(actor=OWNER)["activity"]
        owner_sbx = [a for a in owner_rows
                     if a["kind"].startswith("sandbox ")]
        self.assertIn("sandbox plan.created",
                      [a["kind"] for a in owner_sbx])
        self.assertIn("sandbox run.deleted",
                      [a["kind"] for a in owner_sbx])
        self.assertTrue(any("sethmqn/site" in a["detail"]
                            for a in owner_sbx))
        html = open("static/index.html").read()
        self.assertIn("No finished sandbox runs in your workspace yet",
                      html)

    def test_history_count_elsewhere_and_scoped_clear(self):
        # Regression (2027-01-02): owner/member saw "0 finished
        # runs" while finished runs existed in another workspace /
        # Anonymous preview hid them, and no clear option showed.
        mine = {**MEMBER, "scope": "ws_hist_a", "workspace_id": "ws_hist_a",
                "workspace_role": "owner", "actor_id": "hist-owner-1"}
        other_ws = {**mine, "scope": "ws_hist_b",
                    "workspace_id": "ws_hist_b"}
        d = sandboxes.create_plan(mine, "elsewhere history task",
                                  repo="sethmqn/site", count=1)
        run_id = d["runs"][0]["id"]
        sandboxes.stop_delete(mine, run_id)
        # Same person, other workspace selected: empty here, but the
        # payload says where the finished run actually is.
        out = sandboxes.payload(other_ws)
        self.assertEqual(out["history_count"], 0)
        self.assertGreaterEqual(out["history_elsewhere"], 1)
        # Platform owner sees finished runs across workspaces.
        owner_out = sandboxes.payload(OWNER)
        self.assertIn(run_id, [r["id"] for r in owner_out["history"]])
        # Regression (2027-01-02): owner clear archived ALL 19 of
        # Sethmqn's finished runs (owner visibility spans every
        # workspace), leaving the member history at 0. Owner clear
        # must only archive owner-scope runs.
        sandboxes.clear_history(OWNER)
        self.assertIn(run_id,
                      [r["id"] for r in sandboxes.payload(mine)["history"]])
        self.assertIn(run_id,
                      [r["id"] for r in sandboxes.payload(OWNER)["history"]])
        # Workspace-owner clear removes only that workspace's history.
        cleared = sandboxes.clear_history(mine)
        self.assertGreaterEqual(cleared["cleared_history"], 1)
        self.assertNotIn(run_id,
                         [r["id"] for r in sandboxes.payload(mine)["history"]])
        html = open("static/index.html").read()
        self.assertIn("hidden in Anonymous preview", html)
        self.assertNotIn("Clear all history", html)
        self.assertIn("clearing only clears your own workspace", html)
        self.assertIn("history_elsewhere", html)

    def test_concurrent_spawn_cap_across_runs(self):
        # MAX_CONCURRENT is global: active sandboxes from another run
        # block a spawn that would exceed it, even though each plan
        # alone is within the per-plan count clamp.
        c = sandboxes._db()
        c.execute("UPDATE sandbox_agents SET status='done' WHERE status"
                  " IN ('spawning','running','paused','tests')")
        c.commit(); c.close()
        first = sandboxes.create_plan(OWNER, "cap holder task",
                                      repo="acme/app", count=1)
        for a in first["runs"][0]["agents"]:
            sandboxes._set_agent(a["id"], status="running")
        second = sandboxes.create_plan(OWNER, "cap waiter task",
                                       repo="acme/app", count=1)
        with mock.patch.object(sandboxes, "MAX_CONCURRENT", 1):
            out = sandboxes.approve(OWNER, second["runs"][0]["id"])
        run = out["runs"][0]
        # Slot-full is transient: approved run queues, not blocked.
        self.assertEqual(run["status"], "queued")
        self.assertTrue(any("concurrent sandboxes" in b
                            for b in run["blockers"]), run["blockers"])
        self.assertEqual(self.fake.spawned, [])
        # Slots free up: the same queued plan can then spawn.
        for a in first["runs"][0]["agents"]:
            sandboxes._set_agent(a["id"], status="done")
        sandboxes.approve(OWNER, second["runs"][0]["id"])
        run = wait_status(OWNER, second["runs"][0]["id"],
                          ("awaiting_merge_review",))
        self.assertEqual(len(self.fake.spawned), 1)

    def test_machine_transport_cap_uses_machines_not_sprites(self):
        with mock.patch.dict(os.environ, {
                "SPRITEOPS_SANDBOX_TRANSPORT": "machine",
                "SPRITEOPS_SANDBOX_MACHINE_IMAGE": "registry/img:1",
                "FLY_API_TOKEN": "test-token-not-real"}):
            with mock.patch.object(
                    sandboxes, "_safe_usage",
                    return_value={"sprites": 99, "machines": 3,
                                  "credit_usd": 5.0}):
                blockers = sandboxes.blockers_for(1, 15, 0.5)
            self.assertTrue(any("Machines exist" in b for b in blockers),
                            blockers)
            self.assertFalse(any("Sprites exist" in b for b in blockers),
                             blockers)
            with mock.patch.object(
                    sandboxes, "_safe_usage",
                    return_value={"sprites": 0, "machines": None,
                                  "credit_usd": 5.0}):
                blockers = sandboxes.blockers_for(1, 15, 0.5)
            self.assertTrue(any("Machine count is unknown" in b
                                for b in blockers), blockers)

    def test_member_never_sees_owner_preview_or_approve_buttons(self):
        from pathlib import Path
        html = (Path(__file__).resolve().parent.parent
                / "static" / "index.html").read_text()
        # Preview roles are capped at the real role (no Owner preview
        # for a member/anonymous visitor).
        self.assertIn(
            "ROLES_ALL.slice(0,ROLES_ALL.indexOf(acting)+1)", html)
        # Acting is the PLATFORM role: a member who owns their own
        # workspace is Member, never Owner/admin, no Owner preview.
        self.assertIn("const acting=role==='anonymous'?'Anonymous':"
                      "(role==='owner'?'Owner':'Member')", html)
        self.assertNotIn("cap.can_approve?'Owner':'Member'", html)
        # Approve/reject render only when actionable (own-workspace
        # approver in Member view, admin in Owner view); never a
        # disabled Approve button, never "(owner)" for members.
        self.assertIn("const canApproveUI=preview===acting&&"
                      "!!cap.can_approve", html)
        self.assertIn("const approveBtn=canApproveUI&&approvable", html)
        self.assertIn("const rejectBtn=canApproveUI&&approvable", html)
        self.assertNotIn('disabled title="Plan a task first">'
                         'Approve', html)
        self.assertNotIn("Approve${pOwner?'':' (owner)'}", html)
        self.assertIn("${canApproveUI?`<button class=\"btn primary\""
                      " data-sbx=\"merge_approve\"", html)
        # Header NEEDS-YOU dispatch Approve is owner-gated in the UI
        # as well as server-side.
        self.assertIn("if(DATA.role==='owner')((DATA.flow||{})"
                      ".dispatches||[])", html)

    def test_view_diff_after_cleanup_no_stored_diff(self):
        # Regression: result line truncated -> done with empty diff ->
        # cleanup deleted resource -> View diff errored "No sandbox
        # resource exists". Collect must return the honest record.
        d = sandboxes.create_plan(OWNER, "add a comment", repo="acme/app",
                                  count=1)
        run_id = d["runs"][0]["id"]; agent = d["runs"][0]["agents"][0]
        sandboxes._set_run(run_id, status="awaiting_merge_review")
        sandboxes._set_agent(agent["id"], status="done", diff="",
                             resource_kind="")
        out = sandboxes.collect(OWNER, run_id, agent["id"])
        self.assertIn("no diff was returned",
                      out["runs"][0]["agents"][0]["diff"])
        # Raw old-harness collect output parses back into a diff.
        diff, _ = sandboxes._parse_collect_events([
            {"type": "log", "line": "diff --git a/index.html b/index.html"},
            {"type": "log", "line": "+<!-- SpriteOps test website -->"},
            {"type": "log", "line": " M index.html"},
            {"type": "log", "line": "# Sandbox result"}])
        self.assertIn("SpriteOps test website", diff)
        self.assertNotIn(" M index.html", diff)
        html = open("static/index.html").read()
        self.assertIn("no diff was returned before this sandbox", html)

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

    def test_terminal_cleanup_frees_slot_and_github_persistence(self):
        # Finished sandbox resource deleted promptly (3-Sprite cap:
        # parent + harness + 1 sandbox), diff retained in history.
        member = {"role": "member", "scope": "ws_clean",
                  "workspace_id": "ws_clean", "workspace_role": "owner",
                  "actor_id": "u_clean", "github_login": "sethmqn",
                  "github_connected": True}
        plan = sandboxes.create_plan(member, "fix the thing",
                                     "sethmqn/app", count=1)
        run_id = plan["runs"][0]["id"]
        sandboxes.approve(member, run_id)
        run = wait_status(member, run_id, ("awaiting_merge_review",))
        self.assertTrue(self.fake.deleted)
        self.assertEqual(run["agents"][0]["resource_kind"], "")
        self.assertIn("change by", run["agents"][0]["diff"])
        # GitHub bound to workspace survives cookie/session loss;
        # owner login never binds.
        os.environ.setdefault("SPRITEOPS_SECRET", "test-secret")
        self.assertTrue(core.save_github_connection(
            "ws:ws_clean", "sethmqn", "tok123"))
        got = core.github_connection("ws:ws_clean")
        self.assertEqual(got["login"], "sethmqn")
        self.assertFalse(core.save_github_connection(
            "ws:ws_clean", "CrypJoHub", "tok456"))
        self.assertEqual(core.github_connection("ws:ws_clean")["login"],
                         "sethmqn")
        core.disconnect_connector("ws:ws_clean", "github")
        self.assertIsNone(core.github_connection("ws:ws_clean"))


if __name__ == "__main__":
    unittest.main()


class OrphanCapTest(SandboxTest):
    """Intermittent Agent Plan cap: async/failed deletion orphans."""

    def _finished_agent(self):
        data = sandboxes.create_plan(ADMIN, "fix the docs", repo="acme/app",
                                     count=1)
        run_id = data["runs"][0]["id"]
        sandboxes.approve(ADMIN, run_id)
        run = wait_status(ADMIN, run_id, ("awaiting_merge_review",))
        return run_id, run["agents"][0]

    def test_failed_delete_keeps_tracking_and_reap_retries(self):
        run_id, agent = self._finished_agent()
        # Simulate a resource whose delete failed: kind must survive.
        sandboxes._set_agent(agent["id"], resource_kind="sprite")
        agent = sandboxes._agents(run_id)[0]
        sandboxes.set_transport_for_tests(None)
        names = [["spriteops", "spriteops-harness",
                  agent["resource_name"]],
                 ["spriteops", "spriteops-harness"]]
        with mock.patch.object(sandboxes._fly, "list_sprite_names",
                               side_effect=lambda: names[0]), \
                mock.patch.object(sandboxes._fly, "action",
                                  side_effect=RuntimeError("api down")):
            self.assertFalse(sandboxes._delete_resource(agent))
            cur = sandboxes._agents(run_id)[0]
            self.assertEqual(cur["resource_kind"], "sprite")
        # Once the Sprite is actually gone, reap clears tracking.
        sandboxes._delete_attempt_ts.clear()
        with mock.patch.object(sandboxes._fly, "list_sprite_names",
                               side_effect=lambda: names[1]):
            sandboxes.reap_due()
        cur = sandboxes._agents(run_id)[0]
        self.assertEqual(cur["resource_kind"], "")

    def test_blockers_wait_for_deletion_to_settle(self):
        counts = iter([3, 3, 2])
        usage = lambda: {"sprites": next(counts), "machines": 0,
                         "credit_usd": 5.0}
        with mock.patch.object(sandboxes, "_safe_usage", usage), \
                mock.patch.object(sandboxes, "_sweep_orphans",
                                  return_value=[]), \
                mock.patch.object(sandboxes, "reap_due",
                                  return_value=[]), \
                mock.patch.object(sandboxes.time, "sleep",
                                  lambda *_: None):
            blockers = sandboxes.blockers_for(1, 15, 0.5, wait=True)
        self.assertFalse(any("Agent Plan cap" in b for b in blockers),
                         blockers)

    def test_respawn_uses_fresh_resource_name(self):
        run_id, agent = self._finished_agent()
        old = agent["resource_name"]
        sandboxes._set_agent(agent["id"], status="failed",
                             resource_kind="")
        sandboxes.retry(ADMIN, run_id, agent["id"])
        run = wait_status(ADMIN, run_id, ("awaiting_merge_review",))
        self.assertNotEqual(run["agents"][0]["resource_name"], old)
        self.assertTrue(run["agents"][0]["resource_name"]
                        .startswith(old + "-r"))


class BillingQueuedTest(unittest.TestCase):
    """billing_blocked / slot cap: approved runs queue, never die."""

    setUp = SandboxTest.setUp

    def tearDown(self):
        # No queued leftovers may drain into other tests.
        c = sandboxes._db()
        c.execute("UPDATE sandbox_runs SET status='deleted' "
                  "WHERE status='queued'")
        c.execute("UPDATE sandbox_agents SET status='deleted' "
                  "WHERE status='queued'")
        c.commit(); c.close()
        SandboxTest.tearDown(self)

    def _plan(self):
        data = sandboxes.create_plan(
            ADMIN, "add a friendly comment", repo="acme/app", count=1,
            ttl_minutes=15, budget_usd=0.5)
        return data["runs"][0]["id"]

    def test_cap_block_queues_then_drain_spawns(self):
        run_id = self._plan()
        with mock.patch.object(
                sandboxes, "_safe_usage",
                return_value={"sprites": 3, "machines": 0,
                              "credit_usd": 5.0}), \
                mock.patch.object(sandboxes, "_sweep_orphans",
                                  return_value=[]), \
                mock.patch.object(sandboxes, "reap_due",
                                  return_value=[]):
            out = sandboxes.approve(ADMIN, run_id, _wait=False)
        run = out["runs"][0]
        self.assertEqual(run["status"], "queued")
        self.assertEqual(run["agents"][0]["status"], "queued")
        self.assertTrue(any("Agent Plan cap" in b
                            for b in run["blockers"]))
        self.assertIn("plan.queued",
                      [a["action"] for a in run["audit"]])
        # Slot frees: drain spawns without user retry/delete.
        self.assertEqual(sandboxes._drain_queue(force=True), "running")
        run = wait_status(ADMIN, run_id, ("awaiting_merge_review",))
        self.assertEqual(run["agents"][0]["status"], "done")

    def test_billing_blocked_spawn_queues_not_fails(self):
        class BillingTransport(FakeTransport):
            def spawn(self, run, agent):
                raise RuntimeError(
                    '402 {"error":"billing_blocked",'
                    '"code":"payment_method_required",'
                    '"message":"Your $1 free Fly.io trial has been '
                    'used up. Add a credit card to keep going"}')
                yield
        sandboxes.set_transport_for_tests(BillingTransport())
        run_id = self._plan()
        sandboxes.approve(ADMIN, run_id)
        run = wait_status(ADMIN, run_id, ("queued",))
        self.assertEqual(run["agents"][0]["status"], "queued")
        self.assertIn("billing is blocked", run["blockers"][0])
        self.assertIn("plan.queued",
                      [a["action"] for a in run["audit"]])
        # Billing clears: drain respawns and finishes.
        sandboxes.set_transport_for_tests(self.fake)
        sandboxes._drain_queue(force=True)
        run = wait_status(ADMIN, run_id, ("awaiting_merge_review",))
        self.assertEqual(run["agents"][0]["status"], "done")

    def test_non_transient_blocker_stays_blocked(self):
        run_id = self._plan()
        with mock.patch.dict(os.environ,
                             {"SPRITEOPS_BUILD_BUDGET_USD": "0"}):
            out = sandboxes.approve(ADMIN, run_id, _wait=False)
        self.assertEqual(out["runs"][0]["status"], "blocked")


class CapSlotNoteTest(unittest.TestCase):
    setUp = SandboxTest.setUp

    def tearDown(self):
        # Never leave an active agent behind: the test DB is shared
        # and a running agent would cap-block later tests.
        c = sandboxes._db()
        c.execute("UPDATE sandbox_agents SET status='deleted',"
                  " resource_kind='' WHERE status IN"
                  " ('spawning','running','paused','tests','queued')")
        c.execute("UPDATE sandbox_runs SET status='deleted' WHERE"
                  " status IN ('running','queued','planned',"
                  "'pending_approval')")
        c.commit(); c.close()
        SandboxTest.tearDown(self)

    """Cap false positive: a running sandbox IS the 3rd Sprite, so
    capability must not report it as 'Spawn blocked'."""

    def test_running_sandbox_cap_is_slot_note_not_blocker(self):
        data = sandboxes.create_plan(ADMIN, "add a comment",
                                     repo="acme/app", count=1)
        run_id = data["runs"][0]["id"]
        sandboxes.approve(ADMIN, run_id)
        run = wait_status(ADMIN, run_id, ("awaiting_merge_review",))
        # Simulate the sandbox still occupying the slot.
        sandboxes._set_agent(run["agents"][0]["id"], status="running",
                             resource_kind="sprite")
        with mock.patch.object(
                sandboxes, "_safe_usage",
                return_value={"sprites": 3, "machines": 0,
                              "credit_usd": 5.0}), \
                mock.patch.object(sandboxes, "_sweep_orphans",
                                  return_value=[]), \
                mock.patch.object(sandboxes, "reap_due",
                                  return_value=[]):
            cap = sandboxes.capability(ADMIN)
        self.assertFalse(any("Agent Plan cap" in b
                             for b in cap["spawn_blockers"]), cap)
        self.assertIn("holds the single slot", cap["slot_note"])
        self.assertEqual(cap["active_sandboxes"], 1)

    def test_cap_with_no_active_sandbox_stays_blocker(self):
        with mock.patch.object(
                sandboxes, "_safe_usage",
                return_value={"sprites": 3, "machines": 0,
                              "credit_usd": 5.0}), \
                mock.patch.object(sandboxes, "_sweep_orphans",
                                  return_value=[]), \
                mock.patch.object(sandboxes, "reap_due",
                                  return_value=[]):
            cap = sandboxes.capability(ADMIN)
        self.assertTrue(any("Agent Plan cap" in b
                            for b in cap["spawn_blockers"]), cap)
        self.assertEqual(cap["slot_note"], "")
