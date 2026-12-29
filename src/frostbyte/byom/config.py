"""BYOM provider vault configuration, presets, secret masking, and URL validation."""

from __future__ import annotations

import ipaddress
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from frostbyte.state_store import resolve_mitm_dir

BYOM_CONFIG_FILENAME = "byom_config.json"
MASKED_SECRET = "••••••••"

ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# Provider presets modeled after agy-byom's preset registry.
PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "ollama": {
        "id": "ollama",
        "name": "Ollama (Local)",
        "dialect": "openai-compatible",
        "base_url": "http://127.0.0.1:11434/v1",
        "api_key_optional": True,
        "local": True,
        "default_context_window": 131072,
        "default_max_tokens": 16384,
    },
    "lmstudio": {
        "id": "lmstudio",
        "name": "LM Studio (Local)",
        "dialect": "openai-compatible",
        "base_url": "http://127.0.0.1:1234/v1",
        "api_key_optional": True,
        "local": True,
        "default_context_window": 131072,
        "default_max_tokens": 16384,
    },
    "openai": {
        "id": "openai",
        "name": "OpenAI",
        "dialect": "openai-compatible",
        "base_url": "https://api.openai.com/v1",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 200000,
        "default_max_tokens": 65536,
    },
    "openrouter": {
        "id": "openrouter",
        "name": "OpenRouter",
        "dialect": "openai-compatible",
        "base_url": "https://openrouter.ai/api/v1",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 200000,
        "default_max_tokens": 32768,
    },
    "deepseek": {
        "id": "deepseek",
        "name": "DeepSeek",
        "dialect": "openai-compatible",
        "base_url": "https://api.deepseek.com/v1",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 128000,
        "default_max_tokens": 16384,
    },
    "groq": {
        "id": "groq",
        "name": "Groq",
        "dialect": "openai-compatible",
        "base_url": "https://api.groq.com/openai/v1",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 131072,
        "default_max_tokens": 32768,
    },
    "anthropic": {
        "id": "anthropic",
        "name": "Anthropic",
        "dialect": "anthropic-messages",
        "base_url": "https://api.anthropic.com",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 200000,
        "default_max_tokens": 64000,
    },
    "chatgpt": {
        "id": "chatgpt",
        "name": "ChatGPT (Codex OAuth)",
        "dialect": "openai-responses",
        "base_url": "https://chatgpt.com/backend-api/codex",
        "auth_mode": "chatgpt-codex",
        "api_key_optional": True,
        "local": False,
        "default_context_window": 200000,
        "default_max_tokens": 65536,
    },
    "vllm": {
        "id": "vllm",
        "name": "vLLM (Local)",
        "dialect": "openai-compatible",
        "base_url": "http://127.0.0.1:8000/v1",
        "api_key_optional": True,
        "local": True,
        "default_context_window": 131072,
        "default_max_tokens": 16384,
    },
    "llamacpp": {
        "id": "llamacpp",
        "name": "llama.cpp Server (Local)",
        "dialect": "openai-compatible",
        "base_url": "http://127.0.0.1:8080/v1",
        "api_key_optional": True,
        "local": True,
        "default_context_window": 131072,
        "default_max_tokens": 16384,
    },
    "litellm": {
        "id": "litellm",
        "name": "LiteLLM Proxy (Local)",
        "dialect": "openai-compatible",
        "base_url": "http://127.0.0.1:4000/v1",
        "api_key_optional": True,
        "local": True,
        "default_context_window": 200000,
        "default_max_tokens": 32768,
    },
    "together": {
        "id": "together",
        "name": "Together AI",
        "dialect": "openai-compatible",
        "base_url": "https://api.together.xyz/v1",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 131072,
        "default_max_tokens": 16384,
    },
    "fireworks": {
        "id": "fireworks",
        "name": "Fireworks AI",
        "dialect": "openai-compatible",
        "base_url": "https://api.fireworks.ai/inference/v1",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 131072,
        "default_max_tokens": 16384,
    },
    "mistral": {
        "id": "mistral",
        "name": "Mistral AI",
        "dialect": "openai-compatible",
        "base_url": "https://api.mistral.ai/v1",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 128000,
        "default_max_tokens": 16384,
    },
    "xai": {
        "id": "xai",
        "name": "xAI (Grok)",
        "dialect": "openai-compatible",
        "base_url": "https://api.x.ai/v1",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 256000,
        "default_max_tokens": 32768,
    },
    "zhipu": {
        "id": "zhipu",
        "name": "Z.ai / Zhipu GLM",
        "dialect": "openai-compatible",
        "base_url": "https://api.z.ai/api/paas/v4",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 200000,
        "default_max_tokens": 16384,
    },
    "moonshot": {
        "id": "moonshot",
        "name": "Moonshot / Kimi",
        "dialect": "openai-compatible",
        "base_url": "https://api.moonshot.ai/v1",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 256000,
        "default_max_tokens": 16384,
    },
    "qwen": {
        "id": "qwen",
        "name": "Qwen / DashScope",
        "dialect": "openai-compatible",
        "base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 131072,
        "default_max_tokens": 16384,
    },
    "openai-responses": {
        "id": "openai-responses",
        "name": "OpenAI Responses API",
        "dialect": "openai-responses",
        "base_url": "https://api.openai.com/v1",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 272000,
        "default_max_tokens": 32768,
    },
    "gemini": {
        "id": "gemini",
        "name": "Google Gemini (OpenAI-compat)",
        "dialect": "openai-compatible",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 1000000,
        "default_max_tokens": 65536,
    },
    "aimlapi": {
        "id": "aimlapi",
        "name": "AI/ML API",
        "dialect": "openai-compatible",
        "base_url": "https://api.aimlapi.com/v1",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 131072,
        "default_max_tokens": 16384,
    },
    "undersky": {
        "id": "undersky",
        "name": "UnderSky",
        "dialect": "openai-compatible",
        "base_url": "https://api.undersky.ai/v1",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 131072,
        "default_max_tokens": 16384,
    },
    "nvidia": {
        "id": "nvidia",
        "name": "NVIDIA NIM",
        "dialect": "openai-compatible",
        "base_url": "https://integrate.api.nvidia.com/v1",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 131072,
        "default_max_tokens": 16384,
    },
    "codestral": {
        "id": "codestral",
        "name": "Mistral Codestral",
        "dialect": "openai-compatible",
        "base_url": "https://codestral.mistral.ai/v1",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 256000,
        "default_max_tokens": 16384,
    },
    "cerebras": {
        "id": "cerebras",
        "name": "Cerebras Inference",
        "dialect": "openai-compatible",
        "base_url": "https://api.cerebras.ai/v1",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 131072,
        "default_max_tokens": 16384,
    },
    "workers-ai": {
        "id": "workers-ai",
        "name": "Cloudflare Workers AI",
        "dialect": "openai-compatible",
        "base_url": "https://api.cloudflare.com/client/v4/accounts/ACCOUNT_ID/ai/v1",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 128000,
        "default_max_tokens": 8192,
    },
    "opencode-go": {
        "id": "opencode-go",
        "name": "OpenCode Go",
        "dialect": "openai-compatible",
        "base_url": "https://opencode.ai/zen/v1",
        "api_key_optional": False,
        "local": False,
        "default_context_window": 200000,
        "default_max_tokens": 16384,
    },
}


# Reference API pricing (USD per 1M tokens) for Reference API Equivalent reporting.
REFERENCE_MODEL_PRICING: list[tuple[str, dict[str, float]]] = [
    ("gpt-5.4", {"input_per_m": 2.50, "output_per_m": 15.00, "cache_read_per_m": 0.25}),
    ("gpt-5.3", {"input_per_m": 1.75, "output_per_m": 14.00, "cache_read_per_m": 0.175}),
    ("gpt-5.2", {"input_per_m": 1.75, "output_per_m": 14.00, "cache_read_per_m": 0.175}),
    ("gpt-5-mini", {"input_per_m": 0.25, "output_per_m": 2.00, "cache_read_per_m": 0.025}),
    ("gpt-5", {"input_per_m": 1.25, "output_per_m": 10.00, "cache_read_per_m": 0.125}),
    ("gpt-4o-mini", {"input_per_m": 0.15, "output_per_m": 0.60, "cache_read_per_m": 0.075}),
    ("gpt-4o", {"input_per_m": 2.50, "output_per_m": 10.00, "cache_read_per_m": 1.25}),
    ("claude-opus-4", {"input_per_m": 15.00, "output_per_m": 75.00, "cache_read_per_m": 1.50, "cache_create_per_m": 18.75}),
    ("claude-sonnet-4", {"input_per_m": 3.00, "output_per_m": 15.00, "cache_read_per_m": 0.30, "cache_create_per_m": 3.75}),
    ("claude-haiku-4", {"input_per_m": 0.80, "output_per_m": 4.00, "cache_read_per_m": 0.08, "cache_create_per_m": 1.00}),
    ("gemini-2.5-pro", {"input_per_m": 1.25, "output_per_m": 10.00, "cache_read_per_m": 0.31}),
    ("gemini-2.5-flash", {"input_per_m": 0.15, "output_per_m": 0.60, "cache_read_per_m": 0.0375}),
    ("deepseek-reasoner", {"input_per_m": 0.55, "output_per_m": 2.19, "cache_read_per_m": 0.14}),
    ("deepseek-chat", {"input_per_m": 0.27, "output_per_m": 1.10, "cache_read_per_m": 0.07}),
]


def is_opencode_go_provider(provider: "BYOMProviderConfig") -> bool:
    """Return True if *provider* targets OpenCode Go (opencode.ai or id/preset opencode-go)."""
    if (provider.id or "").strip().lower() == "opencode-go":
        return True
    if str(getattr(provider, "preset", "") or "").strip().lower() == "opencode-go":
        return True
    host = (urlparse(provider.base_url or "").hostname or "").strip().lower()
    return host == "opencode.ai" or host.endswith(".opencode.ai")


def apply_opencode_go_headers(
    provider: "BYOMProviderConfig",
    headers: dict[str, str],
    *,
    session_id: str = "",
) -> dict[str, str]:
    """Attach OpenCode Go session/client headers when routing to opencode.ai."""
    if not is_opencode_go_provider(provider):
        return headers
    out = dict(headers)
    if session_id:
        out.setdefault("x-opencode-session", session_id)
        out.setdefault("x-session-id", session_id)
    out.setdefault("x-opencode-client", "frostbyte-byom")
    return out


def lookup_reference_pricing(model_id: str) -> dict[str, float] | None:
    """Return reference API pricing dict (USD per 1M tokens) for well-known model IDs."""
    low = (model_id or "").strip().lower()
    if not low:
        return None
    # Strip optional provider prefix like "openai/gpt-5" or "anthropic/claude-sonnet-4"
    tail = low.rsplit("/", 1)[-1]
    for prefix, prices in REFERENCE_MODEL_PRICING:
        if tail.startswith(prefix) or prefix in tail:
            return dict(prices)
    return None


def _compute_cost_usd(
    prices: dict[str, float],
    *,
    prompt_tokens: int,
    output_tokens: int,
    cached_tokens: int = 0,
    cache_create_tokens: int = 0,
) -> float:
    in_per_m = max(0.0, float(prices.get("input_per_m") or 0.0))
    out_per_m = max(0.0, float(prices.get("output_per_m") or 0.0))
    cache_read_per_m = max(0.0, float(prices.get("cache_read_per_m") or 0.0))
    cache_create_per_m = max(0.0, float(prices.get("cache_create_per_m") or 0.0))
    uncached_in = max(0, int(prompt_tokens) - max(0, int(cached_tokens)) - max(0, int(cache_create_tokens)))
    cost = (
        uncached_in * in_per_m
        + max(0, int(cached_tokens)) * (cache_read_per_m if cache_read_per_m > 0 else in_per_m)
        + max(0, int(cache_create_tokens)) * (cache_create_per_m if cache_create_per_m > 0 else in_per_m)
        + max(0, int(output_tokens)) * out_per_m
    ) / 1_000_000.0
    return round(cost, 6)


def estimate_model_cost_usd(
    model: "BYOMModelConfig | None",
    *,
    model_id: str = "",
    prompt_tokens: int = 0,
    output_tokens: int = 0,
    cached_tokens: int = 0,
    cache_create_tokens: int = 0,
) -> dict[str, float | None]:
    """Compute configured estimated cost and reference API equivalent cost (USD)."""
    configured_cost: float | None = None
    if model is not None and (
        model.input_per_m > 0 or model.output_per_m > 0
        or model.cache_read_per_m > 0 or model.cache_create_per_m > 0
    ):
        configured_cost = _compute_cost_usd(
            {
                "input_per_m": model.input_per_m,
                "output_per_m": model.output_per_m,
                "cache_read_per_m": model.cache_read_per_m,
                "cache_create_per_m": model.cache_create_per_m,
            },
            prompt_tokens=prompt_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            cache_create_tokens=cache_create_tokens,
        )
    mid = (model.id if model is not None else "") or model_id
    ref_prices = lookup_reference_pricing(mid)
    reference_cost: float | None = None
    if ref_prices is not None:
        reference_cost = _compute_cost_usd(
            ref_prices,
            prompt_tokens=prompt_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            cache_create_tokens=cache_create_tokens,
        )
    return {
        "estimated_cost_usd": configured_cost,
        "reference_cost_usd": reference_cost,
    }


def validate_bind_host(host: str) -> str:
    """Enforce loopback-only bind addresses."""
    clean = (host or "").strip().lower()
    if clean not in ALLOWED_LOOPBACK_HOSTS:
        raise ValueError(f"BYOM gateway must bind to loopback only (got {host!r})")
    return clean


def validate_provider_base_url(url: str, *, allow_http_local: bool = True) -> str:
    """Validate provider upstream URL with SSRF & scheme guards.

    Remote providers require ``https://``. Loopback hosts (Ollama, LM Studio,
    local vLLM/llama.cpp, unit-test servers) may use ``http://``. Cloud
    metadata / link-local IP ranges (e.g. 169.254.169.254) are always rejected.
    """
    raw = (url or "").strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw) or "\\" in raw:
        raise ValueError("Invalid control character or backslash in provider base_url")
    parsed = urlparse(raw)
    if parsed.username is not None or parsed.password is not None or "?" in raw or "#" in raw or parsed.params:
        raise ValueError("Provider base_url must not contain userinfo, query, fragment, or parameters")
    # Accessing port also validates malformed/non-numeric ports.
    _ = parsed.port
    clean = raw.rstrip("/")
    scheme = (parsed.scheme or "").lower()
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise ValueError(f"Invalid provider base_url (missing host): {url!r}")
    if scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported scheme {scheme!r} in provider base_url: {url!r}")

    is_loopback = hostname in ALLOWED_LOOPBACK_HOSTS
    try:
        ip = ipaddress.ip_address(hostname)
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise ValueError(f"Blocked link-local/metadata IP in provider base_url: {url!r}")
        if ip.is_loopback:
            is_loopback = True
    except ValueError as exc:
        if "Blocked link-local" in str(exc):
            raise
        # Hostname, not an IP literal.
        if hostname in {"metadata.google.internal", "metadata.goog"}:
            raise ValueError(f"Blocked cloud metadata host in provider base_url: {url!r}")

    if scheme == "http" and not (allow_http_local and is_loopback):
        raise ValueError(f"Remote provider base_url must use https:// (got {url!r})")
    return clean


def provider_url_origin(url: str) -> tuple[str, str, int]:
    """Return a validated URL origin, normalizing only scheme/host/default port."""
    parsed = urlparse(validate_provider_base_url(url))
    return parsed.scheme.lower(), (parsed.hostname or "").lower(), parsed.port or (443 if parsed.scheme.lower() == "https" else 80)


def validate_codex_base_url(url: str) -> str:
    """Bind locally managed ChatGPT credentials to the exact approved API base."""
    parsed = urlparse(validate_provider_base_url(url, allow_http_local=False))
    if provider_url_origin(url) != ("https", "chatgpt.com", 443) or parsed.path.rstrip("/") != "/backend-api/codex":
        raise ValueError("ChatGPT credentials require https://chatgpt.com/backend-api/codex")
    return "https://chatgpt.com/backend-api/codex"


def is_chatgpt_codex_provider(provider: BYOMProviderConfig) -> bool:
    """Use explicit authentication mode only; URLs and IDs never select OAuth."""
    return provider.auth_mode == "chatgpt-codex"


def is_official_anthropic_url(base_url: str) -> bool:
    """Return True if *base_url* targets official api.anthropic.com."""
    host = (urlparse(base_url or "").hostname or "").strip().lower()
    return host == "api.anthropic.com" or host.endswith(".anthropic.com")


def validate_proxy_url(url: str) -> str:
    """Validate optional outbound HTTP/HTTPS/SOCKS5/SOCKS5H proxy URL (empty string disables)."""
    raw = (url or "").strip()
    if not raw:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw) or "\\" in raw:
        raise ValueError("Invalid control character or backslash in proxy_url")
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    hostname = (parsed.hostname or "").strip().lower()
    if scheme not in {"http", "https", "socks5", "socks5h"} or not hostname:
        raise ValueError(
            f"proxy_url must use http://, https://, socks5://, or socks5h:// with a valid host (got {url!r})"
        )
    _ = parsed.port
    try:
        ip = ipaddress.ip_address(hostname)
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise ValueError(f"Blocked link-local/metadata IP in proxy_url: {url!r}")
    except ValueError as exc:
        if "Blocked link-local" in str(exc):
            raise
    return raw


def _mask_proxy_url(url: str) -> str:
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.username is not None or parsed.password is not None:
        host = parsed.hostname or ""
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{MASKED_SECRET}@{host}{port}{parsed.path}"
    return url


@dataclass
class BYOMModelConfig:
    id: str
    name: str = ""
    alias: str = ""
    enabled: bool = True
    hidden: bool = False
    reasoning: bool = False
    thinking_efforts: list[str] = field(default_factory=list)
    default_thinking_level: str = "high"
    context_window: int = 131072
    max_tokens: int = 16384
    supports_images: bool = False
    supports_video: bool = False
    roles: list[str] = field(default_factory=list)  # e.g. ["orchestrator", "executor"]
    preserve_reasoning: bool = False
    system_prompt: str = ""
    compaction_effort: str = ""
    fast: bool = False
    input_per_m: float = 0.0
    output_per_m: float = 0.0
    cache_read_per_m: float = 0.0
    cache_create_per_m: float = 0.0

    def display_name(self) -> str:
        return (self.name or "").strip() or self.id

    def effective_alias(self) -> str:
        raw = (self.alias or "").strip() or self.id
        return raw.lower().replace(" ", "-")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "alias": self.alias,
            "enabled": self.enabled,
            "hidden": self.hidden,
            "reasoning": self.reasoning,
            "thinking_efforts": list(self.thinking_efforts),
            "default_thinking_level": self.default_thinking_level,
            "context_window": int(self.context_window),
            "max_tokens": int(self.max_tokens),
            "supports_images": self.supports_images,
            "supports_video": self.supports_video,
            "roles": list(self.roles),
            "preserve_reasoning": self.preserve_reasoning,
        }
        if self.system_prompt:
            out["system_prompt"] = self.system_prompt
        if self.compaction_effort:
            out["compaction_effort"] = self.compaction_effort
        if self.fast:
            out["fast"] = True
        if self.input_per_m > 0:
            out["input_per_m"] = float(self.input_per_m)
        if self.output_per_m > 0:
            out["output_per_m"] = float(self.output_per_m)
        if self.cache_read_per_m > 0:
            out["cache_read_per_m"] = float(self.cache_read_per_m)
        if self.cache_create_per_m > 0:
            out["cache_create_per_m"] = float(self.cache_create_per_m)
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "BYOMModelConfig":
        def _nonneg_float(val: Any) -> float:
            try:
                f = float(val or 0.0)
                return f if f > 0 else 0.0
            except (TypeError, ValueError):
                return 0.0

        return cls(
            id=str(raw.get("id") or "").strip(),
            name=str(raw.get("name") or "").strip(),
            alias=str(raw.get("alias") or "").strip(),
            enabled=bool(raw.get("enabled", True)),
            hidden=bool(raw.get("hidden", False)),
            reasoning=bool(raw.get("reasoning", False)),
            thinking_efforts=[str(x).strip().lower() for x in (raw.get("thinking_efforts") or []) if str(x).strip()],
            default_thinking_level=str(raw.get("default_thinking_level") or "high").strip().lower(),
            context_window=max(1024, int(raw.get("context_window") or 131072)),
            max_tokens=max(256, int(raw.get("max_tokens") or 16384)),
            supports_images=bool(raw.get("supports_images", False)),
            supports_video=bool(raw.get("supports_video", False)),
            roles=[str(x).strip().lower() for x in (raw.get("roles") or []) if str(x).strip()],
            preserve_reasoning=bool(raw.get("preserve_reasoning", False)),
            system_prompt=str(raw.get("system_prompt") or "").strip(),
            compaction_effort=str(raw.get("compaction_effort") or "").strip().lower(),
            fast=bool(raw.get("fast", False)),
            input_per_m=_nonneg_float(raw.get("input_per_m")),
            output_per_m=_nonneg_float(raw.get("output_per_m")),
            cache_read_per_m=_nonneg_float(raw.get("cache_read_per_m")),
            cache_create_per_m=_nonneg_float(raw.get("cache_create_per_m")),
        )


@dataclass
class BYOMProviderConfig:
    id: str
    name: str
    dialect: str  # "openai-compatible" | "anthropic-messages" | "openai-responses"
    base_url: str
    api_key: str = ""
    api_key_env: str = ""
    auth_mode: str = ""  # "" | "chatgpt-codex"
    enabled: bool = True
    custom_headers: dict[str, str] = field(default_factory=dict)
    models: list[BYOMModelConfig] = field(default_factory=list)

    def resolved_api_key(self) -> str:
        if self.api_key_env:
            env_val = os.environ.get(self.api_key_env, "").strip()
            if env_val:
                return env_val
        return (self.api_key or "").strip()

    def to_dict(self, *, mask_secrets: bool = False) -> dict[str, Any]:
        api_key_out = (MASKED_SECRET if self.api_key else "") if mask_secrets else self.api_key
        headers_out = (
            {k: MASKED_SECRET for k in self.custom_headers}
            if mask_secrets
            else dict(self.custom_headers)
        )
        return {
            "id": self.id,
            "name": self.name,
            "dialect": self.dialect,
            "base_url": self.base_url,
            "api_key": api_key_out,
            "api_key_env": self.api_key_env,
            "auth_mode": self.auth_mode,
            "enabled": self.enabled,
            "custom_headers": headers_out,
            "models": [m.to_dict() for m in self.models],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "BYOMProviderConfig":
        dialect = str(raw.get("dialect") or "openai-compatible").strip().lower()
        if dialect not in {"openai-compatible", "anthropic-messages", "openai-responses"}:
            dialect = "openai-compatible"
        auth_mode = str(raw.get("auth_mode") or "").strip().lower()
        if auth_mode not in {"", "chatgpt-codex"}:
            auth_mode = ""
        models = [
            BYOMModelConfig.from_dict(m)
            for m in (raw.get("models") or [])
            if isinstance(m, dict) and str(m.get("id") or "").strip()
        ]
        raw_headers = raw.get("custom_headers")
        headers = {str(k): str(v) for k, v in raw_headers.items()} if isinstance(raw_headers, dict) else {}
        return cls(
            id=str(raw.get("id") or "").strip(),
            name=str(raw.get("name") or raw.get("id") or "").strip(),
            dialect=dialect,
            base_url=str(raw.get("base_url") or "").strip().rstrip("/"),
            api_key=str(raw.get("api_key") or "").strip(),
            api_key_env=str(raw.get("api_key_env") or "").strip(),
            auth_mode=auth_mode,
            enabled=bool(raw.get("enabled", True)),
            custom_headers=headers,
            models=models,
        )


def _parse_fallback_status_rules(raw: Any) -> list[int | str]:
    out: list[int | str] = []
    for item in (raw or []):
        s = str(item).strip().lower()
        if not s:
            continue
        if s in {"4xx", "5xx", "any"}:
            out.append(s)
        elif s.isdigit():
            code = int(s)
            if 100 <= code <= 599:
                out.append(code)
    return out


@dataclass
class BYOMRoutingConfig:
    background_model: str = ""
    multimodal_model: str = ""
    multimodal_auto_route: bool = False
    default_model: str = ""
    tier_map: dict[str, str] = field(default_factory=dict)
    compaction_effort: str = ""
    fallback_order: list[str] = field(default_factory=list)
    fallback_on_statuses: list[int | str] = field(default_factory=list)
    subagent_routing_enabled: bool = False
    subagent_routes: dict[str, str] = field(default_factory=dict)
    prompt_cache_control: bool = True
    max_requests_per_minute: int = 120
    max_concurrent: int = 16

    def to_dict(self) -> dict[str, Any]:
        return {
            "background_model": self.background_model,
            "multimodal_model": self.multimodal_model,
            "multimodal_auto_route": self.multimodal_auto_route,
            "default_model": self.default_model,
            "tier_map": dict(self.tier_map),
            "compaction_effort": self.compaction_effort,
            "fallback_order": list(self.fallback_order),
            "fallback_on_statuses": [s if isinstance(s, str) else int(s) for s in self.fallback_on_statuses],
            "subagent_routing_enabled": self.subagent_routing_enabled,
            "subagent_routes": dict(self.subagent_routes),
            "prompt_cache_control": self.prompt_cache_control,
            "max_requests_per_minute": int(self.max_requests_per_minute),
            "max_concurrent": int(self.max_concurrent),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "BYOMRoutingConfig":
        if not isinstance(raw, dict):
            return cls()
        sub_raw = raw.get("subagent_routes")
        sub_routes = {str(k).strip().lower(): str(v).strip() for k, v in sub_raw.items() if str(v).strip()} if isinstance(sub_raw, dict) else {}
        tier_raw = raw.get("tier_map")
        tier_map = {str(k).strip().lower(): str(v).strip() for k, v in tier_raw.items() if str(v).strip()} if isinstance(tier_raw, dict) else {}
        return cls(
            background_model=str(raw.get("background_model") or "").strip(),
            multimodal_model=str(raw.get("multimodal_model") or "").strip(),
            multimodal_auto_route=bool(raw.get("multimodal_auto_route", False)),
            default_model=str(raw.get("default_model") or "").strip(),
            tier_map=tier_map,
            compaction_effort=str(raw.get("compaction_effort") or "").strip().lower(),
            fallback_order=[str(x).strip() for x in (raw.get("fallback_order") or []) if str(x).strip()],
            fallback_on_statuses=_parse_fallback_status_rules(raw.get("fallback_on_statuses")),
            subagent_routing_enabled=bool(raw.get("subagent_routing_enabled", False)),
            subagent_routes=sub_routes,
            prompt_cache_control=bool(raw.get("prompt_cache_control", True)),
            max_requests_per_minute=max(1, int(raw.get("max_requests_per_minute") or 120)),
            max_concurrent=max(1, int(raw.get("max_concurrent") or 16)),
        )


@dataclass
class BYOMConfig:
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 8788
    unlock_orchestrator: bool = False
    proxy_url: str = ""
    providers: list[BYOMProviderConfig] = field(default_factory=list)
    routing: BYOMRoutingConfig = field(default_factory=BYOMRoutingConfig)

    def has_active_models(self) -> bool:
        if not self.enabled:
            return False
        return any(p.enabled and any(m.enabled for m in p.models) for p in self.providers)

    def to_dict(self, *, mask_secrets: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "enabled": self.enabled,
            "host": self.host,
            "port": int(self.port),
            "unlock_orchestrator": self.unlock_orchestrator,
            "providers": [p.to_dict(mask_secrets=mask_secrets) for p in self.providers],
            "routing": self.routing.to_dict(),
        }
        if self.proxy_url:
            out["proxy_url"] = _mask_proxy_url(self.proxy_url) if mask_secrets else self.proxy_url
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "BYOMConfig":
        if not isinstance(raw, dict):
            return cls()
        host = str(raw.get("host") or "127.0.0.1").strip()
        try:
            host = validate_bind_host(host)
        except ValueError:
            host = "127.0.0.1"
        port = int(raw.get("port") or 8788)
        if port < 1024 or port > 65535:
            port = 8788
        proxy_url = str(raw.get("proxy_url") or "").strip()
        if proxy_url:
            try:
                proxy_url = validate_proxy_url(proxy_url)
            except ValueError:
                proxy_url = ""
        providers = [
            BYOMProviderConfig.from_dict(p)
            for p in (raw.get("providers") or [])
            if isinstance(p, dict) and str(p.get("id") or "").strip()
        ]
        return cls(
            enabled=bool(raw.get("enabled", True)),
            host=host,
            port=port,
            unlock_orchestrator=bool(raw.get("unlock_orchestrator", False)),
            proxy_url=proxy_url,
            providers=providers,
            routing=BYOMRoutingConfig.from_dict(raw.get("routing") or {}),
        )


def byom_config_path(mitm_dir: Path | None = None) -> Path:
    base = Path(mitm_dir) if mitm_dir is not None else resolve_mitm_dir()
    return base / BYOM_CONFIG_FILENAME


def load_byom_config(mitm_dir: Path | None = None) -> BYOMConfig:
    path = byom_config_path(mitm_dir)
    if not path.is_file():
        return BYOMConfig()
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
        if isinstance(raw, dict):
            return BYOMConfig.from_dict(raw)
    except Exception:
        pass
    return BYOMConfig()


def save_byom_config(cfg: BYOMConfig, mitm_dir: Path | None = None) -> Path:
    validate_bind_host(cfg.host)
    if cfg.proxy_url:
        validate_proxy_url(cfg.proxy_url)
    for provider in cfg.providers:
        if is_chatgpt_codex_provider(provider):
            validate_codex_base_url(provider.base_url)
        elif provider.base_url:
            validate_provider_base_url(provider.base_url)

    path = byom_config_path(mitm_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"Refusing to write BYOM config through symlink: {path}")

    payload = json.dumps(cfg.to_dict(mask_secrets=False), indent=2, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(prefix=".byom_config_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        try:
            os.chmod(tmp_name, 0o600)
        except OSError:
            pass
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return path
