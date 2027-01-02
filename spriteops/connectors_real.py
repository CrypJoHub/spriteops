"""Real per-user connector connections.

API-key providers: the user pastes THEIR OWN key, we validate it live
against the provider's real identity/account endpoint, and only then
store it encrypted under their scope. A key that does not validate is
rejected and never stored — no fake "connected" state.

OAuth providers (GitHub, Box already; GitLab, Slack here) need an OAuth
app registered by the platform owner; credentials come from env
(<PROVIDER>_OAUTH_CLIENT_ID/SECRET). Without them the flow honestly
reports setup required instead of pretending.
"""
import json, os, urllib.error, urllib.parse, urllib.request

UA = {"User-Agent": "SpriteOps"}


def _bearer(k):
    return {"Authorization": f"Bearer {k}"}


# provider -> (method, url, headers_fn, account_json_path or None, ok_check)
# account path: dotted keys into the JSON response for a human label.
VALIDATORS = {
    "openai": ("GET", "https://api.openai.com/v1/models", _bearer, None),
    "anthropic": ("GET", "https://api.anthropic.com/v1/models",
                  lambda k: {"x-api-key": k, "anthropic-version": "2023-06-01"}, None),
    "gemini": ("GET", "https://generativelanguage.googleapis.com/v1beta/models",
               lambda k: {"x-goog-api-key": k}, None),
    "mistral": ("GET", "https://api.mistral.ai/v1/models", _bearer, None),
    "together_ai": ("GET", "https://api.together.xyz/v1/models", _bearer, None),
    "fireworks": ("GET", "https://api.fireworks.ai/inference/v1/models", _bearer, None),
    "moonshot_ai": ("GET", "https://api.moonshot.ai/v1/models", _bearer, None),
    "cerebras": ("GET", "https://api.cerebras.ai/v1/models", _bearer, None),
    "cohere": ("GET", "https://api.cohere.com/v1/models", _bearer, None),
    "deepinfra": ("GET", "https://api.deepinfra.com/v1/models", _bearer, None),
    "siliconflow": ("GET", "https://api.siliconflow.com/v1/models", _bearer, None),
    "novita_ai": ("GET", "https://api.novita.ai/v3/models", _bearer, None),
    "huggingface": ("GET", "https://huggingface.co/api/whoami-v2", _bearer, "name"),
    "replicate": ("GET", "https://api.replicate.com/v1/account", _bearer, "username"),
    "elevenlabs": ("GET", "https://api.elevenlabs.io/v1/user",
                   lambda k: {"xi-api-key": k}, "email"),
    "deepgram": ("GET", "https://api.deepgram.com/v1/projects",
                 lambda k: {"Authorization": f"Token {k}"}, None),
    "assemblyai": ("GET", "https://api.assemblyai.com/v2/account",
                   lambda k: {"authorization": k}, "email"),
    "resend": ("GET", "https://api.resend.com/domains", _bearer, None),
    "stripe": ("GET", "https://api.stripe.com/v1/balance", _bearer, None),
    "square": ("GET", "https://connect.squareup.com/v2/locations", _bearer, None),
    "vercel": ("GET", "https://api.vercel.com/v2/user", _bearer, "user.username"),
    "digitalocean": ("GET", "https://api.digitalocean.com/v2/account", _bearer, "account.email"),
    "cloudflare": ("GET", "https://api.cloudflare.com/client/v4/user/tokens/verify",
                   _bearer, "result.status"),
    "airtable": ("GET", "https://api.airtable.com/v0/meta/whoami", _bearer, "email"),
    "figma": ("GET", "https://api.figma.com/v1/me",
              lambda k: {"X-Figma-Token": k}, "email"),
    "asana": ("GET", "https://app.asana.com/api/1.0/users/me", _bearer, "data.email"),
    "calendly": ("GET", "https://api.calendly.com/users/me", _bearer, "resource.email"),
    "notion": ("GET", "https://api.notion.com/v1/users/me",
               lambda k: {"Authorization": f"Bearer {k}", "Notion-Version": "2022-06-28"},
               "bot.owner.user.name"),
    "discord": ("GET", "https://discord.com/api/v10/users/@me",
                lambda k: {"Authorization": k if " " in k else f"Bot {k}"}, "username"),
    "gitlab": ("GET", "https://gitlab.com/api/v4/user", _bearer, "username"),
    "slack": ("GET", "https://slack.com/api/auth.test", _bearer, "user"),
    "sentry": ("GET", "https://sentry.io/api/0/", _bearer, "user.email"),
    "supabase": ("GET", "https://api.supabase.com/v1/projects", _bearer, None),
    "neon": ("GET", "https://console.neon.tech/api/v2/projects", _bearer, None),
    "pinecone": ("GET", "https://api.pinecone.io/indexes",
                 lambda k: {"Api-Key": k, "X-Pinecone-API-Version": "2025-01"}, None),
    "browserbase": ("GET", "https://api.browserbase.com/v1/projects",
                    lambda k: {"X-BB-API-Key": k}, None),
    "apify": ("GET", "https://api.apify.com/v2/users/me", _bearer, "data.username"),
    "postmark": ("GET", "https://api.postmarkapp.com/server",
                 lambda k: {"X-Postmark-Server-Token": k, "Accept": "application/json"}, "Name"),
    "telnyx": ("GET", "https://api.telnyx.com/v2/balance", _bearer, None),
    "attio": ("GET", "https://api.attio.com/v2/self", _bearer, "workspace_name"),
    "incident_io": ("GET", "https://api.incident.io/v2/identity", _bearer, None),
    "buildkite": ("GET", "https://api.buildkite.com/v2/user", _bearer, "email"),
    "bitrise": ("GET", "https://api.bitrise.io/v0.1/me",
                lambda k: {"Authorization": k}, "data.username"),
    "crowdin": ("GET", "https://api.crowdin.com/api/v2/user", _bearer, "data.username"),
    "aiven": ("GET", "https://api.aiven.io/v1/me", _bearer, "user.email"),
    "heygen": ("GET", "https://api.heygen.com/v2/user/remaining_quota",
               lambda k: {"X-Api-Key": k}, None),
    "meshy": ("GET", "https://api.meshy.ai/openapi/v1/balance", _bearer, None),
    "revai": ("GET", "https://api.revai.com/speeches/v1/account", _bearer, "email"),
    "serpapi": ("GET", "https://serpapi.com/account.json", None, "account_email"),
    "linear": ("POST", "https://api.linear.app/graphql", _bearer, "data.viewer.email"),
    "fly": ("POST", "https://api.fly.io/graphql", _bearer, "data.viewer.email"),
}

_POST_BODIES = {
    "linear": {"query": "{ viewer { email name } }"},
    "fly": {"query": "{ viewer { email } }"},
}


def _dig(obj, path):
    cur = obj
    for part in (path or "").split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur if isinstance(cur, (str, int)) else None


def validate_api_key(provider, key):
    """Live-check a user's own key. Returns account label or raises."""
    spec = VALIDATORS.get(provider)
    if not spec:
        raise ValueError(f"No real validation endpoint wired for {provider} yet; "
                         "refusing to mark it connected unverified.")
    if not key or len(key) < 8 or len(key) > 2000:
        raise ValueError("That does not look like an API key.")
    method, url, headers_fn, account_path = spec
    if provider == "serpapi":
        url = url + "?" + urllib.parse.urlencode({"api_key": key})
        headers = {}
    else:
        headers = headers_fn(key)
    data = None
    if method == "POST":
        data = json.dumps(_POST_BODIES.get(provider, {})).encode()
        headers = {**headers, "Content-Type": "application/json"}
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={**UA, **headers})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:
        raise ValueError(f"{provider} rejected that key (HTTP {e.code}). "
                         "Check the key and try again.") from None
    except Exception as e:
        raise ValueError(f"Could not reach {provider} to verify the key: {e}") from None
    if provider == "slack" and not body.get("ok"):
        raise ValueError(f"Slack rejected that token ({body.get('error', 'not ok')}).")
    if provider == "cloudflare" and not body.get("success"):
        raise ValueError("Cloudflare rejected that token.")
    if provider in ("linear", "fly") and body.get("errors"):
        raise ValueError(f"{provider} rejected that key.")
    return _dig(body, account_path) or "verified key"


# --- OAuth providers beyond GitHub/Box (env-configured app credentials) ---
OAUTH = {
    "gitlab": {
        "authorize": "https://gitlab.com/oauth/authorize",
        "token": "https://gitlab.com/oauth/token",
        "me": "https://gitlab.com/api/v4/user",
        "scope": "read_user read_api",
        "account": "username",
    },
    "slack": {
        "authorize": "https://slack.com/oauth/v2/authorize",
        "token": "https://slack.com/api/oauth.v2.access",
        "me": "https://slack.com/api/auth.test",
        "scope": "users:read,channels:read",
        "account": "user",
    },
}


def oauth_configured(provider):
    p = provider.upper()
    return bool(os.environ.get(f"{p}_OAUTH_CLIENT_ID")
                and os.environ.get(f"{p}_OAUTH_CLIENT_SECRET"))


def oauth_authorize_url(provider, state, public_url):
    cfg = OAUTH[provider]
    q = urllib.parse.urlencode({
        "client_id": os.environ[f"{provider.upper()}_OAUTH_CLIENT_ID"],
        "redirect_uri": public_url + f"/auth/{provider}/callback",
        "response_type": "code", "scope": cfg["scope"], "state": state})
    return cfg["authorize"] + "?" + q


def oauth_exchange(provider, code, public_url):
    """Exchange code, verify identity live, return (account, token, refresh, expires)."""
    cfg = OAUTH[provider]
    data = urllib.parse.urlencode({
        "grant_type": "authorization_code", "code": code,
        "client_id": os.environ[f"{provider.upper()}_OAUTH_CLIENT_ID"],
        "client_secret": os.environ[f"{provider.upper()}_OAUTH_CLIENT_SECRET"],
        "redirect_uri": public_url + f"/auth/{provider}/callback"}).encode()
    req = urllib.request.Request(cfg["token"], data=data,
                                 headers={**UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        tok = json.load(r)
    access = tok.get("access_token")
    if provider == "slack" and not tok.get("ok"):
        raise ValueError(f"Slack OAuth failed: {tok.get('error', 'unknown')}")
    if not access:
        raise ValueError(f"{provider} OAuth returned no access token")
    req = urllib.request.Request(cfg["me"],
                                 headers={**UA, "Authorization": f"Bearer {access}"})
    with urllib.request.urlopen(req, timeout=20) as r:
        me = json.load(r)
    account = _dig(me, cfg["account"]) or provider
    return account, access, tok.get("refresh_token"), tok.get("expires_in")
