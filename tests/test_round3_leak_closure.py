"""Round 3 leak closure tests: D1 (web_relay mid_task_check pull-only) & D2 (executor gate compact slices)."""

from __future__ import annotations

import pathlib
import tempfile
import unittest
from unittest.mock import patch

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine, hook, smart_router, web_relay_client


def _make_board_with_3_slices(cdir: pathlib.Path, sid: str) -> dict:
    cb.update_blackboard(
        sid,
        {
            "debate_status": "running",
            "plan_hash": "abc123",
            "goal_summary": "Test goal",
            "debate_shared_slices": [
                {"ref": "src/a.py:1-50", "content": "A" * 700},
                {"ref": "src/b.py:1-50", "content": "B" * 700},
                {"ref": "src/c.py:1-50", "content": "C" * 700},
            ],
        },
        base_dir=cdir,
    )
    return cb.load_blackboard(sid, base_dir=cdir)


class TestRound3LeakClosure(unittest.TestCase):
    def test_d1_web_relay_mid_task_check_is_pull_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = pathlib.Path(td) / "collab"
            rdir = pathlib.Path(td) / "relay"
            cdir.mkdir(parents=True)
            rdir.mkdir(parents=True)
            sid = "11111111-2222-3333-4444-555555555555"
            with (
                patch.object(
                    web_relay_client,
                    "start_background_turn",
                    return_value={"task_id": "task_r3_mid", "status": "running"},
                ),
                patch.object(
                    web_relay_client,
                    "wait_for_task",
                    return_value={
                        "task_id": "task_r3_mid",
                        "status": "completed",
                        "display_text": "WATCH_OUT: check slice compaction.",
                    },
                ),
            ):
                smart_router.run_collab_job(
                    {
                        "session_key": sid,
                        "purpose": "mid_task_check",
                        "prompt": "diff",
                        "collab_dir": str(cdir),
                        "relay_dir": str(rdir),
                    }
                )
            self.assertIsNone(cb.pop_next_advisory_note(sid, base_dir=cdir))
            notes = cb.pull_advisory_notes(sid, purpose="mid_task_check", base_dir=cdir)
            self.assertEqual(len(notes), 1)
            self.assertTrue(notes[0]["pull_only"])
            self.assertEqual(notes[0]["source"], "web_relay")
            self.assertEqual(float(notes[0]["ttl_sec"]), 180.0)
            self.assertIn("WATCH_OUT", notes[0]["text"])
            board = cb.load_blackboard(sid, base_dir=cdir)
            self.assertIn("WATCH_OUT", str(board.get("reviewer_summary") or ""))

    def test_d2_executor_gate_uses_compact_slices_while_relay_keeps_full(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = pathlib.Path(td)
            sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
            board = _make_board_with_3_slices(cdir, sid)
            p_full = cb.format_debate_packet(board)
            p_comp = cb.format_debate_packet(board, compact=True)
            gate = hook._plan_gate_instruction(sid, cdir=cdir)

            self.assertNotIn("A" * 50, p_comp)
            self.assertNotIn("A" * 50, gate)
            self.assertNotIn("B" * 50, gate)
            self.assertNotIn("C" * 50, gate)
            self.assertIn("src/a.py:1-50", gate)
            self.assertIn("src/b.py:1-50", gate)
            self.assertIn("src/c.py:1-50", gate)
            self.assertLess(len(p_comp), len(p_full))
            self.assertLess(len(gate), 3000)

            # Relay packet: only the slice under discussion (or the latest one when
            # nothing is referenced) keeps its body; older slices become handles.
            self.assertIn("C" * 600, p_full)
            self.assertNotIn("A" * 700, p_full)
            self.assertIn("src/a.py:1-50 [sha256:", p_full)
            self.assertGreater(len(p_full), len(p_comp))
            de_src = pathlib.Path(debate_engine.__file__).read_text(encoding="utf-8")
            self.assertIn("format_debate_packet(board)", de_src)

    def test_d2_compact_preserves_objections_and_contract(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = pathlib.Path(td)
            sid = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
            cb.update_blackboard(
                sid,
                {
                    "debate_status": "running",
                    "plan_hash": "def456",
                    "goal_summary": "Contract test",
                    "plan_open_objections": [
                        {
                            "id": "obj-1",
                            "severity": "blocker",
                            "status": "open",
                            "claim": "Must keep lock guard",
                            "evidence_ref": "src/a.py:10",
                            "requested_change": "Restore guard",
                        }
                    ],
                    "debate_agreed_contract": [
                        {"type": "invariant", "name": "no_push_midcheck", "value": "true"}
                    ],
                    "debate_shared_slices": [
                        {"ref": "src/a.py:1-50", "content": "X" * 700},
                    ],
                },
                base_dir=cdir,
            )
            board = cb.load_blackboard(sid, base_dir=cdir)
            gate = hook._plan_gate_instruction(sid, cdir=cdir)
            self.assertIn("obj-1", gate)
            self.assertIn("Must keep lock guard", gate)
            self.assertIn("no_push_midcheck", gate)
            self.assertNotIn("X" * 50, gate)


if __name__ == "__main__":
    unittest.main()
