"""Strict, bounded SSE framing shared by upstream protocol adapters."""
from __future__ import annotations

import json
from typing import Any, Iterable, Iterator


class UpstreamProtocolError(RuntimeError):
    """The upstream returned an error, malformed payload, or truncated response."""


class UpstreamStreamError(UpstreamProtocolError):
    """Structured upstream error returned inside an HTTP 200 SSE stream or JSON payload."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 502,
        error_code: str = "",
        error_type: str = "",
        upstream_message: str = "",
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.error_code = str(error_code or "").strip()
        self.error_type = str(error_type or "").strip()
        self.upstream_message = str(upstream_message or "").strip()
        self.retry_after_s = retry_after_s


def _parse_retry_after_headers(headers: Any) -> float | None:
    if not isinstance(headers, dict):
        return None
    lowered = {str(k).strip().lower(): v for k, v in headers.items()}
    raw_ms = lowered.get("retry-after-ms")
    if raw_ms is not None:
        try:
            ms = float(str(raw_ms).strip())
            if ms >= 0:
                return min(3600.0, ms / 1000.0)
        except (TypeError, ValueError):
            pass
    raw_s = lowered.get("retry-after")
    if raw_s is not None:
        try:
            sec = float(str(raw_s).strip())
            if sec >= 0:
                return min(3600.0, sec)
        except (TypeError, ValueError):
            pass
    return None


def _infer_stream_error_status(
    err_obj: dict[str, Any],
    *,
    error_code: str,
    error_type: str,
    upstream_message: str,
) -> int:
    for key in ("status", "status_code", "http_status"):
        val = err_obj.get(key)
        if isinstance(val, int) and 400 <= val <= 599:
            return val
    hay = f"{error_code} {error_type} {upstream_message}".lower()
    if any(
        tok in hay
        for tok in (
            "rate_limit",
            "insufficient_quota",
            "usage_limit",
            "too_many_requests",
            "too many requests",
            "quota",
            "resource_exhausted",
        )
    ):
        return 429
    if any(
        tok in hay
        for tok in (
            "server_is_overloaded",
            "overloaded",
            "service_unavailable",
            "temporarily unavailable",
            "capacity",
            "server busy",
        )
    ):
        return 503
    if any(tok in hay for tok in ("timeout", "timed_out", "timed out")):
        return 504
    if any(tok in hay for tok in ("authentication_error", "invalid_api_key", "unauthorized", "token_expired")):
        return 401
    if any(tok in hay for tok in ("permission_error", "forbidden", "access_denied")):
        return 403
    if any(
        tok in hay
        for tok in (
            "invalid_request_error",
            "context_length_exceeded",
            "bad_request",
            "invalid_prompt",
            "invalid_argument",
        )
    ):
        return 400
    if any(tok in hay for tok in ("server_error", "internal_error", "api_error")):
        return 500
    return 502


def build_upstream_stream_error(
    obj: dict[str, Any],
    *,
    event: str = "",
    default_message: str = "Upstream returned an error event",
) -> UpstreamStreamError:
    """Extract structured code, status, message, and retry-after from an SSE/JSON error payload."""
    err_obj: dict[str, Any]
    raw_err = obj.get("error")
    if isinstance(raw_err, dict):
        err_obj = raw_err
    elif isinstance(obj.get("response"), dict) and isinstance(obj["response"].get("error"), dict):
        err_obj = obj["response"]["error"]
    elif isinstance(raw_err, str) and raw_err.strip():
        err_obj = {"message": raw_err.strip()}
    else:
        err_obj = obj

    error_code = str(err_obj.get("code") or obj.get("code") or "").strip()
    error_type = str(err_obj.get("type") or "").strip()
    if not error_type:
        top_type = str(obj.get("type") or event or "").strip()
        if top_type and top_type not in {"error", "response.failed"}:
            error_type = top_type
    upstream_msg = str(err_obj.get("message") or obj.get("message") or "").strip()
    retry_after_s = _parse_retry_after_headers(err_obj.get("headers"))
    if retry_after_s is None:
        retry_after_s = _parse_retry_after_headers(obj.get("headers"))
    status_code = _infer_stream_error_status(
        err_obj,
        error_code=error_code,
        error_type=error_type,
        upstream_message=upstream_msg,
    )
    tag = error_code or error_type
    if tag and upstream_msg:
        msg = f"{tag}: {upstream_msg}"
    elif upstream_msg:
        msg = upstream_msg
    elif tag:
        msg = f"{default_message} ({tag})"
    else:
        msg = default_message
    return UpstreamStreamError(
        msg[:400],
        status_code=status_code,
        error_code=error_code,
        error_type=error_type,
        upstream_message=upstream_msg[:400],
        retry_after_s=retry_after_s,
    )


def iter_sse_events(lines: Iterable[bytes | str]) -> Iterator[tuple[str, dict[str, Any] | str]]:
    """Decode SSE, accepting line iterators with or without blank separators.

    JSON may span multiple data lines. EOF never implies protocol success; each
    dialect must validate its own terminal event. Comments/heartbeats are ignored.
    """
    event = ""
    pending: list[str] = []
    size = 0
    for raw in lines:
        try:
            line = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        except UnicodeDecodeError as exc:
            raise UpstreamProtocolError("SSE is not valid UTF-8") from exc
        line = line.rstrip("\r\n")
        if not line:
            if pending:
                raise UpstreamProtocolError("Malformed SSE JSON event")
            event = ""
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            if pending:
                raise UpstreamProtocolError("Malformed SSE JSON event")
            event = line[6:].strip()
        elif line.startswith("data:"):
            value = line[5:].lstrip(" ")
            if value == "[DONE]" and not pending:
                yield event, value
                event = ""
                continue
            pending.append(value)
            size += len(value)
            if size > 16 * 1024 * 1024:
                raise UpstreamProtocolError("SSE event exceeds 16 MiB")
            try:
                obj = json.loads("\n".join(pending), parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)))
            except ValueError:
                continue
            if not isinstance(obj, dict):
                raise UpstreamProtocolError("SSE event must be a JSON object")
            if obj.get("error") is not None or obj.get("type") == "error" or event == "error":
                raise build_upstream_stream_error(obj, event=event)
            if event and obj.get("type") and event != obj["type"]:
                raise UpstreamProtocolError("Conflicting SSE event type")
            yield event, obj
            event, pending, size = "", [], 0
        elif not line.startswith(("id:", "retry:")):
            raise UpstreamProtocolError("Expected SSE framing")
    if pending:
        raise UpstreamProtocolError("Truncated or malformed SSE JSON event")
