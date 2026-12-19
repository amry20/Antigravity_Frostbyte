"""Regression tests for read-only `frostbyte collab-report`."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from frostbyte import cli, collab_report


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


def test_missing_collab_dir_is_readonly_and_useful(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist" / "collab"
    report = collab_report.build_collab_report(base_dir=missing)

    assert not missing.exists()
    assert not missing.parent.exists()
    assert report["collab_dir_exists"] is False
    assert report["total_sessions"] == 0
    assert report["returned_sessions"] == 0
    assert report["sessions"] == []

    text = collab_report.format_collab_report(report)
    assert "No collaboration directory found (0 sessions)." in text


def test_corrupt_and_truncated_boards_do_not_crash_or_mislead(tmp_path: Path) -> None:
    cdir = tmp_path / "collab"
    cdir.mkdir(parents=True)
    (cdir / "truncated.json").write_text('{"session_key": "truncated", "goal_summary":', encoding="utf-8")
    (cdir / "empty.json").write_text("   ", encoding="utf-8")
    (cdir / "wrong_type.json").write_text("[1, 2, 3]", encoding="utf-8")
    # Dotfiles/lockfiles must be ignored
    (cdir / ".hidden.json").write_text("{}", encoding="utf-8")

    report = collab_report.build_collab_report(base_dir=cdir)
    assert report["total_sessions"] == 3
    assert report["summary"]["corrupt"] == 3
    by_key = {s["session_key"]: s for s in report["sessions"]}

    for key in ("truncated", "empty", "wrong_type"):
        s = by_key[key]
        assert s["health"] == "corrupt"
        assert s["board_status"] == "corrupt"
        assert s["final_status"] == "corrupt_board"
        assert s["board_error"]
        assert s["turns_recorded"] is None
        assert s["budget"]["known"] is False
        assert s["budget"]["provider_calls"] is None
        assert s["hanging_claims"]["known"] is False

    text = collab_report.format_collab_report(report)
    assert "[CORRUPT]" in text
    assert "budget=unknown" in text
    assert "claims=unknown" in text


def test_corrupt_middle_lines_in_transcript_and_board_without_transcript(tmp_path: Path) -> None:
    cdir = tmp_path / "collab"
    _write_board(
        cdir,
        "sess_corrupt_jsonl",
        {
            "session_key": "sess_corrupt_jsonl",
            "updated_at": 2000.0,
            "goal_summary": "Audit pipeline latency",
            "debate_status": "converged",
            "plan_consensus": "approved",
            "debate_turn_index": 2,
            "debate_budget": {"provider_calls": 3, "chars_used": 1200},
        },
    )
    _write_transcript(
        cdir,
        "sess_corrupt_jsonl",
        [
            json.dumps({"actor": "helper", "stance": "propose", "summary": "turn 1"}),
            "{broken json line in middle",
            "[]",
            json.dumps({"actor": "challenger", "stance": "accept", "summary": "turn 2"}),
        ],
    )

    _write_board(
        cdir,
        "sess_no_transcript",
        {
            "session_key": "sess_no_transcript",
            "updated_at": 1000.0,
            "primary_goal": "Board only session",
            "debate_status": "converged",
            "plan_consensus": "approved",
            "debate_turn_index": 4,
            "debate_budget": {"provider_calls": 5, "chars_used": 2500},
        },
    )

    report = collab_report.build_collab_report(base_dir=cdir)
    assert report["total_sessions"] == 2
    s1, s2 = report["sessions"]

    assert s1["session_key"] == "sess_corrupt_jsonl"
    assert s1["health"] == "degraded"
    assert s1["transcript_present"] is True
    assert s1["transcript_turns"] == 2
    assert s1["corrupt_transcript_lines"] == 2
    assert s1["turns_recorded"] == 2

    assert s2["session_key"] == "sess_no_transcript"
    assert s2["health"] == "healthy"
    assert s2["transcript_present"] is False
    assert s2["transcript_turns"] == 0
    assert s2["turns_recorded"] == 4
    assert s2["goal"] == "Board only session"

    text = collab_report.format_collab_report(report)
    assert "2 corrupt jsonl lines" in text
    assert "4 (no transcript)" in text


def test_orphan_transcript_and_hanging_claims_aggregation(tmp_path: Path) -> None:
    cdir = tmp_path / "collab"
    _write_transcript(
        cdir,
        "orphan_sess",
        [
            json.dumps(
                {
                    "actor": "reviewer",
                    "summary": "Check orphan transcript",
                    "unverified_claims": ["Old claim that was later cleared"],
                }
            ),
            json.dumps(
                {
                    "actor": "challenger",
                    "summary": "Latest turn summary",
                    "unverified_claims": ["Still unverified claim"],
                }
            ),
        ],
    )
    _write_board(
        cdir,
        "hanging_sess",
        {
            "session_key": "hanging_sess",
            "updated_at": 5000.0,
            "goal_summary": "Fix auth flow",
            "debate_status": "running",
            "plan_open_objections": [
                {"id": "obj-1", "severity": "major", "status": "open", "claim": "Missing rate limit"},
                {"id": "obj-2", "severity": "minor", "status": "resolved", "claim": "Already fixed"},
                {"id": "obj-3", "severity": "minor", "status": "accepted_risk", "claim": "Accepted"},
            ],
            "debate_unverified_claims": {
                "helper": ["Claim A", "Claim A"],
                "challenger": ["Claim B"],
            },
            "debate_budget": {"provider_calls": 2, "chars_used": 900, "deadline_at": 9999.0},
        },
    )

    report = collab_report.build_collab_report(base_dir=cdir)
    by_key = {s["session_key"]: s for s in report["sessions"]}

    orphan = by_key["orphan_sess"]
    assert orphan["board_status"] == "missing"
    assert orphan["final_status"] == "transcript_only"
    assert orphan["health"] == "degraded"
    assert orphan["goal"] == "Latest turn summary"
    assert orphan["hanging_claims"]["source"] == "transcript_fallback"
    assert orphan["hanging_claims"]["unverified_claims"] == [
        {"actor": "challenger", "claim": "Still unverified claim"}
    ]

    hanging = by_key["hanging_sess"]
    assert hanging["health"] == "in_progress"
    assert hanging["hanging_claims"]["open_objections_count"] == 1
    assert hanging["hanging_claims"]["unverified_claims_count"] == 2
    assert hanging["hanging_claims"]["total_count"] == 3
    assert hanging["budget"] == {
        "known": True,
        "provider_calls": 2,
        "chars_used": 900,
        "deadline_at": 9999.0,
    }


def test_sorting_newest_first_and_default_limit_10(tmp_path: Path) -> None:
    cdir = tmp_path / "collab"
    for i in range(12):
        _write_board(
            cdir,
            f"sess_{i:02d}",
            {
                "session_key": f"sess_{i:02d}",
                "updated_at": 1000.0 + i * 10.0,
                "goal_summary": f"Goal {i}",
                "debate_status": "converged",
                "plan_consensus": "approved",
            },
        )

    rep_default = collab_report.build_collab_report(base_dir=cdir)
    assert rep_default["total_sessions"] == 12
    assert rep_default["returned_sessions"] == 10
    assert [s["session_key"] for s in rep_default["sessions"]] == [
        f"sess_{i:02d}" for i in range(11, 1, -1)
    ]

    rep_3 = collab_report.build_collab_report(base_dir=cdir, limit=3)
    assert rep_3["returned_sessions"] == 3
    assert [s["session_key"] for s in rep_3["sessions"]] == ["sess_11", "sess_10", "sess_09"]


def test_cli_collab_report_is_strictly_readonly_and_supports_json_and_text(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cdir = tmp_path / "collab"
    bpath = _write_board(
        cdir,
        "readonly_sess",
        {
            "session_key": "readonly_sess",
            "updated_at": 3000.0,
            "goal_summary": "Verify strict read-only behavior",
            "debate_status": "converged",
            "plan_consensus": "approved",
            "debate_turn_index": 3,
            "debate_budget": {"provider_calls": 4, "chars_used": 1500},
            "pending_collab_job": {"task_id": "task_123", "status": "running", "created_at": 1.0},
        },
    )
    before_bytes = bpath.read_bytes()
    before_files = sorted(p.name for p in cdir.rglob("*"))

    rc_json = cli.main(["collab-report", "--collab-dir", str(cdir), "--limit", "5", "--json"])
    assert rc_json == 0
    out_json = capsys.readouterr().out
    parsed = json.loads(out_json)
    assert parsed["returned_sessions"] == 1
    assert parsed["sessions"][0]["session_key"] == "readonly_sess"

    rc_text = cli.main(["collab-report", "--collab-dir", str(cdir)])
    assert rc_text == 0
    out_text = capsys.readouterr().out
    assert "FrostByte Collab Report" in out_text
    assert "readonly_sess" in out_text
    assert "4 calls / 1500 chars" in out_text

    # No files created (including .lock) and board content untouched
    assert sorted(p.name for p in cdir.rglob("*")) == before_files
    assert bpath.read_bytes() == before_bytes

    rc_bad = cli.main(["collab-report", "--collab-dir", str(cdir), "--limit", "0"])
    assert rc_bad == 2
    _ = capsys.readouterr()


def test_non_finite_json_and_converged_with_hanging_claims(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cdir = tmp_path / "collab"
    cdir.mkdir(parents=True)
    # Non-finite JSON constants must be rejected as corrupt without crashing json.dumps(allow_nan=False)
    (cdir / "non_finite.json").write_text(
        '{"session_key": "non_finite", "updated_at": Infinity, "debate_budget": {"deadline_at": NaN}}',
        encoding="utf-8",
    )
    _write_board(
        cdir,
        "converged_hanging",
        {
            "session_key": "converged_hanging",
            "updated_at": 4000.0,
            "goal_summary": "Converged but has open objection",
            "debate_status": "converged",
            "plan_consensus": "approved",
            "plan_open_objections": [
                {"id": "obj-9", "severity": "minor", "status": "open", "claim": "Unresolved detail"}
            ],
        },
    )

    rc = cli.main(["collab-report", "--collab-dir", str(cdir), "--json"])
    assert rc == 0
    parsed = json.loads(capsys.readouterr().out)
    by_key = {s["session_key"]: s for s in parsed["sessions"]}

    assert by_key["non_finite"]["health"] == "corrupt"
    assert by_key["non_finite"]["board_status"] == "corrupt"
    assert "non-finite" in (by_key["non_finite"]["board_error"] or "")

    assert by_key["converged_hanging"]["health"] == "degraded"
    assert by_key["converged_hanging"]["hanging_claims"]["total_count"] == 1

