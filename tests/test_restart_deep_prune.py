"""Controlled tests for Tahap 3: deep pruning on first request after restart."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

from frostbyte.context_store import ContextStore, prune_restart_context
from frostbyte.mitm_pipeline import MitmPipeline


def _build_large_session_contents() -> list[dict[str, object]]:
    """Build a realistic ~80K-token (~320K-char) conversation with tool logs & long AI replies."""
    big_tool_log_a = "line ok: processing seismic trace buffer\n" * 2400  # ~93K chars
    big_tool_log_b = "INFO frame=1024 status=ok payload=nominal\n" * 2400  # ~96K chars
    long_model_reply = (
        "Analisis panjang investigasi cache drop:\n"
        + ("narasi pengantar detail tanpa nilai baru dalam sesi pengujian.\n" * 800)
        + "ROOT CAUSE: urutan label auth_changed menutupi pemeriksaan hash per-pesan di src/frostbyte/mitm_pipeline.py:2895.\n"
        + "DECISION: pertahankan ambang 270 detik sampai sampel >=180s mencukupi.\n"
        + "DILARANG KERAS: menangkap, menyimpan, memakai ulang, atau mencegat refresh token autentikasi.\n"
        + "VERIFY: 1030 passed, 1 warning in 62.47s; commit aeeb695 dan f6bd981; auth_changed drop 79196 tokens.\n"
        + ("detail tambahan panjang untuk mensimulasikan balasan AI besar.\n" * 800)
    )
    return [
        {
            "role": "user",
            "parts": [{"text": "Tugas utama: tekan harga cache drop tanpa menangkap refresh token."}],
        },
        {
            "role": "model",
            "parts": [{"functionCall": {"id": "c1", "name": "run_command", "args": {"CommandLine": "scan-a"}}}],
        },
        {
            "role": "user",
            "parts": [{"functionResponse": {"id": "c1", "name": "run_command", "response": {"output": big_tool_log_a}}}],
        },
        {
            "role": "model",
            "parts": [{"text": long_model_reply}],
        },
        {
            "role": "model",
            "parts": [{"functionCall": {"id": "c2", "name": "run_command", "args": {"CommandLine": "scan-b"}}}],
        },
        {
            "role": "user",
            "parts": [{"functionResponse": {"id": "c2", "name": "run_command", "response": {"output": big_tool_log_b}}}],
        },
        # Recent tail (6 messages kept intact)
        {"role": "model", "parts": [{"text": "Langkah lanjutan sudah siap."}]},
        {"role": "user", "parts": [{"text": "Lanjut ke tahap berikutnya."}]},
        {"role": "model", "parts": [{"text": "Membaca konfigurasi aktif."}]},
        {"role": "user", "parts": [{"text": "Pastikan ambang tidak berubah."}]},
        {"role": "model", "parts": [{"text": "Ambang tetap 270 detik."}]},
        {"role": "user", "parts": [{"text": "Ringkas status terbaru."}]},
    ]


def _total_chars(contents: list[dict[str, object]]) -> int:
    return len(json.dumps(contents, ensure_ascii=False))


def test_controlled_restart_deep_prune_reduces_uncached_and_preserves_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "1")
    store = ContextStore(tmp_path / "context.db")
    contents = _build_large_session_contents()
    before_chars = _total_chars(contents)

    res = prune_restart_context(contents, store, keep_tail_msgs=6, min_tool_chars=400, min_model_chars=1200)
    after_chars = _total_chars(contents)

    assert res["tool_stubs_count"] == 2
    assert res["model_summaries_count"] == 1
    assert res["stubs_count"] == 3
    assert before_chars >= 280_000  # ~70K+ tokens
    assert after_chars < before_chars * 0.05  # >95% reduction

    # Memory preservation: decisions, exact numbers, hashes, file:line, and constraints remain intact
    model_summary = contents[3]["parts"][0]["text"]
    assert "ROOT CAUSE:" in model_summary
    assert "src/frostbyte/mitm_pipeline.py:2895" in model_summary
    assert "DECISION:" in model_summary
    assert "DILARANG KERAS:" in model_summary
    assert "1030 passed" in model_summary
    assert "79196" in model_summary
    assert "aeeb695" in model_summary
    assert "f6bd981" in model_summary

    # Re-readability: both archived tool output and full model reply are retrievable
    m = re.search(r"source #(\d+)", model_summary)
    assert m is not None
    sid = int(m.group(1))
    hits = store.search(["Analisis panjang investigasi cache drop"], source_id=sid, max_bytes=4000)
    assert hits and "Analisis panjang investigasi cache drop" in str(hits)

    # User message and tail remain untouched
    assert "tanpa menangkap refresh token" in contents[0]["parts"][0]["text"]
    assert contents[-1]["parts"][0]["text"] == "Ringkas status terbaru."

    # Idempotency: running again performs 0 further prunes/summaries
    res2 = prune_restart_context(contents, store, keep_tail_msgs=6, min_tool_chars=400, min_model_chars=1200)
    assert res2["stubs_count"] == 0
    assert res2["saved_chars"] == 0


def test_mitm_pipeline_triggers_restart_deep_prune_once_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "1")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "0")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    # 1. Process A warms the session and records last_resp_wall on disk
    addon_a = MitmPipeline(mitm_dir=mitm_dir)
    contents = _build_large_session_contents()
    body = json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents}})
    hdrs = {"authorization": "Bearer tok-1"}
    r0 = asyncio.run(addon_a.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body))
    addon_a.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 80000, "cachedContentTokenCount": 75000}}}).encode("utf-8"),
        metadata=r0.metadata,
    )
    # Process A has last_resp_mono in memory -> NOT a restart -> no restart prune
    assert addon_a.stats["restart_deep_prunes"] == 0

    # 2. Process B simulates supervisor/IDE restart (fresh MitmPipeline loading persisted session_cache_tracks.json)
    addon_b = MitmPipeline(mitm_dir=mitm_dir)
    r1 = asyncio.run(addon_b.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body))
    assert addon_b.stats["restart_deep_prunes"] == 1
    assert addon_b.stats["restart_tool_stubs"] == 2
    assert addon_b.stats["restart_model_summaries"] == 1
    assert addon_b.stats["restart_chars_saved"] > 250_000
    assert r1.rewritten_text is not None
    assert len(r1.rewritten_text) < len(body) * 0.15


def test_restart_deep_prune_rollback_env_disables_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "0")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "0")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    addon_a = MitmPipeline(mitm_dir=mitm_dir)
    contents = _build_large_session_contents()
    body = json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents}})
    hdrs = {"authorization": "Bearer tok-1"}
    r0 = asyncio.run(addon_a.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body))
    addon_a.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 80000, "cachedContentTokenCount": 75000}}}).encode("utf-8"),
        metadata=r0.metadata,
    )

    addon_b = MitmPipeline(mitm_dir=mitm_dir)
    asyncio.run(addon_b.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body))
    assert addon_b.stats["restart_deep_prunes"] == 0
    assert addon_b.stats["restart_chars_saved"] == 0


def test_restart_prune_persists_on_next_request_no_prefix_flip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: one-shot prune flipped prefix back next call (msg[4] drop).

    The client resends full raw history every request, so the prune must be
    re-applied with the same cutoff on later requests in the session.
    """
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "1")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "0")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()
    addon_a = MitmPipeline(mitm_dir=mitm_dir)
    contents = _build_large_session_contents()
    body = json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents}})
    hdrs = {"authorization": "Bearer <redacted>"}
    r0 = asyncio.run(addon_a.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body))
    addon_a.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 80000, "cachedContentTokenCount": 75000}}}).encode("utf-8"),
        metadata=r0.metadata,
    )
    addon_b = MitmPipeline(mitm_dir=mitm_dir)
    r1 = asyncio.run(addon_b.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body))
    assert addon_b.stats["restart_deep_prunes"] == 1
    assert r1.rewritten_text is not None and len(r1.rewritten_text) < len(body) * 0.15
    # Next request: client resends full raw history plus two new messages.
    contents2 = contents + [
        {"role": "model", "parts": [{"text": "Selesai."}]},
        {"role": "user", "parts": [{"text": "Lanjut."}]},
    ]
    body2 = json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents2}})
    r2 = asyncio.run(addon_b.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body2))
    assert r2.rewritten_text is not None
    # Prune must persist: still small, early messages identical to r1.
    assert len(r2.rewritten_text) < len(body2) * 0.15
    c1 = json.loads(r1.rewritten_text)["request"]["contents"]
    c2 = json.loads(r2.rewritten_text)["request"]["contents"]
    assert c2[: len(c1)] == c1


def test_prune_epoch_pins_preserved_test_result_when_new_test_arrives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for msg[315]_thoughts_dropped (debug.jsonl 04:21:24):

    A new test/accept functionResponse arriving in the tail on a later request
    must NOT un-protect the earlier test/accept message inside the frozen prefix.
    """
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "1")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "0")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    contents = _build_large_session_contents()
    # Replace the last tool response before the 6-message tail (index 5) with a test result.
    test_output_a = "pytest -q\n" + ("test_ok ... passed\n" * 60) + "1035 passed in 62.42s\n"
    contents[5] = {
        "role": "user",
        "parts": [{"functionResponse": {"id": "c2", "name": "run_command", "response": {"output": test_output_a}}}],
    }
    body = json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents}})
    hdrs = {"authorization": "Bearer <redacted>"}

    addon_a = MitmPipeline(mitm_dir=mitm_dir)
    r0 = asyncio.run(addon_a.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body))
    addon_a.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 80000, "cachedContentTokenCount": 75000}}}).encode("utf-8"),
        metadata=r0.metadata,
    )

    addon_b = MitmPipeline(mitm_dir=mitm_dir)
    r1 = asyncio.run(addon_b.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body))
    assert r1.rewritten_text is not None
    c1 = json.loads(r1.rewritten_text)["request"]["contents"]
    assert "1035 passed in 62.42s" in c1[5]["parts"][0]["functionResponse"]["response"]["output"]

    # Call 2: normal turn appended -> prefix identical.
    contents2 = contents + [
        {"role": "model", "parts": [{"text": "Melanjutkan verifikasi."}]},
        {"role": "user", "parts": [{"text": "Jalankan tes ulang."}]},
    ]
    r2 = asyncio.run(addon_b.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents2}})))
    assert r2.rewritten_text is not None
    c2 = json.loads(r2.rewritten_text)["request"]["contents"]
    assert c2[: len(c1)] == c1

    # Call 3: NEW test/accept result arrives in the tail. Earlier index 5 must remain pinned!
    test_output_b = "pytest -q\n" + ("test_new ... passed\n" * 60) + "1037 passed in 63.01s\n"
    contents3 = contents2 + [
        {"role": "model", "parts": [{"functionCall": {"id": "c3", "name": "run_command", "args": {"CommandLine": "pytest -q"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"id": "c3", "name": "run_command", "response": {"output": test_output_b}}}]},
    ]
    r3 = asyncio.run(addon_b.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents3}})))
    assert r3.rewritten_text is not None
    c3 = json.loads(r3.rewritten_text)["request"]["contents"]
    assert "1035 passed in 62.42s" in c3[5]["parts"][0]["functionResponse"]["response"]["output"]
    assert c3[: len(c1)] == c1


def test_prune_epoch_does_not_leak_to_new_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new session with a distinct initial user prompt must not inherit an old session's prune epoch."""
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "1")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "0")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    contents_a = _build_large_session_contents()
    body_a = json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents_a}})
    hdrs = {"authorization": "Bearer <redacted>"}

    addon_a = MitmPipeline(mitm_dir=mitm_dir)
    r0 = asyncio.run(addon_a.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body_a))
    addon_a.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 80000, "cachedContentTokenCount": 75000}}}).encode("utf-8"),
        metadata=r0.metadata,
    )

    addon_b = MitmPipeline(mitm_dir=mitm_dir)
    r1 = asyncio.run(addon_b.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body_a))
    assert addon_b.stats["restart_deep_prunes"] == 1
    assert r1.rewritten_text is not None

    # Brand new session (different user task & contents)
    contents_new = _build_large_session_contents()
    contents_new[0] = {"role": "user", "parts": [{"text": "Sesi baru sama sekali berbeda: audit DSP filter."}]}
    body_new = json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents_new}})
    r_new = asyncio.run(addon_b.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body_new))
    assert addon_b.stats["restart_deep_prunes"] == 1
    # New session must NOT be pruned by old session's epoch.
    out_new = json.loads(r_new.rewritten_text)["request"]["contents"] if r_new.rewritten_text else contents_new
    assert "[pruned " not in out_new[2]["parts"][0]["functionResponse"]["response"]["output"]
    assert "[restart-summary " not in out_new[3]["parts"][0]["text"]

