#!/usr/bin/env bash
# `make hooks`: install scripts/hooks/pre-push as this repo's pre-push hook.
# Writes into the repo's git-common-dir hooks (shared by all worktrees), never the
# global core.hooksPath dir: with a global hooksPath, `git rev-parse --git-path hooks`
# resolves to the global dir. It does not set core.hooksPath, which would shadow a
# global hook setup. An existing pre-push that is not ours is kept as pre-push.previous
# and still runs after make ci.
set -euo pipefail
cd "$(dirname "$0")/.."
hooks="$(git rev-parse --path-format=absolute --git-common-dir)/hooks"
global_hooks="$(git config --global --get core.hooksPath || true)"
case "$global_hooks" in "~"*) global_hooks="$HOME${global_hooks#\~}" ;; esac
if [ -n "$global_hooks" ]; then
  same=0
  if [ "$hooks" = "$global_hooks" ]; then same=1
  elif [ -d "$hooks" ] && [ -d "$global_hooks" ] && [ "$(cd "$hooks" && pwd -P)" = "$(cd "$global_hooks" && pwd -P)" ]; then same=1
  fi
  if [ "$same" = 1 ]; then
    echo "refusing: $hooks is the global core.hooksPath ($global_hooks); this target never writes there" >&2
    exit 1
  fi
fi
mkdir -p "$hooks"
dst="$hooks/pre-push"
if [ -e "$dst" ] && ! grep -q "Installed by" "$dst" 2>/dev/null; then
  [ -e "$hooks/pre-push.previous" ] && { echo "refusing: $hooks/pre-push.previous exists; move it aside first" >&2; exit 1; }
  mv "$dst" "$hooks/pre-push.previous"
  echo "kept the existing pre-push as pre-push.previous (it still runs after make ci)"
fi
install -m 755 scripts/hooks/pre-push "$dst"
echo "installed $dst (runs make ci before every push; --no-verify skips it)"
