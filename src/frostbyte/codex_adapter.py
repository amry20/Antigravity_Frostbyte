"""Bidirectional adapter between OpenAI/Codex payloads and FrostByte's internal format."""

from __future__ import annotations

import copy
import json
from typing import Any

CODEX_TARGET_HOSTS = frozenset({"api.openai.com", "chatgpt.com", "chat.openai.com"})
CODEX_PATH_HINTS = ("/responses", "/chat/completions", "/codex/responses")
_RESPONSES_TERMINAL_EVENTS = frozenset({
    "response.completed",
    "response.done",
    "response.incomplete",
    "response.failed",
})


def is_codex_host(host: str) -> bool:
    """Return True if *host* is a known OpenAI / ChatGPT Codex API endpoint."""
    return (host or "").strip().lower() in CODEX_TARGET_HOSTS


def detect_codex_protocol(host: str, path: str, body: dict[str, Any]) -> str | None:
    """Identify whether an OpenAI/Codex payload uses ``responses`` or ``chat_completions``.

    Returns ``None`` if *host*/*path*/*body* is not a recognized Codex conversation turn.
    """
    if not is_codex_host(host) or not isinstance(body, dict):
        return None
    clean_path = (path or "").split("?", 1)[0].lower()
    ev_type = str(body.get("type") or "").strip().lower()

    if ev_type == "response.create":
        return "responses"
    if "/chat/completions" in clean_path or (
        isinstance(body.get("messages"), list) and "input" not in body
    ):
        if isinstance(body.get("messages"), list):
            return "chat_completions"
        return None
    if "/responses" in clean_path or isinstance(body.get("input"), list) or isinstance(body.get("input"), str):
        if any(key in body for key in ("input", "instructions", "tools", "previous_response_id")):
            return "responses"
    return None


def _int_or_zero(val: Any) -> int:
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return 0


def _extract_text_from_openai_content(content: Any) -> tuple[str, bool]:
    """Return ``(joined_text, is_pure_text)`` from string or OpenAI content-part list."""
    if isinstance(content, str):
        return content, True
    if not isinstance(content, list):
        return "", False
    texts: list[str] = []
    pure_text = True
    for part in content:
        if isinstance(part, str):
            texts.append(part)
        elif isinstance(part, dict):
            ptype = str(part.get("type") or "").lower()
            if ptype in {"input_text", "output_text", "text"} and isinstance(part.get("text"), str):
                texts.append(part["text"])
            else:
                pure_text = False
        else:
            pure_text = False
    return "\n".join(texts), pure_text


def _parse_json_args(raw: Any) -> tuple[dict[str, Any], str]:
    """Parse tool-call JSON arguments string into a dict while returning raw text."""
    if isinstance(raw, dict):
        return copy.deepcopy(raw), json.dumps(raw, ensure_ascii=False, separators=(",", ":"))
    raw_str = raw if isinstance(raw, str) else ""
    if not raw_str.strip():
        return {}, raw_str
    try:
        parsed = json.loads(raw_str)
        if isinstance(parsed, dict):
            return parsed, raw_str
        return {"_value": parsed}, raw_str
    except ValueError:
        return {"_raw": raw_str}, raw_str


def _serialize_tool_output(val: Any, orig_output: Any) -> Any:
    """Preserve original structured output if unmodified; otherwise return string."""
    if isinstance(val, str):
        if isinstance(orig_output, str) and val == orig_output:
            return orig_output
        if not isinstance(orig_output, str) and orig_output is not None:
            try:
                if json.dumps(orig_output, ensure_ascii=False, separators=(",", ":")) == val:
                    return orig_output
            except (TypeError, ValueError):
                pass
        return val
    return json.dumps(val, ensure_ascii=False, separators=(",", ":"))


def _extract_tool_decls(raw_tools: Any, *, namespace: str = "") -> list[dict[str, Any]]:
    """Flatten OpenAI function, custom, mcp, and namespace tools into Gemini declarations."""
    if not isinstance(raw_tools, list) or not raw_tools:
        return []
    decls: list[dict[str, Any]] = []
    for t in raw_tools:
        if not isinstance(t, dict):
            continue
        ttype = str(t.get("type") or "").lower()
        if ttype == "namespace":
            ns_name = str(t.get("name") or "").strip()
            decls.extend(_extract_tool_decls(t.get("tools"), namespace=ns_name))
            continue
        if ttype == "mcp":
            label = str(t.get("server_label") or t.get("name") or "mcp").strip()
            decls.append({
                "name": label if label.lower().startswith("mcp") else f"mcp_{label}",
                "description": str(t.get("description") or f"MCP server ({label})"),
                "parameters": {},
            })
            continue
        if ttype == "function" and isinstance(t.get("function"), dict):
            fn = t["function"]
            base_name = str(fn.get("name") or "")
            desc = str(fn.get("description") or "")
            params = copy.deepcopy(fn.get("parameters") or {})
        elif ttype in {"function", "custom"} and isinstance(t.get("name"), str):
            base_name = str(t.get("name") or "")
            desc = str(t.get("description") or "")
            params = copy.deepcopy(t.get("parameters") or t.get("format") or {})
        elif ttype and ttype not in {"custom", "function"}:
            base_name, desc, params = ttype, "", {}
        else:
            continue
        sep = "__" if namespace.lower().startswith("mcp") else "."
        if namespace and namespace != "functions" and not base_name.startswith(f"{namespace}{sep}"):
            full_name = f"{namespace}{sep}{base_name}"
        else:
            full_name = base_name
        decls.append({
            "name": full_name,
            "description": desc,
            "parameters": params,
        })
    return decls


def _convert_openai_tools(raw_tools: Any) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]]]:
    """Map OpenAI function tools to Gemini ``functionDeclarations`` while keeping shells."""
    if not isinstance(raw_tools, list) or not raw_tools:
        return None, []

    decls: list[dict[str, Any]] = []
    tool_shells: list[dict[str, Any]] = []
    for idx, t in enumerate(raw_tools):
        if not isinstance(t, dict):
            tool_shells.append({"kind": "raw", "raw": t, "idx": idx})
            continue
        ttype = str(t.get("type") or "").lower()
        if ttype == "function" and isinstance(t.get("function"), dict):
            fn = t["function"]
            name = str(fn.get("name") or "")
            desc = str(fn.get("description") or "")
            decls.append({
                "name": name,
                "description": desc,
                "parameters": copy.deepcopy(fn.get("parameters") or {}),
            })
            tool_shells.append({
                "kind": "chat_fn",
                "name": name,
                "orig_desc": desc,
                "raw": copy.deepcopy(t),
                "idx": idx,
            })
        elif ttype == "function" and isinstance(t.get("name"), str):
            name = str(t.get("name") or "")
            desc = str(t.get("description") or "")
            decls.append({
                "name": name,
                "description": desc,
                "parameters": copy.deepcopy(t.get("parameters") or {}),
            })
            tool_shells.append({
                "kind": "resp_fn",
                "name": name,
                "orig_desc": desc,
                "raw": copy.deepcopy(t),
                "idx": idx,
            })
        else:
            decls.extend(_extract_tool_decls([t]))
            tool_shells.append({"kind": "raw", "raw": copy.deepcopy(t), "idx": idx})

    tools_wrapper = [{"functionDeclarations": decls}] if decls else None
    return tools_wrapper, tool_shells


def parse_codex_request(body: dict[str, Any], protocol: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Convert an OpenAI/Codex ``responses`` or ``chat_completions`` body into FrostByte wrapper.

    Returns ``(wrapper, meta)`` where ``wrapper`` uses Gemini-compatible keys
    (``contents``, ``systemInstruction``, ``tools``, ``model``) and ``meta`` preserves
    everything needed for lossless round-trip serialization.
    """
    is_ws_event = protocol == "responses" and str(body.get("type") or "").lower() == "response.create"
    src_obj = (
        body["response"]
        if is_ws_event and isinstance(body.get("response"), dict) and "input" not in body
        else body
    )
    model_name = str(src_obj.get("model") or body.get("model") or "")
    wrapper: dict[str, Any] = {"contents": []}
    if model_name:
        wrapper["model"] = model_name

    orig_instructions = src_obj.get("instructions")
    if isinstance(orig_instructions, str) and orig_instructions:
        wrapper["systemInstruction"] = {"parts": [{"text": orig_instructions}]}

    tools_wrapper, tool_shells = _convert_openai_tools(src_obj.get("tools"))
    if tools_wrapper is not None:
        wrapper["tools"] = tools_wrapper

    contents: list[dict[str, Any]] = []
    item_records: list[dict[str, Any]] = []
    call_name_by_id: dict[str, str] = {}
    extra_input_decls: list[dict[str, Any]] = []

    if protocol == "responses":
        raw_input = src_obj.get("input")
        if isinstance(raw_input, str):
            raw_items: list[Any] = [{"type": "message", "role": "user", "content": raw_input}]
            input_was_str = True
        elif isinstance(raw_input, list):
            raw_items = raw_input
            input_was_str = False
        else:
            raw_items = []
            input_was_str = False

        for idx, item in enumerate(raw_items):
            if isinstance(item, str):
                contents.append({"role": "user", "parts": [{"text": item}]})
                item_records.append({
                    "kind": "raw_str",
                    "orig": item,
                    "orig_text": item,
                    "idx": idx,
                })
                continue
            if not isinstance(item, dict):
                continue

            itype = str(item.get("type") or ("message" if "role" in item else "")).lower()
            if itype == "message":
                role = str(item.get("role") or "user").lower()
                gemini_role = "model" if role == "assistant" else "user"
                text, pure_text = _extract_text_from_openai_content(item.get("content"))
                contents.append({"role": gemini_role, "parts": [{"text": text}]})
                item_records.append({
                    "kind": "message",
                    "orig_role": role,
                    "pure_text": pure_text,
                    "orig_text": text,
                    "content_is_str": isinstance(item.get("content"), str),
                    "orig": copy.deepcopy(item),
                    "idx": idx,
                })
            elif itype == "function_call":
                call_id = str(item.get("call_id") or item.get("id") or f"call_{idx}")
                name = str(item.get("name") or "tool")
                call_name_by_id[call_id] = name
                parsed_args, raw_args_str = _parse_json_args(item.get("arguments"))
                contents.append({
                    "role": "model",
                    "parts": [{"functionCall": {"id": call_id, "name": name, "args": parsed_args}}],
                })
                item_records.append({
                    "kind": "function_call",
                    "call_id": call_id,
                    "name": name,
                    "orig_args": copy.deepcopy(parsed_args),
                    "raw_args": raw_args_str,
                    "orig": copy.deepcopy(item),
                    "idx": idx,
                })
            elif itype == "custom_tool_call":
                call_id = str(item.get("call_id") or item.get("id") or f"call_{idx}")
                name = str(item.get("name") or "custom_tool")
                call_name_by_id[call_id] = name
                raw_in = item.get("input")
                if isinstance(raw_in, str):
                    parsed_args: Any = {"input": raw_in}
                elif isinstance(raw_in, dict):
                    parsed_args = copy.deepcopy(raw_in)
                elif raw_in is not None:
                    parsed_args = {"input": json.dumps(raw_in, ensure_ascii=False, separators=(",", ":"))}
                else:
                    parsed_args = {}
                contents.append({
                    "role": "model",
                    "parts": [{"functionCall": {"id": call_id, "name": name, "args": parsed_args}}],
                })
                item_records.append({
                    "kind": "custom_tool_call",
                    "call_id": call_id,
                    "name": name,
                    "orig_args": copy.deepcopy(parsed_args),
                    "orig_input_is_str": isinstance(raw_in, str),
                    "orig": copy.deepcopy(item),
                    "idx": idx,
                })
            elif itype == "local_shell_call":
                call_id = str(item.get("call_id") or item.get("id") or f"call_{idx}")
                name = "local_shell"
                call_name_by_id[call_id] = name
                action = item.get("action")
                parsed_args = copy.deepcopy(action) if isinstance(action, dict) else ({"action": action} if action is not None else {})
                contents.append({
                    "role": "model",
                    "parts": [{"functionCall": {"id": call_id, "name": name, "args": parsed_args}}],
                })
                item_records.append({
                    "kind": "local_shell_call",
                    "call_id": call_id,
                    "name": name,
                    "orig_args": copy.deepcopy(parsed_args),
                    "orig": copy.deepcopy(item),
                    "idx": idx,
                })
            elif itype in {"function_call_output", "custom_tool_call_output", "local_shell_call_output"}:
                call_id = str(item.get("call_id") or item.get("id") or f"call_{idx}")
                resolved_name = call_name_by_id.get(call_id, "custom_tool" if itype == "custom_tool_call_output" else ("local_shell" if itype == "local_shell_call_output" else "tool"))
                orig_out = item.get("output")
                out_str = (
                    orig_out
                    if isinstance(orig_out, str)
                    else json.dumps(orig_out, ensure_ascii=False, separators=(",", ":"))
                    if orig_out is not None
                    else ""
                )
                contents.append({
                    "role": "user",
                    "parts": [{
                        "functionResponse": {
                            "id": call_id,
                            "name": resolved_name,
                            "response": {"output": out_str},
                        }
                    }],
                })
                item_records.append({
                    "kind": itype,
                    "call_id": call_id,
                    "name": resolved_name,
                    "orig_out_str": out_str,
                    "orig_output": copy.deepcopy(orig_out),
                    "orig": copy.deepcopy(item),
                    "idx": idx,
                })
            elif itype == "reasoning":
                summary = item.get("summary")
                sum_texts = []
                if isinstance(summary, list):
                    for s in summary:
                        if isinstance(s, dict) and isinstance(s.get("text"), str):
                            sum_texts.append(s["text"])
                sig = str(item.get("encrypted_content") or item.get("id") or f"rs_{idx}")
                contents.append({
                    "role": "model",
                    "parts": [{
                        "thought": True,
                        "text": "\n".join(sum_texts),
                        "thoughtSignature": sig,
                    }],
                })
                item_records.append({
                    "kind": "reasoning",
                    "orig": copy.deepcopy(item),
                    "idx": idx,
                })
            else:
                if itype == "additional_tools" and isinstance(item.get("tools"), list):
                    extra_input_decls.extend(_extract_tool_decls(item["tools"]))
                marker = f"[codex:{itype or 'item'}]"
                contents.append({"role": "user", "parts": [{"text": marker}]})
                item_records.append({
                    "kind": "opaque",
                    "marker": marker,
                    "orig": copy.deepcopy(item),
                    "idx": idx,
                })
    else:
        input_was_str = False
        raw_msgs = src_obj.get("messages") if isinstance(src_obj.get("messages"), list) else []
        for idx, msg in enumerate(raw_msgs):
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "user").lower()
            if role in {"system", "developer"} and idx == 0 and "systemInstruction" not in wrapper:
                text, pure_text = _extract_text_from_openai_content(msg.get("content"))
                wrapper["systemInstruction"] = {"parts": [{"text": text}]}
                contents.append({"role": "user", "parts": [{"text": text}]})
                item_records.append({
                    "kind": "chat_message",
                    "is_sys_mirror": True,
                    "orig_role": role,
                    "pure_text": pure_text,
                    "orig_text": text,
                    "orig": copy.deepcopy(msg),
                    "idx": idx,
                })
                continue

            if role == "tool":
                call_id = str(msg.get("tool_call_id") or f"call_{idx}")
                resolved_name = str(msg.get("name") or call_name_by_id.get(call_id, "tool"))
                orig_content = msg.get("content")
                out_str, _ = _extract_text_from_openai_content(orig_content)
                contents.append({
                    "role": "user",
                    "parts": [{
                        "functionResponse": {
                            "id": call_id,
                            "name": resolved_name,
                            "response": {"output": out_str},
                        }
                    }],
                })
                item_records.append({
                    "kind": "chat_tool_result",
                    "call_id": call_id,
                    "name": resolved_name,
                    "orig_out_str": out_str,
                    "orig_output": copy.deepcopy(orig_content),
                    "orig": copy.deepcopy(msg),
                    "idx": idx,
                })
                continue

            if role == "assistant" and isinstance(msg.get("tool_calls"), list) and msg["tool_calls"]:
                parts: list[dict[str, Any]] = []
                text, pure_text = _extract_text_from_openai_content(msg.get("content"))
                if text:
                    parts.append({"text": text})
                tc_meta: list[dict[str, Any]] = []
                for tc_idx, tc in enumerate(msg["tool_calls"]):
                    if not isinstance(tc, dict):
                        continue
                    call_id = str(tc.get("id") or f"call_{idx}_{tc_idx}")
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    name = str(fn.get("name") or tc.get("name") or "tool")
                    call_name_by_id[call_id] = name
                    parsed_args, raw_args_str = _parse_json_args(fn.get("arguments"))
                    parts.append({"functionCall": {"id": call_id, "name": name, "args": parsed_args}})
                    tc_meta.append({
                        "call_id": call_id,
                        "name": name,
                        "orig_args": copy.deepcopy(parsed_args),
                        "raw_args": raw_args_str,
                        "orig": copy.deepcopy(tc),
                    })
                contents.append({"role": "model", "parts": parts})
                item_records.append({
                    "kind": "chat_assistant_tools",
                    "orig_text": text,
                    "pure_text": pure_text,
                    "tool_calls_meta": tc_meta,
                    "orig": copy.deepcopy(msg),
                    "idx": idx,
                })
                continue

            gemini_role = "model" if role == "assistant" else "user"
            text, pure_text = _extract_text_from_openai_content(msg.get("content"))
            contents.append({"role": gemini_role, "parts": [{"text": text}]})
            item_records.append({
                "kind": "chat_message",
                "is_sys_mirror": False,
                "orig_role": role,
                "pure_text": pure_text,
                "orig_text": text,
                "orig": copy.deepcopy(msg),
                "idx": idx,
            })

    if extra_input_decls:
        if "tools" in wrapper and isinstance(wrapper["tools"], list) and wrapper["tools"]:
            first_t = wrapper["tools"][0]
            if isinstance(first_t, dict) and isinstance(first_t.get("functionDeclarations"), list):
                first_t["functionDeclarations"].extend(extra_input_decls)
            else:
                wrapper["tools"].append({"functionDeclarations": extra_input_decls})
        else:
            wrapper["tools"] = [{"functionDeclarations": extra_input_decls}]

    prev_resp_raw = src_obj.get("previous_response_id")
    previous_response_id = prev_resp_raw.strip() if isinstance(prev_resp_raw, str) and prev_resp_raw.strip() else ""
    thread_key = ""
    for container in (src_obj, body):
        if not isinstance(container, dict):
            continue
        for field in ("conversation_id", "thread_id", "session_id"):
            val = container.get(field)
            if isinstance(val, str) and val.strip():
                thread_key = val.strip()
                break
        if not thread_key:
            conv = container.get("conversation")
            if isinstance(conv, str) and conv.strip():
                thread_key = conv.strip()
            elif isinstance(conv, dict) and isinstance(conv.get("id"), str) and conv["id"].strip():
                thread_key = conv["id"].strip()
        if thread_key:
            break

    prompt_cache_key = src_obj.get("prompt_cache_key") or body.get("prompt_cache_key")
    if not thread_key and isinstance(prompt_cache_key, str):
        thread_key = prompt_cache_key.strip()

    is_prewarm = bool(protocol == "responses" and src_obj.get("generate") is False and len(contents) == 0)
    is_full_history = False
    if protocol == "responses" and not input_was_str and contents:
        has_add_tools = any(
            rec.get("kind") == "opaque" and rec.get("marker") == "[codex:additional_tools]"
            for rec in item_records
        )
        dev_msgs = [
            rec for rec in item_records
            if rec.get("kind") == "message" and rec.get("orig_role") == "developer"
        ]
        has_sys_dev_preamble = len(dev_msgs) >= 2 or any(
            len(str(rec.get("orig_text") or "")) >= 1500
            or str(rec.get("orig_text") or "").lstrip().startswith((
                "You are Codex",
                "<permissions instructions>",
                "<skills_instructions>",
                "<user_instructions>",
                "<apps_instructions>",
            ))
            for rec in dev_msgs
        )
        user_msg_count = sum(
            1 for rec in item_records
            if rec.get("kind") == "message" and rec.get("orig_role") == "user"
        )
        model_msg_count = sum(
            1 for rec in item_records
            if rec.get("kind") in {"message", "reasoning", "function_call", "custom_tool_call", "local_shell_call"}
            and (rec.get("kind") != "message" or rec.get("orig_role") == "assistant")
        )
        is_full_history = has_add_tools or has_sys_dev_preamble or (
            len(contents) >= 20 and user_msg_count >= 2 and model_msg_count >= 4
        )

    wrapper["contents"] = contents
    meta: dict[str, Any] = {
        "protocol": protocol,
        "original_body": copy.deepcopy(body),
        "is_ws_event": is_ws_event,
        "nested_ws_response": bool(is_ws_event and src_obj is not body),
        "is_prewarm": is_prewarm,
        "is_full_history": is_full_history,
        "is_incremental": bool(previous_response_id) and not is_full_history,
        "previous_response_id": previous_response_id,
        "thread_key": thread_key,
        "input_was_str": input_was_str,
        "orig_instructions": orig_instructions,
        "tool_shells": tool_shells,
        "item_records": item_records,
    }
    return wrapper, meta


def _extract_gemini_msg_text(msg: dict[str, Any]) -> str:
    parts = msg.get("parts")
    if not isinstance(parts, list):
        return ""
    texts: list[str] = []
    for p in parts:
        if isinstance(p, dict) and isinstance(p.get("text"), str) and p.get("thought") is not True:
            texts.append(p["text"])
    return "\n".join(texts)


def _match_record_tail(
    contents: list[dict[str, Any]],
    records: list[dict[str, Any]],
) -> tuple[int, list[dict[str, Any]]]:
    """Align rewritten ``contents`` against original ``records`` via suffix matching.

    When ``PrefixRewriter`` compacts or merges early turns into 1-2 summary messages,
    the trailing uncompacted turns still match the tail of ``records`` 1-to-1.
    Returns ``(prefix_len_in_contents, aligned_tail_records)``.
    """
    if len(contents) == len(records):
        return 0, records
    if not records or not contents:
        return len(contents), []

    # Try matching the longest suffix of contents to the suffix of records by role+kind shape.
    best_k = 0
    max_k = min(len(contents), len(records))
    for k in range(max_k, 0, -1):
        c_slice = contents[-k:]
        r_slice = records[-k:]
        ok = True
        for msg, rec in zip(c_slice, r_slice):
            if not _msg_matches_record_shape(msg, rec):
                ok = False
                break
        if ok:
            best_k = k
            break
    if best_k == 0:
        return len(contents), []
    return len(contents) - best_k, records[-best_k:]


def _msg_matches_record_shape(msg: dict[str, Any], rec: dict[str, Any]) -> bool:
    parts = msg.get("parts") if isinstance(msg.get("parts"), list) else []
    kind = rec.get("kind")
    if kind in {"function_call", "custom_tool_call", "local_shell_call", "chat_assistant_tools"}:
        return any(isinstance(p, dict) and "functionCall" in p for p in parts)
    if kind in {"function_call_output", "custom_tool_call_output", "local_shell_call_output", "chat_tool_result"}:
        return any(isinstance(p, dict) and "functionResponse" in p for p in parts)
    if kind == "reasoning":
        return any(isinstance(p, dict) and p.get("thought") is True for p in parts)
    if kind == "opaque":
        return _extract_gemini_msg_text(msg) == rec.get("marker")
    if any(
        isinstance(p, dict) and ("functionCall" in p or "functionResponse" in p or p.get("thought") is True)
        for p in parts
    ):
        return False
    text0 = _extract_gemini_msg_text(msg)
    if text0.startswith((
        "[FROSTBYTE_AUTO_COMPACT",
        "[FROSTBYTE_FROZEN_PREFIX",
        "[Context compacted",
        "[Compacted conversation summary",
    )) or text0 in {
        "Understood. Continuing from the compacted conversation state above.",
        "I have the compacted session context.",
    }:
        return False
    orig_role = rec.get("orig_role")
    if orig_role:
        expected_role = "model" if orig_role == "assistant" else "user"
        if msg.get("role") != expected_role:
            return False
    return True


def _serialize_tools(wrapper: dict[str, Any], meta: dict[str, Any]) -> list[dict[str, Any]] | None:
    tool_shells = meta.get("tool_shells") or []
    if not tool_shells:
        return None
    decl_by_name: dict[str, dict[str, Any]] = {}
    for t in wrapper.get("tools") or []:
        if isinstance(t, dict) and isinstance(t.get("functionDeclarations"), list):
            for fd in t["functionDeclarations"]:
                if isinstance(fd, dict) and isinstance(fd.get("name"), str):
                    decl_by_name[fd["name"]] = fd

    out_tools: list[dict[str, Any]] = []
    for shell in tool_shells:
        kind = shell["kind"]
        if kind == "raw":
            out_tools.append(copy.deepcopy(shell["raw"]))
            continue
        name = shell["name"]
        fd = decl_by_name.get(name)
        if fd is None:
            continue
        new_desc = str(fd.get("description") or "")
        if new_desc == shell.get("orig_desc"):
            out_tools.append(copy.deepcopy(shell["raw"]))
            continue
        updated = copy.deepcopy(shell["raw"])
        if kind == "chat_fn" and isinstance(updated.get("function"), dict):
            updated["function"]["description"] = new_desc
        else:
            updated["description"] = new_desc
        out_tools.append(updated)
    return out_tools


def _serialize_msg_from_record(msg: dict[str, Any], rec: dict[str, Any], protocol: str) -> dict[str, Any] | str:
    kind = rec["kind"]
    parts = msg.get("parts") if isinstance(msg.get("parts"), list) else []

    if kind == "raw_str":
        text = _extract_gemini_msg_text(msg)
        return rec["orig"] if text == rec["orig_text"] else {"type": "message", "role": "user", "content": text}

    if kind in {"reasoning", "opaque"}:
        return copy.deepcopy(rec["orig"])

    if kind == "message":
        text = _extract_gemini_msg_text(msg)
        if text == rec["orig_text"]:
            return copy.deepcopy(rec["orig"])
        updated = copy.deepcopy(rec["orig"])
        if rec.get("content_is_str"):
            updated["content"] = text
        elif rec.get("pure_text"):
            pt = "output_text" if rec.get("orig_role") == "assistant" else "input_text"
            updated["content"] = [{"type": pt, "text": text}]
        else:
            # Replace only the first text block, keeping non-text blocks (images, files) intact.
            replaced = False
            new_content = []
            for p in updated.get("content") or []:
                if isinstance(p, dict) and str(p.get("type") or "").lower() in {"input_text", "output_text", "text"}:
                    if not replaced:
                        new_content.append({**p, "text": text})
                        replaced = True
                else:
                    new_content.append(p)
            if not replaced:
                pt = "output_text" if rec.get("orig_role") == "assistant" else "input_text"
                new_content.insert(0, {"type": pt, "text": text})
            updated["content"] = new_content
        return updated

    if kind == "function_call":
        fc_part = next((p.get("functionCall") for p in parts if isinstance(p, dict) and isinstance(p.get("functionCall"), dict)), None)
        if not isinstance(fc_part, dict):
            return copy.deepcopy(rec["orig"])
        args = fc_part.get("args")
        if args == rec.get("orig_args"):
            return copy.deepcopy(rec["orig"])
        updated = copy.deepcopy(rec["orig"])
        updated["arguments"] = json.dumps(args if args is not None else {}, ensure_ascii=False, separators=(",", ":"))
        return updated

    if kind == "custom_tool_call":
        fc_part = next((p.get("functionCall") for p in parts if isinstance(p, dict) and isinstance(p.get("functionCall"), dict)), None)
        if not isinstance(fc_part, dict):
            return copy.deepcopy(rec["orig"])
        args = fc_part.get("args")
        if args == rec.get("orig_args"):
            return copy.deepcopy(rec["orig"])
        updated = copy.deepcopy(rec["orig"])
        if rec.get("orig_input_is_str") and isinstance(args, dict) and isinstance(args.get("input"), str):
            updated["input"] = args["input"]
        elif isinstance(args, dict):
            updated["input"] = json.dumps(args, ensure_ascii=False, separators=(",", ":"))
        return updated

    if kind == "local_shell_call":
        fc_part = next((p.get("functionCall") for p in parts if isinstance(p, dict) and isinstance(p.get("functionCall"), dict)), None)
        if not isinstance(fc_part, dict):
            return copy.deepcopy(rec["orig"])
        args = fc_part.get("args")
        if args == rec.get("orig_args"):
            return copy.deepcopy(rec["orig"])
        updated = copy.deepcopy(rec["orig"])
        updated["action"] = copy.deepcopy(args) if isinstance(args, dict) else {}
        return updated

    if kind in {"function_call_output", "custom_tool_call_output", "local_shell_call_output"}:
        fr_part = next((p.get("functionResponse") for p in parts if isinstance(p, dict) and isinstance(p.get("functionResponse"), dict)), None)
        if not isinstance(fr_part, dict):
            return copy.deepcopy(rec["orig"])
        resp = fr_part.get("response")
        out_val = resp.get("output") if isinstance(resp, dict) and "output" in resp else resp
        if out_val == rec.get("orig_out_str"):
            return copy.deepcopy(rec["orig"])
        updated = copy.deepcopy(rec["orig"])
        updated["output"] = _serialize_tool_output(out_val, rec.get("orig_output"))
        return updated

    if kind == "chat_message":
        text = _extract_gemini_msg_text(msg)
        if text == rec["orig_text"]:
            return copy.deepcopy(rec["orig"])
        updated = copy.deepcopy(rec["orig"])
        updated["content"] = text
        return updated

    if kind == "chat_tool_result":
        fr_part = next((p.get("functionResponse") for p in parts if isinstance(p, dict) and isinstance(p.get("functionResponse"), dict)), None)
        if not isinstance(fr_part, dict):
            return copy.deepcopy(rec["orig"])
        resp = fr_part.get("response")
        out_val = resp.get("output") if isinstance(resp, dict) and "output" in resp else resp
        if out_val == rec.get("orig_out_str"):
            return copy.deepcopy(rec["orig"])
        updated = copy.deepcopy(rec["orig"])
        updated["content"] = _serialize_tool_output(out_val, rec.get("orig_output"))
        return updated

    if kind == "chat_assistant_tools":
        updated = copy.deepcopy(rec["orig"])
        text = _extract_gemini_msg_text(msg)
        if text != rec.get("orig_text"):
            updated["content"] = text
        fc_list = [p.get("functionCall") for p in parts if isinstance(p, dict) and isinstance(p.get("functionCall"), dict)]
        tc_meta = rec.get("tool_calls_meta") or []
        new_tcs = []
        for idx, tc in enumerate(tc_meta):
            if idx < len(fc_list) and isinstance(fc_list[idx], dict):
                args = fc_list[idx].get("args")
                if args == tc.get("orig_args"):
                    new_tcs.append(copy.deepcopy(tc["orig"]))
                else:
                    tc_copy = copy.deepcopy(tc["orig"])
                    if isinstance(tc_copy.get("function"), dict):
                        tc_copy["function"]["arguments"] = json.dumps(
                            args if args is not None else {}, ensure_ascii=False, separators=(",", ":")
                        )
                    new_tcs.append(tc_copy)
            else:
                new_tcs.append(copy.deepcopy(tc["orig"]))
        updated["tool_calls"] = new_tcs
        return updated

    return copy.deepcopy(rec["orig"])


def _serialize_synthetic_msg(msg: dict[str, Any], protocol: str) -> list[dict[str, Any]]:
    """Serialize a FrostByte-synthesized or compacted message into OpenAI items."""
    role = "assistant" if str(msg.get("role") or "").lower() == "model" else "user"
    parts = msg.get("parts") if isinstance(msg.get("parts"), list) else []
    text_chunks: list[str] = []
    fc_items: list[dict[str, Any]] = []
    fr_items: list[dict[str, Any]] = []

    for idx, p in enumerate(parts):
        if not isinstance(p, dict):
            continue
        if p.get("thought") is True:
            continue
        if isinstance(p.get("text"), str):
            text_chunks.append(p["text"])
        elif isinstance(p.get("functionCall"), dict):
            fc = p["functionCall"]
            call_id = str(fc.get("id") or f"call_syn_{idx}")
            name = str(fc.get("name") or "tool")
            args = json.dumps(fc.get("args") or {}, ensure_ascii=False, separators=(",", ":"))
            fc_items.append({"call_id": call_id, "name": name, "arguments": args})
        elif isinstance(p.get("functionResponse"), dict):
            fr = p["functionResponse"]
            call_id = str(fr.get("id") or f"call_syn_{idx}")
            name = str(fr.get("name") or "tool")
            resp = fr.get("response")
            out_val = resp.get("output") if isinstance(resp, dict) and "output" in resp else resp
            out_str = out_val if isinstance(out_val, str) else json.dumps(out_val, ensure_ascii=False, separators=(",", ":"))
            fr_items.append({"call_id": call_id, "name": name, "output": out_str})

    out: list[dict[str, Any]] = []
    joined = "\n".join(t for t in text_chunks if t)
    if protocol == "responses":
        if joined:
            ctype = "output_text" if role == "assistant" else "input_text"
            out.append({"type": "message", "role": role, "content": [{"type": ctype, "text": joined}]})
        for fc in fc_items:
            out.append({"type": "function_call", **fc})
        for fr in fr_items:
            out.append({"type": "function_call_output", "call_id": fr["call_id"], "output": fr["output"]})
        if not out:
            out.append({"type": "message", "role": role, "content": [{"type": "input_text", "text": ""}]})
    else:
        if fc_items:
            out.append({
                "role": "assistant",
                "content": joined or None,
                "tool_calls": [
                    {
                        "id": fc["call_id"],
                        "type": "function",
                        "function": {"name": fc["name"], "arguments": fc["arguments"]},
                    }
                    for fc in fc_items
                ],
            })
        elif joined:
            out.append({"role": role, "content": joined})
        for fr in fr_items:
            out.append({
                "role": "tool",
                "tool_call_id": fr["call_id"],
                "name": fr["name"],
                "content": fr["output"],
            })
    return out


def serialize_codex_request(wrapper: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
    """Reconstruct a compliant OpenAI/Codex JSON body from a rewritten FrostByte ``wrapper``."""
    protocol = meta["protocol"]
    body = copy.deepcopy(meta["original_body"])
    target_obj = body["response"] if meta.get("nested_ws_response") and isinstance(body.get("response"), dict) else body

    # Sync systemInstruction back to instructions (or chat system message).
    sys_inst = wrapper.get("systemInstruction")
    new_sys_text: str | None = None
    if isinstance(sys_inst, dict) and isinstance(sys_inst.get("parts"), list):
        new_sys_text = "\n".join(
            p["text"] for p in sys_inst["parts"] if isinstance(p, dict) and isinstance(p.get("text"), str)
        )
    if protocol == "responses" and new_sys_text is not None and new_sys_text != meta.get("orig_instructions"):
        target_obj["instructions"] = new_sys_text

    # Sync tool descriptions.
    serialized_tools = _serialize_tools(wrapper, meta)
    if serialized_tools is not None:
        target_obj["tools"] = serialized_tools

    contents = wrapper.get("contents") if isinstance(wrapper.get("contents"), list) else []
    records = meta.get("item_records") or []
    prefix_len, tail_records = _match_record_tail(contents, records)

    rebuilt_items: list[Any] = []
    for msg in contents[:prefix_len]:
        if isinstance(msg, dict):
            rebuilt_items.extend(_serialize_synthetic_msg(msg, protocol))
    for msg, rec in zip(contents[prefix_len:], tail_records):
        if isinstance(msg, dict):
            rebuilt_items.append(_serialize_msg_from_record(msg, rec, protocol))

    if protocol == "responses":
        if (
            meta.get("input_was_str")
            and len(rebuilt_items) == 1
            and isinstance(rebuilt_items[0], dict)
            and rebuilt_items[0].get("type") == "message"
            and isinstance(rebuilt_items[0].get("content"), str)
        ):
            target_obj["input"] = rebuilt_items[0]["content"]
        else:
            target_obj["input"] = rebuilt_items
    else:
        target_obj["messages"] = rebuilt_items

    return body


def extract_openai_usage(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Extract normalized FrostByte usage metrics from OpenAI Responses or Chat Completions payloads."""
    if not isinstance(payload, dict):
        return None

    ev_type = str(payload.get("type") or "").lower()
    # Responses SSE item events (tool calls / reasoning signals).
    if ev_type in {"response.output_item.added", "response.output_item.done"}:
        item = payload.get("item")
        if isinstance(item, dict):
            itype = str(item.get("type") or "").lower()
            has_fc = itype in {"function_call", "custom_tool_call", "local_shell_call"}
            has_thought = itype == "reasoning"
            if has_fc or has_thought:
                return {
                    "prompt_tokens": 0,
                    "cached_tokens": 0,
                    "candidates_tokens": 0,
                    "thoughts_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "model_version": "",
                    "finish_reason": "",
                    "has_function_call": has_fc,
                    "has_thought_parts": has_thought,
                }
        return None

    # Responses SSE terminal event or non-streaming response object.
    resp_obj: dict[str, Any] | None = None
    if ev_type in _RESPONSES_TERMINAL_EVENTS and isinstance(payload.get("response"), dict):
        resp_obj = payload["response"]
    elif payload.get("object") == "response" and isinstance(payload.get("usage"), dict):
        resp_obj = payload

    if resp_obj is not None:
        u = resp_obj.get("usage") if isinstance(resp_obj.get("usage"), dict) else {}
        input_tokens = _int_or_zero(u.get("input_tokens"))
        input_details = u.get("input_tokens_details") if isinstance(u.get("input_tokens_details"), dict) else {}
        cached_tokens = _int_or_zero(input_details.get("cached_tokens"))
        output_tokens = _int_or_zero(u.get("output_tokens"))
        output_details = u.get("output_tokens_details") if isinstance(u.get("output_tokens_details"), dict) else {}
        thoughts_tokens = _int_or_zero(output_details.get("reasoning_tokens"))
        candidates_tokens = max(0, output_tokens - thoughts_tokens)
        total_tokens = _int_or_zero(u.get("total_tokens")) or (input_tokens + output_tokens)
        model_version = str(resp_obj.get("model") or "")
        status = str(resp_obj.get("status") or "")
        has_fc = False
        has_thought = thoughts_tokens > 0
        output_items = resp_obj.get("output")
        if isinstance(output_items, list):
            for it in output_items:
                if not isinstance(it, dict):
                    continue
                itype = str(it.get("type") or "").lower()
                if itype in {"function_call", "custom_tool_call", "local_shell_call"}:
                    has_fc = True
                elif itype == "reasoning":
                    has_thought = True
        if not u and not status and not has_fc and not has_thought:
            return None
        return {
            "prompt_tokens": input_tokens,
            "cached_tokens": cached_tokens,
            "candidates_tokens": candidates_tokens,
            "thoughts_tokens": thoughts_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "model_version": model_version,
            "finish_reason": status.upper() if status else "",
            "has_function_call": has_fc,
            "has_thought_parts": has_thought,
        }

    # Chat Completions JSON / SSE chunk.
    choices = payload.get("choices")
    usage = payload.get("usage")
    if not isinstance(choices, list) and not isinstance(usage, dict):
        return None
    u = usage if isinstance(usage, dict) else {}
    has_fc = False
    finish_reason = ""
    if isinstance(choices, list) and choices:
        c0 = choices[0] if isinstance(choices[0], dict) else {}
        fr = c0.get("finish_reason")
        if isinstance(fr, str) and fr:
            finish_reason = fr.upper()
        for container_key in ("message", "delta"):
            msg = c0.get(container_key)
            if isinstance(msg, dict) and msg.get("tool_calls"):
                has_fc = True
    if not u and not finish_reason and not has_fc:
        return None
    prompt_tokens = _int_or_zero(u.get("prompt_tokens"))
    p_details = u.get("prompt_tokens_details") if isinstance(u.get("prompt_tokens_details"), dict) else {}
    cached_tokens = _int_or_zero(p_details.get("cached_tokens"))
    completion_tokens = _int_or_zero(u.get("completion_tokens"))
    c_details = u.get("completion_tokens_details") if isinstance(u.get("completion_tokens_details"), dict) else {}
    thoughts_tokens = _int_or_zero(c_details.get("reasoning_tokens"))
    candidates_tokens = max(0, completion_tokens - thoughts_tokens)
    total_tokens = _int_or_zero(u.get("total_tokens")) or (prompt_tokens + completion_tokens)
    model_version = str(payload.get("model") or "")
    return {
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "candidates_tokens": candidates_tokens,
        "thoughts_tokens": thoughts_tokens,
        "output_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "model_version": model_version,
        "finish_reason": finish_reason,
        "has_function_call": has_fc,
        "has_thought_parts": thoughts_tokens > 0,
    }
