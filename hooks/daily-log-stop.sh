#!/usr/bin/env bash
# Stop / AfterAgent hook: once per session per calendar day, remind the agent to run `vault-log`.
# Skips trivial sessions (< 8 tool calls and no writes/commits). Portable Linux + macOS. Fails open.
set -u

MIN_TOOL_CALLS=8
[ "${CLAUDE_CODE_DISABLE_AUTO_MEMORY:-}" = "1" ] || [ "${CODEX_DISABLE_AUTO_MEMORY:-}" = "1" ] || [ "${AGY_DISABLE_AUTO_MEMORY:-}" = "1" ] || [ "${GEMINI_CLI_DISABLE_AUTO_MEMORY:-}" = "1" ] || [ "${WB_HEADLESS:-}" = "1" ] && exit 0

INPUT=$(cat) || exit 0
TODAY=$(date +%F)
STATE_DIR="${FACTORIO_WB_STATE:-$HOME/.local/share/factorio-workbench/state}/vault-log-nudge"
mkdir -p "$STATE_DIR" 2>/dev/null || exit 0

PY=$(command -v python3 || true)
[ -n "$PY" ] || exit 0

read -r STOP_ACTIVE SESSION_ID TRIVIAL HARNESS < <(printf '%s' "$INPUT" | MIN="$MIN_TOOL_CALLS" STATE_DIR="$STATE_DIR" TODAY="$TODAY" "$PY" -I -c '
import json, os, re, sys
MUTATING = re.compile(r"\bgit\b[^|;&]*?\s(commit|push)\b|\bgh\s+(pr|issue)\s+create\b")
d = json.load(sys.stdin)
active = "true" if (d.get("stop_hook_active") or d.get("continuationActive") or d.get("fullyIdle") is False) else "false"
sid = re.sub(r"[^A-Za-z0-9_-]", "", str(d.get("session_id") or d.get("conversationId") or d.get("rootConversationId") or ""))[:64] or "-"
if os.environ.get("WB_HOOK_ADAPTER") == "antigravity" or "hookEventName" in d or "conversationId" in d:
    harness = "antigravity"
elif d.get("hook_event_name") == "AfterAgent":
    harness = "gemini"
elif os.environ.get("WB_HOOK_ADAPTER") == "codex" or os.environ.get("CODEX_THREAD_ID") or "rollout" in str(d.get("transcript_path") or ""):
    harness = "codex"
else:
    harness = "claude"
state = os.environ["STATE_DIR"]
if active == "true" or sid == "-" or os.path.exists(os.path.join(state, sid + "." + os.environ["TODAY"])):
    print(active, sid, "done", harness)
    sys.exit(0)
trivial = "false"
try:
    path = os.path.expanduser(str(d.get("transcript_path") or d.get("transcriptPath") or ""))
    calls, writes = 0, False
    if path and os.path.isfile(path):
        if path.endswith(".json"):
            doc = json.load(open(path, encoding="utf-8", errors="replace"))
            for msg in (doc.get("messages") or []) if isinstance(doc, dict) else []:
                if isinstance(msg, dict) and msg.get("type") == "gemini":
                    for tc in msg.get("toolCalls") or []:
                        if not isinstance(tc, dict):
                            continue
                        calls += 1
                        name = tc.get("name")
                        if name in ("replace", "write_file"):
                            writes = True
                        elif name == "run_shell_command" and MUTATING.search(str((tc.get("args") or {}).get("command", ""))):
                            writes = True
        else:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if not any(k in line for k in ("tool_use", "function_call", "custom_tool_call", "local_shell_call", "tool_info", "toolCall", "write_file", "edit_file", "run_command")):
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    # Claude Code transcript lines
                    content = (obj.get("message") or {}).get("content")
                    if isinstance(content, list):
                        for item in content:
                            if not isinstance(item, dict) or item.get("type") != "tool_use":
                                continue
                            calls += 1
                            name = item.get("name")
                            if name in ("Edit", "Write", "NotebookEdit"):
                                writes = True
                            elif name == "Bash" and MUTATING.search(str((item.get("input") or {}).get("command", ""))):
                                writes = True
                    # Codex rollout JSONL lines (wrapped under payload or top-level)
                    entry = obj.get("payload") if obj.get("type") == "response_item" and isinstance(obj.get("payload"), dict) else obj
                    etype = entry.get("type")
                    if etype in ("function_call", "custom_tool_call"):
                        calls += 1
                        name = str(entry.get("name") or "")
                        if name in ("apply_patch", "Edit", "Write"):
                            writes = True
                        elif name in ("exec_command", "shell", "shell_command", "Bash"):
                            raw_args = entry.get("arguments") or entry.get("input") or ""
                            if isinstance(raw_args, dict):
                                cmd_text = str(raw_args.get("cmd") or raw_args.get("command") or "")
                            else:
                                cmd_text = str(raw_args)
                            if MUTATING.search(cmd_text):
                                writes = True
                    elif etype == "local_shell_call":
                        calls += 1
                        action = entry.get("action") if isinstance(entry.get("action"), dict) else {}
                        cmd_val = action.get("command")
                        cmd_text = " ".join(str(x) for x in cmd_val) if isinstance(cmd_val, list) else str(cmd_val or "")
                        if MUTATING.search(cmd_text):
                            writes = True
                    # Antigravity transcript.jsonl tool lines (toolCall or step_update.tool_info)
                    agy_tool = obj.get("toolCall") if isinstance(obj.get("toolCall"), dict) else None
                    if agy_tool is None and isinstance(obj.get("step_update"), dict):
                        su = obj["step_update"]
                        if isinstance(su.get("tool_info"), dict):
                            agy_tool = su["tool_info"]
                    if agy_tool:
                        calls += 1
                        tname = str(agy_tool.get("name") or "")
                        targs = agy_tool.get("args") or agy_tool.get("parameters") or {}
                        if tname in ("write_file", "edit_file"):
                            writes = True
                        elif tname == "run_command":
                            cmd_text = str(targs.get("CommandLine") or targs.get("command") or "") if isinstance(targs, dict) else str(targs)
                            if MUTATING.search(cmd_text):
                                writes = True
        if calls < int(os.environ["MIN"]) and not writes:
            trivial = "true"
except Exception:
    trivial = "false"
print(active, sid, trivial, harness)
' 2>/dev/null || echo "false - done claude")

[ "$STOP_ACTIVE" = "true" ] || [ "$SESSION_ID" = "-" ] || [ "$TRIVIAL" = "done" ] || [ "$TRIVIAL" = "true" ] && exit 0

touch "$STATE_DIR/$SESSION_ID.$TODAY" 2>/dev/null || true
find "$STATE_DIR" -maxdepth 1 -type f -mtime +14 -delete 2>/dev/null || true

MSG='Daily vault log check (once per session per day): log any meaningful outcomes/decisions from this session with vault-log "<Topic>" "<tags>" (bullets on stdin, no em dashes), and update Projects/<Topic>.md or Open Threads.md if needed. If trivial, reply briefly without writing.'

if [ "$HARNESS" = "antigravity" ]; then
  printf '{"decision":"continue","reason":%s}\n' "$(printf '%s' "$MSG" | "$PY" -c 'import json,sys; print(json.dumps(sys.stdin.read()))')"
elif [ "$HARNESS" = "gemini" ]; then
  printf '%s\n' "$MSG" >&2
  exit 2
else
  printf '{"decision":"block","reason":%s}\n' "$(printf '%s' "$MSG" | "$PY" -c 'import json,sys; print(json.dumps(sys.stdin.read()))')"
fi
