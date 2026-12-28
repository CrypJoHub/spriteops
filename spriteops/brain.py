"""SpriteOps LLM brain: general answers + tool use, $0 by default.

Provider order (first configured wins, env SPRITEOPS_BRAIN_PROVIDER overrides):
  1. Fly managed/BYOK OpenRouter connector via Sprites gateway (no key on disk)
  2. OPENROUTER_API_KEY  -> openrouter/free router (:free models, 50/day no card)
  3. GROQ_API_KEY        -> openai/gpt-oss-120b (free plan, 100/day, no card)
  4. GEMINI_API_KEY      -> gemini-3.5-flash-lite (free tier, no card)
  5. OLLAMA_HOST         -> local model, truly free, no key, no egress

Spend guardrail: SPRITEOPS_LLM_SPEND_CAP_USD defaults to 0. Only free models
are callable at cap 0. Paid models need owner to raise the cap explicitly;
usage cost returned by the provider is accumulated in meta and calls stop
at the cap. Managed OpenRouter usage bills to the Fly/Sprites bill, so it
is treated as paid unless the model is a :free model.
"""
import json, os, time, urllib.error, urllib.request

FREE_MODELS = {
    "pollinations": ["openai"],
    "llm7": ["default"],
    "openrouter": ["openrouter/free"],
    "groq": ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"],
    "gemini": ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemma-4-31b-it"],
    "ollama": ["llama3.1", "qwen2.5", "mistral"],
}
BASES = {
    "pollinations": "https://text.pollinations.ai/openai",
    "llm7": "https://api.llm7.io/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "groq": "https://api.groq.com/openai/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
}


def spend_cap():
    try:
        return max(0.0, float(os.environ.get("SPRITEOPS_LLM_SPEND_CAP_USD", "0")))
    except ValueError:
        return 0.0


def _is_free_model(provider, model):
    if provider == "ollama":
        return True
    if model.endswith(":free") or model == "openrouter/free":
        return True
    return model in FREE_MODELS.get(provider, [])


def discover():
    """Configured providers, no secret values. Gateway check is injected by core."""
    out = []
    if os.environ.get("OPENROUTER_CONNECTOR_URL"):
        out.append({"provider": "openrouter", "via": "fly-connector",
                    "base": os.environ["OPENROUTER_CONNECTOR_URL"].rstrip("/"),
                    "key": None})
    if os.environ.get("OPENROUTER_API_KEY"):
        out.append({"provider": "openrouter", "via": "api-key",
                    "base": BASES["openrouter"], "key": os.environ["OPENROUTER_API_KEY"]})
    if os.environ.get("GROQ_API_KEY"):
        out.append({"provider": "groq", "via": "api-key",
                    "base": BASES["groq"], "key": os.environ["GROQ_API_KEY"]})
    if os.environ.get("GEMINI_API_KEY"):
        out.append({"provider": "gemini", "via": "api-key",
                    "base": BASES["gemini"], "key": os.environ["GEMINI_API_KEY"]})
    if os.environ.get("OLLAMA_HOST"):
        out.append({"provider": "ollama", "via": "local",
                    "base": os.environ["OLLAMA_HOST"].rstrip("/") + "/v1", "key": None})
    # Keyless free fallback (no signup, no card, rate-limited per network).
    # Only used when nothing above is configured, or after they fail.
    # Questions/tool results go to that third-party endpoint; disable with
    # SPRITEOPS_KEYLESS_BRAIN=0.
    if os.environ.get("SPRITEOPS_KEYLESS_BRAIN", "1") != "0":
        out.append({"provider": "pollinations", "via": "keyless-free",
                    "base": BASES["pollinations"], "key": None})
        out.append({"provider": "llm7", "via": "keyless-free",
                    "base": BASES["llm7"], "key": None})
    pref = os.environ.get("SPRITEOPS_BRAIN_PROVIDER", "").lower()
    if pref:
        out.sort(key=lambda p: 0 if p["provider"] == pref else 1)
    return out


def status(gateway_openrouter=None):
    provs = discover()
    if gateway_openrouter and not any(p["via"] == "fly-connector" for p in provs):
        provs.insert(0, {"provider": "openrouter", "via": "fly-connector",
                         "base": gateway_openrouter.rstrip("/"), "key": None})
    return {
        "configured": bool(provs),
        "providers": [{"provider": p["provider"], "via": p["via"],
                       "model": os.environ.get("SPRITEOPS_BRAIN_MODEL")
                       or FREE_MODELS[p["provider"]][0]} for p in provs],
        "spend_cap_usd": spend_cap(),
        "free_only": spend_cap() <= 0,
        "note": ("No brain configured and keyless fallback disabled. Free options, "
                 "no card: OpenRouter :free (50 req/day), Groq free (100/day), "
                 "Gemini free tier, or local Ollama."
                 if not provs else "Brain configured; $0 cap = free models only. "
                 "Keyless-free fallback sends questions/tool results to Pollinations/"
                 "LLM7; disable with SPRITEOPS_KEYLESS_BRAIN=0."),
    }


class BrainError(RuntimeError):
    pass


def _post(url, payload, key=None, timeout=45):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "SpriteOps-Brain",
                 **({"Authorization": f"Bearer {key}"} if key else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:300]
        raise BrainError(f"LLM provider HTTP {e.code}: {body}")
    except Exception as e:
        raise BrainError(f"LLM provider unreachable: {e}")


def chat(messages, gateway_openrouter=None, tools=None, spend_used=0.0):
    """One chat completion. Returns {text, tool_calls, model, provider, cost}."""
    provs = discover()
    if gateway_openrouter and not any(p["via"] == "fly-connector" for p in provs):
        provs.insert(0, {"provider": "openrouter", "via": "fly-connector",
                         "base": gateway_openrouter.rstrip("/"), "key": None})
    if not provs:
        raise BrainError("no LLM brain configured (see brain status for free options)")
    cap = spend_cap()
    if cap > 0 and spend_used >= cap:
        raise BrainError(f"LLM spend cap reached (${spend_used:.4f} of ${cap:.2f}); "
                         "owner must raise SPRITEOPS_LLM_SPEND_CAP_USD")
    errors = []
    for p in provs:
        model = os.environ.get("SPRITEOPS_BRAIN_MODEL") or FREE_MODELS[p["provider"]][0]
        if cap <= 0 and not _is_free_model(p["provider"], model):
            errors.append(f"{p['provider']}: model {model} is paid and cap is $0")
            continue
        payload = {"model": model, "messages": messages, "temperature": 0.4,
                   "max_tokens": 1200}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        url = p["base"] if p["provider"] == "pollinations" else p["base"] + "/chat/completions"
        try:
            d = _post(url, payload, p["key"])
        except BrainError as e:
            errors.append(str(e)); continue
        msg = ((d.get("choices") or [{}])[0].get("message") or {})
        usage = d.get("usage") or {}
        return {"text": (msg.get("content") or "").strip(),
                "tool_calls": msg.get("tool_calls") or [],
                "model": d.get("model") or model, "provider": p["provider"],
                "via": p["via"], "cost": float(usage.get("cost") or 0)}
    raise BrainError("; ".join(errors) or "all LLM providers failed")


SYSTEM = """You are SpriteOps, a persistent personal agent living on a Fly.io Sprite.
Answer anything the user asks, general knowledge included, directly and concisely.
Use tools for live data (GitHub, connectors, Fly, watchlist, builds) instead of guessing.
Never invent live figures, balances, or statuses; if a tool fails, say so plainly.
Money rules: never spend, pay, top up credit, or add a card. Payment always needs the
owner's explicit approval outside you. Builds/deploys stay inside the prepaid caps the
tools report; if a cap blocks you, stop and explain. Destructive actions need typed
confirmation from the owner. Keep replies speakable: short paragraphs, no markdown tables
unless asked."""


def run(question, history, tool_specs, tool_runner, gateway_openrouter=None,
        spend_used=0.0, max_steps=6):
    """Tool loop. tool_runner(name, args) -> JSON-able result (may include actions)."""
    messages = [{"role": "system", "content": SYSTEM}]
    for h in (history or [])[-10:]:
        role = "assistant" if h.get("role") == "assistant" else "user"
        if h.get("text"):
            messages.append({"role": role, "content": str(h["text"])[:2000]})
    messages.append({"role": "user", "content": question})
    actions, used, cost, model = [], [], 0.0, None
    spent = spend_used
    for _ in range(max_steps):
        r = chat(messages, gateway_openrouter, tools=tool_specs, spend_used=spent)
        cost += r["cost"]; spent += r["cost"]; model = r["model"]
        if not r["tool_calls"]:
            return {"answer": r["text"] or "I don't have an answer for that yet.",
                    "actions": actions, "tools_used": used,
                    "model": model, "provider": r["provider"], "cost": cost}
        messages.append({"role": "assistant", "content": r["text"] or None,
                         "tool_calls": r["tool_calls"]})
        for tc in r["tool_calls"]:
            fn = tc.get("function") or {}
            name = fn.get("name", "")
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:
                args = {}
            used.append(name)
            try:
                result = tool_runner(name, args)
            except Exception as e:
                result = {"error": str(e)[:300]}
            if isinstance(result, dict) and result.get("actions"):
                actions += result.pop("actions")
            messages.append({"role": "tool", "tool_call_id": tc.get("id", name),
                             "content": json.dumps(result, default=str)[:6000]})
    return {"answer": "I ran several tool steps and need you to narrow that down.",
            "actions": actions, "tools_used": used, "model": model, "cost": cost}


def used_names(used):
    return used if isinstance(used, list) else []
