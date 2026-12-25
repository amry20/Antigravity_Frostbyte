"""Gemini Wire <-> Anthropic Messages translator with 4-breakpoint prompt caching
and the Official Anthropic vs non-Claude unsigned thinking boundary."""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any, Iterable, Iterator

from ..config import BYOMModelConfig, BYOMProviderConfig, is_official_anthropic_url
from ..replay_cache import ReplayCache, default_replay_cache
from ._request import prepare_media, tool_controls, structured_output
from . import (
    UpstreamProtocolError,
    iter_sse_events,
    extract_function_response_text,
    extract_gemini_tools,
    extract_system_text,
    make_gemini_chunk,
    make_gemini_function_call_part,
    make_gemini_thought_part,
    new_call_id,
    parse_json_args,
)

ANTHROPIC_VERSION = "2023-06-01"


def _map_anthropic_stop(reason: str | None) -> str | None:
    if not reason:
        return None
    low = reason.lower()
    if low in {"end_turn", "tool_use", "stop_sequence"}:
        return "STOP"
    if low == "max_tokens":
        return "MAX_TOKENS"
    return "STOP"


def _thinking_budget_for_effort(effort: str, max_tokens: int) -> int:
    mapping = {
        "minimal": 1024,
        "low": 2048,
        "medium": 8192,
        "high": 16384,
        "xhigh": 24576,
        "max": 32768,
        "ultra": 32768,
    }
    want = mapping.get(effort.lower(), 8192)
    # Anthropic requires budget_tokens < max_tokens and >= 1024.
    if max_tokens <= 1024:
        return 0
    return max(1024, min(want, max_tokens - 512))


def _merge_adjacent_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    for msg in messages:
        if merged and merged[-1]["role"] == msg["role"]:
            merged[-1]["content"].extend(msg["content"])
        else:
            merged.append({"role": msg["role"], "content": list(msg["content"])})
    return merged


def _sanitize_anthropic_tool_pairs(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Ensure every tool_result references a preceding tool_use and vice versa."""
    use_ids: set[str] = set()
    result_ids: set[str] = set()
    for msg in messages:
        for blk in msg.get("content") or []:
            if not isinstance(blk, dict):
                continue
            if blk.get("type") == "tool_use" and blk.get("id"):
                use_ids.add(str(blk["id"]))
            elif blk.get("type") == "tool_result" and blk.get("tool_use_id"):
                result_ids.add(str(blk["tool_use_id"]))

    cleaned: list[dict[str, Any]] = []
    for msg in messages:
        new_blocks: list[dict[str, Any]] = []
        for blk in msg.get("content") or []:
            if not isinstance(blk, dict):
                continue
            btype = blk.get("type")
            if btype == "tool_use" and str(blk.get("id") or "") not in result_ids:
                # Degrade orphaned tool_use to text so Anthropic never rejects with 400.
                new_blocks.append({"type": "text", "text": f"[Previous tool call: {blk.get('name')}]"})
                continue
            if btype == "tool_result" and str(blk.get("tool_use_id") or "") not in use_ids:
                new_blocks.append({"type": "text", "text": f"[Tool output]: {blk.get('content', '')}"})
                continue
            new_blocks.append(blk)
        if new_blocks:
            cleaned.append({"role": msg["role"], "content": new_blocks})
    return cleaned


def _apply_ephemeral_cache_breakpoints(payload: dict[str, Any]) -> None:
    """Place up to 4 sliding ``cache_control: ephemeral`` breakpoints:
    1) system block, 2) last tool declaration, 3-4) last two user turns."""
    budget = 4
    sys_blocks = payload.get("system")
    if isinstance(sys_blocks, list) and sys_blocks and budget > 0:
        sys_blocks[-1]["cache_control"] = {"type": "ephemeral"}
        budget -= 1

    tools = payload.get("tools")
    if isinstance(tools, list) and tools and budget > 0:
        tools[-1]["cache_control"] = {"type": "ephemeral"}
        budget -= 1

    messages = payload.get("messages") or []
    user_indices = [i for i, m in enumerate(messages) if m.get("role") == "user" and m.get("content")]
    for idx in user_indices[-2:]:
        if budget <= 0:
            break
        last_blk = messages[idx]["content"][-1]
        if isinstance(last_blk, dict):
            last_blk["cache_control"] = {"type": "ephemeral"}
            budget -= 1


def gemini_to_anthropic_messages(
    gemini_req: dict[str, Any],
    *,
    provider: BYOMProviderConfig,
    model: BYOMModelConfig,
    stream: bool,
    effort: str = "",
    prompt_cache_control: bool = True,
    skip_cache: bool = False,
    replay_cache: ReplayCache | None = None,
) -> dict[str, Any]:
    """Translate a Gemini ``generateContent`` request into Anthropic ``/v1/messages``."""
    gemini_req = prepare_media(gemini_req, model=model, dialect="anthropic")
    cache = replay_cache or default_replay_cache
    official = is_official_anthropic_url(provider.base_url)

    messages: list[dict[str, Any]] = []
    pending_use_ids: list[tuple[str, str]] = []
    emitted_use_ids: set[str] = set()

    for turn_idx, msg in enumerate(gemini_req.get("contents") or []):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").lower()
        parts = msg.get("parts") or []
        if not isinstance(parts, list):
            continue

        if role in {"model", "assistant"}:
            thinking_blocks: list[dict[str, Any]] = []
            text_blocks: list[dict[str, Any]] = []
            tool_blocks: list[dict[str, Any]] = []
            model_tool_results: list[dict[str, Any]] = []

            for part_idx, part in enumerate(parts):
                if not isinstance(part, dict):
                    continue
                if part.get("thought") and isinstance(part.get("text"), str) and part["text"]:
                    # Non-Claude Anthropic-compatible backends accept unsigned thinking;
                    # official api.anthropic.com requires a verified signature (from ReplayCache).
                    if not official:
                        thinking_blocks.append({"type": "thinking", "thinking": part["text"]})
                elif isinstance(part.get("functionResponse") or part.get("function_response"), dict):
                    fr = part.get("functionResponse") or part.get("function_response")
                    fn_name = str(fr.get("name") or "")
                    raw_cid = str(fr.get("id") or "").strip()
                    call_id = ""
                    if raw_cid and raw_cid in emitted_use_ids:
                        call_id = raw_cid
                        for idx, (_, pid) in enumerate(pending_use_ids):
                            if pid == call_id:
                                pending_use_ids.pop(idx)
                                break
                    if not call_id:
                        for idx, (pname, pid) in enumerate(pending_use_ids):
                            if pname == fn_name:
                                call_id = pid
                                pending_use_ids.pop(idx)
                                break
                    if not call_id:
                        call_id = raw_cid or (
                            "toolu_" + hashlib.sha256(f"resp:{turn_idx}:{part_idx}:{fn_name}".encode("utf-8", errors="replace")).hexdigest()[:16]
                        )
                    model_tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": call_id,
                        "content": extract_function_response_text(fr),
                    })
                elif isinstance(part.get("functionCall") or part.get("function_call"), dict):
                    fc = part.get("functionCall") or part.get("function_call")
                    fn_name = str(fc.get("name") or "")
                    fn_args = fc.get("args") or {}
                    args_str = json.dumps(fn_args if isinstance(fn_args, dict) else {}, ensure_ascii=False, separators=(",", ":"))
                    raw_id = str(fc.get("id") or "").strip()
                    call_id = raw_id or (
                        "toolu_" + hashlib.sha256(f"{turn_idx}:{part_idx}:{fn_name}:{args_str}".encode("utf-8", errors="replace")).hexdigest()[:16]
                    )
                    emitted_use_ids.add(call_id)
                    pending_use_ids.append((fn_name, call_id))
                    if official and not thinking_blocks:
                        cached = cache.lookup_anthropic_thinking(call_id, fn_name, fn_args)
                        if cached and cached.get("signature"):
                            thinking_blocks.append({
                                "type": "thinking",
                                "thinking": cached.get("thinking", ""),
                                "signature": cached["signature"],
                            })
                    tool_blocks.append({
                        "type": "tool_use",
                        "id": call_id,
                        "name": fn_name,
                        "input": fn_args if isinstance(fn_args, dict) else {},
                    })
                elif isinstance(part.get("text"), str) and part["text"]:
                    text_blocks.append({"type": "text", "text": part["text"]})

            # Anthropic requires thinking blocks BEFORE text/tool_use blocks.
            blocks = thinking_blocks + text_blocks + tool_blocks
            if blocks:
                messages.append({"role": "assistant", "content": blocks})
            if model_tool_results:
                messages.append({"role": "user", "content": model_tool_results})
        else:
            blocks = []
            for part_idx, part in enumerate(parts):
                if not isinstance(part, dict):
                    continue
                if isinstance(part.get("functionResponse") or part.get("function_response"), dict):
                    fr = part.get("functionResponse") or part.get("function_response")
                    fn_name = str(fr.get("name") or "")
                    raw_cid = str(fr.get("id") or "").strip()
                    call_id = ""
                    if raw_cid and raw_cid in emitted_use_ids:
                        call_id = raw_cid
                        for idx, (_, pid) in enumerate(pending_use_ids):
                            if pid == call_id:
                                pending_use_ids.pop(idx)
                                break
                    if not call_id:
                        for idx, (pname, pid) in enumerate(pending_use_ids):
                            if pname == fn_name:
                                call_id = pid
                                pending_use_ids.pop(idx)
                                break
                    if not call_id:
                        call_id = raw_cid or (
                            "toolu_" + hashlib.sha256(f"resp:{turn_idx}:{part_idx}:{fn_name}".encode("utf-8", errors="replace")).hexdigest()[:16]
                        )
                    content_str = extract_function_response_text(fr)
                    blocks.append({
                        "type": "tool_result",
                        "tool_use_id": call_id,
                        "content": content_str,
                    })
                elif isinstance(part.get("text"), str) and part["text"]:
                    blocks.append({"type": "text", "text": part["text"]})
                elif "_image_url" in part:
                    blocks.append({"type": "image", "source": {"type": "url", "url": part["_image_url"]}})
                elif isinstance(part.get("inlineData") or part.get("inline_data"), dict):
                    blob = part.get("inlineData") or part.get("inline_data")
                    mime = str(blob.get("mimeType") or blob.get("mime_type") or "")
                    data_b64 = str(blob.get("data") or "")
                    if mime.lower().startswith("image/") and data_b64:
                        blocks.append({
                            "type": "image",
                            "source": {"type": "base64", "media_type": mime, "data": data_b64},
                        })
                    elif data_b64 and (mime.lower().startswith("text/") or "json" in mime.lower()):
                        try:
                            decoded = base64.b64decode(data_b64).decode("utf-8", errors="replace")
                            if decoded:
                                blocks.append({"type": "text", "text": decoded})
                        except Exception:
                            blocks.append({"type": "text", "text": f"[Attached non-image media: {mime}]"})
                    else:
                        blocks.append({"type": "text", "text": f"[Attached non-image media: {mime}]"})
            if blocks:
                messages.append({"role": "user", "content": blocks})

    messages = _sanitize_anthropic_tool_pairs(_merge_adjacent_messages(messages))
    if not messages or messages[0]["role"] != "user":
        messages.insert(0, {"role": "user", "content": [{"type": "text", "text": "(continue)"}]})
    if messages[-1]["role"] == "assistant":
        messages.append({"role": "user", "content": [{"type": "text", "text": "Continue."}]})

    gen_cfg = gemini_req.get("generationConfig") or gemini_req.get("generation_config") or {}
    req_max = gen_cfg.get("maxOutputTokens") or gen_cfg.get("max_output_tokens") or model.max_tokens
    max_tokens = min(int(req_max), model.max_tokens) if (isinstance(req_max, int) and req_max > 0 and model.max_tokens > 0) else (model.max_tokens or 8192)

    payload: dict[str, Any] = {
        "model": model.id,
        "max_tokens": max(256, max_tokens),
        "messages": messages,
        "stream": bool(stream),
    }

    sys_text = extract_system_text(gemini_req)
    if sys_text:
        payload["system"] = [{"type": "text", "text": sys_text}]

    eff = (effort or (model.default_thinking_level if model.reasoning else "")).strip().lower()
    thinking_enabled = False
    if model.reasoning and eff and eff != "off":
        budget = _thinking_budget_for_effort(eff, payload["max_tokens"])
        if budget > 0:
            payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
            thinking_enabled = True

    if not thinking_enabled and isinstance(gen_cfg.get("temperature"), (int, float)):
        payload["temperature"] = max(0.0, min(1.0, float(gen_cfg["temperature"])))

    if isinstance(gen_cfg.get("stopSequences"), list) and gen_cfg["stopSequences"]:
        payload["stop_sequences"] = [str(s) for s in gen_cfg["stopSequences"]]

    tools, choice = tool_controls(gemini_req, extract_gemini_tools(gemini_req), dialect="anthropic")
    if choice is not None:
        if thinking_enabled and choice["type"] == "any":
            raise ValueError("Anthropic forced tool calling is incompatible with thinking")
        payload["tool_choice"] = choice
    if tools:
        payload["tools"] = [
            {
                "name": t["name"],
                "description": t["description"],
                "input_schema": t["parameters"],
            }
            for t in tools
        ]

    if prompt_cache_control and not skip_cache:
        _apply_ephemeral_cache_breakpoints(payload)

    structured_output(gemini_req, payload, dialect="anthropic")
    return payload


def _extract_anthropic_usage(usage_obj: Any) -> dict[str, int]:
    if not isinstance(usage_obj, dict):
        return {}
    inp = int(usage_obj.get("input_tokens") or 0)
    cache_read = int(usage_obj.get("cache_read_input_tokens") or 0)
    cache_create = int(usage_obj.get("cache_creation_input_tokens") or 0)
    out = int(usage_obj.get("output_tokens") or 0)
    return {
        "prompt_tokens": inp + cache_read + cache_create,
        "candidates_tokens": out,
        "cached_tokens": cache_read,
        "cache_creation_tokens": cache_create,
        "thoughts_tokens": 0,
    }


def anthropic_to_gemini_unary(
    resp_obj: dict[str, Any],
    *,
    model_version: str = "",
    replay_cache: ReplayCache | None = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Translate a unary Anthropic ``message`` JSON object into Gemini format."""
    cache = replay_cache or default_replay_cache
    if not isinstance(resp_obj, dict) or resp_obj.get("error") or not resp_obj.get("stop_reason") or not isinstance(resp_obj.get("content"), list):
        raise UpstreamProtocolError("Invalid or incomplete Anthropic response")
    parts: list[dict[str, Any]] = []
    last_thinking = ""
    last_sig = ""

    for blk in resp_obj.get("content") or []:
        if not isinstance(blk, dict):
            continue
        btype = blk.get("type")
        if btype == "thinking":
            txt = str(blk.get("thinking") or "")
            sig = str(blk.get("signature") or "")
            if txt:
                last_thinking = txt
                parts.append(make_gemini_thought_part(txt))
            if sig:
                last_sig = sig
        elif btype == "text":
            txt = str(blk.get("text") or "")
            if txt:
                parts.append({"text": txt})
        elif btype == "tool_use":
            call_id = str(blk.get("id") or new_call_id("toolu"))
            fn_name = str(blk.get("name") or "")
            fn_args = parse_json_args(blk.get("input"))
            if last_sig:
                cache.store_anthropic_thinking(call_id, fn_name, fn_args, last_thinking, last_sig)
            parts.append(make_gemini_function_call_part(fn_name, fn_args, call_id))

    usage = _extract_anthropic_usage(resp_obj.get("usage"))
    return make_gemini_chunk(
        parts=parts or [{"text": ""}],
        finish_reason=_map_anthropic_stop(resp_obj.get("stop_reason")) or "STOP",
        usage=usage or None,
        model_version=model_version or str(resp_obj.get("model") or ""),
    ), usage


def iter_anthropic_sse_to_gemini(
    lines: Iterable[bytes],
    *,
    model_version: str = "",
    replay_cache: ReplayCache | None = None,
) -> Iterator[tuple[dict[str, Any], dict[str, int]]]:
    """Stream-translate Anthropic SSE events into Gemini SSE response chunks."""
    cache = replay_cache or default_replay_cache
    usage: dict[str, int] = {"prompt_tokens": 0, "candidates_tokens": 0, "cached_tokens": 0, "thoughts_tokens": 0}
    finish_reason = "STOP"
    blocks: dict[int, dict[str, Any]] = {}
    last_thinking = ""
    last_sig = ""

    started = False
    stopped = False
    terminal = False
    pending_tools: list[dict[str, Any]] = []
    for _, ev in iter_sse_events(lines):
        if ev == "[DONE]":
            break
        etype = ev.get("type")

        if etype == "message_start":
            started = True
            msg = ev.get("message") or {}
            u = _extract_anthropic_usage(msg.get("usage"))
            if u:
                usage.update(u)
        elif etype == "content_block_start":
            idx = int(ev.get("index", 0))
            cb = ev.get("content_block") or {}
            blocks[idx] = {
                "type": cb.get("type"),
                "id": str(cb.get("id") or ""),
                "name": str(cb.get("name") or ""),
                "text": "",
                "signature": "",
                "input_json": "",
            }
        elif etype == "content_block_delta":
            idx = int(ev.get("index", 0))
            blk = blocks.setdefault(idx, {"type": "", "id": "", "name": "", "text": "", "signature": "", "input_json": ""})
            delta = ev.get("delta") or {}
            dtype = delta.get("type")
            if dtype == "text_delta" and delta.get("text"):
                yield make_gemini_chunk(parts=[{"text": str(delta["text"])}], model_version=model_version), {}
            elif dtype == "thinking_delta" and delta.get("thinking"):
                t = str(delta["thinking"])
                blk["text"] += t
                yield make_gemini_chunk(parts=[make_gemini_thought_part(t)], model_version=model_version), {}
            elif dtype == "signature_delta" and delta.get("signature"):
                blk["signature"] += str(delta["signature"])
            elif dtype == "input_json_delta" and delta.get("partial_json"):
                blk["input_json"] += str(delta["partial_json"])
        elif etype == "content_block_stop":
            idx = int(ev.get("index", 0))
            blk = blocks.get(idx)
            if blk:
                if blk["type"] == "thinking":
                    last_thinking = blk["text"]
                    last_sig = blk["signature"]
                elif blk["type"] == "tool_use" and blk["name"]:
                    call_id = blk["id"] or new_call_id("toolu")
                    fn_args = parse_json_args(blk["input_json"])
                    if last_sig:
                        cache.store_anthropic_thinking(call_id, blk["name"], fn_args, last_thinking, last_sig)
                    pending_tools.append(make_gemini_function_call_part(blk["name"], fn_args, call_id))
        elif etype == "message_delta":
            delta = ev.get("delta") or {}
            if delta.get("stop_reason"):
                stopped = True
                finish_reason = _map_anthropic_stop(delta["stop_reason"]) or "STOP"
            u = ev.get("usage")
            if isinstance(u, dict) and u.get("output_tokens") is not None:
                usage["candidates_tokens"] = int(u["output_tokens"])
        elif etype == "message_stop":
            terminal = True
            break

    if not started or not stopped or not terminal:
        raise UpstreamProtocolError("Anthropic stream ended without complete terminal events")
    if pending_tools and finish_reason != "STOP":
        raise UpstreamProtocolError("Anthropic tool call response incomplete")
    yield make_gemini_chunk(
        parts=pending_tools or [{"text": ""}],
        finish_reason=finish_reason,
        usage=usage,
        model_version=model_version,
    ), usage
