"""Tests for FrostByte's 4 turn-saving upgrades:
1. fb_diagnose multi-language error parsing + merged slices + enclosing symbol header
2. fb_apply_edits atomic syntax guard + diagnose-grade verify + rollback_on_verify_fail
3. fb_read_slices 1-turn Context Bundle (bundle=True) + symbol auto-locate without path
4. Zero-turn prompt prefetch in smart_router & PreInvocation hook
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from frostbyte.composite_tools import apply_edits, read_slices
from frostbyte.config import Config
from frostbyte.context_store import ContextStore
from frostbyte.dev_tools import (
    _extract_error_locations_with_indices,
    format_diagnose_output,
)
from frostbyte.hook import handle_pre_invocation
from frostbyte.mcp_server import handle_mcp_request
from frostbyte.smart_router import pack_zero_turn_prefetch
from frostbyte.tail_condenser import _extract_single_slice_request


class TestTurnSavers(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name).resolve()
        self.cfg = Config(data_dir=self.root / ".fb_data")

    def tearDown(self) -> None:
        self._td.cleanup()

    # ------------------------------------------------------------------
    # 1. fb_diagnose error parsing + merged slices + enclosing symbol
    # ------------------------------------------------------------------
    def test_diagnose_extracts_node_ts_rust_go_and_pytest_tb_short(self) -> None:
        (self.root / "src").mkdir()
        ts_file = self.root / "src" / "app.ts"
        ts_file.write_text("export function run() {\n  const a = 1;\n  const b = 2;\n  return a + b;\n}\n", encoding="utf-8")
        rs_file = self.root / "src" / "lib.rs"
        rs_file.write_text("pub fn add(a: i32, b: i32) -> i32 {\n    let x = a;\n    let y = b;\n    panic!(\"boom\");\n}\n", encoding="utf-8")
        go_test = self.root / "math_test.go"
        go_test.write_text("package m\nfunc TestAdd() {\n  x := 1\n  if x != 2 {\n    t.Fatal(\"bad\")\n  }\n}\n", encoding="utf-8")
        py_test = self.root / "test_sample.py"
        py_test.write_text(
            "def test_calc():\n    a = 1\n    b = 2\n    c = 3\n    assert a + b == c + 1\n",
            encoding="utf-8",
        )

        # Node/Vitest stack trace (skips node_modules, keeps src/app.ts)
        node_log = (
            "TypeError: boom\n"
            "    at internal (node_modules/vitest/dist/index.js:99:12)\n"
            "    at run (src/app.ts:4:10)\n"
        )
        locs_node, _ = _extract_error_locations_with_indices(node_log, base_dir=self.root)
        self.assertEqual([(p.name, ln) for p, ln, _ in locs_node], [("app.ts", 4)])

        # TypeScript tsc pretty mode
        tsc_log = "src/app.ts:3:9 - error TS2322: Type 'string' is not assignable to type 'number'.\n"
        locs_tsc, _ = _extract_error_locations_with_indices(tsc_log, base_dir=self.root)
        self.assertEqual([(p.name, ln) for p, ln, _ in locs_tsc], [("app.ts", 3)])

        # Rust rustc arrow + panic
        rust_log = "error[E0308]: mismatched types\n  --> src/lib.rs:3:13\nthread 'tests::t' panicked at src/lib.rs:4:5:\n"
        locs_rs, _ = _extract_error_locations_with_indices(rust_log, base_dir=self.root)
        self.assertEqual([(p.name, ln) for p, ln, _ in locs_rs], [("lib.rs", 3), ("lib.rs", 4)])

        # Go test failure
        go_log = "--- FAIL: TestAdd (0.00s)\n    math_test.go:5: expected 2, got 1\nFAIL\n"
        locs_go, _ = _extract_error_locations_with_indices(go_log, base_dir=self.root)
        self.assertEqual([(p.name, ln) for p, ln, _ in locs_go], [("math_test.go", 5)])

        # Pytest --tb=short with E line 5 lines below frame
        py_log = (
            "test_sample.py:5: in test_calc\n"
            "    line1\n    line2\n    line3\n    line4\n"
            "E   assert 3 == 4\n"
        )
        locs_py, _ = _extract_error_locations_with_indices(py_log, base_dir=self.root)
        self.assertEqual([(p.name, ln) for p, ln, _ in locs_py], [("test_sample.py", 5)])

    def test_diagnose_merges_nearby_error_slices_and_annotates_enclosing_symbol(self) -> None:
        mod = self.root / "calc.py"
        mod.write_text(
            "def compute_values(x):\n"
            "    a = x + 1\n"
            "    b = a / 0\n"
            "    c = b + 2\n"
            "    return c\n",
            encoding="utf-8",
        )
        raw_out = (
            '  File "calc.py", line 3, in compute_values\n'
            '  File "calc.py", line 4, in compute_values\n'
            "ZeroDivisionError: division by zero\n"
        )
        text, passed = format_diagnose_output(
            "pytest -q",
            1,
            raw_out,
            elapsed_ms=12,
            base_dir=self.root,
            context_lines=3,
            max_bytes=8000,
        )
        self.assertFalse(passed)
        # Merged into a single slice header referencing both L3 and L4 and enclosing symbol
        self.assertEqual(text.count("### calc.py:"), 1)
        self.assertIn("errors at L3, L4 in compute_values", text)
        self.assertIn(">>> 3:     b = a / 0", text)
        self.assertIn(">>> 4:     c = b + 2", text)

    def test_diagnose_pass_preserves_small_output_and_tails_large_output(self) -> None:
        small_lines = [f"LINE_{i:02d}: summary metric value={i * 100}" for i in range(1, 22)]
        small_raw = "\n".join(small_lines)
        text_small, passed_small = format_diagnose_output(
            "python -m frostbyte.cli stats",
            0,
            small_raw,
            elapsed_ms=25,
            base_dir=self.root,
            max_bytes=8400,
        )
        self.assertTrue(passed_small)
        self.assertIn("LINE_01: summary metric value=100", text_small)
        self.assertIn("LINE_21: summary metric value=2100", text_small)

        large_lines = [f"BUILD_LINE_{i:03d}: compiling module_{i:03d}.cpp ok" for i in range(1, 61)]
        large_raw = "\n".join(large_lines)
        text_large, passed_large = format_diagnose_output(
            "cmake --build build",
            0,
            large_raw,
            elapsed_ms=400,
            base_dir=self.root,
            max_bytes=8400,
        )
        self.assertTrue(passed_large)
        self.assertNotIn("BUILD_LINE_001:", text_large)
        self.assertNotIn("BUILD_LINE_048:", text_large)
        self.assertIn("BUILD_LINE_049:", text_large)
        self.assertIn("BUILD_LINE_060:", text_large)

        text_tight, passed_tight = format_diagnose_output(
            "python -m frostbyte.cli stats",
            0,
            small_raw,
            elapsed_ms=10,
            base_dir=self.root,
            max_bytes=450,
        )
        self.assertTrue(passed_tight)
        self.assertNotIn("LINE_01:", text_tight)
        self.assertLessEqual(len(text_tight.encode("utf-8")), 450)

    # ------------------------------------------------------------------
    # 2. fb_apply_edits syntax guard + diagnose-grade verify + rollback
    # ------------------------------------------------------------------
    def test_apply_edits_atomic_syntax_guard_blocks_broken_py_and_json(self) -> None:
        py_file = self.root / "mod.py"
        py_file.write_text("def ok():\n    return 1\n", encoding="utf-8")
        json_file = self.root / "cfg.json"
        json_file.write_text('{"a": 1}\n', encoding="utf-8")

        bad_py = apply_edits(
            [{"path": "mod.py", "target": "return 1", "replacement": "return (1 +"}],
            root=self.root,
        )
        self.assertIn("error", bad_py)
        self.assertIn("SyntaxError", bad_py["error"])
        self.assertIn(">>> 2:", bad_py["error"])
        self.assertEqual(py_file.read_text(encoding="utf-8"), "def ok():\n    return 1\n")

        bad_json = apply_edits(
            [{"path": "cfg.json", "target": '{"a": 1}', "replacement": '{"a": }'}],
            root=self.root,
        )
        self.assertIn("error", bad_json)
        self.assertIn("JSONDecodeError", bad_json["error"])
        self.assertEqual(json_file.read_text(encoding="utf-8"), '{"a": 1}\n')

        # Pre-existing broken file CAN still be edited/fixed
        broken = self.root / "broken.py"
        broken.write_text("def bad(:\n    return 1\n", encoding="utf-8")
        fixed = apply_edits(
            [{"path": "broken.py", "target": "def bad(:", "replacement": "def bad():"}],
            root=self.root,
        )
        self.assertNotIn("error", fixed)
        self.assertEqual(fixed["applied"], 1)

    def test_apply_edits_verify_auto_slices_error_and_optional_rollback(self) -> None:
        mod = self.root / "math_ops.py"
        mod.write_text("def double(x):\n    return x * 2\n", encoding="utf-8")
        store = ContextStore(self.root / "ctx.db")

        # Edit introduces a logic bug; verify fails -> auto-slices failing line + rolls back
        verify_cmd = f'"{sys.executable}" -c "import math_ops; assert math_ops.double(3) == 6"'
        res = apply_edits(
            [{"path": "math_ops.py", "target": "return x * 2", "replacement": "return x * 3"}],
            root=self.root,
            verify=verify_cmd,
            rollback_on_verify_fail=True,
            store=store,
        )
        self.assertEqual(res["applied"], 1)
        self.assertTrue(res.get("rolled_back"))
        self.assertFalse(res["verify"]["passed"])
        self.assertNotEqual(res["verify"]["exit_code"], 0)
        self.assertIn("fb_apply_edits verify FAIL", res["verify"]["output"])
        self.assertIn("source_id=", res["verify"]["output"])
        # File was atomically restored to original
        self.assertEqual(mod.read_text(encoding="utf-8"), "def double(x):\n    return x * 2\n")

    # ------------------------------------------------------------------
    # 3. fb_read_slices 1-Turn Context Bundle + symbol auto-locate
    # ------------------------------------------------------------------
    def test_read_slices_context_bundle_and_symbol_autolocate(self) -> None:
        (self.root / "pkg").mkdir()
        (self.root / "tests").mkdir()
        core = self.root / "pkg" / "engine.py"
        core.write_text(
            "import math\n\n"
            "def _scale_factor(n: int) -> float:\n"
            "    return math.sqrt(n)\n\n"
            "def compute_score(n: int) -> float:\n"
            "    return _scale_factor(n) * 10.0\n",
            encoding="utf-8",
        )
        caller = self.root / "pkg" / "api.py"
        caller.write_text(
            "from .engine import compute_score\n\n"
            "def handle_req(n: int) -> float:\n"
            "    return compute_score(n)\n",
            encoding="utf-8",
        )
        test_file = self.root / "tests" / "test_engine.py"
        test_file.write_text("def test_compute_score():\n    assert True\n", encoding="utf-8")

        # Omit path completely: auto-locate symbol + bundle local sigs, callers, related tests
        out = read_slices(
            [{"symbol": "compute_score", "bundle": True}],
            root=self.root,
            max_bytes=7500,
        )
        self.assertIn("### pkg/engine.py::compute_score", out)
        self.assertIn("def compute_score(n: int) -> float:", out)
        self.assertIn("#### Context Bundle", out)
        self.assertIn("`_scale_factor`", out)
        self.assertIn("pkg/api.py:4:", out)
        self.assertIn("tests/test_engine.py", out)

        # Dedup key distinguishes bundle=True vs bundle=False
        _, k_plain = _extract_single_slice_request({"requests": [{"path": "pkg/engine.py", "symbol": "compute_score"}]})
        _, k_bundle = _extract_single_slice_request({"requests": [{"path": "pkg/engine.py", "symbol": "compute_score", "bundle": True}]})
        self.assertNotEqual(k_plain, k_bundle)
        self.assertIn("bundle=1", k_bundle)

        # MCP schema validation accepts symbol-only request without path/source_id
        orig_cwd = Path.cwd()
        try:
            os.chdir(self.root)
            mcp_ok = handle_mcp_request(
                {
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {
                        "name": "fb_read_slices",
                        "arguments": {"requests": [{"symbol": "compute_score", "bundle": True}]},
                    },
                },
                self.cfg,
            )
            self.assertFalse(mcp_ok["result"].get("isError"))
            self.assertIn("#### Context Bundle", mcp_ok["result"]["content"][0]["text"])
        finally:
            os.chdir(orig_cwd)

    # ------------------------------------------------------------------
    # 4. Zero-Turn Prompt Prefetch in smart_router & PreInvocation hook
    # ------------------------------------------------------------------
    def test_zero_turn_prefetch_exact_symbol_and_guardrails(self) -> None:
        (self.root / "src").mkdir()
        (self.root / "tests").mkdir()
        calc = self.root / "src" / "calc.py"
        calc.write_text(
            "def helper_zero():\n    return 0\n\n"
            "def compute_total(items):\n    return sum(items)\n",
            encoding="utf-8",
        )
        (self.root / "tests" / "test_calc.py").write_text("def test_total(): pass\n", encoding="utf-8")
        (self.root / ".env").write_text("API_KEY=sk-secret1234567890\n", encoding="utf-8")

        # File + symbol mentioned in prompt -> exact symbol body + related test
        pref = pack_zero_turn_prefetch(
            "fix bug di calc.py bagian `compute_total` supaya handle list kosong",
            cwd=self.root,
        )
        self.assertIn("src/calc.py::compute_total", pref)
        self.assertIn("EXACT — ready to edit without re-reading", pref)
        self.assertIn("def compute_total(items):", pref)
        self.assertIn("tests/test_calc.py", pref)

        # Symbol-only mention (no filename) -> auto-locates and prefetches exact symbol
        pref_sym = pack_zero_turn_prefetch("ubah `compute_total` agar mengembalikan float", cwd=self.root)
        self.assertIn("src/calc.py::compute_total", pref_sym)
        self.assertIn("def compute_total(items):", pref_sym)

        # Sensitive file -> never prefetched
        pref_sec = pack_zero_turn_prefetch("cek isi .env dong", cwd=self.root)
        self.assertEqual(pref_sec, "")

        # Vague prompt -> zero noise
        pref_vague = pack_zero_turn_prefetch("bagaimana cara menghemat token?", cwd=self.root)
        self.assertEqual(pref_vague, "")

    def test_pre_invocation_injects_zero_turn_prefetch_on_tools_route(self) -> None:
        (self.root / "src").mkdir()
        calc = self.root / "src" / "calc.py"
        calc.write_text("def compute_total(items):\n    return sum(items)\n", encoding="utf-8")

        fake_decision = {
            "route": "tools",
            "reason": "explicit_edit",
            "router_source": "heuristic",
            "router_ms": 1,
            "requires_post_review": False,
            "plan_prespin": False,
            "target_hints": ["src/calc.py"],
        }
        with (
            patch.dict(os.environ, {"FROSTBYTE_ZERO_TURN_PREFETCH": "1", "FROSTBYTE_AUTO_ROUTE": "smart"}),
            patch("frostbyte.smart_router.classify_prompt_hybrid", return_value=fake_decision),
        ):
            out = handle_pre_invocation(
                {
                    "conversationId": "conv-prefetch-test",
                    "cwd": str(self.root),
                    "userInput": "fix bug di calc.py bagian `compute_total`",
                },
                config=self.cfg,
            )
        steps = out.get("injectSteps") or []
        self.assertTrue(steps)
        msg = steps[0]["systemMessage"]["systemMessage"]
        self.assertIn("[FrostByte Zero-Turn Prefetch", msg)
        self.assertIn("def compute_total(items):", msg)

        # Respects FROSTBYTE_ZERO_TURN_PREFETCH=0 kill-switch (prefetch off, Head-Shot independent)
        with (
            patch.dict(
                os.environ,
                {"FROSTBYTE_ZERO_TURN_PREFETCH": "0", "FROSTBYTE_AUTO_ROUTE": "smart"},
            ),
            patch("frostbyte.smart_router.classify_prompt_hybrid", return_value=fake_decision),
        ):
            out_off = handle_pre_invocation(
                {
                    "conversationId": "conv-prefetch-test-off",
                    "cwd": str(self.root),
                    "userInput": "fix bug di calc.py bagian `compute_total`",
                },
                config=self.cfg,
            )
        steps_off = out_off.get("injectSteps") or []
        if steps_off:
            msg_off = steps_off[0]["systemMessage"]["systemMessage"]
            self.assertNotIn("[FrostByte Zero-Turn Prefetch", msg_off)
            self.assertIn("[FrostByte Head-Shot Target Pack", msg_off)

        # Disabling both prefetch and Head-Shot yields empty {}
        with (
            patch.dict(
                os.environ,
                {
                    "FROSTBYTE_ZERO_TURN_PREFETCH": "0",
                    "FROSTBYTE_HEADSHOT": "0",
                    "FROSTBYTE_AUTO_ROUTE": "smart",
                },
            ),
            patch("frostbyte.smart_router.classify_prompt_hybrid", return_value=fake_decision),
        ):
            out_both_off = handle_pre_invocation(
                {
                    "conversationId": "conv-prefetch-test-both-off",
                    "cwd": str(self.root),
                    "userInput": "fix bug di calc.py bagian `compute_total`",
                },
                config=self.cfg,
            )
        self.assertEqual(out_both_off, {})

if __name__ == "__main__":
    unittest.main()
