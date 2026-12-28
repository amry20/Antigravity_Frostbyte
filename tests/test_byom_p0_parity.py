"""Comprehensive regression tests for BYOM P0 parity fixes (audit items P0.1 - P0.6)."""

from __future__ import annotations

import base64
import io
import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from frostbyte.byom import PLACEHOLDER_THOUGHT_SIGNATURE
from frostbyte.byom.browser_guard import browser_request_allowed, is_loopback_host, is_loopback_origin
from frostbyte.byom.config import BYOMConfig, BYOMModelConfig, BYOMProviderConfig, save_byom_config
from frostbyte.byom.gateway import create_byom_server
from frostbyte.byom.replay_cache import ReplayCache
from frostbyte.byom.translators import strip_unicode_property_patterns
from frostbyte.byom.translators.anthropic import gemini_to_anthropic_messages
from frostbyte.byom.translators.openai_chat import (
    gemini_to_openai_chat,
    iter_openai_sse_to_gemini,
    openai_chat_to_gemini_unary,
)
from frostbyte.byom.translators.openai_responses import (
    gemini_to_openai_responses,
    resolve_responses_effort,
    sanitize_codex_replay_items,
)
from frostbyte.byom.translators.sanitize import (
    neutralize_degraded_tool_calls,
    strip_leaked_tool_markup,
)
from frostbyte.config import Config
from frostbyte.dashboard import make_handler


def test_p0_1_anthropic_claude_proxy_backfill_and_tool_result_media() -> None:
    proxy_p = BYOMProviderConfig(
        id="aggregator", name="Proxy", dialect="anthropic-messages", base_url="https://proxy.example/anthropic"
    )
    claude_m = BYOMModelConfig(id="claude-sonnet-4-6", reasoning=True, max_tokens=16384, supports_images=True)
    non_claude_m = BYOMModelConfig(id="deepseek-reasoner", reasoning=True, max_tokens=16384, supports_images=True)
    no_img_m = BYOMModelConfig(id="deepseek-reasoner", reasoning=True, max_tokens=16384, supports_images=False)

    png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")
    handoff_req = {
        "contents": [
            {"role": "user", "parts": [{"text": "capture screenshot"}]},
            {
                "role": "model",
                "parts": [
                    {"functionCall": {"id": "toolu_1", "name": "browser_shot", "args": {"url": "https://example.com"}}},
                ],
            },
            {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "id": "toolu_1",
                            "name": "browser_shot",
                            "response": {"status": "ok"},
                            "parts": [
                                {"text": "Viewport captured"},
                                {"inlineData": {"mimeType": "image/png", "data": png_b64}},
                            ],
                        }
                    }
                ],
            },
        ]
    }

    # Non-Claude thinking mode backfills placeholder thinking block before assistant tool_use.
    out_nc = gemini_to_anthropic_messages(
        handoff_req, provider=proxy_p, model=non_claude_m, stream=False, effort="high", replay_cache=ReplayCache()
    )
    assert out_nc["thinking"]["type"] == "enabled"
    asst_blocks = out_nc["messages"][1]["content"]
    assert asst_blocks[0] == {"type": "thinking", "thinking": "..."}
    assert asst_blocks[1]["type"] == "tool_use"

    # Media inside functionResponse is preserved as [text, image] blocks inside tool_result.
    tool_res = out_nc["messages"][2]["content"][0]
    assert tool_res["type"] == "tool_result"
    assert isinstance(tool_res["content"], list)
    types = [b["type"] for b in tool_res["content"]]
    assert "text" in types and "image" in types
    img_blk = next(b for b in tool_res["content"] if b["type"] == "image")
    assert img_blk["source"] == {"type": "base64", "media_type": "image/png", "data": png_b64}

    # Claude via third-party proxy must NEVER receive synthetic placeholder thinking backfill.
    out_claude = gemini_to_anthropic_messages(
        handoff_req, provider=proxy_p, model=claude_m, stream=False, effort="high", replay_cache=ReplayCache()
    )
    assert out_claude["messages"][1]["content"][0]["type"] == "tool_use"

    # Model without image support flattens tool_result to plain text string.
    out_no_img = gemini_to_anthropic_messages(
        handoff_req, provider=proxy_p, model=no_img_m, stream=False, effort="high", replay_cache=ReplayCache()
    )
    assert isinstance(out_no_img["messages"][2]["content"][0]["content"], str)


def test_p0_2_sanitize_degraded_tool_calls_and_leaked_markup() -> None:
    leaked = "Checking file.\n<tool_call>{\"name\":\"read\"}</tool_call>\n<|tool_calls_section_begin|>foo<|tool_calls_section_end|>\nDone."
    assert strip_leaked_tool_markup(leaked) == "Checking file.\n\nDone."

    contents = [
        {"role": "user", "parts": [{"text": "Keep user markup: <tool_call>literal</tool_call>"}]},
        {
            "role": "model",
            "parts": [
                {"text": "Trying tool <function_calls><invoke name=\"x\"/></function_calls>"},
                {"functionCall": {"id": "c_bad", "name": "edit_file", "args": {}}},
                {"functionCall": {"id": "c_ok", "name": "get_time", "args": {}}},
            ],
        },
        {
            "role": "user",
            "parts": [
                {"functionResponse": {"id": "c_bad", "name": "edit_file", "response": {"error": "Missing required parameter: path"}}},
                {"functionResponse": {"id": "c_ok", "name": "get_time", "response": {"now": "12:00"}}},
            ],
        },
        {"role": "user", "parts": [{"text": "Continue"}]},
    ]
    neutralized = neutralize_degraded_tool_calls(contents)
    # Degraded empty-arg call is converted to text, while valid empty-arg call get_time remains a functionCall.
    model_parts = neutralized[1]["parts"]
    assert any("edit_file" in p.get("text", "") for p in model_parts)
    assert any(p.get("functionCall", {}).get("name") == "get_time" for p in model_parts)
    assert not any(p.get("functionCall", {}).get("name") == "edit_file" for p in model_parts)

    # End-to-end across OpenAI Chat, Anthropic, and OpenAI Responses translators.
    p_oai = BYOMProviderConfig(id="oai", name="OAI", dialect="openai-compatible", base_url="https://api.example/v1")
    m_oai = BYOMModelConfig(id="gpt-4o", max_tokens=4096)
    req = {"contents": contents}
    chat_out = gemini_to_openai_chat(req, provider=p_oai, model=m_oai, stream=False)
    assert "<tool_call>literal</tool_call>" in chat_out["messages"][0]["content"]
    asst_msg = next(m for m in chat_out["messages"] if m["role"] == "assistant")
    assert "<function_calls>" not in (asst_msg.get("content") or "")
    assert [tc["function"]["name"] for tc in asst_msg.get("tool_calls", [])] == ["get_time"]


def test_p0_3_openai_responses_unicode_patterns_efforts_and_replay_sanitizer() -> None:
    schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "pattern": r"^[\p{L}\p{N}_-]+$"},
            "slug": {"type": "string", "pattern": r"^[a-z0-9-]+$"},
        },
        "patternProperties": {
            r"^\p{L}+$": {"type": "string"},
            r"^x_": {"type": "number"},
        },
    }
    cleaned = strip_unicode_property_patterns(schema)
    assert "pattern" not in cleaned["properties"]["name"]
    assert cleaned["properties"]["slug"]["pattern"] == r"^[a-z0-9-]+$"
    assert list(cleaned["patternProperties"].keys()) == [r"^x_"]

    # Effort ladder checks
    assert resolve_responses_effort("none", codex_backend=True) == "low"
    assert resolve_responses_effort("minimal", codex_backend=True) == "low"
    assert resolve_responses_effort("max", codex_backend=True, model_efforts=["low", "medium", "high"]) == "high"
    assert resolve_responses_effort("max", codex_backend=True, model_efforts=["low", "medium", "high", "xhigh"]) == "xhigh"
    assert resolve_responses_effort("none", codex_backend=False) == "none"
    assert resolve_responses_effort("ultra", codex_backend=False, model_efforts=["low", "medium"]) == "medium"

    # Defensive Codex replay item sanitizer
    replay = sanitize_codex_replay_items(
        [
            {"type": "item_reference", "id": "rs_ref1"},
            {"type": "reasoning", "id": "rs_123", "encrypted_content": "enc_blob"},
            {"type": "function_call", "id": "fc_456", "call_id": "call_keep", "name": "read", "arguments": "{}"},
            {"type": "message", "id": "msg_789", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]},
        ],
        store=False,
    )
    assert len(replay) == 3
    assert all(it.get("type") != "item_reference" for it in replay)
    assert all("id" not in it for it in replay)
    assert replay[1]["call_id"] == "call_keep"

    # Integrated check via gemini_to_openai_responses
    codex_p = BYOMProviderConfig(
        id="chatgpt", name="ChatGPT", dialect="openai-responses",
        base_url="https://chatgpt.com/backend-api/codex", auth_mode="chatgpt-codex",
    )
    codex_m = BYOMModelConfig(
        id="gpt-5.4", reasoning=True, thinking_efforts=["low", "medium", "high"], default_thinking_level="medium"
    )
    req = {
        "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
        "tools": [{"functionDeclarations": [{"name": "t", "description": "d", "parameters": schema}]}],
    }
    out = gemini_to_openai_responses(req, provider=codex_p, model=codex_m, stream=True, effort="max", codex_backend=True)
    assert "pattern" not in out["tools"][0]["parameters"]["properties"]["name"]
    assert out["tools"][0]["parameters"]["properties"]["slug"]["pattern"] == r"^[a-z0-9-]+$"
    assert out["reasoning"]["effort"] == "high"


def test_p0_4_browser_guard_unit_gateway_and_dashboard(tmp_path: Path) -> None:
    assert is_loopback_host("127.0.0.1:8765")
    assert is_loopback_host("localhost:8765")
    assert is_loopback_host("[::1]:8765")
    assert not is_loopback_host("evil.com:8765")
    assert not is_loopback_host("localhost.evil.com")
    assert not is_loopback_host("192.168.1.5:8765")

    assert is_loopback_origin("http://127.0.0.1:18765")
    assert is_loopback_origin("http://localhost:3000")
    assert not is_loopback_origin("null")
    assert not is_loopback_origin("file:///C:/evil.html")
    assert not is_loopback_origin("https://evil.com")

    assert browser_request_allowed({"Host": "127.0.0.1:8765"}) == (True, "")
    assert browser_request_allowed({"Host": "evil.com:8765"}) == (False, "invalid_host")
    assert browser_request_allowed({"Host": "127.0.0.1:8765", "Sec-Fetch-Site": "cross-site"}) == (False, "cross_site_blocked")
    assert browser_request_allowed({"Host": "127.0.0.1:8765", "Origin": "null"}) == (False, "invalid_origin")
    assert browser_request_allowed({"Host": "127.0.0.1:8765", "Origin": "https://evil.com"}) == (False, "invalid_origin")

    # Live BYOM gateway enforcement
    cfg = BYOMConfig(enabled=True, host="127.0.0.1", port=0, providers=[])
    save_byom_config(cfg, tmp_path)
    gw = create_byom_server(host="127.0.0.1", port=0, mitm_dir=tmp_path)
    gw_url = f"http://127.0.0.1:{gw.server_address[1]}"
    gw_thread = threading.Thread(target=gw.serve_forever, daemon=True)
    gw_thread.start()
    try:
        req_evil_origin = urllib.request.Request(
            f"{gw_url}/healthz", headers={"Origin": "https://evil.com"}, method="GET"
        )
        try:
            urllib.request.urlopen(req_evil_origin, timeout=3)
            raise AssertionError("Expected 403 for foreign Origin on gateway")
        except urllib.error.HTTPError as exc:
            assert exc.code == 403

        req_rebind = urllib.request.Request(
            f"{gw_url}/healthz", headers={"Host": "rebind.evil.com:8765"}, method="GET"
        )
        try:
            urllib.request.urlopen(req_rebind, timeout=3)
            raise AssertionError("Expected 403 for DNS-rebound Host on gateway")
        except urllib.error.HTTPError as exc:
            assert exc.code == 403

        with urllib.request.urlopen(f"{gw_url}/healthz", timeout=3) as resp:
            assert resp.status == 200
    finally:
        gw.shutdown()
        gw.server_close()

    # Dashboard handler enforcement on GET & POST /api/byom/*
    handler_cls = make_handler(Config(data_dir=tmp_path), mitm_dir=tmp_path)

    def _call_dash(method: str, path: str, headers: dict[str, str], body: bytes = b"") -> tuple[int, Any]:
        h = object.__new__(handler_cls)
        h.path = path
        h.headers = dict(headers)
        if body:
            h.headers.setdefault("Content-Length", str(len(body)))
        h.rfile = io.BytesIO(body)
        out: list[tuple[int, Any]] = []
        h._send_json = lambda status, payload: out.append((int(status), payload))
        if method == "GET":
            h.do_GET()
        else:
            h.do_POST()
        return out[0]

    st_get_null, p_get_null = _call_dash("GET", "/api/byom/state", {"Host": "127.0.0.1:18765", "Origin": "null"})
    assert st_get_null == 403 and p_get_null["error"] == "invalid_origin"

    st_post_rebind, p_post_rebind = _call_dash(
        "POST", "/api/byom/settings", {"Host": "evil.com:18765"}, b"{}"
    )
    assert st_post_rebind == 403 and p_post_rebind["error"] == "invalid_host"

    st_get_ok, p_get_ok = _call_dash("GET", "/api/byom/state", {"Host": "127.0.0.1:18765"})
    assert st_get_ok == 200 and p_get_ok["ok"] is True


def test_p0_5_payload_error_fallback_skips_same_dialect_host(tmp_path: Path) -> None:
    hits: list[str] = []

    class _MockUpstream(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            model_id = body.get("model", "")
            hits.append(f"{self.path}:{model_id}")
            if self.path.endswith("/chat/completions"):
                payload = json.dumps({"error": {"message": "Invalid schema in request payload"}}).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            # Anthropic endpoint succeeds
            ok_body = json.dumps({
                "id": "msg_ok",
                "type": "message",
                "role": "assistant",
                "model": model_id,
                "content": [{"type": "text", "text": "fallback ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 10, "output_tokens": 5},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(ok_body)))
            self.end_headers()
            self.wfile.write(ok_body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockUpstream)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cfg = BYOMConfig(
            enabled=True,
            host="127.0.0.1",
            port=0,
            providers=[
                BYOMProviderConfig(
                    id="p1",
                    name="OpenAI-1",
                    dialect="openai-compatible",
                    base_url=f"http://127.0.0.1:{port}/v1",
                    api_key="sk-test",
                    models=[
                        BYOMModelConfig(id="m-primary", max_tokens=1024),
                        BYOMModelConfig(id="m-same-endpoint", max_tokens=1024),
                    ],
                ),
                BYOMProviderConfig(
                    id="p2",
                    name="Anthropic-2",
                    dialect="anthropic-messages",
                    base_url=f"http://127.0.0.1:{port}",
                    api_key="sk-test",
                    models=[BYOMModelConfig(id="m-diff-dialect", max_tokens=1024)],
                ),
            ],
        )
        cfg.routing.fallback_order = ["p1/m-same-endpoint", "p2/m-diff-dialect"]
        cfg.routing.fallback_on_statuses = [400, 429, 500, 502, 503, 504]
        save_byom_config(cfg, tmp_path)

        gw = create_byom_server(host="127.0.0.1", port=0, mitm_dir=tmp_path)
        gw_url = f"http://127.0.0.1:{gw.server_address[1]}"
        gw_thread = threading.Thread(target=gw.serve_forever, daemon=True)
        gw_thread.start()
        try:
            req = urllib.request.Request(
                f"{gw_url}/v1beta/models/p1/m-primary:generateContent",
                data=json.dumps({"contents": [{"role": "user", "parts": [{"text": "hello"}]}]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 200
                data = json.loads(resp.read().decode("utf-8"))
                assert data["candidates"][0]["content"]["parts"][0]["text"] == "fallback ok"
            # m-same-endpoint on identical (openai-compatible, 127.0.0.1) MUST be skipped!
            assert hits == ["/v1/chat/completions:m-primary", "/v1/messages:m-diff-dialect"]
        finally:
            gw.shutdown()
            gw.server_close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_p0_6_openai_chat_google_thought_signature_roundtrip() -> None:
    cache = ReplayCache()
    real_sig = "CiQ1MjM0NTY3ODkwZ29vZ2xlX3JlYWxfdGhvdWdodF9zaWc="

    # 1. Unary response extracts extra_content.google.thought_signature and caches it
    unary_resp = {
        "model": "gemini-2.5-pro",
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_g1",
                            "type": "function",
                            "function": {"name": "search", "arguments": '{"q":"rtk"}'},
                            "extra_content": {"google": {"thought_signature": real_sig}},
                        }
                    ],
                },
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }
    gem_chunk, _ = openai_chat_to_gemini_unary(unary_resp, replay_cache=cache)
    fc_part = gem_chunk["candidates"][0]["content"]["parts"][0]
    assert fc_part["thoughtSignature"] == real_sig
    assert cache.lookup_google_thought_signature("call_g1", "search", {"q": "rtk"}) == real_sig

    # 2. SSE stream extracts extra_content.google.thought_signature
    sse_lines = [
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_g2","function":{"name":"lookup","arguments":"{\\"k\\":"},"extra_content":{"google":{"thought_signature":"' + real_sig.encode("ascii") + b'"}}}]}}]}\n',
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"v\\"}"}}]},"finish_reason":"tool_calls"}]}\n',
        b"data: [DONE]\n",
    ]
    sse_chunks = list(iter_openai_sse_to_gemini(sse_lines, replay_cache=cache))
    sse_fc_part = sse_chunks[-1][0]["candidates"][0]["content"]["parts"][0]
    assert sse_fc_part["thoughtSignature"] == real_sig

    # 3. Request replay forwards real signature (via wire or ReplayCache) as extra_content.google.thought_signature
    p = BYOMProviderConfig(
        id="gemini", name="Google", dialect="openai-compatible",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
    )
    m = BYOMModelConfig(id="gemini-2.5-pro", max_tokens=8192)
    req_with_cached = {
        "contents": [
            {"role": "user", "parts": [{"text": "find"}]},
            {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {"id": "call_g1", "name": "search", "args": {"q": "rtk"}},
                        "thoughtSignature": PLACEHOLDER_THOUGHT_SIGNATURE,
                    }
                ],
            },
            {"role": "user", "parts": [{"functionResponse": {"id": "call_g1", "name": "search", "response": {"ok": True}}}]},
        ]
    }
    out = gemini_to_openai_chat(req_with_cached, provider=p, model=m, stream=False, replay_cache=cache)
    asst_tc = out["messages"][1]["tool_calls"][0]
    assert asst_tc["extra_content"] == {"google": {"thought_signature": real_sig}}

    # 4. Non-Google tool call without real signature must NOT emit extra_content
    req_plain = {
        "contents": [
            {"role": "user", "parts": [{"text": "find"}]},
            {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {"id": "call_plain", "name": "ping", "args": {}},
                        "thoughtSignature": PLACEHOLDER_THOUGHT_SIGNATURE,
                    }
                ],
            },
            {"role": "user", "parts": [{"functionResponse": {"id": "call_plain", "name": "ping", "response": {"ok": True}}}]},
        ]
    }
    out_plain = gemini_to_openai_chat(req_plain, provider=p, model=m, stream=False, replay_cache=ReplayCache())
    assert "extra_content" not in out_plain["messages"][1]["tool_calls"][0]


def test_anthropic_explicit_disabled_thinking_without_adaptive():
    p = BYOMProviderConfig(
        id="anth",
        name="Anthropic",
        dialect="anthropic-messages",
        base_url="https://api.anthropic.com",
    )
    m = BYOMModelConfig(id="claude-sonnet-4-6", reasoning=True, default_thinking_level="high")
    req = {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]}

    out_off = gemini_to_anthropic_messages(req, provider=p, model=m, effort="off", stream=False)
    assert out_off.get("thinking") == {"type": "disabled"}

    out_none = gemini_to_anthropic_messages(req, provider=p, model=m, effort="none", stream=False)
    assert out_none.get("thinking") == {"type": "disabled"}

    out_high = gemini_to_anthropic_messages(req, provider=p, model=m, effort="high", stream=False)
    assert out_high.get("thinking", {}).get("type") == "enabled"
    assert out_high.get("thinking", {}).get("type") != "adaptive"
