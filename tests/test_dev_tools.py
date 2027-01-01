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
from frostbyte.composite_tools import batch_search, read_slices
from frostbyte.condenser import condense
from frostbyte.config import Config
from frostbyte.context_store import ContextStore
from frostbyte.dev_tools import analyze_impact, detect_doc_drift, diagnose_command
from frostbyte.mcp_server import handle_mcp_request
from frostbyte.repo_map import build_repo_map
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
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "fb_map", "arguments": {"root": str(root), "reason": "wrapper metadata check"}}},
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

    def test_fb_read_slices_dedup_key_distinguishes_outline_symbol_and_signatures_only(self) -> None:
        from frostbyte.tail_condenser import _extract_single_slice_request, _plan_dedup_targets

        p = "NSIDigitizerCSW/Sensor.cs"
        _, r_outline = _extract_single_slice_request({"requests": [{"path": p, "outline": True}]})
        _, r_symbol = _extract_single_slice_request({"requests": [{"path": p, "symbol": "Sensor.Connect"}]})
        _, r_sigs = _extract_single_slice_request({"requests": [{"path": p, "signatures_only": True}]})
        _, r_sym_sigs = _extract_single_slice_request({"requests": [{"path": p, "symbol": "Sensor", "signatures_only": True}]})
        _, r_lines = _extract_single_slice_request({"requests": [{"path": p, "start_line": 1, "end_line": 40}]})

        keys = {r_outline, r_symbol, r_sigs, r_sym_sigs, r_lines}
        self.assertEqual(len(keys), 5)
        self.assertNotIn(":", {r_outline, r_symbol, r_sigs, r_sym_sigs})

        # End-to-end dedup planner: outline -> symbol -> signatures_only on same file must NOT dedup
        big_body = "x" * 700
        messages = [
            {"role": "model", "parts": [{"functionCall": {"id": "c1", "name": "fb_read_slices", "args": {"requests": [{"path": p, "outline": True}]}}}]},
            {"role": "user", "parts": [{"functionResponse": {"id": "c1", "name": "fb_read_slices", "response": {"output": "OUTLINE " + big_body}}}]},
            {"role": "model", "parts": [{"functionCall": {"id": "c2", "name": "fb_read_slices", "args": {"requests": [{"path": p, "symbol": "Sensor.Connect"}]}}}]},
            {"role": "user", "parts": [{"functionResponse": {"id": "c2", "name": "fb_read_slices", "response": {"output": "SYMBOL " + big_body}}}]},
            {"role": "model", "parts": [{"functionCall": {"id": "c3", "name": "fb_read_slices", "args": {"requests": [{"path": p, "signatures_only": True}]}}}]},
            {"role": "user", "parts": [{"functionResponse": {"id": "c3", "name": "fb_read_slices", "response": {"output": "SIGS " + big_body}}}]},
        ]
        resp_targets, _ = _plan_dedup_targets(messages)
        self.assertEqual(resp_targets, {})

    def test_fb_read_slices_signatures_only_csharp_extracts_signatures_without_bodies(self) -> None:
        from frostbyte.composite_tools import read_slices

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cs_file = root / "Sensor.cs"
            cs_file.write_text(
                "namespace NSIDigitizerCSW;\n\n"
                "public class Sensor\n"
                "{\n"
                "    public int ReadSample(int ch)\n"
                "    {\n"
                "        var secretBodyToken = ch * 42;\n"
                "        return secretBodyToken;\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )
            out = read_slices([{"path": str(cs_file), "signatures_only": True}], root=root)
            self.assertIn("kind|qualname|lines|sig", out)
            self.assertIn("Sensor.ReadSample", out)
            self.assertIn("public int ReadSample(int ch)", out)
            self.assertNotIn("secretBodyToken", out)

    def test_fb_diagnose_dotnet_prioritizes_errors_over_msb3106_warnings_and_slices_csproj_relpaths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / "NSIDigitizerCSW"
            proj_dir.mkdir()
            cs_file = proj_dir / "MainForm.cs"
            cs_file.write_text(
                "\n".join(
                    [
                        "namespace NSIDigitizerCSW;",
                        "public class MainForm {",
                        "    public void A() { int x = ; }",
                        "    public void B() { var y = Unknown1; }",
                        "    public void C() { var z = Unknown2; }",
                        "    public void D() { var w = Unknown3; }",
                        "}",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            csproj = proj_dir / "NSIDigitizerCSW.csproj"
            csproj.write_text("<Project></Project>", encoding="utf-8")

            warn_lines = [
                f"C:\\Program Files\\dotnet\\sdk\\Microsoft.Common.CurrentVersion.targets(2401,5): warning MSB3106: Assembly strong name noise #{i} " + ("detail " * 25) + f" [{csproj}]"
                for i in range(18)
            ]
            err_lines = [
                f"  MainForm.cs(3,31,3,32): error CS1525: Invalid expression term ';' [{csproj}]",
                f"  MainForm.cs(4,31): error CS0103: The name 'Unknown1' does not exist [{csproj}]",
                f"  1>MainForm.cs(5,31): error CS0103: The name 'Unknown2' does not exist [{csproj}]",
                f"  MainForm.cs(6,31): error CS0103: The name 'Unknown3' does not exist [{csproj}]",
            ]
            fake_log = "\n".join(
                [
                    "MSBuild version 17.10.0+104a2037c for .NET",
                    "  Determining projects to restore...",
                    *warn_lines,
                    *err_lines,
                    "Build FAILED.",
                    "    18 Warning(s)",
                    "    4 Error(s)",
                ]
            )
            # 1. Condenser must preserve all 4 errors under tight budget despite 18 verbose MSB3106 warnings
            cond = condense(fake_log, max_bytes=2000)
            self.assertIn("CS1525", cond.text)
            self.assertIn("Unknown1", cond.text)
            self.assertIn("Unknown2", cond.text)
            self.assertIn("Unknown3", cond.text)
            self.assertIn("Build FAILED.", cond.text)

            # 2. diagnose_command must auto-slice all 4 error locations resolved via [csproj]
            script = root / "emit_build.py"
            log_path = root / "build.log"
            log_path.write_text(fake_log, encoding="utf-8")
            script.write_text(
                "import pathlib, sys\n"
                f"sys.stdout.write(pathlib.Path({str(log_path)!r}).read_text(encoding='utf-8'))\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            diag = diagnose_command(f'"{sys.executable}" "{script}"', cwd=str(root), context_lines=1)
            self.assertIn("CS1525", diag)
            self.assertIn("Unknown3", diag)
            self.assertIn("Auto-Sliced Error Context (4 location(s)", diag)
            self.assertIn(">>> 3:     public void A()", diag)
            self.assertIn(">>> 6:     public void D()", diag)

    def test_dotnet_condenser_compacts_repeated_verbose_warning_boilerplate(self) -> None:
        boilerplate = (
            "is either a path which could not be found or it is a full assembly name which is badly formed. "
            "If it is a full assembly name it may contain characters that need to be escaped with backslash(\\). "
            "Those characters are Equals(=), Comma(,), Quote(\"), Apostrophe('), Backslash(\\)."
        )
        warn_lines = [
            f'C:\\Program Files\\dotnet\\sdk\\10.0\\Microsoft.Common.CurrentVersion.targets(4822,5): '
            f'warning MSB3106: Assembly strong name "C:\\libs\\Mod{i}.dll" {boilerplate} [App.csproj]'
            for i in range(6)
        ]
        log = "\n".join(
            [
                "MSBuild version 17.12.0 for .NET",
                "  Determining projects to restore...",
                *[f"  All projects are up-to-date for restore ({i})." for i in range(40)],
                *warn_lines,
                "  Program.cs(10,5): error CS1002: ; expected [App.csproj]",
                "Build FAILED.",
                "    6 Warning(s)",
                "    1 Error(s)",
            ]
        )
        res = condense(log, max_bytes=2500)
        self.assertTrue(res.condensed)
        self.assertIn("dotnet_msbuild", res.strategy)
        self.assertIn("CS1002", res.text)
        # First MSB3106 keeps full boilerplate explanation once
        self.assertEqual(res.text.count("badly formed"), 1)
        # Subsequent samples keep their unique assembly name while collapsing repeated boilerplate
        self.assertIn("Mod0.dll", res.text)
        self.assertIn("Mod1.dll", res.text)
        self.assertIn("Mod2.dll", res.text)
        self.assertIn("same MSB3106 detail", res.text)
        # Significant byte savings vs repeating ~400-char lines verbatim
        self.assertLess(len(res.text.encode("utf-8")), 1800)

    def test_fb_doc_drift_scans_nested_markdown_docs_and_skips_backup_archives(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "NSIDigitizerCSW").mkdir()
            (root / "docs").mkdir()
            (root / "Documentation" / "Backup").mkdir(parents=True)
            (root / "README.md").write_text("# Root\nOverview only.\n", encoding="utf-8")
            (root / "docs" / "guide.md").write_text("# Guide\nSee `NSIDigitizerCSW/MissingForm.cs`.\n", encoding="utf-8")
            (root / "Documentation" / "design.md").write_text("# Design\nStatus: 10 passed.\n", encoding="utf-8")
            (root / "MEMORY.md").write_text("# Memory\nStatus: 500 passed.\n", encoding="utf-8")
            # Backup archive doc must be ignored
            (root / "Documentation" / "Backup" / "old.md").write_text("See `NSIDigitizerCSW/Ancient.cs`.\n", encoding="utf-8")

            rep = detect_doc_drift(root=str(root))
            self.assertIn("README.md", rep["docs_checked"])
            self.assertIn("docs/guide.md", rep["docs_checked"])
            self.assertIn("Documentation/design.md", rep["docs_checked"])
            self.assertNotIn("Documentation/Backup/old.md", rep["docs_checked"])
            self.assertGreaterEqual(len(rep["docs_checked"]), 4)
            locs = [f["location"] for f in rep["findings"]]
            self.assertTrue(any("docs/guide.md" in loc for loc in locs))
            self.assertTrue(any("Documentation/design.md" in loc for loc in locs))

    def test_fb_map_skips_backup_archives_respects_ignore_and_ranks_active_code_first(self) -> None:
        from frostbyte.repo_map import build_repo_map, default_map_path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            (root / "Documentation" / "Backup").mkdir(parents=True)
            (root / "NSIDigitizerCSW").mkdir(parents=True)
            (root / "obj" / "Debug").mkdir(parents=True)
            (root / "ignored_dir").mkdir(parents=True)
            (root / ".cbmignore").write_text("ignored_dir/\n", encoding="utf-8")

            (root / "Documentation" / "Backup" / "Old.cs").write_text("public class OldBackup {}\n", encoding="utf-8")
            (root / "Documentation" / "Guide.md").write_text("# Guide\nDetails\n", encoding="utf-8")
            (root / "obj" / "Debug" / "Generated.cs").write_text("public class Generated {}\n", encoding="utf-8")
            (root / "ignored_dir" / "Skip.cs").write_text("public class Skipped {}\n", encoding="utf-8")
            (root / "NSIDigitizerCSW" / "MainForm.cs").write_text("public class MainForm { public void Run() {} }\n", encoding="utf-8")

            map_path = default_map_path(Path(tmp) / "maps", root)
            rc, out, _, _, _ = build_repo_map(root, map_path=map_path)
            self.assertEqual(rc, 0)
            self.assertNotIn("OldBackup", out)
            self.assertNotIn("Generated", out)
            self.assertNotIn("Skipped", out)
            self.assertIn("NSIDigitizerCSW/MainForm.cs", out)
            self.assertIn("Documentation/Guide.md", out)
            # Active code must appear before documentation
            self.assertLess(out.index("NSIDigitizerCSW/MainForm.cs"), out.index("Documentation/Guide.md"))

    def test_outline_pagination_no_midline_truncation_and_offset(self) -> None:
        import re
        from frostbyte.composite_tools import read_slices
        from frostbyte.tail_condenser import _extract_single_slice_request

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cs = root / "SystemConfiguration.cs"
            methods = "\n".join(
                f"    public void LoadSection{i:03d}(string path, int retryCount) {{ }}"
                for i in range(130)
            )
            cs.write_text(
                "namespace NSIDigitizerCSW;\npublic class AppConfiguration\n{\n" + methods + "\n}\n",
                encoding="utf-8",
            )
            # Default 8000 B cap fits all 130 symbols in 1 call via adaptive compact mode
            full_1call = read_slices([{"path": str(cs), "outline": True}], root=root, max_bytes=8000)
            self.assertLessEqual(len(full_1call.encode("utf-8")), 8000)
            self.assertIn("LoadSection000", full_1call)
            self.assertIn("LoadSection129", full_1call)
            self.assertNotIn("pass offset=", full_1call)

            # Under tighter cap, pagination kicks in cleanly without mid-line splits
            page1 = read_slices([{"path": str(cs), "outline": True}], root=root, max_bytes=2000)
            self.assertLessEqual(len(page1.encode("utf-8")), 2000)
            self.assertNotIn("output capped at", page1)
            m = re.search(r"pass offset=(\d+) to continue", page1)
            self.assertIsNotNone(m, f"Expected pagination hint in page1:\n{page1}")
            next_off = int(m.group(1))
            self.assertGreater(next_off, 10)
            # Every symbol row must be intact (not split mid-line)
            for ln in page1.splitlines():
                if ln.startswith("method|"):
                    self.assertGreaterEqual(ln.count("|"), 2, f"Mid-line truncated row: {ln}")

            page2 = read_slices(
                [{"path": str(cs), "outline": True, "offset": next_off, "limit": 40}],
                root=root,
                max_bytes=2000,
            )
            self.assertIn(f"showing symbols {next_off + 1}-", page2)
            self.assertNotIn("LoadSection000", page2)

            # Dedup key must distinguish paginated requests
            _, k1 = _extract_single_slice_request({"requests": [{"path": str(cs), "outline": True}]})
            _, k2 = _extract_single_slice_request({"requests": [{"path": str(cs), "outline": True, "offset": next_off}]})
            self.assertNotEqual(k1, k2)

    def test_read_slices_symbol_cache_hit_across_modes(self) -> None:
        from frostbyte.composite_tools import read_slices

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cs = root / "WorkerCacheTest.cs"
            cs.write_text(
                "namespace Demo;\n"
                "public class Worker\n"
                "{\n"
                "    public int Run(int x) { return x + 1; }\n"
                "}\n",
                encoding="utf-8",
            )
            idx_dir = root / ".sym_cache"
            out1 = read_slices([{"path": str(cs), "outline": True}], root=root, index_dir=idx_dir)
            out2 = read_slices([{"path": str(cs), "symbol": "Worker.Run"}], root=root, index_dir=idx_dir)
            out3 = read_slices([{"path": str(cs), "signatures_only": True}], root=root, index_dir=idx_dir)
            self.assertIn("cache=miss", out1)
            self.assertIn("cache=hit", out2)
            self.assertIn("cache=hit", out3)

    def test_doc_drift_ignores_vendored_third_party_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "README.md").write_text("# App\nClean root docs.\n", encoding="utf-8")
            vendored = root / "SeedLink" / "ringserver-4.1.0" / "mbedtls"
            vendored.mkdir(parents=True)
            (vendored / "README.md").write_text(
                "# mbedtls\nStatus: 25 passed.\nSee `src/nonexistent_mbedtls.c`.\n",
                encoding="utf-8",
            )
            ext = root / "third-party" / "zlib"
            ext.mkdir(parents=True)
            (ext / "README.md").write_text("# zlib\nSee `src/missing_zlib.c`.\n", encoding="utf-8")

            rep = detect_doc_drift(root=str(root))
            self.assertEqual(rep["docs_checked"], ["README.md"])
            self.assertTrue(rep["ok"])
            self.assertEqual(rep["findings"], [])

    def test_symbol_parser_csharp_top_level_and_powershell_hyphens(self) -> None:
        from frostbyte.repo_map import build_repo_map, default_map_path
        from frostbyte.symbol_reader import get_or_build_index

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            top_cs = root / "DigitizerCSW.cs"
            top_cs.write_text(
                "using System;\n"
                "using System.Threading.Tasks;\n\n"
                "Console.WriteLine(\"Starting\");\n"
                "await RunLoopAsync();\n\n"
                "static async Task RunLoopAsync()\n"
                "{\n"
                "    await Task.Delay(10);\n"
                "}\n\n"
                "void PrintBanner(string title) => Console.WriteLine(title);\n",
                encoding="utf-8",
            )
            pure_top = root / "Program.cs"
            pure_top.write_text(
                "using System;\n"
                "var x = 1;\n"
                "Console.WriteLine(x);\n",
                encoding="utf-8",
            )
            ps1 = root / "build_publish_rpi_remote.ps1"
            ps1.write_text(
                "function Write-Log {\n"
                "    param([string]$Msg)\n"
                "    Write-Host $Msg\n"
                "}\n\n"
                "function Invoke-RemoteBuild {\n"
                "    Write-Log 'go'\n"
                "}\n\n"
                "function script:ConvertTo-JsonSafe {\n"
                "    return '{}'\n"
                "}\n",
                encoding="utf-8",
            )

            cs_idx = get_or_build_index(top_cs)
            cs_names = [s.qualname for s in cs_idx.symbols]
            self.assertIn("RunLoopAsync", cs_names)
            self.assertIn("PrintBanner", cs_names)
            self.assertNotIn("WriteLine", cs_names)

            pure_idx = get_or_build_index(pure_top)
            self.assertEqual([s.qualname for s in pure_idx.symbols], ["<top-level>"])

            ps_idx = get_or_build_index(ps1)
            ps_names = [s.qualname for s in ps_idx.symbols]
            self.assertEqual(ps_names, ["Write-Log", "Invoke-RemoteBuild", "ConvertTo-JsonSafe"])

            map_path = default_map_path(Path(tmp) / "maps", root)
            rc, out, _, _, _ = build_repo_map(root, map_path=map_path)
            self.assertEqual(rc, 0)
            self.assertIn("RunLoopAsync", out)
            self.assertIn("Write-Log", out)
            self.assertIn("Invoke-RemoteBuild", out)
            self.assertIn("ConvertTo-JsonSafe", out)
            self.assertNotIn("(no symbols)", out)

    def test_impact_detects_untracked_files_in_dirty_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(root), check=True, capture_output=True)
            (root / "base.py").write_text("def base_fn():\n    return 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "base.py"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(root), check=True, capture_output=True)

            # Add untracked file without staging
            (root / "new_feature.py").write_text("def compute_crc(buf):\n    return len(buf)\n", encoding="utf-8")
            out = analyze_impact(root=str(root))
            self.assertNotIn("working tree clean", out)
            self.assertIn("new_feature.py", out)
            self.assertIn("(untracked)", out)
            self.assertIn("compute_crc", out)

    def test_batch_search_fair_per_query_budget_prevents_starvation(self) -> None:
        from frostbyte.composite_tools import batch_search

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # File with many matches for ALPHA and a few matches for BETA/GAMMA
            lines: list[str] = []
            for i in range(40):
                lines.append(f"ctx_before_{i} = {'x' * 70}")
                lines.append(f"ALPHA_TOKEN_{i} = {i}  # {'y' * 70}")
                lines.append(f"ctx_after_{i} = {'z' * 70}")
            lines.append("BETA_UNIQUE_SYMBOL = 42")
            lines.append("GAMMA_UNIQUE_SYMBOL = 99")
            (root / "sample.py").write_text("\n".join(lines) + "\n", encoding="utf-8")

            out = batch_search(
                ["ALPHA_TOKEN", "BETA_UNIQUE_SYMBOL", "GAMMA_UNIQUE_SYMBOL"],
                root=root,
                context_lines=3,
                max_results_per_query=20,
                max_bytes=3000,
            )
            self.assertLessEqual(len(out.encode("utf-8")), 3000)
            self.assertIn("## `ALPHA_TOKEN`", out)
            self.assertIn("## `BETA_UNIQUE_SYMBOL`", out)
            self.assertIn("BETA_UNIQUE_SYMBOL = 42", out)
            self.assertIn("## `GAMMA_UNIQUE_SYMBOL`", out)
            self.assertIn("GAMMA_UNIQUE_SYMBOL = 99", out)

    def test_fb_map_ranks_app_code_ahead_of_root_scripts_and_skips_named_backups(self) -> None:
        from frostbyte.repo_map import build_repo_map, default_map_path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            (root / "NSIDigitizerCSW").mkdir(parents=True)
            (root / "Backup_2025").mkdir(parents=True)
            (root / "dotnet-install.sh").write_text("install_sdk() {\n  echo hi\n}\n", encoding="utf-8")
            (root / "build_publish_rpi.ps1").write_text("function Invoke-Build { }\n", encoding="utf-8")
            (root / "Backup_2025" / "Legacy.cs").write_text("public class LegacyBackup {}\n", encoding="utf-8")
            (root / "NSIDigitizerCSW" / "Sensor.cs").write_text("public class Sensor { public void Read() {} }\n", encoding="utf-8")

            map_path = default_map_path(Path(tmp) / "maps", root)
            rc, out, _, _, _ = build_repo_map(root, map_path=map_path)
            self.assertEqual(rc, 0)
            self.assertNotIn("LegacyBackup", out)
            self.assertIn("NSIDigitizerCSW/Sensor.cs", out)
            self.assertLess(out.index("NSIDigitizerCSW/Sensor.cs"), out.index("dotnet-install.sh"))
            self.assertLess(out.index("NSIDigitizerCSW/Sensor.cs"), out.index("build_publish_rpi.ps1"))

    def test_doc_drift_resolves_subproject_relative_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sub = root / "SeedLink" / "ringserver"
            (sub / "src").mkdir(parents=True)
            (sub / "doc").mkdir(parents=True)
            (sub / "src" / "ring.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
            (sub / "README.md").write_text("# ringserver\nImplementation in `src/ring.c`.\n", encoding="utf-8")
            (sub / "doc" / "USAGE.md").write_text("# usage\nSee `src/ring.c`.\n", encoding="utf-8")
            (root / "README.md").write_text("# Root\nOverview.\n", encoding="utf-8")

            rep = detect_doc_drift(root=str(root))
            self.assertTrue(rep["ok"], f"Unexpected drift findings: {rep['findings']}")
            self.assertEqual(rep["findings"], [])

    def test_doc_drift_skips_pcre2_and_upstream_autotools_subtrees_with_opt_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "README.md").write_text("# Root\nClean docs.\n", encoding="utf-8")
            pcre2 = root / "SeedLink" / "ringserver" / "pcre2"
            pcre2.mkdir(parents=True)
            (pcre2 / "README.md").write_text(
                "# PCRE2\nPlease rename `src/config.h.generic` to `src/config.h`.\nSee `src/missing_upstream.c`.\n",
                encoding="utf-8",
            )
            custom_up = root / "deps_custom" / "mylib"
            custom_up.mkdir(parents=True)
            (custom_up / "COPYING").write_text("BSD License\n", encoding="utf-8")
            (custom_up / "configure.ac").write_text("AC_INIT([mylib], [1.0])\n", encoding="utf-8")
            (custom_up / "README.md").write_text("# mylib\nSee `src/missing_mylib.c`.\n", encoding="utf-8")

            # Default excludes both pcre2 and autotools+COPYING upstream subtrees
            rep_default = detect_doc_drift(root=str(root))
            self.assertEqual(rep_default["docs_checked"], ["README.md"])
            self.assertTrue(rep_default["ok"])

            # Explicit opt-in includes vendored docs, while still skipping rename instruction lines
            rep_all = detect_doc_drift(root=str(root), include_vendored=True)
            self.assertIn("SeedLink/ringserver/pcre2/README.md", rep_all["docs_checked"])
            details = "\n".join(f["detail"] for f in rep_all["findings"])
            self.assertNotIn("config.h.generic", details)
            self.assertIn("missing_upstream.c", details)

    def test_impact_transitive_callers_and_interface_di_relations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "tests").mkdir()
            (root / "src" / "leaf.py").write_text(
                "def leaf_calc(x: int) -> int:\n    return x * 2\n",
                encoding="utf-8",
            )
            (root / "src" / "mid.py").write_text(
                "from src.leaf import leaf_calc\n\ndef mid_process(v: int) -> int:\n    return leaf_calc(v) + 1\n",
                encoding="utf-8",
            )
            (root / "src" / "top.py").write_text(
                "from src.mid import mid_process\n\ndef top_entry(v: int) -> int:\n    return mid_process(v)\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_top.py").write_text(
                "from src.top import top_entry\n\ndef test_entry():\n    assert top_entry(3) == 7\n",
                encoding="utf-8",
            )

            out_d2 = analyze_impact(root=str(root), symbols=["leaf_calc"], depth=2)
            self.assertIn("depth=2", out_d2)
            self.assertIn("Transitive Callers (hop 2)", out_d2)
            self.assertIn("mid_process", out_d2)
            self.assertIn("top.py", out_d2)

            out_d1 = analyze_impact(root=str(root), symbols=["leaf_calc"], depth=1)
            self.assertIn("depth=1", out_d1)
            self.assertNotIn("Transitive Callers (hop 2)", out_d1)

            # C# interface / DI relation discovery
            cs_root = root / "cs_app"
            cs_root.mkdir()
            (cs_root / "ISensorService.cs").write_text(
                "namespace Demo;\npublic interface ISensorService {\n    int ReadSample();\n}\n",
                encoding="utf-8",
            )
            (cs_root / "SensorService.cs").write_text(
                "namespace Demo;\npublic class SensorService : ISensorService {\n    public int ReadSample() { return 42; }\n}\n",
                encoding="utf-8",
            )
            (cs_root / "Startup.cs").write_text(
                "namespace Demo;\npublic class Startup {\n    public void Configure() { AddSingleton<ISensorService, SensorService>(); }\n}\n",
                encoding="utf-8",
            )
            out_di = analyze_impact(root=str(cs_root), symbols=["SensorService.ReadSample"], depth=2)
            self.assertIn("Interface / DI Relations", out_di)
            self.assertIn("ISensorService.ReadSample", out_di)

    def test_fb_map_omitted_dir_rollup_and_copy_dir_exclusion(self) -> None:
        from frostbyte.repo_map import build_repo_map, default_map_path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            (root / "NSIDigitizerCSW" / "Components").mkdir(parents=True)
            (root / "NSIDigitizerCSW" / "Services").mkdir(parents=True)
            (root / "NSIDigitizerCSW_old" / "Services").mkdir(parents=True)
            (root / "NSIDigitizerCSW_copy").mkdir(parents=True)
            (root / "Publish" / "NSIDigitizerCSW").mkdir(parents=True)
            (root / "SeedLink" / "ringserver" / "pcre2").mkdir(parents=True)

            for i in range(18):
                (root / "NSIDigitizerCSW" / "Components" / f"Comp{i:02d}.cs").write_text(
                    f"namespace NSIDigitizerCSW;\npublic class Comp{i:02d} {{ public void Render() {{}} }}\n",
                    encoding="utf-8",
                )
            big_lines = "\n".join(f"    public void Load{i:03d}() {{}}" for i in range(120))
            (root / "NSIDigitizerCSW" / "Services" / "SystemConfiguration.cs").write_text(
                f"namespace NSIDigitizerCSW;\npublic class SystemConfiguration {{\n{big_lines}\n}}\n",
                encoding="utf-8",
            )
            (root / "NSIDigitizerCSW_old" / "Services" / "SystemConfiguration.cs").write_text(
                "public class OldConfig {}\n",
                encoding="utf-8",
            )
            (root / "NSIDigitizerCSW_copy" / "CopyFile.cs").write_text(
                "public class CopyFile {}\n",
                encoding="utf-8",
            )
            (root / "Publish" / "NSIDigitizerCSW" / "PubFile.cs").write_text(
                "public class PubFile {}\n",
                encoding="utf-8",
            )
            (root / "SeedLink" / "ringserver" / "pcre2" / "pcre2.c").write_text(
                "int pcre2_match(void) { return 0; }\n",
                encoding="utf-8",
            )

            map_path = default_map_path(Path(tmp) / "maps", root)
            rc, out, _, _, _ = build_repo_map(
                root,
                map_path=map_path,
                query="NSIDigitizerCSW",
                limit=8,
                max_bytes=2048,
            )
            self.assertEqual(rc, 0)
            self.assertLessEqual(len(out.encode("utf-8")), 2048)
            self.assertNotIn("OldConfig", out)
            self.assertNotIn("CopyFile", out)
            self.assertNotIn("PubFile", out)
            self.assertNotIn("pcre2", out)
            self.assertIn("Omitted dirs:", out)
            self.assertIn("NSIDigitizerCSW/Services/", out)
            self.assertIn("SystemConfiguration.cs", out)

            # Verify MCP wiring accepts new optional params (limit, depth, include_vendored)
            cfg = Config(data_dir=Path(tmp) / "data")
            store = ContextStore(cfg.context_db_path)
            r_map = handle_mcp_request(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": "fb_map",
                        "arguments": {"root": str(root), "query": "NSIDigitizerCSW", "limit": 8, "max_bytes": 2048},
                    },
                },
                cfg,
                store=store,
            )
            self.assertFalse(r_map["result"].get("isError", False))
            self.assertIn("Omitted dirs:", r_map["result"]["content"][0]["text"])

            r_imp = handle_mcp_request(
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": "fb_impact",
                        "arguments": {"root": str(root), "symbols": ["SystemConfiguration"], "depth": 2},
                    },
                },
                cfg,
                store=store,
            )
            self.assertFalse(r_imp["result"].get("isError", False))
            self.assertIn("depth=2", r_imp["result"]["content"][0]["text"])

            r_drift = handle_mcp_request(
                {
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tools/call",
                    "params": {
                        "name": "fb_doc_drift",
                        "arguments": {"root": str(root), "include_vendored": False},
                    },
                },
                cfg,
                store=store,
            )
            self.assertFalse(r_drift["result"].get("isError", False))

    def test_csharp_value_tuple_return_types_outline_and_impact_no_md_noise(self) -> None:
        from frostbyte.dev_tools import _resolve_enclosing_symbol
        from frostbyte.refs import find_references

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Services").mkdir()
            (root / "Controllers").mkdir()
            (root / "Examples" / "Metadata").mkdir(parents=True)

            sys_cfg = root / "Services" / "SystemConfiguration.cs"
            sys_cfg.write_text(
                "namespace NSIDigitizerCSW.Services;\n\n"
                "public class AppConfiguration\n"
                "{\n"
                "    private readonly (int a, int b) _pair = (1, 2);\n"
                "    private static readonly int _anchor = ApplyWaveserverConfig();\n\n"
                "    public async Task<(bool success, bool hasError, string message, ApplyReport report)> ApplyNewSettings(SignalRCommandRequest cmd)\n"
                "    {\n"
                "        var ok = ApplyWaveserverConfig();\n"
                "        return (ok, !ok, \"done\", new ApplyReport());\n"
                "    }\n\n"
                "    public Dictionary<string, List<(int a, string b)>> GetBuckets()\n"
                "    {\n"
                "        return new();\n"
                "    }\n\n"
                "    public (bool ok, string? err)? ValidateQuick()\n"
                "    {\n"
                "        return (true, null);\n"
                "    }\n\n"
                "    public static bool ApplyWaveserverConfig()\n"
                "    {\n"
                "        return true;\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "Controllers" / "SignalRController.cs").write_text(
                "namespace NSIDigitizerCSW.Controllers;\n"
                "public class SignalRController\n"
                "{\n"
                "    public async Task Handle(AppConfiguration cfg, SignalRCommandRequest cmd)\n"
                "    {\n"
                "        await cfg.ApplyNewSettings(cmd);\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "Examples" / "Metadata" / "METADATA_BUILDER_USAGE.md").write_text(
                "# Usage\n"
                "Call `AppConfiguration.ApplyNewSettings` which invokes `ApplyWaveserverConfig`.\n",
                encoding="utf-8",
            )

            # 1. C# outline must detect generic value-tuple, nested generic tuple, and nullable tuple methods (not field _pair)
            rc, outline, _, _, _ = format_outline(sys_cfg)
            self.assertEqual(rc, 0)
            self.assertIn("method|AppConfiguration.ApplyNewSettings|", outline)
            self.assertIn("method|AppConfiguration.GetBuckets|", outline)
            self.assertIn("method|AppConfiguration.ValidateQuick|", outline)
            self.assertNotIn("_pair", outline)
            self.assertNotIn("AppConfiguration.readonly", outline)

            # 2. _resolve_enclosing_symbol on a class-level field line (L6) must NOT fall back to container class
            self.assertIsNone(_resolve_enclosing_symbol(root, "Services/SystemConfiguration.cs", 6))
            # Inside ApplyNewSettings (L10), it must resolve directly to ApplyNewSettings
            self.assertEqual(
                _resolve_enclosing_symbol(root, "Services/SystemConfiguration.cs", 10),
                "AppConfiguration.ApplyNewSettings",
            )

            # 3. fb_impact(depth=2) traces ApplyWaveserverConfig -> ApplyNewSettings -> SignalRController.cs without .md noise
            imp = analyze_impact(root=str(root), symbols=["ApplyWaveserverConfig"], depth=2)
            self.assertIn("Transitive Callers (hop 2)", imp)
            self.assertIn("ApplyNewSettings", imp)
            self.assertIn("SignalRController.cs", imp)
            self.assertNotIn("METADATA_BUILDER_USAGE.md", imp)
            self.assertNotIn("### `AppConfiguration` (calls", imp)

            # 4. Standalone fb_refs ranks code files ahead of .md docs
            _, refs_out, _, _, _ = find_references("AppConfiguration", root)
            self.assertIn("SignalRController.cs", refs_out)
            self.assertIn("METADATA_BUILDER_USAGE.md", refs_out)
            self.assertLess(refs_out.index("SignalRController.cs"), refs_out.index("METADATA_BUILDER_USAGE.md"))

    def test_impact_dirty_deleted_file_not_reported_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(root), check=True, capture_output=True)
            f = root / "obsolete.bin"
            f.write_bytes(b"\x00\x01\x02\x03")
            subprocess.run(["git", "add", "obsolete.bin"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(root), check=True, capture_output=True)

            # Delete tracked file: `git diff -U0 HEAD` has `+++ /dev/null` (no `+++ b/`),
            # but `git status --porcelain` reports ` D obsolete.bin`.
            f.unlink()
            out = analyze_impact(root=str(root))
            self.assertNotIn("working tree clean", out)
            self.assertIn("dirty git entry", out)
            self.assertIn("obsolete.bin", out)

    def test_impact_and_refs_skip_comment_false_positives(self) -> None:
        from frostbyte.refs import find_references

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "SystemConfiguration.cs").write_text(
                "public class AppConfiguration\n"
                "{\n"
                "    // Only allow 1 concurrent ApplyNewSettings\n"
                "    /* Block mention of ApplyNewSettings\n"
                "       still inside block ApplyNewSettings */\n"
                "    public void ApplyNewSettings() {}\n"
                "    public void Run()\n"
                "    {\n"
                "        int x = 1; // trailing comment ApplyNewSettings\n"
                "        ApplyNewSettings(); // real call\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "helper.py").write_text(
                "# Comment mentioning ApplyNewSettings\n"
                "def ping():\n"
                "    msg = 'ok'  # inline ApplyNewSettings\n"
                "    return msg\n",
                encoding="utf-8",
            )

            rc, out, _, _, _ = find_references("ApplyNewSettings", root, code_only=True)
            self.assertEqual(rc, 0)
            self.assertIn("ApplyNewSettings(); // real call", out)
            self.assertNotIn("Only allow 1 concurrent", out)
            self.assertNotIn("Block mention", out)
            self.assertNotIn("still inside block", out)
            self.assertNotIn("trailing comment", out)
            self.assertNotIn("helper.py", out)

            imp = analyze_impact(root=str(root), symbols=["ApplyNewSettings"], depth=1)
            self.assertNotIn("Only allow 1 concurrent", imp)
            self.assertIn("ApplyNewSettings();", imp)

    def test_batch_search_hit_count_excludes_context_lines_and_clips_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            long_tail = "x" * 340
            lines = [
                "line 1 filler",
                "line 2 filler",
                "line 3 filler",
                "line 4 TargetToken alpha",
                "line 5 filler",
                "line 6 filler",
                "line 7 filler",
                "line 8 filler",
                "line 9 filler",
                "line 10 TargetToken beta",
                "line 11 filler",
                "line 12 filler",
                "line 13 filler",
                "line 14 filler",
                "line 15 filler",
                f"line 16 TargetToken {long_tail}",
                "line 17 filler",
            ]
            (root / "sample.cs").write_text("\n".join(lines) + "\n", encoding="utf-8")

            out = batch_search(
                [{"pattern": "TargetToken"}],
                root=root,
                context_lines=3,
                max_results_per_query=12,
                max_bytes=8000,
            )
            # Must count 3 actual matches, NOT 21+ context lines
            self.assertIn("## `TargetToken` (3 hits)", out)
            self.assertNotIn("capped at 12", out)
            # Long line must not be abruptly cut at 220 without ellipsis
            long_match_line = next(ln for ln in out.splitlines() if "line 16 TargetToken" in ln)
            self.assertGreater(len(long_match_line), 250)
            self.assertTrue(long_match_line.endswith("…"))

    def test_outline_no_orphan_tail_for_last_1_to_4_symbols(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            methods = "\n".join(f"    public void LoadConfigItem{i:03d}() {{}}" for i in range(143))
            cs_file = root / "BigConfig.cs"
            cs_file.write_text(
                f"public class BigConfig\n{{\n{methods}\n}}\n",
                encoding="utf-8",
            )
            # Measure full minimal outline size, then pick a budget that would have
            # dropped the final 1-2 symbols when deducting footer_reserve=112.
            rc_full, out_full, _, full_bytes, _ = format_outline(cs_file, max_bytes=32000)
            self.assertEqual(rc_full, 0)
            # Tight budget: slightly larger than minimal-mode size of 143 symbols + 10 bytes
            # so without orphan grace it would stop at 143 (+1 more).
            rc_min, out_min, _, min_bytes, _ = format_outline(cs_file, max_bytes=full_bytes - 4000)
            self.assertEqual(rc_min, 0)
            # With a budget right around min_bytes + 40 (so running + last_row > budget - 112
            # but <= budget + orphan_grace), all 144 symbols must appear without "+1 more".
            rc_edge, out_edge, _, _, _ = format_outline(cs_file, max_bytes=min_bytes + 40)
            self.assertEqual(rc_edge, 0)
            self.assertNotIn("+1 more", out_edge)
            self.assertIn("LoadConfigItem142", out_edge)

    def test_impact_skips_string_literals_uses_mcp_hint_and_doc_drift_lists_audited_docs(self) -> None:
        from frostbyte.refs import find_references

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Create enough callers to trigger truncation in fb_impact
            callers = "\n".join(
                f"    public void Caller{i:02d}() {{ ApplyNewSettings(); }}"
                for i in range(14)
            )
            (root / "SystemConfiguration.cs").write_text(
                "public class AppConfiguration\n"
                "{\n"
                "    public void ApplyNewSettings()\n"
                "    {\n"
                '        _logger.LogWarning("ApplyNewSettings is already in progress...");\n'
                '        _logger.LogInformation($"ApplyNewSettings started: {GetStatus()}");\n'
                "    }\n"
                "    public string GetStatus() => \"ok\";\n"
                f"{callers}\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "MEMORY.md").write_text("# Memory\nClean notes.\n", encoding="utf-8")
            (root / "AGENT_HANDOVER_ADSEND_MIGRATION.md").write_text("# Handover\nAll good.\n", encoding="utf-8")
            (root / "docs").mkdir()
            (root / "docs" / "guide.md").write_text("# Guide\nNo broken refs.\n", encoding="utf-8")

            # 1. String literals containing symbol name must NOT appear as [ref] in code_only mode
            rc, refs_out, _, _, _ = find_references("ApplyNewSettings", root, code_only=True)
            self.assertEqual(rc, 0)
            self.assertNotIn("already in progress", refs_out)
            self.assertNotIn("ApplyNewSettings started", refs_out)
            # Interpolated expression {GetStatus()} MUST still be detected as a real code ref
            rc_st, refs_st, _, _, _ = find_references("GetStatus", root, code_only=True)
            self.assertEqual(rc_st, 0)
            self.assertIn("GetStatus()", refs_st)

            # 2. fb_impact truncation hint must be MCP-aware (no CLI --limit/narrow path)
            imp = analyze_impact(root=str(root), symbols=["ApplyNewSettings"], depth=1)
            self.assertNotIn("already in progress", imp)
            self.assertNotIn("use --limit or narrow path", imp)
            self.assertIn("fb_refs(symbol=..., limit=...)", imp)

            # 3. fb_doc_drift = 0 must list audited docs (root docs prioritized) and verification counts
            drift = detect_doc_drift(root=str(root))
            self.assertTrue(drift["ok"])
            self.assertIn("Audited docs:", drift["rendered"])
            self.assertIn("Verified:", drift["rendered"])
            self.assertIn("MEMORY.md", drift["rendered"])
            self.assertIn("AGENT_HANDOVER_ADSEND_MIGRATION.md", drift["rendered"])

    def test_full_signatures_default_refs_noise_filter_shared_impact_scan_and_drift_counts(self) -> None:
        from unittest.mock import patch

        from frostbyte import dev_tools as dev_tools_mod
        from frostbyte.refs import find_references
        from frostbyte.symbol_reader import extract_symbol, format_outline

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Services").mkdir()
            cs_file = root / "Services" / "SystemConfiguration.cs"
            full_sig = (
                "public async Task<(bool success, bool hasError, string message, ApplyReport report)> "
                "ApplyNewSettings(SignalRCommandRequest cmd)"
            )
            cs_file.write_text(
                "public class AppConfiguration\n"
                "{\n"
                "    // Guard: only allow 1 concurrent ApplyNewSettings\n"
                f"    {full_sig}\n"
                "    {\n"
                '        _logger.LogWarning("ApplyNewSettings is already in progress...");\n'
                '        _logger.LogInformation("ApplyNewSettings completed");\n'
                "        return (true, false, \"ok\", null);\n"
                "    }\n"
                "    public Task RunCaller(SignalRCommandRequest cmd)\n"
                "    {\n"
                "        return ApplyNewSettings(cmd);\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "Controllers.cs").write_text(
                "public class SignalRController\n"
                "{\n"
                "    private readonly AppConfiguration _cfg;\n"
                "    public Task Dispatch(SignalRCommandRequest cmd) => _cfg.RunCaller(cmd);\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "App.csproj").write_text(
                "<Project><PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup></Project>\n",
                encoding="utf-8",
            )
            (root / "README.md").write_text(
                "# App\n"
                "Targets .NET 10. Verified 42 tests passed.\n"
                "Core entry: `Services/SystemConfiguration.cs` (see ApplyNewSettings).\n",
                encoding="utf-8",
            )

            # 1. signatures_only=True (both format_outline & extract_symbol) must NOT truncate 132-char signature
            rc_out, out_sigs, _, _, _ = format_outline(cs_file, signatures_only=True, max_bytes=4096)
            self.assertEqual(rc_out, 0)
            self.assertIn(full_sig, out_sigs)
            self.assertNotIn("SignalRCommandReq…", out_sigs)

            rc_sym, sym_sigs, _, _, _ = extract_symbol(cs_file, "AppConfiguration.ApplyNewSettings", signatures_only=True)
            self.assertEqual(rc_sym, 0)
            self.assertIn(full_sig, sym_sigs)

            # 2. Standalone fb_refs (code_only=False) skips comments & strings in code, preserves full [def], keeps .md below code
            rc_ref, refs_out, _, _, ref_count = find_references("ApplyNewSettings", root)
            self.assertEqual(rc_ref, 0)
            self.assertIn(full_sig, refs_out)
            self.assertNotIn("already in progress", refs_out)
            self.assertNotIn("ApplyNewSettings completed", refs_out)
            self.assertNotIn("only allow 1 concurrent", refs_out)
            self.assertIn("Services/SystemConfiguration.cs", refs_out)
            self.assertIn("README.md", refs_out)
            self.assertLess(refs_out.index("Services/SystemConfiguration.cs"), refs_out.index("README.md"))
            # Exactly 3 hits: [def] ApplyNewSettings, [ref] RunCaller call, [ref] README.md
            self.assertEqual(ref_count, 3)

            # 3. analyze_impact(depth=2) scans _iter_source_files only ONCE across hops
            orig_iter = dev_tools_mod._iter_source_files
            iter_calls = 0

            def _counting_iter(*args, **kwargs):
                nonlocal iter_calls
                iter_calls += 1
                return orig_iter(*args, **kwargs)

            with patch.object(dev_tools_mod, "_iter_source_files", side_effect=_counting_iter):
                imp = analyze_impact(root=str(root), symbols=["ApplyNewSettings"], depth=2)
            self.assertEqual(iter_calls, 1)
            self.assertIn(full_sig, imp)
            self.assertIn("Transitive Callers (hop 2)", imp)
            self.assertIn("Controllers.cs", imp)
            self.assertIn("Dispatch", imp)

            # 4. fb_doc_drift = 0 reports verified counts for paths, test claims, and framework refs
            drift = detect_doc_drift(root=str(root))
            self.assertTrue(drift["ok"])
            self.assertEqual(drift["checks"]["paths_checked"], 1)
            self.assertEqual(drift["checks"]["test_claims_checked"], 1)
            self.assertEqual(drift["checks"]["framework_refs_checked"], 1)
            self.assertIn("Verified: 1 path ref(s), 1 test claim(s), 1 framework ref(s), 0 retired token(s)", drift["rendered"])

    def test_csharp_multiline_value_tuple_method_outline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cs_file = root / "SystemConfiguration.cs"
            cs_file.write_text(
                "namespace NSIDigitizerCSW;\n"
                "public class AppConfiguration\n"
                "{\n"
                "    public async Task<(\n"
                "        bool success,\n"
                "        bool hasError,\n"
                "        string message,\n"
                "        ApplyReport report\n"
                "    )> ApplyNewSettings(SignalRCommandRequest cmd)\n"
                "    {\n"
                "        return (true, false, \"ok\", new ApplyReport());\n"
                "    }\n\n"
                "    public async Task<(bool ok, string msg)>\n"
                "        ReloadWaveserver(int timeoutMs)\n"
                "    {\n"
                "        return (true, \"reloaded\");\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )
            rc, outline, _, _, _ = format_outline(cs_file)
            self.assertEqual(rc, 0)
            self.assertIn("method|AppConfiguration.ApplyNewSettings|", outline)
            self.assertIn("method|AppConfiguration.ReloadWaveserver|", outline)

    def test_doc_drift_expanded_backtick_windows_anchors_subproject_and_md_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "NSIDigitizerCSW" / "Services").mkdir(parents=True)
            (root / "NSIDigitizerCSW" / "Services" / "CSWtoADSendProtoV2.cs").write_text(
                "public class CSWtoADSendProtoV2 {}\n",
                encoding="utf-8",
            )
            (root / "scripts").mkdir(parents=True)
            (root / "scripts" / "deploy.ps1").write_text("Write-Host 'ok'\n", encoding="utf-8")

            (root / "MEMORY.md").write_text(
                "# Memory\n"
                "- Primary: `NSIDigitizerCSW/Services/CSWtoADSendProtoV2.cs:12-30`\n"
                "- Symbol ref: `NSIDigitizerCSW/Services/CSWtoADSendProtoV2.cs:RunAsync`\n"
                "- Windows path: `NSIDigitizerCSW\\Services\\CSWtoADSendProtoV2.cs`\n"
                "- Subproject relative: `Services/CSWtoADSendProtoV2.cs#L1-L5`\n"
                "- Dot-slash: `./scripts/deploy.ps1`\n"
                "- Link: [Proto](NSIDigitizerCSW/Services/CSWtoADSendProtoV2.cs#L1)\n"
                "- Stale ref: `Services/DeletedLegacyService.cs:40`\n"
                "```bash\n"
                "# Inside fenced code block, should not be flagged\n"
                "echo `Services/NotCheckedInFence.cs`\n"
                "```\n",
                encoding="utf-8",
            )

            rep = detect_doc_drift(root=str(root))
            self.assertFalse(rep["ok"])
            self.assertGreaterEqual(rep["checks"]["paths_checked"], 7)
            missing = [f["detail"] for f in rep["findings"] if f["kind"] == "missing_path"]
            self.assertEqual(len(missing), 1)
            self.assertIn("Services/DeletedLegacyService.cs", missing[0])

    def test_fb_map_skips_vendored_bundle_and_minified_js_assets(self) -> None:
        from frostbyte.repo_map import build_repo_map, default_map_path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            js_dir = root / "NSIDigitizerCSW" / "wwwroot" / "js"
            assets_js_dir = root / "NSIDigitizerCSW" / "wwwroot" / "assets" / "js"
            lib_dir = root / "NSIDigitizerCSW" / "wwwroot" / "lib" / "bootstrap"
            plugins_dir = root / "NSIDigitizerCSW" / "wwwroot" / "plugins" / "chart"
            svc_dir = root / "NSIDigitizerCSW" / "Services"
            js_dir.mkdir(parents=True)
            assets_js_dir.mkdir(parents=True)
            lib_dir.mkdir(parents=True)
            plugins_dir.mkdir(parents=True)
            svc_dir.mkdir(parents=True)

            (js_dir / "bootstrap.bundle.js").write_text("function BootstrapBundle() {}\n", encoding="utf-8")
            (js_dir / "jquery.min.js").write_text("function jQueryMin() {}\n", encoding="utf-8")
            (js_dir / "popper-2.11.8.js").write_text("function PopperVer() {}\n", encoding="utf-8")
            (js_dir / "bootstrap.js").write_text("function BootstrapLib() {}\n", encoding="utf-8")
            (assets_js_dir / "template-ui.js").write_text("function TemplateUi() {}\n", encoding="utf-8")
            (lib_dir / "bootstrap-lib.js").write_text("function BootstrapPkg() {}\n", encoding="utf-8")
            (plugins_dir / "chart-plugin.js").write_text("function ChartPlugin() {}\n", encoding="utf-8")
            (js_dir / "app.js").write_text("function initDigitizerUi() { return true; }\n", encoding="utf-8")
            (svc_dir / "Worker.cs").write_text("public class Worker { public void Run() {} }\n", encoding="utf-8")

            map_path = default_map_path(Path(tmp) / "maps", root)
            rc, out, _, _, _ = build_repo_map(root, map_path=map_path)
            self.assertEqual(rc, 0)
            self.assertNotIn("bootstrap.bundle.js", out)
            self.assertNotIn("jquery.min.js", out)
            self.assertNotIn("popper-2.11.8.js", out)
            self.assertNotIn("bootstrap.js", out)
            self.assertNotIn("template-ui.js", out)
            self.assertNotIn("bootstrap-lib.js", out)
            self.assertNotIn("chart-plugin.js", out)
            self.assertIn("NSIDigitizerCSW/wwwroot/js/app.js", out)
            self.assertIn("NSIDigitizerCSW/Services/Worker.cs", out)

    def test_doc_drift_filters_placeholders_and_resolves_nested_subproject_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 3-level nested sub-project layout: NSIDigitizerCSW/NSIDigitizerCSW/Services/
            svc = root / "NSIDigitizerCSW" / "NSIDigitizerCSW" / "Services"
            cfg = root / "NSIDigitizerCSW" / "Configs"
            doc_deep = root / "NSIDigitizerCSW" / "docs" / "guides"
            svc.mkdir(parents=True)
            cfg.mkdir(parents=True)
            doc_deep.mkdir(parents=True)

            (svc / "SystemConfiguration.cs").write_text("public class SystemConfiguration {}\n", encoding="utf-8")
            (cfg / "SystemConfig.json").write_text("{}\n", encoding="utf-8")
            (doc_deep / "SETUP.md").write_text(
                "# Setup\n"
                "- Template config: `Configs/DAQ_X.json`, `Configs/channel_N.json`, `Configs/slot_[id].json`\n"
                "- Date log: `Configs/log_YYYYMMDD.txt`, `path/to/example.cs`\n"
                "- Real ancestor-relative config: `Configs/SystemConfig.json`\n"
                "- Real parent-relative link: [Cfg](../../Configs/SystemConfig.json)\n"
                "- Real 3-level subproject service: `Services/SystemConfiguration.cs`\n",
                encoding="utf-8",
            )
            (root / "README.md").write_text(
                "# Root\nSee `Services/SystemConfiguration.cs` and `Configs/DAQ_X.json`.\n",
                encoding="utf-8",
            )

            rep = detect_doc_drift(root=str(root))
            self.assertTrue(rep["ok"], f"Unexpected false-positive drift findings: {rep['findings']}")
            self.assertEqual(rep["findings"], [])

    def test_impact_di_receiver_filtering_and_overload_arity_annotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Services").mkdir()
            (root / "Controllers").mkdir()
            (root / "Other").mkdir()

            (root / "Services" / "IADSendService.cs").write_text(
                "namespace App.Services;\n"
                "public interface IADSendService\n"
                "{\n"
                "    Task SendData(byte[] payload);\n"
                "    Task SendData(string channel, byte[] payload);\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "Services" / "ADSendService.cs").write_text(
                "namespace App.Services;\n"
                "public class ADSendService : IADSendService\n"
                "{\n"
                "    public async Task SendData(byte[] payload) { await Task.CompletedTask; }\n"
                "    public async Task SendData(string channel, byte[] payload) { await Task.CompletedTask; }\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "Program.cs").write_text(
                "builder.Services.AddSingleton<IADSendService, ADSendService>();\n",
                encoding="utf-8",
            )
            (root / "Controllers" / "AcquisitionController.cs").write_text(
                "namespace App.Controllers;\n"
                "public class AcquisitionController\n"
                "{\n"
                "    private readonly IADSendService _adSend;\n"
                "    public AcquisitionController(IADSendService adSend) { _adSend = adSend; }\n"
                "    public async Task PushOne(byte[] buf) { await _adSend.SendData(buf); }\n"
                "    public async Task PushTwo(string ch, byte[] buf) { await _adSend.SendData(ch, buf); }\n"
                "}\n",
                encoding="utf-8",
            )
            # Unrelated class with identically named SendData method (no ADSendService/IADSendService)
            (root / "Other" / "SerialTransport.cs").write_text(
                "namespace App.Other;\n"
                "public class SerialTransport\n"
                "{\n"
                "    public void SendData(int port) {}\n"
                "    public void Flush() { SendData(1); }\n"
                "}\n",
                encoding="utf-8",
            )

            out = analyze_impact(root=str(root), symbols=["ADSendService.SendData"], depth=2)
            # Must discover IADSendService relation across repo (even when starting from method)
            self.assertIn("IADSendService.SendData", out)
            # Must classify DI call via `_adSend.SendData(...)` as [ref:di]
            self.assertIn("[ref:di]", out)
            self.assertIn("AcquisitionController.cs", out)
            # Must detect overloads and annotate call arity
            self.assertIn("Overloads:", out)
            self.assertIn("[arity=1->L4]", out)
            self.assertIn("[arity=2->L5]", out)
            # Must filter out unrelated lexical SerialTransport.cs SendData noise
            self.assertNotIn("SerialTransport.cs", out)
            self.assertIn("unrelated lexical match", out)

    def test_fb_map_prioritizes_core_dirs_over_alphabetical_models_on_small_limit(self) -> None:
        from frostbyte.repo_map import build_repo_map, default_map_path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            app = root / "NSIDigitizerCSW"
            (app / "DTOs").mkdir(parents=True)
            (app / "Models").mkdir(parents=True)
            (app / "Services").mkdir(parents=True)

            # Create 30 alphabetical DTO/Model files that would previously starve Services/ at limit=12
            for i in range(15):
                (app / "DTOs" / f"AlphaDto{i:02d}.cs").write_text(
                    f"public class AlphaDto{i:02d} {{ public int Id {{ get; set; }} }}\n",
                    encoding="utf-8",
                )
                (app / "Models" / f"BetaModel{i:02d}.cs").write_text(
                    f"public class BetaModel{i:02d} {{ public string Name {{ get; set; }} }}\n",
                    encoding="utf-8",
                )
            (app / "Program.cs").write_text("public class Program { public static void Main() {} }\n", encoding="utf-8")
            big_body = "\n".join(f"    public void Step{i}() {{}}" for i in range(60))
            (app / "Services" / "SystemConfiguration.cs").write_text(
                f"public class SystemConfiguration {{\n{big_body}\n}}\n",
                encoding="utf-8",
            )
            (app / "Services" / "ADSendService.cs").write_text(
                "public class ADSendService {\n    public void Send() {}\n}\n",
                encoding="utf-8",
            )

            map_path = default_map_path(Path(tmp) / "maps", root)
            rc, out, _, _, _ = build_repo_map(
                root,
                map_path=map_path,
                query="NSIDigitizerCSW",
                limit=10,
                max_bytes=4096,
            )
            self.assertEqual(rc, 0)
            self.assertIn("NSIDigitizerCSW/Program.cs", out)
            self.assertIn("NSIDigitizerCSW/Services/SystemConfiguration.cs", out)
            self.assertIn("NSIDigitizerCSW/Services/ADSendService.cs", out)
            # Core Services/ must appear ahead of DTOs/Models
            self.assertLess(
                out.index("NSIDigitizerCSW/Services/SystemConfiguration.cs"),
                out.index("NSIDigitizerCSW/DTOs/") if "NSIDigitizerCSW/DTOs/" in out else len(out),
            )

    def test_csharp_multiline_and_toplevel_value_tuple_return_outline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cs = root / "TopLevelTuples.cs"
            cs.write_text(
                "using System.Threading.Tasks;\n\n"
                "static async Task<(\n"
                "    bool success,\n"
                "    bool hasError,\n"
                "    string message,\n"
                "    int code\n"
                ")>\n"
                "    ApplyTopLevelSettings(string cmd)\n"
                "{\n"
                "    await Task.CompletedTask;\n"
                "    return (true, false, cmd, 0);\n"
                "}\n",
                encoding="utf-8",
            )
            rc, outline, _, _, _ = format_outline(cs)
            self.assertEqual(rc, 0)
            self.assertIn("function|ApplyTopLevelSettings|", outline)

    def test_fb_map_demotes_wwwroot_assets_esm_and_no_symbol_files(self) -> None:
        from frostbyte.repo_map import build_repo_map, default_map_path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            app = root / "NSIDigitizerCSW"
            js_dir = app / "wwwroot" / "js"
            svc_dir = app / "Services"
            mdl_dir = app / "Models"
            js_dir.mkdir(parents=True)
            svc_dir.mkdir(parents=True)
            mdl_dir.mkdir(parents=True)

            # Vendored ESM build must be skipped completely
            (js_dir / "bootstrap.esm.js").write_text("export class Modal {}\n", encoding="utf-8")
            # Many static JS files (including no-symbol init scripts) must not starve Services/ or Models/
            for i in range(12):
                (js_dir / f"widget_{i:02d}.js").write_text(
                    f"// widget init {i}\nconsole.log({i});\n" * 20,
                    encoding="utf-8",
                )
            (svc_dir / "SystemConfiguration.cs").write_text(
                "public class SystemConfiguration { public void Apply() {} }\n",
                encoding="utf-8",
            )
            (mdl_dir / "DigitizerModel.cs").write_text(
                "public class DigitizerModel { public int Id { get; set; } }\n",
                encoding="utf-8",
            )
            (svc_dir / "EmptyStub.cs").write_text("// no symbols here\n" * 40, encoding="utf-8")

            map_path = default_map_path(Path(tmp) / "maps", root)
            rc, out, _, _, _ = build_repo_map(
                root,
                map_path=map_path,
                query="NSIDigitizerCSW",
                limit=6,
                max_bytes=4096,
            )
            self.assertEqual(rc, 0)
            self.assertNotIn("bootstrap.esm.js", out)
            self.assertIn("NSIDigitizerCSW/Services/SystemConfiguration.cs", out)
            self.assertIn("NSIDigitizerCSW/Models/DigitizerModel.cs", out)
            # Core code & Models must rank ahead of wwwroot/js
            if "wwwroot/js/" in out:
                self.assertLess(
                    out.index("NSIDigitizerCSW/Models/DigitizerModel.cs"),
                    out.index("wwwroot/js/"),
                )
            # Symbol-bearing file in Services/ must rank ahead of (no symbols) stub
            if "EmptyStub.cs" in out:
                self.assertLess(
                    out.index("NSIDigitizerCSW/Services/SystemConfiguration.cs"),
                    out.index("NSIDigitizerCSW/Services/EmptyStub.cs"),
                )

            # Explicit query for wwwroot still surfaces non-vendored JS files outside assets/lib
            rc_w, out_w, _, _, _ = build_repo_map(
                root,
                map_path=map_path,
                query="wwwroot",
                limit=6,
                max_bytes=4096,
            )
            self.assertEqual(rc_w, 0)
            self.assertIn("NSIDigitizerCSW/wwwroot/js/widget_", out_w)
            self.assertNotIn("bootstrap.esm.js", out_w)

    def test_batch_search_scales_budget_for_context_lines_and_trims_dangling_separator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Spread 12 hits across 3 files (4 per file, within rg --max-count 5)
            # so context_lines=3 output is ~8350B (>8000B default, <=8800B scaled budget).
            for f_idx in range(3):
                blocks = []
                for j in range(4):
                    i = f_idx * 4 + j
                    pad = f"padding_data_{i:02d}_" + ("a" * 58)
                    blocks.extend([
                        f"// pre3 {pad}",
                        f"// pre2 {pad}",
                        f"// pre1 {pad}",
                        f"void ADSendNative_{i:02d}() {{ /* {pad} */ }}",
                        f"// post1 {pad}",
                        f"// post2 {pad}",
                        f"// post3 {pad}",
                        "",
                    ])
                (root / f"adsend_{f_idx}.c").write_text("\n".join(blocks), encoding="utf-8")

            # Default max_bytes=None with context_lines=3 scales up to 8800B
            out = batch_search(
                [{"pattern": "ADSendNative_"}],
                root=root,
                context_lines=3,
                max_results_per_query=12,
                max_bytes=None,
            )
            self.assertIn("ADSendNative_11", out)
            self.assertNotIn("omitted in per-query budget", out)

            # Under a tight explicit budget, progressive degradation keeps all matching files
            # visible (file:line summary) and never leaves a dangling `--` line.
            tight = batch_search(
                [{"pattern": "ADSendNative_"}, {"pattern": "ADSendNative_00"}],
                root=root,
                context_lines=3,
                max_results_per_query=12,
                max_bytes=1200,
            )
            self.assertIn("auto-degraded", tight)
            for fname in ("adsend_0.c", "adsend_1.c", "adsend_2.c"):
                self.assertIn(fname, tight)
            lines = tight.splitlines()
            for idx, ln in enumerate(lines):
                if ("omitted in per-query budget" in ln or "auto-degraded" in ln) and idx > 0:
                    self.assertNotEqual(lines[idx - 1].strip(), "--")

            # Even under an ultra-tight budget that overflows the file summary,
            # hard truncation must never leave a dangling `--` separator.
            ultra_tight = batch_search(
                [{"pattern": "ADSendNative_"}, {"pattern": "ADSendNative_00"}],
                root=root,
                context_lines=3,
                max_results_per_query=12,
                max_bytes=420,
            )
            self.assertIn("omitted in per-query budget", ultra_tight)
            u_lines = ultra_tight.splitlines()
            for idx, ln in enumerate(u_lines):
                if "omitted in per-query budget" in ln and idx > 0:
                    self.assertNotEqual(u_lines[idx - 1].strip(), "--")

    def test_doc_drift_distinguishes_illustrative_example_paths_from_missing_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Config").mkdir()
            (root / "Services").mkdir()
            (root / "Examples" / "Metadata").mkdir(parents=True)
            (root / "Config" / "RealConfig.json").write_text("{}\n", encoding="utf-8")
            (root / "Services" / "LiveService.cs").write_text("public class LiveService {}\n", encoding="utf-8")

            # Tutorial/usage doc under Examples/ referencing illustrative config path
            (root / "Examples" / "Metadata" / "XMLMETADATABUILDER_USAGE.md").write_text(
                "# XML Metadata Builder Usage\n"
                "Load FIR coefficients from `Config/FIRCoefficient_0.json`.\n",
                encoding="utf-8",
            )
            # Root README with an inline example (e.g.) and one real broken ref
            (root / "README.md").write_text(
                "# App\n"
                "- Real config: `Config/RealConfig.json`\n"
                "- For example, place custom filters at `Config/FIRCoefficient_9.json`.\n"
                "- Core service: `Services/LiveService.cs`\n",
                encoding="utf-8",
            )

            rep = detect_doc_drift(root=str(root))
            self.assertTrue(rep["ok"], f"Unexpected drift findings: {rep['findings']}")
            self.assertEqual(rep["findings"], [])
            self.assertGreaterEqual(len(rep["illustrative_paths"]), 2)
            self.assertIn("Illustrative example paths (skipped):", rep["rendered"])

            # Now add a genuinely broken non-illustrative reference -> must be flagged
            (root / "README.md").write_text(
                "# App\n"
                "- Core service: `Services/DeletedService.cs`\n",
                encoding="utf-8",
            )
            rep2 = detect_doc_drift(root=str(root))
            self.assertFalse(rep2["ok"])
            missing = [f for f in rep2["findings"] if f["kind"] == "missing_path"]
            self.assertEqual(len(missing), 1)
            self.assertIn("Services/DeletedService.cs", missing[0]["detail"])

    def test_read_slices_symbol_truncation_uses_mcp_hint_format(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            body_lines = [f'        Console.WriteLine("step {i:03d} " + new string(\'x\', 50));' for i in range(200)]
            cs_file = root / "SystemConfiguration.cs"
            # ~6.5 KB symbol (<= 10,000 B no-spill ceiling) may suggest max_bytes=<full>
            body_lines_med = [f'        Console.WriteLine("step {i:03d} " + new string(\'x\', 50));' for i in range(95)]
            cs_file.write_text(
                "public class AppConfiguration\n{\n"
                "    public async Task<(bool success, bool hasError, string message, ApplyReport report)> ApplyNewSettings(SignalRCommandRequest cmd)\n"
                "    {\n"
                + "\n".join(body_lines_med)
                + "\n        return (true, false, \"ok\", null);\n    }\n}\n",
                encoding="utf-8",
            )
            # MCP read_slices truncation must emit fb_read_slices(...) hint, not CLI frostbyte read
            out = read_slices(
                [{"path": "SystemConfiguration.cs", "symbol": "AppConfiguration.ApplyNewSettings"}],
                root=root,
                max_bytes=2048,
            )
            self.assertIn("fb_read_slices(requests=[", out)
            self.assertIn('"start_line":', out)
            self.assertIn('"end_line":', out)
            self.assertNotIn("frostbyte read", out)
            self.assertIn("max_bytes=", out)

            # Symbol > 10,000 B no-spill ceiling must NOT suggest max_bytes > 10000
            huge_lines = [f'        Console.WriteLine("huge {i:03d} " + new string(\'y\', 80));' for i in range(200)]
            huge_cs = root / "HugeConfig.cs"
            huge_cs.write_text(
                "public class HugeApp\n{\n    public void RunHuge()\n    {\n"
                + "\n".join(huge_lines)
                + "\n    }\n}\n",
                encoding="utf-8",
            )
            out_huge = read_slices(
                [{"path": "HugeConfig.cs", "symbol": "HugeApp.RunHuge"}],
                root=root,
                max_bytes=2048,
            )
            self.assertIn("fb_read_slices(requests=[", out_huge)
            self.assertNotIn("max_bytes=", out_huge)

            # CLI extract_symbol default hint_style="cli" remains backward compatible
            code, cli_out, _, _, _ = extract_symbol(
                cs_file, "AppConfiguration.ApplyNewSettings", max_bytes=2048
            )
            self.assertEqual(code, 0)
            self.assertIn("frostbyte read", cli_out)
            self.assertIn("--start", cli_out)

    def test_batch_search_adaptively_trims_context_lines_before_dropping_hits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for q_idx, prefix in enumerate(("ADSendNative_", "OtherWorker_", "ThirdHandler_")):
                for f_idx in range(3):
                    blocks: list[str] = []
                    for j in range(4):
                        i = f_idx * 4 + j
                        pad = f"d{q_idx}_{i:02d}_" + ("x" * 32)
                        blocks.extend([
                            f"// pre3 {pad}",
                            f"// pre2 {pad}",
                            f"// pre1 {pad}",
                            f"void {prefix}{i:02d}() {{ /* {pad} */ }}",
                            f"// post1 {pad}",
                            f"// post2 {pad}",
                            f"// post3 {pad}",
                            "",
                        ])
                    (root / f"mod_{q_idx}_{f_idx}.c").write_text("\n".join(blocks), encoding="utf-8")

            # 3 queries x 12 hits with context_lines=3 exceeds 8800 B at full ctx=3,
            # so adaptive context trimming should shrink context (3->1 or 3->0) and keep all 12 hits.
            out = batch_search(
                [
                    {"pattern": "ADSendNative_"},
                    {"pattern": "OtherWorker_"},
                    {"pattern": "ThirdHandler_"},
                ],
                root=root,
                context_lines=3,
                max_results_per_query=12,
                max_bytes=8800,
            )
            self.assertIn("ADSendNative_00", out)
            self.assertIn("ADSendNative_11", out)
            self.assertIn("OtherWorker_11", out)
            self.assertIn("ThirdHandler_11", out)
            self.assertIn("context auto-trimmed 3→", out)
            self.assertNotIn("omitted in per-query budget", out)

    def test_fb_map_includes_project_manifests_and_mcp_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "NSI-AD24_NEO-1_CSW.csproj").write_text("<Project Sdk=\"Microsoft.NET.Sdk\"></Project>\n", encoding="utf-8")
            (root / "NSI.sln").write_text("Microsoft Visual Studio Solution File\n", encoding="utf-8")
            (root / "Services").mkdir()
            for i in range(10):
                (root / "Services" / f"Worker{i}.cs").write_text(
                    f"public class Worker{i} {{ public void Run() {{}} }}\n",
                    encoding="utf-8",
                )
            map_path = root / ".fb_map.json"
            rc, out, _, _, _ = build_repo_map(
                root,
                map_path=map_path,
                limit=4,
                max_bytes=2048,
                hint_style="mcp",
            )
            self.assertEqual(rc, 0)
            self.assertIn("Manifests:", out)
            self.assertIn("NSI-AD24_NEO-1_CSW.csproj", out)
            self.assertIn("NSI.sln", out)
            self.assertIn("(pass query, limit, or max_bytes)", out)

            # Querying directly for the .csproj manifest must return a match even when 0 code files match
            rc_q, out_q, _, _, _ = build_repo_map(
                root,
                map_path=map_path,
                query="NSI-AD24",
                hint_style="mcp",
            )
            self.assertEqual(rc_q, 0)
            self.assertIn("NSI-AD24_NEO-1_CSW.csproj", out_q)

    def test_batch_search_strict_context_preserves_full_context_lines(self) -> None:
        from frostbyte.composite_tools import batch_search

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pad = "x" * 60
            for q_idx, sym in enumerate(("ADSendNative_", "OtherWorker_", "ThirdHandler_")):
                for f_idx in range(12):
                    blocks = [
                        f"// pre1 {f_idx} {pad}",
                        f"// pre2 {f_idx} {pad}",
                        f"// pre3 {f_idx} {pad}",
                        f"void {sym}{f_idx:02d}() {{ /* {pad} */ }}",
                        f"// post1 {f_idx} {pad}",
                        f"// post2 {f_idx} {pad}",
                        f"// post3 {f_idx} {pad}",
                    ]
                    (root / f"mod_{q_idx}_{f_idx:02d}.c").write_text("\n".join(blocks) + "\n", encoding="utf-8")

            # Default strict_context=False auto-trims and includes strict_context hint
            out_default = batch_search(
                [
                    {"pattern": "ADSendNative_"},
                    {"pattern": "OtherWorker_"},
                    {"pattern": "ThirdHandler_"},
                ],
                root=root,
                context_lines=3,
                max_results_per_query=12,
                max_bytes=8800,
            )
            self.assertIn("context auto-trimmed 3→", out_default)
            self.assertIn("strict_context=true", out_default)

            # strict_context=True preserves all ±3 context lines on kept hit groups
            out_strict = batch_search(
                [
                    {"pattern": "ADSendNative_"},
                    {"pattern": "OtherWorker_"},
                    {"pattern": "ThirdHandler_"},
                ],
                root=root,
                context_lines=3,
                strict_context=True,
                max_results_per_query=12,
                max_bytes=8800,
            )
            self.assertNotIn("context auto-trimmed", out_strict)
            self.assertIn("hit group(s) omitted to preserve ±3 context lines", out_strict)
            import re as _re
            m_first = _re.search(r"void ADSendNative_(\d+)\(\)", out_strict)
            self.assertIsNotNone(m_first, f"Expected an ADSendNative_ hit in:\n{out_strict[:400]}")
            kept_idx = int(m_first.group(1))
            self.assertIn(f"// pre1 {kept_idx}", out_strict)
            self.assertIn(f"// post3 {kept_idx}", out_strict)

    def test_diagnose_auto_slices_msbuild_project_level_error(self) -> None:
        from frostbyte.dev_tools import diagnose_command

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / "NSIDigitizerCSW"
            proj_dir.mkdir(parents=True)
            csproj = proj_dir / "NSIDigitizerCSW.csproj"
            # >35 lines to also test smart XML slicing around matching <ProjectReference>
            extra_props = "\n".join(f"    <CustomProp{i}>Val{i}</CustomProp{i}>" for i in range(30))
            csproj.write_text(
                "<Project Sdk=\"Microsoft.NET.Sdk.Web\">\n"
                "  <PropertyGroup>\n"
                "    <TargetFramework>net10.0</TargetFramework>\n"
                "    <Nullable>enable</Nullable>\n"
                f"{extra_props}\n"
                "  </PropertyGroup>\n"
                "  <ItemGroup>\n"
                "    <ProjectReference Include=\"..\\NSIDigitizerCore\\NSIDigitizerCore.csproj\" />\n"
                "    <PackageReference Include=\"Serilog.AspNetCore\" Version=\"8.0.0\" />\n"
                "  </ItemGroup>\n"
                "</Project>\n",
                encoding="utf-8",
            )
            reported_path = proj_dir / ".." / proj_dir.name / csproj.name
            script = root / "fake_msbuild.py"
            script.write_text(
                "import sys\n"
                f"print(r\"CSC : error CS0006: Metadata file 'D:\\build\\NSIDigitizerCore.dll' could not be found [{reported_path}]\")\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            out = diagnose_command(f'"{sys.executable}" "{script}"', cwd=str(root))
            self.assertIn("Auto-Sliced Error Context (1 project-level file(s))", out)
            self.assertNotIn("no local file:line error locations parsed", out)
            self.assertIn("NSIDigitizerCSW/NSIDigitizerCSW.csproj (project-level error context", out)
            self.assertIn(">>> ", out)
            self.assertIn("NSIDigitizerCore.csproj", out)
            self.assertIn("error CS0006", out)

    def test_fb_map_excludes_wwwroot_template_dirs_and_deprioritizes_static_omitted_dirs(self) -> None:
        from frostbyte.repo_map import build_repo_map, default_map_path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            app = root / "NSIDigitizerCSW"
            widgets_dir = app / "wwwroot" / "assets" / "js" / "widgets"
            charts_dir = app / "wwwroot" / "assets" / "js" / "chart_maps"
            lib_dir = app / "wwwroot" / "lib" / "jquery"
            custom_js_dir = app / "wwwroot" / "js"
            svc_dir = app / "Services"
            ctrl_dir = app / "Controllers"
            for d in (widgets_dir, charts_dir, lib_dir, custom_js_dir, svc_dir, ctrl_dir):
                d.mkdir(parents=True, exist_ok=True)

            # 45 template widget files + 11 chart_maps + 5 lib files under wwwroot/assets & wwwroot/lib
            # must NOT be counted or appear in Omitted dirs
            for i in range(45):
                (widgets_dir / f"widget_{i:02d}.js").write_text(
                    f"function initWidget{i}() {{ return {i}; }}\n" * 10,
                    encoding="utf-8",
                )
            for i in range(11):
                (charts_dir / f"chart_{i:02d}.js").write_text(
                    f"function initChart{i}() {{ return {i}; }}\n" * 10,
                    encoding="utf-8",
                )
            for i in range(5):
                (lib_dir / f"jquery_{i:02d}.js").write_text(
                    f"function jqMod{i}() {{ return {i}; }}\n" * 10,
                    encoding="utf-8",
                )
            # Custom app JS directly under wwwroot/js/ is still retained
            (custom_js_dir / "app.js").write_text(
                "function initDigitizerApp() { return true; }\n" * 25,
                encoding="utf-8",
            )
            for i in range(4):
                (svc_dir / f"Service{i}.cs").write_text(
                    f"public class Service{i} {{ public void Run() {{}} }}\n",
                    encoding="utf-8",
                )
            for i in range(4):
                (ctrl_dir / f"Controller{i}.cs").write_text(
                    f"public class Controller{i} {{ public void Handle() {{}} }}\n",
                    encoding="utf-8",
                )

            map_path = default_map_path(Path(tmp) / "maps", root)
            rc, out, _, _, _ = build_repo_map(
                root,
                map_path=map_path,
                limit=4,
                max_bytes=2048,
                hint_style="mcp",
            )
            self.assertEqual(rc, 0)
            # Total files = 4 Services + 4 Controllers + 1 app.js = 9 (NOT 70!)
            self.assertIn("/9 files,", out)
            self.assertNotIn("wwwroot/assets/", out)
            self.assertNotIn("wwwroot/lib/", out)
            self.assertNotIn("widgets/", out)
            self.assertNotIn("chart_maps/", out)
            # Omitted dirs should list code dir before wwwroot/js/
            self.assertIn("Omitted dirs:", out)
            omitted_line = next(ln for ln in out.splitlines() if ln.startswith("Omitted dirs:"))
            self.assertNotIn("wwwroot/assets/", omitted_line)
            self.assertNotIn("wwwroot/lib/", omitted_line)
            self.assertNotIn("widgets/", omitted_line)
            self.assertNotIn("chart_maps/", omitted_line)
            if "wwwroot/js/" in omitted_line and "Controllers/" in omitted_line:
                self.assertLess(
                    omitted_line.index("Controllers/"),
                    omitted_line.index("wwwroot/js/"),
                )

    def test_cpp_parser_extern_c_attribute_and_struct_pointer_functions(self) -> None:
        from frostbyte.symbol_reader import get_or_build_index

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) C header wrapped in extern "C" { ... } must NOT return (no symbols)
            hdr = root / "msc_host.h"
            hdr.write_text(
                "#pragma once\n"
                "#ifdef __cplusplus\n"
                'extern "C" {\n'
                "#endif\n"
                "typedef struct {\n"
                "    int dev_addr;\n"
                "} msc_host_device_handle_t;\n"
                "int msc_host_install(const msc_host_device_handle_t *cfg);\n"
                "int msc_host_uninstall(void);\n"
                "#ifdef __cplusplus\n"
                "}\n"
                "#endif\n",
                encoding="utf-8",
            )
            idx_h = get_or_build_index(hdr)
            names_h = [s.name for s in idx_h.symbols]
            self.assertIn("msc_host_device_handle_t", names_h)
            self.assertIn("msc_host_install", names_h)
            self.assertIn("msc_host_uninstall", names_h)

            # 2) __attribute__((packed)) struct typedef & struct* return functions must NOT yield
            # `__attribute__` or duplicate `wireguard_peer`
            src = root / "wireguard.c"
            src.write_text(
                "typedef struct __attribute__((packed)) {\n"
                "    unsigned short len;\n"
                "} nsi_pkt_hdr_t;\n"
                "struct wireguard_peer {\n"
                "    int id;\n"
                "};\n"
                "struct wireguard_peer *peer_lookup_by_id(int id) {\n"
                "    return 0;\n"
                "}\n"
                "struct wireguard_peer *peer_alloc(void) {\n"
                "    return 0;\n"
                "}\n",
                encoding="utf-8",
            )
            idx_c = get_or_build_index(src)
            names_c = [s.name for s in idx_c.symbols]
            self.assertNotIn("__attribute__", names_c)
            self.assertIn("nsi_pkt_hdr_t", names_c)
            self.assertEqual(names_c.count("wireguard_peer"), 1)
            self.assertIn("peer_lookup_by_id", names_c)
            self.assertIn("peer_alloc", names_c)

    def test_fb_refs_code_only_option_and_code_vs_docs_header_split(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.c").write_text("void target_route(void) {}\nvoid init(void) { target_route(); }\n", encoding="utf-8")
            (root / "memory.md").write_text("Notes: target_route is documented here.\nAgain target_route.\n", encoding="utf-8")
            cfg = Config(data_dir=root / "data")
            store = ContextStore(cfg.context_db_path)

            # Default includes docs and annotates [code, docs] split in header
            r_all = handle_mcp_request(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "fb_refs", "arguments": {"symbol": "target_route", "root": str(root)}}},
                cfg,
                store=store,
            )
            txt_all = r_all["result"]["content"][0]["text"]
            self.assertIn("[2 code, 2 docs]", txt_all)
            self.assertIn("memory.md", txt_all)

            # code_only=True excludes memory.md completely
            r_code = handle_mcp_request(
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "fb_refs", "arguments": {"symbol": "target_route", "root": str(root), "code_only": True}}},
                cfg,
                store=store,
            )
            txt_code = r_code["result"]["content"][0]["text"]
            self.assertIn("app.c", txt_code)
            self.assertNotIn("memory.md", txt_code)
            self.assertNotIn("docs]", txt_code)

    def test_read_slices_default_7500_and_mcp_32kb_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(data_dir=root / "data")
            store = ContextStore(cfg.context_db_path)
            reqs = []
            # Four slices exceed the 7.5 KB default and fit in the explicit 32 KB budget.
            for idx in range(4):
                p = root / f"mod_{idx}.c"
                lines = [f"int mod_{idx}_line_{i:03d} = {i}; // " + ("a" * 35) for i in range(60)]
                p.write_text("\n".join(lines) + "\n", encoding="utf-8")
                reqs.append({"path": str(p), "start_line": 1, "end_line": 60})

            out = read_slices(reqs)
            # Four slices (~15.6 KB total) stay strictly <= 10,000 B no-spill ceiling and preserve all 4 headers via water-filling
            self.assertLessEqual(len(out.encode("utf-8")), 10000)
            self.assertIn("[PARTIAL:", out)
            self.assertIn("mod_3.c", out)  # capped evidence remains discoverable

            # Unbounded two-file read fits completely within 10,000 B inline ceiling (no artificial 6,144 B chop)
            out_unbounded = read_slices([{"path": str(root / "mod_0.c")}, {"path": str(root / "mod_1.c")}])
            self.assertLessEqual(len(out_unbounded.encode("utf-8")), 10000)
            self.assertIn("mod_1_line_059", out_unbounded)

            # MCP fb_read_slices hard-clamps max_bytes=32768 to 10,000 B so Antigravity NEVER spills to output.txt
            resp = handle_mcp_request(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {"name": "fb_read_slices", "arguments": {"requests": reqs, "max_bytes": 32768}},
                },
                cfg,
                store=store,
            )
            mcp_txt = resp["result"]["content"][0]["text"]
            self.assertLessEqual(len(mcp_txt.encode("utf-8")), 10000)
            self.assertIn("[no-spill cap:", mcp_txt)
            self.assertNotIn("output capped at 8,800 B", mcp_txt)
            # Splitting the 4 modules across 2 parallel fb_read_slices calls fits all 4 cleanly <= 10,000 B each
            r_p1 = handle_mcp_request(
                {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "fb_read_slices", "arguments": {"requests": reqs[:2]}}},
                cfg,
                store=store,
            )["result"]["content"][0]["text"]
            r_p2 = handle_mcp_request(
                {"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "fb_read_slices", "arguments": {"requests": reqs[2:]}}},
                cfg,
                store=store,
            )["result"]["content"][0]["text"]
            self.assertLessEqual(len(r_p1.encode("utf-8")), 10000)
            self.assertLessEqual(len(r_p2.encode("utf-8")), 10000)
            self.assertIn("mod_1_line_059", r_p1)
            self.assertIn("mod_3_line_059", r_p2)

    def test_runner_table_output_cap_and_box_drawing_ascii(self) -> None:
        from unittest.mock import patch

        from frostbyte.condenser import _try_condense_toolchain_output
        from frostbyte.runner import (
            _looks_like_tabular_output,
            _normalize_box_drawing_ascii,
            run_wrapped_command,
        )

        # Box-drawing normalization eliminates CP437 Γöé mojibake
        box_tbl = "┌──────────────┬────────┐\n│ web_assets.bin │ 123456 │\n└──────────────┴────────┘\n"
        norm = _normalize_box_drawing_ascii(box_tbl)
        self.assertNotIn("│", norm)
        self.assertIn("| web_assets.bin | 123456 |", norm)
        self.assertTrue(norm.isascii())

        # idf.py size-components table (~14 KB) is recognized as tabular and NOT misrouted to cpp_cmake
        rows = [
            "Total sizes:",
            "Used static DRAM: 120000 bytes",
            "Archive File | DRAM .data | DRAM .bss | IRAM | Flash code | Flash rodata | Total",
            "warning: idf.py size-components sample note",
        ]
        for i in range(140):
            rows.append(
                f"libcomponent_{i:03d}_web_assets.a | {100 + i:6d} | {200 + i:6d} | {300 + i:6d} | {4000 + i:7d} | {500 + i:6d} | {5100 + i:7d}"
            )
        tbl_text = "\n".join(rows) + "\n"
        self.assertGreater(len(tbl_text.encode("utf-8")), 12000)
        self.assertTrue(_looks_like_tabular_output(tbl_text))
        self.assertIsNone(_try_condense_toolchain_output(rows))

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(data_dir=Path(tmp) / "data", max_bytes=8192)
            with patch("frostbyte.runner.execute_raw_command", return_value=(0, tbl_text)):
                rc, out = run_wrapped_command("idf.py size-components", config=cfg, cwd=tmp)
            self.assertEqual(rc, 0)
            self.assertIn("libcomponent_000_web_assets.a", out)
            self.assertIn("libcomponent_139_web_assets.a", out)
            self.assertNotIn("lines omitted", out)

    def test_post_fix_review_defers_while_build_in_flight(self) -> None:
        import os
        import subprocess
        from unittest.mock import patch

        from frostbyte import collab_blackboard
        from frostbyte.hook import _looks_like_test_evidence_command, handle_pre_invocation
        from frostbyte.runner import _TEST_RUNNER_CMD_RE

        self.assertTrue(_looks_like_test_evidence_command("idf.py build"))
        self.assertIsNotNone(_TEST_RUNNER_CMD_RE.search("idf.py build"))

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            repo = tp / "repo"
            repo.mkdir()
            subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            (repo / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
            (repo / "main.c").write_text("int main(void) { return 1; }\n", encoding="utf-8")

            cdir = tp / "collab"
            sid = "sess-idf-inflight"
            collab_blackboard.update_blackboard(
                sid,
                {
                    "last_route": "tools",
                    "requires_post_review": True,
                    "workspace_cwd": str(repo),
                    "goal_summary": "fix main.c",
                    "modified_files": ["main.c"],
                    "baseline_diff_hash": "oldhash",
                },
                base_dir=cdir,
            )
            # Simulate idf.py build currently running in background (exit_code=None)
            collab_blackboard.record_test_evidence(
                sid,
                command="idf.py build",
                summary="invoked (exit status unverified)",
                base_dir=cdir,
            )

            cfg = Config(data_dir=tp / "data")
            dispatched: list[dict] = []

            def fake_disp(job: dict, timeout_sec: float = 0.35) -> dict:
                dispatched.append(job)
                return {"task_id": f"t-{len(dispatched)}"}

            with (
                patch.dict(
                    os.environ,
                    {
                        "PYTEST_CURRENT_TEST": "",
                        "FROSTBYTE_COLLAB_DIR": str(cdir),
                        "FROSTBYTE_POST_FIX_REVIEW": "1",
                    },
                ),
                patch("frostbyte.hook._try_dashboard_collab_dispatch", side_effect=fake_disp),
            ):
                handle_pre_invocation(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": sid,
                        "invocationNum": 1,
                        "workspacePath": str(repo),
                        "lastUserInput": "fix main.c",
                    },
                    config=cfg,
                )
            self.assertEqual(dispatched, [], "post_fix_review must defer while idf.py build is in-flight")

            # Once idf.py build completes with exit_code=0, post_fix_review dispatches normally (when opted-in)
            collab_blackboard.record_test_evidence(
                sid,
                command="idf.py build",
                summary="exit_code=0",
                exit_code=0,
                base_dir=cdir,
            )
            with (
                patch.dict(
                    os.environ,
                    {
                        "PYTEST_CURRENT_TEST": "",
                        "FROSTBYTE_COLLAB_DIR": str(cdir),
                        "FROSTBYTE_POST_FIX_REVIEW": "1",
                    },
                ),
                patch("frostbyte.hook._try_dashboard_collab_dispatch", side_effect=fake_disp),
            ):
                handle_pre_invocation(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": sid,
                        "invocationNum": 2,
                        "workspacePath": str(repo),
                        "lastUserInput": "fix main.c",
                    },
                    config=cfg,
                )
            self.assertEqual(len(dispatched), 1)
            self.assertEqual(dispatched[0]["purpose"], "post_fix_review")

    def test_analyze_impact_deleted_symbols_unstaged_and_ref_classification(self) -> None:
        """Deleted function/class/method (unstaged) finds cross-file refs and distinguishes caller/import/name-ref."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "tests").mkdir()
            (root / "src" / "__init__.py").write_text("", encoding="utf-8")
            (root / "src" / "billing.py").write_text(
                "def keep_billing():\n    return 1\n\n"
                "def calc_tax(amount: int) -> int:\n    return amount // 10\n\n"
                "class InvoiceFormatter:\n    def format_line(self, x: str) -> str:\n        return x.strip()\n\n"
                "def dead_helper():\n    return 0\n",
                encoding="utf-8",
            )
            (root / "src" / "checkout.py").write_text(
                "from src.billing import calc_tax\n\n"
                "TAX_CB = calc_tax\n\n"
                "def checkout(v: int) -> int:\n    return calc_tax(v)\n",
                encoding="utf-8",
            )
            (root / "src" / "report.py").write_text(
                "from src.billing import InvoiceFormatter\n\n"
                "def render(fmt: InvoiceFormatter) -> str:\n    return fmt.format_line('ok')\n\n"
                "def make_fmt():\n    return InvoiceFormatter()\n",
                encoding="utf-8",
            )
            (root / "src" / "unrelated.py").write_text(
                "# calc_tax was removed\n"
                "NOTE = 'calc_tax InvoiceFormatter'\n"
                "def other(obj):\n    return obj.calc_tax()\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_billing.py").write_text(
                "from src.billing import calc_tax\n\n"
                "def test_tax():\n    assert calc_tax(100) == 10\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(root), check=True, capture_output=True)

            # Unstaged deletion of calc_tax, InvoiceFormatter, dead_helper
            (root / "src" / "billing.py").write_text("def keep_billing():\n    return 1\n", encoding="utf-8")
            out = analyze_impact(root=str(root), depth=1)

            self.assertIn("## Deleted / Removed Symbols & Blast Radius", out)
            self.assertNotIn("keep_billing (def", out)
            self.assertIn("[caller] src/checkout.py:6|", out)
            self.assertIn("[import] src/checkout.py:1|", out)
            self.assertIn("[name-ref:unverified] src/checkout.py:3|", out)
            # obj.calc_tax() has unverified receiver -> must NOT be labeled [caller]
            self.assertIn("[name-ref:unverified] src/unrelated.py:4|", out)
            self.assertNotIn("[caller] src/unrelated.py:4|", out)
            # Comments & strings must not appear
            self.assertNotIn("calc_tax was removed", out)
            self.assertNotIn("NOTE =", out)
            # Deleted class + typed method call
            self.assertIn("[caller] src/report.py:7|", out)
            self.assertIn("[import] src/report.py:1|", out)
            self.assertIn("[name-ref:unverified] src/report.py:3|", out)
            self.assertIn("[caller] src/report.py:4|", out)
            # Unused deleted symbol reports 0 external refs
            self.assertIn("`dead_helper`", out)
            self.assertIn("0 external refs found", out)
            # Related test file surfaced
            self.assertIn("tests/test_billing.py", out)

    def test_analyze_impact_deleted_symbols_staged_and_git_rm_cached(self) -> None:
        """Staged symbol deletion, git rm --cached, multiline imports, and shadowed locals are handled accurately."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "auth.py").write_text(
                "def active_auth(t):\n    return bool(t)\n\ndef legacy_auth(t):\n    return t == 'ok'\n",
                encoding="utf-8",
            )
            (root / "src" / "api.py").write_text(
                "from src.auth import (\n    legacy_auth,\n)\n\n"
                "def shadow(legacy_auth):\n    return legacy_auth()\n\n"
                "def handle(t):\n    return legacy_auth(t)\n",
                encoding="utf-8",
            )
            (root / "src" / "cached_mod.py").write_text("def cached_fn():\n    return 1\n", encoding="utf-8")
            (root / "src" / "use_cached.py").write_text(
                "from src.cached_mod import cached_fn\n\ndef go():\n    return cached_fn()\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(root), check=True, capture_output=True)

            # Staged deletion + git rm --cached (file stays on disk!)
            (root / "src" / "auth.py").write_text("def active_auth(t):\n    return bool(t)\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/auth.py"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "rm", "--cached", "src/cached_mod.py"], cwd=str(root), check=True, capture_output=True)

            out = analyze_impact(root=str(root), depth=1)
            self.assertIn("[import] src/api.py:2|", out)
            self.assertIn("[caller] src/api.py:9|", out)
            self.assertIn("[name-ref:unverified] src/api.py:6|", out)
            self.assertNotIn("[caller] src/api.py:6|", out)
            # git rm --cached must NOT self-rename and must NOT self-match on-disk file
            self.assertNotIn("`src/cached_mod.py` -> `src/cached_mod.py`", out)
            self.assertIn("`src/cached_mod.py` (deleted file)", out)
            self.assertIn("[caller] src/use_cached.py:4|", out)
            self.assertIn("[import] src/use_cached.py:1|", out)

    def test_analyze_impact_full_file_deletion_and_renames(self) -> None:
        """Full-file deletion (staged & unstaged), pure rename, and rename+deletion (staged & unstaged)."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "legacy_export.py").write_text(
                "def export_csv(rows):\n    return ','.join(rows)\n\n"
                "class CsvExporter:\n    def write_rows(self, rows):\n        return len(rows)\n",
                encoding="utf-8",
            )
            (root / "src" / "cli_app.py").write_text(
                "from src.legacy_export import export_csv, CsvExporter\n\n"
                "def run_export(rows):\n    exp = CsvExporter()\n    return export_csv(rows), exp.write_rows(rows)\n",
                encoding="utf-8",
            )
            (root / "src" / "math_ops.py").write_text(
                "def add_nums(a, b):\n    return a + b\n\ndef mul_nums(a, b):\n    return a * b\n",
                encoding="utf-8",
            )
            (root / "src" / "consumer.py").write_text(
                "from src.math_ops import add_nums\n\ndef use_math():\n    return add_nums(2, 3)\n",
                encoding="utf-8",
            )
            (root / "src" / "fmt_old.py").write_text(
                "def keep_fmt(s):\n    return s\n\ndef old_fmt(s):\n    return s.upper()\n",
                encoding="utf-8",
            )
            (root / "src" / "printer.py").write_text(
                "from src.fmt_old import old_fmt\n\ndef show(s):\n    return old_fmt(s)\n",
                encoding="utf-8",
            )
            (root / "src" / "ts_mod.ts").write_text(
                "export function computeRate(x: number) {\n  return x * 2;\n}\n",
                encoding="utf-8",
            )
            (root / "src" / "ts_use.ts").write_text(
                "import { computeRate } from './ts_mod';\n"
                "const cb = computeRate;\n"
                "export function runTs() { return computeRate(5); }\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(root), check=True, capture_output=True)

            # 1. Pure staged rename: kept symbols must NOT be falsely reported deleted; stale module import must be caught
            subprocess.run(["git", "mv", "src/math_ops.py", "src/num_ops.py"], cwd=str(root), check=True, capture_output=True)
            out_rename = analyze_impact(root=str(root), depth=1)
            self.assertIn("`src/math_ops.py` -> `src/num_ops.py` (renamed)", out_rename)
            self.assertNotIn("`add_nums` (def", out_rename)
            self.assertNotIn("`mul_nums` (def", out_rename)
            self.assertIn("[import] src/consumer.py:1|", out_rename)

            # 2. Full-file delete (unstaged) + unstaged rename with deleted symbol + TypeScript deleted function
            (root / "src" / "legacy_export.py").unlink()
            (root / "src" / "fmt_old.py").unlink()
            (root / "src" / "fmt_new.py").write_text("def keep_fmt(s):\n    return s\n", encoding="utf-8")
            (root / "src" / "ts_mod.ts").write_text("export function keepTs() { return 1; }\n", encoding="utf-8")

            out_all = analyze_impact(root=str(root), depth=1)
            # Unstaged full-file delete + constructor-inferred method call
            self.assertIn("`export_csv` (def, deleted file)", out_all)
            self.assertIn("`CsvExporter` (class, deleted file)", out_all)
            self.assertIn("`CsvExporter.write_rows` (method, deleted file)", out_all)
            self.assertIn("[caller] src/cli_app.py:4|", out_all)
            self.assertIn("[caller] src/cli_app.py:5|", out_all)
            # Unstaged rename + deleted symbol: keep_fmt NOT deleted, old_fmt IS deleted
            self.assertIn("`src/fmt_old.py` -> `src/fmt_new.py` (renamed)", out_all)
            self.assertNotIn("`keep_fmt` (def, removed", out_all)
            self.assertIn("`old_fmt` (def, removed in rename -> `src/fmt_new.py`)", out_all)
            self.assertIn("[caller] src/printer.py:4|", out_all)
            self.assertIn("[import] src/printer.py:1|", out_all)
            # Non-Python (TS) classification
            self.assertIn("[caller] src/ts_use.ts:3|", out_all)
            self.assertIn("[import] src/ts_use.ts:1|", out_all)
            self.assertIn("[name-ref:unverified] src/ts_use.ts:2|", out_all)

    def test_analyze_impact_cross_module_caller_not_falsely_labeled_caller(self) -> None:
        """Calls to a same-named symbol imported from another module (or unimported) stay [name-ref:unverified]."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "__init__.py").write_text("", encoding="utf-8")
            (root / "src" / "legacy.py").write_text(
                "def keep_legacy():\n    return 1\n\n"
                "def calc_tax(amount):\n    return amount * 0.1\n\n"
                "class InvoiceFormatter:\n    def render(self, x):\n        return str(x)\n",
                encoding="utf-8",
            )
            (root / "src" / "other.py").write_text(
                "def calc_tax(amount):\n    return amount * 0.2\n\n"
                "class InvoiceFormatter:\n    def render(self, x):\n        return f'other:{x}'\n",
                encoding="utf-8",
            )
            # Imports from `other` (NOT `legacy`) -> must NOT be labeled [caller] or [import]
            (root / "src" / "wrong_caller.py").write_text(
                "from src.other import calc_tax, InvoiceFormatter\n\n"
                "def run_other(fmt: InvoiceFormatter):\n"
                "    a = calc_tax(100)\n"
                "    return a, fmt.render('ok')\n",
                encoding="utf-8",
            )
            # Bare call with NO import from `legacy` -> must NOT be labeled [caller]
            (root / "src" / "unimported_caller.py").write_text(
                "def run_dynamic():\n    return calc_tax(50)\n",
                encoding="utf-8",
            )
            # True callers: direct import + module alias import
            (root / "src" / "true_caller.py").write_text(
                "from src.legacy import calc_tax\n\n"
                "def run_true():\n    return calc_tax(100)\n",
                encoding="utf-8",
            )
            (root / "src" / "alias_caller.py").write_text(
                "import src.legacy as leg\n\n"
                "def run_alias():\n    return leg.calc_tax(200)\n",
                encoding="utf-8",
            )
            # TypeScript cross-module check
            (root / "src" / "ts_legacy.ts").write_text(
                "export function computeRate(x: number) { return x * 2; }\n",
                encoding="utf-8",
            )
            (root / "src" / "ts_other_use.ts").write_text(
                "import { computeRate } from './ts_other';\n"
                "export function go() { return computeRate(5); }\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(root), check=True, capture_output=True)

            (root / "src" / "legacy.py").write_text("def keep_legacy():\n    return 1\n", encoding="utf-8")
            (root / "src" / "ts_legacy.ts").write_text("export function keepTs() { return 1; }\n", encoding="utf-8")
            out = analyze_impact(root=str(root), depth=1)

            # Wrong-module Python calls & imports must stay [name-ref:unverified]
            self.assertIn("[name-ref:unverified] src/wrong_caller.py:1|", out)
            self.assertNotIn("[import] src/wrong_caller.py:1|", out)
            self.assertIn("[name-ref:unverified] src/wrong_caller.py:4|", out)
            self.assertNotIn("[caller] src/wrong_caller.py:4|", out)
            self.assertIn("[name-ref:unverified] src/wrong_caller.py:5|", out)
            self.assertNotIn("[caller] src/wrong_caller.py:5|", out)
            # Unimported bare call must stay [name-ref:unverified]
            self.assertIn("[name-ref:unverified] src/unimported_caller.py:2|", out)
            self.assertNotIn("[caller] src/unimported_caller.py:2|", out)
            # True callers linked to src.legacy remain [caller] / [import]
            self.assertIn("[import] src/true_caller.py:1|", out)
            self.assertIn("[caller] src/true_caller.py:4|", out)
            self.assertIn("[caller] src/alias_caller.py:4|", out)
            # Wrong-module TS import & call must stay [name-ref:unverified]
            self.assertIn("[name-ref:unverified] src/ts_other_use.ts:1|", out)
            self.assertNotIn("[import] src/ts_other_use.ts:1|", out)
            self.assertIn("[name-ref:unverified] src/ts_other_use.ts:2|", out)
            self.assertNotIn("[caller] src/ts_other_use.ts:2|", out)

    def test_analyze_impact_false_rename_does_not_hide_deleted_symbol(self) -> None:
        """Deleting legacy.py and adding unrelated.py with a same-named function must not pair as rename or hide deletion."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "legacy.py").write_text(
                "def do_billing(order_id, amount):\n"
                "    tax = amount * 0.1\n"
                "    return {'order': order_id, 'total': amount + tax}\n",
                encoding="utf-8",
            )
            (root / "src" / "stub_legacy.py").write_text(
                "def send_alert(order):\n"
                "    charge_card(order)\n"
                "    return True\n",
                encoding="utf-8",
            )
            (root / "src" / "app.py").write_text(
                "from src.legacy import do_billing\n"
                "from src.stub_legacy import send_alert\n\n"
                "def checkout():\n"
                "    send_alert('A1')\n"
                "    return do_billing('A1', 100)\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(root), check=True, capture_output=True)

            # Delete legacy.py + stub_legacy.py and add unrelated files sharing only function names (and trivial `return True`)
            (root / "src" / "legacy.py").unlink()
            (root / "src" / "unrelated.py").write_text(
                "def do_billing(x):\n"
                "    return x * 999\n",
                encoding="utf-8",
            )
            (root / "src" / "stub_legacy.py").unlink()
            (root / "src" / "stub_unrelated.py").write_text(
                "def send_alert(invoice):\n"
                "    send_email(invoice)\n"
                "    return True\n",
                encoding="utf-8",
            )
            out = analyze_impact(root=str(root), depth=1)

            self.assertNotIn("`src/legacy.py` -> `src/unrelated.py` (renamed)", out)
            self.assertNotIn("`src/stub_legacy.py` -> `src/stub_unrelated.py` (renamed)", out)
            self.assertIn("`src/legacy.py` (deleted file)", out)
            self.assertIn("`do_billing` (def, deleted file)", out)
            self.assertIn("`send_alert` (def, deleted file)", out)
            self.assertIn("[import] src/app.py:1|", out)
            self.assertIn("[caller] src/app.py:6|", out)
            self.assertIn("[import] src/app.py:2|", out)
            self.assertIn("[caller] src/app.py:5|", out)

    def test_analyze_impact_local_shadowing_and_import_aliases_py_and_ts(self) -> None:
        """Local assignment/param shadowing must not label [caller]; aliased imports must report alias call sites."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir()
            (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
            (root / "pkg" / "legacy.py").write_text(
                "def keep_py():\n    return 1\n\n"
                "def calc_tax(amount=0):\n    return amount * 0.1\n",
                encoding="utf-8",
            )
            # Probe 1: Python local assignment shadows imported symbol
            (root / "pkg" / "local_shadow.py").write_text(
                "from .legacy import calc_tax\n\n"
                "def run():\n"
                "    calc_tax = lambda: 99\n"
                "    return calc_tax()\n\n"
                "def run_ok():\n"
                "    return calc_tax(10)\n",
                encoding="utf-8",
            )
            # Probe 2: Python aliased import (`as tax`), both true call and locally-shadowed alias
            (root / "pkg" / "py_alias.py").write_text(
                "from .legacy import calc_tax as tax\n\n"
                "def run_alias():\n"
                "    return tax(50)\n\n"
                "def run_shadowed_alias():\n"
                "    tax = lambda x: 0\n"
                "    return tax(50)\n",
                encoding="utf-8",
            )
            # Probe 3: TypeScript legacy + parameter/const/typed-arrow shadowing + aliased import
            (root / "pkg" / "ts_legacy.ts").write_text(
                "export function keepTs() { return 1; }\n"
                "export function calcTax(x: number = 0) { return x * 0.1; }\n",
                encoding="utf-8",
            )
            (root / "pkg" / "shadow.ts").write_text(
                "import { calcTax } from './ts_legacy';\n"
                "export function run(calcTax: () => number) { return calcTax(); }\n"
                "export function runConst() { const calcTax = () => 9; return calcTax(); }\n"
                "export const runArrow = (calcTax: () => number): number => calcTax();\n"
                "export function runReal() { return calcTax(42); }\n",
                encoding="utf-8",
            )
            (root / "pkg" / "ts_alias.ts").write_text(
                "import {\n"
                "  calcTax as tax,\n"
                "} from './ts_legacy';\n"
                "export function runAlias() { return tax(10); }\n"
                "export function runShadowedAlias(tax: () => number) { return tax(); }\n"
                "export function runDestructShadow({ tax }: { tax: () => number }) { return tax(); }\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(root), check=True, capture_output=True)

            (root / "pkg" / "legacy.py").write_text("def keep_py():\n    return 1\n", encoding="utf-8")
            (root / "pkg" / "ts_legacy.ts").write_text("export function keepTs() { return 1; }\n", encoding="utf-8")

            out = analyze_impact(root=str(root), depth=1)

            # Python local assignment shadowing -> must stay [name-ref:unverified], while unshadowed call stays [caller]
            self.assertIn("[import] pkg/local_shadow.py:1|", out)
            self.assertIn("[name-ref:unverified] pkg/local_shadow.py:5|", out)
            self.assertNotIn("[caller] pkg/local_shadow.py:5|", out)
            self.assertIn("[caller] pkg/local_shadow.py:8|", out)

            # Python aliased call (`tax(50)`) -> reported as [caller], while shadowed alias is NOT [caller]
            self.assertIn("[import] pkg/py_alias.py:1|", out)
            self.assertIn("[caller] pkg/py_alias.py:4|", out)
            self.assertNotIn("[caller] pkg/py_alias.py:8|", out)

            # TypeScript parameter / const / typed-arrow shadowing -> NOT [caller], while real call IS [caller]
            self.assertIn("[import] pkg/shadow.ts:1|", out)
            self.assertIn("[name-ref:unverified] pkg/shadow.ts:2|", out)
            self.assertNotIn("[caller] pkg/shadow.ts:2|", out)
            self.assertIn("[name-ref:unverified] pkg/shadow.ts:3|", out)
            self.assertNotIn("[caller] pkg/shadow.ts:3|", out)
            self.assertIn("[name-ref:unverified] pkg/shadow.ts:4|", out)
            self.assertNotIn("[caller] pkg/shadow.ts:4|", out)
            self.assertIn("[caller] pkg/shadow.ts:5|", out)

            # TypeScript aliased call (`tax(10)`) -> reported as [caller], while param/destructured shadowed alias is NOT [caller]
            self.assertIn("[import] pkg/ts_alias.ts:2|", out)
            self.assertIn("[caller] pkg/ts_alias.ts:4|", out)
            self.assertNotIn("[caller] pkg/ts_alias.ts:5|", out)
            self.assertNotIn("[caller] pkg/ts_alias.ts:6|", out)

    def test_analyze_impact_js_ts_var_hoisting_vs_block_scope_and_optional_call(self) -> None:
        """`var` inside an `if` block hoists across the enclosing function; `let`/`const` does not; `calcTax?.()` is [caller]."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir()
            (root / "pkg" / "ts_legacy.ts").write_text(
                "export function keepTs() { return 1; }\n"
                "export function calcTax(x: number = 0) { return x * 0.1; }\n",
                encoding="utf-8",
            )
            (root / "pkg" / "hoist.ts").write_text(
                "import { calcTax } from './ts_legacy';\n"
                "export function runVarHoist(flag: boolean) {\n"
                "  if (flag) { var calcTax = () => 99; }\n"
                "  return calcTax();\n"
                "}\n"
                "export function runLetBlock(flag: boolean) {\n"
                "  if (flag) { let calcTax = () => 99; }\n"
                "  return calcTax(10);\n"
                "}\n"
                "export function runConstBlock(flag: boolean) {\n"
                "  if (flag) { const calcTax = () => 99; }\n"
                "  return calcTax(20);\n"
                "}\n"
                "export function runNestedArrowVar() {\n"
                "  const inner = () => { var calcTax = () => 99; return calcTax(); };\n"
                "  return calcTax?.(30);\n"
                "}\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=str(root), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(root), check=True, capture_output=True)

            (root / "pkg" / "ts_legacy.ts").write_text("export function keepTs() { return 1; }\n", encoding="utf-8")
            out = analyze_impact(root=str(root), depth=1)

            self.assertIn("[import] pkg/hoist.ts:1|", out)
            # `var` in `if` block hoists to function scope -> call after block must stay [name-ref:unverified]
            self.assertIn("[name-ref:unverified] pkg/hoist.ts:4|", out)
            self.assertNotIn("[caller] pkg/hoist.ts:4|", out)
            # `let` and `const` stay block-scoped -> calls outside `if` block remain [caller]
            self.assertIn("[caller] pkg/hoist.ts:8|", out)
            self.assertIn("[caller] pkg/hoist.ts:12|", out)
            # `var` inside nested arrow does NOT escape to outer function; optional chaining `calcTax?.(30)` is [caller]
            self.assertIn("[name-ref:unverified] pkg/hoist.ts:15|", out)
            self.assertNotIn("[caller] pkg/hoist.ts:15|", out)
            self.assertIn("[caller] pkg/hoist.ts:16|", out)


if __name__ == "__main__":
    unittest.main()
