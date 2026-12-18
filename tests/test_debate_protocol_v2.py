"""Regression for Debate Protocol v2: fresh chat per debate (relay rotation),
delta-context prompts for the persistent relay chat, and explicit phase-move
hints with short-turn budgets."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine
from frostbyte import web_relay_store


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
            "debate_relay_gen": 7,
        }
        base.update(over)
        return base

    def test_first_turn_is_full_prompt(self) -> None:
        p = debate_engine.build_debate_prompt(self._board(), "web_relay")
        self.assertIn("fb.debate.turn.v1", p)
        self.assertIn("PHASE=", p)
        self.assertNotIn("DELTA turn", p)

    def test_marker_enables_delta(self) -> None:
        board = self._board(
            debate_ctx_marker={
                "gen": 7,
                "last_ts": "2026-12-16T14:59:00Z",
                "refs": ["src/frostbyte/hook.py:1-40"],
            },
            plan_debate_log=[
                {"role": "reviewer", "stance": "propose", "note": "plan awal", "ts": "2026-12-16T15:00:00Z"},
                {"role": "helper", "stance": "counter", "note": "objek baru", "ts": "2026-12-16T15:01:00Z"},
            ],
        )
        p = debate_engine.build_debate_prompt(board, "web_relay")
        self.assertIn("DELTA turn", p)
        self.assertIn("helper counter", p)
        self.assertNotIn("Repo Map (module", p)  # not re-sent
        self.assertNotIn("src/frostbyte/hook.py:1-40", p)  # already-delivered slice not repeated
        self.assertLess(len(p), 1500)

    def test_gen_change_falls_back_to_full(self) -> None:
        board = self._board(
            debate_relay_gen=8,
            debate_ctx_marker={"gen": 7, "last_ts": "2026-12-16T14:59:00Z", "refs": []},
        )
        p = debate_engine.build_debate_prompt(board, "web_relay")
        self.assertNotIn("DELTA turn", p)
        self.assertIn("PHASE=", p)

    def test_helper_and_main_never_delta(self) -> None:
        board = self._board(debate_ctx_marker={"gen": 7, "last_ts": "2026-12-16T14:59:00Z", "refs": []})
        self.assertNotIn("DELTA turn", debate_engine.build_debate_prompt(board, "helper"))


class SyncRelayChatTests(unittest.TestCase):
    class FakeProv:
        relay_id = "ws_test123"
        relay_dir = None

    def test_rotates_once_for_new_debate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "protv2"
            cb.update_blackboard(sid, {"goal_summary": "g"}, base_dir=cdir)
            rotations: list[dict] = []

            def fake_rotate(rid, *, summary, reason, base_dir=None, account_id=None):
                rotations.append({"rid": rid, "reason": reason})
                return {"generation": 8}

            with patch.object(web_relay_store, "load_relay", return_value={"generation": 7}), patch.object(
                web_relay_store, "rotate_relay_session", fake_rotate
            ):
                board = cb.load_blackboard(sid, base_dir=cdir)
                board = debate_engine._sync_relay_chat(sid, board, {"web_relay": self.FakeProv()}, base_dir=cdir)
                self.assertEqual(len(rotations), 1)
                self.assertEqual(rotations[0]["reason"], "debate_start")
                self.assertEqual(board.get("debate_relay_gen"), 8)
                self.assertEqual(board.get("debate_start_gen"), 7)
                # second call: relay already has a turn -> no re-rotation
                board["plan_debate_log"] = [{"role": "reviewer", "stance": "propose", "note": "p"}]
                board = debate_engine._sync_relay_chat(sid, board, {"web_relay": self.FakeProv()}, base_dir=cdir)
                self.assertEqual(len(rotations), 1)

    def test_gen_change_clears_marker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "protv2b"
            cb.update_blackboard(
                sid,
                {
                    "goal_summary": "g",
                    "debate_relay_gen": 5,
                    "debate_ctx_marker": {"gen": 5, "last_ts": "x", "refs": []},
                    "debate_start_gen": 5,
                    "plan_debate_log": [{"role": "reviewer", "stance": "propose", "note": "p"}],
                },
                base_dir=cdir,
            )
            with patch.object(web_relay_store, "load_relay", return_value={"generation": 9}):
                board = cb.load_blackboard(sid, base_dir=cdir)
                board = debate_engine._sync_relay_chat(sid, board, {"web_relay": self.FakeProv()}, base_dir=cdir)
                self.assertEqual(board.get("debate_relay_gen"), 9)
                self.assertEqual(board.get("debate_ctx_marker") or {}, {})

    def test_no_relay_id_noop(self) -> None:
        class Bare:
            relay_id = ""
            relay_dir = None

        board = {"goal_summary": "g"}
        out = debate_engine._sync_relay_chat("s", board, {"web_relay": Bare()})
        self.assertIs(out, board)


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

            class FakeWeb:
                name = "web_relay"
                relay_id = ""
                relay_dir = None

                def run_turn(self, prompt, *, actor="", packet=None):
                    prompts.append(prompt)
                    if len(prompts) == 1:
                        return DebateTurnResult(
                            ok=True,
                            provider="web_relay",
                            turn={
                                "schema": "fb.debate.turn.v1",
                                "actor": "web_relay",
                                "stance": "need_context",
                                "plan_hash": "",
                                "summary": "NEEDS_CONTEXT: src/frostbyte/ledger.py:1-10",
                                "reasoning": ["butuh"],
                                "confidence": 0.4,
                            },
                        )
                    return DebateTurnResult(
                        ok=True,
                        provider="web_relay",
                        turn={
                            "schema": "fb.debate.turn.v1",
                            "actor": "web_relay",
                            "stance": "propose",
                            "plan_hash": "hop-v1",
                            "summary": "plan",
                            "reasoning": ["r"],
                            "confidence": 0.9,
                        },
                    )

            board0 = cb.load_blackboard(sid, base_dir=cdir)
            board0 = debate_engine._maybe_prefetch_goal_context(sid, board0, debate_engine.DebateConfig(), base_dir=cdir)
            cb.update_blackboard(sid, {"debate_ctx_marker": {}}, base_dir=cdir)
            debate_engine.step_debate(
                sid,
                providers={"web_relay": FakeWeb()},
                config=debate_engine.DebateConfig(),
                actor="web_relay",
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

    def test_relay_turns_without_propose_degrade(self) -> None:
        log = [
            {"role": "reviewer", "stance": "need_context", "note": "hop1"},
            {"role": "reviewer", "stance": "need_context", "note": "hop2"},
            {"role": "reviewer", "stance": "need_context", "note": "hop3"},
            {"role": "reviewer", "stance": "counter", "note": "still no plan"},
        ]
        self.assertTrue(debate_engine._relay_degraded(log))
        log2 = log[:3] + [{"role": "reviewer", "stance": "propose", "note": "plan"}]
        self.assertFalse(debate_engine._relay_degraded(log2))

    def test_role_stays_proposer_until_proposal_exists(self) -> None:
        board = {
            "goal_summary": "g",
            "plan_consensus": "negotiating",
            "plan_debate_log": [
                {"role": "reviewer", "stance": "need_context", "note": "hop", "ts": "2026-12-16T15:00:00Z"},
            ],
        }
        p = debate_engine.build_debate_prompt(board, "web_relay")
        self.assertIn("PROPOSER", p)
        self.assertNotIn("Web Relay CHALLENGER", p)


class RootAnchoredBranchesTests(unittest.TestCase):
    def test_branches_normalize_record_update_and_render(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "branch-tree-test"
            turn1 = {
                "schema": "fb.debate.turn.v1",
                "actor": "web_relay",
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

            full_prompt = debate_engine._build_full_debate_prompt(b, "web_relay")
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
