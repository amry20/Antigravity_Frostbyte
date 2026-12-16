"""Regression: Stage-2 review prompt carries the agreed plan contract, and
prefetch ranking weights keyword rarity (u11 noise: "report" token seeded a
false-positive file)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from frostbyte import debate_engine, smart_router


class ReviewContractBlockTests(unittest.TestCase):
    def test_contract_items_rendered(self) -> None:
        contract = [
            {"name": "--limit", "detail": "cap entri yang dipindai, default 10"},
            {"name": "exit_code", "detail": "0 ok, 1 laporan parsial, 2 gagal"},
            "src/frostbyte/cache_report.py",
        ]
        prompt = smart_router.build_post_fix_review_prompt(
            "diff block", agreed_contract=contract
        )
        self.assertIn("Agreed plan contract", prompt)
        self.assertIn("--limit", prompt)
        self.assertIn("exit_code", prompt)
        self.assertIn("src/frostbyte/cache_report.py", prompt)
        self.assertIn("deviation = FIX_NEEDED", prompt)

    def test_no_contract_no_block(self) -> None:
        prompt = smart_router.build_post_fix_review_prompt("diff block", agreed_contract=[])
        self.assertNotIn("Agreed plan contract", prompt)
        prompt_none = smart_router.build_post_fix_review_prompt("diff block")
        self.assertNotIn("Agreed plan contract", prompt_none)

    def test_contract_capped_at_eight(self) -> None:
        contract = [{"name": f"flag{i}", "detail": "d"} for i in range(12)]
        prompt = smart_router.build_post_fix_review_prompt("diff", agreed_contract=contract)
        self.assertIn("flag7", prompt)
        self.assertNotIn("flag8", prompt)

    def test_contract_secret_detail_scrubbed(self) -> None:
        contract = [{"name": "api", "detail": "API_KEY=sk-supersecretvalue123456"}]
        prompt = smart_router.build_post_fix_review_prompt("diff", agreed_contract=contract)
        self.assertNotIn("supersecretvalue", prompt)


class PrefetchRarityTests(unittest.TestCase):
    def _workspace(self, root: Path) -> None:
        src = root / "src" / "frostbyte"
        src.mkdir(parents=True)
        for name in (
            "cache.py",
            "codex_report.py",
            "epoch_report.py",
            "route_report.py",
            "unrelated.py",
        ):
            (src / name).write_text(
                "import os\n\nCONST = 1\n\ndef main():\n    return os.getcwd()\n",
                encoding="utf-8",
            )

    def test_rare_token_wins_over_generic(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._workspace(root)
            board = {
                "plan_debate_log": [],
                "workspace_cwd": str(root),
                "goal_summary": "buat perintah frostbyte cache-report merangkum cache",
                "debate_context_budget": {},
                "debate_shared_slices": [],
            }
            out = debate_engine._maybe_prefetch_goal_context("s1", board, debate_engine.DebateConfig())
            refs = [str(s.get("ref")) for s in (out.get("debate_shared_slices") or [])]
            self.assertTrue(refs, "prefetch harus men-seed minimal 1 slice")
            self.assertIn("cache.py", refs[0])
            # cache.py (rare token) must outrank every *_report.py (generic token)
            report_first = min(refs.index(r) for r in refs if "report" in r) if any("report" in r for r in refs) else 99
            self.assertLess(refs.index(next(r for r in refs if "cache.py" in r)), report_first)

    def test_multi_token_match_wins(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._workspace(root)
            board = {
                "plan_debate_log": [],
                "workspace_cwd": str(root),
                "goal_summary": "rangkum route-report",
                "debate_context_budget": {},
                "debate_shared_slices": [],
            }
            out = debate_engine._maybe_prefetch_goal_context("s2", board, debate_engine.DebateConfig())
            refs = [str(s.get("ref")) for s in (out.get("debate_shared_slices") or [])]
            self.assertTrue(refs)
            self.assertIn("route_report.py", refs[0])


if __name__ == "__main__":
    unittest.main()
