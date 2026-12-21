"""Incremental AST/structural symbol indexer with O(1) byte-offset retrieval."""

from __future__ import annotations

import ast
import hashlib
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

_CODE_EXT_LANG = {
    ".py": "python",
    ".pyi": "python",
    ".pyw": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".cc": "cpp",
    ".cs": "csharp",
    ".ps1": "powershell",
    ".sh": "shell",
    ".bash": "shell",
    ".md": "markdown",
}

_BRACE_DECL_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:pub(?:\([^)]*\))?\s+)?"
    r"(?:async\s+|static\s+|abstract\s+|final\s+|inline\s+|unsafe\s+)?"
    r"(class|interface|type|struct|enum|trait|impl|function|func|fn|def)\s+"
    r"([A-Za-z_][A-Za-z0-9_:<>\.\*]*)"
)
_TS_ARROW_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:async\s+)?\([^)]*\)\s*(?::\s*[^=]+)?=>"
)
_SH_FUNC_RE = re.compile(r"^\s*(?:function\s+)?([A-Za-z_][A-Za-z0-9_-]*)\s*\(\s*\)\s*\{")
_MD_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")


@dataclass(frozen=True)
class SymbolEntry:
    """Indexed code symbol with exact line range and UTF-8 byte offsets."""

    name: str
    qualname: str
    kind: str
    start_line: int
    end_line: int
    start_byte: int
    end_byte: int
    sig: str


@dataclass(frozen=True)
class FileSymbolIndex:
    """Cached per-file symbol table keyed by file content SHA-256."""

    path: str
    sha256: str
    lang: str
    line_count: int
    raw_bytes: int
    symbols: tuple[SymbolEntry, ...]
    cache_hit: bool = False


def _line_byte_spans(raw: bytes) -> list[tuple[int, int]]:
    """Return 0-indexed list of (start_byte, end_byte) for each line in raw."""
    if not raw:
        return []
    spans: list[tuple[int, int]] = []
    offset = 0
    for chunk in raw.splitlines(keepends=True):
        end = offset + len(chunk)
        spans.append((offset, end))
        offset = end
    return spans


def _span_for_lines(spans: list[tuple[int, int]], start_line: int, end_line: int) -> tuple[int, int]:
    if not spans:
        return 0, 0
    s_idx = max(0, min(len(spans) - 1, start_line - 1))
    e_idx = max(s_idx, min(len(spans) - 1, end_line - 1))
    return spans[s_idx][0], spans[e_idx][1]


def _clean_sig(line: str, limit: int = 90) -> str:
    compact = " ".join(line.strip().split())
    compact = compact.replace("|", "/")
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1] + "…"


def _python_header_sig(lines: list[str], node: ast.AST) -> str:
    """Extract clean single-line signature for a Python class/def, joining multi-line headers."""
    start_idx = max(0, node.lineno - 1)
    if start_idx >= len(lines):
        return getattr(node, "name", "")
    parts: list[str] = []
    # Join up to 6 lines if signature spans multiple lines (e.g., long parameter list)
    for idx in range(start_idx, min(len(lines), start_idx + 6)):
        stripped = lines[idx].strip()
        if not stripped:
            break
        parts.append(stripped)
        if stripped.endswith(":"):
            break
        # Single-line class without parens or inline suite
        if isinstance(node, ast.ClassDef) and "(" not in stripped and ":" in stripped:
            break
    joined = " ".join(parts)
    if joined.endswith(":"):
        joined = joined[:-1].rstrip()
    return _clean_sig(joined, limit=120)


def _extract_python_symbols(text: str, spans: list[tuple[int, int]]) -> list[SymbolEntry]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []

    lines = text.splitlines()
    entries: list[SymbolEntry] = []

    def _visit(body: list[ast.stmt], parents: tuple[str, ...]) -> None:
        for node in body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                decs = getattr(node, "decorator_list", [])
                start_line = min([node.lineno] + [d.lineno for d in decs])
                end_line = getattr(node, "end_lineno", None) or node.lineno
                start_b, end_b = _span_for_lines(spans, start_line, end_line)
                if isinstance(node, ast.ClassDef):
                    kind = "class"
                elif parents:
                    kind = "method"
                elif isinstance(node, ast.AsyncFunctionDef):
                    kind = "async_def"
                else:
                    kind = "def"
                qualname = ".".join((*parents, node.name)) if parents else node.name
                entries.append(
                    SymbolEntry(
                        name=node.name,
                        qualname=qualname,
                        kind=kind,
                        start_line=start_line,
                        end_line=end_line,
                        start_byte=start_b,
                        end_byte=end_b,
                        sig=_python_header_sig(lines, node),
                    )
                )
                _visit(node.body, (*parents, node.name))

    _visit(tree.body, ())
    return entries


def _find_brace_end(lines: list[str], start_idx: int) -> int:
    """Track brace balance from start_idx (0-based) to find closing line (1-based)."""
    depth = 0
    seen_open = False
    in_block_comment = False
    for idx in range(start_idx, len(lines)):
        line = lines[idx]
        in_single = False
        in_double = False
        escaped = False
        i = 0
        n_chars = len(line)
        while i < n_chars:
            ch = line[i]
            nxt = line[i + 1] if i + 1 < n_chars else ""
            if in_block_comment:
                if ch == "*" and nxt == "/":
                    in_block_comment = False
                    i += 2
                    continue
                i += 1
                continue
            if escaped:
                escaped = False
                i += 1
                continue
            if ch == "\\" and (in_single or in_double):
                escaped = True
                i += 1
                continue
            if not (in_single or in_double):
                if ch == "/" and nxt == "/":
                    break
                if ch == "/" and nxt == "*":
                    in_block_comment = True
                    i += 2
                    continue
            if ch == "'" and not in_double:
                in_single = not in_single
                i += 1
                continue
            if ch == '"' and not in_single:
                in_double = not in_double
                i += 1
                continue
            if not (in_single or in_double):
                if ch == "{":
                    depth += 1
                    seen_open = True
                elif ch == "}" and seen_open:
                    depth -= 1
                    if depth <= 0:
                        return idx + 1
            i += 1
        if not seen_open and idx > start_idx + 2:
            break
    return start_idx + 1


def _extract_markdown_symbols(lines: list[str], spans: list[tuple[int, int]]) -> list[SymbolEntry]:
    headings: list[tuple[int, int, str]] = []
    in_fence = False
    for idx, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = _MD_HEADING_RE.match(line)
        if m:
            headings.append((idx + 1, len(m.group(1)), m.group(2).strip()))

    entries: list[SymbolEntry] = []
    for i, (start_line, level, title) in enumerate(headings):
        end_line = len(lines)
        for next_line, next_level, _ in headings[i + 1 :]:
            if next_level <= level:
                end_line = next_line - 1
                break
        start_b, end_b = _span_for_lines(spans, start_line, end_line)
        entries.append(
            SymbolEntry(
                name=title,
                qualname=title,
                kind=f"h{level}",
                start_line=start_line,
                end_line=max(start_line, end_line),
                start_byte=start_b,
                end_byte=end_b,
                sig=_clean_sig(f"{'#' * level} {title}"),
            )
        )
    return entries


def _extract_regex_symbols(text: str, spans: list[tuple[int, int]], lang: str) -> list[SymbolEntry]:
    lines = text.splitlines()
    if lang == "markdown":
        return _extract_markdown_symbols(lines, spans)

    entries: list[SymbolEntry] = []
    for idx, line in enumerate(lines):
        m = _BRACE_DECL_RE.match(line)
        if m:
            kind, name = m.group(1), m.group(2)
        else:
            m_arrow = _TS_ARROW_RE.match(line) if lang in {"javascript", "typescript"} else None
            m_sh = _SH_FUNC_RE.match(line) if lang == "shell" else None
            if m_arrow:
                kind, name = "const_fn", m_arrow.group(1)
            elif m_sh:
                kind, name = "function", m_sh.group(1)
            else:
                continue
        start_line = idx + 1
        end_line = _find_brace_end(lines, idx)
        start_b, end_b = _span_for_lines(spans, start_line, end_line)
        entries.append(
            SymbolEntry(
                name=name,
                qualname=name,
                kind=kind,
                start_line=start_line,
                end_line=end_line,
                start_byte=start_b,
                end_byte=end_b,
                sig=_clean_sig(line.rstrip("{ ")),
            )
        )
    return entries


def _index_path(index_dir: Path, abs_path: str) -> Path:
    key = hashlib.sha256(abs_path.encode("utf-8")).hexdigest()
    return index_dir / f"{key}.json"


def _load_cached_index(idx_file: Path, file_sha: str) -> FileSymbolIndex | None:
    if not idx_file.is_file():
        return None
    try:
        data: dict[str, Any] = json.loads(idx_file.read_text(encoding="utf-8"))
        if data.get("sha256") != file_sha:
            return None
        symbols = tuple(SymbolEntry(**item) for item in data.get("symbols", []))
        return FileSymbolIndex(
            path=str(data["path"]),
            sha256=file_sha,
            lang=str(data["lang"]),
            line_count=int(data["line_count"]),
            raw_bytes=int(data["raw_bytes"]),
            symbols=symbols,
            cache_hit=True,
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_cached_index(idx_file: Path, index: FileSymbolIndex) -> None:
    try:
        idx_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "path": index.path,
            "sha256": index.sha256,
            "lang": index.lang,
            "line_count": index.line_count,
            "raw_bytes": index.raw_bytes,
            "symbols": [asdict(s) for s in index.symbols],
        }
        idx_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def get_or_build_index(
    path: Path,
    *,
    index_dir: Path | None = None,
    max_bytes: int = 5_000_000,
) -> FileSymbolIndex:
    """Return symbol index for file, hitting incremental sha256 cache when unchanged."""
    resolved = str(path.resolve())
    cap = max(1024, int(max_bytes))
    size = path.stat().st_size
    if size > cap:
        raise ValueError(f"file exceeds {cap:,} byte symbol-index limit ({size:,} B): {path.name}")
    raw = path.read_bytes()
    file_sha = hashlib.sha256(raw).hexdigest()
    idx_file = _index_path(index_dir, resolved) if index_dir else None

    if idx_file is not None:
        cached = _load_cached_index(idx_file, file_sha)
        if cached is not None:
            return cached

    lang = _CODE_EXT_LANG.get(path.suffix.lower(), "text")
    spans = _line_byte_spans(raw)
    text = raw.decode("utf-8", errors="replace")

    if lang == "python":
        symbols = _extract_python_symbols(text, spans)
    else:
        symbols = _extract_regex_symbols(text, spans, lang)

    index = FileSymbolIndex(
        path=resolved,
        sha256=file_sha,
        lang=lang,
        line_count=len(spans),
        raw_bytes=len(raw),
        symbols=tuple(symbols),
        cache_hit=False,
    )
    if idx_file is not None:
        _save_cached_index(idx_file, index)
    return index


def resolve_symbol(
    index: FileSymbolIndex,
    symbol_query: str,
    *,
    filename: str = "",
) -> tuple[SymbolEntry | None, str | None]:
    """Resolve a unique symbol by exact qualname or short name, returning (entry, error_msg)."""
    query = symbol_query.strip()
    exact_qual = [s for s in index.symbols if s.qualname == query]
    matches = exact_qual or [s for s in index.symbols if s.name == query]
    label = filename or Path(index.path).name

    if not matches:
        ci_matches = [s for s in index.symbols if query.lower() in s.qualname.lower()]
        hint = (
            " Matching: " + ", ".join(f"{s.qualname} (L{s.start_line})" for s in ci_matches[:8])
            if ci_matches
            else " Run with `--outline` to list available symbols."
        )
        return None, f"frostbyte read: symbol '{query}' not found in {label}.{hint}"

    if len(matches) > 1:
        choices = ", ".join(f"{s.qualname} (L{s.start_line}-{s.end_line})" for s in matches[:10])
        return None, f"frostbyte read: ambiguous symbol '{query}' in {label}; use qualified name: {choices}"

    return matches[0], None


def format_outline(
    path: Path,
    *,
    index_dir: Path | None = None,
    max_bytes: int = 4096,
    signatures_only: bool = False,
) -> tuple[int, str, int, int, bool]:
    """Render compact tabular symbol outline for path."""
    if not path.is_file():
        msg = f"frostbyte read: file not found: {path}"
        return 1, msg, 0, len(msg.encode("utf-8")), False

    try:
        index = get_or_build_index(path, index_dir=index_dir)
    except (OSError, ValueError) as exc:
        msg = f"frostbyte read: {exc}"
        return 1, msg, 0, len(msg.encode("utf-8")), False
    cache_label = "hit" if index.cache_hit else "miss"
    header = (
        f"[frostbyte outline: {path.name} ({index.lang}, {index.line_count} lines, "
        f"{len(index.symbols)} symbols, cache={cache_label})]"
    )
    if not index.symbols:
        body = (
            f"{header}\n"
            f'(no symbols detected; use `frostbyte read "{path}"` for condensed summary/#TABLE '
            f'or `frostbyte read "{path}" --start 1 --end 120`)'
        )
        out_bytes = len(body.encode("utf-8"))
        return 0, body, index.raw_bytes, out_bytes, index.cache_hit

    col_header = "kind|qualname|lines|sig" if signatures_only else "kind|qualname|lines|bytes|sig"
    rows = [header, col_header]
    budget = max(512, max_bytes)
    running = sum(len((r + "\n").encode("utf-8")) for r in rows)
    omitted = 0
    for sym in index.symbols:
        if signatures_only:
            row = f"{sym.kind}|{sym.qualname}|{sym.start_line}-{sym.end_line}|{sym.sig}"
        else:
            row = f"{sym.kind}|{sym.qualname}|{sym.start_line}-{sym.end_line}|{sym.start_byte}:{sym.end_byte}|{sym.sig}"
        row_bytes = len((row + "\n").encode("utf-8"))
        if running + row_bytes > budget - 48:
            omitted += 1
            continue
        rows.append(row)
        running += row_bytes
    if omitted:
        rows.append(f"… +{omitted} more symbols omitted (increase --max-bytes or query --symbol)")

    body = "\n".join(rows)
    return 0, body, index.raw_bytes, len(body.encode("utf-8")), index.cache_hit


def _format_symbol_signatures(
    path: Path,
    index: FileSymbolIndex,
    sym: SymbolEntry,
    *,
    max_bytes: int | None = None,
) -> tuple[int, str, int, int, bool]:
    """Render signature-only view of a symbol and any nested child symbols."""
    children = [
        s
        for s in index.symbols
        if s.qualname != sym.qualname
        and (
            s.qualname.startswith(sym.qualname + ".")
            or (s.start_line > sym.start_line and s.end_line <= sym.end_line)
        )
    ]
    entries = [sym, *children]
    cache_label = "hit" if index.cache_hit else "miss"
    header = (
        f"[frostbyte signatures: {sym.qualname} L{sym.start_line}-L{sym.end_line} "
        f"({len(entries)} symbols, {index.raw_bytes} file bytes, cache={cache_label})]"
    )
    rows = [header, "kind|qualname|lines|sig"]
    budget = max(512, max_bytes) if max_bytes and max_bytes > 0 else None
    running = sum(len((r + "\n").encode("utf-8")) for r in rows)
    omitted = 0
    for entry in entries:
        row = f"{entry.kind}|{entry.qualname}|{entry.start_line}-{entry.end_line}|{entry.sig}"
        row_bytes = len((row + "\n").encode("utf-8"))
        if budget is not None and len(rows) > 2 and running + row_bytes > budget - 56:
            omitted += 1
            continue
        rows.append(row)
        running += row_bytes
    if omitted:
        rows.append(f"… +{omitted} more child symbols omitted (increase --max-bytes)")
    body = "\n".join(rows)
    return 0, body, index.raw_bytes, len(body.encode("utf-8")), index.cache_hit


def extract_symbol(
    path: Path,
    symbol_query: str,
    *,
    index_dir: Path | None = None,
    max_bytes: int | None = None,
    signatures_only: bool = False,
) -> tuple[int, str, int, int, bool]:
    """Extract a single symbol using O(1) byte-offset seek from cached index."""
    if not path.is_file():
        msg = f"frostbyte read: file not found: {path}"
        return 1, msg, 0, len(msg.encode("utf-8")), False

    try:
        index = get_or_build_index(path, index_dir=index_dir)
    except (OSError, ValueError) as exc:
        msg = f"frostbyte read: {exc}"
        return 1, msg, 0, len(msg.encode("utf-8")), False
    sym, err_msg = resolve_symbol(index, symbol_query, filename=path.name)
    if sym is None:
        msg = err_msg or f"frostbyte read: symbol '{symbol_query}' not found in {path.name}."
        return 1, msg, index.raw_bytes, len(msg.encode("utf-8")), index.cache_hit

    if signatures_only:
        return _format_symbol_signatures(path, index, sym, max_bytes=max_bytes)
    with path.open("rb") as fh:
        fh.seek(sym.start_byte)
        chunk = fh.read(max(0, sym.end_byte - sym.start_byte))
    snippet = chunk.decode("utf-8", errors="replace").rstrip("\r\n")
    sym_bytes = len(snippet.encode("utf-8"))
    cache_label = "hit" if index.cache_hit else "miss"
    full_header = (
        f"[frostbyte symbol: {sym.qualname} L{sym.start_line}-L{sym.end_line} "
        f"({sym_bytes}/{index.raw_bytes} bytes, ~{max(0, (index.raw_bytes - sym_bytes) // 4)} tokens saved, cache={cache_label})]"
    )
    full_body = f"{full_header}\n{snippet}"
    full_out_bytes = len(full_body.encode("utf-8"))

    if max_bytes is None or max_bytes <= 0 or full_out_bytes <= max(512, max_bytes):
        return 0, full_body, index.raw_bytes, full_out_bytes, index.cache_hit

    budget = max(512, max_bytes)
    children = [
        s
        for s in index.symbols
        if s.qualname != sym.qualname
        and (
            s.qualname.startswith(sym.qualname + ".")
            or (s.start_line > sym.start_line and s.end_line <= sym.end_line)
        )
    ]
    child_note = ""
    if children:
        preview = ", ".join(f"{c.qualname} (L{c.start_line}-{c.end_line})" for c in children[:6])
        extra = f" (+{len(children) - 6} more; use --outline)" if len(children) > 6 else ""
        child_note = f"\n… child symbols (use --symbol <qualname>): {preview}{extra}"

    header_probe = (
        f"[frostbyte symbol: {sym.qualname} L{sym.start_line}-L{sym.end_line} of L{sym.start_line}-L{sym.end_line} "
        f"({sym_bytes}/{sym_bytes} sym bytes, {index.raw_bytes} file bytes, ~999999 tokens saved, cache={cache_label})]"
    )
    footer_probe = (
        f'\n… [truncated {sym_bytes}→{sym_bytes} bytes; next: `frostbyte read "{path}" --start {sym.end_line} --end {sym.end_line}` or `--max-bytes {sym_bytes}`]'
        f"{child_note}"
    )
    avail = max(128, budget - len(header_probe.encode("utf-8")) - len(footer_probe.encode("utf-8")) - 16)

    lines = snippet.splitlines()
    kept_lines: list[str] = []
    running = 0
    for line in lines:
        line_bytes = len((line + "\n").encode("utf-8"))
        if kept_lines and running + line_bytes > avail:
            break
        if not kept_lines and line_bytes > avail:
            clipped = line.encode("utf-8")[: max(64, avail - 4)].decode("utf-8", errors="ignore") + "…"
            kept_lines.append(clipped)
            running = len(clipped.encode("utf-8"))
            break
        kept_lines.append(line)
        running += line_bytes

    kept_snippet = "\n".join(kept_lines)
    kept_bytes = len(kept_snippet.encode("utf-8"))
    shown_end = min(sym.end_line, sym.start_line + max(0, len(kept_lines) - 1))
    next_start = min(sym.end_line, sym.start_line + max(1, len(kept_lines)))
    next_end = min(sym.end_line, next_start + 119)
    footer = (
        f'\n… [truncated {sym_bytes}→{kept_bytes} bytes; next: `frostbyte read "{path}" --start {next_start} --end {next_end}` or `--max-bytes {full_out_bytes}`]'
        f"{child_note}"
    )
    est_saved = max(0, (index.raw_bytes - (kept_bytes + len(header_probe.encode("utf-8")) + len(footer.encode("utf-8")))) // 4)
    header = (
        f"[frostbyte symbol: {sym.qualname} L{sym.start_line}-L{shown_end} of L{sym.start_line}-L{sym.end_line} "
        f"({kept_bytes}/{sym_bytes} sym bytes, {index.raw_bytes} file bytes, ~{est_saved} tokens saved, cache={cache_label})]"
    )
    body = f"{header}\n{kept_snippet}{footer}"
    return 0, body, index.raw_bytes, len(body.encode("utf-8")), index.cache_hit
