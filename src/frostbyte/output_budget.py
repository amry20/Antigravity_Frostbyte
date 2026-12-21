"""OutputBudget: UTF-8 inline cap (<=8.8 KB), Head-Tail folding, and breadth-first water-filling."""

from __future__ import annotations

import re

INLINE_BYTE_CAP = 8800
SNAPSHOT_BYTE_CAP = 2200

_ANSI_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text or "")


def slice_utf8_bytes(text: str, max_bytes: int) -> str:
    """Slice from the start without splitting multi-byte UTF-8 characters."""
    if max_bytes <= 0 or not text:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def slice_utf8_bytes_tail(text: str, max_bytes: int) -> str:
    """Slice from the end without splitting multi-byte UTF-8 characters."""
    if max_bytes <= 0 or not text:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[-max_bytes:].decode("utf-8", errors="ignore")


def _snap_head_boundary(head: str) -> str:
    """Snap truncated head backward to a clean delimiter so names/paths aren't cut in half."""
    if len(head) < 32:
        return head
    window = min(160, max(24, len(head) // 5))
    tail_win = head[-window:]
    for sep in ("\n", " | ", ", ", " "):
        pos = tail_win.rfind(sep)
        if pos > 0:
            return head[: len(head) - window + pos].rstrip()
    return head.rstrip()


def _snap_tail_boundary(tail: str) -> str:
    """Snap truncated tail forward to a clean delimiter so names/paths aren't cut in half."""
    if len(tail) < 32:
        return tail
    window = min(160, max(24, len(tail) // 5))
    head_win = tail[:window]
    for sep in ("\n", " | ", ", ", " "):
        pos = head_win.find(sep)
        if pos >= 0:
            return tail[pos + len(sep) :].lstrip()
    return tail.lstrip()


def truncate_head_tail_utf8(
    text: str,
    max_bytes: int = INLINE_BYTE_CAP,
    *,
    head_ratio: float = 0.45,
) -> tuple[str, bool]:
    """Enforce a hard UTF-8 byte cap while preserving both head (root cause) and tail (summary/stack)."""
    if max_bytes <= 0:
        return "", bool(text)
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text, False

    if max_bytes < 128:
        return slice_utf8_bytes(text, max_bytes), True

    # Reserve bytes for the omission notice
    placeholder = "\n\n[... omitted 999999 bytes (head+tail preserved) ...]\n\n"
    reserve = len(placeholder.encode("utf-8"))
    usable = max(64, max_bytes - reserve)
    head_budget = max(32, int(usable * head_ratio))
    tail_budget = max(32, usable - head_budget)

    head = _snap_head_boundary(slice_utf8_bytes(text, head_budget))
    tail = _snap_tail_boundary(slice_utf8_bytes_tail(text, tail_budget))
    omitted = max(0, len(raw) - len(head.encode("utf-8")) - len(tail.encode("utf-8")))
    marker = f"\n\n[... omitted {omitted} bytes (head+tail preserved) ...]\n\n"
    combined = f"{head}{marker}{tail}"
    if len(combined.encode("utf-8")) > max_bytes:
        combined = slice_utf8_bytes(combined, max_bytes)
    return combined, True


def water_fill_budgets(item_sizes: list[int], total_budget: int) -> list[int]:
    """Breadth-first water-filling allocation across multiple files/items."""
    n = len(item_sizes)
    if n == 0 or total_budget <= 0:
        return [0] * n
    alloc = [0] * n
    remaining = total_budget
    active = [i for i, sz in enumerate(item_sizes) if sz > 0]
    while active and remaining > 0:
        share = max(1, remaining // len(active))
        next_active: list[int] = []
        progressed = False
        for idx in active:
            need = item_sizes[idx] - alloc[idx]
            if need <= 0:
                continue
            grant = min(need, share, remaining)
            if grant <= 0:
                continue
            alloc[idx] += grant
            remaining -= grant
            progressed = True
            if alloc[idx] < item_sizes[idx] and remaining > 0:
                next_active.append(idx)
        if not progressed:
            break
        active = next_active
    return alloc
