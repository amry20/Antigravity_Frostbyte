"""Shared protocol translation helpers for Gemini Wire <-> OpenAI / Anthropic."""

from __future__ import annotations

import base64
from copy import deepcopy
import json
import re
import uuid
from typing import Any

from .. import PLACEHOLDER_THOUGHT_SIGNATURE
from ._protocol import (
    UpstreamProtocolError,
    UpstreamStreamError,
    build_upstream_stream_error,
    iter_sse_events,
)

_INT_SCHEMA_KEYS = frozenset({"minItems", "maxItems", "minLength", "maxLength", "minProperties", "maxProperties"})
_DROP_SCHEMA_KEYS = frozenset({"$schema", "$id", "additionalProperties"})
_UNICODE_PROP_PATTERN_RE = re.compile(r"\\[pP]\{[^}]+\}")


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
    """Normalize schema nodes, never property names or literal JSON data.

    Definitions are deliberately opaque: refs and their targets must stay intact.
    """
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}

    maps = {"properties", "patternProperties", "dependentSchemas"}
    singles = {"items", "additionalProperties", "additionalItems", "contains", "not",
               "if", "then", "else", "propertyNames", "unevaluatedProperties", "unevaluatedItems"}
    arrays = {"anyOf", "oneOf", "allOf", "prefixItems"}

    def walk(node: Any, *, root: bool = False) -> Any:
        if not isinstance(node, dict):
            return deepcopy(node)
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key in {"$schema", "$id", "nullable"}:
                continue
            if drop_additional and key == "additionalProperties":
                continue
            if key == "type":
                out[key] = value.lower() if isinstance(value, str) else [
                    t.lower() if isinstance(t, str) else t for t in value
                ] if isinstance(value, list) else deepcopy(value)
            elif key in _INT_SCHEMA_KEYS and isinstance(value, str) and value.isdigit():
                out[key] = int(value)
            elif key in maps and isinstance(value, dict):
                out[key] = {name: walk(child) for name, child in value.items()}
            elif key in singles:
                out[key] = [walk(child) for child in value] if isinstance(value, list) else walk(value)
            elif key in arrays and isinstance(value, list):
                out[key] = [walk(child) for child in value]
            else:
                out[key] = deepcopy(value)
        if out.get("type") == "array" and "items" not in out:
            out["items"] = {"type": "string"}
        if out.get("type") == "object":
            if root:
                out.setdefault("properties", {})
            elif not out.get("properties"):
                out.pop("properties", None)
                if not drop_additional:
                    out.setdefault("additionalProperties", True)
        if node.get("nullable") is True:
            # Wrapping also handles enum/const/$ref: a type union alone does not
            # permit null when another constraint excludes it.
            out = {"anyOf": [out, {"type": "null"}]}
        return out

    return walk(schema, root=True)


def strip_unicode_property_patterns(schema: Any) -> Any:
    """Remove regex ``pattern`` / ``patternProperties`` using Unicode property escapes (``\\p{...}``/``\\P{...}``).

    Codex / OpenAI Responses rejects JSON Schema regexes containing ``\\p{...}`` or ``\\P{...}`` with HTTP 400.
    """
    if isinstance(schema, list):
        return [strip_unicode_property_patterns(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key == "pattern" and isinstance(value, str) and _UNICODE_PROP_PATTERN_RE.search(value):
            continue
        if key == "patternProperties" and isinstance(value, dict):
            kept = {
                pat: strip_unicode_property_patterns(sub)
                for pat, sub in value.items()
                if not (isinstance(pat, str) and _UNICODE_PROP_PATTERN_RE.search(pat))
            }
            if kept:
                out[key] = kept
            continue
        out[key] = strip_unicode_property_patterns(value)
    return out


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


def make_gemini_function_call_part(
    name: str,
    args: dict[str, Any],
    call_id: str = "",
    *,
    thought_signature: str = "",
) -> dict[str, Any]:
    """Emit a Gemini ``functionCall`` part with a real or valid base64 placeholder signature."""
    fc: dict[str, Any] = {"name": name, "args": args if isinstance(args, dict) else {}}
    if call_id:
        fc["id"] = call_id
    return {
        "functionCall": fc,
        "thoughtSignature": thought_signature or PLACEHOLDER_THOUGHT_SIGNATURE,
    }


def make_gemini_thought_part(text: str) -> dict[str, Any]:
    return {"text": text, "thought": True}


def format_sse_data(obj: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(obj, ensure_ascii=False, separators=(',', ':'))}\n\n".encode("utf-8")


def parse_json_args(raw: Any) -> dict[str, Any]:
    """Parse a complete JSON object; never fabricate arguments from bad JSON."""
    from ._protocol import UpstreamProtocolError

    if isinstance(raw, str):
        try:
            raw = json.loads(raw, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
        except (ValueError, TypeError) as exc:
            raise UpstreamProtocolError("Tool arguments are not valid complete JSON") from exc
    if not isinstance(raw, dict):
        raise UpstreamProtocolError("Tool arguments must be a JSON object")
    try:
        json.dumps(raw, allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise UpstreamProtocolError("Tool arguments contain invalid JSON values") from exc
    return raw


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
