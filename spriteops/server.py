"""SpriteOps HTTP service. Stdlib only; wakes on HTTP (Sprite sleep/wake)."""
import hashlib, hmac, html, json, mimetypes, os, secrets, threading, time
import urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse
from . import core, flycontrol, sandboxes, tts, workos_auth, workspace

STATIC = Path(__file__).resolve().parent.parent / "static"

# WorkOS setup: an owner GitHub session can always open the form (the
# submit carries a CSRF token bound to that session). Alternatively the
# form can be armed for a one-time token by writing {"sha256", "exp",
# "attempts"} to this file on the Sprite disk (hash only, never the
# token). Submitting writes WORKOS_CLIENT_ID/WORKOS_API_KEY straight to
# the service env and disarms any one-time token. Without an owner
# session or a valid armed token the route is dormant (404).
WORKOS_SETUP_FILE = "workos_setup.json"
WORKOS_SETUP_MAX_ATTEMPTS = 5


def _workos_setup_state():
    try:
        st = json.loads((core.DATA / WORKOS_SETUP_FILE).read_text())
    except Exception:
        return None
    if not isinstance(st, dict) or time.time() > float(st.get("exp") or 0):
        return None
    return st


def _workos_setup_token_valid(token):
    st = _workos_setup_state()
    if not st or not token:
        return False
    digest = hashlib.sha256(str(token).encode()).hexdigest()
    return hmac.compare_digest(digest, str(st.get("sha256") or ""))


def _workos_setup_csrf(sid):
    # Bound to the owner's HttpOnly session id, which a cross-site
    # attacker cannot read; the form echoes it back on submit.
    if not sid:
        return ""
    return hmac.new(str(sid).encode(), b"spriteops-workos-setup",
                    hashlib.sha256).hexdigest()


def _workos_setup_authorized(token, user):
    # Owner session alone opens the form; no arming file needed.
    if flycontrol.is_owner(user):
        return True
    return _workos_setup_token_valid(token)


def _workos_setup_post_authorized(token, user, sid):
    # A bare owner cookie is not enough to submit (CSRF): the form must
    # echo the session-bound token, or present the armed one-time token.
    if flycontrol.is_owner(user) and token and hmac.compare_digest(
            str(token), _workos_setup_csrf(sid)):
        return True
    return _workos_setup_token_valid(token)


def _workos_setup_burn_attempt():
    """Count a failed attempt; disarm after the cap. Returns attempts left."""
    st = _workos_setup_state()
    if not st:
        return 0
    st["attempts"] = int(st.get("attempts") or 0) + 1
    left = WORKOS_SETUP_MAX_ATTEMPTS - st["attempts"]
    try:
        if left <= 0:
            (core.DATA / WORKOS_SETUP_FILE).unlink(missing_ok=True)
        else:
            (core.DATA / WORKOS_SETUP_FILE).write_text(json.dumps(st))
    except Exception:
        pass
    return max(left, 0)


def _workos_setup_form(token):
    t = html.escape(str(token or ""), quote=True)
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>SpriteOps WorkOS setup</title>
<style>body{{font-family:ui-monospace,monospace;background:#fff;color:#0a0a0b;
margin:0;padding:2rem 1rem}}main{{max-width:30rem;margin:auto}}
label{{display:block;margin:1rem 0 .3rem;font-size:.85rem}}
input{{width:100%;box-sizing:border-box;padding:.7rem;border:1px solid #d8d8de;
border-radius:.6rem;font:inherit}}button{{margin-top:1.2rem;padding:.7rem 1.4rem;
border:0;border-radius:999px;background:#0a0a0b;color:#fff;font:inherit;cursor:pointer}}
p{{color:#6d6d72;line-height:1.5}}#msg{{margin-top:1rem}}</style></head><body><main>
<h1>WorkOS setup</h1>
<p>Owner setup form. Values go straight into the Sprite service env over
HTTPS and are never shown, logged or stored on disk.</p>
<form id="f"><input type="hidden" id="token" value="{t}">
<label for="cid">WorkOS client ID (client_...)</label>
<input id="cid" autocomplete="off" required>
<label for="key">WorkOS API key (sk_...)</label>
<input id="key" type="password" autocomplete="off" required>
<button type="submit">Save to Sprite env</button></form>
<div id="msg" role="status"></div>
<script>
document.getElementById('f').addEventListener('submit',async e=>{{
e.preventDefault();const m=document.getElementById('msg');m.textContent='Saving...';
try{{const r=await fetch('/api/workos/setup',{{method:'POST',
headers:{{'Content-Type':'application/json'}},
body:JSON.stringify({{token:document.getElementById('token').value,
client_id:document.getElementById('cid').value.trim(),
api_key:document.getElementById('key').value.trim()}})}});
const d=await r.json().catch(()=>({{}}));
m.textContent=r.ok?('Saved. Service restarting; WorkOS configured: '+d.configured)
:('Failed: '+(d.error||r.status));}}catch(err){{m.textContent='Failed: '+err;}}}});
</script></main></body></html>"""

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
        self.end_headers()
        if self.command == "HEAD": return
        try:
            self.wfile.write(b); self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass  # client went away; not a server error
    def _cookie(self, name):
        for part in (self.headers.get("Cookie") or "").split(";"):
            if part.strip().startswith(name + "="):
                return part.strip().split("=", 1)[1]
        return None
    def _sid(self):
        return self._cookie("spriteops_session")
    def _actor(self):
        """Resolve the caller for route lock-down.

        owner     connected owner GitHub account (global/demo actions)
        member    any signed-in user (WorkOS or own GitHub); workspace
                  roles still gate workspace-scoped actions separately
        anonymous read-only demo state + chat ask only
        """
        gh = core.session_user(self._sid())
        if gh:
            gh = {**gh, "sid": self._sid()}
        w = workos_auth.session_user(self._cookie(workos_auth.SESSION_COOKIE))
        if flycontrol.is_owner(gh):
            role = "owner"
        elif gh or w:
            role = "member"
        else:
            role = "anonymous"
        ws_id = ws_role = None
        if w:
            try:
                _ws, ws_role = workspace.ensure_workspace(w)
                ws_id = _ws["id"] if _ws else None
            except Exception:
                ws_id = ws_role = None
        scope = ws_id or (("gh:" + str(gh.get("login") or "")) if gh else None)
        if role == "owner" and not scope:
            scope = "owner"
        return {"role": role, "github": gh, "workos": w,
                "workspace_id": ws_id, "workspace_role": ws_role,
                "scope": scope,
                "actor_id": (w or {}).get("id") or (gh or {}).get("login") or "",
                "email": (w or {}).get("email") or "",
                "github_login": (gh or {}).get("login") or "",
                "github_connected": bool(gh and gh.get("token"))}
    def _deny(self, actor, need):
        if need == "owner":
            msg = ("Owner-only action. Connect the owner GitHub account; "
                   "signed-in members use their own workspace instead.")
            return self._send(401 if actor["role"] == "anonymous" else 403,
                              {"error": msg, "role": actor["role"]})
        return self._send(401, {"error": "Sign in with WorkOS or connect "
                                "GitHub to use this.", "role": actor["role"]})
    def _require(self, actor, need):
        if need == "owner" and actor["role"] != "owner":
            self._deny(actor, need); return False
        if need == "member" and actor["role"] == "anonymous":
            self._deny(actor, need); return False
        return True
    def _redirect(self, url, cookie=None):
        self.send_response(302); self.send_header("Location", url)
        if cookie: self.send_header("Set-Cookie", cookie)
        self.end_headers()
    def _tts(self, text, voice=None):
        if not tts.clean(text):
            return self._send(400, {"error": "TTS text is empty"})
        try:
            audio, hit = tts.synthesize(text, voice)
        except Exception as e:
            return self._send(503, {"error": f"server TTS unavailable: {e}"})
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Content-Length", str(len(audio)))
        self.send_header("Cache-Control", "private, max-age=86400")
        self.send_header("X-TTS-Voice", getattr(tts, "LAST_VOICE", tts.VOICE))
        self.send_header("X-TTS-Cache", "hit" if hit else "miss")
        self.end_headers()
        if self.command == "HEAD": return
        try:
            for i in range(0, len(audio), 16384):  # stream in chunks
                self.wfile.write(audio[i:i+16384]); self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
    def do_HEAD(self):
        # Headers only (health checks / link previews); never synthesize TTS.
        if unquote(urlparse(self.path).path) == "/api/tts":
            return self._send(405, {"error": "HEAD not supported for TTS"})
        self.do_GET()
    def do_GET(self):
        try:
            self._get()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # never drop the connection without a body
            try: self._send(500, {"error": str(e)[:300]})
            except Exception: pass
    def _get(self):
        path = unquote(urlparse(self.path).path)
        if path == "/api/connectors": return self._send(200, core.connectors_catalog())
        if path == "/api/box":
            st = core.box_status()
            if self._actor()["role"] != "owner":
                st.pop("files", None)  # owner file names stay owner-only
            return self._send(200, st)
        if path == "/api/hackathon":
            # Actor-scoped: owner sees global rows; a member sees only
            # their workspace rows; anonymous only the public SpriteOps
            # row. Exact repo match only, never another user's row.
            actor = self._actor()
            qs = urllib.parse.parse_qs(urlparse(self.path).query)
            repo_q = (qs.get("repo") or [""])[0]
            if actor["role"] == "owner":
                rows = core.state(actor)["hackathons"]
            elif actor["role"] == "anonymous":
                rows = [h for h in core.state(actor)["hackathons"]
                        if (h.get("repo") or "").lower()
                        == core.SPRITEOPS_REPO.lower()]
            else:
                rows = core.workspace_hackathon_rows(
                    actor.get("workspace_id"))
            return self._send(200, {
                "hackathon": core._exact_hackathon(rows, repo_q),
                "hackathons": rows})
        if path == "/api/repo-meta":
            qs = urllib.parse.parse_qs(urlparse(self.path).query)
            try:
                actor = self._actor()
                return self._send(200, core.repo_meta(
                    (qs.get("repo") or [""])[0], actor["github"],
                    allow_owner_connector=actor["role"] == "owner"))
            except Exception as e:
                return self._send(400, {"error": str(e)})
        if path == "/api/me":
            u = core.session_user(self._sid())
            w = workos_auth.session_user(self._cookie(workos_auth.SESSION_COOKIE))
            ws_summary = None
            if w:
                try:
                    _ws, _role = workspace.ensure_workspace(w)
                    ws_summary = {"id": _ws["id"], "name": _ws["name"],
                                  "role": _role}
                except Exception:
                    ws_summary = None
            return self._send(200, {"user": u["login"] if u else None,
                                    "oauth_configured": core.oauth_configured(),
                                    "owner_connector": core.connector_mode(),
                                    "workos": {"configured": workos_auth.configured(),
                                               "user": w},
                                    "voice": {"configured": tts.configured(),
                                              "voice": tts.VOICE,
                                              "member_gated": True},
                                    "fly": {"configured": flycontrol.configured(),
                                            "owner_only": True},
                                    "workspace": ws_summary})
        if path == "/api/workspace":
            w = workos_auth.session_user(self._cookie(workos_auth.SESSION_COOKIE))
            if not w:
                return self._send(401, {"error": "Sign in with WorkOS to use your workspace."})
            qs = urllib.parse.parse_qs(urlparse(self.path).query)
            try:
                return self._send(200, workspace.payload(
                    w, (qs.get("workspace_id") or [None])[0]))
            except PermissionError as e:
                return self._send(403, {"error": str(e)})
        if path == "/api/sandboxes":
            # Anonymous: capability/blockers only, no runs. Signed-in:
            # own/workspace runs. Reaping happens inside payload().
            return self._send(200, sandboxes.payload(self._actor()))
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
        if path == "/workos-setup":
            qs = urllib.parse.parse_qs(urlparse(self.path).query)
            token = (qs.get("token") or [""])[0]
            user = core.session_user(self._sid())
            if not _workos_setup_authorized(token, user):
                return self._send(404, {"error": "not found"})
            # Owner without a one-time token submits with the CSRF token.
            form_token = token if _workos_setup_token_valid(token) \
                else _workos_setup_csrf(self._sid())
            return self._send(200, _workos_setup_form(form_token),
                              "text/html; charset=utf-8",
                              headers={"Referrer-Policy": "no-referrer",
                                       "X-Content-Type-Options": "nosniff"})
        if path == "/auth/workos":
            if not workos_auth.configured():
                return self._send(503, {"error": "WorkOS sign-in not configured yet. "
                    "Owner must create a WorkOS project, enable AuthKit, register "
                    + workos_auth.redirect_uri() + " as a redirect URI, and set "
                    "WORKOS_CLIENT_ID, WORKOS_API_KEY and SPRITEOPS_SECRET on the Sprite."})
            state = secrets.token_urlsafe(16)
            qs = urllib.parse.parse_qs(urlparse(self.path).query)
            hint = (qs.get("screen_hint") or [None])[0]
            return self._redirect(workos_auth.authorization_url(state, hint),
                f"{workos_auth.STATE_COOKIE}={state}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=600")
        if path == "/auth/workos/callback":
            qs = urllib.parse.parse_qs(urlparse(self.path).query)
            code = (qs.get("code") or [""])[0]
            state = (qs.get("state") or [""])[0]
            cookie_state = self._cookie(workos_auth.STATE_COOKIE) or ""
            clear = f"{workos_auth.STATE_COOKIE}=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0"
            if not workos_auth.configured():
                return self._send(503, {"error": "WorkOS sign-in not configured yet."}, cookie=clear)
            if qs.get("error"):
                return self._send(400, {"error": "WorkOS sign-in was cancelled or denied."}, cookie=clear)
            if not code:
                return self._send(400, {"error": "WorkOS sign-in failed: missing code."}, cookie=clear)
            import hmac as _hmac
            if not cookie_state or not _hmac.compare_digest(state, cookie_state):
                return self._send(400, {"error": "WorkOS sign-in failed: state mismatch. Start sign-in again."}, cookie=clear)
            try:
                auth = workos_auth.exchange_code(
                    code, self.client_address[0] if self.client_address else None,
                    self.headers.get("User-Agent"))
                sid = workos_auth.create_session(auth)
            except Exception as e:
                return self._send(502, {"error": str(e)}, cookie=clear)
            self.send_response(302); self.send_header("Location", "/connectors")
            self.send_header("Set-Cookie", clear)
            self.send_header("Set-Cookie",
                f"{workos_auth.SESSION_COOKIE}={sid}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=2592000")
            self.end_headers(); return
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
            if not self._require(self._actor(), "member"): return
            qs = urllib.parse.parse_qs(urlparse(self.path).query)
            return self._tts((qs.get("text") or [""])[0], (qs.get("voice") or [None])[0])
        if path == "/api/fly":
            u = core.session_user(self._sid())
            if not flycontrol.is_owner(u):
                return self._send(403, {"error": "Fly controls are owner-only. Connect the owner GitHub account.",
                                        "configured": flycontrol.configured(), "owner_only": True})
            qs = urllib.parse.parse_qs(urlparse(self.path).query)
            return self._send(200, flycontrol.overview((qs.get("period") or ["month"])[0]))
        if path == "/api/state": return self._send(200, core.state(self._actor()))
        if path == "/api/activity": return self._send(200, core.activity_feed(actor=self._actor()))
        if path == "/api/brain": return self._send(200, core.brain_status())
        if path.startswith("/builds/"):
            rel = path[len("/builds/"):] or ""
            if rel.endswith("/"): rel += "index.html"
            # Auto-stopped/failed builds go offline, files stay on disk.
            if core.build_status(rel.split("/")[0]) in ("stopped", "failed"):
                return self._send(410, {"error": "build stopped (TTL cap)"})
            target = (core.DATA / "builds" / rel).resolve()
            builds_root = (core.DATA / "builds").resolve()
            if builds_root in target.parents and target.is_file():
                # Build files are agent/user-written: serve in an opaque
                # origin so their scripts can't call SpriteOps APIs as
                # the visiting owner.
                return self._send(200, target.read_bytes(),
                                  mimetypes.guess_type(target.name)[0] or "text/html; charset=utf-8",
                                  headers={"Content-Security-Policy":
                                           "sandbox allow-scripts allow-forms allow-popups",
                                           "X-Content-Type-Options": "nosniff"})
            return self._send(404, {"error": "build not found"})
        if path == "/api/phase": return self._send(200, core.phase())
        if path == "/health": return self._send(200, {"ok": True, "mode": core.connector_mode(), "phase": core.phase()})
        target = (STATIC / path.lstrip("/")).resolve()
        if STATIC.resolve() in target.parents and target.is_file():
            return self._send(200, target.read_bytes(),
                              mimetypes.guess_type(target.name)[0] or "application/octet-stream")
        return self._send(404, {"error": "not found"})
    def do_POST(self):
        path = unquote(urlparse(self.path).path)  # query string must not 404
        try:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._send(400, {"error": "invalid Content-Length"})
            if length < 0 or length > 2_000_000:
                return self._send(413, {"error": "request body too large"})
            raw = self.rfile.read(length) or b"{}"
            body = json.loads(raw)
            if not isinstance(body, dict):
                return self._send(400, {"error": "JSON body must be an object"})
            actor = self._actor()
            if path == "/api/box":
                if not self._require(actor, "owner"): return
                act = body.get("action", "archive")
                if act == "test":
                    return self._send(200, core.box_roundtrip())
                return self._send(200, core.box_archive_latest())
            if path == "/api/watch":
                if not self._require(actor, "owner"): return
                return self._send(200, core.watch(body.get("repo", ""),
                                                  body.get("source", "manual")))
            if path == "/api/webhook":
                secret = os.environ.get("SPRITEOPS_WEBHOOK_SECRET", "")
                if not secret:
                    return self._send(503, {"error": "Webhook not configured: "
                        "owner must set SPRITEOPS_WEBHOOK_SECRET on the Sprite "
                        "and use it as the GitHub webhook secret."})
                sig = self.headers.get("X-Hub-Signature-256") or ""
                expect = "sha256=" + hmac.new(secret.encode(), raw,
                                               hashlib.sha256).hexdigest()
                shared = self.headers.get("X-SpriteOps-Webhook-Secret") or ""
                if not (hmac.compare_digest(sig, expect)
                        or hmac.compare_digest(shared, secret)):
                    return self._send(401, {"error": "webhook signature required"})
                repo_obj = body.get("repository")
                repo = repo_obj.get("full_name", "") if isinstance(repo_obj, dict) else ""
                if not repo: return self._send(400, {"error": "webhook has no repository.full_name"})
                return self._send(200, core.watch(repo, "webhook"))
            if path == "/api/tick":
                if not self._require(actor, "owner"): return
                # One failing repo must not abort the rest of the tick.
                results = []
                for w in core.state()["watchlist"]:
                    try:
                        results.append(core.watch(w["repo"], "schedule"))
                    except Exception as e:
                        results.append({"repo": w["repo"], "error": str(e)[:300]})
                return self._send(200, {"results": results})
            if path == "/api/hackathon":
                if not self._require(actor, "owner"): return
                return self._send(200, {"hackathon": core.save_hackathon(body)})
            if path == "/api/watchlist":
                if not self._require(actor, "owner"): return
                return self._send(200, {"added": core.add_watch(body.get("repo", ""))})
            if path == "/api/repro":
                if not self._require(actor, "owner"): return
                return self._send(200, core.run_repro(body.get("name", "repro"),
                                                      body.get("script", "print('hello')")))
            if path == "/api/patch":
                if not self._require(actor, "owner"): return
                return self._send(200, core.draft_patch(body.get("title", "patch"),
                                                        body.get("before", ""), body.get("after", "")))
            if path == "/api/ask":
                return self._send(200, core.ask(
                    body.get("question", ""), actor["github"],
                    body.get("history") or [], body.get("confidence"),
                    actor_role=actor["role"],
                    identity={k: actor.get(k) for k in
                              ("scope", "workspace_id", "workspace_role",
                               "actor_id", "email", "github_login",
                               "github_connected")}))
            if path == "/api/sandboxes":
                if actor["role"] == "anonymous":
                    return self._send(401, {"error": "Sign in with WorkOS "
                        "or connect GitHub to request ephemeral sandboxes. "
                        "Anonymous is read-only.", "role": "anonymous"})
                try:
                    return self._send(200, sandboxes.act(actor, body))
                except PermissionError as e:
                    return self._send(403, {"error": str(e)})
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
            if path == "/api/workspace":
                w = workos_auth.session_user(self._cookie(workos_auth.SESSION_COOKIE))
                if not w:
                    return self._send(401, {"error": "Sign in with WorkOS to use your workspace."})
                try:
                    return self._send(200, workspace.act(w, body))
                except PermissionError as e:
                    return self._send(403, {"error": str(e)})
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
            if path == "/api/workos/setup":
                user = core.session_user(self._sid())
                if not _workos_setup_post_authorized(body.get("token"),
                                                     user, self._sid()):
                    if not flycontrol.is_owner(user):
                        _workos_setup_burn_attempt()
                    return self._send(404, {"error": "not found"})
                try:
                    result = flycontrol.set_workos_env(body.get("client_id"),
                                                       body.get("api_key"))
                except flycontrol.FlyError as e:
                    if e.status == 400 and not flycontrol.is_owner(user):
                        _workos_setup_burn_attempt()
                    return self._send(e.status if 400 <= e.status < 600 else 502,
                                      {"error": str(e)})
                # Disarm before restart; the key itself is never logged.
                try:
                    (core.DATA / WORKOS_SETUP_FILE).unlink(missing_ok=True)
                except Exception:
                    pass
                core.log_event("workos", "WorkOS env configured via setup form")
                # Restart so the service picks up the new env; delayed so
                # this response reaches the browser first.
                threading.Timer(2.0, flycontrol.restart_http_service).start()
                return self._send(200, {"configured": True, "restarting": True,
                                        **result})
            if path == "/api/workos/logout":
                url = workos_auth.logout(self._cookie(workos_auth.SESSION_COOKIE))
                return self._send(200, {"logged_out": True, "logout_url": url},
                    cookie=f"{workos_auth.SESSION_COOKIE}=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0")
            if path == "/api/disconnect":
                return self._send(200, {"disconnected": core.disconnect(self._sid())},
                    cookie="spriteops_session=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0")
            if path == "/api/flow":
                if not self._require(actor, "owner"): return
                return self._send(200, {"flow": core.save_flow(body)})
            if path == "/api/flow/run":
                if not self._require(actor, "owner"): return
                return self._send(200, core.run_flow(body.get("repo", ""), "manual"))
            if path == "/api/dispatch/decide":
                if not self._require(actor, "owner"): return
                return self._send(200, core.decide_dispatch(
                    int(body.get("id", 0)), bool(body.get("approve"))))
            if path == "/api/tts":
                if not self._require(actor, "member"): return
                return self._tts(body.get("text", ""), body.get("voice"))
            if path == "/api/fly/action":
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
            if path == "/api/build/plan":
                # Plan only: no execution, no owner data. Anonymous
                # gets the same plan-only answer Ask gives.
                pass
                return self._send(200, core.plan_build(
                    body.get("request", ""), actor["github"],
                    actor_role=actor["role"]))
            if path == "/api/build/execute":
                if not self._require(actor, "owner"): return
                return self._send(200, core.execute_build(
                    body.get("request", ""), body.get("files") or {},
                    actor["github"], actor_role=actor["role"]))
            if path == "/api/sleep":
                if not self._require(actor, "owner"): return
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
