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
import json, os, re, time
from pathlib import Path

AGENT_PLAN = {"max_machines": 3, "max_sprites": 3, "max_volume_gb": 5,
              "credit_amounts": [5, 10, 25, 50, 100]}
# Rough Fly list prices for estimates only, labelled as estimates in output.
EST = {"sprite_hour": 0.02, "machine_hour": 0.01, "postgres_month": 4.0,
       "volume_gb_month": 0.15}


def budget_usd():
    try:
        return max(0.0, float(os.environ.get("SPRITEOPS_BUILD_BUDGET_USD", "0")))
    except ValueError:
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
    q = (request or "").lower()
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
    if usage.get("machines", 0) + plan["machines"] > AGENT_PLAN["max_machines"]:
        blocks.append(f"Agent Plan cap: max {AGENT_PLAN['max_machines']} Machines")
    if usage.get("sprites", 0) + plan["sprites"] > AGENT_PLAN["max_sprites"]:
        blocks.append(f"Agent Plan cap: max {AGENT_PLAN['max_sprites']} Sprites")
    if plan["volume_gb"] > AGENT_PLAN["max_volume_gb"]:
        blocks.append(f"Agent Plan cap: volumes up to {AGENT_PLAN['max_volume_gb']}GB")
    budget = budget_usd()
    if plan["est_cost_usd"] > budget:
        blocks.append(f"estimated ${plan['est_cost_usd']:.2f} over build budget "
                      f"${budget:.2f} (owner sets SPRITEOPS_BUILD_BUDGET_USD)")
    credit = usage.get("credit_usd")
    if credit is not None and plan["est_cost_usd"] > max(0.0, credit - 1.0):
        blocks.append("prepaid credit too low (keeping $1 reserve); top-up needs "
                      "owner payment approval")
    plan["blocked"] = blocks
    plan["needs_payment_approval"] = any("credit" in b or "budget" in b for b in blocks)
    return plan


def payment_approval(plan, org="crypjo-hub"):
    """Approval request only. Owner approves in Link; agent never pays."""
    need = max(plan.get("est_cost_usd", 0), 5)
    amount = next((a for a in AGENT_PLAN["credit_amounts"] if a >= need), 100)
    return {
        "kind": "mpp_credit_topup", "amount_usd": amount, "org": org,
        "reason": f"SpriteOps build '{plan['name']}': {plan['request'][:160]}",
        "owner_command": f"fly billing credits buy {amount} -o {org} --pay-with link",
        "how": "Owner runs/approves in the Link app (MPP 402 challenge). "
               "First purchase moves a no-card org to the Agent Plan; "
               "Machines/Sprites auto-stop before credit runs out.",
        "executed": False,
    }


def scaffold(root, plan, files=None):
    """Write build files under persistent disk. files: {relpath: content}."""
    dest = Path(root) / "builds" / plan["name"]
    dest.mkdir(parents=True, exist_ok=True)
    written = []
    for rel, content in (files or {}).items():
        rel = rel.lstrip("/")
        if ".." in rel.split("/"):
            continue
        p = dest / rel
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
