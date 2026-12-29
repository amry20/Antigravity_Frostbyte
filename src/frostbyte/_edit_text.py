"""Encoding and syntax rules shared by source editors (no editor imports)."""

from __future__ import annotations

import io
import json
import re
import tokenize
from pathlib import Path

BOM = "\ufeff"
PYTHON_SOURCE_SUFFIXES = frozenset({".py", ".pyi", ".pyw"})
_JSON_STRING = re.compile(r'"(?:[^"\\\x00-\x1f]|\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))*"')


def split_bom(text: str) -> tuple[str, str]:
    """Separate only the file's first encoding marker, not any content."""
    if text.startswith(BOM):
        return BOM, text[1:]
    return "", text


def _literal_bom_offsets(body: str, suffix: str) -> set[int]:
    if suffix == ".json":
        return {
            match.start() + i for match in _JSON_STRING.finditer(body)
            for i, char in enumerate(match.group()) if char == BOM
        }
    if suffix not in PYTHON_SOURCE_SUFFIXES:
        return set()

    starts = [0, *(match.end() for match in re.finditer("\n", body))]
    offsets: set[int] = set()
    try:
        for token in tokenize.generate_tokens(io.StringIO(body).readline):
            if token.type in {tokenize.STRING, tokenize.COMMENT} or tokenize.tok_name[token.type] == "FSTRING_MIDDLE":
                if BOM in token.string:
                    start = starts[token.start[0] - 1] + token.start[1]
                    offsets.update(start + i for i, char in enumerate(token.string) if char == BOM)
    except (tokenize.TokenError, SyntaxError):
        # On already-invalid source, retain literal offsets seen before the failure.
        pass
    return offsets


def without_payload_bom(replacement: str) -> str:
    """Remove one marker from a standalone payload; do not hide invalid doubles."""
    return replacement if replacement.startswith(BOM * 2) else replacement.removeprefix(BOM)


def replacement_at(body: str, index: int, replacement: str, suffix: str, *, end: int) -> str:
    """Treat one leading payload BOM as metadata at a matched line boundary."""
    if not replacement.startswith(BOM) or (index and body[index - 1] not in "\r\n"):
        return replacement
    if suffix in PYTHON_SOURCE_SUFFIXES or suffix == ".json":
        candidate = body[:index] + replacement + body[end:]
        if index in _literal_bom_offsets(candidate, suffix):
            return replacement
    return without_payload_bom(replacement)


def bom_error(path: Path, text: str) -> SyntaxError | None:
    """Reject encoding markers in source, without banning literal U+FEFF."""
    suffix = path.suffix.lower()
    if suffix not in PYTHON_SOURCE_SUFFIXES and suffix != ".json":
        return None
    _, body = split_bom(text)
    if BOM not in body:
        return None
    literal_offsets = _literal_bom_offsets(body, suffix)
    for match in re.finditer(BOM, body):
        index = match.start()
        if index not in literal_offsets:
            line = body.count("\n", 0, index) + 1
            column = index - body.rfind("\n", 0, index)
            return SyntaxError("unexpected UTF-8 BOM outside a string or comment", (str(path), line, column, None))
    return None


def syntax_error(path: Path, text: str) -> SyntaxError | json.JSONDecodeError | None:
    err = bom_error(path, text)
    if err is not None:
        return err
    body = text.removeprefix(BOM)
    suffix = path.suffix.lower()
    try:
        if suffix in PYTHON_SOURCE_SUFFIXES:
            compile(body, str(path), "exec", dont_inherit=True)
        elif suffix == ".json":
            json.loads(body)
    except (SyntaxError, json.JSONDecodeError) as exc:
        return exc
    return None
