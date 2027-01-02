"""SpriteOps core: persistent repo/issue/PR watcher.

Real path: GitHub REST via a Sprites connector gateway. On a Sprite the
connector credential is held by Fly and injected by the gateway, so no key
ever sits on disk. Locally, set GITHUB_CONNECTOR_URL (gateway base) or
GITHUB_TOKEN (direct api.github.com) in the environment only.
Without either, watches fail honestly: GitHub not connected.
"""
import datetime as _dt, difflib, hashlib, json, os, re, sqlite3, subprocess, time, urllib.error, urllib.parse, urllib.request
from . import brain as _brain, builder as _builder, flycontrol as _fly
from . import boxstore as _box
from . import connectors_real as _real
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("SPRITEOPS_DATA", ROOT / "data"))
DB = DATA / "spriteops.db"
ARTIFACTS = DATA / "artifacts"
SANDBOX = DATA / "sandbox"


def db():
    DATA.mkdir(parents=True, exist_ok=True)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    SANDBOX.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row
    c.executescript("""
    CREATE TABLE IF NOT EXISTS snapshots(id INTEGER PRIMARY KEY, ts REAL, repo TEXT, payload TEXT, digest TEXT);
    CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY, ts REAL, source TEXT, summary TEXT, artifact TEXT);
    CREATE TABLE IF NOT EXISTS artifacts(id INTEGER PRIMARY KEY, ts REAL, kind TEXT, title TEXT, path TEXT, body TEXT);
    CREATE TABLE IF NOT EXISTS watchlist(repo TEXT PRIMARY KEY, added REAL);
    CREATE TABLE IF NOT EXISTS hackathons(repo TEXT PRIMARY KEY, name TEXT, deadline TEXT,
      demo_url TEXT, post_url TEXT, submission_url TEXT, checklist TEXT, next_action TEXT, updated REAL);
    CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts REAL, kind TEXT, detail TEXT, repo TEXT);
    CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS activity(id INTEGER PRIMARY KEY, ts REAL, kind TEXT, detail TEXT, status TEXT);
    CREATE TABLE IF NOT EXISTS builds(id INTEGER PRIMARY KEY, ts REAL, name TEXT, request TEXT, plan TEXT, status TEXT, auto_stop_at REAL, url TEXT);
    CREATE TABLE IF NOT EXISTS workspace_watchlist(
      workspace_id TEXT, repo TEXT, added_by TEXT, added REAL,
      PRIMARY KEY(workspace_id, repo));
    CREATE TABLE IF NOT EXISTS box_archive(id INTEGER PRIMARY KEY, ts REAL,
      artifact_path TEXT, box_id TEXT, name TEXT, size INTEGER, sha256 TEXT);
    CREATE TABLE IF NOT EXISTS workspace_snapshots(
      id INTEGER PRIMARY KEY, ts REAL, workspace_id TEXT, repo TEXT,
      payload TEXT, digest TEXT, thread TEXT);
    CREATE TABLE IF NOT EXISTS workspace_activity(
      id INTEGER PRIMARY KEY, ts REAL, workspace_id TEXT, kind TEXT,
      detail TEXT, status TEXT);
    CREATE TABLE IF NOT EXISTS workspace_artifacts(
      id INTEGER PRIMARY KEY, ts REAL, workspace_id TEXT, scope TEXT,
      kind TEXT, title TEXT, path TEXT, body TEXT, run_id TEXT,
      UNIQUE(workspace_id, kind, run_id));
    CREATE TABLE IF NOT EXISTS workspace_hackathons(
      workspace_id TEXT, repo TEXT, name TEXT, deadline TEXT,
      demo_url TEXT, post_url TEXT, submission_url TEXT, checklist TEXT,
      next_action TEXT, updated REAL, PRIMARY KEY(workspace_id, repo));
    """)
    cols = {r[1] for r in c.execute("PRAGMA table_info(workspace_snapshots)")}
    if "thread" not in cols:
        c.execute("ALTER TABLE workspace_snapshots ADD COLUMN thread TEXT")
        c.commit()
    # One-time tracker correction (2027-01-02 audit): SpriteOps was
    # submitted to Fly.io Hack-mas on 2026-12-31 (public post + form
    # recorded), but the public tracker row still said unsubmitted.
    # Runs once (meta flag), so later owner edits are never overwritten.
    if not c.execute("SELECT 1 FROM meta WHERE "
                     "key='hackmas_submitted_20261231'").fetchone():
        checklist = json.dumps([{"label": x, "done": True} for x in (
            "Code link ready", "Demo recorded", "Description written",
            "Public post published", "Submitted")])
        row = c.execute("SELECT * FROM hackathons WHERE lower(repo)=lower(?)",
                        ("CrypJoHub/spriteops",)).fetchone()
        vals = ("CrypJoHub/spriteops",
                (row["name"] if row and row["name"] else "Fly.io Hack-mas"),
                (row["deadline"] if row and row["deadline"]
                 else "2027-01-02T09:00"),
                (row["demo_url"] if row and row["demo_url"]
                 else "https://spriteops-cal6v.sprites.app"),
                "https://x.com/gregory_festus/status/2138536860506853649",
                (row["submission_url"] if row else ""),
                checklist,
                "Submitted 2026-12-31. Winners announced by 2027-01-07.",
                time.time())
        c.execute("INSERT OR REPLACE INTO hackathons "
                  "VALUES(?,?,?,?,?,?,?,?,?)", vals)
        c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES"
                  "('hackmas_submitted_20261231','1')")
        c.commit()
    return c

_gw = {"ts": 0, "url": None}
def gateway_url():
    """Auto-discover GitHub connector on a Sprite (gateway holds credential)."""
    if os.environ.get("GITHUB_CONNECTOR_URL"):
        return os.environ["GITHUB_CONNECTOR_URL"].rstrip("/")
    if time.time() - _gw["ts"] < 60:
        return _gw["url"]
    _gw["ts"] = time.time(); _gw["url"] = None
    try:
        req = urllib.request.Request(
            "http://sprite.internal/v1/gateway/list?provider=github",
            headers={"User-Agent": "SpriteOps"})
        with urllib.request.urlopen(req, timeout=5) as r:
            data = json.load(r)
        for c in data.get("connections", []):
            if c.get("provider") == "github" and c.get("gateway_base_url"):
                _gw["url"] = c["gateway_base_url"].rstrip("/"); break
    except Exception:
        pass
    return _gw["url"]

_phase = {"name": "sleeping", "detail": "Idle", "ts": time.time(), "repo": None}
_phase_loaded = False
def _load_phase():
    global _phase_loaded
    if _phase_loaded: return
    _phase_loaded = True
    try:
        c = db(); row = c.execute("SELECT value FROM meta WHERE key='phase'").fetchone(); c.close()
        if row:
            saved = json.loads(row[0])
            if saved.get("name") and saved.get("ts"): _phase.update(saved)
    except Exception: pass
AWAKE_TTL = 600  # stay awake 10 min after a wake/talk so status stays truthful
def log_event(kind, detail="", repo=None):
    try:
        c = db()
        last = c.execute("SELECT ts,kind,detail,repo FROM events ORDER BY id DESC LIMIT 1").fetchone()
        if last and (last["kind"], last["detail"], last["repo"]) == (kind, str(detail)[:300], repo) \
                and time.time() - last["ts"] < 60:
            c.close(); return
        c.execute("INSERT INTO events(ts,kind,detail,repo) VALUES(?,?,?,?)",
                  (time.time(), kind, str(detail)[:300], repo))
        c.execute("DELETE FROM events WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT 500)")
        c.commit(); c.close()
    except Exception:
        pass
def log_activity(kind, detail="", status="done"):
    try:
        c=db(); c.execute("INSERT INTO activity(ts,kind,detail,status) VALUES(?,?,?,?)",
                          (time.time(),kind,str(detail)[:500],status))
        c.execute("DELETE FROM activity WHERE id NOT IN (SELECT id FROM activity ORDER BY id DESC LIMIT 500)")
        c.commit(); c.close()
    except Exception: pass
    log_event(kind, detail)

def log_workspace_activity(workspace_id, kind, detail="", status="done"):
    """Record an action in one member workspace only (never owner feed)."""
    if not workspace_id:
        return
    try:
        c=db(); c.execute(
            "INSERT INTO workspace_activity(ts,workspace_id,kind,detail,status)"
            " VALUES(?,?,?,?,?)",
            (time.time(), str(workspace_id), str(kind)[:80],
             str(detail)[:500], str(status)[:30]))
        c.execute("DELETE FROM workspace_activity WHERE workspace_id=? AND id NOT IN "
                  "(SELECT id FROM workspace_activity WHERE workspace_id=? "
                  "ORDER BY id DESC LIMIT 500)",
                  (str(workspace_id), str(workspace_id)))
        c.commit(); c.close()
    except Exception:
        pass

def _sandbox_activity_rows(c, workspace_id=None, scopes=None, owner_view=False, limit=50):
    """Sandbox lifecycle rows for Activity.

    Member view: only that workspace/scope. Owner view: every
    workspace's sandbox lifecycle (owner pays the Fly bill and owns
    the spawn cap, so sandbox usage must be visible in admin
    Activity) -- sandbox rows only, never member ask/watch/digest
    activity. Owner-scope rows are skipped in owner view because
    _record already wrote them to the owner activity table.
    """
    tables = {r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if "sandbox_audit" not in tables or "sandbox_runs" not in tables:
        return []
    scopes = {str(x) for x in (scopes or set()) if x}
    if workspace_id:
        scopes.add(str(workspace_id))
    ws_name = ("(SELECT name FROM workspaces w WHERE w.id=r.workspace_id)"
               if "workspaces" in tables else "NULL")
    if owner_view:
        where, args = "COALESCE(a.scope,'')<>'owner'", ()
    else:
        if not scopes:
            return []
        where = "r.workspace_id=? OR a.scope IN (%s)" % ",".join("?"*len(scopes))
        args = (str(workspace_id or ""), *sorted(scopes))
    rows = []
    for r in c.execute(
            "SELECT a.ts,a.action,a.detail,r.repo,r.status AS run_status,"
            f" {ws_name} AS ws_name FROM sandbox_audit a"
            " LEFT JOIN sandbox_runs r ON r.id=a.run_id"
            f" WHERE {where} ORDER BY a.id DESC LIMIT ?", (*args, limit)):
        status = ("error" if re.search(
            r"block|fail|reject|error",
            f"{r['action']} {r['detail']} {r['run_status']}", re.I)
            else "done")
        detail = " · ".join(x for x in (
            r["ws_name"] if owner_view else None,
            r["repo"], str(r["detail"] or "").strip()) if x)
        rows.append({"ts": float(r["ts"]),
                     "kind": "sandbox " + str(r["action"] or ""),
                     "detail": detail[:500], "status": status})
    return rows

def _owner_activity(c, limit=30):
    rows = [dict(r) for r in c.execute(
        "SELECT * FROM activity ORDER BY id DESC LIMIT ?",
        (limit,)).fetchall()]
    rows += _sandbox_activity_rows(c, owner_view=True, limit=limit)
    rows.sort(key=lambda x: float(x.get("ts") or 0), reverse=True)
    return rows[:limit]

def _workspace_activity(c, workspace_id, scope=None, limit=30):
    """Member activity from explicit logs + existing scoped records.

    The legacy union backfills actions taken before workspace_activity
    existed (Sethmqn watch/scan/digest/sandbox), while every source is
    filtered to this workspace/scope so owner activity cannot leak.
    """
    if not workspace_id and not scope:
        return []
    ws = str(workspace_id or scope)
    scopes = {ws, str(scope or "")}
    scopes.discard("")
    tables = {r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    rows = []
    def add(ts, kind, detail, status="done"):
        try: ts = float(ts)
        except Exception: return
        rows.append({"ts": ts, "kind": str(kind or "activity"),
                     "detail": str(detail or "")[:500],
                     "status": str(status or "done")})
    if "workspace_activity" in tables:
        for r in c.execute(
                "SELECT ts,kind,detail,status FROM workspace_activity "
                "WHERE workspace_id IN (%s) ORDER BY id DESC LIMIT 100"
                % ",".join("?" * len(scopes)), tuple(scopes)):
            add(r["ts"], r["kind"], r["detail"], r["status"])
    for r in c.execute(
            "SELECT ts,repo,payload FROM workspace_snapshots "
            "WHERE workspace_id=? ORDER BY id DESC LIMIT 50", (ws,)):
        try: items = json.loads(r["payload"] or "[]")
        except Exception: items = []
        open_n = sum(1 for i in items if isinstance(i, dict)
                     and i.get("state") == "open")
        add(r["ts"], "scan",
            f"{r['repo']} checked · digest saved · {open_n} open issue/PR(s)")
    for r in c.execute(
            "SELECT repo,added FROM workspace_watchlist "
            "WHERE workspace_id=? ORDER BY added DESC LIMIT 50", (ws,)):
        add(r["added"], "watch", f"Now watching {r['repo']}")
    if "workspace_audit" in tables:
        for r in c.execute(
                "SELECT ts,action,detail FROM workspace_audit "
                "WHERE workspace_id=? ORDER BY id DESC LIMIT 50", (ws,)):
            if r["action"] == "watch.added":
                continue  # watchlist row above is the same event
            add(r["ts"], r["action"], r["detail"])
    for r in _sandbox_activity_rows(c, ws, scopes):
        add(r["ts"], r["kind"], r["detail"], r["status"])
    rows.sort(key=lambda x: x["ts"], reverse=True)
    seen, out = set(), []
    for r in rows:
        key = (round(r["ts"], 3), r["kind"], r["detail"])
        if key in seen: continue
        seen.add(key); out.append(r)
        if len(out) >= limit: break
    return out

def activity_feed(limit=50, actor=None):
    try: auto_stop_due()  # TTL enforcement on wake/read, sprite sleeps otherwise
    except Exception: pass
    try:
        from . import sandboxes as _sbx
        _sbx.reap_due()  # sandbox TTL/budget hard-stop on read
    except Exception: pass
    role=(actor or {}).get("role") or "anonymous"
    c=db()
    if role=="owner":
        rows=_owner_activity(c, limit)
        builds=[dict(r) for r in c.execute("SELECT * FROM builds ORDER BY id DESC LIMIT 20").fetchall()]
    elif role=="member":
        rows=_workspace_activity(
            c, (actor or {}).get("workspace_id") or (actor or {}).get("scope"),
            (actor or {}).get("scope"), limit)
        builds=[]
    else:
        rows=[]; builds=[]
    c.close()
    for b in builds:
        try: b["plan"]=json.loads(b["plan"] or "{}")
        except Exception: b["plan"]={}
    return {"activity":rows,"builds":builds,"brain":brain_status(),
            "caps":({"agent_plan":_builder.AGENT_PLAN,"build_budget_usd":_builder.budget_usd(),
                    "ttl_hours":_builder.ttl_hours(),"llm_spend_cap_usd":_brain.spend_cap()}
                    if role=="owner" else {"approval_required":True})}

def brain_status():
    gw=None
    for c in gateway_list().get("connections",[]):
        if c.get("provider")=="openrouter" and c.get("gateway_base_url"):
            gw=c["gateway_base_url"]; break
    return _brain.status(gw)

def _llm_spend():
    try:
        c=db(); row=c.execute("SELECT value FROM meta WHERE key='llm_spend_usd'").fetchone(); c.close()
        return float(row[0]) if row else 0.0
    except Exception: return 0.0

def _add_llm_spend(cost):
    if not cost: return
    c=db(); c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('llm_spend_usd',?)",
                      (str(_llm_spend()+cost),)); c.commit(); c.close()

def fmt_usd(v):
    if v is None: return "unavailable"
    v=float(v)
    if v == 0: return "$0.0000"
    if abs(v) < 0.01: return f"${v:.4f}"
    return f"${v:.2f}"


def spend_summary(actor=None):
    """Source-labelled spend. Fly month billing is not readable
    in-Sprite, so unavailable -- never a fake $0.00."""
    role=(actor or {}).get("role") or "anonymous"
    sandbox=None
    if actor and role != "anonymous":
        try:
            from . import sandboxes as _sbx
            sandbox=_sbx.spend_total(actor)
        except Exception:
            sandbox=None
    model=_llm_spend() if role=="owner" else None
    return {"role":role,
            "model_usd":model,"model_label":"Model/builder spend",
            "sandbox_usd":sandbox,"sandbox_label":"Sandbox metered spend",
            "fly_month_usd":None,"fly_month_label":"Fly usage this month",
            "fly_month_note":"Fly dashboard (not readable in-Sprite)",
            "note":("Sub-cent sandbox metering is shown to 4 decimals; "
                    "Fly month usage is separate and unavailable here, "
                    "not zero.")}


def set_phase(name, detail="", repo=None):
    _load_phase()
    changed = (_phase["name"], _phase["detail"], _phase["repo"]) != (name, detail, repo)
    _phase.update(name=name, detail=detail, ts=time.time(), repo=repo)
    try:
        c = db(); c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('phase',?)",
                            (json.dumps(_phase),)); c.commit(); c.close()
    except Exception: pass
    if changed:
        log_event(name, detail, repo)
    return dict(_phase)
def phase():
    _load_phase()
    # Any non-sleeping phase goes stale: a crashed scan must not leave
    # her "searching" forever.
    age = time.time() - _phase["ts"]
    if _phase["name"] in ("searching", "writing", "waking", "repro") and age > 150:
        # A working phase this old is a hung/abandoned request, not "live".
        set_phase("error", "That request timed out. Ask me again.")
    elif _phase["name"] in ("done", "error") and age > 120:
        set_phase("awake", "Awake · ready")
    elif _phase["name"] != "sleeping" and age > AWAKE_TTL:
        set_phase("sleeping", "Idle")
    return dict(_phase)

def public_phase(actor=None):
    ph = phase()
    if actor and actor.get("role") == "owner":
        return ph
    return {"name": ph.get("name"), "detail": "Idle" if ph.get("name") == "sleeping" else "Working",
            "ts": ph.get("ts"), "repo": None}

_REPO_RE = re.compile(r"[\w.-]+/[\w.-]+")

def normalize_repo(value):
    """Parse owner/name from a raw value or a dropdown label.

    Accepts 'owner/name', 'owner/name \u00b7 0 open',
    'owner/name \u00b7 private \u00b7 3 open', GitHub URLs and
    surrounding quotes/punctuation. Returns '' when no valid
    owner/name is present. Every repo entry surface must run
    user-supplied values through here so a display label can
    never fail owner/name validation or be stored verbatim.
    """
    if not isinstance(value, str):
        return ""
    v = value.strip().strip("\"'`<>")
    v = re.sub(r"^(?:https?://)?(?:www\.)?github\.com/", "", v, flags=re.I)
    # Dropdown labels append ' \u00b7 private' / ' \u00b7 N open'; also
    # tolerate 'owner/name (private)' and trailing prose.
    v = re.split(r"[\s\u00b7\u2022|()\[\],;]", v, maxsplit=1)[0]
    v = v.strip().strip("\"'`<>").rstrip(".")
    if v.lower().endswith(".git"):
        v = v[:-4]
    return v if _REPO_RE.fullmatch(v) else ""

def connector_mode():
    if gateway_url(): return "sprites-connector"
    if os.environ.get("GITHUB_TOKEN"): return "github-token-env"
    return "not-connected"

def fetch_repo(repo):
    """Issues+PRs for owner/name. Real API when connector/token present."""
    repo = normalize_repo(repo)
    if not repo:
        raise ValueError("repo must be owner/name")
    mode = connector_mode()
    if mode == "not-connected":
        raise RuntimeError("GitHub not connected. Connect GitHub to run a real watch.")
    base = gateway_url() or "https://api.github.com"
    req = urllib.request.Request(
        f"{base}/repos/{repo}/issues?state=all&per_page=50&sort=updated",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "SpriteOps",
                 **({"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}"}
                    if os.environ.get("GITHUB_TOKEN") and mode == "github-token-env" else {})})
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = json.load(r)
    return [{"repo": repo, "kind": "pr" if "pull_request" in i else "issue",
             "number": i["number"], "title": i["title"], "state": i["state"],
             "labels": [l["name"] for l in i.get("labels", [])],
             "author": (i.get("user") or {}).get("login", "?"),
             "updated_at": i["updated_at"], "url": i["html_url"], "demo": False}
            for i in raw]

def _key(i): return f"{i['repo']}#{i['number']}"
def _sig(i): return hashlib.sha256(json.dumps(
    {k: i[k] for k in ("title", "state", "labels", "updated_at")}, sort_keys=True
).encode()).hexdigest()[:12]

def diff_items(old, new):
    oldm, newm = {_key(i): i for i in old}, {_key(i): i for i in new}
    return {
        "new": [newm[k] for k in newm if k not in oldm],
        "changed": [newm[k] for k in newm if k in oldm and _sig(newm[k]) != _sig(oldm[k])],
        "closed": [newm[k] for k in newm if k in oldm and oldm[k]["state"] == "open"
                   and newm[k]["state"] == "closed"],
        "gone": [oldm[k] for k in oldm if k not in newm],
    }

def make_digest(repo, items, diff, mode):
    lines = [f"# SpriteOps digest — {repo}",
             f"Source: {mode}",
             f"Open: {sum(i['state']=='open' for i in items)} · Total tracked: {len(items)}", ""]
    for name in ("new", "changed", "closed", "gone"):
        if diff[name]:
            lines.append(f"## {name.capitalize()}")
            lines += [f"- [{i['kind']} #{i['number']}] {i['title']} ({i['state']}) {i['url']}"
                      for i in diff[name]] + [""]
    if not any(diff.values()):
        lines.append("No issue/PR changes since last wake. (This digest does not measure commits or live deploys.) Back to sleep.")
    return "\n".join(lines)

def make_thread(repo, diff):
    n = sum(len(v) for v in diff.values())
    posts = [f"SpriteOps woke up, checked {repo} issues/PRs, found {n} issue/PR change(s), saved the artifacts, went back to sleep. 🧦"]
    for name in ("new", "changed", "closed"):
        for i in diff[name][:4]:
            posts.append(f"{name}: {i['kind']} #{i['number']} — {i['title']}\n{i['url']}")
    posts.append("State lives on the Sprite disk. Credentials never do. #Hackmas @flydotio")
    return posts

def save_artifact(kind, title, body, log=False):
    c = db(); ts = time.time()
    path = ARTIFACTS / f"{int(ts)}-{kind}-{re.sub(r'[^a-z0-9]+','-',title.lower())[:40]}.md"
    path.write_text(body)
    c.execute("INSERT INTO artifacts(ts,kind,title,path,body) VALUES(?,?,?,?,?)",
              (ts, kind, title, str(path), body)); c.commit(); c.close()
    if log: log_event("artifact", f"{kind} saved: {title}")
    if kind in ("digest", "submission-draft", "patch-draft",
                "connector-status", "repo-report"):
        import threading
        threading.Thread(target=_archive_to_box,
                         args=(str(path), path.name, body),
                         daemon=True).start()
    return str(path)

def save_workspace_artifact(actor, kind, title, body, run_id=None):
    """Persist a member artifact in its own workspace.

    Sandbox merge reviews used to return an ephemeral dict for
    members: the diff existed in the response, then Artifacts and
    totals showed nothing. Store it scoped, idempotently per run.
    """
    a = _connector_actor(actor)
    ws = a.get("workspace_id") or a.get("scope")
    if a["role"] != "member" or not ws:
        raise PermissionError("Sign in to save workspace artifacts.")
    ts = time.time()
    path = f"workspace/{ws}/{kind}-{run_id or int(ts)}.md"
    c = db()
    c.execute(
        "INSERT INTO workspace_artifacts"
        "(ts,workspace_id,scope,kind,title,path,body,run_id) "
        "VALUES(?,?,?,?,?,?,?,?) "
        "ON CONFLICT(workspace_id,kind,run_id) DO UPDATE SET "
        "ts=excluded.ts,title=excluded.title,path=excluded.path,"
        "body=excluded.body",
        (ts, str(ws), a.get("scope"), kind, title, path, body,
         str(run_id or "")))
    c.commit(); c.close()
    return {"ts": ts, "kind": kind, "title": title, "path": path,
            "body": body, "scope": "workspace", "run_id": run_id}


def _archive_to_box(artifact_path, name, body):
    """Best-effort Box archive; failure never breaks the local save."""
    try:
        up = _box.upload(name, body)
        c = db()
        c.execute("INSERT INTO box_archive(ts,artifact_path,box_id,name,size,"
                  "sha256) VALUES(?,?,?,?,?,?)",
                  (time.time(), artifact_path, str(up["id"]), up["name"],
                   up["size"], up["sha256"]))
        c.commit(); c.close()
        log_activity("box-archive", f"Archived {up['name']} to Box "
                     f"({up['size']} bytes)", "done")
        return up
    except Exception as e:
        log_activity("box-archive", f"Box archive failed: {str(e)[:200]}",
                     "error")
        return {"error": str(e)[:240]}

def _connector_actor(actor=None, user=None):
    """Normalize caller for connector visibility. Fail closed: no actor
    and no per-user GitHub session means anonymous, never owner."""
    actor = actor if isinstance(actor, dict) else {}
    gh = actor.get("github") if isinstance(actor.get("github"), dict) else user
    workos = actor.get("workos") if isinstance(actor.get("workos"), dict) else None
    # Identity binding (defense in depth behind server._actor): a
    # WorkOS identity and a GitHub session that disagree on owner-ness
    # are different sign-ins sharing a browser. The GitHub session
    # must not surface inside that workspace, in either direction.
    if workos and gh and _fly.is_owner(gh) != _fly.is_admin(None, workos):
        gh = None
    role = actor.get("role")
    if role not in ("owner", "member", "anonymous"):
        if workos and _fly.is_admin(None, workos):
            role = "owner"
        elif gh and _fly.is_owner(gh) and not workos:
            role = "owner"
        elif gh or workos or actor.get("workspace_id"):
            role = "member"
        else:
            role = "anonymous"
    if role != "owner" and gh and _fly.is_owner(gh):
        # Owner GitHub identity is only visible/usable in owner scope;
        # a member/anonymous actor carrying it is a leftover session.
        gh = None
    scope = actor.get("scope")
    if role != "owner" and scope == "owner":
        scope = None  # stale owner scope must not follow a member actor
    if actor.get("workspace_id"):
        scope = "ws:" + str(actor["workspace_id"])
    elif not scope and isinstance(actor.get("workos"), dict) and actor["workos"].get("id"):
        scope = "workos:" + str(actor["workos"]["id"])
    elif scope and ":" not in str(scope):
        scope = "ws:" + str(scope)
    elif not scope and gh and gh.get("login"):
        scope = "gh:" + str(gh["login"])
    if role == "owner":
        scope = "owner"
    login = (gh or {}).get("login") or ""
    if not login:
        claimed = actor.get("github_login") or ""
        if role == "owner" or claimed.lower() != _fly.OWNER.lower():
            login = claimed
    return {"role": role, "github": gh, "workos": actor.get("workos"),
            "workspace_id": actor.get("workspace_id"), "scope": scope,
            "github_login": login}

def box_oauth_configured():
    return bool(os.environ.get("BOX_OAUTH_CLIENT_ID")
                and os.environ.get("BOX_OAUTH_CLIENT_SECRET") and _secret_key())

def _box_connections_db():
    c = db()
    c.execute("""CREATE TABLE IF NOT EXISTS box_connections(
      scope TEXT PRIMARY KEY, account TEXT, token TEXT, refresh_token TEXT,
      expires REAL, added REAL)""")
    return c

def save_box_connection(scope, account, token, refresh_token=None, expires_in=None):
    if not scope or scope == "owner":
        raise ValueError("per-user Box connection needs a user/workspace scope")
    c = _box_connections_db()
    c.execute("INSERT OR REPLACE INTO box_connections VALUES(?,?,?,?,?,?)",
              (scope, account, _enc(token),
               _enc(refresh_token) if refresh_token else None,
               time.time() + float(expires_in) if expires_in else None,
               time.time()))
    c.commit(); c.close()

def box_connection(scope):
    if not scope or scope == "owner":
        return None
    c = _box_connections_db()
    row = c.execute("SELECT * FROM box_connections WHERE scope=?",
                    (scope,)).fetchone(); c.close()
    if not row:
        return None
    try:
        return {"account": row["account"], "token": _dec(row["token"]),
                "refresh_token": _dec(row["refresh_token"]) if row["refresh_token"] else None,
                "expires": row["expires"]}
    except Exception:
        return None

def _connector_connections_db():
    c = db()
    c.execute("""CREATE TABLE IF NOT EXISTS connector_connections(
      scope TEXT, provider TEXT, account TEXT, token TEXT,
      refresh_token TEXT, expires REAL, added REAL,
      PRIMARY KEY(scope, provider))""")
    return c

def save_connector_connection(scope, provider, account, token=None,
                              refresh_token=None, expires_in=None):
    if not scope or scope == "owner" or not provider:
        raise ValueError("per-user connector needs user/workspace scope")
    c = _connector_connections_db()
    c.execute("INSERT OR REPLACE INTO connector_connections VALUES(?,?,?,?,?,?,?)",
              (scope, provider, account, _enc(token) if token else None,
               _enc(refresh_token) if refresh_token else None,
               time.time() + float(expires_in) if expires_in else None,
               time.time()))
    c.commit(); c.close()

def connector_connections(scope):
    """Own connections only, keyed provider -> public status (no tokens)."""
    if not scope or scope == "owner":
        return {}
    c = _connector_connections_db()
    rows = c.execute("SELECT provider,account,expires FROM "
                     "connector_connections WHERE scope=?", (scope,)).fetchall()
    c.close()
    out = {r["provider"]: {"account": r["account"], "expires": r["expires"]}
           for r in rows}
    box = box_connection(scope)
    if box:
        out["box"] = {"account": box["account"], "expires": box.get("expires")}
    return out

def disconnect_connector(scope, provider):
    if not scope or scope == "owner":
        return False
    if provider == "box":
        return disconnect_box(scope)
    c = _connector_connections_db()
    cur = c.execute("DELETE FROM connector_connections WHERE scope=? AND provider=?",
                    (scope, provider))
    c.commit(); c.close(); return cur.rowcount > 0

def github_connection(scope):
    """Workspace-bound GitHub OAuth (like Box): survives cookie loss,
    service restarts and deploys. Token encrypted, never returned
    to the browser. Owner scope never stored/restored here."""
    if not scope or scope == "owner":
        return None
    c = _connector_connections_db()
    row = c.execute("SELECT account,token FROM connector_connections "
                    "WHERE scope=? AND provider='github'", (scope,)).fetchone()
    c.close()
    if not row or not row["token"]:
        return None
    try:
        return {"login": row["account"], "token": _dec(row["token"])}
    except Exception:
        return None

def save_github_connection(scope, login, token):
    if not scope or scope == "owner" or not login or not token:
        return False
    if login.lower() == _fly.OWNER.lower():
        return False  # owner GitHub never binds to a member workspace
    save_connector_connection(scope, "github", login, token)
    return True

def disconnect_github(login=None, sid=None, actor_id=None, scope=None,
                      workspace_id=None):
    """Disconnect GitHub for real: session/user row AND every
    workspace-bound copy for workspaces this actor belongs to, so a
    later request (or workspace switch) cannot resurrect it from the
    encrypted connector_connections binding. Other users' bindings
    for a same-named account in workspaces this actor is not in are
    untouched. Returns True if anything was deleted."""
    deleted = False
    if sid:
        try: deleted = bool(disconnect(sid)) or deleted
        except Exception: pass
    if login:
        # Bound identity (session or workspace binding) disconnecting
        # its own GitHub: remove the session/user rows by login too,
        # so a returning cookie cannot resurrect the binding.
        try:
            c = _users_db()
            cur = c.execute("DELETE FROM sessions WHERE login=?",
                            (str(login),))
            deleted = bool(cur.rowcount) or deleted
            cur = c.execute("DELETE FROM users WHERE login=?",
                            (str(login),))
            deleted = bool(cur.rowcount) or deleted
            c.commit(); c.close()
        except Exception:
            pass
    scopes = set()
    if scope and scope != "owner":
        scopes.add(str(scope) if ":" in str(scope) else "ws:" + str(scope))
    if workspace_id:
        scopes.add("ws:" + str(workspace_id))
    if login:
        scopes.add("gh:" + str(login))
    if actor_id:
        try:
            c = db()
            tables = {r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if "workspace_members" in tables:
                for r in c.execute(
                        "SELECT workspace_id FROM workspace_members "
                        "WHERE user_id=?", (str(actor_id),)):
                    scopes.add("ws:" + str(r[0]))
            c.close()
        except Exception:
            pass
    for sc in scopes:
        try: deleted = bool(disconnect_connector(sc, "github")) or deleted
        except Exception: pass
    return deleted


def connect_api_key(scope, provider, key):
    """Validate the user's OWN key live, then store encrypted per scope."""
    account = _real.validate_api_key(provider, key)
    save_connector_connection(scope, provider, account, key)
    return {"connected": True, "provider": provider, "account": account}

def disconnect_box(scope):
    if not scope or scope == "owner":
        return False
    c = _box_connections_db()
    cur = c.execute("DELETE FROM box_connections WHERE scope=?", (scope,))
    c.commit(); c.close(); return cur.rowcount > 0

def _refresh_box(scope, conn):
    """Refresh an expired per-user Box token with its refresh token."""
    if not conn or not conn.get("refresh_token") or not box_oauth_configured():
        return conn
    if conn.get("expires") and conn["expires"] > time.time() + 60:
        return conn
    try:
        data = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": conn["refresh_token"],
            "client_id": os.environ["BOX_OAUTH_CLIENT_ID"],
            "client_secret": os.environ["BOX_OAUTH_CLIENT_SECRET"]}).encode()
        req = urllib.request.Request("https://api.box.com/oauth2/token", data=data,
            headers={"Accept": "application/json", "User-Agent": "SpriteOps"})
        with urllib.request.urlopen(req, timeout=5) as r:
            tok = json.load(r)
        if tok.get("access_token"):
            save_box_connection(scope, conn["account"], tok["access_token"],
                                tok.get("refresh_token") or conn["refresh_token"],
                                tok.get("expires_in"))
            save_connector_connection(scope, "box", conn["account"],
                                      tok["access_token"],
                                      tok.get("refresh_token") or conn["refresh_token"],
                                      tok.get("expires_in"))
            return box_connection(scope)
    except Exception:
        pass
    return conn

def box_status(actor=None):
    a = _connector_actor(actor)
    if a["role"] != "owner":
        own = _refresh_box(a["scope"], box_connection(a["scope"])) if a["role"] == "member" else None
        if own:
            archived = []
            try:
                c = _workspace_box_db()
                archived = [dict(r) for r in c.execute(
                    "SELECT ts,name,size,sha256,box_id FROM "
                    "workspace_box_archive WHERE scope=? "
                    "ORDER BY id DESC LIMIT 10", (a["scope"],)).fetchall()]
                c.close()
            except Exception:
                archived = []
            return {"connected": True, "provider": "box", "scope": "user",
                    "account": own["account"], "folder": _box.FOLDER_NAME,
                    "file_count": None, "token_on_sprite": True,
                    "archived": archived,
                    "via": "your Box OAuth connection for this workspace"}
        return {"connected": False, "provider": "box", "scope": a["role"],
                "account": None, "file_count": None, "token_on_sprite": False,
                "oauth_configured": box_oauth_configured(),
                "note": ("Connect your own Box for this workspace."
                         if a["role"] == "member" else
                         "Sign in, then connect your own Box.")}
    st = _box.status(); st["scope"] = "owner"
    try:
        c = db()
        rows = [dict(r) for r in c.execute(
            "SELECT ts,name,size,sha256,box_id FROM box_archive "
            "ORDER BY id DESC LIMIT 10").fetchall()]
        c.close()
        st["archived"] = rows
    except Exception:
        st["archived"] = []
    return st

def _workspace_box_db():
    c = db()
    c.execute("""CREATE TABLE IF NOT EXISTS workspace_box_archive(
      id INTEGER PRIMARY KEY, ts REAL, scope TEXT, workspace_id TEXT,
      box_id TEXT, name TEXT, size INTEGER, sha256 TEXT)""")
    return c


def _member_box_conn(actor):
    a = _connector_actor(actor)
    if a["role"] != "member":
        raise PermissionError("Connect your own Box for this workspace first.")
    conn = _refresh_box(a["scope"], box_connection(a["scope"]))
    if not conn or not conn.get("token"):
        raise RuntimeError(
            "Your Box is not connected for this workspace. Connect it "
            "on Connectors, then archive. The owner's Box is never used.")
    return a, conn


def _box_api(token, method, url, body=None, ctype=None, timeout=30):
    """Direct Box API with the member's OWN OAuth token only."""
    headers = {"Authorization": f"Bearer {token}", "User-Agent": "SpriteOps"}
    if ctype:
        headers["Content-Type"] = ctype
    req = urllib.request.Request(url, data=body, method=method,
                                 headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(
            f"Box {method} failed (HTTP {e.code}). Reconnect your Box "
            "on Connectors, then try again.") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"Box could not connect ({e.reason}).") from None


def _member_box_folder(token):
    raw = _box_api(token, "GET",
                   "https://api.box.com/2.0/folders/0/items?limit=100"
                   "&fields=id,name,type")
    for e in json.loads(raw or b"{}").get("entries", []):
        if e.get("type") == "folder" and e.get("name") == _box.FOLDER_NAME:
            return str(e["id"])
    try:
        raw = _box_api(token, "POST", "https://api.box.com/2.0/folders",
                       json.dumps({"name": _box.FOLDER_NAME,
                                   "parent": {"id": "0"}}).encode(),
                       "application/json")
        return str(json.loads(raw)["id"])
    except RuntimeError:
        raw = _box_api(token, "GET",
                       "https://api.box.com/2.0/folders/0/items?limit=100"
                       "&fields=id,name,type")
        for e in json.loads(raw or b"{}").get("entries", []):
            if e.get("type") == "folder" and e.get("name") == _box.FOLDER_NAME:
                return str(e["id"])
        raise


def _member_box_upload(token, name, content):
    import uuid as _uuid
    if isinstance(content, str):
        content = content.encode()
    folder_id = _member_box_folder(token)
    safe = re.sub(r"[^\w.\- ]+", "-", name)[:180] or "spriteops.md"
    boundary = "spriteops" + _uuid.uuid4().hex
    attrs = json.dumps({"name": safe, "parent": {"id": folder_id}})
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"attributes\""
        f"\r\n\r\n{attrs}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
        f"filename=\"{safe}\"\r\nContent-Type: text/markdown\r\n\r\n"
    ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
    raw = _box_api(token, "POST",
                   "https://upload.box.com/api/2.0/files/content", body,
                   f"multipart/form-data; boundary={boundary}", timeout=60)
    entries = json.loads(raw or b"{}").get("entries", [])
    if not entries:
        raise RuntimeError("Box upload returned no file entry")
    e = entries[0]
    return {"id": e.get("id"), "name": e.get("name") or safe,
            "size": e.get("size", len(content)),
            "sha256": hashlib.sha256(content).hexdigest(),
            "folder_id": folder_id}


def _member_box_archive(actor, name, body):
    a, conn = _member_box_conn(actor)
    up = _member_box_upload(conn["token"], name, body)
    c = _workspace_box_db()
    c.execute("INSERT INTO workspace_box_archive"
              "(ts,scope,workspace_id,box_id,name,size,sha256) "
              "VALUES(?,?,?,?,?,?,?)",
              (time.time(), a["scope"], a.get("workspace_id"),
               str(up["id"]), up["name"], up["size"], up["sha256"]))
    c.commit(); c.close()
    log_workspace_activity(a.get("workspace_id") or a["scope"],
                           "box-archive",
                           f"Archived {up['name']} to your Box "
                           f"({up['size']} bytes)")
    return {**up, "scope": "workspace", "account": conn["account"]}


def box_archive_latest(actor=None):
    a = _connector_actor(actor) if actor else {"role": "owner"}
    if a["role"] == "member":
        ws = a.get("workspace_id") or a.get("scope")
        c = db()
        row = c.execute(
            "SELECT id,repo,digest,thread FROM workspace_snapshots "
            "WHERE workspace_id=? ORDER BY id DESC LIMIT 1",
            (ws,)).fetchone(); c.close()
        if not row:
            return {"error": "no workspace digest to archive yet — "
                             "run a watch first"}
        try: thread = json.loads(row["thread"] or "[]")
        except Exception: thread = []
        body = (row["digest"] or "") + (
            "\n\n## Draft thread\n" + "\n\n---\n".join(thread)
            if thread else "")
        name = (f"spriteops-{row['repo'].replace('/', '-')}-"
                f"digest-{row['id']}.md")
        return _member_box_archive(actor, name, body)
    if a["role"] != "owner":
        raise PermissionError("Sign in and connect your own Box first.")
    c = db()
    row = c.execute("SELECT path,body FROM artifacts ORDER BY id DESC "
                    "LIMIT 1").fetchone(); c.close()
    if not row:
        return {"error": "no artifact to archive yet"}
    return _archive_to_box(row["path"], Path(row["path"]).name, row["body"])

def box_roundtrip(actor=None):
    a = _connector_actor(actor) if actor else {"role": "owner"}
    if a["role"] == "member":
        _, conn = _member_box_conn(actor)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
        body = (f"# SpriteOps Box proof\nArchived {stamp} to your own "
                "Box for this workspace.\n")
        up = _member_box_archive(
            actor, f"spriteops-box-proof-{int(time.time())}.md", body)
        raw = _box_api(conn["token"], "GET",
                       f"https://api.box.com/2.0/folders/{up['folder_id']}"
                       "/items?limit=100&fields=id,name,type,size")
        listed = [e for e in json.loads(raw or b"{}").get("entries", [])
                  if str(e.get("id")) == str(up["id"])]
        got = _box_api(conn["token"], "GET",
                       f"https://api.box.com/2.0/files/{up['id']}/content",
                       timeout=60).decode("utf-8", "replace")
        return {"uploaded": up, "listed": bool(listed),
                "download_matches": got == body,
                "download_sha256": hashlib.sha256(got.encode()).hexdigest(),
                "scope": "workspace"}
    if a["role"] != "owner":
        raise PermissionError("Sign in and connect your own Box first.")
    r = _box.roundtrip()
    log_activity("box-proof",
                 f"Box roundtrip {r['uploaded']['name']} listed="
                 f"{r['listed']} download_matches={r['download_matches']}",
                 "done" if r["listed"] and r["download_matches"] else "error")
    return r

def watch(repo, source="schedule"):
    """One wake cycle: fetch, diff vs last snapshot, persist, digest."""
    repo = normalize_repo(repo)
    if not repo:
        raise ValueError("repo must be owner/name")
    if not isinstance(source, str): source = "manual"
    set_phase("waking", "Sprite resuming", repo)
    try:
        return _watch(repo, source)
    except Exception as e:
        c = db(); c.execute("INSERT INTO runs(ts,source,summary,artifact) VALUES(?,?,?,?)",
              (time.time(), source, f"{repo}: FAILED — {str(e)[:140]}", "")); c.commit(); c.close()
        set_phase("error", str(e)[:160], repo); raise

def _watch(repo, source="schedule"):
    mode = connector_mode()
    set_phase("searching", f"Checking {repo} via {mode}", repo)
    items = fetch_repo(repo); c = db()
    row = c.execute("SELECT payload FROM snapshots WHERE repo=? ORDER BY id DESC LIMIT 1",
                    (repo,)).fetchone()
    old = json.loads(row["payload"]) if row else []
    diff = diff_items(old, items)
    set_phase("writing", "Writing digest and draft thread", repo)
    digest = make_digest(repo, items, diff, mode)
    thread = make_thread(repo, diff)
    c.execute("INSERT INTO snapshots(ts,repo,payload,digest) VALUES(?,?,?,?)",
              (time.time(), repo, json.dumps(items), digest)); c.commit(); c.close()
    art = save_artifact("digest", repo, digest + "\n\n## Draft thread\n" +
                        "\n\n---\n".join(thread))
    c = db()
    c.execute("INSERT INTO runs(ts,source,summary,artifact) VALUES(?,?,?,?)",
              (time.time(), source,
               f"{repo}: {sum(len(v) for v in diff.values())} issue/PR change(s) via {mode}", art))
    c.commit(); c.close()
    set_phase("done", f"Awake. Last run done, {sum(len(v) for v in diff.values())} issue/PR change(s), artifact saved", repo)
    result = {"repo": repo, "mode": mode, "items": items, "diff": diff,
            "digest": digest, "thread": thread, "artifact": art, "phase": phase()}
    try:
        fr = maybe_start_flow(repo, source, result)
        if fr: result["flow"] = fr
    except Exception as e:
        result["flow_error"] = str(e)[:200]
    return result

def fetch_repo_as(repo, user):
    """Issues+PRs using only this user's GitHub token. Never gateway."""
    repo = normalize_repo(repo)
    if not repo:
        raise ValueError("No repo selected yet. Add one on Watchlist as "
                         "owner/name, then regenerate the digest.")
    if not user or not user.get("token"):
        raise RuntimeError("Connect your own GitHub to run a watch for your workspace.")
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/issues?state=all&per_page=50&sort=updated",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "SpriteOps",
                 "Authorization": f"Bearer {user['token']}"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = json.load(r)
    except urllib.error.HTTPError as e:
        # A member's stale/foreign selected repo must read as a repo
        # problem they can fix, not a raw "HTTP Error 404".
        if e.code == 404:
            raise RuntimeError(
                f"GitHub repo {repo} was not found, or your connected "
                "GitHub can't access it. Pick one of your repos on "
                "Watchlist, then regenerate.") from None
        if e.code in (401, 403):
            raise RuntimeError(
                f"GitHub refused {repo} (HTTP {e.code}: sign-in expired "
                "or rate limit). Reconnect your GitHub on Connectors, "
                "then regenerate.") from None
        raise RuntimeError(f"GitHub check for {repo} failed "
                           f"(HTTP {e.code}). Try again in a minute.") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"GitHub check for {repo} could not connect "
                           f"({e.reason}). Try again in a minute.") from None
    if not isinstance(raw, list):
        raise RuntimeError(f"GitHub returned an unexpected reply for {repo}. "
                           "Try again in a minute.")
    return [{"repo": repo, "kind": "pr" if "pull_request" in i else "issue",
             "number": i["number"], "title": i["title"], "state": i["state"],
             "labels": [l["name"] for l in i.get("labels", [])],
             "author": (i.get("user") or {}).get("login", "?"),
             "updated_at": i["updated_at"], "url": i["html_url"], "demo": False}
            for i in raw]

def workspace_watch(repo, workspace_id, user, source="manual"):
    """Manual Wake for a member: own GitHub, own snapshot, own digest.
    No owner gateway, global watchlist, artifacts, Box, or activity."""
    if not workspace_id:
        raise PermissionError("Sign in for your own workspace before Manual Wake.")
    repo = normalize_repo(repo)
    items = fetch_repo_as(repo, user)
    c = db()
    row = c.execute("SELECT payload FROM workspace_snapshots "
                    "WHERE workspace_id=? AND repo=? ORDER BY id DESC LIMIT 1",
                    (workspace_id, repo)).fetchone()
    old = json.loads(row["payload"]) if row else []
    diff = diff_items(old, items)
    digest = make_digest(repo, items, diff,
                         f"your connected GitHub ({user.get('login','you')})")
    thread = make_thread(repo, diff)
    cur = c.execute("INSERT INTO workspace_snapshots"
              "(ts,workspace_id,repo,payload,digest,thread) "
              "VALUES(?,?,?,?,?,?)", (time.time(), workspace_id, repo,
                                      json.dumps(items), digest,
                                      json.dumps(thread)))
    snap_id = cur.lastrowid
    c.execute("INSERT OR IGNORE INTO workspace_watchlist VALUES(?,?,?,?)",
              (workspace_id, repo, user.get("login") or "", time.time()))
    c.commit(); c.close()
    return {"repo": repo, "mode": "own-github", "items": items, "diff": diff,
            "digest": digest, "thread": thread,
            "artifact": f"workspace/{repo}/digest-{snap_id}.md",
            "artifact_kind": "digest", "digest_saved": True,
            "snapshot_id": snap_id, "scope": "workspace",
            "phase": {"name": "done", "detail": "Working", "repo": None}}

def run_repro(name, script, timeout=15):
    """Isolated reproduction: scrubbed env, sandbox cwd, hard timeout."""
    if not isinstance(name, str) or not isinstance(script, str):
        raise ValueError("name and script must be strings")
    db(); set_phase("repro", f"Running {name} in isolated sandbox")
    safe = re.sub(r"[^a-z0-9_-]+", "-", name.lower())[:40] or "repro"
    work = SANDBOX / safe; work.mkdir(parents=True, exist_ok=True)
    (work / "repro.py").write_text(script)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(work),
           "PYTHONDONTWRITEBYTECODE": "1"}  # no tokens/secrets pass through
    try:
        p = subprocess.run(["python3", "repro.py"], cwd=work, env=env,
                           capture_output=True, text=True, timeout=timeout)
        out, code = (p.stdout + p.stderr)[-4000:], p.returncode
    except subprocess.TimeoutExpired as e:
        out, code = f"TIMEOUT after {timeout}s\n{(e.stdout or b'').decode(errors='replace')}", -1
    body = f"# Reproduction: {name}\nExit: {code}\n\n```\n{out}\n```\n"
    art = save_artifact("repro", name, body)
    c = db(); c.execute("INSERT INTO runs(ts,source,summary,artifact) VALUES(?,?,?,?)",
          (time.time(), "repro", f"Repro {name}: exit {code}", art)); c.commit(); c.close()
    set_phase("done" if code == 0 else "error", f"Repro {name} exit {code}")
    return {"exit": code, "output": out, "artifact": art, "phase": phase()}

def draft_patch(title, before, after):
    """Patch DRAFT only — generated, saved, never auto-applied."""
    title = title if isinstance(title, str) else "patch"
    before = before if isinstance(before, str) else ""
    after = after if isinstance(after, str) else ""
    diff = "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True),
                                         "a/file", "b/file"))
    body = f"# Patch draft: {title}\nStatus: DRAFT, not applied. Human review required.\n\n```diff\n{diff}```\n"
    return {"diff": diff, "artifact": save_artifact("patch-draft", title, body, log=True)}

def state(actor=None):
    """Actor-scoped live state. Owner/internal: global. Member: own
    workspace only. Anonymous: public SpriteOps product only.
    Private surfaces are empty/unavailable, never owner data."""
    try: auto_stop_due()
    except Exception: pass
    role=(actor or {}).get("role") or "anonymous"
    ws=(actor or {}).get("workspace_id") or ((actor or {}).get("scope") if role=="member" else None)
    c=db(); q=lambda sql,args=(): [dict(r) for r in c.execute(sql,args).fetchall()]
    if role=="owner" and not c.execute("SELECT 1 FROM meta WHERE key='events_backfilled_v2'").fetchone():
        first=c.execute("SELECT MIN(ts) FROM events").fetchone()[0]
        for r in q("SELECT * FROM runs ORDER BY id"):
            if first is None or r["ts"] < first-1:
                repo=r["summary"].split(":")[0] if "/" in r["summary"].split(":")[0] else None
                c.execute("INSERT INTO events(ts,kind,detail,repo) VALUES(?,?,?,?)",
                          (r["ts"],r["source"],r["summary"]+" (backfilled from run history)",repo))
        c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('events_backfilled_v2','1')"); c.commit()
    if role=="owner":
        watch=q("SELECT * FROM watchlist ORDER BY added")
        repos=None
    elif role=="member" and ws:
        watch=q("SELECT repo,added FROM workspace_watchlist WHERE workspace_id=? ORDER BY added",(ws,))
        repos={w["repo"] for w in watch}
    elif role=="member":
        watch=[]; repos=set()
    else:
        watch=[]; repos=set()
    snaps=[]
    for r in q("SELECT id,ts,repo,payload,digest FROM snapshots ORDER BY id DESC LIMIT 50"):
        if repos is not None and r["repo"] not in repos: continue
        try: items=json.loads(r.pop("payload") or "[]")
        except Exception: items=[]
        r["open_count"]=sum(1 for i in items if i.get("state")=="open")
        r["total_count"]=len(items); r["source"]="watch scan snapshot"
        if role != "owner":
            r["digest"] = ""  # owner snapshot content never crosses workspace
        snaps.append(r)
        if len(snaps)>=5: break
    if role=="member" and ws:
        snaps=[]
        for r in q("SELECT id,ts,repo,payload,digest,thread "
                   "FROM workspace_snapshots "
                   "WHERE workspace_id=? ORDER BY id DESC LIMIT 5",(ws,)):
            try: items=json.loads(r.pop("payload") or "[]")
            except Exception: items=[]
            try: r["thread"]=json.loads(r.get("thread") or "[]")
            except Exception: r["thread"]=[]
            if not r["thread"]:
                # Pre-thread-column rows: derive an honest draft from
                # the stored digest instead of showing a placeholder.
                r["thread"]=[f"SpriteOps checked {r['repo']} issues/PRs "
                             "and saved this digest. State lives on "
                             "the Sprite disk."]
            r["open_count"]=sum(1 for i in items if i.get("state")=="open")
            r["total_count"]=len(items); r["source"]="your workspace watch scan"
            snaps.append(r)
    elif role!="owner":
        snaps=[]
    if role=="owner":
        runs=q("SELECT * FROM runs ORDER BY id DESC LIMIT 20")
        artifacts=q("SELECT id,ts,kind,title,path,body FROM artifacts ORDER BY id DESC LIMIT 30")
        events=q("SELECT * FROM events ORDER BY ts DESC,id DESC LIMIT 30")
        activity=_owner_activity(c, 30)
        builds=q("SELECT id,ts,name,status,auto_stop_at,url FROM builds ORDER BY id DESC LIMIT 10")
        hack=[hackathon_row(r) for r in q("SELECT * FROM hackathons ORDER BY updated DESC")]
        flow=flow_state(); disk=sum(f.stat().st_size for f in DATA.rglob("*") if f.is_file())
        totals={"runs":c.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
                "artifacts":c.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0],
                "snapshots":c.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0],
                "events":c.execute("SELECT COUNT(*) FROM events").fetchone()[0],
                "disk_bytes":disk}
    else:
        builds=[]
        activity=(_workspace_activity(c, ws, (actor or {}).get("scope"))
                  if role=="member" and ws else [])
        events=[{"ts":a["ts"],"kind":a["kind"],"detail":a["detail"],
                 "repo":None} for a in activity]
        if role=="member" and ws:
            hack=workspace_hackathon_rows(ws)
        elif role=="anonymous":
            hack=[]
        else: hack=[]
        flow={"flow":{"enabled":False,"destinations":[],"repo":None},
              "destinations":[],"flow_runs":[],"dispatches":[],
              "unavailable":"Owner connector flow is not visible to this workspace."}
        # Member runs/artifacts are derived honestly from this
        # workspace's own snapshots/digests: one scan = one run =
        # one digest artifact. Totals, lists, Ask last-run/artifacts
        # and the digest header therefore agree after a scan.
        runs=[]; artifacts=[]; snap_total=0; ws_bytes=0
        if role=="member" and ws:
            snap_total=c.execute(
                "SELECT COUNT(*) FROM workspace_snapshots "
                "WHERE workspace_id=?", (ws,)).fetchone()[0]
            ws_bytes=c.execute(
                "SELECT COALESCE(SUM(LENGTH(payload)+LENGTH(digest)"
                "+COALESCE(LENGTH(thread),0)),0) FROM workspace_snapshots "
                "WHERE workspace_id=?", (ws,)).fetchone()[0]
            for r in q("SELECT id,ts,repo,payload,digest,thread "
                       "FROM workspace_snapshots WHERE workspace_id=? "
                       "ORDER BY id DESC LIMIT 30", (ws,)):
                try: items=json.loads(r.get("payload") or "[]")
                except Exception: items=[]
                try: thread=json.loads(r.get("thread") or "[]")
                except Exception: thread=[]
                open_n=sum(1 for i in items if isinstance(i,dict)
                           and i.get("state")=="open")
                path=f"workspace/{r['repo']}/digest-{r['id']}.md"
                runs.append({
                    "id":r["id"],"ts":r["ts"],"source":"workspace scan",
                    "summary":(f"{r['repo']}: checked · digest saved · "
                               f"{open_n} open issue/PR(s)"),
                    "artifact":path,"repo":r["repo"],"scope":"workspace"})
                body=(r.get("digest") or "")+(
                    "\n\n## Draft thread\n"+"\n\n---\n".join(thread)
                    if thread else "")
                artifacts.append({
                    "id":r["id"],"ts":r["ts"],"kind":"digest",
                    "title":r["repo"],"path":path,"body":body,
                    "repo":r["repo"],"scope":"workspace",
                    "source":"your workspace watch scan"})
        totals={"runs":snap_total,"artifacts":snap_total,
                "snapshots":snap_total,
                "events":len(events),
                "disk_bytes":(ws_bytes if role=="member" and ws else None)}

    # Connected totals/lists: Runs and Artifacts must account for
    # sandbox runs, member merge-review artifacts and Box archives,
    # not only watch scans/digests. Otherwise a successful sandbox
    # or Box test leaves the cards saying 0 / unchanged.
    try:
        _tables={r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        _sbx_rows=[]
        if "sandbox_runs" in _tables and role in ("owner","member"):
            _all=[dict(r) for r in c.execute(
                "SELECT * FROM sandbox_runs "
                "WHERE COALESCE(archived,0)=0 ORDER BY created DESC")]
            if role=="owner":
                _sbx_rows=_all
            else:
                _mine={str((actor or {}).get(k) or "") for k in
                       ("actor_id","email","github_login")} - {""}
                _scope=(actor or {}).get("scope")
                _can_admin=(actor or {}).get("workspace_role") in (
                    "admin","owner")
                _sbx_rows=[r for r in _all if
                    (ws and r.get("workspace_id")==ws and _can_admin)
                    or (str(r.get("requested_by") or "") in _mine and
                        (r.get("scope")==_scope or
                         r.get("workspace_id")==ws))
                    or (str(_scope or "").startswith("gh:") and
                        r.get("scope")==_scope)]
        _sbx_summaries=[{
            "id":r["id"],"ts":r.get("finished_at") or r.get("updated")
                or r.get("created"),"source":"sandbox",
            "summary":(f"{r.get('repo')}: sandbox "
                       f"{str(r.get('status') or '').replace('_',' ')}"
                       f" · {r.get('task') or ''}")[:220],
            "artifact":"","repo":r.get("repo"),"scope":"sandbox",
            "status":r.get("status")} for r in _sbx_rows]
        runs=sorted([*runs,*_sbx_summaries],
                    key=lambda x: float(x.get("ts") or 0),reverse=True)[:30]
        totals["runs"]=int(totals.get("runs") or 0)+len(_sbx_rows)
        totals["sandbox_runs"]=len(_sbx_rows)
        _extra_artifacts=[]
        if role=="member" and ws and "workspace_artifacts" in _tables:
            _extra_artifacts += [dict(r) for r in c.execute(
                "SELECT id,ts,kind,title,path,body,run_id "
                "FROM workspace_artifacts WHERE workspace_id=? "
                "ORDER BY id DESC",(ws,))]
            for _a in _extra_artifacts:
                _a["scope"]="workspace"
        _box_rows=[]
        if role=="owner" and "box_archive" in _tables:
            _box_rows=[dict(r) for r in c.execute(
                "SELECT id,ts,name,size,sha256,box_id,artifact_path "
                "FROM box_archive ORDER BY id DESC")]
        elif role=="member" and ws:
            _workspace_box_db().close()
            _scope=(actor or {}).get("scope") or ("ws:"+str(ws))
            _box_rows=[dict(r) for r in c.execute(
                "SELECT id,ts,name,size,sha256,box_id "
                "FROM workspace_box_archive "
                "WHERE workspace_id=? OR scope=? ORDER BY id DESC",
                (ws,_scope))]
        _box_artifacts=[{
            "id":f"box-{r['id']}","ts":r["ts"],"kind":"box-archive",
            "title":r["name"],"path":f"box/{r['name']}",
            "body":(f"Archived to Box · {r['size']} bytes · "
                    f"sha256 {r.get('sha256') or ''}"),
            "scope":"box","size":r.get("size")} for r in _box_rows]
        artifacts=sorted([*artifacts,*_extra_artifacts,*_box_artifacts],
                         key=lambda x: float(x.get("ts") or 0),
                         reverse=True)[:30]
        totals["artifacts"]=(int(totals.get("artifacts") or 0)
                             +len(_extra_artifacts)+len(_box_rows))
        totals["box_archives"]=len(_box_rows)
        if role=="member" and totals.get("disk_bytes") is not None:
            totals["disk_bytes"] += sum(
                len(str(a.get("body") or "").encode())
                for a in _extra_artifacts)
    except Exception:
        pass
    out={"mode":(connector_mode() if role=="owner" else ("own-github" if (actor or {}).get("github_connected") else "not-connected")),"phase":public_phase(actor if role!="owner" else {"role":"owner"}),"server_time":time.time(),
         "role":role,"scope":"global" if role=="owner" else ("workspace" if role=="member" else "public"),
         "workspace_id":(actor or {}).get("workspace_id"),
         "workspace_role":(actor or {}).get("workspace_role"),
         "workspace_name":(actor or {}).get("workspace_name"),
         "watchlist":watch,"runs":runs,"artifacts":artifacts,"snapshots":snaps,
         "events":events,"events_since":min([e["ts"] for e in events],default=None),
         "totals":totals,"hackathons":hack,"spend":spend_summary(actor),
         "brain":(brain_status() if role=="owner" else {"configured":brain_status().get("configured"),"free_only":True}),"build_budget_usd":(_builder.budget_usd() if role=="owner" else None),
         "webhook_configured":(bool(os.environ.get("SPRITEOPS_WEBHOOK_SECRET")) if role=="owner" else False),
         "sources":{"watchlist":"workspace" if role=="member" else ("none" if role=="anonymous" else "owner global"),
                    "snapshots":"watch scan snapshot","spend":"model/sandbox/Fly labelled separately"},
         "flow":flow,"activity":activity,"builds":builds}
    c.close(); return out

def add_watch(repo):
    repo = normalize_repo(repo)
    if not repo:
        raise ValueError("repo must be owner/name")
    c = db(); cur = c.execute("INSERT OR IGNORE INTO watchlist VALUES(?,?)", (repo, time.time()))
    added = cur.rowcount > 0; c.commit(); c.close()
    if added: log_event("watchlist", f"Now watching {repo}", repo)
    return repo

# --- voice/text assistant: relevant answers + full hands-free control ---
_CORRECTIONS = [
    (r"\bdie jest\b|\bdigest\b", "digest"), (r"\bsprite ops\b|\bspriteops\b", "spriteops"),
    (r"\bsweeter mode\b|\bweather mode\b", "sweater mode"),
    (r"\bwatch list\b", "watchlist"), (r"\bconnect hers\b|\bconnect us\b", "connectors"),
    (r"\bsleep now\b|\bgo to sleep\b", "sleep now"),
    (r"\bpullup\b", "pull up"), (r"\bregenerate\b", "regenerate"),
    (r"\bhack a thon\b|\bhack-a-thon\b|\bhackathon s\b", "hackathon"),
    (r"\brepo s\b", "repos"), (r"\bwatch list\b", "watchlist"),
]
_VIEWS = {"overview": "overview", "home": "overview", "page 1": "overview", "page one": "overview",
          "watchlist": "watchlist", "watch list": "watchlist", "repos": "watchlist",
          "repositories": "watchlist", "page 2": "watchlist", "page two": "watchlist",
          "runs": "runs", "run history": "runs", "page 3": "runs", "page three": "runs",
          "digest": "digest", "page 4": "digest", "page four": "digest",
          "artifacts": "artifacts", "artefacts": "artifacts", "page 5": "artifacts", "page five": "artifacts",
          "connectors": "connectors", "connector": "connectors", "page 6": "connectors", "page six": "connectors",
          "settings": "settings", "page 7": "settings", "page seven": "settings",
          "hackathon": "settings", "hack-mas": "settings", "hackmas": "settings"}

def _norm_q(q):
    q = " " + re.sub(r"\s+", " ", (q or "").strip().lower()) + " "
    for pat, rep in _CORRECTIONS:
        q = re.sub(pat, rep, q)
    return q.strip()

def _repo_candidates(st, user, actor_role=None, workspace_repos=None):
    """Repos a bare name may resolve against, scoped to the actor.

    Owner/trusted: global watchlist/snapshots/hackathons. Signed-in
    member: only their workspace watchlist (never the owner's global
    list, or one user's bare "app" could resolve to another user's
    repo). Anonymous: none - explicit owner/name or the public
    SpriteOps product repo only.
    """
    if actor_role not in (None, "owner"):
        return list(workspace_repos or [])
    cands = []
    for src in (st["watchlist"], st["snapshots"], st.get("hackathons") or []):
        for r in src:
            if r.get("repo") and r["repo"] not in cands:
                cands.append(r["repo"])
    return cands

def _resolve_repo(q_raw, q, st, user, actor_role=None, workspace_repos=None):
    """Named owner/name, or bare repo name matched against known repos."""
    m = re.search(r"([\w.-]+/[\w.-]+)", q_raw)
    if m and not q_raw.lower().startswith("http"):
        return m.group(1).strip(".,!?"), []
    if "spriteops" in q and re.search(
            r"\b(repo|report|changes?|commits?|github|scan|check|status|digest|activity)\b", q):
        return "CrypJoHub/spriteops", []
    cands = _repo_candidates(st, user, actor_role, workspace_repos)
    hits = [c for c in cands
            if re.search(r"(?<![\w.-])" + re.escape(c.split("/")[-1].lower()) + r"(?![\w.-])", q)
            or re.search(r"(?<![\w./-])" + re.escape(c.lower()) + r"(?![\w./-])", q)]
    if len(hits) == 1:
        return hits[0], []
    if len(hits) > 1:
        return None, hits
    # bare name against the user's own repos, only when a repo-ish verb is present
    if user and re.search(r"\b(pull up|open|show|scan|check|watch|add|status|report|repo)\b", q):
        try:
            repos = [r["full_name"] for r in list_repos(user["token"])]
            words = [w for w in re.findall(r"[\w.-]+", q) if len(w) > 2]
            hits = [r for r in repos if any(w == r.split("/")[-1].lower() for w in words)]
            if len(hits) == 1:
                return hits[0], []
            if len(hits) > 1:
                return None, hits[:5]
        except Exception:
            pass
    return None, []

def _is_hackathon_repo_request(q):
    """'Look through my repos, sort the hackathon ones, add them to watch' etc."""
    if not re.search(r"\b(hackathon|hack-mas|hackmas|buildathon)s?\b", q):
        return False
    repoish = re.search(r"\b(repos?|repositories|github|projects?|ones|them|those)\b", q)
    action = re.search(r"\b(look|go|search|find|sort|filter|pick|identify|which|list|"
                       r"show|add|watch|watchlist|track|monitor|scan|check|through)\b", q)
    return bool(repoish and action)

def _is_concept_question(q):
    """General-knowledge definition questions go to the brain, not to the
    site intent that happens to share the noun ('what is a hackathon?')."""
    return bool(re.match(
        r"(what is|what's|what are|define|explain|tell me about)\s+"
        r"(a\s+|an\s+|the\s+)?(hackathon|hack-mas|hackmas|digest|connectors?|"
        r"oauth|tokens?|sweater mode)\b", q))

def _context_key(scope=None):
    # Per-user/workspace context: one user's last repo/intent must never
    # resolve another user's "it"/"add them". Anonymous gets none.
    return "ask_context:" + str(scope) if scope else None
def _save_context(patch, scope=None):
    key = _context_key(scope)
    if not key:
        return
    try:
        c = db(); row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        ctx = json.loads(row[0]) if row else {}
        ctx.update(patch); ctx["ts"] = time.time()
        c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                  (key, json.dumps(ctx))); c.commit(); c.close()
    except Exception:
        pass

def _load_context(scope=None):
    key = _context_key(scope)
    if not key:
        return {}
    try:
        c = db(); row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        c.close(); return json.loads(row[0]) if row else {}
    except Exception:
        return {}

def _snapshot_for(repo_name):
    c = db()
    row = c.execute("SELECT digest,ts FROM snapshots WHERE repo=? ORDER BY id DESC LIMIT 1",
                    (repo_name,)).fetchone(); c.close()
    return dict(row) if row else None

# --- source-labelled repo reports: GitHub != live Sprite != watch scan ---
# Africa/Lagos is UTC+1 year-round. Reports use Lagos calendar periods so
# "today" matches Sethman's day, not the Sprite's UTC clock.
WAT = _dt.timezone(_dt.timedelta(hours=1), "WAT")

# Live-app change ledger for SpriteOps itself. Deploys happen outside the
# Sprite, so GitHub/watch scans cannot see them; this ledger (plus file
# mtimes and, for the owner, Fly checkpoints) is the live source. Add an
# entry with every live deploy. Times are Africa/Lagos.
LIVE_CHANGE_LEDGER = [
    ("2026-12-28T12:51:57+01:00", "public GitHub repo published/cleaned"),
    ("2026-12-28T18:00:00+01:00", "smart brain, builder and design fixes deployed live"),
    ("2026-12-29T01:59:00+01:00", "all card/page/expander headers blue, full feature test fixes"),
    ("2026-12-29T06:50:00+01:00", "Axill design pushed live, previous design checkpointed for revert"),
    ("2026-12-29T07:06:00+01:00", "website-build stall fixed; Fly reference features verified"),
    ("2026-12-29T07:21:00+01:00", "WorkOS configured and sign-in tested live"),
    ("2026-12-29T07:38:00+01:00", "WorkOS multi-user workspace shipped live"),
    ("2026-12-29T07:55:00+01:00", "route lock-down shipped live"),
    ("2026-12-29T08:43:00+01:00", "premium motion pushed live"),
    ("2026-12-29T09:11:00+01:00", "mascot logo and favicon pushed live"),
    ("2026-12-29T09:57:00+01:00", "submission-draft hang fixed; progressive per-workspace learning shipped"),
    ("2026-12-29T10:22:00+01:00", "repo reports source-labelled: GitHub vs live app vs watch scan"),
]

def _parse_dt(value):
    if isinstance(value, (int, float)):
        return _dt.datetime.fromtimestamp(value, _dt.timezone.utc)
    if not value:
        return None
    try:
        return _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None

def _fmt_wat(value):
    d = _parse_dt(value)
    return d.astimezone(WAT).strftime("%d %b %Y %H:%M WAT") if d else "unknown"

def _report_period(q, now=None):
    """(start, end_exclusive, label) in Africa/Lagos for a report query."""
    now = now or _dt.datetime.now(WAT)
    if now.tzinfo is None:
        now = now.replace(tzinfo=WAT)
    now = now.astimezone(WAT)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    q = (q or "").lower()
    m = re.search(r"\b(?:last|past) (\d{1,3}) days?\b", q)
    if m:
        n = max(1, min(365, int(m.group(1))))
        return today - _dt.timedelta(days=n - 1), today + _dt.timedelta(days=1), f"the last {n} days"
    if "yesterday" in q:
        return today - _dt.timedelta(days=1), today, "yesterday"
    if "last week" in q:
        mon = today - _dt.timedelta(days=today.weekday() + 7)
        return mon, mon + _dt.timedelta(days=7), "last week"
    if re.search(r"\b(this|within the|in the) week\b", q):
        mon = today - _dt.timedelta(days=today.weekday())
        return mon, today + _dt.timedelta(days=1), "this week"
    if re.search(r"\b(this|within the|in the) month\b", q):
        return today.replace(day=1), today + _dt.timedelta(days=1), "this month"
    return today, today + _dt.timedelta(days=1), "today"

def _gh_get(base, path, headers=None):
    req = urllib.request.Request(base + path, headers={
        "Accept": "application/vnd.github+json", "User-Agent": "SpriteOps",
        **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            return json.loads(r.read(3000000) or b"{}"), {
                k.lower(): v for k, v in r.headers.items()}
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"GitHub HTTP {e.code}" +
                           (" (rate limit or access)" if e.code in (403, 429) else ""))
    except Exception as e:
        raise RuntimeError(f"GitHub unavailable: {str(e)[:120]}")

def _gh_pages(base, path, headers, max_pages=10):
    out, sep = [], ("&" if "?" in path else "?")
    for page in range(1, max_pages + 1):
        data, _ = _gh_get(base, f"{path}{sep}per_page=100&page={page}", headers)
        if not isinstance(data, list):
            raise RuntimeError("GitHub returned an unexpected response")
        out += data
        if len(data) < 100:
            break
    return out

def _repo_github_access(user, can_global):
    """Access routes that never leak the owner connector to other users."""
    if user and user.get("token"):
        return [("https://api.github.com",
                 {"Authorization": f"Bearer {user['token']}"},
                 f"your connected GitHub ({user.get('login', 'you')})")]
    routes = []
    if can_global:
        try:
            base, hdr, source = _gh_base_headers(user)
            routes.append((base, hdr, source))
        except Exception:
            pass
    routes.append(("https://api.github.com", {}, "public GitHub"))
    return routes

_REPO_GITHUB_CACHE = {}
def _fetch_repo_github(repo, start, end, user=None, can_global=False):
    """Fresh GitHub facts for one repo/period. Raises, never fakes zero."""
    repo = normalize_repo(repo)
    if not repo:
        raise ValueError("repo must be owner/name")
    cache_key = (repo.lower(), start.isoformat(), end.isoformat(),
                 (user or {}).get("login") or ("owner" if can_global else "public"))
    hit = _REPO_GITHUB_CACHE.get(cache_key)
    if hit and time.time() - hit[0] < 120:
        return hit[1]
    last_err = None
    for base, hdr, source in _repo_github_access(user, can_global):
        try:
            meta, _ = _gh_get(base, f"/repos/{repo}", hdr)
            if not isinstance(meta, dict) or not meta.get("full_name"):
                raise RuntimeError("GitHub repo metadata unavailable")
            branch = meta.get("default_branch") or "main"
            since = (start - _dt.timedelta(seconds=1)).astimezone(
                _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            until = end.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            raw_commits = _gh_pages(
                base, f"/repos/{repo}/commits?sha={urllib.parse.quote(branch)}"
                      f"&since={since}&until={until}", hdr)
            commits = []
            for c in raw_commits:
                when = _parse_dt(((c.get("commit") or {}).get("committer") or {}).get("date"))
                if when and start <= when.astimezone(WAT) < end:
                    commits.append({
                        "sha": (c.get("sha") or "")[:7],
                        "date": when.isoformat(),
                        "message": ((c.get("commit") or {}).get("message") or "").splitlines()[0][:100]})
            latest_raw, _ = _gh_get(
                base, f"/repos/{repo}/commits?sha={urllib.parse.quote(branch)}&per_page=1", hdr)
            latest = None
            if isinstance(latest_raw, list) and latest_raw:
                c = latest_raw[0]
                latest = {"sha": (c.get("sha") or "")[:7],
                          "date": ((c.get("commit") or {}).get("committer") or {}).get("date"),
                          "message": ((c.get("commit") or {}).get("message") or "").splitlines()[0][:100]}
            raw_items = _gh_pages(
                base, f"/repos/{repo}/issues?state=all&sort=updated&direction=desc"
                      f"&since={start.astimezone(_dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}", hdr)
            def in_period(value):
                d = _parse_dt(value)
                return bool(d and start <= d.astimezone(WAT) < end)
            items = [i for i in raw_items if in_period(i.get("updated_at"))]
            prs = [i for i in items if i.get("pull_request")]
            issues = [i for i in items if not i.get("pull_request")]
            def counts(rows):
                return {"updated": len(rows),
                        "created": sum(1 for i in rows if in_period(i.get("created_at"))),
                        "closed": sum(1 for i in rows if in_period(i.get("closed_at")))}
            result = {"repo": meta["full_name"], "source": source, "branch": branch,
                    "private": bool(meta.get("private")),
                    "pushed_at": meta.get("pushed_at"), "updated_at": meta.get("updated_at"),
                    "open_issues": meta.get("open_issues_count", 0),
                    "commits": commits, "latest_commit": latest,
                    "prs": counts(prs), "issues": counts(issues)}
            _REPO_GITHUB_CACHE[cache_key] = (time.time(), result)
            return result
        except Exception as e:
            last_err = e
    raise RuntimeError(str(last_err or "GitHub unavailable"))

def _checkpoint_rows(data):
    rows = []
    def walk(obj):
        if isinstance(obj, dict):
            when = obj.get("created_at") or obj.get("create_time") or obj.get("created")
            if obj.get("id") and when:
                rows.append({"id": str(obj["id"]), "created_at": when,
                             "comment": str(obj.get("comment") or "")[:120]})
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for v in obj:
                walk(v)
    walk(data)
    seen, out = set(), []
    for r in rows:
        if r["id"] not in seen:
            seen.add(r["id"]); out.append(r)
    return out

def _fetch_checkpoints():
    if not _fly.configured():
        return None
    data = _fly.api("GET", f"/v1/sprites/{urllib.parse.quote(_fly.SPRITE)}/checkpoints")
    return _checkpoint_rows(data)

def _live_evidence(repo, start, end, can_global=False, entries=None,
                   file_mtimes=None, checkpoint_data="fetch"):
    """Live Sprite evidence. Only SpriteOps itself has a live ledger."""
    if not can_global or (repo or "").lower() != "crypjohub/spriteops":
        return {"entries": [], "files": [], "checkpoints": None, "latest": None}
    ledger = LIVE_CHANGE_LEDGER if entries is None else entries
    in_period, latest = [], None
    for when, label in ledger:
        d = _parse_dt(when)
        if not d:
            continue
        latest = max(latest, d) if latest else d
        if start <= d.astimezone(WAT) < end:
            in_period.append({"date": d.isoformat(), "label": label})
    files = []
    if file_mtimes is None:
        file_mtimes = {}
        for rel in ("spriteops/core.py", "spriteops/server.py", "spriteops/memory.py",
                    "spriteops/workspace.py", "static/index.html", "static/favicon.png",
                    "README.md"):
            try:
                file_mtimes[rel] = (ROOT / rel).stat().st_mtime
            except OSError:
                pass
    for rel, ts in (file_mtimes or {}).items():
        d = _parse_dt(ts)
        if d:
            latest = max(latest, d) if latest else d
            if start <= d.astimezone(WAT) < end:
                files.append({"path": rel, "date": d.isoformat()})
    checkpoints = None
    if checkpoint_data == "fetch":
        if can_global:
            try:
                checkpoints = _fetch_checkpoints()
            except Exception:
                checkpoints = None
    else:
        checkpoints = checkpoint_data
    period_checkpoints = None
    if checkpoints is not None:
        period_checkpoints = []
        for c in checkpoints:
            d = _parse_dt(c.get("created_at"))
            if d:
                latest = max(latest, d) if latest else d
                if start <= d.astimezone(WAT) < end:
                    period_checkpoints.append(c)
    return {"entries": in_period, "files": files,
            "checkpoints": period_checkpoints, "latest": latest}

def _watch_evidence(repo):
    c = db()
    watched = bool(c.execute("SELECT 1 FROM watchlist WHERE repo=?", (repo,)).fetchone())
    row = c.execute("SELECT digest,ts,payload FROM snapshots WHERE repo=? "
                    "ORDER BY id DESC LIMIT 1", (repo,)).fetchone()
    c.close()
    if not row:
        return {"watched": watched, "snapshot": None}
    try:
        items = json.loads(row["payload"] or "[]")
    except Exception:
        items = []
    digest = row["digest"] or ""
    changes = 0 if "No issue/PR changes" in digest or "No changes since last wake" in digest \
        else len(re.findall(r"(?m)^- \[(?:issue|pr) #\d+\]", digest))
    return {"watched": watched, "snapshot": {
        "ts": row["ts"], "open": sum(1 for i in items if i.get("state") == "open"),
        "total": len(items), "issue_pr_changes": changes}}

def repo_report(repo, q="", user=None, can_global=False, now=None,
                github_data=None, live_entries=None, file_mtimes=None,
                checkpoint_data="fetch"):
    """Truthful, source-labelled report. Never a bare 'zero changes'."""
    start, end, label = _report_period(q, now)
    period = (f"{label} ({start.strftime('%d %b %Y')}"
              + (f" to {(end - _dt.timedelta(days=1)).strftime('%d %b %Y')}"
                 if (end - start).days > 1 else "") + ", Africa/Lagos)")
    lines = [f"Report on {repo} for {period}:"]
    gh, gh_err = github_data, None
    if gh is None:
        try:
            gh = _fetch_repo_github(repo, start, end, user, can_global)
        except Exception as e:
            gh_err = str(e)
    if gh:
        commits = gh.get("commits") or []
        lines.append(
            f"GitHub ({gh.get('source')}, branch {gh.get('branch')}): "
            f"{len(commits)} commit(s), {gh['prs']['created']} PR(s) created / "
            f"{gh['prs']['updated']} updated / {gh['prs']['closed']} closed, "
            f"{gh['issues']['created']} issue(s) created / {gh['issues']['updated']} updated / "
            f"{gh['issues']['closed']} closed; {gh.get('open_issues', 0)} open issue(s)/PR(s) total.")
        if commits:
            lines.append("Commits: " + "; ".join(
                f"{c['sha']} {c['message']} ({_fmt_wat(c['date'])})" for c in commits[:5])
                + (f"; and {len(commits) - 5} more." if len(commits) > 5 else "."))
        latest = gh.get("latest_commit") or {}
        lines.append(f"Latest GitHub push {_fmt_wat(gh.get('pushed_at'))}"
                     + (f"; latest commit {latest.get('sha')} {latest.get('message')} "
                        f"({_fmt_wat(latest.get('date'))})." if latest else "."))
    else:
        lines.append(f"GitHub: unavailable ({gh_err}). I am not reporting that as zero; "
                     "connect GitHub or check the repo name/access and ask again.")
    live = _live_evidence(repo, start, end, can_global, live_entries,
                          file_mtimes, checkpoint_data)
    if not can_global:
        lines.append("Live app/watch scan: owner deployment and global watch "
                     "data are not visible to another user. This report uses "
                     "only GitHub access available to you.")
    elif (repo or "").lower() == "crypjohub/spriteops":
        if live["entries"] or live["files"] or live["checkpoints"]:
            bits = []
            if live["entries"]:
                bits.append("; ".join(e["label"] for e in live["entries"]))
            if live["checkpoints"] is not None:
                bits.append(f"{len(live['checkpoints'])} Fly checkpoint(s) created"
                            + (f" ({', '.join(c['id'] for c in live['checkpoints'])})"
                               if live["checkpoints"] else ""))
            if live["files"]:
                bits.append("live app files changed: "
                            + ", ".join(f["path"] for f in live["files"]))
            lines.append("Live Sprite app: changed in this period — " + "; ".join(bits) + ".")
        else:
            lines.append("Live Sprite app: no ledger/checkpoint/file-mtime evidence "
                         "recorded for this period (not proof nothing changed).")
    watch = (_watch_evidence(repo) if can_global
             else {"watched": False, "snapshot": None, "scoped": True})
    if watch.get("scoped"):
        lines.append("Watch scan: your workspace snapshot only; the owner's "
                     "global watchlist/snapshots are not visible to you.")
    elif watch["snapshot"]:
        s = watch["snapshot"]
        lines.append(
            f"Watch scan (issue/PR snapshot only, not commits or deploys): "
            f"{'on' if watch['watched'] else 'not on'} the global watchlist; latest snapshot "
            f"{_fmt_wat(s['ts'])}, {s['open']} open / {s['total']} tracked, "
            f"{s['issue_pr_changes']} issue/PR change(s) since the previous snapshot.")
    else:
        lines.append(f"Watch scan: {'on' if watch['watched'] else 'not on'} the global "
                     "watchlist; no issue/PR snapshot yet. A watch scan measures "
                     "issues/PRs only, not commits or live deploys.")
    if can_global and gh and (repo or "").lower() == "crypjohub/spriteops" and live["latest"]:
        pushed = _parse_dt(gh.get("pushed_at")) or _parse_dt(
            (gh.get("latest_commit") or {}).get("date"))
        if pushed and live["latest"] > pushed:
            lines.append(
                "Conclusion: GitHub is unsynced with the live app — live changed "
                f"{_fmt_wat(live['latest'].isoformat())}, after the latest GitHub push "
                f"{_fmt_wat(pushed.isoformat())}. Public repo sync is pending; "
                "“zero changes” would be wrong.")
        elif pushed:
            lines.append("Conclusion: no unsynced-live signal — latest GitHub push is "
                         "at or after the latest recorded live change.")
    return "\n".join(lines)

def _is_repo_report_query(q, named_repo=None):
    if re.search(r"\b(draft|write|make|create|prepare)\b.*\b(submission|post|thread)\b", q):
        return False
    if not named_repo:
        return False
    if re.match(r"^(scan|check)\b", q) and not re.search(
            r"\b(report|changes?|commits?|today|yesterday|week)\b", q):
        return False  # bare scan is the watch-cycle mutation, gated as before
    return bool(re.search(
        r"\b(report|what changed|changes?|commits?|pushed|pushes|pull requests?|prs?|"
        r"issues?|status|scan|check|digest|activity|updated|latest|today|yesterday|"
        r"this week|last week|github|live|synced|sync)\b", q))

def activity_report(q="", now=None):
    start, end, label = _report_period(q, now)
    c = db()
    def count(table, where="", args=()):
        return c.execute(f"SELECT COUNT(*) FROM {table} WHERE ts>=? AND ts<? {where}",
                         (start.timestamp(), end.timestamp(), *args)).fetchone()[0]
    counts = {t: count(t) for t in ("runs", "snapshots", "artifacts", "events", "activity")}
    latest = c.execute("SELECT ts,kind,detail FROM activity WHERE ts>=? AND ts<? "
                       "ORDER BY id DESC LIMIT 5",
                       (start.timestamp(), end.timestamp())).fetchall()
    c.close()
    live = _live_evidence("CrypJoHub/spriteops", start, end)
    lines = [f"SpriteOps activity for {label} (Africa/Lagos): "
             f"{counts['runs']} run(s), {counts['snapshots']} snapshot(s), "
             f"{counts['artifacts']} artifact(s), {counts['events']} event(s), "
             f"{counts['activity']} activity record(s) on the Sprite disk."]
    if live["entries"]:
        lines.append("Live app changes: " + "; ".join(e["label"] for e in live["entries"]) + ".")
    if latest:
        lines.append("Latest activity: " + "; ".join(
            f"{r['kind']}: {r['detail'][:80]}" for r in latest) + ".")
    lines.append("This is Sprite activity, not GitHub commits; ask for a repo "
                 "report for GitHub/live/watch sources separately.")
    return "\n".join(lines)

# --- deterministic drafts: write requests must finish with the draft ---
SPRITEOPS_REPO = "CrypJoHub/spriteops"
SPRITEOPS_DEMO = "https://spriteops-cal6v.sprites.app"
def _primary_hackathon(hs):
    """The Fly.io Hack-mas / SpriteOps row, never just the newest row.

    Saved rows can be mislinked (the Fly row once carried the
    aegis-stream repo), so match on the exact SpriteOps repo first,
    then a Hack-mas name, and only then fall back to the first row.
    """
    hs = hs or []
    for h in hs:
        if (h.get("repo") or "").lower() == SPRITEOPS_REPO.lower():
            return h
    for h in hs:
        if re.search(r"hack-?mas", h.get("name") or "", re.I):
            return h
    return hs[0] if hs else {}
def _exact_hackathon(rows, repo):
    """Hackathon row for exactly this owner/name (case-insensitive).

    Never a similar name, never the newest/first row: a demo/deadline
    may only come from the row whose repo is the selected repo.
    """
    if not repo:
        return None
    want = normalize_repo(repo).lower()
    for h in rows or []:
        if (h.get("repo") or "").strip().lower() == want:
            return h
    return None

def workspace_watchlist_repos(workspace_id):
    if not workspace_id:
        return []
    c = db()
    rows = [normalize_repo(r[0]) for r in c.execute(
        "SELECT repo FROM workspace_watchlist WHERE workspace_id=?"
        " ORDER BY added", (workspace_id,)).fetchall()]
    c.close(); return [r for r in rows if r]

def workspace_hackathon_rows(workspace_id):
    if not workspace_id:
        return []
    c = db()
    rows = [hackathon_row(r) for r in c.execute(
        "SELECT repo,name,deadline,demo_url,post_url,submission_url,"
        "checklist,next_action,updated FROM workspace_hackathons"
        " WHERE workspace_id=? ORDER BY updated DESC",
        (workspace_id,)).fetchall()]
    c.close(); return rows

def resolve_link_context(st, actor_role=None, identity=None,
                         named_repo=None, workspace_repos=None,
                         workspace_rows=None, product=False):
    """Exact repo/demo/deadline for a draft/what's-left/hackathon answer.

    Rules for every user, not just the owner:
    - product=True (the draft is about SpriteOps itself, or the owner
      asking for the Hack-mas draft): public SpriteOps repo/demo;
      deadline/demo only from the exact CrypJoHub/spriteops row.
    - explicit owner/name: that repo; demo/deadline only from a row
      visible to this actor whose repo matches exactly.
    - signed-in member, no repo named: their workspace watchlist is
      the selection. Exactly one repo -> that repo. Several ->
      ambiguous (ask, list them). None -> unavailable (ask to add).
      The owner's global rows/watchlist are never a fallback.
    - anonymous, no repo named, not product: unavailable; sign in or
      name owner/name. No owner demo/checklist leak.
    Returns dict(repo, demo, deadline, row, ambiguous, unavailable).
    """
    ident = identity if isinstance(identity, dict) else {}
    can_global = actor_role is None or actor_role == "owner"
    if product:
        row = _exact_hackathon(st.get("hackathons"), SPRITEOPS_REPO)
        return {"repo": SPRITEOPS_REPO,
                "demo": (row or {}).get("demo_url") or SPRITEOPS_DEMO,
                "deadline": (row or {}).get("deadline")
                            or "2 January 2027, 09:00 WAT",
                "row": row, "ambiguous": [], "unavailable": None,
                "product": True}
    # Rows this actor may draw demo/deadline from.
    if can_global:
        visible_rows = list(st.get("hackathons") or [])
    elif actor_role == "anonymous":
        visible_rows = []
    else:
        visible_rows = list(workspace_rows or [])
    repo = named_repo
    if not repo and not can_global and actor_role != "anonymous":
        cands = list(workspace_repos or [])
        if len(cands) == 1:
            repo = cands[0]
        elif len(cands) > 1:
            return {"repo": None, "demo": None, "deadline": None,
                    "row": None, "ambiguous": cands,
                    "unavailable": None, "product": False}
    if not repo and can_global:
        # Owner's own submission context is the SpriteOps row.
        return resolve_link_context(st, actor_role, identity,
                                    product=True)
    if not repo:
        return {"repo": None, "demo": None, "deadline": None,
                "row": None, "ambiguous": [],
                "unavailable": ("Sign in and add your repo to your "
                                "workspace watchlist, or name it as "
                                "owner/name, and I will use exactly "
                                "that repo."),
                "product": False}
    row = _exact_hackathon(visible_rows, repo)
    return {"repo": repo,
            "demo": (row or {}).get("demo_url") or None,
            "deadline": (row or {}).get("deadline") or None,
            "row": row, "ambiguous": [], "unavailable": None,
            "product": False}

def _personal_submission_draft(ctx, style="", shorter=False):
    repo = ctx["repo"]; name = repo.split("/")[-1]
    row = ctx.get("row") or {}
    hack = row.get("name") or "your hackathon"
    demo = ctx.get("demo") or "not set yet - add your demo link"
    deadline = ctx.get("deadline") or "not set yet"
    if shorter or "short" in style or "concise" in style:
        return (f"{name} - submission draft for {hack}. "
                f"Code: github.com/{repo} - Demo: {demo} - "
                f"Deadline: {deadline}. Status: DRAFT only, not "
                "posted, not submitted.")
    left = [i["label"] for i in (row.get("checklist") or [])
            if not i.get("done")]
    return f"""Title: {name}

Hackathon: {hack}
Links: Code github.com/{repo} - Demo {demo}
Deadline: {deadline}

Description: [What {name} does, who it is for, and what makes it different - tell me the details and I will tighten this.]

Demo script (60-90s): 1) Open the demo. 2) Show the core flow end to end. 3) Show the result/proof. 4) Close with the code link.

Status: DRAFT only - not posted, not submitted. Approval needed before either.""" + (
        f" Still open on your checklist: {', '.join(left)}." if left else "")

def _submission_draft(st, style="", shorter=False, ctx=None):
    if ctx is not None and not ctx.get("product"):
        return _personal_submission_draft(ctx, style, shorter)
    if ctx is None:
        ctx = resolve_link_context(st, product=True)
    repo = ctx["repo"]; demo = ctx["demo"]; deadline = ctx["deadline"]
    if shorter or "short" in style or "concise" in style:
        return ("SpriteOps — a persistent personal agent on a Fly Sprite. "
                "She sleeps to zero, wakes on trigger, watches your GitHub "
                "repos and connectors, diffs what changed, drafts digests "
                "and build-in-public posts, builds and deploys inside "
                "prepaid caps, plans ephemeral subagent sandboxes "
                "with per-workspace count/TTL/budget preferences, and "
                "remembers each workspace's preferences. "
                f"Live: {demo} · Code: github.com/{repo} · "
                "Built for Fly.io Hack-mas with WorkOS sign-in, per-user "
                "workspaces, roles and approvals.")
    return f"""Title: SpriteOps — The Autonomous DevOps & Build Agent on Fly Sprites

Description: SpriteOps is a persistent personal agent living on a Fly.io Sprite. She sleeps to zero and wakes on HTTP, voice, or a repo trigger, then does real work: she watches GitHub repos through Fly connectors, diffs issues and pull requests against snapshots on her persistent disk, writes digests and build-in-public drafts, runs isolated repros, plans ephemeral subagent sandboxes where a free-brain coding harness writes a bounded validated patch, runs tests and returns the real diff (approval-gated, per-workspace count/TTL/budget preferences, merge review, never auto-merge/push; free brain rate-limited, failure is honest blocked), and builds and deploys sites and services inside prepaid Agent Plan caps — never spending or paying without explicit approval.

What makes her different: state lives on the Sprite disk, so she remembers watchlists, runs, artifacts, hackathon checklists, and each workspace's preferences and corrections across sleeps. WorkOS sign-in gives every user their own workspace with roles, invites and approvals; anonymous visitors get a read-only demo, members act inside their workspace, and global controls stay owner-only. Talk to her hands-free, watch Live Agent Logs, or toggle Sweater Mode.

Links: Live {demo} · Code github.com/{repo}
Deadline: {deadline}

Demo script (60-90s): 1) Cold Sprite wakes. 2) Wake & watch a repo — digest diffs, no spam on re-wake. 3) Runs page, Ephemeral Subagent Sandboxes section — plan a coding task, approval gate, free-brain coding harness writes/tests a bounded patch in the sandbox, real diff for merge review. 4) Ask for a submission draft — she writes and saves it. 5) Sweater toggle, then sleep — idle cost zero.

Post draft: I built SpriteOps for Fly.io Hack-mas: a personal agent on a Fly Sprite that sleeps to zero, wakes to watch my repos, drafts my updates, builds inside prepaid caps, and remembers what I teach her. Live: {demo} #Hackmas @flydotio

Status: DRAFT only — not posted, not submitted. Approval needed before either. Remaining: record demo, publish post tagging @flydotio, submit before deadline."""

def _write_fallback(q_raw):
    topic = re.sub(r"^\s*(please\s+)?(make|write|draft|create|compose)\s+(me\s+)?(a\s+|an\s+|the\s+)?",
                   "", q_raw, flags=re.I).strip(" .") or "your request"
    return (f"Draft — {topic}:\n\nOpening: state the point in one line. "
            "Body: the key facts, in order, no filler. Close: the exact "
            "next step or ask.\n\n(My free brain is rate-limited right "
            "now, so this is a starter draft, not the polished version. "
            "Tell me the audience and tone, or ask again in a minute, and "
            "I will rewrite it properly. Nothing was posted or sent.)")



def _sandbox_actor(user, actor_role, identity, scope):
    ident = identity if isinstance(identity, dict) else {}
    role = actor_role or "owner"  # None = trusted internal/test caller
    return {"role": role, "scope": scope,
            "workspace_id": ident.get("workspace_id") or (
                scope if scope and not str(scope).startswith("gh:") else None),
            "workspace_role": ident.get("workspace_role"),
            "actor_id": ident.get("actor_id") or (user or {}).get("login") or "",
            "email": ident.get("email") or "",
            "github_login": ident.get("github_login")
            or (user or {}).get("login") or "",
            "github_connected": bool(ident.get("github_connected")
                                     or (user and user.get("token")))}


def _sandbox_ask(q, q_raw, user, actor_role, identity, scope, named_repo):
    """Deterministic sandbox intents. Returns answer text or None."""
    if not re.search(r"\b(sandbox(?:es)?|subagents?)\b", q):
        return None
    from . import sandboxes as _sbx
    actor = _sandbox_actor(user, actor_role, identity, scope)
    if actor_role == "anonymous":
        cap = _sbx.capability(actor)
        pref = cap["preferences"]
        return ("Ephemeral sandboxes: anonymous is read-only, nothing "
                "was created and none are running for you. Defaults "
                f"are {pref['count']} sandboxes, TTL "
                f"{pref['ttl_minutes']}m, cap ${pref['budget_usd']:.2f}, "
                "approval "
                + ("required" if pref["require_approval"] else "off")
                + " — workspace preferences, changeable in the app "
                "after WorkOS sign-in. Platform harness template: "
                + ("ready." if cap["platform_harness_ready"] else
                   "not ready yet (operator setup, not a user setting).")
                + " Sign in with WorkOS or connect GitHub to request "
                "sandboxes.")
    try:
        if re.search(r"\b(stop|delete|kill)\b", q):
            data = _sbx.payload(actor)
            active = [r for r in data["runs"]
                      if r["status"] in ("running", "planned",
                                         "pending_approval", "blocked")]
            if not active:
                return "No active sandbox run to stop. " + _sbx.summary_text(actor)
            _sbx.stop_delete(actor, active[0]["id"])
            return "Stopped and deleted. " + _sbx.summary_text(actor)
        if re.search(r"\b(approve|spawn them|go ahead and spawn)\b", q) \
                and not re.search(r"\b(spawn|plan)\b.*\b(to|for)\b", q):
            data = _sbx.payload(actor)
            pending = [r for r in data["runs"] if r["status"] in
                       ("planned", "pending_approval", "blocked")]
            if not pending:
                return "No sandbox plan is waiting for approval. " \
                    + _sbx.summary_text(actor)
            _sbx.approve(actor, pending[0]["id"])
            return _sbx.summary_text(actor)
        if re.search(r"\b(status|results?|how are|what happened|diffs?)\b", q):
            return _sbx.summary_text(actor)
        if re.search(r"\b(spawn|plan|run|start|create|use)\b", q):
            task = re.sub(
                r"^.*?(?:spawn|plan|run|start|create)(?:\s+\d+)?\s+"
                r"(?:ephemeral\s+)?(?:subagents?|sandboxes?)\s*"
                r"(?:in\s+sandboxes?\s*)?(?:to|for)?\s*",
                "", q_raw, flags=re.I).strip(" .")
            if len(task) < 8:
                task = q_raw
            count_m = re.search(r"\b([123])\s+(?:subagents?|sandboxes?)\b", q)
            ttl_m = re.search(r"\b(15|30|60)\s*(?:min|minute)", q)
            bud_m = re.search(r"\$\s*(0\.5|1(?:\.0+)?|2(?:\.0+)?)\b", q)
            data = _sbx.create_plan(
                actor, task, named_repo,
                int(count_m.group(1)) if count_m else None,
                int(ttl_m.group(1)) if ttl_m else None,
                float(bud_m.group(1)) if bud_m else None)
            run = data["runs"][0]
            if _sbx._can_approve(actor):
                _sbx.approve(actor, run["id"])
                return ("Planned and approval recorded. "
                        + _sbx.summary_text(actor)
                        + " Open Runs for sandbox cards, logs and diffs.")
            return ("Sandbox plan requested; a workspace admin/owner must "
                    "approve before anything spins up. "
                    + _sbx.summary_text(actor)
                    + " Open Runs to track it.")
    except (PermissionError, ValueError) as e:
        return f"Sandbox request not done: {e}"
    return _sbx.summary_text(actor)

def ask(question, user=None, history=None, confidence=None, actor_role=None, identity=None):
    """Relevant answers + hands-free actions for the whole site.

    Returns answer + actions[] the client executes (navigate, toggles,
    select/search, copy, connect, sleep...). Server-side actions (scan,
    add, repro, disconnect, checklist) run here. Unknown/low-confidence
    input clarifies instead of dumping irrelevant state.
    """
    q_raw = question.strip() if isinstance(question, str) else ""
    if not isinstance(history, list): history = []
    if not isinstance(confidence, (int, float)) or isinstance(confidence, bool):
        confidence = None
    q = _norm_q(q_raw)
    # Early deterministic connector-status shortcut: this question must
    # never queue behind the rate-limited free brain or pay for
    # state/memory/repo resolution first. Member path previously sat
    # behind earlier intents + queued brain jobs and surfaced the old
    # "rate-limited, try again in 46s" bubble, while anonymous (no
    # workspace/history) answered instantly.
    if q and (re.search(r"\b(what|which|show|list)\b.*\bconnected\b", q)
              or re.search(r"\bconnected\b.*\b(workspace|account|accounts)\b", q)
              or re.search(r"\b(connectors? connected|connected connectors?)\b", q)) \
            and not _is_concept_question(q):
        _ident = identity if isinstance(identity, dict) else {}
        _ws = _ident.get("workspace_id") if actor_role not in (None, "owner") else None
        _scope = _ident.get("scope") if actor_role != "anonymous" else None
        cat = connectors_catalog({"role": actor_role or "owner",
                                  "github": user,
                                  "workspace_id": _ws,
                                  "scope": _scope})
        conn = ", ".join((c.get("name") or c["provider"]) +
                         (f" ({c['account']})" if c.get("account") else "")
                         for c in cat["connected"]) or "none yet"
        whose = ("Connected for the owner" if actor_role in (None, "owner")
                 else "Connected for you")
        me = (f" You're connected as {user['login']}."
              if user and user.get("login")
              else " You can connect your own GitHub and Box there.")
        return {"answer": f"{len(cat['connectors'])} connectors in the catalog. "
                          f"{whose}: {conn}." + me,
                "woke": False, "action": "connector_status", "actions": [],
                "phase": public_phase({"role": actor_role or "owner",
                                       "github": user,
                                       "workspace_id": _ws,
                                       "scope": _scope}),
                "mode": ("own-github" if user and user.get("token")
                         else "not-connected"),
                "repo": None}
    # Route lock-down: server always passes actor_role. None is the
    # trusted internal/test caller (owner-equivalent); anonymous/member
    # chat is read-only for global state and never uses owner connector.
    can_global = actor_role is None or actor_role == "owner"
    from . import memory as _memory
    scope = (identity or {}).get("scope") if isinstance(identity, dict) else None
    if actor_role == "anonymous":
        scope = None  # anonymous: session-only, no personal persistence
    if can_global and not scope:
        scope = "owner"  # trusted/owner context, still scoped
    learned = _memory.extract(scope, q_raw) if scope else None
    own_github = bool(user and user.get("token"))
    # multi-step: "do X then Y then Z" runs each step in order, verifies, reports once
    parts = [x.strip(" .,") for x in re.split(r"\bthen\b|;|\bafter that\b", q_raw, flags=re.I)]
    parts = [x for x in parts if len(x) > 2]
    if len(parts) > 1 and not _is_hackathon_repo_request(q):
        results, hist = [], list(history or [])
        for part in parts:
            r = ask(part, user=user, history=hist, confidence=confidence, actor_role=actor_role, identity=identity)
            results.append(r)
            hist.append({"role": "user", "text": part})
            hist.append({"role": "assistant", "text": r["answer"]})
            if r.get("action") == "sleep" and part is not parts[-1]:
                pass  # later steps wake her again, order respected
        actions = [a for r in results for a in r.get("actions", [])]
        # drop duplicate navigations except the last destination
        navs = [a for a in actions if a.get("type") == "navigate"]
        if len(navs) > 1:
            actions = [a for a in actions if a.get("type") != "navigate"] + [navs[-1]]
        last = results[-1]
        return {"answer": " ".join(f"Step {i+1}: {r['answer']}" for i, r in enumerate(results)),
                "woke": any(r.get("woke") for r in results), "action": "multi_step",
                "actions": actions, "phase": last["phase"], "mode": last["mode"],
                "repo": last["repo"], "steps": [r["answer"] for r in results]}
    _ask_actor = {"role": actor_role or "owner", "github": user,
                  "workspace_id": (identity or {}).get("workspace_id") if isinstance(identity, dict) else None,
                  "scope": scope, "github_connected": own_github}
    st = state(_ask_actor); ph = public_phase(_ask_actor)
    history = [h for h in (history or []) if isinstance(h, dict)][-10:]
    ctx = " ".join(str(h.get("text", "")) for h in history).lower()
    uctx = " ".join(str(h.get("text", "")) for h in history
                    if h.get("role") == "user").lower()
    woke = ph["name"] == "sleeping"
    workspace_id = ((identity or {}).get("workspace_id") or scope) \
        if isinstance(identity, dict) and not can_global else None
    ws_repos = workspace_watchlist_repos(workspace_id) \
        if workspace_id and not can_global else []
    ws_rows = workspace_hackathon_rows(workspace_id) \
        if workspace_id and not can_global else []
    # Default repo is actor-scoped: owner -> global watchlist; member ->
    # their workspace selection; anonymous -> the public product repo.
    # Never another user's repo as a silent fallback.
    if can_global:
        default_repo = (st["watchlist"][0]["repo"] if st["watchlist"] else
                        (st["snapshots"][0]["repo"] if st["snapshots"]
                         else SPRITEOPS_REPO))
    elif actor_role == "anonymous":
        default_repo = None
    else:
        default_repo = ws_repos[0] if len(ws_repos) == 1 else None
    named_repo, ambiguous = _resolve_repo(
        q_raw, q, st, user, actor_role=actor_role,
        workspace_repos=ws_repos)
    ask_ctx = _load_context(scope)
    if not named_repo and re.search(r"\b(it|that one|that repo)\b", q) and \
            re.search(r"\b(scan|check|status|report|pull up|open|show|add|watch)\b", q):
        named_repo = ask_ctx.get("last_repo") or \
            (ask_ctx.get("last_repos") or [None])[0]
    repo = named_repo or default_repo
    run = st["runs"][0] if st["runs"] else None
    digest = st["snapshots"][0]["digest"] if st["snapshots"] else ""

    def done(a, actions=None, act=None, sleep=False, preserve_phase=False):
        actions = actions or []
        if sleep:
            return {"answer": a, "woke": False, "action": "sleep",
                    "actions": [{"type": "sleep"}], "phase": (set_phase("sleeping", "Idle", repo), public_phase(_ask_actor))[1],
                    "mode": st["mode"], "repo": repo}
        if woke and not a.startswith(("You woke me", "Hi,")):
            a = "You woke me, I'm awake now. " + a
        return {"answer": a, "woke": woke, "action": act, "actions": actions,
                "phase": public_phase(_ask_actor) if preserve_phase else (set_phase("awake", "Awake · talking with you", repo), public_phase(_ask_actor))[1],
                "mode": st["mode"], "repo": repo}
    def nav(view):
        return {"type": "navigate", "view": view}
    def nav_if(view):
        # Info answers stay in chat (Ask input lives on overview);
        # navigate only when the user explicitly asked to open/show.
        return [nav(view)] if re.search(r"\b(open|show|go to|take me|pull up)\b", q) else []
    def denied(what):
        if actor_role == "anonymous":
            msg = (f"{what} is owner-only. You're browsing read-only: "
                   "sign in with WorkOS for your own workspace, or connect "
                   "the owner GitHub account for global actions.")
        else:
            msg = (f"{what} is owner-only for the global demo. Use your "
                   "own workspace on Connectors for your watchlist and "
                   "approvals; global actions need the owner GitHub account.")
        return done(msg, act="denied")

    if not q:
        return done("Say that again? I didn't catch anything.", act="clarify")
    # follow-up yes/do-it resolves from context, never guesses a new topic
    if re.fullmatch(r"(yes|yeah|yep|do it|go ahead|please do|ok|okay|again|run it again)[.! ]*", q):
        if ask_ctx.get("last_intent") == "hackathon_sweep" and ask_ctx.get("last_repos"):
            q = "add them to watch"
        elif "scan" in uctx or "check" in uctx: q = "run a scan"
        elif "digest" in uctx: q = "regenerate digest"
        elif "sweater" in uctx: q = "turn sweater on"
        elif "sleep" in uctx: q = "sleep now"
        else:
            return done("Yes to what? Tell me the action, like scan, open the digest, or sleep now.", act="clarify")
    if ambiguous and re.search(r"\b(pull up|open|show|scan|check|watch|add|status|report)\b", q):
        return done("Which one: " + ", ".join(ambiguous) + "? Say the full owner/name.", act="clarify")
    # low-confidence transcript with no clear command: clarify, don't act
    strong = re.search(r"\b(sleep now|scan|digest|sweater|connect|disconnect|status|pull up|open|show|watch|add|repro|hey|hello|hi|explain|how (?:do you|does (?:it|this|spriteops)) works?|how it works)\b", q)
    if confidence is not None and confidence < 0.45 and not strong:
        return done(f"I heard “{q_raw}” but I'm not sure that's right. Say yes if it is, or repeat it.",
                    act="clarify")

    # 1) sleep / stop: immediate, no spoken lecture
    if re.search(r"\b(sleep now|go to sleep|go sleep|sleep|rest now|shut up|be quiet|quiet now|stop talking)\b", q) \
            and not re.search(r"\b(why|how|when|what|sleep to zero|sleep mode mean)\b", q):
        if not can_global:
            # Honest member sleep: pause in this browser only. The
            # shared Sprite stays up; only the owner sleeps it.
            return done(
                "Pausing here in your browser. The shared Sprite stays "
                "up for everyone — sleeping it is owner-only. Talk "
                "to me when you need me.",
                [{"type": "sleep_local"}], act="sleep_local")
        return done("Sleeping now.", sleep=True)
    if re.search(r"\bstop listening\b|\b(always listening|background listening|listening)\b.*\boff\b|\bturn off\b.*\blistening\b", q):
        return done("Background listening off. I won't hear you until you turn it back on or tap Talk.",
                    [{"type": "listen", "on": False}])
    if re.search(r"\b(always listening|background listening)\b.*\bon\b|\bturn on\b.*\blistening\b|\bkeep listening\b", q):
        return done("Always listening on. Just say hey, or give me a command.",
                    [{"type": "listen", "on": True}])
    if re.search(r"\bvoice\b.*\boff\b|\bturn off\b.*\bvoice\b|\btext only\b", q):
        return done("Voice feedback off. I'll type my replies instead.", [{"type": "voice", "on": False}])
    if re.search(r"\bvoice\b.*\bon\b|\bturn on\b.*\bvoice\b|\bspeak to me\b", q):
        return done("Voice feedback on. I'll speak my replies and type them as I go.",
                    [{"type": "voice", "on": True}])
    if re.search(r"\bsleep to zero\b", q) and re.search(r"\b(on|off|enable|disable|turn)\b", q):
        on = not re.search(r"\boff\b|\bdisable\b", q)
        if not can_global:
            return done(
                f"Pause-here timer {'on — this browser pauses after ten minutes idle; the shared Sprite stays up' if on else 'off — this browser stays awake'}. "
                "Sleeping the shared Sprite is owner-only.",
                [nav("settings"), {"type": "sleepzero", "on": on}],
                act="sleepzero")
        return done(f"Sleep to zero {'on, I sleep after ten minutes awake' if on else 'off, I stay awake'}.",
                    [nav("settings"), {"type": "sleepzero", "on": on}])
    # sweater explicit state
    if "sweater" in q and re.search(r"\b(on|off|toggle|wear|put|turn|switch|enable|disable|remove)\b", q):
        if re.search(r"\boff\b|\bdisable\b|\bremove\b", q):
            return done("Sweater Mode off, clean design back.", [{"type": "sweater", "on": False}])
        if re.search(r"\bon\b|\benable\b|\bwear\b", q):
            return done("Sweater Mode on, peak knit, same agent underneath.", [{"type": "sweater", "on": True}])
        return done("Toggling Sweater Mode.", [{"type": "sweater", "on": None}])
    # "add them to watch" resolves from the last sweep/list context
    if re.search(r"\b(add|watch|track)\b.*\b(them|those|these)\b", q) \
            and not _is_hackathon_repo_request(q):
        if not can_global:
            return denied("Adding to the global watchlist")
        targets = ask_ctx.get("last_repos") or []
        if not targets:
            return done("Which repos? Ask me to look through your GitHub repos first, "
                        "or name one like owner/name and I'll add it.", act="clarify")
        already = {w["repo"] for w in st["watchlist"]}
        added = []
        for t in targets:
            if t not in already:
                add_watch(t); added.append(t)
        verified = {w["repo"] for w in state({"role":"owner"})["watchlist"]}
        ok = all(t in verified for t in targets)
        return done(f"Added {len(added)} new ({', '.join(added) if added else 'none'}), "
                    f"{len(targets) - len(added)} already watching. "
                    f"Verified on your watchlist: {len(targets)} repo(s)"
                    + ("." if ok else ", but verification failed for some.")
                    + " Opening Watchlist.", [nav("watchlist")], act="add_context_repos")
    # --- write/draft requests: finish now with the draft, never hang ---
    _mem_style = ""
    if scope:
        for _r in _memory.recall(scope, 20):
            if _r["key"] == "draft.style":
                _mem_style = _r["value"].lower()
    _last_draft = ""
    for _h in reversed(history):
        if _h.get("role") == "assistant" and len(str(_h.get("text", ""))) > 120:
            _last_draft = str(_h["text"]); break
    if re.search(r"\b(what do you remember|what have you learned|your memory)\b", q):
        if not scope:
            return done("Sign in with WorkOS and I will remember your preferences "
                        "in your own workspace. Anonymous chats are not stored.")
        rows = _memory.recall(scope, 20)
        return done("I remember: " + ("; ".join(r["value"] for r in rows)
                    if rows else "nothing yet. Tell me a preference or correct "
                    "me and I will keep it in your workspace."))
    _fm = re.search(r"\bforget\s+(.+)", q_raw, re.I)
    if _fm and not scope:
        return done("Nothing to forget: anonymous chats are not stored. "
                    "Sign in with WorkOS and your workspace memory is "
                    "yours to view and delete.")
    if _fm and scope:
        n = _memory.forget(scope, _fm.group(1).strip(" ."))
        return done(f"Forgotten ({n} item(s) removed from your workspace memory)."
                    if n else "I had nothing matching that in your workspace memory.")
    def _link_ctx():
        # Product draft = about SpriteOps itself. A signed-in member
        # asking for "my/the submission" without naming SpriteOps gets
        # their own workspace repo; owner/anonymous get the public
        # SpriteOps/Hack-mas context. Explicit other repo always wins.
        product = not (named_repo and named_repo.lower()
                       != SPRITEOPS_REPO.lower()) and (
            can_global or actor_role == "anonymous"
            or "spriteops" in q or "hack-mas" in q or "hackmas" in q)
        return resolve_link_context(
            st, actor_role=actor_role, identity=identity,
            named_repo=named_repo, workspace_repos=ws_repos,
            workspace_rows=ws_rows, product=product)
    def _link_blocked(ctx):
        if ctx.get("ambiguous"):
            return done("Which repo is this for: "
                        + ", ".join(ctx["ambiguous"])
                        + "? Say the full owner/name and I will use "
                        "exactly that repo - I won't guess between "
                        "your repos.", act="clarify")
        if ctx.get("unavailable"):
            return done(ctx["unavailable"], act="clarify")
        return None
    if re.search(r"\b(what'?s left|what is left|left before|remaining|still (need|to do))\b", q) \
            and re.search(r"\b(submission|submit|hack-?mas|hackathon|deadline)\b", q):
        ctx = _link_ctx(); blocked = _link_blocked(ctx)
        if blocked:
            return blocked
        if ctx["product"]:
            # Remaining work, phrased as actions. The saved checklist
            # row can be stale/mislinked, so never parrot its labels.
            return done("Still to do before submission: record the 60-90s "
                        "demo; publish the public post tagging @flydotio "
                        "(approval first); submit before 2 Jan 2027, "
                        "09:00 WAT. Already done: public code repo synced "
                        "and submission draft written on request. Nothing "
                        "gets posted or submitted without approval.")
        row = ctx.get("row") or {}
        left = [i["label"] for i in (row.get("checklist") or [])
                if not i.get("done")]
        bits = [f"For {ctx['repo']}"]
        if row.get("name"):
            bits.append(f"({row['name']})")
        bits.append("still to do: "
                    + ("; ".join(left) if left else
                       "record the demo, publish the public post, submit")
                    + ".")
        bits.append("Demo: " + (ctx["demo"] or "not set yet") + ".")
        bits.append("Deadline: " + (ctx["deadline"] or "not set yet") + ".")
        bits.append("Nothing gets posted or submitted without approval.")
        return done(" ".join(bits))
    _shorter = bool(re.search(r"\b(shorter|more concise|condense|trim it)\b", q))
    _is_sub_draft = bool(re.search(
        r"\b(draft|write|make|create|prepare)\b", q) and re.search(
        r"\b(submission|hack-?mas|hackathon entry)\b", q)) or \
        (_shorter and _last_draft and "spriteops" in _last_draft.lower())
    if _is_sub_draft:
        ctx = _link_ctx(); blocked = _link_blocked(ctx)
        if blocked:
            return blocked
        set_phase("writing", "Writing submission draft")
        text = _submission_draft(st, _mem_style, shorter=_shorter,
                                 ctx=ctx)
        saved = ""
        if can_global:
            save_artifact("submission-draft",
                          f"{ctx['repo']} submission draft",
                          text, log=True)
            saved = " Saved to Artifacts."
        elif scope:
            _memory.remember(scope, "draft.latest", text[:500], "draft")
            saved = " Saved in your workspace memory."
        if scope:
            _memory.remember(scope, "task.submission-draft",
                             "Submission draft requests: write it immediately "
                             "and show/save it; never wait on the brain.",
                             "lesson")
        set_phase("done", "Submission draft ready")
        note = " Remembered: short drafts." if learned else ""
        return done(text + "\n\nDone." + saved + note,
                    act="submission_draft", preserve_phase=True)
    if not scope and re.search(r"\b(remember|i prefer|from now on)\b", q):
        return done("I can remember that in your own workspace once you sign "
                    "in with WorkOS. Anonymous chats are not stored, so "
                    "nothing was saved.")
    if learned and not _is_sub_draft and not re.search(r"\b(build|scan|open|show)\b", q):
        return done("Remembered for your workspace: " + learned["value"] +
                    " I will apply it from now on; say forget it to remove.")
    if re.fullmatch(r"(do it|that thing|fix it|handle it|go ahead)[.! ]*", q):
        return done("Do what exactly? Name the task, repo, or page and I will "
                    "do it now — I will not guess and claim it is done.")

    if re.search(r"\b(workos|workspace roles?|viewer|member|admin)\b", q) \
            and re.search(r"\b(explain|what|how|roles?)\b", q):
        return done("WorkOS sign-in gives you your own workspace. "
                    "Viewer: read + request (watch/sandbox requests go "
                    "to approvals). Member: act inside the workspace. "
                    "Admin: invite/remove members, set roles, approve "
                    "requests and change workspace preferences. Owner: "
                    "everything, plus global SpriteOps controls. "
                    "Anonymous visitors are read-only.")
    if re.search(r"\b(sandbox|subagent)s?\b", q) and re.search(
            r"\b(preference|budget|harness|ttl|approval|change|setting)s?\b", q) \
            and not re.search(r"\b(spawn|plan|run|start|stop|status)\b", q):
        return done("Sandbox count, TTL, budget cap, approval "
                    "requirement and account connection are per-"
                    "workspace preferences: change and save them in "
                    "Runs > Sandboxes (admin/owner), and new plans "
                    "prefill from them. The clean harness template is "
                    "platform-preconfigured; you never configure "
                    "checkpoints or env. Spending still needs explicit "
                    "approval inside the cap.")
    _sbx_answer = _sandbox_ask(q, q_raw, user, actor_role, identity,
                               scope, named_repo)
    if _sbx_answer is not None:
        set_phase("done", "Sandbox request handled")
        return done(_sbx_answer, nav_if("runs"), act="sandboxes",
                    preserve_phase=True)

    # Repo reports: fresh GitHub + live app + watch scan, source-labelled.
    # Must run before generic GitHub-activity/connector/scan intents, which
    # used to answer "zero changes" from the issue/PR snapshot alone.
    if not named_repo and re.search(
            r"\b(report|what changed|changes?|commits?|yesterday|today|this week|"
            r"last week|github|live|synced|sync)\b", q):
        hist_text = " ".join(str(h.get("text", "")) for h in history)
        hm = re.search(r"([\w.-]+/[\w.-]+)", hist_text)
        hist_repo = hm.group(1).strip(".,!?") if hm else None
        # Client history is not proof of ownership: a member may only
        # inherit a repo already in their workspace. Cached chat from
        # another user must never select the owner's repo.
        if hist_repo and (can_global or hist_repo in ws_repos):
            named_repo = hist_repo
        elif "spriteops" in hist_text.lower() and can_global:
            named_repo = "CrypJoHub/spriteops"
        elif re.search(r"\b(what changed|changes? today|activity today|what did you do)\b", q):
            # Owner/anonymous: the public product. Member: their single
            # workspace repo; several/none -> ask below via no target.
            named_repo = ("CrypJoHub/spriteops" if can_global
                          else (ws_repos[0] if len(ws_repos) == 1
                                else None))
        elif ask_ctx.get("last_repo") and re.search(
                r"^(and\s+)?(yesterday|today|this week|last week|again)\b|\b(sync|synced|live app)\b", q):
            named_repo = ask_ctx["last_repo"]
        if named_repo:
            repo = named_repo
    if re.search(r"\b(what did you do|your activity|activity report|what happened)\b", q) \
            and not named_repo:
        if not can_global:
            return done("Your activity is in your workspace and sandbox history. "
                        "The owner's global activity is not visible to you.",
                        act="activity_report")
        return done(activity_report(q), act="activity_report")
    if _is_repo_report_query(q, named_repo):
        target = named_repo
        scan_note = ""
        # Owner "report on/scan/status report" still runs the real watch
        # cycle and saves a digest; read-only users get the fresh report
        # without a global mutation or a denial.
        if can_global and re.search(
                r"\b(scan|status report|report on|regenerate|refresh)\b", q) \
                and not re.search(r"\b(commits?|how many|what changed)\b", q):
            try:
                r = watch(target, "voice")
                n = sum(len(v) for v in r["diff"].values())
                scan_note = (f"\nWatch scan just ran via {r['mode']}: {n} issue/PR "
                             "change(s) since the previous snapshot; digest saved "
                             "as an artifact.")
            except Exception as e:
                scan_note = f"\nWatch scan failed: {e}. The GitHub/live sources above are still fresh."
        set_phase("searching", f"Reporting on {target} from GitHub, live app and watch scan")
        try:
            answer = repo_report(target, q, user, can_global) + scan_note
            set_phase("done", f"Repo report ready: {target}")
        except Exception as e:
            set_phase("error", f"Repo report failed: {str(e)[:100]}")
            answer = (f"I couldn't build a truthful report on {target}: {e}. "
                      "I won't call that zero changes.")
        if can_global:
            _save_context({"last_repo": target, "last_intent": "repo_report"}, scope)
            log_event("repo-report", answer[:300], target)
        return done(answer, nav_if("watchlist"), act="repo_report",
                    preserve_phase=True)

    # hackathon repo sweep: look through repos, sort hackathon-linked, add to watch.
    # Must run before generic watchlist/hackathon/status intents, which used to
    # swallow this request and repeat the default watched repo.
    if _is_hackathon_repo_request(q):
        # Bare "watchlist" is a noun ("show ... in my watchlist"), not an
        # add command; only verbs add.
        if not can_global and not own_github:
            return done("Connect your own GitHub on Connectors and I'll sweep "
                        "your repos. I won't use the owner's connector for "
                        "another user.", [nav("connectors")], act="denied")
        want_add = bool(re.search(r"\b(add|watch|track|monitor)\b"
                                  r"|\b(put|save)\b.*\bwatchlist\b", q)) \
            and not re.search(r"\b(which|what).*\b(watching|watchlist)\b", q)
        if want_add and not can_global:
            return denied("Adding hackathon repos to the global watchlist")
        set_phase("searching", "Checking your GitHub repos for hackathon projects")
        try:
            sweep = find_hackathon_repos(user, st)
        except Exception as e:
            set_phase("error", f"Hackathon repo sweep failed: {str(e)[:120]}")
            return done(f"I couldn't look through your GitHub repos: {e}. "
                        "Connect GitHub on the Connectors page and ask me again.",
                        [nav("connectors")], preserve_phase=True)
        ranked, possible = sweep["ranked"], sweep["possible"]
        already = {w["repo"] for w in st["watchlist"]}
        added, was_watching = [], []
        if want_add:
            for r in ranked:
                if r["full_name"] in already:
                    was_watching.append(r["full_name"])
                else:
                    add_watch(r["full_name"]); added.append(r["full_name"])
        names = "; ".join(f"{r['full_name']} ({r['evidence'][0]})" for r in ranked[:8])
        if len(ranked) > 8:
            names += f"; and {len(ranked) - 8} more"
        body = [f"# Hackathon repo sweep", f"Source: {sweep['source']}",
                f"Checked: {sweep['checked']} repos", "",
                "## Hackathon-linked (ranked)"]
        body += [f"- {r['full_name']} — score {r['score']}: {', '.join(r['evidence'])}"
                 for r in ranked] or ["- none found"]
        if possible:
            body += ["", "## Possible, not added (weak signal)"] + \
                    [f"- {r['full_name']} — score {r['score']}: {', '.join(r['evidence'])}"
                     for r in possible]
        if want_add:
            body += ["", f"Added to watchlist: {', '.join(added) or 'none new'}",
                     f"Already watching: {', '.join(was_watching) or 'none'}"]
        if can_global:
            save_artifact("hackathon-sweep", "hackathon repos", "\n".join(body), log=True)
            log_event("hackathon-sweep",
                  f"Checked {sweep['checked']} repos, {len(ranked)} hackathon-linked"
                  + (f", added {len(added)} to watchlist" if want_add else ""))
        total_watch = len(state({"role":"owner"})["watchlist"]) if want_add else len(already)  # verified re-read
        if not ranked:
            answer = (f"I checked {sweep['checked']} repos via {sweep['source']} and found none "
                      "with a clear hackathon link in their name, description, topics, homepage or README. "
                      + (f"{len(possible)} had a weak signal only: "
                         + ", ".join(r["full_name"] for r in possible[:5])
                         + ". I didn't add those. " if possible else "")
                      + "Tell me a repo name and I'll add it directly.")
        elif want_add:
            answer = (f"Checked {sweep['checked']} repos via {sweep['source']}. "
                      f"{len(ranked)} hackathon-linked, ranked: {names}. "
                      f"Added {len(added)} new to your watchlist"
                      + (f" ({', '.join(added)})" if added else "")
                      + (f", {len(was_watching)} already watching" if was_watching else "")
                      + f". Watchlist now has {total_watch}. Opening Watchlist.")
        else:
            answer = (f"Checked {sweep['checked']} repos via {sweep['source']}. "
                      f"{len(ranked)} hackathon-linked, ranked: {names}. "
                      "Say add them to watch and I'll put them on your watchlist.")
        if possible and ranked:
            answer += (f" {len(possible)} more had only a weak signal "
                       f"({', '.join(r['full_name'] for r in possible[:3])}), left off.")
        set_phase("done", f"Hackathon sweep: {len(ranked)} linked of {sweep['checked']} checked")
        _save_context({"last_repos": [r["full_name"] for r in ranked],
                       "last_repo": ranked[0]["full_name"] if ranked else None,
                       "last_intent": "hackathon_sweep"}, scope)
        return done(answer, [nav("watchlist")], act="hackathon_sweep", preserve_phase=True)
    # GitHub activity analytics: active days / streak / commits / PRs / issues
    if _is_github_activity_query(q):
        if not can_global and not own_github:
            return done("Connect your own GitHub on Connectors for your "
                        "activity report. I won't report the owner's account "
                        "to another user.", [nav("connectors")], act="denied")
        set_phase("searching", "Checking your GitHub activity")
        try:
            rep = github_activity(q, user)
            if can_global: log_event("github-activity", rep[:300])
            set_phase("done", "GitHub activity report ready")
            return done(rep, act="github_activity", preserve_phase=True)
        except Exception as e:
            set_phase("error", f"GitHub activity failed: {str(e)[:100]}")
            return done(f"I couldn't check your GitHub activity: {e}. "
                        "Connect GitHub on the Connectors page and ask me again.",
                        [nav("connectors")], preserve_phase=True)
    # connector account status report (any connected connector)
    if _is_github_profile_query(q):
        if not can_global and not own_github:
            return done("Connect your own GitHub on Connectors for your "
                        "profile report. I won't report the owner's account "
                        "to another user.", [nav("connectors")], act="denied")
        set_phase("searching", "Checking your GitHub profile")
        try:
            rep = github_profile(q, user)
            if can_global: log_event("github-profile", rep[:300])
            set_phase("done", "GitHub profile report ready")
            return done(rep, act="github_profile", preserve_phase=True)
        except Exception as e:
            set_phase("error", f"GitHub profile failed: {str(e)[:100]}")
            return done(f"I couldn't check your GitHub profile: {e}. "
                        "Connect GitHub on the Connectors page and ask me again.",
                        [nav("connectors")], preserve_phase=True)
    _conn_actor = {"role": actor_role or "owner", "github": user,
                   "workspace_id": workspace_id, "scope": scope}
    conn_q = _connector_status_query(q, actor=_conn_actor)
    if conn_q:
        set_phase("searching", f"Checking {conn_q} connector status")
        try:
            rep = connector_status(conn_q, user, st, actor=_conn_actor)
        except Exception as e:
            rep = {"answer": f"I couldn't check that connector: {e}. Opening Connectors.",
                   "errors": [str(e)]}
        if can_global:
            save_artifact("connector-status", str(conn_q), rep["answer"], log=True)
            log_event("connector-status", rep["answer"][:300])
            _save_context({"last_connector": conn_q, "last_intent": "connector_status"}, scope)
        set_phase("error" if rep.get("errors") else "done",
                  f"Connector status: {conn_q}" + (" with errors" if rep.get("errors") else " ok"))
        actions = [nav("connectors")]
        if conn_q not in ("all", "github"):
            actions.append({"type": "conn_search", "value": str(conn_q).replace("_", " ")})
        return done(rep["answer"] + " Opening Connectors.", actions,
                    act="connector_status", preserve_phase=True)
    # connect / disconnect / test / search connectors
    if re.search(r"\b(flow|dispatch|approval|approve|pending send|connector flow)\b", q):
        if not can_global:
            return done("Connector flow and dispatch approvals are owner-only. "
                        "Your connectors and workspace approvals are on Connectors.",
                        [nav("connectors")], act="denied")
        fs = flow_state(); fl = fs["flow"]
        pend = [d for d in fs["dispatches"] if d["status"] == "pending_approval"]
        blocked = [d for d in fs["dispatches"] if d["status"].startswith("blocked")]
        conn = [d["label"] for d in fs["destinations"] if d["connected"]]
        if re.search(r"\b(run|start|trigger)\b.*\bflow\b|\bflow\b.*\b(run|now)\b", q):
            if not can_global:
                return denied("Running the global connector flow")
            return done(f"Running the flow for {repo} now: wake, scan, repro, draft, then "
                        "dispatches wait for your approval. Nothing sends without you.",
                        [{"type": "flow_run", "repo": repo}, nav("connectors")])
        if re.search(r"\bapprove\b", q) and pend:
            return done(f"{len(pend)} dispatch(es) awaiting approval on Connectors. "
                        "Approve each one there so you see exactly what sends where.",
                        [nav("connectors")])
        return done(f"Connector flow for {fl.get('repo') or repo}: "
                    f"{'enabled' if fl['enabled'] else 'not enabled yet'}, "
                    f"{len(fl['destinations'])} destination(s) selected, "
                    f"connected destinations: {', '.join(conn) or 'none yet'}, "
                    f"{len(pend)} awaiting approval, {len(blocked)} blocked. "
                    "Opening the flow builder.", [nav("connectors")])
    if re.search(r"\bsearch\b.*\bconnectors?\b|\bfind\b.*\bconnector\b", q):
        term = re.sub(r".*\b(?:for|connector[s]?)\b", "", q).strip(" ?") or ""
        return done(f"Opening Connectors{(' and searching for ' + term) if term else ''}.",
                    [nav("connectors"), {"type": "conn_search", "value": term}])
    if re.search(r"\btest\b.*\bconnector\b|\bconnector\b.*\b(test|working|live)\b", q):
        if st["mode"] == "own-github":
            msg = (f"Test Connector — success. Your own GitHub"
                   f"{' (' + user['login'] + ')' if user and user.get('login') else ''} "
                   "is connected and live for this workspace. "
                   "Opening Connectors.")
        elif st["mode"] == "sprites-connector":
            msg = ("Test Connector — success. GitHub connector live. "
                   "Opening Connectors.")
        else:
            msg = (f"Test Connector — not connected yet (mode is "
                   f"{st['mode']}). Connect your own GitHub on "
                   "Connectors, then test again.")
        return done(msg, [nav("connectors"), {"type": "test_connector"}],
                    act="test_connector")
    if "disconnect" in q:
        login = (user or {}).get("login")
        ident = identity if isinstance(identity, dict) else {}
        gone = disconnect_github(
            login=login, sid=(user or {}).get("sid"),
            actor_id=ident.get("actor_id"), scope=scope,
            workspace_id=workspace_id)
        if gone:
            return done(
                f"Disconnected {login or 'your GitHub'}. Your session "
                "and workspace-bound GitHub token are deleted, so it "
                "won't reconnect itself.",
                [nav("connectors"), {"type": "disconnect"}],
                act="disconnect")
        return done("You're not connected with your own GitHub session, so there's nothing to disconnect.",
                    [nav("connectors")])
    if re.search(r"\bconnect\b.*\bgithub\b|\bsign in\b|\blog ?in\b", q):
        if user:
            return done(f"You're already connected as {user['login']}. Opening Connectors.",
                        [nav("connectors")])
        return done("Taking you to GitHub to connect your own account. Your session, your repos, never the owner's.",
                    [nav("connectors"), {"type": "connect"}], act="connect")
    # copy thread / open latest
    if re.search(r"\bcopy\b.*\b(thread|digest)\b", q):
        return done("Copying the draft thread to your clipboard.",
                    [nav("digest"), {"type": "copy_thread"}])
    if re.search(r"\bopen\b.*\blatest\b|\blatest artifact\b", q) and not re.search(r"\bwhat\b", q):
        return done("Opening your latest digest artifact.", [nav("digest")])
    # hackathon checklist by voice
    m = re.search(r"\bmark\b (.+?) \b(done|complete|finished|undone|not done)\b", q)
    if m:
        if actor_role == "anonymous":
            return denied("Editing a hackathon checklist")
        ctx = _link_ctx(); blocked = _link_blocked(ctx)
        if blocked:
            return blocked
        h = ctx.get("row")
        if not h:
            return done(f"No hackathon linked yet for {ctx['repo']}. "
                        "Opening page 7 so we can link that exact repo "
                        "first.", [nav("settings")])
        label_q = m.group(1); done_flag = m.group(2) != "undone" and m.group(2) != "not done"
        hit = None
        for item in h["checklist"]:
            if any(w in item["label"].lower() for w in label_q.split() if len(w) > 2):
                item["done"] = done_flag; hit = item["label"]; break
        if not hit:
            return done("I couldn't match that to a checklist item: " +
                        ", ".join(i["label"] for i in h["checklist"]) + ".", [nav("settings")])
        if can_global:
            save_hackathon({**h, "checklist": h["checklist"]})
        else:
            save_workspace_hackathon(workspace_id,
                                     {**h, "checklist": h["checklist"]})
        left = [i["label"] for i in h["checklist"] if not i["done"]]
        return done(f"Marked “{hit}” {'done' if done_flag else 'not done'}. " +
                    (f"Still open: {', '.join(left)}." if left else "Checklist complete."),
                    [nav("settings")])
    # search / select repos
    if re.search(r"\bsearch\b.*\b(repos?|repositories)\b", q):
        term = re.sub(r".*\b(?:for|repos?|repositories)\b", "", q).strip(" ?") or ""
        return done(f"Opening Watchlist{(' and searching your repos for ' + term) if term else ''}.",
                    [nav("watchlist"), {"type": "repo_search", "value": term}])
    # add (+ optionally scan)
    want_scan = bool(re.search(r"\b(scan|check|run|status report|report on)\b", q)) \
        and not re.search(r"\b(what|when|how|why|last|did)\b", q)
    if re.search(r"\b(add|watch)\b", q) and named_repo and not re.search(r"\b(what|which|list)\b", q):
        if not can_global:
            if actor_role == "anonymous" or not workspace_id:
                return denied("Adding to a watchlist")
            c = db(); c.execute(
                "INSERT OR IGNORE INTO workspace_watchlist VALUES(?,?,?,?)",
                (workspace_id, named_repo, (user or {}).get("login") or "",
                 time.time())); c.commit(); c.close()
            if want_scan or re.search(r"\band\b", q):
                try:
                    r = workspace_watch(named_repo, workspace_id, user, "voice")
                    n = sum(len(v) for v in r["diff"].values())
                    return done(f"Added {named_repo} to your workspace watchlist and checked it via your GitHub: {n} issue/PR change(s). Opening Watchlist.",
                                [nav("watchlist"), {"type": "select_repo", "repo": named_repo}], preserve_phase=True)
                except Exception as e:
                    return done(f"Added {named_repo} to your workspace watchlist, but the first check failed: {e}",
                                [nav("watchlist"), {"type": "select_repo", "repo": named_repo}], preserve_phase=True)
            return done(f"Added {named_repo} to your workspace watchlist. Opening Watchlist.",
                        [nav("watchlist"), {"type": "select_repo", "repo": named_repo}])
        try:
            add_watch(named_repo)
        except Exception as e:
            return done(f"I couldn't add that: {e}. Use owner/name, like CrypJoHub/aegis-stream.")
        if want_scan or re.search(r"\band\b", q):
            try:
                r = watch(named_repo, "voice")
                n = sum(len(v) for v in r["diff"].values())
                return done(f"Added {named_repo} and checked its issues/PRs via {r['mode']}: {n} issue/PR change(s), digest saved. Opening Watchlist.",
                            [nav("watchlist"), {"type": "select_repo", "repo": named_repo}], preserve_phase=True)
            except Exception as e:
                return done(f"Added {named_repo} to your watchlist, but the first check failed: {e}",
                            [nav("watchlist"), {"type": "select_repo", "repo": named_repo}], preserve_phase=True)
        return done(f"Added {named_repo} to your watchlist. I'll diff it on every wake. Say scan and I'll check it now.",
                    [nav("watchlist"), {"type": "select_repo", "repo": named_repo}])
    # scan / status report / regenerate (fresh, real)
    if want_scan or re.search(r"\b(regenerate|refresh)\b.*\bdigest\b|\bmanual wake\b|\bwake up and\b", q):
        target = named_repo or repo
        if not named_repo and re.search(r"\b(regenerate|refresh)\b.*\bdigest\b", q) \
                and st["snapshots"]:
            target = st["snapshots"][0]["repo"]
        if not can_global:
            if actor_role == "anonymous":
                return denied("Manual Wake")
            if not target:
                return done("Which repo should I wake for? Name one from your workspace watchlist, like owner/name.",
                            act="clarify")
            if target not in ws_repos and not own_github:
                return done("Connect your own GitHub first, then Manual Wake runs only on your workspace repos.",
                            [nav("connectors")], act="denied")
            try:
                r = workspace_watch(target, workspace_id, user, "manual")
                n = sum(len(v) for v in r["diff"].values())
                return done(f"Manual Wake for your workspace: checked {target} via your GitHub, {n} issue/PR change(s). Digest saved in your workspace snapshot.",
                            [nav("watchlist"), {"type": "select_repo", "repo": target}],
                            preserve_phase=True)
            except Exception as e:
                return done(f"Manual Wake failed for {target}: {e}. No owner data was used.",
                            [nav("connectors" if "Connect your own GitHub" in str(e)
                                 or "Reconnect" in str(e) else "watchlist")],
                            preserve_phase=True)
        actions = []
        if re.search(r"\bpull up\b|\bopen\b|\bshow\b", q):
            actions += [nav("watchlist"), {"type": "select_repo", "repo": target}]
        if "digest" in q and re.search(r"\b(open|show|see)\b", q):
            actions = [nav("digest")]
        try:
            r = watch(target, "voice")
            n = sum(len(v) for v in r["diff"].values())
            lines = r["digest"].splitlines()
            open_line = lines[2] if len(lines) > 2 else ""
            changed = [f"{i['kind']} #{i['number']} {i['title']}"
                       for k in ("new", "changed", "closed") for i in r["diff"][k][:3]]
            extra = (" Changed: " + "; ".join(changed) + ".") if changed else " No new issue/PR changes since last wake."
            return done(f"Status report on {target}: checked issues/PRs via {r['mode']}, {n} issue/PR change(s). {open_line}.{extra} Digest saved as an artifact. This scan does not measure commits or live deploys.",
                        actions, preserve_phase=True)
        except Exception as e:
            return done(f"I tried to check {target}, but it failed: {e}. Connect GitHub on the Connectors page if that's the blocker.",
                        actions or [nav("connectors")], preserve_phase=True)
    # repro
    if re.search(r"\brepro\b|reproduce|smoke test", q) and re.search(r"\b(run|do|start)\b", q):
        if not can_global:
            return denied("Running repro scripts")
        r = run_repro("voice-smoke", "print('spriteops repro ok')")
        return done(f"Repro ran in the isolated sandbox, exit {r['exit']}, output saved as an artifact. Opening Runs.",
                    [nav("runs")], preserve_phase=True)
    # pull up / open a repo: navigate + select + last known status
    if named_repo and re.search(r"\b(pull up|open|show|bring up|go to|look at)\b", q):
        snap = _snapshot_for(named_repo) if can_global else None
        if snap:
            open_m = re.search(r"Open: (\d+)", snap["digest"])
            last = snap["digest"].splitlines()[-1] if snap["digest"] else ""
            info = (f"Last issue/PR snapshot {_fmt_wat(snap['ts'])}, "
                    f"{open_m.group(1) if open_m else '?'} open. {last} "
                    "Ask for a repo report for GitHub commits and live changes too.")
        else:
            info = "No issue/PR snapshot yet. Say scan and I'll check it fresh, or ask for a repo report."
        return done(f"Pulling up {named_repo} on your Watchlist. {info}",
                    [nav("watchlist"), {"type": "select_repo", "repo": named_repo}])
    # navigation to any page
    if re.search(r"\b(open|show|go to|take me to|bring up|pull up|switch to)\b", q):
        for key in sorted(_VIEWS, key=len, reverse=True):
            if re.search(r"\b" + re.escape(key) + r"\b", q):
                view = _VIEWS[key]
                extra = ""
                if view == "settings":
                    ctx = _link_ctx(); h = ctx.get("row")
                    if h:
                        left = [i["label"] for i in h["checklist"] if not i["done"]]
                        extra = f" {h['name'] or 'Hackathon'} for {h['repo']}, deadline {h['deadline'] or 'not set'}, checklist {len(h['checklist'])-len(left)}/{len(h['checklist'])} done."
                return done(f"Opening {view}.{extra}", [nav(view)])
    if re.search(r"^\s*(wake|wake up|hey|hi|hello)\b", q):
        return done("Hi, I'm awake now, what do you want me to do?")
    # --- relevant info questions (tight intents) ---
    if re.search(r"\b(my repos|list repos|repositories|which repos)\b", q):
        if not can_global and not own_github:
            return done("Connect your own GitHub on Connectors to list your repos. "
                        "I won't list the owner's repos for another user.",
                        [nav("connectors")], act="denied")
        try:
            repos = list_repos(user["token"] if user else None)
            names = ", ".join(r["full_name"] for r in repos[:8])
            return done(f"You have {len(repos)} repos. Most recent: {names}. Tell me which to pull up.",
                        nav_if("watchlist"))
        except Exception as e:
            return done(f"I couldn't load your repos: {e}")
    if (re.search(r"\bconnectors?\b", q) or re.search(r"\bgithub\b.*\b(connected|status)\b", q)
            or re.search(r"\b(what|which|show|list)\b.*\bconnected\b", q)
            or re.search(r"\bconnected\b.*\b(workspace|account|accounts)\b", q)) \
            and not _is_concept_question(q):
        cat = connectors_catalog({"role": actor_role or "owner",
                                  "github": user,
                                  "workspace_id": workspace_id,
                                  "scope": scope})
        conn = ", ".join((c["name"] or c["provider"]) +
                         (f" ({c['account']})" if c.get("account") else "")
                         for c in cat["connected"]) or "none yet"
        whose = "Connected for you" if not can_global else "Connected for the owner"
        me = f" You're connected as {user['login']}." if user else " You can connect your own GitHub and Box there."
        return done(f"{len(cat['connectors'])} connectors in the catalog. {whose}: {conn}." + me,
                    nav_if("connectors"))
    if re.search(r"\b(what are you doing|are you awake|your state|your status)\b", q) \
            or re.fullmatch(r"(status|status please)[.! ]*", q) \
            or ("status" in q and not named_repo
                and re.search(r"\b(you|your|spriteops|sprite)\b", q)):
        last = f" Last run: {run['summary']}." if run else " No runs yet."
        watching = f"Watching {repo} via {st['mode']}." if repo else \
            "No repo is selected for your workspace yet."
        return done(f"I'm awake ({ph['name']}). {watching}" + last)
    if re.search(r"\b(what changed|changes|diff|open issues|open prs|pull requests)\b", q):
        if not repo:
            return done("Which repo? Name one from your workspace, like owner/name. "
                        "I won't default to another user's repo.", act="clarify")
        return done(repo_report(repo, q, user, can_global), act="repo_report")
    if re.search(r"\b(artifacts?|saved files?)\b", q):
        return done(f"{st['totals']['artifacts']} artifact(s) on disk. Latest: "
                    f"{st['artifacts'][0]['title'] if st['artifacts'] else 'none yet'}.",
                    nav_if("artifacts"))
    if re.search(r"\b(digest|draft thread)\b", q) and not _is_concept_question(q):
        return done("Opening the Digest page with the latest digest and draft thread.", [nav("digest")])
    if re.search(r"\bidle\b", q) or (re.search(r"\b(cost|usage|spend|bill|price)\b", q)
            and re.search(r"\b(you|your|sprite|spriteops|fly|this|running)\b", q)):
        _actor=_sandbox_actor(user, actor_role, identity, scope)
        _sp=spend_summary(_actor)
        return done("Idle cost is zero while I sleep to zero. "
                    f"Model/builder spend: {fmt_usd(_sp['model_usd'])}. "
                    f"Sandbox metered spend: {fmt_usd(_sp['sandbox_usd'])} "
                    "(sub-cent shown to 4 decimals). Fly usage this "
                    "month: unavailable in-Sprite, check the Fly "
                    "dashboard -- unavailable is not $0.00.")
    if re.search(r"\b(watchlist|watching|which repo)\b", q):
        if can_global:
            wl = ", ".join(w["repo"] for w in st["watchlist"]) or repo
            return done(f"I'm watching {wl}.", nav_if("watchlist"))
        if actor_role == "anonymous":
            return done("Sign in for your own workspace watchlist. "
                        "Anonymous browsing shows the public SpriteOps "
                        "demo only.", nav_if("watchlist"))
        wl = ", ".join(ws_repos)
        return done(f"Your workspace watchlist: {wl}." if wl else
                    "Your workspace watchlist is empty. Add a repo "
                    "as owner/name on Connectors.",
                    nav_if("watchlist"))
    if re.search(r"\b(last run|run history|when did you)\b", q):
        if not run:
            return done("No runs yet. Tell me to run a scan and I'll do the first one now.")
        return done(f"Last run {time.strftime('%d %b %H:%M', time.localtime(run['ts']))}: {run['summary']}. "
                    f"{st['totals']['runs']} run(s) recorded.", nav_if("runs"))
    if re.search(r"\b(help|what can you do|commands|options)\b", q):
        return done("I can run the whole site hands-free. Say: pull up a repo, status report on it, scan it, "
                    "add it to the watchlist, open any page, regenerate or copy the digest, run a repro, "
                    "look through your GitHub repos and add the hackathon ones to watch, status report on any connected connector, "
                    "connect or disconnect GitHub, search repos or connectors, toggle Sweater, voice or "
                    "always listening, mark a hackathon checklist item done, or sleep now. I answer from live state.")
    if "sweater" in q:
        return done("Sweater Mode is my Ugliest Sweater skin for Hack-mas: peak knit and receipt logs, "
                    "same agent underneath. Say turn sweater on or off.")
    if re.search(r"\b(?:explain|describe|tell me(?: about)?|walk me through)\b.*\b(?:how (?:it|this|you|spriteops) works?|how you work|yourself|spriteops|architecture|what you do)\b"
                 r"|\bhow (?:do you|does (?:it|this|spriteops)) works?\b"
                 r"|\bhow it works\b|\bwhat do you do\b|\barchitecture\b", q):
        return done("I live on a Fly.io Sprite that sleeps to zero and wakes when you talk to me, open the site, "
                    "or a trigger fires. I watch the repos on your watchlist through GitHub, diff their issues "
                    "and pull requests against the snapshot saved on my persistent disk, and report what changed. "
                    "I can also scan a repo on command, run an isolated repro, write the digest and draft thread, "
                    "save artifacts, track a hackathon checklist, and run the whole site hands-free by voice. "
                    "Then I sleep again, so idle cost stays at zero. Your GitHub session is yours alone, and "
                    "connector credentials stay with the Fly gateway, never in my replies.")
    if re.search(r"\b(who are you|your name)\b", q):
        return done("I'm SpriteOps, your persistent repo watcher on Fly Sprites. I sleep to zero, wake on "
                    "trigger, diff your repos, and save digests to disk. Porcelain outside, serious underneath.")
    if re.search(r"\b(hack-?mas|hackathon|deadline|prize|submit|checklist)\b", q) \
            and not _is_concept_question(q):
        ctx = _link_ctx(); blocked = _link_blocked(ctx)
        if blocked:
            return blocked
        h = ctx.get("row")
        if h:
            left = [x["label"] for x in h["checklist"] if not x["done"]]
            return done(f"{h['name'] or 'Hackathon'} for {h['repo']}: deadline {h['deadline'] or 'not set'}. "
                        f"Checklist {len(h['checklist'])-len(left)}/{len(h['checklist'])} done"
                        + (f", still open: {', '.join(left)}." if left else ", all done.")
                        + (f" Next action: {h['next_action']}" if h.get("next_action") else "")
                        + " Opening page 7.", [nav("settings")])
        return done(f"No hackathon linked yet for {ctx['repo']}. Opening page 7: link that exact repo to its hackathon, "
                    "deadline, demo and post links, and I'll track countdown and checklist."
                    + (" Hack-mas itself: submit before 2 January, 09:00 WAT."
                       if ctx["product"] else ""), [nav("settings")])
    if re.search(r"\b(oauth|token|password|secret|credential|security|privacy)\b", q) \
            and not _is_concept_question(q):
        return done("Your GitHub token is encrypted on disk with a server secret, tied to your session only, "
                    "30-day cap, Disconnect deletes it. The owner's connector credential never touches the Sprite.")
    if re.search(r"\b(what time|what date|today|what day)\b", q) \
            and not re.search(r"\bin\s+(?!here\b)[a-z]", q):
        return done("It's " + time.strftime("%A %d %B %Y, %H:%M", time.localtime()) + " where my clock sits.")
    if "thank" in q:
        return done("Anytime.")
    if "joke" in q:
        return done("I would tell you a UDP joke, but you might not get it, and I would not know if you did. "
                    "Unlike my repo diffs, those I confirm.")
    mm = re.fullmatch(r"(?:what is|what's|calculate|compute)?\s*([\d\s\.\+\-\*\/\(\)%]+)[\?\s]*", q)
    if mm and any(c in mm.group(1) for c in "+-*/%"):
        expr = mm.group(1).strip()
        try:
            val = eval(expr, {"__builtins__": {}}, {})
            return done(f"{expr} = {val:g}" if isinstance(val, (int, float)) else f"{expr} = {val}")
        except Exception:
            pass
    # autonomous build/deploy request (commands only: "how do I build a
    # website?" is a general question for the brain, not a build order)
    if re.search(r"\b(build|make|create|deploy|ship)\b", q) and re.search(
            r"\b(app|site|website|api|service|sprite|machine|database|postgres|tool|page|bot|agent)\b", q) \
            and not re.match(r"(how|what|why|when|where|explain|tell me how)\b", q):
        try:
            set_phase("searching", "Planning build inside prepaid caps")
            planned = plan_build(q_raw, user, actor_role=actor_role); plan = planned["plan"]
            if plan["blocked"]:
                set_phase("done", f"Build plan ready, blocked: {plan['name']}")
                ans = (f"Plan ready for {plan['name']} ({plan['target']}"
                       + (", Postgres" if plan["database"] else "")
                       + f"), est ${plan['est_cost_usd']:.2f}, auto-stop {plan['ttl_hours']}h. "
                       "Blocked: " + "; ".join(plan["blocked"]) + ". "
                       + ("Payment needs your approval in Link: "
                          + planned["payment_approval"]["owner_command"]
                          + " — I never pay or add a card myself."
                          if planned.get("payment_approval") else ""))
                return done(ans, [nav("settings")], act="build_blocked", preserve_phase=True)
            if not can_global:
                set_phase("done", f"Build plan ready: {plan['name']}")
                return done(
                    f"Plan ready for {plan['name']} ({plan['target']}), est "
                    f"${plan['est_cost_usd']:.2f}, auto-stop {plan['ttl_hours']}h. "
                    "Executing builds on the shared Sprite is owner-only, so "
                    "nothing was built or deployed. Sign-in members can plan; "
                    "the owner executes inside caps.",
                    [nav("settings")], act="build_plan_only", preserve_phase=True)
            built = execute_build(q_raw, {}, user, actor_role=actor_role)
            set_phase("done" if built.get("executed") else "error",
                      f"Build {built['build']} "
                      + ("live" if built.get("executed") else "did not deploy"))
            return done(f"Built {built['build']} on my disk, target {built['target']}, "
                        f"est ${built['est_cost_usd']:.2f}, auto-stop in {plan['ttl_hours']}h. "
                        + (f"Open {built['url']}" if built.get("url") else built["note"])
                        + " Activity feed updated.", [nav("runs")], act="build", preserve_phase=True)
        except Exception as e:
            set_phase("error", f"Build failed: {str(e)[:120]}")
            return done(f"Build planning failed: {e}", act="build_error", preserve_phase=True)
    # general question / anything else: real LLM brain with tools
    try:
        r = brain_ask(q_raw, user, history, actor_role=actor_role, scope=scope)
        return done(r["answer"], r.get("actions") or [], act="brain", preserve_phase=True)
    except Exception as e:
        bs = brain_status()
        if not bs["configured"]:
            return done("My LLM brain isn't connected yet, so I can't answer general "
                        "questions properly. Free, no card: enable Fly managed OpenRouter "
                        "connector (free models only at $0 cap), or add an OpenRouter/Groq/"
                        "Gemini free key, or local Ollama. Meanwhile ask me to scan a repo, "
                        "report on a connector, or build inside caps.", act="brain_unconfigured")
        if re.search(r"\b(draft|write|compose|essay|email|post|thread|script|pitch|proposal|letter|summary)\b", q):
            set_phase("done", "Starter draft ready (brain rate-limited)")
            return done(_write_fallback(q_raw), act="write_fallback",
                        preserve_phase=True)
        if "rate-limited" in str(e):
            return done(f"My {e}. Meanwhile ask me to scan a repo or report on "
                        "a connector.", act="brain_rate_limited")
        return done(f"My brain hit an error: {e}. Try again, or ask me to scan a repo "
                    "or report on a connector.", act="brain_error")


# --- LLM brain tools + autonomous builder ---
def _tool_specs():
    def t(name, desc, props=None, req=None):
        return {"type":"function","function":{"name":name,"description":desc,
          "parameters":{"type":"object","properties":props or {},"required":req or []}}}
    return [
      t("get_state","Live SpriteOps state: phase, watchlist, runs, artifacts, activity"),
      t("github_repos","List connected GitHub repos"),
      t("github_activity","GitHub activity report for a period",{"query":{"type":"string"}},["query"]),
      t("github_profile","GitHub profile report",{"query":{"type":"string"}},["query"]),
      t("connector_status","Status report for a connector or all",{"connector":{"type":"string"}},["connector"]),
      t("repo_report","Source-labelled repo report: GitHub commits/PRs/issues vs live Sprite app vs watch scan, Africa/Lagos period",{"repo":{"type":"string"},"query":{"type":"string"}},["repo"]),
      t("scan_repo","Scan a repo owner/name for issue/PR changes only (not commits/deploys)",{"repo":{"type":"string"}},["repo"]),
      t("add_watch","Add repo owner/name to watchlist",{"repo":{"type":"string"}},["repo"]),
      t("run_repro","Run isolated repro script",{"name":{"type":"string"},"script":{"type":"string"}},["script"]),
      t("navigate","Open a page: overview watchlist runs digest artifacts connectors settings",{"view":{"type":"string"}},["view"]),
      t("brain_status","LLM brain providers, free options, spend cap"),
      t("plan_build","Plan an autonomous build/deploy inside prepaid caps; returns estimate, blocks, payment approval if needed",{"request":{"type":"string"}},["request"]),
      t("execute_build","Build files on disk and deploy inside caps. Blocked plans do not execute; payment is never executed.",{"request":{"type":"string"},"files":{"type":"object"}},["request"]),
      t("activity_feed","Recent activity feed and builds"),
      t("sandbox_status","Ephemeral subagent sandbox status, caps, TTL, budget and spawn blockers (source-labelled)"),
      t("sandbox_plan","Plan ephemeral subagent sandboxes for a coding task; approval/caps/budget gates apply, never copy local sessions/secrets",{"task":{"type":"string"},"repo":{"type":"string"}},["task"]),
    ]

def _run_tool(name, args, user=None, actor_role=None, scope=None):
    if not isinstance(args, dict):
        args = {}
    can_global = actor_role is None or actor_role == "owner"
    if actor_role == "anonymous":
        scope = None  # anonymous: session-only, no personal persistence
    if can_global and not scope:
        scope = "owner"  # trusted/owner context, still scoped
    own_github = bool(user and user.get("token"))
    # Brain tools obey the same lock-down as routes: global mutations and
    # owner-connector account data are owner-only; members may plan.
    if name in ("scan_repo", "add_watch", "run_repro", "execute_build") \
            and not can_global:
        return {"error": "owner-only tool", "denied": True,
                "note": "Global actions need the owner GitHub account; "
                        "members use their own workspace."}
    if name == "sandbox_plan" and actor_role == "anonymous":
        return {"error": "sign-in required", "denied": True,
                "note": "Anonymous is read-only; sign in with WorkOS or "
                        "connect GitHub to request sandboxes."}
    if name == "plan_build" and actor_role == "anonymous":
        return {"error": "sign-in required", "denied": True,
                "note": "Sign in with WorkOS or connect GitHub to plan a build."}
    if name in ("github_repos", "github_activity", "github_profile") \
            and not can_global and not own_github:
        return {"error": "connect your own GitHub", "denied": True}
    if can_global:
        log_activity("tool", f"{name} {json.dumps(args, default=str)[:200]}", "running")
    try:
        if name=="get_state":
            st=state({"role":actor_role or "owner","github":user,"scope":scope,
                      "workspace_id":(scope[3:] if scope and str(scope).startswith("ws:")
                                      else scope),
                      "github_connected":own_github})
            r={k:st[k] for k in ("mode","phase","watchlist","totals","server_time")}
            r["runs"]=st["runs"][:5]; r["activity"]=st.get("activity",[])[:10]
        elif name=="github_repos":
            r={"repos":[x["full_name"] for x in list_repos(user["token"] if user else None)][:30]}
        elif name=="github_activity": r={"report":github_activity(args.get("query","this month"),user)}
        elif name=="github_profile": r={"report":github_profile(args.get("query","profile"),user)}
        elif name=="connector_status": r=connector_status(args.get("connector","all"),user,None,actor={"role":actor_role or "owner","github":user,"scope":scope})
        elif name=="repo_report":
            r={"report":repo_report(args["repo"],args.get("query","today"),user,can_global)}
        elif name=="scan_repo":
            w=watch(args["repo"],"brain"); r={"repo":args["repo"],"mode":w["mode"],
              "issue_pr_changes":{k:len(v) for k,v in w["diff"].items()},
              "note":"Watch scan measures issues/PRs only, not commits or live deploys.",
              "digest":w["digest"][:1500]}
        elif name=="add_watch": r={"added":add_watch(args["repo"]),"repo":args["repo"]}
        elif name=="run_repro": r=run_repro(args.get("name","brain-repro"),args["script"])
        elif name=="navigate":
            v=args.get("view","overview")
            if v not in ("overview","watchlist","runs","digest","artifacts","connectors","settings"):
                r={"error":f"unknown view {v}"}
            else:
                r={"opening":v,"actions":[{"type":"navigate","view":v}]}
        elif name=="brain_status": r=brain_status()
        elif name=="plan_build": r=plan_build(args["request"],user,actor_role=actor_role)
        elif name=="execute_build": r=execute_build(args["request"],args.get("files") or {},user,actor_role=actor_role)
        elif name=="activity_feed": r=activity_feed(30, actor={"role":actor_role or "owner","scope":scope})
        elif name in ("sandbox_status", "sandbox_plan"):
            from . import sandboxes as _sbx
            _actor = _sandbox_actor(user, actor_role,
                                    {"scope": scope}, scope)
            if name == "sandbox_status":
                r = {"report": _sbx.summary_text(_actor),
                     "capability": _sbx.capability(_actor)}
            else:
                _data = _sbx.create_plan(
                    _actor, args.get("task", ""),
                    args.get("repo") or None)
                r = {"report": _sbx.summary_text(_actor),
                     "run_id": _data["runs"][0]["id"],
                     "status": _data["runs"][0]["status"],
                     "note": "Approval/caps/budget gates apply; nothing "
                             "spawns or spends without approval."}
        else: r={"error":f"unknown tool {name}"}
        if can_global: log_activity("tool", f"{name} done", "done")
        return r
    except Exception as e:
        if can_global: log_activity("tool", f"{name} failed: {e}", "error")
        raise

def _fly_usage():
    """Real counts where readable; unknown stays None (never zero)."""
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
    volume = 0
    try:
        c = db()
        for r in c.execute("SELECT plan FROM builds WHERE status='running'"):
            try:
                volume += json.loads(r[0] or "{}").get("volume_gb", 0) or 0
            except Exception:
                pass
        c.close()
    except Exception:
        pass
    return {"machines": counts.get("machines"),
            "sprites": counts.get("sprites"),
            "volume_gb": volume, "credit_usd": credit}

def plan_build(request, user=None, actor_role=None):
    # Fast path: an existing-Sprite build needs no Fly API call.
    # Fetching usage counts there made website builds stall for
    # seconds on the Sprites API; only paid targets pay that cost.
    probe = _builder.plan_build(request, {"machines": 0, "sprites": 0,
                                          "volume_gb": 0, "credit_usd": None})
    if probe["target"] == "existing-sprite" and not probe["database"] \
            and not probe["volume_gb"]:
        plan = probe
    else:
        plan = _builder.plan_build(request, _fly_usage())
    out = {"plan": plan, "caps": activity_feed(1, actor={"role":actor_role or "anonymous"})["caps"]}
    if plan["needs_payment_approval"]:
        out["payment_approval"] = _builder.payment_approval(plan)
    if actor_role is None or actor_role == "owner":
        log_activity("build-plan", f"{plan['name']}: est ${plan['est_cost_usd']:.2f} "
                     + ("blocked: " + "; ".join(plan["blocked"]) if plan["blocked"] else "within caps"),
                     "blocked" if plan["blocked"] else "done")
    return out

def execute_build(request, files=None, user=None, actor_role=None):
    if files is not None and not isinstance(files, dict):
        raise ValueError("files must be an object of path -> content")
    planned = plan_build(request, user, actor_role=actor_role); plan = planned["plan"]
    if plan["blocked"]:
        return {"executed": False, "reason": "blocked by caps", "plan": plan,
                "payment_approval": planned.get("payment_approval"),
                "note": "Nothing built or deployed, no payment made. Owner approval/budget needed first."}
    if actor_role is not None and actor_role != "owner":
        return {"executed": False, "reason": "owner-only",
                "plan": plan,
                "note": "Executing builds on the shared Sprite is owner-only. "
                        "Nothing built, no payment made."}
    paid_target = plan["target"] != "existing-sprite" or plan["database"]
    if paid_target and not _fly.is_owner(user):
        return {"executed": False, "reason": "owner-only",
                "plan": plan,
                "note": "New Sprite/Machine/Postgres deploys spend prepaid "
                        "credit, so only the connected owner can run them. "
                        "Nothing built, no payment made."}
    if plan["database"]:
        return {"executed": False, "reason": "postgres not configured",
                "plan": plan,
                "payment_approval": planned.get("payment_approval"),
                "note": "Managed Postgres needs the Fly Agent Plan / Fly MCP "
                        "OAuth or an MPG-capable Fly API token, neither is "
                        "configured on this Sprite yet. Nothing faked, no "
                        "payment made. Existing-Sprite and Machine/Sprite "
                        "targets deploy for real inside caps."}
    if not files:
        files = {"index.html": _builder.site_html(request, plan)}
    made = _builder.scaffold(DATA, plan, files)
    entry = Path(made["dir"]) / "index.html"
    tested = entry.is_file() and entry.stat().st_size > 0
    status = "running" if tested else "failed"
    url = None
    resource = {}
    note = "Live on this Sprite under /builds/ (no new paid resource)."
    if tested and plan["target"] == "existing-sprite":
        url = f"/builds/{plan['name']}/"
    elif tested and plan["target"] == "sprite":
        try:
            resource = _fly.fork_sprite(plan["name"])
            url = f"https://{plan['name']}.sprites.app/builds/{plan['name']}/"
            note = ("Forked to a new Sprite inside Agent Plan caps; "
                    "auto-stop at TTL. URL may need the fork's exact "
                    "hostname from the Fly dashboard if it differs.")
        except Exception as e:
            status = "failed"
            note = f"New Sprite fork failed, nothing deployed there: {e}"
    elif tested and plan["target"] == "machine":
        try:
            resource = _fly.deploy_machine(
                plan["name"], entry.read_text(errors="replace"))
            url = resource.get("url")
            note = ("Deployed to a Fly Machine inside Agent Plan caps; "
                    "auto-stop at TTL.")
        except Exception as e:
            status = "failed"
            note = f"Machine deploy failed, nothing deployed there: {e}"
    plan = {**plan, "resource": resource}
    c = db(); c.execute("INSERT INTO builds(ts,name,request,plan,status,auto_stop_at,url) VALUES(?,?,?,?,?,?,?)",
                      (time.time(), plan["name"], request, json.dumps(plan), status, plan["auto_stop_at"], url))
    c.commit(); c.close()
    log_activity("build", f"{plan['name']} built {made['files']} target={plan['target']} "
                 f"auto-stop in {plan['ttl_hours']}h", status)
    return {"executed": status == "running", "build": plan["name"],
            "files": made["files"], "url": url,
            "target": plan["target"], "auto_stop_at": plan["auto_stop_at"],
            "est_cost_usd": plan["est_cost_usd"], "resource": resource,
            "note": note}

def auto_stop_due():
    c = db(); rows = [dict(r) for r in c.execute(
        "SELECT * FROM builds WHERE status='running' AND auto_stop_at<=?", (time.time(),)).fetchall()]
    for b in rows:
        c.execute("UPDATE builds SET status='stopped' WHERE id=?", (b["id"],))
    c.commit(); c.close()
    for b in rows:
        # Stop the real resource too, not just the local row. Databases
        # are never auto-stopped (Fly keeps them running at low credit).
        try:
            plan = json.loads(b.get("plan") or "{}")
            res = plan.get("resource") or {}
            if plan.get("target") == "sprite" and res.get("sprite"):
                _fly.action("stop", {"sprite": res["sprite"]})
            elif plan.get("target") == "machine" and res.get("app"):
                _fly.stop_machine(res["app"], res.get("machine_id"))
        except Exception as e:
            log_activity("auto-stop", f"{b['name']} TTL reached; resource "
                         f"stop failed: {str(e)[:160]}", "error")
            continue
        log_activity("auto-stop", f"{b['name']} stopped at TTL cap", "done")
    return rows

def build_status(name):
    """Latest status for a build name, or None if no build row exists."""
    try:
        auto_stop_due()
        c=db(); row=c.execute(
            "SELECT status FROM builds WHERE name=? ORDER BY id DESC LIMIT 1",
            (name,)).fetchone(); c.close()
        return row[0] if row else None
    except Exception:
        return None

def brain_ask(question, user=None, history=None, actor_role=None, scope=None):
    gw=None
    for c in gateway_list().get("connections",[]):
        if c.get("provider")=="openrouter" and c.get("gateway_base_url"):
            gw=c["gateway_base_url"]; break
    set_phase("searching","Thinking with LLM brain")
    try:
        from . import memory as _memory
        r=_brain.run(question,history,_tool_specs(),
                     lambda n,a:_run_tool(n,a,user,actor_role=actor_role,scope=scope),gw,_llm_spend(),
                     memory_context=_memory.context_text(scope))
    except Exception as e:
        log_activity("brain", f"brain failed: {str(e)[:200]}", "error")
        if scope:
            from . import memory as _memory
            _memory.remember(scope, "lesson.brain-failure",
                             "Free brain can rate-limit; finish with a "
                             "deterministic draft/result instead of hanging.",
                             "lesson")
        set_phase("error", f"Brain failed: {str(e)[:120]}")
        raise
    _add_llm_spend(r.get("cost") or 0)
    log_activity("brain", f"{r.get('provider')}/{r.get('model')} tools={r.get('tools_used')}", "done")
    set_phase("done","Brain answered")
    return r


# --- connectors catalog + repos (real gateway data) ---
_gw_list = {"ts": 0, "data": None}
def gateway_list():
    # Cached: state()/ask() call this via flow destinations on EVERY
    # question; an uncached slow gateway made simple answers take ~60s.
    if _gw_list["data"] is not None and time.time() - _gw_list["ts"] < 60:
        return _gw_list["data"]
    try:
        req = urllib.request.Request("http://sprite.internal/v1/gateway/list",
                                     headers={"User-Agent": "SpriteOps"})
        with urllib.request.urlopen(req, timeout=3) as r:
            data = json.load(r)
        _gw_list.update(ts=time.time(), data=data)
        return data
    except Exception:
        # Cache the failure too, or every state()/ask() pays the timeout.
        _gw_list["ts"] = time.time()
        if _gw_list["data"] is None:
            _gw_list["data"] = {"available": [], "connections": []}
        return _gw_list["data"]

def connectors_catalog(actor=None):
    """Catalog with caller-scoped connection status.

    Fly gateway connections belong to the org owner: only the owner sees
    them connected/account/setup. A member sees only their own GitHub
    session and their own Box OAuth connection for their workspace.
    Anonymous sees no connected accounts. Catalog names/logos are public.
    """
    a = _connector_actor(actor)
    d = gateway_list()
    conns = {c.get("provider"): c for c in d.get("connections", [])}
    available = list(d.get("available", []))
    known = {x.get("provider") for x in available}
    for provider, name, host in (("box", "Box", "www.box.com"),
                                 ("github", "GitHub", "github.com")):
        if provider not in known:
            available.append({"provider": provider, "display_name": name,
                              "website_url": "https://" + host,
                              "auth_kind": "oauth"})
    own_box = box_status(a) if a["role"] == "member" else None
    own_conns = connector_connections(a["scope"]) if a["role"] == "member" else {}
    out = []
    for av in available:
        provider = av.get("provider")
        c = conns.get(provider)
        host = urllib.parse.urlparse(av.get("website_url") or "").hostname \
            or av.get("upstream_host") or ""
        if host.startswith("api."):
            host = host[4:]
        logo_url = ("https://www.google.com/s2/favicons?domain="
                    + urllib.parse.quote(host) + "&sz=64") if host else None
        connected, account, setup_url, status, connect_action = False, None, None, "Not connected", None
        if a["role"] == "owner":
            connected = bool(c)
            account = (c or {}).get("provider_account_name") or (c or {}).get("username")
            setup_url = av.get("setup_url")
            status = ("Connected" + (f" · {account}" if account else "")) if connected else "Available"
        elif provider == "github":
            gh = a["github"] or {}
            connected = bool(gh.get("token") and gh.get("login"))
            account = gh.get("login") if connected else None
            setup_url = None if connected else "/auth/github"
            status = f"Connected · {account}" if connected else "Not connected"
        elif provider == "box" and a["role"] == "member":
            connected = bool(own_box and own_box.get("connected"))
            account = own_box.get("account") if connected else None
            setup_url = None if connected or not box_oauth_configured() else "/auth/box"
            status = (f"Connected · {account}" if connected else
                      "Not connected" if box_oauth_configured() else
                      "Not connected · per-user Box setup required")
        elif a["role"] == "member" and provider in own_conns:
            connected = True
            account = own_conns[provider].get("account")
            status = "Connected" + (f" · {account}" if account else "")
        elif a["role"] == "member" and provider in _real.OAUTH:
            if _real.oauth_configured(provider):
                setup_url = f"/auth/{provider}"
                status = "Not connected"
            else:
                status = f"Not connected · {provider} OAuth app setup required by owner"
        elif a["role"] == "member" and provider in _real.VALIDATORS:
            connect_action = "api_key"
            status = "Not connected · connect with your own API key"
        elif a["role"] == "member":
            status = "Not connected for your workspace"
        if setup_url and a["role"] == "member" and a.get("workspace_id") \
                and setup_url.startswith("/auth/"):
            setup_url += ("?workspace_id="
                          + urllib.parse.quote(str(a["workspace_id"])))
        out.append({"provider": provider, "name": av.get("display_name"),
                    "description": av.get("description"),
                    "auth_kind": av.get("auth_kind"),
                    "setup_url": setup_url, "connected": connected,
                    "logo_url": logo_url, "account": account,
                    "status": status, "scope": a["role"], "connect_action": connect_action})
    priority = {"box": 0, "github": 1}
    out.sort(key=lambda c: priority.get(c.get("provider"), 2))
    note = ("Owner view: Fly gateway connections for this Sprite."
            if a["role"] == "owner" else
            "Your view: only connectors connected to your account/workspace. "
            "The owner's connectors are never shown or shared.")
    return {"connectors": out, "connected": [c for c in out if c["connected"]],
            "important_order": ["box", "github"], "scope": a["role"],
            "note": note}

def list_repos(token=None):
    """All repos on the connected account (per-user token, else owner gateway)."""
    repos, page = [], 1
    while page <= 10:
        if token:
            base, hdr = "https://api.github.com", {"Authorization": f"Bearer {token}"}
        else:
            base, hdr = gateway_url(), {}
            if not base:
                raise RuntimeError("GitHub not connected")
        req = urllib.request.Request(
            f"{base}/user/repos?per_page=100&page={page}&sort=updated&affiliation=owner,collaborator,organization_member",
            headers={"Accept": "application/vnd.github+json", "User-Agent": "SpriteOps", **hdr})
        with urllib.request.urlopen(req, timeout=20) as r:
            batch = json.load(r)
        repos += [{"full_name": x["full_name"], "name": x.get("name", ""),
                   "private": x["private"], "description": x.get("description") or "",
                   "topics": x.get("topics") or [], "homepage": x.get("homepage") or "",
                   "language": x.get("language") or "", "fork": bool(x.get("fork")),
                   "archived": bool(x.get("archived")), "html_url": x.get("html_url", ""),
                   "pushed_at": x.get("pushed_at", ""), "created_at": x.get("created_at", ""),
                   "updated_at": x["updated_at"], "open_issues": x.get("open_issues_count", 0)}
                  for x in batch]
        if len(batch) < 100:
            break
        page += 1
    return repos

def _gh_base_headers(user, allow_owner=True):
    if user and user.get("token"):
        return "https://api.github.com", {"Authorization": f"Bearer {user['token']}"}, \
            f"your connected GitHub ({user.get('login', 'you')})"
    if not allow_owner:
        raise RuntimeError("GitHub not connected for you")
    base = gateway_url()
    if not base:
        for c in gateway_list().get("connections", []):
            if c.get("provider") == "github" and c.get("gateway_base_url"):
                base = c["gateway_base_url"].rstrip("/"); break
    if not base:
        raise RuntimeError("GitHub not connected")
    return base, {}, "the owner GitHub connector"

def fetch_readme(repo, user=None):
    """README text (first 24k) via connected token or owner gateway; '' if none."""
    try:
        base, hdr, _ = _gh_base_headers(user)
        req = urllib.request.Request(
            f"{base}/repos/{repo}/readme",
            headers={"Accept": "application/vnd.github.raw+json",
                     "User-Agent": "SpriteOps", **hdr})
        with urllib.request.urlopen(req, timeout=12) as r:
            raw = r.read(60000)
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("content"):
                return base64.b64decode(data["content"]).decode("utf-8", "replace")[:24000]
        except Exception:
            pass
        return raw.decode("utf-8", "replace")[:24000]
    except Exception:
        return ""

_REPO_META_CACHE = {}
def _clean_homepage(v):
    v = (v or "").strip()
    if v and "://" not in v and re.fullmatch(r"[\w.-]+\.[a-z]{2,}([/?#]\S*)?", v, re.I):
        v = "https://" + v
    return v if re.fullmatch(r"https?://[^\s]+", v) else ""
def repo_meta(repo, user=None, allow_owner_connector=True):
    """Watched repo's own demo/homepage from GitHub (never another repo's)."""
    repo = normalize_repo(repo)
    if not repo:
        raise ValueError("repo must be owner/name")
    hit = _REPO_META_CACHE.get(repo.lower())
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    data, last_err = None, None
    bases = []
    if user and user.get("token"):
        bases.append(("https://api.github.com",
                      {"Authorization": f"Bearer {user['token']}"}))
    elif allow_owner_connector:
        try:
            base, hdr, _ = _gh_base_headers(user); bases.append((base, hdr))
        except Exception as e:
            last_err = e
    if not any(b == "https://api.github.com" for b, _ in bases):
        bases.append(("https://api.github.com", {}))
    for base, hdr in bases:
        try:
            req = urllib.request.Request(
                f"{base}/repos/{repo}",
                headers={"Accept": "application/vnd.github+json",
                         "User-Agent": "SpriteOps", **hdr})
            with urllib.request.urlopen(req, timeout=12) as r:
                data = json.load(r)
            break
        except Exception as e:
            last_err = e
    if not isinstance(data, dict) or not data.get("full_name"):
        raise RuntimeError(f"could not load {repo} from GitHub: {last_err}")
    out = {"repo": data["full_name"],
           "homepage": _clean_homepage(data.get("homepage")),
           "html_url": data.get("html_url") or f"https://github.com/{repo}",
           "description": data.get("description") or ""}
    # Never cache private repos: the cache is shared across visitors, so a
    # private repo's homepage/description would leak to unauthenticated calls.
    if not data.get("private"):
        _REPO_META_CACHE[repo.lower()] = (time.time(), out)
    return out

_HACK_PLATFORMS = ("dorahacks", "devpost", "hackquest", "ethglobal", "buidlbox",
                   "taikai", "hackerearth", "mlh.io", "gitcoin")
_HACK_WORDS = re.compile(r"\b(hackathon|hack-mas|hackmas|buildathon|hack fest|hackfest)s?\b", re.I)

def score_hackathon_repo(meta, readme="", linked_names=None, code_hit=False):
    """Score + evidence that a repo is hackathon-linked. >=35 strong, 18-34 possible."""
    score, ev = 0, []
    full = meta.get("full_name", "")
    if linked_names and full in linked_names:
        score += 100; ev.append(f"linked to {linked_names[full] or 'a hackathon'} on page 7")
    topics = [t.lower() for t in meta.get("topics") or []]
    if any(_HACK_WORDS.search(t) or "hack" in t for t in topics):
        score += 50; ev.append("topic: " + ", ".join(t for t in topics if "hack" in t))
    name = (meta.get("name") or full.split("/")[-1]).lower()
    if _HACK_WORDS.search(name) or "hack" in name:
        score += 25; ev.append("hackathon in repo name")
    desc = meta.get("description") or ""
    if _HACK_WORDS.search(desc):
        score += 45; ev.append("hackathon in description")
    elif any(p in desc.lower() for p in _HACK_PLATFORMS):
        score += 35; ev.append("hackathon platform in description")
    home = (meta.get("homepage") or "").lower()
    if any(p in home for p in _HACK_PLATFORMS):
        score += 40; ev.append("homepage is a hackathon submission page")
    text = readme or ""
    low = text.lower()
    if text:
        hits = len(_HACK_WORDS.findall(text))
        if hits:
            score += min(30, 12 + hits * 4)
            ev.append(f"README mentions hackathon {hits} time(s)")
        plats = [p for p in _HACK_PLATFORMS if p in low]
        if plats:
            score += 25; ev.append("README links " + ", ".join(plats[:3]))
        if re.search(r"\b(built|submitted|submission|entry|project)\b[^.\n]{0,80}\b(hackathon|hack-mas|buildathon)\b", low) or \
           re.search(r"\b(hackathon|hack-mas|buildathon)\b[^.\n]{0,80}\b(submission|submitted|entry|project|built)\b", low):
            score += 20; ev.append("README says built/submitted for a hackathon")
        if re.search(r"\b(stellar hacks|bnb[^.\n]{0,30}hackathon|fly\.io hack-mas|hack-mas 20\d\d|pi network hackathon|solana[^.\n]{0,30}hackathon)\b", low):
            score += 15; ev.append("named hackathon in README")
    if code_hit:
        score += 40; ev.append("hackathon mentioned in repo files (code search)")
    if meta.get("archived"):
        score -= 10; ev.append("archived")
    if meta.get("fork") and score < 60:
        score -= 10; ev.append("fork")
    return score, ev

def _code_search_hackathon_repos(user=None):
    """Repos whose files mention hackathon, via one GitHub code-search call."""
    try:
        base, hdr, _ = _gh_base_headers(user)
        login = (user or {}).get("login")
        if not login:
            me = _probe(base, "GET", "/user", None, hdr)
            login = (me.get("data") or {}).get("login")
        if not login:
            return set()
        import urllib.parse
        q = urllib.parse.quote(f"hackathon user:{login}")
        r = _probe(base, "GET", f"/search/code?q={q}&per_page=100", None, hdr)
        if not r["ok"]:
            return set()
        return {(i.get("repository") or {}).get("full_name")
                for i in (r["data"].get("items") or [])} - {None}
    except Exception:
        return set()

def find_hackathon_repos(user=None, st=None):
    """Check every repo on the connected/owner account, rank hackathon-linked."""
    from concurrent.futures import ThreadPoolExecutor
    token = user.get("token") if user else None
    _, _, source = _gh_base_headers(user)
    repos = list_repos(token)
    linked = {}
    for h in (st or {}).get("hackathons") or []:
        if h.get("repo"):
            linked[h["repo"]] = h.get("name") or ""
    # README check for all repos (parallel, capped) — metadata alone misses most
    code_hits = _code_search_hackathon_repos(user)
    def check(meta):
        readme = fetch_readme(meta["full_name"], user)
        score, ev = score_hackathon_repo(meta, readme, linked,
                                         code_hit=meta["full_name"] in code_hits)
        return {**meta, "score": score, "evidence": ev or ["no hackathon signal"]}
    with ThreadPoolExecutor(max_workers=8) as ex:
        scored = list(ex.map(check, repos[:200]))
    scored.sort(key=lambda r: (r["score"], r.get("pushed_at", "")), reverse=True)
    return {"source": source, "checked": len(scored), "total_repos": len(repos),
            "ranked": [r for r in scored if r["score"] >= 35],
            "possible": [r for r in scored if 18 <= r["score"] < 35]}


# --- GitHub activity analytics (real events + search, honest limits) ---
def _is_github_activity_query(q):
    if re.search(r"\b(hackathon|watchlist|add|watch|scan|pull up)\b", q) and \
            not re.search(r"\b(active|activity|streak|contributions?)\b", q):
        return False
    gh = bool(re.search(r"\bgithub\b", q))
    act = bool(re.search(r"\b(active|activity|streak|contributions?|commits?|pushed|pushes)\b", q))
    counted = bool(re.search(r"\bhow many\b.*\b(days|commits|prs|pull requests|issues|repos|repositories)\b", q))
    period = bool(re.search(r"\b(this|last|past|within)\b.*\b(week|month|year|days?)\b|\btoday\b|\byesterday\b", q))
    return (gh and (act or counted)) or (act and period) or (counted and period) or \
        bool(re.search(r"\bmy (github )?(streak|activity|contributions?)\b", q))

def _period(q):
    today = _dt.datetime.now(WAT).date()
    m = re.search(r"\b(?:last|past) (\d{1,3}) days?\b", q)
    if m:
        n = max(1, min(365, int(m.group(1))))
        return today - _dt.timedelta(days=n-1), today, f"the last {n} days"
    if "today" in q: return today, today, "today"
    if "yesterday" in q:
        y = today - _dt.timedelta(days=1); return y, y, "yesterday"
    if re.search(r"\b(this|within the|in the) year\b|\byear\b", q):
        return today.replace(month=1, day=1), today, f"{today.year} so far"
    if re.search(r"\bweek\b", q):
        if "last week" in q:
            mon = today - _dt.timedelta(days=today.weekday()+7)
            return mon, mon + _dt.timedelta(days=6), "last week"
        mon = today - _dt.timedelta(days=today.weekday())
        return mon, today, "this week"
    return today.replace(day=1), today, today.strftime("%B %Y")

def github_activity(q, user=None):
    """Active days/streak/commits/PRs/issues/repos from real GitHub data."""
    import urllib.parse
    base, hdr, source = _gh_base_headers(user)
    login = (user or {}).get("login")
    if not login:
        me = _probe(base, "GET", "/user", None, hdr)
        login = (me.get("data") or {}).get("login")
    if not login:
        raise RuntimeError("GitHub identity unavailable")
    start, end, label = _period(q)
    # events (GitHub keeps ~300 / 90 days)
    events, capped = [], False
    for page in (1, 2, 3):
        r = _probe(base, "GET", f"/users/{login}/events?per_page=100&page={page}", None, hdr)
        if not r["ok"] or not isinstance(r.get("data"), list):
            if page == 1:
                raise RuntimeError(r.get("error") or "events unavailable")
            break
        events += r["data"]
        if len(r["data"]) < 100:
            break
        if page == 3:
            capped = True
    def eday(e):
        d = _parse_dt(e.get("created_at"))
        return d.astimezone(WAT).date() if d else None
    in_period = [e for e in events if eday(e) and start <= eday(e) <= end]
    active_days = {eday(e) for e in in_period}
    pushes = [e for e in in_period if e.get("type") == "PushEvent"]
    commits_ev = sum((e.get("payload") or {}).get("distinct_size")
                     or (e.get("payload") or {}).get("size") or 0 for e in pushes)
    prs_ev = sum(1 for e in in_period if e.get("type") == "PullRequestEvent"
                 and (e.get("payload") or {}).get("action") == "opened")
    iss_ev = sum(1 for e in in_period if e.get("type") == "IssuesEvent"
                 and (e.get("payload") or {}).get("action") == "opened")
    repos_ev = sum(1 for e in in_period if e.get("type") == "CreateEvent"
                   and (e.get("payload") or {}).get("ref_type") == "repository")
    # search totals cover beyond the events window (commits/PRs/issues)
    def search_total(path, query):
        r = _probe(base, "GET", f"{path}?q={urllib.parse.quote(query)}&per_page=1", None, hdr)
        if r["ok"] and isinstance(r.get("data"), dict):
            return r["data"].get("total_count")
        return None
    rng = f"{start.isoformat()}..{end.isoformat()}"
    commits = search_total("/search/commits", f"author:{login} author-date:{rng}")
    prs = search_total("/search/issues", f"author:{login} type:pr created:{rng}")
    issues = search_total("/search/issues", f"author:{login} type:issue created:{rng}")
    # active days beyond events window: commit days from search (up to 1000)
    oldest_ev = min((eday(e) for e in events if eday(e)), default=None)
    partial = capped and oldest_ev and start < oldest_ev
    if partial:
        r = _probe(base, "GET", "/search/commits?q=" + urllib.parse.quote(
            f"author:{login} author-date:{rng}") + "&per_page=100&sort=author-date&order=desc",
            None, hdr)
        if r["ok"]:
            for it in (r["data"].get("items") or []):
                d = _parse_dt(((it.get("commit") or {}).get("author") or {}).get("date"))
                if d:
                    dd = d.astimezone(WAT).date()
                    if start <= dd <= end: active_days.add(dd)
    # streak from all known active days (events window)
    all_days = {eday(e) for e in events if eday(e)}
    today = _dt.datetime.now(WAT).date()
    streak, cur = 0, today if today in all_days else today - _dt.timedelta(days=1)
    while cur in all_days:
        streak += 1; cur -= _dt.timedelta(days=1)
    repos_touched = sorted({(e.get("repo") or {}).get("name") for e in in_period} - {None})
    days_sorted = sorted(active_days)
    day_list = ", ".join(d.strftime("%d %b") for d in days_sorted[-10:])
    parts = [f"You've been active on GitHub on {len(active_days)} day(s) in {label} "
             f"({start.strftime('%d %b')} to {end.strftime('%d %b %Y')}, Africa/Lagos), @{login} via {source}."]
    if day_list:
        parts.append(f"Active days: {day_list}" + (f" and {len(days_sorted)-10} earlier" if len(days_sorted) > 10 else "") + ".")
    parts.append(f"Commits: {commits if commits is not None else commits_ev}"
                 f", pull requests opened: {prs if prs is not None else prs_ev}"
                 f", issues opened: {issues if issues is not None else iss_ev}"
                 f", new repos: {repos_ev}, repos touched: {len(repos_touched)}"
                 + (f" ({', '.join(repos_touched[:5])})" if repos_touched else "") + ".")
    parts.append(f"Current streak: {streak} day(s)" +
                 (" (active today)" if today in all_days else " (not active yet today)") + ".")
    if partial:
        parts.append("Note: GitHub's events feed only keeps recent activity, so active days "
                     "combine events with commit search and may miss non-commit days early in the period.")
    return " ".join(parts)


def _is_github_profile_query(q):
    if not re.search(r"\bgithub\b", q):
        return bool(re.search(r"\b(my|how many) (followers|following|gists|stars|repos|repositories)\b"
                              r"|\b(most recent|latest|recently pushed|newest|oldest) repo\b"
                              r"|\bwhen did i join\b", q))
    return bool(re.search(
        r"\b(followers?|following|profile|bio|joined|join|account age|how old|stars?|starred|"
        r"organi[sz]ations?|orgs?|languages?|gists?|notifications?|who am i|"
        r"account (details|info)|details|info|about me|most starred|top repos?|"
        r"private repos?|public repos?|how many repos?)\b", q)) and \
        not re.search(r"\b(hackathon|add|watch|scan|pull up|connect|disconnect)\b", q)

def github_profile(q, user=None):
    """Any detail from the connected GitHub profile, real API data."""
    base, hdr, source = _gh_base_headers(user)
    me = _probe(base, "GET", "/user", None, hdr)
    if not me["ok"] or not isinstance(me.get("data"), dict):
        raise RuntimeError(me.get("error") or "profile unavailable")
    d = me["data"]; login = d.get("login")
    repos = []
    try: repos = list_repos(user.get("token") if user else None)
    except Exception: pass
    langs = {}
    for r in repos:
        if r.get("language"): langs[r["language"]] = langs.get(r["language"], 0) + 1
    top_langs = ", ".join(f"{k} ({v})" for k, v in
                          sorted(langs.items(), key=lambda x: -x[1])[:5])
    orgs_r = _probe(base, "GET", "/user/orgs?per_page=100", None, hdr)
    orgs = [o.get("login") for o in (orgs_r.get("data") or [])] if orgs_r["ok"] else []
    starred_r = _probe(base, "GET", "/user/starred?per_page=100", None, hdr)
    starred = starred_r.get("data") if starred_r["ok"] and isinstance(starred_r.get("data"), list) else []
    notif_r = _probe(base, "GET", "/notifications?per_page=50", None, hdr)
    notifs = notif_r.get("data") if notif_r["ok"] and isinstance(notif_r.get("data"), list) else None
    priv = sum(1 for r in repos if r.get("private"))
    parts = [f"GitHub profile @{login} via {source}"]
    if d.get("name"): parts[0] += f" ({d['name']})"
    parts[0] += "."
    facts = []
    if d.get("bio"): facts.append(f"Bio: {d['bio']}")
    for label, key in (("Location", "location"), ("Company", "company"), ("Blog", "blog")):
        if d.get(key): facts.append(f"{label}: {d[key]}")
    if d.get("created_at"): facts.append(f"Joined {d['created_at'][:10]}")
    facts.append(f"Followers {d.get('followers', '?')}, following {d.get('following', '?')}")
    facts.append(f"Public repos {d.get('public_repos', '?')}"
                 + (f", private repos {d['total_private_repos']}" if d.get("total_private_repos") is not None
                    else f", {priv} private in your repo list" if repos else "")
                 + (f", {len(repos)} repos accessible in total" if repos else ""))
    facts.append(f"Public gists {d.get('public_gists', '?')}")
    if orgs: facts.append(f"Organizations: {', '.join(orgs)}")
    if top_langs: facts.append(f"Top languages: {top_langs}")
    if starred is not None:
        facts.append(f"Starred repos: {len(starred)}" + ("+" if len(starred) == 100 else "")
                     + (f" (recent: {', '.join(x.get('full_name','?') for x in starred[:3])})" if starred else ""))
    if notifs is not None: facts.append(f"Unread notifications: {len(notifs)}" + ("+" if len(notifs) == 50 else ""))
    if repos:
        recent = ", ".join(f"{r['full_name']} (pushed {(r.get('pushed_at') or '')[:10]})" for r in repos[:3])
        facts.append(f"Most recently pushed: {recent}")
    # answer the specific thing asked first
    lead = ""
    if "follower" in q: lead = f"You have {d.get('followers', '?')} GitHub followers. "
    elif "following" in q: lead = f"You're following {d.get('following', '?')} accounts on GitHub. "
    elif "join" in q or "how old" in q:
        lead = f"You joined GitHub on {(d.get('created_at') or '?')[:10]}. "
    elif "language" in q and top_langs: lead = f"Your top GitHub languages: {top_langs}. "
    elif "org" in q: lead = f"Your GitHub organizations: {', '.join(orgs) if orgs else 'none'}. "
    elif "star" in q: lead = f"You've starred {len(starred)} repos. "
    elif "notification" in q and notifs is not None:
        lead = f"You have {len(notifs)} unread GitHub notifications. "
    elif "gist" in q: lead = f"You have {d.get('public_gists', '?')} public gists. "
    elif re.search(r"recent|latest|newest|pushed", q) and repos:
        lead = f"Most recently pushed: {repos[0]['full_name']} on {(repos[0].get('pushed_at') or '')[:10]}. "
    elif "repo" in q:
        lead = f"You have {d.get('public_repos', '?')} public repos" + \
               (f" and {len(repos)} accessible in total. " if repos else ". ")
    return lead + parts[0] + " " + ". ".join(facts) + "."

# --- connector account status reports (real gateway data, honest gaps) ---
_CONN_ALIASES = {"slack_bot": "slack", "google_drive": "drive", "drive": "google_drive",
                 "gmail": "google_gmail", "calendar": "google_calendar",
                 "twitter": "x", "github": "github"}
_PROBES = {
    "github": [("identity", "GET", "/user", None), ("limits", "GET", "/rate_limit", None)],
    "slack": [("identity", "GET", "/auth.test", None),
              ("channels", "GET", "/conversations.list?limit=50", None)],
    "slack_bot": [("identity", "GET", "/auth.test", None),
                  ("channels", "GET", "/conversations.list?limit=50", None)],
    "discord": [("identity", "GET", "/users/@me", None),
                ("servers", "GET", "/users/@me/guilds", None)],
    "notion": [("identity", "GET", "/v1/users/me", None),
               ("pages", "POST", "/v1/search", {"page_size": 5})],
    "linear": [("identity", "POST", "/graphql",
                {"query": "{ viewer { name email } teams { nodes { name } } "
                          "issues(first:5, orderBy:updatedAt) { nodes { title state { name } } } }"})],
    "google_drive": [("identity", "GET", "/drive/v3/about?fields=user,storageQuota", None),
                     ("files", "GET", "/drive/v3/files?pageSize=5&orderBy=modifiedTime%20desc&fields=files(name,modifiedTime)", None)],
    "drive": [("identity", "GET", "/drive/v3/about?fields=user,storageQuota", None),
              ("files", "GET", "/drive/v3/files?pageSize=5&orderBy=modifiedTime%20desc&fields=files(name,modifiedTime)", None)],
    "box": [("identity", "GET", "/2.0/users/me", None),
            ("files", "GET", "/2.0/folders/0/items?limit=5", None)],
    "jira": [("identity", "GET", "/rest/api/3/myself", None),
             ("projects", "GET", "/rest/api/3/project/search?maxResults=5", None)],
    "telegram": [("identity", "GET", "/getMe", None)],
    "stripe": [("identity", "GET", "/v1/account", None),
               ("charges", "GET", "/v1/charges?limit=5", None)],
    "google_gmail": [("identity", "GET", "/gmail/v1/users/me/profile", None)],
    "gmail": [("identity", "GET", "/gmail/v1/users/me/profile", None)],
    "google_calendar": [("calendars", "GET", "/calendar/v3/users/me/calendarList?maxResults=10", None)],
    "spotify": [("identity", "GET", "/v1/me", None),
                ("playlists", "GET", "/v1/me/playlists?limit=5", None)],
    "x": [("identity", "GET", "/2/users/me", None)],
    "twitter": [("identity", "GET", "/2/users/me", None)],
}

def _probe(base, method, path, body, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method, headers={
        "Accept": "application/json", "User-Agent": "SpriteOps",
        **({"Content-Type": "application/json"} if data else {}), **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            payload = json.loads(r.read(200000) or b"{}")
            hdrs = {k.lower(): v for k, v in r.headers.items()}
        return {"ok": True, "data": payload, "headers": hdrs}
    except urllib.error.HTTPError as e:
        try: detail = e.read(500).decode("utf-8", "replace")
        except Exception: detail = ""
        return {"ok": False, "error": f"HTTP {e.code}" + (f": {detail[:160]}" if detail else ""),
                "headers": {k.lower(): v for k, v in (e.headers or {}).items()}}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200], "headers": {}}

def _limits_from(headers, data=None):
    out = []
    for k in ("x-ratelimit-remaining", "x-ratelimit-limit", "ratelimit-remaining",
              "ratelimit-limit", "retry-after"):
        if headers.get(k):
            out.append(f"{k.replace('x-ratelimit-', 'rate ').replace('ratelimit-', 'rate ')} {headers[k]}")
    core = ((data or {}).get("resources") or {}).get("core") or {}
    if core:
        out.append(f"API rate {core.get('remaining')}/{core.get('limit')} left")
    return out

def _summarize_probe(label, data):
    """Identity / counts / recent names from a provider payload, no secrets."""
    if not isinstance(data, dict):
        if isinstance(data, list):
            names = [str(x.get("name") or x.get("title") or x.get("id")) for x in data[:5]
                     if isinstance(x, dict)]
            return f"{label}: {len(data)}" + (f" ({', '.join(names)})" if names else "")
        return f"{label}: received"
    if data.get("ok") is False and data.get("error"):
        return f"{label}: provider error {data['error']}"
    d = data.get("data") if isinstance(data.get("data"), dict) else data
    bits = []
    user = d.get("user") if isinstance(d.get("user"), dict) else {}
    ident = [d.get(k) or user.get(k) for k in ("login", "username", "display_name", "name", "email")]
    ident = [str(x) for x in ident if x]
    team = d.get("team") or (d.get("team_info") or {}).get("name")
    if ident: bits.append("identity " + " · ".join(dict.fromkeys(ident))[:120])
    if team: bits.append(f"team {team}")
    for k in ("messagesTotal", "threadsTotal", "public_repos", "followers", "following"):
        if d.get(k) is not None: bits.append(f"{k} {d[k]}")
    quota = d.get("storageQuota") or {}
    if quota.get("usage"):
        bits.append(f"storage used {int(quota['usage']) // 1048576} MB"
                    + (f" of {int(quota['limit']) // 1048576} MB" if quota.get("limit") else ""))
    gql = d.get("data") if isinstance(d.get("data"), dict) else None
    if gql:
        viewer = gql.get("viewer") or {}
        if viewer: bits.append("identity " + " · ".join(
            str(viewer[k]) for k in ("name", "email") if viewer.get(k)))
        teams = ((gql.get("teams") or {}).get("nodes") or [])
        if teams: bits.append(f"teams {len(teams)} ({', '.join(t.get('name','?') for t in teams[:5])})")
        issues = ((gql.get("issues") or {}).get("nodes") or [])
        if issues: bits.append("recent issues: " + "; ".join(
            f"{i.get('title','?')} [{(i.get('state') or {}).get('name','?')}]" for i in issues[:3]))
    for key in ("channels", "guilds", "results", "files", "items", "values", "data"):
        arr = d.get(key)
        if isinstance(arr, list):
            names = []
            for x in arr[:5]:
                if isinstance(x, dict):
                    props = x.get("properties") or {}
                    title = x.get("name") or x.get("title") or x.get("key")
                    if not title and props:
                        for v in props.values():
                            t = (v.get("title") or [{}])[0].get("plain_text") if isinstance(v, dict) else None
                            if t: title = t; break
                    names.append(str(title or x.get("id", "?"))[:60])
            bits.append(f"{label} {len(arr)}" + (f": {', '.join(names)}" if names else ""))
            break
    result = d.get("result")
    if isinstance(result, dict) and result.get("username"):
        bits.append(f"identity @{result['username']}")
    return "; ".join(bits) if bits else f"{label}: connected, no summary fields returned"

def connector_status(query=None, user=None, st=None, actor=None):
    """Caller-scoped status report. Owner gateway data is owner-only;
    members report only their own GitHub/Box, anonymous none."""
    a = _connector_actor(actor, user)
    cat = connectors_catalog(a)
    conns = ({c.get("provider"): c for c in gateway_list().get("connections", [])}
             if a["role"] == "owner" else {})
    if not query or query == "all":
        reports = [connector_status(c["provider"], a["github"], st, actor=a)
                   for c in cat["connected"]]
        return {"all": True, "connected": len(cat["connected"]),
                "catalog": len(cat["connectors"]), "reports": reports,
                "answer": (f"{len(cat['connected'])} of {len(cat['connectors'])} connectors connected. "
                           + " ".join(r["answer"] for r in reports)
                           if reports else
                           f"No connectors connected yet, {len(cat['connectors'])} in the catalog. "
                           "Open Connectors to connect one.")}
    q = re.sub(r"[^a-z0-9]+", "_", query.lower()).strip("_")
    match = None
    for c in cat["connectors"]:
        names = {c["provider"], re.sub(r"[^a-z0-9]+", "_", (c["name"] or "").lower()).strip("_"),
                 _CONN_ALIASES.get(c["provider"], "")}
        if q in names or any(q and q in n for n in names if n):
            match = c; break
    if not match and q == "github":
        match = {"provider": "github", "name": "GitHub",
                 "connected": bool(a["github"] and a["github"].get("token")),
                 "account": (a["github"] or {}).get("login"), "setup_url": "/auth/github"}
    if not match:
        return {"found": False, "answer":
                f"Sorry, I can't help with that. No connector called “{query}” in the catalog. "
                "You can ask me to do something else like status report on GitHub, "
                "or open Connectors to see all " + str(len(cat["connectors"])) + "."}
    provider, label = match["provider"], match["name"] or match["provider"]
    # GitHub: richest report, per-user session first, else owner connector
    if provider == "github":
        try:
            # Bound actor only: a raw caller-supplied user may be a
            # leftover owner session inside a member workspace.
            base, hdr, source = _gh_base_headers(
                a["github"], allow_owner=a["role"] == "owner")
            repos = list_repos(a["github"].get("token") if a["github"] else None)
        except Exception as e:
            return {"found": True, "connected": False, "provider": provider, "answer":
                    f"GitHub is not connected for you yet ({e}). Connect it on Connectors and "
                    "I'll report identity, repos, recent activity and limits from live data."}
        ident = _probe(base, "GET", "/user", None, hdr)
        limits = _probe(base, "GET", "/rate_limit", None, hdr)
        recent = ", ".join(f"{r['full_name']} (pushed {r.get('pushed_at','')[:10]})"
                           for r in repos[:5])
        open_issues = sum(r.get("open_issues", 0) for r in repos)
        errors = [p["error"] for p in (ident, limits) if not p["ok"]]
        lim = _limits_from(limits["headers"], limits.get("data"))
        answer = (f"GitHub status via {source}: connected. "
                  + (_summarize_probe("identity", ident["data"]) + ". " if ident["ok"] else "")
                  + f"{len(repos)} repos, {open_issues} open issues/PRs across them. "
                  + (f"Recent: {recent}. " if recent else "")
                  + (f"Limits: {', '.join(lim)}. " if lim else "Limits: not returned by the API. ")
                  + (f"Errors: {'; '.join(errors)}." if errors else "No errors."))
        return {"found": True, "connected": True, "provider": provider,
                "repos": len(repos), "errors": errors, "answer": answer}
    if a["role"] == "member" and match.get("connected") and provider not in ("github", "box"):
        return {"found": True, "connected": True, "provider": provider,
                "answer": f"{label} status: connected"
                          + (f" as {match.get('account')}" if match.get("account") else "")
                          + " for your workspace. The owner's connector is separate."}
    if provider == "box" and a["role"] != "owner":
        own = box_status(a)
        if own.get("connected"):
            return {"found": True, "connected": True, "provider": provider,
                    "answer": f"Box status: connected as {own.get('account')} "
                              "for your workspace. The owner's Box is separate "
                              "and not visible to you."}
        return {"found": True, "connected": False, "provider": provider,
                "answer": "Box is not connected for your workspace yet. "
                          "Open Connectors to connect your own Box; the "
                          "owner's Box is never shared."}
    if not match["connected"]:
        return {"found": True, "connected": False, "provider": provider, "answer":
                f"{label} is not connected yet, so I have no account data for it. "
                "Open Connectors to connect it, then ask me for its status report."}
    base = (conns.get(provider) or {}).get("gateway_base_url", "").rstrip("/")
    account = match.get("account")
    if not base:
        return {"found": True, "connected": True, "provider": provider, "answer":
                f"{label} is connected" + (f" as {account}" if account else "") +
                ", but the gateway gave me no API base to probe, so resources, activity "
                "and limits are unavailable from inside the Sprite."}
    probes = _PROBES.get(provider) or _PROBES.get(_CONN_ALIASES.get(provider, "")) or []
    if not probes:
        return {"found": True, "connected": True, "provider": provider, "answer":
                f"{label} is connected" + (f" as {account}" if account else "") +
                ". I don't have a status probe for this provider yet, so resources, "
                "recent activity and limits are unavailable rather than guessed."}
    parts, errors, limits = [], [], []
    for label_p, method, path, body in probes:
        r = _probe(base, method, path, body)
        limits += _limits_from(r["headers"], r.get("data"))
        if r["ok"]:
            parts.append(_summarize_probe(label_p, r["data"]))
        else:
            errors.append(f"{label_p}: {r['error']}")
    answer = (f"{label} status: connected" + (f" as {account}" if account else "") + ". "
              + ("; ".join(parts) + ". " if parts else "")
              + (f"Limits: {', '.join(dict.fromkeys(limits))}. " if limits
                 else "Limits: not returned by the provider. ")
              + (f"Errors: {'; '.join(errors)}." if errors else "No errors."))
    return {"found": True, "connected": True, "provider": provider,
            "errors": errors, "answer": answer}

def _connector_status_query(q, actor=None):
    """Provider name if q asks for a connector account status report, else None/'all'."""
    if re.search(r"\b(flow|dispatch|approval|approve|pending)\b", q):
        return None
    if re.search(r"\b(search|find)\b.*\bconnectors?\b", q):
        return None
    if not re.search(r"\b(status|report|account|health|check|how is|how's|connected|"
                     r"details?|info|about|how many|what|who|show|list|recent|latest|"
                     r"my|give me|tell me)\b", q):
        return None
    if re.search(r"\b(all|every|my)? ?connectors\b", q) or "connected accounts" in q:
        return "all"
    cat = connectors_catalog(actor)
    best = None
    for c in cat["connectors"]:
        for name in {c["provider"], (c["name"] or "").lower()}:
            plain = name.replace("_", " ").strip()
            if plain and re.search(r"\b" + re.escape(plain) + r"\b", q):
                if not best or len(plain) > len(best[1]):
                    best = (c["provider"], plain)
    if best and (best[0] != "github" or re.search(
            r"\b(status|report|account|connector|connected|details?|info)\b", q)):
        return best[0]
    if re.search(r"\bconnector\b", q):
        m = re.search(r"\b(?:on|for|about) (?:the |my )?([a-z][a-z ]{1,30}?)(?: connector| account| status| report)?\b", q)
        return m.group(1).strip() if m else "all"
    return None

# --- per-user GitHub OAuth (env-gated; no shared owner access) ---
import base64, hashlib as _hl, hmac as _hm, secrets as _sec
def _secret_key():
    k = os.environ.get("SPRITEOPS_SECRET", "")
    return _hl.sha256(k.encode()).digest() if k else None
def _enc(text):
    k = _secret_key()
    if not k:
        raise RuntimeError("SPRITEOPS_SECRET not set")
    nonce = _sec.token_bytes(16)
    stream = _hl.shake_256(k + nonce).digest(len(text.encode()))
    ct = bytes(a ^ b for a, b in zip(text.encode(), stream))
    tag = _hm.new(k, nonce + ct, _hl.sha256).digest()[:16]
    return base64.urlsafe_b64encode(nonce + tag + ct).decode()
def _dec(blob):
    k = _secret_key(); raw = base64.urlsafe_b64decode(blob.encode())
    nonce, tag, ct = raw[:16], raw[16:32], raw[32:]
    if not _hm.compare_digest(tag, _hm.new(k, nonce + ct, _hl.sha256).digest()[:16]):
        raise RuntimeError("token decrypt failed")
    stream = _hl.shake_256(k + nonce).digest(len(ct))
    return bytes(a ^ b for a, b in zip(ct, stream)).decode()
def oauth_configured():
    return bool(os.environ.get("GITHUB_OAUTH_CLIENT_ID")
                and os.environ.get("GITHUB_OAUTH_CLIENT_SECRET") and _secret_key())
def _users_db():
    c = db()
    c.executescript("""CREATE TABLE IF NOT EXISTS users(login TEXT PRIMARY KEY, token TEXT, added REAL);
    CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, login TEXT, created REAL);""")
    return c
def create_session(login, token):
    c = _users_db(); sid = _sec.token_urlsafe(32)
    c.execute("INSERT OR REPLACE INTO users VALUES(?,?,?)", (login, _enc(token), time.time()))
    c.execute("INSERT INTO sessions VALUES(?,?,?)", (sid, login, time.time()))
    c.commit(); c.close(); return sid
def session_user(sid):
    if not sid:
        return None
    c = _users_db()
    row = c.execute("SELECT u.login,u.token,s.created FROM sessions s JOIN users u ON u.login=s.login WHERE s.id=?",
                    (sid,)).fetchone(); c.close()
    if row and time.time() - row["created"] > 2592000:  # 30-day session cap
        return None
    if not row:
        return None
    try:
        return {"login": row["login"], "token": _dec(row["token"])}
    except Exception:
        return None
def disconnect(sid):
    u = session_user(sid)
    if not u:
        return False
    c = _users_db()
    c.execute("DELETE FROM sessions WHERE login=?", (u["login"],))
    c.execute("DELETE FROM users WHERE login=?", (u["login"],))
    c.commit(); c.close(); return True


# --- hackathon follow-up tied to a watched repo (user-entered, real) ---
CHECKLIST_DEFAULT = ["Code link ready", "Demo recorded", "Description written",
                     "Public post published", "Submitted"]
def hackathon_row(r):
    if not r: return None
    r = dict(r)
    try: r["checklist"] = json.loads(r.get("checklist") or "[]")
    except Exception: r["checklist"] = []
    return r
def get_hackathon(repo):
    repo = normalize_repo(repo)
    c = db()
    row = c.execute("SELECT * FROM hackathons WHERE repo=?", (repo,)).fetchone(); c.close()
    return hackathon_row(row)
def _clean_hackathon(d):
    if not isinstance(d, dict): raise ValueError("hackathon must be an object")
    s = lambda k: d.get(k).strip() if isinstance(d.get(k), str) else ""
    repo = normalize_repo(s("repo"))
    if not repo:
        raise ValueError("repo must be owner/name")
    for k in ("demo_url", "post_url", "submission_url"):
        v = s(k)
        if v and not re.match(r"https://[^\s]+$", v):
            raise ValueError(k + " must be an https URL or empty")
    checklist = d.get("checklist")
    if not isinstance(checklist, list) or not checklist:
        checklist = [{"label": x, "done": False} for x in CHECKLIST_DEFAULT]
    checklist = [{"label": str(x.get("label", "") if isinstance(x, dict) else x)[:80],
                  "done": bool(x.get("done")) if isinstance(x, dict) else False}
                 for x in checklist
                 if str(x.get("label", "") if isinstance(x, dict) else x).strip()][:12]
    return (repo, s("name")[:120], s("deadline")[:40], s("demo_url"),
            s("post_url"), s("submission_url"), json.dumps(checklist),
            s("next_action")[:240], time.time())

def save_hackathon(d):
    vals = _clean_hackathon(d)
    c = db()
    c.execute("INSERT OR REPLACE INTO hackathons VALUES(?,?,?,?,?,?,?,?,?)",
              vals)
    c.commit(); c.close()
    return get_hackathon(vals[0])

def save_workspace_hackathon(workspace_id, d):
    """A workspace's own hackathon row, keyed (workspace, exact repo).

    Same repo in two workspaces keeps two separate rows; one user's
    demo/deadline/checklist can never overwrite or leak into another's.
    """
    if not workspace_id:
        raise ValueError("workspace required")
    vals = _clean_hackathon(d)
    c = db()
    c.execute("INSERT OR REPLACE INTO workspace_hackathons"
              " VALUES(?,?,?,?,?,?,?,?,?,?)", (workspace_id, *vals))
    c.commit(); c.close()
    return _exact_hackathon(workspace_hackathon_rows(workspace_id),
                            vals[0])

# --- connector flow: change -> wake -> scan/repro/patch -> digest dispatch ---
# External sends NEVER happen without explicit approval of that dispatch.
# A destination that is not connected is reported blocked, never faked.
FLOW_DESTINATIONS = [
    {"id": "slack", "label": "Slack", "providers": ["slack", "slack_bot"],
     "target_label": "Channel ID (e.g. C0123ABC)", "kind": "message"},
    {"id": "discord", "label": "Discord", "providers": ["discord"],
     "target_label": "Channel ID", "kind": "message"},
    {"id": "email", "label": "Email", "providers": ["agentmail", "nightmail"],
     "target_label": "Recipient email", "kind": "message"},
    {"id": "linear", "label": "Linear issue", "providers": ["linear"],
     "target_label": "Team ID", "kind": "issue"},
    {"id": "jira", "label": "Jira issue", "providers": ["jira"],
     "target_label": "Project key", "kind": "issue"},
    {"id": "drive", "label": "Google Drive artifact", "providers": ["google_drive", "drive"],
     "target_label": "Folder ID", "kind": "artifact"},
    {"id": "notion", "label": "Notion artifact", "providers": ["notion"],
     "target_label": "Parent page ID", "kind": "artifact"},
    {"id": "box", "label": "Box artifact", "providers": ["box"],
     "target_label": "Folder ID (0 = root)", "kind": "artifact"},
    {"id": "bip", "label": "Build-in-public draft", "providers": [],
     "target_label": "Saved on disk for your approval to post", "kind": "draft"},
]
_in_flow = {"on": False}

def _flow_tables(c):
    c.executescript("""
    CREATE TABLE IF NOT EXISTS flows(id INTEGER PRIMARY KEY, repo TEXT, enabled INTEGER,
      steps TEXT, destinations TEXT, updated REAL);
    CREATE TABLE IF NOT EXISTS flow_runs(id INTEGER PRIMARY KEY, ts REAL, repo TEXT,
      trigger TEXT, status TEXT, detail TEXT, artifact TEXT);
    CREATE TABLE IF NOT EXISTS dispatches(id INTEGER PRIMARY KEY, flow_run_id INTEGER,
      ts REAL, destination TEXT, target TEXT, payload TEXT, status TEXT, result TEXT,
      decided_ts REAL, sent_ts REAL);""")

def gateway_base(provider):
    for c in gateway_list().get("connections", []):
        if c.get("provider") == provider and c.get("gateway_base_url"):
            return c["gateway_base_url"].rstrip("/")
    return None

def flow_destinations_status():
    cat = {c["provider"]: c for c in connectors_catalog({"role": "owner"})["connectors"]}
    out = []
    for d in FLOW_DESTINATIONS:
        conn = next((cat[p] for p in d["providers"] if p in cat and cat[p]["connected"]), None)
        avail = next((cat[p] for p in d["providers"] if p in cat), None)
        out.append({**d, "connected": True if d["id"] == "bip" else bool(conn),
                    "account": (conn or {}).get("account"),
                    "in_catalog": d["id"] == "bip" or bool(avail),
                    "setup_url": (avail or {}).get("setup_url"),
                    "provider": (conn or avail or {}).get("provider")})
    return out

def get_flow(repo=None):
    repo = normalize_repo(repo) or None
    c = db(); _flow_tables(c)
    row = c.execute("SELECT * FROM flows WHERE repo=? ORDER BY id DESC LIMIT 1",
                    (repo,)).fetchone() if repo else \
          c.execute("SELECT * FROM flows ORDER BY id DESC LIMIT 1").fetchone()
    c.close()
    if not row:
        return {"repo": repo or "", "enabled": False,
                "steps": {"scan": True, "repro": True, "patch_draft": True,
                          "digest": True, "only_on_change": True},
                "destinations": []}
    d = dict(row); d["enabled"] = bool(d["enabled"])
    d["steps"] = json.loads(d["steps"] or "{}")
    d["destinations"] = json.loads(d["destinations"] or "[]")
    return d

def save_flow(body):
    if not isinstance(body, dict): raise ValueError("flow must be an object")
    repo = normalize_repo(body.get("repo"))
    if not repo:
        raise ValueError("flow repo must be owner/name")
    steps_in = body.get("steps") if isinstance(body.get("steps"), dict) else {}
    steps = {k: bool(steps_in.get(k)) for k in
             ("scan", "repro", "patch_draft", "digest", "only_on_change")}
    dests = []
    valid = {d["id"] for d in FLOW_DESTINATIONS}
    for d in body.get("destinations") if isinstance(body.get("destinations"), list) else []:
        if isinstance(d, dict) and d.get("id") in valid:
            dests.append({"id": d["id"], "target": str(d.get("target") or "")[:200]})
    c = db(); _flow_tables(c)
    c.execute("DELETE FROM flows WHERE repo=?", (repo,))
    c.execute("INSERT INTO flows(repo,enabled,steps,destinations,updated) VALUES(?,?,?,?,?)",
              (repo, 1 if body.get("enabled") else 0, json.dumps(steps),
               json.dumps(dests), time.time()))
    c.commit(); c.close()
    log_event("flow", f"Flow {'enabled' if body.get('enabled') else 'saved (disabled)'} for {repo}: "
              f"{len(dests)} destination(s)", repo)
    return get_flow(repo)

def flow_state():
    c = db(); _flow_tables(c)
    q = lambda s: [dict(r) for r in c.execute(s).fetchall()]
    out = {"flow": get_flow(), "destinations": flow_destinations_status(),
           "flow_runs": q("SELECT * FROM flow_runs ORDER BY id DESC LIMIT 10"),
           "dispatches": q("SELECT * FROM dispatches ORDER BY id DESC LIMIT 20")}
    c.close(); return out

def _create_dispatches(flow, run_id, repo, digest, thread):
    status = {d["id"]: d for d in flow_destinations_status()}
    c = db(); _flow_tables(c); made = []
    for d in flow["destinations"]:
        st = status.get(d["id"], {})
        if d["id"] == "bip":
            payload, state = "\n\n---\n".join(thread), "pending_approval"
        elif not st.get("in_catalog"):
            payload, state = digest, "blocked_not_in_catalog"
        elif not st.get("connected"):
            payload, state = digest, "blocked_not_connected"
        elif not d.get("target"):
            payload, state = digest, "blocked_no_target"
        else:
            payload, state = digest, "pending_approval"
        cur = c.execute("INSERT INTO dispatches(flow_run_id,ts,destination,target,payload,status)"
                        " VALUES(?,?,?,?,?,?)",
                        (run_id, time.time(), d["id"], d.get("target", ""), payload, state))
        made.append((cur.lastrowid, d["id"], state))
    c.commit(); c.close()
    # Log after commit: log_event opens its own connection, which would
    # otherwise block on this transaction's lock (5s busy-timeout each)
    # and silently drop the event.
    for dispatch_id, dest, state in made:
        log_event("dispatch", f"{dest} dispatch #{dispatch_id}: {state}", repo)
    return [m[0] for m in made]

def run_flow(repo, trigger="manual", watch_result=None):
    repo = normalize_repo(repo)
    if not repo:
        raise ValueError("repo must be owner/name")
    flow = get_flow(repo)
    if not flow["enabled"] and trigger != "manual":
        return None
    c = db(); _flow_tables(c)
    cur = c.execute("INSERT INTO flow_runs(ts,repo,trigger,status,detail) VALUES(?,?,?,?,?)",
                    (time.time(), repo, trigger, "running", "Wake → scan"))
    run_id = cur.lastrowid; c.commit(); c.close()
    log_event("flow", f"Flow run #{run_id} started ({trigger})", repo)
    try:
        if watch_result is None:
            _in_flow["on"] = True
            try: watch_result = watch(repo, "flow")
            finally: _in_flow["on"] = False
        diff = watch_result["diff"]; n = sum(len(v) for v in diff.values())
        detail = [f"scan: {n} issue/PR change(s)"]
        if flow["steps"].get("only_on_change") and n == 0 and trigger != "manual":
            status = "done_no_change"
        else:
            if flow["steps"].get("repro"):
                r = run_repro("flow-smoke",
                    f"print('flow repro check {repo}: {n} change(s) to verify')")
                detail.append(f"repro exit {r['exit']}")
            if flow["steps"].get("patch_draft") and n:
                changed = [i for v in diff.values() for i in v]
                notes = "\n".join(f"- {i['kind']} #{i['number']} {i['title']} ({i['state']}) {i['url']}"
                                  for i in changed)
                draft_patch(f"{repo} change notes",
                            "", f"# Change notes for {repo}\n{notes}\n")
                detail.append("patch/change draft saved")
            made = _create_dispatches(flow, run_id, repo,
                                      watch_result["digest"], watch_result["thread"]) \
                if flow["steps"].get("digest") else []
            pend = 0
            if made:
                c = db(); pend = c.execute(
                    "SELECT COUNT(*) FROM dispatches WHERE flow_run_id=? AND status='pending_approval'",
                    (run_id,)).fetchone()[0]; c.close()
            detail.append(f"{len(made)} dispatch(es), {pend} awaiting approval")
            status = "awaiting_approval" if pend else "done"
        c = db(); c.execute("UPDATE flow_runs SET status=?,detail=?,artifact=? WHERE id=?",
                            (status, "; ".join(detail), watch_result.get("artifact", ""), run_id))
        c.commit(); c.close()
        log_event("flow", f"Flow run #{run_id} {status}: {'; '.join(detail)}", repo)
        set_phase("done", f"Flow {status}: {'; '.join(detail)}", repo)
        return {"flow_run_id": run_id, "status": status, "detail": "; ".join(detail)}
    except Exception as e:
        c = db(); c.execute("UPDATE flow_runs SET status='failed',detail=? WHERE id=?",
                            (str(e)[:300], run_id)); c.commit(); c.close()
        log_event("flow", f"Flow run #{run_id} failed: {str(e)[:160]}", repo)
        raise

def maybe_start_flow(repo, trigger, watch_result):
    if _in_flow["on"]:
        return None
    flow = get_flow(repo)
    if not flow["enabled"]:
        return None
    return run_flow(repo, trigger, watch_result=watch_result)

def _gateway_post(provider, path, payload, headers=None):
    base = gateway_base(provider)
    if not base:
        raise RuntimeError(f"{provider} is not connected")
    req = urllib.request.Request(base + path, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "SpriteOps",
                 **(headers or {})}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            body = r.read().decode(errors="replace")[:500]
            return f"HTTP {r.status} {body}"
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} {e.read().decode(errors='replace')[:300]}")

def send_dispatch(d):
    """Real send via the connected gateway. Raises honestly on any failure."""
    dest, target, text = d["destination"], d["target"], d["payload"]
    st = {x["id"]: x for x in flow_destinations_status()}[dest]
    if dest == "bip":
        path = save_artifact("bip-draft", "build-in-public draft", text)
        return f"Draft saved on disk: {path} (post it yourself when ready)"
    if not st["connected"]:
        raise RuntimeError(f"{st['label']} is not connected — nothing sent")
    prov = st["provider"]
    if dest == "slack":
        return _gateway_post(prov, "/chat.postMessage", {"channel": target, "text": text[:3500]})
    if dest == "discord":
        return _gateway_post(prov, f"/channels/{target}/messages", {"content": text[:1900]})
    if dest == "email":
        return _gateway_post(prov, "/messages",
            {"to": target, "subject": "SpriteOps digest", "text": text})
    if dest == "linear":
        return _gateway_post(prov, "/graphql", {"query":
            "mutation($t:String!,$title:String!,$desc:String!){issueCreate(input:{teamId:$t,title:$title,description:$desc}){success issue{identifier url}}}",
            "variables": {"t": target, "title": "SpriteOps repo change digest",
                          "desc": text[:8000]}})
    if dest == "notion":
        return _gateway_post(prov, "/v1/pages",
            {"parent": {"page_id": target},
             "properties": {"title": [{"text": {"content": "SpriteOps digest"}}]},
             "children": [{"object": "block", "type": "paragraph",
                           "paragraph": {"rich_text": [{"type": "text",
                               "text": {"content": text[:1900]}}]}}]},
            headers={"Notion-Version": "2022-06-28"})
    if dest == "box":
        return _gateway_post(prov, "/2.0/files/content",
            {"name": f"spriteops-digest-{int(time.time())}.md",
             "parent": {"id": target or "0"}, "content": text})
    raise RuntimeError(f"No send route for {dest} — nothing sent")

def decide_dispatch(dispatch_id, approve):
    c = db(); _flow_tables(c)
    row = c.execute("SELECT * FROM dispatches WHERE id=?", (dispatch_id,)).fetchone()
    if not row:
        c.close(); raise ValueError("dispatch not found")
    d = dict(row)
    if d["status"] != "pending_approval":
        c.close(); raise ValueError(f"dispatch is {d['status']}, not awaiting approval")
    if not approve:
        c.execute("UPDATE dispatches SET status='rejected',decided_ts=? WHERE id=?",
                  (time.time(), dispatch_id)); c.commit(); c.close()
        log_event("dispatch", f"{d['destination']} dispatch #{dispatch_id} rejected — not sent")
        return {"id": dispatch_id, "status": "rejected"}
    try:
        result = send_dispatch(d)
        c.execute("UPDATE dispatches SET status='sent',result=?,decided_ts=?,sent_ts=? WHERE id=?",
                  (result[:500], time.time(), time.time(), dispatch_id))
        c.commit(); c.close()
        log_event("dispatch", f"{d['destination']} dispatch #{dispatch_id} sent: {result[:120]}")
        return {"id": dispatch_id, "status": "sent", "result": result}
    except Exception as e:
        c.execute("UPDATE dispatches SET status='failed',result=?,decided_ts=? WHERE id=?",
                  (str(e)[:500], time.time(), dispatch_id))
        c.commit(); c.close()
        log_event("dispatch", f"{d['destination']} dispatch #{dispatch_id} FAILED: {str(e)[:160]}")
        return {"id": dispatch_id, "status": "failed", "result": str(e)}
