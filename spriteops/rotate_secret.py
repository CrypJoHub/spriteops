"""Temporary one-time GitHub OAuth secret rotation form.

Armed only while a state file exists on the Sprite disk:
  $SPRITEOPS_DATA/rotate-github-secret.json
  {"token_hash": "<sha256 hex>", "expires_at": <epoch seconds>}

The one-time token itself is never stored server-side (hash only) and is
delivered to the operator in the URL fragment, which browsers do not send
to the server. On a successful rotation the state file is deleted before
the service restarts, so the endpoint self-disables permanently (410)
even across restarts. Expired or missing state also returns 410.
"""
import hashlib, hmac, html, json, os, threading, time
from pathlib import Path

from . import flycontrol

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("SPRITEOPS_DATA", ROOT / "data"))
STATE_FILE = DATA / "rotate-github-secret.json"
PATH = "/rotate-github-secret"
_LOCK = threading.Lock()

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>SpriteOps — rotate GitHub OAuth secret</title>
<style>
body{{font-family:system-ui,sans-serif;background:#e9edf4;color:#14181f;
 display:grid;place-items:center;min-height:100dvh;margin:0;padding:16px;box-sizing:border-box}}
main{{background:#fff;border-radius:20px;padding:28px;max-width:440px;width:100%;
 box-shadow:0 18px 50px rgba(20,24,40,.18);box-sizing:border-box}}
h1{{font-size:20px;margin:0 0 8px}} p{{color:#4a5262;line-height:1.5;font-size:14px}}
label{{display:block;font-size:13px;font-weight:600;margin:16px 0 6px}}
input{{width:100%;box-sizing:border-box;padding:12px;border:1px solid #c9d1de;
 border-radius:12px;font-size:16px}}
button{{width:100%;margin-top:20px;padding:13px;border:0;border-radius:12px;
 background:#14181f;color:#fff;font-size:15px;font-weight:600;cursor:pointer}}
button:disabled{{opacity:.55;cursor:wait}}
.msg{{border-radius:12px;padding:12px 14px;font-size:14px;line-height:1.5}}
.err{{background:#fdecec;color:#7a1616}} .ok{{background:#e7f6ec;color:#14532d}}
</style></head><body><main>{body}</main>
<script>
// Token arrives in the fragment (never sent to the server); move it into
// the form and scrub it from the address bar/history immediately.
(function(){{
  var m = location.hash.match(/token=([^&]+)/);
  if (m) {{
    var f = document.getElementById('token');
    if (f) f.value = decodeURIComponent(m[1]);
    history.replaceState(null, '', location.pathname);
  }}
  var form = document.getElementById('rotate');
  if (form) form.addEventListener('submit', function(){{
    var b = document.getElementById('go');
    b.disabled = true; b.textContent = 'Rotating…';
  }});
}})();
</script></body></html>"""

FORM = """<h1>Rotate GitHub OAuth secret</h1>
<p>One-time form. Paste the <strong>new</strong> client secret generated on the
GitHub OAuth app page. The server updates the <code>http</code> service
environment (preserving every other variable), restarts, and disables this
form. Then delete the old secret on GitHub and reconnect GitHub in SpriteOps.</p>
{error}
<form id="rotate" method="post" action="/rotate-github-secret" autocomplete="off">
<label for="token">One-time token</label>
<input id="token" name="token" type="password" autocomplete="off" required>
<label for="secret">New GitHub OAuth client secret</label>
<input id="secret" name="secret" type="password" autocomplete="off"
 autocapitalize="none" autocorrect="off" spellcheck="false" required>
<button id="go" type="submit">Update secret &amp; restart</button>
</form>"""

DONE = """<h1>Secret rotated</h1>
<p class="msg ok">The <code>http</code> service environment now holds the new
GitHub OAuth client secret, all other variables preserved. This form has
disabled itself and the service is restarting.</p>
<p>Next: delete the <strong>old</strong> client secret on the GitHub OAuth app
page, wait a few seconds, then reconnect GitHub in SpriteOps to prove the new
secret works.</p>"""

GONE = """<h1>Rotation form disabled</h1>
<p class="msg err">This one-time form is no longer active (already used,
expired, or never armed).</p>"""


def _state():
    try:
        d = json.loads(STATE_FILE.read_text())
    except Exception:
        return None
    if not isinstance(d, dict) or not d.get("token_hash"):
        return None
    if float(d.get("expires_at") or 0) <= time.time():
        return None
    return d


def active():
    return _state() is not None


def _token_ok(token, state):
    if not token or not state:
        return False
    digest = hashlib.sha256(str(token).encode()).hexdigest()
    return hmac.compare_digest(digest, str(state["token_hash"]))


def _disable():
    try:
        STATE_FILE.unlink()
    except FileNotFoundError:
        pass


def render(body):
    return PAGE.format(body=body)


def handle_get():
    """Return (status, html)."""
    if not active():
        return 410, render(GONE)
    return 200, render(FORM.format(error=""))


def handle_post(form):
    """form: dict of str->str. Return (status, html, restart_needed)."""
    with _LOCK:
        state = _state()
        if not state:
            return 410, render(GONE), False
        if not _token_ok(form.get("token", ""), state):
            time.sleep(0.5)
            err = '<p class="msg err">Invalid one-time token.</p>'
            return 403, render(FORM.format(error=err)), False
        secret = str(form.get("secret", "")).strip()
        if not (20 <= len(secret) <= 200) or any(c.isspace() for c in secret):
            err = ('<p class="msg err">That does not look like a GitHub client '
                   'secret (expected one unbroken value, 20–200 characters). '
                   'Nothing was changed; the form is still active.</p>')
            return 400, render(FORM.format(error=err)), False
        try:
            flycontrol.rotate_github_oauth_secret(secret)
        except Exception as e:
            # Never echo the submitted secret or any env value.
            err = ('<p class="msg err">Rotation failed: '
                   + html.escape(str(e)[:300])
                   + ' Nothing was disabled; you can retry while the form '
                     'is still active.</p>')
            return 502, render(FORM.format(error=err)), False
        _disable()  # self-disable before restart, survives the restart
        return 200, render(DONE), True


def restart_soon(delay=1.5):
    """Restart after the success response has been flushed to the browser."""
    def _go():
        try:
            flycontrol.restart_http_service()
        except Exception:
            pass  # env already updated; next wake/restart picks it up
    t = threading.Timer(delay, _go)
    t.daemon = True
    t.start()
