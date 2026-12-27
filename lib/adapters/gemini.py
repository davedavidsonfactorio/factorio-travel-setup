"""Gemini CLI hook & settings.json adapter (portable Linux + macOS)."""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional, Tuple

NL = chr(10)

EVENTS = {
    "prompt": "BeforeAgent",
    "pre_tool": "BeforeTool",
    "after_tool": "AfterTool",
    "stop": "AfterAgent",
    "session_start": "SessionStart",
}
REVERSE_EVENTS = {v: k for k, v in EVENTS.items()}

TOOL_NAMES = {
    "run_shell_command": "shell",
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
    return {
        "harness": "gemini",
        "event": ev,
        "raw_event": raw_event or EVENTS.get(ev, ""),
        "tool": tool,
        "tool_name": tool_name,
        "command": cmd,
        "prompt": str(payload.get("prompt") or ""),
        "session_id": str(payload.get("session_id") or ""),
        "cwd": payload.get("cwd").strip() if isinstance(payload.get("cwd"), str) else "",
        "cwd_present": ("cwd" in payload),
        "background": bool(tool_input.get("is_background")),
        "timeout_ms": tool_input.get("timeout_ms"),
        "headless": env.get("GEMINI_CLI_DISABLE_AUTO_MEMORY") == "1",
        "stop_active": bool(payload.get("stop_hook_active")),
        "transcript": str(payload.get("transcript_path") or ""),
    }


def hook_output(event: Dict[str, Any], result: Optional[Dict[str, Any]]) -> Tuple[str, str, int]:
    if not result:
        return "", "", 0
    decision = result.get("decision")
    raw_ev = event.get("raw_event") or EVENTS.get(event["event"], "BeforeTool")

    if decision in ("deny", "block"):
        reason = result.get("reason") or "Blocked by workbench hook."
        return "", reason + NL, 2
    if decision == "ask":
        reason = result.get("reason") or "Confirm before running."
        out = {"decision": "ask", "reason": reason}
        return json.dumps(out) + NL, "", 0
    if decision == "context" and result.get("context"):
        out = {
            "hookSpecificOutput": {
                "hookEventName": raw_ev,
                "additionalContext": result["context"],
            }
        }
        return json.dumps(out) + NL, "", 0
    return "", "", 0


def add_hook(settings: dict, event: str, matcher: str, command: str) -> None:
    hooks = settings.setdefault("hooks", {}).setdefault(event, [])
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


def remove_hook(settings: dict, event: str, matcher: str, command: str) -> None:
    groups = settings.get("hooks", {}).get(event, [])
    kept = []
    for group in groups:
        if (group.get("matcher") or "") == (matcher or ""):
            group["hooks"] = [h for h in group.get("hooks", []) if h.get("command") != command]
            if not group["hooks"]:
                continue
        kept.append(group)
    if kept:
        settings["hooks"][event] = kept
    elif event in settings.get("hooks", {}):
        del settings["hooks"][event]
        if not settings["hooks"]:
            del settings["hooks"]
