"""Regression tests for read-only `frostbyte guard-report`."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from frostbyte import cli, guard_report, hook
from frostbyte.config import Config


def _guard_dir(data_dir: Path) -> Path:
    return data_dir / "cache" / "guard_sessions"


def _write_guard_file(
    data_dir: Path,
    sid: str,
    payload: dict[str, Any],
    *,
    mtime: float | None = None,
) -> Path:
    gdir = _guard_dir(data_dir)
    gdir.mkdir(parents=True, exist_ok=True)
    p = gdir / f"{sid}.json"
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_missing_guard_dir_is_readonly_and_useful(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing_data = tmp_path / "missing_data"
    rep = guard_report.build_guard_report(data_dir=missing_data)

    assert not missing_data.exists()
    assert rep["guard_dir_exists"] is False
    assert rep["exit_code"] == 0
    assert rep["summary"]["total_sessions"] == 0
    assert rep["summary"]["tripped_sessions"] == 0
    assert rep["summary"]["total_no_diff_turns"] == 0

    rc_json = cli.main(["guard-report", "--data-dir", str(missing_data), "--json"])
    assert rc_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["guard_dir_exists"] is False
    assert parsed["summary"]["total_sessions"] == 0

    rc_txt = cli.main(["guard-report", "--data-dir", str(missing_data)])
    assert rc_txt == 0
    out = capsys.readouterr().out
    assert "No guard sessions directory found (0 sessions)." in out
    assert not missing_data.exists()


def test_empty_guard_dir_reports_zero_sessions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    _guard_dir(data_dir).mkdir(parents=True)

    rc = cli.main(["guard-report", "--data-dir", str(data_dir)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "No guard sessions recorded yet (0 sessions)." in out


def test_breaker_statuses_aggregates_and_stale_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    now = 1_750_000_000.0
    monkeypatch.setenv("FROSTBYTE_GUARD_MAX_NO_DIFF_TURNS", "4")
    monkeypatch.setenv("FROSTBYTE_GUARD_SESSION_TTL", "300")

    _write_guard_file(
        data_dir,
        "sess_normal",
        {"no_diff_tool_turns": 0, "last_edit_ts": now - 20.0, "last_tool_step": 3},
        mtime=now - 10.0,
    )
    _write_guard_file(
        data_dir,
        "sess_warming",
        {"no_diff_tool_turns": 2, "last_edit_ts": 0.0, "last_tool_sig_epoch": now - 50.0},
        mtime=now - 40.0,
    )
    _write_guard_file(
        data_dir,
        "sess_tripped_stale",
        {"no_diff_tool_turns": 5, "last_edit_ts": 0.0},
        mtime=now - 600.0,
    )

    rep = guard_report.build_guard_report(data_dir=data_dir, now=now)
    assert rep["exit_code"] == 1
    assert rep["thresholds"]["max_no_diff_turns"] == 4
    assert rep["thresholds"]["stale_ttl_seconds"] == 300
    assert rep["summary"] == {
        "total_sessions": 3,
        "normal_sessions": 1,
        "warming_sessions": 1,
        "tripped_sessions": 1,
        "stale_sessions": 1,
        "corrupt_sessions": 0,
        "partial_entries": 0,
        "total_no_diff_turns": 7,
    }

    by_sid = {s["session_id"]: s for s in rep["sessions"]}
    assert by_sid["sess_normal"]["status"] == "normal"
    assert by_sid["sess_normal"]["stale"] is False
    assert by_sid["sess_warming"]["status"] == "warming"
    assert by_sid["sess_warming"]["stale"] is False
    assert by_sid["sess_tripped_stale"]["status"] == "tripped"
    assert by_sid["sess_tripped_stale"]["stale"] is True
    assert by_sid["sess_tripped_stale"]["last_guard_iso"] is not None

    # Order: tripped -> warming -> normal
    assert [s["session_id"] for s in rep["sessions"]] == [
        "sess_tripped_stale",
        "sess_warming",
        "sess_normal",
    ]

    text = guard_report.format_guard_report(rep)
    assert "[TRIPPED] [STALE] sess_tripped_stale: no_diff_turns=5/4" in text
    assert "[WARMING] sess_warming: no_diff_turns=2/4" in text
    assert "[NORMAL] sess_normal: no_diff_turns=0/4" in text
    assert "Total no-diff turns: 7" in text

    # CLI --json returns exit code 1 when a session is tripped
    rc_json = cli.main(["guard-report", "--data-dir", str(data_dir), "--json"])
    assert rc_json == 1
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["summary"]["tripped_sessions"] == 1


def test_corrupt_and_half_written_entries_do_not_crash_or_mislead(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    gdir = _guard_dir(data_dir)
    gdir.mkdir(parents=True)
    now = 1_750_000_000.0

    # Valid normal session
    valid_p = _write_guard_file(data_dir, "valid_sess", {"no_diff_tool_turns": 1}, mtime=now - 5.0)
    # Corrupt / truncated / non-finite / wrong-type / invalid-field files
    (gdir / "truncated.json").write_text('{"no_diff_tool_turns": 2, "last_edit_', encoding="utf-8")
    (gdir / "empty.json").write_text("   ", encoding="utf-8")
    (gdir / "nan_val.json").write_text('{"no_diff_tool_turns": NaN}', encoding="utf-8")
    (gdir / "wrong_type.json").write_text("[1, 2, 3]", encoding="utf-8")
    (gdir / "bool_turns.json").write_text('{"no_diff_tool_turns": true}', encoding="utf-8")
    (gdir / "neg_turns.json").write_text('{"no_diff_tool_turns": -3}', encoding="utf-8")
    (gdir / "missing_turns.json").write_text('{"last_edit_ts": 100.0}', encoding="utf-8")
    # Half-written atomic temp file from _save_session_guard
    tmp_p = gdir / ".inflight.json.tmp.9999"
    tmp_p.write_text('{"no_diff_tool_turns": 99', encoding="utf-8")

    before_hashes = {p.name: _sha256(p) for p in gdir.iterdir()}

    rep = guard_report.build_guard_report(data_dir=data_dir, now=now)
    assert rep["exit_code"] == 1
    assert rep["summary"]["total_sessions"] == 1
    assert rep["summary"]["total_no_diff_turns"] == 1
    assert rep["summary"]["corrupt_sessions"] == 7
    assert rep["summary"]["partial_entries"] == 1
    assert rep["summary"]["tripped_sessions"] == 0

    rc = cli.main(["guard-report", "--data-dir", str(data_dir)])
    assert rc == 1
    out = capsys.readouterr().out
    assert "[CORRUPT]" in out
    assert "[PARTIAL] .inflight.json.tmp.9999" in out
    assert "no_diff_turns=unknown" in out

    # Strictly read-only: no files created, modified, or deleted
    after_hashes = {p.name: _sha256(p) for p in gdir.iterdir()}
    assert after_hashes == before_hashes
    assert valid_p.exists()
    assert tmp_p.exists()


def test_hook_persisted_session_and_cli_arg_validation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    cfg = Config(data_dir=data_dir)
    path = hook._session_guard_cache_path(cfg, "hook_sess_1")
    state = hook._load_session_guard(path)
    state["no_diff_tool_turns"] = 2
    hook._save_session_guard(path, state)

    rc = cli.main(["guard-report", "--data-dir", str(data_dir), "--json"])
    assert rc == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["summary"]["total_sessions"] == 1
    assert parsed["summary"]["warming_sessions"] == 1
    assert parsed["sessions"][0]["session_id"] == "hook_sess_1"
    assert parsed["sessions"][0]["no_diff_tool_turns"] == 2

    # Disabled threshold (0) classifies turns as normal
    rc_disabled = cli.main(
        ["guard-report", "--data-dir", str(data_dir), "--max-no-diff-turns", "0", "--json"]
    )
    assert rc_disabled == 0
    parsed_disabled = json.loads(capsys.readouterr().out)
    assert parsed_disabled["sessions"][0]["status"] == "normal"

    # Invalid CLI arguments return exit code 2
    assert cli.main(["guard-report", "--limit", "0"]) == 2
    assert cli.main(["guard-report", "--max-no-diff-turns", "-1"]) == 2
    assert cli.main(["guard-report", "--stale-seconds", "-5"]) == 2
    capsys.readouterr()
