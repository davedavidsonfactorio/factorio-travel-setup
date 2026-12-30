#!/usr/bin/env python3
"""Offer a non-blocking daily reminder after a session that changed files."""

import json
import os
import re
import sys
import time
from pathlib import Path

TAIL_BYTES = 512 * 1024
MUTATING = re.compile(r"\bgit\b[^|;&]*?\s(commit|push)\b|\bgh\s+pr\s+create\b")
EDIT_TOOLS = {"Edit", "Write", "NotebookEdit", "apply_patch"}
SHELL_TOOLS = {"Bash", "exec_command", "shell", "shell_command"}
MESSAGE = (
    'Log meaningful outcomes and decisions with vault-log "<Topic>" "<tags>" '
    "and update the project note or Open Threads if needed."
)


def tool_writes(tool):
    name = tool.get("name")
    if name in EDIT_TOOLS:
        return True
    if name not in SHELL_TOOLS:
        return False
    args = tool.get("arguments") or tool.get("input") or tool.get("args") or tool.get("parameters")
    if isinstance(args, dict):
        args = args.get("cmd") or args.get("command") or args.get("CommandLine")
    return bool(MUTATING.search(str(args or "")))


def entry_writes(obj):
    content = (obj.get("message") or {}).get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "tool_use" and tool_writes(item):
                return True
    entry = obj.get("payload") if obj.get("type") == "response_item" else obj
    if isinstance(entry, dict):
        if entry.get("type") in ("function_call", "custom_tool_call"):
            return tool_writes(entry)
        if entry.get("type") == "local_shell_call":
            command = (entry.get("action") or {}).get("command")
            if isinstance(command, list):
                command = " ".join(map(str, command))
            return bool(MUTATING.search(str(command or "")))
    return False


WRITE_HINTS = tuple(name.encode() for name in EDIT_TOOLS | {"commit", "push", "create"})


def has_writes(path: Path) -> bool:
    if not path.is_file():
        return False
    with path.open("rb") as stream:
        start = max(0, stream.seek(0, os.SEEK_END) - TAIL_BYTES)
        stream.seek(max(0, start - 1))
        partial = start > 0 and stream.read(1) != b"\n"
        tail = stream.read(TAIL_BYTES)
    if partial:
        tail = tail.partition(b"\n")[2]
    if not any(key in tail for key in WRITE_HINTS):
        return False
    for line in reversed(tail.splitlines()):
        # Avoid parsing large tool outputs or thousands of read-only calls.
        if not any(key in line for key in WRITE_HINTS):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and entry_writes(obj):
            return True
    return False


def main():
    event = json.load(sys.stdin)
    if (
        event.get("stop_hook_active")
        or event.get("continuationActive")
        or event.get("fullyIdle") is False
    ):
        return
    if (
        event.get("hook_event_name") == "AfterAgent"
        or event.get("hookEventName")
        or event.get("conversationId")
        or os.environ.get("WB_HOOK_ADAPTER") in {"gemini", "antigravity"}
    ):
        return
    sid = re.sub(r"[^A-Za-z0-9_-]", "", str(event.get("session_id") or ""))[:64]
    if not sid:
        return
    root = (
        os.environ.get("WB_STATE")
        or os.environ.get("FACTORIO_WB_STATE")
        or Path.home() / ".local/share/factorio-workbench/state"
    )
    directory = Path(root).expanduser() / "vault-log-nudge"
    marker = directory / f"{sid}.{time.strftime('%Y-%m-%d')}"
    transcript = event.get("transcript_path") or event.get("transcriptPath")
    if marker.exists() or not transcript or not has_writes(Path(transcript).expanduser()):
        return
    directory.mkdir(parents=True, exist_ok=True)
    marker.touch(exist_ok=False)
    print(json.dumps({"systemMessage": MESSAGE}))
    cutoff = time.time() - 14 * 86400
    for old in directory.iterdir():
        if old.is_file() and not old.is_symlink() and old.stat().st_mtime < cutoff:
            old.unlink()


if __name__ == "__main__":
    main()
