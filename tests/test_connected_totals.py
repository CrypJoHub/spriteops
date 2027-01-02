"""Capability/totals/Box-artifact disconnect regressions."""
import json, os, sys, tempfile, time
os.environ.setdefault("SPRITEOPS_DATA",
                      tempfile.mkdtemp(prefix="spriteops-connected-"))
os.environ.setdefault("SPRITEOPS_SECRET", "test-secret-connected")
os.environ["SPRITEOPS_KEYLESS_BRAIN"] = "0"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from spriteops import core, sandboxes

HTML = open(os.path.join(os.path.dirname(__file__), "..",
                         "static", "index.html")).read()
MEMBER = {"role": "member", "workspace_id": "ws-connected",
          "workspace_role": "owner", "scope": "ws:ws-connected",
          "actor_id": "user_connected", "email": "c@example.com",
          "github_login": "connected17", "github_connected": True}


def test_capability_only_offers_guardrail_choices():
    cap = sandboxes.capability(MEMBER)
    assert cap["max_concurrent"] == 1
    assert cap["count_choices"] == [1]
    assert cap["ttl_choices"] == [15, 30]
    assert cap["budget_choices"] == [0.5]
    assert "cap.count_choices" in HTML
    assert '<option value="3"' not in HTML.split('id="sbxCount"')[1][:300]


def test_sandbox_and_box_connected_to_totals_and_artifacts():
    # One finished sandbox run in the member workspace.
    sandboxes._db().close()
    c = core.db()
    c.execute(
        "INSERT INTO sandbox_runs(id,created,updated,finished_at,repo,task,"
        "count,ttl_minutes,budget_usd,est_cost_usd,spent_usd,status,scope,"
        "workspace_id,requested_by,blockers,archived) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
        ("run-connected", time.time(), time.time(), time.time(),
         "connected17/app", "add comment", 1, 15, 0.5, 0.04, 0.001,
         "merge_approved", "ws:ws-connected", "ws-connected",
         "user_connected", "[]"))
    c.commit(); c.close()
    # Merge-review artifact persists for the member (not ephemeral).
    art = core.save_workspace_artifact(
        MEMBER, "sandbox-merge-review", "Sandbox diffs run-connected",
        "# review\n+comment", run_id="run-connected")
    assert art["scope"] == "workspace"
    # Box archive/test proof is an artifact record too.
    core._workspace_box_db().close()
    c = core.db()
    c.execute(
        "INSERT INTO workspace_box_archive"
        "(ts,scope,workspace_id,box_id,name,size,sha256) "
        "VALUES(?,?,?,?,?,?,?)",
        (time.time(), "ws:ws-connected", "ws-connected", "box1",
         "spriteops-box-proof-1.md", 42, "abc"))
    c.commit(); c.close()

    st = core.state(MEMBER)
    assert st["totals"]["sandbox_runs"] == 1
    assert st["totals"]["runs"] >= 1
    assert any(r["source"] == "sandbox" for r in st["runs"]), st["runs"]
    kinds = {a["kind"] for a in st["artifacts"]}
    assert {"sandbox-merge-review", "box-archive"} <= kinds, kinds
    assert st["totals"]["artifacts"] >= 2
    assert st["totals"]["box_archives"] == 1
    # Other workspace sees none of it.
    other = core.state({**MEMBER, "workspace_id": "ws-other",
                        "scope": "ws:ws-other",
                        "actor_id": "someone_else"})
    assert other["totals"]["sandbox_runs"] == 0
    assert not [a for a in other["artifacts"]
                if a["kind"] in ("sandbox-merge-review", "box-archive")]
    # Box action refreshes state/artifacts, not only the Box panel.
    assert "await loadState();route();await loadBox()" in HTML


if __name__ == "__main__":
    test_capability_only_offers_guardrail_choices()
    test_sandbox_and_box_connected_to_totals_and_artifacts()
    print("connected totals tests ok")
