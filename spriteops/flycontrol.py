"""Owner-only Fly Sprites control plane for SpriteOps Settings.

The scoped Sprites token lives only in the service environment
(FLY_SPRITES_TOKEN / SPRITE_TOKEN), never in the page, logs or artifacts.
Every response is redacted before it reaches the browser: service env
values and anything secret-shaped are stripped (the Sprites API returns
service env in plaintext, so this matters).

Destructive actions require an exact typed confirmation, checked here
server-side, not just in the UI.
"""
import json, os, re, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

API = os.environ.get("FLY_SPRITES_API", "https://api.sprites.dev").rstrip("/")
SPRITE = os.environ.get("FLY_SPRITE_NAME", "spriteops")
ORG = os.environ.get("FLY_ORG", "crypjo-hub")
OWNER = os.environ.get("SPRITEOPS_OWNER_LOGIN", "CrypJoHub")
OWNER_EMAIL = os.environ.get("SPRITEOPS_OWNER_EMAIL",
                             "joshuamatthew044@gmail.com").lower()
OWNER_WORKOS_ID = os.environ.get("SPRITEOPS_OWNER_WORKOS_ID", "")
VERSION = "2026-12-01"

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-:]{0,127}$")
SECRET_KEY = re.compile(r"(secret|token|password|passwd|api[_-]?key|access[_-]?key|"
                        r"private|credential|authorization|cookie)", re.I)


def token():
    return os.environ.get("FLY_SPRITES_TOKEN") or os.environ.get("SPRITE_TOKEN") or ""


def configured():
    return bool(token())


def is_owner(user):
    return bool(user) and str(user.get("login", "")).lower() == OWNER.lower()

def is_admin(github_user=None, workos_user=None):
    """Platform admin = Sethman only: owner GitHub, or verified owner
    WorkOS identity (exact id if configured, else verified email)."""
    if is_owner(github_user):
        return True
    w = workos_user or {}
    if OWNER_WORKOS_ID and str(w.get("id") or "") == OWNER_WORKOS_ID:
        return True
    return bool(w.get("email_verified") is True
                and str(w.get("email") or "").lower() == OWNER_EMAIL)


_SECRET_VALUE = re.compile(
    r"\bfm2_[A-Za-z0-9_\-]{8,}"
    r"|\bBearer\s+[A-Za-z0-9_\-\.]{12,}"
    r"|\b(?:sk|ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_\-]{8,}")


def redact(obj, key=""):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k == "env" and isinstance(v, dict):
                out[k] = {ek: "[redacted]" for ek in v}
            elif SECRET_KEY.search(str(k)) and not isinstance(v, list) \
                    and v not in (None, "", True, False):
                # Any shape: {"token": {"value": ...}} must not slip through.
                # Booleans (token_present) carry no secret and stay readable;
                # lists (tokens: [...]) recurse so ids stay visible.
                out[k] = "[redacted]"
            else:
                out[k] = redact(v, k)
        return out
    if isinstance(obj, list):
        return [redact(x, key) for x in obj]
    if isinstance(obj, str):
        return _SECRET_VALUE.sub("[redacted token]", obj)
    return obj


class FlyError(RuntimeError):
    def __init__(self, status, body):
        self.status = status
        msg = ""
        if isinstance(body, dict):
            msg = body.get("message") or body.get("error") or body.get("code") or ""
            if isinstance(msg, dict):
                msg = msg.get("message") or msg.get("code") or json.dumps(msg)[:200]
        super().__init__(f"Fly API {status}: {msg or 'request refused'}"[:300])


def _parse_json_body(raw):
    """Parse a Sprites API body. Some write endpoints (service PUT/restart)
    stream NDJSON progress lines instead of one JSON document, e.g.
    {"type":"started"}\\n{"type":"complete"} — accept both shapes."""
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except Exception:
        pass
    lines = []
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            lines.append(json.loads(line))
        except Exception:
            raise ValueError("non-JSON response body")
    if not lines:
        return {}
    return lines[-1] if len(lines) == 1 else {"events": lines}


def api(method, path, body=None, timeout=25, stream_lines=0):
    """One Sprites API call. stream_lines>0 collects NDJSON lines (bounded)."""
    if not configured():
        raise FlyError(503, {"message": "scoped Fly token not configured on the Sprite "
                                        "(FLY_SPRITES_TOKEN). Owner controls are locked."})
    url = API + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token()}",
        "Sprites-Api-Version": VERSION,
        "Content-Type": "application/json",
        "Accept": "application/x-ndjson" if stream_lines else "application/json",
        "User-Agent": "SpriteOps-FlyControl"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if stream_lines:
                lines = []
                deadline = time.time() + timeout
                while len(lines) < stream_lines and time.time() < deadline:
                    raw = r.readline()
                    if not raw:
                        break
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        lines.append(redact(json.loads(raw)))
                    except Exception:
                        lines.append({"line": redact(
                            raw.decode("utf-8", "replace")[:500])})
                return {"lines": lines}
            raw = r.read()
            if not raw:
                return {"ok": True, "status": r.status}
            try:
                return redact(_parse_json_body(raw))
            except Exception:
                return {"text": redact(raw.decode("utf-8", "replace")[:4000])}
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            body_e = json.loads(raw)
        except Exception:
            body_e = {"message": raw.decode("utf-8", "replace")[:200]}
        raise FlyError(e.code, redact(body_e))
    except Exception as e:
        raise FlyError(502, {"message": f"Fly API unreachable: {e}"[:200]})


def _raw_api(method, path, body=None, timeout=25):
    """Sprites API call WITHOUT redaction. Internal only: callers must never
    return, log or store the result (service env comes back in plaintext).
    Errors are still redacted before raising."""
    if not configured():
        raise FlyError(503, {"message": "scoped Fly token not configured on the Sprite "
                                        "(FLY_SPRITES_TOKEN)."})
    data = json.dumps(body).encode() if body is not None else None
    # No Sprites-Api-Version header here: the versioned schema wraps the
    # service as {data:{process:{env}}} and PUT expects that schema, while
    # the unversioned flat {name,cmd,args,dir,http_port,needs,env} schema
    # is what rotate reads/writes (verified live 2026-12-27). Sending the
    # version header caused "unexpected http service definition shape".
    req = urllib.request.Request(API + path, data=data, method=method, headers={
        "Authorization": f"Bearer {token()}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "SpriteOps-FlyControl"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return _parse_json_body(raw) if raw else {"ok": True, "status": r.status}
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            body_e = json.loads(raw)
        except Exception:
            body_e = {"message": raw.decode("utf-8", "replace")[:200]}
        raise FlyError(e.code, redact(body_e))
    except FlyError:
        raise
    except Exception as e:
        raise FlyError(502, {"message": f"Fly API unreachable: {e}"[:200]})


def _flat_service(svc):
    """Normalize a service GET to the flat definition schema. Accepts the
    unversioned flat shape and, defensively, the versioned
    {data:{process:{argv,cwd,env},endpoint:{port}}} shape."""
    if not isinstance(svc, dict):
        return None
    if isinstance(svc.get("env"), dict):
        return {k: v for k, v in svc.items() if k != "state"}
    inner = svc.get("data")
    if isinstance(inner, dict):
        proc = inner.get("process") or {}
        if isinstance(proc.get("env"), dict):
            argv = proc.get("argv") or []
            return {"name": "http",
                    "cmd": argv[0] if argv else "python3",
                    "args": argv[1:],
                    "dir": proc.get("cwd") or "/home/sprite/app",
                    "http_port": (inner.get("endpoint") or {}).get("port", 8080),
                    "needs": None,
                    "env": dict(proc["env"])}
    return None


def _update_service_env(updates):
    """Merge `updates` into the http service env via the Fly token,
    preserving the full service definition and every other env variable
    exactly. Verifies by re-reading. Returns counts only; values are
    never returned, logged or stored."""
    s = urllib.parse.quote(SPRITE)
    path = f"/v1/sprites/{s}/services/http"
    definition = _flat_service(_raw_api("GET", path))
    if definition is None:
        raise FlyError(502, {"message": "unexpected http service definition shape"})
    old_env = dict(definition["env"])
    definition["env"] = {**old_env, **updates}
    _raw_api("PUT", path, definition)  # response discarded: may echo env
    check = _flat_service(_raw_api("GET", path))
    new_env = check.get("env") if check else None
    if not isinstance(new_env, dict):
        raise FlyError(502, {"message": "could not verify http service env after update"})
    if any(new_env.get(k) != v for k, v in updates.items()):
        raise FlyError(502, {"message": "env update did not take; values unchanged"})
    changed = [k for k in set(old_env) | set(new_env)
               if k not in updates
               and old_env.get(k) != new_env.get(k)]
    if changed:
        raise FlyError(502, {"message": "env verification failed: other variables "
                                        "changed (" + ", ".join(sorted(changed)) + ")"})
    return {"updated": True, "env_keys_preserved": len(new_env),
            "env_keys_set": sorted(updates)}


def rotate_github_oauth_secret(new_secret):
    """Replace GITHUB_OAUTH_CLIENT_SECRET in the http service env."""
    return _update_service_env({"GITHUB_OAUTH_CLIENT_SECRET": new_secret})


def set_workos_env(client_id, api_key):
    """Set WORKOS_CLIENT_ID + WORKOS_API_KEY in the http service env.
    The API key arrives only over the one-time setup form (HTTPS POST to
    this service) and is written straight to the service env; it is
    never returned, logged or stored on disk."""
    client_id = str(client_id or "").strip()
    api_key = str(api_key or "").strip()
    if not re.fullmatch(r"client_[A-Za-z0-9_\-]{8,128}", client_id):
        raise FlyError(400, {"message": "client ID must look like client_..."})
    if not re.fullmatch(r"sk_[A-Za-z0-9_\-]{8,256}", api_key):
        raise FlyError(400, {"message": "API key must look like sk_..."})
    return _update_service_env({"WORKOS_CLIENT_ID": client_id,
                                "WORKOS_API_KEY": api_key})


OAUTH_SETUP_PROVIDERS = ("box", "gitlab", "slack")


def set_oauth_env(provider, client_id, client_secret):
    """Set <PROVIDER>_OAUTH_CLIENT_ID/SECRET in the http service env.
    Values arrive only over the owner-only setup form (HTTPS POST to
    this service, pasted by the owner from the provider console) and
    are written straight to the service env; never returned, logged
    or stored on disk."""
    provider = str(provider or "").strip().lower()
    if provider not in OAUTH_SETUP_PROVIDERS:
        raise FlyError(400, {"message": "provider must be box, gitlab or slack"})
    client_id = str(client_id or "").strip()
    client_secret = str(client_secret or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._\-]{8,256}", client_id):
        raise FlyError(400, {"message": "client ID looks invalid"})
    if not re.fullmatch(r"[A-Za-z0-9._\-]{8,256}", client_secret):
        raise FlyError(400, {"message": "client secret looks invalid"})
    p = provider.upper()
    return _update_service_env({f"{p}_OAUTH_CLIENT_ID": client_id,
                                f"{p}_OAUTH_CLIENT_SECRET": client_secret})


def restart_http_service():
    s = urllib.parse.quote(SPRITE)
    return api("POST", f"/v1/sprites/{s}/services/http/restart", {})


def _section(fn):
    try:
        return {"ok": True, "data": fn()}
    except FlyError as e:
        return {"ok": False, "error": str(e), "status": e.status}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


def _usage_q(period):
    now = int(time.time())
    spans = {"today": 86400, "week": 7 * 86400, "month": 30 * 86400}
    span = spans.get(period, 86400)
    fmt = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
    return urllib.parse.urlencode({"start": fmt(now - span), "end": fmt(now)})


def overview(period="month"):
    """Every Fly section, each honestly ok/error. Parallel, bounded."""
    if period not in ("today", "week", "month"):
        period = "month"
    s = urllib.parse.quote(SPRITE)
    jobs = {
        "sprite": lambda: api("GET", f"/v1/sprites/{s}"),
        "sprites": lambda: api("GET", "/v1/sprites?max_results=100"),
        "keep_awake": lambda: api("GET", f"/v1/sprites/{s}/keep-awake"),
        "usage_sprite": lambda: api("GET", f"/v1/usage/{s}?{_usage_q(period)}"),
        "usage_org": lambda: api("GET", f"/v1/usage?{_usage_q(period)}&group_by=sprite"),
        "checkpoints": lambda: api("GET", f"/v1/sprites/{s}/checkpoints"),
        "automations": lambda: api("GET", f"/v1/sprites/{s}/automations"),
        "services": lambda: api("GET", f"/v1/sprites/{s}/services"),
        "grants": lambda: api("GET", "/v1/service-grants"),
        "discovery": lambda: api("GET", f"/v1/sprites/{s}/discovery"),
        "sprite_grants": lambda: api("GET", f"/v1/sprites/{s}/service-grants"),
        "network": lambda: api("GET", f"/v1/sprites/{s}/policy/network"),
        "connectors": lambda: api("GET", "/v1/oauth/connections"),
        "tokens": lambda: api("GET", "/v1/tokens"),
        "token_self": lambda: api("GET", "/v1/tokens/self"),
        "ssh_keys": lambda: api("GET", "/v1/ssh-keys"),
        "org_settings": lambda: api("GET", "/v1/organization/settings"),
        "exec_sessions": lambda: api("GET", f"/v1/sprites/{s}/exec"),
    }
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {k: ex.submit(_section, fn) for k, fn in jobs.items()}
        sections = {k: f.result() for k, f in futs.items()}
    return {"configured": configured(), "sprite": SPRITE, "org": ORG,
            "api_version": VERSION, "period": period, "sections": sections,
            "fetched_at": time.time()}


def _q(v):
    """Quote one path segment (no / traversal via id params)."""
    return urllib.parse.quote(str(v or ""), safe="")


def _name(v, what="name"):
    v = str(v or "").strip()
    if not NAME_RE.match(v):
        raise ValueError(f"invalid {what}: use letters, digits, _ . - :")
    return v


def _confirm(params, expected, what):
    if str(params.get("confirm", "")).strip() != expected:
        raise ValueError(f"{what} needs typed confirmation: type {expected} exactly.")


def _json_param(params, key):
    v = params.get(key)
    if isinstance(v, str):
        v = json.loads(v) if v.strip() else {}
    if not isinstance(v, (dict, list)):
        raise ValueError(f"{key} must be JSON")
    return v


# action -> (destructive confirmation or None, handler)
def action(name, params=None):
    p = params or {}
    s = urllib.parse.quote(SPRITE)
    tgt = urllib.parse.quote(_name(p.get("sprite") or SPRITE, "sprite name"))

    def sprite_path(suffix=""):
        return f"/v1/sprites/{tgt}{suffix}"

    handlers = {
        # power & keep-awake
        "start": lambda: api("POST", sprite_path("/start"), {}),
        "start_cold": lambda: api("POST", sprite_path("/start"), {"cold": True}),
        "stop": lambda: api("POST", sprite_path("/stop"), {"mode": "warm"}),
        "cold_stop": lambda: api("POST", sprite_path("/stop"), {"mode": "cold"}),
        "suspend": lambda: api("POST", sprite_path("/suspend"), {}),
        "keep_awake": lambda: api("POST", sprite_path("/keep-awake"),
                                   {"duration_seconds": max(60, min(3600, int(p.get("minutes", 15)) * 60))}),
        "release_lease": lambda: api("DELETE", sprite_path("/keep-awake")),
        # spend limit (PUT sprite; full-access only per Fly docs)
        "set_spend_limit": lambda: api("PUT", sprite_path(),
                                       {"spend_limit": {"amount_cents": max(1, int(round(float(p["dollars"]) * 100)))}}),
        "remove_spend_limit": lambda: api("PUT", sprite_path(), {"spend_limit": None}),
        # logs & changefeed (bounded streams)
        "logs": lambda: api("GET", sprite_path("/logs") + "?timeout_ms=4000",
                            timeout=12, stream_lines=120),
        "service_logs": lambda: api(
            "GET", sprite_path(f"/services/{urllib.parse.quote(_name(p.get('service','http'),'service'))}/logs")
            + "?timeout_ms=4000", timeout=12, stream_lines=120),
        "changefeed": lambda: api("GET", sprite_path("/changefeed") + "?timeout_ms=4000",
                                  timeout=12, stream_lines=60),
        "changefeed_all": lambda: api("GET", "/v1/changefeed?timeout_ms=4000",
                                      timeout=12, stream_lines=60),
        # checkpoints
        "checkpoint_create": lambda: api("POST", sprite_path("/checkpoint"),
                                         {"comment": str(p.get("comment", ""))[:512]},
                                         timeout=60, stream_lines=40),
        "checkpoint_get": lambda: api("GET", sprite_path(
            f"/checkpoints/{urllib.parse.quote(_name(p.get('id'),'checkpoint id'))}")),
        # ForkRequest schema (Sprites API 2026-12-01): id is required,
        # new_sprite_name optional. The old checkpoint_id/name keys were
        # silently wrong against that schema.
        "checkpoint_fork": lambda: api("POST", sprite_path("/fork"), {
            "id": _name(p.get("id"), "checkpoint id"),
            **({"new_sprite_name": _name(p["name"], "fork name")}
               if p.get("name") else {}),
            "ephemeral_disk": bool(p.get("ephemeral"))}, timeout=90),
        # automations
        "automation_save": lambda: api(
            "PUT", sprite_path(f"/automations/{urllib.parse.quote(_name(p.get('name'),'automation name'))}"),
            _automation_body(p)),
        "automation_pause": lambda: api(
            "PUT", sprite_path(f"/automations/{urllib.parse.quote(_name(p.get('name'),'automation name'))}"),
            {"enabled": False}),
        "automation_resume": lambda: api(
            "PUT", sprite_path(f"/automations/{urllib.parse.quote(_name(p.get('name'),'automation name'))}"),
            {"enabled": True}),
        "automation_run": lambda: api(
            "POST", sprite_path(f"/automations/{urllib.parse.quote(_name(p.get('name'),'automation name'))}/run"), {}),
        "automation_get": lambda: api(
            "GET", sprite_path(f"/automations/{urllib.parse.quote(_name(p.get('name'),'automation name'))}")),
        # services
        "service_start": lambda: _service(p, "start"),
        "service_stop": lambda: _service(p, "stop"),
        "service_restart": lambda: _service(p, "restart"),
        "service_get": lambda: api("GET", sprite_path(
            f"/services/{urllib.parse.quote(_name(p.get('service'),'service'))}")),
        "service_register": lambda: api(
            "PUT", sprite_path(f"/services/{urllib.parse.quote(_name(p.get('service'),'service'))}"),
            _json_param(p, "definition")),
        "services_replace_all": lambda: api("PUT", sprite_path("/services"),
                                            _json_param(p, "definition")),
        # exec sessions
        "exec_kill": lambda: api("POST", sprite_path(
            f"/exec/{urllib.parse.quote(_name(p.get('session_id'),'session id'))}/kill"),
            {"signal": str(p.get("signal", "TERM"))[:16]}),
        # sprites
        "sprite_create": lambda: api("POST", "/v1/sprites", {
            "name": _name(p.get("name"), "sprite name"),
            **({"labels": [str(x)[:64] for x in p.get("labels", [])]} if p.get("labels") else {}),
            **({"start": bool(p["start"])} if "start" in p else {})}, timeout=120),
        "sprite_update": lambda: api("PUT", sprite_path(), _json_param(p, "definition")),
        "sprite_labels": lambda: api("PUT", sprite_path(),
                                     {"labels": [str(x)[:64] for x in p.get("labels", [])]}),
        # network policy
        "network_audit": lambda: api("GET", sprite_path("/policy/network/audit") + "?" +
                                     urllib.parse.urlencode({
                                         "since_ms": int(p.get("since_ms") or (time.time() - 86400) * 1000),
                                         "until_ms": int(p.get("until_ms") or time.time() * 1000)}),
                                     timeout=20, stream_lines=200),
        # connectors
        "connector_get": lambda: api("GET", f"/v1/oauth/connections/{_q(p.get('id',''))}"),
        "connector_usage": lambda: api("GET", f"/v1/oauth/connections/{_q(p.get('id',''))}/usage"),
        "connector_balance": lambda: api("GET", f"/v1/oauth/connections/{_q(p.get('id',''))}/balance"),
        "connector_policy": lambda: api("PUT", f"/v1/oauth/connections/{_q(p.get('id',''))}",
                                        {"access_policy": _json_param(p, "access_policy")}),
        "connector_custom_create": lambda: api("POST", "/v1/oauth/connections/custom_api",
                                               _json_param(p, "definition")),
        "connector_custom_update": lambda: api(
            "PUT", f"/v1/oauth/connections/custom_api/{_q(p.get('id',''))}",
            _json_param(p, "definition")),
        "connector_custom_test": lambda: api("POST", "/v1/oauth/connections/custom_api/test",
                                             _json_param(p, "definition")),
        "connector_api_key": lambda: api("POST", "/v1/oauth/connections/api_key",
                                         _json_param(p, "definition")),
        "connector_provision": lambda: api("POST", "/v1/oauth/connections/provision",
                                           _json_param(p, "definition")),
        "connector_mcp_authorize": lambda: api("POST", "/v1/oauth/custom_mcp/authorize",
                                               _json_param(p, "definition")),
        "connector_oauth_authorize": lambda: api(
            "POST", f"/v1/oauth/{urllib.parse.quote(_name(p.get('provider'),'provider'))}/authorize",
            _json_param(p, "definition") if p.get("definition") else {}),
        "connector_reauthorize": lambda: api(
            "POST", f"/v1/oauth/connections/{_q(p.get('id',''))}/reauthorize", {}),
        "connector_fly_private": lambda: api("POST", "/v1/oauth/connections/fly",
                                             _json_param(p, "definition")),
        "connector_fly_replace_token": lambda: api(
            "PUT", f"/v1/oauth/connections/{_q(p.get('id',''))}/fly",
            _json_param(p, "definition")),
        # grants
        "grant_create": lambda: api("POST", "/v1/service-grants", _json_param(p, "definition")),
        "grant_update": lambda: api(
            "PUT", f"/v1/service-grants/{urllib.parse.quote(_name(p.get('service'),'service'))}/"
                   f"{_q(p.get('id',''))}", _json_param(p, "definition")),
        "grant_get": lambda: api(
            "GET", f"/v1/service-grants/{urllib.parse.quote(_name(p.get('service'),'service'))}/"
                   f"{_q(p.get('id',''))}"),
        # tokens (mint/attenuate return a value shown once by the UI, never stored)
        "token_mint": lambda: _mint(p, attenuate=False),
        "token_attenuate": lambda: _mint(p, attenuate=True),
    }
    destructive = {
        "checkpoint_restore": ("RESTORE", lambda: api(
            "POST", sprite_path(f"/checkpoints/{urllib.parse.quote(_name(p.get('id'),'checkpoint id'))}/restore"),
            {}, timeout=90, stream_lines=40)),
        "checkpoint_delete": ("DELETE", lambda: api(
            "DELETE", sprite_path(f"/checkpoints/{urllib.parse.quote(_name(p.get('id'),'checkpoint id'))}"))),
        "automation_delete": ("DELETE", lambda: api(
            "DELETE", sprite_path(f"/automations/{urllib.parse.quote(_name(p.get('name'),'automation name'))}"))),
        "service_delete": ("DELETE", lambda: _service_delete(p, sprite_path)),
        "sprite_delete": (None, lambda: _sprite_delete(p)),  # confirm = sprite name
        "network_replace": ("REPLACE", lambda: api(
            "PUT", sprite_path("/policy/network"), {"rules": _json_param(p, "rules")})),
        "network_remove": ("REMOVE", lambda: api("DELETE", sprite_path("/policy/network"))),
        "connector_delete": ("DELETE", lambda: api(
            "DELETE", f"/v1/oauth/connections/{_q(p.get('id',''))}")),
        "grant_delete": ("DELETE", lambda: api(
            "DELETE", f"/v1/service-grants/{urllib.parse.quote(_name(p.get('service'),'service'))}/"
                      f"{_q(p.get('id',''))}")),
        "token_revoke": ("REVOKE", lambda: api(
            "DELETE", f"/v1/tokens/{_q(p.get('id',''))}")),
        "ssh_revoke": ("REVOKE", lambda: api(
            "POST", "/v1/ssh-keys/revoke", {"fingerprint": str(p.get("fingerprint", ""))})),
    }
    if name in destructive:
        expected, fn = destructive[name]
        if name == "sprite_delete":
            expected = _name(p.get("sprite"), "sprite name")
        _confirm(p, expected, name.replace("_", " "))
        return fn()
    if name not in handlers:
        raise ValueError(f"unknown Fly action: {name}")
    return handlers[name]()


def _service(p, verb):
    svc = urllib.parse.quote(_name(p.get("service", "http"), "service"))
    tgt = urllib.parse.quote(_name(p.get("sprite") or SPRITE, "sprite name"))
    return api("POST", f"/v1/sprites/{tgt}/services/{svc}/{verb}", {})


def _service_delete(p, sprite_path):
    svc = _name(p.get("service"), "service")
    if svc == "http":
        raise ValueError("the default http service routes the Sprite URL and cannot be deleted; "
                         "change it with Register instead.")
    return api("DELETE", sprite_path(f"/services/{urllib.parse.quote(svc)}"))


def _sprite_delete(p):
    name = _name(p.get("sprite"), "sprite name")
    if name == SPRITE:
        raise ValueError("refusing to delete the Sprite this site runs on from inside itself; "
                         "use the Fly dashboard or flyctl for that.")
    return api("DELETE", f"/v1/sprites/{urllib.parse.quote(name)}")


def _automation_body(p):
    when = {"type": "cron", "expression": str(p.get("cron", "")).strip()}
    if p.get("timezone"):
        when["timezone"] = str(p["timezone"])[:64]
    if p.get("action_type") == "exec":
        argv = p.get("argv") or []
        if isinstance(argv, str):
            argv = [x for x in argv.split("\n") if x.strip()] or ["sh", "-lc", argv]
        act = {"type": "exec", "argv": [str(x) for x in argv][:32],
               "after": p.get("after", "sleep_if_woken")}
        if p.get("timeout"):
            act["timeout"] = max(1, min(86400, int(p["timeout"])))
    else:
        act = {"type": "wake"}
        if p.get("timeout"):
            act["timeout"] = max(1, min(86400, int(p["timeout"])))
    body = {"when": when, "action": act}
    if "enabled" in p:
        body["enabled"] = bool(p["enabled"])
    return body


def _mint(p, attenuate):
    body = {}
    if p.get("ttl_hours"):
        body["ttl"] = max(60, min(365 * 86400, int(float(p["ttl_hours"]) * 3600)))
    if p.get("sprites"):
        body["sprites"] = _json_param(p, "sprites")
    if p.get("privileges"):
        body["privileges"] = [str(x) for x in p["privileges"]]
    if p.get("name_prefix"):
        body["name_prefix"] = str(p["name_prefix"])[:64]
    if p.get("labels"):
        body["labels"] = [str(x)[:64] for x in p["labels"]]
    if p.get("max_sprites") is not None and p.get("max_sprites") != "":
        body["max_sprites"] = int(p["max_sprites"])
    # raw call: the minted value is returned to the owner once, never logged/stored
    if not configured():
        raise FlyError(503, {"message": "scoped Fly token not configured"})
    req = urllib.request.Request(
        API + ("/v1/tokens/attenuate" if attenuate else "/v1/tokens"),
        data=json.dumps(body).encode(), method="POST", headers={
            "Authorization": f"Bearer {token()}", "Sprites-Api-Version": VERSION,
            "Content-Type": "application/json", "User-Agent": "SpriteOps-FlyControl"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            d = json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            raise FlyError(e.code, redact(json.loads(e.read())))
        except FlyError:
            raise
        except Exception:
            raise FlyError(e.code, {"message": "mint refused"})
    return {"minted": True, "show_once": d.get("token") or d.get("data", {}).get("token"),
            "id": d.get("id"), "note": "Copy it now. It is not stored or shown again."}


# --- Agent Plan usage + deploy targets (builder) ---
_usage_cache = {"ts": 0.0, "sprites": None, "machines": None}


def fly_api_token():
    return (os.environ.get("FLY_API_TOKEN")
            or os.environ.get("FLY_ACCESS_TOKEN") or "")


def _machines_api(method, path, body=None, timeout=25):
    tok = fly_api_token()
    if not tok:
        raise FlyError(503, {"message": "FLY_API_TOKEN not set on the Sprite; "
                                        "Machines/Postgres deploy is locked"})
    req = urllib.request.Request(
        "https://api.machines.dev/v1" + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {tok}",
                 "Content-Type": "application/json",
                 "User-Agent": "SpriteOps-FlyControl"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raise FlyError(e.code, {"message": e.read()[:300].decode(
            "utf-8", "replace")})


def list_sprite_names():
    """All Sprite names in the org, or None when unreadable."""
    if not configured():
        return None
    try:
        data = api("GET", "/v1/sprites?max_results=100", timeout=8)
        rows = data.get("sprites") or data.get("data") or data
        if isinstance(rows, list):
            return [str(r.get("name") or "") for r in rows
                    if isinstance(r, dict) and r.get("name")]
    except Exception:
        pass
    return None

def invalidate_usage_cache():
    _usage_cache["ts"] = 0.0

def usage_counts():
    """Real Sprite/Machine counts for Agent Plan caps (60s cache).

    Unknown stays None so the builder blocks instead of assuming zero.
    """
    now = time.time()
    if now - _usage_cache["ts"] < 60:
        return {"sprites": _usage_cache["sprites"],
                "machines": _usage_cache["machines"]}
    sprites = machines = None
    if configured():
        try:
            data = api("GET", "/v1/sprites?max_results=100", timeout=8)
            rows = data.get("sprites") or data.get("data") or data
            if isinstance(rows, list):
                sprites = len(rows)
        except Exception:
            sprites = None
    if fly_api_token():
        try:
            apps = _machines_api(
                "GET", f"/apps?org_slug={urllib.parse.quote(ORG)}")
            machines = 0
            for app in (apps.get("apps") or []):
                name = urllib.parse.quote(app.get("name", ""))
                ms = _machines_api("GET", f"/apps/{name}/machines")
                machines += len(ms if isinstance(ms, list) else [])
        except Exception:
            machines = None
    _usage_cache.update(ts=now, sprites=sprites, machines=machines)
    return {"sprites": sprites, "machines": machines}


def deploy_machine(name, html_text):
    """Create a Fly app + one Machine serving the built page.

    Requires FLY_API_TOKEN (Machines API) and prepaid credit/budget
    already checked by the builder. Never pays for credit itself.
    """
    import base64
    app = _name(name, "app name").lower()[:40]
    _machines_api("POST", "/apps", {"app_name": app, "org_slug": ORG})
    b64 = base64.b64encode(html_text.encode()).decode()
    script = (f"mkdir -p /srv && echo {b64} | base64 -d > /srv/index.html "
              "&& cd /srv && python3 -m http.server 8080")
    machine = _machines_api("POST", f"/apps/{app}/machines", {
        "name": app, "region": os.environ.get("FLY_REGION", "iad"),
        "config": {
            "image": "python:3.12-alpine",
            "init": {"cmd": ["sh", "-c", script]},
            "services": [{"protocol": "tcp", "internal_port": 8080,
                          "ports": [{"port": 443,
                                     "handlers": ["tls", "http"]},
                                    {"port": 80,
                                     "handlers": ["http"]}]}],
            "auto_destroy": False,
            "restart": {"policy": "on-failure"},
        }})
    return {"app": app, "machine_id": machine.get("id"),
            "url": f"https://{app}.fly.dev/"}


def stop_machine(app, machine_id):
    return _machines_api(
        "POST",
        f"/apps/{urllib.parse.quote(app)}/machines/"
        f"{urllib.parse.quote(str(machine_id))}/stop", {})


def exec_sprite(sprite, argv, env=None, timeout_ms=600000):
    """Run a command in a Sprite via the Sprites exec API (NDJSON events).

    Env values must be non-secret task metadata / grant references only:
    callers must never pass tokens, cookies or session values. Output is
    redacted by api() before it reaches logs/UI.
    """
    name = _name(sprite, "sprite name")
    safe_env = {}
    for k, v in (env or {}).items():
        if SECRET_KEY.search(str(k)):
            raise ValueError(f"refusing secret-shaped exec env key: {k}")
        safe_env[str(k)[:64]] = str(v)[:2000]
    body = {"argv": [str(a)[:500] for a in argv],
            "env": safe_env, "stream": True,
            "timeout_ms": max(1000, min(600000, int(timeout_ms))),
            "max_output_bytes": 1048576}
    result = api("POST", f"/v1/sprites/{urllib.parse.quote(name)}/exec",
                 body, timeout=min(620, body["timeout_ms"] // 1000 + 20),
                 stream_lines=2000)
    lines = result.get("lines") if isinstance(result, dict) else None
    if isinstance(lines, list):
        return lines
    return [result] if result else []


def deploy_sandbox_machine(name, image, env=None):
    """Fly Machine running the sandbox harness image (no secrets in env)."""
    app = _name(name, "app name").lower()[:40]
    safe_env = {}
    for k, v in (env or {}).items():
        if SECRET_KEY.search(str(k)):
            raise ValueError(f"refusing secret-shaped machine env key: {k}")
        safe_env[str(k)[:64]] = str(v)[:2000]
    _machines_api("POST", "/apps", {"app_name": app, "org_slug": ORG})
    machine = _machines_api("POST", f"/apps/{app}/machines", {
        "name": app, "region": os.environ.get("FLY_REGION", "iad"),
        "config": {
            "image": str(image)[:200],
            "init": {"cmd": ["/usr/local/bin/spriteops-harness", "run"]},
            "env": safe_env,
            "auto_destroy": True,
            "restart": {"policy": "no"},
        }})
    return {"app": app, "machine_id": machine.get("id")}


def delete_machine_app(app):
    app = _name(app, "app name").lower()[:40]
    try:
        machines = _machines_api("GET", f"/apps/{app}/machines")
        for m in machines if isinstance(machines, list) else []:
            _machines_api(
                "DELETE",
                f"/apps/{app}/machines/{urllib.parse.quote(str(m.get('id')))}"
                "?force=true")
    except FlyError:
        pass
    return _machines_api("DELETE", f"/apps/{app}")


def fork_sprite(name):
    """New Sprite forked from a fresh checkpoint of this one, so the
    built files and http service come with it. Budget/caps are
    checked by the builder before this is called."""
    made = action("checkpoint_create",
                  {"comment": f"SpriteOps build fork: {name}"})
    cid = None
    stack = [made]
    while stack and not cid:
        cur = stack.pop()
        if isinstance(cur, dict):
            if cur.get("id") and ("checkpoint" in str(cur.get("type", ""))
                                  or "comment" in cur or cid is None):
                cid = cur.get("id")
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    if not cid:
        raise FlyError(502, {"message": "checkpoint create returned no "
                                        "checkpoint id; fork not attempted"})
    params = {"name": _name(name, "sprite name"), "id": cid}
    result = action("checkpoint_fork", params)
    return {"sprite": name, "checkpoint_id": cid, "result": result}
