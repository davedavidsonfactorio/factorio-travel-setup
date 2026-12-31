"""Token-bounded transformation-ledger diff sharder for cross-review (Wave 1 Slice W1.1a).

Stdlib only (Python 3.11+) plus local ``wbconf`` and ``wbverify``.

Provides:
1. Conservative deterministic token estimator ``estimate_tokens`` that accounts for both
   character length and identifier/hex/punctuation token density.
2. Immutable commit-range inventory & SHA-256 digest ``compute_range_inventory``.
3. Fail-closed 1:1 ``TransformationLedger`` structural compaction
   ``compact_verified_generated_files`` for verified regular ``100644`` ``SHA256SUMS*``,
   ``*glb_manifest.json``, ``ARCHIVE_MANIFEST.json``, and ``Cargo.lock`` files.
4. Deterministic ``src``+``test`` co-sharding, intra-hunk line windowing, oversized
   single-line byte slicing, programmatic lossless reconstruction verification, and
   mandatory cross-shard contract synthesis shard ``synth#1`` via ``build_review_shards``.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import subprocess
import tomllib
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import wbconf
import wbverify

MAX_SHARD_DIFF_CHARS = 240_000
MAX_SHARD_EST_TOKENS = 75_000
PROMPT_OVERHEAD_EST_TOKENS = 12_000
MAX_SHARD_DIFF_EST_TOKENS = MAX_SHARD_EST_TOKENS - PROMPT_OVERHEAD_EST_TOKENS
MAX_SINGLE_LINE_CHARS = 120_000

VALID_DISPOSITIONS: tuple[str, ...] = ("verbatim", "compacted_verified", "binary_notice")
REGULAR_COMPACTABLE_MODES: frozenset[str] = frozenset(("000000", "100644"))

GIT_EMPTY_TREE_SHA1 = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
GIT_EMPTY_TREE_SHA256 = "6ef19b41225c5369f1c104d45d8d85efa9b057b53b14b4b9b939dd74decc5321"

_ZERO_OID_RX = re.compile(r"^(?:0{40}|0{64})$")
_HEX64_RX = re.compile(r"^[0-9a-fA-F]{64}$")

# Matches hex prefixes (0x/0X), up-to-4-char alphanumeric runs, or single non-whitespace
# punctuation characters. Because whitespace (\n, \r, \t, space) never matches and bounds
# every run, token density counts are strictly additive across newline-terminated lines.
_DENSE_TOKEN_RX = re.compile(r"0[xX]|[A-Za-z0-9]{1,4}|[^\sA-Za-z0-9]")

_HUNK_HEADER_RX = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

_CARGO_LOCK_TOP_KEYS: frozenset[str] = frozenset(("version", "package", "patch", "metadata"))
_CARGO_LOCK_PKG_KEYS: frozenset[str] = frozenset(
    ("name", "version", "source", "checksum", "dependencies", "replace")
)

_JSON_MANIFEST_PATH_KEYS: tuple[str, ...] = ("path", "file", "rel_path", "glb_file")
_JSON_MANIFEST_TABLE_KEYS: tuple[str, ...] = (
    "sha256",
    "bytes",
    "glb_bytes",
    "executable",
    "triangles",
    "lod",
    "node_triangles",
    "occupancy_sha256",
    "bounds",
)

_RUST_PUB_DECL_RX = re.compile(
    r"^[+-]\s*pub(?:\s*\([^)]*\))?\s+"
    r"(?:(?:async|const|unsafe|default)\s+)*(?:extern\s+(?:\"[^\"]*\"\s+)?)?"
    r"(?:fn|struct|enum|trait|type|const|static|mod|use)\b"
)
_WESL_CONTRACT_RX = re.compile(
    r"^[+-]\s*(?:"
    r"import\b|"
    r"@group\s*\(|"
    r"@binding\s*\(|"
    r"@vertex\b|"
    r"@fragment\b|"
    r"@compute\b|"
    r"struct\s+[A-Za-z_][A-Za-z0-9_]*|"
    r"fn\s+[A-Za-z_][A-Za-z0-9_]*"
    r")"
)
_WESL_ENTRY_ATTR_RX = re.compile(r"^[+-]\s*@(?:vertex|fragment|compute)\b")
_IMPORT_OR_USE_LINE_RX = re.compile(
    r"^[+ ]?\s*(?:pub\s+)?(?:use\s+|mod\s+|import\s+|from\s+[A-Za-z0-9_.]+\s+import\s+)(.+)$"
)

_BEGIN_VERBATIM_RX = re.compile(
    r"^# \[wb-shard begin-verbatim path=(\".*\") trailing_nl=([01])\]\n?$"
)
_END_VERBATIM_LINE = "# [wb-shard end-verbatim]"
_REPEAT_PREAMBLE_START = "# [wb-shard repeat-preamble"
_REPEAT_PREAMBLE_END = "# [wb-shard end-repeat-preamble]"
_REPEAT_CONTEXT_START = "# [wb-shard repeat-context"
_REPEAT_CONTEXT_END_PREFIX = "# [wb-shard end-repeat-context]"
_WINDOW_MARKER_PREFIX = "# [wb-shard window]"
_BYTE_SLICE_RX = re.compile(
    r"^# \[wb-shard byte-slice seg=(\d+)/(\d+) has_nl=([01]) prefix=(\".*\")\] "
    r"\[line (\d+) byte_slice (\d+)\.\.(\d+) of (\d+)\]\n?$"
)
_BEGIN_COMPACTED_RX = re.compile(
    r"^# \[wb-shard begin-compacted path=(\".*\") kind=\"([a-z0-9_]+)\" "
    r"part=(\d+)/(\d+)(?: trailing_nl=([01]))? covered_sha256=\"([0-9a-f]{64})\"\]\n?$"
)
_END_COMPACTED_LINE = "# [wb-shard end-compacted]"
_BEGIN_BINARY_RX = re.compile(
    r"^# \[wb-shard begin-binary path=(\".*\") covered_sha256=\"([0-9a-f]{64})\"\]\n?$"
)
_END_BINARY_LINE = "# [wb-shard end-binary]"


def _dense_token_count(text: str) -> int:
    if not text:
        return 0
    return len(_DENSE_TOKEN_RX.findall(text))


def _tokens_from_counts(char_count: int, dense_count: int) -> int:
    if char_count <= 0:
        return 0
    return max((char_count + 2) // 3, dense_count)


def estimate_tokens(text: str) -> int:
    """Return a conservative, deterministic token estimate for ``text``."""
    if not text:
        return 0
    return _tokens_from_counts(len(text), _dense_token_count(text))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="surrogateescape")).hexdigest()


@dataclass(frozen=True)
class RangeEntry:
    """Immutable inventory entry for a single changed path in ``base_oid..target_oid``."""

    path: str
    mode_old: str
    mode_new: str
    oid_old: str
    oid_new: str
    status: str
    raw_patch_sha256: str


@dataclass(frozen=True)
class LedgerEntry:
    """1:1 disposition record for a ``RangeEntry`` in ``TransformationLedger``."""

    path: str
    mode_old: str
    mode_new: str
    oid_old: str
    oid_new: str
    status: str
    disposition: str
    raw_patch_sha256: str
    covered_sha256: str
    compaction_kind: str | None = None
    fallback_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "mode_old": self.mode_old,
            "mode_new": self.mode_new,
            "oid_old": self.oid_old,
            "oid_new": self.oid_new,
            "status": self.status,
            "disposition": self.disposition,
            "raw_patch_sha256": self.raw_patch_sha256,
            "covered_sha256": self.covered_sha256,
            "compaction_kind": self.compaction_kind,
            "fallback_reason": self.fallback_reason,
        }


@dataclass(frozen=True)
class TransformationLedger:
    """1:1 ledger mapping every ``RangeEntry`` to its review representation."""

    base_oid: str
    target_oid: str
    range_inventory_sha256: str
    manifest_verify_ok: bool
    manifest_verify_errors: tuple[str, ...]
    entries: tuple[LedgerEntry, ...]
    ledger_sha256: str
    rendered_by_path: dict[str, str] = field(repr=False)
    raw_patches_by_path: dict[str, str] = field(repr=False)

    def by_path(self) -> dict[str, LedgerEntry]:
        return {entry.path: entry for entry in self.entries}

    def counts_by_disposition(self) -> dict[str, int]:
        counts = {disp: 0 for disp in VALID_DISPOSITIONS}
        for entry in self.entries:
            counts[entry.disposition] = counts.get(entry.disposition, 0) + 1
        return counts

    def format_summary(self) -> str:
        counts = self.counts_by_disposition()
        verify_label = "ok" if self.manifest_verify_ok else "FAILED"
        lines = [
            f"- Range: `{self.base_oid[:12]}..{self.target_oid[:12]}`",
            f"- Range inventory SHA-256: `{self.range_inventory_sha256}`",
            f"- Transformation ledger SHA-256: `{self.ledger_sha256}`",
            f"- Target committed-tree `wbverify`: `{verify_label}`",
            (
                f"- Dispositions (`{len(self.entries)}` total): "
                f"`verbatim={counts['verbatim']}`, "
                f"`compacted_verified={counts['compacted_verified']}`, "
                f"`binary_notice={counts['binary_notice']}`"
            ),
        ]
        if self.manifest_verify_errors:
            lines.append("- `wbverify` errors (forced `verbatim` fallback on all manifests):")
            for err in self.manifest_verify_errors[:12]:
                lines.append(f"  - {err}")
        lines.append("")
        lines.append("| Status | Disposition | Path | Raw SHA-256 | Covered SHA-256 | Notes |")
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
        for entry in self.entries:
            note = entry.compaction_kind or ""
            if entry.fallback_reason:
                note = f"fallback: {entry.fallback_reason}"
            safe_path = entry.path.replace("|", "\\|").replace("\n", "\\n")
            safe_note = note.replace("|", "\\|").replace("\n", " ")
            lines.append(
                f"| `{entry.status}` | `{entry.disposition}` | `{safe_path}` | "
                f"`{entry.raw_patch_sha256[:16]}` | `{entry.covered_sha256[:16]}` | {safe_note} |"
            )
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_oid": self.base_oid,
            "target_oid": self.target_oid,
            "range_inventory_sha256": self.range_inventory_sha256,
            "manifest_verify_ok": self.manifest_verify_ok,
            "manifest_verify_errors": list(self.manifest_verify_errors),
            "counts": self.counts_by_disposition(),
            "ledger_sha256": self.ledger_sha256,
            "entries": [entry.to_dict() for entry in self.entries],
        }


@dataclass(frozen=True)
class ReviewShard:
    """Single bounded review shard (content shard or cross-shard contract synthesis shard)."""

    slug: str
    index: int
    total: int
    is_synthesis: bool
    paths: list[str]
    body: str
    char_count: int
    est_tokens: int
    shard_sha256: str
    hunk_anchors: list[dict[str, Any]]


@dataclass(frozen=True)
class _DiffHunk:
    header_line: str
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    body_lines: tuple[str, ...]


@dataclass(frozen=True)
class _ParsedFilePatch:
    path: str
    raw_text: str
    preamble_lines: tuple[str, ...]
    hunks: tuple[_DiffHunk, ...]
    is_binary: bool
    extra_sections: tuple[_ParsedFilePatch, ...] = ()
    first_section_raw: str = ""


@dataclass(frozen=True)
class _ShardChunk:
    path: str
    disposition: str
    text: str
    char_count: int
    dense_tokens: int
    anchors: tuple[dict[str, Any], ...]


def _git_env() -> dict[str, str]:
    env = wbconf.scrub_git_context_env()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    return env


def _validate_rev_arg(rev: str, label: str) -> str:
    cleaned = (rev or "").strip()
    if not cleaned or cleaned.startswith("-"):
        raise ValueError(f"invalid git revision for {label}: {rev!r}")
    return cleaned


def _is_empty_base_spec(base_oid: str) -> bool:
    upper = base_oid.upper()
    return (
        upper in ("EMPTY", "EMPTY_TREE", "ROOT")
        or base_oid in (GIT_EMPTY_TREE_SHA1, GIT_EMPTY_TREE_SHA256)
        or bool(_ZERO_OID_RX.fullmatch(base_oid))
    )


def _resolve_range_diff_args(repo: str, base_oid: str, target_oid: str) -> list[str]:
    clean_base = _validate_rev_arg(base_oid, "base_oid")
    clean_target = _validate_rev_arg(target_oid, "target_oid")
    if _is_empty_base_spec(clean_base):
        resolved_target = wbverify.resolve_commit_oid(repo, clean_target) or clean_target
        empty_tree = GIT_EMPTY_TREE_SHA256 if len(resolved_target) == 64 else GIT_EMPTY_TREE_SHA1
        return [empty_tree, clean_target]
    return [f"{clean_base}..{clean_target}"]


def _unescape_git_c_quoted(quoted: str) -> tuple[str, str]:
    """Parse a leading C-quoted git path ``"..."`` and return ``(decoded_path, remainder)``."""
    if not quoted.startswith('"'):
        raise ValueError(f"expected leading quote in git header: {quoted!r}")
    raw_bytes = bytearray()
    idx = 1
    length = len(quoted)
    while idx < length:
        ch = quoted[idx]
        if ch == '"':
            decoded = bytes(raw_bytes).decode("utf-8", errors="surrogateescape")
            return decoded, quoted[idx + 1 :]
        if ch == "\\" and idx + 1 < length:
            nxt = quoted[idx + 1]
            if nxt in "01234567":
                oct_digits = nxt
                step = 2
                while step <= 3 and idx + step < length and quoted[idx + step] in "01234567":
                    oct_digits += quoted[idx + step]
                    step += 1
                raw_bytes.append(int(oct_digits, 8) & 0xFF)
                idx += step
                continue
            esc_map = {
                "a": 0x07,
                "b": 0x08,
                "t": 0x09,
                "n": 0x0A,
                "v": 0x0B,
                "f": 0x0C,
                "r": 0x0D,
                '"': 0x22,
                "\\": 0x5C,
            }
            if nxt in esc_map:
                raw_bytes.append(esc_map[nxt])
            else:
                raw_bytes.extend(nxt.encode("utf-8", errors="surrogateescape"))
            idx += 2
            continue
        raw_bytes.extend(ch.encode("utf-8", errors="surrogateescape"))
        idx += 1
    raise ValueError(f"unterminated quoted git path in header: {quoted!r}")


def _parse_diff_git_header_path(header_line: str, known_paths: set[str]) -> str:
    body = header_line.rstrip("\r\n")
    if not body.startswith("diff --git "):
        raise ValueError(f"not a diff --git header: {header_line!r}")
    rest = body[len("diff --git ") :]
    if rest.startswith('"'):
        first, rem = _unescape_git_c_quoted(rest)
        rem_stripped = rem.lstrip(" ")
        second = (
            _unescape_git_c_quoted(rem_stripped)[0]
            if rem_stripped.startswith('"')
            else rem_stripped
        )
        if first.startswith("a/") and second.startswith("b/"):
            cand = first[2:]
            if cand == second[2:] and (not known_paths or cand in known_paths):
                return cand
    if len(rest) >= 5 and (len(rest) - 5) % 2 == 0:
        path_len = (len(rest) - 5) // 2
        cand = rest[2 : 2 + path_len]
        if rest == f"a/{cand} b/{cand}" and (not known_paths or cand in known_paths):
            return cand
    for known in known_paths:
        if rest == f"a/{known} b/{known}":
            return known
    raise RuntimeError(f"cannot match diff --git header to range inventory: {body!r}")


def _parse_unified_diff_stream(raw_diff: str, known_paths: set[str]) -> dict[str, _ParsedFilePatch]:
    lines = raw_diff.splitlines(keepends=True)
    patches: dict[str, _ParsedFilePatch] = {}

    cur_path: str | None = None
    cur_raw_lines: list[str] = []
    cur_preamble: list[str] = []
    cur_hunks: list[_DiffHunk] = []
    cur_hunk_header: str | None = None
    cur_hunk_meta: tuple[int, int, int, int] = (0, 0, 0, 0)
    cur_hunk_lines: list[str] = []
    old_rem = 0
    new_rem = 0
    cur_is_binary = False

    def _flush_hunk() -> None:
        nonlocal cur_hunk_header
        if cur_hunk_header is not None:
            o_start, o_cnt, n_start, n_cnt = cur_hunk_meta
            cur_hunks.append(
                _DiffHunk(
                    header_line=cur_hunk_header,
                    old_start=o_start,
                    old_count=o_cnt,
                    new_start=n_start,
                    new_count=n_cnt,
                    body_lines=tuple(cur_hunk_lines),
                )
            )
            cur_hunk_header = None
            cur_hunk_lines.clear()

    def _flush_file() -> None:
        nonlocal cur_path, cur_is_binary
        if cur_path is None:
            return
        _flush_hunk()
        sec_patch = _ParsedFilePatch(
            path=cur_path,
            raw_text="".join(cur_raw_lines),
            preamble_lines=tuple(cur_preamble),
            hunks=tuple(cur_hunks),
            is_binary=cur_is_binary,
        )
        prev = patches.get(cur_path)
        if prev is None:
            patches[cur_path] = sec_patch
        else:
            first_raw = prev.first_section_raw or prev.raw_text
            patches[cur_path] = _ParsedFilePatch(
                path=cur_path,
                raw_text=prev.raw_text + sec_patch.raw_text,
                preamble_lines=prev.preamble_lines,
                hunks=prev.hunks,
                is_binary=prev.is_binary or sec_patch.is_binary,
                extra_sections=(*prev.extra_sections, sec_patch),
                first_section_raw=first_raw,
            )
        cur_path = None
        cur_raw_lines.clear()
        cur_preamble.clear()
        cur_hunks.clear()
        cur_is_binary = False

    for line in lines:
        in_active_hunk = cur_hunk_header is not None and (old_rem > 0 or new_rem > 0)
        if in_active_hunk:
            cur_raw_lines.append(line)
            cur_hunk_lines.append(line)
            prefix = line[0] if line else ""
            if prefix == " ":
                old_rem = max(0, old_rem - 1)
                new_rem = max(0, new_rem - 1)
            elif prefix == "-":
                old_rem = max(0, old_rem - 1)
            elif prefix == "+":
                new_rem = max(0, new_rem - 1)
            continue

        if cur_hunk_header is not None and line.startswith("\\"):
            cur_raw_lines.append(line)
            cur_hunk_lines.append(line)
            continue

        if line.startswith("diff --git "):
            _flush_file()
            cur_path = _parse_diff_git_header_path(line, known_paths)
            cur_raw_lines.append(line)
            cur_preamble.append(line)
            old_rem = 0
            new_rem = 0
            continue

        if cur_path is None:
            continue

        hunk_match = _HUNK_HEADER_RX.match(line)
        if hunk_match:
            _flush_hunk()
            o_start = int(hunk_match.group(1))
            o_cnt = int(hunk_match.group(2)) if hunk_match.group(2) is not None else 1
            n_start = int(hunk_match.group(3))
            n_cnt = int(hunk_match.group(4)) if hunk_match.group(4) is not None else 1
            cur_hunk_header = line
            cur_hunk_meta = (o_start, o_cnt, n_start, n_cnt)
            old_rem = o_cnt
            new_rem = n_cnt
            cur_raw_lines.append(line)
            continue

        cur_raw_lines.append(line)
        if cur_hunk_header is None:
            cur_preamble.append(line)
            stripped = line.rstrip("\r\n")
            if (stripped.startswith("Binary files ") and stripped.endswith(" differ")) or (
                stripped == "GIT binary patch"
            ):
                cur_is_binary = True
        else:
            cur_hunk_lines.append(line)

    _flush_file()
    return patches


def _fetch_raw_patches(
    repo: str,
    diff_range_args: list[str],
    known_paths: set[str],
    env: dict[str, str],
    *,
    force_text_paths: Sequence[str] | None = None,
) -> dict[str, _ParsedFilePatch]:
    if not known_paths:
        return {}
    cmd = [
        "git",
        "--literal-pathspecs",
        "--no-replace-objects",
        "-c",
        "diff.noprefix=false",
        "-c",
        "diff.mnemonicPrefix=false",
        "-c",
        "color.ui=false",
        "-c",
        "core.quotePath=false",
        "-C",
        repo,
        "--no-pager",
        "diff",
        "--no-color",
        "--no-relative",
        "--full-index",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--ignore-submodules=none",
        "--output-indicator-new=+",
        "--output-indicator-old=-",
        "--output-indicator-context= ",
    ]
    if force_text_paths is not None:
        cmd.append("--text")
    cmd.extend(diff_range_args)
    if force_text_paths is not None:
        cmd.append("--")
        cmd.extend(force_text_paths)

    proc = subprocess.run(cmd, capture_output=True, env=env, timeout=120)
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git diff failed in {repo}: {err or f'exit {proc.returncode}'}")
    raw_text = proc.stdout.decode("utf-8", errors="surrogateescape")
    target_set = set(force_text_paths) if force_text_paths is not None else known_paths
    parsed = _parse_unified_diff_stream(raw_text, target_set)
    if force_text_paths is None and set(parsed.keys()) != known_paths:
        missing = sorted(known_paths - set(parsed.keys()))
        extra = sorted(set(parsed.keys()) - known_paths)
        raise RuntimeError(
            f"git diff patch inventory mismatch (missing={missing[:5]}, extra={extra[:5]})"
        )
    return parsed


def _compute_inventory_digest(
    rows: Sequence[tuple[str, str, str, str, str, str]],
) -> str:
    sorted_rows = sorted(rows)
    payload = json.dumps(sorted_rows, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(payload).hexdigest()


def _collect_raw_inventory_rows(
    repo: str,
    base_oid: str,
    target_oid: str,
) -> tuple[list[tuple[str, str, str, str, str, str]], list[str], dict[str, str]]:
    env = _git_env()
    diff_range_args = _resolve_range_diff_args(repo, base_oid, target_oid)
    raw_cmd = [
        "git",
        "--literal-pathspecs",
        "--no-replace-objects",
        "-C",
        repo,
        "--no-pager",
        "diff",
        "--no-color",
        "--no-relative",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--ignore-submodules=none",
        "--no-abbrev",
        "--raw",
        "-z",
        *diff_range_args,
    ]
    raw_proc = subprocess.run(raw_cmd, capture_output=True, env=env, timeout=60)
    if raw_proc.returncode != 0:
        err = (raw_proc.stderr or b"").decode("utf-8", errors="replace").strip()
        range_disp = " ".join(diff_range_args)
        detail = err or f"exit {raw_proc.returncode}"
        raise RuntimeError(f"git diff --raw -z {range_disp} failed: {detail}")

    tokens = raw_proc.stdout.split(b"\x00")
    raw_rows: list[tuple[str, str, str, str, str, str]] = []
    idx = 0
    while idx + 1 < len(tokens):
        meta_b = tokens[idx]
        if not meta_b.startswith(b":"):
            idx += 1
            continue
        path_b = tokens[idx + 1]
        idx += 2
        if not path_b:
            continue
        path = os.fsdecode(path_b)
        parts = meta_b[1:].decode("ascii", errors="strict").split()
        if len(parts) < 5:
            raise RuntimeError(f"malformed git diff --raw record for {path!r}: {meta_b!r}")
        mode_old, mode_new, oid_old, oid_new, status = (
            parts[0],
            parts[1],
            parts[2],
            parts[3],
            parts[4],
        )
        raw_rows.append((path, mode_old, mode_new, oid_old, oid_new, status))
    return raw_rows, diff_range_args, env


def _collect_inventory_and_patches(
    repo: str,
    base_oid: str,
    target_oid: str,
) -> tuple[list[RangeEntry], str, dict[str, _ParsedFilePatch]]:
    raw_rows, diff_range_args, env = _collect_raw_inventory_rows(repo, base_oid, target_oid)
    known_paths = {row[0] for row in raw_rows}
    patches = _fetch_raw_patches(repo, diff_range_args, known_paths, env)

    entries: list[RangeEntry] = []
    for path, mode_old, mode_new, oid_old, oid_new, status in sorted(raw_rows, key=lambda r: r[0]):
        file_patch = patches[path]
        entries.append(
            RangeEntry(
                path=path,
                mode_old=mode_old,
                mode_new=mode_new,
                oid_old=oid_old,
                oid_new=oid_new,
                status=status,
                raw_patch_sha256=_sha256_text(file_patch.raw_text),
            )
        )

    inventory_sha256 = _compute_inventory_digest(raw_rows)
    return entries, inventory_sha256, patches


def compute_range_inventory_digest(
    repo: str,
    base_oid: str,
    target_oid: str,
) -> tuple[int, str]:
    """Compute ``(entry_count, range_inventory_sha256)`` without materializing patch text."""
    raw_rows, _, _ = _collect_raw_inventory_rows(repo, base_oid, target_oid)
    return len(raw_rows), _compute_inventory_digest(raw_rows)


def compute_range_inventory(
    repo: str,
    base_oid: str,
    target_oid: str,
) -> tuple[list[RangeEntry], str]:
    """Compute immutable ``RangeEntry`` list and deterministic ``range_inventory_sha256``."""
    entries, inventory_sha256, _ = _collect_inventory_and_patches(repo, base_oid, target_oid)
    return entries, inventory_sha256


def _read_git_blobs_batch(
    repo: str,
    oids: Sequence[str],
    env: dict[str, str],
    *,
    max_blob_bytes: int = 32 * 1024 * 1024,
    has_nul_out: dict[str, bool] | None = None,
    oversized_oids_out: set[str] | None = None,
) -> dict[str, bytes] | None:
    unique_oids = list(
        dict.fromkeys(oid for oid in oids if oid and not _ZERO_OID_RX.fullmatch(oid))
    )
    if not unique_oids:
        return {}
    import threading

    proc = subprocess.Popen(
        ["git", "--no-replace-objects", "-C", repo, "cat-file", "--batch"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    timed_out = [False]

    def _kill_watchdog() -> None:
        timed_out[0] = True
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    watchdog = threading.Timer(60.0, _kill_watchdog)
    watchdog.daemon = True
    watchdog.start()
    blobs: dict[str, bytes] = {}
    try:
        assert proc.stdin is not None and proc.stdout is not None
        for expected_oid in unique_oids:
            if timed_out[0]:
                return None
            proc.stdin.write((expected_oid + "\n").encode("ascii"))
            proc.stdin.flush()
            hdr_line = proc.stdout.readline()
            if not hdr_line or timed_out[0]:
                proc.kill()
                return None
            hdr = hdr_line.decode("ascii", errors="replace").strip().split()
            if len(hdr) < 3 or hdr[1] != "blob" or not hdr[2].isdigit():
                proc.kill()
                return None
            size = int(hdr[2])
            is_oversized = size > max_blob_bytes
            if is_oversized and oversized_oids_out is not None:
                oversized_oids_out.add(expected_oid)
                oversized_oids_out.add(hdr[0])
            rem = size
            parts: list[bytes] = []
            inspected = 0
            saw_nul = False
            while rem > 0:
                if timed_out[0]:
                    return None
                chunk = proc.stdout.read(min(1024 * 1024, rem))
                if not chunk:
                    proc.kill()
                    return None
                if not saw_nul and inspected < 8192:
                    probe_slice = chunk[: 8192 - inspected]
                    if b"\x00" in probe_slice:
                        saw_nul = True
                    inspected += len(probe_slice)
                if not is_oversized:
                    parts.append(chunk)
                rem -= len(chunk)
            if proc.stdout.read(1) != b"\n":
                proc.kill()
                return None
            if has_nul_out is not None:
                has_nul_out[expected_oid] = saw_nul
                has_nul_out[hdr[0]] = saw_nul
            if not is_oversized:
                blob_bytes = b"".join(parts)
                blobs[expected_oid] = blob_bytes
                blobs[hdr[0]] = blob_bytes
        proc.stdin.close()
        proc.stdin = None
        proc.wait(timeout=10)
        return blobs if (not timed_out[0] and proc.returncode == 0) else None
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        watchdog.cancel()
        if proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except (OSError, subprocess.SubprocessError):
                pass


def _no_dup_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key {key!r}")
        out[key] = val
    return out


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant {token!r}")


def _strict_json_loads(text: str) -> Any:
    return json.loads(
        text,
        object_pairs_hook=_no_dup_json_pairs,
        parse_constant=_reject_json_constant,
    )


def _compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _parse_sha256sums_blob(
    text: str,
) -> tuple[dict[str, tuple[str, str]], list[str]] | None:
    """Parse a SHA256SUMS blob strictly into ``({norm_path: (sha256, mode_char)}, comments)``."""
    entries: dict[str, tuple[str, str]] = {}
    comments: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r")
        if not line.strip():
            continue
        if line.lstrip().startswith("#"):
            comments.append(line)
            continue
        match = wbverify.SHA256_LINE_RX.match(line)
        if not match:
            return None
        digest = match.group(1).lower()
        norm_path = wbverify.normalize_manifest_relpath(match.group(2))
        if not norm_path or norm_path in entries:
            return None
        sep_slice = line[64 : len(line) - len(match.group(2))]
        mode_flag = "*" if "*" in sep_slice else " "
        entries[norm_path] = (digest, mode_flag)
    return entries, comments


def _compact_sha256sums_entry(
    entry: RangeEntry,
    old_text: str | None,
    new_text: str | None,
) -> str | None:
    old_parsed = _parse_sha256sums_blob(old_text) if old_text is not None else ({}, [])
    new_parsed = _parse_sha256sums_blob(new_text) if new_text is not None else ({}, [])
    if old_parsed is None or new_parsed is None:
        return None
    old_map, old_comments = old_parsed
    new_map, new_comments = new_parsed

    old_keys = set(old_map.keys())
    new_keys = set(new_map.keys())
    added = sorted(new_keys - old_keys)
    removed = sorted(old_keys - new_keys)
    modified: list[str] = []
    unchanged_count = 0
    for shared_path in sorted(old_keys & new_keys):
        if old_map[shared_path] != new_map[shared_path]:
            modified.append(shared_path)
        else:
            unchanged_count += 1

    lines = [
        f"diff --git a/{entry.path} b/{entry.path}",
        (
            f"[COMPACTED_VERIFIED: sha256sums] status={entry.status} "
            f"mode={entry.mode_old}->{entry.mode_new} "
            f"oid={entry.oid_old[:12]}..{entry.oid_new[:12]} "
            "wbverify=ok(verify_hashes=True)"
        ),
        (
            f"entries: {len(old_map)} -> {len(new_map)} "
            f"(added={len(added)}, removed={len(removed)}, "
            f"modified={len(modified)}, unchanged={unchanged_count})"
        ),
    ]
    if old_comments != new_comments:
        lines.append("comments_delta:")
        for c_line in old_comments:
            if c_line not in new_comments:
                lines.append(f"  - {c_line}")
        for c_line in new_comments:
            if c_line not in old_comments:
                lines.append(f"  + {c_line}")
    for path in added:
        sha, flag = new_map[path]
        flag_note = " [binary_mode=*]" if flag == "*" else ""
        lines.append(f"  + {path}  sha256={sha[:16]}{flag_note}")
    for path in removed:
        sha, _ = old_map[path]
        lines.append(f"  - {path}  sha256={sha[:16]}")
    for path in modified:
        old_sha, old_flag = old_map[path]
        new_sha, new_flag = new_map[path]
        flag_delta = (
            f" mode_flag={old_flag!r}->{new_flag!r}" if old_flag != new_flag else ""
        )
        lines.append(f"  ~ {path}  sha256={old_sha[:16]} -> {new_sha[:16]}{flag_delta}")
    return "\n".join(lines) + "\n"


def _normalize_json_manifest_record(
    item: Any,
    *,
    is_glb_manifest: bool,
    is_archive_manifest: bool,
    map_key: str | None = None,
) -> tuple[str, dict[str, Any]] | None:
    if isinstance(item, str):
        if is_archive_manifest:
            return None
        norm_p = wbverify.normalize_manifest_relpath(item)
        if not norm_p:
            return None
        rec: dict[str, Any] = {"path": norm_p}
        if map_key is not None:
            rec["__map_key__"] = map_key
        return norm_p, rec

    if not isinstance(item, dict):
        return None

    allowed_path_keys = ("path", "file", "rel_path") + (("glb_file",) if is_glb_manifest else ())
    norm_path: str | None = None
    for p_key in allowed_path_keys:
        if p_key in item:
            raw_val = item[p_key]
            cand = (
                wbverify.normalize_manifest_relpath(raw_val)
                if isinstance(raw_val, str)
                else None
            )
            if not cand:
                return None
            if norm_path is not None and norm_path != cand:
                return None
            norm_path = cand
    if not norm_path:
        return None

    byte_keys = ("bytes",) + (("glb_bytes",) if is_glb_manifest else ())
    seen_bytes: int | None = None
    for b_key in byte_keys:
        if b_key in item:
            b_val = item[b_key]
            if isinstance(b_val, bool) or not isinstance(b_val, int) or b_val < 0:
                return None
            if seen_bytes is not None and seen_bytes != b_val:
                return None
            seen_bytes = b_val

    if "executable" in item and not isinstance(item["executable"], bool):
        return None

    if "sha256" in item:
        sha_val = item["sha256"]
        if not isinstance(sha_val, str) or not _HEX64_RX.fullmatch(sha_val):
            return None
    elif is_archive_manifest:
        return None

    normalized_copy = dict(item)
    if "sha256" in normalized_copy and isinstance(normalized_copy["sha256"], str):
        normalized_copy["sha256"] = normalized_copy["sha256"].lower()
    if map_key is not None:
        normalized_copy["__map_key__"] = map_key
    return norm_path, normalized_copy


def _parse_json_manifest_doc(
    text: str,
    manifest_path: str,
) -> tuple[dict[str, Any], dict[str, dict[str, dict[str, Any]]]] | None:
    basename = posixpath.basename(manifest_path)
    is_archive = basename == "ARCHIVE_MANIFEST.json"
    is_glb = basename.endswith("glb_manifest.json")
    if not (is_archive or is_glb):
        return None

    if is_archive:
        strict_doc, _, errs = wbverify.parse_archive_manifest_strict(text, manifest_path)
        if strict_doc is None or errs:
            return None

    try:
        doc = _strict_json_loads(text)
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None

    container_names = ("files", "assets") + (("showcase_assets",) if is_glb else ())
    sections: dict[str, dict[str, dict[str, Any]]] = {}
    saw_section = False

    for sec in container_names:
        if sec not in doc:
            continue
        raw_sec = doc[sec]
        if is_archive and sec == "files":
            # Validated 1:1 against assets[] paths by parse_archive_manifest_strict.
            saw_section = True
            continue
        sec_records: dict[str, dict[str, Any]] = {}
        if isinstance(raw_sec, list):
            saw_section = True
            for elem in raw_sec:
                parsed_rec = _normalize_json_manifest_record(
                    elem,
                    is_glb_manifest=is_glb,
                    is_archive_manifest=is_archive,
                )
                if parsed_rec is None:
                    return None
                rec_path, rec_dict = parsed_rec
                if rec_path in sec_records:
                    return None
                sec_records[rec_path] = rec_dict
        elif is_glb and sec in ("assets", "showcase_assets") and isinstance(raw_sec, dict):
            saw_section = True
            for map_k, elem in raw_sec.items():
                if not isinstance(map_k, str) or not map_k.strip():
                    return None
                parsed_rec = _normalize_json_manifest_record(
                    elem,
                    is_glb_manifest=is_glb,
                    is_archive_manifest=False,
                    map_key=map_k,
                )
                if parsed_rec is None:
                    return None
                rec_path, rec_dict = parsed_rec
                unique_id = f"{map_k}::{rec_path}" if rec_path in sec_records else rec_path
                if unique_id in sec_records:
                    return None
                sec_records[unique_id] = rec_dict
        else:
            return None
        sections[sec] = sec_records

    if not saw_section:
        return None

    top_extras = {k: v for k, v in doc.items() if k not in container_names}
    return top_extras, sections


def _format_manifest_field_val(key: str, val: Any) -> str:
    if key in ("sha256", "occupancy_sha256") and isinstance(val, str) and len(val) >= 16:
        return val[:16]
    return _compact_json(val)


def _format_single_asset_summary(rec: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in _JSON_MANIFEST_TABLE_KEYS:
        if key in rec:
            parts.append(f"{key}={_format_manifest_field_val(key, rec[key])}")
    ignored = set(_JSON_MANIFEST_PATH_KEYS) | set(_JSON_MANIFEST_TABLE_KEYS)
    extras = {k: v for k, v in rec.items() if k not in ignored}
    if extras:
        parts.append(f"extra={_compact_json(extras)}")
    return " ".join(parts)


def _format_modified_asset_delta(old_rec: dict[str, Any], new_rec: dict[str, Any]) -> list[str]:
    deltas: list[str] = []
    for key in _JSON_MANIFEST_TABLE_KEYS:
        in_old = key in old_rec
        in_new = key in new_rec
        if in_old and in_new:
            if old_rec[key] != new_rec[key]:
                deltas.append(
                    f"{key}: {_format_manifest_field_val(key, old_rec[key])} -> "
                    f"{_format_manifest_field_val(key, new_rec[key])}"
                )
        elif in_new:
            deltas.append(f"+{key}={_format_manifest_field_val(key, new_rec[key])}")
        elif in_old:
            deltas.append(f"-{key}={_format_manifest_field_val(key, old_rec[key])}")

    old_path_keys = {k: old_rec[k] for k in _JSON_MANIFEST_PATH_KEYS if k in old_rec}
    new_path_keys = {k: new_rec[k] for k in _JSON_MANIFEST_PATH_KEYS if k in new_rec}
    if old_path_keys != new_path_keys:
        deltas.append(
            f"path_fields: {_compact_json(old_path_keys)} -> {_compact_json(new_path_keys)}"
        )

    standard_all = set(_JSON_MANIFEST_PATH_KEYS) | set(_JSON_MANIFEST_TABLE_KEYS)
    extra_keys = sorted((set(old_rec.keys()) | set(new_rec.keys())) - standard_all)
    extra_lines: list[str] = []
    for key in extra_keys:
        if key not in old_rec:
            extra_lines.append(f"      + extra[{key!r}]: {_compact_json(new_rec[key])}")
        elif key not in new_rec:
            extra_lines.append(f"      - extra[{key!r}]: {_compact_json(old_rec[key])}")
        elif old_rec[key] != new_rec[key]:
            extra_lines.append(
                f"      ~ extra[{key!r}]: {_compact_json(old_rec[key])} -> "
                f"{_compact_json(new_rec[key])}"
            )
    head = ", ".join(deltas) if deltas else "authored-extra-fields-only"
    return [head, *extra_lines]


def _compact_json_manifest_entry(
    entry: RangeEntry,
    old_text: str | None,
    new_text: str | None,
) -> str | None:
    old_parsed = (
        _parse_json_manifest_doc(old_text, entry.path) if old_text is not None else ({}, {})
    )
    new_parsed = (
        _parse_json_manifest_doc(new_text, entry.path) if new_text is not None else ({}, {})
    )
    if old_parsed is None or new_parsed is None:
        return None
    old_top, old_sections = old_parsed
    new_top, new_sections = new_parsed

    lines = [
        f"diff --git a/{entry.path} b/{entry.path}",
        (
            f"[COMPACTED_VERIFIED: json_manifest] status={entry.status} "
            f"mode={entry.mode_old}->{entry.mode_new} "
            f"oid={entry.oid_old[:12]}..{entry.oid_new[:12]} "
            "wbverify=ok(verify_hashes=True)"
        ),
    ]

    all_top_keys = sorted(set(old_top.keys()) | set(new_top.keys()))
    changed_top = [
        k
        for k in all_top_keys
        if old_top.get(k) != new_top.get(k) or (k in old_top) != (k in new_top)
    ]
    if changed_top:
        lines.append("top_level_changes (verbatim):")
        for key in changed_top:
            if key not in old_top:
                lines.append(f"  + {key}: {_compact_json(new_top[key])}")
            elif key not in new_top:
                lines.append(f"  - {key}: {_compact_json(old_top[key])}")
            else:
                lines.append(
                    f"  ~ {key}: {_compact_json(old_top[key])} -> {_compact_json(new_top[key])}"
                )

    all_sec_names = sorted(set(old_sections.keys()) | set(new_sections.keys()))
    for sec in all_sec_names:
        old_sec = old_sections.get(sec, {})
        new_sec = new_sections.get(sec, {})
        old_ids = set(old_sec.keys())
        new_ids = set(new_sec.keys())
        added = sorted(new_ids - old_ids)
        removed = sorted(old_ids - new_ids)
        modified: list[str] = []
        unchanged = 0
        for asset_id in sorted(old_ids & new_ids):
            if old_sec[asset_id] != new_sec[asset_id]:
                modified.append(asset_id)
            else:
                unchanged += 1
        lines.append(
            f"section `{sec}`: {len(old_sec)} -> {len(new_sec)} "
            f"(added={len(added)}, removed={len(removed)}, "
            f"modified={len(modified)}, unchanged={unchanged})"
        )
        for asset_id in added:
            lines.append(f"  + {asset_id}  {_format_single_asset_summary(new_sec[asset_id])}")
        for asset_id in removed:
            lines.append(f"  - {asset_id}  {_format_single_asset_summary(old_sec[asset_id])}")
        for asset_id in modified:
            mod_parts = _format_modified_asset_delta(old_sec[asset_id], new_sec[asset_id])
            lines.append(f"  ~ {asset_id}  {mod_parts[0]}")
            lines.extend(mod_parts[1:])

    return "\n".join(lines) + "\n"


def _parse_cargo_lock_blob(
    text: str,
) -> tuple[dict[str, Any], dict[tuple[str, str, str], dict[str, Any]]] | None:
    try:
        doc = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    if not set(doc.keys()).issubset(_CARGO_LOCK_TOP_KEYS):
        return None

    if "version" in doc and (
        isinstance(doc["version"], bool) or not isinstance(doc["version"], int)
    ):
        return None

    raw_pkgs = doc.get("package", [])
    if not isinstance(raw_pkgs, list):
        return None

    pkgs_by_id: dict[tuple[str, str, str], dict[str, Any]] = {}
    for pkg in raw_pkgs:
        if not isinstance(pkg, dict):
            return None
        if not set(pkg.keys()).issubset(_CARGO_LOCK_PKG_KEYS):
            return None
        name = pkg.get("name")
        version = pkg.get("version")
        if not isinstance(name, str) or not name or not isinstance(version, str) or not version:
            return None
        source = pkg.get("source", "")
        if not isinstance(source, str):
            return None
        if "checksum" in pkg and not isinstance(pkg["checksum"], str):
            return None
        if "replace" in pkg and not isinstance(pkg["replace"], str):
            return None
        deps = pkg.get("dependencies", [])
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            return None
        pkg_id = (name, version, source)
        if pkg_id in pkgs_by_id:
            return None
        pkgs_by_id[pkg_id] = {
            "name": name,
            "version": version,
            "source": source,
            "checksum": pkg.get("checksum", ""),
            "replace": pkg.get("replace", ""),
            "dependencies": list(deps),
        }

    top_meta = {
        "version": doc.get("version"),
        "patch": doc.get("patch"),
        "metadata": doc.get("metadata"),
    }
    return top_meta, pkgs_by_id


def _multiset_diff(
    old_items: Sequence[str],
    new_items: Sequence[str],
) -> tuple[list[str], list[str]]:
    old_counts = Counter(old_items)
    new_counts = Counter(new_items)
    added: list[str] = []
    removed: list[str] = []
    for item in sorted(set(old_counts.keys()) | set(new_counts.keys())):
        delta = new_counts[item] - old_counts[item]
        if delta > 0:
            added.extend([item] * delta)
        elif delta < 0:
            removed.extend([item] * (-delta))
    return added, removed


def _format_cargo_pkg_full(prefix: str, pkg: dict[str, Any]) -> list[str]:
    src = pkg["source"] or "workspace/path"
    cksum = f" checksum={pkg['checksum']}" if pkg["checksum"] else ""
    repl = f" replace={pkg['replace']}" if pkg["replace"] else ""
    lines = [f"  {prefix} {pkg['name']}@{pkg['version']} (source={src}{cksum}{repl})"]
    if pkg["dependencies"]:
        for dep in sorted(pkg["dependencies"]):
            lines.append(f"      {prefix} dep: {dep}")
    return lines


def _format_cargo_pkg_delta(old_pkg: dict[str, Any], new_pkg: dict[str, Any]) -> list[str]:
    name = new_pkg["name"]
    ver_str = (
        f"{old_pkg['version']} -> {new_pkg['version']}"
        if old_pkg["version"] != new_pkg["version"]
        else new_pkg["version"]
    )
    field_notes: list[str] = []
    old_src = old_pkg["source"] or "workspace/path"
    new_src = new_pkg["source"] or "workspace/path"
    if old_src != new_src:
        field_notes.append(f"source: {old_src} -> {new_src}")
    else:
        field_notes.append(f"source={new_src}")

    if old_pkg["checksum"] != new_pkg["checksum"]:
        field_notes.append(
            f"checksum: {old_pkg['checksum'] or '<none>'} -> {new_pkg['checksum'] or '<none>'}"
        )
    if old_pkg["replace"] != new_pkg["replace"]:
        field_notes.append(
            f"replace: {old_pkg['replace'] or '<none>'} -> {new_pkg['replace'] or '<none>'}"
        )

    lines = [f"  ~ {name} ({ver_str}) [{'; '.join(field_notes)}]"]
    added_deps, removed_deps = _multiset_diff(old_pkg["dependencies"], new_pkg["dependencies"])
    for dep in removed_deps:
        lines.append(f"      - dep: {dep}")
    for dep in added_deps:
        lines.append(f"      + dep: {dep}")
    return lines


def _compact_cargo_lock_entry(
    entry: RangeEntry,
    old_text: str | None,
    new_text: str | None,
) -> str | None:
    empty_top = {"version": None, "patch": None, "metadata": None}
    old_parsed = _parse_cargo_lock_blob(old_text) if old_text is not None else (empty_top, {})
    new_parsed = _parse_cargo_lock_blob(new_text) if new_text is not None else (empty_top, {})
    if old_parsed is None or new_parsed is None:
        return None
    old_top, old_pkgs = old_parsed
    new_top, new_pkgs = new_parsed

    rem_old = dict(old_pkgs)
    rem_new = dict(new_pkgs)
    unchanged_count = 0
    modified_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []

    for pkg_id in sorted(set(old_pkgs.keys()) & set(new_pkgs.keys())):
        if old_pkgs[pkg_id] == new_pkgs[pkg_id]:
            unchanged_count += 1
        else:
            modified_pairs.append((old_pkgs[pkg_id], new_pkgs[pkg_id]))
        del rem_old[pkg_id]
        del rem_new[pkg_id]

    old_by_name: dict[str, list[dict[str, Any]]] = {}
    for _, pkg in sorted(rem_old.items()):
        old_by_name.setdefault(pkg["name"], []).append(pkg)
    new_by_name: dict[str, list[dict[str, Any]]] = {}
    for _, pkg in sorted(rem_new.items()):
        new_by_name.setdefault(pkg["name"], []).append(pkg)

    added_pkgs: list[dict[str, Any]] = []
    removed_pkgs: list[dict[str, Any]] = []
    for name in sorted(set(old_by_name.keys()) | set(new_by_name.keys())):
        o_list = old_by_name.get(name, [])
        n_list = new_by_name.get(name, [])
        if len(o_list) == 1 and len(n_list) == 1:
            modified_pairs.append((o_list[0], n_list[0]))
        else:
            removed_pkgs.extend(o_list)
            added_pkgs.extend(n_list)

    modified_pairs.sort(key=lambda pair: (pair[1]["name"], pair[0]["version"], pair[1]["version"]))
    added_pkgs.sort(key=lambda p: (p["name"], p["version"], p["source"]))
    removed_pkgs.sort(key=lambda p: (p["name"], p["version"], p["source"]))

    lines = [
        f"diff --git a/{entry.path} b/{entry.path}",
        (
            f"[COMPACTED_VERIFIED: cargo_lock] status={entry.status} "
            f"mode={entry.mode_old}->{entry.mode_new} "
            f"oid={entry.oid_old[:12]}..{entry.oid_new[:12]}"
        ),
        (
            f"packages: {len(old_pkgs)} -> {len(new_pkgs)} "
            f"(added={len(added_pkgs)}, removed={len(removed_pkgs)}, "
            f"modified={len(modified_pairs)}, unchanged={unchanged_count})"
        ),
    ]
    if old_top["version"] != new_top["version"]:
        lines.append(f"lockfile_version: {old_top['version']} -> {new_top['version']}")
    if old_top["patch"] != new_top["patch"]:
        lines.append(
            f"patch_delta: {_compact_json(old_top['patch'])} -> {_compact_json(new_top['patch'])}"
        )
    if old_top["metadata"] != new_top["metadata"]:
        lines.append(
            f"metadata_delta: {_compact_json(old_top['metadata'])} -> "
            f"{_compact_json(new_top['metadata'])}"
        )

    for pkg in added_pkgs:
        lines.extend(_format_cargo_pkg_full("+", pkg))
    for pkg in removed_pkgs:
        lines.extend(_format_cargo_pkg_full("-", pkg))
    for old_pkg, new_pkg in modified_pairs:
        lines.extend(_format_cargo_pkg_delta(old_pkg, new_pkg))

    return "\n".join(lines) + "\n"


def _candidate_compaction_kind(path: str) -> str | None:
    basename = posixpath.basename(path)
    if basename == "Cargo.lock":
        return "cargo_lock"
    return wbverify.is_manifest_filename(basename)


def _format_binary_notice(entry: RangeEntry, raw_patch: str) -> str:
    header = raw_patch.rstrip("\n")
    meta = (
        f"[BINARY_NOTICE] path={entry.path} status={entry.status} "
        f"mode={entry.mode_old}->{entry.mode_new} oid={entry.oid_old}..{entry.oid_new}"
    )
    if header:
        return f"{header}\n{meta}\n"
    return f"diff --git a/{entry.path} b/{entry.path}\n{meta}\n"


def compact_verified_generated_files(
    repo: str,
    base_oid: str,
    target_oid: str,
    entries: Sequence[RangeEntry] | None = None,
    range_inventory_sha256: str | None = None,
) -> TransformationLedger:
    """Build a 1:1 ``TransformationLedger`` with fail-closed manifest & lockfile compaction."""
    env = _git_env()
    diff_range_args = _resolve_range_diff_args(repo, base_oid, target_oid)

    if entries is None or range_inventory_sha256 is None:
        computed_entries, computed_sha, patches = _collect_inventory_and_patches(
            repo, base_oid, target_oid
        )
        ordered_entries = list(computed_entries)
        inv_sha = computed_sha
    else:
        ordered_entries = sorted(entries, key=lambda e: e.path)
        expected_sha = _compute_inventory_digest(
            [
                (e.path, e.mode_old, e.mode_new, e.oid_old, e.oid_new, e.status)
                for e in ordered_entries
            ]
        )
        if range_inventory_sha256 != expected_sha:
            raise ValueError(
                "range_inventory_sha256 does not match supplied RangeEntry sequence"
            )
        inv_sha = expected_sha
        known_paths = {e.path for e in ordered_entries}
        patches = _fetch_raw_patches(repo, diff_range_args, known_paths, env)
        synth_mixed_patches: dict[str, str] = {}
    for entry in ordered_entries:
            actual_patch_sha = _sha256_text(patches[entry.path].raw_text)
            if actual_patch_sha != entry.raw_patch_sha256:
                raise ValueError(
                    f"RangeEntry raw_patch_sha256 mismatch on {entry.path!r}: "
                    f"expected {entry.raw_patch_sha256}, got {actual_patch_sha}"
                )

    has_manifest_candidate = any(
        _candidate_compaction_kind(e.path) in ("sha256sums", "json_manifest")
        for e in ordered_entries
    )
    if has_manifest_candidate:
        verify_res = wbverify.verify_committed_tree_manifests(
            repo,
            rev=target_oid,
            verify_hashes=True,
            check_disk_hashes=False,
        )
        manifest_verify_ok = bool(verify_res.get("ok"))
        manifest_verify_errors = tuple(str(err) for err in (verify_res.get("errors") or ()))
    else:
        manifest_verify_ok = True
        manifest_verify_errors = ()

    blobs_to_read: list[str] = []
    synth_mixed_patches: dict[str, str] = {}
    for entry in ordered_entries:
        cand_kind = _candidate_compaction_kind(entry.path)
        file_patch_cand = patches[entry.path]
        is_reg_binary_probe = (
            cand_kind is None
            and file_patch_cand.is_binary
            and entry.mode_old not in ("120000", "160000")
            and entry.mode_new not in ("120000", "160000")
        )
        if cand_kind is None and not is_reg_binary_probe:
            continue
        if is_reg_binary_probe or (
            entry.mode_old in REGULAR_COMPACTABLE_MODES
            and entry.mode_new in REGULAR_COMPACTABLE_MODES
            and entry.status in ("A", "M", "D")
        ):
            if cand_kind in ("sha256sums", "json_manifest") and not manifest_verify_ok:
                continue
            if not _ZERO_OID_RX.fullmatch(entry.oid_old):
                blobs_to_read.append(entry.oid_old)
            if not _ZERO_OID_RX.fullmatch(entry.oid_new):
                blobs_to_read.append(entry.oid_new)

    has_nul_by_oid: dict[str, bool] = {}
    oversized_oids: set[str] = set()
    has_binary_probes = any(
        patches[e.path].is_binary
        and e.mode_old not in ("120000", "160000")
        and e.mode_new not in ("120000", "160000")
        for e in ordered_entries
    )
    blob_map = (
        _read_git_blobs_batch(
            repo,
            blobs_to_read,
            env,
            has_nul_out=has_nul_by_oid,
            oversized_oids_out=oversized_oids,
        )
        if blobs_to_read
        else {}
    )
    if blob_map is None and has_binary_probes:
        raise RuntimeError("git cat-file --batch failed during binary classification")

    ledger_entries: list[LedgerEntry] = []
    rendered_by_path: dict[str, str] = {}
    raw_patches_by_path: dict[str, str] = {}
    binary_fallback_manifest_paths: list[str] = []

    tentative_results: list[
        tuple[RangeEntry, str, str, str | None, str | None]
    ] = []

    synth_mixed_patches: dict[str, str] = {}
    for entry in ordered_entries:
        file_patch = patches[entry.path]
        cand_kind = _candidate_compaction_kind(entry.path)

        if cand_kind is not None:
            mode_ok = (
                entry.mode_old in REGULAR_COMPACTABLE_MODES
                and entry.mode_new in REGULAR_COMPACTABLE_MODES
                and entry.status in ("A", "M", "D")
            )
            if not mode_ok:
                fallback_reason = (
                    f"non-regular-100644 mode "
                    f"({entry.mode_old}->{entry.mode_new}, status={entry.status})"
                )
                if file_patch.is_binary:
                    binary_fallback_manifest_paths.append(entry.path)
                tentative_results.append(
                    (entry, "verbatim", file_patch.raw_text, None, fallback_reason)
                )
                continue

            if cand_kind in ("sha256sums", "json_manifest") and not manifest_verify_ok:
                fallback_reason = "wbverify committed-tree manifest verification failed"
                if file_patch.is_binary:
                    binary_fallback_manifest_paths.append(entry.path)
                tentative_results.append(
                    (entry, "verbatim", file_patch.raw_text, None, fallback_reason)
                )
                continue

            if blob_map is None:
                fallback_reason = "git cat-file --batch failed reading candidate blobs"
                if file_patch.is_binary:
                    binary_fallback_manifest_paths.append(entry.path)
                tentative_results.append(
                    (entry, "verbatim", file_patch.raw_text, None, fallback_reason)
                )
                continue

            old_text: str | None = None
            new_text: str | None = None
            decode_failed = False
            if not _ZERO_OID_RX.fullmatch(entry.oid_old):
                old_b = blob_map.get(entry.oid_old)
                if old_b is None:
                    decode_failed = True
                else:
                    try:
                        old_text = old_b.decode("utf-8", errors="strict")
                    except UnicodeDecodeError:
                        decode_failed = True
            if not _ZERO_OID_RX.fullmatch(entry.oid_new):
                new_b = blob_map.get(entry.oid_new)
                if new_b is None:
                    decode_failed = True
                else:
                    try:
                        new_text = new_b.decode("utf-8", errors="strict")
                    except UnicodeDecodeError:
                        decode_failed = True

            compacted: str | None = None
            if not decode_failed:
                if cand_kind == "sha256sums":
                    compacted = _compact_sha256sums_entry(entry, old_text, new_text)
                elif cand_kind == "json_manifest":
                    compacted = _compact_json_manifest_entry(entry, old_text, new_text)
                elif cand_kind == "cargo_lock":
                    compacted = _compact_cargo_lock_entry(entry, old_text, new_text)

            if compacted is not None:
                tentative_results.append(
                    (entry, "compacted_verified", compacted, cand_kind, None)
                )
            else:
                fallback_reason = f"strict {cand_kind} parser rejected blob content"
                if file_patch.is_binary:
                    binary_fallback_manifest_paths.append(entry.path)
                tentative_results.append(
                    (entry, "verbatim", file_patch.raw_text, None, fallback_reason)
                )
            continue

        if (
            file_patch.is_binary
            and entry.mode_old != "120000"
            and entry.mode_new != "120000"
            and entry.mode_old != "160000"
            and entry.mode_new != "160000"
        ):
            probe_oids = [
                oid
                for oid in (entry.oid_old, entry.oid_new)
                if not _ZERO_OID_RX.fullmatch(oid)
            ]
            if not probe_oids or any(oid not in has_nul_by_oid for oid in probe_oids):
                raise RuntimeError(f"missing binary NUL-probe classification for {entry.path!r}")
            all_nul_free = all(not has_nul_by_oid[oid] for oid in probe_oids)
            any_nul_free = any(not has_nul_by_oid[oid] for oid in probe_oids)
            if all_nul_free:
                binary_fallback_manifest_paths.append(entry.path)
                tentative_results.append((entry, "verbatim", file_patch.raw_text, None, None))
            elif any_nul_free:
                if any(
                    not has_nul_by_oid[oid]
                    and (oid in oversized_oids or blob_map is None or oid not in blob_map)
                    for oid in probe_oids
                ):
                    raise RuntimeError(
                        f"cannot verify oversized mixed binary/text transition for {entry.path!r}"
                    )
                assert blob_map is not None
                hdr_lines = [
                    f"diff --git a/{entry.path} b/{entry.path}\n",
                    f"index {entry.oid_old}..{entry.oid_new}\n",
                ]
                if not _ZERO_OID_RX.fullmatch(entry.oid_old) and not has_nul_by_oid[entry.oid_old]:
                    txt_old = blob_map[entry.oid_old].decode("utf-8", errors="surrogateescape")
                    old_lns = txt_old.splitlines()
                    hdr_lines.append(f"--- a/{entry.path}\n+++ /dev/null\n")
                    hdr_lines.append(f"@@ -1,{max(1, len(old_lns))} +0,0 @@\n")
                    hdr_lines.extend(f"-{ln}\n" for ln in old_lns)
                else:
                    txt_new = blob_map[entry.oid_new].decode("utf-8", errors="surrogateescape")
                    new_lns = txt_new.splitlines()
                    hdr_lines.append(f"--- /dev/null\n+++ b/{entry.path}\n")
                    hdr_lines.append(f"@@ -0,0 +1,{max(1, len(new_lns))} @@\n")
                    hdr_lines.extend(f"+{ln}\n" for ln in new_lns)
                synth_diff = "".join(hdr_lines)
                synth_mixed_patches[entry.path] = synth_diff
                tentative_results.append((entry, "verbatim", synth_diff, None, None))
            else:
                notice_text = _format_binary_notice(entry, file_patch.raw_text)
                tentative_results.append((entry, "binary_notice", notice_text, None, None))
        else:
            tentative_results.append((entry, "verbatim", file_patch.raw_text, None, None))

    forced_text_patches: dict[str, _ParsedFilePatch] = {}
    if binary_fallback_manifest_paths:
        forced_text_patches = _fetch_raw_patches(
            repo,
            diff_range_args,
            set(binary_fallback_manifest_paths),
            env,
            force_text_paths=binary_fallback_manifest_paths,
        )

    for entry, disposition, rendered_text, comp_kind, fb_reason in tentative_results:
        raw_patch_text = patches[entry.path].raw_text
        raw_sha = entry.raw_patch_sha256
        if entry.path in forced_text_patches:
            raw_patch_text = forced_text_patches[entry.path].raw_text
            rendered_text = raw_patch_text
            raw_sha = _sha256_text(raw_patch_text)
        elif entry.path in synth_mixed_patches:
            raw_patch_text = synth_mixed_patches[entry.path]
            rendered_text = raw_patch_text
            raw_sha = _sha256_text(raw_patch_text)

        raw_patches_by_path[entry.path] = raw_patch_text
        rendered_by_path[entry.path] = rendered_text
        covered_sha = _sha256_text(rendered_text)
        ledger_entries.append(
            LedgerEntry(
                path=entry.path,
                mode_old=entry.mode_old,
                mode_new=entry.mode_new,
                oid_old=entry.oid_old,
                oid_new=entry.oid_new,
                status=entry.status,
                disposition=disposition,
                raw_patch_sha256=raw_sha,
                covered_sha256=covered_sha,
                compaction_kind=comp_kind,
                fallback_reason=fb_reason,
            )
        )

    ledger_digest_payload = json.dumps(
        [le.to_dict() for le in ledger_entries],
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("ascii")
    ledger_sha = hashlib.sha256(ledger_digest_payload).hexdigest()

    return TransformationLedger(
        base_oid=base_oid,
        target_oid=target_oid,
        range_inventory_sha256=inv_sha,
        manifest_verify_ok=manifest_verify_ok,
        manifest_verify_errors=manifest_verify_errors,
        entries=tuple(ledger_entries),
        ledger_sha256=ledger_sha,
        rendered_by_path=rendered_by_path,
        raw_patches_by_path=raw_patches_by_path,
    )


def _sanitize_slug(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", raw.lower()).strip("-_")
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    return cleaned or "misc"


def _is_test_path(path: str) -> bool:
    norm = path.replace("\\", "/")
    parts = norm.split("/")
    if "tests" in parts[:-1]:
        return True
    base = parts[-1].lower()
    stem, ext = posixpath.splitext(base)
    if ext in (".py", ".rs"):
        if stem.startswith("test_") or stem.endswith(("_test", "_tests")):
            return True
    return False


def _crate_or_top_scope(path: str) -> str:
    parts = path.split("/")
    if len(parts) >= 2 and parts[0] in ("crates", "tools"):
        return f"{parts[0]}/{parts[1]}"
    return ""


def _extract_source_stem(path: str) -> str | None:
    if _is_test_path(path):
        return None
    parts = path.split("/")
    base = parts[-1]
    stem, ext = posixpath.splitext(base)

    is_rust_src = ext == ".rs" and "src" in parts[:-1]
    is_py_lib = ext == ".py" and parts[0] == "lib" and stem != "__init__"
    is_bin = parts[0] == "bin"
    is_shader = ext in (".wesl", ".wgsl")
    if not (is_rust_src or is_py_lib or is_bin or is_shader):
        return None

    if ext == ".rs" and stem in ("mod", "lib", "main"):
        if len(parts) >= 2 and parts[-2] != "src":
            stem = parts[-2]
        elif len(parts) >= 3 and parts[0] in ("crates", "tools"):
            stem = parts[1]
        else:
            return None

    norm = stem.lower().replace("-", "_").strip("_")
    return norm if len(norm) >= 3 else None


def _subsystem_slug_for_path(path: str) -> str:
    parts = path.split("/")
    if len(parts) >= 2 and parts[0] == "crates":
        pkg = parts[1]
        if len(parts) >= 5 and parts[2] == "src":
            return _sanitize_slug(f"{pkg}-{parts[3]}")
        return _sanitize_slug(pkg)
    if len(parts) >= 2 and parts[0] == "tools":
        return _sanitize_slug(f"tools-{parts[1]}")
    if parts[0] == "src":
        if len(parts) >= 3:
            return _sanitize_slug(f"src-{parts[1]}")
        return "src"
    if parts[0] in ("lib", "bin", "shaders", "scripts", "assets", "tests", "hooks", "skills"):
        return _sanitize_slug(parts[0])
    return "workspace"


def _extract_referenced_identifiers_from_patch(patch_text: str) -> set[str]:
    refs: set[str] = set()
    for raw_line in patch_text.splitlines():
        if raw_line.startswith(("+++", "---", "@@", "diff --git")):
            continue
        match = _IMPORT_OR_USE_LINE_RX.match(raw_line)
        if not match:
            continue
        for ident in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", match.group(1)):
            low = ident.lower()
            if len(low) >= 3:
                refs.add(low)
    return refs


def _match_tests_to_sources(
    entries: Sequence[LedgerEntry],
    raw_patches_by_path: dict[str, str],
) -> tuple[dict[str, list[str]], list[str]]:
    """Return ``(source_to_matched_tests, standalone_paths)`` preserving deterministic order."""
    source_stems: list[tuple[str, str, str]] = []
    for entry in entries:
        if entry.disposition != "verbatim":
            continue
        norm_stem = _extract_source_stem(entry.path)
        if norm_stem:
            source_stems.append((entry.path, norm_stem, _crate_or_top_scope(entry.path)))

    matched_tests_for_src: dict[str, list[str]] = {src_p: [] for src_p, _, _ in source_stems}
    claimed_tests: set[str] = set()

    for entry in entries:
        if entry.disposition != "verbatim" or not _is_test_path(entry.path):
            continue
        test_path = entry.path
        test_scope = _crate_or_top_scope(test_path)
        test_base = posixpath.splitext(posixpath.basename(test_path))[0].lower().replace("-", "_")
        import_refs: set[str] | None = None

        best_key: tuple[int, int, int, str] | None = None
        best_src: str | None = None

        for src_path, stem, src_scope in source_stems:
            same_scope = 1 if (test_scope == src_scope) else 0
            match_tier = 0
            if test_base in (f"test_{stem}", f"{stem}_test", f"{stem}_tests"):
                match_tier = 3
            elif f"_{stem}_" in f"_{test_base}_":
                match_tier = 2
            else:
                if import_refs is None:
                    import_refs = _extract_referenced_identifiers_from_patch(
                        raw_patches_by_path.get(test_path, "")
                    )
                if stem in import_refs:
                    match_tier = 1

            if match_tier == 0:
                continue

            # Higher tier, same crate scope, longer stem, then earlier lexicographic src_path.
            cand_rank = (match_tier, same_scope, len(stem))
            if best_key is None or cand_rank > best_key[:3] or (
                cand_rank == best_key[:3] and src_path < best_key[3]
            ):
                best_key = (match_tier, same_scope, len(stem), src_path)
                best_src = src_path

        if best_src is not None:
            matched_tests_for_src[best_src].append(test_path)
            claimed_tests.add(test_path)

    for src_p in matched_tests_for_src:
        matched_tests_for_src[src_p].sort()

    standalone = [e.path for e in entries if e.path not in claimed_tests]
    return matched_tests_for_src, standalone


def _utf8_safe_cut(buf: bytes, start: int, target_end: int) -> int:
    end = min(len(buf), target_end)
    max_back = max(start, end - 3)
    while end > max_back and end < len(buf) and (buf[end] & 0xC0) == 0x80:
        end -= 1
    if end <= start:
        end = min(len(buf), start + 1)
        max_fwd = min(len(buf), start + 4)
        while end < max_fwd and (buf[end] & 0xC0) == 0x80:
            end += 1
    return end


def _split_oversized_line_into_byte_slices(
    raw_line: str,
    line_num: int,
    max_payload_chars: int,
    max_payload_dense: int,
    *,
    single_line_char_cap: int = MAX_SINGLE_LINE_CHARS,
) -> list[str]:
    has_nl = raw_line.endswith("\n")
    stripped = raw_line[:-1] if has_nl else raw_line
    prefix = stripped[0] if stripped else "+"
    content = stripped[1:] if stripped else ""
    content_bytes = content.encode("utf-8", errors="surrogateescape")
    total_bytes = len(content_bytes)

    marker_overhead_chars = 160
    marker_overhead_dense = 55
    seg_char_cap = max(
        64,
        min(single_line_char_cap - 256, max_payload_chars - marker_overhead_chars),
    )
    seg_dense_cap = max(32, max_payload_dense - marker_overhead_dense)

    raw_segments: list[tuple[int, int, str]] = []
    offset = 0
    while offset < total_bytes or (total_bytes == 0 and not raw_segments):
        if total_bytes == 0:
            raw_segments.append((0, 0, ""))
            break
        guess_bytes = min(total_bytes - offset, seg_char_cap * 4)
        hi = _utf8_safe_cut(content_bytes, offset, offset + guess_bytes)
        seg_str = content_bytes[offset:hi].decode("utf-8", errors="surrogateescape")
        if len(seg_str) > seg_char_cap:
            encoded_trimmed = seg_str[:seg_char_cap].encode("utf-8", errors="surrogateescape")
            hi = offset + len(encoded_trimmed)
            seg_str = content_bytes[offset:hi].decode("utf-8", errors="surrogateescape")

        while _dense_token_count(seg_str) > seg_dense_cap and hi - offset > 1:
            cur_dense = _dense_token_count(seg_str)
            ratio = max(0.25, min(0.85, seg_dense_cap / max(1, cur_dense)))
            shrunk = max(1, int((hi - offset) * ratio))
            next_hi = _utf8_safe_cut(content_bytes, offset, offset + shrunk)
            if next_hi >= hi:
                next_hi = _utf8_safe_cut(content_bytes, offset, hi - 1)
            if next_hi >= hi:
                next_hi = hi - 1
            if next_hi <= offset:
                break
            hi = next_hi
            seg_str = content_bytes[offset:hi].decode("utf-8", errors="surrogateescape")

        raw_segments.append((offset, hi, seg_str))
        offset = hi

    total_segs = len(raw_segments)
    has_nl_flag = "1" if has_nl else "0"
    prefix_json = json.dumps(prefix, ensure_ascii=True)
    formatted_slices: list[str] = []
    for idx, (b_start, b_end, seg_str) in enumerate(raw_segments, 1):
        marker = (
            f"# [wb-shard byte-slice seg={idx}/{total_segs} has_nl={has_nl_flag} "
            f"prefix={prefix_json}] "
            f"[line {line_num} byte_slice {b_start}..{b_end} of {total_bytes}]\n"
        )
        formatted_slices.append(f"{marker}{prefix}{seg_str}\n")
    return formatted_slices


def _make_hunk_anchor(
    path: str,
    disposition: str,
    hunk_header: str,
    old_range: str,
    new_range: str,
    chunk_text: str,
    *,
    window_index: int = 1,
    window_total: int = 1,
) -> dict[str, Any]:
    return {
        "path": path,
        "file_path": path,
        "disposition": disposition,
        "hunk_header": hunk_header.rstrip("\r\n"),
        "old_range": old_range,
        "new_range": new_range,
        "window_index": window_index,
        "window_total": window_total,
        "hunk_context_digest": _sha256_text(chunk_text)[:24],
    }


def _wrap_verbatim_block(path: str, inner_text: str, *, trailing_nl: bool = True) -> str:
    path_json = json.dumps(path, ensure_ascii=True)
    nl_flag = "1" if trailing_nl else "0"
    body = inner_text if inner_text.endswith("\n") else (inner_text + "\n")
    return (
        f"# [wb-shard begin-verbatim path={path_json} trailing_nl={nl_flag}]\n"
        f"{body}"
        f"{_END_VERBATIM_LINE}\n"
    )


def _split_oversized_hunk(
    path: str,
    preamble_lines: tuple[str, ...],
    hunk: _DiffHunk,
    *,
    emit_real_preamble_on_first: bool,
    working_char_cap: int,
    working_token_cap: int,
) -> list[_ShardChunk]:
    path_json = json.dumps(path, ensure_ascii=True)
    preamble_text = "".join(preamble_lines)
    sample_wrapper = _wrap_verbatim_block(
        path,
        (
            f"{_REPEAT_CONTEXT_START} path={path_json}]\n"
            f"{preamble_text}"
            f"{hunk.header_line}"
            f"{_REPEAT_CONTEXT_END_PREFIX} "
            "[window 999999/999999: old 9999999..9999999, new 9999999..9999999]\n"
        ),
        trailing_nl=True,
    )
    frame_chars = len(sample_wrapper) + 64
    frame_dense = _dense_token_count(sample_wrapper) + 24

    max_payload_chars = max(
        256,
        min(working_char_cap - frame_chars, 3 * working_token_cap - frame_chars),
    )
    max_payload_dense = max(96, working_token_cap - frame_dense)

    # Tuple: (lines, old_first, old_last, new_first, new_last, fb_old, fb_new, trailing_nl)
    raw_windows: list[
        tuple[list[str], int | None, int | None, int | None, int | None, int, int, bool]
    ] = []

    cur_lines: list[str] = []
    cur_chars = 0
    cur_dense = 0
    old_first: int | None = None
    old_last: int | None = None
    new_first: int | None = None
    new_last: int | None = None
    cur_old = hunk.old_start
    cur_new = hunk.new_start
    win_anchor_old = cur_old
    win_anchor_new = cur_new
    cur_trailing_nl = True

    def _flush_window() -> None:
        nonlocal cur_chars, cur_dense, old_first, old_last, new_first, new_last
        nonlocal win_anchor_old, win_anchor_new, cur_trailing_nl
        if not cur_lines:
            return
        raw_windows.append(
            (
                list(cur_lines),
                old_first,
                old_last,
                new_first,
                new_last,
                win_anchor_old,
                win_anchor_new,
                cur_trailing_nl,
            )
        )
        cur_lines.clear()
        cur_chars = 0
        cur_dense = 0
        old_first = None
        old_last = None
        new_first = None
        new_last = None
        win_anchor_old = cur_old
        win_anchor_new = cur_new
        cur_trailing_nl = True

    for raw_line in hunk.body_lines:
        prefix = raw_line[0] if raw_line else ""
        line_chars = len(raw_line)
        line_dense = _dense_token_count(raw_line)
        needs_byte_slice = (
            line_chars > MAX_SINGLE_LINE_CHARS
            or line_chars > max_payload_chars
            or line_dense > max_payload_dense
        )

        if needs_byte_slice:
            _flush_window()
            line_num = cur_old if prefix == "-" else cur_new
            byte_slices = _split_oversized_line_into_byte_slices(
                raw_line,
                line_num,
                max_payload_chars,
                max_payload_dense,
            )
            touched_old = cur_old if prefix in (" ", "-") else None
            touched_new = cur_new if prefix in (" ", "+") else None
            for slice_block in byte_slices:
                raw_windows.append(
                    (
                        [slice_block],
                        touched_old,
                        touched_old,
                        touched_new,
                        touched_new,
                        cur_old,
                        cur_new,
                        True,
                    )
                )
            if prefix == " ":
                cur_old += 1
                cur_new += 1
            elif prefix == "-":
                cur_old += 1
            elif prefix == "+":
                cur_new += 1
            win_anchor_old = cur_old
            win_anchor_new = cur_new
            continue

        if cur_lines and (
            cur_chars + line_chars > max_payload_chars
            or cur_dense + line_dense > max_payload_dense
        ):
            _flush_window()

        if not cur_lines:
            win_anchor_old = cur_old
            win_anchor_new = cur_new
        cur_lines.append(raw_line)
        cur_chars += line_chars
        cur_dense += line_dense
        cur_trailing_nl = raw_line.endswith("\n")

        if prefix == " ":
            if old_first is None:
                old_first = cur_old
            old_last = cur_old
            if new_first is None:
                new_first = cur_new
            new_last = cur_new
            cur_old += 1
            cur_new += 1
        elif prefix == "-":
            if old_first is None:
                old_first = cur_old
            old_last = cur_old
            cur_old += 1
        elif prefix == "+":
            if new_first is None:
                new_first = cur_new
            new_last = cur_new
            cur_new += 1

    _flush_window()

    total_windows = len(raw_windows)
    chunks: list[_ShardChunk] = []
    for win_idx, (
        win_lines,
        o_first,
        o_last,
        n_first,
        n_last,
        fb_old,
        fb_new,
        trailing_nl,
    ) in enumerate(raw_windows, 1):
        old_range = f"{o_first}..{o_last}" if o_first is not None else f"{fb_old}..{fb_old}"
        new_range = f"{n_first}..{n_last}" if n_first is not None else f"{fb_new}..{fb_new}"
        win_label = f"[window {win_idx}/{total_windows}: old {old_range}, new {new_range}]"
        payload = "".join(win_lines)

        if win_idx == 1:
            if emit_real_preamble_on_first:
                header_part = (
                    f"{preamble_text}{hunk.header_line}{_WINDOW_MARKER_PREFIX} {win_label}\n"
                )
            else:
                header_part = (
                    f"{_REPEAT_PREAMBLE_START} path={path_json}]\n"
                    f"{preamble_text}"
                    f"{_REPEAT_PREAMBLE_END}\n"
                    f"{hunk.header_line}"
                    f"{_WINDOW_MARKER_PREFIX} {win_label}\n"
                )
        else:
            header_part = (
                f"{_REPEAT_CONTEXT_START} path={path_json}]\n"
                f"{preamble_text}"
                f"{hunk.header_line}"
                f"{_REPEAT_CONTEXT_END_PREFIX} {win_label}\n"
            )

        wrapped = _wrap_verbatim_block(path, header_part + payload, trailing_nl=trailing_nl)
        anchor = _make_hunk_anchor(
            path,
            "verbatim",
            hunk.header_line,
            old_range,
            new_range,
            payload,
            window_index=win_idx,
            window_total=total_windows,
        )
        chunks.append(
            _ShardChunk(
                path=path,
                disposition="verbatim",
                text=wrapped,
                char_count=len(wrapped),
                dense_tokens=_dense_token_count(wrapped),
                anchors=(anchor,),
            )
        )
    return chunks


def _build_verbatim_chunks_for_file(
    parsed_patch: _ParsedFilePatch,
    working_char_cap: int,
    working_token_cap: int,
) -> list[_ShardChunk]:
    if parsed_patch.extra_sections:
        first_only = _ParsedFilePatch(
            path=parsed_patch.path,
            raw_text=parsed_patch.first_section_raw or parsed_patch.raw_text,
            preamble_lines=parsed_patch.preamble_lines,
            hunks=parsed_patch.hunks,
            is_binary=parsed_patch.is_binary,
        )
        combined_chunks: list[_ShardChunk] = []
        for sub_sec in (first_only, *parsed_patch.extra_sections):
            combined_chunks.extend(
                _build_verbatim_chunks_for_file(sub_sec, working_char_cap, working_token_cap)
            )
        return combined_chunks
    path = parsed_patch.path
    raw_text = parsed_patch.raw_text
    has_trailing_nl = raw_text.endswith("\n") or raw_text == ""
    full_wrapped = _wrap_verbatim_block(path, raw_text, trailing_nl=has_trailing_nl)
    full_chars = len(full_wrapped)
    full_dense = _dense_token_count(full_wrapped)
    has_oversized_single_line = any(
        len(ln) > MAX_SINGLE_LINE_CHARS for hunk in parsed_patch.hunks for ln in hunk.body_lines
    )

    if (
        not has_oversized_single_line
        and full_chars <= working_char_cap
        and _tokens_from_counts(full_chars, full_dense) <= working_token_cap
    ):
        if parsed_patch.hunks:
            anchors = tuple(
                _make_hunk_anchor(
                    path,
                    "verbatim",
                    h.header_line,
                    f"{h.old_start}..{max(h.old_start, h.old_start + h.old_count - 1)}"
                    if h.old_count > 0
                    else f"{h.old_start}..{h.old_start}",
                    f"{h.new_start}..{max(h.new_start, h.new_start + h.new_count - 1)}"
                    if h.new_count > 0
                    else f"{h.new_start}..{h.new_start}",
                    "".join(h.body_lines),
                )
                for h in parsed_patch.hunks
            )
        else:
            anchors = (
                _make_hunk_anchor(path, "verbatim", "file-header-only", "0..0", "0..0", raw_text),
            )
        return [
            _ShardChunk(
                path=path,
                disposition="verbatim",
                text=full_wrapped,
                char_count=full_chars,
                dense_tokens=full_dense,
                anchors=anchors,
            )
        ]

    if not parsed_patch.hunks:
        return [
            _ShardChunk(
                path=path,
                disposition="verbatim",
                text=full_wrapped,
                char_count=full_chars,
                dense_tokens=full_dense,
                anchors=(
                    _make_hunk_anchor(
                        path, "verbatim", "file-header-only", "0..0", "0..0", raw_text
                    ),
                ),
            )
        ]

    preamble_text = "".join(parsed_patch.preamble_lines)
    path_json = json.dumps(path, ensure_ascii=True)
    chunks: list[_ShardChunk] = []
    emitted_any = False

    pending_hunks: list[_DiffHunk] = []
    pending_body_parts: list[str] = []
    pending_chars = 0
    pending_dense = 0

    def _group_header_text(is_first: bool) -> str:
        if is_first:
            return preamble_text
        return (
            f"{_REPEAT_PREAMBLE_START} path={path_json}]\n"
            f"{preamble_text}"
            f"{_REPEAT_PREAMBLE_END}\n"
        )

    def _flush_pending_hunks() -> None:
        nonlocal emitted_any, pending_chars, pending_dense
        if not pending_hunks:
            return
        hdr_txt = _group_header_text(not emitted_any)
        inner = hdr_txt + "".join(pending_body_parts)
        last_lines = pending_hunks[-1].body_lines
        trailing_nl = last_lines[-1].endswith("\n") if last_lines else True
        wrapped = _wrap_verbatim_block(path, inner, trailing_nl=trailing_nl)
        anchors = tuple(
            _make_hunk_anchor(
                path,
                "verbatim",
                h.header_line,
                f"{h.old_start}..{max(h.old_start, h.old_start + h.old_count - 1)}"
                if h.old_count > 0
                else f"{h.old_start}..{h.old_start}",
                f"{h.new_start}..{max(h.new_start, h.new_start + h.new_count - 1)}"
                if h.new_count > 0
                else f"{h.new_start}..{h.new_start}",
                "".join(h.body_lines),
            )
            for h in pending_hunks
        )
        chunks.append(
            _ShardChunk(
                path=path,
                disposition="verbatim",
                text=wrapped,
                char_count=len(wrapped),
                dense_tokens=_dense_token_count(wrapped),
                anchors=anchors,
            )
        )
        emitted_any = True
        pending_hunks.clear()
        pending_body_parts.clear()
        pending_chars = 0
        pending_dense = 0

    sample_empty_wrap = _wrap_verbatim_block(path, "\n")
    sample_group_hdr = _group_header_text(False)
    wrapper_overhead_chars = len(sample_empty_wrap) + len(sample_group_hdr)
    wrapper_overhead_dense = _dense_token_count(sample_empty_wrap) + _dense_token_count(
        sample_group_hdr
    )

    for hunk in parsed_patch.hunks:
        hunk_has_oversized_line = any(len(ln) > MAX_SINGLE_LINE_CHARS for ln in hunk.body_lines)
        hunk_raw = hunk.header_line + "".join(hunk.body_lines)
        h_chars = len(hunk_raw)
        h_dense = _dense_token_count(hunk_raw)

        single_hunk_fits = (
            not hunk_has_oversized_line
            and (wrapper_overhead_chars + h_chars <= working_char_cap)
            and (
                _tokens_from_counts(
                    wrapper_overhead_chars + h_chars,
                    wrapper_overhead_dense + h_dense,
                )
                <= working_token_cap
            )
        )
        if not single_hunk_fits:
            _flush_pending_hunks()
            window_chunks = _split_oversized_hunk(
                path,
                parsed_patch.preamble_lines,
                hunk,
                emit_real_preamble_on_first=not emitted_any,
                working_char_cap=working_char_cap,
                working_token_cap=working_token_cap,
            )
            chunks.extend(window_chunks)
            emitted_any = True
            continue

        if pending_hunks:
            cand_chars = wrapper_overhead_chars + pending_chars + h_chars
            cand_dense = wrapper_overhead_dense + pending_dense + h_dense
            if (
                cand_chars > working_char_cap
                or _tokens_from_counts(cand_chars, cand_dense) > working_token_cap
            ):
                _flush_pending_hunks()

        pending_hunks.append(hunk)
        pending_body_parts.append(hunk_raw)
        pending_chars += h_chars
        pending_dense += h_dense

    _flush_pending_hunks()
    return chunks


def _build_compacted_or_binary_chunks(
    entry: LedgerEntry,
    rendered_text: str,
    working_char_cap: int,
    working_token_cap: int,
) -> list[_ShardChunk]:
    path_json = json.dumps(entry.path, ensure_ascii=True)
    if entry.disposition == "binary_notice":
        wrapped = (
            f"# [wb-shard begin-binary path={path_json} "
            f'covered_sha256="{entry.covered_sha256}"]\n'
            f"{rendered_text}"
            f"{_END_BINARY_LINE}\n"
        )
        anchor = _make_hunk_anchor(
            entry.path, "binary_notice", "binary-notice", "0..0", "0..0", rendered_text
        )
        return [
            _ShardChunk(
                path=entry.path,
                disposition="binary_notice",
                text=wrapped,
                char_count=len(wrapped),
                dense_tokens=_dense_token_count(wrapped),
                anchors=(anchor,),
            )
        ]

    kind = entry.compaction_kind or "compacted"
    single_wrapped = (
        f'# [wb-shard begin-compacted path={path_json} kind="{kind}" '
        f'part=1/1 covered_sha256="{entry.covered_sha256}"]\n'
        f"{rendered_text}"
        f"{_END_COMPACTED_LINE}\n"
    )
    s_chars = len(single_wrapped)
    s_dense = _dense_token_count(single_wrapped)
    if s_chars <= working_char_cap and _tokens_from_counts(s_chars, s_dense) <= working_token_cap:
        anchor = _make_hunk_anchor(
            entry.path, "compacted_verified", f"compacted:{kind}", "0..0", "0..0", rendered_text
        )
        return [
            _ShardChunk(
                path=entry.path,
                disposition="compacted_verified",
                text=single_wrapped,
                char_count=s_chars,
                dense_tokens=s_dense,
                anchors=(anchor,),
            )
        ]

    # Split oversized compacted summary (e.g. initial 3,000-crate Cargo.lock) across line windows.
    overhead_chars = 260
    overhead_dense = 90
    max_part_chars = max(
        512,
        min(working_char_cap - overhead_chars, 3 * working_token_cap - overhead_chars),
    )
    max_part_dense = max(128, working_token_cap - overhead_dense)

    parts_lines: list[list[str]] = []
    cur_part: list[str] = []
    cur_c = 0
    cur_d = 0
    for raw_ln in rendered_text.splitlines(keepends=True):
        if len(raw_ln) > max_part_chars or _dense_token_count(raw_ln) > max_part_dense:
            if cur_part:
                parts_lines.append(cur_part)
                cur_part = []
                cur_c = 0
                cur_d = 0
            pos = 0
            n_ch = len(raw_ln)
            base_step = max(64, min(max_part_chars // 2, max_part_dense))
            while pos < n_ch:
                end_p = min(n_ch, pos + base_step)
                seg = raw_ln[pos:end_p]
                while _dense_token_count(seg) > max_part_dense and end_p - pos > 1:
                    end_p = pos + max(1, (end_p - pos) // 2)
                    seg = raw_ln[pos:end_p]
                parts_lines.append([seg])
                pos = end_p
            continue
        lc = len(raw_ln)
        ld = _dense_token_count(raw_ln)
        if cur_part and (cur_c + lc > max_part_chars or cur_d + ld > max_part_dense):
            parts_lines.append(cur_part)
            cur_part = []
            cur_c = 0
            cur_d = 0
        cur_part.append(raw_ln)
        cur_c += lc
        cur_d += ld
    if cur_part:
        parts_lines.append(cur_part)

    total_parts = len(parts_lines)
    chunks: list[_ShardChunk] = []
    for p_idx, p_lines in enumerate(parts_lines, 1):
        part_body = "".join(p_lines)
        has_nl_flag = "1" if part_body.endswith("\n") else "0"
        body_nl = part_body if part_body.endswith("\n") else (part_body + "\n")
        wrapped = (
            f'# [wb-shard begin-compacted path={path_json} kind="{kind}" '
            f"part={p_idx}/{total_parts} trailing_nl={has_nl_flag} "
            f'covered_sha256="{entry.covered_sha256}"]\n'
            f"{body_nl}"
            f"{_END_COMPACTED_LINE}\n"
        )
        anchor = _make_hunk_anchor(
            entry.path,
            "compacted_verified",
            f"compacted:{kind}",
            "0..0",
            "0..0",
            part_body,
            window_index=p_idx,
            window_total=total_parts,
        )
        chunks.append(
            _ShardChunk(
                path=entry.path,
                disposition="compacted_verified",
                text=wrapped,
                char_count=len(wrapped),
                dense_tokens=_dense_token_count(wrapped),
                anchors=(anchor,),
            )
        )
    return chunks


def verify_lossless_reconstruction(
    ledger: TransformationLedger,
    shards: Sequence[ReviewShard],
) -> None:
    """Programmatically verify 100% lossless diff reconstruction and 1:1 ledger coverage.

    Raises ``AssertionError`` if any ``RangeEntry``/``LedgerEntry`` path is missing or if
    concatenating ``verbatim`` chunks across content shards drops or alters a single byte.
    """
    content_shards = [s for s in shards if not s.is_synthesis]
    if not ledger.entries:
        if content_shards:
            raise AssertionError("expected zero content shards for empty ledger")
        return

    reconstructed_verbatim: dict[str, list[str]] = {}
    reconstructed_compacted: dict[str, list[tuple[int, int, str]]] = {}
    reconstructed_binary: dict[str, list[str]] = {}
    pending_slices_by_path: dict[str, tuple[list[str], str, bool, int]] = {}

    for shard in content_shards:
        lines = shard.body.splitlines(keepends=True)
        idx = 0
        n_lines = len(lines)
        while idx < n_lines:
            line = lines[idx]
            stripped = line.rstrip("\r\n")

            m_verb = _BEGIN_VERBATIM_RX.match(stripped)
            if m_verb:
                v_path = json.loads(m_verb.group(1))
                trailing_nl = m_verb.group(2) == "1"
                idx += 1
                chunk_lines: list[str] = []
                in_repeat_preamble = False
                in_repeat_context = False

                while idx < n_lines:
                    inner = lines[idx]
                    inner_s = inner.rstrip("\r\n")
                    if inner_s == _END_VERBATIM_LINE:
                        idx += 1
                        break
                    if inner_s.startswith(_REPEAT_PREAMBLE_START):
                        in_repeat_preamble = True
                        idx += 1
                        continue
                    if in_repeat_preamble:
                        if inner_s == _REPEAT_PREAMBLE_END:
                            in_repeat_preamble = False
                        idx += 1
                        continue
                    if inner_s.startswith(_REPEAT_CONTEXT_START):
                        in_repeat_context = True
                        idx += 1
                        continue
                    if in_repeat_context:
                        if inner_s.startswith(_REPEAT_CONTEXT_END_PREFIX):
                            in_repeat_context = False
                        idx += 1
                        continue
                    if inner_s.startswith(_WINDOW_MARKER_PREFIX):
                        idx += 1
                        continue

                    m_slice = _BYTE_SLICE_RX.match(inner_s)
                    if m_slice:
                        seg_idx = int(m_slice.group(1))
                        seg_tot = int(m_slice.group(2))
                        seg_has_nl = m_slice.group(3) == "1"
                        seg_pfx = json.loads(m_slice.group(4))
                        idx += 1
                        if idx >= n_lines:
                            raise AssertionError(f"truncated byte-slice payload in {shard.slug}")
                        payload_ln = lines[idx]
                        if payload_ln.endswith("\n"):
                            payload_ln = payload_ln[:-1]
                        if not payload_ln.startswith(seg_pfx):
                            raise AssertionError(
                                f"byte-slice prefix mismatch on {v_path!r} in {shard.slug}"
                            )
                        seg_content = payload_ln[len(seg_pfx) :]
                        if seg_idx == 1:
                            if v_path in pending_slices_by_path:
                                raise AssertionError(
                                    f"unclosed previous byte-slice on {v_path!r}"
                                )
                            cur_segs = [seg_content]
                            pending_slices_by_path[v_path] = (
                                cur_segs,
                                seg_pfx,
                                seg_has_nl,
                                seg_tot,
                            )
                        else:
                            state = pending_slices_by_path.get(v_path)
                            if state is None or len(state[0]) != seg_idx - 1 or state[3] != seg_tot:
                                raise AssertionError(
                                    f"out-of-sequence byte-slice {seg_idx}/{seg_tot} on {v_path!r}"
                                )
                            state[0].append(seg_content)
                        cur_state = pending_slices_by_path[v_path]
                        if seg_idx == cur_state[3]:
                            rebuilt_line = (
                                cur_state[1]
                                + "".join(cur_state[0])
                                + ("\n" if cur_state[2] else "")
                            )
                            chunk_lines.append(rebuilt_line)
                            del pending_slices_by_path[v_path]
                        idx += 1
                        continue

                    chunk_lines.append(inner)
                    idx += 1

                if not trailing_nl and chunk_lines and chunk_lines[-1].endswith("\n"):
                    chunk_lines[-1] = chunk_lines[-1][:-1]
                reconstructed_verbatim.setdefault(v_path, []).extend(chunk_lines)
                continue

            m_comp = _BEGIN_COMPACTED_RX.match(stripped)
            if m_comp:
                c_path = json.loads(m_comp.group(1))
                part_idx = int(m_comp.group(3))
                part_tot = int(m_comp.group(4))
                c_has_nl = m_comp.group(5) != "0"
                idx += 1
                c_lines: list[str] = []
                while idx < n_lines:
                    if lines[idx].rstrip("\r\n") == _END_COMPACTED_LINE:
                        idx += 1
                        break
                    c_lines.append(lines[idx])
                    idx += 1
                c_joined = "".join(c_lines)
                if not c_has_nl and c_joined.endswith("\n"):
                    c_joined = c_joined[:-1]
                reconstructed_compacted.setdefault(c_path, []).append(
                    (part_idx, part_tot, c_joined)
                )
                continue

            m_bin = _BEGIN_BINARY_RX.match(stripped)
            if m_bin:
                b_path = json.loads(m_bin.group(1))
                idx += 1
                b_lines: list[str] = []
                while idx < n_lines:
                    if lines[idx].rstrip("\r\n") == _END_BINARY_LINE:
                        idx += 1
                        break
                    b_lines.append(lines[idx])
                    idx += 1
                reconstructed_binary.setdefault(b_path, []).append("".join(b_lines))
                continue

            idx += 1

    if pending_slices_by_path:
        raise AssertionError(
            f"incomplete byte-slice segments remaining for: {sorted(pending_slices_by_path.keys())}"
        )

    ledger_by_path = ledger.by_path()
    if len(ledger_by_path) != len(ledger.entries):
        raise AssertionError("duplicate path detected in TransformationLedger")

    seen_all_paths = (
        set(reconstructed_verbatim.keys())
        | set(reconstructed_compacted.keys())
        | set(reconstructed_binary.keys())
    )
    expected_paths = set(ledger_by_path.keys())
    if seen_all_paths != expected_paths:
        missing = sorted(expected_paths - seen_all_paths)
        extra = sorted(seen_all_paths - expected_paths)
        raise AssertionError(
            f"shard path coverage mismatch vs TransformationLedger "
            f"(missing={missing}, extra={extra})"
        )

    for entry in ledger.entries:
        if entry.disposition == "verbatim":
            rebuilt = "".join(reconstructed_verbatim.get(entry.path, []))
            expected_raw = ledger.raw_patches_by_path[entry.path]
            if rebuilt != expected_raw:
                raise AssertionError(
                    f"lossless verbatim reconstruction failed for {entry.path!r}: "
                    f"expected {len(expected_raw)} chars, got {len(rebuilt)} chars"
                )
            rebuilt_sha = _sha256_text(rebuilt)
            if rebuilt_sha != entry.raw_patch_sha256 or rebuilt_sha != entry.covered_sha256:
                raise AssertionError(
                    f"verbatim SHA-256 mismatch for {entry.path!r}: "
                    f"{rebuilt_sha} != {entry.raw_patch_sha256}"
                )
        elif entry.disposition == "compacted_verified":
            parts = reconstructed_compacted.get(entry.path, [])
            if not parts:
                raise AssertionError(f"missing compacted block for {entry.path!r}")
            expected_tot = parts[0][1]
            if [p[0] for p in parts] != list(range(1, expected_tot + 1)):
                raise AssertionError(f"out-of-order compacted parts for {entry.path!r}")
            rebuilt_comp = "".join(p[2] for p in parts)
            if _sha256_text(rebuilt_comp) != entry.covered_sha256:
                raise AssertionError(f"compacted covered_sha256 mismatch for {entry.path!r}")
        elif entry.disposition == "binary_notice":
            b_parts = reconstructed_binary.get(entry.path, [])
            rebuilt_bin = "".join(b_parts)
            if _sha256_text(rebuilt_bin) != entry.covered_sha256:
                raise AssertionError(f"binary_notice covered_sha256 mismatch for {entry.path!r}")
        else:
            raise AssertionError(f"unknown disposition {entry.disposition!r} on {entry.path!r}")


def _fetch_diff_stat(repo: str, base_oid: str, target_oid: str) -> str:
    env = _git_env()
    diff_range_args = _resolve_range_diff_args(repo, base_oid, target_oid)
    cmd = [
        "git",
        "--literal-pathspecs",
        "--no-replace-objects",
        "-C",
        repo,
        "--no-pager",
        "diff",
        "--no-color",
        "--no-relative",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--ignore-submodules=none",
        "--stat",
        *diff_range_args,
    ]
    proc = subprocess.run(
        cmd, capture_output=True, text=True, errors="replace", env=env, timeout=60
    )
    if proc.returncode != 0:
        return "(git diff --stat unavailable)"
    return proc.stdout.strip() or "(empty diff stat)"


def _preview_contract_line(raw_line: str, max_chars: int = 320) -> str:
    clean = raw_line.rstrip("\r\n")
    if len(clean) <= max_chars:
        return clean
    return f"{clean[:max_chars]} ... [truncated in synth; full line in content shard]"


def _extract_public_contracts(
    ledger: TransformationLedger,
    parsed_verbatim: dict[str, _ParsedFilePatch],
) -> tuple[list[str], list[str], list[str]]:
    """Return ``(rust_pub_lines, cargo_toml_lines, wesl_contract_lines)``."""
    rust_sections: list[str] = []
    cargo_sections: list[str] = []
    wesl_sections: list[str] = []

    for entry in ledger.entries:
        if entry.disposition != "verbatim":
            continue
        path = entry.path
        basename = posixpath.basename(path)
        _, ext = posixpath.splitext(basename.lower())

        if basename == "Cargo.toml":
            patch_obj = parsed_verbatim.get(path)
            if patch_obj is not None:
                cargo_lines = [f"#### `{path}`"]
                for hunk in patch_obj.hunks:
                    cargo_lines.append(hunk.header_line.rstrip("\r\n"))
                    for h_line in hunk.body_lines:
                        cargo_lines.append(_preview_contract_line(h_line, max_chars=400))
                cargo_sections.append("\n".join(cargo_lines))
            continue

        if ext == ".rs":
            patch_obj = parsed_verbatim.get(path)
            if patch_obj is None:
                continue
            rs_hits: list[str] = []
            for hunk in patch_obj.hunks:
                cur_old = hunk.old_start
                cur_new = hunk.new_start
                for h_line in hunk.body_lines:
                    prefix = h_line[0] if h_line else ""
                    if prefix in ("+", "-") and _RUST_PUB_DECL_RX.match(h_line):
                        loc = f"+L{cur_new}" if prefix == "+" else f"-L{cur_old}"
                        rs_hits.append(f"  {loc}: {_preview_contract_line(h_line[1:])}")
                    if prefix == " ":
                        cur_old += 1
                        cur_new += 1
                    elif prefix == "-":
                        cur_old += 1
                    elif prefix == "+":
                        cur_new += 1
            if rs_hits:
                rust_sections.append(f"- `{path}`:\n" + "\n".join(rs_hits))
            continue

        if ext in (".wesl", ".wgsl"):
            patch_obj = parsed_verbatim.get(path)
            if patch_obj is None:
                continue
            wesl_hits: list[str] = []
            for hunk in patch_obj.hunks:
                cur_old = hunk.old_start
                cur_new = hunk.new_start
                capture_next_changed = False
                for h_line in hunk.body_lines:
                    prefix = h_line[0] if h_line else ""
                    is_changed = prefix in ("+", "-")
                    matched = is_changed and (
                        bool(_WESL_CONTRACT_RX.match(h_line)) or capture_next_changed
                    )
                    if matched:
                        loc = f"+L{cur_new}" if prefix == "+" else f"-L{cur_old}"
                        wesl_hits.append(f"  {loc}: {_preview_contract_line(h_line[1:])}")
                    capture_next_changed = bool(
                        is_changed and _WESL_ENTRY_ATTR_RX.match(h_line)
                    )
                    if prefix == " ":
                        cur_old += 1
                        cur_new += 1
                    elif prefix == "-":
                        cur_old += 1
                    elif prefix == "+":
                        cur_new += 1
            if wesl_hits:
                wesl_sections.append(f"- `{path}`:\n" + "\n".join(wesl_hits))

    return rust_sections, cargo_sections, wesl_sections


def _build_synthesis_raw_sections(
    repo: str,
    ledger: TransformationLedger,
    parsed_verbatim: dict[str, _ParsedFilePatch],
    draft_content_shards: Sequence[tuple[str, list[str], str, list[dict[str, Any]]]],
) -> list[str]:
    stat_text = _fetch_diff_stat(repo, ledger.base_oid, ledger.target_oid)
    rust_pub, cargo_tomls, wesl_contracts = _extract_public_contracts(ledger, parsed_verbatim)

    shard_map_lines = ["### Content Shard Map"]
    for slug, paths, body_txt, _ in draft_content_shards:
        preview_paths = ", ".join(f"`{p}`" for p in paths[:6])
        if len(paths) > 6:
            preview_paths += f", ... (+{len(paths) - 6} more)"
        shard_map_lines.append(
            f"- `{slug}`: `{len(body_txt)}` chars, `~{estimate_tokens(body_txt)}` est tokens, "
            f"`{len(paths)}` path(s): {preview_paths}"
        )

    blocks: list[str] = [
        "\n".join(shard_map_lines) + "\n",
        f"### Full Range Diff Stat\n```text\n{stat_text}\n```\n",
        f"### Transformation Ledger Summary\n{ledger.format_summary()}\n",
    ]

    if cargo_tomls:
        blocks.append("### Changed `Cargo.toml` Manifests\n" + "\n\n".join(cargo_tomls) + "\n")
    else:
        blocks.append("### Changed `Cargo.toml` Manifests\n(none)\n")

    if rust_pub:
        blocks.append(
            "### Changed Rust Public (`pub`) Declarations Across Shards\n"
            + "\n".join(rust_pub)
            + "\n"
        )
    else:
        blocks.append("### Changed Rust Public (`pub`) Declarations Across Shards\n(none)\n")

    if wesl_contracts:
        blocks.append(
            "### Changed WESL / WGSL Shader Imports, Bindings & Entry Points\n"
            + "\n".join(wesl_contracts)
            + "\n"
        )
    else:
        blocks.append("### Changed WESL / WGSL Shader Imports, Bindings & Entry Points\n(none)\n")

    return blocks


def _split_synthesis_into_drafts(
    sections: Sequence[str],
    all_paths: list[str],
    working_char_cap: int,
    working_token_cap: int,
) -> list[tuple[str, list[str], str, list[dict[str, Any]]]]:
    full_synth = "\n".join(sections)
    if (
        len(full_synth) <= working_char_cap
        and estimate_tokens(full_synth) <= working_token_cap
    ):
        anchor = _make_hunk_anchor(
            "__synthesis__", "synthesis", "cross-shard-synthesis", "0..0", "0..0", full_synth
        )
        return [("synth#1", list(all_paths), full_synth, [anchor])]

    max_part_chars = max(512, min(working_char_cap - 128, 3 * working_token_cap - 128))
    max_part_dense = max(128, working_token_cap - 64)

    pages: list[str] = []
    cur_lines: list[str] = []
    cur_c = 0
    cur_d = 0
    for line in full_synth.splitlines(keepends=True):
        if len(line) > max_part_chars or _dense_token_count(line) > max_part_dense:
            if cur_lines:
                pages.append("".join(cur_lines))
                cur_lines = []
                cur_c = 0
                cur_d = 0
            # Safe slice of any unexpectedly long line in synthesis output.
            step = max(128, max_part_chars // 2)
            for start in range(0, len(line), step):
                sub = line[start : start + step]
                if not sub.endswith("\n"):
                    sub += "\n"
                pages.append(sub)
            continue

        lc = len(line)
        ld = _dense_token_count(line)
        if cur_lines and (cur_c + lc > max_part_chars or cur_d + ld > max_part_dense):
            pages.append("".join(cur_lines))
            cur_lines = []
            cur_c = 0
            cur_d = 0
        cur_lines.append(line)
        cur_c += lc
        cur_d += ld
    if cur_lines:
        pages.append("".join(cur_lines))

    drafts: list[tuple[str, list[str], str, list[dict[str, Any]]]] = []
    for idx, page_body in enumerate(pages, 1):
        slug = f"synth#{idx}"
        anchor = _make_hunk_anchor(
            "__synthesis__",
            "synthesis",
            "cross-shard-synthesis",
            "0..0",
            "0..0",
            page_body,
            window_index=idx,
            window_total=len(pages),
        )
        drafts.append((slug, list(all_paths), page_body, [anchor]))
    return drafts


@dataclass(frozen=True)
class ReviewShardPlan:
    """Complete sharding bundle for ``bin/cross-review`` integration."""

    base_oid: str
    target_oid: str
    range_inventory: tuple[RangeEntry, ...]
    range_inventory_sha256: str
    ledger: TransformationLedger
    shards: tuple[ReviewShard, ...]


def build_review_shards(
    repo: str,
    base_oid: str,
    target_oid: str,
    *,
    ledger: TransformationLedger | None = None,
    max_diff_chars: int = MAX_SHARD_DIFF_CHARS,
    max_est_tokens: int = MAX_SHARD_EST_TOKENS,
    prompt_overhead_est_tokens: int = PROMPT_OVERHEAD_EST_TOKENS,
) -> list[ReviewShard]:
    """Partition ``base_oid..target_oid`` into deterministic, token-bounded ``ReviewShard``s."""
    effective_token_cap = max_est_tokens - prompt_overhead_est_tokens
    if max_diff_chars < 2048 or effective_token_cap < 512:
        raise ValueError(
            f"invalid shard budget: max_diff_chars={max_diff_chars}, "
            f"effective_token_cap={effective_token_cap}"
        )

    if ledger is None:
        ledger = compact_verified_generated_files(repo, base_oid, target_oid)

    if not ledger.entries:
        return []

    header_char_reserve = min(512, max(192, max_diff_chars // 20))
    header_token_reserve = min(220, max(96, effective_token_cap // 20))
    working_char_cap = max_diff_chars - header_char_reserve
    working_token_cap = effective_token_cap - header_token_reserve

    parsed_verbatim: dict[str, _ParsedFilePatch] = {}
    for entry in ledger.entries:
        if entry.disposition == "verbatim":
            raw_patch = ledger.raw_patches_by_path[entry.path]
            parsed_map = _parse_unified_diff_stream(raw_patch, {entry.path})
            parsed_verbatim[entry.path] = parsed_map.get(
                entry.path,
                _ParsedFilePatch(
                    path=entry.path,
                    raw_text=raw_patch,
                    preamble_lines=tuple(raw_patch.splitlines(keepends=True)),
                    hunks=(),
                    is_binary=False,
                ),
            )

    chunks_by_path: dict[str, list[_ShardChunk]] = {}
    for entry in ledger.entries:
        if entry.disposition == "verbatim":
            chunks_by_path[entry.path] = _build_verbatim_chunks_for_file(
                parsed_verbatim[entry.path],
                working_char_cap=working_char_cap,
                working_token_cap=working_token_cap,
            )
        else:
            chunks_by_path[entry.path] = _build_compacted_or_binary_chunks(
                entry,
                ledger.rendered_by_path[entry.path],
                working_char_cap=working_char_cap,
                working_token_cap=working_token_cap,
            )

    matched_tests_for_src, standalone_paths = _match_tests_to_sources(
        ledger.entries,
        ledger.raw_patches_by_path,
    )

    # Build CoShardUnits: (subsystem_slug, primary_path, unit_paths, unit_chunks)
    units: list[tuple[str, str, list[str], list[_ShardChunk]]] = []
    for primary_path in standalone_paths:
        sub_slug = _subsystem_slug_for_path(primary_path)
        co_tests = matched_tests_for_src.get(primary_path, [])
        unit_paths = [primary_path, *co_tests]
        unit_chunks: list[_ShardChunk] = []
        for u_path in unit_paths:
            unit_chunks.extend(chunks_by_path[u_path])
        units.append((sub_slug, primary_path, unit_paths, unit_chunks))

    units.sort(key=lambda u: (u[0], u[1]))

    # Fast check: does the entire post-compaction diff fit in a single shard?
    all_ordered_chunks = [chk for _, _, _, u_chks in units for chk in u_chks]
    all_ordered_paths = list(dict.fromkeys(p for _, _, u_paths, _ in units for p in u_paths))
    distinct_subsystems = sorted({u[0] for u in units})
    single_slug = f"{distinct_subsystems[0]}#1" if len(distinct_subsystems) == 1 else "all#1"
    single_header = (
        f"### Review Shard `{single_slug}` (`1/1`, `{len(all_ordered_paths)}` path(s))\n\n"
    )
    single_body_cand = single_header + "\n".join(c.text for c in all_ordered_chunks)
    if (
        len(single_body_cand) <= max_diff_chars
        and estimate_tokens(single_body_cand) <= effective_token_cap
    ):
        single_anchors = [anc for chk in all_ordered_chunks for anc in chk.anchors]
        single_shard = ReviewShard(
            slug=single_slug,
            index=1,
            total=1,
            is_synthesis=False,
            paths=all_ordered_paths,
            body=single_body_cand,
            char_count=len(single_body_cand),
            est_tokens=estimate_tokens(single_body_cand),
            shard_sha256=_sha256_text(single_body_cand),
            hunk_anchors=single_anchors,
        )
        verify_lossless_reconstruction(ledger, [single_shard])
        if not re.fullmatch(r"[A-Za-z0-9_.-]+#[0-9]+", single_shard.slug):
            raise AssertionError(f"invalid shard slug format: {single_shard.slug!r}")
        return [single_shard]

    # Multi-shard partitioning grouped by subsystem bucket, preserving CoShardUnits intact
    # whenever a (src + matched tests) unit fits within one shard budget.
    units_by_subsystem: dict[str, list[tuple[str, list[str], list[_ShardChunk]]]] = {}
    for sub_slug, primary_path, u_paths, u_chunks in units:
        units_by_subsystem.setdefault(sub_slug, []).append((primary_path, u_paths, u_chunks))

    draft_content_shards: list[tuple[str, list[str], str, list[dict[str, Any]]]] = []

    for sub_slug in sorted(units_by_subsystem.keys()):
        sub_units = units_by_subsystem[sub_slug]
        sub_shard_num = 0
        open_chunks: list[_ShardChunk] = []
        open_chars = 0
        open_dense = 0

        def _flush_open_bucket() -> None:
            nonlocal sub_shard_num, open_chars, open_dense
            if not open_chunks:
                return
            sub_shard_num += 1
            s_slug = f"{sub_slug}#{sub_shard_num}"
            s_paths = list(dict.fromkeys(c.path for c in open_chunks))
            s_body_inner = "\n".join(c.text for c in open_chunks)
            s_anchors = [anc for c in open_chunks for anc in c.anchors]
            draft_content_shards.append((s_slug, s_paths, s_body_inner, s_anchors))
            open_chunks.clear()
            open_chars = 0
            open_dense = 0

        def _fits_in_open(add_chars: int, add_dense: int) -> bool:
            sep_chars = 1 if open_chunks else 0
            tot_c = open_chars + sep_chars + add_chars
            tot_d = open_dense + add_dense
            return (
                tot_c <= working_char_cap
                and _tokens_from_counts(tot_c, tot_d) <= working_token_cap
            )

        for _, _, u_chunks in sub_units:
            if not u_chunks:
                continue
            unit_total_chars = sum(c.char_count for c in u_chunks) + max(0, len(u_chunks) - 1)
            unit_total_dense = sum(c.dense_tokens for c in u_chunks)
            unit_fits_fresh = (
                unit_total_chars <= working_char_cap
                and _tokens_from_counts(unit_total_chars, unit_total_dense) <= working_token_cap
            )

            if unit_fits_fresh:
                if open_chunks and not _fits_in_open(unit_total_chars, unit_total_dense):
                    _flush_open_bucket()
                sep = 1 if open_chunks else 0
                open_chunks.extend(u_chunks)
                open_chars += sep + unit_total_chars
                open_dense += unit_total_dense
                continue

            # Unit itself exceeds a single shard: pack chunk-by-chunk across shards.
            for chk in u_chunks:
                if open_chunks and not _fits_in_open(chk.char_count, chk.dense_tokens):
                    _flush_open_bucket()
                sep = 1 if open_chunks else 0
                open_chunks.append(chk)
                open_chars += sep + chk.char_count
                open_dense += chk.dense_tokens

        _flush_open_bucket()

    if len(draft_content_shards) == 1:
        slug, s_paths, s_inner, s_anchors = draft_content_shards[0]
        hdr = f"### Review Shard `{slug}` (`1/1`, `{len(s_paths)}` path(s))\n\n"
        full_body = hdr + s_inner
        if (
            len(full_body) <= max_diff_chars
            and estimate_tokens(full_body) <= effective_token_cap
        ):
            only_shard = ReviewShard(
                slug=slug,
                index=1,
                total=1,
                is_synthesis=False,
                paths=s_paths,
                body=full_body,
                char_count=len(full_body),
                est_tokens=estimate_tokens(full_body),
                shard_sha256=_sha256_text(full_body),
                hunk_anchors=s_anchors,
            )
            verify_lossless_reconstruction(ledger, [only_shard])
            if not re.fullmatch(r"[A-Za-z0-9_.-]+#[0-9]+", only_shard.slug):
                raise AssertionError(f"invalid shard slug format: {only_shard.slug!r}")
            return [only_shard]

    all_range_paths = [e.path for e in ledger.entries]
    synth_sections = _build_synthesis_raw_sections(
        repo,
        ledger,
        parsed_verbatim,
        draft_content_shards,
    )
    draft_synth_shards = _split_synthesis_into_drafts(
        synth_sections,
        all_range_paths,
        working_char_cap=working_char_cap,
        working_token_cap=working_token_cap,
    )

    total_shards = len(draft_content_shards) + len(draft_synth_shards)
    final_shards: list[ReviewShard] = []

    for idx, (slug, s_paths, s_inner, s_anchors) in enumerate(draft_content_shards, 1):
        hdr = f"### Review Shard `{slug}` (`{idx}/{total_shards}`, `{len(s_paths)}` path(s))\n\n"
        body = hdr + s_inner
        c_cnt = len(body)
        t_cnt = estimate_tokens(body)
        if c_cnt > max_diff_chars or t_cnt > effective_token_cap:
            raise AssertionError(
                f"content shard {slug} exceeded budget: chars={c_cnt}/{max_diff_chars}, "
                f"tokens={t_cnt}/{effective_token_cap}"
            )
        final_shards.append(
            ReviewShard(
                slug=slug,
                index=idx,
                total=total_shards,
                is_synthesis=False,
                paths=s_paths,
                body=body,
                char_count=c_cnt,
                est_tokens=t_cnt,
                shard_sha256=_sha256_text(body),
                hunk_anchors=s_anchors,
            )
        )

    base_idx = len(draft_content_shards)
    for offset, (slug, s_paths, s_inner, s_anchors) in enumerate(draft_synth_shards, 1):
        idx = base_idx + offset
        hdr = (
            f"### Cross-Shard Contract Synthesis `{slug}` "
            f"(`{idx}/{total_shards}`, covers `{len(s_paths)}` range path(s))\n\n"
        )
        body = hdr + s_inner
        c_cnt = len(body)
        t_cnt = estimate_tokens(body)
        if c_cnt > max_diff_chars or t_cnt > effective_token_cap:
            raise AssertionError(
                f"synthesis shard {slug} exceeded budget: chars={c_cnt}/{max_diff_chars}, "
                f"tokens={t_cnt}/{effective_token_cap}"
            )
        final_shards.append(
            ReviewShard(
                slug=slug,
                index=idx,
                total=total_shards,
                is_synthesis=True,
                paths=s_paths,
                body=body,
                char_count=c_cnt,
                est_tokens=t_cnt,
                shard_sha256=_sha256_text(body),
                hunk_anchors=s_anchors,
            )
        )

    for s_chk in final_shards:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+#[0-9]+", s_chk.slug):
            raise AssertionError(f"invalid shard slug format: {s_chk.slug!r}")
    verify_lossless_reconstruction(ledger, final_shards)
    return final_shards


def plan_review_shards(
    repo: str,
    base_oid: str,
    target_oid: str,
    *,
    max_diff_chars: int = MAX_SHARD_DIFF_CHARS,
    max_est_tokens: int = MAX_SHARD_EST_TOKENS,
    prompt_overhead_est_tokens: int = PROMPT_OVERHEAD_EST_TOKENS,
) -> ReviewShardPlan:
    """One-shot helper returning inventory, 1:1 ledger, and verified bounded shards."""
    entries, inv_sha, _ = _collect_inventory_and_patches(repo, base_oid, target_oid)
    ledger = compact_verified_generated_files(
        repo,
        base_oid,
        target_oid,
        entries=entries,
        range_inventory_sha256=inv_sha,
    )
    shards = build_review_shards(
        repo,
        base_oid,
        target_oid,
        ledger=ledger,
        max_diff_chars=max_diff_chars,
        max_est_tokens=max_est_tokens,
        prompt_overhead_est_tokens=prompt_overhead_est_tokens,
    )
    return ReviewShardPlan(
        base_oid=base_oid,
        target_oid=target_oid,
        range_inventory=tuple(entries),
        range_inventory_sha256=inv_sha,
        ledger=ledger,
        shards=tuple(shards),
    )

