"""mitmproxy addon: intercept Gemini generateContent requests and serve a
frozen, summarized history prefix (see frostbyte.mitm_summarizer for the rules).

Run:
    mitmdump -s tools/mitm/frostbyte_mitm_addon.py --set confdir=%LOCALAPPDATA%\frostbyte\mitm
Point Antigravity at the proxy via HTTPS_PROXY / HTTP_PROXY env vars.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from mitmproxy import http

from frostbyte.mitm_summarizer import (
    DEFAULT_CALL_ARG_BUDGET,
    DEFAULT_CALL_ARG_TIER,
    DEFAULT_COMPACT_MIN_CHARS,
    DEFAULT_COMPACT_MIN_MESSAGES,
    DEFAULT_COMPACT_MIN_SIG_CHARS,
    DEFAULT_COMPACT_SUMMARY_BUDGET,
    DEFAULT_EXTEND_FORCE_CHARS,
    DEFAULT_EXTEND_MIN,
    DEFAULT_EXTEND_MIN_CHARS,
    DEFAULT_HELPER_MAX_BYTES,
    DEFAULT_MIN_CHARS,
    DEFAULT_MIN_MESSAGES,
    DEFAULT_MIN_REWRITE_SAVINGS_CHARS,
    DEFAULT_RESPONSE_BUDGET,
    DEFAULT_TAIL_EAGER_MIN_CHARS,
    DEFAULT_TAIL_KEEP,
    FrozenPrefixStore,
    PrefixRewriter,
    build_llm_compaction_pair,
    build_llm_compaction_prompt,
    condense_checkpoint_contents,
    condense_helper_contents,
    measure_contents_breakdown,
    minify_static_context,
)
from frostbyte.mitm_telemetry import (
    SHAPING_CONFIG_FILENAME,
    SSEUsageCollector,
    classify_turn_kind,
    compute_session_key,
    default_shaping_config,
    guard_native_checkpoint_request,
    hash_context_config,
    hash_context_parts,
    inspect_generation_config,
    is_ide_helper_turn,
    load_shaping_config,
    rewrite_native_checkpoint_config,
    shape_generation_config,
    shape_helper_generation_config,
)

TARGET_HOSTS = {
    "generativelanguage.googleapis.com",
    "aiplatform.googleapis.com",
    "cloudcode-pa.googleapis.com",
    "daily-cloudcode-pa.googleapis.com",
    "aicode.googleapis.com",
}
# RPC paths that carry conversation history (Antigravity/CloudCode uses
# v1internal:generateContent / :streamGenerateContent on cloudcode-pa hosts).
CONTENT_PATH_HINTS = ("generatecontent", "sendmessage")
# CloudCode / AICode config endpoints that may carry native checkpointer limits.
CONFIG_PATH_HINTS = ("fetchavailablemodels", "listexperiments", "loadcodeassist", "fetchconfig")


def _data_dir() -> Path:
    local_app = os.environ.get("LOCALAPPDATA")
    base = Path(local_app) / "frostbyte" if local_app else Path.home() / ".local" / "share" / "frostbyte"
    return base / "mitm"


class FrostByteMitmAddon:
    def __init__(self) -> None:
        d = _data_dir()
        self.rewriter = PrefixRewriter(
            FrozenPrefixStore(d / "frozen_prefixes.json"),
            compact_store=FrozenPrefixStore(d / "compact_epochs.json", max_entries=32),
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
            min_rewrite_savings_chars=int(
                os.environ.get("FROSTBYTE_MITM_MIN_REWRITE_SAVINGS_CHARS", DEFAULT_MIN_REWRITE_SAVINGS_CHARS)
            ),
        )
        self.ledger_path = d / "ledger.jsonl"
        self.usage_path = d / "usage.jsonl"
        self._mitm_dir = d
        self.started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        try:
            d.mkdir(parents=True, exist_ok=True)
            (d / "mitm_session.json").write_text(
                json.dumps({"started_at": self.started_at, "pid": os.getpid()}),
                encoding="utf-8",
            )
        except OSError:
            pass
        self._shaping_defaults = default_shaping_config()
        self._shaping_cfg_path = d / SHAPING_CONFIG_FILENAME
        self._shaping_cfg_mtime: float = -1.0
        self._refresh_shaping_config(force=True)
        self._shaping_disabled_reason = ""
        self._compact_disabled_reason = ""
        self._helper_disabled_reason = ""
        self._helper_shaping_disabled_reason = ""
        self._checkpoint_disabled_reason = ""
        self.helper_max_bytes = int(os.environ.get("FROSTBYTE_MITM_HELPER_MAX_BYTES", DEFAULT_HELPER_MAX_BYTES))
        self.helper_thinking_shape = (
            os.environ.get("FROSTBYTE_MITM_HELPER_THINKING", "1").strip().lower() in {"1", "true", "yes", "on"}
        )
        self.checkpoint_condense = (
            os.environ.get("FROSTBYTE_MITM_CHECKPOINT_CONDENSE", "1").strip().lower() in {"1", "true", "yes", "on"}
        )
        self._llm_compact_lock = threading.Lock()
        self._llm_compact_inflight: set[str] = set()
        self._llm_compact_done: set[str] = set()
        self._session_thinking_pins: dict[str, dict] = {}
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
        }

    def _refresh_shaping_config(self, *, force: bool = False) -> None:
        try:
            mtime = self._shaping_cfg_path.stat().st_mtime
        except OSError:
            mtime = -1.0
        if not force and mtime == self._shaping_cfg_mtime:
            return
        self._shaping_cfg_mtime = mtime
        cfg = load_shaping_config(self._mitm_dir, defaults=self._shaping_defaults)
        self.adaptive_thinking = bool(cfg["adaptive_thinking"])
        self.pin_thinking_level = bool(cfg.get("pin_thinking_level", True))
        self.routine_thinking_level = str(cfg["routine_thinking_level"])
        self.routine_thinking_budget = int(cfg["routine_thinking_budget"])
        self.thinking_budget_cap = int(cfg["thinking_budget_cap"])
        self.max_output_tokens_cap = int(cfg["max_output_tokens_cap"])
        self.auto_compact = bool(cfg.get("auto_compact", False))
        self.compactor_priority = str(cfg.get("compactor_priority") or "frostbyte_first")
        self.compact_mode = str(cfg.get("compact_mode") or "deterministic")
        self.compact_llm_model = str(cfg.get("compact_llm_model") or "gemini-3.5-flash-lite")
        self.compact_min_messages = int(cfg.get("compact_min_messages", DEFAULT_COMPACT_MIN_MESSAGES))
        self.compact_min_chars = int(cfg.get("compact_min_chars", DEFAULT_COMPACT_MIN_CHARS))
        self.compact_min_sig_chars = int(cfg.get("compact_min_sig_chars", DEFAULT_COMPACT_MIN_SIG_CHARS))
        self.compact_summary_budget = int(cfg.get("compact_summary_budget", DEFAULT_COMPACT_SUMMARY_BUDGET))
        self.native_checkpoint_max_tokens = int(cfg.get("native_checkpoint_max_tokens", 0))
        self.native_checkpoint_token_threshold = int(cfg.get("native_checkpoint_token_threshold", 0))
        self.native_checkpoint_model = str(cfg.get("native_checkpoint_model", "") or "").strip()

    def _append_jsonl(self, path: Path, entry: dict) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _record(self, entry: dict) -> None:
        self._append_jsonl(self.ledger_path, entry)

    def _record_usage(self, entry: dict) -> None:
        self._append_jsonl(self.usage_path, entry)

    def _record_one_shot_rewrite(
        self,
        flow: http.HTTPFlow,
        *,
        host: str,
        path: str,
        messages: int,
        raw_chars: int,
        out_chars: int,
        context_config_hash: str,
        kind: str,
        model_name: str,
    ) -> None:
        """Record stats, debug line, and ledger entry for one-shot helper/checkpoint condensation."""
        flow.metadata["frostbyte_mitm"] = True
        self.stats["requests"] += 1
        self.stats["rewritten"] += 1
        self.stats["raw_chars"] += raw_chars
        self.stats["out_chars"] += out_chars
        self._debug(flow, f"condensed {kind} ({model_name or '-'}): {raw_chars}->{out_chars} chars")
        self._record({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "host": host,
            "path": path.split("?")[0],
            "messages": messages,
            "boundary": 0,
            "fresh": False,
            "extended": False,
            "raw_chars": raw_chars,
            "out_chars": out_chars,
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
            "helper_condensed": kind == "helper",
            "checkpoint_condensed": kind == "checkpoint",
        })

    def _log_debug(self, msg: str) -> None:
        try:
            dbg = _data_dir() / "debug.jsonl"
            dbg.parent.mkdir(parents=True, exist_ok=True)
            with dbg.open("a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
        except OSError:
            pass

    def _debug(self, flow: http.HTTPFlow, msg: str) -> None:
        self._log_debug(f"{flow.request.method} {flow.request.pretty_host}{flow.request.path.split('?')[0][:60]} :: {msg}")

    def requestheaders(self, flow: http.HTTPFlow) -> None:
        """Log every request host+path for diagnostics (small, append-only)."""
        try:
            seen = _data_dir() / "seen_paths.jsonl"
            seen.parent.mkdir(parents=True, exist_ok=True)
            with seen.open("a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%H:%M:%S')} {flow.request.method} {flow.request.pretty_host}{flow.request.path.split('?')[0]}\n")
        except OSError:
            pass

    def request(self, flow: http.HTTPFlow) -> None:
        host = flow.request.pretty_host
        if host not in TARGET_HOSTS:
            return
        path = flow.request.path
        path_lower = path.lower()
        if any(hint in path_lower for hint in CONFIG_PATH_HINTS):
            self._refresh_shaping_config()
            if self.compactor_priority not in {"frostbyte_only", "off"} and (
                self.native_checkpoint_max_tokens > 0 or self.native_checkpoint_model
            ):
                flow.metadata["frostbyte_cfg_endpoint"] = path.split("?")[0]
            return
        if not any(hint in path_lower for hint in CONTENT_PATH_HINTS):
            return
        ctype = flow.request.headers.get("content-type", "")
        self._debug(flow, f"matched host+path ctype={ctype!r} len={len(flow.request.raw_content)}")
        if "json" not in ctype.lower():
            return
        try:
            body = json.loads(flow.request.get_text())
        except (ValueError, UnicodeDecodeError) as e:
            self._debug(flow, f"json parse failed: {e}")
            return
        if not isinstance(body, dict):
            self._debug(flow, f"body not dict: {type(body)}")
            return
        self._debug(flow, f"body keys: {sorted(body.keys())[:15]}")
        # Antigravity/CloudCode wraps the payload under `request` (per 9router
        # src/mitm: format detection via body.request.contents); Gemini API
        # puts contents at top level. Support both.
        wrapper = body.get("request") if isinstance(body.get("request"), dict) else body
        contents = wrapper.get("contents")
        req_bytes = len(flow.request.raw_content)
        self._debug(flow, f"wrapper={'request' if wrapper is not body else 'top'} contents={type(contents).__name__} n={len(contents) if isinstance(contents, list) else '-'} bytes={req_bytes}")
        if not isinstance(contents, list) or not contents:
            return

        self._refresh_shaping_config()
        gen_cfg_before = inspect_generation_config(wrapper)
        cp_guard = guard_native_checkpoint_request(
            body,
            wrapper,
            contents,
            target_model=self.native_checkpoint_model or self.compact_llm_model,
        )
        model_forced = bool(cp_guard["forced"])
        model_name = str(cp_guard["model"] or body.get("model") or wrapper.get("model") or "")
        is_checkpoint = bool(cp_guard["is_checkpoint"])
        if is_checkpoint:
            if model_forced:
                self._debug(
                    flow,
                    f"NATIVE-CHECKPOINT-GUARD forced model {cp_guard['orig_model']!r} -> {model_name!r}",
                )
            else:
                self._debug(flow, f"NATIVE-CHECKPOINT-CALL model={model_name or '-'!r} (ok)")
        is_helper = (not is_checkpoint) and is_ide_helper_turn(
            len(contents), model_name, gen_cfg_before["thinking_level"]
        )
        session_key = "" if (is_helper or is_checkpoint) else compute_session_key(wrapper, contents, model=model_name)
        self._debug(
            flow,
            f"model={model_name or '-'} helper={is_helper} gen_cfg keys={gen_cfg_before['keys']} "
            f"tb={gen_cfg_before['thinking_budget']} tl={gen_cfg_before['thinking_level']} "
            f"maxOut={gen_cfg_before['max_output_tokens']}",
        )
        if is_helper:
            if self.helper_thinking_shape and not self._helper_shaping_disabled_reason:
                shaping = shape_helper_generation_config(wrapper)
                if shaping["shaped"]:
                    self._debug(flow, f"helper budget shaped ({model_name or '-'}): {shaping['reason']}")
            else:
                shaping = {
                    "shaped": False,
                    "turn_kind": "helper",
                    "reason": self._helper_shaping_disabled_reason,
                    "thinking_budget": gen_cfg_before["thinking_budget"],
                    "thinking_level": gen_cfg_before["thinking_level"],
                    "max_output_tokens": gen_cfg_before["max_output_tokens"],
                }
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
                adaptive_thinking=self.adaptive_thinking,
                routine_thinking_budget=self.routine_thinking_budget,
                routine_thinking_level=self.routine_thinking_level,
                thinking_budget_cap=self.thinking_budget_cap,
                max_output_tokens_cap=self.max_output_tokens_cap,
                session_key=session_key,
                session_pins=self._session_thinking_pins,
                pin_thinking_level=self.pin_thinking_level,
            )
            if shaping["shaped"]:
                self._debug(flow, f"budget shaped ({shaping['turn_kind']}): {shaping['reason']}")

        static_min = (
            minify_static_context(wrapper)
            if not self._shaping_disabled_reason
            else {"minified": False, "tools_saved_chars": 0, "sys_saved_chars": 0}
        )
        if static_min["minified"]:
            self._debug(
                flow,
                f"minified static context (tools=-{static_min['tools_saved_chars']}c, sys=-{static_min['sys_saved_chars']}c)",
            )
        context_config_hash = hash_context_config(wrapper)
        context_parts = hash_context_parts(wrapper)
        cache_events = {"prefix_advanced": False, "tail_rewritten": False, "compact_new_epoch": False}
        compacted_applied = False
        compact_boundary = 0
        breakdown = (
            measure_contents_breakdown(contents)
            if not is_helper
            else {"thought_signature_chars": 0, "thought_signature_count": 0, "thought_text_chars": 0}
        )

        helper_condensed = False
        checkpoint_condensed = False
        if is_helper:
            rewritten_applied = False
            if self.helper_max_bytes > 0 and not self._helper_disabled_reason:
                new_contents, h_raw, h_out = condense_helper_contents(
                    contents, max_bytes=self.helper_max_bytes
                )
                if h_raw > h_out:
                    wrapper["contents"] = new_contents
                    rewritten_applied = True
                    helper_condensed = True
                    self._record_one_shot_rewrite(
                        flow,
                        host=host,
                        path=path,
                        messages=len(contents),
                        raw_chars=h_raw,
                        out_chars=h_out,
                        context_config_hash=context_config_hash,
                        kind="helper",
                        model_name=model_name,
                    )
            if not rewritten_applied:
                self._debug(flow, f"skipped (ide helper, n={len(contents)}, bytes={req_bytes})")
        elif is_checkpoint:
            rewritten_applied = False
            if self.checkpoint_condense and not self._checkpoint_disabled_reason:
                new_contents, c_raw, c_out = condense_checkpoint_contents(contents)
                if c_raw > c_out:
                    wrapper["contents"] = new_contents
                    rewritten_applied = True
                    checkpoint_condensed = True
                    self._record_one_shot_rewrite(
                        flow,
                        host=host,
                        path=path,
                        messages=len(contents),
                        raw_chars=c_raw,
                        out_chars=c_out,
                        context_config_hash=context_config_hash,
                        kind="checkpoint",
                        model_name=model_name,
                    )
            if not rewritten_applied:
                self._debug(flow, f"skipped (checkpoint, n={len(contents)}, bytes={req_bytes})")
        else:
            priority = self.compactor_priority
            auto_compact_active = (
                bool(self.auto_compact)
                and not self._compact_disabled_reason
                and priority not in {"native_only", "off"}
            )
            eff_min_messages = (
                max(self.compact_min_messages, 120) if priority == "native_first" else self.compact_min_messages
            )
            eff_min_chars = (
                max(self.compact_min_chars, 400_000) if priority == "native_first" else self.compact_min_chars
            )
            eff_min_sig_chars = (
                max(self.compact_min_sig_chars, 120_000)
                if priority == "native_first" and self.compact_min_sig_chars > 0
                else self.compact_min_sig_chars
            )
            result = self.rewriter.apply(
                contents,
                auto_compact=auto_compact_active,
                model=model_name,
                context_config_hash=context_config_hash,
                compact_min_messages=eff_min_messages,
                compact_min_chars=eff_min_chars,
                compact_min_sig_chars=eff_min_sig_chars,
                compact_summary_budget=self.compact_summary_budget,
            )
            rewritten_applied = not result.get("skipped")
            if not rewritten_applied:
                self._debug(flow, f"skipped (n={result.get('messages')}, bytes={req_bytes})")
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
                if result["fresh"] or result["extended"]:
                    self.stats["rewritten"] += 1
                    self.stats["raw_chars"] += raw_chars
                    self.stats["out_chars"] += out_chars
                elif result["boundary"] > 0:
                    self.stats["frozen_hits"] += 1
                    self.stats["frozen_chars_saved"] += prefix_saved_chars
                if compact_fresh or compact_extended:
                    self.stats["compactions"] += 1
                    self.stats["compact_chars_saved"] += max(0, compact_raw_chars - compact_out_chars)
                    self._debug(
                        flow,
                        f"AUTO-COMPACT epoch boundary={compact_boundary} "
                        f"({compact_raw_chars}->{compact_out_chars} chars, "
                        f"sigs={breakdown['thought_signature_chars']}c)",
                    )
                epoch_key = result.get("compact_epoch_key")
                if (
                    isinstance(epoch_key, str)
                    and epoch_key
                    and self.compact_mode == "llm_fallback"
                ):
                    self._schedule_llm_compact(
                        epoch_key=epoch_key,
                        target=compact_boundary,
                        segment=list(contents[:compact_boundary]),
                        upstream_url=flow.request.pretty_url,
                        headers=dict(flow.request.headers),
                        wrapper_template={k: v for k, v in body.items() if k != "request"} if wrapper is not body else None,
                        model=self.compact_llm_model,
                        budget=self.compact_summary_budget,
                    )
                if result.get("tail_rewritten"):
                    self.stats["tail_rewrites"] += 1
                    self.stats["tail_chars_saved"] += result["tail_raw_chars"] - result["tail_out_chars"]

                self._record({
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "host": host,
                    "path": path.split("?")[0],
                    "messages": result["messages"],
                    "boundary": result["boundary"],
                    "fresh": result["fresh"],
                    "extended": result["extended"],
                    "raw_chars": raw_chars,
                    "out_chars": out_chars,
                    "prefix_saved_chars": prefix_saved_chars,
                    "tail_rewritten": bool(result.get("tail_rewritten")),
                    "tail_raw_chars": int(result.get("tail_raw_chars", 0)),
                    "tail_out_chars": int(result.get("tail_out_chars", 0)),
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
                })
                wrapper["contents"] = result["contents"]
                flow.metadata["frostbyte_mitm"] = True
                cache_events = {
                    "prefix_advanced": bool(result["fresh"] or result["extended"]),
                    "tail_rewritten": bool(result.get("tail_rewritten")),
                    "compact_new_epoch": bool(compact_fresh or compact_extended),
                }

        if rewritten_applied or shaping["shaped"] or model_forced or static_min["minified"]:
            flow.request.set_text(json.dumps(body, ensure_ascii=False, separators=(",", ":")))

        flow.metadata["frostbyte_req"] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "host": host,
            "path": path.split("?")[0],
            "model": model_name,
            "session_key": session_key,
            "is_helper": is_helper,
            "is_checkpoint": is_checkpoint,
            "messages": len(contents),
            "req_bytes": req_bytes,
            "turn_kind": "checkpoint" if is_checkpoint else shaping["turn_kind"],
            "budget_shaped": shaping["shaped"],
            "shaping_reason": shaping["reason"],
            "thinking_budget_req": shaping["thinking_budget"],
            "thinking_level_req": shaping["thinking_level"],
            "max_output_tokens_req": shaping["max_output_tokens"],
            "mitm_rewritten": rewritten_applied,
            "helper_condensed": helper_condensed,
            "checkpoint_condensed": checkpoint_condensed,
            "compacted": compacted_applied,
            "compact_boundary": compact_boundary,
            "thought_signature_chars": breakdown["thought_signature_chars"],
            "thought_signature_count": breakdown["thought_signature_count"],
            "context_config_hash": context_config_hash,
            **context_parts,
            **cache_events,
            "start_mono": time.monotonic(),
        }

    def responseheaders(self, flow: http.HTTPFlow) -> None:
        req_meta = flow.metadata.get("frostbyte_req")
        if not isinstance(req_meta, dict) or flow.response is None:
            return
        ctype = flow.response.headers.get("content-type", "").lower()
        cenc = flow.response.headers.get("content-encoding", "")
        if "text/event-stream" in ctype or "streamgeneratecontent" in req_meta["path"].lower():
            collector = SSEUsageCollector(content_encoding=cenc)
            flow.metadata["frostbyte_sse"] = collector
            flow.response.stream = collector.feed

    def response(self, flow: http.HTTPFlow) -> None:
        cfg_endpoint = flow.metadata.get("frostbyte_cfg_endpoint")
        if cfg_endpoint and flow.response is not None:
            if int(flow.response.status_code) == 200 and "json" in flow.response.headers.get("content-type", "").lower():
                try:
                    data = json.loads(flow.response.get_text())
                    _, res = rewrite_native_checkpoint_config(
                        data,
                        max_token_limit=self.native_checkpoint_max_tokens,
                        token_threshold=self.native_checkpoint_token_threshold,
                        checkpoint_model=self.native_checkpoint_model,
                    )
                    if res["rewritten"]:
                        flow.response.set_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
                        self.stats["native_checkpoint_rewrites"] += 1
                        orig_preview = json.dumps(res.get("originals", [])[:4], ensure_ascii=False, separators=(",", ":"))
                        self._debug(
                            flow,
                            f"NATIVE-CHECKPOINT rewrite targets={res['targets'][:8]} "
                            f"max={res['max_token_limit']} thresh={res['token_threshold']} "
                            f"model={res.get('checkpoint_model', '')!r} orig={orig_preview}",
                        )
                    else:
                        keys_preview = list(data.keys())[:10] if isinstance(data, dict) else type(data).__name__
                        self._debug(flow, f"NATIVE-CHECKPOINT no match keys={keys_preview}")
                except (ValueError, UnicodeDecodeError) as exc:
                    self._debug(flow, f"NATIVE-CHECKPOINT parse err={exc}")
            return

        req_meta = flow.metadata.get("frostbyte_req")
        if not isinstance(req_meta, dict) or flow.response is None:
            return
        collector = flow.metadata.get("frostbyte_sse")
        if isinstance(collector, SSEUsageCollector):
            usage = collector.summary()
        else:
            cenc = flow.response.headers.get("content-encoding", "")
            usage = SSEUsageCollector(content_encoding=cenc).feed_json_bytes(flow.response.raw_content or b"")

        elapsed_ms = max(0, int((time.monotonic() - req_meta["start_mono"]) * 1000))
        status_code = int(flow.response.status_code)
        if req_meta["budget_shaped"] and status_code == 400:
            if req_meta.get("is_helper") and not self._helper_shaping_disabled_reason:
                self._helper_shaping_disabled_reason = f"upstream 400 on {req_meta['shaping_reason']}"
                self._debug(flow, f"AUTO-DISABLED helper budget shaping: {self._helper_shaping_disabled_reason}")
            elif not req_meta.get("is_helper") and not self._shaping_disabled_reason:
                self._shaping_disabled_reason = f"upstream 400 on {req_meta['shaping_reason']}"
                self._debug(flow, f"AUTO-DISABLED budget shaping: {self._shaping_disabled_reason}")
        if req_meta.get("compacted") and status_code == 400 and not self._compact_disabled_reason:
            self._compact_disabled_reason = f"upstream 400 at compact_boundary={req_meta.get('compact_boundary', 0)}"
            self._debug(flow, f"AUTO-DISABLED auto_compact: {self._compact_disabled_reason}")
        if req_meta.get("helper_condensed") and status_code == 400 and not (req_meta.get("is_helper") and req_meta.get("budget_shaped")) and not self._helper_disabled_reason:
            self._helper_disabled_reason = f"upstream 400 on helper condense ({req_meta.get('model') or '-'})"
            self._debug(flow, f"AUTO-DISABLED helper condense: {self._helper_disabled_reason}")
        if req_meta.get("checkpoint_condensed") and status_code == 400 and not req_meta.get("budget_shaped") and not self._checkpoint_disabled_reason:
            self._checkpoint_disabled_reason = f"upstream 400 on checkpoint condense ({req_meta.get('model') or '-'})"
            self._debug(flow, f"AUTO-DISABLED checkpoint condense: {self._checkpoint_disabled_reason}")

        entry = {
            "ts": req_meta["ts"],
            "host": req_meta["host"],
            "path": req_meta["path"],
            "model": usage.get("model_version") or req_meta["model"],
            "is_helper": bool(req_meta.get("is_helper")),
            "is_checkpoint": bool(req_meta.get("is_checkpoint")),
            "status_code": status_code,
            "elapsed_ms": elapsed_ms,
            "messages": req_meta["messages"],
            "turn_kind": req_meta["turn_kind"],
            "budget_shaped": req_meta["budget_shaped"],
            "shaping_reason": req_meta["shaping_reason"],
            "thinking_budget_req": req_meta["thinking_budget_req"],
            "thinking_level_req": req_meta["thinking_level_req"],
            "max_output_tokens_req": req_meta["max_output_tokens_req"],
            "mitm_rewritten": req_meta["mitm_rewritten"],
            "compacted": bool(req_meta.get("compacted")),
            "compact_boundary": int(req_meta.get("compact_boundary", 0)),
            "thought_signature_chars": int(req_meta.get("thought_signature_chars", 0)),
            "thought_signature_count": int(req_meta.get("thought_signature_count", 0)),
            "context_config_hash": req_meta["context_config_hash"],
            **{k: req_meta.get(k) for k in (
                "session_key", "sys_hash", "tools_hash", "gen_hash", "prefix_advanced", "tail_rewritten", "compact_new_epoch"
            )},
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
        self._record_usage(entry)
        self._debug(
            flow,
            f"usage status={entry['status_code']} turn={entry['turn_kind']} "
            f"prompt={entry['prompt_tokens']} cached={entry['cached_tokens']} "
            f"out={entry['candidates_tokens']} thoughts={entry['thoughts_tokens']} "
            f"ms={elapsed_ms}",
        )


    def _schedule_llm_compact(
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
    ) -> None:
        if self.rewriter.compact_store is None:
            return
        with self._llm_compact_lock:
            if epoch_key in self._llm_compact_inflight or epoch_key in self._llm_compact_done:
                return
            self._llm_compact_inflight.add(epoch_key)

        def _worker() -> None:
            try:
                prompt = build_llm_compaction_prompt(segment, budget=budget)
                url = upstream_url.replace(":streamGenerateContent", ":generateContent").split("?")[0]
                inner_req = {
                    "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                    "generationConfig": {"maxOutputTokens": max(512, budget // 3)},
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
                with opener.open(req, timeout=15) as resp:
                    raw_resp = json.loads(resp.read().decode("utf-8"))
                resp_obj = raw_resp.get("response") if isinstance(raw_resp.get("response"), dict) else raw_resp
                cands = resp_obj.get("candidates") or []
                parts = (cands[0].get("content") or {}).get("parts") or [] if cands else []
                summary_text = "\n".join(
                    p.get("text", "") for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str) and not p.get("thought")
                ).strip()
                if summary_text and self.rewriter.compact_store is not None:
                    pair, cstats = build_llm_compaction_pair(summary_text, segment, budget=budget)
                    self.rewriter.compact_store.put(
                        epoch_key,
                        target,
                        pair,
                        raw_chars=int(cstats["raw_chars"]),
                        out_chars=int(cstats["out_chars"]),
                    )
                    with self._llm_compact_lock:
                        self._llm_compact_done.add(epoch_key)
                        if len(self._llm_compact_done) > 128:
                            self._llm_compact_done.clear()
                    self._log_debug(
                        f"LLM-COMPACT ok epoch={epoch_key[:12]} model={model} "
                        f"({cstats['raw_chars']}->{cstats['out_chars']} chars)"
                    )
                else:
                    self._log_debug(f"LLM-COMPACT fallback epoch={epoch_key[:12]} reason=empty_summary")
            except Exception as exc:
                # Seamless fallback: keep the deterministic pair already stored in compact_store.
                self._log_debug(f"LLM-COMPACT fallback epoch={epoch_key[:12]} err={type(exc).__name__}: {exc}")
            finally:
                with self._llm_compact_lock:
                    self._llm_compact_inflight.discard(epoch_key)

        threading.Thread(target=_worker, name="frostbyte-llm-compact", daemon=True).start()


addons = [FrostByteMitmAddon()]
