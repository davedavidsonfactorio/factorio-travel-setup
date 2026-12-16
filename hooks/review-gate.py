#!/usr/bin/env python3
"""PreToolUse / BeforeTool hook: gates `gh pr create` / `gh issue create` on a recent `cross-review`."""
from __future__ import annotations

import json
import os
import re
import sys
import time

for p in (
    os.path.expanduser("~/.local/share/factorio-workbench/lib"),
    os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"),
):
    if os.path.isdir(p) and p not in sys.path:
        sys.path.insert(0, p)

import wbconf
import wbhook

FAIL_OPEN = False
GATED = re.compile(r"\bgh\s+(?:pr|issue)\s+create\b")
SKIP = re.compile(r"\bREVIEW_SKIP=(?:\"[^\"]+\"|'[^']+'|\S+)")


def has_fresh_review(session_id: str, ttl_minutes: float) -> bool:
    state = wbconf.state_dir("cross-review")
    now = time.time()
    max_age = ttl_minutes * 60.0
    sid = re.sub(r"[^A-Za-z0-9_-]", "", session_id or "")[:64]
    candidates = [f"{sid}.json"] if sid and sid != "latest" else []
    for name in candidates:
        path = os.path.join(state, name)
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if 0 <= now - float(data.get("ts") or 0) <= max_age:
                return True
        except (OSError, ValueError, TypeError):
            continue
    return False


def handle(event):
    if event.get("tool") != "shell":
        return None
    cmd = event.get("command") or ""
    if not GATED.search(cmd):
        return None
    if SKIP.search(cmd):
        return None
    cfg = wbconf.load()
    ttl = float(cfg.get("review_ttl_minutes") or 45)
    sid = event.get("session_id") or ""
    if os.environ.get("WB_HOOK_ADAPTER") == "antigravity":
        scope = wbconf.review_scope()
        if not scope and not has_fresh_review(sid, ttl):
            return {"decision": "deny", "reason": "Cannot pair this review with an Orca pane or agy process. "
                    "Run cross-review in the same Orca pane or use REVIEW_SKIP=<reason> for trivial changes."}
        sid = scope or sid
    if has_fresh_review(sid, ttl):
        return None
    return {
        "decision": "deny",
        "reason": (
            f"No `cross-review` ran for this session in the last {int(ttl)} minutes. Run `cross-review --kind code "
            f"--goal '...' --diff origin/main...HEAD` first, or prefix with `REVIEW_SKIP='<reason>'` "
            f"for one-line/trivial changes."
        ),
    }


if __name__ == "__main__":
    wbhook.main(handle, "pre_tool", fail_open=False)
