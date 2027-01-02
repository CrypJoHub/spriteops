"""WorkOS multi-user workspaces for SpriteOps.

Every WorkOS user gets a personal workspace on first sign-in (or first
/api/me after this shipped, so existing sessions are covered). Members
can be invited by email before they ever sign in; the invite is claimed
automatically when that email signs in via WorkOS. Roles gate actions:

  viewer  read workspace, request a repo watch (goes to approvals)
  member  + add/remove workspace watchlist repos directly
  admin   + invite/remove members, set roles (below owner), decide approvals
  owner   + rename workspace, everything; cannot be removed/demoted

Workspace data (watchlist, members, approvals, audit) is isolated per
workspace. The global/demo state, owner connector, GitHub sessions,
builder, chat and Fly owner controls are untouched.
"""
import re, secrets, time
from . import core, memory

ROLES = ("viewer", "member", "admin", "owner")
_RANK = {r: i for i, r in enumerate(ROLES)}
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_REPO = re.compile(r"^[\w.-]+/[\w.-]+$")


def _db():
    c = core.db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS workspaces(
      id TEXT PRIMARY KEY, owner_id TEXT, name TEXT, created REAL);
    CREATE TABLE IF NOT EXISTS workspace_members(
      workspace_id TEXT, user_id TEXT, role TEXT, joined REAL,
      PRIMARY KEY(workspace_id, user_id));
    CREATE TABLE IF NOT EXISTS workspace_invites(
      workspace_id TEXT, email TEXT, role TEXT, invited_by TEXT,
      created REAL, PRIMARY KEY(workspace_id, email));
    CREATE TABLE IF NOT EXISTS workspace_watchlist(
      workspace_id TEXT, repo TEXT, added_by TEXT, added REAL,
      PRIMARY KEY(workspace_id, repo));
    CREATE TABLE IF NOT EXISTS workspace_approvals(
      id INTEGER PRIMARY KEY, workspace_id TEXT, kind TEXT, detail TEXT,
      requested_by TEXT, status TEXT, decided_by TEXT, created REAL,
      decided REAL);
    CREATE TABLE IF NOT EXISTS workspace_audit(
      id INTEGER PRIMARY KEY, workspace_id TEXT, user_id TEXT,
      action TEXT, detail TEXT, ts REAL);""")
    return c


def _audit(c, ws_id, user_id, action, detail=""):
    c.execute("INSERT INTO workspace_audit(workspace_id,user_id,action,detail,ts)"
              " VALUES(?,?,?,?,?)",
              (ws_id, user_id, action, str(detail)[:300], time.time()))
    c.execute("DELETE FROM workspace_audit WHERE workspace_id=? AND id NOT IN"
              " (SELECT id FROM workspace_audit WHERE workspace_id=?"
              "  ORDER BY id DESC LIMIT 500)", (ws_id, ws_id))


def _default_name(user):
    name = (user.get("name") or "").strip()
    if name and "@" not in name:
        return f"{name.split()[0]}'s workspace"
    local = (user.get("email") or "my").split("@")[0]
    return f"{local}'s workspace"


def ensure_workspace(user):
    """Personal workspace + claim email invites. Idempotent.

    Returns (workspace_row_dict, role) for the user's primary workspace
    (their own if they have one, else the oldest they belong to)."""
    if not user or not user.get("id"):
        return None, None
    c = _db()
    email = (user.get("email") or "").strip().lower()
    # Claim pending invites for this email.
    if email:
        for inv in c.execute("SELECT * FROM workspace_invites WHERE email=?",
                             (email,)).fetchall():
            c.execute("INSERT OR IGNORE INTO workspace_members VALUES(?,?,?,?)",
                      (inv["workspace_id"], user["id"], inv["role"], time.time()))
            _audit(c, inv["workspace_id"], user["id"], "member.joined",
                   f"{email} claimed invite as {inv['role']}")
        c.execute("DELETE FROM workspace_invites WHERE email=?", (email,))
    own = c.execute("SELECT * FROM workspaces WHERE owner_id=? ORDER BY created"
                    " LIMIT 1", (user["id"],)).fetchone()
    if not own:
        ws_id = "ws_" + secrets.token_urlsafe(12)
        c.execute("INSERT INTO workspaces VALUES(?,?,?,?)",
                  (ws_id, user["id"], _default_name(user), time.time()))
        c.execute("INSERT OR IGNORE INTO workspace_members VALUES(?,?,?,?)",
                  (ws_id, user["id"], "owner", time.time()))
        _audit(c, ws_id, user["id"], "workspace.created", _default_name(user))
        own = c.execute("SELECT * FROM workspaces WHERE id=?",
                        (ws_id,)).fetchone()
    c.commit()
    row = c.execute(
        "SELECT w.*, m.role FROM workspaces w JOIN workspace_members m"
        " ON m.workspace_id=w.id AND m.user_id=?"
        " ORDER BY (w.owner_id=?) DESC, m.joined LIMIT 1",
        (user["id"], user["id"])).fetchone()
    c.close()
    if not row:
        return dict(own), "owner"
    role = row["role"]
    return {k: row[k] for k in ("id", "owner_id", "name", "created")}, role


def resolve(user, workspace_id=None):
    """Resolve the selected workspace, honouring an explicit id only
    when this user is actually a member of it. Invites are claimed
    first (ensure_workspace), so a just-invited workspace resolves."""
    if not user or not user.get("id"):
        raise PermissionError("Sign in with WorkOS to use your workspace.")
    ws, role = ensure_workspace(user)
    if workspace_id and str(workspace_id) != ws["id"]:
        c = _db()
        row = c.execute(
            "SELECT w.*, m.role FROM workspaces w JOIN workspace_members m"
            " ON m.workspace_id=w.id AND m.user_id=? WHERE w.id=?",
            (user["id"], str(workspace_id))).fetchone()
        c.close()
        if not row:
            raise PermissionError("You are not a member of that workspace.")
        ws = {k: row[k] for k in ("id", "owner_id", "name", "created")}
        role = row["role"]
    return ws, role


def memberships(user):
    """All workspaces this user belongs to (for the switcher)."""
    if not user or not user.get("id"):
        return []
    ensure_workspace(user)
    c = _db()
    rows = [dict(r) for r in c.execute(
        "SELECT w.id, w.name, m.role FROM workspaces w"
        " JOIN workspace_members m ON m.workspace_id=w.id AND m.user_id=?"
        " ORDER BY m.joined", (user["id"],)).fetchall()]
    c.close()
    return rows


def _require(user, min_role, workspace_id=None):
    """Resolve workspace + enforce role. Returns (ws, role)."""
    ws, role = resolve(user, workspace_id)
    if _RANK.get(role, -1) < _RANK[min_role]:
        raise PermissionError(
            f"This needs the {min_role} role; you are {role} in this workspace.")
    return ws, role


def _member_rows(c, ws_id):
    rows = c.execute(
        "SELECT m.user_id, m.role, m.joined, u.email, u.first_name,"
        " u.last_name FROM workspace_members m"
        " LEFT JOIN workos_users u ON u.id=m.user_id"
        " WHERE m.workspace_id=? ORDER BY m.joined", (ws_id,)).fetchall()
    out = []
    for r in rows:
        name = " ".join(x for x in (r["first_name"], r["last_name"]) if x).strip()
        out.append({"user_id": r["user_id"], "role": r["role"],
                    "email": r["email"] or "", "name": name or r["email"] or r["user_id"],
                    "joined": r["joined"]})
    return out


def payload(user, workspace_id=None):
    ws, role = _require(user, "viewer", workspace_id)
    c = _db()
    # workos_users may not exist until first sign-in creates it.
    c.execute("CREATE TABLE IF NOT EXISTS workos_users("
              "id TEXT PRIMARY KEY, email TEXT, first_name TEXT,"
              " last_name TEXT, profile_picture_url TEXT,"
              " refresh_token TEXT, updated REAL)")
    members = _member_rows(c, ws["id"])
    invites = [dict(r) for r in c.execute(
        "SELECT email, role, created FROM workspace_invites"
        " WHERE workspace_id=? ORDER BY created", (ws["id"],)).fetchall()] \
        if _RANK[role] >= _RANK["admin"] else []
    watchlist = [dict(r) for r in c.execute(
        "SELECT repo, added_by, added FROM workspace_watchlist"
        " WHERE workspace_id=? ORDER BY added", (ws["id"],)).fetchall()]
    approvals = [dict(r) for r in c.execute(
        "SELECT id, kind, detail, requested_by, status, decided_by,"
        " created, decided FROM workspace_approvals WHERE workspace_id=?"
        " ORDER BY id DESC LIMIT 30", (ws["id"],)).fetchall()]
    audit = [dict(r) for r in c.execute(
        "SELECT user_id, action, detail, ts FROM workspace_audit"
        " WHERE workspace_id=? ORDER BY id DESC LIMIT 30",
        (ws["id"],)).fetchall()]
    # All workspaces this user belongs to (for a switcher later).
    mine = [dict(r) for r in c.execute(
        "SELECT w.id, w.name, m.role FROM workspaces w"
        " JOIN workspace_members m ON m.workspace_id=w.id AND m.user_id=?"
        " ORDER BY m.joined", (user["id"],)).fetchall()]
    c.close()
    return {"workspace": ws, "workspace_id": ws["id"], "role": role,
            "members": members,
            "hackathons": core.workspace_hackathon_rows(ws["id"]),
            "memories": memory.recall(ws["id"], 20),
            "invites": invites, "watchlist": watchlist,
            "approvals": approvals, "audit": audit, "workspaces": mine}


def rename(user, name, workspace_id=None):
    ws, _ = _require(user, "owner", workspace_id)
    name = str(name or "").strip()[:80]
    if not name:
        raise ValueError("Workspace name cannot be empty.")
    c = _db()
    c.execute("UPDATE workspaces SET name=? WHERE id=?", (name, ws["id"]))
    _audit(c, ws["id"], user["id"], "workspace.renamed", name)
    c.commit(); c.close()
    return payload(user, ws["id"])


def invite(user, email, role="member", workspace_id=None):
    ws, my_role = _require(user, "admin", workspace_id)
    email = str(email or "").strip().lower()
    if not _EMAIL.match(email):
        raise ValueError("Invite needs a valid email address.")
    if role not in ROLES or role == "owner":
        raise ValueError("Invite role must be viewer, member or admin.")
    if _RANK[role] > _RANK[my_role]:
        raise PermissionError("You cannot invite above your own role.")
    if email == (user.get("email") or "").lower():
        raise ValueError("That is your own email; you are already in.")
    c = _db()
    c.execute("CREATE TABLE IF NOT EXISTS workos_users("
              "id TEXT PRIMARY KEY, email TEXT, first_name TEXT,"
              " last_name TEXT, profile_picture_url TEXT,"
              " refresh_token TEXT, updated REAL)")
    existing = c.execute(
        "SELECT m.user_id FROM workspace_members m"
        " JOIN workos_users u ON u.id=m.user_id"
        " WHERE m.workspace_id=? AND lower(u.email)=?",
        (ws["id"], email)).fetchone()
    if existing:
        c.close()
        raise ValueError("That person is already a member.")
    c.execute("INSERT OR REPLACE INTO workspace_invites VALUES(?,?,?,?,?)",
              (ws["id"], email, role, user["id"], time.time()))
    _audit(c, ws["id"], user["id"], "member.invited", f"{email} as {role}")
    c.commit(); c.close()
    return payload(user, ws["id"])


def set_role(user, user_id, role, workspace_id=None):
    ws, my_role = _require(user, "admin", workspace_id)
    if role not in ROLES or role == "owner":
        raise ValueError("Role must be viewer, member or admin.")
    if _RANK[role] > _RANK[my_role]:
        raise PermissionError("You cannot grant above your own role.")
    c = _db()
    target = c.execute("SELECT role FROM workspace_members"
                       " WHERE workspace_id=? AND user_id=?",
                       (ws["id"], user_id)).fetchone()
    if not target:
        c.close(); raise ValueError("That user is not a member.")
    if target["role"] == "owner":
        c.close(); raise PermissionError("The workspace owner cannot be demoted.")
    c.execute("UPDATE workspace_members SET role=? WHERE workspace_id=?"
              " AND user_id=?", (role, ws["id"], user_id))
    _audit(c, ws["id"], user["id"], "member.role", f"{user_id} -> {role}")
    c.commit(); c.close()
    return payload(user, ws["id"])


def remove_member(user, user_id, workspace_id=None):
    ws, _ = _require(user, "admin", workspace_id)
    c = _db()
    target = c.execute("SELECT role FROM workspace_members"
                       " WHERE workspace_id=? AND user_id=?",
                       (ws["id"], user_id)).fetchone()
    if not target:
        c.close(); raise ValueError("That user is not a member.")
    if target["role"] == "owner":
        c.close(); raise PermissionError("The workspace owner cannot be removed.")
    c.execute("DELETE FROM workspace_members WHERE workspace_id=? AND user_id=?",
              (ws["id"], user_id))
    _audit(c, ws["id"], user["id"], "member.removed", user_id)
    c.commit(); c.close()
    return payload(user, ws["id"])


def _clean_repo(repo):
    repo = str(repo or "").strip()
    if not _REPO.match(repo):
        raise ValueError("Repo must be owner/name.")
    return repo


def watch_add(user, repo, workspace_id=None):
    """Member+ adds directly; viewer request goes to approvals."""
    repo = _clean_repo(repo)
    ws, role = _require(user, "viewer", workspace_id)
    c = _db()
    if _RANK[role] < _RANK["member"]:
        cur = c.execute(
            "INSERT INTO workspace_approvals(workspace_id,kind,detail,"
            "requested_by,status,created) VALUES(?,?,?,?,?,?)",
            (ws["id"], "watch_add", repo, user["id"], "pending", time.time()))
        _audit(c, ws["id"], user["id"], "approval.requested",
               f"watch {repo} (#{cur.lastrowid})")
        c.commit(); c.close()
        out = payload(user, ws["id"])
        out["pending_approval"] = True
        return out
    c.execute("INSERT OR IGNORE INTO workspace_watchlist VALUES(?,?,?,?)",
              (ws["id"], repo, user["id"], time.time()))
    _audit(c, ws["id"], user["id"], "watch.added", repo)
    c.commit(); c.close()
    return payload(user, ws["id"])


def watch_remove(user, repo, workspace_id=None):
    repo = _clean_repo(repo)
    ws, _ = _require(user, "member", workspace_id)
    c = _db()
    c.execute("DELETE FROM workspace_watchlist WHERE workspace_id=? AND repo=?",
              (ws["id"], repo))
    _audit(c, ws["id"], user["id"], "watch.removed", repo)
    c.commit(); c.close()
    return payload(user, ws["id"])


def decide_approval(user, approval_id, approve, workspace_id=None):
    ws, _ = _require(user, "admin", workspace_id)
    try:
        approval_id = int(approval_id)
    except (TypeError, ValueError):
        raise ValueError("Approval id must be a number.")
    c = _db()
    row = c.execute("SELECT * FROM workspace_approvals WHERE id=?"
                    " AND workspace_id=?", (approval_id, ws["id"])).fetchone()
    if not row:
        c.close(); raise ValueError("Approval not found in this workspace.")
    if row["status"] != "pending":
        c.close(); raise ValueError("That approval was already decided.")
    status = "approved" if approve else "rejected"
    c.execute("UPDATE workspace_approvals SET status=?, decided_by=?,"
              " decided=? WHERE id=?",
              (status, user["id"], time.time(), approval_id))
    if approve and row["kind"] == "watch_add":
        c.execute("INSERT OR IGNORE INTO workspace_watchlist VALUES(?,?,?,?)",
                  (ws["id"], row["detail"], row["requested_by"], time.time()))
    _audit(c, ws["id"], user["id"], f"approval.{status}",
           f"{row['kind']} {row['detail']} (#{approval_id})")
    c.commit(); c.close()
    return payload(user, ws["id"])


def act(user, body):
    """Single POST entry: {action, ...}. Raises ValueError/PermissionError."""
    if not isinstance(body, dict):
        raise ValueError("JSON body must be an object.")
    action = str(body.get("action") or "")
    ws_id = body.get("workspace_id") or None
    if action == "rename":
        return rename(user, body.get("name"), ws_id)
    if action == "invite":
        return invite(user, body.get("email"), body.get("role") or "member", ws_id)
    if action == "set_role":
        return set_role(user, body.get("user_id"), body.get("role"), ws_id)
    if action == "remove_member":
        return remove_member(user, body.get("user_id"), ws_id)
    if action == "watch_add":
        return watch_add(user, body.get("repo"), ws_id)
    if action == "watch_remove":
        return watch_remove(user, body.get("repo"), ws_id)
    if action == "hackathon_save":
        ws, _ = _require(user, "member", ws_id)
        core.save_workspace_hackathon(ws["id"], body)
        return payload(user, ws["id"])
    if action == "approve":
        return decide_approval(user, body.get("id"), True, ws_id)
    if action == "reject":
        return decide_approval(user, body.get("id"), False, ws_id)
    if action == "forget_memory":
        ws, _ = _require(user, "admin", ws_id)
        memory.forget(ws["id"], body.get("key") or "all")
        return payload(user, ws["id"])
    raise ValueError(f"Unknown workspace action: {action or '(empty)'}")
