"""Deterministic prefix summarizer for the MITM context proxy.

Rewrites the *old* part of a Gemini `contents` history and keeps the rewrite
byte-stable across turns so the provider prompt cache keeps hitting.

Cache-stability design (the important part):

- Hashes are computed over *prefixes* of fixed lengths (chain hash), so when
  the conversation grows, the hash of messages ``0..k`` never changes.
- A stored rewrite for prefix length ``k`` is served verbatim forever; new
  messages beyond ``k`` are appended untouched. The request prefix is stable
  -> cache hits continue.
- The rewrite boundary is only *extended* when at least ``extend_min`` new
  messages have accumulated (one deliberate cache miss per extension).

Protocol safety rules:

- ``functionCall`` parts pass through VERBATIM (thought signatures live there).
- parts flagged ``thought``/``thoughtSignature`` pass through verbatim.
- ``functionResponse`` parts keep ``name``; only the payload is condensed,
  so tool_call / tool_result pairing survives.
- plain ``text`` parts above a size threshold are condensed.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable

from rtk2.condenser import condense

DEFAULT_TAIL_KEEP = 12
DEFAULT_MIN_MESSAGES = 20
DEFAULT_MIN_CHARS = 24_000
DEFAULT_TAIL_PARTS = 2
DEFAULT_EXTEND_MIN = 8
DEFAULT_TEXT_THRESHOLD = 600  # chars; shorter text turns pass through
DEFAULT_RESPONSE_BUDGET = 400  # max chars for a condensed functionResponse payload
DEFAULT_READ_RESPONSE_BUDGET = 900  # preserve more context for file-read tools to avoid re-reads
_READ_TOOL_NAMES = frozenset({"read_file", "view_file", "sqz_read_file", "get_code_snippet"})

Condenser = Callable[[str, int], str]


def _default_condense(text: str, max_bytes: int) -> str:
    """Condense via rtk2 Level 1; strip the rtk2 header line (noise for the model)."""
    result = condense(text, max_bytes=max_bytes)
    lines = result.text.splitlines()
    if lines and lines[0].startswith("[rtk2:"):
        lines = lines[1:]
    return "\n".join(lines).strip()


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def prefix_hashes(messages: list[Any], *, seed: bytes = b"") -> list[str]:
    """Chain hashes: element i = sha256 of serialized messages[0..i]. O(n)."""
    hashes: list[str] = []
    h = hashlib.sha256()
    if seed:
        h.update(seed)
    for msg in messages:
        h.update(_dumps(msg).encode("utf-8"))
        h.update(b"\x00")
        hashes.append(h.hexdigest())
    return hashes


def _summarize_part(part: dict[str, Any], *, text_threshold: int, response_budget: int, condense_fn: Condenser) -> dict[str, Any]:
    if part.get("functionCall") is not None:
        return part
    if part.get("thought") or part.get("thoughtSignature"):
        return part
    if part.get("inlineData") is not None or part.get("fileData") is not None:
        return part

    if part.get("functionResponse") is not None:
        fr = dict(part["functionResponse"])
        name = str(fr.get("name", ""))
        resp = fr.get("response")
        rendered = resp if isinstance(resp, str) else _dumps(resp)
        budget = max(response_budget, DEFAULT_READ_RESPONSE_BUDGET) if name in _READ_TOOL_NAMES else response_budget
        if len(rendered) <= budget:
            return part
        condensed = condense_fn(rendered, budget)
        if not condensed:
            condensed = rendered[: budget - 1] + "…"
        if len(condensed) >= len(rendered):
            return part
        fr["response"] = {
            "rtk2_mitm_summary": True,
            "original_bytes": len(rendered.encode("utf-8")),
            "output": condensed,
        }
        return {"functionResponse": fr}

    text = part.get("text")
    if isinstance(text, str) and len(text) > text_threshold:
        condensed = condense_fn(text, text_threshold)
        if condensed and len(condensed) < int(len(text) * 0.85):
            return {"text": condensed}
    return part


def summarize_segment(
    messages: list[Any],
    *,
    text_threshold: int = DEFAULT_TEXT_THRESHOLD,
    response_budget: int = DEFAULT_RESPONSE_BUDGET,
    condense_fn: Condenser | None = None,
) -> tuple[list[Any], int, int]:
    """Summarize a message segment; deterministic for identical input."""
    condense_fn = condense_fn or _default_condense
    raw_chars = sum(len(_dumps(m)) for m in messages)
    out_messages: list[Any] = []
    for msg in messages:
        if not isinstance(msg, dict):
            out_messages.append(msg)
            continue
        parts = msg.get("parts")
        if not isinstance(parts, list):
            out_messages.append(msg)
            continue
        new_parts = [
            _summarize_part(
                p,
                text_threshold=text_threshold,
                response_budget=response_budget,
                condense_fn=condense_fn,
            )
            if isinstance(p, dict) else p
            for p in parts
        ]
        out_messages.append({**msg, "parts": new_parts})
    out_chars = sum(len(_dumps(m)) for m in out_messages)
    return out_messages, raw_chars, out_chars


class FrozenPrefixStore:
    """Persisted prefix rewrites: prefix_hash -> {"len": k, "messages": [...]}."""

    def __init__(self, path: Path, max_entries: int = 120) -> None:
        self.path = path
        self.max_entries = max_entries
        self._data: dict[str, dict] = {}
        self._sorted_desc: list[dict] = []
        self._load()

    def _rebuild_index(self) -> None:
        self._sorted_desc = sorted(self._data.values(), key=lambda e: -int(e.get("len", 0)))

    def _load(self) -> None:
        if self.path.is_file():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = {}
            if isinstance(data, dict):
                self._data = data
        self._data = {k: v for k, v in self._data.items() if isinstance(v, dict) and isinstance(v.get("messages"), list)}
        self._rebuild_index()

    def entries(self) -> list[dict]:
        return self._sorted_desc

    def get(self, prefix_hash: str) -> dict | None:
        return self._data.get(prefix_hash)

    def put(
        self,
        prefix_hash: str,
        length: int,
        messages: list[Any],
        *,
        raw_chars: int = 0,
        out_chars: int = 0,
    ) -> None:
        existing = self._data.get(prefix_hash)
        if existing is not None and existing.get("len") == length and existing.get("messages") == messages:
            return
        self._data[prefix_hash] = {
            "hash": prefix_hash,
            "len": length,
            "messages": messages,
            "raw_chars": raw_chars,
            "out_chars": out_chars,
        }
        while len(self._data) > self.max_entries:
            self._data.pop(next(iter(self._data)))
        self._rebuild_index()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        tmp.replace(self.path)


class PrefixRewriter:
    """Serves stable rewrites of history prefixes, extending the boundary lazily."""

    def __init__(
        self,
        store: FrozenPrefixStore,
        *,
        tail_keep: int = DEFAULT_TAIL_KEEP,
        min_messages: int = DEFAULT_MIN_MESSAGES,
        min_chars: int = DEFAULT_MIN_CHARS,
        extend_min: int = DEFAULT_EXTEND_MIN,
        text_threshold: int = DEFAULT_TEXT_THRESHOLD,
        response_budget: int = DEFAULT_RESPONSE_BUDGET,
        condense_fn: Condenser | None = None,
    ) -> None:
        self.store = store
        self.tail_keep = tail_keep
        self.min_messages = min_messages
        self.min_chars = min_chars
        self.extend_min = extend_min
        self.text_threshold = text_threshold
        self.response_budget = response_budget
        self.condense_fn = condense_fn

    def _rewrite(self, messages: list[Any]) -> tuple[list[Any], int, int]:
        return summarize_segment(
            messages,
            text_threshold=self.text_threshold,
            response_budget=self.response_budget,
            condense_fn=self.condense_fn,
        )

    def _find_best(self, hashes: list[str], limit: int) -> dict | None:
        for entry in self.store.entries():
            k = entry["len"]
            if 0 < k <= limit and entry.get("hash") == hashes[k - 1]:
                return entry
        return None

    def _summarize_parts_list(self, parts: list[Any]) -> tuple[list[Any], int, int]:
        condense_fn = self.condense_fn or _default_condense
        raw_chars = sum(len(_dumps(p)) for p in parts)
        out_parts = [
            _summarize_part(
                p,
                text_threshold=self.text_threshold,
                response_budget=self.response_budget,
                condense_fn=condense_fn,
            )
            if isinstance(p, dict)
            else p
            for p in parts
        ]
        out_chars = sum(len(_dumps(p)) for p in out_parts)
        return out_parts, raw_chars, out_chars

    def _summarize_tail_oversized(self, parts: list[Any]) -> list[Any]:
        condense_fn = self.condense_fn or _default_condense
        threshold = max(self.min_chars // 2, self.response_budget * 2)
        out: list[Any] = []
        for p in parts:
            if isinstance(p, dict) and len(_dumps(p)) > threshold:
                out.append(
                    _summarize_part(
                        p,
                        text_threshold=self.text_threshold,
                        response_budget=self.response_budget,
                        condense_fn=condense_fn,
                    )
                )
            else:
                out.append(p)
        return out

    def _apply_parts_frozen(
        self, msg: Any, *, tail_parts: int = DEFAULT_TAIL_PARTS
    ) -> tuple[Any, dict[str, Any]]:
        """Freeze rewritten parts[:cutoff] in FrozenPrefixStore for n < 3 payloads."""
        if not isinstance(msg, dict) or not isinstance(msg.get("parts"), list) or not msg["parts"]:
            return msg, {"boundary": 0, "fresh": False, "extended": False, "raw_chars": 0, "out_chars": 0, "prefix_saved_chars": 0}
        parts = msg["parts"]
        cutoff = max(0, len(parts) - tail_parts) if len(parts) > tail_parts else len(parts)
        if cutoff == 0:
            new_tail = self._summarize_tail_oversized(parts)
            raw_c = sum(len(_dumps(p)) for p in parts)
            out_c = sum(len(_dumps(p)) for p in new_tail)
            return {**msg, "parts": new_tail}, {
                "boundary": 0,
                "fresh": out_c < raw_c,
                "extended": False,
                "raw_chars": raw_c if out_c < raw_c else 0,
                "out_chars": out_c if out_c < raw_c else 0,
                "prefix_saved_chars": 0,
            }

        p_hashes = prefix_hashes(parts, seed=b"parts\x00")
        best = self._find_best(p_hashes, len(parts))
        if best is None:
            head_parts, raw_c, out_c = self._summarize_parts_list(parts[:cutoff])
            self.store.put(p_hashes[cutoff - 1], cutoff, head_parts, raw_chars=raw_c, out_chars=out_c)
            tail_out = self._summarize_tail_oversized(parts[cutoff:])
            return {**msg, "parts": head_parts + tail_out}, {
                "boundary": cutoff,
                "fresh": True,
                "extended": False,
                "raw_chars": raw_c,
                "out_chars": out_c,
                "prefix_saved_chars": 0,
            }

        k = best["len"]
        if k >= cutoff or (cutoff - k < self.extend_min):
            saved = max(0, int(best.get("raw_chars", 0)) - int(best.get("out_chars", 0)))
            return {**msg, "parts": best["messages"] + parts[k:]}, {
                "boundary": k,
                "fresh": False,
                "extended": False,
                "raw_chars": 0,
                "out_chars": 0,
                "prefix_saved_chars": saved,
            }

        seg, raw_c, out_c = self._summarize_parts_list(parts[k:cutoff])
        combined = best["messages"] + seg
        total_raw = int(best.get("raw_chars", 0)) + raw_c
        total_out = int(best.get("out_chars", 0)) + out_c
        self.store.put(p_hashes[cutoff - 1], cutoff, combined, raw_chars=total_raw, out_chars=total_out)
        tail_out = self._summarize_tail_oversized(parts[cutoff:])
        return {**msg, "parts": combined + tail_out}, {
            "boundary": cutoff,
            "fresh": False,
            "extended": True,
            "raw_chars": raw_c,
            "out_chars": out_c,
            "prefix_saved_chars": 0,
        }

    def apply(self, contents: list[Any]) -> dict[str, Any]:
        """Rewrite history; return {'contents': [...], stats...}.

        The rewritten prefix is byte-stable across calls as the history grows,
        and also triggers dynamically when payload size exceeds ``min_chars``
        even if ``len(contents) < min_messages``.
        """
        n = len(contents)
        stats: dict[str, Any] = {
            "messages": n,
            "boundary": 0,
            "extended": False,
            "fresh": False,
            "raw_chars": 0,
            "out_chars": 0,
            "prefix_saved_chars": 0,
        }
        if n == 0:
            stats["skipped"] = True
            return {"contents": contents, **stats}

        size_triggered = False
        total_chars = 0
        if n < self.min_messages:
            total_chars = sum(len(_dumps(m)) for m in contents)
            if total_chars < self.min_chars:
                stats["skipped"] = True
                return {"contents": contents, **stats}
            size_triggered = True

        # Frozen parts-level condensation when there are very few messages (n=1 or n=2)
        if size_triggered and n < 3:
            if n == 1:
                new_msg, pstats = self._apply_parts_frozen(contents[0])
                out_contents = [new_msg]
                if not pstats["fresh"] and not pstats["extended"] and pstats["boundary"] == 0:
                    stats["skipped"] = True
                    return {"contents": contents, **stats}
                stats.update(pstats)
                return {"contents": out_contents, **stats}

            # n == 2: freeze message 0 via message-level hash + freeze message 1 parts prefix
            m0_hashes = prefix_hashes(contents[:1])
            best0 = self._find_best(m0_hashes, 1)
            raw0 = out0 = 0
            saved0 = 0
            fresh0 = False
            if best0 is None:
                head0, raw0, out0 = self._rewrite(contents[:1])
                self.store.put(m0_hashes[0], 1, head0, raw_chars=raw0, out_chars=out0)
                fresh0 = True
            else:
                head0 = best0["messages"]
                saved0 = max(0, int(best0.get("raw_chars", 0)) - int(best0.get("out_chars", 0)))

            new_m1, pstats = self._apply_parts_frozen(contents[1])
            stats.update(
                boundary=max(1, int(pstats["boundary"])),
                fresh=fresh0 or pstats["fresh"],
                extended=pstats["extended"],
                raw_chars=raw0 + pstats["raw_chars"],
                out_chars=out0 + pstats["out_chars"],
                prefix_saved_chars=saved0 + pstats["prefix_saved_chars"],
            )
            return {"contents": head0 + [new_m1], **stats}

        hashes = prefix_hashes(contents)
        effective_tail = min(self.tail_keep, max(2, n // 3)) if size_triggered else self.tail_keep
        target = max(0, n - effective_tail)
        if target == 0:
            stats["skipped"] = True
            return {"contents": contents, **stats}

        # Longest stored rewrite whose key equals the chain hash of this
        # history's prefix of the same length (content-anchored match).
        best = self._find_best(hashes, n)

        if best is None:
            rewritten, raw, out = self._rewrite(contents[:target])
            self.store.put(hashes[target - 1], target, rewritten, raw_chars=raw, out_chars=out)
            stats.update(boundary=target, fresh=True, raw_chars=raw, out_chars=out)
            return {"contents": rewritten + contents[target:], **stats}

        k = best["len"]
        if k >= target or (target - k < self.extend_min):
            # Already covered or below extend_min: keep frozen boundary (cache stays hot).
            saved = max(0, int(best.get("raw_chars", 0)) - int(best.get("out_chars", 0)))
            stats.update(boundary=k, raw_chars=0, out_chars=0, prefix_saved_chars=saved)
            return {"contents": best["messages"] + contents[k:], **stats}

        # Boundary can advance only in extend_min-sized steps (one cache miss each).
        seg, raw, out = self._rewrite(contents[k:target])
        combined = best["messages"] + seg
        total_raw = int(best.get("raw_chars", 0)) + raw
        total_out = int(best.get("out_chars", 0)) + out
        self.store.put(hashes[target - 1], target, combined, raw_chars=total_raw, out_chars=total_out)
        stats.update(boundary=target, extended=True, raw_chars=raw, out_chars=out)
        return {"contents": combined + contents[target:], **stats}


def _hash_of(messages: list[Any], k: int) -> str:
    h = hashlib.sha256()
    for msg in messages[:k]:
        h.update(_dumps(msg).encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()
