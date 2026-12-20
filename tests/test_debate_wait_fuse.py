"""Regression: fuse clock pauses while waiting_main (u13: Main idle 12 min fused
a healthy 5-call debate), vote-path contract sign-off via --contract-confirmed,
and memo failure leaves a trace."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine


import pytest as _pytest


@_pytest.fixture(autouse=True)
def _collaboration_architecture(monkeypatch):
    """Collaboration-contract suite; production default is verifier."""
    monkeypatch.setenv("FROSTBYTE_ARCHITECTURE", "collaboration")



class WaitPauseTests(unittest.TestCase):
    def _board(self, status: str, started: float, deadline: float, waiting_since=None) -> dict:
        return {
            "debate_status": status,
            "debate_budget": {
                "started_at": started,
                "deadline_at": deadline,
                "provider_calls": 5,
                "chars_used": 20000,
                "waiting_since": waiting_since,
            },
        }

    def test_entering_waiting_stamps_without_fuse_side_effects(self) -> None:
        now = time.time()
        b = self._board("waiting_main", now - 700, now + 100)  # deadline still ahead
        fused = cb.apply_debate_deadline_if_expired(b, now=now)
        self.assertFalse(fused)
        self.assertAlmostEqual(b["debate_budget"]["waiting_since"], now, places=0)

    def test_oversized_overshoot_still_fuses(self) -> None:
        # deadline passed 500s ago but only 60s of waiting credit -> still fuse
        now = time.time()
        b = self._board("waiting_main", now - 1200, now - 500, waiting_since=now - 60)
        fused = cb.apply_debate_deadline_if_expired(b, now=now)
        self.assertTrue(fused)
        self.assertEqual(b.get("debate_status"), "fused")

    def test_long_main_wait_does_not_fuse(self) -> None:
        now = time.time()
        # deadline passed 100s ago, but Main has been "waiting" for 300s
        b = self._board("waiting_main", now - 700, now - 100, waiting_since=now - 300)
        fused = cb.apply_debate_deadline_if_expired(b, now=now)
        self.assertFalse(fused)
        self.assertEqual(b.get("debate_status"), "waiting_main")

    def test_leaving_waiting_credits_pause(self) -> None:
        now = time.time()
        b = self._board("running", now - 700, now - 100, waiting_since=now - 300)
        cb.settle_debate_wait(b, now=now)
        eff = cb.effective_deadline_at(b, now=now)
        self.assertAlmostEqual(eff, (now - 100) + 300, places=1)
        self.assertIsNone(b["debate_budget"]["waiting_since"])

    def test_fuse_check_uses_effective_deadline(self) -> None:
        now = time.time()
        b = self._board("waiting_main", now - 700, now - 100, waiting_since=now - 300)
        cfg = debate_engine.DebateConfig()
        self.assertIsNone(debate_engine.check_debate_fuses(b, cfg, now=now))

    def test_record_plan_vote_transition_credits_wait(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "waitcredit"
            now = time.time()
            cb.update_blackboard(
                sid,
                {
                    "goal_summary": "g",
                    "plan_hash": "h1",
                    "plan_negotiation_round": 1,
                    "helper_plan_vote": "agree",
                    "reviewer_plan_vote": "agree",
                    "executor_plan_vote": "pending",
                    "plan_consensus": "negotiating",
                    "debate_status": "waiting_main",
                    "debate_budget": {
                        "started_at": now - 700,
                        "deadline_at": now - 100,
                        "provider_calls": 5,
                        "chars_used": 20000,
                        "waiting_since": now - 300,
                    },
                },
                base_dir=cdir,
            )
            b = cb.record_plan_vote(
                sid,
                executor_vote="agree",
                actor_role="executor",
                stance="accept",
                reasoning=["verifikasi lokal ok"],
                confidence=0.9,
                base_dir=cdir,
            )
            # Main's long wait must NOT fuse the session; consensus proceeds to gate logic
            self.assertNotEqual(b.get("debate_status"), "fused")
            self.assertNotEqual(str(b.get("debate_outcome_reason") or ""), "deadline_exceeded_idle")
            self.assertIsNone(b["debate_budget"].get("waiting_since"))


class VoteContractSignoffTests(unittest.TestCase):
    def test_contract_confirmed_merges_under_actor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "votecs"
            cb.update_blackboard(
                sid,
                {
                    "goal_summary": "g",
                    "plan_hash": "h1",
                    "plan_negotiation_round": 1,
                    "helper_plan_vote": "agree",
                    "reviewer_plan_vote": "agree",
                    "executor_plan_vote": "pending",
                    "plan_consensus": "negotiating",
                    "debate_status": "waiting_main",
                    "debate_agreed_contract": [{"type": "flag", "name": "--limit"}, {"type": "exit_code", "name": "exit_code"}],
                    "debate_contract_signoffs": {"challenger": ["--limit", "exit_code"], "helper": ["--limit", "exit_code"]},
                    "debate_verification": {"commands": ["pytest"]},
                    "debate_actor_confidence": {"challenger": 0.9, "helper": 0.9, "main": 0.9},
                    "debate_quality": {"grounded_ratio": 1.0},
                    "plan_debate_log": [{"role": "reviewer", "stance": "propose", "note": "p"}],
                },
                base_dir=cdir,
            )
            b = cb.record_plan_vote(
                sid,
                executor_vote="agree",
                actor_role="executor",
                stance="accept",
                reasoning=["ok"],
                confidence=0.92,
                contract_confirmed=["--limit", "exit_code"],
                base_dir=cdir,
            )
            self.assertEqual(sorted(b["debate_contract_signoffs"]["main"]), ["--limit", "exit_code"])
            self.assertEqual(b.get("plan_consensus"), "approved")
            self.assertEqual(b.get("debate_status"), "converged")

    def test_partial_signoff_holds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "votecs2"
            cb.update_blackboard(
                sid,
                {
                    "goal_summary": "g",
                    "plan_hash": "h1",
                    "helper_plan_vote": "agree",
                    "reviewer_plan_vote": "agree",
                    "executor_plan_vote": "pending",
                    "plan_consensus": "negotiating",
                    "debate_status": "waiting_main",
                    "debate_agreed_contract": [{"name": "--limit"}, {"name": "exit_code"}],
                    "debate_contract_signoffs": {"challenger": ["--limit", "exit_code"], "helper": ["--limit", "exit_code"]},
                    "debate_verification": {"commands": ["pytest"]},
                    "debate_actor_confidence": {"challenger": 0.9, "helper": 0.9, "main": 0.9},
                    "debate_quality": {"grounded_ratio": 1.0},
                    "plan_debate_log": [{"role": "reviewer", "stance": "propose", "note": "p"}],
                },
                base_dir=cdir,
            )
            b = cb.record_plan_vote(
                sid,
                executor_vote="agree",
                actor_role="executor",
                stance="accept",
                reasoning=["ok"],
                confidence=0.92,
                contract_confirmed=["--limit"],  # exit_code missing
                base_dir=cdir,
            )
            self.assertNotEqual(b.get("plan_consensus"), "approved")


class HookContractArgsTests(unittest.TestCase):
    def test_gate_banner_lists_contract_confirmed(self) -> None:
        from frostbyte import hook

        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "ccarg"
            cb.update_blackboard(
                sid,
                {
                    "goal_summary": "g",
                    "plan_hash": "h1",
                    "plan_negotiation_round": 1,
                    "helper_plan_vote": "agree",
                    "reviewer_plan_vote": "pending",
                    "executor_plan_vote": "pending",
                    "plan_consensus": "negotiating",
                    "debate_status": "running",
                    "debate_agreed_contract": [{"name": "--limit"}, {"name": "exit_code"}],
                },
                base_dir=cdir,
            )
            txt = hook._plan_gate_instruction(sid, cdir=cdir)
            self.assertIn("--contract-confirmed --limit", txt)
            self.assertIn("--contract-confirmed exit_code", txt)


class MemoTraceTests(unittest.TestCase):
    def test_failed_memo_records_error_token(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "memerr"
            cb.update_blackboard(sid, {"goal_summary": "g"}, base_dir=cdir)
            from frostbyte import smart_router, state_store

            orig_h = smart_router.call_helper_llm_json
            orig_r = state_store.resolve_mitm_dir
            try:
                smart_router.call_helper_llm_json = lambda *a, **k: None
                state_store.resolve_mitm_dir = lambda: cdir
                debate_engine._generate_main_memo(sid, cb.load_blackboard(sid, base_dir=cdir), base_dir=cdir)
                b = cb.load_blackboard(sid, base_dir=cdir)
                self.assertEqual(b.get("debate_memo_error"), "helper_no_json")
            finally:
                smart_router.call_helper_llm_json = orig_h
                state_store.resolve_mitm_dir = orig_r


if __name__ == "__main__":
    unittest.main()
