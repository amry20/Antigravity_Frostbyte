"""Recognize complete native continuity blocks outside quoted source text."""

import re


_FENCE = re.compile(r"^[ \t]*(?P<run>`{3,}|~{3,})(?P<rest>.*)$")
_SUMMARY_OPEN = re.compile(r"^\s*<CONTEXT_SUMMARY>\s*$", re.IGNORECASE)
_SUMMARY_CLOSE = re.compile(r"^\s*</CONTEXT_SUMMARY>\s*$", re.IGNORECASE)


def escape_native_footer_lines(body: str, footer: str) -> str:
    """Indent any body line equal to ``footer`` so a rendered block never closes early."""
    if not body or footer not in body:
        return body
    out: list[str] = []
    for line in body.splitlines(keepends=True):
        if line.rstrip("\r\n") == footer:
            out.append("  " + line)
        else:
            out.append(line)
    return "".join(out)


def find_native_block_span(text: str, header: re.Pattern[str], footer: str) -> tuple[int, int] | None:
    """Return ``(start, end)`` of a complete injected block outside summary text and code fences.

    Once a real top-level block header is entered, body content (including inline
    ``<CONTEXT_SUMMARY>`` prose mentions or truncated/nested markdown fences inside
    tail turns) cannot hijack parser state before the matching footer line.
    """
    if not text or footer not in text:
        return None
    offset = 0
    candidate = -1
    fence = ""
    summary = False
    for line in text.splitlines(keepends=True):
        plain = line.rstrip("\r\n")
        if candidate >= 0:
            if plain == footer:
                return (candidate, offset + len(line))
            offset += len(line)
            continue
        match = _FENCE.match(plain)
        if match:
            run = match["run"]
            if not fence:
                fence = run
            elif run[0] == fence[0] and len(run) >= len(fence) and not match["rest"].strip():
                fence = ""
        elif not fence:
            if _SUMMARY_OPEN.fullmatch(plain):
                summary = True
            elif _SUMMARY_CLOSE.fullmatch(plain):
                summary = False
            elif not summary and header.fullmatch(plain):
                candidate = offset
        offset += len(line)
    return None


def find_native_block(text: str, header: re.Pattern[str], footer: str) -> int:
    """Return a complete block's offset, not an example header inside prose."""
    span = find_native_block_span(text, header, footer)
    return span[0] if span is not None else -1
