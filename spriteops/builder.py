"""Autonomous build/deploy inside prepaid caps. Payment is never executed here.

Caps (Agent Plan limits + owner settings):
  - max 3 Machines, 3 Sprites, 5GB volumes (Fly Agent Plan)
  - SPRITEOPS_BUILD_BUDGET_USD (default 0): estimated monthly cost ceiling
  - SPRITEOPS_BUILD_TTL_HOURS (default 24): auto-stop deadline per build
  - credit reserve: stop before credit runs out (Fly reserves $1 / 3h itself)

Flow: plan -> build files on persistent disk -> test -> deploy target
(existing Sprite service | new Sprite | Fly Machine | Managed Postgres)
-> activity feed -> auto-stop at TTL or low credit.
Any step needing money creates a payment-approval request instead:
owner approves in Link app via `fly billing credits buy <amt> -o <org>
--pay-with link` (MPP). This module never pays, never adds a card.
"""
import html, json, os, re, time
from pathlib import Path

AGENT_PLAN = {"max_machines": 3, "max_sprites": 3, "max_volume_gb": 5,
              "credit_amounts": [5, 10, 25, 50, 100]}
# Rough Fly list prices for estimates only, labelled as estimates in output.
# Conservative list-price estimate (2 vCPU / 4 GiB Sprite is
# ~$0.165/hr at Fly list rates); never under-estimate credit burn.
EST = {"sprite_hour": 0.17, "machine_hour": 0.05, "postgres_month": 4.0,
       "volume_gb_month": 0.15}


def operator_config():
    """Non-secret operator settings on the Sprite disk (harness sprite /
    checkpoint names, approved build budget). Env wins; the JSON file lets
    the operator configure the clean harness without re-registering the
    service (which would need every secret env value re-supplied)."""
    try:
        data = Path(os.environ.get("SPRITEOPS_DATA") or Path(__file__).resolve().parent.parent / "data")
        cfg = json.loads((data / "sandbox-operator.json").read_text())
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def budget_usd():
    raw = os.environ.get("SPRITEOPS_BUILD_BUDGET_USD")
    if raw is None:
        raw = operator_config().get("build_budget_usd", 0)
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 0.0


def ttl_hours():
    try:
        return min(720.0, max(1.0, float(os.environ.get("SPRITEOPS_BUILD_TTL_HOURS", "24"))))
    except ValueError:
        return 24.0


def slugify(name):
    s = re.sub(r"[^a-z0-9]+", "-", (name or "build").lower()).strip("-")
    return (s or "build")[:40]


def estimate(plan):
    hours = plan.get("ttl_hours", ttl_hours())
    cost = 0.0
    if plan.get("target") == "sprite":
        cost += EST["sprite_hour"] * hours * plan.get("sprites", 1)
    if plan.get("target") == "machine":
        cost += EST["machine_hour"] * hours * plan.get("machines", 1)
    if plan.get("database"):
        cost += EST["postgres_month"] * hours / 720
    cost += EST["volume_gb_month"] * plan.get("volume_gb", 0) * hours / 720
    return round(cost, 4)


def plan_build(request, usage=None):
    """Deterministic plan + cap check. usage: {machines, sprites, credit_usd}."""
    usage = usage or {}
    if not isinstance(request, str): request = ""
    q = request.lower()
    target = ("machine" if re.search(r"\bmachine\b", q)
              else "sprite" if re.search(r"\b(new|another|separate) sprite\b", q)
              else "existing-sprite")
    plan = {
        "name": slugify(re.sub(r"^(build|make|create|deploy)\s+(me\s+)?(a|an|the)?\s*",
                               "", q)[:60]),
        "request": request, "target": target,
        "database": bool(re.search(r"\b(postgres|database|db)\b", q)),
        "machines": 1 if target == "machine" else 0,
        "sprites": 1 if target == "sprite" else 0,
        "volume_gb": 1 if re.search(r"\b(volume|disk|storage)\b", q) else 0,
        "ttl_hours": ttl_hours(),
        "auto_stop_at": time.time() + ttl_hours() * 3600,
    }
    plan["est_cost_usd"] = estimate(plan)
    blocks = []
    # Unknown usage is never assumed to be zero: a new paid resource is
    # blocked until its current count can actually be read.
    if plan["machines"] and usage.get("machines") is None:
        blocks.append("Machine count unknown (set FLY_API_TOKEN on the Sprite "
                      "so the Machines API can be read); not assuming zero")
    elif (usage.get("machines") or 0) + plan["machines"] > AGENT_PLAN["max_machines"]:
        blocks.append(f"Agent Plan cap: max {AGENT_PLAN['max_machines']} Machines")
    if plan["sprites"] and usage.get("sprites") is None:
        blocks.append("Sprite count unknown (Sprites API token not readable); "
                      "not assuming zero")
    elif (usage.get("sprites") or 0) + plan["sprites"] > AGENT_PLAN["max_sprites"]:
        blocks.append(f"Agent Plan cap: max {AGENT_PLAN['max_sprites']} Sprites")
    if (usage.get("volume_gb") or 0) + plan["volume_gb"] > AGENT_PLAN["max_volume_gb"]:
        blocks.append(f"Agent Plan cap: volumes up to {AGENT_PLAN['max_volume_gb']}GB total")
    budget = budget_usd()
    if plan["est_cost_usd"] > budget:
        blocks.append(f"estimated ${plan['est_cost_usd']:.2f} over build budget "
                      f"${budget:.2f} (spend approval needed; budget is a workspace preference)")
    credit = usage.get("credit_usd")
    if credit is not None and plan["est_cost_usd"] > max(0.0, credit - 1.0):
        blocks.append("prepaid credit too low (keeping $1 reserve); top-up needs "
                      "owner payment approval")
    plan["blocked"] = blocks
    plan["needs_payment_approval"] = any("credit" in b or "budget" in b for b in blocks)
    return plan


def payment_approval(plan, org=None):
    """Approval request only. Owner approves in Link; agent never pays."""
    org = org or os.environ.get("FLY_ORG", "crypjo-hub")
    need = max(plan.get("est_cost_usd", 0), 5)
    amount = next((a for a in AGENT_PLAN["credit_amounts"] if a >= need), 100)
    return {
        "kind": "mpp_credit_topup", "amount_usd": amount, "org": org,
        "reason": f"SpriteOps build '{plan['name']}': {plan['request'][:160]}",
        "owner_command": f"fly billing credits buy {amount} -o {org} --pay-with link",
        "checkout_command": f"fly billing credits buy {max(amount, 25)} -o {org} "
                            "--pay-with checkout --no-wait",
        "how": "Owner approves each payment outside the agent: Link app "
               "(MPP, $5/$10/$25/$50/$100), Stripe Checkout page "
               "($25-$1,000), or USDC on Tempo after the first purchase. "
               "First purchase moves a no-card org to the Agent Plan; "
               "Machines/Sprites auto-stop before credit runs out, "
               "databases keep running.",
        "executed": False,
    }


def scaffold(root, plan, files=None):
    """Write build files under persistent disk. files: {relpath: content}."""
    dest = Path(root) / "builds" / plan["name"]
    dest.mkdir(parents=True, exist_ok=True)
    written = []
    for rel, content in (files if isinstance(files, dict) else {}).items():
        if not isinstance(rel, str): continue
        rel = rel.lstrip("/")
        if ".." in rel.split("/"):
            continue
        p = dest / rel
        if dest.resolve() not in p.resolve().parents:
            continue  # symlink/`..` escape out of the build dir
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(content)[:200000])
        written.append(rel)
    (dest / "spriteops-build.json").write_text(json.dumps(
        {**plan, "files": written, "created": time.time()}, indent=1))
    return {"dir": str(dest), "files": written}


def due_stops(builds, now=None):
    now = now or time.time()
    return [b for b in builds if b.get("auto_stop_at", 0) <= now
            and b.get("status") == "running"]


def site_html(request, plan):
    """Instant real page for a website build, no LLM round-trip.

    A build request must never stall on the free brain's rate limit:
    the deterministic path renders a complete, escaped single-page
    site from the request itself (sections named in the request are
    included), and the brain can refine it afterwards if asked.
    """
    req = str(request or "").strip()
    title = plan["name"].replace("-", " ").strip().title() or "Website"
    # "landing page for a bakery with menu and contact" -> "Bakery"
    m = re.search(r"\bfor (?:a |an |the )?([a-z0-9 ]{2,40}?)(?: with | and |$)",
                  req.lower())
    if m:
        title = m.group(1).strip().title()
    q = req.lower()
    sections = [("about", "About",
                 f"Welcome to {title}. This site was built and deployed "
                 "by SpriteOps on a Fly Sprite.")]
    if re.search(r"\b(menu|food|bakery|restaurant|cafe|coffee)\b", q):
        sections.append(("menu", "Menu",
                         "Fresh every day. Ask us about today's specials, "
                         "seasonal items and custom orders."))
    if re.search(r"\b(shop|store|product|sell|price|pricing)\b", q):
        sections.append(("shop", "Shop",
                         "Browse our products and pricing. "
                         "Contact us to place an order."))
    if re.search(r"\b(portfolio|work|project|gallery)\b", q):
        sections.append(("work", "Work",
                         "Selected work and recent projects."))
    if re.search(r"\b(service|booking|book|appointment)\b", q):
        sections.append(("services", "Services",
                         "What we offer, and how to book."))
    sections.append(("contact", "Contact",
                     "Get in touch — we reply as soon as we can."))
    nav = "".join(f'<a href="#{i}">{html.escape(t)}</a>'
                  for i, t, _ in sections)
    body = "".join(
        f'<section id="{i}"><h2>{html.escape(t)}</h2>'
        f"<p>{html.escape(text)}</p></section>"
        for i, t, text in sections)
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{html.escape(title)}</title><style>"
        "body{font-family:system-ui,sans-serif;margin:0;color:#111;background:#fff}"
        "header{padding:4rem 1.25rem 2rem;text-align:center}"
        "h1{font-size:clamp(2rem,6vw,3.5rem);margin:0 0 .5rem}"
        "nav{display:flex;gap:1.25rem;justify-content:center;flex-wrap:wrap;"
        "padding:1rem;border-block:1px solid #e5e5e5}"
        "nav a{color:#111;text-decoration:none;font-weight:600}"
        "main{max-width:44rem;margin:0 auto;padding:1rem 1.25rem 4rem}"
        "section{padding:2rem 0;border-bottom:1px solid #eee}"
        "footer{text-align:center;padding:2rem;color:#666;font-size:.9rem}"
        "</style></head><body>"
        f"<header><h1>{html.escape(title)}</h1>"
        f"<p>{html.escape(req[:160])}</p></header>"
        f"<nav>{nav}</nav><main>{body}</main>"
        "<footer>Built by SpriteOps on Fly Sprites</footer>"
        "</body></html>")
