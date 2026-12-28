"""Tests for complete Codex feature parity across quota, shaping, inspector, pipeline, and dashboard."""

from __future__ import annotations

import asyncio
import json
import threading
import urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

import tests._path  # noqa: F401
from frostbyte.config import Config
from frostbyte.dashboard import collect_metrics, make_handler
from frostbyte.generation_shaper import inspect_codex_generation_config, shape_codex_generation_config
from frostbyte.mitm_pipeline import MitmPipeline
from frostbyte.prompt_inspector import inspect_prompt_components, strip_prompt_components
from frostbyte.quota_tracker import (
    extract_codex_quota,
    load_codex_quota_auth,
    load_codex_quota_history,
    load_codex_quota_state,
    merge_quota_state,
    refresh_codex_quota,
    save_codex_quota_auth,
    save_codex_quota_state,
    summarize_quota_history,
)


def test_extract_codex_quota_wham_usage_and_headers_and_ws() -> None:
    now = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)
    usage_payload = {
        "plan_type": "plus",
        "credits": {"has_credits": True, "unlimited": False, "balance": "14.50"},
        "rate_limit": {
            "primary_window": {
                "used_percent": 32,
                "limit_window_seconds": 18000,
                "reset_after_seconds": 9000,
                "reset_at": 1777645800,
            },
            "secondary_window": {
                "used_percent": 15,
                "limit_window_seconds": 604800,
                "reset_after_seconds": 400000,
                "reset_at": 1778036800,
            },
        },
        "code_review_rate_limit": {
            "primary_window": {
                "used_percent": 5,
                "limit_window_seconds": 604800,
                "reset_after_seconds": 500000,
            },
        },
        "additional_rate_limits": [
            {
                "limit_name": "GPT-5.3-Codex-Spark",
                "metered_feature": "codex_spark",
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 40,
                        "limit_window_seconds": 18000,
                        "reset_after_seconds": 7200,
                    }
                },
            }
        ],
    }

    extracted = extract_codex_quota("/backend-api/wham/usage", usage_payload, now_ts=now)
    assert extracted is not None
    assert extracted["tier"]["id"] == "plus"
    assert extracted["tier"]["name"] == "ChatGPT Plus"
    assert extracted["tier"]["credits_remaining"] == 14.5

    merged = merge_quota_state(load_codex_quota_state(Path("nonexistent_dir_xyz")), extracted)
    assert merged["five_hour"]["remaining_pct"] == 68.0
    assert merged["five_hour"]["used_pct"] == 32.0
    assert merged["one_week"]["remaining_pct"] == 85.0
    assert merged["one_week"]["used_pct"] == 15.0
    assert any(m["display_name"].startswith("GPT-5.3-Codex-Spark") for m in merged["models"])
    assert any(g["group_name"] == "Code Review" for g in merged["groups"])

    # Headers extraction fallback
    hdr_only = extract_codex_quota(
        "/backend-api/codex/responses",
        headers={
            "x-codex-plan-type": "pro",
            "x-codex-primary-used-percent": "22.5",
            "x-codex-primary-window-minutes": "300",
            "x-codex-primary-reset-after-seconds": "3600",
            "x-codex-secondary-used-percent": "10",
            "x-codex-secondary-window-minutes": "10080",
            "x-codex-credits-has-credits": "true",
            "x-codex-credits-balance": "99.25",
        },
        now_ts=now,
    )
    assert hdr_only is not None
    assert hdr_only["tier"]["name"] == "ChatGPT Pro"
    assert hdr_only["tier"]["credits_remaining"] == 99.25
    m_hdr = merge_quota_state(load_codex_quota_state(Path("nonexistent_dir_xyz")), hdr_only)
    assert m_hdr["five_hour"]["remaining_pct"] == 77.5
    assert m_hdr["one_week"]["remaining_pct"] == 90.0

    # WS rateLimits event
    ws_ext = extract_codex_quota(
        "ws",
        {
            "rateLimits": {
                "planType": "team",
                "primary": {"usedPercent": 60, "windowDurationMins": 300, "resetsAt": 1777645800},
                "secondary": {"usedPercent": 20, "windowDurationMins": 10080, "resetsAt": 1778036800},
            }
        },
        now_ts=now,
    )
    assert ws_ext is not None
    m_ws = merge_quota_state(load_codex_quota_state(Path("nonexistent_dir_xyz")), ws_ext)
    assert m_ws["five_hour"]["remaining_pct"] == 40.0
    assert m_ws["one_week"]["remaining_pct"] == 80.0
    assert m_ws["tier"]["name"] == "ChatGPT Team"


def test_refresh_codex_quota_persists_state_and_history(tmp_path: Path) -> None:
    save_codex_quota_auth(
        tmp_path,
        {
            "host": "chatgpt.com",
            "authorization": "Bearer codex_tok",
            "chatgpt_account_id": "acct_123",
            "endpoints": {"wham_usage": "/backend-api/wham/usage"},
        },
    )
    loaded_auth = load_codex_quota_auth(tmp_path)
    assert loaded_auth["chatgpt_account_id"] == "acct_123"

    class _FakeResp:
        def __init__(self, body: dict) -> None:
            self.status = 200
            self.headers = {"content-type": "application/json"}
            self._raw = json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args) -> None:
            return None

    class _FakeOpener:
        def __init__(self) -> None:
            self.urls: list[str] = []

        def open(self, req, timeout=6.0):
            self.urls.append(req.full_url)
            assert req.headers.get("Authorization") == "Bearer codex_tok"
            assert req.headers.get("Chatgpt-account-id") == "acct_123"
            if "wham/usage" in req.full_url:
                return _FakeResp({
                    "plan_type": "pro",
                    "rate_limit": {
                        "primary_window": {"used_percent": 12, "limit_window_seconds": 18000, "reset_after_seconds": 12000},
                        "secondary_window": {"used_percent": 4, "limit_window_seconds": 604800, "reset_after_seconds": 500000},
                    },
                })
            return _FakeResp({"accounts": {"acct_123": {"entitlement": {"subscription_plan": "pro"}}}})

    opener = _FakeOpener()
    res = refresh_codex_quota(tmp_path, opener=opener)
    assert res["ok"] is True
    assert res["quota"]["five_hour"]["remaining_pct"] == 88.0
    assert res["quota"]["one_week"]["remaining_pct"] == 96.0
    assert len(load_codex_quota_history(tmp_path)) == 1
    hist_summary = summarize_quota_history(load_codex_quota_history(tmp_path), res["quota"])
    assert hist_summary["count"] == 1


def test_shape_codex_generation_config_and_prompt_inspector() -> None:
    routine_contents = [
        {"role": "user", "parts": [{"text": "Fix tests"}]},
        {"role": "model", "parts": [{"functionCall": {"name": "Bash", "args": {"cmd": "pytest"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "Bash", "response": {"output": "ok"}}}]},
    ]
    user_contents = [{"role": "user", "parts": [{"text": "Design architecture"}]}]

    body_routine = {"model": "gpt-5.4", "reasoning": {"effort": "high"}, "max_output_tokens": 32000}
    res_r = shape_codex_generation_config(
        body_routine,
        routine_contents,
        adaptive_thinking=True,
        routine_thinking_level="LOW",
        max_output_tokens_cap=8192,
        host="chatgpt.com",
    )
    assert res_r["shaped"] is True
    assert body_routine["reasoning"]["effort"] == "low"
    assert body_routine["max_output_tokens"] == 8192
    assert inspect_codex_generation_config(body_routine)["thinking_level"] == "LOW"

    body_user = {"model": "gpt-5.4", "reasoning": {"effort": "high"}}
    res_u = shape_codex_generation_config(
        body_user,
        user_contents,
        adaptive_thinking=True,
        routine_thinking_level="LOW",
        max_output_tokens_cap=8192,
        host="chatgpt.com",
    )
    assert res_u["shaped"] is False
    assert body_user["reasoning"]["effort"] == "high"
    assert "max_output_tokens" not in body_user

    # Prompt inspector handles Codex system blocks & skills_instructions
    codex_sys = (
        "<permissions instructions>\nFilesystem sandbox.\n</permissions instructions>\n"
        "<skills_instructions>\n### Available skills\n"
        "- alpha-skill: Alpha helper (file: C:/skills/alpha/SKILL.md)\n"
        "- beta-skill: Beta helper (file: C:/skills/beta/SKILL.md)\n"
        "</skills_instructions>"
    )
    wrapper = {"systemInstruction": {"parts": [{"text": codex_sys}]}}
    cat = inspect_prompt_components(wrapper, user_contents)
    ids = {c["id"] for c in cat["components"]}
    assert "sys:permissions instructions" in ids
    assert "skill:alpha-skill" in ids
    assert "skill:beta-skill" in ids

    strip_res = strip_prompt_components(wrapper, user_contents, disabled_ids={"skill:beta-skill"})
    assert strip_res["stripped"] is True
    out_sys = wrapper["systemInstruction"]["parts"][0]["text"]
    assert "alpha-skill" in out_sys
    assert "beta-skill" not in out_sys


def test_mitm_pipeline_codex_quota_and_prompt_catalog_and_ws(tmp_path: Path) -> None:
    mitm_dir = tmp_path / "mitm"
    pipe = MitmPipeline(mitm_dir=mitm_dir)

    # 1. HTTP /backend-api/wham/usage capture
    req_usage = asyncio.run(
        pipe.process_request(
            method="GET",
            host="chatgpt.com",
            path="/backend-api/wham/usage",
            headers={
                "authorization": "Bearer tok_cx_1",
                "chatgpt-account-id": "acct_cx_1",
                "user-agent": "codex-cli/1.0",
            },
            raw_text="",
        )
    )
    assert req_usage.metadata["frostbyte_codex_quota_endpoint"] == "/backend-api/wham/usage"

    pipe.process_response(
        method="GET",
        host="chatgpt.com",
        path="/backend-api/wham/usage",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=json.dumps({
            "plan_type": "plus",
            "rate_limit": {
                "primary_window": {"used_percent": 25, "limit_window_seconds": 18000, "reset_after_seconds": 10000},
                "secondary_window": {"used_percent": 10, "limit_window_seconds": 604800, "reset_after_seconds": 400000},
            },
        }).encode("utf-8"),
        metadata=req_usage.metadata,
    )
    q_state = load_codex_quota_state(mitm_dir)
    assert q_state["five_hour"]["remaining_pct"] == 75.0
    assert q_state["one_week"]["remaining_pct"] == 90.0
    assert load_codex_quota_auth(mitm_dir)["chatgpt_account_id"] == "acct_cx_1"

    # 2. HTTP /backend-api/codex/responses populates codex_prompt_catalog.json & captures x-codex-* headers
    codex_req_body = {
        "model": "gpt-5.4",
        "instructions": "<permissions instructions>\nSandbox.\n</permissions instructions>",
        "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Hello"}]}],
        "tools": [{"type": "function", "name": "Bash", "description": "Run shell", "parameters": {"type": "object"}}],
        "reasoning": {"effort": "high"},
    }
    req_resp = asyncio.run(
        pipe.process_request(
            method="POST",
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            headers={"authorization": "Bearer tok_cx_1", "content-type": "application/json"},
            raw_text=json.dumps(codex_req_body),
        )
    )
    assert (mitm_dir / "codex_prompt_catalog.json").is_file()
    assert not (mitm_dir / "prompt_catalog.json").is_file()

    pipe.process_response(
        method="POST",
        host="chatgpt.com",
        path="/backend-api/codex/responses",
        status_code=200,
        headers={
            "content-type": "text/event-stream",
            "x-codex-primary-used-percent": "30",
            "x-codex-primary-window-minutes": "300",
        },
        raw_content=b"",
        metadata=req_resp.metadata,
    )
    assert load_codex_quota_state(mitm_dir)["five_hour"]["remaining_pct"] == 70.0

    # 3. WebSocket account/rateLimits/updated updates codex_quota_state.json
    ws_meta: dict = {}
    asyncio.run(
        pipe.process_websocket_message(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            from_client=False,
            message_text=json.dumps({
                "type": "account/rateLimits/updated",
                "params": {
                    "rateLimits": {
                        "primary": {"usedPercent": 45, "windowDurationMins": 300, "resetsAt": 1777645800},
                    }
                },
            }),
            flow_metadata=ws_meta,
        )
    )
    assert load_codex_quota_state(mitm_dir)["five_hour"]["remaining_pct"] == 55.0

    # 4. Dashboard collect_metrics & /api/quota/refresh?provider=codex
    cfg = Config(data_dir=tmp_path)
    metrics = collect_metrics(cfg, mitm_dir=mitm_dir)
    assert metrics["mitm"]["codex_quota"]["five_hour"]["remaining_pct"] == 55.0
    assert metrics["mitm"]["codex_quota_refresh_available"] is True
    assert len(metrics["mitm"]["codex_prompt_catalog"]["components"]) >= 2

    # Check HTML includes Codex provider selectors
    handler_cls = make_handler(cfg, mitm_dir=mitm_dir)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        html = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode("utf-8")
        assert 'data-qprov="codex"' in html
        assert 'data-pprov=' not in html
        assert 'function _resolvePromptProvider(mitm)' in html
    finally:
        srv.shutdown()
        srv.server_close()


def test_codex_incremental_turn_preserves_catalog_and_leading_inputs(tmp_path: Path) -> None:
    """Leading developer/user blocks populate codex_prompt_catalog and incremental turns never wipe it."""
    from frostbyte.mitm_pipeline import MitmPipeline
    from frostbyte.prompt_inspector import load_codex_prompt_catalog, strip_prompt_components

    mitm_dir = tmp_path / "mitm"
    pipe = MitmPipeline(mitm_dir)

    # Full turn where chatgpt.com places blocks across leading input messages (no top-level instructions/tools)
    full_ws_body = {
        "type": "response.create",
        "model": "gpt-6.2-sol",
        "input": [
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "<permissions instructions>\nWorkspace write.\n</permissions instructions>"}],
            },
            {
                "type": "message",
                "role": "user",
                "content": [{
                    "type": "input_text",
                    "text": (
                        "<skills_instructions>\n### Available skills\n"
                        "- alpha-skill: Alpha skill does useful analysis and extra verbose details here for testing. (file: C:/skills/alpha/SKILL.md)\n"
                        "</skills_instructions>\n"
                        "<environment_context>\n  <cwd>d:/repo</cwd>\n</environment_context>"
                    ),
                }],
            },
        ],
    }
    asyncio.run(
        pipe.process_request(
            method="WS",
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            headers={"content-type": "application/json"},
            raw_text=json.dumps(full_ws_body),
        )
    )
    cat = load_codex_prompt_catalog(mitm_dir)
    ids = {c["id"] for c in cat["components"]}
    assert "sys:permissions instructions" in ids
    assert "sys:skills_instructions" in ids
    assert "skill:alpha-skill" in ids
    assert "sys:environment_context" in ids
    orig_count = len(cat["components"])

    # Subsequent incremental turn (previous_response_id set, no instructions/tools) must NOT wipe catalog
    inc_ws_body = {
        "type": "response.create",
        "model": "gpt-6.2-sol",
        "previous_response_id": "resp_123",
        "input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Continue"}]},
        ],
    }
    asyncio.run(
        pipe.process_request(
            method="WS",
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            headers={"content-type": "application/json"},
            raw_text=json.dumps(inc_ws_body),
        )
    )
    cat_after = load_codex_prompt_catalog(mitm_dir)
    assert len(cat_after["components"]) == orig_count
    assert cat_after["cache_diffs"] == []

    # Compacting Codex <skills_instructions> in contents[1] works as well
    wrapper = {
        "contents": [
            {"role": "user", "parts": [{"text": "<permissions instructions>\nOK\n</permissions instructions>"}]},
            {
                "role": "user",
                "parts": [{
                    "text": (
                        "<skills_instructions>\n### Available skills\n"
                        "- alpha-skill: Alpha skill does useful analysis and extra verbose details here for testing. (file: C:/skills/alpha/SKILL.md)\n"
                        "</skills_instructions>"
                    )
                }],
            },
        ]
    }
    sres = strip_prompt_components(wrapper, wrapper["contents"], compact_manifests=True)
    assert sres["compacted_manifests"] == 1
    assert "(file:" not in wrapper["contents"][1]["parts"][0]["text"]


def test_codex_additional_tools_namespaces_and_reconnect_with_prev_id(tmp_path: Path) -> None:
    """Real chatgpt.com WS payloads with input.additional_tools & previous_response_id populate catalog."""
    from frostbyte.codex_adapter import parse_codex_request, serialize_codex_request
    from frostbyte.mitm_pipeline import MitmPipeline
    from frostbyte.prompt_inspector import load_codex_prompt_catalog

    mitm_dir = tmp_path / "mitm"
    pipe = MitmPipeline(mitm_dir)

    ws_reconnect_body = {
        "type": "response.create",
        "model": "gpt-6.2-sol",
        "previous_response_id": "resp_prev_thread",
        "input": [
            {
                "type": "additional_tools",
                "role": "developer",
                "tools": [
                    {
                        "type": "namespace",
                        "name": "functions",
                        "tools": [{"type": "custom", "name": "exec", "description": "Run shell", "format": {}}],
                    },
                    {
                        "type": "namespace",
                        "name": "collaboration",
                        "tools": [{"type": "function", "name": "spawn_agent", "description": "Spawn", "parameters": {"type": "object"}}],
                    },
                    {
                        "type": "namespace",
                        "name": "mcp__frostbyte",
                        "tools": [{"type": "function", "name": "fb_search", "description": "BM25 search", "parameters": {"type": "object"}}],
                    },
                ],
            },
            {
                "type": "message",
                "role": "developer",
                "content": [{
                    "type": "input_text",
                    "text": (
                        "<skills_instructions>\n### Skill roots\n- `r0` = `C:/skills`\n"
                        "### Available skills\n"
                        "- codebase-memory: Structural code queries. (file: r0/codebase-memory/SKILL.md)\n"
                        "- work-pets:update-pet: Pet helper. (file: r0/update-pet/SKILL.md)\n"
                        "</skills_instructions>"
                    ),
                }],
            },
            {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "<multi_agent_role>Primary agent</multi_agent_role>"}],
            },
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "# AGENTS.md instructions\n\n<INSTRUCTIONS>\nUse frostbyte.\n</INSTRUCTIONS>"}],
            },
        ],
    }

    # Verify round-trip serialization does not synthesize top-level `tools` when tools came from additional_tools
    parsed_wrapper, parsed_meta = parse_codex_request(ws_reconnect_body, "responses")
    rebuilt = serialize_codex_request(parsed_wrapper, parsed_meta)
    assert "tools" not in rebuilt
    assert rebuilt["input"][0]["type"] == "additional_tools"

    asyncio.run(
        pipe.process_request(
            method="WS",
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            headers={"content-type": "application/json"},
            raw_text=json.dumps(ws_reconnect_body),
        )
    )
    cat = load_codex_prompt_catalog(mitm_dir)
    by_id = {c["id"]: c for c in cat["components"]}
    assert "tool:exec" in by_id
    assert by_id["tool:exec"]["category"] == "builtin_tool"
    assert "tool:collaboration.spawn_agent" in by_id
    assert "tool:mcp__frostbyte__fb_search" in by_id
    assert by_id["tool:mcp__frostbyte__fb_search"]["category"] == "mcp_tool"
    assert "skill:codebase-memory" in by_id
    assert "skill:work-pets:update-pet" in by_id
    assert "sys:multi_agent_role" in by_id
    assert "sys:INSTRUCTIONS" in by_id

    # Follow-up n=1 delta turn still preserves populated catalog
    asyncio.run(
        pipe.process_request(
            method="WS",
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            headers={"content-type": "application/json"},
            raw_text=json.dumps({
                "type": "response.create",
                "model": "gpt-6.2-sol",
                "previous_response_id": "resp_next",
                "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Next step"}]}],
            }),
        )
    )
    cat2 = load_codex_prompt_catalog(mitm_dir)
    assert len(cat2["components"]) == len(cat["components"])

    # Verify the n=1 incremental pass-through turn was recorded in ledger.jsonl & dashboard metrics
    from frostbyte.config import Config
    from frostbyte.dashboard import collect_metrics

    ledger_rows = [
        json.loads(line)
        for line in (mitm_dir / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(r["host"] == "chatgpt.com" and r["messages"] == 1 and r.get("pass_through") is True for r in ledger_rows)

    # Now send an n=1 Codex incremental turn containing a large tool output (>= 32 KB) -> externalized & logged as tail_rewritten
    pipe.externalize_large_responses = True
    large_out = "LOG_LINE_" + ("x" * 36_000)
    ext_outcome = asyncio.run(
        pipe.process_request(
            method="WS",
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            headers={"content-type": "application/json"},
            raw_text=json.dumps({
                "type": "response.create",
                "model": "gpt-6.2-sol",
                "previous_response_id": "resp_next2",
                "input": [{
                    "type": "function_call_output",
                    "call_id": "call_big_1",
                    "output": large_out,
                }],
            }),
        )
    )
    assert ext_outcome.rewritten_text is not None
    assert "archived in ContextStore" in ext_outcome.rewritten_text

    cfg = Config(data_dir=tmp_path)
    metrics = collect_metrics(cfg, mitm_dir=mitm_dir)
    codex_m = metrics["mitm"]["by_provider"]["codex"]
    assert codex_m["requests"] >= 3
    assert codex_m["chars_saved"] > 10_000
    assert any(r["provider"] == "codex" and r.get("tail_rewritten") for r in metrics["mitm"]["recent"])


def test_codex_idle_compact_tracks_session_across_incremental_chain_and_restart(tmp_path: Path) -> None:
    """Codex response.id chaining + restart keeps session_key unified so idle reconnect triggers IDLE-COMPACT."""
    from frostbyte.mitm_pipeline import MitmPipeline

    mitm_dir = tmp_path / "mitm"
    pipe = MitmPipeline(mitm_dir)
    pipe.auto_compact = True
    pipe.compactor_priority = "frostbyte_first"
    pipe.idle_compact_ttl_sec = 660.0
    pipe.idle_compact_min_chars = 2_000
    pipe.compact_min_messages = 100
    pipe.compact_min_chars = 999_999

    flow_meta: dict = {}

    async def _run_turn_chain() -> tuple[tuple[str, ...], tuple[str, ...]]:
        # Turn 1: initial WS response.create (no previous_response_id)
        req1 = {
            "type": "response.create",
            "model": "gpt-6.2-sol",
            "instructions": "You are Codex.",
            "input": [
                {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "System anchor 1"}]},
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Start task alpha"}]},
            ],
        }
        await pipe.process_websocket_message(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            message_text=json.dumps(req1),
            from_client=True,
            flow_metadata=flow_meta,
        )
        skey1 = flow_meta["frostbyte_ws_req"]["session_key"]
        await pipe.process_websocket_message(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            message_text=json.dumps({
                "type": "response.completed",
                "response": {"id": "resp_chain_1", "model": "gpt-6.2-sol", "usage": {"input_tokens": 100, "output_tokens": 20}},
            }),
            from_client=False,
            flow_metadata=flow_meta,
        )

        # Turn 2: incremental delta turn referencing resp_chain_1
        req2 = {
            "type": "response.create",
            "model": "gpt-6.2-sol",
            "previous_response_id": "resp_chain_1",
            "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Next step"}]}],
        }
        await pipe.process_websocket_message(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            message_text=json.dumps(req2),
            from_client=True,
            flow_metadata=flow_meta,
        )
        skey2 = flow_meta["frostbyte_ws_req"]["session_key"]
        await pipe.process_websocket_message(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            message_text=json.dumps({
                "type": "response.completed",
                "response": {"id": "resp_chain_2", "model": "gpt-6.2-sol", "usage": {"input_tokens": 120, "output_tokens": 25}},
            }),
            from_client=False,
            flow_metadata=flow_meta,
        )
        return skey1, skey2

    skey1, skey2 = asyncio.run(_run_turn_chain())
    assert skey1 is not None
    assert skey2 == skey1

    # Simulate proxy restart + 15 min idle elapsed before Codex full-history reconnect
    pipe2 = MitmPipeline(mitm_dir)
    pipe2.auto_compact = True
    pipe2.compactor_priority = "frostbyte_first"
    pipe2.idle_compact_ttl_sec = 660.0
    pipe2.idle_compact_min_chars = 2_000
    pipe2.compact_min_messages = 100
    pipe2.compact_min_chars = 999_999
    assert skey1 in pipe2._last_session_response_wall
    assert pipe2._codex_resp_to_session.get("resp_chain_2") == skey1[0]
    pipe2._last_session_response_wall[skey1] -= 900.0

    # Turn 3: Codex reconnects and resends full history (without previous_response_id)
    pad = "detail_" * 300
    reconnect_inputs = [
        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "System anchor 1"}]},
    ]
    for i in range(18):
        reconnect_inputs.append(
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"Turn {i} {pad}"}]}
        )
        reconnect_inputs.append(
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": f"Reply {i} {pad}"}]}
        )
    reconnect_inputs.append(
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Continue after idle"}]}
    )
    full_reconnect = {
        "type": "response.create",
        "model": "gpt-6.2-sol",
        "instructions": "You are Codex.",
        "input": reconnect_inputs,
    }
    rewritten = asyncio.run(
        pipe2.process_websocket_message(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            message_text=json.dumps(full_reconnect),
            from_client=True,
            flow_metadata=flow_meta,
        )
    )
    assert rewritten is not None
    assert flow_meta["frostbyte_ws_req"]["session_key"] == skey1
    assert flow_meta["frostbyte_ws_req"]["compacted"] is True
    assert "FROSTBYTE_AUTO_COMPACT" in rewritten
    assert len(json.loads(rewritten)["input"]) < len(full_reconnect["input"])


def test_codex_idle_compact_tracks_session_via_prompt_cache_key(tmp_path: Path) -> None:
    """Explicit prompt_cache_key unifies incremental and reconnect turns even without prior full history."""
    from frostbyte.mitm_pipeline import MitmPipeline

    mitm_dir = tmp_path / "mitm"
    pipe = MitmPipeline(mitm_dir)
    pipe.auto_compact = True
    pipe.compactor_priority = "frostbyte_first"
    pipe.idle_compact_ttl_sec = 660.0
    pipe.idle_compact_min_chars = 2_000
    pipe.compact_min_messages = 100
    pipe.compact_min_chars = 999_999

    flow_meta: dict = {}
    inc_req = {
        "type": "response.create",
        "model": "gpt-6.2-sol",
        "prompt_cache_key": "thread-uuid-999",
        "previous_response_id": "resp_pre_existing",
        "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Incremental ping"}]}],
    }

    async def _step1() -> None:
        await pipe.process_websocket_message(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            message_text=json.dumps(inc_req),
            from_client=True,
            flow_metadata=flow_meta,
        )
        await pipe.process_websocket_message(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            message_text=json.dumps({
                "type": "response.completed",
                "response": {"id": "resp_after_ping", "model": "gpt-6.2-sol", "usage": {"input_tokens": 50, "output_tokens": 10}},
            }),
            from_client=False,
            flow_metadata=flow_meta,
        )

    asyncio.run(_step1())
    skey = ("codex:thread-uuid-999", "gpt-6.2-sol")
    assert skey in pipe._last_session_response_ts
    pipe._last_session_response_ts[skey] -= 800.0
    pipe._last_session_response_wall[skey] -= 800.0

    pad = "context_" * 300
    reconnect_inputs2 = []
    for i in range(18):
        reconnect_inputs2.append(
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"Q{i} {pad}"}]}
        )
        reconnect_inputs2.append(
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": f"A{i} {pad}"}]}
        )
    reconnect_inputs2.append(
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Resume thread"}]}
    )
    reconnect_req = {
        "type": "response.create",
        "model": "gpt-6.2-sol",
        "prompt_cache_key": "thread-uuid-999",
        "input": reconnect_inputs2,
    }
    rewritten = asyncio.run(
        pipe.process_websocket_message(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            message_text=json.dumps(reconnect_req),
            from_client=True,
            flow_metadata=flow_meta,
        )
    )
    assert rewritten is not None
    assert flow_meta["frostbyte_ws_req"]["compacted"] is True
    assert "FROSTBYTE_AUTO_COMPACT" in rewritten
    assert len(json.loads(rewritten)["input"]) < len(reconnect_req["input"])


def test_codex_custom_tool_call_roundtrip_and_externalization(tmp_path: Path) -> None:
    """custom_tool_call/output map to functionCall/Response and large outputs externalize cleanly."""
    from frostbyte.codex_adapter import parse_codex_request, serialize_codex_request
    from frostbyte.context_store import ContextStore, externalize_large_function_responses

    large_patch_out = ("line of tool output\n" * 1200)
    raw_body = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "You are Codex.",
        "input": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Fix file"}]},
            {"type": "custom_tool_call", "id": "ctc_1", "call_id": "call_ctc_1", "name": "apply_patch", "input": "*** Begin Patch\n*** End Patch"},
            {"type": "custom_tool_call_output", "call_id": "call_ctc_1", "output": large_patch_out},
        ],
    }
    wrapper, meta = parse_codex_request(raw_body, "responses")
    contents = wrapper["contents"]
    assert "functionCall" in contents[1]["parts"][0]
    assert contents[1]["parts"][0]["functionCall"]["name"] == "apply_patch"
    assert "functionResponse" in contents[2]["parts"][0]
    assert contents[2]["parts"][0]["functionResponse"]["name"] == "apply_patch"

    store = ContextStore(tmp_path / "ctx.db")
    ext_res = externalize_large_function_responses(contents, store, min_bytes=16_384)
    assert ext_res["externalized"] == 1

    rebuilt = serialize_codex_request(wrapper, meta)
    assert rebuilt["input"][1] == raw_body["input"][1]
    assert rebuilt["input"][2]["type"] == "custom_tool_call_output"
    assert rebuilt["input"][2]["call_id"] == "call_ctc_1"
    assert len(rebuilt["input"][2]["output"]) < len(large_patch_out)
    assert "[frostbyte: archived in ContextStore" in rebuilt["input"][2]["output"]


def test_codex_ws_prewarm_does_not_reset_idle_or_mark_reconnect_incremental(tmp_path: Path) -> None:
    """n=0 prewarm (generate=false) must not clear idle_seconds or block IDLE-COMPACT on full reconnect."""
    from frostbyte.mitm_pipeline import MitmPipeline

    pipe = MitmPipeline(tmp_path / "mitm")
    pipe.auto_compact = True
    pipe.compactor_priority = "frostbyte_first"
    pipe.externalize_large_responses = True
    pipe.idle_compact_ttl_sec = 660.0
    pipe.idle_compact_min_chars = 2_000
    pipe.compact_min_messages = 100
    pipe.compact_min_chars = 999_999

    flow_meta: dict = {}

    async def _run_initial_and_prewarm() -> tuple[tuple[str, ...], str | None]:
        req1 = {
            "type": "response.create",
            "model": "gpt-5.4",
            "prompt_cache_key": "thread-prewarm-1",
            "instructions": "You are Codex.",
            "input": [
                {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "System policy"}]},
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Start work"}]},
            ],
        }
        await pipe.process_websocket_message(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            message_text=json.dumps(req1),
            from_client=True,
            flow_metadata=flow_meta,
        )
        skey = flow_meta["frostbyte_ws_req"]["session_key"]
        await pipe.process_websocket_message(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            message_text=json.dumps({
                "type": "response.completed",
                "response": {"id": "resp_live_1", "model": "gpt-5.4", "usage": {"input_tokens": 100, "output_tokens": 20}},
            }),
            from_client=False,
            flow_metadata=flow_meta,
        )

        # Simulate 15 minutes idle before Codex reconnects with n=0 prewarm
        pipe._last_session_response_ts[skey] -= 900.0
        pipe._last_session_response_wall[skey] -= 900.0

        prewarm_req = {
            "type": "response.create",
            "model": "gpt-5.4",
            "prompt_cache_key": "thread-prewarm-1",
            "generate": False,
            "instructions": "You are Codex.",
            "input": [],
        }
        await pipe.process_websocket_message(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            message_text=json.dumps(prewarm_req),
            from_client=True,
            flow_metadata=flow_meta,
        )
        await pipe.process_websocket_message(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            message_text=json.dumps({
                "type": "response.completed",
                "response": {"id": "resp_prewarm_1", "model": "gpt-5.4", "usage": {"input_tokens": 10, "output_tokens": 0}},
            }),
            from_client=False,
            flow_metadata=flow_meta,
        )

        # Build realistic Codex reconnect full history referencing prewarm response.id,
        # containing developer prompt, custom_tool_call/output, reasoning without text, and <command_sessions>.
        pad = "context_detail_" * 200
        full_inputs: list[dict] = [
            {"type": "additional_tools", "tools": [{"type": "function", "name": "extra_tool", "description": "x", "parameters": {"type": "object"}}]},
            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "System policy"}]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<environment_context><cwd>d:\\repo</cwd></environment_context>"}]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Audit and fix the codebase"}]},
        ]
        for i in range(18):
            full_inputs.append({"type": "reasoning", "id": f"rs_{i}", "summary": [], "encrypted_content": f"enc_{i}"})
            full_inputs.append({
                "type": "custom_tool_call",
                "id": f"ctc_{i}",
                "call_id": f"call_ctc_{i}",
                "name": "apply_patch",
                "input": f"*** Begin Patch {i} {pad}\n*** End Patch",
            })
            full_inputs.append({
                "type": "custom_tool_call_output",
                "call_id": f"call_ctc_{i}",
                "output": f"Applied patch {i} {pad}",
            })
        full_inputs.append({
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "<command_sessions>\n123: running\n</command_sessions>"}],
        })
        full_inputs.append({"type": "reasoning", "id": "rs_end", "summary": [], "encrypted_content": "enc_end"})
        full_inputs.append({"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Continue after break"}]})

        full_req = {
            "type": "response.create",
            "model": "gpt-5.4",
            "prompt_cache_key": "thread-prewarm-1",
            "previous_response_id": "resp_prewarm_1",
            "instructions": "You are Codex.",
            "input": full_inputs,
        }
        rewritten = await pipe.process_websocket_message(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            message_text=json.dumps(full_req),
            from_client=True,
            flow_metadata=flow_meta,
        )
        return skey, rewritten

    skey, rewritten = asyncio.run(_run_initial_and_prewarm())
    assert rewritten is not None
    assert flow_meta["frostbyte_ws_req"]["session_key"] == skey
    assert flow_meta["frostbyte_ws_req"]["compacted"] is True
    assert "FROSTBYTE_AUTO_COMPACT" in rewritten
    parsed_out = json.loads(rewritten)
    assert len(parsed_out["input"]) < 50
    assert any(isinstance(item, dict) and item.get("type") == "custom_tool_call" for item in parsed_out["input"])
    assert any(isinstance(item, dict) and item.get("type") == "reasoning" for item in parsed_out["input"])


def test_codex_true_incremental_delta_skips_prefix_rewrite_but_externalizes(tmp_path: Path) -> None:
    """True delta turn with previous_response_id skips PrefixRewriter but externalizes >=32KB tool outputs."""
    from frostbyte.mitm_pipeline import MitmPipeline

    pipe = MitmPipeline(tmp_path / "mitm")
    pipe.externalize_large_responses = True
    large_out = "tool output line\n" * 2200
    delta_req = {
        "type": "response.create",
        "model": "gpt-5.4",
        "prompt_cache_key": "thread-delta-1",
        "previous_response_id": "resp_prev_turn",
        "input": [
            {"type": "custom_tool_call_output", "call_id": "call_1", "output": "ok 1"},
            {"type": "custom_tool_call_output", "call_id": "call_2", "output": "ok 2"},
            {"type": "custom_tool_call_output", "call_id": "call_3", "output": large_out},
            {"type": "custom_tool_call_output", "call_id": "call_4", "output": "ok 4"},
        ],
    }
    flow_meta: dict = {}
    raw_delta = json.dumps(delta_req)
    rewritten = asyncio.run(
        pipe.process_websocket_message(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            message_text=raw_delta,
            from_client=True,
            flow_metadata=flow_meta,
        )
    )
    assert rewritten is not None
    req_meta = flow_meta["frostbyte_ws_req"]
    assert req_meta["mitm_rewritten"] is False
    assert req_meta["wire_rewritten"] is True
    assert req_meta["req_bytes"] == len(raw_delta.encode("utf-8"))
    assert req_meta["wire_req_bytes"] == len(rewritten.encode("utf-8"))
    assert req_meta["wire_req_bytes"] < req_meta["req_bytes"]
    parsed = json.loads(rewritten)
    assert len(parsed["input"]) == 4
    assert len(parsed["input"][2]["output"]) < len(large_out)
    assert "[frostbyte: archived in ContextStore" in parsed["input"][2]["output"]
    assert pipe.rewriter.store._data == {}


def test_byom_chatgpt_quota_syncs_codex_state_history_and_refresh(tmp_path: Path, monkeypatch) -> None:
    from frostbyte.byom.chatgpt_auth import ChatGPTAccount, ChatGPTAuthManager
    from frostbyte.quota_tracker import sync_codex_quota_from_byom

    # 1. Seed stale legacy Free-tier state (no 5h window) from 2 days earlier
    stale_dt = datetime(2026, 12, 26, 7, 11, 24, tzinfo=timezone.utc)
    stale_ext = extract_codex_quota(
        "/backend-api/wham/usage",
        {
            "plan_type": "free",
            "rate_limit": {
                "primary_window": {"used_percent": 1.0, "limit_window_seconds": 604800, "reset_after_seconds": 500000},
            },
        },
        now_ts=stale_dt,
    )
    assert stale_ext is not None
    save_codex_quota_state(tmp_path, merge_quota_state(load_codex_quota_state(tmp_path), stale_ext))

    # 2. Save live BYOM ChatGPT Team quota -> automatically syncs state + appends history sample
    mgr = ChatGPTAuthManager(tmp_path)
    t1 = int(datetime(2026, 12, 28, 17, 50, 0, tzinfo=timezone.utc).timestamp())
    reset_5h = int(datetime(2026, 12, 28, 21, 38, 41, tzinfo=timezone.utc).timestamp())
    reset_1w = int(datetime(2027, 1, 4, 16, 38, 41, tzinfo=timezone.utc).timestamp())
    byom_q1 = {
        "fetched_at": t1,
        "source": "wham/usage",
        "email": "user@example.com",
        "plan_type": "team",
        "primary": {
            "used_percent": 20.0,
            "remaining_percent": 80.0,
            "limit_window_seconds": 18000,
            "reset_after_seconds": reset_5h - t1,
            "reset_at": reset_5h,
            "reset_time_iso": "2026-12-28T21:38:41Z",
        },
        "secondary": {
            "used_percent": 3.0,
            "remaining_percent": 97.0,
            "limit_window_seconds": 604800,
            "reset_after_seconds": reset_1w - t1,
            "reset_at": reset_1w,
            "reset_time_iso": "2027-01-04T16:38:41Z",
        },
        "credits": {"has_credits": False, "unlimited": False, "balance": None},
    }
    mgr.save_cached_quota(byom_q1)

    state1 = load_codex_quota_state(tmp_path)
    assert state1["tier"]["id"] == "team"
    assert state1["five_hour"]["available"] is True
    assert state1["five_hour"]["remaining_pct"] == 80.0
    assert state1["one_week"]["remaining_pct"] == 97.0

    # Non-forced sync with same timestamp is a no-op (prevents redundant dashboard writes)
    assert sync_codex_quota_from_byom(tmp_path, byom_q1, force_overwrite=False) is None

    # 3. Subsequent live header update (5h used 20% -> 24%) appends sample #2 immediately
    t2 = int(datetime(2026, 12, 28, 18, 0, 0, tzinfo=timezone.utc).timestamp())
    byom_q2 = dict(byom_q1, fetched_at=t2, primary={**byom_q1["primary"], "used_percent": 24.0, "remaining_percent": 76.0})
    mgr.save_cached_quota(byom_q2)

    hist = load_codex_quota_history(tmp_path)
    assert len(hist) >= 2
    assert hist[-1]["five_hour_rem"] == 76.0
    summary = summarize_quota_history(hist, load_codex_quota_state(tmp_path), now_ts=datetime.fromtimestamp(t2, tz=timezone.utc))
    assert summary["since_reset"]["available"] is True
    assert summary["since_reset"]["burn_rate_per_hour"] is not None and summary["since_reset"]["burn_rate_per_hour"] > 0
    assert summary["since_reset"]["projected_empty_minutes"] is not None

    # 4. refresh_codex_quota prefers connected BYOM OAuth even without codex_quota_auth.json
    mgr.save_account(
        ChatGPTAccount(
            id="acct_team",
            email="user@example.com",
            chatgpt_account_id="acct_team",
            plan_type="team",
            access_token="tok_access",
            refresh_token="tok_refresh",
            expires_at_ms=(t2 + 3600) * 1000,
        )
    )
    t3 = int(datetime(2026, 12, 28, 18, 5, 0, tzinfo=timezone.utc).timestamp())
    byom_q3 = dict(byom_q1, fetched_at=t3, primary={**byom_q1["primary"], "used_percent": 26.0, "remaining_percent": 74.0})
    monkeypatch.setattr(ChatGPTAuthManager, "fetch_quota", lambda self, **kw: (self.save_cached_quota(byom_q3) or byom_q3))

    res = refresh_codex_quota(tmp_path)
    assert res["ok"] is True
    assert res["source"] == "byom_oauth"
    assert res["quota"]["five_hour"]["remaining_pct"] == 74.0
    assert load_codex_quota_history(tmp_path)[-1]["five_hour_rem"] == 74.0

    # 5. P2-02: Out-of-order older observation must NEVER roll back cache, state, or history
    t_newer = int(datetime(2026, 12, 28, 18, 13, 30, tzinfo=timezone.utc).timestamp())
    t_older = int(datetime(2026, 12, 28, 18, 13, 20, tzinfo=timezone.utc).timestamp())
    q_newer = dict(byom_q1, fetched_at=t_newer, primary={**byom_q1["primary"], "used_percent": 30.0, "remaining_percent": 70.0})
    q_older = dict(byom_q1, fetched_at=t_older, primary={**byom_q1["primary"], "used_percent": 10.0, "remaining_percent": 90.0})
    mgr.save_cached_quota(q_newer)
    hist_count_before = len(load_codex_quota_history(tmp_path))

    # Both save_cached_quota and direct force_overwrite=True sync must reject the older reading
    mgr.save_cached_quota(q_older)
    assert sync_codex_quota_from_byom(tmp_path, q_older, force_overwrite=True) is None
    assert mgr.load_cached_quota()["primary"]["used_percent"] == 30.0
    assert load_codex_quota_state(tmp_path)["five_hour"]["remaining_pct"] == 70.0
    assert len(load_codex_quota_history(tmp_path)) == hist_count_before
    assert load_codex_quota_history(tmp_path)[-1]["five_hour_rem"] == 70.0


def test_codex_quota_concurrent_stale_write_waits_for_freshness_check(tmp_path):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
    from threading import Event

    import pytest
    from frostbyte.collab_blackboard import file_flock
    from frostbyte.quota_tracker import load_codex_quota_state, sync_codex_quota_from_byom

    def observation(ts, used):
        return {
            "source": "codex-headers", "plan_type": "plus", "fetched_at": ts,
            "primary": {"used_percent": used, "limit_window_seconds": 18000, "reset_at": 1800000000},
        }

    started = Event()

    def stale_writer():
        started.set()
        return sync_codex_quota_from_byom(tmp_path, observation(1790000000, 10), force_overwrite=True)

    with ThreadPoolExecutor(max_workers=1) as executor:
        with file_flock(tmp_path / "codex_quota_state.lock"):
            pending = executor.submit(stale_writer)
            assert started.wait(5)
            with pytest.raises(FutureTimeout):
                pending.result(timeout=0.2)
            assert sync_codex_quota_from_byom(tmp_path, observation(1790000010, 30)) is not None
        assert pending.result(timeout=5) is None
    assert load_codex_quota_state(tmp_path)["five_hour"]["used_pct"] == 30.0

