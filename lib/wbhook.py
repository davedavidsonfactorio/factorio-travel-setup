"""Neutral hook runtime for Antigravity CLI, Codex CLI, Claude Code, and Gemini CLI, with microsecond timing log.

A hook script exposes `handle(event)` -> None or {"decision": "deny"|"ask"|"context"|"block", "reason", "context"}.
Claude Code runs hook scripts directly; Antigravity/Codex/Gemini set WB_HOOK_ADAPTER=antigravity|codex|gemini (or invoke via `wb-hook`).
Stdlib only, Python 3.9+.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import time
from typing import Callable, Dict, Optional, Tuple

import wbconf

TIMINGS_CAP = 512 * 1024  # bytes
NL = chr(10)
TAB = chr(9)


def timings_path() -> str:
    return os.path.join(wbconf.state_root(), "hooks", "timings.log")


def record(hook: str, event: str, said: bool, code: int, wall_ms: float, cpu_ms: float,
           path: Optional[str] = None) -> None:
    try:
        fields = [
            time.strftime("%Y-%m-%dT%H:%M:%S"),
            hook,
            event,
            "said" if said else "quiet",
            str(code),
            f"{wall_ms:.1f}",
            f"{cpu_ms:.1f}",
        ]
        wbconf.append_capped(path or timings_path(), TAB.join(fields) + NL, TIMINGS_CAP)
    except Exception:
        pass


def timing_summary(hours: float = 24, path: Optional[str] = None, now: Optional[dt.datetime] = None, deadline_mono: Optional[float] = None) -> Optional[dict]:
    if deadline_mono is not None and time.perf_counter() >= deadline_mono:
        return None
    try:
        first = ((now or dt.datetime.now()) - dt.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")
    except (OverflowError, ValueError):
        return {}
    rows: Dict[Tuple[str, str], list] = {}
    try:
        with open(path or timings_path(), encoding="utf-8", errors="replace") as f:
            for idx, line in enumerate(f):
                if deadline_mono is not None and (idx & 255) == 0 and time.perf_counter() >= deadline_mono:
                    return None
                parts = line.rstrip(NL).split(TAB)
                if len(parts) != 7 or parts[0] < first:
                    continue
                try:
                    wall, cpu = float(parts[5]), float(parts[6])
                except ValueError:
                    continue
                rows.setdefault((parts[1], parts[2]), []).append((wall, cpu))
    except OSError:
        return {}

    def pct(xs, q):
        xs = sorted(xs)
        return xs[min(len(xs) - 1, int(q * len(xs)))]

    out = {}
    for key, vals in rows.items():
        walls, cpus = [v[0] for v in vals], [v[1] for v in vals]
        out[key] = {
            "n": len(vals),
            "wall_p50": pct(walls, 0.5),
            "wall_p95": pct(walls, 0.95),
            "cpu_p50": pct(cpus, 0.5),
            "cpu_p95": pct(cpus, 0.95),
            "cpu_max": max(cpus),
        }
    return out


def respond(adapter_name: str, handle: Callable, default_event: str, raw: str,
            env: Optional[dict] = None, fail_open: bool = True) -> Tuple[str, str, int]:
    """Return (stdout, stderr, exit_code)."""
    try:
        payload = json.loads(raw)
    except Exception:
        return "", "", 0
    try:
        import adapters
        adapter = adapters.get(adapter_name)
        event = adapter.hook_event(payload, default_event, env if env is not None else os.environ)
        if event is None:
            return "", "", 0
        result = handle(event)
        return adapter.hook_output(event, result)
    except Exception as exc:
        if fail_open:
            return "", "", 0
        if adapter_name == "antigravity":
            # Antigravity ignores non-zero exits (fails open): fail closed with an explicit deny on exit 0.
            return json.dumps({"decision": "deny", "reason": f"hook error (fail-closed): {exc}"}) + NL, "", 0
        return "", f"hook error (fail-closed): {exc}" + NL, 2


def main(handle: Callable, default_event: str, fail_open: bool = True, hook_name: Optional[str] = None) -> None:
    started = time.monotonic()
    adapter = os.environ.get("WB_HOOK_ADAPTER") or "claude"
    name = hook_name or os.path.basename(sys.argv[0])
    raw = sys.stdin.read()
    out, err, code = respond(adapter, handle, default_event, raw, os.environ, fail_open=fail_open)
    wall_ms = (time.monotonic() - started) * 1000.0
    cpu_ms = time.process_time() * 1000.0
    record(name, default_event, bool(out or err or code), code, wall_ms, cpu_ms)
    if out:
        sys.stdout.write(out)
    if err:
        sys.stderr.write(err)
    sys.exit(code)
