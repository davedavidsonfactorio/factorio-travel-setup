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
msg="Review gate: review-gate.py could not run (python3 unavailable or crashed), refusing gh pr/issue create."
if [ "${WB_HOOK_ADAPTER:-}" = "antigravity" ]; then
  # Antigravity ignores a non-zero exit (fails open): a deny must be JSON on stdout with exit 0.
  printf '{"decision":"deny","reason":"%s"}\n' "$msg"
  exit 0
fi
echo "$msg" >&2
exit 2
