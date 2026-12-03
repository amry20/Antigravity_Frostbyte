"""Tests for frostbyte refs, symbol_editor, and drift-checked repo_map."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import tests._path  # noqa: F401
from frostbyte.refs import find_references
from frostbyte.repo_map import build_repo_map, check_repo_map, default_map_path
from frostbyte.symbol_editor import edit_symbol


class TestRefsEditAndMap(unittest.TestCase):
    def test_find_references_tags_defs_first_and_skips_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / ".git").mkdir()
            (root / "__pycache__").mkdir()
            (root / "src" / "core.py").write_text(
                "def compute(x: int) -> int:\n    return x + 1\n",
                encoding="utf-8",
            )
            (root / "src" / "caller.py").write_text(
                "from core import compute\nval = compute(10)\nother = compute(20)\n",
                encoding="utf-8",
            )
            # Ignored directories and binary files should never appear
            (root / ".git" / "ignored.py").write_text("compute()\n", encoding="utf-8")
            (root / "__pycache__" / "cache.py").write_text("compute()\n", encoding="utf-8")
            (root / "blob.bin").write_bytes(b"\x00compute\x00")

            code, out, raw_b, out_b, count = find_references(
                "compute",
                root,
                limit=2,
                index_dir=root / ".idx",
            )
            self.assertEqual(code, 0)
            self.assertEqual(count, 4)
            self.assertGreater(raw_b, 0)
            self.assertGreater(out_b, 0)
            lines = out.splitlines()
            self.assertTrue(lines[1].startswith("[def] src/core.py:1|"))
            self.assertIn("more matches omitted", out)
            self.assertNotIn(".git", out)
            self.assertNotIn("__pycache__", out)
            self.assertNotIn("blob.bin", out)

    def test_edit_symbol_scoped_full_crlf_and_syntax_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            idx_dir = tmp_path / "idx"
            py_file = tmp_path / "svc.py"
            raw = (
                "class Calc:\r\n"
                "    def add(self, a: int, b: int) -> int:\r\n"
                "        return a + b\r\n"
                "\r\n"
                "    def mul(self, a: int, b: int) -> int:\r\n"
                "        return a * b\r\n"
            ).encode("utf-8")
            py_file.write_bytes(raw)

            # Scoped target/replacement inside Calc.add preserves CRLF
            c1, o1, _, _ = edit_symbol(
                py_file,
                "Calc.add",
                target="return a + b",
                replacement="return a + b + 0",
                index_dir=idx_dir,
            )
            self.assertEqual(c1, 0, o1)
            self.assertIn("Calc.py" if False else "svc.py::Calc.add", o1)
            new_bytes = py_file.read_bytes()
            self.assertIn(b"\r\n", new_bytes)
            self.assertIn(b"return a + b + 0\r\n", new_bytes)

            # Dry-run shows diff and does not mutate file
            c_dry, o_dry, _, _ = edit_symbol(
                py_file,
                "Calc.mul",
                content="    def mul(self, a: int, b: int) -> int:\n        return (a * b)",
                dry_run=True,
                index_dir=idx_dir,
            )
            self.assertEqual(c_dry, 0, o_dry)
            self.assertIn("(dry-run)", o_dry)
            self.assertIn("-        return a * b", o_dry)
            self.assertNotIn(b"(a * b)", py_file.read_bytes())

            # Syntax error guard leaves file untouched
            before = py_file.read_bytes()
            c_bad, o_bad, _, _ = edit_symbol(
                py_file,
                "Calc.mul",
                content="    def mul(self, a: int, b: int) -> int:\n        return (",
                index_dir=idx_dir,
            )
            self.assertEqual(c_bad, 1)
            self.assertIn("syntax error", o_bad)
            self.assertEqual(py_file.read_bytes(), before)

    def test_repo_map_build_check_and_drift_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            (root / "a.py").write_text("class Alpha:\n    def run(self):\n        return 1\n", encoding="utf-8")
            (root / "b.py").write_text("def beta():\n    return 2\n", encoding="utf-8")
            map_path = default_map_path(Path(tmp) / "maps", root)
            idx_dir = Path(tmp) / "idx"

            # Before first build, check reports missing
            c_miss, o_miss, rep_miss = check_repo_map(root, map_path=map_path)
            self.assertEqual(c_miss, 1)
            self.assertEqual(rep_miss.status, "missing")
            self.assertIn("missing snapshot", o_miss)

            # Build initial map (cache=miss)
            c1, o1, _, _, status1 = build_repo_map(root, map_path=map_path, index_dir=idx_dir)
            self.assertEqual(c1, 0)
            self.assertEqual(status1, "miss")
            self.assertIn("a.py (3L): Alpha(1m)", o1)
            self.assertIn("b.py (2L): beta", o1)

            # Fresh check -> exit 0
            c_fresh, o_fresh, rep_fresh = check_repo_map(root, map_path=map_path)
            self.assertEqual(c_fresh, 0, o_fresh)
            self.assertEqual(rep_fresh.status, "fresh")

            # Warm build -> cache=hit
            c2, _, _, _, status2 = build_repo_map(root, map_path=map_path, index_dir=idx_dir)
            self.assertEqual(c2, 0)
            self.assertEqual(status2, "hit")

            # Introduce drift: modify a.py, add c.py, delete b.py
            (root / "a.py").write_text("class Alpha:\n    def run(self):\n        return 99\n    def stop(self):\n        pass\n", encoding="utf-8")
            (root / "c.py").write_text("def gamma():\n    pass\n", encoding="utf-8")
            (root / "b.py").unlink()

            c_drift, o_drift, rep_drift = check_repo_map(root, map_path=map_path)
            self.assertEqual(c_drift, 1)
            self.assertEqual(rep_drift.status, "drifted")
            self.assertEqual(rep_drift.added, ("c.py",))
            self.assertEqual(rep_drift.modified, ("a.py",))
            self.assertEqual(rep_drift.deleted, ("b.py",))
            self.assertIn("+ added: c.py", o_drift)
            self.assertIn("~ modified: a.py", o_drift)
            self.assertIn("- deleted: b.py", o_drift)

            # Incremental rebuild -> partial cache, drifted=2 (a.py modified + c.py added + b.py deleted = 3)
            c3, o3, _, _, status3 = build_repo_map(root, map_path=map_path, index_dir=idx_dir, query="gamma")
            self.assertEqual(c3, 0)
            self.assertEqual(status3, "partial")
            self.assertIn("drifted=3", o3)
            self.assertIn("c.py (2L): gamma", o3)
            self.assertNotIn("a.py", o3)


if __name__ == "__main__":
    unittest.main()
