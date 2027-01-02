"""WorkOS AuthKit sign-in for SpriteOps (app identity, alongside GitHub connect).

Env-gated, stdlib only. Owner creates a WorkOS project, enables AuthKit,
registers the redirect URI  <SPRITEOPS_PUBLIC_URL>/auth/workos/callback
in the WorkOS Dashboard (Redirects), then sets on the Sprite:
  WORKOS_CLIENT_ID   (client_...)
  WORKOS_API_KEY     (sk_...; used as client_secret server-side only)
  SPRITEOPS_SECRET   (already set; encrypts stored refresh tokens)
Optional: WORKOS_REDIRECT_URI overrides the callback URL.

Flow: /auth/workos -> api.workos.com/user_management/authorize
(provider=authkit) -> callback code -> POST /user_management/authenticate
(grant_type=authorization_code) -> own HttpOnly session cookie, separate
from the GitHub session so repo access is unchanged.
"""
import base64, json, os, secrets, time, urllib.error, urllib.parse, urllib.request
from . import core

API = "https://api.workos.com"
SESSION_COOKIE = "spriteops_workos_session"
STATE_COOKIE = "spriteops_workos_state"
SESSION_TTL = 2592000  # 30 days, same cap as GitHub sessions
_profile_cache = {}  # user_id -> (checked_at, verified); backfill only


def configured():
    return bool(os.environ.get("WORKOS_CLIENT_ID")
                and os.environ.get("WORKOS_API_KEY") and core._secret_key())


def redirect_uri():
    if os.environ.get("WORKOS_REDIRECT_URI"):
        return os.environ["WORKOS_REDIRECT_URI"]
    base = os.environ.get("SPRITEOPS_PUBLIC_URL",
                          "https://spriteops-cal6v.sprites.app").rstrip("/")
    return base + "/auth/workos/callback"


def authorization_url(state, screen_hint=None):
    q = {"client_id": os.environ["WORKOS_CLIENT_ID"],
         "redirect_uri": redirect_uri(),
         "response_type": "code", "provider": "authkit", "state": state}
    if screen_hint in ("sign-in", "sign-up"):
        q["screen_hint"] = screen_hint
    return API + "/user_management/authorize?" + urllib.parse.urlencode(q)


def _authenticate(payload):
    body = {"client_id": os.environ.get("WORKOS_CLIENT_ID", ""),
            "client_secret": os.environ.get("WORKOS_API_KEY", ""), **payload}
    req = urllib.request.Request(
        API + "/user_management/authenticate",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "SpriteOps"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            detail = json.load(e)
            msg = detail.get("message") or detail.get("error") or str(e.code)
        except Exception:
            msg = str(e.code)
        raise RuntimeError(f"WorkOS authentication failed: {msg}")


def exchange_code(code, ip_address=None, user_agent=None):
    payload = {"grant_type": "authorization_code", "code": code}
    if ip_address:
        payload["ip_address"] = ip_address
    if user_agent:
        payload["user_agent"] = user_agent
    return _authenticate(payload)


def _jwt_claims(token):
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part))
    except Exception:
        return {}


def _fetch_user(user_id):
    """Authoritative WorkOS profile (email_verified) via API key.
    Used to backfill sessions created before email_verified was stored;
    returns {} on any failure so sign-in never breaks."""
    key = os.environ.get("WORKOS_API_KEY") or ""
    if not key or not user_id:
        return {}
    req = urllib.request.Request(
        API + "/user_management/users/" + urllib.parse.quote(str(user_id)),
        headers={"Authorization": "Bearer " + key,
                 "User-Agent": "SpriteOps"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.load(r)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _db():
    c = core.db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS workos_users(
      id TEXT PRIMARY KEY, email TEXT, first_name TEXT, last_name TEXT,
      profile_picture_url TEXT, refresh_token TEXT, updated REAL);
    CREATE TABLE IF NOT EXISTS workos_sessions(
      id TEXT PRIMARY KEY, user_id TEXT, workos_session_id TEXT,
      access_exp REAL, created REAL);""")
    cols = [r[1] for r in c.execute("PRAGMA table_info(workos_users)")]
    if "email_verified" not in cols:
        c.execute("ALTER TABLE workos_users ADD COLUMN email_verified INTEGER")
        c.commit()
    return c


def create_session(auth):
    """auth = WorkOS authenticate response. Returns our session id."""
    user = auth.get("user") or {}
    if not user.get("id"):
        raise RuntimeError("WorkOS authentication returned no user")
    claims = _jwt_claims(auth.get("access_token") or "")
    c = _db()
    refresh = auth.get("refresh_token") or ""
    c.execute("INSERT OR REPLACE INTO workos_users VALUES(?,?,?,?,?,?,?,?)",
              (user["id"], user.get("email") or "", user.get("first_name") or "",
               user.get("last_name") or "", user.get("profile_picture_url") or "",
               core._enc(refresh) if refresh else "", time.time(),
               1 if user.get("email_verified") is True else 0))
    sid = secrets.token_urlsafe(32)
    c.execute("INSERT INTO workos_sessions VALUES(?,?,?,?,?)",
              (sid, user["id"], claims.get("sid") or "",
               float(claims.get("exp") or 0), time.time()))
    c.commit(); c.close()
    core.log_event("workos", f"WorkOS sign-in {user.get('email') or user['id']}")
    try:  # personal workspace + claim email invites; never block sign-in
        from . import workspace as _ws
        _ws.ensure_workspace(_public({"id": user["id"],
            "email": user.get("email") or "",
            "first_name": user.get("first_name") or "",
            "last_name": user.get("last_name") or "",
            "profile_picture_url": user.get("profile_picture_url") or "",
            "email_verified": user.get("email_verified") is True}))
    except Exception:
        pass
    return sid


def _public(row):
    name = " ".join(x for x in (row["first_name"], row["last_name"]) if x).strip()
    verified = row["email_verified"] if "email_verified" in row.keys() else None
    return {"id": row["id"], "email": row["email"], "name": name or row["email"],
            "email_verified": verified == 1,
            "profile_picture_url": row["profile_picture_url"] or None}


def session_user(sid):
    if not sid:
        return None
    c = _db()
    row = c.execute(
        "SELECT u.*, s.access_exp, s.created FROM workos_sessions s "
        "JOIN workos_users u ON u.id=s.user_id WHERE s.id=?", (sid,)).fetchone()
    if not row or time.time() - row["created"] > SESSION_TTL:
        if row:
            c.execute("DELETE FROM workos_sessions WHERE id=?", (sid,))
            c.commit()
        c.close(); return None
    # Refresh the WorkOS access token when it has expired, if we can.
    if row["access_exp"] and row["access_exp"] < time.time() and row["refresh_token"]:
        try:
            auth = _authenticate({"grant_type": "refresh_token",
                                  "refresh_token": core._dec(row["refresh_token"])})
            claims = _jwt_claims(auth.get("access_token") or "")
            new_refresh = auth.get("refresh_token") or ""
            ru = auth.get("user") or {}
            if ru.get("id") == row["id"]:
                c.execute("UPDATE workos_users SET email=?, first_name=?, "
                          "last_name=?, profile_picture_url=?, "
                          "email_verified=?, updated=? WHERE id=?",
                          (ru.get("email") or row["email"],
                           ru.get("first_name") or row["first_name"],
                           ru.get("last_name") or row["last_name"],
                           ru.get("profile_picture_url") or row["profile_picture_url"],
                           1 if ru.get("email_verified") is True else 0,
                           time.time(), row["id"]))
            if new_refresh:
                c.execute("UPDATE workos_users SET refresh_token=?, updated=? WHERE id=?",
                          (core._enc(new_refresh), time.time(), row["id"]))
            c.execute("UPDATE workos_sessions SET access_exp=?, workos_session_id=? WHERE id=?",
                      (float(claims.get("exp") or 0),
                       claims.get("sid") or "", sid))
            c.commit()
        except Exception:
            c.execute("DELETE FROM workos_sessions WHERE id=?", (sid,))
            c.commit(); c.close(); return None
    # Backfill: sessions created before email_verified was stored read
    # as unverified forever (owner showed as member). Ask WorkOS once
    # (cached 5 min in-process), persist the authoritative flag.
    verified = row["email_verified"] if "email_verified" in row.keys() else None
    if verified != 1:
        now = time.time()
        hit = _profile_cache.get(row["id"])
        if not hit or now - hit[0] > 300:
            prof = _fetch_user(row["id"])
            if prof.get("id") == row["id"] and "email_verified" in prof:
                v = 1 if prof.get("email_verified") is True else 0
                c.execute("UPDATE workos_users SET email=?, email_verified=?, "
                          "updated=? WHERE id=?",
                          (prof.get("email") or row["email"], v, now, row["id"]))
                c.commit()
                _profile_cache[row["id"]] = (now, v)
                row = c.execute(
                    "SELECT u.*, s.access_exp, s.created FROM workos_sessions s "
                    "JOIN workos_users u ON u.id=s.user_id WHERE s.id=?",
                    (sid,)).fetchone()
            else:
                _profile_cache[row["id"]] = (now, verified)
    user = _public(row); c.close(); return user


def logout(sid):
    """Delete our session; return WorkOS hosted logout URL if known."""
    if not sid:
        return None
    c = _db()
    row = c.execute("SELECT workos_session_id FROM workos_sessions WHERE id=?",
                    (sid,)).fetchone()
    c.execute("DELETE FROM workos_sessions WHERE id=?", (sid,))
    c.commit(); c.close()
    if row and row["workos_session_id"]:
        return (API + "/user_management/sessions/logout?session_id="
                + urllib.parse.quote(row["workos_session_id"]))
    return None
