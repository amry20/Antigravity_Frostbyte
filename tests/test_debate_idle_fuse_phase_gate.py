"""Regression tests: phase-aware unverified-claims gate + idle deadline fuse.

Uji 10 live evidence:
1. Plan-phase paradox: the reviewer honestly listed "implementasi belum
   ditulis" as an unverified claim — by definition unverifiable before
   execution — so the gate held approval ~9 minutes until the model gamed it
   by deleting the claim and inflating confidence to 1.0.
2. Dormant fuse: the 600s deadline passed without effect because it is only
   evaluated inside active debate steps; a gate-held idle session can hang
   forever unless a redispatch happens to fire.
"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from frostbyte import collab_blackboard as cb


FUTURE_CLAIM = (
    "Implementasi kode src/frostbyte/codex_report.py, registrasi CLI di "
    "src/frostbyte/cli.py, dan berkas uji tests/test_codex_report.py "
    "belum ditulis dan belum dieksekusi di working tree."
)
EXISTING_CLAIM = "Skema persistensi di src/frostbyte/ledger.py belum diverifikasi langsung."
RUN_CLAIM = "Tests for the new module have not been executed yet."
VAGUE_CLAIM = "Threshold logika breaker belum dipastikan."


class PhaseAwareClaimTests(unittest.TestCase):
    def test_future_artifact_claim_is_non_blocking(self) -> None:
        self.assertFalse(cb.debate_claim_blocks_gate(FUTURE_CLAIM, None))

    def test_not_yet_run_claim_is_non_blocking(self) -> None:
        self.assertFalse(cb.debate_claim_blocks_gate(RUN_CLAIM, None))

    def test_existing_artifact_claim_blocks(self) -> None:
        self.assertTrue(cb.debate_claim_blocks_gate(EXISTING_CLAIM, None))

    def test_vague_claim_without_artifact_still_blocks(self) -> None:
        self.assertTrue(cb.debate_claim_blocks_gate(VAGUE_CLAIM, None))

    def test_claim_referencing_only_missing_files_is_non_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            claim = "Skema di src/frostbyte/new_module.py harus dicek sebelum accept."
            self.assertFalse(cb.debate_claim_blocks_gate(claim, ws))

    def test_claim_referencing_existing_file_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "src" / "frostbyte").mkdir(parents=True)
            (ws / "src" / "frostbyte" / "ledger.py").write_text("x = 1", encoding="utf-8")
            claim = "Skema di src/frostbyte/ledger.py belum diverifikasi langsung."
            self.assertTrue(cb.debate_claim_blocks_gate(claim, ws))


def _gate_board(claims: list[str]) -> dict:
    return {
        "debate_actor_confidence": {"helper": 0.9, "challenger": 0.9, "main": 0.9},
        "debate_unverified_claims": {"challenger": claims},
        "debate_quality": {"grounded_ratio": 1.0},
    }


class GateReasonTests(unittest.TestCase):
    def test_future_claim_no_longer_blocks_gate(self) -> None:
        self.assertEqual(cb.compute_debate_quality_gate(_gate_board([FUTURE_CLAIM])), "ok")

    def test_existing_claim_still_blocks_gate(self) -> None:
        self.assertEqual(cb.compute_debate_quality_gate(_gate_board([EXISTING_CLAIM])), "unverified_claims")

    def test_low_confidence_still_wins_first(self) -> None:
        b = _gate_board([FUTURE_CLAIM])
        b["debate_actor_confidence"]["challenger"] = 0.7
        self.assertEqual(cb.compute_debate_quality_gate(b), "low_confidence")


class IdleFuseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name)
        self.sid = "idle-fuse-test"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _active_board(self, deadline_offset: float) -> dict:
        return {
            "debate_status": "low_confidence",
            "debate_budget": {"started_at": time.time() - 700, "deadline_at": time.time() + deadline_offset},
            "plan_consensus": "negotiating",
            "approved_plan_hash": "",
        }

    def test_helper_fuses_past_deadline(self) -> None:
        b = self._active_board(-60.0)
        self.assertTrue(cb.apply_debate_deadline_if_expired(b))
        self.assertEqual(b["debate_status"], "fused")
        self.assertEqual(b["debate_outcome_reason"], "deadline_exceeded_idle")
        self.assertEqual(b["plan_consensus"], "rejected")

    def test_helper_ignores_future_deadline_and_terminal_status(self) -> None:
        self.assertFalse(cb.apply_debate_deadline_if_expired(self._active_board(300.0)))
        b = self._active_board(-60.0)
        b["debate_status"] = "converged"
        self.assertFalse(cb.apply_debate_deadline_if_expired(b))

    def test_record_plan_vote_after_deadline_never_approves(self) -> None:
        cb.update_blackboard(
            self.sid,
            {
                "goal_summary": "test",
                "plan_hash": "p1",
                "debate_status": "low_confidence",
                "debate_budget": {"started_at": time.time() - 700, "deadline_at": time.time() - 60},
                "helper_plan_vote": "agree",
                "reviewer_plan_vote": "agree",
                "plan_open_objections": [],
            },
            base_dir=self.cdir,
        )
        b = cb.record_plan_vote(
            self.sid,
            executor_vote="agree",
            actor_role="executor",
            stance="accept",
            reasoning=["I verified the plan against the current repo state."],
            confidence=0.92,
            base_dir=self.cdir,
        )
        self.assertEqual(b["plan_consensus"], "rejected")
        self.assertEqual(b["approved_plan_hash"], "")
        self.assertEqual(b["debate_status"], "fused")

    def test_record_plan_vote_before_deadline_still_gate_holds(self) -> None:
        cb.update_blackboard(
            self.sid,
            {
                "goal_summary": "test",
                "plan_hash": "p2",
                "debate_status": "low_confidence",
                "debate_budget": {"started_at": time.time(), "deadline_at": time.time() + 600},
                "helper_plan_vote": "agree",
                "reviewer_plan_vote": "agree",
                "plan_open_objections": [],
            },
            base_dir=self.cdir,
        )
        b = cb.record_plan_vote(
            self.sid,
            executor_vote="agree",
            actor_role="executor",
            stance="accept",
            reasoning=["Verified plan."],
            confidence=0.92,
            base_dir=self.cdir,
        )
        self.assertEqual(b["plan_consensus"], "negotiating")
        self.assertNotEqual(b["debate_status"], "fused")


if __name__ == "__main__":
    unittest.main()
