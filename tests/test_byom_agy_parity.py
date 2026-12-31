"""Regression & parity tests for agy-byom core features adopted safely in FrostByte BYOM."""

from __future__ import annotations

import asyncio
import io
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from frostbyte.byom import PLACEHOLDER_THOUGHT_SIGNATURE
from frostbyte.byom.catalog import (
    CASCADE_CHECKPOINTER_KEY,
    inject_byom_models_into_catalog,
    inject_orchestrator_roles,
    resolve_model_icon_slug,
)
from frostbyte.byom.config import (
    BYOMConfig,
    BYOMModelConfig,
    BYOMProviderConfig,
    BYOMRoutingConfig,
    MASKED_SECRET,
    PROVIDER_PRESETS,
    load_byom_config,
    save_byom_config,
    validate_proxy_url,
)
from frostbyte.byom.gateway import _build_upstream_request, create_byom_server
from frostbyte.byom.ide_sync import _strip_jsonc, apply_sync, remove_sync
from frostbyte.byom.replay_cache import ReplayCache
from frostbyte.byom.router import (
    CircuitBreaker,
    ERR_BAD_REQUEST,
    ERR_CONTEXT,
    ERR_MODERATION,
    ERR_QUOTA,
    ModelRouter,
    classify_upstream_error,
    detect_subagent_mode,
    is_breaker_neutral_error,
    should_fallback_status,
)
from frostbyte.byom.translators.anthropic import (
    anthropic_to_gemini_unary,
    gemini_to_anthropic_messages,
)
from frostbyte.byom.translators.openai_chat import openai_chat_to_gemini_unary
from frostbyte.byom.translators.openai_responses import (
    gemini_to_openai_responses,
    openai_responses_to_gemini_unary,
    uses_developer_prefix,
)
from frostbyte.byom.translators.tool_args import ToolResponseContext, normalize_outgoing_tool_call
from frostbyte.byom.transport import _is_loopback_target, open_provider_request


def _post_json(url: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_mitm_pipeline_sanitizes_synthetic_thought_signature_on_generate_and_count_tokens(tmp_path: Path) -> None:
    from frostbyte.mitm_pipeline import MitmPipeline

    pipe = MitmPipeline(mitm_dir=tmp_path)

    # 1. :generateContent strips legacy synthetic BYOM thoughtSignature, preserves genuine Google sig.
    gen_body = {
        "request": {
            "contents": [
                {"role": "user", "parts": [{"text": "hello"}]},
                {
                    "role": "model",
                    "parts": [
                        {"text": "thought", "thought": True, "thoughtSignature": "agy-anthropic-sig-v1:abc"},
                        {"functionCall": {"name": "read_file", "args": {"path": "a.py"}}, "thoughtSignature": "fb-byom-sig-v1:xyz"},
                        {"text": "genuine", "thoughtSignature": "real_google_sig_12345"},
                    ],
                },
            ]
        }
    }
    outcome = asyncio.run(
        pipe.process_request(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:generateContent",
            method="POST",
            headers={"content-type": "application/json"},
            raw_text=json.dumps(gen_body),
        )
    )
    assert outcome.rewritten_text is not None
    out_doc = json.loads(outcome.rewritten_text)
    parts = out_doc["request"]["contents"][1]["parts"]
    assert "thoughtSignature" not in parts[0]
    assert parts[1]["thoughtSignature"] == PLACEHOLDER_THOUGHT_SIGNATURE
    assert parts[2]["thoughtSignature"] == "real_google_sig_12345"

    # 2. :countTokens also strips legacy synthetic signature fail-open.
    ct_body = {
        "request": {
            "contents": [
                {"role": "model", "parts": [{"text": "t", "thoughtSignature": "agy-openai-reasoning-v1:old"}]}
            ]
        }
    }
    ct_out = asyncio.run(
        pipe.process_request(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:countTokens",
            method="POST",
            headers={"content-type": "application/json"},
            raw_text=json.dumps(ct_body),
        )
    )
    assert ct_out.rewritten_text is not None
    assert "thoughtSignature" not in json.loads(ct_out.rewritten_text)["request"]["contents"][0]["parts"][0]


def test_catalog_aicode_nested_experiment_config_icons_and_checkpointer() -> None:
    cfg = BYOMConfig(
        enabled=True,
        unlock_orchestrator=True,
        providers=[
            BYOMProviderConfig(
                id="openrouter",
                name="OpenRouter",
                dialect="openai-compatible",
                base_url="https://openrouter.ai/api/v1",
                models=[
                    BYOMModelConfig(id="deepseek/deepseek-r1", alias="ds-r1", context_window=200000, max_tokens=16384),
                    BYOMModelConfig(id="anthropic/claude-sonnet-4.5", alias="claude-45", context_window=200000),
                    BYOMModelConfig(id="openai/gpt-5.4", alias="gpt-54", context_window=200000),
                ],
            )
        ],
    )
    assert resolve_model_icon_slug(cfg.providers[0], cfg.providers[0].models[0]) == "deepseek"
    assert resolve_model_icon_slug(cfg.providers[0], cfg.providers[0].models[1]) == "anthropic"
    assert resolve_model_icon_slug(cfg.providers[0], cfg.providers[0].models[2]) == "openai"

    # Catalog injection aligns checkpointer with FrostByte's native_checkpoint_max_tokens=140000.
    cat_doc: dict[str, Any] = {"models": {}}
    injected = inject_byom_models_into_catalog(cat_doc, cfg, native_checkpoint_max_tokens=140000)
    assert injected >= 3
    ds_entry = cat_doc["models"]["byom/ds-r1"]
    assert ds_entry["iconDetails"]["uri"].startswith("data:image/svg+xml;base64,")
    assert ds_entry["maxTokens"] == 140000 + 40000
    cp_json = ds_entry["modelExperiments"]["experiments"][CASCADE_CHECKPOINTER_KEY]["stringValue"]
    cp_cfg = json.loads(cp_json)
    assert cp_cfg["enabled"] is True
    assert cp_cfg["strategy"] == "CHECKPOINT_STRATEGY_SAME_MODEL"
    assert cp_cfg["is_sync"] is True
    assert cp_cfg["max_token_limit"] == "140000"
    assert cp_cfg["token_threshold"] == "105000"
    assert cp_cfg["use_model_reported_token_count"] is True

    # AICode /v1alpha:fetchConfig nests flags under experimentConfig.experimentFlags.
    aicode_doc: dict[str, Any] = {"experimentConfig": {"experimentFlags": []}}
    assert inject_orchestrator_roles(aicode_doc, cfg) is True
    flags = aicode_doc["experimentConfig"]["experimentFlags"]
    role_flag = next(f for f in flags if f["name"] == "orchestrator-model-roles")
    roles = json.loads(role_flag["stringValue"])
    assert "byom/ds-r1" in roles["orchestrators"]
    assert "byom/claude-45" in roles["executors"]


def test_catalog_byom_native_max_token_limit_override_and_schema_parity() -> None:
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
                    BYOMModelConfig(id="gpt-6.2-sol", alias="sol", context_window=500000, max_tokens=65536),
                    BYOMModelConfig(id="small-128k", alias="small", context_window=131072, max_tokens=16384),
                ],
            )
        ],
    )

    # 1. Active Native Max Token Limit (< context_window) + threshold + model + strip_snapshots
    doc_override: dict[str, Any] = {
        "models": {
            "gemini-4-neon": {
                "model": "MODEL_PLACEHOLDER_M1",
                "modelExperiments": {
                    "experiments": {
                        CASCADE_CHECKPOINTER_KEY: {
                            "stringValue": json.dumps({"enabled": True, "max_token_limit": "256000"})
                        }
                    }
                },
            }
        }
    }
    inject_byom_models_into_catalog(
        doc_override,
        cfg,
        native_checkpoint_max_tokens=120000,
        native_checkpoint_token_threshold=80000,
        native_checkpoint_model="MODEL_GOOGLE_GEMINI_3_5_FLASH_LITE",
        native_checkpoint_strip_snapshots=True,
    )
    sol_entry = doc_override["models"]["byom/sol"]
    assert sol_entry["maxTokens"] == 120000 + 65536
    sol_cp = json.loads(
        sol_entry["modelExperiments"]["experiments"][CASCADE_CHECKPOINTER_KEY]["stringValue"]
    )
    assert sol_cp["enabled"] is True
    assert sol_cp["max_token_limit"] == "120000"
    assert sol_cp["token_threshold"] == "80000"
    assert sol_cp["strategy"] == "CHECKPOINT_STRATEGY_CHECKPOINT_MODEL"
    assert sol_cp["checkpoint_model"] == "MODEL_GOOGLE_GEMINI_3_5_FLASH_LITE"
    assert sol_cp["use_last_planner_model"] is False
    assert sol_cp["max_output_tokens"] == "8192"
    assert sol_cp["include_artifact_snapshots"] is False
    assert sol_cp["include_running_task_snapshots"] is False
    assert sol_cp["include_subagent_snapshots"] is False

    # 2. Native Max Token Limit = 0 (IDE default) preserves full model context_window
    doc_default: dict[str, Any] = {"models": {}}
    inject_byom_models_into_catalog(doc_default, cfg, native_checkpoint_max_tokens=0)
    assert doc_default["models"]["byom/sol"]["maxTokens"] == 500000 + 65536
    sol_def_cp = json.loads(
        doc_default["models"]["byom/sol"]["modelExperiments"]["experiments"][CASCADE_CHECKPOINTER_KEY]["stringValue"]
    )
    assert sol_def_cp["max_token_limit"] == "500000"
    assert sol_def_cp["strategy"] == "CHECKPOINT_STRATEGY_SAME_MODEL"
    assert sol_def_cp["use_last_planner_model"] is True

    # 3. Native Max Token Limit > model.context_window never exceeds model's real context_window
    doc_high: dict[str, Any] = {"models": {}}
    inject_byom_models_into_catalog(doc_high, cfg, native_checkpoint_max_tokens=512000)
    small_entry = doc_high["models"]["byom/small"]
    assert small_entry["maxTokens"] == 131072 + 40000
    small_cp = json.loads(
        small_entry["modelExperiments"]["experiments"][CASCADE_CHECKPOINTER_KEY]["stringValue"]
    )
    assert small_cp["max_token_limit"] == "131072"

    # 4. Wrapper field mirrors live native server format if server ever switches to jsonValue
    doc_jsonval: dict[str, Any] = {
        "models": {
            "native-x": {
                "model": "MODEL_PLACEHOLDER_M2",
                "modelExperiments": {
                    "experiments": {
                        CASCADE_CHECKPOINTER_KEY: {
                            "jsonValue": json.dumps({"enabled": True, "max_token_limit": "256000"})
                        }
                    }
                },
            }
        }
    }
    inject_byom_models_into_catalog(doc_jsonval, cfg, native_checkpoint_max_tokens=120000)
    assert "jsonValue" in doc_jsonval["models"]["byom/sol"]["modelExperiments"]["experiments"][CASCADE_CHECKPOINTER_KEY]


def test_subagent_detection_tier_routing_compaction_effort_and_orchestrator_placeholder() -> None:
    assert detect_subagent_mode({
        "systemInstruction": {"parts": [{"text": "You are a browser subagent controlling Chrome."}]},
        "contents": [{"role": "user", "parts": [{"text": "open page"}]}],
    }) == "browser"
    assert detect_subagent_mode({
        "systemInstruction": {"parts": [{"text": "You are a research subagent."}]},
        "contents": [{"role": "user", "parts": [{"text": "scan files"}]}],
    }) == "research"
    assert detect_subagent_mode({
        "systemInstruction": {"parts": [{"text": "<swarm_worker>You have just started. You are @worker1"}]},
        "contents": [{"role": "user", "parts": [{"text": "task"}]}],
    }) == "swarm"
    assert detect_subagent_mode({
        "systemInstruction": {"parts": [{"text": "You are Antigravity, an AI coding assistant. Avoid calling browser subagent unless needed."}]},
        "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
    }) == ""

    cfg = BYOMConfig(
        enabled=True,
        providers=[
            BYOMProviderConfig(
                id="local",
                name="Local",
                dialect="openai-compatible",
                base_url="http://127.0.0.1:11434/v1",
                models=[
                    BYOMModelConfig(id="big-pro", alias="big", reasoning=True, compaction_effort="minimal", roles=["orchestrator"]),
                    BYOMModelConfig(id="fast-mini", alias="fast", roles=["executor"]),
                ],
            )
        ],
        routing=BYOMRoutingConfig(
            default_model="local/big-pro",
            tier_map={"flash": "local/fast-mini", "pro": "local/big-pro"},
            subagent_routing_enabled=True,
            subagent_routes={"research": "local/fast-mini@low"},
        ),
    )
    router = ModelRouter(cfg)
    req = {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]}

    # Tier routing via Gemini family name
    t_flash = router.plan_targets("gemini-2.5-flash", req)
    assert t_flash[0].ref == "local/fast-mini"
    assert t_flash[0].reason == "tier_route"

    # Orchestrator placeholder
    t_orch = router.plan_targets("gemini-pro-orchestrator", req)
    assert t_orch[0].ref == "local/big-pro"
    assert t_orch[0].reason == "orchestrator_placeholder"

    # Default model fallback for unknown model
    t_def = router.plan_targets("unknown-model", req)
    assert t_def[0].ref == "local/big-pro"
    assert t_def[0].reason == "default_route"

    # Compaction effort decoupling
    t_comp = router.plan_targets("local/big-pro@high", req, is_compaction=True)
    assert t_comp[0].effort == "minimal"
    assert t_comp[0].skip_cache is True

    # Subagent override
    t_sub = router.plan_targets("local/big-pro", req, subagent_mode="research")
    assert t_sub[0].ref == "local/fast-mini"
    assert t_sub[0].effort == "low"
    assert t_sub[0].reason == "subagent:research"


def test_error_classification_and_smart_gateway_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert classify_upstream_error(400, '{"error":{"message":"context_length_exceeded"}}') == ERR_CONTEXT
    assert classify_upstream_error(400, '{"error":{"message":"flagged by the safety content_policy_violation"}}') == ERR_MODERATION
    assert is_breaker_neutral_error(ERR_MODERATION) is True
    assert classify_upstream_error(429, "rate_limit") == ERR_QUOTA
    assert classify_upstream_error(400, "invalid schema") == ERR_BAD_REQUEST
    assert should_fallback_status(400, ["4xx"]) is True
    assert should_fallback_status(418, ["any"]) is True
    assert should_fallback_status(499, ["any"]) is False

    # Context overflow skips equal/smaller context_window and falls back to strictly larger model.
    called_models: list[str] = []

    class FakeOK(io.BytesIO):
        headers = {"Content-Type": "application/json"}

    def fake_open(req: urllib.request.Request, *, timeout: float) -> Any:
        body = json.loads(req.data.decode("utf-8"))
        m = body["model"]
        called_models.append(m)
        if m == "small-32k":
            err_fp = io.BytesIO(b'{"error":{"message":"maximum context length exceeded"}}')
            raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, err_fp)
        return FakeOK(json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": f"ok from {m}"}}]
        }).encode("utf-8"))

    monkeypatch.setattr("frostbyte.byom.gateway.open_provider_request", fake_open)
    cfg = BYOMConfig(
        enabled=True,
        providers=[
            BYOMProviderConfig(
                id="p",
                name="P",
                dialect="openai-compatible",
                base_url="http://127.0.0.1:11434/v1",
                models=[
                    BYOMModelConfig(id="small-32k", context_window=32768),
                    BYOMModelConfig(id="also-32k", context_window=32768),
                    BYOMModelConfig(id="large-200k", context_window=200000),
                ],
            )
        ],
        routing=BYOMRoutingConfig(fallback_order=["p/also-32k", "p/large-200k"]),
    )
    save_byom_config(cfg, tmp_path)
    gw = create_byom_server(host="127.0.0.1", port=0, mitm_dir=tmp_path)
    threading.Thread(target=gw.serve_forever, daemon=True).start()
    try:
        st, out = _post_json(
            f"http://127.0.0.1:{gw.server_port}/v1beta/models/p/small-32k:generateContent",
            {"contents": [{"role": "user", "parts": [{"text": "huge prompt"}]}]},
        )
        assert st == 200
        assert out["candidates"][0]["content"]["parts"][0]["text"] == "ok from large-200k"
        assert called_models == ["small-32k", "large-200k"]
    finally:
        gw.shutdown()
        gw.server_close()


def test_tool_args_normalization_across_translators() -> None:
    gemini_req = {
        "systemInstruction": {"parts": [{"text": "Artifact Directory Path: C:\\Users\\dev\\.gemini\\brain\\conv1\n"}]},
        "tools": [
            {
                "functionDeclarations": [
                    {
                        "name": "write_file",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "Path": {"type": "string"},
                                "Content": {"type": "string"},
                                "ArtifactMetadata": {"type": "object", "properties": {"Summary": {"type": "string"}}},
                            },
                        },
                    },
                    {
                        "name": "call_mcp_tool",
                        "parameters": {
                            "type": "object",
                            "properties": {"ServerName": {"type": "string"}, "ToolName": {"type": "string"}},
                        },
                    },
                ]
            }
        ],
        "contents": [{"role": "user", "parts": [{"text": "write code"}]}],
    }
    ctx = ToolResponseContext.from_gemini_request(gemini_req)
    assert ctx.artifact_dir == "C:/Users/dev/.gemini/brain/conv1"

    # 1. Coerces call_mcp_tool.Arguments JSON string -> dict
    mcp_repaired = normalize_outgoing_tool_call(
        "call_mcp_tool",
        {"ServerName": "frostbyte", "ToolName": "fb_map", "Arguments": '{"root": "src"}'},
        ctx,
    )
    assert mcp_repaired["Arguments"] == {"root": "src"}

    # 2. Strips misplaced ArtifactMetadata for workspace file, keeps it for artifact dir file
    ws_args = normalize_outgoing_tool_call(
        "write_file",
        {
            "Path": "D:/project/app.py",
            "Content": '{"keep": "as string"}',
            "ArtifactMetadata": '{"Summary": "oops"}',
        },
        ctx,
    )
    assert "ArtifactMetadata" not in ws_args
    assert ws_args["Content"] == '{"keep": "as string"}'  # explicit string parameter untouched

    art_args = normalize_outgoing_tool_call(
        "write_file",
        {
            "Path": "C:/Users/dev/.gemini/brain/conv1/plan.md",
            "Content": "# Plan",
            "ArtifactMetadata": '{"Summary": "valid"}',
        },
        ctx,
    )
    assert art_args["ArtifactMetadata"] == {"Summary": "valid"}

    # 3. Wired into OpenAI Chat, Anthropic, and OpenAI Responses unary translators
    chat_out, _ = openai_chat_to_gemini_unary(
        {
            "choices": [{
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "tool_calls": [{
                        "id": "c1",
                        "type": "function",
                        "function": {
                            "name": "call_mcp_tool",
                            "arguments": json.dumps({"ServerName": "fb", "ToolName": "x", "Arguments": '{"a":1}'}),
                        },
                    }],
                },
            }]
        },
        tool_ctx=ctx,
    )
    assert chat_out["candidates"][0]["content"]["parts"][0]["functionCall"]["args"]["Arguments"] == {"a": 1}

    anth_out, _ = anthropic_to_gemini_unary(
        {
            "stop_reason": "tool_use",
            "content": [{
                "type": "tool_use",
                "id": "t1",
                "name": "call_mcp_tool",
                "input": {"ServerName": "fb", "ToolName": "x", "Arguments": '{"b":2}'},
            }],
        },
        tool_ctx=ctx,
    )
    assert anth_out["candidates"][0]["content"]["parts"][0]["functionCall"]["args"]["Arguments"] == {"b": 2}


def test_openai_responses_developer_prefix_none_effort_and_optin_encrypted_reasoning() -> None:
    assert uses_developer_prefix("gpt-6.2") is True
    assert uses_developer_prefix("openai/gpt-6.5-codex") is True
    assert uses_developer_prefix("gpt-5.4") is False
    assert uses_developer_prefix("gpt-6.1-preview") is False

    prov = BYOMProviderConfig(
        id="chatgpt",
        name="ChatGPT",
        dialect="openai-responses",
        base_url="https://chatgpt.com/backend-api/codex",
        auth_mode="chatgpt-codex",
    )
    model_62 = BYOMModelConfig(id="gpt-6.2-codex", reasoning=True, preserve_reasoning=True)
    req = {
        "systemInstruction": {"parts": [{"text": "System policy."}]},
        "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
    }

    # GPT-6.2+ Codex uses leading developer input message + clamps "none" effort to "low" + requests encrypted_content when preserve_reasoning=True.
    payload_codex = gemini_to_openai_responses(
        req, provider=prov, model=model_62, stream=True, effort="none", codex_backend=True
    )
    assert payload_codex["input"][0]["role"] == "developer"
    assert payload_codex["input"][0]["content"][0]["text"] == "System policy."
    assert payload_codex["reasoning"]["effort"] == "low"
    assert payload_codex["include"] == ["reasoning.encrypted_content"]

    # Non-Codex official OpenAI Responses preserves explicit "none" effort and omits encrypted_content when preserve_reasoning=False.
    model_std = BYOMModelConfig(id="gpt-5.4", reasoning=True, preserve_reasoning=False)
    payload_std = gemini_to_openai_responses(
        req, provider=prov, model=model_std, stream=False, effort="none", codex_backend=False
    )
    assert payload_std["reasoning"]["effort"] == "none"
    assert "include" not in payload_std

    # Encrypted reasoning round-trip via ReplayCache when preserve_reasoning=True.
    rc = ReplayCache()
    openai_responses_to_gemini_unary(
        {
            "status": "completed",
            "output": [
                {"type": "reasoning", "encrypted_content": "enc_blob_99", "summary": [{"type": "summary_text", "text": "step 1"}]},
                {"type": "function_call", "call_id": "call_r1", "name": "read_file", "arguments": '{"path":"x.py"}'},
            ],
        },
        replay_cache=rc,
    )
    followup = {
        "contents": [
            {"role": "user", "parts": [{"text": "read x"}]},
            {"role": "model", "parts": [{"functionCall": {"id": "call_r1", "name": "read_file", "args": {"path": "x.py"}}}]},
            {"role": "user", "parts": [{"functionResponse": {"id": "call_r1", "name": "read_file", "response": {"out": "ok"}}}]},
        ]
    }
    p_replay = gemini_to_openai_responses(
        followup, provider=prov, model=model_62, stream=True, replay_cache=rc, codex_backend=True
    )
    assert any(it.get("type") == "reasoning" and it.get("encrypted_content") == "enc_blob_99" for it in p_replay["input"])


def test_anthropic_strict_adjacency_and_model_system_prompt() -> None:
    prov = BYOMProviderConfig(
        id="anthropic", name="Anthropic", dialect="anthropic-messages", base_url="https://api.anthropic.com"
    )
    model = BYOMModelConfig(id="claude-sonnet-4-5", system_prompt="Always be terse.")
    # Non-adjacent tool_use (turn 1) and tool_result (turn 5) MUST both degrade to text.
    req = {
        "systemInstruction": {"parts": [{"text": "IDE base."}]},
        "contents": [
            {"role": "user", "parts": [{"text": "step 1"}]},
            {"role": "model", "parts": [{"functionCall": {"id": "orphan_1", "name": "ls", "args": {}}}]},
            {"role": "user", "parts": [{"text": "interrupted"}]},
            {"role": "model", "parts": [{"text": "ok"}]},
            {
                "role": "user",
                "parts": [
                    {"text": "extra text first"},
                    {"functionResponse": {"id": "orphan_1", "name": "ls", "response": {"out": "late"}}},
                ],
            },
        ],
    }
    out = gemini_to_anthropic_messages(req, provider=prov, model=model, stream=False)
    assert len(out["system"]) == 2
    assert out["system"][1]["text"] == "Always be terse."
    for msg in out["messages"]:
        for blk in msg["content"]:
            assert blk["type"] not in {"tool_use", "tool_result"}


def test_transport_proxy_loopback_bypass_and_config_presets() -> None:
    assert "vllm" in PROVIDER_PRESETS
    assert "xai" in PROVIDER_PRESETS
    assert "mistral" in PROVIDER_PRESETS
    assert validate_proxy_url("http://user:pass@proxy.example.com:8080") == "http://user:pass@proxy.example.com:8080"
    with pytest.raises(ValueError):
        validate_proxy_url("http://169.254.169.254:8080")

    assert _is_loopback_target("http://127.0.0.1:11434/v1/chat/completions") is True
    assert _is_loopback_target("http://localhost:1234/v1/models") is True
    assert _is_loopback_target("https://api.openai.com/v1/responses") is False

    cfg = BYOMConfig(proxy_url="http://alice:secret@proxy.example.com:3128")
    masked = cfg.to_dict(mask_secrets=True)
    assert MASKED_SECRET in masked["proxy_url"]
    assert "secret" not in masked["proxy_url"]


def test_ide_sync_noop_reports_settings_changed_false(tmp_path: Path) -> None:
    ide_settings = tmp_path / "Antigravity IDE" / "User" / "settings.json"
    ide_settings.parent.mkdir(parents=True)
    ide_settings.write_text('{\n  // keep me\n  "editor.tabSize": 4\n}\n', encoding="utf-8")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()
    cfg = BYOMConfig(port=8788)

    r1 = apply_sync(cfg, mitm_dir=mitm_dir, ide_settings_path=ide_settings, cli_settings_path=tmp_path / "cli.json")
    assert r1["settings_changed"] is True
    assert "// keep me" in ide_settings.read_text(encoding="utf-8")

    # Second identical sync must be a byte-identical no-op!
    r2 = apply_sync(cfg, mitm_dir=mitm_dir, ide_settings_path=ide_settings, cli_settings_path=tmp_path / "cli.json")
    assert r2["settings_changed"] is False
    assert r2["changed_files"] == []

    # Remove sync preserves user comment
    r3 = remove_sync(cfg, mitm_dir=mitm_dir, ide_settings_path=ide_settings, cli_settings_path=tmp_path / "cli.json")
    assert r3["settings_changed"] is True
    after_raw = ide_settings.read_text(encoding="utf-8")
    assert "// keep me" in after_raw
    assert json.loads(_strip_jsonc(after_raw)) == {"editor.tabSize": 4}


def test_cli_openai_responses_dialect_and_export_import_config(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from frostbyte.cli import main as cli_main

    rc = cli_main([
        "byom", "add-provider",
        "--id", "openai-resp",
        "--dialect", "openai-responses",
        "--base-url", "https://api.openai.com/v1",
        "--model", "gpt-5.4",
        "--mitm-dir", str(tmp_path),
    ])
    assert rc == 0
    cfg = load_byom_config(tmp_path)
    cfg.providers[0].api_key = "sk-super-secret-123"
    cfg.proxy_url = "http://user:pw@proxy.local:8080"
    save_byom_config(cfg, tmp_path)

    exported = tmp_path / "exported.json"
    assert cli_main(["byom", "export-config", "-o", str(exported), "--mitm-dir", str(tmp_path)]) == 0
    exp_doc = json.loads(exported.read_text(encoding="utf-8"))
    assert exp_doc["providers"][0]["api_key"] == MASKED_SECRET
    assert "pw" not in exp_doc["proxy_url"]

    # Mutate non-secret field and import back; existing secrets must be preserved!
    exp_doc["routing"]["default_model"] = "openai-resp/gpt-5.4"
    exported.write_text(json.dumps(exp_doc), encoding="utf-8")
    assert cli_main(["byom", "import-config", str(exported), "--mitm-dir", str(tmp_path)]) == 0
    reloaded = load_byom_config(tmp_path)
    assert reloaded.providers[0].api_key == "sk-super-secret-123"
    assert reloaded.proxy_url == "http://user:pw@proxy.local:8080"
    assert reloaded.routing.default_model == "openai-resp/gpt-5.4"
