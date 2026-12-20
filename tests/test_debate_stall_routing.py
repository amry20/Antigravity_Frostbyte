"""Regression tests: capability-aware stall routing, provider-turn repetition
fuse, and the Main arbitration escape hatch (accepted_risk).

Live session c9114add showed a partially_resolved loop: blockers demanded local
file verification, the remote challenger could only promise 'will verify at
execution', partially_resolved never closes an objection, and the scheduler kept
routing back to the same remote reviser (5 identical revises). Interleaved Main
vote entries masked the loop from the repetition fuse.
"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine
from frostbyte import hook


import pytest as _pytest


@_pytest.fixture(autouse=True)
def _collaboration_architecture(monkeypatch):
    """Collaboration-contract suite; production default is verifier."""
    monkeypatch.setenv("FROSTBYTE_ARCHITECTURE", "collaboration")



def _blocker(oid: str, raised_by: str, status: str = "partially_resolved") -> dict:
    return {
        "id": oid,
        "severity": "blocker",
        "claim": "ledger writer schema not read directly",
        "evidence_ref": "src/frostbyte/cli.py:1",
        "requested_change": "read the local module",
        "status": status,
        "raised_by": raised_by,
    }


def _revise_entry(role: str, oid: str, disposition: str = "partially_resolved") -> dict:
    return {
        "role": role,
        "stance": "revise",
        "vote": "agree",
        "note": f"{role} revise {oid}",
        "responses": [{"objection_id": oid, "disposition": disposition, "rationale": "scheduled"}],
    }


def _board(**kw) -> dict:
    base = {
        "plan_consensus": "negotiating",
        "plan_hash": "ledger-report-v1",
        "plan_debate_log": [
            {"role": "reviewer", "stance": "propose", "vote": "agree", "note": "plan"},
        ],
        "debate_actor_stance": {"challenger": "revise"},
        "helper_plan_vote": "pending",
        "reviewer_plan_vote": "agree",
        "executor_plan_vote": "pending",
        "plan_open_objections": [_blocker("obj-001", "challenger"), _blocker("obj-003", "helper")],
        "debate_budget": {"deadline_at": time.time() + 600, "provider_calls": 0, "chars_used": 0},
        "debate_progress_history": [f"sig-{i}" for i in range(8)],
    }
    base.update(kw)
    return base


class StalledRoutingTests(unittest.TestCase):
    def test_two_stalled_revises_route_to_helper(self) -> None:
        log = _board()["plan_debate_log"] + [
            _revise_entry("reviewer", "obj-001"),
            _revise_entry("reviewer", "obj-003"),
        ]
        b = _board(plan_debate_log=log)
        self.assertEqual(debate_engine.select_next_actor(b), "helper")

    def test_single_stalled_revise_keeps_normal_routing(self) -> None:
        log = _board()["plan_debate_log"] + [_revise_entry("reviewer", "obj-001")]
        b = _board(plan_debate_log=log)
        # Last blocker raised_by=helper -> normal rule sends to challenger.
        self.assertEqual(debate_engine.select_next_actor(b), "challenger")

    def test_helper_also_stalled_routes_to_main(self) -> None:
        log = _board()["plan_debate_log"] + [
            _revise_entry("reviewer", "obj-001"),
            _revise_entry("reviewer", "obj-003"),
            _revise_entry("helper", "obj-001"),
            _revise_entry("helper", "obj-003"),
        ]
        b = _board(plan_debate_log=log)
        self.assertEqual(debate_engine.select_next_actor(b), "main")

    def test_helper_unavailable_routes_to_main(self) -> None:
        log = _board()["plan_debate_log"] + [
            _revise_entry("reviewer", "obj-001"),
            _revise_entry("reviewer", "obj-003"),
        ]
        b = _board(plan_debate_log=log)
        self.assertEqual(
            debate_engine.select_next_actor(b, available_actors={"challenger", "main"}),
            "main",
        )

    def test_resolved_blockers_exit_stall_routing(self) -> None:
        log = _board()["plan_debate_log"] + [
            _revise_entry("reviewer", "obj-001"),
            _revise_entry("reviewer", "obj-003"),
        ]
        b = _board(
            plan_debate_log=log,
            plan_open_objections=[
                _blocker("obj-001", "challenger", status="resolved"),
                _blocker("obj-003", "helper", status="accepted_risk"),
            ],
        )
        # No open blockers -> stall rule inert; normal challenger-after-revise flow.
        self.assertEqual(debate_engine.select_next_actor(b), "challenger")

    def test_helper_prompt_mentions_local_verification_when_blockers_open(self) -> None:
        b = _board()
        b["goal_summary"] = "test goal"
        prompt = debate_engine.build_debate_prompt(b, "helper")
        self.assertIn("LOCAL verification", prompt)
        b2 = _board(plan_open_objections=[])
        b2["goal_summary"] = "test goal"
        self.assertNotIn("LOCAL verification", debate_engine.build_debate_prompt(b2, "helper"))


class ProviderRepetitionFuseTests(unittest.TestCase):
    def test_interleaved_votes_do_not_mask_revise_loop(self) -> None:
        log: list[dict] = []
        for i in range(5):
            log.append(_revise_entry("reviewer", "obj-001"))
            log.append({"role": "executor", "stance": "", "vote": "object" if i % 2 == 0 else "agree", "note": "vote"})
        b = _board(plan_debate_log=log, plan_open_objections=[_blocker("obj-001", "challenger")])
        self.assertEqual(debate_engine.check_debate_fuses(b, debate_engine.DebateConfig()), "no_progress")

    def test_four_revises_do_not_fuse_yet(self) -> None:
        log: list[dict] = []
        for i in range(4):
            log.append(_revise_entry("reviewer", "obj-001"))
            log.append({"role": "executor", "stance": "", "vote": "agree", "note": "vote"})
        b = _board(plan_debate_log=log, plan_open_objections=[_blocker("obj-001", "challenger")])
        self.assertIsNone(debate_engine.check_debate_fuses(b, debate_engine.DebateConfig()))

    def test_pure_vote_entries_are_not_turns(self) -> None:
        log = [{"role": "executor", "stance": "", "vote": "agree", "note": f"v{i}"} for i in range(6)]
        b = _board(plan_debate_log=log, plan_open_objections=[])
        self.assertIsNone(debate_engine.check_debate_fuses(b, debate_engine.DebateConfig()))

    def test_revise_loop_with_two_blockers_is_deadlock(self) -> None:
        log = [_revise_entry("reviewer", "obj-001") for _ in range(5)]
        b = _board(plan_debate_log=log)
        self.assertEqual(debate_engine.check_debate_fuses(b, debate_engine.DebateConfig()), "deadlocked")


class MainArbitrationInstructionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name)
        self.sid = "arbitration-test"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_gate_banner_offers_accepted_risk_escape(self) -> None:
        cb.update_blackboard(
            self.sid,
            {
                "plan_consensus": "negotiating",
                "plan_hash": "ledger-report-v1",
                "helper_plan_vote": "pending",
                "reviewer_plan_vote": "agree",
                "executor_plan_vote": "pending",
                "plan_open_objections": [_blocker("obj-001", "challenger")],
            },
            base_dir=self.cdir,
        )
        txt = hook._plan_gate_instruction(self.sid, cdir=self.cdir, plan_hash="ledger-report-v1")
        self.assertIn("accepted_risk", txt)
        self.assertIn("partially_resolved", txt)
        self.assertIn("EXECUTION evidence", txt)


class StallDiagnosisRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name)
        self.sid = "stall-diag-test"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_diagnose_waiting_main_already_accepted_reroutes_to_helper(self) -> None:
        b = _board(
            debate_status="waiting_main",
            debate_waiting_for="main",
            executor_plan_vote="agree",
            reviewer_plan_vote="agree",
            helper_plan_vote="pending",
            debate_actor_stance={"main": "accept", "challenger": "accept"},
            plan_debate_log=[
                {"role": "reviewer", "stance": "propose", "vote": "agree", "note": "plan"},
                {"role": "reviewer", "stance": "accept", "vote": "agree", "note": "checked"},
            ],
            plan_open_objections=[],
        )
        diag = debate_engine.diagnose_debate_stall(b, available_actors={"helper", "challenger", "main"})
        self.assertTrue(diag["stalled"])
        self.assertEqual(diag["kind"], "waiting_main_already_accepted")
        self.assertEqual(diag["recovery_action"], "reroute")
        self.assertEqual(diag["next_actor"], "helper")

    def test_diagnose_no_verification_routes_away_from_main(self) -> None:
        b = _board(
            helper_plan_vote="agree",
            reviewer_plan_vote="agree",
            executor_plan_vote="agree",
            debate_actor_stance={"main": "accept", "helper": "accept", "challenger": "accept"},
            debate_actor_confidence={"main": 0.9, "helper": 0.9, "challenger": 0.9},
            debate_quality={"grounded_ratio": 1.0},
            plan_debate_log=[
                {"role": "reviewer", "stance": "propose", "vote": "agree", "note": "plan"},
                {"role": "reviewer", "stance": "accept", "vote": "agree", "note": "checked"},
            ],
            plan_open_objections=[],
            debate_objections_raised=1,
            debate_revise_count=1,
            debate_verification={},
        )
        diag = debate_engine.diagnose_debate_stall(b, available_actors={"helper", "challenger", "main"})
        self.assertTrue(diag["stalled"])
        self.assertEqual(diag["kind"], "waiting_main_already_accepted")
        self.assertEqual(diag["recovery_action"], "reroute")
        self.assertEqual(diag["next_actor"], "helper")

    def test_diagnose_exhausted_helper_falls_back_to_challenger(self) -> None:
        b = _board(
            helper_plan_vote="agree",
            reviewer_plan_vote="agree",
            executor_plan_vote="agree",
            debate_actor_stance={"main": "accept", "helper": "accept", "challenger": "accept"},
            debate_actor_confidence={"main": 0.9, "helper": 0.9, "challenger": 0.9},
            debate_quality={"grounded_ratio": 0.4},
            plan_open_objections=[],
            debate_objections_raised=1,
            debate_revise_count=1,
            debate_verification={"commands": ["pytest -q"]},
            plan_debate_log=[
                {"role": "reviewer", "stance": "propose", "vote": "agree", "note": "plan"},
                {"role": "helper", "stance": "abstain", "note": "provider_error:timeout"},
                {"role": "helper", "stance": "abstain", "note": "provider_error:timeout"},
            ],
        )
        self.assertEqual(debate_engine.select_next_actor(b, available_actors={"helper", "challenger", "main"}), "challenger")

    def test_recover_debate_stall_bounded_cap_and_quality_gate_immutable(self) -> None:
        cb.update_blackboard(
            self.sid,
            {
                "plan_consensus": "negotiating",
                "plan_hash": "p1",
                "debate_status": "waiting_main",
                "debate_waiting_for": "main",
                "executor_plan_vote": "agree",
                "reviewer_plan_vote": "agree",
                "helper_plan_vote": "pending",
                "debate_actor_stance": {"main": "accept", "challenger": "accept"},
                "plan_open_objections": [_blocker("obj-001", "challenger", status="open")],
                "debate_budget": {"deadline_at": time.time() + 600, "provider_calls": 0, "chars_used": 0},
            },
            base_dir=self.cdir,
        )
        r1 = debate_engine.recover_debate_stall(self.sid, base_dir=self.cdir, max_recoveries=2)
        self.assertTrue(r1["recovered"])
        self.assertFalse(r1["fused"])
        self.assertEqual(r1["board"]["debate_status"], "running")
        self.assertEqual(r1["board"]["stall_diagnosis"]["attempt"], 1)
        # Quality gate immutable: blocker remains open, consensus remains negotiating.
        self.assertEqual(r1["board"]["plan_consensus"], "negotiating")
        self.assertEqual(r1["board"]["plan_open_objections"][0]["status"], "open")

        # Simulate recurring stall back to waiting_main -> 2nd recovery succeeds.
        cb.update_blackboard(self.sid, {"debate_status": "waiting_main", "debate_waiting_for": "main"}, base_dir=self.cdir)
        r2 = debate_engine.recover_debate_stall(self.sid, base_dir=self.cdir, max_recoveries=2)
        self.assertTrue(r2["recovered"])
        self.assertEqual(r2["board"]["stall_diagnosis"]["attempt"], 2)

        # 3rd attempt exceeds max_recoveries=2 -> fail-closed fuse.
        cb.update_blackboard(self.sid, {"debate_status": "waiting_main", "debate_waiting_for": "main"}, base_dir=self.cdir)
        r3 = debate_engine.recover_debate_stall(self.sid, base_dir=self.cdir, max_recoveries=2)
        self.assertFalse(r3["recovered"])
        self.assertTrue(r3["fused"])
        self.assertEqual(r3["board"]["debate_status"], "no_progress")
        self.assertEqual(r3["board"]["plan_consensus"], "rejected")
        self.assertEqual(r3["board"]["stall_diagnosis"]["recovery_action"], "fuse")


class AntiChurnResignGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name)
        self.sid = "antichurn-test"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_signed_plan(self) -> None:
        risks = [
            {"id": f"wi-{i}", "scenario": f"risk {i}", "trigger": "t", "impact": "m", "mitigation": "check"}
            for i in range(1, 6)
        ]
        b1 = cb.record_debate_turn(
            self.sid,
            {
                "actor": "challenger",
                "stance": "propose",
                "summary": "Initial plan",
                "reasoning": ["grounded initial proposal"],
                "what_if_risks": risks,
                "plan_hash": "plan-v1",
                "proposed_changes": [{"file": "src/a.py", "symbol": "foo", "change": "init"}],
                "contract": [{"name": "pin_a", "value": "1"}],
                "contract_confirmed": ["pin_a"],
                "verification": {"commands": ["pytest -q"]},
                "confidence": 0.9,
            },
            base_dir=self.cdir,
        )
        assert not b1.get("debate_last_error"), b1.get("debate_last_error")
        b_helper = cb.record_debate_turn(
            self.sid,
            {
                "actor": "helper",
                "stance": "accept",
                "summary": "Agree",
                "reasoning": ["verified locally"],
                "plan_hash": "plan-v1",
                "evidence": [{"kind": "file", "ref": "src/a.py:1", "claim": "verified", "verified": True}],
                "contract_confirmed": ["pin_a"],
                "confidence": 0.9,
            },
            base_dir=self.cdir,
        )
        assert b_helper.get("helper_plan_vote") == "agree", b_helper.get("debate_last_error")

    def test_wording_only_revise_omitting_contract_preserves_signoffs(self) -> None:
        self._seed_signed_plan()
        b = cb.record_debate_turn(
            self.sid,
            {
                "actor": "challenger",
                "stance": "revise",
                "summary": "Clarify wording only",
                "reasoning": ["wording refinement only"],
                "what_if_risks": [
                    {"id": f"wi-{i}", "scenario": f"risk {i}", "trigger": "t", "impact": "m", "mitigation": "check"}
                    for i in range(1, 6)
                ],
                "plan_hash": "plan-v1",
                "proposed_changes": [{"file": "src/a.py", "symbol": "foo", "change": "clarify"}],
                "verification": {"commands": ["pytest -q"]},
                "confidence": 0.92,
            },
            base_dir=self.cdir,
        )
        assert not b.get("debate_last_error"), b.get("debate_last_error")
        self.assertEqual(b["helper_plan_vote"], "agree")
        self.assertEqual(b["debate_agreed_contract"], [{"name": "pin_a", "type": "spec", "value": "1"}])
        self.assertEqual(b["debate_contract_signoffs"].get("helper"), ["pin_a"])

    def test_structural_revise_resets_signoffs_even_when_contract_omitted(self) -> None:
        self._seed_signed_plan()
        b = cb.record_debate_turn(
            self.sid,
            {
                "actor": "challenger",
                "stance": "revise",
                "summary": "Change target file",
                "reasoning": ["changed target file"],
                "what_if_risks": [
                    {"id": f"wi-{i}", "scenario": f"risk {i}", "trigger": "t", "impact": "m", "mitigation": "check"}
                    for i in range(1, 6)
                ],
                "plan_hash": "plan-v1",
                "proposed_changes": [{"file": "src/b.py", "symbol": "bar", "change": "new target"}],
                "verification": {"commands": ["pytest -q"]},
                "confidence": 0.92,
            },
            base_dir=self.cdir,
        )
        assert not b.get("debate_last_error"), b.get("debate_last_error")
        self.assertEqual(b["helper_plan_vote"], "pending")
        self.assertEqual(b.get("debate_contract_signoffs") or {}, {})


if __name__ == "__main__":
    unittest.main()