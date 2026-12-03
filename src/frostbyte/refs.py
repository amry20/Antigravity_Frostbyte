"""Compact symbol reference finder with [def]/[ref] tagging and top-K cap."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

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

_MAX_SCAN_FILE_BYTES = 1_048_576  # 1 MiB


@dataclass(frozen=True)
class RefHit:
    """Single reference hit."""

    is_def: bool
    rel_path: str
    line_no: int
    snippet: str


def _iter_source_files(root: Path) -> list[Path]:
    if root.is_file():
        return [root]
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".git"))
        for fname in sorted(filenames):
            p = Path(dirpath) / fname
            if p.suffix.lower() in _BINARY_EXTS:
                continue
            files.append(p)
    return files


def _build_symbol_pattern(symbol: str) -> tuple[re.Pattern[str], str, str]:
    clean = symbol.strip()
    if "." in clean:
        leaf = clean.rsplit(".", 1)[-1]
        pat = re.compile(rf"\b(?:{re.escape(clean)}|{re.escape(leaf)})\b")
        return pat, clean, leaf
    pat = re.compile(rf"\b{re.escape(clean)}\b")
    return pat, clean, clean


def _clip_line(line: str, limit: int = 120) -> str:
    compact = " ".join(line.strip().split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1] + "…"


def _definition_lines_for_file(
    file_path: Path,
    full_sym: str,
    leaf_sym: str,
    *,
    index_dir: Path | None = None,
) -> set[int]:
    if file_path.suffix.lower() not in _CODE_EXT_LANG:
        return set()
    try:
        idx = get_or_build_index(file_path, index_dir=index_dir)
    except OSError:
        return set()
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
    return def_lines


def find_references(
    symbol: str,
    root: Path,
    *,
    limit: int = 20,
    max_bytes: int = 2048,
    index_dir: Path | None = None,
) -> tuple[int, str, int, int, int]:
    """Find bounded [def]/[ref] occurrences of symbol in file or directory."""
    query = symbol.strip()
    if not query:
        msg = "frostbyte refs: symbol cannot be empty"
        return 2, msg, 0, len(msg.encode("utf-8")), 0

    if not root.exists():
        msg = f"frostbyte refs: path not found: {root}"
        return 1, msg, 0, len(msg.encode("utf-8")), 0

    pattern, full_sym, leaf_sym = _build_symbol_pattern(query)
    base_dir = root.parent if root.is_file() else root
    hits: list[RefHit] = []
    matched_bytes = 0
    matched_files = 0

    for fpath in _iter_source_files(root):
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
            continue
        text = raw.decode("utf-8", errors="replace")
        if leaf_sym not in text:
            continue

        file_hits: list[tuple[int, str]] = []
        for line_no, line in enumerate(text.splitlines(), start=1):
            if pattern.search(line):
                file_hits.append((line_no, _clip_line(line)))

        if not file_hits:
            continue

        matched_bytes += len(raw)
        matched_files += 1
        def_lines = _definition_lines_for_file(fpath, full_sym, leaf_sym, index_dir=index_dir)
        try:
            rel = str(fpath.relative_to(base_dir)).replace("\\", "/")
        except ValueError:
            rel = str(fpath).replace("\\", "/")

        for line_no, snippet in file_hits:
            is_def = line_no in def_lines and (
                full_sym == leaf_sym
                or f"def {leaf_sym}" in snippet
                or f"class {leaf_sym}" in snippet
                or f"function {leaf_sym}" in snippet
                or leaf_sym in snippet
            )
            hits.append(RefHit(is_def=is_def, rel_path=rel, line_no=line_no, snippet=snippet))

    if not hits:
        msg = f"[frostbyte refs: {query} in {root.name or str(root)} (0 matches)]"
        return 0, msg, 0, len(msg.encode("utf-8")), 0

    # Definitions first, then references in stable path/line order
    hits.sort(key=lambda h: (0 if h.is_def else 1, h.rel_path, h.line_no))

    cap = max(1, limit)
    budget = max(512, max_bytes)
    header_probe = (
        f"[frostbyte refs: {query} in {root.name or str(root)} "
        f"({len(hits)}/{len(hits)} matches across {matched_files} files, ~999999 tokens saved)]"
    )
    footer_probe = f"\n… +{len(hits)} more matches omitted (use --limit or narrow path)"
    avail = budget - len(header_probe.encode("utf-8")) - len(footer_probe.encode("utf-8")) - 16

    shown_lines: list[str] = []
    running = 0
    for hit in hits[:cap]:
        tag = "[def]" if hit.is_def else "[ref]"
        row = f"{tag} {hit.rel_path}:{hit.line_no}|{hit.snippet}"
        row_b = len((row + "\n").encode("utf-8"))
        if shown_lines and running + row_b > avail:
            break
        shown_lines.append(row)
        running += row_b

    shown_count = len(shown_lines)
    omitted = len(hits) - shown_count
    est_saved = max(0, (matched_bytes - (running + len(header_probe.encode("utf-8")))) // 4)
    header = (
        f"[frostbyte refs: {query} in {root.name or str(root)} "
        f"({shown_count}/{len(hits)} matches across {matched_files} files, ~{est_saved} tokens saved)]"
    )
    parts = [header, *shown_lines]
    if omitted > 0:
        parts.append(f"… +{omitted} more matches omitted (use --limit or narrow path)")
    output = "\n".join(parts)
    return 0, output, matched_bytes, len(output.encode("utf-8")), len(hits)
