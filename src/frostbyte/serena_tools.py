"""Serena-inspired AST-native symbol, degradation, contract-preview, and batch-replace utilities.

Pure Python (zero external LSP daemons, zero ML dependencies):
1. Progressive Degradation Ladder (`degrade_to_budget`, `compact_search_lines`, `summarize_search_by_file`)
2. Multi-file Safe Batch Replace (`replace_in_files` with `dry_run`, `occurrence_ids`, `expected_count`, AST guards)
3. Hierarchical `name_path` normalization (`Class/method` -> `Class.method`) & enclosing-symbol resolution
4. Contract Preview (`extract_symbol_docstrings` for Python AST + JSDoc/`///` doc-comments)
"""

from __future__ import annotations

import ast
import fnmatch
import re
import shutil
import tempfile
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from ._edit_text import BOM, bom_error, replacement_at, split_bom, syntax_error
from .edit_guards import (
    ReadTracker,
    check_python_local_imports,
    check_python_members_and_kwargs,
    check_python_scope_and_control_flow,
    default_read_tracker,
)


# ---------------------------------------------------------------------------
# 1. Progressive Degradation Ladder (Serena tools_base._limit_length DNA)
# ---------------------------------------------------------------------------

def degrade_to_budget(
    full_text: str,
    max_bytes: int,
    factories: Sequence[tuple[str, Callable[[], str]]] = (),
) -> tuple[str, str]:
    """Return the richest text representation that fits ``max_bytes``.

    Tries ``full_text`` first, then each ``(label, factory)`` in order until one
    fits within ``max_bytes``. Returns ``(text, chosen_label)``. If none fits,
    returns the shortest candidate produced along with its label.
    """
    budget = max(128, int(max_bytes))
    if len(full_text.encode("utf-8", errors="replace")) <= budget:
        return full_text, "full"

    shortest_text = full_text
    shortest_label = "full"
    shortest_bytes = len(full_text.encode("utf-8", errors="replace"))

    for label, factory in factories:
        cand = factory()
        if not cand:
            continue
        cand_bytes = len(cand.encode("utf-8", errors="replace"))
        if cand_bytes <= budget:
            return cand, label
        if cand_bytes < shortest_bytes:
            shortest_text = cand
            shortest_label = label
            shortest_bytes = cand_bytes

    return shortest_text, shortest_label


_RG_MATCH_LINE_RE = re.compile(r"^(.+?):(\d+):(.*)$")


def compact_search_lines(lines: Sequence[str], *, max_snippet_chars: int = 64) -> list[str]:
    """Keep only direct match lines (``path:line:snippet``) with compact clipped snippets."""
    out: list[str] = []
    cap = max(20, int(max_snippet_chars))
    for ln in lines:
        if ln == "--":
            continue
        m = _RG_MATCH_LINE_RE.match(ln)
        if not m:
            continue
        fpath, lno, rest = m.group(1), m.group(2), m.group(3).strip()
        if len(rest) > cap:
            rest = rest[: cap - 1].rstrip() + "…"
        out.append(f"{fpath}:{lno}: {rest}")
    return out


def summarize_search_by_file(lines: Sequence[str], *, max_lines_per_file: int = 12) -> list[str]:
    """Group search match lines into 1 compact summary line per file preserving all file hits."""
    grouped: OrderedDict[str, list[str]] = OrderedDict()
    for ln in lines:
        if ln == "--":
            continue
        m = _RG_MATCH_LINE_RE.match(ln)
        if not m:
            continue
        fpath, lno = m.group(1), m.group(2)
        bucket = grouped.setdefault(fpath, [])
        if not bucket or bucket[-1] != lno:
            bucket.append(lno)

    out: list[str] = []
    for fpath, lnos in grouped.items():
        if len(lnos) <= max_lines_per_file:
            ln_str = ", ".join(f"L{n}" for n in lnos)
        else:
            head = ", ".join(f"L{n}" for n in lnos[:max_lines_per_file])
            ln_str = f"{head}, … (+{len(lnos) - max_lines_per_file} more)"
        out.append(f"{fpath}: {ln_str} ({len(lnos)} hit{'s' if len(lnos) != 1 else ''})")
    return out


# ---------------------------------------------------------------------------
# 2. Hierarchical name_path Normalization & Enclosing Symbol Resolution
# ---------------------------------------------------------------------------

def normalize_name_path(query: str) -> str:
    """Normalize Serena-style slash paths (``/Class/method``) to dot qualnames (``Class.method``)."""
    clean = query.strip()
    if not clean:
        return ""
    if "/" in clean:
        parts = [p.strip() for p in clean.strip("/").split("/") if p.strip()]
        if parts:
            return ".".join(parts)
    return clean


def find_enclosing_symbol(
    symbols: Sequence[Any],
    line_no: int,
    *,
    exclude_def_line: bool = True,
) -> str:
    """Return the innermost symbol ``qualname`` enclosing ``line_no``, or ``""``."""
    best_qual = ""
    best_span = 10**9
    for sym in symbols:
        s_line = int(getattr(sym, "start_line", 0) or 0)
        e_line = int(getattr(sym, "end_line", 0) or 0)
        if s_line <= 0 or e_line < s_line:
            continue
        if not (s_line <= line_no <= e_line):
            continue
        if exclude_def_line and line_no == s_line:
            continue
        span = e_line - s_line
        if span < best_span:
            best_span = span
            best_qual = str(getattr(sym, "qualname", "") or "")
    return best_qual


# ---------------------------------------------------------------------------
# 3. Contract Preview: 1-Line Docstring / Doc-Comment Extraction
# ---------------------------------------------------------------------------

def _clip_doc(raw_doc: str, max_chars: int = 84) -> str:
    for ln in raw_doc.splitlines():
        s = " ".join(ln.strip().lstrip("/*#").rstrip("*/").strip().split())
        if not s or s.startswith(("@param", "@return", ":param", ":return", "Args:", "Returns:")):
            continue
        if len(s) > max_chars:
            return s[: max_chars - 1].rstrip() + "…"
        return s
    return ""


def _extract_python_docstrings(source: str, *, max_chars: int = 84) -> tuple[dict[tuple[str, int], str], dict[int, str]]:
    by_qual_line: dict[tuple[str, int], str] = {}
    by_line: dict[int, str] = {}
    try:
        tree = ast.parse(source.removeprefix("\ufeff"))
    except SyntaxError:
        return by_qual_line, by_line

    def _visit(body: list[ast.stmt], prefix: str = "") -> None:
        for node in body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = f"{prefix}.{node.name}" if prefix else node.name
                doc = ast.get_docstring(node, clean=True) or ""
                clipped = _clip_doc(doc, max_chars=max_chars)
                if clipped:
                    lineno = int(getattr(node, "lineno", 0) or 0)
                    by_qual_line[(qual, lineno)] = clipped
                    by_line.setdefault(lineno, clipped)
                    if node.decorator_list:
                        dec_line = min(int(getattr(d, "lineno", lineno) or lineno) for d in node.decorator_list)
                        by_qual_line[(qual, dec_line)] = clipped
                        by_line.setdefault(dec_line, clipped)
                _visit(list(node.body), prefix=qual)

    _visit(list(tree.body))
    return by_qual_line, by_line


def _extract_leading_comment_doc(lines: list[str], start_line: int, *, max_chars: int = 84) -> str:
    """Extract JSDoc (/** ... */) or /// doc comment immediately above 1-based start_line."""
    idx = start_line - 2
    if idx < 0 or idx >= len(lines):
        return ""
    # Skip blank/decorator/attribute lines above declaration
    skipped = 0
    while idx >= 0 and skipped < 3:
        st = lines[idx].strip()
        if not st or st.startswith(("@", "[", "#[")):
            idx -= 1
            skipped += 1
            continue
        break
    if idx < 0:
        return ""
    st = lines[idx].strip()
    if st.startswith("///"):
        collected: list[str] = []
        while idx >= 0 and lines[idx].strip().startswith("///"):
            collected.append(lines[idx].strip()[3:].strip())
            idx -= 1
        collected.reverse()
        return _clip_doc("\n".join(collected), max_chars=max_chars)
    if st.endswith("*/"):
        collected = []
        for _ in range(12):
            if idx < 0:
                break
            cur = lines[idx].strip()
            collected.append(cur)
            if "/**" in cur or "/*" in cur:
                collected.reverse()
                joined = "\n".join(collected)
                if "/**" in joined:
                    return _clip_doc(joined, max_chars=max_chars)
                return ""
            idx -= 1
    return ""


def extract_symbol_docstrings(
    path: Path,
    symbols: Sequence[Any],
    *,
    max_chars: int = 84,
) -> dict[tuple[str, int], str]:
    """Return ``{(qualname, start_line): concise_1_line_doc}`` for symbols in ``path``."""
    if not symbols or not path.is_file():
        return {}
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}

    ext = path.suffix.lower()
    result: dict[tuple[str, int], str] = {}
    if ext in {".py", ".pyi", ".pyw"}:
        by_ql, by_l = _extract_python_docstrings(source, max_chars=max_chars)
        for sym in symbols:
            q = str(getattr(sym, "qualname", "") or "")
            sl = int(getattr(sym, "start_line", 0) or 0)
            doc = by_ql.get((q, sl)) or by_l.get(sl)
            if doc:
                result[(q, sl)] = doc
        return result

    lines = source.splitlines()
    for sym in symbols:
        q = str(getattr(sym, "qualname", "") or "")
        sl = int(getattr(sym, "start_line", 0) or 0)
        doc = _extract_leading_comment_doc(lines, sl, max_chars=max_chars)
        if doc:
            result[(q, sl)] = doc
    return result


# ---------------------------------------------------------------------------
# 4. Multi-File Safe Batch Replace (Serena ReplaceInFilesTool DNA)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ReplaceOccurrence:
    occ_id: str
    path: Path
    rel_path: str
    line_no: int
    start: int
    end: int
    matched_text: str
    replaced_text: str
    line_before: str
    line_after: str


def _check_syntax_basic(path: Path, text: str) -> str | None:
    error = syntax_error(path, text)
    return f"{type(error).__name__} at line {error.lineno}: {error.msg}" if error is not None else None


def _matches_glob(rel_posix: str, pattern: str) -> bool:
    if not pattern:
        return True
    pat = pattern.replace("\\", "/").strip()
    if fnmatch.fnmatch(rel_posix, pat):
        return True
    if "/" not in pat and fnmatch.fnmatch(Path(rel_posix).name, pat):
        return True
    if pat.startswith("**/") and fnmatch.fnmatch(rel_posix, pat[3:]):
        return True
    return False


def atomic_replace_bytes(path: Path, data: bytes) -> None:
    """Stage a complete sibling before replacing a target."""
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".fb-edit-", delete=False) as handle:
        staging = Path(handle.name)
    try:
        if staging.write_bytes(data) != len(data):
            raise OSError(f"short write while staging {path}")
        if path.exists():
            shutil.copymode(path, staging)
        staging.replace(path)
    finally:
        staging.unlink(missing_ok=True)


def restore_replacements(backups: dict[Path, bytes]) -> list[str]:
    failures = []
    for path, data in reversed(list(backups.items())):
        try:
            atomic_replace_bytes(path, data)
        except OSError as exc:
            failures.append(f"{path}: {exc}")
    return failures


def replace_in_files(
    needle: str,
    repl: str,
    *,
    mode: str = "literal",
    root: Path | None = None,
    relative_path: str = "",
    include_glob: str = "",
    exclude_glob: str = "",
    dry_run: bool = False,
    occurrence_ids: Sequence[str] | None = None,
    expected_count: int | None = None,
    check_syntax: bool = True,
    check_imports: bool = True,
    check_members: bool = True,
    check_scope: bool = True,
    max_bytes: int = 6144,
    max_files: int = 200,
    require_raw_read: bool = False,
    read_tracker: ReadTracker | None = None,
) -> dict[str, Any]:
    """Safely replace occurrences across multiple files with dry-run preview,
    selective ``occurrence_ids``, ``expected_count`` abort, and atomic AST guards.
    """
    if not needle:
        return {"applied": 0, "occurrences_replaced": 0, "files": [], "error": "needle cannot be empty"}
    if expected_count is not None and int(expected_count) < 0:
        return {"applied": 0, "occurrences_replaced": 0, "files": [], "error": f"expected_count must be >= 0 (got {expected_count})"}
    norm_mode = (mode or "literal").strip().lower()
    if norm_mode not in {"literal", "regex"}:
        return {"applied": 0, "occurrences_replaced": 0, "files": [], "error": f"invalid mode '{mode}'; use 'literal' or 'regex'"}

    base_root = (root or Path.cwd()).resolve()
    scan_root = base_root
    if relative_path and relative_path.strip():
        cand = Path(relative_path.strip())
        scan_root = cand.resolve() if cand.is_absolute() else (base_root / cand).resolve()
    if not scan_root.exists():
        return {"applied": 0, "occurrences_replaced": 0, "files": [], "error": f"path not found: {relative_path or scan_root}"}

    needle_has_bom = needle.startswith(BOM)
    norm_needle = needle.removeprefix(BOM).replace("\r\n", "\n")
    if not norm_needle:
        return {"applied": 0, "occurrences_replaced": 0, "files": [], "error": "needle cannot be only a BOM"}
    norm_repl = repl.replace("\r\n", "\n")
    if norm_mode == "regex":
        try:
            rx = re.compile(norm_needle, re.MULTILINE)
        except re.error as exc:
            return {"applied": 0, "occurrences_replaced": 0, "files": [], "error": f"invalid regex: {exc}"}
    else:
        rx = re.compile(re.escape(norm_needle))

    from .refs import _iter_source_files

    files = _iter_source_files(scan_root, code_only=False)
    occurrences: list[ReplaceOccurrence] = []
    file_texts: dict[Path, str] = {}
    file_raws: dict[Path, bytes] = {}
    file_crlf: dict[Path, bool] = {}
    rel_map: dict[Path, str] = {}
    occ_seq = 0
    truncated_files = False

    for fpath in files:
        try:
            rel_posix = fpath.relative_to(base_root).as_posix()
        except ValueError:
            rel_posix = fpath.as_posix()
        if include_glob and not _matches_glob(rel_posix, include_glob):
            continue
        if exclude_glob and _matches_glob(rel_posix, exclude_glob):
            continue
        try:
            raw = fpath.read_bytes()
        except OSError:
            continue
        if not raw or len(raw) > 2_000_000 or b"\x00" in raw[:1024]:
            continue
        try:
            decoded = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        bom, body = split_bom(decoded)
        if needle_has_bom and not bom:
            continue
        has_crlf = "\r\n" in body
        text = body.replace("\r\n", "\n") if has_crlf else body
        matches = [match for match in rx.finditer(text) if not needle_has_bom or match.start() == 0]
        if not matches:
            continue
        if len(file_texts) >= max_files:
            truncated_files = True
            break
        file_texts[fpath] = text
        file_raws[fpath] = raw
        file_crlf[fpath] = has_crlf
        rel_map[fpath] = rel_posix
        for m in matches:
            occ_seq += 1
            s_idx, e_idx = m.start(), m.end()
            line_no = text.count("\n", 0, s_idx) + 1
            ls = text.rfind("\n", 0, s_idx) + 1
            le = text.find("\n", e_idx)
            if le == -1:
                le = len(text)
            line_before = text[ls:le].rstrip("\r")
            try:
                rep_val = m.expand(norm_repl) if norm_mode == "regex" else norm_repl
            except re.error as exc:
                return {"applied": 0, "occurrences_replaced": 0, "files": [], "error": f"invalid regex replacement: {exc}"}
            rep_val = replacement_at(text, s_idx, rep_val, fpath.suffix.lower(), end=e_idx)
            line_after = (text[ls:s_idx] + rep_val + text[e_idx:le]).rstrip("\r")
            occurrences.append(
                ReplaceOccurrence(
                    occ_id=f"occ_{occ_seq}",
                    path=fpath,
                    rel_path=rel_posix,
                    line_no=line_no,
                    start=s_idx,
                    end=e_idx,
                    matched_text=m.group(0),
                    replaced_text=rep_val,
                    line_before=line_before,
                    line_after=line_after,
                )
            )

    if not occurrences:
        return {
            "applied": 0,
            "occurrences_replaced": 0,
            "total_occurrences": 0,
            "files": [],
            "dry_run": bool(dry_run),
            "preview": f"[replace_in_files: 0 occurrences of {needle!r} in {relative_path or '.'}]",
            "error": None if (expected_count is None or expected_count == 0) else f"expected_count={expected_count} but found 0 occurrences",
        }

    # Filter by occurrence_ids if requested
    selected = occurrences
    if occurrence_ids is not None:
        wanted = [str(x).strip() for x in occurrence_ids if str(x).strip()]
        valid_ids = {o.occ_id for o in occurrences}
        unknown = [wid for wid in wanted if wid not in valid_ids]
        if unknown:
            return {
                "applied": 0,
                "occurrences_replaced": 0,
                "total_occurrences": len(occurrences),
                "files": [],
                "error": f"unknown occurrence_ids: {', '.join(unknown)} (valid: occ_1..occ_{len(occurrences)})",
            }
        wanted_set = set(wanted)
        selected = [o for o in occurrences if o.occ_id in wanted_set]

    def _render_preview(items: list[ReplaceOccurrence], *, compact: bool = False) -> str:
        by_file: OrderedDict[str, list[ReplaceOccurrence]] = OrderedDict()
        for o in items:
            by_file.setdefault(o.rel_path, []).append(o)
        header = (
            f"[replace_in_files {'DRY-RUN' if dry_run else 'APPLIED'}: "
            f"{len(items)} occurrence(s) across {len(by_file)} file(s)"
            + (f" (scan capped at max_files={max_files})" if truncated_files else "")
            + "]"
        )
        if compact:
            rows = [header]
            for rp, grp in by_file.items():
                ids_str = ", ".join(f"{o.occ_id}@L{o.line_no}" for o in grp[:10])
                if len(grp) > 10:
                    ids_str += f" (+{len(grp) - 10} more)"
                rows.append(f"  {rp}: {ids_str}")
            return "\n".join(rows)
        rows = [header]
        for o in items:
            b = "\\n".join(ln.strip() for ln in o.line_before.splitlines()).strip()
            a = "\\n".join(ln.strip() for ln in o.line_after.splitlines()).strip()
            if len(b) > 72:
                b = b[:71] + "…"
            if len(a) > 72:
                a = a[:71] + "…"
            rows.append(f"  {o.occ_id:6s} {o.rel_path}:{o.line_no} | {b}  =>  {a}")
        return "\n".join(rows)

    def _cap_preview(text_val: str, budget_b: int) -> str:
        eff_b = max(0, int(budget_b))
        if len(text_val.encode("utf-8", errors="replace")) <= eff_b:
            return text_val
        lines = text_val.splitlines()
        if not lines:
            return text_val[:eff_b]
        kept = [lines[0]]
        used = len((lines[0] + "\n").encode("utf-8", errors="replace"))
        reserve = 84
        for ln in lines[1:]:
            ln_b = len((ln + "\n").encode("utf-8", errors="replace"))
            if used + ln_b > eff_b - reserve:
                break
            kept.append(ln)
            used += ln_b
        omitted = len(lines) - len(kept)
        if omitted > 0:
            kept.append(f"  … (+{omitted} more preview line(s) omitted; narrow path or include_glob)")
        return "\n".join(kept).encode("utf-8")[:eff_b].decode("utf-8", errors="ignore")

    preview_text, _ = degrade_to_budget(
        _render_preview(selected, compact=False),
        max_bytes=max_bytes,
        factories=[("compact", lambda: _render_preview(selected, compact=True))],
    )
    preview_text = _cap_preview(preview_text, max_bytes)

    if expected_count is not None and truncated_files:
        return {
            "applied": 0,
            "occurrences_replaced": 0,
            "total_occurrences": len(occurrences),
            "selected_occurrences": len(selected),
            "truncated_files": True,
            "files": sorted({o.rel_path for o in selected}),
            "dry_run": bool(dry_run),
            "preview": preview_text,
            "error": (
                f"scan truncated at max_files={max_files} while expected_count={int(expected_count)} was requested "
                f"(no files modified); narrow 'path' or 'include_glob'.\n{preview_text}"
            ),
        }

    if expected_count is not None and len(selected) != int(expected_count):
        return {
            "applied": 0,
            "occurrences_replaced": 0,
            "total_occurrences": len(occurrences),
            "selected_occurrences": len(selected),
            "truncated_files": truncated_files,
            "files": sorted({o.rel_path for o in selected}),
            "dry_run": bool(dry_run),
            "preview": preview_text,
            "error": (
                f"expected_count mismatch (no files modified): expected {int(expected_count)}, "
                f"found {len(selected)} occurrence(s).\n{preview_text}"
            ),
        }

    if dry_run:
        return {
            "applied": 0,
            "occurrences_replaced": 0,
            "total_occurrences": len(occurrences),
            "selected_occurrences": len(selected),
            "truncated_files": truncated_files,
            "files": sorted({o.rel_path for o in selected}),
            "dry_run": True,
            "preview": preview_text,
            "error": None,
        }

    tracker = read_tracker if read_tracker is not None else default_read_tracker
    if require_raw_read or read_tracker is not None:
        for occurrence in selected:
            end_line = occurrence.line_no + occurrence.matched_text.rstrip("\n").count("\n")
            error = tracker.check_edit(
                occurrence.path, display_path=occurrence.rel_path, target_start=occurrence.line_no,
                target_end=end_line, require_raw_read=require_raw_read,
            )
            if error:
                return {"applied": 0, "occurrences_replaced": 0, "files": [], "error": error}

    # Stage all replacements atomically in reverse offset order per file
    by_path: OrderedDict[Path, list[ReplaceOccurrence]] = OrderedDict()
    for o in selected:
        by_path.setdefault(o.path, []).append(o)

    staged: dict[Path, str] = {}
    for fpath, occs in by_path.items():
        text = file_texts[fpath]
        for o in sorted(occs, key=lambda x: x.start, reverse=True):
            text = text[: o.start] + o.replaced_text + text[o.end :]
        bom, _ = split_bom(file_raws[fpath].decode("utf-8"))
        staged[fpath] = bom + text

    # Atomic AST hard guards before writing a single byte
    if check_syntax:
        syn_errors: list[str] = []
        for fpath, new_text in staged.items():
            err = _check_syntax_basic(fpath, new_text)
            if err is not None and (
                bom_error(fpath, new_text) is not None
                or _check_syntax_basic(fpath, file_raws[fpath].decode("utf-8")) is None
            ):
                syn_errors.append(f"{rel_map[fpath]}: {err}")
        if syn_errors:
            return {
                "applied": 0,
                "occurrences_replaced": 0,
                "files": [],
                "error": "Syntax validation failed (no files modified):\n" + "\n".join(f"- {e}" for e in syn_errors),
            }

        if check_imports:
            imp_errors: list[str] = []
            for fpath, new_text in staged.items():
                imp_errors.extend(
                    check_python_local_imports(
                        fpath,
                        new_text,
                        file_raws[fpath].decode("utf-8"),
                        root=base_root,
                        display_name=rel_map[fpath],
                        staged=staged,
                    )
                )
            if imp_errors:
                return {
                    "applied": 0,
                    "occurrences_replaced": 0,
                    "files": [],
                    "error": "Import validation failed (no files modified):\n" + "\n".join(f"- {e}" for e in imp_errors),
                }

        if check_members:
            mem_errors: list[str] = []
            for fpath, new_text in staged.items():
                mem_errors.extend(
                    check_python_members_and_kwargs(
                        fpath,
                        new_text,
                        file_raws[fpath].decode("utf-8"),
                        root=base_root,
                        display_name=rel_map[fpath],
                        staged=staged,
                    )
                )
            if mem_errors:
                return {
                    "applied": 0,
                    "occurrences_replaced": 0,
                    "files": [],
                    "error": "Member/kwarg validation failed (no files modified):\n" + "\n".join(f"- {e}" for e in mem_errors),
                }

        if check_scope:
            sc_errors: list[str] = []
            for fpath, new_text in staged.items():
                sc_errors.extend(
                    check_python_scope_and_control_flow(
                        fpath,
                        new_text,
                        file_raws[fpath].decode("utf-8"),
                        display_name=rel_map[fpath],
                    )
                )
            if sc_errors:
                return {
                    "applied": 0,
                    "occurrences_replaced": 0,
                    "files": [],
                    "error": "Scope/control-flow validation failed (no files modified):\n" + "\n".join(f"- {e}" for e in sc_errors),
                }

    # Commit atomically with rollback on write failure
    backups: dict[Path, bytes] = {}
    written_paths: list[Path] = []
    written_files: list[str] = []
    written_ranges: dict[Path, list[tuple[int, int]]] = {}
    try:
        for fpath, new_text in staged.items():
            backups[fpath] = file_raws[fpath]
            out_text = new_text.replace("\n", "\r\n") if file_crlf.get(fpath) else new_text
            if fpath.read_bytes() != backups[fpath]:
                raise OSError(f"concurrent modification detected for {fpath}; aborting")
            atomic_replace_bytes(fpath, out_text.encode("utf-8"))
            written_paths.append(fpath)
            written_files.append(rel_map[fpath])
            occ_ranges: list[tuple[int, int]] = []
            shift = 0
            for o in sorted(by_path[fpath], key=lambda x: x.start):
                s_ln = max(1, o.line_no + shift)
                new_nl = o.replaced_text.rstrip("\n").count("\n")
                e_ln = max(s_ln, s_ln + new_nl)
                occ_ranges.append((s_ln, e_ln))
                shift += (o.replaced_text.count("\n") - o.matched_text.count("\n"))
            written_ranges[fpath] = occ_ranges
    except OSError as exc:
        rollback_errors = restore_replacements({path: backups[path] for path in written_paths})
        detail = "; ".join(rollback_errors) if rollback_errors else "complete"
        return {
            "applied": 0,
            "occurrences_replaced": 0,
            "total_occurrences": len(occurrences),
            "truncated_files": truncated_files,
            "files": [],
            "dry_run": False,
            "error": f"Write failed: {exc}; rollback: {detail}",
        }

    for fpath in written_paths:
        new_text = staged[fpath]
        tracker.record_edited_ranges(
            fpath,
            written_ranges.get(fpath, []),
            line_delta=new_text.count("\n") - file_texts[fpath].count("\n"),
            created=False,
            total_lines=new_text.count("\n") + 1,
        )

    return {
        "applied": len(written_files),
        "occurrences_replaced": len(selected),
        "total_occurrences": len(occurrences),
        "truncated_files": truncated_files,
        "files": written_files,
        "dry_run": False,
        "preview": preview_text,
        "backups": backups,
        "error": None,
    }
