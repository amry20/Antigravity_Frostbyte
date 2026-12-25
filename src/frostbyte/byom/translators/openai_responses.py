"""Gemini/CloudCode <-> OpenAI Responses API translator (ChatGPT Codex & OpenAI /v1/responses)."""

from __future__ import annotations

import base64
import hashlib
import json
import uuid
from typing import Any, Iterator

from .. import PLACEHOLDER_THOUGHT_SIGNATURE
from ..config import BYOMModelConfig, BYOMProviderConfig
from ..replay_cache import ReplayCache
from ._request import prepare_media, tool_controls, structured_output
from . import (extract_function_response_text, extract_gemini_tools, extract_system_text,
               UpstreamProtocolError, iter_sse_events, parse_json_args, make_gemini_chunk,
               make_gemini_function_call_part, make_gemini_thought_part)


def _make_call_id(raw_id: str | None, *, seed: str = "") -> str:
    clean = (raw_id or "").strip()
    if clean:
        return clean
    if seed:
        digest = hashlib.sha256(seed.encode("utf-8", errors="replace")).hexdigest()[:16]
        return f"call_{digest}"
    return f"call_{uuid.uuid4().hex[:16]}"


def _derive_prompt_cache_key(model_id: str, instructions: str, gemini_req: dict[str, Any]) -> str:
    """Derive a stable UUID5 ``prompt_cache_key`` for the conversation so OpenAI/Codex
    routes every turn to the same KV-cache shard."""
    first_user = ""
    for content in gemini_req.get("contents") or []:
        if not isinstance(content, dict):
            continue
        role_raw = str(content.get("role") or "user").strip().lower()
        if role_raw not in {"model", "assistant"}:
            for p in content.get("parts") or []:
                if isinstance(p, dict) and isinstance(p.get("text"), str) and p["text"].strip():
                    first_user = p["text"].strip()[:512]
                    break
            if first_user:
                break
    seed = f"fb-byom|{model_id}|{instructions[:512]}|{first_user}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, seed))


def gemini_to_openai_responses(
    gemini_req: dict[str, Any],
    *,
    provider: BYOMProviderConfig,
    model: BYOMModelConfig,
    stream: bool,
    effort: str = "",
    replay_cache: ReplayCache | None = None,
    codex_backend: bool = False,
) -> dict[str, Any]:
    """Translate a Gemini ``generateContent`` request to OpenAI Responses API payload."""
    gemini_req = prepare_media(gemini_req, model=model, dialect="responses")
    instructions = extract_system_text(gemini_req)
    if codex_backend and not instructions:
        instructions = "You are a helpful coding assistant."

    input_items: list[dict[str, Any]] = []
    # Track pending call IDs by function name so functionResponse without matching id can pair.
    pending_calls: dict[str, list[str]] = {}
    emitted_call_ids: set[str] = set()

    for turn_idx, content in enumerate(gemini_req.get("contents") or []):
        if not isinstance(content, dict):
            continue
        role_raw = str(content.get("role") or "user").strip().lower()
        parts = content.get("parts") or []
        if not isinstance(parts, list):
            continue

        if role_raw in {"model", "assistant"}:
            out_parts: list[dict[str, Any]] = []
            func_calls: list[dict[str, Any]] = []
            model_tool_outputs: list[dict[str, Any]] = []
            for part_idx, p in enumerate(parts):
                if not isinstance(p, dict):
                    continue
                if p.get("thought") is True:
                    continue
                fr = p.get("functionResponse") or p.get("function_response")
                if isinstance(fr, dict):
                    fname = str(fr.get("name") or "").strip()
                    raw_cid = str(fr.get("id") or "").strip()
                    if raw_cid and raw_cid in emitted_call_ids:
                        call_id = raw_cid
                        q = pending_calls.get(fname)
                        if q and call_id in q:
                            q.remove(call_id)
                    elif fname and pending_calls.get(fname):
                        call_id = pending_calls[fname].pop(0)
                    elif raw_cid:
                        call_id = raw_cid
                    else:
                        call_id = _make_call_id("", seed=f"resp:{turn_idx}:{part_idx}:{fname}")
                    model_tool_outputs.append({
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": extract_function_response_text(fr),
                    })
                    continue
                fc = p.get("functionCall") or p.get("function_call")
                if isinstance(fc, dict):
                    fname = str(fc.get("name") or "").strip()
                    args = fc.get("args")
                    args_str = json.dumps(args if isinstance(args, dict) else {}, ensure_ascii=False, separators=(",", ":"))
                    call_id = _make_call_id(fc.get("id"), seed=f"{turn_idx}:{part_idx}:{fname}:{args_str}")
                    emitted_call_ids.add(call_id)
                    if fname:
                        pending_calls.setdefault(fname, []).append(call_id)
                    func_calls.append({
                        "type": "function_call",
                        "call_id": call_id,
                        "name": fname,
                        "arguments": args_str,
                    })
                elif isinstance(p.get("text"), str) and p["text"]:
                    out_parts.append({"type": "output_text", "text": p["text"]})
            if out_parts:
                input_items.append({
                    "type": "message",
                    "role": "assistant",
                    "content": out_parts,
                })
            input_items.extend(func_calls)
            input_items.extend(model_tool_outputs)
        else:
            user_parts: list[dict[str, Any]] = []
            tool_outputs: list[dict[str, Any]] = []
            for part_idx, p in enumerate(parts):
                if not isinstance(p, dict):
                    continue
                fr = p.get("functionResponse") or p.get("function_response")
                if isinstance(fr, dict):
                    fname = str(fr.get("name") or "").strip()
                    raw_cid = str(fr.get("id") or "").strip()
                    if raw_cid and raw_cid in emitted_call_ids:
                        call_id = raw_cid
                        # Remove from pending queue if present so FIFO stays aligned
                        q = pending_calls.get(fname)
                        if q and call_id in q:
                            q.remove(call_id)
                    elif fname and pending_calls.get(fname):
                        call_id = pending_calls[fname].pop(0)
                    elif raw_cid:
                        call_id = raw_cid
                    else:
                        call_id = _make_call_id("", seed=f"resp:{turn_idx}:{part_idx}:{fname}")
                    out_str = extract_function_response_text(fr)
                    tool_outputs.append({
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": out_str,
                    })
                elif isinstance(p.get("text"), str) and p["text"]:
                    user_parts.append({"type": "input_text", "text": p["text"]})
                elif "_image_url" in p:
                    user_parts.append({"type": "input_image", "image_url": p["_image_url"]})
                elif isinstance(p.get("inlineData") or p.get("inline_data"), dict):
                    inline = p.get("inlineData") or p.get("inline_data")
                    mime = str(inline.get("mimeType") or inline.get("mime_type") or "image/png")
                    b64 = str(inline.get("data") or "")
                    if b64 and mime.lower().startswith("image/"):
                        user_parts.append({
                            "type": "input_image",
                            "image_url": f"data:{mime};base64,{b64}",
                        })
                    elif b64 and (mime.lower().startswith("text/") or "json" in mime.lower()):
                        try:
                            decoded = base64.b64decode(b64).decode("utf-8", errors="replace")
                            if decoded:
                                user_parts.append({"type": "input_text", "text": decoded})
                        except Exception:
                            pass
            input_items.extend(tool_outputs)
            if user_parts:
                input_items.append({
                    "type": "message",
                    "role": "user",
                    "content": user_parts,
                })

    # Sanitize orphaned function_call / function_call_output pairs so Responses API
    # never rejects with HTTP 400 "No tool output found for function call".
    call_ids = {
        str(it.get("call_id"))
        for it in input_items
        if it.get("type") == "function_call" and it.get("call_id")
    }
    output_ids = {
        str(it.get("call_id"))
        for it in input_items
        if it.get("type") == "function_call_output" and it.get("call_id")
    }
    sanitized_items: list[dict[str, Any]] = []
    for it in input_items:
        itype = it.get("type")
        if itype == "function_call" and str(it.get("call_id") or "") not in output_ids:
            sanitized_items.append({
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": f"[Previous tool call: {it.get('name')}]"}],
            })
            continue
        if itype == "function_call_output" and str(it.get("call_id") or "") not in call_ids:
            sanitized_items.append({
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": f"[Tool output]: {it.get('output', '')}"}],
            })
            continue
        sanitized_items.append(it)
    input_items = sanitized_items

    if not input_items:
        input_items.append({
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": ""}],
        })
    elif input_items[-1].get("type") == "message" and input_items[-1].get("role") == "assistant":
        input_items.append({
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Continue."}],
        })

    payload: dict[str, Any] = {
        "model": model.id,
        "input": input_items,
        "stream": True if codex_backend else bool(stream),
        "store": False,
        "prompt_cache_key": _derive_prompt_cache_key(model.id, instructions, gemini_req),
    }
    if instructions:
        payload["instructions"] = instructions

    # Tools
    tools, choice = tool_controls(gemini_req, extract_gemini_tools(gemini_req), dialect="responses")
    tools_out: list[dict[str, Any]] = [
        {
            "type": "function",
            "name": td["name"],
            "description": td["description"],
            "parameters": td["parameters"],
            "strict": False,
        }
        for td in tools
    ]
    if tools_out:
        payload["tools"] = tools_out
        payload["tool_choice"] = choice

    # Reasoning effort
    eff = (effort or (model.default_thinking_level if model.reasoning else "")).strip().lower()
    if model.reasoning and eff and eff not in {"none", "off"}:
        if eff == "max":
            eff = "xhigh" if "xhigh" in model.thinking_efforts else "high"
        payload["reasoning"] = {"effort": eff, "summary": "auto"}

    gen_cfg = gemini_req.get("generationConfig") or {}
    if isinstance(gen_cfg, dict) and not codex_backend:
        if gen_cfg.get("maxOutputTokens"):
            payload["max_output_tokens"] = int(gen_cfg["maxOutputTokens"])
        if gen_cfg.get("temperature") is not None and not model.reasoning:
            payload["temperature"] = float(gen_cfg["temperature"])

    structured_output(gemini_req, payload, dialect="responses", codex=codex_backend)
    return payload


def _extract_responses_usage(usage_obj: Any) -> dict[str, int]:
    if not isinstance(usage_obj, dict):
        return {}
    inp = int(usage_obj.get("input_tokens") or 0)
    out = int(usage_obj.get("output_tokens") or 0)
    in_det = usage_obj.get("input_tokens_details") or {}
    out_det = usage_obj.get("output_tokens_details") or {}
    cached = int(in_det.get("cached_tokens") or 0) if isinstance(in_det, dict) else 0
    reasoning = int(out_det.get("reasoning_tokens") or 0) if isinstance(out_det, dict) else 0
    return {
        "prompt_tokens": inp,
        "cached_tokens": cached,
        "candidates_tokens": out,
        "thoughts_tokens": reasoning,
    }


def _gemini_usage_metadata(usage: dict[str, int]) -> dict[str, int]:
    if not usage:
        return {}
    meta: dict[str, int] = {
        "promptTokenCount": usage.get("prompt_tokens", 0),
        "candidatesTokenCount": usage.get("candidates_tokens", 0),
        "totalTokenCount": usage.get("prompt_tokens", 0) + usage.get("candidates_tokens", 0),
    }
    if usage.get("cached_tokens"):
        meta["cachedContentTokenCount"] = usage["cached_tokens"]
    if usage.get("thoughts_tokens"):
        meta["thoughtsTokenCount"] = usage["thoughts_tokens"]
    return meta


def iter_openai_responses_sse_to_gemini(resp: Any, *, model_version: str, replay_cache: ReplayCache | None = None) -> Iterator[tuple[dict[str, Any], dict[str, int]]]:
    """Translate streams, requiring a valid terminal event before releasing tools."""
    pending: dict[str, dict[str, Any]] = {}
    saw_text = False
    saw_thought = False
    for event_name, evt in iter_sse_events(resp):
        if evt == "[DONE]":
            break
        etype = evt.get("type") or event_name
        if etype in {"response.failed", "error"}:
            raise UpstreamProtocolError("Responses upstream failed")
        if etype == "response.output_text.delta":
            text = evt.get("delta")
            if not isinstance(text, str):
                raise UpstreamProtocolError("Invalid text delta")
            saw_text = True
            yield make_gemini_chunk(parts=[{"text": text}], model_version=model_version), {}
        elif etype in {"response.reasoning_summary_text.delta", "response.reasoning_text.delta"}:
            text = evt.get("delta")
            if not isinstance(text, str):
                raise UpstreamProtocolError("Invalid reasoning delta")
            saw_thought = True
            yield make_gemini_chunk(parts=[make_gemini_thought_part(text)], model_version=model_version), {}
        elif etype == "response.output_item.done":
            item = evt.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call":
                cid = item.get("call_id") or item.get("id")
                if not isinstance(cid, str) or not cid or not item.get("name"):
                    raise UpstreamProtocolError("Invalid function call identity")
                parse_json_args(item.get("arguments"))
                if cid in pending and pending[cid] != item:
                    raise UpstreamProtocolError("Conflicting function call")
                pending[cid] = item
        elif etype in {"response.completed", "response.done", "response.incomplete"}:
            obj = evt.get("response")
            converted, usage = openai_responses_to_gemini_unary(obj, model_version=model_version, replay_cache=replay_cache)
            candidate = converted["candidates"][0]
            parts = candidate["content"]["parts"]
            parts = [p for p in parts if not (saw_text and "text" in p and not p.get("thought")) and not (saw_thought and p.get("thought"))]
            calls = {p["functionCall"]["id"]: p for p in parts if "functionCall" in p}
            if candidate["finishReason"] == "STOP":
                for cid, item in pending.items():
                    part = make_gemini_function_call_part(item["name"], parse_json_args(item["arguments"]), cid)
                    if cid in calls and calls[cid] != part:
                        raise UpstreamProtocolError("Conflicting completed function call")
                    if cid not in calls:
                        parts.append(part)
            yield make_gemini_chunk(parts=parts, finish_reason=candidate["finishReason"], usage=usage or None, model_version=model_version), usage
            return
    raise UpstreamProtocolError("Responses stream ended without a terminal response")


def openai_responses_to_gemini_unary(resp_obj: dict[str, Any], *, model_version: str = "", replay_cache: ReplayCache | None = None) -> tuple[dict[str, Any], dict[str, int]]:
    """Convert a native JSON response, rejecting errors and nonterminal objects."""
    if not isinstance(resp_obj, dict) or resp_obj.get("error"):
        raise UpstreamProtocolError("Invalid or failed Responses response")
    status = resp_obj.get("status")
    if status not in {"completed", "incomplete"}:
        raise UpstreamProtocolError("Responses response did not complete")
    reason = (resp_obj.get("incomplete_details") or {}).get("reason")
    if status == "incomplete" and reason not in {"max_output_tokens", "content_filter"}:
        raise UpstreamProtocolError("Unknown incomplete response reason")
    finish = "STOP" if status == "completed" else ("MAX_TOKENS" if reason == "max_output_tokens" else "SAFETY")
    output = resp_obj.get("output")
    if not isinstance(output, list):
        raise UpstreamProtocolError("Responses output must be a list")
    parts: list[dict[str, Any]] = []
    ids: set[str] = set()
    for item in output:
        if not isinstance(item, dict):
            raise UpstreamProtocolError("Invalid Responses output item")
        kind = item.get("type")
        if kind == "message":
            for block in item.get("content") or []:
                if not isinstance(block, dict):
                    raise UpstreamProtocolError("Invalid message content")
                if block.get("type") == "output_text" and isinstance(block.get("text"), str):
                    parts.append({"text": block["text"]})
                elif block.get("type") == "refusal":
                    parts.append({"text": str(block.get("refusal") or "")})
                    finish = "SAFETY"
        elif kind == "function_call" and status == "completed":
            cid = item.get("call_id") or item.get("id")
            if not isinstance(cid, str) or not cid or cid in ids or not item.get("name"):
                raise UpstreamProtocolError("Invalid or duplicate tool call identity")
            ids.add(cid)
            parts.append(make_gemini_function_call_part(item["name"], parse_json_args(item.get("arguments")), cid))
        elif kind == "reasoning":
            for block in item.get("summary") or []:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    parts.append(make_gemini_thought_part(block["text"]))
    usage = _extract_responses_usage(resp_obj.get("usage"))
    return make_gemini_chunk(parts=parts, finish_reason=finish, usage=usage or None, model_version=model_version), usage


def openai_responses_sse_to_gemini_unary(
    resp: Any,
    *,
    model_version: str,
    replay_cache: ReplayCache | None = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Collect an OpenAI Responses SSE stream into a single unary Gemini response."""
    text_buf: list[str] = []
    thought_buf: list[str] = []
    tool_parts: list[dict[str, Any]] = []
    final_usage: dict[str, int] = {}
    finish_reason = "STOP"

    for chunk, usage in iter_openai_responses_sse_to_gemini(
        resp, model_version=model_version, replay_cache=replay_cache
    ):
        if usage:
            final_usage = usage
        cands = chunk.get("candidates") or []
        if not cands:
            continue
        c0 = cands[0]
        if c0.get("finishReason"):
            finish_reason = str(c0["finishReason"])
        for p in (c0.get("content") or {}).get("parts") or []:
            if not isinstance(p, dict):
                continue
            if p.get("thought") is True and isinstance(p.get("text"), str):
                thought_buf.append(p["text"])
            elif isinstance(p.get("text"), str):
                text_buf.append(p["text"])
            elif "functionCall" in p:
                tool_parts.append(p)

    parts: list[dict[str, Any]] = []
    if thought_buf:
        parts.append({"text": "".join(thought_buf), "thought": True})
    if text_buf:
        parts.append({"text": "".join(text_buf)})
    parts.extend(tool_parts)

    out: dict[str, Any] = {
        "candidates": [
            {
                "index": 0,
                "content": {"role": "model", "parts": parts},
                "finishReason": finish_reason,
            }
        ],
        "modelVersion": model_version,
    }
    if final_usage:
        out["usageMetadata"] = _gemini_usage_metadata(final_usage)
    return out, final_usage
