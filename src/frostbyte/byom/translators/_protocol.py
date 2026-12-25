"""Strict, bounded SSE framing shared by upstream protocol adapters."""
from __future__ import annotations

import json
from typing import Any, Iterable, Iterator


class UpstreamProtocolError(RuntimeError):
    """The upstream returned an error, malformed payload, or truncated response."""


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
                raise UpstreamProtocolError("Upstream returned an error event")
            if event and obj.get("type") and event != obj["type"]:
                raise UpstreamProtocolError("Conflicting SSE event type")
            yield event, obj
            event, pending, size = "", [], 0
        elif not line.startswith(("id:", "retry:")):
            raise UpstreamProtocolError("Expected SSE framing")
    if pending:
        raise UpstreamProtocolError("Truncated or malformed SSE JSON event")
