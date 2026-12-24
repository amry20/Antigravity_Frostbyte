"""Tests for Codex active chain-reset compaction & small-GPT background summarization."""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path

import pytest

from frostbyte.codex_chain_compactor import (
    CHAIN_COMPACT_MARKER,
    CodexChainManager,
    find_codex_tail_split,
    parse_codex_sse_or_json_text,
    rotate_prompt_cache_key,
)
from frostbyte.config import Config
from frostbyte.dashboard import collect_metrics
from frostbyte.mitm_pipeline import MitmPipeline
from frostbyte.usage_collector import SSEUsageCollector


def _make_user_msg(text: str) -> dict:
    return {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}


def _make_assistant_msg(text: str) -> dict:
    return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}


def _make_fc(call_id: str, name: str = "exec_command") -> dict:
    return {"type": "function_call", "call_id": call_id, "name": name, "arguments": '{"cmd":"ls"}'}


def _make_fco(call_id: str, output: str) -> dict:
    return {"type": "function_call_output", "call_id": call_id, "output": output}


def test_rotate_prompt_cache_key_preserves_uuid_shape() -> None:
    orig = "019d9449-8933-7212-a2c3-a6964804eb21"
    r1 = rotate_prompt_cache_key(orig, 1)
    r2 = rotate_prompt_cache_key(orig, 2)
    assert r1 != orig
    assert r2 != r1
    assert str(uuid.UUID(r1)) == r1
    assert str(uuid.UUID(r2)) == r2
    assert rotate_prompt_cache_key("custom-thread", 1) == "custom-thread-fb1"


def test_find_codex_tail_split_respects_call_id_closure() -> None:
    big = "x" * 4000
    transcript = [
        _make_user_msg("turn 1 " + big),
        _make_fc("c1"),
        _make_fco("c1", "ok " + big),
        _make_assistant_msg("done 1 " + big),
        _make_user_msg("turn 2 " + big),
        _make_fc("c2"),
        _make_fco("c2", "ok2 " + big),
        _make_assistant_msg("done 2"),
        _make_user_msg("turn 3"),
        _make_fc("c3"),
    ]
    # Incoming delta carries output for c3 -> c3 MUST remain in the kept tail!
    split = find_codex_tail_split(
        transcript,
        [_make_fco("c3", "output for c3")],
        keep_recent_turns=1,
        min_compact_items=2,
        min_compact_chars=6000,
    )
    assert split > 0
    tail = transcript[split:]
    assert any(it.get("call_id") == "c3" and it.get("type") == "function_call" for it in tail)
    assert not any(it.get("type") == "function_call_output" and it.get("call_id") == "c1" for it in tail)


def test_sse_usage_collector_captures_output_items_and_fallback() -> None:
    c1 = SSEUsageCollector()
    ev_completed = {
        "type": "response.completed",
        "response": {
            "id": "resp_123",
            "model": "gpt-5.4",
            "output": [_make_assistant_msg("hello"), _make_fc("call_abc")],
            "usage": {"input_tokens": 1200, "output_tokens": 50, "total_tokens": 1250},
        },
    }
    c1.feed(("data: " + json.dumps(ev_completed) + "\n\n").encode("utf-8"))
    assert c1.response_id == "resp_123"
    assert len(c1.output_items) == 2

    c2 = SSEUsageCollector()
    ev_item = {"type": "response.output_item.done", "item": _make_fc("call_stream")}
    ev_done = {
        "type": "response.completed",
        "response": {"id": "resp_stream", "usage": {"input_tokens": 900, "output_tokens": 30}},
    }
    c2.feed(("data: " + json.dumps(ev_item) + "\n\ndata: " + json.dumps(ev_done) + "\n\n").encode("utf-8"))
    assert c2.response_id == "resp_stream"
    assert len(c2.output_items) == 1
    assert c2.output_items[0]["call_id"] == "call_stream"


def test_parse_codex_sse_or_json_text() -> None:
    sse = (
        'data: {"type":"response.output_text.delta","delta":"Summary line 1\\n"}\n\n'
        'data: {"type":"response.completed","response":{"id":"r1","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"Summary line 1\\nSummary line 2"}]}],"usage":{"input_tokens":300,"output_tokens":40}}}\n\n'
    ).encode("utf-8")
    text, usage = parse_codex_sse_or_json_text(sse)
    assert "Summary line 2" in text
    assert usage["input_tokens"] == 300
    assert usage["output_tokens"] == 40


def test_codex_chain_manager_prewarm_and_reset_deterministic_and_llm(tmp_path: Path) -> None:
    called_models: list[str] = []

    def fake_llm(**kwargs):
        called_models.append(str(kwargs.get("summary_model")))
        return (
            f"{CHAIN_COMPACT_MARKER} (model=gpt-5.4-mini)\nGoal: fix parser\nFiles: src/a.py",
            "gpt-5.4-mini",
            {"input_tokens": 800, "output_tokens": 60},
        )

    mgr = CodexChainManager(
        tmp_path,
        token_threshold=50_000,
        min_delta_turns=10,
        keep_recent_turns=1,
        summary_model="gpt-5.4-mini",
        llm_summarizer=fake_llm,
    )
    pin = "codex:019d9449-8933-7212-a2c3-a6964804eb21"
    big = "z" * 4500
    init_body = {
        "model": "gpt-5.4",
        "instructions": "Base Codex instructions",
        "tools": [{"type": "function", "name": "exec_command", "description": "run shell"}],
        "prompt_cache_key": "019d9449-8933-7212-a2c3-a6964804eb21",
        "input": [
            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "<permissions instructions>ok</permissions instructions>"}]},
            _make_user_msg("Initial task " + big),
            _make_fc("c1"),
            _make_fco("c1", "res1 " + big),
            _make_assistant_msg("step 1 " + big),
            _make_user_msg("Follow up " + big),
        ],
    }
    res0 = mgr.process_outgoing_request(
        body=init_body,
        session_pin_key=pin,
        codex_incremental=False,
        is_prewarm=False,
        upstream_url="wss://chatgpt.com/backend-api/codex/responses",
        headers={"authorization": "Bearer tok"},
    )
    assert res0["reset"] is False

    # Server response reports 55k prompt_tokens -> exceeds threshold AND triggers background prewarm!
    mgr.observe_response(
        session_pin_key=pin,
        response_id="resp_t1",
        prompt_tokens=55_000,
        output_items=[_make_fc("c2")],
    )
    # Wait briefly for background worker thread
    for _ in range(50):
        if mgr.stats_snapshot()["prewarmed_summaries"] >= 1:
            break
        import time
        time.sleep(0.02)
    assert called_models == ["gpt-5.4-mini"]

    # Next incremental delta turn carries output for c2 -> triggers chain reset!
    delta_body = {
        "model": "gpt-5.4",
        "previous_response_id": "resp_t1",
        "prompt_cache_key": "019d9449-8933-7212-a2c3-a6964804eb21",
        "input": [_make_fco("c2", "output of c2")],
    }
    res1 = mgr.process_outgoing_request(
        body=delta_body,
        session_pin_key=pin,
        codex_incremental=True,
        is_prewarm=False,
    )
    assert res1["reset"] is True
    assert res1["epoch"] == 1
    assert "gpt-5.4-mini" in res1["summary_mode"]
    assert "previous_response_id" not in delta_body
    assert delta_body["prompt_cache_key"] != "019d9449-8933-7212-a2c3-a6964804eb21"
    assert delta_body["instructions"] == "Base Codex instructions"
    assert delta_body["tools"][0]["name"] == "exec_command"
    # Verify leading developer harness item + compact summary + c2 call + c2 output are all preserved!
    assert delta_body["input"][0]["role"] == "developer"
    assert CHAIN_COMPACT_MARKER in json.dumps(delta_body["input"][1])
    assert any(it.get("type") == "function_call" and it.get("call_id") == "c2" for it in delta_body["input"])
    assert any(it.get("type") == "function_call_output" and it.get("call_id") == "c2" for it in delta_body["input"])


@pytest.mark.parametrize("rejection", [None, "http", "websocket"])
def test_mitm_pipeline_ws_codex_chain_reset_and_rollback(tmp_path: Path, monkeypatch, rejection) -> None:
    monkeypatch.setenv("FROSTBYTE_CODEX_CHAIN_RESET", "1")
    monkeypatch.setenv("FROSTBYTE_CODEX_CHAIN_RESET_TOKENS", "40000")
    monkeypatch.setenv("FROSTBYTE_CODEX_CHAIN_RESET_KEEP_RECENT", "1")
    monkeypatch.setenv("FROSTBYTE_CODEX_CHAIN_RESET_LLM", "0")

    mitm_dir = tmp_path / "mitm"
    pipe = MitmPipeline(mitm_dir)
    flow_meta: dict = {}
    cache_key = "019d9449-8933-7212-a2c3-a6964804eb21"
    big = "d" * 5000

    async def _run() -> None:
        # Turn 1: full history request
        req1 = {
            "type": "response.create",
            "model": "gpt-5.4",
            "instructions": "System rules",
            "tools": [{"type": "function", "name": "exec_command", "description": "run cmd"}],
            "prompt_cache_key": cache_key,
            "input": [
                {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "<permissions instructions>allow</permissions instructions>"}]},
                _make_user_msg("task 1 " + big),
                _make_fc("call_1"),
                _make_fco("call_1", "ok " + big),
                _make_assistant_msg("done 1 " + big),
                _make_user_msg("task 2 " + big),
            ],
        }
        await pipe.process_websocket_message(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            message_text=json.dumps(req1),
            from_client=True,
            flow_metadata=flow_meta,
            headers={"authorization": "Bearer abc"},
        )
        # Server completes Turn 1 with 52k input_tokens & a new function_call call_2
        resp1 = {
            "type": "response.completed",
            "response": {
                "id": "resp_ws_1",
                "model": "gpt-5.4",
                "output": [_make_fc("call_2")],
                "usage": {
                    "input_tokens": 52_000,
                    "input_tokens_details": {"cached_tokens": 40_000},
                    "output_tokens": 120,
                    "total_tokens": 52_120,
                },
            },
        }
        await pipe.process_websocket_message(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            message_text=json.dumps(resp1),
            from_client=False,
            flow_metadata=flow_meta,
        )

        # Turn 2: client sends tiny delta referencing previous_response_id=resp_ws_1
        req2 = {
            "type": "response.create",
            "model": "gpt-5.4",
            "previous_response_id": "resp_ws_1",
            "prompt_cache_key": cache_key,
            "input": [_make_fco("call_2", "result of call_2")],
        }
        rewritten = await pipe.process_websocket_message(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            message_text=json.dumps(req2),
            from_client=True,
            flow_metadata=flow_meta,
            headers={"authorization": "Bearer abc"},
        )
        assert rewritten is not None
        out_obj = json.loads(rewritten)
        assert out_obj["type"] == "response.create"
        assert "previous_response_id" not in out_obj
        assert out_obj["prompt_cache_key"] != cache_key
        assert out_obj["instructions"] == "System rules"
        assert out_obj["tools"][0]["name"] == "exec_command"
        assert CHAIN_COMPACT_MARKER in json.dumps(out_obj["input"])
        assert any(it.get("call_id") == "call_2" and it.get("type") == "function_call" for it in out_obj["input"])
        assert any(it.get("call_id") == "call_2" and it.get("type") == "function_call_output" for it in out_obj["input"])

        if rejection is not None:
            failure = {"type": "response.failed", "response": {"error": {"code": "invalid_request_error"}}}
            if rejection == "http":
                pipe.process_response(
                    host="chatgpt.com",
                    path="/backend-api/codex/responses",
                    status_code=400,
                    raw_text=json.dumps(failure),
                    metadata={"frostbyte_req": flow_meta["frostbyte_ws_req"]},
                )
            else:
                await pipe.process_websocket_message(
                    host="chatgpt.com",
                    path="/backend-api/codex/responses",
                    message_text=json.dumps(failure),
                    from_client=False,
                    flow_metadata=flow_meta,
                )
                assert "frostbyte_ws_req" not in flow_meta
            assert pipe._codex_chain_reset_disabled_reason
            assert pipe.codex_chain_manager.stats_snapshot()["max_epoch"] == 0
            assert MitmPipeline(mitm_dir).codex_chain_manager.stats_snapshot()["max_epoch"] == 0
            return

        # Simulate Turn 2 succeeding with compact prompt_tokens
        resp2 = {
            "type": "response.completed",
            "response": {
                "id": "resp_ws_2",
                "model": "gpt-5.4",
                "output": [_make_assistant_msg("all done!")],
                "usage": {"input_tokens": 9_500, "output_tokens": 45, "total_tokens": 9_545},
            },
        }
        await pipe.process_websocket_message(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            message_text=json.dumps(resp2),
            from_client=False,
            flow_metadata=flow_meta,
        )

        # Turn 3: subsequent delta turn keeps rotated prompt_cache_key even when client sends original key
        req3 = {
            "type": "response.create",
            "model": "gpt-5.4",
            "previous_response_id": "resp_ws_2",
            "prompt_cache_key": cache_key,
            "input": [_make_user_msg("next question")],
        }
        rewritten3 = await pipe.process_websocket_message(
            host="chatgpt.com",
            path="/backend-api/codex/responses",
            message_text=json.dumps(req3),
            from_client=True,
            flow_metadata=flow_meta,
            headers={"authorization": "Bearer abc"},
        )
        assert rewritten3 is not None
        out3 = json.loads(rewritten3)
        assert out3["previous_response_id"] == "resp_ws_2"
        assert out3["prompt_cache_key"] == out_obj["prompt_cache_key"]

    asyncio.run(_run())
    assert pipe.stats["codex_chain_resets"] == 1
    assert pipe.stats["compactions"] == 1
    if rejection is not None:
        return

    dash = collect_metrics(Config(data_dir=tmp_path), mitm_dir=mitm_dir)
    assert dash["mitm"]["codex_chain_resets"] == 1
    assert dash["mitm"]["compactions"] == 1
    assert dash["mitm"]["codex_chains"]["total_resets"] == 1
    assert dash["mitm"]["codex_chains"]["max_epoch"] == 1

def test_codex_delta_turn_with_small_developer_tag_is_incremental_and_preserves_transcript(tmp_path):
    """Mid-conversation delta turns with small developer tags must stay incremental and accumulate transcript."""
    from frostbyte.codex_adapter import parse_codex_request

    delta_body = {
        "model": "gpt-5.4",
        "previous_response_id": "resp_prev_123",
        "prompt_cache_key": "sess_delta_dev",
        "input": [
            {"type": "custom_tool_call_output", "call_id": "call_1", "output": "ok"},
            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "<command_sessions>none</command_sessions>"}]},
        ],
    }
    _wrapper, meta = parse_codex_request(delta_body, protocol="responses")
    assert meta["is_incremental"] is True

    mgr = CodexChainManager(
        mitm_dir=tmp_path,
        enabled=True,
        token_threshold=100_000,
        min_delta_turns=50,
        llm_enabled=False,
    )
    # Turn 1 seed with additional_tools and AGENTS.md user prefix
    seed_body = {
        "model": "gpt-5.4",
        "instructions": "Codex base instructions",
        "tools": [{"type": "function", "name": "exec_command", "description": "Run command"}],
        "prompt_cache_key": "sess_delta_dev",
        "input": [
            {"type": "additional_tools", "tools": [{"name": "exec", "description": "Execute"}]},
            _make_user_msg("# AGENTS.md instructions for repo\n<INSTRUCTIONS>Follow rules</INSTRUCTIONS>"),
            {"type": "message", "role": "developer", "content": "<permissions instructions>full</permissions instructions>"},
            _make_user_msg("Check repo status"),
        ],
    }
    res1 = mgr.process_outgoing_request(body=seed_body, session_pin_key="codex:sess_delta_dev", codex_incremental=False, is_prewarm=False)
    assert res1["reset"] is False
    st = mgr._states["codex:sess_delta_dev"]
    assert len(st.leading_context_items) == 3
    assert len(st.transcript) == 1

    # Turn 2 delta with small developer tag
    res2 = mgr.process_outgoing_request(body=delta_body, session_pin_key="codex:sess_delta_dev", codex_incremental=True, is_prewarm=False)
    assert res2["reset"] is False
    assert st.delta_turns == 1
    assert len(st.transcript) == 3


def test_codex_mid_session_without_harness_context_never_resets(tmp_path):
    """If FrostByte started mid-session and never saw instructions/tools/leading items, do not drop previous_response_id."""
    mgr = CodexChainManager(
        mitm_dir=tmp_path,
        enabled=True,
        token_threshold=20_000,
        min_delta_turns=4,
        keep_recent_turns=1,
        llm_enabled=False,
    )
    pin_key = "codex:sess_mid"
    for i in range(6):
        mgr.process_outgoing_request(
            body={
                "model": "gpt-5.4",
                "previous_response_id": f"resp_{i}",
                "prompt_cache_key": "sess_mid",
                "input": [
                    _make_user_msg(f"turn {i}"),
                    _make_fc(f"c_{i}"),
                    _make_fco(f"c_{i}", "out"),
                ],
            },
            session_pin_key=pin_key,
            codex_incremental=True,
            is_prewarm=False,
        )
    mgr.observe_response(
        session_pin_key=pin_key,
        response_id="resp_6",
        prompt_tokens=150_000,
        output_items=None,
    )

    req_body = {
        "model": "gpt-5.4",
        "previous_response_id": "resp_6",
        "prompt_cache_key": "sess_mid",
        "input": [_make_user_msg("turn 6")],
    }
    res = mgr.process_outgoing_request(
        body=req_body,
        session_pin_key=pin_key,
        codex_incremental=True,
        is_prewarm=False,
    )
    assert res["reset"] is False
    assert req_body["previous_response_id"] == "resp_6"


def test_codex_chain_sync_llm_summary_on_idle_reset_without_prewarm(tmp_path: Path) -> None:
    """When idle reset triggers without a prewarmed summary, sync LLM summary runs on the fly."""
    calls: list[dict[str, object]] = []
    usage_events: list[tuple[str, dict[str, int]]] = []

    def fake_llm(**kwargs):
        calls.append(kwargs)
        return (
            f"{CHAIN_COMPACT_MARKER} (model=gpt-6-luna)\nGoal: finish refactor\nFiles: src/app.py",
            "gpt-6-luna",
            {"input_tokens": 500, "output_tokens": 45},
        )

    mgr = CodexChainManager(
        tmp_path,
        token_threshold=200_000,
        min_delta_turns=50,
        idle_sec=300.0,
        keep_recent_turns=1,
        summary_model="gpt-6-luna",
        llm_enabled=True,
        llm_summarizer=fake_llm,
        on_llm_usage=lambda m, u: usage_events.append((m, u)),
    )
    pin = "codex:019d9449-8933-7212-a2c3-a6964804eb99"
    big = "z" * 4500
    init_body = {
        "model": "gpt-6.2-sol",
        "instructions": "Codex base instructions",
        "tools": [{"type": "function", "name": "exec_command", "description": "run shell"}],
        "prompt_cache_key": "019d9449-8933-7212-a2c3-a6964804eb99",
        "input": [
            _make_user_msg("Task 1 " + big),
            _make_assistant_msg("Done 1 " + big),
            _make_user_msg("Task 2 " + big),
            _make_assistant_msg("Done 2 " + big),
            _make_user_msg("Task 3 " + big),
        ],
    }
    mgr.process_outgoing_request(
        body=init_body,
        session_pin_key=pin,
        codex_incremental=False,
        is_prewarm=False,
        upstream_url="wss://chatgpt.com/backend-api/codex/responses",
        headers={"authorization": "Bearer tok"},
    )
    mgr.observe_response(
        session_pin_key=pin,
        response_id="resp_idle_1",
        prompt_tokens=35_000,
        output_items=[_make_assistant_msg("Idle checkpoint")],
    )
    assert len(calls) == 0  # below prewarm threshold, no prewarm ran

    delta_body = {
        "model": "gpt-6.2-sol",
        "previous_response_id": "resp_idle_1",
        "prompt_cache_key": "019d9449-8933-7212-a2c3-a6964804eb99",
        "input": [_make_user_msg("Back after break")],
    }
    res = mgr.process_outgoing_request(
        body=delta_body,
        session_pin_key=pin,
        codex_incremental=True,
        is_prewarm=False,
        upstream_url="wss://chatgpt.com/backend-api/codex/responses",
        headers={"authorization": "Bearer tok"},
        idle_seconds=400.0,
    )
    assert res["reset"] is True
    assert res["summary_mode"] == "llm-sync(gpt-6-luna)"
    assert res["cache_key_rotated"] is True
    assert "previous_response_id" not in delta_body
    assert len(calls) == 1
    assert calls[0]["active_model"] == "gpt-6.2-sol"
    assert usage_events == [("gpt-6-luna", {"input_tokens": 500, "output_tokens": 45})]
    assert "Goal: finish refactor" in json.dumps(delta_body["input"])


def test_summarize_codex_transcript_via_llm_fallbacks_and_caches_unsupported(monkeypatch) -> None:
    """If gpt-5.4-mini returns HTTP 400 model_not_found, fall back to gpt-6-luna and cache the skip."""
    import io
    import urllib.error
    import urllib.request
    from frostbyte import codex_chain_compactor as ccc

    ccc._UNSUPPORTED_MODELS_BY_HOST.clear()
    tried_models: list[str] = []

    class _FakeResp:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        def read(self) -> bytes:
            return self._payload

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    class _FakeOpener:
        def open(self, req, timeout=20.0):
            body = json.loads(req.data.decode("utf-8"))
            model = body["model"]
            tried_models.append(model)
            if model == "gpt-5.4-mini":
                raise urllib.error.HTTPError(
                    req.full_url,
                    400,
                    "Bad Request",
                    hdrs=None,
                    fp=io.BytesIO(b'{"detail":"The \'gpt-5.4-mini\' model is not supported."}'),
                )
            sse = (
                'data: {"type":"response.completed","response":{"output":[{"type":"message","content":[{"type":"output_text","text":"- Goal: fix Codex summary fallback on ChatGPT accounts\\n- Status: verified ok"}]}],"usage":{"input_tokens":20,"output_tokens":12}}}\n\n'
            ).encode("utf-8")
            return _FakeResp(sse)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **kw: _FakeOpener())

    items = [_make_user_msg("Fix summary"), _make_assistant_msg("Working on it")]
    text1, used1, usage1 = ccc.summarize_codex_transcript_via_llm(
        items=items,
        prior_summary="",
        upstream_url="wss://chatgpt.com/backend-api/codex/responses",
        headers={"authorization": "Bearer tok"},
        summary_model="gpt-5.4-mini",
        active_model="gpt-6.2-sol",
    )
    assert used1 == "gpt-6-luna"
    assert "fix Codex summary" in text1
    assert usage1 == {"input_tokens": 20, "output_tokens": 12}
    assert tried_models == ["gpt-5.4-mini", "gpt-6-luna"]

    tried_models.clear()
    text2, used2, _ = ccc.summarize_codex_transcript_via_llm(
        items=items,
        prior_summary="",
        upstream_url="wss://chatgpt.com/backend-api/codex/responses",
        headers={"authorization": "Bearer tok"},
        summary_model="gpt-5.4-mini",
        active_model="gpt-6.2-sol",
    )
    assert used2 == "gpt-6-luna"
    assert "fix Codex summary" in text2
    assert tried_models == ["gpt-6-luna"]
