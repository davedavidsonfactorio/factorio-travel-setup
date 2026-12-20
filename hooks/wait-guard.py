#!/usr/bin/env python3
"""PreToolUse / BeforeTool hook: refuses unbounded sleeps, poll loops, watches, and timeout-less Monitors."""
import os
import sys

for p in (
    os.path.expanduser("~/.local/share/factorio-workbench/lib"),
    os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"),
):
    if os.path.isdir(p) and p not in sys.path:
        sys.path.insert(0, p)

import wbclean
import wbconf
import wbhook
import wbwait


def handle(event):
    if event.get("tool") not in ("shell", "monitor"):
        return None
    cmd = event.get("command") or ""
    reason = wbwait.decide({
        "tool": event["tool"],
        "command": cmd,
        "background": bool(event.get("background")),
        "timeout_ms": event.get("timeout_ms"),
    })
    if not reason and event.get("tool") == "shell":
        check_paths = [event.get("cwd") or "", wbconf.load().get("code_dir") or ""]
        reason = wbclean.disk_guard_reason(cmd, paths=check_paths)
    return {"decision": "deny", "reason": reason} if reason else None


if __name__ == "__main__":
    wbhook.main(handle, "pre_tool", fail_open=True)
