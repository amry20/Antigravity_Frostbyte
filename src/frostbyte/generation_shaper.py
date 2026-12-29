"""GenShaper: inspect and shape generationConfig, thinking, and native checkpointer settings."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from .state_store import atomic_write_json, read_json_dict

SHAPING_CONFIG_FILENAME = "shaping_config.json"
SHAPING_CONFIG_SCHEMA_VERSION = 2
_LEGACY_V1_DEFAULTS: dict[str, Any] = {
    "post_compact_bundle_max_chars": 56_000,
    "post_compact_tail_turns": 5,
    "presend_condense_min_chars": 4096,
}

_ERROR_TEXT_RE = re.compile(
    r"(?i)\b(?:error|exception|traceback|assertionerror|failed|fatal|panic|errno|exit\s+code\s+[1-9]\d*|denied|timeout)\b"
)
# Strict tool-failure signals used ONLY by classify_turn_kind. The broad
# _ERROR_TEXT_RE (kept for other telemetry) over-triggers on benign tool output
# that merely contains the words "error/failed/timeout/denied" or a non-zero exit
# code from grep/git - which inflated tool_error_streak and fired spurious reviewer
# consults. classify_turn_kind must react only to GENUINE tool failures.
_TOOL_FAIL_TEXT_RE = re.compile(
    r"(?i)(traceback \(most recent call last\)"
    r"|command not found|not recognized as an internal or external command"
    r"|no such file or directory|file not found|cannot find the path"
    r"|permission denied"
    r"|(?:module|import|syntax|indentation|assertion|filenotfound|isadirectory"
    r"|notadirectory|isnotadirectory)error"
    r"|fatal error|\bpanic:|\berrno\s*\d+)"
)
# Denials emitted by FrostByte's OWN pre-execution gate are not executor tool
# failures. Counting them as tool_error made the gate's correct "no" raise the
# streak and trigger a reviewer consult about a "loop" that never happened.
_GATE_DENY_RE = re.compile(
    r"(?i)(pre-execution .{0,24}gate|write-lock|awaiting agree from"
    r"|contract sign-off missing|plan gate|blocked file mutation"
    r"|do not edit until|frostbyte .{0,16}(?:gate|blocked|denied))"
)
# Local pre-apply validation rejections from FrostByte's own edit pipeline are
# not executor/infra failures: they are deterministic "fix the descriptor/read
# first" feedback. Counting them as tool_error inflated tool_error_streak and
# triggered consults, while the actual cost is the rejected edit payload.
_LOCAL_VALIDATION_RE = re.compile(
    r"(?i)(atomic validation failed|read-before-edit gate"
    r"|syntax validation failed|import validation failed"
    r"|member/kwarg validation failed|scope/control-flow validation failed"
    r"|edit validation failed"
    r"|target matched \d+ times|overlapping line ranges"
    r"|edit #\d+[^\n]{0,120}target not found"
    r"|gate\s*#\d+\s*\((?:undefined name|unreachable code|duplicate dict key|local import))"
)
_THINKING_LEVEL_RANK = {"MINIMAL": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3}
from .tool_policy import CONTENT_READ_TOOLS as _CONTENT_READ_TOOL_NAMES
_BENIGN_ZERO_ERR_RE = re.compile(
    r"(?i)\b(?:0|no)\s+(?:errors?|failed|failures?)\b"
    r"|(?:\\?[\"'])?\b(?:errors?|failed|failures?)\b(?:\\?[\"'])?\s*[=:]\s*(?:0|none|false|null|\[\]|\\?['\"]replace\\?['\"])"
)
_BENIGN_EXIT_ZERO_RE = re.compile(
    r"(?i)^\s*(?:"
    r"exit\s+0(?:\s*[·|\-:\n]|$)"
    r"|\[(?:fb_diagnose|fb_apply_edits\s+verify)\s+PASS\b"
    r"|Applied\s+\d+\s+edit\(s\)[^\n]*\r?\nverify\s+exit=0\b"
    r")"
)


def _extract_tool_output_text(resp: Any) -> str:
    if isinstance(resp, str):
        return resp
    if isinstance(resp, dict):
        for key in ("output", "text", "result", "content", "stdout"):
            val = resp.get(key)
            if isinstance(val, str) and val.strip():
                return val
    return ""


def classify_turn_kind(contents: list[Any]) -> str:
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
            err_flag = bool(
                resp.get("error")
                or resp.get("is_error")
                or resp.get("isError")
                or str(resp.get("status", "")).lower() == "error"
            )
            if err_flag:
                try:
                    serialized_err = json.dumps(resp, ensure_ascii=False)[:4000]
                except (TypeError, ValueError):
                    serialized_err = str(resp)[:4000]
                if _LOCAL_VALIDATION_RE.search(serialized_err) or _GATE_DENY_RE.search(serialized_err):
                    continue
                return "tool_error"
            if is_content_read:
                continue
            if resp.get("exit_code") == 0 or resp.get("returncode") == 0:
                continue
            plain_out = _extract_tool_output_text(resp)
            if plain_out and _BENIGN_EXIT_ZERO_RE.match(plain_out[:300]):
                continue
            try:
                serialized = json.dumps(resp, ensure_ascii=False)[:4000]
            except (TypeError, ValueError):
                serialized = str(resp)[:4000]
            cleaned = _BENIGN_ZERO_ERR_RE.sub("", serialized)
            if _GATE_DENY_RE.search(cleaned) or _LOCAL_VALIDATION_RE.search(cleaned):
                continue
            if _TOOL_FAIL_TEXT_RE.search(cleaned):
                return "tool_error"
        elif isinstance(resp, str) and not is_content_read:
            if _BENIGN_EXIT_ZERO_RE.match(resp[:300]):
                continue
            cleaned_s = _BENIGN_ZERO_ERR_RE.sub("", resp[:4000])
            if _GATE_DENY_RE.search(cleaned_s) or _LOCAL_VALIDATION_RE.search(cleaned_s):
                continue
            if _TOOL_FAIL_TEXT_RE.search(cleaned_s):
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


def shape_helper_generation_config(wrapper: dict[str, Any], *, model: str = "") -> dict[str, Any]:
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
    model_str = str(model or wrapper.get("model") or "").lower()
    if "2.5" in model_str or "2-5" in model_str:
        # Gemini 2.5 rejects thinkingLevel with HTTP 400, and deleting thinkingConfig
        # re-enables dynamic thinking (-1). Set thinkingBudget=0 instead (no-op if already 0).
        if cur_level is None and cur_budget == 0 and set(tc_dict.keys()) == {"thinkingBudget"}:
            return result
        gc_dict["thinkingConfig"] = {"thinkingBudget": 0}
        wrapper["generationConfig"] = gc_dict
        updated = inspect_generation_config(wrapper)
        result.update(
            shaped=True,
            reason="gemini-2.5:thinkingBudget=0",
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


_CODEX_EFFORT_RANK = {"minimal": 0, "low": 1, "medium": 2, "high": 3, "xhigh": 4}


def inspect_codex_generation_config(body: dict[str, Any]) -> dict[str, Any]:
    """Extract safe reasoning/output-cap metadata from a Codex Responses or Chat body."""
    if not isinstance(body, dict):
        return {
            "keys": [],
            "max_output_tokens": None,
            "thinking_budget": None,
            "thinking_level": None,
        }
    reasoning = body.get("reasoning")
    effort: str | None = None
    if isinstance(reasoning, dict) and isinstance(reasoning.get("effort"), str):
        effort = reasoning["effort"].strip().lower() or None
    elif isinstance(body.get("reasoning_effort"), str):
        effort = body["reasoning_effort"].strip().lower() or None
    max_tok = None
    for k in ("max_output_tokens", "max_completion_tokens", "max_tokens"):
        val = body.get(k)
        if isinstance(val, int) and not isinstance(val, bool):
            max_tok = val
            break
    keys = [
        k
        for k in ("reasoning", "reasoning_effort", "max_output_tokens", "max_completion_tokens", "max_tokens", "verbosity", "text")
        if k in body
    ]
    return {
        "keys": keys,
        "max_output_tokens": max_tok,
        "thinking_budget": None,
        "thinking_level": effort.upper() if effort else None,
    }


def shape_codex_generation_config(
    body: dict[str, Any],
    contents: list[Any],
    *,
    adaptive_thinking: bool = False,
    routine_thinking_level: str = "LOW",
    max_output_tokens_cap: int = 0,
    host: str = "",
) -> dict[str, Any]:
    """Optionally cap reasoning.effort and output tokens on a Codex request body."""
    turn_kind = classify_turn_kind(contents)
    info = inspect_codex_generation_config(body)
    result: dict[str, Any] = {
        "shaped": False,
        "turn_kind": turn_kind,
        "reason": "",
        "thinking_budget": info["thinking_budget"],
        "thinking_level": info["thinking_level"],
        "max_output_tokens": info["max_output_tokens"],
    }
    if not isinstance(body, dict):
        return result

    reasons: list[str] = []
    target_effort = (routine_thinking_level or "LOW").strip().lower()
    if target_effort not in _CODEX_EFFORT_RANK:
        target_effort = "low"

    # 1. Adaptive reasoning.effort shaping on routine tool turns
    if adaptive_thinking and turn_kind == "routine_tool":
        reasoning = body.get("reasoning")
        if isinstance(reasoning, dict) and isinstance(reasoning.get("effort"), str):
            cur_eff = reasoning["effort"].strip().lower()
            if cur_eff in _CODEX_EFFORT_RANK and _CODEX_EFFORT_RANK[cur_eff] > _CODEX_EFFORT_RANK[target_effort]:
                new_r = dict(reasoning)
                new_r["effort"] = target_effort
                body["reasoning"] = new_r
                reasons.append(f"reasoning.effort:{cur_eff}->{target_effort}")
        elif isinstance(body.get("reasoning_effort"), str):
            cur_eff = body["reasoning_effort"].strip().lower()
            if cur_eff in _CODEX_EFFORT_RANK and _CODEX_EFFORT_RANK[cur_eff] > _CODEX_EFFORT_RANK[target_effort]:
                body["reasoning_effort"] = target_effort
                reasons.append(f"reasoning_effort:{cur_eff}->{target_effort}")

    # 2. Max output tokens guardrail
    if max_output_tokens_cap > 0:
        capped = False
        for k in ("max_output_tokens", "max_completion_tokens", "max_tokens"):
            cur_max = body.get(k)
            if isinstance(cur_max, int) and not isinstance(cur_max, bool) and cur_max > max_output_tokens_cap:
                body[k] = max_output_tokens_cap
                reasons.append(f"{k}:{cur_max}->{max_output_tokens_cap}")
                capped = True
                break
        if (
            not capped
            and "api.openai.com" in (host or "").lower()
            and ("input" in body or "instructions" in body)
            and "max_output_tokens" not in body
        ):
            body["max_output_tokens"] = max_output_tokens_cap
            reasons.append(f"max_output_tokens:set->{max_output_tokens_cap}")

    if reasons:
        updated = inspect_codex_generation_config(body)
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
    env_disabled_raw = os.environ.get("FROSTBYTE_MITM_DISABLED_PROMPT_COMPONENTS")
    if env_disabled_raw is None:
        env_disabled = [
            "sys:artifacts",
            "sys:featured_plugins",
            "sys:guidelines",
            "sys:messaging",
            "tool:search_marketplace",
            "tool:swarm",
        ]
    else:
        env_disabled = [
            x.strip()
            for x in env_disabled_raw.split(",")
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
        "auto_compact": os.environ.get("FROSTBYTE_MITM_AUTO_COMPACT", "0").strip().lower()
        in {"1", "true", "yes", "on"},
        "drop_old_thoughts": os.environ.get("FROSTBYTE_MITM_DROP_OLD_THOUGHTS", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "compactor_priority": (
            os.environ.get("FROSTBYTE_MITM_COMPACTOR_PRIORITY", "native_only").strip().lower()
            if os.environ.get("FROSTBYTE_MITM_COMPACTOR_PRIORITY", "native_only").strip().lower()
            in {"frostbyte_first", "native_first", "frostbyte_only", "native_only", "off"}
            else "native_only"
        ),
        "compact_mode": (
            "deterministic"
            if os.environ.get("FROSTBYTE_MITM_COMPACT_MODE", "llm_fallback").strip().lower() == "deterministic"
            else "llm_fallback"
        ),
        "compact_llm_model": os.environ.get("FROSTBYTE_MITM_COMPACT_LLM_MODEL", "gemini-3-flash").strip()
        or "gemini-3-flash",
        "compact_min_messages": max(10, int(os.environ.get("FROSTBYTE_MITM_COMPACT_MIN_MESSAGES", "96"))),
        "compact_min_chars": max(20_000, int(os.environ.get("FROSTBYTE_MITM_COMPACT_MIN_CHARS", "420000"))),
        "compact_min_savings_ratio": max(
            1.0, float(os.environ.get("FROSTBYTE_MITM_COMPACT_MIN_SAVINGS_RATIO", "3.0"))
        ),
        "idle_compact_ttl_sec": max(0, int(os.environ.get("FROSTBYTE_MITM_IDLE_COMPACT_TTL_SEC", "0"))),
        "idle_compact_min_chars": max(20_000, int(os.environ.get("FROSTBYTE_MITM_IDLE_COMPACT_MIN_CHARS", "140000"))),
        "restart_compact": os.environ.get("FROSTBYTE_MITM_RESTART_COMPACT", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "restart_compact_min_idle_sec": max(
            0, int(os.environ.get("FROSTBYTE_MITM_RESTART_COMPACT_MIN_IDLE_SEC", "240"))
        ),
        "verify_compact": os.environ.get("FROSTBYTE_MITM_VERIFY_COMPACT", "0").strip().lower()
        in {"1", "true", "yes", "on"},
        "verify_compact_min_chars": max(
            16_000, int(os.environ.get("FROSTBYTE_MITM_VERIFY_COMPACT_MIN_CHARS", "100000"))
        ),
        "verify_compact_min_messages": max(
            6, int(os.environ.get("FROSTBYTE_MITM_VERIFY_COMPACT_MIN_MESSAGES", "12"))
        ),
        "verify_compact_cooldown_sec": max(
            0, int(os.environ.get("FROSTBYTE_MITM_VERIFY_COMPACT_COOLDOWN_SEC", "180"))
        ),
        "speculative_precompact": os.environ.get("FROSTBYTE_MITM_SPECULATIVE_PRECOMPACT", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "speculative_precompact_pct": max(
            50, min(95, int(os.environ.get("FROSTBYTE_MITM_SPECULATIVE_PRECOMPACT_PCT", "80")))
        ),
        "prune_idle_skills": os.environ.get("FROSTBYTE_MITM_PRUNE_IDLE_SKILLS", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "compact_summary_budget": max(2_000, int(os.environ.get("FROSTBYTE_MITM_COMPACT_SUMMARY_BUDGET", "12000"))),
        "compact_keep_recent_turns": max(0, int(os.environ.get("FROSTBYTE_MITM_COMPACT_KEEP_RECENT_TURNS", "8"))),
        "native_checkpoint_max_tokens": max(
            0, int(os.environ.get("FROSTBYTE_MITM_NATIVE_CHECKPOINT_MAX_TOKENS", "140000"))
        ),
        "native_checkpoint_token_threshold": max(
            0, int(os.environ.get("FROSTBYTE_MITM_NATIVE_CHECKPOINT_TOKEN_THRESHOLD", "90000"))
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
        "native_checkpoint_strip_snapshots": os.environ.get(
            "FROSTBYTE_MITM_NATIVE_CHECKPOINT_STRIP_SNAPSHOTS", "1"
        ).strip().lower()
        in {"1", "true", "yes", "on"},
        "ambient_skill_desc_max_chars": (
            lambda v: 0 if v == 0 else max(40, v)
        )(max(0, int(os.environ.get("FROSTBYTE_MITM_AMBIENT_SKILL_DESC_MAX_CHARS", "160")))),
        "disabled_prompt_components": _normalize_disabled_components(env_disabled),
        "codex_strict_strip": False,
        "minify_tool_schemas": os.environ.get("FROSTBYTE_MITM_MINIFY_TOOL_SCHEMAS", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "compact_manifests": os.environ.get("FROSTBYTE_MITM_COMPACT_MANIFESTS", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "tool_desc_max_chars": max(
            40, int(os.environ.get("FROSTBYTE_MITM_TOOL_DESC_MAX_CHARS", "240"))
        ),
        "presend_condense_min_chars": max(
            0, int(os.environ.get("FROSTBYTE_MITM_PRESEND_CONDENSE_MIN_CHARS", "12288"))
        ),
        "tail_read_dedup": os.environ.get("FROSTBYTE_MITM_TAIL_READ_DEDUP", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "model_condense_enabled": os.environ.get("FROSTBYTE_MITM_MODEL_CONDENSE", "0").strip().lower()
        in {"1", "true", "yes", "on"},
        "model_condense_min_chars": max(
            0, int(os.environ.get("FROSTBYTE_MITM_MODEL_CONDENSE_MIN_CHARS", "12000"))
        ),
        "model_condense_budget": max(
            300, int(os.environ.get("FROSTBYTE_MITM_MODEL_CONDENSE_BUDGET", "4000"))
        ),
        "model_condense_mode": (
            "llm_fallback"
            if os.environ.get("FROSTBYTE_MITM_MODEL_CONDENSE_MODE", "deterministic").strip().lower()
            == "llm_fallback"
            else "deterministic"
        ),
        "frostshield_enabled": os.environ.get("FROSTBYTE_SHIELD", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "frostshield_checkpoint_preslim": os.environ.get("FROSTBYTE_SHIELD_CHECKPOINT_PRESLIM", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "frostshield_checkpoint_keep_tail_msgs": max(
            4, int(os.environ.get("FROSTBYTE_SHIELD_CHECKPOINT_KEEP_TAIL_MSGS", "16"))
        ),
        "frostshield_checkpoint_min_chars": max(
            20_000, int(os.environ.get("FROSTBYTE_SHIELD_CHECKPOINT_MIN_CHARS", "120000"))
        ),
        "frostshield_ground_truth": os.environ.get("FROSTBYTE_SHIELD_GROUND_TRUTH", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "frostshield_archive_tool_args": os.environ.get("FROSTBYTE_SHIELD_ARCHIVE_TOOL_ARGS", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "frostshield_archive_tool_args_min_chars": max(
            400, int(os.environ.get("FROSTBYTE_SHIELD_ARCHIVE_TOOL_ARGS_MIN_CHARS", "1500"))
        ),
        "frostshield_archive_tool_args_keep_tail_msgs": max(
            8, int(os.environ.get("FROSTBYTE_SHIELD_ARCHIVE_TOOL_ARGS_KEEP_TAIL_MSGS", "32"))
        ),
        "frostshield_auto_slice_read": os.environ.get("FROSTBYTE_GUARD_AUTO_SLICE_READ", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "post_compact_continuity_enabled": os.environ.get("FROSTBYTE_POST_COMPACT_CONTINUITY", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "post_compact_bundle_max_chars": max(
            0, int(os.environ.get("FROSTBYTE_POST_COMPACT_BUNDLE_MAX_CHARS", "10000"))
        ),
        "post_compact_tail_turns": max(
            1, min(12, int(os.environ.get("FROSTBYTE_POST_COMPACT_TAIL_TURNS", "3")))
        ),
        "model_condense_llm_model": os.environ.get("FROSTBYTE_MITM_MODEL_CONDENSE_MODEL", "gemini-2.5-flash-lite").strip()
        or "gemini-2.5-flash-lite",
        "model_condense_thinking_budget": max(
            0, int(os.environ.get("FROSTBYTE_MITM_MODEL_CONDENSE_THINKING_BUDGET", "0"))
        ),
        "pin_system_instruction": os.environ.get("FROSTBYTE_MITM_PIN_SYSTEM_INSTRUCTION", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "defer_component_changes": os.environ.get("FROSTBYTE_MITM_DEFER_COMPONENT_CHANGES", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "relocate_dynamic_sys_tags": os.environ.get("FROSTBYTE_MITM_RELOCATE_DYNAMIC_SYS_TAGS", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "externalize_large_responses": os.environ.get("FROSTBYTE_MITM_EXTERNALIZE_RESPONSES", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "externalize_min_bytes": max(4096, int(os.environ.get("FROSTBYTE_MITM_EXTERNALIZE_MIN_BYTES", "32768"))),
        "externalize_preserve_latest": os.environ.get("FROSTBYTE_MITM_EXTERNALIZE_PRESERVE_LATEST", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "codex_chain_reset_enabled": os.environ.get("FROSTBYTE_CODEX_CHAIN_RESET", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "codex_chain_reset_token_threshold": max(
            20_000, int(os.environ.get("FROSTBYTE_CODEX_CHAIN_RESET_TOKENS", "120000"))
        ),
        "codex_chain_reset_min_delta_turns": max(
            4, int(os.environ.get("FROSTBYTE_CODEX_CHAIN_RESET_DELTA_TURNS", "24"))
        ),
        "codex_chain_reset_idle_sec": max(0, int(os.environ.get("FROSTBYTE_CODEX_CHAIN_RESET_IDLE_SEC", "660"))),
        "codex_chain_reset_keep_recent_turns": max(
            1, int(os.environ.get("FROSTBYTE_CODEX_CHAIN_RESET_KEEP_RECENT", "4"))
        ),
        "codex_chain_reset_summary_model": os.environ.get(
            "FROSTBYTE_CODEX_CHAIN_RESET_MODEL", "gpt-6-luna"
        ).strip()
        or "gpt-6-luna",
        "codex_chain_reset_llm_enabled": os.environ.get("FROSTBYTE_CODEX_CHAIN_RESET_LLM", "1").strip().lower()
        in {"1", "true", "yes", "on"},
        "codex_chain_reset_summary_budget": max(
            2_000, int(os.environ.get("FROSTBYTE_CODEX_CHAIN_RESET_SUMMARY_BUDGET", "8000"))
        ),
        "bg_verifier_enabled": os.environ.get("FROSTBYTE_BG_VERIFIER", "1").strip().lower()
        not in {"0", "false", "no", "off"},
        "prompt_improve_mode": (
            "off"
            if os.environ.get("FROSTBYTE_PROMPT_IMPROVE", "prefix").strip().lower() in {"off", "0", "false", "no"}
            else (
                "auto"
                if os.environ.get("FROSTBYTE_PROMPT_IMPROVE", "prefix").strip().lower() == "auto"
                else "prefix"
            )
        ),
        "prompt_improve_model": (
            os.environ.get("FROSTBYTE_PROMPT_IMPROVE_MODEL", "").strip() or "gemini-3.5-flash-lite"
        ),
    }

def _merge_shaping_overrides(base: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    cfg = dict(base)
    if isinstance(raw.get("adaptive_thinking"), bool):
        cfg["adaptive_thinking"] = raw["adaptive_thinking"]
    if isinstance(raw.get("auto_compact"), bool):
        cfg["auto_compact"] = raw["auto_compact"]
    if isinstance(raw.get("restart_compact"), bool):
        cfg["restart_compact"] = raw["restart_compact"]
    if isinstance(raw.get("prune_idle_skills"), bool):
        cfg["prune_idle_skills"] = raw["prune_idle_skills"]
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
    pi_mode = raw.get("prompt_improve_mode")
    if isinstance(pi_mode, str) and pi_mode.strip().lower() in {"off", "prefix", "auto"}:
        cfg["prompt_improve_mode"] = pi_mode.strip().lower()
    pi_model = raw.get("prompt_improve_model")
    if isinstance(pi_model, str) and pi_model.strip():
        cfg["prompt_improve_model"] = pi_model.strip()[:120]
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
        "ambient_skill_desc_max_chars": 40,
    }
    idle_ttl = raw.get("idle_compact_ttl_sec")
    if isinstance(idle_ttl, int) and not isinstance(idle_ttl, bool) and (idle_ttl == 0 or idle_ttl >= 60):
        cfg["idle_compact_ttl_sec"] = idle_ttl
    idle_min_c = raw.get("idle_compact_min_chars")
    if isinstance(idle_min_c, int) and not isinstance(idle_min_c, bool) and idle_min_c >= 20_000:
        cfg["idle_compact_min_chars"] = idle_min_c
    rc_min_idle = raw.get("restart_compact_min_idle_sec")
    if isinstance(rc_min_idle, int) and not isinstance(rc_min_idle, bool) and (rc_min_idle == 0 or rc_min_idle >= 60):
        cfg["restart_compact_min_idle_sec"] = rc_min_idle
    if isinstance(raw.get("verify_compact"), bool):
        cfg["verify_compact"] = raw["verify_compact"]
    vc_min_c = raw.get("verify_compact_min_chars")
    if isinstance(vc_min_c, int) and not isinstance(vc_min_c, bool) and vc_min_c >= 16_000:
        cfg["verify_compact_min_chars"] = vc_min_c
    vc_min_m = raw.get("verify_compact_min_messages")
    if isinstance(vc_min_m, int) and not isinstance(vc_min_m, bool) and vc_min_m >= 6:
        cfg["verify_compact_min_messages"] = vc_min_m
    vc_cd = raw.get("verify_compact_cooldown_sec")
    if isinstance(vc_cd, int) and not isinstance(vc_cd, bool) and (vc_cd == 0 or vc_cd >= 30):
        cfg["verify_compact_cooldown_sec"] = vc_cd
    c_ratio = raw.get("compact_min_savings_ratio")
    if isinstance(c_ratio, (int, float)) and not isinstance(c_ratio, bool) and 1.0 <= float(c_ratio) <= 20.0:
        cfg["compact_min_savings_ratio"] = float(c_ratio)
    if isinstance(raw.get("speculative_precompact"), bool):
        cfg["speculative_precompact"] = raw["speculative_precompact"]
    sp_pct = raw.get("speculative_precompact_pct")
    if isinstance(sp_pct, int) and not isinstance(sp_pct, bool) and 50 <= sp_pct <= 95:
        cfg["speculative_precompact_pct"] = sp_pct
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
    if isinstance(raw.get("native_checkpoint_strip_snapshots"), bool):
        cfg["native_checkpoint_strip_snapshots"] = raw["native_checkpoint_strip_snapshots"]
    if "disabled_prompt_components" in raw and isinstance(raw.get("disabled_prompt_components"), list):
        cfg["disabled_prompt_components"] = _normalize_disabled_components(raw["disabled_prompt_components"])
    if isinstance(raw.get("codex_strict_strip"), bool):
        cfg["codex_strict_strip"] = raw["codex_strict_strip"]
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
    if isinstance(raw.get("defer_component_changes"), bool):
        cfg["defer_component_changes"] = raw["defer_component_changes"]
    if isinstance(raw.get("relocate_dynamic_sys_tags"), bool):
        cfg["relocate_dynamic_sys_tags"] = raw["relocate_dynamic_sys_tags"]
    if isinstance(raw.get("externalize_large_responses"), bool):
        cfg["externalize_large_responses"] = raw["externalize_large_responses"]
    if isinstance(raw.get("externalize_preserve_latest"), bool):
        cfg["externalize_preserve_latest"] = raw["externalize_preserve_latest"]
    ext_min = raw.get("externalize_min_bytes")
    if isinstance(ext_min, int) and not isinstance(ext_min, bool) and ext_min >= 4096:
        cfg["externalize_min_bytes"] = ext_min
    if isinstance(raw.get("codex_chain_reset_enabled"), bool):
        cfg["codex_chain_reset_enabled"] = raw["codex_chain_reset_enabled"]
    if isinstance(raw.get("codex_chain_reset_llm_enabled"), bool):
        cfg["codex_chain_reset_llm_enabled"] = raw["codex_chain_reset_llm_enabled"]
    ccr_bounds = {
        "codex_chain_reset_token_threshold": 20_000,
        "codex_chain_reset_min_delta_turns": 4,
        "codex_chain_reset_keep_recent_turns": 1,
        "codex_chain_reset_summary_budget": 2_000,
    }
    for int_key, minimum in ccr_bounds.items():
        val = raw.get(int_key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= minimum:
            cfg[int_key] = val
    ccr_idle = raw.get("codex_chain_reset_idle_sec")
    if isinstance(ccr_idle, int) and not isinstance(ccr_idle, bool) and (ccr_idle == 0 or ccr_idle >= 60):
        cfg["codex_chain_reset_idle_sec"] = ccr_idle
    ccr_model = raw.get("codex_chain_reset_summary_model")
    if isinstance(ccr_model, str) and ccr_model.strip():
        cfg["codex_chain_reset_summary_model"] = ccr_model.strip()
    for fs_bool in (
        "frostshield_enabled",
        "frostshield_checkpoint_preslim",
        "frostshield_ground_truth",
        "frostshield_archive_tool_args",
        "frostshield_auto_slice_read",
        "post_compact_continuity_enabled",
        "bg_verifier_enabled",
    ):
        if isinstance(raw.get(fs_bool), bool):
            cfg[fs_bool] = raw[fs_bool]
    fs_bounds = {
        "frostshield_checkpoint_keep_tail_msgs": 4,
        "frostshield_checkpoint_min_chars": 20_000,
        "frostshield_archive_tool_args_min_chars": 400,
        "frostshield_archive_tool_args_keep_tail_msgs": 8,
    }
    for fs_int, minimum in fs_bounds.items():
        val = raw.get(fs_int)
        if isinstance(val, int) and not isinstance(val, bool) and val >= minimum:
            cfg[fs_int] = val
    pc_max = raw.get("post_compact_bundle_max_chars")
    if isinstance(pc_max, int) and not isinstance(pc_max, bool) and (pc_max == 0 or pc_max >= 4_000):
        cfg["post_compact_bundle_max_chars"] = pc_max
    pc_turns = raw.get("post_compact_tail_turns")
    if isinstance(pc_turns, int) and not isinstance(pc_turns, bool) and 1 <= pc_turns <= 12:
        cfg["post_compact_tail_turns"] = pc_turns
    return cfg


def load_shaping_config(mitm_dir: Path, *, defaults: dict[str, Any] | None = None) -> dict[str, Any]:
    """Load shaping config from ``mitm_dir/shaping_config.json`` with env defaults."""
    cfg = dict(defaults) if defaults is not None else default_shaping_config()
    cfg["config_schema_version"] = SHAPING_CONFIG_SCHEMA_VERSION
    raw = read_json_dict(mitm_dir / SHAPING_CONFIG_FILENAME)
    if raw is not None:
        raw_ver = raw.get("config_schema_version")
        schema_ver = raw_ver if isinstance(raw_ver, int) and not isinstance(raw_ver, bool) else 1
        effective_raw = raw
        if schema_ver < SHAPING_CONFIG_SCHEMA_VERSION:
            # Migrate untouched legacy v1 defaults to current leaner defaults while preserving custom values.
            effective_raw = {
                k: v
                for k, v in raw.items()
                if not (k in _LEGACY_V1_DEFAULTS and v == _LEGACY_V1_DEFAULTS[k])
            }
        cfg = _merge_shaping_overrides(cfg, effective_raw)
        cfg["config_schema_version"] = SHAPING_CONFIG_SCHEMA_VERSION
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
    updated["config_schema_version"] = SHAPING_CONFIG_SCHEMA_VERSION
    atomic_write_json(mitm_dir / SHAPING_CONFIG_FILENAME, updated, indent=2, trailing_newline=True)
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
_SNAPSHOT_INCLUDE_KEYS = (
    "include_artifact_snapshots",
    "includeArtifactSnapshots",
    "include_running_task_snapshots",
    "includeRunningTaskSnapshots",
    "include_subagent_snapshots",
    "includeSubagentSnapshots",
)
_AMBIENT_SKILL_DESC_FLAG_NAMES = {"ambient_skill_description_max_chars", "ambientSkillDescriptionMaxChars"}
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
    strip_snapshots: bool = False,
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

    if strip_snapshots:
        for key in _SNAPSHOT_INCLUDE_KEYS:
            if key in block and block[key] is not False:
                block[key] = False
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
    strip_snapshots: bool = False,
) -> tuple[Any, bool]:
    if isinstance(val, dict):
        # Handle protobuf Value / experiment wrapper dicts like {"stringValue": "{...}"}
        known_keys = (
            *_MAX_LIMIT_KEYS,
            *_THRESHOLD_KEYS,
            *_CHECKPOINT_MODEL_KEYS,
            *_USE_LAST_PLANNER_KEYS,
            *_SNAPSHOT_INCLUDE_KEYS,
            "strategy",
        )
        if not any(k in val for k in known_keys):
            for vf in _EXPERIMENT_VALUE_FIELDS:
                if vf in val:
                    new_inner, patched = _patch_checkpointer_value(
                        val[vf],
                        max_token_limit,
                        eff_threshold,
                        checkpoint_model,
                        originals,
                        strip_snapshots,
                    )
                    if patched:
                        val[vf] = new_inner
                        return val, True
                    return val, False
        return val, _patch_checkpointer_block(
            val, max_token_limit, eff_threshold, checkpoint_model, originals, strip_snapshots
        )
    if isinstance(val, str):
        stripped = val.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                return val, False
            if isinstance(parsed, dict) and _patch_checkpointer_block(
                parsed, max_token_limit, eff_threshold, checkpoint_model, originals, strip_snapshots
            ):
                return json.dumps(parsed, ensure_ascii=False, separators=(",", ":")), True
    return val, False


def rewrite_native_checkpoint_config(
    payload: Any,
    *,
    max_token_limit: int,
    token_threshold: int = 0,
    checkpoint_model: str = "",
    strip_snapshots: bool = False,
) -> tuple[Any, dict[str, Any]]:
    """Clamp native Antigravity checkpointer token limits and model inside CloudCode responses.

    Rewrites ``CASCADE_USE_EXPERIMENT_CHECKPOINTER`` (dict or JSON string) and
    ``checkpointConfig`` / ``checkpointerConfig`` blocks in-place so the IDE's
    native checkpointer triggers ``/compact`` at ``max_token_limit``,
    optionally uses ``checkpoint_model`` via ``CHECKPOINT_STRATEGY_CHECKPOINT_MODEL``,
    and optionally strips auxiliary snapshot attachments (artifacts/tasks/subagents).
    """
    eff_model = checkpoint_model.strip()
    if (max_token_limit <= 0 and not eff_model and not strip_snapshots) or not isinstance(payload, (dict, list)):
        return payload, {
            "rewritten": False,
            "targets": [],
            "originals": [],
            "max_token_limit": max_token_limit,
            "token_threshold": token_threshold,
            "checkpoint_model": eff_model,
            "strip_snapshots": strip_snapshots,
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
                            node[vf], max_token_limit, eff_threshold, eff_model, originals, strip_snapshots
                        )
                        if patched:
                            node[vf] = new_val
                            targets.append(f"{path}.{vf}")
            for k, v in list(node.items()):
                k_str = str(k)
                if k_str in _CHECKPOINTER_FLAG_NAMES or k_str.lower() in _CHECKPOINTER_KEY_NAMES:
                    new_val, patched = _patch_checkpointer_value(
                        v, max_token_limit, eff_threshold, eff_model, originals, strip_snapshots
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
        "strip_snapshots": strip_snapshots,
    }


def _patch_scalar_int_cap(val: Any, max_val: int) -> tuple[Any, bool, Any]:
    """Clamp scalar int / proto3 string-int / protobuf Value wrapper to ``max_val`` if <= 0 or > max_val."""
    if isinstance(val, dict):
        for vf in ("intValue", "stringValue", "value"):
            if vf in val and val[vf] is not None:
                new_inner, patched, orig_inner = _patch_scalar_int_cap(val[vf], max_val)
                if patched:
                    val[vf] = new_inner
                    return val, True, orig_inner
                return val, False, val[vf]
        return val, False, val
    num = _coerce_pos_int(val)
    if num is not None:
        if num <= 0 or num > max_val:
            return (str(max_val) if isinstance(val, str) else max_val), True, val
        return val, False, val
    if val == "":
        return str(max_val), True, val
    return val, False, val


def rewrite_fetch_config_flags(
    payload: Any,
    *,
    ambient_skill_desc_max_chars: int = 0,
) -> tuple[Any, dict[str, Any]]:
    """Rewrite upstream ``fetchConfig`` experiment flags to curb static/ambient prompt bloat.

    Currently caps ``ambient_skill_description_max_chars`` when ``ambient_skill_desc_max_chars > 0``
    and upstream leaves it uncapped (``0`` / ``<= 0``) or larger than the configured cap.
    """
    eff_cap = max(0, int(ambient_skill_desc_max_chars or 0))
    if eff_cap <= 0 or not isinstance(payload, (dict, list)):
        return payload, {
            "rewritten": False,
            "targets": [],
            "originals": [],
            "ambient_skill_desc_max_chars": eff_cap,
        }

    targets: list[str] = []
    originals: list[dict[str, Any]] = []

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            if any(node.get(f) in _AMBIENT_SKILL_DESC_FLAG_NAMES for f in _EXPERIMENT_NAME_FIELDS):
                flag_name = next(
                    (str(node[f]) for f in _EXPERIMENT_NAME_FIELDS if node.get(f) in _AMBIENT_SKILL_DESC_FLAG_NAMES),
                    "ambient_skill_description_max_chars",
                )
                patched_flag = False
                for vf in ("intValue", "stringValue", "value"):
                    if vf in node and node[vf] is not None:
                        new_v, patched, orig_v = _patch_scalar_int_cap(node[vf], eff_cap)
                        if patched:
                            node[vf] = new_v
                            targets.append(f"{path}.{vf}")
                            originals.append({flag_name: orig_v})
                        patched_flag = True
                        break
                if not patched_flag:
                    node["stringValue"] = str(eff_cap)
                    targets.append(f"{path}.stringValue")
                    originals.append({flag_name: None})
            for k, v in list(node.items()):
                k_str = str(k)
                if k_str in _AMBIENT_SKILL_DESC_FLAG_NAMES:
                    new_v, patched, orig_v = _patch_scalar_int_cap(v, eff_cap)
                    if patched:
                        node[k] = new_v
                        targets.append(f"{path}.{k_str}")
                        originals.append({k_str: orig_v})
                elif isinstance(v, (dict, list)):
                    _walk(v, f"{path}.{k_str}")
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                if isinstance(item, (dict, list)):
                    _walk(item, f"{path}[{idx}]")

    _walk(payload, "$")
    return payload, {
        "rewritten": bool(targets),
        "targets": targets,
        "originals": originals,
        "ambient_skill_desc_max_chars": eff_cap,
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
        if is_25:
            # Gemini 2.5 rejects thinkingLevel with HTTP 400, and popping thinkingConfig
            # re-enables dynamic thinking (-1). Force thinkingBudget=0 instead.
            if isinstance(gc, dict) and ("thinkingConfig" in gc or mode == "off"):
                gc_dict = dict(gc)
                gc_dict["thinkingConfig"] = {"thinkingBudget": 0}
                wrapper["generationConfig"] = gc_dict
        elif mode == "off":
            if isinstance(gc, dict) and "thinkingConfig" in gc:
                gc_dict = dict(gc)
                gc_dict.pop("thinkingConfig", None)
                wrapper["generationConfig"] = gc_dict
        elif mode == "low":
            gc_dict = dict(gc) if isinstance(gc, dict) else {}
            gc_dict["thinkingConfig"] = {"thinkingLevel": "LOW"}
            wrapper["generationConfig"] = gc_dict

    return {"is_checkpoint": True, "forced": forced, "orig_model": orig_model, "model": final_model}


_CHECKPOINT_HIGH_SIGNAL_HEADING_RE = re.compile(
    r"^\s*(?:#{1,4}\s*|\*\*\s*)?(?:"
    r"ROOT\s+CAUSE|DECISION|CONSTRAINTS?|RISKS?|IDEAS?|OPEN(?:\s+TASKS?)?|"
    r"NEXT(?:\s+STEPS?|\s+ACTION)?|UNVERIFIED|RESULT|NOTES(?:\s*/\s*NEXT\s+ACTION)?|"
    r"VERIFY|VERIFICATION|SUMMARY"
    r")(?:\s*\*\*)?\s*:?\s*$",
    re.IGNORECASE,
)


def _trim_text_head_tail(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    if limit < 64:
        return text[:limit]
    head = max(32, int(limit * 0.65))
    tail = max(16, limit - head - 20)
    return text[:head].rstrip() + "\n...[trimmed]...\n" + text[-tail:].lstrip()


def _trim_model_text_preserving_sections(text: str, limit: int = 3600) -> str:
    """Trim old model replies while keeping high-signal structured sections.

    Falls back to ``_trim_text_head_tail(text, 2500)`` when no structured
    decision/risk/idea/open-task headings are present.
    """
    if len(text) <= 2500:
        return text
    lines = text.splitlines()
    heading_indices: list[tuple[int, bool]] = []
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        is_high = bool(_CHECKPOINT_HIGH_SIGNAL_HEADING_RE.match(stripped))
        is_generic_md = bool(re.match(r"^#{1,4}\s+\S", stripped))
        if is_high or is_generic_md:
            heading_indices.append((idx, is_high))
    if not any(is_high for _, is_high in heading_indices):
        return _trim_text_head_tail(text, 2500)
    if len(text) <= limit:
        return text

    high_count = sum(1 for _, h in heading_indices if h)
    per_sec_cap = max(550, min(1100, limit // max(1, high_count)))
    kept_sections: list[str] = []
    for pos, (start_idx, is_high) in enumerate(heading_indices):
        if not is_high:
            continue
        end_idx = heading_indices[pos + 1][0] if pos + 1 < len(heading_indices) else len(lines)
        sec_text = "\n".join(lines[start_idx:end_idx]).strip()
        if not sec_text:
            continue
        if len(sec_text) > per_sec_cap:
            sec_text = _trim_text_head_tail(sec_text, per_sec_cap)
        kept_sections.append(sec_text)

    if not kept_sections:
        return _trim_text_head_tail(text, 2500)

    out_parts: list[str] = []
    used = 0
    first_heading_line = heading_indices[0][0]
    if first_heading_line > 0:
        intro = "\n".join(lines[:first_heading_line]).strip()
        if intro:
            intro_snippet = intro[:400].rstrip() + ("..." if len(intro) > 400 else "")
            out_parts.append(intro_snippet)
            used += len(intro_snippet)

    for sec in kept_sections:
        sep = "\n...[trimmed]...\n" if out_parts else ""
        if used + len(sep) + len(sec) > limit:
            rem = limit - used - len(sep)
            if rem >= 200:
                out_parts.append(_trim_text_head_tail(sec, rem))
            break
        out_parts.append(sec)
        used += len(sep) + len(sec)

    joined = "\n...[trimmed]...\n".join(out_parts)
    if len(joined) >= len(text):
        return _trim_text_head_tail(text, limit)
    return joined


def _compact_checkpoint_fc(fc: dict[str, Any]) -> dict[str, Any]:
    name = str(fc.get("name") or "")
    args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
    compact_args: dict[str, Any] = {}
    for k in ("Path", "AbsolutePath", "TargetFile", "path", "file", "CommandLine", "command", "intent", "ServerName", "ToolName", "Tool", "query", "Query"):
        v = args.get(k)
        if isinstance(v, str) and v.strip():
            compact_args[k] = " ".join(v.split())[:140]
    if len(compact_args) < len(args):
        compact_args["_slim"] = True
    out: dict[str, Any] = {"name": name, "args": compact_args}
    if fc.get("id") is not None:
        out["id"] = fc["id"]
    return out


def _compact_checkpoint_fr(fr: dict[str, Any]) -> dict[str, Any]:
    name = str(fr.get("name") or "")
    resp = fr.get("response")
    tag = "TOOL_OK"
    brief = ""
    if isinstance(resp, dict):
        exit_val = resp.get("exit_code") if resp.get("exit_code") is not None else resp.get("returncode")
        is_nonzero_exit = isinstance(exit_val, int) and not isinstance(exit_val, bool) and exit_val != 0
        if (
            resp.get("error")
            or resp.get("is_error")
            or resp.get("isError")
            or resp.get("ok") is False
            or str(resp.get("status", "")).strip().lower() == "error"
            or is_nonzero_exit
        ):
            tag = "TOOL_ERR"
            raw_err = resp.get("error") or resp.get("output") or resp.get("message") or resp.get("result") or ""
            flat_err = " ".join(str(raw_err).split())
            brief = flat_err[-140:] if len(flat_err) > 140 else flat_err
        else:
            raw = resp.get("output") or resp.get("content") or resp.get("result") or ""
            brief = " ".join(str(raw).split())[:140]
    elif resp is not None:
        brief = " ".join(str(resp).split())[:140]
    summary = f"[{tag}] {name}" + (f": {brief}" if brief else "")
    out: dict[str, Any] = {"name": name, "response": {"output": summary}}
    if fr.get("id") is not None:
        out["id"] = fr["id"]
    return out


def slim_checkpoint_contents(
    contents: list[Any],
    *,
    preslim_enabled: bool = True,
    keep_tail_msgs: int = 16,
    min_chars: int = 120_000,
    ground_truth_block: str = "",
) -> dict[str, Any]:
    """FrostShield :: Checkpoint Slimmer + Truth Anchor injector for native checkpoint calls.

    Preserves all user/model text and recent active-tail messages while stripping old
    thoughtSignatures and condensing old tool call/response dumps deterministically.
    """
    if not isinstance(contents, list) or not contents:
        return {
            "contents": contents,
            "slimmed": False,
            "ground_truth_injected": False,
            "raw_chars": 0,
            "out_chars": 0,
            "saved_chars": 0,
        }

    msg_sizes = [len(json.dumps(m, separators=(",", ":"), ensure_ascii=False)) for m in contents]
    raw_chars = sum(msg_sizes)
    n = len(contents)
    eff_keep = max(4, int(keep_tail_msgs))
    should_slim = bool(preslim_enabled) and raw_chars >= max(20_000, int(min_chars)) and n > eff_keep + 2

    tail_start = max(0, n - 1 - eff_keep)
    if should_slim:
        # Preserve at least 32,000 raw chars in the active tail (within safe bounds)
        tail_chars = sum(msg_sizes[tail_start : n - 1])
        min_tail_start = max(2, n // 4)
        while tail_start > min_tail_start and tail_chars < 32_000:
            tail_start -= 1
            tail_chars += msg_sizes[tail_start]
        # Never split across an active functionCall -> functionResponse pair
        while tail_start > 0:
            msg = contents[tail_start]
            has_fr = isinstance(msg, dict) and any(
                isinstance(p, dict) and "functionResponse" in p for p in (msg.get("parts") or [])
            )
            if not has_fr:
                break
            tail_start -= 1
        if tail_start <= 0:
            should_slim = False

    out_msgs: list[dict[str, Any]] = []
    if should_slim:
        for idx in range(n - 1):
            msg = contents[idx]
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "user")
            parts = msg.get("parts")
            if not isinstance(parts, list):
                continue
            new_parts: list[dict[str, Any]] = []
            is_old = idx < tail_start
            for p in parts:
                if not isinstance(p, dict):
                    continue
                if p.get("thought") is True:
                    continue
                if is_old:
                    if isinstance(p.get("functionCall"), dict):
                        new_parts.append({"functionCall": _compact_checkpoint_fc(p["functionCall"])})
                        continue
                    if isinstance(p.get("functionResponse"), dict):
                        new_parts.append({"functionResponse": _compact_checkpoint_fr(p["functionResponse"])})
                        continue
                    if isinstance(p.get("text"), str):
                        if role == "model":
                            new_parts.append({"text": _trim_model_text_preserving_sections(p["text"], 3600)})
                        else:
                            new_parts.append({"text": _trim_text_head_tail(p["text"], 2000)})
                        continue
                    if isinstance(p.get("inlineData"), dict):
                        mime = str(p["inlineData"].get("mimeType") or p["inlineData"].get("mime_type") or "binary")
                        new_parts.append({"text": f"[attachment omitted: {mime}]"})
                        continue
                    clean_old = {k: v for k, v in p.items() if k not in {"thoughtSignature", "thought_signature"}}
                    if clean_old:
                        new_parts.append(clean_old)
                        continue
                else:
                    clean_p = {k: v for k, v in p.items() if k not in {"thoughtSignature", "thought_signature"}}
                    if isinstance(clean_p.get("text"), str) and len(clean_p["text"]) > 24_000:
                        clean_p["text"] = _trim_text_head_tail(clean_p["text"], 24_000)
                    new_parts.append(clean_p)
            if new_parts:
                if out_msgs and out_msgs[-1].get("role") == role:
                    out_msgs[-1]["parts"].extend(new_parts)
                else:
                    out_msgs.append({"role": role, "parts": new_parts})
    else:
        for idx in range(n - 1):
            msg = contents[idx]
            if isinstance(msg, dict):
                out_msgs.append(dict(msg))

    # Clone final checkpoint prompt message and optionally inject ground-truth anchor
    last_msg = contents[-1]
    gt_injected = False
    gt_block = (ground_truth_block or "").strip()
    if isinstance(last_msg, dict):
        last_parts = [dict(p) if isinstance(p, dict) else p for p in (last_msg.get("parts") or [])]
        if gt_block:
            already = any(
                isinstance(p, dict) and "<frostbyte_verified_ground_truth>" in str(p.get("text") or "")
                for p in last_parts
            )
            if not already:
                injected = False
                for p in last_parts:
                    if isinstance(p, dict) and isinstance(p.get("text"), str):
                        p["text"] = f"{gt_block}\n\n{p['text']}"
                        injected = True
                        break
                if not injected:
                    last_parts.insert(0, {"text": gt_block})
                gt_injected = True
        out_msgs.append({**last_msg, "parts": last_parts})

    out_chars = sum(len(json.dumps(m, separators=(",", ":"), ensure_ascii=False)) for m in out_msgs)
    slimmed = should_slim and out_chars < raw_chars
    if should_slim and not slimmed:
        # Fallback if slimming didn't reduce size
        fallback_msgs = [dict(m) if isinstance(m, dict) else m for m in contents[:-1]] + [out_msgs[-1]]
        out_msgs = fallback_msgs
        out_chars = sum(len(json.dumps(m, separators=(",", ":"), ensure_ascii=False)) for m in out_msgs)

    return {
        "contents": out_msgs,
        "slimmed": slimmed,
        "ground_truth_injected": gt_injected,
        "raw_chars": raw_chars,
        "out_chars": out_chars,
        "saved_chars": max(0, raw_chars - out_chars) if slimmed else 0,
    }


