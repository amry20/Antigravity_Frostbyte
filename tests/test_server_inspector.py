"""Unit tests for passive read-only ServerIntelStore and extended usageMetadata capture."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


class TestServerInspector(unittest.TestCase):
    def test_control_endpoint_capture_redacts_secrets_and_works_when_compactor_off(self) -> None:
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp:
            m_dir = Path(tmp)
            pipe = MitmPipeline(mitm_dir=m_dir)
            pipe.compactor_priority = "off"  # Ensure passive capture works even with rewrites off

            req_out = asyncio.run(
                pipe.process_request(
                    host="aicode.googleapis.com",
                    path="/v1alpha:fetchConfig",
                    method="GET",
                )
            )
            self.assertIsNone(req_out.rewritten_text)
            payload = {
                "experimentConfig": {
                    "experimentFlags": [
                        {"name": "enable-test-flag", "boolValue": True},
                    ]
                },
                "availableExperiences": [
                    {
                        "name": "gemini-4-hydrogen-high",
                        "surfaceConfig": {
                            "modelExperiments": {
                                "CASCADE_USE_EXPERIMENT_CHECKPOINTER": {"boolValue": True},
                                "CASCADE_PROMPT_CACHING_MODE": {"stringValue": "explicit"},
                            }
                        },
                    }
                ],
                "userEmail": "secret@example.com",
                "authToken": "Bearer ya29.supersecret",
            }
            resp_out = pipe.process_response(
                host="aicode.googleapis.com",
                path="/v1alpha:fetchConfig",
                method="GET",
                status_code=200,
                headers={"content-type": "application/json", "x-goog-safety": "ok", "set-cookie": "SID=secret"},
                raw_text=json.dumps(payload),
                metadata=req_out.metadata,
            )
            self.assertIsNone(resp_out.rewritten_text)

            req_exp = asyncio.run(
                pipe.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:listExperiments",
                    method="POST",
                )
            )
            pipe.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:listExperiments",
                method="POST",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_text=json.dumps(
                    {
                        "experimentIds": ["exp_101", "exp_202"],
                        "flags": {"enable_explicit_cache": True, "max_tool_chars": 32768},
                    }
                ),
                metadata=req_exp.metadata,
            )

            intel = json.loads((m_dir / "server_intel.json").read_text(encoding="utf-8"))
            fc_summ = intel["endpoints"]["fetchConfig"]["summary"]
            self.assertTrue(fc_summ["experiment_flags"]["enable-test-flag"])
            self.assertEqual(
                fc_summ["experiences"]["gemini-4-hydrogen-high"]["modelExperiments"]["CASCADE_PROMPT_CACHING_MODE"],
                "explicit",
            )
            raw_dump = json.dumps(intel)
            self.assertNotIn("secret@example.com", raw_dump)
            self.assertNotIn("ya29.supersecret", raw_dump)
            self.assertNotIn("SID=secret", raw_dump)
            self.assertIn("x-goog-safety", intel["endpoints"]["fetchConfig"]["headers"])
            exp_flags = intel["endpoints"]["listExperiments"]["summary"]["flags"]
            self.assertEqual(exp_flags["experimentIds"], ["exp_101", "exp_202"])
            self.assertTrue(exp_flags["flags.enable_explicit_cache"])

    def test_content_response_captures_usage_extra_headers_and_zero_cache_anomaly(self) -> None:
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp:
            m_dir = Path(tmp)
            pipe = MitmPipeline(mitm_dir=m_dir)
            req_res = asyncio.run(
                pipe.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent?alt=sse",
                    raw_text=json.dumps(
                        {
                            "model": "gemini-4-hydrogen",
                            "request": {
                                "systemInstruction": {"parts": [{"text": "Sys\nConversation ID: conv-intel-1"}]},
                                "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
                            },
                        }
                    ),
                )
            )
            pipe.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:streamGenerateContent?alt=sse",
                status_code=200,
                headers={
                    "content-type": "application/json",
                    "x-goog-backend": "replica-b",
                    "authorization": "Bearer must-not-appear",
                },
                raw_content=json.dumps(
                    {
                        "response": {
                            "usageMetadata": {
                                "promptTokenCount": 42000,
                                "cachedContentTokenCount": 0,
                                "candidatesTokenCount": 120,
                                "thoughtsTokenCount": 80,
                                "totalTokenCount": 42200,
                                "trafficType": "ON_DEMAND",
                                "toolUsePromptTokenCount": 512,
                                "promptTokensDetails": [{"modality": "TEXT", "tokenCount": 42000}],
                            }
                        }
                    }
                ).encode("utf-8"),
                metadata=req_res.metadata,
            )

            intel = json.loads((m_dir / "server_intel.json").read_text(encoding="utf-8"))
            self.assertIn("trafficType", intel["usage_metadata_keys"])
            self.assertIn("toolUsePromptTokenCount", intel["usage_metadata_keys"])
            self.assertEqual(intel["response_headers"]["x-goog-backend"], "replica-b")
            self.assertNotIn("authorization", intel["response_headers"])
            self.assertEqual(intel["usage_extra_samples"][0]["extra"]["trafficType"], "ON_DEMAND")
            self.assertEqual(len(intel["zero_cache_events"]), 1)
            self.assertEqual(intel["zero_cache_events"][0]["prompt_tokens"], 42000)

    def test_sys_pin_refresh_is_recorded_in_server_intel(self) -> None:
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp:
            m_dir = Path(tmp)
            pipe = MitmPipeline(mitm_dir=m_dir)
            base = {
                "model": "gemini-4-hydrogen",
                "request": {
                    "systemInstruction": {
                        "parts": [{"text": "<user_rules>\n<RULE[user_global]>\nRule v1\n</RULE[user_global]>\n</user_rules>\nConversation ID: conv-pin-1"}]
                    },
                    "tools": [{"functionDeclarations": [{"name": "read_file", "description": "Read a file"}]}],
                    "contents": [{"role": "user", "parts": [{"text": "step 1"}]}],
                },
            }
            asyncio.run(
                pipe.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent?alt=sse",
                    raw_text=json.dumps(base),
                )
            )
            mutated = {
                "model": "gemini-4-hydrogen",
                "request": {
                    "systemInstruction": {
                        "parts": [{"text": "<user_rules>\n<RULE[user_global]>\nRule v2 updated\n</RULE[user_global]>\n</user_rules>\nConversation ID: conv-pin-1"}]
                    },
                    "tools": [
                        {
                            "functionDeclarations": [
                                {"name": "read_file", "description": "Read a file"},
                                {"name": "edit_file", "description": "Edit a file"},
                            ]
                        }
                    ],
                    "contents": [{"role": "user", "parts": [{"text": "step 2"}]}],
                },
            }
            asyncio.run(
                pipe.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent?alt=sse",
                    raw_text=json.dumps(mutated),
                )
            )
            intel = json.loads((m_dir / "server_intel.json").read_text(encoding="utf-8"))
            self.assertEqual(len(intel["sys_pin_events"]), 1)
            self.assertTrue(len(intel["sys_pin_events"][0]["changed_groups"]) >= 1)

    def test_fetch_config_pipeline_rewrites_snapshots_and_ambient_skill_cap(self) -> None:
        from frostbyte.mitm_pipeline import MitmPipeline
        from frostbyte.mitm_telemetry import save_shaping_config

        with tempfile.TemporaryDirectory() as tmp:
            m_dir = Path(tmp)
            save_shaping_config(
                m_dir,
                {
                    "compactor_priority": "native_only",
                    "native_checkpoint_max_tokens": 240_000,
                    "native_checkpoint_model": "MODEL_GOOGLE_GEMINI_2_5_FLASH_LITE",
                    "native_checkpoint_strip_snapshots": True,
                    "ambient_skill_desc_max_chars": 160,
                },
            )
            pipe = MitmPipeline(mitm_dir=m_dir)
            req_out = asyncio.run(
                pipe.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:fetchConfig",
                    method="POST",
                )
            )
            payload = {
                "experimentConfig": {
                    "experimentFlags": [
                        {"name": "ambient_skill_description_max_chars", "stringValue": "0"},
                    ]
                },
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
                                            "strategy": "CHECKPOINT_STRATEGY_SAME_MODEL",
                                            "use_last_planner_model": True,
                                        }
                                    )
                                }
                            }
                        },
                    }
                ],
            }
            resp_out = pipe.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:fetchConfig",
                method="POST",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_text=json.dumps(payload),
                metadata=req_out.metadata,
            )
            self.assertIsNotNone(resp_out.rewritten_text)
            rewritten = json.loads(resp_out.rewritten_text)
            self.assertEqual(
                rewritten["experimentConfig"]["experimentFlags"][0]["stringValue"],
                "160",
            )
            ckpt = json.loads(
                rewritten["availableExperiences"][0]["surfaceConfig"]["modelExperiments"][
                    "CASCADE_USE_EXPERIMENT_CHECKPOINTER"
                ]["stringValue"]
            )
            self.assertFalse(ckpt["include_artifact_snapshots"])
            self.assertFalse(ckpt["include_running_task_snapshots"])
            self.assertFalse(ckpt["include_subagent_snapshots"])
            self.assertEqual(ckpt["checkpoint_model"], "MODEL_GOOGLE_GEMINI_2_5_FLASH_LITE")
            self.assertEqual(pipe.stats["native_checkpoint_rewrites"], 1)
            self.assertEqual(pipe.stats["fetch_config_rewrites"], 1)

            # ServerIntelStore must still observe raw upstream values (unrewritten)
            intel = json.loads((m_dir / "server_intel.json").read_text(encoding="utf-8"))
            fc = intel["endpoints"]["fetchConfig"]["summary"]
            self.assertEqual(fc["experiment_flags"]["ambient_skill_description_max_chars"], "0")
            raw_ckpt = fc["experiences"]["gemini-3.8-flash-tiered"]["modelExperiments"][
                "CASCADE_USE_EXPERIMENT_CHECKPOINTER"
            ]
            self.assertTrue(raw_ckpt["include_artifact_snapshots"])

            # With compactor_priority=frostbyte_only, ambient_skill_desc_max_chars still applies
            save_shaping_config(m_dir, {"compactor_priority": "frostbyte_only"})
            pipe._refresh_shaping_config(force=True)
            req_out2 = asyncio.run(
                pipe.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:fetchConfig",
                    method="POST",
                )
            )
            payload2 = {
                "experimentConfig": {
                    "experimentFlags": [
                        {"name": "ambient_skill_description_max_chars", "stringValue": "0"},
                    ]
                },
                "availableExperiences": [
                    {
                        "name": "gemini-3.8-flash-tiered",
                        "surfaceConfig": {
                            "modelExperiments": {
                                "CASCADE_USE_EXPERIMENT_CHECKPOINTER": {
                                    "stringValue": json.dumps({"include_artifact_snapshots": True})
                                }
                            }
                        },
                    }
                ],
            }
            resp_out2 = pipe.process_response(
                host="daily-cloudcode-pa.googleapis.com",
                path="/v1internal:fetchConfig",
                method="POST",
                status_code=200,
                headers={"content-type": "application/json"},
                raw_text=json.dumps(payload2),
                metadata=req_out2.metadata,
            )
            rewritten2 = json.loads(resp_out2.rewritten_text)
            self.assertEqual(
                rewritten2["experimentConfig"]["experimentFlags"][0]["stringValue"],
                "160",
            )
            ckpt2 = json.loads(
                rewritten2["availableExperiences"][0]["surfaceConfig"]["modelExperiments"][
                    "CASCADE_USE_EXPERIMENT_CHECKPOINTER"
                ]["stringValue"]
            )
            self.assertTrue(ckpt2["include_artifact_snapshots"])


if __name__ == "__main__":
    unittest.main()
