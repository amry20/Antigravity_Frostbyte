"""Configuration resolution for AntigravityFrozenByte."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def default_data_dir() -> Path:
    """Resolve persistent data directory for cache and ledger."""
    explicit = os.environ.get("FROZENBYTE_DATA_DIR") or os.environ.get("PLUGIN_DATA")
    if explicit:
        return Path(explicit).expanduser()
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            return Path(local_app) / "frozenbyte"
    xdg_data = os.environ.get("XDG_DATA_HOME")
    if xdg_data:
        return Path(xdg_data).expanduser() / "frozenbyte"
    return Path.home() / ".local" / "share" / "frozenbyte"


@dataclass(frozen=True)
class Config:
    """Runtime settings for frozenbyte."""

    data_dir: Path
    max_bytes: int = 4096
    cache_ttl_seconds: int = 300
    bypass: bool = False
    guard_reads: bool = False
    guard_read_max_lines: int = 200
    guard_urls: bool = False
    llm_enabled: bool = False
    llm_min_bytes: int = 8192
    llm_timeout_seconds: float = 3.0
    llm_model: str = "gemini-2.5-flash"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def ledger_path(self) -> Path:
        return self.data_dir / "ledger.jsonl"

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            data_dir=default_data_dir(),
            max_bytes=max(256, _env_int("FROZENBYTE_MAX_BYTES", 4096)),
            cache_ttl_seconds=max(0, _env_int("FROZENBYTE_CACHE_TTL", 300)),
            bypass=_env_bool("FROZENBYTE_BYPASS", False),
            guard_reads=_env_bool("FROZENBYTE_GUARD_READS", False),
            guard_read_max_lines=max(20, _env_int("FROZENBYTE_GUARD_READ_MAX_LINES", 200)),
            guard_urls=_env_bool("FROZENBYTE_GUARD_URLS", False),
            llm_enabled=_env_bool("FROZENBYTE_LLM", False),
            llm_min_bytes=max(1024, _env_int("FROZENBYTE_LLM_MIN_BYTES", 8192)),
            llm_timeout_seconds=max(0.5, _env_float("FROZENBYTE_LLM_TIMEOUT", 3.0)),
            llm_model=os.environ.get("FROZENBYTE_LLM_MODEL", "gemini-2.5-flash"),
        )
