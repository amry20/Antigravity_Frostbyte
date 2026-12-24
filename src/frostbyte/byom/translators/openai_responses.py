"""Gemini/CloudCode <-> OpenAI Responses API translator (ChatGPT Codex & OpenAI /v1/responses)."""

from __future__ import annotations

import json
import uuid
from typing import Any, Iterator

from .. import PLACEHOLDER_THOUGHT_SIGNATURE
from ..config import BYOMModelConfig, BYOMProviderConfig
from ..replay_cache import ReplayCache
from . import extract_gemini_tools, extract_system_text


def _make_call_id(raw_id: str | None) -> str:
    clean = (raw_id or "").strip()
    if clean:
        return clean
    return f"call_{uuid.uuid4().hex[:16]}"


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
    instructions = extract_system_text(gemini_req)
    if codex_backend and not instructions:
        instructions = "You are a helpful coding assistant."

    input_items: list[dict[str, Any]] = []
    # Track pending call IDs by function name so functionResponse without id can match.
    pending_calls: dict[str, list[str]] = {}

    for content in gemini_req.get("contents") or []:
        if not isinstance(content, dict):
            continue
        role_raw = str(content.get("role") or "user").strip().lower()
        parts = content.get("parts") or []
        if not isinstance(parts, list):
            continue

        if role_raw in {"model", "assistant"}:
            out_parts: list[dict[str, Any]] = []
            func_calls: list[dict[str, Any]] = []
            for p in parts:
                if not isinstance(p, dict):
                    continue
                if p.get("thought") is True:
                    continue
                if isinstance(p.get("text"), str) and p["text"]:
                    out_parts.append({"type": "output_text", "text": p["text"]})
                elif isinstance(p.get("functionCall"), dict):
                    fc = p["functionCall"]
                    fname = str(fc.get("name") or "").strip()
                    call_id = _make_call_id(fc.get("id"))
                    args = fc.get("args")
                    args_str = json.dumps(args if isinstance(args, dict) else {}, ensure_ascii=False, separators=(",", ":"))
                    if fname:
                        pending_calls.setdefault(fname, []).append(call_id)
                    func_calls.append({
                        "type": "function_call",
                        "call_id": call_id,
                        "name": fname,
                        "arguments": args_str,
                    })
            if out_parts:
                input_items.append({
                    "type": "message",
                    "role": "assistant",
                    "content": out_parts,
                })
            input_items.extend(func_calls)
        else:
            user_parts: list[dict[str, Any]] = []
            tool_outputs: list[dict[str, Any]] = []
            for p in parts:
                if not isinstance(p, dict):
                    continue
                if isinstance(p.get("text"), str) and p["text"]:
                    user_parts.append({"type": "input_text", "text": p["text"]})
                elif isinstance(p.get("inlineData"), dict):
                    inline = p["inlineData"]
                    mime = str(inline.get("mimeType") or "image/png")
                    b64 = str(inline.get("data") or "")
                    if b64 and mime.startswith("image/"):
                        user_parts.append({
                            "type": "input_image",
                            "image_url": f"data:{mime};base64,{b64}",
                        })
                elif isinstance(p.get("functionResponse"), dict):
                    fr = p["functionResponse"]
                    fname = str(fr.get("name") or "").strip()
                    call_id = str(fr.get("id") or "").strip()
                    if not call_id and fname and pending_calls.get(fname):
                        call_id = pending_calls[fname].pop(0)
                    call_id = _make_call_id(call_id)
                    resp_val = fr.get("response")
                    if isinstance(resp_val, str):
                        out_str = resp_val
                    else:
                        out_str = json.dumps(resp_val if resp_val is not None else {}, ensure_ascii=False, separators=(",", ":"))
                    tool_outputs.append({
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": out_str,
                    })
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
    }
    if instructions:
        payload["instructions"] = instructions

    # Tools
    tools_out: list[dict[str, Any]] = [
        {
            "type": "function",
            "name": td["name"],
            "description": td["description"],
            "parameters": td["parameters"],
        }
        for td in extract_gemini_tools(gemini_req)
    ]
    if tools_out:
        payload["tools"] = tools_out
        payload["tool_choice"] = "auto"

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


def iter_openai_responses_sse_to_gemini(
    resp: Any,
    *,
    model_version: str,
    replay_cache: ReplayCache | None = None,
) -> Iterator[tuple[dict[str, Any], dict[str, int]]]:
    """Stream OpenAI Responses SSE events as ``(gemini_chunk, usage_dict)``."""
    usage: dict[str, int] = {}
    emitted_calls: set[str] = set()
    event_name = ""

    for raw_line in resp:
        if isinstance(raw_line, bytes):
            line = raw_line.decode("utf-8", errors="replace").strip()
        else:
            line = str(raw_line).strip()
        if not line:
            event_name = ""
            continue
        if line.startswith("event:"):
            event_name = line[6:].strip()
            continue
        if not line.startswith("data:"):
            continue
        data_str = line[5:].strip()
        if not data_str or data_str == "[DONE]":
            continue
        try:
            evt = json.loads(data_str)
        except Exception:
            continue
        if not isinstance(evt, dict):
            continue

        etype = str(evt.get("type") or event_name or "")

        if etype == "response.output_text.delta":
            delta = evt.get("delta")
            if isinstance(delta, str) and delta:
                yield (
                    {
                        "candidates": [{"index": 0, "content": {"role": "model", "parts": [{"text": delta}]}}],
                        "modelVersion": model_version,
                    },
                    {},
                )

        elif etype in {"response.reasoning_summary_text.delta", "response.reasoning_text.delta"}:
            delta = evt.get("delta")
            if isinstance(delta, str) and delta:
                yield (
                    {
                        "candidates": [
                            {"index": 0, "content": {"role": "model", "parts": [{"text": delta, "thought": True}]}}
                        ],
                        "modelVersion": model_version,
                    },
                    {},
                )

        elif etype == "response.output_item.done":
            item = evt.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call":
                call_id = str(item.get("call_id") or item.get("id") or _make_call_id(None))
                if call_id in emitted_calls:
                    continue
                emitted_calls.add(call_id)
                fname = str(item.get("name") or "")
                raw_args = item.get("arguments") or "{}"
                try:
                    args_obj = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    if not isinstance(args_obj, dict):
                        args_obj = {"input": args_obj}
                except Exception:
                    args_obj = {"raw": str(raw_args)}
                part: dict[str, Any] = {
                    "functionCall": {"id": call_id, "name": fname, "args": args_obj},
                    "thoughtSignature": PLACEHOLDER_THOUGHT_SIGNATURE,
                }
                yield (
                    {
                        "candidates": [{"index": 0, "content": {"role": "model", "parts": [part]}}],
                        "modelVersion": model_version,
                    },
                    {},
                )

        elif etype in {"response.completed", "response.done"}:
            resp_obj = evt.get("response")
            if isinstance(resp_obj, dict):
                usage = _extract_responses_usage(resp_obj.get("usage"))
                # Emit any function calls not already emitted by output_item.done
                extra_parts: list[dict[str, Any]] = []
                for item in resp_obj.get("output") or []:
                    if not isinstance(item, dict) or item.get("type") != "function_call":
                        continue
                    call_id = str(item.get("call_id") or item.get("id") or _make_call_id(None))
                    if call_id in emitted_calls:
                        continue
                    emitted_calls.add(call_id)
                    fname = str(item.get("name") or "")
                    raw_args = item.get("arguments") or "{}"
                    try:
                        args_obj = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                        if not isinstance(args_obj, dict):
                            args_obj = {"input": args_obj}
                    except Exception:
                        args_obj = {"raw": str(raw_args)}
                    part = {
                        "functionCall": {"id": call_id, "name": fname, "args": args_obj},
                        "thoughtSignature": PLACEHOLDER_THOUGHT_SIGNATURE,
                    }
                    extra_parts.append(part)
                status = str(resp_obj.get("status") or "completed")
                finish = "MAX_TOKENS" if status == "incomplete" else "STOP"
                chunk: dict[str, Any] = {
                    "candidates": [
                        {
                            "index": 0,
                            "content": {"role": "model", "parts": extra_parts},
                            "finishReason": finish,
                        }
                    ],
                    "modelVersion": model_version,
                }
                if usage:
                    chunk["usageMetadata"] = _gemini_usage_metadata(usage)
                yield chunk, usage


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
