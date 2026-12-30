#!/usr/bin/env python3
"""Shell hint hook: suggests token-saving helpers without blocking the command."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import stat
import sys
import time
from pathlib import Path

source = Path(__file__).resolve().parents[1] / "lib"
installed = Path.home() / ".local/share/factorio-workbench/lib"
sys.path.insert(0, str(source if (source / "wbhook.py").is_file() else installed))

import wbconf
import wbhook
import wbpacks

REPEAT_EVERY = 5
MAX_CHARS = 4000
HITS_CAP = 2 << 20
SESSION_DAYS = 14
TAIL_BYTES = 8192
ROLLOUT_LIMIT = 25 * 1024 * 1024

RULES = [
    {
        "id": "raw-worktree",
        "pattern": r"\bgit\b[^\x0a|;&]*\bworktree\s+add\b",
        "hint": "Use `orca-ide worktree create` (if Orca is installed) or `wt create <repo> <task>` instead of raw `git worktree add`.",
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


def read_state(path):
    try:
        if path.is_file() and not path.is_symlink():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, ValueError):
        pass
    return {}


def active_tokens(record):
    """Only descend through telemetry envelopes, never cumulative totals."""
    if not isinstance(record, dict):
        return None
    last = record.get("last_token_usage")
    if isinstance(last, dict):
        tokens = last.get("input_tokens")
        if type(tokens) is int and tokens >= 0:
            return tokens
    tokens = record.get("context_tokens")
    if type(tokens) is int and tokens >= 0:
        return tokens
    for key in ("payload", "info", "usage", "token_usage", "last_token_usage"):
        if key in record:
            tokens = active_tokens(record[key])
            if tokens is not None:
                return tokens
    return None


def transcript_signal(path):
    if not path:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb", buffering=0) as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return None
            stream.seek(max(0, info.st_size - TAIL_BYTES))
            lines = stream.read(TAIL_BYTES).splitlines()
    except (OSError, ValueError):
        return None
    for line in reversed(lines):
        try:
            tokens = active_tokens(json.loads(line))
        except (ValueError, RecursionError):
            continue
        if tokens is not None:
            if tokens >= 120_000:
                return "context", f"{tokens:,} active context tokens"
            return None
    if info.st_size >= ROLLOUT_LIMIT:
        return "size", "25 MiB transcript"
    return None


def budget_notice(event):
    if (
        event.get("headless")
        or os.getenv("WB_HEADLESS") == "1"
        or os.getenv("WB_REVIEW_SANDBOX") == "1"
    ):
        return None
    sid = event.get("session_id") or ""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sid):
        return None
    root = wbconf.state_root()
    meter = Path(root) / "session-meter"
    counter = meter / f"{sid}.cnt"
    if meter.is_symlink() or counter.is_symlink() or not counter.is_file():
        return None
    path = meter / f"{sid}.json"
    with counter.open() as stream:
        # Parallel hook samples can skip a check instead of waiting for a lock.
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        count = int(stream.read(12))
        seen = read_state(path)
        signals = [
            (str(step), f"{step} tool calls") for step in (40, 70) if count >= step
        ]
        signal = transcript_signal(event.get("transcript"))
        if signal:
            signals.append(signal)
        reasons = [reason for key, reason in signals if not seen.get(key)]
        if not reasons:
            return None
        seen.update({key: True for key, _ in signals})
        wbconf.atomic_write_json(path, seen)
    wbconf.prune_old(str(meter), (".cnt", ".json"), SESSION_DAYS)
    return (
        f"Session budget notice ({', '.join(reasons)}): finish the current green "
        "atomic commit and run 'wb-wrap <Topic> --summary ...' to hand off "
        "cleanly to a fresh session."
    )


def _invoked(command):
    """Match executable positions, excluding quoted examples and arguments."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()\n")
    lexer.whitespace_split = True
    lexer.whitespace = " \t\r"
    start = True
    for token in lexer:
        if token and all(char in ";&|()\n" for char in token):
            start = True
        elif start and not re.match(r"[A-Za-z_][A-Za-z0-9_]*=", token):
            yield Path(token).name
            start = False


def _domain_rules(event, command, matched):
    domains = {
        "factorio": {"factorio"},
        "blender": {"blender-3d", "factorio"},
        "cargo": {"rust", "rust-bevy"},
    }
    invoked = set(_invoked(command))
    packs = None
    if event.get("cwd"):
        cwd = Path(event["cwd"]).resolve()
        root = next((p for p in (cwd, *cwd.parents) if (p / ".git").exists()), cwd)
        _, common = wbconf.fast_git_dirs(root, allow_subprocess=False)
        packs = wbpacks.active_packs(root, common)
    for rule in matched:
        tool = rule["id"].split("-")[1]
        if tool not in domains or (
            tool in invoked and (packs is None or packs & domains[tool])
        ):
            yield rule


def tool_hint(event):
    command = (event.get("command") or "")[:MAX_CHARS]
    matched = [
        rule
        for rule in RULES
        if re.search(rule["pattern"], command)
        and not (rule.get("unless") and re.search(rule["unless"], command))
    ]
    if any(rule["id"].startswith("verbose-") for rule in matched):
        matched = list(_domain_rules(event, command, matched))
    if not matched:
        return None
    session = re.sub(r"[^A-Za-z0-9_-]", "", event.get("session_id") or "none")[:64]
    try:
        state = Path(wbconf.state_dir("helper-hints"))
    except OSError:
        return "Helper hint (command still runs): " + " ".join(
            rule["hint"] for rule in matched
        )
    path = state / f"{session}.json"
    counts = read_state(path)
    hints, lines = [], []
    for rule in matched:
        key = rule["id"]
        count = counts.get(key, 0) + 1
        counts[key] = count
        speak = count == 1 or count % REPEAT_EVERY == 0
        if speak:
            hints.append(rule["hint"])
        lines.append(f"{time.strftime('%Y-%m-%d')}\t{session}\t{key}\t{int(speak)}\n")
    wbconf.atomic_write_json(path, counts)
    wbconf.append_capped(str(state / "hits.tsv"), "".join(lines), HITS_CAP)
    wbconf.prune_old(str(state), (".json",), SESSION_DAYS)
    if hints:
        return "Helper hint (command still runs): " + " ".join(hints)
    return None


def handle(event):
    if event.get("tool") != "shell":
        return None
    messages = []
    for check in (tool_hint, budget_notice):
        try:
            message = check(event)
        except (OSError, ValueError, TypeError):
            continue
        if message:
            messages.append(message)
    if messages:
        return {"decision": "context", "context": "\n".join(messages)}
    return None


if __name__ == "__main__":
    wbhook.main(handle, "pre_tool", fail_open=True)
