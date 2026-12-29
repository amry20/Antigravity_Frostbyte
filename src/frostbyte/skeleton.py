"""High-density AST/logic skeleton and scoped section query readers for FrostByte.

Compresses source files 60-80% before they enter the LLM context window while
preserving every symbol signature, control-flow branch, constant, guard, and
exact line number so models understand large files in 1 turn (2-4k tokens).
"""
from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

from ._edit_text import PYTHON_SOURCE_SUFFIXES

_CODE_EXTS = frozenset({
    *PYTHON_SOURCE_SUFFIXES, ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".go", ".rs", ".c", ".h", ".cc", ".cpp", ".hpp", ".java", ".kt", ".cs",
    ".rb", ".php", ".swift", ".sh", ".bash", ".ps1",
})

_DOC_EXTS = frozenset({".md", ".markdown", ".rst", ".txt"})

_PY_SKIP_LOG_CALLS = frozenset({
    "debug", "trace", "info",
})

_PY_LOG_RECEIVERS = frozenset({
    "log", "logger", "logging", "_log", "_logger",
})

_PY_TRIVIAL_METHODS = frozenset({
    "get", "strip", "lstrip", "rstrip", "lower", "upper", "append", "extend",
    "insert", "pop", "items", "keys", "values", "setdefault", "update",
    "startswith", "endswith", "split", "rsplit", "splitlines", "join",
    "replace", "encode", "decode", "copy", "clear", "add", "discard", "format",
})

_PY_TRIVIAL_BUILTINS = frozenset({
    "str", "int", "float", "bool", "len", "list", "dict", "set", "tuple",
    "isinstance", "issubclass", "getattr", "hasattr", "range", "enumerate",
    "min", "max", "abs", "round", "any", "all", "sorted", "reversed", "zip",
})


def _is_high_signal_call(node: ast.AST) -> bool:
    if isinstance(node, ast.Await):
        node = node.value
    if not isinstance(node, ast.Call):
        return False
    fn = node.func
    if isinstance(fn, ast.Name):
        return fn.id not in _PY_TRIVIAL_BUILTINS
    if isinstance(fn, ast.Attribute):
        return fn.attr not in _PY_TRIVIAL_METHODS
    return True


def _is_high_signal_stmt(node: ast.AST) -> bool:
    if _is_high_signal_call(node):
        return True
    for child in ast.walk(node):
        if isinstance(child, ast.Call) and _is_high_signal_call(child):
            return True
    return False

_GENERIC_KEEP_RE = re.compile(
    r"^\s*(?:"
    r"(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:func|function|class|struct|interface|type|enum|trait|impl|fn|def|pub\s+(?:fn|struct|enum|trait|type|const)|const|let|var|package|module)\b"
    r"|(?:if|else\s+if|elif|else|switch|case|default|match|for|while|do|try|catch|except|finally|defer|select|return|throw|raise|panic|yield|assert)\b"
    r"|(?:#define|#ifdef|#ifndef|#endif)\b"
    r"|(?:app|router|mux|http|server)\.[A-Za-z_]+\("
    r")"
)

_GENERIC_SIGNAL_RE = re.compile(
    r"(?:https?://|Origin|Sec-Fetch|Authorization|Bearer|api[_-]?key|service_tier|fallback|status|HTTP|400|401|403|429|500|502|503|error|Error|panic|TODO|FIXME)",
    re.IGNORECASE,
)

_ENCLOSING_DEF_RE = re.compile(
    r"^\s*(?:async\s+def|def|class|func|function|export\s+(?:async\s+)?function|export\s+class|type\s+\w+\s+(?:struct|interface)|pub\s+fn|fn)\b"
)


def _compact_ws(text: str, max_len: int = 140) -> str:
    s = re.sub(r"\s+", " ", text).strip()
    if len(s) > max_len:
        return s[: max_len - 3].rstrip() + "..."
    return s


def _summarize_ast_expr(node: ast.AST, max_len: int = 110) -> str:
    if isinstance(node, ast.Dict):
        n = len(node.keys)
        if n > 4:
            preview = []
            for k in node.keys[:4]:
                preview.append(ast.unparse(k) if k is not None else "**")
            return "{" + ", ".join(preview) + f", ...}}  # {n} keys"
    elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        n = len(node.elts)
        if n > 4:
            open_b, close_b = ("[", "]") if isinstance(node, ast.List) else ("(", ")") if isinstance(node, ast.Tuple) else ("{", "}")
            preview = [_compact_ws(ast.unparse(e), 28) for e in node.elts[:3]]
            return f"{open_b}" + ", ".join(preview) + f", ...{close_b}  # {n} items"
    try:
        return _compact_ws(ast.unparse(node), max_len)
    except Exception:
        return "..."


def _is_docstring_stmt(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _is_noisy_log_stmt(stmt: ast.stmt) -> bool:
    if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Call):
        return False
    fn = stmt.value.func
    if isinstance(fn, ast.Attribute) and fn.attr in _PY_SKIP_LOG_CALLS:
        if isinstance(fn.value, ast.Name) and fn.value.id in _PY_LOG_RECEIVERS:
            return True
    if isinstance(fn, ast.Name) and fn.id in {"_debug", "debug_log"}:
        return True
    return False


def _format_py_sig(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    try:
        args_s = _compact_ws(ast.unparse(node.args), 110)
    except Exception:
        args_s = "..."
    ret_s = ""
    if node.returns is not None:
        try:
            ret_s = f" -> {_compact_ws(ast.unparse(node.returns), 45)}"
        except Exception:
            pass
    return f"{prefix} {node.name}({args_s}){ret_s}:"


def _walk_py_body(
    stmts: list[ast.stmt],
    out: list[tuple[int, str]],
    *,
    depth: int,
    start_line: int | None,
    end_line: int | None,
) -> None:
    indent = "  " * depth
    i = 0
    n = len(stmts)
    while i < n:
        stmt = stmts[i]
        ln = getattr(stmt, "lineno", 1)
        end_ln = getattr(stmt, "end_lineno", ln) or ln

        if end_line is not None and ln > end_line:
            i += 1
            continue
        if start_line is not None and end_ln < start_line:
            i += 1
            continue

        # Collapse consecutive top-level imports when >= 3
        if depth == 0 and isinstance(stmt, (ast.Import, ast.ImportFrom)):
            j = i
            names: list[str] = []
            first_ln = ln
            last_ln = end_ln
            while j < n and isinstance(stmts[j], (ast.Import, ast.ImportFrom)):
                st = stmts[j]
                last_ln = getattr(st, "end_lineno", getattr(st, "lineno", last_ln)) or last_ln
                if isinstance(st, ast.Import):
                    for a in st.names:
                        names.append(a.name)
                elif isinstance(st, ast.ImportFrom):
                    mod = ("." * (st.level or 0)) + (st.module or "")
                    names.append(mod or "*")
                j += 1
            if j - i >= 3:
                uniq = list(dict.fromkeys(names))
                shown = ", ".join(uniq[:10])
                more = f" +{len(uniq) - 10}" if len(uniq) > 10 else ""
                out.append((first_ln, f"{first_ln}-{last_ln}: # imports ({j - i}): {shown}{more}"))
                i = j
                continue
            for k in range(i, j):
                st = stmts[k]
                kln = getattr(st, "lineno", 1)
                out.append((kln, f"{kln}: {indent}{_compact_ws(ast.unparse(st), 120)}"))
            i = j
            continue

        if i == 0 and _is_docstring_stmt(stmt):
            i += 1
            continue
        if _is_noisy_log_stmt(stmt):
            i += 1
            continue

        if isinstance(stmt, ast.ClassDef):
            for dec in stmt.decorator_list:
                dln = getattr(dec, "lineno", ln)
                out.append((dln, f"{dln}: {indent}@{_compact_ws(ast.unparse(dec), 90)}"))
            bases = ", ".join(_compact_ws(ast.unparse(b), 40) for b in stmt.bases)
            hdr = f"class {stmt.name}({bases}):" if bases else f"class {stmt.name}:"
            out.append((ln, f"{ln}: {indent}{hdr}"))
            _walk_py_body(stmt.body, out, depth=depth + 1, start_line=start_line, end_line=end_line)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in stmt.decorator_list:
                dln = getattr(dec, "lineno", ln)
                out.append((dln, f"{dln}: {indent}@{_compact_ws(ast.unparse(dec), 90)}"))
            out.append((ln, f"{ln}: {indent}{_format_py_sig(stmt)}"))
            _walk_py_body(stmt.body, out, depth=depth + 1, start_line=start_line, end_line=end_line)
        elif isinstance(stmt, ast.If):
            cur: ast.If | None = stmt
            first_if = True
            while cur is not None:
                cln = getattr(cur, "lineno", ln)
                kw = "if" if first_if else "elif"
                out.append((cln, f"{cln}: {indent}{kw} {_compact_ws(ast.unparse(cur.test), 115)}:"))
                _walk_py_body(cur.body, out, depth=depth + 1, start_line=start_line, end_line=end_line)
                if len(cur.orelse) == 1 and isinstance(cur.orelse[0], ast.If):
                    cur = cur.orelse[0]
                    first_if = False
                else:
                    if cur.orelse:
                        eln = getattr(cur.orelse[0], "lineno", cln)
                        out.append((eln, f"{eln}: {indent}else:"))
                        _walk_py_body(cur.orelse, out, depth=depth + 1, start_line=start_line, end_line=end_line)
                    cur = None
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            kw = "async for" if isinstance(stmt, ast.AsyncFor) else "for"
            out.append((ln, f"{ln}: {indent}{kw} {_compact_ws(ast.unparse(stmt.target), 45)} in {_compact_ws(ast.unparse(stmt.iter), 70)}:"))
            _walk_py_body(stmt.body, out, depth=depth + 1, start_line=start_line, end_line=end_line)
            if stmt.orelse:
                eln = getattr(stmt.orelse[0], "lineno", ln)
                out.append((eln, f"{eln}: {indent}else:"))
                _walk_py_body(stmt.orelse, out, depth=depth + 1, start_line=start_line, end_line=end_line)
        elif isinstance(stmt, ast.While):
            out.append((ln, f"{ln}: {indent}while {_compact_ws(ast.unparse(stmt.test), 110)}:"))
            _walk_py_body(stmt.body, out, depth=depth + 1, start_line=start_line, end_line=end_line)
        elif isinstance(stmt, ast.Try):
            out.append((ln, f"{ln}: {indent}try:"))
            _walk_py_body(stmt.body, out, depth=depth + 1, start_line=start_line, end_line=end_line)
            for h in stmt.handlers:
                hln = getattr(h, "lineno", ln)
                htype = _compact_ws(ast.unparse(h.type), 70) if h.type is not None else ""
                hname = f" as {h.name}" if h.name else ""
                ehdr = f"except {htype}{hname}:" if htype else "except:"
                out.append((hln, f"{hln}: {indent}{ehdr}"))
                _walk_py_body(h.body, out, depth=depth + 1, start_line=start_line, end_line=end_line)
            if stmt.finalbody:
                fln = getattr(stmt.finalbody[0], "lineno", ln)
                out.append((fln, f"{fln}: {indent}finally:"))
                _walk_py_body(stmt.finalbody, out, depth=depth + 1, start_line=start_line, end_line=end_line)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            kw = "async with" if isinstance(stmt, ast.AsyncWith) else "with"
            items = ", ".join(_compact_ws(ast.unparse(it), 60) for it in stmt.items)
            out.append((ln, f"{ln}: {indent}{kw} {items}:"))
            _walk_py_body(stmt.body, out, depth=depth + 1, start_line=start_line, end_line=end_line)
        elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
            out.append((ln, f"{ln}: {indent}match {_compact_ws(ast.unparse(stmt.subject), 90)}:"))
            for case in stmt.cases:
                cln = getattr(case.pattern, "lineno", ln)
                out.append((cln, f"{cln}: {indent}  case {_compact_ws(ast.unparse(case.pattern), 80)}:"))
                _walk_py_body(case.body, out, depth=depth + 2, start_line=start_line, end_line=end_line)
        elif isinstance(stmt, ast.Return):
            val = _summarize_ast_expr(stmt.value, 95) if stmt.value is not None else ""
            out.append((ln, f"{ln}: {indent}return {val}".rstrip()))
        elif isinstance(stmt, ast.Raise):
            exc = _summarize_ast_expr(stmt.exc, 95) if stmt.exc is not None else ""
            out.append((ln, f"{ln}: {indent}raise {exc}".rstrip()))
        elif isinstance(stmt, ast.Assert):
            out.append((ln, f"{ln}: {indent}assert {_compact_ws(ast.unparse(stmt.test), 95)}"))
        elif isinstance(stmt, ast.Assign):
            if depth == 0 or _is_high_signal_stmt(stmt.value):
                targets = " = ".join(_compact_ws(ast.unparse(t), 40) for t in stmt.targets)
                val = _summarize_ast_expr(stmt.value, 85)
                out.append((ln, f"{ln}: {indent}{targets} = {val}"))
        elif isinstance(stmt, ast.AnnAssign):
            if depth <= 1 or (stmt.value is not None and _is_high_signal_stmt(stmt.value)):
                tgt = _compact_ws(ast.unparse(stmt.target), 40)
                ann = _compact_ws(ast.unparse(stmt.annotation), 35)
                if stmt.value is not None:
                    val = _summarize_ast_expr(stmt.value, 80)
                    out.append((ln, f"{ln}: {indent}{tgt}: {ann} = {val}"))
                else:
                    out.append((ln, f"{ln}: {indent}{tgt}: {ann}"))
        elif isinstance(stmt, ast.AugAssign):
            if depth == 0:
                out.append((ln, f"{ln}: {indent}{_compact_ws(ast.unparse(stmt), 95)}"))
        elif isinstance(stmt, (ast.Break, ast.Continue)):
            pass
        elif isinstance(stmt, ast.Expr):
            # Keep non-trivial calls / yields / awaits; skip bare strings & trivial list/dict mutations
            if not (isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)):
                if isinstance(stmt.value, (ast.Yield, ast.YieldFrom)) or _is_high_signal_call(stmt.value):
                    out.append((ln, f"{ln}: {indent}{_summarize_ast_expr(stmt.value, 100)}"))
        else:
            try:
                out.append((ln, f"{ln}: {indent}{_compact_ws(ast.unparse(stmt), 100)}"))
            except Exception:
                pass
        i += 1


def _skeleton_python(
    text: str,
    *,
    start_line: int | None,
    end_line: int | None,
) -> list[str] | None:
    try:
        tree = ast.parse(text.removeprefix("\ufeff"))
    except SyntaxError:
        return None
    out: list[tuple[int, str]] = []
    _walk_py_body(tree.body, out, depth=0, start_line=start_line, end_line=end_line)
    return [line for _, line in out]


def _skeleton_generic(
    lines: list[str],
    *,
    start_line: int,
    end_line: int,
) -> list[str]:
    out: list[str] = []
    in_block_comment = False
    for idx in range(start_line, end_line + 1):
        raw = lines[idx - 1]
        s = raw.strip()
        if not s:
            continue
        if in_block_comment:
            if "*/" in s:
                in_block_comment = False
            continue
        if s.startswith("/*"):
            if "*/" not in s:
                in_block_comment = True
            continue
        if s.startswith("//") or (s.startswith("#") and not s.startswith("#!") and not s.startswith("#define") and not s.startswith("#if")):
            continue
        if _GENERIC_KEEP_RE.match(raw) or _GENERIC_SIGNAL_RE.search(s):
            indent = raw[: len(raw) - len(raw.lstrip(" \t"))].replace("\t", "  ")[:12]
            out.append(f"{idx}: {indent}{_compact_ws(s, 130)}")
    return out


def format_skeleton(
    path: Path,
    *,
    start_line: int | None = None,
    end_line: int | None = None,
    max_bytes: int = 5200,
    display_path: str | None = None,
) -> tuple[int, str, int, int]:
    """Return a high-density structural/logic digest with exact line numbers."""
    try:
        raw_text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return 1, str(exc), 0, 0

    raw_bytes = len(raw_text.encode("utf-8", errors="replace"))
    lines = raw_text.splitlines()
    total = len(lines)
    if total == 0:
        return 0, "(empty file)", 0, 12

    s_line = max(1, start_line) if start_line is not None else 1
    e_line = min(total, end_line) if end_line is not None else total
    if s_line > total:
        return 0, f"(range {s_line}-{e_line} past EOF {total})", raw_bytes, 32

    ext = path.suffix.lower()
    skel_lines: list[str] | None = None
    if ext in PYTHON_SOURCE_SUFFIXES:
        skel_lines = _skeleton_python(
            raw_text,
            start_line=start_line,
            end_line=end_line,
        )
    if skel_lines is None:
        skel_lines = _skeleton_generic(lines, start_line=s_line, end_line=e_line)

    if not skel_lines:
        return 0, f"(no structural lines found in {s_line}-{e_line} of {total})", raw_bytes, 48

    label = display_path or str(path)
    full_body = "\n".join(skel_lines)
    full_bytes = len(full_body.encode("utf-8", errors="replace"))
    pct = max(0, int(round((1.0 - (full_bytes / max(1, raw_bytes))) * 100)))
    header = (
        f"[SKELETON — NAVIGATION ONLY; read raw lines before editing: "
        f"{raw_bytes:,}B -> {full_bytes:,}B ({pct}% denser); lines {s_line}-{e_line}/{total}; exact line numbers]"
    )
    budget = max(512, max_bytes)
    hdr_b = len((header + "\n").encode("utf-8"))

    kept: list[str] = []
    used = hdr_b
    truncated = False
    last_ln = s_line
    for ln_txt in skel_lines:
        lb = len((ln_txt + "\n").encode("utf-8", errors="replace"))
        if used + lb > budget - 220:
            truncated = True
            break
        kept.append(ln_txt)
        used += lb
        m = re.match(r"^(\d+)", ln_txt)
        if m:
            last_ln = int(m.group(1))

    body = "\n".join(kept)
    if truncated:
        notice = (
            f"\n[PARTIAL skeleton: capped at {budget:,} B; continue {label} "
            f"skeleton=true start_line={last_ln + 1}, end_line={e_line}; "
            "or read a specific symbol.]"
        )
        out_txt = f"{header}\n{body}{notice}"
    else:
        out_txt = f"{header}\n{body}"
    return 0, out_txt, raw_bytes, len(out_txt.encode("utf-8", errors="replace"))


def _compile_query_terms(query: str) -> tuple[re.Pattern[str] | None, list[str]]:
    q = query.strip()
    if not q:
        return None, []
    if len(q) >= 2 and q.startswith("/") and q.endswith("/"):
        try:
            return re.compile(q[1:-1], re.IGNORECASE), [q[1:-1]]
        except re.error:
            pass
    if any(ch in q for ch in ("|", ".*", "\\b", "[", "(")):
        try:
            return re.compile(q, re.IGNORECASE), [q]
        except re.error:
            pass
    terms = [t.lower() for t in re.split(r"[\s,|]+", q) if len(t) >= 2]
    if not terms:
        terms = [q.lower()]
    return None, terms


def _score_text(text: str, regex: re.Pattern[str] | None, terms: list[str]) -> int:
    if regex is not None:
        return len(regex.findall(text))
    low = text.lower()
    return sum(1 for t in terms if t in low)


def filter_by_query(
    path: Path,
    query: str,
    *,
    max_bytes: int = 5200,
    display_path: str | None = None,
) -> tuple[int, str, int, int]:
    """Return only sections/entries matching ``query`` with exact line numbers."""
    try:
        raw_text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return 1, str(exc), 0, 0

    raw_bytes = len(raw_text.encode("utf-8", errors="replace"))
    lines = raw_text.splitlines()
    total = len(lines)
    if total == 0:
        return 0, "(empty file)", 0, 12

    regex, terms = _compile_query_terms(query)
    if regex is None and not terms:
        return 1, "empty query", raw_bytes, 0

    ext = path.suffix.lower()
    budget = max(512, max_bytes)
    out_chunks: list[str] = []

    if ext in _DOC_EXTS:
        # Split into heading sections and bullet entries so large docs like MEMORY.md
        # return ONLY the relevant bullets + parent heading breadcrumb.
        sections: list[tuple[int, str, list[tuple[int, int, str]]]] = []
        cur_heading = (0, "")
        cur_items: list[tuple[int, int, str]] = []
        item_start = 1
        item_lines: list[str] = []

        def _flush_item() -> None:
            nonlocal item_lines
            if item_lines:
                cur_items.append((item_start, item_start + len(item_lines) - 1, "\n".join(item_lines)))
                item_lines = []

        headings_list: list[str] = []
        for idx, ln in enumerate(lines, start=1):
            stripped = ln.strip()
            if re.match(r"^#{1,6}\s+", stripped):
                _flush_item()
                if cur_heading[0] or cur_items:
                    sections.append((cur_heading[0], cur_heading[1], cur_items))
                cur_heading = (idx, stripped)
                headings_list.append(f"L{idx}:{stripped[:60]}")
                cur_items = []
                item_start = idx + 1
            elif re.match(r"^(?:[-*+]|\d+\.)\s+", stripped):
                _flush_item()
                item_start = idx
                item_lines = [ln]
            elif not stripped:
                _flush_item()
                item_start = idx + 1
            else:
                if not item_lines:
                    item_start = idx
                item_lines.append(ln)
        _flush_item()
        if cur_heading[0] or cur_items:
            sections.append((cur_heading[0], cur_heading[1], cur_items))

        matched_blocks: list[str] = []
        for h_ln, h_txt, items in sections:
            h_score = _score_text(h_txt, regex, terms) if h_txt else 0
            hit_items = [it for it in items if _score_text(it[2], regex, terms) > 0]
            if not hit_items and h_score > 0:
                hit_items = items[:6]
            if not hit_items:
                continue
            block_lines: list[str] = []
            if h_txt:
                block_lines.append(f"{h_ln}: {h_txt}")
            for s_i, _e_i, txt in hit_items:
                for off, sub in enumerate(txt.splitlines()):
                    block_lines.append(f"{s_i + off}: {sub}")
            matched_blocks.append("\n".join(block_lines))

        if not matched_blocks:
            h_preview = ", ".join(headings_list[:12])
            msg = f"[no sections matching query={query!r} in {total} lines; headings: {h_preview}]"
            return 0, msg, raw_bytes, len(msg.encode("utf-8"))
        out_chunks = matched_blocks
    else:
        # Code/config: match lines + Â±1 context + enclosing def/class header
        hit_indices: list[int] = [
            idx for idx, ln in enumerate(lines, start=1) if _score_text(ln, regex, terms) > 0
        ]
        if not hit_indices:
            msg = f"[no lines matching query={query!r} in {total} lines]"
            return 0, msg, raw_bytes, len(msg.encode("utf-8"))
        spans: list[tuple[int, int]] = []
        for hi in hit_indices:
            lo = max(1, hi - 1)
            hi2 = min(total, hi + 1)
            if spans and lo <= spans[-1][1] + 1:
                spans[-1] = (spans[-1][0], max(spans[-1][1], hi2))
            else:
                spans.append((lo, hi2))
        last_hdr_shown = -1
        for lo, hi2 in spans:
            hdr_line = None
            for back in range(lo - 1, max(0, lo - 45), -1):
                if _ENCLOSING_DEF_RE.match(lines[back - 1]):
                    hdr_line = (back, lines[back - 1].strip())
                    break
            chunk: list[str] = []
            if hdr_line is not None and hdr_line[0] != last_hdr_shown and hdr_line[0] < lo:
                chunk.append(f"{hdr_line[0]}: {hdr_line[1]}  # enclosing")
                last_hdr_shown = hdr_line[0]
            for ln_no in range(lo, hi2 + 1):
                chunk.append(f"{ln_no}: {lines[ln_no - 1]}")
            out_chunks.append("\n".join(chunk))

    header = f"[query={query!r}: {len(out_chunks)} match block(s) from {raw_bytes:,}B / {total} lines]"
    kept: list[str] = [header]
    used = len((header + "\n").encode("utf-8"))
    omitted = 0
    for ch in out_chunks:
        cb = len((ch + "\n--\n").encode("utf-8", errors="replace"))
        if used + cb > budget - 140 and len(kept) > 1:
            omitted += 1
            continue
        kept.append(ch)
        used += cb
    if omitted:
        kept.append(f"[+{omitted} more matching block(s) omitted at {budget:,} B cap; refine query or raise max_bytes]")
    out_txt = "\n--\n".join([kept[0], *kept[1:]]) if len(kept) > 1 else kept[0]
    return 0, out_txt, raw_bytes, len(out_txt.encode("utf-8", errors="replace"))
