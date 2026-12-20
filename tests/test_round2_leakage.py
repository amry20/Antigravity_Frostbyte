import json
import tempfile
import unittest
from pathlib import Path

from frostbyte import collab_blackboard as cb
from frostbyte import hook


import pytest as _pytest


@_pytest.fixture(autouse=True)
def _collaboration_architecture(monkeypatch):
    """Collaboration-contract suite; production default is verifier."""
    monkeypatch.setenv("FROSTBYTE_ARCHITECTURE", "collaboration")



class Round2LeakageTests(unittest.TestCase):
    def _write_waiting_board(self, sid: str, cdir: Path, **overrides: object) -> None:
        board = cb.load_blackboard(sid, base_dir=cdir)
        board["debate_status"] = "waiting_main"
        board["plan_negotiation_round"] = 1
        board["debate_goal"] = "Test goal"
        board["goal_summary"] = "Test goal"
        board.update(overrides)
        (cdir / f"{sid}.json").write_text(json.dumps(board), encoding="utf-8")

    def test_d1_gate_instruction_compact_on_unchanged_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "r2_d1_sid"
            self._write_waiting_board(sid, cdir)

            calls = [hook._plan_gate_instruction(sid, cdir=cdir) for _ in range(5)]
            self.assertIn("STEP 1 - YOU ARE THE AUTHOR", calls[0])
            self.assertIn("STEP 2 - RESPOND TO CHALLENGERS", calls[0])
            for rep in calls[1:]:
                self.assertIn("unchanged since the last", rep)
                self.assertNotIn("STEP 1 - YOU ARE THE AUTHOR", rep)
                self.assertLess(len(rep), 350)

            total = sum(len(c) for c in calls)
            self.assertLess(total, 3368)  # >= 70% below 11228 baseline

    def test_d1_cache_invalidates_on_vote_or_objection_change(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "r2_d1_inv"
            self._write_waiting_board(sid, cdir, helper_plan_vote="pending")

            first = hook._plan_gate_instruction(sid, cdir=cdir)
            self.assertIn("STEP 2 - RESPOND TO CHALLENGERS", first)
            second = hook._plan_gate_instruction(sid, cdir=cdir)
            self.assertIn("unchanged since the last", second)

            # Changing helper_plan_vote must invalidate the hash and re-emit full gate
            self._write_waiting_board(sid, cdir, helper_plan_vote="agree")
            after_vote = hook._plan_gate_instruction(sid, cdir=cdir)
            self.assertIn("STEP 2 - RESPOND TO CHALLENGERS", after_vote)
            self.assertIn("helper=agree", after_vote)

            # Changing plan_objection_note must also invalidate the hash
            self._write_waiting_board(
                sid,
                cdir,
                helper_plan_vote="agree",
                plan_objection_note="Check edge case X",
            )
            after_note = hook._plan_gate_instruction(sid, cdir=cdir)
            self.assertIn("STEP 2 - RESPOND TO CHALLENGERS", after_note)
            self.assertIn("Check edge case X", after_note)

    def test_d2_brief_retains_long_plan_and_drops_duplicate_why(self) -> None:
        plan_text = "A" * 1400
        board = {
            "goal_summary": "Fix gate and brief",
            "debate_status": "converged",
            "plan_hash": "abc12345",
            "helper_plan_vote": "agree",
            "reviewer_plan_vote": "agree",
            "executor_plan_vote": "agree",
            "debate_verification": {"commands": ["python -m pytest -q"]},
            "debate_agreed_contract": [{"name": "c1", "value": "must pass"}],
            "plan_debate_log": [
                {
                    "actor": "main",
                    "stance": "propose",
                    "plan_hash": "abc12345",
                    "note": plan_text,
                    "reasoning": [
                        "Why: " + ("A" * 200),
                        "Distinct rationale " + ("B" * 120),
                    ],
                }
            ],
        }
        brief = cb.format_execution_brief(board)
        self.assertLessEqual(len(brief), 1600)
        self.assertIn("Verify: python -m pytest -q", brief)
        plan_lines = [ln for ln in brief.splitlines() if ln.startswith("- Plan: ")]
        self.assertEqual(len(plan_lines), 1)
        retained = len(plan_lines[0]) - len("- Plan: ")
        self.assertGreaterEqual(retained, 900)
        # Duplicate Why ("Why: AAAA...") must be dropped
        self.assertNotIn("- Why: Why: AAAA", brief)


if __name__ == "__main__":
    unittest.main()
