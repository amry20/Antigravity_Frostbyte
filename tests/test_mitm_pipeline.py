"""Unit tests for MitmPipeline without mitmproxy."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from frostbyte.mitm_pipeline import MitmPipeline


def test_massive_latest_tool_response_externalized_on_first_mitm_send(tmp_path: Path) -> None:
    (tmp_path / "shaping_config.json").write_text(json.dumps({
        "externalize_large_responses": True, "externalize_min_bytes": 32768,
        "externalize_preserve_latest": True, "model_condense_enabled": False,
        "auto_compact": False,
    }), encoding="utf-8")
    huge = "\n".join(f"massive_{i:04d}: " + "M" * 90 for i in range(1200))
    assert len(huge.encode("utf-8")) > 80 * 1024
    payload = {
        "model": "gemini-2.5-pro",
        "systemInstruction": {"parts": [{"text": "Conversation ID: massive-mitm-first-send"}]},
        "contents": [
            {"role": "user", "parts": [{"text": "Run the probe"}]},
            {"role": "model", "parts": [{"functionCall": {"name": "run_command", "args": {"CommandLine": "probe"}}}]},
            {"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"output": huge}}}]},
        ],
    }
    pipe = MitmPipeline(mitm_dir=tmp_path)

    def send():
        raw = json.dumps(payload)
        result = asyncio.run(pipe.process_request(
            host="generativelanguage.googleapis.com",
            path="/v1beta/models/gemini-2.5-pro:generateContent",
            headers={"Content-Type": "application/json"}, raw_text=raw,
        ))
        return json.loads(result.rewritten_text or raw)

    first = send()
    stub = first["contents"][2]
    assert "[frostbyte: archived in ContextStore source #" in json.dumps(stub)
    assert len(json.dumps(stub).encode("utf-8")) < 8192
    assert "EXTERNALIZE-RESP count=1" in (tmp_path / "debug.jsonl").read_text(encoding="utf-8")
    assert payload["contents"][2]["parts"][0]["functionResponse"]["response"]["output"] == huge
    payload["contents"] += [{"role": "model", "parts": [{"text": "Done."}]},
                            {"role": "user", "parts": [{"text": "Continue"}]}]
    second = send()
    assert second["contents"][2] == stub


def test_mitm_pipeline_ignores_unrelated_host(tmp_path: Path) -> None:
    pipe = MitmPipeline(mitm_dir=tmp_path)
    out = asyncio.run(
        pipe.process_request(
            host="example.com",
            path="/v1/generateContent",
            headers={"content-type": "application/json"},
            raw_text='{"contents": [{"role": "user", "parts": [{"text": "hi"}]}]}',
        )
    )
    assert out.rewritten_text is None
    assert out.metadata == {}


def test_mitm_pipeline_quota_capture_and_usage_tracking(tmp_path: Path) -> None:
    pipe = MitmPipeline(mitm_dir=tmp_path)

    quota_req = asyncio.run(
        pipe.process_request(
            host="cloudcode-pa.googleapis.com",
            path="/v1internal:retrieveUserQuotaSummary",
            headers={"content-type": "application/json"},
            raw_text="{}",
        )
    )
    assert quota_req.metadata.get("frostbyte_quota_endpoint") == "/v1internal:retrieveUserQuotaSummary"

    quota_resp = pipe.process_response(
        host="cloudcode-pa.googleapis.com",
        path="/v1internal:retrieveUserQuotaSummary",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_text=json.dumps({"models": [{"model": "gemini-2.5-pro", "remainingFraction": 0.75}]}),
        metadata=quota_req.metadata,
    )
    assert quota_resp.rewritten_text is None
    assert (tmp_path / "quota_state.json").is_file()


def test_mitm_pipeline_processes_generate_content_and_records_usage(tmp_path: Path) -> None:
    pipe = MitmPipeline(mitm_dir=tmp_path)
    payload = {
        "model": "gemini-2.5-pro",
        "contents": [
            {"role": "user", "parts": [{"text": "hello"}]},
            {"role": "model", "parts": [{"text": "world"}]},
        ],
    }
    req_out = asyncio.run(
        pipe.process_request(
            host="generativelanguage.googleapis.com",
            path="/v1beta/models/gemini-2.5-pro:generateContent",
            headers={"Content-Type": "application/json"},
            raw_text=json.dumps(payload),
        )
    )
    assert "frostbyte_req" in req_out.metadata

    resp_bytes = json.dumps(
        {
            "usageMetadata": {
                "promptTokenCount": 120,
                "candidatesTokenCount": 30,
                "cachedContentTokenCount": 80,
                "totalTokenCount": 150,
            }
        }
    ).encode("utf-8")
    resp_out = pipe.process_response(
        host="generativelanguage.googleapis.com",
        path="/v1beta/models/gemini-2.5-pro:generateContent",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=resp_bytes,
        metadata=req_out.metadata,
    )
    assert resp_out.usage_entry is not None
    assert resp_out.usage_entry["prompt_tokens"] == 120
    assert resp_out.usage_entry["cached_tokens"] == 80
    assert (tmp_path / "usage.jsonl").is_file()


def test_mitm_pipeline_processes_json_when_content_type_missing(tmp_path: Path) -> None:
    pipe = MitmPipeline(mitm_dir=tmp_path)
    payload = {
        "contents": [
            {"role": "user", "parts": [{"text": "hello"}]},
            {"role": "model", "parts": [{"text": "hi"}]},
        ]
    }
    req_out = asyncio.run(
        pipe.process_request(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:streamGenerateContent",
            headers={},
            raw_text=json.dumps(payload),
        )
    )
    assert "frostbyte_req" in req_out.metadata
    assert req_out.metadata["frostbyte_req"]["messages"] == 2


def test_mitm_pipeline_records_rewrite_ms_session_id_and_rotates_logs(tmp_path: Path) -> None:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    import analyze_cache  # noqa: E402
    from frostbyte.mitm_pipeline import _DEBUG_LOG_MAX_BYTES

    pipe = MitmPipeline(mitm_dir=tmp_path)

    # Deduplicated seen_paths logging
    pipe.log_seen_path("POST", "daily-cloudcode-pa.googleapis.com", "/v1internal:streamGenerateContent?alt=sse")
    pipe.log_seen_path("POST", "daily-cloudcode-pa.googleapis.com", "/v1internal:streamGenerateContent?alt=sse")
    seen_lines = (tmp_path / "seen_paths.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(seen_lines) == 1

    # Debug log rotation when oversized
    dbg = tmp_path / "debug.jsonl"
    dbg.write_bytes(b"x" * (_DEBUG_LOG_MAX_BYTES + 16))
    pipe._debug_write_count = 0
    pipe._log_debug("rotated-check")
    assert (tmp_path / "debug.jsonl.1").is_file()
    assert "rotated-check" in dbg.read_text(encoding="utf-8")

    # rewrite_ms and session_id in usage_entry
    payload = {
        "model": "gemini-2.5-pro",
        "contents": [
            {"role": "user", "parts": [{"text": "pin-conv-123456"}]},
            {"role": "model", "parts": [{"text": "ok"}]},
        ],
    }
    req_out = asyncio.run(
        pipe.process_request(
            host="generativelanguage.googleapis.com",
            path="/v1beta/models/gemini-2.5-pro:generateContent",
            headers={"Content-Type": "application/json"},
            raw_text=json.dumps(payload),
        )
    )
    req_meta = req_out.metadata["frostbyte_req"]
    assert isinstance(req_meta["rewrite_ms"], float)
    assert req_meta["rewrite_ms"] >= 0.0
    assert len(req_meta["session_id"]) == 12

    resp_bytes = json.dumps(
        {
            "usageMetadata": {
                "promptTokenCount": 200,
                "candidatesTokenCount": 20,
                "cachedContentTokenCount": 150,
                "totalTokenCount": 220,
            }
        }
    ).encode("utf-8")
    resp_out = pipe.process_response(
        host="generativelanguage.googleapis.com",
        path="/v1beta/models/gemini-2.5-pro:generateContent",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=resp_bytes,
        metadata=req_out.metadata,
    )
    assert resp_out.usage_entry is not None
    assert resp_out.usage_entry["session_id"] == req_meta["session_id"]
    assert resp_out.usage_entry["rewrite_ms"] == req_meta["rewrite_ms"]

    # analyze_cache attributes ttl_gap before tail_rewrite and groups by session_id
    usage_rows = [
        {
            "ts": "2026-12-11T10:00:00Z",
            "model": "gemini-2.5-pro",
            "session_id": "sessA",
            "status_code": 200,
            "messages": 4,
            "prompt_tokens": 10000,
            "cached_tokens": 9000,
            "tools_hash": "t1",
            "sys_hash": "s1",
            "tail_rewritten": False,
        },
        {
            "ts": "2026-12-11T10:01:00Z",
            "model": "gemini-2.5-pro",
            "session_id": "sessB",
            "status_code": 200,
            "messages": 2,
            "prompt_tokens": 5000,
            "cached_tokens": 0,
            "tools_hash": "t2",
            "sys_hash": "s2",
            "tail_rewritten": False,
        },
        {
            "ts": "2026-12-11T10:10:00Z",
            "model": "gemini-2.5-pro",
            "session_id": "sessA",
            "status_code": 200,
            "messages": 6,
            "prompt_tokens": 12000,
            "cached_tokens": 0,
            "tools_hash": "t1",
            "sys_hash": "s1",
            "tail_rewritten": True,
        },
    ]
    res = analyze_cache.analyze(usage_rows, [], ttl=300)
    assert res["causes"]["first_turn_of_model"] == 2
    assert res["causes"]["ttl_gap"] == 1
    assert res["causes"]["tail_rewrite"] == 0


def test_defer_component_changes_preserves_running_session_prefix(tmp_path: Path) -> None:
    cfg_path = tmp_path / "shaping_config.json"
    cfg_path.write_text(
        json.dumps({"disabled_prompt_components": [], "defer_component_changes": True}),
        encoding="utf-8",
    )
    pipe = MitmPipeline(mitm_dir=tmp_path)

    def _make_payload(session_seed: str, messages: list[dict[str, object]]) -> str:
        return json.dumps({
            "model": "gemini-4-hydrogen",
            "request": {
                "systemInstruction": {
                    "parts": [{"text": f"Core instructions.\nSession {session_seed}"}]
                },
                "tools": [
                    {
                        "functionDeclarations": [
                            {"name": "keep_tool", "description": "Keep me", "parameters": {"type": "OBJECT"}},
                            {"name": "optional_tool", "description": "Optional tool desc", "parameters": {"type": "OBJECT"}},
                        ]
                    }
                ],
                "contents": messages,
            },
        })

    # Turn 1 of Session A: optional_tool is active (may pass through unrewritten)
    msg_a1 = [{"role": "user", "parts": [{"text": "Session seed A_UNIQUE_SEED_1: turn 1"}]}]
    raw_a1 = _make_payload("A_UNIQUE_SEED_1", msg_a1)
    out_a1 = asyncio.run(
        pipe.process_request(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:streamGenerateContent?alt=sse",
            headers={"content-type": "application/json"},
            raw_text=raw_a1,
        )
    )
    assert "frostbyte_req" in out_a1.metadata
    assert "optional_tool" in (out_a1.rewritten_text or raw_a1)

    # Mutate shaping_config.json mid-session to disable optional_tool (bump mtime so _refresh_shaping_config reloads)
    import os
    import time
    cfg_path.write_text(
        json.dumps({"disabled_prompt_components": ["tool:optional_tool"], "defer_component_changes": True}),
        encoding="utf-8",
    )
    future = time.time() + 5.0
    os.utime(cfg_path, (future, future))

    # Simulate proxy restart (new MitmPipeline instance) + Turn 2 of Session A:
    # optional_tool must remain intact via persisted strip_pins.json
    pipe = MitmPipeline(mitm_dir=tmp_path)
    msg_a2 = msg_a1 + [
        {"role": "model", "parts": [{"text": "ok"}]},
        {"role": "user", "parts": [{"text": "turn 2"}]},
    ]
    raw_a2 = _make_payload("A_UNIQUE_SEED_1", msg_a2)
    out_a2 = asyncio.run(
        pipe.process_request(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:streamGenerateContent?alt=sse",
            headers={"content-type": "application/json"},
            raw_text=raw_a2,
        )
    )
    assert "frostbyte_req" in out_a2.metadata
    assert "optional_tool" in (out_a2.rewritten_text or raw_a2)

    # Turn 1 of new Session B: picks up disabled_prompt_components immediately
    raw_b1 = _make_payload("B_UNIQUE_SEED_2", [{"role": "user", "parts": [{"text": "Session seed B_UNIQUE_SEED_2: turn 1"}]}])
    out_b1 = asyncio.run(
        pipe.process_request(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:streamGenerateContent?alt=sse",
            headers={"content-type": "application/json"},
            raw_text=raw_b1,
        )
    )
    assert "frostbyte_req" in out_b1.metadata
    assert out_b1.rewritten_text is not None
    assert "optional_tool" not in out_b1.rewritten_text


def test_transient_400_after_proven_200_does_not_disable_shaping_or_stripping(tmp_path: Path) -> None:
    """A single transient 400 after prior 200 successes must not globally disable shaping or stripping."""
    import time

    pipe = MitmPipeline(mitm_dir=tmp_path)
    meta = {
        "frostbyte_req": {
            "host": "daily-cloudcode-pa.googleapis.com",
            "path": "/v1internal:streamGenerateContent?alt=sse",
            "method": "POST",
            "model": "gemini-4-neon",
            "turn_kind": "routine_tool",
            "is_helper": False,
            "is_checkpoint": False,
            "budget_shaped": True,
            "shaping_reason": "maxOutputTokens:262144->16384",
            "stripped_count": 24,
            "stripped_ids": ["tool:swarm", "sys:subagents"],
            "messages": 6,
            "rewrite_ms": 1.0,
            "session_id": "sess12345678",
            "start_mono": time.monotonic(),
            "ts": "2026-12-21T12:00:00Z",
            "thinking_budget_req": None,
            "thinking_level_req": "MEDIUM",
            "max_output_tokens_req": 16384,
            "mitm_rewritten": True,
            "sys_hash": "s1",
            "tools_hash": "t1",
            "gen_hash": "g1",
            "context_config_hash": "c1",
        }
    }
    ok_body = json.dumps({
        "usageMetadata": {
            "promptTokenCount": 50000,
            "candidatesTokenCount": 100,
            "cachedContentTokenCount": 45000,
            "totalTokenCount": 50100,
        }
    }).encode("utf-8")
    # 1. Proven 200 increments success counters
    pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=ok_body,
        metadata=meta,
    )
    assert pipe._shaping_succeeded_count == 1
    assert pipe._strip_succeeded_count == 1

    # 2. Subsequent transient 400 must NOT disable shaping or stripping globally
    pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=400,
        headers={"content-type": "application/json"},
        raw_content=b'{"error":{"code":400,"message":"transient"}}',
        metadata=meta,
    )
    assert pipe._shaping_disabled_reason == ""
    assert pipe._strip_disabled_reason == ""

    # 3. Fresh pipeline with 0 prior 200s STILL auto-disables on first 400
    fresh_pipe = MitmPipeline(mitm_dir=tmp_path / "fresh")
    fresh_pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=400,
        headers={"content-type": "application/json"},
        raw_content=b'{"error":{"code":400,"message":"unsupported"}}',
        metadata=meta,
    )
    assert fresh_pipe._shaping_disabled_reason != ""
    assert fresh_pipe._strip_disabled_reason != ""


def test_sys_pin_defers_mid_session_user_rules_edit_and_diagnoses_system_changed(tmp_path: Path) -> None:
    cfg_path = tmp_path / "shaping_config.json"
    cfg_path.write_text(
        json.dumps({"pin_system_instruction": True, "defer_component_changes": True}),
        encoding="utf-8",
    )
    pipe = MitmPipeline(mitm_dir=tmp_path)

    conv_id = "49b219fd-d7eb-4aca-a470-ec5707b44e55"

    def _make_req(rule_text: str, messages: list[dict[str, object]]) -> str:
        sys_text = (
            f"<user_rules>\n<RULE[user_global]>\n{rule_text}\n</RULE[user_global]>\n</user_rules>\n"
            f"<user_information>\nActive Workspaces:\n- d:\\Super RTK\nConversation ID: {conv_id}\n</user_information>"
        )
        return json.dumps({
            "model": "gemini-4-carbon-medium",
            "request": {
                "systemInstruction": {"parts": [{"text": sys_text}]},
                "contents": messages,
            },
        })

    def _sse_usage(prompt_toks: int, cached_toks: int) -> bytes:
        chunk = {
            "response": {
                "modelVersion": "gemini-4-carbon",
                "candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}, "finishReason": "STOP"}],
                "usageMetadata": {
                    "promptTokenCount": prompt_toks,
                    "cachedContentTokenCount": cached_toks,
                    "candidatesTokenCount": 20,
                    "totalTokenCount": prompt_toks + 20,
                },
            }
        }
        return f"data: {json.dumps(chunk)}\n\n".encode("utf-8")

    # Turn 1: pins rule v1 and warms cache
    msgs1 = [{"role": "user", "parts": [{"text": "Start task"}]}]
    out1 = asyncio.run(
        pipe.process_request(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:streamGenerateContent?alt=sse",
            headers={"content-type": "application/json"},
            raw_text=_make_req("Rule v1", msgs1),
        )
    )
    sys_hash_v1 = out1.metadata["frostbyte_req"]["sys_hash"]
    pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "text/event-stream"},
        raw_content=_sse_usage(120_000, 116_000),
        metadata=out1.metadata,
    )

    # Turn 2 (warm mid-session): AGENTS.md / user_rules edited on disk -> MUST defer & preserve sys_hash!
    msgs2 = msgs1 + [
        {"role": "model", "parts": [{"text": "ok"}]},
        {"role": "user", "parts": [{"text": "Follow up"}]},
    ]
    out2 = asyncio.run(
        pipe.process_request(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:streamGenerateContent?alt=sse",
            headers={"content-type": "application/json"},
            raw_text=_make_req("Rule v2 edited mid-session", msgs2),
        )
    )
    assert out2.metadata["frostbyte_req"]["sys_hash"] == sys_hash_v1
    assert out2.rewritten_text is not None
    assert "Rule v1" in out2.rewritten_text
    assert "Rule v2" not in out2.rewritten_text

    # Turn 3: if defer_component_changes=False and sys_hash changes causing cached=0,
    # cache_drop_reason MUST be diagnosed as "system_changed" (not None)!
    pipe.defer_component_changes = False
    msgs3 = msgs2 + [
        {"role": "model", "parts": [{"text": "ok2"}]},
        {"role": "user", "parts": [{"text": "Third turn"}]},
    ]
    out3 = asyncio.run(
        pipe.process_request(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:streamGenerateContent?alt=sse",
            headers={"content-type": "application/json"},
            raw_text=_make_req("Rule v3 forced refresh", msgs3),
        )
    )
    assert out3.metadata["frostbyte_req"]["sys_hash"] != sys_hash_v1
    pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "text/event-stream"},
        raw_content=_sse_usage(121_500, 0),
        metadata=out3.metadata,
    )
    usage_lines = [
        json.loads(ln)
        for ln in (tmp_path / "usage.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert usage_lines[-1]["cache_drop_reason"] == "system_changed"


def test_mid_session_msg0_mutation_diagnosed_as_msg0_changed(tmp_path: Path) -> None:
    """When contents[0] mutates mid-session while msg[1:] continues, diagnose msg[0]_changed (not None)."""
    pipe = MitmPipeline(mitm_dir=tmp_path)

    def _make_req(msg0_text: str, tail_msgs: list[dict]) -> str:
        return json.dumps({
            "model": "gemini-4-neon",
            "request": {
                "systemInstruction": {"parts": [{"text": "Conversation ID: msg0-diag-1\nStatic system"}]},
                "contents": [{"role": "user", "parts": [{"text": msg0_text}]}] + tail_msgs,
            },
        })

    def _sse_usage(pt: int, ct: int) -> bytes:
        evt = {
            "response": {
                "candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": pt, "cachedContentTokenCount": ct, "candidatesTokenCount": 10, "totalTokenCount": pt + 10},
            }
        }
        return f"data: {json.dumps(evt)}\n\n".encode("utf-8")

    shared_tail = [
        {"role": "model", "parts": [{"text": "step 1 reply"}]},
        {"role": "user", "parts": [{"text": "step 2 follow up"}]},
    ]
    out1 = asyncio.run(
        pipe.process_request(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:streamGenerateContent?alt=sse",
            headers={"content-type": "application/json"},
            raw_text=_make_req("Original root prompt v1", shared_tail),
        )
    )
    pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "text/event-stream"},
        raw_content=_sse_usage(120_000, 118_000),
        metadata=out1.metadata,
    )

    # Turn 2: contents[0] mutates to a brand-new hash while shared_tail continues & grows
    msgs2_tail = shared_tail + [
        {"role": "model", "parts": [{"text": "step 2 reply"}]},
        {"role": "user", "parts": [{"text": "step 3 follow up"}]},
    ]
    out2 = asyncio.run(
        pipe.process_request(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:streamGenerateContent?alt=sse",
            headers={"content-type": "application/json"},
            raw_text=_make_req("Mutated root prompt v2", msgs2_tail),
        )
    )
    pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "text/event-stream"},
        raw_content=_sse_usage(121_000, 0),
        metadata=out2.metadata,
    )
    usage_lines = [
        json.loads(ln)
        for ln in (tmp_path / "usage.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert usage_lines[-1]["cache_drop_reason"] == "msg[0]_changed"

