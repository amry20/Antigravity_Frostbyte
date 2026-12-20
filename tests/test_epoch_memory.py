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


def test_slot_fill_prompt_and_verified_merge_gate() -> None:
    from frostbyte.epoch_memory import build_slot_fill_prompt, merge_verified_slot_fill

    free_prose = (
        "Catatan santai tanpa heading: sebaiknya nanti kita tambahkan alert TTL helium 180s "
        "dan verifikasi ulang commit 36c949e pada src/frostbyte/mitm_pipeline.py."
    )
    det_mem = extract_structured_memory(free_prose)
    prompt = build_slot_fill_prompt(free_prose, det_mem)
    assert "valid JSON ONLY" in prompt
    assert "EXISTING:" in prompt
    assert "SOURCE:" in prompt

    helper_json = """```json
    {
      "ideas": [
        "tambahkan alert TTL helium 180s berdasarkan src/frostbyte/mitm_pipeline.py",
        "optimasi ajaib commit deadbeef999 yang hemat 99999 tokens"
      ],
      "decisions": ["verifikasi ulang commit 36c949e"],
      "open_tasks": [],
      "constraints": [],
      "risks": [],
      "unverified": []
    }
    ```"""
    merged, stats = merge_verified_slot_fill(free_prose, det_mem, helper_json)
    assert stats["parse_ok"] is True
    assert stats["accepted"] == 2
    assert stats["rejected"] == 1
    assert any("deadbeef999" in str(r["ungrounded"]) for r in stats["rejected_items"])
    idea_texts = [i["text"] for i in merged["ideas"]]
    assert any("tambahkan alert TTL helium 180s" in t for t in idea_texts)
    assert not any("deadbeef999" in t for t in idea_texts)
    assert any("36c949e" in d for d in merged["decisions"])

    # Broken JSON never corrupts deterministic memory
    unchanged, bad_stats = merge_verified_slot_fill(free_prose, det_mem, "not valid json")
    assert bad_stats["parse_ok"] is False
    assert bad_stats["accepted"] == 0
    assert unchanged["hashes"] == det_mem["hashes"]


def test_context_store_list_and_update_idea_status(tmp_path: Path) -> None:
    db_path = tmp_path / "context.db"
    store = ContextStore(db_path)
    mem = extract_structured_memory(_real_incident_report())
    saved = store.save_epoch_memory("sess-alpha", mem)
    assert saved["revision"] == 1

    rows = store.list_epoch_memories(limit=10)
    assert len(rows) == 1
    assert rows[0]["session_key"] == "sess-alpha"
    assert rows[0]["counts"]["ideas_open"] == 2
    assert rows[0]["counts"]["ideas_done"] == 0

    updated = store.update_epoch_idea_status(
        "sess-alpha",
        "refresh TTL berkala",
        "done",
        reason="shipped",
    )
    assert updated is not None
    assert updated["revision"] == 2

    assert store.update_epoch_idea_status("missing-sess", "x", "done") is None
    assert store.update_epoch_idea_status("sess-alpha", "tidak ada ide ini", "done") is None

    reloaded = ContextStore(db_path).list_epoch_memories(limit=10)
    assert reloaded[0]["counts"]["ideas_open"] == 1
    assert reloaded[0]["counts"]["ideas_done"] == 1


def test_cli_memory_list_show_and_set_idea(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from frostbyte.cli import main as cli_main

    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(tmp_path))
    store = ContextStore(tmp_path / "context.db")
    store.save_epoch_memory("cli-sess", extract_structured_memory(_real_incident_report()))

    assert cli_main(["memory", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["ok"] is True
    assert listed["sessions"][0]["session_key"] == "cli-sess"

    assert cli_main(["memory", "show", "--sid", "cli-sess"]) == 0
    shown = capsys.readouterr().out
    assert "refresh TTL berkala dari usage.jsonl" in shown
    assert "persempit deepcopy evaluasi pagar" in shown

    assert cli_main([
        "memory", "set-idea", "--sid", "cli-sess",
        "--idea", "persempit deepcopy", "--status", "discarded", "--reason", "not needed", "--json",
    ]) == 0
    upd = json.loads(capsys.readouterr().out)
    assert upd["ok"] is True
    assert any(i["status"] == "discarded" and "persempit deepcopy" in i["text"] for i in upd["memory"]["ideas"])


def test_dashboard_epoch_memory_endpoints(tmp_path: Path) -> None:
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer
    from frostbyte.config import Config
    from frostbyte.dashboard import make_handler

    cfg = Config(data_dir=tmp_path)
    store = ContextStore(cfg.context_db_path)
    store.save_epoch_memory("dash-sess", extract_structured_memory(_real_incident_report()))
    store.put_slot_fill_cache("h1", "{}", model="gemini-3-flash", prompt_tokens=120, output_tokens=30, latency_ms=250)

    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, mitm_port=0))
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/epoch-memory") as resp:
            data = json.loads(resp.read().decode("utf-8"))
        assert data["ok"] is True
        assert any(s["session_key"] == "dash-sess" for s in data["sessions"])
        assert data["slot_fill_stats"] == {
            "entries": 1,
            "prompt_tokens": 120,
            "output_tokens": 30,
            "latency_ms": 250,
        }

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/epoch-memory?sid=dash-sess") as resp:
            one = json.loads(resp.read().decode("utf-8"))
        assert one["ok"] is True
        assert one["session_key"] == "dash-sess"
        assert one["slot_fill_stats"]["entries"] == 1

        # Round-trip status update: open -> done -> open
        for target_status in ("done", "open"):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/epoch-memory/idea-status",
                data=json.dumps({
                    "session_key": "dash-sess",
                    "idea_ref": "refresh TTL berkala",
                    "status": target_status,
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                upd = json.loads(resp.read().decode("utf-8"))
            assert upd["ok"] is True
            assert any(
                "refresh TTL berkala" in i["text"] and i["status"] == target_status
                for i in upd["memory"]["ideas"]
            )
    finally:
        server.shutdown()
        server.server_close()


def test_path_regex_extracts_jsonl_not_js() -> None:
    text = "Cek data di mitm/usage.jsonl dan config.json serta script app.js:12."
    mem = extract_structured_memory(text)
    assert "mitm/usage.jsonl" in mem["files"]
    assert "mitm/usage.js" not in mem["files"]
    assert "mitm/usage.json" not in mem["files"]
    assert "config.json" in mem["files"]
    assert "app.js:12" in mem["files"]


def test_free_text_sentences_captured_from_user_and_model_and_survive_compaction(tmp_path: Path) -> None:
    contents = [
        {"role": "user", "parts": [{"text": "Nanti refresh TTL berkala dari usage.jsonl."}]},
        {"role": "user", "parts": [{"text": "Folder itu biarkan saja, tidak usah dihapus dulu."}]},
        {"role": "model", "parts": [{"text": "Kita pakai arsitektur C saja mulai sekarang."}]},
        {"role": "model", "parts": [{"text": "Besok masih harus commit dan restart FrostByte."}]},
        {"role": "model", "parts": [{"text": "Narasi pengisi panjang " * 100}]},
        {"role": "user", "parts": [{"text": "Lanjut."}]},
        {"role": "model", "parts": [{"text": "Siap."}]},
        {"role": "user", "parts": [{"text": "Ok."}]},
        {"role": "model", "parts": [{"text": "Selesai."}]},
        {"role": "user", "parts": [{"text": "Status?"}]},
        {"role": "model", "parts": [{"text": "Aman."}]},
    ]
    mem = extract_memory_from_contents(contents[:4])
    assert any("refresh TTL berkala dari usage.jsonl" in i["text"] for i in mem["ideas"])
    assert "usage.jsonl" in mem["files"]
    assert "usage.js" not in mem["files"]
    assert any("tidak usah dihapus dulu" in c for c in mem["constraints"])
    assert any("Kita pakai arsitektur C saja" in d for d in mem["decisions"])
    assert any("Besok masih harus commit dan restart FrostByte" in t for t in mem["open_tasks"])

    # Survive epoch compaction
    pair, _ = build_compaction_pair(contents[:5], budget=2600)
    compacted = pair[0]["parts"][0]["text"]
    assert "refresh TTL berkala dari usage.jsonl" in compacted
    assert "tidak usah dihapus dulu" in compacted
    assert "Kita pakai arsitektur C saja" in compacted
    assert "Besok masih harus commit dan restart FrostByte" in compacted

    # Persist across restart in ContextStore
    db = tmp_path / "context.db"
    ContextStore(db).save_epoch_memory("free-sess", mem)
    reloaded = ContextStore(db).load_epoch_memory("free-sess")
    assert reloaded is not None
    rm = reloaded["memory"]
    assert any("refresh TTL berkala dari usage.jsonl" in i["text"] for i in rm["ideas"])
    assert any("tidak usah dihapus dulu" in c for c in rm["constraints"])
    assert any("Kita pakai arsitektur C saja" in d for d in rm["decisions"])
    assert any("Besok masih harus commit dan restart FrostByte" in t for t in rm["open_tasks"])


def test_run_slot_fill_skips_structured_report_and_caches_with_telemetry(tmp_path: Path) -> None:
    from frostbyte.epoch_memory import is_structured_report, run_slot_fill_with_cache

    report = _real_incident_report()
    assert is_structured_report(report) is True

    calls = 0

    def _mock_helper(prompt: str) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {
            "text": json.dumps({
                "ideas": [
                    "pantau anomali latensi proxy setiap malam",
                    "optimasi palsu commit deadbeef9999 hemat 88888 tokens",
                ],
                "decisions": [],
                "open_tasks": [],
                "constraints": [],
                "risks": [],
                "unverified": [],
            }),
            "prompt_tokens": 142,
            "output_tokens": 48,
            "latency_ms": 310,
        }

    store = ContextStore(tmp_path / "context.db")

    # 1. Structured report -> ZERO helper calls
    rep_contents = [{"role": "model", "parts": [{"text": report}]}]
    _, m_rep = run_slot_fill_with_cache(rep_contents, extract_memory_from_contents(rep_contents), store=store, slot_filler=_mock_helper)
    assert calls == 0
    assert m_rep["calls"] == 0

    # 2. Free prose -> 1 helper call, grounding gate rejects hallucinated item, telemetry persisted
    free_contents = [
        {"role": "user", "parts": [{"text": "Oh iya, pantau anomali latensi proxy setiap malam ya, kalau perlu."}]},
    ]
    det = extract_memory_from_contents(free_contents)
    mem1, m1 = run_slot_fill_with_cache(free_contents, det, store=store, slot_filler=_mock_helper)
    assert calls == 1
    assert m1["calls"] == 1
    assert m1["accepted"] == 1
    assert m1["rejected"] == 1
    assert m1["prompt_tokens"] == 142
    assert m1["output_tokens"] == 48
    assert m1["latency_ms"] == 310
    assert any("pantau anomali latensi proxy setiap malam" in i["text"] for i in mem1["ideas"])
    assert not any("deadbeef9999" in i["text"] for i in mem1["ideas"])

    # 3. Same text on fresh ContextStore (simulated restart) -> cache HIT, 0 extra calls
    store2 = ContextStore(tmp_path / "context.db")
    mem2, m2 = run_slot_fill_with_cache(free_contents, det, store=store2, slot_filler=_mock_helper)
    assert calls == 1  # unchanged!
    assert m2["cache_hits"] == 1
    assert m2["calls"] == 0
    assert any("pantau anomali latensi proxy setiap malam" in i["text"] for i in mem2["ideas"])
    stats = store2.get_slot_fill_stats()
    assert stats["entries"] == 1
    assert stats["prompt_tokens"] == 142
    assert stats["output_tokens"] == 48
    assert stats["latency_ms"] == 310


def test_run_slot_fill_fail_open_on_timeout(tmp_path: Path) -> None:
    from frostbyte.epoch_memory import run_slot_fill_with_cache

    def _timeout_helper(prompt: str) -> str:
        raise TimeoutError("helper timed out")

    store = ContextStore(tmp_path / "context.db")
    free_contents = [
        {"role": "user", "parts": [{"text": "Nanti refresh TTL berkala dari usage.jsonl."}]},
        {"role": "model", "parts": [{"text": "Kita pakai arsitektur C saja mulai sekarang."}]},
    ]
    det = extract_memory_from_contents(free_contents)
    mem, metrics = run_slot_fill_with_cache(free_contents, det, store=store, slot_filler=_timeout_helper)
    assert metrics["errors"] == 1
    assert any("refresh TTL berkala dari usage.jsonl" in i["text"] for i in mem["ideas"])
    assert any("Kita pakai arsitektur C saja" in d for d in mem["decisions"])


def test_mitm_pipeline_wires_slot_fill_and_fails_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE", "1")
    monkeypatch.setenv("FROSTBYTE_RESTART_DEEP_PRUNE_MIN_IDLE_SEC", "0")
    monkeypatch.setenv("FROSTBYTE_COMPACTION_ON_EXPIRY", "0")
    monkeypatch.setenv("FROSTBYTE_EPOCH_SLOT_FILL", "1")
    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()

    big_log = "INFO line ok bytes=4096\n" * 600
    contents = [
        {"role": "user", "parts": [{"text": "Oh iya, pantau anomali latensi proxy setiap malam ya."}]},
        {"role": "model", "parts": [{"functionCall": {"id": "c1", "name": "run_command", "args": {"CommandLine": "scan"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"id": "c1", "name": "run_command", "response": {"output": big_log}}}]},
        {"role": "model", "parts": [{"text": "Kita pakai arsitektur C saja mulai sekarang.\n" + ("Detail kerja panjang.\n" * 120)}]},
        {"role": "user", "parts": [{"text": "Lanjut."}]},
        {"role": "model", "parts": [{"text": "Siap."}]},
        {"role": "user", "parts": [{"text": "Cek."}]},
        {"role": "model", "parts": [{"text": "Oke."}]},
        {"role": "user", "parts": [{"text": "Status?"}]},
        {"role": "model", "parts": [{"text": "Aman."}]},
    ]
    body = json.dumps({"model": "gemini-4-helium", "project": "p1", "request": {"contents": contents}})
    hdrs = {"authorization": "Bearer tok-test"}

    pipe_a = MitmPipeline(mitm_dir=mitm_dir)
    r0 = asyncio.run(pipe_a.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body))
    pipe_a.process_response(
        host="daily-cloudcode-pa.googleapis.com",
        path="/v1internal:streamGenerateContent?alt=sse",
        status_code=200,
        headers={"content-type": "application/json"},
        raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 40000, "cachedContentTokenCount": 32000}}}).encode("utf-8"),
        metadata=r0.metadata,
    )

    pipe_b = MitmPipeline(mitm_dir=mitm_dir)
    helper_calls = 0

    def _fake_helper(prompt: str, **kwargs: object) -> dict[str, object]:
        nonlocal helper_calls
        helper_calls += 1
        return {
            "text": json.dumps({
                "ideas": ["pantau anomali latensi proxy setiap malam"],
                "decisions": [],
                "open_tasks": [],
                "constraints": [],
                "risks": [],
                "unverified": [],
            }),
            "prompt_tokens": 110,
            "output_tokens": 30,
            "latency_ms": 220,
        }

    monkeypatch.setattr(pipe_b, "_call_slot_fill_helper", _fake_helper)
    sf_url = "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse"
    r1 = asyncio.run(pipe_b.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body, pretty_url=sf_url))
    assert helper_calls == 1
    assert r1.rewritten_text is not None
    c1 = json.loads(r1.rewritten_text)["request"]["contents"]
    prefix_1 = json.dumps(c1[:4], ensure_ascii=False, sort_keys=True)
    assert "pantau anomali latensi proxy setiap malam" in prefix_1
    assert "Kita pakai arsitektur C saja" in prefix_1

    # Reapply on turn 2 MUST NOT call helper again and keeps byte-identical prefix
    r2 = asyncio.run(pipe_b.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdrs, raw_text=body, pretty_url=sf_url))
    assert helper_calls == 1
    assert r2.rewritten_text is not None
    c2 = json.loads(r2.rewritten_text)["request"]["contents"]
    assert json.dumps(c2[:4], ensure_ascii=False, sort_keys=True) == prefix_1


def test_slot_fill_cache_ttl_pruning(tmp_path: Path) -> None:
    store = ContextStore(tmp_path / "context.db")
    base_ts = 1_700_000_000.0
    day = 86400.0

    # Insert old (40 days ago) and recent (5 days ago) entries with auto-prune disabled for explicit check
    store.put_slot_fill_cache("old-1", "{}", model="gemini-3-flash", prompt_tokens=100, output_tokens=20, latency_ms=200, ttl_sec=0, now=base_ts - 40 * day)
    store.put_slot_fill_cache("recent-1", "{}", model="gemini-3-flash", prompt_tokens=50, output_tokens=10, latency_ms=100, ttl_sec=0, now=base_ts - 5 * day)

    # Explicit prune removes only the 40-day-old row
    deleted = store.prune_slot_fill_cache(ttl_sec=30 * day, now=base_ts)
    assert deleted == 1
    assert store.get_slot_fill_cache("old-1") is None
    assert store.get_slot_fill_cache("recent-1") is not None

    # Auto-prune on put removes entries older than 30 days automatically
    store.put_slot_fill_cache("fresh-1", "{}", model="gemini-3-flash", prompt_tokens=80, output_tokens=15, latency_ms=150, now=base_ts + 26 * day)
    assert store.get_slot_fill_cache("recent-1") is None  # now 31 days old -> pruned
    assert store.get_slot_fill_cache("fresh-1") is not None
    assert store.get_slot_fill_stats()["entries"] == 1


def test_call_slot_fill_helper_strips_heavy_wrapper_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import urllib.request

    captured: dict[str, object] = {}

    class _FakeResp(io.BytesIO):
        status = 200

        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    class _FakeOpener:
        def open(self, req, timeout=10.0):
            captured["data"] = req.data
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            return _FakeResp(json.dumps({
                "response": {
                    "candidates": [{"content": {"parts": [{"text": "{}"}]}}],
                    "usageMetadata": {"promptTokenCount": 55, "candidatesTokenCount": 5},
                }
            }).encode("utf-8"))

    def _fake_build_opener(*handlers):
        captured["handlers"] = handlers
        return _FakeOpener()

    monkeypatch.setattr(urllib.request, "build_opener", _fake_build_opener)
    pipe = MitmPipeline(mitm_dir=tmp_path / "mitm")
    huge_wrapper = {
        "project": "proj-1",
        "userAgent": "ide",
        "requestType": "agent",
        "contents": [{"role": "user", "parts": [{"text": "X" * 200_000}]}],
        "tools": [{"name": "huge_tool", "description": "Y" * 50_000}],
        "systemInstruction": {"parts": [{"text": "Z" * 50_000}]},
    }
    res = pipe._call_slot_fill_helper(
        "extract slots",
        upstream_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
        headers={
            "authorization": "Bearer dummy",
            "x-client-metadata": "kept-value",
            "content-length": "999999",
            "host": "daily-cloudcode-pa.googleapis.com",
            "accept-encoding": "gzip",
            "connection": "keep-alive",
        },
        wrapper_template=huge_wrapper,
        model="gemini-3-flash",
    )
    # 1. Must bypass local MITM proxy env vars via ProxyHandler({})
    handlers = captured["handlers"]
    assert any(isinstance(h, urllib.request.ProxyHandler) and h.proxies == {} for h in handlers)
    # 2. Must use exclude-list headers matching working helpers (drop hop-by-hop, keep metadata)
    hdrs = captured["headers"]
    assert hdrs.get("x-client-metadata") == "kept-value"
    assert "content-length" not in hdrs
    assert "accept-encoding" not in hdrs
    assert "connection" not in hdrs
    assert hdrs.get("content-type") == "application/json"
    # 3. Payload must remain < 2 KB with only lightweight envelope keys
    raw_data = captured["data"]
    assert isinstance(raw_data, bytes)
    sent = json.loads(raw_data.decode("utf-8"))
    assert len(raw_data) < 2048  # never 300 KB!
    assert sent["project"] == "proj-1"
    assert sent["requestType"] == "agent"
    assert sent["model"] == "gemini-3-flash"
    assert "contents" not in sent
    assert "tools" not in sent
    assert "systemInstruction" not in sent
    assert res["prompt_tokens"] == 55
    assert res["output_tokens"] == 5
    # 4. Usage record must be written with is_helper=True and turn_kind="slot_fill"
    usage_lines = (tmp_path / "mitm" / "usage.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(usage_lines) == 1
    rec = json.loads(usage_lines[0])
    assert rec["is_helper"] is True
    assert rec["turn_kind"] == "slot_fill"
    assert rec["status_code"] == 200
    assert rec["prompt_tokens"] == 55
    assert rec["req_bytes"] == len(raw_data)


def test_call_slot_fill_helper_records_401_status_and_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import urllib.error
    import urllib.request

    class _FailOpener:
        def open(self, req, timeout=10.0):
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", None, io.BytesIO(b""))

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **k: _FailOpener())
    pipe = MitmPipeline(mitm_dir=tmp_path / "mitm")
    with pytest.raises(urllib.error.HTTPError):
        pipe._call_slot_fill_helper(
            "extract slots",
            upstream_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
            headers={"authorization": "Bearer dummy"},
            wrapper_template={"project": "proj-1"},
            model="gemini-3-flash",
        )
    usage_lines = (tmp_path / "mitm" / "usage.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(usage_lines) == 1
    rec = json.loads(usage_lines[0])
    assert rec["is_helper"] is True
    assert rec["turn_kind"] == "slot_fill"
    assert rec["status_code"] == 401



