#!/bin/sh
# SpriteOps clean coding harness entrypoint (inside ephemeral sandbox).
# Delegates to coding_harness.py installed beside this script on the
# harness Sprite (/usr/local/bin/spriteops-coding-harness.py), or in
# the repo checkout for local tests. Free brain generates a bounded
# patch, applied + tested inside the sandbox; diff returns for merge
# review. No secrets, no local sessions, no push, no merge.
set -eu
verb="${1:-run}"
for py in /usr/local/bin/spriteops-coding-harness.py \
          "$(dirname "$0")/coding_harness.py"; do
  if [ -f "$py" ]; then
    exec python3 "$py" "$verb"
  fi
done
echo "coding harness blocked: coding_harness.py not installed on harness template" >&2
exit 3
