#!/bin/sh
# Install only on explicit request. Never replace another repository's hook policy.
set -eu
cd "$(git rev-parse --show-toplevel)"
configured="$(git config --get core.hooksPath || true)"
if [ "$configured" = .githooks ]; then
  echo "StarDive hooks are already installed."
  exit 0
fi
if [ -n "$configured" ]; then
  echo 'Keep the existing core.hooksPath. Chain .githooks/pre-commit and .githooks/pre-push in that hook manager.' >&2
  exit 1
fi
old="$(git rev-parse --git-path hooks)"
for path in "$old"/*; do
  case "$path" in *.sample) continue ;; esac
  if [ -f "$path" ] && [ -x "$path" ]; then
    echo 'Found an executable Git hook. Chain both benchmark hooks in the existing manager.' >&2
    exit 1
  fi
done
if [ "$(git rev-parse --git-dir)" != "$(git rev-parse --git-common-dir)" ] && [ "$(git config --bool --get extensions.worktreeConfig || true)" != true ]; then
  echo 'This worktree shares Git settings. Enable worktreeConfig first or use git -c core.hooksPath=.githooks for each operation.' >&2
  exit 1
fi
git config --worktree core.hooksPath .githooks
echo 'Installed pre-commit and pre-push benchmark gates. Undo with git config --worktree --unset core.hooksPath.'
