"""Incremental AST/structural symbol indexer with O(1) byte-offset retrieval."""

from __future__ import annotations

import ast
from collections import OrderedDict
import hashlib
import json
import re
import threading
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from .serena_tools import extract_symbol_docstrings, normalize_name_path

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

_INDEX_PARSER_VERSION = 11

_MEM_INDEX_CACHE_LOCK = threading.Lock()
_MEM_INDEX_CACHE_MAX = 512
_MEM_INDEX_CACHE: OrderedDict[tuple[str, str, int, str | None, int, int], FileSymbolIndex] = OrderedDict()

_BRACE_DECL_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:pub(?:\([^)]*\))?\s+)?"
    r"(?:(?:public|private|protected|internal|async|static|abstract|final|sealed|partial|readonly|inline|unsafe)\s+)*"
    r"(class|interface|type|struct|enum|trait|impl|function|func|fn|def)\s+"
    r"([A-Za-z_][A-Za-z0-9_:<>\.\*]*)"
)
_TS_ARROW_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:async\s+)?\([^)]*\)\s*(?::\s*[^=]+)?=>"
)
_SH_FUNC_RE = re.compile(r"^\s*(?:function\s+)?([A-Za-z_][A-Za-z0-9_-]*)\s*\(\s*\)\s*\{")
_PS_FUNC_RE = re.compile(
    r"^\s*(?:function|filter|workflow)\s+(?:(?:global|script|local|private):)?([A-Za-z_][A-Za-z0-9_-]*)",
    re.IGNORECASE,
)
_PS_TYPE_RE = re.compile(r"^\s*(class|enum)\s+([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)
_MD_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")

_CS_MOD_PAT = (
    r"(?:public|private|protected|internal|file|static|abstract|sealed|partial|"
    r"readonly|ref|new|unsafe|virtual|override|extern|async|volatile|required)"
)
_CS_ATTR_PREFIX_RE = re.compile(r"^(?:\s*\[[^\]]*\]\s*)+")
_CS_NAMESPACE_RE = re.compile(r"^\s*namespace\s+([A-Za-z_][A-Za-z0-9_\.]*)")
_CS_TYPE_RE = re.compile(
    rf"^\s*(?:{_CS_MOD_PAT}\s+)*"
    r"(record\s+class|record\s+struct|record|class|interface|struct|enum)\s+"
    r"([A-Za-z_][A-Za-z0-9_]*)"
)
_CS_DELEGATE_RE = re.compile(
    rf"^\s*(?:{_CS_MOD_PAT}\s+)*delegate\s+.+?\b([A-Za-z_][A-Za-z0-9_]*)\s*(?:<[^>]*>)?\s*\("
)
_CS_DTOR_RE = re.compile(r"^\s*(?:extern\s+|unsafe\s+)*~([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_CS_TUPLE_PAT = r"\(\s*[^()]*(?:\([^()]*\)[^()]*)*\)\??(?:\[\])*"
_CS_GENERIC_ARG_PAT = r"<(?:[^<>()]|\([^()]*(?:\([^()]*\)[^()]*)*\)|<(?:[^<>()]|\([^()]*\))*>)*>"
_CS_RETURN_TYPE_PAT = (
    rf"(?:[A-Za-z_][A-Za-z0-9_\.]*(?:{_CS_GENERIC_ARG_PAT})?[\?\*]*(?:\[\])*|{_CS_TUPLE_PAT})"
)
_CS_METHOD_RE = re.compile(
    rf"^\s*(?:{_CS_MOD_PAT}\s+)*"
    r"(?:ref\s+(?:readonly\s+)?)?"
    rf"{_CS_RETURN_TYPE_PAT}\s+"
    r"(?:[A-Za-z_][A-Za-z0-9_<>\.]*\.)?"
    r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:<[^>]+>)?\s*\("
)
_CS_NON_METHOD_NAMES = frozenset({
    "if", "for", "foreach", "while", "switch", "catch", "using", "lock", "fixed",
    "checked", "unchecked", "return", "throw", "yield", "else", "try", "finally",
    "case", "default", "where", "new", "await", "nameof", "typeof", "sizeof",
    "get", "set", "init", "add", "remove", "operator", "when",
})
_CS_MOD_NAMES = frozenset({
    "public", "private", "protected", "internal", "file", "static", "abstract",
    "sealed", "partial", "readonly", "ref", "unsafe", "virtual", "override",
    "extern", "async", "volatile", "required", "const",
})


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


def _clean_sig(line: str, limit: int = 240) -> str:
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
    body = getattr(node, "body", None)
    first_body_lineno = getattr(body[0], "lineno", 0) if body else 0
    if first_body_lineno > node.lineno:
        max_end = min(len(lines), first_body_lineno - 1, start_idx + 32)
    elif first_body_lineno == node.lineno:
        max_end = min(len(lines), start_idx + 1)
    else:
        max_end = min(len(lines), start_idx + 16)
    parts: list[str] = []
    for idx in range(start_idx, max_end):
        stripped = lines[idx].strip()
        if not stripped or (idx > start_idx and stripped.startswith("#")):
            if idx == start_idx:
                break
            continue
        parts.append(stripped)
        if stripped.endswith(":"):
            break
        # Single-line class without parens or inline suite
        if isinstance(node, ast.ClassDef) and "(" not in stripped and ":" in stripped:
            break
    joined = " ".join(parts)
    if joined.endswith(":"):
        joined = joined[:-1].rstrip()
    return _clean_sig(joined, limit=512)


def _extract_python_symbols(text: str, spans: list[tuple[int, int]]) -> list[SymbolEntry]:
    # Strip the BOM only for parsing; byte spans still refer to the original file.
    text = text.removeprefix("\ufeff")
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


def _strip_cs_line(line: str, in_block_comment: bool) -> tuple[str, bool]:
    """Strip C# comments and string/char literal bodies from a single line."""
    out: list[str] = []
    i = 0
    n = len(line)
    in_single = False
    in_double = False
    verbatim = False
    escaped = False
    while i < n:
        ch = line[i]
        nxt = line[i + 1] if i + 1 < n else ""
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_double:
            if verbatim:
                if ch == '"' and nxt == '"':
                    i += 2
                    continue
                if ch == '"':
                    in_double = False
                    verbatim = False
                i += 1
                continue
            if escaped:
                escaped = False
                i += 1
                continue
            if ch == "\\":
                escaped = True
                i += 1
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if in_single:
            if escaped:
                escaped = False
                i += 1
                continue
            if ch == "\\":
                escaped = True
                i += 1
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "/" and nxt == "/":
            break
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch == "@" and nxt == '"':
            in_double = True
            verbatim = True
            out.append('""')
            i += 2
            continue
        if ch == "$" and nxt == "@" and i + 2 < n and line[i + 2] == '"':
            in_double = True
            verbatim = True
            out.append('""')
            i += 3
            continue
        if ch == "@" and nxt == "$" and i + 2 < n and line[i + 2] == '"':
            in_double = True
            verbatim = True
            out.append('""')
            i += 3
            continue
        if ch == '"':
            in_double = True
            verbatim = False
            out.append('""')
            i += 1
            continue
        if ch == "'":
            in_single = True
            out.append("''")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out), in_block_comment


def _find_cs_decl_end(lines: list[str], start_idx: int) -> tuple[int, bool]:
    """Find 1-based end line and whether a C# declaration has a brace body."""
    rel_brace = 0
    rel_paren = 0
    seen_brace = False
    seen_arrow = False
    in_block_comment = False
    for idx in range(start_idx, len(lines)):
        code, in_block_comment = _strip_cs_line(lines[idx], in_block_comment)
        i = 0
        n = len(code)
        while i < n:
            ch = code[i]
            nxt = code[i + 1] if i + 1 < n else ""
            if ch == "(":
                rel_paren += 1
            elif ch == ")":
                rel_paren = max(0, rel_paren - 1)
            elif ch == "=" and nxt == ">" and rel_brace == 0 and rel_paren == 0 and not seen_brace:
                seen_arrow = True
                i += 2
                continue
            elif ch == "{":
                rel_brace += 1
                if not seen_arrow:
                    seen_brace = True
            elif ch == "}":
                if rel_brace > 0:
                    rel_brace -= 1
                    if seen_brace and rel_brace == 0:
                        return idx + 1, True
            elif ch == ";" and rel_brace == 0 and rel_paren == 0 and not seen_brace:
                return idx + 1, False
            i += 1
    return start_idx + 1, seen_brace


def _cs_header_sig(lines: list[str], start_idx: int) -> str:
    """Join multi-line C# declaration header up to body opener or terminator."""
    parts: list[str] = []
    for idx in range(start_idx, min(len(lines), start_idx + 24)):
        stripped = lines[idx].strip()
        if not stripped:
            break
        parts.append(stripped)
        if "{" in stripped or ";" in stripped or "=>" in stripped:
            break
    joined = " ".join(parts)
    for sep in ("{", "=>"):
        if sep in joined:
            joined = joined.split(sep, 1)[0].rstrip()
            break
    if joined.endswith(";"):
        joined = joined[:-1].rstrip()
    return _clean_sig(joined, limit=512)


def _collect_cs_multiline_header(
    lines: list[str], start_idx: int, initial_candidate: str, max_lookahead: int = 16
) -> tuple[re.Match[str], int] | None:
    """Match a C# method header split across multiple lines (e.g. multi-line value tuple return type)."""
    init_s = initial_candidate.strip()
    if not init_s or ";" in init_s or "{" in init_s or "}" in init_s:
        return None
    before_paren = init_s.split("(", 1)[0]
    if "=" in before_paren:
        return None
    parts = [init_s]
    in_block = False
    limit = min(len(lines), start_idx + 1 + max_lookahead)
    for j in range(start_idx + 1, limit):
        code_j, in_block = _strip_cs_line(lines[j], in_block)
        seg = code_j.strip()
        if not seg or seg.startswith("#"):
            continue
        if seg.startswith(("{", "}", ";")):
            break
        parts.append(seg)
        joined = " ".join(parts)
        if "(" in joined:
            m = _CS_METHOD_RE.match(joined)
            if m and m.group(1) not in _CS_NON_METHOD_NAMES and m.group(1) not in _CS_MOD_NAMES:
                return m, j
        if "{" in seg or ";" in seg or "=>" in seg:
            break
    return None


def _extract_csharp_symbols(text: str, spans: list[tuple[int, int]]) -> list[SymbolEntry]:
    """Extract namespaces, types, constructors, destructors, delegates, and methods from C#."""
    lines = text.splitlines()
    entries: list[SymbolEntry] = []
    depth = 0
    in_block_comment = False
    # Stack of (qualname, body_depth, end_line) for enclosing types
    type_stack: list[tuple[str, int, int]] = []
    first_code_line: int | None = None
    skip_member_until_idx = -1

    for idx, raw_line in enumerate(lines):
        lineno = idx + 1
        while type_stack and lineno > type_stack[-1][2]:
            type_stack.pop()

        code, in_block_comment = _strip_cs_line(raw_line, in_block_comment)
        delta = code.count("{") - code.count("}")
        stripped = code.strip()

        if not stripped or stripped.startswith("#"):
            depth = max(0, depth + delta)
            continue

        # Strip inline leading attributes like `[DllImport("...")] public static ...`
        candidate = _CS_ATTR_PREFIX_RE.sub("", code)
        cand_stripped = candidate.strip()
        if not cand_stripped:
            depth = max(0, depth + delta)
            continue

        if (
            first_code_line is None
            and not type_stack
            and depth == 0
            and not cand_stripped.startswith(("using ", "global using ", "extern ", "namespace ", "{", "}"))
        ):
            first_code_line = lineno

        matched_kind: str | None = None
        matched_name: str | None = None
        matched_qual: str | None = None
        push_type = False
        end_line = lineno

        m_ns = _CS_NAMESPACE_RE.match(candidate) if not type_stack else None
        if m_ns:
            ns_name = m_ns.group(1)
            end_line, has_body = _find_cs_decl_end(lines, idx)
            if not has_body:
                # File-scoped namespace spans the remainder of the file
                end_line = len(lines)
            matched_kind = "namespace"
            matched_name = ns_name
            matched_qual = ns_name
        else:
            at_type_level = (not type_stack) or (depth == type_stack[-1][1])
            m_type = _CS_TYPE_RE.match(candidate) if at_type_level else None
            if m_type:
                raw_kind = " ".join(m_type.group(1).split())
                t_name = m_type.group(2)
                end_line, has_body = _find_cs_decl_end(lines, idx)
                matched_kind = raw_kind.replace(" ", "_")
                matched_name = t_name
                matched_qual = f"{type_stack[-1][0]}.{t_name}" if type_stack else t_name
                push_type = has_body and matched_kind != "enum"
            elif type_stack and depth == type_stack[-1][1] and idx > skip_member_until_idx:
                parent_qual = type_stack[-1][0]
                parent_short = parent_qual.rsplit(".", 1)[-1]
                m_del = _CS_DELEGATE_RE.match(candidate)
                m_dtor = _CS_DTOR_RE.match(candidate) if not m_del else None
                if m_del:
                    matched_kind = "delegate"
                    matched_name = m_del.group(1)
                    matched_qual = f"{parent_qual}.{matched_name}"
                    end_line, _ = _find_cs_decl_end(lines, idx)
                elif m_dtor:
                    matched_kind = "dtor"
                    matched_name = f"~{m_dtor.group(1)}"
                    matched_qual = f"{parent_qual}.{matched_name}"
                    end_line, _ = _find_cs_decl_end(lines, idx)
                else:
                    if "(" in candidate:
                        before_paren = candidate.split("(", 1)[0]
                        # Reject field/property initializers such as `private readonly Foo _x = new();`
                        if "=" not in before_paren:
                            ctor_re = re.compile(
                                rf"^\s*(?:{_CS_MOD_PAT}\s+)*{re.escape(parent_short)}\s*\("
                            )
                            if ctor_re.match(candidate):
                                matched_kind = "ctor"
                                matched_name = parent_short
                                matched_qual = f"{parent_qual}.{parent_short}"
                                end_line, _ = _find_cs_decl_end(lines, idx)
                            else:
                                m_meth = _CS_METHOD_RE.match(candidate)
                                if (
                                    m_meth
                                    and m_meth.group(1) not in _CS_NON_METHOD_NAMES
                                    and m_meth.group(1) not in _CS_MOD_NAMES
                                ):
                                    matched_kind = "method"
                                    matched_name = m_meth.group(1)
                                    matched_qual = f"{parent_qual}.{matched_name}"
                                    end_line, _ = _find_cs_decl_end(lines, idx)
                    if matched_kind is None:
                        ml_hit = _collect_cs_multiline_header(lines, idx, candidate)
                        if ml_hit is not None:
                            m_ml, header_end_idx = ml_hit
                            matched_kind = "method"
                            matched_name = m_ml.group(1)
                            matched_qual = f"{parent_qual}.{matched_name}"
                            end_line, _ = _find_cs_decl_end(lines, idx)
                            skip_member_until_idx = header_end_idx
            elif not type_stack and depth == 0 and idx > skip_member_until_idx:
                m_del = _CS_DELEGATE_RE.match(candidate)
                if m_del:
                    matched_kind = "delegate"
                    matched_name = m_del.group(1)
                    matched_qual = matched_name
                    end_line, _ = _find_cs_decl_end(lines, idx)
                else:
                    if "(" in candidate:
                        before_paren = candidate.split("(", 1)[0]
                        first_tok = before_paren.strip().split()[0] if before_paren.strip() else ""
                        if "=" not in before_paren and first_tok not in _CS_NON_METHOD_NAMES and first_tok != "var":
                            m_fn = _CS_METHOD_RE.match(candidate)
                            if (
                                m_fn
                                and m_fn.group(1) not in _CS_NON_METHOD_NAMES
                                and m_fn.group(1) not in _CS_MOD_NAMES
                            ):
                                end_line_cand, has_body = _find_cs_decl_end(lines, idx)
                                header_slice = " ".join(
                                    lines[j].strip() for j in range(idx, min(len(lines), idx + 4))
                                )
                                if has_body or "=>" in header_slice:
                                    matched_kind = "function"
                                    matched_name = m_fn.group(1)
                                    matched_qual = matched_name
                                    end_line = end_line_cand
                    if matched_kind is None:
                        first_tok = cand_stripped.split()[0] if cand_stripped else ""
                        if first_tok not in _CS_NON_METHOD_NAMES and first_tok != "var":
                            ml_hit = _collect_cs_multiline_header(lines, idx, candidate)
                            if ml_hit is not None:
                                m_ml, header_end_idx = ml_hit
                                end_line_cand, has_body = _find_cs_decl_end(lines, idx)
                                header_slice = " ".join(
                                    lines[j].strip() for j in range(idx, min(len(lines), header_end_idx + 2))
                                )
                                if has_body or "=>" in header_slice:
                                    matched_kind = "function"
                                    matched_name = m_ml.group(1)
                                    matched_qual = matched_name
                                    end_line = end_line_cand
                                    skip_member_until_idx = header_end_idx

        if matched_kind and matched_name and matched_qual:
            start_b, end_b = _span_for_lines(spans, lineno, end_line)
            entries.append(
                SymbolEntry(
                    name=matched_name,
                    qualname=matched_qual,
                    kind=matched_kind,
                    start_line=lineno,
                    end_line=end_line,
                    start_byte=start_b,
                    end_byte=end_b,
                    sig=_cs_header_sig(lines, idx),
                )
            )
            if push_type:
                type_stack.append((matched_qual, depth + 1, end_line))

        depth = max(0, depth + delta)

    if not entries and first_code_line is not None:
        start_b, end_b = _span_for_lines(spans, first_code_line, len(lines))
        entries.append(
            SymbolEntry(
                name="<top-level>",
                qualname="<top-level>",
                kind="top_level",
                start_line=first_code_line,
                end_line=len(lines),
                start_byte=start_b,
                end_byte=end_b,
                sig=_cs_header_sig(lines, first_code_line - 1),
            )
        )

    return entries


_CPP_NAMESPACE_RE = re.compile(r"^\s*namespace\s+([A-Za-z_][A-Za-z0-9_:]*)")
_CPP_TYPE_RE = re.compile(
    r"^\s*(?:typedef\s+)?(?:template\s*<[^>]*>\s*)?"
    r"(class|struct|union|enum(?:\s+(?:class|struct))?)\s+"
    r"(?:__attribute__\s*\(\([^)]*\)\)\s*)?"
    r"(?:alignas\s*\([^)]*\)\s*)?"
    r"([A-Za-z_][A-Za-z0-9_]*)\b"
)
_CPP_TYPEDEF_ANON_RE = re.compile(
    r"^\s*typedef\s+(struct|union|enum)\s+"
    r"(?:__attribute__\s*\(\([^)]*\)\)\s*)?"
    r"(?:alignas\s*\([^)]*\)\s*)?"
    r"(?:\{|$)"
)
_CPP_EXTERN_C_RE = re.compile(r'^\s*extern\s+"C"\s*\{')
_CPP_DTOR_RE = re.compile(r"^\s*(?:virtual\s+|inline\s+)*~([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_CPP_FUNC_RE = re.compile(
    r"^\s*(?:template\s*<[^>]*>\s*)?"
    r"(?:(?:static|inline|extern|virtual|explicit|constexpr|consteval|constinit|friend|volatile|register|unsigned|signed|const|struct|enum)\s+)*"
    r"(?:[A-Za-z_][A-Za-z0-9_:<>]*[\s\*&]+)+"
    r"([A-Za-z_][A-Za-z0-9_:~]*)\s*\("
)
_CPP_NON_FUNC_NAMES = frozenset({
    "if", "for", "while", "switch", "catch", "sizeof", "alignof", "typeof",
    "decltype", "return", "throw", "new", "delete", "else", "case", "default",
    "__attribute__", "static_assert", "assert", "typedef", "using", "namespace",
})


def _extract_cpp_symbols(text: str, spans: list[tuple[int, int]]) -> list[SymbolEntry]:
    """Extract namespaces, structs/classes/unions/enums, and C/C++ functions/methods."""
    lines = text.splitlines()
    entries: list[SymbolEntry] = []
    depth = 0
    in_block_comment = False
    # Stack of (qualname, body_depth, end_line) for enclosing namespaces/types
    scope_stack: list[tuple[str, int, int, bool]] = []  # (qualname, body_depth, end_line, is_type)

    for idx, raw_line in enumerate(lines):
        lineno = idx + 1
        while scope_stack and lineno > scope_stack[-1][2]:
            scope_stack.pop()

        code, in_block_comment = _strip_cs_line(raw_line, in_block_comment)
        delta = code.count("{") - code.count("}")
        stripped = code.strip()

        if not stripped or stripped.startswith("#"):
            depth = max(0, depth + delta)
            continue

        # Handle `extern "C" {` blocks transparently so top-level C header declarations
        # inside `#ifdef __cplusplus extern "C" { #endif` remain at scope level.
        if _CPP_EXTERN_C_RE.match(raw_line):
            ext_end, ext_has_body = _find_cs_decl_end(lines, idx)
            if ext_has_body:
                scope_stack.append((scope_stack[-1][0] if scope_stack else "", depth + 1, ext_end, False))
            depth = max(0, depth + delta)
            continue

        # Only inspect declarations at top-level or directly inside an enclosing namespace/type body
        at_scope_level = (not scope_stack and depth == 0) or (
            bool(scope_stack) and depth == scope_stack[-1][1]
        )
        if not at_scope_level:
            depth = max(0, depth + delta)
            continue

        parent_qual = scope_stack[-1][0] if scope_stack else ""
        parent_is_type = scope_stack[-1][3] if scope_stack else False
        matched_kind: str | None = None
        matched_name: str | None = None
        matched_qual: str | None = None
        push_scope = False
        push_is_type = False
        end_line = lineno

        m_ns = _CPP_NAMESPACE_RE.match(code) if not parent_is_type else None
        if m_ns:
            ns_name = m_ns.group(1)
            end_line, has_body = _find_cs_decl_end(lines, idx)
            if has_body:
                matched_kind = "namespace"
                matched_name = ns_name
                matched_qual = f"{parent_qual}::{ns_name}" if parent_qual else ns_name
                push_scope = True
                push_is_type = False
        else:
            m_anon = _CPP_TYPEDEF_ANON_RE.match(code)
            m_type = _CPP_TYPE_RE.match(code) if not m_anon else None
            if m_type:
                # Reject `__attribute__` / keywords captured via backtracking, and reject
                # functions/vars returning `struct Foo *bar(...)` so they fall through to function parsing.
                t_cand = m_type.group(2)
                after_t = code[m_type.end() :]
                before_brace = after_t.split("{", 1)[0]
                if (
                    t_cand in _CPP_NON_FUNC_NAMES
                    or re.match(r"^\s*[\*&(]", after_t)
                    or "(" in before_brace
                ):
                    m_type = None
            if m_anon:
                end_line, has_body = _find_cs_decl_end(lines, idx)
                if has_body:
                    # Extract trailing typedef alias on the closing line: `} [__attribute__((...))] MyType;`
                    tail_line = lines[end_line - 1] if 1 <= end_line <= len(lines) else ""
                    m_alias = re.search(
                        r"\}\s*(?:__attribute__\s*\(\([^)]*\)\)\s*)*([A-Za-z_][A-Za-z0-9_]*)\s*;",
                        tail_line,
                    )
                    if m_alias and m_alias.group(1) not in _CPP_NON_FUNC_NAMES:
                        t_name = m_alias.group(1)
                        matched_kind = m_anon.group(1)
                        matched_name = t_name
                        matched_qual = f"{parent_qual}::{t_name}" if parent_qual else t_name
                        push_scope = matched_kind != "enum"
                        push_is_type = True
            elif m_type:
                raw_kind = " ".join(m_type.group(1).split())
                t_name = m_type.group(2)
                # Ignore forward declarations / variable declarations like `struct Foo *ptr;`
                end_line, has_body = _find_cs_decl_end(lines, idx)
                if has_body:
                    matched_kind = raw_kind.replace(" ", "_")
                    matched_name = t_name
                    matched_qual = f"{parent_qual}::{t_name}" if parent_qual else t_name
                    push_scope = not matched_kind.startswith("enum")
                    push_is_type = True
            elif "(" in code:
                before_paren = code.split("(", 1)[0]
                if "=" not in before_paren:
                    parent_short = parent_qual.rsplit("::", 1)[-1] if parent_qual else ""
                    m_dtor = _CPP_DTOR_RE.match(code) if parent_is_type else None
                    if m_dtor:
                        matched_kind = "dtor"
                        matched_name = f"~{m_dtor.group(1)}"
                        matched_qual = f"{parent_qual}::{matched_name}" if parent_qual else matched_name
                        end_line, _ = _find_cs_decl_end(lines, idx)
                    elif parent_is_type and parent_short and re.match(
                        rf"^\s*(?:(?:explicit|inline|constexpr|virtual)\s+)*{re.escape(parent_short)}\s*\(",
                        code,
                    ):
                        matched_kind = "ctor"
                        matched_name = parent_short
                        matched_qual = f"{parent_qual}::{parent_short}"
                        end_line, _ = _find_cs_decl_end(lines, idx)
                    else:
                        m_fn = _CPP_FUNC_RE.match(code)
                        if m_fn:
                            fn_raw = m_fn.group(1)
                            fn_short = fn_raw.rsplit("::", 1)[-1]
                            if fn_short not in _CPP_NON_FUNC_NAMES and fn_raw not in _CPP_NON_FUNC_NAMES:
                                end_line, has_body = _find_cs_decl_end(lines, idx)
                                # Require brace body or header prototype/pure-virtual ending with `;`
                                matched_kind = "method" if (parent_is_type or "::" in fn_raw) else "function"
                                matched_name = fn_short
                                if "::" in fn_raw:
                                    matched_qual = f"{parent_qual}::{fn_raw}" if parent_qual else fn_raw
                                elif parent_qual:
                                    matched_qual = f"{parent_qual}::{fn_raw}"
                                else:
                                    matched_qual = fn_raw

        if matched_kind and matched_name and matched_qual:
            start_b, end_b = _span_for_lines(spans, lineno, end_line)
            entries.append(
                SymbolEntry(
                    name=matched_name,
                    qualname=matched_qual,
                    kind=matched_kind,
                    start_line=lineno,
                    end_line=end_line,
                    start_byte=start_b,
                    end_byte=end_b,
                    sig=_cs_header_sig(lines, idx),
                )
            )
            if push_scope:
                scope_stack.append((matched_qual, depth + 1, end_line, push_is_type))

        depth = max(0, depth + delta)

    return entries


def _extract_powershell_symbols(lines: list[str], spans: list[tuple[int, int]]) -> list[SymbolEntry]:
    """Extract PowerShell functions/filters/workflows (preserving Verb-Noun hyphens) and classes."""
    entries: list[SymbolEntry] = []
    for idx, line in enumerate(lines):
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        m_fn = _PS_FUNC_RE.match(line)
        m_type = _PS_TYPE_RE.match(line) if not m_fn else None
        if m_fn:
            kind, name = "function", m_fn.group(1)
        elif m_type:
            kind, name = m_type.group(1).lower(), m_type.group(2)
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


def _extract_regex_symbols(text: str, spans: list[tuple[int, int]], lang: str) -> list[SymbolEntry]:
    lines = text.splitlines()
    if lang == "markdown":
        return _extract_markdown_symbols(lines, spans)
    if lang == "csharp":
        return _extract_csharp_symbols(text, spans)
    if lang in {"c", "cpp"}:
        return _extract_cpp_symbols(text, spans)
    if lang == "powershell":
        return _extract_powershell_symbols(lines, spans)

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
        if data.get("sha256") != file_sha or data.get("parser_version") != _INDEX_PARSER_VERSION:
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
            "parser_version": _INDEX_PARSER_VERSION,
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
    idx_dir_key = str(index_dir.resolve()) if index_dir else None
    try:
        if idx_file is not None and idx_file.is_file():
            st_idx = idx_file.stat()
            idx_mtime, idx_size = st_idx.st_mtime_ns, st_idx.st_size
        else:
            idx_mtime, idx_size = 0, 0
    except OSError:
        idx_mtime, idx_size = 0, 0
    mem_key = (resolved, file_sha, _INDEX_PARSER_VERSION, idx_dir_key, idx_mtime, idx_size)

    with _MEM_INDEX_CACHE_LOCK:
        mem_hit = _MEM_INDEX_CACHE.get(mem_key)
        if mem_hit is not None:
            _MEM_INDEX_CACHE.move_to_end(mem_key)
            return replace(mem_hit, cache_hit=True)

    if idx_file is not None:
        cached = _load_cached_index(idx_file, file_sha)
        if cached is not None:
            with _MEM_INDEX_CACHE_LOCK:
                _MEM_INDEX_CACHE[mem_key] = replace(cached, cache_hit=False)
                while len(_MEM_INDEX_CACHE) > _MEM_INDEX_CACHE_MAX:
                    _MEM_INDEX_CACHE.popitem(last=False)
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
        try:
            if idx_file.is_file():
                st_idx = idx_file.stat()
                idx_mtime, idx_size = st_idx.st_mtime_ns, st_idx.st_size
            else:
                idx_mtime, idx_size = 0, 0
        except OSError:
            idx_mtime, idx_size = 0, 0
        mem_key = (resolved, file_sha, _INDEX_PARSER_VERSION, idx_dir_key, idx_mtime, idx_size)
    with _MEM_INDEX_CACHE_LOCK:
        _MEM_INDEX_CACHE[mem_key] = index
        while len(_MEM_INDEX_CACHE) > _MEM_INDEX_CACHE_MAX:
            _MEM_INDEX_CACHE.popitem(last=False)
    return index


def build_index_from_bytes(
    path: Path | str,
    raw: bytes,
    *,
    max_bytes: int = 5_000_000,
) -> FileSymbolIndex:
    """Build a FileSymbolIndex directly from in-memory bytes (e.g. `git show HEAD:<rel>`)."""
    cap = max(1024, int(max_bytes))
    if len(raw) > cap:
        raise ValueError(f"buffer exceeds {cap:,} byte symbol-index limit ({len(raw):,} B): {Path(path).name}")
    p = Path(path)
    lang = _CODE_EXT_LANG.get(p.suffix.lower(), "text")
    spans = _line_byte_spans(raw)
    text = raw.decode("utf-8", errors="replace")
    if lang == "python":
        symbols = _extract_python_symbols(text, spans)
    else:
        symbols = _extract_regex_symbols(text, spans, lang)
    return FileSymbolIndex(
        path=str(p),
        sha256=hashlib.sha256(raw).hexdigest(),
        lang=lang,
        line_count=len(spans),
        raw_bytes=len(raw),
        symbols=tuple(symbols),
        cache_hit=False,
    )


def resolve_symbol(
    index: FileSymbolIndex,
    symbol_query: str,
    *,
    filename: str = "",
) -> tuple[SymbolEntry | None, str | None]:
    """Resolve a unique symbol by exact qualname, slash name_path (``Class/method``), or short name."""
    query = normalize_name_path(symbol_query)
    exact_qual = [s for s in index.symbols if s.qualname == query]
    suffix_qual = (
        [s for s in index.symbols if s.qualname.endswith("." + query)]
        if (not exact_qual and "." in query)
        else []
    )
    matches = exact_qual or suffix_qual or [s for s in index.symbols if s.name == query]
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
    offset: int = 0,
    limit: int | None = None,
    hint_style: str = "cli",
    display_path: str | None = None,
    depth: int | None = None,
    symbol_prefix: str | None = None,
    include_info: bool = False,
) -> tuple[int, str, int, int, bool]:
    """Render compact tabular symbol outline for path with optional depth, prefix, contract doc, and pagination."""
    if not path.is_file():
        msg = f"frostbyte read: file not found: {path}"
        return 1, msg, 0, len(msg.encode("utf-8")), False

    try:
        index = get_or_build_index(path, index_dir=index_dir)
    except (OSError, ValueError) as exc:
        msg = f"frostbyte read: {exc}"
        return 1, msg, 0, len(msg.encode("utf-8")), False
    cache_label = "hit" if index.cache_hit else "miss"
    all_syms = list(index.symbols)
    child_counts: dict[str, int] = {}
    for s in all_syms:
        if "." in s.qualname:
            anc = s.qualname
            while "." in anc:
                anc = anc.rsplit(".", 1)[0]
                child_counts[anc] = child_counts.get(anc, 0) + 1

    base_depth = 0
    scope_tag = ""
    norm_prefix = normalize_name_path(symbol_prefix or "")
    if norm_prefix:
        root_sym, sym_err = resolve_symbol(index, norm_prefix, filename=path.name)
        if root_sym is None:
            msg = sym_err or f"frostbyte read: symbol '{symbol_prefix}' not found in {path.name}."
            return 1, msg, index.raw_bytes, len(msg.encode("utf-8")), index.cache_hit
        pref_q = root_sym.qualname
        base_depth = pref_q.count(".")
        all_syms = [
            s
            for s in all_syms
            if s.qualname == pref_q
            or s.qualname.startswith(pref_q + ".")
            or (s.start_line > root_sym.start_line and s.end_line <= root_sym.end_line)
        ]
        scope_tag = f", scope={pref_q}"

    depth_tag = ""
    if depth is not None:
        max_rel_depth = max(0, int(depth))
        all_syms = [s for s in all_syms if max(0, s.qualname.count(".") - base_depth) <= max_rel_depth]
        depth_tag = f", depth={max_rel_depth}"

    total_syms = len(all_syms)
    header = (
        f"[frostbyte outline: {path.name} ({index.lang}, {index.line_count} lines, "
        f"{total_syms} symbols{scope_tag}{depth_tag}, cache={cache_label})]"
    )
    if not all_syms:
        label_path = display_path or str(path)
        if hint_style == "mcp":
            no_sym_hint = (
                f'(no symbols detected; use `fb_read_slices(requests=[{{"path": {json.dumps(label_path)}, '
                f'"start_line": 1, "end_line": 120}}])`)'
            )
        else:
            no_sym_hint = (
                f'(no symbols detected; use `frostbyte read "{path}"` for condensed summary/#TABLE '
                f'or `frostbyte read "{path}" --start 1 --end 120`)'
            )
        body = f"{header}\n{no_sym_hint}"
        out_bytes = len(body.encode("utf-8"))
        return 0, body, index.raw_bytes, out_bytes, index.cache_hit

    start_idx = max(0, int(offset or 0))
    if start_idx >= total_syms:
        body = f"{header}\n(offset {start_idx} past end of {total_syms} symbols)"
        return 0, body, index.raw_bytes, len(body.encode("utf-8")), index.cache_hit

    end_cap = total_syms
    if limit is not None and int(limit) > 0:
        end_cap = min(total_syms, start_idx + int(limit))

    budget = max(512, max_bytes)
    footer_reserve = 112
    window_syms = tuple(all_syms[start_idx:end_cap])
    doc_map = extract_symbol_docstrings(path, window_syms) if include_info else {}

    # Choose the richest row format that fits all symbols in the window within budget:
    # 1) sigs (signatures_only=True): kind|qualname|lines|sig (full untruncated signature)
    # 2) compact (default outline): kind|qualname|lines|sig (concise sig<=64 chars, no byte-offset noise)
    # 3) minimal: kind|qualname|lines when compact exceeds budget so 1 call suffices.
    mode = "sigs" if signatures_only else "compact"
    sig_trim = 0 if signatures_only else 64
    if not signatures_only and window_syms:
        compact_default_est = sum(
            len(
                f"{s.kind}|{s.qualname}|{s.start_line}-{s.end_line}|"
                f"{s.sig if len(s.sig) <= sig_trim else (s.sig[: max(12, sig_trim - 1)] + '…')}\n".encode("utf-8")
            )
            for s in window_syms
        )
        avail_rows = budget - len((header + "\nkind|qualname|lines|sig\n").encode("utf-8")) - footer_reserve
        if compact_default_est > avail_rows:
            compact_min_est = sum(
                len(f"{s.kind}|{s.qualname}|{s.start_line}-{s.end_line}|\n".encode("utf-8"))
                for s in window_syms
            )
            per_sig = (avail_rows - compact_min_est) // max(1, len(window_syms))
            if per_sig >= 24:
                mode = "compact"
                sig_trim = min(64, per_sig - 1)
            else:
                mode = "minimal"

    if mode in {"sigs", "compact"}:
        col_header = "kind|qualname|lines|sig|doc" if include_info else "kind|qualname|lines|sig"
    else:
        col_header = "kind|qualname|lines|doc" if include_info else "kind|qualname|lines"

    def _render_row(sym: SymbolEntry) -> str:
        child_sfx = ""
        if depth is not None and max(0, sym.qualname.count(".") - base_depth) == max(0, int(depth)):
            c_cnt = child_counts.get(sym.qualname, 0)
            if c_cnt > 0:
                child_sfx = f" [{c_cnt} children]"
        doc_sfx = f"|{doc_map.get((sym.qualname, sym.start_line), '')}" if include_info else ""
        if mode == "sigs":
            return f"{sym.kind}|{sym.qualname}{child_sfx}|{sym.start_line}-{sym.end_line}|{sym.sig}{doc_sfx}"
        if mode == "compact":
            sig_str = sym.sig if len(sym.sig) <= sig_trim else (sym.sig[: max(12, sig_trim - 1)] + "…")
            return f"{sym.kind}|{sym.qualname}{child_sfx}|{sym.start_line}-{sym.end_line}|{sig_str}{doc_sfx}"
        return f"{sym.kind}|{sym.qualname}{child_sfx}|{sym.start_line}-{sym.end_line}{doc_sfx}"

    rows = [header, col_header]
    running = sum(len((r + "\n").encode("utf-8")) for r in rows)
    shown_count = 0
    is_tail_to_end = end_cap == total_syms
    orphan_grace = min(256, budget // 16)
    for idx_in_win, sym in enumerate(window_syms):
        row = _render_row(sym)
        row_bytes = len((row + "\n").encode("utf-8"))
        if shown_count > 0 and running + row_bytes > budget - footer_reserve:
            # Avoid splitting off a tiny 1-4 symbol orphan tail (e.g., 143/144 +1 more)
            # when finishing the list eliminates the continuation footer.
            rem_syms = window_syms[idx_in_win:]
            if is_tail_to_end and len(rem_syms) <= 4:
                rem_rows = [_render_row(s) for s in rem_syms]
                rem_bytes = sum(len((r + "\n").encode("utf-8")) for r in rem_rows)
                end_footer_bytes = 56 if start_idx > 0 else 0
                if running + rem_bytes + end_footer_bytes <= budget + orphan_grace:
                    rows.extend(rem_rows)
                    running += rem_bytes
                    shown_count += len(rem_rows)
            break
        rows.append(row)
        running += row_bytes
        shown_count += 1

    shown_end = start_idx + shown_count
    remaining = total_syms - shown_end
    if remaining > 0:
        rows.append(
            f"… showing symbols {start_idx + 1}-{shown_end} of {total_syms} "
            f"(+{remaining} more; pass offset={shown_end} to continue)"
        )
    elif start_idx > 0:
        rows.append(f"… showing symbols {start_idx + 1}-{shown_end} of {total_syms}")

    body = "\n".join(rows)
    return 0, body, index.raw_bytes, len(body.encode("utf-8")), index.cache_hit


def _format_symbol_signatures(
    path: Path,
    index: FileSymbolIndex,
    sym: SymbolEntry,
    *,
    max_bytes: int | None = None,
    hint_style: str = "cli",
    include_info: bool = False,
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
    doc_map = extract_symbol_docstrings(path, entries) if include_info else {}
    cache_label = "hit" if index.cache_hit else "miss"
    header = (
        f"[frostbyte signatures: {sym.qualname} L{sym.start_line}-L{sym.end_line} "
        f"({len(entries)} symbols, {index.raw_bytes} file bytes, cache={cache_label})]"
    )
    rows = [header, "kind|qualname|lines|sig|doc" if include_info else "kind|qualname|lines|sig"]
    budget = max(512, max_bytes) if max_bytes and max_bytes > 0 else None
    running = sum(len((r + "\n").encode("utf-8")) for r in rows)
    omitted = 0
    for entry in entries:
        doc_sfx = f"|{doc_map.get((entry.qualname, entry.start_line), '')}" if include_info else ""
        row = f"{entry.kind}|{entry.qualname}|{entry.start_line}-{entry.end_line}|{entry.sig}{doc_sfx}"
        row_bytes = len((row + "\n").encode("utf-8"))
        if budget is not None and len(rows) > 2 and running + row_bytes > budget - 56:
            omitted += 1
            continue
        rows.append(row)
        running += row_bytes
    if omitted:
        mb_flag = "max_bytes" if hint_style == "mcp" else "--max-bytes"
        rows.append(f"… +{omitted} more child symbols omitted (increase {mb_flag})")
    body = "\n".join(rows)
    return 0, body, index.raw_bytes, len(body.encode("utf-8")), index.cache_hit


def extract_symbol(
    path: Path,
    symbol_query: str,
    *,
    index_dir: Path | None = None,
    max_bytes: int | None = None,
    signatures_only: bool = False,
    include_info: bool = False,
    hint_style: str = "cli",
    display_path: str | None = None,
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
        return _format_symbol_signatures(
            path,
            index,
            sym,
            max_bytes=max_bytes,
            hint_style=hint_style,
            include_info=include_info,
        )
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
    label_path = display_path or str(path)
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
        if hint_style == "mcp":
            extra = f" (+{len(children) - 6} more; pass outline=true)" if len(children) > 6 else ""
            child_note = f'\n… child symbols (pass symbol="<qualname>"): {preview}{extra}'
        else:
            extra = f" (+{len(children) - 6} more; use --outline)" if len(children) > 6 else ""
            child_note = f"\n… child symbols (use --symbol <qualname>): {preview}{extra}"

    def _build_trunc_footer(kept_b: int, n_start: int, n_end: int, full_b: int) -> str:
        if hint_style == "mcp":
            next_call = (
                f'fb_read_slices(requests=[{{"path": {json.dumps(label_path)}, '
                f'"start_line": {n_start}, "end_line": {n_end}}}])'
            )
            mb_part = f" or `max_bytes={full_b}`" if full_b <= 32768 else ""
            return f"\n… [truncated {sym_bytes}→{kept_b} bytes; next: `{next_call}`{mb_part}]{child_note}"
        return (
            f'\n… [truncated {sym_bytes}→{kept_b} bytes; next: `frostbyte read "{path}" --start {n_start} --end {n_end}` or `--max-bytes {full_b}`]'
            f"{child_note}"
        )

    header_probe = (
        f"[frostbyte symbol: {sym.qualname} L{sym.start_line}-L{sym.end_line} of L{sym.start_line}-L{sym.end_line} "
        f"({sym_bytes}/{sym_bytes} sym bytes, {index.raw_bytes} file bytes, ~999999 tokens saved, cache={cache_label})]"
    )
    footer_probe = _build_trunc_footer(sym_bytes, sym.end_line, sym.end_line, full_out_bytes)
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
    footer = _build_trunc_footer(kept_bytes, next_start, next_end, full_out_bytes)
    est_saved = max(0, (index.raw_bytes - (kept_bytes + len(header_probe.encode("utf-8")) + len(footer.encode("utf-8")))) // 4)
    header = (
        f"[frostbyte symbol: {sym.qualname} L{sym.start_line}-L{shown_end} of L{sym.start_line}-L{sym.end_line} "
        f"({kept_bytes}/{sym_bytes} sym bytes, {index.raw_bytes} file bytes, ~{est_saved} tokens saved, cache={cache_label})]"
    )
    body = f"{header}\n{kept_snippet}{footer}"
    return 0, body, index.raw_bytes, len(body.encode("utf-8")), index.cache_hit
