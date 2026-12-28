"""Compact symbol reference finder with [def]/[ref] tagging and top-K cap."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from .composite_tools import _IgnoreMatcher, _ancestor_chain, _find_ignore_root, is_vendored_or_backup_dir
from .serena_tools import find_enclosing_symbol, normalize_name_path
from .symbol_reader import _CODE_EXT_LANG, get_or_build_index

SKIP_DIRS = frozenset(
    {
        ".git",
        "__pycache__",
        "node_modules",
        ".venv",
        "venv",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".tox",
        ".eggs",
        ".frostbyte",
        ".gemini",
    }
)

_BINARY_EXTS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".7z",
        ".whl",
        ".exe",
        ".dll",
        ".pyd",
        ".so",
        ".dylib",
        ".pyc",
        ".pyo",
        ".db",
        ".sqlite",
        ".sqlite3",
        ".bin",
        ".onnx",
        ".pt",
        ".safetensors",
        ".woff",
        ".woff2",
        ".ttf",
        ".eot",
    }
)

_DOC_EXTS = frozenset({".md", ".markdown", ".rst", ".txt", ".adoc"})

_MAX_SCAN_FILE_BYTES = 1_048_576  # 1 MiB


@dataclass(frozen=True)
class RefHit:
    """Single reference hit."""

    is_def: bool
    rel_path: str
    line_no: int
    snippet: str
    enclosing: str = ""


def _iter_source_files(root: Path, *, code_only: bool = False) -> list[Path]:
    if root.is_file():
        if code_only and root.suffix.lower() in _DOC_EXTS:
            return []
        return [root]
    files: list[Path] = []
    ignore_root = _find_ignore_root(root)
    matcher = _IgnoreMatcher(ignore_root)
    for anc in _ancestor_chain(ignore_root, root):
        matcher.load_dir(anc)

    for dirpath, dirnames, filenames in os.walk(root):
        cur_dir = Path(dirpath)
        matcher.load_dir(cur_dir)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            dl = d.lower()
            if (
                d in SKIP_DIRS
                or dl in {"bin", "obj", "packages", "target", "out", ".vs", ".idea"}
                or d.startswith(".git")
                or is_vendored_or_backup_dir(d, dir_path=cur_dir / d)
            ):
                continue
            if matcher.is_ignored(cur_dir / d, is_dir=True):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for fname in sorted(filenames):
            p = cur_dir / fname
            ext = p.suffix.lower()
            if ext in _BINARY_EXTS:
                continue
            if code_only and ext in _DOC_EXTS:
                continue
            if matcher.is_ignored(p, is_dir=False):
                continue
            files.append(p)
    return files


def _build_symbol_pattern(symbol: str) -> tuple[re.Pattern[str], str, str]:
    clean = normalize_name_path(symbol)
    if "." in clean:
        leaf = clean.rsplit(".", 1)[-1]
        pat = re.compile(rf"\b(?:{re.escape(clean)}|{re.escape(leaf)})\b")
        return pat, clean, leaf
    pat = re.compile(rf"\b{re.escape(clean)}\b")
    return pat, clean, clean


def _clip_line(line: str, limit: int = 140) -> str:
    compact = " ".join(line.strip().split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1] + "…"


def _index_info_for_file(
    file_path: Path,
    full_sym: str,
    leaf_sym: str,
    *,
    index_dir: Path | None = None,
) -> tuple[set[int], tuple[object, ...]]:
    if file_path.suffix.lower() not in _CODE_EXT_LANG:
        return set(), ()
    try:
        idx = get_or_build_index(file_path, index_dir=index_dir)
    except OSError:
        return set(), ()
    def_lines: set[int] = set()
    has_dot = "." in full_sym
    for sym in idx.symbols:
        if has_dot:
            if sym.qualname == full_sym or sym.qualname.endswith("." + full_sym):
                def_lines.add(sym.start_line)
                # Decorator could put start_line above actual def line; include header range up to +3
                for offset in range(1, 4):
                    if sym.start_line + offset <= sym.end_line:
                        def_lines.add(sym.start_line + offset)
        else:
            if sym.name == leaf_sym or sym.qualname == full_sym:
                def_lines.add(sym.start_line)
                for offset in range(1, 4):
                    if sym.start_line + offset <= sym.end_line:
                        def_lines.add(sym.start_line + offset)
    return def_lines, idx.symbols


def _definition_lines_for_file(
    file_path: Path,
    full_sym: str,
    leaf_sym: str,
    *,
    index_dir: Path | None = None,
) -> set[int]:
    def_lines, _ = _index_info_for_file(file_path, full_sym, leaf_sym, index_dir=index_dir)
    return def_lines


_C_COMMENT_EXTS = frozenset({
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx",
    ".cs", ".java", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".go", ".rs", ".swift", ".kt", ".kts", ".dart", ".php",
    ".css", ".scss", ".less", ".proto", ".m", ".mm",
})
_HASH_COMMENT_EXTS = frozenset({
    ".py", ".pyi", ".sh", ".bash", ".zsh", ".ps1", ".psm1", ".psd1",
    ".rb", ".pl", ".pm", ".r", ".yml", ".yaml", ".toml", ".cmake", ".mk",
})
_DASH_COMMENT_EXTS = frozenset({".sql", ".lua", ".hs", ".elm"})
_XML_COMMENT_EXTS = frozenset({".xml", ".html", ".htm", ".csproj", ".vbproj", ".xaml", ".razor", ".svg"})


def _strip_comments_from_line(
    line: str,
    ext: str,
    in_block: bool,
    *,
    strip_strings: bool = False,
) -> tuple[str, bool]:
    """Return (code_only_portion, next_in_block_comment) for a source line."""
    low_ext = ext.lower()
    if low_ext in _C_COMMENT_EXTS:
        out: list[str] = []
        i = 0
        n = len(line)
        in_quote: str | None = None
        interpolated = False
        brace_depth = 0
        while i < n:
            if in_block:
                end = line.find("*/", i)
                if end == -1:
                    return "".join(out), True
                in_block = False
                i = end + 2
                continue
            ch = line[i]
            if in_quote is not None:
                if interpolated and brace_depth > 0:
                    if ch == "{":
                        brace_depth += 1
                        out.append(ch)
                    elif ch == "}":
                        brace_depth -= 1
                        out.append(" " if brace_depth == 0 else ch)
                    else:
                        out.append(ch)
                    i += 1
                    continue
                if ch == "\\" and i + 1 < n:
                    if not strip_strings:
                        out.append(ch)
                        out.append(line[i + 1])
                    i += 2
                    continue
                if ch == in_quote:
                    in_quote = None
                    interpolated = False
                    if not strip_strings:
                        out.append(ch)
                    else:
                        out.append(" ")
                    i += 1
                    continue
                if strip_strings and interpolated:
                    if in_quote == "`" and ch == "$" and i + 1 < n and line[i + 1] == "{":
                        brace_depth = 1
                        out.append(" ")
                        i += 2
                        continue
                    if in_quote == '"' and ch == "{":
                        if i + 1 < n and line[i + 1] == "{":
                            i += 2
                            continue
                        brace_depth = 1
                        out.append(" ")
                        i += 1
                        continue
                if not strip_strings:
                    out.append(ch)
                i += 1
                continue
            if ch in {'"', "'", "`"}:
                in_quote = ch
                prev = line[i - 1] if i > 0 else ""
                prev2 = line[i - 2] if i > 1 else ""
                interpolated = (ch == "`") or (ch == '"' and (prev == "$" or (prev == "@" and prev2 == "$")))
                brace_depth = 0
                if not strip_strings:
                    out.append(ch)
                i += 1
                continue
            if ch == "/" and i + 1 < n:
                nxt = line[i + 1]
                if nxt == "/":
                    break
                if nxt == "*":
                    in_block = True
                    i += 2
                    continue
            out.append(ch)
            i += 1
        return "".join(out), in_block

    if low_ext in _HASH_COMMENT_EXTS:
        is_ps = low_ext in {".ps1", ".psm1", ".psd1"}
        out = []
        i = 0
        n = len(line)
        in_quote = None
        interpolated = False
        brace_depth = 0
        while i < n:
            if in_block and is_ps:
                end = line.find("#>", i)
                if end == -1:
                    return "".join(out), True
                in_block = False
                i = end + 2
                continue
            ch = line[i]
            if in_quote is not None:
                if interpolated and brace_depth > 0:
                    if ch == "{":
                        brace_depth += 1
                        out.append(ch)
                    elif ch == "}":
                        brace_depth -= 1
                        out.append(" " if brace_depth == 0 else ch)
                    else:
                        out.append(ch)
                    i += 1
                    continue
                if ch == "\\" and i + 1 < n:
                    if not strip_strings:
                        out.append(ch)
                        out.append(line[i + 1])
                    i += 2
                    continue
                if ch == in_quote:
                    in_quote = None
                    interpolated = False
                    out.append(" " if strip_strings else ch)
                    i += 1
                    continue
                if strip_strings and interpolated and ch == "{":
                    if i + 1 < n and line[i + 1] == "{":
                        i += 2
                        continue
                    brace_depth = 1
                    out.append(" ")
                    i += 1
                    continue
                if not strip_strings:
                    out.append(ch)
                i += 1
                continue
            if ch in {'"', "'"}:
                in_quote = ch
                prev = line[i - 1] if i > 0 else ""
                interpolated = prev in {"f", "F"}
                brace_depth = 0
                if not strip_strings:
                    out.append(ch)
                i += 1
                continue
            if is_ps and ch == "<" and i + 1 < n and line[i + 1] == "#":
                in_block = True
                i += 2
                continue
            if ch == "#":
                break
            out.append(ch)
            i += 1
        return "".join(out), in_block

    if low_ext in _DASH_COMMENT_EXTS:
        out = []
        i = 0
        n = len(line)
        in_quote = None
        while i < n:
            ch = line[i]
            if in_quote is not None:
                if ch == "\\" and i + 1 < n:
                    if not strip_strings:
                        out.append(ch)
                        out.append(line[i + 1])
                    i += 2
                    continue
                if ch == in_quote:
                    in_quote = None
                    out.append(" " if strip_strings else ch)
                    i += 1
                    continue
                if not strip_strings:
                    out.append(ch)
                i += 1
                continue
            if ch in {'"', "'"}:
                in_quote = ch
                if not strip_strings:
                    out.append(ch)
                i += 1
                continue
            if ch == "-" and i + 1 < n and line[i + 1] == "-":
                break
            out.append(ch)
            i += 1
        return "".join(out), False

    if low_ext in _XML_COMMENT_EXTS:
        out = []
        i = 0
        n = len(line)
        while i < n:
            if in_block:
                end = line.find("-->", i)
                if end == -1:
                    return "".join(out), True
                in_block = False
                i = end + 3
                continue
            start = line.find("<!--", i)
            if start == -1:
                out.append(line[i:])
                break
            out.append(line[i:start])
            in_block = True
            i = start + 4
        return "".join(out), in_block

    return line, False


def _block_comment_delims(ext: str) -> tuple[str | None, str | None]:
    low = ext.lower()
    if low in _C_COMMENT_EXTS:
        return "/*", "*/"
    if low in {".ps1", ".psm1", ".psd1"}:
        return "<#", "#>"
    if low in _XML_COMMENT_EXTS:
        return "<!--", "-->"
    return None, None


def find_references(
    symbol: str,
    root: Path,
    *,
    limit: int = 20,
    max_bytes: int = 2048,
    index_dir: Path | None = None,
    code_only: bool = False,
    skip_comments: bool | None = None,
    skip_strings: bool | None = None,
    truncation_hint: str = "use --limit or narrow path",
    source_files: list[Path] | None = None,
    file_cache: dict[Path, bytes] | None = None,
) -> tuple[int, str, int, int, int]:
    """Find bounded [def]/[ref] occurrences of symbol in file or directory."""
    query = normalize_name_path(symbol)
    if not query:
        msg = "frostbyte refs: symbol cannot be empty"
        return 2, msg, 0, len(msg.encode("utf-8")), 0

    if not root.exists():
        msg = f"frostbyte refs: path not found: {root}"
        return 1, msg, 0, len(msg.encode("utf-8")), 0

    pattern, full_sym, leaf_sym = _build_symbol_pattern(query)
    leaf_bytes = leaf_sym.encode("utf-8")
    eff_skip_comments = True if skip_comments is None else bool(skip_comments)
    eff_skip_strings = True if skip_strings is None else bool(skip_strings)
    base_dir = root.parent if root.is_file() else root
    hits: list[RefHit] = []
    matched_bytes = 0
    matched_files = 0

    files_to_scan = source_files if source_files is not None else _iter_source_files(root, code_only=code_only)
    for fpath in files_to_scan:
        raw: bytes | None = file_cache.get(fpath) if file_cache is not None else None
        if raw is None:
            try:
                st = fpath.stat()
            except OSError:
                continue
            if st.st_size == 0 or st.st_size > _MAX_SCAN_FILE_BYTES:
                continue
            try:
                raw = fpath.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:1024]:
                if file_cache is not None:
                    file_cache[fpath] = b""
                continue
            if file_cache is not None:
                file_cache[fpath] = raw
        elif not raw:
            continue

        if leaf_bytes not in raw:
            continue
        text = raw.decode("utf-8", errors="replace")

        file_hits: list[tuple[int, str]] = []
        in_block_comment = False
        ext = fpath.suffix.lower()
        block_open, block_close = _block_comment_delims(ext)
        strip_active = eff_skip_comments or eff_skip_strings
        for line_no, line in enumerate(text.splitlines(), start=1):
            if strip_active:
                if in_block_comment:
                    if block_close is not None and block_close not in line:
                        continue
                    code_part, in_block_comment = _strip_comments_from_line(
                        line,
                        ext,
                        in_block_comment,
                        strip_strings=eff_skip_strings,
                    )
                    if leaf_sym in code_part and pattern.search(code_part):
                        file_hits.append((line_no, line))
                else:
                    has_sym = leaf_sym in line
                    if not has_sym:
                        if block_open is not None and block_open in line:
                            _, in_block_comment = _strip_comments_from_line(
                                line,
                                ext,
                                False,
                                strip_strings=eff_skip_strings,
                            )
                        continue
                    code_part, in_block_comment = _strip_comments_from_line(
                        line,
                        ext,
                        False,
                        strip_strings=eff_skip_strings,
                    )
                    if leaf_sym in code_part and pattern.search(code_part):
                        file_hits.append((line_no, line))
            elif leaf_sym in line and pattern.search(line):
                file_hits.append((line_no, line))

        if not file_hits:
            continue

        matched_bytes += len(raw)
        matched_files += 1
        def_lines, file_symbols = _index_info_for_file(fpath, full_sym, leaf_sym, index_dir=index_dir)
        try:
            rel = str(fpath.relative_to(base_dir)).replace("\\", "/")
        except ValueError:
            rel = str(fpath).replace("\\", "/")

        for line_no, raw_line in file_hits:
            is_def = line_no in def_lines and (
                full_sym == leaf_sym
                or f"def {leaf_sym}" in raw_line
                or f"class {leaf_sym}" in raw_line
                or f"function {leaf_sym}" in raw_line
                or leaf_sym in raw_line
            )
            snippet = _clip_line(raw_line, limit=280 if is_def else 140)
            enclosing = "" if is_def else find_enclosing_symbol(file_symbols, line_no, exclude_def_line=True)
            hits.append(RefHit(is_def=is_def, rel_path=rel, line_no=line_no, snippet=snippet, enclosing=enclosing))

    if not hits:
        msg = f"[frostbyte refs: {query} in {root.name or str(root)} (0 matches)]"
        return 0, msg, 0, len(msg.encode("utf-8")), 0

    # Definitions first, then code references ahead of docs/markdown, in stable path/line order
    hits.sort(
        key=lambda h: (
            0 if h.is_def else 1,
            1 if Path(h.rel_path).suffix.lower() in _DOC_EXTS else 0,
            h.rel_path,
            h.line_no,
        )
    )

    cap = max(1, limit)
    budget = max(512, max_bytes)
    header_probe = (
        f"[frostbyte refs: {query} in {root.name or str(root)} "
        f"({len(hits)}/{len(hits)} matches across {matched_files} files, ~999999 tokens saved)]"
    )
    footer_probe = f"\n… +{len(hits)} more matches omitted ({truncation_hint})"
    avail = budget - len(header_probe.encode("utf-8")) - len(footer_probe.encode("utf-8")) - 16

    shown_lines: list[str] = []
    running = 0
    for hit in hits[:cap]:
        tag = "[def]" if hit.is_def else "[ref]"
        enc_prefix = f"[in {hit.enclosing}] " if (not hit.is_def and hit.enclosing) else ""
        row = f"{tag} {hit.rel_path}:{hit.line_no}|{enc_prefix}{hit.snippet}"
        row_b = len((row + "\n").encode("utf-8"))
        if shown_lines and running + row_b > avail:
            break
        shown_lines.append(row)
        running += row_b

    shown_count = len(shown_lines)
    omitted = len(hits) - shown_count
    doc_hits_total = sum(1 for h in hits if Path(h.rel_path).suffix.lower() in _DOC_EXTS)
    code_hits_total = len(hits) - doc_hits_total
    split_note = f" [{code_hits_total} code, {doc_hits_total} docs]" if doc_hits_total > 0 else ""
    est_saved = max(0, (matched_bytes - (running + len(header_probe.encode("utf-8")))) // 4)
    header = (
        f"[frostbyte refs: {query} in {root.name or str(root)} "
        f"({shown_count}/{len(hits)} matches{split_note} across {matched_files} files, ~{est_saved} tokens saved)]"
    )
    parts = [header, *shown_lines]
    if omitted > 0:
        parts.append(f"… +{omitted} more matches omitted ({truncation_hint})")
    output = "\n".join(parts)
    return 0, output, matched_bytes, len(output.encode("utf-8")), len(hits)
