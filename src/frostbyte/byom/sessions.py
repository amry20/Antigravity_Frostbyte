"""Stable BYOM conversation identities and bounded, restart-safe lifecycle state."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from ..prompt_inspector import extract_session_pin_key
from ..state_store import atomic_write_json, read_json_dict

_SID = re.compile(r"\bfb_sid=([A-Za-z0-9_-]+)")
_CONVERSATION = re.compile(r"Conversation ID:\s*([A-Za-z0-9_-]+)", re.IGNORECASE)


def conversation_key(request: dict[str, Any]) -> str:
    """Prefer explicit identity; never fall back to a shared model name or random ID.

    Without client identity the initial message is the best available anchor.
    Identical anonymous initial messages cannot be distinguished reliably.
    """
    contents = request.get("contents") or []
    system = request.get("systemInstruction") or request.get("system_instruction") or {}
    texts = [p.get("text", "") for p in system.get("parts", []) if isinstance(p, dict)] if isinstance(system, dict) else []
    for msg in contents[:4]:
        if isinstance(msg, dict):
            texts.extend(p.get("text", "") for p in msg.get("parts", []) if isinstance(p, dict))
    for pattern, prefix in ((_CONVERSATION, "conv:"), (_SID, "sid:")):
        for text in texts:
            match = pattern.search(text) if isinstance(text, str) else None
            if match:
                return prefix + match.group(1)
    return extract_session_pin_key(request, contents)


def prefix_digest(contents: list[Any], cutoff: int) -> str:
    raw = json.dumps(contents[:cutoff], sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class SessionLifecycle:
    """Called under optimizer lock; persist only bounded lifecycle metadata."""

    def __init__(self, path: Path) -> None:
        self.path = path
        raw = read_json_dict(path) or {}
        self.entries = {
            key: value for key, value in raw.items()
            if isinstance(key, str) and isinstance(value, dict)
            and isinstance(value.get("last_seen"), (int, float))
        }
        self.restarted = set(self.entries)

    def touch(self, key: str, now: float) -> tuple[dict[str, Any], float | None, bool]:
        entry = self.entries.setdefault(key, {})
        previous = entry.get("last_seen")
        idle = max(0.0, now - previous) if isinstance(previous, (int, float)) else None
        restarted = key in self.restarted
        self.restarted.discard(key)
        entry["last_seen"] = now
        return entry, idle, restarted

    def save(self) -> None:
        self.entries = dict(sorted(self.entries.items(), key=lambda item: item[1].get("last_seen", 0), reverse=True)[:128])
        self.restarted.intersection_update(self.entries)
        try:
            atomic_write_json(self.path, self.entries, separators=(",", ":"))
        except OSError:
            pass


def is_user_boundary(contents: list[Any]) -> bool:
    if not contents or not isinstance(contents[-1], dict) or contents[-1].get("role") not in {"user", "human"}:
        return False
    return not any(
        isinstance(part, dict) and any(key in part for key in (
            "functionCall", "function_call", "functionResponse", "function_response",
        )) for part in contents[-1].get("parts", [])
    )


def cache_ttl(mitm_dir: Path, model: str) -> float:
    """Use local empirical overrides; unknown providers get a conservative 30m TTL."""
    overrides = read_json_dict(mitm_dir / "model_cache_ttl.json") or {}
    valid = {key.lower(): float(value) for key, value in overrides.items()
             if isinstance(key, str) and isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0}
    name = model.lower()
    if name in valid:
        return valid[name]
    for key in sorted(valid, key=len, reverse=True):
        if key and key in name:
            return valid[key]
    return 1800.0
