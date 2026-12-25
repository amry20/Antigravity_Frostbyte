"""Lossless request controls and explicit rejection of unsupported features."""
from __future__ import annotations

import base64
from copy import deepcopy
from typing import Any
from urllib.parse import urlsplit


def prepare_media(req: dict[str, Any], *, model: Any, dialect: str) -> dict[str, Any]:
    """Normalize attachments without fetching URLs or silently dropping media."""
    req = deepcopy(req)
    for turn in req.get("contents") or []:
        if not isinstance(turn, dict):
            continue
        for part in turn.get("parts") or []:
            if not isinstance(part, dict):
                continue
            media_keys = [k for k in ("inlineData", "inline_data", "fileData", "file_data") if k in part]
            if any(k in part for k in ("videoMetadata", "video_metadata", "audio", "video")):
                raise ValueError(f"{dialect} does not support this media form")
            if not media_keys:
                continue
            if len(media_keys) != 1 or "text" in part or turn.get("role") in {"model", "assistant"}:
                raise ValueError(f"{dialect} cannot translate this media placement")
            key = media_keys[0]
            blob = part[key]
            if not isinstance(blob, dict):
                raise ValueError("Attachment must be an object")
            mime = str(blob.get("mimeType") or blob.get("mime_type") or "").lower()
            if key in {"fileData", "file_data"}:
                uri = blob.get("fileUri") or blob.get("file_uri")
                parsed = urlsplit(uri) if isinstance(uri, str) else None
                if (not mime.startswith("image/") or not model.supports_images or not parsed
                        or parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password):
                    raise ValueError(f"{dialect} supports only HTTPS image fileData URLs with image-capable models")
                part["_image_url"] = uri
                del part[key]
                continue
            data = blob.get("data")
            if not isinstance(data, str) or not data:
                raise ValueError("Attachment requires nonempty base64 data")
            try:
                raw = base64.b64decode(data, validate=True)
            except (ValueError, TypeError) as exc:
                raise ValueError("Attachment is not valid base64") from exc
            if mime.startswith("image/"):
                if not model.supports_images:
                    raise ValueError("Selected model does not support images")
            elif mime.startswith("text/") or mime in {"application/json", "application/ld+json"}:
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise ValueError("Text attachment is not UTF-8") from exc
                del part[key]
                part["text"] = text
            else:
                raise ValueError(f"{dialect} does not support attachment MIME type {mime!r}")
    return req


def generation_limits(req: dict[str, Any], model: Any, effort: str = "") -> tuple[dict[str, Any], int | None, str, int | None]:
    """Resolve provider-portable limits without equating effort with token counts.

    Numeric thinking budgets are exact only on APIs supporting such a budget.
    Levels can lower but never escalate an explicit configured model effort.
    """
    cfg = req.get("generationConfig") or req.get("generation_config") or {}
    thinking = cfg.get("thinkingConfig") or cfg.get("thinking_config") or {}
    maximum = cfg.get("maxOutputTokens", cfg.get("max_output_tokens"))
    limits = [v for v in (maximum, model.max_tokens) if isinstance(v, int) and not isinstance(v, bool) and v > 0]
    maximum = min(limits) if limits else None
    eff = (effort or (model.default_thinking_level if model.reasoning else "")).strip().lower()
    level = str(thinking.get("thinkingLevel", thinking.get("thinking_level", ""))).lower()
    rank = {"none": -1, "off": -1, "minimal": 0, "low": 1, "medium": 2, "high": 3, "xhigh": 4, "max": 4, "ultra": 4}
    if level in rank and eff not in {"none", "off"} and (not eff or eff in rank and rank[level] < rank[eff]):
        eff = level
    budget = thinking.get("thinkingBudget", thinking.get("thinking_budget"))
    budget = budget if isinstance(budget, int) and not isinstance(budget, bool) and budget >= 0 else None
    return cfg, maximum, eff, budget


def tool_controls(req: dict[str, Any], tools: list[dict[str, Any]], *, dialect: str) -> tuple[list[dict[str, Any]], Any]:
    config = req.get("toolConfig", req.get("tool_config", {}))
    if not isinstance(config, dict):
        raise ValueError("toolConfig must be an object")
    config = config.get("functionCallingConfig", config.get("function_calling_config", {}))
    if not isinstance(config, dict):
        raise ValueError("functionCallingConfig must be an object")
    mode = str(config.get("mode", "AUTO")).upper()
    if mode == "MODE_UNSPECIFIED":
        mode = "AUTO"
    if mode not in {"AUTO", "NONE", "ANY"}:
        raise ValueError(f"Unsupported function calling mode: {mode}")
    allowed = config.get("allowedFunctionNames", config.get("allowed_function_names"))
    if allowed is not None:
        if not isinstance(allowed, list) or any(not isinstance(n, str) or not n for n in allowed):
            raise ValueError("allowedFunctionNames must be a list of names")
        unknown = set(allowed) - {t["name"] for t in tools}
        if unknown:
            raise ValueError("allowedFunctionNames contains undeclared functions")
        if allowed:
            tools = [t for t in tools if t["name"] in allowed]
    if mode == "ANY" and not tools:
        raise ValueError("ANY function calling requires declared tools")
    if dialect == "anthropic":
        # Omitting declarations is the portable NONE representation (including
        # Anthropic-compatible endpoints without tool_choice:none support).
        if mode == "NONE":
            return [], None
        return tools, {"type": "any" if mode == "ANY" else "auto"} if tools else None
    return tools, {"AUTO": "auto", "NONE": "none", "ANY": "required"}[mode] if tools else None


def structured_output(req: dict[str, Any], payload: dict[str, Any], *, dialect: str, codex: bool = False) -> None:
    from . import normalize_json_schema

    cfg = req.get("generationConfig") or req.get("generation_config") or {}
    mime = cfg.get("responseMimeType", cfg.get("response_mime_type"))
    schema = cfg.get("responseJsonSchema", cfg.get("response_json_schema", cfg.get("responseSchema", cfg.get("response_schema"))))
    if mime is None and schema is None or mime == "text/plain" and schema is None:
        return
    if mime not in {None, "application/json"}:
        raise ValueError(f"Unsupported response MIME type: {mime}")
    # No universal native contract exists for Anthropic-compatible endpoints or
    # the Codex backend. Reject rather than weaken the requested guarantee.
    if dialect == "anthropic" or codex:
        raise ValueError(f"{dialect} backend does not support this structured output contract")
    if schema is not None:
        if not isinstance(schema, dict):
            raise ValueError("responseSchema must be an object")
        # OpenAI strict schemas impose additional constraints we must not invent.
        # Refuse unsupported schemas rather than silently adding required fields.
        normalized = normalize_json_schema(schema)
        def check(node: Any) -> None:
            if not isinstance(node, dict):
                return
            if node.get("type") == "object":
                props = node.get("properties", {})
                if node.get("additionalProperties") is not False or set(node.get("required", [])) != set(props):
                    raise ValueError("OpenAI structured objects require additionalProperties=false and every property required")
            for key in ("properties", "$defs", "definitions"):
                for child in node.get(key, {}).values():
                    check(child)
            for key in ("items", "additionalProperties"):
                check(node.get(key))
            for key in ("anyOf", "oneOf", "allOf", "prefixItems"):
                for child in node.get(key, []):
                    check(child)
        check(normalized)
        fmt = {"type": "json_schema", "name": "response", "schema": normalized, "strict": True}
    else:
        fmt = {"type": "json_object"}
    if dialect == "responses":
        payload["text"] = {"format": fmt}
    elif fmt["type"] == "json_schema":
        payload["response_format"] = {"type": "json_schema", "json_schema": {k: v for k, v in fmt.items() if k != "type"}}
    else:
        payload["response_format"] = fmt
