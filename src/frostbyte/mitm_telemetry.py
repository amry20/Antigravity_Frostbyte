"""Response usage telemetry and request generationConfig shaping for the MITM proxy."""

from __future__ import annotations

import hashlib
import json
import os
import re
import zlib
from pathlib import Path
from typing import Any

SHAPING_CONFIG_FILENAME = "shaping_config.json"
_CONTEXT_CONFIG_KEYS = ("systemInstruction", "tools", "toolConfig")

_ERROR_TEXT_RE = re.compile(
    r"(?i)\b(?:error|exception|traceback|assertionerror|failed|fatal|panic|errno|exit\s+code\s+[1-9]\d*|denied|timeout)\b"
)
_THINKING_LEVEL_RANK = {"MINIMAL": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3}
_CONTENT_READ_TOOL_NAMES = frozenset({
    "read_file",
    "view_file",
    "sqz_read_file",
    "get_code_snippet",
    "read_resource",
})


def is_ide_helper_turn(messages: int, model: str, thinking_level: str | None) -> bool:
    """Detect short single-turn IDE helper calls (e.g. flash-lite MINIMAL or sonar)."""
    if messages > 1:
        return False
    m = (model or "").lower()
    tl = (thinking_level or "").upper()
    return "flash-lite" in m or "sonar" in m or tl == "MINIMAL"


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

    has_tool_resp = False
    for p in parts:
        if not isinstance(p, dict) or "functionResponse" not in p:
            continue
        has_tool_resp = True
        fr = p.get("functionResponse")
        tool_name = str(fr.get("name") or "").strip().lower() if isinstance(fr, dict) else ""
        if ":" in tool_name:
            tool_name = tool_name.rsplit(":", 1)[-1]
        is_content_read = tool_name in _CONTENT_READ_TOOL_NAMES
        resp = fr.get("response") if isinstance(fr, dict) else None
        if isinstance(resp, dict):
            if resp.get("error") or resp.get("is_error") or str(resp.get("status", "")).lower() == "error":
                return "tool_error"
            if is_content_read:
                continue
            try:
                serialized = json.dumps(resp, ensure_ascii=False)[:4000]
            except (TypeError, ValueError):
                serialized = str(resp)[:4000]
            if _ERROR_TEXT_RE.search(serialized):
                return "tool_error"
        elif isinstance(resp, str) and not is_content_read and _ERROR_TEXT_RE.search(resp[:4000]):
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


def default_shaping_config() -> dict[str, Any]:
    """Return baseline shaping config from environment variables."""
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
        "compact_mode": (
            "llm_fallback"
            if os.environ.get("FROSTBYTE_MITM_COMPACT_MODE", "deterministic").strip().lower() == "llm_fallback"
            else "deterministic"
        ),
        "compact_llm_model": os.environ.get("FROSTBYTE_MITM_COMPACT_LLM_MODEL", "gemini-3.5-flash-lite").strip()
        or "gemini-3.5-flash-lite",
        "compact_min_messages": max(10, int(os.environ.get("FROSTBYTE_MITM_COMPACT_MIN_MESSAGES", "56"))),
        "compact_min_chars": max(20_000, int(os.environ.get("FROSTBYTE_MITM_COMPACT_MIN_CHARS", "160000"))),
        "compact_summary_budget": max(2_000, int(os.environ.get("FROSTBYTE_MITM_COMPACT_SUMMARY_BUDGET", "5000"))),
    }


def _merge_shaping_overrides(base: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    cfg = dict(base)
    if isinstance(raw.get("adaptive_thinking"), bool):
        cfg["adaptive_thinking"] = raw["adaptive_thinking"]
    if isinstance(raw.get("auto_compact"), bool):
        cfg["auto_compact"] = raw["auto_compact"]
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
    }
    for int_key, minimum in compact_bounds.items():
        val = raw.get(int_key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= minimum:
            cfg[int_key] = val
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
