"""Gemini Wire <-> OpenAI Chat Completions translator (Ollama, LM Studio, OpenRouter, DeepSeek, Groq, OpenAI)."""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any, Iterable, Iterator

from .. import PLACEHOLDER_THOUGHT_SIGNATURE
from ..config import BYOMModelConfig, BYOMProviderConfig
from ..replay_cache import ReplayCache, default_replay_cache, is_synthetic_thought_signature
from ._request import prepare_media, tool_controls, structured_output, generation_limits
from .sanitize import sanitize_gemini_history
from .tool_args import ToolResponseContext, normalize_outgoing_tool_call
from . import (
    UpstreamProtocolError,
    build_upstream_stream_error,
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


def _extract_google_thought_sig(tc: dict[str, Any]) -> str:
    """Extract ``extra_content.google.thought_signature`` returned by Google OpenAI-compat APIs."""
    extra = tc.get("extra_content")
    if isinstance(extra, dict):
        google = extra.get("google")
        if isinstance(google, dict):
            sig = str(google.get("thought_signature") or "").strip()
            if sig and not is_synthetic_thought_signature(sig):
                return sig
    return ""


def _map_finish_reason(reason: str | None) -> str | None:
    if not reason:
        return None
    low = reason.lower()
    if low in {"stop", "tool_calls", "function_call"}:
        return "STOP"
    if low == "length":
        return "MAX_TOKENS"
    if low == "content_filter":
        return "SAFETY"
    return "STOP"


def _sanitize_openai_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Ensure every ``role: tool`` message has a matching preceding assistant ``tool_calls`` id
    and every assistant ``tool_calls`` id has a following ``role: tool`` response."""
    known_call_ids: set[str] = set()
    for msg in messages:
        if msg.get("role") == "assistant" and isinstance(msg.get("tool_calls"), list):
            for tc in msg["tool_calls"]:
                if isinstance(tc, dict) and tc.get("id"):
                    known_call_ids.add(str(tc["id"]))

    known_result_ids: set[str] = {
        str(msg.get("tool_call_id"))
        for msg in messages
        if msg.get("role") == "tool" and msg.get("tool_call_id")
    }

    cleaned: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role")
        if role == "tool":
            tcid = str(msg.get("tool_call_id") or "")
            if tcid and tcid in known_call_ids:
                cleaned.append(msg)
            else:
                # Degrade orphaned tool output into user text instead of failing with HTTP 400.
                cleaned.append({"role": "user", "content": f"[Tool output]: {msg.get('content', '')}"})
            continue
        if role == "assistant" and isinstance(msg.get("tool_calls"), list):
            valid_calls = [
                tc for tc in msg["tool_calls"]
                if isinstance(tc, dict) and str(tc.get("id") or "") in known_result_ids
            ]
            if len(valid_calls) != len(msg["tool_calls"]):
                new_msg = dict(msg)
                if valid_calls:
                    new_msg["tool_calls"] = valid_calls
                else:
                    new_msg.pop("tool_calls", None)
                    if not new_msg.get("content"):
                        new_msg["content"] = "(previous tool call omitted)"
                cleaned.append(new_msg)
                continue
        cleaned.append(msg)

    # Merge consecutive assistant messages (strict OpenAI-compatible / DeepSeek / vLLM gateways
    # reject adjacent assistant turns) and ensure the conversation never ends on an assistant turn.
    merged: list[dict[str, Any]] = []
    for msg in cleaned:
        if (
            merged
            and msg.get("role") == "assistant"
            and merged[-1].get("role") == "assistant"
            and not merged[-1].get("tool_calls")
        ):
            prev = dict(merged[-1])
            prev_txt = str(prev.get("content") or "")
            cur_txt = str(msg.get("content") or "")
            combined_txt = "\n".join(x for x in (prev_txt, cur_txt) if x).strip()
            if msg.get("tool_calls"):
                prev["tool_calls"] = msg["tool_calls"]
                prev["content"] = combined_txt or None
            else:
                prev["content"] = combined_txt
            prev_r = str(prev.get("reasoning_content") or "")
            cur_r = str(msg.get("reasoning_content") or "")
            if cur_r:
                prev["reasoning_content"] = "\n".join(x for x in (prev_r, cur_r) if x)
            merged[-1] = prev
            continue
        merged.append(msg)

    if merged and merged[-1].get("role") == "assistant":
        merged.append({"role": "user", "content": "Continue."})

    return merged


def gemini_to_openai_chat(
    gemini_req: dict[str, Any],
    *,
    provider: BYOMProviderConfig,
    model: BYOMModelConfig,
    stream: bool,
    effort: str = "",
    replay_cache: ReplayCache | None = None,
) -> dict[str, Any]:
    """Translate a Gemini ``generateContent`` request into OpenAI ``/v1/chat/completions``."""
    gemini_req = sanitize_gemini_history(prepare_media(gemini_req, model=model, dialect="chat"))
    cache = replay_cache or default_replay_cache
    messages: list[dict[str, Any]] = []

    sys_text = extract_system_text(gemini_req)
    if model.system_prompt:
        sys_text = f"{sys_text}\n\n{model.system_prompt}" if sys_text else model.system_prompt
    if sys_text:
        messages.append({"role": "system", "content": sys_text})

    # Track call_ids by function name for Gemini responses that omit or rewrite `id`.
    pending_call_ids: list[tuple[str, str]] = []
    emitted_call_ids: set[str] = set()

    for turn_idx, msg in enumerate(gemini_req.get("contents") or []):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").lower()
        parts = msg.get("parts") or []
        if not isinstance(parts, list):
            continue

        if role in {"model", "assistant"}:
            text_chunks: list[str] = []
            thought_chunks: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            model_tool_results: list[dict[str, Any]] = []
            for part_idx, part in enumerate(parts):
                if not isinstance(part, dict):
                    continue
                if part.get("thought") and isinstance(part.get("text"), str):
                    thought_chunks.append(part["text"])
                elif isinstance(part.get("functionResponse") or part.get("function_response"), dict):
                    fr = part.get("functionResponse") or part.get("function_response")
                    fn_name = str(fr.get("name") or "")
                    raw_cid = str(fr.get("id") or "").strip()
                    call_id = ""
                    if raw_cid and raw_cid in emitted_call_ids:
                        call_id = raw_cid
                        for idx, (_, pid) in enumerate(pending_call_ids):
                            if pid == call_id:
                                pending_call_ids.pop(idx)
                                break
                    if not call_id:
                        for idx, (pname, pid) in enumerate(pending_call_ids):
                            if pname == fn_name:
                                call_id = pid
                                pending_call_ids.pop(idx)
                                break
                    if not call_id:
                        call_id = raw_cid or (
                            "call_" + hashlib.sha256(f"resp:{turn_idx}:{part_idx}:{fn_name}".encode("utf-8", errors="replace")).hexdigest()[:16]
                        )
                    model_tool_results.append({
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": extract_function_response_text(fr),
                    })
                elif isinstance(part.get("functionCall") or part.get("function_call"), dict):
                    fc = part.get("functionCall") or part.get("function_call")
                    fn_name = str(fc.get("name") or "")
                    fn_args = fc.get("args") or {}
                    args_str = json.dumps(fn_args, ensure_ascii=False, separators=(",", ":"))
                    raw_id = str(fc.get("id") or "").strip()
                    call_id = raw_id or (
                        "call_" + hashlib.sha256(f"{turn_idx}:{part_idx}:{fn_name}:{args_str}".encode("utf-8", errors="replace")).hexdigest()[:16]
                    )
                    emitted_call_ids.add(call_id)
                    pending_call_ids.append((fn_name, call_id))
                    tc_obj: dict[str, Any] = {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": fn_name,
                            "arguments": args_str,
                        },
                    }
                    google_sig = str(part.get("thoughtSignature") or part.get("thought_signature") or "").strip()
                    if (
                        not google_sig
                        or google_sig == PLACEHOLDER_THOUGHT_SIGNATURE
                        or is_synthetic_thought_signature(google_sig)
                    ):
                        google_sig = cache.lookup_google_thought_signature(call_id, fn_name, fn_args) or ""
                    if google_sig:
                        tc_obj["extra_content"] = {"google": {"thought_signature": google_sig}}
                    tool_calls.append(tc_obj)
                elif isinstance(part.get("text"), str) and part["text"]:
                    text_chunks.append(part["text"])
            if text_chunks or tool_calls or thought_chunks or not model_tool_results:
                asst: dict[str, Any] = {"role": "assistant"}
                asst["content"] = "\n".join(text_chunks) if text_chunks else (None if tool_calls else "")
                if tool_calls:
                    asst["tool_calls"] = tool_calls
                if model.preserve_reasoning:
                    reasoning = "\n".join(thought_chunks).strip()
                    if not reasoning and tool_calls:
                        first_tc = tool_calls[0]
                        fn = first_tc["function"]
                        cached = cache.lookup_openai_reasoning(
                            first_tc["id"], fn["name"], parse_json_args(fn["arguments"])
                        )
                        if cached:
                            reasoning = cached
                    if reasoning:
                        asst["reasoning_content"] = reasoning
                messages.append(asst)
            messages.extend(model_tool_results)
        else:
            user_blocks: list[dict[str, Any]] = []
            tool_results: list[dict[str, Any]] = []
            for part_idx, part in enumerate(parts):
                if not isinstance(part, dict):
                    continue
                if isinstance(part.get("functionResponse") or part.get("function_response"), dict):
                    fr = part.get("functionResponse") or part.get("function_response")
                    fn_name = str(fr.get("name") or "")
                    raw_cid = str(fr.get("id") or "").strip()
                    call_id = ""
                    if raw_cid and raw_cid in emitted_call_ids:
                        call_id = raw_cid
                        for idx, (_, pid) in enumerate(pending_call_ids):
                            if pid == call_id:
                                pending_call_ids.pop(idx)
                                break
                    if not call_id:
                        for idx, (pname, pid) in enumerate(pending_call_ids):
                            if pname == fn_name:
                                call_id = pid
                                pending_call_ids.pop(idx)
                                break
                    if not call_id:
                        call_id = raw_cid or (
                            "call_" + hashlib.sha256(f"resp:{turn_idx}:{part_idx}:{fn_name}".encode("utf-8", errors="replace")).hexdigest()[:16]
                        )
                    content_str = extract_function_response_text(fr)
                    tool_results.append({
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": content_str,
                    })
                elif isinstance(part.get("text"), str) and part["text"]:
                    user_blocks.append({"type": "text", "text": part["text"]})
                elif "_image_url" in part:
                    user_blocks.append({"type": "image_url", "image_url": {"url": part["_image_url"]}})
                elif isinstance(part.get("inlineData") or part.get("inline_data"), dict):
                    blob = part.get("inlineData") or part.get("inline_data")
                    mime = str(blob.get("mimeType") or blob.get("mime_type") or "application/octet-stream")
                    data_b64 = str(blob.get("data") or "")
                    if mime.lower().startswith("image/") and data_b64:
                        user_blocks.append({
                            "type": "image_url",
                            "image_url": {"url": f"data:{mime};base64,{data_b64}"},
                        })
                    elif data_b64 and (mime.lower().startswith("text/") or "json" in mime.lower()):
                        try:
                            decoded = base64.b64decode(data_b64).decode("utf-8", errors="replace")
                            if decoded:
                                user_blocks.append({"type": "text", "text": decoded})
                        except Exception:
                            user_blocks.append({"type": "text", "text": f"[Attached non-image media: {mime}]"})
                    else:
                        user_blocks.append({"type": "text", "text": f"[Attached non-image media: {mime}]"})

            messages.extend(tool_results)
            if user_blocks:
                if all(b.get("type") == "text" for b in user_blocks):
                    messages.append({"role": "user", "content": "\n".join(b["text"] for b in user_blocks)})
                else:
                    messages.append({"role": "user", "content": user_blocks})

    messages = _sanitize_openai_messages(messages)

    gen_cfg, max_out, eff, _ = generation_limits(gemini_req, model, effort)
    payload: dict[str, Any] = {
        "model": model.id,
        "messages": messages,
        "stream": bool(stream),
    }
    if stream:
        payload["stream_options"] = {"include_usage": True}

    if max_out is not None:
        payload["max_tokens"] = max_out

    if isinstance(gen_cfg.get("temperature"), (int, float)):
        payload["temperature"] = float(gen_cfg["temperature"])
    if isinstance(gen_cfg.get("topP"), (int, float)):
        payload["top_p"] = float(gen_cfg["topP"])
    if isinstance(gen_cfg.get("stopSequences"), list) and gen_cfg["stopSequences"]:
        payload["stop"] = [str(s) for s in gen_cfg["stopSequences"]]

    if model.reasoning and eff and eff not in {"off", "none"}:
        mapped = "high" if eff in {"xhigh", "max", "ultra"} else ("low" if eff == "minimal" else eff)
        payload["reasoning_effort"] = mapped

    tools, choice = tool_controls(gemini_req, extract_gemini_tools(gemini_req), dialect="chat")
    if choice is not None:
        payload["tool_choice"] = choice
    if tools:
        payload["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["parameters"],
                },
            }
            for t in tools
        ]
    structured_output(gemini_req, payload, dialect="chat")
    return payload


def _extract_openai_usage(usage_obj: Any) -> dict[str, int]:
    if not isinstance(usage_obj, dict):
        return {}
    prompt_toks = int(usage_obj.get("prompt_tokens") or 0)
    comp_toks = int(usage_obj.get("completion_tokens") or 0)
    cached = 0
    details = usage_obj.get("prompt_tokens_details")
    if isinstance(details, dict) and details.get("cached_tokens"):
        cached = int(details["cached_tokens"])
    elif usage_obj.get("prompt_cache_hit_tokens"):
        # DeepSeek cache hit field
        cached = int(usage_obj["prompt_cache_hit_tokens"])
    thoughts = 0
    comp_details = usage_obj.get("completion_tokens_details")
    if isinstance(comp_details, dict) and comp_details.get("reasoning_tokens"):
        thoughts = int(comp_details["reasoning_tokens"])
    return {
        "prompt_tokens": prompt_toks,
        "candidates_tokens": comp_toks,
        "cached_tokens": cached,
        "thoughts_tokens": thoughts,
    }


def openai_chat_to_gemini_unary(
    resp_obj: dict[str, Any],
    *,
    model_version: str = "",
    replay_cache: ReplayCache | None = None,
    tool_ctx: ToolResponseContext | None = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Translate a unary OpenAI ``chat.completion`` JSON object into Gemini format."""
    cache = replay_cache or default_replay_cache
    if not isinstance(resp_obj, dict):
        raise UpstreamProtocolError("Invalid or failed Chat response")
    if resp_obj.get("error"):
        raise build_upstream_stream_error(resp_obj, default_message="Invalid or failed Chat response")
    choices = resp_obj.get("choices") or []
    if not choices or not isinstance(choices[0], dict) or not choices[0].get("finish_reason"):
        raise UpstreamProtocolError("Chat response lacks a completed choice")
    parts: list[dict[str, Any]] = []
    finish_reason = "STOP"

    if choices and isinstance(choices[0], dict):
        ch = choices[0]
        finish_reason = _map_finish_reason(ch.get("finish_reason")) or "STOP"
        msg = ch.get("message") or {}
        reasoning = str(msg.get("reasoning_content") or msg.get("reasoning") or "")
        if reasoning:
            parts.append(make_gemini_thought_part(reasoning))
        text = msg.get("content")
        if isinstance(text, str) and text:
            parts.append({"text": text})
        for tc in msg.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            fn_name = str(fn.get("name") or "")
            fn_args = normalize_outgoing_tool_call(fn_name, parse_json_args(fn.get("arguments")), tool_ctx)
            call_id = str(tc.get("id") or new_call_id("call"))
            google_sig = _extract_google_thought_sig(tc)
            if reasoning:
                cache.store_openai_reasoning(call_id, fn_name, fn_args, reasoning)
            if google_sig:
                cache.store_google_thought_signature(call_id, fn_name, fn_args, google_sig)
            parts.append(make_gemini_function_call_part(fn_name, fn_args, call_id, thought_signature=google_sig))

    usage = _extract_openai_usage(resp_obj.get("usage"))
    return make_gemini_chunk(
        parts=parts or [{"text": ""}],
        finish_reason=finish_reason,
        usage=usage or None,
        model_version=model_version or str(resp_obj.get("model") or ""),
    ), usage


def iter_openai_sse_to_gemini(
    lines: Iterable[bytes],
    *,
    model_version: str = "",
    replay_cache: ReplayCache | None = None,
    tool_ctx: ToolResponseContext | None = None,
) -> Iterator[tuple[dict[str, Any], dict[str, int]]]:
    """Stream-translate OpenAI SSE lines into Gemini SSE response chunks."""
    cache = replay_cache or default_replay_cache
    tool_accum: dict[int, dict[str, str]] = {}
    reasoning_buf: list[str] = []
    last_usage: dict[str, int] = {}
    last_finish: str | None = None

    for _, chunk in iter_sse_events(lines):
        if chunk == "[DONE]":
            break

        if chunk.get("usage"):
            last_usage = _extract_openai_usage(chunk["usage"])

        choices = chunk.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            continue
        ch = choices[0]
        delta = ch.get("delta") or {}
        if ch.get("finish_reason"):
            last_finish = _map_finish_reason(ch.get("finish_reason"))

        out_parts: list[dict[str, Any]] = []
        r_delta = delta.get("reasoning_content") or delta.get("reasoning")
        if isinstance(r_delta, str) and r_delta:
            reasoning_buf.append(r_delta)
            out_parts.append(make_gemini_thought_part(r_delta))

        c_delta = delta.get("content")
        if isinstance(c_delta, str) and c_delta:
            out_parts.append({"text": c_delta})

        for tc in delta.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            idx = int(tc.get("index", 0))
            slot = tool_accum.setdefault(idx, {"id": "", "name": "", "arguments": "", "thought_signature": ""})
            if tc.get("id"):
                slot["id"] = str(tc["id"])
            g_sig = _extract_google_thought_sig(tc)
            if g_sig:
                slot["thought_signature"] = g_sig
            fn = tc.get("function") or {}
            if fn.get("name"):
                slot["name"] += str(fn["name"])
            if fn.get("arguments"):
                slot["arguments"] += str(fn["arguments"])

        if out_parts:
            yield make_gemini_chunk(parts=out_parts, model_version=model_version), {}

    if last_finish is None:
        raise UpstreamProtocolError("Chat stream ended without a finish reason")
    # Emit tools only on a successful completed tool turn.
    if tool_accum and last_finish != "STOP":
        raise UpstreamProtocolError("Tool call stream was incomplete")
    # Emit accumulated tool calls sorted by index + final finishReason/usage.
    final_parts: list[dict[str, Any]] = []
    full_reasoning = "".join(reasoning_buf)
    for idx in sorted(tool_accum):
        slot = tool_accum[idx]
        fn_name = slot["name"]
        if not fn_name:
            continue
        call_id = slot["id"] or new_call_id("call")
        fn_args = normalize_outgoing_tool_call(fn_name, parse_json_args(slot["arguments"]), tool_ctx)
        google_sig = slot.get("thought_signature", "")
        if full_reasoning:
            cache.store_openai_reasoning(call_id, fn_name, fn_args, full_reasoning)
        if google_sig:
            cache.store_google_thought_signature(call_id, fn_name, fn_args, google_sig)
        final_parts.append(make_gemini_function_call_part(fn_name, fn_args, call_id, thought_signature=google_sig))

    yield make_gemini_chunk(
        parts=final_parts or [{"text": ""}],
        finish_reason=last_finish or "STOP",
        usage=last_usage or None,
        model_version=model_version,
    ), last_usage
