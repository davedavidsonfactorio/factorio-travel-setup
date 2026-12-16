#!/bin/sh
# Fast-path wrapper for helper-hint.py (< 2 ms when command doesn't mention worktree/factorio/blender; fail-open).
input=$(cat)
case "$input" in
  *worktree*|*factorio*|*blender*|*'\u'*) ;;
  *) exit 0 ;;
esac
here=$(dirname "$0")
py=$(command -v python3 2>/dev/null || true)
[ -n "$py" ] || exit 0
printf '%s' "$input" | "$py" -I "$here/helper-hint.py" || exit 0
