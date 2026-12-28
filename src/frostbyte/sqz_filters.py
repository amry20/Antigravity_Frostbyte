"""Deterministic pre-injection filters & honest cached-cost accounting inspired by sqz.

Provides:
- 16-token net-win gate (``MIN_NET_WIN_BYTES = 64``) so short outputs never pay
  compression-marker overhead without a real net win.
- Strict aligned-column CLI table compactor (``ps``, ``netstat``, ``kubectl get``,
  ``docker ps``, DB CLI output) that collapses padding runs to 2 spaces while
  strictly skipping indented code, YAML, JSON, diffs, and Markdown.
- Lossless JSON bookkeeping stripper that drops ``null``, empty containers/strings,
  and noisy telemetry keys (``trace_id``, ``request_id``, ``etag``, ``__v``, etc.)
  at any depth while preserving all domain/error payloads.
- Prompt-cached dollar savings estimator (``cache_write_mult`` + ``reread_turns * cache_read_mult``).
"""

from __future__ import annotations

import json
import re
from typing import Any

MIN_NET_WIN_BYTES = 64  # ~16 tokens at 4 bytes/token
QUICK_RERUN_WINDOW_SEC = 120.0

_PAD_RUN_RE = re.compile(r" {3,}")
_CODE_OR_DIFF_LINE_RE = re.compile(
    r"^(?:diff --git |@@ |--- a/|\+\+\+ b/|def |class |import |from |return |if |for |while |"
    r"function |const |let |var |package |func |struct |enum |pub |fn |#include|//|/\*|\* )"
)
_YAML_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]+:\s*(?:\S.*)?$")

_JSON_BOOKKEEPING_KEYS = frozenset(
    {
        "trace_id",
        "traceid",
        "request_id",
        "requestid",
        "x_request_id",
        "x-request-id",
        "correlation_id",
        "correlationid",
        "debug_info",
        "debuginfo",
        "__v",
        "etag",
        "internal_id",
    }
)

# Never drop keys that indicate errors/status even if empty
_JSON_PROTECTED_KEYS = frozenset(
    {
        "error",
        "errors",
        "message",
        "status",
        "code",
        "exit_code",
        "returncode",
        "stderr",
        "stdout",
        "ok",
        "success",
        "failed",
        "passed",
    }
)


def meets_net_win_gate(
    raw_bytes: int,
    out_bytes: int,
    *,
    min_save_bytes: int = MIN_NET_WIN_BYTES,
) -> bool:
    """Return True only if compression saves at least ``min_save_bytes`` (~16 tokens)."""
    return (int(raw_bytes) - int(out_bytes)) >= max(1, int(min_save_bytes))


def compact_aligned_table(
    text: str,
    *,
    min_save_bytes: int = MIN_NET_WIN_BYTES,
) -> tuple[str, bool]:
    """Collapse column-padding runs (3+ spaces -> 2 spaces) in aligned CLI tables.

    Strictly skips indented code, YAML, JSON, diffs, and prose so source code or
    structured configs are never mangled.
    """
    if not text or len(text) < 160:
        return text, False
    stripped_head = text.lstrip()
    if stripped_head.startswith(("{", "[", "<", "diff --git ", "--- ")):
        return text, False

    lines = text.splitlines()
    non_empty = [ln for ln in lines if ln.strip()]
    if len(non_empty) < 3:
        return text, False

    indented = 0
    code_or_yaml = 0
    multi_col = 0
    for ln in non_empty:
        if ln.startswith(("\t", "  ")):
            indented += 1
        s = ln.lstrip()
        if _CODE_OR_DIFF_LINE_RE.match(s) or (len(s) < 100 and _YAML_KEY_RE.match(s) and "   " not in ln):
            code_or_yaml += 1
        # Must have at least 2 separate padding runs (3+ columns) or 1 wide run (>=5 spaces)
        runs = _PAD_RUN_RE.findall(ln.strip())
        if len(runs) >= 2 or (len(runs) == 1 and len(runs[0]) >= 5):
            multi_col += 1

    total = len(non_empty)
    if (indented / total) >= 0.25:
        return text, False
    if (code_or_yaml / total) >= 0.20:
        return text, False
    if (multi_col / total) < 0.60:
        return text, False

    out_lines: list[str] = []
    for ln in lines:
        if not ln.strip():
            out_lines.append("")
            continue
        # Preserve single leading space if any, collapse internal 3+ spaces to 2 spaces
        lead_len = len(ln) - len(ln.lstrip(" "))
        lead = " " * min(lead_len, 1)
        body = _PAD_RUN_RE.sub("  ", ln.strip())
        out_lines.append(lead + body)

    compacted = "\n".join(out_lines)
    if text.endswith("\n"):
        compacted += "\n"

    raw_b = len(text.encode("utf-8", errors="replace"))
    out_b = len(compacted.encode("utf-8", errors="replace"))
    if not meets_net_win_gate(raw_b, out_b, min_save_bytes=min_save_bytes):
        return text, False
    return compacted, True


def _strip_json_node(node: Any) -> Any:
    if isinstance(node, dict):
        cleaned: dict[str, Any] = {}
        for k, v in node.items():
            kl = str(k).strip().lower()
            if kl in _JSON_BOOKKEEPING_KEYS:
                continue
            cv = _strip_json_node(v)
            if kl not in _JSON_PROTECTED_KEYS:
                if cv is None or cv == "" or cv == [] or cv == {}:
                    continue
            cleaned[k] = cv
        return cleaned
    if isinstance(node, list):
        return [_strip_json_node(item) for item in node]
    return node


def compact_json_bookkeeping(
    text: str,
    *,
    min_save_bytes: int = MIN_NET_WIN_BYTES,
) -> tuple[str, bool]:
    """Strip nulls, empty fields, and telemetry bookkeeping keys from valid JSON payloads."""
    if not text or len(text) < 200:
        return text, False
    s = text.strip()
    if not ((s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]"))):
        return text, False
    try:
        parsed = json.loads(s)
    except Exception:
        return text, False
    if not isinstance(parsed, (dict, list)):
        return text, False

    cleaned = _strip_json_node(parsed)
    compacted = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
    raw_b = len(text.encode("utf-8", errors="replace"))
    out_b = len(compacted.encode("utf-8", errors="replace"))
    if not meets_net_win_gate(raw_b, out_b, min_save_bytes=min_save_bytes):
        return text, False
    return compacted, True


def estimate_cached_cost_savings(
    tokens_saved: int,
    *,
    price_per_mtok_in: float = 3.0,
    reread_turns: int = 10,
    cache_write_mult: float = 1.25,
    cache_read_mult: float = 0.10,
) -> dict[str, Any]:
    """Estimate conservative prompt-cached USD savings alongside uncached savings.

    Under prompt caching, a token removed before entering context avoids one cache
    write (``cache_write_mult``) plus ``reread_turns`` cached reads
    (``cache_read_mult`` each), rather than full input price on every turn.
    """
    toks = max(0, int(tokens_saved))
    unit = max(0.0, float(price_per_mtok_in)) / 1_000_000.0
    turns = max(0, int(reread_turns))
    w_mult = max(0.0, float(cache_write_mult))
    r_mult = max(0.0, float(cache_read_mult))

    cached_mult = w_mult + (turns * r_mult)
    uncached_mult = 1.0 + turns
    usd_cached = toks * unit * cached_mult
    usd_uncached = toks * unit * uncached_mult
    return {
        "est_tokens_saved": toks,
        "est_usd_saved_cached": round(usd_cached, 4),
        "est_usd_saved_uncached": round(usd_uncached, 4),
        "assumptions": {
            "price_per_mtok_in": round(float(price_per_mtok_in), 4),
            "reread_turns": turns,
            "cache_write_mult": w_mult,
            "cache_read_mult": r_mult,
        },
    }
