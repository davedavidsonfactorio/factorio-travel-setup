#!/bin/sh
# Fast-path wrapper for review-gate.py (~0.6 ms pure dash builtin for non-gh commands; fail-closed on gh pr/issue create).
IFS= read -r input || [ -n "$input" ] || exit 0
while IFS= read -r _ln || [ -n "$_ln" ]; do
  input="$input
$_ln"
done
case "$input" in
  *Bash*|*run_command*|*shell*|*'\u'*) ;;
  *) exit 0 ;;
esac
case "$input" in
  *gh*c*r*e*a*t*e*|*gh*'$'*|*'$'*gh*|*g[\'\"\\]h*|*g[\'\"\\][\'\"\\]h*|*g[\'\"\\][\'\"\\][\'\"\\]h*|*g[\'\"\\][\'\"\\][\'\"\\][\'\"\\]h*|*'\u'*) ;;
  *) exit 0 ;;
esac
here=$(dirname "$0")
py=$(command -v python3 2>/dev/null || true)
if [ -n "$py" ]; then
  printf '%s\n' "$input" | "$py" -I "$here/review-gate.py"
  rc=$?
  if [ "$rc" -eq 0 ] || [ "$rc" -eq 2 ]; then
    exit "$rc"
  fi
fi
if printf '%s\n' "$input" | grep -Eq "(^|[^A-Za-z0-9_])g['\"\\\\]*h(['\"\\\\]|[^A-Za-z0-9_]).*(p['\"\\\\]*r|i['\"\\\\]*s['\"\\\\]*s['\"\\\\]*u['\"\\\\]*e).*c['\"\\\\]*r['\"\\\\]*e['\"\\\\]*a['\"\\\\]*t['\"\\\\]*e|(^|[^A-Za-z0-9_])g['\"\\\\]*h[^A-Za-z0-9_].*\\$|\\$.*g['\"\\\\]*h|\\\\u"; then
  msg="Review gate: review-gate.py could not run (python3 unavailable or crashed), refusing gh pr/issue create."
  if [ "${WB_HOOK_ADAPTER:-}" = "antigravity" ]; then
    # Antigravity ignores a non-zero exit (fails open): a deny must be JSON on stdout with exit 0.
    printf '{"decision":"deny","reason":"%s"}\n' "$msg"
    exit 0
  fi
  echo "$msg" >&2
  exit 2
fi
exit 0
