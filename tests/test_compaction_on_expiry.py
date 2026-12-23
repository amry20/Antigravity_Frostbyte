"""Tests for Compaction-on-Expiry (TTL-expiry deep pruning of old tool outputs)."""

from __future__ import annotations

import asyncio
import copy
import json
import time
from pathlib import Path
from typing import Any

from frostbyte.context_store import ContextStore, prune_expired_tool_outputs
from frostbyte.mitm_pipeline import MitmPipeline


def _build_realistic_session(
    *,
    num_old_tool_turns: int = 12,
    tool_output_chars: int = 28_000,
) -> list[dict[str, Any]]:
    """Build a realistic multi-turn Gemini conversation (~110K+ tokens when scaled)."""
    contents: list[dict[str, Any]] = [
        {
            "role": "user",
            "parts": [{"text": "Goal: fix cache expiry bug without breaking prefix stability. Keep tests green."}],
        },
        {
            "role": "model",
            "parts": [
                {
                    "text": (
                        "Decision: keep warm-cache path strictly append-only. "
                        "Root cause: idle gap > TTL evicts implicit prefix cache. "
                        "Evidence: src/frostbyte/mitm_pipeline.py:1960 tracks idle_seconds."
                    )
                }
            ],
        },
    ]
    for i in range(num_old_tool_turns):
        contents.append(
            {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {
                            "id": f"fc_{i}",
                            "name": "read_file",
                            "args": {"Path": f"src/module_{i}.py"},
                        }
                    }
                ],
            }
        )
        # Include a protected accept/test result at turn index 4 (outside the tail).
        if i == 4:
            payload = (
                "frostbyte accept: PASS\n"
                "pytest summary: 968 passed in 14.2s\n"
                "All regression checks green."
            )
        else:
            marker = f"UNIQUE_MARKER_TURN_{i}_ALPHA\n"
            lines = [marker]
            k = 0
            cur = len(marker)
            while cur < tool_output_chars:
                ln = f"t{i}_l{k:04d}: val={((i * 131 + k * 977) % 99991):05d} path=src/mod_{i}.py:{k + 1} ok\n"
                lines.append(ln)
                cur += len(ln)
                k += 1
            payload = "".join(lines)[:tool_output_chars]
        contents.append(
            {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "id": f"fc_{i}",
                            "name": "read_file",
                            "response": {"output": payload},
                        }
                    }
                ],
            }
        )
        contents.append(
            {
                "role": "model",
                "parts": [{"text": f"Decision after turn {i}: verified src/module_{i}.py:42 invariant holds."}],
            }
        )

    # Recent tail: latest user prompt + model reasoning + latest tool output.
    contents.append({"role": "user", "parts": [{"text": "Proceed with final verification."}]})
    contents.append(
        {
            "role": "model",
            "parts": [
                {
                    "functionCall": {
                        "id": "fc_tail",
                        "name": "run_command",
                        "args": {"CommandLine": "git status --short"},
                    }
                }
            ],
        }
    )
    contents.append(
        {
            "role": "user",
            "parts": [
                {
                    "functionResponse": {
                        "id": "fc_tail",
                        "name": "run_command",
                        "response": {"output": "".join(f" M src/frostbyte/mod_{j}.py\n" for j in range(40))},
                    }
                }
            ],
        }
    )
    contents.append({"role": "user", "parts": [{"text": "Summarize the results."}]})
    return contents


def _seed_session_idle(pipe: MitmPipeline, raw_text: str, *, idle_sec: float) -> tuple[str, ...]:
    """Run one cold request to resolve real session_key, then set last response idle age."""
    outcome0 = asyncio.run(
        pipe.process_request(
            host="cloudcode-pa.googleapis.com",
            path="/v1internal:generateContent",
            method="POST",
            headers={"content-type": "application/json"},
            raw_text=raw_text,
        )
    )
    skey = outcome0.metadata["frostbyte_req"]["session_key"]
    assert skey is not None
    pipe._last_session_response_ts[skey] = time.monotonic() - idle_sec
    return skey


def test_warm_cache_is_byte_identical_via_pipeline(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "1")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY_IDLE_SEC", "270")
    pipe = MitmPipeline(mitm_dir=tmp_path / "mitm")
    pipe.externalize_large_responses = False
    pipe.auto_compact = False
    pipe.rewriter.presend_condense_min_chars = 0
    pipe.rewriter.min_messages = 10_000
    pipe.rewriter.min_chars = 10_000_000

    contents = _build_realistic_session(num_old_tool_turns=6, tool_output_chars=8_000)
    raw_body = {
        "model": "gemini-4-helium",
        "request": {
            "contents": copy.deepcopy(contents),
            "systemInstruction": {"parts": [{"text": "System prompt stable."}]},
        },
    }
    raw_text = json.dumps(raw_body, ensure_ascii=False, separators=(",", ":"))
    _seed_session_idle(pipe, raw_text, idle_sec=120.0)

    outcome = asyncio.run(
        pipe.process_request(
            host="cloudcode-pa.googleapis.com",
            path="/v1internal:generateContent",
            method="POST",
            headers={"content-type": "application/json"},
            raw_text=raw_text,
        )
    )
    req_meta = outcome.metadata["frostbyte_req"]
    assert req_meta["expiry_compacted"] is False
    assert req_meta["expiry_stubs_count"] == 0
    assert req_meta["expiry_saved_chars"] == 0
    if outcome.rewritten_text is not None:
        out_contents = json.loads(outcome.rewritten_text)["request"]["contents"]
        assert out_contents == contents


def test_expired_cache_prunes_only_old_tool_outputs_and_is_rereadable(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "1")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY_IDLE_SEC", "270")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY_KEEP_TAIL_MSGS", "4")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY_MIN_CHARS", "500")
    pipe = MitmPipeline(mitm_dir=tmp_path / "mitm")
    pipe.externalize_large_responses = False
    pipe.auto_compact = False
    pipe.rewriter.presend_condense_min_chars = 0
    pipe.rewriter.min_messages = 10_000
    pipe.rewriter.min_chars = 10_000_000

    contents = _build_realistic_session(num_old_tool_turns=8, tool_output_chars=12_000)
    raw_body = {
        "model": "gemini-4-helium",
        "request": {
            "contents": copy.deepcopy(contents),
            "systemInstruction": {"parts": [{"text": "System prompt stable."}]},
        },
    }
    raw_text = json.dumps(raw_body, ensure_ascii=False, separators=(",", ":"))
    # Simulate idle gap = 376s (6m16s, matching the measured drop event).
    _seed_session_idle(pipe, raw_text, idle_sec=376.0)

    outcome = asyncio.run(
        pipe.process_request(
            host="cloudcode-pa.googleapis.com",
            path="/v1internal:generateContent",
            method="POST",
            headers={"content-type": "application/json"},
            raw_text=raw_text,
        )
    )
    req_meta = outcome.metadata["frostbyte_req"]
    assert req_meta["expiry_compacted"] is True
    assert req_meta["expiry_stubs_count"] == 7  # 8 old turns minus preserved test/accept turn #4
    assert req_meta["expiry_saved_chars"] > 70_000
    assert req_meta["expiry_chars_before"] > req_meta["expiry_chars_after"]
    assert pipe.stats["expiry_compactions"] == 1
    assert pipe.stats["expiry_stubs_created"] == 7

    assert outcome.rewritten_text is not None
    out_contents = json.loads(outcome.rewritten_text)["request"]["contents"]
    assert len(out_contents) == len(contents)

    # User goal & model decisions/evidence remain verbatim.
    assert out_contents[0]["parts"][0]["text"] == contents[0]["parts"][0]["text"]
    assert "src/frostbyte/mitm_pipeline.py:1960" in out_contents[1]["parts"][0]["text"]
    assert out_contents[-1]["parts"][0]["text"] == "Summarize the results."

    # Recent tail tool output stays untouched.
    assert out_contents[-2]["parts"][0]["functionResponse"]["response"]["output"] == (
        contents[-2]["parts"][0]["functionResponse"]["response"]["output"]
    )

    # Last accept/test result outside tail stays untouched.
    serialized_out = json.dumps(out_contents, ensure_ascii=False)
    assert "frostbyte accept: PASS" in serialized_out
    assert "968 passed in 14.2s" in serialized_out

    # Pruned stub points to ContextStore and full content is recoverable via search.
    first_pruned_out = out_contents[3]["parts"][0]["functionResponse"]["response"]["output"]
    assert first_pruned_out.startswith("[pruned ")
    assert "archived in ContextStore source #" in first_pruned_out
    store = pipe._get_context_store()
    hits = store.search(["UNIQUE_MARKER_TURN_0_ALPHA"], max_bytes=4000)
    assert hits, "Expected pruned payload to be searchable in ContextStore"
    assert "UNIQUE_MARKER_TURN_0_ALPHA" in hits[0].snippet


def test_rollback_env_disables_compaction_on_expiry(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "0")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY_IDLE_SEC", "270")
    pipe = MitmPipeline(mitm_dir=tmp_path / "mitm")
    pipe.externalize_large_responses = False
    pipe.auto_compact = False
    pipe.rewriter.presend_condense_min_chars = 0
    pipe.rewriter.min_messages = 10_000
    pipe.rewriter.min_chars = 10_000_000

    contents = _build_realistic_session(num_old_tool_turns=6, tool_output_chars=8_000)
    raw_body = {
        "model": "gemini-4-helium",
        "request": {
            "contents": copy.deepcopy(contents),
            "systemInstruction": {"parts": [{"text": "System prompt stable."}]},
        },
    }
    raw_text = json.dumps(raw_body, ensure_ascii=False, separators=(",", ":"))
    _seed_session_idle(pipe, raw_text, idle_sec=900.0)

    outcome = asyncio.run(
        pipe.process_request(
            host="cloudcode-pa.googleapis.com",
            path="/v1internal:generateContent",
            method="POST",
            headers={"content-type": "application/json"},
            raw_text=raw_text,
        )
    )
    req_meta = outcome.metadata["frostbyte_req"]
    assert req_meta["expiry_compacted"] is False
    assert req_meta["expiry_stubs_count"] == 0
    if outcome.rewritten_text is not None:
        out_contents = json.loads(outcome.rewritten_text)["request"]["contents"]
        assert out_contents == contents


def test_prune_expired_tool_outputs_is_idempotent(tmp_path: Path) -> None:
    store = ContextStore(tmp_path / "ctx.sqlite")
    contents = _build_realistic_session(num_old_tool_turns=6, tool_output_chars=4_000)
    res1 = prune_expired_tool_outputs(contents, store, keep_tail_msgs=4, min_chars=500)
    assert res1["stubs_count"] > 0
    snapshot = copy.deepcopy(contents)
    res2 = prune_expired_tool_outputs(contents, store, keep_tail_msgs=4, min_chars=500)
    assert res2["stubs_count"] == 0
    assert contents == snapshot


def test_custom_idle_threshold_env_respected(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "1")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY_IDLE_SEC", "180")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY_KEEP_TAIL_MSGS", "4")
    pipe = MitmPipeline(mitm_dir=tmp_path / "mitm")
    pipe.externalize_large_responses = False
    pipe.auto_compact = False
    pipe.rewriter.presend_condense_min_chars = 0
    pipe.rewriter.min_messages = 10_000
    pipe.rewriter.min_chars = 10_000_000

    contents = _build_realistic_session(num_old_tool_turns=5, tool_output_chars=7_000)
    raw_body = {"model": "gemini-4-helium", "request": {"contents": copy.deepcopy(contents)}}
    raw_text = json.dumps(raw_body, ensure_ascii=False, separators=(",", ":"))
    skey = _seed_session_idle(pipe, raw_text, idle_sec=170.0)

    out_warm = asyncio.run(
        pipe.process_request(
            host="cloudcode-pa.googleapis.com",
            path="/v1internal:generateContent",
            method="POST",
            headers={"content-type": "application/json"},
            raw_text=raw_text,
        )
    )
    assert out_warm.metadata["frostbyte_req"]["expiry_compacted"] is False

    pipe._last_session_response_ts[skey] = time.monotonic() - 185.0
    out_exp = asyncio.run(
        pipe.process_request(
            host="cloudcode-pa.googleapis.com",
            path="/v1internal:generateContent",
            method="POST",
            headers={"content-type": "application/json"},
            raw_text=raw_text,
        )
    )
    assert out_exp.metadata["frostbyte_req"]["expiry_compacted"] is True


def test_helium_default_ttl_is_105s(tmp_path: Path) -> None:
    pipe = MitmPipeline(tmp_path / "mitm")
    ttl, src = pipe._resolve_model_cache_ttl_sec("gemini-4-helium")
    assert ttl == 105.0
    assert "helium" in src


def test_helium_idle_expiry_compact_not_flagged_as_msg_changed(tmp_path: Path) -> None:
    """Idle >=105s on helium triggers expiry compaction and must NOT log msg[N]_changed."""
    pipe = MitmPipeline(tmp_path / "mitm")
    pipe.compaction_on_expiry_enabled = True
    pipe.compaction_on_expiry_min_chars = 1000
    pipe.compaction_on_expiry_keep_tail_msgs = 4
    pipe.rewriter.presend_condense_min_chars = 0
    pipe.rewriter.min_messages = 10_000
    pipe.rewriter.min_chars = 10_000_000

    contents = _build_realistic_session(num_old_tool_turns=5, tool_output_chars=7_000)
    raw_body = {"model": "gemini-4-helium", "request": {"contents": copy.deepcopy(contents)}}
    raw_text = json.dumps(raw_body, ensure_ascii=False, separators=(",", ":"))

    # Turn 1 (warm): establish baseline cached_tokens in session_cache_tracks
    out1 = asyncio.run(
        pipe.process_request(
            host="cloudcode-pa.googleapis.com",
            path="/v1internal:generateContent",
            method="POST",
            headers={"content-type": "application/json"},
            raw_text=raw_text,
        )
    )
    resp1 = json.dumps(
        {"response": {"usageMetadata": {"promptTokenCount": 31_040, "cachedContentTokenCount": 28_676, "candidatesTokenCount": 500}}}
    )
    pipe.process_response(
        host="cloudcode-pa.googleapis.com",
        path="/v1internal:generateContent",
        method="POST",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=resp1.encode("utf-8"),
        metadata=out1.metadata,
    )

    # Simulate 110.2s idle (>= 105s helium TTL, < 300s default idle_compact_ttl_sec)
    _seed_session_idle(pipe, raw_text, idle_sec=110.2)

    out2 = asyncio.run(
        pipe.process_request(
            host="cloudcode-pa.googleapis.com",
            path="/v1internal:generateContent",
            method="POST",
            headers={"content-type": "application/json"},
            raw_text=raw_text,
        )
    )
    assert out2.metadata["frostbyte_req"]["expiry_compacted"] is True
    assert out2.metadata["frostbyte_req"]["expiry_stub_indices"]

    resp2 = json.dumps(
        {"response": {"usageMetadata": {"promptTokenCount": 26_909, "cachedContentTokenCount": 0, "candidatesTokenCount": 110}}}
    )
    pipe.process_response(
        host="cloudcode-pa.googleapis.com",
        path="/v1internal:generateContent",
        method="POST",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=resp2.encode("utf-8"),
        metadata=out2.metadata,
    )
    usage_lines = [json.loads(l) for l in (tmp_path / "mitm" / "usage.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    assert usage_lines[0]["cached_tokens"] == 28_676
    assert usage_lines[-1]["cache_drop_reason"] is None


def test_expiry_compact_within_ttl_classified_as_expiry_compact_not_changed(tmp_path: Path) -> None:
    """When expiry_stub_indices mutates a message within TTL, classifier labels msg[idx]_expiry_compact."""
    pipe = MitmPipeline(tmp_path / "mitm")
    pipe.compaction_on_expiry_enabled = True
    pipe.compaction_on_expiry_min_chars = 1000
    pipe.compaction_on_expiry_keep_tail_msgs = 4
    pipe.rewriter.presend_condense_min_chars = 0
    pipe.rewriter.min_messages = 10_000
    pipe.rewriter.min_chars = 10_000_000

    contents = _build_realistic_session(num_old_tool_turns=5, tool_output_chars=7_000)
    raw_body = {"model": "gemini-4-helium", "request": {"contents": copy.deepcopy(contents)}}
    raw_text = json.dumps(raw_body, ensure_ascii=False, separators=(",", ":"))

    out1 = asyncio.run(
        pipe.process_request(
            host="cloudcode-pa.googleapis.com",
            path="/v1internal:generateContent",
            method="POST",
            headers={"content-type": "application/json"},
            raw_text=raw_text,
        )
    )
    resp1 = json.dumps(
        {"response": {"usageMetadata": {"promptTokenCount": 31_040, "cachedContentTokenCount": 28_676, "candidatesTokenCount": 500}}}
    )
    pipe.process_response(
        host="cloudcode-pa.googleapis.com",
        path="/v1internal:generateContent",
        method="POST",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=resp1.encode("utf-8"),
        metadata=out1.metadata,
    )

    # Trigger expiry compaction via idle, then force idle_seconds < TTL in req_meta to simulate reactive within-TTL compaction
    _seed_session_idle(pipe, raw_text, idle_sec=110.2)
    out2 = asyncio.run(
        pipe.process_request(
            host="cloudcode-pa.googleapis.com",
            path="/v1internal:generateContent",
            method="POST",
            headers={"content-type": "application/json"},
            raw_text=raw_text,
        )
    )
    out2.metadata["frostbyte_req"]["idle_seconds"] = 30.0
    first_stub_idx = out2.metadata["frostbyte_req"]["expiry_stub_indices"][0]

    resp2 = json.dumps(
        {"response": {"usageMetadata": {"promptTokenCount": 26_909, "cachedContentTokenCount": 0, "candidatesTokenCount": 110}}}
    )
    pipe.process_response(
        host="cloudcode-pa.googleapis.com",
        path="/v1internal:generateContent",
        method="POST",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=resp2.encode("utf-8"),
        metadata=out2.metadata,
    )
    usage_lines = [json.loads(l) for l in (tmp_path / "mitm" / "usage.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    assert usage_lines[0]["cached_tokens"] == 28_676
    assert usage_lines[-1]["cache_drop_reason"] == f"msg[{first_stub_idx}]_expiry_compact"
