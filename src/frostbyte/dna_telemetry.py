"""Minimal non-mutating wire cache telemetry and per-DNA ROI baseline reporting.

Design invariants:
- NEVER mutate upstream request payloads.
- NEVER store raw prompt, system, tool, or message text (only 16-hex SHA-256 digests
  and compact scalar config labels such as ``wire_reasoning_effort``).
- Hash ONLY the prefix segments expected to remain byte-stable across turns
  (static system/instructions + tools + root message[0]), NEVER the growing tail.
- Fingerprint selected JSON values without sorting nested keys, not literal wire
  bytes or the provider's complete cache prefix.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict, deque

from pathlib import Path
from typing import Any


_EFFORTS = frozenset({"none", "off", "minimal", "low", "medium", "high", "xhigh", "max", "auto"})


def _config_label(value: Any, allowed: frozenset[str]) -> str | None:
    if value is None:
        return None
    label = value.strip().lower() if isinstance(value, str) else ""
    return label if label in allowed else "unknown"


def _wire_sha16(obj: Any) -> str:
    """Compute a 16-hex SHA-256 of ``obj`` preserving exact wire key order."""
    if obj is None:
        return ""
    try:
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=False)
    except Exception:
        raw = str(obj)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def _combine_prefix_hash(dialect: str, static_hash: str, root_hash: str) -> str:
    if not static_hash and not root_hash:
        return ""
    blob = f"{dialect}|{static_hash}|{root_hash}".encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def _extract_gemini_thinking_wire(wrapper: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    gc = wrapper.get("generationConfig")
    if not isinstance(gc, dict):
        gc = wrapper.get("generation_config")
    if not isinstance(gc, dict):
        return None, None
    tc = gc.get("thinkingConfig")
    if not isinstance(tc, dict):
        tc = gc.get("thinking_config")
    if not isinstance(tc, dict) or not tc:
        return None, None

    compact: dict[str, Any] = {}
    level = tc.get("thinkingLevel") if "thinkingLevel" in tc else tc.get("thinking_level")
    budget = tc.get("thinkingBudget") if "thinkingBudget" in tc else tc.get("thinking_budget")
    include_t = tc.get("includeThoughts") if "includeThoughts" in tc else tc.get("include_thoughts")
    label = _config_label(level, _EFFORTS | {"unspecified", "thinking_level_unspecified"})
    if label is not None:
        compact["thinkingLevel"] = label.upper()
    if type(budget) is int and -1 <= budget <= 2**31 - 1:
        compact["thinkingBudget"] = budget
    if isinstance(include_t, bool):
        compact["includeThoughts"] = include_t

    effort: str | None = None
    if "thinkingLevel" in compact:
        effort = str(compact["thinkingLevel"]).lower()
    elif "thinkingBudget" in compact:
        b = int(compact["thinkingBudget"])
        effort = "off" if b == 0 else f"budget:{b}"
    return effort, (compact or None)


def observe_gemini_wire_payload(wire_body: str | bytes | dict[str, Any]) -> dict[str, Any]:
    """Read-only wire cache observer for final outgoing Gemini request payloads.

    Hashes ONLY the prefix expected to stay stable across turns:
    - ``wire_static_hash``: systemInstruction + tools + toolConfig + cachedContent
    - ``wire_root_msg_hash``: ``contents[0]`` (root / post-compact anchor message)
    - ``wire_prefix_hash``: combined digest of static prefix + ``contents[0]``
    Also extracts ``wire_reasoning_effort`` and compact scalar ``wire_thinking_config``
    directly from the outgoing payload without modifying any bytes.
    """
    try:
        if isinstance(wire_body, bytes):
            obj = json.loads(wire_body.decode("utf-8", errors="replace"))
        elif isinstance(wire_body, str):
            obj = json.loads(wire_body)
        elif isinstance(wire_body, dict):
            obj = wire_body
        else:
            return {}
        if not isinstance(obj, dict):
            return {}
    except Exception:
        return {}

    wrapper = obj.get("request") if isinstance(obj.get("request"), dict) else obj
    if not isinstance(wrapper, dict):
        return {}

    static_obj: dict[str, Any] = {}
    for key in (
        "systemInstruction",
        "system_instruction",
        "tools",
        "toolConfig",
        "tool_config",
        "cachedContent",
        "cached_content",
    ):
        if key in wrapper and wrapper[key] is not None:
            static_obj[key] = wrapper[key]

    contents = wrapper.get("contents")
    root_msg = contents[0] if isinstance(contents, list) and len(contents) > 0 else None

    static_hash = _wire_sha16(static_obj) if static_obj else ""
    root_hash = _wire_sha16(root_msg) if root_msg is not None else ""
    prefix_hash = _combine_prefix_hash("gemini", static_hash, root_hash)
    effort, tc_compact = _extract_gemini_thinking_wire(wrapper)

    out: dict[str, Any] = {
        "wire_prefix_hash": prefix_hash,
        "wire_static_hash": static_hash,
        "wire_root_msg_hash": root_hash,
        "wire_reasoning_effort": effort,
    }
    if tc_compact:
        out["wire_thinking_config"] = tc_compact
    return out


def observe_byom_wire_payload(payload_bytes: bytes, *, dialect: str) -> dict[str, Any]:
    """Read-only wire cache observer for final outgoing BYOM upstream payloads.

    Supports ``openai-responses``, ``openai-chat``, and ``anthropic-messages``.
    Never mutates ``payload_bytes`` and never retains prompt content.
    """
    if not payload_bytes:
        return {}
    try:
        obj = json.loads(payload_bytes.decode("utf-8", errors="replace"))
    except Exception:
        return {}
    if not isinstance(obj, dict):
        return {}

    d = str(dialect or "openai-chat").strip().lower()
    static_obj: dict[str, Any] = {}
    root_msg: Any = None
    effort: str | None = None
    reasoning_summary: str | None = None

    if d == "openai-responses":
        for key in ("instructions", "tools", "tool_choice", "prompt_cache_key"):
            if key in obj and obj[key] is not None:
                static_obj[key] = obj[key]
        inp = obj.get("input")
        if isinstance(inp, list) and len(inp) > 0:
            root_msg = inp[0]
        elif isinstance(inp, str) and inp:
            root_msg = inp
        r = obj.get("reasoning")
        if isinstance(r, dict):
            effort = _config_label(r.get("effort"), _EFFORTS)
            reasoning_summary = _config_label(r.get("summary"), frozenset({"auto", "concise", "detailed", "none"}))
    elif d == "anthropic-messages":
        for key in ("system", "tools", "tool_choice"):
            if key in obj and obj[key] is not None:
                static_obj[key] = obj[key]
        msgs = obj.get("messages")
        if isinstance(msgs, list) and len(msgs) > 0:
            root_msg = msgs[0]
        th = obj.get("thinking")
        if isinstance(th, dict):
            effort = _config_label(th.get("type"), frozenset({"disabled", "enabled", "adaptive"}))
            bt = th.get("budget_tokens")
            if effort == "enabled" and type(bt) is int and 0 < bt <= 2**31 - 1:
                effort = f"enabled:{bt}"
        oc = obj.get("output_config")
        if effort in {None, "adaptive"} and isinstance(oc, dict):
            effort = _config_label(oc.get("effort"), _EFFORTS) or effort
    else:
        # openai-chat and compatible dialects
        for key in ("tools", "tool_choice"):
            if key in obj and obj[key] is not None:
                static_obj[key] = obj[key]
        msgs = obj.get("messages")
        if isinstance(msgs, list):
            leading_sys: list[Any] = []
            for m in msgs:
                if isinstance(m, dict) and str(m.get("role") or "").lower() in {"system", "developer"}:
                    leading_sys.append(m)
                else:
                    root_msg = m
                    break
            if leading_sys:
                static_obj["leading_system"] = leading_sys
        effort = _config_label(obj.get("reasoning_effort"), _EFFORTS)
        if effort is None and isinstance(obj.get("reasoning"), dict):
            effort = _config_label(obj["reasoning"].get("effort"), _EFFORTS)

    static_hash = _wire_sha16(static_obj) if static_obj else ""
    root_hash = _wire_sha16(root_msg) if root_msg is not None else ""
    prefix_hash = _combine_prefix_hash(d, static_hash, root_hash)

    out: dict[str, Any] = {
        "wire_prefix_hash": prefix_hash,
        "wire_static_hash": static_hash,
        "wire_root_msg_hash": root_hash,
        "wire_reasoning_effort": effort,
    }
    if reasoning_summary:
        out["wire_reasoning_summary"] = reasoning_summary
    return out


def infer_dna_name_from_label(label: str) -> str:
    """Map an archived ContextStore source label to its canonical DNA transform name."""
    s = str(label or "").strip()
    if s.startswith("sqz-dense:"):
        return "sqz_dense_elision"
    if s.startswith("presend:"):
        return "presend_bm25"
    if s.startswith("post_tool:"):
        return "post_tool_bm25"
    if s.startswith("turn-read-budget:"):
        return "turn_read_budget"
    if s.startswith("mitm_externalize:"):
        return "mitm_externalize"
    return ""


def summarize_wire_cache_stability(usage_path: Path, *, max_lines: int = 2000) -> dict[str, Any]:
    """Summarize wire prefix & reasoning effort stability from ``usage.jsonl`` (read-only).

    Tracks consecutive HTTP 200 non-helper, non-checkpoint turns within the same
    ``(provider_family, session_id)`` when ``wire_prefix_hash`` is present, and counts
    mid-session drifts (excluding turns where ``compacted`` is True or message count reset).
    """
    if not usage_path.exists():
        return {
            "observed_turns": 0,
            "sessions": 0,
            "prefix_comparisons": 0,
            "prefix_drifts": 0,
            "static_drifts": 0,
            "root_msg_drifts": 0,
            "reasoning_comparisons": 0,
            "reasoning_drifts": 0,
            "by_provider": {},
        }
    try:
        with usage_path.open(encoding="utf-8", errors="replace") as log:
            lines = deque(log, maxlen=max(1, max_lines))
    except OSError:
        lines = deque()

    prev_by_sess: dict[tuple[str, str, str], dict[str, Any]] = {}
    by_prov: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "observed_turns": 0,
        "prefix_comparisons": 0,
        "prefix_drifts": 0,
        "static_drifts": 0,
        "root_msg_drifts": 0,
        "reasoning_comparisons": 0,
        "reasoning_drifts": 0,
        "reasoning_values": {},
    })
    seen_sessions: set[tuple[str, str]] = set()

    for ln in lines:
        if not ln.strip():
            continue
        try:
            row = json.loads(ln)
        except Exception:
            continue
        if not isinstance(row, dict):
            continue
        if row.get("status_code") != 200:
            continue
        host = str(row.get("host") or "").lower()
        model = str(row.get("model") or "").lower()
        prov = "byom" if (host.startswith("byom:") or model.startswith("byom/")) else "gemini"
        sid = str(row.get("session_id") or "").strip()
        sess_key = (prov, model, sid)
        kind = row.get("turn_kind")
        if row.get("is_checkpoint") or kind == "checkpoint":
            prev_by_sess.pop(sess_key, None)
            continue
        if row.get("is_helper") or kind == "helper":
            continue
        wph = str(row.get("wire_prefix_hash") or "").strip()
        if not wph:
            prev_by_sess.pop(sess_key, None)
            continue
        if sid:
            seen_sessions.add((prov, sid))

        b = by_prov[prov]
        b["observed_turns"] += 1
        eff = row.get("wire_reasoning_effort")
        eff_key = str(eff) if eff is not None else "unset"
        b["reasoning_values"][eff_key] = int(b["reasoning_values"].get(eff_key, 0)) + 1

        prev = prev_by_sess.get(sess_key)
        count = row.get("messages")
        msgs = count if type(count) is int else 0
        if prev is not None and sid:
            prev_msgs = int(prev.get("messages") or 0)
            is_reset = bool(row.get("compacted")) or (prev_msgs > 0 and msgs > 0 and msgs < prev_msgs)
            if not is_reset:
                b["prefix_comparisons"] += 1
                if wph != prev.get("wire_prefix_hash"):
                    b["prefix_drifts"] += 1
                if str(row.get("wire_static_hash") or "") != str(prev.get("wire_static_hash") or ""):
                    b["static_drifts"] += 1
                if str(row.get("wire_root_msg_hash") or "") != str(prev.get("wire_root_msg_hash") or ""):
                    b["root_msg_drifts"] += 1
                b["reasoning_comparisons"] += 1
                if eff_key != prev.get("_eff_key"):
                    b["reasoning_drifts"] += 1

        prev_by_sess[sess_key] = {
            "wire_prefix_hash": wph,
            "wire_static_hash": str(row.get("wire_static_hash") or ""),
            "wire_root_msg_hash": str(row.get("wire_root_msg_hash") or ""),
            "_eff_key": eff_key,
            "messages": msgs,
        }

    totals = {
        "observed_turns": sum(v["observed_turns"] for v in by_prov.values()),
        "sessions": len(seen_sessions),
        "prefix_comparisons": sum(v["prefix_comparisons"] for v in by_prov.values()),
        "prefix_drifts": sum(v["prefix_drifts"] for v in by_prov.values()),
        "static_drifts": sum(v["static_drifts"] for v in by_prov.values()),
        "root_msg_drifts": sum(v["root_msg_drifts"] for v in by_prov.values()),
        "reasoning_comparisons": sum(v["reasoning_comparisons"] for v in by_prov.values()),
        "reasoning_drifts": sum(v["reasoning_drifts"] for v in by_prov.values()),
        "by_provider": dict(by_prov),
    }
    return totals
