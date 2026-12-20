#!/bin/sh
# Fast-path wrapper for wait-guard.py (< 2 ms when command has no wait/loop/heavy-build keywords; fail-open).
input=$(cat)
case "$input" in
  *sleep*|*SLEEP*|*while*|*WHILE*|*until*|*UNTIL*|*watch*|*WATCH*|*tail*|*TAIL*|*inotifywait*|*for*|*FOR*|*Monitor*|*monitor*|*cargo*|*CARGO*|*blender*|*BLENDER*|*'\u'*) ;;
  *) exit 0 ;;
esac
here=$(dirname "$0")
py=$(command -v python3 2>/dev/null || true)
[ -n "$py" ] || exit 0
printf '%s' "$input" | "$py" -I "$here/wait-guard.py"
rc=$?
[ "$rc" -eq 2 ] && exit 2
exit 0
