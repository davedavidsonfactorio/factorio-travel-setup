#!/bin/sh
# Fast-path wrapper for wait-guard.py (~0.6 ms pure dash builtin when command has no wait/loop/heavy-build keywords; fail-open).
IFS= read -r input || [ -n "$input" ] || exit 0
while IFS= read -r _ln || [ -n "$_ln" ]; do
  input="$input
$_ln"
done
tab='	'
case "$input" in
  *sleep*|*SLEEP*|*while*|*WHILE*|*until*|*UNTIL*|*watch*|*WATCH*|*tail*|*TAIL*|*inotifywait*|*'(('*|*Monitor*|*monitor*|*'cargo '*|*"cargo${tab}"*|*'cargo\t'*|*'CARGO '*|*blender*-b*|*blender*--background*|*BLENDER*-B*|*BLENDER*--BACKGROUND*|*'\u'*) ;;
  *) exit 0 ;;
esac
here=$(dirname "$0")
py=$(command -v python3 2>/dev/null || true)
[ -n "$py" ] || exit 0
printf '%s\n' "$input" | "$py" -I "$here/wait-guard.py"
rc=$?
[ "$rc" -eq 2 ] && exit 2
exit 0
