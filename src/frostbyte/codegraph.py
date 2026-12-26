"""Lightweight, SSD-safe standalone codebase memory graph for FrostByte.

Design goals:
- Zero background daemon/watcher storms; incremental on-demand updates via mtime+size/git delta.
- Never stores source code bodies in SQLite (metadata + byte offsets + short signatures only).
- Hard resource caps: max_file_bytes=512KB, max_files=15000, max_symbols_per_file=500, max_db_bytes=50MB.
- Live staleness guard: checks candidate files on disk and reparses modified files in <5ms.
"""

from __future__ import annotations

import ast
from contextlib import contextmanager
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from frostbyte.composite_tools import (
    _IgnoreMatcher,
    is_vendored_asset_file,
    is_vendored_or_backup_dir,
)
from frostbyte.symbol_reader import _python_header_sig, get_or_build_index

DEFAULT_MAX_FILE_BYTES = 512 * 1024
DEFAULT_MAX_FILES = 15_000
DEFAULT_MAX_SYMBOLS_PER_FILE = 500
DEFAULT_MAX_EDGES_PER_FILE = 1500
DEFAULT_MAX_DB_BYTES = 50 * 1024 * 1024

_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "env", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".tox", "node_modules", "dist", "build", "target",
    "out", "bin", "obj", ".next", ".nuxt", ".cache", ".idea", ".vscode", ".vs",
    "coverage", "htmlcov", ".eggs", ".frostbyte", "site-packages", "vendor",
    "third_party", "external", "managed_components",
})

_EXT_TO_LANG: dict[str, str] = {
    ".py": "python", ".pyi": "python",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".hh": "cpp",
    ".cs": "csharp", ".java": "java", ".kt": "kotlin",
    ".ts": "typescript", ".tsx": "typescript", ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript",
    ".go": "go", ".rs": "rust", ".ps1": "powershell", ".psm1": "powershell", ".sh": "shell",
}
_CODE_EXTS = frozenset(_EXT_TO_LANG.keys())

_CALL_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_IDENT_KEYWORDS = frozenset({
    "if", "else", "elif", "for", "while", "switch", "case", "catch", "try", "return",
    "sizeof", "typeof", "nameof", "new", "delete", "throw", "yield", "await", "assert",
    "def", "class", "func", "function", "fn", "struct", "enum", "match", "with", "except",
    "import", "export", "package", "module", "namespace", "using", "require",
    "print", "len", "str", "int", "float", "bool", "list", "dict", "set", "tuple",
    "isinstance", "issubclass", "getattr", "setattr", "hasattr", "range", "enumerate",
    "sorted", "min", "max", "sum", "any", "all", "zip", "map", "filter", "super",
})
_STRING_LITERAL_RE = re.compile(
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)"""
)
_INHERITS_PATTERNS = (
    # JS/TS/Java/Kotlin: class Derived extends Base
    re.compile(r"\bclass\s+([A-Za-z_][A-Za-z0-9_]*)\s+(?:<[^>]*>\s+)?extends\s+([A-Za-z_][A-Za-z0-9_.]*)"),
    # C++ / C#: class Derived : public Base
    re.compile(r"\b(?:class|struct)\s+([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(?:(?:public|protected|private|virtual)\s+)*([A-Za-z_][A-Za-z0-9_:]*)"),
    # Rust: impl Trait for Type
    re.compile(r"\bimpl(?:<[^>]*>)?\s+([A-Za-z_][A-Za-z0-9_:]*)\s+for\s+([A-Za-z_][A-Za-z0-9_]*)"),
)
_IMPORT_PATTERNS = (
    re.compile(r'^\s*#include\s+[<"]([^>"]+)[>"]'),
    re.compile(r'^\s*(?:import|export)\s+.*?from\s+[\'"]([^\'"]+)[\'"]'),
    re.compile(r'^\s*import\s+[\'"]([^\'"]+)[\'"]'),
    re.compile(r'^\s*using\s+([A-Za-z_][A-Za-z0-9_.]*)\s*;'),
    re.compile(r'^\s*use\s+([A-Za-z_][A-Za-z0-9_:]+)\s*;'),
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rel_path TEXT UNIQUE NOT NULL,
    lang TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha1 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'indexed',
    indexed_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS symbols (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    qualname TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    signature TEXT NOT NULL,
    params_json TEXT NOT NULL DEFAULT '',
    start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    start_byte INTEGER NOT NULL,
    end_byte INTEGER NOT NULL,
    is_test INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(file_id);
CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name);
CREATE INDEX IF NOT EXISTS idx_symbols_qualname ON symbols(qualname);

CREATE TABLE IF NOT EXISTS edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    src_file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    src_symbol_id INTEGER REFERENCES symbols(id) ON DELETE CASCADE,
    dst_name TEXT NOT NULL,
    kind TEXT NOT NULL,
    confidence TEXT NOT NULL DEFAULT 'heuristic',
    line INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_edges_src_file ON edges(src_file_id);
CREATE INDEX IF NOT EXISTS idx_edges_src_sym ON edges(src_symbol_id);
CREATE INDEX IF NOT EXISTS idx_edges_dst_kind ON edges(dst_name, kind);

CREATE TABLE IF NOT EXISTS pins (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_path TEXT NOT NULL DEFAULT '',
    target_symbol TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'invariant',
    note TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pins_target ON pins(target_path, target_symbol);

CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts USING fts5(
    qualname,
    name,
    signature,
    rel_path,
    tokenize = "unicode61 tokenchars '_.'"
);
"""


@dataclass(frozen=True)
class IndexStats:
    db_path: Path
    root: Path
    indexed_files: int
    reparsed_files: int
    removed_files: int
    skipped_files: int
    skipped_reasons: dict[str, int]
    total_symbols: int
    total_edges: int
    total_pins: int
    db_bytes: int
    elapsed_ms: float
    coverage_pct: float
    cap_hit: bool = False


def default_codegraph_path(codegraph_dir: Path, root: Path) -> Path:
    resolved = str(root.resolve()).replace("\\", "/").lower()
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", root.resolve().name).strip("-") or "repo"
    return codegraph_dir / f"{slug[:32]}-{digest}.db"


_INITIALIZED_DBS: set[str] = set()


def _norm_rel_path(path_str: str) -> str:
    return re.sub(r"^(?:\./)+", "", path_str.replace("\\", "/").strip())


def _connect(db_path: Path, *, ensure_schema: bool = False) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_key = str(db_path.resolve()).lower()
    is_new = not db_path.exists()
    need_init = ensure_schema or is_new or (db_key not in _INITIALIZED_DBS)
    conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA temp_store = MEMORY")
    if need_init:
        if is_new:
            conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA wal_autocheckpoint = 200")
        conn.executescript(_SCHEMA_SQL)
        _INITIALIZED_DBS.add(db_key)
    return conn


def _delete_file_rows(conn: sqlite3.Connection, file_id: int) -> None:
    """Delete FTS5 rows by primary-key rowid (O(log S)) before cascading file delete."""
    conn.execute(
        "DELETE FROM symbols_fts WHERE rowid IN (SELECT id FROM symbols WHERE file_id = ?)",
        (file_id,),
    )
    conn.execute("DELETE FROM files WHERE id = ?", (file_id,))


def _is_test_rel_path(rel_path: str) -> bool:
    low = rel_path.replace("\\", "/").lower()
    parts = low.split("/")
    fname = parts[-1] if parts else low
    if any(p in {"test", "tests", "__tests__", "spec", "specs"} for p in parts[:-1]):
        return True
    return (
        fname.startswith("test_")
        or fname.endswith((
            "_test.py", "_spec.py", "_test.go", "_test.rs",
            ".test.ts", ".test.tsx", ".test.js", ".test.jsx",
            ".spec.ts", ".spec.tsx", ".spec.js", ".spec.jsx",
            "_test.cpp", "_test.cc", "_test.c", "_tests.cpp", "_tests.cc", "_tests.c",
            "tests.cs", "test.cs",
        ))
    )


def _is_probably_binary(raw: bytes) -> bool:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return False
    sample = raw[:2048]
    if b"\x00" in sample:
        return True
    return False


def _decode_source_bytes(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            return raw.decode("utf-16", errors="replace")
    return raw.decode("utf-8", errors="replace")


def _is_minified_text(text: str) -> bool:
    lines = text.splitlines()
    if not lines:
        return False
    first_lines = lines[:10]
    avg_len = sum(len(ln) for ln in first_lines) / max(1, len(first_lines))
    return len(lines) <= 5 and avg_len > 600


def _build_ignore_matcher(root: Path) -> _IgnoreMatcher:
    matcher = _IgnoreMatcher(root)
    for fname in (".gitignore", ".fbignore", ".cbmignore"):
        p = root / fname
        if p.is_file():
            try:
                matcher.load_dir(root)
                break
            except Exception:
                pass
    # Also load .fbignore explicitly if present
    fbignore = root / ".fbignore"
    if fbignore.is_file():
        try:
            for raw_line in fbignore.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                matcher._extra_fb_rules = getattr(matcher, "_extra_fb_rules", [])
                matcher._extra_fb_rules.append(line.rstrip("/"))
        except OSError:
            pass
    return matcher


def _is_extra_ignored(matcher: _IgnoreMatcher, rel_posix: str) -> bool:
    rules = getattr(matcher, "_extra_fb_rules", None)
    if not rules:
        return False
    parts = rel_posix.split("/")
    for rule in rules:
        if rel_posix == rule or rel_posix.startswith(rule + "/") or rule in parts:
            return True
    return False


def _iter_candidate_files(
    root: Path,
    *,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_files: int = DEFAULT_MAX_FILES,
) -> tuple[list[tuple[str, Path, os.stat_result]], dict[str, int], bool]:
    matcher = _build_ignore_matcher(root)
    candidates: list[tuple[str, Path, os.stat_result]] = []
    skipped: dict[str, int] = {}
    cap_hit = False

    def _skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    for dirpath, dirnames, filenames in os.walk(root):
        cur_dir = Path(dirpath)
        try:
            rel_dir = cur_dir.relative_to(root).as_posix()
        except ValueError:
            rel_dir = ""
        if rel_dir and rel_dir != ".":
            try:
                matcher.load_dir(cur_dir)
            except Exception:
                pass

        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            low_d = d.lower()
            if low_d in _SKIP_DIRS or d.endswith(".egg-info") or is_vendored_or_backup_dir(d):
                continue
            rel_sub = f"{rel_dir}/{d}" if rel_dir and rel_dir != "." else d
            if matcher.is_ignored(cur_dir / d, is_dir=True) or _is_extra_ignored(matcher, rel_sub):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fn in sorted(filenames):
            fpath = cur_dir / fn
            ext = fpath.suffix.lower()
            if ext not in _CODE_EXTS:
                continue
            rel_p = f"{rel_dir}/{fn}" if rel_dir and rel_dir != "." else fn
            if is_vendored_asset_file(rel_p) or matcher.is_ignored(fpath, is_dir=False) or _is_extra_ignored(matcher, rel_p):
                _skip("ignored")
                continue
            try:
                st = fpath.stat()
            except OSError:
                _skip("stat_err")
                continue
            if st.st_size > max_file_bytes:
                _skip("oversize")
                continue
            if len(candidates) >= max_files:
                cap_hit = True
                _skip("max_files_cap")
                continue
            candidates.append((rel_p, fpath, st))
    return candidates, skipped, cap_hit


def _line_byte_spans(raw: bytes) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    pos = 0
    for line in raw.splitlines(keepends=True):
        spans.append((pos, pos + len(line)))
        pos += len(line)
    return spans


def _byte_range(spans: list[tuple[int, int]], start_line: int, end_line: int) -> tuple[int, int]:
    if not spans:
        return 0, 0
    s_idx = max(0, min(len(spans) - 1, start_line - 1))
    e_idx = max(s_idx, min(len(spans) - 1, end_line - 1))
    return spans[s_idx][0], spans[e_idx][1]


def _extract_python_file(
    rel_path: str,
    text: str,
    raw: bytes,
    *,
    max_symbols: int = DEFAULT_MAX_SYMBOLS_PER_FILE,
    max_edges: int = DEFAULT_MAX_EDGES_PER_FILE,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    spans = _line_byte_spans(raw)
    lines = text.splitlines()
    is_test_file = _is_test_rel_path(rel_path)
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return [], []

    symbols: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []

    def _format_params(args_node: ast.arguments) -> str:
        posonly = [a.arg for a in getattr(args_node, "posonlyargs", [])][:30]
        args = [a.arg for a in args_node.args][:30]
        kwonly = [a.arg for a in args_node.kwonlyargs][:30]
        vararg = args_node.vararg.arg if args_node.vararg else None
        kwarg = args_node.kwarg.arg if args_node.kwarg else None
        total_pos = len(posonly) + len(args)
        num_defaults = len(getattr(args_node, "defaults", []) or [])
        req_pos = max(0, total_pos - num_defaults)
        kw_defaults = getattr(args_node, "kw_defaults", []) or []
        req_kwonly = [
            a.arg for a, d in zip(args_node.kwonlyargs, kw_defaults) if d is None
        ][:30]
        return json.dumps(
            {
                "posonly": posonly,
                "args": args,
                "kwonly": kwonly,
                "vararg": vararg,
                "kwarg": kwarg,
                "req_pos": req_pos,
                "req_kwonly": req_kwonly,
            },
            separators=(",", ":"),
        )

    def _call_name(node: ast.AST) -> str | None:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return node.attr
        if isinstance(node, ast.Subscript):
            return _call_name(node.value)
        return None

    def _add_edges_for_body(body_nodes: list[ast.AST], src_qualname: str | None) -> None:
        for stmt in body_nodes:
            for sub in ast.walk(stmt):
                if len(edges) >= max_edges:
                    return
                if isinstance(sub, ast.Call):
                    cname = _call_name(sub.func)
                    if cname and cname not in _IDENT_KEYWORDS:
                        kind = "TESTS" if (is_test_file and src_qualname and src_qualname.split(".")[-1].startswith("test_")) else "CALLS"
                        edges.append({
                            "src_qualname": src_qualname,
                            "dst_name": cname,
                            "kind": kind,
                            "confidence": "exact",
                            "line": int(getattr(sub, "lineno", 0) or 0),
                        })
                elif isinstance(sub, ast.Import):
                    for alias in sub.names:
                        edges.append({
                            "src_qualname": src_qualname,
                            "dst_name": alias.name,
                            "kind": "IMPORTS",
                            "confidence": "exact",
                            "line": int(getattr(sub, "lineno", 0) or 0),
                        })
                elif isinstance(sub, ast.ImportFrom):
                    mod = sub.module or ""
                    for alias in sub.names:
                        target = f"{mod}.{alias.name}" if mod else alias.name
                        edges.append({
                            "src_qualname": src_qualname,
                            "dst_name": target,
                            "kind": "IMPORTS",
                            "confidence": "exact",
                            "line": int(getattr(sub, "lineno", 0) or 0),
                        })

    def _visit(body: list[ast.stmt], parents: tuple[str, ...]) -> None:
        for node in body:
            if len(symbols) >= max_symbols:
                return
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                kind = "class" if isinstance(node, ast.ClassDef) else ("method" if parents else "def")
                qual = ".".join((*parents, node.name))
                s_ln = int(node.lineno)
                e_ln = int(getattr(node, "end_lineno", s_ln) or s_ln)
                sb, eb = _byte_range(spans, s_ln, e_ln)
                hdr = _python_header_sig(lines, node)[:220] if 1 <= s_ln <= len(lines) else f"{kind} {node.name}"
                params = _format_params(node.args) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else ""
                is_t = 1 if (is_test_file or node.name.startswith("test_")) else 0
                symbols.append({
                    "qualname": qual,
                    "name": node.name,
                    "kind": kind,
                    "signature": hdr,
                    "params_json": params,
                    "start_line": s_ln,
                    "end_line": e_ln,
                    "start_byte": sb,
                    "end_byte": eb,
                    "is_test": is_t,
                })
                if isinstance(node, ast.ClassDef):
                    for base in node.bases:
                        bname = _call_name(base)
                        if bname and len(edges) < max_edges:
                            edges.append({
                                "src_qualname": qual,
                                "dst_name": bname,
                                "kind": "INHERITS",
                                "confidence": "exact",
                                "line": s_ln,
                            })
                    _visit(node.body, (*parents, node.name))
                else:
                    _add_edges_for_body(node.body, qual)
                    _visit(node.body, (*parents, node.name))
            elif not parents:
                _add_edges_for_body([node], None)

    _visit(tree.body, ())
    return symbols, edges


def _extract_generic_file(
    rel_path: str,
    fpath: Path,
    text: str,
    *,
    index_dir: Path | None = None,
    max_symbols: int = DEFAULT_MAX_SYMBOLS_PER_FILE,
    max_edges: int = DEFAULT_MAX_EDGES_PER_FILE,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    is_test_file = _is_test_rel_path(rel_path)
    symbols: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []

    try:
        idx = get_or_build_index(fpath, index_dir=index_dir)
    except Exception:
        idx = None

    lines = text.splitlines()
    if idx is not None:
        for sym in idx.symbols[:max_symbols]:
            if sym.kind == "namespace":
                continue
            leaf = sym.qualname.split(".")[-1].split("::")[-1]
            # Detect Rust #[test] / #[tokio::test] attribute on preceding lines
            has_test_attr = False
            if sym.start_line > 1:
                for back in range(sym.start_line - 2, max(-1, sym.start_line - 5), -1):
                    prev_ln = lines[back].strip()
                    if not prev_ln:
                        continue
                    if prev_ln.startswith("#[") and "test" in prev_ln.lower():
                        has_test_attr = True
                        break
                    if not prev_ln.startswith("#["):
                        break
            is_t = 1 if (is_test_file or has_test_attr or leaf.lower().startswith("test")) else 0
            symbols.append({
                "qualname": sym.qualname,
                "name": leaf,
                "kind": sym.kind,
                "signature": sym.sig[:220],
                "params_json": "",
                "start_line": sym.start_line,
                "end_line": sym.end_line,
                "start_byte": sym.start_byte,
                "end_byte": sym.end_byte,
                "is_test": is_t,
            })

    decl_lines = {int(s["start_line"]) for s in symbols}
    # Map line -> enclosing symbol qualname (innermost)
    sym_ranges = sorted(
        [(s["start_line"], s["end_line"], s["qualname"], s["is_test"]) for s in symbols],
        key=lambda item: (item[1] - item[0]),
    )

    def _enclosing(line_no: int) -> tuple[str | None, bool]:
        for s_ln, e_ln, qn, is_t in sym_ranges:
            if s_ln <= line_no <= e_ln:
                return qn, bool(is_t)
        return None, is_test_file

    for lineno, line in enumerate(lines, start=1):
        if len(edges) >= max_edges:
            break
        stripped = line.strip()
        if not stripped or stripped.startswith(("//", "#", "/*", "*")):
            if stripped.startswith("#include"):
                m = _IMPORT_PATTERNS[0].match(line)
                if m:
                    edges.append({
                        "src_qualname": None,
                        "dst_name": m.group(1),
                        "kind": "IMPORTS",
                        "confidence": "exact",
                        "line": lineno,
                    })
            continue
        for pat in _IMPORT_PATTERNS[1:]:
            m = pat.match(line)
            if m:
                edges.append({
                    "src_qualname": None,
                    "dst_name": m.group(1),
                    "kind": "IMPORTS",
                    "confidence": "exact",
                    "line": lineno,
                })
                break

        # Extract INHERITS edges for JS/TS/C++/C#/Rust
        for idx_p, ipat in enumerate(_INHERITS_PATTERNS):
            mi = ipat.search(line)
            if mi:
                if idx_p == 2:
                    # Rust: impl Trait for Type -> Type INHERITS Trait
                    src_cls, base_cls = mi.group(2), mi.group(1).split("::")[-1]
                else:
                    src_cls, base_cls = mi.group(1), mi.group(2).split(".")[-1].split("::")[-1]
                if base_cls and base_cls not in _IDENT_KEYWORDS and len(edges) < max_edges:
                    edges.append({
                        "src_qualname": src_cls,
                        "dst_name": base_cls,
                        "kind": "INHERITS",
                        "confidence": "heuristic",
                        "line": lineno,
                    })
                break

        src_q, in_test = _enclosing(lineno)
        # Strip string literals and inline // comments before scanning calls
        code_part = _STRING_LITERAL_RE.sub('""', line)
        if "//" in code_part:
            code_part = code_part.split("//", 1)[0]
        src_leaf = src_q.split(".")[-1].split("::")[-1] if src_q else ""
        for m in _CALL_RE.finditer(code_part):
            if len(edges) >= max_edges:
                break
            cname = m.group(1)
            if cname in _IDENT_KEYWORDS or (src_leaf and cname == src_leaf):
                continue
            if lineno in decl_lines and m.start() < (code_part.find("{") if "{" in code_part else len(code_part)):
                continue
            edges.append({
                "src_qualname": src_q,
                "dst_name": cname,
                "kind": "TESTS" if in_test else "CALLS",
                "confidence": "heuristic",
                "line": lineno,
            })

    return symbols, edges


def _upsert_file(
    conn: sqlite3.Connection,
    rel_path: str,
    fpath: Path,
    st: os.stat_result,
    *,
    index_dir: Path | None = None,
) -> tuple[bool, str]:
    """Parse and upsert a single file. Returns (indexed_ok, status)."""
    try:
        raw = fpath.read_bytes()
    except OSError:
        return False, "read_err"
    if _is_probably_binary(raw):
        return False, "binary"
    text = _decode_source_bytes(raw)
    if _is_minified_text(text):
        return False, "minified"

    sha1 = hashlib.sha1(raw).hexdigest()
    ext = fpath.suffix.lower()
    lang = _EXT_TO_LANG.get(ext, ext.lstrip(".") or "text")

    if ext in {".py", ".pyi"}:
        symbols, edges = _extract_python_file(rel_path, text, raw)
    else:
        symbols, edges = _extract_generic_file(rel_path, fpath, text, index_dir=index_dir)

    # Remove old FTS + file rows by primary-key rowid (O(log S))
    existing = conn.execute("SELECT id FROM files WHERE rel_path = ?", (rel_path,)).fetchone()
    if existing:
        _delete_file_rows(conn, int(existing["id"]))

    cur = conn.execute(
        "INSERT INTO files (rel_path, lang, mtime_ns, size_bytes, sha1, status, indexed_at) VALUES (?, ?, ?, ?, ?, 'indexed', ?)",
        (rel_path, lang, int(st.st_mtime_ns), int(st.st_size), sha1, time.time()),
    )
    file_id = int(cur.lastrowid)

    qual_to_id: dict[str, int] = {}
    for s in symbols:
        scur = conn.execute(
            """INSERT INTO symbols
            (file_id, qualname, name, kind, signature, params_json, start_line, end_line, start_byte, end_byte, is_test)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                file_id, s["qualname"], s["name"], s["kind"], s["signature"],
                s["params_json"], s["start_line"], s["end_line"],
                s["start_byte"], s["end_byte"], s["is_test"],
            ),
        )
        sid = int(scur.lastrowid)
        qual_to_id[s["qualname"]] = sid
        conn.execute(
            "INSERT INTO symbols_fts (rowid, qualname, name, signature, rel_path) VALUES (?, ?, ?, ?, ?)",
            (sid, s["qualname"], s["name"], s["signature"], rel_path),
        )

    # Deduplicate edges per (src_symbol_id, dst_name, kind, line)
    seen_edges: set[tuple[int | None, str, str, int]] = set()
    edge_rows: list[tuple[int, int | None, str, str, str, int]] = []
    for e in edges:
        src_sid = qual_to_id.get(e["src_qualname"]) if e["src_qualname"] else None
        key = (src_sid, e["dst_name"], e["kind"], int(e["line"]))
        if key in seen_edges:
            continue
        seen_edges.add(key)
        edge_rows.append((file_id, src_sid, e["dst_name"], e["kind"], e["confidence"], int(e["line"])))
    if edge_rows:
        conn.executemany(
            "INSERT INTO edges (src_file_id, src_symbol_id, dst_name, kind, confidence, line) VALUES (?, ?, ?, ?, ?, ?)",
            edge_rows,
        )
    return True, "indexed"


class CodeGraph:
    """Standalone lightweight codebase memory engine."""

    def __init__(
        self,
        root: Path,
        *,
        db_path: Path,
        index_dir: Path | None = None,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
        max_files: int = DEFAULT_MAX_FILES,
        max_db_bytes: int = DEFAULT_MAX_DB_BYTES,
    ) -> None:
        self.root = root.resolve()
        self.db_path = db_path
        self.index_dir = index_dir
        self.max_file_bytes = max_file_bytes
        self.max_files = max_files
        self.max_db_bytes = max_db_bytes

    @contextmanager
    def _open(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = _connect(self.db_path, ensure_schema=write)
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write and conn.in_transaction:
                conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _current_git_head(self) -> str | None:
        try:
            proc = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(self.root),
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
        except Exception:
            return None
        if proc.returncode != 0:
            return None
        return proc.stdout.strip() or None

    def refresh(self, *, force: bool = False) -> IndexStats:
        """Incrementally index only added/modified/deleted files."""
        t0 = time.perf_counter()
        candidates, skipped, cap_hit = _iter_candidate_files(
            self.root,
            max_file_bytes=self.max_file_bytes,
            max_files=self.max_files,
        )
        cand_map = {rel: (fpath, st) for rel, fpath, st in candidates}
        reparsed = 0
        removed = 0
        git_head = self._current_git_head()

        with self._open(write=True) as conn:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('root', ?)", (str(self.root),))
            existing_rows = conn.execute("SELECT id, rel_path, mtime_ns, size_bytes FROM files").fetchall()
            existing = {str(r["rel_path"]): (int(r["id"]), int(r["mtime_ns"]), int(r["size_bytes"])) for r in existing_rows}

            # Remove deleted or newly ignored files
            for rel, (fid, _, _) in existing.items():
                if rel not in cand_map:
                    _delete_file_rows(conn, fid)
                    removed += 1

            # Upsert changed/new files
            for idx_i, (rel, (fpath, st)) in enumerate(cand_map.items()):
                prev = existing.get(rel)
                if not force and prev is not None and prev[1] == int(st.st_mtime_ns) and prev[2] == int(st.st_size):
                    continue
                ok, reason = _upsert_file(conn, rel, fpath, st, index_dir=self.index_dir)
                if ok:
                    reparsed += 1
                else:
                    skipped[reason] = skipped.get(reason, 0) + 1
                if (idx_i + 1) % 200 == 0:
                    conn.execute("COMMIT")
                    if self.db_path.exists() and self.db_path.stat().st_size >= self.max_db_bytes:
                        cap_hit = True
                        skipped["db_size_cap"] = skipped.get("db_size_cap", 0) + max(0, len(cand_map) - idx_i - 1)
                        conn.execute("BEGIN IMMEDIATE")
                        break
                    conn.execute("BEGIN IMMEDIATE")

            # Save metadata (skipped, git_head, last_refresh_at)
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('skipped_total', ?)",
                (str(sum(skipped.values())),),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('skipped_detail', ?)",
                (",".join(f"{k}={v}" for k, v in sorted(skipped.items())),),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('cap_hit', ?)",
                ("1" if cap_hit else "0",),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_refresh_at', ?)",
                (f"{time.time():.3f}",),
            )
            if git_head is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('git_head', ?)",
                    (git_head,),
                )
            if force or removed > 0 or reparsed >= 50:
                try:
                    conn.execute("INSERT INTO symbols_fts(symbols_fts) VALUES('optimize')")
                except sqlite3.OperationalError:
                    pass
            conn.execute("COMMIT")

            # Reclaim dead pages & truncate WAL after heavy rebuilds/deletes
            try:
                pc = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
                fc = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
                if force or (pc > 0 and fc > max(50, int(pc * 0.15))):
                    conn.execute("PRAGMA incremental_vacuum(400)")
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError:
                pass

            total_files = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
            total_syms = int(conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0])
            total_edges = int(conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0])
            total_pins = int(conn.execute("SELECT COUNT(*) FROM pins").fetchone()[0])

        db_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
        # Coverage counts non-ignored code files
        non_ignored_skipped = sum(v for k, v in skipped.items() if k != "ignored")
        denom = total_files + non_ignored_skipped
        cov = 100.0 if denom == 0 else round((total_files / denom) * 100.0, 2)
        return IndexStats(
            db_path=self.db_path,
            root=self.root,
            indexed_files=total_files,
            reparsed_files=reparsed,
            removed_files=removed,
            skipped_files=non_ignored_skipped,
            skipped_reasons=skipped,
            total_symbols=total_syms,
            total_edges=total_edges,
            total_pins=total_pins,
            db_bytes=db_bytes,
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 1),
            coverage_pct=cov,
            cap_hit=cap_hit,
        )

    def ensure_indexed(self) -> tuple[bool, IndexStats | None]:
        """Ensure DB exists and has at least one index pass; refresh git-dirty / branch-switch / non-git changes."""
        if not self.db_path.exists():
            return True, self.refresh()
        with self._open() as conn:
            cnt = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
            last_ref_row = conn.execute("SELECT value FROM meta WHERE key = 'last_refresh_at'").fetchone()
            last_ref = float(last_ref_row["value"]) if last_ref_row else 0.0
        if cnt == 0:
            return True, self.refresh()
        git_res = self.refresh_git_dirty()
        if git_res == -1:
            # Non-git repo: run fast incremental stat-based refresh (mtime+size delta)
            if (time.time() - last_ref) >= 1.0 or last_ref == 0.0:
                return False, self.refresh(force=False)
        return False, None

    def refresh_git_dirty(self) -> int:
        """Fast-path: reparse git-modified/untracked/renamed files & detect HEAD switches (<10ms).

        Returns >=0 reparsed count inside a git repo, or -1 if not a git repository.
        """
        try:
            proc = subprocess.run(
                ["git", "status", "--porcelain", "-uall"],
                cwd=str(self.root),
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
        except Exception:
            return -1
        if proc.returncode != 0:
            return -1

        dirty_rels: list[str] = []
        for line in proc.stdout.splitlines():
            if len(line) < 4:
                continue
            raw_path = line[3:].strip()
            if " -> " in raw_path:
                old_p, new_p = raw_path.split(" -> ", 1)
                for part in (old_p.strip().strip('"'), new_p.strip().strip('"')):
                    norm = part.replace("\\", "/")
                    if Path(norm).suffix.lower() in _CODE_EXTS:
                        dirty_rels.append(norm)
            else:
                rel = raw_path.strip('"').replace("\\", "/")
                if Path(rel).suffix.lower() in _CODE_EXTS:
                    dirty_rels.append(rel)

        # Detect git HEAD change (branch checkout / pull / commit)
        cur_head = self._current_git_head()
        if cur_head:
            stored_head = ""
            with self._open() as conn:
                hrow = conn.execute("SELECT value FROM meta WHERE key = 'git_head'").fetchone()
                stored_head = str(hrow["value"]) if hrow else ""
            if stored_head and stored_head != cur_head:
                try:
                    diff_p = subprocess.run(
                        ["git", "diff", "--name-only", stored_head, cur_head],
                        cwd=str(self.root),
                        capture_output=True,
                        text=True,
                        timeout=2.0,
                        check=False,
                    )
                    if diff_p.returncode == 0:
                        for dline in diff_p.stdout.splitlines():
                            rel = dline.strip().strip('"').replace("\\", "/")
                            if rel and Path(rel).suffix.lower() in _CODE_EXTS:
                                dirty_rels.append(rel)
                except Exception:
                    pass
                with self._open(write=True) as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES ('git_head', ?)",
                        (cur_head,),
                    )
            elif not stored_head:
                with self._open(write=True) as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES ('git_head', ?)",
                        (cur_head,),
                    )

        if not dirty_rels:
            return 0
        return self.check_and_reparse_files(dirty_rels)

    def check_and_reparse_files(self, rel_paths: list[str]) -> int:
        """Live staleness guard: verify mtime+size on disk and reparse stale files immediately."""
        if not rel_paths:
            return 0
        unique_rels = list(dict.fromkeys(_norm_rel_path(p) for p in rel_paths if p))
        if not unique_rels:
            return 0
        # Fast read-only pre-check to avoid taking a write lock when nothing changed
        stale: list[tuple[str, Path, os.stat_result | None, int | None]] = []
        with self._open(write=False) as conn:
            for rel in unique_rels:
                fpath = self.root / rel
                row = conn.execute("SELECT id, mtime_ns, size_bytes FROM files WHERE rel_path = ?", (rel,)).fetchone()
                if not fpath.is_file():
                    if row is not None:
                        stale.append((rel, fpath, None, int(row["id"])))
                    continue
                try:
                    st = fpath.stat()
                except OSError:
                    continue
                if st.st_size > self.max_file_bytes:
                    continue
                if row is not None and int(row["mtime_ns"]) == int(st.st_mtime_ns) and int(row["size_bytes"]) == int(st.st_size):
                    continue
                stale.append((rel, fpath, st, int(row["id"]) if row is not None else None))

        if not stale:
            return 0

        reparsed = 0
        with self._open(write=True) as conn:
            for rel, fpath, st, old_fid in stale:
                if st is None:
                    if old_fid is not None:
                        _delete_file_rows(conn, old_fid)
                        reparsed += 1
                    continue
                ok, _ = _upsert_file(conn, rel, fpath, st, index_dir=self.index_dir)
                if ok:
                    reparsed += 1
        return reparsed

    def status(self) -> dict[str, Any]:
        """Return compact index health, coverage %, DB size, and skipped summary."""
        if not self.db_path.exists():
            return {
                "indexed": False,
                "db_path": str(self.db_path),
                "root": str(self.root),
                "db_bytes": 0,
            }
        with self._open() as conn:
            files = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
            syms = int(conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0])
            edges = int(conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0])
            pins = int(conn.execute("SELECT COUNT(*) FROM pins").fetchone()[0])
            last_ts_row = conn.execute("SELECT MAX(indexed_at) FROM files").fetchone()
            last_indexed_at = float(last_ts_row[0]) if (last_ts_row and last_ts_row[0] is not None) else 0.0
            meta = {str(r["key"]): str(r["value"]) for r in conn.execute("SELECT key, value FROM meta").fetchall()}
        db_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
        skipped_detail = meta.get("skipped_detail", "")
        non_ignored = 0
        if skipped_detail:
            for part in skipped_detail.split(","):
                if "=" in part:
                    k, v = part.split("=", 1)
                    if k != "ignored":
                        try:
                            non_ignored += int(v)
                        except ValueError:
                            pass
        denom = files + non_ignored
        cov = 100.0 if denom == 0 else round((files / denom) * 100.0, 2)
        return {
            "indexed": files > 0,
            "db_path": str(self.db_path),
            "root": str(self.root),
            "files": files,
            "symbols": syms,
            "edges": edges,
            "pins": pins,
            "db_bytes": db_bytes,
            "db_mb": round(db_bytes / (1024 * 1024), 2),
            "coverage_pct": cov,
            "skipped_non_ignored": non_ignored,
            "skipped_detail": skipped_detail,
            "cap_hit": meta.get("cap_hit") == "1",
            "last_indexed_at": last_indexed_at,
        }

    def search_symbols(
        self,
        query: str,
        *,
        kind: str | None = None,
        path_prefix: str | None = None,
        limit: int = 15,
        _reparse_checked: bool = False,
    ) -> list[dict[str, Any]]:
        """Fast FTS5 + exact fallback symbol search with live staleness check."""
        if not _reparse_checked:
            self.ensure_indexed()
        q = query.strip()
        if not q:
            return []
        tokens = [re.sub(r"[^A-Za-z0-9_.]", "", t) for t in re.split(r"\s+", q) if t.strip()]
        tokens = [t for t in tokens if t]
        if not tokens:
            return []

        fts_query = " ".join(f'"{t}"*' for t in tokens[:6])
        rows: list[sqlite3.Row] = []
        with self._open() as conn:
            # 1) Exact name / qualname boost first
            exact_sql = """
                SELECT s.id, s.qualname, s.name, s.kind, s.signature, s.params_json,
                       s.start_line, s.end_line, s.is_test, f.rel_path, f.lang
                FROM symbols s
                JOIN files f ON f.id = s.file_id
                WHERE (s.qualname = ? OR s.name = ?)
            """
            params: list[Any] = [q, q]
            if kind:
                exact_sql += " AND s.kind = ?"
                params.append(kind)
            if path_prefix:
                exact_sql += " AND f.rel_path LIKE ?"
                params.append(path_prefix.replace("\\", "/") + "%")
            exact_sql += " LIMIT ?"
            params.append(limit)
            rows.extend(conn.execute(exact_sql, params).fetchall())

            seen_ids = {int(r["id"]) for r in rows}
            if len(rows) < limit:
                fts_sql = """
                    SELECT s.id, s.qualname, s.name, s.kind, s.signature, s.params_json,
                           s.start_line, s.end_line, s.is_test, f.rel_path, f.lang
                    FROM symbols_fts ft
                    JOIN symbols s ON s.id = ft.rowid
                    JOIN files f ON f.id = s.file_id
                    WHERE symbols_fts MATCH ?
                """
                fparams: list[Any] = [fts_query]
                if kind:
                    fts_sql += " AND s.kind = ?"
                    fparams.append(kind)
                if path_prefix:
                    fts_sql += " AND f.rel_path LIKE ?"
                    fparams.append(path_prefix.replace("\\", "/") + "%")
                fts_sql += " ORDER BY bm25(symbols_fts) LIMIT ?"
                fparams.append(limit * 2)
                try:
                    for r in conn.execute(fts_sql, fparams).fetchall():
                        if int(r["id"]) not in seen_ids:
                            seen_ids.add(int(r["id"]))
                            rows.append(r)
                            if len(rows) >= limit:
                                break
                except sqlite3.OperationalError:
                    pass

        # Live staleness check on candidate files (bounded to 1 retry)
        cand_files = [str(r["rel_path"]) for r in rows]
        if not _reparse_checked and cand_files and self.check_and_reparse_files(cand_files) > 0:
            return self.search_symbols(
                query, kind=kind, path_prefix=path_prefix, limit=limit, _reparse_checked=True
            )

        return [dict(r) for r in rows[:limit]]

    def get_pins(
        self,
        *,
        rel_path: str | None = None,
        symbol: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        """Return matching symbol/file invariants (living ADR pins)."""
        if conn is None and not self.db_path.exists():
            return []
        norm_path = _norm_rel_path(rel_path) if rel_path else ""
        sym = (symbol or "").strip()
        sym_candidates: list[str] = []
        if sym:
            seen_c: set[str] = set()
            parts_s = [p for p in sym.split(".") if p]
            # Include full qualname, all parent prefixes (e.g. CodeGraph for CodeGraph.method), and leaf
            for i in range(len(parts_s), 0, -1):
                cand = ".".join(parts_s[:i])
                if cand not in seen_c:
                    seen_c.add(cand)
                    sym_candidates.append(cand)
            leaf = parts_s[-1] if parts_s else sym
            if leaf not in seen_c:
                seen_c.add(leaf)
                sym_candidates.append(leaf)

        def _query(c: sqlite3.Connection) -> list[dict[str, Any]]:
            if not norm_path and not sym_candidates:
                rows = c.execute("SELECT * FROM pins ORDER BY id DESC LIMIT 50").fetchall()
                return [dict(r) for r in rows]
            clauses: list[str] = []
            params: list[Any] = []
            if norm_path:
                if not sym_candidates:
                    clauses.append("(target_path = ?)")
                    params.append(norm_path)
                else:
                    ph = ",".join("?" for _ in sym_candidates)
                    clauses.append(f"(target_path = ? AND (target_symbol = '' OR target_symbol IN ({ph})))")
                    params.append(norm_path)
                    params.extend(sym_candidates)
            if sym_candidates:
                ph = ",".join("?" for _ in sym_candidates)
                clauses.append(f"(target_path = '' AND target_symbol IN ({ph}))")
                params.extend(sym_candidates)
            sql = f"SELECT * FROM pins WHERE {' OR '.join(clauses)} ORDER BY id DESC LIMIT 20"
            return [dict(r) for r in c.execute(sql, params).fetchall()]

        if conn is not None:
            return _query(conn)
        with self._open() as c:
            return _query(c)

    def add_pin(self, *, note: str, target_path: str = "", target_symbol: str = "", kind: str = "invariant") -> int:
        norm_path = _norm_rel_path(target_path) if target_path else ""
        with self._open(write=True) as conn:
            cur = conn.execute(
                "INSERT INTO pins (target_path, target_symbol, kind, note, created_at) VALUES (?, ?, ?, ?, ?)",
                (norm_path, target_symbol.strip(), kind.strip() or "invariant", note.strip(), time.time()),
            )
            return int(cur.lastrowid)

    def remove_pin(self, pin_id: int) -> bool:
        with self._open(write=True) as conn:
            cur = conn.execute("DELETE FROM pins WHERE id = ?", (int(pin_id),))
            return cur.rowcount > 0

    def export_pins(self, dest: Path) -> int:
        """Export all pins to a team-committable JSON file (e.g. .frostbyte/pins.json)."""
        pins = self.get_pins()
        payload = {
            "version": 1,
            "pins": [
                {
                    "target_path": p["target_path"],
                    "target_symbol": p["target_symbol"],
                    "kind": p["kind"],
                    "note": p["note"],
                }
                for p in reversed(pins)
            ],
        }
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return len(payload["pins"])

    def import_pins(self, src: Path) -> tuple[int, int]:
        """Import pins from JSON without duplicating existing (path, symbol, kind, note) entries."""
        raw = json.loads(src.read_text(encoding="utf-8"))
        items = raw.get("pins", raw) if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            raise ValueError("Invalid pins JSON format")
        added = 0
        skipped = 0
        with self._open(write=True) as conn:
            existing = {
                (str(r["target_path"]), str(r["target_symbol"]), str(r["kind"]), str(r["note"]))
                for r in conn.execute("SELECT target_path, target_symbol, kind, note FROM pins").fetchall()
            }
            for item in items:
                if not isinstance(item, dict):
                    continue
                note = str(item.get("note") or "").strip()
                tpath = _norm_rel_path(str(item.get("target_path") or ""))
                tsym = str(item.get("target_symbol") or "").strip()
                kind = str(item.get("kind") or "invariant").strip() or "invariant"
                if not note or (not tpath and not tsym):
                    skipped += 1
                    continue
                key = (tpath, tsym, kind, note)
                if key in existing:
                    skipped += 1
                    continue
                conn.execute(
                    "INSERT INTO pins (target_path, target_symbol, kind, note, created_at) VALUES (?, ?, ?, ?, ?)",
                    (tpath, tsym, kind, note, time.time()),
                )
                existing.add(key)
                added += 1
        return added, skipped
