"""Backward-compatible facade re-exporting UsageCollector, GenShaper, and QuotaTracker."""

from __future__ import annotations

from .generation_shaper import *  # noqa: F401, F403
from .generation_shaper import (
    SHAPING_CONFIG_FILENAME,
    _BENIGN_ZERO_ERR_RE,
    _CONTENT_READ_TOOL_NAMES,
    _ERROR_TEXT_RE,
    _THINKING_LEVEL_RANK,
    _merge_shaping_overrides,
    _normalize_disabled_components,
    classify_turn_kind,
    default_shaping_config,
    guard_native_checkpoint_request,
    inspect_generation_config,
    is_native_checkpoint_request,
    load_shaping_config,
    resolve_generate_model_id,
    rewrite_fetch_config_flags,
    rewrite_native_checkpoint_config,
    save_shaping_config,
    shape_generation_config,
    shape_helper_generation_config,
)
from .quota_tracker import *  # noqa: F401, F403
from .quota_tracker import (
    QUOTA_STATE_FILENAME,
    default_quota_state,
    extract_antigravity_quota,
    load_quota_state,
    merge_quota_state,
    save_quota_state,
)
from .usage_collector import *  # noqa: F401, F403
from .usage_collector import (
    SSEUsageCollector,
    extract_usage_from_payload,
    hash_context_config,
    hash_context_parts,
    is_ide_helper_turn,
)
