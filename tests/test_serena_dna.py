"""Tests for the 5 Serena DNA upgrades (v1.6.0)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from frostbyte.composite_tools import apply_edits, batch_search, read_slices
from frostbyte.config import Config
from frostbyte.edit_guards import default_read_tracker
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
                default_read_tracker.record_raw(fp, 1, 1)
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
            # Gate #4 NAVIGATION ONLY banner must be emitted for symbol + include_body=False
            self.assertIn("NAVIGATION ONLY", py_preview)


class TestSerenaDNADoubleCheckRegressions(unittest.TestCase):
    def test_slash_name_path_in_auto_locate_and_refs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "engine.py").write_text(
                "class Pipeline:\n"
                "    def execute(self, n: int) -> int:\n"
                "        return n * 3\n",
                encoding="utf-8",
            )
            (root / "caller.py").write_text(
                "from engine import Pipeline\n"
                "def go(p: Pipeline) -> int:\n"
                "    return p.execute(5)\n",
                encoding="utf-8",
            )
            # Auto-locate symbol without explicit path using Serena slash syntax
            located = read_slices([{"symbol": "Pipeline/execute"}], root=root)
            self.assertIn("return n * 3", located)
            self.assertNotIn("not found in workspace", located)

            # fb_refs accepts Serena slash name_path
            rc, out, _, _, cnt = find_references("Pipeline/execute", root, code_only=True)
            self.assertEqual(rc, 0)
            self.assertGreaterEqual(cnt, 2)
            self.assertIn("[def] engine.py:2|", out)
            self.assertIn("[ref] caller.py:3|[in go] return p.execute(5)", out)

    def test_tail_condenser_dedup_keys_distinguish_serena_params_and_batch_replace(self) -> None:
        from frostbyte.mitm_summarizer import _TailReadDedupState
        from frostbyte.tail_condenser import (
            _extract_slice_request_items,
            _is_batch_replace_write,
            _is_dry_run_edit,
            _is_mode_tagged_rng,
        )

        # Contract preview (include_body=False) must NOT collide with full symbol body
        preview_items = _extract_slice_request_items(
            {"requests": [{"path": "calc.py", "symbol": "Calc", "include_body": False, "include_info": True}]}
        )
        full_items = _extract_slice_request_items({"requests": [{"path": "calc.py", "symbol": "Calc"}]})
        self.assertNotEqual(preview_items[0][2], full_items[0][2])
        self.assertTrue(_is_mode_tagged_rng(preview_items[0][2]))

        # Outline depth=0 must NOT collide with full outline or depth=1
        d0 = _extract_slice_request_items({"requests": [{"path": "calc.py", "outline": True, "depth": 0}]})
        d1 = _extract_slice_request_items({"requests": [{"path": "calc.py", "outline": True, "depth": 1}]})
        dall = _extract_slice_request_items({"requests": [{"path": "calc.py", "outline": True}]})
        self.assertEqual(len({d0[0][2], d1[0][2], dall[0][2]}), 3)

        # Nested batch_replace.dry_run must be recognized as dry-run (not a write)
        self.assertTrue(_is_dry_run_edit({"batch_replace": {"needle": "a", "repl": "b", "dry_run": True}}))
        self.assertFalse(_is_batch_replace_write({"batch_replace": {"needle": "a", "repl": "b", "dry_run": True}}))
        self.assertTrue(_is_batch_replace_write({"batch_replace": {"needle": "a", "repl": "b"}}))

        # invalidate_all clears cached reads after batch_replace
        st = _TailReadDedupState()
        st.seen_full["calc.py"] = (0, 0)
        st.seen_rng[("calc.py", "1:10")] = (0, 0)
        st.invalidate_all()
        self.assertEqual(st.seen_full, {})
        self.assertEqual(st.seen_rng, {})

    def test_replace_in_files_safety_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Non-UTF-8 file must be skipped, never corrupted with U+FFFD
            latin1_fp = root / "legacy.txt"
            latin1_bytes = b"caf\xe9 old_tok\n"
            latin1_fp.write_bytes(latin1_bytes)
            utf8_fp = root / "ok.py"
            utf8_fp.write_text("x = 'old_tok'\n", encoding="utf-8")

            res = replace_in_files("old_tok", "new_tok", root=root)
            self.assertIsNone(res.get("error"))
            self.assertEqual(res["files"], ["ok.py"])
            self.assertEqual(latin1_fp.read_bytes(), latin1_bytes)
            self.assertEqual(utf8_fp.read_text(encoding="utf-8"), "x = 'new_tok'\n")

            # Negative expected_count must be rejected consistently
            neg = replace_in_files("new_tok", "x", root=root, expected_count=-1)
            self.assertIn("expected_count must be >= 0", str(neg.get("error")))

            # max_files cap reports truncated_files=True and aborts expected_count
            for i in range(4):
                (root / f"m{i}.py").write_text("k = 'needle_cap'\n", encoding="utf-8")
            capped = replace_in_files("needle_cap", "repl_cap", root=root, max_files=2, expected_count=2)
            self.assertTrue(capped.get("truncated_files"))
            self.assertIn("scan truncated at max_files=2", str(capped.get("error")))
            # Preview respects tight max_bytes cap even with many files
            dry_cap = replace_in_files("needle_cap", "repl_cap", root=root, dry_run=True, max_bytes=260)
            self.assertIsNone(dry_cap.get("error"))
            self.assertLessEqual(len(dry_cap["preview"].encode("utf-8")), 300)

            # Multiline regex preview renders single-line per occurrence and preserves CRLF on Windows
            ml_fp = root / "ml.py"
            ml_fp.write_bytes(b"a = 1\r\nb = 2\r\n")
            ml_dry = replace_in_files(r"a = 1\nb = 2", "a = 10\nb = 20", mode="regex", root=root, dry_run=True)
            self.assertIsNone(ml_dry.get("error"))
            self.assertEqual(ml_dry["total_occurrences"], 1)
            self.assertEqual(len(ml_dry["preview"].splitlines()), 2)
            ml_apply = replace_in_files(r"a = 1\nb = 2", "a = 10\nb = 20", mode="regex", root=root)
            self.assertIsNone(ml_apply.get("error"))
            self.assertEqual(ml_fp.read_bytes(), b"a = 10\r\nb = 20\r\n")


if __name__ == "__main__":
    unittest.main()


def test_batch_partial_write_rolls_back_and_keeps_unseen_lines_untrusted(tmp_path, monkeypatch):
    from frostbyte.edit_guards import ReadTracker

    a, b = tmp_path / "a.py", tmp_path / "b.py"
    a.write_bytes(b'x = "old"\r\n')
    b.write_bytes(b'y = "old"\n')
    tracker = ReadTracker()
    opts = dict(root=tmp_path, require_raw_read=True, read_tracker=tracker, max_bytes=31)
    assert replace_in_files("old", "new", **opts)["applied"] == 0
    assert len(replace_in_files("old", "new", dry_run=True, **opts)["preview"].encode()) <= 31
    tracker.record_raw(a, 1, 1)
    tracker.record_raw(b, 1, 1)
    write_bytes = Path.write_bytes

    def fail_short(staging, data):
        if staging.name.startswith(".fb-edit-") and data == b'y = "new"\n':
            write_bytes(staging, data[:2])
            raise OSError("short write during second staging")
        return write_bytes(staging, data)

    monkeypatch.setattr(Path, "write_bytes", fail_short)
    result = replace_in_files("old", "new", **opts)
    assert result["applied"] == 0 and "rollback: complete" in result["error"]
    assert a.read_bytes() == b'x = "old"\r\n' and b.read_bytes() == b'y = "old"\n'
    assert not list(tmp_path.glob(".fb-edit-*"))


def test_edited_ranges_allow_followup_without_promoting_unread_lines(tmp_path):
    from frostbyte.composite_tools import apply_edits
    from frostbyte.edit_guards import ReadTracker

    fp = tmp_path / "mod.py"
    fp.write_text("line1 = 1\nline2 = 2\nline3 = 3\n", encoding="utf-8")
    rt = ReadTracker()
    rt.record_raw(fp, 1, 1)

    r1 = apply_edits(
        [{"path": "mod.py", "target": "line1 = 1", "replacement": "line1 = 10"}],
        root=tmp_path,
        require_raw_read=True,
        read_tracker=rt,
    )
    assert r1["applied"] == 1 and not r1.get("error")

    # Follow-up edit on the exact line we just edited succeeds without a wasted re-read
    r2 = apply_edits(
        [{"path": "mod.py", "target": "line1 = 10", "replacement": "line1 = 20"}],
        root=tmp_path,
        require_raw_read=True,
        read_tracker=rt,
    )
    assert r2["applied"] == 1 and not r2.get("error")

    # Unseen line 3 remains strictly guarded by Gate #1
    r3 = apply_edits(
        [{"path": "mod.py", "target": "line3 = 3", "replacement": "line3 = 30"}],
        root=tmp_path,
        require_raw_read=True,
        read_tracker=rt,
    )
    assert r3["applied"] == 0 and "Read-before-edit gate" in str(r3.get("error"))

    # Newly created file via create_if_missing can be edited immediately without re-read
    r4 = apply_edits(
        [{"path": "new_mod.py", "replacement": "val = 1\n", "create_if_missing": True}],
        root=tmp_path,
        require_raw_read=True,
        read_tracker=rt,
    )
    assert r4["applied"] == 1 and not r4.get("error")
    r5 = apply_edits(
        [{"path": "new_mod.py", "target": "val = 1", "replacement": "val = 2"}],
        root=tmp_path,
        require_raw_read=True,
        read_tracker=rt,
    )
    assert r5["applied"] == 1 and not r5.get("error")


def test_read_tracker_line_shift_and_verify_rollback_keep_unseen_lines_blocked(tmp_path):
    from frostbyte.composite_tools import apply_edits
    from frostbyte.edit_guards import ReadTracker

    fp = tmp_path / "shifted.py"
    fp.write_text("\n".join(f"v{i} = {i}" for i in range(1, 11)) + "\n", encoding="utf-8")
    rt = ReadTracker()
    # Read lines 1-2 and 8-10; leave lines 3-7 unseen
    rt.record_raw(fp, 1, 2)
    rt.record_raw(fp, 8, 10)

    # Insert 3 extra lines at line 2 (shifts lines below downward)
    r_ins = apply_edits(
        [{"path": "shifted.py", "target": "v2 = 2", "replacement": "v2 = 20\na = 1\nb = 2\nc = 3"}],
        root=tmp_path,
        require_raw_read=True,
        read_tracker=rt,
    )
    assert r_ins["applied"] == 1 and not r_ins.get("error")

    # Previously unseen line v5 AND a stale pre-shift line-range edit (L9 now points to unseen v6) must stay blocked
    for bad_edit in (
        {"path": "shifted.py", "target": "v5 = 5", "replacement": "v5 = 50"},
        {"path": "shifted.py", "start_line": 9, "end_line": 9, "replacement": "v6 = 60"},
    ):
        r_blk = apply_edits(
            [bad_edit],
            root=tmp_path,
            require_raw_read=True,
            read_tracker=rt,
        )
        assert r_blk["applied"] == 0 and "Read-before-edit gate" in str(r_blk.get("error"))

    # Previously read line v9 (shifted from L9 -> L12) succeeds via exact target without a redundant re-read turn
    r_ok = apply_edits(
        [{"path": "shifted.py", "target": "v9 = 9", "replacement": "v9 = 90"}],
        root=tmp_path,
        require_raw_read=True,
        read_tracker=rt,
    )
    assert r_ok["applied"] == 1 and not r_ok.get("error")

    # Failed verify with rollback must NOT promote unseen lines
    r_rb = apply_edits(
        [{"path": "shifted.py", "target": "v2 = 20", "replacement": "v2 = 99"}],
        root=tmp_path,
        require_raw_read=True,
        read_tracker=rt,
        verify="python -c \"import sys; sys.exit(1)\"",
        rollback_on_verify_fail=True,
    )
    assert r_rb.get("rolled_back") is True
    r_after_rb = apply_edits(
        [{"path": "shifted.py", "target": "v6 = 6", "replacement": "v6 = 60"}],
        root=tmp_path,
        require_raw_read=True,
        read_tracker=rt,
    )
    assert r_after_rb["applied"] == 0 and "Read-before-edit gate" in str(r_after_rb.get("error"))
