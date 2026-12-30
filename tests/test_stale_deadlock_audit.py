"""Regression tests: stale state must never deadlock FrostByte actions.

Classes covered: stale helper/reviewer sign-off after accept PASS,
fresh objection still blocks, verifier-architecture write lock open,
legacy objections lapse, stale pending job, stale session guard,
stale accepted_at cleared on edit.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from frostbyte import collab_blackboard as cb
from frostbyte import hook


class StaleStateDeadlockTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": self._tmp.name})
        self._env.start()
        os.environ.pop("FROSTBYTE_ARCHITECTURE", None)

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def _board(self, **kw):
        base = {"requires_post_review": True, "modified_files": ["x.py"]}
        base.update(kw)
        return cb.update_blackboard("s1", base)

    def test_stale_helper_objected_after_accept_does_not_block_commit(self) -> None:
        # Exact reported symptom: helper_signoff=objected (legacy, no
        # timestamp) + accept PASS + ON_TRACK summary.
        self._board(
            helper_signoff="objected",
            helper_summary="ON_TRACK | tests passed (29/29)",
            accepted_at="2026-12-20T11:00:00Z",
            accept_report={"accepted": True, "ts": "2026-12-20T11:00:00Z"},
        )
        self.assertIsNone(hook._check_git_commit_consensus_lock("s1", "git commit -m x"))

    def test_fresh_reviewer_objection_after_accept_still_blocks(self) -> None:
        acc = time.time() - 60
        import datetime

        ts = datetime.datetime.fromtimestamp(acc, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._board(accepted_at=ts, accept_report={"accepted": True, "ts": ts})
        cb.set_consensus_state("s1", consensus="disputed", reviewer_signoff="objected")
        decision = hook._check_git_commit_consensus_lock("s1", "git commit -m x")
        self.assertIsNotNone(decision)
        self.assertEqual(decision["decision"], "deny")

    def test_accept_pass_clears_stale_objection_on_board(self) -> None:
        self._board(helper_signoff="objected", reviewer_signoff="objected")
        import datetime
        ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        # accept a minute later than the objection stamp
        cb.update_blackboard(
            "s1",
            {"accepted_at": ts,
             "accept_report": {"accepted": True, "ts": ts},
             "helper_signoff_at": time.time() - 120,
             "reviewer_signoff_at": time.time() - 120},
        )
        board = cb.load_blackboard("s1")
        self.assertEqual(board["helper_signoff"], "pending")
        self.assertEqual(board["reviewer_signoff"], "pending")

    def test_commit_without_accept_still_blocks(self) -> None:
        self._board()
        decision = hook._check_git_commit_consensus_lock("s1", "git commit -m x")
        self.assertIsNotNone(decision)
        self.assertIn("accept", decision["reason"])

    def test_verifier_architecture_write_lock_open_despite_stale_votes(self) -> None:
        self._board(
            plan_hash="abc", plan_consensus="negotiating",
            helper_plan_vote="object", reviewer_plan_vote="pending",
            executor_plan_vote="pending", debate_status="active",
            plan_debate_log=[{"actor": "reviewer", "text": "old"}],
        )
        self.assertIsNone(hook._check_collab_write_lock("s1"))

    def test_legacy_objection_without_timestamp_lapses_after_accept(self) -> None:
        board = {
            "plan_open_objections": [
                {"id": "o1", "severity": "blocker", "status": "open", "raised_by": "reviewer"}
            ],
            "accepted_at": "2026-12-20T11:00:00Z",
            "accept_report": {"accepted": True, "ts": "2026-12-20T11:00:00Z"},
            "updated_at": time.time(),
        }
        self.assertEqual(cb.active_open_objections(board), [])

    def test_stale_pending_collab_job_reconciled_on_load(self) -> None:
        self._board(pending_collab_job={
            "purpose": "plan", "status": "running",
            "created_at": time.time() - 10000,
        })
        self.assertEqual(cb.load_blackboard("s1").get("pending_collab_job"), {})

    def test_stale_session_guard_streaks_lapse(self) -> None:
        state = {
            "last_edit_ts": time.time() - 10000,
            "last_tool_sig": "x", "prev_tool_sig": "x",
            "last_tool_sig_epoch": time.time() - 10000,
            "prev_tool_sig_epoch": time.time() - 10000,
            "discovery_streak": 9, "discovery_calls": {"a": {"ts": time.time() - 10000}},
            "no_diff_tool_turns": 9,
        }
        out = hook._reset_stale_session_guard(state)
        self.assertEqual(out["discovery_streak"], 0)
        self.assertEqual(out["no_diff_tool_turns"], 0)
        self.assertEqual(out["last_tool_sig"], "")

    def test_fresh_session_guard_streaks_kept(self) -> None:
        state = {
            "last_edit_ts": time.time(), "last_tool_sig": "x", "prev_tool_sig": "x",
            "last_tool_sig_epoch": time.time(), "prev_tool_sig_epoch": time.time(),
            "discovery_streak": 2, "discovery_calls": {}, "no_diff_tool_turns": 2,
        }
        self.assertEqual(hook._reset_stale_session_guard(state)["discovery_streak"], 2)

    def test_verifier_mode_no_gate_violation_warning_on_dirty_repo(self) -> None:
        self._board(
            debate_status="waiting_main",
            plan_debate_log=[{"actor": "reviewer", "text": "note"}],
            workspace_cwd=self._tmp.name,
        )
        out = hook.handle_post_invocation(
            {"conversationId": "s1", "response": "done", "toolCalls": []},
            config=hook.Config(data_dir=Path(self._tmp.name) / "data"),
        )
        joined = json.dumps(out)
        self.assertNotIn("FrostByte Gate Violation", joined)
        self.assertNotIn("plan_consensus=approved", joined)

    def test_verifier_mode_no_waiting_main_execution_brief(self) -> None:
        from frostbyte import smart_router

        self._board(
            debate_status="waiting_main",
            plan_debate_log=[{"actor": "reviewer", "text": "note"}],
        )
        fake_dec = {
            "route": "tools",
            "policy": "smart",
            "router_source": "heuristic",
            "router_model": "none",
            "router_ms": 1,
            "reason": "test",
            "requires_post_review": True,
        }
        with patch.dict(
            os.environ,
            {
                "FROSTBYTE_COLLAB_DIR": self._tmp.name,
                "FROSTBYTE_MITM_DIR": str(Path(self._tmp.name) / "mitm"),
            },
            clear=False,
        ), patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_dec), patch.object(
            smart_router, "compute_git_diff_hash", return_value=""
        ), patch.object(
            smart_router, "trigger_collab_job_async", return_value=False
        ):
            os.environ.pop("FROSTBYTE_ARCHITECTURE", None)
            os.environ.pop("PYTEST_CURRENT_TEST", None)
            out = hook.handle_pre_invocation(
                {
                    "conversationId": "s1",
                    "prompt": "fix a bug in hook.py",
                    "invocationNum": 0,
                    "workspacePath": self._tmp.name,
                },
                config=hook.Config(data_dir=Path(self._tmp.name) / "data"),
            )
        joined = json.dumps(out)
        self.assertNotIn("FrostByte Execution Brief", joined)
        self.assertNotIn("cast your plan-vote", joined)
        self.assertNotIn("do not edit until the gate approves", joined)
        self.assertIn("[FrostByte | fb_sid=s1]", joined)
        self.assertEqual(cb.architecture_mode(), "verifier")

    def test_collaboration_mode_keeps_collab_gate_wording(self) -> None:
        from frostbyte import smart_router

        fake_dec = {
            "route": "tools",
            "policy": "smart",
            "router_source": "heuristic",
            "router_model": "none",
            "router_ms": 1,
            "reason": "test",
            "requires_post_review": True,
        }
        with patch.dict(
            os.environ,
            {
                "FROSTBYTE_COLLAB_DIR": self._tmp.name,
                "FROSTBYTE_MITM_DIR": str(Path(self._tmp.name) / "mitm"),
                "FROSTBYTE_ARCHITECTURE": "collaboration",
            },
            clear=False,
        ), patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_dec), patch.object(
            smart_router, "compute_git_diff_hash", return_value=""
        ), patch.object(
            smart_router, "trigger_collab_job_async", return_value=False
        ):
            os.environ.pop("PYTEST_CURRENT_TEST", None)
            out = hook.handle_pre_invocation(
                {
                    "conversationId": "s1",
                    "prompt": "fix a bug in hook.py",
                    "invocationNum": 0,
                    "workspacePath": self._tmp.name,
                },
                config=hook.Config(data_dir=Path(self._tmp.name) / "data"),
            )
        joined = json.dumps(out)
        self.assertIn("Collab Gate: Senior Reviewer debate", joined)


if __name__ == "__main__":
    unittest.main()
