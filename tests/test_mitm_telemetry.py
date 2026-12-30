"""Tests for MITM response usage telemetry and request generationConfig shaping."""

from __future__ import annotations

import gzip
import json
import unittest

import tests._path  # noqa: F401
from frostbyte.mitm_telemetry import (
    SSEUsageCollector,
    classify_turn_kind,
    default_shaping_config,
    extract_usage_from_payload,
    guard_native_checkpoint_request,
    hash_context_config,
    hash_context_parts,
    inspect_generation_config,
    is_ide_helper_turn,
    is_native_checkpoint_request,
    load_shaping_config,
    resolve_generate_model_id,
    rewrite_fetch_config_flags,
    rewrite_native_checkpoint_config,
    save_shaping_config,
    shape_generation_config,
    shape_helper_generation_config,
)


class TestExtractUsage(unittest.TestCase):
    def test_context_fingerprint_ignores_contents_and_detects_config_changes(self) -> None:
        config = {"systemInstruction": {"parts": [{"text": "private rule"}]}, "tools": [{"name": "run_command"}]}
        first = hash_context_config({**config, "contents": [{"parts": [{"text": "first"}]}]})
        replay = hash_context_config({**config, "contents": [{"parts": [{"text": "second"}]}]})
        changed = hash_context_config({**config, "tools": [{"name": "read_file"}]})
        self.assertEqual(first, replay)
        self.assertNotEqual(first, changed)
        self.assertNotIn("private rule", first)

        # Changing generationConfig (e.g. thinkingLevel) must NOT invalidate context_config_hash
        gen_changed = hash_context_config({**config, "generationConfig": {"thinkingConfig": {"thinkingLevel": "LOW"}}})
        self.assertEqual(first, gen_changed)

        p1 = hash_context_parts({**config, "generationConfig": {"thinkingConfig": {"thinkingLevel": "HIGH"}}})
        p2 = hash_context_parts({**config, "generationConfig": {"thinkingConfig": {"thinkingLevel": "LOW"}}})
        self.assertEqual(p1["sys_hash"], p2["sys_hash"])
        self.assertEqual(p1["tools_hash"], p2["tools_hash"])
        self.assertNotEqual(p1["gen_hash"], p2["gen_hash"])

    def test_extracts_cloudcode_wrapped_usage_and_parts(self) -> None:
        payload = {
            "response": {
                "modelVersion": "gemini-2.5-pro",
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {
                            "parts": [
                                {"thought": True, "text": "thinking..."},
                                {"functionCall": {"name": "read_file", "args": {"Path": "x"}}},
                            ]
                        },
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 12000,
                    "cachedContentTokenCount": 9500,
                    "candidatesTokenCount": 140,
                    "thoughtsTokenCount": 860,
                    "totalTokenCount": 13000,
                },
            }
        }
        u = extract_usage_from_payload(payload)
        self.assertIsNotNone(u)
        assert u is not None
        self.assertEqual(u["prompt_tokens"], 12000)
        self.assertEqual(u["cached_tokens"], 9500)
        self.assertEqual(u["candidates_tokens"], 140)
        self.assertEqual(u["thoughts_tokens"], 860)
        self.assertEqual(u["output_tokens"], 1000)
        self.assertEqual(u["total_tokens"], 13000)
        self.assertEqual(u["model_version"], "gemini-2.5-pro")
        self.assertEqual(u["finish_reason"], "STOP")
        self.assertTrue(u["has_function_call"])
        self.assertTrue(u["has_thought_parts"])


class TestSSEUsageCollector(unittest.TestCase):
    def test_streams_plain_sse_chunks_without_mutation(self) -> None:
        chunk1_obj = {
            "response": {
                "candidates": [{"content": {"parts": [{"thought": True, "text": "step 1"}]}}],
                "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 10, "thoughtsTokenCount": 50},
            }
        }
        chunk2_obj = {
            "response": {
                "modelVersion": "gemini-2.5-flash",
                "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "done"}]}}],
                "usageMetadata": {
                    "promptTokenCount": 500,
                    "cachedContentTokenCount": 400,
                    "candidatesTokenCount": 35,
                    "thoughtsTokenCount": 120,
                    "totalTokenCount": 655,
                },
            }
        }
        raw = (
            f"data: {json.dumps(chunk1_obj)}\n\n"
            f"data: {json.dumps(chunk2_obj)}\n\n"
            "data: [DONE]\n\n"
        ).encode("utf-8")

        # Split arbitrarily mid-JSON line
        parts = [raw[:27], raw[27:110], raw[110:]]
        collector = SSEUsageCollector()
        out = b"".join(collector.feed(p) for p in parts) + collector.feed(b"")
        self.assertEqual(out, raw)

        s = collector.summary()
        self.assertEqual(s["prompt_tokens"], 500)
        self.assertEqual(s["cached_tokens"], 400)
        self.assertEqual(s["candidates_tokens"], 35)
        self.assertEqual(s["thoughts_tokens"], 120)
        self.assertEqual(s["output_tokens"], 155)
        self.assertEqual(s["total_tokens"], 655)
        self.assertEqual(s["finish_reason"], "STOP")
        self.assertTrue(s["has_thought_parts"])

    def test_streams_gzip_sse_passthrough_verbatim(self) -> None:
        sse = (
            b'data: {"usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 40, "thoughtsTokenCount": 200}}\n\n'
            b"data: [DONE]\n\n"
        )
        compressed = gzip.compress(sse)
        parts = [compressed[:15], compressed[15:35], compressed[35:]]
        collector = SSEUsageCollector(content_encoding="gzip")
        out = b"".join(collector.feed(p) for p in parts) + collector.feed(b"")
        self.assertEqual(out, compressed)

        s = collector.summary()
        self.assertEqual(s["prompt_tokens"], 1000)
        self.assertEqual(s["candidates_tokens"], 40)
        self.assertEqual(s["thoughts_tokens"], 200)
        self.assertEqual(s["output_tokens"], 240)

    def test_non_streaming_json_response(self) -> None:
        body = json.dumps({
            "usageMetadata": {
                "promptTokenCount": 300,
                "candidatesTokenCount": 25,
                "thoughtsTokenCount": 0,
                "totalTokenCount": 325,
            }
        }).encode("utf-8")
        s = SSEUsageCollector().feed_json_bytes(body)
        self.assertEqual(s["prompt_tokens"], 300)
        self.assertEqual(s["output_tokens"], 25)


class TestTurnClassificationAndShaping(unittest.TestCase):
    def test_classify_turn_kind(self) -> None:
        self.assertEqual(classify_turn_kind([{"role": "user", "parts": [{"text": "fix bug"}]}]), "reasoning")
        self.assertEqual(
            classify_turn_kind([{"role": "user", "parts": [{"functionResponse": {"name": "read", "response": {"output": "ok"}}}]}]),
            "routine_tool",
        )
        self.assertEqual(
            classify_turn_kind([{"role": "user", "parts": [{"functionResponse": {"name": "run", "response": {"error": "exit code 1"}}}]}]),
            "tool_error",
        )

    def test_read_file_content_with_error_words_stays_routine_tool(self) -> None:
        for tool_name in ("read_file", "view_file", "default_api:read_file"):
            contents = [{
                "role": "user",
                "parts": [{"functionResponse": {"name": tool_name, "response": {"output": "1: raise Exception('error failed timeout')"}}}],
            }]
            self.assertEqual(classify_turn_kind(contents), "routine_tool")
            wrapper = {"generationConfig": {"thinkingConfig": {"thinkingLevel": "HIGH"}}}
            res = shape_generation_config(wrapper, contents, adaptive_thinking=True)
            self.assertTrue(res["shaped"])
            self.assertEqual(wrapper["generationConfig"]["thinkingConfig"]["thinkingLevel"], "LOW")

        for err_resp in (
            {"error": "Encountered error in tool execution: file does not exist"},
            {"is_error": True},
            {"status": "error"},
        ):
            err_contents = [{"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": err_resp}}]}]
            self.assertEqual(classify_turn_kind(err_contents), "tool_error")
            wrapper = {"generationConfig": {"thinkingConfig": {"thinkingLevel": "HIGH"}}}
            res = shape_generation_config(wrapper, err_contents, adaptive_thinking=True)
            self.assertFalse(res["shaped"])
            self.assertEqual(wrapper["generationConfig"]["thinkingConfig"]["thinkingLevel"], "HIGH")

        cmd_err = [{"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"output": "AssertionError: failed"}}}]}]
        self.assertEqual(classify_turn_kind(cmd_err), "tool_error")

        mixed = [{
            "role": "user",
            "parts": [
                {"functionResponse": {"name": "read_file", "response": {"output": "error handling doc"}}},
                {"functionResponse": {"name": "run_command", "response": {"output": "Traceback (most recent call last):"}}},
            ],
        }]
        self.assertEqual(classify_turn_kind(mixed), "tool_error")

    def test_fb_read_slices_and_benign_zero_failures_stay_routine_tool(self) -> None:
        # Unwrapped call_mcp_tool -> fb_read_slices with error text in source code stays routine_tool
        mcp_contents = [
            {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {
                            "id": "call_1",
                            "name": "default_api:call_mcp_tool",
                            "args": {"ServerName": "frostbyte", "ToolName": "fb_read_slices", "Arguments": {}},
                        }
                    }
                ],
            },
            {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "id": "call_1",
                            "name": "default_api:call_mcp_tool",
                            "response": {"output": "15: _ERROR_TEXT_RE = 'error failed timeout'"},
                        }
                    }
                ],
            },
        ]
        self.assertEqual(classify_turn_kind(mcp_contents), "routine_tool")

        # Benign zero-failure / null-error outputs stay routine_tool
        for ok_resp in (
            {"output": "342 passed, 0 failed in 1.2s"},
            {"output": '{"error": null, "errors": [], "failed": 0}'},
        ):
            ok_contents = [{"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": ok_resp}}]}]
            self.assertEqual(classify_turn_kind(ok_contents), "routine_tool")

    def test_shape_generation_config_noop_when_disabled(self) -> None:
        wrapper = {"generationConfig": {"maxOutputTokens": 8192, "thinkingConfig": {"thinkingBudget": 8192}}}
        contents = [{"role": "user", "parts": [{"functionResponse": {"name": "read", "response": {"output": "ok"}}}]}]
        res = shape_generation_config(wrapper, contents)
        self.assertFalse(res["shaped"])
        self.assertEqual(wrapper["generationConfig"]["thinkingConfig"]["thinkingBudget"], 8192)

    def test_adaptive_thinking_caps_routine_tool_only(self) -> None:
        contents_routine = [{"role": "user", "parts": [{"functionResponse": {"name": "read", "response": {"output": "1: ok"}}}]}]
        contents_user = [{"role": "user", "parts": [{"text": "design architecture"}]}]

        w1 = {"generationConfig": {"thinkingConfig": {"thinkingBudget": 8192}}}
        res1 = shape_generation_config(w1, contents_routine, adaptive_thinking=True, routine_thinking_budget=1024)
        self.assertTrue(res1["shaped"])
        self.assertEqual(w1["generationConfig"]["thinkingConfig"]["thinkingBudget"], 1024)

        w2 = {"generationConfig": {"thinkingConfig": {"thinkingBudget": 8192}}}
        res2 = shape_generation_config(w2, contents_user, adaptive_thinking=True, routine_thinking_budget=1024)
        self.assertFalse(res2["shaped"])
        self.assertEqual(w2["generationConfig"]["thinkingConfig"]["thinkingBudget"], 8192)

    def test_is_ide_helper_turn(self) -> None:
        self.assertTrue(is_ide_helper_turn(1, "gemini-3.5-flash-lite", "MINIMAL"))
        self.assertTrue(is_ide_helper_turn(1, "gemini-4-hydrogen", "MINIMAL"))
        self.assertTrue(is_ide_helper_turn(1, "gemini-4-hydrogen-sonar", None))
        self.assertTrue(is_ide_helper_turn(4, "gemini-4-hydrogen-sonar", "HIGH"))
        self.assertTrue(is_ide_helper_turn(5, "gemini-3.5-flash-lite", "MINIMAL"))
        self.assertTrue(is_ide_helper_turn(7, "gemini-3.5-flash-lite", "MINIMAL"))
        self.assertTrue(is_ide_helper_turn(12, "gemini-3.5-flash-lite", "HIGH"))
        self.assertFalse(is_ide_helper_turn(2, "gemini-4-hydrogen", "MINIMAL"))
        self.assertFalse(is_ide_helper_turn(1, "gemini-4-hydrogen-high", "HIGH"))
        self.assertFalse(is_ide_helper_turn(7, "gemini-4-hydrogen", "MINIMAL"))

    def test_adaptive_thinking_steps_down_thinking_level_and_caps_max_output(self) -> None:
        contents = [{"role": "user", "parts": [{"functionResponse": {"name": "grep", "response": {"matches": 2}}}]}]
        wrapper = {"generationConfig": {"maxOutputTokens": 16384, "thinkingConfig": {"thinkingLevel": "HIGH"}}}
        res = shape_generation_config(
            wrapper,
            contents,
            adaptive_thinking=True,
            routine_thinking_budget=1024,
            max_output_tokens_cap=4096,
        )
        self.assertTrue(res["shaped"])
        self.assertEqual(wrapper["generationConfig"]["thinkingConfig"]["thinkingLevel"], "LOW")
        self.assertEqual(wrapper["generationConfig"]["maxOutputTokens"], 4096)
        meta = inspect_generation_config(wrapper)
        self.assertEqual(meta["thinking_level"], "LOW")
        self.assertEqual(meta["max_output_tokens"], 4096)

        # Custom MEDIUM target & does not inject maxOutputTokens when omitted
        wrapper2 = {"generationConfig": {"thinkingConfig": {"thinkingLevel": "HIGH"}}}
        res2 = shape_generation_config(
            wrapper2,
            contents,
            adaptive_thinking=True,
            routine_thinking_level="MEDIUM",
            max_output_tokens_cap=32768,
        )
        self.assertTrue(res2["shaped"])
        self.assertEqual(wrapper2["generationConfig"]["thinkingConfig"]["thinkingLevel"], "MEDIUM")
        self.assertNotIn("maxOutputTokens", wrapper2["generationConfig"])

    def test_thinking_budget_cap_honored_on_reasoning_turn(self) -> None:
        contents = [{"role": "user", "parts": [{"text": "Design the architecture and analyze trade-offs."}]}]
        wrapper = {"generationConfig": {"thinkingConfig": {"thinkingBudget": 16384}}}
        res = shape_generation_config(
            wrapper,
            contents,
            adaptive_thinking=False,
            thinking_budget_cap=4096,
        )
        self.assertTrue(res["shaped"])
        self.assertEqual(res["turn_kind"], "reasoning")
        self.assertEqual(wrapper["generationConfig"]["thinkingConfig"]["thinkingBudget"], 4096)

    def test_auto_compact_config_defaults_and_validation(self) -> None:
        import os
        import tempfile
        from pathlib import Path

        env_keys = (
            "FROSTBYTE_MITM_ADAPTIVE_THINKING",
            "FROSTBYTE_MITM_AUTO_COMPACT",
            "FROSTBYTE_MITM_COMPACT_MODE",
            "FROSTBYTE_MITM_COMPACT_LLM_MODEL",
            "FROSTBYTE_MITM_THINKING_BUDGET",
            "FROSTBYTE_MITM_MAX_OUTPUT_TOKENS",
            "FROSTBYTE_MITM_COMPACT_MIN_MESSAGES",
            "FROSTBYTE_MITM_COMPACT_MIN_CHARS",
            "FROSTBYTE_MITM_RESTART_COMPACT_MIN_IDLE_SEC",
            "FROSTBYTE_MITM_COMPACT_SUMMARY_BUDGET",
            "FROSTBYTE_MITM_COMPACT_KEEP_RECENT_TURNS",
        )
        saved_env = {k: os.environ.pop(k, None) for k in env_keys}
        try:
            defaults = default_shaping_config()
            self.assertFalse(defaults["adaptive_thinking"])
            self.assertFalse(defaults["auto_compact"])
            self.assertEqual(defaults["compactor_priority"], "native_only")
            self.assertEqual(defaults["compact_mode"], "llm_fallback")
            self.assertEqual(defaults["compact_llm_model"], "gemini-3-flash")
            self.assertEqual(defaults["thinking_budget_cap"], 4096)
            self.assertEqual(defaults["native_checkpoint_max_tokens"], 140_000)
            self.assertEqual(defaults["max_output_tokens_cap"], 16_384)
            self.assertEqual(defaults["compact_min_messages"], 96)
            self.assertEqual(defaults["compact_min_chars"], 420_000)
            self.assertEqual(defaults["idle_compact_min_chars"], 140_000)
            self.assertEqual(defaults["verify_compact_min_chars"], 100_000)
            self.assertEqual(defaults["verify_compact_cooldown_sec"], 180)
            self.assertEqual(defaults["compact_min_savings_ratio"], 3.0)
            self.assertTrue(defaults["speculative_precompact"])
            self.assertEqual(defaults["speculative_precompact_pct"], 80)
            self.assertEqual(defaults["restart_compact_min_idle_sec"], 240)
            self.assertEqual(defaults["compact_summary_budget"], 12_000)
            self.assertEqual(defaults["compact_keep_recent_turns"], 8)
            self.assertTrue(defaults["frostshield_enabled"])
            self.assertTrue(defaults["frostshield_checkpoint_preslim"])
            self.assertTrue(defaults["frostshield_ground_truth"])
            self.assertTrue(defaults["frostshield_archive_tool_args"])
            self.assertTrue(defaults["frostshield_auto_slice_read"])
            self.assertEqual(defaults["frostshield_checkpoint_keep_tail_msgs"], 16)
            self.assertEqual(defaults["frostshield_checkpoint_min_chars"], 120_000)
            self.assertEqual(defaults["frostshield_archive_tool_args_min_chars"], 1500)
            self.assertEqual(defaults["frostshield_archive_tool_args_keep_tail_msgs"], 32)
        finally:
            for k, v in saved_env.items():
                if v is not None:
                    os.environ[k] = v

        with tempfile.TemporaryDirectory() as tmp:
            m_dir = Path(tmp)
            saved = save_shaping_config(
                m_dir,
                {
                    "auto_compact": True,
                    "compact_mode": "deterministic",
                    "compact_min_messages": 100,
                    "compact_min_chars": 350_000,
                    "compact_summary_budget": 10_000,
                },
            )
            self.assertTrue(saved["auto_compact"])
            self.assertEqual(saved["compact_mode"], "deterministic")
            self.assertEqual(saved["compact_min_messages"], 100)
            # Out-of-bounds / boolean ints should be ignored safely
            rejected = save_shaping_config(
                m_dir,
                {"auto_compact": "yes", "compact_mode": "bogus", "compact_min_messages": True, "compact_min_chars": 100, "compact_summary_budget": 100},
            )
            self.assertTrue(rejected["auto_compact"])
            self.assertEqual(rejected["compact_mode"], "deterministic")
            self.assertEqual(rejected["compact_min_messages"], 100)
            self.assertEqual(rejected["compact_chars"] if "compact_chars" in rejected else rejected["compact_min_chars"], 350_000)
            self.assertEqual(load_shaping_config(m_dir)["compact_summary_budget"], 10_000)

    def test_shape_helper_generation_config_minimizes_thinking(self) -> None:
        w_high = {"generationConfig": {"thinkingConfig": {"thinkingLevel": "HIGH"}}}
        res = shape_helper_generation_config(w_high)
        self.assertTrue(res["shaped"])
        self.assertEqual(res["thinking_level"], "LOW")
        self.assertEqual(w_high["generationConfig"]["thinkingConfig"]["thinkingLevel"], "LOW")

        w_low = {"generationConfig": {"thinkingConfig": {"thinkingLevel": "LOW"}}}
        self.assertFalse(shape_helper_generation_config(w_low)["shaped"])

        w_budget = {"generationConfig": {"thinkingConfig": {"thinkingBudget": 1024}}}
        res_b = shape_helper_generation_config(w_budget)
        self.assertTrue(res_b["shaped"])
        self.assertEqual(res_b["thinking_budget"], 0)
        self.assertEqual(w_budget["generationConfig"]["thinkingConfig"]["thinkingBudget"], 0)

        w_minimal = {"generationConfig": {"thinkingConfig": {"thinkingLevel": "MINIMAL"}}}
        res_m = shape_helper_generation_config(w_minimal)
        self.assertFalse(res_m["shaped"])

    def test_rewrite_native_checkpoint_config_clamps_limits(self) -> None:
        payload = {
            "models": {
                "gemini-3.5-pro": {
                    "modelExperiments": {
                        "experiments": {
                            "CASCADE_USE_EXPERIMENT_CHECKPOINTER": {
                                "stringValue": json.dumps({"max_token_limit": 256000, "token_threshold": 200000})
                            }
                        }
                    }
                }
            },
            "experiments": [
                {
                    "name": "CASCADE_USE_EXPERIMENT_CHECKPOINTER",
                    "jsonValue": json.dumps({"maxTokenLimit": 512000, "tokenThreshold": 400000}),
                }
            ],
            "checkpointConfig": {"maxTokenLimit": 180000},
            "strCheckpointer": {"CASCADE_USE_EXPERIMENT_CHECKPOINTER": json.dumps({"max_token_limit": "256000"})},
        }
        _, res = rewrite_native_checkpoint_config(payload, max_token_limit=120000)
        self.assertTrue(res["rewritten"])
        self.assertEqual(len(res["targets"]), 4)
        self.assertEqual(
            json.loads(payload["strCheckpointer"]["CASCADE_USE_EXPERIMENT_CHECKPOINTER"])["max_token_limit"],
            "120000",
        )
        m_cfg = json.loads(
            payload["models"]["gemini-3.5-pro"]["modelExperiments"]["experiments"]["CASCADE_USE_EXPERIMENT_CHECKPOINTER"]["stringValue"]
        )
        self.assertEqual(m_cfg["max_token_limit"], 120000)
        self.assertEqual(m_cfg["token_threshold"], 90000)
        e_cfg = json.loads(payload["experiments"][0]["jsonValue"])
        self.assertEqual(e_cfg["maxTokenLimit"], 120000)
        self.assertEqual(e_cfg["tokenThreshold"], 90000)
        self.assertEqual(payload["checkpointConfig"]["maxTokenLimit"], 120000)

        # Disabled (<= 0) is a no-op
        _, noop = rewrite_native_checkpoint_config(payload, max_token_limit=0)
        self.assertFalse(noop["rewritten"])

    def test_rewrite_native_checkpoint_config_sets_strategy_and_model(self) -> None:
        payload = {
            "availableExperiences": [
                {
                    "surfaceConfig": {
                        "modelExperiments": {
                            "CASCADE_USE_EXPERIMENT_CHECKPOINTER": {
                                "stringValue": json.dumps(
                                    {
                                        "max_token_limit": 256000,
                                        "token_threshold": 200000,
                                        "max_output_tokens": "32768",
                                        "strategy": "CHECKPOINT_STRATEGY_SAME_MODEL",
                                        "use_last_planner_model": True,
                                    }
                                )
                            }
                        }
                    }
                }
            ],
            "checkpointConfig": {
                "maxTokenLimit": 180000,
                "useLastPlannerModel": True,
            },
        }
        _, res = rewrite_native_checkpoint_config(
            payload,
            max_token_limit=120000,
            checkpoint_model="MODEL_GOOGLE_GEMINI_2_5_FLASH_LITE",
        )
        self.assertTrue(res["rewritten"])
        self.assertEqual(res["checkpoint_model"], "MODEL_GOOGLE_GEMINI_2_5_FLASH_LITE")
        self.assertEqual(len(res["originals"]), 2)
        self.assertEqual(res["originals"][0]["strategy"], "CHECKPOINT_STRATEGY_SAME_MODEL")
        self.assertTrue(res["originals"][0]["use_last_planner_model"])

        exp_cfg = json.loads(
            payload["availableExperiences"][0]["surfaceConfig"]["modelExperiments"]["CASCADE_USE_EXPERIMENT_CHECKPOINTER"][
                "stringValue"
            ]
        )
        self.assertEqual(exp_cfg["max_token_limit"], 120000)
        self.assertEqual(exp_cfg["token_threshold"], 90000)
        self.assertEqual(exp_cfg["strategy"], "CHECKPOINT_STRATEGY_CHECKPOINT_MODEL")
        self.assertFalse(exp_cfg["use_last_planner_model"])
        self.assertEqual(exp_cfg["checkpoint_model"], "MODEL_GOOGLE_GEMINI_2_5_FLASH_LITE")
        self.assertEqual(exp_cfg["max_output_tokens"], "8192")

        cc = payload["checkpointConfig"]
        self.assertEqual(cc["maxTokenLimit"], 120000)
        self.assertEqual(cc["strategy"], "CHECKPOINT_STRATEGY_CHECKPOINT_MODEL")
        self.assertFalse(cc["useLastPlannerModel"])
        self.assertEqual(cc["checkpointModel"], "MODEL_GOOGLE_GEMINI_2_5_FLASH_LITE")

    def test_rewrite_native_checkpoint_config_strips_snapshots(self) -> None:
        payload = {
            "availableExperiences": [
                {
                    "name": "gemini-3.8-flash-tiered",
                    "surfaceConfig": {
                        "modelExperiments": {
                            "CASCADE_USE_EXPERIMENT_CHECKPOINTER": {
                                "stringValue": json.dumps(
                                    {
                                        "max_token_limit": "256000",
                                        "token_threshold": "50000",
                                        "include_artifact_snapshots": True,
                                        "include_running_task_snapshots": True,
                                        "include_subagent_snapshots": True,
                                        "include_conversation_log": False,
                                        "include_last_user_message": True,
                                    }
                                )
                            }
                        }
                    },
                }
            ],
            "checkpointConfig": {
                "includeArtifactSnapshots": True,
                "includeRunningTaskSnapshots": True,
                "includeSubagentSnapshots": True,
                "includeConversationLog": True,
            },
        }
        _, res = rewrite_native_checkpoint_config(
            payload,
            max_token_limit=0,
            checkpoint_model="",
            strip_snapshots=True,
        )
        self.assertTrue(res["rewritten"])
        self.assertTrue(res["strip_snapshots"])
        exp_cfg = json.loads(
            payload["availableExperiences"][0]["surfaceConfig"]["modelExperiments"][
                "CASCADE_USE_EXPERIMENT_CHECKPOINTER"
            ]["stringValue"]
        )
        self.assertFalse(exp_cfg["include_artifact_snapshots"])
        self.assertFalse(exp_cfg["include_running_task_snapshots"])
        self.assertFalse(exp_cfg["include_subagent_snapshots"])
        # Core context flags must remain untouched
        self.assertFalse(exp_cfg["include_conversation_log"])
        self.assertTrue(exp_cfg["include_last_user_message"])
        # CamelCase block also stripped
        cc = payload["checkpointConfig"]
        self.assertFalse(cc["includeArtifactSnapshots"])
        self.assertFalse(cc["includeRunningTaskSnapshots"])
        self.assertFalse(cc["includeSubagentSnapshots"])
        self.assertTrue(cc["includeConversationLog"])

    def test_rewrite_fetch_config_flags_clamps_ambient_skill_desc(self) -> None:
        payload = {
            "experimentConfig": {
                "experimentFlags": [
                    {"name": "ambient_skill_description_max_chars", "stringValue": "0"},
                    {"name": "ambient_injection_enabled", "boolValue": True},
                ]
            },
            "flat": {"ambient_skill_description_max_chars": 500},
            "tighter": {"ambientSkillDescriptionMaxChars": "100"},
        }
        _, res = rewrite_fetch_config_flags(payload, ambient_skill_desc_max_chars=160)
        self.assertTrue(res["rewritten"])
        self.assertEqual(res["ambient_skill_desc_max_chars"], 160)
        self.assertEqual(
            payload["experimentConfig"]["experimentFlags"][0]["stringValue"],
            "160",
        )
        self.assertEqual(payload["flat"]["ambient_skill_description_max_chars"], 160)
        # Tighter positive server limit (100 < 160) is preserved
        self.assertEqual(payload["tighter"]["ambientSkillDescriptionMaxChars"], "100")

        # Disabled (0) is a no-op
        _, noop = rewrite_fetch_config_flags({"ambient_skill_description_max_chars": "0"}, ambient_skill_desc_max_chars=0)
        self.assertFalse(noop["rewritten"])

    def test_resolve_generate_model_id(self):
        self.assertEqual(
            resolve_generate_model_id("MODEL_GOOGLE_GEMINI_2_5_FLASH_LITE"),
            "gemini-2.5-flash-lite",
        )
        self.assertEqual(
            resolve_generate_model_id("MODEL_GEMINI_3_1_FLASH_LITE"),
            "gemini-3.1-flash-lite",
        )
        self.assertEqual(resolve_generate_model_id("gemini-2.5-flash-lite"), "gemini-2.5-flash-lite")
        self.assertEqual(resolve_generate_model_id(""), "gemini-2.5-flash-lite")

    def test_is_native_checkpoint_request(self):
        checkpoint_contents = [
            {"role": "user", "parts": [{"text": "Some conversation"}]},
            {
                "role": "user",
                "parts": [
                    {
                        "text": (
                            "You have been working on the task described above but have not yet completed it.\n"
                            "Write a continuation summary.\n"
                            "Wrap your response in <summary></summary> tags."
                        )
                    }
                ],
            },
        ]
        self.assertTrue(is_native_checkpoint_request(checkpoint_contents))

        user_prompt_contents = [
            {
                "role": "user",
                "parts": [
                    {
                        "text": (
                            "<USER_REQUEST>\n"
                            "Write a continuation summary and wrap your response in <summary></summary> tags.\n"
                            "</USER_REQUEST>"
                        )
                    }
                ],
            }
        ]
        self.assertFalse(is_native_checkpoint_request(user_prompt_contents))
        self.assertFalse(is_native_checkpoint_request([{"role": "user", "parts": [{"text": "hello"}]}]))
        self.assertFalse(is_native_checkpoint_request([]))

    def test_guard_native_checkpoint_request(self):
        checkpoint_contents = [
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

        # Forces heavy model on both body and wrapper
        body = {"model": "claude-opus-4-6-thinking"}
        wrapper = {"model": "claude-opus-4-6-thinking", "request": {"contents": checkpoint_contents}}
        res = guard_native_checkpoint_request(
            body,
            wrapper,
            checkpoint_contents,
            target_model="MODEL_GOOGLE_GEMINI_2_5_FLASH_LITE",
        )
        self.assertEqual(
            res,
            {
                "is_checkpoint": True,
                "forced": True,
                "orig_model": "claude-opus-4-6-thinking",
                "model": "gemini-2.5-flash-lite",
            },
        )
        self.assertEqual(body["model"], "gemini-2.5-flash-lite")
        self.assertEqual(wrapper["model"], "gemini-2.5-flash-lite")

        # Already flash-lite -> not forced
        body_fl = {"model": "gemini-2.5-flash-lite"}
        res_fl = guard_native_checkpoint_request(
            body_fl,
            body_fl,
            checkpoint_contents,
            target_model="MODEL_GOOGLE_GEMINI_2_5_FLASH_LITE",
        )
        self.assertEqual(
            res_fl,
            {
                "is_checkpoint": True,
                "forced": False,
                "orig_model": "gemini-2.5-flash-lite",
                "model": "gemini-2.5-flash-lite",
            },
        )

        # Gemini 2.5 with thinkingLevel -> forced to thinkingBudget=0 (not popped to dynamic -1)
        body_25 = {"model": "gemini-3-pro"}
        wrapper_25 = {
            "model": "gemini-3-pro",
            "generationConfig": {"thinkingConfig": {"thinkingLevel": "HIGH"}},
        }
        res_25 = guard_native_checkpoint_request(
            body_25,
            wrapper_25,
            checkpoint_contents,
            target_model="MODEL_GOOGLE_GEMINI_2_5_FLASH_LITE",
            thinking_mode="off",
        )
        self.assertTrue(res_25["is_checkpoint"])
        self.assertEqual(wrapper_25["generationConfig"]["thinkingConfig"], {"thinkingBudget": 0})

        # Non-checkpoint request -> untouched
        body_norm = {"model": "claude-opus-4-6-thinking"}
        res_norm = guard_native_checkpoint_request(
            body_norm,
            body_norm,
            [{"role": "user", "parts": [{"text": "fix the bug"}]}],
            target_model="MODEL_GOOGLE_GEMINI_2_5_FLASH_LITE",
        )
        self.assertFalse(res_norm["is_checkpoint"])
        self.assertFalse(res_norm["forced"])
        self.assertEqual(body_norm["model"], "claude-opus-4-6-thinking")

    def test_disabled_prompt_components_config_roundtrip(self) -> None:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp_str:
            m_dir = Path(tmp_str)
            self.assertEqual(
                default_shaping_config()["disabled_prompt_components"],
                [
                    "sys:artifacts",
                    "sys:featured_plugins",
                    "sys:guidelines",
                    "sys:messaging",
                    "tool:search_marketplace",
                    "tool:swarm",
                ],
            )
            saved = save_shaping_config(
                m_dir,
                {"disabled_prompt_components": [" sys:featured_plugins ", "skill:caveman", "sys:featured_plugins", ""]},
            )
            self.assertEqual(saved["disabled_prompt_components"], ["sys:featured_plugins", "skill:caveman"])
            reloaded = load_shaping_config(m_dir)
            self.assertEqual(reloaded["disabled_prompt_components"], ["sys:featured_plugins", "skill:caveman"])

    def test_model_condense_config_roundtrip_and_bounds(self) -> None:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp_str:
            m_dir = Path(tmp_str)
            dflt = default_shaping_config()
            self.assertFalse(dflt["model_condense_enabled"])
            self.assertEqual(dflt["model_condense_min_chars"], 12000)
            self.assertEqual(dflt["model_condense_budget"], 4000)
            self.assertEqual(dflt["model_condense_mode"], "deterministic")
            self.assertEqual(dflt["model_condense_llm_model"], "gemini-2.5-flash-lite")
            self.assertEqual(dflt["model_condense_thinking_budget"], 0)

            saved = save_shaping_config(
                m_dir,
                {
                    "model_condense_enabled": False,
                    "model_condense_min_chars": 4000,
                    "model_condense_budget": 1200,
                    "model_condense_mode": "deterministic",
                    "model_condense_llm_model": "gemini-2.5-flash-lite",
                    "model_condense_thinking_budget": 512,
                },
            )
            self.assertFalse(saved["model_condense_enabled"])
            self.assertEqual(saved["model_condense_min_chars"], 4000)
            self.assertEqual(saved["model_condense_budget"], 1200)
            self.assertEqual(saved["model_condense_mode"], "deterministic")
            self.assertEqual(saved["model_condense_llm_model"], "gemini-2.5-flash-lite")
            self.assertEqual(saved["model_condense_thinking_budget"], 512)

            # Invalid bounds ignored
            reloaded = save_shaping_config(
                m_dir,
                {
                    "model_condense_min_chars": 100,
                    "model_condense_budget": 50,
                    "model_condense_mode": "invalid",
                },
            )
            self.assertEqual(reloaded["model_condense_min_chars"], 4000)
            self.assertEqual(reloaded["model_condense_budget"], 1200)
            self.assertEqual(reloaded["model_condense_mode"], "deterministic")

    def test_addon_try_llm_model_condense_uses_gemini25_thinking_budget(self) -> None:
        import json
        import sys
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        tools_mitm = str(Path(__file__).resolve().parents[1] / "tools" / "mitm")
        if tools_mitm not in sys.path:
            sys.path.insert(0, tools_mitm)
        import frostbyte_mitm_addon as addon_mod

        with tempfile.TemporaryDirectory() as tmp_str:
            with patch.object(addon_mod, "_data_dir", return_value=Path(tmp_str)):
                addon = addon_mod.FrostByteMitmAddon()

            captured: dict[str, object] = {}

            class _FakeResp:
                status = 200

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self) -> bytes:
                    return json.dumps({
                        "response": {
                            "modelVersion": "gemini-2.5-flash",
                            "candidates": [{
                                "finishReason": "STOP",
                                "content": {
                                    "parts": [
                                        {"thought": True, "text": "thinking internally"},
                                        {"text": "Summary: updated mitm_summarizer.py and verified 140 tests pass."},
                                    ]
                                },
                            }],
                            "usageMetadata": {
                                "promptTokenCount": 900,
                                "candidatesTokenCount": 20,
                                "thoughtsTokenCount": 80,
                                "totalTokenCount": 1000,
                            },
                        }
                    }).encode("utf-8")

            class _FakeOpener:
                def open(self, req, timeout=8.0):
                    captured["url"] = req.full_url
                    captured["payload"] = json.loads(req.data.decode("utf-8"))
                    return _FakeResp()

            from frostbyte import mitm_pipeline as pipe_mod
            raw_text = "Long assistant output.\n" * 200
            with patch.object(pipe_mod.urllib.request, "build_opener", return_value=_FakeOpener()):
                wrapped = addon._try_llm_model_condense(
                    cache_key="abc123key",
                    raw_text=raw_text,
                    prev_user_text="pelajari project ini",
                    upstream_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
                    headers={"Authorization": "Bearer test"},
                    wrapper_template={"project": "p1", "model": "gemini-4-hydrogen", "requestId": "orig-1"},
                    model="gemini-2.5-flash",
                    budget=900,
                    thinking_budget=1024,
                )

            self.assertIsNotNone(wrapped)
            assert wrapped is not None
            self.assertIn("Summary: updated mitm_summarizer.py", wrapped)
            self.assertEqual(addon.rewriter.model_summary_store.get("abc123key"), wrapped)
            payload = captured["payload"]
            assert isinstance(payload, dict)
            self.assertEqual(payload["model"], "gemini-2.5-flash")
            gen_cfg = payload["request"]["generationConfig"]
            self.assertEqual(gen_cfg["thinkingConfig"], {"thinkingBudget": 1024})
            self.assertGreater(gen_cfg["maxOutputTokens"], 1024)
            self.assertEqual(
                captured["url"],
                "https://daily-cloudcode-pa.googleapis.com/v1internal:generateContent",
            )

            # Verify thinking_budget=0 explicitly disables Gemini 2.5 dynamic thinking
            captured2: dict[str, object] = {}

            class _FakeResp2:
                status = 200

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def read(self) -> bytes:
                    return json.dumps({
                        "response": {
                            "candidates": [{"content": {"parts": [{"text": "Summary 0-think."}]}}],
                            "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 20},
                        }
                    }).encode("utf-8")

            class _FakeOpener2:
                def open(self, req, timeout=8.0):
                    captured2["payload"] = json.loads(req.data.decode("utf-8"))
                    return _FakeResp2()

            with patch("urllib.request.build_opener", return_value=_FakeOpener2()):
                wrapped0 = addon._try_llm_model_condense(
                    cache_key="zerobudgetkey",
                    raw_text="Model reply " * 400,
                    prev_user_text="summarize",
                    upstream_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
                    headers={"Authorization": "Bearer test"},
                    wrapper_template={"project": "p1", "model": "gemini-4-hydrogen"},
                    model="gemini-2.5-flash-lite",
                    budget=900,
                    thinking_budget=0,
                )

            self.assertIsNotNone(wrapped0)
            payload2 = captured2["payload"]
            assert isinstance(payload2, dict)
            self.assertEqual(payload2["request"]["generationConfig"]["thinkingConfig"], {"thinkingBudget": 0})

    def test_extract_and_merge_antigravity_quota_5h_1w_and_tier(self) -> None:
        import tempfile
        from datetime import datetime, timezone
        from pathlib import Path
        from frostbyte.mitm_telemetry import (
            extract_antigravity_quota,
            load_quota_state,
            merge_quota_state,
            save_quota_state,
        )

        now_dt = datetime(2026, 12, 3, 16, 0, 0, tzinfo=timezone.utc)
        summary_payload = {
            "groups": [
                {
                    "displayName": "Gemini",
                    "buckets": [
                        {
                            "bucketId": "gemini_pro_5h",
                            "displayName": "Gemini Pro (5-Hour)",
                            "remainingFraction": 0.65,
                            "resetTime": "2026-12-03T19:00:00Z",
                        },
                        {
                            "bucketId": "gemini_weekly",
                            "displayName": "Gemini Pro",
                            "remainingFraction": 0.82,
                            "resetTime": "2026-12-08T16:00:00Z",
                        },
                    ],
                },
                {
                    "displayName": "Claude",
                    "buckets": [
                        {
                            "bucketId": "claude_5h",
                            "displayName": "Claude 4.5",
                            "remaining": {"remainingFraction": 0.4},
                            "resetTime": "2026-12-03T18:30:00Z",
                        },
                    ],
                },
            ]
        }
        load_ca_payload = {
            "paidTier": {
                "id": "google_ai_pro",
                "name": "Google AI Pro",
                "availableCredits": [{"creditType": "AI_CREDITS", "creditAmount": 1250}],
            },
            "cloudaicompanionProject": "proj-123",
        }
        models_payload = {
            "models": {
                "gemini-4-hydrogen": {
                    "displayName": "Gemini 4 Hydrogen",
                    "quotaInfo": {"remainingFraction": 0.55, "resetTime": "2026-12-03T19:30:00Z"},
                }
            }
        }

        with tempfile.TemporaryDirectory() as tmp_str:
            mitm_dir = Path(tmp_str)
            s1 = merge_quota_state(
                load_quota_state(mitm_dir),
                extract_antigravity_quota("/v1internal:loadCodeAssist", load_ca_payload, now_ts=now_dt),
                now_ts=now_dt,
            )
            save_quota_state(mitm_dir, s1)
            s2 = merge_quota_state(
                load_quota_state(mitm_dir),
                extract_antigravity_quota("/v1internal:fetchAvailableModels", models_payload, now_ts=now_dt),
                now_ts=now_dt,
            )
            save_quota_state(mitm_dir, s2)
            # Before retrieveUserQuotaSummary arrives, fetchAvailableModels populates 5h fallback
            self.assertTrue(s2["five_hour"]["available"])
            self.assertEqual(s2["five_hour"]["remaining_pct"], 55.0)

            s3 = merge_quota_state(
                load_quota_state(mitm_dir),
                extract_antigravity_quota("/v1internal:retrieveUserQuotaSummary", summary_payload, now_ts=now_dt),
                now_ts=now_dt,
            )
            save_quota_state(mitm_dir, s3)
            reloaded = load_quota_state(mitm_dir)

            self.assertEqual(reloaded["tier"]["name"], "Google AI Pro")
            self.assertEqual(reloaded["tier"]["credits_remaining"], 1250.0)
            self.assertTrue(reloaded["five_hour"]["available"])
            # Overview follows Gemini, not the lower independent Claude pool.
            self.assertEqual(reloaded["five_hour"]["remaining_pct"], 65.0)
            self.assertEqual(reloaded["five_hour"]["used_pct"], 35.0)
            self.assertEqual(reloaded["five_hour"]["label"], "Gemini Pro (5-Hour)")
            self.assertTrue(reloaded["one_week"]["available"])
            self.assertEqual(reloaded["one_week"]["remaining_pct"], 82.0)
            self.assertEqual(reloaded["one_week"]["used_pct"], 18.0)
            self.assertEqual(reloaded["one_week"]["reset_at"], "2026-12-08T16:00:00Z")
            self.assertEqual(len(reloaded["groups"]), 2)

            # retrieveUserQuotaSummary groups stay authoritative for the 5h meter:
            # fetchAvailableModels quotaInfo is partial per model (only some
            # models carry a 5h bucket), so a newer model capture must not
            # flip the meter away from the group value.
            later_dt = datetime(2026, 12, 3, 16, 5, 0, tzinfo=timezone.utc)
            newer_models_payload = {
                "models": {
                    "gemini-4-hydrogen": {
                        "displayName": "Gemini 4 Hydrogen",
                        "quotaInfo": {"remainingFraction": 0.35, "resetTime": "2026-12-03T19:30:00Z"},
                    }
                }
            }
            s4 = merge_quota_state(
                load_quota_state(mitm_dir),
                extract_antigravity_quota("/v1internal:fetchAvailableModels", newer_models_payload, now_ts=later_dt),
                now_ts=later_dt,
            )
            self.assertTrue(s4["five_hour"]["available"])
            self.assertEqual(s4["five_hour"]["remaining_pct"], 65.0)
            self.assertEqual(s4["five_hour"]["source"], "retrieveUserQuotaSummary")
            self.assertTrue(s4["one_week"]["available"])
            self.assertEqual(s4["one_week"]["remaining_pct"], 82.0)

    def test_addon_idle_session_key_isolated_per_conversation_and_defaults_aligned(self) -> None:
        import asyncio
        import json
        import sys
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch

        tools_mitm = str(Path(__file__).resolve().parents[1] / "tools" / "mitm")
        if tools_mitm not in sys.path:
            sys.path.insert(0, tools_mitm)
        import frostbyte_mitm_addon as addon_mod

        with tempfile.TemporaryDirectory() as tmp_str:
            with patch.object(addon_mod, "_data_dir", return_value=Path(tmp_str)):
                addon = addon_mod.FrostByteMitmAddon()

            self.assertGreaterEqual(addon.model_summary_store.max_entries, 2048)
            # Defaults from _refresh_shaping_config() match default_shaping_config() (flash-lite / 0)
            self.assertEqual(addon.model_condense_llm_model, "gemini-2.5-flash-lite")
            self.assertEqual(addon.model_condense_thinking_budget, 0)
            from frostbyte import mitm_pipeline as pipe_mod
            with patch.object(pipe_mod, "load_shaping_config", return_value={"adaptive_thinking": True, "routine_thinking_level": "low", "routine_thinking_budget": 1024, "thinking_budget_cap": 0, "max_output_tokens_cap": 0}):
                addon._refresh_shaping_config(force=True)
            self.assertEqual(addon.model_condense_llm_model, "gemini-2.5-flash-lite")
            self.assertEqual(addon.model_condense_thinking_budget, 0)

            def _make_flow(conv_id: str, msg_count: int = 31):
                contents = []
                for idx in range(msg_count):
                    if idx % 2 == 0:
                        contents.append({"role": "user", "parts": [{"text": f"[{conv_id}] Question {idx}: " + "a" * 6000}]})
                    else:
                        contents.append({"role": "model", "parts": [{"text": f"[{conv_id}] Answer {idx}: " + "b" * 200}]})
                payload = {
                    "model": "gemini-4-hydrogen",
                    "request": {
                        "systemInstruction": {
                            "parts": [
                                {"text": f"<user_information>\nConversation ID: {conv_id}\n</user_information>"}
                            ]
                        },
                        "contents": contents,
                    },
                }
                raw_text = json.dumps(payload)
                raw = raw_text.encode("utf-8")

                class _Headers(dict):
                    pass

                req = SimpleNamespace(
                    pretty_host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent?alt=sse",
                    pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
                    url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
                    method="POST",
                    headers=_Headers({"content-type": "application/json"}),
                    raw_content=raw,
                    get_text=lambda txt=raw_text: txt,
                    set_text=lambda txt: None,
                )
                return SimpleNamespace(request=req, response=None, metadata={})

            addon.auto_compact = True
            addon.compact_mode = "deterministic"
            addon.idle_compact_ttl_sec = 600.0
            addon.idle_compact_min_chars = 50_000
            addon.compact_min_chars = 360_000

            flow_a = _make_flow("11111111-1111-1111-1111-111111111111")
            flow_b = _make_flow("22222222-2222-2222-2222-222222222222")

            with patch.object(pipe_mod.time, "monotonic", return_value=1_000.0):
                asyncio.run(addon.request(flow_a))
            key_a = flow_a.metadata["frostbyte_req"]["session_key"]
            addon._last_session_response_ts[key_a] = 1_000.0

            # Conversation B responds at t=1700; must NOT overwrite Conversation A's idle timestamp
            with patch.object(pipe_mod.time, "monotonic", return_value=1_700.0):
                asyncio.run(addon.request(flow_b))
            key_b = flow_b.metadata["frostbyte_req"]["session_key"]
            self.assertNotEqual(key_a, key_b)
            addon._last_session_response_ts[key_b] = 1_700.0

            # Returning to Conversation A at t=1705 -> idle=705s >= 600s -> idle_compact triggers!
            flow_a2 = _make_flow("11111111-1111-1111-1111-111111111111")
            with patch.object(pipe_mod.time, "monotonic", return_value=1_705.0):
                asyncio.run(addon.request(flow_a2))
            self.assertTrue(flow_a2.metadata["frostbyte_req"]["compacted"])

            # Returning to Conversation B at t=1705 -> idle=5s < 600s -> idle_compact does NOT trigger!
            flow_b2 = _make_flow("22222222-2222-2222-2222-222222222222")
            with patch.object(pipe_mod.time, "monotonic", return_value=1_705.0):
                asyncio.run(addon.request(flow_b2))
            self.assertFalse(flow_b2.metadata["frostbyte_req"]["compacted"])

    def test_addon_try_llm_model_condense_rejects_truncated_fragment_and_caps_budget(self) -> None:
        import json
        import sys
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        tools_mitm = str(Path(__file__).resolve().parents[1] / "tools" / "mitm")
        if tools_mitm not in sys.path:
            sys.path.insert(0, tools_mitm)
        import frostbyte_mitm_addon as addon_mod

        with tempfile.TemporaryDirectory() as tmp_str:
            with patch.object(addon_mod, "_data_dir", return_value=Path(tmp_str)):
                addon = addon_mod.FrostByteMitmAddon()

            raw_text = "Detailed analysis line.\n" * 240  # ~5760 chars

            def _make_opener(finish_reason: str, reply_text: str):
                class _FakeResp:
                    status = 200

                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        return False

                    def read(self) -> bytes:
                        return json.dumps({
                            "response": {
                                "modelVersion": "gemini-2.5-flash-lite",
                                "candidates": [{
                                    "finishReason": finish_reason,
                                    "content": {"parts": [{"text": reply_text}]},
                                }],
                                "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 40, "totalTokenCount": 540},
                            }
                        }).encode("utf-8")

                class _FakeOpener:
                    def open(self, req, timeout=8.0):
                        return _FakeResp()

                return _FakeOpener()

            from frostbyte import mitm_pipeline as pipe_mod
            # 1) Reject MAX_TOKENS truncated output
            with patch.object(pipe_mod.urllib.request, "build_opener", return_value=_make_opener("MAX_TOKENS", "Partial summary text " * 15)):
                res_trunc = addon._try_llm_model_condense(
                    cache_key="trunc_key_1",
                    raw_text=raw_text,
                    prev_user_text="check logs",
                    upstream_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
                    headers={"Authorization": "Bearer test"},
                    wrapper_template={"project": "p1", "model": "gemini-4-hydrogen"},
                    model="gemini-2.5-flash-lite",
                    budget=900,
                    thinking_budget=0,
                )
            self.assertIsNone(res_trunc)
            self.assertIsNone(addon.model_summary_store.get("trunc_key_1"))

            # 2) Reject corrupted tiny fragment (<4% of 5760 chars) even if finishReason=STOP
            with patch.object(pipe_mod.urllib.request, "build_opener", return_value=_make_opener("STOP", "L2130) ([L2579](file:///d:/x.py#L2579)) vs [`_")):
                res_frag = addon._try_llm_model_condense(
                    cache_key="frag_key_2",
                    raw_text=raw_text,
                    prev_user_text="check logs",
                    upstream_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
                    headers={"Authorization": "Bearer test"},
                    wrapper_template={"project": "p1", "model": "gemini-4-hydrogen"},
                    model="gemini-2.5-flash-lite",
                    budget=900,
                    thinking_budget=0,
                )
            self.assertIsNone(res_frag)
            self.assertIsNone(addon.model_summary_store.get("frag_key_2"))

            # 3) Enforce budget=900 when LLM over-produces (e.g. 1600 chars)
            long_summary = "\n".join(f"- Finding {i}: src/frostbyte/mod_{i}.py updated ({i * 10} chars)." for i in range(30))
            self.assertGreater(len(long_summary), 1200)
            with patch.object(pipe_mod.urllib.request, "build_opener", return_value=_make_opener("STOP", long_summary)):
                res_over = addon._try_llm_model_condense(
                    cache_key="over_key_3",
                    raw_text=raw_text,
                    prev_user_text="check logs",
                    upstream_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
                    headers={"Authorization": "Bearer test"},
                    wrapper_template={"project": "p1", "model": "gemini-4-hydrogen"},
                    model="gemini-2.5-flash-lite",
                    budget=900,
                    thinking_budget=0,
                )
            self.assertIsNotNone(res_over)
            body = res_over.split("\n", 1)[1]
            self.assertLessEqual(len(body), 900)

    def test_addon_persists_session_activity_across_restart_for_idle_compact(self) -> None:
        import asyncio
        import json
        import sys
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch

        tools_mitm = str(Path(__file__).resolve().parents[1] / "tools" / "mitm")
        if tools_mitm not in sys.path:
            sys.path.insert(0, tools_mitm)
        import frostbyte_mitm_addon as addon_mod

        def _make_flow(conv_id: str, msg_count: int = 31):
            contents = []
            for idx in range(msg_count):
                if idx % 2 == 0:
                    contents.append({"role": "user", "parts": [{"text": f"[{conv_id}] Question {idx}: " + "a" * 6000}]})
                else:
                    contents.append({"role": "model", "parts": [{"text": f"[{conv_id}] Answer {idx}: " + "b" * 200}]})
            payload = {
                "model": "gemini-4-hydrogen",
                "request": {
                    "systemInstruction": {
                        "parts": [{"text": f"<user_information>\nConversation ID: {conv_id}\n</user_information>"}]
                    },
                    "contents": contents,
                },
            }
            raw_text = json.dumps(payload)

            class _Headers(dict):
                pass

            req = SimpleNamespace(
                pretty_host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
                url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
                method="POST",
                headers=_Headers({"content-type": "application/json"}),
                raw_content=raw_text.encode("utf-8"),
                get_text=lambda txt=raw_text: txt,
                set_text=lambda txt: None,
            )
            resp = SimpleNamespace(
                status_code=200,
                headers=_Headers({"content-type": "application/json"}),
                raw_content=json.dumps({
                    "response": {
                        "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "ok"}]}}],
                        "usageMetadata": {"promptTokenCount": 1000, "cachedContentTokenCount": 0, "candidatesTokenCount": 10, "totalTokenCount": 1010},
                    }
                }).encode("utf-8"),
            )
            return SimpleNamespace(request=req, response=resp, metadata={})

        with tempfile.TemporaryDirectory() as tmp_str:
            with patch.object(addon_mod, "_data_dir", return_value=Path(tmp_str)):
                addon1 = addon_mod.FrostByteMitmAddon()
            addon1.auto_compact = True
            addon1.compactor_priority = "frostbyte_first"

            from frostbyte import mitm_pipeline as pipe_mod
            flow1 = _make_flow("33333333-3333-3333-3333-333333333333")
            with patch.object(pipe_mod.time, "monotonic", return_value=100.0), patch.object(pipe_mod.time, "time", return_value=1_700_000_000.0):
                asyncio.run(addon1.request(flow1))
                addon1.response(flow1)

            # Simulate proxy restart: new FrostByteMitmAddon instance with empty RAM dict
            with patch.object(addon_mod, "_data_dir", return_value=Path(tmp_str)):
                addon2 = addon_mod.FrostByteMitmAddon()
            addon2.auto_compact = True
            addon2.compactor_priority = "frostbyte_first"
            addon2.restart_compact = True
            addon2.compact_mode = "deterministic"
            addon2.idle_compact_ttl_sec = 600.0
            addon2.idle_compact_min_chars = 50_000
            addon2.compact_min_chars = 360_000

            flow2 = _make_flow("33333333-3333-3333-3333-333333333333")
            with patch.object(pipe_mod.time, "monotonic", return_value=50.0), patch.object(pipe_mod.time, "time", return_value=1_700_000_700.0):
                asyncio.run(addon2.request(flow2))
            self.assertTrue(flow2.metadata["frostbyte_req"]["compacted"])

    def test_addon_restart_compact_respects_ttl_guard_and_flag(self) -> None:
        import asyncio
        import json
        import sys
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch

        tools_mitm = str(Path(__file__).resolve().parents[1] / "tools" / "mitm")
        if tools_mitm not in sys.path:
            sys.path.insert(0, tools_mitm)
        import frostbyte_mitm_addon as addon_mod

        def _make_flow(conv_id: str, msg_count: int = 31):
            contents = []
            for idx in range(msg_count):
                if idx % 2 == 0:
                    contents.append({"role": "user", "parts": [{"text": f"[{conv_id}] Question {idx}: " + "a" * 6000}]})
                else:
                    contents.append({"role": "model", "parts": [{"text": f"[{conv_id}] Answer {idx}: " + "b" * 200}]})
            payload = {
                "model": "gemini-4-hydrogen",
                "request": {
                    "systemInstruction": {
                        "parts": [{"text": f"<user_information>\nConversation ID: {conv_id}\n</user_information>"}]
                    },
                    "contents": contents,
                },
            }
            raw_text = json.dumps(payload)

            class _Headers(dict):
                pass

            req = SimpleNamespace(
                pretty_host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
                url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
                method="POST",
                headers=_Headers({"content-type": "application/json"}),
                raw_content=raw_text.encode("utf-8"),
                get_text=lambda txt=raw_text: txt,
                set_text=lambda txt: None,
            )
            resp = SimpleNamespace(
                status_code=200,
                headers=_Headers({"content-type": "application/json"}),
                raw_content=json.dumps({
                    "response": {
                        "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "ok"}]}}],
                        "usageMetadata": {"promptTokenCount": 1000, "cachedContentTokenCount": 0, "candidatesTokenCount": 10, "totalTokenCount": 1010},
                    }
                }).encode("utf-8"),
            )
            return SimpleNamespace(request=req, response=resp, metadata={})

        from frostbyte import mitm_pipeline as pipe_mod

        # Case 1: restart_compact=False -> even post-TTL restart idle (260s < 600s idle_compact_ttl_sec) does NOT compact
        with tempfile.TemporaryDirectory() as tmp_str:
            with patch.object(addon_mod, "_data_dir", return_value=Path(tmp_str)):
                addon1 = addon_mod.FrostByteMitmAddon()
            addon1.auto_compact = True
            addon1.compactor_priority = "frostbyte_first"
            flow1 = _make_flow("44444444-4444-4444-4444-444444444444")
            with patch.object(pipe_mod.time, "monotonic", return_value=100.0), patch.object(pipe_mod.time, "time", return_value=1_700_000_000.0):
                asyncio.run(addon1.request(flow1))
                addon1.response(flow1)

            with patch.object(addon_mod, "_data_dir", return_value=Path(tmp_str)):
                addon_off = addon_mod.FrostByteMitmAddon()
            addon_off.auto_compact = True
            addon_off.compact_mode = "deterministic"
            addon_off.idle_compact_ttl_sec = 600.0
            addon_off.idle_compact_min_chars = 50_000
            addon_off.compact_min_chars = 360_000
            addon_off.restart_compact = False

            flow2 = _make_flow("44444444-4444-4444-4444-444444444444")
            with patch.object(pipe_mod.time, "monotonic", return_value=50.0), patch.object(pipe_mod.time, "time", return_value=1_700_000_260.0):
                asyncio.run(addon_off.request(flow2))
            self.assertFalse(flow2.metadata["frostbyte_req"]["compacted"])

        # Case 2: restart_compact=True + short idle (20s < 240s min idle guard) -> preserves warm KV cache
        with tempfile.TemporaryDirectory() as tmp_str:
            with patch.object(addon_mod, "_data_dir", return_value=Path(tmp_str)):
                addon1 = addon_mod.FrostByteMitmAddon()
            addon1.auto_compact = True
            addon1.compactor_priority = "frostbyte_first"
            flow1 = _make_flow("55555555-5555-5555-5555-555555555555")
            with patch.object(pipe_mod.time, "monotonic", return_value=100.0), patch.object(pipe_mod.time, "time", return_value=1_700_000_000.0):
                asyncio.run(addon1.request(flow1))
                addon1.response(flow1)

            with patch.object(addon_mod, "_data_dir", return_value=Path(tmp_str)):
                addon_warm = addon_mod.FrostByteMitmAddon()
            addon_warm.auto_compact = True
            addon_warm.compactor_priority = "frostbyte_first"
            addon_warm.restart_compact = True
            addon_warm.compact_mode = "deterministic"
            addon_warm.idle_compact_ttl_sec = 600.0
            addon_warm.idle_compact_min_chars = 50_000
            addon_warm.compact_min_chars = 360_000
            self.assertTrue(addon_warm.restart_compact)
            self.assertEqual(addon_warm.restart_compact_min_idle_sec, 240.0)

            flow2 = _make_flow("55555555-5555-5555-5555-555555555555")
            with patch.object(pipe_mod.time, "monotonic", return_value=50.0), patch.object(pipe_mod.time, "time", return_value=1_700_000_020.0):
                asyncio.run(addon_warm.request(flow2))
            self.assertFalse(flow2.metadata["frostbyte_req"]["compacted"])

        # Case 3: restart_compact=True + post-TTL idle (260s >= 240s guard, < 600s idle_compact_ttl_sec) -> DOES compact
        with tempfile.TemporaryDirectory() as tmp_str:
            with patch.object(addon_mod, "_data_dir", return_value=Path(tmp_str)):
                addon1 = addon_mod.FrostByteMitmAddon()
            addon1.auto_compact = True
            addon1.compactor_priority = "frostbyte_first"
            flow1 = _make_flow("66666666-6666-6666-6666-666666666666")
            with patch.object(pipe_mod.time, "monotonic", return_value=100.0), patch.object(pipe_mod.time, "time", return_value=1_700_000_000.0):
                asyncio.run(addon1.request(flow1))
                addon1.response(flow1)

            with patch.object(addon_mod, "_data_dir", return_value=Path(tmp_str)):
                addon_on = addon_mod.FrostByteMitmAddon()
            addon_on.auto_compact = True
            addon_on.compactor_priority = "frostbyte_first"
            addon_on.restart_compact = True
            addon_on.compact_mode = "deterministic"
            addon_on.idle_compact_ttl_sec = 600.0
            addon_on.idle_compact_min_chars = 50_000
            addon_on.compact_min_chars = 360_000
            self.assertTrue(addon_on.restart_compact)

            flow2 = _make_flow("66666666-6666-6666-6666-666666666666")
            with patch.object(pipe_mod.time, "monotonic", return_value=50.0), patch.object(pipe_mod.time, "time", return_value=1_700_000_260.0):
                asyncio.run(addon_on.request(flow2))
            self.assertTrue(flow2.metadata["frostbyte_req"]["compacted"])
            debug_log = (Path(tmp_str) / "debug.jsonl").read_text(encoding="utf-8")
            self.assertIn("RESTART-COMPACT triggered", debug_log)

    def test_classify_turn_kind_unwraps_call_mcp_tool_content_reads(self) -> None:
        contents_read = [
            {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {
                            "id": "call_1",
                            "name": "call_mcp_tool",
                            "args": {"ServerName": "sqz", "ToolName": "sqz_read_file", "Arguments": {"path": "a.py"}},
                        }
                    }
                ],
            },
            {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "id": "call_1",
                            "name": "call_mcp_tool",
                            "response": {"result": "1: raise Exception('error failed timeout')"},
                        }
                    }
                ],
            },
        ]
        self.assertEqual(classify_turn_kind(contents_read), "routine_tool")

        contents_err = [
            {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {
                            "id": "call_2",
                            "name": "call_mcp_tool",
                            "args": {"ServerName": "sqz", "ToolName": "sqz_read_file", "Arguments": {"path": "missing.py"}},
                        }
                    }
                ],
            },
            {
                "role": "user",
                "parts": [
                    {
                        "functionResponse": {
                            "id": "call_2",
                            "name": "call_mcp_tool",
                            "response": {"isError": True, "result": "Encountered error in tool execution: not found"},
                        }
                    }
                ],
            },
        ]
        self.assertEqual(classify_turn_kind(contents_err), "tool_error")

    def test_addon_records_post_rewrite_thought_signature_breakdown(self) -> None:
        import asyncio
        import os
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest import mock
        import tools.mitm.frostbyte_mitm_addon as addon_mod

        with tempfile.TemporaryDirectory() as tmp:
            mitm_dir = Path(tmp) / "frostbyte" / "mitm"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            (mitm_dir / "shaping_config.json").write_text(
                json.dumps({
                    "auto_compact": True,
                    "compactor_priority": "frostbyte_first",
                    "compact_min_messages": 20,
                    "compact_min_chars": 40_000,
                    "compact_keep_recent_turns": 0,
                }),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": tmp, "FROSTBYTE_DATA_DIR": str(Path(tmp) / "frostbyte"),
                                              "FROSTBYTE_MITM_DIR": str(Path(tmp) / "frostbyte" / "mitm")}):
                addon = addon_mod.FrostByteMitmAddon()
                contents: list[dict] = [{"role": "user", "parts": [{"text": "Start task"}]}]
                for i in range(14):
                    sig = "S" * 4000 if i < 12 else ""
                    if i == 12:
                        contents.append({"role": "user", "parts": [{"text": "Continue with recent steps"}]})
                    fc_part: dict = {"functionCall": {"id": f"c{i}", "name": "read_file", "args": {"Path": f"f{i}.py"}}}
                    if sig:
                        fc_part["thoughtSignature"] = sig
                    contents.append({"role": "model", "parts": [fc_part]})
                    contents.append({"role": "user", "parts": [{"functionResponse": {"id": f"c{i}", "name": "read_file", "response": {"output": f"code {i}\n" * 400}}}]})
                contents.append({"role": "model", "parts": [{"text": "Recent answer"}]})
                contents.append({"role": "user", "parts": [{"text": "Next step"}]})
                raw = json.dumps({"model": "gemini-4-hydrogen-high", "request": {"contents": contents}})
                req_state = {"text": raw}
                flow = SimpleNamespace(
                    request=SimpleNamespace(
                        host="daily-cloudcode-pa.googleapis.com",
                        pretty_host="daily-cloudcode-pa.googleapis.com",
                        path="/v1internal:streamGenerateContent?alt=sse",
                        method="POST",
                        headers={"content-type": "application/json"},
                        content=raw.encode("utf-8"),
                        raw_content=raw.encode("utf-8"),
                        get_text=lambda strict=False: req_state["text"],
                        set_text=lambda s: req_state.__setitem__("text", s),
                    ),
                    metadata={},
                )
                asyncio.run(addon.request(flow))
                self.assertTrue(flow.metadata["frostbyte_req"]["compacted"])
                # Raw input has 12 * 4000 = 48000 thoughtSignature chars in compacted prefix;
                # post-rewrite breakdown must report only the outgoing tail signatures (0).
                self.assertEqual(flow.metadata["frostbyte_req"]["thought_signature_chars"], 0)

    def test_idle_compact_default_ttl_matches_gemini_cache_ttl(self) -> None:
        from pathlib import Path
        import tempfile
        from frostbyte.generation_shaper import default_shaping_config
        from frostbyte.mitm_pipeline import MitmPipeline

        cfg = default_shaping_config()
        self.assertEqual(cfg["idle_compact_ttl_sec"], 0)
        self.assertEqual(cfg["restart_compact_min_idle_sec"], 240)
        with tempfile.TemporaryDirectory() as tmp_str:
            addon = MitmPipeline(mitm_dir=Path(tmp_str))
            self.assertEqual(addon.idle_compact_ttl_sec, 0.0)

    def test_fold_cli_noise_text_is_idempotent_and_saves_chars(self) -> None:
        from frostbyte.mitm_summarizer import _fold_cli_noise_text

        raw_lines = [
            "\x1b[32mCompiling\x1b[0m crate_a v0.1.0",
            "\x1b[32mCompiling\x1b[0m crate_b v0.1.0",
            "\x1b[32mCompiling\x1b[0m crate_c v0.1.0",
            "\x1b[32mCompiling\x1b[0m crate_d v0.1.0",
            "\x1b[32mCompiling\x1b[0m crate_e v0.1.0",
            "\x1b[32mCompiling\x1b[0m crate_f v0.1.0",
            "progress 10%\rprogress 50%\rprogress 100%",
            "warning: unused var",
            "warning: unused var",
            "warning: unused var",
            "warning: unused var",
            "error[E0425]: cannot find value `x`" + (" " * 250),
        ]
        raw = "\n".join(raw_lines)
        folded = _fold_cli_noise_text(raw)
        self.assertNotIn("\x1b[", folded)
        self.assertIn("build/progress lines folded", folded)
        self.assertIn("identical lines folded", folded)
        self.assertIn("progress 100%", folded)
        self.assertNotIn("progress 10%", folded)
        self.assertEqual(_fold_cli_noise_text(folded), folded)

    def test_cache_drop_diff_diagnoses_generation_config_change(self) -> None:
        import asyncio
        from pathlib import Path
        import tempfile
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp_str:
            addon = MitmPipeline(mitm_dir=Path(tmp_str))
            base_contents = [
                {"role": "user", "parts": [{"text": "hello " * 20}]},
                {"role": "model", "parts": [{"text": "hi"}]},
                {"role": "user", "parts": [{"text": "run tool"}]},
            ]
            body1 = {
                "model": "gemini-4-hydrogen",
                "request": {
                    "contents": base_contents,
                    "generationConfig": {"thinkingConfig": {"thinkingLevel": "HIGH"}},
                },
            }
            req1 = asyncio.run(addon.process_request(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                raw_text=json.dumps(body1),
            ))
            sse1 = json.dumps({"response": {"usageMetadata": {"promptTokenCount": 25000, "cachedContentTokenCount": 20000}}}).encode("utf-8")
            res1 = addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=sse1,
                metadata=req1.metadata,
            )
            self.assertIsNone(res1.usage_entry["cache_drop_reason"])

            body2 = {
                "model": "gemini-4-hydrogen",
                "request": {
                    "contents": base_contents + [{"role": "model", "parts": [{"text": "ok"}]}, {"role": "user", "parts": [{"text": "next"}]}],
                    "generationConfig": {"thinkingConfig": {"thinkingLevel": "MEDIUM"}},
                },
            }
            req2 = asyncio.run(addon.process_request(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                raw_text=json.dumps(body2),
            ))
            sse2 = json.dumps({"response": {"usageMetadata": {"promptTokenCount": 26000, "cachedContentTokenCount": 0}}}).encode("utf-8")
            res2 = addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=sse2,
                metadata=req2.metadata,
            )
            self.assertEqual(res2.usage_entry["cache_drop_reason"], "generationConfig_changed")

    def test_cache_drop_diff_diagnoses_partial_drop_and_last_prev_msg_mutation(self) -> None:
        import asyncio
        from pathlib import Path
        import tempfile
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp_str:
            mitm_dir = Path(tmp_str)
            addon = MitmPipeline(mitm_dir=mitm_dir)
            base_contents = [
                {"role": "user", "parts": [{"text": "hello " * 20}]},
                {"role": "model", "parts": [{"text": "hi"}]},
                {"role": "user", "parts": [{"text": "initial tool output"}]},
            ]
            body1 = {"model": "gemini-4-hydrogen", "request": {"contents": base_contents}}
            req1 = asyncio.run(addon.process_request(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                raw_text=json.dumps(body1),
            ))
            sse1 = json.dumps({"response": {"usageMetadata": {"promptTokenCount": 60000, "cachedContentTokenCount": 50000}}}).encode("utf-8")
            addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=sse1,
                metadata=req1.metadata,
            )

            mutated_contents = [
                base_contents[0],
                base_contents[1],
                {"role": "user", "parts": [{"text": "mutated contents[-3]"}]},
                {"role": "model", "parts": [{"text": "ok"}]},
                {"role": "user", "parts": [{"text": "next"}]},
            ]
            body2 = {"model": "gemini-4-hydrogen", "request": {"contents": mutated_contents}}
            req2 = asyncio.run(addon.process_request(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                raw_text=json.dumps(body2),
            ))
            sse2 = json.dumps({"response": {"usageMetadata": {"promptTokenCount": 62000, "cachedContentTokenCount": 8587}}}).encode("utf-8")
            res2 = addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=sse2,
                metadata=req2.metadata,
            )
            self.assertEqual(res2.usage_entry["cache_drop_reason"], "msg[2]_changed")
            debug_lines = (mitm_dir / "debug.jsonl").read_text(encoding="utf-8")
            self.assertIn("CACHE-DROP-DIFF", debug_lines)
            self.assertIn("prev_ct=50000 curr_ct=8587", debug_lines)

    def test_cache_drop_diff_classifies_fresh_prefix_rewrite_lane_change(self) -> None:
        import asyncio
        from pathlib import Path
        import tempfile
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp_str:
            mitm_dir = Path(tmp_str)
            addon = MitmPipeline(mitm_dir=mitm_dir)
            addon.auto_compact = False
            addon.rewriter.drop_old_thoughts = False
            addon.rewriter.min_messages = 99
            addon.rewriter.min_chars = 3000
            addon.rewriter.tail_keep = 2
            addon.rewriter.text_threshold = 300
            addon.rewriter.min_rewrite_savings_chars = 0
            addon.rewriter.tail_eager_min_chars = 0
            addon.rewriter.extend_min_chars = 0
            addon.rewriter.extend_force_chars = 0
            contents1 = [
                {"role": "user", "parts": [{"text": "BIG " * 300}]},
                {"role": "model", "parts": [{"text": "ok"}]},
                {"role": "user", "parts": [{"text": "small"}]},
            ]
            req1 = asyncio.run(addon.process_request(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                raw_text=json.dumps({"model": "gemini-4-hydrogen", "request": {"contents": contents1}}),
            ))
            sse1 = json.dumps({"response": {"usageMetadata": {"promptTokenCount": 25000, "cachedContentTokenCount": 20000}}}).encode("utf-8")
            res1 = addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=sse1,
                metadata=req1.metadata,
            )
            self.assertIsNone(res1.usage_entry["cache_drop_reason"])

            contents2 = contents1 + [
                {"role": "model", "parts": [{"text": "ok2"}]},
                {"role": "user", "parts": [{"text": "BIG2 " * 400}]},
                {"role": "model", "parts": [{"text": "done"}]},
            ]
            req2 = asyncio.run(addon.process_request(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                raw_text=json.dumps({"model": "gemini-4-hydrogen", "request": {"contents": contents2}}),
            ))
            meta2 = req2.metadata["frostbyte_req"]
            self.assertTrue(meta2.get("prefix_fresh"))
            self.assertTrue(meta2.get("prefix_advanced"))
            self.assertNotEqual(
                req1.metadata["frostbyte_req"]["wire_msg_hashes"][0],
                meta2["wire_msg_hashes"][0],
            )
            sse2 = json.dumps({"response": {"usageMetadata": {"promptTokenCount": 26000, "cachedContentTokenCount": 0}}}).encode("utf-8")
            res2 = addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=sse2,
                metadata=req2.metadata,
            )
            self.assertEqual(res2.usage_entry["cache_drop_reason"], "prefix_rewritten_fresh")
            debug_text = (mitm_dir / "debug.jsonl").read_text(encoding="utf-8")
            self.assertIn("CACHE-DROP-DIFF", debug_text)
            self.assertIn("reason=prefix_rewritten_fresh", debug_text)
            self.assertIn("prev_ct=20000 curr_ct=0", debug_text)

    def test_cache_drop_fresh_fallback_respects_ttl_window(self) -> None:
        import asyncio
        from pathlib import Path
        import tempfile
        import time
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp_str:
            mitm_dir = Path(tmp_str)
            addon = MitmPipeline(mitm_dir=mitm_dir)
            addon.auto_compact = False
            addon.rewriter.drop_old_thoughts = False
            addon.rewriter.min_messages = 99
            addon.rewriter.min_chars = 3000
            addon.rewriter.tail_keep = 2
            addon.rewriter.text_threshold = 300
            addon.rewriter.min_rewrite_savings_chars = 0
            addon.rewriter.tail_eager_min_chars = 0
            addon.rewriter.extend_min_chars = 0
            addon.rewriter.extend_force_chars = 0
            contents1 = [
                {"role": "user", "parts": [{"text": "BIG " * 300}]},
                {"role": "model", "parts": [{"text": "ok"}]},
                {"role": "user", "parts": [{"text": "small"}]},
            ]
            req1 = asyncio.run(addon.process_request(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                raw_text=json.dumps({"model": "gemini-4-hydrogen", "request": {"contents": contents1}}),
            ))
            addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 25000, "cachedContentTokenCount": 20000}}}).encode("utf-8"),
                metadata=req1.metadata,
            )
            for tracks in addon._session_cache_tracks.values():
                for snap in tracks.values():
                    snap["updated_at"] = time.time() - 1000.0
            contents2 = contents1 + [
                {"role": "model", "parts": [{"text": "ok2"}]},
                {"role": "user", "parts": [{"text": "BIG2 " * 400}]},
                {"role": "model", "parts": [{"text": "done"}]},
            ]
            req2 = asyncio.run(addon.process_request(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                raw_text=json.dumps({"model": "gemini-4-hydrogen", "request": {"contents": contents2}}),
            ))
            self.assertTrue(req2.metadata["frostbyte_req"].get("prefix_fresh"))
            res2 = addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 26000, "cachedContentTokenCount": 0}}}).encode("utf-8"),
                metadata=req2.metadata,
            )
            self.assertIsNone(res2.usage_entry["cache_drop_reason"])
            debug_text = (mitm_dir / "debug.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("CACHE-DROP-DIFF", debug_text)

    def test_cache_drop_diff_ignores_minor_cached_token_fluctuation(self) -> None:
        import asyncio
        from pathlib import Path
        import tempfile
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp_str:
            addon = MitmPipeline(mitm_dir=Path(tmp_str))
            base_contents = [
                {"role": "user", "parts": [{"text": "hello " * 20}]},
                {"role": "model", "parts": [{"text": "hi"}]},
                {"role": "user", "parts": [{"text": "run tool"}]},
            ]
            req1 = asyncio.run(addon.process_request(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                raw_text=json.dumps({"model": "gemini-4-hydrogen", "request": {"contents": base_contents}}),
            ))
            addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 60000, "cachedContentTokenCount": 50000}}}).encode("utf-8"),
                metadata=req1.metadata,
            )

            req2 = asyncio.run(addon.process_request(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                raw_text=json.dumps({
                    "model": "gemini-4-hydrogen",
                    "request": {"contents": base_contents + [{"role": "model", "parts": [{"text": "ok"}]}, {"role": "user", "parts": [{"text": "next"}]}]},
                }),
            ))
            res2 = addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 62000, "cachedContentTokenCount": 45000}}}).encode("utf-8"),
                metadata=req2.metadata,
            )
            self.assertIsNone(res2.usage_entry["cache_drop_reason"])

    def test_externalize_preserve_latest_enabled_by_default_keeps_prefix_stable(self) -> None:
        import asyncio
        from pathlib import Path
        import tempfile
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp_str:
            addon = MitmPipeline(mitm_dir=Path(tmp_str))
            self.assertTrue(addon.externalize_preserve_latest)
            addon.rewriter.tail_eager_min_chars = 0
            addon.rewriter.min_chars = 100_000
            huge_out = "telemetry row ok\n" * 2500
            turn1_contents = [
                {"role": "user", "parts": [{"text": "check logs"}]},
                {"role": "model", "parts": [{"functionCall": {"name": "run_command", "args": {"CommandLine": "cat log"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"output": huge_out}}}]},
            ]
            req1 = asyncio.run(addon.process_request(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                raw_text=json.dumps({"model": "gemini-4-hydrogen", "request": {"contents": turn1_contents}}),
            ))
            if req1.rewritten_text is not None:
                self.assertNotIn("[frostbyte: archived in ContextStore source #", req1.rewritten_text)
            hashes1 = list(req1.metadata["frostbyte_req"]["msg_hashes"])

            turn2_contents = turn1_contents + [
                {"role": "model", "parts": [{"text": "got it"}]},
                {"role": "user", "parts": [{"text": "continue"}]},
            ]
            req2 = asyncio.run(addon.process_request(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                raw_text=json.dumps({"model": "gemini-4-hydrogen", "request": {"contents": turn2_contents}}),
            ))
            hashes2 = list(req2.metadata["frostbyte_req"]["msg_hashes"])
            self.assertEqual(hashes2[:len(hashes1)], hashes1)

    def test_per_session_isolation_prevents_subagent_false_cache_drop(self) -> None:
        import asyncio
        from pathlib import Path
        import tempfile
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp_str:
            addon = MitmPipeline(mitm_dir=Path(tmp_str))
            parent_sys = {"parts": [{"text": "Main engineer prompt.\nConversation ID: conv-shared-1234"}]}
            sub_sys = {"parts": [{"text": "Research subagent.\nConversation ID: conv-shared-1234"}]}
            parent_tools = [{"functionDeclarations": [{"name": "run_command"}, {"name": "edit_file"}]}]
            sub_tools = [{"functionDeclarations": [{"name": "read_file"}]}]
            parent_hist = [
                {"role": "user", "parts": [{"text": "Fix the firmware bug"}]},
                {"role": "model", "parts": [{"text": "Checking files."}]},
                {"role": "user", "parts": [{"text": "Step 2"}]},
                {"role": "model", "parts": [{"text": "Editing code."}]},
                {"role": "user", "parts": [{"text": "Step 3"}]},
            ]
            sub_hist = [
                {"role": "user", "parts": [{"text": "Search symbol foo in repo"}]},
            ]

            req_p1 = asyncio.run(addon.process_request(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                raw_text=json.dumps({
                    "model": "gemini-4-hydrogen",
                    "request": {"systemInstruction": parent_sys, "tools": parent_tools, "contents": parent_hist},
                }),
            ))
            res_p1 = addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 60000, "cachedContentTokenCount": 50000}}}).encode("utf-8"),
                metadata=req_p1.metadata,
            )
            self.assertIsNone(res_p1.usage_entry["cache_drop_reason"])

            # Interleaved subagent sharing Conversation ID must NOT trigger false tools_changed/messages_shrunk
            # and must NOT clobber parent's cache snapshot or context diff snapshot.
            req_s1 = asyncio.run(addon.process_request(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                raw_text=json.dumps({
                    "model": "gemini-4-hydrogen",
                    "request": {"systemInstruction": sub_sys, "tools": sub_tools, "contents": sub_hist},
                }),
            ))
            res_s1 = addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 8000, "cachedContentTokenCount": 0}}}).encode("utf-8"),
                metadata=req_s1.metadata,
            )
            self.assertIsNone(res_s1.usage_entry["cache_drop_reason"])

            # Parent Turn 2 continues cleanly with cached_tokens preserved and isolated snapshot intact
            req_p2 = asyncio.run(addon.process_request(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                raw_text=json.dumps({
                    "model": "gemini-4-hydrogen",
                    "request": {
                        "systemInstruction": parent_sys,
                        "tools": parent_tools,
                        "contents": parent_hist + [
                            {"role": "model", "parts": [{"text": "Compiled ok"}]},
                            {"role": "user", "parts": [{"text": "Flash it"}]},
                        ],
                    },
                }),
            ))
            res_p2 = addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 62000, "cachedContentTokenCount": 52000}}}).encode("utf-8"),
                metadata=req_p2.metadata,
            )
            self.assertIsNone(res_p2.usage_entry["cache_drop_reason"])

    def test_speculative_background_precompact_eliminates_inline_llm_wait(self) -> None:
        import asyncio
        from pathlib import Path
        import tempfile
        import time
        from unittest.mock import patch
        from frostbyte.mitm_pipeline import MitmPipeline
        from frostbyte.mitm_summarizer import build_llm_compaction_pair

        with tempfile.TemporaryDirectory() as tmp_str:
            addon = MitmPipeline(mitm_dir=Path(tmp_str))
            addon.auto_compact = True
            addon.compactor_priority = "frostbyte_first"
            addon.compact_mode = "llm_fallback"
            addon.compact_min_messages = 16
            addon.compact_min_chars = 40_000
            addon.compact_summary_budget = 2_000
            addon.compact_keep_recent_turns = 2
            addon.verify_compact = False
            addon.speculative_precompact = True
            addon.speculative_precompact_pct = 80
            addon._allow_speculative_without_auth = True

            # Build ~34k chars (~85% of 40k) across 16 messages with valid boundaries
            hist: list[dict] = []
            for i in range(6):
                hist.append({"role": "user", "parts": [{"text": f"Task {i}: " + ("q" * 2800)}]})
                hist.append({"role": "model", "parts": [{"text": f"Answer {i}: " + ("a" * 2800)}]})
            hist.append({"role": "user", "parts": [{"text": "Latest turn 1"}]})
            hist.append({"role": "model", "parts": [{"text": "Ack 1"}]})
            hist.append({"role": "user", "parts": [{"text": "Latest turn 2"}]})

            calls: list[str] = []

            def _fake_fetch(**kwargs):
                calls.append(kwargs["epoch_key"])
                return build_llm_compaction_pair(
                    "SPECULATIVE_PRECOMPACT_OK",
                    kwargs.get("raw_segment") or kwargs["segment"],
                    budget=kwargs["budget"],
                    single_user_message=kwargs.get("single_user_message", False),
                    chain_depth=kwargs.get("chain_depth", 1),
                    segment=kwargs["segment"],
                    prior_summary=kwargs.get("prior_summary"),
                )

            with patch.object(addon, "_fetch_llm_compact_pair", side_effect=_fake_fetch):
                req1 = asyncio.run(addon.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent?alt=sse",
                    raw_text=json.dumps({"model": "gemini-4-hydrogen", "request": {"contents": hist}}),
                ))
                self.assertFalse(req1.metadata["frostbyte_req"]["compacted"])
                # Wait briefly for speculative background thread to finish
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not addon._precompact_cache:
                    time.sleep(0.02)
                self.assertEqual(len(calls), 1)
                self.assertEqual(len(addon._precompact_cache), 1)

                # Now cross 100% of compact_min_chars (40k): must hit speculative cache with 0 new LLM calls!
                hist2 = hist + [
                    {"role": "model", "parts": [{"text": "More details: " + ("m" * 7000)}]},
                    {"role": "user", "parts": [{"text": "Final step now"}]},
                ]
                req2 = asyncio.run(addon.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent?alt=sse",
                    raw_text=json.dumps({"model": "gemini-4-hydrogen", "request": {"contents": hist2}}),
                ))
                self.assertEqual(len(calls), 1)
                self.assertTrue(req2.metadata["frostbyte_req"]["compacted"])
                assert req2.rewritten_text is not None
                self.assertIn("SPECULATIVE_PRECOMPACT_OK", req2.rewritten_text)

    def test_cache_drop_diff_diagnoses_wire_keyorder_meta_and_auth_changes(self) -> None:
        import asyncio
        from pathlib import Path
        import tempfile
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp_str:
            mitm_dir = Path(tmp_str)
            addon = MitmPipeline(mitm_dir=mitm_dir)
            msg0_a = {"role": "user", "parts": [{"text": "hello " * 20}]}
            msg0_b = {"parts": [{"text": "hello " * 20}], "role": "user"}  # different key order!
            base_contents = [
                msg0_a,
                {"role": "model", "parts": [{"text": "hi"}]},
                {"role": "user", "parts": [{"text": "step 1"}]},
            ]
            hdrs1 = {"authorization": "Bearer tok-1", "x-goog-user-project": "proj-1"}
            req1 = asyncio.run(addon.process_request(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                headers=hdrs1,
                raw_text=json.dumps({"model": "gemini-4-hydrogen", "project": "p1", "request": {"contents": base_contents}}),
            ))
            addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 30000, "cachedContentTokenCount": 25000}}}).encode("utf-8"),
                metadata=req1.metadata,
            )

            # 1) Dict key order change in msg[0] must be caught as msg[0]_keyorder_changed
            req2 = asyncio.run(addon.process_request(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                headers=hdrs1,
                raw_text=json.dumps({
                    "model": "gemini-4-hydrogen",
                    "project": "p1",
                    "request": {"contents": [msg0_b] + base_contents[1:] + [{"role": "model", "parts": [{"text": "ok"}]}, {"role": "user", "parts": [{"text": "step 2"}]}]},
                }),
            ))
            res2 = addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 31000, "cachedContentTokenCount": 0}}}).encode("utf-8"),
                metadata=req2.metadata,
            )
            self.assertEqual(res2.usage_entry["cache_drop_reason"], "msg[0]_keyorder_changed")

            # Warm baseline on req3
            addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 31000, "cachedContentTokenCount": 28000}}}).encode("utf-8"),
                metadata=req2.metadata,
            )

            # 2) Request envelope metadata change (e.g. project changed) -> request_meta_changed
            req4 = asyncio.run(addon.process_request(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                headers=hdrs1,
                raw_text=json.dumps({
                    "model": "gemini-4-hydrogen",
                    "project": "p2",
                    "request": {"contents": [msg0_b] + base_contents[1:] + [{"role": "model", "parts": [{"text": "ok"}]}, {"role": "user", "parts": [{"text": "step 2"}]}, {"role": "model", "parts": [{"text": "ok2"}]}, {"role": "user", "parts": [{"text": "step 3"}]}]},
                }),
            ))
            res4 = addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 32000, "cachedContentTokenCount": 0}}}).encode("utf-8"),
                metadata=req4.metadata,
            )
            self.assertEqual(res4.usage_entry["cache_drop_reason"], "request_meta_changed")

            # Warm baseline again, then rotate auth with identical messages -> upstream_eviction + auth_changed companion
            addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 32000, "cachedContentTokenCount": 29000}}}).encode("utf-8"),
                metadata=req4.metadata,
            )
            hdrs2 = {"authorization": "Bearer tok-2", "x-goog-user-project": "proj-1"}
            req5 = asyncio.run(addon.process_request(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                headers=hdrs2,
                raw_text=json.dumps({
                    "model": "gemini-4-hydrogen",
                    "project": "p2",
                    "request": {"contents": [msg0_b] + base_contents[1:] + [{"role": "model", "parts": [{"text": "ok"}]}, {"role": "user", "parts": [{"text": "step 2"}]}, {"role": "model", "parts": [{"text": "ok2"}]}, {"role": "user", "parts": [{"text": "step 3"}]}, {"role": "model", "parts": [{"text": "ok3"}]}, {"role": "user", "parts": [{"text": "step 4"}]}]},
                }),
            ))
            res5 = addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 33000, "cachedContentTokenCount": 0}}}).encode("utf-8"),
                metadata=req5.metadata,
            )
            self.assertEqual(res5.usage_entry["cache_drop_reason"], "upstream_eviction")
            self.assertTrue(res5.usage_entry["wire_identical"])
            self.assertTrue(res5.usage_entry["auth_changed"])

            # Warm baseline, then genuine wire-identical drop -> upstream_eviction + wire_identical=True
            addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 33000, "cachedContentTokenCount": 30000}}}).encode("utf-8"),
                metadata=req5.metadata,
            )
            req6 = asyncio.run(addon.process_request(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                headers=hdrs2,
                raw_text=json.dumps({
                    "model": "gemini-4-hydrogen",
                    "project": "p2",
                    "request": {"contents": [msg0_b] + base_contents[1:] + [{"role": "model", "parts": [{"text": "ok"}]}, {"role": "user", "parts": [{"text": "step 2"}]}, {"role": "model", "parts": [{"text": "ok2"}]}, {"role": "user", "parts": [{"text": "step 3"}]}, {"role": "model", "parts": [{"text": "ok3"}]}, {"role": "user", "parts": [{"text": "step 4"}]}, {"role": "model", "parts": [{"text": "ok4"}]}, {"role": "user", "parts": [{"text": "step 5"}]}]},
                }),
            ))
            res6 = addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 34000, "cachedContentTokenCount": 0}}}).encode("utf-8"),
                metadata=req6.metadata,
            )
            self.assertEqual(res6.usage_entry["cache_drop_reason"], "upstream_eviction")
            self.assertTrue(res6.usage_entry["wire_identical"])
            self.assertFalse(res6.usage_entry["auth_changed"])
            dbg = (mitm_dir / "debug.jsonl").read_text(encoding="utf-8")
            self.assertIn("reason=upstream_eviction", dbg)
            self.assertIn("wire_identical=True auth_changed=True", dbg)
            self.assertIn("wire_identical=True auth_changed=False", dbg)

    def test_cache_drop_auth_is_companion_factor_all_three_combos(self) -> None:
        import asyncio
        from pathlib import Path
        import tempfile
        from frostbyte.mitm_pipeline import MitmPipeline

        def _req_body(contents: list[dict[str, object]]) -> str:
            return json.dumps({
                "model": "gemini-4-hydrogen",
                "project": "p1",
                "request": {"contents": contents},
            })

        def _resp_bytes(pt: int, ct: int) -> bytes:
            return json.dumps({"response": {"usageMetadata": {"promptTokenCount": pt, "cachedContentTokenCount": ct}}}).encode("utf-8")

        base_msgs = [
            {"role": "user", "parts": [{"text": "prefix msg 0"}]},
            {"role": "model", "parts": [{"text": "reply 0"}]},
            {"role": "user", "parts": [{"text": "follow up 1"}]},
            {"role": "model", "parts": [{"text": "reply 1"}]},
        ]
        hdr_a = {"authorization": "Bearer tok-A", "x-goog-user-project": "proj-1"}
        hdr_b = {"authorization": "Bearer tok-B", "x-goog-user-project": "proj-1"}

        with tempfile.TemporaryDirectory() as tmp_str:
            mitm_dir = Path(tmp_str)
            addon = MitmPipeline(mitm_dir=mitm_dir)

            # Establish warm baseline under hdr_a
            msgs = list(base_msgs) + [{"role": "user", "parts": [{"text": "turn 2"}]}]
            r0 = asyncio.run(addon.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdr_a, raw_text=_req_body(msgs)))
            addon.process_response(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", status_code=200, headers={"content-type": "application/json"}, raw_content=_resp_bytes(40000, 35000), metadata=r0.metadata)

            # 1) wire identical + auth changed -> upstream_eviction, wire_identical=True, auth_changed=True
            msgs1 = list(msgs) + [{"role": "model", "parts": [{"text": "r2"}]}, {"role": "user", "parts": [{"text": "turn 3"}]}]
            r1 = asyncio.run(addon.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdr_b, raw_text=_req_body(msgs1)))
            res1 = addon.process_response(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", status_code=200, headers={"content-type": "application/json"}, raw_content=_resp_bytes(41000, 0), metadata=r1.metadata)
            self.assertEqual(res1.usage_entry["cache_drop_reason"], "upstream_eviction")
            self.assertTrue(res1.usage_entry["wire_identical"])
            self.assertTrue(res1.usage_entry["auth_changed"])

            # Re-warm baseline under hdr_b
            addon.process_response(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", status_code=200, headers={"content-type": "application/json"}, raw_content=_resp_bytes(41000, 36000), metadata=r1.metadata)

            # 2) wire changed + auth changed -> msg[2]_changed, wire_identical=False, auth_changed=True
            # Keep msg[0] identical so FrostByte maps to the same session key.
            msgs2 = list(msgs1[:2]) + [{"role": "user", "parts": [{"text": "FOLLOW UP MUTATED"}]}] + list(msgs1[3:]) + [{"role": "model", "parts": [{"text": "r3"}]}, {"role": "user", "parts": [{"text": "turn 4"}]}]
            r2 = asyncio.run(addon.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdr_a, raw_text=_req_body(msgs2)))
            res2 = addon.process_response(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", status_code=200, headers={"content-type": "application/json"}, raw_content=_resp_bytes(42000, 0), metadata=r2.metadata)
            self.assertEqual(res2.usage_entry["cache_drop_reason"], "msg[2]_changed")
            self.assertFalse(res2.usage_entry["wire_identical"])
            self.assertTrue(res2.usage_entry["auth_changed"])

            # Re-warm baseline under hdr_a
            addon.process_response(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", status_code=200, headers={"content-type": "application/json"}, raw_content=_resp_bytes(42000, 37000), metadata=r2.metadata)

            # 3) wire identical + auth same -> upstream_eviction, wire_identical=True, auth_changed=False
            msgs3 = list(msgs2) + [{"role": "model", "parts": [{"text": "r4"}]}, {"role": "user", "parts": [{"text": "turn 5"}]}]
            r3 = asyncio.run(addon.process_request(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", headers=hdr_a, raw_text=_req_body(msgs3)))
            res3 = addon.process_response(host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent?alt=sse", status_code=200, headers={"content-type": "application/json"}, raw_content=_resp_bytes(43000, 0), metadata=r3.metadata)
            self.assertEqual(res3.usage_entry["cache_drop_reason"], "upstream_eviction")
            self.assertTrue(res3.usage_entry["wire_identical"])
            self.assertFalse(res3.usage_entry["auth_changed"])

            dbg = (mitm_dir / "debug.jsonl").read_text(encoding="utf-8")
            self.assertIn("reason=upstream_eviction", dbg)
            self.assertIn("reason=msg[2]_changed", dbg)
            self.assertIn("wire_identical=True auth_changed=True", dbg)
            self.assertIn("wire_identical=False auth_changed=True", dbg)
            self.assertIn("wire_identical=True auth_changed=False", dbg)

    def test_cache_drop_ignores_volatile_envelope_metadata(self) -> None:
        import asyncio
        from pathlib import Path
        import tempfile
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp_str:
            mitm_dir = Path(tmp_str)
            addon = MitmPipeline(mitm_dir=mitm_dir)
            contents = [
                {"role": "user", "parts": [{"text": "hello " * 20}]},
                {"role": "model", "parts": [{"text": "hi"}]},
                {"role": "user", "parts": [{"text": "step 1"}]},
            ]
            hdrs = {"authorization": "Bearer tok-1"}

            def _req(request_type: str, user_agent: str):
                return asyncio.run(
                    addon.process_request(
                        host="daily-cloudcode-pa.googleapis.com",
                        path="/v1internal:streamGenerateContent?alt=sse",
                        headers=hdrs,
                        raw_text=json.dumps(
                            {
                                "model": "gemini-4-hydrogen",
                                "project": "p1",
                                "requestType": request_type,
                                "userAgent": user_agent,
                                "request": {"contents": contents},
                            }
                        ),
                    )
                )

            req1 = _req("agent", "antigravity/1.0")
            addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps(
                    {"response": {"usageMetadata": {"promptTokenCount": 30000, "cachedContentTokenCount": 25000}}}
                ).encode("utf-8"),
                metadata=req1.metadata,
            )
            req2 = _req("chat", "antigravity/1.1")
            res2 = addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps(
                    {"response": {"usageMetadata": {"promptTokenCount": 30000, "cachedContentTokenCount": 0}}}
                ).encode("utf-8"),
                metadata=req2.metadata,
            )
            self.assertEqual(res2.usage_entry["cache_drop_reason"], "upstream_eviction")
            meta1 = req1.metadata["frostbyte_req"]
            meta2 = req2.metadata["frostbyte_req"]
            self.assertEqual(meta1["req_meta_hash"], meta2["req_meta_hash"])
            self.assertNotEqual(meta1["req_meta_parts"]["body:requestType"], meta2["req_meta_parts"]["body:requestType"])
            self.assertNotEqual(meta1["req_meta_parts"]["body:userAgent"], meta2["req_meta_parts"]["body:userAgent"])
            dbg = (mitm_dir / "debug.jsonl").read_text(encoding="utf-8")
            self.assertIn("reason=upstream_eviction", dbg)
            self.assertIn("meta_changed=", dbg)

    def test_tail_rewritten_synced_between_ledger_and_usage_on_externalize(self) -> None:
        import asyncio
        import tempfile
        from pathlib import Path
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp_str:
            mitm_dir = Path(tmp_str) / "mitm"
            pipe = MitmPipeline(mitm_dir=mitm_dir)
            pipe.externalize_large_responses = True
            pipe.auto_compact = False
            big_output = "Z" * 36_000
            payload = {
                "model": "gemini-4-hydrogen",
                "project": "p1",
                "request": {
                    "contents": [
                        {"role": "user", "parts": [{"text": "inspect huge output"}]},
                        {"role": "model", "parts": [{"functionCall": {"name": "read_file", "args": {"path": "a.py"}}}]},
                        {"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": big_output}}}]},
                        {"role": "user", "parts": [{"text": "continue"}]},
                    ]
                },
            }
            req_out = asyncio.run(
                pipe.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent?alt=sse",
                    headers={"content-type": "application/json"},
                    raw_text=json.dumps(payload),
                )
            )
            self.assertTrue(req_out.metadata["frostbyte_req"]["tail_rewritten"])
            self.assertTrue(req_out.metadata["frostbyte_req"]["mitm_rewritten"])
            res_out = pipe.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps(
                    {"response": {"usageMetadata": {"promptTokenCount": 5000, "cachedContentTokenCount": 0}}}
                ).encode("utf-8"),
                metadata=req_out.metadata,
            )
            ledger_rows = [json.loads(x) for x in (mitm_dir / "ledger.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
            usage_rows = [json.loads(x) for x in (mitm_dir / "usage.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
            self.assertTrue(ledger_rows[-1]["tail_rewritten"])
            self.assertEqual(ledger_rows[-1]["model"], "gemini-4-hydrogen")
            self.assertEqual(ledger_rows[-1]["stage"], "tail_only")
            self.assertGreater(ledger_rows[-1]["raw_chars"], 0)
            self.assertGreater(ledger_rows[-1]["out_chars"], 0)
            self.assertTrue(usage_rows[-1]["tail_rewritten"])
            self.assertTrue(usage_rows[-1]["mitm_rewritten"])
            self.assertTrue(res_out.usage_entry["tail_rewritten"])

            # Frozen prefix hit + tail-only rewrite populates model, stage=tail_only, tail/raw chars, and prefix_raw/out_chars
            mitm_dir2 = Path(tmp_str) / "mitm2"
            pipe2 = MitmPipeline(mitm_dir=mitm_dir2)
            pipe2.rewriter.min_messages = 3
            pipe2.rewriter.tail_keep = 2
            pipe2.rewriter.min_chars = 100
            pipe2.rewriter.tail_eager_min_chars = 500
            pipe2.rewriter.min_rewrite_savings_chars = 0
            pipe2.rewriter.extend_min = 6
            pipe2.auto_compact = False
            pipe2.externalize_large_responses = False
            noisy = "\n".join(f"log row {i}: " + "x" * 50 for i in range(60))
            base_msgs = [
                {"role": "user", "parts": [{"text": "Start task"}]},
                {"role": "model", "parts": [{"functionCall": {"name": "run_command", "args": {"CommandLine": "p"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"output": noisy}}}]},
                {"role": "model", "parts": [{"text": "Got it"}]},
                {"role": "user", "parts": [{"text": "Next"}]},
            ]
            asyncio.run(
                pipe2.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent?alt=sse",
                    headers={"content-type": "application/json"},
                    raw_text=json.dumps({"model": "gemini-4-hydrogen", "project": "p1", "request": {"contents": base_msgs}}),
                )
            )
            noisy_tail = "\n".join(f"err line {i}: " + "y" * 50 for i in range(60))
            msgs_turn2 = base_msgs + [
                {"role": "model", "parts": [{"functionCall": {"name": "run_command", "args": {"CommandLine": "p2"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"output": noisy_tail}}}]},
                {"role": "model", "parts": [{"text": "Done"}]},
            ]
            asyncio.run(
                pipe2.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent?alt=sse",
                    headers={"content-type": "application/json"},
                    raw_text=json.dumps({"model": "gemini-4-hydrogen", "project": "p1", "request": {"contents": msgs_turn2}}),
                )
            )
            rows2 = [json.loads(x) for x in (mitm_dir2 / "ledger.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
            self.assertEqual(rows2[-1]["model"], "gemini-4-hydrogen")
            self.assertEqual(rows2[-1]["stage"], "tail_only")
            self.assertTrue(rows2[-1]["tail_rewritten"])
            self.assertGreater(rows2[-1]["prefix_saved_chars"], 0)
            self.assertGreater(rows2[-1]["prefix_raw_chars"], rows2[-1]["prefix_out_chars"])
            self.assertEqual(rows2[-1]["raw_chars"], rows2[-1]["tail_raw_chars"])
            self.assertEqual(rows2[-1]["out_chars"], rows2[-1]["tail_out_chars"])
            self.assertGreater(rows2[-1]["raw_chars"], rows2[-1]["out_chars"])

            from frostbyte.config import Config
            from frostbyte.dashboard import collect_metrics
            metrics2 = collect_metrics(Config(data_dir=Path(tmp_str)), mitm_dir=mitm_dir2)
            # Confirm tail_only does not double-count tail chars into both raw_chars and tail_raw_chars
            self.assertEqual(metrics2["mitm"]["raw_chars"], rows2[0]["raw_chars"])
            self.assertEqual(metrics2["mitm"]["tail_raw_chars"], rows2[-1]["tail_raw_chars"])

    def test_addon_error_hook_logs_upstream_drop_without_zero_to_200_coercion(self) -> None:
        import asyncio
        import sys
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from frostbyte import dashboard
        from frostbyte.config import Config

        tools_mitm = str(Path(__file__).resolve().parents[1] / "tools" / "mitm")
        if tools_mitm not in sys.path:
            sys.path.insert(0, tools_mitm)
        import frostbyte_mitm_addon as addon_mod
        with tempfile.TemporaryDirectory() as tmp_str:
            base_dir = Path(tmp_str) / "frostbyte"
            mitm_dir = base_dir / "mitm"
            with patch.object(addon_mod, "_data_dir", return_value=mitm_dir):
                addon = addon_mod.FrostByteMitmAddon()

            class _Headers(dict):
                pass

            payload = {
                "model": "gemini-4-hydrogen",
                "project": "p1",
                "request": {
                    "contents": [
                        {"role": "user", "parts": [{"text": "hello " * 200}]},
                        {"role": "model", "parts": [{"text": "world"}]},
                    ]
                },
            }
            raw_text = json.dumps(payload)
            flow = SimpleNamespace(
                request=SimpleNamespace(
                    pretty_host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent?alt=sse",
                    pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
                    method="POST",
                    headers=_Headers({"content-type": "application/json"}),
                    raw_content=raw_text.encode("utf-8"),
                    get_text=lambda: raw_text,
                    set_text=lambda _t: None,
                ),
                response=None,
                error=SimpleNamespace(msg="Server disconnected before response completed"),
                metadata={},
            )
            asyncio.run(addon.request(flow))
            addon.error(flow)
            # Idempotent on duplicate error callback
            addon.error(flow)

            dbg = (mitm_dir / "debug.jsonl").read_text(encoding="utf-8")
            self.assertIn("UPSTREAM-ERROR status=0", dbg)
            self.assertIn("Server disconnected", dbg)
            usage_rows = [json.loads(x) for x in (mitm_dir / "usage.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
            self.assertEqual(len(usage_rows), 1)
            self.assertEqual(usage_rows[0]["status_code"], 0)
            self.assertIn("Server disconnected", usage_rows[0]["error"])

            metrics = dashboard.collect_metrics(Config(data_dir=base_dir), mitm_dir=mitm_dir)
            self.assertEqual(metrics["mitm"]["output_usage"]["recent"][0]["status_code"], 0)
            self.assertEqual(metrics["mitm"]["output_usage"]["cache_drops"], 0)

    def test_restart_persists_tail_frozen_and_cache_tracks(self) -> None:
        import asyncio
        from pathlib import Path
        import tempfile
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp_str:
            mitm_dir = Path(tmp_str)
            addon1 = MitmPipeline(mitm_dir=mitm_dir)
            addon1.auto_compact = False
            addon1.drop_old_thoughts = True
            addon1.rewriter.drop_old_thoughts = True
            addon1.rewriter.tail_eager_min_chars = 0

            contents_t1 = [
                {"role": "user", "parts": [{"text": "init " * 40}]},
                {"role": "user", "parts": [{"text": "step 1"}]},
                {"role": "model", "parts": [{"thought": True, "text": "secret thought " * 20}, {"text": "answer 1"}]},
            ]
            req1 = asyncio.run(
                addon1.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent?alt=sse",
                    headers={"authorization": "Bearer tok-1"},
                    raw_text=json.dumps({"model": "gemini-4-hydrogen", "project": "p1", "request": {"contents": contents_t1}}),
                )
            )
            addon1.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 30000, "cachedContentTokenCount": 25000}}}).encode("utf-8"),
                metadata=req1.metadata,
            )
            self.assertTrue((mitm_dir / "tail_frozen.json").is_file())
            self.assertTrue((mitm_dir / "session_cache_tracks.json").is_file())

            # Simulate mitmdump restart with a fresh MitmPipeline instance
            addon2 = MitmPipeline(mitm_dir=mitm_dir)
            addon2.auto_compact = False
            addon2.drop_old_thoughts = True
            addon2.rewriter.drop_old_thoughts = True
            addon2.rewriter.tail_eager_min_chars = 0

            contents_t2 = contents_t1 + [{"role": "user", "parts": [{"text": "follow up"}]}]
            req2 = asyncio.run(
                addon2.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent?alt=sse",
                    headers={"authorization": "Bearer tok-1"},
                    raw_text=json.dumps({"model": "gemini-4-hydrogen", "project": "p1", "request": {"contents": contents_t2}}),
                )
            )
            # Already-sent prefix messages must remain identical across restart (no retroactive THOUGHTS-DROPPED)
            self.assertEqual(req2.metadata["frostbyte_req"]["wire_msg_hashes"][:3], req1.metadata["frostbyte_req"]["wire_msg_hashes"][:3])
            res2 = addon2.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps({"response": {"usageMetadata": {"promptTokenCount": 31000, "cachedContentTokenCount": 0}}}).encode("utf-8"),
                metadata=req2.metadata,
            )
            # Persisted session_cache_tracks ensures cache_drop_reason is diagnosed (never null)
            self.assertEqual(res2.usage_entry["cache_drop_reason"], "upstream_eviction")

    def test_upstream_replica_drift_preserves_peak_and_tracks_conn(self) -> None:
        import asyncio
        import tempfile
        from pathlib import Path
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp_str:
            mitm_dir = Path(tmp_str)
            addon = MitmPipeline(mitm_dir=mitm_dir)
            addon.auto_compact = False
            contents = [
                {"role": "user", "parts": [{"text": "hello " * 20}]},
                {"role": "model", "parts": [{"text": "hi"}]},
                {"role": "user", "parts": [{"text": "step 1"}]},
            ]
            hdrs = {"authorization": "Bearer tok-1"}

            def _send(cur_contents: list[dict], *, prompt_tok: int, cached_tok: int, conn_id: str, peer: str):
                req = asyncio.run(
                    addon.process_request(
                        host="daily-cloudcode-pa.googleapis.com",
                        path="/v1internal:streamGenerateContent?alt=sse",
                        headers=hdrs,
                        raw_text=json.dumps({
                            "model": "gemini-4-hydrogen",
                            "project": "p1",
                            "request": {"contents": cur_contents},
                        }),
                    )
                )
                req.metadata["frostbyte_conn"] = {
                    "server_conn_id": conn_id,
                    "server_peer": peer,
                    "server_alpn": "h2",
                }
                res = addon.process_response(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent?alt=sse",
                    status_code=200,
                    headers={"content-type": "application/json"},
                    raw_content=json.dumps(
                        {"response": {"usageMetadata": {"promptTokenCount": prompt_tok, "cachedContentTokenCount": cached_tok}}}
                    ).encode("utf-8"),
                    metadata=req.metadata,
                )
                return req, res

            # Turn 1: Pool A warm (60,406 prompt tokens)
            _, r1 = _send(contents, prompt_tok=60_406, cached_tok=58_000, conn_id="connA", peer="142.250.1.1:443")
            self.assertIsNone(r1.usage_entry["cache_drop_reason"])

            # Turn 2: Pool B cold miss (0 cached) on new connection -> upstream_eviction + conn_changed=True
            contents = contents + [{"role": "model", "parts": [{"text": "ok"}]}, {"role": "user", "parts": [{"text": "step 2"}]}]
            _, r2 = _send(contents, prompt_tok=64_000, cached_tok=0, conn_id="connB", peer="142.250.1.2:443")
            self.assertEqual(r2.usage_entry["cache_drop_reason"], "upstream_eviction")
            self.assertTrue(r2.usage_entry["conn_changed"])
            self.assertEqual(r2.usage_entry["server_conn_id"], "connB")
            self.assertEqual(r2.usage_entry["server_alpn"], "h2")

            # Turn 3: Back to Pool A (132,357 -> 129,138 cached)
            contents = contents + [{"role": "model", "parts": [{"text": "ok2"}]}, {"role": "user", "parts": [{"text": "step 3"}]}]
            _, r3 = _send(contents, prompt_tok=132_357, cached_tok=129_138, conn_id="connA", peer="142.250.1.1:443")
            self.assertIsNone(r3.usage_entry["cache_drop_reason"])

            # Turn 4: Pool B returns stale snapshot matching Turn 1 (60,406 - 2 = 60,404) -> upstream_replica_drift
            contents = contents + [{"role": "model", "parts": [{"text": "ok3"}]}, {"role": "user", "parts": [{"text": "step 4"}]}]
            _, r4 = _send(contents, prompt_tok=133_632, cached_tok=60_404, conn_id="connB", peer="142.250.1.2:443")
            self.assertEqual(r4.usage_entry["cache_drop_reason"], "upstream_replica_drift")

            # Turn 5: Peak baseline (129,138) was preserved across Pool-B drift so a drop to 0 is still caught
            contents = contents + [{"role": "model", "parts": [{"text": "ok4"}]}, {"role": "user", "parts": [{"text": "step 5"}]}]
            _, r5 = _send(contents, prompt_tok=135_000, cached_tok=0, conn_id="connB", peer="142.250.1.2:443")
            self.assertEqual(r5.usage_entry["cache_drop_reason"], "upstream_eviction")
            dbg = (mitm_dir / "debug.jsonl").read_text(encoding="utf-8")
            self.assertIn("reason=upstream_replica_drift", dbg)
            self.assertIn("server_conn=connB", dbg)
            self.assertIn("alpn=h2", dbg)

            # Without frostbyte_conn, server_alpn is recorded as None
            req_no_conn = asyncio.run(
                addon.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent?alt=sse",
                    headers=hdrs,
                    raw_text=json.dumps({
                        "model": "gemini-4-hydrogen",
                        "project": "p1",
                        "request": {"contents": contents},
                    }),
                )
            )
            res_no_conn = addon.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_content=json.dumps(
                    {"response": {"usageMetadata": {"promptTokenCount": 135_100, "cachedContentTokenCount": 130_000}}}
                ).encode("utf-8"),
                metadata=req_no_conn.metadata,
            )
            self.assertIsNone(res_no_conn.usage_entry["server_alpn"])

    def test_prune_epochs_retains_up_to_256_sessions_with_lru_touch(self) -> None:
        import tempfile
        import time
        from pathlib import Path
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp:
            mitm_dir = Path(tmp) / "mitm"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            pipe = MitmPipeline(mitm_dir)
            now = time.time()
            # Seed 270 sessions (> old 64 cap, > new 256 cap); session 0 is oldest initially
            for i in range(270):
                sk = (f"sess-{i:03d}", "gemini-4-hydrogen")
                pipe._externalize_preserved_raw_indices[sk] = {2}
                pipe._prune_epochs[sk] = {
                    "mode": "externalize_pin",
                    "cutoff": 0,
                    "preserved_idx": None,
                    "stub_indices": [],
                    "model_summary_indices": [],
                    "externalize_raw_indices": [2],
                    "externalize_raw_parts": [],
                    "updated_at": now - (300 - i),
                }
            # Touch oldest session (sess-000) as actively reused -> must survive 256-session cap
            active_sk = ("sess-000", "gemini-4-hydrogen")
            pipe._prune_epochs[active_sk]["updated_at"] = now + 10.0
            pipe._save_prune_epochs()

            pipe2 = MitmPipeline(mitm_dir)
            self.assertEqual(len(pipe2._prune_epochs), 256)
            self.assertIn(active_sk, pipe2._externalize_preserved_raw_indices)
            self.assertNotIn(("sess-001", "gemini-4-hydrogen"), pipe2._externalize_preserved_raw_indices)


if __name__ == "__main__":
    unittest.main()
