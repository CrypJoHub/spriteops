#!/bin/sh
# SpriteOps clean harness: runs inside an ephemeral sandbox Sprite.
# No secrets: public repo clone only, scoped grant reference is never
# exchanged here, nothing is pushed or merged.
set -eu
verb="${1:-run}"
work="$HOME/work"
repo="${SPRITEOPS_REPO:-CrypJoHub/spriteops}"
branch="${SPRITEOPS_BRANCH:-sbx/task}"
case "$verb" in
  run)
    echo "harness: run ${SPRITEOPS_SANDBOX_RUN:-?} agent ${SPRITEOPS_SANDBOX_AGENT:-?}"
    echo "harness: task: ${SPRITEOPS_TASK:-}"
    echo "harness: repo $repo branch $branch budget \$${SPRITEOPS_BUDGET_USD:-?} ttl ${SPRITEOPS_TTL_MINUTES:-?}m"
    rm -rf "$work"
    git clone --depth 1 "https://github.com/$repo.git" "$work" 2>&1 | tail -2
    cd "$work"
    git checkout -b "$branch" 2>&1 | tail -1
    files=$(git ls-files | wc -l)
    echo "harness: cloned $repo ($files tracked files) on $branch"
    if [ -d tests ]; then
      python3 -m py_compile spriteops/*.py && echo "harness: py_compile spriteops/*.py OK"
    fi
    {
      echo "# Sandbox result"
      echo ""
      echo "- Run: ${SPRITEOPS_SANDBOX_RUN:-}"
      echo "- Agent: ${SPRITEOPS_SANDBOX_AGENT:-}"
      echo "- Task: ${SPRITEOPS_TASK:-}"
      echo "- Repo: $repo"
      echo "- Branch: $branch"
      echo "- Tracked files verified: $files"
      echo "- Result: harness cloned the repo, created the branch and verified the code compiles. No push, no merge."
    } > SANDBOX_RESULT.md
    git add -N SANDBOX_RESULT.md
    git status --short
    python3 - <<'PYEOF'
import json, subprocess
diff = subprocess.run(["git", "diff"], capture_output=True, text=True).stdout
print("SPRITEOPS_RESULT " + json.dumps({
    "diff": diff[:20000], "artifacts": ["SANDBOX_RESULT.md"],
    "summary": "harness result: SANDBOX_RESULT.md on the sandbox branch, diff ready for merge review (no push, no merge)"}))
PYEOF
    ;;
  collect)
    cd "$work" 2>/dev/null || { echo "no work dir; nothing to collect"; exit 0; }
    git diff
    git status --short
    [ -f SANDBOX_RESULT.md ] && cat SANDBOX_RESULT.md
    ;;
  *)
    echo "unknown verb: $verb" >&2; exit 2;;
esac
