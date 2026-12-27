"""History sanitization for degraded tool calls and leaked tool markup."""

from __future__ import annotations

import json
import re
from typing import Any

_LEAKED_MARKUP_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"<tool_call\b[^>]*>[\s\S]*?</tool_call>", re.IGNORECASE),
    re.compile(r"<function_calls\b[^>]*>[\s\S]*?</function_calls>", re.IGNORECASE),
    re.compile(r"<invoke\b[^>]*>[\s\S]*?</invoke>", re.IGNORECASE),
    re.compile(r"<\|tool_calls_section_begin\|>[\s\S]*?(?:<\|tool_calls_section_end\|>|$)", re.IGNORECASE),
    re.compile(r"<\|tool_call_begin\|>[\s\S]*?(?:<\|tool_call_end\|>|$)", re.IGNORECASE),
    re.compile(r"<\|call:[^>\n]*>[\s\S]*?(?:<\|/call\|>|$)", re.IGNORECASE),
)

_LEAKED_MARKERS = (
    "<tool_call",
    "<function_calls",
    "<invoke",
    "<|tool_calls_section_begin|>",
    "<|tool_call_begin|>",
    "<|call:",
)

_DEGRADED_ERROR_HINTS = (
    "invalid argument",
    "invalid_argument",
    "invalid_arguments",
    "missing required",
    "required parameter",
    "required field",
    "required property",
    "schema validation",
    "validation error",
    "validation failed",
    "expected object",
    "cannot be empty",
    "must provide",
    "missing parameter",
    "missing argument",
    "empty arguments",
    "no arguments provided",
)


def strip_leaked_tool_markup(text: str) -> str:
    """Strip leaked XML/FIM tool-call markup from historical assistant text."""
    if not text:
        return text
    low = text.lower()
    if not any(m in low for m in _LEAKED_MARKERS):
        return text
    cleaned = text
    for pat in _LEAKED_MARKUP_PATTERNS:
        cleaned = pat.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def _response_text_preview(fr: dict[str, Any]) -> str:
    resp = fr.get("response")
    if isinstance(resp, str):
        text = resp
    elif resp is not None:
        try:
            text = json.dumps(resp, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            text = str(resp)
    else:
        text = ""
    if not text and isinstance(fr.get("parts"), list):
        chunks = [
            str(p.get("text") or "")
            for p in fr["parts"]
            if isinstance(p, dict) and isinstance(p.get("text"), str)
        ]
        text = "\n".join(chunks)
    return text


def _looks_like_arg_validation_error(fr: dict[str, Any]) -> bool:
    text = _response_text_preview(fr).lower()
    if not text:
        return False
    return any(hint in text for hint in _DEGRADED_ERROR_HINTS)


def _is_empty_args(fc: dict[str, Any]) -> bool:
    args = fc.get("args")
    if args is None:
        return True
    if isinstance(args, dict):
        return len(args) == 0
    if isinstance(args, str):
        stripped = args.strip()
        return stripped in {"", "{}"}
    return False


def neutralize_degraded_tool_calls(contents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert historical empty-arg tool calls that triggered validation errors into plain text.

    Prevents non-Gemini models from mimicking broken empty-arg calls in history and looping.
    """
    if not contents:
        return contents

    pending_by_id: dict[str, tuple[int, int, str]] = {}
    pending_by_name: dict[str, list[tuple[int, int, str]]] = {}
    degraded_fc: set[tuple[int, int]] = set()
    degraded_fr: dict[tuple[int, int], tuple[str, str]] = {}

    for t_idx, turn in enumerate(contents):
        if not isinstance(turn, dict):
            continue
        role = str(turn.get("role") or "user").lower()
        parts = turn.get("parts") or []
        if not isinstance(parts, list):
            continue
        for p_idx, part in enumerate(parts):
            if not isinstance(part, dict):
                continue
            fc = part.get("functionCall") or part.get("function_call")
            fr = part.get("functionResponse") or part.get("function_response")
            if role in {"model", "assistant"} and isinstance(fc, dict):
                name = str(fc.get("name") or "")
                cid = str(fc.get("id") or "").strip()
                if _is_empty_args(fc):
                    loc = (t_idx, p_idx, name)
                    if cid:
                        pending_by_id[cid] = loc
                    if name:
                        pending_by_name.setdefault(name, []).append(loc)
            elif isinstance(fr, dict):
                name = str(fr.get("name") or "")
                cid = str(fr.get("id") or "").strip()
                matched: tuple[int, int, str] | None = None
                if cid and cid in pending_by_id:
                    matched = pending_by_id.pop(cid)
                    q = pending_by_name.get(matched[2])
                    if q and matched in q:
                        q.remove(matched)
                elif name and pending_by_name.get(name):
                    matched = pending_by_name[name].pop(0)
                    for k, v in list(pending_by_id.items()):
                        if v == matched:
                            pending_by_id.pop(k, None)
                            break
                if matched is not None and _looks_like_arg_validation_error(fr):
                    degraded_fc.add((matched[0], matched[1]))
                    preview = _response_text_preview(fr).strip()
                    if len(preview) > 200:
                        preview = preview[:200] + "..."
                    degraded_fr[(t_idx, p_idx)] = (name or matched[2] or "tool", preview)

    if not degraded_fc:
        return contents

    out: list[dict[str, Any]] = []
    for t_idx, turn in enumerate(contents):
        if not isinstance(turn, dict):
            out.append(turn)
            continue
        parts = turn.get("parts")
        if not isinstance(parts, list):
            out.append(turn)
            continue
        new_parts: list[Any] = []
        changed = False
        for p_idx, part in enumerate(parts):
            if (t_idx, p_idx) in degraded_fc and isinstance(part, dict):
                fc = part.get("functionCall") or part.get("function_call") or {}
                fname = str(fc.get("name") or "tool")
                new_parts.append({"text": f"[Previous failed tool call `{fname}` with empty arguments was omitted]"})
                changed = True
            elif (t_idx, p_idx) in degraded_fr:
                fname, preview = degraded_fr[(t_idx, p_idx)]
                new_parts.append({"text": f"[Tool `{fname}` validation error: {preview}]"})
                changed = True
            else:
                new_parts.append(part)
        if changed:
            new_turn = dict(turn)
            new_turn["parts"] = new_parts
            out.append(new_turn)
        else:
            out.append(turn)
    return out


def sanitize_gemini_history(gemini_req: dict[str, Any]) -> dict[str, Any]:
    """Sanitize degraded empty-arg tool calls and leaked tool markup in assistant history.

    Assumes caller already owns a shallow/deep copy (e.g. from ``prepare_media``).
    """
    contents = gemini_req.get("contents")
    if not isinstance(contents, list) or not contents:
        return gemini_req

    contents = neutralize_degraded_tool_calls(contents)
    cleaned_contents: list[dict[str, Any]] = []
    for turn in contents:
        if not isinstance(turn, dict):
            cleaned_contents.append(turn)
            continue
        role = str(turn.get("role") or "user").lower()
        parts = turn.get("parts")
        if role not in {"model", "assistant"} or not isinstance(parts, list):
            cleaned_contents.append(turn)
            continue
        new_parts: list[Any] = []
        changed = False
        for part in parts:
            if (
                isinstance(part, dict)
                and not part.get("thought")
                and isinstance(part.get("text"), str)
                and part["text"]
            ):
                stripped = strip_leaked_tool_markup(part["text"])
                if stripped != part["text"]:
                    changed = True
                    if stripped:
                        np = dict(part)
                        np["text"] = stripped
                        new_parts.append(np)
                    continue
            new_parts.append(part)
        if changed:
            nt = dict(turn)
            nt["parts"] = new_parts
            cleaned_contents.append(nt)
        else:
            cleaned_contents.append(turn)

    gemini_req["contents"] = cleaned_contents
    return gemini_req
