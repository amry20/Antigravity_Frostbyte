"""Smart router, sliding-window rate limiter, circuit breaker, and fallback ordering."""

from __future__ import annotations

import json
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

from .config import BYOMConfig, BYOMModelConfig, BYOMProviderConfig

VALID_EFFORT_SUFFIXES = frozenset({"off", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"})
DEFAULT_FALLBACK_STATUSES = frozenset({408, 429, 500, 502, 503, 504, 529})

ERR_QUOTA = "QUOTA"
ERR_AUTH = "AUTH"
ERR_THOUGHT_SIG = "THOUGHT_SIG"
ERR_CONTEXT = "CONTEXT"
ERR_MODERATION = "MODERATION"
ERR_TOOL_PROTO = "TOOL_PROTO"
ERR_NOT_FOUND = "NOT_FOUND"
ERR_CANCELED = "CANCELED"
ERR_TIMEOUT = "TIMEOUT"
ERR_NETWORK = "NETWORK"
ERR_BAD_REQUEST = "BAD_REQUEST"
ERR_UPSTREAM = "UPSTREAM"

_CONTEXT_OVERFLOW_SIGNALS = (
    "exceed_context_size_error",
    "context_length_exceeded",
    "maximum context length",
    "exceeds the available context size",
    "prompt is too long",
    "too many tokens",
    "input is too long",
)
_MODERATION_SIGNALS = (
    "data_inspection_failed",
    "content_filter",
    "content_policy_violation",
    "inappropriate content",
    "flagged by the safety",
    "responsible ai",
)
_THOUGHT_SIG_SIGNALS = ("thought_signature", "thought signature")
_TOOL_PROTO_SIGNALS = ("tool call id", "tool_use_id", "tool_call_id", "not found in map")
_QUOTA_SIGNALS = (
    "resource_exhausted",
    "resource has been exhausted",
    "quota",
    "rate limit",
    "rate_limit",
    "too many requests",
    "insufficient balance",
    "insufficient_quota",
    "credits",
)
_NETWORK_SIGNALS = (
    "upstream network error",
    "no such host",
    "connection refused",
    "connection reset",
    "actively refused",
    "forcibly closed",
    "broken pipe",
    "eof",
    "tls handshake",
    "i/o timeout",
    "socket hang up",
)
_CUSTOMIZATION_TAG_RE = re.compile(r"<(?:user_rules|workspace_rules|custom_instructions)>.*?</(?:user_rules|workspace_rules|custom_instructions)>", re.S | re.I)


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


def _contains_any(haystack: str, needles: tuple[str, ...]) -> bool:
    return any(n in haystack for n in needles)


def parse_upstream_error_message(raw: str, *, max_chars: int = 280) -> str:
    """Extract a clean human-readable message from JSON/SSE/plain upstream errors."""
    body = (raw or "").strip()
    if not body:
        return ""
    if body.startswith("data:"):
        body = body[5:].strip()
    try:
        parsed = json.loads(body)
        if isinstance(parsed, list) and parsed:
            parsed = parsed[0]
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or err.get("detail") or err.get("code") or "").strip()
                if msg:
                    return " ".join(msg.split())[:max_chars]
            elif isinstance(err, str) and err.strip():
                return " ".join(err.split())[:max_chars]
            msg = str(parsed.get("message") or parsed.get("detail") or "").strip()
            if msg:
                return " ".join(msg.split())[:max_chars]
    except Exception:
        pass
    return " ".join(body.split())[:max_chars]


def classify_upstream_error(status_code: int, err_body: str = "") -> str:
    """Classify an upstream failure into a stable ErrorClass bucket."""
    low = (err_body or "").lower()
    if status_code == 499:
        return ERR_CANCELED
    if status_code in {408, 504}:
        return ERR_TIMEOUT
    if _contains_any(low, _CONTEXT_OVERFLOW_SIGNALS):
        return ERR_CONTEXT
    if _contains_any(low, _MODERATION_SIGNALS):
        return ERR_MODERATION
    if _contains_any(low, _THOUGHT_SIG_SIGNALS):
        return ERR_THOUGHT_SIG
    if _contains_any(low, _TOOL_PROTO_SIGNALS):
        return ERR_TOOL_PROTO
    if status_code in {401, 403}:
        return ERR_AUTH
    if status_code == 404:
        return ERR_NOT_FOUND
    if status_code == 429 or _contains_any(low, _QUOTA_SIGNALS):
        return ERR_QUOTA
    if _contains_any(low, _NETWORK_SIGNALS):
        return ERR_NETWORK
    if status_code == 400 or status_code == 422:
        return ERR_BAD_REQUEST
    return ERR_UPSTREAM


def is_breaker_neutral_error(err_class: str) -> bool:
    """Moderation blocks and client cancellations must never trip the circuit breaker."""
    return err_class in {ERR_MODERATION, ERR_CANCELED}


def is_payload_error(err_class: str) -> bool:
    """Errors caused by request/payload incompatibility (capped at 1 fallback hop)."""
    return err_class in {ERR_BAD_REQUEST, ERR_THOUGHT_SIG, ERR_TOOL_PROTO}


def detect_subagent_mode(body: dict[str, Any]) -> str:
    """Detect Antigravity subagent mode from system prompt, tools, and user prompt."""
    if not isinstance(body, dict):
        return ""
    sys_parts: list[str] = []
    sys_obj = body.get("systemInstruction") or body.get("system_instruction")
    if isinstance(sys_obj, dict):
        for p in sys_obj.get("parts") or []:
            if isinstance(p, dict) and isinstance(p.get("text"), str) and p["text"]:
                sys_parts.append(p["text"])
    elif isinstance(sys_obj, str) and sys_obj:
        sys_parts.append(sys_obj)

    sys_lower = _CUSTOMIZATION_TAG_RE.sub("", "\n".join(sys_parts)).lower()
    is_main_antigravity = "you are antigravity" in sys_lower

    tool_names: set[str] = set()
    for tool_grp in body.get("tools") or []:
        if not isinstance(tool_grp, dict):
            continue
        for fn in tool_grp.get("functionDeclarations") or tool_grp.get("function_declarations") or []:
            if isinstance(fn, dict) and fn.get("name"):
                tool_names.add(str(fn["name"]).strip().lower())

    last_user_lower = ""
    for msg in reversed(body.get("contents") or []):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip().lower()
        if role != "user":
            continue
        texts = [str(p.get("text") or "") for p in (msg.get("parts") or []) if isinstance(p, dict) and p.get("text")]
        if texts:
            last_user_lower = _CUSTOMIZATION_TAG_RE.sub("", "".join(texts)).strip().lower()
            break

    sys_path_lower = sys_lower.replace("\\", "/")
    has_subagent_reminder = "<subagent_reminder>" in sys_lower
    has_teamwork_path = ".agents/teamwork/" in sys_path_lower or "scratch/teamwork/" in sys_path_lower

    if (
        _contains_any(sys_lower, ("you are a browser subagent", "you are the browser subagent"))
        or "webview_browser" in tool_names
        or "click_browser_pixel" in tool_names
        or (not is_main_antigravity and "browser subagent" in sys_lower)
    ):
        return "browser"
    if (
        _contains_any(
            sys_lower,
            (
                "you are an image-generator subagent",
                "you are the image-generator subagent",
                "you are an image generator subagent",
                "you are the image generator subagent",
            ),
        )
        or "generate_image_call" in tool_names
        or (not is_main_antigravity and _contains_any(sys_lower, ("image-generator subagent", "image generator subagent")))
    ):
        return "image-generator"
    if _contains_any(sys_lower, ("you are a research subagent", "you are the research subagent")) or (
        not is_main_antigravity and "research subagent" in sys_lower
    ):
        return "research"
    if (
        "<swarm_worker>" in sys_lower
        or "you have just started. you are @worker" in sys_lower
        or ("swarm" in tool_names and bool(sys_lower.strip()) and not is_main_antigravity)
    ):
        return "swarm"
    if _contains_any(sys_lower, ("find-skills subagent", "name: find-skills", "npx skills find", "npx skills add", "skills.sh/")) or (
        not is_main_antigravity
        and (
            last_user_lower.startswith("[subagent:find-skills]")
            or "you are a find-skills subagent" in last_user_lower
            or ("/find-skills" in last_user_lower and _contains_any(last_user_lower, ("skill.md", "skills.sh", "npx skills", "subagent")))
        )
    ):
        return "find-skills"
    if (
        _contains_any(sys_lower, ("you are a workflow agent", "you are a run-workflow agent", "you are the run-workflow agent"))
        or ("finish" in tool_names and _contains_any(sys_lower, ("workflow agent", "run-workflow", "run_workflow")))
        or (not is_main_antigravity and ("run-workflow agent" in sys_lower or last_user_lower.startswith("[subagent:run-workflow]")))
    ):
        return "run-workflow"
    if _contains_any(
        sys_lower,
        (
            "<boost>",
            "you are deepcoder",
            "you are the deepcoder",
            "you are deepinvestigator",
            "you are the deepinvestigator",
            "you are an improvement worker",
            "you are workerl0",
            "you are the pipeline coordinator",
            "you are a pipeline coordinator",
        ),
    ) or (
        not is_main_antigravity
        and _contains_any(
            sys_lower,
            ("deepcoder", "deepinvestigator", "improvement worker", "workerl0", "pipeline coordinator", "pipeline-coordinator", "pipeline_coordinator", "battle-clones"),
        )
    ):
        return "boost"
    if (
        _contains_any(sys_path_lower, ("you are a teamwork ", "you are the teamwork "))
        or "you are dispatched by an agent, not the user" in sys_lower
        or (has_subagent_reminder and has_teamwork_path)
        or (not is_main_antigravity and (has_teamwork_path or "you are dispatched by an agent, not the user" in last_user_lower))
    ):
        return "teamwork"
    if (not is_main_antigravity and last_user_lower.startswith("[subagent:self]")) or has_subagent_reminder:
        return "self"
    return ""


def should_fallback_status(status_code: int, extra_statuses: list[int | str] | None = None) -> bool:
    """Return True if *status_code* should trigger fallback to the next candidate."""
    if status_code == 499:
        return False
    if status_code in DEFAULT_FALLBACK_STATUSES or status_code >= 500:
        return True
    for rule in extra_statuses or ():
        if isinstance(rule, int) and rule == status_code:
            return True
        s = str(rule).strip().lower()
        if s == "any" and status_code >= 400:
            return True
        if s == "4xx" and 400 <= status_code < 500:
            return True
        if s == "5xx" and 500 <= status_code < 600:
            return True
        if s.isdigit() and int(s) == status_code:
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

    def _resolve_tier_ref(self, model_ref: str) -> tuple[str, str]:
        """Resolve tier names (`flash`, `flash_lite`, `pro`, `byom-fast`, `byom-pro`, `gemini-*`)."""
        base, eff = split_model_effort(model_ref)
        key = base.strip().lower()
        tier_map = self.cfg.routing.tier_map or {}
        if key in tier_map:
            return tier_map[key], eff
        # Built-in aliases / Gemini family prefix inference
        if key in {"byom-fast", "fast"} and "flash" in tier_map:
            return tier_map["flash"], eff
        if key in {"byom-pro", "smart"} and "pro" in tier_map:
            return tier_map["pro"], eff
        if key.startswith("gemini-"):
            if "flash-lite" in key or "flash_lite" in key:
                for k in ("flash_lite", "flash-lite", "flash"):
                    if k in tier_map:
                        return tier_map[k], eff
            elif "flash" in key and "flash" in tier_map:
                return tier_map["flash"], eff
            elif "pro" in key and "pro" in tier_map:
                return tier_map["pro"], eff
        return "", eff

    def _first_orchestrator_ref(self) -> str:
        for p in self.cfg.providers:
            if not p.enabled:
                continue
            for m in p.models:
                if not m.enabled:
                    continue
                if not m.roles or "orchestrator" in m.roles:
                    return f"{p.id}/{m.id}"
        return ""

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

        # 3. Direct lookup (with multimodal reroute & compaction effort decoupling).
        primary = self.resolve_explicit(model_ref)
        if primary is not None:
            p, m, eff = primary
            has_img, has_vid = _request_has_media(body)
            needs_mm = (has_img and not m.supports_images) or (has_vid and not m.supports_video)
            if needs_mm and routing.multimodal_auto_route and routing.multimodal_model:
                add_ref(routing.multimodal_model, effort_override=eff, reason="multimodal_reroute")
            comp_eff = (m.compaction_effort or routing.compaction_effort or eff) if is_compaction else eff
            add_ref(
                model_ref,
                effort_override=comp_eff,
                skip_cache=is_compaction,
                reason="compaction" if is_compaction else "direct",
            )
        else:
            # 3b. Orchestrator placeholder routing.
            base_low, eff = split_model_effort(model_ref)
            if base_low.strip().lower() in {"gemini-pro-orchestrator", "gemini-pro-coordinator"}:
                orch_ref = self._first_orchestrator_ref()
                if orch_ref:
                    add_ref(orch_ref, effort_override=eff, skip_cache=is_compaction, reason="orchestrator_placeholder")
            else:
                # 3c. Tier routing (flash, flash_lite, pro, byom-fast, byom-pro, gemini-*).
                tier_target, tier_eff = self._resolve_tier_ref(model_ref)
                if tier_target:
                    add_ref(tier_target, effort_override=tier_eff, skip_cache=is_compaction, reason="tier_route")
                elif routing.default_model:
                    add_ref(routing.default_model, effort_override=eff, skip_cache=is_compaction, reason="default_route")

        # 4. Configured fallback order.
        for fb in routing.fallback_order:
            add_ref(fb, reason="fallback")

        # Order healthy/closed breakers before currently open breakers.
        closed = [c for c in candidates if not self.breaker.is_open(c.ref)]
        opened = [c for c in candidates if self.breaker.is_open(c.ref)]
        return closed + opened
