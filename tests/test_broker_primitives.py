"""Regression: broker primitives v2 (relay-requested structured read-only
targets) - GLOB / GIT / LEDGER / BOARD / PYTEST extraction + fulfillment,
tests/ visibility in repo map, board-state line in delta prompts."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine


def _ws(root: Path) -> Path:
    ws = root / "repo"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "alpha.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    (ws / "tests" / "test_alpha.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    return ws


class ExtractionTests(unittest.TestCase):
    def test_special_targets_extracted(self) -> None:
        turn = {
            "summary": "Butuh gambaran luas.\nNEEDS_CONTEXT: GIT:WORKSPACE\nNEEDS_CONTEXT: GLOB:tests/*_report.py\nNEEDS_CONTEXT: src/frostbyte/ledger.py:1-50",
            "reasoning": [],
        }
        out = debate_engine._extract_context_requests(turn)
        self.assertIn("GIT:WORKSPACE", out)
        self.assertIn("GLOB:tests/*_report.py", out)  # pattern case preserved
        self.assertIn("src/frostbyte/ledger.py:1-50", out)

    def test_inline_narrative_not_matched(self) -> None:
        # specials must occupy their own line; prose mentions are ignored
        turn = {"summary": "we discussed GIT:WORKSPACE earlier, plus src/a.py:1-2", "reasoning": []}
        out = debate_engine._extract_context_requests(turn)
        self.assertNotIn("GIT:", out)
        self.assertIn("src/a.py:1-2", out)


class FulfillTests(unittest.TestCase):
    def test_board_state_line(self) -> None:
        board = {
            "debate_agreed_contract": [{"name": "--limit"}, {"name": "exit_code"}],
            "debate_contract_signoffs": {"web_relay": ["--limit", "exit_code"], "helper": ["--limit"]},
            "debate_shared_slices": [{"ref": "src/frostbyte/ledger.py:1-40"}],
            "helper_plan_vote": "agree",
            "reviewer_plan_vote": "pending",
            "executor_plan_vote": "pending",
        }
        ln = debate_engine._board_state_line(board)
        self.assertIn("contract[--limit, exit_code]", ln)
        self.assertIn("web_relay=Y", ln)
        self.assertIn("helper=1", ln)
        self.assertIn("ledger.py", ln)

    def test_glob_finds_tests_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = _ws(Path(td))
            out = debate_engine._fulfill_special_target("s", {}, ws, "GLOB:tests/*.py")
            self.assertIn("tests/test_alpha.py", out)

    def test_repo_map_includes_tests(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = _ws(Path(td))
            m = debate_engine.build_repo_map(ws)
            self.assertIn("tests/test_alpha.py", m)

    def test_git_workspace_block(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = _ws(Path(td))
            subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
            subprocess.run(["git", "config", "user.email", "t@t"], cwd=ws, check=True)
            subprocess.run(["git", "config", "user.name", "t"], cwd=ws, check=True)
            subprocess.run(["git", "add", "-A"], cwd=ws, check=True)
            subprocess.run(["git", "commit", "-qm", "i"], cwd=ws, check=True)
            (ws / "src" / "frostbyte" / "alpha.py").write_text("def a():\n    return 2\n", encoding="utf-8")
            out = debate_engine._fulfill_special_target("s", {}, ws, "GIT:WORKSPACE")
            self.assertIn("GIT workspace", out)
            self.assertTrue("alpha.py" in out)

    def test_ledger_tail_scrubbed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "frostbyte"
            base.mkdir()
            (base / "ledger.jsonl").write_text(
                '{"cmd":"run build","API_KEY":"sk-verysecretvalue1234567890"}\n', encoding="utf-8"
            )
            ws = _ws(root)
            out = debate_engine._fulfill_special_target("s", {}, ws, "LEDGER:TAIL", base_dir=base / "collab")
            self.assertIn("LEDGER tails", out)
            self.assertNotIn("verysecretvalue", out)

    def test_pytest_disabled_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = _ws(Path(td))
            prev = os.environ.pop("FROSTBYTE_BROKER_PYTEST", None)
            try:
                out = debate_engine._fulfill_special_target("s", {}, ws, "PYTEST:tests/test_alpha.py")
                self.assertIn("disabled by policy", out)
            finally:
                if prev is not None:
                    os.environ["FROSTBYTE_BROKER_PYTEST"] = prev

    def test_pytest_enabled_runs_and_rejects_bad_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cdir = root / "collab"
            cdir.mkdir()
            ws = _ws(root)
            sid = "pyt1"
            cb.update_blackboard(sid, {"goal_summary": "g"}, base_dir=cdir)
            os.environ["FROSTBYTE_BROKER_PYTEST"] = "1"
            try:
                bad = debate_engine._fulfill_special_target(sid, {}, ws, "PYTEST:../src/frostbyte/alpha.py", base_dir=cdir)
                self.assertIn("rejected", bad)
                ok = debate_engine._fulfill_special_target(sid, {}, ws, "PYTEST:tests/test_alpha.py", base_dir=cdir)
                self.assertIn("exit=0", ok)
                b = cb.load_blackboard(sid, base_dir=cdir)
                self.assertEqual(int(b.get("debate_pytest_runs") or 0), 1)
                # quota exhausted after two runs
                cb.update_blackboard(sid, {"debate_pytest_runs": 2}, base_dir=cdir)
                q = debate_engine._fulfill_special_target(sid, {"debate_pytest_runs": 2}, ws, "PYTEST:tests/test_alpha.py", base_dir=cdir)
                self.assertIn("quota", q)
            finally:
                os.environ.pop("FROSTBYTE_BROKER_PYTEST", None)

    def test_unknown_key_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(debate_engine._fulfill_special_target("s", {}, Path(td), "FOO:bar"))


class DeltaStateTests(unittest.TestCase):
    def test_delta_prompt_carries_board_state(self) -> None:
        board = {
            "plan_hash": "bh-v1",
            "session_key": "s1",
            "plan_debate_log": [{"role": "helper", "stance": "accept", "note": "ok", "ts": "2026-12-16T01:00:00Z"}],
            "debate_shared_slices": [],
            "plan_open_objections": [],
            "debate_agreed_contract": [{"name": "--json"}],
            "debate_contract_signoffs": {"web_relay": ["--json"], "helper": ["--json"]},
            "helper_plan_vote": "agree",
            "reviewer_plan_vote": "agree",
            "executor_plan_vote": "pending",
        }
        marker = {"gen": 3, "last_ts": "2026-12-16T00:00:00Z", "refs": []}
        p = debate_engine._build_delta_prompt(board, "web_relay", marker)
        self.assertIn("Board state:", p)
        self.assertIn("contract[--json]", p)


if __name__ == "__main__":
    unittest.main()
