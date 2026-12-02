"""Tests for MITM response usage telemetry and request generationConfig shaping."""

from __future__ import annotations

import gzip
import json
import unittest

import tests._path  # noqa: F401
from frostbyte.mitm_telemetry import (
    SSEUsageCollector,
    classify_turn_kind,
    compute_session_key,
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
        self.assertFalse(is_ide_helper_turn(1, "gemini-4-hydrogen-high", "HIGH"))
        self.assertFalse(is_ide_helper_turn(5, "gemini-3.5-flash-lite", "MINIMAL"))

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
            "FROSTBYTE_MITM_COMPACT_MIN_SIG_CHARS",
            "FROSTBYTE_MITM_COMPACT_SUMMARY_BUDGET",
        )
        saved_env = {k: os.environ.pop(k, None) for k in env_keys}
        try:
            defaults = default_shaping_config()
            self.assertFalse(defaults["adaptive_thinking"])
            self.assertTrue(defaults["auto_compact"])
            self.assertEqual(defaults["compact_mode"], "deterministic")
            self.assertEqual(defaults["compact_llm_model"], "gemini-3.5-flash-lite")
            self.assertEqual(defaults["thinking_budget_cap"], 4096)
            self.assertEqual(defaults["max_output_tokens_cap"], 16_384)
            self.assertEqual(defaults["compact_min_messages"], 36)
            self.assertEqual(defaults["compact_min_chars"], 96_000)
            self.assertEqual(defaults["compact_min_sig_chars"], 30_000)
            self.assertEqual(defaults["compact_summary_budget"], 3_500)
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
                    "compact_min_sig_chars": 25_000,
                    "compact_summary_budget": 10_000,
                },
            )
            self.assertTrue(saved["auto_compact"])
            self.assertEqual(saved["compact_mode"], "llm_fallback")
            self.assertEqual(saved["compact_min_messages"], 100)
            self.assertEqual(saved["compact_min_sig_chars"], 25_000)
            # Out-of-bounds / boolean ints should be ignored safely
            rejected = save_shaping_config(
                m_dir,
                {
                    "auto_compact": "yes",
                    "compact_mode": "bogus",
                    "compact_min_messages": True,
                    "compact_min_chars": 100,
                    "compact_min_sig_chars": 100,
                    "compact_summary_budget": 100,
                },
            )
            self.assertTrue(rejected["auto_compact"])
            self.assertEqual(rejected["compact_mode"], "llm_fallback")
            self.assertEqual(rejected["compact_min_messages"], 100)
            self.assertEqual(rejected["compact_chars"] if "compact_chars" in rejected else rejected["compact_min_chars"], 350_000)
            self.assertEqual(rejected["compact_min_sig_chars"], 25_000)
            self.assertEqual(load_shaping_config(m_dir)["compact_summary_budget"], 10_000)
            disabled_sig = save_shaping_config(m_dir, {"compact_min_sig_chars": 0})
            self.assertEqual(disabled_sig["compact_min_sig_chars"], 0)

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

    def test_session_thinking_pin_prevents_mid_session_drift_and_isolates_sessions(self) -> None:
        pins: dict[str, dict] = {}
        sys_cfg = {"systemInstruction": {"parts": [{"text": "sys"}]}, "tools": [{"name": "read_file"}]}
        c1 = [{"role": "user", "parts": [{"text": "session one start"}]}]
        c1_turn2 = c1 + [
            {"role": "model", "parts": [{"functionCall": {"name": "read_file", "args": {}}}]},
            {"role": "user", "parts": [{"functionResponse": {"name": "read_file", "response": {"output": "1: ok"}}}]},
        ]
        c2 = [{"role": "user", "parts": [{"text": "session two start"}]}]

        k1 = compute_session_key(sys_cfg, c1, model="gemini-4-hydrogen")
        k1_turn2 = compute_session_key(sys_cfg, c1_turn2, model="gemini-4-hydrogen")
        k2 = compute_session_key(sys_cfg, c2, model="gemini-4-hydrogen")
        self.assertEqual(k1, k1_turn2)
        self.assertNotEqual(k1, k2)

        # Turn 1 of session 1 establishes HIGH pin (and even with adaptive_thinking=True on turn 2, keeps HIGH)
        w1 = {**sys_cfg, "generationConfig": {"thinkingConfig": {"thinkingLevel": "HIGH"}}}
        r1 = shape_generation_config(
            w1, c1, adaptive_thinking=True, session_key=k1, session_pins=pins, pin_thinking_level=True
        )
        self.assertFalse(r1["shaped"])
        self.assertEqual(pins[k1], {"thinking_level": "HIGH"})

        # Turn 2 is routine_tool: adaptive_thinking must NOT flip HIGH->LOW mid-session
        w1_t2 = {**sys_cfg, "generationConfig": {"thinkingConfig": {"thinkingLevel": "HIGH"}}}
        r1_t2 = shape_generation_config(
            w1_t2, c1_turn2, adaptive_thinking=True, session_key=k1_turn2, session_pins=pins, pin_thinking_level=True
        )
        self.assertFalse(r1_t2["shaped"])
        self.assertEqual(w1_t2["generationConfig"]["thinkingConfig"]["thinkingLevel"], "HIGH")

        # If client tries switching MEDIUM mid-session on session 1, pin restores HIGH
        w1_t3 = {**sys_cfg, "generationConfig": {"thinkingConfig": {"thinkingLevel": "MEDIUM"}}}
        r1_t3 = shape_generation_config(
            w1_t3, c1_turn2, adaptive_thinking=False, session_key=k1_turn2, session_pins=pins, pin_thinking_level=True
        )
        self.assertTrue(r1_t3["shaped"])
        self.assertEqual(r1_t3["thinking_level"], "HIGH")
        self.assertEqual(w1_t3["generationConfig"]["thinkingConfig"]["thinkingLevel"], "HIGH")

        # Separate session 2 pins its own MEDIUM level without interfering with session 1
        w2 = {**sys_cfg, "generationConfig": {"thinkingConfig": {"thinkingLevel": "MEDIUM"}}}
        r2 = shape_generation_config(
            w2, c2, adaptive_thinking=False, session_key=k2, session_pins=pins, pin_thinking_level=True
        )
        self.assertFalse(r2["shaped"])
        self.assertEqual(pins[k2], {"thinking_level": "MEDIUM"})
        self.assertEqual(pins[k1], {"thinking_level": "HIGH"})


if __name__ == "__main__":
    unittest.main()
