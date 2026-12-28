"""Tests for minimal non-mutating wire cache telemetry and per-DNA ROI tracking."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from frostbyte.byom.config import BYOMModelConfig, BYOMProviderConfig
from frostbyte.byom.gateway import _append_byom_usage
from frostbyte.byom.router import ResolvedTarget
from frostbyte.context_store import ContextStore
from frostbyte.dna_telemetry import (
    observe_byom_wire_payload,
    observe_gemini_wire_payload,
    summarize_wire_cache_stability,
)
from frostbyte.mitm_pipeline import MitmPipeline
from frostbyte.mitm_summarizer import _sqz_compact_response_part


def test_byom_wire_observer_stable_prefix_ignores_growing_tail_and_never_mutates() -> None:
    secret_sentinel = "SECRET_PROMPT_CONTENT_NEVER_LOG_ME_9981"
    turn1 = {
        "model": "gpt-6.2-sol",
        "instructions": f"System instructions {secret_sentinel}",
        "tools": [{"type": "function", "name": "fb_read_slices"}],
        "prompt_cache_key": "sess-1",
        "reasoning": {"effort": "medium", "summary": "auto"},
        "input": [
            {"role": "user", "content": f"Anchor prompt {secret_sentinel}"},
            {"role": "assistant", "content": "Working on turn 1"},
        ],
    }
    turn2 = {
        **turn1,
        "input": [
            *turn1["input"],
            {"role": "user", "content": "Follow-up turn 2 growing tail"},
            {"role": "assistant", "content": "Another long response in growing tail"},
        ],
    }
    b1 = json.dumps(turn1, separators=(",", ":")).encode("utf-8")
    b2 = json.dumps(turn2, separators=(",", ":")).encode("utf-8")
    b1_copy = bytes(b1)

    t1 = observe_byom_wire_payload(b1, dialect="openai-responses")
    t2 = observe_byom_wire_payload(b2, dialect="openai-responses")

    assert b1 == b1_copy  # Zero mutation
    assert secret_sentinel not in json.dumps(t1)  # Zero prompt retention
    assert t1["wire_prefix_hash"] == t2["wire_prefix_hash"]
    assert t1["wire_static_hash"] == t2["wire_static_hash"]
    assert t1["wire_root_msg_hash"] == t2["wire_root_msg_hash"]
    assert t1["wire_reasoning_effort"] == "medium"
    assert t1["wire_reasoning_summary"] == "auto"

    # Mutating instructions changes static & prefix hash, NOT root msg hash
    turn_sys_drift = {**turn2, "instructions": "Mutated system instructions"}
    t_sys = observe_byom_wire_payload(
        json.dumps(turn_sys_drift, separators=(",", ":")).encode("utf-8"),
        dialect="openai-responses",
    )
    assert t_sys["wire_prefix_hash"] != t1["wire_prefix_hash"]
    assert t_sys["wire_static_hash"] != t1["wire_static_hash"]
    assert t_sys["wire_root_msg_hash"] == t1["wire_root_msg_hash"]

    # Mutating input[0] changes root & prefix hash, NOT static hash
    turn_root_drift = {
        **turn2,
        "input": [{"role": "user", "content": "Mutated anchor"}, *turn2["input"][1:]],
    }
    t_root = observe_byom_wire_payload(
        json.dumps(turn_root_drift, separators=(",", ":")).encode("utf-8"),
        dialect="openai-responses",
    )
    assert t_root["wire_prefix_hash"] != t1["wire_prefix_hash"]
    assert t_root["wire_static_hash"] == t1["wire_static_hash"]
    assert t_root["wire_root_msg_hash"] != t1["wire_root_msg_hash"]

    # Key order drift inside static tools MUST change wire_static_hash (sort_keys=False)
    turn_key_order = {
        **turn1,
        "tools": [{"name": "fb_read_slices", "type": "function"}],
    }
    t_ord = observe_byom_wire_payload(
        json.dumps(turn_key_order, separators=(",", ":")).encode("utf-8"),
        dialect="openai-responses",
    )
    assert t_ord["wire_static_hash"] != t1["wire_static_hash"]
    assert t_ord["wire_prefix_hash"] != t1["wire_prefix_hash"]


def test_byom_wire_observer_openai_chat_and_anthropic_dialects() -> None:
    chat_p1 = {
        "model": "gpt-4.1",
        "reasoning_effort": "high",
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "root"},
        ],
    }
    chat_p2 = {
        **chat_p1,
        "messages": [*chat_p1["messages"], {"role": "assistant", "content": "tail"}],
    }
    c1 = observe_byom_wire_payload(json.dumps(chat_p1).encode("utf-8"), dialect="openai-chat")
    c2 = observe_byom_wire_payload(json.dumps(chat_p2).encode("utf-8"), dialect="openai-chat")
    assert c1["wire_prefix_hash"] == c2["wire_prefix_hash"]
    assert c1["wire_reasoning_effort"] == "high"

    anth_p1 = {
        "system": [{"type": "text", "text": "sys"}],
        "thinking": {"type": "enabled", "budget_tokens": 2048},
        "messages": [{"role": "user", "content": "root"}],
    }
    anth_p2 = {
        **anth_p1,
        "messages": [*anth_p1["messages"], {"role": "assistant", "content": "tail"}],
    }
    a1 = observe_byom_wire_payload(json.dumps(anth_p1).encode("utf-8"), dialect="anthropic-messages")
    a2 = observe_byom_wire_payload(json.dumps(anth_p2).encode("utf-8"), dialect="anthropic-messages")
    assert a1["wire_prefix_hash"] == a2["wire_prefix_hash"]
    assert a1["wire_reasoning_effort"] == "enabled:2048"

    anth_off = {**anth_p1, "thinking": {"type": "disabled"}}
    a_off = observe_byom_wire_payload(json.dumps(anth_off).encode("utf-8"), dialect="anthropic-messages")
    assert a_off["wire_reasoning_effort"] == "disabled"


def test_gemini_wire_observer_and_pipeline_usage_emission(tmp_path: Path) -> None:
    secret_sentinel = "GEMINI_SECRET_DO_NOT_LEAK_4412"
    req1 = {
        "model": "models/gemini-4-neon",
        "request": {
            "systemInstruction": {"parts": [{"text": f"You are FrostByte {secret_sentinel}"}]},
            "tools": [{"functionDeclarations": [{"name": "fb_search"}]}],
            "generationConfig": {"thinkingConfig": {"thinkingLevel": "LOW", "includeThoughts": False}},
            "contents": [
                {"role": "user", "parts": [{"text": f"Task root {secret_sentinel}"}]},
                {"role": "model", "parts": [{"text": "Step 1"}]},
            ],
        },
    }
    req2 = {
        "model": "models/gemini-4-neon",
        "request": {
            **req1["request"],
            "contents": [
                *req1["request"]["contents"],
                {"role": "user", "parts": [{"text": "Turn 2 growing tail"}]},
            ],
        },
    }
    w1 = observe_gemini_wire_payload(req1)
    w2 = observe_gemini_wire_payload(req2)
    assert secret_sentinel not in json.dumps(w1)
    assert w1["wire_prefix_hash"] == w2["wire_prefix_hash"]
    assert w1["wire_reasoning_effort"] == "low"
    assert w1["wire_thinking_config"] == {"thinkingLevel": "LOW", "includeThoughts": False}

    pipe = MitmPipeline(mitm_dir=tmp_path)
    for idx, req in enumerate((req1, req2), 1):
        body_text = json.dumps(req)
        outcome = asyncio.run(
            pipe.process_request(
                host="cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                headers={"x-session-id": "sess-gem-1"},
                raw_text=body_text,
            )
        )
        resp_body = json.dumps({
            "response": {
                "usageMetadata": {
                    "promptTokenCount": 10000 + idx * 500,
                    "cachedContentTokenCount": 9500 if idx > 1 else 0,
                    "candidatesTokenCount": 120,
                    "totalTokenCount": 10120 + idx * 500,
                }
            }
        }).encode("utf-8")
        pipe.process_response(
            host="cloudcode-pa.googleapis.com",
            path="/v1internal:streamGenerateContent?alt=sse",
            status_code=200,
            headers={"content-type": "application/json"},
            raw_content=resp_body,
            metadata=outcome.metadata,
        )

    usage_text = (tmp_path / "usage.jsonl").read_text(encoding="utf-8")
    usage_rows = [json.loads(ln) for ln in usage_text.splitlines() if ln.strip()]
    assert len(usage_rows) == 2
    assert usage_rows[0]["wire_prefix_hash"] == usage_rows[1]["wire_prefix_hash"]
    assert usage_rows[0]["wire_reasoning_effort"] == "low"
    assert usage_rows[0]["wire_thinking_config"] == {"thinkingLevel": "LOW", "includeThoughts": False}
    assert secret_sentinel not in usage_text


def test_byom_usage_writes_wire_telemetry_and_baseline_stability(tmp_path: Path) -> None:
    prov = BYOMProviderConfig(
        id="chatgpt",
        name="ChatGPT",
        base_url="https://chatgpt.com/backend-api/codex",
        dialect="openai-responses",
    )
    model = BYOMModelConfig(id="gpt-6.2-sol", name="GPT 6.2")
    target = ResolvedTarget(provider=prov, model=model, reason="direct")

    p1 = json.dumps({
        "instructions": "sys",
        "reasoning": {"effort": "medium", "summary": "auto"},
        "input": [{"role": "user", "content": "root"}],
    }).encode("utf-8")
    p2 = json.dumps({
        "instructions": "sys",
        "reasoning": {"effort": "medium", "summary": "auto"},
        "input": [{"role": "user", "content": "root"}, {"role": "assistant", "content": "tail"}],
    }).encode("utf-8")
    p3_drift = json.dumps({
        "instructions": "sys-mutated",
        "reasoning": {"effort": "high", "summary": "auto"},
        "input": [{"role": "user", "content": "root"}, {"role": "assistant", "content": "tail2"}],
    }).encode("utf-8")
    p4_compact = json.dumps({
        "instructions": "sys-mutated",
        "reasoning": {"effort": "high", "summary": "auto"},
        "input": [{"role": "user", "content": "post-compact-anchor"}],
    }).encode("utf-8")

    class _FakeOpt:
        turn_kind = "routine_tool"
        messages = 2
        budget_shaped = False
        shaping_reason = ""
        thinking_budget_req = None
        thinking_level_req = None
        max_output_tokens_req = None
        mitm_rewritten = False
        compacted = False
        compact_boundary = 0
        stripped_count = 0
        stripped_chars = 0
        raw_bytes = 500
        wire_bytes = 500
        rewrite_ms = 1.0
        session_key = "sid:byom-1"
        sys_hash = "aaa"
        tools_hash = "bbb"
        tail_rewritten = False
        context_config_hash = "ccc"
        limitations: list[str] = []
        stage_errors: list[str] = []
        expired_saved_chars = 0
        system_pin_action = "noop"

    for i, (raw_p, is_comp, n_msg) in enumerate(((p1, False, 2), (p2, False, 4), (p3_drift, False, 6), (p4_compact, True, 2)), 1):
        opt = _FakeOpt()
        opt.messages = n_msg
        opt.compacted = is_comp
        wt = observe_byom_wire_payload(raw_p, dialect="openai-responses")
        _append_byom_usage(
            tmp_path,
            target=target,
            usage={"prompt_tokens": 5000 + i * 200, "cached_tokens": 4800 if i > 1 else 0, "candidates_tokens": 100},
            elapsed_ms=250,
            status_code=200,
            opt=opt,  # type: ignore[arg-type]
            upstream_bytes=len(raw_p),
            wire_telemetry=wt,
        )

    summary = summarize_wire_cache_stability(tmp_path / "usage.jsonl")
    assert summary["observed_turns"] == 4
    # Turn 4 is compacted reset, so only (1->2) and (2->3) are mid-session comparisons
    assert summary["prefix_comparisons"] == 2
    assert summary["prefix_drifts"] == 1
    assert summary["static_drifts"] == 1
    assert summary["root_msg_drifts"] == 0
    assert summary["reasoning_drifts"] == 1
    assert summary["by_provider"]["byom"]["reasoning_values"] == {"medium": 2, "high": 2}


def test_dna_roi_counters_and_source_id_reread_correlation(tmp_path: Path) -> None:
    store = ContextStore(tmp_path / "context.db")

    # 1) Dense elision archived -> applied with source_id -> correlated reread via record_ref_expand
    dense_js = ("function a(b,c){return b+c;}" * 80) + "const VERDICT='DENY_SYNTHETIC';"
    part_dense = {"functionResponse": {"name": "read_file", "response": {"output": dense_js}}}
    compacted = _sqz_compact_response_part(part_dense, context_store=store, tool_name="read_file")
    assert compacted is not None
    sid = compacted["functionResponse"]["response"]["source_id"]
    assert isinstance(sid, int) and sid > 0

    # Simulate model expanding the archived source_id via fb_search
    assert store.record_ref_expand(sid, via="fb_search", session_id="s1") is True

    # 2) CSV lossless JSON array -> applied (and sqz_json_compact compacts whitespace first)
    rows = [{"id": i, "name": f"worker_{i}", "status": "ok", "latency_ms": 10 + i} for i in range(15)]
    part_json = {"functionResponse": {"name": "run_command", "response": {"output": json.dumps(rows)}}}
    comp_json = _sqz_compact_response_part(part_json, context_store=store, tool_name="run_command")
    assert comp_json is not None

    # 3) Presend BM25 chunk replacement -> applied with source_id -> correlated reread
    long_log = "\n".join(f"line {i}: worker step result ok payload_data_{i}" for i in range(200))
    bm25_res = store.replace_output_with_bm25_chunks(
        long_log,
        query_hint="worker step result",
        label="presend:run_command",
        trigger_bytes=512,
        return_budget=400,
    )
    assert bm25_res is not None
    assert store.record_ref_expand(bm25_res["source_id"], via="fb_read_slices", session_id="s1") is True

    roi = store.dna_roi_summary(days=7)
    by_dna = roi["by_dna"]

    assert by_dna["sqz_dense_elision"]["applied"] == 1
    assert by_dna["sqz_dense_elision"]["recoverable_applied"] == 1
    assert by_dna["sqz_dense_elision"]["rereads"] == 1
    assert by_dna["sqz_dense_elision"]["reread_rate_pct"] == 100.0
    assert by_dna["sqz_dense_elision"]["net_saved_chars"] > 0

    assert by_dna["headroom_csv_array"]["applied"] == 1
    assert by_dna["headroom_csv_array"]["eligible"] == by_dna["headroom_csv_array"]["applied"] + by_dna["headroom_csv_array"]["skipped"]
    assert by_dna["headroom_csv_array"]["net_saved_chars"] > 0
    assert by_dna["headroom_csv_array"]["rereads"] == 0

    assert by_dna["presend_bm25"]["applied"] == 1
    assert by_dna["presend_bm25"]["recoverable_applied"] == 1
    assert by_dna["presend_bm25"]["rereads"] == 1

    stats = store.stats()
    assert "dna_roi" in stats
    assert stats["dna_roi"]["totals"]["applied"] >= 3
    assert stats["dna_roi"]["totals"]["rereads"] == 2


def test_dna_roi_honest_gate_downgrades_rejected_rewrite_to_skipped(tmp_path: Path) -> None:
    store = ContextStore(tmp_path / "gate.db")
    # Tiny JSON null removal (<64B net win) must NOT count as applied when overall gate rejects it
    small_json = json.dumps({"note": "x" * 260, "empty": None})
    part_small = {"functionResponse": {"name": "run_command", "response": {"output": small_json}}}
    assert _sqz_compact_response_part(part_small, context_store=store, tool_name="run_command") is None

    by_dna = store.dna_roi_summary(days=7)["by_dna"]
    assert by_dna["sqz_json_compact"]["applied"] == 0
    assert by_dna["sqz_json_compact"]["skipped"] == 1
    assert by_dna["sqz_json_compact"]["eligible"] == 1
    assert by_dna["sqz_json_compact"]["net_saved_chars"] == 0


def test_wire_config_does_not_copy_unknown_values() -> None:
    unknown = {"text": "telemetry-private-sentinel"}
    gemini = observe_gemini_wire_payload({"generationConfig": {"thinkingConfig": {"thinkingLevel": unknown}}})
    responses = observe_byom_wire_payload(
        json.dumps({"reasoning": {"effort": unknown, "summary": "telemetry-private-sentinel"}}).encode(),
        dialect="openai-responses",
    )
    assert gemini["wire_reasoning_effort"] == responses["wire_reasoning_effort"] == "unknown"
    assert responses["wire_reasoning_summary"] == "unknown"
    assert "telemetry-private-sentinel" not in json.dumps([gemini, responses])


def test_wire_report_resets_at_checkpoint(tmp_path: Path) -> None:
    log = tmp_path / "usage.jsonl"
    base = {"status_code": 200, "model": "byom/chatgpt/gpt", "session_id": "fixture", "messages": 2}
    rows = [
        dict(base, wire_prefix_hash="before"),
        dict(base, turn_kind="checkpoint"),
        dict(base, turn_kind="helper", wire_prefix_hash="helper"),
        dict(base, wire_prefix_hash="after"),
        dict(base, wire_prefix_hash="after", messages="malformed"),
        dict(base, model="byom/chatgpt/other", wire_prefix_hash="other"),
    ]
    log.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    report = summarize_wire_cache_stability(log)
    assert report["observed_turns"] == 4
    assert report["prefix_comparisons"] == 1
    assert report["prefix_drifts"] == 0
    assert summarize_wire_cache_stability(log, max_lines=1)["observed_turns"] == 1
