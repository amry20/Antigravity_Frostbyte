"""Regression tests: Confidence & Evidence-Grounding Gate for Thinking Engineers.

Unanimous votes alone must not converge the debate while actor confidence is
below threshold, cited file:line evidence is ungrounded, or unverified claims
remain open. Below-threshold state must schedule targeted extra turns.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine


def _wi(n: int = 5, complete: bool = True) -> list[dict]:
    out = []
    for i in range(1, n + 1):
        item = {"id": f"wi-{i}", "scenario": f"risk {i}"}
        if complete:
            item.update({"trigger": "t", "impact": "i", "mitigation": "m"})
        out.append(item)
    return out


def _turn(actor: str, stance: str, **kw) -> dict:
    base = {
        "schema": cb.DEBATE_TURN_SCHEMA,
        "round": 1,
        "actor": actor,
        "model": "test",
        "stance": stance,
        "plan_hash": "h1",
        "summary": "summary",
        "reasoning": ["independent analysis of the change and its risks"],
        "evidence": [],
        "assumptions": [],
        "what_if_risks": _wi(),
        "objections": [],
        "responses": [],
        "proposed_changes": [{"file": "a.py", "symbol": "f", "change": "x", "verify": "pytest"}],
        "verification": {"commands": ["pytest -q"], "expected": ["pass"], "evidence": []},
        "confidence": 0.9,
    }
    base.update(kw)
    return base


class GroundingQualityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        (self.ws / "a.py").write_text("\n".join(f"line{i}" for i in range(1, 11)), encoding="utf-8")
        self.board = {"workspace_cwd": str(self.ws)}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_valid_and_invalid_file_refs(self) -> None:
        turn = _turn(
            "challenger",
            "propose",
            evidence=[
                {"kind": "file", "ref": "a.py:1-5", "claim": "c", "verified": True},
                {"kind": "file", "ref": "a.py:1-999", "claim": "c", "verified": True},
                {"kind": "file", "ref": "missing.py:1", "claim": "c", "verified": True},
            ],
        )
        q = cb.compute_debate_quality(self.board, turn)
        self.assertAlmostEqual(q["grounded_ratio"], 1 / 3, places=2)
        self.assertEqual(len(q["ungrounded_refs"]), 2)
        self.assertTrue(q["grounding_assessable"])

    def test_no_workspace_is_not_assessable_and_does_not_block(self) -> None:
        turn = _turn("challenger", "propose", evidence=[{"kind": "file", "ref": "a.py:1-5", "claim": "c"}])
        q = cb.compute_debate_quality({}, turn)
        self.assertFalse(q["grounding_assessable"])
        self.assertEqual(q["grounded_ratio"], 1.0)

    def test_no_file_refs_with_workspace_is_ungrounded(self) -> None:
        q = cb.compute_debate_quality(self.board, _turn("challenger", "propose"))
        self.assertEqual(q["grounded_ratio"], 0.0)

    def test_what_if_completeness_requires_trigger_impact_mitigation(self) -> None:
        full = cb.compute_debate_quality({}, _turn("challenger", "propose", what_if_risks=_wi(complete=True)))
        self.assertEqual(full["what_if_completeness"], 1.0)
        partial = cb.compute_debate_quality({}, _turn("challenger", "propose", what_if_risks=_wi(complete=False)))
        self.assertEqual(partial["what_if_completeness"], 0.0)
        self.assertGreater(full["score"], partial["score"])


class QualityGateTests(unittest.TestCase):
    def _board(self, **kw) -> dict:
        base = {
            "helper_plan_vote": "agree",
            "reviewer_plan_vote": "agree",
            "executor_plan_vote": "agree",
            "debate_actor_stance": {"main": "accept"},
            "debate_verification": {"commands": ["pytest -q"], "expected": ["pass"]},
            "debate_actor_confidence": {"helper": 0.9, "challenger": 0.9, "main": 0.9},
            "debate_quality": {"grounded_ratio": 1.0},
            "debate_unverified_claims": {},
        }
        base.update(kw)
        return base

    def test_ok_when_all_signals_met(self) -> None:
        self.assertEqual(cb.compute_debate_quality_gate(self._board()), "ok")
        self.assertEqual(cb.compute_debate_convergence(self._board()), "converged")

    def test_low_confidence_blocks(self) -> None:
        b = self._board(debate_actor_confidence={"helper": 0.9, "challenger": 0.9, "main": 0.5})
        self.assertEqual(cb.compute_debate_quality_gate(b), "low_confidence")
        self.assertEqual(cb.compute_debate_convergence(b), "low_confidence")

    def test_missing_confidence_blocks(self) -> None:
        b = self._board(debate_actor_confidence={"helper": 0.9, "challenger": 0.9})
        self.assertEqual(cb.compute_debate_quality_gate(b), "low_confidence")

    def test_unverified_claims_block(self) -> None:
        b = self._board(debate_unverified_claims={"challenger": ["TTL behavior unverified"]})
        self.assertEqual(cb.compute_debate_quality_gate(b), "unverified_claims")

    def test_ungrounded_evidence_blocks(self) -> None:
        b = self._board(debate_quality={"grounded_ratio": 0.5})
        self.assertEqual(cb.compute_debate_quality_gate(b), "ungrounded_evidence")


class ApprovalHoldTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name)
        self.sid = "quality-hold-test"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed(self) -> None:
        cb.update_blackboard(
            self.sid,
            {
                "goal_summary": "test goal",
                "plan_hash": "h1",
                "plan_negotiation_round": 1,
                "debate_verification": {"commands": ["pytest -q"], "expected": ["pass"]},
            },
            base_dir=self.cdir,
        )

    def test_low_confidence_accept_holds_approval(self) -> None:
        self._seed()
        cb.record_debate_turn(self.sid, _turn("helper", "accept"), base_dir=self.cdir)
        cb.record_debate_turn(self.sid, _turn("challenger", "accept"), base_dir=self.cdir)
        b = cb.record_debate_turn(self.sid, _turn("main", "accept", confidence=0.5), base_dir=self.cdir)
        self.assertEqual(b["helper_plan_vote"], "agree")
        self.assertEqual(b["reviewer_plan_vote"], "agree")
        self.assertEqual(b["executor_plan_vote"], "agree")
        self.assertEqual(b["plan_consensus"], "negotiating", "unanimous votes must not open the gate below confidence threshold")
        self.assertEqual(b["debate_status"], "low_confidence")
        self.assertFalse(cb.is_plan_approved(b))

    def test_high_confidence_accept_converges(self) -> None:
        self._seed()
        cb.record_debate_turn(self.sid, _turn("helper", "accept"), base_dir=self.cdir)
        cb.record_debate_turn(self.sid, _turn("challenger", "accept"), base_dir=self.cdir)
        b = cb.record_debate_turn(self.sid, _turn("main", "accept", confidence=0.9), base_dir=self.cdir)
        self.assertEqual(b["plan_consensus"], "approved")
        self.assertEqual(b["debate_status"], "converged")

    def test_unverified_claims_hold_until_cleared(self) -> None:
        self._seed()
        cb.record_debate_turn(self.sid, _turn("helper", "accept"), base_dir=self.cdir)
        cb.record_debate_turn(
            self.sid, _turn("challenger", "accept", unverified_claims=["TTL behavior unverified"]), base_dir=self.cdir
        )
        b = cb.record_debate_turn(self.sid, _turn("main", "accept"), base_dir=self.cdir)
        self.assertEqual(b["debate_status"], "unverified_claims")
        self.assertNotEqual(b["plan_consensus"], "approved")
        b2 = cb.record_debate_turn(self.sid, _turn("challenger", "accept", unverified_claims=[]), base_dir=self.cdir)
        self.assertEqual(b2["debate_status"], "converged")
        self.assertEqual(b2["plan_consensus"], "approved")

    def test_legacy_main_vote_without_confidence_holds_gate(self) -> None:
        self._seed()
        cb.update_blackboard(
            self.sid,
            {
                "debate_status": "waiting_main",
                "debate_actor_confidence": {"helper": 0.9, "challenger": 0.9},
                "debate_quality": {"grounded_ratio": 1.0},
            },
            base_dir=self.cdir,
        )
        cb.record_plan_vote(self.sid, helper_vote="agree", base_dir=self.cdir)
        cb.record_plan_vote(self.sid, reviewer_vote="agree", base_dir=self.cdir)
        b = cb.record_plan_vote(
            self.sid,
            executor_vote="agree",
            plan_hash="h1",
            stance="accept",
            reasoning=["verified locally"],
            base_dir=self.cdir,
        )
        self.assertNotEqual(b["plan_consensus"], "approved")
        self.assertEqual(b["debate_status"], "low_confidence")
        b2 = cb.record_plan_vote(
            self.sid,
            executor_vote="agree",
            plan_hash="h1",
            stance="accept",
            reasoning=["verified locally"],
            confidence=0.9,
            base_dir=self.cdir,
        )
        self.assertEqual(b2["plan_consensus"], "approved")
        self.assertEqual(b2["debate_status"], "converged")


class QualityRoutingTests(unittest.TestCase):
    def _board(self, **kw) -> dict:
        base = {
            "plan_consensus": "negotiating",
            "plan_debate_log": [{"actor": "challenger", "stance": "accept", "note": "ok"}],
            "debate_actor_stance": {"challenger": "accept", "helper": "accept", "main": "accept"},
            "helper_plan_vote": "agree",
            "reviewer_plan_vote": "agree",
            "executor_plan_vote": "agree",
            "plan_open_objections": [],
            "debate_actor_confidence": {"helper": 0.9, "challenger": 0.9, "main": 0.9},
            "debate_quality": {"grounded_ratio": 1.0},
            "debate_unverified_claims": {},
        }
        base.update(kw)
        return base

    def test_ungrounded_routes_to_helper(self) -> None:
        b = self._board(debate_quality={"grounded_ratio": 0.4})
        self.assertEqual(debate_engine.select_next_actor(b), "helper")

    def test_low_confidence_routes_to_weakest_actor(self) -> None:
        b = self._board(debate_actor_confidence={"helper": 0.9, "challenger": 0.6, "main": 0.9})
        self.assertEqual(debate_engine.select_next_actor(b), "challenger")
        b2 = self._board(debate_actor_confidence={"helper": 0.9, "challenger": 0.9, "main": 0.6})
        self.assertEqual(debate_engine.select_next_actor(b2), "main")

    def test_unverified_claims_route_to_claimant(self) -> None:
        b = self._board(debate_unverified_claims={"helper": ["need to read lock code"]})
        self.assertEqual(debate_engine.select_next_actor(b), "helper")

    def test_quality_ok_returns_main(self) -> None:
        self.assertEqual(debate_engine.select_next_actor(self._board()), "main")

    def test_prompt_includes_calibration_and_quality_feedback(self) -> None:
        b = self._board(debate_quality={"grounded_ratio": 0.4, "ungrounded_refs": ["x.py:1-99"]})
        b["goal_summary"] = "test goal"
        prompt = debate_engine.build_debate_prompt(b, "challenger")
        self.assertIn("unverified_claims", prompt)
        self.assertIn("Calibrate confidence honestly", prompt)
        self.assertIn("Quality gate NOT met", prompt)
        self.assertIn("x.py:1-99", prompt)

    def test_revise_after_objection_routes_to_unsigned_helper_not_self_challenger(self) -> None:
        # Regression from live transcript 78e7e755-b49: challenger revised after obj-001,
        # all votes agreed, but helper was missing from debate_contract_signoffs.
        b = self._board(
            plan_debate_log=[{"actor": "challenger", "role": "reviewer", "stance": "revise", "note": "revised"}],
            debate_actor_stance={"challenger": "revise", "helper": "accept", "main": "accept"},
            debate_objections_raised=1,
            debate_revise_count=1,
            debate_agreed_contract=[{"type": "file", "name": "a.py", "value": "x"}],
            debate_contract_signoffs={"challenger": ["a.py"], "main": ["a.py"]},
        )
        self.assertEqual(debate_engine.select_next_actor(b), "helper")

    def test_degraded_challenger_routes_to_helper_after_main_accepts(self) -> None:
        # Challenger stuck in provider errors, below the confidence threshold
        # and missing its contract sign-off: raw routing would re-ask the
        # challenger, the degradation override hands the floor to Helper
        # instead of looping on a dead provider. (With challenger confidence
        # >= threshold the 2-of-3 quorum waives its sign-off entirely and
        # routing proceeds to Main - see test_challenger_degradation.)
        b = self._board(
            plan_debate_log=[
                {"actor": "challenger", "role": "reviewer", "stance": "abstain", "note": "provider_error:x"},
                {"actor": "challenger", "role": "reviewer", "stance": "abstain", "note": "provider_error:y"},
                {"actor": "helper", "role": "helper", "stance": "accept", "note": "ok"},
            ],
            debate_agreed_contract=[{"type": "file", "name": "a.py", "value": "x"}],
            debate_contract_signoffs={"helper": ["a.py"], "main": ["a.py"]},
            debate_actor_confidence={"helper": 0.9, "challenger": 0.6, "main": 0.9},
        )
        self.assertEqual(debate_engine._select_next_actor_raw(b), "challenger")
        self.assertEqual(debate_engine.select_next_actor(b), "helper")
