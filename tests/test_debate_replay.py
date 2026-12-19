"""Deterministic debate-replay & consistency harness tests."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from frostbyte import cli, collab_blackboard, debate_replay


def _turn(
    *,
    actor: str,
    stance: str,
    plan_hash: str = "n/a",
    summary: str = "plan step",
    reasoning: list[str] | None = None,
    evidence: list[dict] | None = None,
    objections: list[dict] | None = None,
    responses: list[dict] | None = None,
    proposed_changes: list[dict] | None = None,
    contract: list[dict] | None = None,
    contract_confirmed: list[str] | None = None,
    verification: dict | None = None,
    what_if_risks: list[dict] | None = None,
    confidence: float = 0.9,
) -> dict:
    default_risks = [
        {"trigger": f"risk-{i}", "impact": "impact", "mitigation": "mitigate"}
        for i in range(1, 6)
    ]
    return {
        "schema": collab_blackboard.DEBATE_TURN_SCHEMA,
        "actor": actor,
        "stance": stance,
        "plan_hash": plan_hash,
        "summary": summary,
        "reasoning": reasoning if reasoning is not None else ["grounded analysis"],
        "evidence": evidence if evidence is not None else [],
        "what_if_risks": what_if_risks if what_if_risks is not None else default_risks,
        "objections": objections if objections is not None else [],
        "responses": responses if responses is not None else [],
        "proposed_changes": proposed_changes if proposed_changes is not None else [],
        "contract": contract if contract is not None else [],
        "contract_confirmed": contract_confirmed if contract_confirmed is not None else [],
        "verification": verification if verification is not None else {},
        "confidence": confidence,
    }


def _converged_transcript() -> list[dict]:
    contract = [{"kind": "file", "name": "src/a.py", "value": "module"}]
    ver = {"commands": ["python -m pytest -q"], "expected": ["0 failed"]}
    ev = [{"kind": "file", "ref": "src/frostbyte/collab_blackboard.py:1707", "claim": "reducer", "verified": True}]
    return [
        _turn(
            actor="challenger",
            stance="propose",
            plan_hash="n/a",
            summary="Initial sketch for src/a.py",
            evidence=ev,
            proposed_changes=[{"file": "src/a.py", "change": "add helper", "verify": "pytest"}],
            contract=contract,
            contract_confirmed=["src/a.py"],
            verification=ver,
        ),
        _turn(
            actor="helper",
            stance="counter",
            plan_hash="",
            summary="Missing edge-case guard",
            evidence=ev,
            objections=[
                {
                    "id": "obj-001",
                    "severity": "major",
                    "claim": "Empty input is not handled in src/a.py",
                    "evidence_ref": "src/frostbyte/collab_blackboard.py:1707",
                    "requested_change": "Add empty-input guard",
                }
            ],
        ),
        _turn(
            actor="challenger",
            stance="revise",
            plan_hash="TBD",
            summary="Add empty-input guard to src/a.py",
            evidence=ev,
            responses=[
                {
                    "objection_id": "obj-001",
                    "disposition": "resolved",
                    "rationale": "Added empty-input guard",
                }
            ],
            proposed_changes=[{"file": "src/a.py", "change": "add empty guard", "verify": "pytest"}],
            contract=contract,
            contract_confirmed=["src/a.py"],
            verification=ver,
        ),
        _turn(
            actor="helper",
            stance="accept",
            plan_hash="",
            summary="Verified guard and contract",
            evidence=ev,
            contract_confirmed=["src/a.py"],
            verification=ver,
        ),
        _turn(
            actor="main",
            stance="accept",
            plan_hash="",
            summary="Accept converged plan",
            evidence=ev,
            contract_confirmed=["src/a.py"],
            verification=ver,
        ),
    ]


def test_golden_signature_and_determinism(tmp_path: Path) -> None:
    turns = _converged_transcript()
    sig1 = debate_replay.replay_debate_turns(turns, session_key="golden-sid")
    sig2 = debate_replay.replay_debate_turns(turns, session_key="golden-sid")

    # Byte-identical determinism across replays (no time/random/dict-order leakage).
    assert debate_replay.format_arc_signature_json(sig1) == debate_replay.format_arc_signature_json(sig2)

    assert sig1["turn_count"] == 5
    assert sig1["objections_raised_total"] == 1
    assert sig1["objections_resolved_total"] == 1
    assert sig1["revise_count"] == 1
    assert sig1["final_gate"] == "converged"
    assert sig1["final_convergence_reason"] == "converged"
    assert sig1["final_plan_consensus"] == "approved"
    assert sig1["transcript_turn_parity"] is True
    assert sig1["final_plan_hash"].startswith("plan-")

    # Verify ordered turn-by-turn arc signature.
    expected_arc = [
        ("challenger", "propose", 0, 0, False, "main_not_accepted"),
        ("helper", "counter", 1, 0, False, "open_objections"),
        ("challenger", "revise", 0, 1, True, "main_not_accepted"),
        ("helper", "accept", 0, 0, False, "main_not_accepted"),
        ("main", "accept", 0, 0, False, "converged"),
    ]
    actual_arc = [
        (
            t["actor"],
            t["stance"],
            t["objections_raised"],
            t["objections_resolved"],
            t["revised"],
            t["gate"],
        )
        for t in sig1["turns"]
    ]
    assert actual_arc == expected_arc

    # File-based replay must be side-effect-free on source base_dir.
    debate_dir = tmp_path / "debate"
    debate_dir.mkdir(parents=True)
    tpath = debate_dir / "golden-sid.jsonl"
    tpath.write_text("\n".join(json.dumps(t) for t in turns) + "\n", encoding="utf-8")

    sig_file_1 = debate_replay.replay_session("golden-sid", base_dir=tmp_path)
    sig_file_2 = debate_replay.replay_session("golden-sid", base_dir=tmp_path)
    assert debate_replay.format_arc_signature_json(sig_file_1) == debate_replay.format_arc_signature_json(sig_file_2)
    assert not (tmp_path / "golden-sid.json").exists()
    assert sig_file_1["io_stats"]["files_read"] == 1
    assert sig_file_1["io_stats"]["bytes_read"] > 0


def test_divergence_detection_all_classes(monkeypatch) -> None:
    monkeypatch.setenv("FROSTBYTE_DEBATE_REQUIRE_CHALLENGE", "1")
    monkeypatch.setenv("FROSTBYTE_DEBATE_REQUIRE_REVISE", "1")
    base_turns = _converged_transcript()
    sig_base = debate_replay.replay_debate_turns(base_turns, session_key="sess-a")

    # (a) same_arc
    sig_same = debate_replay.replay_debate_turns(base_turns, session_key="sess-a-copy")
    diff_same = debate_replay.diff_arc_signatures(sig_base, sig_same)
    assert diff_same["classification"] == "same_arc"
    assert diff_same["turn_count"]["delta"] == 0

    # (b) depth_differs: add a second objection + revise before final accept
    ev = [{"kind": "file", "ref": "src/frostbyte/collab_blackboard.py:1707", "claim": "reducer", "verified": True}]
    contract = [{"kind": "file", "name": "src/a.py", "value": "module"}]
    ver = {"commands": ["python -m pytest -q"], "expected": ["0 failed"]}
    deeper_turns = base_turns[:-1] + [
        _turn(
            actor="helper",
            stance="counter",
            plan_hash="",
            summary="Second concern",
            evidence=ev,
            objections=[
                {
                    "id": "obj-002",
                    "severity": "major",
                    "claim": "Logging missing on failure path",
                    "evidence_ref": "src/frostbyte/collab_blackboard.py:1707",
                    "requested_change": "Log failure path",
                }
            ],
        ),
        _turn(
            actor="challenger",
            stance="revise",
            plan_hash="",
            summary="Add failure logging",
            evidence=ev,
            responses=[{"objection_id": "obj-002", "disposition": "resolved", "rationale": "Added"}],
            proposed_changes=[{"file": "src/a.py", "change": "add guard + log", "verify": "pytest"}],
            contract=contract,
            contract_confirmed=["src/a.py"],
            verification=ver,
        ),
        _turn(
            actor="helper",
            stance="accept",
            plan_hash="",
            summary="Re-confirm after second revise",
            evidence=ev,
            contract_confirmed=["src/a.py"],
            verification=ver,
        ),
        base_turns[-1],
    ]
    sig_deeper = debate_replay.replay_debate_turns(deeper_turns, session_key="sess-b")
    assert sig_deeper["final_gate"] == "converged"
    diff_depth = debate_replay.diff_arc_signatures(sig_base, sig_deeper)
    assert diff_depth["classification"] == "depth_differs"
    assert diff_depth["turn_count"]["delta"] == 3
    assert diff_depth["objections_raised"]["delta"] == 1
    assert diff_depth["revise_count"]["delta"] == 1

    # (c) gate_outcome_differs: rubber-stamp without objection -> no_challenge
    rubber_stamp = [base_turns[0], base_turns[3], base_turns[4]]
    sig_no_challenge = debate_replay.replay_debate_turns(rubber_stamp, session_key="sess-c")
    assert sig_no_challenge["final_gate"] == "no_challenge"
    diff_gate = debate_replay.diff_arc_signatures(sig_base, sig_no_challenge)
    assert diff_gate["classification"] == "gate_outcome_differs"
    assert diff_gate["final_gate"] == {"left": "converged", "right": "no_challenge"}


def test_cli_replay_and_diff(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.setenv("FROSTBYTE_DEBATE_REQUIRE_CHALLENGE", "1")
    monkeypatch.setenv("FROSTBYTE_DEBATE_REQUIRE_REVISE", "1")
    debate_dir = tmp_path / "debate"
    debate_dir.mkdir(parents=True)
    t_a = _converged_transcript()
    t_b = [t_a[0], t_a[3], t_a[4]]  # missing challenge -> no_challenge

    (debate_dir / "s1.jsonl").write_text("\n".join(json.dumps(t) for t in t_a) + "\n", encoding="utf-8")
    (debate_dir / "s2.jsonl").write_text("\n".join(json.dumps(t) for t in t_b) + "\n", encoding="utf-8")

    rc1 = cli.main(["replay", "s1", "--base-dir", str(tmp_path), "--json"])
    assert rc1 == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["final_gate"] == "converged"

    rc2 = cli.main(["replay", "s1", "--diff", "s2", "--base-dir", str(tmp_path), "--json"])
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["diff"]["classification"] == "gate_outcome_differs"
    assert out2["diff"]["turn_count"] == {"left": 5, "right": 3, "delta": -2}

    rc_missing = cli.main(["replay", "nonexistent-sid", "--base-dir", str(tmp_path)])
    assert rc_missing == 2
    assert "not found" in capsys.readouterr().err.lower()
