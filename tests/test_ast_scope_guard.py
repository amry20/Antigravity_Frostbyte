"""Regression tests for Gate #6 (AST/Symtable scope & control-flow integrity guard)
and prompt_improve false-positive guard fixes."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from frostbyte.ast_scope_guard import (
    check_python_file_integrity,
    check_python_scope_and_control_flow,
)
from frostbyte.composite_tools import apply_edits
from frostbyte.config import Config
from frostbyte.hook import handle_post_tool_use
from frostbyte.prompt_improve import _detect_open_audit_domain, improve_prompt
from frostbyte.serena_tools import replace_in_files


class TestAstScopeGuard(unittest.TestCase):
    def test_blocks_clipped_assignment_undefined_name_via_line_range(self) -> None:
        """Exact reproduction of 4712ca2 dashboard.py bug (mcm undefined)."""
        orig = (
            "def handle(body):\n"
            "    if 'prompt_improve_mode' in body:\n"
            "        return 'ok'\n"
            "    if 'model_condense_mode' in body:\n"
            "        mcm = body['model_condense_mode']\n"
            "        if not isinstance(mcm, str):\n"
            "            return 'bad'\n"
            "    return 'done'\n"
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fp = root / "dashboard.py"
            fp.write_text(orig, encoding="utf-8")

            # Simulate blind start_line/end_line edit that accidentally clips lines 4-5
            res = apply_edits(
                [
                    {
                        "path": "dashboard.py",
                        "start_line": 4,
                        "end_line": 5,
                        "replacement": (
                            "    if 'prompt_improve_model' in body:\n"
                            "        pm = body['prompt_improve_model']\n"
                            "        if not pm:\n"
                            "            return 'bad'\n"
                        ),
                    }
                ],
                root=root,
            )
            self.assertEqual(res["applied"], 0)
            self.assertIn("Gate #6 (undefined name): 'mcm'", res["error"])
            self.assertEqual(fp.read_text(encoding="utf-8"), orig)

    def test_blocks_clipped_except_var_undefined_name(self) -> None:
        """Exact reproduction of 4712ca2 mitm_pipeline.py bug (_code undefined)."""
        orig = (
            "def invoke(fn):\n"
            "    errs = []\n"
            "    try:\n"
            "        return fn()\n"
            "    except ValueError as he:\n"
            "        _code = getattr(he, 'code', 0)\n"
            "        errs.append(_code)\n"
            "        raise\n"
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fp = root / "pipe.py"
            fp.write_text(orig, encoding="utf-8")

            res = apply_edits(
                [
                    {
                        "path": "pipe.py",
                        "target": "        _code = getattr(he, 'code', 0)\n",
                        "replacement": "",
                    }
                ],
                root=root,
            )
            self.assertEqual(res["applied"], 0)
            self.assertIn("Gate #6 (undefined name): '_code'", res["error"])
            self.assertEqual(fp.read_text(encoding="utf-8"), orig)

    def test_blocks_clipped_if_header_causing_unreachable_code(self) -> None:
        """Exact reproduction of 4712ca2 dashboard.py bug (deleted `if path == '/api/epoch-memory':`)."""
        orig = (
            "def do_GET(path):\n"
            "    if path == '/api/log':\n"
            "        x = 1\n"
            "        return x\n"
            "    if path == '/api/epoch-memory':\n"
            "        from os import getcwd\n"
            "        return getcwd()\n"
            "    return None\n"
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fp = root / "dashboard.py"
            fp.write_text(orig, encoding="utf-8")

            res = apply_edits(
                [
                    {
                        "path": "dashboard.py",
                        "target": "    if path == '/api/epoch-memory':\n",
                        "replacement": "",
                    }
                ],
                root=root,
            )
            self.assertEqual(res["applied"], 0)
            self.assertIn("Gate #6 (unreachable code)", res["error"])
            self.assertIn("return", res["error"])
            self.assertEqual(fp.read_text(encoding="utf-8"), orig)

    def test_blocks_duplicate_dict_key_but_allows_legacy_debt(self) -> None:
        orig = (
            "def legacy_bad():\n"
            "    return legacy_undefined_var\n"
            "\n"
            "def clean_fn():\n"
            "    return {'a': 1, 'b': 2}\n"
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fp = root / "mod.py"
            fp.write_text(orig, encoding="utf-8")

            # Editing clean_fn cleanly must SUCCEED even though legacy_bad has pre-existing undefined var.
            ok_res = apply_edits(
                [
                    {
                        "path": "mod.py",
                        "target": "    return {'a': 1, 'b': 2}\n",
                        "replacement": "    return {'a': 1, 'b': 3}\n",
                    }
                ],
                root=root,
            )
            self.assertEqual(ok_res["applied"], 1)
            self.assertNotIn("error", ok_res)

            # Introducing a duplicate dict key must be BLOCKED.
            dup_res = apply_edits(
                [
                    {
                        "path": "mod.py",
                        "target": "    return {'a': 1, 'b': 3}\n",
                        "replacement": "    return {'a': 1, 'a': 3}\n",
                    }
                ],
                root=root,
            )
            self.assertEqual(dup_res["applied"], 0)
            self.assertIn("Gate #6 (duplicate dict key)", dup_res["error"])

    def test_bom_prefixed_python_file_checked_by_gate6(self) -> None:
        orig = "\ufeffdef f(x):\n    y = x + 1\n    return y\n"
        broken = "\ufeffdef f(x):\n    return y\n"
        errs = check_python_scope_and_control_flow(Path("bom_mod.py"), broken, orig)
        self.assertTrue(any("'y'" in e for e in errs))

        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "bom_mod.py"
            fp.write_bytes(b"\xef\xbb\xbfdef f(x):\n    return x + 1\n")
            self.assertEqual(check_python_file_integrity(fp), [])

    def test_batch_replace_enforces_gate6(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fp = root / "app.py"
            orig = "def run():\n    val = 10\n    return val + 1\n"
            fp.write_text(orig, encoding="utf-8")

            res = replace_in_files("    val = 10\n", "", root=root)
            self.assertEqual(res["applied"], 0)
            self.assertIn("Gate #6 (undefined name): 'val'", res["error"])
            self.assertEqual(fp.read_text(encoding="utf-8"), orig)

    def test_apply_edits_warns_when_verify_omits_matching_module_test(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "src").mkdir()
            (root / "tests").mkdir()
            (root / "src" / "dashboard.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
            (root / "tests" / "test_dashboard.py").write_text("def test_dash():\n    assert True\n", encoding="utf-8")
            (root / "tests" / "test_other.py").write_text("def test_other():\n    assert True\n", encoding="utf-8")

            res = apply_edits(
                [{"path": "src/dashboard.py", "target": "return 1", "replacement": "return 2"}],
                root=root,
                verify="python -c \"print('tests/test_other.py ok')\"",
            )
            self.assertEqual(res["applied"], 1)
            warns = res.get("caller_warnings") or []
            self.assertTrue(any("tests/test_dashboard.py" in w for w in warns), warns)

            res2 = apply_edits(
                [{"path": "src/dashboard.py", "target": "return 2", "replacement": "return 3"}],
                root=root,
                verify="python -c \"print('tests/test_dashboard.py ok')\"",
            )
            self.assertEqual(res2["applied"], 1)
            warns2 = res2.get("caller_warnings") or []
            self.assertFalse(any("test-coverage-nudge" in w for w in warns2), warns2)

    def test_post_tool_use_hook_flags_broken_python_write(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            broken = root / "broken.py"
            broken.write_text("def f():\n    return missing_var\n", encoding="utf-8")
            cfg = Config(data_dir=root / ".fb")
            out = handle_post_tool_use(
                {
                    "tool_name": "write_to_file",
                    "tool_input": {"TargetFile": str(broken)},
                    "tool_response": "wrote file",
                    "session_id": "s1",
                },
                config=cfg,
            )
            ctx = (out.get("hookSpecificOutput") or {}).get("additionalContext", "")
            self.assertIn("GATE #6 INTEGRITY ERROR", ctx)
            self.assertIn("missing_var", ctx)

    def test_prompt_improve_edit_gate_complaint_not_hijacked_by_token_audit_or_fuzzy_fast_path(self) -> None:
        prompt = (
            "insiden di 4712ca2 menimpa baris if 'model_condense_mode' in body: di dashboard.py / mitm_pipeline.py. "
            "saya tidak mau AI lain seperti ini, harus ada gate yang benar, tools frostbyte yang tepat. "
            "malah bikin boros token dan kualitas output 3/10"
        )
        self.assertEqual(_detect_open_audit_domain(prompt), "")

        helper_called = {"n": 0}

        def fake_scout(_p: str) -> dict:
            helper_called["n"] += 1
            return {
                "text": (
                    '{"should_improve": true, "tujuan": "Tambahkan Gate #6 AST/symtable di fb_apply_edits.", '
                    '"target_files": ["src/frostbyte/edit_guards.py", "src/frostbyte/composite_tools.py"], '
                    '"target_symbols": ["check_python_local_imports", "apply_edits"]}'
                ),
                "prompt_tokens": 200,
                "output_tokens": 60,
                "latency_ms": 120,
            }

        res = improve_prompt(
            prompt,
            cwd=str(Path(__file__).resolve().parents[1]),
            slot_filler=fake_scout,
            use_helper=True,
            compact=True,
            fast_path_skip_helper=True,
        )
        self.assertEqual(helper_called["n"], 1, "Fuzzy token match on model_condense_mode must not skip Scout")
        self.assertNotIn("usage.jsonl", res.improved)
        self.assertNotIn("_load_model_cache_ttls", res.improved)


if __name__ == "__main__":
    unittest.main()
