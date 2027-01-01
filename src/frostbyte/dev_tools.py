"""High-ROI developer intelligence tools: fb_diagnose, fb_impact, and fb_doc_drift."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import posixpath
import re
import subprocess
import time
from collections import Counter, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from .batch_tools import unwrap_windows_shell_wrapper
from .composite_tools import (
    _IgnoreMatcher,
    _ancestor_chain,
    _find_ignore_root,
    cap_utf8_bytes,
    is_vendored_or_backup_dir,
)
from .condenser import condense, strip_ansi, strip_clixml
from .context_store import ContextStore, archive_recovery_hint
from .refs import _iter_source_files, find_references
from .runner import (
    _TEST_RUNNER_CMD_RE,
    _build_shell_argv,
    _cleanup_temp_script,
    _extract_error_excerpt,
    _extract_verified_test_summary,
    _normalize_box_drawing_ascii,
    _prepare_shell_argv,
)
from .symbol_reader import FileSymbolIndex, SymbolEntry, build_index_from_bytes, get_or_build_index
from .thrash_guard import output_digest

# Error location extractors ordered from most specific to general
_LOC_PATTERNS: tuple[re.Pattern[str], ...] = (
    # MSBuild / dotnet: [1>]path\File.cs(123,45[,123,50]): error CS1002: ; expected [Proj.csproj]
    re.compile(
        r"^\s*(?:\d+>)?([A-Za-z]:[^(\r\n]+|[^(\s\r\n][^\r\n(]*?)\((\d+)(?:,\d+){0,3}\)\s*:\s*((?:fatal\s+)?error\b.*)$",
        re.IGNORECASE,
    ),
    # .NET stack trace: at Foo.Bar() in C:\path\File.cs:line 123
    re.compile(r"\bin\s+([A-Za-z]:[^:\r\n]+|[^\s:\r\n]+\.(?:cs|fs|vb)):line\s+(\d+)\b", re.IGNORECASE),
    # Python traceback: File "path/to/file.py", line 123, in func
    re.compile(r'^\s*File\s+"([^"]+)",\s+line\s+(\d+)(?:,\s*(.*))?$'),
    # Node / Jest / Vitest / V8 / TypeScript stack trace: at fn (src/app.ts:42:15) or at file:///.../app.js:42:15
    re.compile(
        r"\bat\s+(?:[^\r\n()]+?\s+)?\(?((?:file:///)?[A-Za-z]:[^:\r\n)]+|(?:file:///)?[^\s:()\r\n]+?\.(?:ts|tsx|js|jsx|mjs|cjs|mts|cts)):(\d+)(?::\d+)?\)?"
    ),
    # TypeScript tsc pretty mode: src/app.ts:42:15 - error TS2345: ...
    re.compile(
        r"^\s*([A-Za-z]:[^:\r\n]+|[^\s:\r\n]+?\.(?:ts|tsx|js|jsx|mts|cts)):(\d+)(?::\d+)?\s+-\s+((?:fatal\s+)?error\b.*)$",
        re.IGNORECASE,
    ),
    # Rust rustc arrow:   --> src/main.rs:42:13
    re.compile(r"^\s*-->\s+([A-Za-z]:[^:\r\n]+|[^\s:\r\n]+?\.rs):(\d+)(?::\d+)?\s*(.*)$"),
    # Rust panic: thread 'tests::foo' panicked at src/lib.rs:42:9:  or  panicked at 'msg', src/lib.rs:42:9
    re.compile(r"\bpanicked\s+at\s+(?:[^:\r\n]+,\s*)?([A-Za-z]:[^:\r\n]+|[^\s:\r\n]+?\.rs):(\d+)(?::\d+)?(?::\s*(.*))?$"),
    # gcc/clang/ruff/mypy/pytest/go/rust: path/file.ext:123:45: error: ...  or  tests/x.py:42: AssertionError
    re.compile(
        r"^\s*([A-Za-z]:[^:\r\n]+|[^\s:\r\n]+?\.(?:py|cs|c|cc|cpp|cxx|h|hh|hpp|hxx|ts|tsx|js|jsx|mjs|cjs|mts|cts|rs|go|java)):(\d+)(?::\d+)?\s*:\s*(.*)$"
    ),
)
_SEARCH_LOC_PATTERNS: frozenset[int] = frozenset({1, 3, 6})
_MSBUILD_PROJ_TRAILER_RE = re.compile(
    r"\[([^\[\]]+\.(?:csproj|vbproj|fsproj|vcxproj|props|targets))\]\s*$",
    re.IGNORECASE,
)
_MSBUILD_ERROR_LINE_RE = re.compile(
    r":\s*((?:fatal\s+)?error\b.*)$",
    re.IGNORECASE,
)
_MSBUILD_LEADING_PROJ_RE = re.compile(
    r"^\s*(?:\d+>)?([A-Za-z]:[^:\r\n]+?\.(?:csproj|vbproj|fsproj|vcxproj|props|targets)|[^\s:\r\n]+?\.(?:csproj|vbproj|fsproj|vcxproj|props|targets))\s*:\s*(?:fatal\s+)?error\b",
    re.IGNORECASE,
)
_QUOTED_REF_RE = re.compile(r"['\"]([^'\"]{2,260})['\"]")
_NUGET_PKG_RE = re.compile(r"\bpackage\s+([A-Za-z0-9_.-]+)", re.IGNORECASE)

_SKIP_EXTERNAL_LOC_RE = re.compile(
    r"(?:site-packages|dist-packages|[/\\]node_modules[/\\]|[/\\]\.venv[/\\]|[/\\]venv[/\\]|[/\\]Lib[/\\]|[/\\]_pytest[/\\]|[/\\]pluggy[/\\]|[/\\]usr[/\\]include|^node:internal)",
    re.IGNORECASE,
)

_GIT_DIFF_FILE_RE = re.compile(r"^\+\+\+\s+b/(.+)$")
_GIT_DIFF_HUNK_RE = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@")

_TEST_FILE_PATTERNS = (
    re.compile(r"^test_.+\.py$", re.IGNORECASE),
    re.compile(r"^.+_test\.py$", re.IGNORECASE),
    re.compile(r"^.+Tests?\.cs$", re.IGNORECASE),
    re.compile(r"^.+_test\.(?:c|cc|cpp|cxx|go|rs)$", re.IGNORECASE),
    re.compile(r"^test_.+\.(?:c|cc|cpp|cxx)$", re.IGNORECASE),
    re.compile(r"^.+\.(?:test|spec)\.(?:ts|tsx|js|jsx)$", re.IGNORECASE),
)

_DOC_TEST_CLAIM_RE = re.compile(r"\b(\d[\d,]*)\s+(?:tests?\s+passed|passed|tests?(?!\s+files?\b))\b", re.IGNORECASE)
_DOC_NET_VER_RE = re.compile(r"(?:^|[\s(`])(?:\.NET\s+|net)(\d+)(?:\.0)?\b", re.IGNORECASE)
_DOC_BACKTICK_PATH_RE = re.compile(
    r"`((?:src|plugin|scripts|tools|tests|docs)/[A-Za-z0-9_./-]+\.[A-Za-z0-9]+)`"
)
_CSPROJ_TFM_RE = re.compile(r"<TargetFrameworks?>([^<]+)</TargetFrameworks?>", re.IGNORECASE)


def _resolve_error_path(
    raw_path: str,
    base_dir: Path,
    extra_base_dirs: list[Path] | None = None,
) -> Path | None:
    cleaned = raw_path.strip().strip('"').strip("'")
    if cleaned.lower().startswith("file:///"):
        cleaned = cleaned[8:]
        if not (len(cleaned) >= 2 and cleaned[1] == ":"):
            cleaned = "/" + cleaned
    if not cleaned:
        return None
    p = Path(cleaned)
    for root_cand in (base_dir, *(extra_base_dirs or ())):
        try:
            cand = (root_cand / p).resolve()
            if cand.is_relative_to(base_dir.resolve()) and cand.is_file():
                return cand
        except (OSError, RuntimeError, ValueError):
            continue
    return None


_TRACEBACK_HEADER = "Traceback (most recent call last):"
_PYTEST_FRAME_RE = re.compile(r"^\s*(.+?\.pyw?):(\d+):\s*(.*)$", re.IGNORECASE)
_PYTEST_DIVIDER_RE = re.compile(r"^\s*(?:_\s+){3,}_\s*$", re.MULTILINE)


def _is_python_traceback_output(raw_text: str) -> bool:
    return _TRACEBACK_HEADER in raw_text or (
        bool(_PYTEST_DIVIDER_RE.search(raw_text)) and sum(
            bool(_LOC_PATTERNS[2].match(line) or _PYTEST_FRAME_RE.match(line))
            for line in raw_text.splitlines()
        ) > 1
    )


def _extract_error_locations_detailed(
    raw_text: str,
    *,
    base_dir: Path,
    max_locations: int = 6,
) -> tuple[list[tuple[Path, int, str]], set[int], int, str]:
    """Select local source locations, preferring the final traceback's inner frames."""
    found: dict[tuple[str, int], tuple[Path, int, str]] = {}
    frames: dict[tuple[str, int], int] = {}
    final_frames: dict[tuple[str, int], int] = {}
    is_trace = _is_python_traceback_output(raw_text)
    matched_line_indices: set[int] = set()
    lines = raw_text.splitlines()
    has_go_fail = ("--- FAIL:" in raw_text) or ("\nFAIL\t" in raw_text) or raw_text.startswith("FAIL\t")

    last_trace = max((i for i, line in enumerate(lines) if line.strip() == _TRACEBACK_HEADER), default=-1)
    for idx, ln in enumerate(lines):
        is_pytest_frame = is_trace and last_trace < 0 and bool(_PYTEST_FRAME_RE.match(ln))
        for pat_idx, pat in enumerate(_LOC_PATTERNS):
            if pat_idx == len(_LOC_PATTERNS) - 1 and is_pytest_frame:
                pat = _PYTEST_FRAME_RE
            m = pat.search(ln) if pat_idx in _SEARCH_LOC_PATTERNS else pat.match(ln)
            if not m:
                continue
            raw_p = m.group(1)
            try:
                lineno = int(m.group(2))
            except (TypeError, ValueError):
                continue
            if lineno <= 0:
                continue
            detail = (m.group(3) or "").strip() if m.lastindex and m.lastindex >= 3 else ""
            # Skip noisy non-error matches on generic `path:line: text` unless error-like
            if pat is _LOC_PATTERNS[-1] and detail:
                low = detail.lower()
                if low.startswith("warning:") or low.startswith("note:"):
                    break
                is_go_test_line = has_go_fail and raw_p.lower().endswith("_test.go")
                if not is_go_test_line and not any(
                    tok in low
                    for tok in (
                        "error", "fail", "assert", "exception", "traceback",
                        "undefined", "syntax", "typeerror", "valueerror", "keyerror",
                        "nameerror", "attributeerror", "importerror", "e ", "e1", "e2", "e3", "e4", "e5", "f4", "f8",
                    )
                ):
                    # Also accept pytest failure / --tb=short frame if followed by `E   ` within 8 lines
                    nxt_window = "\n".join(lines[idx + 1 : idx + 9])
                    if "E   " not in nxt_window and "AssertionError" not in nxt_window and "Error:" not in nxt_window:
                        break
            if _SKIP_EXTERNAL_LOC_RE.search(raw_p):
                break
            extra_bases: list[Path] = []
            m_proj = _MSBUILD_PROJ_TRAILER_RE.search(ln)
            if m_proj:
                proj_p = Path(m_proj.group(1).strip())
                if not proj_p.is_absolute():
                    proj_p = (base_dir / proj_p).resolve()
                if proj_p.parent.is_dir():
                    extra_bases.append(proj_p.parent)
            resolved = _resolve_error_path(raw_p, base_dir, extra_base_dirs=extra_bases)
            if resolved is None:
                break
            matched_line_indices.add(idx)
            key = (os.path.normcase(str(resolved)), lineno)
            item = (resolved, lineno, detail[:140])
            found.setdefault(key, item)
            if is_trace and (pat_idx == 2 or is_pytest_frame):
                frames[key] = idx
                if last_trace >= 0 and idx > last_trace:
                    final_frames[key] = idx
                found[key] = item
            break
    if frames:
        primary_frames = final_frames or frames
        ordered = sorted(primary_frames, key=primary_frames.__getitem__, reverse=True)
        ordered.extend(key for key in found if key not in primary_frames)
        label = "innermost-first" if len(primary_frames) > 1 else "top-down"
    else:
        ordered, label = list(found), "top-down"
    return [found[key] for key in ordered[:max_locations]], matched_line_indices, len(found), label


_PYTEST_FAILED_NODEID_RE = re.compile(
    r"^\s*(?:FAILED|ERROR)\s+([^\s:]+\.py)::([A-Za-z0-9_.:/\[\]-]+)(?:\s+-\s+(.*))?$"
)


def _is_test_file_path(path: Path) -> bool:
    name_low = path.name.lower()
    stem_low = path.stem.lower()
    if name_low.startswith("test_") or stem_low.endswith(("_test", ".test", ".spec")):
        return True
    return any(part.lower() in {"tests", "test", "__tests__"} for part in path.parts)


def _extract_pytest_failed_test_loc(
    raw_text: str,
    *,
    base_dir: Path,
    skip_paths: set[str],
) -> tuple[Path, int, str] | None:
    """Resolve at most one pytest ``FAILED path::test_name`` nodeid to its file/start line."""
    for ln in raw_text.splitlines():
        m = _PYTEST_FAILED_NODEID_RE.match(ln)
        if not m:
            continue
        raw_p, nodeid, detail = m.group(1), m.group(2), (m.group(3) or "").strip()
        resolved = _resolve_error_path(raw_p, base_dir)
        if resolved is None or os.path.normcase(str(resolved)) in skip_paths:
            continue
        clean_node = nodeid.split("[", 1)[0]
        parts = [p for p in clean_node.split("::") if p]
        if not parts:
            continue
        func_name = parts[-1]
        qual_suffix = ".".join(parts)
        try:
            raw_bytes = resolved.read_bytes()
            syms = build_index_from_bytes(str(resolved), raw_bytes).symbols
        except (OSError, ValueError, RecursionError):
            continue
        chosen = None
        for sym in syms:
            if sym.qualname == qual_suffix or sym.qualname.endswith(f".{qual_suffix}"):
                chosen = sym
                break
        if chosen is None:
            for sym in syms:
                if sym.name == func_name:
                    chosen = sym
                    break
        if chosen is not None and chosen.start_line > 0:
            note = f"FAILED {nodeid}" + (f" - {detail}" if detail else "")
            return (resolved, int(chosen.start_line), note[:140])
    return None
def _extract_error_locations_with_indices(
    raw_text: str,
    *,
    base_dir: Path,
    max_locations: int = 6,
) -> tuple[list[tuple[Path, int, str]], set[int]]:
    found, indices, _, _ = _extract_error_locations_detailed(
        raw_text, base_dir=base_dir, max_locations=max_locations,
    )
    return found, indices


def _extract_error_locations(
    raw_text: str,
    *,
    base_dir: Path,
    max_locations: int = 6,
) -> list[tuple[Path, int, str]]:
    """Extract unique repo-local (file, line, detail) tuples from compiler/test output."""
    found, _ = _extract_error_locations_with_indices(
        raw_text,
        base_dir=base_dir,
        max_locations=max_locations,
    )
    return found


def _extract_project_error_contexts(
    raw_text: str,
    *,
    base_dir: Path,
    skip_line_indices: set[int] | None = None,
    max_projects: int = 3,
) -> list[tuple[Path, list[str]]]:
    """Extract unique MSBuild project files (.csproj/.props/etc.) referenced on non-source error lines."""
    skip = skip_line_indices or set()
    by_key: dict[str, tuple[Path, list[str]]] = {}
    order: list[str] = []

    for idx, ln in enumerate(raw_text.splitlines()):
        if idx in skip:
            continue
        m_err = _MSBUILD_ERROR_LINE_RE.search(ln)
        if not m_err:
            continue
        raw_proj: str | None = None
        m_tr = _MSBUILD_PROJ_TRAILER_RE.search(ln)
        if m_tr:
            raw_proj = m_tr.group(1).strip()
        else:
            m_lead = _MSBUILD_LEADING_PROJ_RE.match(ln)
            if m_lead:
                raw_proj = m_lead.group(1).strip()
        if not raw_proj:
            continue
        resolved = _resolve_error_path(raw_proj, base_dir)
        if resolved is None:
            continue
        detail = _MSBUILD_PROJ_TRAILER_RE.sub("", m_err.group(1)).strip()[:160]
        key = str(resolved).lower()
        if key not in by_key:
            if len(order) >= max_projects:
                continue
            by_key[key] = (resolved, [detail] if detail else [])
            order.append(key)
        else:
            _, details = by_key[key]
            if detail and detail not in details and len(details) < 3:
                details.append(detail)
    return [by_key[k] for k in order]


def _render_project_error_slice(
    proj_path: Path,
    details: list[str],
    *,
    base_dir: Path,
    max_lines: int = 28,
) -> str:
    """Render a compact, line-numbered XML context slice of an MSBuild project file for project-level errors."""
    try:
        file_lines = proj_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return f"### {proj_path.name} (project-level error context)\n[error reading file: {exc}]"
    total = len(file_lines)
    if total == 0:
        return f"### {proj_path.name} (project-level error context)\n(empty file)"
    try:
        rel = proj_path.relative_to(base_dir).as_posix()
    except ValueError:
        rel = str(proj_path)

    # Collect match tokens from error details (e.g. missing DLL stem from CS0006, NuGet package name, etc.)
    joined_details = "\n".join(details)
    joined_low = joined_details.lower()
    tokens: set[str] = set()
    for m_q in _QUOTED_REF_RE.finditer(joined_details):
        val = m_q.group(1).strip()
        stem = Path(val.replace("\\", "/")).stem
        if len(stem) >= 3:
            tokens.add(stem.lower())
        name = Path(val.replace("\\", "/")).name
        if len(name) >= 4:
            tokens.add(name.lower())
    for m_pkg in _NUGET_PKG_RE.finditer(joined_details):
        pkg = m_pkg.group(1).strip().rstrip(".")
        if len(pkg) >= 3:
            tokens.add(pkg.lower())

    tag_hints: tuple[str, ...] = ()
    if any(code in joined_low for code in ("cs0006", "msb3245", "msb3277", "metadata file", "assembly")):
        tag_hints = ("<projectreference", "<reference", "<hintpath", "<assemblyname", "<outputpath")
    elif any(code in joined_low for code in ("nu1", "package", "restore")):
        tag_hints = ("<packagereference", "<targetframework", "<restore")
    elif any(code in joined_low for code in ("netsdk", "targetframework", "msb4019")):
        tag_hints = ("<project ", "<targetframework", "<outputtype", "<implicitusings", "<nullable")

    hit_lines: set[int] = set()
    for i, ln in enumerate(file_lines, start=1):
        low = ln.lower()
        if any(tok in low for tok in tokens) or (tag_hints and any(th in low for th in tag_hints)):
            hit_lines.add(i)

    if total <= max_lines:
        keep_indices = list(range(1, total + 1))
    else:
        keep_set: set[int] = set()
        for h in hit_lines:
            for k in range(max(1, h - 1), min(total, h + 1) + 1):
                keep_set.add(k)
        # Always include top <Project> and core framework/reference lines while under max_lines
        structural_tags = ("<project ", "<targetframework", "<outputtype", "<projectreference", "<packagereference", "<reference ")
        for i, ln in enumerate(file_lines, start=1):
            if len(keep_set) >= max_lines:
                break
            low = ln.lower()
            if i <= 3 or any(st in low for st in structural_tags):
                keep_set.add(i)
        if not keep_set:
            keep_indices = list(range(1, min(total, max_lines) + 1))
        else:
            keep_indices = sorted(keep_set)[:max_lines]

    rendered = [f"### {rel} (project-level error context, {total}L)"]
    prev_i: int | None = None
    for i in keep_indices:
        if prev_i is not None and i - prev_i > 1:
            rendered.append("    ...")
        prefix = ">>>" if i in hit_lines else "   "
        rendered.append(f"{prefix} {i}: {file_lines[i - 1]}")
        prev_i = i
    for d in details[:2]:
        rendered.append(f"    ^ {d}")
    return "\n".join(rendered)


def _enclosing_symbol_label(
    path: Path,
    lineno: int,
    *,
    index_dir: Path | None = None,
) -> str:
    """Return ' in <qualname>' for the innermost symbol enclosing lineno, or ''."""
    try:
        idx = get_or_build_index(path, index_dir=index_dir)
    except Exception:
        return ""
    best_name = ""
    best_span = 10**9
    for sym in idx.symbols:
        if sym.start_line <= lineno <= sym.end_line:
            span = sym.end_line - sym.start_line
            if span < best_span:
                best_span = span
                best_name = sym.qualname
    return f" in {best_name}" if best_name else ""


def _render_error_slice(
    path: Path,
    lineno: int,
    *,
    context_lines: int,
    base_dir: Path,
    index_dir: Path | None = None,
) -> str:
    try:
        file_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return f"### {path.name}:{lineno}\n[error reading file: {exc}]"
    total = len(file_lines)
    if total == 0:
        return f"### {path.name}:{lineno}\n(empty file)"
    start = max(1, lineno - context_lines)
    end = min(total, lineno + context_lines)
    try:
        rel = path.relative_to(base_dir).as_posix()
    except ValueError:
        rel = str(path)
    sym_lbl = _enclosing_symbol_label(path, lineno, index_dir=index_dir)
    rendered = [f"### {rel}:{start}-{end} (error at L{lineno}{sym_lbl} of {total})"]
    for i in range(start, end + 1):
        prefix = ">>>" if i == lineno else "   "
        rendered.append(f"{prefix} {i}: {file_lines[i - 1]}")
    return "\n".join(rendered)


def _enclosing_callable_symbol(symbols: tuple[SymbolEntry, ...], lineno: int) -> SymbolEntry | None:
    kinds = {"def", "async_def", "method", "function", "fn", "func"}
    return min(
        (s for s in symbols if s.kind in kinds and s.start_line <= lineno <= s.end_line),
        key=lambda s: s.end_line - s.start_line,
        default=None,
    )


def _render_merged_error_slices(
    locs: list[tuple[Path, int, str]],
    *,
    context_lines: int,
    base_dir: Path,
    max_bytes: int,
    used_bytes: int,
    index_dir: Path | None = None,
    expand_primary_symbol: bool = True,
    max_primary_symbol_lines: int = 80,
    stats: dict[str, Any] | None = None,
) -> tuple[list[str], int, bool]:
    """Merge overlapping error windows per file and render compact numbered slices."""
    by_file: dict[Path, list[tuple[int, str]]] = {}
    file_order: list[Path] = []
    for fpath, lineno, detail in locs:
        if fpath not in by_file:
            by_file[fpath] = []
            file_order.append(fpath)
        by_file[fpath].append((lineno, detail))

    blocks: list[str] = []
    blocks: list[str] = []
    used = used_bytes
    capped = False
    primary = (locs[0][0], locs[0][1]) if locs else None
    primary_test = (
        next(((p, ln) for p, ln, _ in locs if _is_test_file_path(p)), None)
        if primary and not _is_test_file_path(primary[0])
        else None
    )
    expanded_bytes_total = 0

    for fpath in file_order:
        entries = sorted(by_file[fpath], key=lambda item: item[0])
        try:
            before = fpath.stat()
            raw = fpath.read_bytes()
            after = fpath.stat()
            if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
                continue
            sig = f"sha256:{hashlib.sha256(raw).hexdigest()}"
            file_lines = raw.decode("utf-8-sig", errors="replace").splitlines()
        except OSError as exc:
            block = f"### {fpath.name}:{entries[0][0]}\n[error reading file: {exc}]"
            b_len = len(block.encode("utf-8", errors="replace"))
            if used + b_len + 64 > max_bytes:
                blocks.append("[... additional error slices omitted at byte cap]")
                capped = True
                break
            blocks.append(block)
            used += b_len
            continue

        total = len(file_lines)
        if total == 0:
            block = f"### {fpath.name}:{entries[0][0]}\n(empty file)"
            b_len = len(block.encode("utf-8", errors="replace"))
            if used + b_len + 64 > max_bytes:
                blocks.append("[... additional error slices omitted at byte cap]")
                capped = True
                break
            blocks.append(block)
            used += b_len
            continue

        try:
            rel = fpath.relative_to(base_dir).as_posix()
        except ValueError:
            rel = str(fpath)

        entries = [(line, detail) for line, detail in entries if line <= total]
        # Merge windows whose ranges overlap or touch
        groups: list[tuple[int, int, list[tuple[int, str]]]] = []
        for lineno, detail in entries:
            s = max(1, lineno - context_lines)
            e = min(total, lineno + context_lines)
            if groups and s <= groups[-1][1] + 1:
                prev_s, prev_e, prev_items = groups[-1]
                groups[-1] = (prev_s, max(prev_e, e), [*prev_items, (lineno, detail)])
            else:
                groups.append((s, e, [(lineno, detail)]))

        if primary and fpath == primary[0]:
            groups.sort(key=lambda group: not group[0] <= primary[1] <= group[1])
        for start, end, grp_items in groups:
            hit_lines = {ln for ln, _ in grp_items}
            full_body = False
            if len(grp_items) == 1:
                ln0, det0 = grp_items[0]
                sym_lbl = _enclosing_symbol_label(fpath, ln0, index_dir=index_dir)
                hdr = f"### {rel}:{start}-{end} (error at L{ln0}{sym_lbl} of {total})"
                rendered = [hdr]
                for i in range(start, end + 1):
                    prefix = ">>>" if i == ln0 else "   "
                    rendered.append(f"{prefix} {i}: {file_lines[i - 1]}")
                if det0:
                    rendered.append(f"    ^ {det0}")
            else:
                ln_list = ", ".join(f"L{ln}" for ln, _ in grp_items)
                sym_lbl = _enclosing_symbol_label(fpath, grp_items[0][0], index_dir=index_dir)
                hdr = f"### {rel}:{start}-{end} (errors at {ln_list}{sym_lbl} of {total})"
                rendered = [hdr]
                for i in range(start, end + 1):
                    prefix = ">>>" if i in hit_lines else "   "
                    rendered.append(f"{prefix} {i}: {file_lines[i - 1]}")
                for ln, det in grp_items:
                    if det:
                        rendered.append(f"    ^ L{ln}: {det}")
            block = "\n".join(rendered)
            is_primary_hit = bool(expand_primary_symbol and primary and primary[0] == fpath and primary[1] in hit_lines)
            is_test_hit = bool(expand_primary_symbol and primary_test and primary_test[0] == fpath and primary_test[1] in hit_lines)
            if is_primary_hit or is_test_hit:
                target_ln = primary[1] if is_primary_hit else primary_test[1]  # type: ignore[index]
                sym_line_cap = max_primary_symbol_lines if is_primary_hit else 45
                sym_byte_cap = min(3600, max(1600, max_bytes // 2)) if is_primary_hit else 1600
                try:
                    symbol = _enclosing_callable_symbol(build_index_from_bytes(str(fpath), raw).symbols, target_ln)
                except (ValueError, RecursionError):
                    symbol = None
                if symbol and 0 < symbol.end_line - symbol.start_line + 1 <= sym_line_cap:
                    lo, hi = min(start, symbol.start_line), max(end, symbol.end_line)
                    if 1 <= lo <= hi <= total:
                        err_lbl = (
                            f"error at L{target_ln}"
                            if len(hit_lines) <= 1
                            else f"errors at {', '.join(f'L{n}' for n in sorted(hit_lines))}"
                        )
                        kind_lbl = "full symbol body" if is_primary_hit else "failing test body"
                        expanded = "\n".join([
                            f"### {rel}:{lo}-{hi} ({err_lbl} in {symbol.qualname}, {kind_lbl} of {total})",
                            *(f"{'>>>' if i in hit_lines else '   '} {i}: {file_lines[i - 1]}" for i in range(lo, hi + 1)),
                            *(row for row in rendered[1:] if row.startswith("    ^")),
                        ])
                        size = len(expanded.encode("utf-8"))
                        combo_ok = is_primary_hit or (expanded_bytes_total + size <= 3200)
                        if used + size + 64 <= max_bytes and size <= sym_byte_cap and combo_ok:
                            block, start, end, full_body = expanded, lo, hi, True
                            expanded_bytes_total += size
            b_len = len(block.encode("utf-8", errors="replace"))
            if used + b_len + 64 > max_bytes:
                blocks.append("[... additional error slices omitted at byte cap]")
                capped = True
                break
            blocks.append(block)
            used += b_len + 1
            if stats is not None:
                stats["rendered_locs"] = stats.get("rendered_locs", 0) + len(grp_items)
                if full_body and is_primary_hit:
                    stats["primary_full_body"] = True
                if full_body and is_test_hit:
                    stats["test_full_body"] = True
                if b"\x00" not in raw and "\ufffd" not in block:
                    stats.setdefault("verified_slices", []).append((fpath, start, end, sig, block))
        if capped:
            break

    return blocks, used, capped

_DIAG_PWSH_WRAP_RE = re.compile(
    r"^\s*(?:powershell(?:\.exe)?|pwsh(?:\.exe)?)\s+"
    r"(?:-(?:NoProfile|NonInteractive|NoLogo|Sta|Mta|ExecutionPolicy\s+\S+|OutputFormat\s+\S+|WindowStyle\s+\S+)\s+)*"
    r"(?:-Command|-c)\s+(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_DIAG_CMD_WRAP_RE = re.compile(
    r"^\s*cmd(?:\.exe)?\s+(?:/[a-z]+\s+)*/c\s+(.+)$",
    re.IGNORECASE | re.DOTALL,
)
_DIAG_LEADING_QUOTED_EXE_RE = re.compile(r'^\s*"[^"]+"(?:\s|$)')
_DIAG_PS_SYNTAX_RE = re.compile(
    r"(?:^\s*\.\s+[\"']|\$env:|\$LASTEXITCODE|\$ErrorActionPreference|\b(?:Get|Set|Select|Where|Format|ForEach|Out|Write|Test|Resolve|Join|Split|Invoke|Import|Export|New|Remove|Copy|Move|Start|Stop)-[A-Z])",
    re.IGNORECASE,
)
_UNREPORTED_BUILD_FAILURE_RE = re.compile(
    r"(?m)(?:^|\r?\n)\s*(?:"
    r"ninja:\s+build\s+stopped:\s+subcommand\s+failed\b"
    r"|ninja\s+failed\s+with\s+exit\s+code\s+[1-9]\d*\b"
    r"|Build\s+FAILED\.\s*$"
    r"|make(?:\[\d+\])?:\s+\*\*\*[^\r\n]*\bError\s+[1-9]\d*\b"
    r"|CMake\s+Error\s+at\s+"
    r"|error:\s+could\s+not\s+compile\s+"
    r"|fatal\s+error:\s+[^\r\n]+"
    r")",
    re.IGNORECASE,
)


def _strip_outer_quotes_if_balanced(text: str) -> str:
    s = text.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        inner = s[1:-1]
        if s[0] == "'" and "'" not in inner:
            return inner.strip()
        if s[0] == '"' and '"' not in inner:
            return inner.strip()
    return s


def _prepare_diagnose_command(raw_cmd: str) -> tuple[list[str] | str, bool, Path | None]:
    """Prepare command for subprocess execution.

    On Windows, executes via PowerShell 5.1 (``_prepare_shell_argv``) so dot-sourced
    profiles (e.g. ESP-IDF ``. "C:\\Espressif\\..."``), ``;`` chaining, and
    ``$LASTEXITCODE`` propagation work reliably without false PASS exit codes or
    WinError 206 command-length limits.
    Explicit ``cmd /c`` or cmd-style ``&&``/``||`` commands without PowerShell
    syntax are routed to ``cmd.exe /c``.
    """
    if os.name != "nt":
        return raw_cmd, True, None

    m_cmd = _DIAG_CMD_WRAP_RE.match(raw_cmd)
    if m_cmd:
        inner_cmd = _strip_outer_quotes_if_balanced(m_cmd.group(1))
        argv, tmp_script = _prepare_shell_argv(inner_cmd, shell_mode="cmd")
        return argv, False, tmp_script

    m_ps = _DIAG_PWSH_WRAP_RE.match(raw_cmd)
    # Preserve cmd.exe compatibility for && / || chaining outside explicit PowerShell.
    if not m_ps and (" && " in raw_cmd or " || " in raw_cmd) and not _DIAG_PS_SYNTAX_RE.search(raw_cmd):
        argv, tmp_script = _prepare_shell_argv(raw_cmd, shell_mode="cmd")
        return argv, False, tmp_script

    eff_cmd = (
        _strip_outer_quotes_if_balanced(m_ps.group(1))
        if m_ps
        else unwrap_windows_shell_wrapper(raw_cmd)
    )
    if _DIAG_LEADING_QUOTED_EXE_RE.match(eff_cmd):
        eff_cmd = f"& {eff_cmd}"
    argv, tmp_script = _prepare_shell_argv(f"$ErrorActionPreference = 'Stop'\n{eff_cmd}", shell_mode="auto")
    return argv, False, tmp_script


def _detect_unreported_failure(output: str) -> bool:
    """Return True if output contains an unmistakable fatal build-tool failure line."""
    return bool(output and _UNREPORTED_BUILD_FAILURE_RE.search(output))


_DIAGNOSE_PASS_FULL_MAX_BYTES = 2048
_DIAGNOSE_PASS_FULL_MAX_LINES = 40


def format_diagnose_output(
    command: str,
    rc: int,
    combined: str,
    *,
    elapsed_ms: int = 0,
    base_dir: Path,
    context_lines: int = 8,
    head_lines: int = 0,
    tail_lines: int = 12,
    max_bytes: int = 8400,
    store: ContextStore | None = None,
    session_id: str | None = None,
    header_prefix: str = "fb_diagnose",
    index_dir: Path | None = None,
    telemetry: dict[str, Any] | None = None,
) -> tuple[str, bool]:
    """Condense command diagnostics, archive to FTS5, record test evidence, and auto-slice failing lines.

    Returns ``(formatted_text, passed)``.
    """
    if telemetry is not None:
        telemetry["verified_slices"] = []
    raw_cmd = str(command or "").strip()
    ctx = max(1, min(20, int(context_lines)))
    cleaned = _normalize_box_drawing_ascii(strip_clixml(strip_ansi(combined or ""))).strip()

    source_note = ""
    idx = None
    if store is not None and cleaned:
        try:
            idx = store.index_text(
                f"diagnose:{raw_cmd[:60]}",
                cleaned,
                source_type="log",
            )
            source_note = f" | source_id={idx.source_id}"
        except Exception:
            source_note = ""

    raw_bytes = len(cleaned.encode("utf-8", errors="replace"))
    detected_failure = rc == 0 and _detect_unreported_failure(cleaned)
    passed = rc == 0 and not detected_failure
    if _TEST_RUNNER_CMD_RE.search(raw_cmd):
        try:
            from . import collab_blackboard

            eff_sid = (session_id or "").strip() or collab_blackboard.find_latest_session_for_workspace(base_dir)
            if eff_sid:
                eff_rc = 0 if passed else (rc if rc != 0 else 1)
                collab_blackboard.record_test_evidence(
                    eff_sid,
                    command=raw_cmd[:180],
                    summary=_extract_verified_test_summary(eff_rc, cleaned),
                    exit_code=eff_rc,
                    error_excerpt=_extract_error_excerpt(eff_rc, cleaned),
                )
        except Exception:
            pass
    if passed:
        status = "PASS"
    elif detected_failure:
        status = "FAIL(rc=0, detected-error)"
    else:
        status = f"FAIL(rc={rc})"
    header = f"[{header_prefix} {status} | {elapsed_ms}ms | raw={raw_bytes:,} B{source_note}]\ncmd: {raw_cmd}"

    if passed:
        if not cleaned:
            body_lines = ["(no output)"]
        else:
            all_lines = cleaned.splitlines()
            header_bytes = len(header.encode("utf-8", errors="replace"))
            pass_full_cap = min(_DIAGNOSE_PASS_FULL_MAX_BYTES, max(0, max_bytes - header_bytes - 4))
            if raw_bytes <= pass_full_cap and len(all_lines) <= _DIAGNOSE_PASS_FULL_MAX_LINES:
                body_lines = all_lines
            else:
                eff_head = max(0, min(100, int(head_lines)))
                eff_tail = max(1, min(200, int(tail_lines)))
                if len(all_lines) > eff_head + eff_tail:
                    omitted = len(all_lines) - eff_head - eff_tail
                    hint = (
                        f"source_id={idx.source_id} or pass head_lines/tail_lines"
                        if idx is not None
                        else "pass head_lines/tail_lines"
                    )
                    pos_label = "middle" if eff_head > 0 else "earlier"
                    marker = f"... ({omitted} {pos_label} line(s) omitted; {hint})"
                    body_lines = (
                        [*all_lines[:eff_head], marker, *all_lines[-eff_tail:]]
                        if eff_head > 0
                        else [marker, *all_lines[-eff_tail:]]
                    )
                else:
                    body_lines = all_lines
        rendered = cap_utf8_bytes(f"{header}\n\n" + "\n".join(body_lines), max_bytes=max_bytes)
        if telemetry is not None:
            telemetry["raw_bytes"] = raw_bytes
            telemetry["out_bytes"] = len(rendered.encode("utf-8", errors="replace"))
            telemetry["exit_code"] = 0
            telemetry["passed"] = True
        return rendered, True

    # Condense diagnostics into ~45% of budget, reserve remainder for auto-sliced source code
    diag_budget = min(max(1200, int(max_bytes * 0.45)), max(1, max_bytes // 2))
    cond = condense(cleaned, max_bytes=diag_budget)
    locs, matched_src_lines, total_locs, order = _extract_error_locations_detailed(
        cleaned,
        base_dir=base_dir,
        max_locations=6,
    )
    if not any(_is_test_file_path(p) for p, _, _ in locs):
        extra_test_loc = _extract_pytest_failed_test_loc(
            cleaned,
            base_dir=base_dir,
            skip_paths={os.path.normcase(str(p)) for p, _, _ in locs},
        )
        if extra_test_loc is not None:
            locs.append(extra_test_loc)
            total_locs += 1
    proj_contexts = _extract_project_error_contexts(
        cleaned,
        base_dir=base_dir,
        skip_line_indices=matched_src_lines,
        max_projects=3,
    )

    parts = [header]
    if idx is not None and cond.condensed:
        parts.append(archive_recovery_hint(idx, cleaned, preview=cond.text))
    diag_text = cap_utf8_bytes(cond.text, max_bytes=diag_budget) if locs or proj_contexts else cond.text
    parts.append("\n## Diagnostics\n" + diag_text)
    slice_stats: dict[str, Any] = {}
    if locs or proj_contexts:
        if locs and proj_contexts:
            parts.append(
                f"\n## Auto-Sliced Error Context ({len(locs)} location(s), ±{ctx} lines; "
                f"{len(proj_contexts)} project file(s))"
            )
        elif locs:
            parts.append(f"\n## Auto-Sliced Error Context ({len(locs)} location(s), ±{ctx} lines)")
        else:
            parts.append(f"\n## Auto-Sliced Error Context ({len(proj_contexts)} project-level file(s))")
        used = len("\n".join(parts).encode("utf-8", errors="replace")) + (120 if locs else 0)
        slice_blocks, used, capped = _render_merged_error_slices(
            locs,
            context_lines=ctx,
            base_dir=base_dir,
            max_bytes=max_bytes,
            used_bytes=used,
            index_dir=index_dir,
            stats=slice_stats,
        )
        if locs:
            shown = slice_stats.get("rendered_locs", 0)
            full_body = "yes" if slice_stats.get("primary_full_body") else "no"
            parts.append(f"[trace-ledger: shown {shown}/{total_locs} location(s), order={order}, full_body={full_body}, omitted={total_locs - shown}]")
        parts.extend(slice_blocks)
        if not capped:
            for proj_path, proj_details in proj_contexts:
                block = _render_project_error_slice(
                    proj_path,
                    proj_details,
                    base_dir=base_dir,
                )
                b_len = len(block.encode("utf-8", errors="replace"))
                if used + b_len + 64 > max_bytes:
                    parts.append("[... additional project error slices omitted at byte cap]")
                    break
                parts.append(block)
                used += b_len
    else:
        parts.append("\n## Auto-Sliced Error Context\n(no local file:line error locations parsed from output)")

    rendered = cap_utf8_bytes("\n".join(parts), max_bytes=max_bytes)
    if telemetry is not None:
        telemetry["verified_slices"] = [s for s in slice_stats.get("verified_slices", []) if f"\n{s[4]}\n" in f"\n{rendered}\n"]
        telemetry["raw_bytes"] = raw_bytes
        telemetry["out_bytes"] = len(rendered.encode("utf-8", errors="replace"))
        telemetry["exit_code"] = rc if rc != 0 else 1
        telemetry["passed"] = False
    return rendered, False


def diagnose_command(
    command: str,
    *,
    cwd: str | None = None,
    context_lines: int = 8,
    head_lines: int = 0,
    tail_lines: int = 12,
    timeout_ms: int = 120_000,
    max_bytes: int = 8400,
    store: ContextStore | None = None,
    session_id: str | None = None,
    telemetry: dict[str, Any] | None = None,
) -> str:
    """Run a build/test command, condense errors, and auto-bundle code slices around failing lines."""
    if telemetry is not None:
        telemetry["verified_slices"] = []
    raw_cmd = str(command or "").strip()
    if not raw_cmd:
        return "[frostbyte diagnose: empty command]"

    base_dir = Path(cwd).resolve() if cwd else Path.cwd().resolve()
    if not base_dir.is_dir():
        return f"[frostbyte diagnose: directory not found: {base_dir}]"

    timeout_s = max(1.0, min(300.0, float(timeout_ms) / 1000.0))
    run_arg, use_shell, tmp_script = _prepare_diagnose_command(raw_cmd)

    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            run_arg,
            shell=use_shell,
            cwd=str(base_dir),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
        rc = proc.returncode
        combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    except subprocess.TimeoutExpired as exc:
        rc = 124
        p_out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        p_err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        partial = (p_out + ("\n" + p_err if p_err else "")).strip()
        head = f"TIMEOUT after {timeout_s:.1f}s (pass timeout_ms up to 300000 for longer builds/tests)"
        combined = f"{head}\n{partial}" if partial else head
    except Exception as exc:
        rc = 1
        combined = f"ERROR: {exc}"
    finally:
        _cleanup_temp_script(tmp_script)
    elapsed_ms = int((time.perf_counter() - t0) * 1000)

    if telemetry is not None:
        try:
            telemetry["raw_output_hash"] = output_digest(combined)
        except Exception:
            pass

    out, _ = format_diagnose_output(
        raw_cmd,
        rc,
        combined,
        elapsed_ms=elapsed_ms,
        base_dir=base_dir,
        context_lines=context_lines,
        head_lines=head_lines,
        tail_lines=tail_lines,
        max_bytes=max_bytes,
        store=store,
        session_id=session_id,
        telemetry=telemetry,
    )
    return out


def _git_changed_file_hunks(
    root: Path,
) -> tuple[dict[str, list[int]], dict[str, list[int]], str | None]:
    """Return (new_lines_map, old_deleted_lines_map, err) from git diff HEAD (or unstaged diff)."""
    for args in (["git", "diff", "-U0", "HEAD"], ["git", "diff", "-U0"]):
        try:
            proc = subprocess.run(
                args,
                cwd=str(root),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {}, {}, f"git diff unavailable: {exc}"
        if proc.returncode == 0:
            new_changed: dict[str, list[int]] = {}
            old_changed: dict[str, list[int]] = {}
            cur_file: str | None = None
            for ln in (proc.stdout or "").splitlines():
                mf = _GIT_DIFF_FILE_RE.match(ln)
                if mf:
                    cur_file = mf.group(1).strip().replace("\\", "/")
                    new_changed.setdefault(cur_file, [])
                    old_changed.setdefault(cur_file, [])
                    continue
                mh = _GIT_DIFF_HUNK_RE.match(ln)
                if mh and cur_file is not None:
                    old_start = int(mh.group(1))
                    old_count = int(mh.group(2)) if mh.group(2) is not None else 1
                    new_start = int(mh.group(3))
                    new_count = int(mh.group(4)) if mh.group(4) is not None else 1
                    if new_count > 0:
                        new_changed[cur_file].extend(range(new_start, new_start + min(new_count, 200)))
                    if old_count > 0:
                        old_changed[cur_file].extend(range(old_start, old_start + min(old_count, 200)))
            return new_changed, old_changed, None
    return {}, {}, "git diff failed (not a git repository or no commits)"


def _git_changed_file_lines(root: Path) -> tuple[dict[str, list[int]], str | None]:
    """Return {rel_path: [changed_line_numbers]} from git diff HEAD (or unstaged diff)."""
    new_map, old_map, err = _git_changed_file_hunks(root)
    if err:
        return {}, err
    merged: dict[str, list[int]] = {}
    for rel in set(new_map.keys()) | set(old_map.keys()):
        lines = list(new_map.get(rel, []))
        if not lines and old_map.get(rel):
            lines = [max(1, old_map[rel][0])]
        merged[rel] = lines
    return merged, None


def _parse_name_status_z(raw: str) -> list[tuple[str, str, str | None]]:
    """Parse NUL-delimited `git diff -M --name-status -z` output into [(status, old_rel, new_rel)]."""
    tokens = [t for t in raw.split("\x00") if t]
    out: list[tuple[str, str, str | None]] = []
    i = 0
    while i < len(tokens):
        code = tokens[i]
        i += 1
        kind = code[:1].upper()
        if kind in {"R", "C"} and i + 1 < len(tokens):
            old_p = tokens[i].replace("\\", "/")
            new_p = tokens[i + 1].replace("\\", "/")
            i += 2
            out.append((kind, old_p, new_p))
        elif i < len(tokens):
            p = tokens[i].replace("\\", "/")
            i += 1
            out.append((kind, p, None))
    return out


def _git_name_status_changes(root: Path) -> list[tuple[str, str, str | None]]:
    """Return combined HEAD->worktree and staged D/R file changes via `git diff -M --name-status -z`."""
    entries: list[tuple[str, str, str | None]] = []
    seen_old: set[str] = set()
    for args in (
        ["git", "diff", "-M", "--name-status", "-z", "HEAD"],
        ["git", "diff", "--cached", "-M", "--name-status", "-z", "HEAD"],
    ):
        try:
            proc = subprocess.run(
                args,
                cwd=str(root),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode != 0:
            continue
        is_cached = "--cached" in args
        for kind, old_p, new_p in _parse_name_status_z(proc.stdout or ""):
            if is_cached and (kind not in {"D", "R"} or old_p in seen_old):
                continue
            if old_p in seen_old:
                continue
            seen_old.add(old_p)
            entries.append((kind, old_p, new_p))
    return entries


def _git_show_head_bytes(root: Path, rel_path: str, *, max_bytes: int = 5_000_000) -> bytes | None:
    """Read raw UTF-8/text bytes of `HEAD:<rel_path>` without writing temp files."""
    try:
        proc = subprocess.run(
            ["git", "show", f"HEAD:{rel_path}"],
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    raw = proc.stdout
    if len(raw) > max_bytes or b"\x00" in raw[:1024]:
        return None
    return raw


_GENERIC_SINGLE_RENAME_SYMS = frozenset({"main", "run", "init", "setup", "test", "helper", "utils", "config"})
_GENERIC_MODULE_STEMS = frozenset({"__init__", "index", "main", "mod", "lib", "types", "utils", "common", "base"})
_NON_PY_IMPORT_LINE_RE = re.compile(
    r"^\s*(?:import\b|export\s+\{[^}]*\}\s+from\b|from\b|using\b|use\b|#include\b)|\brequire\s*\(",
)


@dataclass(frozen=True)
class _DeletedSymbolItem:
    qualname: str
    kind: str
    old_rel: str
    reason: str
    exclude_self_rel: bool = False


def _comparable_symbol_map(idx: FileSymbolIndex) -> dict[str, SymbolEntry]:
    """Return comparable non-container/non-dunder symbols keyed by qualname."""
    out: dict[str, SymbolEntry] = {}
    if idx.lang == "text":
        return out
    for sym in idx.symbols:
        if sym.kind in {"namespace", "top_level"}:
            continue
        if len(sym.name) < 2:
            continue
        if "." in sym.qualname and sym.name.startswith("__") and sym.name.endswith("__"):
            continue
        out.setdefault(sym.qualname, sym)
    return out

_TRIVIAL_BODY_LINES = frozenset(
    {
        "pass",
        "...",
        "return",
        "return none",
        "return true",
        "return false",
        "return 0",
        "return 1",
        "return ''",
        'return ""',
        "return []",
        "return {}",
        "return;",
        "return null;",
        "return true;",
        "return false;",
        "return 0;",
        "return 1;",
    }
)


def _normalized_code_lines(
    text: str,
    start_line: int = 1,
    end_line: int | None = None,
) -> list[str]:
    """Return stripped non-empty, non-comment code lines in 1-based [start_line, end_line]."""
    lines = text.splitlines()
    lo = max(0, start_line - 1)
    hi = len(lines) if end_line is None else min(len(lines), end_line)
    out: list[str] = []
    for raw_ln in lines[lo:hi]:
        s = raw_ln.strip()
        if not s:
            continue
        if s.startswith(("#", "//", "/*", "*", "*/")):
            continue
        out.append(re.sub(r"\s+", " ", s))
    return out


def _symbol_body_lines(text: str, sym: SymbolEntry) -> list[str]:
    """Extract normalized body lines of `sym`, excluding decorator and signature header lines."""
    lines = _normalized_code_lines(text, sym.start_line, sym.end_line)
    if not lines:
        return []
    idx = 0
    while idx < len(lines) and lines[idx].startswith("@"):
        idx += 1
    if idx >= len(lines):
        return []
    if len(lines) - idx == 1:
        single = lines[idx]
        for sep in (":", "{"):
            if sep in single:
                tail = single.split(sep, 1)[1].strip().rstrip("}").strip()
                return [tail] if tail else []
        return []
    hdr_end = idx
    while hdr_end < len(lines) - 1:
        cur = lines[hdr_end]
        if cur.endswith(":") or cur.endswith("{"):
            break
        hdr_end += 1
    return lines[hdr_end + 1 :]


def _match_unpaired_renames(
    root: Path,
    deleted_files: list[str],
    candidate_new_files: list[str],
    head_indices: dict[str, FileSymbolIndex],
    head_raw_bytes: dict[str, bytes] | None = None,
    *,
    index_dir: Path | None = None,
) -> tuple[list[tuple[str, str]], set[str], set[str]]:
    """Pair deleted files with added/untracked same-ext files backed by exact hash or content+body similarity."""
    raw_old_map = head_raw_bytes or {}
    new_info: dict[str, tuple[str, dict[str, SymbolEntry], str, str]] = {}
    for new_rel in candidate_new_files:
        fpath = root / new_rel
        if not fpath.is_file():
            continue
        try:
            raw = fpath.read_bytes()
        except OSError:
            continue
        if not raw or b"\x00" in raw[:1024]:
            continue
        try:
            idx = get_or_build_index(fpath, index_dir=index_dir)
        except (OSError, ValueError):
            continue
        sym_map = _comparable_symbol_map(idx)
        new_text = raw.decode("utf-8", errors="replace")
        new_info[new_rel] = (hashlib.sha256(raw).hexdigest(), sym_map, fpath.suffix.lower(), new_text)

    renames: list[tuple[str, str]] = []
    paired_old: set[str] = set()
    paired_new: set[str] = set()
    for old_rel in deleted_files:
        old_idx = head_indices.get(old_rel)
        if old_idx is None:
            continue
        old_ext = Path(old_rel).suffix.lower()
        old_sym_map = _comparable_symbol_map(old_idx)
        old_syms = set(old_sym_map.keys())
        old_raw = raw_old_map.get(old_rel)
        old_text = old_raw.decode("utf-8", errors="replace") if old_raw else ""
        old_file_cnt = Counter(_normalized_code_lines(old_text)) if old_text else Counter()
        old_file_total = sum(old_file_cnt.values())
        best: tuple[float, str] | None = None
        for new_rel, (new_sha, new_sym_map, new_ext, new_text) in new_info.items():
            if new_rel == old_rel or new_rel in paired_new or new_ext != old_ext:
                continue
            if new_sha == old_idx.sha256:
                best = (2.0, new_rel)
                break
            if not old_text or not new_text or not old_syms or not new_sym_map:
                continue
            shared = old_syms & set(new_sym_map.keys())
            if not shared:
                continue
            sym_ratio = len(shared) / max(1, len(old_syms))
            if sym_ratio < 0.5:
                continue
            if len(shared) == 1:
                only_leaf = next(iter(shared)).rsplit(".", 1)[-1].lower()
                if len(only_leaf) < 4 or only_leaf in _GENERIC_SINGLE_RENAME_SYMS:
                    continue

            # Require actual body/content similarity so name-only overlap never hides deleted symbols.
            old_body_cnt: Counter[str] = Counter()
            new_body_cnt: Counter[str] = Counter()
            for q in shared:
                old_body_cnt.update(_symbol_body_lines(old_text, old_sym_map[q]))
                new_body_cnt.update(_symbol_body_lines(new_text, new_sym_map[q]))
            old_body_total = sum(old_body_cnt.values())
            new_body_total = sum(new_body_cnt.values())
            if old_body_total <= 0 or new_body_total <= 0:
                continue
            body_overlap = old_body_cnt & new_body_cnt
            matched_body = sum(body_overlap.values())
            body_ratio = matched_body / max(old_body_total, new_body_total)
            if body_ratio < 0.6:
                continue
            if matched_body == 1:
                only_line = next(iter(body_overlap.keys())).lower()
                if only_line in _TRIVIAL_BODY_LINES:
                    continue

            new_file_cnt = Counter(_normalized_code_lines(new_text))
            new_file_total = sum(new_file_cnt.values())
            if old_file_total <= 0 or new_file_total <= 0:
                continue
            matched_file = sum((old_file_cnt & new_file_cnt).values())
            if matched_file < 2:
                continue
            if matched_file / min(old_file_total, new_file_total) < 0.6:
                continue
            if matched_file / max(old_file_total, new_file_total) < 0.4:
                continue

            score = 0.5 * sym_ratio + 0.5 * body_ratio
            if best is None or score > best[0]:
                best = (score, new_rel)
        if best is not None:
            renames.append((old_rel, best[1]))
            paired_old.add(old_rel)
            paired_new.add(best[1])
    return renames, paired_old, paired_new


@dataclass
class _PyScope:
    start_line: int
    end_line: int
    kind: str  # "fn" | "lambda" | "comp" | "class"
    local_shadows: set[str]
    from_bindings: dict[str, list[tuple[str, int, str]]]
    module_aliases: dict[str, list[tuple[str, int]]]
    wildcard_imports: list[tuple[str, int]]


@dataclass
class _PyFileContext:
    import_froms: list[tuple[int, int, str, int, set[str]]]
    imports: list[tuple[int, int, list[tuple[str, str]]]]
    from_bindings: dict[str, list[tuple[str, int, str]]]
    wildcard_imports: list[tuple[str, int]]
    module_aliases: dict[str, list[tuple[str, int]]]
    imported_modules: set[str]
    top_level_defs: set[str]
    top_level_rebound: set[str]
    var_types: dict[str, set[str]]
    calls_by_line: dict[int, list[tuple[str, str | None, bool]]]
    scopes: list[_PyScope]


def _dotted_attr_name(node: ast.AST) -> str | None:
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        parts.reverse()
        return ".".join(parts)
    return None


def _py_collect_target_names(node: ast.AST | None, out: set[str]) -> None:
    if node is None:
        return
    if isinstance(node, ast.Name):
        out.add(node.id)
    elif isinstance(node, (ast.Tuple, ast.List)):
        for el in node.elts:
            _py_collect_target_names(el, out)
    elif isinstance(node, ast.Starred):
        _py_collect_target_names(node.value, out)


def _py_collect_args_names(args: ast.arguments, out: set[str]) -> None:
    for arg in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs):
        out.add(arg.arg)
    if args.vararg:
        out.add(args.vararg.arg)
    if args.kwarg:
        out.add(args.kwarg.arg)


def _build_py_file_context(text: str) -> _PyFileContext | None:
    try:
        tree = ast.parse(text.removeprefix("\ufeff"))
    except SyntaxError:
        return None
    import_froms: list[tuple[int, int, str, int, set[str]]] = []
    imports: list[tuple[int, int, list[tuple[str, str]]]] = []
    from_bindings: dict[str, list[tuple[str, int, str]]] = {}
    wildcard_imports: list[tuple[str, int]] = []
    module_aliases: dict[str, list[tuple[str, int]]] = {}
    imported_modules: set[str] = set()
    top_level_defs: set[str] = set()
    top_level_rebound: set[str] = set()
    var_types: dict[str, set[str]] = {}
    calls_by_line: dict[int, list[tuple[str, str | None, bool]]] = {}
    scopes: list[_PyScope] = []

    def _ann_type_names(node: ast.AST | None) -> set[str]:
        if node is None:
            return set()
        if isinstance(node, ast.Name):
            return {node.id}
        if isinstance(node, ast.Attribute):
            dotted = _dotted_attr_name(node)
            return {dotted} if dotted else {node.attr}
        if isinstance(node, ast.Subscript):
            return _ann_type_names(node.value) | _ann_type_names(node.slice)
        if isinstance(node, ast.BinOp):
            return _ann_type_names(node.left) | _ann_type_names(node.right)
        if isinstance(node, ast.Tuple):
            res: set[str] = set()
            for el in node.elts:
                res |= _ann_type_names(el)
            return res
        return set()

    def _record_import_from(
        node: ast.ImportFrom,
        fb_map: dict[str, list[tuple[str, int, str]]],
        ma_map: dict[str, list[tuple[str, int]]],
        wc_list: list[tuple[str, int]],
    ) -> None:
        s_ln = getattr(node, "lineno", 0)
        e_ln = getattr(node, "end_lineno", s_ln) or s_ln
        mod = node.module or ""
        lvl = int(node.level or 0)
        names = {a.name for a in node.names}
        import_froms.append((s_ln, e_ln, mod, lvl, names))
        for a in node.names:
            if a.name == "*":
                wc_list.append((mod, lvl))
                continue
            alias_name = a.asname or a.name
            fb_map.setdefault(alias_name, []).append((mod, lvl, a.name))
            full_target = f"{mod}.{a.name}" if mod else a.name
            ma_map.setdefault(alias_name, []).append((full_target, lvl))

    def _record_import(
        node: ast.Import,
        ma_map: dict[str, list[tuple[str, int]]],
        record_mod_set: bool,
    ) -> None:
        s_ln = getattr(node, "lineno", 0)
        e_ln = getattr(node, "end_lineno", s_ln) or s_ln
        pairs: list[tuple[str, str]] = []
        for a in node.names:
            if record_mod_set:
                imported_modules.add(a.name)
            alias_name = a.asname or a.name.split(".")[0]
            pairs.append((a.name, alias_name))
            ma_map.setdefault(alias_name, []).append((a.name, 0))
        imports.append((s_ln, e_ln, pairs))

    def _record_decorators(decorators: list[ast.expr], fallback_ln: int) -> None:
        for dec in decorators:
            d_ln = getattr(dec, "lineno", fallback_ln)
            if isinstance(dec, ast.Name):
                calls_by_line.setdefault(d_ln, []).append((dec.id, None, False))
            elif isinstance(dec, ast.Attribute):
                recv_d = _dotted_attr_name(dec.value)
                if recv_d:
                    calls_by_line.setdefault(d_ln, []).append((dec.attr, recv_d, False))

    def _scan_scope(
        nodes: list[ast.AST],
        *,
        shadows: set[str],
        fb_map: dict[str, list[tuple[str, int, str]]],
        ma_map: dict[str, list[tuple[str, int]]],
        wc_list: list[tuple[str, int]],
        is_module: bool,
        globals_decl: set[str] | None = None,
    ) -> None:
        for node in nodes:
            if isinstance(node, ast.ImportFrom):
                _record_import_from(node, fb_map, ma_map, wc_list)
                continue
            if isinstance(node, ast.Import):
                _record_import(node, ma_map, record_mod_set=is_module)
                continue
            if isinstance(node, ast.Global):
                if globals_decl is not None:
                    globals_decl.update(node.names)
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                shadows.add(node.name)
                if is_module:
                    top_level_defs.add(node.name)
                s_ln = getattr(node, "lineno", 0)
                e_ln = getattr(node, "end_lineno", s_ln) or s_ln
                _record_decorators(node.decorator_list, s_ln)
                for dec in node.decorator_list:
                    _scan_scope([dec], shadows=shadows, fb_map=fb_map, ma_map=ma_map, wc_list=wc_list, is_module=is_module, globals_decl=globals_decl)
                for arg in list(node.args.posonlyargs) + list(node.args.args) + list(node.args.kwonlyargs):
                    tnames = _ann_type_names(arg.annotation)
                    if tnames:
                        var_types.setdefault(arg.arg, set()).update(tnames)
                for d_expr in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                    _scan_scope([d_expr], shadows=shadows, fb_map=fb_map, ma_map=ma_map, wc_list=wc_list, is_module=is_module, globals_decl=globals_decl)
                fn_shadows: set[str] = set()
                _py_collect_args_names(node.args, fn_shadows)
                fn_fb: dict[str, list[tuple[str, int, str]]] = {}
                fn_ma: dict[str, list[tuple[str, int]]] = {}
                fn_wc: list[tuple[str, int]] = []
                fn_globals: set[str] = set()
                _scan_scope(node.body, shadows=fn_shadows, fb_map=fn_fb, ma_map=fn_ma, wc_list=fn_wc, is_module=False, globals_decl=fn_globals)
                for g_name in fn_globals:
                    if g_name in fn_shadows:
                        top_level_rebound.add(g_name)
                scopes.append(_PyScope(s_ln, e_ln, "fn", fn_shadows, fn_fb, fn_ma, fn_wc))
                continue
            if isinstance(node, ast.ClassDef):
                shadows.add(node.name)
                if is_module:
                    top_level_defs.add(node.name)
                s_ln = getattr(node, "lineno", 0)
                e_ln = getattr(node, "end_lineno", s_ln) or s_ln
                _record_decorators(node.decorator_list, s_ln)
                for extra in list(node.decorator_list) + list(node.bases) + [kw.value for kw in node.keywords]:
                    _scan_scope([extra], shadows=shadows, fb_map=fb_map, ma_map=ma_map, wc_list=wc_list, is_module=is_module, globals_decl=globals_decl)
                cls_shadows: set[str] = set()
                cls_fb: dict[str, list[tuple[str, int, str]]] = {}
                cls_ma: dict[str, list[tuple[str, int]]] = {}
                cls_wc: list[tuple[str, int]] = []
                _scan_scope(node.body, shadows=cls_shadows, fb_map=cls_fb, ma_map=cls_ma, wc_list=cls_wc, is_module=False)
                scopes.append(_PyScope(s_ln, e_ln, "class", cls_shadows, cls_fb, cls_ma, cls_wc))
                continue
            if isinstance(node, ast.Lambda):
                s_ln = getattr(node, "lineno", 0)
                e_ln = getattr(node, "end_lineno", s_ln) or s_ln
                lam_shadows: set[str] = set()
                _py_collect_args_names(node.args, lam_shadows)
                for d_expr in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                    _scan_scope([d_expr], shadows=shadows, fb_map=fb_map, ma_map=ma_map, wc_list=wc_list, is_module=is_module, globals_decl=globals_decl)
                _scan_scope([node.body], shadows=lam_shadows, fb_map={}, ma_map={}, wc_list=[], is_module=False)
                scopes.append(_PyScope(s_ln, e_ln, "lambda", lam_shadows, {}, {}, []))
                continue
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                s_ln = getattr(node, "lineno", 0)
                e_ln = getattr(node, "end_lineno", s_ln) or s_ln
                comp_shadows: set[str] = set()
                for gen in node.generators:
                    _py_collect_target_names(gen.target, comp_shadows)
                children = list(ast.iter_child_nodes(node))
                # NamedExpr inside comprehensions binds in the enclosing non-comp scope.
                for ch in ast.walk(node):
                    if isinstance(ch, ast.NamedExpr):
                        _py_collect_target_names(ch.target, shadows)
                _scan_scope(children, shadows=comp_shadows, fb_map={}, ma_map={}, wc_list=[], is_module=False)
                scopes.append(_PyScope(s_ln, e_ln, "comp", comp_shadows, {}, {}, []))
                continue
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                shadows.add(node.id)
            elif isinstance(node, ast.ExceptHandler) and isinstance(node.name, str):
                shadows.add(node.name)
            elif hasattr(ast, "MatchAs") and isinstance(node, ast.MatchAs) and isinstance(node.name, str):
                shadows.add(node.name)
            elif hasattr(ast, "MatchStar") and isinstance(node, ast.MatchStar) and isinstance(node.name, str):
                shadows.add(node.name)
            elif hasattr(ast, "MatchMapping") and isinstance(node, ast.MatchMapping) and isinstance(node.rest, str):
                shadows.add(node.rest)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                tnames = _ann_type_names(node.annotation)
                if tnames:
                    var_types.setdefault(node.target.id, set()).update(tnames)
            elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                ctor_name: str | None = None
                if isinstance(node.value.func, ast.Name) and node.value.func.id[:1].isupper():
                    ctor_name = node.value.func.id
                elif isinstance(node.value.func, ast.Attribute) and node.value.func.attr[:1].isupper():
                    ctor_name = _dotted_attr_name(node.value.func) or node.value.func.attr
                if ctor_name:
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name):
                            var_types.setdefault(tgt.id, set()).add(ctor_name)
            elif isinstance(node, ast.Call):
                c_ln = getattr(node, "lineno", 0)
                fn = node.func
                if isinstance(fn, ast.Name):
                    calls_by_line.setdefault(c_ln, []).append((fn.id, None, False))
                elif isinstance(fn, ast.Attribute):
                    dotted_recv = _dotted_attr_name(fn.value)
                    if dotted_recv:
                        calls_by_line.setdefault(c_ln, []).append((fn.attr, dotted_recv, False))
                    elif isinstance(fn.value, ast.Call):
                        inner = fn.value.func
                        if isinstance(inner, ast.Name):
                            ctor = inner.id
                        elif isinstance(inner, ast.Attribute):
                            ctor = _dotted_attr_name(inner) or inner.attr
                        else:
                            ctor = None
                        calls_by_line.setdefault(c_ln, []).append((fn.attr, ctor, True))
                    else:
                        calls_by_line.setdefault(c_ln, []).append((fn.attr, "__expr__", False))
            _scan_scope(
                list(ast.iter_child_nodes(node)),
                shadows=shadows,
                fb_map=fb_map,
                ma_map=ma_map,
                wc_list=wc_list,
                is_module=is_module,
                globals_decl=globals_decl,
            )

    _scan_scope(
        list(tree.body),
        shadows=top_level_rebound,
        fb_map=from_bindings,
        ma_map=module_aliases,
        wc_list=wildcard_imports,
        is_module=True,
    )

    return _PyFileContext(
        import_froms=import_froms,
        imports=imports,
        from_bindings=from_bindings,
        wildcard_imports=wildcard_imports,
        module_aliases=module_aliases,
        imported_modules=imported_modules,
        top_level_defs=top_level_defs,
        top_level_rebound=top_level_rebound,
        var_types=var_types,
        calls_by_line=calls_by_line,
        scopes=scopes,
    )


def _py_enclosing_scopes(ctx: _PyFileContext, lineno: int) -> list[_PyScope]:
    """Return lexical lookup chain (innermost to outermost), skipping outer class scopes per Python rules."""
    if lineno <= 0:
        return []
    hits = [s for s in ctx.scopes if s.start_line <= lineno <= s.end_line]
    if not hits:
        return []
    hits.sort(key=lambda s: (s.end_line - s.start_line, -s.start_line))
    chain: list[_PyScope] = [hits[0]]
    for s in hits[1:]:
        if s.kind == "class":
            continue
        chain.append(s)
    return chain


def _py_module_matches_rel(
    mod_str: str,
    level: int,
    origin_rel: str,
    importer_rel: str = "",
) -> bool:
    """Check if a Python import module string could refer to `origin_rel`."""
    p = Path(origin_rel)
    origin_parts = list(p.with_suffix("").parts)
    if origin_parts and origin_parts[-1] == "__init__":
        origin_parts = origin_parts[:-1]
    if not origin_parts:
        return False

    if level > 0:
        if importer_rel:
            imp_parts = list(Path(importer_rel).with_suffix("").parts)
            pkg_parts = imp_parts[:-1]
            up = level - 1
            if up > len(pkg_parts):
                return False
            base_parts = pkg_parts[: len(pkg_parts) - up]
            resolved = base_parts + (mod_str.split(".") if mod_str else [])
            return resolved == origin_parts
        if not mod_str:
            return True

    if not mod_str:
        return False
    mod_parts = mod_str.split(".")
    if mod_parts == origin_parts:
        return True
    if len(origin_parts) > len(mod_parts) and origin_parts[-len(mod_parts) :] == mod_parts:
        if len(mod_parts) >= 2:
            return True
        if origin_parts[0] in {"src", "lib"} and mod_parts[0] not in _GENERIC_MODULE_STEMS:
            return True
    return False


def _py_receiver_matches_origin(
    ctx: _PyFileContext,
    recv: str,
    rel: str,
    origin_rel: str,
    *,
    lineno: int = 0,
) -> bool:
    """Check if a module receiver (e.g. `leg` or `src.legacy`) resolves to `origin_rel` at `lineno`."""
    head, rest = recv.split(".", 1) if "." in recv else (recv, "")
    for scope in _py_enclosing_scopes(ctx, lineno):
        if head in scope.local_shadows:
            return False
        aliases = scope.module_aliases.get(head)
        if aliases:
            return all(
                _py_module_matches_rel(
                    f"{amod}.{rest}" if (amod and rest) else (amod or rest),
                    alvl,
                    origin_rel,
                    importer_rel=rel,
                )
                for amod, alvl in aliases
            )
    if head in ctx.top_level_rebound:
        return False
    if recv in ctx.imported_modules and _py_module_matches_rel(recv, 0, origin_rel, importer_rel=rel):
        return True
    aliases = ctx.module_aliases.get(head)
    if aliases:
        return all(
            _py_module_matches_rel(
                f"{amod}.{rest}" if (amod and rest) else (amod or rest),
                alvl,
                origin_rel,
                importer_rel=rel,
            )
            for amod, alvl in aliases
        )
    return False


def _py_name_attributed_to_origin(
    ctx: _PyFileContext,
    name: str,
    rel: str,
    origin_rel: str,
    *,
    expected_orig_name: str | None = None,
    lineno: int = 0,
) -> bool:
    """Return True only when bare identifier `name` at `lineno` in `rel` resolves to `(origin_rel, expected_orig_name)`."""
    target_orig = expected_orig_name or name
    for scope in _py_enclosing_scopes(ctx, lineno):
        if name in scope.local_shadows:
            return False
        bindings = scope.from_bindings.get(name)
        if bindings:
            return all(
                orig_name == target_orig and _py_module_matches_rel(mod, lvl, origin_rel, importer_rel=rel)
                for mod, lvl, orig_name in bindings
            )
        if name in scope.module_aliases:
            return False
        if name == target_orig and any(
            _py_module_matches_rel(mod, lvl, origin_rel, importer_rel=rel) for mod, lvl in scope.wildcard_imports
        ):
            return True
    if name in ctx.top_level_rebound:
        return False
    bindings = ctx.from_bindings.get(name, [])
    if bindings:
        return all(
            orig_name == target_orig and _py_module_matches_rel(mod, lvl, origin_rel, importer_rel=rel)
            for mod, lvl, orig_name in bindings
        )
    if name == target_orig and any(
        _py_module_matches_rel(mod, lvl, origin_rel, importer_rel=rel) for mod, lvl in ctx.wildcard_imports
    ):
        return True
    if rel == origin_rel and name == target_orig and name not in ctx.top_level_defs:
        return True
    return False


def _py_type_ref_matches_origin(
    ctx: _PyFileContext,
    type_ref: str,
    owner: str,
    rel: str,
    origin_rel: str,
    *,
    lineno: int = 0,
) -> bool:
    """Check if a recorded type/ctor reference (`Cls`, alias `Fmt`, or `mod.Cls`) refers to `origin_rel`'s `owner`."""
    if "." not in type_ref:
        return _py_name_attributed_to_origin(
            ctx,
            type_ref,
            rel,
            origin_rel,
            expected_orig_name=owner,
            lineno=lineno,
        )
    mod_recv, cls_leaf = type_ref.rsplit(".", 1)
    if cls_leaf == owner:
        return _py_receiver_matches_origin(ctx, mod_recv, rel, origin_rel, lineno=lineno)
    return False

_JS_TS_EXTS = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"})
_JS_TS_IMPORT_SPEC_RE = re.compile(
    r"""(?:from\s+|require\s*\(\s*)['"]([^'"]+)['"]""",
)


def _js_ts_spec_matches_rel(spec: str, importer_rel: str, origin_rel: str) -> bool:
    """Check if a JS/TS import specifier (e.g. `./ts_mod`) resolves to `origin_rel`."""
    origin_p = Path(origin_rel)
    origin_no_ext = origin_p.with_suffix("")
    origin_parts = list(origin_no_ext.parts)
    if origin_parts and origin_parts[-1] == "index":
        origin_parts = origin_parts[:-1]
    if not origin_parts:
        return False
    spec_clean = spec.split("?", 1)[0].split("#", 1)[0]
    if spec_clean.startswith("."):
        base_dir = Path(importer_rel).parent
        resolved = Path(os.path.normpath(str(base_dir / spec_clean)))
        res_parts = list(resolved.with_suffix("").parts) if resolved.suffix.lower() in _JS_TS_EXTS else list(resolved.parts)
        if res_parts and res_parts[-1] == "index":
            res_parts = res_parts[:-1]
        return res_parts == origin_parts
    spec_p = Path(spec_clean)
    spec_parts = list(spec_p.with_suffix("").parts) if spec_p.suffix.lower() in _JS_TS_EXTS else list(spec_p.parts)
    if spec_parts and spec_parts[-1] == "index":
        spec_parts = spec_parts[:-1]
    if not spec_parts:
        return False
    if spec_parts == origin_parts:
        return True
    if len(origin_parts) > len(spec_parts) and origin_parts[-len(spec_parts) :] == spec_parts:
        return len(spec_parts) >= 2 or spec_parts[0] not in _GENERIC_MODULE_STEMS
    return False

_JS_TS_ES_IMPORT_RE = re.compile(
    r"""\b(?:import|export)\s+(?:type\s+)?([^;]{1,800}?)\s+from\s+['"]([^'"]+)['"]""",
)
_JS_TS_CJS_DESTRUCT_RE = re.compile(
    r"""\b(?:const|let|var)\s*\{([^;{}]{1,500})\}\s*=\s*require\s*\(\s*['"]([^'"]+)['"]\s*\)""",
)
_JS_TS_CJS_NS_RE = re.compile(
    r"""\b(?:const|let|var)\s+([A-Za-z_$]\w*)\s*=\s*require\s*\(\s*['"]([^'"]+)['"]\s*\)""",
)
_JS_TS_MODIFIER_WORDS = frozenset({"public", "private", "protected", "readonly", "override", "async", "export", "declare"})
_JS_TS_NON_FN_HEADER_WORDS = frozenset({"if", "while", "switch", "with"})


def _js_ts_strip_comments(text: str, *, strip_strings: bool) -> str:
    """Replace JS/TS comments (and optionally string contents) with spaces while preserving line numbers."""
    out: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            out.append("  ")
            i += 2
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if ch == "/" and nxt == "*":
            out.append("  ")
            i += 2
            while i < n:
                if text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    out.append("  ")
                    i += 2
                    break
                out.append("\n" if text[i] == "\n" else " ")
                i += 1
            continue
        if ch in {"'", '"', "`"}:
            quote = ch
            out.append(" " if strip_strings else ch)
            i += 1
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    out.append(" " if strip_strings else c)
                    c2 = text[i + 1]
                    out.append("\n" if c2 == "\n" else (" " if strip_strings else c2))
                    i += 2
                    continue
                if quote == "`" and c == "$" and i + 1 < n and text[i + 1] == "{":
                    out.append("  " if strip_strings else "${")
                    i += 2
                    depth = 1
                    while i < n and depth > 0:
                        tc = text[i]
                        if tc == "{":
                            depth += 1
                        elif tc == "}":
                            depth -= 1
                            if depth == 0:
                                out.append(" " if strip_strings else "}")
                                i += 1
                                break
                        out.append(tc)
                        i += 1
                    continue
                if c == quote:
                    out.append(" " if strip_strings else c)
                    i += 1
                    break
                out.append("\n" if c == "\n" else (" " if strip_strings else c))
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _js_ts_split_top_level(src: str, sep: str = ",") -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    dp = db = dk = da = 0
    for ch in src:
        if ch == "(":
            dp += 1
        elif ch == ")" and dp > 0:
            dp -= 1
        elif ch == "{":
            db += 1
        elif ch == "}" and db > 0:
            db -= 1
        elif ch == "[":
            dk += 1
        elif ch == "]" and dk > 0:
            dk -= 1
        elif ch == "<":
            da += 1
        elif ch == ">" and da > 0:
            da -= 1
        elif ch == sep and dp == db == dk == da == 0:
            parts.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    if cur:
        parts.append("".join(cur))
    return parts


def _js_ts_strip_top_level_default_and_type(item: str) -> str:
    """Strip top-level `= default` and `: Type` annotations from a JS/TS parameter or binding pattern."""
    dp = db = dk = da = 0
    for idx, ch in enumerate(item):
        if ch == "(":
            dp += 1
        elif ch == ")" and dp > 0:
            dp -= 1
        elif ch == "{":
            db += 1
        elif ch == "}" and db > 0:
            db -= 1
        elif ch == "[":
            dk += 1
        elif ch == "]" and dk > 0:
            dk -= 1
        elif ch == "<":
            da += 1
        elif ch == ">" and da > 0:
            da -= 1
        elif dp == db == dk == da == 0 and ch in {"=", ":"}:
            return item[:idx].strip()
    return item.strip()


def _js_ts_extract_binding_names(lhs: str) -> set[str]:
    """Extract bound identifier names from a JS/TS parameter or destructuring pattern."""
    out: set[str] = set()
    s = _js_ts_strip_top_level_default_and_type(lhs)
    if not s:
        return out
    while True:
        s = s.lstrip()
        if s.startswith("..."):
            s = s[3:].lstrip()
            continue
        m_mod = re.match(r"^([A-Za-z_$]\w*)\s+", s)
        if m_mod and m_mod.group(1) in _JS_TS_MODIFIER_WORDS:
            s = s[m_mod.end() :]
            continue
        break
    s = s.rstrip("?").strip()
    if not s:
        return out
    if s.startswith("{") and s.endswith("}"):
        for prop in _js_ts_split_top_level(s[1:-1], ","):
            p = prop.strip()
            if not p:
                continue
            if p.startswith("..."):
                out |= _js_ts_extract_binding_names(p[3:])
                continue
            dp = db = dk = 0
            colon_idx = -1
            for idx, ch in enumerate(p):
                if ch == "(":
                    dp += 1
                elif ch == ")" and dp > 0:
                    dp -= 1
                elif ch == "{":
                    db += 1
                elif ch == "}" and db > 0:
                    db -= 1
                elif ch == "[":
                    dk += 1
                elif ch == "]" and dk > 0:
                    dk -= 1
                elif dp == db == dk == 0:
                    if ch == ":":
                        colon_idx = idx
                        break
                    if ch == "=":
                        break
            target = p[colon_idx + 1 :] if colon_idx >= 0 else p
            out |= _js_ts_extract_binding_names(target)
        return out
    if s.startswith("[") and s.endswith("]"):
        for elem in _js_ts_split_top_level(s[1:-1], ","):
            out |= _js_ts_extract_binding_names(elem)
        return out
    m_id = re.match(r"^([A-Za-z_$]\w*)$", s)
    if m_id:
        out.add(m_id.group(1))
    return out


def _js_ts_extract_param_names(param_src: str) -> set[str]:
    names: set[str] = set()
    for part in _js_ts_split_top_level(param_src, ","):
        names |= _js_ts_extract_binding_names(part)
    return names


@dataclass
class _JsTsImportEntry:
    start_line: int
    end_line: int
    spec: str
    local_to_orig: dict[str, str]
    namespace_aliases: set[str]
    is_require: bool


@dataclass
class _JsTsFileContext:
    cleaned: str
    line_starts: list[int]
    imports: list[_JsTsImportEntry]


def _build_js_ts_file_context(text: str) -> _JsTsFileContext:
    no_comments = _js_ts_strip_comments(text, strip_strings=False)
    cleaned = _js_ts_strip_comments(text, strip_strings=True)
    line_starts: list[int] = [0]
    for idx, ch in enumerate(cleaned):
        if ch == "\n":
            line_starts.append(idx + 1)

    imports: list[_JsTsImportEntry] = []

    def _line_of(pos: int) -> int:
        return no_comments.count("\n", 0, pos) + 1

    for m in _JS_TS_ES_IMPORT_RE.finditer(no_comments):
        clause = m.group(1).strip()
        spec = m.group(2)
        if not clause or not spec:
            continue
        local_to_orig: dict[str, str] = {}
        ns_aliases: set[str] = set()
        for m_ns in re.finditer(r"\*\s+as\s+([A-Za-z_$]\w*)", clause):
            ns_aliases.add(m_ns.group(1))
        m_br = re.search(r"\{([^}]*)\}", clause)
        if m_br:
            for item in m_br.group(1).split(","):
                part = re.sub(r"^\s*type\s+", "", item.strip())
                if not part:
                    continue
                m_as = re.match(r"^([A-Za-z_$]\w*)\s+as\s+([A-Za-z_$]\w*)$", part)
                if m_as:
                    local_to_orig[m_as.group(2)] = m_as.group(1)
                elif re.match(r"^[A-Za-z_$]\w*$", part):
                    local_to_orig[part] = part
        m_def = re.match(r"^([A-Za-z_$]\w*)(?:\s*,|\s*$)", clause)
        if m_def and m_def.group(1) not in {"type", "default"}:
            local_to_orig[m_def.group(1)] = "default"
        imports.append(
            _JsTsImportEntry(
                start_line=_line_of(m.start()),
                end_line=_line_of(m.end()),
                spec=spec,
                local_to_orig=local_to_orig,
                namespace_aliases=ns_aliases,
                is_require=False,
            )
        )

    for m in _JS_TS_CJS_DESTRUCT_RE.finditer(no_comments):
        inner, spec = m.group(1), m.group(2)
        local_to_orig = {}
        for item in _js_ts_split_top_level(inner, ","):
            part = item.strip()
            if not part:
                continue
            m_ren = re.match(r"^([A-Za-z_$]\w*)\s*:\s*([A-Za-z_$]\w*)", part)
            if m_ren:
                local_to_orig[m_ren.group(2)] = m_ren.group(1)
            else:
                m_bare = re.match(r"^([A-Za-z_$]\w*)", part)
                if m_bare:
                    local_to_orig[m_bare.group(1)] = m_bare.group(1)
        imports.append(
            _JsTsImportEntry(
                start_line=_line_of(m.start()),
                end_line=_line_of(m.end()),
                spec=spec,
                local_to_orig=local_to_orig,
                namespace_aliases=set(),
                is_require=True,
            )
        )

    for m in _JS_TS_CJS_NS_RE.finditer(no_comments):
        ns_name, spec = m.group(1), m.group(2)
        imports.append(
            _JsTsImportEntry(
                start_line=_line_of(m.start()),
                end_line=_line_of(m.end()),
                spec=spec,
                local_to_orig={},
                namespace_aliases={ns_name},
                is_require=True,
            )
        )

    return _JsTsFileContext(cleaned=cleaned, line_starts=line_starts, imports=imports)


def _js_ts_origin_bindings(
    ctx: _JsTsFileContext,
    sym_name: str,
    importer_rel: str,
    origin_rel: str,
) -> tuple[bool, set[str], set[str], set[int]]:
    """Return `(direct_imported, alias_names, namespace_aliases, origin_require_lines)` for `sym_name`."""
    direct_origin = False
    direct_other = False
    alias_origin: set[str] = set()
    alias_other: set[str] = set()
    ns_origin: set[str] = set()
    ns_other: set[str] = set()
    origin_req_lines: set[int] = set()
    for imp in ctx.imports:
        matches = _js_ts_spec_matches_rel(imp.spec, importer_rel, origin_rel)
        if matches and imp.is_require:
            for ln in range(imp.start_line, imp.end_line + 1):
                origin_req_lines.add(ln)
        for local_name, orig_name in imp.local_to_orig.items():
            if matches and orig_name == sym_name:
                if local_name == sym_name:
                    direct_origin = True
                else:
                    alias_origin.add(local_name)
            elif not matches:
                if local_name == sym_name:
                    direct_other = True
                alias_other.add(local_name)
        for ns in imp.namespace_aliases:
            if matches:
                ns_origin.add(ns)
            else:
                ns_other.add(ns)
    return (
        direct_origin and not direct_other,
        alias_origin - alias_other,
        ns_origin - ns_other,
        origin_req_lines,
    )


def _js_ts_find_balanced_paren_before(src: str, end_pos: int) -> tuple[int, int] | None:
    """Find balanced `(...)` ending before `end_pos` (allowing `{}` destructuring inside `(...)` and optional `: Ret` / `=>`)."""
    head = src[:end_pos].rstrip()
    if head.endswith("=>"):
        head = head[:-2].rstrip()
    if not head:
        return None
    close_abs = -1
    if head.endswith(")"):
        close_abs = len(head) - 1
    else:
        dp = db = dk = da = 0
        colon_pos = -1
        for j in range(len(head) - 1, -1, -1):
            ch = head[j]
            if ch == ")":
                dp += 1
            elif ch == "(":
                if dp == 0:
                    break
                dp -= 1
            elif ch == "}":
                db += 1
            elif ch == "{":
                if db == 0:
                    break
                db -= 1
            elif ch == "]":
                dk += 1
            elif ch == "[":
                if dk == 0:
                    break
                dk -= 1
            elif ch == ">":
                da += 1
            elif ch == "<":
                if da > 0:
                    da -= 1
            elif dp == db == dk == da == 0:
                if ch == ";":
                    break
                if ch == ":":
                    colon_pos = j
                    k = j - 1
                    while k >= 0 and head[k].isspace():
                        k -= 1
                    if k >= 0 and head[k] == ")":
                        close_abs = k
                        break
        if close_abs < 0 or colon_pos < 0:
            return None
    depth = 0
    for j in range(close_abs, -1, -1):
        ch = src[j]
        if ch == ")":
            depth += 1
        elif ch == "(":
            depth -= 1
            if depth == 0:
                return (j, close_abs)
    return None


def _js_ts_header_params_before_brace(cleaned: str, open_brace: int) -> set[str]:
    """Extract parameter/loop/catch names bound by the header immediately preceding `{` at `open_brace`."""
    stop = max(cleaned.rfind(";", 0, open_brace), cleaned.rfind("{", 0, open_brace), cleaned.rfind("}", 0, open_brace))
    seg = cleaned[stop + 1 : open_brace]
    m_single_arrow = re.search(r"(?<![.\w$])([A-Za-z_$]\w*)\s*=>\s*$", seg)
    if m_single_arrow:
        return {m_single_arrow.group(1)}
    paren = _js_ts_find_balanced_paren_before(cleaned, open_brace)
    if paren is None:
        return set()
    p_open, p_close = paren
    before_stop = max(cleaned.rfind(";", 0, p_open), cleaned.rfind("{", 0, p_open), cleaned.rfind("}", 0, p_open))
    before_paren = cleaned[before_stop + 1 : p_open].rstrip()
    if before_paren.endswith(">"):
        da = 0
        for j in range(len(before_paren) - 1, -1, -1):
            if before_paren[j] == ">":
                da += 1
            elif before_paren[j] == "<":
                da -= 1
                if da == 0:
                    before_paren = before_paren[:j].rstrip()
                    break
    m_kw = re.search(r"([A-Za-z_$]\w*)\s*$", before_paren)
    kw = m_kw.group(1) if m_kw else ""
    if kw in _JS_TS_NON_FN_HEADER_WORDS:
        return set()
    inner = cleaned[p_open + 1 : p_close]
    if kw == "for":
        m_for = re.match(r"^\s*(?:const|let|var)\s+([^;]+?)(?:\s+(?:of|in)\b|=|;|$)", inner)
        return _js_ts_extract_binding_names(m_for.group(1)) if m_for else set()
    return _js_ts_extract_param_names(inner)


def _js_ts_direct_body_declares_or_rebinds(
    cleaned: str,
    block_start: int,
    block_end: int,
    name: str,
    *,
    is_top_level: bool,
    skip_lines: set[int],
) -> bool:
    """Check whether direct statements (not nested `{}` sub-blocks) in `[block_start, block_end)` declare/rebind `name`."""
    chars = list(cleaned[block_start:block_end])
    depth = 0
    for idx, ch in enumerate(chars):
        if ch == "{":
            depth += 1
            chars[idx] = " "
        elif ch == "}":
            if depth > 0:
                depth -= 1
            chars[idx] = " "
        elif depth > 0 and ch != "\n":
            chars[idx] = " "
    if skip_lines:
        cur_ln = cleaned.count("\n", 0, block_start) + 1
        for idx, ch in enumerate(chars):
            if ch == "\n":
                cur_ln += 1
            elif cur_ln in skip_lines:
                chars[idx] = " "
    direct = "".join(chars)
    if not re.search(rf"\b{re.escape(name)}\b", direct):
        return False
    if re.search(rf"\b(?:function\s*\*?|class)\s+{re.escape(name)}\b", direct):
        return True
    for m_var in re.finditer(r"\b(?:const|let|var)\s+([^;\n]+)", direct):
        decl_str = m_var.group(1)
        if not re.search(rf"\b{re.escape(name)}\b", decl_str):
            continue
        for declarator in _js_ts_split_top_level(decl_str, ","):
            if name in _js_ts_extract_binding_names(declarator):
                return True
    if not is_top_level and re.search(rf"(?<![.\w$]){re.escape(name)}\s*=(?![=>])", direct):
        return True
    if is_top_level and re.search(rf"(?<![.\w$]){re.escape(name)}\s*=(?![=>])", direct):
        for ln in direct.splitlines():
            if re.match(r"^\s*(?:import|export\s+type|type|interface)\b", ln):
                continue
            if re.search(rf"(?<![.\w$]){re.escape(name)}\s*=(?![=>])", ln):
                return True
    return False


def _js_ts_expr_arrow_shadows(cleaned: str, block_start: int, target_pos: int, name: str) -> bool:
    """Check if `target_pos` sits inside a braceless arrow expression `(name) => ...` or `name => ...`."""
    seg = cleaned[block_start:target_pos]
    stop = max(seg.rfind(";"), seg.rfind("{"), seg.rfind("}"))
    expr = seg[stop + 1 :]
    pos = 0
    while True:
        idx = expr.find("=>", pos)
        if idx < 0:
            break
        pos = idx + 2
        after = expr[idx + 2 :]
        if after.lstrip().startswith("{"):
            continue
        dp = dk = 0
        escaped = False
        for ch in after:
            if ch == "(":
                dp += 1
            elif ch == ")":
                dp -= 1
                if dp < 0:
                    escaped = True
                    break
            elif ch == "[":
                dk += 1
            elif ch == "]":
                dk -= 1
                if dk < 0:
                    escaped = True
                    break
        if escaped:
            continue
        lhs = expr[:idx].rstrip()
        m_id = re.search(r"(?<![.\w$])([A-Za-z_$]\w*)\s*$", lhs)
        if m_id and m_id.group(1) == name:
            return True
        paren = _js_ts_find_balanced_paren_before(expr, idx)
        if paren is not None:
            p_open, p_close = paren
            if name in _js_ts_extract_param_names(expr[p_open + 1 : p_close]):
                return True
    return False


def _js_ts_is_var_scope_boundary(cleaned: str, open_brace: int) -> bool:
    """Return True iff `{` at `open_brace` opens a function/arrow/method/class scope that stops `var` hoisting."""
    head = cleaned[:open_brace].rstrip()
    if head.endswith("=>"):
        return True
    stop = max(cleaned.rfind(";", 0, open_brace), cleaned.rfind("{", 0, open_brace), cleaned.rfind("}", 0, open_brace))
    seg = cleaned[stop + 1 : open_brace]
    if re.search(r"\bclass\b", seg):
        return True
    paren = _js_ts_find_balanced_paren_before(cleaned, open_brace)
    if paren is None:
        return False
    p_open, _p_close = paren
    before_stop = max(cleaned.rfind(";", 0, p_open), cleaned.rfind("{", 0, p_open), cleaned.rfind("}", 0, p_open))
    before_paren = cleaned[before_stop + 1 : p_open].rstrip()
    if before_paren.endswith(">"):
        da = 0
        for j in range(len(before_paren) - 1, -1, -1):
            if before_paren[j] == ">":
                da += 1
            elif before_paren[j] == "<":
                da -= 1
                if da == 0:
                    before_paren = before_paren[:j].rstrip()
                    break
    m_kw = re.search(r"([A-Za-z_$]\w*)\s*$", before_paren)
    kw = m_kw.group(1) if m_kw else ""
    return kw not in (_JS_TS_NON_FN_HEADER_WORDS | {"for", "catch"})


def _js_ts_hoists_var_in_scope(
    cleaned: str,
    block_start: int,
    block_end: int,
    name: str,
    *,
    skip_lines: set[int],
) -> bool:
    """Check whether any `var` declaration in `[block_start, block_end)` (including nested control blocks, excluding nested functions/classes) hoists `name`."""
    chars = list(cleaned[block_start:block_end])
    boundary_stack: list[bool] = []
    boundary_depth = 0
    for idx, ch in enumerate(chars):
        if ch == "{":
            is_bnd = _js_ts_is_var_scope_boundary(cleaned, block_start + idx)
            boundary_stack.append(is_bnd)
            if is_bnd:
                boundary_depth += 1
            if boundary_depth > 0:
                chars[idx] = " "
        elif ch == "}":
            if boundary_depth > 0:
                chars[idx] = " "
            if boundary_stack:
                if boundary_stack.pop():
                    boundary_depth -= 1
        elif boundary_depth > 0 and ch != "\n":
            chars[idx] = " "
    if skip_lines:
        cur_ln = cleaned.count("\n", 0, block_start) + 1
        for idx, ch in enumerate(chars):
            if ch == "\n":
                cur_ln += 1
            elif cur_ln in skip_lines:
                chars[idx] = " "
    hoist_region = "".join(chars)
    if not re.search(r"\bvar\b", hoist_region) or not re.search(rf"\b{re.escape(name)}\b", hoist_region):
        return False
    for m_var in re.finditer(r"\bvar\s+([^;)\n]+)", hoist_region):
        decl_str = re.sub(r"\s+(?:of|in)\b.*$", "", m_var.group(1))
        if not re.search(rf"\b{re.escape(name)}\b", decl_str):
            continue
        for declarator in _js_ts_split_top_level(decl_str, ","):
            if name in _js_ts_extract_binding_names(declarator):
                return True
    return False


def _js_ts_is_pos_shadowed(
    ctx: _JsTsFileContext,
    name: str,
    target_pos: int,
    origin_require_lines: set[int],
) -> bool:
    """Return True if identifier `name` at offset `target_pos` in `ctx.cleaned` is shadowed by a local/top-level binding."""
    cleaned = ctx.cleaned
    stack: list[int] = []
    enclosing: list[tuple[int, int]] = []
    for idx, ch in enumerate(cleaned):
        if ch == "{":
            stack.append(idx)
        elif ch == "}":
            if stack:
                op = stack.pop()
                if op < target_pos < idx:
                    enclosing.append((op, idx))
    for op in stack:
        if op < target_pos:
            enclosing.append((op, len(cleaned)))

    innermost_start = enclosing[0][0] + 1 if enclosing else 0
    if _js_ts_expr_arrow_shadows(cleaned, innermost_start, target_pos, name):
        return True

    for op, cl in enclosing:
        if name in _js_ts_header_params_before_brace(cleaned, op):
            return True
        if _js_ts_direct_body_declares_or_rebinds(
            cleaned,
            op + 1,
            cl,
            name,
            is_top_level=False,
            skip_lines=set(),
        ):
            return True
        if _js_ts_is_var_scope_boundary(cleaned, op) and _js_ts_hoists_var_in_scope(
            cleaned,
            op + 1,
            cl,
            name,
            skip_lines=set(),
        ):
            return True

    if _js_ts_direct_body_declares_or_rebinds(
        cleaned,
        0,
        len(cleaned),
        name,
        is_top_level=True,
        skip_lines=origin_require_lines,
    ):
        return True
    if _js_ts_hoists_var_in_scope(
        cleaned,
        0,
        len(cleaned),
        name,
        skip_lines=origin_require_lines,
    ):
        return True
    return False


def _js_ts_has_unshadowed_call_on_line(
    ctx: _JsTsFileContext,
    name: str,
    lineno: int,
    origin_require_lines: set[int],
) -> bool:
    """Return True iff `lineno` contains a call to `name(...)`, `name?.(...)`, or `new name` that is NOT shadowed."""
    if lineno < 1 or lineno > len(ctx.line_starts):
        return False
    ln_start = ctx.line_starts[lineno - 1]
    ln_end = ctx.line_starts[lineno] - 1 if lineno < len(ctx.line_starts) else len(ctx.cleaned)
    line_clean = ctx.cleaned[ln_start:ln_end]
    call_re = re.compile(
        rf"(?<![.\w$]){re.escape(name)}\s*(?:\?\.\s*)?(?:<[^>()\n]+>)?\s*\(|\bnew\s+{re.escape(name)}\b"
    )
    for m in call_re.finditer(line_clean):
        before = line_clean[: m.start()].rstrip()
        if re.search(r"\b(?:function\s*\*?|class|export|async|get|set|static|public|private|protected)\s*$", before):
            continue
        if not _js_ts_is_pos_shadowed(ctx, name, ln_start + m.start(), origin_require_lines):
            return True
    return False


def _js_ts_has_unshadowed_ns_call_on_line(
    ctx: _JsTsFileContext,
    ns_aliases: set[str],
    leaf: str,
    lineno: int,
    origin_require_lines: set[int],
) -> bool:
    """Return True iff `lineno` calls `<ns>.<leaf>(...)` or `<ns>.<leaf>?.(...)` where `<ns>` is an unshadowed namespace alias."""
    if not ns_aliases or lineno < 1 or lineno > len(ctx.line_starts):
        return False
    ln_start = ctx.line_starts[lineno - 1]
    ln_end = ctx.line_starts[lineno] - 1 if lineno < len(ctx.line_starts) else len(ctx.cleaned)
    line_clean = ctx.cleaned[ln_start:ln_end]
    for ns in ns_aliases:
        ns_re = re.compile(
            rf"(?<![.\w$]){re.escape(ns)}\s*\??\.\s*{re.escape(leaf)}\s*(?:\?\.\s*)?(?:<[^>()\n]+>)?\s*\("
        )
        for m in ns_re.finditer(line_clean):
            if not _js_ts_is_pos_shadowed(ctx, ns, ln_start + m.start(), origin_require_lines):
                return True
    return False


def _classify_deleted_symbol_hit(
    root_path: Path,
    rel: str,
    lineno: int,
    snippet: str,
    sym: str,
    origin_rel: str,
    *,
    file_cache: dict[Path, bytes],
    py_ctx_cache: dict[str, _PyFileContext | None],
    js_ts_ctx_cache: dict[str, _JsTsFileContext] | None = None,
) -> str:
    """Classify a reference to a deleted symbol as 'caller', 'import', or 'name-ref:unverified'."""
    is_member = "." in sym
    leaf = sym.rsplit(".", 1)[-1]
    owner = sym.rsplit(".", 1)[0].rsplit(".", 1)[-1] if is_member else ""
    ext = Path(rel).suffix.lower()

    if ext == ".py":
        if rel not in py_ctx_cache:
            txt = _read_cached_text(root_path / rel, file_cache) or ""
            py_ctx_cache[rel] = _build_py_file_context(txt)
        ctx = py_ctx_cache[rel]
        if ctx is not None:
            for s_ln, e_ln, mod, lvl, names in ctx.import_froms:
                if s_ln <= lineno <= e_ln and (leaf in names or (owner and owner in names)):
                    if _py_module_matches_rel(mod, lvl, origin_rel, importer_rel=rel):
                        return "import"
                    return "name-ref:unverified"
            for s_ln, e_ln, pairs in ctx.imports:
                if s_ln <= lineno <= e_ln:
                    for mod, _alias in pairs:
                        if _py_module_matches_rel(mod, 0, origin_rel, importer_rel=rel):
                            return "import"
            for cname, recv, is_ctor in ctx.calls_by_line.get(lineno, ()):
                if cname != leaf:
                    continue
                if not is_member:
                    if recv is None:
                        if _py_name_attributed_to_origin(ctx, leaf, rel, origin_rel, lineno=lineno):
                            return "caller"
                    elif recv and recv != "__expr__":
                        if _py_receiver_matches_origin(ctx, recv, rel, origin_rel, lineno=lineno):
                            return "caller"
                else:
                    if recv and _py_type_ref_matches_origin(ctx, recv, owner, rel, origin_rel, lineno=lineno):
                        return "caller"
                    if recv and not is_ctor:
                        for tref in ctx.var_types.get(recv, ()):
                            if _py_type_ref_matches_origin(ctx, tref, owner, rel, origin_rel, lineno=lineno):
                                return "caller"
            return "name-ref:unverified"

    text = _read_cached_text(root_path / rel, file_cache) or ""
    if ext in _JS_TS_EXTS:
        if js_ts_ctx_cache is not None and rel in js_ts_ctx_cache:
            jctx = js_ts_ctx_cache[rel]
        else:
            jctx = _build_js_ts_file_context(text)
            if js_ts_ctx_cache is not None:
                js_ts_ctx_cache[rel] = jctx
        for imp in jctx.imports:
            if imp.start_line <= lineno <= imp.end_line:
                orig_vals = set(imp.local_to_orig.values())
                if leaf in orig_vals or (owner and owner in orig_vals) or imp.namespace_aliases:
                    return "import" if _js_ts_spec_matches_rel(imp.spec, rel, origin_rel) else "name-ref:unverified"
        if _NON_PY_IMPORT_LINE_RE.search(snippet):
            m_spec = _JS_TS_IMPORT_SPEC_RE.search(snippet)
            if m_spec:
                return "import" if _js_ts_spec_matches_rel(m_spec.group(1), rel, origin_rel) else "name-ref:unverified"
            return "name-ref:unverified"
        if not is_member:
            direct_ok, _aliases, ns_aliases, origin_req_lines = _js_ts_origin_bindings(jctx, leaf, rel, origin_rel)
            if (rel == origin_rel or direct_ok) and _js_ts_has_unshadowed_call_on_line(jctx, leaf, lineno, origin_req_lines):
                return "caller"
            if ns_aliases and _js_ts_has_unshadowed_ns_call_on_line(jctx, ns_aliases, leaf, lineno, origin_req_lines):
                return "caller"
            return "name-ref:unverified"
        direct_owner, owner_aliases, _ns_owner, origin_req_lines = _js_ts_origin_bindings(jctx, owner, rel, origin_rel)
        owner_names = ({owner} if (rel == origin_rel or direct_owner) else set()) | owner_aliases
        if not owner_names:
            return "name-ref:unverified"
        recs = _extract_typed_receivers_in_text(text, owner_names)
        m_call = re.search(rf"\b([A-Za-z_$]\w*)\s*\??\.\s*{re.escape(leaf)}\s*(?:<[^>()\n]+>)?\s*\(", snippet)
        if m_call:
            rname = m_call.group(1)
            if rname in owner_names or rname in recs:
                return "caller"
        return "name-ref:unverified"

    if _NON_PY_IMPORT_LINE_RE.search(snippet):
        return "import"
    if not is_member:
        if re.search(rf"(?<![.\w]){re.escape(leaf)}\s*(?:<[^>()\n]+>)?\s*\(|\bnew\s+{re.escape(leaf)}\b", snippet):
            if rel == origin_rel:
                return "caller"
            origin_stem = Path(origin_rel).stem
            if (
                Path(rel).parent == Path(origin_rel).parent
                or (origin_stem not in _GENERIC_MODULE_STEMS and re.search(rf"\b{re.escape(origin_stem)}\b", text))
            ):
                return "caller"
        return "name-ref:unverified"
    recs = _extract_typed_receivers_in_text(text, {owner}) if owner else {}
    m_call = re.search(rf"\b([A-Za-z_]\w*)\s*\??\.\s*{re.escape(leaf)}\s*(?:<[^>()\n]+>)?\s*\(", snippet)
    if m_call:
        rname = m_call.group(1)
        if rname == owner or rname in recs:
            return "caller"
    return "name-ref:unverified"


def _find_aliased_symbol_calls(
    root_path: Path,
    rel: str,
    sym: str,
    origin_rel: str,
    *,
    file_cache: dict[Path, bytes],
    py_ctx_cache: dict[str, _PyFileContext | None],
    js_ts_ctx_cache: dict[str, _JsTsFileContext],
) -> list[tuple[int, str]]:
    """Find unshadowed calls made through file-local import aliases (e.g. `from .legacy import calc_tax as tax` -> `tax()`)."""
    if "." in sym:
        return []
    leaf = sym
    ext = Path(rel).suffix.lower()
    text = _read_cached_text(root_path / rel, file_cache) or ""
    if not text:
        return []
    lines = text.splitlines()
    hits: list[tuple[int, str]] = []

    if ext == ".py":
        if rel not in py_ctx_cache:
            py_ctx_cache[rel] = _build_py_file_context(text)
        ctx = py_ctx_cache[rel]
        if ctx is None:
            return []
        aliases: set[str] = set()
        for local_name, bindings in ctx.from_bindings.items():
            if local_name != leaf and any(
                orig_name == leaf and _py_module_matches_rel(mod, lvl, origin_rel, importer_rel=rel)
                for mod, lvl, orig_name in bindings
            ):
                aliases.add(local_name)
        for scope in ctx.scopes:
            for local_name, bindings in scope.from_bindings.items():
                if local_name != leaf and any(
                    orig_name == leaf and _py_module_matches_rel(mod, lvl, origin_rel, importer_rel=rel)
                    for mod, lvl, orig_name in bindings
                ):
                    aliases.add(local_name)
        if not aliases:
            return []
        for c_ln, calls in sorted(ctx.calls_by_line.items()):
            for cname, recv, _is_ctor in calls:
                if recv is None and cname in aliases:
                    if _py_name_attributed_to_origin(
                        ctx,
                        cname,
                        rel,
                        origin_rel,
                        expected_orig_name=leaf,
                        lineno=c_ln,
                    ):
                        if 1 <= c_ln <= len(lines):
                            hits.append((c_ln, lines[c_ln - 1].strip()[:140]))
                        break
        return hits

    if ext in _JS_TS_EXTS:
        if rel not in js_ts_ctx_cache:
            js_ts_ctx_cache[rel] = _build_js_ts_file_context(text)
        jctx = js_ts_ctx_cache[rel]
        _direct, aliases, _ns, origin_req_lines = _js_ts_origin_bindings(jctx, leaf, rel, origin_rel)
        if not aliases:
            return []
        import_lines: set[int] = set()
        for imp in jctx.imports:
            for ln in range(imp.start_line, imp.end_line + 1):
                import_lines.add(ln)
        for c_ln in range(1, len(lines) + 1):
            if c_ln in import_lines:
                continue
            for alias in aliases:
                if _js_ts_has_unshadowed_call_on_line(jctx, alias, c_ln, origin_req_lines):
                    hits.append((c_ln, lines[c_ln - 1].strip()[:140]))
                    break
        return hits

    return []

def _find_stale_module_imports(
    root_path: Path,
    old_rel: str,
    new_rel: str | None,
    source_files: list[Path],
    *,
    file_cache: dict[Path, bytes],
    py_ctx_cache: dict[str, _PyFileContext | None],
    limit: int = 12,
) -> list[tuple[str, int, str]]:
    """Find cross-file `[import]` lines still referencing a renamed or deleted module path."""
    old_p = Path(old_rel)
    ext = old_p.suffix.lower()
    parts = list(old_p.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts:
        return []
    stem = parts[-1]
    full_mod = ".".join(parts)
    if stem in _GENERIC_MODULE_STEMS and len(parts) < 2:
        return []
    needle_bytes = stem.encode("utf-8")
    hits: list[tuple[str, int, str]] = []
    skip_rels = {old_rel}
    if new_rel:
        skip_rels.add(new_rel)

    for fpath in source_files:
        try:
            rel = str(fpath.relative_to(root_path)).replace("\\", "/")
        except ValueError:
            continue
        if rel in skip_rels:
            continue
        raw = file_cache.get(fpath)
        if raw is None:
            try:
                raw = fpath.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:1024]:
                file_cache[fpath] = b""
                continue
            file_cache[fpath] = raw
        if not raw or needle_bytes not in raw:
            continue
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        fext = fpath.suffix.lower()
        if fext == ".py" and ext == ".py":
            if rel not in py_ctx_cache:
                py_ctx_cache[rel] = _build_py_file_context(text)
            ctx = py_ctx_cache[rel]
            if ctx is None:
                continue
            for s_ln, _e_ln, mod, lvl, names in ctx.import_froms:
                matched = False
                if mod and _py_module_matches_rel(mod, lvl, old_rel, importer_rel=rel):
                    matched = True
                elif stem in names:
                    parent_mod = ".".join(parts[:-1])
                    if lvl > 0:
                        target_mod = f"{mod}.{stem}" if mod else stem
                        if _py_module_matches_rel(target_mod, lvl, old_rel, importer_rel=rel):
                            matched = True
                    elif parent_mod and mod and _py_module_matches_rel(f"{mod}.{stem}", 0, old_rel, importer_rel=rel):
                        matched = True
                if matched and 1 <= s_ln <= len(lines):
                    hits.append((rel, s_ln, lines[s_ln - 1].strip()[:140]))
            for s_ln, _e_ln, pairs in ctx.imports:
                for mod, _alias in pairs:
                    if _py_module_matches_rel(mod, 0, old_rel, importer_rel=rel) and 1 <= s_ln <= len(lines):
                        hits.append((rel, s_ln, lines[s_ln - 1].strip()[:140]))
                        break
            mod_re = re.compile(rf"(?:['\"][^'\"]*\b{re.escape(stem)}(?:\.\w+)?['\"]|\b{re.escape(full_mod)}\b)")
            for idx_ln, ln in enumerate(lines, start=1):
                if _NON_PY_IMPORT_LINE_RE.search(ln) and mod_re.search(ln):
                    hits.append((rel, idx_ln, ln.strip()[:140]))
        if len(hits) >= limit:
            break
    seen_h: set[tuple[str, int]] = set()
    uniq: list[tuple[str, int, str]] = []
    for h in hits:
        k = (h[0], h[1])
        if k not in seen_h:
            seen_h.add(k)
            uniq.append(h)
    return uniq[:limit]


def _git_untracked_files(root: Path) -> list[str]:
    """Return sorted relative paths of untracked non-ignored files in a git repo."""
    try:
        proc = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard"],
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    return sorted(
        ln.strip().replace("\\", "/")
        for ln in (proc.stdout or "").splitlines()
        if ln.strip()
    )


def _git_status_entries(root: Path) -> list[tuple[str, str]]:
    """Return [(status_code, rel_path)] from `git status --porcelain`."""
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    entries: list[tuple[str, str]] = []
    for ln in (proc.stdout or "").splitlines():
        if len(ln) < 4:
            continue
        code = ln[:2].strip() or "M"
        rel = ln[3:].strip().replace("\\", "/")
        if rel:
            entries.append((code, rel))
    return entries


def _is_test_file(path: Path) -> bool:
    name = path.name
    return any(p.match(name) for p in _TEST_FILE_PATTERNS)


def _find_related_tests(
    root: Path,
    changed_files: list[str],
    ref_files: set[str],
    *,
    source_files: list[Path] | None = None,
) -> list[str]:
    """Discover test files matching changed module stems or referencing changed symbols."""
    candidates: list[str] = []
    seen: set[str] = set()

    for rf in sorted(ref_files):
        p = Path(rf)
        if _is_test_file(p) and rf not in seen:
            seen.add(rf)
            candidates.append(rf)

    stems = {Path(cf).stem.lower() for cf in changed_files if not _is_test_file(Path(cf))}
    if stems:
        if source_files is not None:
            for fp in source_files:
                if not _is_test_file(fp):
                    continue
                low = fp.name.lower()
                if any(st and len(st) >= 3 and st in low for st in stems):
                    try:
                        rel = fp.relative_to(root).as_posix()
                    except ValueError:
                        rel = str(fp)
                    if rel not in seen:
                        seen.add(rel)
                        candidates.append(rel)
                        if len(candidates) >= 16:
                            return candidates
            return candidates
        skip_dirs = {".git", "node_modules", ".venv", "venv", "__pycache__", "bin", "obj", ".backup", "dist", "build"}
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in skip_dirs and not d.startswith(".")]
            for fn in filenames:
                fp = Path(dirpath) / fn
                if not _is_test_file(fp):
                    continue
                low = fn.lower()
                if any(st and len(st) >= 3 and st in low for st in stems):
                    rel = fp.relative_to(root).as_posix()
                    if rel not in seen:
                        seen.add(rel)
                        candidates.append(rel)
                        if len(candidates) >= 16:
                            return candidates
    return candidates


_PY_IMPORT_EXTS = {".py", ".pyi", ".pyw"}
_JS_IMPORT_EXTS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")
_JS_IMPORT_RE = re.compile(r'''(?m)^\s*(?:import\s+(?:(?:[^;\n]+?)\s+from\s+)?|export\s+[^;\n]+?\s+from\s+|(?:const|let|var)\s+[^;\n]+?\s*=\s*require\(\s*)["'](\.[^"'\r\n]+)["']''')


def _python_imports(text: str) -> list[ast.Import | ast.ImportFrom]:
    try:
        return [node for node in ast.walk(ast.parse(text)) if isinstance(node, (ast.Import, ast.ImportFrom))]
    except (SyntaxError, ValueError, RecursionError):
        imports = []
        for line in text.splitlines():
            if line.lstrip().startswith(("from ", "import ")):
                try:
                    imports.extend(node for node in ast.parse(line.strip()).body if isinstance(node, (ast.Import, ast.ImportFrom)))
                except (SyntaxError, ValueError, RecursionError):
                    continue
        return imports


_LINE_FROM = re.compile(r"^from(?:[ \t]+|(?=\.))([.\w]+)[ \t]*\bimport(?:[ \t]+|(?=\())(.*)")
_LINE_IMP = re.compile(r"^import[ \t]+(.*)")
_PY_IMPORT_NAME = re.compile(r"\s*([\w.]+)(?:\s+as\s+\w+)?\s*\Z")
_PY_QUOTE_OR_COMMENT = re.compile(r"[\"'#]")


def _closing_python_quote(line: str, quote: str, start: int) -> int:
    while (pos := line.find(quote, start)) >= 0:
        prev = pos
        while prev and line[prev - 1] == "\\":
            prev -= 1
        if (pos - prev) % 2 == 0:
            return pos
        start = pos + 1
    return -1


def _extract_python_import_targets(text: str, pkg: list[str], modules: dict[str, set[str]]) -> set[str]:
    """Scan static Python imports; not a model of runtime import resolution."""
    if "import" not in text:
        return set()
    targets: set[str] = set()
    quote_state = ""
    pending: list[str] = []
    paren = False
    for line in text.splitlines():
        if quote_state:
            close = _closing_python_quote(line, quote_state, 0)
            if close < 0:
                if len(quote_state) == 1 and not line.endswith("\\"):
                    quote_state = ""
                continue
            line = line[close + len(quote_state):]
            quote_state = ""
        if '\"\"\"' in line or "'''" in line or (line.endswith("\\") and not pending):
            pos = 0
            while match := _PY_QUOTE_OR_COMMENT.search(line, pos):
                start = match.start()
                quote = match[0]
                if quote == "#":
                    break
                if line.startswith(quote * 3, start):
                    quote *= 3
                end = _closing_python_quote(line, quote, start + len(quote))
                if end < 0:
                    if len(quote) == 3 or line.endswith("\\"):
                        quote_state = quote
                    line = line[:start]
                    break
                pos = end + len(quote)
                line = line[:start] + " " * (pos - start) + line[pos:]
        if not pending and "import" not in line and "\\" not in line:
            continue
        code = line.partition("#")[0].strip().lstrip(";").strip()
        if not pending and not any(
            seg.strip().startswith(("from ", "from\t", "from.", "import ", "import\t"))
            for seg in (code.split(";") if ";" in code else (code,))
        ):
            continue
        if code.endswith("\\"):
            pending.append(code[:-1])
            continue
        if paren and ")" not in code:
            pending.append(code)
            continue
        if pending:
            code = " ".join([*pending, code])
            pending.clear()
            paren = False
        for stmt in code.split(";"):
            stmt = stmt.strip()
            if match := _LINE_FROM.fullmatch(stmt):
                module, names = match.groups()
                if names.startswith("(") and ")" not in names:
                    pending.append(stmt)
                    paren = True
                    break
                level = len(module) - len(module.lstrip('.'))
                if level > len(pkg):
                    continue
                base = '.'.join([*(pkg[:len(pkg) - level + 1] if level else []), module[level:]]).rstrip('.')
                targets.update(modules.get(base, ()))
                names = names.strip().strip('()')
            elif match := _LINE_IMP.fullmatch(stmt):
                base, names = '', match[1]
            else:
                continue
            for name in names.split(','):
                if alias := _PY_IMPORT_NAME.fullmatch(name):
                    target = f'{base}.{alias[1]}' if base else alias[1]
                    targets.update(modules.get(target, ()))
    return targets


def _build_reverse_import_graph(root: Path, source_files: list[Path], file_cache: dict[Path, bytes], *,
                                validated_paths: dict[str, Path] | None = None) -> dict[str, set[str]]:
    root = root.resolve()
    extensions = _PY_IMPORT_EXTS.union(_JS_IMPORT_EXTS)
    paths: dict[str, Path] = {}
    cache_keys: dict[Path, Path] = {}
    if validated_paths is not None:
        paths = {rel: path for rel, path in validated_paths.items() if path.suffix.lower() in extensions}
    else:
        for path in sorted(source_files):
            try:
                resolved = path.resolve()
                if resolved.suffix.lower() in extensions and resolved.is_relative_to(root):
                    paths[resolved.relative_to(root).as_posix()] = resolved
                    cache_keys[resolved] = path
            except (ValueError, OSError, RuntimeError):
                continue
    modules: dict[str, set[str]] = {}
    for rel, path in paths.items():
        if path.suffix.lower() not in _PY_IMPORT_EXTS:
            continue
        parts = list(Path(rel).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        for name in ([parts, parts[1:]] if parts[:1] == ["src"] else [parts]):
            if name and all(part.isidentifier() for part in name):
                modules.setdefault(".".join(name), set()).add(rel)
    graph: dict[str, set[str]] = {}
    for rel, path in list(paths.items())[:500]:
        try:
            raw = file_cache.get(path)
            if raw is None and path in cache_keys:
                raw = file_cache.get(cache_keys[path])
            if raw is None:
                with path.open("rb") as stream:
                    raw = stream.read(1_048_577)
            if not raw or len(raw) > 1_048_576 or b"\x00" in raw[:1024]:
                continue
        except OSError:
            continue
        text = raw.decode("utf-8-sig", errors="replace")
        targets: set[str] = set()
        if path.suffix.lower() in _PY_IMPORT_EXTS:
            pkg = list(Path(rel).parts[:-1])
            if pkg[:1] == ["src"]:
                pkg = pkg[1:]
            targets = _extract_python_import_targets(text, pkg, modules)
        else:
            text = re.sub(r"/\*[^*]*(?:\*(?!/)[^*]*)*\*/", "\n", text)
            for match in _JS_IMPORT_RE.finditer(text):
                base = posixpath.normpath(posixpath.join(posixpath.dirname(rel), match[1]))
                for target in (base, *(base + ext for ext in _JS_IMPORT_EXTS), *(f"{base}/index{ext}" for ext in _JS_IMPORT_EXTS)):
                    if target in paths:
                        targets.add(target)
                        break
        for target in targets - {rel}:
            graph.setdefault(target, set()).add(rel)
    return graph


def find_transitive_importer_tests(root: Path, seed_files: list[str], *, source_files: list[Path],
                                    file_cache: dict[Path, bytes], max_hops: int = 3,
                                    validated_paths: dict[str, Path] | None = None) -> list[tuple[str, int]]:
    root = root.resolve()
    seeds = sorted(set(seed_files))[:200]
    if not seeds:
        return []
    graph = _build_reverse_import_graph(root, source_files, file_cache, validated_paths=validated_paths)
    seen = set(seeds)
    queue = deque((seed, 0) for seed in seeds)
    tests = []
    while queue:
        rel, hop = queue.popleft()
        if hop >= min(3, max_hops):
            continue
        for importer in sorted(graph.get(rel, ())):
            if importer in seen or len(seen) >= 200:
                continue
            seen.add(importer)
            queue.append((importer, hop + 1))
            if _is_test_file(Path(importer)):
                tests.append((importer, hop + 1))
    return sorted(tests, key=lambda item: (item[1], item[0]))


def _quote_shell_arg(arg: str) -> str:
    if re.fullmatch(r"[\w./-]+", arg):
        return arg
    if os.name == "nt":  # PowerShell: single quotes do not interpolate.
        return "'" + arg.replace("'", "''") + "'"
    return "'" + arg.replace("'", "'\"'\"'") + "'"


def _read_test_manifest(path: Path, root: Path) -> str:
    try:
        root = root.resolve()
        resolved = path.resolve()
        if not resolved.is_relative_to(root) or not resolved.is_file():
            return ""
        with resolved.open("rb") as stream:
            raw = stream.read(262_145)
        return raw.decode("utf-8-sig") if len(raw) <= 262_144 else ""
    except (OSError, UnicodeError, RuntimeError, ValueError):
        return ""


def derive_test_commands(root: Path, test_files: list[str]) -> tuple[list[str], list[str]]:
    """Suggest evidence-backed runners from the repo root; never run them here."""
    root = root.resolve()
    pyproject = _read_test_manifest(root / "pyproject.toml", root)
    config = any((root / name).is_file() for name in ("pytest.ini", ".pytest.ini", "conftest.py", "tests/conftest.py"))
    config = config or bool(re.search(r"(?im)^\s*\[tool\.pytest\.|[\"']pytest(?:[<>=!~;\[\"'])", pyproject))
    config = config or any(re.search(r"(?im)^\s*\[(?:tool:)?pytest\]\s*$", _read_test_manifest(root / name, root))
                           for name in ("setup.cfg", "tox.ini"))
    grouped: dict[str, list[str]] = {}
    unknown: list[str] = []
    for rel in test_files:
        path = root / rel
        runner = ""
        try:
            resolved_path = path.resolve()
            accepted = resolved_path.is_relative_to(root) and resolved_path.is_file()
        except (OSError, RuntimeError, ValueError):
            accepted = False
        if not accepted or any(ord(ch) < 32 or ch in "‘’“”`" for ch in rel):
            unknown.append(rel)
            continue
        if path.suffix == ".py":
            if config:
                runner = "python -m pytest -q --"
            else:
                txt = _read_test_manifest(resolved_path, root)
                imports = {name for node in _python_imports(txt) for name in (
                    [alias.name.split(".")[0] for alias in node.names] if isinstance(node, ast.Import)
                    else [(node.module or "").split(".")[0]] if not node.level else [])}
                if "pytest" in imports:
                    runner = "python -m pytest -q --"
                elif "unittest" in imports:
                    runner = "python -m unittest"
        elif path.suffix.lower() in _JS_IMPORT_EXTS and path.suffix.lower() not in {".jsx", ".tsx"}:
            for parent in resolved_path.parents:
                manifest_path = parent / "package.json"
                if manifest_path.is_file():
                    try:
                        manifest = json.loads(_read_test_manifest(manifest_path, root))
                    except (ValueError, RecursionError):
                        break
                    if not isinstance(manifest, dict):
                        break
                    scripts = manifest.get("scripts")
                    script = str(scripts.get("test", "")).strip() if isinstance(scripts, dict) else ""
                    deps = {key for name in ("devDependencies", "dependencies")
                            if isinstance(table := manifest.get(name), dict) for key in table}
                    if parent == root:
                        if re.fullmatch(r"vitest(?: run)?", script) or (not script and "vitest" in deps):
                            runner = "npx --no-install vitest run --"
                        elif script == "jest" or (not script and "jest" in deps):
                            runner = "npx --no-install jest --runTestsByPath --"
                        elif script == "node --test" and path.suffix in {".js", ".mjs", ".cjs"}:
                            runner = "node --test --"
                    break
                if parent == root:
                    if path.suffix in {".js", ".mjs", ".cjs"} and re.search(
                        r'''(?m)^\s*(?:import\s+[^;\n]*?from\s+|(?:const|let|var)\s+[^;\n]*?=\s*require\(\s*)["']node:test["']''',
                        _read_test_manifest(resolved_path, root),
                    ):
                        runner = "node --test --"
                    break
        if runner:
            grouped.setdefault(runner, []).append(_quote_shell_arg(f"./{rel}" if rel.startswith("-") else rel))
        else:
            unknown.append(rel)
    return [f"{runner} {' '.join(paths)}" for runner, paths in grouped.items()], unknown


_REF_LINE_RE = re.compile(r"^\[(def|ref)\]\s+(.+?):(\d+)\|(.*)$")
_CSHARP_TS_IFACE_BASES_RE = re.compile(
    r"\b(?:class|record|struct)\s+([A-Za-z_]\w*)(?:<[^>]+>)?\s*(?::|implements)\s*([^{;]+)"
)
_PY_IFACE_BASES_RE = re.compile(r"\bclass\s+([A-Za-z_]\w*)\s*\(([^)]+)\)\s*:")
_DI_REG_RE = re.compile(
    r"\bAdd(?:Singleton|Scoped|Transient|KeyedSingleton|KeyedScoped|KeyedTransient)\s*<\s*([A-Za-z_]\w*)\s*,\s*([A-Za-z_]\w*)\s*>"
)


def _parse_ref_hits(ref_text: str) -> list[tuple[str, str, int, str]]:
    """Parse `[def|ref] rel_path:line|snippet` rows from `find_references` output."""
    out: list[tuple[str, str, int, str]] = []
    for ln in ref_text.splitlines():
        m = _REF_LINE_RE.match(ln.strip())
        if not m:
            continue
        tag, rel, lineno_s, snippet = m.group(1), m.group(2).replace("\\", "/"), m.group(3), m.group(4)
        try:
            lineno = int(lineno_s)
        except ValueError:
            continue
        out.append((tag, rel, lineno, snippet))
    return out


_CONTAINER_SYMBOL_KINDS = frozenset({
    "class",
    "struct",
    "record",
    "record_class",
    "record_struct",
    "interface",
    "enum",
    "enum_class",
    "trait",
    "impl",
    "namespace",
    "top_level",
    "module",
    "type",
})


def _resolve_enclosing_symbol(
    root_path: Path,
    rel_path: str,
    line_no: int,
    *,
    allow_container_fallback: bool = False,
    index_dir: Path | None = None,
) -> str | None:
    """Resolve the innermost enclosing callable symbol at `rel_path:line_no`.

    Avoids falling back to broad container classes/structs during transitive caller
    hops (which would otherwise fan out to unrelated lexical references of the class).
    """
    fpath = root_path / rel_path
    if not fpath.is_file() or _is_test_file(fpath):
        return None
    try:
        idx = get_or_build_index(fpath, index_dir=index_dir)
    except (OSError, ValueError):
        return None
    best_callable: tuple[int, str] | None = None
    best_container: tuple[int, str] | None = None
    for sym in idx.symbols:
        if sym.kind in {"namespace", "top_level"}:
            continue
        if sym.start_line <= line_no <= sym.end_line:
            span = sym.end_line - sym.start_line
            if sym.kind not in _CONTAINER_SYMBOL_KINDS:
                if best_callable is None or span < best_callable[0]:
                    best_callable = (span, sym.qualname)
            elif allow_container_fallback:
                if best_container is None or span < best_container[0]:
                    best_container = (span, sym.qualname)
    if best_callable is not None:
        return best_callable[1]
    if best_container is not None:
        return best_container[1]
    return None


_CS_RECEIVER_KEYWORDS = frozenset({
    "get", "set", "init", "where", "new", "as", "is", "in", "out", "ref",
    "return", "await", "class", "interface", "struct", "record", "public",
    "private", "protected", "internal", "static", "readonly", "const", "void",
    "null", "true", "false", "default", "this", "base",
})


def _read_cached_text(fpath: Path, file_cache: dict[Path, bytes] | None) -> str | None:
    raw: bytes | None = file_cache.get(fpath) if file_cache is not None else None
    if raw is None:
        try:
            if fpath.stat().st_size > 1_048_576:
                return None
            raw = fpath.read_bytes()
        except OSError:
            return None
        if file_cache is not None:
            file_cache[fpath] = raw
    if not raw:
        return None
    return raw.decode("utf-8", errors="replace")


def _discover_interface_di_relations(
    root_path: Path,
    sym: str,
    hits: list[tuple[str, str, int, str]],
    *,
    source_files: list[Path] | None = None,
    file_cache: dict[Path, bytes] | None = None,
) -> list[tuple[str, str]]:
    """Discover interface/implementation and DI registration companion symbols across repo files (bounded, non-LSP)."""
    related: list[tuple[str, str]] = []
    seen: set[str] = {sym}
    cls_part, method_part = (sym.rsplit(".", 1)[0], sym.rsplit(".", 1)[1]) if "." in sym else (sym, "")
    cls_leaf = cls_part.rsplit(".", 1)[-1]
    is_iface = bool(re.match(r"^I[A-Z][A-Za-z0-9_]*$", cls_leaf))

    def _add_rel(target_type: str, reason: str) -> None:
        if not target_type or target_type == cls_leaf:
            return
        cand = f"{target_type}.{method_part}" if method_part else target_type
        if cand not in seen:
            seen.add(cand)
            related.append((cand, reason))

    # 1. Inspect class definitions in files where `sym` is defined to find base interfaces (e.g. `class Foo : IFoo`)
    def_files = {rel for tag, rel, _, _ in hits if tag == "def"}
    for rel in sorted(def_files)[:4]:
        fpath = root_path / rel
        if not fpath.is_file():
            continue
        text = _read_cached_text(fpath, file_cache)
        if not text:
            continue
        for m in _CSHARP_TS_IFACE_BASES_RE.finditer(text):
            if m.group(1) != cls_leaf:
                continue
            for base in re.findall(r"\b(I[A-Z][A-Za-z0-9_]*)\b", m.group(2)):
                _add_rel(base, f"interface of {cls_leaf}")
        for m in _PY_IFACE_BASES_RE.finditer(text):
            if m.group(1) != cls_leaf:
                continue
            for base in re.findall(r"\b([A-Za-z_]\w*)\b", m.group(2)):
                if re.match(r"^I[A-Z]", base) or base.endswith(("Interface", "Protocol")):
                    _add_rel(base, f"interface of {cls_leaf}")

    # 2. Scan repo code files (using fast byte pre-filter) for DI registrations & interface implementations
    # This works even when `sym` is `IFoo.Method` or when DI registrations were truncated past top-K hits.
    cls_bytes = cls_leaf.encode("utf-8")
    scan_files = source_files if source_files is not None else []
    for fpath in scan_files:
        raw: bytes | None = file_cache.get(fpath) if file_cache is not None else None
        if raw is None:
            try:
                if fpath.stat().st_size > 1_048_576:
                    continue
                raw = fpath.read_bytes()
            except OSError:
                continue
            if file_cache is not None:
                file_cache[fpath] = raw
        if not raw or cls_bytes not in raw:
            continue
        text = raw.decode("utf-8", errors="replace")
        for m in _DI_REG_RE.finditer(text):
            iface, impl = m.group(1), m.group(2)
            if is_iface and iface == cls_leaf:
                _add_rel(impl, f"DI impl of {cls_leaf}")
            elif not is_iface and impl == cls_leaf:
                _add_rel(iface, f"DI interface of {cls_leaf}")
        for m in _CSHARP_TS_IFACE_BASES_RE.finditer(text):
            impl_cls, bases = m.group(1), m.group(2)
            if is_iface and re.search(rf"\b{re.escape(cls_leaf)}\b", bases):
                _add_rel(impl_cls, f"impl of {cls_leaf}")
            elif not is_iface and impl_cls == cls_leaf:
                for base in re.findall(r"\b(I[A-Z][A-Za-z0-9_]*)\b", bases):
                    _add_rel(base, f"interface of {cls_leaf}")
        if len(related) >= 6:
            break

    # 3. Fallback: also inspect hits snippets when source_files was not provided
    if is_iface and not scan_files:
        for _, _, _, snippet in hits:
            for m in _DI_REG_RE.finditer(snippet):
                if m.group(1) == cls_leaf:
                    _add_rel(m.group(2), f"DI impl of {cls_leaf}")
            m_cls = _CSHARP_TS_IFACE_BASES_RE.search(snippet)
            if m_cls and re.search(rf"\b{re.escape(cls_leaf)}\b", m_cls.group(2)):
                _add_rel(m_cls.group(1), f"impl of {cls_leaf}")

    return related[:6]


def _extract_typed_receivers_in_text(text: str, owner_types: set[str]) -> dict[str, str]:
    """Map local variable/field/param names in `text` to the matched owner type (for DI/typed call tracking)."""
    if not owner_types:
        return {}
    types_alt = "|".join(re.escape(t) for t in sorted(owner_types, key=len, reverse=True))
    receivers: dict[str, str] = {}
    # C#/Java field, param, or local declaration: `IADSendService _adSend`, `ADSendService? svc`
    for m in re.finditer(rf"\b({types_alt})\??\s+([A-Za-z_]\w*)\b", text):
        tname, vname = m.group(1), m.group(2)
        if vname not in _CS_RECEIVER_KEYWORDS and vname not in owner_types:
            receivers[vname] = tname
    # TS/Python type annotation: `ad_send: IADSendService`
    for m in re.finditer(rf"\b([A-Za-z_]\w*)\s*:\s*({types_alt})\b", text):
        vname, tname = m.group(1), m.group(2)
        if vname not in _CS_RECEIVER_KEYWORDS and vname not in owner_types:
            receivers[vname] = tname
    # DI service locator: `var svc = sp.GetRequiredService<IADSendService>()`
    for m in re.finditer(
        rf"\b([A-Za-z_]\w*)\s*=\s*[^\n;]*Get(?:Required)?Service\s*<\s*({types_alt})\s*>",
        text,
    ):
        vname, tname = m.group(1), m.group(2)
        if vname not in _CS_RECEIVER_KEYWORDS:
            receivers[vname] = tname
    return receivers


def _split_top_level_commas(s: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth_p = depth_a = depth_b = depth_c = 0
    in_quote: str | None = None
    i = 0
    while i < len(s):
        ch = s[i]
        if in_quote is not None:
            buf.append(ch)
            if ch == "\\" and i + 1 < len(s):
                i += 1
                buf.append(s[i])
            elif ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in {'"', "'"}:
            in_quote = ch
            buf.append(ch)
        elif ch == "(":
            depth_p += 1
            buf.append(ch)
        elif ch == ")":
            depth_p = max(0, depth_p - 1)
            buf.append(ch)
        elif ch == "<":
            depth_a += 1
            buf.append(ch)
        elif ch == ">":
            depth_a = max(0, depth_a - 1)
            buf.append(ch)
        elif ch == "[":
            depth_b += 1
            buf.append(ch)
        elif ch == "]":
            depth_b = max(0, depth_b - 1)
            buf.append(ch)
        elif ch == "{":
            depth_c += 1
            buf.append(ch)
        elif ch == "}":
            depth_c = max(0, depth_c - 1)
            buf.append(ch)
        elif ch == "," and depth_p == 0 and depth_a == 0 and depth_b == 0 and depth_c == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_sig_arity(sig: str, method_name: str) -> tuple[int, int | None] | None:
    """Compute (min_args, max_args) from a method signature; max_args=None means variadic."""
    m = re.search(rf"\b{re.escape(method_name)}\s*(?:<[^>]+>)?\s*\(", sig)
    if not m:
        return None
    start = m.end()
    depth = 1
    i = start
    while i < len(sig) and depth > 0:
        if sig[i] == "(":
            depth += 1
        elif sig[i] == ")":
            depth -= 1
        i += 1
    if depth != 0:
        return None
    inner = sig[start : i - 1].strip()
    if not inner:
        return (0, 0)
    params = _split_top_level_commas(inner)
    # Strip Python `self`/`cls` or C# `this ` extension receiver
    if params and params[0] in {"self", "cls"}:
        params = params[1:]
    min_args = 0
    variadic = False
    for p in params:
        pl = p.strip()
        if pl.startswith(("params ", "*", "...")) or " params " in pl:
            variadic = True
            continue
        if "=" not in pl:
            min_args += 1
    return (min_args, None if variadic else len(params))


def _count_call_args(snippet: str, method_name: str) -> int | None:
    """Count top-level arguments in a single-line call `method_name(...)`."""
    m = re.search(rf"\b{re.escape(method_name)}\s*(?:<[^>]+>)?\s*\(", snippet)
    if not m:
        return None
    start = m.end()
    depth = 1
    in_quote: str | None = None
    i = start
    while i < len(snippet) and depth > 0:
        ch = snippet[i]
        if in_quote is not None:
            if ch == "\\" and i + 1 < len(snippet):
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
        elif ch in {'"', "'"}:
            in_quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        i += 1
    if depth != 0:
        return None
    inner = snippet[start : i - 1].strip()
    if not inner:
        return 0
    return len(_split_top_level_commas(inner))


def _detect_method_overloads(
    root_path: Path,
    owner_types: set[str],
    method_name: str,
    def_files: set[str],
    *,
    index_dir: Path | None = None,
) -> list[tuple[str, int, int, int | None, str]]:
    """Collect overload definitions of `method_name` in `owner_types` across `def_files`."""
    overloads: list[tuple[str, int, int, int | None, str]] = []
    seen_loc: set[tuple[str, int]] = set()
    for rel in sorted(def_files)[:4]:
        fpath = root_path / rel
        if not fpath.is_file():
            continue
        try:
            idx = get_or_build_index(fpath, index_dir=index_dir)
        except (OSError, ValueError):
            continue
        for s in idx.symbols:
            if s.name != method_name or s.kind in _CONTAINER_SYMBOL_KINDS:
                continue
            parent = s.qualname.rsplit(".", 1)[0].rsplit(".", 1)[-1] if "." in s.qualname else ""
            if owner_types and parent and parent not in owner_types:
                continue
            if (rel, s.start_line) in seen_loc:
                continue
            seen_loc.add((rel, s.start_line))
            arity = _parse_sig_arity(s.sig, method_name)
            min_a, max_a = arity if arity is not None else (0, None)
            overloads.append((rel, s.start_line, min_a, max_a, s.sig))
    return overloads


def _refine_member_refs_with_types_and_overloads(
    root_path: Path,
    sym: str,
    ref_text: str,
    owner_types: set[str],
    *,
    file_cache: dict[Path, bytes] | None = None,
    index_dir: Path | None = None,
    max_bytes: int = 1400,
) -> tuple[str, list[tuple[str, str, int, str]]]:
    """Rank/filter qualified member refs by DI/typed receiver context and annotate method overloads."""
    hits = _parse_ref_hits(ref_text)
    if "." not in sym or not hits or not owner_types:
        return ref_text, hits

    method_name = sym.rsplit(".", 1)[-1]
    def_files = {rel for tag, rel, _, _ in hits if tag == "def"}
    overloads = _detect_method_overloads(root_path, owner_types, method_name, def_files, index_dir=index_dir)

    file_receivers_cache: dict[str, tuple[dict[str, str], bool]] = {}
    type_word_res = [re.compile(rf"\b{re.escape(t)}\b") for t in owner_types]
    method_call_pat = re.escape(method_name)

    def _file_type_info(rel: str) -> tuple[dict[str, str], bool]:
        cached = file_receivers_cache.get(rel)
        if cached is not None:
            return cached
        text = _read_cached_text(root_path / rel, file_cache) or ""
        has_type = any(rx.search(text) for rx in type_word_res)
        recs = _extract_typed_receivers_in_text(text, owner_types) if has_type else {}
        file_receivers_cache[rel] = (recs, has_type)
        return recs, has_type

    # (tier, label, orig_tag, rel, lineno, snippet, arity_note)
    scored: list[tuple[int, str, str, str, int, str, str]] = []
    for tag, rel, lineno, snippet in hits:
        if tag == "def":
            scored.append((0, "[def]", tag, rel, lineno, snippet, ""))
            continue
        recs, has_type = _file_type_info(rel)
        tier = 3
        label = "[ref:lexical]"
        # Check typed receiver call: `<var>.Method(` or `<var>?.Method(`
        m_recv = re.search(rf"\b([A-Za-z_]\w*)\s*\??\.\s*{method_call_pat}\b", snippet)
        if m_recv:
            rname = m_recv.group(1)
            if rname in recs:
                rtype = recs[rname]
                tier = 1
                label = "[ref:di]" if re.match(r"^I[A-Z]", rtype) else "[ref:typed]"
            elif rname in owner_types:
                tier = 1
                label = "[ref:typed]"
            elif rname in {"this", "base", "self"} and rel in def_files:
                tier = 1
                label = "[ref:typed]"
        elif rel in def_files:
            tier = 1
            label = "[ref:typed]"
        if tier == 3 and has_type:
            tier = 2
            label = "[ref:type-ctx]"

        arity_note = ""
        if len(overloads) > 1:
            argc = _count_call_args(snippet, method_name)
            if argc is not None:
                matched_lines = [
                    f"L{ol_ln}"
                    for _, ol_ln, min_a, max_a, _ in overloads
                    if argc >= min_a and (max_a is None or argc <= max_a)
                ]
                if matched_lines:
                    arity_note = f" [arity={argc}->{','.join(matched_lines[:3])}]"
                else:
                    arity_note = f" [arity={argc}]"
        scored.append((tier, label, tag, rel, lineno, snippet, arity_note))

    has_typed_or_ctx = any(item[0] in (1, 2) for item in scored)
    lexical_omitted = 0
    kept: list[tuple[int, str, str, str, int, str, str]] = []
    for item in scored:
        if has_typed_or_ctx and item[0] == 3:
            lexical_omitted += 1
            continue
        kept.append(item)

    kept.sort(key=lambda it: (it[0], it[3], it[4]))

    lines_out: list[str] = []
    first_hdr = ref_text.splitlines()[0] if ref_text else f"[frostbyte refs: {sym}]"
    lines_out.append(first_hdr)
    if len(overloads) > 1:
        ol_parts = []
        for _, ol_ln, min_a, max_a, ol_sig in overloads[:5]:
            arity_s = f"{min_a}+" if max_a is None else (f"{min_a}" if min_a == max_a else f"{min_a}-{max_a}")
            ol_parts.append(f"L{ol_ln}({arity_s}a): {ol_sig[:70]}")
        lines_out.append("Overloads: " + " | ".join(ol_parts))

    filtered_hits: list[tuple[str, str, int, str]] = []
    for _, label, orig_tag, rel, lineno, snippet, arity_note in kept:
        lines_out.append(f"{label} {rel}:{lineno}|{snippet}{arity_note}")
        filtered_hits.append((orig_tag, rel, lineno, snippet))
    if lexical_omitted > 0:
        owners_s = "/".join(sorted(owner_types)[:3])
        lines_out.append(f"(+{lexical_omitted} unrelated lexical match(es) in files without {owners_s} filtered)")

    return cap_utf8_bytes("\n".join(lines_out), max_bytes=max_bytes), filtered_hits


def analyze_impact(
    *,
    root: str = ".",
    symbols: list[str] | None = None,
    include_tests: bool = True,
    depth: int = 2,
    max_bytes: int = 8400,
    index_dir: Path | None = None,
    telemetry: dict[str, int] | None = None,
) -> str:
    """Analyze git diff (or explicit symbols) -> changed symbols, cross-file callers (bounded hops + DI/interface), and related tests."""
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        return f"[fb_impact: directory not found: {root_path}]"

    eff_depth = max(1, min(3, int(depth)))
    target_symbols: list[str] = [str(s).strip() for s in (symbols or []) if str(s).strip()]
    changed_files: list[str] = []
    changed_sym_lines: list[str] = []
    deleted_symbols: list[_DeletedSymbolItem] = []
    moved_or_deleted_modules: list[tuple[str, str | None]] = []

    if not target_symbols:
        new_map, old_del_map, err = _git_changed_file_hunks(root_path)
        if err:
            return f"[fb_impact: {err}; pass explicit symbols=[...] to analyze without git]"
        untracked_files = _git_untracked_files(root_path)
        ns_changes = _git_name_status_changes(root_path)

        deleted_files_raw = [old_p for kind, old_p, _ in ns_changes if kind == "D"]
        added_files_raw = [old_p for kind, old_p, _ in ns_changes if kind == "A"]
        renamed_pairs: list[tuple[str, str]] = [
            (old_p, new_p) for kind, old_p, new_p in ns_changes if kind == "R" and new_p
        ]
        head_indices: dict[str, FileSymbolIndex] = {}
        head_raw_bytes: dict[str, bytes] = {}
        head_reads = 0

        def _load_head_index(rel_p: str) -> FileSymbolIndex | None:
            nonlocal head_reads
            if rel_p in head_indices:
                return head_indices[rel_p]
            if head_reads >= 40:
                return None
            head_reads += 1
            raw_old = _git_show_head_bytes(root_path, rel_p)
            if raw_old is None:
                return None
            head_raw_bytes[rel_p] = raw_old
            try:
                idx_old = build_index_from_bytes(rel_p, raw_old)
            except ValueError:
                return None
            head_indices[rel_p] = idx_old
            return idx_old

        for d_rel in deleted_files_raw:
            _load_head_index(d_rel)

        unpaired_candidates = sorted(set(added_files_raw) | set(untracked_files))
        inferred_renames, paired_old_set, paired_new_set = _match_unpaired_renames(
            root_path,
            deleted_files_raw,
            unpaired_candidates,
            head_indices,
            head_raw_bytes,
            index_dir=index_dir,
        )
        renamed_pairs.extend(inferred_renames)
        renamed_new_to_old = {new_p: old_p for old_p, new_p in renamed_pairs}
        deleted_files = [d for d in deleted_files_raw if d not in paired_old_set]
        deleted_set = set(deleted_files)
        untracked_files = [u for u in untracked_files if u not in paired_new_set and u not in deleted_set]

        seen_del_keys: set[tuple[str, str]] = set()
        seen_syms: set[str] = set()

        def _add_deleted(sym_entry: SymbolEntry, old_rel: str, reason: str, exclude_self: bool = False) -> None:
            key = (old_rel, sym_entry.qualname)
            if key in seen_del_keys or len(deleted_symbols) >= 24:
                return
            seen_del_keys.add(key)
            deleted_symbols.append(
                _DeletedSymbolItem(
                    qualname=sym_entry.qualname,
                    kind=sym_entry.kind,
                    old_rel=old_rel,
                    reason=reason,
                    exclude_self_rel=exclude_self,
                )
            )

        # 1. Deleted files (staged git rm, unstaged rm, or staged git rm --cached)
        for d_rel in deleted_files:
            old_idx = _load_head_index(d_rel)
            if old_idx is None or old_idx.lang == "text":
                continue
            old_syms = _comparable_symbol_map(old_idx)
            on_disk = (root_path / d_rel).is_file()
            for sym_e in old_syms.values():
                _add_deleted(sym_e, d_rel, "deleted file", exclude_self=on_disk)
            moved_or_deleted_modules.append((d_rel, None))
            if old_syms:
                names_preview = ", ".join(list(old_syms.keys())[:6])
                changed_sym_lines.append(f"- `{d_rel}` (deleted file): removed {names_preview}")
            else:
                changed_sym_lines.append(f"- `{d_rel}` (deleted file)")

        # 2. Renamed files (staged git mv or inferred unstaged/low-similarity rename)
        for old_rel, new_rel in renamed_pairs:
            old_idx = _load_head_index(old_rel)
            new_fpath = root_path / new_rel
            new_idx: FileSymbolIndex | None = None
            if new_fpath.is_file():
                try:
                    new_idx = get_or_build_index(new_fpath, index_dir=index_dir)
                except (OSError, ValueError):
                    new_idx = None
            old_syms = _comparable_symbol_map(old_idx) if old_idx is not None else {}
            new_syms = _comparable_symbol_map(new_idx) if new_idx is not None else {}
            removed_in_rename = [s for q, s in old_syms.items() if q not in new_syms]
            for sym_e in removed_in_rename:
                _add_deleted(sym_e, old_rel, f"removed in rename -> `{new_rel}`")
            if (old_idx is not None and old_idx.lang != "text") or (new_idx is not None and new_idx.lang != "text"):
                moved_or_deleted_modules.append((old_rel, new_rel))
            mod_syms_in_rename: list[str] = []
            if new_idx is not None and new_rel in new_map:
                new_line_set = set(new_map.get(new_rel, ()))
                for sym in new_idx.symbols:
                    if sym.kind == "namespace":
                        continue
                    if any(sym.start_line <= ln <= sym.end_line for ln in new_line_set):
                        mod_syms_in_rename.append(f"{sym.qualname} ({sym.kind} L{sym.start_line}-{sym.end_line})")
                        if sym.qualname not in seen_syms and len(target_symbols) < 12:
                            seen_syms.add(sym.qualname)
                            target_symbols.append(sym.qualname)
            note_parts: list[str] = []
            if mod_syms_in_rename:
                note_parts.append("modified " + ", ".join(mod_syms_in_rename[:4]))
            if removed_in_rename:
                note_parts.append("removed " + ", ".join(s.qualname for s in removed_in_rename[:6]))
            suffix = f": {'; '.join(note_parts)}" if note_parts else ""
            changed_sym_lines.append(f"- `{old_rel}` -> `{new_rel}` (renamed){suffix}")

        # 3. Modified files (new hunks + deleted symbols from old_del_map)
        all_hunk_files = sorted((set(new_map.keys()) | set(old_del_map.keys())) - set(renamed_new_to_old.keys()))
        if not all_hunk_files and not untracked_files and not deleted_symbols and not moved_or_deleted_modules:
            status_entries = _git_status_entries(root_path)
            if status_entries:
                preview_items = [f"{p} ({st})" for st, p in status_entries[:8]]
                if len(status_entries) > 8:
                    preview_items.append(f"+{len(status_entries) - 8} more")
                preview = ", ".join(preview_items)
                return (
                    f"[fb_impact: working tree has {len(status_entries)} dirty git entry(ies) "
                    f"without text hunk diffs (e.g. deleted/binary/mode-only/submodule): {preview}; "
                    "pass symbols=[...] to inspect specific symbols]"
                )
            return "[fb_impact: working tree clean (no modified or untracked files); pass symbols=[...] to inspect specific symbols]"

        changed_files = sorted(
            set(all_hunk_files)
            | set(untracked_files)
            | set(deleted_files)
            | {new_p for _, new_p in renamed_pairs}
            | {old_p for old_p, _ in renamed_pairs}
        )
        for rel in all_hunk_files:
            fpath = root_path / rel
            if not fpath.is_file():
                continue
            new_line_set = set(new_map.get(rel, ()))
            old_line_set = set(old_del_map.get(rel, ()))
            try:
                idx = get_or_build_index(fpath, index_dir=index_dir)
            except (OSError, ValueError):
                continue

            removed_in_file: list[SymbolEntry] = []
            old_touched_quals: set[str] = set()
            if old_line_set and idx.lang != "text":
                old_idx = _load_head_index(rel)
                if old_idx is not None:
                    old_syms = _comparable_symbol_map(old_idx)
                    new_syms = _comparable_symbol_map(idx)
                    for q, old_s in old_syms.items():
                        if q not in new_syms:
                            removed_in_file.append(old_s)
                            _add_deleted(old_s, rel, f"removed from `{rel}`")
                        elif any(old_s.start_line <= ln <= old_s.end_line for ln in old_line_set):
                            old_touched_quals.add(q)

            file_syms: list[str] = []
            for sym in idx.symbols:
                if sym.kind == "namespace":
                    continue
                touched_new = any(sym.start_line <= ln <= sym.end_line for ln in new_line_set)
                touched_old = sym.qualname in old_touched_quals
                if touched_new or touched_old:
                    file_syms.append(f"{sym.qualname} ({sym.kind} L{sym.start_line}-{sym.end_line})")
                    if sym.qualname not in seen_syms and len(target_symbols) < 12:
                        seen_syms.add(sym.qualname)
                        target_symbols.append(sym.qualname)
            if file_syms or removed_in_file:
                desc_parts: list[str] = []
                if file_syms:
                    desc_parts.append(", ".join(file_syms[:6]))
                if removed_in_file:
                    desc_parts.append("removed: " + ", ".join(s.qualname for s in removed_in_file[:6]))
                changed_sym_lines.append(f"- `{rel}`: {'; '.join(desc_parts)}")
            else:
                changed_sym_lines.append(f"- `{rel}`: (no enclosing code symbols)")
        for rel in untracked_files[:20]:
            if rel in all_hunk_files:
                continue
            fpath = root_path / rel
            if not fpath.is_file():
                changed_sym_lines.append(f"- `{rel}` (untracked)")
                continue
            file_syms = []
            try:
                idx = get_or_build_index(fpath, index_dir=index_dir)
            except (OSError, ValueError):
                idx = None
            if idx is not None and idx.lang != "text":
                for sym in idx.symbols:
                    if sym.kind in {"namespace", "top_level"}:
                        continue
                    file_syms.append(f"{sym.qualname} ({sym.kind} L{sym.start_line}-{sym.end_line})")
                    if sym.qualname not in seen_syms and len(target_symbols) < 12:
                        seen_syms.add(sym.qualname)
                        target_symbols.append(sym.qualname)
                    if len(file_syms) >= 6:
                        break
            if file_syms:
                changed_sym_lines.append(f"- `{rel}` (untracked): {', '.join(file_syms)}")
            else:
                changed_sym_lines.append(f"- `{rel}` (untracked)")

    parts: list[str] = [
        f"[fb_impact: root={root_path.name} | depth={eff_depth} | mode=typed-receiver+enclosing-symbol (DI/interface+overload-aware, non-LSP)]"
    ]
    if changed_sym_lines:
        parts.append("\n## Changed Files & Symbols")
        parts.extend(changed_sym_lines[:20])

    ref_files: set[str] = set()
    transitive_ref_files: set[str] = set()
    def_files: set[str] = set()
    symbol_test_reach: dict[str, set[str]] = {sym: set() for sym in target_symbols[:10]}
    symbol_is_test_defined: set[str] = set()
    caller_origins: dict[str, set[str]] = {sym: {sym} for sym in target_symbols[:10]}

    def note_test_refs(hits: list[tuple[str, str, int, str]], via: str) -> None:
        if include_tests:
            tests = {rel for tag, rel, _, _ in hits if tag == "ref" and _is_test_file(Path(rel))}
            for origin in caller_origins.get(via, ()):
                symbol_test_reach[origin].update(tests)

    visited_syms: set[str] = set(target_symbols[:10])
    hop_frontier: list[tuple[str, str]] = []  # (caller_sym, via_sym)
    di_notes: list[str] = []
    di_extra_syms: list[tuple[str, str, set[str]]] = []
    need_code_scan = bool(target_symbols or deleted_symbols or moved_or_deleted_modules)
    shared_code_files = _iter_source_files(root_path, code_only=True) if need_code_scan else []
    shared_file_cache: dict[Path, bytes] = {}
    py_ctx_cache: dict[str, _PyFileContext | None] = {}
    js_ts_ctx_cache: dict[str, _JsTsFileContext] = {}

    if deleted_symbols or moved_or_deleted_modules:
        del_section_lines: list[str] = []
        rank_order = {"caller": 0, "import": 1, "name-ref:unverified": 2}
        for item in deleted_symbols[:20]:
            _, d_ref_text, _, _, _ = find_references(
                item.qualname,
                root_path,
                limit=24,
                max_bytes=2800,
                index_dir=index_dir,
                code_only=True,
                truncation_hint="use fb_refs(symbol=..., limit=...) for full list",
                source_files=shared_code_files,
                file_cache=shared_file_cache,
            )
            raw_d_hits = _parse_ref_hits(d_ref_text)
            classified: list[tuple[str, str, int, str]] = []
            seen_locs: set[tuple[str, int]] = set()
            alias_candidate_files: set[str] = set()
            for tag, rel, lineno, snippet in raw_d_hits:
                if tag == "def":
                    continue
                if item.exclude_self_rel and rel == item.old_rel:
                    continue
                kind_lbl = _classify_deleted_symbol_hit(
                    root_path,
                    rel,
                    lineno,
                    snippet,
                    item.qualname,
                    item.old_rel,
                    file_cache=shared_file_cache,
                    py_ctx_cache=py_ctx_cache,
                    js_ts_ctx_cache=js_ts_ctx_cache,
                )
                classified.append((kind_lbl, rel, lineno, snippet))
                seen_locs.add((rel, lineno))
                ref_files.add(rel)
                if kind_lbl == "import":
                    alias_candidate_files.add(rel)
            if "." not in item.qualname:
                for rel in sorted(alias_candidate_files):
                    for a_ln, a_snip in _find_aliased_symbol_calls(
                        root_path,
                        rel,
                        item.qualname,
                        item.old_rel,
                        file_cache=shared_file_cache,
                        py_ctx_cache=py_ctx_cache,
                        js_ts_ctx_cache=js_ts_ctx_cache,
                    ):
                        if (rel, a_ln) in seen_locs:
                            continue
                        seen_locs.add((rel, a_ln))
                        classified.append(("caller", rel, a_ln, a_snip))
                        ref_files.add(rel)
            n_call = sum(1 for k, _, _, _ in classified if k == "caller")
            n_imp = sum(1 for k, _, _, _ in classified if k == "import")
            n_ref = sum(1 for k, _, _, _ in classified if k == "name-ref:unverified")
            if classified:
                summary_bits: list[str] = []
                if n_call:
                    summary_bits.append(f"{n_call} caller(s)")
                if n_imp:
                    summary_bits.append(f"{n_imp} import(s)")
                if n_ref:
                    summary_bits.append(f"{n_ref} name-ref(s) (unverified)")
                del_section_lines.append(
                    f"- `{item.qualname}` ({item.kind}, {item.reason}) -- {', '.join(summary_bits)}"
                )
                for k_lbl, rel, lineno, snippet in classified[:12]:
                    del_section_lines.append(f"  [{k_lbl}] {rel}:{lineno}|{snippet}")
                if len(classified) > 12:
                    del_section_lines.append(f"  (+{len(classified) - 12} more refs; use fb_refs)")
            else:
                del_section_lines.append(
                    f"- `{item.qualname}` ({item.kind}, {item.reason}) -- 0 external refs found"
                )

        stale_import_lines: list[str] = []
        for old_rel, new_rel in moved_or_deleted_modules[:12]:
            stale_hits = _find_stale_module_imports(
                root_path,
                old_rel,
                new_rel,
                shared_code_files,
                file_cache=shared_file_cache,
                py_ctx_cache=py_ctx_cache,
            )
            if not stale_hits:
                continue
            hdr = f"`{old_rel}` -> `{new_rel}`" if new_rel else f"`{old_rel}` (deleted)"
            stale_import_lines.append(f"- Stale module imports for {hdr} -- {len(stale_hits)} import(s)")
            for rel, lineno, snippet in stale_hits[:10]:
                stale_import_lines.append(f"  [import] {rel}:{lineno}|{snippet}")
                ref_files.add(rel)

        if del_section_lines or stale_import_lines:
            parts.append("\n## Deleted / Removed Symbols & Blast Radius")
            parts.append(
                "Legend: `[caller]` direct/typed call | `[import]` import/re-export | `[name-ref:unverified]` non-call or unverified receiver/name match"
            )
            parts.extend(del_section_lines)
            if stale_import_lines:
                parts.extend(stale_import_lines)

    if target_symbols or not (deleted_symbols or moved_or_deleted_modules):
        parts.append("\n## Callers / References (hop 1)")
    if not target_symbols and not (deleted_symbols or moved_or_deleted_modules):
        parts.append("(no symbols identified)")
    elif target_symbols:
        hop1_budget = int((max_bytes - 1600) * (0.62 if eff_depth > 1 else 1.0))
        per_sym_budget = max(512, hop1_budget // max(1, min(len(target_symbols), 8)))
        for sym in target_symbols[:10]:
            is_member = "." in sym
            _, ref_text, _, _, _ = find_references(
                sym,
                root_path,
                limit=24 if is_member else 10,
                max_bytes=min(2800 if is_member else 1400, per_sym_budget * (2 if is_member else 1)),
                index_dir=index_dir,
                code_only=True,
                truncation_hint="use fb_refs(symbol=..., limit=...) for full list",
                source_files=shared_code_files,
                file_cache=shared_file_cache,
            )
            raw_hits = _parse_ref_hits(ref_text)
            di_rels = _discover_interface_di_relations(
                root_path,
                sym,
                raw_hits,
                source_files=shared_code_files,
                file_cache=shared_file_cache,
            )
            owner_types: set[str] = set()
            if is_member:
                owner_types.add(sym.rsplit(".", 1)[0].rsplit(".", 1)[-1])
                for rel_sym, _ in di_rels:
                    owner_types.add(rel_sym.rsplit(".", 1)[0].rsplit(".", 1)[-1] if "." in rel_sym else rel_sym)
                ref_text, hits = _refine_member_refs_with_types_and_overloads(
                    root_path,
                    sym,
                    ref_text,
                    owner_types,
                    file_cache=shared_file_cache,
                    index_dir=index_dir,
                    max_bytes=min(1400, per_sym_budget),
                )
            else:
                hits = raw_hits
            parts.append(f"### `{sym}`\n{ref_text}")
            di_companion_set = {rel_sym for rel_sym, _ in di_rels}
            defs = [rel for tag, rel, _, _ in hits if tag == "def"]
            def_files.update(rel for rel in defs if not _is_test_file(Path(rel)))
            if defs and all(_is_test_file(Path(rel)) for rel in defs):
                symbol_is_test_defined.add(sym)
            note_test_refs(hits, sym)
            for tag, rel, lineno, _ in hits:
                ref_files.add(rel)
                if tag == "ref" and eff_depth > 1:
                    enclosing = _resolve_enclosing_symbol(root_path, rel, lineno, index_dir=index_dir)
                    if enclosing and enclosing not in di_companion_set:
                        caller_origins.setdefault(enclosing, set()).add(sym)
                    if (
                        enclosing
                        and enclosing not in visited_syms
                        and enclosing not in di_companion_set
                        and len(hop_frontier) < 8
                    ):
                        visited_syms.add(enclosing)
                        hop_frontier.append((enclosing, sym))
            for rel_sym, reason in di_rels:
                caller_origins.setdefault(rel_sym, set()).add(sym)
                di_notes.append(f"- `{sym}` ↔ `{rel_sym}` ({reason})")
                if rel_sym not in visited_syms and len(di_extra_syms) < 4:
                    visited_syms.add(rel_sym)
                    di_extra_syms.append((rel_sym, sym, set(owner_types)))

    if di_notes:
        parts.append("\n## Interface / DI Relations")
        parts.extend(di_notes[:8])
        for rel_sym, via_sym, rel_owners in di_extra_syms:
            is_member_rel = "." in rel_sym
            _, ref_text, _, _, _ = find_references(
                rel_sym,
                root_path,
                limit=16 if is_member_rel else 6,
                max_bytes=1800 if is_member_rel else 900,
                index_dir=index_dir,
                code_only=True,
                truncation_hint="use fb_refs(symbol=..., limit=...) for full list",
                source_files=shared_code_files,
                file_cache=shared_file_cache,
            )
            if is_member_rel:
                rel_owners.add(rel_sym.rsplit(".", 1)[0].rsplit(".", 1)[-1])
                ref_text, rel_hits = _refine_member_refs_with_types_and_overloads(
                    root_path,
                    rel_sym,
                    ref_text,
                    rel_owners,
                    file_cache=shared_file_cache,
                    index_dir=index_dir,
                    max_bytes=900,
                )
            else:
                rel_hits = _parse_ref_hits(ref_text)
            parts.append(f"### `{rel_sym}` (via `{via_sym}`)\n{ref_text}")
            note_test_refs(rel_hits, rel_sym)
            for tag, rel, lineno, _ in rel_hits:
                ref_files.add(rel)
                if tag == "ref" and eff_depth > 1:
                    enclosing = _resolve_enclosing_symbol(root_path, rel, lineno, index_dir=index_dir)
                    if enclosing:
                        caller_origins.setdefault(enclosing, set()).update(caller_origins.get(rel_sym, ()))
                    if enclosing and enclosing not in visited_syms and len(hop_frontier) < 8:
                        visited_syms.add(enclosing)
                        hop_frontier.append((enclosing, rel_sym))

    # Bounded transitive caller hops (hop 2..eff_depth)
    cur_frontier = hop_frontier
    for hop in range(2, eff_depth + 1):
        if not cur_frontier:
            break
        parts.append(f"\n## Transitive Callers (hop {hop})")
        next_frontier: list[tuple[str, str]] = []
        per_hop_budget = max(512, min(900, 2200 // max(1, len(cur_frontier))))
        for caller_sym, via_sym in cur_frontier[:6]:
            is_member_caller = "." in caller_sym
            _, ref_text, _, _, _ = find_references(
                caller_sym,
                root_path,
                limit=12 if is_member_caller else 6,
                max_bytes=per_hop_budget * (2 if is_member_caller else 1),
                index_dir=index_dir,
                code_only=True,
                truncation_hint="use fb_refs(symbol=..., limit=...) for full list",
                source_files=shared_code_files,
                file_cache=shared_file_cache,
            )
            if is_member_caller:
                caller_owners = {caller_sym.rsplit(".", 1)[0].rsplit(".", 1)[-1]}
                ref_text, hop_hits = _refine_member_refs_with_types_and_overloads(
                    root_path,
                    caller_sym,
                    ref_text,
                    caller_owners,
                    file_cache=shared_file_cache,
                    index_dir=index_dir,
                    max_bytes=per_hop_budget,
                )
            else:
                hop_hits = _parse_ref_hits(ref_text)
            parts.append(f"### `{caller_sym}` (calls `{via_sym}`)\n{ref_text}")
            note_test_refs(hop_hits, caller_sym)
            for tag, rel, lineno, _ in hop_hits:
                transitive_ref_files.add(rel)
                if tag == "ref" and hop < eff_depth:
                    enclosing = _resolve_enclosing_symbol(root_path, rel, lineno, index_dir=index_dir)
                    if enclosing:
                        caller_origins.setdefault(enclosing, set()).update(caller_origins.get(caller_sym, ()))
                    if enclosing and enclosing not in visited_syms and len(next_frontier) < 6:
                        visited_syms.add(enclosing)
                        next_frontier.append((enclosing, caller_sym))
        cur_frontier = next_frontier

    if include_tests:
        stem_files = list(dict.fromkeys([*changed_files, *sorted(def_files)]))
        rel_tests = _find_related_tests(
            root_path,
            stem_files,
            ref_files,
            source_files=shared_code_files if shared_code_files else None,
        )
        primary_seeds = sorted(set(changed_files) | def_files)
        secondary_seeds = sorted(
            {rel for rel in (ref_files | transitive_ref_files) if not _is_test_file(Path(rel))} - set(primary_seeds)
        )
        tests_by_path = {tf: "direct" if tf in ref_files else "stem" for tf in rel_tests}
        if primary_seeds:
            for tf, hop in find_transitive_importer_tests(root_path, primary_seeds, source_files=shared_code_files, file_cache=shared_file_cache):
                tests_by_path.setdefault(tf, f"import hop={hop}")
        for tf in sorted(transitive_ref_files):
            if _is_test_file(Path(tf)):
                tests_by_path.setdefault(tf, "caller hop=2")
        if secondary_seeds:
            for tf, hop in find_transitive_importer_tests(root_path, secondary_seeds, source_files=shared_code_files, file_cache=shared_file_cache):
                tests_by_path.setdefault(tf, f"import hop={hop + 1}")
        test_parts = ["\n## Suggested Tests (bounded static evidence; not coverage)"]
        chosen = list(tests_by_path)[:12]
        test_parts.extend(f"- `{tf}` ({tests_by_path[tf]})" for tf in chosen)
        if not chosen:
            test_parts.append("(no matching test files found)")
        elif len(chosen) < len(tests_by_path):
            test_parts.append(f"(+{len(tests_by_path) - len(chosen)} suggested test files omitted)")
        commands, unknown = derive_test_commands(root_path, chosen)
        test_parts.extend(f"- **Run:** `{cmd}`" for cmd in commands)
        if unknown:
            test_parts.append("- **Run unknown:** " + ", ".join(f"`{tf}`" for tf in unknown))
        checked = [sym for sym in symbol_test_reach if sym not in symbol_is_test_defined]
        untested = [sym for sym in checked if not symbol_test_reach[sym]]
        if untested:
            test_parts.append(f"- **Untested blast radius ({len(untested)}/{len(checked)}):** "
                              + ", ".join(f"`{sym}`" for sym in untested) + " (no test reference found)")
        elif checked:
            test_parts.append(f"- **Test coverage signal:** all {len(checked)} checked symbols have related test references")
        test_budget = min(max_bytes // 2, len("\n".join(test_parts).encode("utf-8")))
        lead = cap_utf8_bytes("\n".join(parts), max_bytes=max(1, max_bytes - test_budget - 1))
        parts = [lead]
        remaining = max_bytes - len(lead.encode("utf-8")) - 1
        for row in test_parts:
            cost = len(row.encode("utf-8")) + 1
            if cost > remaining:
                if remaining >= 29:
                    parts.append("(more test evidence omitted)")
                break
            parts.append(row)
            remaining -= cost

    rendered = cap_utf8_bytes("\n".join(parts), max_bytes=max_bytes)
    if telemetry is not None:
        out_b = len(rendered.encode("utf-8", errors="replace"))
        scanned_b = sum(len(b) for b in shared_file_cache.values())
        telemetry["raw_bytes"] = max(out_b, scanned_b)
        telemetry["out_bytes"] = out_b
    return rendered


def _detect_repo_net_versions(root: Path) -> list[int]:
    versions: set[int] = set()
    skip_dirs = {".git", "node_modules", ".venv", "venv", "bin", "obj", ".backup"}
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs and not d.startswith(".")]
        for fn in filenames:
            if not fn.lower().endswith(".csproj"):
                continue
            scanned += 1
            try:
                txt = (Path(dirpath) / fn).read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for m in _CSPROJ_TFM_RE.finditer(txt):
                for part in m.group(1).split(";"):
                    vm = re.search(r"net(\d+)\.0", part.strip(), re.IGNORECASE)
                    if vm:
                        versions.add(int(vm.group(1)))
            if scanned >= 24:
                break
        if scanned >= 24:
            break
    return sorted(versions, reverse=True)


_DOC_SKIP_DIRS_LOWER = frozenset({
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "bin",
    "obj",
    "packages",
    "target",
    "dist",
    "build",
    ".frostbyte",
    ".gemini",
    ".vs",
    ".idea",
    "reports",
})

_CANONICAL_ROOT_DOCS = (
    "README.md",
    "Architecture.md",
    "MEMORY.md",
    "GLOSSARY.md",
    "AGENTS.md",
    "CLAUDE.md",
)


def _discover_repo_docs(
    root_path: Path,
    *,
    max_docs: int = 60,
    include_vendored: bool = False,
) -> dict[str, list[str]]:
    """Discover active markdown docs across root and subdirectories (respecting ignore & vendored rules)."""
    ignore_root = _find_ignore_root(root_path)
    matcher = _IgnoreMatcher(ignore_root)
    for anc in _ancestor_chain(ignore_root, root_path):
        matcher.load_dir(anc)

    candidates: list[tuple[int, str, Path]] = []
    seen_rel: set[str] = set()
    canonical_order = {name.lower(): idx for idx, name in enumerate(_CANONICAL_ROOT_DOCS)}

    for dirpath, dirnames, filenames in os.walk(root_path):
        cur_dir = Path(dirpath)
        matcher.load_dir(cur_dir)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            dl = d.lower()
            if (
                dl in _DOC_SKIP_DIRS_LOWER
                or d.startswith(".")
                or is_vendored_or_backup_dir(d, dir_path=cur_dir / d, include_vendored=include_vendored)
            ):
                continue
            if matcher.is_ignored(cur_dir / d, is_dir=True):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fn in sorted(filenames):
            if not fn.lower().endswith(".md"):
                continue
            p = cur_dir / fn
            if matcher.is_ignored(p, is_dir=False):
                continue
            try:
                if p.stat().st_size > 512_000:
                    continue
                rel = p.relative_to(root_path).as_posix()
            except (OSError, ValueError):
                continue
            if rel in seen_rel:
                continue
            seen_rel.add(rel)
            parts_low = [seg.lower() for seg in Path(rel).parts]
            if len(parts_low) == 1 and parts_low[0] in canonical_order:
                prio = canonical_order[parts_low[0]]
            elif len(parts_low) == 1:
                prio = 10
            elif parts_low[0] in {"docs", "doc", "documentation"}:
                prio = 20
            else:
                prio = 30
            candidates.append((prio, rel.lower(), p))

    candidates.sort(key=lambda item: (item[0], item[1]))
    docs: dict[str, list[str]] = {}
    for _, _, p in candidates[:max_docs]:
        try:
            rel = p.relative_to(root_path).as_posix()
            docs[rel] = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except (OSError, ValueError):
            continue
    return docs


_DOC_PATH_EXTS = frozenset({
    "cs", "csproj", "sln", "py", "pyi", "js", "jsx", "mjs", "cjs", "ts", "tsx",
    "c", "h", "cpp", "hpp", "cc", "go", "rs", "java", "kt", "swift", "rb", "php",
    "sh", "bash", "ps1", "psm1", "bat", "cmd", "md", "txt", "json", "yaml", "yml",
    "toml", "xml", "ini", "cfg", "conf", "sql", "html", "htm", "css", "scss",
    "razor", "cshtml", "proto", "cmake", "service", "env",
})
_DOC_INLINE_BACKTICK_RE = re.compile(r"`([^`\r\n]+)`")
_DOC_MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
_DOC_REL_PATH_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.([A-Za-z0-9]+)$")
_DOC_PATH_ANCHOR_RE = re.compile(r"(?:#[^\s]*|:L?\d+(?:-L?\d+)?|:[A-Za-z_][A-Za-z0-9_.]*)$")


_DOC_PLACEHOLDER_UPPER_RE = re.compile(r"(?:^|[_-])(?:X|Y|Z|N|K|M|XX+|YY+|ZZ+|NN+)(?:[_-]|$)")
_DOC_PLACEHOLDER_DATE_RE = re.compile(
    r"(?:^|[_-])(?:yyyy|yyyymmdd|yyyy-mm-dd|hhmmss|mmdd)(?:[_-]|$)",
    re.IGNORECASE,
)


_DOC_ILLUSTRATIVE_DIR_SEGMENTS_LOWER = frozenset({
    "examples",
    "example",
    "samples",
    "sample",
    "tutorials",
    "tutorial",
})
_DOC_ILLUSTRATIVE_PROSE_MARKERS = (
    "e.g.",
    "e.g.,",
    "for example",
    "example:",
    "examples:",
    "sample:",
    "such as",
    "contoh",
    "mis.",
    "misalnya",
    "ilustrasi",
    "illustrative",
    "output:",
    "generated",
)


def _is_illustrative_doc_context(doc_rel: str, prose_low: str) -> bool:
    """Return True when a doc path reference is in an illustrative tutorial/example context."""
    norm_doc = doc_rel.replace("\\", "/").lower()
    parts = [seg for seg in norm_doc.split("/") if seg]
    if any(seg in _DOC_ILLUSTRATIVE_DIR_SEGMENTS_LOWER for seg in parts[:-1]):
        return True
    fname = parts[-1] if parts else norm_doc
    if fname.endswith(("_usage.md", "_example.md", "_examples.md", "_tutorial.md")) or fname in {
        "example.md",
        "examples.md",
        "tutorial.md",
    }:
        return True
    return any(marker in prose_low for marker in _DOC_ILLUSTRATIVE_PROSE_MARKERS)


def _is_placeholder_doc_path(norm_path: str) -> bool:
    """Return True for template/placeholder paths like `DAQ_X.json`, `log_YYYYMMDD.txt`, `path/to/file.cs`."""
    low = norm_path.lower()
    if low.startswith(("path/to/", "your_", "your-")):
        return True
    segs = [seg for seg in norm_path.split("/") if seg and seg != ".."]
    if not segs:
        return True
    for i, seg in enumerate(segs):
        if seg == "..." or ".." in seg:
            return True
        token = seg.rsplit(".", 1)[0] if i == len(segs) - 1 else seg
        if _DOC_PLACEHOLDER_UPPER_RE.search(token) or _DOC_PLACEHOLDER_DATE_RE.search(token):
            return True
        tok_low = token.lower()
        if tok_low.startswith(("your_", "your-", "my_")) and len(segs) >= 1:
            return True
    return False


def _collect_doc_path_roots(root_path: Path) -> tuple[set[str], dict[str, list[Path]]]:
    """Collect top-level and up-to-3rd-level sub-project directory prefixes for doc path verification."""
    top_prefixes: set[str] = {"src", "plugin", "scripts", "tools", "tests", "docs"}
    sub_prefix_map: dict[str, list[Path]] = {}

    def _scan_dir(cur: Path, depth: int) -> None:
        if depth > 3:
            return
        try:
            children = list(cur.iterdir())
        except OSError:
            return
        for child in children:
            if not child.is_dir():
                continue
            name = child.name
            if name.startswith(".") or name.lower() in _DOC_SKIP_DIRS_LOWER or is_vendored_or_backup_dir(name, dir_path=child):
                continue
            if re.fullmatch(r"[A-Za-z0-9_.-]+", name):
                if depth == 1:
                    top_prefixes.add(name)
                else:
                    sub_prefix_map.setdefault(name, []).append(cur)
            if depth < 3:
                _scan_dir(child, depth + 1)

    _scan_dir(root_path, 1)
    return top_prefixes, sub_prefix_map


def _normalize_doc_path_candidate(raw: str) -> str | None:
    s = raw.strip()
    if not s or " " in s or "\t" in s or "://" in s:
        return None
    if any(ch in s for ch in ("*", "?", "<", ">", "{", "}", "[", "]", "$", "|")):
        return None
    if s.startswith(("/", "\\", "~", "#")) or (len(s) >= 2 and s[1] == ":" and s[0].isalpha()):
        return None
    s = s.replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    s = _DOC_PATH_ANCHOR_RE.sub("", s)
    m = _DOC_REL_PATH_RE.match(s)
    if not m:
        return None
    if m.group(1).lower() not in _DOC_PATH_EXTS:
        return None
    if _is_placeholder_doc_path(s):
        return None
    return s


def _extract_doc_path_refs(
    line: str,
    top_prefixes: set[str],
    sub_prefix_map: dict[str, list[Path]],
) -> list[str]:
    """Extract normalized repo-relative file paths from inline backticks and markdown links."""
    found: list[str] = []
    seen: set[str] = set()
    for regex in (_DOC_INLINE_BACKTICK_RE, _DOC_MD_LINK_RE):
        for m in regex.finditer(line):
            norm = _normalize_doc_path_candidate(m.group(1))
            if not norm or norm in seen:
                continue
            first_seg = norm.split("/", 1)[0]
            if first_seg == ".." or first_seg in top_prefixes or first_seg in sub_prefix_map:
                seen.add(norm)
                found.append(norm)
    return found


def detect_doc_drift(
    *,
    root: str = ".",
    max_bytes: int = 8000,
    max_docs: int = 60,
    include_vendored: bool = False,
) -> dict[str, Any]:
    """Deterministically detect stale/contradictory claims across active repository markdown docs."""
    root_path = Path(root).resolve()
    findings: list[dict[str, str]] = []
    if not root_path.is_dir():
        return {"ok": False, "findings": [{"kind": "error", "detail": f"directory not found: {root_path}"}], "rendered": f"[fb_doc_drift: directory not found: {root_path}]"}

    docs = _discover_repo_docs(root_path, max_docs=max_docs, include_vendored=include_vendored)
    top_prefixes, sub_prefix_map = _collect_doc_path_roots(root_path)
    paths_checked = 0
    test_claims_checked = 0
    framework_refs_checked = 0
    retired_tokens_checked = 0

    # 1. Cross-doc test count contradictions & comparison with tests/ file count
    test_claims: dict[str, list[tuple[int, int, str]]] = {}
    for dn, lines in docs.items():
        for idx, ln in enumerate(lines, start=1):
            for m in _DOC_TEST_CLAIM_RE.finditer(ln):
                try:
                    val = int(m.group(1).replace(",", ""))
                except ValueError:
                    continue
                if val > 0:
                    test_claims.setdefault(dn, []).append((idx, val, ln.strip()[:100]))
                    test_claims_checked += 1

    max_claim = max((val for lst in test_claims.values() for _, val, _ in lst), default=0)
    if max_claim >= 20:
        for dn, claims in test_claims.items():
            for lineno, val, snippet in claims:
                if val < max_claim * 0.5:
                    findings.append({
                        "kind": "test_count_drift",
                        "location": f"{dn}:{lineno}",
                        "detail": f"claims {val} tests/passed while another doc reports {max_claim}: {snippet}",
                    })
                    break

    # 2. TargetFramework (.NET) drift against .csproj files
    net_vers = _detect_repo_net_versions(root_path)
    if net_vers:
        highest = net_vers[0]
        for dn, lines in docs.items():
            mentioned: set[int] = set()
            first_line = 0
            for idx, ln in enumerate(lines, start=1):
                for m in _DOC_NET_VER_RE.finditer(ln):
                    v = int(m.group(1))
                    if 5 <= v <= 20:
                        mentioned.add(v)
                        framework_refs_checked += 1
                        if not first_line:
                            first_line = idx
            if mentioned and highest not in mentioned and max(mentioned) < highest:
                findings.append({
                    "kind": "framework_drift",
                    "location": f"{dn}:{first_line}",
                    "detail": f"mentions .NET {sorted(mentioned)} but repo .csproj targets .NET {highest} ({net_vers})",
                })

    # 3. Backticked / markdown-linked repo file paths that no longer exist
    illustrative_paths: list[dict[str, str]] = []
    for dn, lines in docs.items():
        doc_dir = (root_path / dn).parent
        missing_in_doc = 0
        in_fence = False
        for idx, ln in enumerate(lines, start=1):
            stripped_ln = ln.lstrip().lstrip(">").lstrip()
            if stripped_ln.startswith(("```", "~~~")):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            prose_low = re.sub(r"`[^`]*`", "", ln).lower()
            if any(
                w in prose_low
                for w in (
                    "removed",
                    "deleted",
                    "dibuang",
                    "dihapus",
                    "deprecated",
                    "tergantikan",
                    "rename ",
                    "renamed ",
                    "copy ",
                )
            ):
                continue
            for rel in _extract_doc_path_refs(ln, top_prefixes, sub_prefix_map):
                paths_checked += 1
                first_seg = rel.split("/", 1)[0]
                candidates: list[Path] = []
                # Walk all ancestor directories from doc_dir up to root_path
                cur_anc = doc_dir
                while True:
                    candidates.append(cur_anc / rel)
                    if cur_anc == root_path or cur_anc.parent == cur_anc:
                        break
                    cur_anc = cur_anc.parent
                if first_seg != "..":
                    for sub_parent in sub_prefix_map.get(first_seg, ()):
                        candidates.append(sub_parent / rel)
                if not any(cand.exists() for cand in candidates):
                    if _is_illustrative_doc_context(dn, prose_low):
                        illustrative_paths.append({
                            "location": f"{dn}:{idx}",
                            "path": rel,
                        })
                        continue
                    findings.append({
                        "kind": "missing_path",
                        "location": f"{dn}:{idx}",
                        "detail": f"references `{rel}` which does not exist on disk",
                    })
                    missing_in_doc += 1
                    if missing_in_doc >= 5:
                        break
            if missing_in_doc >= 5:
                break

    # 4. Retired features listed in MEMORY.md still advertised in README.md / Architecture.md
    retired_tokens: list[str] = []
    if "MEMORY.md" in docs:
        in_retired = False
        for ln in docs["MEMORY.md"]:
            if re.match(r"^##\s+.*(?:dibuang|removed|deprecated|retired)", ln, re.IGNORECASE):
                in_retired = True
                continue
            if in_retired and ln.startswith("## "):
                in_retired = False
            if in_retired:
                for tok in re.findall(r"`([A-Za-z0-9_./-]{4,40})`", ln):
                    if tok not in retired_tokens and not tok.startswith(("git ", "python", "FROSTBYTE_")):
                        retired_tokens.append(tok)
    retired_tokens_checked = len(retired_tokens[:12])
    if retired_tokens:
        for dn, lines in docs.items():
            dn_base = Path(dn).name.lower()
            if dn_base in {"memory.md", "changelog.md"}:
                continue
            for idx, ln in enumerate(lines, start=1):
                prose_low = re.sub(r"`[^`]*`", "", ln).lower()
                if any(w in prose_low for w in ("removed", "deleted", "dibuang", "dihapus", "deprecated")):
                    continue
                for tok in retired_tokens[:12]:
                    if tok in ln:
                        findings.append({
                            "kind": "retired_feature_mention",
                            "location": f"{dn}:{idx}",
                            "detail": f"still mentions retired `{tok}` (listed as removed in MEMORY.md)",
                        })
                        break

    # 5. Ignore hygiene check for heavy directories in repo root
    heavy_present = [
        d for d in ("node_modules", "bin", "obj", ".backup", "dist", "build")
        if (root_path / d).is_dir()
    ]
    if heavy_present:
        ignore_text = ""
        for ig in (".gitignore", ".cbmignore"):
            p = root_path / ig
            if p.is_file():
                try:
                    ignore_text += "\n" + p.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    pass
        unignored = [d for d in heavy_present if d not in ignore_text]
        if unignored:
            findings.append({
                "kind": "ignore_hygiene",
                "location": ".cbmignore/.gitignore",
                "detail": f"heavy directory(ies) present without ignore entry: {', '.join(unignored)}",
            })

    ordered_docs = sorted(docs.keys(), key=lambda dn: (0 if "/" not in dn else 1, dn.lower()))
    preview_limit = 12
    audited_preview = ", ".join(ordered_docs[:preview_limit])
    if len(ordered_docs) > preview_limit:
        audited_preview += f" (+{len(ordered_docs) - preview_limit} more)"

    checks_summary = (
        f"Verified: {paths_checked} path ref(s), {test_claims_checked} test claim(s), "
        f"{framework_refs_checked} framework ref(s), {retired_tokens_checked} retired token(s)"
    )
    illustrative_note = ""
    if illustrative_paths:
        preview_ex = ", ".join(f"`{p['location']}` (`{p['path']}`)" for p in illustrative_paths[:3])
        if len(illustrative_paths) > 3:
            preview_ex += f" (+{len(illustrative_paths) - 3} more)"
        illustrative_note = f"\nIllustrative example paths (skipped): {preview_ex}"

    header = f"[fb_doc_drift: {len(findings)} finding(s) across {len(docs)} doc(s)]"
    if not findings:
        rendered = (
            f"{header}\n"
            f"Audited docs: {audited_preview}\n"
            f"{checks_summary}{illustrative_note}\n"
            "No contradictions or stale doc references detected."
        )
    else:
        rows = [header, f"Audited docs: {audited_preview}", checks_summary]
        if illustrative_note:
            rows.append(illustrative_note.lstrip("\n"))
        for f in findings[:25]:
            rows.append(f"- [{f['kind']}] `{f['location']}` — {f['detail']}")
        if len(findings) > 25:
            rows.append(f"... +{len(findings) - 25} more findings omitted")
        rendered = cap_utf8_bytes("\n".join(rows), max_bytes=max_bytes)

    docs_raw_bytes = sum(
        len("\n".join(doc_lines).encode("utf-8", errors="replace")) for doc_lines in docs.values()
    )
    return {
        "ok": len(findings) == 0,
        "docs_checked": sorted(docs.keys()),
        "raw_bytes": docs_raw_bytes,
        "checks": {
            "paths_checked": paths_checked,
            "test_claims_checked": test_claims_checked,
            "framework_refs_checked": framework_refs_checked,
            "retired_tokens_checked": retired_tokens_checked,
        },
        "findings": findings,
        "illustrative_paths": illustrative_paths,
        "rendered": rendered,
    }
