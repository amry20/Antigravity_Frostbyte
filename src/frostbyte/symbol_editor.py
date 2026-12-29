"""Targeted symbol-level code editor with AST syntax verification."""

from __future__ import annotations

import difflib
import hashlib
from pathlib import Path

from ._edit_text import replacement_at, split_bom, syntax_error, without_payload_bom
from .symbol_reader import _CODE_EXT_LANG, get_or_build_index, resolve_symbol


def _detect_newline(raw: bytes) -> str:
    if b"\r\n" in raw:
        return "\r\n"
    return "\n"


def _normalize_nl(text: str, nl: str) -> str:
    lf = text.replace("\r\n", "\n").replace("\r", "\n")
    if nl == "\r\n":
        return lf.replace("\n", "\r\n")
    return lf


def edit_symbol(
    path: Path,
    symbol_query: str,
    *,
    content: str | None = None,
    target: str | None = None,
    replacement: str | None = None,
    replace_all: bool = False,
    dry_run: bool = False,
    show_diff: bool = False,
    index_dir: Path | None = None,
) -> tuple[int, str, int, int]:
    """Edit a single symbol in place (full replacement or scoped target/replacement).

    Returns (exit_code, message, raw_bytes, out_bytes).
    """
    if not path.is_file():
        msg = f"frostbyte edit: file not found: {path}"
        return 1, msg, 0, len(msg.encode("utf-8"))

    if content is None and target is None:
        msg = "frostbyte edit: provide --content/--file/--stdin or --target with --replacement"
        return 2, msg, 0, len(msg.encode("utf-8"))

    if content is not None and target is not None:
        msg = "frostbyte edit: cannot combine full --content replacement with --target"
        return 2, msg, 0, len(msg.encode("utf-8"))

    if target is not None and replacement is None:
        msg = "frostbyte edit: --target requires --replacement"
        return 2, msg, 0, len(msg.encode("utf-8"))

    raw = path.read_bytes()
    raw_bytes = len(raw)
    index = get_or_build_index(path, index_dir=index_dir)
    sym, err_msg = resolve_symbol(index, symbol_query, filename=path.name)
    if sym is None:
        msg = (err_msg or f"frostbyte edit: symbol '{symbol_query}' not found in {path.name}.").replace(
            "frostbyte read:", "frostbyte edit:"
        )
        return 1, msg, raw_bytes, len(msg.encode("utf-8"))

    nl = _detect_newline(raw)
    old_span_bytes = raw[sym.start_byte : sym.end_byte]
    old_span_text = old_span_bytes.decode("utf-8", errors="replace")
    bom, old_span_text = split_bom(old_span_text) if sym.start_byte == 0 else ("", old_span_text)
    body_start = sym.start_byte + len(bom.encode("utf-8"))
    old_span_lf = old_span_text.replace("\r\n", "\n").replace("\r", "\n")

    if target is not None:
        target_lf = (target.removeprefix(bom) if bom else target).replace("\r\n", "\n").replace("\r", "\n")
        repl_lf = (replacement or "").replace("\r\n", "\n").replace("\r", "\n")
        if not target_lf:
            msg = "frostbyte edit: --target cannot be empty"
            return 2, msg, raw_bytes, len(msg.encode("utf-8"))
        count = old_span_lf.count(target_lf)
        if count == 0:
            msg = (
                f"frostbyte edit: target not found inside symbol {sym.qualname} "
                f"(L{sym.start_line}-L{sym.end_line})"
            )
            return 1, msg, raw_bytes, len(msg.encode("utf-8"))
        if count > 1 and not replace_all:
            msg = (
                f"frostbyte edit: target matched {count} times inside {sym.qualname} "
                f"(L{sym.start_line}-L{sym.end_line}); refine --target or pass --all"
            )
            return 1, msg, raw_bytes, len(msg.encode("utf-8"))
        parts = old_span_lf.split(target_lf, -1 if replace_all else 1)
        chunks = [parts[0]]
        offset = len(parts[0])
        for part in parts[1:]:
            replacement_text = replacement_at(
                old_span_lf, offset, repl_lf, path.suffix.lower(), end=offset + len(target_lf),
            )
            chunks.extend((replacement_text, part))
            offset += len(target_lf) + len(part)
        new_span_lf = "".join(chunks)
    else:
        new_span_lf = without_payload_bom(content or "").replace("\r\n", "\n").replace("\r", "\n")

    # Preserve line-ending boundary cleanly so following code never merges onto last line
    orig_had_trailing_nl = old_span_lf.endswith("\n")
    must_end_nl = orig_had_trailing_nl or sym.end_byte < raw_bytes
    if must_end_nl and new_span_lf and not new_span_lf.endswith("\n"):
        new_span_lf += "\n"
    elif not must_end_nl and new_span_lf.endswith("\n"):
        new_span_lf = new_span_lf.rstrip("\n")

    new_span_bytes = _normalize_nl(new_span_lf, nl).encode("utf-8")
    new_raw = raw[:body_start] + new_span_bytes + raw[sym.end_byte :]
    new_text = new_raw.decode("utf-8", errors="replace")

    lang = _CODE_EXT_LANG.get(path.suffix.lower(), index.lang)
    if lang == "python":
        error = syntax_error(path, new_text)
        if error is not None:
            msg = f"frostbyte edit: syntax error after edit ({error.msg} at line {error.lineno}, col {error.offset}); file untouched"
            return 1, msg, raw_bytes, len(msg.encode("utf-8"))

    old_lines = max(1, sym.end_line - sym.start_line + 1)
    new_lines = len(new_span_lf.splitlines())
    new_end_line = sym.start_line + max(0, new_lines - 1)
    line_delta = new_lines - old_lines
    delta_str = f"+{line_delta}" if line_delta > 0 else str(line_delta)
    new_sha = hashlib.sha256(new_raw).hexdigest()[:8]

    if not dry_run:
        path.write_bytes(new_raw)
        if index_dir is not None:
            get_or_build_index(path, index_dir=index_dir)

    mode_tag = " (dry-run)" if dry_run else ""
    header = (
        f"[frostbyte edit: {path.name}::{sym.qualname} "
        f"L{sym.start_line}-L{sym.end_line} -> L{sym.start_line}-L{new_end_line} "
        f"({delta_str} lines, sha256:{new_sha}){mode_tag}]"
    )
    if show_diff or dry_run:
        diff_lines = list(
            difflib.unified_diff(
                old_span_lf.splitlines(),
                new_span_lf.splitlines(),
                fromfile=f"a/{path.name}:{sym.qualname}",
                tofile=f"b/{path.name}:{sym.qualname}",
                lineterm="",
                n=2,
            )
        )
        if diff_lines:
            capped = diff_lines[:40]
            extra = f"\n… +{len(diff_lines) - 40} more diff lines" if len(diff_lines) > 40 else ""
            header = f"{header}\n" + "\n".join(capped) + extra

    return 0, header, raw_bytes, len(header.encode("utf-8"))
