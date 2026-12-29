"""Pure-Python MITM request/response pipeline (mitmproxy-free core)."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from frostbyte.context_store import (
    ContextStore,
    externalize_large_function_responses,
    prune_expired_tool_outputs,
    prune_restart_context,
)
from frostbyte.hook import record_compaction_epoch
from frostbyte.mitm_summarizer import (
    DEFAULT_CALL_ARG_BUDGET,
    DEFAULT_CALL_ARG_TIER,
    DEFAULT_COMPACT_KEEP_RECENT_TURNS,
    DEFAULT_COMPACT_MIN_CHARS,
    DEFAULT_COMPACT_MIN_MESSAGES,
    DEFAULT_COMPACT_SUMMARY_BUDGET,
    DEFAULT_EXTEND_FORCE_CHARS,
    DEFAULT_EXTEND_MIN,
    DEFAULT_EXTEND_MIN_CHARS,
    DEFAULT_HELPER_MAX_BYTES,
    DEFAULT_MIN_CHARS,
    DEFAULT_MIN_MESSAGES,
    DEFAULT_MIN_REWRITE_SAVINGS_CHARS,
    DEFAULT_REWRITE_BUST_RATIO,
    DEFAULT_MODEL_CONDENSE_BUDGET,
    DEFAULT_MODEL_CONDENSE_MIN_CHARS,
    DEFAULT_RESPONSE_BUDGET,
    DEFAULT_TAIL_EAGER_MIN_CHARS,
    DEFAULT_TAIL_KEEP,
    FrozenPrefixStore,
    ModelSummaryStore,
    PrefixRewriter,
    build_llm_compaction_pair,
    build_llm_compaction_prompt,
    build_model_reply_condense_prompt,
    checkpoint_max_bytes_for_model,
    compact_checkpoint_contents,
    condense_helper_contents,
    condense_model_reply_deterministic,
    find_condensable_model_parts,
    measure_contents_breakdown,
    wrap_condensed_model_reply,
)
from frostbyte.mitm_telemetry import (
    SHAPING_CONFIG_FILENAME,
    SSEUsageCollector,
    classify_turn_kind,
    default_shaping_config,
    extract_antigravity_quota,
    guard_native_checkpoint_request,
    hash_context_config,
    hash_context_parts,
    inspect_generation_config,
    is_ide_helper_turn,
    load_quota_state,
    load_shaping_config,
    merge_quota_state,
    rewrite_fetch_config_flags,
    rewrite_native_checkpoint_config,
    save_quota_state,
    shape_generation_config,
    shape_helper_generation_config,
)
from frostbyte.generation_shaper import shape_codex_generation_config, slim_checkpoint_contents
from frostbyte.server_inspector import ServerIntelStore
from frostbyte.session_truth import SessionTruthTracker
from frostbyte.codex_adapter import (
    CODEX_PATH_HINTS,
    CODEX_TARGET_HOSTS,
    detect_codex_protocol,
    parse_codex_request,
    serialize_codex_request,
)
from frostbyte.codex_chain_compactor import CodexChainManager
from frostbyte.codex_strip import STRICT_BLOCK, strip_codex_payload
from frostbyte.quota_tracker import (
    extract_codex_quota,
    load_codex_quota_state,
    save_codex_quota_auth,
    save_codex_quota_state,
    save_quota_auth,
)
from frostbyte.prompt_inspector import (
    CODEX_PROMPT_CATALOG_FILENAME,
    PINNED_SYSTEM_FILENAME,
    PROMPT_CATALOG_FILENAME,
    TOOL_DESC_CACHE_FILENAME,
    PinnedSystemStore,
    PromptCatalogStore,
    ToolDescCache,
    compute_context_diff,
    extract_request_workspace_cwd,
    extract_session_pin_key,
    extract_workspace_snapshot_name,
    inspect_prompt_components,
    is_safe_tool_desc_summary,
    relocate_dynamic_system_blocks,
    strip_prompt_components,
)

TARGET_HOSTS = {
    "generativelanguage.googleapis.com",
    "aiplatform.googleapis.com",
    "cloudcode-pa.googleapis.com",
    "daily-cloudcode-pa.googleapis.com",
    "aicode.googleapis.com",
    *CODEX_TARGET_HOSTS,
}
# RPC paths that carry conversation history (Antigravity/CloudCode uses
# v1internal:generateContent / :streamGenerateContent on cloudcode-pa hosts;
# OpenAI/Codex uses /responses or /chat/completions).
CONTENT_PATH_HINTS = ("generatecontent", "sendmessage", *CODEX_PATH_HINTS)
# CloudCode / AICode config endpoints that may carry native checkpointer limits.
CONFIG_PATH_HINTS = ("fetchavailablemodels", "listexperiments", "loadcodeassist", "fetchconfig")
# CloudCode endpoints that expose Antigravity quota, model limits, or tier credits.
QUOTA_PATH_HINTS = ("retrieveuserquotasummary", "fetchavailablemodels", "loadcodeassist")
# OpenAI / ChatGPT Codex quota & account endpoints.
CODEX_QUOTA_PATH_HINTS = ("wham/usage", "wham/accounts/check", "wham/rate-limit")
CODEX_PINNED_SYSTEM_FILENAME = "codex_pinned_system.json"


from frostbyte.state_store import (
    append_jsonl as _state_append_jsonl,
    atomic_write_json as _state_atomic_write_json,
    read_json_dict as _state_read_json_dict,
    resolve_mitm_dir as _data_dir,
)




# Empirical cache-survival TTL table (seconds) derived from clean
# same-session same-model pairs in usage.jsonl (2026-12-21..2026-12-23):
#   - gemini-4-helium: <=88s survived 11/11 (100.0%), >=105s 0/9 (0.0%, all upstream_eviction
#     with conn_changed=True, e.g. 2026-12-23T01:54:04Z idle=141.8s pt=146504 -> ct=0).
#   - gemini-4-hydrogen (n=11,081): 180-300s 81%, 300-600s 62%, 600-1800s 87%, >1800s 13%.
#   - gemini-4-neon (n=3,232, 2026-12-22..2026-12-28): 0-60s 99.5%, 60-180s 91.2%,
#     180-300s 80.0%, 300-600s 55.0%, 600-1800s 43.5%, >1800s 0.0% (0/7).
#   - unknown models: conservative 1800s default so we never prune a live server cache.
# Can be refreshed via <mitm_dir>/model_cache_ttl.json without code changes.
DEFAULT_MODEL_CACHE_TTL_SEC: dict[str, float] = {
    "helium": 105.0,
    "hydrogen": 1800.0,
    "neon": 1800.0,
}
DEFAULT_UNKNOWN_MODEL_CACHE_TTL_SEC = 1800.0


def _header_get(headers: Mapping[str, str], name: str, default: str = "") -> str:
    """Case-insensitive header lookup for plain dicts and mitmproxy Headers."""
    direct = headers.get(name)
    if direct is not None:
        return str(direct)
    target = name.lower()
    for k, v in headers.items():
        if str(k).lower() == target:
            return str(v)
    return default


@dataclass
class RequestOutcome:
    rewritten_text: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    short_circuit_response: dict[str, Any] | None = None


@dataclass
class ResponseOutcome:
    rewritten_text: str | None = None
    usage_entry: dict[str, Any] | None = None


_DEBUG_LOG_MAX_BYTES = 5 * 1024 * 1024
_SEEN_PATHS_LOG_MAX_BYTES = 1 * 1024 * 1024


_FB_SID_RE = re.compile(r"\bfb_sid=([A-Za-z0-9_.-]+)")
_REVIEWER_READY_RE = re.compile(
    r"\[FrostByte Reviewer ANSWER READY\b[^\]]*\bmodel=([^\s|\]]+)[^\]]*\](?:.*?<<<REVIEWER_ANSWER>>>\n(.*?)\n<<<END_REVIEWER_ANSWER>>>)",
    re.DOTALL,
)


def _extract_fb_session_id(contents: list[Any]) -> str:
    """Return latest FrostByte hook session_key (`fb_sid=...`) embedded in conversation contents."""
    for msg in reversed(contents):
        if not isinstance(msg, dict):
            continue
        parts = msg.get("parts")
        if not isinstance(parts, list):
            continue
        for p in reversed(parts):
            if not isinstance(p, dict):
                continue
            txt = p.get("text")
            if isinstance(txt, str) and "fb_sid=" in txt and "[FrostByte" in txt:
                m = _FB_SID_RE.search(txt)
                if m:
                    return m.group(1)
    return ""


def _extract_trailing_user_text(contents: list[Any]) -> str | None:
    """Return joined text of trailing contiguous user messages, or None if a tool loop is active."""
    chunks: list[str] = []
    for msg in reversed(contents):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip().lower()
        if role != "user":
            break
        parts = msg.get("parts")
        if not isinstance(parts, list):
            continue
        for p in parts:
            if isinstance(p, dict) and "functionResponse" in p:
                return None
            if isinstance(p, dict) and isinstance(p.get("text"), str):
                chunks.append(p["text"])
    if not chunks:
        return None
    chunks.reverse()
    return "\n".join(chunks)


def _build_cloudcode_short_circuit_response(
    text: str,
    *,
    path: str,
    pretty_url: str = "",
    task_id: str = "",
) -> dict[str, Any]:
    """Synthesize a CloudCode GenerateContent/StreamGenerateContent response from a Reviewer answer."""
    payload = {
        "response": {
            "responseId": f"fb_rev_{task_id or uuid.uuid4().hex[:10]}",
            "modelVersion": "frostbyte-reviewer",
            "candidates": [
                {
                    "finishReason": "STOP",
                    "index": 0,
                    "content": {
                        "role": "model",
                        "parts": [{"text": text}],
                    },
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 0,
                "cachedContentTokenCount": 0,
                "candidatesTokenCount": 0,
                "thoughtsTokenCount": 0,
                "totalTokenCount": 0,
            },
        }
    }
    target_lower = f"{path} {pretty_url}".lower()
    is_sse = "streamgeneratecontent" in target_lower or "alt=sse" in target_lower
    if is_sse:
        body_bytes = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
        headers = {"Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-cache"}
    else:
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"}
    return {"status": 200, "headers": headers, "body": body_bytes}


def _rotate_log_if_oversized(path: Path, max_bytes: int) -> None:
    try:
        if path.is_file() and path.stat().st_size >= max_bytes:
            os.replace(path, path.with_name(path.name + ".1"))
    except OSError:
        pass


class MitmPipeline:
    def __init__(self, mitm_dir: Path | None = None) -> None:
        d = mitm_dir if mitm_dir is not None else _data_dir()
        self._mitm_dir = d
        self._debug_write_count = 0
        self._seen_paths_cache: OrderedDict[tuple[str, str, str], None] = OrderedDict()
        self._seen_paths_write_count = 0
        self._last_session_response_ts: dict[tuple[str, ...], float] = {}
        self._restart_compact_checked: set[tuple[str, ...]] = set()
        # Prune epochs: once expiry/restart deep-prune rewrites early messages,
        # the same prune (mode, cutoff, pinned preserved_last_test_idx) must be
        # re-applied to every later request in the session — AND persisted to disk
        # so a process restart does not lose the epoch and trigger a second msg[4]
        # cache drop.
        # Pin message indices that externalize_large_function_responses sent raw
        # due to preserve_latest=True so they are never retroactively externalized
        # inside a warm prefix when later messages arrive (persisted in prune_epochs.json).
        self._externalize_preserved_raw_indices: dict[tuple[str, ...], set[int]] = {}
        self._externalize_preserved_raw_parts: dict[tuple[str, ...], dict[int, set[int]]] = {}
        self._prune_epochs_path = d / "prune_epochs.json"
        self._prune_epochs: dict[tuple[str, ...], dict[str, Any]] = self._load_prune_epochs()
        # Native /compact Epoch Memory pins: byte-stable per (scope, sha256(msg0_text))
        # so post-compact prefix stays cacheable across turns and restarts.
        self._native_cp_pins_path = d / "native_cp_pins.json"
        self._native_cp_pins_mtime: float = -1.0
        self._native_cp_pins: dict[str, str] = self._load_native_cp_pins()
        self._last_native_cp_mem_key: tuple[str, float, str] | None = None
        # Post-compact Continuity Bundle snapshots (recent clean turns + working diffs + journal)
        self._continuity_snapshots_path = d / "continuity_snapshots.json"
        self._continuity_snapshots_mtime: float = -1.0
        self._continuity_snapshots: dict[str, dict[str, Any]] = self._load_continuity_snapshots()
        self._last_continuity_key: tuple[str, float, str] | None = None
        self._last_main_contents: OrderedDict[str, tuple[list[Any], str, float]] = OrderedDict()
        # Optional per-model empirical TTL override table (model_cache_ttl.json).
        self._model_ttl_path = d / "model_cache_ttl.json"
        self._model_ttl_overrides: dict[str, float] = self._load_model_cache_ttls()
        # Sessions where upstream confirmed cache eviction on a wire-identical request;
        # triggers a break-even-gated reactive compaction on the next turn.
        self._server_evicted_sessions: set[tuple[str, ...]] = set()
        self._session_activity_path = d / "session_activity.json"
        self._last_session_response_wall: dict[tuple[str, ...], float] = self._load_session_activity()
        self._codex_resp_map_path = d / "codex_resp_sessions.json"
        self._codex_resp_to_session: OrderedDict[str, str] = self._load_codex_resp_map()
        self._codex_prewarm_response_ids: OrderedDict[str, float] = OrderedDict()
        self.model_summary_store = ModelSummaryStore(d / "model_summaries.json", max_entries=2048)
        self.session_truth = SessionTruthTracker(d / "session_truth.json", max_sessions=64)
        self.server_intel = ServerIntelStore(d / "server_intel.json")
        self.rewriter = PrefixRewriter(
            FrozenPrefixStore(d / "frozen_prefixes.json"),
            compact_store=FrozenPrefixStore(d / "compact_epochs.json", max_entries=32),
            model_summary_store=self.model_summary_store,
            tail_store_path=d / "tail_frozen.json",
            tail_keep=int(os.environ.get("FROSTBYTE_MITM_TAIL_KEEP", DEFAULT_TAIL_KEEP)),
            min_messages=int(os.environ.get("FROSTBYTE_MITM_MIN_MESSAGES", DEFAULT_MIN_MESSAGES)),
            min_chars=int(os.environ.get("FROSTBYTE_MITM_MIN_CHARS", DEFAULT_MIN_CHARS)),
            extend_min=int(os.environ.get("FROSTBYTE_MITM_EXTEND_MIN", DEFAULT_EXTEND_MIN)),
            extend_min_chars=int(os.environ.get("FROSTBYTE_MITM_EXTEND_MIN_CHARS", DEFAULT_EXTEND_MIN_CHARS)),
            extend_force_chars=int(os.environ.get("FROSTBYTE_MITM_EXTEND_FORCE_CHARS", DEFAULT_EXTEND_FORCE_CHARS)),
            response_budget=int(os.environ.get("FROSTBYTE_MITM_RESPONSE_BUDGET", DEFAULT_RESPONSE_BUDGET)),
            call_arg_budget=int(os.environ.get("FROSTBYTE_MITM_CALL_ARG_BUDGET", DEFAULT_CALL_ARG_BUDGET)),
            call_arg_tier=os.environ.get("FROSTBYTE_MITM_CALL_ARG_TIER", DEFAULT_CALL_ARG_TIER),
            tail_eager_min_chars=int(
                os.environ.get("FROSTBYTE_MITM_TAIL_EAGER_MIN_CHARS", DEFAULT_TAIL_EAGER_MIN_CHARS)
            ),
            presend_condense_min_chars=int(
                os.environ.get("FROSTBYTE_MITM_PRESEND_CONDENSE_MIN_CHARS", "12288")
            ),
            tail_read_dedup=os.environ.get("FROSTBYTE_MITM_TAIL_READ_DEDUP", "1").strip().lower()
            in {"1", "true", "yes", "on"},
            min_rewrite_savings_chars=int(
                os.environ.get("FROSTBYTE_MITM_MIN_REWRITE_SAVINGS_CHARS", DEFAULT_MIN_REWRITE_SAVINGS_CHARS)
            ),
            rewrite_bust_ratio=float(
                os.environ.get("FROSTBYTE_MITM_REWRITE_BUST_RATIO", DEFAULT_REWRITE_BUST_RATIO)
            ),
        )
        self.ledger_path = d / "ledger.jsonl"
        self.usage_path = d / "usage.jsonl"
        self._shaping_defaults = default_shaping_config()
        self._shaping_cfg_path = d / SHAPING_CONFIG_FILENAME
        self._shaping_cfg_mtime: tuple[int, int, int] | float = -1.0
        self.prompt_catalog = PromptCatalogStore(d / PROMPT_CATALOG_FILENAME)
        self.codex_prompt_catalog = PromptCatalogStore(d / CODEX_PROMPT_CATALOG_FILENAME)
        self.pinned_system_store = PinnedSystemStore(d / PINNED_SYSTEM_FILENAME, max_entries=64)
        self.codex_pinned_system_store = PinnedSystemStore(d / CODEX_PINNED_SYSTEM_FILENAME, max_entries=64)
        self.tool_desc_cache = ToolDescCache(d / TOOL_DESC_CACHE_FILENAME, max_entries=2048)
        self._tool_desc_lock = threading.Lock()
        self._tool_desc_inflight: set[str] = set()
        self._session_tool_desc_snapshots: dict[str, dict[str, str]] = {}
        self._strip_pins_path = d / "strip_pins.json"
        self._session_strip_snapshots: dict[str, dict[str, Any]] = self._load_strip_snapshots()
        self._cache_tracks_path = d / "session_cache_tracks.json"
        self._session_cache_snap: dict[str, dict[str, Any]] = {}
        self._session_cache_tracks: dict[str, OrderedDict[str, dict[str, Any]]] = self._load_session_cache_tracks()
        self._session_ctx_snap: OrderedDict[tuple[str, ...], dict[str, Any]] = OrderedDict()
        self._session_codex_ctx_snap: OrderedDict[tuple[str, ...], dict[str, Any]] = OrderedDict()
        self._pin_to_fb_sid_path = d / "pin_to_fb_sid.json"
        self._pin_to_fb_sid: OrderedDict[str, str] = self._load_pin_to_fb_sid()
        self._refresh_shaping_config(force=True)
        self._shaping_disabled_reason = ""
        self._compact_disabled_reason = ""
        self._codex_chain_reset_disabled_reason = ""
        self._helper_disabled_reason = ""
        self._helper_shaping_disabled_reason = ""
        self._strip_disabled_reason = ""
        self._shaping_succeeded_count = 0
        self._helper_shaping_succeeded_count = 0
        self._strip_succeeded_count = 0
        self.helper_max_bytes = int(os.environ.get("FROSTBYTE_MITM_HELPER_MAX_BYTES", DEFAULT_HELPER_MAX_BYTES))
        self.helper_thinking_shape = (
            os.environ.get("FROSTBYTE_MITM_HELPER_THINKING", "1").strip().lower() in {"1", "true", "yes", "on"}
        )
        self.mitm_short_circuit = (
            os.environ.get("FROSTBYTE_MITM_SHORT_CIRCUIT", "1").strip().lower() in {"1", "true", "yes", "on"}
        )
        self._llm_compact_lock = threading.Lock()
        self._llm_compact_done: set[str] = set()
        self._precompact_lock = threading.Lock()
        self._precompact_cache: OrderedDict[str, tuple[list[Any], dict[str, Any]]] = OrderedDict()
        self._precompact_session_best: OrderedDict[str, tuple[int, str, str]] = OrderedDict()
        self._precompact_inflight: set[str] = set()
        self._precompact_last_trigger: dict[str, tuple[int, int]] = {}
        self._allow_speculative_without_auth: bool = False
        self.llm_compact_timeout = max(1.0, float(os.environ.get("FROSTBYTE_MITM_LLM_COMPACT_TIMEOUT", "12.0")))
        self._model_condense_lock = threading.Lock()
        self._model_condense_done: set[str] = set()
        self.llm_model_condense_timeout = max(
            1.0, float(os.environ.get("FROSTBYTE_MITM_MODEL_CONDENSE_TIMEOUT", "12.0"))
        )
        self._quota_auth_cache_key: tuple[str, str, str, str] | None = None
        self._codex_quota_auth_cache_key: tuple[str, str, str, str, str] | None = None
        self.stats = {
            "requests": 0,
            "rewritten": 0,
            "frozen_hits": 0,
            "raw_chars": 0,
            "out_chars": 0,
            "frozen_chars_saved": 0,
            "tail_rewrites": 0,
            "tail_chars_saved": 0,
            "compactions": 0,
            "compact_chars_saved": 0,
            "native_checkpoint_rewrites": 0,
            "fetch_config_rewrites": 0,
            "prompt_strips": 0,
            "prompt_strip_chars_saved": 0,
            "codex_chain_resets": 0,
            "errors": 0,
            "frostshield_checkpoint_slims": 0,
            "frostshield_checkpoint_saved_chars": 0,
            "frostshield_gt_injections": 0,
            "frostshield_vault_archived": 0,
            "frostshield_vault_saved_chars": 0,
            "expiry_compactions": 0,
            "expiry_chars_saved": 0,
            "expiry_stubs_created": 0,
            "restart_deep_prunes": 0,
            "restart_chars_saved": 0,
            "restart_tool_stubs": 0,
            "restart_model_summaries": 0,
        }
        self.codex_chain_manager = CodexChainManager(
            d,
            enabled=self.codex_chain_reset_enabled,
            token_threshold=self.codex_chain_reset_token_threshold,
            min_delta_turns=self.codex_chain_reset_min_delta_turns,
            idle_sec=float(self.codex_chain_reset_idle_sec),
            keep_recent_turns=self.codex_chain_reset_keep_recent_turns,
            summary_model=self.codex_chain_reset_summary_model,
            llm_enabled=self.codex_chain_reset_llm_enabled,
            summary_budget=self.codex_chain_reset_summary_budget,
            on_debug=lambda msg: self._debug_req("CHAIN", "codex", "/responses", msg),
            on_llm_usage=self._record_codex_chain_helper_usage,
        )

    def _load_strip_snapshots(self) -> dict[str, dict[str, Any]]:
        try:
            raw = json.loads(self._strip_pins_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        if not isinstance(raw, dict):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for k, v in list(raw.items())[-64:]:
            if not isinstance(k, str) or not isinstance(v, dict):
                continue
            disabled = v.get("disabled_prompt_components")
            if not isinstance(disabled, list):
                continue
            entry: dict[str, Any] = {
                "disabled_prompt_components": [str(x) for x in disabled if isinstance(x, str)],
                "minify_tool_schemas": bool(v.get("minify_tool_schemas", False)),
                "compact_manifests": bool(v.get("compact_manifests", False)),
                "tool_desc_max_chars": int(v.get("tool_desc_max_chars", 120)),
                "relocate_dynamic_sys_tags": bool(v.get("relocate_dynamic_sys_tags", True)),
            }
            if "externalize_large_responses" in v:
                entry["externalize_large_responses"] = bool(v["externalize_large_responses"])
            if "externalize_min_bytes" in v:
                entry["externalize_min_bytes"] = max(4096, int(v["externalize_min_bytes"]))
            if "externalize_preserve_latest" in v:
                entry["externalize_preserve_latest"] = bool(v["externalize_preserve_latest"])
            out[k] = entry
        return out

    def _save_strip_snapshots(self) -> None:
        try:
            if len(self._session_strip_snapshots) > 64:
                keys = list(self._session_strip_snapshots.keys())[-64:]
                self._session_strip_snapshots = {k: self._session_strip_snapshots[k] for k in keys}
            self._strip_pins_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._strip_pins_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._session_strip_snapshots, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._strip_pins_path)
        except Exception:
            pass

    def _load_native_cp_pins(self) -> dict[str, str]:
        try:
            mtime = float(self._native_cp_pins_path.stat().st_mtime)
            raw = json.loads(self._native_cp_pins_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        if not isinstance(raw, dict):
            return {}
        from frostbyte.post_compact_continuity import is_valid_pin_key

        self._native_cp_pins_mtime = mtime
        return {
            str(k): str(v)
            for k, v in list(raw.items())[-64:]
            if is_valid_pin_key(k) and isinstance(v, str) and v.strip()
        }

    def _reload_native_cp_pins(self) -> dict[str, str]:
        from frostbyte.post_compact_continuity import _stat_sig

        sig = _stat_sig(self._native_cp_pins_path)
        if sig is None:
            return self._native_cp_pins
        if sig == getattr(self, "_native_cp_pins_sig", None):
            return self._native_cp_pins
        disk = self._load_native_cp_pins()
        if disk:
            self._native_cp_pins = {**self._native_cp_pins, **disk}
            self._native_cp_pins_sig = sig
        return self._native_cp_pins

    def _save_native_cp_pins(self, updates: dict[str, str] | None = None) -> None:
        try:
            from frostbyte.post_compact_continuity import (
                _is_valid_pin_entry,
                _stat_sig,
                merge_save_json_dict,
            )

            src = updates if updates is not None else self._native_cp_pins
            merged, mtime = merge_save_json_dict(
                self._native_cp_pins_path,
                src,
                is_valid_entry=_is_valid_pin_entry,
                max_items=64,
            )
            self._native_cp_pins = merged
            self._native_cp_pins_mtime = mtime
            self._native_cp_pins_sig = _stat_sig(self._native_cp_pins_path)
        except Exception:
            pass

    def _load_continuity_snapshots(self) -> dict[str, dict[str, Any]]:
        try:
            mtime = float(self._continuity_snapshots_path.stat().st_mtime)
            raw = json.loads(self._continuity_snapshots_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        if not isinstance(raw, dict):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for k, v in list(raw.items())[-16:]:
            if isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("bundle"), str) and v["bundle"].strip():
                out[k] = v
        self._continuity_snapshots_mtime = mtime
        return out

    def _reload_continuity_snapshots(self) -> dict[str, dict[str, Any]]:
        from frostbyte.post_compact_continuity import _stat_sig

        sig = _stat_sig(self._continuity_snapshots_path)
        if sig is None:
            return self._continuity_snapshots
        if sig == getattr(self, "_continuity_snapshots_sig", None):
            return self._continuity_snapshots
        disk = self._load_continuity_snapshots()
        if disk:
            self._continuity_snapshots = {**self._continuity_snapshots, **disk}
            self._continuity_snapshots_sig = sig
        return self._continuity_snapshots

    def _save_continuity_snapshots(self, updates: dict[str, dict[str, Any]] | None = None) -> None:
        try:
            from frostbyte.post_compact_continuity import (
                _is_valid_snap_entry,
                _stat_sig,
                merge_save_json_dict,
            )

            src = updates if updates is not None else self._continuity_snapshots
            merged, mtime = merge_save_json_dict(
                self._continuity_snapshots_path,
                src,
                is_valid_entry=_is_valid_snap_entry,
                max_items=16,
            )
            self._continuity_snapshots = merged
            self._continuity_snapshots_mtime = mtime
            self._continuity_snapshots_sig = _stat_sig(self._continuity_snapshots_path)
        except Exception:
            pass

    def _record_last_main_contents(
        self,
        contents: list[Any],
        *,
        fb_sid: str,
        truth_key: str,
        request_cwd: str = "",
    ) -> None:
        """Keep a lightweight in-memory pointer to recent main-turn contents for live compact fallback."""
        if not contents or len(contents) < 2:
            return
        if len(contents) == 1 and self._is_native_compaction_summary_msg(contents[0]):
            return
        now = time.time()
        cwd_norm = str(request_cwd or "").strip().lower().replace("\\", "/").rstrip("/")
        keys: list[str] = []
        if fb_sid:
            keys.append(f"native_cp:{fb_sid}")
        if truth_key:
            tk = f"native_cp:{truth_key}"
            if tk not in keys:
                keys.append(tk)
        if cwd_norm:
            ws_k = f"native_cp:ws:{hashlib.sha256(cwd_norm.encode('utf-8', errors='replace')).hexdigest()[:12]}"
            if ws_k not in keys:
                keys.append(ws_k)
        for k in keys:
            self._last_main_contents[k] = (contents, request_cwd or "", now)
            self._last_main_contents.move_to_end(k)
        while len(self._last_main_contents) > 16:
            self._last_main_contents.popitem(last=False)

    def _capture_native_checkpoint_continuity(
        self,
        contents: list[Any],
        *,
        fb_sid: str,
        truth_key: str,
        request_cwd: str = "",
        ground_truth_block: str = "",
        method: str,
        host: str,
        path: str,
    ) -> None:
        """Capture deterministic Post-Compact Continuity Bundle before native checkpoint slimming."""
        if not self.post_compact_continuity_enabled or self.post_compact_bundle_max_chars < 4000 or not contents:
            return
        try:
            from frostbyte.post_compact_continuity import capture_continuity_snapshot

            source_slice = contents[:-1] if len(contents) > 1 else contents
            journal_text = ""
            try:
                store = self._get_context_store()
                journal_text = store.build_resume_state(fb_sid or "", max_bytes=2800)
            except Exception:
                journal_text = ""
            snap = capture_continuity_snapshot(
                source_slice,
                workspace_cwd=request_cwd,
                ground_truth_text=ground_truth_block,
                resume_journal_text=journal_text,
                max_turns=self.post_compact_tail_turns,
                max_chars=self.post_compact_bundle_max_chars,
            )
            if not snap.get("bundle"):
                return
            snap["ts"] = time.time()
            src_sid = str(fb_sid or "").strip()
            if src_sid:
                snap["source_sid"] = src_sid
            cwd_norm = str(snap.get("workspace_cwd") or "")
            keys: list[str] = []
            if fb_sid:
                keys.append(f"native_cp:{fb_sid}")
            if truth_key:
                tk = f"native_cp:{truth_key}"
                if tk not in keys:
                    keys.append(tk)
            if cwd_norm:
                ws_k = f"native_cp:ws:{hashlib.sha256(cwd_norm.encode('utf-8', errors='replace')).hexdigest()[:12]}"
                if ws_k not in keys:
                    keys.append(ws_k)
            if not keys:
                return
            updates = {k: snap for k in keys}
            self._last_continuity_key = (keys[0], float(snap["ts"]), cwd_norm)
            self._save_continuity_snapshots(updates)
            self._debug_req(
                method,
                host,
                path,
                f"NATIVE-CHECKPOINT-CONTINUITY saved key={keys[0]} chars={snap['chars']} "
                f"tail={snap['tail_chars']} ws={snap['working_set_chars']} gt={snap['ground_truth_chars']} "
                f"journal={snap['journal_chars']}",
            )
        except Exception:
            pass

    def _resolve_continuity_bundle(
        self,
        *,
        fb_sid: str,
        truth_key: str,
        request_cwd: str = "",
    ) -> tuple[str, str]:
        """Resolve the matching Post-Compact Continuity Bundle (checkpoint snapshot or live fallback)."""
        if not self.post_compact_continuity_enabled or self.post_compact_bundle_max_chars < 4000:
            return "", ""
        try:
            self._reload_continuity_snapshots()
            cur_cwd = str(request_cwd or "").strip().lower().replace("\\", "/").rstrip("/")
            req_sid = str(fb_sid or "").strip()
            exact_keys: list[str] = []
            if fb_sid:
                exact_keys.append(f"native_cp:{fb_sid}")
            if truth_key:
                tk = f"native_cp:{truth_key}"
                if tk not in exact_keys:
                    exact_keys.append(tk)
            exact_set = set(exact_keys)
            candidates: list[str] = list(exact_keys)
            if cur_cwd:
                ws_k = f"native_cp:ws:{hashlib.sha256(cur_cwd.encode('utf-8', errors='replace')).hexdigest()[:12]}"
                if ws_k not in candidates:
                    candidates.append(ws_k)
            fallback_key = ""
            sid_exact_fallback = False
            if self._last_continuity_key is not None:
                lk, lts, lcwd = self._last_continuity_key
                sid_exact_fallback = bool(fb_sid) and (lk == f"native_cp:{fb_sid}")
                if lcwd and cur_cwd:
                    cwd_ok = lcwd == cur_cwd
                elif lcwd or cur_cwd:
                    cwd_ok = sid_exact_fallback
                else:
                    cwd_ok = True
                sid_ok = (not fb_sid) or sid_exact_fallback
                if cwd_ok and sid_ok and (time.time() - lts) <= 600.0 and lk not in candidates:
                    candidates.append(lk)
                    fallback_key = lk

            best_bundle = ""
            best_cand = ""
            best_ts = -1.0
            for cand in candidates:
                snap = self._continuity_snapshots.get(cand)
                if not isinstance(snap, dict):
                    continue
                bundle = str(snap.get("bundle") or "").strip()
                if not bundle:
                    continue
                snap_cwd = str(snap.get("workspace_cwd") or "").strip().lower().replace("\\", "/").rstrip("/")
                if not cur_cwd or snap_cwd != cur_cwd:
                    continue
                if cand not in exact_set:
                    snap_sid = str(snap.get("source_sid") or "").strip()
                    if req_sid and snap_sid and snap_sid != req_sid:
                        continue
                if cand == fallback_key and (snap_cwd or cur_cwd) and snap_cwd != cur_cwd and not sid_exact_fallback:
                    continue
                cand_ts = float(snap.get("ts") or 0.0)
                if not best_cand or (cand_ts > best_ts + 5.0):
                    best_bundle = bundle
                    best_cand = cand
                    best_ts = cand_ts
            if best_cand:
                if fallback_key and best_cand == fallback_key:
                    self._last_continuity_key = None
                return best_bundle, best_cand

            # Live fallback: build bundle on-the-fly from last pre-compact main-turn contents
            if req_sid:
                candidates = exact_keys
            for cand in candidates:
                entry = self._last_main_contents.get(cand)
                if entry is None:
                    continue
                prev_contents, prev_cwd, prev_ts = entry
                if (time.time() - prev_ts) > 1800.0:
                    continue
                prev_cwd_norm = str(prev_cwd or "").strip().lower().replace("\\", "/").rstrip("/")
                if not cur_cwd or prev_cwd_norm != cur_cwd:
                    continue
                from frostbyte.post_compact_continuity import capture_continuity_snapshot

                gt_block = ""
                if self.frostshield_ground_truth:
                    gt_block = self.session_truth.render_anchor_block(truth_key, max_chars=3600)
                journal_text = ""
                try:
                    journal_text = self._get_context_store().build_resume_state(fb_sid or "", max_bytes=2800)
                except Exception:
                    journal_text = ""
                snap = capture_continuity_snapshot(
                    prev_contents,
                    workspace_cwd=request_cwd or prev_cwd,
                    ground_truth_text=gt_block,
                    resume_journal_text=journal_text,
                    max_turns=self.post_compact_tail_turns,
                    max_chars=self.post_compact_bundle_max_chars,
                )
                bundle = str(snap.get("bundle") or "").strip()
                if bundle:
                    return bundle, f"live:{cand}"
        except Exception:
            pass
        return "", ""

    def _load_pin_to_fb_sid(self) -> OrderedDict[str, str]:
        try:
            raw = json.loads(self._pin_to_fb_sid_path.read_text(encoding="utf-8"))
        except Exception:
            return OrderedDict()
        if not isinstance(raw, dict):
            return OrderedDict()
        out: OrderedDict[str, str] = OrderedDict()
        for k, v in list(raw.items())[-128:]:
            if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
                out[k] = v
        return out

    def _save_pin_to_fb_sid(self) -> None:
        try:
            while len(self._pin_to_fb_sid) > 128:
                self._pin_to_fb_sid.popitem(last=False)
            self._pin_to_fb_sid_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._pin_to_fb_sid_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(dict(self._pin_to_fb_sid), ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._pin_to_fb_sid_path)
        except Exception:
            pass

    @staticmethod
    def _is_native_compaction_summary_msg(msg: Any) -> bool:
        if not isinstance(msg, dict):
            return False
        parts = msg.get("parts")
        if not isinstance(parts, list):
            return False
        for p in parts:
            if not isinstance(p, dict) or p.get("thought") is True:
                continue
            txt = p.get("text")
            if not isinstance(txt, str) or not txt:
                continue
            low = txt.lower()
            if (
                "# resuming from a compaction" in low
                or "this summary was generated at " in low
                or "summary of the conversation history that has been truncated" in low
            ):
                return True
        return False

    def _capture_native_checkpoint_epoch_memory(
        self,
        contents: list[Any],
        *,
        fb_sid: str,
        truth_key: str,
        request_cwd: str = "",
        method: str,
        host: str,
        path: str,
    ) -> None:
        """Extract deterministic Epoch Memory before native checkpoint pre-slimming."""
        if not contents:
            return
        try:
            from frostbyte.epoch_memory import (
                extract_memory_from_contents,
                has_meaningful_memory,
                render_epoch_memory_block,
            )

            source_slice = contents[:-1] if len(contents) > 1 else contents
            proposals = self._load_expansion_proposals_safe(fb_sid)
            extracted = extract_memory_from_contents(source_slice, expansion_proposals=proposals)
            if not has_meaningful_memory(extracted):
                return
            cwd_norm = str(request_cwd or "").strip().lower().replace("\\", "/").rstrip("/")
            if cwd_norm:
                extracted["workspace_cwd"] = cwd_norm
            src_sid = str(fb_sid or "").strip()
            if src_sid:
                extracted["source_sid"] = src_sid
            store = self._get_context_store()
            keys: list[str] = []
            if fb_sid:
                keys.append(f"native_cp:{fb_sid}")
            if truth_key:
                tk = f"native_cp:{truth_key}"
                if tk not in keys:
                    keys.append(tk)
            if not keys:
                if cwd_norm:
                    ws_hash = hashlib.sha256(cwd_norm.encode("utf-8", errors="replace")).hexdigest()[:12]
                    keys.append(f"native_cp:ws:{ws_hash}")
                else:
                    return
            rec: dict[str, Any] | None = None
            for k in keys:
                rec = store.update_epoch_memory(k, extracted)
            self._last_native_cp_mem_key = (keys[0], time.time(), cwd_norm)
            if rec is not None:
                preview = render_epoch_memory_block(
                    rec["memory"],
                    revision=int(rec.get("revision") or 1),
                    digest=str(rec.get("digest") or ""),
                    max_chars=3600,
                )
                self._debug_req(
                    method,
                    host,
                    path,
                    f"NATIVE-CHECKPOINT-EPOCH-MEM saved key={keys[0]} rev={rec.get('revision', 1)} chars={len(preview)}",
                )
        except Exception:
            pass

    @staticmethod
    def _contents_origin_hash(contents: list[Any]) -> str:
        """Deterministic lineage hash of contents[0] (ignoring injected FrostByte Epoch Memory blocks)."""
        if not contents or not isinstance(contents[0], dict):
            return ""
        msg0 = contents[0]
        role = str(msg0.get("role") or "")
        parts = msg0.get("parts")
        chunks: list[str] = [f"role:{role}"]
        if isinstance(parts, list):
            for p in parts:
                if not isinstance(p, dict) or p.get("thought") is True:
                    continue
                txt = p.get("text")
                if isinstance(txt, str) and txt:
                    # Strip only actual rendered FrostByte Epoch Memory / Continuity Bundle block spans
                    # (never prose mentions in code/backticks, and never trailing text after a footer)
                    # so origin hash is stable before/after injection.
                    from frostbyte.epoch_memory import find_injected_epoch_memory_span
                    from frostbyte.post_compact_continuity import find_injected_continuity_bundle_span

                    spans = sorted(
                        sp
                        for sp in (
                            find_injected_epoch_memory_span(txt),
                            find_injected_continuity_bundle_span(txt),
                        )
                        if sp is not None
                    )
                    if spans:
                        parts_out: list[str] = []
                        cursor = 0
                        for sp_start, sp_end in spans:
                            if sp_start > cursor:
                                parts_out.append(txt[cursor:sp_start])
                            cursor = max(cursor, sp_end)
                        if cursor < len(txt):
                            parts_out.append(txt[cursor:])
                        txt = "".join(parts_out)
                    chunks.append("t:" + txt.rstrip())
                fc = p.get("functionCall")
                if isinstance(fc, dict) and fc.get("name"):
                    chunks.append("fc:" + str(fc.get("name")))
                fr = p.get("functionResponse")
                if isinstance(fr, dict) and fr.get("name"):
                    chunks.append("fr:" + str(fr.get("name")))
        if len(chunks) <= 1:
            return ""
        joined = "\n".join(chunks)
        return hashlib.sha256(joined.encode("utf-8", errors="replace")).hexdigest()[:24]

    def _apply_native_compact_epoch_memory(
        self,
        contents: list[Any],
        *,
        fb_sid: str,
        truth_key: str,
        request_cwd: str = "",
        method: str,
        host: str,
        path: str,
    ) -> bool:
        """Append byte-stable Epoch Memory + Continuity Bundle to a native post-compact summary prefix."""
        if not contents or not self._is_native_compaction_summary_msg(contents[0]):
            return False
        try:
            from frostbyte.epoch_memory import (
                has_injected_epoch_memory,
                has_meaningful_memory,
                render_epoch_memory_block,
            )
            from frostbyte.post_compact_continuity import has_injected_continuity_bundle

            msg0 = contents[0]
            parts = msg0.get("parts")
            if not isinstance(parts, list):
                return False
            text_parts = [p for p in parts if isinstance(p, dict) and p.get("thought") is not True
                          and isinstance(p.get("text"), str) and p["text"].strip()]
            if not text_parts:
                return False
            target_part = text_parts[0]
            has_epoch = any(has_injected_epoch_memory(p["text"]) for p in text_parts)
            has_bundle = any(has_injected_continuity_bundle(p["text"]) for p in text_parts)
            if has_epoch and has_bundle:
                return False
            orig_text = target_part["text"]
            cur_cwd = str(request_cwd or "").strip().lower().replace("\\", "/").rstrip("/")
            if not cur_cwd:
                return False
            from frostbyte.post_compact_continuity import build_post_compact_pin_id

            pin_id = build_post_compact_pin_id(
                cwd_norm=cur_cwd,
                orig_text=orig_text,
                fb_sid=fb_sid,
                truth_key=truth_key,
            )
            if not pin_id:
                return False
            self._reload_native_cp_pins()
            pinned = self._native_cp_pins.get(pin_id)
            if pinned:
                target_part["text"] = f"{orig_text.rstrip()}\n\n{pinned}"
                return True

            store = self._get_context_store()
            req_sid = str(fb_sid or "").strip()
            exact_keys: list[str] = []
            if fb_sid:
                exact_keys.append(f"native_cp:{fb_sid}")
            if truth_key:
                tk = f"native_cp:{truth_key}"
                if tk not in exact_keys:
                    exact_keys.append(tk)
            exact_set = set(exact_keys)
            candidates: list[str] = list(exact_keys)
            if cur_cwd:
                ws_k = f"native_cp:ws:{hashlib.sha256(cur_cwd.encode('utf-8', errors='replace')).hexdigest()[:12]}"
                if ws_k not in candidates:
                    candidates.append(ws_k)
            fallback_key = ""
            sid_exact_fallback = False
            if self._last_native_cp_mem_key is not None:
                if len(self._last_native_cp_mem_key) >= 3:
                    lk, lts, lcwd = self._last_native_cp_mem_key[0], self._last_native_cp_mem_key[1], self._last_native_cp_mem_key[2]
                else:
                    lk, lts, lcwd = self._last_native_cp_mem_key[0], self._last_native_cp_mem_key[1], ""
                sid_exact_fallback = bool(fb_sid) and (lk == f"native_cp:{fb_sid}")
                if lcwd and cur_cwd:
                    cwd_compatible = lcwd == cur_cwd
                elif lcwd or cur_cwd:
                    cwd_compatible = sid_exact_fallback
                else:
                    cwd_compatible = True
                sid_compatible = (not fb_sid) or sid_exact_fallback
                if cwd_compatible and sid_compatible and (time.time() - lts) <= 300.0 and lk not in candidates:
                    candidates.append(lk)
                    fallback_key = lk

            rec: dict[str, Any] | None = None
            matched_key = ""
            best_rec_ts = -1.0
            for cand in candidates:
                loaded = store.load_epoch_memory(cand)
                if loaded is None or not has_meaningful_memory(loaded.get("memory")):
                    continue
                mem_meta = loaded.get("memory") or {}
                rec_cwd = str(mem_meta.get("workspace_cwd") or "").strip().lower().replace("\\", "/").rstrip("/")
                if not cur_cwd or rec_cwd != cur_cwd:
                    continue
                if cand not in exact_set:
                    rec_sid = str(mem_meta.get("source_sid") or "").strip()
                    if req_sid and rec_sid and rec_sid != req_sid:
                        continue
                if cand == fallback_key and (rec_cwd or cur_cwd) and rec_cwd != cur_cwd and not sid_exact_fallback:
                    continue
                cand_ts = float(loaded.get("updated_at") or 0.0)
                if rec is None or (cand_ts > best_rec_ts + 5.0):
                    rec = loaded
                    matched_key = cand
                    best_rec_ts = cand_ts

            epoch_block = ""
            if rec is not None:
                mem_raw = rec.get("memory") or {}
                expanded = bool(self.post_compact_continuity_enabled and self.post_compact_bundle_max_chars >= 4000)
                compact_mem: dict[str, Any] = {
                    "ideas": [
                        i for i in (mem_raw.get("ideas") or [])
                        if isinstance(i, dict) and i.get("status", "open") == "open"
                    ][-(10 if expanded else 6):],
                    "decisions": list(mem_raw.get("decisions") or [])[-(16 if expanded else 8):],
                    "constraints": list(mem_raw.get("constraints") or [])[-(14 if expanded else 8):],
                    "open_tasks": list(mem_raw.get("open_tasks") or [])[-(12 if expanded else 8):],
                    "hashes": list(mem_raw.get("hashes") or [])[-(12 if expanded else 8):],
                    "numbers": list(mem_raw.get("numbers") or [])[-(20 if expanded else 12):],
                    "files": list(mem_raw.get("files") or [])[-(20 if expanded else 10):],
                    "risks": list(mem_raw.get("risks") or [])[-(8 if expanded else 4):],
                    "unverified": list(mem_raw.get("unverified") or [])[-(8 if expanded else 4):],
                }
                epoch_cap = (
                    min(3600, max(1800, int(self.post_compact_bundle_max_chars * 0.30)))
                    if expanded and self.post_compact_bundle_max_chars <= 16_000
                    else (
                        min(6400, max(3600, int(self.post_compact_bundle_max_chars * 0.14)))
                        if expanded
                        else 3600
                    )
                )
                epoch_block = render_epoch_memory_block(
                    compact_mem,
                    revision=int(rec.get("revision") or 1),
                    digest=str(rec.get("digest") or ""),
                    max_chars=epoch_cap,
                )

            continuity_block, continuity_key = self._resolve_continuity_bundle(
                fb_sid=fb_sid,
                truth_key=truth_key,
                request_cwd=request_cwd,
            )

            combined_parts = [b for b, already in ((epoch_block, has_epoch), (continuity_block, has_bundle)) if b and not already]
            if not combined_parts:
                self._debug_req(
                    method,
                    host,
                    path,
                    f"NATIVE-COMPACT-EPOCH-MEM skipped reason=no_snapshot_or_memory candidates={candidates[:4]}",
                )
                return False
            block = "\n\n".join(combined_parts)

            self._save_native_cp_pins({pin_id: block})
            if fallback_key and matched_key == fallback_key:
                self._last_native_cp_mem_key = None
            target_part["text"] = f"{orig_text.rstrip()}\n\n{block}"
            self._debug_req(
                method,
                host,
                path,
                f"NATIVE-COMPACT-EPOCH-MEM injected key={matched_key or continuity_key} "
                f"pin={pin_id[:8]} epoch_chars={len(epoch_block)} continuity_chars={len(continuity_block)} "
                f"total_chars={len(block)}",
            )
            return True
        except Exception:
            return False

    def _load_prune_epochs(self, *, ttl_sec: float = 86400.0) -> dict[tuple[str, ...], dict[str, Any]]:
        try:
            raw = json.loads(self._prune_epochs_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        if not isinstance(raw, dict):
            return {}
        now = time.time()
        out: dict[tuple[str, ...], dict[str, Any]] = {}
        items: list[tuple[float, tuple[str, ...], dict[str, Any]]] = []
        for k, v in raw.items():
            if not isinstance(k, str) or not isinstance(v, dict):
                continue
            mode = v.get("mode")
            cutoff = v.get("cutoff")
            updated_at = v.get("updated_at")
            if mode not in ("restart", "expiry", "externalize_pin") or not isinstance(cutoff, int) or cutoff < 0:
                continue
            ts = float(updated_at) if isinstance(updated_at, (int, float)) else 0.0
            if ts > 0 and (now - ts) > ttl_sec:
                continue
            preserved_idx = v.get("preserved_idx")
            if preserved_idx is not None and (not isinstance(preserved_idx, int) or preserved_idx < 0):
                preserved_idx = None
            stub_idxs = [int(x) for x in (v.get("stub_indices") or []) if isinstance(x, int) and x >= 0]
            model_idxs = [int(x) for x in (v.get("model_summary_indices") or []) if isinstance(x, int) and x >= 0]
            ext_raw_idxs = [int(x) for x in (v.get("externalize_raw_indices") or []) if isinstance(x, int) and x >= 0]
            ext_raw_parts = [
                [int(pair[0]), int(pair[1])]
                for pair in (v.get("externalize_raw_parts") or [])
                if isinstance(pair, (list, tuple)) and len(pair) == 2
                and isinstance(pair[0], int) and pair[0] >= 0
                and isinstance(pair[1], int) and pair[1] >= 0
            ]
            raw_sk = v.get("session_key")
            if isinstance(raw_sk, list) and all(isinstance(x, str) for x in raw_sk):
                sk = tuple(raw_sk)
            else:
                sk = tuple(k.split(":"))
            items.append(
                (
                    ts,
                    sk,
                    {
                        "mode": mode,
                        "cutoff": cutoff,
                        "preserved_idx": preserved_idx,
                        "stub_indices": sorted(set(stub_idxs)),
                        "model_summary_indices": sorted(set(model_idxs)),
                        "externalize_raw_indices": sorted(set(ext_raw_idxs)),
                        "externalize_raw_parts": sorted({(p[0], p[1]) for p in ext_raw_parts}),
                        "memory_digest": str(v.get("memory_digest") or ""),
                        "memory_rev": int(v.get("memory_rev") or 0),
                        "memory_block": str(v.get("memory_block") or ""),
                        "origin_hash": str(v.get("origin_hash") or ""),
                        "saved_chars": max(0, int(v.get("saved_chars") or 0)),
                        "updated_at": ts or now,
                    },
                )
            )
        items.sort(key=lambda t: t[0])
        for _, sk, rec in items[-256:]:
            out[sk] = rec
            if rec.get("externalize_raw_indices"):
                self._externalize_preserved_raw_indices[sk] = set(rec["externalize_raw_indices"])
            if rec.get("externalize_raw_parts"):
                pmap: dict[int, set[int]] = {}
                for mi, pi in rec["externalize_raw_parts"]:
                    pmap.setdefault(int(mi), set()).add(int(pi))
                self._externalize_preserved_raw_parts[sk] = pmap
        return out

    def _load_model_cache_ttls(self) -> dict[str, float]:
        try:
            raw = json.loads(self._model_ttl_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        if not isinstance(raw, dict):
            return {}
        out: dict[str, float] = {}
        for k, v in raw.items():
            if isinstance(k, str) and isinstance(v, (int, float)) and float(v) >= 0.0:
                out[k.strip().lower()] = float(v)
        return out

    def _resolve_model_cache_ttl_sec(self, model: str | None) -> tuple[float, str]:
        """Return (ttl_sec, source) for a model using empirical per-model TTLs."""
        m = str(model or "").strip().lower()
        # 1. Exact or substring override from model_cache_ttl.json (refreshed from usage.jsonl).
        if m and m in self._model_ttl_overrides:
            return self._model_ttl_overrides[m], f"file:{m}"
        for k, val in self._model_ttl_overrides.items():
            if k and k in m:
                return val, f"file:{k}"
        # 2. Documented empirical defaults from 12,002 clean usage.jsonl pairs.
        for fam, val in DEFAULT_MODEL_CACHE_TTL_SEC.items():
            if fam in m:
                return val, f"empirical:{fam}"
        # 3. Unknown model: conservative high TTL so we never prune a live server cache.
        return DEFAULT_UNKNOWN_MODEL_CACHE_TTL_SEC, "empirical:unknown_conservative"

    def _save_prune_epochs(self, *, ttl_sec: float = 86400.0) -> None:
        try:
            now = time.time()
            live = [
                (sk, v)
                for sk, v in self._prune_epochs.items()
                if isinstance(v, dict)
                and (now - float(v.get("updated_at") or now)) <= ttl_sec
            ]
            live.sort(key=lambda pair: float(pair[1].get("updated_at") or 0.0))
            trimmed = dict(live[-256:])
            self._prune_epochs = trimmed
            payload: dict[str, Any] = {}
            for sk, v in trimmed.items():
                ext_idxs = sorted(self._externalize_preserved_raw_indices.get(sk) or set(v.get("externalize_raw_indices") or []))
                part_map = self._externalize_preserved_raw_parts.get(sk)
                if part_map:
                    ext_parts = sorted([mi, pi] for mi, pset in part_map.items() for pi in pset)
                else:
                    ext_parts = [list(p) for p in (v.get("externalize_raw_parts") or [])]
                rec = {
                    **v,
                    "externalize_raw_indices": ext_idxs,
                    "externalize_raw_parts": ext_parts,
                    "session_key": list(sk),
                }
                v["externalize_raw_indices"] = ext_idxs
                v["externalize_raw_parts"] = ext_parts
                key_h = hashlib.sha256(json.dumps(list(sk), ensure_ascii=False).encode("utf-8")).hexdigest()[:24]
                payload[key_h] = rec
            self._prune_epochs_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._prune_epochs_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._prune_epochs_path)
        except Exception:
            pass

    def _refresh_shaping_config(self, *, force: bool = False) -> None:
        try:
            st = self._shaping_cfg_path.stat()
            mtime: tuple[int, int, int] | float = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            mtime = -1.0
        if not force and mtime == self._shaping_cfg_mtime:
            return
        self._shaping_cfg_mtime = mtime
        cfg = load_shaping_config(self._mitm_dir, defaults=self._shaping_defaults)
        self.adaptive_thinking = bool(cfg["adaptive_thinking"])
        self.routine_thinking_level = str(cfg["routine_thinking_level"])
        self.routine_thinking_budget = int(cfg["routine_thinking_budget"])
        self.thinking_budget_cap = int(cfg["thinking_budget_cap"])
        self.max_output_tokens_cap = int(cfg["max_output_tokens_cap"])
        self.auto_compact = bool(cfg.get("auto_compact", False))
        self.drop_old_thoughts = bool(cfg.get("drop_old_thoughts", True))
        self.compactor_priority = str(cfg.get("compactor_priority") or "frostbyte_first")
        self.compact_mode = str(cfg.get("compact_mode") or "llm_fallback")
        self.compact_llm_model = str(cfg.get("compact_llm_model") or "gemini-3-flash")
        self.compact_min_messages = int(cfg.get("compact_min_messages", DEFAULT_COMPACT_MIN_MESSAGES))
        self.compact_min_chars = int(cfg.get("compact_min_chars", DEFAULT_COMPACT_MIN_CHARS))
        self.compact_min_savings_ratio = float(cfg.get("compact_min_savings_ratio", 3.0))
        self.idle_compact_ttl_sec = float(cfg.get("idle_compact_ttl_sec", 270))
        self.idle_compact_min_chars = int(cfg.get("idle_compact_min_chars", 140_000))
        self.restart_compact = bool(cfg.get("restart_compact", True))
        self.restart_compact_min_idle_sec = float(cfg.get("restart_compact_min_idle_sec", 240))
        self.prompt_improve_mode = str(cfg.get("prompt_improve_mode") or "prefix").strip().lower()
        if self.prompt_improve_mode not in {"off", "prefix", "auto"}:
            self.prompt_improve_mode = "prefix"
        self.prompt_improve_model = str(cfg.get("prompt_improve_model") or "").strip() or "gemini-3.5-flash-lite"
        self._prompt_improve_mode_override: str | None = None
        self._prompt_improve_model_override: str | None = None
        if self._shaping_cfg_path.exists():
            try:
                _raw_sc = json.loads(self._shaping_cfg_path.read_text(encoding="utf-8"))
                if isinstance(_raw_sc, dict):
                    _raw_pi = str(_raw_sc.get("prompt_improve_mode") or "").strip().lower()
                    if _raw_pi in {"off", "prefix", "auto"}:
                        self._prompt_improve_mode_override = _raw_pi
                    _raw_pim = str(_raw_sc.get("prompt_improve_model") or "").strip()
                    if _raw_pim:
                        self._prompt_improve_model_override = _raw_pim
            except (OSError, ValueError):
                pass
        self.verify_compact = bool(cfg.get("verify_compact", True))
        self.verify_compact_min_chars = int(cfg.get("verify_compact_min_chars", 100_000))
        self.verify_compact_min_messages = int(cfg.get("verify_compact_min_messages", 12))
        self.verify_compact_cooldown_sec = int(cfg.get("verify_compact_cooldown_sec", 180))
        self.speculative_precompact = bool(cfg.get("speculative_precompact", True))
        self.speculative_precompact_pct = int(cfg.get("speculative_precompact_pct", 80))
        self.prune_idle_skills = bool(cfg.get("prune_idle_skills", True))
        self.compact_summary_budget = int(cfg.get("compact_summary_budget", DEFAULT_COMPACT_SUMMARY_BUDGET))
        self.compact_keep_recent_turns = int(
            cfg.get("compact_keep_recent_turns", DEFAULT_COMPACT_KEEP_RECENT_TURNS)
        )
        self.native_checkpoint_max_tokens = int(cfg.get("native_checkpoint_max_tokens", 0))
        self.native_checkpoint_token_threshold = int(cfg.get("native_checkpoint_token_threshold", 0))
        self.native_checkpoint_model = str(cfg.get("native_checkpoint_model", "") or "").strip()
        self.native_checkpoint_thinking = str(cfg.get("native_checkpoint_thinking", "off") or "off").strip().lower()
        self.native_checkpoint_strip_snapshots = bool(cfg.get("native_checkpoint_strip_snapshots", True))
        self.ambient_skill_desc_max_chars = max(0, int(cfg.get("ambient_skill_desc_max_chars", 160)))
        new_disabled = list(cfg.get("disabled_prompt_components") or [])
        new_minify = bool(cfg.get("minify_tool_schemas", True))
        new_compact_manifests = bool(cfg.get("compact_manifests", True))
        new_td_max = int(cfg.get("tool_desc_max_chars", 120))
        if (
            getattr(self, "disabled_prompt_components", None) != new_disabled
            or getattr(self, "minify_tool_schemas", None) != new_minify
            or getattr(self, "compact_manifests", None) != new_compact_manifests
            or getattr(self, "tool_desc_max_chars", None) != new_td_max
        ):
            self._strip_disabled_reason = ""
            self._strip_succeeded_count = 0
        self.disabled_prompt_components = new_disabled
        self.minify_tool_schemas = new_minify
        self.compact_manifests = new_compact_manifests
        self.tool_desc_max_chars = new_td_max
        self.rewriter.presend_condense_min_chars = max(0, int(cfg.get("presend_condense_min_chars", 4096)))
        self.rewriter.tail_read_dedup = bool(cfg.get("tail_read_dedup", True))
        self.model_condense_enabled = bool(cfg.get("model_condense_enabled", True))
        self.model_condense_min_chars = max(
            0, int(cfg.get("model_condense_min_chars", DEFAULT_MODEL_CONDENSE_MIN_CHARS))
        )
        self.model_condense_budget = max(
            300, int(cfg.get("model_condense_budget", DEFAULT_MODEL_CONDENSE_BUDGET))
        )
        self.model_condense_mode = str(cfg.get("model_condense_mode") or "llm_fallback")
        self.model_condense_llm_model = str(cfg.get("model_condense_llm_model") or "gemini-2.5-flash-lite")
        self.model_condense_thinking_budget = max(0, int(cfg.get("model_condense_thinking_budget", 0)))
        self.rewriter.model_condense_min_chars = self.model_condense_min_chars if self.model_condense_enabled else 0
        self.rewriter.model_condense_budget = self.model_condense_budget
        self.pin_system_instruction = bool(cfg.get("pin_system_instruction", True))
        self.defer_component_changes = bool(cfg.get("defer_component_changes", True))
        self.relocate_dynamic_sys_tags = bool(cfg.get("relocate_dynamic_sys_tags", True))
        self.externalize_large_responses = bool(cfg.get("externalize_large_responses", True))
        self.externalize_min_bytes = max(4096, int(cfg.get("externalize_min_bytes", 32768)))
        self.externalize_preserve_latest = bool(cfg.get("externalize_preserve_latest", True))
        self.compaction_on_expiry_enabled = (
            os.environ.get("FROSTBYTE_COMPACTION_ON_EXPIRY", "1").strip().lower()
            not in {"0", "false", "no", "off"}
        )
        self._compaction_on_expiry_idle_override: float | None = (
            max(0.0, float(os.environ["FROSTBYTE_COMPACTION_ON_EXPIRY_IDLE_SEC"]))
            if "FROSTBYTE_COMPACTION_ON_EXPIRY_IDLE_SEC" in os.environ
            else None
        )
        self.compaction_on_expiry_idle_sec = (
            self._compaction_on_expiry_idle_override
            if self._compaction_on_expiry_idle_override is not None
            else DEFAULT_UNKNOWN_MODEL_CACHE_TTL_SEC
        )
        self.compaction_on_expiry_keep_tail_msgs = max(
            0, int(os.environ.get("FROSTBYTE_COMPACTION_ON_EXPIRY_KEEP_TAIL_MSGS", "6"))
        )
        self.compaction_on_expiry_min_chars = max(
            120, int(os.environ.get("FROSTBYTE_COMPACTION_ON_EXPIRY_MIN_CHARS", "6144"))
        )
        self.restart_deep_prune_enabled = (
            os.environ.get("FROSTBYTE_RESTART_DEEP_PRUNE", "1").strip().lower()
            not in {"0", "false", "no", "off"}
        )
        self.restart_deep_prune_keep_tail_msgs = max(
            0, int(os.environ.get("FROSTBYTE_RESTART_DEEP_PRUNE_KEEP_TAIL_MSGS", "6"))
        )
        self.restart_deep_prune_min_tool_chars = max(
            120, int(os.environ.get("FROSTBYTE_RESTART_DEEP_PRUNE_MIN_TOOL_CHARS", "6144"))
        )
        self.restart_deep_prune_min_model_chars = max(
            400, int(os.environ.get("FROSTBYTE_RESTART_DEEP_PRUNE_MIN_MODEL_CHARS", "1200"))
        )
        # Warm-cache guard: a local proxy restart does not evict Google's server KV cache.
        # When env override is unset, uses per-model empirical TTL (helium=180s, hydrogen=1800s,
        # unknown=1800s conservative) from 12,002 clean usage.jsonl pairs.
        self._restart_deep_prune_min_idle_override: float | None = (
            max(0.0, float(os.environ["FROSTBYTE_RESTART_DEEP_PRUNE_MIN_IDLE_SEC"]))
            if "FROSTBYTE_RESTART_DEEP_PRUNE_MIN_IDLE_SEC" in os.environ
            else None
        )
        self.restart_deep_prune_min_idle_sec = (
            self._restart_deep_prune_min_idle_override
            if self._restart_deep_prune_min_idle_override is not None
            else DEFAULT_UNKNOWN_MODEL_CACHE_TTL_SEC
        )
        # Break-even gate for reactive upstream_eviction & hard size cap compaction.
        # Conservative w=0 (cached assumed free) until w is tightly measured; reactive
        # compaction pays full uncached cost for the pruned prompt, so default rejects small cuts.
        self.reactive_compact_min_prompt_tokens = max(
            0, int(os.environ.get("FROSTBYTE_REACTIVE_COMPACT_MIN_PROMPT_TOKENS", "100000"))
        )
        self.reactive_compact_min_saved_tokens = max(
            0, int(os.environ.get("FROSTBYTE_REACTIVE_COMPACT_MIN_SAVED_TOKENS", "45000"))
        )
        self.reactive_compact_min_ratio = max(
            0.0, min(1.0, float(os.environ.get("FROSTBYTE_REACTIVE_COMPACT_MIN_RATIO", "0.40")))
        )
        # Hard prompt-size cap (tokens) triggering high-reduction compaction independent
        # of idle time (still gated by min_saved_tokens & min_ratio).
        self.hard_size_compact_tokens = max(
            0, int(os.environ.get("FROSTBYTE_HARD_SIZE_COMPACT_TOKENS", "160000"))
        )
        self.frostshield_enabled = bool(cfg.get("frostshield_enabled", True))
        self.frostshield_checkpoint_preslim = bool(cfg.get("frostshield_checkpoint_preslim", True))
        self.frostshield_checkpoint_keep_tail_msgs = max(
            4, int(cfg.get("frostshield_checkpoint_keep_tail_msgs", 16))
        )
        self.frostshield_checkpoint_min_chars = max(
            20_000, int(cfg.get("frostshield_checkpoint_min_chars", 120_000))
        )
        self.frostshield_ground_truth = bool(cfg.get("frostshield_ground_truth", True))
        self.frostshield_archive_tool_args = bool(cfg.get("frostshield_archive_tool_args", True))
        self.frostshield_archive_tool_args_min_chars = max(
            400, int(cfg.get("frostshield_archive_tool_args_min_chars", 1500))
        )
        self.frostshield_archive_tool_args_keep_tail_msgs = max(
            8, int(cfg.get("frostshield_archive_tool_args_keep_tail_msgs", 32))
        )
        self.frostshield_auto_slice_read = bool(cfg.get("frostshield_auto_slice_read", True))
        self.bg_verifier_enabled = bool(cfg.get("bg_verifier_enabled", True))
        self.post_compact_continuity_enabled = bool(cfg.get("post_compact_continuity_enabled", True))
        self.post_compact_bundle_max_chars = max(
            0, int(cfg.get("post_compact_bundle_max_chars", 10_000))
        )
        self.post_compact_tail_turns = max(
            1, min(12, int(cfg.get("post_compact_tail_turns", 3)))
        )
        self.rewriter.context_store = self._get_context_store()
        self.rewriter.archive_tool_args_enabled = bool(
            self.frostshield_enabled and self.frostshield_archive_tool_args
        )
        self.rewriter.archive_tool_args_min_chars = self.frostshield_archive_tool_args_min_chars
        self.rewriter.archive_tool_args_keep_tail_msgs = self.frostshield_archive_tool_args_keep_tail_msgs
        self.codex_chain_reset_enabled = bool(cfg.get("codex_chain_reset_enabled", True))
        self.codex_chain_reset_token_threshold = max(
            20_000, int(cfg.get("codex_chain_reset_token_threshold", 120_000))
        )
        self.codex_chain_reset_min_delta_turns = max(
            4, int(cfg.get("codex_chain_reset_min_delta_turns", 24))
        )
        self.codex_chain_reset_idle_sec = max(0, int(cfg.get("codex_chain_reset_idle_sec", 660)))
        self.codex_chain_reset_keep_recent_turns = max(
            1, int(cfg.get("codex_chain_reset_keep_recent_turns", 4))
        )
        self.codex_chain_reset_summary_model = str(
            cfg.get("codex_chain_reset_summary_model") or "gpt-6-luna"
        ).strip()
        self.codex_chain_reset_llm_enabled = bool(cfg.get("codex_chain_reset_llm_enabled", True))
        self.codex_chain_reset_summary_budget = max(
            2_000, int(cfg.get("codex_chain_reset_summary_budget", 8_000))
        )
        if hasattr(self, "codex_chain_manager"):
            self.codex_chain_manager.enabled = self.codex_chain_reset_enabled
            self.codex_chain_manager.token_threshold = self.codex_chain_reset_token_threshold
            self.codex_chain_manager.min_delta_turns = self.codex_chain_reset_min_delta_turns
            self.codex_chain_manager.idle_sec = float(self.codex_chain_reset_idle_sec)
            self.codex_chain_manager.keep_recent_turns = self.codex_chain_reset_keep_recent_turns
            self.codex_chain_manager.summary_model = self.codex_chain_reset_summary_model
            self.codex_chain_manager.llm_enabled = self.codex_chain_reset_llm_enabled
            self.codex_chain_manager.summary_budget = self.codex_chain_reset_summary_budget

    def _load_expansion_proposals_safe(self, fb_sid: str) -> list[dict[str, Any]]:
        if not fb_sid:
            return []
        try:
            from frostbyte import collab_blackboard

            board = collab_blackboard.read_board(fb_sid)
            if not isinstance(board, dict):
                return []
            out: list[dict[str, Any]] = []
            for key in ("expansion_queue", "expansion_history"):
                items = board.get(key)
                if isinstance(items, list):
                    out.extend(x for x in items if isinstance(x, dict))
            act = board.get("expansion_active")
            if isinstance(act, dict):
                out.append(act)
            return out
        except Exception:
            return []

    def _apply_epoch_memory_supplement(
        self,
        contents: list[Any],
        *,
        session_key: tuple[str, ...] | None,
        cutoff: int,
        fb_sid: str = "",
        extracted: dict[str, Any] | None = None,
        pinned_block: str = "",
    ) -> dict[str, Any]:
        """Extract/persist structured epoch memory and append a byte-stable supplement.

        Never mutates earlier warm messages when ``pinned_block`` is already set on the
        active prune epoch; new facts are still persisted to ``ContextStore`` so they
        survive process restarts and enter the next epoch cleanly.
        """
        from frostbyte.epoch_memory import (
            extract_memory_from_contents,
            has_injected_epoch_memory,
            has_meaningful_memory,
            render_epoch_memory_block,
        )

        sk_str = (
            hashlib.sha256(json.dumps(list(session_key), ensure_ascii=False).encode("utf-8")).hexdigest()[:24]
            if session_key is not None
            else (fb_sid or "default")
        )
        store = self._get_context_store()
        if extracted is None:
            proposals = self._load_expansion_proposals_safe(fb_sid)
            extracted = extract_memory_from_contents(contents[: max(0, cutoff)], expansion_proposals=proposals)
        rec: dict[str, Any] | None = None
        if has_meaningful_memory(extracted):
            rec = store.update_epoch_memory(sk_str, extracted)
        else:
            rec = store.load_epoch_memory(sk_str)

        if pinned_block:
            block = pinned_block
            mem_rev = 0
            mem_digest = ""
        elif rec is not None and has_meaningful_memory(rec.get("memory")):
            mem_rev = int(rec.get("revision") or 1)
            mem_digest = str(rec.get("digest") or "")
            block = render_epoch_memory_block(rec["memory"], revision=mem_rev, digest=mem_digest)
        else:
            return {"injected": False, "memory_block": "", "memory_rev": 0, "memory_digest": ""}

        if not block:
            return {"injected": False, "memory_block": "", "memory_rev": mem_rev, "memory_digest": mem_digest}

        # Avoid duplicate injection
        for msg in contents[: max(0, cutoff)]:
            if not isinstance(msg, dict):
                continue
            for part in msg.get("parts") or []:
                if isinstance(part, dict) and isinstance(part.get("text"), str) and has_injected_epoch_memory(part["text"]):
                    return {"injected": False, "memory_block": block, "memory_rev": mem_rev, "memory_digest": mem_digest}

        # Inject append-only into the last non-thought model text part inside the pruned
        # prefix (zero index shift; preserves functionCall/functionResponse pairing).
        for msg_idx in range(min(cutoff, len(contents)) - 1, -1, -1):
            msg = contents[msg_idx]
            if not isinstance(msg, dict) or str(msg.get("role") or "").strip().lower() != "model":
                continue
            parts = msg.get("parts")
            if not isinstance(parts, list):
                continue
            for part in reversed(parts):
                if isinstance(part, dict) and part.get("thought") is not True and isinstance(part.get("text"), str):
                    part["text"] = f"{part['text'].rstrip()}\n\n{block}"
                    return {"injected": True, "memory_block": block, "memory_rev": mem_rev, "memory_digest": mem_digest}
        return {"injected": False, "memory_block": block, "memory_rev": mem_rev, "memory_digest": mem_digest}

    def _load_prompt_improve_cache(self) -> dict[str, str]:
        p = self._mitm_dir / "prompt_improve_cache.json"
        if not p.exists():
            return {}
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): str(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}
        except (OSError, ValueError):
            pass
        return {}

    def _save_prompt_improve_cache(self, cache: dict[str, str]) -> None:
        p = self._mitm_dir / "prompt_improve_cache.json"
        try:
            # Keep bounded to the 100 most recent entries in-place so memory and disk stay in sync
            if len(cache) > 100:
                for old_k in list(cache.keys())[:-100]:
                    cache.pop(old_k, None)
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
            tmp.replace(p)
        except OSError:
            pass

    def _apply_prompt_improve_supplement(
        self,
        contents: list[Any],
        *,
        method: str,
        host: str,
        path: str,
        pretty_url: str,
        headers: Mapping[str, str],
        body: Any,
        wrapper: Any,
        session_key: tuple[str, ...] | None,
        fb_sid: str,
        workspace_cwd: str | None = None,
    ) -> bool:
        """Append-only, byte-stable, restart-safe Tahap 2 opt-in prompt improvement (``++ ``).

        - Controlled by ``FROSTBYTE_PROMPT_IMPROVE=off|prefix|auto`` (default ``prefix``).
        - Without ``++ `` in ``prefix`` mode, does zero helper calls and modifies nothing.
        - Persists exact supplement bytes per ``(scope, user_step_hash)`` to
          ``prompt_improve_cache.json`` and re-applies them to ALL matching historical
          user messages on every turn so restarts never drop prefix cache (``msg[i]_changed``).
        - Fail-open: any helper error/timeout leaves the prompt untouched.
        """
        from frostbyte.prompt_improve import (
            PROMPT_IMPROVE_MARKER,
            call_prompt_slot_fill_helper,
            extract_prefix_trigger,
            improve_prompt,
            prompt_improve_mode,
            should_trigger_auto_improve,
        )

        if not isinstance(contents, list) or not contents:
            return False

        scope = str(session_key or fb_sid or host or "default")
        cache: dict[str, str] | None = getattr(self, "_prompt_improve_cache", None)
        if cache is None:
            cache = self._load_prompt_improve_cache()
            self._prompt_improve_cache = cache

        def _msg_user_text(msg: dict[str, Any]) -> str | None:
            if str(msg.get("role") or "user").strip().lower() != "user":
                return None
            parts = msg.get("parts")
            if not isinstance(parts, list):
                return None
            if any(isinstance(p, dict) and "functionResponse" in p for p in parts):
                return None
            if any(isinstance(p, dict) and isinstance(p.get("text"), str) and PROMPT_IMPROVE_MARKER in p["text"] for p in parts):
                return None
            txt_parts = [
                p["text"]
                for p in parts
                if isinstance(p, dict) and isinstance(p.get("text"), str)
            ]
            joined = "\n".join(txt_parts).strip()
            return joined or None

        # Step 1: Always re-apply previously persisted supplements to ALL historical
        # matching user messages so restarts never mutate earlier messages in the prefix.
        reapplied_any = False
        for msg in contents:
            if not isinstance(msg, dict):
                continue
            joined = _msg_user_text(msg)
            if not joined:
                continue
            sh = hashlib.sha256(joined.encode("utf-8", errors="replace")).hexdigest()[:16]
            ck = f"{scope}::{sh}"
            if ck in cache and cache[ck]:
                msg["parts"].append({"text": cache[ck]})
                reapplied_any = True

        self._refresh_shaping_config()
        mode = getattr(self, "_prompt_improve_mode_override", None) or prompt_improve_mode()
        if mode == "off":
            return reapplied_any

        # Step 2: Append-only at the uncached tail strictly AFTER the last model turn.
        # Never walk backward into already-cached historical user messages (idx <= last_model_idx),
        # even if mode changes mid-session or backoff expires on a tool-response turn.
        last_model_idx = -1
        for _idx, _m in enumerate(contents):
            if isinstance(_m, dict) and str(_m.get("role") or "").strip().lower() == "model":
                last_model_idx = _idx
        tail_start = last_model_idx + 1

        target_msg: dict[str, Any] | None = None
        target_text = ""
        fallback_msg: dict[str, Any] | None = None
        fallback_text = ""
        for _idx in range(len(contents) - 1, tail_start - 1, -1):
            msg = contents[_idx]
            if not isinstance(msg, dict):
                continue
            joined = _msg_user_text(msg)
            if not joined:
                continue
            upper_joined = joined.upper()
            if upper_joined.lstrip().startswith("<CONTEXT_SUMMARY>"):
                continue
            _is_synthetic_msg = (
                "<SYSTEM_MESSAGE>" in upper_joined
                or "<CONTEXT_SUMMARY>" in upper_joined
                or "[FROSTBYTE_EPOCH_MEMORY" in upper_joined
                or "[FROSTBYTE_PROMPT_IMPROVE]" in upper_joined
            )
            if fallback_msg is None and not _is_synthetic_msg:
                fallback_msg = msg
                fallback_text = joined
            if "<USER_REQUEST>" in upper_joined:
                target_msg = msg
                target_text = joined
                break

        if target_msg is None:
            target_msg = fallback_msg
            target_text = fallback_text

        if target_msg is None or not target_text:
            return reapplied_any

        has_prefix, clean_prompt = extract_prefix_trigger(target_text)
        if mode == "prefix" and not has_prefix:
            return reapplied_any
        if not clean_prompt:
            return reapplied_any
        auto_fast_path_only = False
        if mode == "auto" and not has_prefix:
            should_trigger, _auto_cls = should_trigger_auto_improve(clean_prompt)
            if not should_trigger:
                if _auto_cls.action == "skip_already_clear" and _auto_cls.reason == "already_clear_prompt":
                    auto_fast_path_only = True
                else:
                    return reapplied_any

        step_hash = hashlib.sha256(target_text.encode("utf-8", errors="replace")).hexdigest()[:16]
        cache_key = f"{scope}::{step_hash}"
        if cache_key in cache:
            return reapplied_any

        pi_backoff_map: dict[str, float] = getattr(self, "_prompt_improve_backoff_until", None)
        if pi_backoff_map is None:
            pi_backoff_map = {}
            self._prompt_improve_backoff_until = pi_backoff_map
        _pi_now = time.monotonic()
        pi_model = (
            getattr(self, "_prompt_improve_model_override", None)
            or os.environ.get("FROSTBYTE_PROMPT_IMPROVE_MODEL", "").strip()
            or getattr(self, "prompt_improve_model", "")
            or "gemini-3.5-flash-lite"
        )
        if not auto_fast_path_only and _pi_now < float(pi_backoff_map.get(scope, 0.0)):
            self._debug_req(
                method,
                host,
                path,
                f"PROMPT-IMPROVE mode={mode} status=backoff model={pi_model} helper=False",
            )
            return reapplied_any

        outer_env = body if isinstance(body, dict) else (wrapper if isinstance(wrapper, dict) else None)
        err_codes: list[int] = []
        err_info: list[str] = []

        def _invoke_pi(_p: str) -> dict[str, Any]:
            try:
                return call_prompt_slot_fill_helper(
                    _p,
                    upstream_url=pretty_url,
                    headers=headers,
                    wrapper_template=outer_env,
                    model=pi_model,
                    record_usage=self._record_usage,
                    mitm_dir=self._mitm_dir,
                )
            except urllib.error.HTTPError as _he:
                _code = int(getattr(_he, "code", 0) or 0)
                err_codes.append(_code)
                err_info.append(f"HTTP:{_code}")
                raise
            except Exception as _exc:
                err_info.append(type(_exc).__name__)
                raise

        resolved_cwd = workspace_cwd or extract_request_workspace_cwd(wrapper, contents)
        allow_cwd_fallback = True
        if not resolved_cwd:
            snap_name = extract_workspace_snapshot_name(contents)
            if snap_name and snap_name.strip().lower() != Path(os.getcwd()).name.strip().lower():
                allow_cwd_fallback = False
        effective_cwd: str | None = resolved_cwd if resolved_cwd else (os.getcwd() if allow_cwd_fallback else None)

        try:
            res = improve_prompt(
                clean_prompt,
                cwd=effective_cwd,
                sid=fb_sid,
                slot_filler=_invoke_pi if (pretty_url and not auto_fast_path_only) else None,
                use_helper=bool(pretty_url and not auto_fast_path_only),
                compact=(mode == "auto" and not has_prefix),
                allow_cwd_fallback=allow_cwd_fallback,
                allow_helper_veto=(not has_prefix),
                fast_path_skip_helper=(mode == "auto" and not has_prefix),
                fast_path_only=auto_fast_path_only,
                briefing_only=(mode == "auto" and not has_prefix),
            )
        except Exception as _exc:
            err_info.append(type(_exc).__name__)
            res = None

        if res is None or res.status in {"skipped", "flagged"}:
            if res is not None and res.action == "skip_helper_veto":
                _vm = res.metrics or {}
                self._debug_req(
                    method,
                    host,
                    path,
                    f"PROMPT-IMPROVE mode={mode} status=skipped action={res.action} reason={res.reason} "
                    f"model={pi_model} helper=True pt={_vm.get('prompt_tokens', 0)} "
                    f"ot={_vm.get('output_tokens', 0)} ms={_vm.get('latency_ms', 0)}",
                )
            cache[cache_key] = ""
            self._save_prompt_improve_cache(cache)
            return reapplied_any

        m = res.metrics or {}
        err_tag = f" err_info={','.join(err_info[:2])}" if err_info else ""
        from frostbyte.prompt_improve import append_prompt_improve_log, summarize_rejection_meta

        rej_meta = summarize_rejection_meta(res.rejected_items)
        rej_meta_tag = (
            " rej_meta=" + ",".join(f"{r['field']}:{r['reason']}" for r in rej_meta[:6])
            if rej_meta
            else ""
        )
        cwd_tag = f" cwd={Path(effective_cwd).name}" if effective_cwd else " cwd=none"
        logged_pi_model = pi_model if res.helper_used else "fast-path-ast"
        self._debug_req(
            method,
            host,
            path,
            f"PROMPT-IMPROVE mode={mode} status={res.status} model={logged_pi_model} "
            f"helper={res.helper_used} pt={m.get('prompt_tokens', 0)} ot={m.get('output_tokens', 0)} "
            f"ms={m.get('latency_ms', 0)} acc={m.get('accepted', 0)} rej={m.get('rejected', 0)}{cwd_tag}{rej_meta_tag}{err_tag}",
        )
        br = res.briefing if isinstance(res.briefing, dict) else {}
        append_prompt_improve_log(
            self._mitm_dir / "prompt_improve_log.jsonl",
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "mode": mode,
                "status": res.status,
                "action": res.action,
                "evidence_mode": res.evidence_mode,
                "cwd": str(effective_cwd or ""),
                "model": logged_pi_model,
                "helper_used": bool(res.helper_used),
                "prompt_tokens": int(m.get("prompt_tokens") or 0),
                "output_tokens": int(m.get("output_tokens") or 0),
                "latency_ms": int(m.get("latency_ms") or 0),
                "accepted": int(m.get("accepted") or 0),
                "rejected": int(m.get("rejected") or 0),
                "rejected_meta": rej_meta,
                "err_info": list(err_info[:2]),
                "briefing_source": str(br.get("source") or m.get("briefing_source") or "none"),
                "briefing_targets": len(br.get("targets") or []),
                "briefing_tests": len(br.get("tests") or []),
                "briefing_ms": int(br.get("latency_ms") or m.get("briefing_ms") or 0),
                "scout_used": list(br.get("scout_terms_used") or []),
                "scout_dropped": list(br.get("scout_terms_dropped") or []),
                "briefing": {
                    "source": str(br.get("source") or "none"),
                    "targets": list(br.get("targets") or [])[:4],
                    "tests": list(br.get("tests") or [])[:3],
                    "verify_cmd": str(br.get("verify_cmd") or ""),
                    "invariants": list(br.get("invariants") or [])[:2],
                    "scout_terms_used": list(br.get("scout_terms_used") or []),
                    "scout_terms_dropped": list(br.get("scout_terms_dropped") or []),
                },
                "original": res.original,
                "improved": res.improved,
                "typo_warnings": list(res.typo_warnings or []),
                "stale_warnings": list(res.stale_warnings or []),
            },
        )
        if res.status == "fallback":
            _cooldown = 900.0 if any(c in (401, 403) for c in err_codes) else 300.0
            pi_backoff_map[scope] = _pi_now + _cooldown
            cache[cache_key] = ""
            self._save_prompt_improve_cache(cache)
            return reapplied_any

        block = f"\n\n{PROMPT_IMPROVE_MARKER}\n{res.improved}\n[/{PROMPT_IMPROVE_MARKER.strip('[]')}]"
        cache[cache_key] = block
        self._save_prompt_improve_cache(cache)
        target_msg["parts"].append({"text": block})
        return True

    def _call_slot_fill_helper(
        self,
        prompt: str,
        *,
        upstream_url: str,
        headers: Mapping[str, str],
        wrapper_template: dict[str, Any] | None,
        model: str,
        timeout_sec: float = 10.0,
    ) -> dict[str, Any]:
        """Call same-host helper endpoint inline for structured JSON slot-fill.

        Never captures, stores, logs, or reuses authentication headers.
        Raises on transport/parse failure so caller fails open.
        """
        url = upstream_url.replace(":streamGenerateContent", ":generateContent").split("?")[0]
        gen_cfg: dict[str, Any] = {
            "maxOutputTokens": 512,
            "responseMimeType": "application/json",
        }
        model_low = model.lower()
        if "2.5" in model_low or "2-5" in model_low:
            gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
        elif "3." in model_low or "3-" in model_low or "gemini-3" in model_low:
            gen_cfg["thinkingConfig"] = {"thinkingLevel": "LOW"}
        inner_req = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": gen_cfg,
        }
        if wrapper_template is not None:
            # Never copy full request fields (contents/tools/systemInstruction) into helper payload.
            # Keep only lightweight outer CloudCode envelope keys so payload stays small (~2-4 KB).
            _env_allow = {"project", "userAgent", "requestType", "sessionId"}
            payload = {k: v for k, v in wrapper_template.items() if k in _env_allow}
            payload["model"] = model
            payload["request"] = inner_req
            payload["requestId"] = f"slotfill-{uuid.uuid4()}"
        else:
            payload = dict(inner_req)
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_hdrs = {
            k: v
            for k, v in headers.items()
            if k.lower() not in {"content-length", "host", "accept-encoding", "connection"}
        }
        req_hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=req_hdrs, method="POST")
        # Bypass local MITM proxy env vars just like _call_llm_compact / _call_model_reply_condense /
        # _call_tool_desc_condense so helper calls never loop back through this proxy.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        parsed_url = urllib.parse.urlparse(url)
        t0 = time.monotonic()
        try:
            with opener.open(req, timeout=timeout_sec) as resp:
                resp_bytes = resp.read()
                status_code = int(getattr(resp, "status", 200) or 200)
        except urllib.error.HTTPError as he:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            self._record_usage({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "host": parsed_url.netloc,
                "path": parsed_url.path,
                "model": model,
                "is_helper": True,
                "is_checkpoint": False,
                "status_code": int(getattr(he, "code", 0) or 0),
                "elapsed_ms": elapsed_ms,
                "messages": 1,
                "turn_kind": "slot_fill",
                "budget_shaped": False,
                "shaping_reason": "",
                "thinking_budget_req": None,
                "thinking_level_req": (gen_cfg.get("thinkingConfig") or {}).get("thinkingLevel") if isinstance(gen_cfg.get("thinkingConfig"), dict) else None,
                "max_output_tokens_req": gen_cfg["maxOutputTokens"],
                "mitm_rewritten": False,
                "compacted": False,
                "compact_boundary": 0,
                "stripped_count": 0,
                "stripped_chars": 0,
                "thought_signature_chars": 0,
                "thought_signature_count": 0,
                "context_config_hash": "",
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "candidates_tokens": 0,
                "thoughts_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "finish_reason": "",
                "has_function_call": False,
                "has_thought_parts": False,
                "response_bytes": 0,
                "req_bytes": len(data),
            })
            raise
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        raw_resp = json.loads(resp_bytes.decode("utf-8"))
        resp_obj = raw_resp.get("response") if isinstance(raw_resp.get("response"), dict) else raw_resp
        cands = resp_obj.get("candidates") or []
        parts = (cands[0].get("content") or {}).get("parts") or [] if cands else []
        text = "\n".join(
            p.get("text", "")
            for p in parts
            if isinstance(p, dict) and isinstance(p.get("text"), str) and not p.get("thought")
        ).strip()
        um = resp_obj.get("usageMetadata") if isinstance(resp_obj.get("usageMetadata"), dict) else {}
        p_tok = int(um.get("promptTokenCount") or 0)
        o_tok = int(um.get("candidatesTokenCount") or 0)
        th_tok = int(um.get("thoughtsTokenCount") or 0)
        self._record_usage({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "host": parsed_url.netloc,
            "path": parsed_url.path,
            "model": str(resp_obj.get("modelVersion") or model),
            "is_helper": True,
            "is_checkpoint": False,
            "status_code": status_code,
            "elapsed_ms": elapsed_ms,
            "messages": 1,
            "turn_kind": "slot_fill",
            "budget_shaped": False,
            "shaping_reason": "",
            "thinking_budget_req": None,
            "thinking_level_req": (gen_cfg.get("thinkingConfig") or {}).get("thinkingLevel") if isinstance(gen_cfg.get("thinkingConfig"), dict) else None,
            "max_output_tokens_req": gen_cfg["maxOutputTokens"],
            "mitm_rewritten": False,
            "compacted": False,
            "compact_boundary": 0,
            "stripped_count": 0,
            "stripped_chars": 0,
            "thought_signature_chars": 0,
            "thought_signature_count": 0,
            "context_config_hash": "",
            "prompt_tokens": p_tok,
            "cached_tokens": int(um.get("cachedContentTokenCount") or 0),
            "candidates_tokens": o_tok,
            "thoughts_tokens": th_tok,
            "output_tokens": o_tok + th_tok,
            "total_tokens": int(um.get("totalTokenCount") or (p_tok + o_tok + th_tok)),
            "finish_reason": str((cands[0].get("finishReason") or "") if cands else ""),
            "has_function_call": False,
            "has_thought_parts": False,
            "response_bytes": len(resp_bytes),
            "req_bytes": len(data),
        })
        return {
            "text": text,
            "prompt_tokens": p_tok,
            "output_tokens": o_tok,
            "latency_ms": elapsed_ms,
        }

    def _get_context_store(self) -> ContextStore:
        store = getattr(self, "_context_store", None)
        if store is None:
            store = ContextStore(self._mitm_dir.parent / "context.db")
            self._context_store = store
        return store

    def _append_jsonl(self, path: Path, entry: dict) -> None:
        _state_append_jsonl(path, entry)

    def _record(self, entry: dict) -> None:
        self._append_jsonl(self.ledger_path, entry)

    def _record_codex_chain_helper_usage(self, model: str, usage: dict[str, int]) -> None:
        in_tok = int(usage.get("input_tokens") or 0)
        out_tok = int(usage.get("output_tokens") or 0)
        if in_tok <= 0 and out_tok <= 0:
            return
        self._record_usage({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "host": "chatgpt.com",
            "path": "/backend-api/codex/responses",
            "model": model,
            "is_helper": True,
            "is_checkpoint": False,
            "status_code": 200,
            "elapsed_ms": 0,
            "messages": 1,
            "turn_kind": "codex_chain_compact",
            "budget_shaped": False,
            "shaping_reason": "",
            "thinking_budget_req": None,
            "thinking_level_req": None,
            "max_output_tokens_req": None,
            "mitm_rewritten": False,
            "compacted": False,
            "compact_boundary": 0,
            "stripped_count": 0,
            "stripped_chars": 0,
            "thought_signature_chars": 0,
            "thought_signature_count": 0,
            "context_config_hash": "",
            "prompt_tokens": in_tok,
            "cached_tokens": 0,
            "candidates_tokens": out_tok,
            "thoughts_tokens": 0,
            "output_tokens": out_tok,
            "total_tokens": in_tok + out_tok,
            "finish_reason": "stop",
            "has_function_call": False,
            "has_thought_parts": False,
            "response_bytes": 0,
        })

    def _record_usage(self, entry: dict) -> None:
        self._append_jsonl(self.usage_path, entry)

    def _maybe_trigger_collab_watchdog(self, entry: dict[str, Any]) -> None:
        """Update Shared Blackboard streaks and trigger async Reviewer consult/peer-check/review."""
        try:
            if not isinstance(entry, dict) or entry.get("is_helper") or entry.get("is_checkpoint"):
                return
            sid = str(entry.get("collab_session_id") or entry.get("session_id") or "").strip()
            if not sid:
                return
            from . import collab_blackboard, smart_router

            collab_dir = None if (os.environ.get("FROSTBYTE_COLLAB_DIR") or "").strip() else (self._mitm_dir.parent / "collab")

            th_tok = int(entry.get("thoughts_tokens") or 0)
            out_tok = int(entry.get("output_tokens") or 0)
            has_fc = bool(entry.get("has_function_call"))
            turn_kind = str(entry.get("turn_kind") or "")
            # Productive tool-calling turns naturally emit short functionCall payloads
            # (small candidates_tokens), making th_tok/out_tok >= 0.65 even on normal turns.
            # Only flag high_thoughts on productive tool turns when thinking is genuinely excessive.
            if has_fc and turn_kind != "tool_error":
                high_th = th_tok >= 2500
            else:
                high_th = th_tok >= 1500 or (out_tok > 0 and th_tok >= 600 and (th_tok / out_tok) >= 0.65)
            sig = collab_blackboard.record_telemetry_signal(
                sid,
                turn_kind=turn_kind,
                high_thoughts=high_th,
                is_helper=False,
                base_dir=collab_dir,
            )
            _enabled, policy = smart_router.auto_route_policy()
            if not _enabled or policy not in ("smart", "aggressive"):
                return
            self._refresh_shaping_config()
            if (
                not getattr(self, "bg_verifier_enabled", True)
                and collab_blackboard.architecture_mode() != "collaboration"
            ):
                return

            board = collab_blackboard.load_blackboard(sid, base_dir=collab_dir)
            eff_ws_raw = str(board.get("workspace_cwd") or "").strip()
            if sig.get("can_consult"):
                consult_prompt = smart_router.build_stuck_consult_prompt(
                    stuck_reason=str(sig.get("stuck_reason") or "stuck_loop"),
                    recent_usage=[entry],
                    last_user_text=str(board.get("goal_summary") or ""),
                    error_excerpt=str(board.get("last_error_excerpt") or ""),
                )
                collab_blackboard.update_blackboard(
                    sid,
                    {
                        "last_consult_at": time.time(),
                        "consult_count": int(board.get("consult_count") or 0) + 1,
                    },
                    base_dir=collab_dir,
                )
                consult_job: dict[str, Any] = {
                    "session_key": sid,
                    "purpose": "consult",
                    "prompt": consult_prompt,
                    "max_hops": 5,
                    "timeout": 75,
                    "collab_dir": str(collab_dir) if collab_dir else None,
                    "mitm_dir": str(self._mitm_dir),
                }
                if eff_ws_raw:
                    consult_job["cwd"] = eff_ws_raw
                smart_router.trigger_collab_job_thread(consult_job)
                return

            # Live 3-Engineer Tek-Tokan: periodic mid-task peer check every 3 routine_tool turns
            now_ts = time.time()
            ws_raw = eff_ws_raw
            ws_path = Path(ws_raw) if ws_raw else None
            turn_kind_now = str(entry.get("turn_kind") or "")
            tools_turns = int(sig.get("tools_turn_count") or 0)
            last_pc_turn = int(sig.get("last_peer_check_turn") or 0)
            last_pc_at = float(sig.get("last_peer_check_at") or 0.0)
            if (
                str(board.get("last_route") or "") == "tools"
                and turn_kind_now == "routine_tool"
                and entry.get("has_function_call")
                and (tools_turns - last_pc_turn) >= 3
                and (now_ts - last_pc_at) >= 25.0
                and (now_ts - float(board.get("last_review_at") or 0.0)) >= 25.0
                and ws_path
                and ws_path.is_dir()
            ):
                prio_files = [str(p) for p in (board.get("modified_files") or []) if str(p).strip()]
                diff_block, diff_files = smart_router.pack_git_diff_context(
                    cwd=ws_path,
                    max_bytes=3072,
                    priority_files=prio_files,
                    include_last_commit=False,
                )
                pc_diff_hash = smart_router.compute_git_diff_hash(ws_path) if (diff_block or diff_files) else ""
                if (diff_block or diff_files) and not pc_diff_hash:
                    pc_diff_hash = hashlib.sha1(
                        f"{diff_block}|{'|'.join(diff_files)}".encode("utf-8", errors="replace")
                    ).hexdigest()[:16]
                prev_pc_hash = str(board.get("last_peer_check_diff_hash") or "")
                prev_rev_hash = str(board.get("last_review_diff_hash") or "")
                baseline_hash = str(board.get("baseline_diff_hash") or "")
                no_turn_edits = bool(pc_diff_hash and baseline_hash and pc_diff_hash == baseline_hash and not prio_files)
                eff_diff_block = "" if no_turn_edits else diff_block
                eff_diff_files = [] if no_turn_edits else (diff_files or prio_files)
                diff_changed = bool(
                    (not no_turn_edits)
                    and pc_diff_hash
                    and not collab_blackboard.is_diff_approved(board, pc_diff_hash)
                    and pc_diff_hash != prev_pc_hash
                    and pc_diff_hash != prev_rev_hash
                )
                # Periodic drift check is expensive (a full flash-lite call each time):
                # every 10 tool turns instead of 5 halves the calls; real edits still
                # trigger the diff-based check immediately.
                need_periodic_helper = (tools_turns - last_pc_turn) >= 10
                if diff_changed or need_periodic_helper:
                    test_info = board.get("last_test_summary") if isinstance(board.get("last_test_summary"), dict) else {}
                    test_ev = f"{test_info.get('command') or ''} ({test_info.get('summary') or ''})".strip()
                    collab_blackboard.update_blackboard(
                        sid,
                        {
                            "last_peer_check_at": now_ts,
                            "last_peer_check_turn": tools_turns,
                            "last_peer_check_diff_hash": pc_diff_hash or prev_pc_hash,
                            "consult_count": int(board.get("consult_count") or 0) + 1,
                        },
                        base_dir=collab_dir,
                    )
                    if not os.environ.get("PYTEST_CURRENT_TEST"):
                        t_hlp = threading.Thread(
                            target=smart_router.run_mid_task_helper_check,
                            kwargs={
                                "session_key": sid,
                                "primary_goal": str(board.get("primary_goal") or board.get("goal_summary") or ""),
                                "current_step": str(board.get("last_user_step") or board.get("goal_summary") or ""),
                                "diff_text": eff_diff_block,
                                "changed_files": eff_diff_files,
                                "test_summary": test_ev,
                                "error_excerpt": str(board.get("last_error_excerpt") or ""),
                                "tools_turn_count": tools_turns,
                                "mitm_dir": self._mitm_dir,
                                "collab_dir": collab_dir,
                            },
                            daemon=True,
                        )
                        t_hlp.start()
                    if diff_changed and (diff_block or diff_files) and smart_router.is_post_fix_review_running(board):
                        # Stage-2 review is running: skip the advisory mid-check
                        # so the two reviewer turns do not pile up. The
                        # Helper-native mid-check above still ran.
                        pass
                    elif diff_changed and (diff_block or diff_files):
                        mid_prompt = smart_router.build_mid_task_check_prompt(
                            diff_block,
                            last_user_text=str(board.get("goal_summary") or ""),
                            changed_files=diff_files,
                            tools_turn_count=tools_turns,
                            sanctioned_scope=(
                                f"{(board.get('expansion_active') or {}).get('title') or ''} "
                                f"{', '.join((board.get('expansion_active') or {}).get('files') or [])}"
                            ).strip() if isinstance(board.get("expansion_active"), dict) else "",
                        )
                        smart_router.trigger_collab_job_thread(
                            {
                                "session_key": sid,
                                "purpose": "mid_task_check",
                                "prompt": mid_prompt,
                                "max_hops": 2,
                                "timeout": 45,
                                "collab_dir": str(collab_dir) if collab_dir else None,
                                "mitm_dir": str(self._mitm_dir),
                                "cwd": str(ws_path),
                            }
                        )

            # Stage-2 Proactive Post-Fix Review: once a tools turn finishes cleanly with a new git diff
            fin = str(entry.get("finish_reason") or "").upper()
            if (
                not entry.get("has_function_call")
                and fin == "STOP"
                and (str(board.get("last_route") or "") == "tools" or bool(board.get("requires_post_review")))
            ):
                diff_hash = smart_router.compute_git_diff_hash(ws_path) if (ws_path and ws_path.is_dir()) else ""
                base_hash = str(board.get("baseline_diff_hash") or "")
                prev_rev_hash = str(board.get("last_review_diff_hash") or "")
                approved_hash = str(board.get("approved_diff_hash") or "")
                rev_rounds = int(board.get("review_round") or 0)
                triggered_rev = False
                if (
                    ws_path
                    and ws_path.is_dir()
                    and rev_rounds < 2
                    and diff_hash
                    and diff_hash != base_hash
                    and diff_hash != prev_rev_hash
                    and diff_hash != approved_hash
                ):
                    prio_rev = [str(p) for p in (board.get("modified_files") or []) if str(p).strip()]
                    diff_block, diff_files = smart_router.pack_git_diff_context(
                        cwd=ws_path,
                        max_bytes=10240,
                        priority_files=prio_rev,
                    )
                    if diff_block and collab_blackboard.try_claim_post_fix_review(
                        sid,
                        diff_hash=diff_hash,
                        cooldown_sec=0.0,
                        ignore_cooldown=True,
                        files_changed=diff_files,
                        base_dir=collab_dir,
                    ):
                        triggered_rev = True
                        test_info = board.get("last_test_summary") if isinstance(board.get("last_test_summary"), dict) else {}
                        test_cmd = str(test_info.get("command") or "")
                        test_status = str(test_info.get("summary") or "").strip()
                        test_ev = f"{test_cmd} ({test_status})" if (test_cmd and test_status) else test_cmd
                        rev_prompt = smart_router.build_post_fix_review_prompt(
                            diff_block,
                            last_user_text=str(board.get("goal_summary") or ""),
                            changed_files=diff_files,
                            test_summary=test_ev,
                            test_verified=bool(test_info.get("verified")),
                            error_excerpt=str(board.get("last_error_excerpt") or ""),
                            agreed_contract=board.get("debate_agreed_contract") or [],
                        )
                        smart_router.trigger_collab_job_thread(
                            {
                                "session_key": sid,
                                "purpose": "post_fix_review",
                                "prompt": rev_prompt,
                                "diff_hash": diff_hash,
                                "max_hops": 5,
                                "timeout": 110,
                                "collab_dir": str(collab_dir) if collab_dir else None,
                                "mitm_dir": str(self._mitm_dir),
                                "cwd": str(ws_path),
                            }
                        )
                if not triggered_rev:
                    goal_now = str(board.get("goal_summary") or "")[:160]
                    lex = board.get("last_exec_summary") if isinstance(board.get("last_exec_summary"), dict) else {}
                    prev_lex_hash = str(lex.get("diff_hash") or "")
                    if (diff_hash and diff_hash != prev_lex_hash) or (goal_now and lex.get("goal") != goal_now):
                        ws_telem = (
                            smart_router.collect_workspace_telemetry(ws_path)
                            if (ws_path and ws_path.is_dir())
                            else {}
                        )
                        mod_files = [str(f) for f in (ws_telem.get("git_modified_files") or []) if str(f).strip()][:8]
                        collab_blackboard.update_blackboard(
                            sid,
                            {
                                "last_exec_summary": {
                                    "goal": goal_now or str(lex.get("goal") or ""),
                                    "files_changed": mod_files,
                                    "diff_hash": diff_hash,
                                    "review_triggered": bool(diff_hash and prev_rev_hash and prev_rev_hash == diff_hash),
                                    "updated_at_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                }
                            },
                            base_dir=collab_dir,
                        )
            elif (
                entry.get("has_function_call")
                and str(board.get("last_route") or "") == "tools"
                and ws_path
                and ws_path.is_dir()
            ):
                mid_hash = smart_router.compute_git_diff_hash(ws_path)
                lex = board.get("last_exec_summary") if isinstance(board.get("last_exec_summary"), dict) else {}
                if mid_hash and mid_hash != str(lex.get("diff_hash") or ""):
                    ws_telem = smart_router.collect_workspace_telemetry(ws_path)
                    mod_files = [str(f) for f in (ws_telem.get("git_modified_files") or []) if str(f).strip()][:8]
                    still_approved = bool(board.get("approved_diff_hash") == mid_hash and board.get("consensus") == "approved")
                    upd_mid: dict[str, Any] = {
                        "last_exec_summary": {
                            "goal": str(board.get("goal_summary") or "")[:160],
                            "files_changed": mod_files,
                            "diff_hash": mid_hash,
                            "review_triggered": False,
                            "verdict": "approved" if still_approved else "pending",
                            "updated_at_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        }
                    }
                    if not still_approved and str(board.get("consensus") or "") == "approved":
                        upd_mid["consensus"] = "pending"
                        upd_mid["approved_diff_hash"] = ""
                        upd_mid["review_round"] = 0
                    collab_blackboard.update_blackboard(sid, upd_mid, base_dir=collab_dir)
        except Exception:
            pass

    def _load_session_activity(self) -> dict[tuple[str, ...], float]:
        out: dict[tuple[str, ...], float] = {}
        raw = _state_read_json_dict(self._session_activity_path)
        if raw is None:
            return out
        for k_raw, ts in raw.items():
            if not isinstance(ts, (int, float)):
                continue
            try:
                parsed = json.loads(k_raw)
                if isinstance(parsed, list) and all(isinstance(x, str) for x in parsed):
                    out[tuple(parsed)] = float(ts)
            except Exception:
                continue
        return out

    def _save_session_activity(self) -> None:
        try:
            items = sorted(self._last_session_response_wall.items(), key=lambda kv: kv[1], reverse=True)[:128]
            payload = {json.dumps(list(k), ensure_ascii=False): v for k, v in items}
            _state_atomic_write_json(self._session_activity_path, payload, separators=(",", ":"))
        except OSError:
            pass

    def _load_codex_resp_map(self) -> OrderedDict[str, str]:
        out: OrderedDict[str, str] = OrderedDict()
        raw = _state_read_json_dict(self._codex_resp_map_path)
        if raw is None:
            return out
        for k, v in raw.items():
            if isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip():
                out[k.strip()] = v.strip()
        while len(out) > 1024:
            out.popitem(last=False)
        return out

    def _save_codex_resp_map(self) -> None:
        try:
            payload = dict(list(self._codex_resp_to_session.items())[-1024:])
            _state_atomic_write_json(self._codex_resp_map_path, payload, separators=(",", ":"))
        except OSError:
            pass

    def _load_session_cache_tracks(self) -> dict[str, OrderedDict[str, dict[str, Any]]]:
        out: dict[str, OrderedDict[str, dict[str, Any]]] = {}
        raw = _state_read_json_dict(self._cache_tracks_path)
        if raw is None:
            return out
        for skey, tracks_raw in raw.items():
            if not isinstance(skey, str) or not skey or not isinstance(tracks_raw, dict):
                continue
            od: OrderedDict[str, dict[str, Any]] = OrderedDict()
            for lane_root, snap in tracks_raw.items():
                if isinstance(lane_root, str) and isinstance(snap, dict):
                    od[lane_root] = snap
            while len(od) > 16:
                od.popitem(last=False)
            if od:
                out[skey] = od
                self._session_cache_snap[skey] = od[next(reversed(od))]
        return out

    def _save_session_cache_tracks(self) -> None:
        try:
            payload: dict[str, dict[str, Any]] = {}
            for skey in list(self._session_cache_snap.keys())[-32:]:
                tracks = self._session_cache_tracks.get(skey)
                if tracks:
                    payload[skey] = dict(list(tracks.items())[-8:])
            _state_atomic_write_json(self._cache_tracks_path, payload, separators=(",", ":"))
        except OSError:
            pass

    def _record_codex_resp_session(self, resp_id: str, pin_key: str) -> None:
        rid = resp_id.strip()
        pkey = pin_key.strip()
        if not rid or not pkey:
            return
        self._codex_resp_to_session[rid] = pkey
        self._codex_resp_to_session.move_to_end(rid)
        while len(self._codex_resp_to_session) > 1024:
            self._codex_resp_to_session.popitem(last=False)
        self._save_codex_resp_map()

    async def _maybe_short_circuit_reviewer_answer(
        self,
        *,
        host: str,
        path: str,
        pretty_url: str,
        contents: list[Any],
        model_name: str,
        collab_sid: str,
    ) -> dict[str, Any] | None:
        """Present a hook-injected Reviewer ANSWER READY without upstream tokens."""
        if not self.mitm_short_circuit:
            return None
        path_lower = path.lower()
        if ":generatecontent" not in path_lower and ":streamgeneratecontent" not in path_lower:
            return None
        trailing = _extract_trailing_user_text(contents)
        if not trailing:
            return None
        ready_m = _REVIEWER_READY_RE.search(trailing)
        if not ready_m:
            return None
        badge = ready_m.group(1).strip() or "gemini-3-flash"
        ans = ready_m.group(2).strip()
        if not ans or "NEEDS_LOCAL_TOOLS:" in ans:
            return None
        out_text = f"[Senior Reviewer · {badge}]\n\n{ans}"
        self._record_usage(
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "host": host,
                "path": path.split("?")[0],
                "model": "frostbyte-reviewer",
                "is_helper": False,
                "is_checkpoint": False,
                "status_code": 200,
                "elapsed_ms": 0.0,
                "session_id": collab_sid,
                "collab_session_id": collab_sid,
                "messages": len(contents),
                "turn_kind": "reviewer_short_circuit",
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "candidates_tokens": 0,
                "thoughts_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
            }
        )
        self._debug_req("POST", host, path, f"REVIEWER-SHORT-CIRCUIT ready model={badge} (0 upstream tokens)")
        return _build_cloudcode_short_circuit_response(out_text, path=path, pretty_url=pretty_url)

    def _resolve_session_key(
        self,
        *,
        wrapper: dict[str, Any],
        contents: list[Any],
        codex_meta: dict[str, Any] | None,
        headers: Mapping[str, str],
        model_name: str,
        context_config_hash: str,
        is_helper: bool,
        is_checkpoint: bool,
    ) -> tuple[tuple[str, ...] | None, str]:
        """Resolve stable ``(session_key, pin_key)`` across Gemini & Codex (incremental + reconnect)."""
        if is_helper or is_checkpoint:
            return None, ""
        if codex_meta is not None:
            thread_key = str(codex_meta.get("thread_key") or "").strip()
            if not thread_key:
                for hdr in ("x-codex-session-id", "x-session-id", "session-id", "conversation-id"):
                    hv = _header_get(headers, hdr).strip()
                    if hv:
                        thread_key = hv
                        break
            prev_id = str(codex_meta.get("previous_response_id") or "").strip()
            if thread_key:
                pin_key = f"codex:{thread_key}"
            elif prev_id and prev_id in self._codex_resp_to_session:
                pin_key = self._codex_resp_to_session[prev_id]
            elif prev_id:
                pin_key = f"codex:prev:{prev_id}"
            else:
                raw_pin = extract_session_pin_key(wrapper, contents)
                pin_key = f"codex:{raw_pin}" if raw_pin else ""
            skey: tuple[str, ...] = (pin_key, model_name) if pin_key else ("codex", model_name, context_config_hash)
            return skey, pin_key

        conv_pin_key = extract_session_pin_key(wrapper, contents)
        skey = (
            (conv_pin_key, model_name, context_config_hash)
            if conv_pin_key
            else (model_name, context_config_hash)
        )
        return skey, conv_pin_key

    def _session_pin_idle_sec(self, pin_key: str) -> float | None:
        """Return minimum elapsed idle seconds across active tracks for ``pin_key``."""
        if not pin_key:
            return None
        now_mono = time.monotonic()
        best_mono: float | None = None
        for sk, ts in self._last_session_response_ts.items():
            if not isinstance(sk, tuple) or not sk or sk[0] != pin_key:
                continue
            idle = max(0.0, now_mono - float(ts))
            if best_mono is None or idle < best_mono:
                best_mono = idle
        if best_mono is not None:
            return best_mono
        now_wall = time.time()
        best_wall: float | None = None
        for sk, ts in self._last_session_response_wall.items():
            if not isinstance(sk, tuple) or not sk or sk[0] != pin_key:
                continue
            idle = max(0.0, now_wall - float(ts))
            if best_wall is None or idle < best_wall:
                best_wall = idle
        return best_wall

    def _record_codex_prewarm_resp(self, response_id: str) -> None:
        rid = (response_id or "").strip()
        if not rid:
            return
        self._codex_prewarm_response_ids[rid] = time.monotonic()
        self._codex_prewarm_response_ids.move_to_end(rid)
        while len(self._codex_prewarm_response_ids) > 512:
            self._codex_prewarm_response_ids.popitem(last=False)

    @staticmethod
    def _extract_response_id(*, raw_text: str | None, raw_content: bytes | None) -> str:
        text = raw_text
        if text is None and raw_content:
            try:
                text = raw_content.decode("utf-8", errors="replace")
            except Exception:
                return ""
        if not text:
            return ""
        s = text.lstrip()
        if not s.startswith("{"):
            return ""
        try:
            obj = json.loads(s)
        except ValueError:
            return ""
        if not isinstance(obj, dict):
            return ""
        resp_obj = obj.get("response") if isinstance(obj.get("response"), dict) else obj
        rid = resp_obj.get("id")
        return rid.strip() if isinstance(rid, str) and rid.strip() else ""

    def _log_debug(self, msg: str) -> None:
        try:
            dbg = self._mitm_dir / "debug.jsonl"
            dbg.parent.mkdir(parents=True, exist_ok=True)
            if self._debug_write_count % 64 == 0:
                _rotate_log_if_oversized(dbg, _DEBUG_LOG_MAX_BYTES)
            self._debug_write_count += 1
            with dbg.open("a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
        except OSError:
            pass

    def _debug_req(self, method: str, host: str, path: str, msg: str) -> None:
        self._log_debug(f"{method} {host}{path.split('?')[0][:60]} :: {msg}")

    def log_seen_path(self, method: str, host: str, path: str) -> None:
        """Log unique (method, host, path) once per process with size-based rotation."""
        clean_path = path.split("?")[0]
        key = (method, host, clean_path)
        if key in self._seen_paths_cache:
            self._seen_paths_cache.move_to_end(key)
            return
        self._seen_paths_cache[key] = None
        while len(self._seen_paths_cache) > 2048:
            self._seen_paths_cache.popitem(last=False)
        try:
            seen = self._mitm_dir / "seen_paths.jsonl"
            seen.parent.mkdir(parents=True, exist_ok=True)
            if self._seen_paths_write_count % 64 == 0:
                _rotate_log_if_oversized(seen, _SEEN_PATHS_LOG_MAX_BYTES)
            self._seen_paths_write_count += 1
            with seen.open("a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%H:%M:%S')} {method} {host}{clean_path}\n")
        except OSError:
            pass

    def should_stream_response(
        self, req_meta: dict[str, Any] | None, headers: Mapping[str, str]
    ) -> SSEUsageCollector | None:
        if not isinstance(req_meta, dict):
            return None
        ctype = _header_get(headers, "content-type").lower()
        cenc = _header_get(headers, "content-encoding")
        if "text/event-stream" in ctype or "streamgeneratecontent" in req_meta["path"].lower():
            return SSEUsageCollector(content_encoding=cenc)
        return None

    def _capture_quota_auth(
        self,
        *,
        host: str,
        headers: dict[str, Any],
        path: str,
        raw_text: str,
    ) -> None:
        auth_hdr = _header_get(headers, "authorization")
        if not auth_hdr:
            return
        clean_path = path.split("?")[0]
        path_lower = clean_path.lower()
        ep_key = ""
        if "retrieveuserquotasummary" in path_lower:
            ep_key = "retrieveUserQuotaSummary"
        elif "fetchavailablemodels" in path_lower:
            ep_key = "fetchAvailableModels"
        elif ":generatecontent" in path_lower or ":streamgeneratecontent" in path_lower:
            ep_key = "generateContent"
            clean_path = clean_path.replace(":streamGenerateContent", ":generateContent")
        else:
            # Do not let UI/telemetry/NUX endpoints (e.g. cascadeNuxes) overwrite LLM User-Agent/auth
            return
        project = ""
        if raw_text and raw_text.lstrip().startswith("{"):
            try:
                parsed = json.loads(raw_text)
                if isinstance(parsed, dict) and isinstance(parsed.get("project"), str):
                    project = parsed["project"].strip()
            except ValueError:
                pass
        ua = _header_get(headers, "user-agent")
        xgac = _header_get(headers, "x-goog-api-client")
        is_hub_ua = "aidev_client" in ua.lower() or "antigravity/hub" in ua.lower()
        if ep_key != "generateContent" and ua and not is_hub_ua:
            # Preserve existing hub User-Agent from poisoning by non-hub quota/telemetry clients
            ua = ""
            xgac = ""
        cache_key = (host, auth_hdr, project, f"{ep_key}:{clean_path}", ua)
        if cache_key == self._quota_auth_cache_key:
            return
        patch: dict[str, Any] = {
            "host": host,
            "authorization": auth_hdr,
            "endpoints": {ep_key: clean_path},
        }
        if project:
            patch["project"] = project
        if ua:
            patch["user_agent"] = ua
        if xgac:
            patch["x_goog_api_client"] = xgac
        save_quota_auth(self._mitm_dir, patch)
        self._quota_auth_cache_key = cache_key

    def _capture_codex_quota_auth(
        self,
        *,
        host: str,
        headers: dict[str, Any],
        path: str,
    ) -> None:
        auth_hdr = _header_get(headers, "authorization")
        cookie_hdr = _header_get(headers, "cookie")
        if not auth_hdr and not cookie_hdr:
            return
        clean_path = path.split("?")[0]
        path_lower = clean_path.lower()
        ep_key = ""
        if "wham/usage" in path_lower:
            ep_key = "wham_usage"
        elif "wham/accounts/check" in path_lower:
            ep_key = "wham_accounts"
        acct_id = _header_get(headers, "chatgpt-account-id")
        cache_key = (host, auth_hdr, acct_id, cookie_hdr[:64], f"{ep_key}:{clean_path}" if ep_key else "")
        if cache_key == self._codex_quota_auth_cache_key:
            return
        patch: dict[str, Any] = {"host": host}
        if auth_hdr:
            patch["authorization"] = auth_hdr
        if cookie_hdr:
            patch["cookie"] = cookie_hdr
        if acct_id:
            patch["chatgpt_account_id"] = acct_id
        ua = _header_get(headers, "user-agent")
        if ua:
            patch["user_agent"] = ua
        if ep_key:
            patch["endpoints"] = {ep_key: clean_path}
        save_codex_quota_auth(self._mitm_dir, patch)
        self._codex_quota_auth_cache_key = cache_key

    def _record_codex_quota(
        self,
        *,
        method: str,
        host: str,
        path: str,
        endpoint: str,
        data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        try:
            q_upd = extract_codex_quota(endpoint, data, headers=headers)
            if not q_upd:
                return
            m_dir = self._mitm_dir
            merged_q = merge_quota_state(load_codex_quota_state(m_dir), q_upd)
            save_codex_quota_state(m_dir, merged_q)
            q5 = merged_q.get("five_hour") or {}
            q1w = merged_q.get("one_week") or {}
            tier_name = (merged_q.get("tier") or {}).get("name") or "-"
            self._debug_req(
                method,
                host,
                path,
                f"CODEX-QUOTA-CAPTURE ep={endpoint.split('/')[-1]} "
                f"5h={q5.get('remaining_pct')}% 1w={q1w.get('remaining_pct')}% "
                f"groups={len(merged_q.get('groups') or [])} models={len(merged_q.get('models') or [])} "
                f"tier={tier_name!r}",
            )
        except Exception as exc:
            self._debug_req(method, host, path, f"CODEX-QUOTA-CAPTURE err={exc}")

    async def process_request(
        self,
        *,
        host: str,
        path: str,
        method: str = "POST",
        pretty_url: str = "",
        headers: Mapping[str, str] | None = None,
        raw_text: str = "",
        raw_bytes_len: int | None = None,
    ) -> RequestOutcome:
        req_start_mono = time.monotonic()
        outcome = RequestOutcome()
        req_headers = dict(headers) if headers is not None else {}
        if host not in TARGET_HOSTS:
            return outcome
        if host in CODEX_TARGET_HOSTS:
            self._capture_codex_quota_auth(host=host, headers=req_headers, path=path)
            path_lower = path.lower()
            if any(hint in path_lower for hint in CODEX_QUOTA_PATH_HINTS):
                outcome.metadata["frostbyte_codex_quota_endpoint"] = path.split("?")[0]
                return outcome
        else:
            self._capture_quota_auth(host=host, headers=req_headers, path=path, raw_text=raw_text)
        path_lower = path.lower()
        is_cfg_path = any(hint in path_lower for hint in CONFIG_PATH_HINTS)
        is_quota_path = any(hint in path_lower for hint in QUOTA_PATH_HINTS)
        if is_cfg_path or is_quota_path:
            ep_clean = path.split("?")[0]
            outcome.metadata["frostbyte_intel_endpoint"] = ep_clean
            if is_quota_path:
                outcome.metadata["frostbyte_quota_endpoint"] = ep_clean
            if is_cfg_path:
                self._refresh_shaping_config()
                allow_native_cp = self.compactor_priority not in {"frostbyte_only", "off"}
                cp_active = allow_native_cp and (
                    self.native_checkpoint_max_tokens > 0
                    or bool(self.native_checkpoint_model)
                    or self.native_checkpoint_strip_snapshots
                )
                if cp_active or self.ambient_skill_desc_max_chars > 0:
                    outcome.metadata["frostbyte_cfg_endpoint"] = ep_clean
            return outcome
        if not any(hint in path_lower for hint in CONTENT_PATH_HINTS):
            # Fail-open sanitization for native countTokens carrying legacy BYOM synthetic signatures.
            if (
                "counttokens" in path_lower
                and ("thoughtSignature" in raw_text or "thought_signature" in raw_text)
            ):
                try:
                    from frostbyte.byom.catalog import sanitize_cloudcode_doc

                    ct_doc = json.loads(raw_text)
                    if isinstance(ct_doc, dict) and sanitize_cloudcode_doc(ct_doc):
                        outcome.rewritten_text = json.dumps(ct_doc, ensure_ascii=False, separators=(",", ":"))
                        self._debug_req(method, host, path, "BYOM-SANITIZE stripped synthetic thoughtSignature (countTokens)")
                except Exception:
                    pass
            return outcome
        codex_rules: set[str] = set()
        if host in CODEX_TARGET_HOSTS:
            strip_cfg = load_shaping_config(self._mitm_dir, defaults=self._shaping_defaults)
            codex_rules = set(strip_cfg["disabled_prompt_components"])
            if codex_rules and strip_cfg["codex_strict_strip"]:
                self._append_jsonl(self._mitm_dir / "strip_audit.jsonl", {
                    "event": STRICT_BLOCK, "surface": "websocket" if method == "WS" else "http",
                })
                outcome.short_circuit_response = {
                    "status": 403,
                    "headers": {"content-type": "application/json"},
                    "body": json.dumps({"error": {"code": STRICT_BLOCK, "message":
                        "FrostByte cannot verify enforcement across Codex host tools and retained context."}}).encode(),
                }
                return outcome
        ctype = _header_get(req_headers, "content-type")
        raw_len = raw_bytes_len if raw_bytes_len is not None else len(raw_text.encode("utf-8", errors="replace"))
        self._debug_req(method, host, path, f"matched host+path ctype={ctype!r} len={raw_len}")
        if "json" not in ctype.lower():
            if not (not ctype.strip() and raw_text.lstrip().startswith("{")):
                return outcome
        try:
            body = json.loads(raw_text)
        except (ValueError, UnicodeDecodeError) as e:
            self._debug_req(method, host, path, f"json parse failed: {e}")
            return outcome
        if not isinstance(body, dict):
            self._debug_req(method, host, path, f"body not dict: {type(body)}")
            return outcome
        byom_sanitized = False
        if (
            host not in CODEX_TARGET_HOSTS
            and ("thoughtSignature" in raw_text or "thought_signature" in raw_text)
        ):
            try:
                from frostbyte.byom.catalog import sanitize_cloudcode_doc

                if sanitize_cloudcode_doc(body):
                    byom_sanitized = True
                    self._debug_req(method, host, path, "BYOM-SANITIZE stripped synthetic thoughtSignature")
            except Exception:
                pass
        self._debug_req(method, host, path, f"body keys: {sorted(body.keys())[:15]}")
        # Antigravity/CloudCode wraps the payload under `request` (per 9router
        # src/mitm: format detection via body.request.contents); Gemini API
        # puts contents at top level; OpenAI/Codex uses Responses or Chat Completions.
        codex_protocol = detect_codex_protocol(host, path, body)
        codex_meta: dict[str, Any] | None = None
        if codex_protocol is not None:
            wrapper, codex_meta = parse_codex_request(body, codex_protocol)
        else:
            wrapper = body.get("request") if isinstance(body.get("request"), dict) else body
        contents = wrapper.get("contents")
        req_bytes = raw_len
        self._debug_req(
            method,
            host,
            path,
            f"wrapper={codex_protocol or ('request' if wrapper is not body else 'top')} "
            f"contents={type(contents).__name__} n={len(contents) if isinstance(contents, list) else '-'} bytes={req_bytes}",
        )
        if not isinstance(contents, list) or not contents:
            if codex_meta is not None and codex_rules and strip_codex_payload(body, codex_rules):
                outcome.rewritten_text = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
            elif byom_sanitized:
                outcome.rewritten_text = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
            return outcome

        self._refresh_shaping_config()
        if codex_meta is not None:
            model_forced = False
            is_checkpoint = False
            checkpoint_shaped = False
            is_helper = False
            model_name = str(wrapper.get("model") or body.get("model") or "")
            orig_body = codex_meta.get("original_body")
            codex_target = (
                orig_body["response"]
                if codex_meta.get("nested_ws_response") and isinstance(orig_body, dict) and isinstance(orig_body.get("response"), dict)
                else (orig_body if isinstance(orig_body, dict) else body)
            )
            if self._shaping_disabled_reason:
                shaping = {
                    "shaped": False,
                    "turn_kind": classify_turn_kind(contents),
                    "reason": self._shaping_disabled_reason,
                    "thinking_budget": None,
                    "thinking_level": None,
                    "max_output_tokens": None,
                }
            else:
                shaping = shape_codex_generation_config(
                    codex_target,
                    contents,
                    adaptive_thinking=False,  # Never change thinking effort across an MITM session.
                    routine_thinking_level=self.routine_thinking_level,
                    max_output_tokens_cap=self.max_output_tokens_cap,
                    host=host,
                )
                if shaping["shaped"]:
                    self._debug_req(method, host, path, f"codex budget shaped ({shaping['turn_kind']}): {shaping['reason']}")
        else:
            gen_cfg_before = inspect_generation_config(wrapper)
            cp_guard = guard_native_checkpoint_request(
                body,
                wrapper,
                contents,
                target_model=self.native_checkpoint_model or self.compact_llm_model,
                thinking_mode=self.native_checkpoint_thinking,
            )
            model_forced = bool(cp_guard["forced"])
            is_checkpoint = bool(cp_guard["is_checkpoint"])
            model_name = str(cp_guard["model"] or body.get("model") or wrapper.get("model") or "")
            gen_cfg_post_guard = inspect_generation_config(wrapper) if is_checkpoint else gen_cfg_before
            checkpoint_shaped = is_checkpoint and (
                gen_cfg_post_guard["thinking_level"] != gen_cfg_before["thinking_level"]
                or gen_cfg_post_guard["thinking_budget"] != gen_cfg_before["thinking_budget"]
            )
            idle_seconds: float | None = None
            if is_checkpoint:
                if model_forced:
                    self._debug_req(
                        method, host, path,
                        f"NATIVE-CHECKPOINT-GUARD forced model {cp_guard['orig_model']!r} -> {model_name!r}",
                    )
                elif checkpoint_shaped:
                    self._debug_req(
                        method, host, path,
                        f"NATIVE-CHECKPOINT-GUARD shaped thinking model={model_name or '-'!r} "
                        f"tl={gen_cfg_before['thinking_level']}->{gen_cfg_post_guard['thinking_level']}",
                    )
                else:
                    self._debug_req(method, host, path, f"NATIVE-CHECKPOINT-CALL model={model_name or '-'!r} (ok)")
            is_helper = is_ide_helper_turn(len(contents), model_name, gen_cfg_post_guard["thinking_level"])
            self._debug_req(
                method, host, path,
                f"model={model_name or '-'} helper={is_helper} checkpoint={is_checkpoint} gen_cfg keys={gen_cfg_before['keys']} "
                f"tb={gen_cfg_before['thinking_budget']} tl={gen_cfg_before['thinking_level']} "
                f"maxOut={gen_cfg_before['max_output_tokens']}",
            )
            if is_helper or is_checkpoint:
                if is_checkpoint and (
                    "2.5" in model_name or "2-5" in model_name or self.native_checkpoint_thinking == "off"
                ):
                    shaping = {
                        "shaped": checkpoint_shaped,
                        "turn_kind": "checkpoint",
                        "reason": (
                            f"checkpointThinking:{gen_cfg_before['thinking_level'] or 'NONE'}->"
                            f"{gen_cfg_post_guard['thinking_level'] or 'OFF'}"
                            if checkpoint_shaped
                            else ""
                        ),
                        "thinking_budget": gen_cfg_post_guard["thinking_budget"],
                        "thinking_level": gen_cfg_post_guard["thinking_level"],
                        "max_output_tokens": gen_cfg_post_guard["max_output_tokens"],
                    }
                elif self.helper_thinking_shape and not self._helper_shaping_disabled_reason:
                    shaping = shape_helper_generation_config(wrapper, model=model_name)
                    if checkpoint_shaped and not shaping["shaped"]:
                        shaping["shaped"] = True
                        shaping["reason"] = f"checkpointThinking->{gen_cfg_post_guard['thinking_level'] or 'LOW'}"
                    if shaping["shaped"]:
                        self._debug_req(method, host, path, f"{'checkpoint' if is_checkpoint else 'helper'} budget shaped ({model_name or '-'}): {shaping['reason']}")
                else:
                    shaping = {
                        "shaped": checkpoint_shaped,
                        "turn_kind": "checkpoint" if is_checkpoint else "helper",
                        "reason": self._helper_shaping_disabled_reason,
                        "thinking_budget": gen_cfg_post_guard["thinking_budget"],
                        "thinking_level": gen_cfg_post_guard["thinking_level"],
                        "max_output_tokens": gen_cfg_post_guard["max_output_tokens"],
                    }
                if is_checkpoint:
                    shaping["turn_kind"] = "checkpoint"
            elif self._shaping_disabled_reason:
                shaping = {
                    "shaped": False,
                    "turn_kind": classify_turn_kind(contents),
                    "reason": self._shaping_disabled_reason,
                    "thinking_budget": gen_cfg_before["thinking_budget"],
                    "thinking_level": gen_cfg_before["thinking_level"],
                    "max_output_tokens": gen_cfg_before["max_output_tokens"],
                }
            else:
                shaping = shape_generation_config(
                    wrapper,
                    contents,
                    adaptive_thinking=False,  # Never change thinking effort across an MITM session.
                    routine_thinking_budget=self.routine_thinking_budget,
                    routine_thinking_level=self.routine_thinking_level,
                    thinking_budget_cap=self.thinking_budget_cap,
                    max_output_tokens_cap=self.max_output_tokens_cap,
                )
                if shaping["shaped"]:
                    self._debug_req(method, host, path, f"budget shaped ({shaping['turn_kind']}): {shaping['reason']}")

        fb_sid = _extract_fb_session_id(contents)
        if not is_helper and not is_checkpoint and codex_meta is None:
            sc_resp = await self._maybe_short_circuit_reviewer_answer(
                host=host,
                path=path,
                pretty_url=pretty_url,
                contents=contents,
                model_name=model_name,
                collab_sid=fb_sid,
            )
            if sc_resp is not None:
                outcome.short_circuit_response = sc_resp
                return outcome

        strip_res: dict[str, Any] = {
            "stripped": False,
            "stripped_ids": [],
            "minified_tools": 0,
            "compacted_manifests": 0,
            "chars_removed": 0,
            "est_tokens_removed": 0,
        }
        td_pin_key = ""
        is_prewarm_req = bool(
            codex_meta is not None and (codex_meta.get("is_prewarm") or len(contents) == 0)
        )
        codex_incremental = bool(
            codex_meta
            and codex_meta.get("is_incremental")
            and not codex_meta.get("is_full_history")
            and codex_meta.get("previous_response_id") not in self._codex_prewarm_response_ids
        )
        raw_parts: dict[str, str] = {"sys_hash": "", "tools_hash": ""}
        raw_catalog: dict[str, Any] | None = None
        raw_request_cwd: str | None = None
        reloc_res: dict[str, Any] = {"relocated": False, "removed_chars": 0, "tags": []}
        codex_chain_res: dict[str, Any] = {}
        codex_chain_reset = False
        codex_cache_key_rotated = False
        out_body_override: dict[str, Any] | None = None
        eff_disabled = list(self.disabled_prompt_components)
        eff_minify = bool(self.minify_tool_schemas)
        eff_compact_manifests = bool(self.compact_manifests)
        eff_td_max = int(self.tool_desc_max_chars)
        eff_reloc = bool(self.relocate_dynamic_sys_tags)
        eff_ext_enabled = bool(self.externalize_large_responses)
        eff_ext_min_bytes = int(self.externalize_min_bytes)
        eff_ext_preserve_latest = bool(self.externalize_preserve_latest)
        if not is_helper and not is_checkpoint:
            raw_parts = hash_context_parts(wrapper)
            raw_catalog = inspect_prompt_components(wrapper, contents)
            raw_request_cwd = extract_request_workspace_cwd(wrapper, contents)
            td_pin_key = extract_session_pin_key(wrapper, contents) or "default"
            live_strip = {
                "disabled_prompt_components": list(self.disabled_prompt_components),
                "minify_tool_schemas": bool(self.minify_tool_schemas),
                "compact_manifests": bool(self.compact_manifests),
                "tool_desc_max_chars": int(self.tool_desc_max_chars),
                "relocate_dynamic_sys_tags": bool(self.relocate_dynamic_sys_tags),
                "externalize_large_responses": bool(self.externalize_large_responses),
                "externalize_min_bytes": int(self.externalize_min_bytes),
                "externalize_preserve_latest": bool(self.externalize_preserve_latest),
            }
            if self.defer_component_changes:
                pinned_strip = self._session_strip_snapshots.get(td_pin_key)
                if pinned_strip is None:
                    if len(self._session_strip_snapshots) >= 64:
                        oldest_key = next(iter(self._session_strip_snapshots))
                        self._session_strip_snapshots.pop(oldest_key, None)
                    pinned_strip = {
                        **live_strip,
                        "disabled_prompt_components": list(live_strip["disabled_prompt_components"]),
                    }
                    self._session_strip_snapshots[td_pin_key] = pinned_strip
                    self._save_strip_snapshots()
                else:
                    _backfilled = False
                    for _ek in ("externalize_large_responses", "externalize_min_bytes", "externalize_preserve_latest"):
                        if _ek not in pinned_strip:
                            pinned_strip[_ek] = live_strip[_ek]
                            _backfilled = True
                    if _backfilled:
                        self._save_strip_snapshots()
                    if pinned_strip != live_strip:
                        self._debug_req(
                            method, host, path,
                            f"STRIP-DEFERRED session={td_pin_key[:24]} kept pinned prefix config to protect cache",
                        )
                eff_disabled = list(pinned_strip["disabled_prompt_components"])
                eff_minify = bool(pinned_strip["minify_tool_schemas"])
                eff_compact_manifests = bool(pinned_strip["compact_manifests"])
                eff_td_max = int(pinned_strip["tool_desc_max_chars"])
                eff_reloc = bool(pinned_strip["relocate_dynamic_sys_tags"])
                eff_ext_enabled = bool(pinned_strip["externalize_large_responses"])
                eff_ext_min_bytes = int(pinned_strip["externalize_min_bytes"])
                eff_ext_preserve_latest = bool(pinned_strip["externalize_preserve_latest"])
            else:
                next_snap = {
                    **live_strip,
                    "disabled_prompt_components": list(live_strip["disabled_prompt_components"]),
                }
                if self._session_strip_snapshots.get(td_pin_key) != next_snap:
                    self._session_strip_snapshots[td_pin_key] = next_snap
                    self._save_strip_snapshots()
            if (
                not codex_incremental
                and (
                    eff_disabled
                    or eff_minify
                    or eff_compact_manifests
                )
                and not self._strip_disabled_reason
            ):
                td_snap = self._session_tool_desc_snapshots.get(td_pin_key)
                if td_snap is None:
                    if len(self._session_tool_desc_snapshots) >= 64:
                        self._session_tool_desc_snapshots.clear()
                    td_snap = self.tool_desc_cache.snapshot()
                    self._session_tool_desc_snapshots[td_pin_key] = td_snap
                missing_tool_descs: list[dict[str, Any]] = []
                strip_res = strip_prompt_components(
                    wrapper,
                    contents,
                    disabled_ids=eff_disabled if codex_meta is None else (),
                    minify_tool_schemas=eff_minify,
                    tool_desc_max_chars=eff_td_max,
                    compact_manifests=eff_compact_manifests,
                    tool_desc_cache=td_snap,
                    missing_tool_descs=missing_tool_descs,
                )
                if codex_meta is None and missing_tool_descs and self.model_condense_enabled:
                    self._schedule_tool_desc_summarize(
                        missing_tool_descs,
                        upstream_url=pretty_url,
                        headers=req_headers,
                        wrapper_template={k: v for k, v in body.items() if k != "request"} if wrapper is not body else None,
                    )
                if strip_res["stripped"]:
                    self.stats["prompt_strips"] += 1
                    self.stats["prompt_strip_chars_saved"] += int(strip_res["chars_removed"])
                    self._debug_req(
                        method, host, path,
                        f"PROMPT-STRIP removed={len(strip_res['stripped_ids'])} "
                        f"minified={strip_res.get('minified_tools', 0)} "
                        f"manifests={strip_res.get('compacted_manifests', 0)} "
                        f"(-{strip_res['chars_removed']} chars): {strip_res['stripped_ids'][:6]}",
                    )

            reloc_res = {"relocated": False, "removed_chars": 0, "tags": []}
            if not codex_incremental and eff_reloc and not self._strip_disabled_reason:
                reloc_res = relocate_dynamic_system_blocks(wrapper, contents, relocate_to_tail=False)
                if reloc_res["relocated"]:
                    self._debug_req(
                        method, host, path,
                        f"SYS-RELOCATED tags={reloc_res['tags']} "
                        f"(-{reloc_res['removed_chars']} sys chars -> tail={reloc_res.get('appended_to_tail')})",
                    )

        system_pinned_restored = False
        if not codex_incremental and not is_helper and not is_checkpoint and self.pin_system_instruction:
            strip_sig = [
                sorted(eff_disabled),
                bool(eff_minify),
                bool(eff_compact_manifests),
                int(eff_td_max),
                bool(eff_reloc),
            ]
            defer_sys_groups: tuple[str, ...] = ()
            if self.defer_component_changes and len(contents) > 2:
                _pin_idle = self._session_pin_idle_sec(td_pin_key)
                _pin_ttl_sec, _ = self._resolve_model_cache_ttl_sec(model_name)
                if _pin_idle is None or _pin_idle < _pin_ttl_sec:
                    defer_sys_groups = ("user_rules", "skills", "subagents")
            pin_store = self.codex_pinned_system_store if codex_meta is not None else self.pinned_system_store
            pin_res = pin_store.reconcile(
                wrapper,
                contents,
                strip_sig=strip_sig,
                defer_groups=defer_sys_groups,
            )
            if pin_res["action"] == "restored":
                system_pinned_restored = True
                self._debug_req(
                    method, host, path,
                    f"SYS-PIN restored session={pin_res['session_key'][:24]} "
                    f"sys={pin_res['prev_sys_hash']}->{pin_res['sys_hash']} (non-structural drift)",
                )
            elif pin_res["action"] == "deferred":
                system_pinned_restored = True
                self._debug_req(
                    method, host, path,
                    f"SYS-PIN deferred session={pin_res['session_key'][:24]} "
                    f"changed={pin_res['changed_groups']} sys={pin_res['prev_sys_hash']}->{pin_res['sys_hash']} "
                    f"(kept pinned prefix to protect warm cache)",
                )
            elif pin_res["action"] == "refreshed":
                self.server_intel.observe_sys_pin_event(
                    action="refreshed",
                    session_key=str(pin_res.get("session_key") or ""),
                    prev_sys_hash=str(pin_res.get("prev_sys_hash") or ""),
                    sys_hash=str(pin_res.get("sys_hash") or ""),
                    changed_groups=list(pin_res.get("changed_groups") or []),
                )
                self._debug_req(
                    method, host, path,
                    f"SYS-PIN refreshed session={pin_res['session_key'][:24]} "
                    f"changed={pin_res['changed_groups']} sys={pin_res['prev_sys_hash']}->{pin_res['sys_hash']}",
                )

        context_config_hash = hash_context_config(wrapper)
        context_parts = hash_context_parts(wrapper)
        session_key, session_pin_key = self._resolve_session_key(
            wrapper=wrapper,
            contents=contents,
            codex_meta=codex_meta,
            headers=req_headers,
            model_name=model_name,
            context_config_hash=context_config_hash,
            is_helper=is_helper,
            is_checkpoint=is_checkpoint,
        )
        session_id = (
            hashlib.sha256(session_pin_key.encode("utf-8")).hexdigest()[:12]
            if session_pin_key
            else ""
        )
        native_pc_has_identity = bool(fb_sid or session_pin_key.startswith("conv:"))
        if fb_sid and session_pin_key:
            prev_mapped = self._pin_to_fb_sid.get(session_pin_key)
            self._pin_to_fb_sid.pop(session_pin_key, None)
            self._pin_to_fb_sid[session_pin_key] = fb_sid
            if len(self._pin_to_fb_sid) > 128:
                self._pin_to_fb_sid.popitem(last=False)
            if prev_mapped != fb_sid:
                self._save_pin_to_fb_sid()
        elif not fb_sid and session_pin_key:
            fb_sid = self._pin_to_fb_sid.get(session_pin_key, "")
            if not fb_sid and session_pin_key.startswith("conv:"):
                fb_sid = session_pin_key[5:].strip()
        collab_session_id = fb_sid or session_id
        ctx_msg0_tag = ""
        if contents:
            try:
                _m0 = json.dumps(contents[0], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            except Exception:
                _m0 = str(contents[0])
            ctx_msg0_tag = hashlib.sha256(_m0.encode("utf-8", errors="replace")).hexdigest()[:12]
        ctx_snap_key: tuple[str, ...] = (
            tuple(session_key) + (ctx_msg0_tag,)
            if session_key is not None
            else (model_name, context_config_hash, ctx_msg0_tag)
        )
        if codex_meta is None and not is_helper and not is_checkpoint and raw_catalog is not None:
            eff_catalog = (
                inspect_prompt_components(wrapper, contents)
                if (strip_res["stripped"] or reloc_res["relocated"] or system_pinned_restored)
                else raw_catalog
            )
            prev_ctx_snap = self._session_ctx_snap.get(ctx_snap_key)
            next_ctx_snap, diff_event = compute_context_diff(
                prev_ctx_snap,
                wrapper,
                eff_catalog,
                eff_sys_hash=context_parts["sys_hash"],
                eff_tools_hash=context_parts["tools_hash"],
                model=model_name,
            )
            self._session_ctx_snap[ctx_snap_key] = next_ctx_snap
            self._session_ctx_snap.move_to_end(ctx_snap_key)
            while len(self._session_ctx_snap) > 64:
                self._session_ctx_snap.popitem(last=False)
            if diff_event:
                self._debug_req(method, host, path, f"CACHE-DIFF {diff_event['summary']}")
            self.prompt_catalog.observe(
                raw_catalog,
                model=model_name,
                raw_sys_hash=raw_parts["sys_hash"],
                raw_tools_hash=raw_parts["tools_hash"],
                eff_sys_hash=context_parts["sys_hash"],
                eff_tools_hash=context_parts["tools_hash"],
                chars_removed=int(strip_res["chars_removed"]),
                disabled_ids=self.disabled_prompt_components,
                cache_diff=diff_event,
            )
        cache_events = {
            "prefix_advanced": False,
            "prefix_fresh": False,
            "prefix_extended": False,
            "tail_rewritten": False,
            "compact_new_epoch": False,
        }
        compacted_applied = False
        compact_boundary = 0
        compact_fresh = False
        compact_extended = False
        breakdown: dict[str, int] | None = (
            {"thought_signature_chars": 0, "thought_signature_count": 0, "thought_text_chars": 0}
            if is_helper or is_checkpoint
            else None
        )

        helper_condensed = False
        ext_modified = False
        idle_seconds: float | None = None
        expiry_res: dict[str, Any] = {
            "stubs_count": 0,
            "raw_chars": 0,
            "out_chars": 0,
            "saved_chars": 0,
            "source_ids": [],
            "stub_indices": [],
            "preserved_last_test_idx": None,
        }
        restart_prune_res: dict[str, Any] = {
            "stubs_count": 0,
            "tool_stubs_count": 0,
            "model_summaries_count": 0,
            "raw_chars": 0,
            "out_chars": 0,
            "saved_chars": 0,
            "source_ids": [],
            "stub_indices": [],
            "model_summary_indices": [],
            "preserved_last_test_idx": None,
        }
        truth_key = session_id or (":".join(session_key) if session_key else "default")
        if is_checkpoint:
            rewritten_applied = False
            if self.frostshield_enabled:
                cp_request_cwd = extract_request_workspace_cwd(wrapper, contents)
                if native_pc_has_identity:
                    self._capture_native_checkpoint_epoch_memory(
                        contents,
                        fb_sid=fb_sid,
                        truth_key=truth_key,
                        request_cwd=cp_request_cwd,
                        method=method,
                        host=host,
                        path=path,
                    )
                gt_block = ""
                if self.frostshield_ground_truth:
                    if len(contents) > 1:
                        self.session_truth.observe_request(truth_key, contents[:-1])
                    gt_block = self.session_truth.render_anchor_block(truth_key)
                if native_pc_has_identity:
                    self._capture_native_checkpoint_continuity(
                        contents,
                        fb_sid=fb_sid,
                        truth_key=truth_key,
                        request_cwd=cp_request_cwd,
                        ground_truth_block=gt_block,
                        method=method,
                        host=host,
                        path=path,
                    )
                fs_cp = slim_checkpoint_contents(
                    contents,
                    preslim_enabled=self.frostshield_checkpoint_preslim,
                    keep_tail_msgs=self.frostshield_checkpoint_keep_tail_msgs,
                    min_chars=self.frostshield_checkpoint_min_chars,
                    ground_truth_block=gt_block,
                )
                if fs_cp["slimmed"] or fs_cp["ground_truth_injected"]:
                    contents = fs_cp["contents"]
                    wrapper["contents"] = contents
                    breakdown = measure_contents_breakdown(contents)
                    rewritten_applied = True
                    outcome.metadata["frostbyte_mitm"] = True
                    if fs_cp["slimmed"]:
                        self.stats["frostshield_checkpoint_slims"] += 1
                        self.stats["frostshield_checkpoint_saved_chars"] += int(fs_cp["saved_chars"])
                    if fs_cp["ground_truth_injected"]:
                        self.stats["frostshield_gt_injections"] += 1
                    self._debug_req(
                        method,
                        host,
                        path,
                        f"FROSTSHIELD-CHECKPOINT ({model_name or '-'}): "
                        f"slimmed={fs_cp['slimmed']} gt={fs_cp['ground_truth_injected']} "
                        f"{fs_cp['raw_chars']}->{fs_cp['out_chars']} chars",
                    )
            cp_limit = checkpoint_max_bytes_for_model(model_name)
            eff_req_bytes = (
                len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                if rewritten_applied
                else req_bytes
            )
            if eff_req_bytes > cp_limit:
                raw_contents_bytes = len(json.dumps(contents, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                overhead_bytes = max(0, eff_req_bytes - raw_contents_bytes)
                cp_target = max(120_000, cp_limit - overhead_bytes)
                cp_res = compact_checkpoint_contents(
                    contents,
                    max_bytes=cp_target,
                    strip_thought_signatures="gemini-2.5" in model_name.lower(),
                )
                if cp_res["changed"]:
                    wrapper["contents"] = cp_res["contents"]
                    breakdown = measure_contents_breakdown(cp_res["contents"])
                    rewritten_applied = True
                    compacted_applied = True
                    compact_boundary = int(cp_res.get("boundary", 0))
                    outcome.metadata["frostbyte_mitm"] = True
                    self._debug_req(
                        method, host, path,
                        f"NATIVE-CHECKPOINT-COMPACT ({model_name or '-'}): "
                        f"n={len(contents)}->{len(cp_res['contents'])}, "
                        f"{cp_res['raw_chars']}->{cp_res['out_chars']} chars "
                        f"(req_bytes={eff_req_bytes}, limit={cp_limit})",
                    )
            if not rewritten_applied:
                self._debug_req(method, host, path, f"skipped (native checkpoint, n={len(contents)}, bytes={req_bytes})")
        elif is_helper:
            rewritten_applied = False
            if self.helper_max_bytes > 0 and not self._helper_disabled_reason:
                new_contents, h_raw, h_out = condense_helper_contents(
                    contents, max_bytes=self.helper_max_bytes
                )
                if h_raw > h_out:
                    wrapper["contents"] = new_contents
                    rewritten_applied = True
                    helper_condensed = True
                    outcome.metadata["frostbyte_mitm"] = True
                    self.stats["requests"] += 1
                    self.stats["rewritten"] += 1
                    self.stats["raw_chars"] += h_raw
                    self.stats["out_chars"] += h_out
                    self._debug_req(method, host, path, f"condensed helper ({model_name or '-'}): {h_raw}->{h_out} chars")
                    self._record({
                        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "host": host,
                        "path": path.split("?")[0],
                        "model": model_name,
                        "stage": "helper_condensed",
                        "messages": len(contents),
                        "boundary": 0,
                        "fresh": False,
                        "extended": False,
                        "raw_chars": h_raw,
                        "out_chars": h_out,
                        "prefix_saved_chars": 0,
                        "tail_rewritten": False,
                        "tail_raw_chars": 0,
                        "tail_out_chars": 0,
                        "legacy_latest_restored": False,
                        "context_config_hash": context_config_hash,
                        "thought_signature_chars": 0,
                        "thought_signature_count": 0,
                        "thought_text_chars": 0,
                        "compacted": False,
                        "compact_fresh": False,
                        "compact_extended": False,
                        "compact_boundary": 0,
                        "compact_raw_chars": 0,
                        "compact_out_chars": 0,
                        "helper_condensed": True,
                    })
            if not rewritten_applied:
                self._debug_req(method, host, path, f"skipped (ide helper, n={len(contents)}, bytes={req_bytes})")
        else:
            priority = self.compactor_priority
            eff_collab_sid = fb_sid or session_id or ""
            at_user_boundary = (
                self._is_user_turn_boundary(contents)
                and not self._has_active_pending_collab_job(collab_sid=eff_collab_sid)
            )
            auto_compact_active = (
                bool(self.auto_compact)
                and not self._compact_disabled_reason
                and not codex_incremental
                and priority not in {"native_only", "off"}
                and at_user_boundary
            )
            eff_min_messages = (
                max(self.compact_min_messages, 80) if priority == "native_first" else self.compact_min_messages
            )
            eff_min_chars = (
                max(self.compact_min_chars, 240_000) if priority == "native_first" else self.compact_min_chars
            )
            if (
                codex_meta is None
                and self.model_condense_enabled
                and self.model_condense_min_chars > 0
                and self.model_condense_mode == "llm_fallback"
                and len(contents) >= 3
            ):
                cand_items = find_condensable_model_parts(
                    contents,
                    min_chars=self.model_condense_min_chars,
                    budget=self.model_condense_budget,
                    model_summary_store=self.rewriter.model_summary_store,
                )
                for item in cand_items:
                    await asyncio.to_thread(
                        self._try_llm_model_condense,
                        cache_key=item["cache_key"],
                        raw_text=item["raw_text"],
                        prev_user_text=item["prev_user_text"],
                        upstream_url=pretty_url,
                        headers=req_headers,
                        wrapper_template={k: v for k, v in body.items() if k != "request"} if wrapper is not body else None,
                        model=self.model_condense_llm_model,
                        budget=self.model_condense_budget,
                        thinking_budget=self.model_condense_thinking_budget,
                    )
            base_prefix_chars = (
                len(json.dumps(wrapper.get("systemInstruction"), ensure_ascii=False, separators=(",", ":")))
                if wrapper.get("systemInstruction") is not None
                else 0
            ) + (
                len(json.dumps(wrapper.get("tools"), ensure_ascii=False, separators=(",", ":")))
                if wrapper.get("tools") is not None
                else 0
            )
            last_resp_mono = self._last_session_response_ts.get(session_key) if session_key is not None else None
            last_resp_wall = self._last_session_response_wall.get(session_key) if session_key is not None else None
            if last_resp_mono is not None:
                idle_seconds = max(0.0, time.monotonic() - last_resp_mono)
            else:
                idle_seconds = max(0.0, time.time() - last_resp_wall) if last_resp_wall is not None else None
            restart_triggered = (
                bool(self.restart_compact)
                and at_user_boundary
                and session_key is not None
                and not is_prewarm_req
                and last_resp_mono is None
                and last_resp_wall is not None
                and session_key not in self._restart_compact_checked
                and (
                    self.restart_compact_min_idle_sec <= 0
                    or idle_seconds is None
                    or idle_seconds >= self.restart_compact_min_idle_sec
                )
            )
            restart_detected = (
                bool(self.restart_deep_prune_enabled)
                and codex_meta is None
                and not is_helper
                and not is_checkpoint
                and not is_prewarm_req
                and session_key is not None
                and last_resp_mono is None
                and last_resp_wall is not None
                and session_key not in self._restart_compact_checked
            )
            if session_key is not None and not is_prewarm_req:
                self._restart_compact_checked.add(session_key)
            if codex_meta is None and self.frostshield_enabled and self.frostshield_ground_truth and contents:
                self.session_truth.observe_request(truth_key, contents)
            _contents_origin_hash = self._contents_origin_hash(contents) if contents else ""
            if codex_meta is None and self.frostshield_enabled and contents and native_pc_has_identity:
                if self._apply_native_compact_epoch_memory(
                    contents,
                    fb_sid=fb_sid,
                    truth_key=truth_key,
                    request_cwd=raw_request_cwd,
                    method=method,
                    host=host,
                    path=path,
                ):
                    ext_modified = True
                    outcome.metadata["frostbyte_mitm"] = True
                self._record_last_main_contents(
                    contents,
                    fb_sid=fb_sid,
                    truth_key=truth_key,
                    request_cwd=raw_request_cwd,
                )
            expiry_res: dict[str, Any] = {
                "stubs_count": 0,
                "raw_chars": 0,
                "out_chars": 0,
                "saved_chars": 0,
                "source_ids": [],
                "stub_indices": [],
                "preserved_last_test_idx": None,
            }
            restart_prune_res: dict[str, Any] = {
                "stubs_count": 0,
                "tool_stubs_count": 0,
                "model_summaries_count": 0,
                "raw_chars": 0,
                "out_chars": 0,
                "saved_chars": 0,
                "source_ids": [],
                "stub_indices": [],
                "model_summary_indices": [],
                "preserved_last_test_idx": None,
            }
            prune_epoch = self._prune_epochs.get(session_key) if session_key is not None else None
            if (
                prune_epoch is not None
                and session_key is not None
                and codex_meta is None
                and not is_helper
                and not is_checkpoint
                and not is_prewarm_req
                and contents
            ):
                _ep_mode = str(prune_epoch.get("mode") or "")
                _ep_cutoff = int(prune_epoch.get("cutoff", 0) or 0)
                _ep_origin = str(prune_epoch.get("origin_hash") or "")
                _stale_reason = ""
                if _ep_origin and _contents_origin_hash and _ep_origin != _contents_origin_hash:
                    _stale_reason = "origin_changed"
                elif _ep_mode in ("restart", "expiry") and _ep_cutoff > 0 and len(contents) < _ep_cutoff:
                    _stale_reason = "history_shrunk_below_cutoff"
                if _stale_reason:
                    self._prune_epochs.pop(session_key, None)
                    self._externalize_preserved_raw_indices.pop(session_key, None)
                    self._externalize_preserved_raw_parts.pop(session_key, None)
                    self._save_prune_epochs()
                    prune_epoch = None
                    self._debug_req(
                        method,
                        host,
                        path,
                        f"PRUNE-EPOCH-INVALIDATED reason={_stale_reason} mode={_ep_mode} "
                        f"cutoff={_ep_cutoff} len={len(contents)}",
                    )
                elif not _ep_origin and _contents_origin_hash:
                    prune_epoch["origin_hash"] = _contents_origin_hash
                    self._save_prune_epochs()
            has_persisted_restart_epoch = (
                prune_epoch is not None
                and prune_epoch.get("mode") == "restart"
                and len(contents) >= int(prune_epoch.get("cutoff", 0))
            )
            has_persisted_expiry_epoch = (
                prune_epoch is not None
                and prune_epoch.get("mode") == "expiry"
                and len(contents) >= int(prune_epoch.get("cutoff", 0))
            )
            model_ttl_sec, model_ttl_src = self._resolve_model_cache_ttl_sec(model_name)
            eff_expiry_idle_sec = (
                self._compaction_on_expiry_idle_override
                if self._compaction_on_expiry_idle_override is not None
                else model_ttl_sec
            )
            eff_restart_min_idle_sec = (
                self._restart_deep_prune_min_idle_override
                if self._restart_deep_prune_min_idle_override is not None
                else model_ttl_sec
            )
            _est_already_saved_chars = int(strip_res["chars_removed"]) + (
                int(prune_epoch.get("saved_chars") or 0)
                if (has_persisted_expiry_epoch and prune_epoch is not None)
                else 0
            )
            est_prompt_tokens = max(0, len(raw_text) - _est_already_saved_chars) // 4 if raw_text else 0
            if (
                restart_detected
                and not has_persisted_restart_epoch
                and eff_restart_min_idle_sec > 0
                and idle_seconds is not None
                and idle_seconds < eff_restart_min_idle_sec
            ):
                restart_detected = False
                self._debug_req(
                    method,
                    host,
                    path,
                    f"RESTART-DEEP-PRUNE-SKIP reason=warm_cache idle={idle_seconds:.1f}s "
                    f"min_idle={eff_restart_min_idle_sec:.0f}s ttl_src={model_ttl_src}",
                )
            server_evicted_triggered = (
                self.compaction_on_expiry_enabled
                and codex_meta is None
                and not is_helper
                and not is_checkpoint
                and session_key is not None
                and session_key in self._server_evicted_sessions
            )
            idle_expiry_triggered = (
                self.compaction_on_expiry_enabled
                and codex_meta is None
                and not is_helper
                and not is_checkpoint
                and idle_seconds is not None
                and idle_seconds >= eff_expiry_idle_sec
            )
            hard_size_triggered = (
                self.hard_size_compact_tokens > 0
                and codex_meta is None
                and not is_helper
                and not is_checkpoint
                and not has_persisted_restart_epoch
                and est_prompt_tokens >= self.hard_size_compact_tokens
            )
            expiry_triggered = idle_expiry_triggered or server_evicted_triggered
            expiry_trigger_reason = "server_evicted" if (server_evicted_triggered and not idle_expiry_triggered) else "idle_expiry"
            restart_block_committed = False
            if (
                (restart_detected and not has_persisted_restart_epoch)
                or hard_size_triggered
                or (
                    has_persisted_restart_epoch
                    and codex_meta is None
                    and not is_helper
                    and not is_checkpoint
                )
            ):
                is_reapply = has_persisted_restart_epoch
                if is_reapply and prune_epoch is not None:
                    prune_cutoff = int(prune_epoch["cutoff"])
                    prune_kwargs: dict[str, Any] = {"pinned_preserved_test_idx": prune_epoch.get("preserved_idx")}
                else:
                    prune_cutoff = max(0, len(contents) - self.restart_deep_prune_keep_tail_msgs)
                    prune_kwargs = {}
                _pre_prune_mem: dict[str, Any] | None = None
                _pre_prune_slice: list[Any] | None = None
                if not is_reapply:
                    from frostbyte.epoch_memory import extract_memory_from_contents as _extract_mem

                    _pre_prune_slice = contents[: max(0, prune_cutoff)]
                    _pre_prune_mem = _extract_mem(
                        _pre_prune_slice,
                        expansion_proposals=self._load_expansion_proposals_safe(fb_sid),
                    )
                if hard_size_triggered and not restart_detected and not is_reapply:
                    # Break-even gate on hard size cap: run on a copy first and commit only
                    # when high-reduction criteria pass. If rejected, leave restart_block_committed=False
                    # so any persisted expiry prune epoch is still reapplied below.
                    _trial_contents = copy.deepcopy(contents)
                    _trial_res = prune_restart_context(
                        _trial_contents,
                        self._get_context_store(),
                        keep_tail_msgs=max(0, len(contents) - prune_cutoff),
                        min_tool_chars=self.restart_deep_prune_min_tool_chars,
                        min_model_chars=self.restart_deep_prune_min_model_chars,
                        **prune_kwargs,
                    )
                    _prior_expiry_saved = (
                        int(prune_epoch.get("saved_chars") or 0)
                        if (has_persisted_expiry_epoch and prune_epoch is not None)
                        else 0
                    )
                    _hs_saved_tok = max(0, int(_trial_res["saved_chars"]) - _prior_expiry_saved) // 4
                    _hs_ratio = _hs_saved_tok / max(1, est_prompt_tokens)
                    if (
                        int(_trial_res["stubs_count"]) > 0
                        and _hs_saved_tok >= self.reactive_compact_min_saved_tokens
                        and _hs_ratio >= self.reactive_compact_min_ratio
                    ):
                        contents[:] = _trial_contents
                        restart_prune_res = _trial_res
                        restart_block_committed = True
                    else:
                        self._debug_req(
                            method,
                            host,
                            path,
                            f"HARD-SIZE-COMPACT-SKIP reason=breakeven_rejected est_pt={est_prompt_tokens} "
                            f"est_saved={_hs_saved_tok} ratio={_hs_ratio:.3f} "
                            f"min_saved={self.reactive_compact_min_saved_tokens} min_ratio={self.reactive_compact_min_ratio:.2f}",
                        )
                else:
                    restart_prune_res = prune_restart_context(
                        contents,
                        self._get_context_store(),
                        keep_tail_msgs=max(0, len(contents) - prune_cutoff),
                        min_tool_chars=self.restart_deep_prune_min_tool_chars,
                        min_model_chars=self.restart_deep_prune_min_model_chars,
                        **prune_kwargs,
                    )
                    restart_block_committed = True
                if int(restart_prune_res["stubs_count"]) > 0:
                    ext_modified = True
                    outcome.metadata["frostbyte_mitm"] = True
                    # Run optional slot-fill ONLY AFTER compaction/break-even gate succeeds,
                    # and honor failure cooldown so repeated 401/errors never hammer upstream.
                    if not is_reapply and _pre_prune_slice is not None and _pre_prune_mem is not None:
                        _slot_fill_on = os.environ.get("FROSTBYTE_EPOCH_SLOT_FILL", "1").strip().lower() not in {"0", "false", "no", "off"}
                        _sf_backoff_map = getattr(self, "_slot_fill_backoff_until", None)
                        if _sf_backoff_map is None:
                            _sf_backoff_map = {}
                            self._slot_fill_backoff_until = _sf_backoff_map
                        _sf_scope = str(session_key or fb_sid or host or "default")
                        _sf_now = time.monotonic()
                        if _slot_fill_on and pretty_url and _sf_now >= float(_sf_backoff_map.get(_sf_scope, 0.0)):
                            from frostbyte.epoch_memory import run_slot_fill_with_cache as _run_slot_fill

                            _sf_model = self.compact_llm_model or "gemini-3-flash"
                            _sf_outer_env = body if isinstance(body, dict) else (wrapper if isinstance(wrapper, dict) else None)
                            _sf_last_err_code: list[int] = []
                            _sf_last_err_info: list[str] = []

                            def _sf_invoke(_p: str) -> dict[str, Any]:
                                try:
                                    return self._call_slot_fill_helper(
                                        _p,
                                        upstream_url=pretty_url,
                                        headers=req_headers,
                                        wrapper_template=_sf_outer_env,
                                        model=_sf_model,
                                    )
                                except urllib.error.HTTPError as _he:
                                    _code = int(getattr(_he, "code", 0) or 0)
                                    _sf_last_err_code.append(_code)
                                    _sf_last_err_info.append(f"HTTP:{_code}")
                                    raise
                                except Exception as _exc:
                                    _sf_last_err_info.append(type(_exc).__name__)
                                    raise

                            _pre_prune_mem, _sf_metrics = _run_slot_fill(
                                _pre_prune_slice,
                                _pre_prune_mem,
                                store=self._get_context_store(),
                                slot_filler=_sf_invoke,
                                model=_sf_model,
                            )
                            if _sf_metrics["errors"]:
                                _cooldown = 900.0 if any(c in (401, 403) for c in _sf_last_err_code) else 300.0
                                _sf_backoff_map[_sf_scope] = _sf_now + _cooldown
                            if _sf_metrics["calls"] or _sf_metrics["cache_hits"] or _sf_metrics["errors"]:
                                _err_tag = f" err_info={','.join(_sf_last_err_info[:2])}" if _sf_last_err_info else ""
                                self._debug_req(
                                    method,
                                    host,
                                    path,
                                    f"SLOT-FILL model={_sf_model} calls={_sf_metrics['calls']} "
                                    f"hits={_sf_metrics['cache_hits']} err={_sf_metrics['errors']} "
                                    f"acc={_sf_metrics['accepted']} rej={_sf_metrics['rejected']} "
                                    f"pt={_sf_metrics['prompt_tokens']} ot={_sf_metrics['output_tokens']} "
                                    f"ms={_sf_metrics['latency_ms']}{_err_tag}",
                                )
                    _pinned_mem_block = str(prune_epoch.get("memory_block") or "") if (is_reapply and prune_epoch is not None) else ""
                    _mem_info = self._apply_epoch_memory_supplement(
                        contents,
                        session_key=session_key,
                        cutoff=prune_cutoff,
                        fb_sid=fb_sid,
                        extracted=_pre_prune_mem,
                        pinned_block=_pinned_mem_block,
                    )
                    if not is_reapply and session_key is not None:
                        _ext_existing = sorted(self._externalize_preserved_raw_indices.get(session_key) or [])
                        self._prune_epochs[session_key] = {
                            "mode": "restart",
                            "cutoff": prune_cutoff,
                            "preserved_idx": restart_prune_res.get("preserved_last_test_idx"),
                            "stub_indices": list(restart_prune_res.get("stub_indices") or []),
                            "model_summary_indices": list(restart_prune_res.get("model_summary_indices") or []),
                            "externalize_raw_indices": _ext_existing,
                            "memory_digest": _mem_info.get("memory_digest", ""),
                            "memory_rev": int(_mem_info.get("memory_rev") or 0),
                            "memory_block": _mem_info.get("memory_block", ""),
                            "origin_hash": _contents_origin_hash,
                            "updated_at": time.time(),
                        }
                        self._save_prune_epochs()
                        self.stats["restart_deep_prunes"] += 1
                        self.stats["restart_chars_saved"] += int(restart_prune_res["saved_chars"])
                        self.stats["restart_tool_stubs"] += int(restart_prune_res["tool_stubs_count"])
                        self.stats["restart_model_summaries"] += int(restart_prune_res["model_summaries_count"])
                    _stub_list = list(restart_prune_res.get("stub_indices") or [])
                    _stub_disp = _stub_list[:16]
                    _rp_reason = "hard_size_cap" if (hard_size_triggered and not restart_detected and not is_reapply) else ("reapply" if is_reapply else "restart_cold")
                    self._debug_req(
                        method,
                        host,
                        path,
                        f"RESTART-DEEP-PRUNE reason={_rp_reason} ttl_src={model_ttl_src} "
                        f"chars={restart_prune_res['raw_chars']}->{restart_prune_res['out_chars']} "
                        f"saved={restart_prune_res['saved_chars']} est_tok_saved={int(restart_prune_res['saved_chars']) // 4} "
                        f"tool_stubs={restart_prune_res['tool_stubs_count']} "
                        f"model_summaries={restart_prune_res['model_summaries_count']} "
                        f"cutoff={prune_cutoff} preserved_idx={restart_prune_res.get('preserved_last_test_idx')} "
                        f"stub_idx={_stub_disp} reapply={is_reapply}",
                    )
            if not restart_block_committed and (
                expiry_triggered
                or (
                    has_persisted_expiry_epoch
                    and codex_meta is None
                    and not is_helper
                    and not is_checkpoint
                )
            ):
                expiry_committed_new = False
                if expiry_triggered:
                    prune_cutoff = max(0, len(contents) - self.compaction_on_expiry_keep_tail_msgs)
                    expiry_kwargs: dict[str, Any] = {}
                else:
                    assert prune_epoch is not None
                    prune_cutoff = int(prune_epoch["cutoff"])
                    expiry_kwargs = {"pinned_preserved_test_idx": prune_epoch.get("preserved_idx")}
                if server_evicted_triggered and not idle_expiry_triggered:
                    # Break-even gate for reactive upstream_eviction compaction:
                    # reactive compaction pays full uncached cost for the pruned prompt
                    # (w=0 conservative), so reject unless prompt size & savings are large.
                    _trial_ec = copy.deepcopy(contents)
                    _trial_er = prune_expired_tool_outputs(
                        _trial_ec,
                        self._get_context_store(),
                        keep_tail_msgs=max(0, len(contents) - prune_cutoff),
                        min_chars=self.compaction_on_expiry_min_chars,
                        **expiry_kwargs,
                    )
                    _prior_exp_saved = (
                        int(prune_epoch.get("saved_chars") or 0)
                        if (has_persisted_expiry_epoch and prune_epoch is not None)
                        else 0
                    )
                    _ec_saved_tok = max(0, int(_trial_er["saved_chars"]) - _prior_exp_saved) // 4
                    _ec_ratio = _ec_saved_tok / max(1, est_prompt_tokens)
                    if (
                        int(_trial_er["stubs_count"]) > 0
                        and est_prompt_tokens >= self.reactive_compact_min_prompt_tokens
                        and _ec_saved_tok >= self.reactive_compact_min_saved_tokens
                        and _ec_ratio >= self.reactive_compact_min_ratio
                    ):
                        contents[:] = _trial_ec
                        expiry_res = _trial_er
                        expiry_committed_new = True
                    else:
                        self._debug_req(
                            method,
                            host,
                            path,
                            f"EXPIRY-COMPACT-SKIP reason=reactive_breakeven_rejected est_pt={est_prompt_tokens} "
                            f"est_saved={_ec_saved_tok} ratio={_ec_ratio:.3f} "
                            f"min_pt={self.reactive_compact_min_prompt_tokens} "
                            f"min_saved={self.reactive_compact_min_saved_tokens} "
                            f"min_ratio={self.reactive_compact_min_ratio:.2f}",
                        )
                        if has_persisted_expiry_epoch and prune_epoch is not None:
                            prune_cutoff = int(prune_epoch["cutoff"])
                            expiry_res = prune_expired_tool_outputs(
                                contents,
                                self._get_context_store(),
                                keep_tail_msgs=max(0, len(contents) - prune_cutoff),
                                min_chars=self.compaction_on_expiry_min_chars,
                                pinned_preserved_test_idx=prune_epoch.get("preserved_idx"),
                            )
                else:
                    expiry_res = prune_expired_tool_outputs(
                        contents,
                        self._get_context_store(),
                        keep_tail_msgs=max(0, len(contents) - prune_cutoff),
                        min_chars=self.compaction_on_expiry_min_chars,
                        **expiry_kwargs,
                    )
                    expiry_committed_new = bool(expiry_triggered)
                if server_evicted_triggered and session_key is not None:
                    self._server_evicted_sessions.discard(session_key)
                if int(expiry_res["stubs_count"]) > 0:
                    ext_modified = True
                    outcome.metadata["frostbyte_mitm"] = True
                    if expiry_committed_new and session_key is not None:
                        _ext_existing = sorted(self._externalize_preserved_raw_indices.get(session_key) or [])
                        self._prune_epochs[session_key] = {
                            "mode": "expiry",
                            "cutoff": prune_cutoff,
                            "preserved_idx": expiry_res.get("preserved_last_test_idx"),
                            "stub_indices": list(expiry_res.get("stub_indices") or []),
                            "model_summary_indices": [],
                            "externalize_raw_indices": _ext_existing,
                            "origin_hash": _contents_origin_hash,
                            "saved_chars": int(expiry_res["saved_chars"]),
                            "updated_at": time.time(),
                        }
                        self._save_prune_epochs()
                        self.stats["expiry_compactions"] += 1
                        self.stats["expiry_chars_saved"] += int(expiry_res["saved_chars"])
                        self.stats["expiry_stubs_created"] += int(expiry_res["stubs_count"])
                    elif (
                        not expiry_committed_new
                        and prune_epoch is not None
                        and not prune_epoch.get("saved_chars")
                        and int(expiry_res["saved_chars"]) > 0
                    ):
                        prune_epoch["saved_chars"] = int(expiry_res["saved_chars"])
                    _estub_list = list(expiry_res.get("stub_indices") or [])
                    _estub_disp = _estub_list[:16]
                    self._debug_req(
                        method,
                        host,
                        path,
                        f"EXPIRY-COMPACT reason={expiry_trigger_reason if expiry_committed_new else 'reapply'} "
                        f"ttl_src={model_ttl_src} idle={idle_seconds if idle_seconds is not None else -1:.1f}s "
                        f"thr={eff_expiry_idle_sec:.0f}s "
                        f"chars={expiry_res['raw_chars']}->{expiry_res['out_chars']} "
                        f"saved={expiry_res['saved_chars']} stubs={expiry_res['stubs_count']} "
                        f"cutoff={prune_cutoff} preserved_idx={expiry_res.get('preserved_last_test_idx')} "
                        f"stub_idx={_estub_disp} reapply={not expiry_committed_new}",
                    )
            ext_res: dict[str, Any] = {
                "externalized": 0,
                "saved_chars": 0,
                "raw_chars": 0,
                "out_chars": 0,
                "raw_preserved_indices": [],
                "raw_preserved_parts": [],
            }
            if eff_ext_enabled:
                _ext_pinned = self._externalize_preserved_raw_indices.get(session_key) if session_key is not None else None
                _ext_pinned_parts = self._externalize_preserved_raw_parts.get(session_key) if session_key is not None else None
                if (
                    session_key is not None
                    and (_ext_pinned or _ext_pinned_parts)
                    and session_key in self._prune_epochs
                ):
                    self._prune_epochs[session_key]["updated_at"] = time.time()
                ext_res = externalize_large_function_responses(
                    contents,
                    self._get_context_store(),
                    min_bytes=eff_ext_min_bytes,
                    preserve_latest=eff_ext_preserve_latest and codex_meta is None,
                    skip_msg_indices=_ext_pinned,
                    skip_part_indices=_ext_pinned_parts,
                )
                if session_key is not None and (ext_res.get("raw_preserved_indices") or ext_res.get("raw_preserved_parts")):
                    _ext_set = self._externalize_preserved_raw_indices.setdefault(session_key, set())
                    _ext_pmap = self._externalize_preserved_raw_parts.setdefault(session_key, {})
                    _prev_len = len(_ext_set)
                    _prev_parts = sum(len(s) for s in _ext_pmap.values())
                    _ext_set.update(int(i) for i in (ext_res.get("raw_preserved_indices") or []))
                    for _mi, _pi in (ext_res.get("raw_preserved_parts") or []):
                        if int(_mi) not in _ext_set:
                            _ext_pmap.setdefault(int(_mi), set()).add(int(_pi))
                    _cur_parts = sum(len(s) for s in _ext_pmap.values())
                    if len(_ext_set) > _prev_len or _cur_parts > _prev_parts:
                        _ser_parts = sorted([mi, pi] for mi, pset in _ext_pmap.items() for pi in pset)
                        if session_key not in self._prune_epochs:
                            self._prune_epochs[session_key] = {
                                "mode": "externalize_pin",
                                "cutoff": 0,
                                "preserved_idx": None,
                                "stub_indices": [],
                                "model_summary_indices": [],
                                "externalize_raw_indices": sorted(_ext_set),
                                "externalize_raw_parts": _ser_parts,
                                "origin_hash": _contents_origin_hash,
                                "updated_at": time.time(),
                            }
                        else:
                            self._prune_epochs[session_key]["externalize_raw_indices"] = sorted(_ext_set)
                            self._prune_epochs[session_key]["externalize_raw_parts"] = _ser_parts
                            self._prune_epochs[session_key]["updated_at"] = time.time()
                        self._save_prune_epochs()
                if ext_res["externalized"] > 0:
                    ext_modified = True
                    outcome.metadata["frostbyte_mitm"] = True
                    self._debug_req(
                        method,
                        host,
                        path,
                        f"EXTERNALIZE-RESP count={ext_res['externalized']} saved={ext_res['saved_chars']}c",
                    )
            rewriter_session_key = session_id or (":".join(session_key) if session_key else "")
            spec_scope = f"{rewriter_session_key}|{model_name}" if rewriter_session_key else model_name
            spec_hashes = self._get_speculative_hashes(spec_scope)
            if codex_incremental:
                result = {
                    "skipped": True,
                    "messages": len(contents),
                    "contents": contents,
                }
            else:
                _req_obj = wrapper.get("request") if isinstance(wrapper.get("request"), dict) else wrapper
                _sys_instr = (
                    (_req_obj.get("systemInstruction") or _req_obj.get("system_instruction"))
                    if isinstance(_req_obj, dict)
                    else None
                )
                result = self.rewriter.apply(
                    contents,
                    auto_compact=auto_compact_active,
                    model=model_name,
                    context_config_hash=context_config_hash,
                    compact_min_messages=eff_min_messages,
                    compact_min_chars=eff_min_chars,
                    compact_summary_budget=self.compact_summary_budget,
                    compact_keep_recent_turns=self.compact_keep_recent_turns,
                    drop_old_thoughts=False if codex_meta is not None else self.drop_old_thoughts,
                    base_prefix_chars=base_prefix_chars,
                    idle_seconds=idle_seconds,
                    idle_compact_ttl_sec=self.idle_compact_ttl_sec,
                    idle_compact_min_chars=self.idle_compact_min_chars,
                    restart_compact=restart_triggered,
                    prune_idle_skills=self.prune_idle_skills,
                    verify_compact=self.verify_compact,
                    verify_compact_min_chars=self.verify_compact_min_chars,
                    verify_compact_min_messages=self.verify_compact_min_messages,
                    verify_compact_cooldown_sec=self.verify_compact_cooldown_sec,
                    compact_min_savings_ratio=self.compact_min_savings_ratio,
                    speculative_boundary_hashes=spec_hashes,
                    session_key=rewriter_session_key,
                    cold_prefix_recompact=self.compaction_on_expiry_enabled,
                    system_instruction=_sys_instr,
                )
            if result.get("cold_recompacted"):
                _cs = result.get("cold_recompact_stats") or {}
                self._debug_req(
                    method,
                    host,
                    path,
                    f"COLD-PREFIX-RECOMPACT matured={_cs.get('matured_reads', 0)} folded={_cs.get('folded_outputs', 0)} saved={_cs.get('chars_saved', 0)}c",
                )
                try:
                    _cs_saved = int(_cs.get("chars_saved") or 0)
                    _cs_raw = int(_cs.get("raw_chars") or _cs_saved)
                    self._get_context_store().record_dna_metric(
                        "cold_prefix_recompact",
                        "applied",
                        raw_chars=_cs_raw,
                        out_chars=max(0, _cs_raw - _cs_saved),
                    )
                except Exception:
                    pass
            elif (
                self.compaction_on_expiry_enabled
                and idle_seconds is not None
                and idle_seconds >= self.idle_compact_ttl_sec
            ):
                try:
                    self._get_context_store().record_dna_metric(
                        "cold_prefix_recompact",
                        "skipped",
                        reason="ineligible_or_no_gain",
                    )
                except Exception:
                    pass
            if int(result.get("volatile_prefix_count") or 0) > 0:
                self._debug_req(
                    method,
                    host,
                    path,
                    f"VOLATILE-PREFIX-DETECTED count={result.get('volatile_prefix_count')} kinds={','.join(result.get('volatile_prefix_kinds') or [])}",
                )
            if result.get("idle_compacted") and idle_seconds is not None:
                self._debug_req(method, host, path, f"IDLE-COMPACT triggered idle={idle_seconds:.0f}s ttl={self.idle_compact_ttl_sec:.0f}s")
            elif result.get("restart_compacted"):
                idle_desc = f"{idle_seconds:.0f}s" if idle_seconds is not None else "-"
                self._debug_req(
                    method,
                    host,
                    path,
                    f"RESTART-COMPACT triggered idle={idle_desc} min_chars={self.idle_compact_min_chars}",
                )
            elif result.get("verify_compacted"):
                self._debug_req(
                    method,
                    host,
                    path,
                    f"VERIFY-COMPACT triggered boundary={result.get('compact_boundary')} depth={result.get('compact_chain_depth', 1)}",
                )
            rewritten_applied = not result.get("skipped")
            if codex_meta is not None and session_pin_key and codex_incremental:
                chain_body = (
                    serialize_codex_request(wrapper, codex_meta)
                    if (ext_modified or shaping["shaped"] or strip_res["stripped"] or reloc_res["relocated"])
                    else copy.deepcopy(body)
                )
                chain_target = (
                    chain_body["response"]
                    if codex_meta.get("nested_ws_response") and isinstance(chain_body.get("response"), dict)
                    else chain_body
                )
                codex_chain_res = await asyncio.to_thread(
                    self.codex_chain_manager.process_outgoing_request,
                    body=chain_target,
                    session_pin_key=session_pin_key,
                    codex_incremental=True,
                    is_prewarm=is_prewarm_req,
                    upstream_url=pretty_url,
                    headers=req_headers,
                    idle_seconds=idle_seconds,
                    allow_reset=not bool(self._codex_chain_reset_disabled_reason),
                )
                if codex_chain_res.get("reset"):
                    codex_chain_reset = True
                    compacted_applied = True
                    compact_boundary = int(codex_chain_res.get("split_idx") or 0)
                    self.stats["compactions"] += 1
                    self.stats["codex_chain_resets"] += 1
                    record_compaction_epoch(self._mitm_dir.parent / "cache")
                    cache_events["compact_new_epoch"] = True
                    outcome.metadata["frostbyte_mitm"] = True
                    out_body_override = chain_body
                    self._debug_req(
                        method,
                        host,
                        path,
                        f"CODEX-CHAIN-RESET epoch={codex_chain_res.get('epoch')} "
                        f"reason={codex_chain_res.get('trigger_reason')} "
                        f"prev_tokens={codex_chain_res.get('prev_tokens')} "
                        f"split={compact_boundary} mode={codex_chain_res.get('summary_mode')} "
                        f"rotated_cache={codex_chain_res.get('cache_key_rotated')}",
                    )
                elif codex_chain_res.get("cache_key_rotated"):
                    codex_cache_key_rotated = True
                    outcome.metadata["frostbyte_mitm"] = True
                    out_body_override = chain_body
            if not rewritten_applied:
                if not codex_chain_reset:
                    self._debug_req(method, host, path, f"skipped (n={result.get('messages')}, bytes={req_bytes})")
                self.stats["requests"] += 1
                ext_tail = bool(ext_modified and ext_res.get("saved_chars", 0) > 0)
                if ext_tail:
                    self.stats["tail_rewrites"] += 1
                    self.stats["tail_chars_saved"] += int(ext_res.get("saved_chars", 0))
                chain_out_chars = (
                    len(json.dumps(out_body_override, ensure_ascii=False, separators=(",", ":")))
                    if codex_chain_reset and out_body_override is not None
                    else 0
                )
                chain_prev_chars = int(codex_chain_res.get("prev_tokens") or 0) * 4 if codex_chain_reset else 0
                if codex_chain_reset and chain_prev_chars > chain_out_chars:
                    self.stats["compact_chars_saved"] += chain_prev_chars - chain_out_chars
                if breakdown is None:
                    breakdown = measure_contents_breakdown(contents)
                ext_tail_raw = int(ext_res.get("raw_chars", 0)) if ext_tail else 0
                ext_tail_out = int(ext_res.get("out_chars", 0)) if ext_tail else 0
                rec_stage = (
                    "compacted"
                    if codex_chain_reset
                    else ("tail_only" if ext_tail else "pass_through")
                )
                self._record({
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "host": host,
                    "path": path.split("?")[0],
                    "model": model_name,
                    "stage": rec_stage,
                    "messages": int(result.get("messages", len(contents))),
                    "boundary": 0,
                    "fresh": False,
                    "extended": False,
                    "raw_chars": chain_prev_chars if codex_chain_reset else ext_tail_raw,
                    "out_chars": chain_out_chars if codex_chain_reset else ext_tail_out,
                    "prefix_saved_chars": 0,
                    "prefix_raw_chars": 0,
                    "prefix_out_chars": 0,
                    "tail_rewritten": ext_tail,
                    "tail_raw_chars": ext_tail_raw,
                    "tail_out_chars": ext_tail_out,
                    "thoughts_dropped_chars": 0,
                    "legacy_latest_restored": False,
                    "context_config_hash": context_config_hash,
                    "thought_signature_chars": breakdown["thought_signature_chars"],
                    "thought_signature_count": breakdown["thought_signature_count"],
                    "thought_text_chars": breakdown["thought_text_chars"],
                    "compacted": codex_chain_reset,
                    "compact_fresh": codex_chain_reset,
                    "compact_extended": False,
                    "compact_boundary": compact_boundary,
                    "compact_raw_chars": chain_prev_chars,
                    "compact_out_chars": chain_out_chars,
                    "codex_chain_reset": codex_chain_reset,
                    "codex_chain_epoch": int(codex_chain_res.get("epoch", 0)) if codex_chain_res else 0,
                    "pass_through": not ext_tail and not codex_chain_reset,
                })
                if ext_tail:
                    cache_events["tail_rewritten"] = True
            else:
                self.stats["requests"] += 1
                raw_chars, out_chars = result["raw_chars"], result["out_chars"]
                prefix_saved_chars = int(result.get("prefix_saved_chars", 0))
                compacted_applied = bool(result.get("compacted"))
                compact_boundary = int(result.get("compact_boundary", 0))
                compact_fresh = bool(result.get("compact_fresh"))
                compact_extended = bool(result.get("compact_extended"))
                compact_raw_chars = int(result.get("compact_raw_chars", 0))
                compact_out_chars = int(result.get("compact_out_chars", 0))
                epoch_key = result.get("compact_epoch_key")
                if (
                    codex_meta is None
                    and (compact_fresh or compact_extended)
                    and isinstance(epoch_key, str)
                    and epoch_key
                    and self.compact_mode == "llm_fallback"
                ):
                    delta_start = int(result.get("compact_delta_start", 0))
                    prior_summary = str(result.get("compact_prior_summary", "") or "")
                    llm_res = self._consume_precomputed_epoch(
                        epoch_key,
                        target=compact_boundary,
                        session_scope=spec_scope,
                    )
                    if llm_res is None:
                        llm_res = await asyncio.to_thread(
                            self._try_llm_compact,
                            epoch_key=epoch_key,
                            target=compact_boundary,
                            segment=list(contents[delta_start:compact_boundary]),
                            raw_segment=list(contents[:compact_boundary]),
                            prior_summary=prior_summary or None,
                            upstream_url=pretty_url,
                            headers=req_headers,
                            wrapper_template={k: v for k, v in body.items() if k != "request"} if wrapper is not body else None,
                            model=self.compact_llm_model,
                            budget=self.compact_summary_budget,
                            single_user_message=(int(result.get("compact_pair_len", 2)) == 1),
                            chain_depth=int(result.get("compact_chain_depth") or 1),
                        )
                    if llm_res is not None:
                        llm_pair, llm_stats = llm_res
                        compact_out_chars = int(llm_stats["out_chars"])
                        out_chars = (
                            max(0, compact_out_chars - int(result.get("compact_prev_out", 0)))
                            + int(result.get("suffix_out_chars", 0))
                        )
                        prefix_saved_chars = (
                            max(0, compact_raw_chars - compact_out_chars)
                            + int(result.get("suffix_saved_chars", 0))
                        )
                        tail_msgs = list(result["contents"][int(result.get("compact_pair_len", 2)):])
                        result["contents"] = llm_pair + tail_msgs
                        result["out_chars"] = out_chars
                        result["compact_out_chars"] = compact_out_chars
                        result["prefix_saved_chars"] = prefix_saved_chars
                if result["fresh"] or result["extended"]:
                    self.stats["rewritten"] += 1
                    self.stats["raw_chars"] += raw_chars
                    self.stats["out_chars"] += out_chars
                elif result["boundary"] > 0:
                    self.stats["frozen_hits"] += 1
                    self.stats["frozen_chars_saved"] += prefix_saved_chars
                breakdown = measure_contents_breakdown(result["contents"])
                if compact_fresh or compact_extended:
                    eff_collab_sid = fb_sid or session_id or ""
                    self._inject_active_state_into_compacted_contents(
                        result["contents"],
                        collab_sid=eff_collab_sid,
                    )
                    raw_sig_chars = measure_contents_breakdown(contents)["thought_signature_chars"]
                    if td_pin_key:
                        self._session_tool_desc_snapshots.pop(td_pin_key, None)
                    record_compaction_epoch(self._mitm_dir.parent / "cache")
                    self.stats["compactions"] += 1
                    self.stats["compact_chars_saved"] += max(0, raw_chars - out_chars)
                    self._debug_req(
                        method, host, path,
                        f"AUTO-COMPACT epoch boundary={compact_boundary} "
                        f"({compact_raw_chars}->{compact_out_chars} chars, "
                        f"sigs={raw_sig_chars}c->out={breakdown['thought_signature_chars']}c)",
                    )
                if result.get("vault_archived_count", 0) > 0:
                    self.stats["frostshield_vault_archived"] += int(result.get("vault_archived_count", 0))
                    self.stats["frostshield_vault_saved_chars"] += int(result.get("vault_saved_chars", 0))
                    self._debug_req(
                        method,
                        host,
                        path,
                        f"FROSTSHIELD-ARG-VAULT archived={result.get('vault_archived_count', 0)} "
                        f"saved={result.get('vault_saved_chars', 0)}c",
                    )
                if result.get("tail_rewritten"):
                    self.stats["tail_rewrites"] += 1
                    self.stats["tail_chars_saved"] += result["tail_raw_chars"] - result["tail_out_chars"]
                if result.get("thoughts_dropped"):
                    self._debug_req(
                        method, host, path,
                        f"THOUGHTS-DROPPED saved={result.get('thoughts_dropped_chars', 0)}c",
                    )

                ext_tail = bool(ext_modified and ext_res.get("saved_chars", 0) > 0)
                tail_rw = bool(result.get("tail_rewritten")) or ext_tail
                tail_raw = int(result.get("tail_raw_chars", 0)) + (int(ext_res.get("raw_chars", 0)) if ext_tail else 0)
                tail_out = int(result.get("tail_out_chars", 0)) + (int(ext_res.get("out_chars", 0)) if ext_tail else 0)
                prefix_raw_chars = int(result.get("prefix_raw_chars", 0))
                prefix_out_chars = int(result.get("prefix_out_chars", 0))
                if compacted_applied:
                    rec_stage = "compacted"
                elif result.get("fresh"):
                    rec_stage = "prefix_fresh"
                elif result.get("extended"):
                    rec_stage = "prefix_extended"
                elif tail_rw:
                    rec_stage = "tail_only"
                elif int(result.get("boundary", 0)) > 0:
                    rec_stage = "frozen_hit"
                else:
                    rec_stage = "rewritten"
                rec_raw_chars = tail_raw if (rec_stage == "tail_only" and raw_chars == 0 and out_chars == 0) else raw_chars
                rec_out_chars = tail_out if (rec_stage == "tail_only" and raw_chars == 0 and out_chars == 0) else out_chars
                self._record({
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "host": host,
                    "path": path.split("?")[0],
                    "model": model_name,
                    "stage": rec_stage,
                    "messages": result["messages"],
                    "boundary": result["boundary"],
                    "fresh": result["fresh"],
                    "extended": result["extended"],
                    "raw_chars": rec_raw_chars,
                    "out_chars": rec_out_chars,
                    "prefix_saved_chars": prefix_saved_chars,
                    "prefix_raw_chars": prefix_raw_chars,
                    "prefix_out_chars": prefix_out_chars,
                    "tail_rewritten": tail_rw,
                    "tail_raw_chars": tail_raw,
                    "tail_out_chars": tail_out,
                    "thoughts_dropped_chars": int(result.get("thoughts_dropped_chars", 0)),
                    "legacy_latest_restored": bool(result.get("legacy_latest_restored")),
                    "context_config_hash": context_config_hash,
                    "thought_signature_chars": breakdown["thought_signature_chars"],
                    "thought_signature_count": breakdown["thought_signature_count"],
                    "thought_text_chars": breakdown["thought_text_chars"],
                    "compacted": compacted_applied,
                    "compact_fresh": compact_fresh,
                    "compact_extended": compact_extended,
                    "compact_boundary": compact_boundary,
                    "compact_raw_chars": compact_raw_chars,
                    "compact_out_chars": compact_out_chars,
                    "session_id": session_id,
                    "rewrite_ms": round((time.monotonic() - req_start_mono) * 1000.0, 2),
                })
                wrapper["contents"] = result["contents"]
                outcome.metadata["frostbyte_mitm"] = True
                cache_events = {
                    "prefix_advanced": bool(result["fresh"] or result["extended"]),
                    "prefix_fresh": bool(result.get("fresh")),
                    "prefix_extended": bool(result.get("extended")),
                    "tail_rewritten": bool(result.get("tail_rewritten")) or ext_tail,
                    "thoughts_dropped": bool(result.get("thoughts_dropped")),
                    "compact_new_epoch": bool(compact_fresh or compact_extended),
                }
            if (
                codex_meta is None
                and auto_compact_active
                and self.speculative_precompact
                and self.compact_mode == "llm_fallback"
                and not (compact_fresh or compact_extended)
                and not is_prewarm_req
                and len(contents) >= 8
            ):
                self._maybe_schedule_speculative_precompact(
                    contents=contents,
                    model_name=model_name,
                    context_config_hash=context_config_hash,
                    compact_min_messages=eff_min_messages,
                    compact_min_chars=eff_min_chars,
                    upstream_url=pretty_url,
                    headers=req_headers,
                    wrapper_template={k: v for k, v in body.items() if k != "request"} if wrapper is not body else None,
                    session_scope=spec_scope,
                )

        if codex_meta is not None and session_pin_key and not codex_incremental:
            obs_body = (
                serialize_codex_request(wrapper, codex_meta)
                if (
                    rewritten_applied
                    or ext_modified
                    or shaping["shaped"]
                    or model_forced
                    or checkpoint_shaped
                    or strip_res["stripped"]
                    or reloc_res["relocated"]
                    or system_pinned_restored
                )
                else copy.deepcopy(body)
            )
            obs_target = (
                obs_body["response"]
                if codex_meta.get("nested_ws_response") and isinstance(obs_body.get("response"), dict)
                else obs_body
            )
            codex_chain_res = self.codex_chain_manager.process_outgoing_request(
                body=obs_target,
                session_pin_key=session_pin_key,
                codex_incremental=False,
                is_prewarm=is_prewarm_req,
                upstream_url=pretty_url,
                headers=req_headers,
                idle_seconds=idle_seconds,
                allow_reset=False,
            )

        prompt_improved = False
        if not is_helper and not is_checkpoint and isinstance(wrapper.get("contents"), list):
            prompt_improved = self._apply_prompt_improve_supplement(
                wrapper["contents"],
                method=method,
                host=host,
                path=path,
                pretty_url=pretty_url,
                headers=req_headers,
                body=body,
                wrapper=wrapper,
                session_key=session_key,
                fb_sid=fb_sid,
                workspace_cwd=raw_request_cwd,
            )
            if prompt_improved:
                ext_modified = True
                outcome.metadata["frostbyte_mitm"] = True

        if (
            rewritten_applied
            or ext_modified
            or prompt_improved
            or shaping["shaped"]
            or model_forced
            or checkpoint_shaped
            or strip_res["stripped"]
            or reloc_res["relocated"]
            or system_pinned_restored
            or codex_chain_reset
            or codex_cache_key_rotated
            or byom_sanitized
        ):
            if out_body_override is not None:
                out_body = out_body_override
            else:
                out_body = serialize_codex_request(wrapper, codex_meta) if codex_meta is not None else body
            outcome.rewritten_text = json.dumps(out_body, ensure_ascii=False, separators=(",", ":"))

        if codex_meta is not None and codex_rules:
            wire = json.loads(outcome.rewritten_text) if outcome.rewritten_text is not None else body
            before_size = len(json.dumps(wire, ensure_ascii=False, separators=(",", ":")))
            matched = strip_codex_payload(wire, codex_rules)
            if matched:
                outcome.rewritten_text = json.dumps(wire, ensure_ascii=False, separators=(",", ":"))
                strip_res["stripped_count_live"] = len(matched)
                strip_res["chars_removed"] += max(0, before_size - len(outcome.rewritten_text))

        if codex_meta is not None and raw_catalog is not None:
            skip_codex_catalog = (
                (is_prewarm_req and bool(self.codex_prompt_catalog._prev_hashes))
                or (codex_incremental and not raw_catalog.get("components"))
                or (not raw_catalog.get("components") and bool(self.codex_prompt_catalog._prev_hashes))
            )
            if not skip_codex_catalog:
                effective_wire = json.loads(outcome.rewritten_text) if outcome.rewritten_text is not None else body
                effective_wrapper, _ = parse_codex_request(effective_wire, codex_protocol)
                eff_catalog = inspect_prompt_components(effective_wrapper, effective_wrapper["contents"])
                effective_parts = hash_context_parts(effective_wrapper)
                prev_codex_snap = self._session_codex_ctx_snap.get(ctx_snap_key)
                next_codex_snap, diff_event = compute_context_diff(
                    prev_codex_snap,
                    effective_wrapper,
                    eff_catalog,
                    eff_sys_hash=effective_parts["sys_hash"],
                    eff_tools_hash=effective_parts["tools_hash"],
                    model=model_name,
                )
                self._session_codex_ctx_snap[ctx_snap_key] = next_codex_snap
                self._session_codex_ctx_snap.move_to_end(ctx_snap_key)
                while len(self._session_codex_ctx_snap) > 64:
                    self._session_codex_ctx_snap.popitem(last=False)
                if diff_event:
                    self._debug_req(method, host, path, f"CACHE-DIFF {diff_event['summary']}")
                self.codex_prompt_catalog.observe(
                    raw_catalog,
                    model=model_name,
                    raw_sys_hash=raw_parts["sys_hash"],
                    raw_tools_hash=raw_parts["tools_hash"],
                    eff_sys_hash=effective_parts["sys_hash"],
                    eff_tools_hash=effective_parts["tools_hash"],
                    chars_removed=int(strip_res["chars_removed"]),
                    disabled_ids=sorted(codex_rules),
                    cache_diff=diff_event,
                )

        msg_hashes: list[str] = []
        wire_msg_hashes: list[str] = []
        msg_thought_hashes: list[str] = []
        if not is_helper and not is_checkpoint and session_key and isinstance(wrapper.get("contents"), list):
            for _m in wrapper["contents"]:
                try:
                    _m_raw = json.dumps(_m, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
                    _m_wire = json.dumps(_m, ensure_ascii=False, separators=(",", ":"))
                except Exception:
                    _m_raw = str(_m)
                    _m_wire = _m_raw
                msg_hashes.append(hashlib.sha256(_m_raw.encode("utf-8", errors="replace")).hexdigest()[:16])
                wire_msg_hashes.append(hashlib.sha256(_m_wire.encode("utf-8", errors="replace")).hexdigest()[:16])
                _t_parts = (
                    [_p for _p in (_m.get("parts") or []) if isinstance(_p, dict) and _p.get("thought") is True]
                    if isinstance(_m, dict)
                    else []
                )
                if _t_parts:
                    try:
                        _t_blob = json.dumps(_t_parts, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
                    except Exception:
                        _t_blob = str(_t_parts)
                    msg_thought_hashes.append(hashlib.sha256(_t_blob.encode("utf-8", errors="replace")).hexdigest()[:12])
                else:
                    msg_thought_hashes.append("")

        _env_skip_body = {"request", "requestId", "contents", "systemInstruction", "tools", "toolConfig", "generationConfig"}
        _env_skip_wrap = {"contents", "systemInstruction", "tools", "toolConfig", "generationConfig", "labels"}
        _meta_cache_body_keys = ("model", "project")
        _meta_cache_wrapper_keys = ("model", "cachedContent")

        def _meta_short_hash(value: Any) -> str:
            try:
                _raw_v = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
            except Exception:
                _raw_v = str(value)
            return hashlib.sha256(_raw_v.encode("utf-8", errors="replace")).hexdigest()[:10]

        req_meta_parts: dict[str, str] = {}
        if isinstance(body, dict):
            for _k, _v in body.items():
                if str(_k) not in _env_skip_body:
                    req_meta_parts[f"body:{_k}"] = _meta_short_hash(_v)
        if isinstance(wrapper, dict):
            for _k, _v in wrapper.items():
                if str(_k) not in _env_skip_wrap:
                    req_meta_parts[f"wrapper:{_k}"] = _meta_short_hash(_v)
        _req_meta_obj = {
            "body": {k: body[k] for k in _meta_cache_body_keys if isinstance(body, dict) and k in body},
            "wrapper": {k: wrapper[k] for k in _meta_cache_wrapper_keys if isinstance(wrapper, dict) and k in wrapper},
        }
        try:
            _req_meta_raw = json.dumps(_req_meta_obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        except Exception:
            _req_meta_raw = str(_req_meta_obj)
        req_meta_hash = hashlib.sha256(_req_meta_raw.encode("utf-8", errors="replace")).hexdigest()[:12]

        _auth_val = _header_get(req_headers, "authorization").strip()
        auth_hash = hashlib.sha256(_auth_val.encode("utf-8", errors="replace")).hexdigest()[:12] if _auth_val else ""
        _routing_hdrs = sorted(
            (str(k).lower(), str(v))
            for k, v in req_headers.items()
            if str(k).lower().startswith(("x-goog-", "x-client-"))
            or str(k).lower() in {"chatgpt-account-id", "x-session-id", "x-codex-session-id", "conversation-id"}
        )
        hdr_hash = (
            hashlib.sha256(
                json.dumps(_routing_hdrs, ensure_ascii=False, separators=(",", ":")).encode("utf-8", errors="replace")
            ).hexdigest()[:12]
            if _routing_hdrs
            else ""
        )
        wire_rewritten = outcome.rewritten_text is not None
        wire_req_bytes = (
            len(outcome.rewritten_text.encode("utf-8"))
            if outcome.rewritten_text is not None
            else req_bytes
        )
        wire_telemetry: dict[str, Any] = {}
        try:
            from .dna_telemetry import observe_gemini_wire_payload

            wire_telemetry = observe_gemini_wire_payload(
                outcome.rewritten_text if outcome.rewritten_text is not None else body
            )
        except Exception:
            wire_telemetry = {}

        rewrite_ms = round((time.monotonic() - req_start_mono) * 1000.0, 2)
        outcome.metadata["frostbyte_req"] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "host": host,
            "path": path.split("?")[0],
            "model": model_name,
            "codex_protocol": codex_protocol,
            "transport": "websocket" if method == "WS" else "http",
            "is_helper": is_helper,
            "is_checkpoint": is_checkpoint,
            "messages": len(contents),
            "req_bytes": req_bytes,
            "wire_req_bytes": wire_req_bytes,
            "turn_kind": shaping["turn_kind"],
            "budget_shaped": shaping["shaped"],
            "shaping_reason": shaping["reason"],
            "thinking_budget_req": shaping["thinking_budget"],
            "thinking_level_req": shaping["thinking_level"],
            "max_output_tokens_req": shaping["max_output_tokens"],
            "mitm_rewritten": bool(rewritten_applied or (ext_modified and not codex_incremental)),
            "helper_condensed": helper_condensed,
            "session_key": session_key,
            "session_pin_key": session_pin_key,
            "session_id": session_id,
            "collab_session_id": collab_session_id,
            "rewrite_ms": rewrite_ms,
            "is_codex": codex_meta is not None,
            "is_prewarm": is_prewarm_req,
            "compacted": compacted_applied,
            "compact_boundary": compact_boundary,
            "codex_chain_reset": codex_chain_reset,
            "codex_chain_epoch": int(codex_chain_res.get("epoch", 0)) if codex_chain_res else 0,
            "codex_chain_prev_tokens": int(codex_chain_res.get("prev_tokens", 0)) if codex_chain_res else 0,
            "codex_chain_summary_mode": str(codex_chain_res.get("summary_mode") or "") if codex_chain_res else "",
            "stripped_count": (
                len(strip_res["stripped_ids"])
                + int(strip_res.get("stripped_count_live", 0))
                + int(strip_res.get("minified_tools", 0))
                + int(strip_res.get("compacted_manifests", 0))
            ),
            "stripped_chars": int(strip_res["chars_removed"]),
            "stripped_ids": strip_res["stripped_ids"][:12],
            "thought_signature_chars": breakdown["thought_signature_chars"],
            "thought_signature_count": breakdown["thought_signature_count"],
            "context_config_hash": context_config_hash,
            "idle_seconds": idle_seconds,
            "expiry_compacted": bool(int(expiry_res["stubs_count"]) > 0),
            "expiry_idle_sec": round(idle_seconds, 2) if idle_seconds is not None else None,
            "expiry_chars_before": int(expiry_res["raw_chars"]),
            "expiry_chars_after": int(expiry_res["out_chars"]),
            "expiry_saved_chars": int(expiry_res["saved_chars"]),
            "expiry_stubs_count": int(expiry_res["stubs_count"]),
            "expiry_stub_indices": list(expiry_res.get("stub_indices") or []),
            "restart_prune_stub_indices": list(restart_prune_res.get("stub_indices") or []),
            "restart_prune_model_summary_indices": list(restart_prune_res.get("model_summary_indices") or []),
            "msg_hashes": msg_hashes,
            "wire_msg_hashes": wire_msg_hashes,
            "msg_thought_hashes": msg_thought_hashes,
            "req_meta_hash": req_meta_hash,
            "req_meta_parts": req_meta_parts,
            "auth_hash": auth_hash,
            "hdr_hash": hdr_hash,
            "wire_rewritten": wire_rewritten,
            "wire_prefix_hash": wire_telemetry.get("wire_prefix_hash", ""),
            "wire_static_hash": wire_telemetry.get("wire_static_hash", ""),
            "wire_root_msg_hash": wire_telemetry.get("wire_root_msg_hash", ""),
            "wire_reasoning_effort": wire_telemetry.get("wire_reasoning_effort"),
            "wire_thinking_config": wire_telemetry.get("wire_thinking_config"),
            **context_parts,
            **cache_events,
            "start_mono": time.monotonic(),
        }

        return outcome

    def process_response(
        self,
        *,
        host: str,
        path: str,
        method: str = "POST",
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        raw_text: str | None = None,
        raw_content: bytes = b"",
        metadata: Mapping[str, Any] | None = None,
    ) -> ResponseOutcome:
        outcome = ResponseOutcome()
        resp_headers = dict(headers) if headers is not None else {}
        meta = dict(metadata) if metadata is not None else {}
        cfg_endpoint = meta.get("frostbyte_cfg_endpoint")
        quota_endpoint = meta.get("frostbyte_quota_endpoint")
        intel_endpoint = meta.get("frostbyte_intel_endpoint")
        codex_quota_endpoint = meta.get("frostbyte_codex_quota_endpoint")
        if codex_quota_endpoint:
            if int(status_code) == 200 and "json" in _header_get(resp_headers, "content-type").lower():
                try:
                    data = json.loads(raw_text if raw_text is not None else raw_content.decode("utf-8", errors="replace"))
                    if isinstance(data, dict):
                        self._record_codex_quota(
                            method=method,
                            host=host,
                            path=path,
                            endpoint=str(codex_quota_endpoint),
                            data=data,
                            headers=resp_headers,
                        )
                except (ValueError, UnicodeDecodeError) as exc:
                    self._debug_req(method, host, path, f"CODEX-QUOTA-CAPTURE parse err={exc}")
            return outcome

        if host in CODEX_TARGET_HOSTS and any(str(k).lower().startswith("x-codex-") for k in resp_headers):
            self._record_codex_quota(
                method=method,
                host=host,
                path=path,
                endpoint=path.split("?")[0],
                headers=resp_headers,
            )

        if cfg_endpoint or quota_endpoint or intel_endpoint:
            if int(status_code) == 200 and "json" in _header_get(resp_headers, "content-type").lower():
                try:
                    data = json.loads(raw_text if raw_text is not None else raw_content.decode("utf-8", errors="replace"))
                except (ValueError, UnicodeDecodeError) as exc:
                    if cfg_endpoint:
                        self._debug_req(method, host, path, f"NATIVE-CHECKPOINT parse err={exc}")
                    if quota_endpoint:
                        self._debug_req(method, host, path, f"QUOTA-CAPTURE parse err={exc}")
                    return outcome

                if intel_endpoint or cfg_endpoint or quota_endpoint:
                    self.server_intel.observe_control_endpoint(
                        endpoint=str(intel_endpoint or cfg_endpoint or quota_endpoint),
                        data=data,
                        headers=resp_headers,
                    )

                if quota_endpoint:
                    try:
                        q_upd = extract_antigravity_quota(str(quota_endpoint), data)
                        m_dir = self._mitm_dir
                        merged_q = merge_quota_state(load_quota_state(m_dir), q_upd)
                        save_quota_state(m_dir, merged_q)
                        q5 = merged_q.get("five_hour") or {}
                        q1w = merged_q.get("one_week") or {}
                        tier_name = (merged_q.get("tier") or {}).get("name") or "-"
                        keys_preview = list(data.keys())[:10] if isinstance(data, dict) else type(data).__name__
                        self._debug_req(
                            method, host, path,
                            f"QUOTA-CAPTURE ep={str(quota_endpoint).split(':')[-1]} "
                            f"5h={q5.get('remaining_pct')}% 1w={q1w.get('remaining_pct')}% "
                            f"groups={len(merged_q.get('groups') or [])} models={len(merged_q.get('models') or [])} "
                            f"tier={tier_name!r} keys={keys_preview}",
                        )
                    except Exception as exc:
                        self._debug_req(method, host, path, f"QUOTA-CAPTURE err={exc}")

                if cfg_endpoint:
                    allow_native_cp = self.compactor_priority not in {"frostbyte_only", "off"}
                    cp_res: dict[str, Any] = {"rewritten": False}
                    if allow_native_cp:
                        _, cp_res = rewrite_native_checkpoint_config(
                            data,
                            max_token_limit=self.native_checkpoint_max_tokens,
                            token_threshold=self.native_checkpoint_token_threshold,
                            checkpoint_model=self.native_checkpoint_model,
                            strip_snapshots=self.native_checkpoint_strip_snapshots,
                        )
                    fc_res: dict[str, Any] = {"rewritten": False}
                    if self.ambient_skill_desc_max_chars > 0:
                        _, fc_res = rewrite_fetch_config_flags(
                            data,
                            ambient_skill_desc_max_chars=self.ambient_skill_desc_max_chars,
                        )
                    if cp_res.get("rewritten") or fc_res.get("rewritten"):
                        outcome.rewritten_text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                    if cp_res.get("rewritten"):
                        self.stats["native_checkpoint_rewrites"] += 1
                        orig_preview = json.dumps(cp_res.get("originals", [])[:4], ensure_ascii=False, separators=(",", ":"))
                        self._debug_req(
                            method, host, path,
                            f"NATIVE-CHECKPOINT rewrite targets={cp_res['targets'][:8]} "
                            f"max={cp_res['max_token_limit']} thresh={cp_res['token_threshold']} "
                            f"model={cp_res.get('checkpoint_model', '')!r} strip_snap={cp_res.get('strip_snapshots')} orig={orig_preview}",
                        )
                    if fc_res.get("rewritten"):
                        self.stats["fetch_config_rewrites"] += 1
                        fc_orig_preview = json.dumps(fc_res.get("originals", [])[:4], ensure_ascii=False, separators=(",", ":"))
                        self._debug_req(
                            method, host, path,
                            f"FETCH-CONFIG rewrite targets={fc_res['targets'][:8]} "
                            f"ambient_skill_max={fc_res.get('ambient_skill_desc_max_chars')} orig={fc_orig_preview}",
                        )
                    if not cp_res.get("rewritten") and not fc_res.get("rewritten"):
                        keys_preview = list(data.keys())[:10] if isinstance(data, dict) else type(data).__name__
                        self._debug_req(method, host, path, f"NATIVE-CHECKPOINT no match keys={keys_preview}")

                # FrostByte BYOM catalog & Orchestrator role injection (no binary patching).
                if isinstance(data, dict):
                    try:
                        from frostbyte.byom.catalog import (
                            inject_byom_models_into_catalog,
                            inject_orchestrator_roles,
                        )
                        from frostbyte.byom.config import load_byom_config

                        byom_cfg = load_byom_config(self._mitm_dir)
                        if byom_cfg.has_active_models():
                            ep_low = path.lower()
                            byom_changed = False
                            if "fetchavailablemodels" in ep_low:
                                cgpt_quota = None
                                try:
                                    from frostbyte.byom.chatgpt_auth import ChatGPTAuthManager

                                    cgpt_mgr = ChatGPTAuthManager(self._mitm_dir)
                                    cgpt_quota = cgpt_mgr.load_cached_quota()
                                    if cgpt_quota is None and cgpt_mgr.load_account() is not None:
                                        threading.Thread(
                                            target=lambda: cgpt_mgr.fetch_quota(force=True, timeout=8.0),
                                            daemon=True,
                                        ).start()
                                except Exception:
                                    cgpt_quota = None
                                injected = inject_byom_models_into_catalog(
                                    data,
                                    byom_cfg,
                                    chatgpt_quota=cgpt_quota,
                                    native_checkpoint_max_tokens=self.native_checkpoint_max_tokens,
                                )
                                if injected > 0:
                                    byom_changed = True
                                    self._debug_req(method, host, path, f"BYOM-CATALOG injected={injected}")
                            elif "listexperiments" in ep_low or "fetchconfig" in ep_low:
                                if inject_orchestrator_roles(data, byom_cfg):
                                    byom_changed = True
                                    self._debug_req(method, host, path, "BYOM-ORCHESTRATOR roles injected")
                            if byom_changed:
                                outcome.rewritten_text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                    except Exception as exc:
                        self._debug_req(method, host, path, f"BYOM-CATALOG err={exc}")
            return outcome

        req_meta = meta.get("frostbyte_req")
        if not isinstance(req_meta, dict):
            return outcome
        collector = meta.get("frostbyte_sse")
        if isinstance(collector, SSEUsageCollector):
            usage = collector.summary()
        else:
            cenc = _header_get(resp_headers, "content-encoding")
            collector = SSEUsageCollector(content_encoding=cenc)
            usage = collector.feed_json_bytes(
                raw_content or (raw_text or "").encode("utf-8", errors="replace")
            )

        codex_response_id = ""
        if req_meta.get("is_codex"):
            codex_response_id = collector.response_id or self._extract_response_id(
                raw_text=raw_text, raw_content=raw_content
            )
        elapsed_ms = max(0, int((time.monotonic() - req_meta["start_mono"]) * 1000))
        status_code = int(status_code)
        if status_code == 200 and req_meta.get("session_key") is not None:
            skey = req_meta["session_key"]
            if not req_meta.get("is_prewarm"):
                self._last_session_response_ts[skey] = time.monotonic()
                self._last_session_response_wall[skey] = time.time()
                self._save_session_activity()
            if req_meta.get("is_codex"):
                if codex_response_id:
                    if req_meta.get("is_prewarm"):
                        self._record_codex_prewarm_resp(codex_response_id)
                    if req_meta.get("session_pin_key"):
                        self._record_codex_resp_session(codex_response_id, str(req_meta["session_pin_key"]))
                if req_meta.get("session_pin_key"):
                    output_items = collector.output_items if isinstance(collector, SSEUsageCollector) else []
                    if not output_items and (raw_text or raw_content):
                        try:
                            raw_obj = json.loads(
                                raw_text if raw_text is not None else raw_content.decode("utf-8", errors="replace")
                            )
                            if isinstance(raw_obj, dict):
                                r_inner = raw_obj.get("response") if isinstance(raw_obj.get("response"), dict) else raw_obj
                                if isinstance(r_inner.get("output"), list):
                                    output_items = [it for it in r_inner["output"] if isinstance(it, dict)]
                        except Exception:
                            pass
                    self.codex_chain_manager.observe_response(
                        session_pin_key=str(req_meta["session_pin_key"]),
                        response_id=codex_response_id,
                        prompt_tokens=int(usage.get("prompt_tokens") or 0),
                        output_items=output_items,
                        is_prewarm=bool(req_meta.get("is_prewarm")),
                    )
        if status_code == 200:
            if req_meta.get("is_checkpoint"):
                record_compaction_epoch(self._mitm_dir.parent / "cache")
            if req_meta["budget_shaped"]:
                if req_meta.get("is_helper") or req_meta.get("is_checkpoint"):
                    self._helper_shaping_succeeded_count += 1
                else:
                    self._shaping_succeeded_count += 1
            if req_meta.get("stripped_count", 0) > 0:
                self._strip_succeeded_count += 1
        if req_meta["budget_shaped"] and status_code == 400:
            if (req_meta.get("is_helper") or req_meta.get("is_checkpoint")) and not self._helper_shaping_disabled_reason:
                if self._helper_shaping_succeeded_count == 0:
                    self._helper_shaping_disabled_reason = f"upstream 400 on {req_meta['shaping_reason']}"
                    self._debug_req(method, host, path, f"AUTO-DISABLED helper budget shaping: {self._helper_shaping_disabled_reason}")
                else:
                    self._debug_req(
                        method,
                        host,
                        path,
                        f"SHAPING-400-IGNORED helper (proven_200={self._helper_shaping_succeeded_count}): {req_meta['shaping_reason']}",
                    )
            elif not req_meta.get("is_helper") and not req_meta.get("is_checkpoint") and not self._shaping_disabled_reason:
                if self._shaping_succeeded_count == 0:
                    self._shaping_disabled_reason = f"upstream 400 on {req_meta['shaping_reason']}"
                    self._debug_req(method, host, path, f"AUTO-DISABLED budget shaping: {self._shaping_disabled_reason}")
                else:
                    self._debug_req(
                        method,
                        host,
                        path,
                        f"SHAPING-400-IGNORED (proven_200={self._shaping_succeeded_count}): {req_meta['shaping_reason']}",
                    )
        if req_meta.get("compacted") and not req_meta.get("codex_chain_reset") and status_code == 400 and not self._compact_disabled_reason:
            self._compact_disabled_reason = f"upstream 400 at compact_boundary={req_meta.get('compact_boundary', 0)}"
            self._debug_req(method, host, path, f"AUTO-DISABLED auto_compact: {self._compact_disabled_reason}")
        if req_meta.get("codex_chain_reset") and status_code == 400 and not self._codex_chain_reset_disabled_reason:
            if req_meta.get("session_pin_key"):
                self.codex_chain_manager.rollback_failed_reset(str(req_meta["session_pin_key"]))
            self._codex_chain_reset_disabled_reason = (
                f"upstream 400 on codex_chain_reset epoch={req_meta.get('codex_chain_epoch', 0)}"
            )
            self._debug_req(method, host, path, f"AUTO-DISABLED codex_chain_reset: {self._codex_chain_reset_disabled_reason}")
        if req_meta.get("helper_condensed") and status_code == 400 and not (req_meta.get("is_helper") and req_meta.get("budget_shaped")) and not self._helper_disabled_reason:
            self._helper_disabled_reason = f"upstream 400 on helper condense ({req_meta.get('model') or '-'})"
            self._debug_req(method, host, path, f"AUTO-DISABLED helper condense: {self._helper_disabled_reason}")
        if req_meta.get("stripped_count", 0) > 0 and status_code == 400 and not self._strip_disabled_reason:
            if self._strip_succeeded_count == 0:
                self._strip_disabled_reason = f"upstream 400 on stripped prompt ({req_meta.get('stripped_ids', [])[:4]})"
                self._debug_req(method, host, path, f"AUTO-DISABLED prompt stripping: {self._strip_disabled_reason}")
            else:
                self._debug_req(
                    method,
                    host,
                    path,
                    f"STRIP-400-IGNORED (proven_200={self._strip_succeeded_count}): kept prompt stripping active to protect warm prefix cache",
                )

        cache_drop_reason = ""
        wire_identical_drop: bool | None = None
        auth_changed_drop = False
        headers_changed_drop = False
        if (
            status_code == 200
            and not req_meta.get("is_helper")
            and not req_meta.get("is_checkpoint")
            and not req_meta.get("is_prewarm")
            and req_meta.get("session_key")
        ):
            skey = str(req_meta["session_key"])
            curr_ct = int(usage.get("cached_tokens") or 0)
            curr_hashes = list(req_meta.get("msg_hashes") or [])
            lane_root = curr_hashes[0] if curr_hashes else "empty"
            tracks = self._session_cache_tracks.setdefault(skey, OrderedDict())
            prev_snap = tracks.get(lane_root)
            idle_sec = req_meta.get("idle_seconds")
            _base_cache_ttl = float(self.idle_compact_ttl_sec) if float(self.idle_compact_ttl_sec or 0) > 0 else 300.0
            _model_ttl_sec, _ = self._resolve_model_cache_ttl_sec(req_meta.get("model"))
            cache_ttl_sec = min(_base_cache_ttl, float(_model_ttl_sec))
            lane_rewritten = bool(
                req_meta.get("prefix_advanced")
                or req_meta.get("prefix_fresh")
                or req_meta.get("prefix_extended")
                or req_meta.get("compacted")
                or req_meta.get("compact_new_epoch")
            )
            now_wall_lane = time.time()
            prev_snap_updated_at = prev_snap.get("updated_at") if isinstance(prev_snap, dict) else None
            prev_snap_is_stale = bool(
                isinstance(prev_snap_updated_at, (int, float))
                and prev_snap_updated_at > 0
                and (now_wall_lane - float(prev_snap_updated_at)) >= cache_ttl_sec
            )
            if (prev_snap is None or prev_snap_is_stale) and tracks:
                best_warm_root: str | None = None
                best_warm_ts = -1.0
                for old_root in reversed(list(tracks.keys())):
                    if old_root == lane_root:
                        continue
                    cand_snap = tracks.get(old_root)
                    if not isinstance(cand_snap, dict):
                        continue
                    if (
                        cand_snap.get("sys_hash") != req_meta.get("sys_hash")
                        or cand_snap.get("tools_hash") != req_meta.get("tools_hash")
                        or cand_snap.get("gen_hash") != req_meta.get("gen_hash")
                        or cand_snap.get("context_config_hash") != req_meta.get("context_config_hash")
                    ):
                        continue
                    if int(cand_snap.get("cached_tokens") or 0) <= 0:
                        continue
                    snap_updated_at = cand_snap.get("updated_at")
                    if isinstance(snap_updated_at, (int, float)) and snap_updated_at > 0:
                        if (now_wall_lane - float(snap_updated_at)) >= cache_ttl_sec:
                            continue
                        cand_ts = float(snap_updated_at)
                    elif lane_rewritten and idle_sec is not None:
                        if float(idle_sec) >= cache_ttl_sec:
                            continue
                        cand_ts = 0.0
                    else:
                        continue
                    if cand_ts > best_warm_ts:
                        best_warm_ts = cand_ts
                        best_warm_root = old_root
                if best_warm_root is not None:
                    if lane_rewritten:
                        prev_snap = tracks.pop(best_warm_root)
                    elif prev_snap_is_stale:
                        # Lane flipped back to a TTL-expired root while another lane was warm:
                        # compare against the recently warm lane so msg[0]_changed is diagnosed
                        # instead of falsely blaming upstream_eviction on a stale track.
                        prev_snap = tracks.get(best_warm_root)
                        prev_snap_is_stale = False
                    elif prev_snap is None:
                        # Brand-new msg[0] hash mid-session while sharing the same conversation history
                        # (msg[1] identical and message count non-shrinking): adopt warm track so
                        # cache_drop_reason is accurately diagnosed as msg[0]_changed.
                        cand_snap_warm = tracks.get(best_warm_root)
                        cand_hashes = list(cand_snap_warm.get("msg_hashes") or []) if isinstance(cand_snap_warm, dict) else []
                        if len(curr_hashes) >= len(cand_hashes) >= 2 and curr_hashes[1] == cand_hashes[1]:
                            prev_snap = tracks.pop(best_warm_root)
                elif prev_snap_is_stale:
                    # Matched lane is TTL-expired and no other lane is warm.
                    prev_snap = None
            if prev_snap is None and req_meta.get("session_id"):
                _curr_sid = str(req_meta.get("session_id") or "")
                _curr_model_diag = str(usage.get("model") or req_meta.get("model") or "")
                _best_cross_snap: dict[str, Any] | None = None
                _best_cross_ts = -1.0
                for other_skey, other_tracks in self._session_cache_tracks.items():
                    if other_skey == skey or not isinstance(other_tracks, dict):
                        continue
                    cand_snap = other_tracks.get(lane_root)
                    if not isinstance(cand_snap, dict):
                        continue
                    if str(cand_snap.get("session_id") or "") != _curr_sid:
                        continue
                    _cand_model = str(cand_snap.get("model") or "")
                    if _curr_model_diag and _cand_model and _cand_model != _curr_model_diag:
                        continue
                    if int(cand_snap.get("cached_tokens") or 0) <= 0:
                        continue
                    _cand_ts = cand_snap.get("updated_at")
                    if not isinstance(_cand_ts, (int, float)) or _cand_ts <= 0:
                        continue
                    if (now_wall_lane - float(_cand_ts)) >= cache_ttl_sec:
                        continue
                    if float(_cand_ts) > _best_cross_ts:
                        _best_cross_ts = float(_cand_ts)
                        _best_cross_snap = cand_snap
                if _best_cross_snap is not None:
                    prev_snap = _best_cross_snap
            prev_ct = int(prev_snap.get("cached_tokens") or 0) if prev_snap is not None else 0
            prev_peak_ct = int(prev_snap.get("peak_cached_tokens") or 0) if prev_snap is not None else 0
            prev_peak_at = prev_snap.get("peak_updated_at") if prev_snap is not None else None
            now_wall_drop = time.time()
            if (
                prev_peak_ct > prev_ct
                and (
                    not isinstance(prev_peak_at, (int, float))
                    or prev_peak_at <= 0
                    or (now_wall_drop - float(prev_peak_at)) < cache_ttl_sec
                )
            ):
                prev_ct_eff = prev_peak_ct
            else:
                prev_ct_eff = prev_ct
            prev_recent_pts = [
                int(x)
                for x in (prev_snap.get("recent_prompt_tokens") or [])
                if isinstance(x, (int, float)) and int(x) > 0
            ][-16:] if prev_snap is not None else []
            conn_info = meta.get("frostbyte_conn") if isinstance(meta.get("frostbyte_conn"), dict) else {}
            curr_server_conn_id = str(conn_info.get("server_conn_id") or "")
            curr_server_peer = str(conn_info.get("server_peer") or "")
            prev_server_conn_id = str(prev_snap.get("server_conn_id") or "") if prev_snap is not None else ""
            conn_changed = bool(curr_server_conn_id and prev_server_conn_id and curr_server_conn_id != prev_server_conn_id)
            prev_server_alpn = str(prev_snap.get("server_alpn") or "") if (prev_snap is not None and not conn_changed) else ""
            curr_server_alpn = str(conn_info.get("server_alpn") or "") or prev_server_alpn
            prev_meta_parts = (
                prev_snap.get("req_meta_parts")
                if prev_snap is not None and isinstance(prev_snap.get("req_meta_parts"), dict)
                else {}
            )
            curr_meta_parts = req_meta.get("req_meta_parts") if isinstance(req_meta.get("req_meta_parts"), dict) else {}
            meta_changed = sorted(
                k for k in (set(prev_meta_parts) | set(curr_meta_parts))
                if prev_meta_parts.get(k) != curr_meta_parts.get(k)
            )
            if (
                prev_snap is not None
                and prev_ct_eff > 0
                and (curr_ct == 0 or (prev_ct_eff >= 10_000 and curr_ct < int(prev_ct_eff * 0.7)))
                and (idle_sec is None or float(idle_sec) < cache_ttl_sec)
            ):
                auth_changed_drop = bool(
                    prev_snap.get("auth_hash") is not None
                    and req_meta.get("auth_hash") != prev_snap.get("auth_hash")
                )
                headers_changed_drop = bool(
                    prev_snap.get("hdr_hash") is not None
                    and req_meta.get("hdr_hash") != prev_snap.get("hdr_hash")
                )
                if req_meta.get("sys_hash") != prev_snap.get("sys_hash"):
                    cache_drop_reason = "system_changed"
                elif req_meta.get("tools_hash") != prev_snap.get("tools_hash"):
                    cache_drop_reason = "tools_changed"
                elif req_meta.get("gen_hash") != prev_snap.get("gen_hash"):
                    cache_drop_reason = "generationConfig_changed"
                elif req_meta.get("prefix_fresh"):
                    cache_drop_reason = "prefix_rewritten_fresh"
                elif req_meta.get("compact_new_epoch"):
                    cache_drop_reason = "compact_new_epoch"
                elif req_meta.get("compact_boundary") != prev_snap.get("compact_boundary"):
                    cache_drop_reason = "compact_boundary_changed"
                elif req_meta.get("prefix_advanced"):
                    cache_drop_reason = "prefix_rewritten"
                elif (
                    prev_snap.get("req_meta_hash") is not None
                    and req_meta.get("req_meta_hash") != prev_snap.get("req_meta_hash")
                ):
                    cache_drop_reason = "request_meta_changed"
                elif (
                    prev_snap.get("wire_rewritten") is not None
                    and req_meta.get("wire_rewritten") != prev_snap.get("wire_rewritten")
                ):
                    cache_drop_reason = "wire_format_changed"
                else:
                    prev_hashes = list(prev_snap.get("msg_hashes") or [])
                    prev_wire_hashes = list(prev_snap.get("wire_msg_hashes") or [])
                    curr_wire_hashes = list(req_meta.get("wire_msg_hashes") or [])
                    if len(curr_hashes) < len(prev_hashes):
                        cache_drop_reason = f"messages_shrunk({len(prev_hashes)}->{len(curr_hashes)})"
                    else:
                        mismatch_idx = next(
                            (
                                idx
                                for idx in range(min(len(prev_hashes), len(curr_hashes)))
                                if prev_hashes[idx] != curr_hashes[idx]
                            ),
                            None,
                        )
                        prefix_limit = (
                            len(prev_hashes)
                            if len(curr_hashes) > len(prev_hashes)
                            else max(0, len(prev_hashes) - 1)
                        )
                        _restart_idxs = set(req_meta.get("restart_prune_stub_indices") or []) | set(
                            req_meta.get("restart_prune_model_summary_indices") or []
                        )
                        _expiry_idxs = set(
                            req_meta.get("expiry_prune_stub_indices")
                            or req_meta.get("expiry_stub_indices")
                            or []
                        )
                        _prev_th = list(prev_snap.get("msg_thought_hashes") or [])
                        _curr_th = list(req_meta.get("msg_thought_hashes") or [])

                        def _classify_mismatch(idx: int, *, wire_only: bool = False) -> str:
                            if idx in _restart_idxs:
                                return f"msg[{idx}]_restart_deep_prune"
                            if idx in _expiry_idxs:
                                return f"msg[{idx}]_expiry_compact"
                            if idx < len(_prev_th) and idx < len(_curr_th):
                                if _prev_th[idx] and not _curr_th[idx]:
                                    return f"msg[{idx}]_thoughts_dropped"
                            elif req_meta.get("thoughts_dropped"):
                                return f"msg[{idx}]_thoughts_dropped"
                            if wire_only:
                                if req_meta.get("tail_rewritten"):
                                    return f"msg[{idx}]_tail_rewritten"
                                return f"msg[{idx}]_keyorder_changed"
                            return f"msg[{idx}]_changed"

                        if mismatch_idx is not None and mismatch_idx < prefix_limit:
                            cache_drop_reason = _classify_mismatch(mismatch_idx, wire_only=False)
                        else:
                            wire_mismatch_idx = (
                                next(
                                    (
                                        idx
                                        for idx in range(min(len(prev_wire_hashes), len(curr_wire_hashes), prefix_limit))
                                        if prev_wire_hashes[idx] != curr_wire_hashes[idx]
                                    ),
                                    None,
                                )
                                if prev_wire_hashes and len(curr_wire_hashes) == len(curr_hashes)
                                else None
                            )
                            if wire_mismatch_idx is not None:
                                cache_drop_reason = _classify_mismatch(wire_mismatch_idx, wire_only=True)
                            else:
                                if curr_ct > 0 and any(
                                    ep >= 10_000 and abs(ep - curr_ct) <= 16
                                    for ep in prev_recent_pts
                                ):
                                    cache_drop_reason = "upstream_replica_drift"
                                else:
                                    cache_drop_reason = "upstream_eviction"
                wire_identical_drop = cache_drop_reason in ("upstream_eviction", "upstream_replica_drift")
                self._debug_req(
                    method,
                    host,
                    path,
                    f"CACHE-DROP-DIFF sess={req_meta.get('session_id') or '-'} "
                    f"reason={cache_drop_reason} prev_ct={prev_ct_eff} curr_ct={curr_ct} "
                    f"pt={usage.get('prompt_tokens')} idle={idle_sec} "
                    f"wire_identical={wire_identical_drop}"
                    f" auth_changed={auth_changed_drop}"
                    + (f" headers_changed={headers_changed_drop}" if headers_changed_drop else "")
                    + (f" server_conn={curr_server_conn_id}" if curr_server_conn_id else "")
                    + (f" peer={curr_server_peer}" if curr_server_peer else "")
                    + (f" alpn={curr_server_alpn}" if curr_server_alpn else "")
                    + (f" conn_changed={conn_changed}" if curr_server_conn_id and prev_server_conn_id else "")
                    + (f" meta_changed={','.join(meta_changed[:4])}" if meta_changed else ""),
                )
            curr_pt_val = int(usage.get("prompt_tokens") or 0)
            if curr_pt_val > 0 and (not prev_recent_pts or prev_recent_pts[-1] != curr_pt_val):
                prev_recent_pts.append(curr_pt_val)
            next_recent_pts = prev_recent_pts[-16:]
            is_upstream_drop_r = cache_drop_reason in ("upstream_eviction", "upstream_replica_drift")
            _evict_sk = req_meta.get("session_key")
            if isinstance(_evict_sk, tuple):
                if cache_drop_reason == "upstream_eviction":
                    self._server_evicted_sessions.add(_evict_sk)
                elif curr_pt_val > 0 and curr_ct >= int(0.7 * max(1, min(curr_pt_val, int((prev_snap or {}).get("prompt_tokens") or curr_pt_val)))):
                    self._server_evicted_sessions.discard(_evict_sk)
            if is_upstream_drop_r:
                next_peak_ct = prev_ct_eff
                next_peak_at = (
                    float(prev_peak_at)
                    if isinstance(prev_peak_at, (int, float)) and prev_peak_at > 0
                    else now_wall_drop
                )
            elif cache_drop_reason or lane_rewritten:
                next_peak_ct = curr_ct
                next_peak_at = now_wall_drop
            else:
                next_peak_ct = max(curr_ct, prev_ct_eff)
                next_peak_at = now_wall_drop
            new_snap = {
                "session_id": str(req_meta.get("session_id") or ""),
                "model": str(usage.get("model") or req_meta.get("model") or ""),
                "sys_hash": req_meta.get("sys_hash"),
                "tools_hash": req_meta.get("tools_hash"),
                "gen_hash": req_meta.get("gen_hash"),
                "context_config_hash": req_meta.get("context_config_hash"),
                "updated_at": now_wall_drop,
                "compact_boundary": req_meta.get("compact_boundary"),
                "req_meta_hash": req_meta.get("req_meta_hash"),
                "req_meta_parts": dict(req_meta.get("req_meta_parts") or {}),
                "wire_rewritten": req_meta.get("wire_rewritten"),
                "auth_hash": req_meta.get("auth_hash"),
                "hdr_hash": req_meta.get("hdr_hash"),
                "msg_hashes": curr_hashes,
                "wire_msg_hashes": list(req_meta.get("wire_msg_hashes") or []),
                "msg_thought_hashes": list(req_meta.get("msg_thought_hashes") or []),
                "cached_tokens": curr_ct,
                "peak_cached_tokens": next_peak_ct,
                "peak_updated_at": next_peak_at,
                "recent_prompt_tokens": next_recent_pts,
                "server_conn_id": curr_server_conn_id or prev_server_conn_id,
                "server_peer": curr_server_peer or (str(prev_snap.get("server_peer") or "") if prev_snap else ""),
                "server_alpn": curr_server_alpn,
            }
            tracks[lane_root] = new_snap
            tracks.move_to_end(lane_root)
            while len(tracks) > 16:
                tracks.popitem(last=False)
            self._session_cache_snap[skey] = new_snap
            if len(self._session_cache_snap) > 64:
                evicted_skey = next(iter(self._session_cache_snap))
                self._session_cache_snap.pop(evicted_skey, None)
                self._session_cache_tracks.pop(evicted_skey, None)
            self._save_session_cache_tracks()

        entry = {
            "ts": req_meta["ts"],
            "host": req_meta["host"],
            "path": req_meta["path"],
            "model": usage.get("model_version") or req_meta["model"],
            "is_helper": bool(req_meta.get("is_helper")),
            "is_checkpoint": bool(req_meta.get("is_checkpoint")),
            "status_code": status_code,
            "elapsed_ms": elapsed_ms,
            "rewrite_ms": req_meta.get("rewrite_ms"),
            "session_id": req_meta.get("session_id") or "",
            "collab_session_id": req_meta.get("collab_session_id") or "",
            "messages": req_meta["messages"],
            "turn_kind": req_meta["turn_kind"],
            "budget_shaped": req_meta["budget_shaped"],
            "shaping_reason": req_meta["shaping_reason"],
            "thinking_budget_req": req_meta["thinking_budget_req"],
            "thinking_level_req": req_meta["thinking_level_req"],
            "max_output_tokens_req": req_meta["max_output_tokens_req"],
            "mitm_rewritten": req_meta["mitm_rewritten"],
            "wire_rewritten": req_meta.get("wire_rewritten"),
            "req_bytes": req_meta.get("req_bytes"),
            "wire_req_bytes": req_meta.get("wire_req_bytes"),
            "transport": req_meta.get("transport"),
            "compacted": bool(req_meta.get("compacted")),
            "compact_boundary": int(req_meta.get("compact_boundary", 0)),
            "stripped_count": int(req_meta.get("stripped_count", 0)),
            "stripped_chars": int(req_meta.get("stripped_chars", 0)),
            "thought_signature_chars": int(req_meta.get("thought_signature_chars", 0)),
            "thought_signature_count": int(req_meta.get("thought_signature_count", 0)),
            "context_config_hash": req_meta["context_config_hash"],
            "cache_drop_reason": cache_drop_reason or None,
            **({
                "wire_identical": bool(wire_identical_drop),
                "auth_changed": bool(auth_changed_drop),
                **({"headers_changed": True} if headers_changed_drop else {}),
            } if cache_drop_reason else {}),
            **{k: req_meta.get(k) for k in (
                "sys_hash", "tools_hash", "gen_hash", "prefix_advanced", "tail_rewritten", "compact_new_epoch",
                "wire_prefix_hash", "wire_static_hash", "wire_root_msg_hash", "wire_reasoning_effort",
            )},
            **({"wire_thinking_config": req_meta["wire_thinking_config"]} if req_meta.get("wire_thinking_config") else {}),
            "prompt_tokens": usage["prompt_tokens"],
            "cached_tokens": usage["cached_tokens"],
            "candidates_tokens": usage["candidates_tokens"],
            "thoughts_tokens": usage["thoughts_tokens"],
            "output_tokens": usage["output_tokens"],
            "total_tokens": usage["total_tokens"],
            "finish_reason": usage["finish_reason"],
            "has_function_call": usage["has_function_call"],
            "has_thought_parts": usage["has_thought_parts"],
            "response_bytes": usage["response_bytes"],
        }
        if re.fullmatch(r"resp_[A-Za-z0-9_-]{1,128}", codex_response_id):
            # Codex rollout token_usage_record carries the same provider response ID.
            entry["codex_response_id"] = codex_response_id
        conn_meta = meta.get("frostbyte_conn") if isinstance(meta.get("frostbyte_conn"), dict) else {}
        alpn_val = str(conn_meta.get("server_alpn") or "")
        if not alpn_val and conn_meta.get("server_conn_id") and "curr_server_alpn" in locals():
            alpn_val = curr_server_alpn
        entry["server_alpn"] = alpn_val or None
        if conn_meta.get("server_conn_id"):
            entry["server_conn_id"] = str(conn_meta["server_conn_id"])
            if conn_meta.get("server_peer"):
                entry["server_peer"] = str(conn_meta["server_peer"])
            if status_code == 200 and req_meta.get("session_key") and "conn_changed" in locals():
                entry["conn_changed"] = bool(conn_changed)
        self.server_intel.observe_content_response(
            host=host,
            path=path,
            status_code=status_code,
            headers=resp_headers,
            usage=usage,
            req_meta=req_meta,
            cache_drop_reason=cache_drop_reason or None,
        )
        self._record_usage(entry)
        self._maybe_trigger_collab_watchdog(entry)
        outcome.usage_entry = entry
        self._debug_req(
            method, host, path,
            f"usage status={entry['status_code']} turn={entry['turn_kind']} "
            f"prompt={entry['prompt_tokens']} cached={entry['cached_tokens']} "
            f"out={entry['candidates_tokens']} thoughts={entry['thoughts_tokens']} "
            f"ms={elapsed_ms}",
        )
        return outcome

    def process_error(
        self,
        *,
        host: str,
        path: str,
        method: str = "POST",
        error_msg: str = "",
        status_code: int = 0,
        metadata: Any = None,
    ) -> dict[str, Any] | None:
        meta = dict(metadata) if metadata is not None else {}
        if meta.get("frostbyte_short_circuited") or meta.get("frostbyte_error_recorded"):
            return None
        clean_err = " ".join(str(error_msg or "upstream_error").split())[:240]
        req_meta = meta.get("frostbyte_req")
        if not isinstance(req_meta, dict):
            if error_msg and any(
                h == host or host.endswith("." + h)
                for h in (TARGET_HOSTS | CODEX_TARGET_HOSTS | {"aicode.googleapis.com", "antigravity.googleapis.com"})
            ):
                self._debug_req(method, host, path, f"UPSTREAM-ERROR status={int(status_code or 0)} err={clean_err}")
            return None
        if isinstance(metadata, dict) or hasattr(metadata, "__setitem__"):
            try:
                metadata["frostbyte_error_recorded"] = True
            except Exception:
                pass
        self.stats["errors"] = int(self.stats.get("errors", 0)) + 1
        collector = meta.get("frostbyte_sse")
        usage = (
            collector.summary()
            if isinstance(collector, SSEUsageCollector)
            else {
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "candidates_tokens": 0,
                "thoughts_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "finish_reason": None,
                "has_function_call": False,
                "has_thought_parts": False,
                "response_bytes": 0,
                "model_version": "",
            }
        )
        elapsed_ms = max(0, int((time.monotonic() - float(req_meta.get("start_mono") or time.monotonic())) * 1000))
        eff_status = int(status_code or 0)
        drop_tag = f"upstream_error:{clean_err[:64]}"
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "host": host,
            "path": path.split("?")[0],
            "model": usage.get("model_version") or req_meta["model"],
            "codex_protocol": req_meta.get("codex_protocol", ""),
            "is_helper": bool(req_meta.get("is_helper")),
            "is_checkpoint": bool(req_meta.get("is_checkpoint")),
            "session_key": list(req_meta["session_key"]) if req_meta.get("session_key") else None,
            "session_id": str(req_meta.get("session_id") or ""),
            "collab_session_id": str(req_meta.get("collab_session_id") or ""),
            "idle_sec": round(req_meta["idle_seconds"], 1) if req_meta.get("idle_seconds") is not None else None,
            "status_code": eff_status,
            "disconnect_stage": (
                "pre_first_byte"
                if (eff_status == 0 and int(usage.get("response_bytes") or 0) == 0)
                else "post_first_byte"
            ),
            "error": clean_err,
            "elapsed_ms": elapsed_ms,
            "messages": req_meta["messages"],
            "req_bytes": req_meta["req_bytes"],
            "wire_req_bytes": req_meta.get("wire_req_bytes"),
            "wire_rewritten": req_meta.get("wire_rewritten"),
            "transport": req_meta.get("transport"),
            "turn_kind": req_meta["turn_kind"],
            "budget_shaped": req_meta["budget_shaped"],
            "shaping_reason": req_meta["shaping_reason"],
            "thinking_budget_req": req_meta["thinking_budget_req"],
            "thinking_level_req": req_meta["thinking_level_req"],
            "max_output_tokens_req": req_meta["max_output_tokens_req"],
            "mitm_rewritten": req_meta["mitm_rewritten"],
            "compacted": bool(req_meta.get("compacted")),
            "compact_boundary": int(req_meta.get("compact_boundary", 0)),
            "stripped_count": int(req_meta.get("stripped_count", 0)),
            "stripped_chars": int(req_meta.get("stripped_chars", 0)),
            "thought_signature_chars": int(req_meta.get("thought_signature_chars", 0)),
            "thought_signature_count": int(req_meta.get("thought_signature_count", 0)),
            "context_config_hash": req_meta["context_config_hash"],
            "cache_drop_reason": drop_tag,
            **{k: req_meta.get(k) for k in (
                "sys_hash", "tools_hash", "gen_hash", "prefix_advanced", "tail_rewritten", "compact_new_epoch",
                "wire_prefix_hash", "wire_static_hash", "wire_root_msg_hash", "wire_reasoning_effort",
            )},
            **({"wire_thinking_config": req_meta["wire_thinking_config"]} if req_meta.get("wire_thinking_config") else {}),
            "prompt_tokens": usage["prompt_tokens"],
            "cached_tokens": usage["cached_tokens"],
            "candidates_tokens": usage["candidates_tokens"],
            "thoughts_tokens": usage["thoughts_tokens"],
            "output_tokens": usage["output_tokens"],
            "total_tokens": usage["total_tokens"],
            "finish_reason": usage["finish_reason"] or "error",
            "has_function_call": usage["has_function_call"],
            "has_thought_parts": usage["has_thought_parts"],
            "response_bytes": usage["response_bytes"],
        }
        conn_meta = meta.get("frostbyte_conn") if isinstance(meta.get("frostbyte_conn"), dict) else {}
        entry["server_alpn"] = str(conn_meta.get("server_alpn") or "") or None
        if conn_meta.get("server_conn_id"):
            entry["server_conn_id"] = str(conn_meta["server_conn_id"])
            if conn_meta.get("server_peer"):
                entry["server_peer"] = str(conn_meta["server_peer"])
        self._record_usage(entry)
        self._maybe_trigger_collab_watchdog(entry)
        self._debug_req(
            method, host, path,
            f"UPSTREAM-ERROR status={eff_status} turn={entry['turn_kind']} "
            f"bytes={entry['req_bytes']} ms={elapsed_ms} err={clean_err}",
        )
        return entry

    async def process_websocket_message(
        self,
        *,
        host: str,
        path: str,
        message_text: str,
        from_client: bool,
        flow_metadata: dict[str, Any],
        headers: Mapping[str, str] | None = None,
    ) -> str | None:
        """Intercept OpenAI/Codex WebSocket JSON frames (``response.create`` and terminal events)."""
        if host not in CODEX_TARGET_HOSTS:
            return None
        s = (message_text or "").lstrip()
        if not s.startswith("{"):
            return None
        try:
            body = json.loads(s)
        except ValueError:
            return None
        if not isinstance(body, dict):
            return None

        ev_type = str(body.get("type") or "").strip().lower()
        if from_client:
            if ev_type != "response.create":
                return None
            eff_path = path if any(h in path.lower() for h in CODEX_PATH_HINTS) else "/v1/responses"
            ws_headers = {str(k): str(v) for k, v in headers.items()} if headers is not None else {}
            ws_headers["content-type"] = "application/json"
            outcome = await self.process_request(
                host=host,
                path=eff_path,
                method="WS",
                pretty_url=f"wss://{host}{path}",
                headers=ws_headers,
                raw_text=message_text,
                raw_bytes_len=len(message_text.encode("utf-8", errors="replace")),
            )
            if outcome.short_circuit_response is not None:
                flow_metadata["frostbyte_ws_strip_block"] = STRICT_BLOCK
                return None
            if "frostbyte_req" in outcome.metadata:
                flow_metadata["frostbyte_ws_req"] = outcome.metadata["frostbyte_req"]
                flow_metadata["frostbyte_ws_sse"] = SSEUsageCollector()
            return outcome.rewritten_text

        if ev_type in {"account/ratelimits/updated"} or isinstance(body.get("rate_limits"), dict) or isinstance(body.get("rateLimits"), dict):
            rl_payload = body
            if isinstance(body.get("params"), dict):
                rl_payload = body["params"]
            elif isinstance(body.get("rateLimits"), dict):
                rl_payload = {"rateLimits": body["rateLimits"]}
            elif isinstance(body.get("rate_limits"), dict):
                rl_payload = {"rate_limit": body["rate_limits"]}
            self._record_codex_quota(
                method="WS",
                host=host,
                path=path,
                endpoint="ws",
                data=rl_payload,
            )
        elif isinstance(body.get("response"), dict) and (
            isinstance(body["response"].get("rate_limits"), dict)
            or isinstance(body["response"].get("rateLimits"), dict)
        ):
            self._record_codex_quota(
                method="WS",
                host=host,
                path=path,
                endpoint="ws",
                data=body["response"],
            )

        ws_req = flow_metadata.get("frostbyte_ws_req")
        if not isinstance(ws_req, dict):
            return None
        collector = flow_metadata.get("frostbyte_ws_sse")
        if not isinstance(collector, SSEUsageCollector):
            collector = SSEUsageCollector()
            flow_metadata["frostbyte_ws_sse"] = collector
        collector.feed(message_text.encode("utf-8", errors="replace") + b"\n")
        if ev_type in {"response.completed", "response.done", "response.incomplete", "response.failed"}:
            flow_metadata.pop("frostbyte_ws_req", None)
            flow_metadata.pop("frostbyte_ws_sse", None)
            self.process_response(
                host=host,
                path=path,
                method="WS",
                status_code=200 if ev_type in {"response.completed", "response.done"} else 400,
                headers={"content-type": "application/json"},
                raw_text=message_text,
                metadata={"frostbyte_req": ws_req, "frostbyte_sse": collector},
            )
        return None

    def _get_speculative_hashes(self, session_scope: str) -> set[str] | None:
        with self._precompact_lock:
            best = self._precompact_session_best.get(session_scope)
            if best is None:
                return None
            _, raw_prefix_hash, epoch_key = best
            if epoch_key not in self._precompact_cache:
                return None
            return {raw_prefix_hash}

    def _consume_precomputed_epoch(
        self,
        epoch_key: str,
        *,
        target: int,
        session_scope: str = "",
    ) -> tuple[list, dict] | None:
        if self.rewriter.compact_store is None:
            return None
        with self._precompact_lock:
            hit = self._precompact_cache.pop(epoch_key, None)
            if session_scope:
                best = self._precompact_session_best.get(session_scope)
                if best is not None and best[2] == epoch_key:
                    self._precompact_session_best.pop(session_scope, None)
        if hit is None:
            return None
        pair, cstats = hit
        with self._llm_compact_lock:
            self._llm_compact_done.add(epoch_key)
            if len(self._llm_compact_done) > 128:
                self._llm_compact_done.clear()
                self._llm_compact_done.add(epoch_key)
        self.rewriter.compact_store.put(
            epoch_key,
            target,
            pair,
            raw_chars=int(cstats["raw_chars"]),
            out_chars=int(cstats["out_chars"]),
            created_at=time.time(),
        )
        self._log_debug(
            f"LLM-COMPACT ok (speculative-hit) epoch={epoch_key[:12]} "
            f"({cstats['raw_chars']}->{cstats['out_chars']} chars)"
        )
        return pair, cstats

    def _has_active_pending_collab_job(self, *, collab_sid: str) -> bool:
        """Return True if a background collab job is currently running for this session."""
        if not collab_sid:
            return False
        try:
            from . import collab_blackboard

            collab_dir = (
                None
                if (os.environ.get("FROSTBYTE_COLLAB_DIR") or "").strip()
                else (self._mitm_dir.parent / "collab")
            )
            bpath, _ = collab_blackboard._board_paths(collab_sid, collab_dir)
            if not bpath.is_file():
                return False
            board = collab_blackboard.load_blackboard(collab_sid, base_dir=collab_dir)
            # pending_collab_job is current; pending_web_task read for boards
            # written before the rename.
            pt = board.get("pending_collab_job") or board.get("pending_web_task")
            if not isinstance(pt, dict) or str(pt.get("status") or "") != "running":
                return False
            created = float(pt.get("created_at") or 0.0)
            if created > 0.0 and (time.time() - created) > float(collab_blackboard.DEFAULT_PENDING_TASK_TTL_SECONDS):
                return False
            return True
        except Exception:
            return False

    @staticmethod
    def _is_user_turn_boundary(contents: list[Any]) -> bool:
        """Return True when not in the middle of an active functionCall/functionResponse tool turn."""
        if not contents or not isinstance(contents[-1], dict):
            return False
        last_msg = contents[-1]
        parts = last_msg.get("parts")
        if isinstance(parts, list):
            for p in parts:
                if isinstance(p, dict) and (
                    "functionResponse" in p
                    or "function_response" in p
                    or "functionCall" in p
                    or "function_call" in p
                ):
                    return False
        return True

    def _inject_active_state_into_compacted_contents(
        self,
        compacted_contents: list[Any],
        *,
        collab_sid: str,
    ) -> None:
        """Preserve active goal, modified files, and blackboard status in the compacted summary."""
        if not collab_sid or not compacted_contents or not isinstance(compacted_contents[0], dict):
            return
        try:
            from . import collab_blackboard

            collab_dir = (
                None
                if (os.environ.get("FROSTBYTE_COLLAB_DIR") or "").strip()
                else (self._mitm_dir.parent / "collab")
            )
            bpath, _ = collab_blackboard._board_paths(collab_sid, collab_dir)
            if not bpath.is_file():
                return
            board = collab_blackboard.load_blackboard(collab_sid, base_dir=collab_dir)
        except Exception:
            return

        goal = str(board.get("goal_summary") or "").strip()
        mod_files = [str(f).strip() for f in (board.get("modified_files") or []) if str(f).strip()]
        if not mod_files and isinstance(board.get("last_exec_summary"), dict):
            mod_files = [
                str(f).strip()
                for f in (board["last_exec_summary"].get("changed_files") or [])
                if str(f).strip()
            ]
        consensus = str(board.get("consensus") or "none").strip()
        rev_round = int(board.get("review_round") or 0)
        last_route = str(board.get("last_route") or "").strip()
        req_rev = bool(board.get("requires_post_review", False))

        lines: list[str] = []
        if goal:
            lines.append(f"Goal: {goal[:400]}")
        if mod_files:
            lines.append(f"Modified Files: {', '.join(mod_files[:25])}")
        lines.append(
            f"Blackboard Status: consensus={consensus}, review_round={rev_round}, "
            f"last_route={last_route or '-'}, requires_post_review={req_rev}"
        )
        if not lines:
            return

        parts = compacted_contents[0].get("parts")
        if not isinstance(parts, list) or not parts or not isinstance(parts[0], dict):
            return
        cur_txt = str(parts[0].get("text") or "")
        if "[FrostByte Active Task State]" in cur_txt:
            return
        block = "\n\n[FrostByte Active Task State]\n" + "\n".join(lines)
        parts[0]["text"] = cur_txt + block

    def _maybe_schedule_speculative_precompact(
        self,
        *,
        contents: list[Any],
        model_name: str,
        context_config_hash: str,
        compact_min_messages: int,
        compact_min_chars: int,
        upstream_url: str,
        headers: dict[str, str],
        wrapper_template: dict | None,
        session_scope: str,
    ) -> None:
        if not self._allow_speculative_without_auth:
            has_auth = any(
                k.lower() in {"authorization", "x-goog-api-key"} and bool(str(v).strip())
                for k, v in headers.items()
            )
            if not has_auth:
                return
        plan = self.rewriter.find_speculative_compact_plan(
            contents,
            model=model_name,
            context_config_hash=context_config_hash,
            compact_min_messages=compact_min_messages,
            compact_min_chars=compact_min_chars,
            compact_summary_budget=self.compact_summary_budget,
            compact_keep_recent_turns=self.compact_keep_recent_turns,
            ratio=float(self.speculative_precompact_pct) / 100.0,
        )
        if plan is None:
            return
        epoch_key = str(plan["epoch_key"])
        with self._llm_compact_lock:
            if epoch_key in self._llm_compact_done:
                return
        with self._precompact_lock:
            if epoch_key in self._precompact_cache or epoch_key in self._precompact_inflight:
                return
            last_trig = self._precompact_last_trigger.get(session_scope)
            if last_trig is not None:
                prev_msgs, prev_tail_chars = last_trig
                if (
                    int(plan["messages"]) - prev_msgs < 8
                    and int(plan["tail_chars"]) - prev_tail_chars < 30_000
                ):
                    return
            self._precompact_inflight.add(epoch_key)
            self._precompact_last_trigger[session_scope] = (
                int(plan["messages"]),
                int(plan["tail_chars"]),
            )
        target = int(plan["target"])
        delta_start = int(plan["delta_start"])
        seg_copy = copy.deepcopy(contents[delta_start:target])
        raw_copy = copy.deepcopy(contents[:target])
        headers_copy = dict(headers)
        tpl_copy = copy.deepcopy(wrapper_template) if wrapper_template is not None else None
        t = threading.Thread(
            target=self._run_speculative_precompact,
            kwargs={
                "epoch_key": epoch_key,
                "target": target,
                "raw_prefix_hash": str(plan["raw_prefix_hash"]),
                "segment": seg_copy,
                "raw_segment": raw_copy,
                "prior_summary": plan["prior_summary"],
                "upstream_url": upstream_url,
                "headers": headers_copy,
                "wrapper_template": tpl_copy,
                "model": self.compact_llm_model,
                "budget": self.compact_summary_budget,
                "single_user_message": bool(plan["single_user_message"]),
                "chain_depth": int(plan["chain_depth"]),
                "session_scope": session_scope,
            },
            daemon=True,
        )
        t.start()

    def _run_speculative_precompact(
        self,
        *,
        epoch_key: str,
        target: int,
        raw_prefix_hash: str,
        segment: list,
        raw_segment: list,
        prior_summary: str | None,
        upstream_url: str,
        headers: dict[str, str],
        wrapper_template: dict | None,
        model: str,
        budget: int,
        single_user_message: bool,
        chain_depth: int,
        session_scope: str,
    ) -> None:
        try:
            res = self._fetch_llm_compact_pair(
                epoch_key=epoch_key,
                target=target,
                segment=segment,
                raw_segment=raw_segment,
                prior_summary=prior_summary,
                upstream_url=upstream_url,
                headers=headers,
                wrapper_template=wrapper_template,
                model=model,
                budget=budget,
                single_user_message=single_user_message,
                chain_depth=chain_depth,
                mode_label="speculative",
            )
            if res is not None:
                with self._precompact_lock:
                    self._precompact_cache[epoch_key] = res
                    self._precompact_cache.move_to_end(epoch_key)
                    while len(self._precompact_cache) > 32:
                        self._precompact_cache.popitem(last=False)
                    self._precompact_session_best[session_scope] = (target, raw_prefix_hash, epoch_key)
                    self._precompact_session_best.move_to_end(session_scope)
                    while len(self._precompact_session_best) > 32:
                        self._precompact_session_best.popitem(last=False)
        finally:
            with self._precompact_lock:
                self._precompact_inflight.discard(epoch_key)

    def _fetch_llm_compact_pair(
        self,
        *,
        epoch_key: str,
        target: int,
        segment: list,
        upstream_url: str,
        headers: dict[str, str],
        wrapper_template: dict | None,
        model: str,
        budget: int,
        single_user_message: bool = False,
        raw_segment: list | None = None,
        prior_summary: str | None = None,
        chain_depth: int = 1,
        mode_label: str = "inline",
    ) -> tuple[list, dict] | None:
        try:
            full_segment = raw_segment if raw_segment is not None else segment
            prompt = build_llm_compaction_prompt(
                segment,
                budget=budget,
                prior_summary=prior_summary,
                raw_segment=full_segment,
                prune_idle_skills=self.prune_idle_skills,
                chain_depth=chain_depth,
            )
            url = upstream_url.replace(":streamGenerateContent", ":generateContent").split("?")[0]
            gen_cfg: dict[str, Any] = {"maxOutputTokens": max(768, budget // 2)}
            model_low = model.lower()
            if "2.5" in model_low or "2-5" in model_low:
                gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
            elif "3." in model_low or "3-" in model_low or "gemini-3" in model_low:
                gen_cfg["thinkingConfig"] = {"thinkingLevel": "LOW"}
            inner_req = {
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": gen_cfg,
            }
            if wrapper_template is not None:
                payload = dict(wrapper_template)
                payload["model"] = model
                payload["request"] = inner_req
                if "requestId" in payload:
                    payload["requestId"] = f"compact-{uuid.uuid4()}"
            else:
                payload = inner_req

            fwd_headers = {
                k: v
                for k, v in headers.items()
                if k.lower() not in {"content-length", "host", "accept-encoding", "connection"}
            }
            fwd_headers["Content-Type"] = "application/json"
            req = urllib.request.Request(
                url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=fwd_headers,
                method="POST",
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            parsed_url = urllib.parse.urlparse(url)
            t0 = time.monotonic()
            with opener.open(req, timeout=self.llm_compact_timeout) as resp:
                resp_bytes = resp.read()
                status_code = int(getattr(resp, "status", 200) or 200)
            elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))
            usage = SSEUsageCollector().feed_json_bytes(resp_bytes)
            self._record_usage({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "host": parsed_url.netloc,
                "path": parsed_url.path,
                "model": usage.get("model_version") or model,
                "is_helper": True,
                "is_checkpoint": False,
                "status_code": status_code,
                "elapsed_ms": elapsed_ms,
                "messages": len(segment),
                "turn_kind": "llm_compact",
                "budget_shaped": False,
                "shaping_reason": "",
                "thinking_budget_req": None,
                "thinking_level_req": None,
                "max_output_tokens_req": inner_req["generationConfig"]["maxOutputTokens"],
                "mitm_rewritten": False,
                "compacted": False,
                "compact_boundary": target,
                "stripped_count": 0,
                "stripped_chars": 0,
                "thought_signature_chars": 0,
                "thought_signature_count": 0,
                "context_config_hash": "",
                "prompt_tokens": usage["prompt_tokens"],
                "cached_tokens": usage["cached_tokens"],
                "candidates_tokens": usage["candidates_tokens"],
                "thoughts_tokens": usage["thoughts_tokens"],
                "output_tokens": usage["output_tokens"],
                "total_tokens": usage["total_tokens"],
                "finish_reason": usage["finish_reason"],
                "has_function_call": usage["has_function_call"],
                "has_thought_parts": usage["has_thought_parts"],
                "response_bytes": usage["response_bytes"],
            })
            raw_resp = json.loads(resp_bytes.decode("utf-8"))
            resp_obj = raw_resp.get("response") if isinstance(raw_resp.get("response"), dict) else raw_resp
            cands = resp_obj.get("candidates") or []
            parts = (cands[0].get("content") or {}).get("parts") or [] if cands else []
            summary_text = "\n".join(
                p.get("text", "") for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str) and not p.get("thought")
            ).strip()
            if summary_text:
                pair, cstats = build_llm_compaction_pair(
                    summary_text,
                    full_segment,
                    budget=budget,
                    single_user_message=single_user_message,
                    chain_depth=chain_depth,
                    segment=segment,
                    prior_summary=prior_summary,
                )
                downgraded = int(cstats.get("downgraded_implemented_tags") or 0)
                extra_note = f" downgraded_false_implemented={downgraded}" if downgraded else ""
                self._log_debug(
                    f"LLM-COMPACT ok ({mode_label}) epoch={epoch_key[:12]} model={model} "
                    f"({cstats['raw_chars']}->{cstats['out_chars']} chars){extra_note}"
                )
                return pair, cstats
            self._log_debug(f"LLM-COMPACT fallback ({mode_label}) epoch={epoch_key[:12]} reason=empty_summary")
        except Exception as exc:
            self._log_debug(f"LLM-COMPACT fallback ({mode_label}) epoch={epoch_key[:12]} err={type(exc).__name__}: {exc}")
        return None

    def _try_llm_compact(
        self,
        *,
        epoch_key: str,
        target: int,
        segment: list,
        upstream_url: str,
        headers: dict[str, str],
        wrapper_template: dict | None,
        model: str,
        budget: int,
        single_user_message: bool = False,
        raw_segment: list | None = None,
        prior_summary: str | None = None,
        chain_depth: int = 1,
    ) -> tuple[list, dict] | None:
        """Run fast LLM compaction inline before forwarding so the epoch prefix never mutates post-cache."""
        if self.rewriter.compact_store is None:
            return None
        pre = self._consume_precomputed_epoch(epoch_key, target=target)
        if pre is not None:
            return pre
        with self._llm_compact_lock:
            if epoch_key in self._llm_compact_done:
                return None
            self._llm_compact_done.add(epoch_key)
            if len(self._llm_compact_done) > 128:
                self._llm_compact_done.clear()
                self._llm_compact_done.add(epoch_key)

        res = self._fetch_llm_compact_pair(
            epoch_key=epoch_key,
            target=target,
            segment=segment,
            upstream_url=upstream_url,
            headers=headers,
            wrapper_template=wrapper_template,
            model=model,
            budget=budget,
            single_user_message=single_user_message,
            raw_segment=raw_segment,
            prior_summary=prior_summary,
            chain_depth=chain_depth,
            mode_label="inline",
        )
        if res is not None:
            pair, cstats = res
            self.rewriter.compact_store.put(
                epoch_key,
                target,
                pair,
                raw_chars=int(cstats["raw_chars"]),
                out_chars=int(cstats["out_chars"]),
                created_at=time.time(),
            )
            return pair, cstats
        return None

    def _try_llm_model_condense(
        self,
        *,
        cache_key: str,
        raw_text: str,
        prev_user_text: str,
        upstream_url: str,
        headers: dict[str, str],
        wrapper_template: dict | None,
        model: str,
        budget: int,
        thinking_budget: int,
    ) -> str | None:
        """Summarize an uncached frontier model reply via helper LLM (with optional Gemini 2.5 thinking)."""
        if self.rewriter.model_summary_store is None:
            return None
        if self.rewriter.model_summary_store.get(cache_key) is not None:
            return self.rewriter.model_summary_store.get(cache_key)
        with self._model_condense_lock:
            if cache_key in self._model_condense_done:
                return None
            self._model_condense_done.add(cache_key)
            if len(self._model_condense_done) > 256:
                self._model_condense_done.clear()
                self._model_condense_done.add(cache_key)

        try:
            prompt = build_model_reply_condense_prompt(
                raw_text,
                budget=budget,
                prev_user_text=prev_user_text,
            )
            url = upstream_url.replace(":streamGenerateContent", ":generateContent").split("?")[0]
            model_lower = model.lower()
            if thinking_budget > 0:
                if "2.5" in model_lower or "2-5" in model_lower:
                    gen_cfg: dict[str, object] = {
                        "thinkingConfig": {"thinkingBudget": thinking_budget},
                        "maxOutputTokens": thinking_budget + max(512, budget // 2),
                    }
                    req_tb: int | None = thinking_budget
                    req_tl: str | None = None
                else:
                    gen_cfg = {
                        "thinkingConfig": {"thinkingLevel": "LOW"},
                        "maxOutputTokens": max(1024, budget // 2 + 512),
                    }
                    req_tb = None
                    req_tl = "LOW"
            else:
                if "2.5" in model_lower or "2-5" in model_lower:
                    gen_cfg = {
                        "thinkingConfig": {"thinkingBudget": 0},
                        "maxOutputTokens": max(512, budget // 2),
                    }
                    req_tb = 0
                    req_tl = None
                else:
                    gen_cfg = {
                        "thinkingConfig": {"thinkingLevel": "MINIMAL"},
                        "maxOutputTokens": max(512, budget // 2),
                    }
                    req_tb = None
                    req_tl = "MINIMAL"

            inner_req = {
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": gen_cfg,
            }
            if wrapper_template is not None:
                payload = dict(wrapper_template)
                payload["model"] = model
                payload["request"] = inner_req
                if "requestId" in payload:
                    payload["requestId"] = f"model-condense-{uuid.uuid4()}"
            else:
                payload = inner_req

            fwd_headers = {
                k: v
                for k, v in headers.items()
                if k.lower() not in {"content-length", "host", "accept-encoding", "connection"}
            }
            fwd_headers["Content-Type"] = "application/json"
            req = urllib.request.Request(
                url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=fwd_headers,
                method="POST",
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            parsed_url = urllib.parse.urlparse(url)
            t0 = time.monotonic()
            with opener.open(req, timeout=self.llm_model_condense_timeout) as resp:
                resp_bytes = resp.read()
                status_code = int(getattr(resp, "status", 200) or 200)
            elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))
            usage = SSEUsageCollector().feed_json_bytes(resp_bytes)
            self._record_usage({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "host": parsed_url.netloc,
                "path": parsed_url.path,
                "model": usage.get("model_version") or model,
                "is_helper": True,
                "is_checkpoint": False,
                "status_code": status_code,
                "elapsed_ms": elapsed_ms,
                "messages": 1,
                "turn_kind": "model_condense",
                "budget_shaped": False,
                "shaping_reason": "",
                "thinking_budget_req": req_tb,
                "thinking_level_req": req_tl,
                "max_output_tokens_req": int(gen_cfg["maxOutputTokens"]),
                "mitm_rewritten": False,
                "compacted": False,
                "compact_boundary": 0,
                "stripped_count": 0,
                "stripped_chars": 0,
                "thought_signature_chars": 0,
                "thought_signature_count": 0,
                "context_config_hash": "",
                "prompt_tokens": usage["prompt_tokens"],
                "cached_tokens": usage["cached_tokens"],
                "candidates_tokens": usage["candidates_tokens"],
                "thoughts_tokens": usage["thoughts_tokens"],
                "output_tokens": usage["output_tokens"],
                "total_tokens": usage["total_tokens"],
                "finish_reason": usage["finish_reason"],
                "has_function_call": usage["has_function_call"],
                "has_thought_parts": usage["has_thought_parts"],
                "response_bytes": usage["response_bytes"],
            })
            raw_resp = json.loads(resp_bytes.decode("utf-8"))
            resp_obj = raw_resp.get("response") if isinstance(raw_resp.get("response"), dict) else raw_resp
            cands = resp_obj.get("candidates") or []
            finish_reason = str(cands[0].get("finishReason") or "").upper() if cands and isinstance(cands[0], dict) else ""
            if finish_reason == "MAX_TOKENS":
                self._log_debug(f"MODEL-CONDENSE fallback key={cache_key[:12]} reason=truncated_max_tokens")
                return None
            parts = (cands[0].get("content") or {}).get("parts") or [] if cands else []
            summary_text = "\n".join(
                p.get("text", "")
                for p in parts
                if isinstance(p, dict) and isinstance(p.get("text"), str) and not p.get("thought")
            ).strip()
            has_unbalanced_markup = len(summary_text) < 200 and (
                summary_text.count("[") != summary_text.count("]")
                or summary_text.count("(") != summary_text.count(")")
                or (summary_text.count("`") % 2 == 1)
            )
            if summary_text and ((len(raw_text) >= 1000 and len(summary_text) < 12) or has_unbalanced_markup):
                self._log_debug(
                    f"MODEL-CONDENSE fallback key={cache_key[:12]} reason=corrupt_fragment ({len(summary_text)} chars)"
                )
                return None
            if summary_text:
                if budget > 0 and len(summary_text) > budget:
                    summary_text = condense_model_reply_deterministic(summary_text, budget=budget).strip()
                    if len(summary_text) > budget:
                        summary_text = summary_text[: max(0, budget - 1)].rstrip() + "…"
                wrapped = wrap_condensed_model_reply(raw_text, summary_text)
                min_savings = max(300, self.model_condense_min_chars // 4)
                if len(wrapped) < int(len(raw_text) * 0.80) and len(raw_text) - len(wrapped) >= min_savings:
                    self.rewriter.model_summary_store.put(cache_key, wrapped)
                    self._log_debug(
                        f"MODEL-CONDENSE ok key={cache_key[:12]} model={model} "
                        f"({len(raw_text)}->{len(wrapped)} chars, {elapsed_ms}ms)"
                    )
                    return wrapped
            self._log_debug(f"MODEL-CONDENSE fallback key={cache_key[:12]} reason=insufficient_savings")
        except Exception as exc:
            self._log_debug(f"MODEL-CONDENSE fallback key={cache_key[:12]} err={type(exc).__name__}: {exc}")
        return None

    def _schedule_tool_desc_summarize(
        self,
        missing_items: list[dict[str, Any]],
        *,
        upstream_url: str,
        headers: dict[str, str],
        wrapper_template: dict | None,
    ) -> None:
        """Schedule background LLM summarization for uncached tool descriptions."""
        if not upstream_url.startswith(("http://", "https://")):
            return
        batch: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        with self._tool_desc_lock:
            for item in missing_items:
                key = str(item.get("key") or "")
                if not key or key in seen_keys or key in self._tool_desc_inflight:
                    continue
                if self.tool_desc_cache.get(key) is not None:
                    continue
                seen_keys.add(key)
                self._tool_desc_inflight.add(key)
                batch.append(item)
                if len(batch) >= 12:
                    break
        if not batch:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            with self._tool_desc_lock:
                for item in batch:
                    self._tool_desc_inflight.discard(str(item.get("key") or ""))
            return

        async def _runner() -> None:
            try:
                await asyncio.to_thread(
                    self._try_llm_summarize_tool_descs,
                    batch=batch,
                    upstream_url=upstream_url,
                    headers=headers,
                    wrapper_template=wrapper_template,
                )
            finally:
                with self._tool_desc_lock:
                    for item in batch:
                        self._tool_desc_inflight.discard(str(item.get("key") or ""))

        loop.create_task(_runner())

    def _try_llm_summarize_tool_descs(
        self,
        *,
        batch: list[dict[str, Any]],
        upstream_url: str,
        headers: dict[str, str],
        wrapper_template: dict | None,
    ) -> dict[str, str]:
        """Summarize a batch of tool descriptions via helper LLM with safety validation."""
        if not batch:
            return {}
        lines = [
            "Summarize each tool description concisely, preserving ALL critical constraints, negations "
            "(never/do not/avoid/jangan), required rules, backticked names, numeric bounds/ranges, and modes. "
            "Return ONLY a JSON object mapping each `key` to its summary string strictly <= `max_chars` characters."
        ]
        for item in batch:
            lines.append(
                json.dumps(
                    {
                        "key": item["key"],
                        "tool": item["name"],
                        "max_chars": int(item["max_chars"]),
                        "description": item["description"][:1200],
                    },
                    ensure_ascii=False,
                )
            )
        prompt = "\n".join(lines)
        model = self.model_condense_llm_model or "gemini-2.5-flash-lite"
        model_lower = model.lower()
        gen_cfg: dict[str, Any] = (
            {"thinkingConfig": {"thinkingBudget": 0}, "maxOutputTokens": 1024}
            if ("2.5" in model_lower or "2-5" in model_lower)
            else {"thinkingConfig": {"thinkingLevel": "MINIMAL"}, "maxOutputTokens": 1024}
        )
        inner_req = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": gen_cfg,
        }
        if wrapper_template is not None:
            payload = dict(wrapper_template)
            payload["model"] = model
            payload["request"] = inner_req
            if "requestId" in payload:
                payload["requestId"] = f"tool-desc-{uuid.uuid4()}"
        else:
            payload = inner_req

        url = upstream_url.replace(":streamGenerateContent", ":generateContent").split("?")[0]
        fwd_headers = {
            k: v
            for k, v in headers.items()
            if k.lower() not in {"content-length", "host", "accept-encoding", "connection"}
        }
        fwd_headers["Content-Type"] = "application/json"
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=fwd_headers,
                method="POST",
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=self.llm_model_condense_timeout) as resp:
                resp_bytes = resp.read()
            raw_resp = json.loads(resp_bytes.decode("utf-8"))
            resp_obj = raw_resp.get("response") if isinstance(raw_resp.get("response"), dict) else raw_resp
            cands = resp_obj.get("candidates") or []
            parts = (cands[0].get("content") or {}).get("parts") or [] if cands else []
            text = "\n".join(
                p.get("text", "")
                for p in parts
                if isinstance(p, dict) and isinstance(p.get("text"), str) and not p.get("thought")
            ).strip()
            if text.startswith("```"):
                text = "\n".join(text.splitlines()[1:])
                if text.endswith("```"):
                    text = text[:-3].strip()
            parsed = json.loads(text)
            if not isinstance(parsed, dict):
                return {}
            items_by_key = {str(it["key"]): it for it in batch}
            validated: dict[str, str] = {}
            for k, v in parsed.items():
                item = items_by_key.get(k)
                if item is not None and isinstance(v, str):
                    cleaned = " ".join(v.split()).strip()
                    if is_safe_tool_desc_summary(
                        str(item.get("description") or ""),
                        cleaned,
                        int(item["max_chars"]),
                    ):
                        validated[k] = cleaned
            if validated:
                self.tool_desc_cache.put_many(validated)
                self._log_debug(f"TOOL-DESC-CACHE summarized={len(validated)}/{len(batch)} model={model}")
            return validated
        except Exception as exc:
            self._log_debug(f"TOOL-DESC-CACHE err={type(exc).__name__}: {exc}")
            return {}
