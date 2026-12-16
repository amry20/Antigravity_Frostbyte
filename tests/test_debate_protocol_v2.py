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


if __name__ == "__main__":
    unittest.main()
