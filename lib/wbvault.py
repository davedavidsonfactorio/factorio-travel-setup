"""Fenced-code-aware Vault Markdown parser, bloat detector, and crash-safe project compactor.

Stdlib only, Python 3.9+. Used by `bin/vault-compact`, `bin/vault-recall`, and `bin/wb-status`.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import datetime
import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

import wbconf
import wbclean

NL = chr(10)
BLOAT_MAX_BYTES = 25 * 1024
BLOAT_MAX_START_HERE_LINES = 45

_OPEN_FENCE_RX = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_H2_RX = re.compile(r"^## (?!#)(.+)$")
_START_HERE_H2_RX = re.compile(r"^##\s+Next session \(start here\)(?:\s|\(|$)", re.IGNORECASE)
_SUBHEAD_BLOCK_RX = re.compile(r"^### (?!#)(.*)$")
_TOP_BULLET_DATED_RX = re.compile(r"^-\s+(?:\*\*|__|`)*\s*(20\d\d-\d\d-\d\d)\b")
_ISO_DATE_RX = re.compile(r"\b(20\d\d-\d\d-\d\d)\b")


def _is_valid_iso_date(s: str) -> bool:
    try:
        datetime.date.fromisoformat(s)
        return True
    except ValueError:
        return False


def annotate_fences(lines: List[str]) -> Tuple[List[bool], bool]:
    """Return `(is_fenced_per_line, has_unclosed_fence)` tracking matching backtick & tilde fences."""
    is_fenced: List[bool] = []
    fence_char: Optional[str] = None
    fence_len = 0

    for raw in lines:
        ln = raw.rstrip("\r\n")
        if fence_char is None:
            m = _OPEN_FENCE_RX.match(ln)
            if m:
                seq, info = m.group(1), m.group(2)
                ch = seq[0]
                # CommonMark: backtick fence info string cannot contain backticks
                if not (ch == "`" and "`" in info):
                    fence_char = ch
                    fence_len = len(seq)
                    is_fenced.append(True)
                    continue
            is_fenced.append(False)
        else:
            is_fenced.append(True)
            close_rx = re.compile(rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}}\s*$")
            if close_rx.match(ln):
                fence_char = None
                fence_len = 0

    return is_fenced, (fence_char is not None)


def split_h2_sections(text: str) -> Tuple[List[str], List[Tuple[int, str, List[str]]], bool]:
    """Split Markdown into `(preamble_lines, [(lineno_1based, heading_line, body_lines), ...], unclosed_fence)`."""
    raw_lines = text.splitlines(keepends=True)
    is_fenced, unclosed = annotate_fences(raw_lines)

    preamble: List[str] = []
    sections: List[Tuple[int, str, List[str]]] = []
    cur_head: Optional[Tuple[int, str]] = None
    cur_body: List[str] = []

    for idx, (ln, fenced) in enumerate(zip(raw_lines, is_fenced)):
        stripped = ln.rstrip("\r\n")
        if not fenced and _H2_RX.match(stripped):
            if cur_head is not None:
                sections.append((cur_head[0], cur_head[1], cur_body))
            cur_head = (idx + 1, ln)
            cur_body = []
        else:
            if cur_head is None:
                preamble.append(ln)
            else:
                cur_body.append(ln)

    if cur_head is not None:
        sections.append((cur_head[0], cur_head[1], cur_body))

    return preamble, sections, unclosed


def extract_start_here_heading_and_body(text: str) -> Tuple[Optional[str], Optional[str]]:
    """Return `(heading_line, body_text)` of the first unfenced `## Next session (start here)` section."""
    _pre, sections, _unclosed = split_h2_sections(text)
    for _lineno, head, body in sections:
        clean_head = head.rstrip("\r\n")
        if _START_HERE_H2_RX.match(clean_head):
            return clean_head, "".join(body).strip(NL)
    return None, None


def extract_start_here_fenced(text: str) -> Optional[str]:
    """Return unfenced-split body of the first `## Next session (start here)` section, or None."""
    _head, body = extract_start_here_heading_and_body(text)
    return body


def project_bloat_info(
    path: str | Path,
    text: Optional[str] = None,
    max_sync_parse_bytes: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    p = Path(path)
    if p.name.endswith(" - History.md"):
        return None
    try:
        if text is None:
            st = p.stat()
            num_bytes = st.st_size
            if max_sync_parse_bytes is not None and num_bytes > max_sync_parse_bytes:
                if num_bytes > BLOAT_MAX_BYTES:
                    return {
                        "topic": p.stem,
                        "path": str(p),
                        "bytes": num_bytes,
                        "size_human": wbclean.format_bytes(num_bytes),
                        "start_here_lines": 0,
                        "lines_deferred": True,
                    }
                return None
            raw_bytes = p.read_bytes()
            num_bytes = len(raw_bytes)
            text = raw_bytes.decode("utf-8", errors="replace")
        else:
            num_bytes = len(text.encode("utf-8"))
    except OSError:
        return None

    sh_body = extract_start_here_fenced(text)
    sh_lines = len([ln for ln in sh_body.splitlines() if ln.strip()]) if sh_body else 0
    if num_bytes > BLOAT_MAX_BYTES or sh_lines > BLOAT_MAX_START_HERE_LINES:
        return {
            "topic": p.stem,
            "path": str(p),
            "bytes": num_bytes,
            "size_human": wbclean.format_bytes(num_bytes),
            "start_here_lines": sh_lines,
            "lines_deferred": False,
        }
    return None


def _parse_start_here_blocks(
    body_lines: List[str],
    base_lineno: int,
) -> Tuple[Optional[str], List[Tuple[str, str]], Optional[str]]:
    """Parse dated blocks inside `## Next session (start here)`.

    Returns `(style, [(iso_date, block_text), ...], ambiguity_error_or_none)`.
    """
    is_fenced, unclosed = annotate_fences(body_lines)
    if unclosed:
        return None, [], "unclosed code fence inside '## Next session (start here)'"

    style: Optional[str] = None
    blocks: List[Tuple[str, List[str]]] = []
    cur_date: Optional[str] = None
    cur_lines: List[str] = []

    for offset, (ln, fenced) in enumerate(zip(body_lines, is_fenced), 1):
        lineno = base_lineno + offset
        stripped = ln.rstrip("\r\n")

        if fenced:
            if cur_date is None:
                return None, [], f"line {lineno}: code fence appears before first dated block in '## Next session (start here)'"
            cur_lines.append(ln)
            continue

        if not stripped.strip():
            if cur_date is not None:
                cur_lines.append(ln)
            continue

        m_sub = _SUBHEAD_BLOCK_RX.match(stripped)
        m_bul = _TOP_BULLET_DATED_RX.match(stripped)

        if m_sub:
            if style == "bullet":
                return None, [], f"line {lineno}: mixed '###' subheading with dated list items in '## Next session (start here)'"
            dates = [d for d in _ISO_DATE_RX.findall(m_sub.group(1)) if _is_valid_iso_date(d)]
            if not dates:
                return None, [], f"line {lineno}: undated '###' subheading in '## Next session (start here)': {stripped[:80]!r}"
            style = "subheading"
            if cur_date is not None:
                blocks.append((cur_date, cur_lines))
            cur_date = dates[0]
            cur_lines = [ln]
            continue

        if m_bul:
            d_str = m_bul.group(1)
            if not _is_valid_iso_date(d_str):
                return None, [], f"line {lineno}: invalid ISO date {d_str!r}"
            if style == "subheading":
                # Inside a `### YYYY-MM-DD` subheading, bullets belong to that subheading
                assert cur_date is not None
                cur_lines.append(ln)
                continue
            style = "bullet"
            if cur_date is not None:
                blocks.append((cur_date, cur_lines))
            cur_date = d_str
            cur_lines = [ln]
            continue

        # Neither a `### YYYY-MM-DD` subheading nor a top-level dated bullet
        if cur_date is None:
            return None, [], f"line {lineno}: undated leading content in '## Next session (start here)': {stripped[:80]!r}"

        if style == "bullet":
            # In bullet mode, child lines MUST be indented (spaces or tab); any column-0 line is an undated top-level item!
            if not (stripped.startswith(" ") or stripped.startswith("\t")):
                return (
                    None,
                    [],
                    f"line {lineno}: undated top-level item in '## Next session (start here)': {stripped[:80]!r}",
                )
            cur_lines.append(ln)
        else:
            cur_lines.append(ln)

    if cur_date is not None:
        blocks.append((cur_date, cur_lines))

    if not blocks:
        return style, [], None

    normalized: List[Tuple[str, str]] = []
    for d_str, blines in blocks:
        raw_block = "".join(blines).strip(NL) + NL
        normalized.append((d_str, raw_block))

    # Chronological ambiguity check: must be ordered newest-first (`d[i] >= d[i+1]`)
    for i in range(len(normalized) - 1):
        if normalized[i][0] < normalized[i + 1][0]:
            return (
                None,
                [],
                f"chronological ambiguity in '## Next session (start here)': older date {normalized[i][0]} "
                f"appears above newer date {normalized[i + 1][0]}",
            )

    return style, normalized, None


def _sha256_optional_file(path: Path) -> Optional[str]:
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file():
        return "NON_REGULAR"
    return hashlib.sha256(path.read_bytes()).hexdigest()


class _ConcurrentVaultEditError(Exception):
    pass


def _write_fsync_replace(
    target: Path,
    data: bytes,
    default_mode: int = 0o600,
    expected_before_sha: str | None = "__UNSET__",
    extra_verify: Optional[Tuple[Path, Optional[str]]] = None,
    _mid_stage_hook: Optional[Callable[[], None]] = None,
) -> None:
    parent = target.parent
    mode = default_mode
    if target.exists() and not target.is_symlink():
        try:
            mode = target.lstat().st_mode & 0o777
        except OSError:
            mode = default_mode
    fd, tmp_s = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(parent))
    tmp = Path(tmp_s)
    try:
        try:
            os.fchmod(fd, 0o600)
            wbconf.write_all_bytes(fd, data)
            os.fsync(fd)
            os.fchmod(fd, mode)
        finally:
            os.close(fd)
        if _mid_stage_hook is not None:
            _mid_stage_hook()
        if expected_before_sha != "__UNSET__" and _sha256_optional_file(target) != expected_before_sha:
            raise _ConcurrentVaultEditError(f"{target.name} changed concurrently during staging")
        if extra_verify is not None and _sha256_optional_file(extra_verify[0]) != extra_verify[1]:
            raise _ConcurrentVaultEditError(f"{extra_verify[0].name} changed concurrently during staging")
        os.replace(tmp, target)
        wbconf.fsync_dir(parent, strict=True)
    finally:
        if os.path.lexists(tmp):
            tmp.unlink(missing_ok=True)


@contextmanager
def _hold_compact_lock(projects_dir: Path) -> Iterator[None]:
    lock_path = projects_dir / ".vault-compact.lock"
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def _resolve_topic_file(projects_dir: Path, topic: str) -> Optional[Path]:
    raw = (topic or "").strip()
    if not raw or "\x00" in raw or "/" in raw or "\\" in raw or raw in (".", ".."):
        return None
    clean = raw[:-3] if raw.endswith(".md") else raw
    if not clean or clean in (".", "..") or clean.endswith(" - History"):
        return None
    proj_real = os.path.realpath(projects_dir)
    direct = projects_dir / f"{clean}.md"
    if direct.is_file() and not direct.is_symlink():
        if os.path.realpath(direct).startswith(proj_real + os.sep):
            return direct
    low = clean.lower()
    for cand in sorted(projects_dir.glob("*.md")):
        if cand.name.endswith(" - History.md") or cand.is_symlink():
            continue
        if cand.stem.lower() == low and os.path.realpath(cand).startswith(proj_real + os.sep):
            return cand
    return None


def _existing_history_block_digests(existing_hist_text: Optional[str]) -> set:
    """Extract exact SHA-256 digests of parsed blocks already archived in `History.md`."""
    if not existing_hist_text or not existing_hist_text.strip():
        return set()
    _pre, sections, _unclosed = split_h2_sections(existing_hist_text)
    digests = set()
    for lineno, head, body in sections:
        if head.rstrip("\r\n").strip() == "## Archived Next-Session Blocks":
            _st, parsed_blocks, err = _parse_start_here_blocks(body, lineno)
            if not err and parsed_blocks:
                for _d, btxt in parsed_blocks:
                    digests.add(hashlib.sha256(btxt.strip().encode("utf-8")).hexdigest())
            else:
                # Fallback: exact blank-line-separated top-level blocks
                cur: List[str] = []
                for ln in body:
                    s = ln.rstrip("\r\n")
                    if (s.startswith("### ") or _TOP_BULLET_DATED_RX.match(s)) and cur:
                        chunk = "".join(cur).strip()
                        if chunk:
                            digests.add(hashlib.sha256(chunk.encode("utf-8")).hexdigest())
                        cur = [ln]
                    elif cur or s.strip():
                        cur.append(ln)
                if cur:
                    chunk = "".join(cur).strip()
                    if chunk:
                        digests.add(hashlib.sha256(chunk.encode("utf-8")).hexdigest())
    return digests


def _build_updated_history(
    topic_name: str,
    existing_hist_text: Optional[str],
    archived_blocks: List[Tuple[str, str]],
) -> Tuple[Optional[str], Optional[str]]:
    """Return `(updated_history_markdown, ambiguity_error_or_none)` using fence-aware H2 parsing."""
    header = f"# {topic_name} - History{NL}{NL}## Archived Next-Session Blocks{NL}"
    if existing_hist_text and existing_hist_text.strip():
        base_text = existing_hist_text
    else:
        base_text = header

    h_pre, h_sections, h_unclosed = split_h2_sections(base_text)
    if h_unclosed:
        return None, "unclosed Markdown code fence in existing History.md"

    arch_indices = [
        i for i, (_lno, head, _body) in enumerate(h_sections)
        if head.rstrip("\r\n").strip() == "## Archived Next-Session Blocks"
    ]
    if len(arch_indices) > 1:
        return None, "multiple '## Archived Next-Session Blocks' sections in History.md"

    seen_digests = _existing_history_block_digests(existing_hist_text)
    new_chunks: List[str] = []
    for _d_str, block_text in archived_blocks:
        probe = block_text.strip()
        if not probe:
            continue
        digest = hashlib.sha256(probe.encode("utf-8")).hexdigest()
        if digest not in seen_digests:
            seen_digests.add(digest)
            new_chunks.append(block_text.rstrip(NL))

    if not new_chunks:
        return (base_text if base_text.endswith(NL) else (base_text + NL)), None

    insertion = (NL + NL).join(new_chunks) + NL
    if len(arch_indices) == 1:
        target_i = arch_indices[0]
        rebuilt: List[str] = ["".join(h_pre)]
        for idx, (_lno, head, body) in enumerate(h_sections):
            rebuilt.append(head if head.endswith(NL) else (head + NL))
            if idx == target_i:
                existing_body = "".join(body).lstrip(NL)
                if existing_body.strip():
                    rebuilt.append(NL + insertion + NL + existing_body.rstrip(NL) + NL + NL)
                else:
                    rebuilt.append(NL + insertion + NL)
            else:
                rebuilt.append("".join(body))
        return "".join(rebuilt).rstrip(NL) + NL, None

    return base_text.rstrip(NL) + NL + NL + "## Archived Next-Session Blocks" + NL + NL + insertion, None


def compact_project(
    vault_dir: str | Path,
    topic: str,
    dry_run: bool = False,
    keep: int = 1,
    _before_write_hook: Optional[Callable[[], None]] = None,
    _after_history_write_hook: Optional[Callable[[], None]] = None,
    _mid_history_stage_hook: Optional[Callable[[], None]] = None,
    _mid_source_stage_hook: Optional[Callable[[], None]] = None,
) -> Tuple[int, str]:
    """Lockfile-serialized, fence-aware, directory-fsynced project compaction."""
    projects_dir = Path(os.path.expanduser(str(vault_dir))) / "Projects"
    if not projects_dir.is_dir() or projects_dir.is_symlink():
        return 2, f"vault-compact: missing Projects directory at {projects_dir}"

    lock_ctx = nullcontext() if dry_run else _hold_compact_lock(projects_dir)
    with lock_ctx:
        topic_path = _resolve_topic_file(projects_dir, topic)
        if topic_path is None:
            return 2, f"vault-compact: project page not found for {topic!r} in {projects_dir}"

        topic_name = topic_path.stem
        history_path = projects_dir / f"{topic_name} - History.md"
        if history_path.is_symlink():
            return 2, f"vault-compact: refused symlinked history file {history_path}"

        src_sha0 = _sha256_optional_file(topic_path)
        hist_sha0 = _sha256_optional_file(history_path)
        if src_sha0 in (None, "NON_REGULAR") or hist_sha0 == "NON_REGULAR":
            return 2, f"vault-compact: non-regular source or history file for {topic_name}"

        src_bytes = topic_path.read_bytes()
        try:
            src_text = src_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            return 2, f"vault-compact: {topic_path} is not valid UTF-8: {exc}"

        existing_hist_text: Optional[str] = None
        if history_path.exists():
            try:
                existing_hist_text = history_path.read_bytes().decode("utf-8")
            except UnicodeDecodeError as exc:
                return 2, f"vault-compact: {history_path} is not valid UTF-8: {exc}"

        preamble, sections, unclosed = split_h2_sections(src_text)
        if unclosed:
            return 2, f"vault-compact: structural ambiguity in {topic_path.name}: unclosed Markdown code fence"

        sh_indices = [
            i for i, (_lno, head, _body) in enumerate(sections)
            if _START_HERE_H2_RX.match(head.rstrip("\r\n"))
        ]
        if not sh_indices:
            return 0, f"vault-compact: {topic_path.name}: no '## Next session (start here)' section found (nothing to do)"
        if len(sh_indices) > 1:
            line_list = ", ".join(str(sections[i][0]) for i in sh_indices)
            return (
                2,
                f"vault-compact: structural ambiguity in {topic_path.name}: found {len(sh_indices)} "
                f"'## Next session (start here)' sections (lines {line_list}); aborting without changes",
            )

        sh_idx = sh_indices[0]
        sh_lineno, sh_head, sh_body = sections[sh_idx]
        _style, blocks, ambig_err = _parse_start_here_blocks(sh_body, sh_lineno)
        if ambig_err:
            return 2, f"vault-compact: ambiguity in {topic_path.name}: {ambig_err}; aborting without changes"

        if len(blocks) <= 1:
            return 0, f"vault-compact: {topic_path.name} is already compact ({len(blocks)} dated block(s))"

        newest_date = blocks[0][0]
        newest_count = sum(1 for d_str, _b in blocks if d_str == newest_date)
        keep_n = max(max(1, int(keep)), newest_count)

        kept_blocks = blocks[:keep_n]
        archived_blocks = blocks[keep_n:]
        if not archived_blocks:
            return 0, f"vault-compact: {topic_path.name} is already compact (all {len(blocks)} block(s) dated {newest_date})"

        new_sh_body_text = NL + (NL + NL).join(b.rstrip(NL) for _d, b in kept_blocks) + NL + NL
        rebuilt_parts: List[str] = ["".join(preamble)]
        for idx, (_lno, head, body) in enumerate(sections):
            rebuilt_parts.append(head)
            if idx == sh_idx:
                rebuilt_parts.append(new_sh_body_text)
            else:
                rebuilt_parts.append("".join(body))

        new_src_text = "".join(rebuilt_parts)
        new_src_bytes = new_src_text.encode("utf-8")
        new_hist_text, hist_err = _build_updated_history(topic_name, existing_hist_text, archived_blocks)
        if hist_err or new_hist_text is None:
            return 2, f"vault-compact: ambiguity in {history_path.name}: {hist_err}; aborting without changes"
        new_hist_bytes = new_hist_text.encode("utf-8")

        summary = (
            f"vault-compact: {topic_path.name}: {len(src_bytes)}B -> {len(new_src_bytes)}B "
            f"(kept {len(kept_blocks)} newest block(s) @ {newest_date}, archived {len(archived_blocks)} older block(s) -> "
            f"'{history_path.name}')"
        )
        if dry_run:
            return 0, f"[dry-run] {summary}"

        if _before_write_hook is not None:
            _before_write_hook()

        if _sha256_optional_file(topic_path) != src_sha0 or _sha256_optional_file(history_path) != hist_sha0:
            return 4, f"vault-compact: aborted: {topic_path.name} or {history_path.name} changed concurrently since snapshot"

        try:
            # Step 1: Write & fsync temp History.md -> revalidate immediately before os.replace -> fsync Projects/ dir FD
            _write_fsync_replace(
                history_path,
                new_hist_bytes,
                expected_before_sha=hist_sha0,
                _mid_stage_hook=_mid_history_stage_hook,
            )
            expected_hist_sha = hashlib.sha256(new_hist_bytes).hexdigest()

            if _after_history_write_hook is not None:
                _after_history_write_hook()

            # Step 2: Revalidate BOTH <Topic>.md and published History.md immediately before shortening <Topic>.md
            _write_fsync_replace(
                topic_path,
                new_src_bytes,
                expected_before_sha=src_sha0,
                extra_verify=(history_path, expected_hist_sha),
                _mid_stage_hook=_mid_source_stage_hook,
            )
        except _ConcurrentVaultEditError as exc:
            return 4, f"vault-compact: aborted: {exc}"

        return 0, summary
