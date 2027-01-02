"""Admin vs user parity: same experience, admin controls hidden only.
Also WorkOS owner-email backfill (pre-email_verified session)."""
import json, os, sys, tempfile, threading, time, urllib.error, urllib.request
os.environ.setdefault("SPRITEOPS_DATA", tempfile.mkdtemp(prefix="spriteops-parity-"))
os.environ.setdefault("SPRITEOPS_SECRET", "test-secret-parity")
os.environ.setdefault("WORKOS_CLIENT_ID", "client_test123")
os.environ.setdefault("WORKOS_API_KEY", "sk_test_dummy")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from http.server import ThreadingHTTPServer
from unittest import mock
from spriteops import core, flycontrol, workos_auth
from spriteops.server import H

def main():
    # --- WorkOS backfill: legacy session, verified flag missing (0) ---
    auth = {"user": {"id": "user_owner", "email": flycontrol.OWNER_EMAIL,
                     "first_name": "Seth", "last_name": "Man"},
            "access_token": "x." + __import__("base64").urlsafe_b64encode(
                json.dumps({"sid": "s1", "exp": time.time() + 3600}).encode()
            ).decode().rstrip("=") + ".sig",
            "refresh_token": "r1"}
    sid = workos_auth.create_session(auth)  # email_verified absent -> 0
    assert workos_auth._public({"id": "user_owner", "email": flycontrol.OWNER_EMAIL,
        "first_name": "", "last_name": "", "email_verified": 0,
        "profile_picture_url": None})["email_verified"] is False
    with mock.patch.object(workos_auth, "_fetch_user", return_value={
            "id": "user_owner", "email": flycontrol.OWNER_EMAIL,
            "email_verified": True}):
        u = workos_auth.session_user(sid)
    assert u["email_verified"] is True, u
    assert flycontrol.is_admin(None, u), "owner WorkOS must be admin after backfill"
    # Unverified impostor with owner email stays non-admin.
    assert not flycontrol.is_admin(None, {"id": "x", "email": flycontrol.OWNER_EMAIL,
                                          "email_verified": False})
    # Persisted: second read needs no fetch.
    with mock.patch.object(workos_auth, "_fetch_user", side_effect=AssertionError):
        assert workos_auth.session_user(sid)["email_verified"] is True

    # --- HTTP parity anon / member / admin ---
    orig = core.fetch_repo_as
    core.fetch_repo_as = lambda repo, user: []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    def req(path, cookie=None, body=None):
        r = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}{path}",
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json",
                     **({"Cookie": cookie} if cookie else {})},
            method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(r, timeout=15) as x:
                raw = x.read()
                try: return x.status, json.loads(raw)
                except Exception: return x.status, raw.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raw = e.read()
            try: return e.code, json.loads(raw)
            except Exception: return e.code, raw.decode("utf-8", "replace")
    try:
        anon = None
        member = "spriteops_session=" + core.create_session("alice", "a")
        admin = "spriteops_session=" + core.create_session(flycontrol.OWNER, "o")
        workos_admin = f"{workos_auth.SESSION_COOKIE}={sid}"
        actors = {"anon": anon, "member": member, "admin": admin,
                  "workos_admin": workos_admin}
        me = {}
        for name, c in actors.items():
            code, me[name] = req("/api/me", c)
            assert code == 200, (name, code)
        assert me["anon"]["role"] == "anonymous" and not me["anon"]["is_admin"]
        assert me["member"]["role"] == "member" and not me["member"]["is_admin"]
        assert me["admin"]["role"] == "owner" and me["admin"]["is_admin"]
        assert me["workos_admin"]["role"] == "owner" and me["workos_admin"]["is_admin"], me["workos_admin"]
        # Same /api/me shape for everyone; only values/admin fields differ.
        assert len({tuple(sorted(v.keys())) for v in me.values()}) == 1
        assert me["member"]["owner_connector"] is None
        assert me["anon"]["owner_connector"] is None

        # State/connectors/box/sandboxes: same shape, no owner leak.
        for path in ("/api/state", "/api/connectors", "/api/box", "/api/sandboxes"):
            got = {}
            for name, c in actors.items():
                code, got[name] = req(path, c)
                assert code == 200, (path, name, code, got[name])
            if path != "/api/box":
                # Signed-in parity: member == admin == workos-admin shape.
                # (Anonymous is read-only and may carry an extra note.)
                shapes = {tuple(sorted(got[n].keys())) for n in
                          ("member", "admin", "workos_admin")}
                assert len(shapes) == 1, (path, shapes)
            for name in ("anon", "member"):
                blob = json.dumps(got[name])
                assert flycontrol.OWNER_EMAIL not in blob, (path, name)
            if path == "/api/connectors":
                rows = got["anon"].get("connectors") or []
                assert not [r for r in rows if r.get("connected")]
                rows = got["member"].get("connectors") or []
                conn = [r for r in rows if r.get("connected")]
                # Member sees only her own GitHub, never owner's.
                assert all(r.get("account") in ("alice", None) for r in conn), conn
                assert not any("CrypJo" in json.dumps(r) for r in conn)
            if path == "/api/state":
                assert got["anon"]["watchlist"] == []
                # member/admin both get full state keys (parity)
                assert set(got["member"]) == set(got["admin"])

        # Admin-only surfaces hidden/denied for member+anon, open for admin.
        for path in ("/oauth-setup?provider=box", "/api/fly"):
            assert req(path, anon)[0] in (401, 403, 404), path
            assert req(path, member)[0] in (401, 403, 404), path
            code, _ = req(path, admin)
            assert code == 200, (path, code)
            code, _ = req(path, workos_admin)
            assert code == 200, (path, "workos_admin", code)

        # Ask works for member and admin alike (same endpoint/shape).
        for name, c in (("member", member), ("admin", admin)):
            code, d = req("/api/ask", c, {"question": "what can you do?"})
            assert code == 200 and d.get("answer"), (name, code, d)
        # Connect endpoint: member/admin reach validation, anon denied.
        assert req("/api/connect", anon, {"provider": "openai", "api_key": "x"})[0] in (401, 403)
        for name, c in (("member", member), ("admin", admin)):
            code, d = req("/api/connect", c, {"provider": "nope", "api_key": "x"})
            assert code in (400, 403, 404, 422), (name, code, d)
        # Manual wake: anon denied; member/admin not owner-data based.
        assert req("/api/watch", anon, {"repo": "alice/app"})[0] == 401
        print("admin/user parity tests ok")
    finally:
        srv.shutdown(); core.fetch_repo_as = orig

if __name__ == "__main__":
    main()
