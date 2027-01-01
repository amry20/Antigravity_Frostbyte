"""Unified FrostByte token-saving pipeline for ALL BYOM providers.

Reuses FrostByte optimization primitives from ``mitm_pipeline.py``
directly to incoming Gemini-wire requests before BYOM protocol translation
(OpenAI Chat, OpenAI Responses / ChatGPT Auth Codex, Anthropic Messages, Ollama):

1. Budget & adaptive thinking shaping (``shape_generation_config``)
2. Prompt component stripping & tool schema minification (``strip_prompt_components``)
3. Dynamic system block relocation for prompt-cache stability (``relocate_dynamic_system_blocks``)
4. Large tool-response externalization into ContextStore (``externalize_large_function_responses``)
5. Frozen prefix rewriting, tail pre-send condensing, read dedup, and epoch compaction
   (``PrefixRewriter.apply``)
6. Unified ledger & usage telemetry (``ledger.jsonl`` + ``usage.jsonl``) so Dashboard
   and ``frostbyte stats`` count BYOM savings identically to native providers.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..context_store import ContextStore, externalize_large_function_responses, prune_expired_tool_outputs
from ..generation_shaper import is_native_checkpoint_request, slim_checkpoint_contents
from ..post_compact_continuity import (
    DEFAULT_POST_COMPACT_BUNDLE_MAX_CHARS,
    DEFAULT_POST_COMPACT_TAIL_TURNS,
    PostCompactContinuityStore,
    is_native_compaction_summary_msg,
)
from ..session_truth import SessionTruthTracker
from ..mitm_summarizer import (
    DEFAULT_CALL_ARG_BUDGET,
    DEFAULT_CALL_ARG_TIER,
    DEFAULT_COMPACT_KEEP_RECENT_TURNS,
    DEFAULT_COMPACT_MIN_CHARS,
    DEFAULT_COMPACT_MIN_MESSAGES,
    DEFAULT_COMPACT_SUMMARY_BUDGET,
    DEFAULT_EXTEND_FORCE_CHARS,
    DEFAULT_EXTEND_MIN,
    DEFAULT_EXTEND_MIN_CHARS,
    DEFAULT_MIN_CHARS,
    DEFAULT_MIN_MESSAGES,
    DEFAULT_MIN_REWRITE_SAVINGS_CHARS,
    DEFAULT_MODEL_CONDENSE_BUDGET,
    DEFAULT_MODEL_CONDENSE_MIN_CHARS,
    DEFAULT_RESPONSE_BUDGET,
    DEFAULT_REWRITE_BUST_RATIO,
    DEFAULT_TAIL_EAGER_MIN_CHARS,
    DEFAULT_TAIL_KEEP,
    FrozenPrefixStore,
    ModelSummaryStore,
    PrefixRewriter,
    checkpoint_max_bytes_for_model,
    compact_checkpoint_contents,
)
from ..mitm_telemetry import (
    SHAPING_CONFIG_FILENAME,
    classify_turn_kind,
    default_shaping_config,
    hash_context_config,
    load_shaping_config,
    shape_generation_config,
)
from ..prompt_inspector import (
    PROMPT_CATALOG_FILENAME,
    TOOL_DESC_CACHE_FILENAME,
    PromptCatalogStore,
    PinnedSystemStore,
    ToolDescCache,
    extract_request_workspace_cwd,
    extract_session_pin_key,
    inspect_prompt_components,
    relocate_dynamic_system_blocks,
    strip_prompt_components,
)
from ..usage_collector import hash_context_parts
from .router import ResolvedTarget
from .config import is_chatgpt_codex_provider
from .sessions import SessionLifecycle, cache_ttl, conversation_key, is_user_boundary, prefix_digest

_EFFORT_RANK = {
    "minimal": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
    "xhigh": 4,
    "max": 4,
}


def _extract_session_hint(contents: list[Any], target_ref: str) -> str:
    """Compatibility wrapper: anonymous sessions use initial-message identity."""
    identity = conversation_key({"contents": contents})
    return f"byom:{target_ref}:{identity}" if identity else ""


def _lower_effort_if_shaped(base_effort: str, shaped_level: str | None) -> str:
    """Apply FrostByte's adaptive thinking level to BYOM reasoning effort (never escalates)."""
    lvl = str(shaped_level or "").strip().lower()
    if lvl not in _EFFORT_RANK:
        return base_effort
    base_low = (base_effort or "").strip().lower()
    if not base_low:
        return lvl
    if base_low in _EFFORT_RANK and _EFFORT_RANK[lvl] < _EFFORT_RANK[base_low]:
        return lvl
    return base_effort


@dataclass
class BYOMOptimizationResult:
    """Result of running FrostByte's token-saving pipeline on a BYOM Gemini-wire request."""

    request: dict[str, Any]
    effective_effort: str = ""
    turn_kind: str = "unknown"
    is_helper: bool = False
    messages: int = 0
    budget_shaped: bool = False
    shaping_reason: str = ""
    thinking_budget_req: int | None = None
    thinking_level_req: str | None = None
    max_output_tokens_req: int | None = None
    mitm_rewritten: bool = False
    compacted: bool = False
    compact_boundary: int = 0
    stripped_count: int = 0
    stripped_chars: int = 0
    relocated_chars: int = 0
    externalized_count: int = 0
    externalized_saved_chars: int = 0
    prefix_raw_chars: int = 0
    prefix_out_chars: int = 0
    tail_rewritten: bool = False
    tail_raw_chars: int = 0
    tail_out_chars: int = 0
    raw_bytes: int = 0
    wire_bytes: int = 0
    rewrite_ms: float = 0.0
    context_config_hash: str = ""
    sys_hash: str = ""
    tools_hash: str = ""
    stage: str = "passthrough"
    ledger_record: dict[str, Any] | None = field(default=None)
    session_key: str = ""
    system_pin_action: str = "noop"
    expired_saved_chars: int = 0
    post_compact_chars: int = 0
    prompt_polished: bool = False
    headshot_injected: bool = False
    volatile_prefix_count: int = 0
    volatile_prefix_kinds: list[str] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)
    stage_errors: list[str] = field(default_factory=list)

    @property
    def total_saved_chars(self) -> int:
        prefix_saved = max(0, self.prefix_raw_chars - self.prefix_out_chars)
        tail_saved = max(0, self.tail_raw_chars - self.tail_out_chars)
        return (
            self.stripped_chars
            + self.relocated_chars
            + self.externalized_saved_chars
            + self.expired_saved_chars
            + prefix_saved
            + tail_saved
        )


class BYOMRequestOptimizer:
    """Thread-safe FrostByte token-saving pipeline shared across all BYOM providers."""

    def __init__(self, mitm_dir: Path) -> None:
        self.mitm_dir = Path(mitm_dir)
        self.mitm_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._shaping_defaults = default_shaping_config()
        self._shaping_cfg_path = self.mitm_dir / SHAPING_CONFIG_FILENAME
        self._shaping_cfg_mtime: float = -1.0
        self._cfg: dict[str, Any] = {}
        self._context_store: ContextStore | None = None
        self.lifecycle = SessionLifecycle(self.mitm_dir / "byom_sessions.json")
        self.pinned_system = PinnedSystemStore(self.mitm_dir / "byom_pinned_system.json", max_entries=128)
        self.session_truth = SessionTruthTracker(self.mitm_dir / "session_truth.json")
        self.post_compact = PostCompactContinuityStore(self.mitm_dir)

        self.model_summary_store = ModelSummaryStore(
            self.mitm_dir / "byom_model_summaries.json", max_entries=1024
        )
        self.prompt_catalog = PromptCatalogStore(self.mitm_dir / PROMPT_CATALOG_FILENAME)
        self.tool_desc_cache = ToolDescCache(
            self.mitm_dir / TOOL_DESC_CACHE_FILENAME, max_entries=2048
        )
        self._prompt_improve_cache: dict[str, str] | None = None
        self._prompt_improve_backoff_until: dict[str, float] = {}
        self._byom_headshot_cache: dict[str, str] | None = None
        self.rewriter = PrefixRewriter(
            FrozenPrefixStore(self.mitm_dir / "byom_frozen_prefixes.json"),
            compact_store=FrozenPrefixStore(self.mitm_dir / "byom_compact_epochs.json", max_entries=32),
            model_summary_store=self.model_summary_store,
            tail_store_path=self.mitm_dir / "byom_tail_frozen.json",
            tail_keep=int(os.environ.get("FROSTBYTE_MITM_TAIL_KEEP", DEFAULT_TAIL_KEEP)),
            min_messages=int(os.environ.get("FROSTBYTE_MITM_MIN_MESSAGES", DEFAULT_MIN_MESSAGES)),
            min_chars=int(os.environ.get("FROSTBYTE_MITM_MIN_CHARS", DEFAULT_MIN_CHARS)),
            extend_min=int(os.environ.get("FROSTBYTE_MITM_EXTEND_MIN", DEFAULT_EXTEND_MIN)),
            extend_min_chars=int(os.environ.get("FROSTBYTE_MITM_EXTEND_MIN_CHARS", DEFAULT_EXTEND_MIN_CHARS)),
            extend_force_chars=int(
                os.environ.get("FROSTBYTE_MITM_EXTEND_FORCE_CHARS", DEFAULT_EXTEND_FORCE_CHARS)
            ),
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
        self._refresh_config(force=True)

    def _get_context_store(self) -> ContextStore:
        if self._context_store is None:
            self._context_store = ContextStore(self.mitm_dir.parent / "context.db")
        return self._context_store

    def _refresh_config(self, *, force: bool = False) -> dict[str, Any]:
        try:
            mtime = self._shaping_cfg_path.stat().st_mtime
        except OSError:
            mtime = -1.0
        if not force and mtime == self._shaping_cfg_mtime and self._cfg:
            return self._cfg
        self._shaping_cfg_mtime = mtime
        cfg = load_shaping_config(self.mitm_dir, defaults=self._shaping_defaults)
        self._cfg = cfg
        self.rewriter.presend_condense_min_chars = max(0, int(cfg.get("presend_condense_min_chars", 4096)))
        self.rewriter.tail_read_dedup = bool(cfg.get("tail_read_dedup", True))
        model_condense_enabled = bool(cfg.get("model_condense_enabled", True))
        self.rewriter.model_condense_min_chars = (
            max(0, int(cfg.get("model_condense_min_chars", DEFAULT_MODEL_CONDENSE_MIN_CHARS)))
            if model_condense_enabled
            else 0
        )
        self.rewriter.model_condense_budget = max(
            300, int(cfg.get("model_condense_budget", DEFAULT_MODEL_CONDENSE_BUDGET))
        )
        self.rewriter.context_store = self._get_context_store()
        self.rewriter.archive_tool_args_enabled = bool(
            cfg.get("frostshield_enabled", True) and cfg.get("frostshield_archive_tool_args", True)
        )
        self.rewriter.archive_tool_args_min_chars = max(400, int(cfg.get("frostshield_archive_tool_args_min_chars", 1500)))
        self.rewriter.archive_tool_args_keep_tail_msgs = max(8, int(cfg.get("frostshield_archive_tool_args_keep_tail_msgs", 32)))
        return cfg

    def optimize(
        self,
        gemini_req: dict[str, Any],
        *,
        target: ResolvedTarget,
        is_helper: bool = False,
    ) -> BYOMOptimizationResult:
        """Apply configured, local FrostByte savings before provider translation."""
        t0 = time.monotonic()
        raw_bytes = len(json.dumps(gemini_req, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        base_effort = target.effort or (target.model.default_thinking_level if target.model.reasoning else "")

        if os.environ.get("FROSTBYTE_BYOM_OPTIMIZE", "1").strip().lower() in {"0", "false", "no", "off"}:
            contents_raw = gemini_req.get("contents")
            n_msgs = len(contents_raw) if isinstance(contents_raw, list) else 0
            return BYOMOptimizationResult(
                request=gemini_req,
                effective_effort=base_effort,
                turn_kind=classify_turn_kind(contents_raw) if isinstance(contents_raw, list) else "unknown",
                is_helper=bool(is_helper),
                messages=n_msgs,
                raw_bytes=raw_bytes,
                wire_bytes=raw_bytes,
                session_key=f"byom:{target.ref}:{conversation_key(gemini_req)}",
                limitations=["optimizer_disabled"],
                rewrite_ms=round((time.monotonic() - t0) * 1000.0, 2),
            )

        wrapper = copy.deepcopy(gemini_req)
        # Normalize the accepted wire aliases before applying shared primitives.
        if "generationConfig" not in wrapper and isinstance(wrapper.get("generation_config"), dict):
            wrapper["generationConfig"] = wrapper.pop("generation_config")
        if "systemInstruction" not in wrapper and isinstance(wrapper.get("system_instruction"), dict):
            wrapper["systemInstruction"] = wrapper.pop("system_instruction")
        gc = wrapper.get("generationConfig")
        if isinstance(gc, dict):
            for alias, canonical in (("max_output_tokens", "maxOutputTokens"), ("thinking_config", "thinkingConfig")):
                if alias in gc:
                    gc.setdefault(canonical, gc.pop(alias))
            tc = gc.get("thinkingConfig")
            if isinstance(tc, dict):
                for alias, canonical in (("thinking_budget", "thinkingBudget"), ("thinking_level", "thinkingLevel")):
                    if alias in tc:
                        tc.setdefault(canonical, tc.pop(alias))
        contents = wrapper.get("contents")
        if not isinstance(contents, list):
            return BYOMOptimizationResult(
                request=wrapper,
                effective_effort=base_effort,
                raw_bytes=raw_bytes,
                wire_bytes=raw_bytes,
                rewrite_ms=round((time.monotonic() - t0) * 1000.0, 2),
            )

        with self._lock:
            cfg = self._refresh_config()
            model_name = f"byom/{target.ref}"
            res = BYOMOptimizationResult(
                request=wrapper,
                effective_effort=base_effort,
                turn_kind=classify_turn_kind(contents),
                is_helper=bool(is_helper),
                messages=len(contents),
                raw_bytes=raw_bytes,
            )

            identity = conversation_key(wrapper)
            session_key = f"byom:{target.ref}:{identity}" if identity else ""
            res.session_key = session_key

            if is_helper:
                # Helper requests (Head-Shot resolver, Prompt Polish, etc.) are purpose-built
                # prompts and MUST NOT be stripped, pinned, frozen, condensed, externalized,
                # or recursively polished/headshot-injected by IDE conversation stages.
                gc_h = wrapper.get("generationConfig")
                tc_h = gc_h.get("thinkingConfig") if isinstance(gc_h, dict) else None
                tl_h = str(tc_h.get("thinkingLevel") or "").strip().lower() if isinstance(tc_h, dict) else ""
                if tl_h in {"none", "minimal", "low", "medium", "high", "xhigh"}:
                    res.thinking_level_req = tl_h.upper()
                    res.effective_effort = tl_h
                res.wire_bytes = len(
                    json.dumps(wrapper, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                )
                res.rewrite_ms = round((time.monotonic() - t0) * 1000.0, 2)
                return res

            # Extract workspace CWD & conversation SID BEFORE checkpoint slimming or prompt stripping/relocation.
            raw_request_cwd = extract_request_workspace_cwd(wrapper, contents) or ""
            pin_key = extract_session_pin_key(wrapper, contents) or ""
            fb_sid = pin_key[5:].strip() if pin_key.startswith("conv:") else ""
            truth_key = fb_sid or session_key or "default"
            from frostbyte.post_compact_continuity import post_compact_scope_key

            scoped_truth_key = post_compact_scope_key(raw_request_cwd, fb_sid, truth_key)
            pc_has_identity = bool(scoped_truth_key and (fb_sid or identity.startswith(("conv:", "sid:"))))
            pc_enabled = bool(cfg.get("post_compact_continuity_enabled", True))
            pc_max_chars = max(
                0,
                int(cfg.get("post_compact_bundle_max_chars", DEFAULT_POST_COMPACT_BUNDLE_MAX_CHARS)),
            )
            pc_tail_turns = max(
                1,
                int(cfg.get("post_compact_tail_turns", DEFAULT_POST_COMPACT_TAIL_TURNS)),
            )

            if is_native_checkpoint_request(contents):
                res.turn_kind = "checkpoint"
                if not is_helper:
                    try:
                        from ..hook import record_compaction_epoch

                        record_compaction_epoch(self.mitm_dir.parent / "cache", sid=fb_sid)
                    except Exception:
                        pass
                try:
                    if bool(cfg.get("frostshield_enabled", True)):
                        gt_block = ""
                        if pc_has_identity and bool(cfg.get("frostshield_ground_truth", True)):
                            if len(contents) > 1:
                                self.session_truth.observe_request(scoped_truth_key, contents[:-1])
                            gt_block = self.session_truth.render_anchor_block(scoped_truth_key)
                        if pc_has_identity:
                            self.post_compact.capture_checkpoint(
                                contents,
                                store=self._get_context_store(),
                                fb_sid=fb_sid,
                                truth_key=truth_key,
                                request_cwd=raw_request_cwd,
                                ground_truth_block=gt_block,
                                enabled=pc_enabled,
                                max_chars=pc_max_chars,
                                max_turns=pc_tail_turns,
                            )
                        fs_cp = slim_checkpoint_contents(
                            contents,
                            preslim_enabled=bool(cfg.get("frostshield_checkpoint_preslim", True)),
                            keep_tail_msgs=int(cfg.get("frostshield_checkpoint_keep_tail_msgs", 16)),
                            min_chars=int(cfg.get("frostshield_checkpoint_min_chars", 120_000)),
                            ground_truth_block=gt_block,
                        )
                        if fs_cp["slimmed"] or fs_cp["ground_truth_injected"]:
                            contents = fs_cp["contents"]
                            wrapper["contents"] = contents
                            res.mitm_rewritten = True
                            res.stage = "checkpoint_slimmed"
                    cp_limit = checkpoint_max_bytes_for_model(target.model.id or model_name)
                    eff_req_bytes = len(json.dumps(wrapper, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                    if eff_req_bytes > cp_limit:
                        raw_contents_bytes = len(json.dumps(contents, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                        overhead_bytes = max(0, eff_req_bytes - raw_contents_bytes)
                        cp_target = max(120_000, cp_limit - overhead_bytes)
                        cp_res = compact_checkpoint_contents(
                            contents,
                            max_bytes=cp_target,
                            strip_thought_signatures="gemini-2.5" in (target.model.id or model_name).lower(),
                        )
                        if cp_res["changed"]:
                            wrapper["contents"] = cp_res["contents"]
                            res.compacted = True
                            res.compact_boundary = int(cp_res.get("boundary", 0))
                            res.mitm_rewritten = True
                            res.stage = "checkpoint_compacted"
                except Exception as exc:
                    res.stage_errors.append(f"checkpoint_slim:{type(exc).__name__}")
                res.wire_bytes = len(
                    json.dumps(wrapper, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                )
                res.rewrite_ms = round((time.monotonic() - t0) * 1000.0, 2)
                return res

            now = time.time()
            entry, idle_seconds, restarted = self.lifecycle.touch(session_key, now)
            user_boundary = is_user_boundary(contents)
            priority = str(cfg.get("compactor_priority", "native_only"))
            native_cp_max_tokens = max(0, int(cfg.get("native_checkpoint_max_tokens", 0) or 0))
            byom_native_fallback = (
                priority == "native_only"
                and native_cp_max_tokens > 0
                and user_boundary
            )
            auto_compact = (
                not is_helper
                and (
                    (bool(cfg.get("auto_compact", False)) and priority not in {"native_only", "off"} and user_boundary)
                    or byom_native_fallback
                )
            )
            if not identity or identity.startswith("msg0:"):
                res.limitations.append("session_identity_uses_initial_message")
            if bool(cfg.get("model_condense_enabled", False)) and cfg.get("model_condense_mode") == "llm_fallback":
                res.limitations.append("model_condense_local_only")

            # 1. Adaptive thinking & output budget shaping
            try:
                gc = wrapper.setdefault("generationConfig", {})
                if isinstance(gc, dict):
                    if not is_chatgpt_codex_provider(target.provider) and target.model.max_tokens > 0 and not gc.get("maxOutputTokens"):
                        cap = int(cfg.get("max_output_tokens_cap", 0))
                        if cap > 0 and target.model.max_tokens > cap:
                            gc["maxOutputTokens"] = cap
                    if target.model.reasoning and base_effort and bool(cfg.get("adaptive_thinking", False)):
                        gc.setdefault("thinkingConfig", {"thinkingLevel": base_effort.upper()})
                shaping = shape_generation_config(
                    wrapper,
                    contents,
                    adaptive_thinking=bool(cfg.get("adaptive_thinking", False)),
                    routine_thinking_budget=int(cfg.get("routine_thinking_budget", 1024)),
                    routine_thinking_level=str(cfg.get("routine_thinking_level", "LOW")),
                    thinking_budget_cap=int(cfg.get("thinking_budget_cap", 0)),
                    max_output_tokens_cap=int(cfg.get("max_output_tokens_cap", 0)),
                )
                res.turn_kind = str(shaping.get("turn_kind") or res.turn_kind)
                res.budget_shaped = bool(shaping.get("shaped"))
                if wrapper.get("generationConfig") != gemini_req.get("generationConfig", gemini_req.get("generation_config")):
                    res.mitm_rewritten = True
                if is_chatgpt_codex_provider(target.provider) and shaping.get("max_output_tokens"):
                    res.limitations.append("codex_backend_output_cap_unsupported")
                if target.provider.dialect != "anthropic-messages" and shaping.get("thinking_budget") is not None:
                    res.limitations.append("numeric_thinking_budget_not_supported_by_effort_api")
                res.shaping_reason = str(shaping.get("reason") or "")
                res.thinking_budget_req = shaping.get("thinking_budget")
                res.thinking_level_req = shaping.get("thinking_level")
                res.max_output_tokens_req = shaping.get("max_output_tokens")
                if res.budget_shaped and target.model.reasoning and res.thinking_level_req:
                    res.effective_effort = _lower_effort_if_shaped(base_effort, res.thinking_level_req)
            except Exception as exc:
                res.stage_errors.append(f"generation_shaping:{type(exc).__name__}")

            # 2. Prompt component inspection, stripping & tool schema minification
            raw_catalog: dict[str, Any] | None = None
            raw_parts: dict[str, str] | None = None
            disabled_ids: list[str] = []
            try:
                raw_catalog = inspect_prompt_components(wrapper, contents)
                raw_parts = hash_context_parts(wrapper)
            except Exception as exc:
                res.stage_errors.append(f"prompt_inspection:{type(exc).__name__}")
                raw_catalog = None
                raw_parts = None

            try:
                disabled_ids = list(cfg.get("disabled_prompt_components") or [])
                minify_tools = bool(cfg.get("minify_tool_schemas", True))
                compact_manifests = bool(cfg.get("compact_manifests", True))
                td_max = int(cfg.get("tool_desc_max_chars", 120))
                if disabled_ids or minify_tools or compact_manifests:
                    strip_res = strip_prompt_components(
                        wrapper,
                        contents,
                        disabled_ids=disabled_ids,
                        minify_tool_schemas=minify_tools,
                        tool_desc_max_chars=td_max,
                        compact_manifests=compact_manifests,
                        tool_desc_cache=self.tool_desc_cache.snapshot(),
                    )
                    if strip_res.get("stripped"):
                        res.stripped_count = (
                            len(strip_res.get("stripped_ids") or [])
                            + int(strip_res.get("minified_tools") or 0)
                            + int(strip_res.get("compacted_manifests") or 0)
                        )
                        res.stripped_chars = int(strip_res.get("chars_removed") or 0)
                        res.mitm_rewritten = True
            except Exception as exc:
                res.stage_errors.append(f"prompt_stripping:{type(exc).__name__}")

            # 3. Relocate dynamic system blocks so prompt cache prefix stays stable
            try:
                if bool(cfg.get("relocate_dynamic_sys_tags", True)):
                    reloc_res = relocate_dynamic_system_blocks(wrapper, contents, relocate_to_tail=False)
                    if reloc_res.get("relocated"):
                        res.relocated_chars = int(reloc_res.get("removed_chars") or 0)
                        res.mitm_rewritten = True
            except Exception as exc:
                res.stage_errors.append(f"system_relocation:{type(exc).__name__}")

            # Stabilize non-structural prompt drift, but NEVER defer changed rules/tools.
            try:
                if bool(cfg.get("pin_system_instruction", True)):
                    pin = self.pinned_system.reconcile(
                        wrapper, contents, session_key=session_key,
                        # Uncatalogued system prose may also contain rules. After
                        # dynamic-tag relocation, invalidate on ANY remaining change.
                        strip_sig=[disabled_ids, minify_tools, compact_manifests, td_max,
                                   wrapper.get("systemInstruction")],
                    )
                    res.system_pin_action = pin["action"]
                    if pin["action"] == "restored":
                        res.mitm_rewritten = True
            except Exception as exc:
                res.stage_errors.append(f"system_pin:{type(exc).__name__}")

            # 3b. Persist prompt catalog so Dashboard Prompt Inspector stays fresh on BYOM traffic
            try:
                eff_parts = hash_context_parts(wrapper)
                res.sys_hash = str(eff_parts.get("sys_hash") or "")
                res.tools_hash = str(eff_parts.get("tools_hash") or "")
                if (
                    not is_helper
                    and res.turn_kind != "checkpoint"
                    and raw_catalog is not None
                    and raw_catalog.get("components")
                ):
                    self.prompt_catalog.observe(
                        raw_catalog,
                        model=model_name,
                        raw_sys_hash=(raw_parts or {}).get("sys_hash", ""),
                        raw_tools_hash=(raw_parts or {}).get("tools_hash", ""),
                        eff_sys_hash=res.sys_hash,
                        eff_tools_hash=res.tools_hash,
                        chars_removed=int(res.stripped_chars),
                        disabled_ids=disabled_ids,
                    )
            except Exception as exc:
                res.stage_errors.append(f"prompt_catalog:{type(exc).__name__}")

            # 3c. Post-compact Continuity Bundle + Epoch Memory injection (parity with native Gemini)
            try:
                if pc_has_identity and bool(cfg.get("frostshield_enabled", True)):
                    if bool(cfg.get("frostshield_ground_truth", True)):
                        self.session_truth.observe_request(scoped_truth_key, contents)
                    if contents and is_native_compaction_summary_msg(contents[0]):
                        pc_injected, ep_chars, cb_chars = self.post_compact.apply_post_compact_injection(
                            contents,
                            store=self._get_context_store(),
                            fb_sid=fb_sid,
                            truth_key=truth_key,
                            request_cwd=raw_request_cwd,
                            enabled=pc_enabled,
                            max_chars=pc_max_chars,
                            max_turns=pc_tail_turns,
                        )
                        if pc_injected:
                            res.post_compact_chars = ep_chars + cb_chars
                            res.mitm_rewritten = True
                    else:
                        self.post_compact.record_main_contents(
                            contents,
                            fb_sid=fb_sid,
                            truth_key=truth_key,
                            request_cwd=raw_request_cwd,
                        )
            except Exception as exc:
                res.stage_errors.append(f"post_compact_continuity:{type(exc).__name__}")

            # Cold-cache pruning: freeze a digest-validated cutoff and replay it on
            # warm turns instead of sliding the boundary and busting cache each turn.
            try:
                enabled = os.environ.get("FROSTBYTE_COMPACTION_ON_EXPIRY", "1").lower() not in {"0", "false", "no", "off"}
                ttl = float(os.environ.get("FROSTBYTE_COMPACTION_ON_EXPIRY_IDLE_SEC", cache_ttl(self.mitm_dir, model_name)))
                cold = enabled and ttl > 0 and idle_seconds is not None and idle_seconds >= ttl and user_boundary
                epoch = entry.get("prune")
                valid_epoch = isinstance(epoch, dict) and 0 < epoch.get("cutoff", 0) <= len(contents) and prefix_digest(contents, epoch["cutoff"]) == epoch.get("digest")
                if cold or (enabled and valid_epoch):
                    cutoff = max(0, len(contents) - max(0, int(os.environ.get("FROSTBYTE_COMPACTION_ON_EXPIRY_KEEP_TAIL_MSGS", "6")))) if cold else epoch["cutoff"]
                    digest = prefix_digest(contents, cutoff)
                    kwargs = {} if cold else {"pinned_preserved_test_idx": epoch.get("preserved_idx")}
                    pruned = prune_expired_tool_outputs(
                        contents, self._get_context_store(), keep_tail_msgs=len(contents) - cutoff,
                        min_chars=max(120, int(os.environ.get("FROSTBYTE_COMPACTION_ON_EXPIRY_MIN_CHARS", "6144"))), **kwargs,
                    )
                    if pruned["saved_chars"] > 0:
                        entry["prune"] = {"cutoff": cutoff, "digest": digest, "preserved_idx": pruned.get("preserved_last_test_idx")}
                        res.expired_saved_chars = int(pruned["saved_chars"])
                        res.mitm_rewritten = True
                elif epoch and not valid_epoch:
                    entry.pop("prune", None)
            except Exception as exc:
                res.stage_errors.append(f"expiry_prune:{type(exc).__name__}")

            # 4. Externalize oversized tool responses into FrostByte ContextStore
            # Pin messages/parts sent raw due to preserve_latest=True so they are never
            # retroactively externalized inside a warm cached prefix on later turns,
            # while batch-capped sibling parts stay archived deterministically.
            try:
                if bool(cfg.get("externalize_large_responses", True)):
                    ext_min = max(4096, int(cfg.get("externalize_min_bytes", 20480)))
                    ext_preserve_latest = bool(cfg.get("externalize_preserve_latest", True))
                    raw_pinned = entry.get("ext_preserved_indices")
                    ext_pinned = {
                        int(i) for i in raw_pinned
                        if isinstance(i, int) and 0 <= i < len(contents)
                    } if isinstance(raw_pinned, list) else set()
                    raw_pinned_parts = entry.get("ext_preserved_parts")
                    ext_pinned_parts: dict[int, set[int]] = {}
                    if isinstance(raw_pinned_parts, list):
                        for pair in raw_pinned_parts:
                            if (
                                isinstance(pair, (list, tuple))
                                and len(pair) == 2
                                and isinstance(pair[0], int)
                                and isinstance(pair[1], int)
                                and 0 <= pair[0] < len(contents)
                                and pair[1] >= 0
                                and pair[0] not in ext_pinned
                            ):
                                ext_pinned_parts.setdefault(int(pair[0]), set()).add(int(pair[1]))
                    ext_res = externalize_large_function_responses(
                        contents,
                        self._get_context_store(),
                        min_bytes=ext_min,
                        preserve_latest=ext_preserve_latest,
                        skip_msg_indices=ext_pinned or None,
                        skip_part_indices=ext_pinned_parts or None,
                    )
                    newly_preserved = ext_res.get("raw_preserved_indices") or []
                    if newly_preserved:
                        ext_pinned.update(int(i) for i in newly_preserved)
                    newly_preserved_parts = ext_res.get("raw_preserved_parts") or []
                    for _mi, _pi in newly_preserved_parts:
                        if int(_mi) not in ext_pinned:
                            ext_pinned_parts.setdefault(int(_mi), set()).add(int(_pi))
                    if ext_pinned:
                        entry["ext_preserved_indices"] = sorted(ext_pinned)
                    elif "ext_preserved_indices" in entry:
                        entry.pop("ext_preserved_indices", None)
                    if ext_pinned_parts:
                        entry["ext_preserved_parts"] = sorted(
                            [mi, pi] for mi, pset in ext_pinned_parts.items() for pi in pset
                        )
                    elif "ext_preserved_parts" in entry:
                        entry.pop("ext_preserved_parts", None)
                    if int(ext_res.get("externalized") or 0) > 0:
                        res.externalized_count = int(ext_res.get("externalized") or 0)
                        res.externalized_saved_chars = int(ext_res.get("saved_chars") or 0)
                        res.mitm_rewritten = True
            except Exception as exc:
                res.stage_errors.append(f"externalization:{type(exc).__name__}")

            # 5. Prefix rewriting, tail pre-send condensing, read dedup & epoch compaction
            ctx_hash = ""
            try:
                ctx_hash = hash_context_config(wrapper)
            except Exception as exc:
                res.stage_errors.append(f"context_hash:{type(exc).__name__}")
                ctx_hash = ""
            res.context_config_hash = ctx_hash

            rw_result: dict[str, Any] = {"skipped": True, "messages": len(contents), "contents": contents}
            try:
                cfg_compact_min_chars = int(cfg.get("compact_min_chars", DEFAULT_COMPACT_MIN_CHARS))
                eff_native_tok = (
                    min(target.model.context_window, native_cp_max_tokens)
                    if target.model.context_window > 0
                    else native_cp_max_tokens
                )
                eff_compact_min_chars = (
                    eff_native_tok * 3
                    if byom_native_fallback
                    else max(240_000 if priority == "native_first" else 0, cfg_compact_min_chars)
                )
                rw_result = self.rewriter.apply(
                    contents,
                    auto_compact=auto_compact,
                    model=model_name,
                    context_config_hash=ctx_hash,
                    compact_min_messages=max(80 if priority == "native_first" else 0, int(cfg.get("compact_min_messages", DEFAULT_COMPACT_MIN_MESSAGES))),
                    compact_min_chars=eff_compact_min_chars,
                    base_prefix_chars=len(json.dumps({k: v for k, v in wrapper.items() if k != "contents"}, ensure_ascii=False)),
                    idle_seconds=idle_seconds,
                    idle_compact_ttl_sec=float(cfg.get("idle_compact_ttl_sec", 0)),
                    idle_compact_min_chars=int(cfg.get("idle_compact_min_chars", 140_000)),
                    restart_compact=(
                        not is_helper
                        and bool(cfg.get("restart_compact", True))
                        and restarted
                        and idle_seconds is not None
                        and idle_seconds >= float(cfg.get("restart_compact_min_idle_sec", 240))
                    ),
                    compact_summary_budget=int(
                        cfg.get("compact_summary_budget", DEFAULT_COMPACT_SUMMARY_BUDGET)
                    ),
                    compact_keep_recent_turns=int(
                        cfg.get("compact_keep_recent_turns", DEFAULT_COMPACT_KEEP_RECENT_TURNS)
                    ),
                    drop_old_thoughts=bool(cfg.get("drop_old_thoughts", True)),
                    prune_idle_skills=bool(cfg.get("prune_idle_skills", True)),
                    verify_compact=bool(cfg.get("verify_compact", False)),
                    verify_compact_min_chars=int(cfg.get("verify_compact_min_chars", 100_000)),
                    verify_compact_min_messages=int(cfg.get("verify_compact_min_messages", 12)),
                    verify_compact_cooldown_sec=int(cfg.get("verify_compact_cooldown_sec", 180)),
                    compact_min_savings_ratio=float(cfg.get("compact_min_savings_ratio", 3.0)),
                    session_key=session_key,
                )
                if not rw_result.get("skipped"):
                    wrapper["contents"] = rw_result["contents"]
                    res.mitm_rewritten = True
                    res.compacted = bool(rw_result.get("compacted"))
                    res.compact_boundary = int(rw_result.get("compact_boundary") or 0)
                    res.prefix_raw_chars = int(rw_result.get("raw_chars") or 0)
                    res.prefix_out_chars = int(rw_result.get("out_chars") or 0)
                    res.tail_rewritten = bool(rw_result.get("tail_rewritten"))
                    res.tail_raw_chars = int(rw_result.get("tail_raw_chars") or 0)
                    res.tail_out_chars = int(rw_result.get("tail_out_chars") or 0)
                    res.volatile_prefix_count = int(rw_result.get("volatile_prefix_count") or 0)
                    res.volatile_prefix_kinds = list(rw_result.get("volatile_prefix_kinds") or [])
                    if res.compacted:
                        res.stage = "compacted"
                        if not is_helper:
                            try:
                                from ..hook import record_compaction_epoch

                                record_compaction_epoch(self.mitm_dir.parent / "cache", sid=fb_sid)
                            except Exception:
                                pass
                    elif res.tail_rewritten and int(rw_result.get("boundary") or 0) == 0:
                        res.stage = "tail_only"
                    elif int(rw_result.get("boundary") or 0) > 0:
                        res.stage = "frozen_hit"
                    else:
                        res.stage = "rewritten"
                elif res.mitm_rewritten:
                    res.stage = "byom_stripped"
            except Exception as exc:
                res.stage_errors.append(f"prefix_rewrite:{type(exc).__name__}")

            self.lifecycle.save()
            cfg_snap = dict(cfg)
            opt_scope = session_key or fb_sid or target.ref

        # 6. Auto Prompt Polish & idempotent Head-Shot fallback OUTSIDE self._lock so
        # loopback BYOM helper calls (Prompt Polish / Head-Shot resolver) can NEVER
        # self-deadlock against this lock or block concurrent sessions.
        if not is_helper and isinstance(wrapper.get("contents"), list):
            eff_contents = wrapper["contents"]
            try:
                if self._apply_prompt_polish(
                    eff_contents,
                    cfg=cfg_snap,
                    scope=opt_scope,
                    target_ref=target.ref,
                ):
                    res.prompt_polished = True
                    res.mitm_rewritten = True
            except Exception as exc:
                res.stage_errors.append(f"prompt_polish:{type(exc).__name__}")

            try:
                if self._apply_byom_headshot_fallback(
                    eff_contents,
                    scope=opt_scope,
                    raw_request_cwd=raw_request_cwd,
                    fb_sid=fb_sid,
                ):
                    res.headshot_injected = True
                    res.mitm_rewritten = True
            except Exception as exc:
                res.stage_errors.append(f"headshot:{type(exc).__name__}")

        res.wire_bytes = len(
            json.dumps(wrapper, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        res.rewrite_ms = round((time.monotonic() - t0) * 1000.0, 2)

        if res.mitm_rewritten or res.total_saved_chars > 0:
            saved_bytes = max(0, res.raw_bytes - res.wire_bytes)
            rec_raw = (
                res.prefix_raw_chars
                if res.prefix_raw_chars > 0
                else (res.tail_raw_chars if res.tail_raw_chars > 0 else res.raw_bytes)
            )
            rec_out = (
                res.prefix_out_chars
                if res.prefix_raw_chars > 0
                else (res.tail_out_chars if res.tail_out_chars > 0 else res.wire_bytes)
            )
            # Ensure total savings from strip + externalize + rewrite are reflected cleanly
            if rec_raw <= rec_out and saved_bytes > 0:
                rec_raw = res.raw_bytes
                rec_out = res.wire_bytes
            res.ledger_record = {
                "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "host": f"byom:{target.provider.id}",
                "path": f"/v1beta/models/{target.ref}",
                "model": model_name,
                "stage": res.stage,
                "messages": res.messages,
                "boundary": int(rw_result.get("boundary") or 0),
                "fresh": bool(rw_result.get("fresh")),
                "extended": bool(rw_result.get("extended")),
                "raw_chars": rec_raw,
                "out_chars": rec_out,
                "prefix_saved_chars": max(0, res.prefix_raw_chars - res.prefix_out_chars),
                "prefix_raw_chars": res.prefix_raw_chars,
                "prefix_out_chars": res.prefix_out_chars,
                "tail_rewritten": res.tail_rewritten,
                "tail_raw_chars": res.tail_raw_chars,
                "tail_out_chars": res.tail_out_chars,
                "stripped_chars": res.stripped_chars,
                "post_compact_chars": res.post_compact_chars,
                "externalized_saved_chars": res.externalized_saved_chars,
                "expired_saved_chars": res.expired_saved_chars,
                "system_pin_action": res.system_pin_action,
                "limitations": res.limitations,
                "stage_errors": res.stage_errors,
                "thoughts_dropped_chars": int(rw_result.get("thoughts_dropped_chars") or 0),
                "context_config_hash": res.context_config_hash,
                "compacted": res.compacted,
                "compact_boundary": res.compact_boundary,
                "prompt_polished": res.prompt_polished,
                "headshot_injected": res.headshot_injected,
                "volatile_prefix_count": res.volatile_prefix_count,
                "volatile_prefix_kinds": res.volatile_prefix_kinds,
                "rewrite_ms": res.rewrite_ms,
            }
            with self._lock:
                self._append_ledger(res.ledger_record)

        return res
    def _load_json_str_cache(self, filename: str) -> dict[str, str]:
        p = self.mitm_dir / filename
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}
        except Exception:
            pass
        return {}

    def _save_json_str_cache(self, filename: str, cache: dict[str, str], *, max_entries: int = 256) -> None:
        p = self.mitm_dir / filename
        try:
            if len(cache) > max_entries:
                for k in list(cache.keys())[:-max_entries]:
                    cache.pop(k, None)
            self.mitm_dir.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, p)
        except Exception:
            pass

    @staticmethod
    def _extract_plain_user_text(msg: dict[str, Any], *, skip_marker: str = "") -> str | None:
        if str(msg.get("role") or "user").strip().lower() != "user":
            return None
        parts = msg.get("parts")
        if not isinstance(parts, list):
            return None
        if any(isinstance(p, dict) and ("functionResponse" in p or "function_response" in p) for p in parts):
            return None
        if skip_marker and any(
            isinstance(p, dict) and isinstance(p.get("text"), str) and skip_marker in p["text"]
            for p in parts
        ):
            return None
        txt_parts = [p["text"] for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)]
        joined = "\n".join(txt_parts).strip()
        return joined or None

    @staticmethod
    def _extract_user_request_inner(text: str) -> str:
        m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", text, flags=re.S | re.I)
        return (m.group(1) if m else text).strip()

    def _apply_prompt_polish(
        self,
        contents: list[Any],
        *,
        cfg: dict[str, Any],
        scope: str,
        target_ref: str,
    ) -> bool:
        """Append-only, byte-stable Auto Prompt Polish (parity with native MITM pipeline)."""
        from ..prompt_improve import (
            PROMPT_IMPROVE_MARKER,
            PROMPT_POLISH_DEFAULT_MODEL,
            PROMPT_POLISH_VERSION,
            append_prompt_improve_log,
            call_prompt_polish_helper,
            extract_prefix_trigger,
            polish_prompt,
            prompt_improve_mode,
            should_trigger_auto_polish,
        )

        if not isinstance(contents, list) or not contents:
            return False

        pi_model = (
            os.environ.get("FROSTBYTE_PROMPT_IMPROVE_MODEL", "").strip()
            or str(cfg.get("prompt_improve_model") or "").strip()
            or PROMPT_POLISH_DEFAULT_MODEL
        )

        # Step 1: Re-apply previously persisted polish blocks under lock (fast, memory-only)
        with self._lock:
            if self._prompt_improve_cache is None:
                self._prompt_improve_cache = self._load_json_str_cache("prompt_improve_cache.json")
            cache = self._prompt_improve_cache
            reapplied_any = False
            for msg in contents:
                if not isinstance(msg, dict):
                    continue
                joined = self._extract_plain_user_text(msg, skip_marker=PROMPT_IMPROVE_MARKER)
                if not joined:
                    continue
                sh = hashlib.sha256(joined.encode("utf-8", errors="replace")).hexdigest()[:16]
                vck = f"{scope}::{sh}::{pi_model}::{PROMPT_POLISH_VERSION}"
                ck = f"{scope}::{sh}"
                cached_block = cache.get(vck) or cache.get(ck)
                if cached_block:
                    msg["parts"].append({"text": cached_block})
                    reapplied_any = True

        env_pi = os.environ.get("FROSTBYTE_PROMPT_IMPROVE", "").strip().lower()
        if env_pi in {"off", "0", "false", "no"}:
            mode = "off"
        else:
            cfg_mode = str(cfg.get("prompt_improve_mode") or "").strip().lower()
            mode = cfg_mode if cfg_mode in {"off", "prefix", "auto"} else prompt_improve_mode()
        if mode == "off":
            return reapplied_any

        last_model_idx = -1
        for idx, m in enumerate(contents):
            if isinstance(m, dict) and str(m.get("role") or "").strip().lower() in {"model", "assistant"}:
                last_model_idx = idx
        tail_start = last_model_idx + 1

        target_msg: dict[str, Any] | None = None
        target_text = ""
        fallback_msg: dict[str, Any] | None = None
        fallback_text = ""
        for msg in reversed(contents[tail_start:]):
            if not isinstance(msg, dict):
                continue
            joined = self._extract_plain_user_text(msg, skip_marker=PROMPT_IMPROVE_MARKER)
            if not joined:
                continue
            upper_joined = joined.upper()
            if (
                "<SYSTEM_MESSAGE>" in upper_joined
                or "[FROSTBYTE HEAD-SHOT" in upper_joined
                or "[FROSTBYTE MINI-TEAM" in upper_joined
                or "[FROSTBYTE_PROMPT_IMPROVE]" in upper_joined
            ):
                continue
            if "<USER_REQUEST>" in upper_joined:
                target_msg = msg
                target_text = joined
                break
            if fallback_msg is None:
                fallback_msg = msg
                fallback_text = joined
        if target_msg is None:
            target_msg = fallback_msg
            target_text = fallback_text
        if target_msg is None or not target_text:
            return reapplied_any

        raw_inner = self._extract_user_request_inner(target_text)
        has_prefix, clean_prompt = extract_prefix_trigger(raw_inner)
        if mode == "prefix" and not has_prefix:
            return reapplied_any

        should_run, _gate_reason = should_trigger_auto_polish(clean_prompt, force=has_prefix)
        if not should_run:
            return reapplied_any

        step_hash = hashlib.sha256(target_text.encode("utf-8", errors="replace")).hexdigest()[:16]
        pinned_key = f"{scope}::{step_hash}"
        versioned_key = f"{scope}::{step_hash}::{pi_model}::{PROMPT_POLISH_VERSION}"
        now_mono = time.monotonic()
        with self._lock:
            cache = self._prompt_improve_cache or {}
            if versioned_key in cache or (pinned_key in cache and cache[pinned_key]):
                return reapplied_any
            if now_mono < float(self._prompt_improve_backoff_until.get(scope, 0.0)):
                return reapplied_any

        def _invoke_polish(_p: str) -> dict[str, Any]:
            return call_prompt_polish_helper(
                _p,
                upstream_url="",
                headers=None,
                wrapper_template=None,
                model=pi_model,
                timeout_sec=3.0,
                record_usage=None,
                mitm_dir=self.mitm_dir,
            )

        res = polish_prompt(
            clean_prompt,
            helper_fn=_invoke_polish,
            model=pi_model,
            force=has_prefix,
        )
        if res.helper_used:
            append_prompt_improve_log(
                self.mitm_dir / "prompt_improve_log.jsonl",
                {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "kind": "prompt_polish",
                    "polish_version": PROMPT_POLISH_VERSION,
                    "source": f"byom:{target_ref}",
                    "mode": mode,
                    "force_prefix": bool(has_prefix),
                    "status": res.status,
                    "reason": res.reason,
                    "needs_polish": bool(res.needs_polish),
                    "model": pi_model,
                    "helper_used": True,
                    "latency_ms": int((res.metrics or {}).get("latency_ms", 0) or 0),
                    "prompt_tokens": int((res.metrics or {}).get("prompt_tokens", 0) or 0),
                    "output_tokens": int((res.metrics or {}).get("output_tokens", 0) or 0),
                    "original": res.original[:280],
                    "improved": res.polished[:400],
                    "typo_fixes": list(res.typo_fixes or []),
                },
            )
        if res.status == "fallback" and res.reason.startswith("helper_error:"):
            with self._lock:
                self._prompt_improve_backoff_until[scope] = now_mono + 60.0
            return reapplied_any
        if res.status != "polished" or not res.rendered:
            with self._lock:
                if self._prompt_improve_cache is None:
                    self._prompt_improve_cache = {}
                self._prompt_improve_cache[versioned_key] = ""
                self._save_json_str_cache("prompt_improve_cache.json", self._prompt_improve_cache)
            return reapplied_any

        block = f"\n\n{PROMPT_IMPROVE_MARKER}\n{res.rendered}\n[/{PROMPT_IMPROVE_MARKER.strip('[]')}]"
        with self._lock:
            if self._prompt_improve_cache is None:
                self._prompt_improve_cache = {}
            self._prompt_improve_cache[versioned_key] = block
            self._prompt_improve_cache[pinned_key] = block
            self._save_json_str_cache("prompt_improve_cache.json", self._prompt_improve_cache)
        target_msg["parts"].append({"text": block})
        return True

    @staticmethod
    def _has_recent_pre_invocation_event(
        data_dir: Path,
        *,
        sid: str,
        prompt_hash: str,
        max_age_sec: float = 300.0,
    ) -> bool:
        """Return True if PreInvocation already recorded a Head-Shot decision (inject or skip)
        for *(sid, prompt_hash)* recently, preventing duplicate ``byom_fallback`` execution.
        """
        sid_clean = str(sid or "").strip()
        ph_clean = str(prompt_hash or "").strip()
        if not sid_clean or not ph_clean:
            return False
        events_path = data_dir / "headshot_events.jsonl"
        if not events_path.is_file():
            return False
        try:
            fsize = events_path.stat().st_size
            read_bytes = min(fsize, 65536)
            with events_path.open("rb") as fh:
                if fsize > read_bytes:
                    fh.seek(fsize - read_bytes)
                tail_raw = fh.read().decode("utf-8", errors="replace")
            now_ts = time.time()
            for raw_line in reversed(tail_raw.splitlines()):
                if sid_clean not in raw_line or ph_clean not in raw_line:
                    continue
                try:
                    ev = json.loads(raw_line)
                except Exception:
                    continue
                if not isinstance(ev, dict):
                    continue
                if str(ev.get("sid") or "").strip() != sid_clean:
                    continue
                if str(ev.get("event_type") or "").strip() != "pre_invocation":
                    continue
                if str(ev.get("prompt_hash") or "").strip() != ph_clean:
                    continue
                ts_str = str(ev.get("ts") or "").strip()
                if ts_str:
                    try:
                        ev_dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                        if (now_ts - ev_dt.timestamp()) > max_age_sec:
                            return False
                    except Exception:
                        pass
                return True
        except Exception:
            return False
        return False

    def _apply_byom_headshot_fallback(
        self,
        contents: list[Any],
        *,
        scope: str,
        raw_request_cwd: str,
        fb_sid: str,
    ) -> bool:
        """Idempotent Head-Shot Target Pack fallback for BYOM sessions without a PreInvocation hook.

        - In Antigravity IDE/CLI, PreInvocation already evaluates Head-Shot (inject OR skip)
          for every turn, so this helper detects PreInvocation markers / recent decisions and
          exits in 0 ms without re-running Head-Shot.
        - Runs ``build_headshot_pack`` OUTSIDE ``self._lock`` so loopback BYOM resolver calls
          can never self-deadlock or stall concurrent sessions.
        """
        if os.environ.get("FROSTBYTE_HEADSHOT", "1").strip().lower() in {"0", "false", "no", "off"}:
            return False
        if os.environ.get("FROSTBYTE_BYOM_HEADSHOT", "1").strip().lower() in {"0", "false", "no", "off"}:
            return False
        if not isinstance(contents, list) or not contents:
            return False

        marker = "[FrostByte Head-Shot Target Pack"
        pre_inv_markers = (
            marker,
            "injected by a PreInvocation hook",
            "[FrostByte Live Git State",
            "[FrostByte Mini-Team",
        )
        # Step 1: Re-apply any previously pinned BYOM Head-Shot packs under lock (fast, memory-only)
        with self._lock:
            if self._byom_headshot_cache is None:
                self._byom_headshot_cache = self._load_json_str_cache("byom_headshot_cache.json")
            cache = self._byom_headshot_cache
            reapplied_any = False
            for msg in contents:
                if not isinstance(msg, dict):
                    continue
                joined = self._extract_plain_user_text(msg, skip_marker=marker)
                if not joined:
                    continue
                sh = hashlib.sha256(joined.encode("utf-8", errors="replace")).hexdigest()[:16]
                ck = f"{scope}::{sh}"
                cached_pack = cache.get(ck)
                if cached_pack:
                    msg["parts"].append({"text": cached_pack})
                    reapplied_any = True

        if not raw_request_cwd:
            return reapplied_any
        try:
            repo_root = Path(raw_request_cwd)
            if not repo_root.is_dir():
                return reapplied_any
        except Exception:
            return reapplied_any

        last_model_idx = -1
        for idx, m in enumerate(contents):
            if isinstance(m, dict) and str(m.get("role") or "").strip().lower() in {"model", "assistant"}:
                last_model_idx = idx
        tail_start = last_model_idx + 1

        # If PreInvocation hook already ran in this turn (injected Head-Shot, skipped Head-Shot,
        # or injected Live Git State / Mini-Team), skip cleanly in 0 ms (no duplicate fallback).
        for m in contents[tail_start:]:
            if not isinstance(m, dict):
                continue
            for p in m.get("parts") or []:
                if isinstance(p, dict) and isinstance(p.get("text"), str):
                    ptxt = p["text"]
                    if any(pm in ptxt for pm in pre_inv_markers):
                        return reapplied_any

        target_msg: dict[str, Any] | None = None
        target_text = ""
        for msg in reversed(contents[tail_start:]):
            if not isinstance(msg, dict):
                continue
            joined = self._extract_plain_user_text(msg, skip_marker=marker)
            if not joined:
                continue
            upper_joined = joined.upper()
            if "<SYSTEM_MESSAGE>" in upper_joined or "[FROSTBYTE MINI-TEAM" in upper_joined:
                continue
            target_msg = msg
            target_text = joined
            break
        if target_msg is None or not target_text:
            return reapplied_any

        sh = hashlib.sha256(target_text.encode("utf-8", errors="replace")).hexdigest()[:16]
        ck = f"{scope}::{sh}"
        with self._lock:
            if ck in (self._byom_headshot_cache or {}):
                return reapplied_any

        clean_prompt = self._extract_user_request_inner(target_text)
        if not clean_prompt:
            with self._lock:
                if self._byom_headshot_cache is None:
                    self._byom_headshot_cache = {}
                self._byom_headshot_cache[ck] = ""
            return reapplied_any

        from ..headshot import append_headshot_event, build_headshot_pack, normalize_prompt_hash

        # Even if PreInvocation returned {} (e.g. non-git workspace + skipped Head-Shot),
        # avoid re-running Head-Shot when PreInvocation already recorded a decision for this turn.
        if fb_sid and self._has_recent_pre_invocation_event(
            self.mitm_dir.parent,
            sid=fb_sid,
            prompt_hash=normalize_prompt_hash(clean_prompt),
        ):
            with self._lock:
                if self._byom_headshot_cache is None:
                    self._byom_headshot_cache = {}
                self._byom_headshot_cache[ck] = ""
                self._save_json_str_cache("byom_headshot_cache.json", self._byom_headshot_cache)
            return reapplied_any

        pack = build_headshot_pack(
            clean_prompt,
            repo_root,
            sid=fb_sid or scope,
            explicit_workspace=True,
            auto_index_cbm=True,
            mitm_dir=self.mitm_dir,
        )
        rendered = str(pack.rendered or "").strip() if pack.has_content else ""
        try:
            tele = pack.inferred_telemetry if isinstance(pack.inferred_telemetry, dict) else {}
            append_headshot_event(
                prompt=clean_prompt,
                workspace=repo_root,
                sid=fb_sid or scope,
                event_type="byom_fallback",
                injected=bool(rendered),
                pack_hash=str(pack.pack_hash or ""),
                source=str(pack.source or "none"),
                latency_ms=float(pack.latency_ms or 0.0),
                pack_bytes=len(rendered.encode("utf-8")) if rendered else 0,
                targets=pack.targets,
                candidates=pack.candidates,
                tests=pack.tests,
                graph_expanded=bool(pack.graph_expanded),
                skipped_reason=str(pack.skipped_reason or ""),
                action=str(tele.get("tier2_action") or tele.get("action") or ("read" if rendered else "skip")),
                reason=str(tele.get("tier2_reason") or tele.get("reason") or ""),
                model=str(tele.get("tier2_model") or tele.get("model") or ""),
                provider=str(tele.get("tier2_provider") or tele.get("provider") or ""),
                rendered=rendered,
                data_dir=self.mitm_dir.parent,
            )
        except Exception:
            pass
        if not rendered:
            with self._lock:
                if self._byom_headshot_cache is None:
                    self._byom_headshot_cache = {}
                self._byom_headshot_cache[ck] = ""
                self._save_json_str_cache("byom_headshot_cache.json", self._byom_headshot_cache)
            return reapplied_any

        block = f"\n\n{rendered}"
        with self._lock:
            if self._byom_headshot_cache is None:
                self._byom_headshot_cache = {}
            self._byom_headshot_cache[ck] = block
            self._save_json_str_cache("byom_headshot_cache.json", self._byom_headshot_cache)
        target_msg["parts"].append({"text": block})
        return True
    def _append_ledger(self, record: dict[str, Any]) -> None:
        try:
            self.mitm_dir.mkdir(parents=True, exist_ok=True)
            with (self.mitm_dir / "ledger.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        except Exception:
            pass
