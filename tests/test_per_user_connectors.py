"""Per-user connector status: owner gateway never leaks to others."""
import base64, json, os, sys, tempfile, threading, time, urllib.error, urllib.request
os.environ.setdefault("SPRITEOPS_DATA", tempfile.mkdtemp(prefix="spriteops-peruser-"))
os.environ.setdefault("SPRITEOPS_SECRET", "test-secret-for-per-user-connectors")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from http.server import ThreadingHTTPServer
from spriteops import core, flycontrol, workos_auth
from spriteops.server import H

OWNER_GW = {
    "available": [
        {"provider": "slack", "display_name": "Slack", "setup_url": "https://owner.example/slack"},
        {"provider": "github", "display_name": "GitHub", "setup_url": "https://owner.example/github"},
        {"provider": "box", "display_name": "Box", "setup_url": "https://owner.example/box"},
        {"provider": "notion", "display_name": "Notion", "setup_url": "https://owner.example/notion"},
    ],
    "connections": [
        {"provider": "github", "provider_account_name": "CrypJoHub"},
        {"provider": "box", "provider_account_name": "Box (CrypJo Hub)"},
        {"provider": "slack", "provider_account_name": "Owner Slack"},
    ],
}

def by(cat, provider):
    return next(c for c in cat["connectors"] if c["provider"] == provider)

def test_scoped_catalog_box_and_status():
    orig_gw, orig_box = core.gateway_list, core._box.status
    core.gateway_list = lambda: OWNER_GW
    core._box.status = lambda: {"connected": True, "provider": "box",
                                "account": "Box (CrypJo Hub)", "folder": "SpriteOps Archive",
                                "file_count": 7, "files": [{"name": "secret.md"}],
                                "token_on_sprite": False}
    try:
        owner = {"role": "owner", "github": {"login": "CrypJoHub", "token": "x"}}
        alice = {"role": "member", "workspace_id": "ws-alice",
                 "github": {"login": "alice-gh", "token": "a"}}
        bob = {"role": "member", "workspace_id": "ws-bob",
               "github": {"login": "bob-gh", "token": "b"}}
        anon = {"role": "anonymous"}
        core.save_box_connection("ws:ws-alice", "Alice Box", "alice-box-token")
        core.save_connector_connection("ws:ws-alice", "slack", "Alice Slack", "tok")
        core.save_connector_connection("ws:ws-bob", "notion", "Bob Notion", "tok")

        oc = core.connectors_catalog(owner)
        assert by(oc, "github")["account"] == "CrypJoHub"
        assert by(oc, "box")["account"] == "Box (CrypJo Hub)"
        assert by(oc, "slack")["connected"] is True

        ac = core.connectors_catalog(alice)
        assert by(ac, "github")["account"] == "alice-gh"
        assert by(ac, "box")["account"] == "Alice Box"
        assert by(ac, "slack")["account"] == "Alice Slack"
        assert by(ac, "notion")["connected"] is False
        blob = json.dumps(ac)
        assert "CrypJoHub" not in blob and "CrypJo Hub" not in blob
        assert "Owner Slack" not in blob and "owner.example" not in blob
        assert all(c["status"] for c in ac["connectors"])

        bc = core.connectors_catalog(bob)
        assert by(bc, "github")["account"] == "bob-gh"
        assert by(bc, "box")["connected"] is False
        assert by(bc, "slack")["connected"] is False
        assert by(bc, "notion")["account"] == "Bob Notion"

        nc = core.connectors_catalog(anon)
        assert nc["connected"] == []
        assert all(not c["connected"] and not c["account"] for c in nc["connectors"])
        assert "CrypJo" not in json.dumps(nc)
        assert "owner.example" not in json.dumps(nc)
        # default call fails closed too
        assert core.connectors_catalog()["connected"] == []

        assert core.box_status(owner)["account"] == "Box (CrypJo Hub)"
        ab = core.box_status(alice)
        assert ab["connected"] and ab["account"] == "Alice Box" and ab["archived"] == []
        bb = core.box_status(bob)
        assert not bb["connected"] and bb["account"] is None
        nb = core.box_status(anon)
        assert not nb["connected"] and "CrypJo" not in json.dumps(nb)

        assert "Alice Box" in core.connector_status("box", alice["github"], actor=alice)["answer"]
        assert "not connected for your workspace" in core.connector_status("box", bob["github"], actor=bob)["answer"]
        assert "Alice Slack" in core.connector_status("slack", alice["github"], actor=alice)["answer"]
        assert "not connected" in core.connector_status("slack", bob["github"], actor=bob)["answer"]
        all_anon = core.connector_status("all", None, actor=anon)
        assert all_anon["connected"] == 0 and "CrypJo" not in all_anon["answer"]
    finally:
        core.gateway_list, core._box.status = orig_gw, orig_box

def test_http_anonymous_and_member_sessions():
    orig_gw = core.gateway_list
    core.gateway_list = lambda: OWNER_GW
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    def get(path, cookie=None):
        req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}{path}",
                                     headers={"Cookie": cookie} if cookie else {})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)
    try:
        anon = get("/api/connectors")
        assert anon["connected"] == [] and "CrypJo" not in json.dumps(anon)
        assert get("/api/box")["connected"] is False
        assert get("/api/me")["owner_connector"] is None
        sid = core.create_session("alice-gh", "alice-token")
        cookie = f"spriteops_session={sid}"
        mine = get("/api/connectors", cookie)
        assert by(mine, "github")["account"] == "alice-gh"
        assert by(mine, "box")["connected"] is False
        assert "CrypJo" not in json.dumps(mine)
        assert get("/api/me", cookie)["user"] == "alice-gh"
    finally:
        srv.shutdown(); core.gateway_list = orig_gw


def _workos_cookie(user_id, email, first="Sethmqn"):
    auth = {"user": {"id": user_id, "email": email, "first_name": first,
                     "last_name": "", "email_verified": True},
            "access_token": "x." + base64.urlsafe_b64encode(json.dumps(
                {"sid": "s-" + user_id, "exp": time.time() + 3600}).encode()
            ).decode().rstrip("=") + ".sig",
            "refresh_token": "r-" + user_id}
    return f"{workos_auth.SESSION_COOKIE}=" + workos_auth.create_session(auth)

def test_dual_session_fresh_workspace_no_owner_leak():
    """Regression: fresh member workspace in a browser that still holds
    the owner's GitHub session initially showed GitHub CrypJoHub and
    Box CrypJo Hub. The WorkOS identity must bind the actor; a GitHub
    session disagreeing on owner-ness is suppressed, not elevated."""
    orig_gw, orig_box = core.gateway_list, core._box.status
    core.gateway_list = lambda: OWNER_GW
    core._box.status = lambda: {"connected": True, "provider": "box",
                                "account": "Box (CrypJo Hub)",
                                "folder": "SpriteOps Archive", "file_count": 7,
                                "files": [], "token_on_sprite": False}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    def get(path, cookie=None):
        req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}{path}",
                                     headers={"Cookie": cookie} if cookie else {})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)
    try:
        member = _workos_cookie("user_sethmqn", "sethmqn@example.com")
        owner_w = _workos_cookie("user_owner2", flycontrol.OWNER_EMAIL, "Seth")
        owner_gh = "spriteops_session=" + core.create_session("CrypJoHub", "o")
        alice_gh = "spriteops_session=" + core.create_session("alice-gh", "a")

        # Fresh member workspace + leftover owner GitHub cookie: clean.
        both = member + "; " + owner_gh
        code, me = get("/api/me", both)
        assert me["role"] == "member" and me["user"] is None, me
        assert me["workspace"] and me["workspace"]["name"] == "Sethmqn's workspace"
        assert me["owner_connector"] is None
        assert not me["box"]["connected"] and "CrypJo" not in json.dumps(me)
        code, cat = get("/api/connectors", both)
        assert cat["scope"] == "member" and cat["connected"] == [], cat
        assert "CrypJo" not in json.dumps(cat)
        assert get("/api/box", both)[1]["connected"] is False
        code, st = get("/api/state", both)
        assert st["role"] == "member" and st["watchlist"] == []
        # Owner repos must not list inside the member workspace.
        code, repos = get("/api/repos", both)
        assert code == 401 and repos["account"] is None, repos

        # Member WorkOS + own member GitHub: own GitHub shows, Box not.
        code, cat = get("/api/connectors", member + "; " + alice_gh)
        assert by(cat, "github")["account"] == "alice-gh"
        assert by(cat, "box")["connected"] is False
        assert "CrypJo" not in json.dumps(cat)

        # Owner WorkOS + leftover member GitHub: admin, gateway shows,
        # member GitHub identity suppressed.
        code, me = get("/api/me", owner_w + "; " + alice_gh)
        assert me["role"] == "owner" and me["user"] is None, me
        code, cat = get("/api/connectors", owner_w + "; " + alice_gh)
        assert by(cat, "github")["account"] == "CrypJoHub"

        # Owner WorkOS + owner GitHub, and owner GitHub alone: unchanged.
        for cookie in (owner_w + "; " + owner_gh, owner_gh, owner_w):
            code, me = get("/api/me", cookie)
            assert me["role"] == "owner", me
            code, cat = get("/api/connectors", cookie)
            assert by(cat, "github")["account"] == "CrypJoHub"
            assert by(cat, "box")["account"] == "Box (CrypJo Hub)"

        # Core defense in depth: contradictory actor dicts fail closed.
        a = core._connector_actor({"role": "member", "workspace_id": "ws-x",
                                   "github": {"login": "CrypJoHub", "token": "o"},
                                   "scope": "owner", "github_login": "CrypJoHub"})
        assert a["github"] is None and a["scope"] == "ws:ws-x"
        assert a["github_login"] == ""
        a = core._connector_actor({"github": {"login": "CrypJoHub", "token": "o"},
                                   "workos": {"id": "u1", "email": "m@example.com",
                                              "email_verified": True}})
        assert a["role"] == "member" and a["github"] is None
        rep = core.connector_status(
            "github", {"login": "CrypJoHub", "token": "o"},
            actor={"role": "member", "workspace_id": "ws-x",
                   "github": {"login": "CrypJoHub", "token": "o"}})
        assert rep["connected"] is False and "CrypJo" not in rep["answer"]

        # Static: in-flight connector/me loads drop stale identities.
        html = open(os.path.join(os.path.dirname(__file__), "..",
                                 "static", "index.html")).read()
        assert "if(_identityEpoch!==ep+(cleared?1:0))return;window._cat=cat" in html
        assert "if(_identityEpoch!==ep+(cleared?1:0))return;window._me=me" in html
    finally:
        srv.shutdown(); core.gateway_list, core._box.status = orig_gw, orig_box

if __name__ == "__main__":
    test_scoped_catalog_box_and_status()
    test_http_anonymous_and_member_sessions()
    test_dual_session_fresh_workspace_no_owner_leak()
    print("per-user connector tests ok")
