#!/bin/sh
# Only hinted commands and periodic meter samples need the Python adapter.
IFS= read -r input || [ -n "$input" ] || exit 0
while IFS= read -r _ln || [ -n "$_ln" ]; do
  input="$input
$_ln"
done

# Accept compact JSON and the whitespace emitted by json.dumps. Never use
# an unvalidated payload field in a path or a raw file value in arithmetic.
case "$input" in
  *'"session_id"'*) rest=${input#*'"session_id"'} ;;
  *'"conversationId"'*) rest=${input#*'"conversationId"'} ;;
  *) rest= ;;
esac
rest=${rest#*:}
tab='	'
rest=${rest#"${rest%%[! $tab]*}"}
case "$rest" in
  \"*)
    rest=${rest#\"}
    sid=${rest%%\"*}
    ;;
  *)
    sid=
    ;;
esac
case "$sid" in
  *[!A-Za-z0-9_-]*) sid= ;;
esac
if [ -n "${WB_STATE:-}" ] && [ -n "${FACTORIO_WB_STATE:-}" ] && [ "$WB_STATE" != "$FACTORIO_WB_STATE" ]; then
  echo 'warning: WB_STATE overrides conflicting FACTORIO_WB_STATE' >&2
  unset FACTORIO_WB_STATE
fi
sample=no
if [ -n "$sid" ] && [ "${#sid}" -le 128 ]; then
  state=${WB_STATE:-${FACTORIO_WB_STATE:-$HOME/.local/share/factorio-workbench/state}}
  case "$state" in '~/'*) state="$HOME/${state#??}" ;; esac
  meter=$state/session-meter
  # Only the very first call on a fresh installation needs mkdir.
  [ -d "$meter" ] || mkdir -p -m 700 -- "$meter" 2>/dev/null || :
  file=$meter/$sid.cnt
  if [ -d "$meter" ] && [ ! -L "$meter" ] && [ ! -L "$file" ] &&
      { [ ! -e "$file" ] || [ -f "$file" ]; }; then
    n=0
    if [ -f "$file" ]; then
      IFS= read -r n 2>/dev/null < "$file" || n=0
    fi
    case "$n" in
      ''|0*|*[!0-9]*|??????????*) n=0 ;;
    esac
    n=$((n + 1))
    if printf '%s\n' "$n" 2>/dev/null > "$file"; then
      case "$n" in *0) sample=yes ;; esac
    fi
  fi
fi
tab='	'
case "$input" in
  *worktree*add*|*worktree*create*|*worktree*rm*|*worktree*remove*|*'wt '*rm*|*"wt${tab}"*rm*|*'wt\t'*rm*|*factorio*--*|*blender*-b*|*blender*--background*|*'cargo '*test*|*"cargo${tab}"*test*|*'cargo\t'*test*|*'cargo '*clippy*|*"cargo${tab}"*clippy*|*'cargo\t'*clippy*|*'\u'*) ;;
  *) [ "$sample" = yes ] || exit 0 ;;
esac
here=${0%/*}
[ "$here" != "$0" ] || here=.
command -v python3 >/dev/null 2>&1 || exit 0
printf '%s\n' "$input" | python3 -I "$here/helper-hint.py" || exit 0
