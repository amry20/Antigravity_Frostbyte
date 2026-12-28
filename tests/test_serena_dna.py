"""Tests for the 5 Serena DNA upgrades (v1.6.0)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from frostbyte.composite_tools import apply_edits, batch_search, read_slices
from frostbyte.config import Config
from frostbyte.mcp_server import handle_mcp_request
from frostbyte.refs import find_references
from frostbyte.serena_tools import (
    degrade_to_budget,
    normalize_name_path,
    replace_in_files,
)


class TestSerenaDNA1ProgressiveDegradation(unittest.TestCase):
    def test_degrade_to_budget_picks_richest_fitting_tier(self) -> None:
        big = "A" * 1200
        med = "B" * 450
        small = "C" * 180
        out, lbl = degrade_to_budget(
            big,
            max_bytes=500,
            factories=[("medium", lambda: med), ("small", lambda: small)],
        )
        self.assertEqual(lbl, "medium")
        self.assertEqual(out, med)

        out2, lbl2 = degrade_to_budget(
            big,
            max_bytes=250,
            factories=[("medium", lambda: med), ("small", lambda: small)],
        )
        self.assertEqual(lbl2, "small")
        self.assertEqual(out2, small)

    def test_batch_search_degrades_to_preserve_all_matching_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for i in range(8):
                body = "\n".join(
                    f"line_{j} = compute_target_token({i}, {j})  # {'x' * 90}"
                    for j in range(4)
                )
                (root / f"mod_{i:02d}.py").write_text(body + "\n", encoding="utf-8")

            out = batch_search(
                [{"pattern": "compute_target_token"}],
                root=root,
                context_lines=1,
                max_results_per_query=40,
                max_bytes=900,
            )
            self.assertIn("auto-degraded", out)
            for i in range(8):
                self.assertIn(f"mod_{i:02d}.py", out)


class TestSerenaDNA2GranularSymbolicEdits(unittest.TestCase):
    def test_symbol_insert_before_after_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fp = root / "service.py"
            fp.write_text(
                "class Service:\n"
                "    def alpha(self) -> int:\n"
                "        return 1\n\n"
                "    def beta(self) -> int:\n"
                "        return 2\n",
                encoding="utf-8",
            )

            # Insert helper method before Service/beta using Serena slash path
            res1 = apply_edits(
                [
                    {
                        "path": "service.py",
                        "symbol": "Service/beta",
                        "position": "before",
                        "replacement": "    def pre_beta(self) -> int:\n        return 15\n\n",
                    }
                ],
                root=root,
                require_raw_read=False,
            )
            self.assertIsNone(res1.get("error"))
            txt1 = fp.read_text(encoding="utf-8")
            self.assertLess(txt1.index("def pre_beta"), txt1.index("def beta"))

            # Insert method after Service/beta
            res2 = apply_edits(
                [
                    {
                        "path": "service.py",
                        "symbol": "Service/beta",
                        "position": "after",
                        "replacement": "\n    def gamma(self) -> int:\n        return 3\n",
                    }
                ],
                root=root,
                require_raw_read=False,
            )
            self.assertIsNone(res2.get("error"))
            txt2 = fp.read_text(encoding="utf-8")
            self.assertGreater(txt2.index("def gamma"), txt2.index("def beta"))

            # Delete Service/pre_beta cleanly without needing replacement
            res3 = apply_edits(
                [
                    {
                        "path": "service.py",
                        "symbol": "Service/pre_beta",
                        "position": "delete",
                    }
                ],
                root=root,
                require_raw_read=False,
            )
            self.assertIsNone(res3.get("error"))
            txt3 = fp.read_text(encoding="utf-8")
            self.assertNotIn("pre_beta", txt3)
            self.assertIn("def alpha", txt3)
            self.assertIn("def beta", txt3)
            self.assertIn("def gamma", txt3)

    def test_symbol_position_validation_and_syntax_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fp = root / "app.py"
            orig = "def f() -> int:\n    return 1\n"
            fp.write_text(orig, encoding="utf-8")

            # Position without symbol must fail
            r_nosym = apply_edits(
                [{"path": "app.py", "position": "after", "replacement": "x = 1\n"}],
                root=root,
                require_raw_read=False,
            )
            self.assertIn("requires 'symbol'", str(r_nosym.get("error")))

            # Position with target must fail
            r_tgt = apply_edits(
                [{"path": "app.py", "symbol": "f", "position": "after", "target": "return 1", "replacement": "def g(): pass"}],
                root=root,
                require_raw_read=False,
            )
            self.assertIn("cannot be combined with 'target'", str(r_tgt.get("error")))

            # Syntax error on insert must abort atomically
            r_syn = apply_edits(
                [{"path": "app.py", "symbol": "f", "position": "after", "replacement": "def broken(:\n    pass\n"}],
                root=root,
                require_raw_read=False,
            )
            self.assertIn("syntax check failed", str(r_syn.get("error")))
            self.assertEqual(fp.read_text(encoding="utf-8"), orig)


class TestSerenaDNA3BatchReplaceInFiles(unittest.TestCase):
    def test_dry_run_expected_count_and_selective_occurrence_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a = root / "a.py"
            b = root / "b.py"
            a.write_text("x = old_api(1)\ny = old_api(2)\n", encoding="utf-8")
            b.write_text("z = old_api(3)\n", encoding="utf-8")

            # 1. Dry-run preview lists occ_1..occ_3 without touching disk
            dry = replace_in_files("old_api", "new_api", root=root, dry_run=True)
            self.assertIsNone(dry.get("error"))
            self.assertEqual(dry["total_occurrences"], 3)
            self.assertIn("occ_1", dry["preview"])
            self.assertIn("occ_3", dry["preview"])
            self.assertIn("old_api", a.read_text(encoding="utf-8"))

            # 2. expected_count mismatch aborts atomically
            bad_cnt = replace_in_files("old_api", "new_api", root=root, expected_count=2)
            self.assertIn("expected_count mismatch", str(bad_cnt.get("error")))
            self.assertEqual(bad_cnt["applied"], 0)
            self.assertIn("old_api", a.read_text(encoding="utf-8"))

            # 3. Selective occurrence_ids replaces ONLY occ_1 and occ_3
            sel = replace_in_files(
                "old_api",
                "new_api",
                root=root,
                occurrence_ids=["occ_1", "occ_3"],
                expected_count=2,
            )
            self.assertIsNone(sel.get("error"))
            self.assertEqual(sel["occurrences_replaced"], 2)
            self.assertEqual(a.read_text(encoding="utf-8"), "x = new_api(1)\ny = old_api(2)\n")
            self.assertEqual(b.read_text(encoding="utf-8"), "z = new_api(3)\n")

    def test_replace_in_files_regex_and_ast_guard_atomicity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a = root / "a.py"
            b = root / "b.py"
            a.write_text("val = compute(10)\n", encoding="utf-8")
            b.write_text("val = compute(20)\n", encoding="utf-8")

            # Syntax-breaking replacement must leave BOTH files untouched
            bad = replace_in_files(r"compute\((\d+)\)", r"compute((\1", mode="regex", root=root)
            self.assertIn("Syntax validation failed", str(bad.get("error")))
            self.assertEqual(a.read_text(encoding="utf-8"), "val = compute(10)\n")
            self.assertEqual(b.read_text(encoding="utf-8"), "val = compute(20)\n")

            # Valid regex replacement updates both files
            ok = replace_in_files(r"compute\((\d+)\)", r"compute_v2(\1, strict=True)", mode="regex", root=root)
            self.assertIsNone(ok.get("error"))
            self.assertEqual(ok["applied"], 2)
            self.assertEqual(a.read_text(encoding="utf-8"), "val = compute_v2(10, strict=True)\n")

    def test_mcp_fb_apply_edits_batch_replace_rollback_on_verify_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fp = root / "mod.py"
            orig = "ANSWER = 41\n"
            fp.write_text(orig, encoding="utf-8")

            prev_cwd = os.getcwd()
            try:
                os.chdir(root)
                cfg = Config(data_dir=root / ".fb")
                resp = handle_mcp_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/call",
                        "params": {
                            "name": "fb_apply_edits",
                            "arguments": {
                                "batch_replace": {"needle": "41", "repl": "42", "expected_count": 1},
                                "verify": 'python -c "import sys; sys.exit(1)"',
                                "rollback_on_verify_fail": True,
                            },
                        },
                    },
                    cfg,
                )
            finally:
                os.chdir(prev_cwd)

            text = resp["result"]["content"][0]["text"]
            self.assertIn("rolled back on verify fail", text)
            self.assertEqual(fp.read_text(encoding="utf-8"), orig)


class TestSerenaDNA4HierarchyAndEnclosingRefs(unittest.TestCase):
    def test_depth_zero_scoped_outline_and_slash_name_path(self) -> None:
        self.assertEqual(normalize_name_path("/Outer/Inner/run"), "Outer.Inner.run")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fp = root / "engine.py"
            fp.write_text(
                'class Pipeline:\n'
                '    """Core data processing pipeline."""\n'
                '    def load(self) -> None:\n'
                '        """Load input stream."""\n'
                '        pass\n\n'
                '    def execute(self, n: int) -> int:\n'
                '        """Execute processing stage."""\n'
                '        return n * 2\n\n'
                'def standalone() -> int:\n'
                '    """Top-level utility."""\n'
                '    return 7\n',
                encoding="utf-8",
            )

            # depth=0 shows top-level symbols + child count, hiding nested methods
            top = read_slices([{"path": "engine.py", "outline": True, "depth": 0}], root=root)
            self.assertIn("Pipeline [2 children]", top)
            self.assertIn("standalone", top)
            self.assertNotIn("Pipeline.execute", top)

            # symbol + outline=True drills into Pipeline only
            scoped = read_slices([{"path": "engine.py", "symbol": "Pipeline", "outline": True}], root=root)
            self.assertIn("Pipeline.load", scoped)
            self.assertIn("Pipeline.execute", scoped)
            self.assertNotIn("standalone", scoped)

            # Slash name_path reads exact method body
            method_body = read_slices([{"path": "engine.py", "symbol": "Pipeline/execute"}], root=root)
            self.assertIn("return n * 2", method_body)
            self.assertNotIn("def load", method_body)

    def test_fb_refs_annotates_enclosing_symbol(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "lib.py").write_text("def target_fn(x):\n    return x + 1\n", encoding="utf-8")
            (root / "caller.py").write_text(
                "from lib import target_fn\n\n"
                "class Dispatcher:\n"
                "    def run_job(self):\n"
                "        return target_fn(99)\n",
                encoding="utf-8",
            )
            rc, out, _, _, count = find_references("target_fn", root, code_only=True)
            self.assertEqual(rc, 0)
            self.assertGreaterEqual(count, 2)
            self.assertIn("[def] lib.py:1|", out)
            self.assertIn("[ref] caller.py:5|[in Dispatcher.run_job] return target_fn(99)", out)


class TestSerenaDNA5ContractPreview(unittest.TestCase):
    def test_include_info_renders_python_and_jsdoc_contracts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            py_fp = root / "calc.py"
            py_fp.write_text(
                'class Calc:\n'
                '    """Performs deterministic seismic gain math."""\n'
                '    def scale(self, x: float) -> float:\n'
                '        """Multiply input amplitude by calibrated gain."""\n'
                '        secret_body_marker = 12345\n'
                '        return x * 2.0\n',
                encoding="utf-8",
            )
            ts_fp = root / "util.ts"
            ts_fp.write_text(
                "/** Format latency duration into compact milliseconds string. */\n"
                "export function fmtMs(ms: number): string {\n"
                "  return `${ms}ms`;\n"
                "}\n",
                encoding="utf-8",
            )

            # Python symbol contract preview with include_body=False + include_info=True
            py_preview = read_slices(
                [{"path": "calc.py", "symbol": "Calc", "include_body": False, "include_info": True}],
                root=root,
            )
            self.assertIn("Performs deterministic seismic gain math.", py_preview)
            self.assertIn("Multiply input amplitude by calibrated gain.", py_preview)
            self.assertNotIn("secret_body_marker", py_preview)

            # TypeScript outline with include_info=True extracts JSDoc
            ts_preview = read_slices(
                [{"path": "util.ts", "outline": True, "include_info": True}],
                root=root,
            )
            self.assertIn("Format latency duration into compact milliseconds string.", ts_preview)


if __name__ == "__main__":
    unittest.main()
