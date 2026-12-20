"""Architecture C default (2026-12-20): plan + evidence-backed verifier.

v14-v16: arm C beat blind/challenger/synthesis collaboration three runs
in a row. Collaboration is opt-in only.
"""
import pytest

from frostbyte import collab_blackboard, debate_engine


@pytest.fixture(autouse=True)
def _qm_on(monkeypatch):
    monkeypatch.setenv("FROSTBYTE_QUALITY_MODE", "1")
    monkeypatch.delenv("FROSTBYTE_ARCHITECTURE", raising=False)
    monkeypatch.delenv("FROSTBYTE_COLLABORATION", raising=False)
    monkeypatch.delenv("FROSTBYTE_VERIFIER_CHALLENGER", raising=False)


def test_default_architecture_is_verifier():
    assert collab_blackboard.architecture_mode() == "verifier"
    assert debate_engine.architecture_mode() == "verifier"
    assert not debate_engine.collaboration_enabled()


def test_collaboration_opt_in(monkeypatch):
    monkeypatch.setenv("FROSTBYTE_ARCHITECTURE", "collaboration")
    assert debate_engine.collaboration_enabled()
    monkeypatch.delenv("FROSTBYTE_ARCHITECTURE")
    monkeypatch.setenv("FROSTBYTE_COLLABORATION", "1")
    assert debate_engine.collaboration_enabled()


def test_no_blind_before_plan_in_verifier_mode():
    board = {"goal_summary": "g", "plan_debate_log": [], "plan_consensus": "none"}
    assert debate_engine.select_next_actor(board) == "main"
    prompt = debate_engine.build_debate_prompt(board, "challenger")
    assert "INDEPENDENT first read" not in prompt


def test_blind_returns_only_in_collaboration_mode(monkeypatch):
    monkeypatch.setenv("FROSTBYTE_ARCHITECTURE", "collaboration")
    board = {"goal_summary": "g", "plan_debate_log": [], "plan_consensus": "none",
             "debate_repo_map": "src/frostbyte/hook.py"}
    assert debate_engine._select_next_actor_raw(board) == "challenger"
    assert "INDEPENDENT first read" in debate_engine.build_debate_prompt(board, "challenger")


def test_challenger_is_verifier_not_adversary_by_default(monkeypatch):
    board = {
        "goal_summary": "g",
        "plan_debate_log": [{"round": 0, "role": "helper", "stance": "propose", "note": "plan"}],
    }
    prompt = debate_engine.build_debate_prompt(board, "challenger")
    assert "Challenger VERIFIER" in prompt
    assert "ADVERSARY" not in prompt
    assert "PROPOSER" not in prompt
    # Legacy adversary env alone must not revive it in verifier mode.
    monkeypatch.setenv("FROSTBYTE_VERIFIER_CHALLENGER", "0")
    prompt2 = debate_engine.build_debate_prompt(board, "challenger")
    assert "Challenger VERIFIER" in prompt2
    assert "ADVERSARY" not in prompt2


def test_plan_and_verifier_builders_match_arm_c_caps():
    goal, ev, plan = "goal", "E" * 9000, "P" * 9000
    plan_prompt = debate_engine.build_plan_prompt(goal, ev)
    assert "blind" not in plan_prompt.lower()
    assert debate_engine.DECISION_CONTRACT in plan_prompt
    verify = debate_engine.build_verifier_prompt(goal, ev, plan)
    assert "P" * 3000 in verify and "P" * 3001 not in verify
    assert "E" * 3600 in verify and "E" * 3601 not in verify
    assert debate_engine.DECISION_CONTRACT in verify
    assert "CORRECTED final decision only" in verify


def test_verifier_keeps_repo_map_dedupes_and_orders_matched_first():
    ev = (
        "Repo map:\nsrc/frostbyte/a.py\nsrc/frostbyte/b.py\n"
        "\n--- src/frostbyte/a.py:10 ---\nalpha = 1\n"
        "\n--- src/frostbyte/a.py:10 ---\nalpha = 1\n"
        "\n--- src/frostbyte/b.py:20 ---\nbeta = 2\n"
    )
    verify = debate_engine.build_verifier_prompt("g", ev, "Fix src/frostbyte/b.py:20")
    assert "Repo map:" in verify
    assert debate_engine.DECISION_CONTRACT in verify
    assert verify.count("--- src/frostbyte/a.py:10 ---") == 1
    assert verify.index("--- src/frostbyte/b.py:20 ---") < verify.index("--- src/frostbyte/a.py:10 ---")


def test_helper_still_not_signatory():
    board = {"goal_summary": "g", "plan_debate_log": []}
    prompt = debate_engine.build_debate_prompt(board, "helper")
    assert "never sign off" in prompt
