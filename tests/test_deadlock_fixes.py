"""Regression tests for FrostByte deadlock fixes across writes, commands, and git commit."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from frostbyte import collab_blackboard as cb
from frostbyte import hook


class TriConsensusQualityModeTests(unittest.TestCase):
    def test_quality_mode_approves_without_helper_signoff(self) -> None:
        with patch.dict(os.environ, {"FROSTBYTE_QUALITY_MODE": "1"}):
            self.assertEqual(
                cb.compute_tri_consensus(
                    {
                        "executor_verified": True,
                        "reviewer_signoff": "approved",
                        "helper_signoff": "pending",
                        "consensus": "pending",
                    }
                ),
                "approved",
            )

    def test_helper_objection_disputes_only_in_collaboration(self) -> None:
        # Verifier architecture (default): helper is retrieval-only, its
        # objection is advisory and must not dispute/block. Collaboration
        # opt-in keeps the old disputed semantics.
        with patch.dict(os.environ, {"FROSTBYTE_QUALITY_MODE": "1"}):
            self.assertEqual(
                cb.compute_tri_consensus(
                    {
                        "executor_verified": True,
                        "reviewer_signoff": "approved",
                        "helper_signoff": "objected",
                    }
                ),
                "approved",
            )
        with patch.dict(os.environ, {"FROSTBYTE_QUALITY_MODE": "1", "FROSTBYTE_ARCHITECTURE": "collaboration"}):
            self.assertEqual(
                cb.compute_tri_consensus(
                    {
                        "executor_verified": True,
                        "reviewer_signoff": "approved",
                        "helper_signoff": "objected",
                    }
                ),
                "disputed",
            )

    def test_non_quality_mode_still_requires_helper_signoff(self) -> None:
        with patch.dict(os.environ, {"FROSTBYTE_QUALITY_MODE": "0"}):
            self.assertEqual(
                cb.compute_tri_consensus(
                    {
                        "executor_verified": True,
                        "reviewer_signoff": "approved",
                        "helper_signoff": "pending",
                        "consensus": "pending",
                    }
                ),
                "pending",
            )


class RealGitCommitMatchTests(unittest.TestCase):
    def test_quoted_prose_not_treated_as_git_commit(self) -> None:
        cases = [
            'python -m frostbyte.cli plan-vote --sid abc --vote agree --reasoning "fix git commit lock"',
            'echo "git commit -m test"',
            'python -c "print(\'git commit\')"',
            'pytest -k "test_git_commit"',
            'git status; echo git commit',
        ]
        for cmd in cases:
            self.assertFalse(hook._is_real_git_commit_command(cmd), msg=f"false positive: {cmd}")

    def test_real_git_commit_detected(self) -> None:
        cases = [
            'git commit -m "fix"',
            'git -C "D:/repo" commit -m "fix"',
            'git add a.py && git commit -m "fix"',
            'GIT_AUTHOR_NAME=x git commit -m "fix"',
            'git status\ngit commit --amend',
        ]
        for cmd in cases:
            self.assertTrue(hook._is_real_git_commit_command(cmd), msg=f"missed real commit: {cmd}")


class CommitConsensusLockTests(unittest.TestCase):
    def _seed(self, cdir: Path, sid: str, **over) -> None:
        base = {
            "goal_summary": "fix deadlocks",
            "requires_post_review": True,
            "modified_files": ["src/frostbyte/hook.py"],
            "consensus": "pending",
            "executor_verified": False,
            "reviewer_signoff": "pending",
            "helper_signoff": "pending",
            "accepted_at": "",
        }
        base.update(over)
        cb.update_blackboard(sid, base, base_dir=cdir)

    def test_accept_pass_allows_commit_without_pending_signoff_deadlock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            self._seed(cdir, "accok", accepted_at="2026-12-20T03:06:50Z")
            with patch.object(cb, "resolve_collab_dir", return_value=cdir):
                self.assertIsNone(hook._check_git_commit_consensus_lock("accok", 'git commit -m "ok"'))

    def test_accept_missing_or_fail_keeps_commit_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            self._seed(cdir, "accfail", accepted_at="")
            with patch.object(cb, "resolve_collab_dir", return_value=cdir):
                res = hook._check_git_commit_consensus_lock("accfail", 'git commit -m "nope"')
            self.assertIsNotNone(res)
            self.assertEqual(res.get("decision"), "deny")

    def test_explicit_reviewer_rejection_still_blocks_even_after_accept(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            self._seed(cdir, "revrej", accepted_at="2026-12-20T03:06:50Z", reviewer_signoff="rejected")
            with patch.object(cb, "resolve_collab_dir", return_value=cdir):
                res = hook._check_git_commit_consensus_lock("revrej", 'git commit -m "nope"')
            self.assertIsNotNone(res)
            self.assertEqual(res.get("decision"), "deny")

    def test_escalation_flag_unblocks_commit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            self._seed(cdir, "esc1", escalation_flag=True, accepted_at="")
            with patch.object(cb, "resolve_collab_dir", return_value=cdir):
                self.assertIsNone(hook._check_git_commit_consensus_lock("esc1", 'git commit -m "esc"'))

    def test_plan_vote_mentioning_git_commit_not_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            self._seed(cdir, "pv1", accepted_at="")
            with patch.object(cb, "resolve_collab_dir", return_value=cdir):
                cmd = 'python -m frostbyte.cli plan-vote --sid pv1 --vote agree --reasoning "fix git commit lock"'
                self.assertIsNone(hook._check_git_commit_consensus_lock("pv1", cmd))


class StaleWriteLockEscapeHatchTests(unittest.TestCase):
    def test_stale_debate_without_live_job_releases_write_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "stale1"
            cb.update_blackboard(
                sid,
                {
                    "goal_summary": "g",
                    "plan_negotiation_round": 1,
                    "plan_consensus": "negotiating",
                    "debate_status": "waiting_main",
                    "plan_debate_log": [{"role": "reviewer", "stance": "verify", "note": "x"}],
                    "helper_plan_vote": "pending",
                    "reviewer_plan_vote": "pending",
                    "executor_plan_vote": "pending",
                    "plan_open_objections": [],
                    "pending_collab_job": {},
                },
                base_dir=cdir,
            )
            # Age board past DEFAULT_PENDING_TASK_TTL_SECONDS
            old_ts = time.time() - (cb.DEFAULT_PENDING_TASK_TTL_SECONDS + 10.0)
            bpath, _ = cb._board_paths(sid, cdir)
            import json

            data = json.loads(bpath.read_text(encoding="utf-8"))
            data["updated_at"] = old_ts
            data["created_at"] = old_ts
            bpath.write_text(json.dumps(data), encoding="utf-8")
            with patch.object(cb, "resolve_collab_dir", return_value=cdir):
                self.assertIsNone(hook._check_collab_write_lock(sid))

    def test_expired_pending_job_releases_write_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "expjob1"
            expired_ts = time.time() - (cb.DEFAULT_PENDING_TASK_TTL_SECONDS + 10.0)
            cb.update_blackboard(
                sid,
                {
                    "goal_summary": "g",
                    "plan_negotiation_round": 1,
                    "plan_consensus": "negotiating",
                    "debate_status": "running",
                    "plan_debate_log": [{"role": "reviewer", "stance": "propose", "note": "p"}],
                    "pending_collab_job": {"task_id": "t1", "status": "running", "purpose": "plan", "created_at": expired_ts},
                    "plan_open_objections": [],
                },
                base_dir=cdir,
            )
            with patch.object(cb, "resolve_collab_dir", return_value=cdir):
                self.assertIsNone(hook._check_collab_write_lock(sid))



class HelperFinishGateQualityModeTests(unittest.TestCase):
    def test_quality_mode_helper_is_not_finish_signatory(self) -> None:
        # New contract (Quality Mode default): helper retrieval-only, so a
        # pending helper signoff must NOT force_continue/deadlock finishing.
        # The deterministic frostbyte accept gate at commit is the authority.
        from frostbyte.config import Config

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cdir = root / "collab"
            cdir.mkdir()
            cb.update_blackboard(
                "qm-finish",
                {
                    "last_route": "tools",
                    "requires_post_review": True,
                    "consensus": "pending",
                    "goal_summary": "fix bug",
                    "helper_signoff": "pending",
                    "reviewer_signoff": "pending",
                    "executor_verified": False,
                    "modified_files": ["src/frostbyte/hook.py"],
                },
                base_dir=cdir,
            )
            cfg = Config(data_dir=root / "data")
            with patch.dict(
                os.environ,
                {"FROSTBYTE_COLLAB_DIR": str(cdir), "FROSTBYTE_QUALITY_MODE": "1"},
            ):
                out = hook.handle_post_invocation(
                    {
                        "conversationId": "qm-finish",
                        "modelResponse": {"parts": [{"text": "Selesai. Perbaikan diterapkan dan diverifikasi."}]},
                    },
                    config=cfg,
                )
            self.assertNotEqual(out.get("terminationBehavior"), "force_continue")


if __name__ == "__main__":
    unittest.main()
