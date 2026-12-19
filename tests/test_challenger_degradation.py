"""Regression: challenger-degradation circuit breaker in the debate scheduler
and the degraded 2-of-3 quorum escape.

Salvaged from the removed CDP-port/degradation suite: the transport tests are
gone with the web relay, but a challenger stuck in provider errors must still
hand the floor to the local actors and must not deadlock convergence.
"""

from __future__ import annotations

import unittest

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine


class ChallengerDegradationTests(unittest.TestCase):
    def _abstain(self, note: str) -> dict:
        return {"role": "reviewer", "stance": "abstain", "note": note, "confidence": 0.0}

    def test_helper_first_once_then_main(self) -> None:
        # u21: after Helper already authored the plan, a still-degraded
        # challenger must NOT get ping-ponged back to Helper - floor to Main.
        board = {
            "plan_debate_log": [
                {"role": "reviewer", "stance": "abstain", "note": "provider_error:x"},
                {"role": "reviewer", "stance": "abstain", "note": "provider_error:y"},
                {"role": "helper", "stance": "propose", "note": "plan lokal"},
                {"role": "helper", "stance": "accept", "note": "ok"},
            ],
            "plan_consensus": "negotiating",
            "plan_hash": "h1",
            "plan_open_objections": [],
            "helper_plan_vote": "agree",
            "reviewer_plan_vote": "pending",
            "executor_plan_vote": "pending",
            "debate_actor_stance": {"helper": "accept"},
            "debate_actor_confidence": {"helper": 0.95},
            "debate_quality": {"grounded_ratio": 1.0},
            "debate_verification": {"commands": ["pytest"]},
        }
        # raw routing with reviewer pending would ask challenger again; override:
        self.assertEqual(debate_engine.select_next_actor(board), "main")

    def test_two_provider_errors_degrade(self) -> None:
        log = [
            {"role": "reviewer", "stance": "propose", "note": "p"},
            self._abstain("provider_error:native_flash_timed_out"),
            self._abstain("provider_error:native_flash_timed_out"),
        ]
        self.assertTrue(debate_engine._challenger_degraded(log))

    def test_single_error_not_degraded(self) -> None:
        log = [{"role": "reviewer", "stance": "propose", "note": "p"}, self._abstain("provider_error:x")]
        self.assertFalse(debate_engine._challenger_degraded(log))

    def test_success_resets_streak(self) -> None:
        log = [
            self._abstain("provider_error:x"),
            self._abstain("provider_error:x"),
            {"role": "reviewer", "stance": "accept", "note": "ok", "confidence": 0.9},
        ]
        self.assertFalse(debate_engine._challenger_degraded(log))

    def test_scheduler_overrides_challenger_with_helper(self) -> None:
        # raw routing: stale reviewer `object` vote -> challenger re-vote...
        board = {
            "plan_debate_log": [
                {"role": "reviewer", "stance": "propose", "note": "p"},
                self._abstain("provider_error:native_flash_timed_out"),
                self._abstain("provider_error:native_flash_timed_out"),
            ],
            "plan_consensus": "negotiating",
            "plan_hash": "h1",
            "plan_open_objections": [],
            "helper_plan_vote": "agree",
            "reviewer_plan_vote": "object",
            "executor_plan_vote": "agree",
            "debate_actor_stance": {"challenger": "counter", "helper": "accept", "main": "accept"},
            "debate_actor_confidence": {"challenger": 0.9, "helper": 0.9, "main": 0.9},
            "debate_quality": {"grounded_ratio": 1.0},
            "debate_verification": {"commands": ["pytest"]},
        }
        self.assertEqual(debate_engine._select_next_actor_raw(board), "challenger")
        self.assertEqual(debate_engine.select_next_actor(board), "helper")
        # challenger degraded + helper unavailable: proceed with Main
        # (executor) rather than looping on a dead provider.
        self.assertEqual(
            debate_engine.select_next_actor(board, available_actors={"challenger", "main"}),
            "main",
        )


class DegradedQuorumTests(unittest.TestCase):
    def _board(self, *, challenger_errors: bool) -> dict:
        log = [
            {"role": "helper", "stance": "accept", "note": "verified", "confidence": 0.92, "contract_confirmed": ["--json"]},
        ]
        if challenger_errors:
            log += [
                {"role": "reviewer", "stance": "abstain", "note": "provider_error:x", "confidence": 0.0},
                {"role": "reviewer", "stance": "abstain", "note": "provider_error:y", "confidence": 0.0},
            ]
        return {
            "plan_debate_log": log,
            "plan_open_objections": [],
            "debate_actor_stance": {"helper": "accept", "main": "accept"},
            "helper_plan_vote": "agree",
            "reviewer_plan_vote": "pending",
            "executor_plan_vote": "agree",
            "debate_agreed_contract": [{"name": "--json"}],
            "debate_contract_signoffs": {"helper": ["--json"], "main": ["--json"]},
            "debate_actor_confidence": {"helper": 0.92, "main": 0.92},
            "debate_unverified_claims": {"helper": [], "main": []},
            "debate_quality": {"grounded_ratio": 1.0},
            "debate_verification": {"commands": ["pytest"]},
        }

    def test_degraded_challenger_waived_by_quorum(self) -> None:
        # Challenger stuck in provider errors + helper & main solid with full
        # contract sign-offs -> 2-of-3 quorum must converge, not hang.
        board = self._board(challenger_errors=True)
        conv = cb.compute_debate_convergence(board)
        self.assertEqual(conv, "converged")
        self.assertEqual((board.get("debate_degraded_quorum") or {}).get("actor"), "challenger")

    def test_no_waiver_without_error_streak(self) -> None:
        # Reviewer merely silent (no provider-error streak) -> NO waiver: its
        # contract sign-off is still demanded (fail-closed).
        board = self._board(challenger_errors=False)
        self.assertEqual(cb.compute_debate_convergence(dict(board)), "contract_unconfirmed")


if __name__ == "__main__":
    unittest.main()
