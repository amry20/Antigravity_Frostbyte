"""Lossless archival for oversized discovery batches, before their first send."""
from __future__ import annotations

import json
import os
import re
from typing import Any

from .safe_mode import detect_safe_mode

# Deliberately exclude file reads, edits, shell commands, and test diagnostics.
_DISCOVERY = {"fb_batch_search", "fb_search", "fb_map", "fb_refs", "fb_impact", "search_code", "search_graph"}


def _default_turn_budget_bytes() -> int:
    raw = os.environ.get("FROSTBYTE_TURN_BUDGET_MAX_BYTES", "").strip()
    if raw:
        try:
            return max(2048, int(raw))
        except ValueError:
            pass
    return 13000


def budget_new_tool_batch(contents: list[Any], *, start: int, store: Any,
                          max_bytes: int | None = None) -> tuple[list[Any], bool, int, int]:
    """Archive largest eligible responses; protected evidence may exceed the soft cap.

    Only the final contiguous tool-response batch is eligible. Callers must replay
    and persist already-sent messages, and pass the first never-sent index.
    """
    eff_max = _default_turn_budget_bytes() if max_bytes is None else max_bytes
    if store is None or eff_max <= 0:
        return contents, False, 0, 0
    calls: dict[str, str] = {}
    latest_calls: dict[str, list[str]] = {}
    for msg in contents:
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "model":
            latest_calls = {}
        for part in msg.get("parts", []):
            if not isinstance(part, dict):
                continue
            fc = part.get("functionCall")
            if isinstance(fc, dict):
                args = fc.get("args") or {}
                name = str(fc.get("name", ""))
                if isinstance(args, dict):
                    name = str(args.get("ToolName") or args.get("tool_name") or name)
                latest_calls.setdefault(str(fc.get("name", "")), []).append(name)
                if fc.get("id"):
                    calls[str(fc["id"])] = name
    batch = []
    for idx in range(len(contents) - 1, max(-1, start - 1), -1):
        msg = contents[idx]
        if not isinstance(msg, dict) or msg.get("role") == "model":
            break
        parts = msg.get("parts", [])
        responses = [p for p in parts if isinstance(p, dict) and isinstance(p.get("functionResponse"), dict)]
        if not responses:
            break
        batch.append((idx, parts))
    total = 0
    candidates = []
    positions: dict[str, int] = {}
    for idx, parts in reversed(batch):
        for pi, part in enumerate(parts):
            if not isinstance(part, dict) or not isinstance(part.get("functionResponse"), dict):
                continue
            fr = part["functionResponse"]
            raw = json.dumps(fr.get("response"), ensure_ascii=False, separators=(",", ":"))
            size = len(raw.encode("utf-8"))
            total += size
            outer = str(fr.get("name", ""))
            pos = positions.get(outer, 0)
            positions[outer] = pos + 1
            fallback = latest_calls.get(outer, [])
            resolved = fallback[pos] if pos < len(fallback) else outer
            name = calls.get(str(fr.get("id", "")), resolved)
            name = name.rsplit("__", 1)[-1].rsplit(":", 1)[-1].lower()
            # Signed/media/error evidence must never be hidden by this budget.
            if (name not in _DISCOVERY or size < 2048 or len(part) != 1
                    or detect_safe_mode(raw).matched
                    or re.search(r"(?i)\b(?:error|failed|failure|exception|traceback)\b", raw)
                    or any(x in raw.lower() for x in ("traceback", '"error"', '"iserror":true', "<system_message>", "[partial discovery"))):
                continue
            candidates.append((size, idx, pi, raw, name))
    out = contents
    raw_chars = out_chars = 0
    for size, idx, pi, raw, name in sorted(candidates, reverse=True):
        if total <= eff_max:
            break
        try:
            # source_type=text prevents JSON/HTML normalization: archive is exact.
            result = store.index_text(f"turn-budget:{name}", raw, source_type="text")
        except Exception:
            continue  # Never remove evidence when persistence fails.
        stub = (f"[PARTIAL discovery: {size} bytes archived verbatim; not complete evidence. "
                f"source_id={result.source_id}. Use fb_search(source_id={result.source_id}, "
                'queries=["<needed symbol or fact>"]) then fb_read_slices with source_id and exact line range. '
                "Retrieve omitted evidence before editing or exhaustive claims.]")
        replacement = {"partial": True, "source_id": result.source_id, "original_bytes": size, "content": stub}
        new_size = len(json.dumps(replacement, ensure_ascii=False).encode("utf-8"))
        if new_size >= size:
            continue
        if out is contents:
            out = list(contents)
        msg = dict(out[idx])
        parts = list(msg["parts"])
        fr = dict(parts[pi]["functionResponse"])
        fr["response"] = replacement
        parts[pi] = {**parts[pi], "functionResponse": fr}
        msg["parts"] = parts
        out[idx] = msg
        total -= size - new_size
        raw_chars += len(raw)
        out_chars += len(json.dumps(replacement, ensure_ascii=False))
    return out, out is not contents, raw_chars, out_chars
