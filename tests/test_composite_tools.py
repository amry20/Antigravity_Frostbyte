"""Tests for composite MCP tools (<=8.8KB cap, read_slices, apply_edits, batch_search) and benchmark."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from frostbyte.benchmark import format_benchmark_report, run_benchmark
from frostbyte.composite_tools import apply_edits, batch_search, cap_utf8_bytes, read_slices
from frostbyte.config import Config
from frostbyte.mcp_server import handle_mcp_request


class CompositeToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = Config(data_dir=self.root / ".fb_data")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cap_utf8_bytes_strict_limit(self) -> None:
        text = ("é" * 5000) + ("x" * 5000)
        capped = cap_utf8_bytes(text, max_bytes=8800)
        self.assertLessEqual(len(capped.encode("utf-8")), 8800)
        self.assertIn("capped at 8,800 B", capped)

    def test_read_slices_multiple_files(self) -> None:
        f1 = self.root / "a.py"
        f2 = self.root / "b.py"
        f1.write_text("line1\nline2\nline3\n", encoding="utf-8")
        f2.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")

        out = read_slices(
            [
                {"path": str(f1), "start_line": 2, "end_line": 3},
                {"path": str(f2), "start_line": 1, "end_line": 2},
            ]
        )
        self.assertIn("2: line2", out)
        self.assertIn("1: alpha", out)
        self.assertNotIn("gamma", out)

    def test_apply_edits_atomic_rollback_and_verify(self) -> None:
        f1 = self.root / "x.py"
        f2 = self.root / "y.py"
        f1.write_text("VAL = 1\n", encoding="utf-8")
        f2.write_text("OTHER = 2\n", encoding="utf-8")

        # Fail atomically if second edit target is missing -> f1 must remain untouched
        bad = apply_edits(
            [
                {"path": str(f1), "target": "VAL = 1", "replacement": "VAL = 99"},
                {"path": str(f2), "target": "NON_EXISTENT", "replacement": "Z"},
            ]
        )
        self.assertIn("error", bad)
        self.assertEqual(bad["applied"], 0)
        self.assertEqual(f1.read_text(encoding="utf-8"), "VAL = 1\n")

        # Valid multi-file edit + verify command
        ok = apply_edits(
            [
                {"path": str(f1), "target": "VAL = 1", "replacement": "VAL = 42"},
                {"path": str(f2), "target": "OTHER = 2", "replacement": "OTHER = 43"},
            ],
            root=self.root,
            verify=f'"{sys.executable}" -c "print(42 + 43)"',
        )
        self.assertEqual(ok["applied"], 2)
        self.assertEqual(ok["verify"]["exit_code"], 0)
        self.assertIn("85", ok["verify"]["output"])
        self.assertEqual(f1.read_text(encoding="utf-8"), "VAL = 42\n")

    def test_batch_search_and_mcp_roundtrip(self) -> None:
        (self.root / "mod.py").write_text("def gnss_fix():\n    return 'RTK_FIXED'\n", encoding="utf-8")
        res = batch_search(["gnss_fix", "RTK_FIXED", "missing_sym"], root=self.root)
        self.assertIn("gnss_fix", res)
        self.assertIn("RTK_FIXED", res)
        self.assertIn("(0 hits)", res)

        mcp_res = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "fb_read_slices",
                    "arguments": {"requests": [{"path": str(self.root / "mod.py"), "start_line": 1, "end_line": 2}]},
                },
            },
            self.cfg,
        )
        self.assertFalse(mcp_res["result"].get("isError"))
        self.assertIn("gnss_fix", mcp_res["result"]["content"][0]["text"])

    def test_offline_transcript_benchmark(self) -> None:
        t1 = self.root / "t1.jsonl"
        t2 = self.root / "t2.jsonl"
        t1.write_text(
            "\n".join(
                [
                    json.dumps({"role": "model", "parts": [{"functionCall": {"name": "fb_batch_search"}}]}),
                    json.dumps({"role": "user", "parts": [{"functionResponse": {"name": "fb_batch_search", "response": {"output": "ok"}}}]}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        t2.write_text(
            "\n".join(
                [
                    json.dumps({"role": "model", "parts": [{"functionCall": {"name": "read_file"}}]}),
                    json.dumps({"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": "x" * 2048}}}]}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        report = run_benchmark([t1, t2])
        self.assertEqual(report["total_sessions"], 2)
        self.assertEqual(report["with_frostbyte"]["sessions"], 1)
        self.assertEqual(report["baseline"]["sessions"], 1)
        text = format_benchmark_report(report)
        self.assertIn("With FrostByte", text)
        self.assertIn("Baseline", text)

    def test_read_slices_symbol_and_outline(self) -> None:
        py = self.root / "calc.py"
        py.write_text(
            "class Calc:\n    def add(self, a: int, b: int) -> int:\n        return a + b\n\n    def mul(self, a: int, b: int) -> int:\n        return a * b\n",
            encoding="utf-8",
        )
        out = read_slices(
            [
                {"path": "calc.py", "outline": True},
                {"path": "calc.py", "symbol": "Calc.add"},
            ],
            root=self.root,
        )
        self.assertIn("calc.py (outline)", out)
        self.assertIn("Calc.add", out)
        self.assertIn("return a + b", out)
        self.assertNotIn("return a * b", out)

    def test_apply_edits_symbolic_full_and_scoped_and_rollback(self) -> None:
        py = self.root / "ops.py"
        orig = (
            "def first():\n"
            "    x = 1\n"
            "    return x\n\n"
            "def second():\n"
            "    x = 1\n"
            "    return x\n"
        )
        py.write_text(orig, encoding="utf-8")

        # Scoped edit inside `second` only (leaves `first` untouched)
        res = apply_edits(
            [{"path": "ops.py", "symbol": "second", "target": "x = 1", "replacement": "x = 42"}],
            root=self.root,
        )
        self.assertEqual(res["applied"], 1)
        text = py.read_text(encoding="utf-8")
        self.assertIn("def first():\n    x = 1", text)
        self.assertIn("def second():\n    x = 42", text)

        # Full symbol replacement on `first`
        res2 = apply_edits(
            [{"path": "ops.py", "symbol": "first", "replacement": "def first():\n    return 99\n"}],
            root=self.root,
        )
        self.assertEqual(res2["applied"], 1)
        self.assertIn("return 99", py.read_text(encoding="utf-8"))

        # Broken Python syntax in symbol edit rolls back atomically
        before = py.read_text(encoding="utf-8")
        res3 = apply_edits(
            [{"path": "ops.py", "symbol": "first", "replacement": "def first(:\n    return 0\n"}],
            root=self.root,
        )
        self.assertEqual(res3["applied"], 0)
        self.assertIn("syntax check failed", res3["error"])
        self.assertEqual(py.read_text(encoding="utf-8"), before)

    def test_mcp_exclude_tools_slims_schema(self) -> None:
        import os
        old = os.environ.get("FROSTBYTE_MCP_EXCLUDE_TOOLS")
        os.environ["FROSTBYTE_MCP_EXCLUDE_TOOLS"] = "fb_fetch,fb_batch"
        try:
            res = handle_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, self.cfg)
            names = {t["name"] for t in res["result"]["tools"]}
            self.assertNotIn("fb_fetch", names)
            self.assertNotIn("fb_batch", names)
            self.assertIn("fb_apply_edits", names)
        finally:
            if old is None:
                os.environ.pop("FROSTBYTE_MCP_EXCLUDE_TOOLS", None)
            else:
                os.environ["FROSTBYTE_MCP_EXCLUDE_TOOLS"] = old


if __name__ == "__main__":
    unittest.main()
