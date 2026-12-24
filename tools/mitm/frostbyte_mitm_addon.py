r"""mitmproxy addon: thin adapter over :class:`frostbyte.mitm_pipeline.MitmPipeline`.

Run:
    mitmdump -s tools/mitm/frostbyte_mitm_addon.py --set confdir=%LOCALAPPDATA%\frostbyte\mitm
Point Antigravity at the proxy via HTTPS_PROXY / HTTP_PROXY env vars.
"""

from __future__ import annotations

import json
from typing import Any

from mitmproxy import ctx, http

from frostbyte.mitm_pipeline import MitmPipeline
from frostbyte.state_store import resolve_mitm_dir as _data_dir


class FrostByteMitmAddon:
    def __init__(self) -> None:
        super().__setattr__("pipeline", MitmPipeline(mitm_dir=_data_dir()))

    def __getattr__(self, name: str) -> Any:
        return getattr(self.pipeline, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "pipeline":
            super().__setattr__(name, value)
        else:
            setattr(self.pipeline, name, value)

    def __delattr__(self, name: str) -> None:
        delattr(self.pipeline, name)

    @property
    def stats(self) -> dict[str, int]:
        return self.pipeline.stats

    def requestheaders(self, flow: http.HTTPFlow) -> None:
        self.pipeline.log_seen_path(flow.request.method, flow.request.pretty_host, flow.request.path)

    async def request(self, flow: http.HTTPFlow) -> None:
        outcome = await self.pipeline.process_request(
            host=flow.request.pretty_host,
            path=flow.request.path,
            method=flow.request.method,
            pretty_url=getattr(flow.request, "pretty_url", ""),
            headers=flow.request.headers,
            raw_text=flow.request.get_text(),
            raw_bytes_len=len(flow.request.raw_content or b""),
        )
        if outcome.metadata:
            flow.metadata.update(outcome.metadata)
        sc = getattr(outcome, "short_circuit_response", None)
        if isinstance(sc, dict):
            flow.metadata["frostbyte_short_circuited"] = True
            raw_hdrs = sc.get("headers") or {}
            norm_hdrs = {str(k): str(v) for k, v in raw_hdrs.items() if v is not None}
            flow.response = http.Response.make(
                int(sc.get("status") or 200),
                sc.get("body") or b"",
                norm_hdrs,
            )
            return
        if outcome.rewritten_text is not None:
            flow.request.set_text(outcome.rewritten_text)

    def responseheaders(self, flow: http.HTTPFlow) -> None:
        if flow.response is None or flow.metadata.get("frostbyte_short_circuited"):
            return
        collector = self.pipeline.should_stream_response(
            flow.metadata.get("frostbyte_req"),
            flow.response.headers,
        )
        if collector is not None:
            flow.metadata["frostbyte_sse"] = collector
            flow.response.stream = collector.feed

    @staticmethod
    def _conn_telemetry(flow: http.HTTPFlow) -> dict[str, Any]:
        info: dict[str, Any] = {}
        sc = getattr(flow, "server_conn", None)
        if sc is not None:
            sc_id = str(getattr(sc, "id", "") or "").strip()
            if sc_id:
                info["server_conn_id"] = sc_id[:12]
            pn = getattr(sc, "peername", None) or getattr(sc, "address", None)
            if isinstance(pn, (tuple, list)) and len(pn) >= 2:
                info["server_peer"] = f"{pn[0]}:{pn[1]}"
            alpn = getattr(sc, "alpn", None)
            if isinstance(alpn, (bytes, bytearray)) and alpn:
                info["server_alpn"] = alpn.decode("ascii", errors="replace")
            elif isinstance(alpn, str) and alpn:
                info["server_alpn"] = alpn
        cc = getattr(flow, "client_conn", None)
        if cc is not None:
            cc_id = str(getattr(cc, "id", "") or "").strip()
            if cc_id:
                info["client_conn_id"] = cc_id[:12]
        return info

    def response(self, flow: http.HTTPFlow) -> None:
        if flow.response is None or flow.metadata.get("frostbyte_short_circuited"):
            return
        conn_info = self._conn_telemetry(flow)
        if conn_info:
            flow.metadata["frostbyte_conn"] = conn_info
        get_resp_text = getattr(flow.response, "get_text", None)
        outcome = self.pipeline.process_response(
            host=flow.request.pretty_host,
            path=flow.request.path,
            method=flow.request.method,
            status_code=int(flow.response.status_code),
            headers=flow.response.headers,
            raw_text=get_resp_text() if (callable(get_resp_text) and flow.response.raw_content) else None,
            raw_content=flow.response.raw_content or b"",
            metadata=flow.metadata,
        )
        if outcome.rewritten_text is not None:
            flow.response.set_text(outcome.rewritten_text)

    def error(self, flow: http.HTTPFlow) -> None:
        if flow.metadata.get("frostbyte_short_circuited"):
            return
        conn_info = self._conn_telemetry(flow)
        if conn_info:
            flow.metadata["frostbyte_conn"] = conn_info
        err_obj = getattr(flow, "error", None)
        err_msg = str(getattr(err_obj, "msg", "") or err_obj or "upstream_error")
        resp = getattr(flow, "response", None)
        status_code = int(getattr(resp, "status_code", 0) or 0) if resp is not None else 0
        self.pipeline.process_error(
            host=flow.request.pretty_host,
            path=flow.request.path,
            method=flow.request.method,
            error_msg=err_msg,
            status_code=status_code,
            metadata=flow.metadata,
        )

    async def websocket_message(self, flow: http.HTTPFlow) -> None:
        ws = getattr(flow, "websocket", None)
        if ws is None or not getattr(ws, "messages", None):
            return
        msg = ws.messages[-1]
        if not getattr(msg, "is_text", True):
            return
        try:
            text = msg.content.decode("utf-8") if isinstance(msg.content, (bytes, bytearray)) else str(msg.content)
        except UnicodeDecodeError:
            return
        rewritten = await self.pipeline.process_websocket_message(
            host=flow.request.pretty_host,
            path=flow.request.path,
            message_text=text,
            from_client=bool(msg.from_client),
            flow_metadata=flow.metadata,
            headers=dict(flow.request.headers),
        )
        block = flow.metadata.pop("frostbyte_ws_strip_block", None)
        if block:
            msg.drop()
            error = {"type": "error", "code": block, "message": "FrostByte requires verified Codex Strip enforcement."}
            ctx.master.commands.call("inject.websocket", flow, True, json.dumps(error).encode(), True)
            return
        if rewritten is not None:
            msg.content = rewritten.encode("utf-8") if isinstance(msg.content, (bytes, bytearray)) else rewritten


addons = [FrostByteMitmAddon()]
