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
from frostbyte.hook import handle_hook_stdin, process_hook_payload
from frostbyte.runner import decode_command_b64


class TestHookContract(unittest.TestCase):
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

            # Guard enabled without StartLine/EndLine: deny with frostbyte read hint
            res_guard = process_hook_payload(
                payload, config=Config(data_dir=Path(tmp), guard_reads=True, guard_read_max_lines=200)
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

            # Guard enabled on read_file with Path arg: deny with frostbyte read hint
            read_payload = {
                "hookEventName": "PreToolUse",
                "toolCall": {
                    "name": "read_file",
                    "args": {"Path": str(big_file)},
                },
            }
            res_read_file = process_hook_payload(
                read_payload, config=Config(data_dir=Path(tmp), guard_reads=True, guard_read_max_lines=200)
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
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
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

            # Exact same range + unchanged mtime/size -> deny
            read_2 = {
                "conversationId": "sess-dedup-1",
                "stepIdx": 2,
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "read_file", "args": {"Path": str(f), "StartLine": 1, "EndLine": 2}},
            }
            denied = process_hook_payload(read_2, config=cfg)
            self.assertEqual(denied["decision"], "deny")
            self.assertIn("Unchanged since earlier read in this session", denied["reason"])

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

    def test_read_guard_enforces_byte_limit_on_short_wide_and_minified_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(
                data_dir=Path(tmp),
                guard_reads=True,
                guard_read_max_lines=200,
                guard_read_max_bytes=4096,
            )
            # Few lines (100 <= 200) but > 4096 bytes (~7 KB) -> unbounded read denied
            wide_md = Path(tmp) / "wide.md"
            wide_md.write_text("\n".join(f"line {i}: " + ("a" * 65) for i in range(100)), encoding="utf-8")
            res_wide = process_hook_payload(
                {"hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": str(wide_md)}}},
                config=cfg,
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


if __name__ == "__main__":
    unittest.main()
