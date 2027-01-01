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

    def test_evidence_budget_preserves_exact_lines_and_continuation(self) -> None:
        import re
        f = self.root / "evidence.txt"
        lines = [f"evidence_{i:04d} " + "é" * 45 for i in range(300)]
        f.write_text("\n".join(lines), encoding="utf-8")
        out = read_slices([{"path": str(f), "start_line": 1, "end_line": 300}])
        self.assertLessEqual(len(out.encode("utf-8")), 10000)
        self.assertIn("PARTIAL", out)
        numbered = re.findall(r"(?m)^(\d+): (.*)$", out)
        self.assertTrue(numbered)
        for n, text in numbered:
            self.assertEqual(text, lines[int(n) - 1])
        next_line = int(re.search(r"start_line=(\d+)", out).group(1))
        self.assertEqual(next_line, int(numbered[-1][0]) + 1)
        resumed = read_slices([{"path": str(f), "start_line": next_line, "end_line": next_line + 2}])
        self.assertIn(lines[next_line - 1], resumed)

    def test_search_default_budget_does_not_expand_with_context(self) -> None:
        f = self.root / "matches.py"
        f.write_text("\n".join(f"needle_{i} = '" + "x" * 180 + "'" for i in range(200)), encoding="utf-8")
        out = batch_search([{"path": str(f), "pattern": "needle"}], max_results_per_query=100, context_lines=3)
        self.assertLessEqual(len(out.encode("utf-8")), 7500)
        self.assertTrue("TRUNCATED" in out or "capped" in out or "omitted" in out)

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

    def test_read_slices_by_context_store_source_id_via_mcp(self) -> None:
        from frostbyte.context_store import ContextStore

        store = ContextStore(self.cfg.context_db_path)
        raw = "\n".join(f"diag_line_{i}" for i in range(1, 31))
        idx = store.index_text("cmd:diag", raw)

        mcp_res = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "fb_read_slices",
                    "arguments": {
                        "requests": [
                            {"source_id": idx.source_id, "start_line": 10, "end_line": 14},
                        ]
                    },
                },
            },
            self.cfg,
        )
        self.assertFalse(mcp_res["result"].get("isError"))
        out = mcp_res["result"]["content"][0]["text"]
        self.assertIn(f"source_id={idx.source_id}", out)
        self.assertIn("10: diag_line_10", out)
        self.assertIn("14: diag_line_14", out)
        self.assertNotIn("diag_line_15", out)

        fallback_res = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {
                    "name": "fb_read_slices",
                    "arguments": {
                        "requests": [
                            {
                                "source_id": idx.source_id,
                                "path": "missing_label_only.json",
                                "start_line": 10,
                                "end_line": 12,
                            },
                        ]
                    },
                },
            },
            self.cfg,
        )
        self.assertFalse(fallback_res["result"].get("isError"))
        fallback_out = fallback_res["result"]["content"][0]["text"]
        self.assertIn(f"source_id={idx.source_id}", fallback_out)
        self.assertIn("10: diag_line_10", fallback_out)
        self.assertIn("12: diag_line_12", fallback_out)
        self.assertNotIn("file not found", fallback_out)
        self.assertEqual(Config(data_dir=self.root).max_bytes, 8192)
        with unittest.mock.patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop("FROSTBYTE_MAX_BYTES", None)
            self.assertEqual(Config.from_env().max_bytes, 8192)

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

    def test_apply_edits_preserves_lf_and_crlf_line_endings(self) -> None:
        lf_file = self.root / "lf.py"
        crlf_file = self.root / "crlf.py"
        lf_file.write_bytes(b"def a():\n    x = 1\n    return x\n")
        crlf_file.write_bytes(b"def b():\r\n    y = 2\r\n    return y\r\n")

        res = apply_edits(
            [
                {"path": "lf.py", "target": "x = 1", "replacement": "x = 10\n    x += 1"},
                {"path": "crlf.py", "target": "y = 2", "replacement": "y = 20\n    y += 1"},
            ],
            root=self.root,
        )
        self.assertEqual(res["applied"], 2)
        lf_raw = lf_file.read_bytes()
        crlf_raw = crlf_file.read_bytes()
        self.assertNotIn(b"\r\n", lf_raw)
        self.assertEqual(lf_raw, b"def a():\n    x = 10\n    x += 1\n    return x\n")
        self.assertIn(b"\r\n", crlf_raw)
        self.assertEqual(crlf_raw, b"def b():\r\n    y = 20\r\n    y += 1\r\n    return y\r\n")

        # Symbol edit also preserves CRLF and LF separately
        res_sym = apply_edits(
            [
                {"path": "lf.py", "symbol": "a", "target": "return x", "replacement": "return x + 1"},
                {"path": "crlf.py", "symbol": "b", "target": "return y", "replacement": "return y + 1"},
            ],
            root=self.root,
        )
        self.assertEqual(res_sym["applied"], 2)
        self.assertNotIn(b"\r\n", lf_file.read_bytes())
        self.assertEqual(crlf_file.read_bytes(), b"def b():\r\n    y = 20\r\n    y += 1\r\n    return y + 1\r\n")

    def test_apply_edits_rejects_ambiguous_literal_without_replace_all(self) -> None:
        f = self.root / "dup.py"
        original = b"VAL = 1\nOTHER = 2\nVAL = 1\n"
        f.write_bytes(original)

        bad = apply_edits(
            [{"path": "dup.py", "target": "VAL = 1", "replacement": "VAL = 9"}],
            root=self.root,
        )
        self.assertEqual(bad["applied"], 0)
        self.assertIn("matched 2 times", bad["error"])
        self.assertEqual(f.read_bytes(), original)

        ok = apply_edits(
            [{"path": "dup.py", "target": "VAL = 1", "replacement": "VAL = 9", "replace_all": True}],
            root=self.root,
        )
        self.assertEqual(ok["applied"], 1)
        self.assertEqual(f.read_bytes(), b"VAL = 9\nOTHER = 2\nVAL = 9\n")

    def test_batch_search_handles_single_file_and_bad_regex(self) -> None:
        f = self.root / "single.py"
        f.write_text("alpha = 1\nflag = '--no-heading'\n", encoding="utf-8")
        res = batch_search(
            [
                {"pattern": "alpha", "path": "single.py"},
                {"pattern": "--no-heading", "path": "single.py", "regex": False},
                {"pattern": "[unclosed", "path": "single.py", "regex": True},
            ],
            root=self.root,
        )
        self.assertIn("single.py:1:", res)
        self.assertIn("single.py:2:", res)
        self.assertIn("[invalid regex:", res)

    def test_apply_edits_rolls_back_on_write_oserror(self) -> None:
        from unittest.mock import patch

        f1 = self.root / "one.py"
        f2 = self.root / "two.py"
        orig1 = b"A = 1\n"
        orig2 = b"B = 2\n"
        f1.write_bytes(orig1)
        f2.write_bytes(orig2)

        real_write_bytes = Path.write_bytes

        def flaky_write_bytes(self_path: Path, data: bytes) -> int:
            if self_path.name.startswith(".fb-edit-") and data == b"B = 88\n":
                raise PermissionError("simulated disk lock")
            return real_write_bytes(self_path, data)

        with patch.object(Path, "write_bytes", flaky_write_bytes):
            res = apply_edits(
                [
                    {"path": "one.py", "target": "A = 1", "replacement": "A = 99"},
                    {"path": "two.py", "target": "B = 2", "replacement": "B = 88"},
                ],
                root=self.root,
            )

        self.assertEqual(res["applied"], 0)
        self.assertIn("rollback: complete", res["error"])
        self.assertEqual(f1.read_bytes(), orig1)
        self.assertEqual(f2.read_bytes(), orig2)

    def test_read_slices_empty_file_and_rg_fallback(self) -> None:
        from unittest.mock import patch
        from frostbyte.symbol_reader import extract_symbol

        empty = self.root / "empty.txt"
        empty.write_text("", encoding="utf-8")
        out = read_slices([{"path": "empty.txt", "start_line": 1, "end_line": 10}], root=self.root)
        self.assertIn("empty.txt:0-0 (of 0)", out)
        self.assertIn("(empty file)", out)

        cfile = self.root / "demo.js"
        cfile.write_text(
            "function foo() {\n    // { stray open brace\n    /* } stray close brace */\n    return 1;\n}\nfunction bar() { return 2; }\n",
            encoding="utf-8",
        )
        rc, sym_out, _, _, _ = extract_symbol(cfile, "foo")
        self.assertEqual(rc, 0)
        self.assertIn("return 1;", sym_out)
        self.assertNotIn("bar", sym_out)

        with patch("frostbyte.composite_tools._search_with_rg", return_value=None):
            s_out = batch_search([{"pattern": "return 1", "path": "demo.js"}], root=self.root)
        self.assertIn("demo.js:4:", s_out)

    def test_mcp_null_args_and_notification_without_id(self) -> None:
        # Notification without "id" must return None per JSON-RPC 2.0
        self.assertIsNone(handle_mcp_request({"jsonrpc": "2.0", "method": "initialized"}, self.cfg))

        # Null integer args must not raise TypeError
        mcp_res = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {
                    "name": "fb_batch",
                    "arguments": {"commands": [], "queries": [], "timeout_ms": None},
                },
            },
            self.cfg,
        )
        self.assertFalse(mcp_res["result"].get("isError"))
        self.assertIn("No commands provided", mcp_res["result"]["content"][0]["text"])

        search_res = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 100,
                "method": "tools/call",
                "params": {
                    "name": "fb_search",
                    "arguments": {"queries": ["anything"], "limit": None, "max_bytes": None, "source_id": ""},
                },
            },
            self.cfg,
        )
        self.assertFalse(search_res["result"].get("isError"))

        # fb_execute must close stdin (DEVNULL) so input() fails with EOF instead of reading MCP pipe
        exec_res = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 101,
                "method": "tools/call",
                "params": {
                    "name": "fb_execute",
                    "arguments": {"language": "python", "code": "import sys; print(repr(sys.stdin.read()))"},
                },
            },
            self.cfg,
        )
        self.assertFalse(exec_res["result"].get("isError"))
        self.assertIn("''", exec_res["result"]["content"][0]["text"])

        # Non-list parameters must return clean isError instead of iterating strings
        bad_list = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 102,
                "method": "tools/call",
                "params": {
                    "name": "fb_read_slices",
                    "arguments": {"requests": "not-a-list"},
                },
            },
            self.cfg,
        )
        self.assertTrue(bad_list["result"].get("isError"))

        # Malformed edit item returns clean error
        bad_edit = apply_edits(["not-a-dict"], root=self.root)  # type: ignore[list-item]
        self.assertEqual(bad_edit["applied"], 0)
        self.assertIn("expected object", bad_edit["error"])

    def test_fallback_skips_binary_and_empty_inputs_return_notice(self) -> None:
        from unittest.mock import patch

        (self.root / "blob.bin").write_bytes(b"\x00\xffneedle_here\x00")
        (self.root / "clean.txt").write_text("needle_here\n", encoding="utf-8")
        with patch("frostbyte.composite_tools._search_with_rg", return_value=None):
            out = batch_search([{"pattern": "needle_here"}], root=self.root)
        self.assertIn("clean.txt:1:", out)
        self.assertNotIn("blob.bin", out)
        self.assertIn("no valid search queries", batch_search([{}], root=self.root))
        self.assertIn("no valid slices", read_slices([{}], root=self.root))

    def test_apply_edits_verify_timeout_kills_grandchild_without_hang(self) -> None:
        import sys
        import time

        target = self.root / "verify_hang.txt"
        target.write_text("before\n", encoding="utf-8")
        inner = (
            "import subprocess, sys, time; "
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)']); "
            "time.sleep(8)"
        )
        cmd = f'"{sys.executable}" -c "{inner}"'
        t0 = time.monotonic()
        res = apply_edits(
            [{"path": "verify_hang.txt", "target": "before", "replacement": "after"}],
            root=self.root,
            verify=cmd,
            verify_timeout=1,
        )
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 3.5)
        self.assertEqual(res["applied"], 1)
        self.assertEqual(res["verify"]["exit_code"], -1)
        self.assertIn("timed out", res["verify"]["output"].lower())

    def test_batch_search_rg_timeout_does_not_fallback_to_python(self) -> None:
        from unittest.mock import patch

        (self.root / "sample.txt").write_text("needle\n", encoding="utf-8")
        with (
            patch("shutil.which", return_value="rg"),
            patch("frostbyte.composite_tools.run_bounded_subprocess", return_value=(-1, "", "", True, False)),
            patch("frostbyte.composite_tools._search_python_fallback") as mock_fb,
        ):
            out = batch_search([{"pattern": "needle"}], root=self.root)
        self.assertIn("search timed out", out)
        mock_fb.assert_not_called()

    def test_rg_passes_max_columns_and_python_fallback_bounds_long_lines(self) -> None:
        from unittest.mock import patch

        (self.root / "minified.js").write_text(("x" * 10000) + "hidden_tail\n", encoding="utf-8")
        captured_cmds: list[list[str]] = []

        def _fake_run(cmd: list[str], **_kwargs: object):
            captured_cmds.append(list(cmd))
            return (1, "", "", False, False)

        with (
            patch("shutil.which", return_value="rg"),
            patch("frostbyte.composite_tools.run_bounded_subprocess", side_effect=_fake_run),
        ):
            batch_search([{"pattern": "hidden_tail"}], root=self.root)
        self.assertTrue(captured_cmds)
        self.assertIn("--max-columns", captured_cmds[0])

        with patch("frostbyte.composite_tools._search_with_rg", return_value=None):
            out = batch_search([{"pattern": "hidden_tail"}], root=self.root)
        # Line scanning is capped at 4096 chars per line to guard against single-line ReDoS.
        self.assertIn("(0 hits)", out)

    def test_read_slices_streams_large_files_without_full_read(self) -> None:
        big = self.root / "huge.log"
        line = ("A" * 100) + "\n"
        # > 2 MB file (~2.5 MB)
        with big.open("w", encoding="utf-8") as fh:
            for i in range(25_000):
                fh.write(f"line-{i + 1:05d} {line}")
        out = read_slices([{"path": "huge.log", "start_line": 2, "end_line": 4}], root=self.root)
        self.assertIn("2: line-00002", out)
        self.assertIn("4: line-00004", out)
        self.assertIn("(of 4+)", out)

    def test_mcp_strict_arg_validation_rejects_wrong_and_missing_params(self) -> None:
        # 1) fb_read_slices with wrong param 'slices' instead of 'requests'
        r1 = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 201,
                "method": "tools/call",
                "params": {"name": "fb_read_slices", "arguments": {"slices": [{"path": "a.py"}]}},
            },
            self.cfg,
        )
        self.assertTrue(r1["result"].get("isError"))
        txt1 = r1["result"]["content"][0]["text"]
        self.assertIn("slices", txt1)
        self.assertIn("requests", txt1)
        self.assertNotIn("no slices requested", txt1)

        # 2) fb_execute with wrong param 'command' instead of 'language' + 'code'
        r2 = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 202,
                "method": "tools/call",
                "params": {"name": "fb_execute", "arguments": {"command": "git log -n 5 --oneline"}},
            },
            self.cfg,
        )
        self.assertTrue(r2["result"].get("isError"))
        txt2 = r2["result"]["content"][0]["text"]
        self.assertIn("command", txt2)
        self.assertIn("language", txt2)
        self.assertIn("code", txt2)
        self.assertNotIn("exit 0", txt2)

        # 3) fb_execute with empty code must fail explicitly (never silent exit 0)
        r3 = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 203,
                "method": "tools/call",
                "params": {"name": "fb_execute", "arguments": {"language": "python", "code": "   "}},
            },
            self.cfg,
        )
        self.assertTrue(r3["result"].get("isError"))
        self.assertIn("code", r3["result"]["content"][0]["text"])

        # 4) fb_read_slices with empty requests list and unknown item key
        r4 = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 204,
                "method": "tools/call",
                "params": {"name": "fb_read_slices", "arguments": {"requests": []}},
            },
            self.cfg,
        )
        self.assertTrue(r4["result"].get("isError"))
        self.assertIn("requests", r4["result"]["content"][0]["text"])

        r5 = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 205,
                "method": "tools/call",
                "params": {"name": "fb_read_slices", "arguments": {"requests": [{"file": "a.py"}]}},
            },
            self.cfg,
        )
        self.assertTrue(r5["result"].get("isError"))
        txt5 = r5["result"]["content"][0]["text"]
        self.assertIn("file", txt5)
        self.assertIn("path", txt5)

        # 5) fb_batch_search with wrong param name and wrong item key
        r6 = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 206,
                "method": "tools/call",
                "params": {"name": "fb_batch_search", "arguments": {"pattern": "UseNativeADSend"}},
            },
            self.cfg,
        )
        self.assertTrue(r6["result"].get("isError"))
        txt6 = r6["result"]["content"][0]["text"]
        self.assertIn("pattern", txt6)
        self.assertIn("queries", txt6)

        r7 = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 207,
                "method": "tools/call",
                "params": {"name": "fb_batch_search", "arguments": {"queries": [{"text": "foo"}]}},
            },
            self.cfg,
        )
        self.assertTrue(r7["result"].get("isError"))
        self.assertIn("text", r7["result"]["content"][0]["text"])

        # 6) fb_stats with unexpected arg
        r8 = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 208,
                "method": "tools/call",
                "params": {"name": "fb_stats", "arguments": {"verbose": True}},
            },
            self.cfg,
        )
        self.assertTrue(r8["result"].get("isError"))
        self.assertIn("verbose", r8["result"]["content"][0]["text"])

    def test_batch_search_respects_gitignore_and_cbmignore_in_rg_and_fallback(self) -> None:
        from unittest.mock import patch

        (self.root / ".gitignore").write_text("generated/\n*.generated.cs\n!important.generated.cs\n", encoding="utf-8")
        (self.root / ".cbmignore").write_text("Digitizer_CSW/\n", encoding="utf-8")

        # Noise / published / generated files that must be excluded
        (self.root / "Digitizer_CSW" / "Config").mkdir(parents=True)
        (self.root / "Digitizer_CSW" / "Default").mkdir(parents=True)
        (self.root / "Digitizer_CSW" / "Config" / "AppConfig.json").write_text(
            '{"UseNativeADSend": true}\n', encoding="utf-8"
        )
        (self.root / "Digitizer_CSW" / "Default" / "AppConfig.json").write_text(
            '{"UseNativeADSend": true}\n', encoding="utf-8"
        )
        (self.root / "generated").mkdir(parents=True)
        (self.root / "generated" / "auto.cs").write_text("bool UseNativeADSend = true;\n", encoding="utf-8")
        (self.root / "noise.generated.cs").write_text("bool UseNativeADSend = true;\n", encoding="utf-8")

        # Real source files + negated file that must be included
        (self.root / "NSIDigitizerCSW" / "Config").mkdir(parents=True)
        (self.root / "NSIDigitizerCSW" / "Config" / "AppConfig.json").write_text(
            '{"UseNativeADSend": true}\n', encoding="utf-8"
        )
        (self.root / "NSIDigitizerCSW" / "DigitizerCSW.cs").write_text(
            "var flag = UseNativeADSend;\n", encoding="utf-8"
        )
        (self.root / "important.generated.cs").write_text("var keep = UseNativeADSend;\n", encoding="utf-8")

        # 1) Pure-Python fallback
        with patch("frostbyte.composite_tools._search_with_rg", return_value=None):
            out_fb = batch_search(["UseNativeADSend"], root=self.root)
        self.assertIn("NSIDigitizerCSW", out_fb)
        self.assertIn("DigitizerCSW.cs", out_fb)
        self.assertIn("important.generated.cs", out_fb)
        self.assertNotIn("Digitizer_CSW", out_fb)
        self.assertNotIn("generated/auto.cs", out_fb)
        self.assertNotIn("generated\\auto.cs", out_fb)
        self.assertNotIn("noise.generated.cs", out_fb)

        # 2) Real ripgrep path (when rg is installed) — even without .git directory
        import shutil

        if shutil.which("rg"):
            out_rg = batch_search(["UseNativeADSend"], root=self.root)
            self.assertIn("NSIDigitizerCSW", out_rg)
            self.assertIn("DigitizerCSW.cs", out_rg)
            self.assertIn("important.generated.cs", out_rg)
            self.assertNotIn("Digitizer_CSW", out_rg)
            self.assertNotIn("generated/auto.cs", out_rg)
            self.assertNotIn("generated\\auto.cs", out_rg)
            self.assertNotIn("noise.generated.cs", out_rg)

    def test_batch_search_single_file_not_silently_capped_at_5_and_marks_truncated(self) -> None:
        from unittest.mock import patch

        web_c = self.root / "web_server.c"
        routes = [
            "/api/login",
            "/api/status",
            "/api/config",
            "/api/license",
            "/api/license/upload",
            "/api/license/reboot",
            "/api/tailscale",
            "/ws",
            "/*",
        ]
        web_c.write_text(
            "\n".join(f'httpd_register_uri_handler(srv, "{r}");' for r in routes) + "\n",
            encoding="utf-8",
        )

        # Default limit (20) must return ALL 9 hits in a single file (never silently capped at 5)
        out_all = batch_search([{"pattern": "httpd_register_uri_handler", "path": "web_server.c"}], root=self.root)
        for r in routes:
            self.assertIn(r, out_all)
        self.assertIn("(9 hits)", out_all)
        self.assertNotIn("TRUNCATED:", out_all)

        # Explicit limit=5 must clearly emit TRUNCATED warning in both rg and Python fallback
        out_cap_rg = batch_search(
            [{"pattern": "httpd_register_uri_handler", "path": "web_server.c"}],
            root=self.root,
            max_results_per_query=5,
        )
        self.assertIn("TRUNCATED: showing 5 of 5+ hits, limit=5", out_cap_rg)

        with patch("frostbyte.composite_tools._search_with_rg", return_value=None):
            out_cap_fb = batch_search(
                [{"pattern": "httpd_register_uri_handler", "path": "web_server.c"}],
                root=self.root,
                max_results_per_query=5,
            )
        self.assertIn("TRUNCATED: showing 5 of 5+ hits, limit=5", out_cap_fb)

    def test_batch_search_preserves_subfolder_prefix_relative_to_root(self) -> None:
        from unittest.mock import patch

        main_dir = self.root / "main"
        main_dir.mkdir(parents=True, exist_ok=True)
        (main_dir / "app_main.c").write_text("void app_main(void) { ESP_LOGI(\"ok\"); }\n", encoding="utf-8")
        (main_dir / "CMakeLists.txt").write_text("# ESP_LOGI note\n", encoding="utf-8")

        out_rg = batch_search([{"pattern": "ESP_LOGI", "path": "main"}], root=self.root)
        self.assertIn("main/app_main.c:1:", out_rg)
        self.assertIn("main/CMakeLists.txt:1:", out_rg)

        with patch("frostbyte.composite_tools._search_with_rg", return_value=None):
            out_fb = batch_search([{"pattern": "ESP_LOGI", "path": "main"}], root=self.root)
        self.assertIn("main/app_main.c:1:", out_fb)
        self.assertIn("main/CMakeLists.txt:1:", out_fb)

    def test_read_slices_multi_slice_fairness_prevents_sibling_starvation(self) -> None:
        big = self.root / "big_doc.md"
        small = self.root / "MEMORY.md"
        big.write_text("\n".join(f"line {i}: " + ("x" * 110) for i in range(1, 140)), encoding="utf-8")
        small.write_text("# Memory\n- Gate 5 active\n- BYOM parity verified\n", encoding="utf-8")

        out = read_slices(
            [
                {"path": "big_doc.md"},
                {"path": "MEMORY.md", "query": "Gate 5"},
            ],
            root=self.root,
            max_bytes=8192,
        )
        self.assertIn("### big_doc.md:", out)
        self.assertIn("fair share of 8,192 B", out)
        self.assertIn("### MEMORY.md", out)
        self.assertIn("Gate 5 active", out)
        self.assertNotIn("remaining slices omitted", out)
        self.assertLessEqual(len(out.encode("utf-8")), 8192)

    def test_mcp_read_slices_enforces_20kb_per_turn_budget_across_parallel_burst(self) -> None:
        from dataclasses import replace as dc_replace
        from frostbyte.composite_tools import SAFE_NO_SPILL_MAX_BYTES
        from frostbyte.mcp_server import _reset_turn_slice_budget
        from frostbyte.edit_guards import default_read_tracker

        burst_cfg = dc_replace(self.cfg, guard_read_turn_max_bytes=12000)
        _reset_turn_slice_budget(str(burst_cfg.data_dir))
        for idx in range(3):
            p = self.root / f"burst_{idx}.py"
            p.write_text("\n".join(f"line_{i} = '{'x' * 90}'" for i in range(1, 100)), encoding="utf-8")

        def _call(idx: int, extra: dict | None = None) -> str:
            arg = {"requests": [{"path": str(self.root / f"burst_{idx}.py"), "start_line": 1, "end_line": 90}]}
            if extra:
                arg.update(extra)
            resp = handle_mcp_request(
                {"jsonrpc": "2.0", "id": 900 + idx, "method": "tools/call", "params": {"name": "fb_read_slices", "arguments": arg}},
                burst_cfg,
            )
            self.assertFalse(resp["result"].get("isError"))
            return resp["result"]["content"][0]["text"]

        # Parallel fb_read_slices calls in one turn must ALL return inline <= SAFE_NO_SPILL_MAX_BYTES
        # (never spilling to output.txt and never silently archiving to ContextStore).
        for idx in range(3):
            txt = _call(idx)
            self.assertIn("### ", txt)
            self.assertNotIn("[PARTIAL discovery:", txt)
            self.assertLessEqual(len(txt.encode("utf-8")), SAFE_NO_SPILL_MAX_BYTES)
        # First lines read inline must be credited in ReadTracker
        self.assertIsNone(
            default_read_tracker.check_edit(
                self.root / "burst_2.py",
                display_path="burst_2.py",
                target_start=1,
                target_end=5,
                require_raw_read=True,
            )
        )
        # Explicit max_bytes above 10,000 B is hard-clamped to SAFE_NO_SPILL_MAX_BYTES with no-spill notice
        p_big = self.root / "burst_big.py"
        p_big.write_text("\n".join(f"big_{i} = '{'y' * 90}'" for i in range(1, 300)), encoding="utf-8")
        resp_big = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 910,
                "method": "tools/call",
                "params": {
                    "name": "fb_read_slices",
                    "arguments": {"requests": [{"path": str(p_big)}], "max_bytes": 32768},
                },
            },
            burst_cfg,
        )
        t_big = resp_big["result"]["content"][0]["text"]
        self.assertLessEqual(len(t_big.encode("utf-8")), SAFE_NO_SPILL_MAX_BYTES)
        self.assertIn("[no-spill cap:", t_big)
        self.assertIn("[PARTIAL:", t_big)
        _reset_turn_slice_budget(str(burst_cfg.data_dir))

    def test_read_slices_ai_budget_per_item_max_bytes_max_lines_whole_file_and_waterfilling(self) -> None:
        from frostbyte.composite_tools import SAFE_NO_SPILL_MAX_BYTES
        from frostbyte.edit_guards import ReadTracker

        # 1. Whole-file read without end_line/max_lines must NOT silently cut at line 120 when file fits budget
        f_whole = self.root / "whole_200.py"
        f_whole.write_text("\n".join(f"w_{i} = {i}" for i in range(1, 201)) + "\n", encoding="utf-8")
        out_whole = read_slices([{"path": str(f_whole)}])
        self.assertIn("200: w_200 = 200", out_whole)
        self.assertNotIn("[PARTIAL:", out_whole)

        # 2. Per-item max_lines lets AI control exact line count from start_line
        out_ml = read_slices([{"path": str(f_whole), "start_line": 50, "max_lines": 25}])
        self.assertIn("50: w_50 = 50", out_ml)
        self.assertIn("74: w_74 = 74", out_ml)
        self.assertNotIn("75: w_75 = 75", out_ml)

        # 3. Per-item max_bytes lets AI allocate different budgets per file inside one call
        f_a = self.root / "alloc_a.py"
        f_b = self.root / "alloc_b.py"
        f_a.write_text("\n".join(f"a_{i:03d} = '{'a' * 50}'" for i in range(1, 201)) + "\n", encoding="utf-8")
        f_b.write_text("\n".join(f"b_{i:03d} = '{'b' * 50}'" for i in range(1, 201)) + "\n", encoding="utf-8")
        tracker = ReadTracker()
        out_custom = read_slices(
            [
                {"path": str(f_a), "max_bytes": 6000},
                {"path": str(f_b), "max_bytes": 2000},
            ],
            max_bytes=9000,
            read_tracker=tracker,
        )
        self.assertLessEqual(len(out_custom.encode("utf-8")), 9000)
        self.assertIn("6,000 B item budget", out_custom)
        self.assertIn("2,000 B item budget", out_custom)
        a_lines = [ln for ln in out_custom.splitlines() if "a_" in ln and ": a_" in ln]
        b_lines = [ln for ln in out_custom.splitlines() if "b_" in ln and ": b_" in ln]
        self.assertGreater(len(a_lines), len(b_lines) * 2)
        # ReadTracker Gate #1 must still block editing lines past the partial cutoff
        self.assertIsNotNone(
            tracker.check_edit(f_b, display_path="alloc_b.py", target_start=180, target_end=190, require_raw_read=True)
        )

        # 4. Water-filling: small slices stay 100% intact and large slices split remainder equally (no decay)
        f_small = self.root / "small.py"
        f_small.write_text("s_1 = 1\ns_2 = 2\ns_3 = 3\n", encoding="utf-8")
        out_wf = read_slices(
            [
                {"path": str(f_a)},
                {"path": str(f_small)},
                {"path": str(f_b)},
            ],
            max_bytes=8000,
        )
        self.assertLessEqual(len(out_wf.encode("utf-8")), 8000)
        self.assertIn("3: s_3 = 3", out_wf)
        a_wf = [ln for ln in out_wf.splitlines() if ": a_" in ln]
        b_wf = [ln for ln in out_wf.splitlines() if ": b_" in ln]
        # Both large files should get nearly equal line counts (no 45% vs 10% exponential decay)
        self.assertLessEqual(abs(len(a_wf) - len(b_wf)), 5)

        # 5. Hard no-spill ceiling holds even with function snapping active
        f_snap = self.root / "snap_near_10k.py"
        f_snap.write_text(
            "def big_fn():\n"
            + "\n".join(f"    v_{i:03d} = '{'z' * 55}'" for i in range(1, 220))
            + "\n    return 1\n",
            encoding="utf-8",
        )
        resp_snap = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 911,
                "method": "tools/call",
                "params": {
                    "name": "fb_read_slices",
                    "arguments": {"requests": [{"path": str(f_snap)}], "max_bytes": 10000},
                },
            },
            self.cfg,
        )
        snap_txt = resp_snap["result"]["content"][0]["text"]
        self.assertLessEqual(len(snap_txt.encode("utf-8")), SAFE_NO_SPILL_MAX_BYTES)

    def test_apply_edits_line_range_direct_scoped_and_read_gate(self) -> None:
        from frostbyte.edit_guards import ReadTracker

        target_file = self.root / "range_mod.py"
        target_file.write_bytes(
            b"def a():\r\n    x = 1\r\n    return x\r\n\r\ndef b():\r\n    x = 1\r\n    return x\r\n"
        )
        tracker = ReadTracker()

        # 1. Read-Before-Edit gate blocks unread line-range edit when require_raw_read=True
        blocked = apply_edits(
            [{"path": str(target_file), "start_line": 2, "end_line": 3, "replacement": "    x = 99\n    return x"}],
            root=self.root,
            require_raw_read=True,
            read_tracker=tracker,
        )
        self.assertEqual(blocked["applied"], 0)
        self.assertIn("Read-before-edit", blocked["error"])

        # Read lines 1-7 raw into tracker
        read_slices([{"path": str(target_file), "start_line": 1, "end_line": 7}], root=self.root, read_tracker=tracker)

        # 2. Scoped target inside start_line..end_line disambiguates duplicate 'x = 1' cleanly!
        scoped = apply_edits(
            [{"path": str(target_file), "start_line": 5, "end_line": 7, "target": "x = 1", "replacement": "x = 20"}],
            root=self.root,
            require_raw_read=True,
            read_tracker=tracker,
        )
        self.assertEqual(scoped["applied"], 1)
        raw_after_scoped = target_file.read_bytes()
        self.assertIn(b"def a():\r\n    x = 1\r\n", raw_after_scoped)
        self.assertIn(b"def b():\r\n    x = 20\r\n", raw_after_scoped)

        # 3. Direct line-range replacement on newly read bytes preserves CRLF.
        read_slices([{"path": str(target_file), "start_line": 1, "end_line": 7}], root=self.root, read_tracker=tracker)
        direct = apply_edits(
            [{"path": str(target_file), "start_line": 2, "end_line": 3, "replacement": "    x = 10\n    return x + 1"}],
            root=self.root,
            require_raw_read=True,
            read_tracker=tracker,
        )
        self.assertEqual(direct["applied"], 1)
        self.assertIn(b"def a():\r\n    x = 10\r\n    return x + 1\r\n", target_file.read_bytes())

        # 4. Read the updated range so this tests syntax validation, not the read gate.
        read_slices([{"path": str(target_file), "start_line": 1, "end_line": 7}], root=self.root, read_tracker=tracker)
        bad_syn = apply_edits(
            [{"path": str(target_file), "start_line": 2, "end_line": 2, "replacement": "    x = ("}],
            root=self.root,
            require_raw_read=True,
            read_tracker=tracker,
        )
        self.assertEqual(bad_syn["applied"], 0)
        self.assertIn("Syntax validation failed", bad_syn["error"])

        # 5. Out-of-bounds line range is rejected cleanly
        oob = apply_edits(
            [{"path": str(target_file), "start_line": 50, "end_line": 55, "replacement": "pass"}],
            root=self.root,
            read_tracker=tracker,
        )
        self.assertEqual(oob["applied"], 0)
        self.assertIn("out of bounds", oob["error"])


if __name__ == "__main__":
    unittest.main()
