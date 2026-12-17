"""Regression tests for read-only `frostbyte budget-report`."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from frostbyte import budget_report, cli


def _write_board(cdir: Path, session_key: str, data: dict[str, Any], *, mtime: float | None = None) -> Path:
    cdir.mkdir(parents=True, exist_ok=True)
    p = cdir / f"{session_key}.json"
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


def _write_transcript(cdir: Path, session_key: str, lines: list[str], *, mtime: float | None = None) -> Path:
    ddir = cdir / "debate"
    ddir.mkdir(parents=True, exist_ok=True)
    p = ddir / f"{session_key}.jsonl"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


def test_missing_and_empty_collab_dir_are_readonly_and_exit_zero(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist" / "collab"
    rep_missing = budget_report.build_budget_report(base_dir=missing)
    assert not missing.exists()
    assert not missing.parent.exists()
    assert rep_missing["collab_dir_exists"] is False
    assert rep_missing["exit_code"] == 0
    assert rep_missing["total_sessions"] == 0
    assert "No collaboration directory found (0 sessions)." in budget_report.format_budget_report(rep_missing)

    empty = tmp_path / "empty_collab"
    empty.mkdir()
    rep_empty = budget_report.build_budget_report(base_dir=empty)
    assert rep_empty["collab_dir_exists"] is True
    assert rep_empty["exit_code"] == 0
    assert rep_empty["total_sessions"] == 0
    assert "No debate sessions recorded." in budget_report.format_budget_report(rep_empty)


def test_corrupt_and_truncated_boards_do_not_crash_or_fabricate_zeros(tmp_path: Path) -> None:
    cdir = tmp_path / "collab"
    cdir.mkdir(parents=True)
    (cdir / "truncated.json").write_text('{"session_key": "truncated", "debate_budget":', encoding="utf-8")
    (cdir / "empty.json").write_text("   ", encoding="utf-8")
    (cdir / "wrong_type.json").write_text("[1, 2, 3]", encoding="utf-8")
    (cdir / "nan_val.json").write_text('{"updated_at": NaN}', encoding="utf-8")
    (cdir / ".hidden.json").write_text("{}", encoding="utf-8")

    rep = budget_report.build_budget_report(base_dir=cdir)
    assert rep["total_sessions"] == 4
    assert rep["summary"]["degraded"] == 4
    assert rep["summary"]["unpopulated_budget"] == 4
    assert rep["exit_code"] == 1

    for s in rep["sessions"]:
        assert s["board_status"] == "corrupt"
        assert s["degraded"] is True
        assert s["fuse_hit"] is False
        assert s["budget_populated"] is False
        assert s["provider_calls"] is None
        assert s["total_chars"] is None
        assert s["duration_sec"] is None

    table = budget_report.format_budget_report(rep)
    assert "corrupt_board" in table
    assert "DEGRADED" in table


def test_unpopulated_budget_and_legacy_board_without_transcript(tmp_path: Path) -> None:
    cdir = tmp_path / "collab"
    _write_board(
        cdir,
        "legacy_unpopulated",
        {
            "session_key": "legacy_unpopulated",
            "updated_at": 2000.0,
            "primary_goal": "Legacy board without transcript or budget",
            "debate_status": "converged",
            "plan_consensus": "approved",
            "debate_budget": {},
        },
    )

    rep = budget_report.build_budget_report(base_dir=cdir)
    assert rep["exit_code"] == 0
    assert rep["summary"]["unpopulated_budget"] == 1
    s = rep["sessions"][0]
    assert s["final_status"] == "converged"
    assert s["transcript_present"] is False
    assert s["budget_populated"] is False
    assert s["provider_calls"] is None
    assert s["total_chars"] is None
    assert s["duration_sec"] is None

    detail = budget_report.format_budget_report(
        budget_report.build_budget_report(base_dir=cdir, session="legacy_unpopulated")
    )
    assert "Provider Calls: unpopulated" in detail
    assert "Total Chars: unpopulated" in detail
    assert "Transcript: missing" in detail


def test_healthy_budget_combines_turn_and_context_chars_and_duration(tmp_path: Path) -> None:
    cdir = tmp_path / "collab"
    _write_board(
        cdir,
        "sess_ok",
        {
            "session_key": "sess_ok",
            "updated_at": 1085.5,
            "goal_summary": "Optimize debate context slicing",
            "debate_status": "converged",
            "plan_consensus": "approved",
            "debate_budget": {
                "started_at": 1000.0,
                "deadline_at": 1600.0,
                "provider_calls": 6,
                "chars_used": 12400,
                "tokens_est": 3100,
            },
            "debate_context_budget": {
                "chars_used": 5600,
                "slices_used": 3,
            },
        },
    )
    _write_transcript(
        cdir,
        "sess_ok",
        [json.dumps({"actor": "helper", "stance": "accept", "summary": "ok"})],
    )

    rep = budget_report.build_budget_report(base_dir=cdir)
    assert rep["exit_code"] == 0
    assert rep["summary"]["healthy"] == 1
    assert rep["summary"]["total_provider_calls"] == 6
    assert rep["summary"]["total_chars"] == 18000

    s = rep["sessions"][0]
    assert s["final_status"] == "converged"
    assert s["fuse_hit"] is False
    assert s["degraded"] is False
    assert s["provider_calls"] == 6
    assert s["turn_chars"] == 12400
    assert s["context_chars"] == 5600
    assert s["total_chars"] == 18000
    assert s["context_slices"] == 3
    assert s["duration_sec"] == 85.5


def test_fuse_thresholds_and_degraded_exit_codes(tmp_path: Path) -> None:
    cdir = tmp_path / "collab"
    _write_board(
        cdir,
        "sess_calls_fuse",
        {
            "updated_at": 5000.0,
            "goal_summary": "Hit calls fuse",
            "debate_status": "budget_exhausted",
            "debate_budget": {"started_at": 4900.0, "provider_calls": 40, "chars_used": 1000},
        },
    )
    _write_board(
        cdir,
        "sess_chars_fuse",
        {
            "updated_at": 4000.0,
            "goal_summary": "Hit chars fuse across turn+ctx",
            "debate_status": "running",
            "debate_budget": {"started_at": 3900.0, "provider_calls": 10, "chars_used": 380000},
            "debate_context_budget": {"chars_used": 20000, "slices_used": 6},
        },
    )
    _write_board(
        cdir,
        "sess_deadline_fuse",
        {
            "updated_at": 3000.0,
            "goal_summary": "Hit deadline fuse",
            "debate_status": "fused",
            "plan_consensus": "rejected",
            "debate_outcome_reason": "deadline_exceeded_idle",
            "debate_budget": {"started_at": 2000.0, "deadline_at": 2600.0, "provider_calls": 2, "chars_used": 500},
        },
    )
    _write_board(
        cdir,
        "sess_rejected",
        {
            "updated_at": 2000.0,
            "goal_summary": "Rejected plan",
            "debate_status": "idle",
            "plan_consensus": "rejected",
            "debate_budget": {"started_at": 1950.0, "provider_calls": 3, "chars_used": 900},
        },
    )

    rep_all = budget_report.build_budget_report(base_dir=cdir, limit=10)
    assert rep_all["exit_code"] == 2
    # Summary buckets are mutually exclusive by highest severity (fused > degraded > healthy)
    assert rep_all["summary"]["fused"] == 3
    assert rep_all["summary"]["degraded"] == 1
    assert rep_all["summary"]["healthy"] == 0
    assert (
        rep_all["summary"]["fused"] + rep_all["summary"]["degraded"] + rep_all["summary"]["healthy"]
        == rep_all["returned_sessions"]
    )
    by_key = {s["session_key"]: s for s in rep_all["sessions"]}
    assert "calls>=40" in by_key["sess_calls_fuse"]["fuse_reasons"]
    assert "chars>=400000" in by_key["sess_chars_fuse"]["fuse_reasons"]
    assert "deadline" in by_key["sess_deadline_fuse"]["fuse_reasons"]
    assert by_key["sess_deadline_fuse"]["final_status"] == "fused"
    assert by_key["sess_rejected"]["final_status"] == "rejected"
    assert by_key["sess_rejected"]["degraded"] is True
    assert by_key["sess_rejected"]["fuse_hit"] is False

    rep_rej = budget_report.build_budget_report(base_dir=cdir, session="sess_rejected")
    assert rep_rej["exit_code"] == 1


def test_cli_budget_report_flags_json_session_limit_and_invalid_args(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cdir = tmp_path / "collab"
    _write_board(
        cdir,
        "older_healthy",
        {
            "updated_at": 1000.0,
            "goal_summary": "Older healthy",
            "debate_status": "converged",
            "plan_consensus": "approved",
            "debate_budget": {"started_at": 990.0, "provider_calls": 2, "chars_used": 400},
        },
    )
    _write_board(
        cdir,
        "newer_degraded",
        {
            "updated_at": 2000.0,
            "goal_summary": "Newer degraded",
            "debate_status": "deadlocked",
            "debate_budget": {"started_at": 1950.0, "provider_calls": 4, "chars_used": 800},
        },
    )

    rc = cli.main(["budget-report", "--collab-dir", str(cdir), "--limit", "1", "--json"])
    assert rc == 1
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["returned_sessions"] == 1
    assert payload["sessions"][0]["session_key"] == "newer_degraded"

    rc_detail = cli.main(["budget-report", "--collab-dir", str(cdir), "--session", "older_healthy"])
    assert rc_detail == 0
    detail_out = capsys.readouterr().out
    assert "FrostByte Budget Detail | session=older_healthy" in detail_out
    assert "Provider Calls: 2/40 (5.0%)" in detail_out

    rc_missing = cli.main(["budget-report", "--collab-dir", str(cdir), "--session", "no_such_sess"])
    assert rc_missing == 0
    assert "Session 'no_such_sess' not found." in capsys.readouterr().out

    rc_bad_limit = cli.main(["budget-report", "--collab-dir", str(cdir), "--limit", "0"])
    assert rc_bad_limit == 2
    assert "--limit must be >= 1" in capsys.readouterr().err

    rc_bad_sess = cli.main(["budget-report", "--collab-dir", str(cdir), "--session", "../escape"])
    assert rc_bad_sess == 2
    assert "--session must be a safe non-empty session ID" in capsys.readouterr().err


def test_expansion_budget_is_reported_without_triggering_debate_fuse(tmp_path: Path) -> None:
    cdir = tmp_path / "collab"
    _write_board(
        cdir,
        "sess_exp",
        {
            "updated_at": 2000.0,
            "goal_summary": "With expansion budget",
            "debate_status": "converged",
            "plan_consensus": "approved",
            "debate_budget": {"started_at": 1900.0, "provider_calls": 4, "chars_used": 2000},
            "expansion_budget": {"calls": 3, "chars": 450000},
        },
    )
    rep = budget_report.build_budget_report(base_dir=cdir, session="sess_exp")
    assert rep["exit_code"] == 0
    s = rep["sessions"][0]
    assert s["fuse_hit"] is False
    assert s["expansion_calls"] == 3
    assert s["expansion_chars"] == 450000
    detail = budget_report.format_budget_report(rep)
    assert "Expansion Budget (isolated): calls=3 chars=450,000" in detail
