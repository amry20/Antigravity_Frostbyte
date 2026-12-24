"""Shared protocol translation helpers for Gemini Wire <-> OpenAI / Anthropic."""

from __future__ import annotations

import json
import uuid
from typing import Any

from .. import PLACEHOLDER_THOUGHT_SIGNATURE

_INT_SCHEMA_KEYS = frozenset({"minItems", "maxItems", "minLength", "maxLength", "minProperties", "maxProperties"})
_DROP_SCHEMA_KEYS = frozenset({"$schema", "$id", "additionalProperties"})


def extract_system_text(gemini_req: dict[str, Any]) -> str:
    """Extract concatenated system instruction text from a Gemini request."""
    sys_inst = gemini_req.get("systemInstruction") or gemini_req.get("system_instruction")
    if isinstance(sys_inst, str):
        return sys_inst.strip()
    if isinstance(sys_inst, dict):
        parts = sys_inst.get("parts") or []
        texts = [str(p.get("text") or "") for p in parts if isinstance(p, dict) and p.get("text")]
        return "\n".join(texts).strip()
    return ""


def normalize_json_schema(schema: Any, *, drop_additional: bool = False) -> dict[str, Any]:
    """Normalize Gemini function parameter schemas for OpenAI / Anthropic."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}

    def _walk(node: Any) -> Any:
        if isinstance(node, list):
            return [_walk(x) for x in node]
        if not isinstance(node, dict):
            return node
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k == "$schema" or k == "$id":
                continue
            if drop_additional and k == "additionalProperties":
                continue
            if k == "type" and isinstance(v, str):
                out[k] = v.lower()
            elif k in _INT_SCHEMA_KEYS and isinstance(v, str) and v.isdigit():
                out[k] = int(v)
            else:
                out[k] = _walk(v)
        return out

    result = _walk(schema)
    if not isinstance(result, dict):
        return {"type": "object", "properties": {}}
    if result.get("type") != "object":
        result.setdefault("type", "object")
    if result.get("type") == "object" and "properties" not in result:
        result["properties"] = {}
    return result


def extract_gemini_tools(gemini_req: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract normalized tool declarations ``[{name, description, parameters}]``."""
    decls: list[dict[str, Any]] = []
    for entry in gemini_req.get("tools") or []:
        if not isinstance(entry, dict):
            continue
        fns = entry.get("functionDeclarations") or entry.get("function_declarations") or []
        if not isinstance(fns, list):
            continue
        for fn in fns:
            if not isinstance(fn, dict):
                continue
            name = str(fn.get("name") or "").strip()
            if not name:
                continue
            raw_params = fn.get("parameters") or fn.get("parametersJsonSchema") or {}
            decls.append({
                "name": name,
                "description": str(fn.get("description") or ""),
                "parameters": normalize_json_schema(raw_params),
            })
    return decls


def new_call_id(prefix: str = "call") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def make_gemini_chunk(
    *,
    parts: list[dict[str, Any]],
    finish_reason: str | None = None,
    usage: dict[str, int] | None = None,
    model_version: str = "",
) -> dict[str, Any]:
    """Build a standard Gemini ``GenerateContentResponse`` object (unary or SSE chunk)."""
    candidate: dict[str, Any] = {
        "index": 0,
        "content": {"role": "model", "parts": parts},
    }
    if finish_reason:
        candidate["finishReason"] = finish_reason
    resp: dict[str, Any] = {"candidates": [candidate]}
    if usage:
        um: dict[str, Any] = {
            "promptTokenCount": int(usage.get("prompt_tokens", 0)),
            "candidatesTokenCount": int(usage.get("candidates_tokens", 0)),
            "totalTokenCount": int(usage.get("prompt_tokens", 0)) + int(usage.get("candidates_tokens", 0)),
        }
        if usage.get("cached_tokens"):
            um["cachedContentTokenCount"] = int(usage["cached_tokens"])
        if usage.get("thoughts_tokens"):
            um["thoughtsTokenCount"] = int(usage["thoughts_tokens"])
        resp["usageMetadata"] = um
    if model_version:
        resp["modelVersion"] = model_version
    return resp


def make_gemini_function_call_part(name: str, args: dict[str, Any], call_id: str = "") -> dict[str, Any]:
    """Emit a Gemini ``functionCall`` part with the valid base64 placeholder signature."""
    fc: dict[str, Any] = {"name": name, "args": args if isinstance(args, dict) else {}}
    if call_id:
        fc["id"] = call_id
    return {
        "functionCall": fc,
        "thoughtSignature": PLACEHOLDER_THOUGHT_SIGNATURE,
    }


def make_gemini_thought_part(text: str) -> dict[str, Any]:
    return {"text": text, "thought": True}


def format_sse_data(obj: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(obj, ensure_ascii=False, separators=(',', ':'))}\n\n".encode("utf-8")


def parse_json_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return {}
        try:
            val = json.loads(s)
            if isinstance(val, dict):
                return val
            return {"value": val}
        except Exception:
            return {"_raw": s}
    return {}
