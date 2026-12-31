"""Comprehensive tests for FrostByte BYOM Provider Gateway (Phase 1 + Phase 2)."""

from __future__ import annotations

import asyncio
import json
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from frostbyte.byom import (
    BYOM_LOCAL_API_KEY,
    PLACEHOLDER_THOUGHT_SIGNATURE,
    BYOMConfig,
    BYOMModelConfig,
    BYOMProviderConfig,
    BYOMRoutingConfig,
    ReplayCache,
    load_byom_config,
    save_byom_config,
)
from frostbyte.byom.catalog import (
    inject_byom_models_into_catalog,
    inject_orchestrator_roles,
    sanitize_cloudcode_doc,
)
from frostbyte.byom.config import (
    MASKED_SECRET,
    validate_bind_host,
    validate_provider_base_url,
)
from frostbyte.byom.gateway import create_byom_server
from frostbyte.byom.router import ModelRouter
from frostbyte.byom.translators.anthropic import gemini_to_anthropic_messages
from frostbyte.byom.translators.openai_chat import gemini_to_openai_chat
from frostbyte.mitm_pipeline import MitmPipeline
from frostbyte.supervisor import apply_mitm_proxy_env


def _start_mock_server(handler_cls: type[BaseHTTPRequestHandler]) -> tuple[ThreadingHTTPServer, str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def _http_json(url: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=10.0) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def test_config_vault_security_and_masking(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        validate_bind_host("0.0.0.0")
    with pytest.raises(ValueError):
        validate_provider_base_url("http://api.openai.com/v1")
    with pytest.raises(ValueError):
        validate_provider_base_url("http://169.254.169.254/latest/meta-data")
    assert validate_provider_base_url("http://127.0.0.1:11434/v1") == "http://127.0.0.1:11434/v1"
    assert validate_provider_base_url("https://api.anthropic.com/") == "https://api.anthropic.com"

    cfg = BYOMConfig(
        providers=[
            BYOMProviderConfig(
                id="anthropic",
                name="Anthropic",
                dialect="anthropic-messages",
                base_url="https://api.anthropic.com",
                api_key="sk-ant-secret-123",
                custom_headers={"X-Custom": "top-secret"},
                models=[BYOMModelConfig(id="claude-sonnet-4-5", name="Claude Sonnet 4.5", reasoning=True)],
            )
        ]
    )
    save_byom_config(cfg, tmp_path)
    loaded = load_byom_config(tmp_path)
    assert loaded.providers[0].api_key == "sk-ant-secret-123"
    masked = loaded.to_dict(mask_secrets=True)
    assert masked["providers"][0]["api_key"] == MASKED_SECRET
    assert masked["providers"][0]["custom_headers"]["X-Custom"] == MASKED_SECRET


def test_replay_cache_and_synthetic_signature_sanitizer() -> None:
    cache = ReplayCache(max_entries=8, max_bytes=16384, ttl_seconds=60.0)
    cache.store_anthropic_thinking("toolu_1", "read_file", {"path": "a.py"}, "deep thought", "sig_verified_abc")
    hit = cache.lookup_anthropic_thinking("toolu_1", "read_file", {"path": "a.py"})
    assert hit == {"thinking": "deep thought", "signature": "sig_verified_abc"}

    cache.store_openai_reasoning("call_1", "search", {"q": "x"}, "openai reasoning trace")
    assert cache.lookup_openai_reasoning("call_1", "search", {"q": "x"}) == "openai reasoning trace"

    doc = {
        "contents": [
            {
                "role": "model",
                "parts": [
                    {"text": "thinking", "thought": True, "thoughtSignature": "agy-openai-reasoning-v1:opaque"},
                    {"functionCall": {"name": "read_file", "args": {}}, "thoughtSignature": "agy-anthropic-sig-v1:opaque"},
                    {"functionCall": {"name": "other", "args": {}}, "thoughtSignature": "Z2VudWluZS1nb29nbGUtc2ln"},
                ],
            }
        ]
    }
    assert sanitize_cloudcode_doc(doc) is True
    parts = doc["contents"][0]["parts"]
    assert "thoughtSignature" not in parts[0]
    assert parts[1]["thoughtSignature"] == PLACEHOLDER_THOUGHT_SIGNATURE
    assert parts[2]["thoughtSignature"] == "Z2VudWluZS1nb29nbGUtc2ln"


def test_anthropic_translator_breakpoints_and_thinking_boundary() -> None:
    cache = ReplayCache()
    cache.store_anthropic_thinking("toolu_9", "run_cmd", {"cmd": "ls"}, "cached thought", "sig_xyz")

    official_p = BYOMProviderConfig(
        id="anthropic", name="Anthropic", dialect="anthropic-messages", base_url="https://api.anthropic.com"
    )
    proxy_p = BYOMProviderConfig(
        id="minimax", name="MiniMax", dialect="anthropic-messages", base_url="https://api.minimax.io/anthropic"
    )
    model = BYOMModelConfig(id="claude-sonnet-4-5", reasoning=True, max_tokens=16384)
    gemini_req = {
        "systemInstruction": {"parts": [{"text": "You are helpful."}]},
        "tools": [{
            "functionDeclarations": [{
                "name": "run_cmd",
                "description": "Run a shell command",
                "parameters": {"$schema": "http://json-schema.org/draft-07/schema#", "type": "OBJECT", "properties": {"items": {"type": "ARRAY", "minItems": "2"}}},
            }]
        }],
        "contents": [
            {"role": "user", "parts": [{"text": "check repo"}]},
            {
                "role": "model",
                "parts": [
                    {"text": "unsigned thought", "thought": True},
                    {"functionCall": {"id": "toolu_9", "name": "run_cmd", "args": {"cmd": "ls"}}},
                ],
            },
            {"role": "user", "parts": [{"functionResponse": {"id": "toolu_9", "name": "run_cmd", "response": {"out": "ok"}}}]},
        ],
    }

    # Official Anthropic: strips unsigned thinking, replays signed thinking from ReplayCache, adds 4 ephemeral breakpoints.
    out_official = gemini_to_anthropic_messages(
        gemini_req, provider=official_p, model=model, stream=False, effort="high", replay_cache=cache
    )
    assert out_official["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert out_official["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert "$schema" not in out_official["tools"][0]["input_schema"]
    assert out_official["tools"][0]["input_schema"]["properties"]["items"]["minItems"] == 2
    asst_blocks = out_official["messages"][1]["content"]
    assert asst_blocks[0]["type"] == "thinking"
    assert asst_blocks[0]["signature"] == "sig_xyz"
    assert asst_blocks[1]["type"] == "tool_use"
    assert out_official["thinking"]["budget_tokens"] < out_official["max_tokens"]

    # Claude via third-party Anthropic-compatible proxy STILL requires verified signature (no unsigned leak).
    out_claude_proxy = gemini_to_anthropic_messages(
        gemini_req, provider=proxy_p, model=model, stream=False, effort="high", skip_cache=True, replay_cache=cache
    )
    assert "cache_control" not in out_claude_proxy["system"][-1]
    assert out_claude_proxy["messages"][1]["content"][0] == {
        "type": "thinking",
        "thinking": "cached thought",
        "signature": "sig_xyz",
    }

    # Non-Claude Anthropic-compatible backend keeps unsigned thinking block.
    non_claude_model = BYOMModelConfig(id="MiniMax-M2.5", reasoning=True, max_tokens=16384)
    out_proxy = gemini_to_anthropic_messages(
        gemini_req, provider=proxy_p, model=non_claude_model, stream=False, effort="high", skip_cache=True, replay_cache=cache
    )
    assert "cache_control" not in out_proxy["system"][-1]
    assert out_proxy["messages"][1]["content"][0] == {"type": "thinking", "thinking": "unsigned thought"}


def test_openai_gateway_unary_sse_tools_and_429_fallback(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []

    class _RateLimitedHandler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            _ = self.rfile.read(int(self.headers.get("Content-Length") or "0"))
            calls.append({"server": "primary_429"})
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":"quota exhausted"}')

    class _MockOpenAIHandler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or "0"))
            req = json.loads(raw.decode("utf-8"))
            calls.append({"server": "fallback_ollama", "stream": req.get("stream"), "model": req.get("model")})
            if req.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunks = [
                    {"choices": [{"index": 0, "delta": {"reasoning_content": "step1 "}}]},
                    {"choices": [{"index": 0, "delta": {"content": "Hello "}}]},
                    {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_abc", "function": {"name": "read_file", "arguments": '{"path":'}}]}}]},
                    {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"x.py"}'}}]}}]},
                    {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 100, "completion_tokens": 25, "prompt_cache_hit_tokens": 80}},
                ]
                for c in chunks:
                    self.wfile.write(f"data: {json.dumps(c)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
            else:
                body = {
                    "model": req.get("model"),
                    "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "Pong"}}],
                    "usage": {"prompt_tokens": 40, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 30}},
                }
                enc = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(enc)))
                self.end_headers()
                self.wfile.write(enc)

    srv_429, url_429 = _start_mock_server(_RateLimitedHandler)
    srv_ok, url_ok = _start_mock_server(_MockOpenAIHandler)
    gw = create_byom_server(host="127.0.0.1", port=0, mitm_dir=tmp_path)
    gw_th = threading.Thread(target=gw.serve_forever, daemon=True)
    gw_th.start()
    gw_url = f"http://127.0.0.1:{gw.server_port}"

    try:
        cfg = BYOMConfig(
            providers=[
                BYOMProviderConfig(
                    id="primary", name="Primary", dialect="openai-compatible", base_url=f"{url_429}/v1",
                    models=[BYOMModelConfig(id="gpt-big", alias="big")],
                ),
                BYOMProviderConfig(
                    id="ollama", name="Ollama", dialect="openai-compatible", base_url=f"{url_ok}/v1",
                    models=[BYOMModelConfig(id="qwen3:32b", alias="qwen3", hidden=True)],
                ),
            ],
            routing=BYOMRoutingConfig(fallback_order=["ollama/qwen3:32b"]),
        )
        save_byom_config(cfg, tmp_path)

        # 1. Health & models discovery (hidden model omitted from /v1beta/models)
        st, health = _http_json(f"{gw_url}/healthz")
        assert st == 200 and health["ok"] is True
        st, models_list = _http_json(f"{gw_url}/v1beta/models")
        assert st == 200 and [m["name"] for m in models_list["models"]] == ["models/primary/gpt-big"]

        # 2. Local countTokens
        st, tok = _http_json(f"{gw_url}/v1beta/models/primary/gpt-big:countTokens", {"contents": [{"role": "user", "parts": [{"text": "hello world"}]}]})
        assert st == 200 and tok["totalTokens"] >= 1

        # 3. Unary generateContent -> primary hits 429 -> automatic fallback to hidden ollama/qwen3:32b
        st, resp = _http_json(
            f"{gw_url}/v1beta/models/primary/gpt-big:generateContent",
            {"contents": [{"role": "user", "parts": [{"text": "Ping"}]}]},
        )
        assert st == 200
        assert resp["candidates"][0]["content"]["parts"][0]["text"] == "Pong"
        assert resp["usageMetadata"]["cachedContentTokenCount"] == 30
        assert calls[0]["server"] == "primary_429"
        assert calls[1]["server"] == "fallback_ollama"

        # 4. Streaming SSE with reasoning + tool call -> emits valid base64 PlaceholderThoughtSignature
        req = urllib.request.Request(
            f"{gw_url}/v1beta/models/ollama/qwen3:32b:streamGenerateContent?alt=sse",
            data=json.dumps({"contents": [{"role": "user", "parts": [{"text": "Read x.py"}]}]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10.0) as sresp:
            raw_sse = sresp.read().decode("utf-8")
        events = [json.loads(line[5:].strip()) for line in raw_sse.splitlines() if line.startswith("data:")]
        fc_parts = [
            p for ev in events
            for p in ev["candidates"][0]["content"]["parts"]
            if "functionCall" in p
        ]
        assert len(fc_parts) == 1
        assert fc_parts[0]["functionCall"] == {"id": "call_abc", "name": "read_file", "args": {"path": "x.py"}}
        assert fc_parts[0]["thoughtSignature"] == PLACEHOLDER_THOUGHT_SIGNATURE

        # 5. Telemetry written to usage.jsonl (1 primary 429 + 1 fallback 200 + 1 SSE 200)
        usage_lines = (tmp_path / "usage.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(usage_lines) == 3
        assert json.loads(usage_lines[0])["status_code"] == 429
        assert json.loads(usage_lines[-1])["cached_tokens"] == 80
        err_lines = (tmp_path / "byom_errors.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(err_lines) == 1
        assert json.loads(err_lines[0])["status_code"] == 429
    finally:
        gw.shutdown()
        gw.server_close()
        srv_429.shutdown()
        srv_429.server_close()
        srv_ok.shutdown()
        srv_ok.server_close()


def test_catalog_injection_and_mitm_pipeline_integration(tmp_path: Path) -> None:
    cfg = BYOMConfig(
        unlock_orchestrator=True,
        providers=[
            BYOMProviderConfig(
                id="ollama",
                name="Ollama",
                dialect="openai-compatible",
                base_url="http://127.0.0.1:11434/v1",
                models=[
                    BYOMModelConfig(
                        id="qwen3:32b",
                        name="Qwen 3 32B",
                        alias="qwen3",
                        reasoning=True,
                        thinking_efforts=["low", "high"],
                        default_thinking_level="high",
                        context_window=131072,
                        max_tokens=16384,
                    ),
                    BYOMModelConfig(id="hidden-helper", alias="helper", hidden=True),
                ],
            )
        ],
    )
    save_byom_config(cfg, tmp_path)

    pipe = MitmPipeline(mitm_dir=tmp_path)
    req_out = asyncio.run(
        pipe.process_request(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:fetchAvailableModels",
            method="POST",
            raw_text="{}",
        )
    )
    upstream_catalog = {
        "models": {"gemini-3-flash": {"model": "MODEL_PLACEHOLDER_M1", "displayName": "Gemini 3 Flash"}},
        "groupedModels": {"gemini-3-pro": {"displayName": "Gemini 3 Pro"}},
        "agentModelSorts": [{"groups": [{"modelIds": ["gemini-3-flash"]}]}],
    }
    resp_out = pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:fetchAvailableModels",
        method="POST",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_text=json.dumps(upstream_catalog),
        metadata=req_out.metadata,
    )
    assert resp_out.rewritten_text is not None
    mutated = json.loads(resp_out.rewritten_text)
    assert "byom/qwen3-low" in mutated["models"]
    assert "byom/qwen3-high" in mutated["models"]
    assert "byom/helper" not in mutated["models"]
    assert "gemini-pro-orchestrator" in mutated["models"]
    assert mutated["models"]["byom/qwen3-high"]["model"] in {"MODEL_PLACEHOLDER_M334", "MODEL_PLACEHOLDER_M335"}
    assert mutated["models"]["byom/qwen3-high"]["modelUrl"] == "gemini-api://ollama/qwen3%3A32b@high"
    assert mutated["models"]["byom/qwen3-high"]["maxTokens"] == 131072 + 40000
    assert mutated["groupedModels"]["byom/qwen3"]["defaultThinkingSuffix"] == "high"
    assert "byom/qwen3-high" in mutated["agentModelSorts"][0]["groups"][0]["modelIds"]

    # listExperiments -> orchestrator-model-roles leads with BYOM model when unlock_orchestrator=True
    exp_req = asyncio.run(
        pipe.process_request(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:listExperiments",
            method="POST",
            raw_text="{}",
        )
    )
    exp_resp = pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:listExperiments",
        method="POST",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_text=json.dumps({"flags": []}),
        metadata=exp_req.metadata,
    )
    assert exp_resp.rewritten_text is not None
    flags = json.loads(exp_resp.rewritten_text)["flags"]
    roles = json.loads(flags[0]["stringValue"])
    assert roles["orchestrators"][0] == "byom/qwen3"
    assert roles["executors"][0] == "byom/qwen3"


def test_supervisor_env_sets_byom_without_overriding_user_key(tmp_path: Path) -> None:
    env: dict[str, str] = {}
    apply_mitm_proxy_env(env, host="127.0.0.1", mitm_port=8082, mitm_dir=tmp_path, byom_port=8788)
    assert env["GOOGLE_GEMINI_BASE_URL"] == "http://127.0.0.1:8788"
    assert env["GEMINI_API_KEY"] == BYOM_LOCAL_API_KEY

    user_env = {"GEMINI_API_KEY": "real-user-key"}
    apply_mitm_proxy_env(user_env, host="127.0.0.1", mitm_port=8082, mitm_dir=tmp_path, byom_port=8788)
    assert user_env["GEMINI_API_KEY"] == "real-user-key"


def test_anthropic_gateway_live_streaming_and_replay_cache(tmp_path: Path) -> None:
    class _MockAnthropicHandler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or "0"))
            req = json.loads(raw.decode("utf-8"))
            assert self.headers.get("x-api-key") == "sk-ant-test"
            assert self.headers.get("anthropic-version") == "2023-06-01"
            if req.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                events = [
                    {"type": "message_start", "message": {"usage": {"input_tokens": 50, "cache_read_input_tokens": 200}}},
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}},
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "plan"}},
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig_live_999"}},
                    {"type": "content_block_stop", "index": 0},
                    {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "toolu_live", "name": "fb_map"}},
                    {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"root":"."}'}},
                    {"type": "content_block_stop", "index": 1},
                    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 30}},
                    {"type": "message_stop"},
                ]
                for ev in events:
                    self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode("utf-8"))
            else:
                out = {
                    "model": req.get("model"),
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "Anthropic OK"}],
                    "usage": {"input_tokens": 10, "cache_read_input_tokens": 40, "output_tokens": 5},
                }
                enc = json.dumps(out).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(enc)))
                self.end_headers()
                self.wfile.write(enc)

    srv_ant, url_ant = _start_mock_server(_MockAnthropicHandler)
    gw = create_byom_server(host="127.0.0.1", port=0, mitm_dir=tmp_path)
    threading.Thread(target=gw.serve_forever, daemon=True).start()
    gw_url = f"http://127.0.0.1:{gw.server_port}"

    try:
        cfg = BYOMConfig(
            providers=[
                BYOMProviderConfig(
                    id="anthropic",
                    name="Anthropic",
                    dialect="anthropic-messages",
                    base_url=url_ant,
                    api_key="sk-ant-test",
                    models=[BYOMModelConfig(id="claude-sonnet-4-5", reasoning=True)],
                )
            ]
        )
        save_byom_config(cfg, tmp_path)

        st, unary = _http_json(
            f"{gw_url}/v1beta/models/anthropic/claude-sonnet-4-5:generateContent",
            {"contents": [{"role": "user", "parts": [{"text": "Hi"}]}]},
        )
        assert st == 200
        assert unary["candidates"][0]["content"]["parts"][0]["text"] == "Anthropic OK"
        assert unary["usageMetadata"]["cachedContentTokenCount"] == 40

        req = urllib.request.Request(
            f"{gw_url}/v1beta/models/anthropic/claude-sonnet-4-5:streamGenerateContent?alt=sse",
            data=json.dumps({"contents": [{"role": "user", "parts": [{"text": "Map repo"}]}]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10.0) as sresp:
            raw_sse = sresp.read().decode("utf-8")
        events = [json.loads(line[5:].strip()) for line in raw_sse.splitlines() if line.startswith("data:")]
        fc_parts = [p for ev in events for p in ev["candidates"][0]["content"]["parts"] if "functionCall" in p]
        assert len(fc_parts) == 1
        assert fc_parts[0]["functionCall"] == {"id": "toolu_live", "name": "fb_map", "args": {"root": "."}}
        assert fc_parts[0]["thoughtSignature"] == PLACEHOLDER_THOUGHT_SIGNATURE
    finally:
        gw.shutdown()
        gw.server_close()
        srv_ant.shutdown()
        srv_ant.server_close()


def test_ide_and_cli_sync_jsonc_and_rollback(tmp_path: Path) -> None:
    from frostbyte.byom.ide_sync import apply_sync, get_sync_status, remove_sync

    ide_settings = tmp_path / "Antigravity IDE" / "User" / "settings.json"
    ide_settings.parent.mkdir(parents=True)
    # JSONC with comments + trailing comma + user-owned GEMINI_API_KEY
    ide_settings.write_text(
        '{\n  // user comment\n  "editor.fontSize": 14,\n  "codeiumDev.languageServerEnv": {\n    "GEMINI_API_KEY": "user-real-key",\n  },\n}\n',
        encoding="utf-8",
    )
    cli_settings = tmp_path / "antigravity-cli" / "settings.json"
    cli_settings.parent.mkdir(parents=True)
    cli_settings.write_text('{"customModelsConfig": {"customModels": {"existing": {"model": "native"}}}}', encoding="utf-8")

    cfg = BYOMConfig(
        port=8788,
        providers=[
            BYOMProviderConfig(
                id="ollama", name="Ollama", dialect="openai-compatible", base_url="http://127.0.0.1:11434/v1",
                models=[BYOMModelConfig(id="qwen3:32b", alias="qwen3")],
            )
        ],
    )
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    res = apply_sync(cfg, mitm_dir=mitm_dir, ide_settings_path=ide_settings, cli_settings_path=cli_settings)
    assert res["ok"] is True
    assert res["settings_changed"] is True
    assert Path(str(ide_settings) + ".frostbyte-byom.bak").is_file()
    raw_ide_after = ide_settings.read_text(encoding="utf-8")
    assert "// user comment" in raw_ide_after
    from frostbyte.byom.ide_sync import _strip_jsonc
    ide_doc = json.loads(_strip_jsonc(raw_ide_after))
    # User-owned GEMINI_API_KEY is preserved!
    assert ide_doc["codeiumDev.languageServerEnv"]["GEMINI_API_KEY"] == "user-real-key"
    assert ide_doc["codeiumDev.languageServerEnv"]["GOOGLE_GEMINI_BASE_URL"] == "http://127.0.0.1:8788"
    assert ide_doc["codeiumDev.disableOneLS"] is True
    cli_doc = json.loads(cli_settings.read_text(encoding="utf-8"))
    assert "byom/qwen3" in cli_doc["customModelsConfig"]["customModels"]
    assert "existing" in cli_doc["customModelsConfig"]["customModels"]

    st = get_sync_status(cfg, mitm_dir=mitm_dir, ide_settings_path=ide_settings, cli_settings_path=cli_settings)
    assert st["ide"]["in_sync"] is True
    assert st["cli"]["synced_models"] == 1

    # Rollback removes only owned keys and preserves user-owned key, comments & unrelated settings
    remove_sync(cfg, mitm_dir=mitm_dir, ide_settings_path=ide_settings, cli_settings_path=cli_settings)
    raw_ide_removed = ide_settings.read_text(encoding="utf-8")
    assert "// user comment" in raw_ide_removed
    ide_after = json.loads(_strip_jsonc(raw_ide_removed))
    assert ide_after["editor.fontSize"] == 14
    assert ide_after["codeiumDev.languageServerEnv"]["GEMINI_API_KEY"] == "user-real-key"
    assert "GOOGLE_GEMINI_BASE_URL" not in ide_after["codeiumDev.languageServerEnv"]
    assert "codeiumDev.disableOneLS" not in ide_after
    cli_after = json.loads(cli_settings.read_text(encoding="utf-8"))
    assert "byom/qwen3" not in cli_after["customModelsConfig"]["customModels"]
    assert "existing" in cli_after["customModelsConfig"]["customModels"]


def test_dashboard_byom_api_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import urllib.error
    from dataclasses import replace
    from frostbyte.cli import main as cli_main
    from frostbyte.config import Config
    from frostbyte.dashboard import make_handler, render_dashboard_html

    html = render_dashboard_html()
    assert 'data-tab="byom"' in html
    assert 'id="sec-byom"' in html

    cfg_fb = replace(Config.from_env(), data_dir=tmp_path)
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg_fb, mitm_dir=mitm_dir))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"

    try:
        # Cross-site POST blocked
        bad_req = urllib.request.Request(
            f"{base}/api/byom/settings",
            data=b'{"enabled":false}',
            headers={"Content-Type": "application/json", "Sec-Fetch-Site": "cross-site"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(bad_req, timeout=5.0)
        assert exc_info.value.code == 403

        # Add provider with secret -> returned masked -> re-saving with masked secret preserves real key
        st, out = _http_json(f"{base}/api/byom/provider", {
            "id": "openrouter",
            "name": "OpenRouter",
            "dialect": "openai-compatible",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key": "sk-or-secret-999",
            "models": [{"id": "deepseek/deepseek-r1", "reasoning": True}],
        })
        assert st == 200 and out["config"]["providers"][0]["api_key"] == MASKED_SECRET

        st, _ = _http_json(f"{base}/api/byom/provider", {
            "id": "openrouter",
            "name": "OpenRouter Updated",
            "dialect": "openai-compatible",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key": MASKED_SECRET,
            "models": [{"id": "deepseek/deepseek-r1", "reasoning": True}],
        })
        assert st == 200
        assert load_byom_config(mitm_dir).providers[0].api_key == "sk-or-secret-999"

        # Toggle model & settings
        st, _ = _http_json(f"{base}/api/byom/model/toggle", {"provider_id": "openrouter", "model_id": "deepseek/deepseek-r1", "hidden": True})
        assert st == 200 and load_byom_config(mitm_dir).providers[0].models[0].hidden is True

        st, state_resp = _http_json(f"{base}/api/byom/state")
        assert st == 200 and "presets" in state_resp and "ollama" in state_resp["presets"]
    finally:
        srv.shutdown()
        srv.server_close()

    # CLI tests
    assert cli_main(["byom", "presets", "--json"]) == 0
    presets_out = json.loads(capsys.readouterr().out)
    assert presets_out["ok"] is True and "anthropic" in presets_out["presets"]

    assert cli_main([
        "byom", "add-provider", "--preset", "ollama", "--model", "qwen3:32b", "--reasoning",
        "--mitm-dir", str(mitm_dir), "--json",
    ]) == 0
    add_out = json.loads(capsys.readouterr().out)
    assert add_out["ok"] is True and any(p["id"] == "ollama" for p in add_out["config"]["providers"])

    assert cli_main(["byom", "status", "--mitm-dir", str(mitm_dir), "--json"]) == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["ok"] is True


def test_fetch_provider_models_endpoint(tmp_path: Path) -> None:
    from dataclasses import replace
    from frostbyte.config import Config
    from frostbyte.dashboard import make_handler

    class _MockModelsHandler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            assert self.path == "/v1/models"
            assert self.headers.get("Authorization") == "Bearer test_key_123"
            body = json.dumps({"data": [{"id": "gpt-4o-mini"}, {"id": "claude-sonnet-4-5"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    mock_srv, mock_url = _start_mock_server(_MockModelsHandler)
    cfg_fb = replace(Config.from_env(), data_dir=tmp_path)
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()
    dash_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg_fb, mitm_dir=mitm_dir))
    threading.Thread(target=dash_srv.serve_forever, daemon=True).start()
    dash_base = f"http://127.0.0.1:{dash_srv.server_port}"
    try:
        st, out = _http_json(f"{dash_base}/api/byom/fetch-models", {
            "base_url": f"{mock_url}/v1",
            "dialect": "openai-compatible",
            "api_key": "test_key_123",
        })
        assert st == 200
        assert out["ok"] is True
        assert out["models"] == ["gpt-4o-mini", "claude-sonnet-4-5"]
    finally:
        dash_srv.shutdown()
        dash_srv.server_close()
        mock_srv.shutdown()
        mock_srv.server_close()


def _make_fake_jwt(payload: dict[str, Any]) -> str:
    import base64

    def _enc(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode("utf-8")).rstrip(b"=").decode("ascii")

    return f"{_enc({'alg': 'RS256', 'typ': 'JWT'})}.{_enc(payload)}.sig"


def test_chatgpt_auth_import_and_models_parse(tmp_path: Path) -> None:
    import time
    from frostbyte.byom.chatgpt_auth import (
        ChatGPTAuthManager,
        extract_openai_jwt_claims,
        parse_chatgpt_models,
        sync_chatgpt_provider_models,
    )
    from frostbyte.byom.config import load_byom_config

    fake_tok = _make_fake_jwt({
        "sub": "user-123",
        "email": "dev@example.com",
        "name": "Dev User",
        "exp": int(time.time()) + 3600,
        "https://api.openai.com/auth": {
            "chatgpt_account_id": "acct_abc",
            "chatgpt_plan_type": "plus",
        },
    })
    claims = extract_openai_jwt_claims(fake_tok)
    assert claims["email"] == "dev@example.com"
    assert claims["chatgpt_account_id"] == "acct_abc"
    assert claims["plan_type"] == "plus"

    codex_file = tmp_path / "auth.json"
    codex_file.write_text(
        json.dumps({
            "tokens": {
                "access_token": fake_tok,
                "refresh_token": "rt_secret_123",
                "account_id": "acct_abc",
            }
        }),
        encoding="utf-8",
    )

    mgr = ChatGPTAuthManager(mitm_dir=tmp_path)
    acc = mgr.import_codex_auth_file(codex_file)
    assert acc.email == "dev@example.com"
    assert acc.plan_type == "plus"
    st = mgr.status()
    assert st["connected"] is True
    assert st["account"]["email"] == "dev@example.com"
    assert "access_token" not in st["account"]

    parsed = parse_chatgpt_models({
        "models": [
            {
                "slug": "gpt-5.3-codex",
                "display_name": "GPT-5.3 Codex",
                "visibility": "list",
                "context_window": 272000,
                "max_output_tokens": 65536,
                "default_reasoning_level": "high",
                "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                "input_modalities": ["text", "image"],
            },
            {"slug": "hidden-model", "visibility": "hide"},
        ]
    })
    assert len(parsed) == 1
    assert parsed[0]["id"] == "gpt-5.3-codex"
    assert parsed[0]["thinking_efforts"] == ["low", "high"]

    prov = sync_chatgpt_provider_models(tmp_path, parsed)
    assert prov.id == "chatgpt"
    assert prov.dialect == "openai-responses"
    assert prov.auth_mode == "chatgpt-codex"
    loaded = load_byom_config(tmp_path)
    assert any(p.id == "chatgpt" for p in loaded.providers)

    mgr.logout()
    assert mgr.status()["connected"] is False


def test_openai_responses_gateway_with_chatgpt_codex_auth(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import time
    from frostbyte.byom.chatgpt_auth import ChatGPTAccount, ChatGPTAuthManager

    captured: dict[str, Any] = {}
    events = [
        {"type": "response.reasoning_summary_text.delta", "delta": "Thinking..."},
        {"type": "response.output_text.delta", "delta": "Hello from Codex!"},
        {"type": "response.output_item.done", "item": {"type": "function_call", "call_id": "call_42", "name": "read_file", "arguments": '{"path":"a.py"}'}},
        {"type": "response.completed", "response": {"status": "completed", "output": [], "usage": {"input_tokens": 100, "output_tokens": 25, "input_tokens_details": {"cached_tokens": 40}, "output_tokens_details": {"reasoning_tokens": 10}}}},
    ]
    class FakeResponse(io.BytesIO):
        headers = {"Content-Type": "text/event-stream"}

    def fake_open(req, *, timeout):
        # Test the real destination binding; do not configure OAuth for a local/custom origin.
        assert req.full_url == "https://chatgpt.com/backend-api/codex/responses"
        captured["headers"] = {k.lower(): v for k, v in req.header_items()}
        captured["body"] = json.loads(req.data)
        return FakeResponse(b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events))

    monkeypatch.setattr("frostbyte.byom.gateway.open_provider_request", fake_open)
    mgr = ChatGPTAuthManager(mitm_dir=tmp_path)
    mgr.save_account(ChatGPTAccount(id="chatgpt-codex-test", email="dev@example.com",
        chatgpt_account_id="acct_codex_99", plan_type="plus", access_token="dummy_token_99",
        expires_at_ms=int((time.time() + 3600) * 1000)))
    cfg = BYOMConfig(enabled=True, providers=[BYOMProviderConfig(id="chatgpt",
        name="ChatGPT (Codex OAuth)", dialect="openai-responses",
        base_url="https://chatgpt.com/backend-api/codex", auth_mode="chatgpt-codex",
        models=[BYOMModelConfig(id="gpt-5.3-codex", reasoning=True, thinking_efforts=["low", "high"])])])
    save_byom_config(cfg, tmp_path)
    gw = create_byom_server(host="127.0.0.1", port=0, mitm_dir=tmp_path)
    threading.Thread(target=gw.serve_forever, daemon=True).start()
    try:
        st, out = _http_json(f"http://127.0.0.1:{gw.server_port}/v1beta/models/chatgpt/gpt-5.3-codex:generateContent",
            {"systemInstruction": {"parts": [{"text": "Be concise."}]}, "contents": [{"role": "user", "parts": [{"text": "Hi"}]}]})
        assert st == 200
        assert captured["headers"]["authorization"] == "Bearer dummy_token_99"
        assert captured["headers"]["originator"] == "codex_cli_rs"
        assert captured["headers"]["chatgpt-account-id"] == "acct_codex_99"
        assert captured["body"]["stream"] is True and captured["body"]["store"] is False
        assert captured["body"]["instructions"] == "Be concise."
        parts = out["candidates"][0]["content"]["parts"]
        assert any(p.get("thought") is True and p.get("text") == "Thinking..." for p in parts)
        assert any(p.get("text") == "Hello from Codex!" and not p.get("thought") for p in parts)
        fc_parts = [p for p in parts if "functionCall" in p]
        assert len(fc_parts) == 1 and fc_parts[0]["functionCall"]["name"] == "read_file"
        assert fc_parts[0]["functionCall"]["args"] == {"path": "a.py"}
        assert out["usageMetadata"]["cachedContentTokenCount"] == 40
    finally:
        gw.shutdown()
        gw.server_close()


def test_byom_optimizer_applies_frostbyte_savings_to_chatgpt_and_all_providers(tmp_path: Path) -> None:
    from frostbyte.byom.optimizer import BYOMRequestOptimizer
    from frostbyte.byom.router import ResolvedTarget

    # Enable adaptive thinking & low externalization threshold in shaping_config.json
    (tmp_path / "shaping_config.json").write_text(
        json.dumps({
            "adaptive_thinking": True,
            "routine_thinking_level": "LOW",
            "minify_tool_schemas": True,
            "tool_desc_max_chars": 80,
            "relocate_dynamic_sys_tags": True,
            "externalize_large_responses": True,
            "externalize_min_bytes": 4096,
            "externalize_preserve_latest": False,
        }),
        encoding="utf-8",
    )

    provider = BYOMProviderConfig(
        id="chatgpt",
        name="ChatGPT (Codex OAuth)",
        dialect="openai-responses",
        base_url="https://chatgpt.com/backend-api/codex",
        auth_mode="chatgpt-codex",
        models=[BYOMModelConfig(id="gpt-5.3-codex", reasoning=True, default_thinking_level="high")],
    )
    target = ResolvedTarget(provider=provider, model=provider.models[0], effort="high", reason="explicit")

    huge_output = "\n".join(f"line {i}: verbose build output payload with lots of repeated details" for i in range(400))
    long_tool_desc = "Reads a file from disk with full metadata and detailed documentation. " * 8
    req = {
        "systemInstruction": {
            "parts": [
                {
                    "text": (
                        "You are a coding assistant.\n"
                        "<ADDITIONAL_METADATA>\nThe current local time is: 2026-12-24T23:59:00+07:00.\n</ADDITIONAL_METADATA>\n"
                    )
                }
            ]
        },
        "tools": [
            {
                "functionDeclarations": [
                    {
                        "name": "read_file",
                        "description": long_tool_desc,
                        "parameters": {
                            "type": "object",
                            "properties": {"path": {"type": "string", "description": "Path " * 40}},
                        },
                    }
                ]
            }
        ],
        "generationConfig": {"thinkingConfig": {"thinkingLevel": "HIGH"}},
        "contents": [
            {"role": "user", "parts": [{"text": "Check the build log"}]},
            {"role": "model", "parts": [{"functionCall": {"name": "run_cmd", "args": {"cmd": "pytest"}}}]},
            {"role": "user", "parts": [{"functionResponse": {"name": "run_cmd", "response": {"output": huge_output}}}]},
        ],
    }

    opt = BYOMRequestOptimizer(tmp_path).optimize(req, target=target)
    assert opt.mitm_rewritten is True
    assert opt.stripped_chars > 0
    assert opt.relocated_chars > 0
    assert opt.externalized_count >= 1
    assert opt.externalized_saved_chars > 0
    assert opt.wire_bytes < opt.raw_bytes
    assert opt.budget_shaped is True
    assert opt.effective_effort == "low"

    # Dynamic metadata removed from systemInstruction
    sys_txt = opt.request["systemInstruction"]["parts"][0]["text"]
    assert "<ADDITIONAL_METADATA>" not in sys_txt

    # Ledger entry written for unified Dashboard savings tracking
    ledger_lines = (tmp_path / "ledger.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(ledger_lines) == 1
    rec = json.loads(ledger_lines[0])
    assert rec["host"] == "byom:chatgpt"
    assert rec["model"] == "byom/chatgpt/gpt-5.3-codex"
    assert rec["raw_chars"] > rec["out_chars"]


def test_byom_gateway_applies_optimizer_end_to_end_and_logs_telemetry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time
    import io
    from frostbyte.byom.chatgpt_auth import ChatGPTAccount, ChatGPTAuthManager

    captured: dict[str, Any] = {}

    class _MockCodexHandler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            captured["body"] = json.loads(self.rfile.read(length).decode("utf-8"))
            sse = (
                'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"Done"}\n\n'
                'event: response.completed\ndata: {"type":"response.completed","response":{"status":"completed","output":[],"usage":{"input_tokens":50,"output_tokens":5}}}\n\n'
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)

    mock_srv, mock_url = _start_mock_server(_MockCodexHandler)
    class FakeResponse(io.BytesIO):
        headers = {"Content-Type": "text/event-stream"}
    def fake_open(req, *, timeout):
        assert req.full_url == "https://chatgpt.com/backend-api/codex/responses"
        captured["body"] = json.loads(req.data)
        return FakeResponse(b'data: {"type":"response.output_text.delta","delta":"Done"}\n\ndata: {"type":"response.completed","response":{"status":"completed","output":[],"usage":{"input_tokens":50,"output_tokens":5}}}\n\n')
    monkeypatch.setattr("frostbyte.byom.gateway.open_provider_request", fake_open)
    ChatGPTAuthManager(mitm_dir=tmp_path).save_account(
        ChatGPTAccount(
            id="cgpt-opt",
            email="dev@example.com",
            chatgpt_account_id="acct_opt",
            plan_type="plus",
            access_token="tok_opt",
            expires_at_ms=int((time.time() + 3600) * 1000),
        )
    )
    save_byom_config(
        BYOMConfig(
            enabled=True,
            providers=[
                BYOMProviderConfig(
                    id="chatgpt",
                    name="ChatGPT",
                    dialect="openai-responses",
                    base_url="https://chatgpt.com/backend-api/codex",
                    auth_mode="chatgpt-codex",
                    models=[BYOMModelConfig(id="gpt-5.3-codex", reasoning=True, default_thinking_level="high")],
                )
            ],
        ),
        tmp_path,
    )
    (tmp_path / "shaping_config.json").write_text(
        json.dumps({"minify_tool_schemas": True, "tool_desc_max_chars": 60, "relocate_dynamic_sys_tags": True}),
        encoding="utf-8",
    )

    gw = create_byom_server(host="127.0.0.1", port=0, mitm_dir=tmp_path)
    threading.Thread(target=gw.serve_forever, daemon=True).start()
    gw_base = f"http://127.0.0.1:{gw.server_port}"
    try:
        st, _ = _http_json(
            f"{gw_base}/v1beta/models/chatgpt/gpt-5.3-codex:generateContent",
            {
                "systemInstruction": {
                    "parts": [{"text": "Be concise.\n<ADDITIONAL_METADATA>time=now</ADDITIONAL_METADATA>"}]
                },
                "tools": [
                    {
                        "functionDeclarations": [
                            {
                                "name": "search_repo",
                                "description": "Very verbose description of search_repo tool. " * 10,
                                "parameters": {"type": "object", "properties": {"q": {"title": "q", "type": "string"}}},
                            }
                        ]
                    }
                ],
                "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
            },
        )
        assert st == 200
        assert "<ADDITIONAL_METADATA>" not in captured["body"]["instructions"]
        # Repeated boilerplate description is collapsed without losing meaning.
        assert captured["body"]["tools"][0]["description"] == "Very verbose description of search_repo tool."
        # A genuinely redundant title still shrinks the payload end to end.
        assert captured["body"]["tools"][0]["parameters"]["properties"]["q"] == {"type": "string"}

        usage_lines = (tmp_path / "usage.jsonl").read_text(encoding="utf-8").strip().splitlines()
        assert len(usage_lines) == 1
        u = json.loads(usage_lines[0])
        assert u["mitm_rewritten"] is True
        assert u["stripped_chars"] > 0
        assert u["wire_req_bytes"] < u["req_bytes"]
        assert u["transport"] == "byom"
    finally:
        gw.shutdown()
        gw.server_close()
        mock_srv.shutdown()
        mock_srv.server_close()


def test_byom_gateway_retries_transient_400_and_succeeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import frostbyte.byom.gateway as gw_mod

    monkeypatch.setattr(gw_mod.time, "sleep", lambda _s: None)
    attempts = {"n": 0}

    class _FlakyBariskaHandler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            _ = self.rfile.read(int(self.headers.get("Content-Length") or "0"))
            attempts["n"] += 1
            if attempts["n"] == 1:
                body = b'{"error":{"message":"BARISKA GATEWAY: Upstream node busy or temporarily unavailable","type":"bariska_gateway_error","code":400}}'
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            ok = json.dumps({
                "id": "chatcmpl-ok",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "Recovered!"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 3},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(ok)))
            self.end_headers()
            self.wfile.write(ok)

    mock_srv, mock_url = _start_mock_server(_FlakyBariskaHandler)
    save_byom_config(
        BYOMConfig(
            enabled=True,
            providers=[
                BYOMProviderConfig(
                    id="Bariska",
                    name="Bariska",
                    dialect="openai-compatible",
                    base_url=mock_url,
                    api_key="test-key",
                    models=[BYOMModelConfig(id="deepseek-v4-1-flash-uncensored")],
                )
            ],
        ),
        tmp_path,
    )
    gw = create_byom_server(host="127.0.0.1", port=0, mitm_dir=tmp_path)
    threading.Thread(target=gw.serve_forever, daemon=True).start()
    gw_base = f"http://127.0.0.1:{gw.server_port}"
    try:
        st, out = _http_json(
            f"{gw_base}/v1beta/models/Bariska/deepseek-v4-1-flash-uncensored:generateContent",
            {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]},
        )
        assert st == 200
        assert attempts["n"] == 2
        assert out["candidates"][0]["content"]["parts"][0]["text"] == "Recovered!"
    finally:
        gw.shutdown()
        gw.server_close()
        mock_srv.shutdown()
        mock_srv.server_close()


def test_openai_chat_sanitizes_double_and_trailing_assistant_messages() -> None:
    from frostbyte.byom.translators.openai_chat import gemini_to_openai_chat

    prov = BYOMProviderConfig(id="Bariska", name="Bariska", dialect="openai-compatible", base_url="https://api.bariska.cloud/v1")
    mod = BYOMModelConfig(id="deepseek-v4-1-flash-uncensored")
    req = {
        "systemInstruction": {"parts": [{"text": "Be concise."}]},
        "contents": [
            {"role": "user", "parts": [{"text": "Explore project"}]},
            {"role": "model", "parts": [{"text": "Saya akan mulai orientasi."}]},
            {"role": "model", "parts": [{"text": "Langkah berikutnya..."}]},
        ],
    }
    out = gemini_to_openai_chat(req, provider=prov, model=mod, stream=True)
    roles = [m["role"] for m in out["messages"]]
    assert roles == ["system", "user", "assistant", "user"]
    assert "Saya akan mulai orientasi." in out["messages"][2]["content"]
    assert "Langkah berikutnya..." in out["messages"][2]["content"]
    assert out["messages"][3]["content"] == "Continue."


def test_openai_responses_preserves_multimodal_function_response_parts_and_snake_case() -> None:
    from frostbyte.byom.translators.openai_responses import gemini_to_openai_responses

    prov = BYOMProviderConfig(
        id="chatgpt",
        name="ChatGPT",
        dialect="openai-responses",
        auth_mode="chatgpt-codex",
        base_url="https://chatgpt.com/backend-api/codex",
    )
    mod = BYOMModelConfig(id="gpt-6-luna", reasoning=True)

    req = {
        "systemInstruction": {"parts": [{"text": "You are helpful."}]},
        "contents": [
            {"role": "user", "parts": [{"text": "Cari info Python 3.13"}]},
            {
                "role": "model",
                "parts": [
                    {"function_call": {"id": "call_abc123", "name": "search_web", "args": {"query": "Python 3.13"}}}
                ],
            },
            {
                "role": "user",
                "parts": [
                    {
                        "function_response": {
                            "id": "wrong_or_rewritten_id",
                            "name": "search_web",
                            "response": {},
                            "parts": [{"text": "Python 3.13 released with free-threaded mode and JIT."}],
                        }
                    }
                ],
            },
        ],
    }
    payload = gemini_to_openai_responses(req, provider=prov, model=mod, stream=True, codex_backend=True)
    items = payload["input"]
    fc_items = [it for it in items if it.get("type") == "function_call"]
    fco_items = [it for it in items if it.get("type") == "function_call_output"]
    assert len(fc_items) == 1
    assert len(fco_items) == 1
    assert fc_items[0]["call_id"] == fco_items[0]["call_id"] == "call_abc123"
    assert "free-threaded mode" in fco_items[0]["output"]


def test_all_dialects_preserve_diverse_tool_calls_and_schemas() -> None:
    import base64
    from frostbyte.byom.translators.anthropic import gemini_to_anthropic_messages
    from frostbyte.byom.translators.openai_chat import gemini_to_openai_chat
    from frostbyte.byom.translators.openai_responses import gemini_to_openai_responses

    b64_txt = base64.b64encode(b"line1: hello\nline2: world").decode("ascii")
    req = {
        "systemInstruction": {"parts": [{"text": "System prompt."}]},
        "tools": [
            {
                "functionDeclarations": [
                    {
                        "name": "call_mcp_tool",
                        "description": "Invoke MCP",
                        "parameters_json_schema": {
                            "type": "OBJECT",
                            "properties": {
                                "tags": {"type": "ARRAY", "nullable": True},
                                "Arguments": {"type": "OBJECT"},
                            },
                        },
                    }
                ]
            }
        ],
        "contents": [
            {"role": "user", "parts": [{"text": "Inspect repo and search"}]},
            {
                "role": "model",
                "parts": [
                    {"text": "", "functionCall": {"name": "read_file", "args": {"Path": "a.py"}}},
                    {"functionCall": {"name": "search_web", "args": {"query": "frostbyte"}}},
                ],
            },
            {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "id": "rewritten_1",
                            "name": "read_file",
                            "response": {},
                            "parts": [{"inlineData": {"mimeType": "text/plain", "data": b64_txt}}],
                        }
                    },
                    {
                        "functionResponse": {
                            "name": "search_web",
                            "response": {"summary": "FrostByte optimizes tokens."},
                        }
                    },
                ],
            },
        ],
    }

    # 1. OpenAI Responses (ChatGPT Codex)
    p_resp = BYOMProviderConfig(id="chatgpt", name="ChatGPT", dialect="openai-responses", auth_mode="chatgpt-codex", base_url="https://chatgpt.com/backend-api/codex")
    m_resp = BYOMModelConfig(id="gpt-6-luna", reasoning=True)
    r1 = gemini_to_openai_responses(req, provider=p_resp, model=m_resp, stream=True, codex_backend=True)
    r2 = gemini_to_openai_responses(req, provider=p_resp, model=m_resp, stream=True, codex_backend=True)
    assert r1 == r2  # Deterministic IDs for KV-cache stability
    r_fco = [it for it in r1["input"] if it.get("type") == "function_call_output"]
    assert len(r_fco) == 2
    assert "line1: hello" in r_fco[0]["output"]
    assert "FrostByte optimizes tokens." in r_fco[1]["output"]
    tags = r1["tools"][0]["parameters"]["properties"]["tags"]
    assert tags["anyOf"][0]["items"] == {"type": "string"}
    assert tags["anyOf"][1] == {"type": "null"}
    assert r1["tools"][0]["parameters"]["properties"]["Arguments"]["additionalProperties"] is True
    assert "properties" not in r1["tools"][0]["parameters"]["properties"]["Arguments"]

    # 2. OpenAI Chat Completions (DeepSeek / OpenRouter / Ollama)
    p_chat = BYOMProviderConfig(id="bariska", name="Bariska", dialect="openai-compatible", base_url="https://api.bariska.cloud/v1")
    m_chat = BYOMModelConfig(id="deepseek-v4")
    c1 = gemini_to_openai_chat(req, provider=p_chat, model=m_chat, stream=True)
    c2 = gemini_to_openai_chat(req, provider=p_chat, model=m_chat, stream=True)
    assert c1 == c2
    c_tools = [m for m in c1["messages"] if m.get("role") == "tool"]
    assert len(c_tools) == 2
    assert "line1: hello" in c_tools[0]["content"]
    assert "FrostByte optimizes tokens." in c_tools[1]["content"]

    # 3. Anthropic Messages
    p_anth = BYOMProviderConfig(id="anthropic", name="Anthropic", dialect="anthropic-messages", base_url="https://api.anthropic.com")
    m_anth = BYOMModelConfig(id="claude-sonnet-4")
    a1 = gemini_to_anthropic_messages(req, provider=p_anth, model=m_anth, stream=True)
    a2 = gemini_to_anthropic_messages(req, provider=p_anth, model=m_anth, stream=True)
    assert a1 == a2
    a_results = [b for m in a1["messages"] if m["role"] == "user" for b in m["content"] if b.get("type") == "tool_result"]
    assert len(a_results) == 2
    assert "line1: hello" in a_results[0]["content"]
    assert "FrostByte optimizes tokens." in a_results[1]["content"]


def test_all_dialects_handle_function_response_with_role_model() -> None:
    """Antigravity sometimes sends functionResponse parts inside role='model' turns (e.g. search_web)."""
    from frostbyte.byom.translators.anthropic import gemini_to_anthropic_messages
    from frostbyte.byom.translators.openai_chat import gemini_to_openai_chat
    from frostbyte.byom.translators.openai_responses import gemini_to_openai_responses

    req = {
        "systemInstruction": {"parts": [{"text": "Be concise."}]},
        "contents": [
            {"role": "user", "parts": [{"text": "Cari berita terbaru"}]},
            {
                "role": "model",
                "parts": [
                    {"functionCall": {"id": "call_web_1", "name": "search_web", "args": {"query": "berita terbaru"}}}
                ],
            },
            {
                "role": "model",
                "parts": [
                    {
                        "functionResponse": {
                            "id": "call_web_1",
                            "name": "search_web",
                            "response": {"summary": "Hasil pencarian web lengkap 5KB."},
                        }
                    }
                ],
            },
        ],
    }

    p_resp = BYOMProviderConfig(id="chatgpt", name="ChatGPT", dialect="openai-responses", auth_mode="chatgpt-codex", base_url="https://chatgpt.com/backend-api/codex")
    m_resp = BYOMModelConfig(id="gpt-6-luna", reasoning=True)
    r = gemini_to_openai_responses(req, provider=p_resp, model=m_resp, stream=True, codex_backend=True)
    r_fc = [it for it in r["input"] if it.get("type") == "function_call"]
    r_fco = [it for it in r["input"] if it.get("type") == "function_call_output"]
    assert len(r_fc) == 1 and len(r_fco) == 1
    assert r_fc[0]["call_id"] == r_fco[0]["call_id"] == "call_web_1"
    assert "Hasil pencarian web lengkap 5KB." in r_fco[0]["output"]

    p_chat = BYOMProviderConfig(id="bariska", name="Bariska", dialect="openai-compatible", base_url="https://api.bariska.cloud/v1")
    m_chat = BYOMModelConfig(id="deepseek-v4")
    c = gemini_to_openai_chat(req, provider=p_chat, model=m_chat, stream=True)
    c_tools = [m for m in c["messages"] if m.get("role") == "tool"]
    assert len(c_tools) == 1
    assert c_tools[0]["tool_call_id"] == "call_web_1"
    assert "Hasil pencarian web lengkap 5KB." in c_tools[0]["content"]

    p_anth = BYOMProviderConfig(id="anthropic", name="Anthropic", dialect="anthropic-messages", base_url="https://api.anthropic.com")
    m_anth = BYOMModelConfig(id="claude-sonnet-4")
    a = gemini_to_anthropic_messages(req, provider=p_anth, model=m_anth, stream=True)
    a_results = [b for m in a["messages"] if m["role"] == "user" for b in m["content"] if b.get("type") == "tool_result"]
    assert len(a_results) == 1
    assert a_results[0]["tool_use_id"] == "call_web_1"
    assert "Hasil pencarian web lengkap 5KB." in a_results[0]["content"]


def test_chatgpt_quota_parsing_headers_and_catalog_injection(tmp_path: Path) -> None:
    from frostbyte.byom.chatgpt_auth import (
        ChatGPTAuthManager,
        parse_chatgpt_quota,
        parse_codex_quota_headers,
    )

    sample = {
        "email": "user@example.com",
        "plan_type": "team",
        "rate_limit": {
            "allowed": True,
            "limit_reached": False,
            "primary_window": {
                "used_percent": 4,
                "limit_window_seconds": 18000,
                "reset_after_seconds": 12789,
                "reset_at": 1798149152,
            },
            "secondary_window": {
                "used_percent": 33,
                "limit_window_seconds": 604800,
                "reset_after_seconds": 290833,
                "reset_at": 1798427195,
            },
        },
        "credits": {"has_credits": False, "unlimited": False, "balance": None},
    }
    q = parse_chatgpt_quota(sample, now_ts=1798136363)
    assert q["plan_type"] == "team"
    assert q["primary"]["label"] == "5-Hour"
    assert q["primary"]["remaining_percent"] == 96.0
    assert q["primary"]["remaining_fraction"] == 0.96
    assert q["primary"]["reset_time_iso"].endswith("Z")
    assert q["secondary"]["label"] == "Weekly"
    assert q["secondary"]["remaining_percent"] == 67.0
    assert q["secondary"]["remaining_fraction"] == 0.67

    # Header-based live update merges cleanly
    hdrs = {
        "X-Codex-Primary-Used-Percent": "12",
        "X-Codex-Primary-Window-Minutes": "300",
        "X-Codex-Primary-Reset-After-Seconds": "10000",
    }
    merged = parse_codex_quota_headers(hdrs, existing=q, now_ts=1798137000)
    assert merged is not None
    assert merged["source"] == "codex-headers"
    assert merged["primary"]["remaining_percent"] == 88.0
    assert merged["secondary"]["remaining_percent"] == 67.0

    # Cache roundtrip
    mgr = ChatGPTAuthManager(tmp_path)
    mgr.save_cached_quota(merged)
    loaded = mgr.load_cached_quota()
    assert loaded is not None
    assert loaded["primary"]["remaining_percent"] == 88.0

    # Catalog injects tightest remainingFraction + resetTime only for ChatGPT provider
    cfg = BYOMConfig(
        enabled=True,
        providers=[
            BYOMProviderConfig(
                id="chatgpt",
                name="ChatGPT",
                dialect="openai-responses",
                auth_mode="chatgpt-codex",
                base_url="https://chatgpt.com/backend-api/codex",
                models=[BYOMModelConfig(id="gpt-6-luna", reasoning=False)],
            ),
            BYOMProviderConfig(
                id="bariska",
                name="Bariska",
                dialect="openai-compatible",
                base_url="https://api.bariska.cloud/v1",
                models=[BYOMModelConfig(id="deepseek-v4", reasoning=False)],
            ),
        ],
    )
    doc: dict = {"models": {}}
    n = inject_byom_models_into_catalog(doc, cfg, chatgpt_quota=merged)
    assert n == 2
    cgpt_entry = doc["models"]["byom/gpt-6-luna"]
    bariska_entry = doc["models"]["byom/deepseek-v4"]
    assert cgpt_entry["quotaInfo"]["remainingFraction"] == 0.67
    assert cgpt_entry["quotaInfo"]["resetTime"] == merged["secondary"]["reset_time_iso"]
    assert bariska_entry["quotaInfo"] == {"remainingFraction": 1.0}


def test_nested_freeform_object_schema_preserves_additional_properties() -> None:
    """Free-form nested objects like call_mcp_tool.Arguments must allow arbitrary keys, not properties:{}."""
    from frostbyte.byom.translators import normalize_json_schema
    from frostbyte.byom.translators.openai_responses import gemini_to_openai_responses

    raw_mcp_schema = {
        "type": "OBJECT",
        "properties": {
            "Arguments": {"type": "OBJECT", "description": "Arguments to pass to the tool."},
            "ServerName": {"type": "STRING"},
            "ToolName": {"type": "STRING"},
            "NestedEmpty": {"type": "OBJECT", "properties": {}},
        },
        "required": ["ServerName", "ToolName", "Arguments"],
    }
    norm = normalize_json_schema(raw_mcp_schema)
    assert norm["type"] == "object"
    assert "properties" in norm
    # Nested free-form objects must NOT get locked to empty properties:{}
    assert "properties" not in norm["properties"]["Arguments"]
    assert norm["properties"]["Arguments"]["additionalProperties"] is True
    assert "properties" not in norm["properties"]["NestedEmpty"]
    assert norm["properties"]["NestedEmpty"]["additionalProperties"] is True

    # Top-level empty object (zero-arg tool) still keeps properties:{}
    zero_arg = normalize_json_schema({"type": "OBJECT"})
    assert zero_arg == {"type": "object", "properties": {}}

    # OpenAI Responses tool declarations must set strict=False so free-form objects work
    provider = BYOMProviderConfig(
        id="chatgpt",
        name="ChatGPT",
        dialect="openai-responses",
        auth_mode="chatgpt-codex",
        base_url="https://chatgpt.com/backend-api/codex",
    )
    model = BYOMModelConfig(id="gpt-6.1-sol", reasoning=True)
    req = gemini_to_openai_responses(
        {
            "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
            "tools": [{"functionDeclarations": [{"name": "call_mcp_tool", "description": "mcp", "parameters": raw_mcp_schema}]}],
        },
        provider=provider,
        model=model,
        stream=True,
        codex_backend=True,
    )
    assert req["tools"][0]["strict"] is False
    assert req["tools"][0]["parameters"]["properties"]["Arguments"]["additionalProperties"] is True
    assert "properties" not in req["tools"][0]["parameters"]["properties"]["Arguments"]


def test_mitm_and_gateway_byom_native_max_token_limit_override(tmp_path: Path) -> None:
    """MITM fetchAvailableModels and BYOM /v1beta/models both honor Native Max Token Limit."""
    from frostbyte.byom.catalog import CASCADE_CHECKPOINTER_KEY
    from frostbyte.generation_shaper import save_shaping_config
    from frostbyte.mitm_pipeline import MitmPipeline

    cfg = BYOMConfig(
        enabled=True,
        providers=[
            BYOMProviderConfig(
                id="chatgpt",
                name="ChatGPT",
                dialect="openai-responses",
                base_url="https://chatgpt.com/backend-api/codex",
                auth_mode="chatgpt-codex",
                models=[
                    BYOMModelConfig(
                        id="gpt-6.2-sol",
                        alias="sol",
                        reasoning=True,
                        thinking_efforts=["low", "high"],
                        default_thinking_level="high",
                        context_window=500000,
                        max_tokens=65536,
                    )
                ],
            )
        ],
    )
    save_byom_config(cfg, tmp_path)
    save_shaping_config(
        tmp_path,
        {
            "compactor_priority": "native_only",
            "native_checkpoint_max_tokens": 120000,
            "native_checkpoint_token_threshold": 88000,
            "native_checkpoint_model": "MODEL_GOOGLE_GEMINI_3_5_FLASH_LITE",
            "native_checkpoint_strip_snapshots": True,
        },
    )

    pipe = MitmPipeline(mitm_dir=tmp_path)
    req_out = asyncio.run(
        pipe.process_request(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:fetchAvailableModels",
            method="POST",
            raw_text="{}",
        )
    )
    upstream_catalog = {
        "models": {
            "gemini-4-neon": {
                "model": "MODEL_PLACEHOLDER_M1",
                "displayName": "Gemini 4 Neon",
                "maxTokens": 1048576,
                "modelExperiments": {
                    "experiments": {
                        CASCADE_CHECKPOINTER_KEY: {
                            "stringValue": json.dumps(
                                {
                                    "enabled": True,
                                    "strategy": "CHECKPOINT_STRATEGY_SAME_MODEL",
                                    "max_token_limit": "256000",
                                    "token_threshold": "192000",
                                    "include_artifact_snapshots": True,
                                }
                            )
                        }
                    }
                },
            }
        },
        "groupedModels": {"gemini-4": {"displayName": "Gemini 4"}},
    }
    resp_out = pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:fetchAvailableModels",
        method="POST",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_text=json.dumps(upstream_catalog),
        metadata=req_out.metadata,
    )
    assert resp_out.rewritten_text is not None
    mutated = json.loads(resp_out.rewritten_text)
    byom_entry = mutated["models"]["byom/sol-high"]
    assert byom_entry["maxTokens"] == 120000 + 65536
    byom_cp = json.loads(
        byom_entry["modelExperiments"]["experiments"][CASCADE_CHECKPOINTER_KEY]["stringValue"]
    )
    assert byom_cp["enabled"] is True
    assert byom_cp["max_token_limit"] == "120000"
    assert byom_cp["token_threshold"] == "88000"
    assert byom_cp["strategy"] == "CHECKPOINT_STRATEGY_CHECKPOINT_MODEL"
    assert byom_cp["checkpoint_model"] == "MODEL_GOOGLE_GEMINI_3_5_FLASH_LITE"
    assert byom_cp["use_last_planner_model"] is False
    assert byom_cp["include_artifact_snapshots"] is False

    # Disabling native compactor (frostbyte_only) must not override BYOM context window
    save_shaping_config(tmp_path, {"compactor_priority": "frostbyte_only"})
    req_off = asyncio.run(
        pipe.process_request(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:fetchAvailableModels",
            method="POST",
            raw_text="{}",
        )
    )
    resp_off = pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:fetchAvailableModels",
        method="POST",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_text=json.dumps(upstream_catalog),
        metadata=req_off.metadata,
    )
    mutated_off = json.loads(resp_off.rewritten_text)
    assert mutated_off["models"]["byom/sol-high"]["maxTokens"] == 500000 + 65536
    byom_cp_off = json.loads(
        mutated_off["models"]["byom/sol-high"]["modelExperiments"]["experiments"][CASCADE_CHECKPOINTER_KEY]["stringValue"]
    )
    assert byom_cp_off["max_token_limit"] == "500000"

    # BYOM Gateway /v1beta/models reflects Native Max Token Limit live from shaping_config.json
    save_shaping_config(tmp_path, {"compactor_priority": "native_only", "native_checkpoint_max_tokens": 120000})
    gw = create_byom_server(host="127.0.0.1", port=0, mitm_dir=tmp_path)
    threading.Thread(target=gw.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{gw.server_port}/v1beta/models"
        st, body = _http_json(url)
        assert st == 200
        assert body["models"][0]["inputTokenLimit"] == 120000

        save_shaping_config(tmp_path, {"native_checkpoint_max_tokens": 0})
        st_def, body_def = _http_json(url)
        assert st_def == 200
        assert body_def["models"][0]["inputTokenLimit"] == 500000

        save_shaping_config(tmp_path, {"compactor_priority": "off", "native_checkpoint_max_tokens": 120000})
        st_off, body_off = _http_json(url)
        assert st_off == 200
        assert body_off["models"][0]["inputTokenLimit"] == 500000
    finally:
        gw.shutdown()
        gw.server_close()










