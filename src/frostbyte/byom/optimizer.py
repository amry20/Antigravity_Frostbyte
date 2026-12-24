"""Unified FrostByte token-saving pipeline for ALL BYOM providers.

Applies the exact same FrostByte optimization stages used by ``mitm_pipeline.py``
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
import json
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..context_store import ContextStore, externalize_large_function_responses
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
    ToolDescCache,
    inspect_prompt_components,
    relocate_dynamic_system_blocks,
    strip_prompt_components,
)
from ..usage_collector import hash_context_parts
from .router import ResolvedTarget

_EFFORT_RANK = {
    "minimal": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
    "xhigh": 4,
    "max": 4,
}


def _extract_session_hint(contents: list[Any], target_ref: str) -> str:
    """Derive a stable per-conversation session key for BYOM prefix/compaction state."""
    for msg in contents[:4]:
        if not isinstance(msg, dict):
            continue
        for part in msg.get("parts") or []:
            if not isinstance(part, dict):
                continue
            txt = part.get("text")
            if isinstance(txt, str) and "fb_sid=" in txt:
                idx = txt.find("fb_sid=") + len("fb_sid=")
                end = idx
                while end < len(txt) and (txt[end].isalnum() or txt[end] in "-_"):
                    end += 1
                sid = txt[idx:end].strip()
                if sid:
                    return f"byom:{sid}"
    return f"byom:{target_ref}"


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
    stage: str = "passthrough"
    ledger_record: dict[str, Any] | None = field(default=None)

    @property
    def total_saved_chars(self) -> int:
        prefix_saved = max(0, self.prefix_raw_chars - self.prefix_out_chars)
        tail_saved = max(0, self.tail_raw_chars - self.tail_out_chars)
        return (
            self.stripped_chars
            + self.relocated_chars
            + self.externalized_saved_chars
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

        self.model_summary_store = ModelSummaryStore(
            self.mitm_dir / "byom_model_summaries.json", max_entries=1024
        )
        self.prompt_catalog = PromptCatalogStore(self.mitm_dir / PROMPT_CATALOG_FILENAME)
        self.tool_desc_cache = ToolDescCache(
            self.mitm_dir / TOOL_DESC_CACHE_FILENAME, max_entries=2048
        )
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
                os.environ.get("FROSTBYTE_MITM_PRESEND_CONDENSE_MIN_CHARS", "8000")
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
        self.rewriter.presend_condense_min_chars = max(0, int(cfg.get("presend_condense_min_chars", 8000)))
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
        return cfg

    def optimize(
        self,
        gemini_req: dict[str, Any],
        *,
        target: ResolvedTarget,
    ) -> BYOMOptimizationResult:
        """Run FrostByte's full token-saving pipeline on ``gemini_req`` for any BYOM target."""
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
                messages=n_msgs,
                raw_bytes=raw_bytes,
                wire_bytes=raw_bytes,
                rewrite_ms=round((time.monotonic() - t0) * 1000.0, 2),
            )

        wrapper = copy.deepcopy(gemini_req)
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
                messages=len(contents),
                raw_bytes=raw_bytes,
            )

            # 1. Adaptive thinking & output budget shaping
            try:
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
                res.shaping_reason = str(shaping.get("reason") or "")
                res.thinking_budget_req = shaping.get("thinking_budget")
                res.thinking_level_req = shaping.get("thinking_level")
                res.max_output_tokens_req = shaping.get("max_output_tokens")
                if res.budget_shaped and target.model.reasoning and res.thinking_level_req:
                    res.effective_effort = _lower_effort_if_shaped(base_effort, res.thinking_level_req)
            except Exception:
                pass

            # 2. Prompt component inspection, stripping & tool schema minification
            raw_catalog: dict[str, Any] | None = None
            raw_parts: dict[str, str] | None = None
            disabled_ids: list[str] = []
            try:
                raw_catalog = inspect_prompt_components(wrapper, contents)
                raw_parts = hash_context_parts(wrapper)
            except Exception:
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
            except Exception:
                pass

            # 3. Relocate dynamic system blocks so prompt cache prefix stays stable
            try:
                if bool(cfg.get("relocate_dynamic_sys_tags", True)):
                    reloc_res = relocate_dynamic_system_blocks(wrapper, contents, relocate_to_tail=False)
                    if reloc_res.get("relocated"):
                        res.relocated_chars = int(reloc_res.get("removed_chars") or 0)
                        res.mitm_rewritten = True
            except Exception:
                pass

            # 3b. Persist prompt catalog so Dashboard Prompt Inspector stays fresh on BYOM traffic
            try:
                if raw_catalog is not None and raw_catalog.get("components"):
                    eff_parts = hash_context_parts(wrapper)
                    self.prompt_catalog.observe(
                        raw_catalog,
                        model=model_name,
                        raw_sys_hash=(raw_parts or {}).get("sys_hash", ""),
                        raw_tools_hash=(raw_parts or {}).get("tools_hash", ""),
                        eff_sys_hash=eff_parts.get("sys_hash", ""),
                        eff_tools_hash=eff_parts.get("tools_hash", ""),
                        chars_removed=int(res.stripped_chars),
                        disabled_ids=disabled_ids,
                    )
            except Exception:
                pass

            # 4. Externalize oversized tool responses into FrostByte ContextStore
            try:
                if bool(cfg.get("externalize_large_responses", True)):
                    ext_min = max(4096, int(cfg.get("externalize_min_bytes", 32768)))
                    ext_preserve_latest = bool(cfg.get("externalize_preserve_latest", True))
                    ext_res = externalize_large_function_responses(
                        contents,
                        self._get_context_store(),
                        min_bytes=ext_min,
                        preserve_latest=ext_preserve_latest,
                    )
                    if int(ext_res.get("externalized") or 0) > 0:
                        res.externalized_count = int(ext_res.get("externalized") or 0)
                        res.externalized_saved_chars = int(ext_res.get("saved_chars") or 0)
                        res.mitm_rewritten = True
            except Exception:
                pass

            # 5. Prefix rewriting, tail pre-send condensing, read dedup & epoch compaction
            ctx_hash = ""
            try:
                ctx_hash = hash_context_config(wrapper)
            except Exception:
                ctx_hash = ""
            res.context_config_hash = ctx_hash

            rw_result: dict[str, Any] = {"skipped": True, "messages": len(contents), "contents": contents}
            try:
                session_key = _extract_session_hint(contents, target.ref)
                rw_result = self.rewriter.apply(
                    contents,
                    auto_compact=bool(cfg.get("auto_compact", False)),
                    model=model_name,
                    context_config_hash=ctx_hash,
                    compact_min_messages=int(cfg.get("compact_min_messages", DEFAULT_COMPACT_MIN_MESSAGES)),
                    compact_min_chars=int(cfg.get("compact_min_chars", DEFAULT_COMPACT_MIN_CHARS)),
                    compact_summary_budget=int(
                        cfg.get("compact_summary_budget", DEFAULT_COMPACT_SUMMARY_BUDGET)
                    ),
                    compact_keep_recent_turns=int(
                        cfg.get("compact_keep_recent_turns", DEFAULT_COMPACT_KEEP_RECENT_TURNS)
                    ),
                    drop_old_thoughts=bool(cfg.get("drop_old_thoughts", True)),
                    prune_idle_skills=bool(cfg.get("prune_idle_skills", True)),
                    verify_compact=bool(cfg.get("verify_compact", True)),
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
                    if res.compacted:
                        res.stage = "compacted"
                    elif res.tail_rewritten and int(rw_result.get("boundary") or 0) == 0:
                        res.stage = "tail_only"
                    elif int(rw_result.get("boundary") or 0) > 0:
                        res.stage = "frozen_hit"
                    else:
                        res.stage = "rewritten"
                elif res.mitm_rewritten:
                    res.stage = "byom_stripped"
            except Exception:
                pass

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
                    else (res.tail_out_chars if res.tail_raw_chars > 0 else res.wire_bytes)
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
                    "externalized_saved_chars": res.externalized_saved_chars,
                    "thoughts_dropped_chars": int(rw_result.get("thoughts_dropped_chars") or 0),
                    "context_config_hash": res.context_config_hash,
                    "compacted": res.compacted,
                    "compact_boundary": res.compact_boundary,
                    "rewrite_ms": res.rewrite_ms,
                }
                self._append_ledger(res.ledger_record)

            return res

    def _append_ledger(self, record: dict[str, Any]) -> None:
        try:
            self.mitm_dir.mkdir(parents=True, exist_ok=True)
            with (self.mitm_dir / "ledger.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        except Exception:
            pass
