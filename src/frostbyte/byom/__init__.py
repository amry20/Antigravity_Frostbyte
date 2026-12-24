"""FrostByte BYOM (Bring Your Own Model) Provider Gateway.

Brings Ollama / LM Studio, OpenAI-compatible APIs (OpenRouter, DeepSeek, Groq,
vLLM, OpenAI), and Anthropic Messages APIs into Google Antigravity's model
picker, Orchestrator, and /swarm without binary patching.
"""

from __future__ import annotations

BYOM_DEFAULT_HOST = "127.0.0.1"
BYOM_DEFAULT_PORT = 8788
BYOM_LOCAL_API_KEY = "frostbyte-byom-local"

# Valid standard base64 of "skip_thought_signature_validator".
# Required on the Gemini wire so Antigravity's Go protobuf client never fails
# with `illegal base64 data` and native Gemini never fails with
# `HTTP 400 INVALID_THOUGHT_SIGNATURE` after model switching.
PLACEHOLDER_THOUGHT_SIGNATURE = "c2tpcF90aG91Z2h0X3NpZ25hdHVyZV92YWxpZGF0b3I="

from .config import (
    BYOMConfig,
    BYOMModelConfig,
    BYOMProviderConfig,
    BYOMRoutingConfig,
    PROVIDER_PRESETS,
    load_byom_config,
    save_byom_config,
)
from .optimizer import BYOMOptimizationResult, BYOMRequestOptimizer
from .replay_cache import ReplayCache, default_replay_cache

__all__ = [
    "BYOM_DEFAULT_HOST",
    "BYOM_DEFAULT_PORT",
    "BYOM_LOCAL_API_KEY",
    "PLACEHOLDER_THOUGHT_SIGNATURE",
    "BYOMConfig",
    "BYOMModelConfig",
    "BYOMOptimizationResult",
    "BYOMProviderConfig",
    "BYOMRequestOptimizer",
    "BYOMRoutingConfig",
    "PROVIDER_PRESETS",
    "ReplayCache",
    "default_replay_cache",
    "load_byom_config",
    "save_byom_config",
]
