"""Regression tests for structured epoch memory, verification gate, and cache stability."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from frostbyte.context_store import ContextStore, prune_restart_context
from frostbyte.epoch_compactor import build_compaction_pair, build_llm_compaction_pair
from frostbyte.epoch_memory import (
    EPOCH_MEMORY_MARKER,
    extract_memory_from_contents,
    extract_structured_memory,
    merge_epoch_memory,
    render_epoch_memory_block,
    set_idea_status,
    verify_summary_grounding,
)
from frostbyte.mitm_pipeline import MitmPipeline


def _real_incident_report() -> str:
    """Reproduces the 2026-12-21 incident report containing two IDEAS."""
    return (
        "Laporan audit cache & pagar reaktif:\n"
        + ("Narasi investigasi detail panjang yang boleh dipadatkan tanpa kehilangan fakta inti.\n" * 160)
        + "\nROOT CAUSE\n"
        + "- TTL cache per model belum diperbarui otomatis dari usage.jsonl terbaru.\n"
        + "\nDECISION\n"
        + "- Pertahankan batas keras 220000 tokens dan ambang helium 180s serta hydrogen 1800s.\n"
        + "- DILARANG menangkap atau menyimpan token autentikasi.\n"
        + "\nVERIFY\n"
        + "- Suite lulus: 1050 passed, 1 warning in 61.20s; commit 36c949e dan c4a98f5.\n"
        + "- File terkait: src/frostbyte/mitm_pipeline.py:2330 dan src/frostbyte/context_store.py:1200.\n"
        + "\nRISKS\n"
        + "- Sampel gap >180s pada helium masih kecil.\n"
        + "\nIDEAS\n"
        + "- refresh TTL berkala dari usage.jsonl\n"
        + "- persempit deepcopy evaluasi pagar\n"
        + "\nUNVERIFIED\n"
        + "- Belum diuji di beban produksi 24 jam penuh.\n"
    )


def _incident_contents() -> list[dict[str, object]]:
    big_log = "INFO frame=2048 cache=miss bytes=4096\n" * 800
    return [
        {"role": "user", "parts": [{"text": "Audit cache dan laporkan hasilnya. DILARANG simpan token auth."}]},
        {"role": "model", "parts": [{"functionCall": {"id": "c1", "name": "run_command", "args": {"CommandLine": "audit"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"id": "c1", "name": "run_command", "response": {"output": big_log}}}]},
        {"role": "model", "parts": [{"text": _real_incident_report()}]},
        {"role": "user", "parts": [{"text": "Lanjutkan pengecekan."}]},
        {"role": "model", "parts": [{"text": "Siap melanjutkan."}]},
        {"role": "user", "parts": [{"text": "Bagaimana status terbaru?"}]},
        {"role": "model", "parts": [{"text": "Semua aman."}]},
        {"role": "user", "parts": [{"text": "Cek ide tadi."}]},
        {"role": "model", "parts": [{"text": "Memeriksa."}]},
    ]


def test_incident_2026_12_21_ideas_survive_restart_deep_prune(tmp_path: Path) -> None:
    store = ContextStore(tmp_path / "context.db")
    contents = _incident_contents()

    res = prune_restart_context(contents, store, keep_tail_msgs=6, min_tool_chars=400, min_model_chars=1200)
    assert res["model_summaries_count"] == 1

    summary = contents[3]["parts"][0]["text"]
    assert "refresh TTL berkala dari usage.jsonl" in summary
    assert "persempit deepcopy evaluasi pagar" in summary
    assert "220000 tokens" in summary or "180s" in summary
    assert "DILARANG" in summary


def test_incident_2026_12_21_ideas_and_numbers_survive_epoch_compaction() -> None:
    contents = _incident_contents()
    # Force a tight budget to prove narrative yields before protected ideas/decisions
    pair, _ = build_compaction_pair(contents[:4], budget=2200)
    compacted_text = pair[0]["parts"][0]["text"]

    assert "refresh TTL berkala dari usage.jsonl" in compacted_text
    assert "persempit deepcopy evaluasi pagar" in compacted_text
    assert "36c949e" in compacted_text
    assert "c4a98f5" in compacted_text
    assert "1050 passed" in compacted_text
    assert "220000 tokens" in compacted_text
    assert "DILARANG" in compacted_text


def test_context_store_persists_structured_epoch_memory_and_keeps_timestamp(tmp_path: Path) -> None:
    db_path = tmp_path / "context.db"
    store_a = ContextStore(db_path)
    mem = extract_memory_from_contents(
        _incident_contents()[:4],
        expansion_proposals=[
            {
                "title": "Tambahkan metrics TTL cache",
                "why": "Pantau drift TTL helium/hydrogen",
                "files": ["src/frostbyte/dashboard.py"],
                "status": "open",
            }
        ],
    )
    saved1 = store_a.save_epoch_memory("sess-1", mem, now=1000.0)
    assert saved1["changed"] is True
    assert saved1["revision"] == 1
    assert saved1["updated_at"] == 1000.0

    # Same digest -> revision unchanged AND stored updated_at preserved
    saved2 = store_a.save_epoch_memory("sess-1", mem, now=2000.0)
    assert saved2["changed"] is False
    assert saved2["revision"] == 1
    assert saved2["updated_at"] == 1000.0

    # Simulated process restart: fresh ContextStore reads exact same structured state
    store_b = ContextStore(db_path)
    loaded = store_b.load_epoch_memory("sess-1")
    assert loaded is not None
    lm = loaded["memory"]
    idea_texts = [i["text"] for i in lm["ideas"]]
    assert any("refresh TTL berkala dari usage.jsonl" in t for t in idea_texts)
    assert any("persempit deepcopy evaluasi pagar" in t for t in idea_texts)
    assert any("Tambahkan metrics TTL cache" in t for t in idea_texts)
    assert "36c949e" in lm["hashes"]
    assert "c4a98f5" in lm["hashes"]
    assert any("src/frostbyte/dashboard.py" in f for f in lm["files"])
    assert any("DILARANG" in c for c in lm["constraints"])
    assert lm["risks"]
    assert lm["unverified"]


def test_verification_gate_rejects_fabricated_hash_or_number() -> None:
    source = _real_incident_report()
    good_summary = (
        "DECISION: pertahankan batas 220000 tokens dan commit 36c949e pada src/frostbyte/mitm_pipeline.py:2330."
    )
    ok_good, rep_good = verify_summary_grounding(good_summary, source)
    assert ok_good is True
    assert rep_good == {"ungrounded_hashes": [], "ungrounded_numbers": [], "ungrounded_paths": []}

    bad_summary = (
        "DECISION: commit deadbeef1234 meningkatkan suite menjadi 9999 passed di src/frostbyte/phantom_file.py."
    )
    ok_bad, rep_bad = verify_summary_grounding(bad_summary, source)
    assert ok_bad is False
    assert "deadbeef1234" in rep_bad["ungrounded_hashes"]
    assert any("9999" in n for n in rep_bad["ungrounded_numbers"])
    assert "src/frostbyte/phantom_file.py" in rep_bad["ungrounded_paths"]


def test_build_llm_compaction_pair_rejects_ungrounded_llm_summary() -> None:
    segment = _incident_contents()[:4]
    hallucinated = (
        "### Summary\n"
        "- Fixed everything in commit abcdef9999 with 4242 passed tests.\n"
    )
    pair, stats = build_llm_compaction_pair(
        hallucinated,
        segment,
        budget=4000,
        segment=segment,
    )
    assert stats["verification_gate_rejected"] == 1
    assert stats["ungrounded_count"] >= 2
    out_text = pair[0]["parts"][0]["text"]
    assert "abcdef9999" not in out_text
    assert "4242 passed" not in out_text
    # Deterministic fallback still preserves both real ideas
    assert "refresh TTL berkala dari usage.jsonl" in out_text
    assert "persempit deepcopy evaluasi pagar" in out_text


def test_idea_cap_marks_overflow_discarded_explicitly() -> None:
    mem = extract_structured_memory("IDEAS\n" + "\n".join(f"- Ide nomor {i}" for i in range(1, 26)))
    bounded = merge_epoch_memory({}, mem, max_open_ideas=20, max_resolved_ideas=10)
    open_ideas = [i for i in bounded["ideas"] if i["status"] == "open"]
    discarded_ideas = [i for i in bounded["ideas"] if i["status"] == "discarded"]
    assert len(open_ideas) == 20
    assert len(discarded_ideas) == 5
    assert all(i.get("status_reason") == "cap_overflow" for i in discarded_ideas)

    assert set_idea_status(bounded, "Ide nomor 25", "done", reason="implemented") is True
    assert any(i["status"] == "done" and "Ide nomor 25" in i["text"] for i in bounded["ideas"])


def test_render_epoch_memory_block_is_byte_stable() -> None:
    mem = extract_structured_memory(_real_incident_report())
    b1 = render_epoch_memory_block(mem, revision=3)
    b2 = render_epoch_memory_block(mem, revision=3)
    assert b1 == b2
    assert b1.startswith(EPOCH_MEMORY_MARKER)
    assert "refresh TTL berkala dari usage.jsonl" in b1
    assert "persempit deepcopy evaluasi pagar" in b1


def test_mitm_pipeline_supplement_stable_across_turns_and_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "1")
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE_MIN_IDLE_SEC", "0")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "0")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    contents = _incident_contents()
    body = json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents}})
    hdrs = {"authorization": "Bearer tok-test"}

    # Process A warms session
    pipe_a = MitmPipeline(mitm_dir=mitm_dir)
    r0 = asyncio.run(
        pipe_a.process_request(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:streamGenerateContent?alt=sse",
            headers=hdrs,
            raw_text=body,
        )
    )
    pipe_a.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=json.dumps(
            {"response": {"usageMetadata": {"promptTokenCount": 50000, "cachedContentTokenCount": 40000}}}
        ).encode("utf-8"),
        metadata=r0.metadata,
    )

    # Process B simulates restart -> triggers deep prune + injects pinned epoch memory block
    pipe_b = MitmPipeline(mitm_dir=mitm_dir)
    r1 = asyncio.run(
        pipe_b.process_request(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:streamGenerateContent?alt=sse",
            headers=hdrs,
            raw_text=body,
        )
    )
    assert r1.rewritten_text is not None
    c1 = json.loads(r1.rewritten_text)["request"]["contents"]
    prefix_1 = json.dumps(c1[:4], ensure_ascii=False, sort_keys=True)
    assert EPOCH_MEMORY_MARKER in prefix_1
    assert "refresh TTL berkala dari usage.jsonl" in prefix_1
    assert "persempit deepcopy evaluasi pagar" in prefix_1

    # Turn 2 with new tail message appended: pruned prefix + supplement MUST be byte-identical
    contents_t2 = [
        *contents,
        {"role": "user", "parts": [{"text": "IDEAS\n- ide baru setelah epoch"}]},
        {"role": "model", "parts": [{"text": "Tercatat."}]},
    ]
    body_t2 = json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents_t2}})
    r2 = asyncio.run(
        pipe_b.process_request(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:streamGenerateContent?alt=sse",
            headers=hdrs,
            raw_text=body_t2,
        )
    )
    assert r2.rewritten_text is not None
    c2 = json.loads(r2.rewritten_text)["request"]["contents"]
    prefix_2 = json.dumps(c2[:4], ensure_ascii=False, sort_keys=True)
    assert prefix_2 == prefix_1

    # Process C simulates another restart: pinned supplement loaded from prune_epochs.json stays byte-identical
    pipe_c = MitmPipeline(mitm_dir=mitm_dir)
    r3 = asyncio.run(
        pipe_c.process_request(
            host="daily-cloudcode-pa.googleapis.com",
            path="/v1internal:streamGenerateContent?alt=sse",
            headers=hdrs,
            raw_text=body_t2,
        )
    )
    assert r3.rewritten_text is not None
    c3 = json.loads(r3.rewritten_text)["request"]["contents"]
    prefix_3 = json.dumps(c3[:4], ensure_ascii=False, sort_keys=True)
    assert prefix_3 == prefix_1
