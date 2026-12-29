"""Tests for CostGovernor across debate, stage2_review, expansion, exploration, and budget_report."""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest

from frostbyte import (
    budget_report,
    collab_blackboard,
    cost_governor,
    debate_engine,
    debate_providers,
    exploration,
    smart_router,
)
from frostbyte.cost_governor import (
    EXIT_DEGRADED,
    EXIT_FUSE,
    EXIT_HEALTHY,
    FUSE_CALLS_THRESHOLD,
    FUSE_CHARS_THRESHOLD,
    BudgetExhaustedError,
    CostGovernor,
)


def test_thresholds_single_source_of_truth() -> None:
    assert FUSE_CALLS_THRESHOLD == budget_report.FUSE_CALLS_THRESHOLD == 40
    assert FUSE_CHARS_THRESHOLD == budget_report.FUSE_CHARS_THRESHOLD == 400000
    assert EXIT_HEALTHY == budget_report.EXIT_HEALTHY == 0
    assert EXIT_DEGRADED == budget_report.EXIT_DEGRADED == 1
    assert EXIT_FUSE == budget_report.EXIT_FUSE == 2


def test_check_reserve_commit_release_and_hard_stop(tmp_path: Path) -> None:
    gov = CostGovernor("sess-gov-1", collab_dir=tmp_path, calls_limit=2, chars_limit=200, soft_ratio=0.5)

    d1 = gov.check_and_reserve("debate", estimated_prompt_chars=40, model="fast")
    assert d1.allowed is True
    assert d1.soft_warning is True  # 1/2 >= 0.5
    assert d1.exit_code == EXIT_DEGRADED

    # Reserve and release without committing should not consume calls_used
    d_rel = gov.check_and_reserve("stage2_review", estimated_prompt_chars=20, model="fast")
    assert d_rel.allowed is True
    snap_rel = gov.release(d_rel.reservation_id)
    assert snap_rel["calls_used"] == 0
    assert snap_rel["reserved_calls"] == 1

    # Commit first call (even with ok=False, prompt+response chars are accounted)
    snap1 = gov.commit(d1.reservation_id, phase="debate", prompt_chars=40, response_chars=60, model="gemini-4-hydrogen", ok=False)
    assert snap1["calls_used"] == 1
    assert snap1["chars_used"] == 100
    assert snap1["phases"]["debate"]["errors"] == 1
    assert snap1["models"]["gemini-4-hydrogen"]["calls"] == 1

    # Second call succeeds
    d2 = gov.check_and_reserve("stage2_review", estimated_prompt_chars=30, model="fast")
    assert d2.allowed is True
    snap2 = gov.commit(d2.reservation_id, phase="stage2_review", prompt_chars=30, response_chars=20, model="fast", ok=True)
    assert snap2["calls_used"] == 2
    assert snap2["chars_used"] == 150
    assert snap2["status"] == "budget_exhausted"
    assert snap2["exit_code"] == EXIT_FUSE

    # Third call is hard-stopped BEFORE dispatch
    d3 = gov.check_and_reserve("expansion", estimated_prompt_chars=10, model="fast")
    assert d3.allowed is False
    assert d3.reason == "calls_limit_exceeded"
    assert d3.exit_code == EXIT_FUSE

    with pytest.raises(BudgetExhaustedError):
        gov.enforce_or_raise("exploration", estimated_prompt_chars=10)


def test_chars_limit_hard_stop_and_legacy_seeding(tmp_path: Path) -> None:
    collab_blackboard.update_blackboard(
        "sess-seed",
        {
            "debate_budget": {"provider_calls": 3, "chars_used": 399950},
            "expansion_budget": {"calls": 1, "chars": 40},
        },
        base_dir=tmp_path,
    )
    gov = CostGovernor("sess-seed", collab_dir=tmp_path)
    snap = gov.snapshot()
    assert snap["calls_used"] == 4
    assert snap["chars_used"] == 399990

    # Estimated prompt of 20 chars pushes total to 400010 > 400000 -> hard-stop,
    # but ONLY for an OPTIONAL phase. Optional phases are truly capped.
    dec = gov.check_and_reserve("expansion", estimated_prompt_chars=20)
    assert dec.allowed is False
    assert dec.reason == "chars_limit_exceeded"
    assert dec.exit_code == EXIT_FUSE

    # A MANDATORY phase (debate/stage2_review) is fail-open past the global ceiling:
    # hard-stopping it froze the write-lock and forced a manual reset (the bug).
    dec_debate = gov.check_and_reserve("debate", estimated_prompt_chars=20)
    assert dec_debate.allowed is True


def test_fail_open_vs_fail_closed_on_storage_error(tmp_path: Path) -> None:
    gov_open = CostGovernor("sess-io", collab_dir=tmp_path, fail_open=True)
    gov_closed = CostGovernor("sess-io", collab_dir=tmp_path, fail_open=False)

    with mock.patch.object(collab_blackboard, "file_flock", side_effect=OSError("lock_failed")):
        d_open = gov_open.check_and_reserve("debate", estimated_prompt_chars=10)
        assert d_open.allowed is True
        assert d_open.fail_open_used is True
        assert d_open.reason == "fail_open_storage_error"

        d_closed = gov_closed.check_and_reserve("debate", estimated_prompt_chars=10)
        assert d_closed.allowed is False
        assert d_closed.reason == "governor_storage_error"
        assert d_closed.exit_code == EXIT_FUSE


def test_debate_step_not_frozen_when_governor_exhausted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A mandatory debate phase must NEVER be frozen by the governor ceiling - that
    # was the deadlock ("budget_exhausted" froze the write-lock, demanded manual reset).
    monkeypatch.setenv("FROSTBYTE_COST_MAX_CALLS", "1")
    collab_blackboard.update_blackboard(
        "sess-deb",
        {"goal_summary": "test goal", "debate_status": "running", "plan_hash": "h1"},
        base_dir=tmp_path,
    )
    gov = CostGovernor("sess-deb", collab_dir=tmp_path)
    d = gov.check_and_reserve("debate", estimated_prompt_chars=10)
    gov.commit(d.reservation_id, phase="debate", prompt_chars=10, response_chars=10, ok=True)

    called = {"count": 0}

    class _DummyProvider(debate_providers.DebateProvider):
        name = "helper"

        def run_turn(self, prompt: str, *, actor: str = "", packet=None):
            called["count"] += 1
            return debate_providers.DebateTurnResult(ok=True, provider="helper", turn={"stance": "verify"})

    providers = {"helper": _DummyProvider(), "challenger": _DummyProvider()}
    board = debate_engine.step_debate(
        "sess-deb",
        providers=providers,
        config=debate_engine.DebateConfig(),
        actor="challenger",
        base_dir=tmp_path,
    )
    # Governor ceiling (1 call) is exceeded, yet the mandatory debate proceeds.
    assert board["debate_status"] != "budget_exhausted"
    assert called["count"] >= 1


def test_stage2_collab_job_hard_stop_and_accounting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FROSTBYTE_COST_MAX_CALLS", "1")
    with mock.patch.object(
        smart_router,
        "_call_native_reviewer",
        return_value=("LGTM: looks good", "gemini-3-flash", ""),
    ) as m_call:
        res1 = smart_router.run_collab_job(
            {
                "session_key": "sess-s2",
                "collab_dir": str(tmp_path),
                "purpose": "post_fix_review",
                "prompt": "Review diff",
                "max_hops": 1,
            }
        )
        assert res1["ok"] is True
        assert m_call.call_count == 1

        # Mandatory stage2_review is fail-open past the ceiling: the second call still
        # runs (a mandatory review must never be silently dropped by the budget).
        res2 = smart_router.run_collab_job(
            {
                "session_key": "sess-s2",
                "collab_dir": str(tmp_path),
                "purpose": "post_fix_review",
                "prompt": "Review diff 2",
                "max_hops": 1,
            }
        )
        assert res2["ok"] is True
        assert m_call.call_count == 2

    snap = CostGovernor("sess-s2", collab_dir=tmp_path).snapshot()
    assert snap["phases"]["stage2_review"]["calls"] == 2
    assert snap["models"]["gemini-3-flash"]["calls"] == 2


def test_expansion_job_hard_stops_on_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FROSTBYTE_COST_MAX_CALLS", "1")
    monkeypatch.setattr(smart_router.time, "sleep", lambda _s: None)
    collab_blackboard.update_blackboard(
        "sess-exp",
        {
            "goal_summary": "build cost governor",
            "modified_files": ["src/frostbyte/cost_governor.py"],
            "expansion_due": True,
            "expansion_state": "armed",
        },
        base_dir=tmp_path,
    )
    calls = {"n": 0}

    def _fake_reviewer(prompt, **kwargs):
        calls["n"] += 1
        return "", "gemini-3-flash", ""

    with mock.patch.object(smart_router, "_call_native_reviewer", side_effect=_fake_reviewer):
        res = smart_router._run_expansion_job("sess-exp", tmp_path)

    assert calls["n"] == 1  # stopped after 1 call instead of retrying 3-5 times
    assert res["ok"] is False
    assert res["error"] == "budget_exhausted"


def test_exploration_loop_hard_stop_and_budget_report(tmp_path: Path) -> None:
    gov = CostGovernor("sess-cie", collab_dir=tmp_path, calls_limit=2, chars_limit=100000)
    model_calls = {"n": 0}

    def _fake_model(prompt: str) -> str:
        model_calls["n"] += 1
        return json.dumps({"proposals": [{"title": f"Idea {model_calls['n']}", "why": "useful", "files": ["src/a.py"]}]})

    summary = exploration.run_exploration_loop(
        "sess-cie",
        collab_dir=tmp_path,
        goal="improve frostbyte",
        call_model=_fake_model,
        max_rounds=10,
        round_pause=0.0,
        sleep_fn=lambda _: None,
        governor=gov,
    )
    assert model_calls["n"] == 2
    assert summary["rounds"] == 2
    assert summary["stopped_by"] == "budget_exhausted"
    assert summary["budget"]["calls_used"] == 2
    assert summary["budget"]["phases"]["exploration"]["calls"] == 2

    rep = budget_report.build_budget_report(base_dir=tmp_path, session="sess-cie")
    assert rep["exit_code"] == EXIT_FUSE
    sess_entry = rep["sessions"][0]
    assert sess_entry["fuse_hit"] is True
    assert "cost_governor_exhausted" in sess_entry["fuse_reasons"]
    assert sess_entry["cost_governor"]["calls_used"] == 2


def test_cost_governor_hard_stop_does_not_inject_advisory_spam(tmp_path: Path) -> None:
    from frostbyte import collab_blackboard, smart_router

    gov = CostGovernor("sess-silent-stop", collab_dir=tmp_path)
    for _ in range(gov.calls_limit):
        d = gov.check_and_reserve("collab", estimated_prompt_chars=10)
        assert d.allowed is True
        gov.commit(d.reservation_id, phase="collab", prompt_chars=10, response_chars=10, model="fast", ok=True)

    res = smart_router.run_collab_job(
        {
            "session_key": "sess-silent-stop",
            "purpose": "consult",
            "prompt": "check something",
            "collab_dir": str(tmp_path),
            "mitm_dir": str(tmp_path),
        }
    )
    assert res["ok"] is False
    assert res["status"] == "budget_exhausted"
    notes = collab_blackboard.pull_advisory_notes("sess-silent-stop", base_dir=tmp_path)
    assert notes == []


def test_presend_condense_default_is_12288() -> None:
    from frostbyte.generation_shaper import default_shaping_config

    cfg = default_shaping_config()
    assert cfg["presend_condense_min_chars"] == 12288
