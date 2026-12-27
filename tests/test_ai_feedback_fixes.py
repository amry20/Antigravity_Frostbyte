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

            # 4) Across proxy restart: persisted pin_to_fb_sid & conv:<uuid> fallback must preserve
            #    exact pin_id lookup so contents[0] stays byte-identical (zero restart cache drop)
            pipe._pin_to_fb_sid["conv:sid-alpha"] = "sid-alpha"
            pipe._save_pin_to_fb_sid()
            pipe2 = MitmPipeline(mitm_dir=Path(tmp))
            self.assertEqual(pipe2._pin_to_fb_sid.get("conv:sid-alpha"), "sid-alpha")
            alpha_after_restart = [
                {
                    "role": "user",
                    "parts": [{"text": "# Resuming from a compaction\nSuper RTK session."}],
                }
            ]
            injected_after_restart = pipe2._apply_native_compact_epoch_memory(
                alpha_after_restart,
                fb_sid=pipe2._pin_to_fb_sid.get("conv:sid-alpha", ""),
                truth_key="tk-alpha",
                request_cwd=r"D:\National Seismic Instrument\AI\Super RTK",
                method="POST",
                host="example.test",
                path="/v1/gen",
            )
            self.assertTrue(injected_after_restart)
            self.assertEqual(alpha_after_restart[0]["parts"][0]["text"], alpha_post[0]["parts"][0]["text"])

            # 5) Even if fb_sid disappears or changes after restart (e.g. legacy pin saved under
            #    scope='default'/ws/fb_sid), text_pin_id & fallback scopes must still return the exact
            #    same pinned Epoch Memory block so contents[0] never mutates on restart.
            alpha_scope_drift = [
                {
                    "role": "user",
                    "parts": [{"text": "# Resuming from a compaction\nSuper RTK session."}],
                }
            ]
            injected_scope_drift = pipe2._apply_native_compact_epoch_memory(
                alpha_scope_drift,
                fb_sid="",
                truth_key="different-truth-key",
                request_cwd=r"D:\National Seismic Instrument\AI\Super RTK",
                method="POST",
                host="example.test",
                path="/v1/gen",
            )
            self.assertTrue(injected_scope_drift)
            self.assertEqual(alpha_scope_drift[0]["parts"][0]["text"], alpha_post[0]["parts"][0]["text"])
            self.assertGreaterEqual(pipe2.rewriter.tail_store_max_entries, 4096)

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

                out_missing = diagnose_command('. ".\\missing.ps1"; Write-Output CONTINUED', cwd=str(root))
                self.assertIn("[fb_diagnose FAIL", out_missing)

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

    def test_long_windows_command_uses_temp_script_and_cmd_file(self) -> None:
        import sys
        from unittest import mock
        from frostbyte import cli, hook, runner

        # Build an ~10 KB inline Python script that would exceed WinError 206 limits if double-encoded.
        payload_comment = "#" + ("x" * 10000)
        long_cmd = f'& "{sys.executable}" -c "print(\'LONG_CMD_OK\')"\n{payload_comment}'

        if os.name == "nt":
            argv, tmp_script = runner._prepare_shell_argv(long_cmd, shell_mode="auto")
            self.assertIsNotNone(tmp_script)
            self.assertIn("-File", argv)
            self.assertNotIn("-EncodedCommand", argv)
            self.assertTrue(tmp_script.is_file())
            runner._cleanup_temp_script(tmp_script)
            self.assertFalse(tmp_script.exists())

            rc, out = runner.execute_raw_command(long_cmd)
            self.assertEqual(rc, 0)
            self.assertIn("LONG_CMD_OK", out)

            with tempfile.TemporaryDirectory() as tmp:
                cfg = Config(data_dir=Path(tmp))
                res = hook.process_hook_payload(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": "sid-long-cmd",
                        "toolCall": {"name": "run_command", "args": {"CommandLine": long_cmd}},
                    },
                    config=cfg,
                )
                self.assertEqual(res.get("decision"), "allow")
                rewritten = str((res.get("overwrite") or {}).get("CommandLine") or "")
                self.assertIn("--cmd-file", rewritten)
                self.assertNotIn("--b64", rewritten)
                # Extract the temp file path and verify cli exec consumes and deletes it.
                m_path = rewritten.split('--cmd-file "', 1)[1].split('"', 1)[0]
                cmd_file = Path(m_path)
                self.assertTrue(cmd_file.is_file())
                with mock.patch.dict(os.environ, {"FROSTBYTE_DATA_DIR": tmp}):
                    exit_rc = cli.main(["exec", "--cmd-file", str(cmd_file)])
                self.assertEqual(exit_rc, 0)
                self.assertFalse(cmd_file.exists())

    def test_fb_diagnose_records_verified_test_evidence_for_workspace_session(self) -> None:
        import sys
        from unittest import mock
        from frostbyte import collab_blackboard as cb
        from frostbyte.dev_tools import diagnose_command

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "workspace"
            sub = ws / "subdir"
            sub.mkdir(parents=True)
            cdir = root / "collab"
            cdir.mkdir()
            test_py = ws / "test_ok.py"
            test_py.write_text(
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_pass(self):\n"
                "        self.assertEqual(1 + 1, 2)\n",
                encoding="utf-8",
            )
            fail_py = ws / "test_fail.py"
            fail_py.write_text(
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_fail(self):\n"
                "        self.assertEqual(1, 2)\n",
                encoding="utf-8",
            )

            sid = "sid-diag-verify"
            cb.update_blackboard(
                sid,
                {"workspace_cwd": str(ws), "executor_verified": False},
                base_dir=cdir,
            )
            with mock.patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": str(cdir)}):
                found = cb.find_latest_session_for_workspace(sub)
                self.assertEqual(found, sid)

                out_pass = diagnose_command(
                    f'"{sys.executable}" -m unittest discover -s "{ws}" -p "test_ok.py"',
                    cwd=str(sub),
                )
                self.assertIn("[fb_diagnose PASS", out_pass)
                board_pass = cb.load_blackboard(sid, base_dir=cdir)
                self.assertTrue(board_pass["executor_verified"])
                self.assertEqual(board_pass["last_test_summary"]["exit_code"], 0)
                self.assertTrue(board_pass["last_test_summary"]["verified"])

                out_fail = diagnose_command(
                    f'"{sys.executable}" -m unittest discover -s "{ws}" -p "test_fail.py"',
                    cwd=str(ws),
                )
                self.assertIn("[fb_diagnose FAIL", out_fail)
                board_fail = cb.load_blackboard(sid, base_dir=cdir)
                self.assertFalse(board_fail["executor_verified"])
                self.assertNotEqual(board_fail["last_test_summary"]["exit_code"], 0)

    def test_giant_file_outline_stays_under_safe_inline_cap_by_default(self) -> None:
        from frostbyte.composite_tools import SAFE_INLINE_OUTLINE_MAX_BYTES, read_slices
        from frostbyte.mcp_server import handle_mcp_request

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            big_py = root / "giant_module.py"
            lines = []
            for i in range(260):
                lines.append(
                    f"def handler_function_{i:03d}(alpha_param: int, beta_param: str, gamma_flag: bool = False) -> dict:"
                )
                lines.extend(["    x = alpha_param + 1"] * 24)
                lines.append("    return {'v': x}\n")
            big_py.write_text("\n".join(lines), encoding="utf-8")

            out_default = read_slices([{"path": str(big_py), "outline": True}])
            self.assertIn("[frostbyte outline:", out_default)
            self.assertIn("handler_function_000", out_default)
            self.assertLessEqual(
                len(out_default.encode("utf-8")),
                SAFE_INLINE_OUTLINE_MAX_BYTES + 256,
            )

            # MCP call without max_bytes also uses the inline-safe cap
            cfg = Config(data_dir=root / "data")
            resp = handle_mcp_request(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "fb_read_slices",
                        "arguments": {"requests": [{"path": str(big_py), "outline": True}]},
                    },
                },
                cfg,
            )
            mcp_text = resp["result"]["content"][0]["text"]
            self.assertIn("[frostbyte outline:", mcp_text)
            self.assertLessEqual(
                len(mcp_text.encode("utf-8")),
                SAFE_INLINE_OUTLINE_MAX_BYTES + 256,
            )

            # Explicit max_bytes override is still honored
            out_explicit = read_slices([{"path": str(big_py), "outline": True}], max_bytes=20000)
            self.assertGreater(len(out_explicit.encode("utf-8")), SAFE_INLINE_OUTLINE_MAX_BYTES)

    def test_read_slices_evidence_default_cap_7500(self) -> None:
        from frostbyte.composite_tools import DEFAULT_SLICE_MAX_BYTES, read_slices
        from frostbyte.mcp_server import handle_mcp_request

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            big_txt = root / "big.txt"
            big_txt.write_text("\n".join(f"line_{i:04d} " + ("x" * 70) for i in range(450)), encoding="utf-8")

            out_default = read_slices([{"path": str(big_txt), "start_line": 1, "end_line": 450}])
            self.assertLessEqual(len(out_default.encode("utf-8")), DEFAULT_SLICE_MAX_BYTES)
            self.assertGreater(len(out_default.encode("utf-8")), 3800)
            self.assertIn("PARTIAL", out_default)
            self.assertIn("start_line=", out_default)

            cfg = Config(data_dir=root / "data")
            resp = handle_mcp_request(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "fb_read_slices",
                        "arguments": {"requests": [{"path": str(big_txt), "start_line": 1, "end_line": 450}]},
                    },
                },
                cfg,
            )
            mcp_text = resp["result"]["content"][0]["text"]
            self.assertLessEqual(len(mcp_text.encode("utf-8")), DEFAULT_SLICE_MAX_BYTES)

            # Explicit max_bytes override up to 32768 still works
            out_explicit = read_slices([{"path": str(big_txt), "start_line": 1, "end_line": 450}], max_bytes=28000)
            self.assertGreater(len(out_explicit.encode("utf-8")), 18000)

    def test_doctor_efficiency_warnings_guardrail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            mitm_dir = data_dir / "mitm"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            shaping_path = mitm_dir / "shaping_config.json"

            # Bloated shaping config triggers efficiency_warnings
            shaping_path.write_text(
                json.dumps(
                    {
                        "tool_desc_max_chars": 640,
                        "native_checkpoint_max_tokens": 256000,
                        "externalize_min_bytes": 32768,
                    }
                ),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with patch.dict(os.environ, {"FROSTBYTE_DATA_DIR": str(data_dir)}), redirect_stdout(buf):
                rc = cli_main(["doctor"])
            self.assertEqual(rc, 0)
            rep = json.loads(buf.getvalue())
            warns = rep.get("efficiency_warnings", [])
            self.assertEqual(len(warns), 3)
            self.assertTrue(any("tool_desc_max_chars" in w for w in warns))
            self.assertTrue(any("native_checkpoint_max_tokens" in w for w in warns))
            self.assertTrue(any("externalize_min_bytes" in w for w in warns))

            # Sweet-spot shaping config produces no efficiency_warnings
            shaping_path.write_text(
                json.dumps(
                    {
                        "tool_desc_max_chars": 280,
                        "native_checkpoint_max_tokens": 140000,
                        "externalize_min_bytes": 20480,
                    }
                ),
                encoding="utf-8",
            )
            buf2 = io.StringIO()
            with patch.dict(os.environ, {"FROSTBYTE_DATA_DIR": str(data_dir)}), redirect_stdout(buf2):
                rc2 = cli_main(["doctor"])
            self.assertEqual(rc2, 0)
            rep2 = json.loads(buf2.getvalue())
            self.assertNotIn("efficiency_warnings", rep2)

    def test_mcp_tools_record_savings_to_ledger(self) -> None:
        from frostbyte.config import Config
        from frostbyte.ledger import SavingsLedger
        from frostbyte.mcp_server import handle_mcp_request

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "app"
            src.mkdir()
            mod = src / "service.py"
            body = "\n".join(
                f"def worker_{i:02d}(value: int) -> int:\n"
                + ("    value += 1\n" * 12)
                + "    return value\n"
                for i in range(12)
            )
            mod.write_text(body, encoding="utf-8")
            (src / "caller.py").write_text(
                "from service import worker_00\n" + ("# padding line\n" * 60) + "res = worker_00(1)\n",
                encoding="utf-8",
            )
            cfg = Config(data_dir=root / "data")

            for req_id, tool_name, arguments in (
                (1, "fb_map", {"root": str(src)}),
                (2, "fb_refs", {"symbol": "worker_00", "root": str(src)}),
                (3, "fb_read_slices", {"requests": [{"path": str(mod), "symbol": "worker_00"}]}),
            ):
                resp = handle_mcp_request(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": arguments},
                    },
                    cfg,
                )
                self.assertNotIn("isError", resp["result"])

            events = SavingsLedger(cfg.ledger_path).read_events()
            strategies = {e["strategy"] for e in events}
            self.assertTrue(any(s.startswith("repo_map_") for s in strategies))
            self.assertIn("refs_scan", strategies)
            self.assertIn("mcp_read_slices", strategies)
            self.assertTrue(all(e["est_tokens_saved"] > 0 for e in events))

    def test_mcp_ledger_records_session_id_and_all_operational_tools(self) -> None:
        import json
        import os
        import time
        from unittest import mock

        from frostbyte.config import Config
        from frostbyte.ledger import SavingsLedger
        from frostbyte.mcp_server import handle_mcp_request

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            mod = ws / "service.py"
            mod.write_text(
                "def worker_00(x: int) -> int:\n"
                + ("    x += 1\n" * 30)
                + "    return x\n",
                encoding="utf-8",
            )
            (ws / "README.md").write_text(
                "# Demo\n\nSee `service.py` for `worker_00`.\n" + ("Doc body line.\n" * 40),
                encoding="utf-8",
            )
            cfg = Config(data_dir=root / "data")
            collab_dir = cfg.data_dir / "collab"
            collab_dir.mkdir(parents=True, exist_ok=True)
            (collab_dir / "fb-session-live.json").write_text(
                json.dumps(
                    {
                        "session_key": "fb-session-live",
                        "workspace_cwd": str(ws),
                        "updated_at": time.time(),
                    }
                ),
                encoding="utf-8",
            )

            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("FROSTBYTE_SESSION_ID", "FROSTBYTE_COLLAB_DIR")
            }
            old_cwd = Path.cwd()
            try:
                os.chdir(ws)
                with mock.patch.dict(os.environ, clean_env, clear=True):
                    calls = [
                        (1, "fb_diagnose", {"command": "python -c \"print('ok_small')\""}),
                        (
                            2,
                            "fb_diagnose",
                            {
                                "command": "python -c \"for i in range(60): print(f'LINE_{i:03d}: building module_{i:03d}.cpp ok')\""
                            },
                        ),
                        (3, "fb_doc_drift", {"root": str(ws)}),
                        (4, "fb_impact", {"root": str(ws), "symbols": ["worker_00"]}),
                        (5, "fb_batch_search", {"queries": [{"pattern": "worker_00", "path": str(ws)}, {"pattern": "return x", "path": str(mod)}]}),
                        (
                            6,
                            "fb_apply_edits",
                            {
                                "edits": [
                                    {
                                        "path": str(mod),
                                        "target": "return x",
                                        "replacement": "return x + 0",
                                    }
                                ],
                                "dry_run": True,
                            },
                        ),
                        (7, "fb_index", {"label": "doc_blob", "content": "alpha beta\n" * 80}),
                        (8, "fb_search", {"queries": ["alpha"]}),
                        (9, "fb_read_slices", {"requests": [{"path": str(mod), "outline": True}]}),
                    ]
                    for req_id, tool_name, arguments in calls:
                        resp = handle_mcp_request(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "method": "tools/call",
                                "params": {"name": tool_name, "arguments": arguments},
                            },
                            cfg,
                        )
                        self.assertNotIn("isError", resp["result"], f"{tool_name} failed: {resp}")

                    events_before_stats = SavingsLedger(cfg.ledger_path).read_events()
                    # fb_stats must not mutate ledger.jsonl
                    stats_resp = handle_mcp_request(
                        {
                            "jsonrpc": "2.0",
                            "id": 10,
                            "method": "tools/call",
                            "params": {"name": "fb_stats", "arguments": {}},
                        },
                        cfg,
                    )
                    self.assertNotIn("isError", stats_resp["result"])
                    events = SavingsLedger(cfg.ledger_path).read_events()
                    self.assertEqual(len(events), len(events_before_stats))

                    strategies = [e["strategy"] for e in events]
                    for expected in (
                        "mcp_diagnose",
                        "mcp_doc_drift",
                        "refs_impact",
                        "mcp_batch_search",
                        "mcp_apply_edits",
                        "ctx_index",
                        "ctx_search",
                        "mcp_read_slices",
                    ):
                        self.assertIn(expected, strategies)

                    # Both small passthrough and large trimmed fb_diagnose calls are recorded
                    diag_events = [e for e in events if e["strategy"] == "mcp_diagnose"]
                    self.assertEqual(len(diag_events), 2)
                    self.assertEqual(diag_events[0]["est_tokens_saved"], 0)
                    self.assertGreater(diag_events[1]["est_tokens_saved"], 0)

                    # Every event correlates to the active workspace collab session_id
                    self.assertTrue(
                        all(e["session_id"] == "fb-session-live" for e in events),
                        f"unexpected session_ids: {[e['session_id'] for e in events]}",
                    )

                    # Disk-scan bucketing includes mcp_doc_drift & refs_impact
                    summary = SavingsLedger(cfg.ledger_path).summarize()
                    self.assertGreater(summary["disk_scan_est_tokens_saved"], 0)

                # Explicit FROSTBYTE_SESSION_ID takes precedence over collab blackboard
                with mock.patch.dict(
                    os.environ, {**clean_env, "FROSTBYTE_SESSION_ID": "env-sid-override"}, clear=True
                ):
                    handle_mcp_request(
                        {
                            "jsonrpc": "2.0",
                            "id": 11,
                            "method": "tools/call",
                            "params": {"name": "fb_doc_drift", "arguments": {"root": str(ws)}},
                        },
                        cfg,
                    )
                last_ev = SavingsLedger(cfg.ledger_path).read_events()[-1]
                self.assertEqual(last_ev["session_id"], "env-sid-override")
            finally:
                os.chdir(old_cwd)


    def test_diagnose_tail_lines_option_and_omitted_hint(self) -> None:
        from frostbyte.config import Config
        from frostbyte.dev_tools import diagnose_command
        from frostbyte.mcp_server import handle_mcp_request

        cmd = "python -c \"for i in range(1, 61): print(f'BUILD_LINE_{i:03d}: compiling module_{i:03d}.cpp ok')\""
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            out_default = diagnose_command(cmd, cwd=str(ws))
            self.assertIn("[fb_diagnose PASS", out_default)
            self.assertIn("48 earlier line(s) omitted", out_default)
            self.assertIn("BUILD_LINE_049", out_default)
            self.assertIn("BUILD_LINE_060", out_default)
            self.assertNotIn("BUILD_LINE_048", out_default)

            out_30 = diagnose_command(cmd, cwd=str(ws), tail_lines=30)
            self.assertIn("30 earlier line(s) omitted", out_30)
            self.assertIn("BUILD_LINE_031", out_30)
            self.assertIn("BUILD_LINE_060", out_30)
            self.assertNotIn("BUILD_LINE_030", out_30)

            out_head_tail = diagnose_command(cmd, cwd=str(ws), head_lines=5, tail_lines=10)
            self.assertIn("45 middle line(s) omitted", out_head_tail)
            self.assertIn("BUILD_LINE_001", out_head_tail)
            self.assertIn("BUILD_LINE_005", out_head_tail)
            self.assertNotIn("BUILD_LINE_006", out_head_tail)
            self.assertIn("BUILD_LINE_051", out_head_tail)
            self.assertIn("BUILD_LINE_060", out_head_tail)
            self.assertNotIn("BUILD_LINE_050", out_head_tail)

            cfg = Config(data_dir=ws / "fb_data")
            resp = handle_mcp_request(
                {
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {
                        "name": "fb_diagnose",
                        "arguments": {"command": cmd, "cwd": str(ws), "head_lines": 3, "tail_lines": 25},
                    },
                },
                cfg,
            )
            self.assertNotIn("isError", resp["result"])
            mcp_txt = resp["result"]["content"][0]["text"]
            self.assertIn("32 middle line(s) omitted", mcp_txt)
            self.assertIn("BUILD_LINE_001", mcp_txt)
            self.assertIn("BUILD_LINE_003", mcp_txt)
            self.assertNotIn("BUILD_LINE_004", mcp_txt)
            self.assertIn("BUILD_LINE_036", mcp_txt)
            self.assertNotIn("BUILD_LINE_035", mcp_txt)

    def test_hook_slimming_dedups_policy_and_skips_redundant_followup_injection(self) -> None:
        from unittest import mock

        from frostbyte import hook, smart_router
        from frostbyte.config import Config

        reminder = hook._build_session_tool_reminder(Config(data_dir=Path("unused"), prefer_codebase_memory=True))
        self.assertLess(len(reminder.encode("utf-8")), 700)

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "plugin").mkdir()
            (ws / "plugin" / "hooks.json").write_text("{}", encoding="utf-8")
            brief_dir = smart_router.pack_tools_gather_brief(
                "oke, perbaiki",
                decision={"target_hints": ["plugin/"]},
                cwd=ws,
                include_workspace_header=False,
            )
            self.assertEqual(brief_dir, "")

            # Code file pre-pack uses compact symbol outline (no raw import dump)
            py_mod = ws / "sample_mod.py"
            py_mod.write_text(
                "import os\nimport sys\nimport json\n\ndef compute_total(x: int) -> int:\n    return x + 1\n",
                encoding="utf-8",
            )
            brief_py = smart_router.pack_tools_gather_brief(
                "review sample_mod.py behavior",
                decision={"target_hints": ["sample_mod.py"]},
                cwd=ws,
                include_workspace_header=False,
            )
            self.assertIn("Helper pre-packed outline", brief_py)
            self.assertIn("compute_total", brief_py)
            self.assertNotIn("import os", brief_py)

            # Even when IDE resets invocationNum=0 on a subsequent turn, short ack ('ya') skips redundant injection
            from frostbyte import collab_blackboard as cb

            cdir = ws / "collab"
            cb.update_blackboard("sid-slim-ack", {"goal_summary": "previous task", "last_route": "tools"}, base_dir=cdir)
            fake_dec_ack = {
                "route": "tools",
                "policy": "smart",
                "router_source": "heuristic",
                "router_model": "none",
                "router_ms": 1,
                "reason": "followup_ack",
                "requires_post_review": True,
                "plan_prespin": False,
                "target_hints": ["sample_mod.py"],
            }
            with mock.patch.dict(
                os.environ,
                {"FROSTBYTE_COLLAB_DIR": str(cdir), "FROSTBYTE_MITM_DIR": str(ws / "mitm")},
                clear=False,
            ), mock.patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_dec_ack), mock.patch.object(
                smart_router, "compute_git_diff_hash", return_value=""
            ), mock.patch.object(
                smart_router, "trigger_collab_job_async", return_value=False
            ):
                os.environ.pop("FROSTBYTE_ARCHITECTURE", None)
                os.environ.pop("PYTEST_CURRENT_TEST", None)
                out_ack = hook.handle_pre_invocation(
                    {
                        "conversationId": "sid-slim-ack",
                        "prompt": "ya",
                        "invocationNum": 0,
                        "workspacePath": str(ws),
                    },
                    config=Config(data_dir=ws / "data"),
                )
            self.assertEqual(out_ack, {})

            fake_dec = {
                "route": "tools",
                "policy": "smart",
                "router_source": "heuristic",
                "router_model": "none",
                "router_ms": 1,
                "reason": "followup_edit",
                "requires_post_review": True,
                "plan_prespin": False,
                "target_hints": ["plugin/"],
            }
            with mock.patch.dict(
                os.environ,
                {
                    "FROSTBYTE_COLLAB_DIR": str(ws / "collab"),
                    "FROSTBYTE_MITM_DIR": str(ws / "mitm"),
                },
                clear=False,
            ), mock.patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_dec), mock.patch.object(
                smart_router, "compute_git_diff_hash", return_value=""
            ), mock.patch.object(
                smart_router, "trigger_collab_job_async", return_value=False
            ):
                os.environ.pop("FROSTBYTE_ARCHITECTURE", None)
                os.environ.pop("PYTEST_CURRENT_TEST", None)
                out = hook.handle_pre_invocation(
                    {
                        "conversationId": "sid-slim-followup",
                        "prompt": "oke, perbaiki",
                        "invocationNum": 3,
                        "workspacePath": str(ws),
                    },
                    config=Config(data_dir=ws / "data"),
                )
            self.assertEqual(out, {})


if __name__ == "__main__":
    unittest.main()
