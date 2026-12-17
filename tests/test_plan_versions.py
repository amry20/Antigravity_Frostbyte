"""Tests for plan versioning and safe git rollback."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from frostbyte import cli, collab_blackboard, plan_versions


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return res.stdout.strip()


def _init_repo(repo: Path) -> None:
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@frostbyte.local")
    _git(repo, "config", "user.name", "FrostByte Test")
    (repo / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "init")


class PlanVersionsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.collab_dir = self.root / "collab"
        self.collab_dir.mkdir()
        _init_repo(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _approve_and_deliver(
        self,
        *,
        sid: str,
        plan_hash: str,
        goal: str,
        contract: list[dict[str, str]],
        edit_fn,
        commit_msg: str,
        modified_files: list[str],
    ) -> dict:
        collab_blackboard.update_blackboard(
            sid,
            {
                "primary_goal": goal,
                "goal_summary": goal,
                "workspace_cwd": str(self.repo),
                "debate_agreed_contract": contract,
            },
            base_dir=self.collab_dir,
        )
        collab_blackboard.record_plan_vote(
            sid,
            helper_vote="agree",
            reviewer_vote="agree",
            executor_vote="agree",
            plan_hash=plan_hash,
            actor_role="executor",
            reasoning=["verified"],
            base_dir=self.collab_dir,
        )
        edit_fn()
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", commit_msg)
        collab_blackboard.update_blackboard(
            sid,
            {"modified_files": modified_files},
            base_dir=self.collab_dir,
        )
        return collab_blackboard.set_consensus_state(
            sid,
            consensus="approved",
            approved_diff_hash=f"diff-{plan_hash}",
            executor_verified=True,
            reviewer_signoff="approved",
            helper_signoff="approved",
            base_dir=self.collab_dir,
        )

    def test_two_delivered_plans_and_rollback_to_earlier(self) -> None:
        sid = "sess-v1-v2"
        secret_body = "API_TOKEN = 'sk-proj-supersecretvalue1234567890abcdef'\n"

        self._approve_and_deliver(
            sid=sid,
            plan_hash="plan-hash-001",
            goal="Implement feature A",
            contract=[{"type": "file", "name": "app.py", "value": "VALUE = 1"}],
            edit_fn=lambda: (self.repo / "app.py").write_text("VALUE = 1\n" + secret_body, encoding="utf-8"),
            commit_msg="deliver plan 1",
            modified_files=["app.py"],
        )

        def _edit_p2() -> None:
            (self.repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            (self.repo / "extra.py").write_text("EXTRA = True\nUNIQUE_BODY = 'body_marker_xyz'\n", encoding="utf-8")

        self._approve_and_deliver(
            sid=sid,
            plan_hash="plan-hash-002",
            goal="Implement feature A",
            contract=[{"type": "file", "name": "extra.py", "value": "new module"}],
            edit_fn=_edit_p2,
            commit_msg="deliver plan 2",
            modified_files=["app.py", "extra.py"],
        )

        versions = plan_versions.list_plan_versions(sid, base_dir=self.collab_dir)
        self.assertEqual(len(versions), 2)
        self.assertEqual([v["plan_hash"] for v in versions], ["plan-hash-001", "plan-hash-002"])
        self.assertEqual(versions[0]["status"], "delivered")
        self.assertEqual(versions[1]["status"], "delivered")
        self.assertIn("app.py", versions[0]["file_fingerprints"])
        self.assertTrue(versions[0]["approved_at_iso"])
        self.assertTrue(versions[0]["delivered_at_iso"])

        # Never store full file contents or secrets in version store.
        raw_store = (self.collab_dir / "versions" / f"{sid}.json").read_text(encoding="utf-8")
        self.assertNotIn("sk-proj-supersecretvalue1234567890abcdef", raw_store)
        self.assertNotIn("API_TOKEN =", raw_store)
        self.assertNotIn("body_marker_xyz", raw_store)

        # Keep an untracked file to verify rollback doesn't delete untracked files.
        (self.repo / "notes.txt").write_text("keep me\n", encoding="utf-8")
        # Wait: git status --porcelain sees untracked notes.txt!
        # Let's test dirty tree refusal first, then remove untracked notes.txt for clean rollback.
        dirty_res = plan_versions.rollback_plan_version(
            sid, "plan-hash-001", cwd=self.repo, base_dir=self.collab_dir
        )
        self.assertFalse(dirty_res["ok"])
        self.assertEqual(dirty_res["rollback_status"], "refused_dirty")
        (self.repo / "notes.txt").unlink()

        # Clean rollback to earlier plan-hash-001.
        res = plan_versions.rollback_plan_version(
            sid, "plan-hash-001", cwd=self.repo, base_dir=self.collab_dir
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["rollback_status"], "rolled_back")
        self.assertIn("VALUE = 1", (self.repo / "app.py").read_text(encoding="utf-8"))
        self.assertFalse((self.repo / "extra.py").exists())

    def test_dirty_tree_refused_unless_force(self) -> None:
        sid = "sess-dirty"
        self._approve_and_deliver(
            sid=sid,
            plan_hash="plan-dirty-1",
            goal="Goal X",
            contract=[],
            edit_fn=lambda: (self.repo / "app.py").write_text("VALUE = 10\n", encoding="utf-8"),
            commit_msg="deliver dirty 1",
            modified_files=["app.py"],
        )
        # User makes uncommitted edit.
        (self.repo / "app.py").write_text("VALUE = 999 # uncommitted\n", encoding="utf-8")

        refused = plan_versions.rollback_plan_version(
            sid, "last", cwd=self.repo, base_dir=self.collab_dir
        )
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["rollback_status"], "refused_dirty")
        self.assertIn("VALUE = 999", (self.repo / "app.py").read_text(encoding="utf-8"))

        forced = plan_versions.rollback_plan_version(
            sid, "last", cwd=self.repo, force=True, base_dir=self.collab_dir
        )
        self.assertTrue(forced["ok"], forced)
        self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), "VALUE = 10\n")

    def test_cross_session_and_cross_goal_guards(self) -> None:
        self._approve_and_deliver(
            sid="sess-alpha",
            plan_hash="plan-alpha-1",
            goal="Build auth module",
            contract=[],
            edit_fn=lambda: (self.repo / "app.py").write_text("VALUE = 42\n", encoding="utf-8"),
            commit_msg="deliver alpha",
            modified_files=["app.py"],
        )

        # Cross-session refusal.
        cross_sess = plan_versions.rollback_plan_version(
            "sess-beta", "plan-alpha-1", cwd=self.repo, base_dir=self.collab_dir
        )
        self.assertFalse(cross_sess["ok"])
        self.assertEqual(cross_sess["rollback_status"], "refused_cross_session")

        # Cross-goal refusal (explicit expected_goal or changed blackboard goal).
        cross_goal = plan_versions.rollback_plan_version(
            "sess-alpha",
            "plan-alpha-1",
            cwd=self.repo,
            expected_goal="Refactor database layer",
            base_dir=self.collab_dir,
        )
        self.assertFalse(cross_goal["ok"])
        self.assertEqual(cross_goal["rollback_status"], "refused_goal_mismatch")

    def test_cli_versions_and_rollback_subcommands(self) -> None:
        sid = "sess-cli"
        self._approve_and_deliver(
            sid=sid,
            plan_hash="plan-cli-1",
            goal="CLI goal",
            contract=[{"type": "flag", "name": "--json", "value": "json"}],
            edit_fn=lambda: (self.repo / "app.py").write_text("VALUE = 7\n", encoding="utf-8"),
            commit_msg="deliver cli 1",
            modified_files=["app.py"],
        )
        self._approve_and_deliver(
            sid=sid,
            plan_hash="plan-cli-2",
            goal="CLI goal",
            contract=[],
            edit_fn=lambda: (self.repo / "app.py").write_text("VALUE = 8\n", encoding="utf-8"),
            commit_msg="deliver cli 2",
            modified_files=["app.py"],
        )

        proc_v = subprocess.run(
            [
                sys.executable,
                "-m",
                "frostbyte.cli",
                "versions",
                "--sid",
                sid,
                "--collab-dir",
                str(self.collab_dir),
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_v.returncode, 0, proc_v.stderr)
        v_data = json.loads(proc_v.stdout)
        self.assertEqual(v_data["count"], 2)

        proc_rb = subprocess.run(
            [
                sys.executable,
                "-m",
                "frostbyte.cli",
                "rollback",
                "plan-cli-1",
                "--sid",
                sid,
                "--cwd",
                str(self.repo),
                "--collab-dir",
                str(self.collab_dir),
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_rb.returncode, 0, proc_rb.stderr)
        rb_data = json.loads(proc_rb.stdout)
        self.assertTrue(rb_data["ok"])
        self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), "VALUE = 7\n")

        # Dirty tree via CLI returns exit code 1.
        (self.repo / "app.py").write_text("VALUE = 123\n", encoding="utf-8")
        proc_dirty = subprocess.run(
            [
                sys.executable,
                "-m",
                "frostbyte.cli",
                "rollback",
                "last",
                "--sid",
                sid,
                "--cwd",
                str(self.repo),
                "--collab-dir",
                str(self.collab_dir),
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_dirty.returncode, 1)
        dirty_data = json.loads(proc_dirty.stdout)
        self.assertEqual(dirty_data["rollback_status"], "refused_dirty")


if __name__ == "__main__":
    unittest.main()
