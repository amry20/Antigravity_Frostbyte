"""Outgoing tool-call argument repair modeled after agy-byom's protocol/tool_args.go.

Repairs two common non-Gemini model failure modes before tool calls reach Antigravity:
1. Coerces JSON-object strings back into dicts whenever the declared tool schema
   expects an object (recursing into nested object properties, plus ``call_mcp_tool.Arguments``).
2. Strips misplaced ``ArtifactMetadata`` on file writes targeting paths outside the
   conversation's ``Artifact Directory Path``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

ARTIFACT_DIR_MARKER = "Artifact Directory Path:"
_FILE_WRITE_TOOLS = frozenset({"write_file", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content"})
_PATH_ARG_KEYS = ("Path", "path", "TargetFile", "target_file", "file_path", "FilePath")


def _normalize_slashes(path: str) -> str:
    return (path or "").replace("\\", "/")


def _detect_artifact_dir(parts: list[Any]) -> str:
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        text = p.get("text")
        if not isinstance(text, str):
            continue
        idx = text.find(ARTIFACT_DIR_MARKER)
        if idx < 0:
            continue
        rest = text[idx + len(ARTIFACT_DIR_MARKER):]
        for sep in ("\r", "\n"):
            nl = rest.find(sep)
            if nl >= 0:
                rest = rest[:nl]
        cleaned = _normalize_slashes(rest.strip().strip("`\"'")).rstrip("/")
        if cleaned:
            return cleaned
    return ""


@dataclass(frozen=True)
class ToolResponseContext:
    """Request-side schema & artifact-dir facts used to normalize outgoing tool calls."""

    decls: dict[str, dict[str, Any]] = field(default_factory=dict)
    artifact_dir: str = ""

    @classmethod
    def from_gemini_request(cls, gemini_req: dict[str, Any] | None) -> "ToolResponseContext":
        if not isinstance(gemini_req, dict):
            return cls()
        decls: dict[str, dict[str, Any]] = {}
        for tool_grp in gemini_req.get("tools") or []:
            if not isinstance(tool_grp, dict):
                continue
            for fn in tool_grp.get("functionDeclarations") or tool_grp.get("function_declarations") or []:
                if not isinstance(fn, dict):
                    continue
                name = str(fn.get("name") or "").strip()
                if not name:
                    continue
                params = fn.get("parametersJsonSchema") or fn.get("parameters_json_schema") or fn.get("parameters")
                if isinstance(params, dict):
                    decls[name] = params

        artifact_dir = ""
        sys_obj = gemini_req.get("systemInstruction") or gemini_req.get("system_instruction")
        if isinstance(sys_obj, dict):
            artifact_dir = _detect_artifact_dir(sys_obj.get("parts") or [])
        if not artifact_dir:
            for msg in gemini_req.get("contents") or []:
                if not isinstance(msg, dict):
                    continue
                role = str(msg.get("role") or "user").strip().lower()
                if role != "user":
                    continue
                artifact_dir = _detect_artifact_dir(msg.get("parts") or [])
                if artifact_dir:
                    break
        return cls(decls=decls, artifact_dir=artifact_dir)


def _parse_json_object_string(raw: str) -> dict[str, Any] | None:
    s = raw.strip()
    if not s.startswith("{") or not s.endswith("}"):
        return None
    try:
        parsed = json.loads(s)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _schema_allows_object_coercion(schema: dict[str, Any] | None) -> bool:
    if not isinstance(schema, dict):
        return False
    t = schema.get("type")
    if isinstance(t, str) and t.lower() == "object":
        return True
    if isinstance(t, list) and any(isinstance(x, str) and x.lower() == "object" for x in t):
        return True
    if isinstance(schema.get("properties"), dict):
        return True
    for key in ("anyOf", "oneOf"):
        variants = schema.get(key)
        if isinstance(variants, list):
            has_obj = any(_schema_allows_object_coercion(v) for v in variants if isinstance(v, dict))
            has_str = any(
                isinstance(v, dict) and str(v.get("type") or "").lower() == "string"
                for v in variants
            )
            if has_obj and not has_str:
                return True
    return False


def _coerce_value(value: Any, schema: dict[str, Any] | None) -> Any:
    if isinstance(value, str):
        if _schema_allows_object_coercion(schema):
            parsed = _parse_json_object_string(value)
            if parsed is not None:
                return _coerce_object_args(parsed, schema, mcp_bridge=False)
        return value
    if isinstance(value, dict):
        return _coerce_object_args(value, schema, mcp_bridge=False)
    if isinstance(value, list) and isinstance(schema, dict) and isinstance(schema.get("items"), dict):
        item_schema = schema["items"]
        return [_coerce_value(el, item_schema) for el in value]
    return value


def _coerce_object_args(args: dict[str, Any], schema: dict[str, Any] | None, *, mcp_bridge: bool) -> dict[str, Any]:
    props = schema.get("properties") if isinstance(schema, dict) and isinstance(schema.get("properties"), dict) else {}
    out: dict[str, Any] = {}
    for k, v in args.items():
        sub = props.get(k) if isinstance(props.get(k), dict) else None
        if mcp_bridge and k == "Arguments" and isinstance(v, str):
            parsed = _parse_json_object_string(v)
            if parsed is not None:
                out[k] = _coerce_object_args(parsed, sub, mcp_bridge=False)
                continue
        out[k] = _coerce_value(v, sub)
    return out


def _is_under_artifact_dir(target_path: str, artifact_dir: str) -> bool:
    if not target_path or not artifact_dir:
        return False
    norm_t = _normalize_slashes(target_path).strip().rstrip("/").lower()
    norm_a = _normalize_slashes(artifact_dir).strip().rstrip("/").lower()
    return norm_t == norm_a or norm_t.startswith(norm_a + "/")


def _strip_misplaced_artifact_metadata(name: str, args: dict[str, Any], artifact_dir: str) -> dict[str, Any]:
    if "ArtifactMetadata" not in args:
        return args
    if name not in _FILE_WRITE_TOOLS:
        return args
    target_path = ""
    for k in _PATH_ARG_KEYS:
        val = args.get(k)
        if isinstance(val, str) and val.strip():
            target_path = val.strip()
            break
    if not target_path:
        return args
    if artifact_dir and _is_under_artifact_dir(target_path, artifact_dir):
        return args
    cleaned = dict(args)
    cleaned.pop("ArtifactMetadata", None)
    return cleaned


def normalize_outgoing_tool_call(
    name: str,
    args: dict[str, Any] | None,
    ctx: ToolResponseContext | None,
) -> dict[str, Any]:
    """Return a repaired copy of *args* without mutating the input dict."""
    base = dict(args) if isinstance(args, dict) else {}
    if ctx is None:
        return base
    schema = ctx.decls.get(name)
    out = _coerce_object_args(base, schema, mcp_bridge=(name == "call_mcp_tool"))
    out = _strip_misplaced_artifact_metadata(name, out, ctx.artifact_dir)
    return out
