"""Local SQLite FTS5 knowledge archive for FrostByte (ported from context-mode).

Stores large tool outputs, logs, docs, and web pages on disk in a per-project
SQLite FTS5 database (Porter stemmer + BM25 ranking) so only small, relevant
search snippets enter the model's context window.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any


_SKIP_HTML_TAGS = {"script", "style", "noscript", "svg", "nav", "footer"}
_BLOCK_HTML_TAGS = {"p", "div", "section", "article", "li", "tr", "br", "hr", "pre", "blockquote"}
_HEADING_HTML_TAGS = {"h1": "#", "h2": "##", "h3": "###", "h4": "####", "h5": "#####", "h6": "######"}


class _ReadableHTMLParser(HTMLParser):
    """Minimal stdlib HTML-to-markdown/text extractor."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _SKIP_HTML_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t in _HEADING_HTML_TAGS:
            self._parts.append(f"\n{_HEADING_HTML_TAGS[t]} ")
        elif t in _BLOCK_HTML_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_HTML_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if t in _HEADING_HTML_TAGS or t in _BLOCK_HTML_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        cleaned = re.sub(r"[ \t]+", " ", data)
        if cleaned.strip():
            self._parts.append(cleaned)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        return raw.strip()


def html_to_text(html: str) -> str:
    """Convert raw HTML to clean readable text/markdown."""
    parser = _ReadableHTMLParser()
    parser.feed(html)
    parser.close()
    return parser.get_text()


@dataclass
class TextChunk:
    title: str
    body: str
    has_code: bool = False


@dataclass
class IndexResult:
    source_id: int
    label: str
    source_type: str
    chunks: int
    raw_bytes: int
    reused: bool = False


@dataclass
class SearchHit:
    source_id: int
    label: str
    title: str
    snippet: str
    body: str
    score: float
    raw_bytes: int
    created_at: float = 0.0


@dataclass
class DecisionHit:
    decision_id: int
    workspace: str
    session_id: str
    topic_key: str
    title: str
    decision_text: str
    status: str
    supersedes_id: int | None
    superseded_by_id: int | None
    evidence_source_id: int | None
    evidence_available: bool
    evidence_ref: str
    created_at: float
    score: float = 0.0
    evidence_unavailable_reason: str = ""


def _normalize_workspace_key(workspace: str) -> str:
    """Normalize a workspace path/identifier for strict isolation."""
    raw = str(workspace or "").strip()
    if not raw:
        raise ValueError("workspace is required")
    norm = raw.replace("\\", "/")
    unc_prefix = "//" if norm.startswith("//") else ""
    body = re.sub(r"/+", "/", norm[2:] if unc_prefix else norm)
    norm = unc_prefix + body
    if len(norm) > 1 and norm.endswith("/") and not re.fullmatch(r"[A-Za-z]:/", norm):
        norm = norm.rstrip("/")
    if re.match(r"^[A-Za-z]:(?:/|$)", norm):
        norm = norm.lower()
    return norm


def _detect_source_type(text: str, hint: str = "auto") -> str:
    if hint and hint != "auto":
        return hint
    stripped = text.lstrip()
    if stripped.startswith("<") and ("<html" in stripped[:500].lower() or "<body" in stripped[:500].lower()):
        return "html"
    if (stripped.startswith("{") or stripped.startswith("[")) and len(stripped) > 2:
        try:
            json.loads(stripped)
            return "json"
        except Exception:
            pass
    if re.search(r"^#{1,6}\s+\S", text, re.MULTILINE):
        return "markdown"
    return "text"


def chunk_text(
    text: str,
    *,
    source_type: str = "auto",
    max_chunk_chars: int = 2800,
    max_lines_per_chunk: int = 80,
) -> tuple[str, list[TextChunk]]:
    """Split text into searchable chunks while keeping code fences intact."""
    detected = _detect_source_type(text, source_type)
    if detected == "html":
        text = html_to_text(text)
        detected = "markdown" if re.search(r"^#{1,6}\s+\S", text, re.MULTILINE) else "text"

    if detected == "json":
        try:
            parsed = json.loads(text)
            text = json.dumps(parsed, indent=2, ensure_ascii=False)
        except Exception:
            pass

    lines = text.splitlines()
    if not lines:
        return detected, [TextChunk(title="empty", body="", has_code=False)]

    chunks: list[TextChunk] = []

    if detected == "markdown":
        current_title = "intro"
        current_lines: list[str] = []
        current_chars = 0
        in_fence = False
        has_code = False

        def flush_md() -> None:
            nonlocal current_lines, current_chars, has_code
            body = "\n".join(current_lines).rstrip("\r\n")
            if body.strip():
                chunks.append(TextChunk(title=current_title, body=body, has_code=has_code))
            current_lines = []
            current_chars = 0
            has_code = False

        for line in lines:
            stripped = line.lstrip()
            if stripped.startswith("```") or stripped.startswith("~~~"):
                in_fence = not in_fence
                has_code = True
            if not in_fence and re.match(r"^#{1,6}\s+\S", stripped):
                if current_lines:
                    flush_md()
                current_title = stripped.lstrip("#").strip()[:120]
            current_lines.append(line)
            current_chars += len(line) + 1
            if not in_fence and (current_chars >= max_chunk_chars or len(current_lines) >= max_lines_per_chunk):
                flush_md()
        if current_lines:
            flush_md()
    else:
        start_idx = 0
        while start_idx < len(lines):
            buf: list[str] = []
            chars = 0
            idx = start_idx
            while idx < len(lines):
                ln = lines[idx]
                if buf and (chars + len(ln) + 1 > max_chunk_chars or len(buf) >= max_lines_per_chunk):
                    break
                buf.append(ln)
                chars += len(ln) + 1
                idx += 1
            body = "\n".join(buf)
            if buf:
                title = f"lines {start_idx + 1}-{idx}"
                chunks.append(TextChunk(title=title, body=body, has_code=False))
            start_idx = idx

    if not chunks:
        chunks.append(TextChunk(title="content", body=text[:max_chunk_chars], has_code=False))
    return detected, chunks


def _sanitize_fts_terms(query: str) -> list[str]:
    """Extract safe FTS5 terms from an arbitrary user/agent query."""
    tokens = re.findall(r"[A-Za-z0-9_]+", query)
    seen: set[str] = set()
    out: list[str] = []
    for tok in tokens:
        low = tok.lower()
        if len(low) < 2 and not low.isdigit():
            continue
        if low not in seen:
            seen.add(low)
            out.append(low)
    return out[:12]


def _build_fts_match(query: str) -> str:
    terms = _sanitize_fts_terms(query)
    if not terms:
        return ""
    if len(terms) == 1:
        return f'"{terms[0]}"*'
    return " OR ".join(f'"{t}"*' for t in terms)


def _build_trigram_match(query: str) -> str:
    """Build an FTS5 trigram MATCH expression for substring/path/symbol hits."""
    seen: set[str] = set()
    terms: list[str] = []
    for raw_tok in re.findall(r"[A-Za-z0-9_./:-]{3,}", query):
        cleaned = raw_tok.strip(".:-").replace('"', "")
        low = cleaned.lower()
        if len(low) >= 3 and low not in seen:
            seen.add(low)
            terms.append(low)
    for tok in _sanitize_fts_terms(query):
        if len(tok) >= 3 and tok not in seen:
            seen.add(tok)
            terms.append(tok)
    if not terms:
        return ""
    terms = terms[:10]
    if len(terms) == 1:
        return f'"{terms[0]}"'
    return " OR ".join(f'"{t}"' for t in terms)


class ContextStore:
    """Persistent SQLite FTS5 archive for large tool outputs & documents."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._has_trigram: bool = False
        self._init_schema()

    @contextmanager
    def _connect(self, *, busy_timeout_ms: int = 10000):
        ms = max(50, int(busy_timeout_ms))
        conn = sqlite3.connect(str(self.db_path), timeout=max(0.2, ms / 1000.0))
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(f"PRAGMA busy_timeout={ms}")
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    label TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    content_hash TEXT NOT NULL UNIQUE,
                    raw_bytes INTEGER NOT NULL,
                    chunk_count INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    last_accessed REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_sources_label ON sources(label);
                CREATE INDEX IF NOT EXISTS idx_sources_accessed ON sources(last_accessed);

                CREATE TABLE IF NOT EXISTS chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    has_code INTEGER NOT NULL DEFAULT 0,
                    byte_len INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_chunks_source ON chunks(source_id);

                CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                    title,
                    body,
                    content='chunks',
                    content_rowid='id',
                    tokenize='porter unicode61'
                );

                CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
                    INSERT INTO chunks_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
                END;
                CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
                    INSERT INTO chunks_fts(chunks_fts, rowid, title, body) VALUES('delete', old.id, old.title, old.body);
                END;
                CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE ON chunks BEGIN
                    INSERT INTO chunks_fts(chunks_fts, rowid, title, body) VALUES('delete', old.id, old.title, old.body);
                    INSERT INTO chunks_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
                END;

                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS epoch_memory (
                    session_key TEXT PRIMARY KEY,
                    memory_json TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 1,
                    digest TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS slot_fill_cache (
                    text_hash TEXT PRIMARY KEY,
                    model TEXT NOT NULL,
                    slots_json TEXT NOT NULL,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS session_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL,
                    tool_name TEXT NOT NULL DEFAULT '',
                    target TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL,
                    source_id INTEGER,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_session_events_sid ON session_events(session_id, id DESC);
                CREATE INDEX IF NOT EXISTS idx_session_events_created ON session_events(created_at DESC);

                CREATE VIRTUAL TABLE IF NOT EXISTS session_events_fts USING fts5(
                    kind,
                    target,
                    summary,
                    content='session_events',
                    content_rowid='id',
                    tokenize='porter unicode61'
                );

                CREATE TRIGGER IF NOT EXISTS session_events_ai AFTER INSERT ON session_events BEGIN
                    INSERT INTO session_events_fts(rowid, kind, target, summary)
                    VALUES (new.id, new.kind, new.target, new.summary);
                END;
                CREATE TRIGGER IF NOT EXISTS session_events_ad AFTER DELETE ON session_events BEGIN
                    INSERT INTO session_events_fts(session_events_fts, rowid, kind, target, summary)
                    VALUES('delete', old.id, old.kind, old.target, old.summary);
                END;
                CREATE TRIGGER IF NOT EXISTS session_events_au AFTER UPDATE ON session_events BEGIN
                    INSERT INTO session_events_fts(session_events_fts, rowid, kind, target, summary)
                    VALUES('delete', old.id, old.kind, old.target, old.summary);
                    INSERT INTO session_events_fts(rowid, kind, target, summary)
                    VALUES (new.id, new.kind, new.target, new.summary);
                END;

                CREATE TABLE IF NOT EXISTS regret_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL,
                    tool_name TEXT NOT NULL DEFAULT '',
                    strategy TEXT NOT NULL DEFAULT '',
                    content_hash TEXT NOT NULL DEFAULT '',
                    source_id INTEGER,
                    raw_bytes INTEGER NOT NULL DEFAULT 0,
                    out_bytes INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_regret_kind_ts ON regret_events(kind, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_regret_hash_ts ON regret_events(content_hash, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_regret_sid_ts ON regret_events(source_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS dna_metrics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dna_name TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    raw_chars INTEGER NOT NULL DEFAULT 0,
                    out_chars INTEGER NOT NULL DEFAULT 0,
                    saved_chars INTEGER NOT NULL DEFAULT 0,
                    source_id INTEGER,
                    recoverable INTEGER NOT NULL DEFAULT 0,
                    reason TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_dna_metrics_name_ts ON dna_metrics(dna_name, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_dna_metrics_sid ON dna_metrics(source_id);

                CREATE TABLE IF NOT EXISTS decision_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    workspace TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    topic_key TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    decision_text TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    supersedes_id INTEGER,
                    superseded_by_id INTEGER,
                    evidence_source_id INTEGER,
                    evidence_ref TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_decision_records_ws_ts
                    ON decision_records(workspace, created_at DESC, id DESC);
                CREATE INDEX IF NOT EXISTS idx_decision_records_ws_topic
                    ON decision_records(workspace, topic_key, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_decision_records_ws_status
                    ON decision_records(workspace, status, created_at DESC);

                CREATE VIRTUAL TABLE IF NOT EXISTS decision_records_fts USING fts5(
                    title,
                    decision_text,
                    evidence_ref,
                    content='decision_records',
                    content_rowid='id',
                    tokenize='porter unicode61'
                );

                CREATE TRIGGER IF NOT EXISTS decision_records_ai AFTER INSERT ON decision_records BEGIN
                    INSERT INTO decision_records_fts(rowid, title, decision_text, evidence_ref)
                    VALUES (new.id, new.title, new.decision_text, new.evidence_ref);
                END;
                CREATE TRIGGER IF NOT EXISTS decision_records_ad AFTER DELETE ON decision_records BEGIN
                    INSERT INTO decision_records_fts(decision_records_fts, rowid, title, decision_text, evidence_ref)
                    VALUES('delete', old.id, old.title, old.decision_text, old.evidence_ref);
                END;
                CREATE TRIGGER IF NOT EXISTS decision_records_au
                AFTER UPDATE OF title, decision_text, evidence_ref ON decision_records BEGIN
                    INSERT INTO decision_records_fts(decision_records_fts, rowid, title, decision_text, evidence_ref)
                    VALUES('delete', old.id, old.title, old.decision_text, old.evidence_ref);
                    INSERT INTO decision_records_fts(rowid, title, decision_text, evidence_ref)
                    VALUES (new.id, new.title, new.decision_text, new.evidence_ref);
                END;
                """
            )
            # Idempotent migration for sources.session_id
            try:
                conn.execute("ALTER TABLE sources ADD COLUMN session_id TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError:
                pass
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sources_session ON sources(session_id)")
            # Idempotent migration for sources.workspace (empty = legacy/unverified ownership)
            try:
                conn.execute("ALTER TABLE sources ADD COLUMN workspace TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError:
                pass
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sources_workspace ON sources(workspace)")
            # Optional FTS5 trigram mirror for substring, path, and partial-symbol matching.
            try:
                conn.executescript(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts_trigram USING fts5(
                        title,
                        body,
                        content='chunks',
                        content_rowid='id',
                        tokenize='trigram'
                    );

                    CREATE TRIGGER IF NOT EXISTS chunks_tri_ai AFTER INSERT ON chunks BEGIN
                        INSERT INTO chunks_fts_trigram(rowid, title, body) VALUES (new.id, new.title, new.body);
                    END;
                    CREATE TRIGGER IF NOT EXISTS chunks_tri_ad AFTER DELETE ON chunks BEGIN
                        INSERT INTO chunks_fts_trigram(chunks_fts_trigram, rowid, title, body)
                        VALUES('delete', old.id, old.title, old.body);
                    END;
                    CREATE TRIGGER IF NOT EXISTS chunks_tri_au AFTER UPDATE ON chunks BEGIN
                        INSERT INTO chunks_fts_trigram(chunks_fts_trigram, rowid, title, body)
                        VALUES('delete', old.id, old.title, old.body);
                        INSERT INTO chunks_fts_trigram(rowid, title, body) VALUES (new.id, new.title, new.body);
                    END;
                    """
                )
                self._has_trigram = True
                bf_row = conn.execute(
                    "SELECT value FROM meta WHERE key = 'trigram_backfilled'"
                ).fetchone()
                if bf_row is None or int(bf_row["value"]) != 1:
                    if conn.execute("SELECT 1 FROM chunks LIMIT 1").fetchone() is not None:
                        conn.execute(
                            "INSERT INTO chunks_fts_trigram(chunks_fts_trigram) VALUES('rebuild')"
                        )
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES ('trigram_backfilled', 1) "
                        "ON CONFLICT(key) DO UPDATE SET value = 1"
                    )
            except sqlite3.OperationalError:
                self._has_trigram = False

    def get_slot_fill_cache(self, text_hash: str) -> dict[str, Any] | None:
        th = str(text_hash or "").strip()
        if not th:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT text_hash, model, slots_json, prompt_tokens, output_tokens, latency_ms, created_at "
                "FROM slot_fill_cache WHERE text_hash = ?",
                (th,),
            ).fetchone()
        if row is None:
            return None
        return {
            "text_hash": str(row["text_hash"]),
            "model": str(row["model"]),
            "slots_json": str(row["slots_json"]),
            "prompt_tokens": int(row["prompt_tokens"]),
            "output_tokens": int(row["output_tokens"]),
            "latency_ms": int(row["latency_ms"]),
            "created_at": float(row["created_at"]),
        }

    def put_slot_fill_cache(
        self,
        text_hash: str,
        slots_json: str,
        *,
        model: str = "",
        prompt_tokens: int = 0,
        output_tokens: int = 0,
        latency_ms: int = 0,
        ttl_sec: float = 30 * 86400.0,
        now: float | None = None,
    ) -> None:
        th = str(text_hash or "").strip()
        if not th:
            return
        ts = float(now if now is not None else time.time())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO slot_fill_cache(text_hash, model, slots_json, prompt_tokens, output_tokens, latency_ms, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(text_hash) DO UPDATE SET
                    model = excluded.model,
                    slots_json = excluded.slots_json,
                    prompt_tokens = excluded.prompt_tokens,
                    output_tokens = excluded.output_tokens,
                    latency_ms = excluded.latency_ms,
                    created_at = excluded.created_at
                """,
                (th, str(model or ""), str(slots_json or ""), int(prompt_tokens), int(output_tokens), int(latency_ms), ts),
            )
            if ttl_sec > 0:
                conn.execute(
                    "DELETE FROM slot_fill_cache WHERE created_at < ?",
                    (ts - float(ttl_sec),),
                )

    def prune_slot_fill_cache(
        self,
        *,
        ttl_sec: float = 30 * 86400.0,
        now: float | None = None,
    ) -> int:
        """Delete ``slot_fill_cache`` entries older than ``ttl_sec`` (default 30 days)."""
        if ttl_sec <= 0:
            return 0
        ts = float(now if now is not None else time.time())
        cutoff = ts - float(ttl_sec)
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM slot_fill_cache WHERE created_at < ?", (cutoff,))
            return int(cur.rowcount or 0)

    def get_slot_fill_stats(self) -> dict[str, int]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(prompt_tokens), 0) AS pt, "
                "COALESCE(SUM(output_tokens), 0) AS ot, COALESCE(SUM(latency_ms), 0) AS lm "
                "FROM slot_fill_cache"
            ).fetchone()
        return {
            "entries": int(row["n"]) if row else 0,
            "prompt_tokens": int(row["pt"]) if row else 0,
            "output_tokens": int(row["ot"]) if row else 0,
            "latency_ms": int(row["lm"]) if row else 0,
        }

    def load_epoch_memory(self, session_key: str) -> dict[str, Any] | None:
        """Load persisted structured epoch memory for ``session_key``."""
        sk = str(session_key or "").strip()
        if not sk:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT memory_json, revision, digest, updated_at FROM epoch_memory WHERE session_key = ?",
                (sk,),
            ).fetchone()
        if row is None:
            return None
        try:
            mem = json.loads(str(row["memory_json"]))
        except Exception:
            return None
        if not isinstance(mem, dict):
            return None
        return {
            "session_key": sk,
            "memory": mem,
            "revision": int(row["revision"]),
            "digest": str(row["digest"]),
            "updated_at": float(row["updated_at"]),
        }

    def save_epoch_memory(
        self,
        session_key: str,
        memory: dict[str, Any],
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Persist structured epoch memory for ``session_key``, bumping revision only on digest change."""
        from .epoch_memory import compute_memory_digest

        sk = str(session_key or "").strip()
        if not sk:
            raise ValueError("session_key must be non-empty")
        ts = float(now if now is not None else time.time())
        digest = compute_memory_digest(memory)
        mem_json = json.dumps(memory, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with self._connect() as conn:
            cur = conn.execute(
                "SELECT revision, digest, updated_at FROM epoch_memory WHERE session_key = ?",
                (sk,),
            ).fetchone()
            if cur is not None and str(cur["digest"]) == digest:
                return {
                    "session_key": sk,
                    "memory": memory,
                    "revision": int(cur["revision"]),
                    "digest": digest,
                    "updated_at": float(cur["updated_at"]),
                    "changed": False,
                }
            rev = (int(cur["revision"]) + 1) if cur is not None else 1
            conn.execute(
                """
                INSERT INTO epoch_memory(session_key, memory_json, revision, digest, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(session_key) DO UPDATE SET
                    memory_json = excluded.memory_json,
                    revision = excluded.revision,
                    digest = excluded.digest,
                    updated_at = excluded.updated_at
                """,
                (sk, mem_json, rev, digest, ts),
            )
        return {
            "session_key": sk,
            "memory": memory,
            "revision": rev,
            "digest": digest,
            "updated_at": ts,
            "changed": True,
        }

    def update_epoch_memory(
        self,
        session_key: str,
        incoming: dict[str, Any],
        *,
        max_open_ideas: int = 20,
        max_resolved_ideas: int = 10,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Merge ``incoming`` structured memory into the persisted session record."""
        from .epoch_memory import merge_epoch_memory

        existing_rec = self.load_epoch_memory(session_key)
        existing_mem = existing_rec["memory"] if existing_rec is not None else None
        merged = merge_epoch_memory(
            existing_mem,
            incoming,
            max_open_ideas=max_open_ideas,
            max_resolved_ideas=max_resolved_ideas,
        )
        return self.save_epoch_memory(session_key, merged, now=now)

    def list_epoch_memories(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """List persisted structured epoch memory records ordered by most recently updated."""
        eff_limit = max(1, min(500, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT session_key, memory_json, revision, digest, updated_at
                FROM epoch_memory
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (eff_limit,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                mem = json.loads(str(row["memory_json"]))
            except Exception:
                mem = {}
            if not isinstance(mem, dict):
                mem = {}
            ideas = [i for i in (mem.get("ideas") or []) if isinstance(i, dict)]
            out.append({
                "session_key": str(row["session_key"]),
                "revision": int(row["revision"]),
                "digest": str(row["digest"]),
                "updated_at": float(row["updated_at"]),
                "counts": {
                    "ideas_open": sum(1 for i in ideas if i.get("status", "open") == "open"),
                    "ideas_done": sum(1 for i in ideas if i.get("status") == "done"),
                    "ideas_discarded": sum(1 for i in ideas if i.get("status") == "discarded"),
                    "decisions": len(mem.get("decisions") or []),
                    "constraints": len(mem.get("constraints") or []),
                    "hashes": len(mem.get("hashes") or []),
                    "numbers": len(mem.get("numbers") or []),
                    "files": len(mem.get("files") or []),
                    "open_tasks": len(mem.get("open_tasks") or []),
                },
                "memory": mem,
            })
        return out

    def update_epoch_idea_status(
        self,
        session_key: str,
        idea_ref: str,
        status: str,
        *,
        reason: str = "",
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Update the lifecycle status ('open'|'done'|'discarded') of a persisted idea."""
        from .epoch_memory import set_idea_status

        rec = self.load_epoch_memory(session_key)
        if rec is None:
            return None
        mem = rec["memory"]
        if not set_idea_status(mem, idea_ref, status, reason=reason):
            return None
        return self.save_epoch_memory(session_key, mem, now=now)

    def _incr_meta(self, conn: sqlite3.Connection, key: str, delta: int) -> None:
        conn.execute(
            """
            INSERT INTO meta(key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = value + excluded.value
            """,
            (key, int(delta)),
        )

    def index_text(
        self,
        label: str,
        content: str,
        *,
        source_type: str = "auto",
        max_chunk_chars: int = 2800,
        session_id: str | None = None,
        workspace: str | None = None,
    ) -> IndexResult:
        """Index text content into FTS5. Deduplicates by SHA-256 content hash (workspace-scoped when given)."""
        encoded = content.encode("utf-8", errors="replace")
        raw_bytes = len(encoded)
        ws_str = _normalize_workspace_key(workspace) if str(workspace or "").strip() else ""
        if ws_str:
            digest = hashlib.sha256(f"ws:{ws_str}\0".encode("utf-8") + encoded).hexdigest()
        else:
            digest = hashlib.sha256(encoded).hexdigest()
        now = time.time()
        sid_str = str(session_id or "").strip()

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id, label, source_type, chunk_count, raw_bytes, last_accessed, session_id FROM sources WHERE content_hash = ?",
                (digest,),
            ).fetchone()
            if existing is not None:
                need_sid_update = bool(sid_str and not str(existing["session_id"] or ""))
                if need_sid_update or (now - float(existing["last_accessed"] or 0.0) >= 300.0):
                    conn.execute("BEGIN IMMEDIATE")
                    if need_sid_update:
                        conn.execute(
                            "UPDATE sources SET last_accessed = ?, session_id = ? WHERE id = ?",
                            (now, sid_str, existing["id"]),
                        )
                    else:
                        conn.execute("UPDATE sources SET last_accessed = ? WHERE id = ?", (now, existing["id"]))
                return IndexResult(
                    source_id=int(existing["id"]),
                    label=str(existing["label"]),
                    source_type=str(existing["source_type"]),
                    chunks=int(existing["chunk_count"]),
                    raw_bytes=int(existing["raw_bytes"]),
                    reused=True,
                )

            detected, chunks = chunk_text(content, source_type=source_type, max_chunk_chars=max_chunk_chars)
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT id, label, source_type, chunk_count, raw_bytes FROM sources WHERE content_hash = ?",
                (digest,),
            ).fetchone()
            if existing is not None:
                conn.execute("UPDATE sources SET last_accessed = ? WHERE id = ?", (now, existing["id"]))
                return IndexResult(
                    source_id=int(existing["id"]),
                    label=str(existing["label"]),
                    source_type=str(existing["source_type"]),
                    chunks=int(existing["chunk_count"]),
                    raw_bytes=int(existing["raw_bytes"]),
                    reused=True,
                )

            cur = conn.execute(
                """
                INSERT INTO sources(label, source_type, content_hash, raw_bytes, chunk_count, created_at, last_accessed, session_id, workspace)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (label, detected, digest, raw_bytes, len(chunks), now, now, sid_str, ws_str),
            )
            source_id = int(cur.lastrowid)
            conn.executemany(
                "INSERT INTO chunks(source_id, title, body, has_code, byte_len) VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        source_id,
                        ch.title,
                        ch.body,
                        1 if ch.has_code else 0,
                        len(ch.body.encode("utf-8", errors="replace")),
                    )
                    for ch in chunks
                ],
            )
            self._incr_meta(conn, "total_indexed_bytes", raw_bytes)
            return IndexResult(
                source_id=source_id,
                label=label,
                source_type=detected,
                chunks=len(chunks),
                raw_bytes=raw_bytes,
                reused=False,
            )

    def index_file(
        self,
        path: Path,
        *,
        label: str | None = None,
        source_type: str = "auto",
        max_bytes: int = 20_000_000,
        workspace: str | None = None,
    ) -> IndexResult:
        """Read a file from disk and index it into FTS5."""
        p = Path(path)
        if not p.is_file():
            raise FileNotFoundError(f"File not found: {p}")
        cap = max(1024, int(max_bytes))
        size = p.stat().st_size
        if size > cap:
            raise ValueError(f"File exceeds {cap:,} byte index limit: {p} ({size:,} B)")
        raw = p.read_bytes()
        if b"\x00" in raw[:1024]:
            raise ValueError(f"Cannot index binary file: {p}")
        text = raw.decode("utf-8", errors="replace")
        if source_type == "auto":
            ext = p.suffix.lower()
            if ext in {".md", ".markdown"}:
                source_type = "markdown"
            elif ext in {".html", ".htm"}:
                source_type = "html"
            elif ext in {".json"}:
                source_type = "json"
        return self.index_text(label or str(p), text, source_type=source_type, workspace=workspace)

    def _record_read_telemetry(
        self,
        *,
        touched_source_ids: list[int] | None = None,
        searches_delta: int = 0,
        bytes_returned_delta: int = 0,
        bytes_avoided_delta: int = 0,
    ) -> None:
        """Best-effort telemetry/last_accessed write so read queries never fail on write locks."""
        if not touched_source_ids and not searches_delta and not bytes_returned_delta and not bytes_avoided_delta:
            return
        now = time.time()
        try:
            with self._connect(busy_timeout_ms=250) as conn:
                if touched_source_ids:
                    placeholders = ",".join("?" for _ in touched_source_ids)
                    conn.execute(
                        f"UPDATE sources SET last_accessed = ? WHERE id IN ({placeholders})",
                        [now, *touched_source_ids],
                    )
                if searches_delta:
                    self._incr_meta(conn, "total_searches", searches_delta)
                if bytes_returned_delta:
                    self._incr_meta(conn, "total_bytes_returned", bytes_returned_delta)
                if bytes_avoided_delta > 0:
                    self._incr_meta(conn, "total_bytes_avoided", bytes_avoided_delta)
        except sqlite3.OperationalError:
            # Never fail or stall a read-only search/slice call due to concurrent writer lock.
            pass

    def _fuzzy_correct_query(
        self,
        conn: sqlite3.Connection,
        query: str,
        *,
        source_id: int | None = None,
        label_prefix: str | None = None,
        sid_filter: str = "",
        workspace_filter: str | None = None,
    ) -> str:
        """Best-effort spelling correction from indexed vocabulary when FTS returns 0 hits."""
        q_terms = [t for t in _sanitize_fts_terms(query) if len(t) >= 4]
        if not q_terms:
            return ""
        sql = [
            "SELECT c.title, c.body FROM chunks c",
            "JOIN sources s ON s.id = c.source_id",
            "WHERE 1=1",
        ]
        params: list[Any] = []
        if source_id is not None:
            sql.append("AND c.source_id = ?")
            params.append(int(source_id))
        if label_prefix:
            sql.append("AND s.label LIKE ?")
            params.append(f"{label_prefix}%")
        if sid_filter:
            sql.append("AND s.session_id = ?")
            params.append(sid_filter)
        if workspace_filter is not None:
            if not workspace_filter:
                return ""
            sql.append("AND s.workspace = ?")
            params.append(workspace_filter)
        else:
            sql.append("AND s.workspace = ''")
            sql.append(
                "AND NOT EXISTS (SELECT 1 FROM decision_records d WHERE d.evidence_source_id = s.id)"
            )
        sql.append("ORDER BY c.id DESC LIMIT 120")
        vocab: set[str] = set()
        for r in conn.execute("\n".join(sql), params).fetchall():
            blob = f"{r['title'] or ''} {r['body'] or ''}"
            for tok in re.findall(r"[A-Za-z0-9_]{4,}", blob):
                low = tok.lower()
                vocab.add(low)
                if "_" in low:
                    for part in low.split("_"):
                        if len(part) >= 4:
                            vocab.add(part)
                if len(vocab) >= 4000:
                    break
            if len(vocab) >= 4000:
                break
        if not vocab:
            return ""
        vocab_list = list(vocab)
        corrected: list[str] = []
        changed = False
        for t in q_terms[:6]:
            if t in vocab:
                corrected.append(t)
                continue
            matches = difflib.get_close_matches(t, vocab_list, n=2, cutoff=0.72)
            if matches:
                corrected.extend(matches)
                changed = True
        if not changed:
            return ""
        return " ".join(dict.fromkeys(corrected))

    def search(
        self,
        queries: list[str] | str,
        *,
        source_id: int | None = None,
        label_prefix: str | None = None,
        session_id: str | None = None,
        scope: str = "project",
        sort: str = "relevance",
        recency_rrf: bool = True,
        limit: int = 8,
        max_bytes: int = 6000,
        workspace: str | None = None,
    ) -> list[SearchHit]:
        """Search indexed chunks with Porter+Trigram BM25, RRF fusion, and fuzzy fallback.

        When ``workspace`` is supplied, strictly isolates results (and fuzzy vocabulary)
        to sources owned by that workspace; empty/whitespace workspace fails closed.
        When ``workspace`` is omitted (legacy unscoped compatibility path), only unowned
        legacy sources not linked as decision evidence are searched.
        """
        req_ws: str | None = None
        if workspace is not None:
            if not str(workspace).strip():
                return []
            req_ws = _normalize_workspace_key(workspace)

        eff_scope = str(scope or "project").strip().lower()
        if eff_scope == "events":
            if req_ws is not None:
                return []
            return self.search_events(
                queries,
                session_id=str(session_id or "").strip(),
                limit=limit,
                max_bytes=max_bytes,
                sort=sort,
            )

        q_list = ([queries] if isinstance(queries, str) else list(queries))[:20]
        eff_limit = max(1, int(limit))
        eff_sort = str(sort or "relevance").strip().lower()
        sid_filter = str(session_id or "").strip() if eff_scope == "session" else ""
        use_rrf = bool(recency_rrf) and source_id is None and eff_sort != "timeline"
        fetch_limit = max(eff_limit * 4, 24) if (use_rrf or self._has_trigram) else eff_limit
        hits: list[SearchHit] = []
        seen_chunk_ids: set[int] = set()
        used_bytes = 0
        touched_sources: dict[int, int] = {}

        def _run_fts(
            conn: sqlite3.Connection, table_name: str, match_expr: str
        ) -> list[sqlite3.Row]:
            if not match_expr:
                return []
            sql = [
                "SELECT c.id AS chunk_id, c.source_id, s.label, s.raw_bytes, s.created_at, c.title, c.body,",
                f"       snippet({table_name}, 1, '>>', '<<', '...', 24) AS snip,",
                f"       bm25({table_name}, 2.0, 1.0) AS rank",
                f"FROM {table_name}",
                f"JOIN chunks c ON c.id = {table_name}.rowid",
                "JOIN sources s ON s.id = c.source_id",
                f"WHERE {table_name} MATCH ?",
            ]
            params: list[Any] = [match_expr]
            if source_id is not None:
                sql.append("AND c.source_id = ?")
                params.append(int(source_id))
            if label_prefix:
                sql.append("AND s.label LIKE ?")
                params.append(f"{label_prefix}%")
            if sid_filter:
                sql.append("AND s.session_id = ?")
                params.append(sid_filter)
            if req_ws is not None:
                sql.append("AND s.workspace = ?")
                params.append(req_ws)
            else:
                sql.append("AND s.workspace = ''")
                sql.append(
                    "AND NOT EXISTS (SELECT 1 FROM decision_records d WHERE d.evidence_source_id = s.id)"
                )
            if eff_sort == "timeline":
                sql.append("ORDER BY s.created_at DESC, c.id DESC LIMIT ?")
            else:
                sql.append("ORDER BY rank ASC LIMIT ?")
            params.append(fetch_limit)
            return list(conn.execute("\n".join(sql), params).fetchall())

        def _rank_positions(seq: list[sqlite3.Row]) -> dict[int, int]:
            pos_map: dict[int, int] = {}
            prev_rank_val: float | None = None
            cur_pos = 1
            for i, r in enumerate(seq):
                r_val = float(r["rank"])
                if prev_rank_val is None or abs(r_val - prev_rank_val) > 1e-9:
                    cur_pos = i + 1
                    prev_rank_val = r_val
                pos_map[int(r["chunk_id"])] = cur_pos
            return pos_map

        with self._connect() as conn:
            for q in q_list:
                if len(hits) >= eff_limit or (max_bytes - used_bytes <= 120 and hits):
                    break
                porter_expr = _build_fts_match(q)
                tri_expr = _build_trigram_match(q) if self._has_trigram else ""
                if not porter_expr and not tri_expr:
                    continue
                porter_rows = _run_fts(conn, "chunks_fts", porter_expr)
                tri_rows: list[sqlite3.Row] = []
                if tri_expr:
                    try:
                        tri_rows = _run_fts(conn, "chunks_fts_trigram", tri_expr)
                    except sqlite3.OperationalError:
                        tri_rows = []
                if not porter_rows and not tri_rows:
                    corrected = self._fuzzy_correct_query(
                        conn,
                        q,
                        source_id=source_id,
                        label_prefix=label_prefix,
                        sid_filter=sid_filter,
                        workspace_filter=req_ws,
                    )
                    if corrected:
                        porter_rows = _run_fts(conn, "chunks_fts", _build_fts_match(corrected))
                        if self._has_trigram and not porter_rows:
                            try:
                                tri_rows = _run_fts(
                                    conn, "chunks_fts_trigram", _build_trigram_match(corrected)
                                )
                            except sqlite3.OperationalError:
                                tri_rows = []

                merged_by_id: dict[int, sqlite3.Row] = {}
                for r in porter_rows:
                    merged_by_id[int(r["chunk_id"])] = r
                for r in tri_rows:
                    cid = int(r["chunk_id"])
                    if cid not in merged_by_id:
                        merged_by_id[cid] = r
                rows = list(merged_by_id.values())

                if eff_sort == "timeline":
                    rows.sort(
                        key=lambda r: (float(r["created_at"] or 0.0), int(r["chunk_id"])),
                        reverse=True,
                    )
                    rrf_scores: dict[int, float] = {}
                elif len(rows) > 1 and (use_rrf or (porter_rows and tri_rows)):
                    # Reciprocal Rank Fusion (k=60): Porter + Trigram + optional recency
                    p_pos = _rank_positions(porter_rows)
                    t_pos = _rank_positions(tri_rows)
                    rec_pos: dict[int, int] = {}
                    if use_rrf:
                        by_recency = sorted(
                            rows,
                            key=lambda r: (float(r["created_at"] or 0.0), int(r["chunk_id"])),
                            reverse=True,
                        )
                        rec_pos = {int(r["chunk_id"]): i + 1 for i, r in enumerate(by_recency)}
                    rrf_scores = {}
                    for r in rows:
                        cid = int(r["chunk_id"])
                        score = 0.0
                        if cid in p_pos:
                            score += 1.0 / (60.0 + p_pos[cid])
                        if cid in t_pos:
                            score += 1.0 / (60.0 + t_pos[cid])
                        if cid in rec_pos:
                            score += 1.0 / (60.0 + rec_pos[cid])
                        rrf_scores[cid] = score
                    rows.sort(
                        key=lambda r: (
                            rrf_scores[int(r["chunk_id"])],
                            float(r["created_at"] or 0.0),
                            int(r["chunk_id"]),
                        ),
                        reverse=True,
                    )
                else:
                    rrf_scores = {}

                for r in rows:
                    cid = int(r["chunk_id"])
                    if cid in seen_chunk_ids:
                        continue
                    seen_chunk_ids.add(cid)
                    body_text = str(r["body"])
                    snip_text = str(r["snip"] or body_text[:400])
                    # Keep within max_bytes budget
                    rem = max_bytes - used_bytes
                    if rem <= 120 and hits:
                        break
                    if len(body_text.encode("utf-8", errors="replace")) > rem:
                        excerpt = snip_text[: max(120, rem)]
                    else:
                        excerpt = body_text
                    used_bytes += len(excerpt.encode("utf-8", errors="replace"))
                    sid = int(r["source_id"])
                    touched_sources[sid] = int(r["raw_bytes"])
                    score_val = float(rrf_scores[cid]) if cid in rrf_scores else float(r["rank"])
                    hits.append(
                        SearchHit(
                            source_id=sid,
                            label=str(r["label"]),
                            title=str(r["title"]),
                            snippet=snip_text,
                            body=excerpt,
                            score=score_val,
                            raw_bytes=int(r["raw_bytes"]),
                            created_at=float(r["created_at"] or 0.0),
                        )
                    )
                    if len(hits) >= eff_limit:
                        break

        avoided = max(0, sum(touched_sources.values()) - used_bytes)
        self._record_read_telemetry(
            touched_source_ids=list(touched_sources.keys()),
            searches_delta=1,
            bytes_returned_delta=used_bytes,
            bytes_avoided_delta=avoided,
        )
        return hits

    def replace_output_with_bm25_chunks(
        self,
        raw_text: str,
        *,
        query_hint: str = "",
        label: str = "tool_output",
        trigger_bytes: int = 4096,
        return_budget: int = 1200,
        session_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Archive oversized raw output verbatim and return top BM25 chunks matching ``query_hint``.

        Safe-mode guard: outputs containing credentials, PEM keys, stack traces, or
        SQL DDL are never archived to SQLite or lossily chunk-replaced.
        """
        if not isinstance(raw_text, str):
            return None
        raw_bytes = len(raw_text.encode("utf-8", errors="replace"))
        if raw_bytes <= max(512, int(trigger_bytes)):
            return None
        from .safe_mode import detect_safe_mode
        from .sqz_filters import meets_net_win_gate

        safe = detect_safe_mode(_ANSI_RE.sub("", raw_text))
        if safe.matched:
            return None
        idx_res = self.index_text(
            label,
            raw_text,
            source_type="auto",
            session_id=session_id,
        )
        sid = idx_res.source_id
        eff_budget = max(320, int(return_budget))
        clean_hint = str(query_hint or "")
        if clean_hint:
            clean_hint = re.sub(
                r"<(?:ADDITIONAL_METADATA|SYSTEM_MESSAGE|CONTEXT_SUMMARY)>.*?</(?:ADDITIONAL_METADATA|SYSTEM_MESSAGE|CONTEXT_SUMMARY)>",
                " ",
                clean_hint,
                flags=re.DOTALL | re.IGNORECASE,
            )
            clean_hint = re.sub(
                r"\[FROSTBYTE_[A-Z0-9_]+[^\]]*\].*?\[/FROSTBYTE_[A-Z0-9_]+\]",
                " ",
                clean_hint,
                flags=re.DOTALL,
            )
            clean_hint = re.sub(r"\s+", " ", clean_hint).strip()
        hits: list[SearchHit] = []
        if clean_hint:
            hits = self.search(
                clean_hint[:300],
                source_id=sid,
                limit=3,
                max_bytes=eff_budget,
                recency_rrf=False,
            )
        chunk_blocks: list[str] = []
        if hits:
            for h in hits:
                chunk_blocks.append(f"[{h.title}]\n{h.body.strip()}")
        hits_bytes = len("\n---\n".join(chunk_blocks).encode("utf-8", errors="replace")) if chunk_blocks else 0
        min_useful_bytes = min(240, eff_budget // 3)
        if not chunk_blocks or hits_bytes < min_useful_bytes:
            # Top up with head lines so low-signal/tiny BM25 hits never shred useful output into a 1-line stub.
            rem_budget = max(160, eff_budget - hits_bytes - (16 if chunk_blocks else 0))
            if chunk_blocks and hits_bytes < 80:
                chunk_blocks.clear()
                rem_budget = eff_budget
            lines = raw_text.splitlines()
            acc: list[str] = []
            used = 0
            for ln in lines[:40]:
                lb = len((ln + "\n").encode("utf-8", errors="replace"))
                if used + lb > rem_budget:
                    if not acc:
                        prefix = ln.encode("utf-8", errors="replace")[:max(1, rem_budget - 3)]
                        acc.append(prefix.decode("utf-8", errors="ignore") + "…")
                    break
                acc.append(ln)
                used += lb
            if acc:
                chunk_blocks.append("\n".join(acc))
        body = "\n---\n".join(chunk_blocks).strip()
        err_line = ""
        for ln in raw_text.splitlines():
            if re.search(r"(?i)\b(?:traceback\b|error:|failed\b|exception\b|assertionerror\b|fatal:)", ln):
                cand = ln.strip()[:220]
                if cand and cand not in body:
                    err_line = cand
                break
        parts = [f"[frostbyte: {raw_bytes:,} B archived verbatim -> source_id={sid}; top BM25 chunk(s)]"]
        if err_line:
            parts.append(f"[signal] {err_line}")
        if body:
            parts.append(body)
        parts.append(
            f'[more: fb_search(source_id={sid}, queries=["<keyword>"]) or '
            f"fb_read_slices(requests=[{{'source_id': {sid}, 'start_line': 1, 'end_line': 120}}])]"
        )
        rendered = "\n".join(parts)
        out_bytes = len(rendered.encode("utf-8", errors="replace"))
        _dna_name = (
            "presend_bm25"
            if str(label or "").startswith("presend:")
            else ("post_tool_bm25" if str(label or "").startswith("post_tool:") else "bm25_chunks")
        )
        if not meets_net_win_gate(raw_bytes, out_bytes):
            try:
                self.record_dna_metric(
                    _dna_name,
                    "skipped",
                    raw_chars=len(raw_text),
                    out_chars=len(raw_text),
                    reason="net_win_gate",
                )
            except Exception:
                pass
            return None
        try:
            self.record_regret(
                "condense",
                tool_name=label,
                strategy="bm25_chunks",
                content_hash=hashlib.sha256(raw_text.encode("utf-8", errors="replace")).hexdigest()[:24],
                source_id=sid,
                raw_bytes=raw_bytes,
                out_bytes=out_bytes,
                session_id=session_id or "",
            )
            self.record_dna_metric(
                _dna_name,
                "applied",
                raw_chars=len(raw_text),
                out_chars=len(rendered),
                source_id=sid,
                recoverable=True,
            )
        except Exception:
            pass
        return {
            "source_id": sid,
            "raw_bytes": raw_bytes,
            "out_bytes": out_bytes,
            "hits": len(hits),
            "text": rendered,
        }

    def record_regret(
        self,
        kind: str,
        *,
        tool_name: str = "",
        strategy: str = "",
        content_hash: str = "",
        source_id: int | None = None,
        raw_bytes: int = 0,
        out_bytes: int = 0,
        session_id: str = "",
    ) -> int:
        """Record a compression/regret telemetry event ('condense', 'quick_rerun', 'ref_expand')."""
        eff_kind = str(kind or "").strip().lower()
        if eff_kind not in {"condense", "quick_rerun", "ref_expand"}:
            return 0
        now = time.time()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO regret_events (session_id, kind, tool_name, strategy, content_hash, source_id, raw_bytes, out_bytes, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(session_id or "")[:120],
                    eff_kind,
                    str(tool_name or "")[:120],
                    str(strategy or "")[:80],
                    str(content_hash or "")[:64],
                    int(source_id) if source_id is not None else None,
                    max(0, int(raw_bytes)),
                    max(0, int(out_bytes)),
                    now,
                ),
            )
            return int(cur.lastrowid or 0)

    def check_and_record_quick_rerun(
        self,
        tool_name: str,
        raw_text: str,
        *,
        session_id: str = "",
        window_sec: float = 120.0,
    ) -> bool:
        """Record a ``quick_rerun`` regret signal if byte-identical output repeated within ``window_sec``."""
        if not raw_text or len(raw_text) < 64:
            return False
        from .safe_mode import detect_safe_mode

        if detect_safe_mode(_ANSI_RE.sub("", raw_text)).has_secrets:
            return False
        digest = hashlib.sha256(f"{tool_name}\0{raw_text}".encode("utf-8", errors="replace")).hexdigest()[:24]
        now = time.time()
        cutoff = now - max(5.0, float(window_sec))
        with self._connect() as conn:
            prev = conn.execute(
                "SELECT id FROM regret_events WHERE content_hash = ? AND created_at >= ? ORDER BY id DESC LIMIT 1",
                (digest, cutoff),
            ).fetchone()
            raw_b = len(raw_text.encode("utf-8", errors="replace"))
            if prev is not None:
                conn.execute(
                    "INSERT INTO regret_events (session_id, kind, tool_name, strategy, content_hash, source_id, raw_bytes, out_bytes, created_at) "
                    "VALUES (?, 'quick_rerun', ?, 'repeat_within_window', ?, NULL, ?, ?, ?)",
                    (str(session_id or "")[:120], str(tool_name or "")[:120], digest, raw_b, raw_b, now),
                )
                return True
            conn.execute(
                "INSERT INTO regret_events (session_id, kind, tool_name, strategy, content_hash, source_id, raw_bytes, out_bytes, created_at) "
                "VALUES (?, 'seen_output', ?, '', ?, NULL, ?, ?, ?)",
                (str(session_id or "")[:120], str(tool_name or "")[:120], digest, raw_b, raw_b, now),
            )
            return False

    def record_ref_expand(
        self,
        source_id: int,
        *,
        via: str = "fb_search",
        session_id: str = "",
    ) -> bool:
        """Record a ``ref_expand`` regret signal when the model expands a condensed source_id."""
        try:
            sid = int(source_id)
        except (TypeError, ValueError):
            return False
        if sid <= 0:
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT label, raw_bytes FROM sources WHERE id = ?",
                (sid,),
            ).fetchone()
            if row is None:
                return False
            label = str(row["label"] or "")
            raw_b = int(row["raw_bytes"] or 0)
            # Only treat expansions of condensed/guarded outputs (not user-fetched docs/indexes) as regret
            is_condensed_src = label.startswith(("post_tool:", "presend:", "turn-read-budget:", "mitm_externalize:", "sqz-dense:"))
            dna_row = conn.execute(
                "SELECT dna_name FROM dna_metrics WHERE outcome = 'applied' AND source_id = ? ORDER BY id DESC LIMIT 1",
                (sid,),
            ).fetchone()
            if not is_condensed_src and dna_row is None:
                c_row = conn.execute(
                    "SELECT id FROM regret_events WHERE kind = 'condense' AND source_id = ? LIMIT 1",
                    (sid,),
                ).fetchone()
                if c_row is None:
                    return False
            now_ts = time.time()
            conn.execute(
                "INSERT INTO regret_events (session_id, kind, tool_name, strategy, content_hash, source_id, raw_bytes, out_bytes, created_at) "
                "VALUES (?, 'ref_expand', ?, ?, '', ?, ?, 0, ?)",
                (str(session_id or "")[:120], label[:120], str(via or "")[:80], sid, raw_b, now_ts),
            )
            corr_dna = str(dna_row["dna_name"]) if dna_row is not None else ""
            if not corr_dna:
                from .dna_telemetry import infer_dna_name_from_label

                corr_dna = infer_dna_name_from_label(label)
            if corr_dna:
                conn.execute(
                    "INSERT INTO dna_metrics (dna_name, outcome, raw_chars, out_chars, saved_chars, source_id, recoverable, reason, created_at) "
                    "VALUES (?, 'reread', ?, 0, 0, ?, 1, ?, ?)",
                    (corr_dna[:80], raw_b, sid, str(via or "")[:80], now_ts),
                )
            return True

    def record_dna_metric(
        self,
        dna_name: str,
        outcome: str,
        *,
        raw_chars: int = 0,
        out_chars: int = 0,
        source_id: int | None = None,
        recoverable: bool = False,
        reason: str = "",
    ) -> int:
        """Record a per-DNA telemetry counter row ('applied', 'skipped', or 'reread')."""
        eff_name = str(dna_name or "").strip()[:80]
        eff_outcome = str(outcome or "").strip().lower()
        if not eff_name or eff_outcome not in {"applied", "skipped", "reread"}:
            return 0
        raw_c = max(0, int(raw_chars))
        out_c = max(0, int(out_chars))
        saved_c = max(0, raw_c - out_c) if eff_outcome == "applied" else 0
        sid_val = int(source_id) if isinstance(source_id, int) and source_id > 0 else None
        rec_flag = 1 if (recoverable or sid_val is not None) else 0
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO dna_metrics "
                "(dna_name, outcome, raw_chars, out_chars, saved_chars, source_id, recoverable, reason, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (eff_name, eff_outcome, raw_c, out_c, saved_c, sid_val, rec_flag, str(reason or "")[:80], time.time()),
            )
            return int(cur.lastrowid or 0)

    def dna_roi_summary(self, *, days: int = 7) -> dict[str, Any]:
        """Aggregate per-DNA ROI counters: eligible, applied, skipped, net_saved_chars, and correlated rereads."""
        if not self.db_path.exists():
            return {
                "window_days": int(days),
                "by_dna": {},
                "totals": {
                    "eligible": 0,
                    "applied": 0,
                    "skipped": 0,
                    "net_saved_chars": 0,
                    "recoverable_applied": 0,
                    "rereads": 0,
                    "reread_raw_chars": 0,
                },
            }
        cutoff = time.time() - max(1, int(days)) * 86400.0
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT dna_name, outcome, COUNT(*) AS cnt, "
                "COALESCE(SUM(raw_chars), 0) AS raw_c, "
                "COALESCE(SUM(out_chars), 0) AS out_c, "
                "COALESCE(SUM(saved_chars), 0) AS saved_c, "
                "COALESCE(SUM(CASE WHEN recoverable = 1 THEN 1 ELSE 0 END), 0) AS rec_cnt "
                "FROM dna_metrics WHERE created_at >= ? "
                "GROUP BY dna_name, outcome",
                (cutoff,),
            ).fetchall()
        by_dna: dict[str, dict[str, Any]] = {}
        for r in rows:
            name = str(r["dna_name"])
            outc = str(r["outcome"])
            entry = by_dna.setdefault(name, {
                "eligible": 0,
                "applied": 0,
                "skipped": 0,
                "apply_rate_pct": 0.0,
                "raw_chars": 0,
                "out_chars": 0,
                "net_saved_chars": 0,
                "recoverable_applied": 0,
                "rereads": 0,
                "reread_rate_pct": 0.0,
                "reread_raw_chars": 0,
            })
            cnt = int(r["cnt"] or 0)
            if outc == "applied":
                entry["applied"] += cnt
                entry["raw_chars"] += int(r["raw_c"] or 0)
                entry["out_chars"] += int(r["out_c"] or 0)
                entry["net_saved_chars"] += int(r["saved_c"] or 0)
                entry["recoverable_applied"] += int(r["rec_cnt"] or 0)
            elif outc == "skipped":
                entry["skipped"] += cnt
            elif outc == "reread":
                entry["rereads"] += cnt
                entry["reread_raw_chars"] += int(r["raw_c"] or 0)
        tot = {
            "eligible": 0,
            "applied": 0,
            "skipped": 0,
            "net_saved_chars": 0,
            "recoverable_applied": 0,
            "rereads": 0,
            "reread_raw_chars": 0,
        }
        for _name, e in by_dna.items():
            e["eligible"] = e["applied"] + e["skipped"]
            e["apply_rate_pct"] = round((e["applied"] / e["eligible"]) * 100.0, 1) if e["eligible"] > 0 else 0.0
            e["reread_rate_pct"] = (
                round((e["rereads"] / e["recoverable_applied"]) * 100.0, 1)
                if e["recoverable_applied"] > 0
                else 0.0
            )
            tot["eligible"] += e["eligible"]
            tot["applied"] += e["applied"]
            tot["skipped"] += e["skipped"]
            tot["net_saved_chars"] += e["net_saved_chars"]
            tot["recoverable_applied"] += e["recoverable_applied"]
            tot["rereads"] += e["rereads"]
            tot["reread_raw_chars"] += e["reread_raw_chars"]
        return {"window_days": int(days), "by_dna": by_dna, "totals": tot}

    def regret_summary(self, *, days: int = 7) -> dict[str, Any]:
        """Summarize compression regret signals (ref expands + quick re-runs) over the last ``days``."""
        if not self.db_path.exists():
            return {
                "window_days": int(days),
                "condensed_total": 0,
                "ref_expands": 0,
                "quick_reruns": 0,
                "regret_rate_pct": 0.0,
                "top_regret_tools": [],
            }
        cutoff = time.time() - max(1, int(days)) * 86400.0
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT kind, COUNT(*) AS cnt FROM regret_events WHERE created_at >= ? GROUP BY kind",
                (cutoff,),
            ).fetchall()
            counts = {str(r["kind"]): int(r["cnt"]) for r in rows}
            condensed = counts.get("condense", 0)
            expands = counts.get("ref_expand", 0)
            reruns = counts.get("quick_rerun", 0)
            regret_total = expands + reruns
            denom = max(1, condensed + reruns)
            rate = round((regret_total / denom) * 100.0, 2) if regret_total > 0 else 0.0
            top_rows = conn.execute(
                "SELECT tool_name, kind, COUNT(*) AS cnt FROM regret_events "
                "WHERE kind IN ('ref_expand', 'quick_rerun') AND created_at >= ? "
                "GROUP BY tool_name, kind ORDER BY cnt DESC LIMIT 5",
                (cutoff,),
            ).fetchall()
            top_tools = [
                {"tool": str(r["tool_name"]), "kind": str(r["kind"]), "count": int(r["cnt"])}
                for r in top_rows
            ]
            return {
                "window_days": int(days),
                "condensed_total": condensed,
                "ref_expands": expands,
                "quick_reruns": reruns,
                "regret_rate_pct": rate,
                "top_regret_tools": top_tools,
            }

    def record_event(
        self,
        kind: str,
        summary: str,
        *,
        session_id: str = "",
        tool_name: str = "",
        target: str = "",
        source_id: int | None = None,
        max_events_per_session: int = 500,
    ) -> int:
        """Append a structured session journal event to SQLite + FTS5 (fail-open)."""
        k = str(kind or "command").strip().lower()[:24]
        summ = re.sub(r"\s+", " ", str(summary or "").strip())[:400]
        if not summ:
            return 0
        sid_str = str(session_id or "").strip()[:120]
        tname = str(tool_name or "").strip()[:64]
        tgt = str(target or "").strip()[:180]
        now = time.time()
        try:
            with self._connect() as conn:
                last = conn.execute(
                    "SELECT id, kind, target, summary FROM session_events WHERE session_id = ? ORDER BY id DESC LIMIT 1",
                    (sid_str,),
                ).fetchone()
                if last is not None and str(last["kind"]) == k and str(last["target"]) == tgt and str(last["summary"]) == summ:
                    return int(last["id"])
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """
                    INSERT INTO session_events(session_id, kind, tool_name, target, summary, source_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sid_str, k, tname, tgt, summ, int(source_id) if source_id is not None else None, now),
                )
                ev_id = int(cur.lastrowid)
                if max_events_per_session > 0:
                    conn.execute(
                        """
                        DELETE FROM session_events
                        WHERE session_id = ?
                          AND id NOT IN (
                              SELECT id FROM session_events WHERE session_id = ? ORDER BY id DESC LIMIT ?
                          )
                        """,
                        (sid_str, sid_str, int(max_events_per_session)),
                    )
                return ev_id
        except sqlite3.OperationalError:
            return 0

    def search_events(
        self,
        queries: list[str] | str,
        *,
        session_id: str = "",
        limit: int = 8,
        max_bytes: int = 2048,
        sort: str = "relevance",
    ) -> list[SearchHit]:
        """BM25 / timeline search over recorded session journal events."""
        q_list = ([queries] if isinstance(queries, str) else list(queries))[:20]
        eff_limit = max(1, int(limit))
        eff_sort = str(sort or "relevance").strip().lower()
        sid_str = str(session_id or "").strip()
        hits: list[SearchHit] = []
        seen_ids: set[int] = set()
        used_bytes = 0
        with self._connect() as conn:
            for q in q_list:
                if len(hits) >= eff_limit or (max_bytes - used_bytes <= 80 and hits):
                    break
                match_expr = _build_fts_match(q)
                if not match_expr:
                    continue
                sql = [
                    "SELECT e.id, e.kind, e.tool_name, e.target, e.summary, e.source_id, e.created_at,",
                    "       bm25(session_events_fts, 1.5, 2.0, 1.0) AS rank",
                    "FROM session_events_fts",
                    "JOIN session_events e ON e.id = session_events_fts.rowid",
                    "WHERE session_events_fts MATCH ?",
                ]
                params: list[Any] = [match_expr]
                if sid_str:
                    sql.append("AND e.session_id = ?")
                    params.append(sid_str)
                if eff_sort == "timeline":
                    sql.append("ORDER BY e.created_at DESC, e.id DESC LIMIT ?")
                else:
                    sql.append("ORDER BY rank ASC LIMIT ?")
                params.append(eff_limit)
                rows = conn.execute("\n".join(sql), params).fetchall()
                for r in rows:
                    eid = int(r["id"])
                    if eid in seen_ids:
                        continue
                    seen_ids.add(eid)
                    tgt = str(r["target"] or "").strip()
                    src_note = f" (source_id={int(r['source_id'])})" if r["source_id"] is not None else ""
                    line = f"[{r['kind']}] {tgt}: {r['summary']}{src_note}" if tgt else f"[{r['kind']}] {r['summary']}{src_note}"
                    lb = len(line.encode("utf-8", errors="replace"))
                    if used_bytes + lb > max_bytes and hits:
                        break
                    used_bytes += lb
                    hits.append(
                        SearchHit(
                            source_id=int(r["source_id"]) if r["source_id"] is not None else eid,
                            label=f"event:{r['kind']}",
                            title=f"ev#{eid}" + (f" {tgt}" if tgt else ""),
                            snippet=line[:240],
                            body=line,
                            score=float(r["rank"]),
                            raw_bytes=lb,
                            created_at=float(r["created_at"] or 0.0),
                        )
                    )
                    if len(hits) >= eff_limit:
                        break
        return hits

    def build_resume_state(
        self,
        session_id: str = "",
        *,
        max_bytes: int = 2048,
    ) -> str:
        """Build a <=2 KB priority-scored post-compaction journal resume block (never cuts mid-row)."""
        eff_max = max(256, int(max_bytes))
        sid_str = str(session_id or "").strip()
        with self._connect() as conn:
            if sid_str:
                rows = conn.execute(
                    "SELECT id, kind, target, summary, source_id, created_at FROM session_events "
                    "WHERE session_id = ? ORDER BY id DESC LIMIT 80",
                    (sid_str,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, kind, target, summary, source_id, created_at FROM session_events "
                    "ORDER BY id DESC LIMIT 80"
                ).fetchall()
        if not rows:
            return ""

        import math

        weights = {
            "error": 6.0,
            "decision": 5.5,
            "edit": 4.5,
            "prompt": 3.5,
            "command": 1.5,
            "index": 1.0,
        }
        # Rows are ordered newest-first; track targets that already recovered via a newer passing
        # edit/command so stale resolved errors don't crowd out recent milestones.
        resolved_targets: set[str] = set()
        scored: list[tuple[float, int, Any, bool]] = []
        for age_rank, r in enumerate(rows):
            kind = str(r["kind"] or "").lower()
            tgt_raw = str(r["target"] or "").strip()
            summ_low = str(r["summary"] or "").lower()
            tgt_parts = {
                p.strip().replace("\\", "/").lower()
                for p in tgt_raw.split(",")
                if p.strip()
            }
            is_resolved_err = False
            if kind == "edit":
                if "exit=0" in summ_low or ("exit=" not in summ_low and "error" not in summ_low and "fail" not in summ_low):
                    resolved_targets.update(tgt_parts)
            elif kind == "command":
                if "exit 0" in summ_low or ("passed" in summ_low and "failed" not in summ_low):
                    resolved_targets.update(tgt_parts)
            elif kind == "error":
                if tgt_parts and tgt_parts.issubset(resolved_targets):
                    is_resolved_err = True
                elif "verify exit=" in summ_low and tgt_parts and (tgt_parts & resolved_targets):
                    is_resolved_err = True

            w = 0.35 if is_resolved_err else weights.get(kind, 1.2)
            score = w / (1.0 + math.log1p(age_rank) * 0.35)
            scored.append((score, int(r["id"]), r, is_resolved_err))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)

        header = f'<frostbyte_resume session="{sid_str or "project"}" events="{len(rows)}">'
        footer = 'more: fb_search(queries=["<topic>"], scope="events")\n</frostbyte_resume>'
        overhead = len((header + "\n" + footer + "\n").encode("utf-8"))
        budget = max(64, eff_max - overhead)

        picked: list[tuple[int, str]] = []
        used = 0
        for _, eid, r, is_resolved_err in scored:
            kind = "resolved" if is_resolved_err else str(r["kind"])
            tgt = str(r["target"] or "").strip()
            summ = str(r["summary"] or "").strip()
            src_sfx = f" [src#{int(r['source_id'])}]" if r["source_id"] is not None else ""
            full_line = f"- #{eid} [{kind}] {tgt}: {summ}{src_sfx}" if tgt else f"- #{eid} [{kind}] {summ}{src_sfx}"
            full_b = len((full_line + "\n").encode("utf-8", errors="replace"))
            if used + full_b <= budget:
                picked.append((eid, full_line))
                used += full_b
            else:
                ptr = f"- #{eid} [{kind}] {tgt[:48] or 'event'}{src_sfx} (search scope='events')"
                ptr_b = len((ptr + "\n").encode("utf-8", errors="replace"))
                if used + ptr_b <= budget:
                    picked.append((eid, ptr))
                    used += ptr_b
        if not picked:
            return ""
        picked.sort(key=lambda x: x[0])
        return "\n".join([header, *[ln for _, ln in picked], footer])

    def record_decision(
        self,
        *,
        workspace: str,
        session_id: str,
        title: str,
        decision_text: str,
        topic_key: str = "",
        supersedes_id: int | None = None,
        evidence_source_id: int | None = None,
        evidence_ref: str = "",
        created_at: float | None = None,
    ) -> int:
        """Record an explicit cross-session decision with strict workspace and revision rules.

        ``topic_key`` is informational grouping metadata ONLY and never marks an older
        decision as superseded. Only an explicit ``supersedes_id`` within the exact same
        workspace transitions the target record to ``status='superseded'``.
        """
        ws_norm = _normalize_workspace_key(workspace)
        sid_str = str(session_id or "").strip()[:120]
        if not sid_str:
            raise ValueError("session_id is required")
        title_clean = re.sub(r"\s+", " ", str(title or "").strip())[:200]
        if not title_clean:
            raise ValueError("title is required")
        body_clean = re.sub(r"\s+", " ", str(decision_text or "").strip())[:2000]
        if not body_clean:
            raise ValueError("decision_text is required")
        topic_clean = re.sub(r"\s+", " ", str(topic_key or "").strip())[:120]
        ev_ref_clean = re.sub(r"\s+", " ", str(evidence_ref or "").strip())[:260]

        sup_id: int | None = None
        if supersedes_id is not None:
            if isinstance(supersedes_id, bool) or not isinstance(supersedes_id, int) or supersedes_id <= 0:
                raise ValueError("supersedes_id must be a positive integer")
            sup_id = int(supersedes_id)

        ev_src_id: int | None = None
        if evidence_source_id is not None:
            if isinstance(evidence_source_id, bool) or not isinstance(evidence_source_id, int) or evidence_source_id <= 0:
                raise ValueError("evidence_source_id must be a positive integer")
            ev_src_id = int(evidence_source_id)

        ts = float(created_at if created_at is not None else time.time())
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if sup_id is not None:
                prev = conn.execute(
                    "SELECT id, workspace, status, superseded_by_id FROM decision_records WHERE id = ?",
                    (sup_id,),
                ).fetchone()
                if prev is None:
                    raise ValueError(f"supersedes_id={sup_id} not found")
                if str(prev["workspace"]) != ws_norm:
                    raise ValueError(
                        f"supersedes_id={sup_id} belongs to a different workspace and cannot be superseded across workspaces"
                    )
                if prev["superseded_by_id"] is not None:
                    raise ValueError(
                        f"supersedes_id={sup_id} is already superseded by dec#{int(prev['superseded_by_id'])}"
                    )
            if ev_src_id is not None:
                ev_src = conn.execute(
                    """
                    SELECT s.id, s.workspace,
                           EXISTS(
                               SELECT 1 FROM chunks c
                               WHERE c.source_id = s.id
                                 AND length(trim(c.body, ' ' || char(9) || char(10) || char(13))) > 0
                           ) AS has_readable_content
                    FROM sources s
                    WHERE s.id = ?
                    """,
                    (ev_src_id,),
                ).fetchone()
                if ev_src is None:
                    raise ValueError(f"evidence_source_id={ev_src_id} not found")
                ev_ws = str(ev_src["workspace"] or "")
                if not ev_ws:
                    raise ValueError(
                        f"evidence_source_id={ev_src_id} has no verified workspace ownership and cannot be linked"
                    )
                if ev_ws != ws_norm:
                    raise ValueError(
                        f"evidence_source_id={ev_src_id} belongs to a different workspace and cannot be linked across workspaces"
                    )
                if not bool(ev_src["has_readable_content"]):
                    raise ValueError(
                        f"evidence_source_id={ev_src_id} has no readable content and cannot be linked as evidence"
                    )

            cur = conn.execute(
                """
                INSERT INTO decision_records(
                    workspace, session_id, topic_key, title, decision_text,
                    status, supersedes_id, superseded_by_id,
                    evidence_source_id, evidence_ref, created_at
                )
                VALUES (?, ?, ?, ?, ?, 'active', ?, NULL, ?, ?, ?)
                """,
                (
                    ws_norm,
                    sid_str,
                    topic_clean,
                    title_clean,
                    body_clean,
                    sup_id,
                    ev_src_id,
                    ev_ref_clean,
                    ts,
                ),
            )
            new_id = int(cur.lastrowid)
            if sup_id is not None:
                conn.execute(
                    "UPDATE decision_records SET status = 'superseded', superseded_by_id = ? WHERE id = ?",
                    (new_id, sup_id),
                )
            return new_id

    @staticmethod
    def _row_to_decision_hit(row: sqlite3.Row, *, score: float = 0.0) -> DecisionHit:
        ev_sid = int(row["evidence_source_id"]) if row["evidence_source_id"] is not None else None
        dec_ws = str(row["workspace"])
        live_sid = row["live_source_id"]
        live_ws = str(row["live_source_workspace"] or "")
        has_readable = bool(row["has_readable_content"])
        if ev_sid is None:
            ev_avail = False
            unavail_reason = ""
        elif live_sid is None:
            ev_avail = False
            unavail_reason = "missing"
        elif not live_ws:
            ev_avail = False
            unavail_reason = "unverified ownership"
        elif live_ws != dec_ws:
            ev_avail = False
            unavail_reason = "workspace mismatch"
        elif not has_readable:
            ev_avail = False
            unavail_reason = "unreadable/empty"
        else:
            ev_avail = True
            unavail_reason = ""
        return DecisionHit(
            decision_id=int(row["id"]),
            workspace=dec_ws,
            session_id=str(row["session_id"]),
            topic_key=str(row["topic_key"] or ""),
            title=str(row["title"]),
            decision_text=str(row["decision_text"]),
            status=str(row["status"] or "active"),
            supersedes_id=int(row["supersedes_id"]) if row["supersedes_id"] is not None else None,
            superseded_by_id=int(row["superseded_by_id"]) if row["superseded_by_id"] is not None else None,
            evidence_source_id=ev_sid,
            evidence_available=ev_avail,
            evidence_ref=str(row["evidence_ref"] or ""),
            created_at=float(row["created_at"] or 0.0),
            score=float(score),
            evidence_unavailable_reason=unavail_reason,
        )

    def get_decision(self, decision_id: int, *, workspace: str | None = None) -> DecisionHit | None:
        """Fetch a single recorded decision with live evidence-availability status."""
        if isinstance(decision_id, bool) or not isinstance(decision_id, int) or decision_id <= 0:
            return None
        ws_norm = _normalize_workspace_key(workspace) if workspace is not None else None
        sql = [
            "SELECT d.id, d.workspace, d.session_id, d.topic_key, d.title, d.decision_text,",
            "       d.status, d.supersedes_id, d.superseded_by_id,",
            "       d.evidence_source_id, d.evidence_ref, d.created_at,",
            "       s.id AS live_source_id, s.workspace AS live_source_workspace,",
            "       EXISTS(SELECT 1 FROM chunks c WHERE c.source_id = s.id AND length(trim(c.body, ' ' || char(9) || char(10) || char(13))) > 0) AS has_readable_content",
            "FROM decision_records d",
            "LEFT JOIN sources s ON s.id = d.evidence_source_id",
            "WHERE d.id = ?",
        ]
        params: list[Any] = [int(decision_id)]
        if ws_norm is not None:
            sql.append("AND d.workspace = ?")
            params.append(ws_norm)
        with self._connect() as conn:
            row = conn.execute("\n".join(sql), params).fetchone()
        return self._row_to_decision_hit(row) if row is not None else None

    @staticmethod
    def _format_decision_index_line(hit: DecisionHit) -> str:
        ts_str = time.strftime("%Y-%m-%d %H:%M", time.gmtime(hit.created_at)) if hit.created_at else "unknown"
        if hit.status == "active":
            st = f"ACTIVE replaces=dec#{hit.supersedes_id}" if hit.supersedes_id is not None else "ACTIVE"
        else:
            st = f"SUPERSEDED_BY=dec#{hit.superseded_by_id}" if hit.superseded_by_id is not None else "SUPERSEDED"
        topic_part = f" | topic={hit.topic_key}" if hit.topic_key else ""
        ref_part = f" ({hit.evidence_ref})" if hit.evidence_ref else ""
        if hit.evidence_available and hit.evidence_source_id is not None:
            ev_part = f"evidence: src#{hit.evidence_source_id}{ref_part}"
        elif hit.evidence_source_id is not None:
            reason = hit.evidence_unavailable_reason or "unavailable"
            extra_ref = f"; {hit.evidence_ref}" if hit.evidence_ref else ""
            ev_part = f"evidence: unavailable (src#{hit.evidence_source_id} {reason}{extra_ref})"
        else:
            ev_part = f"evidence: unavailable{ref_part}"
        title_compact = hit.title[:120]
        return f"- dec#{hit.decision_id} [{st}] | {ts_str} | sess={hit.session_id}{topic_part} | {title_compact} | {ev_part}"

    def search_decisions(
        self,
        queries: list[str] | str,
        *,
        workspace: str,
        include_superseded: bool = True,
        limit: int = 8,
        max_bytes: int = 2400,
    ) -> list[DecisionHit]:
        """Cross-session FTS5 decision search within a single workspace (no topic_key filter).

        Ranks active decisions ahead of explicitly superseded decisions. Within each
        status group, ranks by BM25-weighted RRF with recency tie-break. Checks live
        ``sources`` existence so missing/pruned evidence is flagged ``evidence_available=False``.
        """
        ws_norm = _normalize_workspace_key(workspace)
        q_list = ([queries] if isinstance(queries, str) else list(queries))[:20]
        eff_limit = max(1, int(limit))
        eff_max_bytes = max(256, int(max_bytes))
        fetch_limit = max(eff_limit * 4, 24)
        hits: list[DecisionHit] = []
        seen_ids: set[int] = set()
        used_bytes = 0

        with self._connect() as conn:
            for q in q_list:
                if len(hits) >= eff_limit:
                    break
                match_expr = _build_fts_match(str(q or ""))
                if not match_expr:
                    continue
                sql = [
                    "SELECT d.id, d.workspace, d.session_id, d.topic_key, d.title, d.decision_text,",
                    "       d.status, d.supersedes_id, d.superseded_by_id,",
                    "       d.evidence_source_id, d.evidence_ref, d.created_at,",
                    "       s.id AS live_source_id, s.workspace AS live_source_workspace,",
                    "       EXISTS(SELECT 1 FROM chunks c WHERE c.source_id = s.id AND length(trim(c.body, ' ' || char(9) || char(10) || char(13))) > 0) AS has_readable_content,",
                    "       bm25(decision_records_fts, 3.0, 2.0, 1.5) AS rank",
                    "FROM decision_records_fts",
                    "JOIN decision_records d ON d.id = decision_records_fts.rowid",
                    "LEFT JOIN sources s ON s.id = d.evidence_source_id",
                    "WHERE decision_records_fts MATCH ?",
                    "  AND d.workspace = ?",
                ]
                params: list[Any] = [match_expr, ws_norm]
                if not include_superseded:
                    sql.append("  AND d.status = 'active'")
                sql.append("ORDER BY rank ASC LIMIT ?")
                params.append(fetch_limit)
                rows = list(conn.execute("\n".join(sql), params).fetchall())
                if not rows:
                    continue

                bm25_pos: dict[int, int] = {}
                prev_r: float | None = None
                cur_pos = 1
                for i, r in enumerate(rows):
                    rv = float(r["rank"])
                    if prev_r is None or abs(rv - prev_r) > 1e-9:
                        cur_pos = i + 1
                        prev_r = rv
                    bm25_pos[int(r["id"])] = cur_pos

                by_recency = sorted(
                    rows,
                    key=lambda r: (float(r["created_at"] or 0.0), int(r["id"])),
                    reverse=True,
                )
                rec_pos = {int(r["id"]): i + 1 for i, r in enumerate(by_recency)}

                scored: list[tuple[int, float, float, int, sqlite3.Row]] = []
                for r in rows:
                    did = int(r["id"])
                    status_bucket = 0 if str(r["status"]) == "active" else 1
                    rrf = (2.0 / (60.0 + bm25_pos[did])) + (0.5 / (60.0 + rec_pos[did]))
                    scored.append((status_bucket, -rrf, -float(r["created_at"] or 0.0), -did, r))
                scored.sort(key=lambda item: (item[0], item[1], item[2], item[3]))

                for _, neg_rrf, _, _, r in scored:
                    did = int(r["id"])
                    if did in seen_ids:
                        continue
                    seen_ids.add(did)
                    hit = self._row_to_decision_hit(r, score=-neg_rrf)
                    line_b = len((self._format_decision_index_line(hit) + "\n").encode("utf-8", errors="replace"))
                    if hits and used_bytes + line_b > eff_max_bytes:
                        break
                    used_bytes += line_b
                    hits.append(hit)
                    if len(hits) >= eff_limit:
                        break
        return hits

    @classmethod
    def format_decision_index(cls, hits: list[DecisionHit], *, max_bytes: int = 2400) -> str:
        """Render a compact Layer-1 cross-session decision index pointing to original evidence."""
        if not hits:
            return "No matching decisions found."
        eff_max = max(256, int(max_bytes))
        header = "# Decision Index (cross-session; active first)"
        lines = [header]
        used = len((header + "\n").encode("utf-8", errors="replace"))
        first_avail_src: int | None = None
        for h in hits:
            ln = cls._format_decision_index_line(h)
            lb = len((ln + "\n").encode("utf-8", errors="replace"))
            if len(lines) > 1 and used + lb > eff_max:
                break
            lines.append(ln)
            used += lb
            if first_avail_src is None and h.evidence_available and h.evidence_source_id is not None:
                first_avail_src = h.evidence_source_id
        if first_avail_src is not None:
            footer = f'[open proof: fb_read_slices(requests=[{{"source_id": {first_avail_src}}}])]'
            if used + len((footer + "\n").encode("utf-8", errors="replace")) <= eff_max:
                lines.append(footer)
        return "\n".join(lines)

    def list_sources(
        self,
        limit: int = 20,
        *,
        workspace: str | None = None,
    ) -> list[dict[str, Any]]:
        req_ws: str | None = None
        if workspace is not None:
            if not str(workspace).strip():
                return []
            req_ws = _normalize_workspace_key(workspace)
        with self._connect() as conn:
            if req_ws is not None:
                rows = conn.execute(
                    """
                    SELECT id, label, source_type, raw_bytes, chunk_count, created_at, last_accessed
                    FROM sources
                    WHERE workspace = ?
                    ORDER BY last_accessed DESC
                    LIMIT ?
                    """,
                    (req_ws, max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, label, source_type, raw_bytes, chunk_count, created_at, last_accessed
                    FROM sources
                    WHERE workspace = ''
                      AND NOT EXISTS (
                          SELECT 1 FROM decision_records d WHERE d.evidence_source_id = sources.id
                      )
                    ORDER BY last_accessed DESC
                    LIMIT ?
                    """,
                    (max(1, int(limit)),),
                ).fetchall()
            return [dict(r) for r in rows]

    def read_lines(
        self,
        source_id: int,
        *,
        start_line: int = 1,
        end_line: int = 200,
        workspace: str | None = None,
    ) -> dict[str, Any] | None:
        """Read numbered line slices from an indexed ContextStore source.

        When ``workspace`` is supplied, strictly verifies that the source has matching,
        non-empty workspace ownership AND non-empty readable chunk content; otherwise
        returns ``None`` (refusing legacy unowned, cross-workspace, and empty sources).

        When ``workspace`` is omitted (legacy unscoped compatibility path), ONLY
        unowned legacy sources that are not linked as decision evidence may be read;
        workspace-owned sources and decision evidence are refused fail-closed.
        """
        if not self.db_path.exists():
            return None
        sid = int(source_id)
        req_ws: str | None = None
        if workspace is not None:
            if not str(workspace).strip():
                return None
            req_ws = _normalize_workspace_key(workspace)
        with self._connect() as conn:
            src = conn.execute(
                "SELECT id, label, source_type, raw_bytes, workspace FROM sources WHERE id = ?",
                (sid,),
            ).fetchone()
            if src is None:
                return None
            src_ws = str(src["workspace"] or "")
            if req_ws is not None:
                if not src_ws or src_ws != req_ws:
                    return None
            else:
                if src_ws:
                    return None
                linked = conn.execute(
                    "SELECT 1 FROM decision_records WHERE evidence_source_id = ? LIMIT 1",
                    (sid,),
                ).fetchone()
                if linked is not None:
                    return None
            chunk_rows = conn.execute(
                "SELECT body FROM chunks WHERE source_id = ? ORDER BY id ASC",
                (sid,),
            ).fetchall()
        joined = "\n".join(str(r["body"]) for r in chunk_rows)
        if req_ws is not None and not joined.strip():
            return None
        self._record_read_telemetry(touched_source_ids=[sid])

        all_lines = joined.splitlines()
        total = len(all_lines)
        if total == 0:
            return {
                "source_id": sid,
                "label": str(src["label"]),
                "source_type": str(src["source_type"]),
                "raw_bytes": int(src["raw_bytes"]),
                "total_lines": 0,
                "start_line": 0,
                "end_line": 0,
                "lines": [],
            }
        s = min(max(1, int(start_line)), total)
        e = min(max(s, int(end_line)), total)
        return {
            "source_id": sid,
            "label": str(src["label"]),
            "source_type": str(src["source_type"]),
            "raw_bytes": int(src["raw_bytes"]),
            "total_lines": total,
            "start_line": s,
            "end_line": e,
            "lines": [f"{idx}: {all_lines[idx - 1]}" for idx in range(s, e + 1)],
        }

    def purge(self, *, source_id: int | None = None, older_than_days: float | None = None) -> int:
        with self._connect() as conn:
            if source_id is not None:
                cur = conn.execute("DELETE FROM sources WHERE id = ?", (int(source_id),))
                return cur.rowcount
            if older_than_days is not None:
                cutoff = time.time() - (older_than_days * 86400.0)
                cur = conn.execute("DELETE FROM sources WHERE last_accessed < ?", (cutoff,))
                return cur.rowcount
            cur = conn.execute("DELETE FROM sources")
            return cur.rowcount

    def prune_db(
        self,
        *,
        older_than_days: float = 14.0,
        max_sources: int = 2000,
        vacuum: bool = True,
        force_vacuum: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Prune stale ContextStore sources/caches and reclaim disk space via VACUUM."""
        db_before = self.db_path.stat().st_size if self.db_path.exists() else 0
        ts = float(time.time() if now is None else now)
        sources_deleted = 0
        epoch_deleted = 0
        with self._connect() as conn:
            if older_than_days is not None and float(older_than_days) > 0:
                cutoff = ts - (float(older_than_days) * 86400.0)
                cur = conn.execute("DELETE FROM sources WHERE last_accessed < ?", (cutoff,))
                sources_deleted += int(cur.rowcount or 0)
            if max_sources is not None and int(max_sources) > 0:
                cur = conn.execute(
                    "DELETE FROM sources WHERE id IN ("
                    "SELECT id FROM sources ORDER BY last_accessed DESC, id DESC LIMIT -1 OFFSET ?"
                    ")",
                    (int(max_sources),),
                )
                sources_deleted += int(cur.rowcount or 0)
            epoch_ttl_days = max(float(older_than_days or 0.0), 30.0)
            cur_ep = conn.execute(
                "DELETE FROM epoch_memory WHERE updated_at < ?",
                (ts - epoch_ttl_days * 86400.0,),
            )
            epoch_deleted = int(cur_ep.rowcount or 0)
            rem_row = conn.execute("SELECT COUNT(*) AS cnt FROM sources").fetchone()
            sources_remaining = int(rem_row["cnt"]) if rem_row else 0

        slot_deleted = self.prune_slot_fill_cache(
            ttl_sec=max(float(older_than_days or 0.0), 30.0) * 86400.0,
            now=ts,
        )
        total_deleted = sources_deleted + epoch_deleted + slot_deleted
        vacuumed = False
        if vacuum and (total_deleted > 0 or force_vacuum):
            conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
            try:
                conn.execute("PRAGMA busy_timeout=15000")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.execute("VACUUM")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                vacuumed = True
            finally:
                conn.close()
        db_after = self.db_path.stat().st_size if self.db_path.exists() else 0
        return {
            "sources_deleted": sources_deleted,
            "slot_cache_deleted": slot_deleted,
            "epoch_memory_deleted": epoch_deleted,
            "sources_remaining": sources_remaining,
            "db_bytes_before": db_before,
            "db_bytes_after": db_after,
            "bytes_reclaimed": max(0, db_before - db_after),
            "vacuumed": vacuumed,
        }

    def stats(self) -> dict[str, Any]:
        from .sqz_filters import estimate_cached_cost_savings

        if not self.db_path.exists():
            return {
                "sources": 0,
                "chunks": 0,
                "raw_bytes_indexed": 0,
                "searches": 0,
                "bytes_returned": 0,
                "bytes_avoided": 0,
                "est_tokens_avoided": 0,
                "cost_savings": estimate_cached_cost_savings(0),
                "regret": self.regret_summary(),
                "dna_roi": self.dna_roi_summary(),
                "db_bytes": 0,
            }
        with self._connect() as conn:
            s_row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(raw_bytes), 0) AS raw_b, COALESCE(SUM(chunk_count), 0) AS ch_cnt FROM sources"
            ).fetchone()
            ev_row = conn.execute("SELECT COUNT(*) AS cnt FROM session_events").fetchone()
            meta_rows = conn.execute("SELECT key, value FROM meta").fetchall()
            meta = {str(r["key"]): int(r["value"]) for r in meta_rows}
            avoided = meta.get("total_bytes_avoided", 0)
            est_toks = avoided // 4
            return {
                "sources": int(s_row["cnt"]),
                "chunks": int(s_row["ch_cnt"]),
                "events": int(ev_row["cnt"]) if ev_row is not None else 0,
                "raw_bytes_indexed": int(s_row["raw_b"]),
                "searches": meta.get("total_searches", 0),
                "bytes_returned": meta.get("total_bytes_returned", 0),
                "bytes_avoided": avoided,
                "est_tokens_avoided": est_toks,
                "cost_savings": estimate_cached_cost_savings(est_toks),
                "regret": self.regret_summary(),
                "dna_roi": self.dna_roi_summary(),
                "db_bytes": self.db_path.stat().st_size if self.db_path.exists() else 0,
            }


_SKIP_EXTERNALIZE_TOOLS = frozenset({
    "fb_search", "fb_execute", "fb_batch", "fb_batch_execute", "fb_index",
    "fb_fetch", "fb_read_slices", "fb_batch_search",
    "ctx_search", "ctx_execute", "ctx_batch", "ctx_index", "ctx_batch_execute",
})


_ARCHIVED_MARKER = "[frostbyte: archived in ContextStore"
_PREFERRED_PAYLOAD_KEYS = ("output", "result", "content", "text", "stdout", "body", "data", "stderr", "error")


def _contains_archived_marker(node: Any) -> bool:
    if isinstance(node, str):
        return _ARCHIVED_MARKER in node
    if isinstance(node, dict):
        return any(_contains_archived_marker(v) for v in node.values())
    if isinstance(node, list):
        return any(_contains_archived_marker(item) for item in node)
    return False


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
_PIN_EXIT_CODE_RES = (
    re.compile(r"(?im)\bcommand\s+exited\s+with\s+code\s+(-?\d+)\b"),
    re.compile(r"(?im)\bexit(?:ed)?(?:\s+with)?\s+code[:=\s]+(-?\d+)\b"),
    re.compile(r"(?im)\breturncode[:=\s]+(-?\d+)\b"),
    re.compile(r'"(?:exit_code|returncode|exitCode)"\s*:\s*(-?\d+)'),
)
_PIN_EXCEPTION_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*(?:Error|Exception|Panic|Fatal|Failure))\b")
_PIN_METRIC_RES = (
    re.compile(
        r"(?i)\b(\d+\s+(?:passed|failed|skipped|errors?|xfailed|xpassed|warnings?)"
        r"(?:\s*,\s*\d+\s+(?:passed|failed|skipped|errors?|xfailed|xpassed|warnings?))*"
        r"(?:\s+in\s+[\d.]+s)?)"
    ),
    re.compile(r"(?i)\b(Ran\s+\d+\s+tests?\s+in\s+[\d.]+s(?:\s*\n\s*(?:OK|FAILED[^\r\n]{0,40}))?)"),
    re.compile(r"(?i)\b(test result:\s*(?:ok|FAILED)\b[^\r\n]{0,60})"),
    re.compile(r"(?i)\b((?:total|count|matched|matches|files|rows|items|symbols|saved|errors|failures)\s*[:=]\s*[\d,]+)\b"),
)
_PIN_ERR_LINE_RE = re.compile(
    r"(?im)^(?:FAILED\s+[^\r\n]+|ERROR[:\s]+[^\r\n]+|FATAL[:\s]+[^\r\n]+|"
    r"[A-Z][A-Za-z0-9_]*(?:Error|Exception|Panic|Fatal|Failure):\s*[^\r\n]+)$"
)


def _extract_semantic_pins(
    raw_text: str,
    *,
    extra_meta: dict[str, Any] | None = None,
    max_chars: int = 280,
) -> str:
    """Extract compact deterministic semantic pins (exit code, exceptions, metrics, err line) from large tool text."""
    if not isinstance(raw_text, str) or not raw_text:
        return ""
    total_lines = raw_text.count("\n") + 1
    if len(raw_text) > 400_000:
        scan = f"{raw_text[:200_000]}\n{raw_text[-200_000:]}"
    else:
        scan = raw_text
    scan = _ANSI_RE.sub("", scan)

    exit_code: str | None = None
    for pat in _PIN_EXIT_CODE_RES:
        m = pat.search(scan)
        if m:
            exit_code = m.group(1)
            break
    if exit_code is None and isinstance(extra_meta, dict):
        for k in ("exit_code", "returncode", "exitCode", "code"):
            v = extra_meta.get(k)
            if isinstance(v, int) and not isinstance(v, bool):
                exit_code = str(v)
                break

    exceptions: list[str] = []
    seen_exc: set[str] = set()
    for m in _PIN_EXCEPTION_RE.finditer(scan):
        name = m.group(1)
        if name not in seen_exc:
            seen_exc.add(name)
            exceptions.append(name)
            if len(exceptions) >= 4:
                break

    metrics: list[str] = []
    seen_metrics: set[str] = set()
    for pat in _PIN_METRIC_RES:
        for m in pat.finditer(scan):
            val = " ".join(m.group(1).split()).strip()
            low = val.lower()
            if val and low not in seen_metrics:
                seen_metrics.add(low)
                metrics.append(val[:72])
                if len(metrics) >= 2:
                    break
        if len(metrics) >= 2:
            break

    err_sig = ""
    if (exit_code is not None and exit_code != "0") or exceptions:
        err_matches = _PIN_ERR_LINE_RE.findall(scan)
        if err_matches:
            # Prefer specific Exception: message or FAILED summary near the end of output.
            chosen = ""
            for cand in reversed(err_matches):
                c_clean = " ".join(cand.split()).strip()
                if c_clean:
                    chosen = c_clean
                    if ":" in c_clean and not c_clean.startswith("ERROR:"):
                        break
            if chosen:
                err_sig = chosen[:96].replace('"', "'")

    parts = [f"lines={total_lines:,}"]
    if exit_code is not None:
        parts.append(f"exit_code={exit_code}")
    if exceptions:
        parts.append(f"exceptions=[{', '.join(exceptions)}]")
    if metrics:
        parts.append(f"metrics=[{'; '.join(metrics)}]")
    if err_sig:
        parts.append(f'err="{err_sig}"')

    joined = " | ".join(parts)
    if len(joined) > max_chars:
        joined = joined[: max(0, max_chars - 1)].rstrip() + "…"
    return joined


_ROOT_CAUSE_RE = re.compile(r"\broot[ _-]+cause(?:[:=\s]|$)", re.IGNORECASE)


def archive_recovery_hint(index: IndexResult, raw_text: str, *, preview: str = "") -> str:
    """Point to an omitted diagnostic in a line-preserving archive."""
    cli_search = f"frostbyte ctx-search --source {index.source_id} --limit 1"
    fallback = f'{cli_search} "<error or symbol>".'
    # Transformed formats can have different line numbers from the original.
    if index.source_type not in {"text", "log"} or (
        raw_text.lstrip().startswith("<") and _detect_source_type(raw_text) == "html"
    ):
        return fallback

    error_line = None
    query = "error"
    lines = raw_text.splitlines()
    for number, line in enumerate(lines, 1):
        if _ROOT_CAUSE_RE.search(line) and line not in preview:
            error_line = number
            query = "root cause"
            break
        clean_line = line.strip()
        if _PIN_ERR_LINE_RE.fullmatch(clean_line) and line not in preview:
            error_line = number
            query = clean_line.split(maxsplit=1)[0].split(":", 1)[0][:64]

    if error_line is None:
        return fallback
    start = max(1, error_line - 3)
    end = min(len(lines), error_line + 3)
    return f'Read lines {start}-{end} via fb_read_slices or {cli_search} "{query}".'


def externalize_large_function_responses(
    contents: list[Any],
    store: ContextStore,
    *,
    min_bytes: int = 16384,
    head_chars: int = 1500,
    tail_chars: int = 600,
    preserve_latest: bool = False,
    preserve_latest_max_bytes: int = 24576,
    preserve_latest_single_max_bytes: int = 65536,
    skip_msg_indices: set[int] | None = None,
    skip_part_indices: dict[int, set[int]] | None = None,
) -> dict[str, Any]:
    """Archive oversized ``functionResponse`` payloads into ``ContextStore`` in-place.

    Replaces payloads >= ``min_bytes`` (including nested ``dict``/``list`` leaves and
    oversized structured JSON responses) with a deterministic head+tail preview and
    a ``ContextStore`` source reference so the model can query exact sections via
    ``fb_search`` / ``frostbyte ctx-search`` instead of replaying megabytes.
    """
    if not isinstance(contents, list) or min_bytes < 4096:
        return {
            "externalized": 0,
            "saved_chars": 0,
            "raw_chars": 0,
            "out_chars": 0,
            "raw_preserved_indices": [],
            "raw_preserved_parts": [],
        }

    def _archive_text(
        raw_text: str,
        *,
        label: str,
        source_type: str | None = None,
        preview_text: str | None = None,
        extra_meta: dict[str, Any] | None = None,
        min_bytes_override: int | None = None,
    ) -> tuple[str, int, int] | None:
        if not isinstance(raw_text, str):
            return None
        eff_min = min_bytes if min_bytes_override is None else max(4096, int(min_bytes_override))
        basis = preview_text if preview_text is not None else raw_text
        if len(basis) <= head_chars + tail_chars + 256 or len(basis) * 4 < eff_min:
            return None
        if _ARCHIVED_MARKER in raw_text or "<SYSTEM_MESSAGE>" in raw_text:
            return None
        raw_bytes = len(basis) if basis.isascii() else len(basis.encode("utf-8", errors="replace"))
        if raw_bytes < eff_min:
            return None
        ctype = source_type or ("markdown" if ("\n#" in raw_text or raw_text.lstrip().startswith("#")) else "text")
        res = store.index_text(label, raw_text, source_type=ctype)
        pins = _extract_semantic_pins(raw_text, extra_meta=extra_meta)
        pin_clause = f" Pins: {pins}." if pins else ""
        head_cut = basis[:head_chars]
        nl_head = head_cut.rfind("\n", max(0, head_chars - 240))
        if nl_head > 0:
            head_cut = head_cut[:nl_head]
        tail_cut = basis[-tail_chars:]
        nl_tail = tail_cut.find("\n", 0, min(len(tail_cut), 240))
        if nl_tail != -1 and nl_tail + 1 < len(tail_cut):
            tail_cut = tail_cut[nl_tail + 1 :]
        hint = archive_recovery_hint(res, raw_text, preview=f"{head_cut}\n{tail_cut}")
        stub = (
            f"{head_cut}\n\n"
            f"[frostbyte: archived in ContextStore source #{res.source_id} "
            f"({raw_bytes:,} B, {res.chunks} chunks).{pin_clause} {hint}]\n\n"
            f"{tail_cut}"
        )
        if len(stub) >= len(basis):
            return None
        return stub, len(basis), len(stub)

    externalized = 0
    saved_chars = 0
    ext_raw_chars = 0
    ext_out_chars = 0
    call_inner_by_id: dict[str, str] = {}
    for msg in contents:
        if not isinstance(msg, dict) or not isinstance(msg.get("parts"), list):
            continue
        for p in msg["parts"]:
            if not isinstance(p, dict):
                continue
            fc = p.get("functionCall")
            if not isinstance(fc, dict):
                continue
            fc_id = str(fc.get("id") or "").strip()
            fc_args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
            inner_tool = str(fc_args.get("ToolName") or fc_args.get("tool_name") or "").strip().lower()
            if fc_id and inner_tool:
                call_inner_by_id[fc_id] = inner_tool
    raw_preserved_indices: list[int] = []
    raw_preserved_parts: list[tuple[int, int]] = []
    skip_set = skip_msg_indices or set()
    skip_part_map = skip_part_indices or {}
    preserved_last_part_indices: set[int] = set()
    batch_capped_last = False
    batch_part_floor = min(min_bytes, 4096)
    last_idx = (len(contents) - 1) if contents else -1
    limit_idx = last_idx if preserve_latest and contents else len(contents)
    if preserve_latest and contents:
        last_msg = contents[last_idx]
        if isinstance(last_msg, dict) and isinstance(last_msg.get("parts"), list):
            candidate_last_parts: list[tuple[int, int, bool]] = []
            for p_idx, _lp in enumerate(last_msg["parts"]):
                if not isinstance(_lp, dict):
                    continue
                _lfr = _lp.get("functionResponse")
                if not isinstance(_lfr, dict):
                    continue
                _lt = str(_lfr.get("name") or "tool").strip()
                _lshort = _lt.rsplit("__", 1)[-1].rsplit(":", 1)[-1].lower()
                _lid = str(_lfr.get("id") or "").strip()
                _linner = call_inner_by_id.get(_lid, "")
                if _lshort in _SKIP_EXTERNALIZE_TOOLS or _linner in _SKIP_EXTERNALIZE_TOOLS:
                    continue
                try:
                    _lblob = json.dumps(_lfr.get("response"), ensure_ascii=False, separators=(",", ":"))
                except Exception:
                    _lblob = str(_lfr.get("response"))
                _lbytes = len(_lblob.encode("utf-8", errors="replace"))
                if (
                    _lbytes >= batch_part_floor
                    and len(_lblob) > head_chars + tail_chars + 256
                    and _ARCHIVED_MARKER not in _lblob
                ):
                    _low = _lblob.lower()
                    _has_err = any(tok in _low for tok in ("traceback", '"error"', "exception", "failed", "assertionerror"))
                    candidate_last_parts.append((p_idx, _lbytes, _has_err))
            large_last_parts = [item for item in candidate_last_parts if item[1] >= min_bytes]
            total_cand_bytes = sum(sz for _, sz, _ in candidate_last_parts)
            eff_single_cap = (
                max(preserve_latest_single_max_bytes, min_bytes)
                if preserve_latest_single_max_bytes > 0
                else 0
            )
            if (
                preserve_latest_max_bytes > 0
                and len(candidate_last_parts) >= 2
                and total_cand_bytes > preserve_latest_max_bytes
            ):
                # Parallel tool responses in the latest turn exceed the batch cap
                # (including sub-threshold siblings whose sum exceeds the cap):
                # keep 1 highest-priority response raw (error first, else smallest) and
                # archive the extra siblings BEFORE first send, pinning only the kept part.
                pool = large_last_parts or candidate_last_parts
                keep_candidate = min(
                    pool,
                    key=lambda item: (0 if item[2] else 1, item[1], item[0]),
                )
                preserved_last_part_indices.add(keep_candidate[0])
                raw_preserved_parts.append((last_idx, keep_candidate[0]))
                batch_capped_last = True
                limit_idx = len(contents)
            elif (
                eff_single_cap > 0
                and len(large_last_parts) == 1
                and large_last_parts[0][1] > eff_single_cap
            ):
                # Single massive tool response in the latest turn exceeds the single-part cap:
                # archive BEFORE first send (without pinning raw) so it cannot bloat the warm KV cache.
                limit_idx = len(contents)
            elif large_last_parts:
                raw_preserved_indices.append(last_idx)
                raw_preserved_parts.extend((last_idx, p_idx) for p_idx, _, _ in large_last_parts)
    for msg_idx in range(limit_idx):
        if msg_idx in skip_set:
            continue
        msg = contents[msg_idx]
        if not isinstance(msg, dict):
            continue
        parts = msg.get("parts")
        if not isinstance(parts, list):
            continue
        skip_parts_for_msg = skip_part_map.get(msg_idx)
        msg_min_bytes = (
            batch_part_floor
            if ((msg_idx == last_idx and batch_capped_last) or bool(skip_parts_for_msg))
            else min_bytes
        )
        for part_idx, part in enumerate(parts):
            if msg_idx == last_idx and preserved_last_part_indices and part_idx in preserved_last_part_indices:
                continue
            if skip_parts_for_msg and part_idx in skip_parts_for_msg:
                continue
            if not isinstance(part, dict):
                continue
            fr = part.get("functionResponse")
            if not isinstance(fr, dict):
                continue
            tool_name = str(fr.get("name") or "tool").strip()
            short_name = tool_name.rsplit("__", 1)[-1].rsplit(":", 1)[-1].lower()
            fr_id = str(fr.get("id") or "").strip()
            inner_name = call_inner_by_id.get(fr_id, "")
            if short_name in _SKIP_EXTERNALIZE_TOOLS or inner_name in _SKIP_EXTERNALIZE_TOOLS:
                continue
            resp = fr.get("response")
            resp_meta = resp if isinstance(resp, dict) else None
            part_raw = 0
            part_out = 0
            part_saved = 0

            def _walk_and_externalize(node: Any, path_suffix: str) -> None:
                nonlocal part_raw, part_out, part_saved
                if isinstance(node, dict):
                    seen_keys: set[str] = set()
                    ordered_keys: list[Any] = []
                    for pk in _PREFERRED_PAYLOAD_KEYS:
                        if pk in node:
                            ordered_keys.append(pk)
                            seen_keys.add(pk)
                    for k in list(node.keys()):
                        if k not in seen_keys:
                            ordered_keys.append(k)
                    for k in ordered_keys:
                        val = node.get(k)
                        child_suffix = f"{path_suffix}.{k}" if path_suffix else str(k)
                        if isinstance(val, str):
                            lbl = f"tool:{tool_name}" if not path_suffix else f"tool:{tool_name}:{child_suffix}"
                            archived = _archive_text(
                                val,
                                label=lbl,
                                extra_meta=resp_meta,
                                min_bytes_override=msg_min_bytes,
                            )
                            if archived is not None:
                                stub, r_len, o_len = archived
                                node[k] = stub
                                part_raw += r_len
                                part_out += o_len
                                part_saved += max(0, r_len - o_len)
                        elif isinstance(val, (dict, list)):
                            _walk_and_externalize(val, child_suffix)
                elif isinstance(node, list):
                    for idx, item in enumerate(node):
                        child_suffix = f"{path_suffix}[{idx}]"
                        if isinstance(item, str):
                            archived = _archive_text(
                                item,
                                label=f"tool:{tool_name}:{child_suffix}",
                                extra_meta=resp_meta,
                                min_bytes_override=msg_min_bytes,
                            )
                            if archived is not None:
                                stub, r_len, o_len = archived
                                node[idx] = stub
                                part_raw += r_len
                                part_out += o_len
                                part_saved += max(0, r_len - o_len)
                        elif isinstance(item, (dict, list)):
                            _walk_and_externalize(item, child_suffix)

            if isinstance(resp, str):
                archived = _archive_text(resp, label=f"tool:{tool_name}", min_bytes_override=msg_min_bytes)
                if archived is not None:
                    stub, r_len, o_len = archived
                    fr["response"] = stub
                    part_raw += r_len
                    part_out += o_len
                    part_saved += max(0, r_len - o_len)
            elif isinstance(resp, (dict, list)):
                _walk_and_externalize(resp, "")
                if part_saved == 0 and not _contains_archived_marker(resp):
                    compact = json.dumps(resp, ensure_ascii=False, separators=(",", ":"))
                    if (
                        len(compact.encode("utf-8", errors="replace")) >= msg_min_bytes
                        and len(compact) > head_chars + tail_chars + 256
                    ):
                        pretty = json.dumps(resp, indent=2, ensure_ascii=False)
                        archived = _archive_text(
                            pretty,
                            label=f"tool:{tool_name}",
                            source_type="text",
                            preview_text=compact,
                            min_bytes_override=msg_min_bytes,
                        )
                        if archived is not None:
                            stub, r_len, o_len = archived
                            new_resp: Any = {"output": stub} if isinstance(resp, dict) else stub
                            new_len = len(json.dumps(new_resp, ensure_ascii=False, separators=(",", ":")))
                            if new_len < r_len:
                                fr["response"] = new_resp
                                part_raw += r_len
                                part_out += new_len
                                part_saved += max(0, r_len - new_len)

            if part_saved > 0:
                externalized += 1
                ext_raw_chars += part_raw
                ext_out_chars += part_out
                saved_chars += part_saved

    return {
        "externalized": externalized,
        "saved_chars": saved_chars,
        "raw_chars": ext_raw_chars,
        "out_chars": ext_out_chars,
        "raw_preserved_indices": raw_preserved_indices,
        "raw_preserved_parts": raw_preserved_parts,
    }


_EXPIRY_PRUNED_MARKER = "[pruned "
_PROTECTED_TEST_ACCEPT_RE = re.compile(
    r"(?i)(?:frostbyte\s+accept|\bpytest\b|\b\d+\s+passed\b|\b\d+\s+failed\b|\baccept\s*:\s*(?:pass|fail)\b|\b(?:PASS|FAIL)\b)"
)


_UNSET: Any = object()
_READ_FILE_TOOL_NAMES = frozenset({"read_file", "view_file", "sqz_read_file"})
_HEADER_INTERFACE_SUFFIXES = frozenset({".h", ".hpp", ".hxx", ".hh", ".d.ts", ".pyi", ".idl", ".proto"})


def prune_expired_tool_outputs(
    contents: list[Any],
    store: ContextStore,
    *,
    keep_tail_msgs: int = 6,
    min_chars: int = 6144,
    preserve_last_test_result: bool = True,
    pinned_preserved_test_idx: Any = _UNSET,
) -> dict[str, Any]:
    """Deep-prune old ``functionResponse`` payloads after cache-TTL expiry.

    Only mutates ``functionResponse`` payloads outside the recent ``keep_tail_msgs``
    window (never user text messages, model decisions, root-cause notes, or
    ``file:line`` evidence in assistant/user text parts). Preserves the most recent
    test/accept ``functionResponse`` even if it sits outside the tail window.
    Every pruned payload is archived in ``ContextStore`` before replacement so the
    resulting 1-2 line stub can always be re-read.
    """
    empty_res: dict[str, Any] = {
        "stubs_count": 0,
        "raw_chars": 0,
        "out_chars": 0,
        "saved_chars": 0,
        "source_ids": [],
        "stub_indices": [],
        "preserved_last_test_idx": None,
    }
    if not isinstance(contents, list) or len(contents) <= max(0, int(keep_tail_msgs)):
        return empty_res

    cutoff = len(contents) - max(0, int(keep_tail_msgs))
    eff_min_chars = max(120, int(min_chars))

    # Build call_id -> inner tool name & file path mapping for MCP wrappers and header protection.
    call_inner_by_id: dict[str, str] = {}
    call_path_by_id: dict[str, str] = {}
    for msg in contents:
        if not isinstance(msg, dict) or not isinstance(msg.get("parts"), list):
            continue
        for p in msg["parts"]:
            if not isinstance(p, dict):
                continue
            fc = p.get("functionCall")
            if not isinstance(fc, dict):
                continue
            fc_id = str(fc.get("id") or "").strip()
            fc_args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
            inner_tool = str(fc_args.get("ToolName") or fc_args.get("tool_name") or "").strip().lower()
            if fc_id and inner_tool:
                call_inner_by_id[fc_id] = inner_tool
            fc_path = str(fc_args.get("Path") or fc_args.get("AbsolutePath") or fc_args.get("path") or "").strip()
            if fc_id and fc_path:
                call_path_by_id[fc_id] = fc_path

    # Identify the latest message index containing a test/accept functionResponse so it stays intact.
    # When re-applying a persisted prune epoch, callers pass ``pinned_preserved_test_idx``
    # (including explicit ``None``) so a new test/accept result arriving later in the tail
    # cannot un-protect an earlier message inside the frozen prefix and bust the cache.
    preserved_last_test_idx: int | None = None
    if pinned_preserved_test_idx is not _UNSET:
        preserved_last_test_idx = (
            int(pinned_preserved_test_idx) if pinned_preserved_test_idx is not None else None
        )
    elif preserve_last_test_result:
        for msg_idx in range(len(contents) - 1, -1, -1):
            msg = contents[msg_idx]
            if not isinstance(msg, dict) or not isinstance(msg.get("parts"), list):
                continue
            found = False
            for part in msg["parts"]:
                if not isinstance(part, dict):
                    continue
                fr = part.get("functionResponse")
                if not isinstance(fr, dict):
                    continue
                try:
                    fr_blob = json.dumps(fr.get("response"), ensure_ascii=False)
                except Exception:
                    fr_blob = str(fr.get("response"))
                if _PROTECTED_TEST_ACCEPT_RE.search(fr_blob):
                    found = True
                    break
            if found:
                preserved_last_test_idx = msg_idx
                break

    def _archive_and_stub(
        raw_text: str,
        *,
        turn_idx: int,
        tool_name: str,
        label: str,
        min_chars_limit: int = eff_min_chars,
    ) -> tuple[str, int, int, int] | None:
        if not isinstance(raw_text, str):
            return None
        if len(raw_text) < min_chars_limit:
            return None
        if _EXPIRY_PRUNED_MARKER in raw_text or _ARCHIVED_MARKER in raw_text:
            return None
        ctype = "markdown" if ("\n#" in raw_text or raw_text.lstrip().startswith("#")) else "text"
        res = store.index_text(label, raw_text, source_type=ctype)
        stub = (
            f"[pruned {len(raw_text):,} chars from turn #{turn_idx} ({tool_name}); "
            f"archived in ContextStore source #{res.source_id} (source_id={res.source_id}). "
            f"{archive_recovery_hint(res, raw_text)}]"
        )
        if len(stub) >= len(raw_text):
            return None
        return stub, len(raw_text), len(stub), int(res.source_id)

    stubs_count = 0
    raw_chars_total = 0
    out_chars_total = 0
    saved_chars_total = 0
    source_ids: list[int] = []
    stub_indices: set[int] = set()

    for msg_idx in range(cutoff):
        if preserved_last_test_idx is not None and msg_idx == preserved_last_test_idx:
            continue
        msg = contents[msg_idx]
        if not isinstance(msg, dict):
            continue
        parts = msg.get("parts")
        if not isinstance(parts, list):
            continue
        turn_num = msg_idx + 1
        for part in parts:
            if not isinstance(part, dict):
                continue
            fr = part.get("functionResponse")
            if not isinstance(fr, dict):
                continue
            tool_name = str(fr.get("name") or "tool").strip()
            short_name = tool_name.rsplit("__", 1)[-1].rsplit(":", 1)[-1].lower()
            fr_id = str(fr.get("id") or "").strip()
            inner_name = call_inner_by_id.get(fr_id, "")
            if short_name in _SKIP_EXTERNALIZE_TOOLS or inner_name in _SKIP_EXTERNALIZE_TOOLS:
                continue
            item_min_chars = eff_min_chars
            if eff_min_chars >= 2000 and short_name in _READ_FILE_TOOL_NAMES:
                call_path = call_path_by_id.get(fr_id, "").lower()
                if any(call_path.endswith(suf) for suf in _HEADER_INTERFACE_SUFFIXES):
                    item_min_chars = max(eff_min_chars, 8192)
            resp = fr.get("response")
            part_pruned = False

            def _walk_prune(node: Any, path_suffix: str) -> None:
                nonlocal stubs_count, raw_chars_total, out_chars_total, saved_chars_total, part_pruned
                if isinstance(node, dict):
                    for k in list(node.keys()):
                        val = node.get(k)
                        child_suffix = f"{path_suffix}.{k}" if path_suffix else str(k)
                        if isinstance(val, str):
                            lbl = f"expiry:turn{turn_num}:{tool_name}" if not path_suffix else f"expiry:turn{turn_num}:{tool_name}:{child_suffix}"
                            pruned = _archive_and_stub(
                                val,
                                turn_idx=turn_num,
                                tool_name=tool_name,
                                label=lbl,
                                min_chars_limit=item_min_chars,
                            )
                            if pruned is not None:
                                stub, r_len, o_len, sid = pruned
                                node[k] = stub
                                stubs_count += 1
                                raw_chars_total += r_len
                                out_chars_total += o_len
                                saved_chars_total += max(0, r_len - o_len)
                                source_ids.append(sid)
                                stub_indices.add(msg_idx)
                                part_pruned = True
                        elif isinstance(val, (dict, list)):
                            _walk_prune(val, child_suffix)
                elif isinstance(node, list):
                    for idx, item in enumerate(node):
                        child_suffix = f"{path_suffix}[{idx}]"
                        if isinstance(item, str):
                            pruned = _archive_and_stub(
                                item,
                                turn_idx=turn_num,
                                tool_name=tool_name,
                                label=f"expiry:turn{turn_num}:{tool_name}:{child_suffix}",
                                min_chars_limit=item_min_chars,
                            )
                            if pruned is not None:
                                stub, r_len, o_len, sid = pruned
                                node[idx] = stub
                                stubs_count += 1
                                raw_chars_total += r_len
                                out_chars_total += o_len
                                saved_chars_total += max(0, r_len - o_len)
                                source_ids.append(sid)
                                stub_indices.add(msg_idx)
                                part_pruned = True
                        elif isinstance(item, (dict, list)):
                            _walk_prune(item, child_suffix)

            if isinstance(resp, str):
                pruned = _archive_and_stub(
                    resp,
                    turn_idx=turn_num,
                    tool_name=tool_name,
                    label=f"expiry:turn{turn_num}:{tool_name}",
                    min_chars_limit=item_min_chars,
                )
                if pruned is not None:
                    stub, r_len, o_len, sid = pruned
                    fr["response"] = stub
                    stubs_count += 1
                    raw_chars_total += r_len
                    out_chars_total += o_len
                    saved_chars_total += max(0, r_len - o_len)
                    source_ids.append(sid)
                    stub_indices.add(msg_idx)
            elif isinstance(resp, (dict, list)):
                _walk_prune(resp, "")
                if not part_pruned and not _contains_archived_marker(resp):
                    compact = json.dumps(resp, ensure_ascii=False, separators=(",", ":"))
                    if len(compact) >= item_min_chars and _EXPIRY_PRUNED_MARKER not in compact:
                        pretty = json.dumps(resp, indent=2, ensure_ascii=False)
                        pruned = _archive_and_stub(
                            pretty,
                            turn_idx=turn_num,
                            tool_name=tool_name,
                            label=f"expiry:turn{turn_num}:{tool_name}",
                            min_chars_limit=item_min_chars,
                        )
                        if pruned is not None:
                            stub, _, _, sid = pruned
                            new_resp: Any = {"output": stub} if isinstance(resp, dict) else stub
                            new_len = len(json.dumps(new_resp, ensure_ascii=False, separators=(",", ":")))
                            if new_len < len(compact):
                                fr["response"] = new_resp
                                stubs_count += 1
                                raw_chars_total += len(compact)
                                out_chars_total += new_len
                                saved_chars_total += max(0, len(compact) - new_len)
                                source_ids.append(sid)
                                stub_indices.add(msg_idx)

    return {
        "stubs_count": stubs_count,
        "raw_chars": raw_chars_total,
        "out_chars": out_chars_total,
        "saved_chars": saved_chars_total,
        "source_ids": source_ids,
        "stub_indices": sorted(stub_indices),
        "preserved_last_test_idx": preserved_last_test_idx,
    }


_RESTART_SUMMARY_MARKER = "[summarized from turn #"
_IMPORTANT_LINE_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:root\s+cause|decision|keputusan|evidence|bukti|result|verify|verified|pass|passed|fail|failed|"
    r"risks?|risiko|unverified|ideas?|ide|usulan|proposals?|open\s+tasks?|next\s+steps?|pending|"
    r"belum\s+selesai|todo|dilarang|wajib|jangan|must\s+not|never|constraint|larangan|rollback|commit|accept)\b"
    r"|\b[0-9a-f]{7,40}\b"
    r"|\b\d[\d,._]*\s*(?:passed|failed|tokens?|tok|detik|sec|ms|s|files?|lines?|bytes?|chars?|KB|MB|K|%)\b"
    r"|[A-Za-z0-9_./\\-]+\.(?:jsonl|json|jsx|js|tsx|ts|ya?ml|html|css|toml|md|bat|py)(?![A-Za-z0-9_])(?::\d+(?:-\d+)?)?"
    r")"
)


def _summarize_long_model_reply(
    raw_text: str,
    *,
    turn_idx: int,
    source_id: int,
    max_summary_chars: int = 1600,
) -> str:
    """Compact a long assistant reply into a structured summary preserving key facts.

    Ideas (including all bullets under IDEAS/USULAN/PROPOSALS headings), decisions,
    constraints, hashes, metrics, and file:line references are protected and NEVER
    dropped by the narrative line budget.
    """
    from .epoch_memory import extract_structured_memory

    mem = extract_structured_memory(raw_text, source="model_reply")
    protected_lines: list[str] = []
    seen: set[str] = set()

    def _push(target: list[str], line: str, *, clip: int = 260) -> bool:
        clipped = line[:clip] + ("..." if len(line) > clip else "")
        key = clipped.lower()
        if not clipped or key in seen:
            return False
        seen.add(key)
        target.append(clipped)
        return True

    # 1. Protected sections: NEVER truncated by narrative cap
    open_ideas = [
        i.get("text", "")
        for i in (mem.get("ideas") or [])
        if isinstance(i, dict) and i.get("status", "open") == "open" and i.get("text")
    ]
    if open_ideas:
        _push(protected_lines, "IDEAS:")
        for idea_txt in open_ideas:
            _push(protected_lines, f"  * {idea_txt}", clip=300)
    for d in mem.get("decisions") or []:
        _push(protected_lines, f"DECISION: {d}", clip=280)
    for c in mem.get("constraints") or []:
        _push(protected_lines, f"CONSTRAINT: {c}", clip=280)

    # 2. High-value structured facts (fill remaining budget first)
    fact_lines: list[str] = []
    for line in str(raw_text or "").splitlines():
        ln = line.strip()
        if ln and _IMPORTANT_LINE_RE.search(ln):
            _push(fact_lines, ln, clip=260)

    # 3. Remaining budget applies ONLY to non-protected fact/narrative lines
    header = f"{_RESTART_SUMMARY_MARKER}{turn_idx} ({len(raw_text):,} chars -> structured summary)]:"
    footer = (
        f"[archived full reply in ContextStore source #{source_id}; re-read via "
        f"fb_read_slices(requests=[{{'source_id': {source_id}, 'start_line': 1, 'end_line': 200}}]) "
        f"or fb_search(source_id={source_id}, queries=[...]) if needed]"
    )
    protected_body = "\n".join(f"- {ln}" for ln in protected_lines)
    narrative_budget = max(
        0,
        int(max_summary_chars) - len(header) - len(footer) - len(protected_body) - 16,
    )
    picked_facts: list[str] = []
    used = 0
    for ln in fact_lines:
        add = len(ln) + 3
        if used + add > narrative_budget:
            break
        picked_facts.append(ln)
        used += add

    # Fallback if neither protected nor matching lines found
    if not protected_lines and not picked_facts:
        lines = [ln.strip() for ln in str(raw_text or "").splitlines() if ln.strip()]
        for ln in lines[:3]:
            picked_facts.append(ln[:220] + ("..." if len(ln) > 220 else ""))

    all_out = [*protected_lines, *picked_facts]
    body = "\n".join(f"- {ln}" if not ln.startswith("  *") else ln for ln in all_out)
    return f"{header}\n{body}\n{footer}" if body else f"{header}\n{footer}"


def prune_restart_context(
    contents: list[Any],
    store: ContextStore,
    *,
    keep_tail_msgs: int = 6,
    min_tool_chars: int = 6144,
    min_model_chars: int = 1200,
    preserve_last_test_result: bool = True,
    pinned_preserved_test_idx: Any = _UNSET,
) -> dict[str, Any]:
    """Deep-prune context on the first request after an IDE/supervisor restart.

    1. Reuses ``prune_expired_tool_outputs`` to stub old ``functionResponse`` payloads.
    2. Compacts long ``role == "model"`` text replies outside ``keep_tail_msgs`` into
       structured summaries that preserve decisions, exact numbers, hashes, changed
       files, live ``file:line`` evidence, and goal constraints.
    Never modifies user messages, thought parts, recent tail messages, or the latest
    test/accept result. Idempotent and fully re-readable via ``ContextStore``.
    """
    tool_res = prune_expired_tool_outputs(
        contents,
        store,
        keep_tail_msgs=keep_tail_msgs,
        min_chars=min_tool_chars,
        preserve_last_test_result=preserve_last_test_result,
        pinned_preserved_test_idx=pinned_preserved_test_idx,
    )
    tool_stubs = int(tool_res["stubs_count"])
    raw_chars_total = int(tool_res["raw_chars"])
    out_chars_total = int(tool_res["out_chars"])
    saved_chars_total = int(tool_res["saved_chars"])
    source_ids = list(tool_res["source_ids"])
    preserved_last_test_idx = tool_res["preserved_last_test_idx"]

    model_summaries = 0
    model_summary_indices: set[int] = set()
    if isinstance(contents, list) and len(contents) > max(0, int(keep_tail_msgs)):
        cutoff = len(contents) - max(0, int(keep_tail_msgs))
        eff_min_model = max(400, int(min_model_chars))
        for msg_idx in range(cutoff):
            msg = contents[msg_idx]
            if not isinstance(msg, dict):
                continue
            if str(msg.get("role") or "").strip().lower() != "model":
                continue
            parts = msg.get("parts")
            if not isinstance(parts, list):
                continue
            turn_num = msg_idx + 1
            for part in parts:
                if not isinstance(part, dict) or part.get("thought") is True:
                    continue
                txt = part.get("text")
                if not isinstance(txt, str) or len(txt) < eff_min_model:
                    continue
                if _RESTART_SUMMARY_MARKER in txt or _EXPIRY_PRUNED_MARKER in txt or _ARCHIVED_MARKER in txt:
                    continue
                ctype = "markdown" if ("\n#" in txt or txt.lstrip().startswith("#")) else "text"
                res = store.index_text(f"restart:turn{turn_num}:model", txt, source_type=ctype)
                summary = _summarize_long_model_reply(txt, turn_idx=turn_num, source_id=int(res.source_id))
                if len(summary) >= len(txt):
                    continue
                part["text"] = summary
                model_summaries += 1
                raw_chars_total += len(txt)
                out_chars_total += len(summary)
                saved_chars_total += max(0, len(txt) - len(summary))
                source_ids.append(int(res.source_id))
                model_summary_indices.add(msg_idx)

    return {
        "stubs_count": tool_stubs + model_summaries,
        "tool_stubs_count": tool_stubs,
        "model_summaries_count": model_summaries,
        "raw_chars": raw_chars_total,
        "out_chars": out_chars_total,
        "saved_chars": saved_chars_total,
        "source_ids": source_ids,
        "stub_indices": sorted(set(tool_res.get("stub_indices") or [])),
        "model_summary_indices": sorted(model_summary_indices),
        "preserved_last_test_idx": preserved_last_test_idx,
    }


class _HTMLToMarkdownParser:
    """Minimal stdlib HTML -> Markdown converter for fetch_and_index."""

    def __init__(self) -> None:
        from html.parser import HTMLParser

        outer = self

        class _Impl(HTMLParser):
            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                outer._on_start(tag.lower(), dict(attrs))

            def handle_endtag(self, tag: str) -> None:
                outer._on_end(tag.lower())

            def handle_data(self, data: str) -> None:
                outer._on_data(data)

        self._parser = _Impl(convert_charrefs=True)
        self._skip_depth = 0
        self._in_pre = False
        self._in_code = False
        self._link_href: str | None = None
        self._link_text: list[str] = []
        self._out: list[str] = []

    def _on_start(self, tag: str, attrs: dict[str, str | None]) -> None:
        if tag in {"script", "style", "noscript", "svg", "iframe"}:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self._out.append(f"\n\n{'#' * int(tag[1])} ")
        elif tag == "p":
            self._out.append("\n\n")
        elif tag == "br":
            self._out.append("\n")
        elif tag == "li":
            self._out.append("\n- ")
        elif tag == "pre":
            self._in_pre = True
            self._out.append("\n\n```\n")
        elif tag == "code" and not self._in_pre:
            self._in_code = True
            self._out.append("`")
        elif tag == "a":
            href = (attrs.get("href") or "").strip()
            if href and not href.startswith(("javascript:", "#")):
                self._link_href = href
                self._link_text = []

    def _on_end(self, tag: str) -> None:
        if tag in {"script", "style", "noscript", "svg", "iframe"}:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6", "p", "div", "section", "article"}:
            self._out.append("\n")
        elif tag == "pre":
            self._in_pre = False
            self._out.append("\n```\n\n")
        elif tag == "code" and self._in_code:
            self._in_code = False
            self._out.append("`")
        elif tag == "a" and self._link_href is not None:
            label = "".join(self._link_text).strip() or self._link_href
            self._out.append(f"[{label}]({self._link_href})")
            self._link_href = None
            self._link_text = []

    def _on_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._link_href is not None:
            self._link_text.append(data)
            return
        if self._in_pre:
            self._out.append(data)
        else:
            collapsed = re.sub(r"[ \t\r\n]+", " ", data)
            if collapsed:
                self._out.append(collapsed)

    def feed(self, html: str) -> str:
        self._parser.feed(html)
        self._parser.close()
        text = "".join(self._out)
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


def html_to_markdown(html: str) -> str:
    """Convert an HTML document into clean Markdown using Python stdlib."""
    return _HTMLToMarkdownParser().feed(html)


def _validate_public_http_url(url: str, *, dns_timeout_s: float = 5.0) -> str:
    import ipaddress
    import socket
    import threading
    from urllib.parse import urlparse

    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"Unsupported or invalid URL: {url!r}")
    if parsed.username or parsed.password:
        raise ValueError(f"Credentials in URL are not allowed: {url!r}")
    host = parsed.hostname
    dns_result: list[Any] = []
    dns_err: list[BaseException] = []

    def _resolve() -> None:
        try:
            dns_result.extend(socket.getaddrinfo(host, None))
        except BaseException as exc:
            dns_err.append(exc)

    eff_dns_timeout = max(0.2, float(dns_timeout_s))
    t = threading.Thread(target=_resolve, daemon=True)
    t.start()
    t.join(timeout=eff_dns_timeout)
    if t.is_alive():
        raise ValueError(f"DNS lookup timed out for URL {url!r} after {eff_dns_timeout:.1f}s")
    if dns_err:
        raise ValueError(f"Failed to resolve host for URL {url!r}: {dns_err[0]}") from dns_err[0]
    infos = dns_result
    if not infos:
        raise ValueError(f"No DNS records resolved for URL {url!r}")
    for info in infos:
        ip_str = info[4][0].split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError as exc:
            raise ValueError(f"Invalid resolved address for URL {url!r}: {ip_str!r}") from exc
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if (
            not ip.is_global
            or ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise ValueError(f"Blocked non-public address for URL {url!r}: {ip_str}")
    return parsed.geturl()


def _make_safe_redirect_handler(max_redirects: int = 5, *, deadline: float | None = None):
    import urllib.request
    from urllib.parse import urljoin

    class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
        def __init__(self) -> None:
            self._hops = 0

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            self._hops += 1
            if self._hops > max_redirects:
                raise ValueError(f"Too many HTTP redirects (> {max_redirects})")
            dns_timeout = 5.0
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("Timed out following HTTP redirects")
                dns_timeout = min(5.0, max(0.2, rem))
            target = urljoin(req.full_url, newurl)
            safe_target = (
                _validate_public_http_url(target, dns_timeout_s=dns_timeout)
                if dns_timeout < 5.0
                else _validate_public_http_url(target)
            )
            return super().redirect_request(req, fp, code, msg, headers, safe_target)

    return _SafeRedirectHandler()


def _set_resp_socket_timeout(resp: Any, timeout_s: float) -> None:
    """Best-effort tighten the underlying HTTPResponse socket timeout to remaining deadline."""
    try:
        fp = getattr(resp, "fp", None)
        raw = getattr(fp, "raw", None)
        sock = getattr(raw, "_sock", None)
        if sock is not None and hasattr(sock, "settimeout"):
            sock.settimeout(max(0.1, float(timeout_s)))
    except Exception:
        pass


def fetch_url_to_markdown(
    url: str,
    *,
    timeout: int = 15,
    max_bytes: int = 5_000_000,
) -> tuple[str, int, str]:
    """Fetch an HTTP(S) URL and convert HTML responses to clean Markdown."""
    import urllib.request

    eff_timeout = max(1.0, float(timeout))
    deadline = time.monotonic() + eff_timeout
    dns_timeout = min(5.0, max(0.2, eff_timeout))
    safe_url = (
        _validate_public_http_url(url, dns_timeout_s=dns_timeout)
        if dns_timeout < 5.0
        else _validate_public_http_url(url)
    )
    req = urllib.request.Request(
        safe_url,
        headers={
            "User-Agent": "FrostByte/1.0 (+https://github.com/AntigravityFrostByte)",
            "Accept": "text/html,application/xhtml+xml,text/markdown,text/plain;q=0.9,*/*;q=0.5",
        },
    )
    open_timeout = deadline - time.monotonic()
    if open_timeout <= 0:
        raise TimeoutError(f"Timed out before connecting to {url!r} after {timeout}s")
    if getattr(urllib.request.urlopen, "__module__", "") == "urllib.request":
        opener = urllib.request.build_opener(_make_safe_redirect_handler(deadline=deadline))
        resp_ctx = opener.open(req, timeout=max(0.2, open_timeout))
    else:
        resp_ctx = urllib.request.urlopen(req, timeout=max(0.2, open_timeout))
    with resp_ctx as resp:
        ctype = str(resp.headers.get("Content-Type") or "text/plain")
        charset = "utf-8"
        if "charset=" in ctype.lower():
            charset = ctype.lower().split("charset=", 1)[1].split(";", 1)[0].strip().strip("\"' ") or "utf-8"
        if hasattr(resp, "read1"):
            buf = bytearray()
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"Timed out reading response body after {timeout}s")
                _set_resp_socket_timeout(resp, rem)
                chunk = resp.read1(min(65536, max_bytes + 1 - len(buf)))
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise ValueError(f"Response exceeds {max_bytes:,} byte limit")
            raw = bytes(buf)
        else:
            raw = resp.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise ValueError(f"Response exceeds {max_bytes:,} byte limit")
    raw_bytes = len(raw)
    try:
        decoded = raw.decode(charset, errors="replace")
    except LookupError:
        decoded = raw.decode("utf-8", errors="replace")
    is_html = "html" in ctype.lower() or decoded.lstrip().lower().startswith(("<!doctype html", "<html"))
    markdown = html_to_markdown(decoded) if is_html else decoded.strip()
    return markdown, raw_bytes, ctype


def fetch_and_index(
    url: str,
    store: ContextStore,
    *,
    label: str = "",
    query: str = "",
    max_search_bytes: int = 4000,
    timeout: int = 15,
) -> dict[str, Any]:
    """Fetch URL -> Markdown -> ContextStore FTS5 index, optionally returning BM25 hits."""
    markdown, raw_bytes, content_type = fetch_url_to_markdown(url, timeout=timeout)
    idx = store.index_text(label or url, markdown, source_type="markdown")
    hits = (
        store.search([query], source_id=idx.source_id, max_bytes=max_search_bytes)
        if query.strip()
        else []
    )
    preview = markdown[:600] + ("..." if len(markdown) > 600 else "")
    return {
        "source_id": idx.source_id,
        "label": idx.label,
        "url": url,
        "content_type": content_type,
        "raw_bytes": raw_bytes,
        "markdown_bytes": len(markdown.encode("utf-8")),
        "chunks": idx.chunks,
        "hits": [{"title": h.title, "snippet": h.snippet, "score": h.score} for h in hits],
        "preview": preview,
    }
