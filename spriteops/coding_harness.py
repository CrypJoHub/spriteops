#!/usr/bin/env python3
"""SpriteOps coding harness: runs inside an ephemeral sandbox Sprite.

Flow: clone a public (or user-authorized, already-accessible) repo ->
bounded, secret-filtered repo context -> free brain (Pollinations ->
LLM7, keyless, rate-limited) returns a strict JSON patch -> validate
paths/sizes/secrets -> apply inside the sandbox -> allowlisted
compile/tests -> real git diff + artifacts streamed to the parent for
merge review. Never auto-merges, never pushes, never copies local
sessions/cookies/tokens. Brain failure is an honest blocked state,
never a fake patch. Deterministic verify-only mode is labelled as such.
"""
import json, os, re, secrets, shutil, subprocess, sys, urllib.error, urllib.request
from pathlib import Path, PurePosixPath

HOME = Path(os.environ.get("HOME") or "/home/sprite")
WORK = HOME / "work"
RESULT = HOME / "SANDBOX_RESULT.md"
MAX_FILES = 5
MAX_FILE_BYTES = 20000
MAX_PATCH_BYTES = 50000
MAX_CONTEXT_FILES = 4
MAX_CONTEXT_CHARS = 6000
TEXT_EXT = {".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".html", ".css",
            ".md", ".txt", ".json", ".toml", ".yaml", ".yml", ".sh",
            ".cfg", ".ini", ".gitignore", ""}
SECRET_NAME = re.compile(
    r"(^|/)(\.env($|\.)|credentials?($|\.)|.*secret.*|id_rsa.*|"
    r".*\.(pem|key|p12|pfx))$", re.I)
SECRET_VALUE = re.compile(
    r"\bfm2_[A-Za-z0-9_\-]{8,}|\bBearer\s+[A-Za-z0-9_\-\.]{12,}"
    r"|\b(?:sk|ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_\-]{8,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----")
PROVIDERS = [
    ("pollinations", "https://text.pollinations.ai/openai", "openai"),
    ("llm7", "https://api.llm7.io/v1/chat/completions", "default"),
]


def log(msg):
    print(str(msg)[:1000], flush=True)


def clean_env():
    return {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(HOME), "LANG": "C.UTF-8", "GIT_TERMINAL_PROMPT": "0"}


def run_cmd(argv, cwd=None, timeout=120):
    """Allowlisted commands only; no shell, scrubbed env, hard timeout."""
    allowed = {("git",), ("python3", "-m", "py_compile"),
               ("python3", "-m", "unittest")}
    if not any(tuple(argv[:len(a)]) == a for a in allowed):
        raise ValueError(f"command not allowlisted: {argv[:3]}")
    try:
        p = subprocess.run(argv, cwd=cwd, env=clean_env(), timeout=timeout,
                           capture_output=True, text=True)
        return p.returncode, (p.stdout + p.stderr)[-8000:]
    except subprocess.TimeoutExpired as e:
        out = ((e.stdout or b"").decode("utf-8", "replace")
               if isinstance(e.stdout, bytes) else (e.stdout or ""))
        return 124, out[-8000:] + f"\ncommand timed out after {timeout}s"


def tracked_files():
    code, out = run_cmd(["git", "ls-files"], cwd=WORK, timeout=30)
    return [x for x in out.splitlines() if x.strip()] if code == 0 else []


def safe_context_file(rel):
    if SECRET_NAME.search(rel):
        return False
    p = WORK / rel
    if p.is_symlink() or not p.is_file():
        return False
    if PurePosixPath(rel).suffix.lower() not in TEXT_EXT:
        return False
    try:
        if p.stat().st_size > 60000:
            return False
        text = p.read_text("utf-8")
    except Exception:
        return False
    return "\x00" not in text and not SECRET_VALUE.search(text)


def repo_context(task, files):
    words = {w for w in re.findall(r"[a-z0-9_]{3,}", task.lower())}

    def score(rel):
        low = rel.lower()
        s = sum(3 for w in words if w in low)
        if low in ("readme.md", "demo.md"):
            s += 6
        if low.startswith("docs/"):
            s += 3
        if low.startswith("tests/"):
            s -= 2
        return -s, rel

    chosen, total = [], 0
    for rel in sorted([f for f in files if safe_context_file(f)], key=score):
        if len(chosen) >= MAX_CONTEXT_FILES or total >= MAX_CONTEXT_CHARS:
            break
        text = (WORK / rel).read_text("utf-8")[:2500]
        text = text[:max(0, MAX_CONTEXT_CHARS - total)]
        if not text:
            break
        chosen.append((rel, text))
        total += len(text)
    tree = "\n".join(files[:100])
    body = "\n\n".join(f"--- FILE {rel} ---\n{text}" for rel, text in chosen)
    return tree, body, [r for r, _ in chosen]


def validate_patch(data, tracked):
    """Return [(path, content)] or raise ValueError with the reason."""
    if not isinstance(data, dict):
        raise ValueError("brain reply is not a JSON object")
    files = data.get("files")
    if not isinstance(files, list) or not files:
        raise ValueError("brain reply has no files list")
    if len(files) > MAX_FILES:
        raise ValueError(f"patch touches {len(files)} files, cap is {MAX_FILES}")
    out, total, seen = [], 0, set()
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("patch file entry is not an object")
        rel = str(item.get("path") or "").strip()
        content = item.get("content")
        if not isinstance(content, str):
            raise ValueError(f"{rel or '?'}: content must be a string")
        pure = PurePosixPath(rel)
        if (not rel or pure.is_absolute() or ".." in pure.parts
                or rel.startswith(".git/") or "\\" in rel):
            raise ValueError(f"unsafe patch path: {rel!r}")
        if rel in seen:
            raise ValueError(f"duplicate patch path: {rel}")
        seen.add(rel)
        if SECRET_NAME.search(rel):
            raise ValueError(f"secret-shaped path refused: {rel}")
        if pure.suffix.lower() not in TEXT_EXT and rel not in tracked:
            raise ValueError(f"binary/unknown file type refused: {rel}")
        if "\x00" in content:
            raise ValueError(f"{rel}: binary content refused")
        if SECRET_VALUE.search(content):
            raise ValueError(f"{rel}: secret-shaped value refused")
        size = len(content.encode())
        if size > MAX_FILE_BYTES:
            raise ValueError(f"{rel}: {size} bytes exceeds {MAX_FILE_BYTES} cap")
        total += size
        if total > MAX_PATCH_BYTES:
            raise ValueError(f"patch exceeds {MAX_PATCH_BYTES} byte cap")
        target = WORK / rel
        # No symlink anywhere on the path inside the repo.
        cur = WORK
        for part in pure.parts:
            cur = cur / part
            if cur.is_symlink():
                raise ValueError(f"{rel}: symlink path refused")
        out.append((rel, content))
    return out


def parse_brain_json(text):
    text = str(text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text, strict=False)
    except Exception:
        pass
    start = text.find("{")
    if start < 0:
        raise ValueError("brain reply is not JSON")
    body = text[start:]
    # Free-brain replies regularly arrive truncated a few chars short
    # (missing closing quote/brackets, e.g. "...char 378" parse
    # errors on a 380-char reply). Try the intact slice, then
    # bracket-repaired variants, before giving up.
    candidates = [body]
    end = body.rfind("}")
    if end > 0:
        candidates.append(body[:end + 1])
    trimmed = body.rstrip().rstrip(",")
    for suffix in ('"}]}', '"]}', "]}", "}", '"}', '"]'):
        candidates.append(trimmed + suffix)
    for cand in candidates:
        try:
            return json.loads(cand, strict=False)
        except Exception:
            continue
    raise ValueError("brain reply is not JSON")


def parse_patch_text(text):
    """Delimited patch format (LLM-friendly) with JSON fallback."""
    text = str(text or "")
    if "<<<CONTENT" not in text:
        try:
            return parse_brain_json(text)
        except Exception:
            # Salvage malformed JSON-ish replies: extract path/content
            # pairs even with unescaped quotes/newlines in content.
            files = []
            for fm in re.finditer(
                    r'"path"\s*:\s*"([^"]+)"\s*,\s*"content"\s*:\s*"(.*?)(?:"\s*}\s*(?:,|\])|"\s*$|$)',
                    text, re.S):
                content = fm.group(2).replace("\\n", "\n") \
                    .replace('\\"', '"')
                files.append({"path": fm.group(1), "content": content})
            if not files:
                raise
            sm = re.search(r'"summary"\s*:\s*"([^"]*)"', text)
            return {"summary": sm.group(1)[:300] if sm else "",
                    "files": files}
    summary = ""
    m = re.search(r"^SUMMARY:\s*(.+)$", text, re.M)
    if m:
        summary = m.group(1).strip()[:300]
    files = []
    for fm in re.finditer(
            r"^FILE:\s*(\S+)\s*\n<<<CONTENT\n(.*?)\nCONTENT>>>",
            text, re.M | re.S):
        files.append({"path": fm.group(1).strip(),
                      "content": fm.group(2) + "\n"})
    if not files:
        raise ValueError("brain reply has no FILE/CONTENT blocks")
    return {"summary": summary, "files": files}


def brain_patch(task, repo, tree, context, feedback=""):
    prompt = (
        "You are the SpriteOps coding harness inside an ephemeral sandbox. "
        "Make the smallest correct code change for the task. Reply in "
        "EXACTLY this delimited format, no markdown fences, no JSON: "
        "first line 'SUMMARY: one line', then for each file a line "
        "'FILE: relative/path', a line '<<<CONTENT', the FULL new file "
        "content verbatim, and a line 'CONTENT>>>'. "
        f"At most {MAX_FILES} files, each full content under "
        f"{MAX_FILE_BYTES} bytes. Only text files. Never include secrets, "
        "tokens, cookies or session data. Do not invent APIs; use the repo "
        "context. If the task needs a new small file, create it.\n\n"
        f"Repo: {repo}\nTask: {task}\nRequest: {secrets.token_hex(6)}\n"
        + (f"Previous attempt was rejected: {feedback}\n" if feedback else "")
        + f"\nTracked files:\n{tree}\n\nRepo context:\n{context}")
    errors = []
    for name, url, model in PROVIDERS:
      for attempt in (1, 2):
        payload = {"model": model, "temperature": 0.4, "max_tokens": 1500, "seed": secrets.randbelow(1000000),
                   "messages": [{"role": "user", "content": prompt + (
                       "\nYour previous reply could not be parsed. Reply "
                       "ONLY in the SUMMARY/FILE/<<<CONTENT format above."
                       if attempt == 2 else "")}]}
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode(), method="POST",
            headers={"Content-Type": "application/json",
                     "User-Agent": "SpriteOps-Coding-Harness"})
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                d = json.load(r)
            msg = ((d.get("choices") or [{}])[0].get("message") or {})
            content = msg.get("content") or ""
            if isinstance(content, list):
                content = "".join(str(x.get("text") or "") for x in content
                                  if isinstance(x, dict))
            if not str(content).strip():
                raise ValueError("empty brain reply")
            log(f"coding brain: {name} replied ({len(content)} chars)")
            return name, parse_patch_text(content)
        except urllib.error.HTTPError as e:
            errors.append(f"{name}: HTTP {e.code} (free-tier rate limit)"
                          if e.code in (402, 429) else f"{name}: HTTP {e.code}")
            log(f"coding brain: {errors[-1]}")
            break  # rate-limited: retrying same provider only burns quota
        except Exception as e:
            errors.append(f"{name}: {str(e)[:160]}")
            log(f"coding brain: {errors[-1]}")
            # parse/empty failure: one retry with format reminder
    raise RuntimeError("free coding brain unavailable/rate-limited: "
                       + "; ".join(errors))


def verify():
    """Allowlisted compile/tests. Returns (passed, lines)."""
    lines, passed = [], True
    py = sorted(str(p.relative_to(WORK)) for p in (WORK / "spriteops").glob("*.py")) \
        if (WORK / "spriteops").is_dir() else []
    if py:
        code, out = run_cmd(["python3", "-m", "py_compile", *py],
                            cwd=WORK, timeout=60)
        lines.append(f"py_compile spriteops/*.py exit {code}")
        if out.strip():
            lines.append(out.strip()[-1000:])
        passed = passed and code == 0
    if (WORK / "tests").is_dir():
        code, out = run_cmd(["python3", "-m", "unittest", "discover", "tests"],
                            cwd=WORK, timeout=180)
        tail = [x for x in out.splitlines() if x.strip()][-6:]
        lines.append(f"unittest discover tests exit {code}: "
                     + " | ".join(tail))
        passed = passed and code == 0
    if not lines:
        lines.append("no allowlisted test command for this repo layout")
    return passed, lines


def emit_result(summary, artifacts, extra=None):
    code, diff = run_cmd(["git", "diff"], cwd=WORK, timeout=30)
    payload = {"diff": diff[:30000], "artifacts": artifacts,
               "summary": summary}
    if extra:
        payload.update(extra)
    # NOT log(): log truncates to 1000 chars, which cut the JSON
    # mid-diff and the parent silently stored an empty diff.
    print("SPRITEOPS_RESULT " + json.dumps(payload), flush=True)


def write_result(lines):
    RESULT.write_text("# Sandbox result\n\n" + "\n".join(lines) + "\n")


def do_run():
    repo = os.environ.get("SPRITEOPS_REPO", "CrypJoHub/spriteops")
    branch = os.environ.get("SPRITEOPS_BRANCH", "sbx/task")
    task = os.environ.get("SPRITEOPS_TASK", "")
    if not re.match(r"^[\w.-]+/[\w.-]+$", repo):
        log("coding harness blocked: repo must be owner/name")
        return 3
    log(f"coding harness: run {os.environ.get('SPRITEOPS_SANDBOX_RUN', '?')} "
        f"agent {os.environ.get('SPRITEOPS_SANDBOX_AGENT', '?')}")
    log(f"coding harness: task: {task}")
    log(f"coding harness: repo {repo} branch {branch} "
        f"budget ${os.environ.get('SPRITEOPS_BUDGET_USD', '?')} "
        f"ttl {os.environ.get('SPRITEOPS_TTL_MINUTES', '?')}m")
    shutil.rmtree(WORK, ignore_errors=True)
    code, out = run_cmd(
        ["git", "clone", "--depth", "1", f"https://github.com/{repo}.git",
         str(WORK)], timeout=180)
    if code != 0:
        log("coding harness blocked: clone failed (public or "
            "user-authorized accessible repo only; no token/session is "
            f"copied in): {out.strip()[-300:]}")
        return 3
    run_cmd(["git", "checkout", "-b", branch], cwd=WORK, timeout=30)
    files = tracked_files()
    log(f"coding harness: cloned {repo} ({len(files)} tracked files) on {branch}")

    if os.environ.get("SPRITEOPS_CODING", "1") == "0":
        passed, lines = verify()
        for line in lines:
            log("verify-only (deterministic fallback, no coding LLM): " + line)
        write_result([f"- Task: {task}", f"- Repo: {repo}",
                      "- Mode: verify-only deterministic fallback",
                      *[f"- {x}" for x in lines],
                      "- No push, no merge."])
        emit_result("verify-only deterministic fallback (no coding LLM): "
                    + "; ".join(lines), ["SANDBOX_RESULT.md"],
                    {"coding": False, "tests_passed": passed})
        return 0

    tree, context, chosen = repo_context(task, files)
    log(f"coding brain: context {len(chosen)} files "
        f"({', '.join(chosen) or 'tree only'}), {len(context)} chars, "
        "secret/binary files excluded")
    patch, provider, summary = None, "", ""
    feedback = ""
    for attempt in (1, 2):
        try:
            provider, data = brain_patch(task, repo, tree, context, feedback)
            patch = validate_patch(data, set(files))
            summary = str(data.get("summary") or "")[:300]
            break
        except RuntimeError as e:
            log(f"coding brain blocked: {e}. No patch applied; retry later "
                "or connect a coding subscription/API key. Nothing faked.")
            return 3
        except Exception as e:
            feedback = str(e)[:300]
            log(f"coding brain: attempt {attempt} patch rejected: {feedback}")
            if attempt == 2:
                log("coding brain blocked: brain patch failed validation "
                    "twice; no patch applied. Nothing faked.")
                return 3
    for rel, content in patch:
        target = WORK / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        log(f"coding harness: applied {rel} ({len(content.encode())} bytes)")
    run_cmd(["git", "add", "-N", *[r for r, _ in patch]], cwd=WORK, timeout=30)
    code, status = run_cmd(["git", "status", "--short"], cwd=WORK, timeout=30)
    for line in status.splitlines():
        log("git status: " + line)
    passed, lines = verify()
    for line in lines:
        log("verification: " + line)
    write_result([f"- Task: {task}", f"- Repo: {repo} · Branch: {branch}",
                  f"- Coding brain: {provider} (free, keyless)",
                  f"- Summary: {summary}",
                  "- Files: " + ", ".join(r for r, _ in patch),
                  *[f"- {x}" for x in lines],
                  "- Diff ready for merge review. No push, no merge."])
    emit_result(
        f"coding harness ({provider}): {summary or 'patch applied'}; "
        f"{len(patch)} file(s) changed; verification "
        f"{'passed' if passed else 'exit non-zero, see logs'}; "
        "diff ready for merge review (no push, no merge)",
        ["SANDBOX_RESULT.md"] + [r for r, _ in patch],
        {"coding": True, "provider": provider, "tests_passed": passed})
    return 0


def do_collect():
    if not WORK.is_dir():
        log("no work dir; nothing to collect")
        emit_result("collect: no work dir", [])
        return 0
    emit_result("collect: diff recovered from sandbox",
                ["SANDBOX_RESULT.md"] if RESULT.is_file() else [])
    return 0


if __name__ == "__main__":
    verb = sys.argv[1] if len(sys.argv) > 1 else "run"
    try:
        raise SystemExit(do_run() if verb == "run" else
                         do_collect() if verb == "collect" else 2)
    except SystemExit:
        raise
    except Exception as e:
        log(f"coding harness error: {str(e)[:300]}")
        raise SystemExit(1)
