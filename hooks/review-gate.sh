#!/bin/sh
# Fast-path wrapper for review-gate.py (~0.7 ms pure dash builtin for non-gh commands; fail-closed on gh pr/issue create).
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
  *'\u'*) ;;
  *g*h*)
    # Bound pure-sh quote/continuation stripping to <= 4096 chars so large quote-heavy payloads delegate linearly to Python.
    if [ "${#input}" -le 4096 ]; then
      norm="$input"
      bs='\'
      sq="'"
      dq='"'
      nl='
'
      c1="${bs}${bs}${bs}r${bs}n"
      c2="${bs}${bs}${bs}n"
      c3="${bs}${nl}"
      while :; do
        case "$norm" in
          *"$c1"*) norm="${norm%%"$c1"*}${norm#*"$c1"}" ;;
          *"$c2"*) norm="${norm%%"$c2"*}${norm#*"$c2"}" ;;
          *"$c3"*) norm="${norm%%"$c3"*}${norm#*"$c3"}" ;;
          *) break ;;
        esac
      done
      while :; do
        case "$norm" in
          *"$sq"*) norm="${norm%%"$sq"*}${norm#*"$sq"}" ;;
          *"$dq"*) norm="${norm%%"$dq"*}${norm#*"$dq"}" ;;
          *"$bs"*) norm="${norm%%"$bs"*}${norm#*"$bs"}" ;;
          *) break ;;
        esac
      done
      case "$norm" in
        *gh*create*|*gh*'$'*|*'$'*gh*) ;;
        *) exit 0 ;;
      esac
    else
      case "$input" in
        *c*r*e*a*t*e*|*'$'*|*'\u'*) ;;
        *) exit 0 ;;
      esac
    fi
    ;;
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
if [ "${#input}" -gt 4096 ] && command -v grep >/dev/null 2>&1; then
  printf '%s\n' "$input" | grep -Eq "(^|[^A-Za-z0-9_])g(['\"\\\\]|\\\\n|\\\\r)*h(['\"\\\\]|\\\\n|\\\\r|[^A-Za-z0-9_]).*(p(['\"\\\\]|\\\\n|\\\\r)*r|i(['\"\\\\]|\\\\n|\\\\r)*s(['\"\\\\]|\\\\n|\\\\r)*s(['\"\\\\]|\\\\n|\\\\r)*u(['\"\\\\]|\\\\n|\\\\r)*e).*c(['\"\\\\]|\\\\n|\\\\r)*r(['\"\\\\]|\\\\n|\\\\r)*e(['\"\\\\]|\\\\n|\\\\r)*a(['\"\\\\]|\\\\n|\\\\r)*t(['\"\\\\]|\\\\n|\\\\r)*e|\\$|\\\\u" || exit 0
fi
msg="Review gate: review-gate.py could not run (python3 unavailable or crashed), refusing gh pr/issue create."
if [ "${WB_HOOK_ADAPTER:-}" = "antigravity" ]; then
  # Antigravity ignores a non-zero exit (fails open): a deny must be JSON on stdout with exit 0.
  printf '{"decision":"deny","reason":"%s"}\n' "$msg"
  exit 0
fi
echo "$msg" >&2
exit 2
