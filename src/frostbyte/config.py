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


from .state_store import resolve_data_dir


def default_data_dir() -> Path:
    """Resolve persistent data directory for cache and ledger."""
    return resolve_data_dir()


@dataclass(frozen=True)
class Config:
    """Runtime settings for frostbyte."""

    data_dir: Path
    max_bytes: int = 8192
    cache_ttl_seconds: int = 300
    bypass: bool = False
    guard_reads: bool = True
    guard_auto_slice_read: bool = True
    guard_read_max_lines: int = 240
    guard_read_max_bytes: int = 16384
    guard_read_turn_max_bytes: int = 16384
    guard_read_dedup: bool = True
    guard_read_dedup_ttl_seconds: int = 180
    guard_writes: bool = True
    guard_write_max_lines: int = 100
    guard_urls: bool = True
    guard_destructive: bool = True
    prefer_codebase_memory: bool = True
    guard_tool_loops: bool = True
    guard_repeat_failures: int = 2
    thrash_guard_enabled: bool = True
    thrash_guard_threshold: int = 3
    guard_discovery_burst: int = 3
    guard_max_no_diff_turns: int = 4
    guard_session_ttl_seconds: int = 300
    llm_enabled: bool = False
    llm_min_bytes: int = 8192
    llm_timeout_seconds: float = 3.0
    llm_model: str = "gemini-2.5-flash"
    safe_max_bytes: int = 32768
    anti_stall_hook: bool = True
    anti_stall_max_retries: int = 1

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

    @property
    def context_db_path(self) -> Path:
        return self.data_dir / "context.db"

    @property
    def thrash_guard_db_path(self) -> Path:
        return self.data_dir / "thrash_guard.db"

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            data_dir=default_data_dir(),
            max_bytes=max(256, _env_int("FROSTBYTE_MAX_BYTES", 8192)),
            cache_ttl_seconds=max(0, _env_int("FROSTBYTE_CACHE_TTL", 300)),
            bypass=_env_bool("FROSTBYTE_BYPASS", False),
            guard_reads=_env_bool("FROSTBYTE_GUARD_READS", True),
            guard_auto_slice_read=_env_bool("FROSTBYTE_GUARD_AUTO_SLICE_READ", True),
            guard_read_max_lines=max(20, _env_int("FROSTBYTE_GUARD_READ_MAX_LINES", 240)),
            guard_read_max_bytes=max(512, _env_int("FROSTBYTE_GUARD_READ_MAX_BYTES", 16384)),
            guard_read_turn_max_bytes=max(0, _env_int("FROSTBYTE_GUARD_READ_TURN_MAX_BYTES", 16384)),
            guard_read_dedup=_env_bool("FROSTBYTE_GUARD_READ_DEDUP", True),
            guard_read_dedup_ttl_seconds=max(0, _env_int("FROSTBYTE_GUARD_READ_DEDUP_TTL", 180)),
            guard_writes=_env_bool("FROSTBYTE_GUARD_WRITES", True),
            guard_write_max_lines=max(20, _env_int("FROSTBYTE_GUARD_WRITE_MAX_LINES", 100)),
            guard_urls=_env_bool("FROSTBYTE_GUARD_URLS", True),
            guard_destructive=_env_bool("FROSTBYTE_GUARD_DESTRUCTIVE", True),
            prefer_codebase_memory=_env_bool("FROSTBYTE_PREFER_CODEBASE_MEMORY", True),
            guard_tool_loops=_env_bool("FROSTBYTE_GUARD_TOOL_LOOPS", True),
            thrash_guard_enabled=_env_bool("FROSTBYTE_THRASH_GUARD", True),
            thrash_guard_threshold=max(2, _env_int("FROSTBYTE_THRASH_GUARD_THRESHOLD", 3)),
            guard_repeat_failures=max(2, _env_int("FROSTBYTE_GUARD_REPEAT_FAILURES", 2)),
            guard_discovery_burst=max(2, _env_int("FROSTBYTE_GUARD_DISCOVERY_BURST", 3)),
            guard_max_no_diff_turns=max(0, _env_int("FROSTBYTE_GUARD_MAX_NO_DIFF_TURNS", 4)),
            guard_session_ttl_seconds=max(0, _env_int("FROSTBYTE_GUARD_SESSION_TTL", 300)),
            llm_enabled=_env_bool("FROSTBYTE_LLM", False),
            llm_min_bytes=max(1024, _env_int("FROSTBYTE_LLM_MIN_BYTES", 8192)),
            llm_timeout_seconds=max(0.5, _env_float("FROSTBYTE_LLM_TIMEOUT", 3.0)),
            llm_model=os.environ.get("FROSTBYTE_LLM_MODEL", "gemini-2.5-flash"),
            safe_max_bytes=max(4096, _env_int("FROSTBYTE_SAFE_MAX_BYTES", 32768)),
            anti_stall_hook=_env_bool("FROSTBYTE_ANTI_STALL_HOOK", True),
            anti_stall_max_retries=max(0, min(3, _env_int("FROSTBYTE_ANTI_STALL_MAX_RETRIES", 1))),
        )
