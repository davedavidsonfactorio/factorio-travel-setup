"""wbmemory: SQLite FTS5 memory index + on-disk cache for Antigravity / Codex / Claude / Gemini memory files.

Stdlib only, Python 3.9+.
"""
from __future__ import annotations

import datetime
import json
import math
import os
import re
import sqlite3
from typing import List, Optional, Pattern, Set, Tuple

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
CACHE_VERSION = "1"
CACHE_TABLES = 16


class Memory:
    __slots__ = (
        "path", "stem", "name", "description", "type", "as_of", "body",
        "triggers", "source", "verified",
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


def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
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
            )
        )
    return out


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
    return [
        (i, " ".join(_topic_words(mem.name) + name_words(mem)), mem.description, mem.body)
        for i, mem in enumerate(memories)
    ]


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
            return [(memories[r], s) for r, s in rows if s >= min_score][:limit]
    db = sqlite3.connect(":memory:")
    try:
        db.execute(FTS % "m")
        db.executemany("INSERT INTO m(rowid, name, description, body) VALUES (?, ?, ?, ?)", _fts_rows(memories))
        rows = db.execute(QUERY % ("m", "m", "m"), (" OR ".join(terms),)).fetchall()
    except sqlite3.Error:
        return []
    finally:
        db.close()
    return [(memories[r], s) for r, s in rows if s >= min_score][:limit]


def _date(v: Optional[str]) -> Optional[datetime.date]:
    return datetime.date.fromisoformat(v) if v else None


def _to_json(m: Memory) -> str:
    return json.dumps([
        m.path, m.stem, m.name, m.description, m.type,
        m.as_of.isoformat() if m.as_of else None,
        m.body, [t.pattern for t in m.triggers], m.source,
        m.verified.isoformat() if m.verified else None,
    ])


def _from_json(text: str) -> Memory:
    path, stem, name, description, type_, as_of, body, triggers, source, verified = json.loads(text)
    return Memory(
        path=path, stem=stem, name=name, description=description, type=type_,
        as_of=_date(as_of), body=body, triggers=[re.compile(t, re.I) for t in triggers],
        source=source, verified=_date(verified),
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
    fp = _fingerprint(memory_dir, today)
    if fp is None:
        return load_memories(memory_dir, today), None
    tmp = f"{cache_path}.{os.getpid()}.tmp"
    try:
        if os.path.exists(cache_path):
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
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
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
        os.replace(tmp, cache_path)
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
