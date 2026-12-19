"""Regression for Debate Protocol v2: one-shot stateless providers (every
turn ships the full prompt; no persistent-chat delta mode), explicit
phase-move hints with short-turn budgets."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine


class PhaseHintTests(unittest.TestCase):
    def test_sketch_without_plan(self) -> None:
        h = debate_engine._phase_move_hint({"plan_debate_log": []})
        self.assertIn("PHASE=SKETCH", h)
        self.assertIn("Do NOT write the full artifact", h)

    def test_qa_with_open_objections(self) -> None:
        board = {
            "plan_debate_log": [{"role": "reviewer", "stance": "propose", "note": "p"}],
            "plan_open_objections": [{"id": "obj-001", "severity": "major", "status": "open"}],
        }
        h = debate_engine._phase_move_hint(board)
        self.assertIn("PHASE=QA", h)
        self.assertIn("AT MOST ONE", h)
        self.assertIn("obj-001", h)

    def test_crystallize_then_signoff(self) -> None:
        board = {"plan_debate_log": [{"role": "reviewer", "stance": "propose", "note": "p"}], "plan_open_objections": []}
        self.assertIn("PHASE=CRYSTALLIZE", debate_engine._phase_move_hint(board))
        board["debate_agreed_contract"] = [{"name": "--limit"}]
        self.assertIn("PHASE=SIGN-OFF", debate_engine._phase_move_hint(board))

    def test_challenge_and_evolve_hints_are_natural(self) -> None:
        import os
        from unittest import mock

        board = {"plan_debate_log": [{"role": "reviewer", "stance": "propose", "note": "p"}], "plan_open_objections": []}
        with mock.patch.dict(
            os.environ,
            {"FROSTBYTE_DEBATE_REQUIRE_CHALLENGE": "1", "FROSTBYTE_DEBATE_REQUIRE_REVISE": "1"},
        ):
            ch = debate_engine._phase_move_hint(board)
            self.assertIn("PHASE=CHALLENGE", ch)
            self.assertNotIn("rubber stamp", ch)
            self.assertNotIn("You MUST raise", ch)
            board["debate_objections_raised"] = 1
            ev = debate_engine._phase_move_hint(board)
            self.assertIn("PHASE=EVOLVE", ev)
            self.assertNotIn("gate blocks convergence", ev)


class PromptModeTests(unittest.TestCase):
    def _board(self, **over) -> dict:
        base = {
            "goal_summary": "rangkum edit audit",
            "plan_debate_log": [
                {"role": "reviewer", "stance": "propose", "note": "plan awal", "ts": "2026-12-16T15:00:00Z"},
            ],
            "plan_hash": "ea-v1",
            "plan_open_objections": [],
            "debate_shared_slices": [{"ref": "src/frostbyte/hook.py:1-40", "content": "def a(): ..."}],
        }
        base.update(over)
        return base

    def test_first_turn_is_full_prompt(self) -> None:
        p = debate_engine.build_debate_prompt(self._board(), "challenger")
        self.assertIn("fb.debate.turn.v1", p)
        self.assertIn("PHASE=", p)
        self.assertNotIn("DELTA turn", p)

    def test_every_turn_is_full_prompt_no_delta(self) -> None:
        # Providers are one-shot/stateless: a later turn re-ships the full
        # packet (goal, phase, schema) instead of a delta against a
        # persistent chat marker.
        board = self._board(
            plan_debate_log=[
                {"role": "reviewer", "stance": "propose", "note": "plan awal", "ts": "2026-12-16T15:00:00Z"},
                {"role": "helper", "stance": "counter", "note": "objek baru", "ts": "2026-12-16T15:01:00Z"},
            ],
        )
        for actor in ("challenger", "helper", "main"):
            p = debate_engine.build_debate_prompt(board, actor)
            self.assertIn("fb.debate.turn.v1", p, actor)
            self.assertIn("PHASE=", p, actor)
            self.assertNotIn("DELTA turn", p, actor)


class HopPromptCompactTests(unittest.TestCase):
    def test_hop_prompt_is_compact(self) -> None:
        from frostbyte.debate_providers import DebateTurnResult

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cdir = root / "collab"
            cdir.mkdir()
            ws = root / "ws"
            src = ws / "src" / "frostbyte"
            src.mkdir(parents=True)
            (src / "ledger.py").write_text("def write():\n    return 1\n\n\ndef read():\n    return 2\n", encoding="utf-8")
            sid = "hopcompact"
            cb.update_blackboard(
                sid,
                {
                    "goal_summary": "rangkum ledger",
                    "workspace_cwd": str(ws),
                    "plan_consensus": "none",
                    "debate_status": "idle",
                },
                base_dir=cdir,
            )
            prompts: list[str] = []

            class FakeChallenger:
                name = "challenger"

                def run_turn(self, prompt, *, actor="", packet=None):
                    prompts.append(prompt)
                    if len(prompts) == 1:
                        return DebateTurnResult(
                            ok=True,
                            provider="native_flash",
                            turn={
                                "schema": "fb.debate.turn.v1",
                                "actor": "challenger",
                                "stance": "need_context",
                                "plan_hash": "",
                                "summary": "NEEDS_CONTEXT: src/frostbyte/ledger.py:1-10",
                                "reasoning": ["butuh"],
                                "confidence": 0.4,
                            },
                        )
                    return DebateTurnResult(
                        ok=True,
                        provider="native_flash",
                        turn={
                            "schema": "fb.debate.turn.v1",
                            "actor": "challenger",
                            "stance": "propose",
                            "plan_hash": "hop-v1",
                            "summary": "plan",
                            "reasoning": ["r"],
                            "confidence": 0.9,
                        },
                    )

            board0 = cb.load_blackboard(sid, base_dir=cdir)
            board0 = debate_engine._maybe_prefetch_goal_context(sid, board0, debate_engine.DebateConfig(), base_dir=cdir)
            debate_engine.step_debate(
                sid,
                providers={"challenger": FakeChallenger()},
                config=debate_engine.DebateConfig(),
                actor="challenger",
                base_dir=cdir,
            )
            self.assertGreaterEqual(len(prompts), 2)
            hop = prompts[1]
            self.assertIn("Local Context Broker hop", hop)
            self.assertNotIn("Repo Map (module", hop)  # full prompt NOT re-sent
            self.assertLess(len(hop), 6000)
            self.assertIn("fb.debate.turn.v1", hop)  # minimal schema present


class RoleImpersonationTests(unittest.TestCase):
    def test_cli_rejects_reviewer_vote_without_marker(self) -> None:
        import subprocess
        import sys

        r = subprocess.run(
            [sys.executable, "-m", "frostbyte.cli", "plan-vote", "--sid", "nope12345", "--vote", "agree", "--role", "reviewer"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(r.returncode, 2)
        self.assertIn("only the executor", r.stderr)

    def test_challenger_turns_without_propose_degrade(self) -> None:
        log = [
            {"role": "reviewer", "stance": "need_context", "note": "hop1"},
            {"role": "reviewer", "stance": "need_context", "note": "hop2"},
            {"role": "reviewer", "stance": "need_context", "note": "hop3"},
            {"role": "reviewer", "stance": "counter", "note": "still no plan"},
        ]
        self.assertTrue(debate_engine._challenger_degraded(log))
        log2 = log[:3] + [{"role": "reviewer", "stance": "propose", "note": "plan"}]
        self.assertFalse(debate_engine._challenger_degraded(log2))

    def test_role_stays_proposer_until_proposal_exists(self) -> None:
        board = {
            "goal_summary": "g",
            "plan_consensus": "negotiating",
            "plan_debate_log": [
                {"role": "reviewer", "stance": "need_context", "note": "hop", "ts": "2026-12-16T15:00:00Z"},
            ],
        }
        p = debate_engine.build_debate_prompt(board, "challenger")
        self.assertIn("PROPOSER", p)
        self.assertIn("Challenger PROPOSER", p)


class RootAnchoredBranchesTests(unittest.TestCase):
    def test_branches_normalize_record_update_and_render(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "branch-tree-test"
            turn1 = {
                "schema": "fb.debate.turn.v1",
                "actor": "challenger",
                "stance": "propose",
                "plan_hash": "branch-v1",
                "summary": "Core plan with root-anchored exploration.",
                "reasoning": ["Explore adjacent angles before locking."],
                "evidence": [{"kind": "file", "ref": "src/frostbyte/debate_engine.py:384", "claim": "phase hints", "verified": True}],
                "proposed_changes": [{"file": "src/frostbyte/debate_engine.py", "symbol": "_phase_move_hint", "change": "invite branching", "verify": "pytest"}],
                "verification": {"commands": ["pytest"], "expected": ["pass"]},
                "what_if_risks": [f"risk-{i}" for i in range(5)],
                "branches": [
                    {"id": "br-1", "parent_id": "root", "angle": "ux", "idea": "Natural peer tone", "status": "open"},
                    {"id": "br-2", "parent_id": "br-1", "angle": "obs", "idea": "Tombstone pruned branches", "status": "open"},
                ],
                "confidence": 0.78,
            }
            cb.record_debate_turn(sid, turn1, base_dir=cdir)
            turn2 = {
                "schema": "fb.debate.turn.v1",
                "actor": "helper",
                "stance": "accept",
                "plan_hash": "branch-v1",
                "summary": "Graft br-1 and prune br-2.",
                "reasoning": ["Verified locally."],
                "evidence": [{"kind": "file", "ref": "src/frostbyte/debate_engine.py:384", "claim": "verified", "verified": True}],
                "what_if_risks": ["delta-risk"],
                "branches": [
                    {"id": "br-1", "parent_id": "root", "angle": "ux", "idea": "Natural peer tone", "status": "grafted"},
                    {"id": "br-2", "parent_id": "br-1", "angle": "obs", "idea": "Tombstone pruned branches", "status": "pruned"},
                ],
                "confidence": 0.92,
            }
            b = cb.record_debate_turn(sid, turn2, base_dir=cdir)
            branches = b.get("debate_idea_branches") or []
            self.assertEqual(len(branches), 2)
            self.assertEqual(branches[0]["status"], "grafted")
            self.assertEqual(branches[1]["status"], "pruned")

            pkt = cb.format_debate_packet(b)
            self.assertIn("Idea branches (root-anchored):", pkt)
            self.assertIn("br-1 <- root [ux] (grafted)", pkt)
            self.assertIn("br-2 <- br-1 [obs] (pruned)", pkt)

            log_txt = cb.format_plan_debate_log(b)
            self.assertIn("branch br-1 <- root [ux] (grafted)", log_txt)

            full_prompt = debate_engine._build_full_debate_prompt(b, "challenger")
            self.assertIn("branches", full_prompt)

    def test_open_threads_alias_and_invalid_status_clamped_to_open(self) -> None:
        norm = cb.normalize_debate_turn(
            {
                "schema": "fb.debate.turn.v1",
                "actor": "helper",
                "stance": "accept",
                "plan_hash": "alias-v1",
                "summary": "ok",
                "open_threads": [
                    {"id": "th-1", "topic": "dx", "note": "Alias test", "status": "bogus_status"},
                    "Plain string branch",
                ],
            }
        )
        self.assertEqual(len(norm["branches"]), 2)
        self.assertEqual(norm["branches"][0]["status"], "open")
        self.assertEqual(norm["branches"][0]["angle"], "dx")
        self.assertEqual(norm["branches"][1]["parent_id"], "root")


if __name__ == "__main__":
    unittest.main()
