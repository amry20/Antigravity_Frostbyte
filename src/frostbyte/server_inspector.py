"""Passive read-only server intelligence inspector for MITM telemetry.

Observes server control endpoints (``fetchConfig``, ``listExperiments``,
``loadCodeAssist``, ``fetchAvailableModels``), extended ``usageMetadata`` fields,
non-secret response headers, unexpected ``cached=0`` drops, and ``SYS-PIN``
refreshes without modifying any request or response payload.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Mapping

_SECRET_KEY_SUBSTRINGS = (
    "auth",
    "cookie",
    "token",
    "secret",
    "password",
    "passwd",
    "credential",
    "session",
    "email",
    "bearer",
    "apikey",
    "api_key",
)

_SAFE_HEADER_EXACT = frozenset(
    {
        "server",
        "via",
        "alt-svc",
        "content-encoding",
        "content-type",
        "cache-control",
        "x-cache",
        "x-cache-status",
        "cf-cache-status",
        "x-request-id",
    }
)
_SAFE_HEADER_PREFIXES = ("x-goog-", "x-cloud-", "x-ratelimit-", "x-envoy-", "x-guploader-")

_MAX_FLAGS_PER_ENDPOINT = 250
_MAX_ZERO_CACHE_EVENTS = 30
_MAX_SYS_PIN_EVENTS = 30
_MAX_USAGE_EXTRA_SAMPLES = 16


def _is_sensitive_key(key: str) -> bool:
    lk = key.lower()
    if (
        "tokencount" in lk
        or "tokensdetails" in lk
        or lk in {"max_token_limit", "token_threshold", "max_output_tokens", "maxtokens", "maxoutputtokens"}
    ):
        return False
    return any(sub in lk for sub in _SECRET_KEY_SUBSTRINGS)


def _sanitize_value(val: Any, *, depth: int = 0) -> Any:
    if val is None or isinstance(val, (bool, int, float)):
        return val
    if isinstance(val, str):
        s = val.strip()
        if s.lower().startswith("bearer ") or (len(s) > 120 and "eyj" in s.lower()[:12]):
            return "<redacted>"
        return s[:220] if len(s) > 220 else s
    if depth >= 3:
        return f"<{type(val).__name__}>"
    if isinstance(val, list):
        return [_sanitize_value(x, depth=depth + 1) for x in val[:12]]
    if isinstance(val, dict):
        out: dict[str, Any] = {}
        for k, v in list(val.items())[:24]:
            ks = str(k)
            out[ks] = "<redacted>" if _is_sensitive_key(ks) else _sanitize_value(v, depth=depth + 1)
        return out
    return str(val)[:160]


def _extract_safe_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    if not headers:
        return {}
    out: dict[str, str] = {}
    for k, v in headers.items():
        lk = str(k).strip().lower()
        if not lk or _is_sensitive_key(lk):
            continue
        if lk in _SAFE_HEADER_EXACT or lk.startswith(_SAFE_HEADER_PREFIXES):
            out[lk] = str(v).strip()[:160]
    return out


def _flatten_flags(obj: Any, *, prefix: str = "", out: dict[str, Any] | None = None, depth: int = 0) -> dict[str, Any]:
    if out is None:
        out = {}
    if len(out) >= _MAX_FLAGS_PER_ENDPOINT or depth > 6:
        return out
    if isinstance(obj, dict):
        # Special case: proto typed value dict {"boolValue": ...} / {"stringValue": ...}
        if obj and set(obj.keys()).issubset({"boolValue", "intValue", "stringValue", "floatValue", "value"}):
            for vk in ("boolValue", "intValue", "stringValue", "floatValue", "value"):
                if vk in obj and obj[vk] is not None:
                    out[prefix or vk] = "<redacted>" if _is_sensitive_key(prefix) else _sanitize_value(obj[vk])
                    return out
        # Special case: experiment entry {"name": "...", "value" / "stringValue" / "boolValue" / ...}
        if "name" in obj and isinstance(obj["name"], str):
            flag_name = obj["name"].strip()
            for vk in ("boolValue", "intValue", "stringValue", "floatValue", "value"):
                if vk in obj and obj[vk] is not None:
                    key = f"{prefix}.{flag_name}" if prefix else flag_name
                    out[key] = "<redacted>" if _is_sensitive_key(flag_name) else _sanitize_value(obj[vk])
                    return out
        for k, v in obj.items():
            if len(out) >= _MAX_FLAGS_PER_ENDPOINT:
                break
            ks = str(k)
            if _is_sensitive_key(ks):
                continue
            nxt = f"{prefix}.{ks}" if prefix else ks
            if isinstance(v, (dict, list)) and depth < 5:
                _flatten_flags(v, prefix=nxt, out=out, depth=depth + 1)
            else:
                out[nxt] = _sanitize_value(v)
    elif isinstance(obj, list):
        if len(obj) <= 30 and all(isinstance(x, (str, int, float, bool)) for x in obj):
            out[prefix or "items"] = [_sanitize_value(x) for x in obj]
        else:
            for idx, item in enumerate(obj[:20]):
                if len(out) >= _MAX_FLAGS_PER_ENDPOINT:
                    break
                nxt = f"{prefix}[{idx}]" if prefix else f"[{idx}]"
                _flatten_flags(item, prefix=nxt, out=out, depth=depth + 1)
    return out


def _summarize_fetch_config(data: dict[str, Any]) -> dict[str, Any]:
    exp_flags: dict[str, Any] = {}
    exp_cfg = data.get("experimentConfig")
    if isinstance(exp_cfg, dict) and isinstance(exp_cfg.get("experimentFlags"), list):
        for item in exp_cfg["experimentFlags"]:
            if not isinstance(item, dict):
                continue
            fname = str(item.get("name") or "").strip()
            if not fname or _is_sensitive_key(fname):
                continue
            val: Any = None
            for vk in ("boolValue", "intValue", "stringValue", "floatValue", "value"):
                if vk in item and item[vk] is not None:
                    val = item[vk]
                    break
            if isinstance(val, str) and val.lstrip().startswith(("{", "[")):
                try:
                    val = json.loads(val)
                except ValueError:
                    pass
            exp_flags[fname] = val if isinstance(val, (dict, list)) else _sanitize_value(val)

    experiences: dict[str, Any] = {}
    for item in data.get("availableExperiences") or []:
        if not isinstance(item, dict):
            continue
        ename = str(item.get("name") or "").strip()
        if not ename:
            continue
        sc = item.get("surfaceConfig") if isinstance(item.get("surfaceConfig"), dict) else {}
        me = sc.get("modelExperiments") if isinstance(sc.get("modelExperiments"), dict) else {}
        parsed_me: dict[str, Any] = {}
        for mk, mv in me.items():
            if _is_sensitive_key(str(mk)):
                continue
            val = mv
            if isinstance(val, dict) and set(val.keys()).issubset(
                {"boolValue", "intValue", "stringValue", "floatValue", "value"}
            ):
                for vk in ("boolValue", "intValue", "stringValue", "floatValue", "value"):
                    if vk in val and val[vk] is not None:
                        val = val[vk]
                        break
            if isinstance(val, str) and val.lstrip().startswith(("{", "[")):
                try:
                    val = json.loads(val)
                except ValueError:
                    pass
            parsed_me[str(mk)] = val if isinstance(val, (dict, list)) else _sanitize_value(val)
        mdl = item.get("model") if isinstance(item.get("model"), dict) else {}
        gen_cfg = mdl.get("generationConfig") if isinstance(mdl.get("generationConfig"), dict) else {}
        experiences[ename] = {
            "clientModelEnumName": sc.get("clientModelEnumName"),
            "maxTokens": mdl.get("maxTokens"),
            "maxOutputTokens": mdl.get("maxOutputTokens"),
            "supportedThinkingLevels": mdl.get("supportedThinkingLevels"),
            "thinkingConfig": gen_cfg.get("thinkingConfig"),
            "modelExperiments": parsed_me,
        }

    return {
        "top_keys": list(data.keys())[:24],
        "experiment_flags_count": len(exp_flags),
        "experiment_flags": exp_flags,
        "experiences_count": len(experiences),
        "experiences": experiences,
    }


def _summarize_control_payload(endpoint_name: str, data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {}
    ep_low = endpoint_name.lower()
    if "fetchconfig" in ep_low:
        return _summarize_fetch_config(data)
    if "fetchavailablemodels" in ep_low:
        models_raw = data.get("models")
        models_summary: dict[str, Any] = {}
        if isinstance(models_raw, dict):
            for mid, minfo in list(models_raw.items())[:40]:
                if not isinstance(minfo, dict):
                    continue
                keep = {
                    k: _sanitize_value(minfo[k])
                    for k in (
                        "displayName",
                        "maxTokens",
                        "maxOutputTokens",
                        "recommended",
                        "supportsThinking",
                        "supportsImages",
                        "isInternal",
                        "modelProvider",
                        "quotaInfo",
                    )
                    if k in minfo
                }
                if keep:
                    models_summary[str(mid)] = keep
        return {"top_keys": list(data.keys())[:20], "models": models_summary}

    flags = _flatten_flags(data)
    return {
        "top_keys": list(data.keys())[:24],
        "flag_count": len(flags),
        "flags": flags,
    }


class ServerIntelStore:
    """Thread-safe passive observer persisting redacted server intel to ``server_intel.json``."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {
            "endpoints": {},
            "usage_metadata_keys": [],
            "usage_extra_samples": [],
            "response_headers": {},
            "zero_cache_events": [],
            "sys_pin_events": [],
        }
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for k in (
            "endpoints",
            "usage_metadata_keys",
            "usage_extra_samples",
            "response_headers",
            "zero_cache_events",
            "sys_pin_events",
        ):
            if k in raw and type(raw[k]) is type(self._state[k]):
                self._state[k] = raw[k]

    def _save_locked(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.parent / f".{self.path.name}.tmp.{os.getpid()}"
            tmp.write_text(json.dumps(self._state, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass

    def observe_control_endpoint(
        self,
        *,
        endpoint: str,
        data: Any,
        headers: Mapping[str, str] | None = None,
    ) -> bool:
        ep_name = endpoint.split(":")[-1].split("/")[-1] or endpoint
        summary = _summarize_control_payload(ep_name, data)
        if not summary:
            return False
        safe_hdrs = _extract_safe_headers(headers)
        with self._lock:
            endpoints = self._state["endpoints"]
            prev = endpoints.get(ep_name)
            comparable = {"summary": summary, "headers": safe_hdrs}
            if isinstance(prev, dict) and prev.get("summary") == summary and prev.get("headers") == safe_hdrs:
                return False
            endpoints[ep_name] = {
                "endpoint": endpoint,
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                **comparable,
            }
            self._save_locked()
            return True

    def observe_content_response(
        self,
        *,
        host: str,
        path: str,
        status_code: int,
        headers: Mapping[str, str] | None,
        usage: Mapping[str, Any],
        req_meta: Mapping[str, Any],
        cache_drop_reason: str | None,
    ) -> None:
        safe_hdrs = _extract_safe_headers(headers)
        usage_extra = usage.get("usage_extra") if isinstance(usage.get("usage_extra"), dict) else {}
        usage_keys = list(usage.get("usage_metadata_keys") or [])
        prompt_tok = int(usage.get("prompt_tokens") or 0)
        cached_tok = int(usage.get("cached_tokens") or 0)
        is_zero_cache_anomaly = (
            status_code == 200
            and not req_meta.get("is_helper")
            and not req_meta.get("is_checkpoint")
            and not req_meta.get("compacted")
            and prompt_tok >= 5000
            and cached_tok == 0
        )

        with self._lock:
            dirty = False
            known_keys = set(self._state["usage_metadata_keys"])
            for uk in usage_keys:
                if isinstance(uk, str) and uk not in known_keys:
                    known_keys.add(uk)
                    self._state["usage_metadata_keys"].append(uk)
                    dirty = True

            if safe_hdrs:
                hdr_store = self._state["response_headers"]
                for hk, hv in safe_hdrs.items():
                    if hdr_store.get(hk) != hv:
                        hdr_store[hk] = hv
                        dirty = True

            if usage_extra:
                sanitized_extra = _sanitize_value(usage_extra)
                samples = self._state["usage_extra_samples"]
                sample_entry = {
                    "ts": req_meta.get("ts") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "model": usage.get("model_version") or req_meta.get("model") or "",
                    "extra": sanitized_extra,
                }
                if not samples or samples[-1].get("extra") != sanitized_extra:
                    samples.append(sample_entry)
                    if len(samples) > _MAX_USAGE_EXTRA_SAMPLES:
                        del samples[: len(samples) - _MAX_USAGE_EXTRA_SAMPLES]
                    dirty = True

            if is_zero_cache_anomaly:
                ev = {
                    "ts": req_meta.get("ts") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "host": host,
                    "model": usage.get("model_version") or req_meta.get("model") or "",
                    "turn_kind": req_meta.get("turn_kind") or "",
                    "messages": int(req_meta.get("messages") or 0),
                    "prompt_tokens": prompt_tok,
                    "idle_sec": req_meta.get("idle_seconds"),
                    "cache_drop_reason": cache_drop_reason or "",
                    "sys_hash": req_meta.get("sys_hash") or "",
                    "tools_hash": req_meta.get("tools_hash") or "",
                    "gen_hash": req_meta.get("gen_hash") or "",
                    "headers": safe_hdrs,
                }
                if usage_extra:
                    ev["usage_extra"] = _sanitize_value(usage_extra)
                events = self._state["zero_cache_events"]
                events.append(ev)
                if len(events) > _MAX_ZERO_CACHE_EVENTS:
                    del events[: len(events) - _MAX_ZERO_CACHE_EVENTS]
                dirty = True

            if dirty:
                self._save_locked()

    def observe_sys_pin_event(
        self,
        *,
        action: str,
        session_key: str,
        prev_sys_hash: str,
        sys_hash: str,
        changed_groups: list[str],
    ) -> None:
        if action != "refreshed":
            return
        with self._lock:
            events = self._state["sys_pin_events"]
            events.append(
                {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "session_key": str(session_key)[:36],
                    "prev_sys_hash": prev_sys_hash,
                    "sys_hash": sys_hash,
                    "changed_groups": list(changed_groups or []),
                }
            )
            if len(events) > _MAX_SYS_PIN_EVENTS:
                del events[: len(events) - _MAX_SYS_PIN_EVENTS]
            self._save_locked()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._state))
