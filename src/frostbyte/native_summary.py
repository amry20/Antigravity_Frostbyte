"""Recognize complete native continuity blocks outside quoted source text."""

import re


_FENCE = re.compile(r"^[ \t]*(?P<run>`{3,}|~{3,})(?P<rest>.*)$")
_SUMMARY = re.compile(r"</?CONTEXT_SUMMARY>", re.IGNORECASE)


def find_native_block(text: str, header: re.Pattern[str], footer: str) -> int:
    """Return a complete block's offset, not an example header inside prose."""
    if not text or footer not in text:
        return -1
    offset = 0
    candidate = -1
    fence = ""
    summary = False
    for line in text.splitlines(keepends=True):
        plain = line.rstrip("\r\n")
        match = _FENCE.match(plain)
        if match:
            run = match["run"]
            if not fence:
                fence = run
            elif run[0] == fence[0] and len(run) >= len(fence) and not match["rest"].strip():
                fence = ""
        elif not fence:
            for tag in _SUMMARY.finditer(plain):
                summary = not tag[0].startswith("</")
            if not summary:
                if header.fullmatch(plain):
                    candidate = offset
                elif plain == footer and candidate >= 0:
                    return candidate
        offset += len(line)
    return -1
