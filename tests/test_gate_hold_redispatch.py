"""Regression tests: immediate gate-hold re-dispatch and mid-check diff baseline.

Live session cb830521 showed two gaps:
1. After unanimous votes the quality gate held approval (helper conf 0.84 +
   unverified claim), but nothing re-dispatched a targeted verification turn —
   the helper turn only happened ~3 minutes later via an unrelated cycle.
2. With a clean working tree, pack_git_diff_context fell back to HEAD~1..HEAD,
   so the mid-task Helper judged the previous commit (unrelated baseline work)
   against the current goal and raised a false WATCH_OUT.
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from frostbyte import collab_blackboard as cb
from frostbyte import hook
from frostbyte import smart_router


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=15,
    )


class PackGitDiffBaselineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        _git(self.repo, "init", "-q")
        (self.repo / "a.txt").write_text("v1\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "c1")
        (self.repo / "a.txt").write_text("v2\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "c2")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_clean_tree_without_fallback_returns_empty(self) -> None:
        txt, files = smart_router.pack_git_diff_context(cwd=self.repo, include_last_commit=False)
        self.assertEqual(txt, "")
        self.assertEqual(files, [])

    def test_clean_tree_default_still_falls_back_to_last_commit(self) -> None:
        txt, files = smart_router.pack_git_diff_context(cwd=self.repo)
        self.assertIn("a.txt", txt)
        self.assertTrue(files)

    def test_dirty_tree_uses_working_diff_regardless(self) -> None:
        (self.repo / "a.txt").write_text("v3-wip\n", encoding="utf-8")
        txt1, _ = smart_router.pack_git_diff_context(cwd=self.repo, include_last_commit=False)
        txt2, _ = smart_router.pack_git_diff_context(cwd=self.repo)
        self.assertIn("v3-wip", txt1)
        self.assertIn("v3-wip", txt2)


class GateHoldRedispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name)
        self.sid = "gate-hold-test"
        cb.update_blackboard(
            self.sid,
            {
                "goal_summary": "test goal",
                "plan_consensus": "negotiating",
                "plan_hash": "h1",
                "debate_status": "low_confidence",
                "helper_plan_vote": "agree",
                "reviewer_plan_vote": "agree",
                "executor_plan_vote": "agree",
            },
            base_dir=self.cdir,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_gate_hold_dispatches_targeted_debate_job(self) -> None:
        board = cb.load_blackboard(self.sid, base_dir=self.cdir)
        with mock.patch.object(smart_router, "trigger_collab_job_async", return_value=True) as m:
            ok = hook._maybe_redispatch_gate_hold(self.sid, cdir=self.cdir, board=board, ws_cwd=self.cdir)
        self.assertTrue(ok)
        self.assertEqual(m.call_count, 1)
        job = m.call_args[0][0]
        self.assertEqual(job["purpose"], "plan")
        self.assertTrue(job["debate_enabled"])
        self.assertEqual(job["session_key"], self.sid)
        b2 = cb.load_blackboard(self.sid, base_dir=self.cdir)
        self.assertGreater(float(b2.get("debate_gate_redispatch_at") or 0), 0)
        self.assertEqual((b2.get("pending_collab_job") or {}).get("status"), "running")
        self.assertEqual((b2.get("pending_collab_job") or {}).get("purpose"), "plan")

    def test_throttle_blocks_immediate_second_dispatch(self) -> None:
        board = cb.load_blackboard(self.sid, base_dir=self.cdir)
        with mock.patch.object(smart_router, "trigger_collab_job_async", return_value=True) as m:
            hook._maybe_redispatch_gate_hold(self.sid, cdir=self.cdir, board=board, ws_cwd=self.cdir)
            board2 = cb.load_blackboard(self.sid, base_dir=self.cdir)
            ok2 = hook._maybe_redispatch_gate_hold(self.sid, cdir=self.cdir, board=board2, ws_cwd=self.cdir)
        self.assertFalse(ok2)
        self.assertEqual(m.call_count, 1)

    def test_running_pending_task_blocks_dispatch(self) -> None:
        cb.update_blackboard(
            self.sid,
            {"pending_collab_job": {"purpose": "plan", "prompt_preview": "p",
                                    "hops_used": 1, "max_hops": 5, "status": "running"}},
            base_dir=self.cdir,
        )
        board = cb.load_blackboard(self.sid, base_dir=self.cdir)
        with mock.patch.object(smart_router, "trigger_collab_job_async", return_value=True) as m:
            ok = hook._maybe_redispatch_gate_hold(self.sid, cdir=self.cdir, board=board, ws_cwd=self.cdir)
        self.assertFalse(ok)
        m.assert_not_called()

    def test_non_unanimous_votes_block_dispatch(self) -> None:
        cb.update_blackboard(self.sid, {"helper_plan_vote": "pending"}, base_dir=self.cdir)
        board = cb.load_blackboard(self.sid, base_dir=self.cdir)
        with mock.patch.object(smart_router, "trigger_collab_job_async", return_value=True) as m:
            ok = hook._maybe_redispatch_gate_hold(self.sid, cdir=self.cdir, board=board, ws_cwd=self.cdir)
        self.assertFalse(ok)
        m.assert_not_called()

    def test_failed_dispatch_clears_pending_marker(self) -> None:
        board = cb.load_blackboard(self.sid, base_dir=self.cdir)
        with mock.patch.object(smart_router, "trigger_collab_job_async", return_value=False):
            ok = hook._maybe_redispatch_gate_hold(self.sid, cdir=self.cdir, board=board, ws_cwd=self.cdir)
        self.assertFalse(ok)
        b2 = cb.load_blackboard(self.sid, base_dir=self.cdir)
        pt = b2.get("pending_collab_job") or {}
        self.assertNotEqual(pt.get("status"), "running")


if __name__ == "__main__":
    unittest.main()