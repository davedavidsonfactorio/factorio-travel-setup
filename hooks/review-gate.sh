#!/bin/sh
# Fast-path wrapper for review-gate.py (< 2 ms for non-gh commands; fail-closed on gh pr/issue create).
input=$(cat)
case "$input" in
  *'gh '*|*'gh\t'*|*'\u'*) ;;
  *) exit 0 ;;
esac
here=$(dirname "$0")
py=$(command -v python3 2>/dev/null || true)
if [ -n "$py" ]; then
  printf '%s' "$input" | "$py" -I "$here/review-gate.py"
  rc=$?
  if [ "$rc" -eq 0 ] || [ "$rc" -eq 2 ]; then
    exit "$rc"
  fi
fi
if printf '%s' "$input" | grep -Eq 'gh([[:space:]]|\\t)+(pr|issue)([[:space:]]|\\t)+create|\\u'; then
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
