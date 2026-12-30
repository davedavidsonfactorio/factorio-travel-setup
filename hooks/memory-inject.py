#!/usr/bin/env python3
"""Prompt + shell hook: injects up to 3 matching memories (< 3,000 chars, once per session)."""
from __future__ import annotations

import contextlib
import datetime
import fcntl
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
    if os.path.isdir(p):
        if p in sys.path:
            sys.path.remove(p)
        sys.path.insert(0, p)

import wbconf
import wbhook
import wbmemory

HITS_CAP = 1 << 20
SESSION_DAYS = 14


def _session(event):
    return re.sub(r"[^A-Za-z0-9_-]", "", str(event.get("session_id") or ""))[:64] or "none"


def _read_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        injected = {x for x in data.get("injected") or [] if isinstance(x, str)}
        raw_elig = data.get("eligible_by_scope")
        elig = raw_elig if isinstance(raw_elig, dict) else {}
        return injected, elig
    except (OSError, ValueError, TypeError):
        return set(), {}


def _write_state(path, injected, eligible_by_scope=None):
    tmp = f"{path}.{os.getpid()}.tmp"
    doc = {"injected": sorted(injected)}
    if eligible_by_scope:
        doc["eligible_by_scope"] = eligible_by_scope
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f)
    os.replace(tmp, path)


def _memory_dir_signature(mem_dir):
    try:
        dir_st = os.stat(mem_dir)
        entries = []
        for fn in sorted(os.listdir(mem_dir)):
            if not fn.endswith(".md") or fn == "MEMORY.md":
                continue
            fp = os.path.join(mem_dir, fn)
            st = os.lstat(fp)
            entries.append(f"{fn}:{st.st_mtime_ns}:{st.st_size}")
        return f"{dir_st.st_mtime_ns}|" + ",".join(entries), len(entries)
    except OSError:
        return None, 0


@contextlib.contextmanager
def _locked(state, session):
    with open(os.path.join(state, session + ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def decide(event, cfg, state, now):
    if os.environ.get("WB_REVIEW_SANDBOX") == "1" or event.get("headless"):
        return None
    ev = event.get("event")
    if ev == "prompt":
        kind, raw = "prompt", event.get("prompt") or ""
    elif ev in ("pre_tool", "after_tool") and event.get("tool") == "shell":
        kind, raw = "bash", event.get("command") or ""
    else:
        return None
    if not raw.strip():
        return None

    raw_cwd = event.get("cwd")
    has_cwd_field = bool(event["cwd_present"]) if "cwd_present" in event else ("cwd" in event)
    eff_cwd = raw_cwd.strip() if (isinstance(raw_cwd, str) and os.path.isabs(raw_cwd.strip())) else ""
    active_proj = wbmemory.canonical_project_id(eff_cwd) if eff_cwd else ""
    allow_untagged = (os.environ.get("WB_ALLOW_UNTAGGED_MEMORIES") == "1") or bool(cfg.get("allow_untagged_legacy_memories"))
    untagged_fallback_only = False
    if not active_proj:
        if not has_cwd_field:
            untagged_fallback_only = True
        else:
            return None

    mem_dir = wbconf.memory_dir(cfg)
    try:
        wbconf.validate_private_memory_dir(mem_dir, cfg)
        wbconf.validate_private_memory_dir(state, cfg)
    except ValueError:
        return None
    if not os.path.isdir(mem_dir) or os.path.islink(mem_dir):
        return None
    try:
        wbconf.ensure_private_dir_0700(mem_dir, cfg)
        wbconf.ensure_private_dir_0700(state, cfg)
    except (OSError, ValueError):
        return None

    session = _session(event)
    with _locked(state, session):
        started = time.monotonic()
        path = os.path.join(state, session + ".json")
        already, eligible_by_scope = _read_state(path)
        mem_sig, md_count = _memory_dir_signature(mem_dir)
        if mem_sig is None or md_count == 0:
            return None
        scope_key = f"{active_proj}|{int(allow_untagged)}|{int(untagged_fallback_only)}"
        cached_scope = eligible_by_scope.get(scope_key)
        if (
            not (kind == "bash" and cfg.get("memory_trigger_ask"))
            and isinstance(cached_scope, dict)
            and cached_scope.get("sig") == mem_sig
            and isinstance(cached_scope.get("stems"), list)
        ):
            if all(isinstance(st, str) and st in already for st in cached_scope["stems"]):
                return None
        cache_path = os.path.join(state, "fts-cache.sqlite")
        all_memories, cache = wbmemory.open_cache(mem_dir, cache_path, today=now.date())
        if untagged_fallback_only:
            memories = [
                m for m in all_memories
                if not m.project and (m.scope == "global" or (allow_untagged and not m.scope))
            ]
        else:
            memories = wbmemory.filter_for_project(all_memories, active_proj, allow_untagged_legacy=allow_untagged)
        eligible_stems = [m.stem for m in memories]
        scope_updated = (
            not isinstance(cached_scope, dict)
            or cached_scope.get("sig") != mem_sig
            or cached_scope.get("stems") != eligible_stems
        )
        if scope_updated:
            eligible_by_scope = dict(eligible_by_scope)
            eligible_by_scope[scope_key] = {"sig": mem_sig, "stems": eligible_stems}
        try:
            if not memories:
                if scope_updated:
                    _write_state(path, already, eligible_by_scope)
                return None
            trig_all = wbmemory.triggered(memories, raw, set())
            trig_new = [(m, s) for m, s in trig_all if m.stem not in already]

            if kind == "bash" and trig_all and cfg.get("memory_trigger_ask"):
                text, _ = wbmemory.render(trig_all, cfg.get("name") or "User", subject="command")
                if text:
                    return {"decision": "ask", "reason": text}

            q = wbmemory.query_text(kind, raw, os.path.expanduser("~"))
            personal = set(cfg.get("inject_skip_memories") or [])
            if kind == "prompt":
                _, scored = wbmemory.pick(
                    memories, q, already, personal,
                    min_score=wbmemory.MIN_SCORE, types=set(wbmemory.GUIDANCE_TYPES),
                    named_any=True, cache=cache,
                )
            else:
                _, scored = wbmemory.pick(
                    memories, q, already, personal,
                    min_score=wbmemory.MIN_SCORE_ACTION, types={"feedback"},
                    named_any=False, cache=cache,
                )

            seen = set()
            hits = []
            for m, s in trig_new + scored:
                if m.stem not in seen:
                    seen.add(m.stem)
                    hits.append((m, s))
            hits = hits[:wbmemory.MAX_HITS]
            if not hits:
                if scope_updated:
                    _write_state(path, already, eligible_by_scope)
                return None

            subj = "prompt" if kind == "prompt" else "command"
            text, kept = wbmemory.render(hits, cfg.get("name") or "User", subject=subj)
            if not text or not kept:
                if scope_updated:
                    _write_state(path, already, eligible_by_scope)
                return None
            already.update(m.stem for m, _ in kept)
            _write_state(path, already, eligible_by_scope)
            ms = (time.monotonic() - started) * 1000.0
            stems = ",".join(f"{m.stem}:{s:.1f}" for m, s in kept)
            row = TAB.join([
                now.strftime("%Y-%m-%dT%H:%M:%S"), session, str(len(raw)),
                stems, str(len(text)), f"{ms:.1f}", kind,
            ]) + NL
            wbconf.append_capped(os.path.join(state, "hits.tsv"), row, HITS_CAP)
            wbconf.prune_old(state, (".json", ".lock"), SESSION_DAYS)
            return {"decision": "context", "context": text}
        finally:
            if cache is not None:
                try:
                    cache.db.close()
                except Exception:
                    pass


def handle(event):
    cfg = wbconf.load()
    cand_state = os.path.join(wbconf.state_root(), "memory-inject")
    try:
        wbconf.validate_private_memory_dir(cand_state, cfg)
    except ValueError:
        return None
    return decide(event, cfg, wbconf.state_dir("memory-inject"), datetime.datetime.now())


if __name__ == "__main__":
    wbhook.main(handle, "prompt", fail_open=True)
