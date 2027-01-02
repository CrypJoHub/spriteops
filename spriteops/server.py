"""SpriteOps HTTP service. Stdlib only; wakes on HTTP (Sprite sleep/wake)."""
import hashlib, hmac, html, json, mimetypes, os, secrets, threading, time
import urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse
from . import connectors_real, core, flycontrol, sandboxes, tts, workos_auth, workspace

STATIC = Path(__file__).resolve().parent.parent / "static"
# Visible build stamp: lets a retest prove the browser is running the
# new code, not a cached tab. Bump on every user-visible fix deploy.
BUILD = "2027-01-02-cap-slot-note-v30"
# Async Ask jobs: free-brain rate-limit queueing can take ~1-2 min;
# a single long HTTP request through the Sprite proxy can drop.
# The browser starts a job and polls, so the answer survives waits.
_ASK_JOBS = {}
_ASK_JOBS_LOCK = threading.Lock()


def _ask_actor_key(actor):
    return "|".join(str(actor.get(k) or "") for k in
                    ("role", "actor_id", "workspace_id", "github_login"))

# Anonymous Ask throttling (per IP, sliding minute) + job bounds.
_ASK_RATE = {}
_ASK_RATE_LOCK = threading.Lock()
def _ask_rate_ok(ip, limit=12, window=60):
    now = time.time()
    with _ASK_RATE_LOCK:
        hits = [t for t in _ASK_RATE.get(ip, []) if now - t < window]
        if len(hits) >= limit:
            _ASK_RATE[ip] = hits; return False
        hits.append(now); _ASK_RATE[ip] = hits; return True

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

# Owner-only OAuth app credential setup (Box/GitLab/Slack): the owner
# pastes client ID/secret from the provider console into this form in
# the same browser; values go straight to the Sprite service env over
# HTTPS, never through chat, logs or disk. Dormant (404) for everyone
# except the platform admin, CSRF-bound to the admin session.
OAUTH_SETUP_LABELS = {"box": "Box", "gitlab": "GitLab", "slack": "Slack"}


def _oauth_setup_csrf(sid):
    if not sid:
        return ""
    return hmac.new(str(sid).encode(), b"spriteops-oauth-setup",
                    hashlib.sha256).hexdigest()


def _oauth_setup_form(provider, csrf):
    label = OAUTH_SETUP_LABELS[provider]
    t = html.escape(str(csrf or ""), quote=True)
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>SpriteOps {label} OAuth setup</title>
<style>body{{font-family:ui-monospace,monospace;background:#fff;color:#0a0a0b;
margin:0;padding:2rem 1rem}}main{{max-width:30rem;margin:auto}}
label{{display:block;margin:1rem 0 .3rem;font-size:.85rem}}
input{{width:100%;box-sizing:border-box;padding:.7rem;border:1px solid #d8d8de;
border-radius:.6rem;font:inherit}}button{{margin-top:1.2rem;padding:.7rem 1.4rem;
border:0;border-radius:999px;background:#0a0a0b;color:#fff;font:inherit;cursor:pointer}}
p{{color:#6d6d72;line-height:1.5}}#msg{{margin-top:1rem}}</style></head><body><main>
<h1>{label} OAuth setup</h1>
<p>Owner setup form. Paste the {label} app client ID and secret from the
provider console. Values go straight into the Sprite service env over
HTTPS and are never shown, logged or stored on disk.</p>
<form id="f"><input type="hidden" id="token" value="{t}">
<label for="cid">{label} client ID</label>
<input id="cid" autocomplete="off" required>
<label for="key">{label} client secret</label>
<input id="key" type="password" autocomplete="off" required>
<button type="submit">Save to Sprite env</button></form>
<div id="msg" role="status"></div>
<script>
document.getElementById('f').addEventListener('submit',async e=>{{
e.preventDefault();const m=document.getElementById('msg');m.textContent='Saving...';
try{{const r=await fetch('/api/oauth/setup',{{method:'POST',
headers:{{'Content-Type':'application/json'}},
body:JSON.stringify({{token:document.getElementById('token').value,
provider:'{provider}',
client_id:document.getElementById('cid').value.trim(),
client_secret:document.getElementById('key').value.trim()}})}});
const d=await r.json().catch(()=>({{}}));
m.textContent=r.ok?('Saved. Service restarting; {label} OAuth configured: '+d.configured)
:('Failed: '+(d.error||r.status));}}catch(err){{m.textContent='Failed: '+err;}}}});
</script></main></body></html>"""


class H(BaseHTTPRequestHandler):
    server_version = "SpriteOps"
    sys_version = ""
    def log_message(self, *a): pass
    def version_string(self): return "SpriteOps"
    def _send(self, code, body, ctype="application/json", cookie=None, headers=None):
        b = body if isinstance(body, bytes) else (
            json.dumps(body).encode() if ctype == "application/json" else body.encode())
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        # API/auth responses carry per-user state: never cache them.
        self.send_header("Cache-Control",
                         "no-store, no-cache, max-age=0, must-revalidate"
                         if ctype == "application/json"
                         or ctype.startswith("text/html")
                         else "public, max-age=86400")
        self.send_header("X-SpriteOps-Build", BUILD)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Connection", "close")
        if ctype == "application/json" or ctype.startswith("text/html"):
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        for ck in ([cookie] if isinstance(cookie, str) else (cookie or [])):
            if ck: self.send_header("Set-Cookie", ck)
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
    def _requested_workspace(self, body=None):
        if isinstance(body, dict) and body.get("workspace_id"):
            return str(body["workspace_id"])
        qs = urllib.parse.parse_qs(urlparse(self.path).query)
        if (qs.get("workspace_id") or [None])[0]:
            return str(qs["workspace_id"][0])
        hdr = self.headers.get("X-SpriteOps-Workspace")
        if hdr:
            return str(hdr)
        # OAuth callbacks return without our query: the workspace
        # chosen at Connect time rides in an HttpOnly cookie.
        if unquote(urlparse(self.path).path).endswith("/callback"):
            return self._cookie("spriteops_oauth_workspace")
        return None
    def _workspace_guard(self, actor):
        if actor.get("workspace_error"):
            self._send(403, {"error": actor["workspace_error"],
                             "code": "workspace_not_member",
                             "role": actor["role"]})
            return False
        return True
    def _actor(self, requested_workspace=None):
        """Resolve the caller for route lock-down.

        owner     Sethman only: owner GitHub or verified owner WorkOS
        member    any signed-in user (WorkOS or own GitHub); workspace
                  roles still gate workspace-scoped actions separately
        anonymous read-only demo state + chat ask only
        """
        gh = core.session_user(self._sid())
        if gh:
            gh = {**gh, "sid": self._sid()}
        w = workos_auth.session_user(self._cookie(workos_auth.SESSION_COOKIE))
        requested = (str(requested_workspace) if requested_workspace
                     else self._requested_workspace())
        ws_id = ws_role = ws_name = None
        workspace_error = None
        if w:
            try:
                # Explicit workspace_id honoured ONLY if member.
                _ws, ws_role = workspace.resolve(w, requested)
                ws_id = _ws["id"] if _ws else None
                ws_name = _ws.get("name") if _ws else None
            except PermissionError as e:
                workspace_error = str(e)
                ws_id = ws_role = ws_name = None
            except Exception:
                ws_id = ws_role = ws_name = None
        # Identity binding: a WorkOS session is the active app/workspace
        # identity. A GitHub session whose owner-ness disagrees with it
        # is a leftover from another sign-in in the same browser (e.g.
        # the owner's GitHub cookie still present when a member opens
        # their fresh workspace) and must not elevate that workspace
        # to owner scope or surface the owner's GitHub/Box. Suppress it
        # for this identity only; the session itself is left intact, so
        # signing out of WorkOS restores it. Member WorkOS + member
        # GitHub (connect your own) and owner + owner are unaffected.
        if w and gh and flycontrol.is_owner(gh) != flycontrol.is_admin(None, w):
            gh = None
        # GitHub persistence: bind member GitHub to their workspace
        # (like Box) and restore it when the session cookie is lost
        # across deploys/restarts. Owner GitHub is never bound or
        # restored into a member workspace.
        if w and ws_id and not flycontrol.is_admin(None, w):
            try:
                _scope = "ws:" + str(ws_id)
                if gh and gh.get("token"):
                    core.save_github_connection(_scope, gh.get("login"),
                                                gh.get("token"))
                elif not gh:
                    gh = core.github_connection(_scope)
            except Exception:
                pass
        if flycontrol.is_admin(gh, w):
            role = "owner"
        elif gh or w:
            role = "member"
        else:
            role = "anonymous"
        scope = ws_id or (("gh:" + str(gh.get("login") or "")) if gh else None)
        if role == "owner":
            scope = "owner"
        return {"role": role, "github": gh, "workos": w,
                "workspace_id": ws_id, "workspace_role": ws_role,
                "workspace_name": ws_name,
                "workspace_error": workspace_error,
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
        for ck in ([cookie] if isinstance(cookie, str) else (cookie or [])):
            if ck: self.send_header("Set-Cookie", ck)
        self.end_headers()
    def _oauth_ws_cookie(self, actor):
        ws = (actor or {}).get("workspace_id")
        if not ws:
            return None
        return (f"spriteops_oauth_workspace={ws}; Path=/; HttpOnly; "
                "Secure; SameSite=Lax; Max-Age=600")
    _OAUTH_WS_CLEAR = ("spriteops_oauth_workspace=; Path=/; HttpOnly; "
                       "Secure; SameSite=Lax; Max-Age=0")
    def _tts(self, text, voice=None):
        if not isinstance(text, str) or len(text) > 1200:
            return self._send(400, {"error": "TTS text must be 1-1200 characters"})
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
        except Exception:  # never drop the connection without a body
            try: self._send(500, {"error": "internal error"})
            except Exception: pass
    def _get(self):
        path = unquote(urlparse(self.path).path)
        if "\x00" in path or len(path) > 2048:
            return self._send(404, {"error": "not found"})
        if path.startswith("/api/") or path.startswith("/auth/"):
            if not self._workspace_guard(self._actor()):
                return
        if path == "/api/connectors":
            return self._send(200, core.connectors_catalog(self._actor()))
        if path == "/api/box":
            # Caller-scoped: owner gateway archive only for owner; a
            # member sees only their own Box, anonymous none.
            return self._send(200, core.box_status(self._actor()))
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
            # Single bound actor: never report a raw GitHub session that
            # _actor suppressed for the active WorkOS identity.
            actor = self._actor()
            u, w = actor["github"], actor["workos"]
            ws_summary = None
            if w and actor.get("workspace_id"):
                ws_summary = {"id": actor["workspace_id"],
                              "name": actor.get("workspace_name") or "",
                              "role": actor.get("workspace_role")}
            return self._send(200, {"user": u["login"] if u else None,
                                    "oauth_configured": core.oauth_configured(),
                                    "role": actor["role"],
                                    "is_admin": actor["role"] == "owner",
                                    "box": core.box_status(actor),
                                    "box_oauth_configured": core.box_oauth_configured(),
                                    "owner_connector": (core.connector_mode()
                                        if actor["role"] == "owner"
                                        else None),
                                    "workos": {"configured": workos_auth.configured(),
                                               "user": w},
                                    "voice": {"configured": tts.configured(),
                                              "voice": tts.VOICE,
                                              "member_gated": True},
                                    "fly": {"configured": flycontrol.configured(),
                                            "owner_only": True},
                                    "workspace": ws_summary,
                                    "workspaces": (workspace.memberships(w)
                                                   if w else [])})
        if path == "/api/workspace":
            w = workos_auth.session_user(self._cookie(workos_auth.SESSION_COOKIE))
            if not w:
                return self._send(401, {"error": "Sign in with WorkOS to use your workspace."})
            qs = urllib.parse.parse_qs(urlparse(self.path).query)
            try:
                return self._send(200, workspace.payload(
                    w, (qs.get("workspace_id") or [None])[0]))
            except PermissionError as e:
                return self._send(403, {"error": str(e),
                                        "code": "workspace_not_member"})
        if path == "/api/sandboxes":
            # Anonymous: capability/blockers only, no runs. Signed-in:
            # own/workspace runs. Reaping happens inside payload().
            return self._send(200, sandboxes.payload(self._actor()))
        if path == "/api/repos":
            # Per-user only: never fall back to the org owner's connector,
            # or every visitor would see the owner's repo list. Use the
            # bound actor, so a suppressed leftover owner session cannot
            # list the owner's repos inside a member workspace either.
            u = self._actor()["github"]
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
            if self._actor()["role"] != "owner":
                user = None  # suppressed leftover owner session (dual sign-in)
            if not _workos_setup_authorized(token, user):
                return self._send(404, {"error": "not found"})
            # Owner without a one-time token submits with the CSRF token.
            form_token = token if _workos_setup_token_valid(token) \
                else _workos_setup_csrf(self._sid())
            return self._send(200, _workos_setup_form(form_token),
                              "text/html; charset=utf-8",
                              headers={"Referrer-Policy": "no-referrer",
                                       "X-Content-Type-Options": "nosniff"})
        if path == "/oauth-setup":
            qs = urllib.parse.parse_qs(urlparse(self.path).query)
            provider = str((qs.get("provider") or [""])[0]).lower()
            actor = self._actor()
            if provider not in OAUTH_SETUP_LABELS or actor["role"] != "owner":
                return self._send(404, {"error": "not found"})
            sid = self._sid() or self._cookie(workos_auth.SESSION_COOKIE)
            return self._send(200, _oauth_setup_form(
                provider, _oauth_setup_csrf(sid)),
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
                return self._send(502, {"error": "WorkOS sign-in failed. Try again."}, cookie=clear)
            self.send_response(302); self.send_header("Location", "/connectors")
            self.send_header("Set-Cookie", clear)
            self.send_header("Set-Cookie",
                f"{workos_auth.SESSION_COOKIE}={sid}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=2592000")
            self.end_headers(); return
        if path == "/auth/box":
            actor = self._actor()
            if actor.get("workspace_id") and actor.get("workspace_role") == "viewer":
                return self._send(403, {"error": "Workspace viewers cannot change the workspace Box connection."})
            if actor["role"] == "anonymous":
                return self._send(401, {"error": "Sign in with WorkOS or connect GitHub first, then connect your own Box."})
            if actor["role"] == "owner":
                return self._redirect("/connectors")
            if not core.box_oauth_configured():
                return self._send(503, {"error": "Per-user Box OAuth is not configured yet. Owner must create a Box OAuth app and set BOX_OAUTH_CLIENT_ID, BOX_OAUTH_CLIENT_SECRET and SPRITEOPS_SECRET. Your status stays not connected; the owner's Box is never shared."})
            state = secrets.token_urlsafe(16)
            q = urllib.parse.urlencode({
                "response_type": "code",
                "client_id": os.environ["BOX_OAUTH_CLIENT_ID"],
                "redirect_uri": os.environ.get("SPRITEOPS_PUBLIC_URL",
                    "https://spriteops-cal6v.sprites.app") + "/auth/box/callback",
                "state": state})
            return self._redirect("https://account.box.com/api/oauth2/authorize?" + q,
                [f"spriteops_box_oauth_state={state}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=600",
                 self._oauth_ws_cookie(actor)])
        if path == "/auth/box/callback":
            actor = self._actor()
            qs = urllib.parse.parse_qs(urlparse(self.path).query)
            code = (qs.get("code") or [""])[0]
            state = (qs.get("state") or [""])[0]
            cookie_state = self._cookie("spriteops_box_oauth_state") or ""
            clear = ["spriteops_box_oauth_state=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0",
                     self._OAUTH_WS_CLEAR]
            if actor["role"] != "member":
                return self._send(401, {"error": "Sign in first, then connect your own Box."}, cookie=clear)
            if qs.get("error") or not code:
                return self._send(400, {"error": "Box sign-in was cancelled or denied."}, cookie=clear)
            if not cookie_state or not hmac.compare_digest(state, cookie_state):
                return self._send(400, {"error": "Box OAuth failed: state mismatch. Start Connect again."}, cookie=clear)
            if not core.box_oauth_configured():
                return self._send(503, {"error": "Per-user Box OAuth not configured yet."}, cookie=clear)
            try:
                data = urllib.parse.urlencode({
                    "grant_type": "authorization_code", "code": code,
                    "client_id": os.environ["BOX_OAUTH_CLIENT_ID"],
                    "client_secret": os.environ["BOX_OAUTH_CLIENT_SECRET"],
                    "redirect_uri": os.environ.get("SPRITEOPS_PUBLIC_URL",
                        "https://spriteops-cal6v.sprites.app") + "/auth/box/callback"}).encode()
                req = urllib.request.Request("https://api.box.com/oauth2/token",
                    data=data, headers={"Accept": "application/json",
                                        "User-Agent": "SpriteOps"})
                with urllib.request.urlopen(req, timeout=20) as r:
                    tok = json.load(r)
                access = tok.get("access_token")
                if not access:
                    return self._send(400, {"error": "Box OAuth failed"}, cookie=clear)
                req = urllib.request.Request("https://api.box.com/2.0/users/me",
                    headers={"Authorization": f"Bearer {access}",
                             "User-Agent": "SpriteOps"})
                with urllib.request.urlopen(req, timeout=20) as r:
                    me = json.load(r)
                account = me.get("name") or me.get("login") or "Box"
                scope = core._connector_actor(actor)["scope"]
                core.save_box_connection(scope, account, access,
                                         tok.get("refresh_token"),
                                         tok.get("expires_in"))
                core.save_connector_connection(scope, "box", account, access,
                                               tok.get("refresh_token"),
                                               tok.get("expires_in"))
            except Exception:
                return self._send(502, {"error": "Box OAuth exchange failed. Try Connect again."}, cookie=clear)
            return self._redirect("/connectors", clear)
        if path in ("/auth/gitlab", "/auth/slack"):
            provider = path.rsplit("/", 1)[1]
            actor = self._actor()
            if actor["role"] == "anonymous":
                return self._send(401, {"error": f"Sign in first, then connect your own {provider}."})
            if actor["role"] == "owner":
                return self._redirect("/connectors")
            if not connectors_real.oauth_configured(provider):
                return self._send(503, {"error": f"Per-user {provider} OAuth is not configured yet. "
                    f"Owner must register a {provider} OAuth app and set "
                    f"{provider.upper()}_OAUTH_CLIENT_ID/SECRET. Your status stays not connected."})
            state = secrets.token_urlsafe(16)
            public = os.environ.get("SPRITEOPS_PUBLIC_URL", "https://spriteops-cal6v.sprites.app")
            return self._redirect(connectors_real.oauth_authorize_url(provider, state, public),
                [f"spriteops_{provider}_oauth_state={state}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=600",
                 self._oauth_ws_cookie(actor)])
        if path in ("/auth/gitlab/callback", "/auth/slack/callback"):
            provider = path.split("/")[2]
            actor = self._actor()
            qs = urllib.parse.parse_qs(urlparse(self.path).query)
            code = (qs.get("code") or [""])[0]
            state = (qs.get("state") or [""])[0]
            cookie_state = self._cookie(f"spriteops_{provider}_oauth_state") or ""
            clear = [f"spriteops_{provider}_oauth_state=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0",
                     self._OAUTH_WS_CLEAR]
            if actor["role"] != "member":
                return self._send(401, {"error": "Sign in first, then connect your own account."}, cookie=clear)
            if qs.get("error") or not code:
                return self._send(400, {"error": f"{provider} sign-in was cancelled or denied."}, cookie=clear)
            if not cookie_state or not hmac.compare_digest(state, cookie_state):
                return self._send(400, {"error": f"{provider} OAuth failed: state mismatch. Start Connect again."}, cookie=clear)
            try:
                public = os.environ.get("SPRITEOPS_PUBLIC_URL", "https://spriteops-cal6v.sprites.app")
                account, access, refresh, expires = connectors_real.oauth_exchange(provider, code, public)
                scope = core._connector_actor(actor)["scope"]
                core.save_connector_connection(scope, provider, account, access, refresh, expires)
            except Exception as e:
                return self._send(502, {"error": f"{provider} OAuth exchange failed. Try Connect again."}, cookie=clear)
            return self._redirect("/connectors", clear)
        if path == "/auth/github":
            actor = self._actor()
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
                [f"spriteops_oauth_state={state}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=600",
                 self._oauth_ws_cookie(actor)])
        if path == "/auth/github/callback":
            qs = urllib.parse.parse_qs(urlparse(self.path).query)
            code = (qs.get("code") or [""])[0]
            state = (qs.get("state") or [""])[0]
            cookie_state = ""
            for part in (self.headers.get("Cookie") or "").split(";"):
                if part.strip().startswith("spriteops_oauth_state="):
                    cookie_state = part.strip().split("=", 1)[1]
            clear = ["spriteops_oauth_state=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0",
                     self._OAUTH_WS_CLEAR]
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
            try:
                _actor = self._actor()  # selected workspace via cookie
                if (_actor.get("workos")
                        and not flycontrol.is_admin(None, _actor["workos"])
                        and _actor.get("workspace_id")):
                    core.save_github_connection(
                        "ws:" + str(_actor["workspace_id"]), login, tok)
            except Exception:
                pass
            self.send_response(302); self.send_header("Location", "/connectors")
            for _ck in clear: self.send_header("Set-Cookie", _ck)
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
            if self._actor()["role"] != "owner":
                return self._send(403, {"error": "Fly controls are admin-only for Sethman's owner GitHub/WorkOS sign-in.",
                                        "configured": flycontrol.configured(), "owner_only": True})
            qs = urllib.parse.parse_qs(urlparse(self.path).query)
            return self._send(200, flycontrol.overview((qs.get("period") or ["month"])[0]))
        if path == "/api/ask/job":
            qs = urllib.parse.parse_qs(urlparse(self.path).query)
            jid = (qs.get("id") or [""])[0]
            with _ASK_JOBS_LOCK:
                job = dict(_ASK_JOBS.get(jid) or {})
            poll = (qs.get("poll") or [""])[0]
            if (not job or job.get("actor_key") != _ask_actor_key(self._actor())
                    or not poll or not hmac.compare_digest(
                        poll, str(job.get("poll_token") or ""))):
                return self._send(404, {"error": "ask job not found"})
            job.pop("actor_key", None); job.pop("dedupe", None)
            job.pop("poll_token", None)
            return self._send(200, job)
        if path == "/api/state":
            st = core.state(self._actor()); st["build"] = BUILD
            return self._send(200, st)
        if path == "/api/activity": return self._send(200, core.activity_feed(actor=self._actor()))
        if path == "/api/brain":
            _a=self._actor(); _b=core.brain_status()
            return self._send(200, _b if _a["role"]=="owner" else {"configured":_b.get("configured"),"free_only":True})
        if path.startswith("/builds/"):
            if self._actor()["role"] != "owner":
                return self._send(403, {"error": "Builds are owner-only."})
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
        if path == "/api/phase": return self._send(200, core.public_phase(self._actor()))
        if path == "/health":
            actor = self._actor()
            mode = (core.connector_mode() if actor["role"] == "owner"
                    else "own-github" if actor["github_connected"]
                    else "not-connected")
            return self._send(200, {"ok": True, "build": BUILD, "mode": mode,
                                    "role": actor["role"],
                                    "phase": core.public_phase(actor)})
        if path.endswith((".bak", ".orig", "~")) or "-pre-" in path:
            return self._send(404, {"error": "not found"})
        target = (STATIC / path.lstrip("/")).resolve()
        if STATIC.resolve() in target.parents and target.is_file():
            return self._send(200, target.read_bytes(),
                              mimetypes.guess_type(target.name)[0] or "application/octet-stream")
        return self._send(404, {"error": "not found"})
    def do_POST(self):
        path = unquote(urlparse(self.path).path)  # query string must not 404
        if "\x00" in path or len(path) > 2048:
            return self._send(404, {"error": "not found"})
        # CSRF: state-changing POSTs must be same-origin JSON. Webhook
        # is HMAC-authenticated and exempt. Browsers always send Origin
        # on POST; non-browser clients without Origin must still send
        # JSON content type (a cross-site form cannot).
        if path != "/api/webhook":
            origin = self.headers.get("Origin") or ""
            host = self.headers.get("Host") or ""
            if origin and urllib.parse.urlparse(origin).netloc != host:
                return self._send(403, {"error": "cross-origin request refused"})
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                return self._send(415, {"error": "Content-Type must be application/json"})
            if (self.headers.get("Transfer-Encoding") or "").lower() == "chunked":
                return self._send(411, {"error": "Content-Length required"})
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
            actor = self._actor(body.get("workspace_id"))
            if path != "/api/webhook" and not self._workspace_guard(actor):
                return
            if path == "/api/box":
                act = body.get("action", "archive")
                if act not in ("archive", "test"):
                    return self._send(400, {"error": "action must be archive or test"})
                if actor["role"] == "anonymous":
                    return self._deny(actor, "member")
                if actor["role"] == "member" and \
                        actor.get("workspace_role") == "viewer":
                    return self._send(403, {"error": "Workspace viewers cannot archive to the workspace Box."})
                try:
                    result = (core.box_roundtrip(actor) if act == "test"
                              else core.box_archive_latest(actor))
                except PermissionError as e:
                    return self._send(403, {"error": str(e)})
                except RuntimeError as e:
                    return self._send(400, {"error": str(e)})
                if isinstance(result, dict) and result.get("error"):
                    return self._send(400, result)
                return self._send(200, result)
            if path == "/api/watch":
                if actor["role"] == "owner":
                    return self._send(200, core.watch(body.get("repo", ""),
                                                      body.get("source", "manual")))
                if actor["role"] == "anonymous":
                    return self._deny(actor, "member")
                if actor.get("workspace_role") == "viewer" or not actor.get("github_connected"):
                    return self._send(403, {"error": "Manual Wake needs your own connected GitHub and a member/admin workspace role. Owner data is never used."})
                ws = actor.get("workspace_id") or actor.get("scope")
                try:
                    return self._send(200, core.workspace_watch(
                        body.get("repo", ""), ws, actor["github"],
                        body.get("source", "manual")))
                except PermissionError as e:
                    return self._send(403, {"error": str(e)})
                except Exception as e:
                    return self._send(400, {"error": str(e)[:300]})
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
                for w in core.state({"role":"owner"})["watchlist"]:
                    try:
                        results.append(core.watch(w["repo"], "schedule"))
                    except Exception as e:
                        results.append({"repo": w["repo"], "error": str(e)[:300]})
                return self._send(200, {"results": results})
            if path == "/api/hackathon":
                if not self._require(actor, "owner"): return
                return self._send(200, {"hackathon": core.save_hackathon(body)})
            if path == "/api/watchlist":
                if actor["role"] == "owner":
                    return self._send(200, {"added": core.add_watch(body.get("repo", ""))})
                if actor["role"] == "anonymous":
                    return self._deny(actor, "member")
                if actor.get("workspace_role") == "viewer":
                    return self._send(403, {"error": "Viewer role is read-only; watch requests go through workspace approvals."})
                repo = core.normalize_repo(body.get("repo", ""))
                if not repo:
                    return self._send(400, {"error": "repo must be owner/name"})
                ws = actor.get("workspace_id") or actor.get("scope")
                c = core.db(); c.execute(
                    "INSERT OR IGNORE INTO workspace_watchlist VALUES(?,?,?,?)",
                    (ws, repo, actor.get("github_login") or "", core.time.time()))
                c.commit(); c.close()
                return self._send(200, {"added": repo, "scope": "workspace"})
            if path == "/api/repro":
                if not self._require(actor, "owner"): return
                return self._send(200, core.run_repro(body.get("name", "repro"),
                                                      body.get("script", "print('hello')")))
            if path == "/api/patch":
                if not self._require(actor, "owner"): return
                return self._send(200, core.draft_patch(body.get("title", "patch"),
                                                        body.get("before", ""), body.get("after", "")))
            if path in ("/api/ask/start", "/api/ask"):
                q = body.get("question")
                if not isinstance(q, str) or not q.strip() or len(q) > 4000:
                    return self._send(400, {"error": "question must be 1-4000 characters"})
                hist = body.get("history")
                if hist is not None and not isinstance(hist, list):
                    return self._send(400, {"error": "history must be a list"})
                if actor["role"] == "anonymous" and not _ask_rate_ok(
                        self.client_address[0] if self.client_address else "?"):
                    return self._send(429, {"error": "Too many questions. Wait a minute and try again."})
            if path == "/api/ask/start":
                # Idempotent start: the proxy can drop the start
                # response after the job was created; the browser
                # retries with the same key and must get the SAME
                # job back, not queue a duplicate brain run behind
                # itself (that was the 46s+/no-answer Ask).
                idem = str(body.get("idempotency_key") or "")[:80]
                actor_key = _ask_actor_key(actor)
                # Job id is always unguessable; idempotency/dedupe are
                # stored fields, never derivable from the question/key.
                jid = secrets.token_urlsafe(18)
                idem_hash = (hashlib.sha256((actor_key + "|" + idem).encode()).hexdigest()
                             if idem else "")
                actor_snapshot = dict(actor)
                body_snapshot = dict(body)
                # Dedupe identical in-flight questions per actor even
                # without/with a fresh idempotency key (old tabs and
                # proxy retries otherwise queue duplicate brain runs,
                # each serialized ~47s behind the free-tier cooldown).
                dedupe = hashlib.sha256(
                    (actor_key + "|" +
                     " ".join(str(body.get("question") or "").lower().split())
                     ).encode()).hexdigest()[:24]
                with _ASK_JOBS_LOCK:
                    for _jid, _job in _ASK_JOBS.items():
                        if (_job.get("actor_key") == actor_key
                                and ((idem_hash and _job.get("idem") == idem_hash)
                                     or (_job.get("dedupe") == dedupe
                                         and actor["role"] != "anonymous"))
                                and _job.get("status") in ("queued", "working", "done")
                                and time.time() - _job.get("ts", 0) < 600):
                            return self._send(202, {
                                "id": _jid, "poll_token": _job.get("poll_token"),
                                "status": _job.get("status", "queued"),
                                "build": BUILD})
                    # Bound memory: drop finished jobs older than 10 min.
                    now = time.time()
                    for k in [k for k, v in _ASK_JOBS.items()
                              if v.get("status") in ("done", "error")
                              and now - v.get("ts", now) > 600]:
                        _ASK_JOBS.pop(k, None)
                    if len(_ASK_JOBS) > 200:  # hard bound, oldest finished first
                        for k in sorted(_ASK_JOBS, key=lambda k: _ASK_JOBS[k].get("ts", 0)):
                            if len(_ASK_JOBS) <= 200: break
                            if _ASK_JOBS[k].get("status") in ("done", "error"):
                                _ASK_JOBS.pop(k, None)
                    poll_token = secrets.token_urlsafe(18)
                    _ASK_JOBS[jid] = {"id": jid, "status": "queued",
                                      "ts": now, "dedupe": dedupe, "idem": idem_hash,
                                      "poll_token": poll_token,
                                      "actor_key": actor_key}
                def _run_ask_job():
                    _t0 = time.time()
                    with _ASK_JOBS_LOCK:
                        if jid in _ASK_JOBS:
                            _ASK_JOBS[jid]["status"] = "working"
                    try:
                        result = core.ask(
                            body_snapshot.get("question", ""),
                            actor_snapshot["github"],
                            body_snapshot.get("history") or [],
                            body_snapshot.get("confidence"),
                            actor_role=actor_snapshot["role"],
                            identity={k: actor_snapshot.get(k) for k in
                                      ("role", "scope", "workspace_id",
                                       "workspace_role", "actor_id",
                                       "email", "github_login",
                                       "github_connected")})
                        if actor_snapshot.get("role") == "member":
                            core.log_workspace_activity(
                                actor_snapshot.get("workspace_id")
                                or actor_snapshot.get("scope"),
                                "ask",
                                "Answered · " + str(
                                    result.get("action") or "chat")
                                .replace("_", " "))
                        print(f"ask job done role={actor_snapshot.get('role')} "
                              f"action={result.get('action')} "
                              f"secs={time.time()-_t0:.1f}", flush=True)
                        with _ASK_JOBS_LOCK:
                            _ASK_JOBS[jid].update(
                                status="done", result=result)
                    except Exception as e:
                        print(f"ask job error role={actor_snapshot.get('role')} "
                              f"secs={time.time()-_t0:.1f} err={str(e)[:120]}",
                              flush=True)
                        with _ASK_JOBS_LOCK:
                            _ASK_JOBS[jid].update(
                                status="error", error=str(e)[:300])
                threading.Thread(target=_run_ask_job, daemon=True).start()
                return self._send(202, {"id": jid, "poll_token": poll_token,
                                        "status": "queued", "build": BUILD})
            if path == "/api/ask":
                result = core.ask(
                    body.get("question", ""), actor["github"],
                    body.get("history") or [], body.get("confidence"),
                    actor_role=actor["role"],
                    identity={k: actor.get(k) for k in
                              ("role", "scope", "workspace_id", "workspace_role",
                               "actor_id", "email", "github_login",
                               "github_connected")})
                if actor["role"] == "member":
                    core.log_workspace_activity(
                        actor.get("workspace_id") or actor.get("scope"),
                        "ask", "Answered · " + str(
                            result.get("action") or "chat")
                        .replace("_", " "))
                return self._send(200, result)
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
                    return self._send(403, {"error": str(e),
                                            "code": "workspace_not_member"})
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
            if path == "/api/workos/setup":
                user = core.session_user(self._sid())
                if actor["role"] != "owner":
                    user = None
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
            if path == "/api/oauth/setup":
                actor = self._actor()
                sid = self._sid() or self._cookie(workos_auth.SESSION_COOKIE)
                token = str(body.get("token") or "")
                if actor["role"] != "owner" or not token or not hmac.compare_digest(
                        token, _oauth_setup_csrf(sid)):
                    return self._send(404, {"error": "not found"})
                provider = str(body.get("provider") or "").lower()
                try:
                    result = flycontrol.set_oauth_env(
                        provider, body.get("client_id"),
                        body.get("client_secret"))
                except flycontrol.FlyError as e:
                    return self._send(e.status if 400 <= e.status < 600 else 502,
                                      {"error": str(e)})
                core.log_event(provider,
                               f"{provider} OAuth env configured via setup form")
                threading.Timer(2.0, flycontrol.restart_http_service).start()
                return self._send(200, {"configured": True, "restarting": True,
                                        "provider": provider, **result})
            if path == "/api/workos/logout":
                url = workos_auth.logout(self._cookie(workos_auth.SESSION_COOKIE))
                return self._send(200, {"logged_out": True, "logout_url": url},
                    cookie=f"{workos_auth.SESSION_COOKIE}=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0")
            if path == "/api/connect":
                if actor["role"] != "member":
                    return self._send(403, {"error": "Sign in with your own account first; "
                        "connectors connect per user, never to the owner's."})
                if actor.get("workspace_id") and actor.get("workspace_role") == "viewer":
                    return self._send(403, {"error": "Workspace viewers cannot change workspace connectors."})
                provider = str(body.get("provider") or "").lower()
                scope = core._connector_actor(actor)["scope"]
                try:
                    return self._send(200, core.connect_api_key(scope, provider, str(body.get("api_key") or "")))
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
            if path == "/api/disconnect":
                provider = str(body.get("provider") or "github").lower()
                if provider != "github":
                    if actor["role"] != "member":
                        return self._send(403, {"error": "Only your own connector can be disconnected here."})
                    scope = core._connector_actor(actor)["scope"]
                    return self._send(200, {"disconnected":
                        core.disconnect_connector(scope, provider),
                        "provider": provider})
                login = actor.get("github_login") or None
                # Only a bound GitHub identity may delete its session:
                # a suppressed leftover owner cookie in a member
                # workspace must survive a member disconnect attempt.
                gone = core.disconnect_github(
                    login=login,
                    sid=self._sid() if actor.get("github") else None,
                    actor_id=(actor.get("workos") or {}).get("id"),
                    scope=core._connector_actor(actor)["scope"],
                    workspace_id=actor.get("workspace_id"))
                if not gone and not actor.get("github"):
                    return self._send(403, {"error": "No GitHub session is active for this identity."},
                        cookie="spriteops_session=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0")
                return self._send(200, {"disconnected": bool(gone),
                                        "provider": "github"},
                    cookie="spriteops_session=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0")
            if path == "/api/flow":
                if not self._require(actor, "owner"): return
                return self._send(200, {"flow": core.save_flow(body)})
            if path == "/api/flow/run":
                if not self._require(actor, "owner"): return
                return self._send(200, core.run_flow(body.get("repo", ""), "manual"))
            if path == "/api/dispatch/decide":
                if not self._require(actor, "owner"): return
                if not isinstance(body.get("id"), int) or isinstance(body.get("id"), bool) \
                        or not isinstance(body.get("approve"), bool):
                    return self._send(400, {"error": "id must be an integer and approve a boolean"})
                return self._send(200, core.decide_dispatch(
                    body["id"], body["approve"]))
            if path == "/api/tts":
                if not self._require(actor, "member"): return
                return self._tts(body.get("text", ""), body.get("voice"))
            if path == "/api/fly/action":
                if actor["role"] != "owner":
                    return self._send(403, {"error": "Fly controls are admin-only for Sethman's owner GitHub/WorkOS sign-in."})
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
                if not isinstance(body.get("request", ""), str) or len(body.get("request", "")) > 2000:
                    return self._send(400, {"error": "request must be text up to 2000 characters"})
                return self._send(200, core.plan_build(
                    body.get("request", ""), actor["github"],
                    actor_role=actor["role"]))
            if path == "/api/build/execute":
                if not self._require(actor, "owner"): return
                return self._send(200, core.execute_build(
                    body.get("request", ""), body.get("files") or {},
                    actor["github"], actor_role=actor["role"]))
            if path == "/api/sleep":
                if actor["role"] != "owner":
                    return self._send(401 if actor["role"] == "anonymous" else 403, {"error": "Sleeping the shared Sprite is owner-only. Members pause in their own browser; the Sprite stays up for everyone.",
                                            "role": actor["role"],
                                            "sleep_local": True})
                return self._send(200, core.set_phase("sleeping", "Idle"))
            return self._send(404, {"error": "not found"})
        except ValueError as e:
            return self._send(400, {"error": str(e)[:300],
                                    "phase": core.public_phase(self._actor())})
        except Exception:
            return self._send(500, {"error": "internal error",
                                    "phase": core.public_phase(self._actor())})

    def _method_not_allowed(self):
        return self._send(405, {"error": "method not allowed"})
    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_TRACE = _method_not_allowed

def main():
    port = int(os.environ.get("PORT", "8080"))
    print(f"SpriteOps on :{port} mode={core.connector_mode()}")
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()

if __name__ == "__main__":
    main()
