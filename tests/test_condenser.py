"""Unit tests for Level 1 deterministic condenser."""

from __future__ import annotations

import json
import unittest

import tests._path  # noqa: F401
from frostbyte.condenser import condense, strip_ansi


class TestCondenser(unittest.TestCase):
    def test_empty_and_small_passthrough(self) -> None:
        empty = condense("")
        self.assertEqual(empty.text, "")
        self.assertFalse(empty.condensed)

        small = condense("On branch main\nnothing to commit\n")
        self.assertEqual(small.text, "On branch main\nnothing to commit\n")
        self.assertFalse(small.condensed)

    def test_strip_ansi_and_progress_cr(self) -> None:
        raw = "\x1b[32mBuilding\x1b[0m\n10%\r50%\r100% done\n"
        self.assertEqual(strip_ansi(raw), "Building\n100% done\n")

    def test_strip_powershell_clixml(self) -> None:
        raw = (
            "Directory: D:\\test\n"
            "#< CLIXML\n"
            "<Objs Version=\"1.1.0.1\" xmlns=\"http://schemas.microsoft.com/powershell/2004/04\">"
            "<Obj S=\"progress\" RefId=\"0\"><TN RefId=\"0\"><T>System.Object</T></TN><MS><PR N=\"Record\"><AV>Preparing</AV></PR></MS></Obj>"
            "<S S=\"Error\">ParserError: syntax error_x000D__x000A_</S>"
            "</Objs>"
        )
        cleaned = strip_ansi(raw)
        self.assertNotIn("CLIXML", cleaned)
        self.assertNotIn("<Objs", cleaned)
        self.assertIn("ParserError: syntax error", cleaned)
        self.assertIn("Directory: D:\\test", cleaned)

    def test_dedup_consecutive_lines_and_whitespace(self) -> None:
        lines = ["tick"] * 25 + ["", "", "", "", "finished"]
        raw = "\n".join(lines)
        res = condense(raw, max_bytes=2048)
        self.assertTrue(res.condensed)
        self.assertIn("repeated 24 more times", res.text)
        self.assertIn("finished", res.text)
        self.assertNotIn("\n\n\n", res.text)

    def test_head_tail_preserves_errors_and_test_summary(self) -> None:
        middle = [f"compiling module_{i}.py ... ok" for i in range(300)]
        middle[150] = "ERROR: failed to compile module_150.py at line 42"
        lines = ["=== BUILD START ==="] + middle + ["=== 299 passed, 1 failed ==="]
        raw = "\n".join(lines)

        res = condense(raw, max_bytes=1500)
        self.assertTrue(res.condensed)
        self.assertLessEqual(res.out_bytes, 1500)
        self.assertIn("[frostbyte: condensed", res.text)
        self.assertIn("lines omitted", res.text)
        self.assertIn("ERROR: failed to compile module_150.py at line 42", res.text)
        self.assertIn("=== 299 passed, 1 failed ===", res.text)

    def test_json_summarization_preserves_error_entries(self) -> None:
        payload = {
            "status": "failed",
            "total": 200,
            "items": [{"id": i, "name": f"row_{i}", "ok": True} for i in range(180)],
            "errors": [{"id": 99, "error": "TimeoutError on node-99"}],
        }
        raw = json.dumps(payload, indent=2)
        res = condense(raw, max_bytes=1500)
        self.assertTrue(res.condensed)
        self.assertIn("json", res.strategy)
        self.assertIn("TimeoutError on node-99", res.text)
        self.assertLessEqual(res.out_bytes, 1500)

    def test_jsonl_summarization_preserves_failures(self) -> None:
        rows = [
            json.dumps({"seq": i, "level": "INFO", "msg": "heartbeat ok " + ("x" * 60)})
            for i in range(80)
        ]
        rows[42] = json.dumps({"seq": 42, "level": "ERROR", "error": "disk full on /dev/sda1"})
        raw = "\n".join(rows)
        res = condense(raw, max_bytes=1500)
        self.assertTrue(res.condensed)
        self.assertIn("jsonl", res.strategy)
        self.assertIn("disk full on /dev/sda1", res.text)
        self.assertLessEqual(res.out_bytes, 1500)

    def test_json_array_uses_compact_table_encoding(self) -> None:
        rows = [{"id": i, "name": f"svc_{i}", "status": "ok", "ms": 10 + i} for i in range(60)]
        raw = json.dumps(rows, indent=2)
        res = condense(raw, max_bytes=1500)
        self.assertTrue(res.condensed)
        self.assertIn("json", res.strategy)
        self.assertIn("#TABLE", res.text)
        self.assertIn("cols=id|name|status|ms", res.text)
        self.assertIn("0|svc_0|ok|10", res.text)
        self.assertLessEqual(res.out_bytes, 1500)

    def test_safe_mode_oversized_output_is_capped_and_preserves_signal(self) -> None:
        filler = "\n".join(f"DEBUG line {i}: " + ("x" * 120) for i in range(600))
        raw = (
            "Starting build...\n"
            + filler
            + "\nTraceback (most recent call last):\n"
            + '  File "app.py", line 42, in run\n'
            + "    raise ValueError('boom')\n"
            + "ValueError: boom\n"
            + "\n".join(f"AFTER line {i}" for i in range(50))
        )
        res = condense(raw, max_bytes=2048, safe_max_bytes=4096)
        self.assertTrue(res.condensed)
        self.assertEqual(res.strategy, "safe_mode:stack_trace+capped")
        self.assertLessEqual(res.out_bytes, 4096)
        self.assertIn("Traceback (most recent call last):", res.text)
        self.assertIn("ValueError: boom", res.text)


if __name__ == "__main__":
    unittest.main()
