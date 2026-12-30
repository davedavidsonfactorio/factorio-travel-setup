#!/bin/sh
# Fast-path wrapper for helper-hint.py (~0.6 ms pure dash builtin when command doesn't mention hinted tools; fail-open).
IFS= read -r input || [ -n "$input" ] || exit 0
while IFS= read -r _ln || [ -n "$_ln" ]; do
  input="$input
$_ln"
done
case "$input" in
  *worktree*add*|*worktree*rm*|*'wt rm'*|*'wt\trm'*|*'wt '*rm*|*factorio*--*|*blender*-b*|*'cargo '*test*|*'cargo\t'*test*|*'cargo '*clippy*|*'cargo\t'*clippy*|*'\u'*) ;;
  *) exit 0 ;;
esac
here=$(dirname "$0")
py=$(command -v python3 2>/dev/null || true)
[ -n "$py" ] || exit 0
printf '%s\n' "$input" | "$py" -I "$here/helper-hint.py" || exit 0
