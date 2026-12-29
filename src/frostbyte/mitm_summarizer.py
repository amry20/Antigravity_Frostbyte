"""PrefixRewriter orchestrator and backward-compatible MITM summarizer facade."""

from __future__ import annotations

from collections import Counter, OrderedDict
import base64
import difflib
import hashlib
import json
import math
from pathlib import Path
import re
import time
from typing import Any, Callable

from frostbyte.condenser import condense
from frostbyte.safe_mode import detect_safe_mode
from .sqz_filters import compact_aligned_table, compact_json_bookkeeping, meets_net_win_gate
from .turn_budget import budget_new_tool_batch

from .checkpoint_compactor import *  # noqa: F401, F403
from .epoch_compactor import *  # noqa: F401, F403
from .epoch_compactor import (
    _all_tool_calls_balanced,
    _clean_user_request_text,
    _compute_prefix_call_balance,
    _epoch_cache_key,
    _extract_compact_body,
    _find_compaction_target,
    _find_safe_parts_compact_cutoff,
    _has_function_response,
    _is_complete_boundary_at,
    _legacy_epoch_cache_key,
    detect_verified_success_in_tail,
    extract_compact_chain_depth,
    prune_idle_skill_messages,
)
from .tool_policy import (
    CURATED_CHECK_TOOLS as _CURATED_CHECK_TOOL_NAMES,
    EAGER_RESPONSE_TOOLS as _EAGER_RESPONSE_TOOL_NAMES,
    MITM_READ_TOOLS as _READ_TOOL_NAMES,
    PRESEND_CONDENSE_MCP_TOOLS as _PRESEND_CONDENSE_MCP_TOOLS,
    PRESEND_CONDENSE_TOOLS as _PRESEND_CONDENSE_TOOL_NAMES,
    WRITE_TOOLS as _WRITE_TOOL_NAMES,
    is_curated_frostbyte_call as _is_curated_frostbyte_call,
    is_presend_condense_tool as _is_presend_condense_tool,
)
from .tail_condenser import *  # noqa: F401, F403
from .tail_condenser import (
    _apply_text_block_dedups,
    archive_frozen_tool_args,
    _condense_call_args,
    _default_condense,
    _dumps,
    _extract_path_from_args,
    _extract_prev_user_context,
    _extract_read_meta_from_response,
    _extract_read_range_from_args,
    _extract_response_text,
    _extract_slice_request_items,
    _extract_verbatim_slice_sections,
    _extract_write_paths_from_args,
    _find_covering_range,
    _has_thought_signature,
    _is_batch_replace_write,
    _is_confirmed_full_slice_response,
    _is_droppable_unsigned_thought,
    _is_dry_run_edit,
    _is_error_read_response,
    _is_immutable_part,
    _is_mode_tagged_rng,
    _is_non_verbatim_read_summary,
    _is_protected_summary_text,
    _is_partial_or_stub_read,
    _is_valid_cached_model_summary,
    _make_semantic_arg_stub,
    _norm_dedup_path,
    _normalize_template,
    _parse_plain_line_range,
    _plan_dedup_targets,
    _resolve_mcp_tool,
    _rewritable_chars,
    _summarize_part,
    _tokenize,
)
from .headroom_transforms import (
    DEFAULT_COLD_PREFIX_TTL_SEC,
    build_relevance_query,
    cold_recompact_prefix,
    densify_json_arrays,
    detect_volatile_prefix,
    elide_dense_lines,
    fold_repeated_blocks,
    is_cold_prefix,
)

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


def _extract_response_plain_text(resp: Any) -> str:
    """Extract primary text payload from a Gemini functionResponse.response object."""
    if isinstance(resp, str):
        return resp
    if isinstance(resp, dict):
        for key in ("output", "text", "content", "result"):
            val = resp.get(key)
            if isinstance(val, str):
                return val
    return ""


def _record_dna_metric_safe(
    context_store: Any,
    dna_name: str,
    outcome: str,
    *,
    raw_chars: int = 0,
    out_chars: int = 0,
    source_id: int | None = None,
    recoverable: bool = False,
    reason: str = "",
) -> None:
    """Fail-safe helper to record per-DNA ROI telemetry without ever breaking rewrites."""
    if context_store is None:
        return
    rec_fn = getattr(context_store, "record_dna_metric", None)
    if not callable(rec_fn):
        return
    try:
        rec_fn(
            dna_name,
            outcome,
            raw_chars=raw_chars,
            out_chars=out_chars,
            source_id=source_id,
            recoverable=recoverable,
            reason=reason,
        )
    except Exception:
        pass


def _sqz_compact_response_part(
    part: dict[str, Any],
    *,
    query_tokens: set[str] | None = None,
    context_store: Any = None,
    tool_name: str = "",
) -> dict[str, Any] | None:
    """Apply lossless sqz/headroom compactors (and recoverable archived dense elision) to tool outputs."""
    fr = part.get("functionResponse")
    if not isinstance(fr, dict):
        return None
    resp = fr.get("response")
    if isinstance(resp, str):
        txt = resp
        field_key: str | None = None
    elif isinstance(resp, dict):
        field_key = None
        txt = ""
        for k in ("output", "text"):
            v = resp.get(k)
            if isinstance(v, str) and len(v) >= 240:
                field_key = k
                txt = v
                break
        if field_key is None:
            return None
    else:
        return None
    if len(txt) < 240:
        return None
    head = txt[:160]
    if (
        "[frostbyte:" in head
        or "[deduped:" in head
        or "[reread-diff:" in head
        or "[matured-read:" in head
        or "<SYSTEM_MESSAGE>" in txt
    ):
        return None
    if detect_safe_mode(txt).matched:
        return None

    cur = txt
    any_changed = False
    archived_source_id: int | None = None
    pending_metrics: list[dict[str, Any]] = []

    # Lossy dense-line elision is ONLY permitted when the raw payload is archived
    # into ContextStore with a valid recovery source_id (fail-safe lossless otherwise).
    if context_store is not None:
        dense_out, dense_cnt = elide_dense_lines(cur)
        if dense_cnt > 0:
            before_len = len(cur)
            try:
                idx_res = context_store.index_text(
                    label=f"sqz-dense:{tool_name or fr.get('name') or 'tool'}",
                    content=txt,
                    source_type="text",
                )
                sid = getattr(idx_res, "source_id", None)
            except Exception:
                sid = None
            if isinstance(sid, int) and sid > 0:
                ptr = (
                    f"[frostbyte: raw output archived in source_id={sid}; "
                    f"recover elided lines with fb_search(source_id={sid}) or fb_read_slices(source_id={sid})]"
                )
                candidate = f"{dense_out.rstrip()}\n{ptr}"
                if meets_net_win_gate(len(cur.encode("utf-8")), len(candidate.encode("utf-8"))):
                    cur = candidate
                    any_changed = True
                    archived_source_id = sid
                    pending_metrics.append({
                        "dna_name": "sqz_dense_elision",
                        "outcome": "applied",
                        "raw_chars": before_len,
                        "out_chars": len(candidate),
                        "source_id": sid,
                        "recoverable": True,
                    })
                else:
                    pending_metrics.append({
                        "dna_name": "sqz_dense_elision",
                        "outcome": "skipped",
                        "raw_chars": before_len,
                        "out_chars": before_len,
                        "reason": "net_win_gate",
                    })
            else:
                pending_metrics.append({
                    "dna_name": "sqz_dense_elision",
                    "outcome": "skipped",
                    "raw_chars": before_len,
                    "out_chars": before_len,
                    "reason": "archive_failed",
                })

    cur_s = cur.strip()
    is_json_like = bool(cur_s and cur_s[0] in "{[" and cur_s[-1] in "}]")

    if is_json_like:
        b_len = len(cur)
        json_out, json_ok = compact_json_bookkeeping(cur)
        if json_ok:
            cur = json_out
            any_changed = True
            pending_metrics.append({
                "dna_name": "sqz_json_compact",
                "outcome": "applied",
                "raw_chars": b_len,
                "out_chars": len(json_out),
            })
        else:
            pending_metrics.append({
                "dna_name": "sqz_json_compact",
                "outcome": "skipped",
                "raw_chars": b_len,
                "out_chars": b_len,
                "reason": "no_match",
            })
        b_len = len(cur)
        csv_out, csv_ok, _ = densify_json_arrays(cur, allow_lossy=False, query_tokens=query_tokens)
        if csv_ok:
            cur = csv_out
            any_changed = True
            pending_metrics.append({
                "dna_name": "headroom_csv_array",
                "outcome": "applied",
                "raw_chars": b_len,
                "out_chars": len(csv_out),
            })
        else:
            pending_metrics.append({
                "dna_name": "headroom_csv_array",
                "outcome": "skipped",
                "raw_chars": b_len,
                "out_chars": b_len,
                "reason": "no_match",
            })
    else:
        b_len = len(cur)
        fold_out, fold_ok = fold_repeated_blocks(cur)
        if fold_ok:
            cur = fold_out
            any_changed = True
            pending_metrics.append({
                "dna_name": "headroom_log_fold",
                "outcome": "applied",
                "raw_chars": b_len,
                "out_chars": len(fold_out),
            })
        else:
            pending_metrics.append({
                "dna_name": "headroom_log_fold",
                "outcome": "skipped",
                "raw_chars": b_len,
                "out_chars": b_len,
                "reason": "no_match",
            })
        b_len = len(cur)
        tbl_out, tbl_ok = compact_aligned_table(cur)
        if tbl_ok:
            cur = tbl_out
            any_changed = True
            pending_metrics.append({
                "dna_name": "sqz_aligned_table",
                "outcome": "applied",
                "raw_chars": b_len,
                "out_chars": len(tbl_out),
            })
        else:
            pending_metrics.append({
                "dna_name": "sqz_aligned_table",
                "outcome": "skipped",
                "raw_chars": b_len,
                "out_chars": b_len,
                "reason": "no_match",
            })

    passed_gate = bool(any_changed and meets_net_win_gate(len(txt.encode("utf-8")), len(cur.encode("utf-8"))))
    for pm in pending_metrics:
        if not passed_gate and pm["outcome"] == "applied":
            _record_dna_metric_safe(
                context_store,
                pm["dna_name"],
                "skipped",
                raw_chars=pm["raw_chars"],
                out_chars=pm["raw_chars"],
                reason="net_win_gate",
            )
        else:
            _record_dna_metric_safe(
                context_store,
                pm["dna_name"],
                pm["outcome"],
                raw_chars=pm["raw_chars"],
                out_chars=pm["out_chars"],
                source_id=pm.get("source_id"),
                recoverable=bool(pm.get("recoverable")),
                reason=str(pm.get("reason") or ""),
            )
    if not passed_gate:
        return None
    if field_key is None:
        new_resp: Any = cur
    else:
        new_resp = {**resp, field_key: cur}
        if archived_source_id is not None:
            new_resp["source_id"] = archived_source_id
    return {"functionResponse": {**fr, "response": new_resp}}


class _TailReadDedupState:
    """Shared forward-stable read-dedup, reread-diff, and generic output dedup tracker."""

    def __init__(self) -> None:
        self.seen_full: dict[str, Any] = {}
        self.seen_rng: dict[tuple[str, str], Any] = {}
        self.seen_ranges: dict[str, list[tuple[int, int, Any]]] = {}
        self.seen_sha: dict[tuple[str, str], Any] = {}
        self.seen_multi_sha: dict[str, tuple[Any, frozenset[str]]] = {}
        self.seen_text: dict[str, tuple[Any, str]] = {}
        self.edited_prior_text: dict[str, tuple[Any, str]] = {}
        self.seen_generic_sha: dict[tuple[str, str], Any] = {}

    def invalidate(self, norm_path: str) -> None:
        if not norm_path:
            return
        prior_text = self.seen_text.pop(norm_path, None)
        if prior_text is not None:
            self.edited_prior_text[norm_path] = prior_text
        self.seen_full.pop(norm_path, None)
        self.seen_ranges.pop(norm_path, None)
        for k in [k for k in self.seen_rng if k[0] == norm_path]:
            self.seen_rng.pop(k, None)
        for k in [k for k in self.seen_sha if k[0] == norm_path]:
            self.seen_sha.pop(k, None)
        for k in [k for k, (_, pset) in self.seen_multi_sha.items() if norm_path in pset]:
            self.seen_multi_sha.pop(k, None)

    def invalidate_all(self) -> None:
        self.seen_full.clear()
        self.seen_ranges.clear()
        self.seen_rng.clear()
        self.seen_sha.clear()
        self.seen_multi_sha.clear()
        self.seen_text.clear()
        self.edited_prior_text.clear()

    def try_reread_diff(
        self,
        norm_path: str,
        rng: str,
        resp: Any,
        resp_rendered: str,
        cur_pos: Any,
    ) -> tuple[Any, str] | None:
        """Return (prior_pos, unified_diff) when re-reading a full file after a small localized edit."""
        if not norm_path or norm_path not in self.edited_prior_text:
            return None
        if not (rng == ":" or _is_confirmed_full_slice_response(resp_rendered)):
            return None
        if _is_non_verbatim_read_summary(resp, resp_rendered) or _is_partial_or_stub_read(resp, resp_rendered):
            return None
        cur_text = _extract_response_plain_text(resp)
        if len(cur_text) < 600 or len(cur_text) > 131_072:
            return None
        if detect_safe_mode(cur_text).matched:
            return None
        prior_pos, old_text = self.edited_prior_text[norm_path]
        if not (prior_pos < cur_pos) or not old_text:
            return None
        old_lines = old_text.splitlines()
        new_lines = cur_text.splitlines()
        if not old_lines or not new_lines:
            return None
        diff_lines = list(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile="prior",
                tofile="current",
                n=1,
                lineterm="",
            )
        )
        if not diff_lines:
            self.edited_prior_text.pop(norm_path, None)
            self.seen_text[norm_path] = (cur_pos, cur_text)
            return prior_pos, "(no content changes since prior read)"
        changed = sum(
            1
            for ln in diff_lines
            if (ln.startswith("+") or ln.startswith("-"))
            and not ln.startswith("+++")
            and not ln.startswith("---")
        )
        diff_text = "\n".join(diff_lines)
        max_changed = max(12, int(len(new_lines) * 0.25))
        if (
            changed <= max_changed
            and len(diff_text) < int(len(cur_text) * 0.55)
            and (len(cur_text) - len(diff_text)) >= 240
        ):
            self.edited_prior_text.pop(norm_path, None)
            self.seen_text[norm_path] = (cur_pos, cur_text)
            return prior_pos, diff_text
        return None

    def find_prior_generic(self, fr_name: str, sha16: str, cur_pos: Any) -> Any:
        if not fr_name or not sha16:
            return None
        cand = self.seen_generic_sha.get((fr_name, sha16))
        if cand is not None and cand < cur_pos:
            return cand
        return None

    def record_generic(self, fr_name: str, sha16: str, cur_pos: Any) -> None:
        if fr_name and sha16:
            self.seen_generic_sha.setdefault((fr_name, sha16), cur_pos)

    def _prior_for_item(self, inorm: str, irng: str, cur_pos: Any) -> Any:
        allow_full = "bundle=1" not in irng
        pr = _parse_plain_line_range(irng) if allow_full else None
        for cand in (
            self.seen_full.get(inorm) if allow_full else None,
            self.seen_rng.get((inorm, irng)),
            _find_covering_range(self.seen_ranges.get(inorm, []), pr[0], pr[1]) if pr is not None else None,
        ):
            if cand is not None and cand < cur_pos:
                return cand
        return None

    def find_prior(
        self,
        norm_path: str,
        rng: str,
        slice_items: list[tuple[str, str, str]],
        sha16: str,
        cur_pos: Any,
    ) -> tuple[Any, list[Any]]:
        if norm_path:
            prior = self._prior_for_item(norm_path, rng, cur_pos)
            if prior is None:
                cand = self.seen_sha.get((norm_path, sha16))
                if cand is not None and cand < cur_pos:
                    prior = cand
            return prior, []
        if slice_items:
            priors = [self._prior_for_item(inorm, irng, cur_pos) for inorm, _iraw, irng in slice_items]
            if priors and all(p is not None for p in priors):
                uniq = sorted(set(priors))
                return uniq[-1], uniq
            msha = self.seen_multi_sha.get(sha16)
            if msha is not None and msha[0] < cur_pos:
                return msha[0], []
            return None, []
        if sha16:
            cand = self.seen_sha.get(("", sha16))
            if cand is not None and cand < cur_pos:
                return cand, []
        return None, []

    def record(
        self,
        norm_path: str,
        rng: str,
        slice_items: list[tuple[str, str, str]],
        sha16: str,
        eff_fr_name: str,
        resp: Any,
        resp_rendered: str,
        cur_pos: Any,
    ) -> None:
        is_partial_stub = _is_partial_or_stub_read(resp, resp_rendered)
        is_non_verbatim = _is_non_verbatim_read_summary(resp, resp_rendered)
        verbatim_sections = _extract_verbatim_slice_sections(resp, resp_rendered)
        if norm_path:
            if not is_non_verbatim:
                if (rng == ":" or _is_confirmed_full_slice_response(resp_rendered)) and eff_fr_name != "get_code_snippet":
                    self.seen_full.setdefault(norm_path, cur_pos)
                    plain_txt = _extract_response_plain_text(resp)
                    if plain_txt and len(plain_txt) <= 131_072:
                        self.seen_text[norm_path] = (cur_pos, plain_txt)
                        self.edited_prior_text.pop(norm_path, None)
                self.seen_rng.setdefault((norm_path, rng), cur_pos)
                if verbatim_sections:
                    for snorm, ss, se, stot in verbatim_sections:
                        self.seen_ranges.setdefault(snorm, []).append((ss, se, cur_pos))
                        if ss == 1 and se >= stot and stot > 0 and eff_fr_name != "get_code_snippet":
                            self.seen_full.setdefault(snorm, cur_pos)
                else:
                    pr = _parse_plain_line_range(rng)
                    if pr is not None and "bundle=1" not in rng:
                        self.seen_ranges.setdefault(norm_path, []).append((pr[0], pr[1], cur_pos))
            elif not is_partial_stub and _is_mode_tagged_rng(rng):
                self.seen_rng.setdefault((norm_path, rng), cur_pos)
            self.seen_sha.setdefault((norm_path, sha16), cur_pos)
        else:
            for snorm, ss, se, stot in verbatim_sections:
                self.seen_ranges.setdefault(snorm, []).append((ss, se, cur_pos))
                if ss == 1 and se >= stot and stot > 0 and eff_fr_name != "get_code_snippet":
                    self.seen_full.setdefault(snorm, cur_pos)
            if slice_items and not is_partial_stub:
                for inorm, _iraw, irng in slice_items:
                    if not is_non_verbatim or _is_mode_tagged_rng(irng):
                        self.seen_rng.setdefault((inorm, irng), cur_pos)
            if slice_items:
                self.seen_multi_sha.setdefault(sha16, (cur_pos, frozenset(it[0] for it in slice_items)))
            else:
                self.seen_sha.setdefault(("", sha16), cur_pos)
_CLI_NOISY_PROGRESS_LINE_RE = re.compile(
    r"^\s*(?:Compiling|Downloading|Downloaded|Checking|Fetching|Resolving|Installing|Updating|Building|Linking|PASSED\b|\.{3,}|\[[0-9/ ]+\]\s+(?:Compiling|Building|CC|CXX|LD)\b)"
)
_EXEC_B64_ARG_RE = re.compile(r"--b64\s+([A-Za-z0-9+/=]+)")
_PRECISION_SHELL_CMD_RE = re.compile(
    r"^\s*(?:Get-ChildItem|gci|ls|dir|tree|git\s+(?:diff|show|status|ls-files|branch|tag|log\s+(?:-\S+\s+)*(?:-p|--patch|--stat)|whatchanged)|rg\s+--files)\b",
    re.IGNORECASE,
)


def _unwrap_exec_command_text(cmd_text: str) -> str:
    """Decode ``frostbyte exec --b64 <b64>`` or ``-- <cmd>`` wrappers to inspect the underlying command."""
    raw = str(cmd_text or "").strip()
    if not raw:
        return ""
    m = _EXEC_B64_ARG_RE.search(raw)
    if m:
        try:
            return base64.b64decode(m.group(1).encode("ascii"), validate=True).decode("utf-8", errors="replace").strip()
        except Exception:
            pass
    if " -- " in raw and "frostbyte" in raw.lower():
        return raw.split(" -- ", 1)[1].strip()
    return raw


def _raw_function_response_text(part: dict[str, Any] | None) -> str:
    if not isinstance(part, dict):
        return ""
    fr = part.get("functionResponse")
    if not isinstance(fr, dict):
        return ""
    resp = fr.get("response")
    if isinstance(resp, str):
        return resp
    if isinstance(resp, dict):
        chunks = [
            resp[k]
            for k in ("output", "stdout", "stderr", "result", "content")
            if isinstance(resp.get(k), str) and resp.get(k)
        ]
        if chunks:
            return "\n".join(chunks)
    return ""


def _is_cbm_snippet_text(text: str) -> bool:
    """Fast check for ``codebase-memory-mcp/get_code_snippet`` raw YAML/JSON payloads."""
    if not text or len(text) < 40:
        return False
    head = text[:1200]
    return (
        "file_path" in head
        and "start_line" in head
        and "end_line" in head
        and ("source_mode" in head or "qualified_name" in head)
        and "source" in head
    )


def _credit_cbm_snippet_from_function_response(
    fr_name: str,
    part: dict[str, Any],
    *,
    seen_hashes: OrderedDict[str, None] | None = None,
) -> bool:
    """MITM fallback: credit ``get_code_snippet`` (``source_mode: full``) responses to Gate #1 ReadTracker."""
    if not (fr_name == "call_mcp_tool" or fr_name.endswith("get_code_snippet")):
        return False
    raw_text = _raw_function_response_text(part)
    if not _is_cbm_snippet_text(raw_text):
        return False
    sig = hashlib.sha256(raw_text.encode("utf-8", errors="replace")).hexdigest()[:16]
    if seen_hashes is not None and sig in seen_hashes:
        return False
    try:
        from .cbm_bridge import parse_cbm_snippet_output
        from .edit_guards import default_read_tracker

        parsed = parse_cbm_snippet_output(raw_text)
        if seen_hashes is not None:
            # Cache both credited and rejected snippet hashes to avoid repeated disk checks on history replay.
            seen_hashes[sig] = None
            if len(seen_hashes) > 512:
                seen_hashes.popitem(last=False)
        if parsed is None:
            return False
        snp_path, snp_start, snp_end = parsed
        default_read_tracker.record_raw(snp_path, snp_start, snp_end)
        return True
    except Exception:
        return False


def _should_skip_presend_condense(
    fr_name: str,
    cmd_text: str,
    raw_rendered: str,
    part: dict[str, Any] | None = None,
) -> bool:
    """Skip destructive pre-send re-condensation for already-condensed outputs, stack traces/safe-mode, and bounded diffs/listings."""
    if "[frostbyte: condensed " in raw_rendered or "[frostbyte: PARTIAL VIEW" in raw_rendered:
        return True
    if len(raw_rendered) <= 24_576 and any(
        marker in raw_rendered
        for marker in (
            "[frostbyte task pack:",
            "[trace-ledger:",
            "## Auto-Sliced Error Context",
            "[fb_impact:",
        )
    ):
        return True
    # Preserve raw codebase-memory-mcp full snippets so Gate #1 ReadTracker stays aligned
    # and raw source code is never shredded by BM25.
    if len(raw_rendered) <= 32_768 and (fr_name == "call_mcp_tool" or fr_name.endswith("get_code_snippet")):
        probe_cbm = (_raw_function_response_text(part) or raw_rendered).lstrip()
        if _is_cbm_snippet_text(probe_cbm):
            return True
    # Preserve bounded FrostByte MCP / Code-Mode summaries (already capped & filtered locally;
    # re-condensing them with BM25 produced a ~96% reread rate in telemetry).
    if len(raw_rendered) <= 16_384:
        probe_txt = (_raw_function_response_text(part) or raw_rendered).lstrip()
        if re.match(r"^exit\s+\d+\s+·\s+[\d,]+\s+B\s+\(raw\s+[\d,]+\s+B,", probe_txt):
            return True
        if fr_name == "call_mcp_tool" or fr_name.startswith("fb_"):
            if probe_txt.startswith(
                (
                    "### ",
                    "## `",
                    "[fb_diagnose ",
                    "[SKELETON",
                    "[OUTLINE",
                    "[fb_map",
                    "[fb_refs",
                    "[fb_doc_drift",
                    "results_refs:",
                    "results:",
                    "project:",
                )
            ):
                return True
    if len(raw_rendered) <= 36_864:
        probe_txt = _raw_function_response_text(part) or raw_rendered
        if detect_safe_mode(probe_txt).matched:
            return True
    if fr_name in _CURATED_CHECK_TOOL_NAMES and len(raw_rendered) <= 20_480:
        inner_cmd = _unwrap_exec_command_text(cmd_text)
        if inner_cmd and _PRECISION_SHELL_CMD_RE.match(inner_cmd):
            return True
    return False


def _fold_cli_noise_text(text: str) -> str:
    """Deterministically strip ANSI escapes, resolve CR overwrites, and fold noisy build/test runs."""
    if not text or len(text) < 400:
        return text
    cleaned = _ANSI_ESCAPE_RE.sub("", text).replace("\r\n", "\n")
    out_lines: list[str] = []
    for raw_line in cleaned.split("\n"):
        if "\r" in raw_line:
            parts = [p for p in raw_line.split("\r") if p]
            raw_line = parts[-1] if parts else ""
        out_lines.append(raw_line.rstrip())

    # Collapse consecutive identical lines (>2) and long noisy build/download runs (>4).
    folded: list[str] = []
    i = 0
    n = len(out_lines)
    while i < n:
        line = out_lines[i]
        # Run of identical lines
        j = i + 1
        while j < n and out_lines[j] == line:
            j += 1
        if j - i >= 3:
            folded.append(line)
            folded.append(f"... [{j - i - 1} identical lines folded]")
            i = j
            continue
        # Run of noisy build/progress lines
        if _CLI_NOISY_PROGRESS_LINE_RE.match(line):
            k = i + 1
            while k < n and _CLI_NOISY_PROGRESS_LINE_RE.match(out_lines[k]):
                k += 1
            if k - i >= 5:
                folded.append(line)
                folded.append(f"... [{k - i - 2} build/progress lines folded]")
                folded.append(out_lines[k - 1])
                i = k
                continue
        folded.append(line)
        i += 1
    return "\n".join(folded)


def _fold_cli_noise_part(part: dict[str, Any]) -> dict[str, Any] | None:
    """Fold deterministic CLI noise inside a run_command/command_status functionResponse part."""
    fr = part.get("functionResponse")
    if not isinstance(fr, dict):
        return None
    resp = fr.get("response")
    changed = False
    if isinstance(resp, str) and len(resp) >= 800:
        folded = _fold_cli_noise_text(resp)
        if len(resp) - len(folded) >= 200:
            new_resp: Any = folded
            changed = True
        else:
            new_resp = resp
    elif isinstance(resp, dict):
        new_resp = dict(resp)
        for key in ("output", "stdout", "stderr", "result", "content"):
            val = new_resp.get(key)
            if isinstance(val, str) and len(val) >= 800:
                folded = _fold_cli_noise_text(val)
                if len(val) - len(folded) >= 200:
                    new_resp[key] = folded
                    changed = True
    else:
        return None
    if not changed:
        return None
    return {"functionResponse": {**fr, "response": new_resp}}


class PrefixRewriter:
    """Serves stable rewrites of history prefixes, extending the boundary lazily."""

    def __init__(
        self,
        store: FrozenPrefixStore,
        *,
        compact_store: FrozenPrefixStore | None = None,
        tail_keep: int = DEFAULT_TAIL_KEEP,
        min_messages: int = DEFAULT_MIN_MESSAGES,
        min_chars: int = DEFAULT_MIN_CHARS,
        extend_min: int = DEFAULT_EXTEND_MIN,
        extend_min_chars: int = DEFAULT_EXTEND_MIN_CHARS,
        extend_force_chars: int = DEFAULT_EXTEND_FORCE_CHARS,
        text_threshold: int = DEFAULT_TEXT_THRESHOLD,
        response_budget: int = DEFAULT_RESPONSE_BUDGET,
        call_arg_budget: int = DEFAULT_CALL_ARG_BUDGET,
        call_arg_tier: str = DEFAULT_CALL_ARG_TIER,
        tail_eager_min_chars: int = DEFAULT_TAIL_EAGER_MIN_CHARS,
        presend_condense_min_chars: int = 0,
        tail_read_dedup: bool = False,
        model_condense_min_chars: int = 0,
        model_condense_budget: int = DEFAULT_MODEL_CONDENSE_BUDGET,
        model_summary_store: ModelSummaryStore | None = None,
        model_condense_fn: Callable[[str, int, str], str] | None = None,
        min_rewrite_savings_chars: int = DEFAULT_MIN_REWRITE_SAVINGS_CHARS,
        rewrite_bust_ratio: float = DEFAULT_REWRITE_BUST_RATIO,
        drop_old_thoughts: bool = False,
        condense_fn: Condenser | None = None,
        context_store: Any = None,
        archive_tool_args_enabled: bool = False,
        archive_tool_args_min_chars: int = 1500,
        archive_tool_args_keep_tail_msgs: int = 32,
        tail_store_path: Path | None = None,
        tail_store_max_entries: int = 4096,
    ) -> None:
        self.store = store
        self.compact_store = compact_store
        self.tail_keep = tail_keep
        self.min_messages = min_messages
        self.min_chars = min_chars
        self.extend_min = extend_min
        self.extend_min_chars = extend_min_chars
        self.extend_force_chars = extend_force_chars
        self.text_threshold = text_threshold
        self.response_budget = response_budget
        self.call_arg_budget = call_arg_budget
        self.call_arg_tier = call_arg_tier
        self.tail_eager_min_chars = max(0, int(tail_eager_min_chars))
        self.presend_condense_min_chars = max(0, int(presend_condense_min_chars))
        self.tail_read_dedup = bool(tail_read_dedup)
        self.model_condense_min_chars = max(0, int(model_condense_min_chars))
        self.model_condense_budget = max(300, int(model_condense_budget))
        self.model_summary_store = model_summary_store
        self.model_condense_fn = model_condense_fn
        self.min_rewrite_savings_chars = max(0, int(min_rewrite_savings_chars))
        self.rewrite_bust_ratio = max(0.0, float(rewrite_bust_ratio))
        self.drop_old_thoughts = bool(drop_old_thoughts)
        self.condense_fn = condense_fn
        self.context_store = context_store
        self.archive_tool_args_enabled = bool(archive_tool_args_enabled)
        self.archive_tool_args_min_chars = max(400, int(archive_tool_args_min_chars))
        self.archive_tool_args_keep_tail_msgs = max(8, int(archive_tool_args_keep_tail_msgs))
        self._last_vault_archived = 0
        self._last_vault_saved = 0
        self._tail_response_cache: OrderedDict[bytes, tuple[dict[str, Any], int, int]] = OrderedDict()
        self._credited_cbm_snippet_hashes: OrderedDict[str, None] = OrderedDict()
        self._model_summary_cache: OrderedDict[str, str] = OrderedDict()
        self._tail_frozen: OrderedDict[tuple[str, int, str], dict[str, Any]] = OrderedDict()
        self._tail_frozen_unchanged: OrderedDict[tuple[str, int, str], None] = OrderedDict()
        self._tail_persist_order: OrderedDict[tuple[str, int, str], bool] = OrderedDict()
        self._parts_tail_frozen: OrderedDict[tuple[str, int, str], dict[str, Any]] = OrderedDict()
        self._parts_tail_frozen_unchanged: OrderedDict[tuple[str, int, str], None] = OrderedDict()
        self._parts_persist_order: OrderedDict[tuple[str, int, str], bool] = OrderedDict()
        self._tail_session_epoch_ts: OrderedDict[str, float] = OrderedDict()
        self.tail_store_path = Path(tail_store_path) if tail_store_path is not None else None
        self.tail_store_max_entries = max(32, int(tail_store_max_entries))
        self._load_tail_frozen()

    def _load_tail_frozen(self) -> None:
        if self.tail_store_path is None or not self.tail_store_path.is_file():
            return
        try:
            raw = json.loads(self.tail_store_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict):
            return
        tail_raw = raw.get("tail")
        if isinstance(tail_raw, dict):
            for k_str, val in tail_raw.items():
                if not isinstance(k_str, str) or not isinstance(val, dict):
                    continue
                try:
                    parsed_k = json.loads(k_str)
                    if not isinstance(parsed_k, list) or len(parsed_k) != 3:
                        continue
                    fkey = (str(parsed_k[0]), int(parsed_k[1]), str(parsed_k[2]))
                except (ValueError, TypeError, json.JSONDecodeError):
                    continue
                if val.get("u"):
                    self._tail_frozen_unchanged[fkey] = None
                    self._tail_persist_order[fkey] = True
                elif isinstance(val.get("v"), dict):
                    self._tail_frozen[fkey] = val["v"]
                    self._tail_persist_order[fkey] = False
        parts_raw = raw.get("parts")
        if isinstance(parts_raw, dict):
            for k_str, val in parts_raw.items():
                if not isinstance(k_str, str) or not isinstance(val, dict):
                    continue
                try:
                    parsed_k = json.loads(k_str)
                    if not isinstance(parsed_k, list) or len(parsed_k) != 3:
                        continue
                    pfkey = (str(parsed_k[0]), int(parsed_k[1]), str(parsed_k[2]))
                except (ValueError, TypeError, json.JSONDecodeError):
                    continue
                if val.get("u"):
                    self._parts_tail_frozen_unchanged[pfkey] = None
                    self._parts_persist_order[pfkey] = True
                elif isinstance(val.get("v"), dict):
                    self._parts_tail_frozen[pfkey] = val["v"]
                    self._parts_persist_order[pfkey] = False

    def _save_tail_frozen(self) -> None:
        if self.tail_store_path is None:
            return
        try:
            while len(self._tail_persist_order) > self.tail_store_max_entries:
                old_k, _ = self._tail_persist_order.popitem(last=False)
                self._tail_frozen_unchanged.pop(old_k, None)
            while len(self._parts_persist_order) > self.tail_store_max_entries:
                old_pk, _ = self._parts_persist_order.popitem(last=False)
                self._parts_tail_frozen_unchanged.pop(old_pk, None)
            tail_out: dict[str, Any] = {}
            for fkey, is_unch in self._tail_persist_order.items():
                k_str = json.dumps([fkey[0], fkey[1], fkey[2]], ensure_ascii=False, separators=(",", ":"))
                if is_unch:
                    tail_out[k_str] = {"u": 1}
                else:
                    val = self._tail_frozen.get(fkey)
                    if isinstance(val, dict):
                        tail_out[k_str] = {"v": val}
            parts_out: dict[str, Any] = {}
            for pfkey, is_unch in self._parts_persist_order.items():
                k_str = json.dumps([pfkey[0], pfkey[1], pfkey[2]], ensure_ascii=False, separators=(",", ":"))
                if is_unch:
                    parts_out[k_str] = {"u": 1}
                else:
                    val = self._parts_tail_frozen.get(pfkey)
                    if isinstance(val, dict):
                        parts_out[k_str] = {"v": val}
            self.tail_store_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.tail_store_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"tail": tail_out, "parts": parts_out}, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            tmp.replace(self.tail_store_path)
        except OSError:
            pass

    def _rewrite(
        self,
        messages: list[Any],
        *,
        msg_offset: int = 0,
        drop_old_thoughts: bool | None = None,
        total_messages: int = 0,
    ) -> tuple[list[Any], int, int]:
        eff_drop = self.drop_old_thoughts if drop_old_thoughts is None else bool(drop_old_thoughts)
        self._last_vault_archived = 0
        self._last_vault_saved = 0
        work_messages = messages
        if self.archive_tool_args_enabled and work_messages:
            work_messages, v_cnt, v_saved = archive_frozen_tool_args(
                work_messages,
                context_store=self.context_store,
                min_chars=self.archive_tool_args_min_chars,
                keep_tail_msgs=self.archive_tool_args_keep_tail_msgs,
                total_messages=total_messages,
                msg_offset=msg_offset,
            )
            self._last_vault_archived = v_cnt
            self._last_vault_saved = v_saved
        raw_orig = sum(len(_dumps(m)) for m in messages)
        rewritten, _seg_raw, out_chars = summarize_segment(
            work_messages,
            text_threshold=self.text_threshold,
            response_budget=self.response_budget,
            call_arg_budget=self.call_arg_budget,
            call_arg_tier=self.call_arg_tier,
            condense_fn=self.condense_fn,
            msg_offset=msg_offset,
            drop_old_thoughts=eff_drop,
        )
        return rewritten, raw_orig, out_chars

    @staticmethod
    def _is_poisoned_compact_entry(entry: dict[str, Any] | None, contents: list[Any]) -> bool:
        """Detect stale frozen_prefixes entries that previously shredded a protected post-compact summary."""
        if not isinstance(entry, dict) or not contents or not isinstance(contents[0], dict):
            return False
        orig_parts = contents[0].get("parts")
        cached_msgs = entry.get("messages")
        if not isinstance(orig_parts, list) or not isinstance(cached_msgs, list) or not cached_msgs:
            return False
        cached_parts = cached_msgs[0].get("parts") if isinstance(cached_msgs[0], dict) else None
        if not isinstance(cached_parts, list):
            return False
        orig_texts = [p["text"] for p in orig_parts if isinstance(p, dict) and isinstance(p.get("text"), str)]
        protected = [t for t in orig_texts if _is_protected_summary_text(t)]
        if not protected:
            return False
        cached_texts = [p["text"] for p in cached_parts if isinstance(p, dict) and isinstance(p.get("text"), str)]
        return any(ot not in cached_texts for ot in protected)

    def _find_best(self, hashes: list[str], limit: int, *, contents: list[Any] | None = None) -> dict | None:
        for entry in self.store.entries():
            k = entry["len"]
            if 0 < k <= limit and entry.get("hash") == hashes[k - 1]:
                if contents is not None and self._is_poisoned_compact_entry(entry, contents):
                    continue
                h = entry.get("hash")
                if isinstance(h, str):
                    self.store.touch(h)
                return entry
        return None

    def _summarize_parts_list(
        self,
        parts: list[Any],
        *,
        protected_part: Any = None,
        drop_old_thoughts: bool = False,
    ) -> tuple[list[Any], int, int]:
        condense_fn = self.condense_fn or _default_condense
        raw_chars = sum(len(_dumps(p)) for p in parts)
        resp_targets, text_block_targets = _plan_dedup_targets(
            [{"parts": parts}], msg_offset=0, label_unit="part"
        )
        out_parts: list[Any] = []
        dropped_thought = False
        for p_idx, p in enumerate(parts):
            if not isinstance(p, dict) or p is protected_part:
                out_parts.append(p)
                continue
            if drop_old_thoughts:
                if _is_droppable_unsigned_thought(p):
                    dropped_thought = True
                    continue
                if (
                    "functionCall" not in p
                    and "functionResponse" not in p
                    and ("thoughtSignature" in p or "thought_signature" in p)
                ):
                    if p.get("thought"):
                        dropped_thought = True
                        continue
                    p = {k: v for k, v in p.items() if k not in {"thoughtSignature", "thought_signature"}}
            dedup_hit = resp_targets.get((0, p_idx))
            if dedup_hit is not None and isinstance(p.get("functionResponse"), dict):
                label, ref_label, orig_bytes = dedup_hit
                fr = dict(p["functionResponse"])
                fr["response"] = {
                    "frostbyte_mitm_dedup": True,
                    "original_bytes": orig_bytes,
                    "output": f"[deduped/superseded: {label} — latest at {ref_label}]",
                }
                candidate = {**p, "functionResponse": fr}
                if len(_dumps(candidate)) < len(_dumps(p)):
                    out_parts.append(candidate)
                    continue
            cur_part = p
            if (
                text_block_targets
                and not cur_part.get("thought")
                and not _has_thought_signature(cur_part)
                and isinstance(cur_part.get("text"), str)
                and not _is_protected_summary_text(cur_part["text"])
            ):
                deduped_text = _apply_text_block_dedups(cur_part["text"], 0, p_idx, text_block_targets)
                if deduped_text != cur_part["text"]:
                    cur_part = {**cur_part, "text": deduped_text}
            out_parts.append(
                _summarize_part(
                    cur_part,
                    text_threshold=self.text_threshold,
                    response_budget=self.response_budget,
                    call_arg_budget=self.call_arg_budget,
                    call_arg_tier=self.call_arg_tier,
                    condense_fn=condense_fn,
                )
            )
        if dropped_thought and not out_parts and parts:
            omitted = [{"text": "[thought omitted]"}]
            out_parts = omitted if len(_dumps(omitted)) < len(_dumps(parts)) else list(parts)
        out_chars = sum(len(_dumps(p)) for p in out_parts)
        return out_parts, raw_chars, out_chars

    def _summarize_tail_oversized(
        self, parts: list[Any], *, protected_part: Any = None
    ) -> list[Any]:
        condense_fn = self.condense_fn or _default_condense
        threshold = max(self.min_chars // 2, self.response_budget * 2)
        out: list[Any] = []
        for p in parts:
            if p is not protected_part and isinstance(p, dict) and len(_dumps(p)) > threshold:
                out.append(
                    _summarize_part(
                        p,
                        text_threshold=self.text_threshold,
                        response_budget=self.response_budget,
                        call_arg_budget=self.call_arg_budget,
                        call_arg_tier=self.call_arg_tier,
                        condense_fn=condense_fn,
                    )
                )
            else:
                out.append(p)
        return out

    def _apply_parts_frozen(
        self,
        msg: Any,
        *,
        tail_parts: int = DEFAULT_TAIL_PARTS,
        protect_latest_response: bool = False,
        drop_old_thoughts: bool | None = None,
    ) -> tuple[Any, dict[str, Any]]:
        """Freeze rewritten parts[:cutoff] in FrozenPrefixStore for n < 3 payloads."""
        eff_drop = self.drop_old_thoughts if drop_old_thoughts is None else bool(drop_old_thoughts)
        if not isinstance(msg, dict) or not isinstance(msg.get("parts"), list) or not msg["parts"]:
            return msg, {"boundary": 0, "fresh": False, "extended": False, "raw_chars": 0, "out_chars": 0, "prefix_saved_chars": 0}
        parts = msg["parts"]
        protected_part = next(
            (p for p in reversed(parts) if isinstance(p, dict) and "functionResponse" in p),
            None,
        ) if protect_latest_response else None
        if len(parts) <= tail_parts:
            # One-shot 1-2 part payload: condense without polluting FrozenPrefixStore.
            new_parts, raw_c, out_c = self._summarize_parts_list(
                parts, protected_part=protected_part, drop_old_thoughts=eff_drop
            )
            changed = out_c < raw_c
            return {**msg, "parts": new_parts if changed else parts}, {
                "boundary": len(parts) if changed else 0,
                "parts_tail_start": len(parts) if changed else 0,
                "fresh": changed,
                "extended": False,
                "raw_chars": raw_c if changed else 0,
                "out_chars": out_c if changed else 0,
                "prefix_saved_chars": 0,
            }
        cutoff = max(0, len(parts) - tail_parts)
        if cutoff == 0:
            new_tail = self._summarize_tail_oversized(parts, protected_part=protected_part)
            raw_c = sum(len(_dumps(p)) for p in parts)
            out_c = sum(len(_dumps(p)) for p in new_tail)
            return {**msg, "parts": new_tail}, {
                "boundary": 0,
                "parts_tail_start": 0,
                "fresh": out_c < raw_c,
                "extended": False,
                "raw_chars": raw_c if out_c < raw_c else 0,
                "out_chars": out_c if out_c < raw_c else 0,
                "prefix_saved_chars": 0,
            }

        p_hashes = prefix_hashes(parts, seed=b"parts\x00")
        best = self._find_best(p_hashes, len(parts))
        if best is None:
            head_parts, raw_c, out_c = self._summarize_parts_list(
                parts[:cutoff], protected_part=protected_part, drop_old_thoughts=eff_drop
            )
            self.store.put(p_hashes[cutoff - 1], cutoff, head_parts, raw_chars=raw_c, out_chars=out_c)
            tail_out = self._summarize_tail_oversized(parts[cutoff:], protected_part=protected_part)
            return {**msg, "parts": head_parts + tail_out}, {
                "boundary": cutoff,
                "parts_tail_start": len(head_parts),
                "fresh": True,
                "extended": False,
                "raw_chars": raw_c,
                "out_chars": out_c,
                "prefix_saved_chars": 0,
            }

        k = best["len"]
        if k >= cutoff or (cutoff - k < self.extend_min):
            p_raw = int(best.get("raw_chars", 0))
            p_out = int(best.get("out_chars", 0))
            saved = max(0, p_raw - p_out)
            return {**msg, "parts": best["messages"] + parts[k:]}, {
                "boundary": k,
                "parts_tail_start": len(best["messages"]),
                "fresh": False,
                "extended": False,
                "raw_chars": 0,
                "out_chars": 0,
                "prefix_saved_chars": saved,
                "prefix_raw_chars": p_raw,
                "prefix_out_chars": p_out,
            }

        seg, raw_c, out_c = self._summarize_parts_list(
            parts[k:cutoff], protected_part=protected_part, drop_old_thoughts=eff_drop
        )
        combined = best["messages"] + seg
        total_raw = int(best.get("raw_chars", 0)) + raw_c
        total_out = int(best.get("out_chars", 0)) + out_c
        self.store.put(p_hashes[cutoff - 1], cutoff, combined, raw_chars=total_raw, out_chars=total_out)
        tail_out = self._summarize_tail_oversized(parts[cutoff:], protected_part=protected_part)
        return {**msg, "parts": combined + tail_out}, {
            "boundary": cutoff,
            "parts_tail_start": len(combined),
            "fresh": False,
            "extended": True,
            "raw_chars": raw_c,
            "out_chars": out_c,
            "prefix_saved_chars": 0,
        }

    def _apply_tail_eager_responses(
        self, rewritten: list[Any], start: int
    ) -> tuple[list[Any], bool, int, int]:
        """Condense large command responses in ``rewritten[start:-1]`` while protecting ``rewritten[-1]``."""
        if self.tail_eager_min_chars <= 0:
            return rewritten, False, 0, 0
        out_contents: list[Any] | None = None
        raw_chars = out_chars = 0
        condense_fn = self.condense_fn or _default_condense
        # The newest tool result must reach the model once before any condensation.
        for idx in range(start, len(rewritten) - 1):
            msg = rewritten[idx]
            if not isinstance(msg, dict) or not isinstance(msg.get("parts"), list):
                continue
            new_parts: list[Any] | None = None
            for part_idx, part in enumerate(msg["parts"]):
                if not isinstance(part, dict) or set(part) != {"functionResponse"}:
                    continue
                fr = part["functionResponse"]
                if not isinstance(fr, dict) or fr.get("name") not in _EAGER_RESPONSE_TOOL_NAMES:
                    continue
                raw_rendered = _dumps(part)
                if len(raw_rendered) < self.tail_eager_min_chars:
                    continue
                cache_key = hashlib.sha256(raw_rendered.encode("utf-8")).digest()
                cached = self._tail_response_cache.get(cache_key)
                if cached is None:
                    new_part = _summarize_part(
                        part,
                        text_threshold=self.text_threshold,
                        response_budget=self.response_budget,
                        condense_fn=condense_fn,
                        call_arg_budget=self.call_arg_budget,
                        call_arg_tier=self.call_arg_tier,
                    )
                    if new_part == part:
                        continue
                    out_len = len(_dumps(new_part))
                    if (raw_rendered_len := len(raw_rendered)) - out_len < max(
                        self.tail_eager_min_chars // 2, raw_rendered_len // 2
                    ):
                        continue
                    cached = (new_part, raw_rendered_len, out_len)
                    self._tail_response_cache[cache_key] = cached
                    if len(self._tail_response_cache) > 128:
                        self._tail_response_cache.popitem(last=False)
                else:
                    self._tail_response_cache.move_to_end(cache_key)
                new_part, raw_len, out_len = cached
                if new_parts is None:
                    new_parts = list(msg["parts"])
                new_parts[part_idx] = new_part
                raw_chars += raw_len
                out_chars += out_len
            if new_parts is not None:
                if out_contents is None:
                    out_contents = list(rewritten)
                out_contents[idx] = {**msg, "parts": new_parts}

        if out_contents is None:
            return rewritten, False, 0, 0
        return out_contents, True, raw_chars, out_chars

    def _apply_tail_presend_and_dedup(
        self,
        rewritten: list[Any],
        start: int,
        *,
        freeze_until: int | None = None,
    ) -> tuple[list[Any], bool, int, int]:
        """Forward-stable tail read-dedup & pre-send condensation for noisy non-read tools.

        Never mutates an earlier message; later duplicates point backward so the prefix cache
        remains 100% invariant across subsequent turns.
        """
        if (
            self.presend_condense_min_chars <= 0
            and not self.tail_read_dedup
            and self.model_condense_min_chars <= 0
        ):
            return rewritten, False, 0, 0
        out_contents: list[Any] | None = None
        raw_chars = out_chars = 0
        condense_fn = self.condense_fn or _default_condense

        pending_by_id: dict[str, tuple[str, str, str, str, list[tuple[str, str, str]]]] = {}
        pending_by_name: dict[str, list[Any]] = {}
        pending_curated_by_id: dict[str, tuple[bool, str]] = {}
        pending_curated_by_name: dict[str, list[tuple[bool, str]]] = {}
        dedup_state = _TailReadDedupState()

        for idx in range(start, len(rewritten)):
            can_mutate = freeze_until is None or idx >= freeze_until
            msg = rewritten[idx]
            if not isinstance(msg, dict) or not isinstance(msg.get("parts"), list):
                continue
            new_parts: list[Any] | None = None
            for part_idx, part in enumerate(msg["parts"]):
                if not isinstance(part, dict):
                    continue
                fc = part.get("functionCall")
                if isinstance(fc, dict):
                    fc_name = str(fc.get("name", ""))
                    args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                    if fc_name in _CURATED_CHECK_TOOL_NAMES:
                        is_curated = _is_curated_frostbyte_call(fc_name, args)
                        cmd_str = str(args.get("CommandLine") or args.get("command") or args.get("cmd") or "")
                        fc_id = fc.get("id")
                        if isinstance(fc_id, str) and fc_id:
                            pending_curated_by_id[fc_id] = (is_curated, cmd_str)
                        else:
                            pending_curated_by_name.setdefault(fc_name, []).append((is_curated, cmd_str))
                    if self.tail_read_dedup:
                        eff_name, eff_args = _resolve_mcp_tool(fc_name, args)
                        is_dry_run = _is_dry_run_edit(eff_args)
                        if eff_name in _WRITE_TOOL_NAMES and not is_dry_run:
                            if _is_batch_replace_write(eff_args):
                                dedup_state.invalidate_all()
                            for wp in _extract_write_paths_from_args(eff_args):
                                dedup_state.invalidate(_norm_dedup_path(wp))
                            if fc_name == "call_mcp_tool" and not (isinstance(fc.get("id"), str) and fc.get("id")):
                                pending_by_name.setdefault(fc_name, []).append(None)
                        elif eff_name in _READ_TOOL_NAMES:
                            raw_path = _extract_path_from_args(eff_args)
                            norm_path = _norm_dedup_path(raw_path)
                            rng = _extract_read_range_from_args(eff_args)
                            slice_items = _extract_slice_request_items(eff_args) if eff_name == "fb_read_slices" else []
                            fc_id = fc.get("id")
                            if isinstance(fc_id, str) and fc_id:
                                pending_by_id[fc_id] = (eff_name, norm_path, raw_path, rng, slice_items)
                            else:
                                pending_by_name.setdefault(fc_name, []).append((norm_path, raw_path, rng, slice_items))
                        elif fc_name == "call_mcp_tool" and not (isinstance(fc.get("id"), str) and fc.get("id")):
                            pending_by_name.setdefault(fc_name, []).append(None)
                    continue

                if (
                    can_mutate
                    and self.model_condense_min_chars > 0
                    and msg.get("role") == "model"
                    and not part.get("thought")
                    and "functionCall" not in part
                    and "functionResponse" not in part
                    and part.get("inlineData") is None
                    and part.get("fileData") is None
                    and isinstance(part.get("text"), str)
                ):
                    raw_text = part["text"]
                    if len(raw_text) >= self.model_condense_min_chars and MODEL_CONDENSE_MARKER not in raw_text[:80]:
                        ckey = model_reply_cache_key(raw_text, self.model_condense_budget)
                        wrapped = (
                            self.model_summary_store.get(ckey)
                            if self.model_summary_store is not None
                            else None
                        )
                        if wrapped is None:
                            wrapped = self._model_summary_cache.get(ckey)
                            if wrapped is not None:
                                self._model_summary_cache.move_to_end(ckey)
                        if wrapped is None and idx >= len(rewritten) - 2:
                            prev_user = _extract_prev_user_context(rewritten, idx)
                            body_text = ""
                            if self.model_condense_fn is not None:
                                try:
                                    body_text = (
                                        self.model_condense_fn(raw_text, self.model_condense_budget, prev_user) or ""
                                    ).strip()
                                except Exception:
                                    body_text = ""
                            if (
                                not body_text
                                or len(body_text) >= int(len(raw_text) * 0.75)
                                or len(raw_text) - len(body_text) < 400
                            ):
                                body_text = condense_model_reply_deterministic(
                                    raw_text, budget=self.model_condense_budget
                                )
                            candidate_wrapped = wrap_condensed_model_reply(raw_text, body_text)
                            min_savings = max(300, self.model_condense_min_chars // 4)
                            if (
                                len(candidate_wrapped) < int(len(raw_text) * 0.80)
                                and len(raw_text) - len(candidate_wrapped) >= min_savings
                            ):
                                wrapped = candidate_wrapped
                                if self.model_summary_store is not None:
                                    self.model_summary_store.put(ckey, wrapped)
                                self._model_summary_cache[ckey] = wrapped
                                cache_cap = (
                                    max(2048, self.model_summary_store.max_entries)
                                    if self.model_summary_store is not None
                                    else 2048
                                )
                                if len(self._model_summary_cache) > cache_cap:
                                    self._model_summary_cache.popitem(last=False)
                        if wrapped is not None and len(wrapped) < len(raw_text):
                            raw_part_len = len(_dumps(part))
                            new_part = {
                                k: v
                                for k, v in part.items()
                                if k not in {"thoughtSignature", "thought_signature"}
                            }
                            new_part["text"] = wrapped
                            out_part_len = len(_dumps(new_part))
                            if new_parts is None:
                                new_parts = list(msg["parts"])
                            new_parts[part_idx] = new_part
                            raw_chars += raw_part_len
                            out_chars += out_part_len
                            continue

                if set(part) != {"functionResponse"}:
                    continue
                fr = part["functionResponse"]
                if not isinstance(fr, dict):
                    continue
                fr_name = str(fr.get("name", ""))
                _credit_cbm_snippet_from_function_response(
                    fr_name,
                    part,
                    seen_hashes=self._credited_cbm_snippet_hashes,
                )

                fr_id = fr.get("id")
                is_mcp_read = fr_name == "call_mcp_tool" and (
                    (isinstance(fr_id, str) and fr_id in pending_by_id)
                    or bool(pending_by_name.get("call_mcp_tool"))
                )
                if self.tail_read_dedup and (fr_name in _READ_TOOL_NAMES or is_mcp_read):
                    norm_path = ""
                    raw_path = ""
                    rng = ":"
                    eff_fr_name = fr_name
                    slice_items: list[tuple[str, str, str]] = []
                    if isinstance(fr_id, str) and fr_id and fr_id in pending_by_id:
                        eff_fr_name, norm_path, raw_path, rng, slice_items = pending_by_id.pop(fr_id)
                    elif pending_by_name.get(fr_name):
                        item = pending_by_name[fr_name].pop(0)
                        if item is None:
                            is_mcp_read = False
                        else:
                            norm_path, raw_path, rng, slice_items = item
                    if fr_name in _READ_TOOL_NAMES or is_mcp_read:
                        resp = fr.get("response")
                        if _is_error_read_response(resp):
                            continue
                        fb_path, fb_rng = _extract_read_meta_from_response(resp)
                        if not raw_path and fb_path:
                            raw_path = fb_path
                            norm_path = _norm_dedup_path(raw_path)
                        if rng == ":" and fb_rng:
                            rng = fb_rng
                        raw_rendered = _dumps(part)
                        resp_rendered = resp if isinstance(resp, str) else _dumps(resp)
                        if len(resp_rendered) >= 400 and "[deduped" not in resp_rendered[:80]:
                            sha16 = hashlib.sha256(resp_rendered.encode("utf-8")).hexdigest()[:16]
                            prior_idx, multi_refs = dedup_state.find_prior(norm_path, rng, slice_items, sha16, idx)
                            if prior_idx is not None and prior_idx < idx and can_mutate:
                                if norm_path or not slice_items:
                                    label = raw_path or eff_fr_name
                                    if rng and rng != ":":
                                        label = f"{label}:{rng}"
                                    ref_txt = f"msg #{prior_idx + 1}"
                                else:
                                    label = ", ".join(f"{iraw}:{irng}" for _inorm, iraw, irng in slice_items[:3])
                                    if len(slice_items) > 3:
                                        label += f" (+{len(slice_items) - 3})"
                                    ref_txt = (
                                        "msgs " + ", ".join(f"#{r + 1}" for r in multi_refs[:4])
                                        if len(multi_refs) > 1
                                        else f"msg #{prior_idx + 1}"
                                    )
                                stub = f"[deduped: {label} identical to verbatim read at {ref_txt}]"
                                new_part = {"functionResponse": {**fr, "response": {"output": stub}}}
                                out_len = len(_dumps(new_part))
                                if len(raw_rendered) - out_len >= 200:
                                    if new_parts is None:
                                        new_parts = list(msg["parts"])
                                    new_parts[part_idx] = new_part
                                    raw_chars += len(raw_rendered)
                                    out_chars += out_len
                                    continue
                            elif prior_idx is None and can_mutate and norm_path:
                                diff_hit = dedup_state.try_reread_diff(norm_path, rng, resp, resp_rendered, idx)
                                if diff_hit is not None:
                                    d_prior, diff_body = diff_hit
                                    label = raw_path or eff_fr_name
                                    stub = (
                                        f"[reread-diff: {label} vs verbatim read at msg #{d_prior + 1} (small edit, ±1 context)]\n"
                                        f"{diff_body}"
                                    )
                                    new_part = {"functionResponse": {**fr, "response": {"output": stub}}}
                                    out_len = len(_dumps(new_part))
                                    if len(raw_rendered) - out_len >= 200:
                                        if new_parts is None:
                                            new_parts = list(msg["parts"])
                                        new_parts[part_idx] = new_part
                                        raw_chars += len(raw_rendered)
                                        out_chars += out_len
                                        _record_dna_metric_safe(
                                            self.context_store,
                                            "reread_diff",
                                            "applied",
                                            raw_chars=len(raw_rendered),
                                            out_chars=out_len,
                                        )
                                        continue
                                    _record_dna_metric_safe(
                                        self.context_store,
                                        "reread_diff",
                                        "skipped",
                                        raw_chars=len(raw_rendered),
                                        out_chars=len(raw_rendered),
                                        reason="min_savings_gate",
                                    )
                            dedup_state.record(norm_path, rng, slice_items, sha16, eff_fr_name, resp, resp_rendered, idx)
                        continue

                if can_mutate and (fr_name in _CURATED_CHECK_TOOL_NAMES or fr_name in {"run_command", "command_status", "read_terminal"}):
                    folded_part = _fold_cli_noise_part(part)
                    if folded_part is not None:
                        raw_len = len(_dumps(part))
                        out_len = len(_dumps(folded_part))
                        if raw_len - out_len >= 200:
                            if new_parts is None:
                                new_parts = list(msg["parts"])
                            new_parts[part_idx] = folded_part
                            part = folded_part
                            fr = part["functionResponse"]
                            raw_chars += raw_len
                            out_chars += out_len
                if can_mutate:
                    _prev_u = _extract_prev_user_context(rewritten, idx)
                    _q_toks = build_relevance_query(_prev_u, fr_name) if _prev_u else None
                    sqz_part = _sqz_compact_response_part(
                        part,
                        query_tokens=_q_toks,
                        context_store=self.context_store,
                        tool_name=fr_name,
                    )
                    if sqz_part is not None:
                        raw_len = len(_dumps(part))
                        out_len = len(_dumps(sqz_part))
                        if meets_net_win_gate(raw_len, out_len):
                            if new_parts is None:
                                new_parts = list(msg["parts"])
                            new_parts[part_idx] = sqz_part
                            part = sqz_part
                            fr = part["functionResponse"]
                            raw_chars += raw_len
                            out_chars += out_len

                if self.tail_read_dedup and fr_name not in _WRITE_TOOL_NAMES:
                    _g_resp = fr.get("response")
                    if not _is_error_read_response(_g_resp):
                        _g_rendered = _g_resp if isinstance(_g_resp, str) else _dumps(_g_resp)
                        _g_head = _g_rendered[:160]
                        if (
                            len(_g_rendered) >= 320
                            and "[deduped:" not in _g_head
                            and "[reread-diff:" not in _g_head
                            and "[frostbyte:" not in _g_head
                            and "<SYSTEM_MESSAGE>" not in _g_rendered
                            and not detect_safe_mode(_g_rendered).matched
                        ):
                            _g_sha16 = hashlib.sha256(_g_rendered.encode("utf-8")).hexdigest()[:16]
                            _g_prior = dedup_state.find_prior_generic(fr_name, _g_sha16, idx)
                            if _g_prior is not None and _g_prior < idx and can_mutate:
                                _g_raw_len = len(_dumps(part))
                                _g_stub = f"[deduped: {fr_name} output identical to msg #{_g_prior + 1} (sha:{_g_sha16[:8]})]"
                                _g_new_part = {"functionResponse": {**fr, "response": {"output": _g_stub}}}
                                _g_out_len = len(_dumps(_g_new_part))
                                if _g_raw_len - _g_out_len >= 160 and meets_net_win_gate(_g_raw_len, _g_out_len):
                                    if new_parts is None:
                                        new_parts = list(msg["parts"])
                                    new_parts[part_idx] = _g_new_part
                                    raw_chars += _g_raw_len
                                    out_chars += _g_out_len
                                    _record_dna_metric_safe(
                                        self.context_store,
                                        "generic_dedup",
                                        "applied",
                                        raw_chars=_g_raw_len,
                                        out_chars=_g_out_len,
                                    )
                                    continue
                                _record_dna_metric_safe(
                                    self.context_store,
                                    "generic_dedup",
                                    "skipped",
                                    raw_chars=_g_raw_len,
                                    out_chars=_g_raw_len,
                                    reason="net_win_gate",
                                )
                            dedup_state.record_generic(fr_name, _g_sha16, idx)
                is_curated_cmd = False
                cmd_text = ""
                if fr_name in _CURATED_CHECK_TOOL_NAMES:
                    fr_id = fr.get("id")
                    if isinstance(fr_id, str) and fr_id and fr_id in pending_curated_by_id:
                        is_curated_cmd, cmd_text = pending_curated_by_id.pop(fr_id)
                    elif pending_curated_by_name.get(fr_name):
                        is_curated_cmd, cmd_text = pending_curated_by_name[fr_name].pop(0)
                if not can_mutate or is_curated_cmd or self.presend_condense_min_chars <= 0 or not _is_presend_condense_tool(fr_name):
                    continue
                raw_rendered = _dumps(part)
                if len(raw_rendered) < self.presend_condense_min_chars or "<SYSTEM_MESSAGE>" in raw_rendered:
                    continue
                if _should_skip_presend_condense(fr_name, cmd_text, raw_rendered, part):
                    continue
                cache_key = hashlib.sha256(b"presend:" + raw_rendered.encode("utf-8")).digest()
                cached = self._tail_response_cache.get(cache_key)
                presend_budget = max(self.response_budget, min(2000, max(600, len(raw_rendered) // 3)))
                if cached is None:
                    new_part = None
                    if self.context_store is not None:
                        _raw_resp_obj = fr.get("response")
                        _raw_resp_txt = (
                            _raw_resp_obj
                            if isinstance(_raw_resp_obj, str)
                            else (
                                _raw_resp_obj.get("output")
                                if isinstance(_raw_resp_obj, dict) and isinstance(_raw_resp_obj.get("output"), str)
                                else (
                                    _raw_resp_obj.get("text")
                                    if isinstance(_raw_resp_obj, dict) and isinstance(_raw_resp_obj.get("text"), str)
                                    else ""
                                )
                            )
                        )
                        _q_hint = f"{_extract_prev_user_context(rewritten, idx)} {cmd_text}".strip()
                        if _raw_resp_txt and _q_hint and "[frostbyte:" not in _raw_resp_txt[:160]:
                            try:
                                _bm25_res = self.context_store.replace_output_with_bm25_chunks(
                                    _raw_resp_txt,
                                    query_hint=_q_hint,
                                    label=f"presend:{fr_name}",
                                    trigger_bytes=min(4096, self.presend_condense_min_chars),
                                    return_budget=presend_budget,
                                )
                            except Exception:
                                _bm25_res = None
                            if _bm25_res is not None:
                                new_part = {
                                    "functionResponse": {
                                        **fr,
                                        "response": {
                                            "frostbyte_mitm_summary": True,
                                            "source_id": _bm25_res["source_id"],
                                            "original_bytes": _bm25_res["raw_bytes"],
                                            "output": _bm25_res["text"],
                                        },
                                    }
                                }
                    if new_part is None:
                        _eff_condense_fn = condense_fn
                        if condense_fn is _default_condense:
                            _rel_hint = f"{_extract_prev_user_context(rewritten, idx)} {cmd_text}".strip()
                            if _rel_hint:
                                from .condenser import condense as _condense_impl

                                def _eff_condense_fn(txt: str, budget: int, _rh: str = _rel_hint) -> str:
                                    return _condense_impl(txt, max_bytes=budget, relevance_query=_rh).text

                        new_part = _summarize_part(
                            part,
                            text_threshold=self.text_threshold,
                            response_budget=presend_budget,
                            condense_fn=_eff_condense_fn,
                            call_arg_budget=self.call_arg_budget,
                            call_arg_tier=self.call_arg_tier,
                        )
                    if new_part == part:
                        continue
                    out_len = len(_dumps(new_part))
                    raw_len = len(raw_rendered)
                    if raw_len - out_len < max(self.presend_condense_min_chars // 2, raw_len // 2):
                        continue
                    cached = (new_part, raw_len, out_len)
                    self._tail_response_cache[cache_key] = cached
                    if len(self._tail_response_cache) > 128:
                        self._tail_response_cache.popitem(last=False)
                else:
                    self._tail_response_cache.move_to_end(cache_key)
                new_part, raw_len, out_len = cached
                if new_parts is None:
                    new_parts = list(msg["parts"])
                new_parts[part_idx] = new_part
                raw_chars += raw_len
                out_chars += out_len

            if new_parts is not None:
                if out_contents is None:
                    out_contents = list(rewritten)
                out_contents[idx] = {**msg, "parts": new_parts}

        if out_contents is None:
            return rewritten, False, 0, 0
        return out_contents, True, raw_chars, out_chars

    def _apply_tail_drop_old_thoughts(
        self,
        rewritten: list[Any],
        start: int,
    ) -> tuple[list[Any], bool, int, int]:
        """Strip old thought parts and non-FC thoughtSignatures from model turns before the latest message."""
        if len(rewritten) < 2:
            return rewritten, False, 0, 0
        out_contents: list[Any] | None = None
        raw_chars = 0
        out_chars = 0
        limit = len(rewritten) - 1
        for idx in range(max(0, start), limit):
            msg = rewritten[idx]
            if not isinstance(msg, dict) or msg.get("role") != "model":
                continue
            parts = msg.get("parts")
            if not isinstance(parts, list) or not parts:
                continue
            new_parts: list[Any] = []
            changed = False
            dropped_any = False
            for part in parts:
                if isinstance(part, dict):
                    has_fc_or_fr = "functionCall" in part or "functionResponse" in part
                    if part.get("thought") and not has_fc_or_fr:
                        changed = True
                        dropped_any = True
                        continue
                    if "thoughtSignature" in part and not has_fc_or_fr:
                        stripped = {k: v for k, v in part.items() if k != "thoughtSignature"}
                        if stripped:
                            new_parts.append(stripped)
                        else:
                            dropped_any = True
                        changed = True
                        continue
                new_parts.append(part)
            if not changed:
                continue
            if dropped_any and not new_parts:
                new_parts = [{"text": "[thought omitted]"}]
            new_msg = {**msg, "parts": new_parts}
            orig_len = len(_dumps(msg))
            new_len = len(_dumps(new_msg))
            if new_len >= orig_len:
                continue
            if out_contents is None:
                out_contents = list(rewritten)
            out_contents[idx] = new_msg
            raw_chars += orig_len
            out_chars += new_len
        if out_contents is None:
            return rewritten, False, 0, 0
        return out_contents, True, raw_chars, out_chars

    def _apply_tail_transforms(
        self,
        out_contents: list[Any],
        *,
        start: int,
        session_key: str = "",
        tail_anchor: str = "root",
        drop_old_thoughts: bool | None = None,
        prune_idle_skills: bool = False,
    ) -> tuple[list[Any], bool, int, int, bool, int]:
        """Apply tail transformations append-only: already-sent tail messages stay frozen."""
        n = len(out_contents)
        eff_start = max(0, min(n, start))
        tail_scope = f"{session_key}|{tail_anchor}"
        chain_hashes: list[str] = []
        h_acc = hashlib.sha256(tail_scope.encode("utf-8", errors="replace")).hexdigest()[:16]
        for idx in range(eff_start, n):
            raw_item = _dumps(out_contents[idx])
            h_acc = hashlib.sha256(f"{h_acc}:{idx}:{raw_item}".encode("utf-8", errors="replace")).hexdigest()[:24]
            chain_hashes.append(h_acc)

        work: list[Any] | None = None
        first_unfrozen = eff_start
        for idx in range(eff_start, n):
            fkey = (tail_scope, idx, chain_hashes[idx - eff_start])
            frozen_msg = self._tail_frozen.get(fkey)
            if frozen_msg is None:
                if fkey in self._tail_frozen_unchanged:
                    frozen_msg = out_contents[idx]
                    self._tail_frozen[fkey] = frozen_msg
                    self._tail_frozen_unchanged.move_to_end(fkey)
                else:
                    break
            self._tail_frozen.move_to_end(fkey)
            if fkey in self._tail_persist_order:
                self._tail_persist_order.move_to_end(fkey)
            if frozen_msg != out_contents[idx]:
                if work is None:
                    work = list(out_contents)
                work[idx] = frozen_msg
            first_unfrozen = idx + 1

        cur = work if work is not None else out_contents
        tail_rewritten = False
        tail_raw = 0
        tail_out_chars = 0
        th_rewritten = False
        th_raw = 0
        th_out = 0
        pruned_skills = False

        if first_unfrozen < n:
            # Never retroactively rewrite deep historical messages (e.g. msg[4])
            # if _tail_frozen missed an old entry due to LRU eviction or restart: doing so
            # saves ~hundreds of tokens while destroying 100k+ cached prefix tokens.
            safe_tail_start = max(first_unfrozen, n - 4) if (n - first_unfrozen) > 16 else first_unfrozen
            cur, eager_rw, eager_raw, eager_out = self._apply_tail_eager_responses(cur, start=safe_tail_start)
            cur, pre_rw, pre_raw, pre_out = self._apply_tail_presend_and_dedup(
                cur, start=eff_start, freeze_until=safe_tail_start
            )
            eff_drop = self.drop_old_thoughts if drop_old_thoughts is None else bool(drop_old_thoughts)
            if eff_drop:
                cur, th_rewritten, th_raw, th_out = self._apply_tail_drop_old_thoughts(cur, start=safe_tail_start)
            if prune_idle_skills and safe_tail_start < len(cur):
                pruned_tail, pruned_skills = prune_idle_skill_messages(cur[safe_tail_start:])
                if pruned_skills:
                    cur = list(cur[:safe_tail_start]) + list(pruned_tail)
            cur, budget_rw, budget_raw, budget_out = budget_new_tool_batch(
                cur, start=safe_tail_start, store=self.context_store,
            )
            tail_rewritten = eager_rw or pre_rw or th_rewritten or pruned_skills or budget_rw
            tail_raw = eager_raw + pre_raw + th_raw + budget_raw
            tail_out_chars = eager_out + pre_out + th_out + budget_out

            freeze_end = -1
            if not pruned_skills and len(cur) == n:
                # Budget decisions must include the latest message in persisted replay.
                freeze_end = n if budget_rw else (max(first_unfrozen, n - 1) if self.tail_eager_min_chars > 0 else n)
            elif pruned_skills and safe_tail_start > first_unfrozen:
                # Even when idle skills were pruned in the active tail, freeze untouched
                # historical messages before safe_tail_start so the next turn does not rescan them.
                freeze_end = safe_tail_start

            if freeze_end > first_unfrozen:
                added_tail = False
                for idx in range(first_unfrozen, freeze_end):
                    fkey = (tail_scope, idx, chain_hashes[idx - eff_start])
                    is_unchanged = cur[idx] == out_contents[idx]
                    if self._tail_persist_order.get(fkey) is not is_unchanged or fkey not in self._tail_frozen:
                        added_tail = True
                    self._tail_frozen[fkey] = cur[idx]
                    self._tail_frozen.move_to_end(fkey)
                    if is_unchanged:
                        self._tail_frozen_unchanged[fkey] = None
                        self._tail_frozen_unchanged.move_to_end(fkey)
                    else:
                        self._tail_frozen_unchanged.pop(fkey, None)
                    self._tail_persist_order[fkey] = is_unchanged
                    self._tail_persist_order.move_to_end(fkey)
                while len(self._tail_frozen) > 16384:
                    evicted_k, _ = self._tail_frozen.popitem(last=False)
                    self._tail_frozen_unchanged.pop(evicted_k, None)
                    self._tail_persist_order.pop(evicted_k, None)
                if added_tail and self.tail_store_path is not None:
                    self._save_tail_frozen()

        th_saved = max(0, th_raw - th_out) if th_rewritten else 0
        return cur, tail_rewritten, tail_raw, tail_out_chars, th_rewritten, th_saved

    def _apply_parts_tail_presend_and_dedup(
        self,
        rewritten: list[Any],
        part_start: int,
        *,
        protect_latest_response: bool = True,
        session_key: str = "",
        tail_anchor: str = "root",
    ) -> tuple[list[Any], bool, int, int]:
        """Forward-stable intra-message read-dedup & pre-send condensation for n < 3 payloads.

        Scans frozen/preceding parts read-only to seed seen-read anchors, and only rewrites
        parts at or after ``part_start`` inside the last message while optionally protecting
        the newest ``functionResponse``.
        """
        if (
            not rewritten
            or len(rewritten) >= 3
            or (
                self.presend_condense_min_chars <= 0
                and not self.tail_read_dedup
                and self.model_condense_min_chars <= 0
            )
        ):
            return rewritten, False, 0, 0

        condense_fn = self.condense_fn or _default_condense
        pending_by_id: dict[str, tuple[str, str, str, str, list[tuple[str, str, str]]]] = {}
        pending_by_name: dict[str, list[Any]] = {}
        pending_curated_by_id: dict[str, bool] = {}
        pending_curated_by_name: dict[str, list[bool]] = {}
        dedup_state = _TailReadDedupState()

        raw_chars = out_chars = 0
        last_msg_idx = len(rewritten) - 1
        last_msg = rewritten[last_msg_idx]
        if not isinstance(last_msg, dict) or not isinstance(last_msg.get("parts"), list):
            return rewritten, False, 0, 0

        last_parts = last_msg["parts"]
        parts_scope = f"{session_key}|{tail_anchor}|parts"
        part_chain_hashes: list[str] = []
        p_acc = hashlib.sha256(parts_scope.encode("utf-8", errors="replace")).hexdigest()[:16]
        for p_i in range(part_start, len(last_parts)):
            p_raw = _dumps(last_parts[p_i])
            p_acc = hashlib.sha256(f"{p_acc}:{p_i}:{p_raw}".encode("utf-8", errors="replace")).hexdigest()[:24]
            part_chain_hashes.append(p_acc)

        new_parts: list[Any] | None = None
        first_unfrozen_part = part_start
        if self.tail_eager_min_chars <= 0:
            for p_i in range(part_start, len(last_parts)):
                pfkey = (parts_scope, p_i, part_chain_hashes[p_i - part_start])
                frozen_part = self._parts_tail_frozen.get(pfkey)
                if frozen_part is None:
                    if pfkey in self._parts_tail_frozen_unchanged:
                        frozen_part = last_parts[p_i]
                        self._parts_tail_frozen[pfkey] = frozen_part
                        self._parts_tail_frozen_unchanged.move_to_end(pfkey)
                    else:
                        break
                self._parts_tail_frozen.move_to_end(pfkey)
                if pfkey in self._parts_persist_order:
                    self._parts_persist_order.move_to_end(pfkey)
                if frozen_part != last_parts[p_i]:
                    if new_parts is None:
                        new_parts = list(last_parts)
                    new_parts[p_i] = frozen_part
                first_unfrozen_part = p_i + 1

        eff_last_parts = new_parts if new_parts is not None else last_parts
        latest_fr_idx = (
            next(
                (i for i in range(len(eff_last_parts) - 1, -1, -1) if isinstance(eff_last_parts[i], dict) and "functionResponse" in eff_last_parts[i]),
                -1,
            )
            if protect_latest_response
            else -1
        )
        mutated_now = False

        for msg_idx, msg in enumerate(rewritten):
            if not isinstance(msg, dict) or not isinstance(msg.get("parts"), list):
                continue
            is_last_msg = msg_idx == last_msg_idx
            iter_parts = eff_last_parts if is_last_msg else msg["parts"]
            for part_idx, part in enumerate(iter_parts):
                if not isinstance(part, dict):
                    continue
                can_mutate = is_last_msg and part_idx >= first_unfrozen_part

                fc = part.get("functionCall")
                if isinstance(fc, dict):
                    fc_name = str(fc.get("name", ""))
                    args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                    if fc_name in _CURATED_CHECK_TOOL_NAMES:
                        is_curated = _is_curated_frostbyte_call(fc_name, args)
                        fc_id = fc.get("id")
                        if isinstance(fc_id, str) and fc_id:
                            pending_curated_by_id[fc_id] = is_curated
                        else:
                            pending_curated_by_name.setdefault(fc_name, []).append(is_curated)
                    if self.tail_read_dedup:
                        eff_name, eff_args = _resolve_mcp_tool(fc_name, args)
                        is_dry_run = _is_dry_run_edit(eff_args)
                        if eff_name in _WRITE_TOOL_NAMES and not is_dry_run:
                            if _is_batch_replace_write(eff_args):
                                dedup_state.invalidate_all()
                            for wp in _extract_write_paths_from_args(eff_args):
                                dedup_state.invalidate(_norm_dedup_path(wp))
                            if fc_name == "call_mcp_tool" and not (isinstance(fc.get("id"), str) and fc.get("id")):
                                pending_by_name.setdefault(fc_name, []).append(None)
                        elif eff_name in _READ_TOOL_NAMES:
                            raw_path = _extract_path_from_args(eff_args)
                            norm_path = _norm_dedup_path(raw_path)
                            rng = _extract_read_range_from_args(eff_args)
                            slice_items = _extract_slice_request_items(eff_args) if eff_name == "fb_read_slices" else []
                            fc_id = fc.get("id")
                            if isinstance(fc_id, str) and fc_id:
                                pending_by_id[fc_id] = (eff_name, norm_path, raw_path, rng, slice_items)
                            else:
                                pending_by_name.setdefault(fc_name, []).append((norm_path, raw_path, rng, slice_items))
                        elif fc_name == "call_mcp_tool" and not (isinstance(fc.get("id"), str) and fc.get("id")):
                            pending_by_name.setdefault(fc_name, []).append(None)
                    continue

                if (
                    can_mutate
                    and self.model_condense_min_chars > 0
                    and msg.get("role") == "model"
                    and part_idx < len(msg["parts"]) - 1
                    and not part.get("thought")
                    and "functionCall" not in part
                    and "functionResponse" not in part
                    and part.get("inlineData") is None
                    and part.get("fileData") is None
                    and isinstance(part.get("text"), str)
                ):
                    raw_text = part["text"]
                    if len(raw_text) >= self.model_condense_min_chars and MODEL_CONDENSE_MARKER not in raw_text[:80]:
                        ckey = model_reply_cache_key(raw_text, self.model_condense_budget)
                        wrapped = (
                            self.model_summary_store.get(ckey)
                            if self.model_summary_store is not None
                            else None
                        )
                        if wrapped is None:
                            wrapped = self._model_summary_cache.get(ckey)
                            if wrapped is not None:
                                self._model_summary_cache.move_to_end(ckey)
                        if wrapped is None:
                            body_text = ""
                            if self.model_condense_fn is not None:
                                try:
                                    body_text = (
                                        self.model_condense_fn(raw_text, self.model_condense_budget, "") or ""
                                    ).strip()
                                except Exception:
                                    body_text = ""
                            if (
                                not body_text
                                or len(body_text) >= int(len(raw_text) * 0.75)
                                or len(raw_text) - len(body_text) < 400
                            ):
                                body_text = condense_model_reply_deterministic(
                                    raw_text, budget=self.model_condense_budget
                                )
                            candidate_wrapped = wrap_condensed_model_reply(raw_text, body_text)
                            min_savings = max(300, self.model_condense_min_chars // 4)
                            if (
                                len(candidate_wrapped) < int(len(raw_text) * 0.80)
                                and len(raw_text) - len(candidate_wrapped) >= min_savings
                            ):
                                wrapped = candidate_wrapped
                                if self.model_summary_store is not None:
                                    self.model_summary_store.put(ckey, wrapped)
                                self._model_summary_cache[ckey] = wrapped
                                cache_cap = (
                                    max(2048, self.model_summary_store.max_entries)
                                    if self.model_summary_store is not None
                                    else 2048
                                )
                                if len(self._model_summary_cache) > cache_cap:
                                    self._model_summary_cache.popitem(last=False)
                        if wrapped is not None and len(wrapped) < len(raw_text):
                            raw_part_len = len(_dumps(part))
                            new_part = {
                                k: v
                                for k, v in part.items()
                                if k not in {"thoughtSignature", "thought_signature"}
                            }
                            new_part["text"] = wrapped
                            out_part_len = len(_dumps(new_part))
                            if new_parts is None:
                                new_parts = list(eff_last_parts)
                            new_parts[part_idx] = new_part
                            raw_chars += raw_part_len
                            out_chars += out_part_len
                            mutated_now = True
                            continue

                if set(part) != {"functionResponse"}:
                    continue
                fr = part["functionResponse"]
                if not isinstance(fr, dict):
                    continue
                fr_name = str(fr.get("name", ""))
                _credit_cbm_snippet_from_function_response(
                    fr_name,
                    part,
                    seen_hashes=self._credited_cbm_snippet_hashes,
                )

                fr_id = fr.get("id")
                is_mcp_read = fr_name == "call_mcp_tool" and (
                    (isinstance(fr_id, str) and fr_id in pending_by_id)
                    or bool(pending_by_name.get("call_mcp_tool"))
                )
                if self.tail_read_dedup and (fr_name in _READ_TOOL_NAMES or is_mcp_read):
                    norm_path = ""
                    raw_path = ""
                    rng = ":"
                    eff_fr_name = fr_name
                    slice_items: list[tuple[str, str, str]] = []
                    if isinstance(fr_id, str) and fr_id and fr_id in pending_by_id:
                        eff_fr_name, norm_path, raw_path, rng, slice_items = pending_by_id.pop(fr_id)
                    elif pending_by_name.get(fr_name):
                        item = pending_by_name[fr_name].pop(0)
                        if item is None:
                            is_mcp_read = False
                        else:
                            norm_path, raw_path, rng, slice_items = item
                    if fr_name in _READ_TOOL_NAMES or is_mcp_read:
                        resp = fr.get("response")
                        if _is_error_read_response(resp):
                            continue
                        fb_path, fb_rng = _extract_read_meta_from_response(resp)
                        if not raw_path and fb_path:
                            raw_path = fb_path
                            norm_path = _norm_dedup_path(raw_path)
                        if rng == ":" and fb_rng:
                            rng = fb_rng
                        raw_rendered = _dumps(part)
                        resp_rendered = resp if isinstance(resp, str) else _dumps(resp)
                        if len(resp_rendered) >= 400 and "[deduped" not in resp_rendered[:80]:
                            sha16 = hashlib.sha256(resp_rendered.encode("utf-8")).hexdigest()[:16]
                            cur_pos = (msg_idx, part_idx)
                            prior_pos, multi_refs = dedup_state.find_prior(norm_path, rng, slice_items, sha16, cur_pos)
                            if can_mutate and prior_pos is not None and prior_pos < cur_pos:
                                prior_m, prior_p = prior_pos
                                if norm_path or not slice_items:
                                    label = raw_path or eff_fr_name
                                    if rng and rng != ":":
                                        label = f"{label}:{rng}"
                                    ref_txt = f"msg #{prior_m + 1} part #{prior_p + 1}"
                                else:
                                    label = ", ".join(f"{iraw}:{irng}" for _inorm, iraw, irng in slice_items[:3])
                                    if len(slice_items) > 3:
                                        label += f" (+{len(slice_items) - 3})"
                                    ref_txt = (
                                        "msgs " + ", ".join(f"#{rm + 1}#{rp + 1}" for rm, rp in multi_refs[:4])
                                        if len(multi_refs) > 1
                                        else f"msg #{prior_m + 1} part #{prior_p + 1}"
                                    )
                                stub = f"[deduped: {label} identical to verbatim read at {ref_txt}]"
                                new_part = {"functionResponse": {**fr, "response": {"output": stub}}}
                                out_len = len(_dumps(new_part))
                                if len(raw_rendered) - out_len >= 200:
                                    if new_parts is None:
                                        new_parts = list(eff_last_parts)
                                    new_parts[part_idx] = new_part
                                    raw_chars += len(raw_rendered)
                                    out_chars += out_len
                                    mutated_now = True
                                    continue
                            elif can_mutate and prior_pos is None and norm_path:
                                diff_hit = dedup_state.try_reread_diff(norm_path, rng, resp, resp_rendered, cur_pos)
                                if diff_hit is not None:
                                    (dm, dp), diff_body = diff_hit
                                    label = raw_path or eff_fr_name
                                    stub = (
                                        f"[reread-diff: {label} vs verbatim read at msg #{dm + 1} part #{dp + 1} (small edit, ±1 context)]\n"
                                        f"{diff_body}"
                                    )
                                    new_part = {"functionResponse": {**fr, "response": {"output": stub}}}
                                    out_len = len(_dumps(new_part))
                                    if len(raw_rendered) - out_len >= 200:
                                        if new_parts is None:
                                            new_parts = list(eff_last_parts)
                                        new_parts[part_idx] = new_part
                                        raw_chars += len(raw_rendered)
                                        out_chars += out_len
                                        mutated_now = True
                                        _record_dna_metric_safe(
                                            self.context_store,
                                            "reread_diff",
                                            "applied",
                                            raw_chars=len(raw_rendered),
                                            out_chars=out_len,
                                        )
                                        continue
                                    _record_dna_metric_safe(
                                        self.context_store,
                                        "reread_diff",
                                        "skipped",
                                        raw_chars=len(raw_rendered),
                                        out_chars=len(raw_rendered),
                                        reason="min_savings_gate",
                                    )
                            dedup_state.record(norm_path, rng, slice_items, sha16, eff_fr_name, resp, resp_rendered, cur_pos)
                        continue

                if can_mutate and (fr_name in _CURATED_CHECK_TOOL_NAMES or fr_name in {"run_command", "command_status", "read_terminal"}):
                    folded_part = _fold_cli_noise_part(part)
                    if folded_part is not None:
                        raw_len = len(_dumps(part))
                        out_len = len(_dumps(folded_part))
                        if raw_len - out_len >= 200:
                            if new_parts is None:
                                new_parts = list(eff_last_parts)
                            new_parts[part_idx] = folded_part
                            part = folded_part
                            fr = part["functionResponse"]
                            raw_chars += raw_len
                            out_chars += out_len
                            mutated_now = True
                if can_mutate:
                    sqz_part = _sqz_compact_response_part(
                        part,
                        context_store=self.context_store,
                        tool_name=fr_name,
                    )
                    if sqz_part is not None:
                        raw_len = len(_dumps(part))
                        out_len = len(_dumps(sqz_part))
                        if meets_net_win_gate(raw_len, out_len):
                            if new_parts is None:
                                new_parts = list(eff_last_parts)
                            new_parts[part_idx] = sqz_part
                            part = sqz_part
                            fr = part["functionResponse"]
                            raw_chars += raw_len
                            out_chars += out_len
                            mutated_now = True

                if self.tail_read_dedup and fr_name not in _WRITE_TOOL_NAMES:
                    _g_resp = fr.get("response")
                    if not _is_error_read_response(_g_resp):
                        _g_rendered = _g_resp if isinstance(_g_resp, str) else _dumps(_g_resp)
                        _g_head = _g_rendered[:160]
                        if (
                            len(_g_rendered) >= 320
                            and "[deduped:" not in _g_head
                            and "[reread-diff:" not in _g_head
                            and "[frostbyte:" not in _g_head
                            and "<SYSTEM_MESSAGE>" not in _g_rendered
                            and not detect_safe_mode(_g_rendered).matched
                        ):
                            _g_sha16 = hashlib.sha256(_g_rendered.encode("utf-8")).hexdigest()[:16]
                            _g_cur_pos = (msg_idx, part_idx)
                            _g_prior = dedup_state.find_prior_generic(fr_name, _g_sha16, _g_cur_pos)
                            if can_mutate and _g_prior is not None and _g_prior < _g_cur_pos:
                                _gm, _gp = _g_prior
                                _g_raw_len = len(_dumps(part))
                                _g_stub = (
                                    f"[deduped: {fr_name} output identical to msg #{_gm + 1} part #{_gp + 1} (sha:{_g_sha16[:8]})]"
                                )
                                _g_new_part = {"functionResponse": {**fr, "response": {"output": _g_stub}}}
                                _g_out_len = len(_dumps(_g_new_part))
                                if _g_raw_len - _g_out_len >= 160 and meets_net_win_gate(_g_raw_len, _g_out_len):
                                    if new_parts is None:
                                        new_parts = list(eff_last_parts)
                                    new_parts[part_idx] = _g_new_part
                                    raw_chars += _g_raw_len
                                    out_chars += _g_out_len
                                    mutated_now = True
                                    _record_dna_metric_safe(
                                        self.context_store,
                                        "generic_dedup",
                                        "applied",
                                        raw_chars=_g_raw_len,
                                        out_chars=_g_out_len,
                                    )
                                    continue
                                _record_dna_metric_safe(
                                    self.context_store,
                                    "generic_dedup",
                                    "skipped",
                                    raw_chars=_g_raw_len,
                                    out_chars=_g_raw_len,
                                    reason="net_win_gate",
                                )
                            dedup_state.record_generic(fr_name, _g_sha16, _g_cur_pos)
                is_curated_cmd = False
                if fr_name in _CURATED_CHECK_TOOL_NAMES:
                    fr_id = fr.get("id")
                    if isinstance(fr_id, str) and fr_id and fr_id in pending_curated_by_id:
                        is_curated_cmd = pending_curated_by_id.pop(fr_id)
                    elif pending_curated_by_name.get(fr_name):
                        is_curated_cmd = pending_curated_by_name[fr_name].pop(0)
                if (
                    not can_mutate
                    or is_curated_cmd
                    or (protect_latest_response and part_idx == latest_fr_idx)
                    or self.presend_condense_min_chars <= 0
                    or not _is_presend_condense_tool(fr_name)
                ):
                    continue
                raw_rendered = _dumps(part)
                if len(raw_rendered) < self.presend_condense_min_chars or "<SYSTEM_MESSAGE>" in raw_rendered:
                    continue
                if _should_skip_presend_condense(fr_name, "", raw_rendered, part):
                    continue
                cache_key = hashlib.sha256(b"presend:" + raw_rendered.encode("utf-8")).digest()
                cached = self._tail_response_cache.get(cache_key)
                presend_budget = max(self.response_budget, min(2000, max(600, len(raw_rendered) // 3)))
                if cached is None:
                    new_part = None
                    if self.context_store is not None:
                        _raw_resp_obj = fr.get("response")
                        _raw_resp_txt = (
                            _raw_resp_obj
                            if isinstance(_raw_resp_obj, str)
                            else (
                                _raw_resp_obj.get("output")
                                if isinstance(_raw_resp_obj, dict) and isinstance(_raw_resp_obj.get("output"), str)
                                else (
                                    _raw_resp_obj.get("text")
                                    if isinstance(_raw_resp_obj, dict) and isinstance(_raw_resp_obj.get("text"), str)
                                    else ""
                                )
                            )
                        )
                        _q_hint = _extract_prev_user_context(rewritten, msg_idx).strip()
                        if _raw_resp_txt and _q_hint and "[frostbyte:" not in _raw_resp_txt[:160]:
                            try:
                                _bm25_res = self.context_store.replace_output_with_bm25_chunks(
                                    _raw_resp_txt,
                                    query_hint=_q_hint,
                                    label=f"presend:{fr_name}",
                                    trigger_bytes=min(4096, self.presend_condense_min_chars),
                                    return_budget=presend_budget,
                                )
                            except Exception:
                                _bm25_res = None
                            if _bm25_res is not None:
                                new_part = {
                                    "functionResponse": {
                                        **fr,
                                        "response": {
                                            "frostbyte_mitm_summary": True,
                                            "source_id": _bm25_res["source_id"],
                                            "original_bytes": _bm25_res["raw_bytes"],
                                            "output": _bm25_res["text"],
                                        },
                                    }
                                }
                    if new_part is None:
                        new_part = _summarize_part(
                            part,
                            text_threshold=self.text_threshold,
                            response_budget=presend_budget,
                            condense_fn=condense_fn,
                            call_arg_budget=self.call_arg_budget,
                            call_arg_tier=self.call_arg_tier,
                        )
                    if new_part == part:
                        continue
                    out_len = len(_dumps(new_part))
                    raw_len = len(raw_rendered)
                    if raw_len - out_len < max(self.presend_condense_min_chars // 2, raw_len // 2):
                        continue
                    cached = (new_part, raw_len, out_len)
                    self._tail_response_cache[cache_key] = cached
                    if len(self._tail_response_cache) > 128:
                        self._tail_response_cache.popitem(last=False)
                else:
                    self._tail_response_cache.move_to_end(cache_key)
                new_part, raw_len, out_len = cached
                if new_parts is None:
                    new_parts = list(eff_last_parts)
                new_parts[part_idx] = new_part
                raw_chars += raw_len
                out_chars += out_len
                mutated_now = True

        final_parts = new_parts if new_parts is not None else last_parts
        if self.tail_eager_min_chars <= 0 and first_unfrozen_part < len(final_parts):
            added_parts = False
            for p_i in range(first_unfrozen_part, len(final_parts)):
                pfkey = (parts_scope, p_i, part_chain_hashes[p_i - part_start])
                is_unchanged = final_parts[p_i] == last_parts[p_i]
                if self._parts_persist_order.get(pfkey) is not is_unchanged or pfkey not in self._parts_tail_frozen:
                    added_parts = True
                self._parts_tail_frozen[pfkey] = final_parts[p_i]
                self._parts_tail_frozen.move_to_end(pfkey)
                if is_unchanged:
                    self._parts_tail_frozen_unchanged[pfkey] = None
                    self._parts_tail_frozen_unchanged.move_to_end(pfkey)
                else:
                    self._parts_tail_frozen_unchanged.pop(pfkey, None)
                self._parts_persist_order[pfkey] = is_unchanged
                self._parts_persist_order.move_to_end(pfkey)
            while len(self._parts_tail_frozen) > 2048:
                evicted_pk, _ = self._parts_tail_frozen.popitem(last=False)
                self._parts_tail_frozen_unchanged.pop(evicted_pk, None)
                self._parts_persist_order.pop(evicted_pk, None)
            if added_parts and self.tail_store_path is not None:
                self._save_tail_frozen()

        if new_parts is None:
            return rewritten, False, 0, 0
        out_contents = list(rewritten)
        out_contents[last_msg_idx] = {**last_msg, "parts": new_parts}
        return out_contents, mutated_now, raw_chars, out_chars

    def _apply_intra_message_compaction(
        self,
        contents: list[Any],
        *,
        model: str,
        context_config_hash: str,
        compact_min_messages: int,
        compact_min_chars: int,
        compact_summary_budget: int,
        compact_keep_recent_turns: int = DEFAULT_COMPACT_KEEP_RECENT_TURNS,
        drop_old_thoughts: bool | None = None,
    ) -> dict[str, Any] | None:
        """Compact oversized single/two-message subagent loops via balanced part epochs."""
        if self.compact_store is None or not (0 < len(contents) < 3):
            return None
        last_msg = contents[-1]
        if not isinstance(last_msg, dict) or not isinstance(last_msg.get("parts"), list):
            return None
        parts = last_msg["parts"]
        tail_parts = DEFAULT_TAIL_PARTS if compact_keep_recent_turns > 0 else 6
        cutoff = _find_safe_parts_compact_cutoff(parts, tail_parts)
        if cutoff < 2:
            return None

        head0_sig = (
            hashlib.sha256(_dumps(contents[0]).encode("utf-8")).hexdigest()[:16]
            if len(contents) == 2
            else ""
        )
        seed = f"parts_compact:{len(contents)}:{head0_sig}:".encode("utf-8")
        p_hashes = prefix_hashes(parts, seed=seed)
        model_tag = f"{model}:intra:{len(contents)}"
        best = self._find_best_compact_epoch(p_hashes, len(parts), model_tag, context_config_hash)
        prev_k = int(best["len"]) if best is not None else 0

        min_parts = max(tail_parts + 4, min(compact_min_messages, 24))
        min_span = max(compact_summary_budget * 3 // 2, min(compact_min_chars, 60_000))

        head_msgs: list[Any] = []
        if len(contents) == 2:
            head_msgs = [contents[0]]

        if best is not None:
            delta_parts = parts[prev_k:cutoff]
            delta_chars = sum(len(_dumps(p)) for p in delta_parts)
            should_extend = cutoff > prev_k and (
                (cutoff - prev_k >= min_parts and delta_chars >= min_span)
                or delta_chars >= compact_min_chars
            )
            if not should_extend:
                compact_parts = list(best["messages"])
                tail_slice = list(parts[prev_k:])
                out_last = {**last_msg, "parts": compact_parts + tail_slice}
                out_contents = head_msgs + [out_last]
                out_contents, pre_rewritten, pre_raw, pre_out = self._apply_parts_tail_presend_and_dedup(
                    out_contents,
                    part_start=len(compact_parts),
                    protect_latest_response=True,
                )
                saved = max(0, int(best.get("raw_chars", 0)) - int(best.get("out_chars", 0)))
                p_raw = int(best.get("raw_chars", 0))
                p_out = int(best.get("out_chars", 0))
                res: dict[str, Any] = {
                    "contents": out_contents,
                    "messages": len(contents),
                    "boundary": prev_k,
                    "parts_tail_start": len(compact_parts),
                    "extended": False,
                    "fresh": False,
                    "raw_chars": 0,
                    "out_chars": 0,
                    "prefix_saved_chars": saved,
                    "prefix_raw_chars": p_raw,
                    "prefix_out_chars": p_out,
                    "compacted": True,
                    "compact_hit": True,
                    "compact_extended": False,
                    "compact_boundary": prev_k,
                    "compact_raw_chars": 0,
                    "compact_out_chars": 0,
                    "compact_prefix_saved_chars": saved,
                    "compact_intra_message": True,
                }
                if pre_rewritten:
                    res["tail_rewritten"] = True
                    res["tail_raw_chars"] = pre_raw
                    res["tail_out_chars"] = pre_out
                return res

        segment_parts = parts[prev_k:cutoff]
        span_chars = sum(len(_dumps(p)) for p in segment_parts)
        if best is None:
            if not ((len(parts) >= min_parts and span_chars >= min_span) or span_chars >= compact_min_chars):
                return None

        prior_summary: str | None = None
        if best is not None and isinstance(best.get("messages"), list) and best["messages"]:
            p0 = best["messages"][0]
            if isinstance(p0, dict) and isinstance(p0.get("text"), str):
                prior_summary = p0["text"]

        seg_msgs = [{"role": last_msg.get("role", "user"), "parts": segment_parts}]
        compact_pair, _ = build_compaction_pair(
            seg_msgs,
            budget=compact_summary_budget,
            single_user_message=True,
            prior_summary=prior_summary,
            raw_segment=seg_msgs,
        )

        compact_part = compact_pair[0]["parts"][0]
        out_c = len(_dumps(compact_part))
        if out_c >= span_chars and best is None:
            return None

        epoch_key = _epoch_cache_key(p_hashes[cutoff - 1], model_tag)
        total_raw = (int(best.get("raw_chars", 0)) if best is not None else 0) + span_chars
        self.compact_store.put(epoch_key, cutoff, [compact_part], raw_chars=total_raw, out_chars=out_c)

        out_last = {**last_msg, "parts": [compact_part] + list(parts[cutoff:])}
        out_contents = head_msgs + [out_last]
        out_contents, pre_rewritten, pre_raw, pre_out = self._apply_parts_tail_presend_and_dedup(
            out_contents,
            part_start=1,
            protect_latest_response=True,
        )
        res = {
            "contents": out_contents,
            "messages": len(contents),
            "boundary": cutoff,
            "parts_tail_start": 1,
            "extended": best is not None,
            "fresh": best is None,
            "raw_chars": 0,
            "out_chars": 0,
            "prefix_saved_chars": 0,
            "compacted": True,
            "compact_hit": False,
            "compact_extended": best is not None,
            "compact_boundary": cutoff,
            "compact_raw_chars": span_chars,
            "compact_out_chars": out_c,
            "compact_prefix_saved_chars": 0,
            "compact_mode_used": "deterministic",
            "compact_intra_message": True,
        }
        if pre_rewritten:
            res["tail_rewritten"] = True
            res["tail_raw_chars"] = pre_raw
            res["tail_out_chars"] = pre_out
        return res

    def _find_best_compact_epoch(
        self,
        hashes: list[str],
        n: int,
        model: str,
        context_config_hash: str,
    ) -> dict | None:
        if self.compact_store is None:
            return None
        for entry in self.compact_store.entries():
            k = int(entry.get("len", 0))
            if not (0 < k < n):
                continue
            h = entry.get("hash")
            if h == _epoch_cache_key(hashes[k - 1], model) or (
                context_config_hash and h == _legacy_epoch_cache_key(hashes[k - 1], model, context_config_hash)
            ):
                if isinstance(h, str):
                    self.compact_store.touch(h)
                return entry
        return None

    def _apply_suffix_prefix(
        self,
        pair: list[Any],
        suffix: list[Any],
        *,
        epoch_key: str,
        compact_min_chars: int,
        drop_old_thoughts: bool | None = None,
        base_prefix_chars: int = 0,
    ) -> tuple[list[Any], dict[str, Any]]:
        """Apply frozen prefix summarization to post-compaction suffix messages.

        Prevents unbounded token growth during long tool loops or kept recent turns
        while preserving prefix cache stability via epoch-seeded suffix hashes.
        """
        empty = {
            "boundary": 0,
            "fresh": False,
            "extended": False,
            "raw_chars": 0,
            "out_chars": 0,
            "saved": 0,
        }
        if not suffix:
            return list(pair), empty

        suffix_hashes = (
            prefix_hashes(suffix, seed=f"suffix:{epoch_key}:".encode("utf-8"))
            if len(suffix) >= 3
            else None
        )
        has_frozen_suffix = (
            suffix_hashes is not None and self._find_best(suffix_hashes, len(suffix)) is not None
        )
        eff_drop = self.drop_old_thoughts if drop_old_thoughts is None else bool(drop_old_thoughts)
        eff_tail = min(self.tail_keep, max(2, len(suffix) // 3)) if len(suffix) < self.min_messages else self.tail_keep
        candidate_suffix = suffix[:max(0, len(suffix) - eff_tail)]
        if compact_min_chars <= 200_000:
            base_defer = max(self.extend_min_chars, compact_min_chars)
            suffix_defer_chars = (
                min(self.extend_force_chars, base_defer)
                if self.extend_force_chars > 0
                else base_defer
            )
        elif compact_min_chars <= 360_000:
            suffix_defer_chars = max(self.extend_min_chars, compact_min_chars * 2)
        else:
            base_defer = max(
                self.extend_min_chars,
                min(compact_min_chars, 280_000) // 5,
            )
            suffix_defer_chars = (
                min(self.extend_force_chars, base_defer)
                if self.extend_force_chars > 0
                else base_defer
            )
        if not has_frozen_suffix and _rewritable_chars(candidate_suffix, drop_old_thoughts=eff_drop) < suffix_defer_chars:
            return list(pair) + list(suffix), empty

        pair_chars = sum(len(_dumps(m)) for m in pair)
        sres = self._apply_prefix(
            suffix,
            hashes=suffix_hashes,
            drop_old_thoughts=drop_old_thoughts,
            base_prefix_chars=base_prefix_chars + pair_chars,
        )
        if sres.get("skipped"):
            return list(pair) + list(suffix), empty

        s_fresh = bool(sres.get("fresh", False))
        s_extended = bool(sres.get("extended", False))
        s_raw = int(sres.get("raw_chars", 0))
        s_out = int(sres.get("out_chars", 0))
        s_saved = (
            max(0, s_raw - s_out)
            if (s_fresh or s_extended)
            else int(sres.get("prefix_saved_chars", 0))
        )
        return list(pair) + list(sres["contents"]), {
            "boundary": int(sres.get("boundary", 0)),
            "fresh": s_fresh,
            "extended": s_extended,
            "raw_chars": s_raw,
            "out_chars": s_out,
            "saved": s_saved,
        }

    def _apply_epoch_compaction(
        self,
        contents: list[Any],
        *,
        model: str,
        context_config_hash: str,
        compact_min_messages: int,
        compact_min_chars: int,
        compact_summary_budget: int,
        compact_keep_recent_turns: int = DEFAULT_COMPACT_KEEP_RECENT_TURNS,
        hashes: list[str] | None = None,
        drop_old_thoughts: bool | None = None,
        base_prefix_chars: int = 0,
        prune_idle_skills: bool = True,
        defer_compact_min_chars: int | None = None,
        verify_compact: bool = True,
        verify_compact_min_chars: int = 100_000,
        verify_compact_min_messages: int = 12,
        verify_compact_cooldown_sec: int = 180,
        compact_min_savings_ratio: float = 3.0,
        speculative_boundary_hashes: set[str] | None = None,
        session_key: str = "",
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        if self.compact_store is None or len(contents) < 3:
            return None
        n = len(contents)
        if hashes is None:
            hashes = prefix_hashes(contents)
        best = self._find_best_compact_epoch(hashes, n, model, context_config_hash)
        prev_k = int(best["len"]) if best is not None else 0
        best_prefix = self._find_best(hashes, n) if best is None else None
        best_suffix: dict[str, Any] | None = None
        if best is not None and prev_k < n:
            prev_epoch_key = str(best.get("hash") or _epoch_cache_key(hashes[prev_k - 1], model, context_config_hash))
            suffix_seed = f"suffix:{prev_epoch_key}:".encode("utf-8")
            suffix_hashes = prefix_hashes(contents[prev_k:], seed=suffix_seed)
            best_suffix = self._find_best(suffix_hashes, n - prev_k)

        tail_wire_cum = [0]
        acc = 0
        if best is not None and best_suffix is not None:
            sk = int(best_suffix["len"])
            frozen_msgs = best_suffix.get("messages") or ()
            for i in range(n - prev_k):
                if i < sk:
                    acc += len(_dumps(frozen_msgs[i])) if i < len(frozen_msgs) else 0
                else:
                    acc += len(_dumps(contents[prev_k + i]))
                tail_wire_cum.append(acc)
        elif best is None and best_prefix is not None:
            fk = int(best_prefix["len"])
            frozen_msgs = best_prefix.get("messages") or ()
            for i in range(n):
                if i < fk:
                    acc += len(_dumps(frozen_msgs[i])) if i < len(frozen_msgs) else 0
                else:
                    acc += len(_dumps(contents[i]))
                tail_wire_cum.append(acc)
        else:
            for i in range(n - prev_k):
                acc += len(_dumps(contents[prev_k + i]))
                tail_wire_cum.append(acc)

        def _span_wire_chars(start: int, end: int) -> int:
            if end <= start:
                return 0
            if start >= prev_k:
                return tail_wire_cum[end - prev_k] - tail_wire_cum[start - prev_k]
            return sum(len(_dumps(m)) for m in contents[start:end])

        eff_now = float(time.time() if now_ts is None else now_ts)
        min_meaningful_delta = max(compact_summary_budget * 3 // 2, 8_000)
        if compact_min_chars >= 60_000:
            min_meaningful_delta = max(min_meaningful_delta, compact_summary_budget * 4)
        runaway_chars = max(compact_min_chars * 2, 320_000)
        tail_total_chars = tail_wire_cum[-1]
        verify_info: dict[str, Any] | None = None
        verify_triggered = False
        eff_min_messages = compact_min_messages
        eff_min_chars = compact_min_chars
        best_created_at = float(best.get("created_at") or 0.0) if best is not None else 0.0
        if best is not None and best_created_at <= 0.0 and session_key:
            best_created_at = float(self._tail_session_epoch_ts.get(session_key) or 0.0)
        in_verify_cooldown = (
            best is not None
            and verify_compact_cooldown_sec > 0
            and best_created_at > 0.0
            and (eff_now - best_created_at) < float(verify_compact_cooldown_sec)
        )
        kept_guard = max(4, min(int(compact_keep_recent_turns or 0), 12)) if best is not None else 0
        min_verify_msgs = max(6, int(verify_compact_min_messages))
        min_msgs_after_epoch = min_verify_msgs + kept_guard
        verify_start_idx = prev_k + (max(2, min(int(compact_keep_recent_turns or 0), 8)) if best is not None else 0)
        if (
            verify_compact
            and not in_verify_cooldown
            and (n - prev_k) >= min_msgs_after_epoch
            and tail_total_chars >= max(min_meaningful_delta, int(verify_compact_min_chars))
        ):
            verify_info = detect_verified_success_in_tail(contents, start_idx=verify_start_idx)
            if verify_info is not None and (best is None or (int(verify_info["call_idx"]) - prev_k) >= min_verify_msgs):
                verify_triggered = True
                eff_min_messages = min(compact_min_messages, min_verify_msgs)
                eff_min_chars = min(compact_min_chars, max(min_meaningful_delta, int(verify_compact_min_chars)))
            else:
                verify_info = None

        def _compact_gate(delta_msgs: int, span_chars: int, *, min_meaningful: int = min_meaningful_delta) -> bool:
            return span_chars >= min_meaningful and (
                (delta_msgs >= eff_min_messages and span_chars >= eff_min_chars)
                or span_chars >= runaway_chars
                or (tail_total_chars >= runaway_chars and span_chars >= eff_min_chars)
            )

        target = 0
        used_runaway_relaxed = False
        runaway_cand = 0
        runaway_fallback_cand = 0

        if tail_total_chars >= max(min_meaningful_delta, eff_min_chars):
            (
                prefix_balanced,
                prefix_ancient_max_pos,
                max_unmatched_fc_pos,
                max_orphan_fr_pos,
            ) = _compute_prefix_call_balance(contents)
            target = _find_compaction_target(
                contents,
                compact_keep_recent_turns,
                prefix_balanced=prefix_balanced,
            )
            if best is not None:
                if target > prev_k:
                    if not _compact_gate(target - prev_k, _span_wire_chars(prev_k, target)):
                        target = 0
                else:
                    target = 0
            elif target > 0 and not _compact_gate(target, _span_wire_chars(0, target)):
                target = 0
            if target > 0 and _span_wire_chars(target, n) >= runaway_chars:
                target = 0
            if target == 0:
                trailing_fresh_user = is_fresh_user_text_turn(contents[-1])
                search_end = n - 2 if trailing_fresh_user else n - 1
                last_user_idx = prev_k
                for u_idx in range(search_end, prev_k - 1, -1):
                    if is_fresh_user_text_turn(contents[u_idx]):
                        last_user_idx = u_idx
                        break
                active_len = (search_end + 1) - last_user_idx
                max_cands = max(1, compact_keep_recent_turns)
                if (
                    (compact_keep_recent_turns == 0 and best is not None)
                    or active_len >= 12
                    or tail_total_chars >= runaway_chars
                    or (trailing_fresh_user and prefix_balanced[n - 1])
                ):
                    bound_start = n - 1 if trailing_fresh_user else n - 2
                    valid_boundaries: list[int] = []
                    for idx in range(bound_start, prev_k, -1):
                        if _is_complete_boundary_at(contents, idx, prefix_balanced):
                            valid_boundaries.append(idx)
                            if len(valid_boundaries) >= max_cands:
                                break
                    if valid_boundaries:
                        cands = (
                            [valid_boundaries[0]]
                            if compact_keep_recent_turns <= 0
                            else list(reversed(valid_boundaries[: min(len(valid_boundaries), compact_keep_recent_turns)]))
                        )
                        for cand in cands:
                            seg_chars = _span_wire_chars(prev_k, cand)
                            if _compact_gate(cand - prev_k, seg_chars):
                                if _span_wire_chars(cand, n) < runaway_chars:
                                    target = cand
                                    break
                                runaway_cand = cand
                if target == 0:
                    min_meaningful_mid = max(compact_summary_budget * 2, min(60_000, compact_min_chars))
                    keep_tail = (
                        max(4, min(8, (n - prev_k) // 4))
                        if compact_keep_recent_turns <= 0
                        else max(8, min(14, compact_keep_recent_turns * 4))
                    )
                    eff_keep_tail = (
                        min(keep_tail, max(4, (n - prev_k) // 2))
                        if tail_total_chars >= runaway_chars
                        else keep_tail
                    )
                    min_span = 8 if tail_total_chars >= runaway_chars else max(12, eff_keep_tail + 4)

                    def _is_mid_split(idx: int, *, require_prefix_balanced: bool) -> bool:
                        m_at = contents[idx]
                        m_prev = contents[idx - 1]
                        if not (
                            isinstance(m_at, dict)
                            and m_at.get("role") == "model"
                            and not _has_function_response(m_at)
                            and isinstance(m_prev, dict)
                            and (m_prev.get("role") == "user" or _has_function_response(m_prev))
                        ):
                            return False
                        if require_prefix_balanced:
                            return prefix_balanced[idx]
                        return _all_tool_calls_balanced(contents[idx:])

                    if (active_len >= 12 or tail_total_chars >= runaway_chars) and (n - prev_k) >= min_span:
                        for idx in range(n - eff_keep_tail, prev_k + 3, -1):
                            seg_chars = _span_wire_chars(prev_k, idx)
                            if not _compact_gate(idx - prev_k, seg_chars, min_meaningful=min_meaningful_mid):
                                break
                            if _is_mid_split(idx, require_prefix_balanced=True):
                                target = idx
                                break
                        if target == 0 and tail_total_chars >= runaway_chars:
                            # Runaway fallback: tighten kept tail to 4 msgs and accept >= min_meaningful_mid
                            # compacted chars so a huge runaway loop never falls back to partial prefix churn.
                            for kt in (eff_keep_tail, 4):
                                if (n - prev_k) < kt + 4:
                                    continue
                                for idx in range(n - kt, prev_k + 3, -1):
                                    seg_chars = _span_wire_chars(prev_k, idx)
                                    if seg_chars < min_meaningful_mid:
                                        break
                                    if _is_mid_split(idx, require_prefix_balanced=True):
                                        target = idx
                                        used_runaway_relaxed = True
                                        break
                                if target > 0:
                                    break

                if target == 0 and (
                    tail_total_chars >= runaway_chars
                    or (
                        (active_len >= 12 or trailing_fresh_user)
                        and (n - prev_k) >= compact_min_messages
                        and tail_total_chars >= compact_min_chars
                    )
                ):
                    # Ancient cancelled/orphaned tool call in earlier history must not brick epoch compaction
                    # when the kept tail [idx:] is completely balanced and no recent turn before idx is unfinished.
                    def _prefix_only_ancient_unbalanced(idx: int) -> bool:
                        max_pos = prefix_ancient_max_pos[idx]
                        if max_pos < 0 or max_pos > idx - 5:
                            return False
                        if idx <= max_unmatched_fc_pos or idx <= max_orphan_fr_pos:
                            return False
                        return _all_tool_calls_balanced(contents[idx:])

                    if (
                        (compact_keep_recent_turns == 0 and best is not None)
                        or active_len >= 12
                        or tail_total_chars >= runaway_chars
                        or trailing_fresh_user
                    ):
                        bound_start = n - 1 if trailing_fresh_user else n - 2
                        fallback_bounds: list[int] = []
                        for idx in range(bound_start, prev_k + 3, -1):
                            if (
                                is_fresh_user_text_turn(contents[idx])
                                and isinstance(contents[idx - 1], dict)
                                and contents[idx - 1].get("role") == "model"
                                and any(
                                    isinstance(p, dict)
                                    and not p.get("thought")
                                    and isinstance(p.get("text"), str)
                                    and p["text"].strip()
                                    for p in (contents[idx - 1].get("parts") or ())
                                )
                                and not any(
                                    isinstance(p, dict) and ("functionCall" in p or "functionResponse" in p)
                                    for p in (contents[idx - 1].get("parts") or ())
                                )
                                and _prefix_only_ancient_unbalanced(idx)
                            ):
                                fallback_bounds.append(idx)
                                if len(fallback_bounds) >= max_cands:
                                    break
                        if fallback_bounds:
                            cands = (
                                [fallback_bounds[0]]
                                if compact_keep_recent_turns <= 0
                                else list(reversed(fallback_bounds[: min(len(fallback_bounds), compact_keep_recent_turns)]))
                            )
                            for cand in cands:
                                seg_chars = _span_wire_chars(prev_k, cand)
                                if _compact_gate(cand - prev_k, seg_chars):
                                    if _span_wire_chars(cand, n) < runaway_chars:
                                        target = cand
                                        break
                                    runaway_fallback_cand = cand
                    if target == 0 and (active_len >= 12 or tail_total_chars >= runaway_chars) and (n - prev_k) >= 8:
                        min_meaningful_mid = max(compact_summary_budget * 2, min(60_000, compact_min_chars))
                        for idx in range(n - 4, prev_k + 3, -1):
                            seg_chars = _span_wire_chars(prev_k, idx)
                            gate_ok = _compact_gate(idx - prev_k, seg_chars, min_meaningful=min_meaningful_mid)
                            if not gate_ok and not (tail_total_chars >= runaway_chars and seg_chars >= min_meaningful_mid):
                                break
                            m_at = contents[idx]
                            m_prev = contents[idx - 1]
                            if (
                                isinstance(m_at, dict)
                                and m_at.get("role") == "model"
                                and not _has_function_response(m_at)
                                and isinstance(m_prev, dict)
                                and (m_prev.get("role") == "user" or _has_function_response(m_prev))
                                and _prefix_only_ancient_unbalanced(idx)
                            ):
                                target = idx
                                if tail_total_chars >= runaway_chars and not gate_ok:
                                    used_runaway_relaxed = True
                                break
        if target == 0 and verify_triggered and verify_info is not None:
            v_call_idx = int(verify_info["call_idx"])
            v_upper = min(n - 2, v_call_idx)
            for idx in range(v_upper, prev_k + 2, -1):
                if _is_complete_boundary_at(contents, idx, prefix_balanced):
                    seg_chars = _span_wire_chars(prev_k, idx)
                    if _compact_gate(idx - prev_k, seg_chars):
                        target = idx
                        break
            if target == 0:
                for idx in range(v_upper, prev_k + 2, -1):
                    if not prefix_balanced[idx]:
                        continue
                    m_at = contents[idx]
                    m_prev = contents[idx - 1]
                    if (
                        isinstance(m_at, dict)
                        and m_at.get("role") == "model"
                        and not _has_function_response(m_at)
                        and isinstance(m_prev, dict)
                        and (m_prev.get("role") == "user" or _has_function_response(m_prev))
                    ):
                        seg_chars = _span_wire_chars(prev_k, idx)
                        if _compact_gate(idx - prev_k, seg_chars):
                            target = idx
                            break
        if target == 0 and (runaway_cand > 0 or runaway_fallback_cand > 0):
            target = runaway_cand or runaway_fallback_cand
        snapped_to_speculative = False
        if target > 0 and speculative_boundary_hashes:
            spec_min_msgs = max(6, int(eff_min_messages * 0.40))
            spec_min_chars = max(min_meaningful_delta, int(eff_min_chars * 0.30))
            if (target - prev_k) > spec_min_msgs and hashes[target - 1] not in speculative_boundary_hashes:
                for cand in range(target - 1, prev_k + spec_min_msgs - 1, -1):
                    if hashes[cand - 1] in speculative_boundary_hashes and _is_complete_boundary_at(
                        contents, cand, prefix_balanced
                    ):
                        if _span_wire_chars(prev_k, cand) >= spec_min_chars and _span_wire_chars(cand, n) < runaway_chars:
                            target = cand
                            snapped_to_speculative = True
                            break
        if target > 0:
            should_compact = snapped_to_speculative
            if not should_compact:
                if best is None:
                    delta_chars = _span_wire_chars(0, target)
                    if _compact_gate(target, delta_chars) or (
                        used_runaway_relaxed and tail_total_chars >= runaway_chars
                    ):
                        should_compact = True
                else:
                    if target > prev_k:
                        delta_chars = _span_wire_chars(prev_k, target)
                        if _compact_gate(target - prev_k, delta_chars) or (
                            used_runaway_relaxed and tail_total_chars >= runaway_chars
                        ):
                            should_compact = True

            if should_compact:
                single_user = isinstance(contents[target], dict) and contents[target].get("role") == "model"
                prior_summary = _extract_compact_body(list(best["messages"])) if best is not None else ""
                prev_chain_depth = extract_compact_chain_depth(list(best["messages"])) if best is not None else 0
                next_chain_depth = prev_chain_depth + 1
                delta_start = int(best["len"]) if (best is not None and prior_summary) else 0
                segment = contents[delta_start:target]
                raw_segment = contents[:target]
                pair, cstats = build_compaction_pair(
                    segment,
                    budget=compact_summary_budget,
                    single_user_message=single_user,
                    prior_summary=prior_summary or None,
                    raw_segment=raw_segment,
                    prune_idle_skills=prune_idle_skills,
                    chain_depth=next_chain_depth,
                )
                raw_total = int(cstats["raw_chars"])
                out_pair = int(cstats["out_chars"])
                prev_raw = int(best.get("raw_chars", 0)) if best is not None else 0
                prev_out = int(best.get("out_chars", 0)) if best is not None else 0
                raw_delta = max(0, raw_total - prev_raw) if best is not None else raw_total
                out_delta = max(0, out_pair - prev_out) if best is not None else out_pair
                enforce_break_even = (
                    not used_runaway_relaxed
                    and float(compact_min_savings_ratio) > 0.0
                    and eff_min_chars >= 20_000
                )
                net_saved_delta = raw_delta - out_delta
                break_even_ok = (
                    not enforce_break_even
                    or (
                        raw_delta > out_delta
                        and net_saved_delta >= int(out_delta * max(1.0, float(compact_min_savings_ratio)))
                    )
                )
                if break_even_ok:
                    epoch_key = _epoch_cache_key(hashes[target - 1], model, context_config_hash)
                    self.compact_store.put(
                        epoch_key,
                        target,
                        pair,
                        raw_chars=raw_total,
                        out_chars=out_pair,
                        created_at=eff_now,
                    )
                    if session_key:
                        self._tail_session_epoch_ts[session_key] = eff_now
                        self._tail_session_epoch_ts.move_to_end(session_key)
                        while len(self._tail_session_epoch_ts) > 128:
                            self._tail_session_epoch_ts.popitem(last=False)
                    suffix_compact_min_chars = (
                        compact_min_chars if defer_compact_min_chars is None else defer_compact_min_chars
                    )
                    out_contents, sres = self._apply_suffix_prefix(
                        pair,
                        list(contents[target:]),
                        epoch_key=epoch_key,
                        compact_min_chars=suffix_compact_min_chars,
                        drop_old_thoughts=drop_old_thoughts,
                        base_prefix_chars=base_prefix_chars,
                    )
                    tail_start = len(pair) + int(sres["boundary"])
                    tail_anchor = f"epoch:{epoch_key}:{sres['boundary']}"
                    tail_out, tail_rewritten, tail_raw, tail_out_chars, th_rewritten, th_saved = (
                        self._apply_tail_transforms(
                            out_contents,
                            start=tail_start,
                            session_key=session_key,
                            tail_anchor=tail_anchor,
                            drop_old_thoughts=drop_old_thoughts,
                            prune_idle_skills=prune_idle_skills,
                        )
                    )
                    return {
                        "contents": tail_out,
                        "messages": n,
                        "boundary": target + int(sres["boundary"]),
                        "compact_boundary": target,
                        "compact_delta_start": delta_start,
                        "compact_prior_summary": prior_summary,
                        "compact_chain_depth": next_chain_depth,
                        "compact_epoch_key": epoch_key,
                        "compact_pair_len": len(pair),
                        "compacted": True,
                        "compact_fresh": best is None,
                        "compact_extended": best is not None,
                        "verify_compacted": bool(
                            verify_triggered and verify_info is not None and target <= int(verify_info["call_idx"])
                        ),
                        "compact_raw_chars": raw_total,
                        "compact_out_chars": out_pair,
                        "compact_prev_out": prev_out,
                        "suffix_out_chars": int(sres["out_chars"]),
                        "suffix_saved_chars": int(sres["saved"]),
                        "fresh": best is None,
                        "extended": best is not None,
                        "raw_chars": raw_delta + int(sres["raw_chars"]),
                        "out_chars": out_delta + int(sres["out_chars"]),
                        "prefix_saved_chars": max(0, raw_total - out_pair) + int(sres["saved"]),
                        "tail_rewritten": tail_rewritten,
                        "tail_raw_chars": tail_raw,
                        "tail_out_chars": tail_out_chars,
                        "thoughts_dropped": th_rewritten,
                        "thoughts_dropped_chars": th_saved,
                    }

        if best is None:
            return None

        k = int(best["len"])
        pair = list(best["messages"])
        if k < n and isinstance(contents[k], dict) and contents[k].get("role") == "model" and len(pair) > 1:
            pair = pair[:1]
        epoch_key = str(best.get("hash") or _epoch_cache_key(hashes[k - 1], model, context_config_hash))
        suffix_compact_min_chars = (
            compact_min_chars if defer_compact_min_chars is None else defer_compact_min_chars
        )
        out_contents, sres = self._apply_suffix_prefix(
            pair,
            list(contents[k:]),
            epoch_key=epoch_key,
            compact_min_chars=suffix_compact_min_chars,
            drop_old_thoughts=drop_old_thoughts,
            base_prefix_chars=base_prefix_chars,
        )
        tail_start = len(pair) + int(sres["boundary"])
        tail_anchor = f"epoch:{epoch_key}:{sres['boundary']}"
        tail_out, tail_rewritten, tail_raw, tail_out_chars, th_rewritten, th_saved = self._apply_tail_transforms(
            out_contents,
            start=tail_start,
            session_key=session_key,
            tail_anchor=tail_anchor,
            drop_old_thoughts=drop_old_thoughts,
            prune_idle_skills=False,
        )
        saved = max(0, int(best.get("raw_chars", 0)) - int(best.get("out_chars", 0)))
        res: dict[str, Any] = {
            "contents": tail_out,
            "messages": n,
            "boundary": k + int(sres["boundary"]),
            "compact_boundary": k,
            "compacted": True,
            "compact_fresh": False,
            "compact_extended": False,
            "compact_raw_chars": 0,
            "compact_out_chars": 0,
            "fresh": bool(sres["fresh"]),
            "extended": bool(sres["extended"]),
            "raw_chars": int(sres["raw_chars"]),
            "out_chars": int(sres["out_chars"]),
            "prefix_saved_chars": saved + int(sres["saved"]),
        }
        if tail_rewritten:
            res["tail_rewritten"] = True
            res["tail_raw_chars"] = tail_raw
            res["tail_out_chars"] = tail_out_chars
        if th_rewritten:
            res["thoughts_dropped"] = True
            res["thoughts_dropped_chars"] = th_saved
        return res

    def find_speculative_compact_plan(
        self,
        contents: list[Any],
        *,
        model: str = "",
        context_config_hash: str = "",
        compact_min_messages: int = DEFAULT_COMPACT_MIN_MESSAGES,
        compact_min_chars: int = DEFAULT_COMPACT_MIN_CHARS,
        compact_summary_budget: int = DEFAULT_COMPACT_SUMMARY_BUDGET,
        compact_keep_recent_turns: int = DEFAULT_COMPACT_KEEP_RECENT_TURNS,
        ratio: float = 0.80,
    ) -> dict[str, Any] | None:
        """Identify a stable pre-compaction boundary when the tail nears ``ratio`` of compact thresholds."""
        if self.compact_store is None or len(contents) < 8:
            return None
        n = len(contents)
        hashes = prefix_hashes(contents)
        best = self._find_best_compact_epoch(hashes, n, model, context_config_hash)
        prev_k = int(best["len"]) if best is not None else 0
        tail_chars = sum(len(_dumps(m)) for m in contents[prev_k:])
        eff_ratio = max(0.50, min(0.95, float(ratio)))
        min_chars_trigger = max(compact_summary_budget * 4, int(compact_min_chars * eff_ratio))
        min_msgs_trigger = max(8, int(compact_min_messages * eff_ratio))
        if tail_chars < min_chars_trigger:
            return None
        prefix_balanced, _, _, _ = _compute_prefix_call_balance(contents)
        target = _find_compaction_target(
            contents,
            compact_keep_recent_turns,
            prefix_balanced=prefix_balanced,
        )
        if target <= prev_k:
            trailing_fresh = is_fresh_user_text_turn(contents[-1])
            bound_start = n - 1 if trailing_fresh else n - 2
            max_cands = max(1, compact_keep_recent_turns)
            valid_bounds: list[int] = []
            for idx in range(bound_start, prev_k, -1):
                if _is_complete_boundary_at(contents, idx, prefix_balanced):
                    valid_bounds.append(idx)
                    if len(valid_bounds) >= max_cands:
                        break
            if valid_bounds:
                target = valid_bounds[-1]
        if target <= prev_k:
            return None
        span_chars = sum(len(_dumps(m)) for m in contents[prev_k:target])
        if (target - prev_k) < max(6, min_msgs_trigger // 2) or span_chars < max(
            compact_summary_budget * 4, int(min_chars_trigger * 0.65)
        ):
            return None
        prior_summary = _extract_compact_body(list(best["messages"])) if best is not None else ""
        prev_chain_depth = extract_compact_chain_depth(list(best["messages"])) if best is not None else 0
        delta_start = int(best["len"]) if (best is not None and prior_summary) else 0
        single_user = isinstance(contents[target], dict) and contents[target].get("role") == "model"
        return {
            "epoch_key": _epoch_cache_key(hashes[target - 1], model, context_config_hash),
            "target": target,
            "raw_prefix_hash": hashes[target - 1],
            "delta_start": delta_start,
            "prior_summary": prior_summary or None,
            "single_user_message": single_user,
            "chain_depth": prev_chain_depth + 1,
            "tail_chars": tail_chars,
            "span_chars": span_chars,
            "messages": n,
        }

    def apply(
        self,
        contents: list[Any],
        *,
        auto_compact: bool = False,
        model: str = "",
        context_config_hash: str = "",
        compact_min_messages: int = DEFAULT_COMPACT_MIN_MESSAGES,
        compact_min_chars: int = DEFAULT_COMPACT_MIN_CHARS,
        compact_summary_budget: int = DEFAULT_COMPACT_SUMMARY_BUDGET,
        compact_keep_recent_turns: int = DEFAULT_COMPACT_KEEP_RECENT_TURNS,
        drop_old_thoughts: bool | None = None,
        base_prefix_chars: int = 0,
        idle_seconds: float | None = None,
        idle_compact_ttl_sec: float = 0.0,
        idle_compact_min_chars: int = 80_000,
        idle_compact_min_messages: int = 16,
        restart_compact: bool = False,
        prune_idle_skills: bool = True,
        verify_compact: bool = True,
        verify_compact_min_chars: int = 100_000,
        verify_compact_min_messages: int = 12,
        verify_compact_cooldown_sec: int = 180,
        compact_min_savings_ratio: float = 3.0,
        speculative_boundary_hashes: set[str] | None = None,
        session_key: str = "",
        now_ts: float | None = None,
        cold_prefix_recompact: bool = True,
        cold_prefix_ttl_sec: float = DEFAULT_COLD_PREFIX_TTL_SEC,
        prior_cached_tokens: int | None = None,
        prior_input_tokens: int = 0,
        system_instruction: Any = None,
    ) -> dict[str, Any]:
        """Rewrite the frozen prefix and newly visible noisy tool responses."""
        defer_prefix = False
        shared_hashes: list[str] | None = None
        cold_recompact_stats: dict[str, int] = {"matured_reads": 0, "folded_outputs": 0, "chars_saved": 0}
        idle_triggered = (
            idle_seconds is not None
            and idle_compact_ttl_sec > 0
            and idle_seconds >= idle_compact_ttl_sec
        )
        eager_compact_triggered = bool(idle_triggered or restart_compact)
        eff_compact_min_chars = (
            min(compact_min_chars, max(20_000, int(idle_compact_min_chars)))
            if eager_compact_triggered
            else compact_min_chars
        )
        eff_compact_min_messages = (
            min(compact_min_messages, max(4, int(idle_compact_min_messages)))
            if eager_compact_triggered
            else compact_min_messages
        )
        if auto_compact:
            if self.compact_store is not None and 0 < len(contents) < 3:
                intra_res = self._apply_intra_message_compaction(
                    contents,
                    model=model,
                    context_config_hash=context_config_hash,
                    compact_min_messages=eff_compact_min_messages,
                    compact_min_chars=eff_compact_min_chars,
                    compact_summary_budget=compact_summary_budget,
                    compact_keep_recent_turns=compact_keep_recent_turns,
                    drop_old_thoughts=drop_old_thoughts,
                )
                if intra_res is not None:
                    is_new_intra = bool(intra_res.get("compact_fresh") or intra_res.get("compact_extended"))
                    intra_res["idle_compacted"] = bool(idle_triggered and is_new_intra)
                    intra_res["restart_compacted"] = bool(
                        restart_compact and not idle_triggered and is_new_intra
                    )
                    return intra_res
            if self.compact_store is not None and len(contents) >= 3:
                shared_hashes = prefix_hashes(contents)
            compacted_res = self._apply_epoch_compaction(
                contents,
                model=model,
                context_config_hash=context_config_hash,
                compact_min_messages=eff_compact_min_messages,
                compact_min_chars=eff_compact_min_chars,
                compact_summary_budget=compact_summary_budget,
                compact_keep_recent_turns=compact_keep_recent_turns,
                hashes=shared_hashes,
                drop_old_thoughts=drop_old_thoughts,
                base_prefix_chars=base_prefix_chars,
                prune_idle_skills=prune_idle_skills,
                defer_compact_min_chars=compact_min_chars,
                verify_compact=verify_compact,
                verify_compact_min_chars=verify_compact_min_chars,
                verify_compact_min_messages=verify_compact_min_messages,
                verify_compact_cooldown_sec=verify_compact_cooldown_sec,
                compact_min_savings_ratio=compact_min_savings_ratio,
                speculative_boundary_hashes=speculative_boundary_hashes,
                session_key=session_key,
                now_ts=now_ts,
            )
            if compacted_res is not None:
                is_new_compact = bool(compacted_res.get("compact_fresh") or compacted_res.get("compact_extended"))
                compacted_res["idle_compacted"] = bool(idle_triggered and is_new_compact)
                compacted_res["restart_compacted"] = bool(
                    restart_compact and not idle_triggered and is_new_compact
                )
                return compacted_res
            eff_drop = self.drop_old_thoughts if drop_old_thoughts is None else bool(drop_old_thoughts)
            prefix_defer_chars = (
                max(compact_min_chars * 2, 320_000)
                if compact_min_chars <= DEFAULT_COMPACT_MIN_CHARS
                else min(compact_min_chars * 2, 320_000)
            )
            best_prefix = (
                self._find_best(shared_hashes, len(contents))
                if shared_hashes is not None
                else None
            )
            has_frozen = best_prefix is not None and int(best_prefix.get("len", 0)) >= 3
            # When auto_compact is active with standard thresholds (<= 420k), do not freeze a
            # brand-new partial prefix via _apply_prefix before epoch compaction runs (prevents
            # double prefix-cache busts). High-threshold (> 420k) sessions keep the 320k safety valve.
            if not has_frozen and (
                compact_min_chars <= DEFAULT_COMPACT_MIN_CHARS
                or _rewritable_chars(contents, drop_old_thoughts=eff_drop) < prefix_defer_chars
            ):
                defer_prefix = True

        if (
            cold_prefix_recompact
            and len(contents) >= 8
            and is_cold_prefix(
                idle_seconds=idle_seconds,
                ttl_sec=cold_prefix_ttl_sec,
                prior_cached_tokens=prior_cached_tokens,
                prior_input_tokens=prior_input_tokens,
            )
        ):
            contents, cold_recompact_stats = cold_recompact_prefix(contents)
            if cold_recompact_stats["chars_saved"] > 0:
                shared_hashes = None

        if defer_prefix:
            result = {
                "contents": contents,
                "messages": len(contents),
                "boundary": 0,
                "extended": False,
                "fresh": False,
                "raw_chars": 0,
                "out_chars": 0,
                "prefix_saved_chars": 0,
                "skipped": True,
            }
        else:
            result = self._apply_prefix(
                contents,
                hashes=shared_hashes,
                drop_old_thoughts=drop_old_thoughts,
                base_prefix_chars=base_prefix_chars,
            )
        result.setdefault("compacted", False)
        result.setdefault("compact_boundary", 0)
        result.setdefault("compact_raw_chars", 0)
        result.setdefault("compact_out_chars", 0)
        if len(contents) < 3:
            # Old persisted part-level entries may already have condensed the
            # newest result. Restore it without mutating the frozen entry.
            if contents and isinstance(contents[-1], dict):
                raw_parts = contents[-1].get("parts")
                out_msg = result["contents"][-1]
                out_parts = out_msg.get("parts") if isinstance(out_msg, dict) else None
                if isinstance(raw_parts, list) and isinstance(out_parts, list):
                    response_idx = next(
                        (i for i in range(len(raw_parts) - 1, -1, -1)
                         if isinstance(raw_parts[i], dict) and "functionResponse" in raw_parts[i]),
                        None,
                    )
                    if response_idx is not None and response_idx < len(out_parts):
                        if out_parts[response_idx] != raw_parts[response_idx]:
                            new_parts = list(out_parts)
                            new_parts[response_idx] = raw_parts[response_idx]
                            out_contents = list(result["contents"])
                            out_contents[-1] = {**out_msg, "parts": new_parts}
                            result["contents"] = out_contents
                            result["legacy_latest_restored"] = True
                            result["raw_chars"] = 0
                            result["out_chars"] = 0
                            result["prefix_saved_chars"] = 0
            part_start = int(result.get("parts_tail_start", 0))
            if part_start == 0 and int(result.get("boundary", 0)) > 0 and contents and isinstance(contents[-1], dict):
                raw_len = len(contents[-1].get("parts") or [])
                out_len = len((result["contents"][-1] or {}).get("parts") or []) if isinstance(result["contents"][-1], dict) else 0
                b = int(result["boundary"])
                if b >= raw_len:
                    part_start = out_len
                else:
                    part_start = max(0, out_len - (raw_len - b))
            tail_anchor = (
                f"prefix:{shared_hashes[int(result['boundary']) - 1][:16]}"
                if (shared_hashes is not None and int(result.get("boundary", 0)) > 0)
                else "root"
            )
            out_contents, pre_rewritten, pre_raw, pre_out = self._apply_parts_tail_presend_and_dedup(
                result["contents"],
                part_start=part_start,
                protect_latest_response=True,
                session_key=session_key,
                tail_anchor=tail_anchor,
            )
            if out_contents is not result["contents"]:
                result["contents"] = out_contents
                result.pop("skipped", None)
            if pre_rewritten:
                result["tail_rewritten"] = True
                result["tail_raw_chars"] = int(result.get("tail_raw_chars", 0)) + pre_raw
                result["tail_out_chars"] = int(result.get("tail_out_chars", 0)) + pre_out
            return result

        start = max(0, min(len(contents), int(result["boundary"])))
        rewritten = result["contents"]
        tail_anchor = (
            f"prefix:{shared_hashes[start - 1][:16]}"
            if (shared_hashes is not None and start > 0 and start <= len(shared_hashes))
            else f"prefix_b:{start}"
        )
        out_contents, tail_rewritten, raw_chars, out_chars, th_rewritten, th_saved = self._apply_tail_transforms(
            rewritten,
            start=start,
            session_key=session_key,
            tail_anchor=tail_anchor,
            drop_old_thoughts=drop_old_thoughts,
            prune_idle_skills=False,
        )
        if out_contents is not rewritten:
            result["contents"] = out_contents
            result.pop("skipped", None)
        if tail_rewritten:
            result["tail_rewritten"] = True
            result["tail_raw_chars"] = raw_chars
            result["tail_out_chars"] = out_chars
            if th_rewritten:
                result["thoughts_dropped"] = True
                result["thoughts_dropped_chars"] = th_saved
        if cold_recompact_stats["chars_saved"] > 0:
            result["cold_recompacted"] = True
            result["cold_recompact_stats"] = cold_recompact_stats
            result.pop("skipped", None)
        else:
            result.setdefault("cold_recompacted", False)
        _vol_findings = detect_volatile_prefix(
            result["contents"],
            system_instruction=system_instruction,
            freeze_until=start if start > 0 else max(0, len(result["contents"]) - 1),
        )
        result["volatile_prefix_count"] = len(_vol_findings)
        if _vol_findings:
            result["volatile_prefix_kinds"] = sorted({f.kind for f in _vol_findings})
        return result

    def _apply_prefix(
        self,
        contents: list[Any],
        *,
        hashes: list[str] | None = None,
        drop_old_thoughts: bool | None = None,
        base_prefix_chars: int = 0,
    ) -> dict[str, Any]:
        """Rewrite history; return {'contents': [...], stats...}.

        The rewritten prefix is byte-stable across calls as the history grows,
        and also triggers dynamically when payload size exceeds ``min_chars``
        even if ``len(contents) < min_messages``.
        """
        n = len(contents)
        stats: dict[str, Any] = {
            "messages": n,
            "boundary": 0,
            "extended": False,
            "fresh": False,
            "raw_chars": 0,
            "out_chars": 0,
            "prefix_saved_chars": 0,
        }
        if n == 0:
            stats["skipped"] = True
            return {"contents": contents, **stats}

        eff_drop = self.drop_old_thoughts if drop_old_thoughts is None else bool(drop_old_thoughts)
        size_triggered = False
        total_chars = 0
        if n < self.min_messages:
            total_chars = _rewritable_chars(contents, drop_old_thoughts=eff_drop)
            if total_chars < self.min_chars:
                stats["skipped"] = True
                return {"contents": contents, **stats}
            size_triggered = True

        # Frozen parts-level condensation when there are very few messages (n=1 or n=2)
        if size_triggered and n < 3:
            if n == 1:
                new_msg, pstats = self._apply_parts_frozen(
                    contents[0], protect_latest_response=True, drop_old_thoughts=drop_old_thoughts
                )
                out_contents = [new_msg]
                if not pstats["fresh"] and not pstats["extended"] and pstats["boundary"] == 0:
                    stats["skipped"] = True
                    return {"contents": contents, **stats}
                stats.update(pstats)
                return {"contents": out_contents, **stats}

            # n == 2: freeze message 0 via message-level hash + freeze message 1 parts prefix
            m0_hashes = prefix_hashes(contents[:1])
            best0 = self._find_best(m0_hashes, 1, contents=contents)
            raw0 = out0 = 0
            saved0 = 0
            p_raw0 = p_out0 = 0
            fresh0 = False
            if best0 is None:
                head0, raw0, out0 = self._rewrite(contents[:1], drop_old_thoughts=drop_old_thoughts)
                if out0 < raw0:
                    self.store.put(m0_hashes[0], 1, head0, raw_chars=raw0, out_chars=out0)
                    fresh0 = True
                else:
                    head0 = contents[:1]
                    raw0 = out0 = 0
            else:
                head0 = best0["messages"]
                p_raw0 = int(best0.get("raw_chars", 0))
                p_out0 = int(best0.get("out_chars", 0))
                saved0 = max(0, p_raw0 - p_out0)

            new_m1, pstats = self._apply_parts_frozen(
                contents[1], protect_latest_response=True, drop_old_thoughts=drop_old_thoughts
            )
            if not fresh0 and saved0 == 0 and not pstats["fresh"] and not pstats["extended"] and pstats["boundary"] == 0:
                stats["skipped"] = True
                return {"contents": contents, **stats}
            stats.update(
                boundary=max(1 if (fresh0 or saved0 > 0) else 0, int(pstats["boundary"])),
                fresh=fresh0 or pstats["fresh"],
                extended=pstats["extended"],
                raw_chars=raw0 + pstats["raw_chars"],
                out_chars=out0 + pstats["out_chars"],
                prefix_saved_chars=saved0 + pstats["prefix_saved_chars"],
                prefix_raw_chars=p_raw0 + int(pstats.get("prefix_raw_chars", 0)),
                prefix_out_chars=p_out0 + int(pstats.get("prefix_out_chars", 0)),
            )
            return {"contents": head0 + [new_m1], **stats}

        if hashes is None:
            hashes = prefix_hashes(contents)
        effective_tail = min(self.tail_keep, max(2, n // 3)) if size_triggered else self.tail_keep
        target = max(0, n - effective_tail)
        if target == 0:
            stats["skipped"] = True
            return {"contents": contents, **stats}

        # Longest stored rewrite whose key equals the chain hash of this
        # history's prefix of the same length (content-anchored match).
        best = self._find_best(hashes, n, contents=contents)

        if best is None:
            rewritten, raw, out = self._rewrite(
                contents[:target], drop_old_thoughts=drop_old_thoughts, total_messages=n
            )
            saved = raw - out
            required_fresh = self.min_rewrite_savings_chars
            if base_prefix_chars > 0 and self.min_rewrite_savings_chars > 0:
                tail_chars = sum(len(_dumps(m)) for m in contents[target:])
                bust_out_chars = base_prefix_chars + out + tail_chars
                required_fresh = max(required_fresh, int(bust_out_chars * self.rewrite_bust_ratio))
            if saved <= 0 or (required_fresh > 0 and saved < required_fresh):
                stats["skipped"] = True
                return {"contents": contents, **stats}
            self.store.put(hashes[target - 1], target, rewritten, raw_chars=raw, out_chars=out)
            stats.update(
                boundary=target,
                fresh=True,
                raw_chars=raw,
                out_chars=out,
                vault_archived_count=self._last_vault_archived,
                vault_saved_chars=self._last_vault_saved,
            )
            return {"contents": rewritten + contents[target:], **stats}

        k = best["len"]
        p_raw = int(best.get("raw_chars", 0))
        p_out = int(best.get("out_chars", 0))
        if k >= target:
            saved = max(0, p_raw - p_out)
            stats.update(
                boundary=k,
                raw_chars=0,
                out_chars=0,
                prefix_saved_chars=saved,
                prefix_raw_chars=p_raw,
                prefix_out_chars=p_out,
            )
            return {"contents": best["messages"] + contents[k:], **stats}

        delta_rewritable = (
            _rewritable_chars(contents[k:target], drop_old_thoughts=eff_drop)
            if (self.extend_min_chars > 0 or self.extend_force_chars > 0)
            else 0
        )
        force_by_size = (
            self.extend_force_chars > 0
            and self.extend_min_chars > 0
            and delta_rewritable >= self.extend_force_chars
        )
        if not force_by_size and (
            (target - k < self.extend_min)
            or (self.extend_min_chars > 0 and delta_rewritable < self.extend_min_chars)
        ):
            # Below extend thresholds: keep frozen boundary (cache stays hot).
            saved = max(0, p_raw - p_out)
            stats.update(
                boundary=k,
                raw_chars=0,
                out_chars=0,
                prefix_saved_chars=saved,
                prefix_raw_chars=p_raw,
                prefix_out_chars=p_out,
            )
            return {"contents": best["messages"] + contents[k:], **stats}

        # Boundary advances only when both message count/char delta and cache-break-even savings clear thresholds.
        seg, raw, out = self._rewrite(
            contents[k:target], msg_offset=k, drop_old_thoughts=drop_old_thoughts, total_messages=n
        )
        seg_saved = raw - out
        prev_out = p_out
        # Gemini invalidates the entire contents cache on any prefix mutation (down to sys+tools),
        # so extending an already-frozen prefix must clear both prev_out (+ base_prefix_chars)
        # and rewrite_bust_ratio * the full uncached re-send cost (base_prefix_chars + prev_out + out + tail).
        tail_chars_ext = sum(len(_dumps(m)) for m in contents[target:]) if self.min_rewrite_savings_chars > 0 else 0
        required_savings = (
            max(
                self.min_rewrite_savings_chars,
                base_prefix_chars + prev_out,
                int((base_prefix_chars + prev_out + out + tail_chars_ext) * self.rewrite_bust_ratio),
            )
            if self.min_rewrite_savings_chars > 0
            else 0
        )
        if seg_saved <= 0 or (required_savings > 0 and seg_saved < required_savings):
            prev_saved = max(0, p_raw - prev_out)
            stats.update(
                boundary=k,
                raw_chars=0,
                out_chars=0,
                prefix_saved_chars=prev_saved,
                prefix_raw_chars=p_raw,
                prefix_out_chars=prev_out,
            )
            return {"contents": best["messages"] + contents[k:], **stats}
        combined = best["messages"] + seg
        total_raw = int(best.get("raw_chars", 0)) + raw
        total_out = int(best.get("out_chars", 0)) + out
        self.store.put(hashes[target - 1], target, combined, raw_chars=total_raw, out_chars=total_out)
        stats.update(
            boundary=target,
            extended=True,
            raw_chars=raw,
            out_chars=out,
            vault_archived_count=self._last_vault_archived,
            vault_saved_chars=self._last_vault_saved,
        )
        return {"contents": combined + contents[target:], **stats}


