"""Regression tests for Round A: repo map, grounded-first prompt, Execution
Brief, Helper memo generation, and the anti-flood packet dedup in hook.py."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine


import pytest as _pytest


@_pytest.fixture(autouse=True)
def _collaboration_architecture(monkeypatch):
    """Collaboration-contract suite; production default is verifier."""
    monkeypatch.setenv("FROSTBYTE_ARCHITECTURE", "collaboration")



def _mk_ws(root: Path) -> None:
    src = root / "src" / "frostbyte"
    src.mkdir(parents=True)
    (src / "ledger.py").write_text(
        "MAX_ROWS = 100\n\n\ndef load():\n    return 1\n\n\nclass Store:\n    def put(self):\n        pass\n",
        encoding="utf-8",
    )
    (src / "cli.py").write_text("def main():\n    pass\n", encoding="utf-8")


class RepoMapTests(unittest.TestCase):
    def test_map_lists_symbols_and_constants(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _mk_ws(root)
            m = debate_engine.build_repo_map(root)
            self.assertIn("src/frostbyte/ledger.py", m)
            self.assertIn("MAX_ROWS@", m)
            self.assertIn("Store@", m)
            self.assertIn("load@", m)

    def test_goal_files_survive_truncation(self) -> None:
        # u12 live bug: alphabetical truncation dropped goal modules (g_* / t_*)
        # behind the char cap. Goal-ranked entries must appear even when the
        # map is truncated.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src" / "frostbyte"
            src.mkdir(parents=True)
            filler = "def a():\n    pass\n\n\nclass B:\n    def c(self):\n        return 1\n"
            for i in range(12):
                (src / f"a{i:02d}_filler_module_with_a_long_name.py").write_text(filler, encoding="utf-8")
            (src / "tail_condenser.py").write_text(filler, encoding="utf-8")
            m = debate_engine.build_repo_map(root, max_chars=400, goal_keywords=["tail", "condenser"])
            self.assertIn("tail_condenser.py", m)
            self.assertIn("truncated", m)
            self.assertNotIn("a09_filler", m)

    def test_prefetch_seeds_repo_map(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _mk_ws(root)
            cdir = root / "collab"
            cdir.mkdir()
            sid = "rmseed"
            cb.update_blackboard(
                sid,
                {
                    "goal_summary": "rangkum ledger cache",
                    "workspace_cwd": str(root),
                },
                base_dir=cdir,
            )
            out = debate_engine._maybe_prefetch_goal_context(
                sid, cb.load_blackboard(sid, base_dir=cdir), debate_engine.DebateConfig(), base_dir=cdir
            )
            self.assertIn("ledger.py", str(out.get("debate_repo_map") or ""))


class GroundedFirstPromptTests(unittest.TestCase):
    def test_proposer_prompt_has_grounded_first_and_repo_map(self) -> None:
        board = {
            "goal_summary": "goal",
            "plan_debate_log": [],
            "plan_consensus": "none",
            "debate_repo_map": "src/frostbyte/ledger.py (10L): MAX_ROWS@L1, load@L4",
        }
        p = debate_engine.build_debate_prompt(board, "challenger")
        self.assertIn("Grounded-first", p)
        self.assertIn("Repo Map", p)
        self.assertIn("MAX_ROWS@L1", p)

    def test_no_repo_map_section_when_absent(self) -> None:
        p = debate_engine.build_debate_prompt({"goal_summary": "g", "plan_debate_log": []}, "helper")
        self.assertNotIn("Repo Map (module", p)


class ExecutionBriefTests(unittest.TestCase):
    def _board(self) -> dict:
        return {
            "goal_summary": "buat cache-report" + ("x" * 400),
            "plan_hash": "cache-report-v1",
            "debate_agreed_contract": [
                {"type": "flag", "name": "--limit", "value": "prefix scan cap"},
                {"type": "exit_code", "name": "exit_code", "value": "0/1/2"},
            ],
            "plan_debate_log": [
                {
                    "role": "reviewer",
                    "stance": "propose",
                    "note": "plan",
                    "proposed_changes": [
                        {"file": "src/frostbyte/cache_report.py", "symbol": "run", "change": "add", "verify": "pytest"},
                        {"file": "src/frostbyte/cli.py", "symbol": "main", "change": "wire", "verify": "pytest"},
                    ],
                    "what_if_risks": [
                        {"id": "wi-1", "scenario": "ledger korup", "trigger": "JSON rusak", "mitigation": "skip baris"},
                        {"id": "wi-2", "scenario": "file basi", "trigger": "mtime", "mitigation": "label stale"},
                    ],
                },
                {"role": "helper", "stance": "accept", "note": "ok"},
            ],
            "debate_verification": {"commands": ["python -m pytest -q"]},
            "plan_open_objections": [
                {"id": "obj-009", "severity": "blocker", "status": "open", "claim": "c"}
            ],
            "helper_plan_vote": "agree",
            "reviewer_plan_vote": "agree",
            "executor_plan_vote": "pending",
            "debate_main_memo": "Keputusan: read-only, fallback key ganda. Jebakan ditutup: mkdir melanggar read-only.",
            "debate_main_focus": "Konkurensi tulis cache saat report berjalan",
        }

    def test_brief_contains_all_sections(self) -> None:
        b = cb.format_execution_brief(self._board())
        self.assertIn("Contract (MUST match):", b)
        self.assertIn("--limit = prefix scan cap", b)
        self.assertIn("src/frostbyte/cache_report.py", b)
        self.assertIn("ledger korup", b)
        self.assertIn("python -m pytest -q", b)
        self.assertIn("obj-009", b)
        self.assertIn("helper=agree", b)
        self.assertIn("Helper memo:", b)
        self.assertIn("Challenge focus:", b)
        self.assertIn("Steps (ADVISORY ONLY", b)

    def test_brief_files_fallback_when_no_symbol_or_change(self) -> None:
        board = {
            "goal_summary": "g",
            "plan_debate_log": [
                {"role": "reviewer", "stance": "propose", "proposed_changes": [{"file": "src/a.py"}, {"file": "src/b.py"}]}
            ],
        }
        b = cb.format_execution_brief(board)
        self.assertIn("Files: src/a.py, src/b.py", b)
        self.assertNotIn("Steps (ADVISORY ONLY", b)

    def test_high_thoughts_offload_triggers_at_two(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            r1 = cb.record_telemetry_signal("s_th", turn_kind="reasoning", high_thoughts=True, base_dir=cdir)
            self.assertFalse(r1["can_consult"])
            r2 = cb.record_telemetry_signal("s_th", turn_kind="reasoning", high_thoughts=True, base_dir=cdir)
            self.assertTrue(r2["can_consult"])
            self.assertEqual(r2["stuck_reason"], "high_thoughts_streak=2")

    def test_brief_goal_truncated_and_capped(self) -> None:
        b = cb.format_execution_brief(self._board(), max_chars=600)
        self.assertLessEqual(len(b), 600)
        self.assertNotIn("x" * 200, b)

    def test_brief_without_contract_or_memo(self) -> None:
        b = cb.format_execution_brief({"goal_summary": "g", "plan_debate_log": []})
        self.assertNotIn("Contract", b)
        self.assertNotIn("Helper memo", b)
        self.assertIn("Votes:", b)


class MemoGenerationTests(unittest.TestCase):
    def test_memo_persisted_on_success(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "memotest"
            cb.update_blackboard(sid, {"goal_summary": "g"}, base_dir=cdir)
            from frostbyte import smart_router, state_store

            orig_helper = smart_router.call_helper_llm_json
            orig_resolve = state_store.resolve_mitm_dir
            try:
                smart_router.call_helper_llm_json = lambda *a, **k: {
                    "memo": "keputusan inti + jebakan ditutup",
                    "focus": "watch konkurensi",
                }
                state_store.resolve_mitm_dir = lambda: cdir
                board = cb.load_blackboard(sid, base_dir=cdir)
                out = debate_engine._generate_main_memo(sid, board, base_dir=cdir)
                self.assertEqual(out.get("debate_main_memo"), "keputusan inti + jebakan ditutup")
                self.assertEqual(out.get("debate_main_focus"), "watch konkurensi")
            finally:
                smart_router.call_helper_llm_json = orig_helper
                state_store.resolve_mitm_dir = orig_resolve

    def test_memo_failure_is_silent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "memofail"
            cb.update_blackboard(sid, {"goal_summary": "g"}, base_dir=cdir)
            from frostbyte import smart_router, state_store

            orig_helper = smart_router.call_helper_llm_json
            orig_resolve = state_store.resolve_mitm_dir
            try:
                smart_router.call_helper_llm_json = lambda *a, **k: None
                state_store.resolve_mitm_dir = lambda: cdir
                board = cb.load_blackboard(sid, base_dir=cdir)
                out = debate_engine._generate_main_memo(sid, board, base_dir=cdir)
                self.assertIsNone(out.get("debate_main_memo"))
            finally:
                smart_router.call_helper_llm_json = orig_helper
                state_store.resolve_mitm_dir = orig_resolve


class AntiFloodHookTests(unittest.TestCase):
    def _board_negotiating(self, sid: str, cdir: Path, note: str) -> None:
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
                "plan_open_objections": [
                    {"id": "obj-001", "severity": "blocker", "status": "open", "claim": note}
                ],
            },
            base_dir=cdir,
        )

    def test_packet_pushed_once_then_deduped(self) -> None:
        from frostbyte import hook

        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "flood1"
            self._board_negotiating(sid, cdir, "claim A")
            first = hook._plan_gate_instruction(sid, cdir=cdir)
            self.assertIn("obj-001", first)
            self.assertIn("Pre-Execution Gate: ACTIVE", first)
            second = hook._plan_gate_instruction(sid, cdir=cdir)
            self.assertIn("unchanged since the last", second)
            self.assertNotIn("claim A", second)
            # content change re-pushes the full packet
            self._board_negotiating(sid, cdir, "claim B berubah")
            third = hook._plan_gate_instruction(sid, cdir=cdir)
            self.assertIn("claim B berubah", third)
            self.assertNotIn("unchanged since", third)

    def test_approved_banner_stays_short(self) -> None:
        from frostbyte import hook

        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "flood2"
            cb.update_blackboard(
                sid,
                {
                    "plan_hash": "h1",
                    "helper_plan_vote": "agree",
                    "reviewer_plan_vote": "agree",
                    "executor_plan_vote": "agree",
                    "plan_consensus": "approved",
                    "debate_status": "converged",
                    "approved_plan_hash": "h1",
                },
                base_dir=cdir,
            )
            txt = hook._plan_gate_instruction(sid, cdir=cdir)
            self.assertIn("APPROVED", txt)
            self.assertLess(len(txt), 400)


if __name__ == "__main__":
    unittest.main()
