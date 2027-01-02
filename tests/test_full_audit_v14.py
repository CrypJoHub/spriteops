"""Full-audit v14 regressions: dual-session setup/disconnect, ask job
privacy/validation, CSRF origin/content-type, malformed paths."""
import json, os, sys, tempfile, threading, urllib.error, urllib.request
os.environ.setdefault("SPRITEOPS_DATA", tempfile.mkdtemp(prefix="spriteops-v14-"))
os.environ.setdefault("SPRITEOPS_SECRET", "test-secret-v14")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from http.server import ThreadingHTTPServer
from spriteops import core, flycontrol, workos_auth
from spriteops.server import H

def main():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    def req(path, cookie=None, body=None, headers=None, raw=None):
        data = raw if raw is not None else (
            json.dumps(body).encode() if body is not None else None)
        r = urllib.request.Request(base + path, data=data, headers={
            "Content-Type": "application/json",
            **({"Cookie": cookie} if cookie else {}), **(headers or {})},
            method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(r, timeout=20) as x:
                b = x.read()
                try: return x.status, json.loads(b)
                except Exception: return x.status, b.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            b = e.read()
            try: return e.code, json.loads(b)
            except Exception: return e.code, b.decode("utf-8", "replace")

    owner_sid = core.create_session(flycontrol.OWNER, "o")
    owner = "spriteops_session=" + owner_sid
    # Member WorkOS session (dual with leftover owner GitHub cookie).
    auth = {"user": {"id": "user_member", "email": "member@example.com",
                     "email_verified": True},
            "access_token": "x." + __import__("base64").urlsafe_b64encode(
                json.dumps({"sid": "s2", "exp": 9999999999}).encode()
            ).decode().rstrip("=") + ".sig", "refresh_token": "r2"}
    msid = workos_auth.create_session(auth)
    dual = owner + f"; {workos_auth.SESSION_COOKIE}={msid}"

    # 1. Dual identity cannot open/submit WorkOS setup or disconnect owner GH.
    assert req("/workos-setup", dual)[0] == 404
    assert req("/workos-setup", owner)[0] == 200
    assert req("/api/workos/setup", dual,
               {"token": "x", "client_id": "client_x", "api_key": "sk_x"})[0] == 404
    assert req("/api/disconnect", dual, {"provider": "github"})[0] == 403
    assert core.session_user(owner_sid), "owner session must survive dual disconnect"

    # 2. Ask validation + job privacy.
    assert req("/api/ask/start", None, {"question": ""})[0] == 400
    assert req("/api/ask/start", None, {"question": 123})[0] == 400
    assert req("/api/ask", None, {"question": "x" * 4001})[0] == 400
    code, started = req("/api/ask/start", None,
                        {"question": "what is connected in my workspace?",
                         "idempotency_key": "k1"})
    assert code == 202 and started.get("poll_token"), started
    jid, poll = started["id"], started["poll_token"]
    assert req(f"/api/ask/job?id={jid}")[0] == 404          # no token
    assert req(f"/api/ask/job?id={jid}&poll=wrong")[0] == 404
    code, job = req(f"/api/ask/job?id={jid}&poll={poll}")
    assert code == 200 and "poll_token" not in job, job
    # Same idempotency key returns same job (proxy-drop retry), not a dup.
    code, again = req("/api/ask/start", None,
                      {"question": "what is connected in my workspace?",
                       "idempotency_key": "k1"})
    assert code == 202 and again["id"] == jid, again

    # 3. CSRF: cross-origin and non-JSON POSTs refused.
    assert req("/api/sleep", owner, {},
               headers={"Origin": "https://evil.example"})[0] == 403
    assert req("/api/sleep", owner, raw=b"{}",
               headers={"Content-Type": "text/plain"})[0] == 415

    # 4. Malformed paths / validation, no raw leaks.
    for path in ("/%00", "/api/%00", "/" + "a" * 3000):
        code, body = req(path)
        assert code == 404, (path, code, body)
    assert req("/api/box", owner, {"action": 123})[0] == 400
    assert req("/api/dispatch/decide", owner,
               {"id": "abc", "approve": True})[0] == 400
    assert req("/api/dispatch/decide", owner,
               {"id": 1, "approve": "yes"})[0] == 400
    print("full-audit v14 OK")

if __name__ == "__main__":
    main()
