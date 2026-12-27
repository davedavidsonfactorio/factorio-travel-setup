"""Google Antigravity CLI (agy) hook & ~/.gemini/config/hooks.json adapter (portable Linux + macOS)."""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional, Tuple

NL = chr(10)

EVENTS = {
    "prompt": "PreInvocation",
    "pre_tool": "PreToolUse",
    "after_tool": "PostToolUse",
    "stop": "Stop",
    "session_start": "SessionStart",
}
REVERSE_EVENTS = {v: k for k, v in EVENTS.items()}

TOOL_NAMES = {
    "run_command": "shell",
}

# PreToolUse and PostToolUse wrap handlers in {"matcher": ..., "hooks": [...]};
# SessionStart, PreInvocation, PostInvocation, and Stop take a flat handler list directly under the event key.
MATCHED_EVENTS = {"PreToolUse", "PostToolUse"}


def hook_event(payload: Any, default_event: str, env: Optional[Dict[str, str]] = None) -> Optional[Dict[str, Any]]:
    if not isinstance(payload, dict):
        return None
    env = env or os.environ
    raw_event = payload.get("hookEventName") or payload.get("hook_event_name")
    ev = REVERSE_EVENTS.get(raw_event, default_event)
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    tool = TOOL_NAMES.get(tool_name, tool_name.lower() if tool_name else "")
    cmd = str(args.get("CommandLine") or args.get("command") or "")
    timeout_ms = args.get("NotificationTimeoutSeconds")
    if isinstance(timeout_ms, (int, float)):
        timeout_ms = int(timeout_ms * 1000)
    else:
        timeout_ms = None
    return {
        "harness": "antigravity",
        "event": ev,
        "raw_event": raw_event or EVENTS.get(ev, ""),
        "tool": tool,
        "tool_name": tool_name,
        "command": cmd,
        "prompt": str(payload.get("lastUserInput") or payload.get("prompt") or ""),
        "session_id": str(payload.get("conversationId") or payload.get("rootConversationId") or ""),
        "cwd": payload.get("cwd").strip() if isinstance(payload.get("cwd"), str) else "",
        "cwd_present": ("cwd" in payload),
        "background": bool(args.get("IsDaemon")),
        "timeout_ms": timeout_ms,
        "headless": env.get("AGY_DISABLE_AUTO_MEMORY") == "1" or env.get("WB_HEADLESS") == "1",
        "stop_active": bool(payload.get("continuationActive")),
        "transcript": str(payload.get("transcriptPath") or ""),
    }


def hook_output(event: Dict[str, Any], result: Optional[Dict[str, Any]]) -> Tuple[str, str, int]:
    if not result:
        return "", "", 0
    decision = result.get("decision")
    ev = event["event"]

    # Antigravity user hooks fail open on non-zero exit codes: always exit 0 with explicit JSON decisions.
    if ev == "pre_tool":
        if decision == "deny":
            out = {
                "decision": "deny",
                "reason": result.get("reason") or "Blocked by workbench hook.",
            }
            return json.dumps(out) + NL, "", 0
        if decision == "ask":
            out = {
                "decision": "ask",
                "reason": result.get("reason") or result.get("context") or "Confirm before running.",
            }
            return json.dumps(out) + NL, "", 0
        if decision == "context" and result.get("context"):
            out = {
                "decision": "allow",
                "reason": result["context"],
            }
            return json.dumps(out) + NL, "", 0
    elif ev in ("prompt", "session_start"):
        if decision in ("block", "deny"):
            out = {
                "injectSteps": [
                    {"errorMessage": {"userMessage": result.get("reason") or "Blocked by workbench hook."}}
                ],
                "terminationBehavior": "terminate",
            }
            return json.dumps(out) + NL, "", 0
        if decision == "context" and result.get("context"):
            out = {
                "injectSteps": [
                    {"systemMessage": {"systemMessage": result["context"]}}
                ]
            }
            return json.dumps(out) + NL, "", 0
    elif ev == "stop":
        if decision == "block":
            out = {"decision": "continue", "reason": result.get("reason") or ""}
            return json.dumps(out) + NL, "", 0
    return "", "", 0


def add_hook(hooks_doc: dict, name: str, event: str, matcher: str, command: str) -> None:
    handler = {"type": "command", "command": command}
    if event in MATCHED_EVENTS:
        group: Dict[str, Any] = {"hooks": [handler]}
        if matcher:
            group["matcher"] = matcher
        hooks_doc[name] = {event: [group]}
    else:
        hooks_doc[name] = {event: [handler]}


def remove_hook(hooks_doc: dict, name: str) -> None:
    hooks_doc.pop(name, None)
