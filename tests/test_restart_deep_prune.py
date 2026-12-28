"""Controlled tests for Tahap 3: deep pruning on first request after restart."""

from __future__ import annotations

import asyncio
import json
import re
import time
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
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE_MIN_IDLE_SEC", "0")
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
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE_MIN_IDLE_SEC", "0")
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
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE_MIN_IDLE_SEC", "0")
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
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE_MIN_IDLE_SEC", "0")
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
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE_MIN_IDLE_SEC", "0")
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


def test_prune_epoch_persists_across_process_restart_no_second_drop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a prune epoch is written to prune_epochs.json, a subsequent process
    restart must reapply the exact same epoch (cutoff + preserved_idx) instead
    of triggering a fresh restart prune and paying a second msg[4] cache drop.
    """
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "1")
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE_MIN_IDLE_SEC", "0")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "0")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    contents = _build_large_session_contents()
    test_output = "pytest -q\n" + ("test_ok ... passed\n" * 60) + "1036 passed in 61.0s\n"
    contents[5] = {
        "role": "user",
        "parts": [{"functionResponse": {"id": "c2", "name": "run_command", "response": {"output": test_output}}}],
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

    # First restart creates and persists prune_epochs.json.
    addon_b = MitmPipeline(mitm_dir=mitm_dir)
    r1 = asyncio.run(addon_b.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body))
    assert addon_b.stats["restart_deep_prunes"] == 1
    assert (mitm_dir / "prune_epochs.json").exists()
    c1 = json.loads(r1.rewritten_text)["request"]["contents"]
    addon_b.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 50000, "cachedContentTokenCount": 48000}}}).encode("utf-8"),
        metadata=r1.metadata,
    )

    # Second restart loads prune_epochs.json and sends grown history + new test output.
    contents2 = contents + [
        {"role": "model", "parts": [{"text": "Melanjutkan setelah restart kedua."}]},
        {"role": "user", "parts": [{"functionResponse": {"id": "c9", "name": "run_command", "response": {"output": test_output}}}]},
    ]
    addon_c = MitmPipeline(mitm_dir=mitm_dir)
    r2 = asyncio.run(addon_c.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents2}})))
    assert addon_c.stats["restart_deep_prunes"] == 0
    assert r2.rewritten_text is not None
    c2 = json.loads(r2.rewritten_text)["request"]["contents"]
    assert c2[: len(c1)] == c1


def test_prune_epochs_corrupt_or_expired_ignored_safely(tmp_path: Path) -> None:
    """Corrupt JSON or expired epochs must be ignored without crashing."""
    import time

    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()
    epochs_path = mitm_dir / "prune_epochs.json"

    epochs_path.write_text("{not valid json", encoding="utf-8")
    p1 = MitmPipeline(mitm_dir=mitm_dir)
    assert p1._prune_epochs == {}

    epochs_path.write_text(
        json.dumps(
            {
                "old:sess": {
                    "mode": "restart",
                    "cutoff": 10,
                    "preserved_idx": 5,
                    "stub_indices": [2],
                    "updated_at": time.time() - 90000.0,
                },
                "bad:entry": {"mode": "unknown", "cutoff": -1, "updated_at": time.time()},
                "fresh:sess": {
                    "mode": "expiry",
                    "cutoff": 12,
                    "preserved_idx": 8,
                    "stub_indices": [3, 4],
                    "updated_at": time.time(),
                },
            }
        ),
        encoding="utf-8",
    )
    p2 = MitmPipeline(mitm_dir=mitm_dir)
    assert ("fresh", "sess") in p2._prune_epochs
    assert ("old", "sess") not in p2._prune_epochs
    assert ("bad", "entry") not in p2._prune_epochs


def test_cache_drop_label_distinguishes_restart_prune_from_thoughts_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CACHE-DROP-DIFF must label a restart-pruned message as msg[idx]_restart_deep_prune
    even when thoughts_dropped is True elsewhere in the request.
    """
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "1")
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE_MIN_IDLE_SEC", "0")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "0")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    contents = _build_large_session_contents()
    # Add an old thought part on a different message so thoughts_dropped is active.
    contents[1] = {
        "role": "model",
        "parts": [
            {"thought": True, "text": "thinking " * 80},
            {"text": "Menjalankan perintah."},
        ],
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
    assert r1.metadata["frostbyte_req"].get("restart_prune_stub_indices")
    addon_b.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 40000, "cachedContentTokenCount": 7000}}}).encode("utf-8"),
        metadata=r1.metadata,
    )
    usage_lines = (mitm_dir / "usage.jsonl").read_text(encoding="utf-8").splitlines()
    last_entry = json.loads(usage_lines[-1])
    reason = str(last_entry.get("cache_drop_reason") or "")
    assert "restart_deep_prune" in reason
    assert "thoughts_dropped" not in reason


def test_externalize_pins_raw_latest_response_across_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A large functionResponse sent raw on turn N (preserve_latest=True) must stay
    raw on turn N+1 when later messages are appended.
    """
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "0")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "0")
    monkeypatch.setenv("FROSTBYTE_MITM_EXTERNALIZE", "1")
    monkeypatch.setenv("FROSTBYTE_MITM_EXTERNALIZE_MIN_BYTES", "4096")
    monkeypatch.setenv("FROSTBYTE_MITM_EXTERNALIZE_PRESERVE_LATEST", "1")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    huge_out = "LOG LINE\n" * 900  # > 4096 bytes
    contents1 = [
        {"role": "user", "parts": [{"text": "Start session for externalize pin test."}]},
        {"role": "model", "parts": [{"functionCall": {"id": "big1", "name": "run_command", "args": {"CommandLine": "cat big.log"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"id": "big1", "name": "run_command", "response": {"output": huge_out}}}]},
    ]
    hdrs = {"authorization": "Bearer <redacted>"}
    pipe = MitmPipeline(mitm_dir=mitm_dir)
    r1 = asyncio.run(pipe.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents1}})))
    c1 = json.loads(r1.rewritten_text)["request"]["contents"] if r1.rewritten_text else contents1
    assert "archived in ContextStore" not in c1[2]["parts"][0]["functionResponse"]["response"]["output"]

    contents2 = contents1 + [
        {"role": "model", "parts": [{"text": "Menganalisis output log."}]},
        {"role": "user", "parts": [{"text": "Lanjutkan."}]},
    ]
    r2 = asyncio.run(pipe.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents2}})))
    c2 = json.loads(r2.rewritten_text)["request"]["contents"] if r2.rewritten_text else contents2
    assert "archived in ContextStore" not in c2[2]["parts"][0]["functionResponse"]["response"]["output"]
    assert c2[2] == c1[2]


def test_restart_deep_prune_skips_warm_session_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default warm-cache guard (270s) must NOT prune a warm session after a quick restart."""
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "1")
    monkeypatch.delenv("FROSTBYTE_RESTART_DEEP_PRUNE_MIN_IDLE_SEC", raising=False)
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "0")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    contents = _build_large_session_contents()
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
    assert addon_b.stats["restart_deep_prunes"] == 0
    assert not (mitm_dir / "prune_epochs.json").exists()
    out = json.loads(r1.rewritten_text)["request"]["contents"] if r1.rewritten_text else contents
    assert "[pruned " not in out[2]["parts"][0]["functionResponse"]["response"]["output"]


def test_restart_deep_prune_runs_when_cold_idle_exceeds_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When idle >= 270s (cold cache), restart_deep_prune runs and persists prune_epochs.json."""
    import time

    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "1")
    monkeypatch.delenv("FROSTBYTE_RESTART_DEEP_PRUNE_MIN_IDLE_SEC", raising=False)
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "0")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    contents = _build_large_session_contents()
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

    # Backdate session_activity.json by 300s to simulate a cold restart.
    act_path = mitm_dir / "session_activity.json"
    act = json.loads(act_path.read_text(encoding="utf-8"))
    for k in list(act.keys()):
        act[k] = time.time() - 300.0
    act_path.write_text(json.dumps(act), encoding="utf-8")

    addon_b = MitmPipeline(mitm_dir=mitm_dir)
    r1 = asyncio.run(addon_b.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body))
    assert addon_b.stats["restart_deep_prunes"] == 1
    assert (mitm_dir / "prune_epochs.json").exists()
    assert r1.rewritten_text is not None


def test_reactive_compaction_on_server_upstream_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When server confirms upstream_eviction on a wire-identical request, the next
    turn triggers reactive compaction and persists the epoch (without guessing TTL).
    """
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "0")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "1")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY_IDLE_SEC", "9999")
    monkeypatch.setenv("FROSTBYTE_REACTIVE_COMPACT_MIN_PROMPT_TOKENS", "1000")
    monkeypatch.setenv("FROSTBYTE_REACTIVE_COMPACT_MIN_SAVED_TOKENS", "1000")
    monkeypatch.setenv("FROSTBYTE_REACTIVE_COMPACT_MIN_RATIO", "0.10")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    contents = _build_large_session_contents()
    body = json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents}})
    hdrs = {"authorization": "Bearer <redacted>"}

    pipe = MitmPipeline(mitm_dir=mitm_dir)
    r1 = asyncio.run(pipe.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body))
    pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 80000, "cachedContentTokenCount": 75000}}}).encode("utf-8"),
        metadata=r1.metadata,
    )
    assert pipe.stats["expiry_compactions"] == 0

    # Identical request returns cached=0 -> upstream_eviction marks session evicted.
    r2 = asyncio.run(pipe.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body))
    pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 80000, "cachedContentTokenCount": 0}}}).encode("utf-8"),
        metadata=r2.metadata,
    )
    sk = r2.metadata["frostbyte_req"]["session_key"]
    assert sk in pipe._server_evicted_sessions

    # Next turn reacts to confirmed server eviction -> compacts once & persists epoch.
    r3 = asyncio.run(pipe.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body))
    assert pipe.stats["expiry_compactions"] == 1
    assert sk not in pipe._server_evicted_sessions
    assert (mitm_dir / "prune_epochs.json").exists()
    assert r3.rewritten_text is not None


def test_hydrogen_mid_idle_not_compacted_prefix_identical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hydrogen empirical TTL is ~1800s; at idle=600s neither expiry-compact nor
    restart deep-prune may fire, keeping the prefix identical.
    """
    import time

    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "1")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "1")
    monkeypatch.delenv("FROSTBYTE_COMPACTION_ON_EXPIRY_IDLE_SEC", raising=False)
    monkeypatch.delenv("FROSTBYTE_RESTART_DEEP_PRUNE_MIN_IDLE_SEC", raising=False)
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    contents = _build_large_session_contents()
    body = json.dumps({"model": "gemini-4-hydrogen", "project": "p1", "request": {"contents": contents}})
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

    act_path = mitm_dir / "session_activity.json"
    act = json.loads(act_path.read_text(encoding="utf-8"))
    for k in list(act.keys()):
        act[k] = time.time() - 600.0
    act_path.write_text(json.dumps(act), encoding="utf-8")

    addon_b = MitmPipeline(mitm_dir=mitm_dir)
    r1 = asyncio.run(addon_b.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body))
    assert addon_b.stats["restart_deep_prunes"] == 0
    assert addon_b.stats["expiry_compactions"] == 0
    out = json.loads(r1.rewritten_text)["request"]["contents"] if r1.rewritten_text else contents
    assert "[pruned " not in out[2]["parts"][0]["functionResponse"]["response"]["output"]


def test_helium_idle_190s_compacts_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Helium empirical TTL is ~180s; at idle=190s expiry/restart prune runs immediately."""
    import time

    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "1")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "1")
    monkeypatch.delenv("FROSTBYTE_COMPACTION_ON_EXPIRY_IDLE_SEC", raising=False)
    monkeypatch.delenv("FROSTBYTE_RESTART_DEEP_PRUNE_MIN_IDLE_SEC", raising=False)
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    contents = _build_large_session_contents()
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

    act_path = mitm_dir / "session_activity.json"
    act = json.loads(act_path.read_text(encoding="utf-8"))
    for k in list(act.keys()):
        act[k] = time.time() - 190.0
    act_path.write_text(json.dumps(act), encoding="utf-8")

    addon_b = MitmPipeline(mitm_dir=mitm_dir)
    r1 = asyncio.run(addon_b.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body))
    assert (addon_b.stats["restart_deep_prunes"] + addon_b.stats["expiry_compactions"]) == 1
    assert r1.rewritten_text is not None


def test_reactive_eviction_small_reduction_rejected_and_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default break-even gate must REJECT reactive compaction when prompt size / savings
    are small, leaving contents untouched and logging reactive_breakeven_rejected.
    """
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "0")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "1")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY_IDLE_SEC", "9999")
    monkeypatch.delenv("FROSTBYTE_REACTIVE_COMPACT_MIN_PROMPT_TOKENS", raising=False)
    monkeypatch.delenv("FROSTBYTE_REACTIVE_COMPACT_MIN_SAVED_TOKENS", raising=False)
    monkeypatch.delenv("FROSTBYTE_REACTIVE_COMPACT_MIN_RATIO", raising=False)
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    contents = _build_large_session_contents()
    body = json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents}})
    hdrs = {"authorization": "Bearer <redacted>"}

    pipe = MitmPipeline(mitm_dir=mitm_dir)
    r1 = asyncio.run(pipe.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body))
    pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 80000, "cachedContentTokenCount": 75000}}}).encode("utf-8"),
        metadata=r1.metadata,
    )
    r2 = asyncio.run(pipe.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body))
    pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 80000, "cachedContentTokenCount": 0}}}).encode("utf-8"),
        metadata=r2.metadata,
    )
    r3 = asyncio.run(pipe.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body))
    assert pipe.stats["expiry_compactions"] == 0
    out = json.loads(r3.rewritten_text)["request"]["contents"] if r3.rewritten_text else contents
    assert "[pruned " not in out[2]["parts"][0]["functionResponse"]["response"]["output"]
    dbg = (mitm_dir / "debug.jsonl").read_text(encoding="utf-8", errors="replace")
    assert "EXPIRY-COMPACT-SKIP reason=reactive_breakeven_rejected" in dbg


def test_neon_empirical_ttl_and_tightened_reactive_breakeven_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gemini-4-neon must resolve empirical 1800s TTL and default reactive compaction
    gate must require >=45k saved tokens & >=40% ratio to prevent double cache drops
    after a transient upstream_eviction.
    """
    from frostbyte.mitm_pipeline import DEFAULT_MODEL_CACHE_TTL_SEC

    monkeypatch.delenv("FROSTBYTE_REACTIVE_COMPACT_MIN_SAVED_TOKENS", raising=False)
    monkeypatch.delenv("FROSTBYTE_REACTIVE_COMPACT_MIN_RATIO", raising=False)
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()
    pipe = MitmPipeline(mitm_dir=mitm_dir)
    assert DEFAULT_MODEL_CACHE_TTL_SEC.get("neon") == 1800.0
    ttl_val, ttl_src = pipe._resolve_model_cache_ttl_sec("gemini-4-neon-high")
    assert ttl_val == 1800.0
    assert ttl_src == "empirical:neon"
    assert pipe.reactive_compact_min_saved_tokens == 45000
    assert pipe.reactive_compact_min_ratio == 0.40


def test_hard_size_cap_compacts_large_prompt_with_breakeven_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When prompt exceeds hard_size_compact_tokens and reduction passes the break-even
    gate, high-reduction compaction runs even at idle=0 and persists the epoch.
    """
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "0")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "0")
    monkeypatch.setenv("FROSTBYTE_HARD_SIZE_COMPACT_TOKENS", "2000")
    monkeypatch.setenv("FROSTBYTE_REACTIVE_COMPACT_MIN_SAVED_TOKENS", "1000")
    monkeypatch.setenv("FROSTBYTE_REACTIVE_COMPACT_MIN_RATIO", "0.20")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    contents = _build_large_session_contents()
    body = json.dumps({"model": "gemini-4-hydrogen", "project": "p1", "request": {"contents": contents}})
    hdrs = {"authorization": "Bearer <redacted>"}

    pipe = MitmPipeline(mitm_dir=mitm_dir)
    r1 = asyncio.run(pipe.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body))
    assert pipe.stats["restart_deep_prunes"] == 1
    assert (mitm_dir / "prune_epochs.json").exists()
    assert r1.rewritten_text is not None
    dbg = (mitm_dir / "debug.jsonl").read_text(encoding="utf-8", errors="replace")
    assert "reason=hard_size_cap" in dbg


def test_externalize_preserve_raw_indices_persists_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Raw-preserved large functionResponse indices from preserve_latest=True must be
    persisted in prune_epochs.json and remain protected after a process restart.
    """
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "0")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "0")
    monkeypatch.setenv("FROSTBYTE_MITM_EXTERNALIZE", "1")
    monkeypatch.setenv("FROSTBYTE_MITM_EXTERNALIZE_MIN_BYTES", "4096")
    monkeypatch.setenv("FROSTBYTE_MITM_EXTERNALIZE_PRESERVE_LATEST", "1")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    huge_out = "LOG LINE\n" * 900
    contents1 = [
        {"role": "user", "parts": [{"text": "Start session for persistent externalize pin."}]},
        {"role": "model", "parts": [{"functionCall": {"id": "big1", "name": "run_command", "args": {"CommandLine": "cat big.log"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"id": "big1", "name": "run_command", "response": {"output": huge_out}}}]},
    ]
    hdrs = {"authorization": "Bearer <redacted>"}

    pipe_a = MitmPipeline(mitm_dir=mitm_dir)
    r1 = asyncio.run(pipe_a.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents1}})))
    c1 = json.loads(r1.rewritten_text)["request"]["contents"] if r1.rewritten_text else contents1
    assert "archived in ContextStore" not in c1[2]["parts"][0]["functionResponse"]["response"]["output"]
    assert (mitm_dir / "prune_epochs.json").exists()

    # Simulate process restart with new MitmPipeline loading prune_epochs.json.
    pipe_b = MitmPipeline(mitm_dir=mitm_dir)
    contents2 = contents1 + [
        {"role": "model", "parts": [{"text": "Menganalisis output log setelah restart."}]},
        {"role": "user", "parts": [{"text": "Lanjutkan."}]},
    ]
    r2 = asyncio.run(pipe_b.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents2}})))
    c2 = json.loads(r2.rewritten_text)["request"]["contents"] if r2.rewritten_text else contents2
    assert "archived in ContextStore" not in c2[2]["parts"][0]["functionResponse"]["response"]["output"]
    assert c2[2] == c1[2]


def _make_usage_bytes(prompt_tokens: int, cached_tokens: int) -> bytes:
    return json.dumps({
        "response": {
            "usageMetadata": {
                "promptTokenCount": prompt_tokens,
                "cachedContentTokenCount": cached_tokens,
            }
        }
    }).encode("utf-8")


def test_hard_size_cap_rejection_preserves_persisted_expiry_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for 01:00:39Z cache drop: when a session already has a persisted
    mode='expiry' prune epoch and raw_text crosses hard_size_compact_tokens, a rejected
    hard-size break-even check must NOT skip reapplying the expiry epoch.
    """
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "0")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "1")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY_IDLE_SEC", "60")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY_KEEP_TAIL_MSGS", "2")
    monkeypatch.setenv("FROSTBYTE_HARD_SIZE_COMPACT_TOKENS", "50000")
    monkeypatch.setenv("FROSTBYTE_REACTIVE_COMPACT_MIN_SAVED_TOKENS", "999999")
    monkeypatch.setenv("FROSTBYTE_REACTIVE_COMPACT_MIN_RATIO", "0.95")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    contents = _build_large_session_contents()
    hdrs = {"authorization": "Bearer <redacted>"}
    pipe = MitmPipeline(mitm_dir=mitm_dir)

    # Turn 1: establish session and warm cache.
    r1 = asyncio.run(pipe.process_request(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        headers=hdrs,
        raw_text=json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents}}),
    ))
    pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=_make_usage_bytes(prompt_tokens=10000, cached_tokens=9000),
        metadata=r1.metadata,
    )

    # Simulate idle >= 60s so EXPIRY-COMPACT creates a persisted mode='expiry' epoch.
    for k in list(pipe._last_session_response_ts.keys()):
        pipe._last_session_response_ts[k] = time.monotonic() - 120.0
    contents2 = contents + [
        {"role": "model", "parts": [{"text": "Proceeding."}]},
        {"role": "user", "parts": [{"text": "Next step."}]},
    ]
    r2 = asyncio.run(pipe.process_request(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        headers=hdrs,
        raw_text=json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents2}}),
    ))
    c2 = json.loads(r2.rewritten_text)["request"]["contents"]
    assert "[pruned " in c2[2]["parts"][0]["functionResponse"]["response"]["output"]
    assert pipe.stats["expiry_compactions"] == 1
    pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=_make_usage_bytes(prompt_tokens=6000, cached_tokens=0),
        metadata=r2.metadata,
    )

    # Turn 3 (warm, idle ~0s): lower hard_size_compact_tokens so hard_size_triggered=True
    # while break-even gate rejects. Expiry epoch MUST still be reapplied identically!
    pipe.hard_size_compact_tokens = 100
    contents3 = contents2 + [
        {"role": "model", "parts": [{"text": "Done checking."}]},
        {"role": "user", "parts": [{"text": "Continue."}]},
    ]
    r3 = asyncio.run(pipe.process_request(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        headers=hdrs,
        raw_text=json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents3}}),
    ))
    c3 = json.loads(r3.rewritten_text)["request"]["contents"]
    assert c3[2] == c2[2], "Persisted expiry stub must remain applied after hard-size break-even rejection"
    dbg = (mitm_dir / "debug.jsonl").read_text(encoding="utf-8", errors="replace")
    assert "HARD-SIZE-COMPACT-SKIP reason=breakeven_rejected" in dbg
    assert "EXPIRY-COMPACT reason=reapply" in dbg


def test_hard_size_cap_subtracts_persisted_expiry_saved_chars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """est_prompt_tokens must subtract persisted expiry saved_chars so hard_size_compact_tokens
    does not fire spuriously when post-expiry prompt size is well below the cap.
    """
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "0")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "1")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY_IDLE_SEC", "60")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY_KEEP_TAIL_MSGS", "2")
    monkeypatch.setenv("FROSTBYTE_HARD_SIZE_COMPACT_TOKENS", "200000")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    contents = _build_large_session_contents()
    hdrs = {"authorization": "Bearer <redacted>"}
    pipe = MitmPipeline(mitm_dir=mitm_dir)

    raw1 = json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents}})
    r1 = asyncio.run(pipe.process_request(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        headers=hdrs,
        raw_text=raw1,
    ))
    pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=_make_usage_bytes(prompt_tokens=10000, cached_tokens=9000),
        metadata=r1.metadata,
    )

    for k in list(pipe._last_session_response_ts.keys()):
        pipe._last_session_response_ts[k] = time.monotonic() - 120.0
    contents2 = contents + [
        {"role": "model", "parts": [{"text": "Ok."}]},
        {"role": "user", "parts": [{"text": "Next."}]},
    ]
    raw2 = json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents2}})
    r2 = asyncio.run(pipe.process_request(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        headers=hdrs,
        raw_text=raw2,
    ))
    pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=_make_usage_bytes(prompt_tokens=4000, cached_tokens=0),
        metadata=r2.metadata,
    )

    # Set hard_size_compact_tokens between post-expiry tokens and raw tokens.
    epoch = next(iter(pipe._prune_epochs.values()))
    saved_chars = int(epoch.get("saved_chars") or 0)
    assert saved_chars > 4000
    raw_tok = len(raw2) // 4
    post_tok = (len(raw2) - saved_chars) // 4
    assert raw_tok > post_tok + 500
    pipe.hard_size_compact_tokens = post_tok + 250

    contents3 = contents2 + [
        {"role": "model", "parts": [{"text": "Step 3."}]},
        {"role": "user", "parts": [{"text": "Go."}]},
    ]
    r3 = asyncio.run(pipe.process_request(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        headers=hdrs,
        raw_text=json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents3}}),
    ))
    assert r3.rewritten_text is not None
    dbg = (mitm_dir / "debug.jsonl").read_text(encoding="utf-8", errors="replace")
    assert "HARD-SIZE-COMPACT-SKIP" not in dbg
    assert "EXPIRY-COMPACT reason=reapply" in dbg


def test_cache_drop_diff_does_not_blame_upstream_on_stale_lane_flip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a request's lane_root flips back to a TTL-expired track while another lane
    was recently warm, CACHE-DROP-DIFF must diagnose msg[0]_changed against the warm lane
    instead of falsely reporting upstream_eviction against the stale track.
    """
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "0")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "0")
    monkeypatch.setenv("FROSTBYTE_HARD_SIZE_COMPACT_TOKENS", "0")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    hdrs = {"authorization": "Bearer <redacted>"}
    pipe = MitmPipeline(mitm_dir=mitm_dir)
    sys_inst = {"parts": [{"text": "Conversation ID: 596cd5f3-a11a-481f-8abc-e4665cebe0d1"}]}

    # Turn 1: Lane A (will become stale).
    c_a = [
        {"role": "user", "parts": [{"text": "Lane A root prompt."}]},
        {"role": "model", "parts": [{"text": "Ack A."}]},
        {"role": "user", "parts": [{"text": "Continue A."}]},
    ]
    r1 = asyncio.run(pipe.process_request(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        headers=hdrs,
        raw_text=json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"systemInstruction": sys_inst, "contents": c_a}}),
    ))
    pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=_make_usage_bytes(prompt_tokens=73569, cached_tokens=71045),
        metadata=r1.metadata,
    )
    # Age Lane A past TTL (76 minutes ago).
    for tracks in pipe._session_cache_tracks.values():
        for snap in tracks.values():
            snap["updated_at"] = time.time() - 4560.0

    # Turn 2: Lane B is warm (updated 1s ago, cached_tokens=126054).
    c_b = [
        {"role": "user", "parts": [{"text": "Lane B mutated root prompt."}]},
        {"role": "model", "parts": [{"text": "Ack B."}]},
        {"role": "user", "parts": [{"text": "Continue B."}]},
    ]
    r2 = asyncio.run(pipe.process_request(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        headers=hdrs,
        raw_text=json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"systemInstruction": sys_inst, "contents": c_b}}),
    ))
    pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=_make_usage_bytes(prompt_tokens=128923, cached_tokens=126054),
        metadata=r2.metadata,
    )

    # Turn 3: Flips back to Lane A root with cached_tokens=0 (1s after Lane B).
    c_a2 = c_a + [
        {"role": "model", "parts": [{"text": "Step 2."}]},
        {"role": "user", "parts": [{"text": "Step 3."}]},
    ]
    r3 = asyncio.run(pipe.process_request(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        headers=hdrs,
        raw_text=json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"systemInstruction": sys_inst, "contents": c_a2}}),
    ))
    res3 = pipe.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=_make_usage_bytes(prompt_tokens=127499, cached_tokens=0),
        metadata=r3.metadata,
    )
    assert res3.usage_entry["cache_drop_reason"] == "msg[0]_changed"
    assert res3.usage_entry.get("wire_identical") is False


def test_native_compact_evicts_stale_restart_epoch_preventing_mid_session_cache_drop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Incident 2026-12-27 regression: a persisted pre-/compact restart prune epoch must be
    evicted immediately when /compact resets contents, so it cannot lie dormant and detonate
    mid-session (msg[4]_restart_deep_prune) once post-/compact len(contents) reaches old cutoff.
    """
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "1")
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE_MIN_IDLE_SEC", "0")
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE_KEEP_TAIL_MSGS", "2")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "0")
    monkeypatch.setenv("FROSTBYTE_HARD_SIZE_COMPACT_TOKENS", "0")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    hdrs = {"authorization": "Bearer <redacted>"}
    sys_inst = {"parts": [{"text": "Conversation ID: 8cfd9e19-d7fd-42c4-9841-9ec0666483c3"}]}

    # 1. Pre-/compact session builds and persists a restart prune epoch (cutoff > 0).
    pre_contents = _build_large_session_contents()
    pipe_a = MitmPipeline(mitm_dir=mitm_dir)
    r_pre = asyncio.run(pipe_a.process_request(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        headers=hdrs,
        raw_text=json.dumps({"model": "gemini-4-neon-high", "project": "p1", "request": {"systemInstruction": sys_inst, "contents": pre_contents}}),
    ))
    pipe_a.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=_make_usage_bytes(prompt_tokens=20000, cached_tokens=18000),
        metadata=r_pre.metadata,
    )

    # Restart proxy -> creates persisted restart prune epoch for this conversation.
    pipe_b = MitmPipeline(mitm_dir=mitm_dir)
    r_restart = asyncio.run(pipe_b.process_request(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        headers=hdrs,
        raw_text=json.dumps({"model": "gemini-4-neon-high", "project": "p1", "request": {"systemInstruction": sys_inst, "contents": pre_contents}}),
    ))
    pipe_b.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=_make_usage_bytes(prompt_tokens=10000, cached_tokens=0),
        metadata=r_restart.metadata,
    )
    assert pipe_b.stats["restart_deep_prunes"] == 1
    assert len(pipe_b._prune_epochs) == 1
    sk = next(iter(pipe_b._prune_epochs.keys()))
    old_cutoff = int(pipe_b._prune_epochs[sk]["cutoff"])
    assert old_cutoff >= 4
    assert pipe_b._prune_epochs[sk].get("origin_hash")
    pipe_b._externalize_preserved_raw_indices[sk] = {91}

    # 2. User runs /compact: contents resets to a short history starting with <CONTEXT_SUMMARY>.
    post_contents: list[dict[str, object]] = [
        {"role": "user", "parts": [{"text": "<CONTEXT_SUMMARY>\nSummary of prior session.\n</CONTEXT_SUMMARY>\nContinue."}]},
        {"role": "model", "parts": [{"text": "Ready to continue."}]},
    ]
    r_cp1 = asyncio.run(pipe_b.process_request(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        headers=hdrs,
        raw_text=json.dumps({"model": "gemini-4-neon-high", "project": "p1", "request": {"systemInstruction": sys_inst, "contents": post_contents}}),
    ))
    pipe_b.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=_make_usage_bytes(prompt_tokens=3000, cached_tokens=0),
        metadata=r_cp1.metadata,
    )
    # Stale epoch and stale externalize pins MUST be evicted immediately!
    assert sk not in pipe_b._prune_epochs
    assert sk not in pipe_b._externalize_preserved_raw_indices

    # 3. Grow post-/compact conversation past old_cutoff with large tool/model messages.
    #    The stale pre-/compact epoch must NOT detonate and mutate msg[4] or trigger restart prune!
    large_model_txt = "Detailed analysis " + ("alpha " * 900)
    large_tool_txt = "Tool output " + ("beta " * 1500)
    while len(post_contents) < old_cutoff + 4:
        post_contents.append({"role": "user", "parts": [{"text": "Run next step"}]})
        post_contents.append({"role": "model", "parts": [{"text": large_model_txt}]})
        post_contents.append({
            "role": "user",
            "parts": [{"functionResponse": {"name": "read_file", "response": {"output": large_tool_txt}}}],
        })
    r_grow = asyncio.run(pipe_b.process_request(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        headers=hdrs,
        raw_text=json.dumps({"model": "gemini-4-neon-high", "project": "p1", "request": {"systemInstruction": sys_inst, "contents": post_contents}}),
    ))
    req_meta_grow = r_grow.metadata.get("frostbyte_req") or {}
    assert not req_meta_grow.get("restart_prune_stub_indices")
    assert not req_meta_grow.get("restart_prune_model_summary_indices")
    if r_grow.rewritten_text:
        sent_contents = json.loads(r_grow.rewritten_text)["request"]["contents"]
        assert "summarized from turn" not in json.dumps(sent_contents)
    dbg = (mitm_dir / "debug.jsonl").read_text(encoding="utf-8", errors="replace")
    assert "PRUNE-EPOCH-INVALIDATED" in dbg


def test_legacy_prune_epoch_without_origin_hash_backfills_and_evicts_on_origin_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Legacy prune_epochs.json records lacking origin_hash must backfill origin_hash when
    actively matched (no surprise drop), then evict cleanly if origin_hash later changes
    even when len(contents) >= cutoff.
    """
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "1")
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE_MIN_IDLE_SEC", "9999")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "0")
    monkeypatch.setenv("FROSTBYTE_HARD_SIZE_COMPACT_TOKENS", "0")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    hdrs = {"authorization": "Bearer <redacted>"}
    sys_inst = {"parts": [{"text": "Conversation ID: 11111111-2222-3333-4444-555555555555"}]}
    contents_a = _build_large_session_contents()

    pipe = MitmPipeline(mitm_dir=mitm_dir)
    # Prime once to discover exact session_key, then inject a legacy epoch without origin_hash.
    r0 = asyncio.run(pipe.process_request(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        headers=hdrs,
        raw_text=json.dumps({"model": "gemini-4-neon-high", "project": "p1", "request": {"systemInstruction": sys_inst, "contents": contents_a}}),
    ))
    sk = next(iter(pipe._restart_compact_checked))
    pipe._prune_epochs[sk] = {
        "mode": "restart",
        "cutoff": 4,
        "preserved_idx": None,
        "stub_indices": [1, 3],
        "model_summary_indices": [],
        "externalize_raw_indices": [],
        "memory_digest": "",
        "memory_rev": 0,
        "memory_block": "",
        "updated_at": time.time(),
    }

    # Matching lineage -> stays active and backfills origin_hash
    r1 = asyncio.run(pipe.process_request(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        headers=hdrs,
        raw_text=json.dumps({"model": "gemini-4-neon-high", "project": "p1", "request": {"systemInstruction": sys_inst, "contents": contents_a}}),
    ))
    assert sk in pipe._prune_epochs
    assert pipe._prune_epochs[sk].get("origin_hash")
    req_meta_1 = r1.metadata.get("frostbyte_req") or {}
    assert req_meta_1.get("restart_prune_stub_indices")

    # Same length (>= cutoff), different contents[0] (lineage changed / compacted) -> evicted!
    import copy

    contents_b = copy.deepcopy(contents_a)
    contents_b[0] = {"role": "user", "parts": [{"text": "<CONTEXT_SUMMARY>\nBrand new compacted lineage.\n</CONTEXT_SUMMARY>"}]}
    r2 = asyncio.run(pipe.process_request(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        headers=hdrs,
        raw_text=json.dumps({"model": "gemini-4-neon-high", "project": "p1", "request": {"systemInstruction": sys_inst, "contents": contents_b}}),
    ))
    assert sk not in pipe._prune_epochs
    req_meta_2 = r2.metadata.get("frostbyte_req") or {}
    assert not req_meta_2.get("restart_prune_stub_indices")






