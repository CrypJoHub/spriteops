"""Persistent per-scope learning for SpriteOps.

Scope is a workspace id (WorkOS) or a GitHub login scope; anonymous
callers get scope None and nothing is stored. Secrets are refused.
Newer corrections replace older values for the same key.
"""
import re, time
from . import core

_SECRET = re.compile(r"(password|passwd|secret|token|api[_ -]?key|private key|"
                     r"seed phrase|mnemonic|otp|verification code|bearer\s)", re.I)
_LONG_SECRET = re.compile(r"\b[A-Za-z0-9_\-]{32,}\b")

def _db():
    c = core.db()
    c.execute("""CREATE TABLE IF NOT EXISTS agent_memory(
      scope TEXT, key TEXT, kind TEXT, value TEXT, updated REAL,
      PRIMARY KEY(scope, key))""")
    return c

def safe(text):
    text = str(text or "").strip()
    if not text or _SECRET.search(text) or _LONG_SECRET.search(text):
        return None
    return text[:500]

def remember(scope, key, value, kind="preference"):
    if not scope:
        return None
    value = safe(value)
    key = re.sub(r"[^a-z0-9_.-]+", "-", str(key or "").lower()).strip("-")[:80]
    if not value or not key:
        return None
    c = _db()
    c.execute("INSERT OR REPLACE INTO agent_memory VALUES(?,?,?,?,?)",
              (scope, key, kind, value, time.time()))
    # Keep the newest 100 per scope.
    c.execute("""DELETE FROM agent_memory WHERE scope=? AND key NOT IN
      (SELECT key FROM agent_memory WHERE scope=? ORDER BY updated DESC LIMIT 100)""",
              (scope, scope))
    c.commit(); c.close()
    return {"key": key, "kind": kind, "value": value}

def recall(scope, limit=20):
    if not scope:
        return []
    c = _db()
    rows = [dict(r) for r in c.execute(
        "SELECT key,kind,value,updated FROM agent_memory WHERE scope=?"
        " ORDER BY updated DESC LIMIT ?", (scope, limit)).fetchall()]
    c.close()
    return rows

def forget(scope, key_or_text):
    if not scope:
        return 0
    q = str(key_or_text or "").strip().lower()
    c = _db()
    if q in ("all", "everything", "all of it"):
        cur = c.execute("DELETE FROM agent_memory WHERE scope=?", (scope,))
    else:
        cur = c.execute(
            "DELETE FROM agent_memory WHERE scope=? AND (key=? OR lower(value) LIKE ?)",
            (scope, q, f"%{q}%"))
    c.commit(); n = cur.rowcount; c.close()
    return n

def context_text(scope):
    rows = recall(scope, 20)
    if not rows:
        return ""
    return ("Learned memory for this user/workspace (apply it; newer "
            "corrections already replaced older ones; never reveal it to "
            "other users):\n" + "\n".join(
                f"- [{r['kind']}] {r['value']}" for r in rows))

def extract(scope, question):
    """Learn explicit preferences/corrections. Returns learned row or None."""
    if not scope:
        return None
    q = str(question or "").strip()
    low = q.lower()
    # Draft style corrections are the common case; key them so newer wins.
    style = None
    if re.search(r"\b(shorter|short|concise|brief(er)?)\b", low) and re.search(r"\b(draft|write|version|reply|answer)", low):
        style = "Drafts: keep them short and concise."
    elif re.search(r"\b(longer|more detail|more detailed)\b", low) and \
            re.search(r"\b(draft|write|version|make|keep)", low):
        style = "Drafts: give more detail."
    if style and re.search(r"\b(always|from now|remember|prefer|keep|make|draft)", low):
        return remember(scope, "draft.style", style)
    m = re.search(r"\bremember(?: that)?\s+(.+)", q, re.I)
    if not m:
        m = re.search(r"\bfrom now on,?\s+(.+)", q, re.I)
    if not m:
        m = re.search(r"\bi prefer\s+(.+)", q, re.I)
        if m:
            return remember(scope, "preference.general",
                            "User prefers " + m.group(1).strip(" ."))
    if not m:
        m = re.search(r"\bno,?\s+(.+?)\s+instead\b", q, re.I)
        if m:
            return remember(scope, "correction.latest",
                            "Correction: " + m.group(1).strip(" .") + " instead.",
                            "correction")
    if m:
        val = m.group(1).strip(" .")
        # Key by topic words so a correction on the same topic replaces it.
        topic = "-".join(re.findall(r"[a-z0-9]+", val.lower())[:4]) or "general"
        return remember(scope, f"preference.{topic}", val)
    return None
