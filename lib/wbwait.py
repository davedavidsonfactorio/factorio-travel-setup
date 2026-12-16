"""Bounded-wait detector for shell and Monitor tool calls (fast, lazy-compiled regexes)."""
from __future__ import annotations

import re
from typing import Optional

MAX_CHARS = 20000
LONG_SLEEP = 20  # seconds
TRIGGERS = ("sleep", "while", "until", "watch", "tail", "inotifywait", "for")

HELPER = "`wait-for --timeout <min> -- <read-only check>` in the background"


class _Lazy:
    def __init__(self, pattern: str, flags: int = 0) -> None:
        self._args = (pattern, flags)

    def __getattr__(self, name: str):
        attr = getattr(re.compile(*self._args), name)
        setattr(self, name, attr)
        return attr


_POS = r'''(?:^|[;&|(){}`\x0a]|\bdo\b|\bthen\b|\belse\b|(?:\s-c|\beval)\s+['"])\s*'''
_SLEEPWORD = r"(?:(?:/\S*/)?(?:command|exec|nohup|nice|env|time)\s+(?:(?:-\S+|\w+=\S*)\s+)*)*(?:/\S*/)?sleep"
_SLEEP = _Lazy(_POS + _SLEEPWORD + r"\s+(\d+(?:\.\d+)?)([smhd]?)(?![\w.])")
_LOOP = _Lazy(_POS + r"(while|until)\s+([^\x0a;]*?)\s*(?:;|\x0a)\s*do\b")
_CFOR_FOREVER = _Lazy(_POS + r"for\s*\(\(\s*[^;)]*;\s*(?:1\s*)?;[^)]*\)\)\s*(?:[;\x0a]\s*)?do\b")
_FOREVER = _Lazy(r"^(?:true|:|\[\s*1\s*\]|1)$|^false$")
_READS = _Lazy(r"^(?:\w+=\S*\s+)*read\b")
_ANY_SLEEP = _Lazy(_POS + _SLEEPWORD + r"\s")
_WATCH_CMD = _Lazy(_POS + r"watch\s")
_STREAM = _Lazy(r"\btail\s+(?:-\w*[fF]\w*|--follow)\b|\binotifywait\b[^\x0a|;&]*\s(?:-m|--monitor)\b")
_HEREDOC = _Lazy(r'''([^\x0a]*?)<<-?\s*(['"]?)([A-Za-z_][A-Za-z0-9_]*)\2([^\x0a]*)\x0a(.*?)\x0a[ \t]*\3[ \t]*(?=\x0a|$)''', re.S)
_OPEN_HEREDOC = _Lazy(r'''([^\x0a]*?)<<-?\s*(['"]?)[A-Za-z_][A-Za-z0-9_]*\2([^\x0a]*)\x0a.*''', re.S)
_DATA_HEREDOC_CMD = _Lazy(r'''^(?:(?:\w+=\S*\s+)*)(?:(?:/\S*/)?(?:cat|tee)\b|(?:\d*)>>?\s*\S)''')
_EXEC_HEREDOC_CMD = _Lazy(
    r'''\b(?:sh|bash|zsh|dash|ksh|fish|ssh|docker|podman|kubectl|tmux|screen|eval|source|python[0-9.]*|lua[0-9.]*|node|perl|ruby|expect)\b'''
)
_DEADLINE = _Lazy(
    r'''(?:^|[\s;&|(`'"])g?timeout\s+(?:-\S+\s+)*\d'''
    r"|\bSECONDS\b|date\s+\+%s|\bdeadline\b|--timeout[=\s]"
    r"|\(\([^)]*[<>]"
    r"|\bseq\s+\d|\{\d+\.\.\d+\}"
    r"|\bmax_?(?:tries|attempts|wait)\b|\b(?:tries|attempts|retries)\b",
    re.I,
)
_CMP = _Lazy(r"\s-(?:lt|le|gt|ge)\s")


def _seconds(n: str, unit: str) -> float:
    return float(n) * {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}[unit]


def _is_data_only_heredoc(prefix: str, suffix: str) -> bool:
    """True only when the heredoc writes data (e.g. `cat <<EOF > file`, `tee file <<EOF`) rather than executing."""
    seg = re.split(r"[;&|]", prefix)[-1].strip()
    # Reject pipes, chaining, command substitution, or process substitution (e.g. `tee >(bash) <<EOF`)
    if any(tok in suffix for tok in ("|", ";", "&", "$(", "`", ">(", "<(")):
        return False
    if any(tok in seg for tok in ("$(", "`", ">(", "<(")):
        return False
    # Only allow leading `cat`, `tee`, or bare file redirection (not `bash`, `ssh`, `python`, etc.)
    if not _DATA_HEREDOC_CMD.match(seg):
        return False
    # Reject if an executor appears as the command before `cat`/`tee` or in args (ignoring `.sh`/`.lua`/`.py` extensions)
    first_tok = seg.split()[0].rsplit("/", 1)[-1] if seg.split() else ""
    if _EXEC_HEREDOC_CMD.fullmatch(first_tok):
        return False
    return True


def _strip_heredocs(cmd: str) -> str:
    if "<<" not in cmd:
        return cmd

    def _repl_closed(m: re.Match) -> str:
        if _is_data_only_heredoc(m.group(1), m.group(4)):
            return m.group(1) + " " + m.group(4)
        return m.group(0)

    def _repl_open(m: re.Match) -> str:
        if _is_data_only_heredoc(m.group(1), m.group(3)):
            return m.group(1) + " " + m.group(3)
        return m.group(0)

    stripped = _HEREDOC.sub(_repl_closed, cmd)
    return _OPEN_HEREDOC.sub(_repl_open, stripped)


def _has_deadline(text: str) -> bool:
    if _DEADLINE.search(text):
        return True
    for m in _CMP.finditer(text):
        words = text[max(0, m.start() - 200):m.start()].split()[-2:]
        w = words[-1] if words else ""
        if w[:1] in ("$", '"', "'") or w[:1].isdigit() or w[-1:] in (")", "}", '"', "'"):
            return True
    return False


def decide(event: dict) -> Optional[str]:
    tool = event.get("tool")
    cmd = (event.get("command") or "")[:MAX_CHARS]
    if not cmd:
        return None
    if tool == "monitor":
        if not event.get("timeout_ms"):
            return f"Monitor without timeout_ms has no end. Set timeout_ms or use {HELPER}."
        return None
    if tool != "shell":
        return None
    low = cmd.lower()
    if not any(t in low for t in TRIGGERS):
        return None

    cmd = _strip_heredocs(cmd)
    low = cmd.lower()
    if not any(t in low for t in TRIGGERS):
        return None

    bg = bool(event.get("background"))
    if _WATCH_CMD.search(cmd) and not _has_deadline(cmd):
        return f"`watch` runs forever. Use {HELPER} instead."

    if _CFOR_FOREVER.search(cmd) and not _has_deadline(cmd):
        return f"Unbounded `for ((;;))` loop has no deadline. Use {HELPER}."

    for m in _LOOP.finditer(cmd):
        cond = m.group(2).strip()
        if _READS.match(cond):
            continue
        tail = cmd[m.end():]
        if (_FOREVER.match(cond) or _ANY_SLEEP.search(tail)) and not _has_deadline(cmd):
            return f"Polling `{m.group(1)}` loop has no deadline. Use {HELPER}."

    if not bg:
        for m in _SLEEP.finditer(cmd):
            secs = _seconds(m.group(1), m.group(2))
            if secs >= LONG_SLEEP:
                return f"Foreground `sleep {m.group(1)}{m.group(2)}` holds the turn idle. Use {HELPER}."

    if not bg and _STREAM.search(cmd) and not _has_deadline(cmd):
        return f"Streaming command (`tail -f` / `inotifywait -m`) without a timeout holds the turn. Wrap with `timeout` or use {HELPER}."

    return None
