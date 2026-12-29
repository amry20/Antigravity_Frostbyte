from __future__ import annotations

import json
from pathlib import Path

from frostbyte.condenser import condense
from frostbyte.config import Config
from frostbyte.context_store import ContextStore
from frostbyte.hook import handle_post_tool_use
from frostbyte.sqz_filters import (
    MIN_NET_WIN_BYTES,
    compact_aligned_table,
    compact_json_bookkeeping,
    estimate_cached_cost_savings,
    meets_net_win_gate,
)


def test_aligned_table_compactor_shrinks_cli_tables_and_skips_code() -> None:
    table = "\n".join(
        [
            "NAME                                    READY   STATUS    RESTARTS   AGE",
            "api-gateway-7d9f8c6b54-abcde            1/1     Running   0          14d",
            "worker-queue-6b4d8f7c91-fghij           1/1     Running   2          9d",
            "metrics-collector-5a3c7e8b12-klmno      1/1     Running   0          22d",
            "auth-service-9c1e4a2d67-pqrst           2/2     Running   1          3d",
        ]
    )
    compacted, changed = compact_aligned_table(table)
    assert changed is True
    assert "api-gateway-7d9f8c6b54-abcde  1/1  Running  0  14d" in compacted
    assert len(compacted) <= len(table) - MIN_NET_WIN_BYTES

    # Integrated in condense(): lossless table_compact without lossy header
    res = condense(table, max_bytes=4096)
    assert res.strategy == "table_compact"
    assert res.condensed is True
    assert "[frostbyte: condensed" not in res.text

    # Must NEVER mangle indented Python code or YAML
    py_code = (
        "def compute(x: int) -> int:\n"
        "    if x > 0:\n"
        "        result = x    +    1\n"
        "        return result\n"
        "    return 0\n"
    )
    _, py_changed = compact_aligned_table(py_code)
    assert py_changed is False

    yaml_text = (
        "service:\n"
        "  name: api\n"
        "  replicas: 3\n"
        "  port: 8080\n"
        "  env: prod\n"
    )
    _, yaml_changed = compact_aligned_table(yaml_text)
    assert yaml_changed is False


def test_json_bookkeeping_compactor_strips_noise_and_keeps_errors() -> None:
    payload = {
        "status": "ok",
        "error": "",
        "trace_id": "trc_9999999999999999",
        "request_id": "req_8888888888888888",
        "correlation_id": "corr_777777777777777",
        "etag": "W/\"abcdef123456\"",
        "__v": 4,
        "debug_info": {"node": "us-east-1", "ms": 12},
        "empty_str": "",
        "empty_list": [],
        "empty_obj": {},
        "null_field": None,
        "items": [
            {"id": 1, "name": "alpha", "notes": None, "etag": "e1", "metadata": {"internal_id": "i1", "tier": "gold"}},
            {"id": 2, "name": "beta", "notes": "", "trace_id": "t2", "tags": []},
        ],
    }
    raw = json.dumps(payload, indent=2)
    compacted, changed = compact_json_bookkeeping(raw)
    assert changed is True
    parsed = json.loads(compacted)
    assert parsed["status"] == "ok"
    assert "error" in parsed  # protected key kept even when empty
    assert "trace_id" not in parsed
    assert "request_id" not in parsed
    assert "correlation_id" not in parsed
    assert "etag" not in parsed
    assert "__v" not in parsed
    assert "debug_info" not in parsed
    assert "null_field" not in parsed
    assert "empty_list" not in parsed
    assert parsed["items"][0]["metadata"] == {"tier": "gold"}

    res = condense(raw, max_bytes=4096)
    assert res.strategy == "json_compact"
    assert res.condensed is True


def test_bm25_no_hit_bounds_first_line_and_keeps_diagnostic(tmp_path: Path) -> None:
    store = ContextStore(tmp_path / "context.db")
    for filler, signal in (("界" * 4000, "ERROR: decoder at packet.py:42"),
                           ("build progress\n" * 700, "FATAL: decoder at packet.py:42")):
        raw = filler + "\n" + signal
        result = store.replace_output_with_bm25_chunks(raw, return_budget=320)
        assert result is not None
        assert signal in result["text"] and "�" not in result["text"]
        assert result["out_bytes"] < 650


def test_net_win_gate_blocks_tiny_savings() -> None:
    assert meets_net_win_gate(500, 490) is False
    assert meets_net_win_gate(500, 436) is True
    assert meets_net_win_gate(500, 400) is True


def test_safe_mode_blocks_caching_secrets_and_chunking_stack_traces(tmp_path: Path) -> None:
    store = ContextStore(tmp_path / "context.db")

    # 1. Output with secret MUST NOT be archived into SQLite
    secret_blob = "INFO boot ok\n" * 200 + "API_KEY=sk-1234567890abcdefghijklmnop\n" + "done\n" * 100
    rep_secret = store.replace_output_with_bm25_chunks(
        secret_blob,
        query_hint="boot",
        label="post_tool:bash",
        trigger_bytes=1024,
    )
    assert rep_secret is None
    assert store.stats()["sources"] == 0

    # 2. Output with Python stack trace MUST NOT be lossily BM25-chunked
    trace_blob = (
        "Running suite...\n" * 150
        + "Traceback (most recent call last):\n"
        + '  File "app.py", line 42, in run\n'
        + "    raise ValueError('bad state')\n"
        + "ValueError: bad state\n"
    )
    rep_trace = store.replace_output_with_bm25_chunks(
        trace_blob,
        query_hint="suite",
        label="post_tool:bash",
        trigger_bytes=1024,
    )
    assert rep_trace is None
    assert store.stats()["sources"] == 0

    # 3. PostToolUse hook omits secret line from session_events and skips BM25 replace
    cfg = Config(data_dir=tmp_path)
    out = handle_post_tool_use(
        {
            "tool_name": "run_command",
            "tool_input": {"command": "printenv"},
            "tool_response": {"output": "API_KEY=sk-1234567890abcdefghijklmnop\n" + ("x" * 5000)},
            "conversationId": "sess-sec",
        },
        config=cfg,
    )
    assert out == {}
    ev_store = ContextStore(cfg.context_db_path)
    resume = ev_store.build_resume_state("sess-sec")
    assert "sk-1234567890" not in resume
    assert "secrets_omitted" in resume


def test_regret_telemetry_and_cached_cost_accounting(tmp_path: Path) -> None:
    store = ContextStore(tmp_path / "context.db")

    # Condense a normal large log -> records 'condense'
    big_log = "\n".join(f"2026-12-28 INFO worker step {i} processed batch ok" for i in range(180))
    rep = store.replace_output_with_bm25_chunks(
        big_log,
        query_hint="step 90",
        label="post_tool:bash",
        trigger_bytes=1024,
        return_budget=800,
        session_id="s1",
    )
    assert rep is not None
    sid = int(rep["source_id"])

    # Expanding a condensed source records a 'ref_expand' regret signal
    assert store.record_ref_expand(sid, via="fb_search", session_id="s1") is True

    # Expanding a normal user-indexed doc is NOT counted as regret
    doc_idx = store.index_text("docs:readme", "hello world\n" * 40, session_id="s1")
    assert store.record_ref_expand(doc_idx.source_id, via="fb_search", session_id="s1") is False

    # Byte-identical repeat within 120s records 'quick_rerun'
    sample_out = "build output line " * 10
    assert store.check_and_record_quick_rerun("bash", sample_out, session_id="s1") is False
    assert store.check_and_record_quick_rerun("bash", sample_out, session_id="s1") is True

    stats = store.stats()
    regret = stats["regret"]
    assert regret["condensed_total"] == 1
    assert regret["ref_expands"] == 1
    assert regret["quick_reruns"] == 1
    assert regret["regret_rate_pct"] > 0.0
    assert any(t["tool"] == "post_tool:bash" for t in regret["top_regret_tools"])

    cost = estimate_cached_cost_savings(100_000, price_per_mtok_in=3.0, reread_turns=10)
    assert cost["est_usd_saved_cached"] == 0.675
    assert cost["est_usd_saved_uncached"] == 3.3
    assert cost["assumptions"]["cache_read_mult"] == 0.1
    assert "cost_savings" in stats
