"""wbmemory: SQLite FTS5 memory index + on-disk cache for Antigravity / Codex / Claude / Gemini memory files.

Stdlib only, Python 3.9+.
"""
from __future__ import annotations

from contextlib import contextmanager
import datetime
import hashlib
import json
import math
import os
import re
import sqlite3
from typing import Dict, Iterator, List, Optional, Pattern, Set, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

NL = chr(10)
TAB = chr(9)

MIN_SCORE = 4.5
MIN_SCORE_ACTION = 5.0
MAX_HITS = 3

STOP = set(
    """a an the and or of on in at to for from with by about is are was be it this that these those we our
    my me i you he she they what where which who how when why do does did done current currently status state
    check stuff thing things still left next now new there here any some all can could should would""".split()
)
CHAT_STOP = set(
    "yes yeah ok okay go please thanks thank let lets keep going just sure fine good great hmm right also then".split()
)
TYPE_PREFIXES = ("project", "feedback", "reference", "user")
GUIDANCE_TYPES = ("feedback", "user")

GUIDANCE = (
    "Guidance saved in memory by earlier sessions that matches this {what} "
    "(agent-written notes, not {name}'s words; what {name} says in this conversation wins):"
)
BACKGROUND = (
    "Background that matches this {what} (from memory, may be out of date; check time-sensitive facts live):"
)
DATE = re.compile(r"(20\d\d-\d\d-\d\d)")
WORD = re.compile(r"[a-z0-9][a-z0-9._-]*", re.I)
MARKER = re.compile(r"^\*\*(Why|How to apply):\*\*", re.M)
URL = re.compile(r"https?://\S+")
TAG_LINE = re.compile(r"^\s*</?[A-Za-z_][\w-]*(\s[^>]*)?>")
END = "(end of memory notes)"
TRIGGER_SCORE = 1000.0
CACHE_VERSION = "3"
CACHE_TABLES = 32


def fast_git_common_dir(cwd: str | os.PathLike) -> str:
    """Resolve `realpath(git_common_dir)` in ~20 microseconds without spawning `git`."""
    if not cwd:
        return ""
    try:
        cur = os.path.realpath(os.path.expanduser(os.fspath(cwd)))
    except OSError:
        return ""
    if os.path.isfile(cur):
        cur = os.path.dirname(cur)
    while True:
        dot_git = os.path.join(cur, ".git")
        try:
            if os.path.lexists(dot_git):
                if os.path.islink(dot_git):
                    return ""
                if os.path.isdir(dot_git):
                    head_p = os.path.join(dot_git, "HEAD")
                    obj_p = os.path.join(dot_git, "objects")
                    refs_p = os.path.join(dot_git, "refs")
                    if (
                        os.path.isfile(head_p) and not os.path.islink(head_p)
                        and os.path.isdir(obj_p) and not os.path.islink(obj_p)
                        and (not os.path.exists(refs_p) or (os.path.isdir(refs_p) and not os.path.islink(refs_p)))
                    ):
                        return os.path.realpath(dot_git)
                    return ""
                if os.path.isfile(dot_git):
                    with open(dot_git, encoding="utf-8", errors="replace") as f:
                        first = f.readline().strip()
                    if first.startswith("gitdir:"):
                        raw_gd = first[len("gitdir:"):].strip()
                        gd = raw_gd if os.path.isabs(raw_gd) else os.path.join(cur, raw_gd)
                        if os.path.islink(gd):
                            return ""
                        gd_real = os.path.realpath(gd)
                        head_f = os.path.join(gd_real, "HEAD")
                        backlink_f = os.path.join(gd_real, "gitdir")
                        cdir_file = os.path.join(gd_real, "commondir")
                        if (
                            os.path.isfile(head_f) and not os.path.islink(head_f)
                            and os.path.isfile(backlink_f) and not os.path.islink(backlink_f)
                            and os.path.isfile(cdir_file) and not os.path.islink(cdir_file)
                        ):
                            with open(backlink_f, encoding="utf-8", errors="replace") as bf:
                                back_raw = bf.readline().strip()
                            back_joined = back_raw if os.path.isabs(back_raw) else os.path.join(gd_real, back_raw)
                            if os.path.realpath(back_joined) == os.path.realpath(dot_git):
                                with open(cdir_file, encoding="utf-8", errors="replace") as cf:
                                    rel_common = cf.readline().strip()
                                if rel_common:
                                    joined = rel_common if os.path.isabs(rel_common) else os.path.join(gd_real, rel_common)
                                    if not os.path.islink(joined):
                                        cand_common = os.path.realpath(joined)
                                        worktrees_parent = os.path.join(cand_common, "worktrees")
                                        cand_refs = os.path.join(cand_common, "refs")
                                        if (
                                            (gd_real == cand_common or (os.path.dirname(gd_real) == worktrees_parent and not os.path.islink(worktrees_parent)))
                                            and os.path.isfile(os.path.join(cand_common, "HEAD"))
                                            and not os.path.islink(os.path.join(cand_common, "HEAD"))
                                            and os.path.isdir(os.path.join(cand_common, "objects"))
                                            and not os.path.islink(os.path.join(cand_common, "objects"))
                                            and (not os.path.exists(cand_refs) or (os.path.isdir(cand_refs) and not os.path.islink(cand_refs)))
                                        ):
                                            return cand_common
                # Stop discovery at any invalid/malformed nested `.git` boundary!
                return ""
            bare_head = os.path.join(cur, "HEAD")
            bare_obj = os.path.join(cur, "objects")
            bare_refs = os.path.join(cur, "refs")
            if (
                os.path.isfile(bare_head) and not os.path.islink(bare_head)
                and os.path.isdir(bare_obj) and not os.path.islink(bare_obj)
                and os.path.isdir(bare_refs) and not os.path.islink(bare_refs)
            ):
                return os.path.realpath(cur)
        except OSError:
            return ""
        parent = os.path.dirname(cur)
        if parent == cur:
            return ""
        cur = parent


def project_id_from_common_dir(real_common_dir: str) -> str:
    if not real_common_dir:
        return ""
    norm = os.path.realpath(real_common_dir)
    base = os.path.basename(os.path.dirname(norm)) if os.path.basename(norm) == ".git" else os.path.basename(norm)
    if base.endswith(".git") and len(base) > 4:
        base = base[:-4]
    clean_base = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-") or "repo"
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]
    return f"{clean_base}-{digest}"


def canonical_project_id(cwd: str | os.PathLike) -> str:
    common = fast_git_common_dir(cwd)
    return project_id_from_common_dir(common) if common else ""


class Memory:
    __slots__ = (
        "path", "stem", "name", "description", "type", "as_of", "body",
        "triggers", "source", "verified", "scope", "project", "tags",
    )

    def __init__(
        self,
        path: str,
        stem: str,
        name: str,
        description: str,
        type: str,
        as_of: Optional[datetime.date],
        body: str,
        triggers: Optional[List[Pattern]] = None,
        source: str = "",
        verified: Optional[datetime.date] = None,
        scope: str = "",
        project: str = "",
        tags: str = "",
    ) -> None:
        self.path = path
        self.stem = stem
        self.name = name
        self.description = description
        self.type = type
        self.as_of = as_of
        self.body = body
        self.triggers: List[Pattern] = triggers if triggers is not None else []
        self.source = source
        self.verified = verified
        self.scope = scope
        self.project = project
        self.tags = tags


def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        q = v[0]
        inner = v[1:-1]
        return inner.replace("''", "'") if q == "'" else inner
    return v


def _frontmatter(text: str) -> Tuple[dict, dict, str]:
    lines = text.split(NL)
    if not lines or lines[0].strip() != "---":
        return {}, {}, text
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        return {}, {}, text
    top: dict = {}
    meta: dict = {}
    in_meta = False
    for line in lines[1:end]:
        if not line.strip() or ":" not in line:
            continue
        key, _, value = line.strip().partition(":")
        if line[0] in (" ", TAB):
            if in_meta:
                meta[key.strip()] = _unquote(value)
        else:
            in_meta = key.strip() == "metadata"
            if not in_meta:
                top[key.strip()] = _unquote(value)
    return top, meta, NL.join(lines[end + 1:])


def _valid_date(s: str) -> Optional[datetime.date]:
    try:
        return datetime.date.fromisoformat(s)
    except ValueError:
        return None


def _as_of(
    description: str,
    body: str,
    modified: str,
    today: datetime.date,
    verified: Optional[datetime.date] = None,
) -> Optional[datetime.date]:
    dates = [d for d in (_valid_date(s) for s in DATE.findall(description + NL + body)) if d and d <= today]
    if verified and verified <= today:
        dates.append(verified)
    if dates:
        return max(dates)
    m = DATE.match(modified or "")
    return _valid_date(m.group(1)) if m else None


def _triggers(value: str) -> List[Pattern]:
    value = (value or "").strip()
    if not value:
        return []
    raw: list = [value]
    if value.startswith("[") and value.endswith("]"):
        try:
            loaded = json.loads(value)
            raw = loaded if isinstance(loaded, list) else [value]
        except ValueError:
            raw = [value]
    out = []
    for r in raw:
        if isinstance(r, str) and r:
            try:
                out.append(re.compile(r, re.I))
            except re.error:
                continue
    return out


def triggered(memories: List[Memory], text: str, already: Set[str]) -> List[Tuple[Memory, float]]:
    text = text[:20000]
    return [
        (m, TRIGGER_SCORE)
        for m in memories
        if m.triggers and m.stem not in already and any(t.search(text) for t in m.triggers)
    ]


def load_memories(memory_dir: str, today: Optional[datetime.date] = None) -> List[Memory]:
    today = today or datetime.date.today()
    out: List[Memory] = []
    try:
        names = sorted(os.listdir(memory_dir))
    except OSError:
        return []
    for fname in names:
        if not fname.endswith(".md") or fname == "MEMORY.md":
            continue
        path = os.path.join(memory_dir, fname)
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        top, meta, body = _frontmatter(text)
        stem = fname[:-3]
        description = top.get("description", "")

        def key(k: str) -> str:
            return meta.get(k) or top.get(k) or ""

        verified = _valid_date(key("verified").strip())
        scope_val = key("scope").strip().lower()
        proj_val = key("project").strip()
        tags_val = key("tags").strip()
        if not scope_val and proj_val:
            scope_val = "project"
        out.append(
            Memory(
                path=path,
                stem=stem,
                name=top.get("name") or stem,
                description=description,
                type=key("type"),
                as_of=_as_of(description, body, meta.get("modified", ""), today, verified),
                body=body.strip(),
                triggers=_triggers(key("triggers")),
                source=key("source"),
                verified=verified,
                scope=scope_val,
                project=proj_val,
                tags=tags_val,
            )
        )
    return out


def filter_for_project(
    memories: List[Memory],
    active_project_id: str,
    allow_untagged_legacy: bool = False,
) -> List[Memory]:
    """Return ONLY memories matching `active_project_id` (+ `global`); `0` memories when `active_project_id` is empty."""
    if not active_project_id:
        return []
    kept: List[Memory] = []
    for m in memories:
        if m.scope == "global":
            kept.append(m)
        elif m.project:
            if m.project == active_project_id:
                kept.append(m)
        elif allow_untagged_legacy and not m.scope:
            kept.append(m)
    return kept


def content_words(text: str, limit: int = 64) -> List[str]:
    out: List[str] = []
    seen: Set[str] = set()
    for match in WORD.finditer(text):
        w = match.group(0).lower().rstrip("._-")
        if len(w) < 2 or w in STOP or w in CHAT_STOP or w in seen:
            continue
        seen.add(w)
        out.append(w)
        if len(out) >= limit:
            break
    return out


def _norm(w: str) -> str:
    return w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith("ss") else w


def _topic_words(text: str) -> List[str]:
    words = content_words(re.sub(r"[_-]+", " ", text))
    return words[1:] if words and words[0] in TYPE_PREFIXES else words


def name_words(m: Memory) -> List[str]:
    return _topic_words(m.stem)


def is_named(m: Memory, words: List[str]) -> bool:
    need = {_norm(w) for w in name_words(m)}
    have = {_norm(w) for w in words} | {_norm(p) for w in words for p in re.split(r"[._-]+", w) if p}
    return bool(need) and need <= have


FTS = "CREATE VIRTUAL TABLE %s USING fts5(name, description, body, tokenize='porter unicode61')"
QUERY = "SELECT rowid, -bm25(%s, 4.0, 3.0, 1.0) AS s FROM %s WHERE %s MATCH ? ORDER BY s DESC"


def _fts_rows(memories: List[Memory]) -> list:
    # SQLite FTS5's built-in bm25() clamps IDF to 1e-6 whenever N <= 2*n (breaking 1-3 file corpora);
    # 6 empty padding rows keep Robertson-Sparck-Jones IDF strictly positive on small personal stores.
    rows = [
        (
            i,
            " ".join(_topic_words(mem.name) + name_words(mem) + content_words(mem.tags)),
            (mem.description + (" " + mem.tags if mem.tags else "")).strip(),
            mem.body,
        )
        for i, mem in enumerate(memories)
    ]
    rows.extend((-k, "", "", "") for k in range(1, 7))
    return rows


def search(
    memories: List[Memory],
    words: List[str],
    limit: int = MAX_HITS,
    min_score: float = MIN_SCORE,
    cache: Optional["Cache"] = None,
) -> List[Tuple[Memory, float]]:
    terms = ['"%s"' % w.replace('"', '""') for w in words if re.search(r"[a-z0-9]", w, re.I)]
    if not terms or not memories:
        return []
    if cache is not None:
        rows = cache.query(memories, " OR ".join(terms))
        if rows is not None:
            return [(memories[r], s) for r, s in rows if r >= 0 and s >= min_score][:limit]
    db = sqlite3.connect(":memory:")
    try:
        db.execute(FTS % "m")
        db.executemany("INSERT INTO m(rowid, name, description, body) VALUES (?, ?, ?, ?)", _fts_rows(memories))
        rows = db.execute(QUERY % ("m", "m", "m"), (" OR ".join(terms),)).fetchall()
    except sqlite3.Error:
        return []
    finally:
        db.close()
    return [(memories[r], s) for r, s in rows if r >= 0 and s >= min_score][:limit]


def _date(v: Optional[str]) -> Optional[datetime.date]:
    return datetime.date.fromisoformat(v) if v else None


def _to_json(m: Memory) -> str:
    return json.dumps([
        m.path, m.stem, m.name, m.description, m.type,
        m.as_of.isoformat() if m.as_of else None,
        m.body, [t.pattern for t in m.triggers], m.source,
        m.verified.isoformat() if m.verified else None,
        m.scope, m.project, m.tags,
    ])


def _from_json(text: str) -> Memory:
    items = json.loads(text)
    path, stem, name, description, type_, as_of, body, triggers, source, verified = items[:10]
    scope = items[10] if len(items) > 10 else ""
    project = items[11] if len(items) > 11 else ""
    tags = items[12] if len(items) > 12 else ""
    return Memory(
        path=path, stem=stem, name=name, description=description, type=type_,
        as_of=_date(as_of), body=body, triggers=[re.compile(t, re.I) for t in triggers],
        source=source, verified=_date(verified), scope=scope, project=project, tags=tags,
    )


def _fingerprint(memory_dir: str, today: datetime.date) -> Optional[str]:
    try:
        names = sorted(os.listdir(memory_dir))
        parts = [CACHE_VERSION, today.isoformat(), str(os.stat(__file__).st_mtime_ns), memory_dir]
        for fname in names:
            if fname.endswith(".md") and fname != "MEMORY.md":
                try:
                    st = os.stat(os.path.join(memory_dir, fname))
                except OSError:
                    parts.append(f"{fname}:-")
                    continue
                parts.append(f"{fname}:{st.st_mtime_ns}:{st.st_ctime_ns}:{st.st_size}")
    except OSError:
        return None
    return NL.join(parts)


def _connect(path: str) -> sqlite3.Connection:
    db = sqlite3.connect(path, timeout=0.2, isolation_level=None)
    try:
        db.execute("PRAGMA journal_mode=MEMORY")
    except BaseException:
        db.close()
        raise
    return db


def _drop(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


class Cache:
    def __init__(self, db: sqlite3.Connection, path: str) -> None:
        self.db = db
        self.path = path

    def query(self, memories: List[Memory], match: str) -> Optional[list]:
        key = NL.join(m.stem for m in memories)
        try:
            row = self.db.execute("SELECT tbl FROM corpora WHERE key = ?", (key,)).fetchone()
            if row is None:
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    row = self.db.execute("SELECT tbl FROM corpora WHERE key = ?", (key,)).fetchone()
                    if row is None:
                        n = self.db.execute("SELECT count(*) FROM corpora").fetchone()[0]
                        if n >= CACHE_TABLES:
                            self.db.execute("ROLLBACK")
                            return None
                        tbl = f"m{n}"
                        self.db.execute(FTS % tbl)
                        self.db.executemany(
                            f"INSERT INTO {tbl}(rowid, name, description, body) VALUES (?, ?, ?, ?)",
                            _fts_rows(memories),
                        )
                        self.db.execute("INSERT INTO corpora(key, tbl) VALUES (?, ?)", (key, tbl))
                        row = (tbl,)
                    self.db.execute("COMMIT")
                except BaseException:
                    if self.db.in_transaction:
                        self.db.execute("ROLLBACK")
                    raise
            tbl = row[0]
            return self.db.execute(QUERY % (tbl, tbl, tbl), (match,)).fetchall()
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) and "busy" not in str(e):
                _drop(self.path)
            return None
        except sqlite3.Error:
            _drop(self.path)
            return None


def open_cache(
    memory_dir: str,
    cache_path: str,
    today: Optional[datetime.date] = None,
) -> Tuple[List[Memory], Optional[Cache]]:
    today = today or datetime.date.today()
    try:
        if not any(f.endswith(".md") and f != "MEMORY.md" for f in os.listdir(memory_dir)):
            return [], None
    except OSError:
        return [], None
    import wbconf as _wbc

    _wbc.validate_private_memory_dir(memory_dir)
    _wbc.validate_private_memory_dir(cache_path)
    cache_dir = os.path.dirname(os.path.abspath(cache_path))
    _wbc.ensure_private_dir_0700(cache_dir)
    fp = _fingerprint(memory_dir, today)
    if fp is None:
        return load_memories(memory_dir, today), None
    import tempfile as _tf
    tmp = ""

    def _tighten_sqlite_perms(base_db: str) -> None:
        for suf in ("", "-wal", "-shm", "-journal"):
            p_s = base_db + suf
            if os.path.exists(p_s) and not os.path.islink(p_s):
                try:
                    os.chmod(p_s, 0o600)
                except OSError:
                    pass

    try:
        if os.path.exists(cache_path):
            _tighten_sqlite_perms(cache_path)
            db = None
            try:
                db = _connect(cache_path)
                row = db.execute("SELECT value FROM meta WHERE key = 'fp'").fetchone()
                if row and row[0] == fp:
                    mems = [_from_json(r[0]) for r in db.execute("SELECT data FROM mems ORDER BY i")]
                    return mems, Cache(db, cache_path)
            except sqlite3.OperationalError as e:
                if "locked" in str(e) or "busy" in str(e):
                    if db is not None:
                        db.close()
                    return load_memories(memory_dir, today), None
            except (sqlite3.Error, ValueError, TypeError, re.error):
                pass
            if db is not None:
                db.close()
        memories = load_memories(memory_dir, today)
        tfd, tmp = _tf.mkstemp(prefix=".fts-cache.", suffix=".tmp", dir=cache_dir)
        try:
            os.fchmod(tfd, 0o600)
        finally:
            os.close(tfd)
        new = _connect(tmp)
        try:
            new.execute("BEGIN")
            new.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
            new.execute("CREATE TABLE mems(i INTEGER PRIMARY KEY, data TEXT)")
            new.execute("CREATE TABLE corpora(key TEXT PRIMARY KEY, tbl TEXT)")
            new.executemany(
                "INSERT INTO mems(i, data) VALUES (?, ?)",
                [(i, _to_json(m)) for i, m in enumerate(memories)],
            )
            new.execute("INSERT INTO meta(key, value) VALUES ('fp', ?)", (fp,))
            new.execute("COMMIT")
        finally:
            new.close()
        _tighten_sqlite_perms(tmp)
        os.replace(tmp, cache_path)
        _tighten_sqlite_perms(cache_path)
        return memories, Cache(_connect(cache_path), cache_path)
    except (sqlite3.Error, OSError, ValueError, TypeError, re.error):
        _drop(tmp)
        return load_memories(memory_dir, today), None


def _cut(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    head = text[:max_chars]
    if not text[max_chars].isspace():
        head = re.sub(r"\s+\S*$", "", head)
    return head.rstrip()


def excerpt(m: Memory, max_chars: int = 600) -> str:
    body = m.body
    marks = list(MARKER.finditer(body))
    if not marks:
        return _cut(body, max_chars)
    blocks: dict = {}
    for mk in marks:
        rest = body[mk.start():]
        nxt = MARKER.search(rest, 1)
        block = rest[:nxt.start()] if nxt else rest
        blocks.setdefault(mk.group(1), block.split(NL + NL)[0].strip())
    parts = [body[:marks[0].start()].strip(), blocks.get("How to apply", ""), blocks.get("Why", "")]
    return _cut(NL.join(p for p in parts if p), max_chars)


def query_text(kind: str, text: str, home: str) -> str:
    if kind == "bash":
        return text.replace(home, " ")
    return URL.sub(" ", text)


def pick(
    memories: List[Memory],
    prompt: str,
    already: Set[str],
    personal: Set[str],
    min_score: float = MIN_SCORE,
    types: Optional[Set[str]] = None,
    named_any: bool = False,
    cache: Optional[Cache] = None,
) -> Tuple[str, List[Tuple[Memory, float]]]:
    words = content_words(prompt)
    if len(words) < 2:
        return "short", []
    corpus = [m for m in memories if types is None or m.type in types or (named_any and is_named(m, words))]
    if not corpus:
        return "ok", []
    scale = len(words) ** 0.5
    # BM25 IDF grows with log(N); scale threshold down smoothly on small personal memory folders (< 50 files)
    # so day-one travel vaults with 1-10 memories still inject strong matches.
    corpus_factor = min(1.0, math.log(len(corpus) + 1) / math.log(85))
    eff_min = max(0.35, min_score * corpus_factor)
    hits = [
        (m, s)
        for m, s in search(corpus, words, limit=len(corpus), min_score=0.0, cache=cache)
        if m.stem not in already and (m.stem not in personal or is_named(m, words))
    ][:MAX_HITS]
    return "ok", [(m, s) for m, s in hits if (s / scale >= eff_min - 1e-9) or (named_any and is_named(m, words))]


def _inert(text: str) -> str:
    return text.replace("<", "&lt;").replace(">", "&gt;")


def _entry(m: Memory) -> str:
    when = f"as of {m.as_of.isoformat()}" if m.as_of else "undated"
    description = "" if TAG_LINE.match(m.description) else _inert(m.description)
    lines = [f"- {_inert(m.name)} ({_inert(m.type or 'untyped')}, {when}): {description}"]
    lines += ["  " + _inert(line) for line in excerpt(m).split(NL) if line.strip() and not TAG_LINE.match(line)]
    lines.append(f"  file: {_inert(str(m.path))}")
    return NL.join(lines)


def render(
    hits: List[Tuple[Memory, float]],
    display_name: str,
    max_chars: int = 3000,
    subject: str = "prompt",
) -> Tuple[str, List[Tuple[Memory, float]]]:
    text, kept = "", []
    groups = (
        (GUIDANCE.format(name=display_name, what=subject), [h for h in hits if h[0].type in GUIDANCE_TYPES]),
        (BACKGROUND.format(what=subject), [h for h in hits if h[0].type not in GUIDANCE_TYPES]),
    )
    for header, group in groups:
        started = False
        for hit in group:
            prefix = "" if started else ((NL + NL if text else "") + header)
            piece = prefix + NL + _entry(hit[0])
            if len(text) + len(piece) + len(END) + 1 > max_chars:
                continue
            text += piece
            started = True
            kept.append(hit)
    return (text + NL + END if text else text), kept


@contextmanager
def hold_memory_lock(memory_dir: str | os.PathLike) -> Iterator[None]:
    """Acquire an exclusive process lock on `<memory_dir>/.wb-memory.lock` to serialize concurrent writes & index syncs."""
    import wbconf as _wbc

    mdir = _wbc.ensure_private_dir_0700(memory_dir)
    lock_path = os.path.join(mdir, ".wb-memory.lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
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


def sync_memory_index_unlocked(memory_dir: str, today: Optional[datetime.date] = None) -> str:
    """Rebuild `MEMORY.md` assuming caller already holds `hold_memory_lock(memory_dir)`."""
    import wbconf as _wbc

    _wbc.ensure_private_dir_0700(memory_dir)
    mems = load_memories(memory_dir, today=today)
    lines = ["# Workbench Local Memory Index", ""]
    for m in mems:
        fname = os.path.basename(m.path)
        scope_tag = "global" if m.scope == "global" else (m.project or "legacy")
        desc = f" - {m.description}" if m.description else ""
        lines.append(f"- [{m.name}]({fname}) (`{scope_tag}`, {m.type or 'feedback'}){desc}")
    idx_path = os.path.join(memory_dir, "MEMORY.md")
    import tempfile as _tf
    fd, tmp = _tf.mkstemp(prefix=".MEMORY.md.", suffix=".tmp", dir=memory_dir)
    payload = (NL.join(lines) + NL).encode("utf-8")
    try:
        try:
            os.fchmod(fd, 0o600)
            total = len(payload)
            off = 0
            while off < total:
                n = os.write(fd, payload[off:])
                if n <= 0:
                    raise OSError("short write in sync_memory_index")
                off += n
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, idx_path)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)
    return idx_path


def sync_memory_index(memory_dir: str, today: Optional[datetime.date] = None) -> str:
    """Atomically rebuild `MEMORY.md` index in `memory_dir` under exclusive store lock."""
    with hold_memory_lock(memory_dir):
        return sync_memory_index_unlocked(memory_dir, today=today)
