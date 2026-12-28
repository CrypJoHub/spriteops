"""SpriteOps HTTP service. Stdlib only; wakes on HTTP (Sprite sleep/wake)."""
import json, mimetypes, os, secrets, urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse
from . import core, flycontrol, rotate_secret, tts

STATIC = Path(__file__).resolve().parent.parent / "static"

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, body, ctype="application/json", cookie=None, headers=None):
        b = body if isinstance(body, bytes) else (
            json.dumps(body).encode() if ctype == "application/json" else body.encode())
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        # API/auth responses carry per-user state: never cache them.
        self.send_header("Cache-Control", "no-store" if ctype == "application/json"
                         or ctype.startswith("text/html") else "public, max-age=86400")
        if cookie: self.send_header("Set-Cookie", cookie)
        for k, v in (headers or {}).items(): self.send_header(k, v)
        self.end_headers(); self.wfile.write(b); self.wfile.flush()
    _ROTATE_HEADERS = {
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
            "script-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; "
            "frame-ancestors 'none'"}
    def _rotate_page(self, code, page):
        return self._send(code, page, "text/html; charset=utf-8",
                          headers=self._ROTATE_HEADERS)
    def _sid(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            if part.strip().startswith("spriteops_session="):
                return part.strip().split("=", 1)[1]
        return None
    def _redirect(self, url, cookie=None):
        self.send_response(302); self.send_header("Location", url)
        if cookie: self.send_header("Set-Cookie", cookie)
        self.end_headers()
    def _tts(self, text):
        try:
            audio, hit = tts.synthesize(text)
        except Exception as e:
            return self._send(503, {"error": f"server TTS unavailable: {e}"})
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Content-Length", str(len(audio)))
        self.send_header("Cache-Control", "private, max-age=86400")
        self.send_header("X-TTS-Voice", getattr(tts, "LAST_VOICE", tts.VOICE))
        self.send_header("X-TTS-Cache", "hit" if hit else "miss")
        self.end_headers()
        for i in range(0, len(audio), 16384):  # stream in chunks
            self.wfile.write(audio[i:i+16384]); self.wfile.flush()
    def do_GET(self):
        path = unquote(urlparse(self.path).path)
        if path == rotate_secret.PATH:
            code, page = rotate_secret.handle_get()
            return self._rotate_page(code, page)
        if path == "/api/connectors": return self._send(200, core.connectors_catalog())
        if path == "/api/hackathon":
            qs = urllib.parse.parse_qs(urlparse(self.path).query)
            return self._send(200, {"hackathon": core.get_hackathon((qs.get("repo") or [""])[0]),
                                    "hackathons": core.state()["hackathons"]})
        if path == "/api/me":
            u = core.session_user(self._sid())
            return self._send(200, {"user": u["login"] if u else None,
                                    "oauth_configured": core.oauth_configured(),
                                    "owner_connector": core.connector_mode()})
        if path == "/api/repos":
            # Per-user only: never fall back to the org owner's connector,
            # or every visitor would see the owner's repo list.
            u = core.session_user(self._sid())
            if not u:
                return self._send(401, {"error": "Connect GitHub to load your repos.",
                                        "repos": [], "account": None})
            try:
                return self._send(200, {"repos": core.list_repos(u["token"]),
                                        "account": u["login"]})
            except Exception as e:
                return self._send(400, {"error": str(e)})
        if path == "/auth/github":
            if not core.oauth_configured():
                return self._send(503, {"error": "Per-user GitHub OAuth not configured yet. "
                    "Owner must create a GitHub OAuth app and set GITHUB_OAUTH_CLIENT_ID, "
                    "GITHUB_OAUTH_CLIENT_SECRET and SPRITEOPS_SECRET on the Sprite."})
            state = secrets.token_urlsafe(16)
            q = urllib.parse.urlencode({"client_id": os.environ["GITHUB_OAUTH_CLIENT_ID"],
                "scope": "repo read:org", "state": state,
                "redirect_uri": os.environ.get("SPRITEOPS_PUBLIC_URL",
                    "https://spriteops-cal6v.sprites.app") + "/auth/github/callback"})
            return self._redirect("https://github.com/login/oauth/authorize?" + q,
                f"spriteops_oauth_state={state}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=600")
        if path == "/auth/github/callback":
            qs = urllib.parse.parse_qs(urlparse(self.path).query)
            code = (qs.get("code") or [""])[0]
            state = (qs.get("state") or [""])[0]
            cookie_state = ""
            for part in (self.headers.get("Cookie") or "").split(";"):
                if part.strip().startswith("spriteops_oauth_state="):
                    cookie_state = part.strip().split("=", 1)[1]
            clear = "spriteops_oauth_state=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0"
            if qs.get("error"):
                return self._send(400, {"error": "GitHub sign-in was cancelled or denied."}, cookie=clear)
            if not code:
                return self._send(400, {"error": "GitHub OAuth failed: missing code."}, cookie=clear)
            import hmac as _hmac
            if not cookie_state or not _hmac.compare_digest(state, cookie_state):
                return self._send(400, {"error": "GitHub OAuth failed: state mismatch. Start Connect again."}, cookie=clear)
            if not core.oauth_configured():
                return self._send(503, {"error": "Per-user GitHub OAuth not configured yet."}, cookie=clear)
            try:
                data = urllib.parse.urlencode({
                    "client_id": os.environ.get("GITHUB_OAUTH_CLIENT_ID", ""),
                    "client_secret": os.environ.get("GITHUB_OAUTH_CLIENT_SECRET", ""),
                    "code": code,
                    "redirect_uri": os.environ.get("SPRITEOPS_PUBLIC_URL",
                        "https://spriteops-cal6v.sprites.app") + "/auth/github/callback"}).encode()
                req = urllib.request.Request("https://github.com/login/oauth/access_token", data=data,
                    headers={"Accept": "application/json", "User-Agent": "SpriteOps"})
                with urllib.request.urlopen(req, timeout=20) as r:
                    tok = json.load(r).get("access_token")
                if not tok:
                    return self._send(400, {"error": "GitHub OAuth failed"}, cookie=clear)
                req = urllib.request.Request("https://api.github.com/user",
                    headers={"Authorization": f"Bearer {tok}", "User-Agent": "SpriteOps"})
                with urllib.request.urlopen(req, timeout=20) as r:
                    login = json.load(r)["login"]
            except urllib.error.HTTPError:
                return self._send(400, {"error": "GitHub OAuth failed"}, cookie=clear)
            except Exception:
                return self._send(502, {"error": "GitHub OAuth exchange failed. Try Connect again."}, cookie=clear)
            sid = core.create_session(login, tok)
            self.send_response(302); self.send_header("Location", "/connectors")
            self.send_header("Set-Cookie", clear)
            self.send_header("Set-Cookie",
                f"spriteops_session={sid}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=2592000")
            self.end_headers(); return
        if path in ("/", "/index.html", "/overview", "/watchlist", "/runs", "/digest", "/artifacts", "/connectors", "/settings"):
            return self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/tts":
            qs = urllib.parse.parse_qs(urlparse(self.path).query)
            return self._tts((qs.get("text") or [""])[0])
        if path == "/api/fly":
            u = core.session_user(self._sid())
            if not flycontrol.is_owner(u):
                return self._send(403, {"error": "Fly controls are owner-only. Connect the owner GitHub account.",
                                        "configured": flycontrol.configured(), "owner_only": True})
            qs = urllib.parse.parse_qs(urlparse(self.path).query)
            return self._send(200, flycontrol.overview((qs.get("period") or ["month"])[0]))
        if path == "/api/state": return self._send(200, core.state())
        if path == "/api/phase": return self._send(200, core.phase())
        if path == "/health": return self._send(200, {"ok": True, "mode": core.connector_mode(), "phase": core.phase()})
        target = (STATIC / path.lstrip("/")).resolve()
        if STATIC.resolve() in target.parents and target.is_file():
            return self._send(200, target.read_bytes(),
                              mimetypes.guess_type(target.name)[0] or "application/octet-stream")
        return self._send(404, {"error": "not found"})
    def do_POST(self):
        if unquote(urlparse(self.path).path) == rotate_secret.PATH:
            try:
                length = int(self.headers.get("Content-Length", 0))
            except ValueError:
                length = 0
            if length > 8192:
                return self._rotate_page(413, rotate_secret.render(rotate_secret.GONE))
            raw = self.rfile.read(length) if length > 0 else b""
            if "application/json" in (self.headers.get("Content-Type") or ""):
                try:
                    form = {k: str(v) for k, v in json.loads(raw or b"{}").items()}
                except Exception:
                    form = {}
            else:
                form = {k: v[0] for k, v in
                        urllib.parse.parse_qs(raw.decode("utf-8", "replace")).items()}
            code, page, restart = rotate_secret.handle_post(form)
            self._rotate_page(code, page)
            if restart:
                core.log_event("fly", "GitHub OAuth secret rotated via one-time form; "
                                      "form disabled, http service restarting")
                rotate_secret.restart_soon()
            return
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            if self.path == "/api/watch":
                return self._send(200, core.watch(body.get("repo", ""),
                                                  body.get("source", "manual")))
            if self.path == "/api/webhook":
                repo = (body.get("repository") or {}).get("full_name", "")
                if not repo: return self._send(400, {"error": "webhook has no repository.full_name"})
                return self._send(200, core.watch(repo, "webhook"))
            if self.path == "/api/tick":
                repos = [w["repo"] for w in core.state()["watchlist"]]
                return self._send(200, {"results": [core.watch(r, "schedule") for r in repos]})
            if self.path == "/api/hackathon":
                return self._send(200, {"hackathon": core.save_hackathon(body)})
            if self.path == "/api/watchlist":
                return self._send(200, {"added": core.add_watch(body.get("repo", ""))})
            if self.path == "/api/repro":
                return self._send(200, core.run_repro(body.get("name", "repro"),
                                                      body.get("script", "print('hello')")))
            if self.path == "/api/patch":
                return self._send(200, core.draft_patch(body.get("title", "patch"),
                                                        body.get("before", ""), body.get("after", "")))
            if self.path == "/api/ask":
                u = core.session_user(self._sid())
                if u: u = {**u, "sid": self._sid()}
                return self._send(200, core.ask(body.get("question", ""), u, body.get("history") or [], body.get("confidence")))
            if self.path == "/api/disconnect":
                return self._send(200, {"disconnected": core.disconnect(self._sid())},
                    cookie="spriteops_session=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0")
            if self.path == "/api/flow":
                return self._send(200, {"flow": core.save_flow(body)})
            if self.path == "/api/flow/run":
                return self._send(200, core.run_flow(body.get("repo", ""), "manual"))
            if self.path == "/api/dispatch/decide":
                return self._send(200, core.decide_dispatch(
                    int(body.get("id", 0)), bool(body.get("approve"))))
            if self.path == "/api/tts":
                return self._tts(body.get("text", ""))
            if self.path == "/api/fly/action":
                u = core.session_user(self._sid())
                if not flycontrol.is_owner(u):
                    return self._send(403, {"error": "Fly controls are owner-only. Connect the owner GitHub account."})
                try:
                    result = flycontrol.action(body.get("action", ""), body.get("params") or {})
                except flycontrol.FlyError as e:
                    return self._send(e.status if 400 <= e.status < 600 else 502,
                                      {"error": str(e), "action": body.get("action", "")})
                core.log_event("fly", f"Fly action {body.get('action','')} by owner")
                return self._send(200, {"ok": True, "action": body.get("action", ""), "result": result})
            if self.path == "/api/sleep":
                return self._send(200, core.set_phase("sleeping", "Idle"))
            return self._send(404, {"error": "not found"})
        except Exception as e:
            return self._send(400, {"error": str(e), "phase": core.phase()})

def main():
    port = int(os.environ.get("PORT", "8080"))
    print(f"SpriteOps on :{port} mode={core.connector_mode()}")
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()

if __name__ == "__main__":
    main()
