#!/usr/bin/env bash
# Apply local patches to aw-watcher-git (thatmike1 fork).
# Idempotent: patch --forward skips already-applied hunks.
# Usage: apply-patches.sh [--verify]
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$HOME/.local/share/pipx/venvs/aw-watcher-git"
MOD="$(find "$VENV/lib" -maxdepth 1 -type d -name 'python*' | head -1)/site-packages/aw_watcher_git"

[[ -d "$MOD" ]] || { echo "aw_watcher_git not found at $MOD" >&2; exit 1; }

for patch in "$SCRIPT_DIR"/aw-watcher-git-*.patch; do
    name=$(basename "$patch" .patch)
    if patch --dry-run -R -s -p1 -d "$MOD" < "$patch" &>/dev/null; then
        echo "[=] $name: already applied"
    elif [[ "${1:-}" == "--verify" ]]; then
        echo "[!] $name: NOT applied"
    else
        patch -p1 -d "$MOD" < "$patch" && echo "[+] $name: applied"
    fi
done

if [[ "${1:-}" != "--verify" ]]; then
    rm -rf "$MOD/__pycache__"
fi
