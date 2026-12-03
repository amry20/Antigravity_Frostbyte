"""Configuration resolution for AntigravityFrostByte."""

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
    explicit = os.environ.get("FROSTBYTE_DATA_DIR") or os.environ.get("PLUGIN_DATA")
    if explicit:
        return Path(explicit).expanduser()
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            return Path(local_app) / "frostbyte"
    xdg_data = os.environ.get("XDG_DATA_HOME")
    if xdg_data:
        return Path(xdg_data).expanduser() / "frostbyte"
    return Path.home() / ".local" / "share" / "frostbyte"


@dataclass(frozen=True)
class Config:
    """Runtime settings for frostbyte."""

    data_dir: Path
    max_bytes: int = 2048
    cache_ttl_seconds: int = 300
    bypass: bool = False
    guard_reads: bool = True
    guard_read_max_lines: int = 200
    guard_read_max_bytes: int = 16384
    guard_read_dedup: bool = True
    guard_read_dedup_ttl_seconds: int = 180
    guard_writes: bool = True
    guard_write_max_lines: int = 100
    guard_urls: bool = False
    prefer_codebase_memory: bool = True
    guard_tool_loops: bool = True
    guard_repeat_failures: int = 2
    guard_discovery_burst: int = 4
    guard_session_ttl_seconds: int = 300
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

    @property
    def symbol_index_dir(self) -> Path:
        return self.data_dir / "symbol_index"

    @property
    def map_dir(self) -> Path:
        return self.data_dir / "maps"

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            data_dir=default_data_dir(),
            max_bytes=max(256, _env_int("FROSTBYTE_MAX_BYTES", 2048)),
            cache_ttl_seconds=max(0, _env_int("FROSTBYTE_CACHE_TTL", 300)),
            bypass=_env_bool("FROSTBYTE_BYPASS", False),
            guard_reads=_env_bool("FROSTBYTE_GUARD_READS", True),
            guard_read_max_lines=max(20, _env_int("FROSTBYTE_GUARD_READ_MAX_LINES", 200)),
            guard_read_max_bytes=max(512, _env_int("FROSTBYTE_GUARD_READ_MAX_BYTES", 16384)),
            guard_read_dedup=_env_bool("FROSTBYTE_GUARD_READ_DEDUP", True),
            guard_read_dedup_ttl_seconds=max(0, _env_int("FROSTBYTE_GUARD_READ_DEDUP_TTL", 180)),
            guard_writes=_env_bool("FROSTBYTE_GUARD_WRITES", True),
            guard_write_max_lines=max(20, _env_int("FROSTBYTE_GUARD_WRITE_MAX_LINES", 100)),
            guard_urls=_env_bool("FROSTBYTE_GUARD_URLS", False),
            prefer_codebase_memory=_env_bool("FROSTBYTE_PREFER_CODEBASE_MEMORY", True),
            guard_tool_loops=_env_bool("FROSTBYTE_GUARD_TOOL_LOOPS", True),
            guard_repeat_failures=max(2, _env_int("FROSTBYTE_GUARD_REPEAT_FAILURES", 2)),
            guard_discovery_burst=max(2, _env_int("FROSTBYTE_GUARD_DISCOVERY_BURST", 4)),
            guard_session_ttl_seconds=max(0, _env_int("FROSTBYTE_GUARD_SESSION_TTL", 300)),
            llm_enabled=_env_bool("FROSTBYTE_LLM", False),
            llm_min_bytes=max(1024, _env_int("FROSTBYTE_LLM_MIN_BYTES", 8192)),
            llm_timeout_seconds=max(0.5, _env_float("FROSTBYTE_LLM_TIMEOUT", 3.0)),
            llm_model=os.environ.get("FROSTBYTE_LLM_MODEL", "gemini-2.5-flash"),
        )
