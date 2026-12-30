#!/usr/bin/env bash
# Dispatched workers and headless sessions should never get a stop reminder.
set -u
[[ ${ORCA_DISPATCH_ID+x} || ${ORCA_TASK_ID+x} ]] && exit 0
for flag in CLAUDE_CODE_DISABLE_AUTO_MEMORY CODEX_DISABLE_AUTO_MEMORY \
            AGY_DISABLE_AUTO_MEMORY GEMINI_CLI_DISABLE_AUTO_MEMORY WB_HEADLESS; do
  [[ ${!flag:-} == 1 ]] && exit 0
done

if [ -n "${WB_STATE:-}" ] && [ -n "${FACTORIO_WB_STATE:-}" ] && [ "$WB_STATE" != "$FACTORIO_WB_STATE" ]; then
  echo 'warning: WB_STATE overrides conflicting FACTORIO_WB_STATE' >&2
  unset FACTORIO_WB_STATE
fi
python3 -I "$(dirname "$0")/daily-log-stop.py" 2>/dev/null || exit 0
