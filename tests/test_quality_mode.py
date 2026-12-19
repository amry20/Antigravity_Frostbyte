"""Quality Mode (FROSTBYTE_QUALITY_MODE) contract tests.

Quality Mode is the default (2026-12-20); lean is the explicit opt-out
(FROSTBYTE_QUALITY_MODE=0). These tests pin both sides so a future refactor
cannot silently flip the default.
"""

import os
import tempfile
from pathlib import Path

import pytest

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine as de


@pytest.fixture()
def qm(monkeypatch):
    monkeypatch.setenv("FROSTBYTE_QUALITY_MODE", "1")
    return monkeypatch


@pytest.fixture()
def lean(monkeypatch):
    monkeypatch.setenv("FROSTBYTE_QUALITY_MODE", "0")
    monkeypatch.delenv("FROSTBYTE_DEBATE_CONTEXT_MAX_CHARS", raising=False)
    monkeypatch.delenv("FROSTBYTE_DEBATE_CONTEXT_MAX_SLICES", raising=False)
    monkeypatch.delenv("FROSTBYTE_DEBATE_CONTEXT_MAX_HOPS", raising=False)
    return monkeypatch


def test_quality_mode_flag(monkeypatch):
    # default ON: unset or empty env means Quality Mode
    monkeypatch.delenv("FROSTBYTE_QUALITY_MODE", raising=False)
    assert cb.quality_mode() is True
    monkeypatch.setenv("FROSTBYTE_QUALITY_MODE", "")
    assert cb.quality_mode() is True
    # explicit opt-in stays on
    for val in ("1", "true", "on", "yes"):
        monkeypatch.setenv("FROSTBYTE_QUALITY_MODE", val)
        assert cb.quality_mode() is True, val
    # explicit opt-out turns lean back on
    for val in ("0", "false", "no", "off", " OFF "):
        monkeypatch.setenv("FROSTBYTE_QUALITY_MODE", val)
        assert cb.quality_mode() is False, val


def test_qm_scales_evidence_pack(lean):
    c = de.debate_config_from_env()
    assert (c.context_max_chars, c.context_max_slices, c.context_max_hops) == (24000, 6, 3)


def test_qm_scales_evidence_pack_on(qm):
    c = de.debate_config_from_env()
    assert (c.context_max_chars, c.context_max_slices, c.context_max_hops) == (96000, 16, 8)
    assert c.timeout_sec >= 1800


def test_qm_challenger_runs_native_flash_not_lite(monkeypatch):
    # The web-model tier picker is gone: reasoning roles run native
    # gemini-3-flash (not lite) in both lean and Quality Mode, and the
    # helper/retriever stays on the lean lite default.
    from frostbyte import debate_providers as dp

    monkeypatch.delenv("FROSTBYTE_SYNTH_BACKEND", raising=False)
    for qm_val in ("0", "1"):
        monkeypatch.setenv("FROSTBYTE_QUALITY_MODE", qm_val)
        providers = dp.build_default_providers()
        assert isinstance(providers["challenger"], dp.NativeFlashDebateProvider)
        assert providers["challenger"].model == "gemini-3-flash"
        assert "lite" not in providers["challenger"].model
        assert providers["helper"].model is None  # lite retriever default


def test_qm_helper_is_not_a_signatory(qm):
    cdir = Path(tempfile.mkdtemp())
    sid = "qm-sign"
    cb.update_blackboard(sid, {"goal_summary": "g"}, base_dir=cdir)
    cb.record_plan_vote(
        sid, executor_vote="agree", actor_role="executor", stance="propose",
        debate_note="plan", reasoning=["why"], verify_commands=["pytest -q"],
        confidence=0.9, base_dir=cdir,
    )
    cb.record_plan_vote(sid, reviewer_vote="agree", actor_role="reviewer", confidence=0.9, base_dir=cdir)
    cb.record_plan_vote(sid, helper_vote="object", actor_role="helper", base_dir=cdir)
    b = cb.load_blackboard(sid, base_dir=cdir)
    assert b["helper_plan_vote"] == "object"
    assert cb.compute_plan_consensus(b) == "approved"
    assert b["approved_plan_hash"] == b["plan_hash"]


def test_lean_still_requires_helper(qm, monkeypatch):
    monkeypatch.setenv("FROSTBYTE_QUALITY_MODE", "0")
    cdir = Path(tempfile.mkdtemp())
    sid = "lean-sign"
    cb.update_blackboard(sid, {"goal_summary": "g"}, base_dir=cdir)
    cb.record_plan_vote(
        sid, executor_vote="agree", actor_role="executor", stance="propose",
        debate_note="plan", reasoning=["why"], verify_commands=["pytest -q"],
        confidence=0.9, base_dir=cdir,
    )
    cb.record_plan_vote(sid, reviewer_vote="agree", actor_role="reviewer", confidence=0.9, base_dir=cdir)
    b = cb.load_blackboard(sid, base_dir=cdir)
    assert cb.compute_plan_consensus(b) != "approved"


def test_qm_requires_free_form_analysis(qm):
    turn = cb.normalize_debate_turn(
        {
            "schema": "fb.debate.turn.v1", "actor": "challenger", "stance": "propose",
            "plan_hash": "p1", "summary": "s", "reasoning": ["r"],
            "what_if_risks": [{"id": "w1", "scenario": "a", "trigger": "b", "impact": "c", "mitigation": "d"}],
            "evidence": [{"kind": "file", "ref": "src/x.py:1-5", "claim": "c", "verified": True}],
            "confidence": 0.9,
        }
    )
    assert "quality_analysis_missing" in cb.validate_debate_turn(turn)
    turn["analysis"] = "x" * 200
    assert "quality_analysis_missing" not in cb.validate_debate_turn(turn)


def test_qm_prompts_ask_for_analysis_and_more_reasoning(qm):
    board = {
        "goal_summary": "g", "plan_hash": "p1",
        "plan_debate_log": [{"role": "executor", "stance": "propose", "note": "n", "plan_hash": "p1", "round": 0}],
        "debate_actor_stance": {"main": "propose"},
        "plan_open_objections": [], "debate_shared_slices": [],
    }
    # One-shot providers: every turn ships the full prompt (no delta mode).
    full = de._build_full_debate_prompt(board, "challenger")
    assert "analysis" in full