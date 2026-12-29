"""Synthetic PreToolUse hook contract tests."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tests._path  # noqa: F401
from frostbyte.config import Config
from frostbyte.hook import (
    _build_session_tool_reminder,
    _looks_like_test_evidence_command,
    handle_hook_stdin,
    handle_post_invocation,
    process_hook_payload,
    record_compaction_epoch,
)
from frostbyte.ledger import SavingsLedger
from frostbyte.runner import decode_command_b64


class TestHookContract(unittest.TestCase):
    def test_session_tool_reminder_lightweight_orientation(self) -> None:
        for prefer_memory in (False, True):
            with self.subTest(prefer_codebase_memory=prefer_memory):
                reminder = _build_session_tool_reminder(
                    Config(data_dir=Path("unused-test-data"), prefer_codebase_memory=prefer_memory)
                )
                self.assertIn("Orient/Learn: reuse snapshot + core docs", reminder)
                self.assertIn("3 discovery calls, 2-3 key symbols", reminder)
                self.assertIn("concrete unanswered question", reminder)
                self.assertIn("Stop at purpose/entry points/main flow/key modules", reminder)
                self.assertIn("No tests/collection", reminder)
                self.assertIn("new session is not a re-audit", reminder)
                self.assertIn("correctness takes priority", reminder)
                self.assertIn("Audit/Review:", reminder)
                self.assertIn("fb_map + fb_doc_drift (parallel)", reminder)
                self.assertEqual("codebase-memory-mcp" in reminder, prefer_memory)
                self.assertLess(len(reminder.encode("utf-8")), 1600)

    def test_plugin_rules_separate_orientation_from_audit(self) -> None:
        rules = (Path(__file__).resolve().parents[1] / "plugin" / "rules" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("**Orient / Learn (lightweight default)**", rules)
        self.assertIn("**Audit / Review**", rules)
        self.assertNotIn("**Orient / Audit / Review**", rules)
        self.assertIn("3 discovery calls and 2-3 key implementation symbols", rules)
        self.assertIn("Do not run tests/collection", rules)

    def test_tool_spill_read_budget_and_explicit_pagination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / ".system_generated" / "steps" / "119" / "output.txt"
            f.parent.mkdir(parents=True)
            f.write_text("\n".join(f"{i}: " + "x" * 100 for i in range(411)), encoding="utf-8")
            cfg = Config(data_dir=Path(tmp) / "data", guard_read_dedup=False)
            payload = {"hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": str(f), "StartLine": 1, "EndLine": 800}}}
            result = process_hook_payload(payload, config=cfg)
            self.assertEqual(result["decision"], "allow")
            end = result["overwrite"]["EndLine"]
            self.assertLess(end, 80)
            self.assertIn("PARTIAL", result["reason"])
            self.assertLessEqual(sum(len(x.encode("utf-8")) + 1 for x in f.read_text().splitlines()[:end]), 7500)
            payload["toolCall"]["args"].update(StartLine=end + 1, EndLine=end + 5)
            self.assertEqual(process_hook_payload(payload, config=cfg), {"decision": "allow"})
            f.write_text("x" * 50000, encoding="utf-8")
            payload["toolCall"]["args"].update(StartLine=1, EndLine=1)
            self.assertEqual(process_hook_payload(payload, config=cfg)["decision"], "deny")
            payload["toolCall"]["args"]["ByteOffset"] = 0
            self.assertEqual(process_hook_payload(payload, config=cfg), {"decision": "allow"})

    def test_test_evidence_command_ignores_quoted_reason_and_plan_vote(self) -> None:
        self.assertFalse(
            _looks_like_test_evidence_command(
                'python -m frostbyte.cli plan-vote --sid abc --vote object --reason "pytest failed; install-plugin"'
            )
        )
        self.assertFalse(_looks_like_test_evidence_command('git commit -m "fix pytest regression"'))
        self.assertTrue(_looks_like_test_evidence_command("python -m pytest -q"))
        self.assertTrue(_looks_like_test_evidence_command("python -m frostbyte.cli install-plugin --no-mcp"))
        self.assertTrue(
            _looks_like_test_evidence_command(
                'python -m frostbyte.cli plan-vote --sid abc --vote agree && python -m pytest tests/test_hook.py -q'
            )
        )
        self.assertFalse(_looks_like_test_evidence_command("python -c \"print('pytest')\""))

    def test_rewrites_run_command_with_overwrite(self) -> None:
        payload = {
            "conversationId": "conv-1234",
            "hookEventName": "PreToolUse",
            "toolCall": {
                "id": "toolu_01",
                "name": "run_command",
                "args": {"CommandLine": "npm test -- --verbose"},
            },
            "stepIdx": 3,
        }
        res = process_hook_payload(payload, runner_prefix="frostbyte")
        self.assertEqual(res["decision"], "allow")
        cmd_out = res["overwrite"]["CommandLine"]
        self.assertTrue(cmd_out.startswith("frostbyte exec --sid conv-1234 --b64 "))
        b64_part = cmd_out.split("--b64 ", 1)[1]
        self.assertEqual(decode_command_b64(b64_part), "npm test -- --verbose")

    def test_skips_persistent_already_wrapped_and_interactive(self) -> None:
        for cmd, persistent in [
            ("frostbyte stats", False),
            ("python -m frostbyte exec -- ls", False),
            ("vim README.md", False),
            ("tail -f app.log", False),
            ("python", False),
            ("node", False),
            ("docker run -it ubuntu bash", False),
            ("npm run dev", True),
        ]:
            payload = {
                "hookEventName": "PreToolUse",
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": cmd, "RunPersistent": persistent},
                },
            }
            res = process_hook_payload(payload, runner_prefix="frostbyte")
            self.assertEqual(res, {"decision": "allow"}, f"Failed skip for {cmd}")

    def test_view_file_guard_optional_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            big_file = Path(tmp) / "big.log"
            big_file.write_text("\n".join(f"line {i}" for i in range(250)), encoding="utf-8")

            payload = {
                "hookEventName": "PreToolUse",
                "toolCall": {
                    "name": "view_file",
                    "args": {"AbsolutePath": str(big_file)},
                },
            }
            # Default Config.from_env(): guard_reads is enabled by default
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("FROSTBYTE_GUARD_READS", None)
                self.assertTrue(Config.from_env().guard_reads)
            with mock.patch.dict(os.environ, {"FROSTBYTE_GUARD_READS": "0"}):
                self.assertFalse(Config.from_env().guard_reads)

            # Opt-out: allow when guard_reads=False
            res_default = process_hook_payload(
                payload, config=Config(data_dir=Path(tmp), guard_reads=False)
            )
            self.assertEqual(res_default, {"decision": "allow"})

            # Default Auto-Slice Read Guard ON: rewrites unbounded read_file to 1..200
            res_auto = process_hook_payload(
                payload, config=Config(data_dir=Path(tmp), guard_reads=True, guard_read_max_lines=200)
            )
            self.assertEqual(res_auto["decision"], "allow")
            self.assertEqual(res_auto["overwrite"], {"StartLine": 1, "EndLine": 200})

            # Auto-slice OFF without StartLine/EndLine: deny with frostbyte read hint
            res_guard = process_hook_payload(
                payload, config=Config(data_dir=Path(tmp), guard_reads=True, guard_read_max_lines=200, guard_auto_slice_read=False)
            )
            self.assertEqual(res_guard["decision"], "deny")
            self.assertIn("frostbyte read", res_guard["reason"])
            self.assertIn("--outline", res_guard["reason"])
            self.assertIn("--symbol", res_guard["reason"])

            # Guard enabled for JSON/log file: suggests condensed frostbyte read (#TABLE/summary)
            json_file = Path(tmp) / "big.json"
            json_file.write_text("\n".join(f'{{"i": {i}}}' for i in range(250)), encoding="utf-8")
            res_json = process_hook_payload(
                {"hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": str(json_file)}}},
                config=Config(data_dir=Path(tmp), guard_reads=True, guard_read_max_lines=200),
            )
            self.assertEqual(res_json["decision"], "deny")
            self.assertIn("#TABLE", res_json["reason"])

            # Binary/media files are never blocked by line-count read guard
            png_file = Path(tmp) / "img.png"
            png_file.write_bytes(b"\n" * 300)
            res_png = process_hook_payload(
                {"hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": str(png_file)}}},
                config=Config(data_dir=Path(tmp), guard_reads=True, guard_read_max_lines=200),
            )
            self.assertEqual(res_png, {"decision": "allow"})

            # Guard enabled with bounded StartLine/EndLine: allow
            payload["toolCall"]["args"]["StartLine"] = 1
            payload["toolCall"]["args"]["EndLine"] = 50
            res_ranged = process_hook_payload(
                payload, config=Config(data_dir=Path(tmp), guard_reads=True, guard_read_max_lines=200)
            )
            self.assertEqual(res_ranged, {"decision": "allow"})

            # Auto-slice with oversized StartLine/EndLine preserves caller StartLine (181..458 -> 181..380)
            big_file_500 = Path(tmp) / "DigitizerCSW.cs"
            big_file_500.write_text("\n".join(f"// line {i}" for i in range(1, 501)), encoding="utf-8")
            oversized_payload = {
                "hookEventName": "PreToolUse",
                "toolCall": {
                    "name": "read_file",
                    "args": {"Path": str(big_file_500), "StartLine": 181, "EndLine": 458},
                },
            }
            res_clamped = process_hook_payload(
                oversized_payload, config=Config(data_dir=Path(tmp), guard_reads=True, guard_read_max_lines=200)
            )
            self.assertEqual(res_clamped["decision"], "allow")
            self.assertEqual(res_clamped["overwrite"], {"StartLine": 181, "EndLine": 380})

            # Auto-slice with StartLine only (no EndLine) also preserves StartLine (181..380)
            start_only_payload = {
                "hookEventName": "PreToolUse",
                "toolCall": {
                    "name": "read_file",
                    "args": {"Path": str(big_file_500), "StartLine": 181},
                },
            }
            res_start_only = process_hook_payload(
                start_only_payload, config=Config(data_dir=Path(tmp), guard_reads=True, guard_read_max_lines=200)
            )
            self.assertEqual(res_start_only["decision"], "allow")
            self.assertEqual(res_start_only["overwrite"], {"StartLine": 181, "EndLine": 380})

            # Guard enabled on read_file with Path arg: deny with frostbyte read hint
            read_payload = {
                "hookEventName": "PreToolUse",
                "toolCall": {
                    "name": "read_file",
                    "args": {"Path": str(big_file)},
                },
            }
            res_read_file = process_hook_payload(
                read_payload, config=Config(data_dir=Path(tmp), guard_reads=True, guard_read_max_lines=200, guard_auto_slice_read=False)
            )
            self.assertEqual(res_read_file["decision"], "deny")
            self.assertIn("frostbyte read", res_read_file["reason"])

            # sqz_read_file bounded with limit <= max_lines: allow; unbounded: deny
            sqz_bounded = {
                "hookEventName": "PreToolUse",
                "toolCall": {
                    "name": "sqz_read_file",
                    "args": {"path": str(big_file), "offset": 1, "limit": 120},
                },
            }
            self.assertEqual(
                process_hook_payload(sqz_bounded, config=Config(data_dir=Path(tmp), guard_reads=True, guard_read_max_lines=200)),
                {"decision": "allow"},
            )
            sqz_unbounded = {
                "hookEventName": "PreToolUse",
                "toolCall": {
                    "name": "sqz_read_file",
                    "args": {"path": str(big_file)},
                },
            }
            res_sqz_unbounded = process_hook_payload(
                sqz_unbounded, config=Config(data_dir=Path(tmp), guard_reads=True, guard_read_max_lines=200)
            )
            self.assertEqual(res_sqz_unbounded["decision"], "deny")

    def test_write_file_overwrite_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(data_dir=Path(tmp), guard_writes=True, guard_write_max_lines=100)
            new_file = Path(tmp) / "new.py"
            small_file = Path(tmp) / "small.py"
            big_file = Path(tmp) / "big.py"
            small_file.write_text("\n".join(f"x = {i}" for i in range(40)), encoding="utf-8")
            big_file.write_text("\n".join(f"x = {i}" for i in range(150)), encoding="utf-8")

            # New file: allow
            res_new = process_hook_payload(
                {
                    "hookEventName": "PreToolUse",
                    "toolCall": {"name": "write_file", "args": {"Path": str(new_file), "Overwrite": True}},
                },
                config=cfg,
            )
            self.assertEqual(res_new, {"decision": "allow"})

            # Small existing file: allow
            res_small = process_hook_payload(
                {
                    "hookEventName": "PreToolUse",
                    "toolCall": {"name": "write_file", "args": {"Path": str(small_file), "Overwrite": True}},
                },
                config=cfg,
            )
            self.assertEqual(res_small, {"decision": "allow"})

            # Large existing file with Overwrite=True: deny with edit_file hint
            res_big = process_hook_payload(
                {
                    "hookEventName": "PreToolUse",
                    "toolCall": {"name": "write_file", "args": {"Path": str(big_file), "Overwrite": True}},
                },
                config=cfg,
            )
            self.assertEqual(res_big["decision"], "deny")
            self.assertIn("edit_file", res_big["reason"])

            # Append or ArtifactMetadata or guard_writes=False: allow
            for extra, use_cfg in [
                ({"Append": True, "Overwrite": False}, cfg),
                ({"Overwrite": True, "ArtifactMetadata": {"Summary": "ok"}}, cfg),
                ({"Overwrite": True}, Config(data_dir=Path(tmp), guard_writes=False)),
            ]:
                args = {"Path": str(big_file), **extra}
                res = process_hook_payload(
                    {"hookEventName": "PreToolUse", "toolCall": {"name": "write_file", "args": args}},
                    config=use_cfg,
                )
                self.assertEqual(res, {"decision": "allow"})

    def test_bom_and_malformed_stdin_fail_open(self) -> None:
        bom_payload = "\ufeff" + json.dumps(
            {
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git diff"}},
            }
        )
        out = json.loads(handle_hook_stdin(bom_payload))
        self.assertEqual(out["decision"], "allow")
        self.assertIn("overwrite", out)

        bad_out = json.loads(handle_hook_stdin("{not valid json"))
        self.assertEqual(bad_out, {"decision": "allow"})

        empty_out = json.loads(handle_hook_stdin("   "))
        self.assertEqual(empty_out, {"decision": "allow"})

    def test_session_read_dedup_denies_unchanged_and_invalidates_on_change_or_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(data_dir=Path(tmp), guard_reads=True, guard_read_max_lines=200, guard_read_dedup=True)
            f = Path(tmp) / "small.py"
            f.write_text("a = 1\nb = 2\n", encoding="utf-8")

            read_1 = {
                "conversationId": "sess-dedup-1",
                "stepIdx": 1,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "read_file", "args": {"Path": str(f), "StartLine": 1, "EndLine": 2}},
            }
            self.assertEqual(process_hook_payload(read_1, config=cfg), {"decision": "allow"})

            # An unchanged exact range denies once, then an immediate retry recovers.
            read_2 = {
                "conversationId": "sess-dedup-1",
                "stepIdx": 2,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "read_file", "args": {"Path": str(f), "StartLine": 1, "EndLine": 2}},
            }
            denied = process_hook_payload(read_2, config=cfg)
            self.assertEqual(denied["decision"], "deny")
            self.assertIn("Unchanged since earlier read in this session", denied["reason"])
            # Second attempt (e.g. AI lost prior content after truncation) -> allowed, not trapped
            self.assertEqual(process_hook_payload(read_2, config=cfg), {"decision": "allow"})

            # Compaction epoch immediately invalidates prior reads on the very first attempt
            from frostbyte.hook import record_compaction_epoch

            record_compaction_epoch(cfg.cache_dir)
            read_after_compact = {
                "conversationId": "sess-dedup-1",
                "stepIdx": 3,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "read_file", "args": {"Path": str(f), "StartLine": 1, "EndLine": 2}},
            }
            self.assertEqual(process_hook_payload(read_after_compact, config=cfg), {"decision": "allow"})
            # Subsequent immediate duplicate after compaction still dedups once
            self.assertEqual(
                process_hook_payload({**read_after_compact, "stepIdx": 4}, config=cfg)["decision"],
                "deny",
            )

            # Different range or different session -> allow
            diff_range = {
                "conversationId": "sess-dedup-1",
                "stepIdx": 3,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "read_file", "args": {"Path": str(f), "StartLine": 1, "EndLine": 1}},
            }
            self.assertEqual(process_hook_payload(diff_range, config=cfg), {"decision": "allow"})

            other_sess = {**read_2, "conversationId": "sess-dedup-2"}
            self.assertEqual(process_hook_payload(other_sess, config=cfg), {"decision": "allow"})

            # edit_file invalidates cached reads for that file in same session
            edit_call = {
                "conversationId": "sess-dedup-1",
                "stepIdx": 4,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "edit_file", "args": {"Path": str(f), "Target": "a = 1", "Replacement": "a = 9"}},
            }
            self.assertEqual(process_hook_payload(edit_call, config=cfg), {"decision": "allow"})
            self.assertEqual(process_hook_payload(read_2, config=cfg), {"decision": "allow"})

            # File size/mtime change on disk invalidates automatically
            f.write_text("a = 100\nb = 200\nc = 300\n", encoding="utf-8")
            self.assertEqual(process_hook_payload(read_2, config=cfg), {"decision": "allow"})

            # Large step gap (e.g. post-compaction) allows re-read
            far_step = {**read_2, "stepIdx": 40}
            self.assertEqual(process_hook_payload(far_step, config=cfg), {"decision": "allow"})

    def test_session_read_dedup_allows_new_slice_and_same_timestamp_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(data_dir=Path(tmp), guard_reads=True, guard_read_dedup=True)
            path = Path(tmp) / "small.py"
            path.write_bytes(b"a = 1\nb = 2\n")
            payload = {
                "conversationId": "sess-exact-slice",
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "read_file", "args": {"Path": str(path)}},
            }
            self.assertEqual(process_hook_payload(payload, config=cfg), {"decision": "allow"})

            payload["toolCall"]["args"].update(StartLine=2, EndLine=2)
            self.assertEqual(process_hook_payload(payload, config=cfg), {"decision": "allow"})
            self.assertEqual(process_hook_payload(payload, config=cfg)["decision"], "deny")

            before = path.stat()
            path.write_bytes(b"a = 1\nb = 3\n")
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertEqual(path.stat().st_size, before.st_size)
            self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
            self.assertEqual(process_hook_payload(payload, config=cfg), {"decision": "allow"})
            self.assertEqual(process_hook_payload(payload, config=cfg)["decision"], "deny")

    def test_read_guard_enforces_byte_limit_on_short_wide_and_minified_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(
                data_dir=Path(tmp),
                guard_reads=True,
                guard_read_max_lines=200,
                guard_read_max_bytes=4096,
            )
            # Few lines (100 <= 200) and 4096 < size <= 8192 bytes (~7 KB):
            # with auto_slice_read=True (default), entire file fits in slice_cap (8192) -> allow cleanly without no-op overwrite;
            # with auto_slice_read=False, unbounded read is denied.
            wide_md = Path(tmp) / "wide.md"
            wide_md.write_text("\n".join(f"line {i}: " + ("a" * 65) for i in range(100)), encoding="utf-8")
            res_wide_auto = process_hook_payload(
                {"hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": str(wide_md)}}},
                config=cfg,
            )
            self.assertEqual(res_wide_auto["decision"], "allow")
            self.assertNotIn("overwrite", res_wide_auto)

            # File larger than slice_cap (8192 B) -> actually truncated with overwrite
            very_wide_md = Path(tmp) / "very_wide.md"
            very_wide_md.write_text("\n".join(f"line {i}: " + ("a" * 110) for i in range(100)), encoding="utf-8")
            res_very_wide = process_hook_payload(
                {"hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": str(very_wide_md)}}},
                config=cfg,
            )
            self.assertEqual(res_very_wide["decision"], "allow")
            self.assertEqual(res_very_wide["overwrite"]["StartLine"], 1)
            self.assertLess(res_very_wide["overwrite"]["EndLine"], 100)

            cfg_no_auto = Config(
                data_dir=Path(tmp) / "no_auto",
                guard_reads=True,
                guard_read_max_lines=200,
                guard_read_max_bytes=4096,
                guard_auto_slice_read=False,
            )
            res_wide = process_hook_payload(
                {"hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": str(wide_md)}}},
                config=cfg_no_auto,
            )
            self.assertEqual(res_wide["decision"], "deny")
            self.assertIn("4096 bytes", res_wide["reason"])
            self.assertIn("frostbyte read", res_wide["reason"])

            # Bounded small slice (<= 8192 bytes) of a > 8192 byte multi-line file -> allowed
            multi_big = Path(tmp) / "multi.py"
            multi_big.write_text("\n".join(f"v_{i} = '{'x' * 90}'" for i in range(120)), encoding="utf-8")
            res_small_slice = process_hook_payload(
                {
                    "hookEventName": "PreToolUse",
                    "toolCall": {"name": "read_file", "args": {"Path": str(multi_big), "StartLine": 1, "EndLine": 30}},
                },
                config=cfg,
            )
            self.assertEqual(res_small_slice, {"decision": "allow"})

            # Bounded slice on a 1-line 12 KB minified blob (> 8192 bytes) -> denied
            minified = Path(tmp) / "bundle.js"
            minified.write_text("var a='" + ("z" * 12000) + "';", encoding="utf-8")
            res_min = process_hook_payload(
                {
                    "hookEventName": "PreToolUse",
                    "toolCall": {"name": "read_file", "args": {"Path": str(minified), "StartLine": 1, "EndLine": 5}},
                },
                config=cfg,
            )
            self.assertEqual(res_min["decision"], "deny")
            self.assertIn("8192 bytes", res_min["reason"])

            # Default Config (16 KB unbounded / 32 KB bounded) allows normal ~10 KB files and ~20 KB slices
            default_cfg = Config(data_dir=Path(tmp) / "default_caps")
            self.assertEqual(default_cfg.guard_read_max_bytes, 16384)
            normal_doc = Path(tmp) / "normal.md"
            normal_doc.write_text("\n".join(f"line {i}: " + ("b" * 90) for i in range(100)), encoding="utf-8")
            self.assertEqual(
                process_hook_payload(
                    {"hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": str(normal_doc)}}},
                    config=default_cfg,
                ),
                {"decision": "allow"},
            )
            med_slice = Path(tmp) / "med_slice.py"
            med_slice.write_text("\n".join(f"v_{i} = '{'y' * 110}'" for i in range(180)), encoding="utf-8")
            self.assertEqual(
                process_hook_payload(
                    {
                        "hookEventName": "PreToolUse",
                        "toolCall": {"name": "read_file", "args": {"Path": str(med_slice), "StartLine": 1, "EndLine": 160}},
                    },
                    config=default_cfg,
                ),
                {"decision": "allow"},
            )

    def test_code_read_guard_prefers_codebase_memory_when_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            big_py = Path(tmp) / "module.py"
            big_py.write_text("\n".join(f"x_{i} = {i}" for i in range(250)), encoding="utf-8")
            payload = {
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "read_file", "args": {"Path": str(big_py)}},
            }

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("FROSTBYTE_PREFER_CODEBASE_MEMORY", None)
                self.assertTrue(Config.from_env().prefer_codebase_memory)
            with mock.patch.dict(os.environ, {"FROSTBYTE_PREFER_CODEBASE_MEMORY": "0"}):
                self.assertFalse(Config.from_env().prefer_codebase_memory)

            res_default = process_hook_payload(
                payload,
                config=Config(data_dir=Path(tmp), guard_reads=True, guard_read_max_lines=200, guard_auto_slice_read=False),
            )
            self.assertEqual(res_default["decision"], "deny")
            self.assertIn("codebase-memory-mcp", res_default["reason"])
            self.assertIn("frostbyte read", res_default["reason"])

            res_disabled = process_hook_payload(
                payload,
                config=Config(
                    data_dir=Path(tmp),
                    guard_reads=True,
                    guard_read_max_lines=200,
                    guard_auto_slice_read=False,
                    prefer_codebase_memory=False,
                ),
            )
            self.assertEqual(res_disabled["decision"], "deny")
            self.assertNotIn("codebase-memory-mcp", res_disabled["reason"])
            self.assertIn("frostbyte read", res_disabled["reason"])

    def test_guard_tool_loops_blocks_repeat_failing_commands_and_resets_on_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(data_dir=Path(tmp), guard_tool_loops=True, guard_repeat_failures=3)
            ledger = SavingsLedger(cfg.ledger_path)
            cmd = "pytest tests/test_missing.py"
            sid = "conv-loop-1"

            for _ in range(2):
                ledger.record(
                    cmd=cmd,
                    cwd=tmp,
                    raw_bytes=100,
                    out_bytes=100,
                    est_tokens_saved=0,
                    exit_code=1,
                    cached=False,
                    strategy="raw",
                    session_id=sid,
                )

            cmd_payload = {
                "conversationId": sid,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
            }
            # 2 failures < 3 threshold -> still allowed
            self.assertEqual(process_hook_payload(cmd_payload, config=cfg)["decision"], "allow")

            # 3rd failure hits threshold -> blocked
            ledger.record(
                cmd=cmd,
                cwd=tmp,
                raw_bytes=100,
                out_bytes=100,
                est_tokens_saved=0,
                exit_code=1,
                cached=False,
                strategy="raw",
                session_id=sid,
            )
            blocked = process_hook_payload(cmd_payload, config=cfg)
            self.assertEqual(blocked["decision"], "deny")
            self.assertIn("3x consecutively", blocked["reason"])

            # Different command is still allowed
            other_payload = {
                "conversationId": sid,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest tests/test_other.py"}},
            }
            self.assertEqual(process_hook_payload(other_payload, config=cfg)["decision"], "allow")

            # Editing a file resets the consecutive failure counter for the session
            edit_payload = {
                "conversationId": sid,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "edit_file", "args": {"Path": str(Path(tmp) / "fix.py")}},
            }
            self.assertEqual(process_hook_payload(edit_payload, config=cfg)["decision"], "allow")
            self.assertEqual(process_hook_payload(cmd_payload, config=cfg)["decision"], "allow")

            # 3 more failures -> blocked again, then compaction epoch resets it
            for _ in range(3):
                ledger.record(
                    cmd=cmd,
                    cwd=tmp,
                    raw_bytes=100,
                    out_bytes=100,
                    est_tokens_saved=0,
                    exit_code=2,
                    cached=False,
                    strategy="raw",
                    session_id=sid,
                )
            self.assertEqual(process_hook_payload(cmd_payload, config=cfg)["decision"], "deny")
            record_compaction_epoch(cfg.cache_dir)
            self.assertEqual(process_hook_payload(cmd_payload, config=cfg)["decision"], "allow")

    def test_guard_tool_loops_compaction_epoch_same_timestamp_resets(self) -> None:
        from datetime import datetime, timezone

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(data_dir=Path(tmp), guard_tool_loops=True, guard_repeat_failures=3)
            ledger = SavingsLedger(cfg.ledger_path)
            cmd = "pytest tests/test_missing.py"
            sid = "conv-loop-same-ts"
            now_dt = datetime.now(timezone.utc)
            same_iso = now_dt.isoformat(timespec="microseconds")
            same_epoch = now_dt.timestamp()

            for _ in range(3):
                ledger.record(
                    cmd=cmd,
                    cwd=tmp,
                    raw_bytes=100,
                    out_bytes=100,
                    est_tokens_saved=0,
                    exit_code=1,
                    cached=False,
                    strategy="raw",
                    session_id=sid,
                    ts=same_iso,
                )

            cmd_payload = {
                "conversationId": sid,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
            }
            self.assertEqual(process_hook_payload(cmd_payload, config=cfg)["decision"], "deny")
            record_compaction_epoch(cfg.cache_dir, ts=same_epoch)
            self.assertEqual(process_hook_payload(cmd_payload, config=cfg)["decision"], "allow")

    def test_guard_discovery_streak_blocks_repeat_and_runaway_search(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(data_dir=Path(tmp), guard_tool_loops=True, guard_discovery_burst=5)
            sid = "conv-disc-1"

            same_search = {
                "conversationId": sid,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "grep_search", "args": {"Query": "foo", "SearchPath": tmp}},
            }
            self.assertEqual(process_hook_payload(same_search, config=cfg)["decision"], "allow")
            # 2nd identical discovery call -> blocked (warned once)
            dup_res = process_hook_payload(same_search, config=cfg)
            self.assertEqual(dup_res["decision"], "deny")
            self.assertIn("Duplicate grep_search", dup_res["reason"])

            # Allowed read resets discovery streak
            small_file = Path(tmp) / "a.txt"
            small_file.write_text("hello\n", encoding="utf-8")
            read_payload = {
                "conversationId": sid,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "read_file", "args": {"Path": str(small_file)}},
            }
            self.assertEqual(process_hook_payload(read_payload, config=cfg)["decision"], "allow")

            # 5 distinct discovery calls allowed, 6th blocked by burst budget
            for i in range(5):
                p = {
                    "conversationId": sid,
                    "hookEventName": "PreToolUse",
                    "toolCall": {"name": "grep_search", "args": {"Query": f"sym_{i}", "SearchPath": tmp}},
                }
                self.assertEqual(process_hook_payload(p, config=cfg)["decision"], "allow")

            p6 = {
                "conversationId": sid,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "find_by_name", "args": {"Pattern": "*.py", "SearchDirectory": tmp}},
            }
            streak_res = process_hook_payload(p6, config=cfg)
            self.assertEqual(streak_res["decision"], "deny")
            self.assertIn("Discovery burst limit", streak_res["reason"])

            # Edit or run_command resets discovery streak
            run_payload = {
                "conversationId": sid,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
            }
            self.assertEqual(process_hook_payload(run_payload, config=cfg)["decision"], "allow")
            self.assertEqual(process_hook_payload(p6, config=cfg)["decision"], "allow")

    def test_loop_guard_config_env_flags(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "FROSTBYTE_GUARD_TOOL_LOOPS": "0",
                "FROSTBYTE_GUARD_REPEAT_FAILURES": "5",
                "FROSTBYTE_GUARD_DISCOVERY_BURST": "12",
            },
        ):
            cfg = Config.from_env()
            self.assertFalse(cfg.guard_tool_loops)
            self.assertEqual(cfg.guard_repeat_failures, 5)
            self.assertEqual(cfg.guard_discovery_burst, 12)

    def test_shell_read_bypass_blocks_unbounded_dump_and_allows_bounded_or_piped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp) / "project with spaces"
            tmp_path.mkdir()
            cfg = Config(data_dir=tmp_path / "data", guard_reads=True, guard_read_max_lines=50, guard_read_max_bytes=2000)
            big_py = tmp_path / "big_mod.py"
            big_py.write_text("\n".join(f"def f_{i}(): return {i}" for i in range(90)), encoding="utf-8")
            small_py = tmp_path / "small.py"
            small_py.write_text("def ok(): return 1\n", encoding="utf-8")

            # Unbounded shell dumps on oversized file -> denied (single, chained, multiline, oversized -TotalCount)
            for cmd in (
                f'cat "{big_py}"',
                f'Get-Content -Raw "{big_py}"',
                f'type "{big_py}"',
                f'gc -Path:"{big_py}"',
                f'cd "{tmp_path}" && cat big_mod.py',
                f'echo checking\nGet-Content "{big_py}"',
                f'Get-Content "{big_py}" -TotalCount 500',
            ):
                res = process_hook_payload(
                    {"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}},
                    config=cfg,
                )
                self.assertEqual(res["decision"], "deny", f"Expected deny for {cmd}")
                self.assertIn("frostbyte read", res["reason"])

            # ctx_batch with code/cmd keys -> denied on unbounded dump
            batch_res = process_hook_payload(
                {
                    "hookEventName": "PreToolUse",
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": "context-mode",
                            "ToolName": "ctx_batch",
                            "Arguments": {"commands": [{"code": f'cat "{big_py}"'}]},
                        },
                    },
                },
                config=cfg,
            )
            self.assertEqual(batch_res["decision"], "deny")

            # Relative path resolved via Cwd -> denied
            rel_res = process_hook_payload(
                {
                    "hookEventName": "PreToolUse",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "cat big_mod.py", "Cwd": str(tmp_path)}},
                },
                config=cfg,
            )
            self.assertEqual(rel_res["decision"], "deny")

            # Small file & piped cat -> rewritten to exec; bounded file slices -> rewritten to bypass (lossless)
            for cmd in (
                f'cat "{small_py}"',
                f'cat "{big_py}" | rg f_10',
            ):
                res = process_hook_payload(
                    {"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}},
                    config=cfg,
                )
                self.assertEqual(res["decision"], "allow", f"Expected allow for {cmd}")
                self.assertIn(" exec ", res["overwrite"]["CommandLine"])

            for cmd in (
                f'Get-Content "{big_py}" -TotalCount 30',
                f'head -n 30 "{big_py}"',
                f"(Get-Content '{big_py}')[10..40] | ForEach-Object -Begin {{$i=11}} -Process {{\"${{i}}: $_\"; $i++}}",
                f"sed -n '10,40p' \"{big_py}\"",
            ):
                res = process_hook_payload(
                    {"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}},
                    config=cfg,
                )
                self.assertEqual(res["decision"], "allow", f"Expected allow for {cmd}")
                self.assertIn(" bypass --b64 ", res["overwrite"]["CommandLine"])

            # Oversized slice (> guard_read_max_lines) must NOT bypass condensation
            big_slice = f"(Get-Content '{big_py}')[0..90]"
            res_big_slice = process_hook_payload(
                {"hookEventName": "PreToolUse", "toolCall": {"name": "run_command", "args": {"CommandLine": big_slice}}},
                config=cfg,
            )
            self.assertEqual(res_big_slice["decision"], "allow")
            self.assertIn(" exec ", res_big_slice["overwrite"]["CommandLine"])

    def test_call_mcp_tool_unwraps_sqz_read_ctx_execute_and_mcp_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = Config(
                data_dir=tmp_path / "data",
                guard_reads=True,
                guard_read_max_lines=40,
                guard_read_max_bytes=2000,
                guard_tool_loops=True,
                guard_discovery_burst=3,
            )
            big_py = tmp_path / "big_mcp.py"
            big_py.write_text("\n".join(f"def fn_{i}(): return {i}" for i in range(80)), encoding="utf-8")
            sid = "conv-mcp-unwrap-1"

            # 1) call_mcp_tool wrapping sqz_read_file without bounds -> denied by read guard
            r_sqz = process_hook_payload(
                {
                    "conversationId": sid,
                    "hookEventName": "PreToolUse",
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": "sqz",
                            "ToolName": "sqz_read_file",
                            "Arguments": {"path": str(big_py)},
                        },
                    },
                },
                config=cfg,
            )
            self.assertEqual(r_sqz["decision"], "deny")
            self.assertIn("frostbyte read", r_sqz["reason"])

            # 2) call_mcp_tool wrapping ctx_execute with unbounded `cat` -> denied by shell read guard
            r_ctx_cat = process_hook_payload(
                {
                    "conversationId": sid,
                    "hookEventName": "PreToolUse",
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": "context-mode",
                            "ToolName": "ctx_execute",
                            "Arguments": {"language": "shell", "code": f'cat "{big_py}"'},
                        },
                    },
                },
                config=cfg,
            )
            self.assertEqual(r_ctx_cat["decision"], "deny")
            self.assertIn("frostbyte read", r_ctx_cat["reason"])

            # 2b) call_mcp_tool wrapping fb_execute with destructive git reset --hard -> denied
            r_fb_destr = process_hook_payload(
                {
                    "conversationId": sid,
                    "hookEventName": "PreToolUse",
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": "frostbyte",
                            "ToolName": "fb_execute",
                            "Arguments": {"language": "shell", "code": "git reset --hard"},
                        },
                    },
                },
                config=cfg,
            )
            self.assertEqual(r_fb_destr["decision"], "deny")
            self.assertIn("git reset --hard", r_fb_destr["reason"])

            # 3) codebase-memory-mcp distinct calls do NOT trip discovery burst limit (>3),
            #    while an exact duplicate call IS denied
            for idx in range(5):
                r_mcp = process_hook_payload(
                    {
                        "conversationId": sid,
                        "stepIdx": idx + 1,
                        "hookEventName": "PreToolUse",
                        "toolCall": {
                            "name": "call_mcp_tool",
                            "args": {
                                "ServerName": "codebase-memory-mcp",
                                "ToolName": "get_code_snippet",
                                "Arguments": {"qualified_name": f"mod.fn_{idx}"},
                            },
                        },
                    },
                    config=cfg,
                )
                self.assertEqual(r_mcp["decision"], "allow")

            r_dup = process_hook_payload(
                {
                    "conversationId": sid,
                    "stepIdx": 6,
                    "hookEventName": "PreToolUse",
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": "codebase-memory-mcp",
                            "ToolName": "get_code_snippet",
                            "Arguments": {"qualified_name": "mod.fn_0"},
                        },
                    },
                },
                config=cfg,
            )
            self.assertEqual(r_dup["decision"], "deny")
            self.assertIn("Duplicate get_code_snippet", r_dup["reason"])

    def test_session_read_dedup_tracks_full_and_slice_retries_independently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = Config(
                data_dir=tmp_path / "data",
                guard_reads=True,
                guard_read_max_lines=100,
                guard_read_max_bytes=10000,
                guard_read_dedup_ttl_seconds=600,
            )
            target = tmp_path / "sample.py"
            target.write_text("\n".join(f"x_{i} = {i}" for i in range(40)), encoding="utf-8")
            sid = "conv-dedup-hard-cap"

            full_payload = {
                "conversationId": sid,
                "stepIdx": 1,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "read_file", "args": {"AbsolutePath": str(target)}},
            }
            slice_payload = {
                "conversationId": sid,
                "stepIdx": 2,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "read_file", "args": {"AbsolutePath": str(target), "StartLine": 1, "EndLine": 10}},
            }

            # Full read -> allow
            self.assertEqual(process_hook_payload(full_payload, config=cfg)["decision"], "allow")
            # Full output may have been condensed: a new slice must remain readable.
            self.assertEqual(process_hook_payload(slice_payload, config=cfg)["decision"], "allow")
            # Each exact range has its own warning, one recovery retry, then hard cap.
            for payload in (full_payload, slice_payload):
                with self.subTest(args=payload["toolCall"]["args"]):
                    warning = process_hook_payload({**payload, "stepIdx": 3}, config=cfg)
                    self.assertEqual(warning["decision"], "deny")
                    self.assertIn("Unchanged since earlier read", warning["reason"])
                    self.assertEqual(process_hook_payload({**payload, "stepIdx": 4}, config=cfg)["decision"], "allow")
                    for step in (5, 6):
                        hard = process_hook_payload({**payload, "stepIdx": step}, config=cfg)
                        self.assertEqual(hard["decision"], "deny")
                        self.assertIn("already retried", hard["reason"])

    def test_discovery_burst_stays_blocked_until_edit_or_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = Config(
                data_dir=tmp_path / "data",
                guard_tool_loops=True,
                guard_discovery_burst=2,
            )
            sid = "conv-burst-sticky"
            for idx in range(2):
                p = {
                    "conversationId": sid,
                    "stepIdx": idx + 1,
                    "hookEventName": "PreToolUse",
                    "toolCall": {"name": "grep_search", "args": {"Query": f"q{idx}", "SearchPath": str(tmp_path)}},
                }
                self.assertEqual(process_hook_payload(p, config=cfg)["decision"], "allow")

            # Calls 3 and 4 both remain denied until a command/edit resets streak
            for idx in (2, 3):
                p = {
                    "conversationId": sid,
                    "stepIdx": idx + 1,
                    "hookEventName": "PreToolUse",
                    "toolCall": {"name": "grep_search", "args": {"Query": f"q{idx}", "SearchPath": str(tmp_path)}},
                }
                self.assertEqual(process_hook_payload(p, config=cfg)["decision"], "deny")

    def test_guard_urls_blocks_github_repo_with_clone_and_index_guidance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(data_dir=Path(tmp), guard_urls=True)
            for tool_name, arg_key in (("read_url_content", "Url"), ("web_fetch", "url")):
                res = process_hook_payload(
                    {
                        "conversationId": "conv-url-gh",
                        "hookEventName": "PreToolUse",
                        "toolCall": {
                            "name": tool_name,
                            "args": {arg_key: "https://github.com/octocat/Hello-World/blob/main/README.md"},
                        },
                    },
                    config=cfg,
                )
                self.assertEqual(res["decision"], "deny")
                self.assertIn("git clone --depth 1 https://github.com/octocat/Hello-World.git", res["reason"])
                self.assertIn("codebase-memory-mcp", res["reason"])

    def test_guard_urls_blocks_webpage_with_jina_and_ctx_index_guidance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(data_dir=Path(tmp), guard_urls=True)
            for tool_name, arg_key in (("read_url_content", "Url"), ("fetch_url", "url")):
                res = process_hook_payload(
                    {
                        "conversationId": "conv-url-web",
                        "hookEventName": "PreToolUse",
                        "toolCall": {
                            "name": tool_name,
                            "args": {arg_key: "https://docs.python.org/3/library/asyncio.html"},
                        },
                    },
                    config=cfg,
                )
                self.assertEqual(res["decision"], "deny")
                self.assertIn("https://r.jina.ai/https://docs.python.org/3/library/asyncio.html", res["reason"])
                self.assertIn("fb_fetch", res["reason"])
                self.assertIn("fb_index", res["reason"])
                self.assertIn("fb_search", res["reason"])

    def test_guard_urls_allows_when_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(data_dir=Path(tmp), guard_urls=False)
            res = process_hook_payload(
                {
                    "conversationId": "conv-url-off",
                    "hookEventName": "PreToolUse",
                    "toolCall": {
                        "name": "read_url_content",
                        "args": {"Url": "https://github.com/octocat/Hello-World"},
                    },
                },
                config=cfg,
            )
            self.assertEqual(res["decision"], "allow")

    def test_guard_destructive_blocks_dangerous_git_and_allows_safe_or_bypass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(data_dir=Path(tmp), guard_destructive=True)
            for cmd in (
                "git reset --hard HEAD~1",
                "git clean -fd",
                "git push --force origin main",
                "Remove-Item . -Recurse -Force",
            ):
                res = process_hook_payload(
                    {
                        "conversationId": "conv-destruct",
                        "hookEventName": "PreToolUse",
                        "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                    },
                    config=cfg,
                )
                self.assertEqual(res["decision"], "deny", msg=f"Expected deny for: {cmd}")
                self.assertIn("frostbyte bypass --", res["reason"])

            for safe_cmd in (
                "git clean -nd",
                "git status",
                "frostbyte bypass -- git reset --hard HEAD~1",
            ):
                res = process_hook_payload(
                    {
                        "conversationId": "conv-safe",
                        "hookEventName": "PreToolUse",
                        "toolCall": {"name": "run_command", "args": {"CommandLine": safe_cmd}},
                    },
                    config=cfg,
                )
                self.assertEqual(res["decision"], "allow", msg=f"Expected allow for: {safe_cmd}")

    def test_post_invocation_anti_stall_retries_once_and_ignores_normal_or_tool_turns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(data_dir=Path(tmp), anti_stall_hook=True, anti_stall_max_retries=1)

            # 1. Empty response triggers force_continue once
            res1 = handle_post_invocation({"conversationId": "conv-stall-1", "response": ""}, config=cfg)
            self.assertEqual(res1.get("terminationBehavior"), "force_continue")
            self.assertIn("injectSteps", res1)

            # 2. Second consecutive stall stops retrying (returns {}) and resets
            res2 = handle_post_invocation({"conversationId": "conv-stall-1", "response": "   "}, config=cfg)
            self.assertEqual(res2, {})

            # 3. Premature promise without tool calls triggers force_continue once
            res3 = handle_post_invocation(
                {"conversationId": "conv-stall-2", "text": "Let me inspect `src/app.py` now:"},
                config=cfg,
            )
            self.assertEqual(res3.get("terminationBehavior"), "force_continue")

            # 4. Normal substantive answer does NOT trigger force_continue
            res4 = handle_post_invocation(
                {"conversationId": "conv-normal", "text": "Build succeeded: 12 tests passed in 0.4s."},
                config=cfg,
            )
            self.assertEqual(res4, {})

            # 5. Tool call present does NOT trigger force_continue even with short text
            res5 = handle_post_invocation(
                {
                    "conversationId": "conv-tool",
                    "text": "Let me check that:",
                    "toolCalls": [{"name": "read_file"}],
                },
                config=cfg,
            )
            self.assertEqual(res5, {})

            # 6. User cancel / safety stop reason never retries
            res6 = handle_post_invocation(
                {"conversationId": "conv-cancel", "text": "", "stopReason": "USER_CANCEL"},
                config=cfg,
            )
            self.assertEqual(res6, {})

            # 7. Routing via handle_hook_stdin with hookEventName=PostInvocation
            raw_out = handle_hook_stdin(
                json.dumps(
                    {
                        "hookEventName": "PostInvocation",
                        "conversationId": "conv-stdin",
                        "text": "Saya akan mengecek config dulu...",
                    }
                ),
                config=cfg,
            )
            parsed = json.loads(raw_out)
            self.assertEqual(parsed.get("terminationBehavior"), "force_continue")

            # 8. Disabled via config returns {}
            cfg_off = Config(data_dir=Path(tmp), anti_stall_hook=False)
            self.assertEqual(handle_post_invocation({"conversationId": "conv-off", "text": ""}, config=cfg_off), {})

    def test_skips_lightweight_single_statement_shell_probes_but_wraps_chained(self) -> None:
        for light_cmd in [
            "Get-Location",
            "pwd",
            "Test-Path src/frostbyte/hook.py",
            "git rev-parse --short HEAD",
            "git branch --show-current",
            "git status",
            "git status -sb",
            "git log -n 15 --oneline",
            "Get-ChildItem",
            "Get-Item build,build_waveshare",
            "gi src",
            "git status; git log -n 15; Get-ChildItem",
            "python --version",
        ]:
            payload = {
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": light_cmd}},
            }
            res = process_hook_payload(payload, runner_prefix="frostbyte")
            self.assertEqual(res, {"decision": "allow"}, f"Expected direct passthrough for: {light_cmd}")

        for heavy_cmd in [
            "Get-Location; npm test",
            "Get-ChildItem -Recurse",
            "git log -n 15 -p",
            "git log --oneline",
            "git status | Select-Object -First 5",
        ]:
            heavy_payload = {
                "conversationId": "conv-chain",
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": heavy_cmd}},
            }
            res_heavy = process_hook_payload(heavy_payload, runner_prefix="frostbyte")
            self.assertIn("overwrite", res_heavy, f"Expected wrap for heavy cmd: {heavy_cmd}")

    def test_read_guard_allows_small_bounded_slice_up_to_45kb_and_byte_offset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            default_cfg = Config(data_dir=Path(tmp) / "data")
            # 34 lines, lines 21-34 total ~38 KB (>32 KB, <=45 KB native read_file cap)
            out_json = Path(tmp) / "coverage.json"
            lines = [f'{{"idx": {i}, "pad": "' + ("x" * 2700) + '"}' for i in range(34)]
            out_json.write_text("\n".join(lines) + "\n", encoding="utf-8")

            res_small = process_hook_payload(
                {
                    "hookEventName": "PreToolUse",
                    "toolCall": {
                        "name": "read_file",
                        "args": {"Path": str(out_json), "StartLine": 21, "EndLine": 34},
                    },
                },
                config=default_cfg,
            )
            self.assertEqual(res_small, {"decision": "allow"})

            # Explicit ByteOffset pagination on a huge single-line file must be allowed
            huge_line = Path(tmp) / "huge_line.txt"
            huge_line.write_text("a" * 80_000 + "\n", encoding="utf-8")
            res_bo = process_hook_payload(
                {
                    "hookEventName": "PreToolUse",
                    "toolCall": {
                        "name": "read_file",
                        "args": {"Path": str(huge_line), "StartLine": 1, "EndLine": 1, "ByteOffset": 0},
                    },
                },
                config=default_cfg,
            )
            self.assertEqual(res_bo, {"decision": "allow"})

    def test_docs_only_files_helper_and_runner_ps51_clean_write_host(self) -> None:
        import os
        from frostbyte.runner import execute_raw_command
        from frostbyte.smart_router import is_docs_only_files

        self.assertTrue(is_docs_only_files(["MEMORY.md"]))
        self.assertTrue(is_docs_only_files(["docs/guide.md", ".cbmignore", "README"]))
        self.assertFalse(is_docs_only_files([]))
        self.assertFalse(is_docs_only_files(["MEMORY.md", "src/main.c"]))

        if os.name == "nt":
            rc_ok, out_ok = execute_raw_command('Write-Host "PS_INFO_OK"; Write-Output "PS_OUT_OK"')
            self.assertEqual(rc_ok, 0)
            self.assertIn("PS_INFO_OK", out_ok)
            self.assertIn("PS_OUT_OK", out_ok)
            self.assertNotIn("InformationRecord", out_ok)
            self.assertNotIn("TNRef", out_ok)

            rc_err, _ = execute_raw_command('Write-Host "BEFORE_ERR"; Get-Item __definitely_missing_fb_path__')
            self.assertNotEqual(rc_err, 0)

    def test_parallel_reads_at_24kib_boundary(self) -> None:
        # 128-byte lines make both the exact boundary and one-line overflow explicit.
        for extra_lines in (0, 1):
            with self.subTest(extra_lines=extra_lines), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg = Config(data_dir=root / "data", guard_reads=True,
                             guard_read_dedup=False, guard_read_max_lines=240,
                             guard_read_max_bytes=16384, guard_read_turn_max_bytes=24576)
                results = []
                admitted = 0
                for idx, count in enumerate((96, 96 + extra_lines, 96)):
                    path = root / f"read_{idx}.py"
                    path.write_bytes((b"x" * 127 + b"\n") * count)
                    result = process_hook_payload({
                        "hookEventName": "PreToolUse", "conversationId": "boundary-24kib",
                        "stepIdx": 1, "toolCall": {"name": "read_file", "args": {
                            "Path": str(path), "StartLine": 1, "EndLine": count}},
                    }, config=cfg)
                    results.append(result)
                    if result["decision"] == "allow":
                        end = result.get("overwrite", {}).get("EndLine", count)
                        admitted += end * 128
                self.assertEqual([r["decision"] for r in results], ["allow", "allow", "deny"])
                self.assertEqual(admitted, 24576)
                self.assertIn("Per-turn read budget", results[2]["reason"])
                if extra_lines:
                    self.assertEqual(results[1]["overwrite"]["EndLine"], 96)

    def test_spill_reads_share_24kib_budget_and_reset_next_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(data_dir=root / "data", guard_reads=True,
                         guard_read_dedup=False, guard_read_max_lines=240,
                         guard_read_max_bytes=16384, guard_read_turn_max_bytes=24576)
            admitted = 0
            results = []
            for idx in range(5):
                path = root / ".system_generated" / "steps" / str(idx) / "output.txt"
                path.parent.mkdir(parents=True)
                path.write_bytes((b"s" * 99 + b"\n") * 300)
                payload = {"hookEventName": "PreToolUse", "conversationId": "spill-24kib",
                           "stepIdx": 10, "toolCall": {"name": "read_file", "args": {"Path": str(path)}}}
                result = process_hook_payload(payload, config=cfg)
                results.append(result)
                if result["decision"] == "allow":
                    bounds = result["overwrite"]
                    admitted += (bounds["EndLine"] - bounds.get("StartLine", 1) + 1) * 100
            self.assertEqual([r["decision"] for r in results], ["allow"] * 4 + ["deny"])
            self.assertEqual(admitted, 24500)
            self.assertLessEqual(admitted, 24576)
            self.assertIn("Per-turn read budget", results[-1]["reason"])
            payload["stepIdx"] = 11
            self.assertEqual(process_hook_payload(payload, config=cfg)["decision"], "allow")

    def test_per_turn_read_budget_caps_parallel_reads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                data_dir=root / "data",
                guard_reads=True,
                guard_read_max_lines=240,
                guard_read_max_bytes=16384,
                guard_read_turn_max_bytes=20000,
            )
            f1 = root / "a.py"
            f2 = root / "b.py"
            f3 = root / "c.py"
            body = "\n".join(f"line_{i:03d} = '" + ("x" * 70) + "'" for i in range(150)) + "\n"  # ~12.7 KB each
            for fp in (f1, f2, f3):
                fp.write_text(body, encoding="utf-8")

            r1 = process_hook_payload(
                {"hookEventName": "PreToolUse", "conversationId": "turn-cap-sid", "stepIdx": 5, "toolCall": {"name": "read_file", "args": {"Path": str(f1)}}},
                config=cfg,
            )
            self.assertEqual(r1["decision"], "allow")

            # Second parallel read in same step exceeds remaining 20 KB budget -> auto-sliced to fit remaining ~7.3 KB
            r2 = process_hook_payload(
                {"hookEventName": "PreToolUse", "conversationId": "turn-cap-sid", "stepIdx": 5, "toolCall": {"name": "read_file", "args": {"Path": str(f2)}}},
                config=cfg,
            )
            self.assertEqual(r2["decision"], "allow")
            self.assertIn("overwrite", r2)
            self.assertLess(r2["overwrite"]["EndLine"], 150)

            # Third parallel read in same step has <2 KB budget left -> denied with fb_read_slices hint
            r3 = process_hook_payload(
                {"hookEventName": "PreToolUse", "conversationId": "turn-cap-sid", "stepIdx": 5, "toolCall": {"name": "read_file", "args": {"Path": str(f3)}}},
                config=cfg,
            )
            self.assertEqual(r3["decision"], "deny")
            self.assertIn("Per-turn read budget", r3["reason"])

            # Next step resets the turn budget -> allowed
            r4 = process_hook_payload(
                {"hookEventName": "PreToolUse", "conversationId": "turn-cap-sid", "stepIdx": 6, "toolCall": {"name": "read_file", "args": {"Path": str(f3)}}},
                config=cfg,
            )
            self.assertEqual(r4["decision"], "allow")

    def test_bounded_auto_slice_still_enforces_per_turn_read_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                data_dir=root / "data",
                guard_reads=True,
                guard_read_max_lines=240,
                guard_read_max_bytes=16384,
                guard_read_turn_max_bytes=24576,
            )
            f1 = root / "wide1.txt"
            f2 = root / "wide2.txt"
            # 100 lines x ~500 B = ~50 KB (> bounded_byte_cap=32768)
            wide_body = "\n".join(f"row_{i:03d}: " + ("z" * 490) for i in range(100)) + "\n"
            f1.write_text(wide_body, encoding="utf-8")
            f2.write_text(wide_body, encoding="utf-8")

            r1 = process_hook_payload(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "bounded-turn-sid",
                    "stepIdx": 9,
                    "toolCall": {"name": "read_file", "args": {"Path": str(f1), "StartLine": 1, "EndLine": 100}},
                },
                config=cfg,
            )
            self.assertEqual(r1["decision"], "allow")
            self.assertIn("overwrite", r1)

            # Second parallel bounded auto-slice in same step must hit per-turn budget (denied, not bypassed)
            r2 = process_hook_payload(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "bounded-turn-sid",
                    "stepIdx": 9,
                    "toolCall": {"name": "read_file", "args": {"Path": str(f2), "StartLine": 1, "EndLine": 100}},
                },
                config=cfg,
            )
            self.assertEqual(r2["decision"], "deny")
            self.assertIn("Per-turn read budget", r2["reason"])

    def test_spill_reads_enforce_per_turn_read_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                data_dir=root / "data",
                guard_reads=True,
                guard_read_max_lines=240,
                guard_read_max_bytes=16384,
                guard_read_turn_max_bytes=16000,
            )
            spills = []
            body = "\n".join(f"spill_line_{i:03d}: " + ("s" * 180) for i in range(120)) + "\n"  # ~23 KB each
            for idx in range(4):
                p = root / ".system_generated" / "steps" / str(idx + 1) / "output.txt"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(body, encoding="utf-8")
                spills.append(p)

            r1 = process_hook_payload(
                {"hookEventName": "PreToolUse", "conversationId": "spill-turn-sid", "stepIdx": 11, "toolCall": {"name": "read_file", "args": {"Path": str(spills[0])}}},
                config=cfg,
            )
            self.assertEqual(r1["decision"], "allow")
            self.assertIn("overwrite", r1)

            r2 = process_hook_payload(
                {"hookEventName": "PreToolUse", "conversationId": "spill-turn-sid", "stepIdx": 11, "toolCall": {"name": "read_file", "args": {"Path": str(spills[1])}}},
                config=cfg,
            )
            self.assertEqual(r2["decision"], "allow")
            self.assertIn("overwrite", r2)

            # Third parallel spill read in same step exceeds 16 KB turn budget (2 x ~7.5 KB already used) -> denied
            r3 = process_hook_payload(
                {"hookEventName": "PreToolUse", "conversationId": "spill-turn-sid", "stepIdx": 11, "toolCall": {"name": "read_file", "args": {"Path": str(spills[2])}}},
                config=cfg,
            )
            self.assertEqual(r3["decision"], "deny")
            self.assertIn("Per-turn read budget", r3["reason"])

    def test_turn_budget_narrowed_read_still_records_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                data_dir=root / "data",
                guard_reads=True,
                guard_read_max_lines=240,
                guard_read_max_bytes=16384,
                guard_read_turn_max_bytes=20000,
                guard_read_dedup=True,
                guard_read_dedup_ttl_seconds=180,
            )
            f1 = root / "first.py"
            f2 = root / "second.py"
            body = "\n".join(f"line_{i:03d} = '" + ("x" * 70) + "'" for i in range(150)) + "\n"  # ~12.7 KB
            f1.write_text(body, encoding="utf-8")
            f2.write_text(body, encoding="utf-8")

            r1 = process_hook_payload(
                {"hookEventName": "PreToolUse", "conversationId": "narrow-dedup-sid", "stepIdx": 1, "toolCall": {"name": "read_file", "args": {"Path": str(f1)}}},
                config=cfg,
            )
            self.assertEqual(r1["decision"], "allow")

            # Narrowed allow on f2 (fits remaining ~7.3 KB)
            r2 = process_hook_payload(
                {"hookEventName": "PreToolUse", "conversationId": "narrow-dedup-sid", "stepIdx": 1, "toolCall": {"name": "read_file", "args": {"Path": str(f2)}}},
                config=cfg,
            )
            self.assertEqual(r2["decision"], "allow")
            self.assertIn("overwrite", r2)
            narrowed_end = r2["overwrite"]["EndLine"]

            # Next step repeating the exact narrowed range of f2 within TTL must be deduped
            r3 = process_hook_payload(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "narrow-dedup-sid",
                    "stepIdx": 2,
                    "toolCall": {"name": "read_file", "args": {"Path": str(f2), "StartLine": 1, "EndLine": narrowed_end}},
                },
                config=cfg,
            )
            self.assertEqual(r3["decision"], "deny")
            self.assertIn("Unchanged since earlier read", r3["reason"])

    def test_pre_invocation_live_git_state_hook_strict_on_change_and_cues(self) -> None:
        import subprocess
        from unittest.mock import patch

        from frostbyte.hook import handle_pre_invocation

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            data_dir = Path(tmp) / "data"
            cfg = Config(data_dir=data_dir)
            env_git = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Tester",
                "GIT_AUTHOR_EMAIL": "tester@example.com",
                "GIT_COMMITTER_NAME": "Tester",
                "GIT_COMMITTER_EMAIL": "tester@example.com",
            }
            subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True, env=env_git)
            sample = repo / "app.py"
            sample.write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=str(repo), check=True, capture_output=True, env=env_git)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True, env=env_git)

            def _injected_text(resp: dict) -> str:
                steps = resp.get("injectSteps") or []
                if not steps:
                    return ""
                return str((steps[0].get("systemMessage") or {}).get("systemMessage") or "")

            with patch("frostbyte.smart_router.auto_route_policy", return_value=(False, "off")):
                # Turn 1: ordinary prompt, baseline recorded -> 0 extra git tokens
                out1 = handle_pre_invocation(
                    {"conversationId": "git-hook-sid", "cwd": str(repo), "lastUserInput": "jelaskan arsitektur modul ini"},
                    config=cfg,
                )
                self.assertEqual(out1, {})

                # External commit between turns -> Turn 2 MUST inject strict stale-warning notice even on short follow-up
                sample.write_text("x = 2\n", encoding="utf-8")
                subprocess.run(["git", "commit", "-am", "second"], cwd=str(repo), check=True, capture_output=True, env=env_git)
                out2 = handle_pre_invocation(
                    {"conversationId": "git-hook-sid", "cwd": str(repo), "lastUserInput": "lanjut"},
                    config=cfg,
                )
                msg2 = _injected_text(out2)
                self.assertIn("[FrostByte Live Git State | fb_sid=git-hook-sid]", msg2)
                self.assertIn("changed since last turn:", msg2)
                self.assertIn("Prior-turn git/working-tree status is STALE", msg2)
                self.assertIn("clean", msg2)

                # Turn 3: no git change, ordinary prompt -> 0 extra tokens again
                out3 = handle_pre_invocation(
                    {"conversationId": "git-hook-sid", "cwd": str(repo), "lastUserInput": "lanjut ke tahap berikut"},
                    config=cfg,
                )
                self.assertEqual(out3, {})

                # Turn 4: no git change, but user says "sudah restart, double cek" -> strict live snapshot injected
                out4 = handle_pre_invocation(
                    {"conversationId": "git-hook-sid", "cwd": str(repo), "lastUserInput": "sudah restart, double cek"},
                    config=cfg,
                )
                msg4 = _injected_text(out4)
                self.assertIn("[FrostByte Live Git State | fb_sid=git-hook-sid]", msg4)
                self.assertIn("LIVE NOW:", msg4)
                self.assertIn("clean", msg4)

                # Mid-turn resumed step (invocationNum=1) -> must NOT inject git notice
                out5 = handle_pre_invocation(
                    {"conversationId": "git-hook-sid", "cwd": str(repo), "invocationNum": 1, "lastUserInput": "sudah commit"},
                    config=cfg,
                )
                self.assertEqual(out5, {})

                # Kill-switch disables hook cleanly
                with patch.dict(os.environ, {"FROSTBYTE_HOOK_GIT_STATE": "0"}):
                    out6 = handle_pre_invocation(
                        {"conversationId": "git-hook-sid", "cwd": str(repo), "lastUserInput": "sudah commit dan push"},
                        config=cfg,
                    )
                    self.assertEqual(out6, {})


if __name__ == "__main__":
    unittest.main()
