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
        self.assertFalse(is_ide_helper_turn(2, "gemini-4-hydrogen", "MINIMAL"))
        self.assertFalse(is_ide_helper_turn(1, "gemini-4-hydrogen-high", "HIGH"))
        self.assertFalse(is_ide_helper_turn(7, "gemini-3.5-flash-lite", "MINIMAL"))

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
            "FROSTBYTE_MITM_COMPACT_SUMMARY_BUDGET",
            "FROSTBYTE_MITM_COMPACT_KEEP_RECENT_TURNS",
        )
        saved_env = {k: os.environ.pop(k, None) for k in env_keys}
        try:
            defaults = default_shaping_config()
            self.assertFalse(defaults["adaptive_thinking"])
            self.assertTrue(defaults["auto_compact"])
            self.assertEqual(defaults["compact_mode"], "deterministic")
            self.assertEqual(defaults["compact_llm_model"], "gemini-2.5-flash-lite")
            self.assertEqual(defaults["thinking_budget_cap"], 4096)
            self.assertEqual(defaults["max_output_tokens_cap"], 16_384)
            self.assertEqual(defaults["compact_min_messages"], 48)
            self.assertEqual(defaults["compact_min_chars"], 240_000)
            self.assertEqual(defaults["compact_summary_budget"], 8_000)
            self.assertEqual(defaults["compact_keep_recent_turns"], 6)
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
                    "compact_mode": "llm_fallback",
                    "compact_min_messages": 100,
                    "compact_min_chars": 350_000,
                    "compact_summary_budget": 10_000,
                },
            )
            self.assertTrue(saved["auto_compact"])
            self.assertEqual(saved["compact_mode"], "llm_fallback")
            self.assertEqual(saved["compact_min_messages"], 100)
            # Out-of-bounds / boolean ints should be ignored safely
            rejected = save_shaping_config(
                m_dir,
                {"auto_compact": "yes", "compact_mode": "bogus", "compact_min_messages": True, "compact_min_chars": 100, "compact_summary_budget": 100},
            )
            self.assertTrue(rejected["auto_compact"])
            self.assertEqual(rejected["compact_mode"], "llm_fallback")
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
            self.assertEqual(default_shaping_config()["disabled_prompt_components"], [])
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
            self.assertTrue(dflt["model_condense_enabled"])
            self.assertEqual(dflt["model_condense_min_chars"], 2500)
            self.assertEqual(dflt["model_condense_budget"], 900)
            self.assertEqual(dflt["model_condense_mode"], "llm_fallback")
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

            raw_text = "Long assistant output.\n" * 200
            with patch.object(addon_mod.urllib.request, "build_opener", return_value=_FakeOpener()):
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
            self.assertEqual(reloaded["five_hour"]["remaining_pct"], 40.0)
            self.assertEqual(reloaded["five_hour"]["used_pct"], 60.0)
            self.assertEqual(reloaded["five_hour"]["label"], "Claude 4.5")
            self.assertTrue(reloaded["one_week"]["available"])
            self.assertEqual(reloaded["one_week"]["remaining_pct"], 82.0)
            self.assertEqual(reloaded["one_week"]["used_pct"], 18.0)
            self.assertEqual(reloaded["one_week"]["reset_at"], "2026-12-08T16:00:00Z")
            self.assertEqual(len(reloaded["groups"]), 2)


if __name__ == "__main__":
    unittest.main()
