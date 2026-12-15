"""UsageCollector: extract token usage and context-hash attribution from SSE/JSON responses."""

from __future__ import annotations

import hashlib
import json
import zlib
from typing import Any

_CONTEXT_CONFIG_KEYS = ("systemInstruction", "tools", "toolConfig")

def is_ide_helper_turn(messages: int, model: str, thinking_level: str | None) -> bool:
    """Detect IDE helper and lightweight subagent calls (flash-lite, sonar, or single-turn MINIMAL)."""
    m = (model or "").lower()
    if "flash-lite" in m or "sonar" in m:
        return True
    if messages > 6:
        return False
    tl = (thinking_level or "").upper()
    return messages <= 1 and tl == "MINIMAL"


def _int_or_zero(val: Any) -> int:
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return 0


def _hash_keys(wrapper: dict[str, Any], keys: tuple[str, ...]) -> str:
    config = {key: wrapper[key] for key in keys if isinstance(wrapper, dict) and key in wrapper}
    encoded = json.dumps(config, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def hash_context_config(wrapper: dict[str, Any]) -> str:
    """Fingerprint prompt-shaping request settings (system/tools) without recording contents.

    ``generationConfig`` is deliberately excluded: thinking/output caps vary per turn and
    must not invalidate compact-epoch keys (which would re-compact and bust the cache).
    """
    return _hash_keys(wrapper, _CONTEXT_CONFIG_KEYS)


def hash_context_parts(wrapper: dict[str, Any]) -> dict[str, str]:
    """Per-component fingerprints for cache-miss attribution (tools/system/generation)."""
    return {
        "sys_hash": _hash_keys(wrapper, ("systemInstruction",))[:8],
        "tools_hash": _hash_keys(wrapper, ("tools", "toolConfig"))[:8],
        "gen_hash": _hash_keys(wrapper, ("generationConfig",))[:8],
    }


def _unwrap_response(payload: dict[str, Any]) -> dict[str, Any]:
    inner = payload.get("response")
    return inner if isinstance(inner, dict) else payload


def extract_usage_from_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Extract normalized token usage & part signals from a Gemini/CloudCode response chunk."""
    if not isinstance(payload, dict):
        return None
    resp = _unwrap_response(payload)
    usage = resp.get("usageMetadata")
    candidates = resp.get("candidates")

    has_fc = False
    has_thought = False
    finish_reason = ""
    if isinstance(candidates, list) and candidates:
        cand0 = candidates[0] if isinstance(candidates[0], dict) else {}
        fr = cand0.get("finishReason")
        if isinstance(fr, str) and fr:
            finish_reason = fr
        content = cand0.get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        if isinstance(parts, list):
            for p in parts:
                if not isinstance(p, dict):
                    continue
                if "functionCall" in p:
                    has_fc = True
                if p.get("thought") is True:
                    has_thought = True

    if not isinstance(usage, dict) and not finish_reason and not has_fc and not has_thought:
        from .codex_adapter import extract_openai_usage

        return extract_openai_usage(payload)

    u = usage if isinstance(usage, dict) else {}
    prompt_tokens = _int_or_zero(u.get("promptTokenCount"))
    cached_tokens = _int_or_zero(u.get("cachedContentTokenCount"))
    candidates_tokens = _int_or_zero(u.get("candidatesTokenCount"))
    thoughts_tokens = _int_or_zero(u.get("thoughtsTokenCount"))
    total_tokens = _int_or_zero(u.get("totalTokenCount"))
    output_tokens = candidates_tokens + thoughts_tokens
    model_version = resp.get("modelVersion") if isinstance(resp.get("modelVersion"), str) else ""
    usage_metadata_keys = [str(k) for k in u.keys()] if u else []
    _std_usage_keys = {
        "promptTokenCount",
        "cachedContentTokenCount",
        "candidatesTokenCount",
        "thoughtsTokenCount",
        "totalTokenCount",
    }
    usage_extra = {str(k): v for k, v in u.items() if k not in _std_usage_keys} if u else {}

    out_usage: dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "candidates_tokens": candidates_tokens,
        "thoughts_tokens": thoughts_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "model_version": model_version,
        "finish_reason": finish_reason,
        "has_function_call": has_fc,
        "has_thought_parts": has_thought,
    }
    if usage_metadata_keys:
        out_usage["usage_metadata_keys"] = usage_metadata_keys
    if usage_extra:
        out_usage["usage_extra"] = usage_extra
    return out_usage


class SSEUsageCollector:
    """Pass-through incremental SSE/JSON usage collector for mitmproxy ``response.stream``.

    ``feed(chunk)`` inspects a decompressed copy when needed and always returns
    the exact original ``chunk`` unmodified so live streaming has zero buffering delay.
    """

    def __init__(self, *, content_encoding: str = "") -> None:
        self.encoding = (content_encoding or "").split(",")[0].strip().lower()
        self._decomp: Any = None
        if self.encoding == "gzip":
            self._decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif self.encoding == "deflate":
            self._decomp = zlib.decompressobj()
        self._unsupported_encoding = self.encoding not in {"", "identity", "gzip", "deflate"}
        self._buf = ""
        self.response_bytes = 0
        self.chunks = 0
        self.response_id = ""
        self.output_items: list[dict[str, Any]] = []
        self._streamed_output_items: list[dict[str, Any]] = []
        self.usage: dict[str, Any] = {
            "prompt_tokens": 0,
            "cached_tokens": 0,
            "candidates_tokens": 0,
            "thoughts_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "model_version": "",
            "finish_reason": "",
            "has_function_call": False,
            "has_thought_parts": False,
            "usage_metadata_keys": [],
            "usage_extra": {},
        }

    def _merge(self, item: dict[str, Any] | None) -> None:
        if not item:
            return
        for k in ("prompt_tokens", "cached_tokens", "candidates_tokens", "thoughts_tokens", "total_tokens"):
            if item[k] > self.usage[k]:
                self.usage[k] = item[k]
        self.usage["output_tokens"] = self.usage["candidates_tokens"] + self.usage["thoughts_tokens"]
        if item["model_version"]:
            self.usage["model_version"] = item["model_version"]
        if item["finish_reason"]:
            self.usage["finish_reason"] = item["finish_reason"]
        self.usage["has_function_call"] = self.usage["has_function_call"] or bool(item["has_function_call"])
        self.usage["has_thought_parts"] = self.usage["has_thought_parts"] or bool(item["has_thought_parts"])
        for uk in item.get("usage_metadata_keys") or []:
            if uk not in self.usage["usage_metadata_keys"]:
                self.usage["usage_metadata_keys"].append(uk)
        if isinstance(item.get("usage_extra"), dict) and item["usage_extra"]:
            self.usage["usage_extra"].update(item["usage_extra"])

    def _consume_text(self, text: str, *, flush: bool = False) -> None:
        self._buf += text
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._process_sse_line(line)
        if flush and self._buf.strip():
            self._process_sse_line(self._buf)
            self._buf = ""

    def _process_sse_line(self, line: str) -> None:
        s = line.strip()
        if not s:
            return
        if s.startswith("data:"):
            s = s[5:].strip()
        if not s or s == "[DONE]" or not s.startswith("{"):
            return
        try:
            obj = json.loads(s)
        except ValueError:
            return
        if isinstance(obj, dict):
            ev_type = str(obj.get("type") or "").strip().lower()
            if ev_type == "response.output_item.done" and isinstance(obj.get("item"), dict):
                self._streamed_output_items.append(obj["item"])
            resp_obj = obj.get("response") if isinstance(obj.get("response"), dict) else obj
            rid = resp_obj.get("id")
            if isinstance(rid, str) and rid.strip():
                self.response_id = rid.strip()
            out_list = resp_obj.get("output")
            if isinstance(out_list, list) and out_list:
                self.output_items = [it for it in out_list if isinstance(it, dict)]
            elif not self.output_items and self._streamed_output_items and ev_type in {
                "response.completed",
                "response.done",
                "response.incomplete",
            }:
                self.output_items = list(self._streamed_output_items)
            self._merge(extract_usage_from_payload(obj))

    def feed(self, chunk: bytes) -> bytes:
        """Observe ``chunk`` (or EOF ``b''``) and return ``chunk`` verbatim."""
        if not chunk:
            if self._decomp is not None:
                try:
                    tail = self._decomp.flush()
                    if tail:
                        self._consume_text(tail.decode("utf-8", errors="replace"), flush=True)
                except zlib.error:
                    pass
            else:
                self._consume_text("", flush=True)
            return chunk

        self.chunks += 1
        self.response_bytes += len(chunk)
        if self._unsupported_encoding:
            return chunk

        data = chunk
        if self._decomp is not None:
            try:
                data = self._decomp.decompress(chunk)
            except zlib.error:
                self._unsupported_encoding = True
                return chunk

        if data:
            self._consume_text(data.decode("utf-8", errors="replace"), flush=False)
        return chunk

    def feed_json_bytes(self, raw: bytes) -> dict[str, Any]:
        """Parse a complete non-streaming JSON (or SSE fallback) response body."""
        if not raw:
            return self.summary()
        self.chunks = 1
        self.response_bytes = len(raw)
        data = raw
        if self._decomp is not None:
            try:
                data = self._decomp.decompress(raw) + self._decomp.flush()
            except zlib.error:
                return self.summary()
        elif self._unsupported_encoding:
            return self.summary()

        text = data.decode("utf-8", errors="replace").strip()
        if text.startswith("{"):
            try:
                obj = json.loads(text)
            except ValueError:
                obj = None
            if isinstance(obj, dict):
                resp_obj = obj.get("response") if isinstance(obj.get("response"), dict) else obj
                rid = resp_obj.get("id")
                if isinstance(rid, str) and rid.strip():
                    self.response_id = rid.strip()
                out_list = resp_obj.get("output")
                if isinstance(out_list, list) and out_list:
                    self.output_items = [it for it in out_list if isinstance(it, dict)]
                self._merge(extract_usage_from_payload(obj))
                return self.summary()

        self._consume_text(text, flush=True)
        return self.summary()

    def summary(self) -> dict[str, Any]:
        return {
            **self.usage,
            "response_bytes": self.response_bytes,
            "chunks": self.chunks,
        }


