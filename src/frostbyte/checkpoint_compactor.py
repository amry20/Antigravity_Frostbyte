"""CheckpointCompactor: helper-turn condensation and native checkpoint clamping."""

from __future__ import annotations

import copy
import json
from typing import Any

from .condenser import condense
from .epoch_compactor import _find_compaction_target, build_compaction_pair
from .tail_condenser import _dumps, select_key_lines, summarize_segment

DEFAULT_HELPER_MAX_BYTES = 3_072


def condense_helper_contents(
    contents: list[Any],
    *,
    max_bytes: int = DEFAULT_HELPER_MAX_BYTES,
    min_savings_chars: int = 1_024,
) -> tuple[list[Any], int, int]:
    """Condense oversized short IDE helper prompts (1..6 turns, e.g. sonar) while keeping head+tail."""
    if max_bytes <= 0 or not (1 <= len(contents) <= 6):
        return contents, 0, 0
    if not all(isinstance(msg, dict) and isinstance(msg.get("parts"), list) for msg in contents):
        return contents, 0, 0

    older_entries: list[tuple[int, int, int]] = []
    newest_entries: list[tuple[int, int, int]] = []
    older_bytes = 0
    newest_bytes = 0
    last_msg_idx = len(contents) - 1

    for msg_idx, msg in enumerate(contents):
        for part_idx, part in enumerate(msg["parts"]):
            if not isinstance(part, dict):
                continue
            if part.get("thought") or "thoughtSignature" in part or "functionCall" in part or "functionResponse" in part:
                continue
            text = part.get("text")
            if isinstance(text, str) and text:
                b = len(text.encode("utf-8"))
                if msg_idx < last_msg_idx:
                    older_entries.append((msg_idx, part_idx, b))
                    older_bytes += b
                else:
                    newest_entries.append((msg_idx, part_idx, b))
                    newest_bytes += b

    total_text_bytes = older_bytes + newest_bytes
    if total_text_bytes <= max_bytes or (not older_entries and not newest_entries):
        return contents, 0, 0

    # When multi-turn, condense older history first so a normal newest prompt passes verbatim.
    if len(contents) > 1 and older_entries:
        if newest_bytes <= max_bytes // 2:
            newest_budget = newest_bytes
            older_budget = max(0, max_bytes - newest_bytes)
        else:
            older_budget = max(0, int(max_bytes * (older_bytes / total_text_bytes)))
            newest_budget = max(0, max_bytes - older_budget)
    else:
        older_budget = 0
        newest_budget = max_bytes

    new_parts_by_msg: dict[int, list[Any]] = {}
    raw_chars = 0
    out_chars = 0

    def _condense_group(entries: list[tuple[int, int, int]], group_bytes: int, group_budget: int) -> int:
        nonlocal raw_chars, out_chars
        if group_bytes <= group_budget or not entries:
            return group_bytes

        min_floor = min(1024, max(200, group_budget // max(1, len(entries))))
        fixed_bytes = sum(b for _, _, b in entries if b <= min_floor)
        reducible = [(m, p, b) for m, p, b in entries if b > min_floor]
        alloc: dict[tuple[int, int], int] = {}

        while reducible:
            avail = max(0, group_budget - fixed_bytes)
            red_total = sum(b for _, _, b in reducible)
            if red_total <= avail:
                break
            eff_floor = min(min_floor, max(200, avail // len(reducible)))
            next_reducible: list[tuple[int, int, int]] = []
            changed = False
            for msg_idx, part_idx, b in reducible:
                share = int(avail * (b / red_total))
                if share >= b:
                    fixed_bytes += b
                    changed = True
                elif share < eff_floor:
                    cap = min(b, eff_floor)
                    alloc[(msg_idx, part_idx)] = cap
                    fixed_bytes += cap
                    changed = True
                else:
                    next_reducible.append((msg_idx, part_idx, b))
            reducible = next_reducible
            if not changed:
                for msg_idx, part_idx, b in reducible:
                    alloc[(msg_idx, part_idx)] = int(avail * (b / red_total))
                break

        actual_bytes = 0
        for msg_idx, part_idx, b in entries:
            part_budget = alloc.get((msg_idx, part_idx))
            if part_budget is None or b <= part_budget:
                actual_bytes += b
                continue
            parts = contents[msg_idx]["parts"]
            orig = parts[part_idx]["text"]
            res = condense(orig, max_bytes=part_budget)
            if res.condensed and len(res.text) < len(orig):
                if msg_idx not in new_parts_by_msg:
                    new_parts_by_msg[msg_idx] = list(parts)
                new_parts_by_msg[msg_idx][part_idx] = {**parts[part_idx], "text": res.text}
                raw_chars += len(orig)
                out_chars += len(res.text)
                actual_bytes += len(res.text.encode("utf-8"))
            else:
                actual_bytes += b
        return actual_bytes

    actual_older_bytes = _condense_group(older_entries, older_bytes, older_budget)
    if len(contents) > 1 and older_entries and newest_bytes > max_bytes // 2:
        newest_budget = max(0, max_bytes - actual_older_bytes)
    _condense_group(newest_entries, newest_bytes, newest_budget)

    if raw_chars - out_chars < min_savings_chars:
        return contents, 0, 0

    new_contents = [
        {**msg, "parts": new_parts_by_msg[idx]} if idx in new_parts_by_msg else msg
        for idx, msg in enumerate(contents)
    ]
    return new_contents, raw_chars, out_chars


DEFAULT_CHECKPOINT_MAX_BYTES = 2_000_000


def checkpoint_max_bytes_for_model(model: str) -> int:
    """Return a safe UTF-8 request-byte ceiling for native checkpoint summarization calls."""
    _ = (model or "").strip().lower()
    # Gemini 2.5 enforces a hard 1,048,576 input token cap (~3 MB of dense code/JSON);
    # capping at 2.0 MB (~680k tokens) leaves generous headroom for system/tools overhead.
    return DEFAULT_CHECKPOINT_MAX_BYTES


def _contents_utf8_bytes(contents: list[Any]) -> int:
    return len(_dumps(contents).encode("utf-8"))


def _strip_checkpoint_prefix_thoughts(
    messages: list[Any],
    *,
    strip_thought_signatures: bool,
) -> list[Any]:
    out: list[Any] = []
    for msg in messages:
        if not isinstance(msg, dict):
            out.append(msg)
            continue
        parts = msg.get("parts")
        if not isinstance(parts, list):
            out.append(dict(msg))
            continue
        new_parts: list[Any] = []
        for p in parts:
            if not isinstance(p, dict):
                new_parts.append(p)
                continue
            if p.get("thought"):
                continue
            if strip_thought_signatures or ("functionCall" not in p and "functionResponse" not in p):
                if "thoughtSignature" in p or "thought_signature" in p:
                    p = {k: v for k, v in p.items() if k not in {"thoughtSignature", "thought_signature"}}
            new_parts.append(p)
        if parts and not new_parts:
            new_parts = [{"text": "(thinking omitted)"}]
        out.append({**msg, "parts": new_parts})
    return out


def _hard_trim_text_head_tail(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    marker = "\n\n...[FROSTBYTE CHECKPOINT TRUNCATED MIDDLE]...\n\n"
    marker_bytes = len(marker.encode("utf-8"))
    if max_bytes <= marker_bytes + 32:
        return raw[-max(16, max_bytes):].decode("utf-8", errors="ignore")
    avail = max_bytes - marker_bytes
    head_b = int(avail * 0.40)
    tail_b = max(0, avail - head_b)
    head = raw[:head_b].decode("utf-8", errors="ignore")
    tail = raw[-tail_b:].decode("utf-8", errors="ignore") if tail_b > 0 else ""
    return f"{head}{marker}{tail}"


def _clamp_last_checkpoint_message(work: list[Any], max_bytes: int) -> list[Any]:
    if not work or _contents_utf8_bytes(work) <= max_bytes:
        return work
    last = work[-1]
    if not isinstance(last, dict) or not isinstance(last.get("parts"), list):
        return work
    prefix_bytes = _contents_utf8_bytes(work[:-1]) if len(work) > 1 else 2
    budget_for_last = max(1_024, max_bytes - prefix_bytes - 32)
    parts = list(last["parts"])
    text_indices = [
        idx
        for idx, p in enumerate(parts)
        if isinstance(p, dict) and isinstance(p.get("text"), str) and len(p["text"].encode("utf-8")) > 512
    ]
    if not text_indices:
        return work
    cur_last_bytes = _contents_utf8_bytes([last])
    excess = max(0, cur_last_bytes - budget_for_last)
    if excess <= 0:
        return work
    total_text_bytes = sum(len(parts[idx]["text"].encode("utf-8")) for idx in text_indices)
    new_parts = list(parts)
    for idx in text_indices:
        orig_text = parts[idx]["text"]
        orig_b = len(orig_text.encode("utf-8"))
        share_cut = int(excess * (orig_b / max(1, total_text_bytes))) + 64
        target_b = max(256, orig_b - share_cut)
        new_parts[idx] = {**parts[idx], "text": _hard_trim_text_head_tail(orig_text, target_b)}
    return [*work[:-1], {**last, "parts": new_parts}]


def compact_checkpoint_contents(
    contents: list[Any],
    *,
    max_bytes: int = DEFAULT_CHECKPOINT_MAX_BYTES,
    strip_thought_signatures: bool = False,
) -> dict[str, Any]:
    """Statelessly shrink an oversized native checkpoint payload under ``max_bytes``."""
    if max_bytes <= 0 or not isinstance(contents, list) or not contents:
        raw_chars = sum(len(_dumps(m)) for m in contents) if isinstance(contents, list) else 0
        return {
            "changed": False,
            "contents": contents,
            "raw_chars": raw_chars,
            "out_chars": raw_chars,
            "boundary": 0,
        }

    raw_chars = sum(len(_dumps(m)) for m in contents)
    if _contents_utf8_bytes(contents) <= max_bytes:
        return {
            "changed": False,
            "contents": contents,
            "raw_chars": raw_chars,
            "out_chars": raw_chars,
            "boundary": 0,
        }

    last_msg = contents[-1]
    if len(contents) > 1:
        cleaned_prefix = _strip_checkpoint_prefix_thoughts(
            contents[:-1],
            strip_thought_signatures=strip_thought_signatures,
        )
        prefix_sum, _, _ = summarize_segment(cleaned_prefix, drop_old_thoughts=True)
        work: list[Any] = [*prefix_sum, last_msg]
        if _contents_utf8_bytes(work) <= max_bytes:
            return {
                "changed": True,
                "contents": work,
                "raw_chars": raw_chars,
                "out_chars": sum(len(_dumps(m)) for m in work),
                "boundary": 0,
            }
    else:
        work = list(contents)

    boundary = 0
    if len(work) >= 3 and _contents_utf8_bytes(work) > max_bytes:
        placed = False
        for keep in (4, 2, 1, 0):
            split_idx = _find_compaction_target(work, keep_recent_turns=keep)
            if split_idx < 2:
                continue
            tail = work[split_idx:]
            tail_bytes = _contents_utf8_bytes(tail)
            if tail_bytes + 4_096 > max_bytes:
                continue
            pair_budget = max(4_000, min(60_000, max_bytes - tail_bytes - 2_048))
            pair, _ = build_compaction_pair(work[:split_idx], budget=pair_budget)
            candidate = [*pair, *tail]
            if _contents_utf8_bytes(candidate) <= max_bytes:
                work = candidate
                boundary = split_idx
                placed = True
                break
        if not placed:
            last_bytes = _contents_utf8_bytes([last_msg])
            pair_budget = max(4_000, min(60_000, max(4_000, max_bytes - last_bytes - 2_048)))
            pair, _ = build_compaction_pair(work[:-1], budget=pair_budget)
            work = [*pair, last_msg]
            boundary = len(contents) - 1

    if _contents_utf8_bytes(work) > max_bytes:
        if 1 <= len(work) <= 6:
            condensed, _, _ = condense_helper_contents(work, max_bytes=max_bytes, min_savings_chars=0)
            work = condensed
        if _contents_utf8_bytes(work) > max_bytes:
            work = _clamp_last_checkpoint_message(work, max_bytes)

    return {
        "changed": True,
        "contents": work,
        "raw_chars": raw_chars,
        "out_chars": sum(len(_dumps(m)) for m in work),
        "boundary": boundary,
    }
