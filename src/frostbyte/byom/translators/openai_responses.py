"""Gemini/CloudCode <-> OpenAI Responses API translator (ChatGPT Codex & OpenAI /v1/responses)."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import uuid
from typing import Any, Iterator

from .. import PLACEHOLDER_THOUGHT_SIGNATURE
from ..config import BYOMModelConfig, BYOMProviderConfig
from ..replay_cache import ReplayCache, default_replay_cache
from ._request import prepare_media, tool_controls, structured_output, generation_limits
from . import (extract_function_response_text, extract_gemini_tools, extract_system_text,
               strip_unicode_property_patterns,
               UpstreamProtocolError, build_upstream_stream_error, iter_sse_events, parse_json_args, make_gemini_chunk,
               make_gemini_function_call_part, make_gemini_thought_part)
from .sanitize import sanitize_gemini_history
from .tool_args import ToolResponseContext, normalize_outgoing_tool_call

_GPT_NUMERIC_RE = re.compile(r"^gpt-(\d+)\.(\d+)(?:$|[-\s_.])", re.I)

CODEX_SUPPORTED_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh")
OFFICIAL_OPENAI_RESPONSES_EFFORTS: tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh")
_EFFORT_ORDER: dict[str, int] = {"none": 0, "minimal": 1, "low": 2, "medium": 3, "high": 4, "xhigh": 5}
_SERVER_REPLAY_ID_PREFIXES: tuple[str, ...] = ("rs_", "fc_", "resp_", "msg_")


def resolve_responses_effort(
    effort: str,
    *,
    codex_backend: bool,
    model_efforts: list[str] | tuple[str, ...] = (),
) -> str:
    """Resolve and clamp reasoning effort to the backend + model supported ladder."""
    ladder = CODEX_SUPPORTED_EFFORTS if codex_backend else OFFICIAL_OPENAI_RESPONSES_EFFORTS
    normalized_model = [e.strip().lower() for e in (model_efforts or ()) if isinstance(e, str) and e.strip()]
    allowed = tuple(e for e in ladder if e in normalized_model) if normalized_model else ladder
    if not allowed:
        allowed = ladder

    eff = (effort or "").strip().lower()
    if eff == "none":
        eff = "low" if codex_backend else "none"
    elif eff in {"max", "ultra"}:
        eff = "xhigh" if "xhigh" in allowed else "high"
    elif eff == "minimal" and "minimal" not in allowed:
        eff = "low"

    if eff in allowed:
        return eff
    target_rank = _EFFORT_ORDER.get(eff, _EFFORT_ORDER["medium"])
    # Pick closest supported effort (preferring same or lower rank on ties).
    return min(allowed, key=lambda cand: (abs(_EFFORT_ORDER.get(cand, 3) - target_rank), _EFFORT_ORDER.get(cand, 3)))


def sanitize_codex_replay_items(
    items: list[dict[str, Any]],
    *,
    store: bool = False,
) -> list[dict[str, Any]]:
    """Drop ``item_reference`` entries and strip server-generated item IDs on ``store: false`` replays."""
    cleaned: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "item_reference":
            continue
        if not store:
            item_id = item.get("id")
            if isinstance(item_id, str) and item_id.startswith(_SERVER_REPLAY_ID_PREFIXES):
                item = {k: v for k, v in item.items() if k != "id"}
        cleaned.append(item)
    return cleaned


def uses_developer_prefix(model_id: str) -> bool:
    """Return True for numeric GPT >= 6.2 models where leading ``developer`` messages cache cleanly."""
    clean = (model_id or "").strip().lower().rsplit("/", 1)[-1]
    m = _GPT_NUMERIC_RE.match(clean)
    if not m:
        return False
    major, minor = int(m.group(1)), int(m.group(2))
    return (major, minor) >= (6, 2)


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
    from ..sessions import conversation_key

    identity = conversation_key(gemini_req)
    seed = f"fb-byom|{model_id}|{identity}" if identity else f"fb-byom|{model_id}|{instructions}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, seed))


def gemini_to_openai_responses(
    gemini_req: dict[str, Any],
    *,
    provider: BYOMProviderConfig,
    model: BYOMModelConfig,
    stream: bool,
    effort: str = "",
    prompt_cache_control: bool = True,
    skip_cache: bool = False,
    replay_cache: ReplayCache | None = None,
    codex_backend: bool = False,
) -> dict[str, Any]:
    """Translate a Gemini ``generateContent`` request to OpenAI Responses API payload."""
    gemini_req = sanitize_gemini_history(prepare_media(gemini_req, model=model, dialect="responses"))
    cache = replay_cache or default_replay_cache
    instructions = extract_system_text(gemini_req)
    if model.system_prompt:
        instructions = f"{instructions}\n\n{model.system_prompt}" if instructions else model.system_prompt
    developer_prefix = ""
    if codex_backend and prompt_cache_control and not skip_cache and instructions and uses_developer_prefix(model.id):
        developer_prefix = instructions
        instructions = "You are a helpful coding assistant."
    elif codex_backend and not instructions:
        instructions = "You are a helpful coding assistant."

    input_items: list[dict[str, Any]] = []
    if developer_prefix:
        input_items.append({
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": developer_prefix}],
        })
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
            replayed_reasoning: list[dict[str, Any]] = []
            if model.preserve_reasoning and func_calls:
                first_fc = func_calls[0]
                cached_items = cache.lookup_responses_reasoning(
                    first_fc["call_id"],
                    first_fc["name"],
                    parse_json_args(first_fc["arguments"]),
                )
                if cached_items:
                    replayed_reasoning.extend(cached_items)
            input_items.extend(replayed_reasoning)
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
    input_items = sanitize_codex_replay_items(sanitized_items, store=False)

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
            "parameters": strip_unicode_property_patterns(td["parameters"]),
            "strict": False,
        }
        for td in tools
    ]
    if tools_out:
        payload["tools"] = tools_out
        payload["tool_choice"] = choice

    # Reasoning effort
    gen_cfg, max_out, eff, _ = generation_limits(gemini_req, model, effort)
    if model.reasoning and eff and eff != "off":
        eff = resolve_responses_effort(eff, codex_backend=codex_backend, model_efforts=model.thinking_efforts)
        payload["reasoning"] = {"effort": eff, "summary": "auto"}
        if model.preserve_reasoning:
            payload["include"] = ["reasoning.encrypted_content"]

    # Opt-in Fast switch (service_tier: "priority") for gpt-* models on OpenAI Responses / ChatGPT Codex
    if getattr(model, "fast", False) and (model.id or "").strip().lower().startswith("gpt-"):
        payload["service_tier"] = "priority"

    # The ChatGPT Codex backend rejects max_output_tokens; keep this explicit
    # rather than pretending the cap is enforced there.
    if not codex_backend:
        if max_out is not None:
            payload["max_output_tokens"] = max_out
        if gen_cfg.get("temperature") is not None and not model.reasoning:
            payload["temperature"] = float(gen_cfg["temperature"])

    structured_output(gemini_req, payload, dialect="responses", codex=codex_backend)
    text_fmt = payload.get("text", {}).get("format") if isinstance(payload.get("text"), dict) else None
    if isinstance(text_fmt, dict) and isinstance(text_fmt.get("schema"), dict):
        text_fmt["schema"] = strip_unicode_property_patterns(text_fmt["schema"])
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
    tool_ctx: ToolResponseContext | None = None,
) -> Iterator[tuple[dict[str, Any], dict[str, int]]]:
    """Translate streams, requiring a valid terminal event before releasing tools."""
    pending: dict[str, dict[str, Any]] = {}
    saw_text = False
    saw_thought = False
    for event_name, evt in iter_sse_events(resp):
        if evt == "[DONE]":
            break
        etype = evt.get("type") or event_name
        if etype in {"response.failed", "error"}:
            raise build_upstream_stream_error(evt, event=etype, default_message="Responses upstream failed")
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
            converted, usage = openai_responses_to_gemini_unary(
                obj, model_version=model_version, replay_cache=replay_cache, tool_ctx=tool_ctx
            )
            candidate = converted["candidates"][0]
            parts = candidate["content"]["parts"]
            parts = [p for p in parts if not (saw_text and "text" in p and not p.get("thought")) and not (saw_thought and p.get("thought"))]
            calls = {p["functionCall"]["id"]: p for p in parts if "functionCall" in p}
            if candidate["finishReason"] == "STOP":
                for cid, item in pending.items():
                    fn_args = normalize_outgoing_tool_call(item["name"], parse_json_args(item["arguments"]), tool_ctx)
                    part = make_gemini_function_call_part(item["name"], fn_args, cid)
                    if cid in calls and calls[cid] != part:
                        raise UpstreamProtocolError("Conflicting completed function call")
                    if cid not in calls:
                        parts.append(part)
            yield make_gemini_chunk(parts=parts, finish_reason=candidate["finishReason"], usage=usage or None, model_version=model_version), usage
            return
    raise UpstreamProtocolError("Responses stream ended without a terminal response")


def openai_responses_to_gemini_unary(
    resp_obj: dict[str, Any],
    *,
    model_version: str = "",
    replay_cache: ReplayCache | None = None,
    tool_ctx: ToolResponseContext | None = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Convert a native JSON response, rejecting errors and nonterminal objects."""
    if not isinstance(resp_obj, dict):
        raise UpstreamProtocolError("Invalid or failed Responses response")
    if resp_obj.get("error"):
        raise build_upstream_stream_error(resp_obj, default_message="Invalid or failed Responses response")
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
    cache = replay_cache or default_replay_cache
    parts: list[dict[str, Any]] = []
    ids: set[str] = set()
    encrypted_reasoning: list[dict[str, Any]] = []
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
            fn_args = normalize_outgoing_tool_call(item["name"], parse_json_args(item.get("arguments")), tool_ctx)
            if encrypted_reasoning:
                cache.store_responses_reasoning(cid, item["name"], fn_args, encrypted_reasoning)
            parts.append(make_gemini_function_call_part(item["name"], fn_args, cid))
        elif kind == "reasoning":
            if item.get("encrypted_content"):
                r_item: dict[str, Any] = {
                    "type": "reasoning",
                    "encrypted_content": item["encrypted_content"],
                }
                if isinstance(item.get("summary"), list):
                    r_item["summary"] = item["summary"]
                encrypted_reasoning.append(r_item)
            for block in item.get("summary") or []:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    parts.append(make_gemini_thought_part(block["text"]))
    usage: dict[str, Any] = _extract_responses_usage(resp_obj.get("usage"))
    service_tier = str(resp_obj.get("service_tier") or "").strip()
    if service_tier:
        usage["service_tier"] = service_tier
    return make_gemini_chunk(parts=parts, finish_reason=finish, usage=usage or None, model_version=model_version), usage


def openai_responses_sse_to_gemini_unary(
    resp: Any,
    *,
    model_version: str,
    replay_cache: ReplayCache | None = None,
    tool_ctx: ToolResponseContext | None = None,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Collect an OpenAI Responses SSE stream into a single unary Gemini response."""
    text_buf: list[str] = []
    thought_buf: list[str] = []
    tool_parts: list[dict[str, Any]] = []
    final_usage: dict[str, int] = {}
    finish_reason = "STOP"

    for chunk, usage in iter_openai_responses_sse_to_gemini(
        resp, model_version=model_version, replay_cache=replay_cache, tool_ctx=tool_ctx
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
