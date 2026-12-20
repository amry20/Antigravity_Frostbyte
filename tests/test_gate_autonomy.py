"""Regression: the no-diff circuit breaker must NOT fire while the pre-execution
gate is closed (zero-diff is the designed state then), and gate denies must
instruct autonomy (no 'ask the user to reply')."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from frostbyte import collab_blackboard as cb
from frostbyte import hook
from frostbyte.config import Config


import pytest as _pytest


@_pytest.fixture(autouse=True)
def _collaboration_architecture(monkeypatch):
    """Collaboration-contract suite; production default is verifier."""
    monkeypatch.setenv("FROSTBYTE_ARCHITECTURE", "collaboration")



def _cfg(root: Path) -> Config:
    import dataclasses

    return dataclasses.replace(Config(data_dir=root / "data"), guard_tool_loops=True, guard_max_no_diff_turns=2)


def _calls(cfg: Config, sid: str, ws: Path, n: int):
    out = []
    for i in range(n):
        out.append(
            hook._check_consecutive_tool_and_diff_circuit(
                cfg,
                sid=sid,
                tool_name="run_command",
                args={"command": f"cmd /c echo step{i}"},
                payload={"cwd": str(ws)},
            )
        )
    return out


class NoDiffBreakerGateTests(unittest.TestCase):
    def test_breaker_suppressed_while_gate_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cdir = root / "collab"
            cdir.mkdir()
            ws = root / "ws"
            ws.mkdir()
            sid = "ndc1"
            cb.update_blackboard(
                sid,
                {
                    "goal_summary": "rangkum audit edit",
                    "workspace_cwd": str(ws),
                    "plan_negotiation_round": 1,
                    "plan_consensus": "negotiating",
                    "debate_status": "running",
                    "plan_debate_log": [{"role": "reviewer", "stance": "propose", "note": "p"}],
                    "helper_plan_vote": "agree",
                    "reviewer_plan_vote": "pending",
                    "executor_plan_vote": "pending",
                },
                base_dir=cdir,
            )
            with patch.object(cb, "resolve_collab_dir", return_value=cdir):
                results = _calls(_cfg(root), sid, ws, 6)
            self.assertFalse(any(r and "Circuit breaker" in str(r.get("reason", "")) for r in results))

    def test_breaker_still_fires_on_identical_loop_without_debate(self) -> None:
        # Contract updated 2026-12-20: only an identical repeated call is a
        # loop. Varied read-only analysis must never trip the breaker.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cdir = root / "collab"
            cdir.mkdir()
            ws = root / "ws"
            ws.mkdir()
            sid = "ndc2"
            cb.update_blackboard(
                sid,
                {"goal_summary": "g", "workspace_cwd": str(ws), "debate_status": "idle"},
                base_dir=cdir,
            )
            cfg = _cfg(root)
            with patch.object(cb, "resolve_collab_dir", return_value=cdir):
                results = [
                    hook._check_consecutive_tool_and_diff_circuit(
                        cfg,
                        sid=sid,
                        tool_name="run_command",
                        args={"command": "python scripts/compare_v18_v17.py"},
                        payload={"cwd": str(ws)},
                    )
                    for _ in range(6)
                ]
            self.assertTrue(any(r and "Circuit breaker" in str(r.get("reason", "")) for r in results))

    def test_varied_readonly_analysis_never_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cdir = root / "collab"
            cdir.mkdir()
            ws = root / "ws"
            ws.mkdir()
            sid = "ndc3"
            cb.update_blackboard(
                sid,
                {"goal_summary": "g", "workspace_cwd": str(ws), "debate_status": "idle"},
                base_dir=cdir,
            )
            cfg = _cfg(root)
            cmds = [
                "python scripts/compare_v18_v17.py --scores",
                "python scripts/compare_v18_v17.py --ratio",
                "python scripts/compare_v18_v17.py --citations",
                "python -m pytest -q",
                "git status",
                "python scripts/summarize.py reports/bench_native_v18.jsonl",
                "python scripts/summarize.py reports/bench_native_v17.jsonl",
                "cmd /c echo closing",
            ]
            with patch.object(cb, "resolve_collab_dir", return_value=cdir):
                results = [
                    hook._check_consecutive_tool_and_diff_circuit(
                        cfg,
                        sid=sid,
                        tool_name="run_command",
                        args={"command": c},
                        payload={"cwd": str(ws)},
                    )
                    for c in cmds
                ]
            self.assertFalse(any(r and "Circuit breaker" in str(r.get("reason", "")) for r in results))


class DenyAutonomyTextTests(unittest.TestCase):
    def test_consent_deny_instructs_stay_autonomous(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "autotxt"
            cb.update_blackboard(
                sid,
                {
                    "goal_summary": "g",
                    "plan_hash": "h1",
                    "plan_negotiation_round": 1,
                    "helper_plan_vote": "agree",
                    "reviewer_plan_vote": "pending",
                    "executor_plan_vote": "pending",
                    "plan_consensus": "negotiating",
                    "debate_status": "running",
                    "plan_debate_log": [{"role": "reviewer", "stance": "propose", "note": "p"}],
                },
                base_dir=cdir,
            )
            with patch.object(cb, "resolve_collab_dir", return_value=cdir):
                res = hook._check_collab_write_lock(sid)
            self.assertIsNotNone(res)
            self.assertIn("STAY AUTONOMOUS", res.get("reason", ""))
            self.assertIn("do NOT ask the user", res.get("reason", ""))


if __name__ == "__main__":
    unittest.main()
