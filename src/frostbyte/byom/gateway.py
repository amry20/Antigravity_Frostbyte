"""Loopback-only Gemini-wire HTTP Gateway for FrostByte BYOM providers."""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from frostbyte.state_store import resolve_mitm_dir

from . import BYOM_DEFAULT_HOST, BYOM_DEFAULT_PORT
from .chatgpt_auth import ChatGPTAuthManager, apply_codex_headers
from .config import (
    BYOMConfig,
    BYOMModelConfig,
    BYOMProviderConfig,
    load_byom_config,
    validate_bind_host,
    validate_provider_base_url,
)
from .optimizer import BYOMOptimizationResult, BYOMRequestOptimizer
from .replay_cache import ReplayCache, default_replay_cache
from .router import CircuitBreaker, ModelRouter, ResolvedTarget, SlidingRateLimiter, should_fallback_status
from .translators import format_sse_data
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
)

MAX_REQUEST_BYTES = 32 * 1024 * 1024  # 32 MiB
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
        with urllib.request.urlopen(req, timeout=timeout) as resp:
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
        with urllib.request.urlopen(req, timeout=timeout) as resp:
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


def fetch_provider_models(
    *,
    base_url: str,
    dialect: str = "openai-compatible",
    api_key: str = "",
    api_key_env: str = "",
    custom_headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Fetch available model IDs from an OpenAI-compatible or Anthropic provider."""
    import os

    t0 = time.monotonic()
    try:
        base = validate_provider_base_url(base_url)
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "models": [], "elapsed_ms": 0}

    key = (api_key or "").strip()
    if not key and api_key_env:
        key = os.environ.get(api_key_env.strip(), "").strip()

    headers: dict[str, str] = {"Accept": "application/json", "User-Agent": "AntigravityFrostByte-BYOM/1.0"}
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
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
            data = json.loads(raw)
        models: list[str] = []
        if isinstance(data, dict):
            items = data.get("data") or data.get("models") or []
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, str) and item.strip():
                        models.append(item.strip())
                    elif isinstance(item, dict):
                        mid = str(item.get("id") or item.get("name") or "").strip()
                        if mid:
                            models.append(mid)
        elif isinstance(data, list):
            for item in data:
                if isinstance(item, str) and item.strip():
                    models.append(item.strip())
                elif isinstance(item, dict) and item.get("id"):
                    models.append(str(item["id"]).strip())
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
            "count": len(unique_models),
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }
    except urllib.error.HTTPError as exc:
        return {
            "ok": False,
            "status": int(exc.code),
            "error": f"HTTP {exc.code} from {url}",
            "models": [],
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc)[:200],
            "models": [],
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }


def _is_chatgpt_codex_provider(provider: BYOMProviderConfig) -> bool:
    return provider.auth_mode == "chatgpt-codex" or "chatgpt.com/backend-api/codex" in (provider.base_url or "")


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
) -> tuple[str, dict[str, str], bytes]:
    provider = target.provider
    base = validate_provider_base_url(provider.base_url)
    api_key = provider.resolved_api_key()
    is_codex = _is_chatgpt_codex_provider(provider)
    eff = target.effort if effort_override is None else effort_override
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if (stream or is_codex) else "application/json",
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
            url = f"{base}/responses"
            tok, acc_id = ChatGPTAuthManager(mitm_dir).get_valid_token(force_refresh=force_refresh_auth)
            headers["Authorization"] = f"Bearer {tok}"
            apply_codex_headers(headers, acc_id)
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
            replay_cache=replay_cache,
            codex_backend=is_codex,
        )
        if is_codex and payload.get("prompt_cache_key"):
            headers.setdefault("session_id", str(payload["prompt_cache_key"]))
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
        with urllib.request.urlopen(req, timeout=timeout) as resp:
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


def _append_byom_usage(
    mitm_dir: Path,
    *,
    target: ResolvedTarget,
    usage: dict[str, int],
    elapsed_ms: int,
    status_code: int,
    opt: BYOMOptimizationResult | None = None,
    error: str = "",
) -> None:
    try:
        mitm_dir.mkdir(parents=True, exist_ok=True)
        rec: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "host": f"byom:{target.provider.id}",
            "path": f"/v1beta/models/{target.ref}",
            "model": f"byom/{target.ref}",
            "status_code": status_code,
            "elapsed_ms": elapsed_ms,
            "turn_kind": opt.turn_kind if opt is not None else "byom",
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
            "context_config_hash": opt.context_config_hash if opt is not None else "",
            "transport": "byom",
            "prompt_tokens": int(usage.get("prompt_tokens", 0)),
            "cached_tokens": int(usage.get("cached_tokens", 0)),
            "candidates_tokens": int(usage.get("candidates_tokens", 0)),
            "thoughts_tokens": int(usage.get("thoughts_tokens", 0)),
            "output_tokens": int(usage.get("candidates_tokens", 0)),
            "total_tokens": int(usage.get("prompt_tokens", 0)) + int(usage.get("candidates_tokens", 0)),
            "routing_reason": target.reason,
        }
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
) -> None:
    _append_byom_usage(
        mitm_dir,
        target=target,
        usage={},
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

        def do_GET(self) -> None:  # noqa: N802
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

            if path in {"/models", "/v1beta/models", "/v1/models"}:
                cfg = state.current_config()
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
                            "inputTokenLimit": m.context_window,
                            "outputTokenLimit": m.max_tokens,
                            "supportedGenerationMethods": ["generateContent", "streamGenerateContent", "countTokens"],
                        })
                self._send_json(200, {"models": models_out})
                return

            self._send_json(404, {"error": {"code": 404, "message": f"Not found: {path}"}})

        def do_POST(self) -> None:  # noqa: N802
            parsed = parse_gemini_action_path(self.path)
            if parsed is None:
                self._send_json(404, {"error": {"code": 404, "message": f"Unsupported path: {self.path}"}})
                return

            model_ref, action = parsed
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            if length > MAX_REQUEST_BYTES:
                self._send_json(413, {"error": {"code": 413, "message": "Request body exceeds 32 MiB limit"}})
                return
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                gemini_req = json.loads(raw_body.decode("utf-8", errors="replace"))
                if not isinstance(gemini_req, dict):
                    raise ValueError("JSON body must be an object")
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
                targets = router.plan_targets(model_ref, gemini_req)
                if not targets:
                    self._send_json(404, {"error": {"code": 404, "message": f"BYOM model not found: {model_ref}"}})
                    return

                stream = action == "streamGenerateContent"
                last_err_status = 502
                last_err_msg = "No BYOM upstream succeeded"

                for target in targets:
                    allowed, _ = state.breaker.allow(target.ref)
                    if not allowed and len(targets) > 1:
                        continue
                    t0 = time.monotonic()
                    is_codex = _is_chatgpt_codex_provider(target.provider)
                    opt = state.optimizer.optimize(gemini_req, target=target)
                    headers_sent = False
                    last_payload_bytes = b""
                    try:
                        def _open_upstream(*, force_refresh: bool = False):
                            nonlocal last_payload_bytes
                            url, headers, payload_bytes = _build_upstream_request(
                                target,
                                opt.request,
                                stream=stream,
                                cfg=cfg,
                                replay_cache=state.replay_cache,
                                mitm_dir=state.mitm_dir,
                                force_refresh_auth=force_refresh,
                                effort_override=opt.effective_effort,
                            )
                            last_payload_bytes = payload_bytes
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
                            return urllib.request.urlopen(req, timeout=180.0)

                        resp_ctx = None
                        retry_delays = (1.2, 2.5)
                        for attempt in range(len(retry_delays) + 1):
                            try:
                                resp_ctx = _open_upstream(force_refresh=False)
                                break
                            except urllib.error.HTTPError as exc_open:
                                if exc_open.code == 401 and is_codex and attempt == 0:
                                    resp_ctx = _open_upstream(force_refresh=True)
                                    break
                                try:
                                    probe_err = exc_open.read(512).decode("utf-8", errors="replace")
                                except Exception:
                                    probe_err = ""
                                # Re-attach body for outer handler if we stop retrying
                                exc_open._fb_err_body = probe_err  # type: ignore[attr-defined]
                                if attempt < len(retry_delays) and _is_transient_http_error(int(exc_open.code), probe_err):
                                    # Only retry same target if no fallback or on transient-400/5xx busy spikes
                                    if int(exc_open.code) == 400 or len(targets) == 1:
                                        time.sleep(retry_delays[attempt])
                                        continue
                                raise

                        with resp_ctx as resp:
                            if is_codex:
                                try:
                                    ChatGPTAuthManager(state.mitm_dir).update_quota_from_headers(resp.headers)
                                except Exception:
                                    pass
                            if stream:
                                self.send_response(200)
                                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                                self.send_header("Cache-Control", "no-cache")
                                self.send_header("Connection", "close")
                                self.end_headers()
                                headers_sent = True
                                final_usage: dict[str, int] = {}
                                streamed_chars = 0
                                if target.provider.dialect == "anthropic-messages":
                                    iterator = iter_anthropic_sse_to_gemini(
                                        resp, model_version=target.ref, replay_cache=state.replay_cache
                                    )
                                elif target.provider.dialect == "openai-responses":
                                    iterator = iter_openai_responses_sse_to_gemini(
                                        resp, model_version=target.ref, replay_cache=state.replay_cache
                                    )
                                else:
                                    iterator = iter_openai_sse_to_gemini(
                                        resp, model_version=target.ref, replay_cache=state.replay_cache
                                    )
                                for chunk, usage in iterator:
                                    streamed_chars += _chunk_output_chars(chunk)
                                    self.wfile.write(format_sse_data(chunk))
                                    self.wfile.flush()
                                    if usage:
                                        final_usage = usage
                                if not final_usage.get("prompt_tokens") and opt.wire_bytes > 0:
                                    final_usage = {
                                        **final_usage,
                                        "prompt_tokens": max(1, opt.wire_bytes // 4),
                                        "candidates_tokens": int(final_usage.get("candidates_tokens") or 0)
                                        or max(1, streamed_chars // 4),
                                    }
                                state.breaker.record_success(target.ref)
                                _append_byom_usage(
                                    state.mitm_dir,
                                    target=target,
                                    usage=final_usage,
                                    elapsed_ms=int((time.monotonic() - t0) * 1000),
                                    status_code=200,
                                    opt=opt,
                                )
                                return
                            else:
                                if target.provider.dialect == "openai-responses":
                                    gem_resp, final_usage = openai_responses_sse_to_gemini_unary(
                                        resp, model_version=target.ref, replay_cache=state.replay_cache
                                    )
                                else:
                                    resp_obj = json.loads(resp.read().decode("utf-8", errors="replace"))
                                    if target.provider.dialect == "anthropic-messages":
                                        gem_resp, final_usage = anthropic_to_gemini_unary(
                                            resp_obj, model_version=target.ref, replay_cache=state.replay_cache
                                        )
                                    else:
                                        gem_resp, final_usage = openai_chat_to_gemini_unary(
                                            resp_obj, model_version=target.ref, replay_cache=state.replay_cache
                                        )
                                if not final_usage.get("prompt_tokens") and opt.wire_bytes > 0:
                                    out_chars = _chunk_output_chars(gem_resp)
                                    final_usage = {
                                        **final_usage,
                                        "prompt_tokens": max(1, opt.wire_bytes // 4),
                                        "candidates_tokens": int(final_usage.get("candidates_tokens") or 0)
                                        or max(1, out_chars // 4),
                                    }
                                state.breaker.record_success(target.ref)
                                _append_byom_usage(
                                    state.mitm_dir,
                                    target=target,
                                    usage=final_usage,
                                    elapsed_ms=int((time.monotonic() - t0) * 1000),
                                    status_code=200,
                                    opt=opt,
                                )
                                self._send_json(200, gem_resp)
                                return
                    except urllib.error.HTTPError as exc:
                        raw_code = int(exc.code)
                        err_body = getattr(exc, "_fb_err_body", None)
                        if err_body is None:
                            try:
                                err_body = exc.read(512).decode("utf-8", errors="replace")
                            except Exception:
                                err_body = ""
                        transient_400 = raw_code == 400 and _is_transient_http_error(raw_code, err_body)
                        last_err_status = 503 if transient_400 else raw_code
                        last_err_msg = f"Upstream {target.ref} HTTP {raw_code}: {err_body[:240]}"
                        _append_byom_error(
                            state.mitm_dir,
                            target=target,
                            status_code=raw_code,
                            message=last_err_msg,
                            elapsed_ms=int((time.monotonic() - t0) * 1000),
                            opt=opt,
                            payload_shape=_summarize_payload_shape(last_payload_bytes) if raw_code == 400 else None,
                        )
                        if headers_sent:
                            return
                        if transient_400 or should_fallback_status(last_err_status, cfg.routing.fallback_on_statuses):
                            state.breaker.record_failure(target.ref)
                            continue
                        self._send_json(last_err_status, {"error": {"code": last_err_status, "message": last_err_msg}})
                        return
                    except Exception as exc:
                        last_err_status = 502
                        last_err_msg = f"Upstream {target.ref} error: {type(exc).__name__}: {exc}"
                        _append_byom_error(
                            state.mitm_dir,
                            target=target,
                            status_code=last_err_status,
                            message=last_err_msg,
                            elapsed_ms=int((time.monotonic() - t0) * 1000),
                            opt=opt,
                        )
                        if headers_sent:
                            return
                        state.breaker.record_failure(target.ref)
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
