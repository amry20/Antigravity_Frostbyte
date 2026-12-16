"""Regression tests for read-only `frostbyte epoch-report`."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from frostbyte import cli, epoch_report
from frostbyte.codex_chain_compactor import CodexChainManager, CodexChainState
from frostbyte.tail_condenser import FrozenPrefixStore


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_missing_mitm_dir_is_readonly_and_useful(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "does_not_exist" / "mitm"
    rep = epoch_report.build_epoch_report(missing)

    assert not missing.exists()
    assert not missing.parent.exists()
    assert rep["mitm_dir_exists"] is False
    assert rep["status"] == "missing"
    assert rep["summary"]["active_conversations"] == 0
    assert rep["summary"]["last_compaction_at"] is None
    assert rep["frozen_prefixes"]["present"] is False

    rc_json = cli.main(["epoch-report", "--mitm-dir", str(missing), "--json"])
    assert rc_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["status"] == "missing"
    assert parsed["mitm_dir_exists"] is False

    rc_txt = cli.main(["epoch-report", "--mitm-dir", str(missing)])
    assert rc_txt == 0
    out = capsys.readouterr().out
    assert "does not exist yet" in out
    assert not missing.exists()


def test_empty_mitm_dir_reports_no_epochs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mdir = tmp_path / "mitm"
    mdir.mkdir()

    rep = epoch_report.build_epoch_report(mdir)
    assert rep["mitm_dir_exists"] is True
    assert rep["status"] == "no_epochs"
    assert rep["summary"]["active_conversations"] == 0
    assert rep["issues"] == []

    rc = cli.main(["epoch-report", "--mitm-dir", str(mdir)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[no_epochs]" in out
    assert "none recorded yet" in out


def test_populated_state_from_real_writers_and_readonly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mdir = tmp_path / "mitm"
    mdir.mkdir()

    # 1. CodexChainManager -> codex_chain_state.json
    mgr = CodexChainManager(mitm_dir=mdir)
    mgr._states["conv-alpha"] = CodexChainState(
        session_pin_key="conv-alpha",
        active_epoch=3,
        model="gpt-6-luna",
        reset_count=3,
        total_tokens_saved_est=12500,
        last_response_wall=1797400000.0,
        last_touched=1797400100.0,
    )
    mgr._states["conv-beta"] = CodexChainState(
        session_pin_key="conv-beta",
        active_epoch=1,
        model="gpt-5",
        reset_count=1,
        total_tokens_saved_est=4000,
        last_response_wall=1797390000.0,
        last_touched=1797390000.0,
        pending_summary={"summary": "ready"},
    )
    mgr._save_locked()

    # 2. FrozenPrefixStore -> compact_epochs.json & frozen_prefixes.json
    cstore = FrozenPrefixStore(mdir / "compact_epochs.json", max_entries=32)
    cstore.put(
        "epoch-hash-1",
        12,
        [{"role": "user", "parts": [{"text": "summary"}]}],
        raw_chars=40000,
        out_chars=8000,
        created_at=1797400200.0,
    )
    fstore = FrozenPrefixStore(mdir / "frozen_prefixes.json")
    fstore.put(
        "prefix-hash-1",
        8,
        [{"role": "user", "parts": [{"text": "frozen"}]}],
        raw_chars=24000,
        out_chars=4000,
        created_at=1797395000.0,
    )

    # 3. ledger.jsonl
    ledger_lines = [
        {
            "ts": "2026-12-16T05:50:00Z",
            "stage": "frozen_hit",
            "model": "gemini-3-flash",
            "raw_chars": 24000,
            "out_chars": 4000,
            "tail_raw_chars": 0,
            "tail_out_chars": 0,
            "compacted": False,
        },
        {
            "ts": "2026-12-16T06:00:00Z",
            "stage": "compacted",
            "session_id": "conv-gamma",
            "model": "gemini-3-pro",
            "raw_chars": 50000,
            "out_chars": 10000,
            "tail_raw_chars": 4000,
            "tail_out_chars": 1000,
            "compact_raw_chars": 45000,
            "compact_out_chars": 9000,
            "prefix_saved_chars": 5000,
            "compacted": True,
        },
    ]
    ledger_path = mdir / "ledger.jsonl"
    ledger_path.write_text(
        "\n".join(json.dumps(x) for x in ledger_lines) + "\n",
        encoding="utf-8",
    )

    # 4. session_cache_tracks.json
    tracks_path = mdir / "session_cache_tracks.json"
    tracks_path.write_text(
        json.dumps(
            {
                "conv-alpha": {
                    "lane-1": {
                        "updated_at": 1797400300.0,
                        "compact_boundary": 14,
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    tracked_files = [
        mdir / "codex_chain_state.json",
        mdir / "compact_epochs.json",
        mdir / "frozen_prefixes.json",
        ledger_path,
        tracks_path,
    ]
    hashes_before = {p.name: _sha256(p) for p in tracked_files}

    rc = cli.main(["epoch-report", "--mitm-dir", str(mdir), "--limit", "2", "--json"])
    assert rc == 0
    rep = json.loads(capsys.readouterr().out)

    assert rep["status"] == "ok"
    assert rep["issues"] == []
    assert rep["summary"]["active_conversations"] == 3
    assert rep["summary"]["conversations_with_active_epoch"] == 2
    assert rep["summary"]["max_active_epoch"] == 3
    assert rep["summary"]["total_codex_resets"] == 4
    assert rep["summary"]["compact_epoch_entries"] == 1
    assert rep["summary"]["ledger_compaction_events"] == 1
    assert rep["summary"]["last_compaction_at"] == "2026-12-16T06:00:00Z"
    assert rep["summary"]["last_compaction_source"] == "ledger.jsonl"

    # Authoritative savings per source without double-counting
    assert rep["savings"]["codex_chain_tokens_saved_est"] == 16500
    assert rep["savings"]["compact_epochs_chars_saved"] == 32000
    assert rep["savings"]["frozen_prefixes_chars_saved"] == 20000
    assert rep["savings"]["ledger_chars_saved"] == 63000
    assert rep["savings"]["ledger_compact_chars_saved"] == 36000
    assert rep["savings"]["ledger_prefix_saved_chars"] == 5000

    # Frozen prefixes status
    fp = rep["frozen_prefixes"]
    assert fp["present"] is True
    assert fp["status"] == "ok"
    assert fp["entry_count"] == 1
    assert fp["max_boundary"] == 8
    assert fp["total_saved_chars"] == 20000
    assert fp["ledger_frozen_hits"] == 1

    # --limit only truncates conversation detail list
    assert rep["conversations_total"] == 3
    assert rep["conversations_truncated"] is True
    assert len(rep["conversations"]) == 2
    assert rep["conversations"][0]["conversation_id"] == "conv-alpha"
    assert rep["conversations"][0]["active_epoch"] == 3
    assert rep["conversations"][0]["compact_boundary"] == 14

    # Human-readable text output
    rc_txt = cli.main(["epoch-report", "--mitm-dir", str(mdir)])
    assert rc_txt == 0
    txt = capsys.readouterr().out
    assert "FrostByte MITM Epoch Report [ok]" in txt
    assert "conv-alpha: epoch=3" in txt
    assert "Frozen prefixes: status=ok | entries=1" in txt

    # Strictly read-only
    hashes_after = {p.name: _sha256(p) for p in tracked_files}
    assert hashes_after == hashes_before


def test_corrupt_files_and_non_finite_json_do_not_crash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mdir = tmp_path / "mitm"
    mdir.mkdir()

    (mdir / "codex_chain_state.json").write_text("{broken json", encoding="utf-8")
    (mdir / "compact_epochs.json").write_text('{"k": {"len": NaN}}', encoding="utf-8")
    (mdir / "frozen_prefixes.json").write_text("[1, 2, 3]", encoding="utf-8")
    (mdir / "ledger.jsonl").write_text(
        '{"ts": "2026-12-16T01:00:00Z", "compacted": true, "raw_chars": 1000, "out_chars": 200}\n'
        "not-json\n"
        '["not-an-object"]\n',
        encoding="utf-8",
    )

    rc = cli.main(["epoch-report", "--mitm-dir", str(mdir), "--json"])
    assert rc == 0
    rep = json.loads(capsys.readouterr().out)

    assert rep["status"] == "degraded"
    assert rep["files"]["codex_chain_state.json"]["status"] == "corrupt"
    assert rep["files"]["compact_epochs.json"]["status"] == "corrupt"
    assert rep["files"]["frozen_prefixes.json"]["status"] == "invalid_schema"
    assert rep["files"]["ledger.jsonl"]["corrupt_lines"] == 2
    assert rep["files"]["ledger.jsonl"]["valid_entries"] == 1
    assert rep["summary"]["ledger_compaction_events"] == 1
    assert rep["savings"]["ledger_chars_saved"] == 800
    assert len(rep["issues"]) >= 4


def test_schema_drift_never_fabricates_misleading_numbers(
    tmp_path: Path,
) -> None:
    mdir = tmp_path / "mitm"
    mdir.mkdir()

    # Old/drifted schema: missing created_at, negative/bool/string numeric fields, out > raw
    (mdir / "codex_chain_state.json").write_text(
        json.dumps(
            {
                "conv-drifted": {
                    "active_epoch": "not-a-number",
                    "reset_count": -2,
                    "total_tokens_saved_est": True,
                },
                "bad-entry": ["not-a-dict"],
            }
        ),
        encoding="utf-8",
    )
    (mdir / "frozen_prefixes.json").write_text(
        json.dumps(
            {
                "p1": {"len": 5, "raw_chars": 100, "out_chars": 500},
                "p2": {"len": -3, "raw_chars": "abc", "out_chars": 10},
            }
        ),
        encoding="utf-8",
    )

    rep = epoch_report.build_epoch_report(mdir)
    assert rep["status"] == "degraded"
    assert rep["summary"]["total_codex_resets"] == 0
    assert rep["savings"]["codex_chain_tokens_saved_est"] == 0
    # out_chars > raw_chars must not produce negative savings
    assert rep["frozen_prefixes"]["total_saved_chars"] == 0
    conv = rep["conversations"][0]
    assert conv["conversation_id"] == "conv-drifted"
    assert conv["active_epoch"] is None
    assert conv["reset_count"] is None
    assert conv["tokens_saved_est"] is None


def test_limit_validation_and_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mdir = tmp_path / "env_mitm"
    mdir.mkdir()
    monkeypatch.setenv("FROSTBYTE_MITM_DIR", str(mdir))

    rc_bad = cli.main(["epoch-report", "--limit", "0"])
    assert rc_bad == 2
    assert "--limit must be >= 1" in capsys.readouterr().err

    rc_ok = cli.main(["epoch-report", "--json"])
    assert rc_ok == 0
    rep = json.loads(capsys.readouterr().out)
    assert Path(rep["mitm_dir"]) == mdir
    assert rep["status"] == "no_epochs"
