"""Regression tests for `frostbyte cost-report` (Bagian A) and `build_repo_map` reduction (Bagian B)."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from frostbyte import cli, cost_report, debate_engine


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _sample_turn(actor: str, stance: str) -> dict[str, object]:
    return {
        "schema": "fb.debate.turn.v1",
        "round": 1,
        "actor": actor,
        "stance": stance,
        "plan_hash": "plan-cost-1",
        "summary": f"{actor} {stance} summary",
        "reasoning": [f"{actor} grounded check on src/frostbyte/cli.py:1-10"],
        "evidence": [{"kind": "file", "ref": "src/frostbyte/cli.py:1-10", "claim": "ok", "verified": True}],
        "what_if_risks": [
            {"id": "wi-1", "scenario": "Empty dir", "trigger": "missing", "impact": "low", "mitigation": "return empty"}
        ],
        "contract": [{"type": "flag", "name": "--limit", "value": "bounded"}],
        "contract_confirmed": ["--limit"],
        "confidence": 0.9,
    }


def test_cost_report_aggregates_usage_and_breakdown(tmp_path: Path) -> None:
    data_dir = tmp_path / "fb_data"
    collab_dir = data_dir / "collab"
    sid = "sess-cost-1"

    _write_json(
        collab_dir / f"{sid}.json",
        {
            "session_key": sid,
            "plan_hash": "plan-cost-1",
            "debate_status": "converged",
            "goal_summary": "Measure debate cost",
            "updated_at": 1120.0,
            "debate_budget": {"chars_used": 4200, "provider_calls": 4, "started_at": 1000.0, "tokens_est": 1050},
            "debate_context_budget": {"chars_used": 1800, "slices_used": 2},
            "debate_repo_map": "src/frostbyte/cli.py (100L): main@L1",
            "debate_agreed_contract": [{"type": "flag", "name": "--limit", "value": "bounded"}],
            "plan_debate_log": [_sample_turn("challenger", "propose"), _sample_turn("helper", "accept")],
        },
    )

    rep = cost_report.build_cost_report(data_dir=data_dir, limit=5)
    assert rep["exit_code"] == cost_report.EXIT_OK
    assert rep["sessions_scanned"] == 1
    assert rep["total_calls"] == 4
    assert rep["total_turn_chars"] == 4200
    assert rep["total_context_chars"] == 1800
    assert rep["total_duration_sec"] == 120.0

    sess = rep["sessions"][0]
    assert sess["provider_calls"] == 4
    assert sess["turn_chars"] == 4200
    assert sess["context_chars"] == 1800
    assert sess["duration_sec"] == 120.0
    bd = sess["breakdown"]
    for key in (
        "initial_packet_chars",
        "repo_map_chars",
        "delta_turn_chars",
        "context_slices_chars",
        "what_if_risks_chars",
        "contract_chars",
        "reasoning_chars",
    ):
        assert bd[key] > 0
    assert sum(sess["breakdown_pct"].values()) == pytest.approx(100.0, abs=0.5)
    json.dumps(rep, allow_nan=False)


def test_cost_report_readonly_missing_and_corrupt_safe(tmp_path: Path) -> None:
    missing_dir = tmp_path / "does_not_exist"
    rep_empty = cost_report.build_cost_report(data_dir=missing_dir, limit=5)
    assert rep_empty["exit_code"] == cost_report.EXIT_OK
    assert rep_empty["sessions_scanned"] == 0
    assert not missing_dir.exists()
    assert "exists=False" in cost_report.format_cost_report(rep_empty)

    data_dir = tmp_path / "corrupt_data"
    collab_dir = data_dir / "collab"
    collab_dir.mkdir(parents=True)
    (collab_dir / "debate").mkdir(parents=True)
    (collab_dir / "bad-board.json").write_text("{truncated json", encoding="utf-8")
    (collab_dir / "debate" / "bad-board.jsonl").write_text(
        json.dumps(_sample_turn("challenger", "propose")) + "\n{corrupt_line\n",
        encoding="utf-8",
    )

    rep = cost_report.build_cost_report(data_dir=data_dir, limit=10)
    assert rep["exit_code"] == cost_report.EXIT_DEGRADED
    assert rep["corrupt_boards"] == 1
    assert rep["corrupt_transcript_lines"] == 1
    json.dumps(rep, allow_nan=False)


def test_cost_report_cli_flags_and_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "cli_data"
    _write_json(data_dir / "collab" / "s1.json", {"session_key": "s1", "updated_at": 10.0, "debate_status": "converged"})
    _write_json(data_dir / "collab" / "s2.json", {"session_key": "s2", "updated_at": 20.0, "debate_status": "converged"})

    monkeypatch.setattr(sys, "argv", ["frostbyte", "cost-report", "--data-dir", str(data_dir), "--limit", "1", "--json"])
    assert cli.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["sessions_scanned"] == 1
    assert out["sessions"][0]["session_key"] == "s2"

    monkeypatch.setattr(sys, "argv", ["frostbyte", "cost-report", "--data-dir", str(data_dir), "--session", "s1", "--json"])
    assert cli.main() == 0
    out_s1 = json.loads(capsys.readouterr().out)
    assert out_s1["sessions_scanned"] == 1
    assert out_s1["sessions"][0]["session_key"] == "s1"

    monkeypatch.setattr(sys, "argv", ["frostbyte", "cost-report", "--data-dir", str(data_dir), "--session", "missing-id"])
    assert cli.main() == 1
    capsys.readouterr()

    monkeypatch.setattr(sys, "argv", ["frostbyte", "cost-report", "--limit", "0"])
    assert cli.main() == 2
    capsys.readouterr()

    monkeypatch.setattr(sys, "argv", ["frostbyte", "cost-report", "--session", "../bad"])
    assert cli.main() == 2


def test_opt_build_repo_map_trims_symbols_preserving_public_grounding(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "src" / "pkg").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)
    pub_funcs = "\n".join(f"def public_fn_{i}():\n    return {i}" for i in range(10))
    priv_funcs = "\n".join(f"def _private_fn_{i}():\n    return {i}" for i in range(10))
    (ws / "src" / "pkg" / "cost_target.py").write_text(priv_funcs + "\n" + pub_funcs + "\n", encoding="utf-8")
    (ws / "tests" / "test_unrelated.py").write_text(
        "\n".join(f"def test_case_{i}():\n    assert True" for i in range(10)) + "\n", encoding="utf-8"
    )

    out = debate_engine.build_repo_map(ws, goal_keywords=["cost"])
    assert len(out) <= 2800
    assert "src/pkg/cost_target.py" in out
    # Public symbols prioritized over private helpers and capped at 6
    assert "public_fn_0@L" in out
    assert "_private_fn_0@L" not in out
    assert "public_fn_6@L" not in out


def test_format_plan_debate_log_dedupes_identical_evidence() -> None:
    from frostbyte import collab_blackboard as cb

    board = {
        "plan_debate_log": [
            _sample_turn("challenger", "propose"),
            _sample_turn("helper", "accept"),
        ]
    }
    formatted = cb.format_plan_debate_log(board, max_entries=6)
    assert formatted.count("evidence[file]: src/frostbyte/cli.py:1-10") == 1
