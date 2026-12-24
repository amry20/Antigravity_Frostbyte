"""Shared protocol translation helpers for Gemini Wire <-> OpenAI / Anthropic."""

from __future__ import annotations

import base64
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

    def _walk(node: Any, depth: int = 0) -> Any:
        if isinstance(node, list):
            return [_walk(x, depth + 1) for x in node]
        if not isinstance(node, dict):
            return node
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k in {"$schema", "$id", "nullable"}:
                continue
            if drop_additional and k == "additionalProperties":
                continue
            if k == "type" and isinstance(v, str):
                out[k] = v.lower()
            elif k in _INT_SCHEMA_KEYS and isinstance(v, str) and v.isdigit():
                out[k] = int(v)
            else:
                out[k] = _walk(v, depth + 1)
        if out.get("type") == "array" and "items" not in out:
            out["items"] = {"type": "string"}
        if out.get("type") == "object":
            if depth == 0:
                if "properties" not in out:
                    out["properties"] = {}
            else:
                props = out.get("properties")
                if props is None or (isinstance(props, dict) and len(props) == 0):
                    out.pop("properties", None)
                    if not drop_additional and "additionalProperties" not in out:
                        out["additionalProperties"] = True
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
            raw_params = (
                fn.get("parameters")
                or fn.get("parametersJsonSchema")
                or fn.get("parameters_json_schema")
                or {}
            )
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


def extract_function_response_text(fr: dict[str, Any]) -> str:
    """Extract serialized text payload from a Gemini ``functionResponse`` object.

    Supports both classic ``fr["response"]`` (str/dict/list) and Gemini v1beta
    multimodal ``fr["parts"]`` (text or text/json ``inlineData``), combining both
    when present so tool outputs are never silently dropped as ``{}``.
    """
    chunks: list[str] = []
    resp_val = fr.get("response")
    if isinstance(resp_val, str):
        if resp_val:
            chunks.append(resp_val)
    elif isinstance(resp_val, dict):
        if resp_val:
            chunks.append(json.dumps(resp_val, ensure_ascii=False, separators=(",", ":")))
    elif resp_val is not None:
        chunks.append(json.dumps(resp_val, ensure_ascii=False, separators=(",", ":")))

    fr_parts = fr.get("parts")
    if isinstance(fr_parts, list):
        for sub in fr_parts:
            if not isinstance(sub, dict):
                if isinstance(sub, str) and sub:
                    chunks.append(sub)
                continue
            if isinstance(sub.get("text"), str) and sub["text"]:
                chunks.append(sub["text"])
                continue
            inline = sub.get("inlineData") or sub.get("inline_data")
            if isinstance(inline, dict):
                mime = str(inline.get("mimeType") or inline.get("mime_type") or "").lower()
                b64 = str(inline.get("data") or "")
                if b64 and (mime.startswith("text/") or "json" in mime or "xml" in mime or "csv" in mime):
                    try:
                        decoded = base64.b64decode(b64).decode("utf-8", errors="replace")
                        if decoded:
                            chunks.append(decoded)
                            continue
                    except Exception:
                        pass
                chunks.append(f"[inlineData:{mime or 'binary'} {len(b64)} b64 chars]")
                continue
            chunks.append(json.dumps(sub, ensure_ascii=False, separators=(",", ":")))

    if chunks:
        return "\n".join(chunks)
    return "{}"
