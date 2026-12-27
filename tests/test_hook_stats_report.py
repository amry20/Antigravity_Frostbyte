"""Regression tests for frostbyte hook-stats report and CLI command."""

from __future__ import annotations

import json
from pathlib import Path

from frostbyte import cli
from frostbyte.config import Config
from frostbyte.hook_stats_report import build_hook_stats_report, format_hook_stats_report


def test_hook_stats_empty_missing_data_dir_is_readonly(tmp_path: Path) -> None:
    missing_dir = tmp_path / "nonexistent_data_dir"
    cfg = Config(data_dir=missing_dir)

    report = build_hook_stats_report(data_dir=missing_dir, cfg=cfg, limit=10)

    assert not missing_dir.exists()
    assert report["data_dir_exists"] is False
    assert report["status"] == "empty"
    assert report["exit_code"] == 0
    assert report["routes"]["total"] == 0
    assert report["routes"]["tools"] == 0
    assert report["routes"]["debate"] == 0
    assert report["routes"]["helper"] == 0
    assert report["routes"]["skip"] == 0
    assert report["gates"]["held"] == 0
    assert report["gates"]["released"] == 0
    assert report["advisories"]["total"] == 0
    assert report["advisories"]["redispatches"] == 0
    assert report["condensation"]["est_chars_saved"] == 0


def test_hook_stats_aggregates_routes_gates_expansion_and_condensation(tmp_path: Path) -> None:
    data_dir = tmp_path / "fb_data"
    collab_dir = data_dir / "collab"
    guard_dir = data_dir / "cache" / "guard_sessions"
    collab_dir.mkdir(parents=True)
    guard_dir.mkdir(parents=True)

    auto_route_rows = [
        {"ts": "2026-12-17T01:00:00Z", "conversation_id": "s1", "route": "tools", "injected": False, "router_ms": 10},
        {"ts": "2026-12-17T01:00:01Z", "conversation_id": "s1", "route": "mid_task_check", "injected": True, "router_ms": 30},
        {"ts": "2026-12-17T01:00:02Z", "conversation_id": "s1", "route": "hybrid_pack", "injected": True, "router_ms": 20},
        {"ts": "2026-12-17T01:00:03Z", "conversation_id": "s1", "route": "helper_direct", "injected": True},
        {"ts": "2026-12-17T01:00:04Z", "conversation_id": "s1", "route": "mid_task_helper", "injected": True, "outcome": "on_track"},
        {"ts": "2026-12-17T01:00:05Z", "conversation_id": "s1", "route": "skip", "injected": False},
        {"ts": "2026-12-17T01:00:06Z", "conversation_id": "s1", "route": "finish_gate_helper", "injected": True, "outcome": "blocked"},
        {"ts": "2026-12-17T01:00:07Z", "conversation_id": "s1", "route": "finish_gate_helper", "injected": False, "outcome": "approved"},
    ]
    (collab_dir / "auto_route.jsonl").write_text(
        "\n".join(json.dumps(r) for r in auto_route_rows) + "\n",
        encoding="utf-8",
    )

    # Held board with redispatch + queued advisory note
    (collab_dir / "sess_held.json").write_text(
        json.dumps(
            {
                "session_key": "sess_held",
                "plan_consensus": "negotiating",
                "debate_status": "waiting_main",
                "plan_negotiation_round": 1,
                "debate_gate_redispatch_at": 1700000000.0,
                "advisory_notes": [{"id": "n1", "text": "check"}],
            }
        ),
        encoding="utf-8",
    )
    # Released board with expansion activity
    (collab_dir / "sess_released.json").write_text(
        json.dumps(
            {
                "session_key": "sess_released",
                "plan_consensus": "approved",
                "approved_plan_hash": "abc123",
                "helper_plan_vote": "agree",
                "reviewer_plan_vote": "agree",
                "executor_plan_vote": "agree",
                "debate_status": "converged",
                "expansion_state": "done",
                "expansion_round": 2,
                "expansion_budget": {"calls": 3, "chars": 4500},
                "expansion_history": [{"title": "p1", "status": "done"}],
                "expansion_queue": [{"title": "p2", "status": "deferred"}],
            }
        ),
        encoding="utf-8",
    )

    # Guard session (1 tripped)
    (guard_dir / "sess_held.json").write_text(
        json.dumps({"session_id": "sess_held", "no_diff_tool_turns": 25}),
        encoding="utf-8",
    )

    # Ledger entries: 1 condensed, 1 bypass (excluded from condensed), 1 safe_mode (excluded)
    ledger_rows = [
        {"cmd": "pytest", "raw_bytes": 1000, "out_bytes": 250, "est_tokens_saved": 187, "strategy": "clean", "cached": False},
        {"cmd": "cat a", "raw_bytes": 500, "out_bytes": 100, "est_tokens_saved": 0, "strategy": "bypass", "cached": False},
        {"cmd": "git log", "raw_bytes": 400, "out_bytes": 200, "est_tokens_saved": 0, "strategy": "safe_mode_fallback", "cached": True},
    ]
    (data_dir / "ledger.jsonl").write_text(
        "\n".join(json.dumps(r) for r in ledger_rows) + "\n",
        encoding="utf-8",
    )

    cfg = Config(data_dir=data_dir, guard_max_no_diff_turns=20)
    report = build_hook_stats_report(data_dir=data_dir, cfg=cfg, limit=3)

    assert report["status"] == "ok"
    assert report["exit_code"] == 0
    assert report["routes"]["total"] == 8
    assert report["routes"]["tools"] == 1
    assert report["routes"]["debate"] == 2
    assert report["routes"]["helper"] == 4
    assert report["routes"]["skip"] == 1
    assert report["routes"]["by_outcome"] == {"approved": 1, "blocked": 1, "on_track": 1}
    assert report["routes"]["avg_router_ms"] == 20.0
    assert len(report["recent_routes"]) == 3

    assert report["gates"]["collab_boards_held"] == 1
    assert report["gates"]["collab_boards_released"] == 1
    assert report["gates"]["finish_gate_blocked"] == 1
    assert report["gates"]["finish_gate_approved"] == 1
    assert report["gates"]["held"] == 2
    assert report["gates"]["released"] == 2
    assert report["gates"]["guard_sessions_tripped"] == 1

    assert report["advisories"]["injected_advisories"] == 5
    assert report["advisories"]["advisory_notes_queued"] == 1
    assert report["advisories"]["expansion_calls"] == 3
    assert report["advisories"]["expansion_rounds"] == 2
    assert report["advisories"]["expansion_chars"] == 4500
    assert report["advisories"]["expansion_proposals_done"] == 1
    assert report["advisories"]["expansion_proposals_rolled_back"] == 0
    assert report["advisories"]["expansion_proposals_deferred"] == 1
    assert report["advisories"]["redispatches"] == 1

    assert report["condensation"]["total_events"] == 3
    assert report["condensation"]["condensed_events"] == 1
    assert report["condensation"]["est_chars_saved"] == 750
    assert report["condensation"]["est_tokens_saved"] == 187
    assert report["condensation"]["cache_hits"] == 1

    text = format_hook_stats_report(report)
    assert "Routes (total=8): tools=1 debate=2 helper=4 skip=1 other=0" in text
    assert "Gates: held=2 released=2" in text
    assert "est_chars_saved=750" in text


def test_hook_stats_handles_corrupt_and_truncated_data_safely(tmp_path: Path) -> None:
    data_dir = tmp_path / "corrupt_data"
    collab_dir = data_dir / "collab"
    collab_dir.mkdir(parents=True)

    (collab_dir / "auto_route.jsonl").write_text(
        '{"route": "tools", "injected": false}\n'
        '{"route": "broken_truncated"\n'
        '{"route": "skip", "router_ms": NaN}\n'
        '["not_a_dict"]\n',
        encoding="utf-8",
    )
    (collab_dir / "bad.json").write_text("{corrupt", encoding="utf-8")
    (data_dir / "ledger.jsonl").write_text(
        '{"raw_bytes": 200, "out_bytes": 50, "est_tokens_saved": 37, "strategy": "clean"}\n'
        '{"raw_bytes": "oops"\n',
        encoding="utf-8",
    )

    report = build_hook_stats_report(data_dir=data_dir, cfg=Config(data_dir=data_dir), limit=5)

    assert report["status"] == "degraded"
    assert report["exit_code"] == 1
    assert report["corrupt_files"] == 1
    assert report["corrupt_lines"] == 4
    assert report["routes"]["tools"] == 1
    assert report["condensation"]["est_chars_saved"] == 150
    assert len(report["issues"]) >= 2


def test_hook_stats_cli_json_and_invalid_limit(tmp_path: Path, capsys) -> None:
    rc_bad = cli.main(["hook-stats", "--data-dir", str(tmp_path), "--limit", "0"])
    assert rc_bad == 2
    err = capsys.readouterr().err
    assert "--limit must be >= 1" in err

    rc_ok = cli.main(["hook-stats", "--data-dir", str(tmp_path), "--json", "--limit", "5"])
    assert rc_ok == 0
    out = capsys.readouterr().out
    parsed = json.loads(out)
    assert parsed["status"] == "empty"
    assert parsed["limit"] == 5
    assert set(("routes", "gates", "advisories", "condensation")).issubset(parsed.keys())


def test_hook_stats_default_limit_5_and_recent_alias(tmp_path: Path, capsys) -> None:
    rc_def = cli.main(["hook-stats", "--data-dir", str(tmp_path), "--json"])
    assert rc_def == 0
    parsed_def = json.loads(capsys.readouterr().out)
    assert parsed_def["limit"] == 5

    rc_recent = cli.main(["hook-stats", "--data-dir", str(tmp_path), "--json", "--recent", "3"])
    assert rc_recent == 0
    parsed_recent = json.loads(capsys.readouterr().out)
    assert parsed_recent["limit"] == 3
