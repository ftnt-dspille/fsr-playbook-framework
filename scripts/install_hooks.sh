#!/usr/bin/env bash
# `make hooks`: install scripts/hooks/pre-push as this repo's pre-push hook.
# Writes into the repo's hooks dir (shared by all worktrees). It does not set
# core.hooksPath, which would shadow a global hook setup. An existing pre-push
# that is not ours is kept as pre-push.previous and still runs after make ci.
set -euo pipefail
cd "$(dirname "$0")/.."
hooks="$(git rev-parse --git-path hooks)"
mkdir -p "$hooks"
dst="$hooks/pre-push"
if [ -e "$dst" ] && ! grep -q "Installed by" "$dst" 2>/dev/null; then
  [ -e "$hooks/pre-push.previous" ] && { echo "refusing: $hooks/pre-push.previous exists; move it aside first" >&2; exit 1; }
  mv "$dst" "$hooks/pre-push.previous"
  echo "kept the existing pre-push as pre-push.previous (it still runs after make ci)"
fi
install -m 755 scripts/hooks/pre-push "$dst"
echo "installed $dst (runs make ci before every push; --no-verify skips it)"
