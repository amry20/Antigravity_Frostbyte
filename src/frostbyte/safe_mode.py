"""Safe-mode detector for credentials, PEM blocks, stack traces, and SQL DDL."""

from __future__ import annotations

import re
from dataclasses import dataclass

_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 _-]+-----",
    re.MULTILINE,
)

_CRED_KV_RE = re.compile(
    r"(?im)^\s*(?:export\s+)?"
    r"(?:password|passwd|pwd|secret|secret_key|api_?key|access_?key|private_?key|"
    r"auth_?token|access_?token|refresh_?token|bearer_?token|client_secret|"
    r"db_password|database_url|connection_string|dsn)\s*"
    r"[:=]\s*['\"]?([^\s'\",;]{6,})['\"]?"
)

_CRED_PREFIX_RE = re.compile(
    r"(?:\bBearer\s+[A-Za-z0-9\-._~+/]+=*|\bsk-[A-Za-z0-9]{16,}|\bghp_[A-Za-z0-9]{20,}|\bAKIA[0-9A-Z]{16}\b)"
)

_PLACEHOLDER_VALUES = frozenset(
    {
        "changeme",
        "replace_me",
        "your_key_here",
        "your-api-key",
        "<redacted>",
        "redacted",
        "******",
        "********",
        "example",
        "null",
        "none",
        "false",
        "true",
        "undefined",
    }
)

_PY_TRACE_RE = re.compile(r"^Traceback \(most recent call last\):", re.MULTILINE)
_RUST_TRACE_RE = re.compile(r"(?:panicked at\b|stack backtrace:)", re.MULTILINE)
_GO_TRACE_RE = re.compile(r"^goroutine \d+ \[running\]:", re.MULTILINE)
_DOTNET_TRACE_RE = re.compile(
    r"(?:^Unhandled exception\.?[ \t]*\S+|^[ \t]*(?:System|Microsoft)\.[A-Za-z0-9_.]*Exception:\s+\S)",
    re.MULTILINE,
)
_AT_FRAME_RE = re.compile(
    r"^[ \t]+at[ \t]+\S[^\n]{0,340}(?::line[ \t]+\d+|:\d+(?::\d+)?|\([A-Za-z0-9_.$]+\.(?:java|kt|scala|cs|fs):\d+\))\)?[ \t]*$",
    re.MULTILINE,
)

_SQL_DDL_RE = re.compile(
    r"(?im)^\s*(?:CREATE\s+(?:UNIQUE\s+)?(?:TABLE|INDEX|VIEW|FUNCTION|TRIGGER)|"
    r"ALTER\s+TABLE|DROP\s+(?:TABLE|INDEX|VIEW))\b"
)


@dataclass(frozen=True)
class SafeModeMatch:
    """Result of scanning output for sensitive or debug-critical content."""

    matched: bool
    reasons: tuple[str, ...]
    has_secrets: bool


def _has_real_credential(text: str) -> bool:
    if _CRED_PREFIX_RE.search(text):
        return True
    for match in _CRED_KV_RE.finditer(text):
        val = match.group(1).strip().lower()
        if not val or val in _PLACEHOLDER_VALUES:
            continue
        if set(val) <= {"*", "x", "."}:
            continue
        return True
    return False


def _has_two_at_frames(text: str) -> bool:
    hits = 0
    for _ in _AT_FRAME_RE.finditer(text):
        hits += 1
        if hits >= 2:
            return True
    return False


def detect_safe_mode(text: str) -> SafeModeMatch:
    """Detect PEM blocks, credentials, stack traces, or SQL DDL migrations."""
    if not text:
        return SafeModeMatch(matched=False, reasons=(), has_secrets=False)

    reasons: list[str] = []
    has_secrets = False

    if _PEM_RE.search(text):
        reasons.append("pem")
        has_secrets = True

    if _has_real_credential(text):
        reasons.append("credentials")
        has_secrets = True

    if (
        _PY_TRACE_RE.search(text)
        or _RUST_TRACE_RE.search(text)
        or _GO_TRACE_RE.search(text)
        or _DOTNET_TRACE_RE.search(text)
        or _has_two_at_frames(text)
    ):
        reasons.append("stack_trace")

    if _SQL_DDL_RE.search(text):
        reasons.append("sql_ddl")

    return SafeModeMatch(
        matched=bool(reasons),
        reasons=tuple(reasons),
        has_secrets=has_secrets,
    )


def safe_mode_signal_indices(lines: list[str], *, context_lines: int = 2) -> list[int]:
    """Return sorted line indices matching safe-mode patterns (plus small surrounding context)."""
    n = len(lines)
    if n == 0:
        return []
    hits: set[int] = set()
    for idx, line in enumerate(lines):
        if (
            _PEM_RE.search(line)
            or _CRED_PREFIX_RE.search(line)
            or _CRED_KV_RE.search(line)
            or _PY_TRACE_RE.search(line)
            or _RUST_TRACE_RE.search(line)
            or _GO_TRACE_RE.search(line)
            or _DOTNET_TRACE_RE.search(line)
            or _AT_FRAME_RE.match(line)
            or _SQL_DDL_RE.search(line)
        ):
            for c in range(max(0, idx - context_lines), min(n, idx + context_lines + 1)):
                hits.add(c)
            if len(hits) >= 200:
                break
    return sorted(hits)
