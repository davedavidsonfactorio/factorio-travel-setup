#!/usr/bin/env python3
"""PreToolUse / BeforeTool hook: gates `gh pr create` / `gh issue create` on a recent `cross-review`."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from typing import Any, Dict, List, Tuple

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
import wbverify

FAIL_OPEN = False
ENV_ASSIGN_RX = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
FORBIDDEN_ENV_KEYS = (
    "GH_REPO", "GITHUB_REPO", "GH_HOST", "GH_CONFIG_DIR",
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_NAMESPACE",
    "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
)
FORBIDDEN_ENV_PREFIXES = ("GIT_CONFIG_", "GIT_ALTERNATE_", "GIT_OBJECT_")
ALLOWED_INLINE_ENV_KEYS = frozenset((
    "REVIEW_SKIP", "GH_PROMPT_DISABLED", "NO_COLOR", "CLICOLOR", "TERM", "LC_ALL", "LANG", "TZ",
))
GH_GLOBAL_VALUE_FLAGS = ("-R", "--repo", "--hostname")
EXEC_WRAPPERS = ("command", "env", "builtin", "nohup", "exec", "sudo", "nice", "stdbuf", "timeout", "time")
NESTED_SHELLS = ("sh", "bash", "dash", "zsh", "ksh", "eval", "python", "python3", "perl", "ruby")
EMBEDDED_GH_CREATE_RX = re.compile(r"\bgh\b.*\b(?:pr|issue)\b.*\bcreate\b", re.DOTALL)
EMBEDDED_DYNAMIC_GH_RX = re.compile(
    r"\bgh\s+(?:(?:-[^\s$]+\s+)*(?:\$|--[^\s=]*=\$|-R\$)|(?:-[^\s$]+\s+)*(?:pr|issue)\s+(?:-[^\s$]+\s+)*\$)"
)


def _tokenize_posix_shell(cmd: str) -> Dict[str, Any]:
    """Tokenize POSIX shell syntax, distinguishing quoted vs unquoted variable expansions, literals, operators, and redirections."""
    tokens: List[Tuple[str, str, bool, bool]] = []
    buf: List[str] = []
    in_word = False
    word_quoted = False
    word_qvar = False
    word_uvar = False
    has_cmd_subst = False
    parse_error = False
    n = len(cmd)
    i = 0

    def _flush_word() -> None:
        nonlocal in_word, word_quoted, word_qvar, word_uvar
        if in_word:
            tokens.append(("WORD", "".join(buf), word_qvar, word_uvar))
            buf.clear()
            in_word = False
            word_quoted = False
            word_qvar = False
            word_uvar = False

    def _consume_io_number_or_flush() -> None:
        nonlocal in_word, word_quoted, word_qvar, word_uvar
        if in_word and not word_quoted and not word_qvar and not word_uvar and "".join(buf).isdigit():
            buf.clear()
            in_word = False
            word_quoted = False
            word_qvar = False
            word_uvar = False
        else:
            _flush_word()

    while i < n:
        ch = cmd[i]
        if ch in (" ", "\t", "\r"):
            _flush_word()
            i += 1
            continue
        if ch == "\n":
            _flush_word()
            tokens.append(("OP", "\n", False, False))
            i += 1
            continue
        if ch == "#" and not in_word:
            while i < n and cmd[i] != "\n":
                i += 1
            continue
        if ch == "\\":
            if i + 1 < n and cmd[i + 1] == "\n":
                i += 2
                continue
            in_word = True
            word_quoted = True
            if i + 1 < n:
                buf.append(cmd[i + 1])
                i += 2
            else:
                parse_error = True
                i += 1
            continue
        if ch == "'":
            in_word = True
            word_quoted = True
            i += 1
            end = cmd.find("'", i)
            if end == -1:
                parse_error = True
                buf.append(cmd[i:])
                break
            buf.append(cmd[i:end])
            i = end + 1
            continue
        if ch == '"':
            in_word = True
            word_quoted = True
            i += 1
            closed = False
            while i < n:
                dch = cmd[i]
                if dch == '"':
                    closed = True
                    i += 1
                    break
                if dch == "\\":
                    if i + 1 < n:
                        nxt = cmd[i + 1]
                        if nxt == "\n":
                            i += 2
                            continue
                        if nxt in ('"', "\\", "$", "`"):
                            buf.append(nxt)
                            i += 2
                            continue
                    buf.append(dch)
                    i += 1
                    continue
                if dch == "`":
                    has_cmd_subst = True
                elif dch == "$" and i + 1 < n:
                    nxt = cmd[i + 1]
                    if nxt == "(":
                        has_cmd_subst = True
                    elif nxt in ("@", "*"):
                        word_uvar = True
                    elif nxt == "{":
                        rb = cmd.find("}", i + 2)
                        if rb == -1:
                            parse_error = True
                            word_uvar = True
                        else:
                            inner = cmd[i + 2:rb]
                            if not inner or inner[0] in ("@", "*") or "[@]" in inner or "[*]" in inner:
                                word_uvar = True
                            else:
                                word_qvar = True
                    elif nxt.isalpha() or nxt in "_#?$!-0123456789":
                        word_qvar = True
                buf.append(dch)
                i += 1
            if not closed:
                parse_error = True
            continue
        two = cmd[i:i + 2]
        if two in ("&&", "||"):
            _flush_word()
            tokens.append(("OP", two, False, False))
            i += 2
            continue
        if two in (">>", "<<", ">&", "<&", "<>", ">|"):
            _consume_io_number_or_flush()
            tokens.append(("REDIR", two, False, False))
            i += 2
            continue
        if two in ("<(", ">("):
            has_cmd_subst = True
            _flush_word()
            tokens.append(("OP", two, False, False))
            i += 2
            continue
        if ch in (";", "|", "&", "(", ")"):
            _flush_word()
            tokens.append(("OP", ch, False, False))
            i += 1
            continue
        if ch in ("<", ">"):
            _consume_io_number_or_flush()
            if cmd[i:i + 2] in (">&", "<&", ">>", "<<", "<>", ">|"):
                tokens.append(("REDIR", cmd[i:i + 2], False, False))
                i += 2
            else:
                tokens.append(("REDIR", ch, False, False))
                i += 1
            continue
        if ch == "`":
            has_cmd_subst = True
            in_word = True
            buf.append(ch)
            i += 1
            continue
        if ch == "$":
            in_word = True
            if i + 1 < n:
                nxt = cmd[i + 1]
                if nxt == "(":
                    has_cmd_subst = True
                elif nxt == "{" or nxt.isalpha() or nxt in "_@*#?$!-0123456789":
                    word_uvar = True
            buf.append(ch)
            i += 1
            continue
        in_word = True
        buf.append(ch)
        i += 1

    _flush_word()
    return {
        "tokens": tokens,
        "parse_error": parse_error,
        "has_cmd_subst": has_cmd_subst,
    }


def _analyze_gh_create_command(cmd: str) -> Dict[str, Any]:
    """Identify any `gh pr create` / `gh issue create` invocation across shell tokens and enforce syntax rules."""
    lex = _tokenize_posix_shell(cmd)
    tokens: List[Tuple[str, str, bool, bool]] = lex["tokens"]
    has_redirection = any(k == "REDIR" for k, _t, _qv, _uv in tokens)
    has_operator = any(k == "OP" and t != "\n" for k, t, _qv, _uv in tokens)

    segments: List[List[Tuple[str, bool, bool]]] = []
    cur_seg: List[Tuple[str, bool, bool]] = []
    skip_redir_target = False
    for kind, text, qvar, uvar in tokens:
        if kind == "REDIR":
            skip_redir_target = True
            continue
        if kind == "OP":
            skip_redir_target = False
            if cur_seg:
                segments.append(cur_seg)
                cur_seg = []
            if text in ("(", ")"):
                has_operator = True
        elif kind == "WORD":
            if skip_redir_target:
                skip_redir_target = False
                continue
            cur_seg.append((text, qvar, uvar))
    if cur_seg:
        segments.append(cur_seg)

    all_words: List[Tuple[str, bool, bool]] = [
        (txt, qv, uv) for kind, txt, qv, uv in tokens if kind == "WORD"
    ]
    if any(txt in ("{", "}", "!") for txt, _qv, _uv in all_words):
        has_operator = True

    gated_segments: List[Dict[str, Any]] = []
    nested_shell_gated = False
    wrapped_gated = False
    dynamic_gh_subcmd = False

    def _tokens_contain_gh_create(word_items: List[Tuple[str, bool, bool]], check_embedded: bool = True) -> bool:
        seen_gh = False
        sub_topic = ""
        skip_global_val = False
        for wtxt, qv, uv in word_items:
            has_var = qv or uv or ("$" in wtxt)
            if check_embedded:
                probe = re.sub(r"""['"\\]""", "", wtxt)
                if (
                    EMBEDDED_GH_CREATE_RX.search(wtxt)
                    or EMBEDDED_GH_CREATE_RX.search(probe)
                    or EMBEDDED_DYNAMIC_GH_RX.search(probe)
                ):
                    return True
            bname = os.path.basename(wtxt)
            if not seen_gh:
                if bname == "gh":
                    seen_gh = True
                    sub_topic = ""
                    skip_global_val = False
                continue

            if skip_global_val:
                skip_global_val = False
                if has_var:
                    return True
                continue

            if not sub_topic:
                if has_var:
                    return True
                if wtxt in GH_GLOBAL_VALUE_FLAGS:
                    skip_global_val = True
                    continue
                if wtxt.startswith("-"):
                    continue
                sub_topic = wtxt
                if sub_topic not in ("pr", "issue"):
                    seen_gh = False
                continue

            if has_var:
                return True
            if wtxt in GH_GLOBAL_VALUE_FLAGS:
                skip_global_val = True
                continue
            if wtxt.startswith("-"):
                continue
            if wtxt == "create":
                return True
            seen_gh = False
        return False

    any_token_gh_create = any(_tokens_contain_gh_create(seg, check_embedded=False) for seg in segments)

    for seg in segments:
        env_map: Dict[str, str] = {}
        env_vars_used = False
        idx = 0
        while idx < len(seg):
            m_env = ENV_ASSIGN_RX.match(seg[idx][0])
            if not m_env:
                break
            env_map[m_env.group(1)] = m_env.group(2)
            if seg[idx][1] or seg[idx][2]:
                env_vars_used = True
            idx += 1
        words = seg[idx:]
        if not words:
            continue

        if os.path.basename(words[0][0]) in EXEC_WRAPPERS:
            if _tokens_contain_gh_create(words[1:]):
                wrapped_gated = True
            continue

        exe_base = os.path.basename(words[0][0])
        if exe_base in NESTED_SHELLS:
            for arg_txt, _qv, _uv in words[1:]:
                unquoted_probe = re.sub(r"""['"\\]""", "", arg_txt)
                if (
                    EMBEDDED_GH_CREATE_RX.search(arg_txt)
                    or EMBEDDED_GH_CREATE_RX.search(unquoted_probe)
                    or EMBEDDED_DYNAMIC_GH_RX.search(unquoted_probe)
                ):
                    nested_shell_gated = True
            continue
        if exe_base != "gh":
            continue

        repo_override = ""
        has_head_flag = False
        base_ref = ""
        flag_has_var = bool(words[0][1] or words[0][2])
        sub_topic = ""
        sub_topic_var = False
        sub_action = ""
        sub_action_var = False
        i = 1
        while i < len(words):
            w, qvar, uvar = words[i]
            any_var = qvar or uvar
            if not sub_topic:
                if w in GH_GLOBAL_VALUE_FLAGS:
                    if w in ("-R", "--repo"):
                        repo_override = words[i + 1][0] if i + 1 < len(words) else "<missing>"
                    i += 2
                    continue
                if w.startswith("--repo="):
                    repo_override = w.split("=", 1)[1] or "<empty>"
                    i += 1
                    continue
                if w.startswith("-R") and len(w) > 2:
                    repo_override = w[2:]
                    i += 1
                    continue
                if w.startswith("--hostname="):
                    i += 1
                    continue
                if w.startswith("-"):
                    if any_var:
                        flag_has_var = True
                    i += 1
                    continue
                sub_topic = w
                if any_var:
                    sub_topic_var = True
                    flag_has_var = True
                i += 1
                continue
            if not sub_action:
                if w in GH_GLOBAL_VALUE_FLAGS:
                    if any_var:
                        flag_has_var = True
                    if i + 1 < len(words):
                        if words[i + 1][1] or words[i + 1][2]:
                            flag_has_var = True
                        if w in ("-R", "--repo"):
                            repo_override = words[i + 1][0]
                    elif w in ("-R", "--repo"):
                        repo_override = "<missing>"
                    i += 2
                    continue
                if w.startswith("--repo="):
                    if any_var:
                        flag_has_var = True
                    repo_override = w.split("=", 1)[1] or "<empty>"
                    i += 1
                    continue
                if w.startswith("-R") and len(w) > 2:
                    if any_var:
                        flag_has_var = True
                    repo_override = w[2:]
                    i += 1
                    continue
                if w.startswith("--hostname="):
                    if any_var:
                        flag_has_var = True
                    i += 1
                    continue
                if w.startswith("-"):
                    if any_var:
                        flag_has_var = True
                    i += 1
                    continue
                sub_action = w
                if any_var:
                    sub_action_var = True
                    flag_has_var = True
                i += 1
                continue

            if w.startswith("-") and not w.startswith("--") and len(w) > 1:
                if uvar:
                    flag_has_var = True
                consumed_next = False
                for c_idx in range(1, len(w)):
                    ch = w[c_idx]
                    rem = w[c_idx + 1:]
                    if ch in ("d", "f", "w"):
                        if qvar:
                            flag_has_var = True
                        continue
                    if ch in ("t", "b"):
                        if not rem:
                            consumed_next = True
                            if i + 1 < len(words):
                                if words[i + 1][2]:
                                    flag_has_var = True
                            else:
                                flag_has_var = True
                        break
                    if ch == "H":
                        has_head_flag = True
                        if qvar:
                            flag_has_var = True
                        if not rem:
                            consumed_next = True
                            if i + 1 >= len(words) or words[i + 1][1] or words[i + 1][2]:
                                flag_has_var = True
                        break
                    if ch == "R":
                        if qvar:
                            flag_has_var = True
                        if rem:
                            repo_override = rem
                        else:
                            consumed_next = True
                            repo_override = words[i + 1][0] if i + 1 < len(words) else "<missing>"
                            if i + 1 >= len(words) or words[i + 1][1] or words[i + 1][2]:
                                flag_has_var = True
                        break
                    if ch == "B":
                        if qvar:
                            flag_has_var = True
                        if rem:
                            base_ref = rem
                        else:
                            consumed_next = True
                            if i + 1 < len(words):
                                base_ref = words[i + 1][0]
                                if words[i + 1][1] or words[i + 1][2]:
                                    flag_has_var = True
                            else:
                                flag_has_var = True
                        break
                    if ch in ("F", "T", "a", "m", "l", "p", "r"):
                        if qvar:
                            flag_has_var = True
                        if not rem:
                            consumed_next = True
                            if i + 1 >= len(words) or words[i + 1][1] or words[i + 1][2]:
                                flag_has_var = True
                        break
                    flag_has_var = True
                    break
                i += 2 if consumed_next else 1
                continue
            if w == "--":
                for rem_w, rem_qv, rem_uv in words[i + 1:]:
                    if rem_qv or rem_uv or ("$" in rem_w):
                        flag_has_var = True
                break
            if w in ("--title", "--body"):
                if any_var:
                    flag_has_var = True
                if i + 1 < len(words):
                    _val_txt, _val_qvar, val_uvar = words[i + 1]
                    if val_uvar:
                        flag_has_var = True
                else:
                    flag_has_var = True
                i += 2
                continue
            if w.startswith(("--title=", "--body=")):
                if uvar:
                    flag_has_var = True
                i += 1
                continue
            if any_var:
                flag_has_var = True
            if w == "--repo":
                repo_override = words[i + 1][0] if i + 1 < len(words) else "<missing>"
                if i + 1 >= len(words) or words[i + 1][1] or words[i + 1][2]:
                    flag_has_var = True
                i += 2
                continue
            if w.startswith("--repo="):
                repo_override = w.split("=", 1)[1] or "<empty>"
                i += 1
                continue
            if w == "--head" or w.startswith("--head="):
                has_head_flag = True
                i += 2 if w == "--head" else 1
                continue
            if w == "--base":
                if i + 1 < len(words):
                    base_ref = words[i + 1][0]
                    if words[i + 1][1] or words[i + 1][2]:
                        flag_has_var = True
                else:
                    flag_has_var = True
                i += 2
                continue
            if w.startswith("--base="):
                base_ref = w.split("=", 1)[1]
                i += 1
                continue
            if w in ("--assignee", "--body-file", "--label", "--milestone", "--project", "--recover", "--reviewer", "--template", "--hostname"):
                if i + 1 >= len(words) or words[i + 1][1] or words[i + 1][2]:
                    flag_has_var = True
                i += 2
                continue
            if w.startswith(("--assignee=", "--body-file=", "--label=", "--milestone=", "--project=", "--recover=", "--reviewer=", "--template=", "--hostname=")):
                i += 1
                continue
            if w in ("--draft", "--fill", "--fill-first", "--fill-verbose", "--no-maintainer-edit", "--web", "--dry-run"):
                i += 1
                continue
            if w.startswith("--"):
                flag_has_var = True
                i += 1
                continue
            i += 1

        if sub_topic_var or (sub_topic in ("pr", "issue") and sub_action_var):
            dynamic_gh_subcmd = True
        if sub_topic in ("pr", "issue") and sub_action == "create":
            gated_segments.append({
                "topic": sub_topic,
                "env_map": env_map,
                "env_vars_used": env_vars_used,
                "wrapped": False,
                "repo_override": repo_override,
                "has_head_flag": has_head_flag,
                "base_ref": base_ref,
                "flag_has_var": flag_has_var,
            })

    raw_suspicious = bool(
        (lex["parse_error"] or lex["has_cmd_subst"])
        and EMBEDDED_GH_CREATE_RX.search(re.sub(r"""['"\\]""", "", cmd))
    )
    ambiguous_gh_syntax = bool(any_token_gh_create and len(gated_segments) != 1)
    return {
        "gated": bool(gated_segments) or dynamic_gh_subcmd or ambiguous_gh_syntax or wrapped_gated or nested_shell_gated or raw_suspicious,
        "dynamic_gh_subcmd": dynamic_gh_subcmd,
        "ambiguous_gh_syntax": ambiguous_gh_syntax,
        "wrapped_gated": wrapped_gated,
        "nested_shell_gated": nested_shell_gated,
        "raw_suspicious": raw_suspicious,
        "parse_error": lex["parse_error"],
        "has_cmd_subst": lex["has_cmd_subst"],
        "has_redirection": has_redirection,
        "has_operator": has_operator,
        "total_segments": len(segments),
        "gated_segments": gated_segments,
    }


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
    info = _analyze_gh_create_command(cmd)
    if not info["gated"]:
        return None

    if (
        info["dynamic_gh_subcmd"]
        or info["ambiguous_gh_syntax"]
        or info["wrapped_gated"]
        or info["nested_shell_gated"]
        or info["raw_suspicious"]
        or info["parse_error"]
        or info["has_cmd_subst"]
        or info["has_redirection"]
        or info["has_operator"]
        or info["total_segments"] != 1
        or len(info["gated_segments"]) != 1
    ):
        return {
            "decision": "deny",
            "reason": (
                "Refusing wrapped, compound, nested-shell, redirected, command-substituted, or malformed `gh pr/issue create` command; "
                "run a single direct `gh pr create` command inside the reviewed repository working directory."
            ),
        }

    gseg = info["gated_segments"][0]
    if gseg["wrapped"] or gseg["flag_has_var"] or gseg["env_vars_used"]:
        return {
            "decision": "deny",
            "reason": "Refusing wrapped or variable-expanded `gh pr/issue create` invocation; pass literal flags directly to `gh`.",
        }

    skip_val = gseg["env_map"].get("REVIEW_SKIP", "").strip()
    if skip_val:
        return None

    disallowed_inline = [k for k in gseg["env_map"] if k not in ALLOWED_INLINE_ENV_KEYS]
    if disallowed_inline:
        return {
            "decision": "deny",
            "reason": (
                f"Refusing inline environment override(s) ({', '.join(sorted(disallowed_inline))}) on `gh {gseg['topic']} create`; "
                "run `gh` directly without inline Git/GitHub configuration overrides, or use `REVIEW_SKIP='<reason>'`."
            ),
        }

    forbidden_env = [
        k for k in os.environ
        if os.environ.get(k) and (k in FORBIDDEN_ENV_KEYS or k.startswith(FORBIDDEN_ENV_PREFIXES))
    ]
    is_pr = (gseg["topic"] == "pr")
    if is_pr and (forbidden_env or gseg["repo_override"] or gseg["has_head_flag"]):
        return {
            "decision": "deny",
            "reason": (
                "Cannot verify committed-range `cross-review --kind code` coverage when `-R/--repo`, `-H/--head`, "
                "or `GH_REPO`/`GIT_DIR` overrides are present (remote branch tips can diverge from local refs). "
                "Run `gh pr create` directly from the reviewed branch checkout without `--head`/`--repo`, or use `REVIEW_SKIP='<reason>'`."
            ),
        }

    cfg = wbconf.load()
    ttl = float(cfg.get("review_ttl_minutes") or 45)
    raw_cwd = event.get("cwd")
    cwd = raw_cwd.strip() if isinstance(raw_cwd, str) else ""
    if is_pr and event.get("cwd_present") and not cwd:
        return {
            "decision": "deny",
            "reason": "Hook event provided an empty or untrusted working directory (`cwd`); cannot verify PR review coverage.",
        }
    if cwd and is_pr:
        if not os.path.isdir(cwd):
            return {"decision": "deny", "reason": f"Working directory {cwd!r} does not exist; cannot verify PR review coverage."}
        common_dir = wbconf.git_common_dir(cwd)
        if not common_dir:
            return {"decision": "deny", "reason": f"Working directory {cwd!r} is not a Git repository; cannot verify PR review coverage."}
        git_env = dict(os.environ, GIT_NO_REPLACE_OBJECTS="1")
        for k in wbconf._GIT_CONTEXT_ENV_KEYS:
            git_env.pop(k, None)
        try:
            hr = subprocess.run(
                ["git", "--no-replace-objects", "-C", cwd, "rev-parse", "--verify", "--quiet", "HEAD^{commit}"],
                capture_output=True, text=True, env=git_env, timeout=2.0,
            )
            head_oid = hr.stdout.strip() if hr.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            head_oid = ""
        try:
            rem_r = subprocess.run(
                ["git", "--no-replace-objects", "-C", cwd, "remote"],
                capture_output=True, text=True, env=git_env, timeout=2.0,
            )
            remotes = [ln.strip() for ln in rem_r.stdout.splitlines() if ln.strip()] if rem_r.returncode == 0 else []
        except (OSError, subprocess.SubprocessError):
            remotes = []

        base_remote = "origin"
        if len(remotes) > 1:
            base_remotes: List[str] = []
            try:
                ghr = subprocess.run(
                    ["git", "--no-replace-objects", "-C", cwd, "config", "--get-regexp", r"^remote\..*\.gh-resolved$"],
                    capture_output=True, text=True, env=git_env, timeout=2.0,
                )
                if ghr.returncode == 0:
                    for ln in ghr.stdout.splitlines():
                        parts_r = ln.strip().split(None, 1)
                        if len(parts_r) == 2 and parts_r[1].strip() == "base":
                            m_rn = re.match(r"^remote\.(.+)\.gh-resolved$", parts_r[0])
                            if m_rn and m_rn.group(1) in remotes:
                                base_remotes.append(m_rn.group(1))
            except (OSError, subprocess.SubprocessError):
                pass
            if len(base_remotes) == 1:
                base_remote = base_remotes[0]
            else:
                return {
                    "decision": "deny",
                    "reason": (
                        f"Multiple Git remotes detected ({', '.join(remotes)}) without a single `remote.<name>.gh-resolved=base`; "
                        "cannot unambiguously verify which upstream repository `gh pr create` targets."
                    ),
                }
        elif len(remotes) == 1:
            base_remote = remotes[0]

        cur_br = ""
        try:
            cbr = subprocess.run(
                ["git", "--no-replace-objects", "-C", cwd, "symbolic-ref", "--quiet", "--short", "HEAD"],
                capture_output=True, text=True, env=git_env, timeout=2.0,
            )
            cur_br = cbr.stdout.strip() if cbr.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            cur_br = ""
        if not cur_br:
            return {
                "decision": "deny",
                "reason": "Cannot verify remote PR head from a detached HEAD checkout; switch to your reviewed branch before running `gh pr create`.",
            }

        def _get_git_cfg(cfg_key: str) -> str:
            try:
                cr = subprocess.run(
                    ["git", "--no-replace-objects", "-C", cwd, "config", "--get", cfg_key],
                    capture_output=True, text=True, env=git_env, timeout=2.0,
                )
                return cr.stdout.strip() if cr.returncode == 0 else ""
            except (OSError, subprocess.SubprocessError):
                return ""

        def _query_remote_urls(rem_name: str) -> Tuple[Optional[List[str]], str]:
            urls: List[str] = []
            for extra_f in ([], ["--push"]):
                try:
                    ur = subprocess.run(
                        ["git", "--no-replace-objects", "-C", cwd, "remote", "get-url"] + extra_f + ["--all", rem_name],
                        capture_output=True, text=True, env=git_env, timeout=2.0,
                    )
                    u_list = [ln.strip() for ln in ur.stdout.splitlines() if ln.strip()] if ur.returncode == 0 else []
                except (OSError, subprocess.SubprocessError):
                    u_list = []
                if not u_list:
                    return None, f"Cannot resolve URL for remote `{rem_name}`; configure remote URL or use `REVIEW_SKIP='<reason>'`."
                if len(set(u_list)) > 1:
                    return None, f"Remote `{rem_name}` configures multiple distinct push/fetch URLs; cannot unambiguously verify PR head."
                if u_list[0] not in urls:
                    urls.append(u_list[0])
            return urls, ""

        if not remotes:
            return {"decision": "deny", "reason": "No Git remotes configured; cannot verify PR head or base branch."}

        track_remote = _get_git_cfg(f"branch.{cur_br}.remote")
        track_merge = _get_git_cfg(f"branch.{cur_br}.merge")
        push_default = _get_git_cfg("push.default")
        push_rem_override = _get_git_cfg(f"branch.{cur_br}.pushRemote") or _get_git_cfg("remote.pushDefault")
        if push_rem_override and push_rem_override not in remotes:
            return {"decision": "deny", "reason": f"Configured push remote `{push_rem_override}` is not a valid Git remote."}
        if track_remote and track_remote not in remotes and track_remote != ".":
            return {"decision": "deny", "reason": f"Configured tracking remote `{track_remote}` is not a valid Git remote."}

        cand_head_branches = [cur_br]
        if track_merge.startswith("refs/heads/"):
            tm_short = track_merge[len("refs/heads/"):]
            if push_default in ("upstream", "tracking") and tm_short not in cand_head_branches:
                cand_head_branches.append(tm_short)

        # Verify `refs/heads/<cand>` across EVERY remote (fetch + push URLs) so fork/upstream collisions or divergent remote tips NEVER slip through!
        published_matches: List[Tuple[str, str]] = []
        for rem_chk in remotes:
            r_urls, r_uerr = _query_remote_urls(rem_chk)
            if r_urls is None:
                return {"decision": "deny", "reason": r_uerr}
            for cand_hb in cand_head_branches:
                seen_on_urls: List[bool] = []
                for rq_url in r_urls:
                    try:
                        lsr = subprocess.run(
                            ["git", "--no-replace-objects", "-C", cwd, "ls-remote", "--", rq_url, f"refs/heads/{cand_hb}"],
                            capture_output=True, text=True, env=git_env, timeout=3.0,
                        )
                    except (OSError, subprocess.SubprocessError) as exc:
                        err_kind = "timed out" if isinstance(exc, subprocess.TimeoutExpired) else type(exc).__name__
                        return {
                            "decision": "deny",
                            "reason": f"Cannot verify remote PR head `{rem_chk}/{cand_hb}` ({err_kind}); verify remote connectivity or use `REVIEW_SKIP='<reason>'`.",
                        }
                    if lsr.returncode != 0:
                        return {
                            "decision": "deny",
                            "reason": f"Cannot verify remote PR head `{rem_chk}/{cand_hb}` (git ls-remote exit {lsr.returncode}); verify remote connectivity or use `REVIEW_SKIP='<reason>'`.",
                        }
                    found_u = False
                    for ls_ln in lsr.stdout.splitlines():
                        clean_ls = ls_ln.rstrip("\r\n")
                        if "\t" not in clean_ls:
                            continue
                        oid_ls, ref_ls = clean_ls.split("\t", 1)
                        if ref_ls == f"refs/heads/{cand_hb}":
                            found_u = True
                            rem_head_oid = oid_ls.strip()
                            if rem_head_oid != head_oid:
                                return {
                                    "decision": "deny",
                                    "reason": (
                                        f"Remote branch `{rem_chk}/{cand_hb}` ({rem_head_oid[:12]}) diverges from "
                                        f"local HEAD ({(head_oid or '?')[:12]}), so `gh pr create` could open a PR for unreviewed remote commits. "
                                        "Push your reviewed local HEAD first."
                                    ),
                                }
                    seen_on_urls.append(found_u)
                if len(set(seen_on_urls)) > 1:
                    return {
                        "decision": "deny",
                        "reason": f"Remote `{rem_chk}` fetch and push URLs disagree on `refs/heads/{cand_hb}`; push reviewed HEAD first.",
                    }
                if seen_on_urls and seen_on_urls[0]:
                    published_matches.append((rem_chk, cand_hb))

        base_oid = ""
        resolved_base_ref = ""
        rem_prefix = f"refs/remotes/{base_remote}/"
        if gseg["base_ref"]:
            bshort = gseg["base_ref"]
            if bshort.startswith("refs/heads/"):
                bshort = bshort[len("refs/heads/"):]
            resolved_base_ref = f"{rem_prefix}{bshort}"
        else:
            gh_mb = ""
            if cur_br:
                try:
                    mb_cfg = subprocess.run(
                        ["git", "--no-replace-objects", "-C", cwd, "config", "--get", f"branch.{cur_br}.gh-merge-base"],
                        capture_output=True, text=True, env=git_env, timeout=2.0,
                    )
                    gh_mb = mb_cfg.stdout.strip() if mb_cfg.returncode == 0 else ""
                except (OSError, subprocess.SubprocessError):
                    gh_mb = ""
            if gh_mb:
                bshort = gh_mb[len("refs/heads/"):] if gh_mb.startswith("refs/heads/") else gh_mb
                resolved_base_ref = f"{rem_prefix}{bshort}"
            else:
                live_def_br = ""
                try:
                    lsr_sym = subprocess.run(
                        ["git", "--no-replace-objects", "-C", cwd, "ls-remote", "--symref", "--", base_remote, "HEAD"],
                        capture_output=True, text=True, env=git_env, timeout=3.0,
                    )
                    if lsr_sym.returncode == 0:
                        for sym_ln in lsr_sym.stdout.splitlines():
                            clean_sym = sym_ln.rstrip("\r\n")
                            if "\t" in clean_sym:
                                sym_left, sym_right = clean_sym.split("\t", 1)
                                if sym_right == "HEAD" and sym_left.startswith("ref: refs/heads/"):
                                    live_def_br = sym_left[len("ref: refs/heads/"):]
                                    break
                except (OSError, subprocess.SubprocessError):
                    live_def_br = ""
                if live_def_br:
                    live_cand = f"{rem_prefix}{live_def_br}"
                    local_ohead = ""
                    try:
                        ohead = subprocess.run(
                            ["git", "--no-replace-objects", "-C", cwd, "symbolic-ref", "--quiet", f"{rem_prefix}HEAD"],
                            capture_output=True, text=True, env=git_env, timeout=2.0,
                        )
                        if ohead.returncode == 0 and ohead.stdout.strip().startswith(rem_prefix):
                            local_ohead = ohead.stdout.strip()
                    except (OSError, subprocess.SubprocessError):
                        local_ohead = ""
                    if local_ohead:
                        if local_ohead != live_cand:
                            return {
                                "decision": "deny",
                                "reason": (
                                    f"Local `{rem_prefix}HEAD` (`{local_ohead}`) disagrees with live remote default branch "
                                    f"`{base_remote}/{live_def_br}`; run `git remote set-head {base_remote} -a` or pass explicit `--base <branch>`."
                                ),
                            }
                        resolved_base_ref = live_cand
                    else:
                        try:
                            fer = subprocess.run(
                                ["git", "--no-replace-objects", "-C", cwd, "for-each-ref", "--format=%(refname)", f"refs/remotes/{base_remote}"],
                                capture_output=True, text=True, env=git_env, timeout=2.0,
                            )
                            rem_refs = {ln.strip() for ln in fer.stdout.splitlines() if ln.strip()} if fer.returncode == 0 else set()
                        except (OSError, subprocess.SubprocessError):
                            rem_refs = set()
                        trunks = [
                            r for r in (f"{rem_prefix}main", f"{rem_prefix}master", f"{rem_prefix}develop", f"{rem_prefix}trunk")
                            if r in rem_refs
                        ]
                        if len(trunks) == 1 and trunks[0] == live_cand and trunks[0] in (f"{rem_prefix}main", f"{rem_prefix}master"):
                            resolved_base_ref = live_cand
                        else:
                            return {
                                "decision": "deny",
                                "reason": (
                                    f"Cannot unambiguously determine default remote PR base branch on {base_remote!r} "
                                    f"(live HEAD is `{live_def_br}`, local `{rem_prefix}HEAD` unset); pass explicit `--base <branch>`."
                                ),
                            }
                else:
                    return {
                        "decision": "deny",
                        "reason": (
                            f"Cannot determine live default PR base branch on {base_remote!r} via `git ls-remote --symref`; "
                            "pass explicit `--base <branch>` to `gh pr create` matching your `cross-review --kind code` base."
                        ),
                    }

        if head_oid and resolved_base_ref:
            base_br_short = (
                resolved_base_ref[len(rem_prefix):]
                if resolved_base_ref.startswith(rem_prefix)
                else resolved_base_ref
            )
            if not published_matches and cur_br == base_br_short:
                return {
                    "decision": "deny",
                    "reason": f"Current branch `{cur_br}` matches PR base branch `{base_br_short}` and has no distinct published PR head.",
                }
            if track_merge.startswith("refs/heads/"):
                tm_short = track_merge[len("refs/heads/"):]
                if tm_short not in (cur_br, base_br_short):
                    return {
                        "decision": "deny",
                        "reason": (
                            f"Branch `{cur_br}` tracks custom non-base remote ref `{track_merge}`; align branch tracking "
                            f"(`git push -u <remote> {cur_br}`) before running `gh pr create`."
                        ),
                    }
            try:
                lsr_b = subprocess.run(
                    ["git", "--no-replace-objects", "-C", cwd, "ls-remote", "--", base_remote, f"refs/heads/{base_br_short}"],
                    capture_output=True, text=True, env=git_env, timeout=3.0,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                err_kind = "timed out" if isinstance(exc, subprocess.TimeoutExpired) else type(exc).__name__
                return {
                    "decision": "deny",
                    "reason": f"Cannot verify remote PR base `{base_remote}/{base_br_short}` ({err_kind}); verify remote connectivity or use `REVIEW_SKIP='<reason>'`.",
                }
            if lsr_b.returncode != 0:
                return {
                    "decision": "deny",
                    "reason": f"Cannot verify remote PR base `{base_remote}/{base_br_short}` (git ls-remote exit {lsr_b.returncode}); verify remote connectivity or use `REVIEW_SKIP='<reason>'`.",
                }
            live_base_oid = ""
            for lb_ln in lsr_b.stdout.splitlines():
                clean_lb = lb_ln.rstrip("\r\n")
                if "\t" not in clean_lb:
                    continue
                oid_lb, ref_lb = clean_lb.split("\t", 1)
                if ref_lb == f"refs/heads/{base_br_short}":
                    live_base_oid = oid_lb.strip()
                    break
            if not live_base_oid:
                return {
                    "decision": "deny",
                    "reason": f"Remote PR base branch `{base_remote}/{base_br_short}` does not exist on {base_remote!r}; pass an existing `--base <branch>`.",
                }
            try:
                br = subprocess.run(
                    ["git", "--no-replace-objects", "-C", cwd, "rev-parse", "--verify", "--quiet", f"{resolved_base_ref}^{{commit}}"],
                    capture_output=True, text=True, env=git_env, timeout=2.0,
                )
                local_track_oid = br.stdout.strip() if br.returncode == 0 else ""
                if not local_track_oid or local_track_oid != live_base_oid:
                    return {
                        "decision": "deny",
                        "reason": (
                            f"Local tracking ref `{resolved_base_ref}` ({(local_track_oid or 'missing')[:12]}) is out of sync with "
                            f"live remote `{base_remote}/{base_br_short}` ({live_base_oid[:12]}). "
                            f"Run `git fetch {base_remote}` and re-verify `cross-review --kind code` against `{base_remote}/{base_br_short}...HEAD`."
                        ),
                    }
                mbr = subprocess.run(
                    ["git", "--no-replace-objects", "-C", cwd, "merge-base", live_base_oid, head_oid],
                    capture_output=True, text=True, env=git_env, timeout=2.0,
                )
                if mbr.returncode == 0 and mbr.stdout.strip():
                    base_oid = mbr.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                pass
        tree_oid = wbverify.resolve_tree_oid(cwd, head_oid or "HEAD", timeout=2.0) if head_oid else None
        if (
            tree_oid
            and head_oid
            and base_oid
            and base_oid != head_oid
            and wbconf.has_authorizing_code_review(
                common_dir, tree_oid, ttl_minutes=ttl, base_oid=base_oid, target_commit_oid=head_oid,
            )
        ):
            return None
        suggest_base = (
            resolved_base_ref[len("refs/remotes/"):]
            if resolved_base_ref.startswith("refs/remotes/")
            else (resolved_base_ref or f"{base_remote}/main")
        )
        return {
            "decision": "deny",
            "reason": (
                f"No authorizing `cross-review --kind code` marker covers HEAD ({(head_oid or '?')[:12]}) "
                f"from merge-base ({(base_oid or '?')[:12]}) within {int(ttl)} minutes. "
                f"Run `cross-review --kind code --goal '...' --repo . --diff {suggest_base}...HEAD` "
                f"(Verdict: OK or Round-2 0-Blocker pass), or prefix with `REVIEW_SKIP='<reason>'`."
            ),
        }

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
