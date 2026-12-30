"""Focused unit tests for FrostShield (Pre-Slimmer, Truth Anchor, Arg Vault, Auto-Slice)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


class TestFrostShield(unittest.TestCase):
    def test_session_truth_tracks_writes_reads_commands_and_mcp_unwrap(self) -> None:
        from frostbyte.session_truth import SessionTruthTracker

        with tempfile.TemporaryDirectory() as tmp:
            store = SessionTruthTracker(Path(tmp) / "session_truth.json")
            contents = [
                {"role": "user", "parts": [{"text": "Fix dashboard.py and run pytest"}]},
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "id": "c1",
                                "name": "read_file",
                                "args": {"Path": "src/frostbyte/hook.py"},
                            }
                        },
                        {
                            "functionCall": {
                                "id": "c2",
                                "name": "call_mcp_tool",
                                "args": {
                                    "ServerName": "frostbyte",
                                    "ToolName": "fb_apply_edits",
                                    "Arguments": {"edits": [{"path": "src/frostbyte/dashboard.py"}]},
                                },
                            }
                        },
                        {
                            "functionCall": {
                                "id": "c3",
                                "name": "run_command",
                                "args": {"CommandLine": "python -m pytest -q"},
                            }
                        },
                    ],
                },
                {
                    "role": "user",
                    "parts": [
                        {"functionResponse": {"id": "c1", "name": "read_file", "response": {"output": "ok"}}},
                        {
                            "functionResponse": {
                                "id": "c2",
                                "name": "call_mcp_tool",
                                "response": {"output": "Applied 1 edit"},
                            }
                        },
                        {
                            "functionResponse": {
                                "id": "c3",
                                "name": "run_command",
                                "response": {"output": "328 passed in 19.2s\nCommand exited with code 0"},
                            }
                        },
                    ],
                },
            ]
            entry = store.observe_request("sess-1", contents)
            self.assertIn("src/frostbyte/dashboard.py", entry["verified_writes"])
            self.assertIn("src/frostbyte/hook.py", entry["read_only_files"])
            self.assertEqual(len(entry["recent_commands"]), 1)
            self.assertTrue(entry["recent_commands"][0]["ok"])

            anchor = store.render_anchor_block("sess-1")
            self.assertIn("<frostbyte_verified_ground_truth>", anchor)
            self.assertIn("src/frostbyte/dashboard.py", anchor)
            self.assertIn("[READ_ONLY] src/frostbyte/hook.py", anchor)
            self.assertIn("[CMD_OK]", anchor)

            # Persistence across reload
            reloaded = SessionTruthTracker(Path(tmp) / "session_truth.json")
            self.assertIn("src/frostbyte/dashboard.py", reloaded.render_anchor_block("sess-1"))

    def test_slim_checkpoint_contents_preserves_tail_and_valid_pairs(self) -> None:
        from frostbyte.generation_shaper import slim_checkpoint_contents

        contents: list[dict] = []
        big_arg = "x = 1\n" * 1200
        big_resp = "line ok\n" * 1200
        for i in range(14):
            contents.append({"role": "user", "parts": [{"text": f"Step {i}"}]})
            contents.append(
                {
                    "role": "model",
                    "parts": [
                        {"thought": True, "text": "internal thought " * 40},
                        {
                            "functionCall": {"id": f"fc_{i}", "name": "write_to_file", "args": {"CodeContent": big_arg}},
                            "thoughtSignature": "sig_" + ("A" * 500),
                        },
                    ],
                }
            )
            contents.append(
                {
                    "role": "user",
                    "parts": [
                        {"functionResponse": {"id": f"fc_{i}", "name": "write_to_file", "response": {"output": big_resp}}}
                    ],
                }
            )
        contents.append(
            {
                "role": "user",
                "parts": [{"text": "Write a continuation summary.\nWrap your response in <summary></summary> tags."}],
            }
        )

        res = slim_checkpoint_contents(
            contents,
            preslim_enabled=True,
            keep_tail_msgs=8,
            min_chars=25_000,
            ground_truth_block="<frostbyte_verified_ground_truth>\nVERIFIED_WRITES:\n  - a.py\n</frostbyte_verified_ground_truth>",
        )
        self.assertTrue(res["slimmed"])
        self.assertTrue(res["ground_truth_injected"])
        self.assertGreater(res["saved_chars"], res["raw_chars"] * 0.5)
        out = res["contents"]
        self.assertIn("<frostbyte_verified_ground_truth>", out[-1]["parts"][0]["text"])
        # Active tail preserves full un-condensed args & responses while stripping thoughtSignatures for Flash-Lite
        tail_fc_args = [
            p["functionCall"]["args"].get("CodeContent", "")
            for m in out[-8:-1]
            for p in (m.get("parts") or [])
            if isinstance(p, dict) and isinstance(p.get("functionCall"), dict)
        ]
        self.assertTrue(any(len(a) > 2000 for a in tail_fc_args))
        # Old prefix tool args are condensed and all thoughtSignatures are stripped
        old_fc_args = [
            p["functionCall"]["args"].get("CodeContent", "")
            for m in out[:3]
            for p in (m.get("parts") or [])
            if isinstance(p, dict) and isinstance(p.get("functionCall"), dict)
        ]
        self.assertTrue(all(len(a) < 500 for a in old_fc_args))

    def test_archive_frozen_tool_args_archives_unsigned_only_and_respects_tail(self) -> None:
        from frostbyte.context_store import ContextStore
        from frostbyte.tail_condenser import archive_frozen_tool_args

        with tempfile.TemporaryDirectory() as tmp:
            cstore = ContextStore(Path(tmp) / "ctx.sqlite")
            big_code = "def f():\n    return 42\n" * 200
            msgs = []
            # 16 messages total (8 pairs); keep_tail_msgs=8 protects last 8 (indices 8..15)
            for i in range(8):
                if i == 2:
                    # call_mcp_tool wrapping fb_execute (nested Arguments.code)
                    fc_part: dict = {
                        "functionCall": {
                            "id": f"c_{i}",
                            "name": "call_mcp_tool",
                            "args": {
                                "ServerName": "frostbyte",
                                "ToolName": "fb_execute",
                                "Arguments": {"language": "python", "code": big_code},
                            },
                        }
                    }
                elif i == 3:
                    # call_mcp_tool wrapping fb_apply_edits (nested Arguments.edits)
                    fc_part = {
                        "functionCall": {
                            "id": f"c_{i}",
                            "name": "call_mcp_tool",
                            "args": {
                                "ServerName": "frostbyte",
                                "ToolName": "fb_apply_edits",
                                "Arguments": {
                                    "edits": [{"path": "src/a.py", "target": big_code, "replacement": "pass"}]
                                },
                            },
                        }
                    }
                else:
                    fc_part = {
                        "functionCall": {
                            "id": f"c_{i}",
                            "name": "write_to_file",
                            "args": {"TargetFile": f"f{i}.py", "CodeContent": big_code},
                        }
                    }
                if i == 1:
                    # Signed Gemini functionCall must NEVER be mutated
                    fc_part["thoughtSignature"] = "signed_bytes"
                msgs.append({"role": "model", "parts": [fc_part]})
                fr_resp = (
                    {"isError": True, "output": "syntax error"}
                    if i == 4
                    else {"output": "ok"}
                )
                msgs.append(
                    {
                        "role": "user",
                        "parts": [{"functionResponse": {"id": f"c_{i}", "name": fc_part["functionCall"]["name"], "response": fr_resp}}],
                    }
                )

            out, cnt, saved = archive_frozen_tool_args(
                msgs,
                context_store=cstore,
                min_chars=1500,
                keep_tail_msgs=8,
                total_messages=len(msgs),
                msg_offset=0,
            )
            # Archived: i=0 (idx 0), i=2 (idx 4, nested Arguments.code), i=3 (idx 6, nested Arguments.edits)
            # Untouched: i=1 (signed), i=4 (idx 8 in tail AND errored), i=5..7 (in tail)
            self.assertEqual(cnt, 3)
            self.assertGreater(saved, 2400)
            self.assertIn("[frostbyte: archived in ContextStore source_id=", out[0]["parts"][0]["functionCall"]["args"]["CodeContent"])
            self.assertEqual(out[2]["parts"][0]["functionCall"]["args"]["CodeContent"], big_code)
            self.assertIn("[frostbyte: archived in ContextStore source_id=", out[4]["parts"][0]["functionCall"]["args"]["Arguments"]["code"])
            self.assertIn("[frostbyte: archived in ContextStore source_id=", out[6]["parts"][0]["functionCall"]["args"]["Arguments"]["edits"][0]["target"])
            self.assertEqual(out[8]["parts"][0]["functionCall"]["args"]["CodeContent"], big_code)

            # Errored call in frozen zone (not in tail) must ALSO stay verbatim
            err_msgs = [
                {"role": "model", "parts": [{"functionCall": {"id": "e1", "name": "write_to_file", "args": {"CodeContent": big_code}}}]},
                {"role": "user", "parts": [{"functionResponse": {"id": "e1", "name": "write_to_file", "response": {"isError": True, "output": "failed"}}}]},
            ] + [{"role": "user", "parts": [{"text": f"pad {k}"}]} for k in range(10)]
            err_out, err_cnt, _ = archive_frozen_tool_args(
                err_msgs, context_store=cstore, min_chars=1500, keep_tail_msgs=8, total_messages=len(err_msgs)
            )
            self.assertEqual(err_cnt, 0)
            self.assertEqual(err_out[0]["parts"][0]["functionCall"]["args"]["CodeContent"], big_code)

    def test_hook_auto_slice_respects_shaping_config_override(self) -> None:
        from frostbyte.config import Config
        from frostbyte.hook import process_hook_payload

        with tempfile.TemporaryDirectory() as tmp:
            big_py = Path(tmp) / "big.py"
            big_py.write_text("\n".join(f"x_{i} = {i}" for i in range(260)), encoding="utf-8")
            mitm_dir = Path(tmp) / "mitm"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            (mitm_dir / "shaping_config.json").write_text(
                json.dumps({"frostshield_enabled": True, "frostshield_auto_slice_read": False}),
                encoding="utf-8",
            )
            payload = {"hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": str(big_py)}}}
            cfg = Config(data_dir=Path(tmp), guard_reads=True, guard_read_max_lines=200)
            res = process_hook_payload(payload, config=cfg)
            self.assertEqual(res["decision"], "deny")

            (mitm_dir / "shaping_config.json").write_text(
                json.dumps({"frostshield_enabled": True, "frostshield_auto_slice_read": True}),
                encoding="utf-8",
            )
            res_on = process_hook_payload(payload, config=cfg)
            self.assertEqual(res_on["decision"], "allow")
            self.assertEqual(res_on["overwrite"], {"StartLine": 1, "EndLine": 200})

    def test_hook_auto_slice_fits_long_line_markdown_to_byte_cap(self) -> None:
        from frostbyte.config import Config
        from frostbyte.hook import process_hook_payload

        with tempfile.TemporaryDirectory() as tmp:
            # 60 lines * ~700 bytes = ~42 KB (> 32 KB cap) but < 200 lines
            long_md = Path(tmp) / "MEMORY.md"
            long_md.write_text("\n".join(f"- Line {i:02d}: " + ("x" * 680) for i in range(60)), encoding="utf-8")
            cfg = Config(data_dir=Path(tmp), guard_reads=True, guard_read_max_lines=200, guard_read_max_bytes=16384)

            # 1. Unbounded read_file -> auto-slices EndLine to fit <= 16384 bytes (no deny!)
            res_unbounded = process_hook_payload(
                {"hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": str(long_md)}}},
                config=cfg,
            )
            self.assertEqual(res_unbounded["decision"], "allow")
            self.assertEqual(res_unbounded["overwrite"]["StartLine"], 1)
            self.assertGreater(res_unbounded["overwrite"]["EndLine"], 15)
            self.assertLess(res_unbounded["overwrite"]["EndLine"], 30)

            # 2. Bounded read_file 1..60 (> 32 KB) -> shrinks EndLine to fit <= 32768 bytes
            res_bounded = process_hook_payload(
                {
                    "hookEventName": "PreToolUse",
                    "toolCall": {"name": "read_file", "args": {"Path": str(long_md), "StartLine": 1, "EndLine": 60}},
                },
                config=cfg,
            )
            self.assertEqual(res_bounded["decision"], "allow")
            self.assertEqual(res_bounded["overwrite"]["StartLine"], 1)
            self.assertLess(res_bounded["overwrite"]["EndLine"], 60)

            # 3. Single giant minified line (> 32 KB on line 1) -> still denies safely
            minified = Path(tmp) / "bundle.min.js"
            minified.write_text("a" * 40000, encoding="utf-8")
            res_min = process_hook_payload(
                {"hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": str(minified)}}},
                config=cfg,
            )
            self.assertEqual(res_min["decision"], "deny")

            # 4. File slightly over 200 lines (e.g. 222 lines, ~8 KB <= 16 KB) -> allowed whole without 22-line chop
            readme_222 = Path(tmp) / "README.md"
            readme_222.write_text("\n".join(f"Line {i}: documentation text" for i in range(222)), encoding="utf-8")
            res_222 = process_hook_payload(
                {"hookEventName": "PreToolUse", "toolCall": {"name": "read_file", "args": {"Path": str(readme_222), "StartLine": 1, "EndLine": 250}}},
                config=cfg,
            )
            self.assertEqual(res_222, {"decision": "allow"})

            # 5. Default Config uses 240 lines with 16 KB byte cap
            default_cfg = Config(data_dir=Path(tmp))
            self.assertEqual(default_cfg.guard_read_max_lines, 240)
            self.assertEqual(default_cfg.guard_read_max_bytes, 16384)

    def test_100_turn_replay_cache_integrity_checkpoint_compression_and_latency(self) -> None:
        import asyncio
        import hashlib
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp:
            pipe = MitmPipeline(mitm_dir=Path(tmp))
            pipe.frostshield_enabled = True
            pipe.frostshield_checkpoint_preslim = True
            pipe.frostshield_ground_truth = True
            pipe.frostshield_archive_tool_args = True

            sys_inst = {"parts": [{"text": f"You are a coding assistant.\nConversation ID: conv-replay-100\nCommand Working Directory: {tmp}"}]}
            tools = [{"functionDeclarations": [{"name": "write_to_file"}, {"name": "read_file"}, {"name": "run_command"}]}]
            contents: list[dict] = []
            prev_out_hashes: list[str] = []
            prev_prefix_key = ""
            rewrite_times_ms: list[float] = []
            unintended_cache_drops = 0
            hit_turns = 0

            big_code = "def step():\n    return 1\n" * 180
            big_resp = "ok row\n" * 300

            for turn in range(100):
                contents.append({"role": "user", "parts": [{"text": f"Turn {turn}: implement step_{turn}"}]})
                if turn % 3 == 0:
                    fc_name, fc_args = "write_to_file", {"TargetFile": f"src/mod_{turn}.py", "CodeContent": big_code}
                    fr_out = "wrote file ok"
                elif turn % 3 == 1:
                    fc_name, fc_args = "read_file", {"Path": f"src/read_{turn}.py"}
                    fr_out = big_resp
                else:
                    fc_name, fc_args = "run_command", {"CommandLine": "python -m pytest -q"}
                    fr_out = "10 passed in 0.4s\nCommand exited with code 0"

                contents.append(
                    {
                        "role": "model",
                        "parts": [{"functionCall": {"id": f"fc_{turn}", "name": fc_name, "args": fc_args}}],
                    }
                )
                contents.append(
                    {
                        "role": "user",
                        "parts": [{"functionResponse": {"id": f"fc_{turn}", "name": fc_name, "response": {"output": fr_out}}}],
                    }
                )
                contents.append({"role": "model", "parts": [{"text": f"Completed step {turn}."}]})

                req_payload = {
                    "model": "gemini-4-hydrogen",
                    "request": {"systemInstruction": sys_inst, "tools": tools, "contents": contents},
                }
                req_res = asyncio.run(
                    pipe.process_request(
                        host="daily-cloudcode-pa.googleapis.com",
                        path="/v1internal:streamGenerateContent?alt=sse",
                        raw_text=json.dumps(req_payload),
                    )
                )
                meta = req_res.metadata["frostbyte_req"]
                rewrite_times_ms.append(float(meta.get("rewrite_ms") or 0.0))
                self.assertFalse(meta.get("compacted"))

                out_obj = json.loads(req_res.rewritten_text) if req_res.rewritten_text else req_payload
                out_contents = out_obj["request"]["contents"]
                out_hashes = [
                    hashlib.sha256(json.dumps(m, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]
                    for m in out_contents
                ]
                # Simulate real Gemini server prefix KV cache: 95% hit if prior prefix stayed byte-identical
                prefix_match = bool(prev_out_hashes) and out_hashes[: len(prev_out_hashes)] == prev_out_hashes
                if turn > 0 and prefix_match:
                    hit_turns += 1
                prompt_tok = 10_000 + turn * 400
                cached_tok = int(prompt_tok * 0.95) if prefix_match else 0
                prev_out_hashes = out_hashes

                res_out = pipe.process_response(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent?alt=sse",
                    status_code=200,
                    headers={"content-type": "application/json"},
                    raw_content=json.dumps(
                        {
                            "response": {
                                "usageMetadata": {
                                    "promptTokenCount": prompt_tok,
                                    "cachedContentTokenCount": cached_tok,
                                    "candidatesTokenCount": 50,
                                }
                            }
                        }
                    ).encode("utf-8"),
                    metadata=req_res.metadata,
                )
                if turn > 0 and res_out.usage_entry.get("cache_drop_reason") and not meta.get("prefix_advanced"):
                    unintended_cache_drops += 1
                prev_prefix_key = out_hashes[0]

            self.assertTrue(prev_prefix_key)
            # Zero unintended cache drops on any non-prefix-advance regular turn, and >= 93% prefix-preserving turns
            self.assertEqual(unintended_cache_drops, 0)
            self.assertGreaterEqual(hit_turns / 99.0, 0.93)
            avg_rewrite_ms = sum(rewrite_times_ms) / len(rewrite_times_ms)
            self.assertLessEqual(avg_rewrite_ms, 200.0)

            # Now issue an Antigravity native checkpoint request over the 400-message history
            cp_contents = contents + [
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": (
                                "You have been working on the task described above.\n"
                                "Write a continuation summary.\n"
                                "Wrap your response in <summary></summary> tags."
                            )
                        }
                    ],
                }
            ]
            self.assertGreaterEqual(len(cp_contents), 100)
            cp_raw = json.dumps({"model": "gemini-4-hydrogen", "request": {"systemInstruction": sys_inst, "contents": cp_contents}})
            cp_res = asyncio.run(
                pipe.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:generateContent",
                    raw_text=cp_raw,
                )
            )
            self.assertIsNotNone(cp_res.rewritten_text)
            assert cp_res.rewritten_text is not None
            cp_out = json.loads(cp_res.rewritten_text)["request"]["contents"]
            cp_out_bytes = len(json.dumps(cp_out).encode("utf-8"))
            cp_raw_bytes = len(json.dumps(cp_contents).encode("utf-8"))
            compression_ratio = 1.0 - (cp_out_bytes / cp_raw_bytes)
            self.assertGreaterEqual(compression_ratio, 0.55)

            # 100% valid functionCall <-> functionResponse pairing on remaining messages
            fc_ids = [
                p["functionCall"]["id"]
                for m in cp_out
                for p in (m.get("parts") or [])
                if isinstance(p, dict) and isinstance(p.get("functionCall"), dict)
            ]
            fr_ids = [
                p["functionResponse"]["id"]
                for m in cp_out
                for p in (m.get("parts") or [])
                if isinstance(p, dict) and isinstance(p.get("functionResponse"), dict)
            ]
            self.assertEqual(fc_ids, fr_ids)

            # Ground truth accurately includes written file + command outcome and distinguishes read-only
            anchor_text = cp_out[-1]["parts"][0]["text"]
            self.assertIn("<frostbyte_verified_ground_truth>", anchor_text)
            self.assertIn("src/mod_99.py", anchor_text)
            self.assertIn("[CMD_OK]", anchor_text)
            self.assertNotIn("[VERIFIED_WRITTEN] src/read_", anchor_text)

    def test_slim_checkpoint_preserves_high_signal_model_sections(self) -> None:
        from frostbyte.generation_shaper import slim_checkpoint_contents

        structured_reply = (
            "### ROOT CAUSE\n"
            + ("Long narrative context explaining background details. " * 40)
            + "\n### EVIDENCE\n"
            + ("Verbose log excerpt line\n" * 160)
            + "\n### DECISION\nUse Windows Job Object with KILL_ON_JOB_CLOSE for sandbox cleanup.\n"
            + "\n### RISKS\nTiny race window between Popen and AssignProcessToJobObject.\n"
            + "\n### IDEAS\nAdd stdin dispatcher thread for parallel MCP ping/cancel.\n"
            + "\n### UNVERIFIED\nPOSIX killpg and flock paths not executed on Windows.\n"
        )
        contents = [
            {"role": "user", "parts": [{"text": "Audit sandbox reliability"}]},
            {"role": "model", "parts": [{"text": structured_reply}]},
        ]
        # Pad tail so message 1 is outside active tail (keep_tail_msgs=4)
        for i in range(10):
            contents.append({"role": "user", "parts": [{"text": f"Turn {i} " + ("x" * 2500)}]})
            contents.append({"role": "model", "parts": [{"text": f"Ack {i} " + ("y" * 2500)}]})
        contents.append(
            {
                "role": "user",
                "parts": [{"text": "Write a continuation summary.\nWrap your response in <summary></summary> tags."}],
            }
        )

        res = slim_checkpoint_contents(
            contents,
            preslim_enabled=True,
            keep_tail_msgs=4,
            min_chars=10_000,
        )
        self.assertTrue(res["slimmed"])
        old_model_text = res["contents"][1]["parts"][0]["text"]
        self.assertLessEqual(len(old_model_text), 3700)
        self.assertIn("Windows Job Object", old_model_text)
        self.assertIn("AssignProcessToJobObject", old_model_text)
        self.assertIn("stdin dispatcher thread", old_model_text)
        self.assertIn("POSIX killpg", old_model_text)

    def test_session_truth_git_neutral_and_uncommitted_tracking(self) -> None:
        from frostbyte.session_truth import SessionTruthTracker

        with tempfile.TemporaryDirectory() as tmp:
            store = SessionTruthTracker(Path(tmp) / "session_truth.json")
            # Case 1: No git repo / no git commands at all
            no_git_contents = [
                {"role": "user", "parts": [{"text": "Create app.py"}]},
                {
                    "role": "model",
                    "parts": [{"functionCall": {"id": "w1", "name": "write_file", "args": {"Path": "app.py"}}}],
                },
                {
                    "role": "user",
                    "parts": [{"functionResponse": {"id": "w1", "name": "write_file", "response": {"output": "ok"}}}],
                },
            ]
            store.observe_request("no-git-sess", no_git_contents)
            anchor_no_git = store.render_anchor_block("no-git-sess")
            self.assertIn("[VERIFIED_WRITTEN] app.py", anchor_no_git)
            self.assertIn("GIT_STATUS: no git commands observed", anchor_no_git)
            self.assertNotIn("WRITES_SINCE_LAST_COMMIT", anchor_no_git)

            # Case 2: Git activity present + write after commit -> flagged UNCOMMITTED
            git_contents = [
                {"role": "user", "parts": [{"text": "Commit and then edit b.py"}]},
                {
                    "role": "model",
                    "parts": [
                        {"functionCall": {"id": "c1", "name": "run_command", "args": {"CommandLine": "git commit -m 'init'"}}},
                        {"functionCall": {"id": "w2", "name": "edit_file", "args": {"Path": "src/b.py"}}},
                    ],
                },
                {
                    "role": "user",
                    "parts": [
                        {"functionResponse": {"id": "c1", "name": "run_command", "response": {"output": "[main 1234567] init"}}},
                        {"functionResponse": {"id": "w2", "name": "edit_file", "response": {"output": "ok"}}},
                    ],
                },
            ]
            store.observe_request("git-sess", git_contents)
            anchor_git = store.render_anchor_block("git-sess")
            self.assertIn("WRITES_SINCE_LAST_COMMIT", anchor_git)
            self.assertIn("[UNCOMMITTED] src/b.py", anchor_git)

            # Case 3: Subsequent git commit clears UNCOMMITTED list
            git_commit_after = git_contents + [
                {
                    "role": "model",
                    "parts": [{"functionCall": {"id": "c2", "name": "run_command", "args": {"CommandLine": "git commit -m 'save b'"}}}],
                },
                {
                    "role": "user",
                    "parts": [{"functionResponse": {"id": "c2", "name": "run_command", "response": {"output": "[main 89abcde] save b"}}}],
                },
            ]
            store.observe_request("git-sess", git_commit_after)
            anchor_clean = store.render_anchor_block("git-sess")
            self.assertNotIn("WRITES_SINCE_LAST_COMMIT", anchor_clean)
            self.assertIn("[VERIFIED_WRITTEN] src/b.py", anchor_clean)

    def test_native_compact_epoch_memory_bridge_byte_stable_across_turns_and_restart(self) -> None:
        import asyncio
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp:
            mitm_dir = Path(tmp) / "mitm"
            pipe = MitmPipeline(mitm_dir=mitm_dir)
            pipe.auto_compact = False
            pipe.frostshield_enabled = True
            sys_inst = {"parts": [{"text": f"You are an engineer.\nCommand Working Directory: {tmp}"}]}
            pre_contents = [
                {
                    "role": "user",
                    "parts": [{"text": "[FrostByte Mini-Team | fb_sid=epoch-bridge-test]\nJangan sentuh gemini-web2api/. Perbaiki timeout sandbox tanpa commit."}],
                },
                {
                    "role": "model",
                    "parts": [
                        {
                            "text": (
                                "Keputusan: gunakan Windows Job Object di src/frostbyte/sandbox.py.\n"
                                "Hasil verifikasi: 54 passed in 1.22s.\n"
                                "TODO: Perubahan belum di-commit; tunggu konfirmasi pemilik."
                            )
                        }
                    ],
                },
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": (
                                "You have been working on the task described above.\n"
                                "Write a continuation summary.\n"
                                "Wrap your response in <summary></summary> tags."
                            )
                        }
                    ],
                },
            ]
            cp_raw = json.dumps(
                {
                    "model": "gemini-3.5-flash-lite",
                    "request": {"systemInstruction": sys_inst, "contents": pre_contents},
                }
            )
            asyncio.run(
                pipe.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent",
                    raw_text=cp_raw,
                )
            )

            # Post-compact Turn 1 (n=3)
            summary_msg0 = {
                "role": "user",
                "parts": [
                    {
                        "text": (
                            "# Resuming from a compaction\n"
                            "This summary was generated at 2026-12-21T11:06:38+07:00.\n"
                            "Working tree clean."
                        )
                    }
                ],
            }
            turn1_contents = [
                summary_msg0,
                {"role": "model", "parts": [{"text": "Ready."}]},
                {"role": "user", "parts": [{"text": "[FrostByte Mini-Team | fb_sid=epoch-bridge-test]\nLanjutkan audit"}]},
            ]
            t1_raw = json.dumps(
                {
                    "model": "gemini-4-neon-medium",
                    "request": {"systemInstruction": sys_inst, "contents": turn1_contents},
                }
            )
            # A new anonymous session in the same workspace must NOT inherit the checkpoint.
            anonymous = MitmPipeline(mitm_dir=mitm_dir)
            anonymous.auto_compact = False
            anonymous.frostshield_enabled = True
            anon_raw = t1_raw.replace("[FrostByte Mini-Team | fb_sid=epoch-bridge-test]", "")
            anon_res = asyncio.run(anonymous.process_request(
                host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent", raw_text=anon_raw,
            ))
            anon_msg0 = json.loads(anon_res.rewritten_text or anon_raw)["request"]["contents"][0]["parts"][0]["text"]
            self.assertNotIn("[FROSTBYTE_EPOCH_MEMORY", anon_msg0)
            self.assertNotIn("Windows Job Object", anon_msg0)
            t1_res = asyncio.run(
                pipe.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent",
                    raw_text=t1_raw,
                )
            )
            self.assertIsNotNone(t1_res.rewritten_text)
            assert t1_res.rewritten_text is not None
            t1_msg0 = json.loads(t1_res.rewritten_text)["request"]["contents"][0]["parts"][0]["text"]
            self.assertIn("[FROSTBYTE_EPOCH_MEMORY", t1_msg0)
            self.assertIn("Windows Job Object", t1_msg0)
            self.assertIn("gemini-web2api", t1_msg0)
            self.assertIn("Perubahan belum di-commit", t1_msg0)

            # Post-compact Turn 2 (n=5) -> msg0 MUST be byte-identical for prefix cache hit
            turn2_contents = turn1_contents + [
                {"role": "model", "parts": [{"text": "Checking..."}]},
                {"role": "user", "parts": [{"text": "Status?"}]},
            ]
            t2_raw = json.dumps(
                {
                    "model": "gemini-4-neon-medium",
                    "request": {"systemInstruction": sys_inst, "contents": turn2_contents},
                }
            )
            t2_res = asyncio.run(
                pipe.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent",
                    raw_text=t2_raw,
                )
            )
            self.assertIsNotNone(t2_res.rewritten_text)
            assert t2_res.rewritten_text is not None
            t2_msg0 = json.loads(t2_res.rewritten_text)["request"]["contents"][0]["parts"][0]["text"]
            self.assertEqual(t1_msg0, t2_msg0)

            # Simulated proxy restart -> new MitmPipeline instance MUST produce byte-identical msg0
            pipe2 = MitmPipeline(mitm_dir=mitm_dir)
            pipe2.auto_compact = False
            pipe2.frostshield_enabled = True
            t3_res = asyncio.run(
                pipe2.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent",
                    raw_text=t2_raw,
                )
            )
            self.assertIsNotNone(t3_res.rewritten_text)
            assert t3_res.rewritten_text is not None
            t3_msg0 = json.loads(t3_res.rewritten_text)["request"]["contents"][0]["parts"][0]["text"]
            self.assertEqual(t1_msg0, t3_msg0)

    def test_slim_checkpoint_preserves_old_non_text_parts(self) -> None:
        from frostbyte.generation_shaper import slim_checkpoint_contents

        contents: list[dict] = [
            {
                "role": "user",
                "parts": [
                    {"text": "Inspect this diagram and PDF"},
                    {"inlineData": {"mimeType": "image/png", "data": "A" * 40_000}},
                    {
                        "fileData": {"mimeType": "application/pdf", "fileUri": "gs://bucket/spec.pdf"},
                        "thoughtSignature": "sig-old",
                    },
                ],
            },
            {"role": "model", "parts": [{"text": "Noted. " + ("x" * 6_000)}]},
        ]
        for idx in range(18):
            contents.append({"role": "user", "parts": [{"text": f"Turn {idx} " + ("u" * 1_500)}]})
            contents.append({"role": "model", "parts": [{"text": f"Reply {idx} " + ("m" * 1_500)}]})
        contents.append(
            {
                "role": "user",
                "parts": [
                    {
                        "text": (
                            "You have been working on the task described above.\n"
                            "Write a continuation summary.\n"
                            "Wrap your response in <summary></summary> tags."
                        )
                    }
                ],
            }
        )
        res = slim_checkpoint_contents(
            contents,
            preslim_enabled=True,
            keep_tail_msgs=6,
            min_chars=20_000,
        )
        self.assertTrue(res["slimmed"])
        first_parts = res["contents"][0]["parts"]
        self.assertTrue(any(p.get("text") == "[attachment omitted: image/png]" for p in first_parts))
        file_parts = [p for p in first_parts if isinstance(p.get("fileData"), dict)]
        self.assertEqual(len(file_parts), 1)
        self.assertEqual(file_parts[0]["fileData"]["fileUri"], "gs://bucket/spec.pdf")
        self.assertNotIn("thoughtSignature", file_parts[0])

    def test_native_compact_epoch_memory_blocks_cross_workspace_leak_and_defers_epoch(self) -> None:
        import asyncio
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp:
            mitm_dir = Path(tmp) / "mitm"
            epoch_file = Path(tmp) / "cache" / "read_sessions" / "_compact_epoch.json"
            pipe = MitmPipeline(mitm_dir=mitm_dir)
            pipe.auto_compact = False
            pipe.frostshield_enabled = True
            sys_a = {"parts": [{"text": "Command Working Directory: d:/repo-alpha\nYou are an engineer."}]}
            sys_b = {"parts": [{"text": "Command Working Directory: d:/repo-beta\nYou are an engineer."}]}
            pre_contents = [
                {
                    "role": "user",
                    "parts": [{"text": "Jangan sentuh secrets.json. Perbaiki parser alpha."}],
                },
                {
                    "role": "model",
                    "parts": [{"text": "Keputusan: gunakan parser alpha di src/alpha.py."}],
                },
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": (
                                "You have been working on the task described above.\n"
                                "Write a continuation summary.\n"
                                "Wrap your response in <summary></summary> tags."
                            )
                        }
                    ],
                },
            ]
            cp_raw = json.dumps(
                {
                    "model": "gemini-3.5-flash-lite",
                    "request": {"systemInstruction": sys_a, "contents": pre_contents},
                }
            )
            cp_outcome = asyncio.run(
                pipe.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent",
                    raw_text=cp_raw,
                )
            )
            # Epoch must NOT be recorded before upstream responds 200
            self.assertFalse(epoch_file.exists())

            # HTTP 500 -> still must NOT record compaction epoch
            pipe.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent",
                status_code=500,
                raw_content=b"{}",
                metadata=cp_outcome.metadata,
            )
            self.assertFalse(epoch_file.exists())

            # HTTP 200 -> records compaction epoch
            pipe.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent",
                status_code=200,
                raw_content=b"{}",
                metadata=cp_outcome.metadata,
            )
            self.assertTrue(epoch_file.exists())

            # Post-compact Turn 1 in DIFFERENT workspace (repo-beta) must NOT receive repo-alpha's memory
            summary_msg0 = {
                "role": "user",
                "parts": [
                    {
                        "text": (
                            "# Resuming from a compaction\n"
                            "This summary was generated at 2026-12-23T11:25:00+07:00.\n"
                            "Working on repo-beta."
                        )
                    }
                ],
            }
            beta_raw = json.dumps(
                {
                    "model": "gemini-4-neon-medium",
                    "request": {
                        "systemInstruction": sys_b,
                        "contents": [
                            summary_msg0,
                            {"role": "model", "parts": [{"text": "Ready."}]},
                            {"role": "user", "parts": [{"text": "Lanjutkan beta"}]},
                        ],
                    },
                }
            )
            beta_res = asyncio.run(
                pipe.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent",
                    raw_text=beta_raw,
                )
            )
            beta_out = json.loads(beta_res.rewritten_text) if beta_res.rewritten_text else json.loads(beta_raw)
            beta_msg0 = beta_out["request"]["contents"][0]["parts"][0]["text"]
            self.assertNotIn("[FROSTBYTE_EPOCH_MEMORY", beta_msg0)
            self.assertNotIn("src/alpha.py", beta_msg0)


if __name__ == "__main__":
    unittest.main()
