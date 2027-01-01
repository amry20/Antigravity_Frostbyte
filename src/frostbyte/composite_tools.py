"""Composite MCP tools (batch_search, read_slices, apply_edits) for FrostByte.

Inspired by INK-Q/agy-fast: reduces LLM round-trip turns by batching read-only
searches, multi-file slice reads, and atomic multi-file edits + verification
into single local MCP calls capped safely below Antigravity's spill threshold.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from ._edit_text import (
    PYTHON_SOURCE_SUFFIXES, bom_error, replacement_at, split_bom, syntax_error, without_payload_bom,
)
from .symbol_reader import extract_symbol, format_outline, get_or_build_index, resolve_symbol
from .skeleton import filter_by_query, format_skeleton
from .edit_guards import (
    ReadTracker,
    SNAP_FUNCTION_SLACK_BYTES,
    check_python_local_imports,
    check_python_members_and_kwargs,
    check_python_scope_and_control_flow,
    default_read_tracker,
    locate_target_line_span,
    snap_end_line_to_function,
)
from .collab_blackboard import file_flock
from .sandbox import run_bounded_subprocess
from .serena_tools import compact_search_lines, degrade_to_budget, normalize_name_path, summarize_search_by_file


_SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    "dist",
    "build",
    ".next",
}

_BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz",
    ".tar", ".exe", ".dll", ".so", ".dylib", ".bin", ".db", ".sqlite",
    ".pyc", ".pyo", ".whl", ".woff", ".woff2", ".ttf",
}


_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.Lock] = {}


def _path_lock(path: Path) -> threading.Lock:
    key = str(path)
    with _PATH_LOCKS_GUARD:
        lk = _PATH_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _PATH_LOCKS[key] = lk
        return lk


def _edit_lock_path(path: Path) -> Path:
    digest = hashlib.sha1(str(path).encode("utf-8", errors="replace")).hexdigest()[:16]
    lock_dir = Path(tempfile.gettempdir()) / "frostbyte_edit_locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    return lock_dir / f"{digest}.lock"


def _env_max_bytes(default: int) -> int:
    try:
        raw = int(os.environ.get("FROSTBYTE_COMPOSITE_MAX_BYTES") or default)
    except (TypeError, ValueError):
        raw = default
    return max(256, min(64000, raw))


def cap_utf8_bytes(text: str, max_bytes: int = 8800) -> str:
    """Strictly cap text at ``max_bytes`` UTF-8 bytes without splitting codepoints or lines."""
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return text
    notice = (
        f"\n\n[frostbyte: output capped at {max_bytes:,} B to prevent disk spill "
        "— ringkasan; baca baris asli sebelum edit atau klaim pasti]"
    )
    notice_bytes = notice.encode("utf-8")
    budget = max(64, max_bytes - len(notice_bytes))
    raw_slice = encoded[:budget]
    last_nl = raw_slice.rfind(b"\n")
    if last_nl >= int(budget * 0.5):
        raw_slice = raw_slice[:last_nl]
    sliced = raw_slice.decode("utf-8", errors="ignore").rstrip()
    return sliced + notice


def _resolve_path(raw_path: str, root: Path | None) -> Path:
    p = Path(raw_path).expanduser()
    if not p.is_absolute() and root is not None:
        p = root / p
    return p.resolve()


ANTIGRAVITY_INLINE_SPILL_LIMIT_BYTES = 10240
SAFE_NO_SPILL_MAX_BYTES = 10000  # Strict inline ceiling (< 10,240 B Antigravity MCP spill threshold)
SAFE_INLINE_OUTLINE_MAX_BYTES = 6144
DEFAULT_SLICE_MAX_BYTES = 9600
ELASTIC_BOUNDED_SLICE_STEP_BYTES = 1280
ELASTIC_BOUNDED_SLICE_MAX_BYTES = SAFE_NO_SPILL_MAX_BYTES
ELASTIC_BOUNDED_MAX_LINES = 120
SIBLING_TAIL_FINISH_BYTES = 512


def _is_outline_only_requests(requests: list[Any]) -> bool:
    """Return True when every slice request asks for a compact outline/signatures/skeleton view."""
    items = [r for r in requests if isinstance(r, dict)]
    if not items:
        return False
    for r in items:
        if str(r.get("symbol") or "").strip() or bool(r.get("bundle", False)):
            return False
        if not (
            bool(r.get("outline", False))
            or bool(r.get("signatures_only", False))
            or bool(r.get("skeleton", False))
            or bool(str(r.get("query") or "").strip())
        ):
            return False
    return True


def _is_bounded_slice_request(req: Any) -> bool:
    """Return True when a slice request targets a bounded symbol, summary view, or short explicit line range."""
    if not isinstance(req, dict):
        return False
    if str(req.get("symbol") or "").strip():
        return True
    if (
        bool(req.get("outline", False))
        or bool(req.get("signatures_only", False))
        or bool(req.get("skeleton", False))
        or bool(str(req.get("query") or "").strip())
    ):
        return True
    raw_ml = req.get("max_lines")
    if raw_ml is not None and not isinstance(raw_ml, bool):
        try:
            if 1 <= int(raw_ml) <= ELASTIC_BOUNDED_MAX_LINES:
                return True
        except (TypeError, ValueError):
            pass
    raw_s = req.get("start_line")
    raw_e = req.get("end_line")
    if raw_s is None or raw_e is None or isinstance(raw_s, bool) or isinstance(raw_e, bool):
        return False
    try:
        s_ln = int(raw_s)
        e_ln = int(raw_e)
    except (TypeError, ValueError):
        return False
    return s_ln > 0 and e_ln >= s_ln and (e_ln - s_ln + 1) <= ELASTIC_BOUNDED_MAX_LINES


def _compute_default_slice_max_bytes(reqs: list[Any]) -> int:
    """Compute default read_slices cap strictly within SAFE_NO_SPILL_MAX_BYTES (never spills to output.txt)."""
    valid = [r for r in reqs if isinstance(r, dict)]
    if _is_outline_only_requests(reqs):
        base_cap = min(SAFE_NO_SPILL_MAX_BYTES, SAFE_INLINE_OUTLINE_MAX_BYTES)
        if len(valid) >= 2:
            scaled = base_cap + ELASTIC_BOUNDED_SLICE_STEP_BYTES * (len(valid) - 1)
            return max(base_cap, min(SAFE_NO_SPILL_MAX_BYTES, scaled))
        return base_cap
    base_cap = min(SAFE_NO_SPILL_MAX_BYTES, _env_max_bytes(DEFAULT_SLICE_MAX_BYTES))
    if len(valid) >= 2:
        return min(SAFE_NO_SPILL_MAX_BYTES, max(base_cap, ELASTIC_BOUNDED_SLICE_MAX_BYTES))
    return base_cap


def _allocate_slice_budgets(
    lengths: list[int],
    total_budget: int,
    explicit_caps: list[int | None],
) -> list[int]:
    """Allocate per-item byte budgets with explicit-budget priority and water-filling fair share.

    - If all items fit inside ``total_budget`` and their own explicit ``max_bytes``, no item is truncated.
    - Explicit per-item ``max_bytes`` are honored first (scaled proportionally only if their sum exceeds budget).
    - Remaining items use max-min water-filling so small slices stay 100% intact and large slices split the rest evenly.
    """
    n = len(lengths)
    if n == 0:
        return []
    avail = max(0, int(total_budget))
    if (
        sum(lengths) <= avail
        and all(explicit_caps[i] is None or lengths[i] <= int(explicit_caps[i] or 0) for i in range(n))
    ):
        return list(lengths)

    alloc = [0] * n
    explicit_idx = [i for i in range(n) if explicit_caps[i] is not None]
    implicit_idx = [i for i in range(n) if explicit_caps[i] is None]

    # 1. Allocate explicit per-item budgets
    if explicit_idx:
        desired = {i: min(lengths[i], max(256, int(explicit_caps[i] or 256))) for i in explicit_idx}
        implicit_floor = min(512, avail // n) * len(implicit_idx) if implicit_idx else 0
        explicit_pool = max(0, avail - implicit_floor) if sum(desired.values()) > avail else avail
        desired_sum = sum(desired.values())
        if desired_sum <= explicit_pool:
            for i, want in desired.items():
                alloc[i] = want
        elif desired_sum > 0 and explicit_pool > 0:
            rem_exp = explicit_pool
            pending = list(explicit_idx)
            while pending and rem_exp > 0:
                p_sum = sum(desired[i] for i in pending)
                if p_sum <= rem_exp:
                    for i in pending:
                        alloc[i] = desired[i]
                        rem_exp -= desired[i]
                    pending = []
                    break
                progressed = False
                next_pending: list[int] = []
                for i in pending:
                    share = max(1, int(rem_exp * desired[i] / p_sum))
                    if desired[i] <= share:
                        alloc[i] = desired[i]
                        rem_exp -= desired[i]
                        progressed = True
                    else:
                        next_pending.append(i)
                if not progressed:
                    for i in next_pending:
                        share = int(rem_exp * desired[i] / sum(desired[j] for j in next_pending))
                        alloc[i] = share
                    leftover = rem_exp - sum(alloc[i] for i in next_pending)
                    for i in next_pending[:max(0, leftover)]:
                        alloc[i] += 1
                    break
                pending = next_pending

    # 2. Water-filling for non-explicit items over remaining budget
    rem = max(0, avail - sum(alloc))
    unfilled = list(implicit_idx)
    while unfilled and rem > 0:
        share = rem // len(unfilled)
        if share <= 0:
            for i in unfilled[:rem]:
                alloc[i] = 1
            break
        satisfied = [i for i in unfilled if lengths[i] <= share]
        if not satisfied:
            extra = rem - share * len(unfilled)
            for pos, i in enumerate(unfilled):
                alloc[i] = share + (1 if pos < extra else 0)
            rem = 0
            break
        for i in satisfied:
            alloc[i] = lengths[i]
            rem -= lengths[i]
        unfilled = [i for i in unfilled if i not in satisfied]

    return alloc
_IDENT_TOKEN_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{1,}\b")
_IMPORT_LINE_RE = re.compile(
    r"^\s*(?:from\s+\S+\s+import\b|import\s+\S+|using\s+\S+|#include\s+[<\"][^>\"]+[>\"]|use\s+\S+|const\s+\S+\s*=\s*require\()"
)
_BUNDLE_STOP_WORDS = frozenset({
    "self", "cls", "none", "true", "false", "return", "pass", "break", "continue",
    "if", "else", "elif", "for", "while", "try", "except", "finally", "with", "as",
    "def", "class", "async", "await", "yield", "import", "from", "lambda", "raise",
    "in", "is", "not", "and", "or", "str", "int", "float", "bool", "list", "dict",
    "set", "tuple", "any", "object", "type", "len", "range", "enumerate", "isinstance",
    "public", "private", "protected", "internal", "static", "readonly", "void", "var",
    "const", "let", "function", "export", "default", "new", "this", "super", "null",
})


def _locate_symbol_file(
    symbol_query: str,
    root: Path,
    *,
    index_dir: Path | None = None,
) -> tuple[Path | None, list[str]]:
    """Auto-locate the workspace source file defining ``symbol_query`` (fast byte pre-filter + symbol index)."""
    query = normalize_name_path(symbol_query)
    if not query:
        return None, []
    short_name = query.rsplit(".", 1)[-1].rsplit("::", 1)[-1]
    needle = short_name.encode("utf-8", errors="ignore")
    if not needle:
        return None, []

    from .refs import _iter_source_files

    exact_hits: list[tuple[int, Path, str]] = []
    partial_hits: list[tuple[int, Path, str]] = []
    scanned = 0
    for fpath in _iter_source_files(root):
        scanned += 1
        if scanned > 1500:
            break
        try:
            raw = fpath.read_bytes()
        except OSError:
            continue
        if needle not in raw:
            continue
        try:
            idx = get_or_build_index(fpath, index_dir=index_dir)
        except Exception:
            continue
        sym, _ = resolve_symbol(idx, query, filename=fpath.name)
        if sym is None:
            continue
        try:
            rel = fpath.relative_to(root).as_posix()
        except ValueError:
            rel = str(fpath)
        low_rel = rel.lower()
        is_test = (
            "/tests/" in f"/{low_rel}"
            or low_rel.startswith("tests/")
            or Path(low_rel).name.startswith("test_")
            or Path(low_rel).name.endswith(("_test.py", "_test.go", "tests.cs", "test.cs"))
        )
        priority = 1 if is_test else 0
        if sym.qualname == query or sym.name == query:
            exact_hits.append((priority, fpath, rel))
        else:
            partial_hits.append((priority, fpath, rel))
        if len(exact_hits) >= 4 and any(p == 0 for p, _, _ in exact_hits):
            break

    ranked = sorted(exact_hits, key=lambda x: (x[0], len(x[2]))) or sorted(partial_hits, key=lambda x: (x[0], len(x[2])))
    if not ranked:
        return None, []
    return ranked[0][1], [rel for _, _, rel in ranked[1:5]]


def _build_context_bundle(
    path: Path,
    *,
    root: Path,
    symbol_query: str = "",
    start_line: int | None = None,
    end_line: int | None = None,
    index_dir: Path | None = None,
    max_bytes: int = 2400,
) -> str:
    """Build a compact 1-turn context bundle: imports/local signatures + top callers + related tests."""
    if max_bytes < 240 or not path.is_file():
        return ""
    try:
        index = get_or_build_index(path, index_dir=index_dir)
    except Exception:
        index = None

    target_sym = None
    if index is not None:
        if symbol_query:
            target_sym, _ = resolve_symbol(index, symbol_query, filename=path.name)
        elif start_line is not None:
            best_span = 10**9
            for s in index.symbols:
                if s.start_line <= start_line <= s.end_line:
                    span = s.end_line - s.start_line
                    if span < best_span:
                        best_span = span
                        target_sym = s

    try:
        file_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        file_lines = []

    if target_sym is not None and file_lines:
        body_lines = file_lines[max(0, target_sym.start_line - 1) : min(len(file_lines), target_sym.end_line)]
    elif start_line is not None and file_lines:
        s_i = max(0, start_line - 1)
        e_i = min(len(file_lines), (end_line or (start_line + 120)))
        body_lines = file_lines[s_i:e_i]
    else:
        body_lines = file_lines[:120]

    body_text = "\n".join(body_lines)
    used_tokens = {
        tok
        for tok in _IDENT_TOKEN_RE.findall(body_text)
        if tok.lower() not in _BUNDLE_STOP_WORDS and len(tok) >= 2
    }

    sections: list[str] = ["#### Context Bundle"]

    # 1. Local helper/type signatures defined in the same file and referenced in target
    if index is not None and used_tokens:
        local_sigs: list[str] = []
        for s in index.symbols:
            if target_sym is not None:
                if s.qualname == target_sym.qualname:
                    continue
                if s.start_line >= target_sym.start_line and s.end_line <= target_sym.end_line:
                    continue
            if s.name in used_tokens:
                sig_preview = s.sig.replace("\n", " ").strip()[:160]
                local_sigs.append(f"- {s.kind} `{s.qualname}` (L{s.start_line}-{s.end_line}): `{sig_preview}`")
                if len(local_sigs) >= 8:
                    break
        if local_sigs:
            sections.append("Local referenced symbols:\n" + "\n".join(local_sigs))

    # 2. Relevant top-of-file imports matching tokens in target
    if file_lines and used_tokens:
        rel_imports: list[str] = []
        for ln in file_lines[:120]:
            stripped = ln.strip()
            if not _IMPORT_LINE_RE.match(stripped):
                continue
            imp_toks = set(_IDENT_TOKEN_RE.findall(stripped))
            if imp_toks & used_tokens:
                rel_imports.append(stripped[:160])
                if len(rel_imports) >= 8:
                    break
        if rel_imports:
            sections.append("Relevant imports:\n" + "\n".join(f"- {imp}" for imp in rel_imports))

    try:
        rel_path = path.relative_to(root).as_posix()
    except ValueError:
        rel_path = path.name

    # 3. Top cross-file callers/references (excluding definition span itself)
    ref_query = (target_sym.name if target_sym is not None else symbol_query.rsplit(".", 1)[-1]).strip()
    if ref_query and len(ref_query) >= 2:
        try:
            from .refs import find_references

            _, ref_txt, _, _, _ = find_references(
                ref_query,
                root,
                code_only=True,
                limit=12,
                max_bytes=1400,
                index_dir=index_dir,
            )
            callers: list[str] = []
            for raw_ln in ref_txt.splitlines():
                m = re.match(r"^\s*\[(ref|def)\]\s+([^\s:|]+):(\d+)\|(.*)$", raw_ln)
                if not m:
                    continue
                tag, c_rel, c_ln_s, c_snip = m.group(1), m.group(2).replace("\\", "/"), m.group(3), m.group(4).strip()
                if tag == "def":
                    continue
                try:
                    c_ln = int(c_ln_s)
                except ValueError:
                    continue
                if target_sym is not None and c_rel.lower() == rel_path.lower():
                    if target_sym.start_line <= c_ln <= target_sym.end_line:
                        continue
                callers.append(f"- {c_rel}:{c_ln}: {c_snip[:110]}")
                if len(callers) >= 6:
                    break
            if callers:
                sections.append(f"Top callers/refs (`{ref_query}`):\n" + "\n".join(callers))
        except Exception:
            pass

    # 4. Related test files
    try:
        from .dev_tools import _find_related_tests

        rel_tests = _find_related_tests(root, [rel_path], set())[:4]
        if rel_tests:
            sections.append("Related tests: " + ", ".join(rel_tests))
    except Exception:
        pass

    if len(sections) <= 1:
        return ""
    return cap_utf8_bytes("\n".join(sections), max_bytes=max_bytes)


def _check_edited_syntax(path: Path, text: str) -> str | None:
    """Return a local Python/JSON syntax error and its surrounding lines."""
    error = syntax_error(path, text)
    if error is None:
        return None
    lineno = error.lineno or 1
    msg = f"{type(error).__name__}: {error.msg}"

    lines = text.splitlines()
    start = max(1, (lineno or 1) - 3)
    end = min(len(lines), (lineno or 1) + 3)
    snippet_lines = [f"{path.name}:{lineno}: {msg}"]
    for i in range(start, end + 1):
        prefix = ">>>" if i == lineno else "   "
        snippet_lines.append(f"{prefix} {i}: {lines[i - 1]}")
    return "\n".join(snippet_lines)


def read_decision_evidence(
    source_id: int,
    *,
    workspace: str | None,
    start_line: int = 1,
    end_line: int = 200,
    context_store: Any = None,
    max_bytes: int | None = None,
    read_tracker: ReadTracker | None = None,
) -> str:
    """Open decision evidence under server-enforced workspace ownership (never legacy unscoped)."""
    return read_slices(
        [{"source_id": source_id, "start_line": start_line, "end_line": end_line}],
        max_bytes=max_bytes,
        context_store=context_store,
        read_tracker=read_tracker,
        workspace=workspace,
        require_workspace=True,
    )


def read_slices(
    requests: list[dict[str, Any]],
    *,
    root: Path | None = None,
    max_bytes: int | None = None,
    hard_max_bytes: int | None = None,
    requested_max_bytes: int | None = None,
    context_store: Any = None,
    index_dir: Path | None = None,
    hint_style: str = "mcp",
    telemetry: dict[str, int] | None = None,
    read_tracker: ReadTracker | None = None,
    workspace: str | None = None,
    require_workspace: bool = False,
    session_id: str | None = None,
    data_dir: Path | str | None = None,
) -> str:
    """Read multiple ``{path | source_id, start_line, end_line, max_lines, max_bytes}`` slices in one call."""
    if not requests:
        return "[frostbyte: no slices requested]"

    tracker = read_tracker if read_tracker is not None else default_read_tracker
    reqs = requests[:25]
    if max_bytes is None:
        default_cap = _compute_default_slice_max_bytes(reqs)
        max_bytes = max(256, int(default_cap))
    else:
        max_bytes = max(256, int(max_bytes))
    if hard_max_bytes is not None:
        hard_cap = max(256, int(hard_max_bytes))
        if max_bytes > hard_cap:
            if requested_max_bytes is None:
                requested_max_bytes = max_bytes
            max_bytes = hard_cap
    else:
        hard_cap = None

    no_spill_note = ""
    if requested_max_bytes is not None and requested_max_bytes > max_bytes:
        no_spill_note = (
            f"\n[no-spill cap: requested {requested_max_bytes:,} B clamped to {max_bytes:,} B inline limit; "
            "split remaining ranges across parallel fb_read_slices calls in one turn to read more without spilling]"
        )
    no_spill_note_bytes = len(no_spill_note.encode("utf-8", errors="replace")) if no_spill_note else 0

    resolved_store = context_store
    file_cache: dict[Path, list[str]] = {}
    base_root = (root or Path.cwd()).resolve()

    def _render_item(item: dict[str, Any], render_budget: int) -> dict[str, Any]:
        raw_sid = item.get("source_id")
        raw_path = str(item.get("path") or "").strip()
        symbol_query = str(item.get("symbol") or "").strip()
        want_bundle = bool(item.get("bundle", False))
        want_outline = bool(item.get("outline", False))
        signatures_only = bool(item.get("signatures_only", False))
        want_skeleton = bool(item.get("skeleton", False))
        include_info = bool(item.get("include_info", False))
        include_body = item.get("include_body")
        raw_depth = item.get("depth")
        try:
            sym_depth: int | None = max(0, int(raw_depth)) if raw_depth is not None and not isinstance(raw_depth, bool) else None
        except (TypeError, ValueError):
            sym_depth = None
        slice_query = str(item.get("query") or "").strip()
        has_explicit_start = item.get("start_line") is not None
        has_explicit_end = item.get("end_line") is not None
        raw_max_lines = item.get("max_lines")
        item_max_lines: int | None = None
        if raw_max_lines is not None and not isinstance(raw_max_lines, bool):
            try:
                item_max_lines = max(1, int(raw_max_lines))
            except (TypeError, ValueError):
                item_max_lines = None
        raw_item_mb = item.get("max_bytes")
        item_max_bytes: int | None = None
        if raw_item_mb is not None and not isinstance(raw_item_mb, bool):
            try:
                item_max_bytes = max(256, min(max_bytes, int(raw_item_mb)))
            except (TypeError, ValueError):
                item_max_bytes = None
        try:
            sym_offset = max(0, int(item.get("offset") or 0))
        except (TypeError, ValueError):
            sym_offset = 0
        raw_limit = item.get("limit")
        try:
            sym_limit = int(raw_limit) if raw_limit is not None else None
        except (TypeError, ValueError):
            sym_limit = None
        try:
            start_line = max(1, int(item.get("start_line") or 1))
        except (TypeError, ValueError):
            start_line = 1
        end_line_opt: int | None = None
        if has_explicit_end:
            try:
                end_line_opt = max(start_line, int(item.get("end_line") or start_line))
            except (TypeError, ValueError):
                end_line_opt = None
        if item_max_lines is not None:
            ml_end = start_line + item_max_lines - 1
            end_line_opt = min(end_line_opt, ml_end) if end_line_opt is not None else ml_end

        alt_matches: list[str] = []
        if not raw_path and raw_sid is None and symbol_query:
            located, alt_matches = _locate_symbol_file(symbol_query, base_root, index_dir=index_dir)
            if located is not None:
                try:
                    raw_path = located.relative_to(base_root).as_posix()
                except ValueError:
                    raw_path = str(located)
            else:
                block = f"### symbol::{symbol_query}\n[error: symbol '{symbol_query}' not found in workspace]\n"
                return {
                    "item": item,
                    "raw_path": f"symbol::{symbol_query}",
                    "raw_sid": None,
                    "start_line": start_line,
                    "end_line_opt": end_line_opt,
                    "block": block,
                    "b_len": len(block.encode("utf-8", errors="replace")),
                    "item_max_bytes": item_max_bytes,
                    "raw_slice_meta": None,
                    "track_kind": "none",
                    "track_path": None,
                    "track_payload": None,
                    "total_lines": 0,
                    "file_size": 0,
                    "is_raw_file": False,
                    "want_skeleton": want_skeleton,
                    "slice_query": slice_query,
                    "want_outline": want_outline,
                    "signatures_only": signatures_only,
                }

        disk_path = _resolve_path(raw_path, root) if raw_path else None
        raw_slice_meta: tuple[Path, int, int, bool] | None = None
        track_kind = "none"
        track_path: Path | None = None
        track_payload: Any = None
        total_lines = 0
        file_size = 0
        is_raw_file = False

        if raw_sid is not None and (disk_path is None or not disk_path.is_file()):
            nonlocal resolved_store
            try:
                sid = int(raw_sid)
                if sid <= 0:
                    raise ValueError("source_id must be positive")
            except (TypeError, ValueError):
                block = f"### source_id={raw_sid}\n[error: invalid source_id]\n"
            else:
                if resolved_store is None:
                    from .config import default_data_dir
                    from .context_store import ContextStore

                    resolved_store = ContextStore(default_data_dir() / "context.db")
                sid_end = end_line_opt if end_line_opt is not None else (start_line + 400)
                if workspace is not None:
                    src_res = resolved_store.read_lines(
                        sid, start_line=start_line, end_line=sid_end, workspace=str(workspace)
                    )
                elif require_workspace:
                    src_res = None
                else:
                    src_res = resolved_store.read_lines(sid, start_line=start_line, end_line=sid_end)
                if src_res is None:
                    if workspace is not None or require_workspace:
                        block = f"### source_id={sid}\n[error: evidence unavailable for workspace]\n"
                    else:
                        block = f"### source_id={sid}\n[error: source_id not found]\n"
                elif src_res["total_lines"] == 0:
                    block = f"### source_id={sid} ({src_res['label']}):0-0 (of 0)\n(empty source)\n"
                else:
                    total_lines = int(src_res["total_lines"])
                    body = "\n".join(src_res["lines"])
                    block = (
                        f"### source_id={sid} ({src_res['label']}):"
                        f"{src_res['start_line']}-{src_res['end_line']} (of {src_res['total_lines']})\n"
                        f"{body}\n"
                    )
        else:
            path = disk_path if disk_path is not None else _resolve_path(raw_path, root)
            remaining_for_item = max(512, render_budget)
            bundle_reserve = min(2400, max(700, int(remaining_for_item * 0.35))) if want_bundle else 0
            code_budget = max(512, remaining_for_item - bundle_reserve)
            ar_handled = False
            is_derived_req = bool(
                want_outline
                or signatures_only
                or want_skeleton
                or slice_query
                or want_bundle
                or include_info
                or (include_body is False)
            )
            if session_id and not is_derived_req and path.is_file():
                try:
                    from . import headshot_anti_reread as _hs_ar

                    _ar_ev = _hs_ar.evaluate_read_request_against_delivered(
                        sid=str(session_id),
                        path=path,
                        start_line=start_line if has_explicit_start else None,
                        end_line=end_line_opt if (has_explicit_end or item_max_lines is not None) else None,
                        symbol=symbol_query,
                        derived_view=False,
                        data_dir=data_dir,
                    )
                    _ar_st = _ar_ev.get("status")
                    if _ar_st == "full_duplicate":
                        _rs, _re = _ar_ev.get("requested_range") or (start_line, end_line_opt or start_line)
                        _hs_ar.append_anti_reread_event(
                            sid=str(session_id),
                            tool_name="fb_read_slices",
                            attempted_duplicate=True,
                            intervened=True,
                            action="reuse_tool_contract",
                            path=raw_path or str(_ar_ev.get("rel_path") or ""),
                            requested_range=f"L{_rs}-L{_re}",
                            covered_ranges=_ar_ev.get("covered_ranges") or (),
                            uncovered_ranges=[],
                            pack_hash=str(_ar_ev.get("pack_hash") or ""),
                            workspace=base_root,
                            data_dir=data_dir,
                        )
                        block = _hs_ar.format_reused_slice_block(_ar_ev, raw_path=raw_path)
                        if telemetry is not None:
                            telemetry["anti_reread_reused"] = telemetry.get("anti_reread_reused", 0) + 1
                        ar_handled = True
                    elif _ar_st == "partial_overlap" and not symbol_query:
                        _uncov = list(_ar_ev.get("uncovered_ranges") or ())
                        _cov_ov = list(_ar_ev.get("covered_overlapping") or ())
                        if _uncov:
                            _rs, _re = _ar_ev.get("requested_range") or (start_line, end_line_opt or start_line)
                            _hs_ar.append_anti_reread_event(
                                sid=str(session_id),
                                tool_name="fb_read_slices",
                                attempted_duplicate=True,
                                intervened=True,
                                action="narrow_tool_contract",
                                path=raw_path or str(_ar_ev.get("rel_path") or ""),
                                requested_range=f"L{_rs}-L{_re}",
                                covered_ranges=_ar_ev.get("covered_ranges") or (),
                                uncovered_ranges=_uncov,
                                legitimate_reread_reason="partial_overlap",
                                pack_hash=str(_ar_ev.get("pack_hash") or ""),
                                workspace=base_root,
                                data_dir=data_dir,
                            )
                            lines = file_cache.get(path)
                            if lines is None:
                                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
                                file_cache[path] = lines
                            total = len(lines)
                            total_lines = total
                            is_raw_file = True
                            cov_lbl = ", ".join(f"L{a}-L{b}" for a, b in _cov_ov)
                            parts_out: list[str] = [
                                f"[anti-re-read partial reuse: {raw_path} {cov_lbl} already delivered verbatim in active Head-Shot context; fetching only uncovered lines below]"
                            ]
                            seg_ranges: list[tuple[int, int]] = []
                            for u_s, u_e in _uncov:
                                s_c = max(1, min(u_s, total))
                                e_c = max(s_c, min(u_e, total))
                                seg_lines = [f"{idx}: {lines[idx - 1]}" for idx in range(s_c, e_c + 1)]
                                parts_out.append(f"### {raw_path}:{s_c}-{e_c} (of {total})\n" + "\n".join(seg_lines))
                                seg_ranges.append((s_c, e_c))
                            block = "\n".join(parts_out) + "\n"
                            if len(seg_ranges) == 1:
                                raw_slice_meta = (path, seg_ranges[0][0], seg_ranges[0][1], True)
                            else:
                                track_kind = "query"
                                track_path = path
                            if telemetry is not None:
                                telemetry["anti_reread_narrowed"] = telemetry.get("anti_reread_narrowed", 0) + 1
                            ar_handled = True
                    elif _ar_ev.get("invalidation_reason") or _ar_ev.get("reason") in (
                        "user_requested_reread",
                        "context_compacted",
                        "content_changed",
                    ):
                        _hs_ar.append_anti_reread_event(
                            sid=str(session_id),
                            tool_name="fb_read_slices",
                            attempted_duplicate=False,
                            intervened=False,
                            action="allow_legitimate",
                            path=raw_path or str(_ar_ev.get("rel_path") or ""),
                            legitimate_reread_reason=str(_ar_ev.get("reason") or ""),
                            invalidation_reason=str(_ar_ev.get("invalidation_reason") or ""),
                            pack_hash=str(_ar_ev.get("pack_hash") or ""),
                            workspace=base_root,
                            data_dir=data_dir,
                        )
                except Exception:
                    ar_handled = False
            if ar_handled:
                pass
            elif not path.is_file():
                block = f"### {raw_path}\n[error: file not found]\n"
            elif symbol_query and want_outline:
                label = "signatures" if signatures_only else "outline"
                nav_banner = f"[{label.upper()} — NAVIGATION ONLY; read raw lines before editing]\n"
                hdr_overhead = len(f"### {raw_path}::{symbol_query} ({label})\n{nav_banner}\n".encode("utf-8", errors="replace")) + 16
                code, out_out, out_raw_b, _, out_hit = format_outline(
                    path,
                    index_dir=index_dir,
                    max_bytes=max(512, code_budget - hdr_overhead),
                    signatures_only=signatures_only,
                    offset=sym_offset,
                    limit=sym_limit,
                    hint_style=hint_style,
                    display_path=raw_path,
                    depth=sym_depth,
                    symbol_prefix=symbol_query,
                    include_info=include_info,
                )
                if telemetry is not None and code == 0:
                    telemetry["raw_bytes"] = telemetry.get("raw_bytes", 0) + int(out_raw_b or 0)
                    if out_hit:
                        telemetry["cache_hits"] = telemetry.get("cache_hits", 0) + 1
                if code == 0:
                    track_kind = "nav"
                    track_path = path
                block = (
                    f"### {raw_path}::{symbol_query} ({label})\n{nav_banner}{out_out}\n"
                    if code == 0
                    else f"### {raw_path}::{symbol_query} ({label})\n[error: {out_out}]\n"
                )
            elif symbol_query:
                eff_sigs_only = signatures_only or (include_body is False)
                nav_banner = (
                    "[SIGNATURES — NAVIGATION ONLY; read raw lines before editing]\n"
                    if eff_sigs_only
                    else ""
                )
                hdr_overhead = len(f"### {raw_path}::{symbol_query}\n{nav_banner}\n".encode("utf-8", errors="replace")) + 16
                code, sym_out, sym_raw_b, _, sym_hit = extract_symbol(
                    path,
                    symbol_query,
                    index_dir=index_dir,
                    max_bytes=max(512, code_budget - hdr_overhead),
                    signatures_only=eff_sigs_only,
                    include_info=include_info,
                    hint_style=hint_style,
                    display_path=raw_path,
                )
                if telemetry is not None and code == 0:
                    telemetry["raw_bytes"] = telemetry.get("raw_bytes", 0) + int(sym_raw_b or 0)
                    if sym_hit:
                        telemetry["cache_hits"] = telemetry.get("cache_hits", 0) + 1
                if code == 0:
                    track_path = path
                    if eff_sigs_only:
                        track_kind = "nav"
                    else:
                        track_kind = "symbol"
                        track_payload = sym_out
                alt_note = f"\n[other definitions: {', '.join(alt_matches)}]" if alt_matches else ""
                block = (
                    f"### {raw_path}::{symbol_query}\n{nav_banner}{sym_out}{alt_note}\n"
                    if code == 0
                    else f"### {raw_path}::{symbol_query}\n[error: {sym_out}]\n"
                )
            elif slice_query:
                hdr_overhead = len(f"### {raw_path} (query)\n\n".encode("utf-8", errors="replace")) + 16
                code, q_out, q_raw_b, _ = filter_by_query(
                    path,
                    slice_query,
                    max_bytes=max(512, code_budget - hdr_overhead),
                    display_path=raw_path,
                )
                if telemetry is not None and code == 0:
                    telemetry["raw_bytes"] = telemetry.get("raw_bytes", 0) + int(q_raw_b or 0)
                if code == 0:
                    track_kind = "query"
                    track_path = path
                block = f"### {raw_path} (query)\n{q_out}\n" if code == 0 else f"### {raw_path} (query)\n[error: {q_out}]\n"
            elif want_skeleton:
                hdr_overhead = len(f"### {raw_path} (skeleton)\n\n".encode("utf-8", errors="replace")) + 16
                code, sk_out, sk_raw_b, _ = format_skeleton(
                    path,
                    start_line=start_line if has_explicit_start else None,
                    end_line=end_line_opt if (has_explicit_end or item_max_lines is not None) else None,
                    max_bytes=max(512, code_budget - hdr_overhead),
                    display_path=raw_path,
                )
                if telemetry is not None and code == 0:
                    telemetry["raw_bytes"] = telemetry.get("raw_bytes", 0) + int(sk_raw_b or 0)
                if code == 0:
                    track_kind = "nav"
                    track_path = path
                block = f"### {raw_path} (skeleton)\n{sk_out}\n" if code == 0 else f"### {raw_path} (skeleton)\n[error: {sk_out}]\n"
            elif want_outline or signatures_only:
                label = "signatures" if signatures_only and not want_outline else "outline"
                nav_banner = f"[{label.upper()} — NAVIGATION ONLY; read raw lines before editing]\n"
                hdr_overhead = len(f"### {raw_path} ({label})\n{nav_banner}\n".encode("utf-8", errors="replace")) + 16
                code, out_out, out_raw_b, _, out_hit = format_outline(
                    path,
                    index_dir=index_dir,
                    max_bytes=max(512, code_budget - hdr_overhead),
                    signatures_only=signatures_only,
                    offset=sym_offset,
                    limit=sym_limit,
                    hint_style=hint_style,
                    display_path=raw_path,
                    depth=sym_depth,
                    include_info=include_info,
                )
                if telemetry is not None and code == 0:
                    telemetry["raw_bytes"] = telemetry.get("raw_bytes", 0) + int(out_raw_b or 0)
                    if out_hit:
                        telemetry["cache_hits"] = telemetry.get("cache_hits", 0) + 1
                if code == 0:
                    track_kind = "nav"
                    track_path = path
                block = f"### {raw_path} ({label})\n{nav_banner}{out_out}\n" if code == 0 else f"### {raw_path} ({label})\n[error: {out_out}]\n"
            else:
                is_raw_file = True
                try:
                    file_size = path.stat().st_size
                    if telemetry is not None:
                        telemetry["raw_bytes"] = telemetry.get("raw_bytes", 0) + int(file_size)
                    if path not in file_cache and file_size > 2_000_000:
                        # Stream large files line-by-line so huge logs never stall/OOM MCP.
                        numbered: list[str] = []
                        acc_bytes = 0
                        stream_stop_bytes = max(4096, render_budget + 2048)
                        last_seen = 0
                        reached_eof = True
                        with path.open("r", encoding="utf-8", errors="replace") as fh:
                            for idx, raw_ln in enumerate(fh, start=1):
                                last_seen = idx
                                if idx < start_line:
                                    continue
                                if end_line_opt is not None and idx > end_line_opt:
                                    reached_eof = False
                                    break
                                line_txt = f"{idx}: {raw_ln.rstrip(chr(10)).rstrip(chr(13))}"
                                numbered.append(line_txt)
                                acc_bytes += len(line_txt.encode("utf-8", errors="replace")) + 1
                                if acc_bytes > stream_stop_bytes:
                                    reached_eof = False
                                    break
                        if last_seen == 0:
                            block = f"### {raw_path}:0-0 (of 0)\n(empty file)\n"
                        elif not numbered:
                            rng_end = end_line_opt if end_line_opt is not None else last_seen
                            block = f"### {raw_path}:{start_line}-{rng_end} (of {last_seen})\n(range past EOF)\n"
                        else:
                            actual_end = start_line + len(numbered) - 1
                            total_lines = last_seen if reached_eof else 0
                            total_label = str(last_seen) if reached_eof else f"{actual_end}+"
                            body = "\n".join(numbered)
                            block = f"### {raw_path}:{start_line}-{actual_end} (of {total_label})\n{body}\n"
                            raw_slice_meta = (path, start_line, actual_end, False)
                    else:
                        lines = file_cache.get(path)
                        if lines is None:
                            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
                            file_cache[path] = lines
                        total = len(lines)
                        total_lines = total
                        if total == 0:
                            block = f"### {raw_path}:0-0 (of 0)\n(empty file)\n"
                        else:
                            s = min(start_line, total)
                            e = min(end_line_opt, total) if end_line_opt is not None else total
                            numbered = [f"{idx}: {lines[idx - 1]}" for idx in range(s, e + 1)]
                            body = "\n".join(numbered)
                            block = f"### {raw_path}:{s}-{e} (of {total})\n{body}\n"
                            raw_slice_meta = (path, s, e, True)
                except OSError as exc:
                    block = f"### {raw_path}\n[error: {exc}]\n"

            if want_bundle and path.is_file() and not block.startswith("### " + raw_path + "\n[error:"):
                b_budget = max(320, remaining_for_item - len(block.encode("utf-8", errors="replace")) - 32)
                bundle_txt = _build_context_bundle(
                    path,
                    root=base_root,
                    symbol_query=symbol_query,
                    start_line=start_line if not symbol_query else None,
                    end_line=end_line_opt if not symbol_query else None,
                    index_dir=index_dir,
                    max_bytes=min(2800, b_budget),
                )
                if bundle_txt:
                    block = f"{block}\n{bundle_txt}\n"

        return {
            "item": item,
            "raw_path": raw_path,
            "raw_sid": raw_sid,
            "start_line": start_line,
            "end_line_opt": end_line_opt,
            "block": block,
            "b_len": len(block.encode("utf-8", errors="replace")),
            "item_max_bytes": item_max_bytes,
            "raw_slice_meta": raw_slice_meta,
            "track_kind": track_kind,
            "track_path": track_path,
            "track_payload": track_payload,
            "total_lines": total_lines,
            "file_size": file_size,
            "is_raw_file": is_raw_file,
            "want_skeleton": want_skeleton,
            "slice_query": slice_query,
            "want_outline": want_outline,
            "signatures_only": signatures_only,
        }

    def _credit_entry(entry: dict[str, Any], shown_text: str, *, truncated: bool) -> None:
        tk = entry["track_kind"]
        tp = entry["track_path"]
        if tk == "nav" and tp is not None:
            tracker.record_nav_only(tp)
        elif tk == "query" and tp is not None:
            for q_ln in re.findall(r"(?m)^(\d+):", shown_text):
                ln_i = int(q_ln)
                tracker.record_raw(tp, ln_i, ln_i)
        elif tk == "symbol" and tp is not None:
            sym_lns = [int(n) for n in re.findall(r"(?m)^(\d+):", shown_text)]
            if sym_lns:
                tracker.record_raw(
                    tp,
                    min(sym_lns),
                    max(sym_lns),
                    partial_cutoff=max(sym_lns) if truncated else None,
                )
            else:
                sym_out = str(entry.get("track_payload") or "")
                m_hdr = re.search(r"\[frostbyte symbol:[^\]]*\bL(\d+)-L(\d+)\b", sym_out)
                if m_hdr:
                    s_ln, e_ln = int(m_hdr.group(1)), int(m_hdr.group(2))
                    first_ln = sym_out.splitlines()[0] if sym_out else ""
                    is_trunc = truncated or ("… [truncated" in sym_out) or (" of L" in first_ln)
                    tracker.record_raw(tp, s_ln, e_ln, partial_cutoff=e_ln if is_trunc else None)
        elif entry["raw_slice_meta"] is not None:
            r_path, r_start, r_end, _ = entry["raw_slice_meta"]
            if not truncated:
                tracker.record_raw(r_path, r_start, r_end)

    # Pass 1: Render valid request items (respecting per-item max_bytes when specified)
    entries: list[dict[str, Any]] = []
    for item in reqs:
        if not isinstance(item, dict):
            continue
        raw_sid = item.get("source_id")
        raw_path = str(item.get("path") or "").strip()
        symbol_query = str(item.get("symbol") or "").strip()
        if raw_sid is None and not raw_path and not symbol_query:
            continue
        raw_item_mb = item.get("max_bytes")
        pass1_cap = max_bytes
        if raw_item_mb is not None and not isinstance(raw_item_mb, bool):
            try:
                pass1_cap = max(256, min(max_bytes, int(raw_item_mb)))
            except (TypeError, ValueError):
                pass
        entries.append(_render_item(item, pass1_cap))

    if not entries:
        return "[frostbyte: no valid slices requested]"

    sep_overhead = max(0, len(entries) - 1)
    lengths = [int(e["b_len"]) for e in entries]
    explicit_caps = [e["item_max_bytes"] for e in entries]
    total_raw_bytes = sum(lengths) + sep_overhead

    # Fast path: everything fits inside max_bytes and per-item explicit caps -> ZERO truncation!
    if (
        total_raw_bytes <= max_bytes
        and all(explicit_caps[i] is None or lengths[i] <= int(explicit_caps[i] or 0) for i in range(len(entries)))
    ):
        for e in entries:
            _credit_entry(e, e["block"], truncated=False)
        rendered = cap_utf8_bytes("\n".join(e["block"] for e in entries).strip(), max_bytes=max_bytes)
        if telemetry is not None:
            telemetry["out_bytes"] = len(rendered.encode("utf-8", errors="replace"))
        return rendered

    # Budgeted path: allocate with explicit-priority + water-filling fair share
    budget_for_entries = max(256, max_bytes - sep_overhead - no_spill_note_bytes)
    alloc = _allocate_slice_budgets(lengths, budget_for_entries, explicit_caps)

    # Identify if exactly one item is truncated (eligible for safe function-end snapping below hard_cap)
    trunc_indices = [i for i, e in enumerate(entries) if e["b_len"] > alloc[i]]
    allow_snap_idx = trunc_indices[0] if len(trunc_indices) == 1 else -1

    effective_max_bytes = max_bytes
    snap_ceiling = max_bytes + SNAP_FUNCTION_SLACK_BYTES
    if hard_cap is not None:
        snap_ceiling = min(snap_ceiling, hard_cap)

    parts: list[str] = []
    omitted_labels: list[str] = []
    used_bytes = 0
    any_truncated = False

    for idx, entry in enumerate(entries):
        b_len = int(entry["b_len"])
        item_alloc = int(alloc[idx])
        block = str(entry["block"])
        raw_path = str(entry["raw_path"])
        raw_sid = entry["raw_sid"]
        raw_slice_meta = entry["raw_slice_meta"]

        # Fit completely if within item_alloc, or within tiny sibling finish slack when total stays <= max_bytes
        rem_other_alloc = sum(alloc[j] for j in range(idx + 1, len(entries)))
        can_finish_tail = (
            entry["item_max_bytes"] is None
            and b_len > item_alloc
            and (b_len - item_alloc) <= SIBLING_TAIL_FINISH_BYTES
            and (used_bytes + b_len + rem_other_alloc + sep_overhead + no_spill_note_bytes) <= max_bytes
        )
        if b_len <= item_alloc or can_finish_tail:
            _credit_entry(entry, block, truncated=False)
            parts.append(block)
            used_bytes += b_len
            continue

        any_truncated = True
        if item_alloc < 360 and parts:
            rs = entry["item"].get("start_line")
            re_ = entry["item"].get("end_line")
            if raw_path:
                rng_sfx = f":{rs}-{re_}" if rs is not None or re_ is not None else ""
                omitted_labels.append(f"{raw_path}{rng_sfx}")
            elif raw_sid is not None:
                omitted_labels.append(f"source_id={raw_sid}")
            continue

        # Trim on exact complete lines to fit item_alloc (reserving enough room for path + [PARTIAL:] + omitted symbols)
        kept: list[str] = []
        kept_bytes = 0
        reserve = (340 if len(entries) > 1 else 380) + min(140, len(raw_path.encode("utf-8", errors="replace")))
        line_budget = max(64, item_alloc - reserve)
        for line in block.splitlines(keepends=True):
            line_bytes = len(line.encode("utf-8", errors="replace"))
            if kept_bytes + line_bytes > line_budget:
                break
            kept.append(line)
            kept_bytes += line_bytes
        shown = "".join(kept)
        numbered = re.findall(r"(?m)^(\d+):", shown)
        last_kept_line = int(numbered[-1]) if numbered else 0
        snapped_fn = ""
        snapped_complete = False

        if (
            idx == allow_snap_idx
            and entry["item_max_bytes"] is None
            and raw_slice_meta is not None
            and raw_slice_meta[3]
            and last_kept_line >= raw_slice_meta[1]
        ):
            r_path, r_start, r_end, _ = raw_slice_meta
            cached_lines = file_cache.get(r_path)
            other_total = sum(
                min(int(entries[j]["b_len"]), int(alloc[j]))
                for j in range(len(entries))
                if j != idx
            )
            avail_snap_slack = max(0, snap_ceiling - (other_total + kept_bytes + sep_overhead + no_spill_note_bytes + 320))
            eff_slack = min(SNAP_FUNCTION_SLACK_BYTES, avail_snap_slack)
            if cached_lines is not None and eff_slack >= 64:
                snap_res = snap_end_line_to_function(
                    r_path,
                    cached_lines,
                    cut_line=last_kept_line,
                    requested_end=r_end,
                    slack_bytes=eff_slack,
                )
                if snap_res is not None:
                    snapped_fn, snapped_end = snap_res
                    extra = [
                        f"{ln_i}: {cached_lines[ln_i - 1]}\n"
                        for ln_i in range(last_kept_line + 1, snapped_end + 1)
                    ]
                    kept.extend(extra)
                    shown = "".join(kept)
                    kept_bytes = len(shown.encode("utf-8", errors="replace"))
                    last_kept_line = snapped_end
                    effective_max_bytes = min(
                        snap_ceiling,
                        max(effective_max_bytes, other_total + kept_bytes + sep_overhead + no_spill_note_bytes + 320),
                    )
                    snapped_complete = snapped_end >= r_end

        if raw_slice_meta is not None and last_kept_line >= raw_slice_meta[1]:
            tracker.record_raw(
                raw_slice_meta[0],
                raw_slice_meta[1],
                last_kept_line,
                partial_cutoff=None if snapped_complete else last_kept_line,
            )
        else:
            _credit_entry(entry, shown, truncated=not snapped_complete)

        if snapped_complete:
            snap_note = f"\n[snapped to end of '{snapped_fn}' at L{last_kept_line}]"
            part_txt = shown + snap_note
            parts.append(part_txt)
            used_bytes += len(part_txt.encode("utf-8", errors="replace"))
            continue

        start_ln = int(entry["start_line"])
        next_line = (last_kept_line + 1) if last_kept_line > 0 else start_ln
        source = f"source_id={raw_sid}" if raw_sid is not None else raw_path
        skel_tip = (
            ' or skeleton=true/query="..."'
            if (
                raw_sid is None
                and not entry["want_skeleton"]
                and not entry["slice_query"]
                and not entry["want_outline"]
                and not entry["signatures_only"]
            )
            else ""
        )
        snap_prefix = f"snapped to end of '{snapped_fn}' at L{last_kept_line}; " if snapped_fn else ""
        if entry["item_max_bytes"] is not None:
            cap_label = f"{item_alloc:,} B item budget"
        elif len(entries) > 1:
            cap_label = f"{item_alloc:,} B fair share of {max_bytes:,} B"
        else:
            cap_label = f"{max_bytes:,} B"

        prog_clause = ""
        tot_ln = int(entry.get("total_lines") or 0)
        if tot_ln > 0 and last_kept_line > 0:
            pct = min(100, max(1, int(round((last_kept_line - start_ln + 1) * 100 / tot_ln))))
            prog_clause = f" (L{start_ln}-L{last_kept_line}/{tot_ln}, {pct}%)"

        omitted_sym_clause = ""
        if raw_slice_meta is not None and raw_sid is None and last_kept_line > 0:
            _om_lines = file_cache.get(raw_slice_meta[0])
            if _om_lines and last_kept_line < raw_slice_meta[2]:
                from .headroom_transforms import extract_omitted_symbols, format_omitted_symbols_note

                _om_syms = extract_omitted_symbols(_om_lines[last_kept_line : raw_slice_meta[2]])
                _om_note = format_omitted_symbols_note(_om_syms, max_show=6)
                if _om_note:
                    omitted_sym_clause = f" {_om_note}"

        suggest_end = (
            min(raw_slice_meta[2], next_line + 79)
            if raw_slice_meta is not None and raw_slice_meta[2] >= next_line
            else (next_line + 79)
        )
        notice = (
            f"\n[PARTIAL: {snap_prefix}capped at {cap_label}{prog_clause}. "
            f"Continue {source} start_line={next_line}, end_line={suggest_end}{skel_tip}.{omitted_sym_clause} "
            "Read omitted lines before editing.]"
        )
        part_txt = shown + notice
        parts.append(part_txt)
        used_bytes += len(part_txt.encode("utf-8", errors="replace"))

    if omitted_labels:
        omitted_tail = ", ".join(omitted_labels[:8]) + (" ..." if len(omitted_labels) > 8 else "")
        parts.append(
            f"\n[frostbyte: remaining slices omitted at {max_bytes:,} B cap — "
            f"split across parallel fb_read_slices calls: {omitted_tail}]"
        )
    if any_truncated and no_spill_note:
        parts.append(no_spill_note)

    if not parts:
        return "[frostbyte: no valid slices requested]"
    final_cap = min(effective_max_bytes, hard_cap) if hard_cap is not None else effective_max_bytes
    rendered = cap_utf8_bytes("\n".join(parts).strip(), max_bytes=final_cap)
    if telemetry is not None:
        telemetry["out_bytes"] = len(rendered.encode("utf-8", errors="replace"))
    return rendered

def _normalize_newlines(text: str, nl: str) -> str:
    lf = text.replace("\r\n", "\n").replace("\r", "\n")
    return lf.replace("\n", "\r\n") if nl == "\r\n" else lf


def _occurrence_descriptor(content: str, needle: str, *, max_items: int = 4) -> str:
    """Return a compact `(occurrences: L1, L2 ~ 'snippet')` hint for ambiguous targets."""
    if not needle:
        return ""
    first_lines = needle.splitlines()
    snippet = " ".join((first_lines[0] if first_lines else needle).split())[:60]
    lines: list[int] = []
    start = 0
    step = max(1, len(needle))
    while len(lines) < max_items:
        idx = content.find(needle, start)
        if idx < 0:
            break
        lines.append(content.count("\n", 0, idx) + 1)
        start = idx + step
    if not lines:
        return ""
    joined = ", ".join(f"L{ln}" for ln in lines)
    more = ", ..." if content.count(needle) > len(lines) else ""
    return f" (occurrences: {joined}{more} ~ {snippet!r})"


def _raw_credit_snippet(
    content: str,
    start_line: int,
    end_line: int,
    *,
    max_lines: int = 20,
    max_chars: int = 1500,
) -> tuple[str, int, int] | None:
    """Return the exact edit-span raw lines (never neighbors) for gate feedback/credit."""
    lines = content.splitlines()
    if not lines:
        return None
    total = len(lines)
    s = max(1, min(total, int(start_line)))
    e = max(s, min(total, int(end_line)))
    lo = s
    hi = min(total, e, lo + max_lines - 1)
    body = "\n".join(f"{ln}: {lines[ln - 1]}" for ln in range(lo, hi + 1))
    if len(body) > max_chars:
        body = body[:max_chars].rstrip() + "\n... [raw snippet truncated]"
    return body, lo, hi


def _apply_single_edit(
    content: str,
    target: str,
    replacement: str,
    replace_all: bool,
    *,
    suffix: str = "",
    preserve_bom: bool = True,
) -> tuple[str | None, str | None]:
    bom, body = split_bom(content) if preserve_bom else ("", content)
    anchored = bool(bom and target.startswith(bom))
    if anchored:
        target = target.removeprefix(bom)
    if not target:
        return None, "target cannot be empty"
    file_nl = "\r\n" if "\r" in body else "\n"
    if not (body.startswith(target) if anchored else target in body):
        # Line-ending tolerance fallback (CRLF <-> LF).
        body_lf = _normalize_newlines(body, "\n")
        target_lf = _normalize_newlines(target, "\n")
        if not (body_lf.startswith(target_lf) if anchored else target_lf in body_lf):
            return None, "target not found"
        updated, error = _apply_single_edit(
            bom + body_lf, bom + target_lf if anchored else target_lf, replacement, replace_all,
            suffix=suffix, preserve_bom=preserve_bom,
        )
        return (_normalize_newlines(updated, file_nl), None) if updated is not None else (None, error)

    if anchored:
        return bom + replacement_at(body, 0, _normalize_newlines(replacement, file_nl), suffix, end=len(target)) + body[len(target):], None

    parts = body.split(target, -1 if replace_all else 1)
    if not replace_all and target in parts[1]:
        count = body.count(target)
        return None, (
            f"target matched {count} times; refine target or set replace_all=true"
            f"{_occurrence_descriptor(body, target)}"
        )
    repl = _normalize_newlines(replacement, file_nl)
    chunks = [parts[0]]
    index = len(parts[0])
    for part in parts[1:]:
        chunks.extend((replacement_at(body, index, repl, suffix, end=index + len(target)), part))
        index += len(target) + len(part)
    return bom + "".join(chunks), None


def _apply_line_range_edit(
    content: str,
    start_line: int,
    end_line: int,
    *,
    target: str,
    replacement: str,
    replace_all: bool,
    suffix: str = "",
) -> tuple[str | None, str | None]:
    """Replace 1-based inclusive ``start_line..end_line`` directly or scope a ``target`` edit inside that range."""
    file_nl = "\r\n" if "\r\n" in content else "\n"
    lines = content.splitlines(keepends=True)
    total = len(lines)
    if start_line < 1 or end_line < start_line:
        return None, f"invalid line range {start_line}-{end_line}"
    if total == 0:
        return None, f"line range {start_line}-{end_line} out of bounds for empty file"
    if end_line > total:
        return None, f"line range {start_line}-{end_line} out of bounds (file has {total} lines)"

    span_text = "".join(lines[start_line - 1 : end_line])
    if target:
        updated_span, err = _apply_single_edit(
            span_text, target, replacement, replace_all, suffix=suffix, preserve_bom=start_line == 1,
        )
        if updated_span is None:
            return None, f"{err} within lines {start_line}-{end_line}"
        new_span = updated_span
    else:
        bom, body = split_bom(span_text) if start_line == 1 else ("", span_text)
        repl = _normalize_newlines(without_payload_bom(replacement), file_nl)
        if repl and body.endswith(("\n", "\r")) and not repl.endswith(("\n", "\r")):
            repl += file_nl
        new_span = bom + repl

    return "".join(lines[: start_line - 1]) + new_span + "".join(lines[end_line:]), None


def _apply_symbol_edit(
    path: Path,
    content: str,
    symbol_query: str,
    *,
    target: str,
    replacement: str,
    replace_all: bool,
    position: str = "replace",
    index_cache: dict[Any, Any] | None = None,
    tmp_root: Path | None = None,
    out_span: list[tuple[int, int]] | None = None,
) -> tuple[str | None, str | None]:
    """Apply a symbol-scoped replace, insert-before, insert-after, or delete against ``content``."""
    pos = (position or "replace").strip().lower()
    if pos not in {"replace", "before", "after", "delete"}:
        return None, f"invalid position '{position}'; use 'replace', 'before', 'after', or 'delete'"
    if pos in {"before", "after", "delete"} and target:
        return None, f"position '{pos}' cannot be combined with 'target'"
    if not target and pos != "delete":
        replacement = without_payload_bom(replacement)
    if pos in {"before", "after"} and not replacement:
        return None, f"position '{pos}' requires non-empty 'replacement'"

    raw = content.encode("utf-8")
    content_hash = hashlib.sha256(raw).hexdigest()
    cache_key = (str(path), content_hash)
    index = index_cache.get(cache_key) if index_cache is not None else None
    if index is None:
        base_tmp = tmp_root if tmp_root is not None else Path(tempfile.mkdtemp(prefix="fb-sym-"))
        try:
            slot = base_tmp / content_hash[:12]
            slot.mkdir(parents=True, exist_ok=True)
            tmp_path = slot / (path.name or f"target{path.suffix or '.txt'}")
            tmp_path.write_bytes(raw)
            index = get_or_build_index(tmp_path, index_dir=slot / "idx")
            if index_cache is not None:
                index_cache[cache_key] = index
        finally:
            if tmp_root is None:
                shutil.rmtree(base_tmp, ignore_errors=True)

    sym, err_msg = resolve_symbol(index, symbol_query, filename=path.name)
    if sym is None:
        return None, err_msg or f"symbol '{symbol_query}' not found"
    if out_span is not None:
        out_span.append((int(sym.start_line), int(sym.end_line)))

    nl = "\r\n" if "\r\n" in content else "\n"
    old_span_lf = _normalize_newlines(raw[sym.start_byte : sym.end_byte].decode("utf-8", errors="replace"), "\n")
    bom, old_span_lf = split_bom(old_span_lf) if sym.start_byte == 0 else ("", old_span_lf)
    body_start = sym.start_byte + len(bom.encode("utf-8"))

    if pos == "before":
        ins_lf = _normalize_newlines(replacement, "\n")
        if not ins_lf.endswith("\n"):
            ins_lf += "\n"
        ins_bytes = _normalize_newlines(ins_lf, nl).encode("utf-8")
        updated_bytes = raw[:body_start] + ins_bytes + raw[body_start:]
    elif pos == "after":
        ins_lf = _normalize_newlines(replacement, "\n")
        sep_lf = ""
        prefix_bytes = raw[: sym.end_byte]
        if prefix_bytes and not prefix_bytes.endswith((b"\n", b"\r")):
            sep_lf = "\n"
        if (old_span_lf.endswith("\n") or sym.end_byte < len(raw)) and not ins_lf.endswith("\n"):
            ins_lf += "\n"
        ins_bytes = _normalize_newlines(sep_lf + ins_lf, nl).encode("utf-8")
        updated_bytes = raw[: sym.end_byte] + ins_bytes + raw[sym.end_byte :]
    elif pos == "delete":
        left = raw[:body_start]
        right = raw[sym.end_byte :]
        nl_b = nl.encode("utf-8")
        if left.endswith(nl_b + nl_b) and right.startswith(nl_b):
            right = right[len(nl_b) :]
        updated_bytes = left + right
    else:
        if target:
            norm_target = _normalize_newlines(target.removeprefix(bom) if bom else target, "\n")
            new_span_lf, error = _apply_single_edit(
                old_span_lf, norm_target, replacement, replace_all,
                suffix=path.suffix.lower(), preserve_bom=False,
            )
            if new_span_lf is None:
                return None, f"{error} inside symbol {sym.qualname}"
        else:
            new_span_lf = _normalize_newlines(replacement, "\n")

        if (old_span_lf.endswith("\n") or sym.end_byte < len(raw)) and new_span_lf and not new_span_lf.endswith("\n"):
            new_span_lf += "\n"

        new_span_bytes = _normalize_newlines(new_span_lf, nl).encode("utf-8")
        updated_bytes = raw[:body_start] + new_span_bytes + raw[sym.end_byte :]

    updated = updated_bytes.decode("utf-8", errors="replace")
    if path.suffix.lower() in PYTHON_SOURCE_SUFFIXES:
        error = syntax_error(path, updated)
        if error is not None:
            return None, f"syntax check failed after symbol edit: {error.msg} (line {error.lineno})"

    return updated, None


def apply_edits(
    edits: list[dict[str, Any]],
    *,
    root: Path | None = None,
    verify: str | None = None,
    verify_timeout: int = 30,
    dry_run: bool = False,
    check_syntax: bool = True,
    check_imports: bool = True,
    check_members: bool = True,
    check_scope: bool = True,
    require_raw_read: bool = False,
    rollback_on_verify_fail: bool = False,
    context_lines: int = 8,
    store: Any = None,
    session_id: str | None = None,
    index_dir: Path | None = None,
    read_tracker: ReadTracker | None = None,
    best_effort: bool = False,
) -> dict[str, Any]:
    """Atomically validate and apply up to 50 edits across files, check syntax/imports/members, and optionally run diagnose-grade verify."""
    if not edits:
        return {"applied": 0, "files": [], "error": "No edits provided"}
    if len(edits) > 50:
        return {"applied": 0, "files": [], "error": f"Too many edits ({len(edits)} > 50 limit)"}

    tracker = read_tracker if read_tracker is not None else default_read_tracker
    staged: dict[Path, str] = {}
    originals: dict[Path, bytes] = {}
    created_files: set[Path] = set()
    display_names: dict[Path, str] = {}
    edited_ranges: dict[Path, list[tuple[int, int]]] = {}
    errors: list[str] = []
    failed_edits: list[dict[str, Any]] = []
    failed_paths: set[Path] = set()
    failed_indices: set[int] = set()
    successful_by_path: dict[Path, list[int]] = {}
    index_cache: dict[Any, Any] = {}

    def _record_edit_failure(idx: int, raw_path: str, path: Path | None, message: str) -> None:
        errors.append(message)
        failed_edits.append({"index": idx, "path": raw_path, "reason": message})
        failed_indices.add(idx)
        if path is not None:
            failed_paths.add(path)

    # Order same-file line-range edits bottom-up (descending start_line) so earlier edits
    # that insert/delete lines never shift line numbers of later edits in the same batch.
    indexed_edits: list[tuple[int, Any]] = list(enumerate(edits, start=1))
    line_edit_positions_by_path: dict[Path, list[tuple[int, int, int, int]]] = {}
    for pos, (orig_idx, item) in enumerate(indexed_edits):
        if not isinstance(item, dict):
            continue
        if item.get("symbol") or item.get("create_if_missing"):
            continue
        rs = item.get("start_line")
        re_ = item.get("end_line")
        if rs is None or isinstance(rs, bool) or isinstance(re_, bool):
            continue
        rp = str(item.get("path") or "").strip()
        if not rp:
            continue
        try:
            si = int(rs)
            ei = int(re_) if re_ is not None else si
        except (TypeError, ValueError):
            continue
        if si >= 1 and ei >= si:
            line_edit_positions_by_path.setdefault(_resolve_path(rp, root), []).append((pos, orig_idx, si, ei))

    for p_key, entries in line_edit_positions_by_path.items():
        if len(entries) < 2:
            continue
        asc = sorted(entries, key=lambda t: (t[2], t[3], t[1]))
        for (p1, i1, s1, e1), (p2, i2, s2, e2) in zip(asc, asc[1:]):
            if s2 <= e1:
                _record_edit_failure(
                    i2,
                    p_key.name,
                    p_key,
                    f"Edit #{i1} and Edit #{i2} ({p_key.name}): overlapping line ranges "
                    f"({s1}-{e1} and {s2}-{e2}) on same file",
                )
        # Re-slot these positions in descending start_line order (bottom-up).
        desc = sorted(entries, key=lambda t: (t[2], t[3]), reverse=True)
        slots = sorted(e[0] for e in entries)
        reordered = [indexed_edits[e[0]] for e in desc]
        for slot, pair in zip(slots, reordered):
            indexed_edits[slot] = pair

    for idx, item in indexed_edits:
        if not isinstance(item, dict):
            _record_edit_failure(idx, "", None, f"Edit #{idx}: expected object")
            continue
        raw_path = str(item.get("path") or "").strip()
        path: Path | None = _resolve_path(raw_path, root) if raw_path else None
        if best_effort and path is not None and path in failed_paths:
            if idx not in failed_indices:
                errors.append(f"Edit #{idx} ({raw_path}): skipped because an earlier edit for this file failed")
                failed_edits.append({
                    "index": idx,
                    "path": raw_path,
                    "reason": "skipped_after_file_failure",
                })
                failed_indices.add(idx)
            continue
        symbol_query = str(item.get("symbol") or "").strip()
        position = str(item.get("position") or "replace").strip().lower()
        target = str(item.get("target") if item.get("target") is not None else "")
        replacement = str(item.get("replacement") if item.get("replacement") is not None else "")
        replace_all = bool(item.get("replace_all", False))
        create_if_missing = bool(item.get("create_if_missing", False))
        if position != "replace" and not symbol_query:
            _record_edit_failure(
                idx, raw_path, path,
                f"Edit #{idx} ({raw_path}): position '{position}' requires 'symbol'",
            )
            continue
        raw_start = item.get("start_line")
        raw_end = item.get("end_line")
        has_line_range = raw_start is not None or raw_end is not None
        start_line_i: int | None = None
        end_line_i: int | None = None
        if has_line_range:
            if symbol_query or create_if_missing:
                _record_edit_failure(
                    idx, raw_path, path,
                    f"Edit #{idx} ({raw_path}): start_line/end_line cannot be combined with symbol or create_if_missing",
                )
                continue
            if raw_start is None:
                _record_edit_failure(idx, raw_path, path, f"Edit #{idx} ({raw_path}): end_line requires start_line")
                continue
            if isinstance(raw_start, bool) or isinstance(raw_end, bool):
                _record_edit_failure(
                    idx, raw_path, path,
                    f"Edit #{idx} ({raw_path}): start_line/end_line must be integers",
                )
                continue
            try:
                start_line_i = int(raw_start)
                end_line_i = int(raw_end) if raw_end is not None else start_line_i
            except (TypeError, ValueError):
                _record_edit_failure(
                    idx, raw_path, path,
                    f"Edit #{idx} ({raw_path}): start_line/end_line must be integers",
                )
                continue
        if not raw_path or path is None:
            _record_edit_failure(idx, raw_path, None, f"Edit #{idx}: missing path")
            continue
        if not path.is_file() and path not in staged:
            if create_if_missing and not symbol_query and not target:
                originals[path] = b""
                staged[path] = replacement
                created_files.add(path)
                display_names[path] = raw_path
                successful_by_path.setdefault(path, []).append(idx)
                continue
            _record_edit_failure(idx, raw_path, path, f"Edit #{idx} ({raw_path}): file not found")
            continue
        if path not in staged:
            try:
                raw_bytes = path.read_bytes()
                originals[path] = raw_bytes
                staged[path] = raw_bytes.decode("utf-8")
                display_names[path] = raw_path
            except (OSError, UnicodeDecodeError) as exc:
                _record_edit_failure(idx, raw_path, path, f"Edit #{idx} ({raw_path}): {exc}")
                continue
        orig_text_for_span = originals[path].decode("utf-8", errors="replace")
        edit_span: tuple[int, int] | None = None
        if has_line_range and start_line_i is not None and end_line_i is not None:
            updated, range_err = _apply_line_range_edit(
                staged[path],
                start_line_i,
                end_line_i,
                target=target,
                replacement=replacement,
                replace_all=replace_all,
                suffix=path.suffix.lower(),
            )
            if updated is None:
                _record_edit_failure(
                    idx, raw_path, path,
                    f"Edit #{idx} ({raw_path}:{start_line_i}-{end_line_i}): {range_err}",
                )
                continue
            edit_span = (start_line_i, end_line_i)
        elif symbol_query:
            span_box: list[tuple[int, int]] = []
            updated, sym_err = _apply_symbol_edit(
                path,
                staged[path],
                symbol_query,
                target=target,
                replacement=replacement,
                replace_all=replace_all,
                position=position,
                index_cache=index_cache,
                out_span=span_box,
            )
            if updated is None:
                _record_edit_failure(
                    idx, raw_path, path,
                    f"Edit #{idx} ({raw_path}::{symbol_query}): {sym_err}",
                )
                continue
            if span_box:
                edit_span = span_box[0]
        else:
            edit_span = locate_target_line_span(orig_text_for_span, target) or locate_target_line_span(staged[path], target)
            updated, edit_err = _apply_single_edit(
                staged[path], target, replacement, replace_all, suffix=path.suffix.lower(),
            )
            if updated is None:
                _record_edit_failure(
                    idx, raw_path, path,
                    f"Edit #{idx} ({raw_path}): {edit_err or 'target not found'}",
                )
                continue
        if edit_span is not None and path not in created_files:
            gate_err = tracker.check_edit(
                path,
                display_path=raw_path,
                target_start=edit_span[0],
                target_end=edit_span[1],
                is_symbol_edit=bool(symbol_query),
                require_raw_read=require_raw_read,
            )
            if gate_err is not None:
                gate_msg = f"Edit #{idx}: {gate_err}"
                if not dry_run:
                    raw_credit = _raw_credit_snippet(orig_text_for_span, edit_span[0], edit_span[1])
                    if raw_credit is not None:
                        body, lo, hi = raw_credit
                        gate_msg += (
                            f"\nRaw target lines (L{lo}-L{hi}; call fb_read_slices to unlock edit):\n{body}"
                        )
                _record_edit_failure(idx, raw_path, path, gate_msg)
                continue
        prev_lines = staged[path].count("\n")
        new_lines = updated.count("\n")
        if edit_span is not None:
            new_end = max(edit_span[0], edit_span[1] + (new_lines - prev_lines))
            edited_ranges.setdefault(path, []).append((edit_span[0], new_end))
        staged[path] = updated
        successful_by_path.setdefault(path, []).append(idx)

    if errors:
        if not best_effort:
            return {
                "applied": 0,
                "files": [],
                "error": "Atomic validation failed (no files modified):\n" + "\n".join(f"- {e}" for e in errors),
            }
        for fp in list(failed_paths):
            for eidx in successful_by_path.get(fp, []):
                if eidx not in failed_indices:
                    failed_indices.add(eidx)
                    failed_edits.append({
                        "index": eidx,
                        "path": display_names.get(fp, str(fp)),
                        "reason": "rolled back with file: another edit on the same file failed",
                    })
            staged.pop(fp, None)
            originals.pop(fp, None)
            created_files.discard(fp)
            display_names.pop(fp, None)
            edited_ranges.pop(fp, None)
            successful_by_path.pop(fp, None)
        if not staged:
            return {
                "applied": 0,
                "files": [],
                "error": "Edit validation failed (no files modified):\n" + "\n".join(f"- {e}" for e in errors),
                "failed": failed_edits,
            }
        errors = []

    # Preserve the existing tolerance for invalid files, except for misplaced BOMs.
    if check_syntax:
        syntax_errors: list[str] = []
        for path, new_text in staged.items():
            if path not in created_files and new_text.encode("utf-8") == originals[path]:
                continue
            syn_err = _check_edited_syntax(path, new_text)
            if syn_err is not None:
                orig_text = originals[path].decode("utf-8", errors="replace")
                if (
                    path in created_files or bom_error(path, new_text) is not None
                    or _check_edited_syntax(path, orig_text) is None
                ):
                    syntax_errors.append(f"{display_names[path]}:\n{syn_err}")
        if syntax_errors:
            return {
                "applied": 0,
                "files": [],
                "error": "Syntax validation failed (no files modified):\n" + "\n\n".join(syntax_errors),
            }

        if check_imports:
            import_errors: list[str] = []
            for path, new_text in staged.items():
                if path not in created_files and new_text.encode("utf-8") == originals[path]:
                    continue
                orig_text = "" if path in created_files else originals[path].decode("utf-8", errors="replace")
                import_errors.extend(
                    check_python_local_imports(
                        path,
                        new_text,
                        orig_text,
                        root=root,
                        display_name=display_names[path],
                        staged=staged,
                    )
                )
            if import_errors:
                return {
                    "applied": 0,
                    "files": [],
                    "error": "Import validation failed (no files modified):\n"
                    + "\n".join(f"- {e}" for e in import_errors),
                }

        if check_members:
            member_errors: list[str] = []
            for path, new_text in staged.items():
                if path not in created_files and new_text.encode("utf-8") == originals[path]:
                    continue
                orig_text = "" if path in created_files else originals[path].decode("utf-8", errors="replace")
                member_errors.extend(
                    check_python_members_and_kwargs(
                        path,
                        new_text,
                        orig_text,
                        root=root,
                        display_name=display_names[path],
                        staged=staged,
                    )
                )
            if member_errors:
                return {
                    "applied": 0,
                    "files": [],
                    "error": "Member/kwarg validation failed (no files modified):\n"
                    + "\n".join(f"- {e}" for e in member_errors),
                }

        if check_scope:
            scope_errors: list[str] = []
            for path, new_text in staged.items():
                if path not in created_files and new_text.encode("utf-8") == originals[path]:
                    continue
                orig_text = "" if path in created_files else originals[path].decode("utf-8", errors="replace")
                scope_errors.extend(
                    check_python_scope_and_control_flow(
                        path,
                        new_text,
                        orig_text,
                        display_name=display_names[path],
                    )
                )
            if scope_errors:
                return {
                    "applied": 0,
                    "files": [],
                    "error": "Scope/control-flow validation failed (no files modified):\n"
                    + "\n".join(f"- {e}" for e in scope_errors),
                }

    from .serena_tools import atomic_replace_bytes

    def restore_paths(paths: list[Path]) -> list[str]:
        failures = []
        for prev_path in reversed(paths):
            try:
                if prev_path in created_files:
                    prev_path.unlink(missing_ok=True)
                else:
                    atomic_replace_bytes(prev_path, originals[prev_path])
            except OSError as exc:
                failures.append(f"{prev_path}: {exc}")
        return failures

    written: list[str] = []
    written_paths: list[Path] = []
    if not dry_run:
        try:
            for path, new_text in staged.items():
                new_bytes = new_text.encode("utf-8")
                if path not in created_files and new_bytes == originals[path]:
                    written.append(display_names[path])
                    continue
                if path in created_files:
                    path.parent.mkdir(parents=True, exist_ok=True)
                with _path_lock(path), file_flock(_edit_lock_path(path)):
                    if path in created_files:
                        if path.exists():
                            raise OSError(f"concurrent creation detected for {path}; aborting")
                    else:
                        try:
                            cur_bytes = path.read_bytes()
                        except OSError as exc:
                            raise OSError(f"concurrent read failed for {path}: {exc}")
                        if cur_bytes != originals[path]:
                            raise OSError(f"concurrent modification detected for {path}; aborting")
                    atomic_replace_bytes(path, new_bytes)
                written_paths.append(path)
                written.append(display_names[path])
        except OSError as exc:
            failures = restore_paths(written_paths)
            detail = "; ".join(failures) if failures else "complete"
            return {
                "applied": 0,
                "files": [],
                "error": f"Write failed: {exc}; rollback: {detail}",
            }
    else:
        written = [display_names[p] for p in staged]

    verify_res: dict[str, Any] | None = None
    rolled_back = False
    verify_diag_text = ""
    verify_diag_telemetry: dict[str, Any] = {}
    verify_base_dir: Path | None = None
    if verify and verify.strip() and not dry_run:
        base_dir = root.resolve() if root is not None else Path.cwd().resolve()
        verify_base_dir = base_dir
        cwd = str(base_dir)
        eff_timeout = max(1, int(verify_timeout or 30))
        t0 = time.perf_counter()
        try:
            v_code, v_out, v_err, v_timed_out, _ = run_bounded_subprocess(
                verify,
                shell=True,
                timeout_s=float(eff_timeout),
                cwd=cwd,
                max_capture_bytes=131_072,
            )
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            if v_timed_out:
                verify_res = {
                    "exit_code": -1,
                    "passed": False,
                    "output": f"Verify command timed out after {eff_timeout}s",
                }
            else:
                from .thrash_guard import output_digest
                raw = (v_out or "") + ("\n" + v_err if v_err else "")
                combined = raw.strip()
                try:
                    from .dev_tools import format_diagnose_output

                    diag_text, passed = format_diagnose_output(
                        verify,
                        int(v_code),
                        combined,
                        elapsed_ms=elapsed_ms,
                        base_dir=base_dir,
                        context_lines=context_lines,
                        max_bytes=9600,
                        store=store,
                        session_id=session_id,
                        header_prefix="fb_apply_edits verify",
                        index_dir=index_dir,
                        telemetry=verify_diag_telemetry,
                    )
                    verify_diag_text = diag_text
                    verify_res = {
                        "exit_code": int(v_code) if (passed or int(v_code) != 0) else 1,
                        "passed": passed,
                        "output": diag_text,
                        "raw_bytes": len(combined.encode("utf-8", errors="replace")),
                    }
                except Exception:
                    verify_res = {
                        "exit_code": int(v_code),
                        "passed": int(v_code) == 0,
                        "output": cap_utf8_bytes(combined, max_bytes=3500),
                        "raw_bytes": len(combined.encode("utf-8", errors="replace")),
                    }
                verify_res["raw_output_hash"] = output_digest(raw)
        except OSError as exc:
            verify_res = {"exit_code": -1, "passed": False, "output": f"Verify command failed to launch: {exc}"}

        if rollback_on_verify_fail and verify_res and not verify_res.get("passed", False):
            failures = restore_paths(written_paths)
            if failures:
                return {"applied": 0, "files": [], "verify": verify_res,
                        "error": "Verify failed and rollback was incomplete: " + "; ".join(failures)}
            rolled_back = True
            # Re-sync ReadTracker mtime signatures for identically restored files so agents are not
            # forced to burn an extra turn re-reading lines they already read prior to rollback.
            for path in written_paths:
                if path not in created_files and path in originals:
                    old_lines = originals[path].decode("utf-8", errors="replace").count("\n") + 1
                    tracker.record_edited_ranges(
                        path,
                        edited_ranges.get(path, []),
                        line_delta=0,
                        created=False,
                        total_lines=old_lines,
                    )

    if not dry_run and not rolled_back:
        for path in written_paths:
            new_line_count = staged[path].count("\n") + 1
            old_line_count = originals[path].decode("utf-8", errors="replace").count("\n") + 1 if path not in created_files else 0
            tracker.record_edited_ranges(
                path,
                edited_ranges.get(path, []),
                line_delta=(new_line_count - old_line_count) if path not in created_files else 0,
                created=(path in created_files),
                total_lines=new_line_count,
            )

    if verify_diag_text and verify_base_dir is not None:
        if verify_diag_telemetry.get("verified_slices"):
            tracker.record_verified_slices(
                verify_diag_telemetry["verified_slices"],
                rendered=verify_diag_text,
                base_root=verify_base_dir,
            )
        tracker.record_search_output(verify_diag_text, base_root=verify_base_dir)

    caller_warnings: list[str] = []
    if not rolled_back:
        try:
            from .ponytail_tools import (
                detect_breaking_signature_changes,
                detect_risky_edit_needs_test,
            )

            caller_warnings = detect_breaking_signature_changes(
                staged,
                originals,
                created_files,
                root=root,
                display_names=display_names,
            )
            caller_warnings.extend(
                detect_risky_edit_needs_test(
                    staged,
                    originals,
                    created_files,
                    verify_ran=bool(verify_res),
                    display_names=display_names,
                )
            )
            # Nudge when verify ran specific test files but omitted the matching test_<module>.py
            if verify and verify.strip() and "test_" in verify:
                base_dir_chk = root.resolve() if root is not None else Path.cwd().resolve()
                v_low = verify.replace("\\", "/").lower()
                missing_tests: list[str] = []
                for p in staged:
                    if p.suffix.lower() != ".py":
                        continue
                    disp_p = display_names.get(p, str(p)).replace("\\", "/")
                    if "/tests/" in f"/{disp_p.lower()}" or p.name.startswith("test_") or p.name == "__init__.py":
                        continue
                    cand_test = base_dir_chk / "tests" / f"test_{p.stem}.py"
                    if cand_test.is_file() and f"test_{p.stem}.py".lower() not in v_low:
                        missing_tests.append(f"tests/test_{p.stem}.py")
                if missing_tests:
                    shown_mt = ", ".join(list(dict.fromkeys(missing_tests))[:4])
                    caller_warnings.append(
                        f"[test-coverage-nudge] Verify omitted matching module test(s): {shown_mt} — run them before finishing."
                    )
        except Exception:
            caller_warnings = []

    res_dict: dict[str, Any] = {
        "applied": (len(edits) - len(failed_indices)) if (best_effort and failed_edits) else len(edits),
        "files": written,
        "dry_run": dry_run,
        "verify": verify_res,
    }
    if failed_edits:
        res_dict["failed"] = failed_edits
        res_dict["partial"] = True
    if caller_warnings:
        res_dict["caller_warnings"] = caller_warnings
    if rolled_back:
        res_dict["rolled_back"] = True
    return res_dict


def _preflight_symbol_span(path: Path, content: str, symbol_query: str) -> tuple[tuple[int, int] | None, str | None]:
    """Resolve a symbol's (start_line, end_line) on an in-memory content snapshot."""
    raw = content.encode("utf-8")
    content_hash = hashlib.sha256(raw).hexdigest()
    base_tmp = Path(tempfile.mkdtemp(prefix="fb-pf-"))
    try:
        slot = base_tmp / content_hash[:12]
        slot.mkdir(parents=True, exist_ok=True)
        tmp_path = slot / (path.name or f"target{path.suffix or '.txt'}")
        tmp_path.write_bytes(raw)
        index = get_or_build_index(tmp_path, index_dir=slot / "idx")
        sym, err_msg = resolve_symbol(index, symbol_query, filename=path.name)
        if sym is None:
            return None, err_msg or f"symbol '{symbol_query}' not found"
        return (int(sym.start_line), int(sym.end_line)), None
    finally:
        shutil.rmtree(base_tmp, ignore_errors=True)


def preflight_edits(
    edits: list[dict[str, Any]],
    *,
    root: Path | None = None,
    require_raw_read: bool = True,
    read_tracker: ReadTracker | None = None,
) -> dict[str, Any]:
    """Validate edit descriptors (path/symbol/target/line-range/read-gate) WITHOUT replacement payload.

    Lets the agent catch ambiguous targets, missing symbols, out-of-range lines, and
    Read-before-edit gate misses using tiny arguments before generating large edits.
    """
    tracker = read_tracker if read_tracker is not None else default_read_tracker
    entries: list[dict[str, Any]] = []
    ok_count = 0

    for idx, item in enumerate(edits or [], start=1):
        entry: dict[str, Any] = {"index": idx, "path": "", "ok": False, "status": "invalid"}
        if not isinstance(item, dict):
            entry["reason"] = "expected object"
            entries.append(entry)
            continue
        raw_path = str(item.get("path") or "").strip()
        entry["path"] = raw_path
        if not raw_path:
            entry["reason"] = "missing path"
            entries.append(entry)
            continue
        path = _resolve_path(raw_path, root)
        symbol_query = str(item.get("symbol") or "").strip()
        position = str(item.get("position") or "replace").strip().lower()
        target = str(item.get("target") if item.get("target") is not None else "")
        replace_all = bool(item.get("replace_all", False))
        create_if_missing = bool(item.get("create_if_missing", False))

        if position != "replace" and not symbol_query:
            entry["reason"] = f"position '{position}' requires 'symbol'"
            entries.append(entry)
            continue
        if position in {"before", "after", "delete"} and target:
            entry["reason"] = f"position '{position}' cannot be combined with 'target'"
            entries.append(entry)
            continue
        raw_start = item.get("start_line")
        raw_end = item.get("end_line")
        has_line_range = raw_start is not None or raw_end is not None
        start_line_i: int | None = None
        end_line_i: int | None = None
        if has_line_range:
            if symbol_query or create_if_missing:
                entry["reason"] = "start_line/end_line cannot be combined with symbol or create_if_missing"
                entries.append(entry)
                continue
            if raw_start is None or isinstance(raw_start, bool) or isinstance(raw_end, bool):
                entry["reason"] = "start_line/end_line must be integers (start_line required)"
                entries.append(entry)
                continue
            try:
                start_line_i = int(raw_start)
                end_line_i = int(raw_end) if raw_end is not None else start_line_i
            except (TypeError, ValueError):
                entry["reason"] = "start_line/end_line must be integers"
                entries.append(entry)
                continue

        if not path.is_file():
            if create_if_missing and not symbol_query and not target:
                entry["ok"] = True
                entry["status"] = "ready"
                entry["reason"] = "will create new file"
                ok_count += 1
            else:
                entry["status"] = "file_not_found"
                entry["reason"] = "file not found (set create_if_missing=true to create)"
            entries.append(entry)
            continue  # keep entry

        try:
            content = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            entry["status"] = "file_error"
            entry["reason"] = str(exc)
            entries.append(entry)
            continue

        edit_span: tuple[int, int] | None = None
        error_text = ""
        if has_line_range and start_line_i is not None and end_line_i is not None:
            updated, range_err = _apply_line_range_edit(
                content,
                start_line_i,
                end_line_i,
                target=target,
                replacement="",
                replace_all=replace_all,
                suffix=path.suffix.lower(),
            )
            if updated is None:
                error_text = range_err or "invalid line range"
            else:
                edit_span = (start_line_i, end_line_i)
        elif symbol_query:
            span, span_err = _preflight_symbol_span(path, content, symbol_query)
            if span is None:
                error_text = span_err or f"symbol '{symbol_query}' not found"
            else:
                edit_span = span
                if target:
                    lines = content.splitlines(keepends=True)
                    span_text = "".join(lines[max(0, span[0] - 1) : span[1]])
                    updated_span, target_err = _apply_single_edit(
                        span_text, target, "", replace_all, suffix=path.suffix.lower(),
                    )
                    if updated_span is None:
                        error_text = f"{target_err or 'target not found'} inside symbol {symbol_query}"
        else:
            if not target:
                error_text = "target cannot be empty (provide target, symbol, start_line, or create_if_missing)"
            else:
                updated, edit_err = _apply_single_edit(
                    content, target, "", replace_all, suffix=path.suffix.lower(),
                )
                if updated is None:
                    error_text = edit_err or "target not found"
                else:
                    edit_span = locate_target_line_span(content, target)

        if error_text:
            low = error_text.lower()
            if "matched" in low and "times" in low:
                entry["status"] = "ambiguous"
            elif "not found" in low or "no symbol" in low:
                entry["status"] = "not_found"
            elif "out of bounds" in low or "invalid line range" in low:
                entry["status"] = "range_invalid"
            else:
                entry["status"] = "invalid"
            entry["reason"] = error_text
            entries.append(entry)
            continue

        if edit_span is not None:
            entry["span"] = [int(edit_span[0]), int(edit_span[1])]
            gate_err = tracker.check_edit(
                path,
                display_path=raw_path,
                target_start=edit_span[0],
                target_end=edit_span[1],
                is_symbol_edit=bool(symbol_query),
                require_raw_read=require_raw_read,
            )
            if gate_err is not None:
                entry["status"] = "needs_read"
                entry["reason"] = gate_err
                entries.append(entry)
                continue

        entry["ok"] = True
        entry["status"] = "ready"
        ok_count += 1
        entries.append(entry)

    total = len(entries)
    return {
        "ok": total > 0 and ok_count == total,
        "summary": f"{ok_count}/{total} edit(s) ready",
        "edits": entries,
    }


_IGNORE_FILENAMES = (".gitignore", ".cbmignore", ".fbignore")

VENDORED_DIR_NAMES_LOWER = frozenset({
    "vendor",
    "vendored",
    "third_party",
    "third-party",
    "thirdparty",
    "3rdparty",
    "3rd-party",
    "3rd_party",
    "external",
    "extern",
    "deps",
    "submodules",
    "contrib",
    "bower_components",
    # Common embedded / C / C++ vendored libraries
    "mbedtls",
    "openssl",
    "wolfssl",
    "boringssl",
    "zlib",
    "libcurl",
    "curl",
    "pcre",
    "pcre2",
    "sqlite",
    "sqlite3",
    "googletest",
    "catch2",
    "boost",
    "eigen",
    "protobuf",
    "grpc",
    "fftw",
    "libsodium",
    "cjson",
    "nlohmann",
    "libmseed",
    "mxml",
    "expat",
    "libpng",
    "libjpeg",
    "freetype",
    "harfbuzz",
    "lua",
    "lz4",
    "zstd",
    "brotli",
    "bzip2",
    "xz",
    "libuv",
    "libevent",
    "nghttp2",
    "fmt",
    "spdlog",
    "abseil",
    "re2",
    "snappy",
    "yaml-cpp",
    "rapidjson",
    "xxhash",
    "miniz",
    "tinyxml",
    "tinyxml2",
    "stb",
    "imgui",
    "glfw",
    "sdl",
    "sdl2",
    "lwip",
    "freertos",
    "cmsis",
})

BACKUP_ARCHIVE_DIR_NAMES_LOWER = frozenset({
    ".backup",
    "backup",
    "backups",
    "_backup",
    "old_backups",
    "archive",
    "archives",
    "_archive",
    "legacy",
    "old",
    "bak",
    "publish",
    "published",
    "staging",
    "snapshots",
    "deprecated",
    "obsolete",
})

_VENDORED_RELEASE_DIR_RE = re.compile(
    r"^[A-Za-z][A-Za-z0-9_.-]*-v?\d+\.\d+(?:\.\d+)*(?:-[A-Za-z0-9._-]+)?$"
)
_BACKUP_ARCHIVE_TOKEN_RE = re.compile(
    r"(?:^|[\s_.-])(backup|backups|bak|archive|archives|old|copy|copied|deprecated|obsolete|publish|published)(?:$|[\s_.-])",
    re.IGNORECASE,
)
_VENDORED_ASSET_SUFFIXES = (
    ".min.js",
    ".min.mjs",
    ".min.cjs",
    ".min.css",
    ".bundle.js",
    ".bundle.min.js",
    ".bundle.css",
    ".chunk.js",
    ".vendor.js",
    ".umd.js",
    ".umd.min.js",
    ".umd.mjs",
    ".esm.js",
    ".esm.min.js",
    ".esm.mjs",
    ".cjs.js",
    ".iife.js",
    ".prod.js",
    ".dev.js",
)
_VENDORED_ASSET_VER_RE = re.compile(
    r"^[a-z0-9_.-]+[-.]v?\d+\.\d+(?:\.\d+)*(?:[.-][a-z0-9]+)*\.(?:js|mjs|cjs|css)$"
)
_VENDORED_WEB_LIB_BASENAMES_LOWER = frozenset({
    "bootstrap.js",
    "jquery.js",
    "popper.js",
    "moment.js",
    "lodash.js",
    "datatables.js",
    "feather.js",
    "fontawesome.js",
    "sweetalert2.js",
    "select2.js",
    "leaflet.js",
    "echarts.js",
    "highcharts.js",
    "plotly.js",
    "axios.js",
    "chart.js",
})


def is_vendored_asset_file(filename: str, *, rel_dir_low: str = "") -> bool:
    """Return True if a file is a vendored/minified/bundled frontend asset."""
    fl = filename.lower()
    if any(fl.endswith(sfx) for sfx in _VENDORED_ASSET_SUFFIXES):
        return True
    in_web_assets = (
        rel_dir_low == "wwwroot"
        or rel_dir_low.endswith("/wwwroot")
        or "/wwwroot/" in f"/{rel_dir_low}/"
        or rel_dir_low.endswith("/assets/js")
        or rel_dir_low == "assets/js"
        or rel_dir_low.endswith("/static/js")
        or rel_dir_low == "static/js"
    )
    if in_web_assets:
        if fl in _VENDORED_WEB_LIB_BASENAMES_LOWER or _VENDORED_ASSET_VER_RE.match(fl):
            return True
    return False


def is_upstream_vendored_subtree(dir_path: Path) -> bool:
    """Detect embedded upstream third-party packages (e.g. autotools/COPYING/AUTHORS trees)."""
    try:
        names = {p.name.lower() for p in dir_path.iterdir() if p.is_file()}
    except OSError:
        return False
    has_license = any(n in names for n in ("copying", "copying.txt", "licence", "license", "license.txt"))
    has_autotools = any(n in names for n in ("configure.ac", "configure.in", "makefile.am"))
    if has_license and has_autotools:
        return True
    if has_license and "authors" in names and any(
        n in names for n in ("changelog", "cmakelists.txt", "meson.build", "configure")
    ):
        return True
    return False


def is_vendored_or_backup_dir(
    dirname: str,
    *,
    dir_path: Path | None = None,
    include_vendored: bool = False,
) -> bool:
    """Return True if a directory represents vendored third-party code or a backup/archive copy."""
    dl = dirname.lower()
    if (
        dl in BACKUP_ARCHIVE_DIR_NAMES_LOWER
        or "backup" in dl
        or "archive" in dl
        or _BACKUP_ARCHIVE_TOKEN_RE.search(dl)
    ):
        return True
    if not include_vendored:
        if dl in VENDORED_DIR_NAMES_LOWER or _VENDORED_RELEASE_DIR_RE.match(dirname):
            return True
        if dir_path is not None and is_upstream_vendored_subtree(dir_path):
            return True
    return False


def _find_ignore_root(search_root: Path, base_root: Path | None = None) -> Path:
    """Locate the repo/workspace root for ignore files (`.git` ancestor or `base_root`)."""
    start = search_root.parent if search_root.is_file() else search_root
    cur = start
    while True:
        if (cur / ".git").exists():
            return cur
        if cur.parent == cur:
            break
        cur = cur.parent
    if base_root is not None:
        try:
            start.relative_to(base_root)
            return base_root
        except ValueError:
            pass
    return start


def _ancestor_chain(ignore_root: Path, target_dir: Path) -> list[Path]:
    """Return directories from ``ignore_root`` down to ``target_dir`` (inclusive)."""
    try:
        rel_parts = target_dir.relative_to(ignore_root).parts
    except ValueError:
        return [target_dir]
    chain = [ignore_root]
    cur = ignore_root
    for part in rel_parts:
        cur = cur / part
        chain.append(cur)
    return chain


def _collect_cbmignore_files(search_root: Path, ignore_root: Path) -> list[Path]:
    target_dir = search_root.parent if search_root.is_file() else search_root
    out: list[Path] = []
    for d in _ancestor_chain(ignore_root, target_dir):
        cand = d / ".cbmignore"
        if cand.is_file():
            out.append(cand)
    return out


def _gitignore_glob_to_regex(pat: str) -> str:
    """Convert a single gitignore glob pattern (no leading/trailing slash) to a regex fragment."""
    i = 0
    n = len(pat)
    out: list[str] = []
    while i < n:
        ch = pat[i]
        if ch == "\\":
            if i + 1 < n:
                out.append(re.escape(pat[i + 1]))
                i += 2
            else:
                out.append(re.escape(ch))
                i += 1
        elif ch == "*":
            if i + 1 < n and pat[i + 1] == "*":
                if i + 2 < n and pat[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pat[j] in ("!", "^"):
                j += 1
            if j < n and pat[j] == "]":
                j += 1
            while j < n and pat[j] != "]":
                j += 1
            if j < n:
                body = pat[i + 1 : j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append(f"[{body}]")
                i = j + 1
            else:
                out.append(r"\[")
                i += 1
        else:
            out.append(re.escape(ch))
            i += 1
    return "".join(out)


class _IgnoreMatcher:
    """Lightweight `.gitignore` / `.cbmignore` matcher for pure-Python search fallbacks."""

    def __init__(self, ignore_root: Path) -> None:
        self.ignore_root = ignore_root
        self._rules: list[tuple[Path, bool, bool, re.Pattern[str]]] = []
        self._loaded_dirs: set[Path] = set()
        self._rx_flags = re.IGNORECASE if os.name == "nt" else 0

    def load_dir(self, directory: Path) -> None:
        if directory in self._loaded_dirs:
            return
        self._loaded_dirs.add(directory)
        for fname in _IGNORE_FILENAMES:
            fpath = directory / fname
            if not fpath.is_file():
                continue
            try:
                raw_lines = fpath.read_text(encoding="utf-8", errors="ignore").splitlines()
            except OSError:
                continue
            for raw in raw_lines:
                line = raw.rstrip("\r\n")
                # Strip unescaped trailing spaces
                while line.endswith(" ") and not line.endswith("\\ "):
                    line = line[:-1]
                if not line or line.startswith("#"):
                    continue
                negated = False
                if line.startswith("!"):
                    negated = True
                    line = line[1:]
                elif line.startswith("\\#") or line.startswith("\\!"):
                    line = line[1:]
                if not line:
                    continue
                line = line.replace("\\", "/")
                dir_only = line.endswith("/")
                if dir_only:
                    line = line[:-1]
                if not line:
                    continue
                anchored = line.startswith("/")
                if anchored:
                    line = line[1:]
                elif "/" in line:
                    anchored = True
                if not line:
                    continue
                rx_body = _gitignore_glob_to_regex(line)
                full_rx = f"^{rx_body}$" if anchored else f"(?:^|/){rx_body}$"
                try:
                    compiled = re.compile(full_rx, self._rx_flags)
                except re.error:
                    continue
                self._rules.append((directory, negated, dir_only, compiled))

    def load_ancestors(self, target_dir: Path) -> None:
        for d in _ancestor_chain(self.ignore_root, target_dir):
            self.load_dir(d)

    def is_ignored(self, path: Path, *, is_dir: bool) -> bool:
        if not self._rules:
            return False
        ignored = False
        for base_dir, negated, dir_only, compiled in self._rules:
            if dir_only and not is_dir:
                continue
            try:
                rel = path.relative_to(base_dir).as_posix()
            except ValueError:
                continue
            if compiled.search(rel):
                ignored = not negated
        return ignored

    def is_path_ignored(self, path: Path, *, is_dir: bool, stop_at: Path | None = None) -> bool:
        """Check whether ``path`` or any of its parent directories (down from ``stop_at``) is ignored."""
        if not self._rules:
            return False
        root = stop_at or self.ignore_root
        try:
            rel_parts = path.relative_to(root).parts
        except ValueError:
            return self.is_ignored(path, is_dir=is_dir)
        cur = root
        for part in rel_parts[:-1]:
            cur = cur / part
            if self.is_ignored(cur, is_dir=True):
                return True
        return self.is_ignored(path, is_dir=is_dir)


def _search_with_rg(
    rg_bin: str,
    pattern: str,
    search_root: Path,
    *,
    is_regex: bool,
    limit: int,
    context_lines: int = 0,
    timeout_s: float = 10.0,
    base_root: Path | None = None,
) -> list[str] | None:
    ignore_root = _find_ignore_root(search_root, base_root=base_root)
    cbm_files = _collect_cbmignore_files(search_root, ignore_root)
    ctx = max(0, min(12, int(context_lines or 0)))
    cmd = [
        rg_bin,
        "--no-heading",
        "--line-number",
        "-H",
        "--color",
        "never",
        "--no-require-git",
        "--max-count",
        str(max(1, limit) + 1),
        "--max-columns",
        "500",
        "--max-columns-preview",
    ]
    if ctx > 0:
        cmd.extend(["-C", str(ctx)])
    for cbm_file in cbm_files:
        cmd.extend(["--ignore-file", str(cbm_file)])
    if not is_regex:
        cmd.append("--fixed-strings")
    cmd.extend(["--", pattern, str(search_root)])
    eff_timeout = max(0.5, float(timeout_s))
    try:
        rc, stdout, stderr, timed_out, _ = run_bounded_subprocess(
            cmd,
            shell=False,
            cwd=str(ignore_root),
            timeout_s=eff_timeout,
            max_capture_bytes=256_000,
        )
    except OSError:
        return None
    if timed_out:
        return [f"[search timed out after {eff_timeout:.1f}s]"]
    if rc == 2 and not (stdout or "").strip() and stderr:
        err_lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
        err_line = next((ln for ln in err_lines if ln.startswith("error:")), err_lines[0])[:180]
        err_kind = "invalid regex" if is_regex else "search error"
        return [f"[{err_kind}: {err_line}]"]
    display_root = search_root.parent if search_root.is_file() else search_root
    if base_root is not None:
        try:
            search_root.resolve().relative_to(base_root.resolve())
            display_root = base_root.resolve()
        except ValueError:
            pass
    sep_prefix = str(display_root) + os.sep
    slash_prefix = str(display_root) + "/"
    line_cap = limit * (2 * ctx + 2) if ctx > 0 else limit
    hits: list[str] = []
    match_count = 0
    trailing_ctx = 0
    truncated = False
    for line in (stdout or "").splitlines():
        try:
            rel_part = line
            if rel_part.startswith(sep_prefix):
                rel_part = rel_part[len(sep_prefix):]
            elif rel_part.startswith(slash_prefix):
                rel_part = rel_part[len(slash_prefix):]
            if "\\" in rel_part:
                m_win = re.match(r"^([^:]+?)([:-]\d+[:-].*)$", rel_part)
                if m_win:
                    rel_part = m_win.group(1).replace("\\", "/") + m_win.group(2)
            clipped = _clip_search_line(rel_part, 320)
        except Exception:
            clipped = _clip_search_line(line, 320)
        if ctx > 0:
            is_match = clipped != "--" and bool(_RG_MATCH_LINE_RE.match(clipped))
            if match_count >= limit:
                if is_match:
                    truncated = True
                    break
                if clipped == "--" or trailing_ctx >= ctx:
                    continue
                trailing_ctx += 1
                hits.append(clipped)
                continue
            hits.append(clipped)
            if is_match:
                match_count += 1
                trailing_ctx = 0
        else:
            if match_count >= limit:
                truncated = True
                break
            hits.append(clipped)
            match_count += 1
        if len(hits) >= line_cap and match_count >= limit:
            truncated = True
            break
    if truncated:
        hits.append(f"[TRUNCATED: more than {limit} hits]")
    return hits


_RG_MATCH_LINE_RE = re.compile(r"^.+?:\d+:")


def _clip_search_line(text: str, max_chars: int = 320) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max(1, max_chars - 1)].rstrip() + "…"


def _count_search_matches(hits: list[str], ctx: int) -> int:
    if ctx <= 0:
        return sum(1 for h in hits if not h.startswith("["))
    return sum(
        1
        for h in hits
        if h != "--" and not h.startswith("[") and bool(_RG_MATCH_LINE_RE.match(h))
    )


def _search_python_fallback(
    pattern: str,
    search_root: Path,
    *,
    is_regex: bool,
    limit: int,
    context_lines: int = 0,
    max_file_bytes: int = 512_000,
    timeout_s: float = 5.0,
    base_root: Path | None = None,
) -> list[str]:
    try:
        rx = re.compile(pattern if is_regex else re.escape(pattern))
    except re.error as exc:
        return [f"[invalid regex: {exc}]"]
    ctx = max(0, min(12, int(context_lines or 0)))
    deadline = time.monotonic() + max(0.2, float(timeout_s))
    hits: list[str] = []
    match_count = 0
    skipped_large = 0
    timed_out = False
    display_root = search_root.parent if search_root.is_file() else search_root
    if base_root is not None:
        try:
            search_root.resolve().relative_to(base_root.resolve())
            display_root = base_root.resolve()
        except ValueError:
            pass
    if search_root.is_file():
        try:
            rel_single = str(search_root.resolve().relative_to(display_root)).replace("\\", "/")
        except ValueError:
            rel_single = search_root.name
        files = [(search_root, rel_single)]
    else:
        ignore_root = _find_ignore_root(search_root, base_root=base_root)
        matcher = _IgnoreMatcher(ignore_root)
        matcher.load_ancestors(search_root)
        files = []
        for dirpath, dirnames, filenames in os.walk(search_root):
            if time.monotonic() >= deadline:
                timed_out = True
                break
            cur_dir = Path(dirpath)
            matcher.load_dir(cur_dir)
            dirnames[:] = [
                d
                for d in dirnames
                if d not in _SKIP_DIRS
                and not d.startswith(".")
                and not matcher.is_ignored(cur_dir / d, is_dir=True)
            ]
            for fname in filenames:
                fpath = cur_dir / fname
                if matcher.is_ignored(fpath, is_dir=False):
                    continue
                try:
                    rel_f = str(fpath.resolve().relative_to(display_root)).replace("\\", "/")
                except ValueError:
                    rel_f = str(fpath.relative_to(search_root)).replace("\\", "/")
                files.append((fpath, rel_f))
    for fpath, rel in files:
        if time.monotonic() >= deadline:
            timed_out = True
            break
        if fpath.suffix.lower() in _BINARY_EXTS:
            continue
        try:
            if fpath.stat().st_size > max_file_bytes:
                skipped_large += 1
                continue
            with fpath.open("rb") as fh:
                head = fh.read(1024)
            if b"\x00" in head:
                continue
            if ctx > 0:
                all_lines = fpath.read_text(encoding="utf-8", errors="ignore").splitlines()
                total_ln = len(all_lines)
                for idx0, raw_line in enumerate(all_lines):
                    if (idx0 & 255) == 0 and time.monotonic() >= deadline:
                        timed_out = True
                        break
                    scan_line = raw_line[:4096] if len(raw_line) > 4096 else raw_line
                    if rx.search(scan_line):
                        if match_count >= limit:
                            hits.append(f"[TRUNCATED: more than {limit} hits]")
                            return hits
                        if match_count > 0:
                            hits.append("--")
                        s = max(0, idx0 - ctx)
                        e = min(total_ln - 1, idx0 + ctx)
                        for j in range(s, e + 1):
                            sep = ":" if j == idx0 else "-"
                            hits.append(_clip_search_line(f"{rel}{sep}{j + 1}{sep}{all_lines[j]}", 320))
                        match_count += 1
            else:
                with fpath.open("r", encoding="utf-8", errors="ignore") as fh:
                    for lineno, line in enumerate(fh, start=1):
                        if (lineno & 255) == 0 and time.monotonic() >= deadline:
                            timed_out = True
                            break
                        scan_line = line[:4096] if len(line) > 4096 else line
                        if rx.search(scan_line):
                            if match_count >= limit:
                                hits.append(f"[TRUNCATED: more than {limit} hits]")
                                return hits
                            hits.append(_clip_search_line(f"{rel}:{lineno}: {scan_line.strip()}", 320))
                            match_count += 1
            if timed_out:
                break
        except OSError:
            continue
    if skipped_large:
        hits.append(
            f"[frostbyte: skipped {skipped_large} file(s) > {max_file_bytes // 1024}KB in python fallback]"
        )
    if timed_out:
        hits.append(f"[frostbyte: python search fallback timed out after {timeout_s:.1f}s]")
    return hits


def _trim_search_context(body: list[str], target_ctx: int) -> list[str]:
    """Shrink context lines in rg/python-fallback search output without re-running search."""
    status_lines: list[str] = []
    content_lines: list[str] = []
    for ln in body:
        if ln.startswith("["):
            status_lines.append(ln)
        else:
            content_lines.append(ln)

    if target_ctx <= 0:
        matches = [ln for ln in content_lines if ln != "--" and bool(_RG_MATCH_LINE_RE.match(ln))]
        return matches + status_lines

    groups: list[list[str]] = []
    cur: list[str] = []
    for ln in content_lines:
        if ln == "--":
            if cur:
                groups.append(cur)
                cur = []
        else:
            cur.append(ln)
    if cur:
        groups.append(cur)

    out_groups: list[list[str]] = []
    for grp in groups:
        match_idxs = [i for i, ln in enumerate(grp) if bool(_RG_MATCH_LINE_RE.match(ln))]
        if not match_idxs:
            continue
        keep_idxs = sorted(
            {
                i
                for i in range(len(grp))
                if any(abs(i - m) <= target_ctx for m in match_idxs)
            }
        )
        if not keep_idxs:
            continue
        sub: list[str] = []
        prev_i: int | None = None
        for i in keep_idxs:
            if prev_i is not None and i - prev_i > 1:
                sub.append("--")
            sub.append(grp[i])
            prev_i = i
        out_groups.append(sub)

    result: list[str] = []
    for g_idx, grp in enumerate(out_groups):
        if g_idx > 0:
            result.append("--")
        result.extend(grp)
    result.extend(status_lines)
    return result


def batch_search(
    queries: list[dict[str, Any] | str],
    *,
    root: Path | None = None,
    max_results_per_query: int = 20,
    context_lines: int = 0,
    strict_context: bool = False,
    max_bytes: int | None = None,
    total_timeout_s: float = 25.0,
    telemetry: dict[str, int] | None = None,
    read_tracker: ReadTracker | None = None,
) -> str:
    """Run up to 20 code searches in one local call (uses ``rg`` if available)."""
    if not queries:
        return "[frostbyte: no search queries provided]"

    max_results_per_query = max(1, min(100, int(max_results_per_query or 20)))
    ctx = max(0, min(12, int(context_lines or 0)))
    if max_bytes is None:
        max_bytes = _env_max_bytes(7500)
    max_bytes = max(256, int(max_bytes))
    base_root = (root or Path.cwd()).resolve()
    rg_bin = shutil.which("rg")
    deadline = time.monotonic() + max(1.0, float(total_timeout_s))
    # Each entry: (header, body_lines)
    section_specs: list[tuple[str, list[str]]] = []

    for item in queries[:20]:
        rem = deadline - time.monotonic()
        if rem <= 0.1:
            section_specs.append(
                (f"[frostbyte: remaining search queries omitted after {total_timeout_s:.1f}s batch timeout]", [])
            )
            break
        if isinstance(item, str):
            pattern = item
            sub_path = None
            is_regex = True
            regex_explicit = False
        elif isinstance(item, dict):
            pattern = str(item.get("pattern") or item.get("query") or "")
            sub_path = item.get("path")
            regex_explicit = "regex" in item
            is_regex = bool(item.get("regex", True))
        else:
            continue

        if not pattern:
            continue
        target_root = _resolve_path(str(sub_path), base_root) if sub_path else base_root
        if not target_root.exists():
            section_specs.append((f"## `{pattern}`", [f"[path not found: {sub_path}]"]))
            continue

        def _run_one(use_regex: bool) -> list[str]:
            rem_local = max(0.2, deadline - time.monotonic())
            res_rg = (
                _search_with_rg(
                    rg_bin,
                    pattern,
                    target_root,
                    is_regex=use_regex,
                    limit=max_results_per_query,
                    context_lines=ctx,
                    timeout_s=min(10.0, rem_local),
                    base_root=base_root,
                )
                if rg_bin
                else None
            )
            if res_rg is not None:
                return res_rg
            rem_fb = max(0.2, deadline - time.monotonic())
            return _search_python_fallback(
                pattern,
                target_root,
                is_regex=use_regex,
                limit=max_results_per_query,
                context_lines=ctx,
                timeout_s=min(5.0, rem_fb),
                base_root=base_root,
            )

        hits = _run_one(is_regex)
        if (
            is_regex
            and not regex_explicit
            and len(hits) == 1
            and hits[0].startswith("[invalid regex:")
        ):
            hits = _run_one(False)

        if hits:
            hit_truncated = any(h.startswith("[TRUNCATED:") for h in hits)
            clean_hits = [h for h in hits if not h.startswith("[TRUNCATED:")]
            match_count = _count_search_matches(clean_hits, ctx)
            if match_count == 0:
                section_specs.append((f"## `{pattern}` (0 hits)", clean_hits))
            elif hit_truncated or match_count >= max_results_per_query:
                hdr = (
                    f"## `{pattern}` (TRUNCATED: showing {match_count} of {match_count}+ hits, "
                    f"limit={max_results_per_query} — pass max_results_per_query or read file directly before claiming completeness)"
                )
                section_specs.append((hdr, clean_hits))
            else:
                section_specs.append((f"## `{pattern}` ({match_count} hits)", clean_hits))
        else:
            section_specs.append((f"## `{pattern}` (0 hits)", []))

    if not section_specs:
        return "[frostbyte: no valid search queries provided]"

    full_sections = [
        f"{hdr}\n" + "\n".join(body) if body else hdr
        for hdr, body in section_specs
    ]
    joined_full = "\n\n".join(full_sections)
    raw_total_bytes = len(joined_full.encode("utf-8", errors="replace"))
    if raw_total_bytes <= max_bytes:
        tracker = read_tracker if read_tracker is not None else default_read_tracker
        tracker.record_search_output(joined_full, base_root=base_root)
        if telemetry is not None:
            telemetry["raw_bytes"] = raw_total_bytes
            telemetry["out_bytes"] = raw_total_bytes
        return joined_full

    # Fair-share water-filling budget per query so no query is starved to 0 lines.
    n_sec = len(section_specs)
    sep_overhead = 2 * max(0, n_sec - 1)
    avail_total = max(256, max_bytes - sep_overhead)
    raw_sizes = [len(sec.encode("utf-8", errors="replace")) for sec in full_sections]
    alloc: dict[int, int] = {}
    remaining_budget = avail_total
    active = list(range(n_sec))
    while active:
        share = max(128, remaining_budget // len(active))
        settled = [i for i in active if raw_sizes[i] <= share]
        if not settled:
            per = max(128, remaining_budget // len(active))
            for i in active:
                alloc[i] = per
            break
        for i in settled:
            alloc[i] = raw_sizes[i]
            remaining_budget = max(0, remaining_budget - raw_sizes[i])
        active = [i for i in active if i not in alloc]

    rendered: list[str] = []
    carry_slack = 0
    for idx, (hdr, body) in enumerate(section_specs):
        q_budget = alloc.get(idx, 256) + carry_slack
        if raw_sizes[idx] <= q_budget or not body:
            rendered.append(full_sections[idx])
            carry_slack = max(0, q_budget - raw_sizes[idx])
            continue

        # When strict_context=True and context_lines > 0, preserve full ±ctx lines
        # on complete hit groups and drop only trailing hit groups that exceed q_budget.
        if ctx > 0 and strict_context:
            status_lines = [ln for ln in body if ln.startswith("[")]
            content_lines = [ln for ln in body if not ln.startswith("[")]
            groups: list[list[str]] = []
            cur_grp: list[str] = []
            for ln in content_lines:
                if ln == "--":
                    if cur_grp:
                        groups.append(cur_grp)
                        cur_grp = []
                else:
                    cur_grp.append(ln)
            if cur_grp:
                groups.append(cur_grp)

            hdr_bytes = len((hdr + "\n").encode("utf-8", errors="replace"))
            footer_reserve = 96
            used_q = hdr_bytes
            kept_groups: list[list[str]] = []
            for grp in groups:
                sep_b = 3 if kept_groups else 0  # "--\n"
                grp_b = sum(len((ln + "\n").encode("utf-8", errors="replace")) for ln in grp)
                if kept_groups and used_q + sep_b + grp_b > q_budget - footer_reserve:
                    break
                if not kept_groups and used_q + grp_b > q_budget - footer_reserve:
                    # Keep as many lines of the first hit group as fit so we never return empty
                    partial: list[str] = []
                    for ln in grp:
                        ln_b = len((ln + "\n").encode("utf-8", errors="replace"))
                        if partial and used_q + ln_b > q_budget - footer_reserve:
                            break
                        if not partial and used_q + ln_b > q_budget - footer_reserve:
                            avail_chars = max(8, q_budget - hdr_bytes - footer_reserve - 4)
                            partial.append(ln[:avail_chars])
                            used_q += len((partial[-1] + "\n").encode("utf-8", errors="replace"))
                            break
                        partial.append(ln)
                        used_q += ln_b
                    if partial:
                        kept_groups.append(partial)
                    break
                kept_groups.append(grp)
                used_q += sep_b + grp_b

            out_lines: list[str] = []
            for g_idx, grp in enumerate(kept_groups):
                if g_idx > 0:
                    out_lines.append("--")
                out_lines.extend(grp)
            omitted_groups = len(groups) - len(kept_groups)
            if omitted_groups > 0:
                out_lines.append(
                    f"… (+{omitted_groups} hit group(s) omitted to preserve ±{ctx} context lines; narrow path or increase max_bytes)"
                )
            out_lines.extend(status_lines)
            sec_text = f"{hdr}\n" + "\n".join(out_lines)
            rendered.append(sec_text)
            carry_slack = max(0, q_budget - len(sec_text.encode("utf-8", errors="replace")))
            continue

        # When context_lines > 0 overflows per-query budget, adaptively trim context
        # (e.g. 3 -> 2 -> 1 -> 0) before dropping match hits so all hits stay visible.
        trimmed_fit: str | None = None
        trunc_body = body
        trimmed_to_zero = False
        if ctx > 0:
            for cand_ctx in range(ctx - 1, -1, -1):
                cand_body = _trim_search_context(body, cand_ctx)
                if not cand_body:
                    continue
                note = (
                    f"… (context auto-trimmed {ctx}→{cand_ctx} line(s) to fit per-query budget; "
                    f"pass strict_context=true to keep ±{ctx})"
                )
                cand_text = f"{hdr}\n" + "\n".join([*cand_body, note])
                if len(cand_text.encode("utf-8", errors="replace")) <= q_budget:
                    trimmed_fit = cand_text
                    break
            if trimmed_fit is not None:
                rendered.append(trimmed_fit)
                carry_slack = max(0, q_budget - len(trimmed_fit.encode("utf-8", errors="replace")))
                continue
            zero_body = _trim_search_context(body, 0)
            if zero_body:
                trunc_body = zero_body
                trimmed_to_zero = True

        # Progressive degradation ladder (Serena DNA): before dropping tail hits,
        # try compact 1-line hits and then file:line grouped summary so 100% of
        # matching files stay visible in 1 turn.
        def _build_compact_hits_sec() -> str:
            c_lines = compact_search_lines(body, max_snippet_chars=64)
            if not c_lines:
                return ""
            note = "… (auto-degraded to compact single-line hits to keep all matches in budget)"
            return f"{hdr}\n" + "\n".join([*c_lines, note])

        def _build_file_summary_sec() -> str:
            s_lines = summarize_search_by_file(body)
            if not s_lines:
                return ""
            note = "… (auto-degraded to file:line summary to keep all matching files in budget; narrow path for full lines)"
            return f"{hdr}\n" + "\n".join([*s_lines, note])

        degraded_sec, degraded_lbl = degrade_to_budget(
            full_sections[idx],
            q_budget,
            factories=[
                ("compact_hits", _build_compact_hits_sec),
                ("file_summary", _build_file_summary_sec),
            ],
        )
        if degraded_lbl != "full" and len(degraded_sec.encode("utf-8", errors="replace")) <= q_budget:
            rendered.append(degraded_sec)
            carry_slack = max(0, q_budget - len(degraded_sec.encode("utf-8", errors="replace")))
            continue

        hdr_bytes = len((hdr + "\n").encode("utf-8", errors="replace"))
        footer_reserve = 84 if trimmed_to_zero else 56
        used_q = hdr_bytes
        kept: list[str] = []
        for ln in trunc_body:
            ln_b = len((ln + "\n").encode("utf-8", errors="replace"))
            if kept and used_q + ln_b > q_budget - footer_reserve:
                break
            if not kept and used_q + ln_b > q_budget - footer_reserve:
                avail_bytes = max(0, q_budget - hdr_bytes - footer_reserve - 4)
                kept.append(ln.encode("utf-8", errors="replace")[:avail_bytes].decode("utf-8", errors="ignore"))
                used_q += len((kept[-1] + "\n").encode("utf-8", errors="replace"))
                break
            kept.append(ln)
            used_q += ln_b
        while len(kept) > 1 and kept[-1].strip() == "--":
            kept.pop()
        omitted_lines = len(trunc_body) - len(kept)
        if omitted_lines > 0:
            ctx_sfx = f"; context trimmed {ctx}→0" if trimmed_to_zero else ""
            kept.append(f"… (+{omitted_lines} more line(s) omitted in per-query budget{ctx_sfx})")
        elif trimmed_to_zero:
            kept.append(f"… (context auto-trimmed {ctx}→0 line(s) to fit per-query budget)")
        sec_text = f"{hdr}\n" + "\n".join(kept)
        rendered.append(sec_text)
        carry_slack = max(0, q_budget - len(sec_text.encode("utf-8", errors="replace")))

    final_out = cap_utf8_bytes("\n\n".join(rendered), max_bytes=max_bytes)
    tracker = read_tracker if read_tracker is not None else default_read_tracker
    tracker.record_search_output(final_out, base_root=base_root)
    if telemetry is not None:
        telemetry["raw_bytes"] = raw_total_bytes
        telemetry["out_bytes"] = len(final_out.encode("utf-8", errors="replace"))
    return final_out
