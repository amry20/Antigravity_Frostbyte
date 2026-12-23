"""Tests for the 5 AI-feedback fixes (post_fix_review default-off, epoch memory workspace scoping,
ContextStore.prune_db + ctx-prune CLI, lightweight git/CIM passthrough, and 2000-char prune threshold).
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from frostbyte import collab_blackboard, smart_router
from frostbyte.cli import main as cli_main
from frostbyte.config import Config
from frostbyte.context_store import (
    ContextStore,
    prune_expired_tool_outputs,
    prune_restart_context,
)
from frostbyte.hook import handle_pre_invocation, should_skip_command
from frostbyte.mitm_pipeline import MitmPipeline


class TestAIFeedbackFixes(unittest.TestCase):
    def test_post_fix_review_disabled_by_default_and_opt_in(self) -> None:
        clean_env = {
            "FROSTBYTE_POST_FIX_REVIEW": "",
            "FROSTBYTE_ARCHITECTURE": "",
            "FROSTBYTE_COLLABORATION": "",
        }
        with patch.dict(os.environ, clean_env, clear=False):
            self.assertFalse(collab_blackboard.post_fix_review_enabled())
        with patch.dict(os.environ, {**clean_env, "FROSTBYTE_POST_FIX_REVIEW": "1"}, clear=False):
            self.assertTrue(collab_blackboard.post_fix_review_enabled())
        with patch.dict(os.environ, {**clean_env, "FROSTBYTE_ARCHITECTURE": "collaboration"}, clear=False):
            self.assertTrue(collab_blackboard.post_fix_review_enabled())
        with patch.dict(
            os.environ,
            {**clean_env, "FROSTBYTE_ARCHITECTURE": "collaboration", "FROSTBYTE_POST_FIX_REVIEW": "0"},
            clear=False,
        ):
            self.assertFalse(collab_blackboard.post_fix_review_enabled())

        # Prompt explicitly forbids asserting type widths / config macros from memory
        rev_prompt = smart_router.build_post_fix_review_prompt("diff --git a/a.c b/a.c\n+int x = 1;")
        self.assertIn("Never assert type widths, config macros", rev_prompt)

    def test_post_fix_review_does_not_auto_dispatch_in_default_verifier_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            repo = tp / "repo"
            repo.mkdir()
            subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True, capture_output=True)
            (repo / "a.c").write_text("int a = 1;\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
            (repo / "a.c").write_text("int a = 2;\n", encoding="utf-8")

            cdir = tp / "collab"
            sid = "sess-no-auto-pfr"
            collab_blackboard.update_blackboard(
                sid,
                {
                    "workspace_cwd": str(repo),
                    "goal_summary": "fix a.c",
                    "last_route": "tools",
                    "requires_post_review": True,
                    "modified_files": ["a.c"],
                    "last_review_at": 0.0,
                },
                base_dir=cdir,
            )
            cfg = Config(data_dir=tp / "data")
            dispatched: list[dict] = []
            with (
                patch.dict(
                    os.environ,
                    {
                        "PYTEST_CURRENT_TEST": "",
                        "FROSTBYTE_COLLAB_DIR": str(cdir),
                        "FROSTBYTE_POST_FIX_REVIEW": "",
                        "FROSTBYTE_ARCHITECTURE": "",
                        "FROSTBYTE_COLLABORATION": "",
                    },
                ),
                patch("frostbyte.hook._try_dashboard_collab_dispatch", side_effect=lambda j, **kw: dispatched.append(j) or {"task_id": "t1"}),
            ):
                handle_pre_invocation(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": sid,
                        "invocationNum": 1,
                        "workspacePath": str(repo),
                        "lastUserInput": "fix a.c",
                    },
                    config=cfg,
                )
            self.assertEqual(dispatched, [])

    def test_epoch_memory_does_not_leak_across_workspaces_or_empty_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = MitmPipeline(mitm_dir=Path(tmp))
            alpha_contents = [
                {
                    "role": "model",
                    "parts": [
                        {
                            "text": (
                                "DECISION:\n- Keep src/frostbyte/hook.py passthrough strict.\n"
                                "FILES:\n- src/frostbyte/hook.py\n"
                            )
                        }
                    ],
                },
                {"role": "user", "parts": [{"text": "summarize"}]},
            ]
            pipe._capture_native_checkpoint_epoch_memory(
                alpha_contents,
                fb_sid="sid-alpha",
                truth_key="tk-alpha",
                request_cwd=r"D:\National Seismic Instrument\AI\Super RTK",
                method="POST",
                host="example.test",
                path="/v1/gen",
            )

            # 1) Different workspace with empty fb_sid must NOT receive alpha's memory
            beta_contents = [
                {
                    "role": "user",
                    "parts": [{"text": "# Resuming from a compaction\nESP32 firmware audit."}],
                }
            ]
            injected_beta = pipe._apply_native_compact_epoch_memory(
                beta_contents,
                fb_sid="",
                truth_key="tk-beta",
                request_cwd=r"D:\Projects\ESP32-Firmware",
                method="POST",
                host="example.test",
                path="/v1/gen",
            )
            self.assertFalse(injected_beta)
            self.assertNotIn("hook.py", beta_contents[0]["parts"][0]["text"])

            # 2) Post-compact request with empty request_cwd and empty fb_sid must NOT pull workspace-tagged alpha fallback
            unknown_contents = [
                {
                    "role": "user",
                    "parts": [{"text": "# Resuming from a compaction\nUnknown workspace session."}],
                }
            ]
            injected_unknown = pipe._apply_native_compact_epoch_memory(
                unknown_contents,
                fb_sid="",
                truth_key="tk-other",
                request_cwd="",
                method="POST",
                host="example.test",
                path="/v1/gen",
            )
            self.assertFalse(injected_unknown)
            self.assertNotIn("hook.py", unknown_contents[0]["parts"][0]["text"])

            # 3) Same workspace DOES receive its own epoch memory
            alpha_post = [
                {
                    "role": "user",
                    "parts": [{"text": "# Resuming from a compaction\nSuper RTK session."}],
                }
            ]
            injected_alpha = pipe._apply_native_compact_epoch_memory(
                alpha_post,
                fb_sid="sid-alpha",
                truth_key="tk-alpha",
                request_cwd=r"D:\National Seismic Instrument\AI\Super RTK",
                method="POST",
                host="example.test",
                path="/v1/gen",
            )
            self.assertTrue(injected_alpha)
            self.assertIn("[FROSTBYTE_EPOCH_MEMORY", alpha_post[0]["parts"][0]["text"])
            self.assertIn("hook.py", alpha_post[0]["parts"][0]["text"])

    def test_context_store_prune_db_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            db_path = data_dir / "context.db"
            store = ContextStore(db_path)
            payload = ("line of diagnostic output for testing vacuum reclaim\n" * 80)
            ids = [store.index_text(f"src-{i}", f"{payload} unique_{i}") .source_id for i in range(12)]
            # Backdate first 5 sources to 30 days ago
            old_ts = time.time() - (30 * 86400.0)
            with store._connect() as conn:
                conn.executemany("UPDATE sources SET last_accessed = ? WHERE id = ?", [(old_ts, sid) for sid in ids[:5]])

            res = store.prune_db(older_than_days=14.0, max_sources=4, vacuum=True)
            self.assertEqual(res["sources_deleted"], 8)  # 5 old + 3 overflow above max_sources=4
            self.assertEqual(res["sources_remaining"], 4)
            self.assertTrue(res["vacuumed"])
            self.assertLessEqual(res["db_bytes_after"], res["db_bytes_before"])

            # CLI ctx-prune --json
            buf = io.StringIO()
            with patch.dict(os.environ, {"FROSTBYTE_DATA_DIR": str(data_dir)}), redirect_stdout(buf):
                rc = cli_main(["ctx-prune", "--days", "14", "--max-sources", "2", "--json"])
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertEqual(out["sources_deleted"], 2)
            self.assertEqual(out["sources_remaining"], 2)

    def test_lightweight_passthrough_git_status_and_bounded_cim(self) -> None:
        # Allowed passthroughs
        self.assertTrue(should_skip_command("git status", {}))
        self.assertTrue(should_skip_command("git status -sb main/web_ws.c", {}))
        self.assertTrue(should_skip_command('git -C "D:\\repo path" status --short', {}))
        self.assertTrue(should_skip_command("Get-CimInstance Win32_SerialPort | Select-Object DeviceID, Description", {}))
        self.assertTrue(
            should_skip_command(
                "Get-CimInstance Win32_PnPEntity -Filter \"Name LIKE '%COM%'\" | Format-Table -AutoSize",
                {},
            )
        )
        self.assertTrue(
            should_skip_command(
                "Get-CimInstance Win32_PnPEntity | Where-Object { $_.Name -match 'COM' } | Select-Object Name",
                {},
            )
        )
        # Disallowed (unfiltered large class or unsafe redirection)
        self.assertFalse(should_skip_command("Get-CimInstance Win32_PnPEntity", {}))
        self.assertFalse(should_skip_command("Get-CimInstance Win32_SerialPort > out.txt", {}))

    def test_prune_thresholds_preserve_small_files_and_headers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ContextStore(Path(tmp) / "ctx.db")
            small_c_slice = "x" * 3800  # 3.8 KB: must NOT be pruned (< 6144)
            header_payload = "typedef struct { int server_port; } cfg_t;\n" + ("h" * 7000)  # ~7 KB .h: must NOT be pruned (< 8192)
            large_log = "y" * 7200  # 7.2 KB non-header: SHOULD be pruned (>= 6144)

            def _make_contents() -> list[dict]:
                msgs = [
                    {
                        "role": "model",
                        "parts": [
                            {"functionCall": {"id": "c1", "name": "read_file", "args": {"Path": "components/earthworm_export/include/earthworm_export.h"}}},
                            {"functionCall": {"id": "c2", "name": "read_file", "args": {"Path": "main/nsi_ctrl_handler.c"}}},
                            {"functionCall": {"id": "c3", "name": "run_command", "args": {"CommandLine": "idf.py build"}}},
                        ],
                    },
                    {
                        "role": "user",
                        "parts": [
                            {"functionResponse": {"id": "c1", "name": "read_file", "response": {"output": header_payload}}},
                            {"functionResponse": {"id": "c2", "name": "read_file", "response": {"output": small_c_slice}}},
                            {"functionResponse": {"id": "c3", "name": "run_command", "response": {"output": large_log}}},
                        ],
                    },
                ]
                for i in range(6):
                    msgs.append({"role": "user", "parts": [{"text": f"tail {i}"}]})
                return msgs

            c1 = _make_contents()
            r1 = prune_expired_tool_outputs(c1, store)
            self.assertEqual(r1["stubs_count"], 1)
            self.assertEqual(c1[1]["parts"][0]["functionResponse"]["response"]["output"], header_payload)
            self.assertEqual(c1[1]["parts"][1]["functionResponse"]["response"]["output"], small_c_slice)
            self.assertIn("source_id=", c1[1]["parts"][2]["functionResponse"]["response"]["output"])

            c2 = _make_contents()
            r2 = prune_restart_context(c2, store)
            self.assertEqual(r2["tool_stubs_count"], 1)
            self.assertEqual(c2[1]["parts"][0]["functionResponse"]["response"]["output"], header_payload)
            self.assertEqual(c2[1]["parts"][1]["functionResponse"]["response"]["output"], small_c_slice)
            self.assertIn("source_id=", c2[1]["parts"][2]["functionResponse"]["response"]["output"])

    def test_batch_search_literal_fallback_on_unclosed_regex(self) -> None:
        from frostbyte.composite_tools import batch_search

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sample.py").write_text("pipe = MitmPipeline(mitm_dir=p)\n", encoding="utf-8")
            # Bare string / implicit regex falls back to literal search instead of [invalid regex:]
            res_implicit = batch_search(["MitmPipeline("], root=root)
            self.assertIn("sample.py:1:", res_implicit)
            self.assertNotIn("[invalid regex:", res_implicit)
            # Explicit regex=True still reports invalid regex
            res_explicit = batch_search([{"pattern": "MitmPipeline(", "regex": True}], root=root)
            self.assertIn("[invalid regex:", res_explicit)

    def test_diagnose_command_timeout_default_and_partial_output(self) -> None:
        import inspect

        from frostbyte.dev_tools import diagnose_command

        sig = inspect.signature(diagnose_command)
        self.assertEqual(sig.parameters["timeout_ms"].default, 120_000)

        with tempfile.TemporaryDirectory() as tmp:
            out = diagnose_command(
                'python -u -c "import time; print(\'PARTIAL_MARKER_42\', flush=True); time.sleep(5)"',
                cwd=tmp,
                timeout_ms=1000,
            )
            self.assertIn("TIMEOUT after 1.0s", out)
            self.assertIn("timeout_ms up to 300000", out)
            self.assertIn("PARTIAL_MARKER_42", out)

    def test_diagnose_command_powershell_dot_source_and_no_false_pass(self) -> None:
        import os
        import sys
        from frostbyte.dev_tools import diagnose_command

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Unreported build failure (script prints ninja failure but exits 0) -> MUST NOT report PASS
            fake_build = root / "fake_build.py"
            fake_build.write_text(
                "import sys\n"
                "print('components/earthworm_export/src/earthworm_export.c:42:12: error: no member named port')\n"
                "print('ninja: build stopped: subcommand failed.')\n"
                "print('ninja failed with exit code 1')\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            out_fake = diagnose_command(f'"{sys.executable}" "{fake_build}"', cwd=str(root))
            self.assertNotIn("[fb_diagnose PASS", out_fake)
            self.assertIn("FAIL(rc=0, detected-error)", out_fake)
            self.assertIn("## Diagnostics", out_fake)

            if os.name == "nt":
                # 2) Native PowerShell dot-sourcing works directly without cmd.exe error
                env_ps1 = root / "export.ps1"
                env_ps1.write_text("$env:FB_DOT_TEST = 'IDF_READY'\n", encoding="utf-8")
                out_ps = diagnose_command('. ".\\export.ps1"; Write-Output $env:FB_DOT_TEST', cwd=str(root))
                self.assertIn("[fb_diagnose PASS", out_ps)
                self.assertIn("IDF_READY", out_ps)

                # 3) Wrapped `powershell -Command '...'` with failing native command MUST propagate rc != 0
                fail_py = root / "fail_exit.py"
                fail_py.write_text("import sys; print('BOOM_EXIT_1'); sys.exit(1)\n", encoding="utf-8")
                wrapped = f"powershell -Command '. \".\\export.ps1\"; & \"{sys.executable}\" \"{fail_py}\"'"
                out_wrapped = diagnose_command(wrapped, cwd=str(root))
                self.assertNotIn("[fb_diagnose PASS", out_wrapped)
                self.assertIn("FAIL(rc=1)", out_wrapped)
                self.assertIn("BOOM_EXIT_1", out_wrapped)

    def test_pack_tools_gather_brief_marks_snippet_partial(self) -> None:
        from frostbyte import smart_router

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "foo.h").write_text("typedef struct { int server_port; } foo_t;\n", encoding="utf-8")
            brief = smart_router.pack_tools_gather_brief(
                "audit foo.h struct fields",
                decision={"target_hints": ["foo.h"]},
                cwd=ws,
            )
            self.assertIn("PARTIAL", brief)
            self.assertIn("read full target section", brief)


if __name__ == "__main__":
    unittest.main()
