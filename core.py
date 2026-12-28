"""SpriteOps core: persistent repo/issue/PR watcher.

Real path: GitHub REST via a Sprites connector gateway. On a Sprite the
connector credential is held by Fly and injected by the gateway, so no key
ever sits on disk. Locally, set GITHUB_CONNECTOR_URL (gateway base) or
GITHUB_TOKEN (direct api.github.com) in the environment only.
Without either, watches fail honestly: GitHub not connected.
"""
import difflib, hashlib, json, os, re, sqlite3, subprocess, time, urllib.request
from . import brain as _brain, builder as _builder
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
    """)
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

def activity_feed(limit=50):
    c=db(); rows=[dict(r) for r in c.execute(
        "SELECT * FROM activity ORDER BY id DESC LIMIT ?",(limit,)).fetchall()]
    builds=[dict(r) for r in c.execute("SELECT * FROM builds ORDER BY id DESC LIMIT 20").fetchall()]
    c.close()
    for b in builds:
        try: b["plan"]=json.loads(b["plan"] or "{}")
        except Exception: b["plan"]={}
    return {"activity":rows,"builds":builds,"brain":brain_status(),
            "caps":{"agent_plan":_builder.AGENT_PLAN,"build_budget_usd":_builder.budget_usd(),
                    "ttl_hours":_builder.ttl_hours(),"llm_spend_cap_usd":_brain.spend_cap()}}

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
    if _phase["name"] in ("awake", "done", "listening", "speaking") and \
            time.time() - _phase["ts"] > AWAKE_TTL:
        set_phase("sleeping", "Idle")
    return dict(_phase)

def connector_mode():
    if gateway_url(): return "sprites-connector"
    if os.environ.get("GITHUB_TOKEN"): return "github-token-env"
    return "not-connected"

def fetch_repo(repo):
    """Issues+PRs for owner/name. Real API when connector/token present."""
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
        lines.append("No changes since last wake. Back to sleep.")
    return "\n".join(lines)

def make_thread(repo, diff):
    n = sum(len(v) for v in diff.values())
    posts = [f"SpriteOps woke up, checked {repo}, found {n} change(s), saved the artifacts, went back to sleep. 🧦"]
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
    return str(path)

def watch(repo, source="schedule"):
    """One wake cycle: fetch, diff vs last snapshot, persist, digest."""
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
               f"{repo}: {sum(len(v) for v in diff.values())} change(s) via {mode}", art))
    c.commit(); c.close()
    set_phase("done", f"Awake. Last run done, {sum(len(v) for v in diff.values())} change(s), artifact saved", repo)
    result = {"repo": repo, "mode": mode, "items": items, "diff": diff,
            "digest": digest, "thread": thread, "artifact": art, "phase": phase()}
    try:
        fr = maybe_start_flow(repo, source, result)
        if fr: result["flow"] = fr
    except Exception as e:
        result["flow_error"] = str(e)[:200]
    return result

def run_repro(name, script, timeout=15):
    """Isolated reproduction: scrubbed env, sandbox cwd, hard timeout."""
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
    diff = "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True),
                                         "a/file", "b/file"))
    body = f"# Patch draft: {title}\nStatus: DRAFT, not applied. Human review required.\n\n```diff\n{diff}```\n"
    return {"diff": diff, "artifact": save_artifact("patch-draft", title, body, log=True)}

def state():
    c = db()
    q = lambda s: [dict(r) for r in c.execute(s).fetchall()]
    one = lambda s: c.execute(s).fetchone()[0]
    # One-time labelled backfill: runs that predate the events table.
    if not c.execute("SELECT 1 FROM meta WHERE key='events_backfilled_v2'").fetchone():
        first = c.execute("SELECT MIN(ts) FROM events").fetchone()[0]
        for r in q("SELECT * FROM runs ORDER BY id"):
            if first is None or r["ts"] < first - 1:
                repo = r["summary"].split(":")[0] if "/" in r["summary"].split(":")[0] else None
                c.execute("INSERT INTO events(ts,kind,detail,repo) VALUES(?,?,?,?)",
                          (r["ts"], r["source"], r["summary"] + " (backfilled from run history)", repo))
        c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('events_backfilled_v2','1')")
        c.commit()
    snaps = []
    for r in q("SELECT id,ts,repo,payload,digest FROM snapshots ORDER BY id DESC LIMIT 5"):
        try: items = json.loads(r.pop("payload") or "[]")
        except Exception: items = []
        r["open_count"] = sum(1 for i in items if i.get("state") == "open")
        r["total_count"] = len(items); snaps.append(r)
    disk = 0
    for f in DATA.rglob("*"):
        try:
            if f.is_file(): disk += f.stat().st_size
        except OSError: pass
    out = {"mode": connector_mode(), "phase": phase(), "server_time": time.time(),
           "watchlist": q("SELECT * FROM watchlist ORDER BY added"),
           "runs": q("SELECT * FROM runs ORDER BY id DESC LIMIT 20"),
           "artifacts": q("SELECT id,ts,kind,title,path,body FROM artifacts ORDER BY id DESC LIMIT 30"),
           "snapshots": snaps,
           "events": q("SELECT * FROM events ORDER BY ts DESC, id DESC LIMIT 30"),
           "events_since": c.execute("SELECT MIN(ts) FROM events").fetchone()[0],
           "totals": {"runs": one("SELECT COUNT(*) FROM runs"),
                      "artifacts": one("SELECT COUNT(*) FROM artifacts"),
                      "snapshots": one("SELECT COUNT(*) FROM snapshots"),
                      "events": one("SELECT COUNT(*) FROM events"),
                      "disk_bytes": disk},
           "hackathons": [hackathon_row(r) for r in q("SELECT * FROM hackathons ORDER BY updated DESC")],
           "flow": flow_state(), "activity": q("SELECT * FROM activity ORDER BY id DESC LIMIT 30"), "builds": q("SELECT id,ts,name,status,auto_stop_at,url FROM builds ORDER BY id DESC LIMIT 10")}
    c.close(); return out

def add_watch(repo):
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo or ""):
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

def _repo_candidates(st, user):
    cands = []
    for src in (st["watchlist"], st["snapshots"], st.get("hackathons") or []):
        for r in src:
            if r.get("repo") and r["repo"] not in cands:
                cands.append(r["repo"])
    return cands

def _resolve_repo(q_raw, q, st, user):
    """Named owner/name, or bare repo name matched against known repos."""
    m = re.search(r"([\w.-]+/[\w.-]+)", q_raw)
    if m and not q_raw.lower().startswith("http"):
        return m.group(1).strip(".,!?"), []
    cands = _repo_candidates(st, user)
    hits = [c for c in cands if c.split("/")[-1].lower() in q or c.lower() in q]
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

def _save_context(patch):
    try:
        c = db(); row = c.execute("SELECT value FROM meta WHERE key='ask_context'").fetchone()
        ctx = json.loads(row[0]) if row else {}
        ctx.update(patch); ctx["ts"] = time.time()
        c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('ask_context',?)",
                  (json.dumps(ctx),)); c.commit(); c.close()
    except Exception:
        pass

def _load_context():
    try:
        c = db(); row = c.execute("SELECT value FROM meta WHERE key='ask_context'").fetchone()
        c.close(); return json.loads(row[0]) if row else {}
    except Exception:
        return {}

def _snapshot_for(repo_name):
    c = db()
    row = c.execute("SELECT digest,ts FROM snapshots WHERE repo=? ORDER BY id DESC LIMIT 1",
                    (repo_name,)).fetchone(); c.close()
    return dict(row) if row else None

def ask(question, user=None, history=None, confidence=None):
    """Relevant answers + hands-free actions for the whole site.

    Returns answer + actions[] the client executes (navigate, toggles,
    select/search, copy, connect, sleep...). Server-side actions (scan,
    add, repro, disconnect, checklist) run here. Unknown/low-confidence
    input clarifies instead of dumping irrelevant state.
    """
    q_raw = (question or "").strip()
    q = _norm_q(q_raw)
    # multi-step: "do X then Y then Z" runs each step in order, verifies, reports once
    parts = [x.strip(" .,") for x in re.split(r"\bthen\b|;|\bafter that\b", q_raw, flags=re.I)]
    parts = [x for x in parts if len(x) > 2]
    if len(parts) > 1 and not _is_hackathon_repo_request(q):
        results, hist = [], list(history or [])
        for part in parts:
            r = ask(part, user=user, history=hist, confidence=confidence)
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
    st = state(); ph = phase()
    history = [h for h in (history or []) if isinstance(h, dict)][-10:]
    ctx = " ".join(str(h.get("text", "")) for h in history).lower()
    woke = ph["name"] == "sleeping"
    default_repo = (st["watchlist"][0]["repo"] if st["watchlist"] else
                    (st["snapshots"][0]["repo"] if st["snapshots"] else "CrypJoHub/aegis-stream"))
    named_repo, ambiguous = _resolve_repo(q_raw, q, st, user)
    ask_ctx = _load_context()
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
                    "actions": [{"type": "sleep"}], "phase": set_phase("sleeping", "Idle", repo),
                    "mode": st["mode"], "repo": repo}
        if woke and not a.startswith(("You woke me", "Hi,")):
            a = "You woke me, I'm awake now. " + a
        return {"answer": a, "woke": woke, "action": act, "actions": actions,
                "phase": phase() if preserve_phase else set_phase("awake", "Awake · talking with you", repo),
                "mode": st["mode"], "repo": repo}
    def nav(view):
        return {"type": "navigate", "view": view}

    if not q:
        return done("Say that again? I didn't catch anything.", act="clarify")
    # follow-up yes/do-it resolves from context, never guesses a new topic
    if re.fullmatch(r"(yes|yeah|yep|do it|go ahead|please do|ok|okay|again|run it again)[.! ]*", q):
        if ask_ctx.get("last_intent") == "hackathon_sweep" and ask_ctx.get("last_repos"):
            q = "add them to watch"
        elif "scan" in ctx or "check" in ctx: q = "run a scan"
        elif "digest" in ctx: q = "regenerate digest"
        elif "sweater" in ctx: q = "turn sweater on"
        elif "sleep" in ctx: q = "sleep now"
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
        targets = ask_ctx.get("last_repos") or []
        if not targets:
            return done("Which repos? Ask me to look through your GitHub repos first, "
                        "or name one like owner/name and I'll add it.", act="clarify")
        already = {w["repo"] for w in st["watchlist"]}
        added = []
        for t in targets:
            if t not in already:
                add_watch(t); added.append(t)
        verified = {w["repo"] for w in state()["watchlist"]}
        ok = all(t in verified for t in targets)
        return done(f"Added {len(added)} new ({', '.join(added) if added else 'none'}), "
                    f"{len(targets) - len(added)} already watching. "
                    f"Verified on your watchlist: {len(targets)} repo(s)"
                    + ("." if ok else ", but verification failed for some.")
                    + " Opening Watchlist.", [nav("watchlist")], act="add_context_repos")
    # hackathon repo sweep: look through repos, sort hackathon-linked, add to watch.
    # Must run before generic watchlist/hackathon/status intents, which used to
    # swallow this request and repeat the default watched repo.
    if _is_hackathon_repo_request(q):
        want_add = bool(re.search(r"\b(add|watch|watchlist|track|monitor)\b", q)) \
            and not re.search(r"\b(which|what).*\b(watching|watchlist)\b", q)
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
        save_artifact("hackathon-sweep", "hackathon repos", "\n".join(body), log=True)
        log_event("hackathon-sweep",
                  f"Checked {sweep['checked']} repos, {len(ranked)} hackathon-linked"
                  + (f", added {len(added)} to watchlist" if want_add else ""))
        total_watch = len(state()["watchlist"]) if want_add else len(already)  # verified re-read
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
                       "last_intent": "hackathon_sweep"})
        return done(answer, [nav("watchlist")], act="hackathon_sweep", preserve_phase=True)
    # GitHub activity analytics: active days / streak / commits / PRs / issues
    if _is_github_activity_query(q):
        set_phase("searching", "Checking your GitHub activity")
        try:
            rep = github_activity(q, user)
            log_event("github-activity", rep[:300])
            set_phase("done", "GitHub activity report ready")
            return done(rep, act="github_activity", preserve_phase=True)
        except Exception as e:
            set_phase("error", f"GitHub activity failed: {str(e)[:100]}")
            return done(f"I couldn't check your GitHub activity: {e}. "
                        "Connect GitHub on the Connectors page and ask me again.",
                        [nav("connectors")], preserve_phase=True)
    # connector account status report (any connected connector)
    if _is_github_profile_query(q):
        set_phase("searching", "Checking your GitHub profile")
        try:
            rep = github_profile(q, user)
            log_event("github-profile", rep[:300])
            set_phase("done", "GitHub profile report ready")
            return done(rep, act="github_profile", preserve_phase=True)
        except Exception as e:
            set_phase("error", f"GitHub profile failed: {str(e)[:100]}")
            return done(f"I couldn't check your GitHub profile: {e}. "
                        "Connect GitHub on the Connectors page and ask me again.",
                        [nav("connectors")], preserve_phase=True)
    conn_q = _connector_status_query(q)
    if conn_q:
        set_phase("searching", f"Checking {conn_q} connector status")
        try:
            rep = connector_status(conn_q, user, st)
        except Exception as e:
            rep = {"answer": f"I couldn't check that connector: {e}. Opening Connectors.",
                   "errors": [str(e)]}
        save_artifact("connector-status", str(conn_q), rep["answer"], log=True)
        log_event("connector-status", rep["answer"][:300])
        _save_context({"last_connector": conn_q, "last_intent": "connector_status"})
        set_phase("error" if rep.get("errors") else "done",
                  f"Connector status: {conn_q}" + (" with errors" if rep.get("errors") else " ok"))
        actions = [nav("connectors")]
        if conn_q not in ("all", "github"):
            actions.append({"type": "conn_search", "value": str(conn_q).replace("_", " ")})
        return done(rep["answer"] + " Opening Connectors.", actions,
                    act="connector_status", preserve_phase=True)
    # connect / disconnect / test / search connectors
    if re.search(r"\b(flow|dispatch|approval|approve|pending send|connector flow)\b", q):
        fs = flow_state(); fl = fs["flow"]
        pend = [d for d in fs["dispatches"] if d["status"] == "pending_approval"]
        blocked = [d for d in fs["dispatches"] if d["status"].startswith("blocked")]
        conn = [d["label"] for d in fs["destinations"] if d["connected"]]
        if re.search(r"\b(run|start|trigger)\b.*\bflow\b|\bflow\b.*\b(run|now)\b", q):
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
        return done(f"Connector mode is {st['mode']}. Opening Connectors so you can see it live.",
                    [nav("connectors"), {"type": "test_connector"}])
    if "disconnect" in q:
        if user and disconnect(user.get("sid")):
            return done(f"Disconnected {user['login']}. Your token is deleted from my disk.",
                        [nav("connectors")])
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
        hs = st.get("hackathons") or []
        if not hs:
            return done("No hackathon linked yet. Opening page 7 so we can link the repo first.",
                        [nav("settings")])
        h = hs[0]; label_q = m.group(1); done_flag = m.group(2) != "undone" and m.group(2) != "not done"
        hit = None
        for item in h["checklist"]:
            if any(w in item["label"].lower() for w in label_q.split() if len(w) > 2):
                item["done"] = done_flag; hit = item["label"]; break
        if not hit:
            return done("I couldn't match that to a checklist item: " +
                        ", ".join(i["label"] for i in h["checklist"]) + ".", [nav("settings")])
        save_hackathon({**h, "checklist": h["checklist"]})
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
        try:
            add_watch(named_repo)
        except Exception as e:
            return done(f"I couldn't add that: {e}. Use owner/name, like CrypJoHub/aegis-stream.")
        if want_scan or re.search(r"\band\b", q):
            try:
                r = watch(named_repo, "voice")
                n = sum(len(v) for v in r["diff"].values())
                return done(f"Added {named_repo} and checked it via {r['mode']}: {n} change(s), digest saved. Opening Watchlist.",
                            [nav("watchlist"), {"type": "select_repo", "repo": named_repo}], preserve_phase=True)
            except Exception as e:
                return done(f"Added {named_repo} to your watchlist, but the first check failed: {e}",
                            [nav("watchlist"), {"type": "select_repo", "repo": named_repo}], preserve_phase=True)
        return done(f"Added {named_repo} to your watchlist. I'll diff it on every wake. Say scan and I'll check it now.",
                    [nav("watchlist"), {"type": "select_repo", "repo": named_repo}])
    # scan / status report / regenerate (fresh, real)
    if want_scan or re.search(r"\b(regenerate|refresh)\b.*\bdigest\b|\bmanual wake\b|\bwake up and\b", q):
        target = named_repo or repo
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
            extra = (" Changed: " + "; ".join(changed) + ".") if changed else " Nothing new since last wake."
            return done(f"Status report on {target}: checked via {r['mode']}, {n} change(s). {open_line}.{extra} Digest saved as an artifact.",
                        actions, preserve_phase=True)
        except Exception as e:
            return done(f"I tried to check {target}, but it failed: {e}. Connect GitHub on the Connectors page if that's the blocker.",
                        actions or [nav("connectors")], preserve_phase=True)
    # repro
    if re.search(r"\brepro\b|reproduce|smoke test", q) and re.search(r"\b(run|do|start)\b", q):
        r = run_repro("voice-smoke", "print('spriteops repro ok')")
        return done(f"Repro ran in the isolated sandbox, exit {r['exit']}, output saved as an artifact. Opening Runs.",
                    [nav("runs")], preserve_phase=True)
    # pull up / open a repo: navigate + select + last known status
    if named_repo and re.search(r"\b(pull up|open|show|bring up|go to|look at)\b", q):
        snap = _snapshot_for(named_repo)
        if snap:
            open_m = re.search(r"Open: (\d+)", snap["digest"])
            last = snap["digest"].splitlines()[-1] if snap["digest"] else ""
            info = f"Last snapshot {time.strftime('%d %b %H:%M', time.localtime(snap['ts']))}, {open_m.group(1) if open_m else '?'} open. {last}"
        else:
            info = "No snapshot yet. Say scan and I'll check it fresh."
        return done(f"Pulling up {named_repo} on your Watchlist. {info}",
                    [nav("watchlist"), {"type": "select_repo", "repo": named_repo}])
    # navigation to any page
    if re.search(r"\b(open|show|go to|take me to|bring up|pull up|switch to)\b", q):
        for key in sorted(_VIEWS, key=len, reverse=True):
            if re.search(r"\b" + re.escape(key) + r"\b", q):
                view = _VIEWS[key]
                extra = ""
                if view == "settings" and (st.get("hackathons")):
                    h = st["hackathons"][0]
                    left = [i["label"] for i in h["checklist"] if not i["done"]]
                    extra = f" {h['name'] or 'Hackathon'} deadline {h['deadline'] or 'not set'}, checklist {len(h['checklist'])-len(left)}/{len(h['checklist'])} done."
                return done(f"Opening {view}.{extra}", [nav(view)])
    if re.search(r"^\s*(wake|wake up|hey|hi|hello)\b", q):
        return done("Hi, I'm awake now, what do you want me to do?")
    # --- relevant info questions (tight intents) ---
    if re.search(r"\b(my repos|list repos|repositories|which repos)\b", q):
        try:
            repos = list_repos(user["token"] if user else None)
            names = ", ".join(r["full_name"] for r in repos[:8])
            return done(f"You have {len(repos)} repos. Most recent: {names}. Opening Watchlist, tell me which to pull up.",
                        [nav("watchlist")])
        except Exception as e:
            return done(f"I couldn't load your repos: {e}")
    if re.search(r"\bconnectors?\b", q) or re.search(r"\bgithub\b.*\b(connected|status)\b", q):
        cat = connectors_catalog()
        conn = ", ".join(c["name"] or c["provider"] for c in cat["connected"]) or "none yet"
        me = f" You're connected as {user['login']}." if user else " You can connect your own GitHub there."
        return done(f"{len(cat['connectors'])} connectors in the catalog. Connected for this Sprite: {conn}, mode {st['mode']}, credential held by the Fly gateway, never on my disk." + me,
                    [nav("connectors")])
    if re.search(r"\b(status|what are you doing|are you awake|your state)\b", q):
        last = f" Last run: {run['summary']}." if run else " No runs yet."
        return done(f"I'm awake ({ph['name']}). Watching {repo} via {st['mode']}." + last)
    if re.search(r"\b(what changed|changes|diff|open issues|open prs|pull requests)\b", q):
        snap = _snapshot_for(repo)
        if not snap:
            return done(f"No snapshot for {repo} yet. Say scan and I'll check it fresh.")
        return done(f"{repo}: " + (snap["digest"].splitlines()[2] if len(snap["digest"].splitlines()) > 2 else "")
                    + " " + (snap["digest"].splitlines()[-1] if snap["digest"] else ""))
    if re.search(r"\b(artifacts?|saved files?)\b", q):
        return done(f"{st['totals']['artifacts']} artifact(s) on disk. Latest: "
                    f"{st['artifacts'][0]['title'] if st['artifacts'] else 'none yet'}. Opening Artifacts.",
                    [nav("artifacts")])
    if re.search(r"\b(digest|draft thread)\b", q):
        return done("Opening the Digest page with the latest digest and draft thread.", [nav("digest")])
    if re.search(r"\b(cost|usage|spend|idle|bill|price)\b", q):
        return done("Idle cost is zero while I sleep to zero. Live usage and the spend cap live in the Fly dashboard, I can't read them from inside the Sprite.")
    if re.search(r"\b(watchlist|watching|which repo)\b", q):
        wl = ", ".join(w["repo"] for w in st["watchlist"]) or repo
        return done(f"I'm watching {wl}. Opening Watchlist.", [nav("watchlist")])
    if re.search(r"\b(last run|run history|when did you)\b", q):
        if not run:
            return done("No runs yet. Tell me to run a scan and I'll do the first one now.")
        return done(f"Last run {time.strftime('%d %b %H:%M', time.localtime(run['ts']))}: {run['summary']}. "
                    f"{st['totals']['runs']} run(s) recorded. Opening Runs.", [nav("runs")])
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
    if re.search(r"\b(hack-?mas|hackathon|deadline|prize|submit|checklist)\b", q):
        hs = st.get("hackathons") or []
        if hs:
            h = hs[0]; left = [x["label"] for x in h["checklist"] if not x["done"]]
            return done(f"{h['name'] or 'Hackathon'} for {h['repo']}: deadline {h['deadline'] or 'not set'}. "
                        f"Checklist {len(h['checklist'])-len(left)}/{len(h['checklist'])} done"
                        + (f", still open: {', '.join(left)}." if left else ", all done.")
                        + (f" Next action: {h['next_action']}" if h.get("next_action") else "")
                        + " Opening page 7.", [nav("settings")])
        return done("No hackathon linked yet. Opening page 7: link the watched repo to its hackathon, "
                    "deadline, demo and post links, and I'll track countdown and checklist. "
                    "Hack-mas itself: submit before 2 January, 09:00 WAT.", [nav("settings")])
    if re.search(r"\b(oauth|token|password|secret|credential|security|privacy)\b", q):
        return done("Your GitHub token is encrypted on disk with a server secret, tied to your session only, "
                    "30-day cap, Disconnect deletes it. The owner's connector credential never touches the Sprite.")
    if re.search(r"\b(what time|what date|today|what day)\b", q):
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
    # autonomous build/deploy request
    if re.search(r"\b(build|make|create|deploy|ship)\b", q) and re.search(
            r"\b(app|site|website|api|service|sprite|machine|database|postgres|tool|page|bot|agent)\b", q):
        try:
            set_phase("searching", "Planning build inside prepaid caps")
            planned = plan_build(q_raw, user); plan = planned["plan"]
            if plan["blocked"]:
                ans = (f"Plan ready for {plan['name']} ({plan['target']}"
                       + (", Postgres" if plan["database"] else "")
                       + f"), est ${plan['est_cost_usd']:.2f}, auto-stop {plan['ttl_hours']}h. "
                       "Blocked: " + "; ".join(plan["blocked"]) + ". "
                       + ("Payment needs your approval in Link: "
                          + planned["payment_approval"]["owner_command"]
                          + " — I never pay or add a card myself."
                          if planned.get("payment_approval") else ""))
                return done(ans, [nav("settings")], act="build_blocked", preserve_phase=True)
            built = execute_build(q_raw, {}, user)
            return done(f"Built {built['build']} on my disk, target {built['target']}, "
                        f"est ${built['est_cost_usd']:.2f}, auto-stop in {plan['ttl_hours']}h. "
                        + (f"Open {built['url']}" if built.get("url") else built["note"])
                        + " Activity feed updated.", [nav("runs")], act="build", preserve_phase=True)
        except Exception as e:
            return done(f"Build planning failed: {e}", act="build_error", preserve_phase=True)
    # general question / anything else: real LLM brain with tools
    try:
        r = brain_ask(q_raw, user, history)
        return done(r["answer"], r.get("actions") or [], act="brain", preserve_phase=True)
    except Exception as e:
        bs = brain_status()
        if not bs["configured"]:
            return done("My LLM brain isn't connected yet, so I can't answer general "
                        "questions properly. Free, no card: enable Fly managed OpenRouter "
                        "connector (free models only at $0 cap), or add an OpenRouter/Groq/"
                        "Gemini free key, or local Ollama. Meanwhile ask me to scan a repo, "
                        "report on a connector, or build inside caps.", act="brain_unconfigured")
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
      t("scan_repo","Scan a repo owner/name for issue/PR changes",{"repo":{"type":"string"}},["repo"]),
      t("add_watch","Add repo owner/name to watchlist",{"repo":{"type":"string"}},["repo"]),
      t("run_repro","Run isolated repro script",{"name":{"type":"string"},"script":{"type":"string"}},["script"]),
      t("navigate","Open a page: overview watchlist runs digest artifacts connectors settings",{"view":{"type":"string"}},["view"]),
      t("brain_status","LLM brain providers, free options, spend cap"),
      t("plan_build","Plan an autonomous build/deploy inside prepaid caps; returns estimate, blocks, payment approval if needed",{"request":{"type":"string"}},["request"]),
      t("execute_build","Build files on disk and deploy inside caps. Blocked plans do not execute; payment is never executed.",{"request":{"type":"string"},"files":{"type":"object"}},["request"]),
      t("activity_feed","Recent activity feed and builds"),
    ]

def _run_tool(name, args, user=None):
    log_activity("tool", f"{name} {json.dumps(args)[:200]}", "running")
    try:
        if name=="get_state":
            st=state(); r={k:st[k] for k in ("mode","phase","watchlist","totals")}
            r["runs"]=st["runs"][:5]; r["activity"]=st.get("activity",[])[:10]
        elif name=="github_repos":
            r={"repos":[x["full_name"] for x in list_repos(user["token"] if user else None)][:30]}
        elif name=="github_activity": r={"report":github_activity(args.get("query","this month"),user)}
        elif name=="github_profile": r={"report":github_profile(args.get("query","profile"),user)}
        elif name=="connector_status": r=connector_status(args.get("connector","all"),user,state())
        elif name=="scan_repo":
            w=watch(args["repo"],"brain"); r={"repo":args["repo"],"mode":w["mode"],
              "changes":{k:len(v) for k,v in w["diff"].items()},"digest":w["digest"][:1500]}
        elif name=="add_watch": r={"added":add_watch(args["repo"]),"repo":args["repo"]}
        elif name=="run_repro": r=run_repro(args.get("name","brain-repro"),args["script"])
        elif name=="navigate":
            v=args.get("view","overview"); r={"opening":v,"actions":[{"type":"navigate","view":v}]}
        elif name=="brain_status": r=brain_status()
        elif name=="plan_build": r=plan_build(args["request"],user)
        elif name=="execute_build": r=execute_build(args["request"],args.get("files") or {},user)
        elif name=="activity_feed": r=activity_feed(30)
        else: r={"error":f"unknown tool {name}"}
        log_activity("tool", f"{name} done", "done")
        return r
    except Exception as e:
        log_activity("tool", f"{name} failed: {e}", "error")
        raise

def _fly_usage():
    """Best-effort counts/credit; unknown stays None, caps still enforced."""
    return {"machines":None,"sprites":None,"credit_usd":None}

def plan_build(request, user=None):
    usage={k:(v or 0) for k,v in _fly_usage().items() if k!="credit_usd"}
    usage["credit_usd"]=_fly_usage()["credit_usd"]
    plan=_builder.plan_build(request,usage)
    out={"plan":plan,"caps":activity_feed(1)["caps"]}
    if plan["needs_payment_approval"]:
        out["payment_approval"]=_builder.payment_approval(plan)
    log_activity("build-plan", f"{plan['name']}: est ${plan['est_cost_usd']:.2f} "
                 + ("blocked: "+"; ".join(plan["blocked"]) if plan["blocked"] else "within caps"),
                 "blocked" if plan["blocked"] else "done")
    return out

def execute_build(request, files=None, user=None):
    planned=plan_build(request,user); plan=planned["plan"]
    if plan["blocked"]:
        return {"executed":False,"reason":"blocked by caps","plan":plan,
                "payment_approval":planned.get("payment_approval"),
                "note":"Nothing built or deployed, no payment made. Owner approval/budget needed first."}
    if not files:
        files={"index.html":f"<!doctype html><title>{plan['name']}</title>"
               f"<h1>{plan['name']}</h1><p>Built by SpriteOps: {request}</p>"}
    made=_builder.scaffold(DATA,plan,files)
    # Test: serve check = files exist + entry readable (real deploy target below)
    entry=Path(made["dir"])/"index.html"
    tested=entry.is_file() and entry.stat().st_size>0
    status="running" if tested else "failed"
    url=None
    if plan["target"]=="existing-sprite" and tested:
        url=f"/builds/{plan['name']}/"
    c=db(); c.execute("INSERT INTO builds(ts,name,request,plan,status,auto_stop_at,url) VALUES(?,?,?,?,?,?,?)",
                      (time.time(),plan["name"],request,json.dumps(plan),status,plan["auto_stop_at"],url))
    c.commit(); c.close()
    log_activity("build", f"{plan['name']} built {made['files']} target={plan['target']} "
                 f"auto-stop in {plan['ttl_hours']}h", status)
    return {"executed":tested,"build":plan["name"],"files":made["files"],"url":url,
            "target":plan["target"],"auto_stop_at":plan["auto_stop_at"],
            "est_cost_usd":plan["est_cost_usd"],
            "note":("Live on this Sprite under /builds/ (no new paid resource)."
                    if url else "Built on disk; new Sprite/Machine/DB creation goes through "
                    "Fly MCP/API with the same caps and auto-stop.")}

def auto_stop_due():
    c=db(); rows=[dict(r) for r in c.execute(
        "SELECT * FROM builds WHERE status='running' AND auto_stop_at<=?",(time.time(),)).fetchall()]
    for b in rows:
        c.execute("UPDATE builds SET status='stopped' WHERE id=?",(b["id"],))
    c.commit(); c.close()
    for b in rows:
        log_activity("auto-stop", f"{b['name']} stopped at TTL cap", "done")
    return rows

def brain_ask(question, user=None, history=None):
    gw=None
    for c in gateway_list().get("connections",[]):
        if c.get("provider")=="openrouter" and c.get("gateway_base_url"):
            gw=c["gateway_base_url"]; break
    set_phase("searching","Thinking with LLM brain")
    r=_brain.run(question,history,_tool_specs(),
                 lambda n,a:_run_tool(n,a,user),gw,_llm_spend())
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
        return _gw_list["data"] or {"available": [], "connections": []}

def connectors_catalog():
    d = gateway_list()
    conns = {c.get("provider"): c for c in d.get("connections", [])}
    out = []
    for a in d.get("available", []):
        c = conns.get(a.get("provider"))
        out.append({"provider": a.get("provider"), "name": a.get("display_name"),
                    "description": a.get("description"), "auth_kind": a.get("auth_kind"),
                    "setup_url": a.get("setup_url"), "connected": bool(c),
                    "account": (c or {}).get("provider_account_name") or (c or {}).get("username")})
    return {"connectors": out, "connected": [c for c in out if c["connected"]],
            "note": "Sprites connectors are organization-level: one credential per provider in the Fly org, granted to Sprites by policy. Other users connect their own GitHub via SpriteOps OAuth below; they never use the org owner's connector."}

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

def _gh_base_headers(user):
    if user and user.get("token"):
        return "https://api.github.com", {"Authorization": f"Bearer {user['token']}"}, \
            f"your connected GitHub ({user.get('login', 'you')})"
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
    return {"source": source, "checked": len(repos),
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
    import datetime as _dt
    today = _dt.date.today()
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
    import datetime as _dt, urllib.parse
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
        try: return _dt.date.fromisoformat((e.get("created_at") or "")[:10])
        except Exception: return None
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
                d = (((it.get("commit") or {}).get("author") or {}).get("date") or "")[:10]
                try:
                    dd = _dt.date.fromisoformat(d)
                    if start <= dd <= end: active_days.add(dd)
                except Exception: pass
    # streak from all known active days (events window)
    all_days = {eday(e) for e in events if eday(e)}
    today = _dt.date.today()
    streak, cur = 0, today if today in all_days else today - _dt.timedelta(days=1)
    while cur in all_days:
        streak += 1; cur -= _dt.timedelta(days=1)
    repos_touched = sorted({(e.get("repo") or {}).get("name") for e in in_period} - {None})
    days_sorted = sorted(active_days)
    day_list = ", ".join(d.strftime("%d %b") for d in days_sorted[-10:])
    parts = [f"You've been active on GitHub on {len(active_days)} day(s) in {label} "
             f"({start.strftime('%d %b')} to {end.strftime('%d %b %Y')}), @{login} via {source}."]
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

def connector_status(query=None, user=None, st=None):
    """Status report for one connector (by name/provider) or all connected."""
    cat = connectors_catalog()
    conns = {c.get("provider"): c for c in gateway_list().get("connections", [])}
    if not query or query == "all":
        reports = [connector_status(c["provider"], user, st) for c in cat["connected"]]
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
        match = {"provider": "github", "name": "GitHub", "connected": bool(gateway_url() or user),
                 "account": (user or {}).get("login"), "setup_url": None}
    if not match:
        return {"found": False, "answer":
                f"Sorry, I can't help with that. No connector called “{query}” in the catalog. "
                "You can ask me to do something else like status report on GitHub, "
                "or open Connectors to see all " + str(len(cat["connectors"])) + "."}
    provider, label = match["provider"], match["name"] or match["provider"]
    # GitHub: richest report, per-user session first, else owner connector
    if provider == "github":
        try:
            base, hdr, source = _gh_base_headers(user)
            repos = list_repos(user.get("token") if user else None)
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

def _connector_status_query(q):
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
    cat = connectors_catalog()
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
    c = db()
    row = c.execute("SELECT * FROM hackathons WHERE repo=?", (repo,)).fetchone(); c.close()
    return hackathon_row(row)
def save_hackathon(d):
    repo = (d.get("repo") or "").strip()
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise ValueError("repo must be owner/name")
    for k in ("demo_url", "post_url", "submission_url"):
        v = (d.get(k) or "").strip()
        if v and not re.match(r"https://[^\s]+$", v):
            raise ValueError(k + " must be an https URL or empty")
    checklist = d.get("checklist")
    if not isinstance(checklist, list) or not checklist:
        checklist = [{"label": x, "done": False} for x in CHECKLIST_DEFAULT]
    checklist = [{"label": str(x.get("label", ""))[:80], "done": bool(x.get("done"))}
                 for x in checklist if str(x.get("label", "")).strip()][:12]
    c = db()
    c.execute("INSERT OR REPLACE INTO hackathons VALUES(?,?,?,?,?,?,?,?,?)",
              (repo, (d.get("name") or "")[:120], (d.get("deadline") or "")[:40],
               (d.get("demo_url") or "").strip(), (d.get("post_url") or "").strip(),
               (d.get("submission_url") or "").strip(), json.dumps(checklist),
               (d.get("next_action") or "")[:240], time.time()))
    c.commit(); c.close()
    return get_hackathon(repo)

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
    cat = {c["provider"]: c for c in connectors_catalog()["connectors"]}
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
    repo = (body.get("repo") or "").strip()
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise ValueError("flow repo must be owner/name")
    steps = {k: bool((body.get("steps") or {}).get(k)) for k in
             ("scan", "repro", "patch_draft", "digest", "only_on_change")}
    dests = []
    valid = {d["id"] for d in FLOW_DESTINATIONS}
    for d in body.get("destinations") or []:
        if d.get("id") in valid:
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
        made.append(cur.lastrowid)
        log_event("dispatch", f"{d['id']} dispatch #{cur.lastrowid}: {state}", repo)
    c.commit(); c.close(); return made

def run_flow(repo, trigger="manual", watch_result=None):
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
        detail = [f"scan: {n} change(s)"]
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
