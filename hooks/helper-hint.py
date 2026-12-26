#!/usr/bin/env python3
"""Shell hint hook: suggests token-saving helpers without blocking the command."""
from __future__ import annotations

import json
import os
import re
import sys
import time

NL = chr(10)
TAB = chr(9)

for p in (
    os.path.expanduser("~/.local/share/factorio-workbench/lib"),
    os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"),
):
    if os.path.isdir(p) and p not in sys.path:
        sys.path.insert(0, p)

import wbconf
import wbhook

REPEAT_EVERY = 5
MAX_CHARS = 4000
HITS_CAP = 2 << 20
SESSION_DAYS = 14

RULES = [
    {
        "id": "raw-worktree",
        "pattern": r"\bgit\b[^\x0a|;&]*\bworktree\s+add\b",
        "hint": "Use `orca worktree create` (if Orca is installed) or `wt create <repo> <task>` instead of raw `git worktree add`.",
    },
    {
        "id": "raw-worktree-rm",
        "pattern": r"\b(?:orca|orca-ide)\b[^\x0a|;&]*\bworktree\s+rm\b|\bwt\s+rm\b",
        "unless": r"\bwb-rm-worktree\b",
        "hint": "Use `wb-rm-worktree` instead of raw `orca worktree rm` / `wt rm` so unique gitignored `dist/` or `release/` artifacts are SHA-256 checked before removal.",
    },
    {
        "id": "verbose-factorio",
        "pattern": r"(?:^|[;&|]\s*)(?:\S*/)?factorio\s+.*--(?:test-scenario|benchmark|create|scenario2map|dump-data|dump-prototype-locale|dump-icon-sprites)\b",
        "unless": r"\bfactorio-run\b|>\s*\S",
        "hint": "Use `factorio-run factorio ...` so verbose engine logs go to /tmp and only PASS/FAIL/timing/traceback lines enter context.",
    },
    {
        "id": "verbose-blender",
        "pattern": r"(?:^|[;&|]\s*)blender\s+.*(?:-b|--background)\b",
        "unless": r"\bfactorio-run\b|>\s*\S",
        "hint": "Use `factorio-run blender ...` so Cycles sample logs don't bloat context.",
    },
    {
        "id": "verbose-cargo-test",
        "pattern": r"(?:^|[;&|]\s*)cargo\s+test\b",
        "unless": r"\bwb-run\b|>\s*\S",
        "hint": "Use `wb-run cargo-test ...` so green crate compile/test lines stay in `/tmp/wb-logs/` while warnings, failing panics, and totals enter context.",
    },
    {
        "id": "verbose-cargo-clippy",
        "pattern": r"(?:^|[;&|]\s*)cargo\s+clippy\b",
        "unless": r"\bwb-run\b|>\s*\S",
        "hint": "Use `wb-run clippy ...` so full build logs stay in `/tmp/wb-logs/` while compiler/clippy diagnostics enter context.",
    },
]


def _write_json_atomic(path: str, data: dict) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def handle(event):
    if event.get("tool") != "shell":
        return None
    cmd = (event.get("command") or "")[:MAX_CHARS]
    if not cmd:
        return None
    matched = [
        r for r in RULES
        if re.search(r["pattern"], cmd) and not (r.get("unless") and re.search(r["unless"], cmd))
    ]
    if not matched:
        return None
    session = re.sub(r"[^A-Za-z0-9_-]", "", str(event.get("session_id") or "none"))[:64]
    state = wbconf.state_dir("helper-hints")
    path = os.path.join(state, session + ".json")
    try:
        with open(path, encoding="utf-8") as f:
            counts = json.load(f)
    except (OSError, ValueError):
        counts = {}
    hints, lines = [], []
    for r in matched:
        n = counts.get(r["id"], 0) + 1
        counts[r["id"]] = n
        speak = n == 1 or n % REPEAT_EVERY == 0
        if speak:
            hints.append(r["hint"])
        lines.append(TAB.join([time.strftime("%Y-%m-%d"), session, r["id"], str(int(speak))]) + NL)
    _write_json_atomic(path, counts)
    wbconf.append_capped(os.path.join(state, "hits.tsv"), "".join(lines), HITS_CAP)
    wbconf.prune_old(state, (".json",), SESSION_DAYS)
    if not hints:
        return None
    return {"decision": "context", "context": "Helper hint (command still runs): " + " ".join(hints)}


if __name__ == "__main__":
    wbhook.main(handle, "pre_tool", fail_open=True)
