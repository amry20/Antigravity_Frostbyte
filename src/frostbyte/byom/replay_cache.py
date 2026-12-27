"""Bounded in-memory LRU + TTL ReplayCache for provider thinking/reasoning replay.

Matches agy-byom's protocol invariant: provider-specific thinking signatures
and reasoning blobs are NEVER smuggled through Gemini ``Part.thoughtSignature``
and are NEVER persisted to disk.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from typing import Any

DEFAULT_REPLAY_ENTRIES = 4096
DEFAULT_REPLAY_BYTES = 32 * 1024 * 1024  # 32 MiB
DEFAULT_REPLAY_TTL_SEC = 24 * 3600.0


def is_synthetic_thought_signature(sig: str) -> bool:
    """Return True if *sig* is a legacy synthetic BYOM marker that must be stripped."""
    if not sig:
        return False
    return sig.startswith(("agy-openai-reasoning-v1:", "agy-anthropic-sig-v1:", "agy-raw-sig-v1:", "fb-byom-sig-v1:"))


def _tool_key(prefix: str, call_id: str, name: str, args: Any) -> str:
    clean_id = (call_id or "").strip()
    if clean_id:
        return f"{prefix}:id:{clean_id}"
    raw = json.dumps(args or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(f"{name}\x00{raw}".encode("utf-8", errors="replace")).hexdigest()
    return f"{prefix}:args:{digest}"


class ReplayCache:
    """Thread-safe bounded LRU + TTL cache for provider reasoning/thinking replay."""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_REPLAY_ENTRIES,
        max_bytes: int = DEFAULT_REPLAY_BYTES,
        ttl_seconds: float = DEFAULT_REPLAY_TTL_SEC,
    ) -> None:
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, tuple[bytes, int, float]] = OrderedDict()
        self._bytes = 0
        self._max_entries = max(1, int(max_entries))
        self._max_bytes = max(1024, int(max_bytes))
        self._ttl = max(1.0, float(ttl_seconds))

    def _prune_expired_locked(self, now: float) -> None:
        expired = [k for k, (_, _, exp) in self._entries.items() if now >= exp]
        for k in expired:
            _, sz, _ = self._entries.pop(k)
            self._bytes -= sz

    def put(self, key: str, data: bytes) -> None:
        if not key or not data:
            return
        size = len(key.encode("utf-8")) + len(data)
        if size > self._max_bytes:
            return
        now = time.monotonic()
        with self._lock:
            self._prune_expired_locked(now)
            old = self._entries.pop(key, None)
            if old is not None:
                self._bytes -= old[1]
            self._entries[key] = (bytes(data), size, now + self._ttl)
            self._bytes += size
            while len(self._entries) > self._max_entries or self._bytes > self._max_bytes:
                _, (_, old_sz, _) = self._entries.popitem(last=False)
                self._bytes -= old_sz

    def get(self, key: str) -> bytes | None:
        if not key:
            return None
        now = time.monotonic()
        with self._lock:
            self._prune_expired_locked(now)
            entry = self._entries.get(key)
            if entry is None:
                return None
            self._entries.move_to_end(key)
            return entry[0]

    def store_anthropic_thinking(self, call_id: str, name: str, args: Any, thinking: str, signature: str) -> None:
        if not signature:
            return
        blob = json.dumps({"thinking": thinking, "signature": signature}, ensure_ascii=False).encode("utf-8")
        self.put(_tool_key("anthropic", call_id, name, args), blob)

    def lookup_anthropic_thinking(self, call_id: str, name: str, args: Any) -> dict[str, str] | None:
        raw = self.get(_tool_key("anthropic", call_id, name, args))
        if not raw:
            return None
        try:
            obj = json.loads(raw.decode("utf-8"))
            if isinstance(obj, dict) and isinstance(obj.get("signature"), str):
                return {"thinking": str(obj.get("thinking") or ""), "signature": obj["signature"]}
        except Exception:
            pass
        return None

    def store_openai_reasoning(self, call_id: str, name: str, args: Any, reasoning_text: str) -> None:
        if not reasoning_text:
            return
        self.put(_tool_key("openai", call_id, name, args), reasoning_text.encode("utf-8"))

    def lookup_openai_reasoning(self, call_id: str, name: str, args: Any) -> str | None:
        raw = self.get(_tool_key("openai", call_id, name, args))
        if not raw:
            return None
        return raw.decode("utf-8", errors="replace")

    def store_responses_reasoning(self, call_id: str, name: str, args: Any, items: list[dict[str, Any]]) -> None:
        clean = [it for it in (items or []) if isinstance(it, dict) and it.get("encrypted_content")]
        if not clean:
            return
        blob = json.dumps(clean, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.put(_tool_key("responses", call_id, name, args), blob)

    def lookup_responses_reasoning(self, call_id: str, name: str, args: Any) -> list[dict[str, Any]]:
        raw = self.get(_tool_key("responses", call_id, name, args))
        if not raw:
            return []
        try:
            obj = json.loads(raw.decode("utf-8"))
            if isinstance(obj, list):
                return [it for it in obj if isinstance(it, dict) and it.get("encrypted_content")]
        except Exception:
            pass
        return []

    def store_google_thought_signature(self, call_id: str, name: str, args: Any, signature: str) -> None:
        clean = (signature or "").strip()
        if not clean or is_synthetic_thought_signature(clean):
            return
        self.put(_tool_key("google_sig", call_id, name, args), clean.encode("utf-8"))

    def lookup_google_thought_signature(self, call_id: str, name: str, args: Any) -> str | None:
        raw = self.get(_tool_key("google_sig", call_id, name, args))
        if not raw:
            return None
        return raw.decode("utf-8", errors="replace")

    def scoped(self, scope: str) -> ReplayCache:
        """Share one global byte/TTL budget while isolating provider/session keys."""
        return _ScopedReplayCache(self, scope)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._bytes = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"entries": len(self._entries), "bytes": self._bytes}


class _ScopedReplayCache(ReplayCache):
    """A non-owning namespace view; reasoning bytes remain memory-only."""

    def __init__(self, parent: ReplayCache, scope: str) -> None:
        self.parent = parent
        self.prefix = hashlib.sha256(scope.encode("utf-8")).hexdigest() + ":"

    def put(self, key: str, data: bytes) -> None:
        self.parent.put(self.prefix + key, data)

    def get(self, key: str) -> bytes | None:
        return self.parent.get(self.prefix + key)

    def clear(self) -> None:
        with self.parent._lock:
            for key in [k for k in self.parent._entries if k.startswith(self.prefix)]:
                _, size, _ = self.parent._entries.pop(key)
                self.parent._bytes -= size

    def stats(self) -> dict[str, int]:
        with self.parent._lock:
            entries = [v for k, v in self.parent._entries.items() if k.startswith(self.prefix)]
            return {"entries": len(entries), "bytes": sum(v[1] for v in entries)}


default_replay_cache = ReplayCache()
