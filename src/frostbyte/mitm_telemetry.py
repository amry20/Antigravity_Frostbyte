"""Response usage telemetry and request generationConfig shaping for the MITM proxy."""

from __future__ import annotations

import hashlib
import json
import os
import re
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SHAPING_CONFIG_FILENAME = "shaping_config.json"
QUOTA_STATE_FILENAME = "quota_state.json"
_CONTEXT_CONFIG_KEYS = ("systemInstruction", "tools", "toolConfig")

_ERROR_TEXT_RE = re.compile(
    r"(?i)\b(?:error|exception|traceback|assertionerror|failed|fatal|panic|errno|exit\s+code\s+[1-9]\d*|denied|timeout)\b"
)
_THINKING_LEVEL_RANK = {"MINIMAL": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3}
_CONTENT_READ_TOOL_NAMES = frozenset({
    "read_file",
    "view_file",
    "sqz_read_file",
    "sqz_grep",
    "sqz_list_dir",
    "sqz_recall",
    "get_code_snippet",
    "get_file_outline",
    "search_graph",
    "trace_path",
    "get_architecture",
    "ctx_search",
    "read_resource",
    "list_dir",
    "find_by_name",
    "grep_search",
})
_BENIGN_ZERO_ERR_RE = re.compile(r"(?i)\b(?:0|no)\s+errors?\b|\berrors?\s*[=:]\s*(?:0|none|false|['\"]replace['\"])")


def is_ide_helper_turn(messages: int, model: str, thinking_level: str | None) -> bool:
    """Detect short IDE helper calls (e.g. flash-lite, sonar, or single-turn MINIMAL)."""
    if messages > 6:
        return False
    m = (model or "").lower()
    if "flash-lite" in m or "sonar" in m:
        return True
    tl = (thinking_level or "").upper()
    return messages <= 1 and tl == "MINIMAL"


def _int_or_zero(val: Any) -> int:
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return 0


def _hash_keys(wrapper: dict[str, Any], keys: tuple[str, ...]) -> str:
    config = {key: wrapper[key] for key in keys if isinstance(wrapper, dict) and key in wrapper}
    encoded = json.dumps(config, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def hash_context_config(wrapper: dict[str, Any]) -> str:
    """Fingerprint prompt-shaping request settings (system/tools) without recording contents.

    ``generationConfig`` is deliberately excluded: thinking/output caps vary per turn and
    must not invalidate compact-epoch keys (which would re-compact and bust the cache).
    """
    return _hash_keys(wrapper, _CONTEXT_CONFIG_KEYS)


def hash_context_parts(wrapper: dict[str, Any]) -> dict[str, str]:
    """Per-component fingerprints for cache-miss attribution (tools/system/generation)."""
    return {
        "sys_hash": _hash_keys(wrapper, ("systemInstruction",))[:8],
        "tools_hash": _hash_keys(wrapper, ("tools", "toolConfig"))[:8],
        "gen_hash": _hash_keys(wrapper, ("generationConfig",))[:8],
    }


def _unwrap_response(payload: dict[str, Any]) -> dict[str, Any]:
    inner = payload.get("response")
    return inner if isinstance(inner, dict) else payload


def extract_usage_from_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Extract normalized token usage & part signals from a Gemini/CloudCode response chunk."""
    if not isinstance(payload, dict):
        return None
    resp = _unwrap_response(payload)
    usage = resp.get("usageMetadata")
    candidates = resp.get("candidates")

    has_fc = False
    has_thought = False
    finish_reason = ""
    if isinstance(candidates, list) and candidates:
        cand0 = candidates[0] if isinstance(candidates[0], dict) else {}
        fr = cand0.get("finishReason")
        if isinstance(fr, str) and fr:
            finish_reason = fr
        content = cand0.get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        if isinstance(parts, list):
            for p in parts:
                if not isinstance(p, dict):
                    continue
                if "functionCall" in p:
                    has_fc = True
                if p.get("thought") is True:
                    has_thought = True

    if not isinstance(usage, dict) and not finish_reason and not has_fc and not has_thought:
        return None

    u = usage if isinstance(usage, dict) else {}
    prompt_tokens = _int_or_zero(u.get("promptTokenCount"))
    cached_tokens = _int_or_zero(u.get("cachedContentTokenCount"))
    candidates_tokens = _int_or_zero(u.get("candidatesTokenCount"))
    thoughts_tokens = _int_or_zero(u.get("thoughtsTokenCount"))
    total_tokens = _int_or_zero(u.get("totalTokenCount"))
    output_tokens = candidates_tokens + thoughts_tokens
    model_version = resp.get("modelVersion") if isinstance(resp.get("modelVersion"), str) else ""

    return {
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "candidates_tokens": candidates_tokens,
        "thoughts_tokens": thoughts_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "model_version": model_version,
        "finish_reason": finish_reason,
        "has_function_call": has_fc,
        "has_thought_parts": has_thought,
    }


class SSEUsageCollector:
    """Pass-through incremental SSE/JSON usage collector for mitmproxy ``response.stream``.

    ``feed(chunk)`` inspects a decompressed copy when needed and always returns
    the exact original ``chunk`` unmodified so live streaming has zero buffering delay.
    """

    def __init__(self, *, content_encoding: str = "") -> None:
        self.encoding = (content_encoding or "").split(",")[0].strip().lower()
        self._decomp: Any = None
        if self.encoding == "gzip":
            self._decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif self.encoding == "deflate":
            self._decomp = zlib.decompressobj()
        self._unsupported_encoding = self.encoding not in {"", "identity", "gzip", "deflate"}
        self._buf = ""
        self.response_bytes = 0
        self.chunks = 0
        self.usage: dict[str, Any] = {
            "prompt_tokens": 0,
            "cached_tokens": 0,
            "candidates_tokens": 0,
            "thoughts_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "model_version": "",
            "finish_reason": "",
            "has_function_call": False,
            "has_thought_parts": False,
        }

    def _merge(self, item: dict[str, Any] | None) -> None:
        if not item:
            return
        for k in ("prompt_tokens", "cached_tokens", "candidates_tokens", "thoughts_tokens", "total_tokens"):
            if item[k] > self.usage[k]:
                self.usage[k] = item[k]
        self.usage["output_tokens"] = self.usage["candidates_tokens"] + self.usage["thoughts_tokens"]
        if item["model_version"]:
            self.usage["model_version"] = item["model_version"]
        if item["finish_reason"]:
            self.usage["finish_reason"] = item["finish_reason"]
        self.usage["has_function_call"] = self.usage["has_function_call"] or bool(item["has_function_call"])
        self.usage["has_thought_parts"] = self.usage["has_thought_parts"] or bool(item["has_thought_parts"])

    def _consume_text(self, text: str, *, flush: bool = False) -> None:
        self._buf += text
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._process_sse_line(line)
        if flush and self._buf.strip():
            self._process_sse_line(self._buf)
            self._buf = ""

    def _process_sse_line(self, line: str) -> None:
        s = line.strip()
        if not s:
            return
        if s.startswith("data:"):
            s = s[5:].strip()
        if not s or s == "[DONE]" or not s.startswith("{"):
            return
        try:
            obj = json.loads(s)
        except ValueError:
            return
        if isinstance(obj, dict):
            self._merge(extract_usage_from_payload(obj))

    def feed(self, chunk: bytes) -> bytes:
        """Observe ``chunk`` (or EOF ``b''``) and return ``chunk`` verbatim."""
        if not chunk:
            if self._decomp is not None:
                try:
                    tail = self._decomp.flush()
                    if tail:
                        self._consume_text(tail.decode("utf-8", errors="replace"), flush=True)
                except zlib.error:
                    pass
            else:
                self._consume_text("", flush=True)
            return chunk

        self.chunks += 1
        self.response_bytes += len(chunk)
        if self._unsupported_encoding:
            return chunk

        data = chunk
        if self._decomp is not None:
            try:
                data = self._decomp.decompress(chunk)
            except zlib.error:
                self._unsupported_encoding = True
                return chunk

        if data:
            self._consume_text(data.decode("utf-8", errors="replace"), flush=False)
        return chunk

    def feed_json_bytes(self, raw: bytes) -> dict[str, Any]:
        """Parse a complete non-streaming JSON (or SSE fallback) response body."""
        if not raw:
            return self.summary()
        self.chunks = 1
        self.response_bytes = len(raw)
        data = raw
        if self._decomp is not None:
            try:
                data = self._decomp.decompress(raw) + self._decomp.flush()
            except zlib.error:
                return self.summary()
        elif self._unsupported_encoding:
            return self.summary()

        text = data.decode("utf-8", errors="replace").strip()
        if text.startswith("{"):
            try:
                obj = json.loads(text)
            except ValueError:
                obj = None
            if isinstance(obj, dict):
                self._merge(extract_usage_from_payload(obj))
                return self.summary()

        self._consume_text(text, flush=True)
        return self.summary()

    def summary(self) -> dict[str, Any]:
        return {
            **self.usage,
            "response_bytes": self.response_bytes,
            "chunks": self.chunks,
        }


def classify_turn_kind(contents: list[Any]) -> str:
    """Classify latest conversation turn into ``routine_tool``, ``tool_error``, or ``reasoning``."""
    if not isinstance(contents, list) or not contents:
        return "reasoning"
    last = contents[-1]
    if not isinstance(last, dict):
        return "reasoning"
    parts = last.get("parts")
    if not isinstance(parts, list) or not parts:
        return "reasoning"

    mcp_tool_by_id: dict[str, str] = {}
    mcp_tool_queue: list[str] = []
    if len(contents) >= 2 and isinstance(contents[-2], dict):
        prev_parts = contents[-2].get("parts")
        if isinstance(prev_parts, list):
            for p in prev_parts:
                if not isinstance(p, dict):
                    continue
                fc = p.get("functionCall")
                if not isinstance(fc, dict):
                    continue
                fc_name = str(fc.get("name") or "").strip().lower()
                if ":" in fc_name:
                    fc_name = fc_name.rsplit(":", 1)[-1]
                if fc_name == "call_mcp_tool":
                    fc_args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                    sub = str(fc_args.get("ToolName") or fc_args.get("tool_name") or "").strip().lower()
                    fc_id = fc.get("id")
                    if isinstance(fc_id, str) and fc_id and sub:
                        mcp_tool_by_id[fc_id] = sub
                    else:
                        mcp_tool_queue.append(sub)

    has_tool_resp = False
    for p in parts:
        if not isinstance(p, dict) or "functionResponse" not in p:
            continue
        has_tool_resp = True
        fr = p.get("functionResponse")
        tool_name = str(fr.get("name") or "").strip().lower() if isinstance(fr, dict) else ""
        if ":" in tool_name:
            tool_name = tool_name.rsplit(":", 1)[-1]
        if tool_name == "call_mcp_tool" and isinstance(fr, dict):
            fr_id = fr.get("id")
            if isinstance(fr_id, str) and fr_id in mcp_tool_by_id:
                tool_name = mcp_tool_by_id.pop(fr_id)
            elif mcp_tool_queue:
                sub = mcp_tool_queue.pop(0)
                if sub:
                    tool_name = sub
        is_content_read = tool_name in _CONTENT_READ_TOOL_NAMES
        resp = fr.get("response") if isinstance(fr, dict) else None
        if isinstance(resp, dict):
            if resp.get("error") or resp.get("is_error") or resp.get("isError") or str(resp.get("status", "")).lower() == "error":
                return "tool_error"
            if is_content_read:
                continue
            try:
                serialized = json.dumps(resp, ensure_ascii=False)[:4000]
            except (TypeError, ValueError):
                serialized = str(resp)[:4000]
            cleaned = _BENIGN_ZERO_ERR_RE.sub("", serialized)
            if _ERROR_TEXT_RE.search(cleaned):
                return "tool_error"
        elif isinstance(resp, str) and not is_content_read and _ERROR_TEXT_RE.search(_BENIGN_ZERO_ERR_RE.sub("", resp[:4000])):
            return "tool_error"

    return "routine_tool" if has_tool_resp else "reasoning"


def inspect_generation_config(wrapper: dict[str, Any]) -> dict[str, Any]:
    """Extract safe generationConfig metadata (keys & numeric limits only, no prompts)."""
    gc = wrapper.get("generationConfig")
    if not isinstance(gc, dict):
        return {
            "keys": [],
            "max_output_tokens": None,
            "thinking_budget": None,
            "thinking_level": None,
        }
    tc = gc.get("thinkingConfig")
    tc_dict = tc if isinstance(tc, dict) else {}
    return {
        "keys": sorted(str(k) for k in gc.keys()),
        "max_output_tokens": gc.get("maxOutputTokens") if isinstance(gc.get("maxOutputTokens"), int) else None,
        "thinking_budget": tc_dict.get("thinkingBudget") if isinstance(tc_dict.get("thinkingBudget"), int) else None,
        "thinking_level": tc_dict.get("thinkingLevel") if isinstance(tc_dict.get("thinkingLevel"), str) else None,
    }


def shape_generation_config(
    wrapper: dict[str, Any],
    contents: list[Any],
    *,
    adaptive_thinking: bool = False,
    routine_thinking_budget: int = 1024,
    routine_thinking_level: str = "LOW",
    thinking_budget_cap: int = 0,
    max_output_tokens_cap: int = 0,
) -> dict[str, Any]:
    """Optionally cap thinking/output budgets on ``wrapper['generationConfig']`` without touching ``contents``.

    Disabled (no-op) unless ``adaptive_thinking`` or a positive cap is configured.
    """
    turn_kind = classify_turn_kind(contents)
    info = inspect_generation_config(wrapper)
    result: dict[str, Any] = {
        "shaped": False,
        "turn_kind": turn_kind,
        "reason": "",
        "thinking_budget": info["thinking_budget"],
        "thinking_level": info["thinking_level"],
        "max_output_tokens": info["max_output_tokens"],
    }
    if not isinstance(wrapper, dict):
        return result

    reasons: list[str] = []
    gc = wrapper.get("generationConfig")
    gc_dict = dict(gc) if isinstance(gc, dict) else {}
    tc = gc_dict.get("thinkingConfig")
    has_tc = isinstance(tc, dict)
    tc_dict = dict(tc) if has_tc else {}

    # 1. Thinking budget / level shaping
    target_budget: int | None = None
    if thinking_budget_cap > 0:
        target_budget = thinking_budget_cap
    if adaptive_thinking and turn_kind == "routine_tool" and routine_thinking_budget > 0:
        if has_tc or thinking_budget_cap > 0:
            target_budget = (
                min(target_budget, routine_thinking_budget)
                if target_budget is not None
                else routine_thinking_budget
            )

    target_level = (routine_thinking_level or "LOW").strip().upper()
    if target_level not in _THINKING_LEVEL_RANK:
        target_level = "LOW"

    cur_budget = tc_dict.get("thinkingBudget")
    cur_level = tc_dict.get("thinkingLevel")
    if isinstance(cur_level, str) and adaptive_thinking and turn_kind == "routine_tool":
        cur_upper = cur_level.strip().upper()
        if cur_upper in _THINKING_LEVEL_RANK and _THINKING_LEVEL_RANK[cur_upper] > _THINKING_LEVEL_RANK[target_level]:
            tc_dict["thinkingLevel"] = target_level
            reasons.append(f"thinkingLevel:{cur_upper}->{target_level}")
            gc_dict["thinkingConfig"] = tc_dict
    elif target_budget is not None:
        if isinstance(cur_budget, int):
            if cur_budget > target_budget:
                tc_dict["thinkingBudget"] = target_budget
                reasons.append(f"thinkingBudget:{cur_budget}->{target_budget}")
        elif not isinstance(cur_level, str):
            tc_dict["thinkingBudget"] = target_budget
            reasons.append(f"thinkingBudget:set->{target_budget}")

        if reasons:
            gc_dict["thinkingConfig"] = tc_dict

    # 2. Max output tokens guardrail (only caps requests that already specify a higher limit)
    if max_output_tokens_cap > 0:
        cur_max = gc_dict.get("maxOutputTokens")
        if isinstance(cur_max, int) and cur_max > max_output_tokens_cap:
            gc_dict["maxOutputTokens"] = max_output_tokens_cap
            reasons.append(f"maxOutputTokens:{cur_max}->{max_output_tokens_cap}")

    if reasons:
        wrapper["generationConfig"] = gc_dict
        updated = inspect_generation_config(wrapper)
        result.update(
            shaped=True,
            reason=", ".join(reasons),
            thinking_budget=updated["thinking_budget"],
            thinking_level=updated["thinking_level"],
            max_output_tokens=updated["max_output_tokens"],
        )

    return result


def shape_helper_generation_config(wrapper: dict[str, Any]) -> dict[str, Any]:
    """Minimize thinking cost on single-turn IDE helper calls without triggering 400 on MINIMAL-unsupported models."""
    info = inspect_generation_config(wrapper)
    result: dict[str, Any] = {
        "shaped": False,
        "turn_kind": "helper",
        "reason": "",
        "thinking_budget": info["thinking_budget"],
        "thinking_level": info["thinking_level"],
        "max_output_tokens": info["max_output_tokens"],
    }
    if not isinstance(wrapper, dict):
        return result
    gc = wrapper.get("generationConfig")
    if not isinstance(gc, dict):
        return result
    tc = gc.get("thinkingConfig")
    if not isinstance(tc, dict):
        return result

    gc_dict = dict(gc)
    tc_dict = dict(tc)
    reasons: list[str] = []

    cur_level = tc_dict.get("thinkingLevel")
    cur_budget = tc_dict.get("thinkingBudget")
    model_str = str(wrapper.get("model") or "").lower()
    if "2.5" in model_str or "2-5" in model_str:
        # Gemini 2.5 rejects thinkingLevel with HTTP 400; strip thinkingConfig entirely.
        gc_dict.pop("thinkingConfig", None)
        wrapper["generationConfig"] = gc_dict
        updated = inspect_generation_config(wrapper)
        result.update(
            shaped=True,
            reason="gemini-2.5:strippedThinkingConfig",
            thinking_budget=updated["thinking_budget"],
            thinking_level=updated["thinking_level"],
            max_output_tokens=updated["max_output_tokens"],
        )
        return result
    if isinstance(cur_level, str):
        cur_upper = cur_level.strip().upper()
        # Gemini 4 Hydrogen (e.g. sonar) rejects MINIMAL with HTTP 400; step down HIGH/MEDIUM -> LOW only.
        if cur_upper in _THINKING_LEVEL_RANK and _THINKING_LEVEL_RANK[cur_upper] > _THINKING_LEVEL_RANK["LOW"]:
            tc_dict["thinkingLevel"] = "LOW"
            reasons.append(f"helperThinkingLevel:{cur_upper}->LOW")
    elif isinstance(cur_budget, int) and not isinstance(cur_budget, bool) and cur_budget > 0:
        tc_dict["thinkingBudget"] = 0
        reasons.append(f"helperThinkingBudget:{cur_budget}->0")

    if reasons:
        gc_dict["thinkingConfig"] = tc_dict
        wrapper["generationConfig"] = gc_dict
        updated = inspect_generation_config(wrapper)
        result.update(
            shaped=True,
            reason=", ".join(reasons),
            thinking_budget=updated["thinking_budget"],
            thinking_level=updated["thinking_level"],
            max_output_tokens=updated["max_output_tokens"],
        )
    return result


def _normalize_disabled_components(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        s = item.strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
            if len(out) >= 500:
                break
    return out


def default_shaping_config() -> dict[str, Any]:
    """Return baseline shaping config from environment variables."""
    env_disabled = [
        x.strip()
        for x in os.environ.get("FROSTBYTE_MITM_DISABLED_PROMPT_COMPONENTS", "").split(",")
        if x.strip()
    ]
    return {
        # OFF by default: flipping thinkingLevel per turn changes generationConfig and
        # measurably busts the server prompt cache (see tools/analyze_cache.py).
        "adaptive_thinking": os.environ.get("FROSTBYTE_MITM_ADAPTIVE_THINKING", "0").strip().lower()
        in {"1", "true", "yes", "on"},
        "routine_thinking_level": os.environ.get("FROSTBYTE_MITM_ROUTINE_THINKING_LEVEL", "LOW").strip().upper(),
        "routine_thinking_budget": int(os.environ.get("FROSTBYTE_MITM_ROUTINE_THINKING_BUDGET", "1024")),
        "thinking_budget_cap": int(os.environ.get("FROSTBYTE_MITM_THINKING_BUDGET", "4096")),
        "max_output_tokens_cap": int(os.environ.get("FROSTBYTE_MITM_MAX_OUTPUT_TOKENS", "16384")),
        "auto_compact": os.environ.get("FROSTBYTE_MITM_AUTO_COMPACT", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "drop_old_thoughts": os.environ.get("FROSTBYTE_MITM_DROP_OLD_THOUGHTS", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "compactor_priority": (
            os.environ.get("FROSTBYTE_MITM_COMPACTOR_PRIORITY", "frostbyte_first").strip().lower()
            if os.environ.get("FROSTBYTE_MITM_COMPACTOR_PRIORITY", "frostbyte_first").strip().lower()
            in {"frostbyte_first", "native_first", "frostbyte_only", "native_only", "off"}
            else "frostbyte_first"
        ),
        "compact_mode": (
            "llm_fallback"
            if os.environ.get("FROSTBYTE_MITM_COMPACT_MODE", "deterministic").strip().lower() == "llm_fallback"
            else "deterministic"
        ),
        "compact_llm_model": os.environ.get("FROSTBYTE_MITM_COMPACT_LLM_MODEL", "gemini-2.5-flash-lite").strip()
        or "gemini-2.5-flash-lite",
        "compact_min_messages": max(10, int(os.environ.get("FROSTBYTE_MITM_COMPACT_MIN_MESSAGES", "48"))),
        "compact_min_chars": max(20_000, int(os.environ.get("FROSTBYTE_MITM_COMPACT_MIN_CHARS", "240000"))),
        "idle_compact_ttl_sec": max(0, int(os.environ.get("FROSTBYTE_MITM_IDLE_COMPACT_TTL_SEC", "660"))),
        "idle_compact_min_chars": max(20_000, int(os.environ.get("FROSTBYTE_MITM_IDLE_COMPACT_MIN_CHARS", "80000"))),
        "compact_summary_budget": max(2_000, int(os.environ.get("FROSTBYTE_MITM_COMPACT_SUMMARY_BUDGET", "8000"))),
        "compact_keep_recent_turns": max(0, int(os.environ.get("FROSTBYTE_MITM_COMPACT_KEEP_RECENT_TURNS", "6"))),
        "native_checkpoint_max_tokens": max(
            0, int(os.environ.get("FROSTBYTE_MITM_NATIVE_CHECKPOINT_MAX_TOKENS", "0"))
        ),
        "native_checkpoint_token_threshold": max(
            0, int(os.environ.get("FROSTBYTE_MITM_NATIVE_CHECKPOINT_TOKEN_THRESHOLD", "0"))
        ),
        "native_checkpoint_model": os.environ.get(
            "FROSTBYTE_MITM_NATIVE_CHECKPOINT_MODEL", "MODEL_GOOGLE_GEMINI_2_5_FLASH_LITE"
        ).strip(),
        "native_checkpoint_thinking": (
            os.environ.get("FROSTBYTE_MITM_NATIVE_CHECKPOINT_THINKING", "off").strip().lower()
            if os.environ.get("FROSTBYTE_MITM_NATIVE_CHECKPOINT_THINKING", "off").strip().lower()
            in {"auto", "off", "low"}
            else "off"
        ),
        "disabled_prompt_components": _normalize_disabled_components(env_disabled),
        "minify_tool_schemas": os.environ.get("FROSTBYTE_MITM_MINIFY_TOOL_SCHEMAS", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "compact_manifests": os.environ.get("FROSTBYTE_MITM_COMPACT_MANIFESTS", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "tool_desc_max_chars": max(
            40, int(os.environ.get("FROSTBYTE_MITM_TOOL_DESC_MAX_CHARS", "120"))
        ),
        "presend_condense_min_chars": max(
            0, int(os.environ.get("FROSTBYTE_MITM_PRESEND_CONDENSE_MIN_CHARS", "8000"))
        ),
        "tail_read_dedup": os.environ.get("FROSTBYTE_MITM_TAIL_READ_DEDUP", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "model_condense_enabled": os.environ.get("FROSTBYTE_MITM_MODEL_CONDENSE", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "model_condense_min_chars": max(
            0, int(os.environ.get("FROSTBYTE_MITM_MODEL_CONDENSE_MIN_CHARS", "2500"))
        ),
        "model_condense_budget": max(
            300, int(os.environ.get("FROSTBYTE_MITM_MODEL_CONDENSE_BUDGET", "900"))
        ),
        "model_condense_mode": (
            "deterministic"
            if os.environ.get("FROSTBYTE_MITM_MODEL_CONDENSE_MODE", "llm_fallback").strip().lower()
            == "deterministic"
            else "llm_fallback"
        ),
        "model_condense_llm_model": os.environ.get("FROSTBYTE_MITM_MODEL_CONDENSE_MODEL", "gemini-2.5-flash-lite").strip()
        or "gemini-2.5-flash-lite",
        "model_condense_thinking_budget": max(
            0, int(os.environ.get("FROSTBYTE_MITM_MODEL_CONDENSE_THINKING_BUDGET", "0"))
        ),
        "pin_system_instruction": os.environ.get("FROSTBYTE_MITM_PIN_SYSTEM_INSTRUCTION", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "relocate_dynamic_sys_tags": os.environ.get("FROSTBYTE_MITM_RELOCATE_DYNAMIC_SYS_TAGS", "1").strip().lower()
        in {"1", "true", "yes", "on"},
    }


def _merge_shaping_overrides(base: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    cfg = dict(base)
    if isinstance(raw.get("adaptive_thinking"), bool):
        cfg["adaptive_thinking"] = raw["adaptive_thinking"]
    if isinstance(raw.get("auto_compact"), bool):
        cfg["auto_compact"] = raw["auto_compact"]
    if isinstance(raw.get("drop_old_thoughts"), bool):
        cfg["drop_old_thoughts"] = raw["drop_old_thoughts"]
    priority = raw.get("compactor_priority")
    if isinstance(priority, str) and priority.strip().lower() in {
        "frostbyte_first",
        "native_first",
        "frostbyte_only",
        "native_only",
        "off",
    }:
        cfg["compactor_priority"] = priority.strip().lower()
    compact_mode = raw.get("compact_mode")
    if isinstance(compact_mode, str) and compact_mode.strip().lower() in {"deterministic", "llm_fallback"}:
        cfg["compact_mode"] = compact_mode.strip().lower()
    compact_llm_model = raw.get("compact_llm_model")
    if isinstance(compact_llm_model, str) and compact_llm_model.strip():
        cfg["compact_llm_model"] = compact_llm_model.strip()
    level = raw.get("routine_thinking_level")
    if isinstance(level, str) and level.strip():
        cfg["routine_thinking_level"] = level.strip().upper()
    for int_key in ("routine_thinking_budget", "thinking_budget_cap", "max_output_tokens_cap"):
        val = raw.get(int_key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            cfg[int_key] = val
    compact_bounds = {
        "compact_min_messages": 10,
        "compact_min_chars": 20_000,
        "compact_summary_budget": 2_000,
        "compact_keep_recent_turns": 0,
    }
    for int_key, minimum in compact_bounds.items():
        val = raw.get(int_key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= minimum:
            cfg[int_key] = val
    native_bounds = {
        "native_checkpoint_max_tokens": 16_000,
        "native_checkpoint_token_threshold": 8_000,
    }
    idle_ttl = raw.get("idle_compact_ttl_sec")
    if isinstance(idle_ttl, int) and not isinstance(idle_ttl, bool) and (idle_ttl == 0 or idle_ttl >= 60):
        cfg["idle_compact_ttl_sec"] = idle_ttl
    idle_min_c = raw.get("idle_compact_min_chars")
    if isinstance(idle_min_c, int) and not isinstance(idle_min_c, bool) and idle_min_c >= 20_000:
        cfg["idle_compact_min_chars"] = idle_min_c
    for int_key, minimum in native_bounds.items():
        val = raw.get(int_key)
        if isinstance(val, int) and not isinstance(val, bool) and (val == 0 or val >= minimum):
            cfg[int_key] = val
    nc_model = raw.get("native_checkpoint_model")
    if isinstance(nc_model, str):
        cfg["native_checkpoint_model"] = nc_model.strip()
    nc_thinking = raw.get("native_checkpoint_thinking")
    if isinstance(nc_thinking, str) and nc_thinking.strip().lower() in {"auto", "off", "low"}:
        cfg["native_checkpoint_thinking"] = nc_thinking.strip().lower()
    if "disabled_prompt_components" in raw and isinstance(raw.get("disabled_prompt_components"), list):
        cfg["disabled_prompt_components"] = _normalize_disabled_components(raw["disabled_prompt_components"])
    if isinstance(raw.get("minify_tool_schemas"), bool):
        cfg["minify_tool_schemas"] = raw["minify_tool_schemas"]
    if isinstance(raw.get("compact_manifests"), bool):
        cfg["compact_manifests"] = raw["compact_manifests"]
    td_max = raw.get("tool_desc_max_chars")
    if isinstance(td_max, int) and not isinstance(td_max, bool) and td_max >= 40:
        cfg["tool_desc_max_chars"] = td_max
    ps_min = raw.get("presend_condense_min_chars")
    if isinstance(ps_min, int) and not isinstance(ps_min, bool) and (ps_min == 0 or ps_min >= 1_000):
        cfg["presend_condense_min_chars"] = ps_min
    if isinstance(raw.get("tail_read_dedup"), bool):
        cfg["tail_read_dedup"] = raw["tail_read_dedup"]
    if isinstance(raw.get("model_condense_enabled"), bool):
        cfg["model_condense_enabled"] = raw["model_condense_enabled"]
    mc_min = raw.get("model_condense_min_chars")
    if isinstance(mc_min, int) and not isinstance(mc_min, bool) and (mc_min == 0 or mc_min >= 500):
        cfg["model_condense_min_chars"] = mc_min
    mc_budget = raw.get("model_condense_budget")
    if isinstance(mc_budget, int) and not isinstance(mc_budget, bool) and mc_budget >= 300:
        cfg["model_condense_budget"] = mc_budget
    mc_mode = raw.get("model_condense_mode")
    if isinstance(mc_mode, str) and mc_mode.strip().lower() in {"deterministic", "llm_fallback"}:
        cfg["model_condense_mode"] = mc_mode.strip().lower()
    mc_model = raw.get("model_condense_llm_model")
    if isinstance(mc_model, str) and mc_model.strip():
        cfg["model_condense_llm_model"] = mc_model.strip()
    mc_tb = raw.get("model_condense_thinking_budget")
    if isinstance(mc_tb, int) and not isinstance(mc_tb, bool) and mc_tb >= 0:
        cfg["model_condense_thinking_budget"] = mc_tb
    if isinstance(raw.get("pin_system_instruction"), bool):
        cfg["pin_system_instruction"] = raw["pin_system_instruction"]
    if isinstance(raw.get("relocate_dynamic_sys_tags"), bool):
        cfg["relocate_dynamic_sys_tags"] = raw["relocate_dynamic_sys_tags"]
    return cfg


def load_shaping_config(mitm_dir: Path, *, defaults: dict[str, Any] | None = None) -> dict[str, Any]:
    """Load shaping config from ``mitm_dir/shaping_config.json`` with env defaults."""
    cfg = dict(defaults) if defaults is not None else default_shaping_config()
    cfg_path = mitm_dir / SHAPING_CONFIG_FILENAME
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg = _merge_shaping_overrides(cfg, raw)
        except (OSError, json.JSONDecodeError):
            pass
    return cfg


def save_shaping_config(
    mitm_dir: Path,
    updates: dict[str, Any],
    *,
    defaults: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist validated shaping config updates atomically to ``mitm_dir/shaping_config.json``."""
    current = load_shaping_config(mitm_dir, defaults=defaults)
    updated = _merge_shaping_overrides(current, updates)
    mitm_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = mitm_dir / SHAPING_CONFIG_FILENAME
    tmp_path = mitm_dir / f".{SHAPING_CONFIG_FILENAME}.tmp.{os.getpid()}"
    tmp_path.write_text(json.dumps(updated, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, cfg_path)
    return updated


_CHECKPOINTER_FLAG_NAMES = {"CASCADE_USE_EXPERIMENT_CHECKPOINTER"}
_CHECKPOINTER_KEY_NAMES = {"checkpointconfig", "checkpointerconfig"}
_EXPERIMENT_NAME_FIELDS = ("name", "key", "id", "flag", "experimentName", "experimentKey")
_EXPERIMENT_VALUE_FIELDS = ("value", "jsonValue", "stringValue", "config", "payload", "params")
_MAX_LIMIT_KEYS = ("max_token_limit", "maxTokenLimit", "max_token_ceiling", "maxTokenCeiling")
_THRESHOLD_KEYS = ("token_threshold", "tokenThreshold")
_CHECKPOINT_MODEL_KEYS = ("checkpoint_model", "checkpointModel")
_USE_LAST_PLANNER_KEYS = ("use_last_planner_model", "useLastPlannerModel")
_MAX_OUTPUT_KEYS = ("max_output_tokens", "maxOutputTokens")
_CAMEL_HINT_KEYS = ("maxTokenLimit", "maxTokenCeiling", "tokenThreshold", "checkpointModel", "useLastPlannerModel", "maxOutputTokens")
_CHECKPOINT_STRATEGY_MODEL = "CHECKPOINT_STRATEGY_CHECKPOINT_MODEL"
_CHECKPOINT_MODEL_MAX_OUTPUT_CAP = 8192


def _coerce_pos_int(val: Any) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    if isinstance(val, str) and val.strip().isdigit():
        return int(val.strip())
    return None


def _patch_checkpointer_block(
    block: dict[str, Any],
    max_token_limit: int,
    eff_threshold: int,
    checkpoint_model: str = "",
    originals: list[dict[str, Any]] | None = None,
) -> bool:
    snapshot = dict(block)
    changed = False
    if max_token_limit > 0:
        has_limit_key = False
        for key in _MAX_LIMIT_KEYS:
            raw = block.get(key)
            num = _coerce_pos_int(raw)
            if num is not None:
                has_limit_key = True
                if num <= 0 or num > max_token_limit:
                    block[key] = str(max_token_limit) if isinstance(raw, str) else max_token_limit
                    changed = True
        if not has_limit_key:
            block["max_token_limit"] = max_token_limit
            changed = True
        for key in _THRESHOLD_KEYS:
            raw = block.get(key)
            num = _coerce_pos_int(raw)
            if num is not None and (num <= 0 or num > eff_threshold):
                block[key] = str(eff_threshold) if isinstance(raw, str) else eff_threshold
                changed = True

    if checkpoint_model:
        use_camel = any(k in block for k in _CAMEL_HINT_KEYS)
        if block.get("strategy") != _CHECKPOINT_STRATEGY_MODEL:
            block["strategy"] = _CHECKPOINT_STRATEGY_MODEL
            changed = True

        ulp_key = next((k for k in _USE_LAST_PLANNER_KEYS if k in block), None)
        if ulp_key is None:
            ulp_key = "useLastPlannerModel" if use_camel else "use_last_planner_model"
        if block.get(ulp_key) is not False:
            block[ulp_key] = False
            changed = True

        cm_key = next((k for k in _CHECKPOINT_MODEL_KEYS if k in block), None)
        if cm_key is None:
            cm_key = "checkpointModel" if use_camel else "checkpoint_model"
        if block.get(cm_key) != checkpoint_model:
            block[cm_key] = checkpoint_model
            changed = True

        # Prevent agy.exe error: config.MaxOutputTokens > checkpointModelInfo.MaxOutputTokens
        for key in _MAX_OUTPUT_KEYS:
            raw = block.get(key)
            num = _coerce_pos_int(raw)
            if num is not None and num > _CHECKPOINT_MODEL_MAX_OUTPUT_CAP:
                block[key] = str(_CHECKPOINT_MODEL_MAX_OUTPUT_CAP) if isinstance(raw, str) else _CHECKPOINT_MODEL_MAX_OUTPUT_CAP
                changed = True

    if changed and originals is not None:
        originals.append(snapshot)
    return changed


def _patch_checkpointer_value(
    val: Any,
    max_token_limit: int,
    eff_threshold: int,
    checkpoint_model: str = "",
    originals: list[dict[str, Any]] | None = None,
) -> tuple[Any, bool]:
    if isinstance(val, dict):
        # Handle protobuf Value / experiment wrapper dicts like {"stringValue": "{...}"}
        known_keys = (*_MAX_LIMIT_KEYS, *_THRESHOLD_KEYS, *_CHECKPOINT_MODEL_KEYS, *_USE_LAST_PLANNER_KEYS, "strategy")
        if not any(k in val for k in known_keys):
            for vf in _EXPERIMENT_VALUE_FIELDS:
                if vf in val:
                    new_inner, patched = _patch_checkpointer_value(
                        val[vf], max_token_limit, eff_threshold, checkpoint_model, originals
                    )
                    if patched:
                        val[vf] = new_inner
                        return val, True
                    return val, False
        return val, _patch_checkpointer_block(val, max_token_limit, eff_threshold, checkpoint_model, originals)
    if isinstance(val, str):
        stripped = val.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                return val, False
            if isinstance(parsed, dict) and _patch_checkpointer_block(
                parsed, max_token_limit, eff_threshold, checkpoint_model, originals
            ):
                return json.dumps(parsed, ensure_ascii=False, separators=(",", ":")), True
    return val, False


def rewrite_native_checkpoint_config(
    payload: Any,
    *,
    max_token_limit: int,
    token_threshold: int = 0,
    checkpoint_model: str = "",
) -> tuple[Any, dict[str, Any]]:
    """Clamp native Antigravity checkpointer token limits and model inside CloudCode responses.

    Rewrites ``CASCADE_USE_EXPERIMENT_CHECKPOINTER`` (dict or JSON string) and
    ``checkpointConfig`` / ``checkpointerConfig`` blocks in-place so the IDE's
    native checkpointer triggers ``/compact`` at ``max_token_limit`` and
    optionally uses ``checkpoint_model`` via ``CHECKPOINT_STRATEGY_CHECKPOINT_MODEL``.
    """
    eff_model = checkpoint_model.strip()
    if (max_token_limit <= 0 and not eff_model) or not isinstance(payload, (dict, list)):
        return payload, {
            "rewritten": False,
            "targets": [],
            "originals": [],
            "max_token_limit": max_token_limit,
            "token_threshold": token_threshold,
            "checkpoint_model": eff_model,
        }

    eff_threshold = (
        token_threshold
        if token_threshold > 0
        else (max(8_000, int(max_token_limit * 0.75)) if max_token_limit > 0 else 0)
    )
    targets: list[str] = []
    originals: list[dict[str, Any]] = []

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            # Experiment entry form: {"name": "CASCADE_USE_EXPERIMENT_CHECKPOINTER", "value": ...}
            if any(node.get(f) in _CHECKPOINTER_FLAG_NAMES for f in _EXPERIMENT_NAME_FIELDS):
                for vf in _EXPERIMENT_VALUE_FIELDS:
                    if vf in node:
                        new_val, patched = _patch_checkpointer_value(
                            node[vf], max_token_limit, eff_threshold, eff_model, originals
                        )
                        if patched:
                            node[vf] = new_val
                            targets.append(f"{path}.{vf}")
            for k, v in list(node.items()):
                k_str = str(k)
                if k_str in _CHECKPOINTER_FLAG_NAMES or k_str.lower() in _CHECKPOINTER_KEY_NAMES:
                    new_val, patched = _patch_checkpointer_value(
                        v, max_token_limit, eff_threshold, eff_model, originals
                    )
                    if patched:
                        node[k] = new_val
                        targets.append(f"{path}.{k_str}")
                if isinstance(v, (dict, list)):
                    _walk(v, f"{path}.{k_str}")
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                if isinstance(item, (dict, list)):
                    _walk(item, f"{path}[{idx}]")

    _walk(payload, "$")
    # Deduplicate original snapshots while preserving order for concise audit logging
    unique_originals: list[dict[str, Any]] = []
    seen_orig: set[str] = set()
    for orig in originals:
        sig = json.dumps(orig, sort_keys=True, ensure_ascii=False)
        if sig not in seen_orig:
            seen_orig.add(sig)
            unique_originals.append(orig)
    return payload, {
        "rewritten": bool(targets),
        "targets": targets,
        "originals": unique_originals,
        "max_token_limit": max_token_limit,
        "token_threshold": eff_threshold,
        "checkpoint_model": eff_model,
    }


def resolve_generate_model_id(checkpoint_model: str, fallback: str = "gemini-2.5-flash-lite") -> str:
    """Convert an Antigravity checkpoint enum (e.g. MODEL_GOOGLE_GEMINI_2_5_FLASH_LITE) to a generateContent model ID."""
    raw = (checkpoint_model or "").strip()
    if not raw:
        return fallback
    upper = raw.upper()
    if upper.startswith("MODEL_GOOGLE_"):
        slug = upper[len("MODEL_GOOGLE_") :].lower().replace("_", "-")
        return re.sub(r"(?<=\d)-(?=\d)", ".", slug)
    if upper.startswith("MODEL_"):
        slug = upper[len("MODEL_") :].lower().replace("_", "-")
        return re.sub(r"(?<=\d)-(?=\d)", ".", slug)
    return raw


def is_native_checkpoint_request(contents: list[Any]) -> bool:
    """Detect whether the outgoing request is Antigravity's native session-summary checkpoint call."""
    if not isinstance(contents, list) or not contents:
        return False
    last = contents[-1]
    if not isinstance(last, dict):
        return False
    parts = last.get("parts")
    if not isinstance(parts, list):
        return False
    texts = [p.get("text", "") for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)]
    if not texts:
        return False
    last_lower = "\n".join(texts).lower()
    if "<user_request>" in last_lower:
        return False
    if "write a continuation summary" not in last_lower:
        return False
    return (
        "you have been working on the task described above" in last_lower
        or "wrap your response in <summary></summary> tags" in last_lower
    )


def guard_native_checkpoint_request(
    body: dict[str, Any],
    wrapper: dict[str, Any],
    contents: list[Any],
    *,
    target_model: str,
    thinking_mode: str = "auto",
) -> dict[str, Any]:
    """Force native checkpoint model & compatible thinkingConfig (prevents Gemini 2.5 400 on thinkingLevel)."""
    orig_model = str(body.get("model") or wrapper.get("model") or "")
    if not is_native_checkpoint_request(contents):
        return {"is_checkpoint": False, "forced": False, "orig_model": orig_model, "model": orig_model}

    eff_target = resolve_generate_model_id(target_model, fallback="") if target_model else ""
    forced = False
    final_model = orig_model
    if eff_target and orig_model.lower() != eff_target.lower():
        if "model" in body or wrapper is body:
            body["model"] = eff_target
        if "model" in wrapper and wrapper is not body:
            wrapper["model"] = eff_target
        forced = True
        final_model = eff_target

    mode = (thinking_mode or "auto").strip().lower()
    is_25 = "2.5" in final_model or "2-5" in final_model
    if isinstance(wrapper, dict):
        gc = wrapper.get("generationConfig")
        if is_25 or mode == "off":
            if isinstance(gc, dict) and "thinkingConfig" in gc:
                gc_dict = dict(gc)
                gc_dict.pop("thinkingConfig", None)
                wrapper["generationConfig"] = gc_dict
        elif mode == "low":
            gc_dict = dict(gc) if isinstance(gc, dict) else {}
            gc_dict["thinkingConfig"] = {"thinkingLevel": "LOW"}
            wrapper["generationConfig"] = gc_dict

    return {"is_checkpoint": True, "forced": forced, "orig_model": orig_model, "model": final_model}


_QUOTA_5H_RE = re.compile(r"(?i)(?:\b5\s*h(?:our)?s?\b|five[-_\s]?hour|short[-_\s]?term|\bsession\b)")
_QUOTA_1W_RE = re.compile(r"(?i)(?:\b1\s*w(?:eek)?\b|\b7\s*d(?:ay)?s?\b|weekly|long[-_\s]?term)")


def default_quota_state() -> dict[str, Any]:
    return {
        "updated_at": "",
        "sources_seen": [],
        "tier": {
            "id": "",
            "name": "",
            "description": "",
            "project": "",
            "credits_remaining": None,
            "credits": [],
        },
        "five_hour": {
            "available": False,
            "remaining_pct": None,
            "used_pct": None,
            "reset_at": "",
            "label": "5-Hour Tier",
            "description": "",
            "source": "",
            "buckets": [],
        },
        "one_week": {
            "available": False,
            "remaining_pct": None,
            "used_pct": None,
            "reset_at": "",
            "label": "1-Week Tier",
            "description": "",
            "source": "",
            "buckets": [],
        },
        "groups": [],
        "groups_updated_at": "",
        "models": [],
        "models_updated_at": "",
    }


def load_quota_state(mitm_dir: Path) -> dict[str, Any]:
    state = default_quota_state()
    path = mitm_dir / QUOTA_STATE_FILENAME
    if not path.is_file():
        return state
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return state
    if not isinstance(raw, dict):
        return state
    for key in (
        "updated_at",
        "sources_seen",
        "tier",
        "five_hour",
        "one_week",
        "groups",
        "groups_updated_at",
        "models",
        "models_updated_at",
    ):
        if key in raw and type(raw[key]) is type(state[key]):
            if isinstance(state[key], dict):
                merged = dict(state[key])
                merged.update(raw[key])
                state[key] = merged
            else:
                state[key] = raw[key]
    return state


def save_quota_state(mitm_dir: Path, state: dict[str, Any]) -> dict[str, Any]:
    mitm_dir.mkdir(parents=True, exist_ok=True)
    path = mitm_dir / QUOTA_STATE_FILENAME
    tmp_path = mitm_dir / f".{QUOTA_STATE_FILENAME}.tmp.{os.getpid()}"
    tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)
    return state


def _parse_rfc3339(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_remaining_fraction(obj: Any) -> float | None:
    if not isinstance(obj, dict):
        return None
    candidates: list[Any] = [obj.get("remainingFraction")]
    rem = obj.get("remaining")
    if isinstance(rem, dict):
        candidates.append(rem.get("remainingFraction"))
        candidates.append(rem.get("value"))
    elif isinstance(rem, (int, float)):
        candidates.append(rem)
    qi = obj.get("quotaInfo")
    if isinstance(qi, dict):
        candidates.append(qi.get("remainingFraction"))
    for val in candidates:
        if isinstance(val, bool):
            continue
        if isinstance(val, (int, float)):
            frac = float(val)
            if 0.0 <= frac <= 1.0:
                return frac
            if 1.0 < frac <= 100.0:
                return frac / 100.0
    return None


def _classify_quota_window(
    *,
    label: str = "",
    bucket_id: str = "",
    description: str = "",
    reset_at: str = "",
    now_dt: datetime,
) -> str:
    text = " ".join(part for part in (label, bucket_id, description) if part)
    if _QUOTA_5H_RE.search(text):
        return "5h"
    if _QUOTA_1W_RE.search(text):
        return "1w"
    reset_dt = _parse_rfc3339(reset_at)
    if reset_dt is not None:
        delta_hours = (reset_dt - now_dt).total_seconds() / 3600.0
        if 0.0 < delta_hours <= 6.5:
            return "5h"
        if 6.5 < delta_hours <= 192.0:
            return "1w"
    return "other"


def _normalize_bucket(
    raw_bucket: dict[str, Any],
    *,
    group_name: str = "",
    source: str = "",
    now_dt: datetime,
) -> dict[str, Any] | None:
    frac = _extract_remaining_fraction(raw_bucket)
    reset_at = str(
        raw_bucket.get("resetTime")
        or (raw_bucket.get("quotaInfo") or {}).get("resetTime")
        or ""
    ).strip()
    bucket_id = str(raw_bucket.get("bucketId") or raw_bucket.get("id") or "").strip()
    display_name = str(
        raw_bucket.get("displayName") or raw_bucket.get("label") or bucket_id or group_name
    ).strip()
    description = str(raw_bucket.get("description") or "").strip()
    disabled = bool(raw_bucket.get("disabled"))
    if frac is None and not reset_at:
        return None
    rem_pct = round(max(0.0, min(100.0, frac * 100.0)), 1) if frac is not None else None
    used_pct = round(100.0 - rem_pct, 1) if rem_pct is not None else None
    window = _classify_quota_window(
        label=f"{group_name} {display_name}".strip(),
        bucket_id=bucket_id,
        description=description,
        reset_at=reset_at,
        now_dt=now_dt,
    )
    return {
        "bucket_id": bucket_id,
        "display_name": display_name or "Quota",
        "group_name": group_name,
        "remaining_pct": rem_pct,
        "used_pct": used_pct,
        "reset_at": reset_at,
        "description": description,
        "disabled": disabled,
        "window": window,
        "source": source,
    }


def _extract_credits_list(container: Any) -> list[dict[str, Any]]:
    if not isinstance(container, dict):
        return []
    raw_credits = container.get("availableCredits")
    if isinstance(raw_credits, (int, float)) and not isinstance(raw_credits, bool):
        return [{"type": "AI_CREDITS", "amount": float(raw_credits)}]
    if not isinstance(raw_credits, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_credits:
        if not isinstance(item, dict):
            continue
        amt = item.get("creditAmount")
        if amt is None:
            amt = item.get("amount")
        if amt is None:
            amt = item.get("remaining")
        try:
            num = float(amt) if amt is not None else None
        except (TypeError, ValueError):
            num = None
        out.append({
            "type": str(item.get("creditType") or item.get("type") or "AI_CREDITS"),
            "amount": num,
            "minimum": item.get("minimumCreditAmountForUsage"),
        })
    return out


def extract_antigravity_quota(
    endpoint: str,
    payload: Any,
    *,
    now_ts: datetime | None = None,
) -> dict[str, Any]:
    """Extract normalized Antigravity quota, reset windows, and tier info from CloudCode responses."""
    now_dt = (now_ts or datetime.now(timezone.utc)).astimezone(timezone.utc)
    ep_lower = (endpoint or "").lower()
    ep_short = endpoint.split(":")[-1].split("/")[-1].split("?")[0] if endpoint else "unknown"
    result: dict[str, Any] = {
        "source": ep_short,
        "captured_at": now_dt.isoformat(),
    }
    if not isinstance(payload, dict):
        return result

    body = payload.get("response") if isinstance(payload.get("response"), dict) else payload

    if "retrieveuserquotasummary" in ep_lower or isinstance(body.get("groups"), list) or isinstance(body.get("buckets"), list):
        groups_out: list[dict[str, Any]] = []
        raw_groups = body.get("groups")
        if isinstance(raw_groups, list):
            for g in raw_groups:
                if not isinstance(g, dict):
                    continue
                g_name = str(g.get("displayName") or g.get("name") or "").strip()
                buckets_out: list[dict[str, Any]] = []
                for b in g.get("buckets") or []:
                    if isinstance(b, dict):
                        nb = _normalize_bucket(b, group_name=g_name, source=ep_short, now_dt=now_dt)
                        if nb is not None:
                            buckets_out.append(nb)
                if buckets_out or g_name:
                    groups_out.append({"display_name": g_name, "buckets": buckets_out})
        elif isinstance(body.get("buckets"), list):
            buckets_out = []
            for b in body["buckets"]:
                if isinstance(b, dict):
                    nb = _normalize_bucket(b, group_name="", source=ep_short, now_dt=now_dt)
                    if nb is not None:
                        buckets_out.append(nb)
            if buckets_out:
                groups_out.append({"display_name": "Quota", "buckets": buckets_out})
        if groups_out:
            result["groups"] = groups_out

    if "fetchavailablemodels" in ep_lower or isinstance(body.get("models"), (dict, list)):
        models_out: list[dict[str, Any]] = []
        raw_models = body.get("models")
        items: list[tuple[str, dict[str, Any]]] = []
        if isinstance(raw_models, dict):
            items = [(str(k), v) for k, v in raw_models.items() if isinstance(v, dict)]
        elif isinstance(raw_models, list):
            items = [
                (str(v.get("model") or v.get("modelId") or v.get("name") or idx), v)
                for idx, v in enumerate(raw_models)
                if isinstance(v, dict)
            ]
        for model_id, m in items:
            if m.get("disabled"):
                continue
            qi = m.get("quotaInfo")
            if not isinstance(qi, dict):
                continue
            frac = _extract_remaining_fraction(qi)
            reset_at = str(qi.get("resetTime") or "").strip()
            if frac is None and not reset_at:
                continue
            label = str(m.get("displayName") or m.get("label") or model_id).strip()
            rem_pct = round(max(0.0, min(100.0, frac * 100.0)), 1) if frac is not None else None
            used_pct = round(100.0 - rem_pct, 1) if rem_pct is not None else None
            window = _classify_quota_window(
                label=label,
                bucket_id=model_id,
                description=str(m.get("tagDescription") or m.get("tagTitle") or ""),
                reset_at=reset_at,
                now_dt=now_dt,
            )
            models_out.append({
                "model_id": model_id,
                "display_name": label,
                "remaining_pct": rem_pct,
                "used_pct": used_pct,
                "reset_at": reset_at,
                "window": window,
                "source": ep_short,
            })
        if models_out:
            models_out.sort(
                key=lambda x: (
                    x["remaining_pct"] if x["remaining_pct"] is not None else 999.0,
                    x["display_name"],
                )
            )
            result["models"] = models_out

    if "loadcodeassist" in ep_lower or "paidTier" in body or "currentTier" in body:
        tier_obj = body.get("paidTier") if isinstance(body.get("paidTier"), dict) else body.get("currentTier")
        if isinstance(tier_obj, dict) or body.get("cloudaicompanionProject") or "availableCredits" in body:
            t_dict = tier_obj if isinstance(tier_obj, dict) else {}
            credits = (
                _extract_credits_list(body.get("paidTier"))
                or _extract_credits_list(body.get("currentTier"))
                or _extract_credits_list(body)
            )
            nums = [c["amount"] for c in credits if c.get("amount") is not None]
            result["tier"] = {
                "id": str(t_dict.get("id") or "").strip(),
                "name": str(t_dict.get("name") or t_dict.get("id") or "").strip(),
                "description": str(t_dict.get("description") or "").strip(),
                "project": str(body.get("cloudaicompanionProject") or "").strip(),
                "credits_remaining": round(sum(nums), 2) if nums else None,
                "credits": credits,
            }

    return result


def _summarize_window_meter(
    buckets: list[dict[str, Any]],
    *,
    default_label: str,
) -> dict[str, Any]:
    active = [b for b in buckets if not b.get("disabled") and b.get("remaining_pct") is not None]
    if not active:
        return {
            "available": False,
            "remaining_pct": None,
            "used_pct": None,
            "reset_at": "",
            "label": default_label,
            "description": "",
            "source": "",
            "buckets": [],
        }
    tightest = min(active, key=lambda b: float(b["remaining_pct"]))
    rem_pct = float(tightest["remaining_pct"])
    grp = str(tightest.get("group_name") or "").strip()
    disp = str(tightest.get("display_name") or default_label).strip()
    lbl = f"{grp} · {disp}" if (grp and grp.lower() not in disp.lower()) else disp
    return {
        "available": True,
        "remaining_pct": rem_pct,
        "used_pct": round(max(0.0, 100.0 - rem_pct), 1),
        "reset_at": str(tightest.get("reset_at") or ""),
        "label": lbl,
        "description": str(tightest.get("description") or ""),
        "source": str(tightest.get("source") or ""),
        "buckets": active[:12],
    }


def merge_quota_state(
    existing: dict[str, Any] | None,
    update: dict[str, Any],
    *,
    now_ts: datetime | None = None,
) -> dict[str, Any]:
    """Merge an endpoint quota capture into persisted quota_state and recompute 5h/1w meters."""
    state = default_quota_state()
    if isinstance(existing, dict):
        for key in state:
            if key in existing and type(existing[key]) is type(state[key]):
                if isinstance(state[key], dict):
                    merged = dict(state[key])
                    merged.update(existing[key])
                    state[key] = merged
                else:
                    state[key] = existing[key]

    now_dt = (now_ts or datetime.now(timezone.utc)).astimezone(timezone.utc)
    captured_at = str(update.get("captured_at") or now_dt.isoformat())
    state["updated_at"] = captured_at
    src = str(update.get("source") or "").strip()
    if src:
        seen = [str(s) for s in state.get("sources_seen", []) if s != src]
        seen.append(src)
        state["sources_seen"] = seen[-8:]

    if isinstance(update.get("tier"), dict):
        tier = dict(state["tier"])
        for k, v in update["tier"].items():
            if v not in ("", None, []):
                tier[k] = v
        state["tier"] = tier
    if isinstance(update.get("groups"), list):
        state["groups"] = update["groups"]
        state["groups_updated_at"] = captured_at
    if isinstance(update.get("models"), list):
        state["models"] = update["models"]
        state["models_updated_at"] = captured_at

    # Reclassify all known buckets/models at current timestamp so reset windows stay fresh
    group_buckets: list[dict[str, Any]] = []
    for grp in state.get("groups", []):
        if not isinstance(grp, dict):
            continue
        for b in grp.get("buckets") or []:
            if isinstance(b, dict):
                b_copy = dict(b)
                classified = _classify_quota_window(
                    label=f"{b_copy.get('group_name', '')} {b_copy.get('display_name', '')}".strip(),
                    bucket_id=str(b_copy.get("bucket_id") or ""),
                    description=str(b_copy.get("description") or ""),
                    reset_at=str(b_copy.get("reset_at") or ""),
                    now_dt=now_dt,
                )
                if classified != "other" or not b_copy.get("window"):
                    b_copy["window"] = classified
                group_buckets.append(b_copy)

    model_buckets: list[dict[str, Any]] = []
    for m in state.get("models", []):
        if not isinstance(m, dict):
            continue
        classified = _classify_quota_window(
            label=str(m.get("display_name") or ""),
            bucket_id=str(m.get("model_id") or ""),
            description="",
            reset_at=str(m.get("reset_at") or ""),
            now_dt=now_dt,
        )
        m_copy = {
            "bucket_id": str(m.get("model_id") or ""),
            "display_name": str(m.get("display_name") or m.get("model_id") or ""),
            "group_name": "Models",
            "remaining_pct": m.get("remaining_pct"),
            "used_pct": m.get("used_pct"),
            "reset_at": str(m.get("reset_at") or ""),
            "description": "",
            "disabled": False,
            "window": classified if (classified != "other" or not m.get("window")) else m.get("window"),
            "source": str(m.get("source") or "fetchAvailableModels"),
        }
        model_buckets.append(m_copy)

    groups_dt = _parse_rfc3339(str(state.get("groups_updated_at") or ""))
    models_dt = _parse_rfc3339(str(state.get("models_updated_at") or ""))
    models_is_newer = models_dt is not None and (groups_dt is None or models_dt > groups_dt)

    g_5h = [b for b in group_buckets if b.get("window") == "5h"]
    m_5h = [b for b in model_buckets if b.get("window") == "5h"]
    b_5h = m_5h if (models_is_newer and m_5h) else (g_5h or m_5h)

    g_1w = [b for b in group_buckets if b.get("window") == "1w"]
    m_1w = [b for b in model_buckets if b.get("window") == "1w"]
    b_1w = m_1w if (models_is_newer and m_1w) else (g_1w or m_1w)

    state["five_hour"] = _summarize_window_meter(b_5h, default_label="5-Hour Tier")
    state["one_week"] = _summarize_window_meter(b_1w, default_label="1-Week Tier")
    return state
