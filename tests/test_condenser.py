"""Unit tests for Level 1 deterministic condenser."""

from __future__ import annotations

import json
import unittest

import tests._path  # noqa: F401
from frostbyte.condenser import condense, strip_ansi


class TestCondenser(unittest.TestCase):
    def test_pytest_repo_frame_with_spaces_after_framework(self) -> None:
        for path in ("src/my file.py", "src/myfile.py", r"D:\My Project\case.py"):
            with self.subTest(path=path):
                location = f"{path}:42: in actual"
                raw = "\n".join(["===== FAILURES =====", "env/site-packages/_pytest/runner.py:11: in run",
                                 *(f"    runner({i})" for i in range(150)), location, "    broken_call()",
                                 "E   ValueError: bad input", "FAILED tests/test_example.py::test_case"])
                result = condense(raw, max_bytes=1500)
                self.assertIn(location + "\n    broken_call()", result.text)
                self.assertIn("ValueError: bad input", result.text)
                self.assertNotIn("runner(149)", result.text)
                self.assertLessEqual(result.out_bytes, 1500)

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

    def test_strip_clixml_resets_after_objs_unescapes_and_avoids_empty_condense(self) -> None:
        from frostbyte.condenser import strip_clixml

        # 1) Text after </Objs> including angle-bracket lines must be preserved, and XML entities decoded
        raw_mixed = (
            "#< CLIXML\n"
            '<Objs Version="1.1.0.1"><S S="Error">Expected &lt;int&gt; got &quot;str&quot;_x000D__x000A_</S></Objs>\n'
            "<tag>preserved stdout</tag>\n"
        )
        cleaned = strip_clixml(raw_mixed)
        self.assertIn('Expected <int> got "str"', cleaned)
        self.assertIn("<tag>preserved stdout</tag>", cleaned)

        # 2) Progress-only CLIXML should not produce a blank body after condensation banner
        progress_only = (
            "#< CLIXML\n"
            '<Objs Version="1.1.0.1"><Obj S="progress"><MS><PR N="Record">'
            "<AV>Preparing modules for first use.</AV></PR></MS></Obj></Objs>"
            + (" " * 400)
        )
        res = condense(progress_only, max_bytes=2048)
        self.assertTrue(res.condensed)
        self.assertIn("no printable output after stripping ANSI/CLIXML", res.text)

    def test_condense_preserves_final_signal_under_tight_budget(self) -> None:
        lines = [f"INFO step {i}" for i in range(40)]
        lines.extend(f"ERROR early warning {i}: " + ("a" * 80) for i in range(15))
        lines.append("FATAL final_root_cause_marker: connection refused")
        lines.extend(f"INFO cleanup {i}" for i in range(20))
        res = condense("\n".join(lines), max_bytes=900)
        self.assertTrue(res.condensed)
        self.assertIn("final_root_cause_marker", res.text)

    def test_4k_to_8k_normal_output_passthrough_and_fills_budget(self) -> None:
        # 1) ~5.5 KB output with minor whitespace passes through losslessly when <= max_bytes
        normal_lines = [f"row {i:03d}: metric_a={i * 7} metric_b={i * 13} status=ok   " for i in range(95)]
        raw_5k = "\n".join(normal_lines)
        self.assertGreater(len(raw_5k.encode("utf-8")), 4096)
        self.assertLessEqual(len(raw_5k.encode("utf-8")), 8192)
        res_pass = condense(raw_5k, max_bytes=8192)
        self.assertFalse(res_pass.condensed)
        self.assertEqual(res_pass.strategy, "passthrough")

        # 2) ~11 KB output (100 lines) with max_bytes=8192 should utilize budget instead of stopping at ~4.5 KB
        big_lines = [f"line {i:03d}: " + ("x" * 95) for i in range(105)]
        raw_11k = "\n".join(big_lines)
        res_big = condense(raw_11k, max_bytes=8192)
        self.assertTrue(res_big.condensed)
        self.assertLessEqual(res_big.out_bytes, 8192)
        self.assertGreater(res_big.out_bytes, 6500)
        self.assertGreater(res_big.out_lines, 60)
        self.assertGreater(res_big.omitted_lines, 0)
        self.assertIn("lines omitted — partial view", res_big.text)

    def test_dotnet_stack_trace_triggers_safe_mode_passthrough(self) -> None:
        from frostbyte.safe_mode import detect_safe_mode

        dotnet_err = (
            "Unhandled exception. System.InvalidOperationException: Digitizer packet CRC mismatch\n"
            "   at NSI.Digitizer.DigitizerCSW.ParseFrame(ReadOnlySpan`1 buf) in D:\\Repo\\DigitizerCSW.cs:line 241\n"
            "   at NSI.Digitizer.Program.Main(String[] args) in D:\\Repo\\Program.cs:line 42\n"
        )
        sm = detect_safe_mode(dotnet_err)
        self.assertTrue(sm.matched)
        self.assertIn("stack_trace", sm.reasons)

    def test_inline_objs_clixml_stripped_without_header(self) -> None:
        raw = (
            'clean line 1\n'
            '<Objs Version="1.1.0.1" xmlns="http://schemas.microsoft.com/powershell/2004/04">'
            '<Obj S="progress" RefId="0"><MS><I64 N="SourceId">1</I64></MS></Obj>'
            '<S S="Warning">LF will be replaced by CRLF</S></Objs>\n'
            'clean line 2\n'
        )
        res = condense(raw, max_bytes=2048)
        self.assertNotIn("<Objs", res.text)
        self.assertIn("clean line 1", res.text)
        self.assertIn("LF will be replaced by CRLF", res.text)
        self.assertIn("clean line 2", res.text)

    def test_condense_filters_dependency_noise_before_truncating_real_files(self) -> None:
        lines = ["Project Summary Header: 3 real source files"]
        lines.extend(f"web/node_modules/pkg-{i}/index.js" for i in range(60))
        lines.extend(f"web/wwwroot/assets/libs/chart-{i}.min.js" for i in range(40))
        lines.append("web/node_modules/broken/init.js:12: Error: failed to load native module")
        lines.extend(
            [
                "src/MainApi/Program.cs",
                "src/Worker/DigitizerService.cs",
                "src/Shared/PacketParser.cs",
            ]
        )
        raw = "\n".join(lines)
        res = condense(raw, max_bytes=1024)
        self.assertTrue(res.condensed)
        self.assertIn("Project Summary Header: 3 real source files", res.text)
        self.assertIn("src/MainApi/Program.cs", res.text)
        self.assertIn("src/Shared/PacketParser.cs", res.text)
        self.assertIn("filtered 100 dependency/asset noise lines", res.text)
        # Error line inside node_modules is preserved
        self.assertIn("Error: failed to load native module", res.text)
        self.assertNotIn("pkg-25/index.js", res.text)

    def test_strip_clixml_drops_information_record_and_tnref_metadata(self) -> None:
        from frostbyte.condenser import strip_clixml

        raw = (
            "#< CLIXML\n"
            "HELLO_INFO\n"
            '<Objs Version="1.1.0.1" xmlns="http://schemas.microsoft.com/powershell/2004/04">'
            '<Obj S="information" RefId="0"><TN RefId="0">'
            "<T>System.Management.Automation.InformationRecord</T><T>System.Object</T></TN>"
            "<ToString>HELLO_INFO</ToString></Obj>"
            '<Obj S="information" RefId="1"><TNRef RefId="0" /><ToString>SECOND</ToString></Obj>'
            "</Objs>\n"
            "CLEAN_TAIL\n"
        )
        cleaned = strip_clixml(raw)
        self.assertIn("HELLO_INFO", cleaned)
        self.assertIn("CLEAN_TAIL", cleaned)
        self.assertNotIn("InformationRecord", cleaned)
        self.assertNotIn("TNRef", cleaned)
        self.assertNotIn("<Objs", cleaned)


if __name__ == "__main__":
    unittest.main()
