"""Regression: write-lock leaks (u13/u14/u15b) — grace window and dead-task
release must NOT open the lock while a debate is live; post-invocation net
warns on unsanctioned diffs; relay rotates proactively sooner."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from frostbyte import collab_blackboard as cb
from frostbyte import hook


def _seed(cdir: Path, sid: str, **over) -> None:
    base = {
        "goal_summary": "g",
        "plan_negotiation_round": 1,
        "helper_plan_vote": "pending",
        "reviewer_plan_vote": "pending",
        "executor_plan_vote": "pending",
        "plan_consensus": "none",
        "debate_status": "idle",
    }
    base.update(over)
    cb.update_blackboard(sid, base, base_dir=cdir)


class GraceWindowLeakTests(unittest.TestCase):
    def test_live_debate_without_plan_denies_writes(self) -> None:
        # u15b: reviewer still exploring (no plan_hash, votes pending) but the
        # debate IS live (turn recorded) -> writes must be denied, not graced.
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "leak1"
            _seed(
                cdir,
                sid,
                debate_status="running",
                plan_debate_log=[{"role": "reviewer", "stance": "need_context", "note": "reading"}],
            )
            with patch.object(cb, "resolve_collab_dir", return_value=cdir):
                res = hook._check_collab_write_lock(sid)
            self.assertIsNotNone(res)
            self.assertEqual(res.get("decision"), "deny")

    def test_no_debate_keeps_legacy_grace(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "leak2"
            _seed(cdir, sid)  # idle, empty log, round 1 but no votes/plan
            with patch.object(cb, "resolve_collab_dir", return_value=cdir):
                res = hook._check_collab_write_lock(sid)
            self.assertIsNone(res)

    def test_dead_pending_task_releases_only_when_not_live(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "leak3"
            dead_pt = {"task_id": "task_missing_x", "status": "running", "purpose": "plan", "created_at": time.time()}
            _seed(
                cdir,
                sid,
                debate_status="running",
                plan_debate_log=[{"role": "reviewer", "stance": "propose", "note": "p"}],
                pending_web_task=dead_pt,
            )
            with patch.object(cb, "resolve_collab_dir", return_value=cdir):
                res = hook._check_collab_write_lock(sid)
            self.assertIsNotNone(res)
            self.assertEqual(res.get("decision"), "deny")

    def test_approved_opens_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "leak4"
            _seed(
                cdir,
                sid,
                debate_status="converged",
                plan_consensus="approved",
                approved_plan_hash="h1",
                helper_plan_vote="agree",
                reviewer_plan_vote="agree",
                executor_plan_vote="agree",
                plan_hash="h1",
                plan_debate_log=[{"role": "reviewer", "stance": "propose", "note": "p"}],
            )
            with patch.object(cb, "resolve_collab_dir", return_value=cdir):
                res = hook._check_collab_write_lock(sid)
            self.assertIsNone(res)


class PostInvocationNetTests(unittest.TestCase):
    def test_dirty_tree_while_gate_closed_injects_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cdir = root / "collab"
            cdir.mkdir()
            ws = root / "ws"
            ws.mkdir()
            import subprocess

            subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
            subprocess.run(["git", "config", "user.email", "t@t"], cwd=ws, check=True)
            subprocess.run(["git", "config", "user.name", "t"], cwd=ws, check=True)
            (ws / "a.py").write_text("x\n", encoding="utf-8")
            subprocess.run(["git", "add", "a.py"], cwd=ws, check=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=ws, check=True)
            (ws / "new_file.py").write_text("dirty\n", encoding="utf-8")  # untracked -> dirty

            sid = "viol1"
            cb.update_blackboard(
                sid,
                {
                    "goal_summary": "g",
                    "workspace_cwd": str(ws),
                    "plan_negotiation_round": 1,
                    "debate_status": "running",
                    "plan_consensus": "none",
                    "plan_debate_log": [{"role": "reviewer", "stance": "propose", "note": "p"}],
                },
                base_dir=cdir,
            )
            payload = {
                "conversationId": sid,
                "stopReason": "END_TURN",
                "messages": [{"role": "model", "content": "done"}],
                "toolCalls": [{"name": "write_file"}],  # non-empty: skips stall logic
            }
            cfg = hook.Config(data_dir=root / "data")
            with patch.object(cb, "resolve_collab_dir", return_value=cdir):
                out = hook.handle_post_invocation(payload, config=cfg)
            inj = str(out)
            self.assertIn("Gate Violation", inj)
            b = cb.load_blackboard(sid, base_dir=cdir)
            self.assertTrue(b.get("gate_violation_files"))

            # throttled: second immediate call must not re-warn
            with patch.object(cb, "resolve_collab_dir", return_value=cdir):
                out2 = hook.handle_post_invocation(payload, config=cfg)
            self.assertNotIn("Gate Violation", str(out2))


class RotationDefaultsTests(unittest.TestCase):
    def test_proactive_defaults_lower_than_hard_cap(self) -> None:
        from frostbyte import web_relay_store

        self.assertLessEqual(web_relay_store.DEFAULT_RELAY_MAX_CHARS, 300_000)
        self.assertLessEqual(web_relay_store.DEFAULT_RELAY_MAX_TURNS, 150)
        need, reason = web_relay_store.should_rotate_relay(
            {"conversation_id": "c1", "turn_count": 0, "approx_chars": 300_001}
        )
        self.assertTrue(need)
        self.assertIn("char_limit", reason)

    def test_relay_prompt_log_trimmed(self) -> None:
        from frostbyte import debate_engine

        board = {
            "goal_summary": "g",
            "plan_debate_log": [
                {"role": "reviewer", "stance": "propose", "note": f"n{i}", "reasoning": ["r" * 300]} for i in range(10)
            ],
            "plan_consensus": "negotiating",
            "plan_hash": "h1",
        }
        p_relay = debate_engine.build_debate_prompt(board, "web_relay")
        p_helper = debate_engine.build_debate_prompt(board, "helper")
        self.assertLess(len(p_relay), len(p_helper))


if __name__ == "__main__":
    unittest.main()
