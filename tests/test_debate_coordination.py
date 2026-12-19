"""Regression tests: debate coordination protocol upgrades.

1. Full proposed_changes/responses/contract visibility in Debate Packet + log.
2. Contract pinning: propose pins, accept must confirm every item, convergence
   requires all three actors' signoffs.
3. Targeted objections (target_actor) route the floor; retracted_claims remove
   an actor's own stale unverified claims.
4. Fast-track re-poll proof: all objections resolved + weakest actor below
   threshold still gets the next floor (existing scheduler contract).
5. Degraded quorum 2-of-3: one actor stuck in repeated provider errors cannot
   hold consensus when Main + the other provider are fully grounded.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine


CONTRACT = [
    {"type": "flag", "name": "--limit", "value": "prefix scan; limit_reached flag in output"},
    {"type": "exit_code", "name": "exit_code", "value": "0 ok / 2 no data"},
]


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
        "plan_hash": "coord-v1",
        "summary": "summary",
        "reasoning": ["independent analysis"],
        "evidence": [],
        "assumptions": [],
        "what_if_risks": _wi(5),
        "objections": [],
        "responses": [],
        "proposed_changes": [{"file": "a.py", "symbol": "f", "change": "x", "verify": "pytest"}],
        "verification": {"commands": ["pytest -q"], "expected": ["pass"], "evidence": []},
        "confidence": 0.9,
    }
    base.update(kw)
    return base


class ContractPinningTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name)
        self.sid = "contract-test"
        cb.update_blackboard(
            self.sid,
            {"goal_summary": "test", "plan_hash": "coord-v1", "debate_status": "running"},
            base_dir=self.cdir,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_propose_pins_contract_and_packet_renders_it(self) -> None:
        b = cb.record_debate_turn(
            self.sid,
            _turn("challenger", "propose", contract=CONTRACT),
            base_dir=self.cdir,
        )
        self.assertEqual(b.get("debate_agreed_contract"), CONTRACT)
        packet = cb.format_debate_packet(b)
        self.assertIn("Agreed contract", packet)
        self.assertIn("--limit", packet)
        log_txt = cb.format_plan_debate_log(b)
        self.assertIn("change: a.py:f", log_txt)

    def test_bare_accept_auto_signs_but_partial_list_rejected(self) -> None:
        # A BARE accept (no contract_confirmed) is auto-signed against the pinned contract, so an
        # actor who agrees cannot strand the write-gate (the "agreed but never signed" deadlock that
        # forced a manual unlock). An explicit but INCOMPLETE list is still rejected (rigor kept).
        cb.record_debate_turn(self.sid, _turn("challenger", "propose", contract=CONTRACT), base_dir=self.cdir)
        res = cb.record_debate_turn(self.sid, _turn("helper", "accept"), base_dir=self.cdir)
        self.assertNotIn("accept_contract_unconfirmed", str(res.get("debate_last_error") or ""))
        b = cb.load_blackboard(self.sid, base_dir=self.cdir)
        self.assertEqual(b.get("helper_plan_vote"), "agree")
        self.assertEqual(sorted((b.get("debate_contract_signoffs") or {}).get("helper") or []), ["--limit", "exit_code"])
        res2 = cb.record_debate_turn(self.sid, _turn("main", "accept", contract_confirmed=["--limit"]), base_dir=self.cdir)
        self.assertIn("accept_contract_unconfirmed", str(res2.get("debate_last_error") or ""))

    def test_accept_with_confirmation_valid_and_converges_after_signoffs(self) -> None:
        cb.record_debate_turn(self.sid, _turn("challenger", "propose", contract=CONTRACT), base_dir=self.cdir)
        b = cb.record_debate_turn(
            self.sid,
            _turn("challenger", "accept", contract_confirmed=["--limit", "exit_code"]),
            base_dir=self.cdir,
        )
        self.assertEqual(b.get("debate_contract_signoffs", {}).get("challenger"), ["--limit", "exit_code"])
        # helper + main confirm; executor vote recorded via payload accept
        b = cb.record_debate_turn(
            self.sid,
            _turn("helper", "accept", contract_confirmed=["--limit", "exit_code"]),
            base_dir=self.cdir,
        )
        b = cb.record_debate_turn(
            self.sid,
            _turn("main", "accept", contract_confirmed=["--limit", "exit_code"]),
            base_dir=self.cdir,
        )
        self.assertEqual(b.get("plan_consensus"), "approved")
        self.assertEqual(b.get("debate_status"), "converged")

    def test_convergence_holds_until_every_actor_signs(self) -> None:
        cb.record_debate_turn(self.sid, _turn("challenger", "propose", contract=CONTRACT), base_dir=self.cdir)
        cb.record_debate_turn(self.sid, _turn("challenger", "accept", contract_confirmed=["--limit", "exit_code"]), base_dir=self.cdir)
        b = cb.record_debate_turn(
            self.sid,
            _turn("main", "accept", contract_confirmed=["--limit", "exit_code"]),
            base_dir=self.cdir,
        )
        # helper never confirmed -> contract_unconfirmed, consensus held
        self.assertNotEqual(b.get("plan_consensus"), "approved")
        conv = cb.compute_debate_convergence(b)
        self.assertEqual(conv, "contract_unconfirmed")


class RetractionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name)
        self.sid = "retract-test"
        cb.update_blackboard(
            self.sid,
            {
                "goal_summary": "test",
                "plan_hash": "coord-v1",
                "debate_status": "running",
                "debate_actor_confidence": {"helper": 0.9, "challenger": 0.9, "main": 0.9},
                "debate_quality": {"grounded_ratio": 1.0},
            },
            base_dir=self.cdir,
        )
        cb.record_debate_turn(self.sid, _turn("challenger", "propose"), base_dir=self.cdir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_retracted_claims_removed_from_actor(self) -> None:
        cb.update_blackboard(
            self.sid,
            {"debate_unverified_claims": {"helper": ["Log disimpan di routing_decisions.jsonl (belum dicek)"]}},
            base_dir=self.cdir,
        )
        b = cb.record_debate_turn(
            self.sid,
            _turn(
                "helper",
                "accept",
                retracted_claims=["routing_decisions.jsonl"],
                contract_confirmed=[],
            ),
            base_dir=self.cdir,
        )
        self.assertEqual(b.get("debate_unverified_claims", {}).get("helper"), [])
        self.assertEqual(cb.compute_debate_quality_gate(b), "ok")


class TargetedObjectionTests(unittest.TestCase):
    def test_target_actor_wins_floor_routing(self) -> None:
        board = {
            "plan_debate_log": [{"round": 1, "role": "reviewer", "stance": "propose", "vote": "agree", "note": "n"}],
            "plan_consensus": "negotiating",
            "plan_hash": "coord-v1",
            "plan_open_objections": [
                {
                    "id": "obj-001",
                    "severity": "major",
                    "claim": "wrong file name claimed",
                    "evidence_ref": "src/a.py:1",
                    "requested_change": "fix",
                    "status": "open",
                    "raised_by": "challenger",
                    "target_actor": "helper",
                }
            ],
            "helper_plan_vote": "pending",
        }
        self.assertEqual(debate_engine.select_next_actor(board), "helper")

    def test_fast_track_repoll_weakest_actor_when_objections_resolved(self) -> None:
        board = {
            "plan_debate_log": [{"round": 1, "role": "reviewer", "stance": "propose", "vote": "agree", "note": "n"}],
            "plan_consensus": "negotiating",
            "plan_hash": "coord-v1",
            "plan_open_objections": [],
            "helper_plan_vote": "agree",
            "reviewer_plan_vote": "agree",
            "executor_plan_vote": "agree",
            "debate_actor_stance": {"main": "accept", "challenger": "accept", "helper": "counter"},
            "debate_actor_confidence": {"helper": 0.80, "challenger": 0.95, "main": 0.94},
            "debate_quality": {"grounded_ratio": 1.0},
            "debate_verification": {"commands": ["pytest"]},
        }
        self.assertEqual(debate_engine.select_next_actor(board), "helper")


class DegradedQuorumTests(unittest.TestCase):
    def _board(self, helper_streak: int) -> dict:
        log = [
            {"round": 1, "role": "reviewer", "stance": "propose", "vote": "agree", "note": "plan"},
            {"round": 1, "role": "executor", "stance": "accept", "vote": "agree", "note": "verified"},
        ]
        for _ in range(helper_streak):
            log.append(
                {
                    "round": 1,
                    "role": "helper",
                    "stance": "abstain",
                    "vote": "pending",
                    "note": "provider_error:helper_provider_error",
                }
            )
        return {
            "plan_debate_log": log,
            "plan_open_objections": [],
            "helper_plan_vote": "agree",
            "reviewer_plan_vote": "agree",
            "executor_plan_vote": "agree",
            "debate_actor_stance": {"main": "accept", "challenger": "accept", "helper": "abstain"},
            "debate_actor_confidence": {"helper": 0.0, "challenger": 0.95, "main": 0.94},
            "debate_unverified_claims": {"challenger": [], "helper": [], "main": []},
            "debate_quality": {"grounded_ratio": 1.0},
            "debate_verification": {"commands": ["pytest"]},
        }

    def test_two_error_streak_allows_quorum_convergence(self) -> None:
        board = self._board(2)
        self.assertEqual(cb.compute_debate_convergence(board), "converged")
        self.assertEqual(board.get("debate_degraded_quorum", {}).get("actor"), "helper")

    def test_single_error_still_holds(self) -> None:
        board = self._board(1)
        self.assertEqual(cb.compute_debate_convergence(board), "low_confidence")

    def test_ungrounded_evidence_blocks_quorum(self) -> None:
        board = self._board(2)
        board["debate_quality"] = {"grounded_ratio": 0.3}
        self.assertEqual(cb.compute_debate_convergence(board), "low_confidence")


if __name__ == "__main__":
    unittest.main()
