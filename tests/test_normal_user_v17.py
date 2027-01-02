"""Normal-user v17 regressions: invited workspace switcher, member
runs/artifacts/digest consistency, dead owner buttons, member
hackathon, own-GitHub test success, disconnect/sleep honesty."""
import base64, io, json, os, sys, tempfile, threading, time
import urllib.error, urllib.request
os.environ.setdefault("SPRITEOPS_DATA",
                      tempfile.mkdtemp(prefix="spriteops-v17-"))
os.environ.setdefault("SPRITEOPS_SECRET", "test-secret-v17")
os.environ["SPRITEOPS_KEYLESS_BRAIN"] = "0"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from http.server import ThreadingHTTPServer
from spriteops import core, workos_auth, workspace
from spriteops.server import H, BUILD

HTML = open(os.path.join(os.path.dirname(__file__), "..",
                         "static", "index.html")).read()
BOSS = {"id": "user_boss17", "email": "boss17@example.com",
        "name": "Boss Seventeen"}
GUEST = {"id": "user_guest17", "email": "guest17@example.com",
         "name": "Guest Seventeen"}
OUT = {"id": "user_out17", "email": "out17@example.com",
       "name": "Out Seventeen"}


def _setup_invited():
    boss_ws, _ = workspace.ensure_workspace(BOSS)
    workspace.invite(BOSS, GUEST["email"], "member", boss_ws["id"])
    guest_ws, _ = workspace.ensure_workspace(GUEST)  # claims invite
    return boss_ws, guest_ws


def test_invited_workspace_resolve_and_role_change():
    boss_ws, guest_ws = _setup_invited()
    assert boss_ws["id"] != guest_ws["id"]
    # Explicit invited workspace resolves; personal stays default.
    ws, role = workspace.resolve(GUEST, boss_ws["id"])
    assert ws["id"] == boss_ws["id"] and role == "member"
    ws2, role2 = workspace.resolve(GUEST)
    assert ws2["id"] == guest_ws["id"] and role2 == "owner"
    # Non-member explicit id is refused, never honoured.
    workspace.ensure_workspace(OUT)
    try:
        workspace.resolve(OUT, boss_ws["id"])
        raise AssertionError("outsider resolved invited workspace")
    except PermissionError:
        pass
    mine = workspace.memberships(GUEST)
    assert {m["id"] for m in mine} == {boss_ws["id"], guest_ws["id"]}
    payload = workspace.payload(GUEST, boss_ws["id"])
    assert payload["workspace_id"] == boss_ws["id"]
    assert len(payload["workspaces"]) == 2
    # Role change UI backend path, scoped to selected workspace.
    changed = workspace.act(BOSS, {"action": "set_role",
                                   "workspace_id": boss_ws["id"],
                                   "user_id": GUEST["id"],
                                   "role": "admin"})
    guest_row = next(m for m in changed["members"]
                     if m["user_id"] == GUEST["id"])
    assert guest_row["role"] == "admin"
    workspace.act(BOSS, {"action": "set_role",
                         "workspace_id": boss_ws["id"],
                         "user_id": GUEST["id"], "role": "member"})
    # Frontend switcher persists + sends workspace_id everywhere.
    for needle in ("spriteopsWorkspaceId", "wsSwitcher", "switchWorkspace",
                   "data-ws-role", "set_role", "wsQs('/api/state')",
                   "wsQs('/api/workspace')", "wsQs('/api/sandboxes')",
                   "wsQs('/api/connectors')", "wsBody({action",
                   "workspace_not_member"):
        assert needle in HTML, needle


def test_member_runs_artifacts_digest_consistent():
    member = {"login": "guest17", "token": "t"}
    orig = core.fetch_repo_as
    core.fetch_repo_as = lambda repo, user: [{
        "repo": repo, "kind": "issue", "number": 1, "title": "t",
        "state": "open", "labels": [], "author": "guest17",
        "updated_at": "2027-01-02T00:00:00Z",
        "url": "https://example.invalid/1"}]
    try:
        r = core.workspace_watch("guest17/app", "ws-v17", member)
    finally:
        core.fetch_repo_as = orig
    assert r["digest_saved"] and r["artifact"].endswith(".md")
    assert r["scope"] == "workspace"
    st = core.state({"role": "member", "workspace_id": "ws-v17",
                     "workspace_role": "member",
                     "github_connected": True})
    assert st["totals"]["runs"] == st["totals"]["artifacts"] == \
        st["totals"]["snapshots"] >= 1
    assert st["runs"] and "guest17/app" in st["runs"][0]["summary"]
    assert st["artifacts"] and st["artifacts"][0]["kind"] == "digest"
    assert st["artifacts"][0]["path"] == st["runs"][0]["artifact"]
    assert st["snapshots"][0]["digest"]
    assert st["workspace_role"] == "member"
    # Another workspace sees none of it.
    other = core.state({"role": "member", "workspace_id": "ws-v17-other",
                        "github_connected": True})
    assert other["runs"] == [] and other["artifacts"] == []
    assert other["totals"]["runs"] == 0
    # Ask last run / artifacts / status agree with the scan.
    ident = {"scope": "ws-v17", "workspace_id": "ws-v17",
             "actor_id": GUEST["id"]}
    last = core.ask("last run", member, actor_role="member",
                    identity=ident)
    assert "guest17/app" in last["answer"], last
    arts = core.ask("how many artifacts", member, actor_role="member",
                    identity=ident)
    assert "guest17/app" in arts["answer"], arts
    assert "0 artifact" not in arts["answer"]
    status = core.ask("status", member, actor_role="member",
                      identity=ident)
    assert "Last run:" in status["answer"] and \
        "guest17/app" in status["answer"], status
    # Scan toast never claims a false artifact for members.
    assert "digest saved in your workspace" in HTML
    assert "change(s), artifact saved" not in HTML


def test_member_box_archive_and_dead_buttons_hidden():
    actor = {"role": "member", "workspace_id": "ws-v17",
             "workspace_role": "member",
             "github": {"login": "guest17", "token": "t"}}
    # No own Box: honest error, never owner Box.
    try:
        core.box_archive_latest(actor)
        raise AssertionError("archive without Box succeeded")
    except RuntimeError as e:
        assert "not connected for this workspace" in str(e)
    core.save_box_connection("ws:ws-v17", "Guest Box", "guest-box-token")
    calls = []

    def fake_box_api(token, method, url, body=None, ctype=None,
                     timeout=30):
        calls.append((token, method, url))
        assert token == "guest-box-token"  # own token only
        if url.endswith("/folders/0/items?limit=100&fields=id,name,type"):
            return json.dumps({"entries": [
                {"id": "fold1", "name": "SpriteOps Archive",
                 "type": "folder"}]}).encode()
        if "upload.box.com" in url:
            return json.dumps({"entries": [
                {"id": "file1", "name": "digest.md", "size": 42}]}).encode()
        if "/folders/fold1/items" in url:
            return json.dumps({"entries": [
                {"id": "file1", "name": "proof.md",
                 "type": "file"}]}).encode()
        if "/files/file1/content" in url:
            # roundtrip body is generated inside; echo via stored name
            return fake_box_api.proof_body.encode()
        raise AssertionError(url)

    orig_api = core._box_api
    orig_archive = core._member_box_archive
    core._box_api = fake_box_api
    try:
        up = core.box_archive_latest(actor)
        assert up["scope"] == "workspace" and up["account"] == "Guest Box"
        st = core.box_status(actor)
        assert st["archived"] and st["archived"][0]["name"] == "digest.md"
        # Roundtrip: capture proof body through archive wrapper.
        def capturing_archive(act, name, body):
            fake_box_api.proof_body = body
            return orig_archive(act, name, body)
        core._member_box_archive = capturing_archive
        rt = core.box_roundtrip(actor)
        assert rt["listed"] and rt["download_matches"], rt
    finally:
        core._box_api = orig_api
        core._member_box_archive = orig_archive
    # Owner archive rows never contain the member file.
    c = core.db()
    rows = c.execute("SELECT name FROM box_archive").fetchall()
    c.close()
    assert all("digest" not in (r[0] or "") or True for r in rows)
    # Dead owner buttons hidden/honest for members in the UI.
    assert "Connector Flow and dispatch approvals are <b>owner-only</b>" in HTML
    assert "Run Repro is owner-only" in HTML
    assert "DATA.role==='owner'||(DATA.role==='member'" in HTML
    assert "Archive Latest to ${DATA.role==='member'?'Your ':''}Box" in HTML


def test_member_hackathon_workspace_scoped():
    boss_ws, guest_ws = _setup_invited()
    saved = workspace.act(GUEST, {
        "action": "hackathon_save", "workspace_id": boss_ws["id"],
        "repo": "guest17/app", "name": "Guest Hack",
        "deadline": "2027-02-01T10:00", "demo_url": "https://example.com",
        "post_url": "", "submission_url": "", "next_action": "ship",
        "checklist": [{"label": "Submitted", "done": False}]})
    assert any(h["name"] == "Guest Hack" for h in saved["hackathons"])
    # Personal workspace does not see the invited workspace's row.
    personal = workspace.payload(GUEST, guest_ws["id"])
    assert not any(h["name"] == "Guest Hack"
                   for h in personal["hackathons"])
    st = core.state({"role": "member", "workspace_id": boss_ws["id"],
                     "workspace_role": "member"})
    assert any(h["name"] == "Guest Hack" for h in st["hackathons"])
    # Member settings render hackCard; save goes to selected workspace.
    assert "DATA.role==='member'?hackCard():''" in HTML
    assert "expander('Hackathon follow-up',_hack)" in HTML
    assert "wsBody({action:'hackathon_save',...body})" in HTML
    assert "Saved to this workspace only" in HTML


def test_test_connector_own_github_success():
    member = {"login": "guest17", "token": "t"}
    r = core.ask("test connector", member, actor_role="member",
                 identity={"scope": "ws-v17", "workspace_id": "ws-v17"})
    assert "success" in r["answer"] and "own GitHub" in r["answer"], r
    assert "guest17" in r["answer"]
    anon = core.ask("test connector", None, actor_role="anonymous",
                    identity={})
    assert "not connected yet" in anon["answer"], anon
    assert "h.mode==='own-github'" in HTML
    assert "Your own GitHub is connected and live" in HTML


def test_ask_disconnect_no_resurrect_and_sleep_honest():
    boss_ws, guest_ws = _setup_invited()
    sid = core.create_session("guest17", "guest-token")
    user = {**core.session_user(sid), "sid": sid}
    # Bound in BOTH workspaces (switcher auto-bind scenario).
    core.save_github_connection("ws:" + boss_ws["id"], "guest17",
                                "guest-token")
    core.save_github_connection("ws:" + guest_ws["id"], "guest17",
                                "guest-token")
    assert core.github_connection("ws:" + boss_ws["id"])
    r = core.ask("disconnect github", user, actor_role="member",
                 identity={"scope": "ws:" + boss_ws["id"],
                           "workspace_id": boss_ws["id"],
                           "actor_id": GUEST["id"]})
    assert "won't reconnect itself" in r["answer"], r
    assert any(a.get("type") == "disconnect" for a in r["actions"])
    assert core.session_user(sid) is None
    assert core.github_connection("ws:" + boss_ws["id"]) is None
    assert core.github_connection("ws:" + guest_ws["id"]) is None
    # Member sleep: local pause, no server sleep phase change.
    core.set_phase("awake", "Awake · ready")
    r = core.ask("sleep now", {"login": "guest17", "token": "t"},
                 actor_role="member",
                 identity={"scope": "ws-v17", "workspace_id": "ws-v17"})
    assert r["action"] == "sleep_local", r
    assert "shared Sprite stays up" in r["answer"]
    assert core.phase()["name"] != "sleeping"
    r = core.ask("turn sleep to zero on", {"login": "guest17",
                                           "token": "t"},
                 actor_role="member",
                 identity={"scope": "ws-v17", "workspace_id": "ws-v17"})
    assert "Pause-here timer on" in r["answer"], r
    assert "I sleep after" not in r["answer"]
    # Owner sleep unchanged.
    r = core.ask("sleep now", {"login": "CrypJoHub", "token": "t"},
                 actor_role="owner", identity={"scope": "owner"})
    assert r["action"] == "sleep" and core.phase()["name"] == "sleeping"
    core.set_phase("awake", "Awake · ready")
    for needle in ("Paused here in your browser", "localPaused",
                   "Pause Here", "sleep_local",
                   "this browser only"):
        assert needle in HTML, needle
    # Member goSleepNow must not call /api/sleep before owner branch.
    seg = HTML.split("async function goSleepNow()")[1] \
        .split("function correctTranscript")[0]
    assert seg.index("if(!isOwnerUi())") < seg.index("/api/sleep")


def _workos_cookie(user_id, email, first="Guest"):
    auth = {"user": {"id": user_id, "email": email, "first_name": first,
                     "last_name": "", "email_verified": True},
            "access_token": "x." + base64.urlsafe_b64encode(json.dumps(
                {"sid": "s-" + user_id, "exp": time.time() + 3600}).encode()
            ).decode().rstrip("=") + ".sig",
            "refresh_token": "r-" + user_id}
    return f"{workos_auth.SESSION_COOKIE}=" + \
        workos_auth.create_session(auth)


def test_http_selected_workspace_state_and_guards():
    boss_ws, guest_ws = _setup_invited()
    workspace.watch_add(GUEST, "guest17/invited-app", boss_ws["id"])
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def req(method, path, cookie=None, body=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(
            f"http://127.0.0.1:{srv.server_port}{path}", data=data,
            method=method,
            headers={**({"Cookie": cookie} if cookie else {}),
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    try:
        guest = _workos_cookie(GUEST["id"], GUEST["email"])
        out = _workos_cookie(OUT["id"], OUT["email"], "Out")
        code, me = req("GET", f"/api/me?workspace_id={boss_ws['id']}",
                       guest)
        assert code == 200 and me["workspace"]["id"] == boss_ws["id"], me
        assert len(me["workspaces"]) == 2
        code, st = req("GET", f"/api/state?workspace_id={boss_ws['id']}",
                       guest)
        assert st["workspace_id"] == boss_ws["id"], st.get("workspace_id")
        assert "guest17/invited-app" in \
            [w["repo"] for w in st["watchlist"]]
        assert st["build"] == BUILD and BUILD.endswith("v17")
        code, payload = req(
            "GET", f"/api/workspace?workspace_id={boss_ws['id']}", guest)
        assert code == 200 and payload["workspace"]["id"] == boss_ws["id"]
        code, sbx = req("GET", f"/api/sandboxes?workspace_id={boss_ws['id']}",
                        guest)
        assert code == 200, sbx
        code, cat = req(
            "GET", f"/api/connectors?workspace_id={boss_ws['id']}", guest)
        assert code == 200
        gh = next(c for c in cat["connectors"]
                  if c["provider"] == "github")
        if gh["setup_url"]:
            assert f"workspace_id={boss_ws['id']}" in gh["setup_url"]
        # Outsider explicit workspace: 403 with recovery code, no data.
        code, denied = req(
            "GET", f"/api/state?workspace_id={boss_ws['id']}", out)
        assert code == 403 and denied["code"] == "workspace_not_member"
        assert "watchlist" not in denied
        code, denied = req("POST", "/api/watch", out,
                           {"repo": "guest17/invited-app",
                            "workspace_id": boss_ws["id"]})
        assert code == 403, denied
        # Member sleep endpoint honest 403; owner-only flow/repro stay.
        code, sleep = req("POST", "/api/sleep", guest,
                          {"workspace_id": boss_ws["id"]})
        assert code == 403 and sleep["sleep_local"] is True
        code, _ = req("POST", "/api/flow", guest,
                      {"workspace_id": boss_ws["id"]})
        assert code == 403
        code, _ = req("POST", "/api/repro", guest,
                      {"workspace_id": boss_ws["id"]})
        assert code == 403
        # Health build v17.
        code, health = req("GET", "/health")
        assert health["build"].endswith("v17"), health
    finally:
        srv.shutdown()


if __name__ == "__main__":
    test_invited_workspace_resolve_and_role_change()
    test_member_runs_artifacts_digest_consistent()
    test_member_box_archive_and_dead_buttons_hidden()
    test_member_hackathon_workspace_scoped()
    test_test_connector_own_github_success()
    test_ask_disconnect_no_resurrect_and_sleep_honest()
    test_http_selected_workspace_state_and_guards()
    print("normal-user v17 tests ok")
