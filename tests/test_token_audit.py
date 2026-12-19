"""Regression tests for `frostbyte token-audit` and debate token optimizations."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from frostbyte import cli, collab_blackboard as cb, debate_engine, token_audit


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _sample_turn(actor: str, stance: str, *, what_if: list[dict[str, str]] | None = None) -> dict[str, object]:
    return {
        "schema": "fb.debate.turn.v1",
        "round": 1,
        "actor": actor,
        "stance": stance,
        "plan_hash": "plan-opt-1",
        "summary": f"{actor} {stance} summary",
        "reasoning": [f"{actor} grounded check on src/frostbyte/cli.py:1-10"],
        "evidence": [{"kind": "file", "ref": "src/frostbyte/cli.py:1-10", "claim": "ok", "verified": True}],
        "what_if_risks": what_if
        if what_if is not None
        else [{"id": "wi-1", "scenario": "Empty dir", "trigger": "missing", "impact": "low", "mitigation": "return empty"}],
        "contract": [{"type": "flag", "name": "--limit", "value": "bounded"}],
        "contract_confirmed": ["--limit"],
        "confidence": 0.9,
    }


def test_token_audit_aggregates_categories(tmp_path: Path) -> None:
    data_dir = tmp_path / "fb_data"
    collab_dir = data_dir / "collab"
    sid = "sess-audit-1"

    _write_json(
        collab_dir / f"{sid}.json",
        {
            "session_key": sid,
            "plan_hash": "plan-opt-1",
            "debate_status": "converged",
            "goal_summary": "Audit tokens",
            "updated_at": 1000.0,
            "debate_budget": {"chars_used": 2500, "provider_calls": 3, "started_at": 900.0},
            "debate_context_budget": {"chars_used": 1800, "slices_used": 2},
            "debate_repo_map": "src/frostbyte/cli.py (100L): main@L1",
            "debate_agreed_contract": [{"type": "flag", "name": "--limit", "value": "bounded"}],
        },
    )
    tpath = collab_dir / "debate" / f"{sid}.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    turns = [
        _sample_turn("challenger", "propose"),
        _sample_turn("helper", "accept"),
    ]
    tpath.write_text("\n".join(json.dumps(t) for t in turns) + "\n", encoding="utf-8")

    rep = token_audit.build_token_audit_report(data_dir=data_dir, limit=5)
    assert rep["exit_code"] == 0
    assert rep["sessions_scanned"] == 1
    assert rep["total_turns"] == 2
    cats = rep["totals_by_category"]
    assert cats["initial_packet_chars"] > 0
    assert cats["delta_turn_chars"] > 0
    assert cats["context_slices_chars"] == 1800
    assert cats["what_if_risks_chars"] > 0
    assert cats["contract_chars"] > 0
    assert cats["reasoning_chars"] > 0
    assert rep["avg_chars_per_turn"] > 0.0
    json.dumps(rep, allow_nan=False)


def test_token_audit_readonly_missing_and_corrupt_safe(tmp_path: Path) -> None:
    missing_dir = tmp_path / "does_not_exist"
    rep_empty = token_audit.build_token_audit_report(data_dir=missing_dir, limit=5)
    assert rep_empty["exit_code"] == 0
    assert rep_empty["sessions_scanned"] == 0
    assert not missing_dir.exists()

    data_dir = tmp_path / "corrupt_data"
    collab_dir = data_dir / "collab"
    collab_dir.mkdir(parents=True)
    (collab_dir / "debate").mkdir(parents=True)

    (collab_dir / "bad-board.json").write_text("{truncated json", encoding="utf-8")
    (collab_dir / "debate" / "bad-board.jsonl").write_text(
        json.dumps(_sample_turn("challenger", "propose")) + "\n{corrupt_line\n",
        encoding="utf-8",
    )
    (collab_dir / "legacy-sess.json").write_text(json.dumps({"session_key": "legacy-sess"}), encoding="utf-8")

    rep = token_audit.build_token_audit_report(data_dir=data_dir, limit=10)
    assert rep["exit_code"] == 0
    assert rep["corrupt_boards"] == 1
    assert rep["corrupt_transcript_lines"] == 1
    by_sid = {s["session_key"]: s for s in rep["sessions"]}
    assert "legacy-sess" in by_sid
    assert "debate_budget" in by_sid["legacy-sess"]["missing_fields"]
    json.dumps(rep, allow_nan=False)


def test_token_audit_cli_flags_and_exit_codes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    data_dir = tmp_path / "cli_data"
    _write_json(data_dir / "collab" / "s1.json", {"session_key": "s1", "updated_at": 10.0})
    _write_json(data_dir / "collab" / "s2.json", {"session_key": "s2", "updated_at": 20.0})

    monkeypatch.setattr(sys, "argv", ["frostbyte", "token-audit", "--data-dir", str(data_dir), "--limit", "1", "--json"])
    assert cli.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["sessions_scanned"] == 1
    assert out["sessions"][0]["session_key"] == "s2"

    monkeypatch.setattr(sys, "argv", ["frostbyte", "token-audit", "--data-dir", str(data_dir), "--session", "s1", "--json"])
    assert cli.main() == 0
    out_s1 = json.loads(capsys.readouterr().out)
    assert out_s1["sessions_scanned"] == 1
    assert out_s1["sessions"][0]["session_key"] == "s1"

    monkeypatch.setattr(sys, "argv", ["frostbyte", "token-audit", "--limit", "0"])
    assert cli.main() == 2
    capsys.readouterr()

    monkeypatch.setattr(sys, "argv", ["frostbyte", "token-audit", "--session", "../bad"])
    assert cli.main() == 2


def test_opt_repo_map_caps_unrelated_tail_preserving_matched(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "src" / "pkg").mkdir(parents=True)
    for i in range(4):
        (ws / "src" / "pkg" / f"token_mod_{i}.py").write_text(f"def token_fn_{i}():\n    return {i}\n", encoding="utf-8")
    for i in range(30):
        (ws / "src" / "pkg" / f"unrelated_{i:02d}.py").write_text(
            f"def unrelated_fn_{i}():\n    return {i}\n", encoding="utf-8"
        )

    out_with_kw = debate_engine.build_repo_map(ws, goal_keywords=["token"])
    out_no_kw = debate_engine.build_repo_map(ws, goal_keywords=None)

    for i in range(4):
        assert f"token_mod_{i}.py" in out_with_kw
    assert "more modules; use NEEDS_CONTEXT: GLOB:" in out_with_kw
    assert len(out_with_kw) < len(out_no_kw)


def test_opt_format_plan_debate_log_dedupes_repeated_what_if() -> None:
    repeated = [
        {"id": "wi-1", "scenario": "Empty collab dir causes crash", "mitigation": "Return empty report"},
        {"id": "wi-2", "scenario": "Corrupt JSONL line", "mitigation": "Skip and count"},
    ]
    board = {
        "plan_debate_log": [
            {
                "round": 1,
                "role": "reviewer",
                "vote": "agree",
                "note": "Initial proposal",
                "what_if_risks": repeated,
            },
            {
                "round": 2,
                "role": "helper",
                "vote": "agree",
                "note": "Verified",
                "what_if_risks": [
                    *repeated,
                    {"id": "wi-3", "scenario": "Non-finite float in ratio", "mitigation": "Sanitize float"},
                ],
            },
        ]
    }
    formatted = cb.format_plan_debate_log(board)
    assert formatted.count("Empty collab dir causes crash") == 1
    assert formatted.count("Corrupt JSONL line") == 1
    assert formatted.count("Non-finite float in ratio") == 1
    # Original board log remains untouched
    assert len(board["plan_debate_log"][1]["what_if_risks"]) == 3


def test_format_plan_debate_log_compacts_older_entries_preserving_exec_evidence() -> None:
    from frostbyte import collab_blackboard as cb

    board = {
        "plan_debate_log": [
            {
                "round": 1,
                "role": "executor",
                "vote": "agree",
                "plan_hash": "h1",
                "note": "Old turn note " + ("x" * 250),
                "reasoning": ["Old verbose reasoning should be omitted"],
                "evidence": [
                    {"kind": "file", "ref": "src/old.py:1-10", "claim": "Old file ref"},
                    {"kind": "test", "ref": "pytest -q", "claim": "1091 passed"},
                ],
                "proposed_changes": [
                    {"file": "src/old.py", "symbol": "fn", "change": "old change", "verify": "pytest"}
                ],
                "responses": [
                    {"objection_id": "obj-1", "disposition": "resolved", "rationale": "Fixed in R1"}
                ],
                "branches": [
                    {"id": "br-open", "status": "open", "idea": "Keep active branch visible"},
                    {"id": "br-pruned", "status": "pruned", "idea": "Pruned branch hidden"},
                ],
                "what_if_risks": [{"scenario": "Old what-if risk", "mitigation": "Old mit"}],
            },
            {
                "round": 2,
                "role": "reviewer",
                "vote": "agree",
                "plan_hash": "h1",
                "note": "Recent R2 note",
                "reasoning": ["Recent R2 reasoning kept"],
                "evidence": [{"kind": "file", "ref": "src/new.py:1-5", "claim": "Recent file ref"}],
                "what_if_risks": [{"scenario": "Recent R2 what-if", "mitigation": "Recent mit"}],
            },
            {
                "round": 3,
                "role": "helper",
                "vote": "agree",
                "plan_hash": "h1",
                "note": "Latest R3 note",
                "reasoning": ["Latest R3 reasoning kept"],
                "evidence": [{"kind": "runtime_log", "ref": "cli", "claim": "Verified"}],
            },
        ]
    }
    formatted = cb.format_plan_debate_log(board, max_entries=6)
    # Older R1 entry is compacted
    assert "Old verbose reasoning should be omitted" not in formatted
    assert "Old file ref" not in formatted
    assert "old change" not in formatted
    assert "Old what-if risk" not in formatted
    assert "br-pruned" not in formatted
    # Older R1 preserves test/runtime_log evidence, response dispositions, and non-pruned branches
    assert "evidence[test]: pytest -q" in formatted
    assert "response obj-1: resolved" in formatted
    assert "branch br-open (open): Keep active branch visible" in formatted
    # Latest 2 entries (R2, R3) keep full detail
    assert "Recent R2 reasoning kept" in formatted
    assert "Recent file ref" in formatted
    assert "Recent R2 what-if" in formatted
    assert "Latest R3 reasoning kept" in formatted
    assert "evidence[runtime_log]: cli" in formatted
    # The human/audit pull channel must stay lossless.
    full = cb.format_plan_debate_log(board, max_entries=50, compact=False)
    assert "Old verbose reasoning should be omitted" in full
    assert "Old file ref" in full
    assert "old change" in full
    assert "Old what-if risk" in full
    assert "br-pruned" in full
    assert len(full) > len(formatted)
