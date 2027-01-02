"""Ephemeral subagent sandboxes for SpriteOps.

A coding task is planned into at most three parallel subagents. Each
subagent is assigned its own ephemeral Fly Sprite (forked from a
dedicated clean harness checkpoint, never from the parent Sprite, whose
services/config hold owner secrets) or, when configured, a Fly Machine
running the harness image. The harness runs inside the sandbox; the
parent only orchestrates, streams logs/results back, collects diffs for
review, and deletes the sandbox at TTL/budget hard-stop.

Coding harness: inside each sandbox the free brain (Pollinations ->
LLM7, keyless, rate-limited) generates a bounded JSON patch from
secret-filtered repo context; the harness validates paths/sizes/
secrets, applies it, runs allowlisted compile/tests, and streams the
real git diff back for merge review. Brain failure/rate-limit is an
honest blocked state, never a fake patch; deterministic verify-only
mode is labelled as such. Public or user-authorized accessible repos
only; no push/PR.

Preference model (mass users): default count, TTL, budget cap,
approval requirement and account connection are per-workspace
preferences, changeable in the app and saved per workspace. The clean
harness template is platform-preconfigured by the operator, never
something each user configures. Money guardrail: building this feature
is not spend approval. Actual spawn requires an approved workspace
budget covering the estimate, Agent Plan caps to allow it, and the
platform harness template to be ready. Otherwise the run lands in a real
``blocked`` state with the exact reason and next step. Nothing is
simulated as running, no payment is executed, and no local
subscription session/cookie/token is ever copied into a sandbox:
accounts are scoped, short-lived grant references only.
"""
import json, os, re, secrets, threading, time

from . import builder as _builder, core, flycontrol as _fly, memory as _memory

MAX_CONCURRENT = 3
TTL_CHOICES = (15, 30, 60)
BUDGET_CHOICES = (0.5, 1.0, 2.0)
# Credit guardrails (owner pays; Free plan includes $5/mo usage).
# Platform hard caps override every workspace preference/selection:
# 1 sandbox at a time, 30m max TTL, $0.50 max per run, $0.50/day
# and $2.00/month metered sandbox spend globally (leaving most of
# the $5 credit for the parent/harness/storage), $0.25/day per
# workspace so one normal user cannot burn the shared credit.
PLATFORM_MAX_COUNT = 1
PLATFORM_MAX_TTL_MINUTES = 30
PLATFORM_MAX_BUDGET_USD = 0.5
GLOBAL_DAILY_SANDBOX_CAP_USD = 0.5
GLOBAL_MONTHLY_SANDBOX_CAP_USD = 2.0
WORKSPACE_DAILY_SANDBOX_CAP_USD = 0.25
RATE_PER_HOUR = _builder.EST["sprite_hour"]
ACTIVE = ("spawning", "running", "paused", "tests")
TERMINAL = ("done", "failed", "blocked", "rejected", "deleted", "expired",
            "awaiting_merge_review", "merge_approved")
# Main Runs section: only work still needing attention. Finished runs
# collapse into History so deleted cards never litter the page.
MAIN_STATUSES = ("planned", "pending_approval", "running", "queued",
                 "blocked", "failed", "awaiting_merge_review")
# Fly billing/capacity can block a spawn after approval (trial used
# up -> 402 billing_blocked, or the single usable sandbox slot busy).
# That is not a failed run: the approved run queues and auto-spawns
# when billing/slot clears. Nothing is charged while queued.
BILLING_QUEUED = ("queued: Fly billing is blocked (trial/credit used "
                  "up, payment method required by the platform owner). "
                  "This approved run auto-spawns when billing clears; "
                  "nothing was charged and no sandbox was created.")
_TRANSIENT_PREFIXES = ("Agent Plan cap:", "sandbox cap:",
                       "credit guardrail:",
                       "current Sprite count is unknown",
                       "current Machine count is unknown",
                       "prepaid credit too low", "queued:")
_BILLING_RE = re.compile(
    r"billing_blocked|payment_method_required|payment method required|"
    r"trial (?:has been |is )?used up|trial_ended|add a credit card|"
    r"\b402\b.*(?:fly|sprite|billing|payment)", re.I)
HISTORY_STATUSES = ("deleted", "rejected", "expired", "merge_approved",
                    "done", "completed")
_REPO = re.compile(r"^[\w.-]+/[\w.-]+$")
_SECRET = re.compile(
    r"(password|passwd|secret|token|api[_ -]?key|private key|seed phrase|"
    r"mnemonic|otp|verification code|bearer\s|cookie|session)", re.I)
_SECRET_VALUE = re.compile(
    r"\bfm2_[A-Za-z0-9_\-]{8,}|\bBearer\s+[A-Za-z0-9_\-\.]{12,}"
    r"|\b(?:sk|ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_\-]{8,}")
_RANK = {"viewer": 0, "member": 1, "admin": 2, "owner": 3}
_lock = threading.RLock()
_transport_override = None
# In-flight/pending resource deletions, keyed by resource name.
# Sprite deletion is asynchronous: the API can accept the delete
# while the Sprite still counts against the Agent Plan cap for
# seconds. Tracking must survive until the name is verifiably gone,
# or the next spawn intermittently cap-blocks on an orphan.
_deleting = {}
_delete_attempt_ts = {}
DELETE_VERIFY_SECONDS = 15
CAP_SETTLE_SECONDS = 30
_drain_state = {"ts": 0.0, "active": False, "approving": 0}


def redact(text):
    return _SECRET_VALUE.sub("[redacted token]", str(text or ""))[:4000]


def _is_billing_blocked(text):
    return bool(_BILLING_RE.search(str(text or "")))


def _all_transient(blockers):
    """Blockers that clear on their own (slot frees / billing fixed)
    queue the approved run; budget-approval/harness blockers do not."""
    return bool(blockers) and all(
        str(b).startswith(_TRANSIENT_PREFIXES) or _is_billing_blocked(b)
        for b in blockers)


def _clean_task(task):
    task = re.sub(r"\s+", " ", str(task or "")).strip()
    if not task:
        raise ValueError("Describe the coding task for the subagents.")
    if _SECRET.search(task) and re.search(
            r"\b(use|copy|paste|share|send|put)\b.*\b(my|the)\b", task, re.I):
        raise ValueError(
            "Refusing: local subscription sessions, cookies and tokens are "
            "never copied into a sandbox. Connect the account through "
            "secure OAuth/vault instead; the sandbox gets a scoped, "
            "short-lived grant reference only.")
    return task[:1000]


def _db():
    c = core.db()
    c.execute("PRAGMA busy_timeout=10000")
    c.executescript("""
    CREATE TABLE IF NOT EXISTS sandbox_runs(
      id TEXT PRIMARY KEY, scope TEXT, workspace_id TEXT,
      requested_by TEXT, task TEXT, repo TEXT, status TEXT,
      count INTEGER, ttl_minutes INTEGER, budget_usd REAL,
      est_cost_usd REAL, spent_usd REAL, blockers TEXT,
      approved_by TEXT, created REAL, updated REAL, expires_at REAL,
      started_at REAL, finished_at REAL);
    CREATE TABLE IF NOT EXISTS sandbox_agents(
      id TEXT PRIMARY KEY, run_id TEXT, idx INTEGER, name TEXT,
      task TEXT, branch TEXT, status TEXT, resource_kind TEXT,
      resource_name TEXT, checkpoint_id TEXT, account_state TEXT,
      grant_ref TEXT, grant_expires REAL, spent_usd REAL,
      diff TEXT, artifacts TEXT, error TEXT, attempts INTEGER,
      created REAL, updated REAL);
    CREATE TABLE IF NOT EXISTS sandbox_logs(
      id INTEGER PRIMARY KEY, run_id TEXT, agent_id TEXT, ts REAL,
      line TEXT);
    CREATE TABLE IF NOT EXISTS sandbox_audit(
      id INTEGER PRIMARY KEY, run_id TEXT, scope TEXT, actor TEXT,
      action TEXT, detail TEXT, ts REAL);
    CREATE TABLE IF NOT EXISTS sandbox_preferences(
      scope TEXT PRIMARY KEY, count INTEGER, ttl_minutes INTEGER,
      budget_usd REAL, require_approval INTEGER, updated REAL,
      updated_by TEXT);""")
    cols = [r[1] for r in c.execute(
        "PRAGMA table_info(sandbox_runs)").fetchall()]
    if "archived" not in cols:
        c.execute("ALTER TABLE sandbox_runs ADD COLUMN archived "
                  "INTEGER DEFAULT 0")
        c.commit()
    return c


def _audit(c, run_id, scope, actor, action, detail=""):
    c.execute("INSERT INTO sandbox_audit(run_id,scope,actor,action,detail,ts)"
              " VALUES(?,?,?,?,?,?)",
              (run_id, scope, str(actor or "")[:120], action,
               redact(detail)[:300], time.time()))


def _record(actor, run, action, detail="", status="done"):
    """Audit + activity for a sandbox lifecycle event.

    Member events land in that workspace's activity feed only; owner
    events land in the owner feed. Without this, plan/delete/reject
    left no activity row and finished runs looked like they vanished.
    """
    try:
        c = _db()
        _audit(c, run["id"], run.get("scope"),
               (actor or {}).get("actor_id"), action, detail)
        c.commit(); c.close()
    except Exception:
        pass
    # Member activity unions sandbox_audit (core._workspace_activity),
    # so the audit row above is their feed entry — no second row.
    if (actor or {}).get("role") == "owner":
        text = " · ".join(x for x in (run.get("repo"), detail) if x)
        core.log_activity(f"sandbox {action}", f"{run['id']}: {text}",
                          status)


def _queue_actor(run):
    """System actor for queue drain/records, scoped to the run's own
    workspace so member activity stays in that workspace's feed."""
    owner = str(run.get("scope") or "").startswith("owner")
    return {"role": "owner" if owner else "member",
            "scope": run.get("scope"),
            "workspace_id": run.get("workspace_id"),
            "workspace_role": "owner",
            "actor_id": run.get("requested_by") or "spriteops-queue",
            "github_login": run.get("requested_by") or "",
            "github_connected": False}


def _log(run_id, agent_id, line):
    line = redact(line).strip()
    if not line:
        return
    c = _db()
    c.execute("INSERT INTO sandbox_logs(run_id,agent_id,ts,line) VALUES(?,?,?,?)",
              (run_id, agent_id, time.time(), line[:1000]))
    c.execute("DELETE FROM sandbox_logs WHERE run_id=? AND id NOT IN"
              " (SELECT id FROM sandbox_logs WHERE run_id=? ORDER BY id DESC"
              "  LIMIT 600)", (run_id, run_id))
    c.commit(); c.close()


# --- actor context -------------------------------------------------------
# actor: {role: anonymous|member|owner (global), workspace_id,
#         workspace_role, scope, actor_id, email, github_login,
#         github_connected}
def _ws_role(actor):
    if actor.get("role") == "owner":
        return "owner"
    return actor.get("workspace_role") or (
        "member" if actor.get("role") == "member" else None)


def _can_approve(actor):
    return _RANK.get(_ws_role(actor), -1) >= _RANK["admin"]


DEFAULT_PREFERENCES = {"count": 1, "ttl_minutes": 15, "budget_usd": 0.5,
                       "require_approval": True}


def _pref_scope(actor):
    return actor.get("workspace_id") or actor.get("scope")


def get_preferences(actor):
    """Saved per-workspace sandbox defaults (in-app preferences)."""
    prefs = dict(DEFAULT_PREFERENCES)
    scope = _pref_scope(actor or {})
    saved = False
    if scope:
        c = _db()
        row = c.execute("SELECT * FROM sandbox_preferences WHERE scope=?",
                        (scope,)).fetchone()
        c.close()
        if row:
            saved = True
            prefs.update(count=row["count"],
                         ttl_minutes=row["ttl_minutes"],
                         budget_usd=row["budget_usd"],
                         require_approval=bool(row["require_approval"]))
    prefs["count"] = min(prefs["count"], PLATFORM_MAX_COUNT)
    prefs["ttl_minutes"] = min(prefs["ttl_minutes"],
                                PLATFORM_MAX_TTL_MINUTES)
    prefs["budget_usd"] = min(prefs["budget_usd"],
                               PLATFORM_MAX_BUDGET_USD)
    prefs["editable"] = _can_approve(actor or {})
    prefs["account_state"] = _account_state(actor or {})
    prefs["saved"] = saved
    return prefs


def save_preferences(actor, count=None, ttl_minutes=None, budget_usd=None,
                     require_approval=None):
    if actor.get("role") == "anonymous" or not _pref_scope(actor):
        raise PermissionError(
            "Sign in to save sandbox preferences for your workspace.")
    if not _can_approve(actor):
        raise PermissionError(
            "Changing workspace sandbox preferences needs admin/owner; "
            "members can still pick count/TTL/budget per run.")
    cur = get_preferences(actor)
    count = cur["count"] if count is None else int(count)
    ttl_minutes = cur["ttl_minutes"] if ttl_minutes is None \
        else int(ttl_minutes)
    budget_usd = cur["budget_usd"] if budget_usd is None \
        else float(budget_usd)
    require_approval = cur["require_approval"] \
        if require_approval is None else bool(require_approval)
    if count not in (1, 2, 3):
        raise ValueError("Default sandboxes must be 1, 2 or 3.")
    if ttl_minutes not in TTL_CHOICES:
        raise ValueError("Default TTL must be 15, 30 or 60 minutes.")
    if budget_usd not in BUDGET_CHOICES:
        raise ValueError("Default budget cap must be $0.50, $1.00 or $2.00.")
    count = min(count, PLATFORM_MAX_COUNT)
    ttl_minutes = min(ttl_minutes, PLATFORM_MAX_TTL_MINUTES)
    budget_usd = min(budget_usd, PLATFORM_MAX_BUDGET_USD)
    c = _db()
    c.execute("INSERT OR REPLACE INTO sandbox_preferences VALUES"
              "(?,?,?,?,?,?,?)",
              (_pref_scope(actor), count, ttl_minutes, budget_usd,
               int(require_approval), time.time(),
               str(actor.get("actor_id") or actor.get("email") or "")[:120]))
    c.commit(); c.close()
    core.log_activity("sandbox-preferences",
                      f"defaults {count} sandboxes, TTL {ttl_minutes}m, "
                      f"cap ${budget_usd:.2f}, approval "
                      f"{'required' if require_approval else 'not required'}",
                      "done")
    return payload(actor)


def _visible(actor, run):
    if actor.get("role") == "owner":
        return True
    if not actor.get("scope"):
        return False
    # Per-user: own runs only. Workspace admins/owners see workspace runs.
    if actor.get("workspace_id") and run.get("workspace_id") == actor["workspace_id"] and _can_approve(actor):
        return True
    mine = {str(actor.get("actor_id") or ""), str(actor.get("email") or ""),
            str(actor.get("github_login") or "")} - {""}
    if run.get("requested_by") and str(run["requested_by"]) in mine:
        return run.get("scope") == actor.get("scope") or run.get("workspace_id") == actor.get("workspace_id")
    # GitHub-only scope is already per-user (gh:<login>).
    return str(actor.get("scope") or "").startswith("gh:") and run.get("scope") == actor.get("scope")


def _get_run(actor, run_id, write=False):
    c = _db()
    row = c.execute("SELECT * FROM sandbox_runs WHERE id=?",
                    (str(run_id or ""),)).fetchone()
    c.close()
    if not row:
        raise ValueError("Sandbox run not found.")
    run = dict(row)
    if not _visible(actor, run):
        raise PermissionError("That sandbox run is not in your workspace.")
    if write and _RANK.get(_ws_role(actor), -1) < _RANK["member"]:
        raise PermissionError(
            "Viewers can request sandboxes and read results; controlling "
            "them needs member role or above.")
    return run


# --- planning ------------------------------------------------------------
def split_task(task, count):
    """Deterministic split into parallel subagent assignments."""
    task = _clean_task(task)
    parts = [p.strip(" .") for p in re.split(r";|\n|,\s+(?=[a-z])", task)
             if len(p.strip()) > 8]
    # "fix X, tighten Y, document Z" style lists split cleanly above;
    # otherwise derive implement/test/review slices of the one task.
    if len(parts) >= 2:
        chosen = parts[:count]
        while len(chosen) < count:
            chosen.append(f"Review and test: {task}")
    else:
        roles = [f"Implement: {task}",
                 f"Write/run tests for: {task}",
                 f"Review diff and document: {task}"]
        chosen = roles[:count]
    out = []
    for i, part in enumerate(chosen):
        low = part.lower()
        # Label must describe this sandbox's actual assignment, never a
        # fixed API/UI/Docs rotation unrelated to the task.
        label = ("Implement" if low.startswith("implement:")
                 else "Tests" if low.startswith(("write/run tests",
                                                 "review and test"))
                 else "Review" if low.startswith("review diff")
                 else "Docs" if re.search(r"\b(doc|readme|document)", low)
                 else "UI polish" if re.search(
                     r"\b(ui|mobile|nav|css|design|spacing|page)", low)
                 else "Tests" if re.search(r"\b(test|repro|verify)", low)
                 else "API fix" if re.search(r"\b(api|endpoint|backend)", low)
                 else "Task")
        slug = _builder.slugify(part)[:28] or f"task-{i+1}"
        out.append({"name": f"Sandbox {'ABC'[i]} · {label}",
                    "task": part[:300], "branch": f"sbx/{slug}"})
    return out


def estimate(count, ttl_minutes):
    return round(RATE_PER_HOUR * count * ttl_minutes / 60.0, 4)


def harness_config():
    op = _builder.operator_config()
    return {
        "transport": os.environ.get("SPRITEOPS_SANDBOX_TRANSPORT",
                                    "sprite-fork"),
        "harness_sprite": os.environ.get("SPRITEOPS_SANDBOX_HARNESS_SPRITE")
        or str(op.get("harness_sprite") or ""),
        "harness_checkpoint": os.environ.get(
            "SPRITEOPS_SANDBOX_HARNESS_CHECKPOINT")
        or str(op.get("harness_checkpoint") or ""),
        "machine_image": os.environ.get("SPRITEOPS_SANDBOX_MACHINE_IMAGE",
                                        ""),
        "fly_token_configured": _fly.configured(),
        "fly_api_token_configured": bool(_fly.fly_api_token()),
        "build_budget_usd": _builder.budget_usd(),
    }


def _active_sandbox_count(exclude_run_id=None):
    """Sandboxes currently occupying a concurrent slot, across all runs.

    MAX_CONCURRENT is a global concurrency cap, not just a per-plan
    count clamp: two approved plans must not spawn past it, and the
    DB count is immediate where the Fly usage count is cached.
    """
    c = _db()
    row = c.execute(
        "SELECT COUNT(*) FROM sandbox_agents WHERE status IN"
        " ('spawning','running','paused','tests')"
        " AND (? IS NULL OR run_id<>?)",
        (exclude_run_id, exclude_run_id)).fetchone()
    c.close()
    return int(row[0]) if row else 0


def _period_sandbox_spend(since, workspace_id=None, scope=None,
                          exclude_run_id=None):
    """Metered spend since `since`, reserving estimates for
    running/queued runs so queued work cannot overspend on drain."""
    c = _db()
    rows = [dict(r) for r in c.execute(
        "SELECT * FROM sandbox_runs WHERE COALESCE(started_at,created)>=?"
        " AND status NOT IN ('planned','pending_approval','rejected',"
        "'deleted')", (since,)).fetchall()]
    c.close()
    total = 0.0
    for r in rows:
        if exclude_run_id and r["id"] == exclude_run_id:
            continue
        if workspace_id is not None and r.get("workspace_id") != workspace_id:
            continue
        if scope is not None and r.get("scope") != scope:
            continue
        spent = float(r.get("spent_usd") or 0)
        if r["status"] in ("running", "queued", "spawning"):
            spent = max(spent, float(r.get("est_cost_usd") or 0))
        total += spent
    return round(total, 4)


def blockers_for(count, ttl_minutes, budget_usd, usage=None,
                 exclude_run_id=None, wait=False, actor=None):
    """Exact reasons an actual paid spawn cannot proceed right now."""
    cfg = harness_config()
    est = estimate(count, ttl_minutes)
    out = []
    if count > PLATFORM_MAX_COUNT:
        out.append(f"credit guardrail: max {PLATFORM_MAX_COUNT} sandbox "
                   "at a time while on shared free credit; choose 1")
    if ttl_minutes > PLATFORM_MAX_TTL_MINUTES:
        out.append(f"credit guardrail: max TTL "
                   f"{PLATFORM_MAX_TTL_MINUTES}m while on shared free "
                   "credit")
    if budget_usd > PLATFORM_MAX_BUDGET_USD:
        out.append(f"credit guardrail: max budget cap "
                   f"${PLATFORM_MAX_BUDGET_USD:.2f} per run while on "
                   "shared free credit")
    _now = time.time()
    _day = _now - (_now % 86400)
    _month = _day - (time.gmtime(_now).tm_mday - 1) * 86400
    _daily = _period_sandbox_spend(_day, exclude_run_id=exclude_run_id)
    if _daily + est > GLOBAL_DAILY_SANDBOX_CAP_USD:
        out.append(f"credit guardrail: daily sandbox cap "
                   f"${GLOBAL_DAILY_SANDBOX_CAP_USD:.2f} reached "
                   f"(${_daily:.4f} metered today); queued until "
                   "tomorrow UTC, nothing charged")
    _monthly = _period_sandbox_spend(_month,
                                     exclude_run_id=exclude_run_id)
    if _monthly + est > GLOBAL_MONTHLY_SANDBOX_CAP_USD:
        out.append(f"credit guardrail: monthly sandbox cap "
                   f"${GLOBAL_MONTHLY_SANDBOX_CAP_USD:.2f} reached "
                   f"(${_monthly:.4f} metered this month) to protect "
                   "the $5 free credit; nothing charged")
    if actor and (actor.get("workspace_id") or actor.get("scope")):
        _ws = _period_sandbox_spend(
            _day, workspace_id=actor.get("workspace_id"),
            scope=None if actor.get("workspace_id") else actor.get("scope"),
            exclude_run_id=exclude_run_id)
        if _ws + est > WORKSPACE_DAILY_SANDBOX_CAP_USD:
            out.append(f"credit guardrail: workspace daily sandbox cap "
                       f"${WORKSPACE_DAILY_SANDBOX_CAP_USD:.2f} reached "
                       f"(${_ws:.4f} metered today); queued until "
                       "tomorrow UTC, nothing charged")
    if est > budget_usd:
        out.append(f"estimate ${est:.2f} exceeds this run's budget cap "
                   f"${budget_usd:.2f}")
    if _builder.budget_usd() < est:
        out.append(
            f"spend approval needed: approved workspace/platform budget "
            f"is ${_builder.budget_usd():.2f}, estimate is ${est:.2f}. "
            "Budget cap, TTL and count are workspace preferences you can "
            "change in the app; actually spending still needs explicit "
            "approval and prepaid credit covering it (keeping the $1 "
            "reserve). Nothing was charged.")
    if cfg["transport"] == "machine":
        if not cfg["fly_api_token_configured"] or not cfg["machine_image"]:
            out.append("platform harness template is not ready yet "
                       "(operator setup, not a user setting); sandboxes "
                       "cannot spawn until the platform enables it")
    else:
        if not cfg["fly_token_configured"] or not cfg["harness_sprite"] \
                or not cfg["harness_checkpoint"]:
            out.append(
                "platform harness template is not ready yet (operator "
                "setup, not a user setting): sandboxes fork a clean "
                "platform harness, never the parent SpriteOps Sprite, "
                "because a fork copies its services/config and could "
                "carry owner secrets.")
    active = _active_sandbox_count(exclude_run_id)
    if active + count > MAX_CONCURRENT:
        out.append(f"sandbox cap: {active} sandbox(es) already active, "
                   f"spawning {count} would exceed max "
                   f"{MAX_CONCURRENT} concurrent sandboxes")
    usage = ({**usage, "_explicit": True} if usage is not None
             else _safe_usage())
    # Plan cap is transport-specific: Machine sandboxes count against
    # max Machines, Sprite forks against max Sprites (which includes
    # the parent + harness Sprites, so it can bind below the
    # concurrency cap). Unknown counts block, never assumed zero.
    if cfg["transport"] == "machine":
        machines = usage.get("machines")
        if machines is None:
            out.append("current Machine count is unknown (Machines API "
                       "not readable); not assuming zero against the "
                       "Agent Plan Machine cap")
        elif machines + count > _builder.AGENT_PLAN["max_machines"]:
            out.append(f"Agent Plan cap: {machines} Machines exist, "
                       f"spawning {count} would exceed max "
                       f"{_builder.AGENT_PLAN['max_machines']}")
    else:
        sprites = usage.get("sprites")
        if sprites is not None and usage.get("_explicit") is not True \
                and sprites + count > _builder.AGENT_PLAN["max_sprites"]:
            # A finished/orphaned sandbox must not block the next spawn:
            # reap terminal resources, force an orphan sweep (bypassing
            # the 60s throttle), drop the cached usage count and recount
            # before declaring the cap hit.
            # Deletion settles asynchronously. On the approve/retry
            # path (wait=True) keep sweeping + recounting until the
            # orphan actually leaves the count, instead of failing
            # the spawn on a Sprite that is already being deleted.
            # Read paths (capability/payload) never wait.
            deadline = time.time() + (CAP_SETTLE_SECONDS if wait else 0)
            while True:
                try:
                    reap_due()
                except Exception:
                    pass
                try:
                    _sweep_orphans(force=wait)
                    _fly.invalidate_usage_cache()
                except Exception:
                    pass
                sprites = _safe_usage().get("sprites")
                if sprites is None or sprites + count <= \
                        _builder.AGENT_PLAN["max_sprites"]:
                    break
                if time.time() >= deadline:
                    break
                time.sleep(2.5)
        if sprites is None:
            out.append("current Sprite count is unknown (Sprites API not "
                       "readable); not assuming zero against the "
                       f"{MAX_CONCURRENT}-sandbox cap")
        elif sprites + count > _builder.AGENT_PLAN["max_sprites"]:
            out.append(f"Agent Plan cap: {sprites} Sprites exist, spawning "
                       f"{count} would exceed max "
                       f"{_builder.AGENT_PLAN['max_sprites']}")
    credit = usage.get("credit_usd")
    if credit is not None and est > max(0.0, credit - 1.0):
        out.append("prepaid credit too low (keeping $1 reserve); top-up "
                   "needs owner payment approval outside the agent")
    return out


def _safe_usage():
    try:
        counts = _fly.usage_counts()
    except Exception:
        counts = {"sprites": None, "machines": None}
    credit = None
    try:
        if os.environ.get("SPRITEOPS_CREDIT_USD"):
            credit = float(os.environ["SPRITEOPS_CREDIT_USD"])
    except ValueError:
        credit = None
    return {**counts, "credit_usd": credit}


def capability(actor=None):
    cfg = harness_config()
    blockers = blockers_for(1, 15, 0.5)
    # False-positive guard: while a sandbox is actually running it IS
    # the third Sprite (parent + harness + sandbox), so the raw cap
    # check reports "3 Sprites exist, spawning 1 would exceed max 3".
    # Rendered as "Spawn blocked" that reads as the running sandbox
    # itself being cap-blocked (it spawned fine) and users delete
    # healthy runs. Cap blockers caused by an active sandbox are a
    # slot-busy note for the NEXT plan (which queues), never a
    # spawn_blocker. With no active sandbox, a cap blocker is real
    # (orphan/tombstone) and stays a blocker.
    active = _active_sandbox_count()
    slot_note = ""
    if active:
        cap_blockers = [b for b in blockers
                        if str(b).startswith(("Agent Plan cap:",
                                              "sandbox cap:"))]
        if cap_blockers:
            blockers = [b for b in blockers if b not in cap_blockers]
            slot_note = (
                f"{active} sandbox running now — it holds the single "
                "slot (parent + harness + sandbox = 3 Sprites, the "
                "plan cap). That is expected, not a block on the "
                "running sandbox; a new approved plan queues and "
                "auto-spawns when it finishes.")
    return {
        # Capability must advertise only what the credit guardrails
        # will actually allow; offering 2-3 sandboxes / 60m / $2 and
        # silently clamping to 1 / 30m / $0.50 reads as broken.
        "max_concurrent": min(MAX_CONCURRENT, PLATFORM_MAX_COUNT),
        "count_choices": [n for n in (1, 2, 3)
                          if n <= PLATFORM_MAX_COUNT],
        "ttl_choices": [n for n in TTL_CHOICES
                        if n <= PLATFORM_MAX_TTL_MINUTES],
        "budget_choices": [n for n in BUDGET_CHOICES
                           if n <= PLATFORM_MAX_BUDGET_USD],
        "rate_per_sandbox_hour_usd": RATE_PER_HOUR,
        "transport": cfg["transport"],
        "harness_configured": bool(cfg["harness_sprite"]
                                   and cfg["harness_checkpoint"])
        or bool(cfg["machine_image"]),
        "build_budget_usd": cfg["build_budget_usd"],
        "credit_guardrails": {
            "max_count": PLATFORM_MAX_COUNT,
            "max_ttl_minutes": PLATFORM_MAX_TTL_MINUTES,
            "max_budget_usd": PLATFORM_MAX_BUDGET_USD,
            "global_daily_cap_usd": GLOBAL_DAILY_SANDBOX_CAP_USD,
            "global_monthly_cap_usd": GLOBAL_MONTHLY_SANDBOX_CAP_USD,
            "workspace_daily_cap_usd": WORKSPACE_DAILY_SANDBOX_CAP_USD},
        "spawn_blockers": blockers,
        "slot_note": slot_note,
        "active_sandboxes": active,
        "coding_harness": ("Free-brain coding harness inside each "
                           "sandbox: task + bounded repo context -> "
                           "validated patch -> allowlisted tests -> "
                           "real diff for merge review. Free brain is "
                           "rate-limited; failure is honest blocked, "
                           "never a fake patch. Public or "
                           "user-authorized accessible repo only; "
                           "no push/PR."),
        "subscription_rule": ("Scoped short-lived OAuth/vault grant "
                              "references only; local sessions/cookies "
                              "are never copied into a sandbox."),
        "role": (actor or {}).get("role") or "anonymous",
        "workspace_role": _ws_role(actor or {}),
        "can_approve": _can_approve(actor or {}),
        "preferences": get_preferences(actor or {}),
        "preference_model": (
            "Count, TTL, budget cap, approval requirement and account "
            "connection are per-workspace preferences, changeable in "
            "the app. The clean harness template is platform-"
            "preconfigured; users never configure checkpoints or env."),
        "platform_harness_ready": bool(cfg["harness_sprite"]
                                       and cfg["harness_checkpoint"])
        or bool(cfg["machine_image"]),
    }


# --- transport -----------------------------------------------------------
class Blocked(RuntimeError):
    pass


class FlyTransport:
    """Real Fly transport. Only reached after approval + budget/caps."""

    def spawn(self, run, agent):
        cfg = harness_config()
        grant = agent.get("grant_ref") or ""
        env = {
            "SPRITEOPS_SANDBOX_RUN": run["id"],
            "SPRITEOPS_SANDBOX_AGENT": agent["id"],
            "SPRITEOPS_TASK": agent["task"],
            "SPRITEOPS_REPO": run["repo"],
            "SPRITEOPS_BRANCH": agent["branch"],
            "SPRITEOPS_TTL_MINUTES": str(run["ttl_minutes"]),
            "SPRITEOPS_BUDGET_USD": str(run["budget_usd"]),
            # Reference only: the harness exchanges it through the
            # connector gateway; no token/session value is sent.
            "SPRITEOPS_GRANT_REF": grant,
        }
        if cfg["transport"] == "machine":
            made = _fly.deploy_sandbox_machine(agent["resource_name"],
                                               cfg["machine_image"], env)
            yield {"type": "resource", "kind": "machine",
                   "name": made["app"], "detail": made}
            yield {"type": "log",
                   "line": "Machine sandbox created; harness inside "
                           "streams results to the parent"}
            return
        if not cfg["harness_sprite"] or not cfg["harness_checkpoint"]:
            raise Blocked("clean harness checkpoint not configured")
        # Fork the dedicated clean harness checkpoint with an ephemeral
        # disk. Never fork the parent: services/config would copy over.
        result = _fly.action("checkpoint_fork", {
            "sprite": cfg["harness_sprite"], "id": cfg["harness_checkpoint"],
            "name": agent["resource_name"], "ephemeral": True})
        yield {"type": "resource", "kind": "sprite",
               "name": agent["resource_name"],
               "checkpoint_id": cfg["harness_checkpoint"],
               "detail": _fly.redact(result)}
        yield {"type": "log",
               "line": f"forked clean harness checkpoint "
                       f"{cfg['harness_checkpoint']} → ephemeral Sprite "
                       f"{agent['resource_name']}"}
        yield from self._exec(agent["resource_name"], "run", env)

    def _exec(self, sprite, verb, env):
        events = _fly.exec_sprite(
            sprite, ["/usr/local/bin/spriteops-harness", verb], env=env,
            timeout_ms=600000)
        seen = set()
        for ev in events:
            line = ev.get("line") or ev.get("stdout") or ev.get("stderr") \
                or ev.get("data") or ""
            if isinstance(line, str) and line.strip():
                parts = [q for q in line.splitlines() if q.strip()]
                # Exec API streams lines then repeats them in a final
                # stdout blob; drop exact repeats.
                if parts and all(q in seen for q in parts):
                    continue
                for part in parts:
                    if part in seen and len(parts) > 1:
                        continue
                    seen.add(part)
                    yield {"type": "log", "line": part}
            if ev.get("exit_code") not in (None, 0):
                yield {"type": "error",
                       "line": f"harness exited {ev.get('exit_code')}"}

    def pause(self, agent):
        if agent["resource_kind"] == "machine":
            return _fly.stop_machine(agent["resource_name"],
                                     agent.get("machine_id"))
        return _fly.action("stop", {"sprite": agent["resource_name"]})

    def resume(self, agent):
        if agent["resource_kind"] == "machine":
            raise Blocked("Machine sandboxes cannot resume; retry spawns "
                          "the harness again in the same run")
        return _fly.action("start", {"sprite": agent["resource_name"]})

    def stop_delete(self, agent):
        if not agent.get("resource_name"):
            return {"deleted": False, "note": "no resource was created"}
        if agent["resource_kind"] == "machine":
            return _fly.delete_machine_app(agent["resource_name"])
        try:
            _fly.action("stop", {"sprite": agent["resource_name"]})
        except Exception:
            pass
        return _fly.action("sprite_delete",
                           {"sprite": agent["resource_name"],
                            "confirm": agent["resource_name"]})

    def retry(self, run, agent):
        env = {"SPRITEOPS_SANDBOX_RUN": run["id"],
               "SPRITEOPS_SANDBOX_AGENT": agent["id"],
               "SPRITEOPS_TASK": agent["task"],
               "SPRITEOPS_REPO": run["repo"],
               "SPRITEOPS_BRANCH": agent["branch"],
               "SPRITEOPS_GRANT_REF": agent.get("grant_ref") or ""}
        yield from self._exec(agent["resource_name"], "run", env)

    def collect(self, run, agent):
        env = {"SPRITEOPS_SANDBOX_RUN": run["id"],
               "SPRITEOPS_SANDBOX_AGENT": agent["id"],
               "SPRITEOPS_REPO": run["repo"],
               "SPRITEOPS_BRANCH": agent["branch"]}
        yield from self._exec(agent["resource_name"], "collect", env)


def transport():
    return _transport_override or FlyTransport()


def set_transport_for_tests(obj):
    global _transport_override
    _transport_override = obj


# --- run lifecycle -------------------------------------------------------
def _account_state(actor):
    if actor.get("github_connected"):
        return (f"GitHub @{actor.get('github_login') or 'connected'} · "
                "scoped OAuth grant reference, expires with the sandbox")
    if actor.get("workspace_id"):
        return ("WorkOS workspace scope · no GitHub connected, public "
                "repo read-only; push/PR blocked until GitHub connects")
    return "No account connected · public repo read-only"


def create_plan(actor, task, repo=None, count=None,
                ttl_minutes=None, budget_usd=None):
    if actor.get("role") == "anonymous" or not actor.get("scope"):
        raise PermissionError(
            "Anonymous is read-only. Sign in with WorkOS (your workspace) "
            "or connect GitHub to request ephemeral sandboxes.")
    task = _clean_task(task)
    repo = core.normalize_repo(repo) if isinstance(repo, str) else ""
    if not repo:
        # No silent owner-repo fallback for other users: owner plans
        # default to SpriteOps; members use their single workspace
        # repo, otherwise they must name owner/name exactly.
        if actor.get("role") == "owner":
            repo = "CrypJoHub/spriteops"
        else:
            cands = core.workspace_watchlist_repos(
                actor.get("workspace_id"))
            if len(cands) == 1:
                repo = cands[0]
            elif len(cands) > 1:
                raise ValueError(
                    "Which repo? Your workspace watches "
                    + ", ".join(cands)
                    + " - name the exact owner/name for the sandboxes.")
            else:
                raise ValueError(
                    "Name the repo as owner/name (or add one repo to "
                    "your workspace watchlist) - I won't default to "
                    "another user's repo.")
    if not _REPO.match(repo):
        raise ValueError("Repo must be owner/name.")
    prefs = get_preferences(actor)
    count = max(1, min(PLATFORM_MAX_COUNT,
                       int(count if count is not None else prefs["count"])))
    ttl_minutes = int(ttl_minutes if ttl_minutes is not None
                      else prefs["ttl_minutes"])
    if ttl_minutes not in TTL_CHOICES:
        raise ValueError("TTL must be 15, 30 or 60 minutes.")
    budget_usd = float(budget_usd if budget_usd is not None
                       else prefs["budget_usd"])
    if budget_usd not in BUDGET_CHOICES:
        raise ValueError("Budget cap must be $0.50, $1.00 or $2.00.")
    ttl_minutes = min(ttl_minutes, PLATFORM_MAX_TTL_MINUTES)
    budget_usd = min(budget_usd, PLATFORM_MAX_BUDGET_USD)
    assignments = split_task(task, count)
    est = estimate(count, ttl_minutes)
    status = "planned" if (_can_approve(actor)
                           or not prefs["require_approval"]) \
        else "pending_approval"
    run_id = "sbx_" + secrets.token_urlsafe(9)
    now = time.time()
    blockers = blockers_for(count, ttl_minutes, budget_usd,
                            actor=actor)
    c = _db()
    c.execute("INSERT INTO sandbox_runs(id,scope,workspace_id,"
              "requested_by,task,repo,status,count,ttl_minutes,"
              "budget_usd,est_cost_usd,spent_usd,blockers,approved_by,"
              "created,updated,expires_at,started_at,finished_at) "
              "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (run_id, actor["scope"], actor.get("workspace_id"),
               actor.get("actor_id") or actor.get("email")
               or actor.get("github_login") or "", task, repo, status,
               count, ttl_minutes, budget_usd, est, 0.0,
               json.dumps(blockers), None, now, now, None, None, None))
    for i, a in enumerate(assignments):
        agent_id = f"{run_id}-{chr(97+i)}"
        grant = "grant_" + secrets.token_urlsafe(12) \
            if actor.get("github_connected") or actor.get("workspace_id") \
            else ""
        c.execute("INSERT INTO sandbox_agents VALUES(?,?,?,?,?,?,?,?,?,"
                  "?,?,?,?,?,?,?,?,?,?,?)",
                  (agent_id, run_id, i, a["name"], a["task"], a["branch"],
                   "queued", "", f"sbx-{run_id[4:12].lower()}-{chr(97+i)}",
                   "", _account_state(actor), grant, None, 0.0, "",
                   "[]", "", 0, now, now))
    c.commit(); c.close()
    _record(actor, {"id": run_id, "scope": actor["scope"],
                    "workspace_id": actor.get("workspace_id"),
                    "repo": repo}, "plan.created",
            f"{count} subagents, TTL {ttl_minutes}m, "
            f"budget ${budget_usd:.2f}, status {status}",
            "blocked" if blockers else "done")
    return payload(actor, run_id)


def _set_run(run_id, **fields):
    fields["updated"] = time.time()
    cols = ", ".join(f"{k}=?" for k in fields)
    c = _db()
    c.execute(f"UPDATE sandbox_runs SET {cols} WHERE id=?",
              (*fields.values(), run_id))
    c.commit(); c.close()


def _set_agent(agent_id, **fields):
    fields["updated"] = time.time()
    cols = ", ".join(f"{k}=?" for k in fields)
    c = _db()
    c.execute(f"UPDATE sandbox_agents SET {cols} WHERE id=?",
              (*fields.values(), agent_id))
    c.commit(); c.close()


def _agents(run_id):
    c = _db()
    rows = [dict(r) for r in c.execute(
        "SELECT * FROM sandbox_agents WHERE run_id=? ORDER BY idx",
        (run_id,)).fetchall()]
    c.close()
    return rows


def _parse_collect_events(events, diff="", artifacts=None):
    """Extract diff/artifacts from collect events. Handles result
    events, SPRITEOPS_RESULT lines, and the old harness raw
    `git diff` print (status + result-md trailer stripped)."""
    artifacts = artifacts or []
    raw, in_diff = [], False
    for ev in events:
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "result":
            diff = redact(ev.get("diff") or diff)
            artifacts = ev.get("artifacts") or artifacts
            continue
        line = str(ev.get("line") or "")
        if line.startswith("SPRITEOPS_RESULT "):
            try:
                res = json.loads(line[len("SPRITEOPS_RESULT "):])
                diff = redact(res.get("diff") or diff)
                artifacts = res.get("artifacts") or artifacts
                continue
            except Exception:
                pass
        if line.startswith("diff --git "):
            in_diff = True
        if in_diff:
            if line.startswith("# Sandbox result"):
                in_diff = False
                continue
            raw.append(line)
    if not diff and raw:
        while raw and re.match(r"^[ MADRCU?!]{2} \S", raw[-1]) and \
                not raw[-1].startswith(("diff ", "index ", "---", "+++")):
            raw.pop()
        diff = redact("\n".join(raw))
    return diff, artifacts


def _recover_diff(run, agent, diff, artifacts):
    """Result line lost/truncated but resource still alive: collect
    the real diff BEFORE cleanup deletes the only copy."""
    if diff or not agent.get("resource_kind"):
        return diff, artifacts
    try:
        got, arts = _parse_collect_events(
            transport().collect(run, agent), diff, artifacts)
        if got:
            _log(run["id"], agent["id"],
                 "parent: diff recovered via collect before cleanup")
            return got, arts
    except Exception as e:
        _log(run["id"], agent["id"],
             f"parent: diff collect failed: {redact(str(e))[:200]}")
    return diff, artifacts


def _resource_gone(name):
    """True/False when the Sprite list is readable, else None."""
    if _transport_override is not None:
        return None
    names = _fly.list_sprite_names()
    if names is None:
        return None
    return name not in names


def _delete_resource(agent, wait=True):
    """Delete a finished sandbox resource and verify it is gone.

    The Agent Plan allows 3 Sprites total (parent + harness + 1
    sandbox), so a finished sandbox left alive blocks every later
    spawn. resource_kind is cleared ONLY once the resource is
    verifiably gone (or the fake/test transport confirms): clearing
    it before an async/failed delete orphaned the Sprite and the
    next spawn cap-blocked intermittently. While deletion is
    pending the row stays tracked and reap_due retries it.
    Diff/logs already live in the parent DB; retry respawns fresh.
    """
    if not agent.get("resource_kind") or not agent.get("resource_name"):
        return False
    name = agent["resource_name"]
    with _lock:
        cur = next((a for a in _agents(agent["run_id"])
                    if a["id"] == agent["id"]), None)
        if not cur or not cur.get("resource_kind"):
            return False
        if name in _deleting:
            return False  # another thread owns this deletion
        _deleting[name] = agent["id"]
    try:
        if _resource_gone(name):
            _set_agent(agent["id"], resource_kind="")
            _log(agent["run_id"], agent["id"],
                 f"cleanup: {name} already gone, slot freed")
            return True
        # Throttle repeat delete calls for a pending deletion;
        # the gone-check above still runs on every reap.
        last = _delete_attempt_ts.get(name, 0)
        if wait or time.time() - last >= 10:
            _delete_attempt_ts[name] = time.time()
            try:
                transport().stop_delete(agent)
            except Exception as e:
                if _resource_gone(name):
                    _set_agent(agent["id"], resource_kind="")
                    return True
                _log(agent["run_id"], agent["id"],
                     f"cleanup: delete failed, will retry: "
                     f"{redact(str(e))[:200]}")
                return False
        if _transport_override is not None:
            _set_agent(agent["id"], resource_kind="")
            _log(agent["run_id"], agent["id"],
                 f"cleanup: {name} deleted, slot freed")
            return True
        try:
            _fly.invalidate_usage_cache()
        except Exception:
            pass
        if wait:
            deadline = time.time() + DELETE_VERIFY_SECONDS
            while time.time() < deadline:
                if _resource_gone(name):
                    _set_agent(agent["id"], resource_kind="")
                    _log(agent["run_id"], agent["id"],
                         f"cleanup: {name} deleted, slot freed")
                    try:
                        _fly.invalidate_usage_cache()
                    except Exception:
                        pass
                    return True
                time.sleep(2)
            _log(agent["run_id"], agent["id"],
                 f"cleanup: {name} deletion pending, tracked "
                 "until gone; reap will keep retrying")
        return False
    finally:
        with _lock:
            _deleting.pop(name, None)

def _run_agent(run, agent, retry=False):
    """Background worker: spawn/retry one sandbox, stream logs/results."""
    run_id, agent_id = run["id"], agent["id"]
    _set_agent(agent_id, status="spawning" if not retry else "running",
               attempts=(agent.get("attempts") or 0) + 1, error="")
    if not retry and (agent.get("attempts") or 0) >= 1:
        # Fresh respawn gets a fresh resource name: the previous
        # Sprite may still be deleting under the old name, and a
        # fork reusing it would collide/fail.
        base = re.sub(r"-r\d+$", "", agent["resource_name"])
        agent = {**agent, "resource_name":
                 f"{base}-r{agent['attempts']}"}
        _set_agent(agent_id, resource_name=agent["resource_name"])
    _log(run_id, agent_id,
         "parent: retry approved, same sandbox" if retry else
         "parent: approval recorded, spawning ephemeral sandbox")
    diff, artifacts, failed = agent.get("diff") or "", [], ""
    try:
        events = transport().retry(run, agent) if retry \
            else transport().spawn(run, agent)
        for ev in events:
            if not isinstance(ev, dict):
                continue
            if ev.get("type") == "resource":
                _set_agent(agent_id, resource_kind=ev.get("kind") or "",
                           resource_name=ev.get("name")
                           or agent["resource_name"],
                           checkpoint_id=ev.get("checkpoint_id") or "",
                           status="running")
                _log(run_id, agent_id,
                     f"resource ready: {ev.get('kind')} {ev.get('name')}")
            elif ev.get("type") == "log":
                line = str(ev.get("line") or "")
                if line.startswith("SPRITEOPS_RESULT "):
                    try:
                        res = json.loads(line[len("SPRITEOPS_RESULT "):])
                        diff = redact(res.get("diff") or diff)
                        artifacts = res.get("artifacts") or artifacts
                        if res.get("summary"):
                            _log(run_id, agent_id, res["summary"])
                        continue
                    except Exception:
                        pass
                _log(run_id, agent_id, line)
                if line.startswith("coding brain blocked") or \
                        line.startswith("coding harness blocked"):
                    _set_agent(agent_id, status="blocked",
                               error=redact(line)[:500])
                elif re.search(r"\btests?\b.*\b(fail|failed)\b", line, re.I):
                    _set_agent(agent_id, status="failed",
                               error=redact(line)[:300])
            elif ev.get("type") == "result":
                diff = redact(ev.get("diff") or diff)
                artifacts = ev.get("artifacts") or artifacts
                if ev.get("summary"):
                    _log(run_id, agent_id, ev["summary"])
            elif ev.get("type") == "error":
                failed = redact(ev.get("line") or "harness error")[:300]
                _log(run_id, agent_id, failed)
    except Exception as e:
        failed = redact(str(e))[:300]
        _log(run_id, agent_id, f"spawn failed: {failed}")
    c = _db()
    cur = c.execute("SELECT status FROM sandbox_agents WHERE id=?",
                    (agent_id,)).fetchone()
    c.close()
    if cur and cur["status"] in ("deleted", "paused"):
        return
    if _is_billing_blocked(failed):
        # 402 billing_blocked at fork/exec: queue, never fail. Any
        # half-created resource is deleted first so it cannot hold
        # the slot; the drain respawns fresh once billing clears.
        _live = next((a for a in _agents(run_id)
                      if a["id"] == agent_id), agent)
        if _live.get("resource_kind"):
            _delete_resource(_live)
        _set_agent(agent_id, status="queued", error=BILLING_QUEUED[:500],
                   diff=diff, artifacts=json.dumps(artifacts)[:4000])
        _set_run(run_id, status="queued",
                 blockers=json.dumps([BILLING_QUEUED]),
                 started_at=None, expires_at=None, finished_at=None)
        _log(run_id, agent_id, "parent: " + BILLING_QUEUED)
        _record(_queue_actor(run), run, "plan.queued",
                "billing_blocked · auto-spawns when billing clears",
                "blocked")
        return
    if not diff and not failed and not (
            cur and cur["status"] in ("blocked", "failed")):
        _live = next((a for a in _agents(run_id)
                      if a["id"] == agent_id), agent)
        diff, artifacts = _recover_diff(run, _live, diff, artifacts)
    if cur and cur["status"] == "blocked":
        _set_agent(agent_id, status="blocked",
                   error=agent.get("error") or failed,
                   diff=diff, artifacts=json.dumps(artifacts)[:4000])
        _log(run_id, agent_id,
             "parent: coding brain blocked, no patch applied; "
             "retry when the free brain recovers")
    elif failed or (cur and cur["status"] == "failed"):
        _set_agent(agent_id, status="failed", error=failed or agent.get("error") or "",
                   diff=diff, artifacts=json.dumps(artifacts)[:4000])
        _log(run_id, agent_id,
             "parent: failure streamed back, awaiting retry decision")
    else:
        _set_agent(agent_id, status="done", diff=diff,
                   artifacts=json.dumps(artifacts)[:4000], error="")
        _log(run_id, agent_id,
             "result streamed to parent · diff + artifacts ready for review")
    _cur = next((a for a in _agents(run_id) if a["id"] == agent_id), agent)
    _delete_resource(_cur)
    _refresh_run_status(run_id)
    # Slot just freed: start the next queued run immediately.
    try:
        _drain_queue(force=True)
    except Exception:
        pass


def _refresh_run_status(run_id):
    agents = _agents(run_id)
    if not agents:
        return
    statuses = [a["status"] for a in agents]
    c = _db()
    run = dict(c.execute("SELECT * FROM sandbox_runs WHERE id=?",
                         (run_id,)).fetchone())
    c.close()
    if run["status"] in ("blocked", "rejected", "deleted", "expired",
                         "merge_approved", "queued"):
        return
    if all(s in ("done", "deleted") for s in statuses):
        status = "awaiting_merge_review" if any(
            a["status"] == "done" for a in agents) else "deleted"
        _set_run(run_id, status=status, finished_at=time.time())
        _remember_lesson(run, "completed; diffs await merge review")
    elif any(s == "blocked" for s in statuses) and not any(
            s in ACTIVE for s in statuses):
        _set_run(run_id, status="blocked", finished_at=time.time())
        _remember_lesson(run, "coding brain blocked; no patch applied")
    elif any(s == "failed" for s in statuses) and not any(
            s in ACTIVE for s in statuses):
        _set_run(run_id, status="failed", finished_at=time.time())
        _remember_lesson(run, "a sandbox failed; retry in the same "
                              "sandbox before respawning")
    elif any(s in ACTIVE for s in statuses):
        # Conditional: a stale refresh must never overwrite a terminal
        # status written by a sibling thread that finished last.
        c = _db()
        c.execute("UPDATE sandbox_runs SET status='running', updated=? "
                  "WHERE id=? AND status IN ('planned','running')",
                  (time.time(), run_id))
        c.commit(); c.close()


def _remember_lesson(run, outcome):
    scope = run.get("workspace_id") or run.get("scope")
    if scope and not str(scope).startswith("owner"):
        _memory.remember(
            scope, f"lesson.sandbox.{run['id'][-6:]}",
            f"Sandbox run {run['id']} ({run['repo']}): {outcome}. "
            "Caps/TTL/budget hard-stops held; merge only after review.",
            "lesson")


def approve(actor, run_id, _auto=False, _wait=True):
    # Serialized: cap check + marking agents spawning must be atomic,
    # or two concurrent approvals could both pass the spawn cap.
    with _lock:
        _drain_state["approving"] += 1
        try:
            return _approve_locked(actor, run_id, _auto, _wait)
        finally:
            _drain_state["approving"] -= 1


def _approve_locked(actor, run_id, _auto=False, _wait=True):
    run = _get_run(actor, run_id)
    if not _can_approve(actor) and not _auto:
        raise PermissionError(
            "Viewer/member requests need workspace admin/owner approval "
            "before anything spins up. (Workspace admins can change "
            "the approval preference in the app.)")
    if run["status"] not in ("planned", "pending_approval", "blocked",
                             "queued"):
        raise ValueError(f"Run is {run['status']}; nothing to approve.")
    # Old plans created before credit guardrails are clamped, never
    # allowed to spawn at their original count/TTL/budget.
    if (run["count"] > PLATFORM_MAX_COUNT
            or run["ttl_minutes"] > PLATFORM_MAX_TTL_MINUTES
            or run["budget_usd"] > PLATFORM_MAX_BUDGET_USD):
        _set_run(run_id, count=min(run["count"], PLATFORM_MAX_COUNT),
                 ttl_minutes=min(run["ttl_minutes"],
                                 PLATFORM_MAX_TTL_MINUTES),
                 budget_usd=min(run["budget_usd"],
                                PLATFORM_MAX_BUDGET_USD))
        run = _get_run(actor, run_id)
    blockers = blockers_for(run["count"], run["ttl_minutes"],
                            run["budget_usd"], exclude_run_id=run_id,
                            wait=_wait, actor=actor)
    now = time.time()
    if blockers and _all_transient(blockers):
        # Slot busy / billing blocked: approved work queues FIFO and
        # auto-spawns from the drain; user never deletes + retries.
        if run["status"] != "queued":
            _record(actor, run, "plan.queued",
                    "approved · queued: " + "; ".join(blockers)
                    + " · auto-spawns when it clears", "blocked")
        _set_run(run_id, status="queued", blockers=json.dumps(blockers),
                 approved_by=run.get("approved_by")
                 or actor.get("actor_id") or "",
                 started_at=None, expires_at=None, finished_at=None)
        for a in _agents(run_id):
            if a["status"] not in ("done", "deleted"):
                _set_agent(a["id"], status="queued",
                           error="; ".join(blockers)[:500])
                _log(run_id, a["id"],
                     "queued before spawn: " + "; ".join(blockers))
        return payload(actor, run_id)
    _record(actor, run, "plan.approved",
            "blocked: " + "; ".join(blockers) if blockers else "spawning",
            "blocked" if blockers else "done")
    if blockers:
        _set_run(run_id, status="blocked", blockers=json.dumps(blockers),
                 approved_by=actor.get("actor_id") or "", finished_at=now)
        for a in _agents(run_id):
            _set_agent(a["id"], status="blocked",
                       error="; ".join(blockers)[:500])
            _log(run_id, a["id"],
                 "blocked before spawn: " + "; ".join(blockers))
        return payload(actor, run_id)
    expires = now + run["ttl_minutes"] * 60
    _set_run(run_id, status="running", blockers="[]",
             approved_by=actor.get("actor_id") or "", started_at=now,
             expires_at=expires, finished_at=None)
    for a in _agents(run_id):
        _set_agent(a["id"], status="spawning",
                   grant_expires=expires if a.get("grant_ref") else None)
        threading.Thread(target=_run_agent, args=(run, a),
                         daemon=True).start()
    return payload(actor, run_id)


def reject(actor, run_id):
    run = _get_run(actor, run_id)
    if not _can_approve(actor):
        raise PermissionError("Rejecting a sandbox plan needs admin/owner.")
    if run["status"] not in ("planned", "pending_approval", "blocked",
                             "queued"):
        raise ValueError(f"Run is {run['status']}; cannot reject now.")
    _set_run(run_id, status="rejected", finished_at=time.time())
    for a in _agents(run_id):
        _set_agent(a["id"], status="rejected")
    _record(actor, run, "plan.rejected", "moved to Sandbox history")
    return payload(actor, run_id)


def _agent_for(actor, run_id, agent_id):
    run = _get_run(actor, run_id, write=True)
    agents = _agents(run_id)
    agent = next((a for a in agents if a["id"] == agent_id), None)
    if not agent:
        raise ValueError("Sandbox agent not found in this run.")
    return run, agent


def pause(actor, run_id, agent_id):
    run, agent = _agent_for(actor, run_id, agent_id)
    if agent["status"] not in ACTIVE:
        raise ValueError(f"Sandbox is {agent['status']}; cannot pause.")
    if agent.get("resource_kind"):
        transport().pause(agent)
    _set_agent(agent_id, status="paused")
    _log(run_id, agent_id, "paused by user; TTL clock keeps running")
    return payload(actor, run_id)


def resume(actor, run_id, agent_id):
    run, agent = _agent_for(actor, run_id, agent_id)
    if agent["status"] != "paused":
        raise ValueError(f"Sandbox is {agent['status']}; cannot resume.")
    if agent.get("resource_kind"):
        transport().resume(agent)
    _set_agent(agent_id, status="running")
    _log(run_id, agent_id, "resumed by user")
    _refresh_run_status(run_id)
    return payload(actor, run_id)


def stop_delete(actor, run_id, agent_id=None):
    run = _get_run(actor, run_id, write=True)
    targets = _agents(run_id) if not agent_id else [
        _agent_for(actor, run_id, agent_id)[1]]
    for agent in targets:
        if agent["status"] == "deleted":
            continue
        note = "no resource was created; nothing to delete"
        if agent.get("resource_kind"):
            if _delete_resource(agent, wait=True):
                note = (f"{agent['resource_kind']} "
                        f"{agent['resource_name']} stopped and "
                        "deleted, disk wiped, grant revoked")
            else:
                note = (f"{agent['resource_name']} deletion "
                        "pending; tracked and retried until gone, "
                        "grant revoked")
        _set_agent(agent["id"], status="deleted", grant_ref="",
                   grant_expires=None)
        _log(run_id, agent["id"], note)
    if all(a["status"] == "deleted" for a in _agents(run_id)):
        _set_run(run_id, status="deleted", finished_at=time.time())
        _record(actor, run, "run.deleted",
                "sandboxes deleted · moved to Sandbox history")
    else:
        _refresh_run_status(run_id)
        _record(actor, run, "agent.deleted",
                "one sandbox deleted, run continues")
    return payload(actor, run_id)


def retry(actor, run_id, agent_id):
    run, agent = _agent_for(actor, run_id, agent_id)
    if agent["status"] == "queued" or run["status"] == "queued":
        return approve(actor, run_id)
    if agent["status"] not in ("failed", "blocked"):
        raise ValueError(f"Sandbox is {agent['status']}; retry is for "
                         "failed/blocked sandboxes.")
    if agent.get("resource_kind"):
        # A finished sandbox is deleted to free the slot; if that
        # deletion is still pending, finish/verify it now instead
        # of exec-ing into a Sprite that is being deleted.
        _delete_resource(agent, wait=True)
        agent = next((a for a in _agents(run_id)
                      if a["id"] == agent_id), agent)
        if agent.get("resource_kind"):
            raise ValueError(
                "Sandbox cleanup is still finishing; retry in a "
                "few seconds once the old sandbox is gone.")
    if run["status"] == "blocked" and not agent.get("resource_kind"):
        return approve(actor, run_id)
    if not agent.get("resource_kind"):
        # Finished sandboxes are deleted to free the 1 usable slot;
        # retry respawns fresh, cap-checked like an approval.
        blockers = blockers_for(1, min(run["ttl_minutes"],
                                       PLATFORM_MAX_TTL_MINUTES),
                                min(run["budget_usd"],
                                    PLATFORM_MAX_BUDGET_USD),
                                exclude_run_id=run_id, wait=True,
                                actor=actor)
        if blockers:
            raise ValueError("Retry blocked: " + "; ".join(blockers))
        _set_run(run_id, status="running", finished_at=None,
                 expires_at=time.time() + run["ttl_minutes"] * 60)
        threading.Thread(target=_run_agent, args=(run, agent, False),
                         daemon=True).start()
        return payload(actor, run_id)
    _set_run(run_id, status="running", finished_at=None)
    threading.Thread(target=_run_agent, args=(run, agent, True),
                     daemon=True).start()
    return payload(actor, run_id)


def collect(actor, run_id, agent_id):
    run, agent = _agent_for(actor, run_id, agent_id)
    if not agent.get("resource_kind"):
        if agent.get("diff"):
            _log(run_id, agent_id,
                 "sandbox already cleaned up; stored diff is final")
            return payload(actor, run_id)
        if agent["status"] in TERMINAL or run["status"] in (
                "awaiting_merge_review", "merge_approved", "blocked",
                "failed"):
            # Cleanup already deleted the resource and no diff was
            # stored (lost result line). View diff must show the
            # honest record, not a "no resource" error.
            _set_agent(agent_id, diff=(
                "(no diff was returned before this sandbox was "
                "cleaned up — see the logs above; nothing was "
                "pushed or merged)"))
            _log(run_id, agent_id,
                 "sandbox already cleaned up; no stored diff")
            return payload(actor, run_id)
        raise ValueError("This sandbox has not run yet; there is "
                         "no diff to collect.")
    diff, artifacts = _parse_collect_events(
        transport().collect(run, agent), agent.get("diff") or "", [])
    _set_agent(agent_id, diff=diff,
               artifacts=json.dumps(artifacts)[:4000])
    _log(run_id, agent_id, "diff/artifacts collected for merge review")
    return payload(actor, run_id)


def merge_review(actor, run_id, approve_merge=False):
    run = _get_run(actor, run_id, write=True)
    agents = [a for a in _agents(run_id) if a["status"] == "done"]
    if not agents:
        raise ValueError("No finished sandbox diffs to review yet.")
    body = [f"# Sandbox merge review {run_id}",
            f"Repo: {run['repo']} · Task: {run['task']}",
            "Status: review only. Nothing auto-merged or pushed.", ""]
    for a in agents:
        body += [f"## {a['name']} ({a['branch']})",
                 a.get("diff") or "(no diff returned)", ""]
    if approve_merge and not _can_approve(actor):
        raise PermissionError("Approving a merge needs admin/owner.")
    artifact = (core.save_artifact("sandbox-merge-review",
                                  f"Sandbox diffs {run_id}",
                                  "\n".join(body), log=True)
                if actor.get("role") == "owner" else
                core.save_workspace_artifact(
                    actor, "sandbox-merge-review",
                    f"Sandbox diffs {run_id}", "\n".join(body),
                    run_id=run_id))
    if approve_merge:
        _set_run(run_id, status="merge_approved",
                 finished_at=time.time())
        for a in agents:
            _log(run_id, a["id"],
                 "merge approved for review artifact; push/PR still "
                 "needs explicit approval, nothing was pushed")
            _delete_resource(a)
    else:
        _set_run(run_id, status="awaiting_merge_review")
    _record(actor, run,
            "merge.approved" if approve_merge else "merge.review",
            "diffs reviewed · nothing pushed"
            + (" · moved to Sandbox history" if approve_merge else ""))
    out = payload(actor, run_id)
    out["merge_artifact"] = artifact
    return out


def _drain_queue(force=False):
    """Spawn the oldest queued run when slot/billing has cleared.

    FIFO, one run per drain, throttled so payload reads cannot hammer
    the Fly API while billing is blocked. Called from reap_due (every
    payload/activity read), so a queued run starts on the next read
    after the blocker clears — no user retry, no delete/recreate.
    """
    now = time.time()
    if _drain_state["active"] or _drain_state["approving"]:
        return None
    if not force and now - _drain_state["ts"] < 5:
        return None
    _drain_state["ts"] = now
    c = _db()
    row = c.execute(
        "SELECT * FROM sandbox_runs WHERE status='queued' "
        "AND COALESCE(archived,0)=0 ORDER BY created ASC LIMIT 1"
    ).fetchone()
    c.close()
    if not row:
        return None
    run = dict(row)
    _drain_state["active"] = True
    try:
        out = approve(_queue_actor(run), run["id"], _auto=True,
                      _wait=False)
        runs = out.get("runs") or []
        return runs[0]["status"] if runs else None
    except Exception:
        return None
    finally:
        _drain_state["active"] = False


def reap_due(now=None):
    """TTL + budget hard-stop. Called on payload/activity reads."""
    now = now or time.time()
    c = _db()
    runs = [dict(r) for r in c.execute(
        "SELECT * FROM sandbox_runs WHERE status NOT IN"
        " ('deleted','rejected','expired')").fetchall()]
    c.close()
    reaped = []
    for run in runs:
        agents = _agents(run["id"])
        # Budget metering: elapsed active time x rate, capped at budget.
        spent = run.get("spent_usd") or 0.0
        if run.get("started_at") and run["status"] == "running":
            elapsed_h = max(0.0, now - run["started_at"]) / 3600.0
            spent = min(run["budget_usd"],
                        round(RATE_PER_HOUR * run["count"] * elapsed_h, 4))
            _set_run(run["id"], spent_usd=spent)
        # Terminal agents must not hold the single usable slot.
        for a in agents:
            if a["status"] in ("done", "failed", "blocked") and \
                    a.get("resource_kind"):
                _delete_resource(a, wait=False)
        expired = run.get("expires_at") and now >= run["expires_at"]
        over_budget = run["status"] == "running" and spent >= run["budget_usd"]
        if not (expired or over_budget):
            continue
        reason = "budget hard-stop" if over_budget else "TTL reached"
        for a in agents:
            if a["status"] in ACTIVE or a["status"] == "paused":
                if a.get("resource_kind"):
                    try:
                        transport().stop_delete(a)
                    except Exception as e:
                        _log(run["id"], a["id"],
                             f"{reason}: delete failed: {redact(str(e))}")
                        continue
                _set_agent(a["id"], status="deleted", grant_ref="",
                           grant_expires=None)
                _log(run["id"], a["id"],
                     f"{reason}: sandbox auto-stopped and deleted, "
                     "grant revoked")
        _set_run(run["id"], status="expired", finished_at=now,
                 spent_usd=spent)
        reaped.append(run["id"])
    # Pending deletions: any non-active agent still tracking a
    # resource (done/failed/blocked/deleted/rejected, any run
    # state) gets its delete retried until verifiably gone. This
    # is what permanently drains orphans instead of leaving them
    # to cap-block a later spawn.
    c = _db()
    pending = [dict(r) for r in c.execute(
        "SELECT * FROM sandbox_agents WHERE resource_kind<>''"
        " AND status NOT IN ('spawning','running','paused','tests')"
    ).fetchall()]
    c.close()
    for a in pending:
        _delete_resource(a, wait=False)
    _sweep_orphans(now)
    # Queued (slot/billing) runs auto-spawn once the blocker clears.
    # Guard inside _drain_queue prevents reap->approve->payload loops.
    try:
        _drain_queue()
    except Exception:
        pass
    return reaped


_orphan_sweep_ts = [0.0]
def _sweep_orphans(now=None, force=False):
    """Delete sbx-* Sprites with no active DB agent (crash/deploy
    orphans). Parent + harness are never touched. Throttled unless
    force=True (cap check about to block a spawn)."""
    now = now or time.time()
    if _transport_override is not None:
        return []  # tests / fake transport: never touch real Fly
    if not force and now - _orphan_sweep_ts[0] < 60:
        return []
    _orphan_sweep_ts[0] = now
    names = _fly.list_sprite_names()
    if not names:
        return []
    c = _db()
    active = {r[0] for r in c.execute(
        "SELECT resource_name FROM sandbox_agents WHERE status IN"
        " ('spawning','running','paused','tests','queued')"
        " OR updated > ?", (now - 180,)).fetchall()}
    c.close()
    cfg = harness_config()
    keep = {"spriteops", cfg.get("harness_sprite") or "spriteops-harness"}
    gone = []
    for name in names:
        if name in keep or name in active or not name.startswith("sbx-"):
            continue
        try:
            try:
                _fly.action("stop", {"sprite": name})
            except Exception:
                pass
            _fly.action("sprite_delete",
                        {"sprite": name, "confirm": name})
            gone.append(name)
        except Exception:
            pass
    if gone:
        try:
            _fly.invalidate_usage_cache()
        except Exception:
            pass
    return gone


def spend_total(actor):
    """Metered sandbox spend visible to actor; None when unavailable."""
    if not actor or actor.get("role") == "anonymous" or not actor.get("scope"):
        return None
    c = _db()
    rows = [dict(r) for r in c.execute(
        "SELECT * FROM sandbox_runs").fetchall()]
    c.close()
    total = sum(float(r.get("spent_usd") or 0)
                for r in rows if _visible(actor, r))
    return round(float(total), 6)


def payload(actor, run_id=None):
    try:
        reap_due()
    except Exception:
        pass
    out = {"capability": capability(actor), "runs": [], "history": [],
           "history_count": 0, "history_elsewhere": 0}
    if actor.get("role") == "anonymous" or not actor.get("scope"):
        out["note"] = ("Anonymous read-only: sign in with WorkOS or "
                       "connect GitHub to request sandboxes.")
        return out
    c = _db()
    rows = [dict(r) for r in c.execute(
        "SELECT * FROM sandbox_runs WHERE COALESCE(archived,0)=0 "
        "ORDER BY created DESC LIMIT 200"
    ).fetchall()]
    c.close()
    for run in rows:
        if run_id and run["id"] != run_id:
            continue
        if not _visible(actor, run):
            continue
        run["blockers"] = json.loads(run.get("blockers") or "[]")
        agents = _agents(run["id"])
        c = _db()
        logs = [dict(r) for r in c.execute(
            "SELECT agent_id,ts,line FROM sandbox_logs WHERE run_id=?"
            " ORDER BY id DESC LIMIT 300", (run["id"],)).fetchall()]
        audit = [dict(r) for r in c.execute(
            "SELECT actor,action,detail,ts FROM sandbox_audit"
            " WHERE run_id=? ORDER BY id DESC LIMIT 30",
            (run["id"],)).fetchall()]
        c.close()
        by_agent = {}
        for row in reversed(logs):
            by_agent.setdefault(row["agent_id"], []).append(row["line"])
        for a in agents:
            a["logs"] = by_agent.get(a["id"], [])[-80:]
            try:
                a["artifacts"] = json.loads(a.get("artifacts") or "[]")
            except Exception:
                a["artifacts"] = []
            # Grant references are identifiers, not secrets, but only
            # the run's own scope/admins need to see them.
            if not _visible(actor, run):
                a["grant_ref"] = ""
            a["ttl_left_seconds"] = max(
                0, int((run.get("expires_at") or 0) - time.time())) \
                if run.get("expires_at") else run["ttl_minutes"] * 60
            a["budget_share_usd"] = round(
                run["budget_usd"] / max(1, run["count"]), 2)
        run["estimate_usd"] = run.get("est_cost_usd")
        run["agents"] = agents
        run["audit"] = audit
        if run["status"] in HISTORY_STATUSES:
            out["history"].append(run)
        else:
            out["runs"].append(run)
    out["history_count"] = len(out["history"])
    out["history"] = out["history"][:30]
    # Finished runs this same person requested in a DIFFERENT
    # workspace: history is workspace-scoped for members, so an empty
    # list here must not read as "history vanished" when the runs
    # live under another selected workspace.
    if actor.get("role") != "owner":
        mine = {str(actor.get("actor_id") or ""),
                str(actor.get("email") or ""),
                str(actor.get("github_login") or "")} - {""}
        out["history_elsewhere"] = sum(
            1 for run in rows
            if run["status"] in HISTORY_STATUSES
            and str(run.get("requested_by") or "") in mine
            and run.get("workspace_id") != actor.get("workspace_id"))
    if run_id and not out["runs"] and not out["history"]:
        raise PermissionError("That sandbox run is not in your workspace.")
    return out


def _own_history(actor, run):
    """True only for finished runs in the actor's OWN scope/workspace.

    The platform owner can *see* every workspace's history (he pays
    the Fly bill), but clearing must never archive another user's
    runs: on 2027-01-02 owner "Clear all history" archived all 19
    of Sethmqn's finished runs, leaving his history at 0.
    """
    if actor.get("role") == "owner":
        return run.get("scope") == "owner"
    if actor.get("workspace_id") and run.get("workspace_id"):
        return run["workspace_id"] == actor["workspace_id"]
    return bool(actor.get("scope")) and \
        run.get("scope") == actor.get("scope")


def clear_history(actor):
    """Archive finished runs out of History (admin/owner only).

    Records stay on disk for spend/audit accounting; they simply stop
    being listed. Active/planned/awaiting runs are never touched,
    and neither are other workspaces' runs: clear is scoped to the
    actor's own workspace even for the platform owner, whose
    history *view* spans every workspace.
    """
    if not _can_approve(actor):
        raise PermissionError(
            "Clearing sandbox history needs workspace admin/owner.")
    c = _db()
    rows = [dict(r) for r in c.execute(
        "SELECT * FROM sandbox_runs WHERE COALESCE(archived,0)=0"
    ).fetchall()]
    cleared = 0
    for run in rows:
        if run["status"] in HISTORY_STATUSES and _own_history(actor, run):
            c.execute("UPDATE sandbox_runs SET archived=1, updated=? "
                      "WHERE id=?", (time.time(), run["id"]))
            _audit(c, run["id"], run["scope"], actor.get("actor_id"),
                   "history.cleared", run["status"])
            cleared += 1
    c.commit(); c.close()
    out = payload(actor)
    out["cleared_history"] = cleared
    return out


def act(actor, body):
    if not isinstance(body, dict):
        raise ValueError("JSON body must be an object.")
    action = str(body.get("action") or "")
    if action in ("plan", "request", "create"):
        data = create_plan(actor, body.get("task"), body.get("repo"),
                           body.get("count"), body.get("ttl_minutes"),
                           body.get("budget_usd"))
        # Workspace preference: approval not required -> member plans
        # proceed to the same budget/platform blocker check immediately.
        if not get_preferences(actor)["require_approval"] \
                and data["runs"] and data["runs"][0]["status"] == "planned" \
                and _RANK.get(_ws_role(actor), -1) >= _RANK["member"]:
            return approve(actor, data["runs"][0]["id"], _auto=True)
        return data
    if action in ("save_preferences", "preferences"):
        return save_preferences(actor, body.get("count"),
                                body.get("ttl_minutes"),
                                body.get("budget_usd"),
                                body.get("require_approval"))
    if action in ("approve", "spawn"):
        return approve(actor, body.get("run_id"))
    if action == "reject":
        return reject(actor, body.get("run_id"))
    if action == "pause":
        return pause(actor, body.get("run_id"), body.get("agent_id"))
    if action == "resume":
        return resume(actor, body.get("run_id"), body.get("agent_id"))
    if action in ("stop", "delete", "stop_delete"):
        return stop_delete(actor, body.get("run_id"),
                           body.get("agent_id"))
    if action == "retry":
        return retry(actor, body.get("run_id"), body.get("agent_id"))
    if action == "collect":
        return collect(actor, body.get("run_id"), body.get("agent_id"))
    if action == "merge_review":
        return merge_review(actor, body.get("run_id"), False)
    if action == "merge_approve":
        return merge_review(actor, body.get("run_id"), True)
    if action in ("clear_history", "clear_sandbox_history"):
        return clear_history(actor)
    if action == "status":
        return payload(actor, body.get("run_id"))
    raise ValueError(f"Unknown sandbox action: {action or '(empty)'}")


def summary_text(actor):
    data = payload(actor)
    if not data["runs"] and data.get("history"):
        run = data["history"][0]
        return (f"No active sandbox run. Latest finished run "
                f"{run['id']} ({run['repo']}) is {run['status']} and "
                f"has moved to Sandbox history "
                f"({data['history_count']} finished run(s) there; "
                "diffs/artifacts/audit retained until cleared).")
    if not data["runs"]:
        cap = data["capability"]
        return ("No sandbox runs in your workspace yet. "
                + ("Spawn blockers right now: "
                   + "; ".join(cap["spawn_blockers"])
                   if cap["spawn_blockers"] else
                   "Caps allow spawning after approval."))
    run = data["runs"][0]
    lines = [f"Sandbox run {run['id']} ({run['repo']}): {run['status']}. "
             f"{run['count']} subagent(s), TTL {run['ttl_minutes']}m, "
             f"budget ${run['budget_usd']:.2f}, estimate "
             f"${run['est_cost_usd']:.2f}, spent ${run['spent_usd']:.2f}."]
    for a in run["agents"]:
        lines.append(f"- {a['name']} [{a['branch']}]: {a['status']}"
                     + (f" — {a['error']}" if a.get("error") else "")
                     + (" — diff ready for review" if a.get("diff") else ""))
    if run.get("blockers"):
        lines.append(("Queued: " if run["status"] == "queued"
                      else "Blocked: ") + "; ".join(run["blockers"]))
    lines.append("Source: sandbox orchestrator state on the Sprite disk; "
                 "no sandbox is claimed running unless its resource "
                 "was created.")
    return "\n".join(lines)
