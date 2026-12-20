"""Round 6 contract: blind pre-analysis, external verifier, role split, bench harness."""

import json
import os
import tempfile
from pathlib import Path

import pytest

from frostbyte import cli, collab_blackboard as cb
from frostbyte import debate_engine as de


import pytest as _pytest


@_pytest.fixture(autouse=True)
def _collaboration_architecture(monkeypatch):
    """Collaboration-contract suite; production default is verifier."""
    monkeypatch.setenv("FROSTBYTE_ARCHITECTURE", "collaboration")



@pytest.fixture()
def qm(monkeypatch):
    # Round-6 blind/adversary contract now lives behind the explicit
    # collaboration opt-in; architecture C (verifier) is the default.
    monkeypatch.setenv("FROSTBYTE_QUALITY_MODE", "1")
    monkeypatch.setenv("FROSTBYTE_ARCHITECTURE", "collaboration")
    return monkeypatch


def test_blind_turn_is_selected_before_any_plan(qm):
    board = {"goal_summary": "g", "plan_debate_log": [], "plan_consensus": "none", "debate_repo_map": "a -> b"}
    assert de.select_next_actor(board) == "challenger"


def test_blind_turn_runs_once_then_executor_authors(qm, monkeypatch):
    cdir = Path(tempfile.mkdtemp())
    sid = "blind-once"
    cb.update_blackboard(sid, {"goal_summary": "g", "debate_repo_map": "a -> b"}, base_dir=cdir)
    turn = {
        "schema": "fb.debate.turn.v1",
        "actor": "challenger",
        "stance": "verify",
        "plan_hash": "blind-v1",
        "summary": "independent read",
        "analysis": "x" * 240,
        "what_if_risks": [
            {"id": "wi-1", "scenario": "race in send", "trigger": "auto", "impact": "dup", "mitigation": "flag"}
        ],
        "confidence": 0.6,
    }
    b = cb.record_debate_turn(sid, turn, base_dir=cdir)
    assert b["blind_analysis"]["summary"] == "independent read"
    assert b["blind_analysis"]["risks"]
    # No vote side effects from a blind read.
    assert b["helper_plan_vote"] == "pending" and b["reviewer_plan_vote"] == "pending"
    # Next actor is the executor (no plan of record yet).
    assert de.select_next_actor(b) == "main"


def test_blind_prompt_has_no_other_actor_context(qm):
    board = {
        "goal_summary": "fix latency",
        "debate_repo_map": "src/x.py -> fn",
        "plan_debate_log": [{"role": "executor", "stance": "propose", "note": "SECRET_PLAN", "plan_hash": "p"}],
        "plan_author": "",
    }
    prompt = de._build_blind_prompt(board)
    assert "INDEPENDENT first read" in prompt
    assert "SECRET_PLAN" not in prompt
    assert "Recent Debate Log" not in prompt


def test_qm_challenger_prompt_is_architect_adversary(qm):
    board = {
        "goal_summary": "g",
        "plan_author": "main",
        "plan_hash": "p1",
        "executor_plan": {"note": "plan", "plan_hash": "p1"},
        "plan_debate_log": [{"role": "executor", "stance": "propose", "note": "plan", "plan_hash": "p1"}],
        "debate_actor_stance": {"main": "propose"},
    }
    prompt = de._build_full_debate_prompt(board, "challenger")
    assert "VERIFIER (Quality Mode)" in prompt
    qm.setenv("FROSTBYTE_VERIFIER_CHALLENGER", "0")
    legacy_prompt = de._build_full_debate_prompt(board, "challenger")
    assert "ARCHITECT + ADVERSARY" in legacy_prompt


def test_external_verifier_records_real_result(monkeypatch):
    cdir = Path(tempfile.mkdtemp())
    monkeypatch.setenv("FROSTBYTE_COLLAB_DIR", str(cdir))
    sid = "verify-cli"
    cb.update_blackboard(sid, {"goal_summary": "g", "workspace_cwd": str(cdir)}, base_dir=cdir)
    rc = cli.main(["verify", "--sid", sid, "--cmd", "echo verifier-ok"])
    assert rc == 0
    b = cb.load_blackboard(sid, base_dir=cdir)
    ext = b["external_verification"]
    assert ext["ok"] is True and ext["exit_code"] == 0
    brief = cb.format_execution_brief(b)
    assert "External verifier: PASS" in brief


def test_bench_dry_run_writes_report(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "mod.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    tasks = tmp_path / "tasks.json"
    tasks.write_text(
        json.dumps({"tasks": [{"id": "t1", "goal": "make run() faster"}]}), encoding="utf-8"
    )
    out = tmp_path / "bench.json"
    rc = cli.main(["bench", "--tasks", str(tasks), "--repo", str(repo), "--out", str(out)])
    assert rc == 0
    rep = json.loads(out.read_text(encoding="utf-8"))
    assert rep["tasks"][0]["id"] == "t1"
    for key in ("repo_map_chars", "blind_prompt_chars", "challenger_full_prompt_chars", "brief_chars", "gate_first_chars"):
        assert isinstance(rep["totals"][key], (int, float))
    assert rep["tasks"][0]["gate_first_chars"] > rep["tasks"][0]["gate_repeat_chars"]

def test_accept_requires_real_passing_tests(monkeypatch, tmp_path):
    cdir = tmp_path / "collab"
    monkeypatch.setenv("FROSTBYTE_COLLAB_DIR", str(cdir))
    sid = "accept-cli"
    cb.update_blackboard(sid, {"goal_summary": "g", "workspace_cwd": str(tmp_path)}, base_dir=cdir)
    cb.record_plan_vote(
        sid, executor_vote="agree", actor_role="executor", stance="propose",
        debate_note="plan", reasoning=["why"], verify_commands=["echo ok"],
        confidence=0.9, base_dir=cdir,
    )
    cb.record_plan_vote(sid, reviewer_vote="agree", actor_role="reviewer", confidence=0.9, base_dir=cdir)
    cb.record_plan_vote(sid, helper_vote="agree", actor_role="helper", confidence=0.9, base_dir=cdir)
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({"tests": {"cmd": "echo tests-ok"}, "changes": [], "unfinished": []}), encoding="utf-8")
    rc = cli.main(["accept", "--sid", sid, "--manifest", str(manifest)])
    assert rc == 0
    b = cb.load_blackboard(sid, base_dir=cdir)
    assert b["accepted_at"]
    assert b["accept_report"]["accepted"] is True


def test_accept_fails_when_tests_fail(monkeypatch, tmp_path):
    cdir = tmp_path / "collab2"
    monkeypatch.setenv("FROSTBYTE_COLLAB_DIR", str(cdir))
    sid = "accept-fail"
    cb.update_blackboard(sid, {"goal_summary": "g", "workspace_cwd": str(tmp_path)}, base_dir=cdir)
    cb.record_plan_vote(
        sid, executor_vote="agree", actor_role="executor", stance="propose",
        debate_note="plan", reasoning=["why"], verify_commands=["exit 1"],
        confidence=0.9, base_dir=cdir,
    )
    cb.record_plan_vote(sid, reviewer_vote="agree", actor_role="reviewer", confidence=0.9, base_dir=cdir)
    cb.record_plan_vote(sid, helper_vote="agree", actor_role="helper", confidence=0.9, base_dir=cdir)
    rc = cli.main(["accept", "--sid", sid, "--tests-cmd", "exit 1"])
    assert rc == 1
    b = cb.load_blackboard(sid, base_dir=cdir)
    assert not b.get("accepted_at")


def test_accept_no_plan_passes_with_green_tests_and_clean_citations(monkeypatch, tmp_path):
    cdir = tmp_path / "collab_no_plan"
    monkeypatch.setenv("FROSTBYTE_COLLAB_DIR", str(cdir))
    sid = "accept-no-plan"
    # Simulate PreInvocation hook defaults without any authored/voted plan.
    cb.update_blackboard(
        sid,
        {
            "goal_summary": "ad-hoc fix",
            "workspace_cwd": str(tmp_path),
            "plan_negotiation_round": 1,
            "debate_status": "waiting_main",
            "debate_waiting_for": "main",
            "plan_consensus": "none",
            "plan_hash": "",
            "executor_plan": {},
            "plan_debate_log": [],
            "executor_plan_vote": "pending",
            "reviewer_plan_vote": "pending",
        },
        base_dir=cdir,
    )
    rc = cli.main(["accept", "--sid", sid, "--tests-cmd", "echo ok"])
    assert rc == 0
    b = cb.load_blackboard(sid, base_dir=cdir)
    assert b["accepted_at"]
    by_name = {c["name"]: c for c in b["accept_report"]["checks"]}
    assert by_name["plan_approved"]["ok"] is True
    assert "no_plan" in by_name["plan_approved"]["detail"]
    assert by_name["citations_clean"]["ok"] is True
    assert by_name["tests_pass"]["ok"] is True


def test_accept_with_unapproved_plan_still_fails(monkeypatch, tmp_path):
    cdir = tmp_path / "collab_unapproved"
    monkeypatch.setenv("FROSTBYTE_COLLAB_DIR", str(cdir))
    sid = "accept-unapproved-plan"
    cb.update_blackboard(
        sid,
        {
            "goal_summary": "planned task",
            "workspace_cwd": str(tmp_path),
            "plan_hash": "abc123",
            "plan_author": "main",
            "executor_plan": {"note": "change mod.py"},
            "plan_consensus": "negotiating",
            "executor_plan_vote": "agree",
            "reviewer_plan_vote": "pending",
        },
        base_dir=cdir,
    )
    rc = cli.main(["accept", "--sid", sid, "--tests-cmd", "echo ok"])
    assert rc == 1
    b = cb.load_blackboard(sid, base_dir=cdir)
    assert not b.get("accepted_at")
    by_name = {c["name"]: c for c in b["accept_report"]["checks"]}
    assert by_name["plan_approved"]["ok"] is False


def test_accept_fails_on_invalid_citation(monkeypatch, tmp_path):
    cdir = tmp_path / "collab_bad_cite"
    monkeypatch.setenv("FROSTBYTE_COLLAB_DIR", str(cdir))
    sid = "accept-bad-cite"
    cb.update_blackboard(
        sid,
        {
            "goal_summary": "ad-hoc fix",
            "workspace_cwd": str(tmp_path),
            "plan_consensus": "none",
            "reviewer_summary": "check non_existent_file_xyz.py:999",
        },
        base_dir=cdir,
    )
    rc = cli.main(["accept", "--sid", sid, "--tests-cmd", "echo ok"])
    assert rc == 1
    b = cb.load_blackboard(sid, base_dir=cdir)
    by_name = {c["name"]: c for c in b["accept_report"]["checks"]}
    assert by_name["citations_clean"]["ok"] is False
    assert "non_existent_file_xyz.py:999" in by_name["citations_clean"]["detail"]


def test_has_plan_partial_state_resilience():
    assert cb.has_plan({}) is False
    assert cb.has_plan({"plan_hash": "   ", "executor_plan": {"note": "", "reasoning": []}, "plan_debate_log": []}) is False
    assert cb.has_plan({"plan_negotiation_round": 1, "debate_status": "waiting_main", "plan_consensus": "none"}) is False
    assert cb.has_plan({"plan_hash": "abc123"}) is True
    assert cb.has_plan({"executor_plan": {"note": "x"}}) is True
    assert cb.has_plan({"plan_consensus": "negotiating"}) is True
    assert cb.has_plan({"executor_plan_vote": "agree"}) is True
    assert cb.has_plan({"reviewer_plan_vote": "object"}) is True
    assert cb.has_plan({"plan_debate_log": [{"round": 1}]}) is True

