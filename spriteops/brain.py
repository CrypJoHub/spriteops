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
import json, os, threading, time, urllib.error, urllib.request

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
    def __init__(self, msg, status=None, retry_after=None):
        super().__init__(msg)
        self.status = status
        self.retry_after = retry_after


# Per-provider cooldown (monotonic deadline). Keyless Pollinations allows
# 1 reply / 45s per network, so a tool loop's second call would 402 if it
# went straight back there; remember that and fail over first instead.
_cooldowns = {}
# Keyless providers rate-limit per network, and every SpriteOps user
# shares this Sprite's egress IP. Serialize brain runs so concurrent
# users queue instead of stampeding the same free-tier limit.
_RUN_LOCK = threading.RLock()
# Minimum gap between successful calls, by provider (seconds).
_MIN_GAP = {"pollinations": 46}


def _cooldown_left(provider):
    return max(0.0, _cooldowns.get(provider, 0) - time.monotonic())


def _set_cooldown(provider, seconds):
    if seconds and seconds > 0:
        _cooldowns[provider] = max(_cooldowns.get(provider, 0),
                                   time.monotonic() + min(float(seconds), 3600))


def _norm_retry(v):
    """Seconds, or an epoch timestamp some providers return instead."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    if v > 1e11:  # epoch milliseconds
        v = v / 1000 - time.time()
    elif v > 1e9:  # epoch seconds
        v = v - time.time()
    return max(0.0, v)


def _fmt_wait(seconds):
    s = int(seconds) + 1
    if s < 90:
        return f"{s}s"
    if s < 5400:
        return f"about {round(s / 60)} min"
    return f"about {s / 3600:.1f}h"


def _parse_retry_after(headers, body):
    if headers and headers.get("Retry-After"):
        v = _norm_retry(headers["Retry-After"])
        if v is not None:
            return v
        try:  # HTTP-date form
            from email.utils import parsedate_to_datetime
            dt = parsedate_to_datetime(headers["Retry-After"])
            return max(0.0, dt.timestamp() - time.time())
        except Exception:
            pass
    try:
        d = json.loads(body)
        err = d.get("error") or {}
        for v in (err.get("retry_after"), d.get("retry_after")):
            if v is not None and _norm_retry(v) is not None:
                return _norm_retry(v)
        msg = str(err.get("message") or "")
    except Exception:
        msg = body or ""
    import re
    m = re.search(r"[Rr]etry (?:after|in) (\d+)\s*s", msg)
    return float(m.group(1)) if m else None


def _post(url, payload, key=None, timeout=20):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "SpriteOps-Brain",
                 **({"Authorization": f"Bearer {key}"} if key else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:600]
        retry = _parse_retry_after(e.headers, body)
        # Surface only the provider's short message, never raw JSON in chat.
        detail = ""
        try:
            detail = str((json.loads(body).get("error") or {}).get("message") or "")
        except Exception:
            pass
        if e.code in (402, 429):
            raise BrainError((detail or "free-tier rate limit reached")[:160],
                             status=e.code, retry_after=retry)
        raise BrainError(f"LLM provider HTTP {e.code}" + (f": {detail[:160]}" if detail else ""),
                         status=e.code, retry_after=retry)
    except Exception as e:
        raise BrainError(f"LLM provider unreachable: {e}")


def chat(messages, gateway_openrouter=None, tools=None, spend_used=0.0,
         deadline_seconds=150):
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
    # Rounds: try every provider not in cooldown; if all are rate-limited
    # and the shortest wait is bearable, wait it out and retry once instead
    # of dumping the provider's 402/429 on the user.
    try:
        max_wait = max(0.0, float(os.environ.get("SPRITEOPS_BRAIN_MAX_WAIT", "65")))
    except ValueError:
        max_wait = 65.0
    errors, waited = [], 0.0
    deadline = time.monotonic() + max(1.0, min(150.0, float(deadline_seconds or 150)))
    for _round in range(3):
        for p in provs:
            if _cooldown_left(p["provider"]) > 0:
                continue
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
            remaining = deadline - time.monotonic()
            if remaining < 1:
                break
            try:
                d = _post(url, payload, p["key"],
                          timeout=max(1.0, min(20.0, remaining)))
            except BrainError as e:
                errors.append(f"{p['provider']}: {e}")
                if e.status in (402, 429):
                    _set_cooldown(p["provider"],
                                  e.retry_after or _MIN_GAP.get(p["provider"], 60))
                continue
            try:
                if not isinstance(d, dict):
                    raise ValueError("response is not a JSON object")
                msg = ((d.get("choices") or [{}])[0].get("message") or {})
                content = msg.get("content") or ""
                if isinstance(content, list):  # content-parts shape
                    content = "".join(str(x.get("text") or "") for x in content
                                      if isinstance(x, dict))
                usage = d.get("usage") or {}
                try:
                    cost = float(usage.get("cost") or 0)
                except (TypeError, ValueError):
                    cost = 0.0
                result = {"text": str(content).strip(),
                          "tool_calls": msg.get("tool_calls") or [],
                          "model": d.get("model") or model, "provider": p["provider"],
                          "via": p["via"], "cost": cost}
            except Exception as e:  # malformed success: fail over, don't crash
                errors.append(f"{p['provider']}: malformed response ({e})")
                continue
            _set_cooldown(p["provider"], _MIN_GAP.get(p["provider"], 0))
            return result
        waits = [_cooldown_left(p["provider"]) for p in provs]
        waits = [w for w in waits if w > 0]
        if not waits:
            break
        shortest = min(waits)
        if waited + shortest > max_wait or time.monotonic() + shortest > deadline:
            raise BrainError(
                "free brain is rate-limited right now"
                f"; try again in {_fmt_wait(shortest)}",
                status=429, retry_after=shortest)
        time.sleep(shortest + 1)
        waited += shortest + 1
    waits = [w for w in (_cooldown_left(p["provider"]) for p in provs) if w > 0]
    if waits and any("rate" in e or "limit" in e or "quota" in e
                     for e in errors):
        raise BrainError("free brain is rate-limited right now"
                         f"; try again in {_fmt_wait(min(waits))}",
                         status=429, retry_after=min(waits))
    raise BrainError("; ".join(errors) or "all LLM providers failed")


SYSTEM = """You are SpriteOps, a persistent personal agent living on a Fly.io Sprite.
Answer anything the user asks, general knowledge included, directly and concisely.
Use tools for live data (GitHub, connectors, Fly, watchlist, builds) instead of guessing.
Never invent live figures, balances, or statuses; if a tool fails, say so plainly.
Money rules: never spend, pay, top up credit, or add a card. Payment always needs the
owner's explicit approval outside you. Builds/deploys stay inside the prepaid caps the
tools report; if a cap blocks you, stop and explain. Destructive actions need typed
confirmation from the owner. Keep replies speakable: short paragraphs, no markdown tables
unless asked.
Work rules: a draft/write request is done only when the actual draft text is in your
reply; never say you are working on it, never leave a task "live" or "building"
without a result, and never claim you saved/posted/submitted anything unless a tool
result proves it. Drafts are never published or submitted without explicit approval.
Report rules: never return a bare "zero/no changes". Distinguish sources:
GitHub commits/PRs/issues, live Sprite app deploys/checkpoints, local/public
staging, and watch scans (issue/PR snapshot only, not commits/deploys). Use
Africa/Lagos periods for today/yesterday/this week. If GitHub has no commits
but the live app changed, say GitHub is unsynced and sync is pending. Use the
repo_report tool for repo change/report questions.
Sandbox rules: count, TTL, budget cap, approval requirement and account
connection are per-workspace preferences, changeable and saved in the app
(Runs > Sandboxes); the clean harness template is platform-preconfigured,
never a user env/checkpoint setting. Sandboxes spawn inside caps (max 3),
TTL auto-stop/delete and per-run budget hard-stop. Never copy local
subscription sessions, cookies or tokens into a sandbox; scoped
short-lived OAuth/vault grant references only. If spawn is blocked (spend
approval, platform harness not ready, caps), report the exact blocker;
never claim a sandbox is running unless a tool result proves its resource
was created. Inside each sandbox a free-brain coding harness (Pollinations
then LLM7, keyless, rate-limited) generates a bounded validated patch from
secret-filtered repo context, applies it, runs allowlisted tests and returns
the real diff; brain failure is honest blocked, never a fake patch, and
verify-only fallback is labelled as such. Public or user-authorized
accessible repos only. Diffs merge only after review; never auto-merge,
push or open a PR.
Prefer answering directly over tool calls; use at most a few tool steps, and if a
tool or provider fails, finish with the best usable result or a clear error instead
of retrying in a loop. Apply learned memory for this user/workspace when present."""


def run(question, history, tool_specs, tool_runner, gateway_openrouter=None,
        spend_used=0.0, max_steps=3, memory_context=""):
    """Tool loop, serialized across users (shared free-tier egress).

    Queuing is bounded: if another Ask holds the brain too long, fail
    with an honest rate-limit message instead of hanging past the
    frontend timeout."""
    if not _RUN_LOCK.acquire(timeout=200):
        raise BrainError("free brain is busy with another question right "
                         "now; try again in a minute", status=429,
                         retry_after=60)
    try:
        return _run_locked(question, history, tool_specs, tool_runner,
                           gateway_openrouter, spend_used, max_steps,
                           memory_context)
    finally:
        _RUN_LOCK.release()


def _run_locked(question, history, tool_specs, tool_runner,
                gateway_openrouter=None, spend_used=0.0, max_steps=3,
                memory_context=""):
    messages = [{"role": "system", "content": SYSTEM + (("\n\n" + memory_context) if memory_context else "")}]
    deadline = time.monotonic() + 150
    for h in (history or [])[-10:]:
        role = "assistant" if h.get("role") == "assistant" else "user"
        if h.get("text"):
            messages.append({"role": role, "content": str(h["text"])[:2000]})
    messages.append({"role": "user", "content": question})
    actions, used, cost, model, provider = [], [], 0.0, None, None
    spent = spend_used
    tool_results = []
    def _tool_fallback(note):
        # A rate limit after tools already ran must not throw the work
        # away or leave Ask stuck: answer from the real tool results.
        bits = []
        for name, result in tool_results[-3:]:
            if isinstance(result, dict):
                text = (result.get("report") or result.get("answer")
                        or result.get("summary") or result.get("error"))
                if not text:
                    text = json.dumps(result, default=str)[:800]
            else:
                text = str(result)[:800]
            bits.append(f"{name}: {text}")
        return {"answer": ("\n".join(bits) + f"\n({note})").strip(),
                "actions": actions, "tools_used": used, "model": model,
                "provider": provider, "cost": cost}
    for _ in range(max_steps):
        remaining = deadline - time.monotonic()
        if remaining < 2:
            if tool_results:
                return _tool_fallback("free brain ran out of time; "
                                      "this is the live tool result")
            break
        try:
            r = chat(messages, gateway_openrouter, tools=tool_specs,
                     spend_used=spent, deadline_seconds=remaining)
        except BrainError as e:
            if tool_results:
                return _tool_fallback(f"free brain is rate-limited right "
                                      f"now ({e}); this is the live "
                                      "tool result, ask again in a minute "
                                      "for a polished summary")
            raise
        cost += r["cost"]; spent += r["cost"]; model = r["model"]
        provider = r["provider"]
        if not r["tool_calls"]:
            return {"answer": r["text"] or "I don't have an answer for that yet.",
                    "actions": actions, "tools_used": used,
                    "model": model, "provider": r["provider"], "cost": cost}
        messages.append({"role": "assistant", "content": r["text"] or "",
                         "tool_calls": r["tool_calls"]})
        for tc in r["tool_calls"]:
            fn = tc.get("function") or {}
            name = fn.get("name", "")
            raw_args = fn.get("arguments") or {}
            if isinstance(raw_args, dict):  # some providers return an object
                args = raw_args
            else:
                try:
                    args = json.loads(raw_args)
                    if not isinstance(args, dict):
                        args = {}
                except Exception:
                    args = {}
            used.append(name)
            try:
                result = tool_runner(name, args)
            except Exception as e:
                result = {"error": str(e)[:300]}
            if isinstance(result, dict) and result.get("actions"):
                actions += result.pop("actions")
            tool_results.append((name, result))
            messages.append({"role": "tool", "tool_call_id": tc.get("id", name),
                             "content": json.dumps(result, default=str)[:6000]})
    if tool_results:
        return _tool_fallback("tool steps done; ask me to narrow it down "
                              "for more")
    return {"answer": "I ran several tool steps and need you to narrow that down.",
            "actions": actions, "tools_used": used, "model": model,
            "provider": provider, "cost": cost}


def used_names(used):
    return used if isinstance(used, list) else []
