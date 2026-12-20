"""Regression (u18 leak): gate sid fallback when native write payloads omit the
conversation id — resolve the single active gate-closed board instead of
skipping the lock check entirely."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from frostbyte import collab_blackboard as cb
from frostbyte import hook


import pytest as _pytest


@_pytest.fixture(autouse=True)
def _collaboration_architecture(monkeypatch):
    """Collaboration-contract suite; production default is verifier."""
    monkeypatch.setenv("FROSTBYTE_ARCHITECTURE", "collaboration")



def _board(cdir: Path, sid: str, **over) -> None:
    base = {
        "goal_summary": "g",
        "plan_hash": "h1",
        "plan_negotiation_round": 1,
        "helper_plan_vote": "agree",
        "reviewer_plan_vote": "pending",
        "executor_plan_vote": "pending",
        "plan_consensus": "negotiating",
        "debate_status": "running",
        "plan_debate_log": [{"role": "reviewer", "stance": "propose", "note": "p"}],
    }
    base.update(over)
    cb.update_blackboard(sid, base, base_dir=cdir)


class GateSidFallbackTests(unittest.TestCase):
    def test_explicit_sid_passes_through(self) -> None:
        self.assertEqual(hook._resolve_gate_sid({}, "given-sid", "write_file"), "given-sid")

    def test_single_active_closed_board_resolved(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td) / "collab"
            cdir.mkdir()
            _board(cdir, "solo1234")
            with patch.object(cb, "resolve_collab_dir", return_value=cdir), patch.dict(os.environ, {"PYTEST_CURRENT_TEST": ""}):
                got = hook._resolve_gate_sid({"tool": "x"}, "", "write_file")
            self.assertEqual(got, "solo1234")

    def test_ambiguous_boards_not_guessed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td) / "collab"
            cdir.mkdir()
            _board(cdir, "board111")
            _board(cdir, "board222")
            with patch.object(cb, "resolve_collab_dir", return_value=cdir), patch.dict(os.environ, {"PYTEST_CURRENT_TEST": ""}):
                got = hook._resolve_gate_sid({"tool": "x"}, "", "write_file")
            self.assertEqual(got, "")

    def test_approved_board_is_not_a_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td) / "collab"
            cdir.mkdir()
            _board(
                cdir,
                "appr1234",
                debate_status="converged",
                plan_consensus="approved",
                approved_plan_hash="h1",
                reviewer_plan_vote="agree",
                executor_plan_vote="agree",
            )
            with patch.object(cb, "resolve_collab_dir", return_value=cdir), patch.dict(os.environ, {"PYTEST_CURRENT_TEST": ""}):
                got = hook._resolve_gate_sid({"tool": "x"}, "", "write_file")
            self.assertEqual(got, "")

    def test_write_tool_denied_via_fallback_sid(self) -> None:
        # End-to-end: empty sid in payload must still DENY via fallback board.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cdir = root / "collab"
            cdir.mkdir()
            _board(cdir, "denyfall")
            with patch.object(cb, "resolve_collab_dir", return_value=cdir), patch.dict(os.environ, {"PYTEST_CURRENT_TEST": ""}):
                res = hook._check_collab_write_lock(hook._resolve_gate_sid({}, "", "write_file"))
            self.assertIsNotNone(res)
            self.assertEqual(res.get("decision"), "deny")


class NestedToolCallSidTests(unittest.TestCase):
    def test_sid_from_nested_toolcall(self) -> None:
        # u19 live shape: top-level keys are only hookEventName + toolCall
        payload = {"hookEventName": "PreToolUse", "toolCall": {"sessionId": "b0aced28-fffa-48f5", "name": "write_file"}}
        self.assertEqual(hook._valid_session_id(payload), "b0aced28-fffa-48f5")

    def test_top_level_still_wins(self) -> None:
        payload = {"conversationId": "top-level-id-1", "toolCall": {"sessionId": "nested-id-2222"}}
        self.assertEqual(hook._valid_session_id(payload), "top-level-id-1")

    def test_invalid_shape_empty(self) -> None:
        self.assertEqual(hook._valid_session_id({"hookEventName": "PreToolUse", "toolCall": {"name": "write_file"}}), "")


    def test_two_same_workspace_boards_pick_newest(self) -> None:
        # u22: abandoned u21 board + live u22 board share one workspace; the
        # write target path must resolve to the NEWEST gate-closed board.
        import os as _os
        import time as _time

        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            ws = str(cdir / "proj")
            _board(cdir, "oldboard01", workspace_cwd=ws)
            _board(cdir, "newboard02", workspace_cwd=ws)
            now = _time.time()
            _os.utime(cdir / "oldboard01.json", (now - 600, now - 600))
            _os.utime(cdir / "newboard02.json", (now, now))
            payload = {"toolCall": {"args": {"Path": ws + "/src/x.py"}}}
            with patch.object(cb, "resolve_collab_dir", return_value=cdir), patch.dict(os.environ, {"PYTEST_CURRENT_TEST": ""}):
                got = hook._resolve_gate_sid(payload, "", "write_file")
            self.assertEqual(got, "newboard02")

    def test_other_workspace_not_matched(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            _board(cdir, "wsboard01", workspace_cwd=str(cdir / "projA"))
            payload = {"toolCall": {"args": {"Path": str(cdir / "projB" / "x.py")}}}
            # path known but belongs to another project -> NEVER gate it with
            # this repo's board (no guessing).
            with patch.object(cb, "resolve_collab_dir", return_value=cdir), patch.dict(os.environ, {"PYTEST_CURRENT_TEST": ""}):
                got = hook._resolve_gate_sid(payload, "", "write_file")
            self.assertEqual(got, "")


if __name__ == "__main__":
    unittest.main()
