"""Recognize complete native continuity blocks outside quoted source text."""

import re


_FENCE = re.compile(r"^[ \t]*(?P<run>`{3,}|~{3,})(?P<rest>.*)$")
_SUMMARY_OPEN = re.compile(r"^\s*<CONTEXT_SUMMARY>\s*$", re.IGNORECASE)
_SUMMARY_CLOSE = re.compile(r"^\s*</CONTEXT_SUMMARY>\s*$", re.IGNORECASE)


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
