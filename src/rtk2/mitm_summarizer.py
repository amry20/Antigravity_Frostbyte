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


def prefix_hashes(messages: list[Any]) -> list[str]:
    """Chain hashes: element i = sha256 of serialized messages[0..i]. O(n)."""
    hashes: list[str] = []
    h = hashlib.sha256()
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
        name = fr.get("name", "")
        resp = fr.get("response")
        rendered = resp if isinstance(resp, str) else _dumps(resp)
        if len(rendered) <= response_budget:
            return part
        condensed = condense_fn(rendered, response_budget)
        if not condensed:
            condensed = rendered[: response_budget - 1] + "…"
        fr["response"] = {
            "rtk2_mitm_summary": True,
            "original_bytes": len(rendered.encode("utf-8")),
            "output": condensed,
        }
        return {"functionResponse": fr}

    text = part.get("text")
    if isinstance(text, str) and len(text) > text_threshold:
        condensed = condense_fn(text, text_threshold)
        if condensed:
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

    def __init__(self, path: Path, max_entries: int = 200) -> None:
        self.path = path
        self.max_entries = max_entries
        self._data: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if self.path.is_file():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = {}
            if isinstance(data, dict):
                self._data = data
        self._data = {k: v for k, v in self._data.items() if isinstance(v, dict) and isinstance(v.get("messages"), list)}

    def entries(self) -> list[dict]:
        return list(self._data.values())

    def get(self, prefix_hash: str) -> dict | None:
        return self._data.get(prefix_hash)

    def put(self, prefix_hash: str, length: int, messages: list[Any]) -> None:
        self._data[prefix_hash] = {"hash": prefix_hash, "len": length, "messages": messages}
        while len(self._data) > self.max_entries:
            self._data.pop(next(iter(self._data)))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False), encoding="utf-8")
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

    def _summarize_parts_tail(self, msg: Any, *, tail_parts: int = DEFAULT_TAIL_PARTS) -> Any:
        if not isinstance(msg, dict):
            return msg
        parts = msg.get("parts")
        if not isinstance(parts, list) or not parts:
            return msg
        condense_fn = self.condense_fn or _default_condense
        cutoff = max(0, len(parts) - tail_parts) if len(parts) > tail_parts else len(parts)
        new_parts = []
        for idx, p in enumerate(parts):
            if not isinstance(p, dict):
                new_parts.append(p)
                continue
            if idx < cutoff:
                new_parts.append(
                    _summarize_part(
                        p,
                        text_threshold=self.text_threshold,
                        response_budget=self.response_budget,
                        condense_fn=condense_fn,
                    )
                )
            else:
                # Only condense oversized tail parts if the whole message is huge
                part_len = len(_dumps(p))
                if part_len > max(self.min_chars // 2, self.response_budget * 2):
                    new_parts.append(
                        _summarize_part(
                            p,
                            text_threshold=self.text_threshold,
                            response_budget=self.response_budget,
                            condense_fn=condense_fn,
                        )
                    )
                else:
                    new_parts.append(p)
        return {**msg, "parts": new_parts}

    def apply(self, contents: list[Any]) -> dict[str, Any]:
        """Rewrite history; return {'contents': [...], stats...}.

        The rewritten prefix is byte-stable across calls as the history grows,
        and also triggers dynamically when payload size exceeds ``min_chars``
        even if ``len(contents) < min_messages``.
        """
        n = len(contents)
        stats = {
            "messages": n,
            "boundary": 0,
            "extended": False,
            "fresh": False,
            "raw_chars": 0,
            "out_chars": 0,
        }
        if n == 0:
            stats["skipped"] = True
            return {"contents": contents, **stats}

        size_triggered = False
        if n < self.min_messages:
            total_chars = sum(len(_dumps(m)) for m in contents)
            if total_chars < self.min_chars:
                stats["skipped"] = True
                return {"contents": contents, **stats}
            size_triggered = True

        # Dynamic parts-level condensation when there are very few messages (e.g. n=1 or n=2)
        if size_triggered and n < 3:
            raw_chars = sum(len(_dumps(m)) for m in contents)
            if n == 1:
                out_contents = [self._summarize_parts_tail(contents[0])]
            else:
                head_rewritten, _, _ = self._rewrite(contents[:1])
                out_contents = head_rewritten + [self._summarize_parts_tail(contents[1])]
            out_chars = sum(len(_dumps(m)) for m in out_contents)
            if out_chars >= raw_chars:
                stats["skipped"] = True
                return {"contents": contents, **stats}
            stats.update(boundary=n, fresh=True, raw_chars=raw_chars, out_chars=out_chars)
            return {"contents": out_contents, **stats}

        hashes = prefix_hashes(contents)
        effective_tail = min(self.tail_keep, max(2, n // 3)) if size_triggered else self.tail_keep
        target = max(0, n - effective_tail)
        if target == 0:
            stats["skipped"] = True
            return {"contents": contents, **stats}

        # Longest stored rewrite whose key equals the chain hash of this
        # history's prefix of the same length (content-anchored match).
        best: dict | None = None
        for entry in sorted(self.store.entries(), key=lambda e: -e["len"]):
            k = entry["len"]
            if 0 < k <= n and entry.get("hash") == hashes[k - 1]:
                best = entry
                break

        if best is None:
            rewritten, raw, out = self._rewrite(contents[:target])
            self.store.put(_hash_of(contents, target), target, rewritten)
            stats.update(boundary=target, fresh=True, raw_chars=raw, out_chars=out)
            return {"contents": rewritten + contents[target:], **stats}

        k = best["len"]
        if k >= target:
            # Already covered; serve frozen rewrite + untouched tail.
            stats.update(boundary=k, raw_chars=0, out_chars=0)
            return {"contents": best["messages"] + contents[k:], **stats}

        # Boundary can advance only in extend_min-sized steps (one cache miss each).
        if target - k >= self.extend_min:
            seg, raw, out = self._rewrite(contents[k:target])
            combined = best["messages"] + seg
            self.store.put(_hash_of(contents, target), target, combined)
            stats.update(boundary=target, extended=True, raw_chars=raw, out_chars=out)
            return {"contents": combined + contents[target:], **stats}

        # Not enough new material: keep the old boundary (cache stays hot).
        stats.update(boundary=k, raw_chars=0, out_chars=0)
        return {"contents": best["messages"] + contents[k:], **stats}


def _hash_of(messages: list[Any], k: int) -> str:
    h = hashlib.sha256()
    for msg in messages[:k]:
        h.update(_dumps(msg).encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()
