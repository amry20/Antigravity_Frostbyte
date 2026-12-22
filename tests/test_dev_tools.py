"""Comprehensive tests for fb_diagnose, fb_impact, fb_doc_drift, fb_refs, fb_map,
batch_search(context_lines), toolchain condensers, and C/C++ symbol parsing.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tests._path  # noqa: F401
from frostbyte.composite_tools import batch_search
from frostbyte.condenser import condense
from frostbyte.config import Config
from frostbyte.context_store import ContextStore
from frostbyte.dev_tools import analyze_impact, detect_doc_drift, diagnose_command
from frostbyte.mcp_server import handle_mcp_request
from frostbyte.symbol_reader import extract_symbol, format_outline


class TestDevToolsAndToolchains(unittest.TestCase):
    def test_cpp_symbol_reader_outline_and_extract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cpp = Path(tmp) / "ad_driver.cpp"
            cpp.write_text(
                (
                    "#include <stdint.h>\n\n"
                    "typedef struct {\n"
                    "    uint32_t seq;\n"
                    "    int32_t value;\n"
                    "} SampleFrame;\n\n"
                    "namespace nsi::driver {\n\n"
                    "enum class Status { Ok, Err };\n\n"
                    "class AdDriver {\n"
                    "public:\n"
                    "    AdDriver(int port) : port_(port) {}\n"
                    "    ~AdDriver() {}\n"
                    "    Status send_packet(const uint8_t* buf, int len) {\n"
                    "        if (len <= 0) {\n"
                    "            return Status::Err;\n"
                    "        }\n"
                    "        return Status::Ok;\n"
                    "    }\n"
                    "private:\n"
                    "    int port_ = 0;\n"
                    "};\n\n"
                    "} // namespace\n\n"
                    "static inline int crc16_calc(const uint8_t* data, int n) {\n"
                    "    int acc = 0;\n"
                    "    for (int i = 0; i < n; ++i) acc ^= data[i];\n"
                    "    return acc;\n"
                    "}\n"
                ),
                encoding="utf-8",
            )
            code, out, _, _, _ = format_outline(cpp)
            self.assertEqual(code, 0)
            self.assertIn("struct|SampleFrame|", out)
            self.assertIn("namespace|nsi::driver|", out)
            self.assertIn("enum_class|nsi::driver::Status|", out)
            self.assertIn("class|nsi::driver::AdDriver|", out)
            self.assertIn("ctor|nsi::driver::AdDriver::AdDriver|", out)
            self.assertIn("dtor|nsi::driver::AdDriver::~AdDriver|", out)
            self.assertIn("method|nsi::driver::AdDriver::send_packet|", out)
            self.assertIn("function|crc16_calc|", out)
            self.assertNotIn("|if|", out)
            self.assertNotIn("|for|", out)

            c_sym, sym_txt, _, _, _ = extract_symbol(cpp, "crc16_calc")
            self.assertEqual(c_sym, 0)
            self.assertIn("acc ^= data[i]", sym_txt)

    def test_toolchain_condensers_dotnet_pytest_and_cpp(self) -> None:
        # 1. .NET / MSBuild verbose log
        dotnet_log = "\n".join(
            [
                "MSBuild version 17.12.0+abc for .NET",
                "  Determining projects to restore...",
                *[f"  Restored project_{i}.csproj (in 42 ms)." for i in range(60)],
                "  Services\\ADSend.cs(120,15): error CS1002: ; expected [App.csproj]",
                "  Services\\ADSend.cs(120,15): error CS1002: ; expected [App.csproj]",
                *[f"  Models\\M{i}.cs({i},1): warning CS8618: Non-nullable field [App.csproj]" for i in range(20)],
                "  Failed App.Tests.SendTests.ShouldTransmit [12 ms]",
                "  Error Message:",
                "   Assert.Equal() Failure: Expected 1, Actual 0",
                "Build FAILED.",
                "    20 Warning(s)",
                "    2 Error(s)",
                "Time Elapsed 00:00:03.12",
            ]
        )
        res_dn = condense(dotnet_log, max_bytes=2048)
        self.assertTrue(res_dn.condensed)
        self.assertIn("dotnet_msbuild", res_dn.strategy)
        self.assertIn("CS1002", res_dn.text)
        self.assertIn("(x2)", res_dn.text)
        self.assertIn("ShouldTransmit", res_dn.text)
        self.assertIn("Build FAILED.", res_dn.text)

        # 2. pytest traceback with site-packages spam
        pytest_log = "\n".join(
            [
                "============================= test session starts =============================",
                "=================================== FAILURES ===================================",
                "_________________________________ test_boom ____________________________________",
                "tests/test_app.py:42: in test_boom",
                "    run_pipeline()",
                *[
                    f"C:\\Python311\\Lib\\site-packages\\pluggy\\_callers.py:{100 + i}: in _multicall\n    res = hook_impl.function(*args)"
                    for i in range(50)
                ],
                "src/app.py:18: in run_pipeline",
                "    assert total == 10",
                "E   AssertionError: assert 7 == 10",
                "=========================== short test summary info ============================",
                "FAILED tests/test_app.py::test_boom - AssertionError: assert 7 == 10",
                "1 failed, 12 passed in 0.45s",
            ]
        )
        res_py = condense(pytest_log, max_bytes=2048)
        self.assertTrue(res_py.condensed)
        self.assertIn("pytest_traceback", res_py.strategy)
        self.assertIn("framework/site-packages traceback lines omitted", res_py.text)
        self.assertIn("src/app.py:18", res_py.text)
        self.assertIn("AssertionError: assert 7 == 10", res_py.text)

        # 3. C/C++ / CMake / ESP-IDF build log
        cpp_log = "\n".join(
            [
                *[f"[{i}%] Building C object main/mod_{i}.c.obj" for i in range(1, 70)],
                *[f"components/drv/hdr.h:{i}:5: warning: unused variable 'tmp' [-Wunused-variable]" for i in range(15)],
                "main/ad_task.c:88:12: error: 'SPI_HOST_ID' undeclared (first use in this function)",
                "   88 |     spi_init(SPI_HOST_ID);",
                "ninja: build stopped: subcommand failed.",
            ]
        )
        res_cpp = condense(cpp_log, max_bytes=2048)
        self.assertTrue(res_cpp.condensed)
        self.assertIn("cpp_cmake", res_cpp.strategy)
        self.assertIn("SPI_HOST_ID", res_cpp.text)
        self.assertIn("ninja: build stopped", res_cpp.text)

    def test_diagnose_command_auto_slices_failing_line_and_archives(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            broken = root / "broken.py"
            broken.write_text(
                "\n".join(
                    [
                        "def compute(x: int) -> int:",
                        "    step1 = x + 1",
                        "    step2 = step1 * 2",
                        "    assert step2 == 999",
                        "    return step2",
                        "",
                        "compute(5)",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            store = ContextStore(root / "ctx.db")
            out = diagnose_command(
                f'"{sys.executable}" broken.py',
                cwd=str(root),
                context_lines=3,
                store=store,
            )
            self.assertIn("FAIL(rc=1)", out)
            self.assertIn("source_id=", out)
            self.assertIn("Auto-Sliced Error Context", out)
            self.assertIn(">>> 4:     assert step2 == 999", out)

    def test_batch_search_with_context_lines_rg_and_python_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample = root / "service.py"
            sample.write_text(
                "line_one = 1\n"
                "line_two = 2\n"
                "TARGET_TOKEN = 42\n"
                "line_four = 4\n"
                "line_five = 5\n",
                encoding="utf-8",
            )
            out_rg = batch_search(["TARGET_TOKEN"], root=root, context_lines=2)
            self.assertIn("TARGET_TOKEN", out_rg)
            self.assertIn("line_two = 2", out_rg)
            self.assertIn("line_four = 4", out_rg)

            with patch("frostbyte.composite_tools.shutil.which", return_value=None):
                out_fb = batch_search(["TARGET_TOKEN"], root=root, context_lines=2)
            self.assertIn("TARGET_TOKEN", out_fb)
            self.assertIn("line_two = 2", out_fb)
            self.assertIn("line_four = 4", out_fb)

    def test_analyze_impact_git_diff_and_explicit_symbols(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "tests").mkdir()
            mod = root / "src" / "calc.py"
            mod.write_text("def calc_gain(x: int) -> int:\n    return x * 2\n", encoding="utf-8")
            caller = root / "src" / "runner.py"
            caller.write_text("from src.calc import calc_gain\n\ndef run():\n    return calc_gain(5)\n", encoding="utf-8")
            tfile = root / "tests" / "test_calc.py"
            tfile.write_text("from src.calc import calc_gain\n\ndef test_gain():\n    assert calc_gain(2) == 4\n", encoding="utf-8")

            # Explicit symbol mode (no git needed)
            out_explicit = analyze_impact(root=str(root), symbols=["calc_gain"])
            self.assertIn("calc_gain", out_explicit)
            self.assertIn("runner.py", out_explicit)
            self.assertIn("test_calc.py", out_explicit)

            # Git diff mode
            subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(root), check=True, capture_output=True)
            mod.write_text("def calc_gain(x: int) -> int:\n    return x * 3\n", encoding="utf-8")

            out_diff = analyze_impact(root=str(root))
            self.assertIn("Changed Files & Symbols", out_diff)
            self.assertIn("calc_gain", out_diff)
            self.assertIn("runner.py", out_diff)
            self.assertIn("test_calc.py", out_diff)

    def test_detect_doc_drift_finds_contradictions_missing_paths_and_retired_features(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "App.csproj").write_text(
                "<Project><PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup></Project>",
                encoding="utf-8",
            )
            (root / "README.md").write_text(
                "# Demo\nTargets .NET 8.\nStatus: 42 passed.\nSee `src/deleted_mod.py` and `relay-doctor`.\n",
                encoding="utf-8",
            )
            (root / "MEMORY.md").write_text(
                "# Memory\nStatus: 1175 passed.\n## Yang Sudah Dibuang\n- `relay-doctor` sudah dibuang.\n",
                encoding="utf-8",
            )
            rep = detect_doc_drift(root=str(root))
            self.assertFalse(rep["ok"])
            kinds = {f["kind"] for f in rep["findings"]}
            self.assertIn("test_count_drift", kinds)
            self.assertIn("framework_drift", kinds)
            self.assertIn("missing_path", kinds)
            self.assertIn("retired_feature_mention", kinds)

    def test_mcp_exposes_all_new_tools_with_strict_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "mod.py").write_text("def target_fn():\n    return 1\n", encoding="utf-8")
            (root / "use.py").write_text("from mod import target_fn\nval = target_fn()\n", encoding="utf-8")
            cfg = Config(data_dir=root / "data")
            store = ContextStore(cfg.context_db_path)

            listed = handle_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, cfg, store=store)
            names = {t["name"] for t in listed["result"]["tools"]}
            for expected in ("fb_diagnose", "fb_impact", "fb_doc_drift", "fb_refs", "fb_map"):
                self.assertIn(expected, names)

            # Strict arg validation rejects wrong parameter on fb_diagnose
            bad = handle_mcp_request(
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "fb_diagnose", "arguments": {"cmd": "echo hi"}}},
                cfg,
                store=store,
            )
            self.assertTrue(bad["result"].get("isError"))
            self.assertIn("Unknown parameter", bad["result"]["content"][0]["text"])

            # Valid fb_refs & fb_map & fb_doc_drift calls
            r_refs = handle_mcp_request(
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "fb_refs", "arguments": {"symbol": "target_fn", "root": str(root)}}},
                cfg,
                store=store,
            )
            self.assertFalse(r_refs["result"].get("isError", False))
            self.assertIn("use.py", r_refs["result"]["content"][0]["text"])

            r_map = handle_mcp_request(
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "fb_map", "arguments": {"root": str(root)}}},
                cfg,
                store=store,
            )
            self.assertFalse(r_map["result"].get("isError", False))
            self.assertIn("target_fn", r_map["result"]["content"][0]["text"])

            r_drift = handle_mcp_request(
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "fb_doc_drift", "arguments": {"root": str(root)}}},
                cfg,
                store=store,
            )
            self.assertFalse(r_drift["result"].get("isError", False))
            self.assertIn("fb_doc_drift", r_drift["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
