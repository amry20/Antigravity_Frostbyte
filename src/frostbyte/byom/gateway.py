"""Loopback-only Gemini-wire HTTP Gateway for FrostByte BYOM providers."""

from __future__ import annotations

import json
import re
import uuid
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from frostbyte.state_store import resolve_mitm_dir
from ..generation_shaper import is_native_checkpoint_request, load_shaping_config

from . import BYOM_DEFAULT_HOST, BYOM_DEFAULT_PORT
from .browser_guard import browser_request_allowed
from .catalog import effective_byom_context_window
from .chatgpt_auth import ChatGPTAuthManager, apply_codex_headers
from .config import (
    BYOMConfig,
    BYOMModelConfig,
    BYOMProviderConfig,
    apply_opencode_go_headers,
    estimate_model_cost_usd,
    load_byom_config,
    is_chatgpt_codex_provider,
    validate_codex_base_url,
    validate_bind_host,
    validate_provider_base_url,
)
from .optimizer import BYOMOptimizationResult, BYOMRequestOptimizer
from .transport import open_provider_request
from .replay_cache import ReplayCache, default_replay_cache
from .sessions import cache_ttl, conversation_key
from .router import (
    CircuitBreaker,
    ERR_CONTEXT,
    ModelRouter,
    ResolvedTarget,
    SlidingRateLimiter,
    classify_upstream_error,
    detect_subagent_mode,
    is_breaker_neutral_error,
    is_payload_error,
    parse_upstream_error_message,
    should_fallback_status,
)
from .translators import UpstreamProtocolError, UpstreamStreamError, format_sse_data
from .translators.tool_args import ToolResponseContext
from .translators.anthropic import (
    ANTHROPIC_VERSION,
    anthropic_to_gemini_unary,
    gemini_to_anthropic_messages,
    iter_anthropic_sse_to_gemini,
)
from .translators.openai_chat import (
    gemini_to_openai_chat,
    iter_openai_sse_to_gemini,
    openai_chat_to_gemini_unary,
)
from .translators.openai_responses import (
    gemini_to_openai_responses,
    iter_openai_responses_sse_to_gemini,
    openai_responses_sse_to_gemini_unary,
    openai_responses_to_gemini_unary,
)

MAX_REQUEST_BYTES = 32 * 1024 * 1024  # 32 MiB
BYOM_USER_AGENT = "AntigravityFrostByte-BYOM/1.0"
_ACTION_RE = re.compile(r"^/(?:v1beta|v1)?/?models/(.+?):(generateContent|streamGenerateContent|countTokens)$")


def parse_gemini_action_path(raw_path: str) -> tuple[str, str] | None:
    """Extract ``(model_ref, action)`` from a Gemini wire path."""
    clean = raw_path.split("?", 1)[0]
    m = _ACTION_RE.match(clean)
    if not m:
        return None
    return unquote(m.group(1)), m.group(2)


def estimate_gemini_tokens(body: dict[str, Any]) -> int:
    """Fast local token estimate for ``:countTokens`` without hitting upstream."""
    try:
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        return 0
    return max(1, len(raw) // 4)


def detect_local_runtimes(*, timeout: float = 1.5) -> list[dict[str, Any]]:
    """Probe local Ollama (11434) and LM Studio (1234) endpoints."""
    found: list[dict[str, Any]] = []

    # 1. Ollama (/api/tags)
    try:
        req = urllib.request.Request("http://127.0.0.1:11434/api/tags", method="GET")
        with open_provider_request(req, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                models = [
                    str(m.get("name") or "").strip()
                    for m in (data.get("models") or [])
                    if isinstance(m, dict) and m.get("name")
                ]
                found.append({
                    "id": "ollama",
                    "name": "Ollama (Local)",
                    "dialect": "openai-compatible",
                    "base_url": "http://127.0.0.1:11434/v1",
                    "models": models,
                })
    except Exception:
        pass

    # 2. LM Studio (/v1/models)
    try:
        req = urllib.request.Request("http://127.0.0.1:1234/v1/models", method="GET")
        with open_provider_request(req, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                models = [
                    str(m.get("id") or "").strip()
                    for m in (data.get("data") or [])
                    if isinstance(m, dict) and m.get("id")
                ]
                found.append({
                    "id": "lmstudio",
                    "name": "LM Studio (Local)",
                    "dialect": "openai-compatible",
                    "base_url": "http://127.0.0.1:1234/v1",
                    "models": models,
                })
    except Exception:
        pass

    return found


def _parse_price_per_m(val: Any) -> float:
    """Normalize per-token string/float (e.g. OpenRouter '0.000003') or per-million float to USD/1M."""
    if val is None or val == "":
        return 0.0
    try:
        num = float(val)
    except (TypeError, ValueError):
        return 0.0
    if num <= 0:
        return 0.0
    # OpenRouter / LiteLLM report per-token prices (< 0.01 USD/token); convert to per-1M.
    if num < 0.01:
        return round(num * 1_000_000.0, 6)
    return round(num, 6)


def _extract_model_metadata(item: dict[str, Any]) -> dict[str, Any]:
    """Parse enrichment metadata from a /v1/models item (OpenRouter, Anthropic, OpenAI, etc.)."""
    mid = str(item.get("id") or item.get("name") or "").strip()
    meta: dict[str, Any] = {"id": mid}
    if item.get("name") and str(item["name"]).strip() != mid:
        meta["name"] = str(item["name"]).strip()

    # Context window
    ctx = item.get("context_length") or item.get("context_window") or item.get("input_token_limit")
    if isinstance(ctx, (int, float)) and int(ctx) >= 1024:
        meta["context_window"] = int(ctx)

    # Max output tokens
    top_provider = item.get("top_provider") if isinstance(item.get("top_provider"), dict) else {}
    max_out = (
        item.get("max_output_tokens")
        or item.get("max_completion_tokens")
        or item.get("output_token_limit")
        or top_provider.get("max_completion_tokens")
    )
    if isinstance(max_out, (int, float)) and int(max_out) >= 256:
        meta["max_output_tokens"] = int(max_out)

    # Supported parameters (tools / reasoning)
    supported_params = item.get("supported_parameters")
    if isinstance(supported_params, list):
        norm_params = {str(p).strip().lower() for p in supported_params if str(p).strip()}
        meta["supported_parameters"] = sorted(norm_params)
        meta["supports_tools"] = bool(norm_params & {"tools", "tool_choice", "functions"})
        if norm_params & {"reasoning", "include_reasoning", "reasoning_effort"}:
            meta["reasoning"] = True

    # Multimodal hints
    arch = item.get("architecture") if isinstance(item.get("architecture"), dict) else {}
    modality = str(arch.get("modality") or item.get("modality") or "").lower()
    in_mods = arch.get("input_modalities") if isinstance(arch.get("input_modalities"), list) else []
    in_mods_low = {str(m).lower() for m in in_mods}
    if "image" in modality or "image" in in_mods_low:
        meta["supports_images"] = True
    if "video" in modality or "video" in in_mods_low:
        meta["supports_video"] = True

    # Pricing enrichment
    pricing_raw = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
    pricing: dict[str, float] = {}
    in_p = _parse_price_per_m(pricing_raw.get("prompt") or pricing_raw.get("input") or pricing_raw.get("input_per_m"))
    out_p = _parse_price_per_m(pricing_raw.get("completion") or pricing_raw.get("output") or pricing_raw.get("output_per_m"))
    cr_p = _parse_price_per_m(pricing_raw.get("input_cache_read") or pricing_raw.get("cache_read_per_m"))
    cw_p = _parse_price_per_m(pricing_raw.get("input_cache_write") or pricing_raw.get("cache_create_per_m"))
    if in_p > 0:
        pricing["input_per_m"] = in_p
    if out_p > 0:
        pricing["output_per_m"] = out_p
    if cr_p > 0:
        pricing["cache_read_per_m"] = cr_p
    if cw_p > 0:
        pricing["cache_create_per_m"] = cw_p
    if pricing:
        meta["pricing"] = pricing
    return meta


def fetch_provider_models(
    *,
    base_url: str,
    dialect: str = "openai-compatible",
    api_key: str = "",
    api_key_env: str = "",
    custom_headers: dict[str, str] | None = None,
    proxy_url: str = "",
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Fetch available model IDs and enrichment metadata from an OpenAI-compatible or Anthropic provider."""
    import os

    t0 = time.monotonic()
    try:
        base = validate_provider_base_url(base_url)
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "models": [], "model_metadata": {}, "elapsed_ms": 0}

    key = (api_key or "").strip()
    if not key and api_key_env:
        key = os.environ.get(api_key_env.strip(), "").strip()

    headers: dict[str, str] = {"Accept": "application/json", "User-Agent": BYOM_USER_AGENT}
    if custom_headers:
        headers.update(custom_headers)

    if dialect == "anthropic-messages":
        url = f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"
        if key:
            headers.setdefault("x-api-key", key)
        headers.setdefault("anthropic-version", ANTHROPIC_VERSION)
    else:
        url = f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"
        if key:
            headers.setdefault("Authorization", f"Bearer {key}")

    try:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with open_provider_request(req, timeout=timeout, proxy_url=proxy_url) as resp:
            raw = resp.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
            data = json.loads(raw)
        models: list[str] = []
        model_metadata: dict[str, dict[str, Any]] = {}
        items: list[Any] = []
        if isinstance(data, dict):
            raw_items = data.get("data") or data.get("models") or []
            if isinstance(raw_items, list):
                items = raw_items
        elif isinstance(data, list):
            items = data
        for item in items:
            if isinstance(item, str) and item.strip():
                models.append(item.strip())
            elif isinstance(item, dict):
                mid = str(item.get("id") or item.get("name") or "").strip()
                if mid:
                    models.append(mid)
                    model_metadata[mid] = _extract_model_metadata(item)
        # Deduplicate preserving order
        seen: set[str] = set()
        unique_models = []
        for m in models:
            if m not in seen:
                seen.add(m)
                unique_models.append(m)
        return {
            "ok": True,
            "url": url,
            "models": unique_models,
            "model_metadata": model_metadata,
            "count": len(unique_models),
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }
    except urllib.error.HTTPError as exc:
        return {
            "ok": False,
            "status": int(exc.code),
            "error": f"HTTP {exc.code} from {url}",
            "models": [],
            "model_metadata": {},
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc)[:200],
            "models": [],
            "model_metadata": {},
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }


def _is_chatgpt_codex_provider(provider: BYOMProviderConfig) -> bool:
    return is_chatgpt_codex_provider(provider)


def _is_codex_model_access_error(status_code: int, body: str) -> bool:
    """Return True when ChatGPT Codex rejects a request because the selected account lacks model access."""
    code = int(status_code)
    if code not in {400, 403, 404}:
        return False
    low = (body or "").lower()
    if any(tok in low for tok in ("context_length", "maximum context", "too many tokens", "invalid_json", "schema")):
        return False
    markers = (
        "model_not_found",
        "unsupported model",
        "model is not supported",
        "not supported when using codex",
        "not supported for your",
        "does not exist or you do not have access",
        "do not have access to",
        "not available for your",
        "not available on your",
        "requires a plus",
        "requires chatgpt plus",
        "upgrade your plan",
        "entitlement",
    )
    if any(m in low for m in markers):
        return True
    if code in {403, 404} and "model" in low and any(
        k in low for k in ("not found", "does not exist", "not supported", "not available", "access", "plan", "subscription")
    ):
        return True
    return False


def _build_upstream_request(
    target: ResolvedTarget,
    gemini_req: dict[str, Any],
    *,
    stream: bool,
    cfg: BYOMConfig,
    replay_cache: ReplayCache,
    mitm_dir: Path | None = None,
    force_refresh_auth: bool = False,
    effort_override: str | None = None,
    session_key: str = "",
    account_id: str = "",
    exclude_account_ids: set[str] | None = None,
    out_meta: dict[str, str] | None = None,
) -> tuple[str, dict[str, str], bytes]:
    provider = target.provider
    base = validate_provider_base_url(provider.base_url)
    api_key = provider.resolved_api_key()
    is_codex = _is_chatgpt_codex_provider(provider)
    eff = target.effort if effort_override is None else effort_override
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if (stream or is_codex) else "application/json",
        "User-Agent": BYOM_USER_AGENT,
    }
    headers.update(provider.custom_headers)

    if provider.dialect == "anthropic-messages":
        url = f"{base}/v1/messages" if not base.endswith("/v1") else f"{base}/messages"
        if api_key:
            headers.setdefault("x-api-key", api_key)
        headers.setdefault("anthropic-version", ANTHROPIC_VERSION)
        payload = gemini_to_anthropic_messages(
            gemini_req,
            provider=provider,
            model=target.model,
            stream=stream,
            effort=eff,
            prompt_cache_control=cfg.routing.prompt_cache_control,
            skip_cache=target.skip_cache,
            replay_cache=replay_cache,
        )
    elif provider.dialect == "openai-responses":
        if is_codex:
            base = validate_codex_base_url(base)
            url = f"{base}/responses"
            tok, cgpt_acc_id, pool_acc_id = ChatGPTAuthManager(mitm_dir).get_valid_token_with_account(
                force_refresh=force_refresh_auth,
                account_id=account_id,
                session_key=session_key,
                exclude_ids=exclude_account_ids,
                model=target.model.id,
            )
            if out_meta is not None:
                out_meta["account_id"] = pool_acc_id
            headers["Authorization"] = f"Bearer {tok}"
            apply_codex_headers(headers, cgpt_acc_id)
        else:
            url = f"{base}/responses" if base.endswith("/v1") else f"{base}/v1/responses"
            if api_key:
                headers.setdefault("Authorization", f"Bearer {api_key}")
        payload = gemini_to_openai_responses(
            gemini_req,
            provider=provider,
            model=target.model,
            stream=True if is_codex else stream,
            effort=eff,
            prompt_cache_control=cfg.routing.prompt_cache_control,
            skip_cache=target.skip_cache,
            replay_cache=replay_cache,
            codex_backend=is_codex,
        )
        if is_codex and payload.get("prompt_cache_key"):
            pck = str(payload["prompt_cache_key"])
            headers.setdefault("session-id", pck)
            headers.setdefault("session_id", pck)
    else:
        url = f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"
        if api_key:
            headers.setdefault("Authorization", f"Bearer {api_key}")
        payload = gemini_to_openai_chat(
            gemini_req,
            provider=provider,
            model=target.model,
            stream=stream,
            effort=eff,
            replay_cache=replay_cache,
        )

    headers = apply_opencode_go_headers(provider, headers, session_id=session_key)
    return url, headers, json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def probe_model(
    provider: BYOMProviderConfig,
    model: BYOMModelConfig,
    *,
    timeout: float = 15.0,
    mitm_dir: Path | None = None,
) -> dict[str, Any]:
    """Run a tiny live probe against a configured BYOM provider/model."""
    t0 = time.monotonic()
    cfg = BYOMConfig(providers=[provider])
    target = ResolvedTarget(provider=provider, model=model, skip_cache=True, reason="probe")
    probe_req = {
        "contents": [{"role": "user", "parts": [{"text": "Reply with OK"}]}],
        "generationConfig": {"maxOutputTokens": 16},
    }
    try:
        url, headers, data = _build_upstream_request(
            target, probe_req, stream=False, cfg=cfg, replay_cache=default_replay_cache, mitm_dir=mitm_dir
        )
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with open_provider_request(req, timeout=timeout) as resp:
            _ = resp.read(4096)
            return {"ok": True, "status": int(resp.status), "elapsed_ms": int((time.monotonic() - t0) * 1000)}
    except urllib.error.HTTPError as exc:
        return {
            "ok": False,
            "status": int(exc.code),
            "error": f"HTTP {exc.code}",
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }
    except Exception as exc:
        return {
            "ok": False,
            "status": 0,
            "error": str(exc)[:200],
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }


def _append_byom_attempt(mitm_dir: Path, *, request_id: str, attempt_id: str,
                         target: ResolvedTarget, upstream_bytes: int,
                         status_code: int, elapsed_ms: int) -> None:
    """Account for every actual POST, including retry attempts with unknown billing."""
    try:
        mitm_dir.mkdir(parents=True, exist_ok=True)
        record = {"ts": datetime.now(timezone.utc).isoformat(), "request_id": request_id,
                  "attempt_id": attempt_id, "model": target.ref,
                  "measurement_kind": "upstream_attempt", "usage_source": "unavailable",
                  "upstream_req_bytes": upstream_bytes, "status_code": status_code,
                  "elapsed_ms": elapsed_ms, "billing_known": False}
        with (mitm_dir / "byom_attempts.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, separators=(",", ":")) + "\n")
    except OSError:
        pass


@dataclass
class FallbackAttempt:
    """Structured telemetry record for one target/account hop in a BYOM request chain."""
    target: str
    status_code: int = 0
    error_class: str = ""
    skipped_breaker: bool = False
    skipped_context: bool = False
    skipped_payload_endpoint: bool = False
    account_id: str = ""
    service_tier: str = ""
    elapsed_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"target": self.target, "status_code": int(self.status_code)}
        if self.error_class:
            out["error_class"] = self.error_class
        if self.skipped_breaker:
            out["skipped_breaker"] = True
        if self.skipped_context:
            out["skipped_context"] = True
        if self.skipped_payload_endpoint:
            out["skipped_payload_endpoint"] = True
        if self.account_id:
            out["account_id"] = self.account_id
        if self.service_tier:
            out["service_tier"] = self.service_tier
        if self.elapsed_ms:
            out["elapsed_ms"] = int(self.elapsed_ms)
        return out


def _append_byom_usage(
    mitm_dir: Path,
    *,
    target: ResolvedTarget,
    usage: dict[str, Any],
    elapsed_ms: int,
    status_code: int,
    opt: BYOMOptimizationResult | None = None,
    error: str = "",
    request_id: str = "",
    attempt_id: str = "",
    upstream_bytes: int = 0,
    output_chars: int = 0,
    fallback_chain: list[dict[str, Any]] | None = None,
    root_class: str = "",
    subagent_mode: str = "",
    account_id: str = "",
    service_tier: str = "",
    wire_telemetry: dict[str, Any] | None = None,
) -> None:
    try:
        mitm_dir.mkdir(parents=True, exist_ok=True)
        pt = int(usage.get("prompt_tokens", 0)) if usage else 0
        cached_tok = int(usage.get("cached_tokens", 0)) if usage else 0
        cand_tok = int(usage.get("candidates_tokens", 0)) if usage else 0
        thoughts_tok = int(usage.get("thoughts_tokens", 0)) if usage else 0
        cache_create_tok = int(usage.get("cache_creation_tokens", 0)) if usage else 0
        resolved_tier = str((usage.get("service_tier") if usage else "") or service_tier or "").strip()
        costs = estimate_model_cost_usd(
            target.model,
            model_id=target.model.id,
            prompt_tokens=pt,
            output_tokens=cand_tok,
            cached_tokens=cached_tok,
            cache_create_tokens=cache_create_tok,
        )
        has_nonzero_usage = bool(
            usage and (pt > 0 or cand_tok > 0 or cached_tok > 0 or thoughts_tok > 0 or cache_create_tok > 0)
        )
        is_provider_zero = bool(
            usage
            and not has_nonzero_usage
            and status_code == 200
            and (upstream_bytes > 0 or output_chars > 0)
        )
        if has_nonzero_usage:
            usage_source = "provider_reported"
        elif is_provider_zero:
            usage_source = "provider_zero"
        else:
            usage_source = "unavailable"
        need_est = not has_nonzero_usage
        rec: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "host": f"byom:{target.provider.id}",
            "path": f"/v1beta/models/{target.ref}",
            "model": f"byom/{target.ref}",
            "cache_ttl_sec": cache_ttl(mitm_dir, f"byom/{target.ref}"),
            "status_code": status_code,
            "elapsed_ms": elapsed_ms,
            "turn_kind": opt.turn_kind if opt is not None else "byom",
            "is_helper": bool(opt.is_helper) if opt is not None else False,
            "messages": opt.messages if opt is not None else 0,
            "budget_shaped": bool(opt.budget_shaped) if opt is not None else False,
            "shaping_reason": opt.shaping_reason if opt is not None else "",
            "thinking_budget_req": opt.thinking_budget_req if opt is not None else None,
            "thinking_level_req": opt.thinking_level_req if opt is not None else None,
            "max_output_tokens_req": opt.max_output_tokens_req if opt is not None else None,
            "mitm_rewritten": bool(opt.mitm_rewritten) if opt is not None else False,
            "compacted": bool(opt.compacted) if opt is not None else False,
            "compact_boundary": int(opt.compact_boundary) if opt is not None else 0,
            "stripped_count": int(opt.stripped_count) if opt is not None else 0,
            "stripped_chars": int(opt.stripped_chars) if opt is not None else 0,
            "req_bytes": int(opt.raw_bytes) if opt is not None else None,
            "wire_req_bytes": int(opt.wire_bytes) if opt is not None else None,
            "rewrite_ms": opt.rewrite_ms if opt is not None else None,
            "session_id": opt.session_key if opt is not None else "",
            "sys_hash": opt.sys_hash if opt is not None else "",
            "tools_hash": opt.tools_hash if opt is not None else "",
            "tail_rewritten": bool(opt.tail_rewritten) if opt is not None else False,
            "context_config_hash": opt.context_config_hash if opt is not None else "",
            "transport": "byom",
            "optimization_limitations": opt.limitations if opt is not None else [],
            "optimization_errors": opt.stage_errors if opt is not None else [],
            "expired_saved_chars": opt.expired_saved_chars if opt is not None else 0,
            "system_pin_action": opt.system_pin_action if opt is not None else "noop",
            "request_id": request_id,
            "attempt_id": attempt_id,
            "measurement_kind": "upstream_result",
            "usage_source": usage_source,
            "upstream_req_bytes": upstream_bytes,
            "estimated_prompt_tokens": max(1, upstream_bytes // 4) if upstream_bytes and need_est else None,
            "estimated_output_tokens": max(1, output_chars // 4) if output_chars and need_est else None,
            "cache_creation_tokens": cache_create_tok,
            "prompt_tokens": pt,
            "cached_tokens": cached_tok,
            "candidates_tokens": cand_tok,
            "thoughts_tokens": thoughts_tok,
            "output_tokens": cand_tok,
            "total_tokens": pt + cand_tok,
            "routing_reason": target.reason,
        }
        if costs["estimated_cost_usd"] is not None:
            rec["estimated_cost_usd"] = costs["estimated_cost_usd"]
        if costs["reference_cost_usd"] is not None:
            rec["reference_cost_usd"] = costs["reference_cost_usd"]
        if resolved_tier:
            rec["service_tier"] = resolved_tier
        if account_id:
            rec["account_id"] = account_id
        if subagent_mode:
            rec["subagent_mode"] = subagent_mode
        if root_class:
            rec["root_class"] = root_class
        if fallback_chain:
            rec["fallback_chain"] = fallback_chain
        if wire_telemetry:
            for _wk in (
                "wire_prefix_hash",
                "wire_static_hash",
                "wire_root_msg_hash",
                "wire_reasoning_effort",
                "wire_reasoning_summary",
            ):
                if _wk in wire_telemetry and wire_telemetry[_wk] is not None and wire_telemetry[_wk] != "":
                    rec[_wk] = wire_telemetry[_wk]
        if error:
            rec["error"] = error[:400]
        with (mitm_dir / "usage.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    except Exception:
        pass


_TRANSIENT_ERR_MARKERS = (
    "busy",
    "temporarily unavailable",
    "overloaded",
    "try again",
    "rate limit",
    "too many requests",
    "gateway_error",
    "upstream node",
    "capacity",
    "timeout",
    "timed out",
)


def _is_transient_http_error(status_code: int, err_body: str) -> bool:
    if status_code in {408, 429, 500, 502, 503, 504, 529}:
        return True
    if status_code == 400:
        low = (err_body or "").lower()
        return any(m in low for m in _TRANSIENT_ERR_MARKERS)
    return False


def _summarize_payload_shape(payload_bytes: bytes) -> dict[str, Any]:
    try:
        obj = json.loads(payload_bytes.decode("utf-8", errors="replace"))
        if not isinstance(obj, dict):
            return {"bytes": len(payload_bytes)}
        msgs = obj.get("messages") or obj.get("input") or []
        roles = [str(m.get("role") or m.get("type") or "?") for m in msgs if isinstance(m, dict)] if isinstance(msgs, list) else []
        tools = obj.get("tools") or []
        return {
            "bytes": len(payload_bytes),
            "msg_count": len(roles),
            "roles": roles[-12:],
            "tools_count": len(tools) if isinstance(tools, list) else 0,
            "model": obj.get("model"),
        }
    except Exception:
        return {"bytes": len(payload_bytes)}


def _append_byom_error(
    mitm_dir: Path,
    *,
    target: ResolvedTarget,
    status_code: int,
    message: str,
    elapsed_ms: int,
    opt: BYOMOptimizationResult | None = None,
    payload_shape: dict[str, Any] | None = None,
    request_id: str = "",
    attempt_id: str = "",
    upstream_bytes: int = 0,
    usage: dict[str, int] | None = None,
) -> None:
    _append_byom_usage(
        mitm_dir,
        target=target,
        usage=usage or {},
        request_id=request_id,
        attempt_id=attempt_id,
        upstream_bytes=upstream_bytes,
        elapsed_ms=elapsed_ms,
        status_code=status_code,
        opt=opt,
        error=message,
    )
    try:
        mitm_dir.mkdir(parents=True, exist_ok=True)
        rec: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "provider": target.provider.id,
            "model": target.ref,
            "status_code": status_code,
            "elapsed_ms": elapsed_ms,
            "message": message[:600],
        }
        if payload_shape:
            rec["payload_shape"] = payload_shape
        with (mitm_dir / "byom_errors.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    except Exception:
        pass


def _chunk_output_chars(chunk: dict[str, Any]) -> int:
    total = 0
    for cand in chunk.get("candidates") or []:
        if not isinstance(cand, dict):
            continue
        content = cand.get("content") or {}
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("text"), str):
                total += len(part["text"])
            elif isinstance(part.get("functionCall"), dict):
                total += len(json.dumps(part["functionCall"], ensure_ascii=False, separators=(",", ":")))
    return total


class BYOMGatewayState:
    """Shared mutable state for the BYOM HTTP Gateway."""

    def __init__(self, *, mitm_dir: Path | None = None, replay_cache: ReplayCache | None = None) -> None:
        self.mitm_dir = Path(mitm_dir) if mitm_dir is not None else resolve_mitm_dir()
        self.replay_cache = replay_cache or default_replay_cache
        self.breaker = CircuitBreaker()
        self.optimizer = BYOMRequestOptimizer(self.mitm_dir)
        self.started_at = time.time()
        self._limiter = SlidingRateLimiter()
        self._catalog_fetches: deque[dict[str, Any]] = deque(maxlen=100)

    def record_catalog_fetch(
        self,
        *,
        path: str,
        user_agent: str,
        model_count: int,
        remote_addr: str = "",
    ) -> None:
        self._catalog_fetches.append({
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "path": path,
            "user_agent": (user_agent or "")[:160],
            "model_count": int(model_count),
            "remote_addr": remote_addr,
        })

    def get_catalog_fetches(self) -> list[dict[str, Any]]:
        return list(self._catalog_fetches)

    def current_config(self) -> BYOMConfig:
        cfg = load_byom_config(self.mitm_dir)
        self._limiter._max_rpm = cfg.routing.max_requests_per_minute
        self._limiter._max_concurrent = cfg.routing.max_concurrent
        return cfg


def make_byom_handler(state: BYOMGatewayState) -> type[BaseHTTPRequestHandler]:
    class _BYOMHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_stream_error(self, code: int, message: str) -> None:
            try:
                self.wfile.write(format_sse_data({"error": {"code": code, "message": message}}))
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def do_GET(self) -> None:  # noqa: N802
            allowed_req, guard_reason = browser_request_allowed(self.headers)
            if not allowed_req:
                self._send_json(403, {"error": {"code": 403, "message": f"Blocked by browser guard: {guard_reason}"}})
                return
            path = self.path.split("?", 1)[0]
            if path == "/healthz":
                cfg = state.current_config()
                self._send_json(200, {
                    "ok": True,
                    "service": "frostbyte-byom",
                    "enabled": cfg.enabled,
                    "providers": len(cfg.providers),
                    "in_flight": state._limiter.in_flight(),
                    "uptime_sec": int(time.time() - state.started_at),
                })
                return

            if path == "/api/v1/catalog/fetches":
                fetches = state.get_catalog_fetches()
                self._send_json(200, {
                    "ok": True,
                    "count": len(fetches),
                    "fetches": fetches,
                })
                return

            if path in {"/models", "/v1beta/models", "/v1/models"}:
                cfg = state.current_config()
                shaping = load_shaping_config(state.mitm_dir)
                allow_native_cp = str(shaping.get("compactor_priority", "native_only")) not in {"frostbyte_only", "off"}
                native_cp_max = (
                    max(0, int(shaping.get("native_checkpoint_max_tokens", 0) or 0))
                    if allow_native_cp
                    else 0
                )
                models_out = []
                for p in cfg.providers:
                    if not p.enabled:
                        continue
                    for m in p.models:
                        if not m.enabled or m.hidden:
                            continue
                        models_out.append({
                            "name": f"models/{p.id}/{m.id}",
                            "displayName": m.display_name(),
                            "inputTokenLimit": effective_byom_context_window(m, native_cp_max),
                            "outputTokenLimit": m.max_tokens,
                            "supportedGenerationMethods": ["generateContent", "streamGenerateContent", "countTokens"],
                        })
                client_ip = str(self.client_address[0]) if getattr(self, "client_address", None) else ""
                state.record_catalog_fetch(
                    path=path,
                    user_agent=str(self.headers.get("User-Agent") or ""),
                    model_count=len(models_out),
                    remote_addr=client_ip,
                )
                self._send_json(200, {"models": models_out})
                return

            self._send_json(404, {"error": {"code": 404, "message": f"Not found: {path}"}})

        def do_POST(self) -> None:  # noqa: N802
            allowed_req, guard_reason = browser_request_allowed(self.headers)
            if not allowed_req:
                try:
                    clen = int(self.headers.get("Content-Length") or "0")
                    if 0 < clen <= 65536 and getattr(self, "rfile", None) is not None:
                        self.rfile.read(clen)
                except Exception:
                    pass
                self._send_json(403, {"error": {"code": 403, "message": f"Blocked by browser guard: {guard_reason}"}})
                return
            parsed = parse_gemini_action_path(self.path)
            if parsed is None:
                self._send_json(404, {"error": {"code": 404, "message": f"Unsupported path: {self.path}"}})
                return

            model_ref, action = parsed
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(400, {"error": {"code": 400, "message": "Invalid Content-Length"}})
                return
            if length < 0 or self.headers.get("Transfer-Encoding"):
                self._send_json(400, {"error": {"code": 400, "message": "Unsupported request framing"}})
                return
            if length > MAX_REQUEST_BYTES:
                self._send_json(413, {"error": {"code": 413, "message": "Request body exceeds 32 MiB limit"}})
                return
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                gemini_req = json.loads(raw_body.decode("utf-8", errors="replace"))
                if not isinstance(gemini_req, dict):
                    raise ValueError("JSON body must be an object")
                contents = gemini_req.get("contents")
                if not isinstance(contents, list) or not contents:
                    raise ValueError("contents must be a non-empty list")
                for message in contents:
                    if not isinstance(message, dict) or not isinstance(message.get("parts"), list):
                        raise ValueError("Each content must be an object with a parts list")
                    if not all(isinstance(part, dict) for part in message["parts"]):
                        raise ValueError("Each part must be an object")
                for field in ("generationConfig", "generation_config", "toolConfig", "tool_config"):
                    if field in gemini_req and not isinstance(gemini_req[field], dict):
                        raise ValueError(f"{field} must be an object")
                if "tools" in gemini_req and not isinstance(gemini_req["tools"], list):
                    raise ValueError("tools must be a list")
            except Exception as exc:
                self._send_json(400, {"error": {"code": 400, "message": f"Invalid JSON: {exc}"}})
                return

            if action == "countTokens":
                self._send_json(200, {"totalTokens": estimate_gemini_tokens(gemini_req)})
                return

            cfg = state.current_config()
            if not cfg.enabled:
                self._send_json(503, {"error": {"code": 503, "message": "FrostByte BYOM gateway is disabled"}})
                return

            ok_rate, rate_reason = state._limiter.acquire()
            if not ok_rate:
                self._send_json(429, {"error": {"code": 429, "message": f"BYOM rate limit: {rate_reason}"}})
                return

            try:
                router = ModelRouter(cfg, breaker=state.breaker)
                is_compaction = is_native_checkpoint_request(gemini_req.get("contents") or [])
                subagent_mode = detect_subagent_mode(gemini_req)
                targets = router.plan_targets(
                    model_ref,
                    gemini_req,
                    subagent_mode=subagent_mode,
                    is_compaction=is_compaction,
                )
                if not targets:
                    self._send_json(404, {"error": {"code": 404, "message": f"BYOM model not found: {model_ref}"}})
                    return

                tool_ctx = ToolResponseContext.from_gemini_request(gemini_req)
                is_helper = str(self.headers.get("X-FrostByte-Helper") or "").strip().lower() in {"1", "true", "yes"}
                stream = action == "streamGenerateContent"
                last_err_status = 503
                last_err_msg = "No BYOM upstream available (circuit open or no successful target)"
                request_id = uuid.uuid4().hex
                min_context_window = 0
                payload_fallbacks = 0
                failed_payload_endpoints: set[tuple[str, str]] = set()
                fallback_chain: list[dict[str, Any]] = []
                root_class = ""

                for target_idx, target in enumerate(targets):
                    has_more_targets = target_idx + 1 < len(targets)
                    if min_context_window > 0 and target.model.context_window <= min_context_window:
                        fallback_chain.append(FallbackAttempt(target=target.ref, skipped_context=True).to_dict())
                        continue
                    endpoint_key = (
                        target.provider.dialect.strip().lower(),
                        (urlsplit(target.provider.base_url).hostname or "").strip().lower(),
                    )
                    if endpoint_key in failed_payload_endpoints:
                        fallback_chain.append(FallbackAttempt(target=target.ref, skipped_payload_endpoint=True).to_dict())
                        continue
                    allowed, is_probe = state.breaker.allow(target.ref)
                    if not allowed:
                        fallback_chain.append(FallbackAttempt(target=target.ref, skipped_breaker=True).to_dict())
                        last_err_msg = f"BYOM circuit open for {target.ref} (recent upstream failures; retry shortly)"
                        continue
                    t0 = time.monotonic()
                    is_codex = _is_chatgpt_codex_provider(target.provider)
                    opt = None
                    headers_sent = False
                    last_payload_bytes = b""
                    last_wire_telemetry: dict[str, Any] = {}
                    final_usage: dict[str, Any] = {}
                    attempt_id = ""
                    active_account_id = ""
                    tried_accounts: set[str] = set()
                    try:
                        opt = state.optimizer.optimize(gemini_req, target=target, is_helper=is_helper)
                        # Share the bounded memory budget, never reasoning across sessions/providers.
                        replay_scope = opt.session_key or conversation_key(gemini_req) or request_id
                        replay_cache = state.replay_cache.scoped(
                            f"{target.provider.base_url}|{target.ref}|{replay_scope}"
                        )
                        def _open_upstream(*, force_refresh: bool = False, exclude_accounts: set[str] | None = None):
                            nonlocal last_payload_bytes, last_wire_telemetry, attempt_id, active_account_id
                            req_meta: dict[str, str] = {}
                            url, headers, payload_bytes = _build_upstream_request(
                                target,
                                opt.request,
                                stream=stream,
                                cfg=cfg,
                                replay_cache=replay_cache,
                                mitm_dir=state.mitm_dir,
                                force_refresh_auth=force_refresh,
                                effort_override=opt.effective_effort,
                                session_key=replay_scope,
                                exclude_account_ids=exclude_accounts,
                                out_meta=req_meta,
                            )
                            if req_meta.get("account_id"):
                                active_account_id = req_meta["account_id"]
                            last_payload_bytes = payload_bytes
                            try:
                                from ..dna_telemetry import observe_byom_wire_payload

                                last_wire_telemetry = observe_byom_wire_payload(
                                    payload_bytes, dialect=target.provider.dialect
                                )
                            except Exception:
                                last_wire_telemetry = {}
                            if opt.messages >= 4 and opt.wire_bytes > 10000 and len(payload_bytes) < opt.wire_bytes * 0.45:
                                try:
                                    c_list = opt.request.get("contents") or []
                                    tail_shape = []
                                    for c_item in c_list[-4:]:
                                        if not isinstance(c_item, dict):
                                            continue
                                        p_shapes = []
                                        for p_item in (c_item.get("parts") or [])[:4]:
                                            if isinstance(p_item, dict):
                                                pk = sorted(p_item.keys())
                                                fr_obj = p_item.get("functionResponse") or p_item.get("function_response")
                                                if isinstance(fr_obj, dict):
                                                    p_shapes.append({"keys": pk, "fr_keys": sorted(fr_obj.keys())})
                                                else:
                                                    p_shapes.append({"keys": pk})
                                        tail_shape.append({"role": c_item.get("role"), "parts": p_shapes})
                                    ts_s = datetime.now(timezone.utc).strftime("%H:%M:%S")
                                    with (state.mitm_dir / "debug.jsonl").open("a", encoding="utf-8") as dfh:
                                        dfh.write(
                                            f"{ts_s} BYOM-SHRINK model={target.ref} msgs={opt.messages} "
                                            f"wire={opt.wire_bytes} upstream={len(payload_bytes)} "
                                            f"tail={json.dumps(tail_shape, ensure_ascii=False)}\n"
                                        )
                                except Exception:
                                    pass
                            req = urllib.request.Request(url, data=payload_bytes, headers=headers, method="POST")
                            attempt_id = uuid.uuid4().hex
                            attempt_t0 = time.monotonic()
                            try:
                                if cfg.proxy_url:
                                    response = open_provider_request(req, timeout=180.0, proxy_url=cfg.proxy_url)
                                else:
                                    response = open_provider_request(req, timeout=180.0)
                            except Exception as open_error:
                                _append_byom_attempt(state.mitm_dir, request_id=request_id, attempt_id=attempt_id,
                                    target=target, upstream_bytes=len(payload_bytes),
                                    status_code=int(getattr(open_error, "code", 502)),
                                    elapsed_ms=int((time.monotonic() - attempt_t0) * 1000))
                                raise
                            _append_byom_attempt(state.mitm_dir, request_id=request_id, attempt_id=attempt_id,
                                target=target, upstream_bytes=len(payload_bytes), status_code=200,
                                elapsed_ms=int((time.monotonic() - attempt_t0) * 1000))
                            return response

                        resp_ctx = None
                        retry_delays = (1.2, 2.5)
                        max_sse_retry_wait_s = 6.5
                        max_pool_hops = 8 if is_codex else 1
                        pool_hops = 0
                        attempt = 0
                        while True:
                            try:
                                resp_ctx = _open_upstream(
                                    force_refresh=False,
                                    exclude_accounts=tried_accounts if tried_accounts else None,
                                )
                            except urllib.error.HTTPError as exc_open:
                                if exc_open.code == 401 and is_codex and attempt == 0:
                                    resp_ctx = _open_upstream(
                                        force_refresh=True,
                                        exclude_accounts=tried_accounts if tried_accounts else None,
                                    )
                                else:
                                    try:
                                        probe_err = exc_open.read(512).decode("utf-8", errors="replace")
                                    except Exception:
                                        probe_err = ""
                                    # Re-attach body for outer handler if we stop retrying
                                    exc_open._fb_err_body = probe_err  # type: ignore[attr-defined]
                                    # Multi-account ChatGPT/Codex pool failover on 429/quota without tripping circuit breaker
                                    if is_codex and int(exc_open.code) in {429, 402} and active_account_id:
                                        auth_mgr = ChatGPTAuthManager(state.mitm_dir)
                                        retry_after_s = 60.0
                                        try:
                                            hdrs = getattr(exc_open, "headers", None)
                                            ra = hdrs.get("Retry-After") if hdrs else None
                                            if ra and str(ra).strip().isdigit():
                                                retry_after_s = max(5.0, min(3600.0, float(int(str(ra).strip()))))
                                        except Exception:
                                            pass
                                        auth_mgr.mark_account_cooldown(
                                            active_account_id,
                                            duration_sec=retry_after_s,
                                            reason=f"http_{int(exc_open.code)}",
                                        )
                                        tried_accounts.add(active_account_id)
                                        fallback_chain.append(
                                            FallbackAttempt(
                                                target=target.ref,
                                                status_code=int(exc_open.code),
                                                error_class=classify_upstream_error(int(exc_open.code), probe_err),
                                                account_id=active_account_id,
                                                elapsed_ms=int((time.monotonic() - t0) * 1000),
                                            ).to_dict()
                                        )
                                        if pool_hops + 1 < max_pool_hops and auth_mgr.is_account_pool_cooldown(
                                            exclude_ids=tried_accounts,
                                            model=target.model.id,
                                        ):
                                            pool_hops += 1
                                            continue
                                    # Model entitlement mismatch on multi-account pool (e.g. Free Priority #1 vs Plus Priority #2)
                                    if (
                                        is_codex
                                        and _is_codex_model_access_error(int(exc_open.code), probe_err)
                                        and active_account_id
                                    ):
                                        auth_mgr = ChatGPTAuthManager(state.mitm_dir)
                                        tried_accounts.add(active_account_id)
                                        fallback_chain.append(
                                            FallbackAttempt(
                                                target=target.ref,
                                                status_code=int(exc_open.code),
                                                error_class=classify_upstream_error(int(exc_open.code), probe_err),
                                                account_id=active_account_id,
                                                elapsed_ms=int((time.monotonic() - t0) * 1000),
                                            ).to_dict()
                                        )
                                        if pool_hops + 1 < max_pool_hops and auth_mgr.has_available_account(
                                            exclude_ids=tried_accounts,
                                            model=target.model.id,
                                        ):
                                            pool_hops += 1
                                            continue
                                    if attempt < len(retry_delays) and _is_transient_http_error(int(exc_open.code), probe_err):
                                        # Only retry same target if no fallback or on transient-400/5xx busy spikes
                                        if int(exc_open.code) == 400 or len(targets) == 1:
                                            time.sleep(retry_delays[attempt])
                                            attempt += 1
                                            continue
                                    raise

                            try:
                                with resp_ctx as resp:
                                    if is_codex:
                                        try:
                                            ChatGPTAuthManager(state.mitm_dir).update_quota_from_headers(resp.headers)
                                        except Exception:
                                            pass
                                    if stream:
                                        final_usage = {}
                                        streamed_chars = 0
                                        if target.provider.dialect == "anthropic-messages":
                                            iterator = iter_anthropic_sse_to_gemini(
                                                resp, model_version=target.ref, replay_cache=replay_cache, tool_ctx=tool_ctx
                                            )
                                        elif target.provider.dialect == "openai-responses":
                                            iterator = iter_openai_responses_sse_to_gemini(
                                                resp, model_version=target.ref, replay_cache=replay_cache, tool_ctx=tool_ctx
                                            )
                                        else:
                                            iterator = iter_openai_sse_to_gemini(
                                                resp, model_version=target.ref, replay_cache=replay_cache, tool_ctx=tool_ctx
                                            )
                                        for chunk, usage in iterator:
                                            if not headers_sent:
                                                self.send_response(200)
                                                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                                                self.send_header("Cache-Control", "no-cache")
                                                self.send_header("Connection", "close")
                                                self.end_headers()
                                                headers_sent = True
                                            streamed_chars += _chunk_output_chars(chunk)
                                            self.wfile.write(format_sse_data(chunk))
                                            self.wfile.flush()
                                            if usage:
                                                final_usage = usage
                                        state.breaker.record_success(target.ref)
                                        req_tier = str(final_usage.get("service_tier") or "") if isinstance(final_usage, dict) else ""
                                        elapsed_now = int((time.monotonic() - t0) * 1000)
                                        fallback_chain.append(
                                            FallbackAttempt(
                                                target=target.ref,
                                                status_code=200,
                                                account_id=active_account_id,
                                                service_tier=req_tier,
                                                elapsed_ms=elapsed_now,
                                            ).to_dict()
                                        )
                                        _append_byom_usage(
                                            state.mitm_dir,
                                            target=target,
                                            usage=final_usage,
                                            elapsed_ms=elapsed_now,
                                            status_code=200,
                                            opt=opt,
                                            request_id=request_id,
                                            attempt_id=attempt_id,
                                            upstream_bytes=len(last_payload_bytes),
                                            output_chars=streamed_chars,
                                            fallback_chain=fallback_chain,
                                            root_class=root_class,
                                            subagent_mode=subagent_mode,
                                            account_id=active_account_id,
                                            service_tier=req_tier,
                                            wire_telemetry=last_wire_telemetry,
                                        )
                                        return
                                    else:
                                        content_type = str(resp.headers.get("Content-Type", "")).lower()
                                        if target.provider.dialect == "openai-responses" and (is_codex or "text/event-stream" in content_type):
                                            gem_resp, final_usage = openai_responses_sse_to_gemini_unary(
                                                resp, model_version=target.ref, replay_cache=replay_cache, tool_ctx=tool_ctx
                                            )
                                        else:
                                            try:
                                                resp_obj = json.loads(resp.read().decode("utf-8"))
                                            except (ValueError, UnicodeError) as exc:
                                                raise UpstreamProtocolError("Invalid upstream JSON response") from exc
                                            if not isinstance(resp_obj, dict):
                                                raise UpstreamProtocolError("Upstream JSON response must be an object")
                                            if target.provider.dialect == "openai-responses":
                                                gem_resp, final_usage = openai_responses_to_gemini_unary(
                                                    resp_obj, model_version=target.ref, replay_cache=replay_cache, tool_ctx=tool_ctx
                                                )
                                            elif target.provider.dialect == "anthropic-messages":
                                                gem_resp, final_usage = anthropic_to_gemini_unary(
                                                    resp_obj, model_version=target.ref, replay_cache=replay_cache, tool_ctx=tool_ctx
                                                )
                                            else:
                                                gem_resp, final_usage = openai_chat_to_gemini_unary(
                                                    resp_obj, model_version=target.ref, replay_cache=replay_cache, tool_ctx=tool_ctx
                                                )
                                        state.breaker.record_success(target.ref)
                                        req_tier = str(final_usage.get("service_tier") or "") if isinstance(final_usage, dict) else ""
                                        elapsed_now = int((time.monotonic() - t0) * 1000)
                                        fallback_chain.append(
                                            FallbackAttempt(
                                                target=target.ref,
                                                status_code=200,
                                                account_id=active_account_id,
                                                service_tier=req_tier,
                                                elapsed_ms=elapsed_now,
                                            ).to_dict()
                                        )
                                        _append_byom_usage(
                                            state.mitm_dir,
                                            target=target,
                                            usage=final_usage,
                                            elapsed_ms=elapsed_now,
                                            status_code=200,
                                            opt=opt,
                                            request_id=request_id,
                                            attempt_id=attempt_id,
                                            upstream_bytes=len(last_payload_bytes),
                                            output_chars=_chunk_output_chars(gem_resp),
                                            fallback_chain=fallback_chain,
                                            root_class=root_class,
                                            subagent_mode=subagent_mode,
                                            account_id=active_account_id,
                                            service_tier=req_tier,
                                            wire_telemetry=last_wire_telemetry,
                                        )
                                        self._send_json(200, gem_resp)
                                        return
                            except UpstreamStreamError as exc_sse:
                                if headers_sent:
                                    raise
                                sse_code = int(exc_sse.status_code)
                                sse_msg = exc_sse.upstream_message or str(exc_sse)
                                # Multi-account ChatGPT/Codex pool failover on in-stream SSE 429/quota
                                if is_codex and sse_code in {429, 402} and active_account_id:
                                    auth_mgr = ChatGPTAuthManager(state.mitm_dir)
                                    ra_s = float(exc_sse.retry_after_s) if exc_sse.retry_after_s is not None else 60.0
                                    ra_s = max(5.0, min(3600.0, ra_s))
                                    auth_mgr.mark_account_cooldown(
                                        active_account_id,
                                        duration_sec=ra_s,
                                        reason=f"sse_{sse_code}",
                                    )
                                    tried_accounts.add(active_account_id)
                                    fallback_chain.append(
                                        FallbackAttempt(
                                            target=target.ref,
                                            status_code=sse_code,
                                            error_class=classify_upstream_error(sse_code, sse_msg),
                                            account_id=active_account_id,
                                            elapsed_ms=int((time.monotonic() - t0) * 1000),
                                        ).to_dict()
                                    )
                                    if pool_hops + 1 < max_pool_hops and auth_mgr.is_account_pool_cooldown(
                                        exclude_ids=tried_accounts,
                                        model=target.model.id,
                                    ):
                                        pool_hops += 1
                                        continue
                                if (
                                    is_codex
                                    and _is_codex_model_access_error(sse_code, sse_msg)
                                    and active_account_id
                                ):
                                    auth_mgr = ChatGPTAuthManager(state.mitm_dir)
                                    tried_accounts.add(active_account_id)
                                    fallback_chain.append(
                                        FallbackAttempt(
                                            target=target.ref,
                                            status_code=sse_code,
                                            error_class=classify_upstream_error(sse_code, sse_msg),
                                            account_id=active_account_id,
                                            elapsed_ms=int((time.monotonic() - t0) * 1000),
                                        ).to_dict()
                                    )
                                    if pool_hops + 1 < max_pool_hops and auth_mgr.has_available_account(
                                        exclude_ids=tried_accounts,
                                        model=target.model.id,
                                    ):
                                        pool_hops += 1
                                        continue
                                # Retry transient in-stream SSE errors (e.g. server_is_overloaded) before headers are sent
                                if attempt < len(retry_delays) and _is_transient_http_error(sse_code, sse_msg):
                                    if len(targets) == 1:
                                        wait_s = retry_delays[attempt]
                                        if exc_sse.retry_after_s is not None and exc_sse.retry_after_s > 0:
                                            wait_s = min(max(wait_s, float(exc_sse.retry_after_s)), max_sse_retry_wait_s)
                                        time.sleep(wait_s)
                                        attempt += 1
                                        continue
                                raise
                    except urllib.error.HTTPError as exc:
                        raw_code = int(exc.code)
                        err_body = getattr(exc, "_fb_err_body", None)
                        if err_body is None:
                            try:
                                err_body = exc.read(512).decode("utf-8", errors="replace")
                            except Exception:
                                err_body = ""
                        transient_400 = raw_code == 400 and _is_transient_http_error(raw_code, err_body)
                        err_class = classify_upstream_error(raw_code, err_body)
                        if not root_class:
                            root_class = err_class
                        fallback_chain.append(
                            FallbackAttempt(
                                target=target.ref,
                                status_code=raw_code,
                                error_class=err_class,
                                account_id=active_account_id,
                                elapsed_ms=int((time.monotonic() - t0) * 1000),
                            ).to_dict()
                        )
                        clean_detail = parse_upstream_error_message(err_body)
                        last_err_status = 503 if transient_400 else raw_code
                        last_err_msg = (
                            f"Upstream {target.ref} HTTP {raw_code} [{err_class}]: {clean_detail}"
                            if clean_detail
                            else f"Upstream {target.ref} HTTP {raw_code} [{err_class}]"
                        )
                        _append_byom_error(
                            state.mitm_dir,
                            target=target,
                            status_code=raw_code,
                            message=last_err_msg,
                            elapsed_ms=int((time.monotonic() - t0) * 1000),
                            opt=opt,
                            payload_shape=_summarize_payload_shape(last_payload_bytes) if raw_code == 400 else None,
                            request_id=request_id, attempt_id=attempt_id, upstream_bytes=len(last_payload_bytes),
                        )
                        if headers_sent:
                            if not is_breaker_neutral_error(err_class):
                                state.breaker.record_failure(target.ref)
                            elif is_probe:
                                state.breaker.record_success(target.ref)
                            self._send_stream_error(last_err_status, "Upstream HTTP error")
                            return

                        # Context overflow: only try fallback models with strictly larger context_window.
                        if err_class == ERR_CONTEXT:
                            min_context_window = max(min_context_window, target.model.context_window)
                            if is_probe:
                                state.breaker.record_success(target.ref)
                            continue

                        can_fallback = transient_400 or should_fallback_status(
                            last_err_status, cfg.routing.fallback_on_statuses
                        )
                        # Payload Error Fallback Cap (ADR-0003): at most 1 fallback hop on payload errors,
                        # skipping subsequent targets that share the same (dialect, host) endpoint.
                        if can_fallback and is_payload_error(err_class) and not transient_400:
                            failed_payload_endpoints.add(endpoint_key)
                            if payload_fallbacks >= 1:
                                can_fallback = False
                            else:
                                payload_fallbacks += 1

                        if can_fallback:
                            if not is_breaker_neutral_error(err_class):
                                state.breaker.record_failure(target.ref)
                            elif is_probe:
                                state.breaker.record_success(target.ref)
                            continue
                        # Clear a possible half-open probe for non-retryable or breaker-neutral errors.
                        if is_probe or not is_breaker_neutral_error(err_class):
                            state.breaker.record_success(target.ref)
                        self._send_json(last_err_status, {"error": {"code": last_err_status, "message": last_err_msg}})
                        return
                    except UpstreamStreamError as exc:
                        raw_code = int(exc.status_code)
                        err_body = exc.upstream_message or str(exc)
                        err_class = classify_upstream_error(raw_code, err_body)
                        if not root_class:
                            root_class = err_class
                        fallback_chain.append(
                            FallbackAttempt(
                                target=target.ref,
                                status_code=raw_code,
                                error_class=err_class,
                                account_id=active_account_id,
                                elapsed_ms=int((time.monotonic() - t0) * 1000),
                            ).to_dict()
                        )
                        clean_detail = parse_upstream_error_message(err_body) or str(exc)
                        last_err_status = raw_code
                        code_tag = f"{err_class}/{exc.error_code}" if exc.error_code else err_class
                        last_err_msg = f"Upstream {target.ref} SSE {raw_code} [{code_tag}]: {clean_detail}"
                        _append_byom_error(
                            state.mitm_dir,
                            target=target,
                            status_code=raw_code,
                            message=last_err_msg,
                            elapsed_ms=int((time.monotonic() - t0) * 1000),
                            opt=opt,
                            request_id=request_id,
                            attempt_id=attempt_id,
                            upstream_bytes=len(last_payload_bytes),
                            usage=final_usage,
                        )
                        if headers_sent:
                            if not is_breaker_neutral_error(err_class):
                                state.breaker.record_failure(target.ref)
                            elif is_probe:
                                state.breaker.record_success(target.ref)
                            self._send_stream_error(last_err_status, last_err_msg)
                            return
                        if err_class == ERR_CONTEXT:
                            min_context_window = max(min_context_window, target.model.context_window)
                            if is_probe:
                                state.breaker.record_success(target.ref)
                            continue
                        can_fallback = has_more_targets and should_fallback_status(
                            last_err_status, cfg.routing.fallback_on_statuses
                        )
                        if can_fallback and is_payload_error(err_class):
                            failed_payload_endpoints.add(endpoint_key)
                            if payload_fallbacks >= 1:
                                can_fallback = False
                            else:
                                payload_fallbacks += 1
                        if can_fallback:
                            if not is_breaker_neutral_error(err_class):
                                state.breaker.record_failure(target.ref)
                            elif is_probe:
                                state.breaker.record_success(target.ref)
                            continue
                        if is_probe or not is_breaker_neutral_error(err_class):
                            state.breaker.record_success(target.ref)
                        self._send_json(last_err_status, {"error": {"code": last_err_status, "message": last_err_msg}})
                        return
                    except (BrokenPipeError, ConnectionResetError):
                        state.breaker.record_success(target.ref)
                        return
                    except ValueError as exc:
                        if attempt_id:
                            state.breaker.record_failure(target.ref)
                            _append_byom_error(state.mitm_dir, target=target, status_code=502,
                                message="Invalid upstream data", elapsed_ms=int((time.monotonic() - t0) * 1000),
                                opt=opt, request_id=request_id, attempt_id=attempt_id,
                                upstream_bytes=len(last_payload_bytes), usage=final_usage)
                            if headers_sent:
                                self._send_stream_error(502, "Invalid upstream data")
                                return
                            last_err_status, last_err_msg = 502, "Invalid upstream data"
                            continue
                        state.breaker.record_success(target.ref)
                        self._send_json(400, {"error": {"code": 400, "message": str(exc)}})
                        return
                    except Exception as exc:
                        last_err_status = 502
                        exc_detail = str(exc).strip()[:200] if isinstance(exc, UpstreamProtocolError) else ""
                        last_err_msg = (
                            f"Upstream {target.ref} error: {type(exc).__name__} ({exc_detail})"
                            if exc_detail
                            else f"Upstream {target.ref} error: {type(exc).__name__}"
                        )
                        _append_byom_error(
                            state.mitm_dir,
                            target=target,
                            status_code=last_err_status,
                            message=last_err_msg,
                            elapsed_ms=int((time.monotonic() - t0) * 1000),
                            opt=opt,
                            request_id=request_id, attempt_id=attempt_id, upstream_bytes=len(last_payload_bytes),
                            usage=final_usage,
                        )
                        state.breaker.record_failure(target.ref)
                        if headers_sent:
                            self._send_stream_error(last_err_status, "Upstream stream failed or was incomplete")
                            return
                        continue

                self._send_json(last_err_status, {"error": {"code": last_err_status, "message": last_err_msg}})
            finally:
                state._limiter.release()

    return _BYOMHandler


def create_byom_server(
    *,
    host: str = BYOM_DEFAULT_HOST,
    port: int = BYOM_DEFAULT_PORT,
    mitm_dir: Path | None = None,
) -> ThreadingHTTPServer:
    """Create a loopback-only ``ThreadingHTTPServer`` for the FrostByte BYOM gateway."""
    safe_host = validate_bind_host(host)
    state = BYOMGatewayState(mitm_dir=mitm_dir)
    return ThreadingHTTPServer((safe_host, int(port)), make_byom_handler(state))
