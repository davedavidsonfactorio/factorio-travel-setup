"""OpenAI Codex CLI hook & hooks.json adapter (portable Linux + macOS)."""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional, Tuple

NL = chr(10)

EVENTS = {
    "prompt": "UserPromptSubmit",
    "pre_tool": "PreToolUse",
    "after_tool": "PostToolUse",
    "stop": "Stop",
    "session_start": "SessionStart",
}
REVERSE_EVENTS = {v: k for k, v in EVENTS.items()}

TOOL_NAMES = {
    "Bash": "shell",
}


def hook_event(payload: Any, default_event: str, env: Optional[Dict[str, str]] = None) -> Optional[Dict[str, Any]]:
    if not isinstance(payload, dict):
        return None
    env = env or os.environ
    raw_event = payload.get("hook_event_name")
    ev = REVERSE_EVENTS.get(raw_event, default_event)
    tool_name = str(payload.get("tool_name") or "")
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    tool = TOOL_NAMES.get(tool_name, tool_name.lower() if tool_name else "")
    cmd = str(tool_input.get("command") or "")
    timeout_ms = tool_input.get("timeout_ms")
    if timeout_ms is None and "timeout" in tool_input:
        timeout_ms = tool_input.get("timeout")
    return {
        "harness": "codex",
        "event": ev,
        "raw_event": raw_event or EVENTS.get(ev, ""),
        "tool": tool,
        "tool_name": tool_name,
        "command": cmd,
        "prompt": str(payload.get("prompt") or ""),
        "session_id": str(payload.get("session_id") or ""),
        "cwd": payload.get("cwd").strip() if isinstance(payload.get("cwd"), str) else "",
        "cwd_present": ("cwd" in payload),
        "background": bool(tool_input.get("run_in_background") or tool_input.get("is_background")),
        "timeout_ms": timeout_ms,
        "headless": env.get("CODEX_DISABLE_AUTO_MEMORY") == "1" or env.get("WB_HEADLESS") == "1",
        "stop_active": bool(payload.get("stop_hook_active")),
        "transcript": str(payload.get("transcript_path") or ""),
    }


def hook_output(event: Dict[str, Any], result: Optional[Dict[str, Any]]) -> Tuple[str, str, int]:
    if not result:
        return "", "", 0
    decision = result.get("decision")
    ev = event["event"]
    raw_ev = event.get("raw_event") or EVENTS.get(ev, "PreToolUse")

    if ev == "pre_tool":
        if decision == "deny":
            out = {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": result.get("reason") or "Blocked by workbench hook.",
                }
            }
            return json.dumps(out) + NL, "", 0
        # Codex marks permissionDecision="ask" as an unsupported hook failure; fail closed via deny + confirm prompt.
        if decision == "ask":
            text = result.get("reason") or result.get("context") or "Confirm before running."
            out = {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": f"Confirm with the user before running: {text}",
                }
            }
            return json.dumps(out) + NL, "", 0
        if decision == "context" and result.get("context"):
            out = {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "additionalContext": result["context"],
                }
            }
            return json.dumps(out) + NL, "", 0
    elif ev == "after_tool":
        if decision in ("block", "deny"):
            out = {"decision": "block", "reason": result.get("reason") or "Blocked by workbench hook."}
            return json.dumps(out) + NL, "", 0
        if decision == "context" and result.get("context"):
            out = {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "additionalContext": result["context"],
                }
            }
            return json.dumps(out) + NL, "", 0
    elif ev == "prompt":
        if decision in ("block", "deny"):
            out = {"decision": "block", "reason": result.get("reason") or "Blocked by workbench hook."}
            return json.dumps(out) + NL, "", 0
        if decision == "context" and result.get("context"):
            out = {
                "hookSpecificOutput": {
                    "hookEventName": raw_ev or "UserPromptSubmit",
                    "additionalContext": result["context"],
                }
            }
            return json.dumps(out) + NL, "", 0
    elif ev == "stop":
        if decision == "block":
            out = {"decision": "block", "reason": result.get("reason") or ""}
            return json.dumps(out) + NL, "", 0
    elif ev == "session_start":
        if decision == "context" and result.get("context"):
            out = {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": result["context"],
                }
            }
            return json.dumps(out) + NL, "", 0
    return "", "", 0


def add_hook(hooks_doc: dict, event: str, matcher: str, command: str) -> None:
    hooks = hooks_doc.setdefault("hooks", {}).setdefault(event, [])
    for group in hooks:
        if (group.get("matcher") or "") != (matcher or ""):
            continue
        for h in group.get("hooks", []):
            if h.get("command") == command:
                return
    group: Dict[str, Any] = {"hooks": [{"type": "command", "command": command}]}
    if matcher:
        group["matcher"] = matcher
    hooks.append(group)


def remove_hook(hooks_doc: dict, event: str, matcher: str, command: str) -> None:
    groups = hooks_doc.get("hooks", {}).get(event, [])
    kept = []
    for group in groups:
        if (group.get("matcher") or "") == (matcher or ""):
            group["hooks"] = [h for h in group.get("hooks", []) if h.get("command") != command]
            if not group["hooks"]:
                continue
        kept.append(group)
    if kept:
        hooks_doc["hooks"][event] = kept
    elif event in hooks_doc.get("hooks", {}):
        del hooks_doc["hooks"][event]
        if not hooks_doc["hooks"]:
            del hooks_doc["hooks"]
