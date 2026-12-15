"""Regression tests: legacy plan-vote must not bypass an active Thinking Engineers debate.

Covers the observed live failure mode: web_relay propose -> helper accept ->
Main `plan-vote --vote agree` with empty reasoning opened the write-lock after
only 2 provider calls, with no challenger turn and no Main debate turn.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine
from frostbyte.debate_providers import DebateTurnResult


def _wi(n: int = 5) -> list[dict]:
    return [
        {"id": f"wi-{i}", "scenario": f"risk {i}", "trigger": "t", "impact": "i", "mitigation": "m"}
        for i in range(1, n + 1)
    ]


def _turn(actor: str, stance: str, **kw) -> dict:
    base = {
        "schema": cb.DEBATE_TURN_SCHEMA,
        "round": 1,
        "actor": actor,
        "model": "test",
        "stance": stance,
        "plan_hash": "h1",
        "summary": "summary",
        "reasoning": ["independent analysis"],
        "evidence": [],
        "assumptions": [],
        "what_if_risks": _wi(),
        "objections": [],
        "responses": [],
        "proposed_changes": [{"file": "a.py", "symbol": "f", "change": "x", "verify": "pytest"}],
        "verification": {"commands": ["pytest -q"], "expected": ["pass"], "evidence": []},
        "confidence": 0.8,
    }
    base.update(kw)
    return base


class _FakeProvider:
    def __init__(self, turns: list[dict]):
        self.turns = list(turns)
        self.calls = 0

    def run_turn(self, prompt: str, *, actor: str = "", packet=None) -> DebateTurnResult:
        self.calls += 1
        if not self.turns:
            return DebateTurnResult(ok=False, provider="fake", error="exhausted")
        return DebateTurnResult(ok=True, provider="fake", turn=self.turns.pop(0), latency_ms=1)


class LegacyVoteGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name)
        self.sid = "gate-bypass-test"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_active_debate(self) -> None:
        cb.update_blackboard(
            self.sid,
            {
                "goal_summary": "test goal",
                "plan_hash": "h1",
                "plan_negotiation_round": 1,
                "debate_status": "waiting_main",
                "debate_waiting_for": "main",
            },
            base_dir=self.cdir,
        )
        cb.record_plan_vote(self.sid, helper_vote="agree", base_dir=self.cdir)
        cb.record_plan_vote(self.sid, reviewer_vote="agree", base_dir=self.cdir)

    def test_bare_executor_agree_rejected_while_debate_active(self) -> None:
        self._seed_active_debate()
        b = cb.record_plan_vote(self.sid, executor_vote="agree", plan_hash="h1", base_dir=self.cdir)
        self.assertEqual(b["executor_plan_vote"], "pending")
        self.assertEqual(b["debate_last_error"], "main_accept_without_reasoning")
        self.assertNotEqual(b["plan_consensus"], "approved")
        self.assertFalse(cb.is_plan_approved(b))

    def test_executor_agree_with_reasoning_opens_gate_and_marks_converged(self) -> None:
        self._seed_active_debate()
        b = cb.record_plan_vote(
            self.sid,
            executor_vote="agree",
            plan_hash="h1",
            stance="accept",
            reasoning=["Verified plan against local repo; tests cover the change."],
            base_dir=self.cdir,
        )
        self.assertEqual(b["executor_plan_vote"], "agree")
        self.assertEqual(b["plan_consensus"], "approved")
        self.assertEqual(b["debate_status"], "converged")
        self.assertEqual(b["debate_waiting_for"], "")

    def test_bare_agree_still_allowed_when_no_debate_active(self) -> None:
        # Backward compatibility: legacy single-round flow without a debate.
        cb.update_blackboard(self.sid, {"plan_hash": "h1", "plan_negotiation_round": 1}, base_dir=self.cdir)
        cb.record_plan_vote(self.sid, helper_vote="agree", base_dir=self.cdir)
        cb.record_plan_vote(self.sid, reviewer_vote="agree", base_dir=self.cdir)
        b = cb.record_plan_vote(self.sid, executor_vote="agree", plan_hash="h1", base_dir=self.cdir)
        self.assertEqual(b["executor_plan_vote"], "agree")
        self.assertEqual(b["plan_consensus"], "approved")


class ChallengerSchedulingTests(unittest.TestCase):
    def test_challenger_turn_scheduled_after_web_relay_propose(self) -> None:
        board = {
            "plan_consensus": "none",
            "plan_debate_log": [
                {"actor": "web_relay", "role": "reviewer", "stance": "propose", "note": "plan"}
            ],
            "debate_actor_stance": {"web_relay": "propose"},
            "helper_plan_vote": "pending",
        }
        self.assertEqual(debate_engine.select_next_actor(board), "web_relay")

    def test_after_challenger_accept_floor_goes_to_helper_then_main(self) -> None:
        log = [
            {"actor": "web_relay", "role": "reviewer", "stance": "propose", "note": "plan"},
            {"actor": "web_relay", "role": "reviewer", "stance": "accept", "note": "challenged, risks noted"},
        ]
        board = {
            "plan_consensus": "none",
            "plan_debate_log": log,
            "debate_actor_stance": {"web_relay": "accept"},
            "helper_plan_vote": "pending",
        }
        self.assertEqual(debate_engine.select_next_actor(board), "helper")
        board["helper_plan_vote"] = "agree"
        self.assertEqual(debate_engine.select_next_actor(board), "main")

    def test_legacy_log_entries_without_stance_do_not_trigger_challenger(self) -> None:
        board = {
            "plan_consensus": "negotiating",
            "plan_debate_log": [{"role": "reviewer", "vote": "agree", "note": "LGTM"}],
            "debate_actor_stance": {},
            "helper_plan_vote": "agree",
        }
        self.assertEqual(debate_engine.select_next_actor(board), "main")


class DebateLoopChallengerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name)
        self.sid = "loop-challenger-test"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_loop_runs_propose_challenger_helper_before_waiting_main(self) -> None:
        cb.update_blackboard(self.sid, {"goal_summary": "test goal"}, base_dir=self.cdir)
        wr = _FakeProvider(
            [
                _turn("web_relay", "propose"),
                _turn("web_relay", "accept", proposed_changes=[], verification={}),
            ]
        )
        helper = _FakeProvider([_turn("helper", "accept", proposed_changes=[], verification={})])
        board = debate_engine.run_debate_loop(
            self.sid,
            providers={"web_relay": wr, "helper": helper},
            base_dir=self.cdir,
        )
        self.assertEqual(board["debate_status"], "waiting_main")
        self.assertEqual(wr.calls, 2, "Web Relay must get proposer AND challenger turns")
        self.assertEqual(helper.calls, 1)
        tpath = self.cdir / "debate" / f"{self.sid}.jsonl"
        lines = [ln for ln in tpath.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 3)
