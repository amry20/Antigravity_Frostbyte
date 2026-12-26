"""Comprehensive tests for FrostByte standalone Codebase Memory (codegraph)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from frostbyte.codegraph import CodeGraph, default_codegraph_path
from frostbyte.codegraph_tools import (
    format_graph_status,
    manage_pins,
    pack_context,
    trace_symbol,
    verify_refs,
)
from frostbyte.composite_tools import read_slices
from frostbyte.config import Config
from frostbyte.mcp_server import handle_mcp_request


def _make_sample_repo(root: Path) -> None:
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "node_modules" / "pkg").mkdir(parents=True, exist_ok=True)
    (root / "ignored_dir").mkdir(parents=True, exist_ok=True)

    (root / ".fbignore").write_text("ignored_dir/\n", encoding="utf-8")
    (root / "ignored_dir" / "secret.py").write_text("def hidden_fn():\n    return 1\n", encoding="utf-8")
    (root / "node_modules" / "pkg" / "index.js").write_text("function vendorFn() { return 1; }\n", encoding="utf-8")

    (root / "src" / "core.py").write_text(
        "class Engine:\n"
        "    def compute(self, x, y, *, scale=1.0):\n"
        "        return helper_add(x, y) * scale\n\n"
        "def helper_add(a, b):\n"
        "    return a + b\n",
        encoding="utf-8",
    )
    (root / "src" / "service.py").write_text(
        "from src.core import Engine\n\n"
        "def run_pipeline(val):\n"
        "    eng = Engine()\n"
        "    return eng.compute(val, 2, scale=3.0)\n",
        encoding="utf-8",
    )
    (root / "src" / "dsp.c").write_text(
        '#include "dsp.h"\n'
        "int filter_sample(int raw) {\n"
        "    return raw * 2;\n"
        "}\n"
        "int process_frame(int x) {\n"
        "    return filter_sample(x);\n"
        "}\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_core.py").write_text(
        "from src.core import Engine, helper_add\n\n"
        "def test_engine_compute():\n"
        "    assert Engine().compute(1, 2) == 3.0\n\n"
        "def test_helper_add():\n"
        "    assert helper_add(2, 3) == 5\n",
        encoding="utf-8",
    )


class TestCodeGraph(unittest.TestCase):
    def test_index_delta_and_ignore_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            db_dir = Path(td) / "db"
            root.mkdir()
            _make_sample_repo(root)
            # Oversize & binary files must be skipped
            (root / "src" / "huge.py").write_text("x = 1\n" * 2000, encoding="utf-8")
            (root / "src" / "bin.c").write_bytes(b"\x00\x01\x02int fake() {}\n")

            cg = CodeGraph(root, db_path=default_codegraph_path(db_dir, root), max_file_bytes=4096)
            st1 = cg.refresh()
            self.assertEqual(st1.indexed_files, 4)
            self.assertEqual(st1.reparsed_files, 4)
            self.assertGreater(st1.total_symbols, 5)
            self.assertGreater(st1.total_edges, 3)
            self.assertGreater(st1.skipped_reasons.get("oversize", 0), 0)
            self.assertGreater(st1.skipped_reasons.get("binary", 0), 0)
            # Ignored dirs must not appear in symbols
            self.assertEqual(cg.search_symbols("hidden_fn"), [])
            self.assertEqual(cg.search_symbols("vendorFn"), [])

            # Second refresh with no changes -> 0 reparsed
            st2 = cg.refresh()
            self.assertEqual(st2.reparsed_files, 0)
            self.assertEqual(st2.removed_files, 0)

            # Modify 1 file -> only 1 reparsed
            time.sleep(0.02)
            core_p = root / "src" / "core.py"
            core_p.write_text(core_p.read_text(encoding="utf-8") + "\ndef added_later():\n    return 42\n", encoding="utf-8")
            st3 = cg.refresh()
            self.assertEqual(st3.reparsed_files, 1)
            self.assertTrue(any(m["name"] == "added_later" for m in cg.search_symbols("added_later")))

            # Delete 1 file -> 1 removed
            (root / "src" / "dsp.c").unlink()
            st4 = cg.refresh()
            self.assertEqual(st4.removed_files, 1)

    def test_live_staleness_guard_reparses_without_manual_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            db_dir = Path(td) / "db"
            root.mkdir()
            _make_sample_repo(root)
            cg = CodeGraph(root, db_path=default_codegraph_path(db_dir, root))
            cg.refresh()

            # Mutate core.py on disk (shift helper_add down by 5 lines) without calling refresh()
            time.sleep(0.02)
            core_p = root / "src" / "core.py"
            core_p.write_text("\n\n\n\n\n" + core_p.read_text(encoding="utf-8"), encoding="utf-8")

            hits = cg.search_symbols("helper_add")
            self.assertTrue(hits)
            self.assertGreaterEqual(hits[0]["start_line"], 10)

    def test_pack_trace_verify_and_pins(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            db_dir = Path(td) / "db"
            root.mkdir()
            _make_sample_repo(root)

            # Add pin
            pin_res = manage_pins(
                action="add",
                root=str(root),
                codegraph_dir=db_dir,
                target_path="src/core.py",
                target_symbol="Engine.compute",
                kind="invariant",
                note="Scale must remain positive float",
            )
            self.assertIn("fb_pin added", pin_res)

            # fb_pack
            packed = pack_context("compute", root=str(root), codegraph_dir=db_dir, max_bytes=4000)
            self.assertIn("Engine.compute", packed)
            self.assertIn("run_pipeline", packed)
            self.assertIn("helper_add", packed)
            self.assertIn("test_engine_compute", packed)
            self.assertIn("Scale must remain positive float", packed)
            self.assertIn("fb_read_slices", packed)

            # fb_trace
            traced = trace_symbol("helper_add", root=str(root), codegraph_dir=db_dir, direction="both", depth=2)
            self.assertIn("Engine.compute", traced)
            self.assertIn("run_pipeline", traced)
            self.assertIn("test_helper_add", traced)

            # C/C++ trace works too
            c_trace = trace_symbol("filter_sample", root=str(root), codegraph_dir=db_dir, direction="callers", depth=1)
            self.assertIn("process_frame", c_trace)

            # fb_verify_refs catches hallucinated paths, symbols, kwargs, and arity
            ver_fail = verify_refs(
                root=str(root),
                codegraph_dir=db_dir,
                paths=["src/core.py", "src/does_not_exist.py"],
                symbols=["Engine.compute", "Engine.halu_method"],
                calls=[
                    {"symbol": "Engine.compute", "kwargs": ["scale", "bogus_kw"], "positional_count": 2},
                    {"symbol": "helper_add", "positional_count": 5},
                ],
            )
            self.assertIn("FAIL", ver_fail)
            self.assertIn("MISSING_PATH", ver_fail)
            self.assertIn("MISSING_SYMBOL", ver_fail)
            self.assertIn("CALL_BAD_KWARGS", ver_fail)
            self.assertIn("CALL_TOO_MANY_ARGS", ver_fail)

            ver_ok = verify_refs(
                root=str(root),
                codegraph_dir=db_dir,
                paths=["src/core.py"],
                symbols=["Engine.compute", "helper_add"],
                calls=[{"symbol": "Engine.compute", "kwargs": ["scale"], "positional_count": 2}],
            )
            self.assertIn("PASS", ver_ok)

            # read_slices automatically surfaces pins
            sliced = read_slices(
                [{"path": "src/core.py", "symbol": "Engine.compute"}],
                root=root,
                codegraph_dir=db_dir,
            )
            self.assertIn("FrostByte Pins", sliced)
            self.assertIn("Scale must remain positive float", sliced)

            # List & remove pin
            listed = manage_pins(action="list", root=str(root), codegraph_dir=db_dir)
            self.assertIn("Scale must remain positive float", listed)
            removed = manage_pins(action="remove", root=str(root), codegraph_dir=db_dir, pin_id=1)
            self.assertIn("removed #1", removed)

    def test_mcp_and_cli_integration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            data_dir = Path(td) / "fb_data"
            root.mkdir()
            _make_sample_repo(root)
            cfg = Config(data_dir=data_dir)

            # tools/list includes all 5 codegraph tools
            list_resp = handle_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, cfg)
            tool_names = {t["name"] for t in list_resp["result"]["tools"]}
            for expected in ("fb_graph_status", "fb_pack", "fb_trace", "fb_verify_refs", "fb_pin"):
                self.assertIn(expected, tool_names)

            # Call fb_graph_status(refresh=True)
            st_resp = handle_mcp_request(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "fb_graph_status", "arguments": {"root": str(root), "refresh": True}},
                },
                cfg,
            )
            self.assertFalse(st_resp["result"].get("isError"))
            self.assertIn("files=4", st_resp["result"]["content"][0]["text"])

            # Call fb_pack
            pk_resp = handle_mcp_request(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "fb_pack", "arguments": {"query": "run_pipeline", "root": str(root)}},
                },
                cfg,
            )
            self.assertIn("run_pipeline", pk_resp["result"]["content"][0]["text"])

            # CLI `frostbyte graph index` and `frostbyte graph pack`
            env = {**os.environ, "FROSTBYTE_DATA_DIR": str(data_dir)}
            p1 = subprocess.run(
                [sys.executable, "-m", "frostbyte.cli", "graph", "index", "--root", str(root)],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            self.assertIn("files=4", p1.stdout)

            p2 = subprocess.run(
                [sys.executable, "-m", "frostbyte.cli", "graph", "verify", "--root", str(root), "--symbols", "Engine.compute"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            self.assertIn("PASS", p2.stdout)

            p3 = subprocess.run(
                [sys.executable, "-m", "frostbyte.cli", "graph", "index", "--root", str(root), "--force", "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )
            self.assertEqual(p3.returncode, 0, p3.stderr)
            payload = json.loads(p3.stdout)
            self.assertTrue(payload["indexed"])
            self.assertEqual(payload["files_reparsed"], 4)
            self.assertEqual(payload["files_removed"], 0)
            self.assertIn("elapsed_ms", payload)
            self.assertIn("pins_list", payload)

    def test_pin_auto_inject_line_range_method_oversized_and_delete_alias(self) -> None:
        from frostbyte.composite_tools import read_slices

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            cg_dir = Path(td) / "cg"
            _make_sample_repo(root)
            # Make core.py larger than max_bytes to ensure pins are never truncated off
            core_p = root / "src" / "core.py"
            core_p.write_text(core_p.read_text(encoding="utf-8") + ("\n# pad " + "x" * 120) * 30, encoding="utf-8")

            format_graph_status(root=str(root), codegraph_dir=cg_dir, force=True)
            added = manage_pins(
                action="add",
                root=str(root),
                codegraph_dir=cg_dir,
                target_path="src/core.py",
                target_symbol="Engine",
                kind="invariant",
                note="NEVER mutate Engine state",
            )
            self.assertIn("added #1", added)

            # 1. Line range read (no symbol) must still surface class pin in that file
            s_range = read_slices(
                [{"path": "src/core.py", "start_line": 1, "end_line": 6}],
                root=root,
                codegraph_dir=cg_dir,
            )
            self.assertIn("NEVER mutate Engine state", s_range)

            # 2. Nested method read (Engine.compute) must inherit parent class pin (Engine)
            s_method = read_slices(
                [{"path": "src/core.py", "symbol": "Engine.compute"}],
                root=root,
                codegraph_dir=cg_dir,
            )
            self.assertIn("NEVER mutate Engine state", s_method)

            # 3. Oversized slice capped at small max_bytes must still keep pin at the top
            s_capped = read_slices(
                [{"path": "src/core.py", "start_line": 1, "end_line": 40}],
                root=root,
                max_bytes=800,
                codegraph_dir=cg_dir,
            )
            self.assertIn("NEVER mutate Engine state", s_capped)

            # 4. Unknown action errors cleanly; action="delete" works as alias for "remove"
            bad = manage_pins(action="bogus", root=str(root), codegraph_dir=cg_dir)
            self.assertIn("[fb_pin error]", bad)
            deleted = manage_pins(action="delete", root=str(root), codegraph_dir=cg_dir, pin_id=1)
            self.assertIn("removed #1", deleted)
            listed = manage_pins(action="list", root=str(root), codegraph_dir=cg_dir)
            self.assertIn("No pins recorded", listed)

    def test_verify_refs_advanced_arity_kwonly_posonly_staleness_and_ambiguity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            db_dir = Path(td) / "db"
            (root / "src").mkdir(parents=True)
            (root / "src" / "a.py").write_text(
                "def strict_fn(a, /, b, *, req_kw, opt_kw=1):\n"
                "    return a + b + req_kw + opt_kw\n\n"
                "def flex_fn(*args, **kwargs):\n"
                "    return args, kwargs\n\n"
                "def dup_fn(x):\n"
                "    return x\n",
                encoding="utf-8",
            )
            (root / "src" / "b.py").write_text(
                "def dup_fn(x, y):\n"
                "    return x + y\n",
                encoding="utf-8",
            )
            format_graph_status(root=str(root), codegraph_dir=db_dir, force=True)

            # 1. Catch too few positional args, missing required kwonly, and posonly passed as kwarg
            res_fail = verify_refs(
                root=str(root),
                codegraph_dir=db_dir,
                calls=[
                    {"symbol": "strict_fn", "positional_count": 1, "kwargs": ["a"]},
                ],
            )
            self.assertIn("FAIL", res_fail)
            self.assertIn("CALL_BAD_KWARGS", res_fail)
            self.assertIn("CALL_TOO_FEW_ARGS", res_fail)
            self.assertIn("CALL_MISSING_KWONLY", res_fail)

            # 2. Valid call to strict_fn, flex_fn (*args/**kwargs), and ambiguous dup_fn(2 args -> matches b.py)
            res_ok = verify_refs(
                root=str(root),
                codegraph_dir=db_dir,
                calls=[
                    {"symbol": "strict_fn", "positional_count": 2, "kwargs": ["req_kw"]},
                    {"symbol": "flex_fn", "positional_count": 5, "kwargs": ["anything"]},
                    {"symbol": "dup_fn", "positional_count": 2},
                ],
            )
            self.assertIn("PASS", res_ok)
            self.assertIn("[ambiguous:2]", res_ok)

            # 3. Live staleness: add a brand new function to a.py without calling refresh(), then verify it
            p_a = root / "src" / "a.py"
            p_a.write_text(
                p_a.read_text(encoding="utf-8") + "\ndef brand_new_fn(z):\n    return z\n",
                encoding="utf-8",
            )
            res_fresh = verify_refs(
                root=str(root),
                codegraph_dir=db_dir,
                paths=["src/a.py"],
                symbols=["brand_new_fn"],
            )
            self.assertIn("PASS", res_fresh)

    def test_p3_arch_unused_pin_export_import_and_cli_dash_note(self) -> None:
        from frostbyte.codegraph_tools import arch_summary, find_unused_symbols

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            data_dir = Path(td) / "fb_data"
            root.mkdir()
            _make_sample_repo(root)
            (root / "src" / "orphan.py").write_text(
                "def never_called_anywhere(x):\n    return x * 2\n",
                encoding="utf-8",
            )
            cfg = Config(data_dir=data_dir)
            format_graph_status(root=str(root), codegraph_dir=cfg.codegraph_dir, force=True)

            # Unused symbol detection
            unused = find_unused_symbols(root=str(root), codegraph_dir=cfg.codegraph_dir)
            self.assertIn("never_called_anywhere", unused)

            # Architecture summary via MCP mode=arch
            arch_resp = handle_mcp_request(
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {"name": "fb_graph_status", "arguments": {"root": str(root), "mode": "arch"}},
                },
                cfg,
            )
            self.assertFalse(arch_resp["result"].get("isError"))
            self.assertIn("[fb_arch", arch_resp["result"]["content"][0]["text"])
            self.assertIn("src/", arch_resp["result"]["content"][0]["text"])

            # CLI --pin-note with leading '-' must succeed
            env = dict(os.environ)
            env["FROSTBYTE_DATA_DIR"] = str(data_dir)
            p_add = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "frostbyte.cli",
                    "graph",
                    "pin",
                    "--root",
                    str(root),
                    "--pin-action",
                    "add",
                    "--pin-path",
                    "src/core.py",
                    "--pin-note=--never-use-sync-io",
                    "--json",
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
                check=False,
            )
            self.assertEqual(p_add.returncode, 0, p_add.stderr)
            add_payload = json.loads(p_add.stdout)
            self.assertTrue(add_payload["ok"])
            self.assertEqual(add_payload["pins"][0]["note"], "--never-use-sync-io")

            # Export pins -> clear -> import pins round-trip
            exp = manage_pins(action="export", root=str(root), codegraph_dir=cfg.codegraph_dir)
            self.assertIn("exported", exp)
            self.assertTrue((root / ".frostbyte" / "pins.json").exists())
            manage_pins(action="delete", root=str(root), codegraph_dir=cfg.codegraph_dir, pin_id=1)
            self.assertIn("No pins", manage_pins(action="list", root=str(root), codegraph_dir=cfg.codegraph_dir))
            imp = manage_pins(action="import", root=str(root), codegraph_dir=cfg.codegraph_dir)
            self.assertIn("added=1", imp)
            # Re-importing same file skips duplicates
            imp2 = manage_pins(action="import", root=str(root), codegraph_dir=cfg.codegraph_dir)
            self.assertIn("added=0 skipped=1", imp2)


if __name__ == "__main__":
    unittest.main()
