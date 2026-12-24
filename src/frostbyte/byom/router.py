"""Smart router, sliding-window rate limiter, circuit breaker, and fallback ordering."""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

from .config import BYOMConfig, BYOMModelConfig, BYOMProviderConfig

VALID_EFFORT_SUFFIXES = frozenset({"off", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"})
DEFAULT_FALLBACK_STATUSES = frozenset({408, 429, 500, 502, 503, 504, 529})


@dataclass(frozen=True)
class ResolvedTarget:
    provider: BYOMProviderConfig
    model: BYOMModelConfig
    effort: str = ""
    skip_cache: bool = False
    reason: str = "direct"

    @property
    def ref(self) -> str:
        return f"{self.provider.id}/{self.model.id}"


class CircuitBreaker:
    """Per-provider/model circuit breaker with half-open single-probe recovery."""

    def __init__(self, *, failure_threshold: int = 3, cooldown_seconds: float = 30.0) -> None:
        self._lock = threading.Lock()
        self._failure_threshold = max(1, failure_threshold)
        self._cooldown = max(1.0, cooldown_seconds)
        self._failures: dict[str, int] = {}
        self._open_until: dict[str, float] = {}
        self._half_open_in_flight: set[str] = set()

    def allow(self, key: str) -> tuple[bool, bool]:
        """Return ``(allowed, is_half_open_probe)``."""
        now = time.monotonic()
        with self._lock:
            until = self._open_until.get(key, 0.0)
            if now < until:
                return False, False
            if until > 0.0:
                if key in self._half_open_in_flight:
                    return False, False
                self._half_open_in_flight.add(key)
                return True, True
            return True, False

    def record_success(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
            self._open_until.pop(key, None)
            self._half_open_in_flight.discard(key)

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._half_open_in_flight.discard(key)
            count = self._failures.get(key, 0) + 1
            self._failures[key] = count
            if count >= self._failure_threshold:
                self._open_until[key] = now + self._cooldown

    def is_open(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            return now < self._open_until.get(key, 0.0)

    def snapshot(self) -> dict[str, dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            out: dict[str, dict[str, Any]] = {}
            for key in set(self._failures) | set(self._open_until):
                rem = max(0.0, self._open_until.get(key, 0.0) - now)
                out[key] = {
                    "failures": self._failures.get(key, 0),
                    "open": rem > 0.0,
                    "cooldown_remaining_sec": round(rem, 1),
                }
            return out


class SlidingRateLimiter:
    """Sliding 60-second RPM + concurrency guardrail."""

    def __init__(self, *, max_rpm: int = 120, max_concurrent: int = 16) -> None:
        self._lock = threading.Lock()
        self._max_rpm = max(1, max_rpm)
        self._max_concurrent = max(1, max_concurrent)
        self._timestamps: deque[float] = deque()
        self._in_flight = 0

    def acquire(self) -> tuple[bool, str]:
        now = time.monotonic()
        with self._lock:
            while self._timestamps and now - self._timestamps[0] >= 60.0:
                self._timestamps.popleft()
            if self._in_flight >= self._max_concurrent:
                return False, f"max_concurrent ({self._max_concurrent}) reached"
            if len(self._timestamps) >= self._max_rpm:
                return False, f"max_rpm ({self._max_rpm}) reached"
            self._timestamps.append(now)
            self._in_flight += 1
            return True, ""

    def release(self) -> None:
        with self._lock:
            if self._in_flight > 0:
                self._in_flight -= 1

    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight


def split_model_effort(model_ref: str) -> tuple[str, str]:
    """Split optional ``@effort`` suffix (e.g. ``ollama/qwen3@high`` -> ``('ollama/qwen3', 'high')``)."""
    clean = (model_ref or "").strip()
    if "@" not in clean:
        return clean, ""
    base, suffix = clean.rsplit("@", 1)
    if suffix.lower() in VALID_EFFORT_SUFFIXES:
        # Strip optional collision marker @~byom(-N) if present before @effort.
        if "@~byom" in base:
            base = base.split("@~byom", 1)[0]
        return base, suffix.lower()
    return clean, ""


def _request_has_media(body: dict[str, Any]) -> tuple[bool, bool]:
    """Return ``(has_image, has_video)`` by scanning Gemini ``contents`` parts."""
    has_img = False
    has_vid = False
    for msg in body.get("contents") or []:
        if not isinstance(msg, dict):
            continue
        for part in msg.get("parts") or []:
            if not isinstance(part, dict):
                continue
            blob = part.get("inlineData") or part.get("inline_data") or part.get("fileData") or part.get("file_data")
            if isinstance(blob, dict):
                mime = str(blob.get("mimeType") or blob.get("mime_type") or "").lower()
                if mime.startswith("image/"):
                    has_img = True
                elif mime.startswith("video/"):
                    has_vid = True
    return has_img, has_vid


def _is_background_request(body: dict[str, Any]) -> bool:
    """Detect non-interactive utility calls (no tools, no media, <= ~4000 est tokens)."""
    if body.get("tools"):
        return False
    has_img, has_vid = _request_has_media(body)
    if has_img or has_vid:
        return False
    contents = body.get("contents")
    if not isinstance(contents, list) or len(contents) > 3:
        return False
    total_chars = 0
    for msg in contents:
        if isinstance(msg, dict):
            for part in msg.get("parts") or []:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    total_chars += len(part["text"])
    return 0 < total_chars <= 16000


def should_fallback_status(status_code: int, extra_statuses: list[int] | None = None) -> bool:
    """Return True if *status_code* should trigger fallback to the next candidate."""
    if status_code == 499:
        return False
    if status_code in DEFAULT_FALLBACK_STATUSES or status_code >= 500:
        return True
    if extra_statuses and status_code in extra_statuses:
        return True
    return False


class ModelRouter:
    """Resolves Gemini wire model refs to ordered provider/model fallback targets."""

    def __init__(self, cfg: BYOMConfig, *, breaker: CircuitBreaker | None = None) -> None:
        self.cfg = cfg
        self.breaker = breaker or CircuitBreaker()
        self._by_ref: dict[str, tuple[BYOMProviderConfig, BYOMModelConfig]] = {}
        self._by_alias: dict[str, tuple[BYOMProviderConfig, BYOMModelConfig]] = {}
        self._by_id: dict[str, tuple[BYOMProviderConfig, BYOMModelConfig]] = {}
        self._rebuild_index()

    def _rebuild_index(self) -> None:
        self._by_ref.clear()
        self._by_alias.clear()
        self._by_id.clear()
        for p in self.cfg.providers:
            if not p.enabled:
                continue
            for m in p.models:
                if not m.enabled:
                    continue
                pair = (p, m)
                self._by_ref[f"{p.id}/{m.id}".lower()] = pair
                self._by_ref[f"byom/{p.id}/{m.id}".lower()] = pair
                alias = m.effective_alias()
                self._by_alias.setdefault(alias, pair)
                self._by_alias.setdefault(f"byom/{alias}", pair)
                self._by_id.setdefault(m.id.lower(), pair)

    def resolve_explicit(self, model_ref: str) -> tuple[BYOMProviderConfig, BYOMModelConfig, str] | None:
        base, effort = split_model_effort(model_ref)
        key = base.strip().lower()
        for lookup in (self._by_ref, self._by_alias, self._by_id):
            hit = lookup.get(key)
            if hit is not None:
                return hit[0], hit[1], effort
        return None

    def plan_targets(
        self,
        model_ref: str,
        body: dict[str, Any],
        *,
        subagent_mode: str = "",
        is_compaction: bool = False,
    ) -> list[ResolvedTarget]:
        """Build ordered list of primary + fallback targets honoring circuit breakers."""
        routing = self.cfg.routing
        candidates: list[ResolvedTarget] = []
        seen_refs: set[str] = set()

        def add_ref(ref: str, *, effort_override: str = "", skip_cache: bool = False, reason: str = "direct") -> None:
            resolved = self.resolve_explicit(ref)
            if resolved is None:
                return
            p, m, eff = resolved
            full_ref = f"{p.id}/{m.id}".lower()
            if full_ref in seen_refs:
                return
            seen_refs.add(full_ref)
            candidates.append(
                ResolvedTarget(
                    provider=p,
                    model=m,
                    effort=effort_override or eff,
                    skip_cache=skip_cache,
                    reason=reason,
                )
            )

        # 1. Background guard (decoupled from compaction).
        if not is_compaction and routing.background_model and _is_background_request(body):
            add_ref(routing.background_model, effort_override="minimal", skip_cache=True, reason="background_guard")

        # 2. Subagent mode override.
        if routing.subagent_routing_enabled and subagent_mode:
            override = routing.subagent_routes.get(subagent_mode.strip().lower(), "")
            if override:
                add_ref(override, reason=f"subagent:{subagent_mode}")

        # 3. Direct lookup (with multimodal reroute if needed).
        primary = self.resolve_explicit(model_ref)
        if primary is not None:
            p, m, eff = primary
            has_img, has_vid = _request_has_media(body)
            needs_mm = (has_img and not m.supports_images) or (has_vid and not m.supports_video)
            if needs_mm and routing.multimodal_auto_route and routing.multimodal_model:
                add_ref(routing.multimodal_model, effort_override=eff, reason="multimodal_reroute")
            add_ref(model_ref, skip_cache=is_compaction, reason="compaction" if is_compaction else "direct")

        # 4. Configured fallback order.
        for fb in routing.fallback_order:
            add_ref(fb, reason="fallback")

        # Order healthy/closed breakers before currently open breakers.
        closed = [c for c in candidates if not self.breaker.is_open(c.ref)]
        opened = [c for c in candidates if self.breaker.is_open(c.ref)]
        return closed + opened
