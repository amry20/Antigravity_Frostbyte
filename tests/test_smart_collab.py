"""Tests for Tri-Tier Smart Model Collaboration (Helper + Web Relay + Main Model)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from frostbyte import collab_blackboard, smart_router, web_relay_client, web_relay_store  # noqa: E402
from frostbyte.config import Config  # noqa: E402
from frostbyte.dashboard import make_handler  # noqa: E402
from frostbyte.hook import handle_pre_invocation, process_hook_payload  # noqa: E402
from frostbyte.mitm_pipeline import MitmPipeline  # noqa: E402
from frostbyte.quota_tracker import save_quota_auth  # noqa: E402


class TestSmartCollab(unittest.TestCase):
    def test_secret_scrubber_and_sensitive_files(self) -> None:
        raw = (
            "Authorization: Bearer super-secret-jwt-123456\n"
            "Cookie: SID=abc; __Secure-1PSID=verysecretcookie\n"
            "API_KEY=AIzaSyDummyKey1234567890123456789\n"
            "OPENAI_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz1234\n"
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAK\n-----END RSA PRIVATE KEY-----\n"
        )
        cleaned, kinds = smart_router.scrub_secrets(raw)
        self.assertNotIn("super-secret-jwt-123456", cleaned)
        self.assertNotIn("verysecretcookie", cleaned)
        self.assertNotIn("AIzaSyDummyKey", cleaned)
        self.assertNotIn("sk-proj-abcdefghijklmnopqrstuvwxyz", cleaned)
        self.assertNotIn("MIIEowIBAAK", cleaned)
        self.assertGreaterEqual(len(kinds), 4)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env").write_text("SECRET_TOKEN=topsecret\n", encoding="utf-8")
            (root / "sensor.py").write_text("def read_adc():\n    return 42\n", encoding="utf-8")
            ctx, files, _ = smart_router.pack_local_context(
                "Explain .env and sensor.py",
                hints=[".env", "sensor.py", "../outside.py"],
                cwd=root,
            )
            self.assertEqual(files, ["sensor.py"])
            self.assertNotIn("topsecret", ctx)
            self.assertIn("def read_adc", ctx)

    def test_smart_web_model_selection_and_capability_guard(self) -> None:
        self.assertEqual(smart_router.pick_smart_web_model("Apa itu MQTT?", preferred_model="smart"), ("fast", "low"))
        # Quota downgrade applies to test RUNS, not to reasoning prompts that merely
        # mention tests: a plan/debate must not run on the weakest reviewer tier.
        self.assertEqual(
            smart_router.pick_smart_web_model("Jalankan smoke test dan review test code pytest", preferred_model="smart", purpose="plan"),
            ("pro", "medium"),
        )
        self.assertEqual(
            smart_router.pick_smart_web_model("Jalankan smoke test pytest", preferred_model="pro", purpose="plan"),
            ("pro", "medium"),
        )
        self.assertEqual(
            smart_router.pick_smart_web_model("Jalankan smoke test pytest", preferred_model="smart", purpose="qa"),
            ("fast", "low"),
        )
        self.assertEqual(
            smart_router.pick_smart_web_model(
                "Modified Files: tests/test_web_relay.py\nInspect the patch below",
                preferred_model="smart",
                purpose="post_fix_review",
            ),
            ("fast", "low"),
        )
        self.assertEqual(
            smart_router.pick_smart_web_model(
                "Modified Files: tests\\test_web_relay.py\nInspect the patch below",
                preferred_model="smart",
                purpose="post_fix_review",
            ),
            ("fast", "low"),
        )
        self.assertEqual(
            smart_router.pick_smart_web_model("Bandingkan arsitektur MQTT vs CoAP untuk telemetry", preferred_model="smart"),
            ("pro", "medium"),
        )
        self.assertEqual(
            smart_router.pick_smart_web_model("Analisis root cause race condition deadlock di DSP FFT", preferred_model="smart"),
            ("thinking", "high"),
        )
        # Explicit override is honored verbatim
        self.assertEqual(
            smart_router.pick_smart_web_model("Apa itu MQTT?", preferred_model="pro"),
            ("pro", "medium"),
        )
        # Capability guard falls back to pro when thinking isn't available
        state_no_think = {
            "available_models": [
                {"id": "1", "name": "Fast", "mode_category": "MODE_CATEGORY_FAST"},
                {"id": "2", "name": "Pro", "mode_category": "MODE_CATEGORY_PRO"},
            ]
        }
        self.assertEqual(
            smart_router.pick_smart_web_model(
                "Debug deadlock algoritma",
                preferred_model="smart",
                state=state_no_think,
            ),
            ("pro", "high"),
        )
        # Test/smoke/Python-script requests stay on fast/low even when post_fix_review diff contains 'bug'/'error'
        self.assertEqual(
            smart_router.pick_smart_web_model(
                "Task Goal: pakai script python untuk test ke web relay jangan model Neon\nModified Files: src/frostbyte/hook.py\n\n### Git Diff\n+ fixed bug and deadlock error",
                preferred_model="smart",
                purpose="post_fix_review",
                state=state_no_think,
            ),
            ("fast", "low"),
        )
        # Routine non-test post_fix_review ignores boilerplate 'bug'/'Review'/'Plan' and Recent Verification pytest -> stays fast/low
        self.assertEqual(
            smart_router.pick_smart_web_model(
                "[FrostByte 3-Engineer Mini Team | Stage-2 Post-Fix Review]\nTask Goal: Perbaiki alur auth\nModified Files: src/frostbyte/hook.py\nRecent Verification Invoked (exit status unverified): python -m pytest -q\nInspect the patch below for bugs\n\n### Git Diff\n+ fixed bug thread timeout",
                preferred_model="smart",
                purpose="post_fix_review",
                state=state_no_think,
            ),
            ("fast", "low"),
        )
        # Architectural Task Goal in post_fix_review still selects pro/medium cleanly
        self.assertEqual(
            smart_router.pick_smart_web_model(
                "Task Goal: Bandingkan arsitektur auth proxy\nModified Files: src/frostbyte/hook.py\nInspect the patch below for bugs",
                preferred_model="smart",
                purpose="post_fix_review",
                state=state_no_think,
            ),
            ("pro", "medium"),
        )
        # Explicit pro/neon override is capped to fast/low for smoke/test prompts
        self.assertEqual(
            smart_router.pick_smart_web_model(
                "smoke test web relay dengan script python",
                preferred_model="pro",
            ),
            ("fast", "low"),
        )
        # Long (>240 chars) Q&A/log-paste prompts without architecture/deep-debug keywords stay fast/low
        self.assertEqual(
            smart_router.pick_smart_web_model(
                "Saya lihat kenapa saat mengirim data ada error seperti ini?\n" + ("17:26:33 web_relay failed 12896 chars 0 chars 77125ms\n" * 5),
                preferred_model="smart",
            ),
            ("fast", "low"),
        )

    def test_stage_b_helper_gatekeeper_and_timeout_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mitm_dir = Path(tmp) / "mitm"
            mitm_dir.mkdir()
            save_quota_auth(mitm_dir, {"host": "cloudcode-pa.googleapis.com", "authorization": "Bearer tok"})

            fake_resp = {
                "route": "hybrid_pack",
                "web_model": "thinking",
                "relay_topic": "adc-drift",
                "needs_local_context": True,
                "target_hints": ["adc.c"],
                "reason": "analytical code question",
            }
            with patch.object(smart_router, "call_helper_llm_json", return_value=fake_resp) as m_helper:
                dec = smart_router.classify_prompt_hybrid(
                    "Kenapa pembacaan adc.c mengalami drift saat suhu naik?",
                    policy="smart",
                    preferred_model="smart",
                    mitm_dir=mitm_dir,
                    quota_low=False,
                    prev_goal="refactor adc",
                    prev_route="tools",
                )
                # Even prompts that look like short continuations still consult Gemini 3.5 Flash in LLM-first mode
                dec2 = smart_router.classify_prompt_hybrid(
                    "lanjutkan",
                    policy="smart",
                    preferred_model="smart",
                    mitm_dir=mitm_dir,
                    quota_low=False,
                    prev_goal="refactor adc",
                    prev_route="tools",
                )
            self.assertEqual(dec["route"], "hybrid_pack")
            self.assertEqual(dec["web_model"], "thinking")
            self.assertEqual(dec["router_source"], "helper_llm")
            self.assertEqual(dec["router_model"], "gemini-3.5-flash-lite")
            self.assertEqual(dec["relay_topic"], "adc-drift")
            self.assertEqual(m_helper.call_count, 2)
            self.assertEqual(m_helper.call_args_list[0].kwargs.get("helper_model"), "gemini-3.5-flash-lite")
            self.assertIn("previous_turn_route: tools", m_helper.call_args_list[1].args[0])
            self.assertEqual(dec2["router_source"], "helper_llm")

            # Timeout / failure falls back safely without raising
            with patch.object(smart_router, "call_helper_llm_json", return_value=None):
                fb_smart = smart_router.classify_prompt_hybrid(
                    "Butuh pertimbangan desain antrean pesan terdistribusi",
                    policy="smart",
                    preferred_model="smart",
                    mitm_dir=mitm_dir,
                    quota_low=False,
                )
                fb_cons = smart_router.classify_prompt_hybrid(
                    "Butuh pertimbangan desain antrean pesan terdistribusi",
                    policy="conservative",
                    preferred_model="smart",
                    mitm_dir=mitm_dir,
                    quota_low=False,
                )
            self.assertEqual(fb_smart["route"], "auto")
            self.assertEqual(fb_cons["route"], "tools")

    def test_quota_aware_shift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mitm_dir = Path(tmp) / "mitm"
            mitm_dir.mkdir()
            (mitm_dir / "quota_state.json").write_text(
                json.dumps({"five_hour": {"remaining_pct": 14.5}}),
                encoding="utf-8",
            )
            qp = smart_router.read_quota_pressure(mitm_dir)
            self.assertTrue(qp["low_quota"])
            self.assertEqual(qp["remaining_pct"], 14.5)

            dec = smart_router.classify_prompt_hybrid(
                "Kenapa sensor_parser.c lambat?",
                policy="aggressive",
                preferred_model="smart",
                mitm_dir=mitm_dir,
            )
            self.assertEqual(dec["route"], "hybrid_pack")
            self.assertEqual(dec["router_source"], "quota_shift")
            self.assertEqual(dec["web_model"], "thinking")

    def test_blackboard_single_consume_ttl_and_hook_followups(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cfg = Config(data_dir=tp)
            relay_dir = tp / "web_relay"
            collab_dir = tp / "collab"
            web_relay_store.update_state({"logged_in": True, "auto_route": True}, base_dir=relay_dir)

            # Expired advisory is dropped
            collab_blackboard.add_advisory_note(
                "conv-bb-1",
                source="web_relay",
                text="Old stale hint",
                ttl_sec=15.0,
                base_dir=collab_dir,
            )
            now_future = time.time() + 100.0
            self.assertIsNone(collab_blackboard.pop_next_advisory_note("conv-bb-1", now=now_future, base_dir=collab_dir))

            # Fresh advisory is injected exactly once on follow-up invocationNum=1
            collab_blackboard.add_advisory_note(
                "conv-bb-1",
                source="web_relay",
                purpose="plan",
                model="Gemini 3 Pro",
                text="1. Check DMA buffer alignment\n2. Verify CRC16",
                ttl_sec=180.0,
                base_dir=collab_dir,
            )
            out1 = handle_pre_invocation(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-bb-1",
                    "invocationNum": 1,
                    "lastUserInput": "lanjut",
                },
                config=cfg,
            )
            msg1 = out1["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("FrostByte Smart Collab Advisory", msg1)
            self.assertIn("DMA buffer alignment", msg1)

            # Next invocation has no unconsumed advisory left -> {}
            out2 = handle_pre_invocation(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-bb-1",
                    "invocationNum": 2,
                    "lastUserInput": "lanjut",
                },
                config=cfg,
            )
            self.assertEqual(out2, {})

    def test_pre_invocation_injects_cie_build_note(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cfg = Config(data_dir=tp)
            relay_dir = tp / "web_relay"
            collab_dir = tp / "collab"
            web_relay_store.update_state({"logged_in": True, "auto_route": True}, base_dir=relay_dir)
            collab_blackboard.update_blackboard(
                "conv-cie-1",
                {
                    "goal_summary": "g",
                    "cie_build_pending": True,
                    "expansion_state": "queued",
                    "expansion_queue": [
                        {"title": "Clamp relay concurrency", "why": "guard", "files": ["src/frostbyte/a.py"], "status": "approved"},
                    ],
                },
                base_dir=collab_dir,
            )
            out = handle_pre_invocation(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-cie-1",
                    "invocationNum": 1,
                    "lastUserInput": "lanjut",
                },
                config=cfg,
            )
            msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("FrostByte CIE - build now", msg)
            self.assertIn("Clamp relay concurrency", msg)
            b = collab_blackboard.load_blackboard("conv-cie-1", base_dir=collab_dir)
            self.assertEqual(b["expansion_active"]["title"], "Clamp relay concurrency")

    def test_loop_a_autonomous_grounding_max_hops(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            (tp / "adc.c").write_text("int read_adc(void) { return 123; }\n", encoding="utf-8")
            relay_dir = tp / "web_relay"
            collab_dir = tp / "collab"

            started_calls: list[dict] = []

            def _fake_start(**kwargs):
                tid = f"task_{len(started_calls) + 1:012d}"
                started_calls.append({"task_id": tid, **kwargs})
                return {"task_id": tid, "status": "running"}

            def _fake_wait(task_id, wait_seconds=25.0, base_dir=None):
                if task_id.endswith("1"):
                    return {
                        "task_id": task_id,
                        "status": "completed",
                        "conversation_id": "c_web_1",
                        "request_id": "req_1",
                        "response_id": "resp_1",
                        "model": "thinking",
                        "model_display": "Gemini Thinking",
                        "display_text": "Please share the file adc.c so I can inspect the implementation.",
                    }
                return {
                    "task_id": task_id,
                    "status": "completed",
                    "conversation_id": "c_web_1",
                    "request_id": "req_2",
                    "response_id": "resp_2",
                    "model": "thinking",
                    "model_display": "Gemini Thinking",
                    "display_text": "read_adc returns hardcoded 123 without reading ADC hardware register.",
                }

            with (
                patch.object(web_relay_client, "start_background_turn", side_effect=_fake_start),
                patch.object(web_relay_client, "wait_for_task", side_effect=_fake_wait),
            ):
                res = smart_router.run_collab_job(
                    {
                        "session_key": "sess-loop-a",
                        "purpose": "consult",
                        "prompt": "Why is adc.c returning constant value?",
                        "model": "thinking",
                        "effort": "high",
                        "hints": ["adc.c"],
                        "max_hops": 2,
                        "relay_dir": str(relay_dir),
                        "collab_dir": str(collab_dir),
                        "cwd": str(tp),
                    }
                )

            self.assertTrue(res["ok"])
            self.assertEqual(res["hops_used"], 2)
            self.assertEqual(len(started_calls), 2)
            self.assertIn("read_adc", started_calls[1]["prompt"])
            note = collab_blackboard.pop_next_advisory_note("sess-loop-a", base_dir=collab_dir)
            self.assertIsNotNone(note)
            self.assertIn("hardcoded 123", note["text"])

    def test_stuck_loop_telemetry_triggers_consult_signal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            collab_dir = Path(tmp) / "collab"
            # Helper calls are always ignored
            s_help = collab_blackboard.record_telemetry_signal(
                "sess-stuck", turn_kind="tool_error", is_helper=True, base_dir=collab_dir
            )
            self.assertFalse(s_help["can_consult"])

            s1 = collab_blackboard.record_telemetry_signal(
                "sess-stuck", turn_kind="tool_error", base_dir=collab_dir
            )
            self.assertFalse(s1["can_consult"])
            s2 = collab_blackboard.record_telemetry_signal(
                "sess-stuck", turn_kind="tool_error", base_dir=collab_dir
            )
            # streak=2 no longer triggers a consult (was over-firing on benign tool
            # output / gate denials); the threshold is now 3.
            self.assertFalse(s2["can_consult"])
            s3 = collab_blackboard.record_telemetry_signal(
                "sess-stuck", turn_kind="tool_error", base_dir=collab_dir
            )
            self.assertTrue(s3["can_consult"])
            self.assertEqual(s3["stuck_reason"], "tool_error_streak=3")

    def test_dashboard_collab_endpoints_and_policy_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            mitm_dir = tp / "mitm"
            mitm_dir.mkdir()
            (mitm_dir / "events.jsonl").write_text("", encoding="utf-8")
            (mitm_dir / "usage.jsonl").write_text("", encoding="utf-8")
            cfg = Config(data_dir=tp)

            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, mitm_dir=mitm_dir))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                # 1. Policy save & sync
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/web-relay/auto-route",
                    data=json.dumps({
                        "auto_route": True,
                        "auto_route_policy": "aggressive",
                        "auto_route_model": "smart",
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as resp:
                    st = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(st["auto_route"])
                self.assertEqual(st["auto_route_policy"], "aggressive")
                self.assertEqual(st["auto_route_model"], "smart")
                self.assertIn("collab", st)

                # 2. Invalid policy returns 400
                bad_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/web-relay/auto-route",
                    data=json.dumps({"auto_route_policy": "bogus"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_req, timeout=3)
                self.assertEqual(ctx.exception.code, 400)

                # 3. Collab status & dispatch endpoint
                with (
                    patch.object(web_relay_client, "start_background_turn", return_value={"task_id": "task_000011112222"}),
                    patch.object(smart_router, "trigger_collab_job_thread"),
                ):
                    d_req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/collab/dispatch",
                        data=json.dumps({
                            "session_key": "sess-dash-1",
                            "prompt": "Check system architecture",
                            "model": "pro",
                        }).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(d_req, timeout=3) as resp:
                        d_body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(d_body["ok"])
                    self.assertEqual(d_body["task_id"], "task_000011112222")

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/collab/status", timeout=3) as resp:
                    cs = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(cs["ok"])
                self.assertIn("stats", cs)

                # 4. Inline grace wait returns answer when Web Relay completes fast
                with (
                    patch.object(web_relay_client, "start_background_turn", return_value={"task_id": "task_000033334444"}),
                    patch.object(
                        web_relay_client,
                        "wait_for_task",
                        return_value={"task_id": "task_000033334444", "status": "completed", "display_text": "Fast inline answer", "model_display": "4 Hydrogen"},
                    ),
                    patch.object(smart_router, "trigger_collab_job_thread"),
                ):
                    w_req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/collab/dispatch",
                        data=json.dumps({"session_key": "sess-dash-1", "prompt": "What is CRC16?", "model": "fast", "wait_seconds": 3.5}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(w_req, timeout=3) as resp:
                        w_body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(w_body["status"], "completed")
                    self.assertEqual(w_body["text"], "Fast inline answer")
                    self.assertEqual(w_body["model_display"], "4 Hydrogen")
            finally:
                server.shutdown()
                server.server_close()

    def test_collab_brief_and_inline_answer_handoff(self) -> None:
        from frostbyte import hook as fb_hook

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cfg = Config(data_dir=tp)
            relay_dir = tp / "web_relay"
            mitm_dir = tp / "mitm"
            collab_dir = tp / "collab"
            mitm_dir.mkdir()
            (mitm_dir / "usage.jsonl").write_text(
                json.dumps({"ts": "2026-12-14T12:00:00Z", "model": "gemini-4-hydrogen", "turn_kind": "reasoning", "prompt_tokens": 1000, "cached_tokens": 900}) + "\n",
                encoding="utf-8",
            )
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart", "auto_route_model": "smart"},
                base_dir=relay_dir,
            )
            web_relay_store.append_auto_route_log(
                {"conversation_id": "conv-brief-1", "route": "web_relay", "reason": "qa", "model": "fast", "prompt_preview": "Authorization: Bearer secret-tok-123"},
                base_dir=relay_dir,
            )
            brief = smart_router.pack_collab_brief(
                session_key="conv-brief-1",
                decision={"route": "web_relay", "web_model": "fast", "router_model": "gemini-3.5-flash-lite", "reason": "runtime status"},
                include_logs=True,
                relay_dir=relay_dir,
                mitm_dir=mitm_dir,
                collab_dir=collab_dir,
                prev_goal="check Authorization: Bearer secret-abc-999",
                prev_route="tools",
            )
            self.assertIn("FrostByte 3-Engineer Mini Team", brief)
            self.assertIn("Recent auto-route logs", brief)
            self.assertNotIn("secret-tok-123", brief)
            self.assertNotIn("secret-abc-999", brief)

            # Test handle_pre_invocation ANSWER READY injection when dispatch finishes within grace window
            save_quota_auth(mitm_dir, {"host": "cloudcode-pa.googleapis.com", "authorization": "Bearer tok"})
            with (
                patch.dict("os.environ", {"PYTEST_CURRENT_TEST": ""}, clear=False),
                patch.object(
                    smart_router,
                    "call_helper_llm_json",
                    return_value={
                        "route": "web_relay",
                        "web_model": "fast",
                        "needs_runtime_brief": True,
                        "reason": "session routing query",
                    },
                ),
                patch.object(
                    fb_hook,
                    "_try_dashboard_collab_dispatch",
                    return_value={"ok": True, "task_id": "task_999900001111", "status": "completed", "text": "Dieksekusi oleh Web Relay.", "model_display": "4 Hydrogen"},
                ),
            ):
                out = fb_hook.handle_pre_invocation(
                    {"hookEventName": "PreInvocation", "conversationId": "conv-brief-1", "invocationNum": 0, "lastUserInput": "siapa yang eksekusi tadi?"},
                    config=cfg,
                )
            msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("FrostByte Web Relay ANSWER READY", msg)
            self.assertIn("4 Hydrogen", msg)
            self.assertIn("Dieksekusi oleh Web Relay.", msg)

    def test_quota_auth_ua_protection_and_helper_error_tracking(self) -> None:
        import io
        from frostbyte.mitm_pipeline import MitmPipeline
        from frostbyte.quota_tracker import load_quota_auth

        with tempfile.TemporaryDirectory() as tmp:
            mitm_dir = Path(tmp) / "mitm"
            mitm_dir.mkdir()
            pipe = MitmPipeline(mitm_dir)

            # 1. Valid generateContent hub UA is saved
            pipe._capture_quota_auth(
                host="daily-cloudcode-pa.googleapis.com",
                headers={"authorization": "Bearer tok1", "user-agent": "antigravity/hub/2.40.0 (aidev_client)"},
                path="/v1internal:streamGenerateContent",
                raw_text='{"project":"aicode-consumers"}',
            )
            # 2. cascadeNuxes / telemetry Electron UA is ignored and does not poison hub UA
            pipe._capture_quota_auth(
                host="daily-cloudcode-pa.googleapis.com",
                headers={"authorization": "Bearer tok2", "user-agent": "Mozilla/5.0 Electron/32.0"},
                path="/v1internal/cascadeNuxes",
                raw_text="{}",
            )
            # 3. fetchAvailableModels with non-hub UA updates token/endpoint but preserves hub UA
            pipe._capture_quota_auth(
                host="daily-cloudcode-pa.googleapis.com",
                headers={"authorization": "Bearer tok3", "user-agent": "node-fetch/1.0"},
                path="/v1internal:fetchAvailableModels",
                raw_text="{}",
            )
            qa = load_quota_auth(mitm_dir)
            self.assertEqual(qa["authorization"], "Bearer tok3")
            self.assertIn("antigravity/hub", qa["user_agent"])

            # 4. call_helper_llm_json records HTTP error code cleanly and classify_prompt_hybrid propagates it
            http_err = urllib.error.HTTPError(
                "https://daily-cloudcode-pa.googleapis.com/v1internal:generateContent",
                401,
                "Unauthorized",
                {},
                io.BytesIO(b'{"error":{"code":401}}'),
            )
            with patch("urllib.request.OpenerDirector.open", side_effect=http_err):
                dec = smart_router.classify_prompt_hybrid(
                    "Butuh saran arsitektur distribusi data",
                    policy="smart",
                    preferred_model="smart",
                    mitm_dir=mitm_dir,
                )
            self.assertEqual(dec["route"], "auto")
            self.assertEqual(dec["helper_error"], "http_401")
            self.assertIn("http_401", dec["reason"])

    def test_mini_team_git_diff_audit_handoff_and_long_wait(self) -> None:
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            repo = tp / "repo"
            repo.mkdir()
            subprocess.run(["git", "init"], cwd=str(repo), capture_output=True, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(repo), capture_output=True, check=True)
            (repo / "app.py").write_text("def calc(x):\n    return x\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=str(repo), capture_output=True, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), capture_output=True, check=True)
            (repo / "app.py").write_text("TOKEN=sk-proj-secret1234567890abcdef\ndef calc(x):\n    return 10 / x\n", encoding="utf-8")

            diff_block, changed = smart_router.pack_git_diff_context(cwd=repo)
            self.assertIn("return 10 / x", diff_block)
            self.assertNotIn("sk-proj-secret1234567890abcdef", diff_block)
            self.assertEqual(changed, ["app.py"])

            cfg = Config(data_dir=tp)
            relay_dir = tp / "web_relay"
            collab_dir = tp / "collab"
            web_relay_store.update_state({"logged_in": True, "auto_route": True, "auto_route_policy": "smart"}, base_dir=relay_dir)

            # Long-running task: wait_for_task returns running once then completed; NEEDS_CONTEXT triggers Loop A
            calls = {"wait": 0, "start": 0}

            def _fake_start(**kwargs):
                calls["start"] += 1
                return {"task_id": f"task_{calls['start']:012d}", "status": "running"}

            def _fake_wait(task_id, wait_seconds=25.0, base_dir=None):
                calls["wait"] += 1
                if task_id.endswith("1") and calls["wait"] == 1:
                    return {"task_id": task_id, "status": "running", "display_text": ""}
                if task_id.endswith("1"):
                    return {
                        "task_id": task_id,
                        "status": "completed",
                        "conversation_id": "c_audit_1",
                        "request_id": "r1",
                        "response_id": "p1",
                        "model_display": "4 Neon",
                        "display_text": "NEEDS_CONTEXT: app.py",
                    }
                return {
                    "task_id": task_id,
                    "status": "completed",
                    "conversation_id": "c_audit_1",
                    "request_id": "r2",
                    "response_id": "p2",
                    "model_display": "4 Neon",
                    "display_text": "Fix Plan:\n- File: app.py | Risk: ZeroDivisionError | Change: guard x == 0",
                }

            with (
                patch.object(web_relay_client, "start_background_turn", side_effect=_fake_start),
                patch.object(web_relay_client, "wait_for_task", side_effect=_fake_wait),
            ):
                res = smart_router.run_collab_job(
                    {
                        "session_key": "sess-audit-1",
                        "purpose": "hybrid_pack",
                        "debate_enabled": False,
                        "prompt": "Audit perubahan kode terakhir",
                        "model": "pro",
                        "max_hops": 2,
                        "timeout": 120,
                        "suppress_advisory": True,
                        "relay_dir": str(relay_dir),
                        "collab_dir": str(collab_dir),
                        "cwd": str(repo),
                    }
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res["hops_used"], 2)
            board = collab_blackboard.load_blackboard("sess-audit-1", base_dir=collab_dir)
            self.assertFalse(board["escalation_flag"])
            self.assertIn("ZeroDivisionError", board["last_audit_plan"]["text"])

            # Main IDE Model receives the Fix Plan automatically on the next tools turn (consumed once)
            out_exec = handle_pre_invocation(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "sess-audit-1",
                    "invocationNum": 0,
                    "lastUserInput": "oke perbaiki bug critical tadi",
                },
                config=cfg,
            )
            msg_exec = out_exec["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Mini-Team Handoff", msg_exec)
            self.assertIn("ZeroDivisionError", msg_exec)
            self.assertEqual(
                handle_pre_invocation(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "sess-audit-1",
                        "invocationNum": 0,
                        "lastUserInput": "lanjutkan",
                    },
                    config=cfg,
                ),
                {},
            )

    def test_suppress_advisory_clears_pending_task_on_failure_and_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            collab_dir = tp / "collab"
            relay_dir = tp / "web_relay"
            with (
                patch.object(web_relay_client, "start_background_turn", return_value={"task_id": "task_fail0001", "status": "running"}),
                patch.object(
                    web_relay_client,
                    "wait_for_task",
                    return_value={"task_id": "task_fail0001", "status": "failed", "errors": [{"message": "auth expired"}]},
                ),
            ):
                res = smart_router.run_collab_job(
                    {
                        "session_key": "sess-sup-fail",
                        "purpose": "hybrid_pack",
                        "debate_enabled": False,
                        "prompt": "Audit diff",
                        "model": "pro",
                        "suppress_advisory": True,
                        "collab_dir": str(collab_dir),
                        "relay_dir": str(relay_dir),
                    }
                )
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "failed")
            board = collab_blackboard.load_blackboard("sess-sup-fail", base_dir=collab_dir)
            self.assertEqual(board["pending_web_task"], {})
            self.assertFalse(board["escalation_flag"])

            # Expired pending_web_task (>600s) is ignored by load_blackboard & summarize_collab_stats
            collab_blackboard.update_blackboard(
                "sess-stale",
                {"pending_web_task": {"task_id": "task_old1", "status": "running", "created_at": time.time() - 700.0}},
                base_dir=collab_dir,
            )
            stats = collab_blackboard.summarize_collab_stats(base_dir=collab_dir)
            self.assertEqual(stats["pending_tasks"], 0)
            disk_after_list = json.loads((collab_dir / "sess-stale.json").read_text(encoding="utf-8"))
            self.assertEqual(disk_after_list["pending_web_task"], {})
            self.assertEqual(collab_blackboard.load_blackboard("sess-stale", base_dir=collab_dir)["pending_web_task"], {})

    def test_sync_session_auth_failure_persists_logged_out_and_last_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            relay_dir = Path(tmp) / "web_relay"
            web_relay_store.update_state({"logged_in": True, "snlm0e": "old_token"}, base_dir=relay_dir)
            with patch.object(
                web_relay_client,
                "run_curl_request",
                return_value=("200", "https://gemini.google.com/app", '<script>window.WIZ_global_data={"cfb2h":"bl1"};</script>'),
            ):
                with self.assertRaises(RuntimeError):
                    web_relay_client.sync_session(cookie_str="__Secure-1PSID=abc", base_dir=relay_dir)
            st = web_relay_store.load_state(base_dir=relay_dir)
            self.assertFalse(st["logged_in"])
            self.assertEqual(st["snlm0e"], "")
            self.assertIn("SNlM0e", st["last_error"])

            # Relogin / successful sync clears last_error and restores logged_in=True
            with (
                patch.object(
                    web_relay_client,
                    "run_curl_request",
                    return_value=("200", "https://gemini.google.com/app", '<script>window.WIZ_global_data={"SNlM0e":"new_snl","oPEP7c":"u@example.com"};</script>'),
                ),
                patch.object(web_relay_client, "fetch_graphql_xsrf", return_value=("200", "xsrf_ok")),
                patch.object(web_relay_client, "fetch_available_models", return_value=[]),
            ):
                st_ok = web_relay_client.sync_session(cookie_str="__Secure-1PSID=abc", base_dir=relay_dir)
            self.assertTrue(st_ok["logged_in"])
            self.assertEqual(st_ok["last_error"], "")

    def test_cross_repo_hybrid_pack_skips_unrelated_diff_and_falls_back_to_tools(self) -> None:
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            esp_repo = tp / "NSI-AD24_NEO1_Lite_Firmware_ESP32"
            esp_repo.mkdir()
            subprocess.run(["git", "-C", str(esp_repo), "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(esp_repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(esp_repo), "config", "user.name", "Tester"], check=True, capture_output=True)
            (esp_repo / "README.md").write_text("# ESP32 Firmware\n", encoding="utf-8")
            (esp_repo / "nsi_tcp_stream.c").write_text("int ok = 1;\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(esp_repo), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(esp_repo), "commit", "-m", "init"], check=True, capture_output=True)
            (esp_repo / "nsi_tcp_stream.c").write_text("int ok = 2;\n", encoding="utf-8")

            self.assertFalse(
                smart_router.is_workspace_diff_relevant(
                    "Audit hasil implementasi smart_router.py dan hook.py",
                    ["nsi_tcp_stream.c"],
                    cwd=esp_repo,
                )
            )
            self.assertTrue(
                smart_router.is_workspace_diff_relevant(
                    "Audit perubahan terbaru di repo ini",
                    ["nsi_tcp_stream.c"],
                    cwd=esp_repo,
                )
            )

            cfg = Config(data_dir=tp)
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart", "auto_route_model": "smart"},
                base_dir=tp / "web_relay",
            )
            fake_decision = {
                "route": "hybrid_pack",
                "reason": "audit_external_files",
                "web_model": "pro",
                "effort": "medium",
                "relay_topic": "audit",
                "needs_local_context": True,
                "needs_runtime_brief": False,
                "needs_git_diff": True,
                "target_hints": ["README.md", "smart_router.py"],
                "router_source": "helper_llm",
                "router_model": "gemini-3.5-flash-lite",
                "helper_error": "",
                "router_ms": 12,
                "plan_prespin": False,
                "quota_low": False,
            }
            with patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_decision):
                out = handle_pre_invocation(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "sess-cross-repo",
                        "invocationNum": 0,
                        "workspacePath": str(esp_repo),
                        "lastUserInput": "Audit hasil implementasi smart_router.py dan hook.py",
                    },
                    config=cfg,
                )
            self.assertEqual(out, {})
            logs = web_relay_store.list_auto_route_logs(limit=5, base_dir=tp / "web_relay")
            self.assertEqual(logs[-1]["outcome"], "hybrid_no_evidence_tools")

    def test_subagent_callback_dedup_by_transcript_step_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cfg = Config(data_dir=tp)
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart"},
                base_dir=tp / "web_relay",
            )
            tr = tp / "transcript.jsonl"
            tr.write_text(
                json.dumps(
                    {
                        "step_index": 701,
                        "source": "USER_EXPLICIT",
                        "content": "<USER_REQUEST>\njelaskan alur 3 engineer\n</USER_REQUEST>",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            fake_dec = {
                "route": "web_relay",
                "reason": "qa",
                "web_model": "fast",
                "effort": "low",
                "relay_topic": "",
                "needs_local_context": False,
                "needs_runtime_brief": False,
                "needs_git_diff": False,
                "target_hints": [],
                "router_source": "helper_llm",
                "router_model": "gemini-3.5-flash-lite",
                "helper_error": "",
                "router_ms": 5,
                "plan_prespin": False,
                "quota_low": False,
            }
            with patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_dec) as m_cls:
                out1 = handle_pre_invocation(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "sess-dedup",
                        "invocationNum": 0,
                        "transcriptPath": str(tr),
                        "lastUserInput": "jelaskan alur 3 engineer",
                    },
                    config=cfg,
                )
                self.assertIn("Auto Web-Relay", out1["injectSteps"][0]["systemMessage"]["systemMessage"])
                self.assertEqual(m_cls.call_count, 1)

                # Subagent completion callback fires PreInvocation again with inv=0 and same step_index -> deduped!
                out2 = handle_pre_invocation(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "sess-dedup",
                        "invocationNum": 0,
                        "transcriptPath": str(tr),
                        "lastUserInput": "jelaskan alur 3 engineer",
                    },
                    config=cfg,
                )
                self.assertEqual(out2, {})
                self.assertEqual(m_cls.call_count, 1)

    def test_substantive_bug_fix_enables_plan_prespin_and_post_fix_review(self) -> None:
        import subprocess
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            mitm_dir = tp / "mitm"
            collab_dir = tp / "collab"
            relay_dir = tp / "web_relay"
            mitm_dir.mkdir()
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart", "auto_route_model": "smart"},
                base_dir=relay_dir,
            )
            with patch.object(
                smart_router,
                "call_helper_llm_json",
                return_value={"route": "tools", "reason": "bug_fix", "plan_prespin": False, "web_model": "pro"},
            ):
                dec = smart_router.classify_prompt_hybrid(
                    "perbaiki bug race condition di pipeline tadi",
                    policy="smart",
                    preferred_model="smart",
                    mitm_dir=mitm_dir,
                    quota_low=False,
                )
            self.assertEqual(dec["route"], "tools")
            self.assertTrue(dec["plan_prespin"])

            # Single-consume linkage: popping a 'plan' advisory note clears matching last_audit_plan
            collab_blackboard.set_last_audit_plan("sess-p", text="Plan A", task_id="task_p1", purpose="plan", base_dir=collab_dir)
            collab_blackboard.add_advisory_note("sess-p", source="web_relay", text="Plan A", task_id="task_p1", purpose="plan", base_dir=collab_dir)
            note = collab_blackboard.pop_next_advisory_note("sess-p", base_dir=collab_dir)
            self.assertIsNotNone(note)
            self.assertIsNone(collab_blackboard.pop_last_audit_plan("sess-p", base_dir=collab_dir))

            # Post-fix review: LGTM records consensus=approved + brief sign-off note; FIX_NEEDED publishes plan & rejected state
            with (
                patch.object(web_relay_client, "start_background_turn", return_value={"task_id": "task_rev0001", "status": "running"}),
                patch.object(web_relay_client, "wait_for_task", return_value={"task_id": "task_rev0001", "status": "completed", "display_text": "LGTM: patch is clean."}),
            ):
                smart_router.run_collab_job({"session_key": "sess-rev-lgtm", "purpose": "post_fix_review", "prompt": "diff", "collab_dir": str(collab_dir), "relay_dir": str(relay_dir)})
            b_lgtm = collab_blackboard.load_blackboard("sess-rev-lgtm", base_dir=collab_dir)
            self.assertEqual(b_lgtm["consensus"], "approved")
            self.assertEqual(len(b_lgtm["advisory_notes"]), 1)
            self.assertIn("[3-Engineer Consensus: LGTM", b_lgtm["advisory_notes"][0]["text"])
            self.assertEqual(b_lgtm["last_audit_plan"], {})

            with (
                patch.object(web_relay_client, "start_background_turn", return_value={"task_id": "task_rev0002", "status": "running"}),
                patch.object(web_relay_client, "wait_for_task", return_value={"task_id": "task_rev0002", "status": "completed", "display_text": "FIX_NEEDED: missing null check"}),
            ):
                smart_router.run_collab_job({"session_key": "sess-rev-fix", "purpose": "post_fix_review", "prompt": "diff", "collab_dir": str(collab_dir), "relay_dir": str(relay_dir)})
            b_fix = collab_blackboard.load_blackboard("sess-rev-fix", base_dir=collab_dir)
            self.assertEqual(len(b_fix["advisory_notes"]), 1)
            self.assertIn("FIX_NEEDED", b_fix["last_audit_plan"]["text"])

            # MITM pipeline triggers Stage-2 post-fix review when tools turn stops with new git diff
            repo = tp / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True, capture_output=True)
            (repo / "m.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
            (repo / "m.py").write_text("x = 2\n", encoding="utf-8")
            collab_blackboard.update_blackboard(
                "sess-post-rev",
                {"last_route": "tools", "goal_summary": "fix x", "workspace_cwd": str(repo), "baseline_diff_hash": ""},
                base_dir=collab_dir,
            )
            pipe = MitmPipeline(mitm_dir=mitm_dir)
            with patch.object(smart_router, "trigger_collab_job_thread") as m_thr:
                pipe._maybe_trigger_collab_watchdog(
                    {
                        "session_id": "sess-post-rev",
                        "is_helper": False,
                        "is_checkpoint": False,
                        "turn_kind": "reasoning",
                        "finish_reason": "STOP",
                        "has_function_call": False,
                        "thoughts_tokens": 100,
                        "output_tokens": 400,
                    }
                )
            m_thr.assert_called_once()
            self.assertEqual(m_thr.call_args.args[0]["purpose"], "post_fix_review")

    def test_hybrid_pack_project_overview_avoids_tools_fallback(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            proj = tp / "my_proj"
            (proj / "src").mkdir(parents=True)
            (proj / "README.md").write_text("# My Project\nArchitecture overview.\n", encoding="utf-8")
            (proj / "pyproject.toml").write_text("[project]\nname = 'my-proj'\n", encoding="utf-8")
            (proj / "src" / "app.py").write_text("def main():\n    return 42\n", encoding="utf-8")

            ov, files, _ = smart_router.pack_project_overview("pelajari project di workspace ini", cwd=proj)
            self.assertIn("Workspace Tree", ov)
            self.assertIn("README.md", files)
            self.assertIn("pyproject.toml", files)

            cfg = Config(data_dir=tp)
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart", "auto_route_model": "smart"},
                base_dir=tp / "web_relay",
            )
            fake_decision = {
                "route": "hybrid_pack",
                "reason": "study_workspace_project",
                "web_model": "pro",
                "effort": "medium",
                "relay_topic": "project_overview",
                "needs_local_context": True,
                "needs_runtime_brief": False,
                "needs_git_diff": False,
                "target_hints": [],
                "router_source": "helper_llm",
                "router_model": "gemini-3.5-flash-lite",
                "helper_error": "",
                "router_ms": 10,
                "plan_prespin": False,
                "quota_low": False,
            }
            captured_job: dict = {}
            with (
                patch.dict(os.environ, {"PYTEST_CURRENT_TEST": ""}),
                patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_decision),
                patch(
                    "frostbyte.hook._try_dashboard_collab_dispatch",
                    side_effect=lambda job, **kw: captured_job.update(job) or {"task_id": "task_ov001", "status": "running"},
                ),
            ):
                out = handle_pre_invocation(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "sess-proj-ov",
                        "invocationNum": 0,
                        "workspacePath": str(proj),
                        "lastUserInput": "pelajari project di workspace ini",
                    },
                    config=cfg,
                )
            self.assertIn("injectSteps", out)
            sys_msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("pre_dispatched_task_id=task_ov001", sys_msg)
            self.assertIn("Workspace project overview", captured_job.get("prompt", ""))
            self.assertIn("README.md", captured_job.get("prompt", ""))
            logs = web_relay_store.list_auto_route_logs(limit=5, base_dir=tp / "web_relay")
            self.assertEqual(logs[-1]["route"], "web_relay")
            self.assertEqual(logs[-1]["outcome"], "dispatched")

    def test_state_aware_telemetry_and_mutates_false_self_correction(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            proj = tp / "app_repo"
            (proj / "src").mkdir(parents=True)
            (proj / "README.md").write_text("# App Repo\n", encoding="utf-8")
            (proj / "src" / "main.py").write_text("print('hi')\n", encoding="utf-8")

            seen_prompts: list[str] = []

            def fake_helper(prompt_txt, **kwargs):
                seen_prompts.append(prompt_txt)
                return {
                    "route": "tools",
                    "mutates_or_executes": False,
                    "needs_project_overview": True,
                    "web_model": "pro",
                    "reason": "study_flow",
                }

            with patch.object(smart_router, "call_helper_llm_json", side_effect=fake_helper):
                dec = smart_router.classify_prompt_hybrid(
                    "gimana sih cara kerja sistem ini?",
                    policy="smart",
                    workspace_cwd=proj,
                    board={"last_audit_plan": {}},
                )
            self.assertTrue(seen_prompts)
            self.assertIn("workspace_entries: src/, README.md", seen_prompts[0])
            self.assertIn("has_pending_fix_plan: false", seen_prompts[0])
            self.assertEqual(dec["route"], "hybrid_pack")
            self.assertTrue(dec["needs_project_overview"])

            # Verify hook packs overview even without regex keywords when needs_project_overview=True
            cfg = Config(data_dir=tp)
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart", "auto_route_model": "smart"},
                base_dir=tp / "web_relay",
            )
            captured_job: dict = {}
            with (
                patch.dict(os.environ, {"PYTEST_CURRENT_TEST": ""}),
                patch.object(smart_router, "classify_prompt_hybrid", return_value=dec),
                patch(
                    "frostbyte.hook._try_dashboard_collab_dispatch",
                    side_effect=lambda job, **kw: captured_job.update(job) or {"task_id": "task_st001", "status": "running"},
                ),
            ):
                out = handle_pre_invocation(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "sess-state-1",
                        "invocationNum": 0,
                        "workspacePath": str(proj),
                        "lastUserInput": "gimana sih cara kerja sistem ini?",
                    },
                    config=cfg,
                )
            self.assertIn("injectSteps", out)
            self.assertIn("Workspace project overview", captured_job.get("prompt", ""))
            self.assertIn("README.md", captured_job.get("prompt", ""))

    def test_tools_gather_execute_verify_and_midloop_diff_review(self) -> None:
        import os
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            repo = tp / "svc_repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True, capture_output=True)
            (repo / "server.py").write_text("PORT = 8787\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            cfg = Config(data_dir=tp)
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart", "auto_route_model": "smart"},
                base_dir=tp / "web_relay",
            )
            fake_decision = {
                "route": "tools",
                "reason": "fix_and_verify_server",
                "web_model": "pro",
                "effort": "medium",
                "relay_topic": "server_fix",
                "needs_project_overview": False,
                "needs_local_context": True,
                "needs_runtime_brief": False,
                "needs_git_diff": False,
                "target_hints": ["server.py"],
                "router_source": "helper_llm",
                "router_model": "gemini-3.5-flash-lite",
                "helper_error": "",
                "router_ms": 15,
                "plan_prespin": True,
                "requires_post_review": True,
                "quota_low": False,
            }
            dispatched: list[dict] = []

            def fake_disp(job, **kw):
                dispatched.append(dict(job))
                return {"task_id": f"task_loop_{len(dispatched)}", "status": "running"}

            with (
                patch.dict(os.environ, {"PYTEST_CURRENT_TEST": ""}),
                patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_decision),
                patch("frostbyte.hook._try_dashboard_collab_dispatch", side_effect=fake_disp),
            ):
                out0 = handle_pre_invocation(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "sess-loop-1",
                        "invocationNum": 0,
                        "workspacePath": str(repo),
                        "lastUserInput": "perbaiki server.py lalu cek live",
                    },
                    config=cfg,
                )
            self.assertIn("injectSteps", out0)
            msg0 = out0["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Gather -> Execute -> Verify", msg0)
            self.assertIn("server.py", msg0)
            self.assertEqual(len(dispatched), 1)
            self.assertEqual(dispatched[0]["purpose"], "plan")

            # Simulate Main IDE Model editing server.py mid-loop, then invocationNum=1 fires
            (repo / "server.py").write_text("PORT = 8788\n", encoding="utf-8")
            with (
                patch.dict(os.environ, {"PYTEST_CURRENT_TEST": ""}),
                patch("frostbyte.hook._try_dashboard_collab_dispatch", side_effect=fake_disp),
            ):
                out1 = handle_pre_invocation(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "sess-loop-1",
                        "invocationNum": 1,
                        "workspacePath": str(repo),
                        "lastUserInput": "perbaiki server.py lalu cek live",
                    },
                    config=cfg,
                )
            self.assertEqual(out1, {})
            self.assertEqual(len(dispatched), 2)
            self.assertEqual(dispatched[1]["purpose"], "post_fix_review")
            board = collab_blackboard.load_blackboard("sess-loop-1", base_dir=tp / "collab")
            self.assertEqual(board["consult_count"], 1)
            self.assertTrue(board["last_review_diff_hash"])
            self.assertIn("server.py", board["last_exec_summary"]["files_changed"])

    def test_meta_orchestrator_audit_and_per_file_diff_budgeting(self) -> None:
        import os
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            esp = tp / "ESP32_FW"
            esp.mkdir()
            subprocess.run(["git", "-C", str(esp), "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(esp), "config", "user.email", "t@example.com"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(esp), "config", "user.name", "Tester"], check=True, capture_output=True)
            (esp / "README.md").write_text("# ESP32 Firmware\n", encoding="utf-8")
            (esp / "a_big.c").write_text("\n".join(f"int a{i} = {i};" for i in range(120)) + "\n", encoding="utf-8")
            (esp / "b_small.c").write_text("int b = 1;\n", encoding="utf-8")
            (esp / "c_small.c").write_text("int c = 1;\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(esp), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(esp), "commit", "-m", "init"], check=True, capture_output=True)

            # Modify all 3 files with a_big.c much larger than b_small.c and c_small.c
            (esp / "a_big.c").write_text("\n".join(f"int a{i} = {i + 10};" for i in range(120)) + "\n", encoding="utf-8")
            (esp / "b_small.c").write_text("int b = 2;\n", encoding="utf-8")
            (esp / "c_small.c").write_text("int c = 3;\n", encoding="utf-8")

            diff_blk, changed = smart_router.pack_git_diff_context(cwd=esp, max_bytes=3200)
            self.assertIn("### Diff Stat", diff_blk)
            self.assertIn("a_big.c", diff_blk)
            self.assertIn("b_small.c", diff_blk)
            self.assertIn("c_small.c", diff_blk)
            self.assertIn("NEEDS_CONTEXT: a_big.c", diff_blk)
            self.assertEqual(set(changed), {"a_big.c", "b_small.c", "c_small.c"})

            # Meta-orchestrator audit inside ESP32 must NOT pack ESP32 README/tree; must include runtime brief + exec summary
            cfg = Config(data_dir=tp)
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart", "auto_route_model": "smart"},
                base_dir=tp / "web_relay",
            )
            collab_blackboard.update_blackboard(
                "sess-meta-1",
                {
                    "last_route": "tools",
                    "last_exec_summary": {
                        "files_changed": ["smart_router.py"],
                        "diff_hash": "abcd1234",
                        "review_triggered": True,
                        "updated_at_iso": "2026-12-14T14:00:00Z",
                    },
                },
                base_dir=tp / "collab",
            )
            fake_meta = {
                "route": "hybrid_pack",
                "mutates_or_executes": False,
                "meta_orchestrator_audit": True,
                "needs_project_overview": True,
                "needs_local_context": True,
                "needs_git_diff": False,
                "needs_runtime_brief": False,
                "target_hints": ["README.md"],
                "web_model": "pro",
                "reason": "audit_orchestrator",
            }
            captured_job: dict = {}
            with (
                patch.dict(os.environ, {"PYTEST_CURRENT_TEST": ""}),
                patch.object(smart_router, "call_helper_llm_json", return_value=fake_meta),
                patch(
                    "frostbyte.hook._try_dashboard_collab_dispatch",
                    side_effect=lambda job, **kw: captured_job.update(job) or {"task_id": "task_meta01", "status": "running"},
                ),
            ):
                out = handle_pre_invocation(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "sess-meta-1",
                        "invocationNum": 0,
                        "workspacePath": str(esp),
                        "lastUserInput": "sudah saya restart, audit bagaimana orchestrator bekerja",
                    },
                    config=cfg,
                )
            self.assertIn("injectSteps", out)
            prompt_sent = captured_job.get("prompt", "")
            self.assertIn("Orchestrator State:", prompt_sent)
            self.assertIn("Last Exec Summary:", prompt_sent)
            self.assertIn("smart_router.py", prompt_sent)
            self.assertNotIn("ESP32 Firmware", prompt_sent)

    def test_requires_post_review_reset_exec_summary_and_gql_stall_fallback(self) -> None:
        import os
        from frostbyte.mitm_pipeline import MitmPipeline

        # StreamGenerate is the default protocol now; this test pins the
        # GraphQL rollback path, so opt into it explicitly.
        os.environ["FROSTBYTE_RELAY_PROTOCOL"] = "gql"
        self.addCleanup(os.environ.pop, "FROSTBYTE_RELAY_PROTOCOL", None)

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cfg = Config(data_dir=tp)
            relay_dir = tp / "web_relay"
            collab_dir = tp / "collab"
            mitm_dir = tp / "mitm"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            web_relay_store.update_state(
                {
                    "logged_in": True,
                    "auto_route": True,
                    "auto_route_policy": "smart",
                    "auto_route_model": "smart",
                    "snlm0e": "snl_1",
                    "graphql_xsrf": "xsrf_1",
                    "gql_sub_unavailable": False,
                },
                base_dir=relay_dir,
            )

            # 1) Transition tools -> web_relay resets requires_post_review to False
            collab_blackboard.update_blackboard(
                "sess-rst",
                {"last_route": "tools", "requires_post_review": True},
                base_dir=collab_dir,
            )
            fake_wr = {
                "route": "web_relay",
                "reason": "qa",
                "web_model": "fast",
                "effort": "low",
                "relay_topic": "",
                "needs_project_overview": False,
                "needs_local_context": False,
                "needs_runtime_brief": False,
                "needs_git_diff": False,
                "meta_orchestrator_audit": False,
                "target_hints": [],
                "router_source": "helper_llm",
                "router_model": "gemini-3.5-flash-lite",
                "helper_error": "",
                "router_ms": 5,
                "plan_prespin": False,
                "requires_post_review": False,
                "quota_low": False,
            }
            with patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_wr):
                handle_pre_invocation(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "sess-rst",
                        "invocationNum": 0,
                        "lastUserInput": "apa itu crc32?",
                    },
                    config=cfg,
                )
            b_rst = collab_blackboard.load_blackboard("sess-rst", base_dir=collab_dir)
            self.assertFalse(b_rst["requires_post_review"])

            # 2) MitmPipeline records last_exec_summary on STOP even when ws_cwd has no diff change
            collab_blackboard.update_blackboard(
                "sess-exec-meta",
                {"last_route": "tools", "goal_summary": "fix cross-repo", "workspace_cwd": str(tp)},
                base_dir=collab_dir,
            )
            pipe = MitmPipeline(mitm_dir=mitm_dir)
            pipe._maybe_trigger_collab_watchdog(
                {
                    "session_id": "sess-exec-meta",
                    "is_helper": False,
                    "is_checkpoint": False,
                    "turn_kind": "reasoning",
                    "finish_reason": "STOP",
                    "has_function_call": False,
                    "thoughts_tokens": 50,
                    "output_tokens": 200,
                }
            )
            b_ex = collab_blackboard.load_blackboard("sess-exec-meta", base_dir=collab_dir)
            self.assertEqual(b_ex["last_exec_summary"]["goal"], "fix cross-repo")

            # 3) stream_gemini_turn falls back to StreamGenerate on gql_sub stall (timed_out=True, items=[]) within shared deadline
            seen_timeouts: list[int] = []

            def fake_gql(**kw):
                seen_timeouts.append(int(kw["timeout"]))
                return ("", "", [], True, "stalled", False)

            def fake_sg(**kw):
                seen_timeouts.append(int(kw["timeout"]))
                return ("200", "ok", [{"text": "fallback_ok"}], False, "", False)

            with (
                patch.object(web_relay_client, "_stream_http_raw_callback", side_effect=fake_gql),
                patch.object(web_relay_client, "_stream_generate_http_callback", side_effect=fake_sg),
                patch.object(
                    web_relay_client,
                    "summarize_graphql_items",
                    return_value={"conversationId": "c1", "requestId": "r1", "responseId": "rc1", "phases": ["COMPLETED"], "text": "fallback_ok", "display_text": "fallback_ok", "errors": []},
                ),
            ):
                res = web_relay_client.stream_gemini_turn(
                    prompt="hi",
                    cookie_str="__Secure-1PSID=test",
                    timeout=90,
                    base_dir=relay_dir,
                )
            self.assertTrue(res["ok"])
            self.assertEqual(len(seen_timeouts), 2)
            self.assertLessEqual(seen_timeouts[0], 55)
            self.assertLessEqual(seen_timeouts[1], 90)
            # The sticky flag is retired: a stalled gql attempt no longer poisons
            # the account state for every later turn.
            self.assertFalse(web_relay_store.load_state(relay_dir).get("gql_sub_unavailable"))

    def test_mitm_short_circuit_unified_fb_sid_and_mid_task_tektokan(self) -> None:
        import asyncio
        import os
        import sys
        from types import SimpleNamespace
        from frostbyte import mitm_pipeline

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mitm_dir = root / "mitm"
            collab_dir = root / "collab"
            relay_dir = root / "web_relay"
            ws_dir = root / "ws"
            mitm_dir.mkdir(parents=True)
            collab_dir.mkdir(parents=True)
            relay_dir.mkdir(parents=True)
            ws_dir.mkdir(parents=True)

            web_relay_store.save_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart", "auto_route_model": "smart"},
                base_dir=relay_dir,
            )

            # 1) Unified fb_sid extraction + legacy board without tools_turn_count/last_peer_check_*
            legacy_path = collab_dir / "conv-unified-1.json"
            legacy_path.write_text(
                json.dumps({"session_key": "conv-unified-1", "last_route": "tools", "workspace_cwd": str(ws_dir), "goal_summary": "fix bug"}),
                encoding="utf-8",
            )
            sig = collab_blackboard.record_telemetry_signal("conv-unified-1", turn_kind="routine_tool", base_dir=collab_dir)
            self.assertEqual(sig["tools_turn_count"], 1)
            self.assertEqual(sig["last_peer_check_turn"], 0)

            contents_with_sid = [
                {
                    "role": "user",
                    "parts": [{"text": "[FrostByte Mini-Team | Gather -> Execute -> Verify | prespin_task=none | fb_sid=conv-unified-1]\nhi"}],
                },
                *[{"role": "model", "parts": [{"text": f"tool step {i}"}]} for i in range(18)],
            ]
            self.assertEqual(mitm_pipeline._extract_fb_session_id(contents_with_sid), "conv-unified-1")

            pipe = mitm_pipeline.MitmPipeline(mitm_dir=mitm_dir)

            # 2) MITM short-circuit on ANSWER READY (SSE)
            body_ready = json.dumps(
                {
                    "model": "gemini-4-hydrogen",
                    "contents": [
                        {
                            "role": "user",
                            "parts": [
                                {
                                    "text": (
                                        "[FrostByte Web Relay ANSWER READY | mode=web_relay | model=fast | task_id=task_sc1 | src=helper_llm | fb_sid=conv-unified-1]\n"
                                        "<<<WEB_RELAY_ANSWER>>>\nDirect zero-quota answer.\n<<<END_WEB_RELAY_ANSWER>>>"
                                    )
                                }
                            ],
                        }
                    ],
                }
            )
            out_ready = asyncio.run(
                pipe.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent?alt=sse",
                    method="POST",
                    pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
                    headers={"content-type": "application/json"},
                    raw_text=body_ready,
                    raw_bytes_len=len(body_ready),
                )
            )
            self.assertIsNotNone(out_ready.short_circuit_response)
            sc = out_ready.short_circuit_response
            assert sc is not None
            self.assertEqual(sc["status"], 200)
            self.assertIn("text/event-stream", sc["headers"]["Content-Type"])
            self.assertIn(b"[Gemini Web Relay \\u00b7 fast]" if False else b"Direct zero-quota answer.", sc["body"])

            # 3) MITM short-circuit passes through when NEEDS_LOCAL_TOOLS or functionResponse is present
            body_tools = json.dumps(
                {
                    "model": "gemini-4-hydrogen",
                    "contents": [
                        {
                            "role": "user",
                            "parts": [
                                {
                                    "text": (
                                        "[FrostByte Web Relay ANSWER READY | mode=web_relay | model=pro | task_id=task_sc2 | src=helper_llm | fb_sid=conv-unified-1]\n"
                                        "<<<WEB_RELAY_ANSWER>>>\nNEEDS_LOCAL_TOOLS: run pytest\n<<<END_WEB_RELAY_ANSWER>>>"
                                    )
                                }
                            ],
                        }
                    ],
                }
            )
            out_pass = asyncio.run(
                pipe.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent?alt=sse",
                    method="POST",
                    pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
                    headers={"content-type": "application/json"},
                    raw_text=body_tools,
                    raw_bytes_len=len(body_tools),
                )
            )
            self.assertIsNone(out_pass.short_circuit_response)

            body_fc = json.dumps(
                {
                    "model": "gemini-4-hydrogen",
                    "contents": [
                        {
                            "role": "user",
                            "parts": [
                                {"text": "[FrostByte Auto Web-Relay | mode=web_relay | model=pro | relay_id=r1 | subagent_id=none | src=helper_llm | fb_sid=conv-unified-1] pre_dispatched_task_id=task_sc3"},
                                {"functionResponse": {"name": "read_file", "response": {"ok": True}}},
                            ],
                        }
                    ],
                }
            )
            out_fc = asyncio.run(
                pipe.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:streamGenerateContent?alt=sse",
                    method="POST",
                    pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
                    headers={"content-type": "application/json"},
                    raw_text=body_fc,
                    raw_bytes_len=len(body_fc),
                )
            )
            self.assertIsNone(out_fc.short_circuit_response)

            # 4) MITM short-circuit polls pre_dispatched_task_id when running -> completed
            web_relay_store.create_task(prompt="q", model="pro", task_id="task_abcdef123456", base_dir=relay_dir)
            web_relay_store.update_task(
                "task_abcdef123456",
                {"status": "completed", "model": "pro", "model_display": "MODE_CATEGORY_AUTO", "display_text": "Polled answer"},
                base_dir=relay_dir,
            )
            body_pre = json.dumps(
                {
                    "model": "gemini-4-hydrogen",
                    "contents": [
                        {
                            "role": "user",
                            "parts": [
                                {
                                    "text": (
                                        "[FrostByte Auto Web-Relay | mode=web_relay | model=pro | relay_id=r1 | subagent_id=none | src=helper_llm | fb_sid=conv-unified-1]\n"
                                        "Task already pre-dispatched (`pre_dispatched_task_id=task_abcdef123456`)."
                                    )
                                }
                            ],
                        }
                    ],
                }
            )
            with patch.dict(os.environ, {"FROSTBYTE_WEB_RELAY_DIR": str(relay_dir), "FROSTBYTE_COLLAB_DIR": str(collab_dir)}):
                out_poll = asyncio.run(
                    pipe.process_request(
                        host="daily-cloudcode-pa.googleapis.com",
                        path="/v1internal:generateContent",
                        method="POST",
                        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:generateContent",
                        headers={"content-type": "application/json"},
                        raw_text=body_pre,
                        raw_bytes_len=len(body_pre),
                    )
                )
            self.assertIsNotNone(out_poll.short_circuit_response)
            self.assertIn(b"Polled answer", out_poll.short_circuit_response["body"])

            # 4b) Running pre_dispatched_task_id waits <= 4s once, fails open, and never blocks retries
            web_relay_store.create_task(prompt="q", model="pro", task_id="task_fedcba654321", base_dir=relay_dir)
            body_run = json.dumps(
                {
                    "model": "gemini-4-hydrogen",
                    "contents": [
                        {
                            "role": "user",
                            "parts": [
                                {
                                    "text": (
                                        "[FrostByte Auto Web-Relay | mode=web_relay | model=pro | relay_id=r1 | subagent_id=none | src=helper_llm | fb_sid=conv-unified-1]\n"
                                        "Task already pre-dispatched (`pre_dispatched_task_id=task_fedcba654321`)."
                                    )
                                }
                            ],
                        }
                    ],
                }
            )
            seen_waits: list[float] = []

            def _fake_wait_running(tid: str, *, wait_seconds: float = 0.0, base_dir=None):
                seen_waits.append(float(wait_seconds))
                return {"task_id": tid, "status": "running"}

            with (
                patch.dict(os.environ, {"FROSTBYTE_WEB_RELAY_DIR": str(relay_dir), "FROSTBYTE_COLLAB_DIR": str(collab_dir)}),
                patch.object(web_relay_client, "wait_for_task", side_effect=_fake_wait_running),
            ):
                out_run1 = asyncio.run(
                    pipe.process_request(
                        host="daily-cloudcode-pa.googleapis.com",
                        path="/v1internal:streamGenerateContent?alt=sse",
                        method="POST",
                        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
                        headers={"content-type": "application/json"},
                        raw_text=body_run,
                        raw_bytes_len=len(body_run),
                    )
                )
                out_run2 = asyncio.run(
                    pipe.process_request(
                        host="daily-cloudcode-pa.googleapis.com",
                        path="/v1internal:streamGenerateContent?alt=sse",
                        method="POST",
                        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse",
                        headers={"content-type": "application/json"},
                        raw_text=body_run,
                        raw_bytes_len=len(body_run),
                    )
                )
            self.assertIsNone(out_run1.short_circuit_response)
            self.assertIsNone(out_run2.short_circuit_response)
            self.assertEqual(len(seen_waits), 2)
            self.assertLessEqual(seen_waits[0], 25.0)
            self.assertGreater(seen_waits[0], 0.0)
            self.assertEqual(seen_waits[1], 0.0)

            # 5) Addon skips responseheaders/response when short_circuited and normalizes headers
            from unittest.mock import AsyncMock, MagicMock
            tools_mitm_dir = str(Path(__file__).resolve().parents[1] / "tools" / "mitm")
            if tools_mitm_dir not in sys.path:
                sys.path.insert(0, tools_mitm_dir)
            fake_http = SimpleNamespace(
                Response=SimpleNamespace(make=lambda s, b, h: SimpleNamespace(status_code=s, raw_content=b, headers=h, text=b.decode("utf-8")))
            )
            with patch.dict(sys.modules, {"mitmproxy": SimpleNamespace(http=fake_http), "mitmproxy.http": fake_http}):
                import importlib
                addon_mod = importlib.import_module("frostbyte_mitm_addon")
                addon = addon_mod.FrostByteMitmAddon.__new__(addon_mod.FrostByteMitmAddon)
                mock_pipe = MagicMock()
                mock_pipe.process_request = AsyncMock(
                    return_value=mitm_pipeline.RequestOutcome(
                        metadata={"frostbyte_req": {"path": "/v1internal:streamGenerateContent"}},
                        short_circuit_response={"status": 200, "body": b"data: {}\n\n", "headers": {"Content-Type": "text/event-stream", "X-Num": 1}},
                    )
                )
                addon.pipeline = mock_pipe
                flow = SimpleNamespace(
                    request=SimpleNamespace(pretty_host="daily-cloudcode-pa.googleapis.com", path="/v1internal:streamGenerateContent", method="POST", pretty_url="", headers={}, get_text=lambda: "{}", raw_content=b"{}", set_text=MagicMock()),
                    metadata={},
                    response=None,
                )
                asyncio.run(addon.request(flow))
                self.assertTrue(flow.metadata.get("frostbyte_short_circuited"))
                self.assertEqual(flow.response.headers["X-Num"], "1")
                addon.responseheaders(flow)
                addon.response(flow)
                mock_pipe.should_stream_response.assert_not_called()
                mock_pipe.process_response.assert_not_called()

            # 6) qa answer mentioning "audit" does NOT pollute last_audit_plan; mid_task_check ON_TRACK AND WATCH_OUT both publish visible advisories
            with (
                patch.object(web_relay_client, "start_background_turn", return_value={"task_id": "task_qa_audit", "status": "running"}),
                patch.object(web_relay_client, "wait_for_task", return_value={"task_id": "task_qa_audit", "status": "completed", "display_text": "Ini ringkasan audit singkat."}),
            ):
                smart_router.run_collab_job({"session_key": "sess-qa-clean", "purpose": "qa", "prompt": "jelaskan", "collab_dir": str(collab_dir), "relay_dir": str(relay_dir)})
            self.assertIsNone(collab_blackboard.pop_last_audit_plan("sess-qa-clean", base_dir=collab_dir))

            with (
                patch.object(web_relay_client, "start_background_turn", return_value={"task_id": "task_mid_ok", "status": "running"}),
                patch.object(web_relay_client, "wait_for_task", return_value={"task_id": "task_mid_ok", "status": "completed", "display_text": "ON_TRACK: diff looks solid."}),
            ):
                smart_router.run_collab_job({"session_key": "sess-mid-ok", "purpose": "mid_task_check", "prompt": "diff", "collab_dir": str(collab_dir), "relay_dir": str(relay_dir)})
            # Pull-only: the web_relay mid-task verdict is stored, never pushed.
            self.assertIsNone(collab_blackboard.pop_next_advisory_note("sess-mid-ok", base_dir=collab_dir))
            ok_notes = collab_blackboard.pull_advisory_notes("sess-mid-ok", purpose="mid_task_check", base_dir=collab_dir)
            self.assertEqual(len(ok_notes), 1)
            ok_note = ok_notes[0]
            self.assertIn("Mid-Check", ok_note["text"])
            self.assertIn("ON_TRACK", ok_note["text"])
            self.assertEqual(ok_note["source"], "web_relay")
            self.assertEqual(float(ok_note["ttl_sec"]), 180.0)

            with (
                patch.object(web_relay_client, "start_background_turn", return_value={"task_id": "task_mid_warn", "status": "running"}),
                patch.object(web_relay_client, "wait_for_task", return_value={"task_id": "task_mid_warn", "status": "completed", "display_text": "WATCH_OUT: missing lock guard."}),
            ):
                smart_router.run_collab_job({"session_key": "sess-mid-warn", "purpose": "mid_task_check", "prompt": "diff", "collab_dir": str(collab_dir), "relay_dir": str(relay_dir)})
            self.assertIsNone(collab_blackboard.pop_next_advisory_note("sess-mid-warn", base_dir=collab_dir))
            warn_notes = collab_blackboard.pull_advisory_notes("sess-mid-warn", purpose="mid_task_check", base_dir=collab_dir)
            self.assertEqual(len(warn_notes), 1)
            warn_note = warn_notes[0]
            self.assertIn("WATCH_OUT", warn_note["text"])
            self.assertEqual(warn_note["source"], "web_relay")
            self.assertEqual(float(warn_note["ttl_sec"]), 180.0)

            # 6b) run_mid_task_helper_check records visible Helper mid-task advisory + auto_route_log
            with patch.object(
                smart_router,
                "call_helper_llm_json",
                return_value={"status": "ON_TRACK", "note": "hook.py + pytest pass | aligned"},
            ):
                hlp_mid = smart_router.run_mid_task_helper_check(
                    session_key="sess-mid-hlp",
                    primary_goal="fix collab",
                    changed_files=["src/frostbyte/hook.py"],
                    test_summary="44 passed",
                    tools_turn_count=6,
                    collab_dir=collab_dir,
                    relay_dir=relay_dir,
                )
            self.assertEqual(hlp_mid["status"], "ON_TRACK")
            # Pull-only: the flash-lite mid-task verdict is stored, never pushed.
            self.assertIsNone(collab_blackboard.pop_next_advisory_note("sess-mid-hlp", base_dir=collab_dir))
            hlp_notes = collab_blackboard.pull_advisory_notes("sess-mid-hlp", purpose="mid_task_check", base_dir=collab_dir)
            self.assertEqual(len(hlp_notes), 1)
            hlp_note = hlp_notes[0]
            self.assertIn("Mid-Check · Helper", hlp_note["text"])
            self.assertEqual(hlp_note["source"], "helper")
            self.assertEqual(float(hlp_note["ttl_sec"]), 180.0)

            # 7) MITM watchdog triggers mid_task_check after 3 routine_tool turns on unified fb_sid
            collab_blackboard.record_telemetry_signal("conv-unified-1", turn_kind="routine_tool", base_dir=collab_dir)
            with (
                patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": str(collab_dir), "FROSTBYTE_WEB_RELAY_DIR": str(relay_dir)}),
                patch.object(smart_router, "pack_git_diff_context", return_value=("diff --git a/x b/x\n+y", ["x.py"])),
                patch.object(smart_router, "trigger_collab_job_thread") as m_thr,
            ):
                pipe._maybe_trigger_collab_watchdog(
                    {
                        "session_id": "deadbeef1234",
                        "collab_session_id": "conv-unified-1",
                        "is_helper": False,
                        "is_checkpoint": False,
                        "turn_kind": "routine_tool",
                        "has_function_call": True,
                        "thoughts_tokens": 50,
                        "output_tokens": 100,
                    }
                )
            m_thr.assert_called_once()
            self.assertEqual(m_thr.call_args.args[0]["purpose"], "mid_task_check")
            self.assertEqual(m_thr.call_args.args[0]["session_key"], "conv-unified-1")
            b_unified = collab_blackboard.load_blackboard("conv-unified-1", base_dir=collab_dir)
            self.assertEqual(
                m_thr.call_args.args[0]["relay_id"],
                smart_router.build_collab_relay_id("conv-unified-1", workspace_cwd=b_unified.get("workspace_cwd")),
            )

    def test_two_thread_per_session_routing_keeps_main_and_collab_unified(self) -> None:
        import os
        from frostbyte import hook

        self.assertEqual(smart_router.build_collab_relay_id("conv-123"), "conv-123__collab")
        self.assertEqual(smart_router.build_collab_relay_id("conv-123__collab"), "conv-123__collab")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            relay_dir = root / "web_relay"
            collab_dir = root / "collab"
            mitm_dir = root / "mitm"
            web_relay_store.save_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart", "auto_route_model": "smart"},
                base_dir=relay_dir,
            )

            seen_rids: list[str] = []

            def _fake_decide(prompt: str, **kwargs: Any) -> dict[str, Any]:
                topic = "alpha-topic" if "pertama" in prompt else "beta-topic"
                return {
                    "route": "web_relay",
                    "reason": "qa",
                    "web_model": "fast",
                    "effort": "low",
                    "relay_topic": topic,
                    "needs_runtime_brief": False,
                    "requires_post_review": False,
                    "plan_prespin": False,
                    "target_hints": [],
                    "router_source": "helper_llm",
                    "router_model": "gemini-2.5-flash-lite",
                    "helper_error": "",
                    "router_ms": 5,
                }

            def _fake_dispatch(job: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
                seen_rids.append(str(job.get("relay_id") or ""))
                return {"task_id": f"task_{len(seen_rids):012x}", "status": "running"}

            with (
                patch.dict(
                    os.environ,
                    {
                        "FROSTBYTE_WEB_RELAY_DIR": str(relay_dir),
                        "FROSTBYTE_COLLAB_DIR": str(collab_dir),
                        "FROSTBYTE_MITM_DIR": str(mitm_dir),
                        "PYTEST_CURRENT_TEST": "",
                    },
                ),
                patch.object(smart_router, "classify_prompt_hybrid", side_effect=_fake_decide),
                patch.object(hook, "_try_dashboard_collab_dispatch", side_effect=_fake_dispatch),
            ):
                out1 = hook.handle_pre_invocation(
                    {"conversationId": "sess-2thread", "invocationNum": 0, "lastUserInput": "pertanyaan pertama"}
                )
                out2 = hook.handle_pre_invocation(
                    {"conversationId": "sess-2thread", "invocationNum": 0, "lastUserInput": "pertanyaan kedua"}
                )

            expected_ws_rid = smart_router.build_collab_relay_id("sess-2thread", workspace_cwd=Path.cwd())
            self.assertEqual(seen_rids, [expected_ws_rid, expected_ws_rid])
            self.assertIn(f"relay_id={expected_ws_rid}", out1["injectSteps"][0]["systemMessage"]["systemMessage"])
            self.assertIn(f"relay_id={expected_ws_rid}", out2["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_workspace_tree_folder_loop_a_multihop_and_truncation_guard(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "repo"
            (ws / "src" / "pkg").mkdir(parents=True)
            (ws / "src" / "pkg" / "app.py").write_text("def run():\n    return 42\n", encoding="utf-8")
            (ws / ".env").write_text("SECRET_KEY=supersecret\n", encoding="utf-8")
            relay_dir = root / "web_relay"
            collab_dir = root / "collab"

            tree_txt, tree_entries = smart_router.pack_workspace_tree(ws)
            self.assertIn("src/pkg/app.py", tree_entries)
            self.assertNotIn(".env", tree_txt)

            # Folder request in pack_local_context
            folder_ctx, folder_added, _ = smart_router.pack_local_context(
                "NEEDS_CONTEXT: src/pkg/",
                ["src/pkg/"],
                cwd=ws,
                allow_bare_dirs=True,
            )
            self.assertIn("### Folder: src/pkg/", folder_ctx)
            self.assertIn("- app.py", folder_ctx)
            self.assertEqual(folder_added, ["src/pkg/"])

            # 3-hop Loop A: tree -> folder -> file -> final grounded answer mirrored to root task
            t1 = web_relay_store.create_task(prompt="tree", relay_id="r1", collab_managed=True, base_dir=relay_dir)
            web_relay_store.update_task(
                t1["task_id"],
                {
                    "status": "completed",
                    "conversation_id": "c1",
                    "request_id": "req1",
                    "response_id": "resp1",
                    "display_text": "NEEDS_CONTEXT: src/pkg/",
                    "text": "NEEDS_CONTEXT: src/pkg/",
                },
                base_dir=relay_dir,
            )
            # Before run_collab_job finishes, external wait_for_task still sees running!
            ext_mid = web_relay_client.wait_for_task(t1["task_id"], wait_seconds=0.0, base_dir=relay_dir)
            self.assertEqual(ext_mid["status"], "running")

            hop_prompts: list[str] = []

            def _fake_start(**kw: Any) -> dict[str, Any]:
                hop_prompts.append(str(kw.get("prompt") or ""))
                hop_idx = len(hop_prompts) + 1
                tk = web_relay_store.create_task(prompt=str(kw.get("prompt") or ""), relay_id="r1", base_dir=relay_dir)
                reply = (
                    "NEEDS_CONTEXT: src/pkg/app.py"
                    if hop_idx == 2
                    else "NEEDS_LOCAL_TOOLS: FIX_PLAN: fix return value in src/pkg/app.py"
                )
                web_relay_store.update_task(
                    tk["task_id"],
                    {
                        "status": "completed",
                        "conversation_id": "c1",
                        "request_id": f"req{hop_idx}",
                        "response_id": f"resp{hop_idx}",
                        "display_text": reply,
                        "text": reply,
                    },
                    base_dir=relay_dir,
                )
                return tk

            with patch.object(web_relay_client, "start_background_turn", side_effect=_fake_start):
                res = smart_router.run_collab_job(
                    {
                        "session_key": "sess-mh",
                        "purpose": "hybrid_pack",
                        "debate_enabled": False,
                        "prompt": "apa ada yang salah di project ini",
                        "model": "pro",
                        "relay_id": "r1",
                        "task_id": t1["task_id"],
                        "max_hops": 4,
                        "collab_managed": True,
                        "collab_dir": str(collab_dir),
                        "relay_dir": str(relay_dir),
                        "cwd": str(ws),
                    }
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res["hops_used"], 3)
            self.assertEqual(len(hop_prompts), 2)
            self.assertIn("### Folder: src/pkg/", hop_prompts[0])
            self.assertIn("### File: src/pkg/app.py", hop_prompts[1])

            ext_done = web_relay_client.wait_for_task(t1["task_id"], wait_seconds=0.0, base_dir=relay_dir)
            self.assertEqual(ext_done["status"], "completed")
            self.assertTrue(ext_done["collab_done"])
            self.assertIn("FIX_PLAN:", ext_done["display_text"])
            plan = collab_blackboard.pop_last_audit_plan("sess-mh", base_dir=collab_dir)
            self.assertIsNotNone(plan)

            # Truncation complaint in post_fix_review must NOT pollute last_audit_plan or advisory_notes
            t_trunc = web_relay_store.create_task(prompt="review", relay_id="r1__collab", base_dir=relay_dir)
            trunc_reply = (
                "FIX_NEEDED: The review payload truncated all core implementation hunks (950 insertions, ~90% omitted) "
                "and did not expand NEEDS_CONTEXT, so the changes cannot be verified as safe."
            )
            web_relay_store.update_task(
                t_trunc["task_id"],
                {"status": "completed", "display_text": trunc_reply, "text": trunc_reply},
                base_dir=relay_dir,
            )
            smart_router.run_collab_job(
                {
                    "session_key": "sess-trunc",
                    "purpose": "post_fix_review",
                    "prompt": "review",
                    "model": "pro",
                    "relay_id": "r1__collab",
                    "task_id": t_trunc["task_id"],
                    "max_hops": 1,
                    "collab_dir": str(collab_dir),
                    "relay_dir": str(relay_dir),
                    "cwd": str(ws),
                }
            )
            self.assertIsNone(collab_blackboard.pop_last_audit_plan("sess-trunc", base_dir=collab_dir))
            self.assertIsNone(collab_blackboard.pop_next_advisory_note("sess-trunc", base_dir=collab_dir))

    def test_pack_local_context_equal_budget_symbol_slice_and_blackboard_exec_summary(self) -> None:
        import os
        from frostbyte import mitm_pipeline

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "repo"
            pkg = ws / "src" / "frostbyte"
            pkg.mkdir(parents=True)
            big_lines = ["# header\n"] * 30 + ["def target_fn():\n", "    return 'ok-sym'\n"] + ["# tail\n"] * 120
            (pkg / "hook.py").write_text("".join(big_lines), encoding="utf-8")
            (pkg / "smart_router.py").write_text("# router\n" * 200, encoding="utf-8")
            (pkg / "collab_blackboard.py").write_text("# blackboard\n" * 200, encoding="utf-8")

            # 1) Bare filenames + equal budget: all 3 files must be included without dropping file #3
            ctx_3, files_3, _ = smart_router.pack_local_context(
                "NEEDS_CONTEXT: hook.py, smart_router.py, collab_blackboard.py",
                ["hook.py", "smart_router.py", "collab_blackboard.py"],
                cwd=ws,
                max_files=5,
                max_file_bytes=4096,
                max_total_bytes=3600,
                allow_bare_dirs=True,
            )
            self.assertEqual(
                files_3,
                ["src/frostbyte/hook.py", "src/frostbyte/smart_router.py", "src/frostbyte/collab_blackboard.py"],
            )
            self.assertIn("### File: src/frostbyte/collab_blackboard.py", ctx_3)

            # 2) Symbol slicing and line-range slicing
            sym_ctx, _, _ = smart_router.pack_local_context(
                "NEEDS_CONTEXT: src/frostbyte/hook.py:target_fn",
                ["src/frostbyte/hook.py:target_fn"],
                cwd=ws,
                max_files=2,
                max_total_bytes=4096,
            )
            self.assertIn("src/frostbyte/hook.py:31-32", sym_ctx)
            self.assertIn("L31: def target_fn():", sym_ctx)

            rng_ctx, _, _ = smart_router.pack_local_context(
                "NEEDS_CONTEXT: src/frostbyte/hook.py:29-33",
                ["src/frostbyte/hook.py:29-33"],
                cwd=ws,
                max_files=2,
                max_total_bytes=4096,
            )
            self.assertIn("L29: # header", rng_ctx)
            self.assertIn("L32:     return 'ok-sym'", rng_ctx)

            # 3) Protocol hint in pack_collab_brief
            brief = smart_router.pack_collab_brief(session_key="s-proto", collab_dir=root / "collab")
            self.assertIn("path/file.py:symbol_or_start-end", brief)

            # 4) MITM watchdog refreshes Last Exec Summary when working-tree diff_hash changes mid-turn
            collab_dir = root / "collab"
            relay_dir = root / "web_relay"
            mitm_dir = root / "mitm"
            mitm_dir.mkdir()
            web_relay_store.save_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart"},
                base_dir=relay_dir,
            )
            collab_blackboard.update_blackboard(
                "sess-lex",
                {
                    "last_route": "tools",
                    "goal_summary": "fix bug",
                    "workspace_cwd": str(ws),
                    "last_exec_summary": {"goal": "fix bug", "diff_hash": "oldhash", "files_changed": [], "review_triggered": True},
                },
                base_dir=collab_dir,
            )
            pipe = mitm_pipeline.MitmPipeline(mitm_dir=mitm_dir)
            with (
                patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": str(collab_dir), "FROSTBYTE_WEB_RELAY_DIR": str(relay_dir)}),
                patch.object(smart_router, "compute_git_diff_hash", return_value="newhash99"),
                patch.object(smart_router, "collect_workspace_telemetry", return_value={"git_modified_files": ["src/frostbyte/hook.py"]}),
            ):
                pipe._maybe_trigger_collab_watchdog(
                    {
                        "session_id": "deadbeef",
                        "collab_session_id": "sess-lex",
                        "is_helper": False,
                        "is_checkpoint": False,
                        "turn_kind": "routine_tool",
                        "has_function_call": True,
                        "thoughts_tokens": 10,
                        "output_tokens": 50,
                    }
                )
            b_after = collab_blackboard.load_blackboard("sess-lex", base_dir=collab_dir)
            lex = b_after.get("last_exec_summary") or {}
            self.assertEqual(lex.get("diff_hash"), "newhash99")
            self.assertEqual(lex.get("files_changed"), ["src/frostbyte/hook.py"])
            self.assertFalse(lex.get("review_triggered"))

    def test_loop_a_explicit_line_range_priority_and_closed_loop_consensus_gate(self) -> None:
        import os
        from frostbyte import hook
        from frostbyte.config import Config

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "repo"
            pkg = ws / "src" / "frostbyte"
            pkg.mkdir(parents=True)
            (pkg / "smart_router.py").write_text("# router head\n" * 60, encoding="utf-8")
            hook_lines = [f"# hook line {i}\n" for i in range(1, 50)]
            hook_lines[29] = "def important_mid_fn():\n"
            hook_lines[30] = "    return 'target-slice'\n"
            (pkg / "hook.py").write_text("".join(hook_lines), encoding="utf-8")
            (pkg / "collab_blackboard.py").write_text(
                "".join(f"# bb line {i}\n" for i in range(1, 30)), encoding="utf-8"
            )
            relay_dir = root / "web_relay"
            collab_dir = root / "collab"

            # 1) Loop A Hop 2 must prioritize explicit NEEDS_CONTEXT line ranges over Hop 1 hints
            t1 = web_relay_store.create_task(prompt="init", relay_id="r-slice", collab_managed=True, base_dir=relay_dir)
            web_relay_store.update_task(
                t1["task_id"],
                {
                    "status": "completed",
                    "conversation_id": "c1",
                    "request_id": "rq1",
                    "response_id": "rs1",
                    "display_text": "NEEDS_CONTEXT: src/frostbyte/hook.py:29-33, src/frostbyte/collab_blackboard.py:1-10",
                    "text": "NEEDS_CONTEXT: src/frostbyte/hook.py:29-33, src/frostbyte/collab_blackboard.py:1-10",
                },
                base_dir=relay_dir,
            )
            hop2_prompts: list[str] = []

            def _fake_hop2(**kw: Any) -> dict[str, Any]:
                hop2_prompts.append(str(kw.get("prompt") or ""))
                t2 = web_relay_store.create_task(prompt=hop2_prompts[-1], relay_id="r-slice", base_dir=relay_dir)
                web_relay_store.update_task(
                    t2["task_id"],
                    {"status": "completed", "display_text": "LGTM: verified slices.", "text": "LGTM: verified slices."},
                    base_dir=relay_dir,
                )
                return t2

            with patch.object(web_relay_client, "start_background_turn", side_effect=_fake_hop2):
                smart_router.run_collab_job(
                    {
                        "session_key": "sess-slice",
                        "purpose": "qa",
                        "prompt": "inspect hook.py and smart_router.py",
                        "hints": ["src/frostbyte/smart_router.py", "src/frostbyte/hook.py"],
                        "relay_id": "r-slice",
                        "task_id": t1["task_id"],
                        "max_hops": 2,
                        "collab_managed": True,
                        "collab_dir": str(collab_dir),
                        "relay_dir": str(relay_dir),
                        "cwd": str(ws),
                    }
                )
            self.assertEqual(len(hop2_prompts), 1)
            self.assertIn("L30: def important_mid_fn():", hop2_prompts[0])
            self.assertIn("### File: src/frostbyte/collab_blackboard.py:1-10", hop2_prompts[0])
            self.assertNotIn("### File: src/frostbyte/smart_router.py", hop2_prompts[0])

            # 2) Closed-loop Consensus: FIX_NEEDED -> PostInvocation force_continue -> test -> LGTM -> approved -> edit resets
            sess = "sess-cons"
            collab_blackboard.update_blackboard(
                sess,
                {
                    "last_route": "tools",
                    "requires_post_review": True,
                    "consensus": "pending",
                    "goal_summary": "fix bug",
                },
                base_dir=collab_dir,
            )
            t_rej = web_relay_store.create_task(prompt="rev1", relay_id=f"{sess}__collab", base_dir=relay_dir)
            web_relay_store.update_task(
                t_rej["task_id"],
                {
                    "status": "completed",
                    "display_text": "FIX_NEEDED: Missing boundary check in hook.py:30.",
                    "text": "FIX_NEEDED: Missing boundary check in hook.py:30.",
                },
                base_dir=relay_dir,
            )
            smart_router.run_collab_job(
                {
                    "session_key": sess,
                    "purpose": "post_fix_review",
                    "prompt": "rev1",
                    "diff_hash": "hash1",
                    "review_round": 1,
                    "relay_id": f"{sess}__collab",
                    "task_id": t_rej["task_id"],
                    "max_hops": 1,
                    "collab_dir": str(collab_dir),
                    "relay_dir": str(relay_dir),
                    "cwd": str(ws),
                }
            )
            b_rej = collab_blackboard.load_blackboard(sess, base_dir=collab_dir)
            self.assertEqual(b_rej["consensus"], "rejected")
            self.assertEqual(b_rej["approved_diff_hash"], "")
            self.assertEqual(b_rej["review_round"], 1)

            cfg = Config(data_dir=root / "data")
            with patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": str(collab_dir), "FROSTBYTE_WEB_RELAY_DIR": str(relay_dir)}):
                gate_out = hook.handle_post_invocation(
                    {
                        "conversationId": sess,
                        "modelResponse": {"parts": [{"text": "Selesai memperbaiki semuanya."}]},
                    },
                    config=cfg,
                )
                self.assertEqual(gate_out.get("terminationBehavior"), "force_continue")
                self.assertIn("FIX_NEEDED", gate_out["injectSteps"][0]["userMessage"]["items"][0]["text"])

                # Record test evidence via PreToolUse + PostToolUse run_command
                hook.process_hook_payload(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": sess,
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "python -m pytest -q"}},
                    },
                    config=cfg,
                )
                collab_blackboard.record_test_evidence(
                    sess,
                    command="python -m pytest -q",
                    exit_code=0,
                    summary="10 passed",
                    base_dir=collab_dir,
                )

            b_test = collab_blackboard.load_blackboard(sess, base_dir=collab_dir)
            self.assertIn("pytest", (b_test.get("last_test_summary") or {}).get("command", ""))

            # Round 2 LGTM approves diff_hash="hash2" and allows clean stop
            t_ok = web_relay_store.create_task(prompt="rev2", relay_id=f"{sess}__collab", base_dir=relay_dir)
            web_relay_store.update_task(
                t_ok["task_id"],
                {"status": "completed", "display_text": "LGTM: Boundary check and pytest verified.", "text": "LGTM: Boundary check and pytest verified."},
                base_dir=relay_dir,
            )
            smart_router.run_collab_job(
                {
                    "session_key": sess,
                    "purpose": "post_fix_review",
                    "prompt": "rev2",
                    "diff_hash": "hash2",
                    "review_round": 2,
                    "relay_id": f"{sess}__collab",
                    "task_id": t_ok["task_id"],
                    "max_hops": 1,
                    "collab_dir": str(collab_dir),
                    "relay_dir": str(relay_dir),
                    "cwd": str(ws),
                }
            )
            b_ok = collab_blackboard.load_blackboard(sess, base_dir=collab_dir)
            self.assertEqual(b_ok["consensus"], "approved")
            self.assertEqual(b_ok["approved_diff_hash"], "hash2")
            self.assertEqual(b_ok["review_round"], 2)

            with patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": str(collab_dir), "FROSTBYTE_WEB_RELAY_DIR": str(relay_dir)}):
                stop_ok = hook.handle_post_invocation(
                    {
                        "conversationId": sess,
                        "modelResponse": {"parts": [{"text": "Semua terverifikasi dan disetujui."}]},
                    },
                    config=cfg,
                )
                self.assertEqual(stop_ok, {})

                # Subsequent edit invalidates prior approval back to pending
                hook._record_session_edit_guard(cfg, sess)
            b_reset = collab_blackboard.load_blackboard(sess, base_dir=collab_dir)
            self.assertEqual(b_reset["consensus"], "pending")
            self.assertEqual(b_reset["approved_diff_hash"], "")

            # Legacy blackboard JSON lacking consensus keys + invalid status fallback
            legacy_path = collab_dir / "legacy-sess.json"
            legacy_path.write_text('{"session_key": "legacy-sess", "goal_summary": "old", "review_round": null}\n', encoding="utf-8")
            b_legacy = collab_blackboard.load_blackboard("legacy-sess", base_dir=collab_dir)
            self.assertEqual(b_legacy["consensus"], "none")
            self.assertEqual(b_legacy["review_round"], 0)
            self.assertEqual(b_legacy["last_test_summary"], {})
            b_invalid = collab_blackboard.set_consensus_state("legacy-sess", consensus="bogus", base_dir=collab_dir)
            self.assertEqual(b_invalid["consensus"], "none")

            # Rejection increments review_round, approval keeps rework count intact, and PostInvocation gates by gate_retries even if review_round > 2
            collab_blackboard.update_blackboard(
                "sess-rr",
                {"last_route": "tools", "requires_post_review": True, "consensus": "pending", "review_round": 0},
                base_dir=collab_dir,
            )
            t_rr_ok = web_relay_store.create_task(prompt="rr1", relay_id="sess-rr__collab", base_dir=relay_dir)
            web_relay_store.update_task(
                t_rr_ok["task_id"],
                {"status": "completed", "display_text": "LGTM: clean.", "text": "LGTM: clean."},
                base_dir=relay_dir,
            )
            smart_router.run_collab_job(
                {
                    "session_key": "sess-rr",
                    "purpose": "post_fix_review",
                    "prompt": "rr1",
                    "diff_hash": "h1",
                    "relay_id": "sess-rr__collab",
                    "task_id": t_rr_ok["task_id"],
                    "max_hops": 1,
                    "collab_dir": str(collab_dir),
                    "relay_dir": str(relay_dir),
                }
            )
            self.assertEqual(collab_blackboard.load_blackboard("sess-rr", base_dir=collab_dir)["review_round"], 0)

            collab_blackboard.update_blackboard("sess-rr", {"review_round": 4, "consensus": "rejected", "signoff_note": "FIX_NEEDED: x"}, base_dir=collab_dir)
            with patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": str(collab_dir), "FROSTBYTE_WEB_RELAY_DIR": str(relay_dir)}):
                gate_hi = hook.handle_post_invocation(
                    {"conversationId": "sess-rr", "modelResponse": {"parts": [{"text": "Done."}]}},
                    config=cfg,
                )
            self.assertEqual(gate_hi.get("terminationBehavior"), "force_continue")

            # Worker failure/timeout clears last_review_diff_hash and sets consensus="error" without escalation_flag
            collab_blackboard.update_blackboard(
                "sess-err",
                {"last_review_diff_hash": "hash-locked", "consensus": "pending"},
                base_dir=collab_dir,
            )
            t_err = web_relay_store.create_task(prompt="rev-err", relay_id="sess-err__collab", base_dir=relay_dir)
            web_relay_store.update_task(
                t_err["task_id"],
                {"status": "failed", "errors": [{"message": "timeout"}]},
                base_dir=relay_dir,
            )
            res_err = smart_router.run_collab_job(
                {
                    "session_key": "sess-err",
                    "purpose": "post_fix_review",
                    "prompt": "rev-err",
                    "diff_hash": "hash-locked",
                    "relay_id": "sess-err__collab",
                    "task_id": t_err["task_id"],
                    "max_hops": 1,
                    "collab_dir": str(collab_dir),
                    "relay_dir": str(relay_dir),
                }
            )
            self.assertFalse(res_err["ok"])
            b_err = collab_blackboard.load_blackboard("sess-err", base_dir=collab_dir)
            self.assertEqual(b_err["consensus"], "error")
            self.assertEqual(b_err["last_review_diff_hash"], "")
            self.assertFalse(b_err["escalation_flag"])

            # Ambiguous post_fix_review reply (no LGTM:/FIX_NEEDED:) stays pending
            t_amb = web_relay_store.create_task(prompt="rev-amb", relay_id="sess-amb__collab", base_dir=relay_dir)
            web_relay_store.update_task(
                t_amb["task_id"],
                {"status": "completed", "display_text": "Looks interesting, maybe check imports.", "text": "Looks interesting, maybe check imports."},
                base_dir=relay_dir,
            )
            smart_router.run_collab_job(
                {
                    "session_key": "sess-amb",
                    "purpose": "post_fix_review",
                    "prompt": "rev-amb",
                    "diff_hash": "hash-amb",
                    "relay_id": "sess-amb__collab",
                    "task_id": t_amb["task_id"],
                    "max_hops": 1,
                    "collab_dir": str(collab_dir),
                    "relay_dir": str(relay_dir),
                }
            )
            self.assertEqual(collab_blackboard.load_blackboard("sess-amb", base_dir=collab_dir)["consensus"], "pending")

            # MITM STOP bypasses 45s cooldown for new unapproved diff_hash, but respects review_round >= 2
            import time as _time
            from frostbyte import mitm_pipeline
            mitm_dir = root / "mitm"
            mitm_dir.mkdir(exist_ok=True)
            web_relay_store.save_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart"},
                base_dir=relay_dir,
            )
            pipe2 = mitm_pipeline.MitmPipeline(mitm_dir=mitm_dir)
            collab_blackboard.update_blackboard(
                "sess-cd",
                {
                    "last_route": "tools",
                    "goal_summary": "quick edit",
                    "workspace_cwd": str(ws),
                    "baseline_diff_hash": "",
                    "last_review_diff_hash": "old-diff",
                    "approved_diff_hash": "",
                    "last_review_at": _time.time() - 5.0,
                    "review_round": 1,
                },
                base_dir=collab_dir,
            )
            with (
                patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": str(collab_dir), "FROSTBYTE_WEB_RELAY_DIR": str(relay_dir)}),
                patch.object(smart_router, "compute_git_diff_hash", return_value="fresh-diff-2"),
                patch.object(smart_router, "pack_git_diff_context", return_value=("diff --git a/x b/x\n+y", ["x.py"])),
                patch.object(smart_router, "trigger_collab_job_thread") as m_stop_rev,
            ):
                pipe2._maybe_trigger_collab_watchdog(
                    {
                        "session_id": "dead01",
                        "collab_session_id": "sess-cd",
                        "is_helper": False,
                        "is_checkpoint": False,
                        "turn_kind": "reasoning",
                        "finish_reason": "STOP",
                        "has_function_call": False,
                    }
                )
                m_stop_rev.assert_called_once()

                collab_blackboard.update_blackboard("sess-cd", {"review_round": 2, "last_review_diff_hash": "other"}, base_dir=collab_dir)
                m_stop_rev.reset_mock()
                pipe2._maybe_trigger_collab_watchdog(
                    {
                        "session_id": "dead01",
                        "collab_session_id": "sess-cd",
                        "is_helper": False,
                        "is_checkpoint": False,
                        "turn_kind": "reasoning",
                        "finish_reason": "STOP",
                        "has_function_call": False,
                    }
                )
                m_stop_rev.assert_not_called()

            # web_relay -> NEEDS_LOCAL_TOOLS handoff promotes last_route='tools' & requires_post_review=True so Stage-2 runs;
            # and starting a new goal resets review_round=0 across all routes
            collab_blackboard.update_blackboard(
                "sess-handoff",
                {"last_route": "web_relay", "requires_post_review": False, "consensus": "none", "review_round": 2, "goal_summary": "old goal"},
                base_dir=collab_dir,
            )
            t_ho = web_relay_store.create_task(prompt="qa", relay_id="sess-handoff", base_dir=relay_dir)
            web_relay_store.update_task(
                t_ho["task_id"],
                {"status": "completed", "display_text": "NEEDS_LOCAL_TOOLS: edit hook.py", "text": "NEEDS_LOCAL_TOOLS: edit hook.py"},
                base_dir=relay_dir,
            )
            smart_router.run_collab_job(
                {
                    "session_key": "sess-handoff",
                    "purpose": "qa",
                    "prompt": "qa",
                    "relay_id": "sess-handoff",
                    "task_id": t_ho["task_id"],
                    "max_hops": 1,
                    "collab_dir": str(collab_dir),
                    "relay_dir": str(relay_dir),
                }
            )
            b_ho = collab_blackboard.load_blackboard("sess-handoff", base_dir=collab_dir)
            self.assertEqual(b_ho["last_route"], "tools")
            self.assertTrue(b_ho["requires_post_review"])
            self.assertEqual(b_ho["consensus"], "pending")

            # pack_collab_brief includes explicit consensus= and round=
            collab_blackboard.update_blackboard(
                "sess-handoff",
                {"last_exec_summary": {"files_changed": ["a.py"], "diff_hash": "d1", "review_triggered": True, "updated_at_iso": "2026-12-14T00:00:00Z"}},
                base_dir=collab_dir,
            )
            brief_ho = smart_router.pack_collab_brief(session_key="sess-handoff", collab_dir=collab_dir, include_logs=True)
            self.assertIn("consensus=pending", brief_ho)
            self.assertIn("round=2", brief_ho)

            # _record_session_edit_guard promotes web_relay -> tools & requires_post_review=True on file edit
            collab_blackboard.update_blackboard(
                "sess-edit-prom",
                {"last_route": "web_relay", "requires_post_review": False, "consensus": "none"},
                base_dir=collab_dir,
            )
            with patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": str(collab_dir)}):
                hook._record_session_edit_guard(cfg, "sess-edit-prom")
            b_prom = collab_blackboard.load_blackboard("sess-edit-prom", base_dir=collab_dir)
            self.assertEqual(b_prom["last_route"], "tools")
            self.assertTrue(b_prom["requires_post_review"])
            self.assertEqual(b_prom["consensus"], "pending")

            # New goal via web_relay resets review_round=0 so subsequent task is never locked out of Stage-2 review
            with patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": str(collab_dir), "FROSTBYTE_WEB_RELAY_DIR": str(relay_dir)}):
                with patch.object(
                    smart_router,
                    "classify_prompt_hybrid",
                    return_value={
                        "route": "web_relay",
                        "reason": "qa",
                        "web_model": "fast",
                        "effort": "low",
                        "relay_topic": "",
                        "needs_project_overview": False,
                        "needs_local_context": False,
                        "needs_runtime_brief": False,
                        "needs_git_diff": False,
                        "target_hints": [],
                        "plan_prespin": False,
                        "requires_post_review": False,
                        "router_source": "helper_llm",
                        "router_model": "gemini-3.5-flash-lite",
                        "helper_error": "",
                        "router_ms": 5,
                    },
                ):
                    hook.handle_pre_invocation(
                        {"conversationId": "sess-handoff", "invocationNum": 0, "lastUserInput": "tugas baru berbeda"},
                        config=cfg,
                    )
            b_new = collab_blackboard.load_blackboard("sess-handoff", base_dir=collab_dir)
            self.assertEqual(b_new["review_round"], 0)
            self.assertEqual(b_new["last_review_diff_hash"], "")

            # SYSTEM turn (e.g. post-compaction / background pytest result) with scrolled user_step must NOT re-dispatch web_relay
            tr_file = ws / "transcript.jsonl"
            tr_lines = [json.dumps({"step_index": 10, "source": "USER_EXPLICIT", "content": "<USER_REQUEST>audit sistem</USER_REQUEST>"})]
            tr_lines.extend(json.dumps({"step_index": 11 + i, "source": "MODEL", "content": "tool step"}) for i in range(45))
            tr_lines.append(json.dumps({"step_index": 99, "source": "SYSTEM", "content": "<SYSTEM_MESSAGE>[Message] task finished</SYSTEM_MESSAGE>"}))
            tr_lines.append(json.dumps({"step_index": 100, "source": "MODEL", "content": ""}))
            tr_file.write_text("\n".join(tr_lines) + "\n", encoding="utf-8")
            collab_blackboard.update_blackboard("sess-sys-resume", {"last_user_step": "5", "goal_summary": "older goal", "last_route": "tools"}, base_dir=collab_dir)
            with patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": str(collab_dir), "FROSTBYTE_WEB_RELAY_DIR": str(relay_dir)}):
                with patch.object(smart_router, "classify_prompt_hybrid") as m_cls:
                    out_sys = hook.handle_pre_invocation(
                        {"conversationId": "sess-sys-resume", "invocationNum": 0, "lastUserInput": "audit sistem", "transcriptPath": str(tr_file)},
                        config=cfg,
                    )
            m_cls.assert_not_called()
            self.assertEqual(out_sys, {})

            # Fresh USER_EXPLICIT turn followed only by empty MODEL placeholder MUST classify normally
            tr_fresh = ws / "transcript_fresh.jsonl"
            tr_fresh.write_text(
                "\n".join([
                    json.dumps({"step_index": 100, "source": "MODEL", "content": "old answer"}),
                    json.dumps({"step_index": 101, "source": "USER_EXPLICIT", "content": "<USER_REQUEST>pertanyaan baru</USER_REQUEST>"}),
                    json.dumps({"step_index": 102, "source": "MODEL", "content": ""}),
                ]) + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": str(collab_dir), "FROSTBYTE_WEB_RELAY_DIR": str(relay_dir)}):
                with patch.object(
                    smart_router,
                    "classify_prompt_hybrid",
                    return_value={"route": "tools", "reason": "ok", "web_model": "fast", "effort": "low", "relay_topic": "", "needs_project_overview": False, "needs_local_context": False, "needs_runtime_brief": False, "needs_git_diff": False, "target_hints": [], "plan_prespin": False, "requires_post_review": False, "router_source": "helper_llm", "router_model": "gemini-3.5-flash-lite", "helper_error": "", "router_ms": 2},
                ) as m_fresh:
                    hook.handle_pre_invocation(
                        {"conversationId": "sess-sys-resume", "invocationNum": 0, "lastUserInput": "pertanyaan baru", "transcriptPath": str(tr_fresh)},
                        config=cfg,
                    )
            m_fresh.assert_called_once()

            # Atomic try_claim_post_fix_review allows only 1 of concurrent callers for the same diff_hash
            claim_results: list[bool] = []
            claim_lock = threading.Lock()

            def _try_claim() -> None:
                res_c = collab_blackboard.try_claim_post_fix_review(
                    "sess-atomic-claim",
                    diff_hash="hash_same_1",
                    cooldown_sec=90.0,
                    files_changed=["src/frostbyte/hook.py"],
                    base_dir=collab_dir,
                )
                with claim_lock:
                    claim_results.append(res_c)

            workers = [threading.Thread(target=_try_claim) for _ in range(4)]
            for w in workers:
                w.start()
            for w in workers:
                w.join(timeout=5.0)
            self.assertEqual(claim_results.count(True), 1)
            self.assertEqual(claim_results.count(False), 3)

    def test_workspace_relay_scoping_seen_files_helper_reader_and_consensus_wait(self) -> None:
        import os
        from frostbyte import dashboard, hook
        from frostbyte.config import Config

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "workspace_x"
            src_dir = ws / "src"
            src_dir.mkdir(parents=True)
            mod_file = src_dir / "engine.py"
            mod_file.write_text("def run_engine():\n    return 42\n", encoding="utf-8")
            relay_dir = root / "web_relay"
            collab_dir = root / "collab"
            mitm_dir = root / "mitm"
            mitm_dir.mkdir(parents=True)

            # 1) Different IDE sessions in the SAME workspace share 1 workspace relay_id
            rid1 = smart_router.build_collab_relay_id("ide-sess-1", workspace_cwd=ws)
            rid2 = smart_router.build_collab_relay_id("ide-sess-2", workspace_cwd=ws)
            self.assertTrue(rid1.startswith("ws_"))
            self.assertEqual(rid1, rid2)

            # 2) Unchanged files in active conversation are skipped by filter_unseen_or_changed_hints
            fps = smart_router.collect_file_fingerprints(["src/engine.py"], cwd=ws)
            web_relay_store.save_relay(rid1, {"conversation_id": "c_active_1"}, base_dir=relay_dir)
            web_relay_store.mark_relay_seen_files(rid1, fps, workspace_path=str(ws), base_dir=relay_dir)
            to_pack, already_seen = smart_router.filter_unseen_or_changed_hints(
                ["src/engine.py", "src/engine.py:1-2"],
                cwd=ws,
                relay_id=rid1,
                relay_dir=relay_dir,
            )
            self.assertEqual(already_seen, ["src/engine.py"])
            self.assertEqual(to_pack, ["src/engine.py:1-2"])
            # After modifying the file, it is marked for re-packing
            mod_file.write_text("def run_engine():\n    return 99\n", encoding="utf-8")
            newer = time.time() + 5.0
            os.utime(mod_file, (newer, newer))
            to_pack_mod, already_mod = smart_router.filter_unseen_or_changed_hints(
                ["src/engine.py"], cwd=ws, relay_id=rid1, relay_dir=relay_dir
            )
            self.assertEqual(to_pack_mod, ["src/engine.py"])
            self.assertEqual(already_mod, [])

            # 3) Helper LLM (gemini-3.5-flash*) resolves ambiguous NEEDS_CONTEXT requests for Web Gemini
            with patch.object(
                smart_router,
                "call_helper_llm_json",
                return_value={"targets": ["src/engine.py:1-2"], "reason": "matched engine"},
            ) as helper_mock:
                ctx_blk, added, _, used_helper = smart_router.resolve_needs_context_with_helper(
                    "NEEDS_CONTEXT: file yang menjalankan engine utama",
                    cwd=ws,
                    mitm_dir=mitm_dir,
                )
                self.assertTrue(used_helper)
                self.assertEqual(added, ["src/engine.py"])
                self.assertIn("return 99", ctx_blk)
                self.assertEqual(helper_mock.call_count, 1)

            # 4) Consensus gate forces wait once when Stage-2 post_fix_review is still running
            sess_wait = "sess-wait-rev"
            web_relay_store.save_state({"logged_in": True, "auto_route": True}, base_dir=relay_dir)
            t_run = web_relay_store.create_task(
                prompt="review", model="fast", relay_id=rid1, base_dir=relay_dir
            )
            collab_blackboard.set_pending_web_task(
                sess_wait,
                task_id=t_run["task_id"],
                purpose="post_fix_review",
                model="fast",
                relay_id=rid1,
                status="running",
                base_dir=collab_dir,
            )
            collab_blackboard.update_blackboard(
                sess_wait,
                {
                    "last_route": "tools",
                    "requires_post_review": True,
                    "consensus": "pending",
                },
                base_dir=collab_dir,
            )
            cfg = Config(data_dir=root, anti_stall_hook=True, anti_stall_max_retries=1)
            with patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": str(collab_dir), "FROSTBYTE_WEB_RELAY_DIR": str(relay_dir)}), \
                 patch("frostbyte.web_relay_client.wait_for_task", return_value={"task_id": t_run["task_id"], "status": "running"}):
                gate_wait = hook.handle_post_invocation(
                    {"conversationId": sess_wait, "modelResponse": {"parts": [{"text": "Selesai edit."}]}},
                    config=cfg,
                )
                self.assertEqual(gate_wait.get("terminationBehavior"), "force_continue")
                self.assertIn("REVIEW_IN_PROGRESS", gate_wait["injectSteps"][0]["userMessage"]["items"][0]["text"])

            # 5) Dashboard dispatch deduplication within 2.5s window
            tid_a = dashboard._dedup_collab_dispatch(rid1, "plan", "cek arsitektur")
            self.assertEqual(tid_a, "")
            dashboard._remember_collab_dispatch(rid1, "plan", "cek arsitektur", "task_abc12345")
            self.assertEqual(dashboard._dedup_collab_dispatch(rid1, "plan", "cek arsitektur"), "task_abc12345")

            # 6) Bare-filename NEEDS_CONTEXT invokes Helper LLM + AST Symbol Index instead of Line-1 imports
            router_mod = src_dir / "router_mod.py"
            lines_mod = [f"import os as _unused_{i}\n" for i in range(45)]
            lines_mod.extend([
                "def target_relay_router(ws_cwd):\n",
                "    return f'ws_{ws_cwd}'\n",
            ])
            router_mod.write_text("".join(lines_mod), encoding="utf-8")

            seen_helper_prompts: list[str] = []

            def _fake_helper_ctx(p_txt: str, **kwargs: Any) -> dict[str, Any]:
                seen_helper_prompts.append(p_txt)
                return {"targets": ["src/router_mod.py:target_relay_router"], "reason": "symbol match"}

            with patch.object(smart_router, "call_helper_llm_json", side_effect=_fake_helper_ctx):
                blk_sym, added_sym, _, used_h = smart_router.resolve_needs_context_with_helper(
                    "NEEDS_CONTEXT: src/router_mod.py",
                    cwd=ws,
                    mitm_dir=mitm_dir,
                    prompt_context="cek target_relay_router",
                )
            self.assertTrue(used_h)
            self.assertEqual(added_sym, ["src/router_mod.py"])
            self.assertIn("target_relay_router", blk_sym)
            self.assertNotIn("_unused_0", blk_sym)
            self.assertTrue(seen_helper_prompts)
            self.assertIn("Symbol & Match Index", seen_helper_prompts[0])
            self.assertIn("target_relay_router:L46-47", seen_helper_prompts[0])

            # 7) Multi-line NEEDS_CONTEXT with partial path (`pkg/a.py:1-2` -> `src/pkg/a.py`) + missing guessed file triggers Helper
            pkg_sub = src_dir / "frostbyte"
            pkg_sub.mkdir(exist_ok=True)
            (pkg_sub / "web_relay_store.py").write_text("def load_relay():\n    return {}\n", encoding="utf-8")
            (pkg_sub / "web_relay_client.py").write_text("def stream_gemini_turn():\n    return {'ok': True}\n", encoding="utf-8")
            multi_req = (
                "NEEDS_CONTEXT: frostbyte/web_relay_store.py:1-2\n"
                "NEEDS_CONTEXT: frostbyte/web_relay.py:1-20"
            )
            with patch.object(
                smart_router,
                "call_helper_llm_json",
                return_value={"targets": ["src/frostbyte/web_relay_client.py:1-2"], "reason": "real relay client"},
            ) as m_multi:
                blk_m, added_m, _, used_hm = smart_router.resolve_needs_context_with_helper(
                    multi_req,
                    cwd=ws,
                    mitm_dir=mitm_dir,
                )
            self.assertTrue(used_hm)
            self.assertEqual(m_multi.call_count, 1)
            self.assertIn("src/frostbyte/web_relay_store.py", added_m)
            self.assertIn("src/frostbyte/web_relay_client.py", added_m)
            self.assertIn("def load_relay", blk_m)
            self.assertIn("def stream_gemini_turn", blk_m)

            # 8) Helper prompt explicitly discloses already-packed & unresolved paths and skips redundant file re-packing
            seen_prompts_8: list[str] = []

            def _fake_helper_dedup(p_txt: str, **kwargs: Any) -> dict[str, Any]:
                seen_prompts_8.append(p_txt)
                return {
                    "targets": [
                        "src/frostbyte/web_relay_store.py:1-2",
                        "src/frostbyte/web_relay_client.py:1-2",
                    ],
                    "reason": "skip duplicate store, add real client",
                }

            with patch.object(smart_router, "call_helper_llm_json", side_effect=_fake_helper_dedup):
                blk_d, added_d, _, used_hd = smart_router.resolve_needs_context_with_helper(
                    multi_req,
                    cwd=ws,
                    mitm_dir=mitm_dir,
                )
            self.assertTrue(used_hd)
            self.assertIn("Already packed files", seen_prompts_8[0])
            self.assertIn("src/frostbyte/web_relay_store.py", seen_prompts_8[0])
            self.assertIn("Unresolved requested paths", seen_prompts_8[0])
            self.assertIn("frostbyte/web_relay.py:1-20", seen_prompts_8[0])
            self.assertEqual(blk_d.count("### File: src/frostbyte/web_relay_store.py"), 1)
            self.assertIn("### File: src/frostbyte/web_relay_client.py", blk_d)
            self.assertEqual(added_d, ["src/frostbyte/web_relay_store.py", "src/frostbyte/web_relay_client.py"])

    def test_hard_tool_call_dedup_and_no_diff_circuit_breaker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(
                data_dir=root / "data",
                guard_tool_loops=True,
                guard_max_no_diff_turns=3,
            )
            sid = "conv-dedup-circuit-1"

            # 1) Back-to-back identical tool call is blocked immediately
            p1 = {
                "hookEventName": "PreToolUse",
                "conversationId": sid,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
            }
            self.assertEqual(process_hook_payload(p1, config=cfg)["decision"], "allow")
            d2 = process_hook_payload(p1, config=cfg)
            self.assertEqual(d2["decision"], "deny")
            self.assertIn("consecutive identical tool call", d2["reason"].lower())

            # Exempt polling tool (command_status) can be called back-to-back
            poll = {
                "hookEventName": "PreToolUse",
                "conversationId": sid,
                "toolCall": {"name": "command_status", "args": {"CommandId": "cmd-1"}},
            }
            self.assertEqual(process_hook_payload(poll, config=cfg)["decision"], "allow")
            self.assertEqual(process_hook_payload(poll, config=cfg)["decision"], "allow")

            # 2) Circuit breaker caps consecutive tool turns when working tree diff is unchanged
            sid2 = "conv-circuit-diff-2"
            with patch.object(smart_router, "compute_git_diff_hash", return_value="hash-unchanged"):
                for idx in range(3):
                    req = {
                        "hookEventName": "PreToolUse",
                        "conversationId": sid2,
                        "cwd": str(root),
                        "toolCall": {"name": "run_command", "args": {"CommandLine": f"echo step-{idx}"}},
                    }
                    self.assertEqual(process_hook_payload(req, config=cfg)["decision"], "allow")
                req_over = {
                    "hookEventName": "PreToolUse",
                    "conversationId": sid2,
                    "cwd": str(root),
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "echo step-3"}},
                }
                d_over = process_hook_payload(req_over, config=cfg)
                self.assertEqual(d_over["decision"], "deny")
                self.assertIn("circuit breaker", d_over["reason"].lower())

            # Diff hash mutation resets the counter
            with patch.object(smart_router, "compute_git_diff_hash", return_value="hash-mutated"):
                req_new = {
                    "hookEventName": "PreToolUse",
                    "conversationId": sid2,
                    "cwd": str(root),
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "echo step-4"}},
                }
                self.assertEqual(process_hook_payload(req_new, config=cfg)["decision"], "allow")

    def test_mid_task_peer_check_dedup_on_same_diff_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mitm_dir = root / "mitm"
            collab_dir = root / "collab"
            relay_dir = root / "web_relay"
            ws = root / "ws"
            ws.mkdir()
            sid = "conv-peer-dedup-1"
            collab_blackboard.update_blackboard(
                sid,
                {
                    "last_route": "tools",
                    "workspace_cwd": str(ws),
                    "goal_summary": "Fix loop",
                    "tools_turn_count": 3,
                    "last_peer_check_turn": 0,
                    "last_peer_check_at": 0.0,
                    "last_peer_check_diff_hash": "diff-abc",
                },
                base_dir=collab_dir,
            )
            web_relay_store.save_state({"logged_in": True, "auto_route": True, "auto_route_policy": "smart"}, base_dir=relay_dir)
            pipe = MitmPipeline(mitm_dir=mitm_dir)
            entry = {
                "session_id": sid,
                "collab_session_id": sid,
                "turn_kind": "routine_tool",
                "has_function_call": True,
                "thoughts_tokens": 100,
                "output_tokens": 200,
            }
            with (
                patch.dict("os.environ", {"FROSTBYTE_COLLAB_DIR": str(collab_dir), "FROSTBYTE_WEB_RELAY_DIR": str(relay_dir)}),
                patch.object(smart_router, "compute_git_diff_hash", return_value="diff-abc"),
                patch.object(smart_router, "pack_git_diff_context", return_value=("diff --git a/x b/x", ["x.py"])),
                patch.object(smart_router, "trigger_collab_job_thread") as m_trig,
            ):
                pipe._maybe_trigger_collab_watchdog(entry)
                self.assertEqual(m_trig.call_count, 0)

            with (
                patch.dict("os.environ", {"FROSTBYTE_COLLAB_DIR": str(collab_dir), "FROSTBYTE_WEB_RELAY_DIR": str(relay_dir)}),
                patch.object(smart_router, "compute_git_diff_hash", return_value="diff-xyz"),
                patch.object(smart_router, "pack_git_diff_context", return_value=("diff --git a/x b/x", ["x.py"])),
                patch.object(smart_router, "trigger_collab_job_thread") as m_trig2,
            ):
                pipe._maybe_trigger_collab_watchdog(entry)
                self.assertEqual(m_trig2.call_count, 1)
                board_after = collab_blackboard.load_blackboard(sid, base_dir=collab_dir)
                self.assertEqual(board_after["last_peer_check_diff_hash"], "diff-xyz")

    def test_task_aware_auto_compaction_guard_and_state_preservation(self) -> None:
        # 1) User turn boundary check
        mid_tool_contents = [
            {"role": "user", "parts": [{"text": "Do task"}]},
            {"role": "model", "parts": [{"functionCall": {"name": "run_command", "args": {}}}]},
            {"role": "user", "parts": [{"functionResponse": {"name": "run_command", "response": {"ok": True}}}]},
        ]
        user_turn_contents = [
            {"role": "user", "parts": [{"text": "Do task"}]},
            {"role": "model", "parts": [{"text": "Done."}]},
            {"role": "user", "parts": [{"text": "Next step?"}]},
        ]
        self.assertFalse(MitmPipeline._is_user_turn_boundary(mid_tool_contents))
        self.assertTrue(MitmPipeline._is_user_turn_boundary(user_turn_contents))

        # 2) Active state injection preserves goal, modified files, and blackboard status
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mitm_dir = root / "mitm"
            collab_dir = root / "collab"
            sid = "conv-compact-state-1"
            collab_blackboard.update_blackboard(
                sid,
                {
                    "goal_summary": "Implement task-aware compaction guard",
                    "modified_files": ["src/frostbyte/mitm_pipeline.py", "src/frostbyte/hook.py"],
                    "consensus": "pending",
                    "review_round": 1,
                    "last_route": "tools",
                    "requires_post_review": True,
                },
                base_dir=collab_dir,
            )
            pipe = MitmPipeline(mitm_dir=mitm_dir)
            compacted = [
                {"role": "user", "parts": [{"text": "[COMPACTED SUMMARY]\nPrevious turns."}]},
                {"role": "model", "parts": [{"text": "Understood."}]},
            ]
            with patch.dict("os.environ", {"FROSTBYTE_COLLAB_DIR": str(collab_dir)}):
                pipe._inject_active_state_into_compacted_contents(compacted, collab_sid=sid)
            txt = compacted[0]["parts"][0]["text"]
            self.assertIn("[FrostByte Active Task State]", txt)
            self.assertIn("Goal: Implement task-aware compaction guard", txt)
            self.assertIn("Modified Files: src/frostbyte/mitm_pipeline.py, src/frostbyte/hook.py", txt)
            self.assertIn("consensus=pending", txt)
            self.assertIn("review_round=1", txt)

            # 3) Active pending_web_task defers auto-compaction even at a user turn boundary
            collab_blackboard.set_pending_web_task(
                sid,
                task_id="wt-running-1",
                purpose="post_fix_review",
                status="running",
                base_dir=collab_dir,
            )
            with patch.dict("os.environ", {"FROSTBYTE_COLLAB_DIR": str(collab_dir)}):
                self.assertTrue(pipe._has_active_pending_web_task(collab_sid=sid))
            collab_blackboard.clear_pending_web_task(sid, base_dir=collab_dir)
            with patch.dict("os.environ", {"FROSTBYTE_COLLAB_DIR": str(collab_dir)}):
                self.assertFalse(pipe._has_active_pending_web_task(collab_sid=sid))

    def test_lgtm_terminal_gate_blocks_peer_check_and_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mitm_dir = root / "mitm"
            collab_dir = root / "collab"
            relay_dir = root / "web_relay"
            ws = root / "ws"
            ws.mkdir()
            sid = "conv-lgtm-gate-1"
            collab_blackboard.update_blackboard(
                sid,
                {
                    "last_route": "tools",
                    "workspace_cwd": str(ws),
                    "goal_summary": "Terminal gate test",
                    "tools_turn_count": 6,
                    "last_peer_check_turn": 0,
                    "last_peer_check_at": 0.0,
                    "consensus": "approved",
                    "approved_diff_hash": "diff-approved-1",
                    "task_active": True,
                },
                base_dir=collab_dir,
            )
            web_relay_store.save_state({"logged_in": True, "auto_route": True, "auto_route_policy": "smart"}, base_dir=relay_dir)
            pipe = MitmPipeline(mitm_dir=mitm_dir)
            entry = {
                "session_id": sid,
                "collab_session_id": sid,
                "turn_kind": "routine_tool",
                "has_function_call": True,
                "thoughts_tokens": 100,
                "output_tokens": 200,
            }
            with (
                patch.dict("os.environ", {"FROSTBYTE_COLLAB_DIR": str(collab_dir), "FROSTBYTE_WEB_RELAY_DIR": str(relay_dir)}),
                patch.object(smart_router, "compute_git_diff_hash", return_value="diff-approved-1"),
                patch.object(smart_router, "pack_git_diff_context", return_value=("diff --git a/x b/x", ["x.py"])),
                patch.object(smart_router, "trigger_collab_job_thread") as m_trig,
            ):
                pipe._maybe_trigger_collab_watchdog(entry)
                self.assertEqual(m_trig.call_count, 0)

            cfg = Config(data_dir=root / "data", guard_tool_loops=True, guard_max_no_diff_turns=4)
            with (
                patch.dict("os.environ", {"FROSTBYTE_COLLAB_DIR": str(collab_dir)}),
                patch.object(smart_router, "compute_git_diff_hash", return_value="diff-approved-1"),
            ):
                res = process_hook_payload(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": sid,
                        "cwd": str(ws),
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
                    },
                    config=cfg,
                )
            self.assertEqual(res["decision"], "deny")
            self.assertIn("lgtm approved", res["reason"].lower())

    def test_max_web_model_cap_hydrogen_thinking_high(self) -> None:
        capped_state = {
            "max_web_model": "fast",
            "max_web_effort": "high",
            "available_models": [
                {"id": "1", "name": "4 Hydrogen", "mode_category": "MODE_CATEGORY_FAST"},
                {"id": "2", "name": "4 Neon", "mode_category": "MODE_CATEGORY_PRO"},
            ],
        }
        self.assertEqual(
            smart_router.pick_smart_web_model("Analisis root cause race condition deadlock", preferred_model="smart", state=capped_state),
            ("fast", "high"),
        )
        self.assertEqual(
            smart_router.pick_smart_web_model("Bandingkan arsitektur MQTT vs CoAP", preferred_model="pro", state=capped_state),
            ("fast", "high"),
        )
        self.assertEqual(
            smart_router.pick_smart_web_model("Jalankan smoke test pytest", preferred_model="smart", state=capped_state),
            ("fast", "low"),
        )

    def test_min_web_model_floor_forbids_low_and_enforces_hydrogen_thinking_medium(self) -> None:
        floored_state = {
            "min_web_model": "fast",
            "min_web_effort": "medium",
            "max_web_model": "fast",
            "max_web_effort": "high",
            "available_models": [
                {"id": "1", "name": "4 Hydrogen", "mode_category": "MODE_CATEGORY_FAST"},
                {"id": "2", "name": "4 Neon", "mode_category": "MODE_CATEGORY_PRO"},
            ],
        }
        self.assertEqual(
            smart_router.pick_smart_web_model("Jalankan smoke test pytest", preferred_model="smart", state=floored_state),
            ("fast", "medium"),
        )
        self.assertEqual(
            smart_router.pick_smart_web_model("Cek status singkat", preferred_model="fast", state=floored_state),
            ("fast", "medium"),
        )
        self.assertEqual(
            smart_router.pick_smart_web_model("Cek status singkat", preferred_model="flash-lite", state=floored_state),
            ("fast", "medium"),
        )
        self.assertEqual(
            smart_router.pick_smart_web_model("Analisis root cause race condition deadlock", preferred_model="smart", state=floored_state),
            ("fast", "high"),
        )
        self.assertEqual(
            web_relay_store.clamp_web_model_and_effort("fast", "low", floored_state),
            ("fast", "medium"),
        )
        self.assertEqual(
            web_relay_store.clamp_web_model_and_effort("flash-lite", "minimal", floored_state),
            ("fast", "medium"),
        )

    def test_web_model_cap_supports_pro_and_uncapped_min_high_effort(self) -> None:
        models = [
            {"id": "1", "name": "4 Hydrogen", "mode_category": "MODE_CATEGORY_FAST"},
            {"id": "2", "name": "4 Neon", "mode_category": "MODE_CATEGORY_PRO"},
        ]
        pro_cap = {"max_web_model": "pro", "max_web_effort": "high", "available_models": models}
        self.assertEqual(
            smart_router.pick_smart_web_model("Analisis mendalam race condition", preferred_model="thinking", state=pro_cap),
            ("pro", "high"),
        )
        self.assertEqual(
            smart_router.pick_smart_web_model("Bandingkan arsitektur MQTT vs CoAP", preferred_model="pro", state=pro_cap),
            ("pro", "medium"),
        )
        uncapped_high = {"max_web_model": "", "min_web_effort": "high", "max_web_effort": "high", "available_models": models}
        self.assertEqual(
            smart_router.pick_smart_web_model("Bandingkan arsitektur MQTT vs CoAP", preferred_model="pro", state=uncapped_high),
            ("pro", "high"),
        )
        self.assertEqual(
            web_relay_store.clamp_web_model_and_effort("pro", "medium", uncapped_high),
            ("pro", "high"),
        )

    def test_delta_diff_priority_and_full_needs_context_slice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Prioritized diff puts core/modified files before MEMORY.md / Start-FrostByte.bat
            fake_diff = (
                "diff --git a/MEMORY.md b/MEMORY.md\n"
                "--- a/MEMORY.md\n+++ b/MEMORY.md\n@@ -1 +1 @@\n-a\n+b\n"
                "diff --git a/Start-FrostByte.bat b/Start-FrostByte.bat\n"
                "--- a/Start-FrostByte.bat\n+++ b/Start-FrostByte.bat\n@@ -1 +1 @@\n-x\n+y\n"
                "diff --git a/src/frostbyte/hook.py b/src/frostbyte/hook.py\n"
                "--- a/src/frostbyte/hook.py\n+++ b/src/frostbyte/hook.py\n@@ -1 +1 @@\n-old\n+new\n"
            )

            class _Proc:
                def __init__(self, stdout: str) -> None:
                    self.returncode = 0
                    self.stdout = stdout

            def _fake_run(cmd, **kwargs):
                if "rev-parse" in cmd:
                    return _Proc(str(root))
                if "status" in cmd:
                    return _Proc(" M MEMORY.md\n M Start-FrostByte.bat\n M src/frostbyte/hook.py")
                if "--stat" in cmd:
                    return _Proc(" 3 files changed")
                return _Proc(fake_diff)

            with patch.object(smart_router.subprocess, "run", side_effect=_fake_run):
                blk, files = smart_router.pack_git_diff_context(
                    cwd=root,
                    max_bytes=1200,
                    priority_files=["src/frostbyte/hook.py"],
                )
            self.assertEqual(files[0], "src/frostbyte/hook.py")
            self.assertIn("src/frostbyte/hook.py", blk)

            # 2) Explicit NEEDS_CONTEXT: file:start-end returns full range even > 3072 bytes
            big_py = root / "src" / "big.py"
            big_py.parent.mkdir(parents=True, exist_ok=True)
            lines = [f"def fn_{i}(): return '{'x' * 50}_{i}'\n" for i in range(1, 140)]
            big_py.write_text("".join(lines), encoding="utf-8")
            ctx_blk, added, _, used_h = smart_router.resolve_needs_context_with_helper(
                "NEEDS_CONTEXT: src/big.py:1-120",
                cwd=root,
                max_file_bytes=3072,
                max_total_bytes=8192,
            )
            self.assertFalse(used_h)
            self.assertEqual(added, ["src/big.py"])
            self.assertIn("def fn_115():", ctx_blk)

    def test_verified_test_status_and_anti_boilerplate_dedup(self) -> None:
        from frostbyte import dashboard, runner

        with tempfile.TemporaryDirectory() as tmp:
            collab_dir = Path(tmp) / "collab"
            sid = "conv-ver-test-1"
            collab_blackboard.update_blackboard(sid, {"goal_summary": "Verify pytest"}, base_dir=collab_dir)
            with patch.dict("os.environ", {"FROSTBYTE_COLLAB_DIR": str(collab_dir)}):
                runner._record_verified_test_evidence(
                    sid,
                    "python -m pytest -q",
                    0,
                    "409 passed, 1 warning in 30.0s\n",
                )
                board = collab_blackboard.load_blackboard(sid, base_dir=collab_dir)
            ts = board["last_test_summary"]
            self.assertEqual(ts["exit_code"], 0)
            self.assertTrue(ts["verified"])
            self.assertIn("409 passed", ts["summary"])

            rev_prompt = smart_router.build_post_fix_review_prompt(
                "diff --git a/a.py b/a.py",
                last_user_text="Fix bug",
                changed_files=["a.py"],
                test_summary="python -m pytest -q (exit_code=0, 409 passed)",
                test_verified=True,
            )
            self.assertIn("Verified Test Status:", rev_prompt)
            self.assertNotIn("exit status unverified", rev_prompt)

            # Mid-task prompt is concise
            mid_p = smart_router.build_mid_task_check_prompt("diff --git a/a.py b/a.py", changed_files=["a.py"], tools_turn_count=3)
            self.assertIn("[Mid-Task Check | turn=3]", mid_p)
            self.assertLess(len(mid_p), 300)

            # Identical prompt + diff_hash dedups within TTL
            dashboard._remember_collab_dispatch("ws_1", "post_fix_review", rev_prompt, "task-dup-1", diff_hash="dh-123")
            self.assertEqual(
                dashboard._dedup_collab_dispatch("ws_1", "post_fix_review", rev_prompt, diff_hash="dh-123"),
                "task-dup-1",
            )
            self.assertEqual(
                dashboard._dedup_collab_dispatch("ws_1", "post_fix_review", rev_prompt, diff_hash="dh-456"),
                "",
            )

    def test_subagent_and_coordination_tools_exempt_from_no_diff_circuit_breaker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = Config(data_dir=root / "data", guard_tool_loops=True, guard_max_no_diff_turns=4)
            sid = "conv-subagent-free-1"
            with patch.object(smart_router, "compute_git_diff_hash", return_value="hash-same"):
                # Subagent payload (even with run_command) is not capped by no_diff_tool_turns
                for i in range(6):
                    res = process_hook_payload(
                        {
                            "hookEventName": "PreToolUse",
                            "conversationId": sid,
                            "parentConversationId": "parent-1",
                            "cwd": str(root),
                            "toolCall": {"name": "run_command", "args": {"CommandLine": f"echo sub-{i}"}},
                        },
                        config=cfg,
                    )
                    self.assertEqual(res["decision"], "allow")

                # Coordination & targeted read-slice tools do not trip the no-diff circuit breaker
                sid2 = "conv-coord-free-2"
                for i in range(6):
                    res = process_hook_payload(
                        {
                            "hookEventName": "PreToolUse",
                            "conversationId": sid2,
                            "cwd": str(root),
                            "toolCall": {"name": "send_message", "args": {"Recipient": "a1", "Message": f"msg-{i}"}},
                        },
                        config=cfg,
                    )
                    self.assertEqual(res["decision"], "allow")

    def test_record_test_evidence_verified_flag_and_priority_diff_ordering(self) -> None:
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            collab_dir = tp / "collab"
            sid = "sess-evidence-prio-1"
            collab_blackboard.update_blackboard(sid, {"last_user_prompt": "verify fix"}, base_dir=collab_dir)

            failed = collab_blackboard.record_test_evidence(
                sid,
                command="python -m pytest -q",
                summary="1 failed",
                exit_code=1,
                base_dir=collab_dir,
            )
            self.assertIsNotNone(failed)
            self.assertEqual(failed["last_test_summary"]["exit_code"], 1)
            self.assertFalse(failed["last_test_summary"]["verified"])

            passed = collab_blackboard.record_test_evidence(
                sid,
                command="python -m pytest -q",
                summary="410 passed",
                exit_code=0,
                base_dir=collab_dir,
            )
            self.assertIsNotNone(passed)
            self.assertEqual(passed["last_test_summary"]["exit_code"], 0)
            self.assertTrue(passed["last_test_summary"]["verified"])

            repo = tp / "repo"
            repo.mkdir()
            subprocess.run(["git", "init"], cwd=str(repo), capture_output=True, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(repo), capture_output=True, check=True)
            (repo / "MEMORY.md").write_text("# Memory\ninitial\n", encoding="utf-8")
            (repo / "notes.md").write_text("# Notes\ninitial\n", encoding="utf-8")
            subprocess.run(["git", "add", "MEMORY.md", "notes.md"], cwd=str(repo), capture_output=True, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), capture_output=True, check=True)

            (repo / "MEMORY.md").write_text("# Memory\nupdated memory line\n", encoding="utf-8")
            (repo / "notes.md").write_text("# Notes\nupdated priority line\n", encoding="utf-8")

            diff_block, changed = smart_router.pack_git_diff_context(
                cwd=repo,
                priority_files=["notes.md"],
            )
            self.assertIn("diff --git a/notes.md b/notes.md", diff_block)
            self.assertIn("diff --git a/MEMORY.md b/MEMORY.md", diff_block)
            self.assertLess(
                diff_block.index("diff --git a/notes.md b/notes.md"),
                diff_block.index("diff --git a/MEMORY.md b/MEMORY.md"),
            )
            self.assertEqual(changed[0], "notes.md")

    def test_collab_diff_staged_surplus_budget_verified_status_and_stale_claim(self) -> None:
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            repo = tp / "repo"
            repo.mkdir()
            subprocess.run(["git", "init"], cwd=str(repo), capture_output=True, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(repo), capture_output=True, check=True)
            (repo / "dashboard.html").write_text("<div>v1</div>\n", encoding="utf-8")
            (repo / "MEMORY.md").write_text("# Mem\nv1\n", encoding="utf-8")
            (repo / "big.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(repo), capture_output=True, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), capture_output=True, check=True)

            # Stage dashboard.html and leave big.py + MEMORY.md unstaged; big.py has a larger diff while MEMORY.md is tiny
            (repo / "dashboard.html").write_text("<div>v2-staged</div>\n", encoding="utf-8")
            subprocess.run(["git", "add", "dashboard.html"], cwd=str(repo), capture_output=True, check=True)
            (repo / "MEMORY.md").write_text("# Mem\nv2\n", encoding="utf-8")
            (repo / "big.py").write_text("".join(f"line_{i} = {i}\n" for i in range(60)), encoding="utf-8")

            h = smart_router.compute_git_diff_hash(cwd=repo)
            self.assertTrue(bool(h))
            diff_blk, files = smart_router.pack_git_diff_context(cwd=repo, max_bytes=4500)
            self.assertIn("v2-staged", diff_blk)
            self.assertIn("big.py", files)
            self.assertIn("dashboard.html", files)
            # UI code files (.html) and .py rank before MEMORY.md
            self.assertLess(files.index("dashboard.html"), files.index("MEMORY.md"))
            self.assertLess(files.index("big.py"), files.index("MEMORY.md"))
            # Surplus allocation keeps full big.py lines instead of clipping to 4500//3
            self.assertIn("line_55 = 55", diff_blk)

            # Verified Test Status header does not hijack smart routing for security/concurrency review
            rev_prompt = smart_router.build_post_fix_review_prompt(
                "diff --git a/auth.py b/auth.py\n+verify_jwt(token)\n",
                last_user_text="fix race condition and auth bypass",
                changed_files=["auth.py"],
                test_summary="python -m pytest tests/test_auth.py (12 passed)",
                test_verified=True,
            )
            self.assertIn("Verified Test Status:", rev_prompt)
            m_alias, _ = smart_router.pick_smart_web_model(
                rev_prompt,
                preferred_model="smart",
                purpose="post_fix_review",
            )
            self.assertIn(m_alias, ("pro", "thinking"))

            # Stale pending post_fix_review (>300s) no longer deadlocks try_claim_post_fix_review
            collab_dir = tp / "collab"
            sid = "sess-stale-claim"
            collab_blackboard.update_blackboard(
                sid,
                {
                    "pending_web_task": {
                        "task_id": "t_old",
                        "purpose": "post_fix_review",
                        "status": "running",
                        "created_at": time.time() - 400.0,
                    }
                },
                base_dir=collab_dir,
            )
            claimed = collab_blackboard.try_claim_post_fix_review(
                sid,
                diff_hash="h-fresh",
                cooldown_sec=0.0,
                ignore_cooldown=True,
                base_dir=collab_dir,
            )
            self.assertTrue(claimed)

    def test_recent_turns_direct_main_ide_meta_preserve_and_finalize_exempt(self) -> None:
        from frostbyte.hook import classify_web_relay_intent

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            collab_dir = tp / "collab"
            repo = tp / "Super RTK"
            repo.mkdir()
            sid = "sess-recent-ctx"

            # 1) append_recent_turn sliding window capped at 6
            for i in range(8):
                collab_blackboard.append_recent_turn(
                    sid,
                    role="user",
                    text=f"turn {i} about web relay routing",
                    route="web_relay",
                    source="helper_llm",
                    base_dir=collab_dir,
                )
            b = collab_blackboard.load_blackboard(sid, base_dir=collab_dir)
            self.assertEqual(len(b["recent_turns"]), 6)
            self.assertIn("turn 7", b["recent_turns"][-1]["text"])
            collab_blackboard.update_blackboard(sid, {"primary_goal": "stabilize 3-tier helper routing"}, base_dir=collab_dir)
            b2 = collab_blackboard.load_blackboard(sid, base_dir=collab_dir)

            # 2) Direct Main IDE question bypasses web_relay in both classify_web_relay_intent & classify_prompt_hybrid
            r_mode, r_reason = classify_web_relay_intent("saya ingin tanya model main IDE, apa kendalamu?")
            self.assertEqual(r_mode, "skip")
            self.assertEqual(r_reason, "direct_main_ide")

            dec_direct = smart_router.classify_prompt_hybrid(
                "saya ingin tanya model main IDE, apa kendalamu?",
                policy="smart",
                workspace_cwd=repo,
                board=b2,
            )
            self.assertEqual(dec_direct["route"], "skip")
            self.assertEqual(dec_direct["reason"], "direct_main_ide")

            # 3) classify_prompt_hybrid feeds primary_goal + recent_turns into gate_prompt and keeps FrostByte repo context under meta_audit
            seen_prompts: list[str] = []

            def _fake_helper(prompt_text, **kwargs):
                seen_prompts.append(prompt_text)
                return {
                    "route": "hybrid_pack",
                    "reason": "frostbyte_meta_with_context",
                    "web_model": "fast",
                    "relay_topic": "helper_routing",
                    "mutates_or_executes": False,
                    "needs_project_overview": True,
                    "needs_local_context": True,
                    "needs_runtime_brief": True,
                    "needs_git_diff": False,
                    "meta_orchestrator_audit": True,
                    "target_hints": [],
                    "plan_prespin": False,
                    "requires_post_review": False,
                }

            with patch.object(smart_router, "call_helper_llm_json", side_effect=_fake_helper):
                dec_meta = smart_router.classify_prompt_hybrid(
                    "ada ide?",
                    policy="smart",
                    workspace_cwd=repo,
                    prev_goal="kenapa helper tidak tau arah?",
                    prev_route="web_relay",
                    board=b2,
                )
            self.assertTrue(seen_prompts)
            self.assertIn("primary_goal: stabilize 3-tier helper routing", seen_prompts[0])
            self.assertIn("recent_turns (oldest->newest):", seen_prompts[0])
            self.assertEqual(dec_meta["route"], "hybrid_pack")
            self.assertTrue(dec_meta["needs_project_overview"])
            self.assertTrue(dec_meta["needs_local_context"])

            # 4) Terminal Gate & Circuit Breaker do not block git commit/push/pytest/doctor
            cfg = Config(data_dir=tp, guard_tool_loops=True, guard_max_no_diff_turns=2)
            sid_tg = "conv-finalize-exempt"
            collab_blackboard.update_blackboard(
                sid_tg,
                {
                    "task_active": True,
                    "consensus": "approved",
                    "approved_diff_hash": "hash-approved",
                    "goal_summary": "audit dan verifikasi ulang setelah restart",
                    "workspace_cwd": str(repo),
                },
                base_dir=collab_dir,
            )
            with (
                patch.dict("os.environ", {"FROSTBYTE_COLLAB_DIR": str(collab_dir)}),
                patch.object(smart_router, "compute_git_diff_hash", return_value="hash-approved"),
            ):
                for cmd in ("python -m pytest -q", "python -m frostbyte.cli doctor", "git commit -m 'fix'", "git push origin HEAD:main"):
                    res = process_hook_payload(
                        {
                            "hookEventName": "PreToolUse",
                            "conversationId": sid_tg,
                            "cwd": str(repo),
                            "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                        },
                        config=cfg,
                    )
                    self.assertEqual(res["decision"], "allow", msg=f"Unexpected deny for {cmd}: {res}")

    def test_no_nested_slice_rearchiving_error_excerpt_bridge_and_status_wait_default(self) -> None:
        from frostbyte import mcp_server, runner
        from frostbyte.context_store import ContextStore, externalize_large_function_responses
        from frostbyte.tail_condenser import archive_frozen_tool_args

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            store = ContextStore(tp / "ctx.db")

            # 1) call_mcp_tool(fb_read_slices) is never re-archived by ContextStore or archive_frozen_tool_args;
            #    targeted read_file <= 4096 chars stays inline in archive_frozen_tool_args
            slice_payload = "x" * 20000
            read_payload = "y" * 2500
            msgs = [
                {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {
                                "id": "fc_slice_1",
                                "name": "call_mcp_tool",
                                "args": {"ServerName": "frostbyte", "ToolName": "fb_read_slices", "Arguments": {}},
                            }
                        }
                    ],
                },
                {
                    "role": "user",
                    "parts": [{"functionResponse": {"id": "fc_slice_1", "name": "call_mcp_tool", "response": {"output": slice_payload}}}],
                },
                {"role": "model", "parts": [{"functionCall": {"id": "fc_read_1", "name": "read_file", "args": {"Path": "a.py"}}}]},
                {"role": "user", "parts": [{"functionResponse": {"id": "fc_read_1", "name": "read_file", "response": {"output": read_payload}}}]},
                {"role": "user", "parts": [{"text": "latest"}]},
            ]
            ext = externalize_large_function_responses(msgs, store, min_bytes=4096, preserve_latest=True)
            self.assertEqual(ext["externalized"], 0)
            out_msgs, v_cnt, _ = archive_frozen_tool_args(msgs, context_store=store, min_chars=1500, keep_tail_msgs=1, total_messages=len(msgs))
            self.assertEqual(v_cnt, 0)
            self.assertEqual(out_msgs[1]["parts"][0]["functionResponse"]["response"]["output"], slice_payload)
            self.assertEqual(out_msgs[3]["parts"][0]["functionResponse"]["response"]["output"], read_payload)

            # 2) Error excerpt bridge: failing test captures excerpt -> scrubbed in consult/review prompts -> cleared on pass
            collab_dir = tp / "collab"
            sid = "sess-err-bridge"
            collab_blackboard.update_blackboard(sid, {"goal_summary": "fix failing auth"}, base_dir=collab_dir)
            raw_fail = "test_auth.py:42\nFAILED test_auth - AssertionError: 401 != 200\ntoken=sk-proj-secret1234567890abcdef"
            excerpt = runner._extract_error_excerpt(1, raw_fail)
            self.assertIn("AssertionError", excerpt)
            b_fail = collab_blackboard.record_test_evidence(
                sid,
                command="python -m pytest -q",
                summary="exit_code=1, 1 failed",
                exit_code=1,
                error_excerpt=excerpt,
                base_dir=collab_dir,
            )
            self.assertIn("AssertionError", b_fail["last_error_excerpt"])

            consult_p = smart_router.build_stuck_consult_prompt(
                stuck_reason="tool_error_streak",
                recent_usage=[],
                last_user_text="fix auth",
                error_excerpt=b_fail["last_error_excerpt"],
            )
            self.assertIn("AssertionError", consult_p)
            self.assertNotIn("sk-proj-secret1234567890abcdef", consult_p)

            rev_p = smart_router.build_post_fix_review_prompt(
                "diff --git a/a.py b/a.py\n+x=1\n",
                test_summary="python -m pytest -q (exit_code=1, 1 failed)",
                test_verified=False,
                error_excerpt=b_fail["last_error_excerpt"],
            )
            self.assertIn("Latest Error Excerpt:", rev_p)
            self.assertNotIn("sk-proj-secret1234567890abcdef", rev_p)

            b_pass = collab_blackboard.record_test_evidence(
                sid,
                command="python -m pytest -q",
                summary="exit_code=0, 12 passed",
                exit_code=0,
                base_dir=collab_dir,
            )
            self.assertEqual(b_pass["last_error_excerpt"], "")

            # 3) fb_web_status defaults wait_seconds=25.0 when task_id is specified
            cfg = Config(data_dir=tp)
            with (
                patch.object(web_relay_store, "load_task", return_value={"task_id": "t_wait", "status": "completed", "collab_managed": True}),
                patch.object(web_relay_client, "wait_for_task", return_value={"task_id": "t_wait", "status": "completed", "display_text": "ok"}) as m_wait,
            ):
                resp = mcp_server.handle_mcp_request(
                    {"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {"name": "fb_web_status", "arguments": {"task_id": "t_wait"}}},
                    cfg,
                )
            self.assertEqual(json.loads(resp["result"]["content"][0]["text"])["status"], "completed")
            m_wait.assert_called_once_with("t_wait", wait_seconds=25.0)

    def test_tri_role_roundtable_bare_symbol_outline_and_orphan_reap(self) -> None:
        from frostbyte.hook import pre_invocation_main

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            repo = tp / "repo"
            repo.mkdir()
            sample_py = repo / "sample_mod.py"
            sample_py.write_text(
                "# header\n" + "\n".join(f"IMPORT_{i} = {i}" for i in range(40)) + "\n\ndef target_worker():\n    return 42\n",
                encoding="utf-8",
            )

            # 1) Bare file slice truncated at max_bytes prepends compact AST Symbols outline
            ctx_txt, included, _ = smart_router.pack_local_context(
                "cek sample_mod.py",
                ["sample_mod.py"],
                cwd=repo,
                max_files=1,
                max_file_bytes=260,
                max_total_bytes=600,
            )
            self.assertEqual(included, ["sample_mod.py"])
            self.assertIn("Symbols: target_worker@L", ctx_txt)

            # 2) Helper LLM receives last_error_excerpt and handles addressed_to_all_three + helper_note;
            #    deterministic fallback also catches "kalian bertiga" when helper times out
            board = {
                "primary_goal": "audit kolaborasi 3 engineer",
                "recent_turns": [{"role": "user", "route": "web_relay", "text": "cek kendala"}],
                "last_error_excerpt": "AssertionError: status 500 != 200",
            }
            seen_gate: list[str] = []

            def _fake_all_three(prompt_text, **kwargs):
                seen_gate.append(prompt_text)
                return {
                    "route": "web_relay",
                    "mutates_or_executes": False,
                    "addressed_to_all_three": True,
                    "helper_note": "Helper siap menyertakan recent_turns dan error excerpt ke konteks tim.",
                    "web_model": "fast",
                    "reason": "all_three_roundtable",
                }

            with patch.object(smart_router, "call_helper_llm_json", side_effect=_fake_all_three):
                dec_llm = smart_router.classify_prompt_hybrid(
                    "bagaimana pendapat kalian semua?",
                    policy="smart",
                    workspace_cwd=repo,
                    board=board,
                )
            self.assertTrue(seen_gate)
            self.assertIn("last_error_excerpt: AssertionError: status 500 != 200", seen_gate[0])
            self.assertTrue(dec_llm["addressed_to_all_three"])
            self.assertIn("recent_turns", dec_llm["helper_note"])

            with patch.object(smart_router, "call_helper_llm_json", return_value=None):
                dec_fb = smart_router.classify_prompt_hybrid(
                    "apa pendapat kalian bertiga soal arsitektur ini?",
                    policy="smart",
                    workspace_cwd=repo,
                    board=board,
                )
            self.assertEqual(dec_fb["route"], "web_relay")
            self.assertTrue(dec_fb["addressed_to_all_three"])

            # 3) pre_invocation_main emits Tri-Role Roundtable banner (does not silence Main IDE Model)
            import io

            rdir = tp / "wr"
            mdir = tp / "mitm"
            cdir = tp / "collab"
            rdir.mkdir()
            mdir.mkdir()
            cdir.mkdir()
            web_relay_store.save_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart", "auto_route_model": "fast"},
                base_dir=rdir,
            )
            fake_payload = {
                "conversationId": "conv-tri-role",
                "cwd": str(repo),
                "prompt": "apa pendapat kalian bertiga tentang ini?",
            }
            stdin_buf = io.StringIO(json.dumps(fake_payload))
            stdout_buf = io.StringIO()
            seen_dispatch: list[dict] = []

            def _fake_dispatch(payload, **_kw):
                seen_dispatch.append(dict(payload))
                return {"task_id": "task_tri123", "status": "completed", "text": "Pendapat Web Relay", "model_display": "fast"}

            with (
                patch.dict(
                    "os.environ",
                    {
                        "FROSTBYTE_DATA_DIR": str(tp / "data"),
                        "FROSTBYTE_WEB_RELAY_DIR": str(rdir),
                        "FROSTBYTE_MITM_DIR": str(mdir),
                        "FROSTBYTE_COLLAB_DIR": str(cdir),
                        "PYTEST_CURRENT_TEST": "",
                    },
                ),
                patch.object(smart_router, "classify_prompt_hybrid", return_value=dec_llm),
                patch(
                    "frostbyte.hook._try_dashboard_collab_dispatch",
                    side_effect=_fake_dispatch,
                ),
                patch("sys.stdin", stdin_buf),
                patch("sys.stdout", stdout_buf),
            ):
                rc = pre_invocation_main()
            self.assertEqual(rc, 0)
            out_json = json.loads(stdout_buf.getvalue())
            inj = out_json["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Tri-Role Roundtable", inj)
            self.assertIn("[1. Helper - gemini-3.5-flash-lite]", inj)
            self.assertIn("[2. Senior Reviewer - Web Relay", inj)
            self.assertIn("[3. Main IDE Executor]", inj)
            self.assertNotIn("Do NOT answer this prompt directly", inj)
            self.assertTrue(seen_dispatch)
            self.assertIn("Tri-Role Roundtable - Independent Voice Separation", seen_dispatch[0]["prompt"])
            self.assertIn("Do NOT write `[1. Helper]` or `[3. Main IDE Executor]`", seen_dispatch[0]["prompt"])
            self.assertIn("Helper's opening take:", seen_dispatch[0]["prompt"])

            # 4) reap_orphaned_running_tasks marks zombie running tasks as failed while keeping completed ones
            t_run = web_relay_store.create_task(prompt="p1", base_dir=rdir)
            t_done = web_relay_store.create_task(prompt="p2", base_dir=rdir)
            web_relay_store.update_task(t_done["task_id"], {"status": "completed"}, base_dir=rdir)
            reaped = web_relay_store.reap_orphaned_running_tasks(max_age_seconds=0.0, base_dir=rdir)
            self.assertEqual(reaped, 1)
            reaped_rec = web_relay_store.load_task(t_run["task_id"], base_dir=rdir)
            self.assertEqual(reaped_rec["status"], "failed")
            self.assertIsInstance(reaped_rec["updated_at"], str)
            self.assertIn("T", reaped_rec["updated_at"])
            self.assertTrue(reaped_rec.get("errors"))
            self.assertEqual(web_relay_store.load_task(t_done["task_id"], base_dir=rdir)["status"], "completed")

    def test_mediator_persists_helper_and_reviewer_summaries_and_injects_on_tools(self) -> None:
        import io
        from frostbyte import collab_blackboard, smart_router, web_relay_store
        from frostbyte.hook import pre_invocation_main

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            repo = tp / "repo"
            repo.mkdir()
            (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
            rdir = tp / "wr"
            mdir = tp / "mitm"
            cdir = tp / "collab"
            rdir.mkdir()
            mdir.mkdir()
            cdir.mkdir()
            web_relay_store.save_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart", "auto_route_model": "fast"},
                base_dir=rdir,
            )

            dec_tools = {
                "route": "tools",
                "reason": "fix_requested",
                "web_model": "fast",
                "effort": "low",
                "relay_topic": "mediator",
                "needs_project_overview": False,
                "needs_local_context": False,
                "needs_runtime_brief": False,
                "needs_git_diff": False,
                "meta_orchestrator_audit": False,
                "target_hints": [],
                "router_source": "helper_llm",
                "router_model": "gemini-3.5-flash-lite",
                "helper_error": "",
                "router_ms": 12,
                "plan_prespin": False,
                "requires_post_review": False,
                "addressed_to_all_three": False,
                "helper_note": "Helper siap menengahi konflik dan merangkum posisi tim.",
                "quota_low": False,
            }
            stdin_buf = io.StringIO(json.dumps({"conversationId": "conv-med-tools", "cwd": str(repo), "prompt": "kerjakan fix ini"}))
            stdout_buf = io.StringIO()
            with (
                patch.dict(
                    "os.environ",
                    {
                        "FROSTBYTE_DATA_DIR": str(tp / "data"),
                        "FROSTBYTE_WEB_RELAY_DIR": str(rdir),
                        "FROSTBYTE_MITM_DIR": str(mdir),
                        "FROSTBYTE_COLLAB_DIR": str(cdir),
                        "PYTEST_CURRENT_TEST": "",
                    },
                ),
                patch.object(smart_router, "classify_prompt_hybrid", return_value=dec_tools),
                patch("sys.stdin", stdin_buf),
                patch("sys.stdout", stdout_buf),
            ):
                rc = pre_invocation_main()
            self.assertEqual(rc, 0)
            inj = json.loads(stdout_buf.getvalue())["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Helper (`gemini-3.5-flash-lite`)", inj)
            self.assertIn("Helper siap menengahi konflik", inj)
            board = collab_blackboard.load_blackboard("conv-med-tools", base_dir=cdir)
            self.assertEqual(board["helper_summary"], "Helper siap menengahi konflik dan merangkum posisi tim.")

            dec_wr = dict(dec_tools, route="web_relay")
            stdin_buf2 = io.StringIO(json.dumps({"conversationId": "conv-med-wr", "cwd": str(repo), "prompt": "jelaskan status"}))
            stdout_buf2 = io.StringIO()
            with (
                patch.dict(
                    "os.environ",
                    {
                        "FROSTBYTE_DATA_DIR": str(tp / "data"),
                        "FROSTBYTE_WEB_RELAY_DIR": str(rdir),
                        "FROSTBYTE_MITM_DIR": str(mdir),
                        "FROSTBYTE_COLLAB_DIR": str(cdir),
                        "PYTEST_CURRENT_TEST": "",
                    },
                ),
                patch.object(smart_router, "classify_prompt_hybrid", return_value=dec_wr),
                patch(
                    "frostbyte.hook._try_dashboard_collab_dispatch",
                    return_value={"task_id": "t_rev1", "status": "completed", "text": "Ringkasan Web Relay.", "model_display": "fast"},
                ),
                patch("sys.stdin", stdin_buf2),
                patch("sys.stdout", stdout_buf2),
            ):
                rc2 = pre_invocation_main()
            self.assertEqual(rc2, 0)
            board2 = collab_blackboard.load_blackboard("conv-med-wr", base_dir=cdir)
            self.assertEqual(board2["helper_summary"], "Helper siap menengahi konflik dan merangkum posisi tim.")
            self.assertEqual(board2["reviewer_summary"], "Ringkasan Web Relay.")
            inj2 = json.loads(stdout_buf2.getvalue())["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Penengah (gemini-3.5-flash-lite):", inj2)

            # helper_direct semantic route delivers Helper's direct reply without Web Relay dispatch
            dec_hd_raw = {
                "route": "helper_direct",
                "mutates_or_executes": False,
                "web_model": "fast",
                "reason": "addressed_to_helper",
                "helper_note": "Saya mengatur routing tim secara dinamis berdasarkan konteks dan state blackboard.",
            }
            with patch.object(smart_router, "call_helper_llm_json", return_value=dec_hd_raw):
                dec_hd = smart_router.classify_prompt_hybrid(
                    "bagaimana kamu mengatur tim?",
                    policy="smart",
                    workspace_cwd=repo,
                    board={},
                )
            self.assertEqual(dec_hd["route"], "helper_direct")
            self.assertIn("routing tim secara dinamis", dec_hd["helper_note"])
            stdin_hd = io.StringIO(json.dumps({"conversationId": "conv-hd", "cwd": str(repo), "prompt": "bagaimana kamu mengatur tim?"}))
            stdout_hd = io.StringIO()
            with (
                patch.dict(
                    "os.environ",
                    {
                        "FROSTBYTE_DATA_DIR": str(tp / "data"),
                        "FROSTBYTE_WEB_RELAY_DIR": str(rdir),
                        "FROSTBYTE_MITM_DIR": str(mdir),
                        "FROSTBYTE_COLLAB_DIR": str(cdir),
                    },
                ),
                patch.object(smart_router, "classify_prompt_hybrid", return_value=dec_hd),
                patch("frostbyte.hook._try_dashboard_collab_dispatch") as mock_disp,
                patch("sys.stdin", stdin_hd),
                patch("sys.stdout", stdout_hd),
            ):
                rc_hd = pre_invocation_main()
            self.assertEqual(rc_hd, 0)
            mock_disp.assert_not_called()
            inj_hd = json.loads(stdout_hd.getvalue())["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("mode=helper_direct", inj_hd)
            self.assertIn("[Helper · gemini-3.5-flash-lite]", inj_hd)
            self.assertIn("routing tim secara dinamis", inj_hd)

    def test_tri_engineer_consensus_requires_all_three_signoffs(self) -> None:
        from frostbyte import collab_blackboard, smart_router, web_relay_store

        self.assertEqual(
            collab_blackboard.compute_tri_consensus(
                {"executor_verified": True, "reviewer_signoff": "approved", "helper_signoff": "approved"}
            ),
            "approved",
        )
        self.assertEqual(
            collab_blackboard.compute_tri_consensus(
                {"executor_verified": True, "reviewer_signoff": "approved", "helper_signoff": "objected"}
            ),
            "disputed",
        )
        self.assertEqual(
            collab_blackboard.compute_tri_consensus(
                {"executor_verified": False, "reviewer_signoff": "approved", "helper_signoff": "pending"}
            ),
            "pending",
        )
        self.assertEqual(
            collab_blackboard.compute_tri_consensus(
                {"executor_verified": True, "reviewer_signoff": "rejected", "helper_signoff": "pending"}
            ),
            "rejected",
        )

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            rdir = tp / "wr"
            cdir = tp / "collab"
            rdir.mkdir()
            cdir.mkdir()

            # 1) Edited session without passing test blocks LGTM approval
            sess_notest = "sess-tri-notest"
            collab_blackboard.update_blackboard(
                sess_notest,
                {"primary_goal": "fix bug A", "requires_post_review": True, "executor_verified": False},
                base_dir=cdir,
            )
            t1 = web_relay_store.create_task(prompt="rev1", relay_id=f"{sess_notest}__collab", base_dir=rdir)
            web_relay_store.update_task(
                t1["task_id"],
                {"status": "completed", "display_text": "LGTM: looks fine.", "text": "LGTM: looks fine."},
                base_dir=rdir,
            )
            smart_router.run_collab_job(
                {
                    "session_key": sess_notest,
                    "purpose": "post_fix_review",
                    "prompt": "diff1",
                    "diff_hash": "h_notest",
                    "relay_id": f"{sess_notest}__collab",
                    "task_id": t1["task_id"],
                    "max_hops": 1,
                    "collab_dir": str(cdir),
                    "relay_dir": str(rdir),
                }
            )
            b1 = collab_blackboard.load_blackboard(sess_notest, base_dir=cdir)
            self.assertNotEqual(b1["consensus"], "approved")
            self.assertEqual(b1["approved_diff_hash"], "")
            self.assertIn("Executor ❌", b1["advisory_notes"][-1]["text"])

            # 2) Test passes, Reviewer LGTM, but Helper objects -> disputed
            sess_obj = "sess-tri-obj"
            collab_blackboard.update_blackboard(
                sess_obj,
                {"primary_goal": "fix bug A and B", "requires_post_review": True},
                base_dir=cdir,
            )
            collab_blackboard.record_test_evidence(
                sess_obj, command="pytest -q", exit_code=0, summary="10 passed", base_dir=cdir
            )
            t2 = web_relay_store.create_task(prompt="rev2", relay_id=f"{sess_obj}__collab", base_dir=rdir)
            web_relay_store.update_task(
                t2["task_id"],
                {"status": "completed", "display_text": "LGTM: bug A fixed.", "text": "LGTM: bug A fixed."},
                base_dir=rdir,
            )
            with patch.object(
                smart_router,
                "call_helper_llm_json",
                return_value={"signoff": "objected", "note": "Bug B from primary_goal is not covered."},
            ):
                smart_router.run_collab_job(
                    {
                        "session_key": sess_obj,
                        "purpose": "post_fix_review",
                        "prompt": "diff2",
                        "diff_hash": "h_obj",
                        "relay_id": f"{sess_obj}__collab",
                        "task_id": t2["task_id"],
                        "max_hops": 1,
                        "collab_dir": str(cdir),
                        "relay_dir": str(rdir),
                    }
                )
            b2 = collab_blackboard.load_blackboard(sess_obj, base_dir=cdir)
            self.assertEqual(b2["consensus"], "disputed")
            self.assertEqual(b2["helper_signoff"], "objected")
            self.assertEqual(b2["approved_diff_hash"], "")
            self.assertIn("Helper ❌", b2["advisory_notes"][-1]["text"])

            # 3) All 3 agree -> approved
            t3 = web_relay_store.create_task(prompt="rev3", relay_id=f"{sess_obj}__collab", base_dir=rdir)
            web_relay_store.update_task(
                t3["task_id"],
                {"status": "completed", "display_text": "LGTM: both A and B verified.", "text": "LGTM: both A and B verified."},
                base_dir=rdir,
            )
            with patch.object(
                smart_router,
                "call_helper_llm_json",
                return_value={"signoff": "approved", "note": "Both A and B match primary_goal and pytest."},
            ):
                smart_router.run_collab_job(
                    {
                        "session_key": sess_obj,
                        "purpose": "post_fix_review",
                        "prompt": "diff3",
                        "diff_hash": "h_ok",
                        "relay_id": f"{sess_obj}__collab",
                        "task_id": t3["task_id"],
                        "max_hops": 1,
                        "collab_dir": str(cdir),
                        "relay_dir": str(rdir),
                    }
                )
            b3 = collab_blackboard.load_blackboard(sess_obj, base_dir=cdir)
            self.assertEqual(b3["consensus"], "approved")
            self.assertEqual(b3["reviewer_signoff"], "approved")
            self.assertEqual(b3["helper_signoff"], "approved")
            self.assertTrue(b3["executor_verified"])
            self.assertEqual(b3["approved_diff_hash"], "h_ok")
            self.assertIn("[Konsensus Tim: Executor ✅ | Reviewer ✅ | Helper ✅]", b3["advisory_notes"][-1]["text"])

            # 4) handle_post_invocation blocks stop on disputed and allows clean stop on approved
            import os
            from frostbyte import hook
            from frostbyte.config import Config

            cfg = Config(data_dir=tp / "data")
            with patch.dict(
                os.environ,
                {"FROSTBYTE_COLLAB_DIR": str(cdir), "FROSTBYTE_WEB_RELAY_DIR": str(rdir)},
            ):
                collab_blackboard.update_blackboard(
                    sess_obj, {"last_route": "tools", "requires_post_review": True, "consensus": "disputed"}, base_dir=cdir
                )
                out_disp = hook.handle_post_invocation(
                    {"conversationId": sess_obj, "modelResponse": {"parts": [{"text": "Sudah selesai memperbaiki semua."}]}},
                    config=cfg,
                )
                self.assertEqual(out_disp.get("terminationBehavior"), "force_continue")
                self.assertIn("DISPUTED", out_disp["injectSteps"][0]["userMessage"]["items"][0]["text"])

                collab_blackboard.update_blackboard(
                    sess_obj, {"last_route": "tools", "requires_post_review": True, "consensus": "approved"}, base_dir=cdir
                )
                out_done = hook.handle_post_invocation(
                    {
                        "conversationId": sess_obj,
                        "modelResponse": {"parts": [{"text": "Semua tes lulus. [Konsensus Tim: Executor ✅ | Reviewer ✅ | Helper ✅]"}]},
                    },
                    config=cfg,
                )
                self.assertEqual(out_done, {})

    def test_format_consensus_badge(self) -> None:
        from frostbyte import collab_blackboard

        self.assertEqual(
            collab_blackboard.format_consensus_badge(None),
            "[Consensus: none | Executor=unverified | Reviewer=pending | Helper=pending]",
        )
        self.assertEqual(
            collab_blackboard.format_consensus_badge({}),
            "[Consensus: none | Executor=unverified | Reviewer=pending | Helper=pending]",
        )
        self.assertEqual(
            collab_blackboard.format_consensus_badge(
                {"executor_verified": True, "reviewer_signoff": "PENDING", "helper_signoff": "pending"}
            ),
            "[Consensus: pending | Executor=verified | Reviewer=pending | Helper=pending]",
        )
        self.assertEqual(
            collab_blackboard.format_consensus_badge(
                {"executor_verified": True, "reviewer_signoff": "APPROVED", "helper_signoff": "objected"}
            ),
            "[Consensus: disputed | Executor=verified | Reviewer=approved | Helper=objected]",
        )
        self.assertEqual(
            collab_blackboard.format_consensus_badge(
                {"executor_verified": True, "reviewer_signoff": "rejected", "helper_signoff": "pending"}
            ),
            "[Consensus: rejected | Executor=verified | Reviewer=rejected | Helper=pending]",
        )
        self.assertEqual(
            collab_blackboard.format_consensus_badge(
                {"executor_verified": True, "reviewer_signoff": "approved", "helper_signoff": "approved"}
            ),
            "[Consensus: approved | Executor=verified | Reviewer=approved | Helper=approved]",
        )

    def test_helper_finish_gate_blocks_or_approves_stop(self) -> None:
        import os
        from frostbyte import collab_blackboard, hook, smart_router
        from frostbyte.config import Config

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cdir = tp / "collab"
            rdir = tp / "wr"
            mdir = tp / "mitm"
            cdir.mkdir()
            rdir.mkdir()
            mdir.mkdir()
            cfg = Config(data_dir=tp / "data")
            sid = "sess-fg-1"

            # 1) No test verification yet -> Helper Finish Gate blocks STOP with force_continue
            collab_blackboard.update_blackboard(
                sid,
                {
                    "primary_goal": "fix bug and verify",
                    "last_route": "tools",
                    "requires_post_review": True,
                    "consensus": "pending",
                    "executor_verified": False,
                    "helper_signoff": "pending",
                },
                base_dir=cdir,
            )
            with patch.dict(
                os.environ,
                {
                    "FROSTBYTE_COLLAB_DIR": str(cdir),
                    "FROSTBYTE_WEB_RELAY_DIR": str(rdir),
                    "FROSTBYTE_MITM_DIR": str(mdir),
                },
            ):
                out_blk = hook.handle_post_invocation(
                    {"conversationId": sid, "modelResponse": {"parts": [{"text": "Sudah selesai."}]}},
                    config=cfg,
                )
            self.assertEqual(out_blk.get("terminationBehavior"), "force_continue")
            self.assertIn("Helper Finish Gate | BLOCKED", out_blk["injectSteps"][0]["userMessage"]["items"][0]["text"])
            b_blk = collab_blackboard.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(b_blk["helper_signoff"], "objected")

            # 2) Even after tests pass, if Helper LLM objects -> still blocks STOP and sets disputed
            collab_blackboard.record_test_evidence(sid, command="pytest -q", exit_code=0, summary="5 passed", base_dir=cdir)
            collab_blackboard.update_blackboard(
                sid,
                {"reviewer_signoff": "approved", "helper_signoff": "pending", "consensus": "pending"},
                base_dir=cdir,
            )
            with (
                patch.dict(
                    os.environ,
                    {
                        "FROSTBYTE_COLLAB_DIR": str(cdir),
                        "FROSTBYTE_WEB_RELAY_DIR": str(rdir),
                        "FROSTBYTE_MITM_DIR": str(mdir),
                    },
                ),
                patch.object(
                    smart_router,
                    "call_helper_llm_json",
                    return_value={"signoff": "objected", "note": "Missing edge-case verification."},
                ),
            ):
                out_obj = hook.handle_post_invocation(
                    {"conversationId": sid, "modelResponse": {"parts": [{"text": "Selesai."}]}},
                    config=cfg,
                )
            self.assertEqual(out_obj.get("terminationBehavior"), "force_continue")
            b_obj = collab_blackboard.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(b_obj["consensus"], "disputed")

            # 3) Helper LLM approves -> allows STOP and sets consensus=approved
            collab_blackboard.update_blackboard(
                sid,
                {"reviewer_signoff": "approved", "helper_signoff": "pending", "consensus": "pending"},
                base_dir=cdir,
            )
            with (
                patch.dict(
                    os.environ,
                    {
                        "FROSTBYTE_COLLAB_DIR": str(cdir),
                        "FROSTBYTE_WEB_RELAY_DIR": str(rdir),
                        "FROSTBYTE_MITM_DIR": str(mdir),
                    },
                ),
                patch.object(
                    smart_router,
                    "call_helper_llm_json",
                    return_value={"signoff": "approved", "note": "Tests and reviewer LGTM verified."},
                ),
            ):
                out_ok = hook.handle_post_invocation(
                    {"conversationId": sid, "modelResponse": {"parts": [{"text": "Selesai dan terverifikasi."}]}},
                    config=cfg,
                )
            self.assertEqual(out_ok, {})
            b_ok = collab_blackboard.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(b_ok["helper_signoff"], "approved")
            self.assertEqual(b_ok["consensus"], "approved")

    def test_collab_write_lock_and_git_commit_consensus_gate(self) -> None:
        import os
        from frostbyte import collab_blackboard, hook
        from frostbyte.config import Config

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cdir = tp / "collab"
            rdir = tp / "wr"
            cdir.mkdir()
            rdir.mkdir()
            cfg = Config(data_dir=tp / "data")
            sid = "sess-lock-1"

            # 1) Block file mutations while Web Relay task (plan/hybrid_pack) is still running / awaiting NEEDS_CONTEXT
            collab_blackboard.update_blackboard(
                sid,
                {
                    "last_route": "hybrid_pack",
                    "escalation_flag": False,
                    "pending_web_task": {
                        "task_id": "task_wait_ctx",
                        "purpose": "hybrid_pack",
                        "status": "running",
                        "created_at": time.time(),
                    },
                },
                base_dir=cdir,
            )
            with patch.dict(
                os.environ,
                {"FROSTBYTE_COLLAB_DIR": str(cdir), "FROSTBYTE_WEB_RELAY_DIR": str(rdir)},
            ):
                d_edit = hook.process_hook_payload(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": sid,
                        "toolCall": {"name": "edit_file", "args": {"Path": str(tp / "a.py"), "Target": "x", "Replacement": "y"}},
                    },
                    config=cfg,
                )
                self.assertEqual(d_edit["decision"], "deny")
                self.assertIn("pre-execution gate is closed", d_edit["reason"])

                d_mcp = hook.process_hook_payload(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": sid,
                        "toolCall": {
                            "name": "call_mcp_tool",
                            "args": {"ServerName": "frostbyte", "ToolName": "fb_apply_edits", "Arguments": {"edits": [{"path": "a.py", "target": "x", "replacement": "y"}]}},
                        },
                    },
                    config=cfg,
                )
                self.assertEqual(d_mcp["decision"], "deny")

                # 2) Once completed / handed over to tools, edit is allowed; git commit stays blocked until 3-way consensus=approved
                collab_blackboard.update_blackboard(
                    sid,
                    {
                        "last_route": "tools",
                        "requires_post_review": True,
                        "executor_verified": True,
                        "reviewer_signoff": "pending",
                        "helper_signoff": "pending",
                        "consensus": "pending",
                        "pending_web_task": {"task_id": "task_wait_ctx", "purpose": "hybrid_pack", "status": "completed"},
                    },
                    base_dir=cdir,
                )
                d_edit_ok = hook.process_hook_payload(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": sid,
                        "toolCall": {"name": "edit_file", "args": {"Path": str(tp / "a.py"), "Target": "x", "Replacement": "y"}},
                    },
                    config=cfg,
                )
                self.assertEqual(d_edit_ok["decision"], "allow")

                d_commit_blk = hook.process_hook_payload(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": sid,
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m test"}},
                    },
                    config=cfg,
                )
                self.assertEqual(d_commit_blk["decision"], "deny")
                self.assertIn("Blocked git commit", d_commit_blk["reason"])

                # 3) Consensus alone is not "done": commit needs the external verifier first.
                collab_blackboard.set_consensus_state(
                    sid,
                    consensus="approved",
                    executor_verified=True,
                    reviewer_signoff="approved",
                    helper_signoff="approved",
                    base_dir=cdir,
                )
                d_commit_no_accept = hook.process_hook_payload(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": sid,
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m test2"}},
                    },
                    config=cfg,
                )
                self.assertEqual(d_commit_no_accept["decision"], "deny")
                self.assertIn("frostbyte.cli accept", d_commit_no_accept["reason"])

                collab_blackboard.update_blackboard(
                    sid,
                    {"accepted_at": "2026-12-19T00:00:00Z", "accept_report": {"accepted": True}},
                    base_dir=cdir,
                )
                d_commit_ok = hook.process_hook_payload(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": sid,
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m test2-accepted"}},
                    },
                    config=cfg,
                )
                self.assertEqual(d_commit_ok["decision"], "allow")

                # 4) Audit gap fixes: purpose='needs_context' write lock, modified_files git commit lock without requires_post_review, and non-tools modified_files post-invocation gate
                sid_aud = "sess-aud-lock"
                collab_blackboard.update_blackboard(
                    sid_aud,
                    {
                        "last_route": "web_relay",
                        "escalation_flag": False,
                        "pending_web_task": {
                            "task_id": "task_ctx_aud",
                            "purpose": "needs_context",
                            "status": "running",
                            "created_at": time.time(),
                        },
                    },
                    base_dir=cdir,
                )
                d_nc_edit = hook.process_hook_payload(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": sid_aud,
                        "toolCall": {"name": "edit_file", "args": {"Path": str(tp / "b.py"), "Target": "x", "Replacement": "y"}},
                    },
                    config=cfg,
                )
                self.assertEqual(d_nc_edit["decision"], "deny")

                collab_blackboard.update_blackboard(
                    sid_aud,
                    {
                        "last_route": "web_relay",
                        "requires_post_review": False,
                        "modified_files": ["src/frostbyte/hook.py"],
                        "consensus": "pending",
                        "pending_web_task": {},
                    },
                    base_dir=cdir,
                )
                d_mf_commit = hook.process_hook_payload(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": sid_aud,
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m audit"}},
                    },
                    config=cfg,
                )
                self.assertEqual(d_mf_commit["decision"], "deny")

                collab_blackboard.update_blackboard(
                    sid_aud,
                    {"requires_post_review": True, "executor_verified": False},
                    base_dir=cdir,
                )
                out_aud_post = hook.handle_post_invocation(
                    {"conversationId": sid_aud, "modelResponse": {"parts": [{"text": "Selesai."}]}},
                    config=cfg,
                )
                self.assertEqual(out_aud_post.get("terminationBehavior"), "force_continue")
                self.assertIn("[Consensus:", out_aud_post["injectSteps"][0]["userMessage"]["items"][0]["text"])

    def test_audit_fixes_escalation_reset_edit_invalidates_test_short_circuit_and_audit_exempt(self) -> None:
        import asyncio
        import os
        from frostbyte import collab_blackboard, hook, smart_router, web_relay_store
        from frostbyte.config import Config
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cdir = tp / "collab"
            rdir = tp / "wr"
            mdir = tp / "mitm"
            repo = tp / "repo"
            cdir.mkdir()
            rdir.mkdir()
            mdir.mkdir()
            repo.mkdir()
            cfg = Config(data_dir=tp / "data", guard_tool_loops=True, guard_max_no_diff_turns=2)
            sid = "sess-audit-fix-1"

            # 1) New user turn (inv_num=0) clears stale escalation_flag from an earlier turn
            web_relay_store.save_state({"auto_route": True, "auto_route_policy": "smart", "logged_in": True}, base_dir=rdir)
            collab_blackboard.update_blackboard(
                sid,
                {"escalation_flag": True, "last_escalation_reason": "web_relay_timed_out"},
                base_dir=cdir,
            )
            with (
                patch.dict(
                    os.environ,
                    {
                        "FROSTBYTE_COLLAB_DIR": str(cdir),
                        "FROSTBYTE_WEB_RELAY_DIR": str(rdir),
                        "FROSTBYTE_MITM_DIR": str(mdir),
                    },
                ),
                patch.object(
                    smart_router,
                    "classify_prompt_hybrid",
                    return_value={
                        "route": "tools",
                        "reason": "local_edit",
                        "web_model": "fast",
                        "effort": "auto",
                        "router_source": "test",
                        "router_ms": 1,
                        "requires_post_review": False,
                    },
                ),
            ):
                hook.handle_pre_invocation(
                    {
                        "conversationId": sid,
                        "invocationNum": 0,
                        "workspacePaths": [str(repo)],
                        "prompt": "fix hook.py",
                    },
                    config=cfg,
                )
            b_clr = collab_blackboard.load_blackboard(sid, base_dir=cdir)
            self.assertFalse(b_clr["escalation_flag"])
            self.assertEqual(b_clr["last_escalation_reason"], "")

            # 2) Passing test followed by edit invalidates last_test_summary and blocks STOP even if requires_post_review=False
            collab_blackboard.record_test_evidence(sid, command="pytest -q", exit_code=0, summary="10 passed", base_dir=cdir)
            with patch.dict(
                os.environ,
                {
                    "FROSTBYTE_COLLAB_DIR": str(cdir),
                    "FROSTBYTE_WEB_RELAY_DIR": str(rdir),
                    "FROSTBYTE_MITM_DIR": str(mdir),
                },
            ):
                hook.process_hook_payload(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": sid,
                        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "a.py"), "Target": "x", "Replacement": "y"}},
                    },
                    config=cfg,
                )
                b_ed = collab_blackboard.load_blackboard(sid, base_dir=cdir)
                self.assertFalse(b_ed["executor_verified"])
                self.assertEqual(b_ed["last_test_summary"], {})

                collab_blackboard.update_blackboard(
                    sid,
                    {"requires_post_review": False, "helper_signoff": "approved"},
                    base_dir=cdir,
                )
                out_stop = hook.handle_post_invocation(
                    {"conversationId": sid, "modelResponse": {"parts": [{"text": "Done."}]}},
                    config=cfg,
                )
                self.assertEqual(out_stop.get("terminationBehavior"), "force_continue")

            # 3) Circuit breaker does not block verification or read-only git commands after 2 turns
            sid_verify = "sess-audit-verify-1"
            with patch.object(smart_router, "compute_git_diff_hash", return_value="same-hash"):
                for cmd in (
                    "python -m pytest -q",
                    "python -m frostbyte.cli doctor",
                    "git status -sb",
                    f'git -C "{repo}" status -sb',
                    "git branch --show-current",
                    "git log -n 5 --oneline",
                ):
                    res = hook.process_hook_payload(
                        {
                            "hookEventName": "PreToolUse",
                            "conversationId": sid_verify,
                            "cwd": str(repo),
                            "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                        },
                        config=cfg,
                    )
                    self.assertEqual(res["decision"], "allow", msg=f"Blocked audit cmd {cmd}: {res}")

                # Mutating git branch -D is NOT exempt and still counts toward no-diff circuit breaker
                for idx in range(3):
                    res_mut = hook.process_hook_payload(
                        {
                            "hookEventName": "PreToolUse",
                            "conversationId": sid_verify,
                            "cwd": str(repo),
                            "toolCall": {"name": "run_command", "args": {"CommandLine": f"git branch -D tmp-{idx}"}},
                        },
                        config=cfg,
                    )
                self.assertEqual(res_mut["decision"], "deny")
                self.assertIn("circuit breaker", res_mut["reason"].lower())

            # 4) MITM short-circuit ignores Hop-1 collab_managed=True (collab_done=False) and NEEDS_CONTEXT replies
            pipe = MitmPipeline(mitm_dir=mdir)
            pipe.mitm_web_relay_short_circuit = True
            contents_sc = [
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": "[FrostByte Auto Web-Relay | mode=web_relay | model=fast | fb_sid=s1] pre_dispatched_task_id=t_hop1"
                        }
                    ],
                }
            ]
            with (
                patch.dict(os.environ, {"FROSTBYTE_WEB_RELAY_DIR": str(rdir), "FROSTBYTE_COLLAB_DIR": str(cdir)}),
                patch(
                    "frostbyte.web_relay_client.wait_for_task",
                    return_value={
                        "task_id": "t_hop1",
                        "status": "completed",
                        "collab_managed": True,
                        "collab_done": False,
                        "text": "NEEDS_CONTEXT: src/frostbyte/hook.py:1-50",
                    },
                ) as m_wait,
            ):
                sc_res = asyncio.run(
                    pipe._maybe_short_circuit_web_relay(
                        host="daily-cloudcode-pa.googleapis.com",
                        path="/v1internal:streamGenerateContent",
                        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
                        contents=contents_sc,
                        model_name="gemini-4-hydrogen",
                        collab_sid="s1",
                    )
                )
                self.assertEqual(m_wait.call_count, 1)
                self.assertIsNone(sc_res)

    def test_mitm_watchdog_falls_back_to_active_workspace_cwd_instead_of_orphan_collab_chat(self) -> None:
        import os

        from frostbyte import hook, web_relay_store
        from frostbyte.mitm_pipeline import MitmPipeline

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "repo_ws"
            ws.mkdir()
            mdir = root / "mitm"
            cdir = root / "collab"
            rdir = root / "web_relay"
            mdir.mkdir()
            expected_ws_rid = web_relay_store.build_workspace_relay_id(ws)
            web_relay_store.save_state(
                {
                    "logged_in": True,
                    "auto_route": True,
                    "auto_route_policy": "smart",
                    "active_workspace_cwd": str(ws),
                    "active_workspace_relay_id": expected_ws_rid,
                },
                base_dir=rdir,
            )
            # Simulate an orphan MITM blackboard where hook.py didn't inject fb_sid (workspace_cwd="")
            collab_blackboard.update_blackboard(
                "orphan123456",
                {"last_route": "tools", "goal_summary": "fix bug"},
                base_dir=cdir,
            )
            collab_blackboard.record_telemetry_signal("orphan123456", turn_kind="routine_tool", base_dir=cdir)
            collab_blackboard.record_telemetry_signal("orphan123456", turn_kind="routine_tool", base_dir=cdir)
            pipe = MitmPipeline(mitm_dir=mdir)
            with (
                patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": str(cdir), "FROSTBYTE_WEB_RELAY_DIR": str(rdir)}),
                patch.object(smart_router, "pack_git_diff_context", return_value=("diff --git a/a.py b/a.py\n+1", ["a.py"])),
                patch.object(smart_router, "compute_git_diff_hash", return_value="hash_orphan_1"),
                patch.object(smart_router, "trigger_collab_job_thread") as m_thr,
            ):
                pipe._maybe_trigger_collab_watchdog(
                    {
                        "session_id": "orphan123456",
                        "is_helper": False,
                        "is_checkpoint": False,
                        "turn_kind": "routine_tool",
                        "has_function_call": True,
                        "thoughts_tokens": 50,
                        "output_tokens": 100,
                    }
                )
            m_thr.assert_called_once()
            job_sent = m_thr.call_args.args[0]
            self.assertEqual(job_sent["relay_id"], expected_ws_rid)
            self.assertEqual(job_sent["cwd"], str(ws))
            b_after = collab_blackboard.load_blackboard("orphan123456", base_dir=cdir)
            self.assertEqual(b_after["workspace_cwd"], str(ws))
            self.assertEqual(b_after["workspace_relay_id"], expected_ws_rid)

            # _extract_workspace_cwd also recognizes workspaceRoots / workspacePaths
            extracted = hook._extract_workspace_cwd({"workspaceRoots": [str(ws)]})
            self.assertEqual(extracted, ws.resolve())

    def test_investigative_and_followup_questions_stay_off_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            mdir = tp / "mitm"
            mdir.mkdir()
            with patch.object(smart_router, "call_helper_llm_json", return_value=None):
                d_path_qa = smart_router.classify_prompt_hybrid(
                    "ketika web relay meminat NEEDS_CONTEXT: src/frostbyte/web_relay_client.py:2185-2265 siapa yang memberi atau yang menyediakan ?",
                    policy="smart",
                    mitm_dir=mdir,
                    workspace_cwd=tp,
                )
                self.assertEqual(d_path_qa["route"], "hybrid_pack")
                self.assertTrue(d_path_qa["needs_local_context"])

                d_prev_qa = smart_router.classify_prompt_hybrid(
                    "kenapa turn sebelumnya masih memakan token?",
                    policy="smart",
                    mitm_dir=mdir,
                    workspace_cwd=tp,
                )
                self.assertEqual(d_prev_qa["route"], "web_relay")

                d_read_qa = smart_router.classify_prompt_hybrid(
                    "baca file src/frostbyte/smart_router.py:1-50 kenapa ini terjadi?",
                    policy="smart",
                    mitm_dir=mdir,
                    workspace_cwd=tp,
                )
                self.assertEqual(d_read_qa["route"], "hybrid_pack")

                d_mutate = smart_router.classify_prompt_hybrid(
                    "edit file src/frostbyte/smart_router.py dan jalankan pytest",
                    policy="smart",
                    mitm_dir=mdir,
                    workspace_cwd=tp,
                )
                self.assertEqual(d_mutate["route"], "tools")

    def test_deterministic_check_and_mitm_wait_window(self) -> None:
        import asyncio
        import os

        self.assertIsNone(smart_router.try_run_deterministic_check("edit file app.py"))
        with patch("frostbyte.smart_router.subprocess.run") as m_run:
            m_run.return_value = type(
                "Proc", (), {"returncode": 0, "stdout": "## master...origin/main\n", "stderr": ""}
            )()
            res = smart_router.try_run_deterministic_check("cek git status")
        self.assertIsNotNone(res)
        self.assertEqual(res["label"], "git status")
        self.assertIn("master", res["output"])

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            mdir = tp / "mitm"
            rdir = tp / "web_relay"
            mdir.mkdir()
            web_relay_store.save_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart"},
                base_dir=rdir,
            )
            pipe = MitmPipeline(mitm_dir=mdir)
            pipe.mitm_web_relay_short_circuit = True
            contents_sc = [
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": "[FrostByte Auto Web-Relay | mode=web_relay | model=fast | fb_sid=s2] pre_dispatched_task_id=t_wait22"
                        }
                    ],
                }
            ]
            with (
                patch.dict(os.environ, {"FROSTBYTE_WEB_RELAY_DIR": str(rdir)}),
                patch(
                    "frostbyte.web_relay_client.wait_for_task",
                    return_value={
                        "task_id": "t_wait22",
                        "status": "completed",
                        "collab_managed": True,
                        "collab_done": True,
                        "model_display": "fast",
                        "display_text": "Answered at 0 IDE tokens",
                    },
                ) as m_wait,
            ):
                sc_res = asyncio.run(
                    pipe._maybe_short_circuit_web_relay(
                        host="daily-cloudcode-pa.googleapis.com",
                        path="/v1internal:streamGenerateContent",
                        pretty_url="https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
                        contents=contents_sc,
                        model_name="gemini-4-hydrogen",
                        collab_sid="s2",
                    )
                )
            self.assertIsNotNone(sc_res)
            self.assertEqual(m_wait.call_args.kwargs["wait_seconds"], 22.0)

    def test_pre_execution_three_party_plan_consensus_gate(self) -> None:
        import os
        from frostbyte import hook

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cdir = tp / "collab"
            sid = "plan-gate-sess"
            b0 = collab_blackboard.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(b0["plan_consensus"], "none")

            b1 = collab_blackboard.record_plan_vote(
                sid, reviewer_vote="agree", helper_vote="object", negotiation_round=1, base_dir=cdir
            )
            self.assertEqual(b1["plan_consensus"], "rejected")

            b2 = collab_blackboard.record_plan_vote(
                sid, reviewer_vote="agree", helper_vote="agree", executor_vote="pending", negotiation_round=2, base_dir=cdir
            )
            self.assertEqual(b2["plan_consensus"], "negotiating")
            self.assertFalse(collab_blackboard.is_plan_approved(b2))

            with patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": str(cdir)}):
                deny_res = hook._check_collab_write_lock(sid)
                self.assertIsNotNone(deny_res)
                self.assertEqual(deny_res["decision"], "deny")
                self.assertIn("negotiating", deny_res["reason"])
                self.assertIn("plan-vote", deny_res["reason"])

                from frostbyte import cli as fb_cli

                rc = fb_cli.main(["plan-vote", "--sid", sid, "--vote", "agree"])
                self.assertEqual(rc, 0)
                b3 = collab_blackboard.load_blackboard(sid, base_dir=cdir)
                self.assertEqual(b3["plan_consensus"], "approved")
                self.assertTrue(collab_blackboard.is_plan_approved(b3))
                self.assertIsNone(hook._check_collab_write_lock(sid))

                # Changing plan_hash invalidates stale approval and requires re-voting
                h1 = collab_blackboard.compute_plan_hash("plan v1")
                h2 = collab_blackboard.compute_plan_hash("plan v2")
                b4 = collab_blackboard.record_plan_vote(
                    sid, reviewer_vote="agree", helper_vote="agree", executor_vote="agree", plan_hash=h1, base_dir=cdir
                )
                self.assertTrue(collab_blackboard.is_plan_approved(b4, plan_hash=h1))
                # A challenger may object, but it cannot rewrite the plan of record: the
                # executor's hash and approval survive a reviewer-supplied hash.
                b5_chal = collab_blackboard.record_plan_vote(
                    sid, reviewer_vote="agree", plan_hash=h2, negotiation_round=1, base_dir=cdir
                )
                self.assertEqual(b5_chal["plan_hash"], h1)
                self.assertTrue(collab_blackboard.is_plan_approved(b5_chal, plan_hash=h1))

                # Changing the plan hash is the executor's move and invalidates approval.
                b5 = collab_blackboard.record_plan_vote(
                    sid, executor_vote="agree", plan_hash=h2, negotiation_round=1, base_dir=cdir
                )
                self.assertEqual(b5["plan_consensus"], "negotiating")
                self.assertFalse(collab_blackboard.is_plan_approved(b5, plan_hash=h2))

                # Executor objection via CLI records reason without crashing
                rc_obj = fb_cli.main(["plan-vote", "--sid", sid, "--vote", "object", "--reason", "missing verify cmd"])
                self.assertEqual(rc_obj, 0)
                b6 = collab_blackboard.load_blackboard(sid, base_dir=cdir)
                self.assertEqual(b6["plan_consensus"], "rejected")
                self.assertEqual(b6["plan_objection_note"], "missing verify cmd")

    def test_approved_plan_not_reblocked_by_running_web_task(self) -> None:
        import os
        import time
        from frostbyte import hook

        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "collab"
            sid = "plan-approved-audit"
            h = collab_blackboard.compute_plan_hash("FIX_PLAN: server_alpn fix")
            collab_blackboard.record_plan_vote(
                sid,
                reviewer_vote="agree",
                helper_vote="agree",
                executor_vote="agree",
                negotiation_round=1,
                plan_hash=h,
                base_dir=cdir,
            )
            collab_blackboard.update_blackboard(
                sid,
                {
                    "pending_web_task": {
                        "task_id": "prespin_pending",
                        "purpose": "plan",
                        "status": "running",
                        "created_at": time.time(),
                    },
                    "last_route": "web_relay",
                },
                base_dir=cdir,
            )
            with patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": str(cdir)}):
                self.assertIsNone(hook._check_collab_write_lock(sid))

    def test_pre_execution_no_override_when_rejected(self) -> None:
        import os
        from frostbyte import cli as fb_cli, hook

        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "collab"
            sid = "plan-reject-lock"
            h1 = collab_blackboard.compute_plan_hash("FIX_PLAN: step 1")
            b1 = collab_blackboard.record_plan_vote(
                sid,
                reviewer_vote="agree",
                helper_vote="object",
                negotiation_round=1,
                plan_hash=h1,
                objection_note="missing verification",
                base_dir=cdir,
            )
            self.assertEqual(b1["plan_consensus"], "rejected")
            with patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": str(cdir)}):
                rc = fb_cli.main(["plan-vote", "--sid", sid, "--vote", "agree"])
                self.assertEqual(rc, 0)
                b2 = collab_blackboard.load_blackboard(sid, base_dir=cdir)
                self.assertEqual(b2["executor_plan_vote"], "agree")
                self.assertEqual(b2["plan_consensus"], "rejected")
                self.assertFalse(collab_blackboard.is_plan_approved(b2))
                deny_res = hook._check_collab_write_lock(sid)
                self.assertIsNotNone(deny_res)
                self.assertEqual(deny_res["decision"], "deny")
                self.assertIn("rejected", deny_res["reason"])

    def test_pre_execution_handoff_preserves_votes_on_followup(self) -> None:
        import os
        from frostbyte import hook

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cdir = tp / "collab"
            rdir = tp / "relay"
            mdir = tp / "mitm"
            mdir.mkdir(parents=True, exist_ok=True)
            web_relay_store.update_state({"logged_in": True, "auto_route": True, "auto_route_policy": "smart"}, base_dir=rdir)
            sid = "handoff-preserve-sess"
            h1 = collab_blackboard.compute_plan_hash("FIX_PLAN: patch hook.py")
            collab_blackboard.update_blackboard(
                sid,
                {
                    "goal_summary": "tolong audit modul hook dan buat rencana perbaikan",
                    "primary_goal": "tolong audit modul hook dan buat rencana perbaikan",
                    "last_route": "web_relay",
                },
                base_dir=cdir,
            )
            collab_blackboard.record_plan_vote(
                sid,
                reviewer_vote="agree",
                helper_vote="agree",
                executor_vote="pending",
                negotiation_round=1,
                plan_hash=h1,
                base_dir=cdir,
            )
            collab_blackboard.set_last_audit_plan(
                sid,
                text="FIX_PLAN: patch hook.py and run pytest",
                model="fast",
                task_id="t-audit-1",
                purpose="plan",
                base_dir=cdir,
            )
            with patch.dict(
                os.environ,
                {"FROSTBYTE_COLLAB_DIR": str(cdir), "FROSTBYTE_WEB_RELAY_DIR": str(rdir), "FROSTBYTE_MITM_DIR": str(mdir)},
            ), patch.object(
                smart_router,
                "classify_prompt_hybrid",
                return_value={
                    "route": "tools",
                    "reason": "apply_plan",
                    "web_model": "fast",
                    "effort": "low",
                    "router_source": "test",
                    "router_ms": 1,
                    "requires_post_review": True,
                    "plan_prespin": False,
                },
            ):
                out = handle_pre_invocation(
                    {"conversationId": sid, "prompt": "terapkan", "invocationNum": 0, "workspacePath": str(tp)},
                    relay_base_dir=rdir,
                )
                msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("Pre-Execution Gate", msg)
                b_after = collab_blackboard.load_blackboard(sid, base_dir=cdir)
                self.assertEqual(b_after["helper_plan_vote"], "agree")
                self.assertEqual(b_after["reviewer_plan_vote"], "agree")
                self.assertEqual(b_after["executor_plan_vote"], "pending")
                self.assertEqual(b_after["plan_consensus"], "negotiating")
                self.assertEqual(b_after["plan_hash"], h1)
                deny_res = hook._check_collab_write_lock(sid)
                self.assertIsNotNone(deny_res)
                self.assertEqual(deny_res["decision"], "deny")

                # Unrelated brand-new long prompt without active audit plan resets pre-execution votes
                handle_pre_invocation(
                    {
                        "conversationId": sid,
                        "prompt": "buat fitur baru untuk mengekspor metrik prometheus ke file terpisah sekarang",
                        "invocationNum": 0,
                        "workspacePath": str(tp),
                    },
                    relay_base_dir=rdir,
                )
                b_reset = collab_blackboard.load_blackboard(sid, base_dir=cdir)
                self.assertEqual(b_reset["plan_consensus"], "none")
                self.assertEqual(b_reset["helper_plan_vote"], "pending")
                self.assertIsNone(hook._check_collab_write_lock(sid))

    def test_pre_execution_prespin_write_lock(self) -> None:
        import os
        from frostbyte import hook

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cdir = tp / "collab"
            rdir = tp / "relay"
            mdir = tp / "mitm"
            mdir.mkdir(parents=True, exist_ok=True)
            web_relay_store.update_state({"logged_in": True, "auto_route": True, "auto_route_policy": "smart"}, base_dir=rdir)
            sid = "prespin-lock-sess"
            with patch.dict(
                os.environ,
                {"FROSTBYTE_COLLAB_DIR": str(cdir), "FROSTBYTE_WEB_RELAY_DIR": str(rdir), "FROSTBYTE_MITM_DIR": str(mdir)},
            ), patch.object(
                smart_router,
                "classify_prompt_hybrid",
                return_value={
                    "route": "tools",
                    "reason": "bug_fix",
                    "web_model": "pro",
                    "effort": "low",
                    "router_source": "test",
                    "router_ms": 1,
                    "requires_post_review": True,
                    "plan_prespin": True,
                    "target_hints": ["src/app.py"],
                },
            ), patch.object(hook, "_try_dashboard_collab_dispatch", return_value={}), patch.object(
                smart_router, "trigger_collab_job_async", return_value=True
            ) as m_async:
                saved_pytest = os.environ.pop("PYTEST_CURRENT_TEST", None)
                try:
                    handle_pre_invocation(
                        {"conversationId": sid, "prompt": "perbaiki bug kritis pada modul parser sekarang", "invocationNum": 0, "workspacePath": str(tp)},
                    )
                finally:
                    if saved_pytest is not None:
                        os.environ["PYTEST_CURRENT_TEST"] = saved_pytest
                self.assertTrue(m_async.called)
                b_mid = collab_blackboard.load_blackboard(sid, base_dir=cdir)
                self.assertEqual(b_mid["last_route"], "tools")
                self.assertEqual(b_mid["pending_web_task"]["purpose"], "plan")
                self.assertEqual(b_mid["pending_web_task"]["status"], "running")
                deny_res = hook._check_collab_write_lock(sid)
                self.assertIsNotNone(deny_res)
                self.assertEqual(deny_res["decision"], "deny")

                # Escalation / prespin failure unlocks write gate
                collab_blackboard.update_blackboard(sid, {"escalation_flag": True, "pending_web_task": {}}, base_dir=cdir)
                self.assertIsNone(hook._check_collab_write_lock(sid))

    def test_pre_execution_cli_detached_renegotiation(self) -> None:
        import os
        from frostbyte import cli as fb_cli

        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "collab"
            rdir = Path(tmp) / "relay"
            mdir = Path(tmp) / "mitm"
            sid = "cli-reneg-sess"
            collab_blackboard.record_plan_vote(
                sid,
                reviewer_vote="agree",
                helper_vote="agree",
                negotiation_round=1,
                plan_hash="abc123",
                base_dir=cdir,
            )
            env_patch = {
                "FROSTBYTE_COLLAB_DIR": str(cdir),
                "FROSTBYTE_WEB_RELAY_DIR": str(rdir),
                "FROSTBYTE_MITM_DIR": str(mdir),
            }
            with patch.dict(os.environ, env_patch), patch.object(
                smart_router, "trigger_collab_job_async", return_value=True
            ) as m_async, patch.object(smart_router, "trigger_collab_job_thread") as m_thread:
                saved_pytest = os.environ.pop("PYTEST_CURRENT_TEST", None)
                try:
                    rc = fb_cli.main(["plan-vote", "--sid", sid, "--vote", "object", "--reason", "wrong target file"])
                finally:
                    if saved_pytest is not None:
                        os.environ["PYTEST_CURRENT_TEST"] = saved_pytest
                self.assertEqual(rc, 0)
                self.assertFalse(m_thread.called)
                self.assertEqual(m_async.call_count, 1)
                self.assertTrue(m_async.call_args.kwargs.get("allow_subprocess"))
                job_arg = m_async.call_args.args[0]
                self.assertEqual(job_arg["purpose"], "plan")
                self.assertEqual(job_arg["negotiation_round"], 2)

    def test_pre_execution_multi_round_helper_reviewer_negotiation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cdir = tp / "collab"
            rdir = tp / "relay"
            sid = "multi-round-neg"

            start_calls: list[dict[str, object]] = []

            def fake_start_turn(**kwargs: object) -> dict[str, object]:
                idx = len(start_calls) + 1
                start_calls.append(dict(kwargs))
                return {"task_id": f"task-r{idx}", "status": "running"}

            replies = {
                "task-r1": {
                    "task_id": "task-r1",
                    "status": "completed",
                    "text": "FIX_PLAN: v1 initial proposal",
                    "conversation_id": "c1",
                    "request_id": "req1",
                    "response_id": "resp1",
                },
                "task-r2": {
                    "task_id": "task-r2",
                    "status": "completed",
                    "text": "FIX_PLAN: v2 added edge case handling",
                    "conversation_id": "c1",
                    "request_id": "req2",
                    "response_id": "resp2",
                },
                "task-r3": {
                    "task_id": "task-r3",
                    "status": "completed",
                    "text": "FIX_PLAN: v3 added edge case and pytest verification",
                    "conversation_id": "c1",
                    "request_id": "req3",
                    "response_id": "resp3",
                },
            }
            helper_votes = iter(
                [
                    {"vote": "object", "reason": "missing edge case"},
                    {"vote": "object", "reason": "missing pytest verification"},
                    {"vote": "agree", "reason": "complete"},
                ]
            )

            with patch.object(web_relay_client, "start_background_turn", side_effect=fake_start_turn), patch.object(
                smart_router, "_wait_until_terminal", side_effect=lambda tid, **kw: replies.get(tid)
            ), patch.object(smart_router, "validate_plan_with_helper", side_effect=lambda *a, **kw: next(helper_votes)):
                res = smart_router.run_collab_job(
                    {
                        "session_key": sid,
                        "purpose": "plan",
                        "debate_enabled": False,
                        "prompt": "Plan a fix for parser bug",
                        "max_hops": 4,
                        "timeout": 30,
                        "collab_dir": str(cdir),
                        "relay_dir": str(rdir),
                        "cwd": str(tp),
                    }
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["hops_used"], 3)
                b = collab_blackboard.load_blackboard(sid, base_dir=cdir)
                self.assertEqual(b["reviewer_plan_vote"], "agree")
                self.assertEqual(b["helper_plan_vote"], "agree")
                self.assertEqual(b["executor_plan_vote"], "pending")
                self.assertEqual(b["plan_consensus"], "negotiating")
                self.assertEqual(b["plan_negotiation_round"], 3)
                self.assertEqual(b["plan_objection_note"], "")
                self.assertEqual(b["plan_hash"], collab_blackboard.compute_plan_hash("FIX_PLAN: v3 added edge case and pytest verification"))

                # If revision fails, reviewer_plan_vote must NOT be hardcoded 'agree'
                sid2 = "multi-round-fail"
                fail_calls: list[dict[str, object]] = []

                def fake_start_fail(**kwargs: object) -> dict[str, object]:
                    idx = len(fail_calls) + 1
                    fail_calls.append(dict(kwargs))
                    return {"task_id": f"fail-r{idx}", "status": "running"}

                fail_replies = {
                    "fail-r1": {
                        "task_id": "fail-r1",
                        "status": "completed",
                        "text": "FIX_PLAN: v1 broken",
                        "conversation_id": "c2",
                        "request_id": "req1",
                        "response_id": "resp1",
                    },
                    "fail-r2": {"task_id": "fail-r2", "status": "failed", "text": ""},
                }
                with patch.object(web_relay_client, "start_background_turn", side_effect=fake_start_fail), patch.object(
                    smart_router, "_wait_until_terminal", side_effect=lambda tid, **kw: fail_replies.get(tid)
                ), patch.object(
                    smart_router,
                    "validate_plan_with_helper",
                    return_value={"vote": "object", "reason": "needs verification"},
                ):
                    smart_router.run_collab_job(
                        {
                            "session_key": sid2,
                            "purpose": "plan",
                            "debate_enabled": False,
                            "prompt": "Plan a fix",
                            "max_hops": 3,
                            "timeout": 30,
                            "collab_dir": str(cdir),
                            "relay_dir": str(rdir),
                            "cwd": str(tp),
                        }
                    )
                b_fail = collab_blackboard.load_blackboard(sid2, base_dir=cdir)
                self.assertEqual(b_fail["reviewer_plan_vote"], "pending")
                self.assertEqual(b_fail["helper_plan_vote"], "object")
                self.assertEqual(b_fail["plan_consensus"], "rejected")

    def test_team_discussion_not_hijacked_by_helper_direct_and_records_debate_log(self) -> None:
        import io
        from frostbyte import cli as fb_cli, collab_blackboard, smart_router, web_relay_store
        from frostbyte.hook import pre_invocation_main

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            repo = tp / "repo"
            repo.mkdir()
            (repo / "docs").mkdir()
            (repo / "docs" / "plan.md").write_text("# 3-party", encoding="utf-8")
            cdir = tp / "collab"
            rdir = tp / "relay"
            mdir = tp / "mitm"
            cdir.mkdir()
            rdir.mkdir()
            mdir.mkdir()

            # 1) helper_direct must NOT hijack 3-engineer / doc-path discussion prompts
            hijack_attempt = {
                "route": "helper_direct",
                "mutates_or_executes": False,
                "addressed_to_all_three": False,
                "web_model": "fast",
                "reason": "helper_direct_hijack",
                "helper_note": "Saya yang atur semuanya.",
            }
            prompt_3e = "saya ingin 3 engineer ini saling tektokan saat diskusi seperti di docs/plan.md, kenapa tidak bisa?"
            with patch.object(smart_router, "call_helper_llm_json", return_value=hijack_attempt):
                dec = smart_router.classify_prompt_hybrid(
                    prompt_3e,
                    policy="smart",
                    workspace_cwd=repo,
                    board={},
                )
            self.assertEqual(dec["route"], "hybrid_pack")
            self.assertTrue(dec["addressed_to_all_three"])
            self.assertEqual(smart_router.pick_smart_web_model(prompt_3e, preferred_model="smart"), ("thinking", "high"))

            # 2) plan_debate_log preserves multi-round Helper <-> Reviewer <-> Executor exchange
            sid = "debate-log-sess"
            collab_blackboard.record_plan_vote(
                sid,
                reviewer_vote="agree",
                negotiation_round=1,
                plan_hash="h1",
                actor_role="reviewer",
                debate_note="Proposal v1",
                base_dir=cdir,
            )
            collab_blackboard.record_plan_vote(
                sid,
                helper_vote="object",
                negotiation_round=1,
                plan_hash="h1",
                objection_note="Missing edge case",
                actor_role="helper",
                debate_note="Missing edge case",
                base_dir=cdir,
            )
            collab_blackboard.record_plan_vote(
                sid,
                reviewer_vote="agree",
                helper_vote="agree",
                executor_vote="agree",
                negotiation_round=2,
                plan_hash="h2",
                actor_role="executor",
                debate_note="Verified local tests pass",
                base_dir=cdir,
            )
            b = collab_blackboard.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(len(b["plan_debate_log"]), 3)
            self.assertEqual([e["role"] for e in b["plan_debate_log"]], ["reviewer", "helper", "executor"])
            formatted = collab_blackboard.format_plan_debate_log(b)
            self.assertIn("[R1] reviewer (agree", formatted)
            self.assertIn("[R1] helper (object", formatted)
            self.assertIn("[R2] executor (agree", formatted)

            # 3) cli plan-vote outputs plan_debate_log & plan_negotiation_round
            with patch.dict("os.environ", {"FROSTBYTE_COLLAB_DIR": str(cdir), "FROSTBYTE_WEB_RELAY_DIR": str(rdir)}):
                out_buf = io.StringIO()
                with patch("sys.stdout", out_buf):
                    rc = fb_cli.main(["plan-vote", "--sid", "debate-cli", "--vote", "agree", "--reason", "looks solid"])
            self.assertEqual(rc, 0)
            cli_res = json.loads(out_buf.getvalue())
            self.assertEqual(cli_res["executor_plan_vote"], "agree")
            self.assertTrue(cli_res["plan_debate_log"])
            self.assertEqual(cli_res["plan_debate_log"][-1]["role"], "executor")

            # 4) tri_role_qa enables bounded 1-2 exchange cross-critique in hook.py
            web_relay_store.save_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart", "auto_route_model": "fast"},
                base_dir=rdir,
            )
            stdin_b = io.StringIO(json.dumps({"conversationId": "conv-tektok", "cwd": str(repo), "prompt": prompt_3e}))
            stdout_b = io.StringIO()
            with (
                patch.dict(
                    "os.environ",
                    {
                        "FROSTBYTE_DATA_DIR": str(tp / "data"),
                        "FROSTBYTE_WEB_RELAY_DIR": str(rdir),
                        "FROSTBYTE_MITM_DIR": str(mdir),
                        "FROSTBYTE_COLLAB_DIR": str(cdir),
                        "PYTEST_CURRENT_TEST": "",
                    },
                ),
                patch.object(smart_router, "classify_prompt_hybrid", return_value=dec),
                patch(
                    "frostbyte.hook._try_dashboard_collab_dispatch",
                    return_value={"task_id": "task_tk1", "status": "completed", "text": "Pendapat Reviewer", "model_display": "thinking"},
                ),
                patch("sys.stdin", stdin_b),
                patch("sys.stdout", stdout_b),
            ):
                rc_hook = pre_invocation_main()
            self.assertEqual(rc_hook, 0)
            inj = json.loads(stdout_b.getvalue())["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("capped at 1-2 cross-critique exchanges", inj)
            self.assertIn("[4. Konsensus Diskusi 3-Engineer]", inj)

    def test_pre_execution_handoff_includes_explicit_votes_and_hash(self) -> None:
        import os
        from frostbyte import hook

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cdir = tp / "collab"
            rdir = tp / "relay"
            mdir = tp / "mitm"
            mdir.mkdir(parents=True, exist_ok=True)
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart"}, base_dir=rdir
            )
            sid = "handoff-explicit"
            h1 = collab_blackboard.compute_plan_hash("FIX_PLAN: patch hook.py")
            collab_blackboard.update_blackboard(
                sid,
                {
                    "goal_summary": "audit hook.py dan buat rencana",
                    "primary_goal": "audit hook.py dan buat rencana",
                    "last_route": "web_relay",
                },
                base_dir=cdir,
            )
            collab_blackboard.record_plan_vote(
                sid,
                reviewer_vote="agree",
                helper_vote="agree",
                executor_vote="pending",
                negotiation_round=1,
                plan_hash=h1,
                base_dir=cdir,
            )
            collab_blackboard.set_last_audit_plan(
                sid,
                text="FIX_PLAN: patch hook.py",
                model="fast",
                task_id="t-h1",
                purpose="plan",
                plan_hash=h1,
                base_dir=cdir,
            )
            with patch.dict(
                os.environ,
                {"FROSTBYTE_COLLAB_DIR": str(cdir), "FROSTBYTE_WEB_RELAY_DIR": str(rdir), "FROSTBYTE_MITM_DIR": str(mdir)},
            ), patch.object(
                smart_router,
                "classify_prompt_hybrid",
                return_value={
                    "route": "tools",
                    "reason": "apply_plan",
                    "web_model": "fast",
                    "effort": "low",
                    "router_source": "test",
                    "router_ms": 1,
                    "requires_post_review": True,
                    "plan_prespin": False,
                },
            ):
                out = handle_pre_invocation(
                    {"conversationId": sid, "prompt": "terapkan", "invocationNum": 0, "workspacePath": str(tp)},
                    relay_base_dir=rdir,
                )
            msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Pre-Execution Gate", msg)
            self.assertIn("helper=agree", msg)
            self.assertIn("reviewer=agree", msg)
            self.assertIn("executor=pending", msg)
            self.assertIn(f"plan_hash={h1}", msg)
            self.assertIn(f"--plan-hash {h1}", msg)
            self.assertNotIn("Helper & Reviewer have voted", msg)

    def test_pre_execution_plan_ready_carries_gate_instruction(self) -> None:
        import os
        from frostbyte import hook

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            repo = tp / "repo"
            repo.mkdir()
            (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
            cdir = tp / "collab"
            rdir = tp / "relay"
            mdir = tp / "mitm"
            mdir.mkdir(parents=True, exist_ok=True)
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart", "auto_route_model": "fast"},
                base_dir=rdir,
            )
            sid = "plan-ready-gate"
            h1 = collab_blackboard.compute_plan_hash("FIX_PLAN: patch app.py and run pytest")

            def fake_disp(job, **kw):
                collab_blackboard.record_plan_vote(
                    sid,
                    reviewer_vote="agree",
                    helper_vote="agree",
                    executor_vote="pending",
                    negotiation_round=1,
                    plan_hash=h1,
                    base_dir=cdir,
                )
                return {
                    "task_id": "task_pr1",
                    "status": "completed",
                    "text": "NEEDS_LOCAL_TOOLS: FIX_PLAN: patch app.py and run pytest",
                    "model_display": "fast",
                }

            decision = {
                "route": "web_relay",
                "reason": "qa",
                "web_model": "fast",
                "effort": "low",
                "router_source": "test",
                "router_ms": 1,
                "requires_post_review": False,
                "plan_prespin": False,
                "addressed_to_all_three": False,
            }
            with patch.dict(
                os.environ,
                {
                    "FROSTBYTE_DATA_DIR": str(tp / "data"),
                    "FROSTBYTE_COLLAB_DIR": str(cdir),
                    "FROSTBYTE_WEB_RELAY_DIR": str(rdir),
                    "FROSTBYTE_MITM_DIR": str(mdir),
                    "PYTEST_CURRENT_TEST": "",
                },
            ), patch.object(smart_router, "classify_prompt_hybrid", return_value=decision), patch.object(
                hook, "_try_dashboard_collab_dispatch", side_effect=fake_disp
            ):
                out = handle_pre_invocation(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": sid,
                        "invocationNum": 0,
                        "workspacePath": str(repo),
                        "lastUserInput": "perbaiki app.py lalu jalankan pytest untuk memastikan",
                    }
                )
            msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Web Relay PLAN READY", msg)
            self.assertIn("Pre-Execution Gate", msg)
            self.assertIn("helper=agree", msg)
            self.assertIn("reviewer=agree", msg)
            self.assertIn("executor=pending", msg)
            self.assertIn("Never vote agree merely to open the write lock", msg)
            self.assertIn("Respect the Pre-Execution Gate above before editing", msg)

    def test_qa_long_answer_does_not_enter_plan_consensus(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cdir = tp / "collab"
            rdir = tp / "relay"
            answer = (
                "Penjelasan kerja sama tim: Helper membaca konteks, Reviewer menyusun proposal, "
                "Executor memverifikasi lokal dan menjalankan test. "
            ) * 12
            task = {
                "task_id": "task_qa1",
                "status": "completed",
                "display_text": answer,
                "text": answer,
                "conversation_id": "c1",
                "request_id": "r1",
                "response_id": "p1",
                "model_display": "fast",
            }
            with patch.object(
                web_relay_client, "start_background_turn", return_value={"task_id": "task_qa1", "status": "running"}
            ), patch.object(smart_router, "_wait_until_terminal", return_value=task), patch.object(
                smart_router, "validate_plan_with_helper"
            ) as m_val:
                res = smart_router.run_collab_job(
                    {
                        "session_key": "qa-no-plan",
                        "purpose": "qa",
                        "prompt": "jelaskan kerja sama tim",
                        "collab_dir": str(cdir),
                        "relay_dir": str(rdir),
                    }
                )
            self.assertTrue(res["ok"])
            self.assertFalse(m_val.called)
            board = collab_blackboard.load_blackboard("qa-no-plan", base_dir=cdir)
            self.assertEqual(board["plan_consensus"], "none")
            self.assertEqual(board["plan_negotiation_round"], 0)
            self.assertEqual(board["helper_plan_vote"], "pending")
            self.assertEqual(board["pending_web_task"], {})

    def test_helper_excerpt_keeps_head_and_tail_without_midsentence_cut(self) -> None:
        text = "\n".join(f"line {i:03d} detail" for i in range(600))
        excerpt = smart_router._excerpt_for_helper(text, limit=1200)
        self.assertIn("middle omitted", excerpt)
        self.assertTrue(excerpt.startswith("line 000 detail"))
        self.assertTrue(excerpt.rstrip().endswith("line 599 detail"))
        self.assertLessEqual(len(excerpt), 1300)

    def test_circuit_breaker_exempts_readonly_python_introspection(self) -> None:
        from frostbyte import hook
        from frostbyte.config import Config

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            cfg = Config(data_dir=ws / "data")
            sid = "sess-introspect"
            ro_args = {"CommandLine": "python -c \"print('ok')\"", "cwd": str(ws)}
            for _ in range(6):
                self.assertIsNone(
                    hook._check_consecutive_tool_and_diff_circuit(
                        cfg, sid=sid, tool_name="run_command", args=ro_args, payload={"conversationId": sid}
                    )
                )
            ro_subproc_args = {
                "CommandLine": (
                    "python -c \"import subprocess; "
                    "print(subprocess.run(['git','status'], capture_output=True, text=True).stdout.replace('a','b'))\""
                ),
                "cwd": str(ws),
            }
            for _ in range(6):
                self.assertIsNone(
                    hook._check_consecutive_tool_and_diff_circuit(
                        cfg,
                        sid="sess-introspect-subproc",
                        tool_name="run_command",
                        args=ro_subproc_args,
                        payload={"conversationId": "sess-introspect-subproc"},
                    )
                )
            wr_args = {"CommandLine": "python -c \"open('x','w').write('y')\"", "cwd": str(ws)}
            wr_sid = "sess-introspect-write"
            denied = None
            for _ in range(4):
                denied = hook._check_consecutive_tool_and_diff_circuit(
                    cfg, sid=wr_sid, tool_name="run_command", args=wr_args, payload={"conversationId": wr_sid}
                )
            self.assertIsNotNone(denied)
            self.assertIn("Circuit breaker", denied["reason"])

    def test_pre_invocation_new_goal_resets_stale_stage2_state(self) -> None:
        import os
        from frostbyte import hook

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cdir = tp / "collab"
            rdir = tp / "relay"
            mdir = tp / "mitm"
            mdir.mkdir(parents=True, exist_ok=True)
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart"}, base_dir=rdir
            )
            sid = "stage2-reset"
            collab_blackboard.update_blackboard(
                sid,
                {
                    "goal_summary": "tugas lama",
                    "primary_goal": "tugas lama",
                    "last_route": "tools",
                    "consensus": "approved",
                    "executor_verified": True,
                    "reviewer_signoff": "approved",
                    "helper_signoff": "approved",
                    "modified_files": ["src/old.py"],
                    "last_test_summary": {"command": "pytest", "exit_code": 0},
                },
                base_dir=cdir,
            )
            with patch.dict(
                os.environ,
                {"FROSTBYTE_COLLAB_DIR": str(cdir), "FROSTBYTE_WEB_RELAY_DIR": str(rdir), "FROSTBYTE_MITM_DIR": str(mdir)},
            ), patch.object(
                smart_router,
                "classify_prompt_hybrid",
                return_value={
                    "route": "tools",
                    "reason": "new_task",
                    "web_model": "fast",
                    "effort": "low",
                    "router_source": "test",
                    "router_ms": 1,
                    "requires_post_review": False,
                    "plan_prespin": False,
                },
            ):
                handle_pre_invocation(
                    {
                        "conversationId": sid,
                        "prompt": "buat modul baru untuk mengekspor seluruh metrik prometheus ke file terpisah sekarang",
                        "invocationNum": 0,
                        "workspacePath": str(tp),
                    },
                    relay_base_dir=rdir,
                )
            board = collab_blackboard.load_blackboard(sid, base_dir=cdir)
            self.assertFalse(board["executor_verified"])
            self.assertEqual(board["reviewer_signoff"], "pending")
            self.assertEqual(board["helper_signoff"], "pending")
            self.assertEqual(board["modified_files"], [])
            self.assertEqual(board["last_test_summary"], {})

    def test_run_collab_job_treats_canned_reply_as_failed_not_valid_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cdir = tp / "collab"
            rdir = tp / "relay"
            canned = "I'm having a hard time fulfilling your request. Can I help you with something else instead?"
            task = {
                "task_id": "task_canned1",
                "status": "completed",
                "display_text": canned,
                "text": canned,
                "conversation_id": "c1",
                "request_id": "r1",
                "response_id": "p1",
                "model_display": "MODE_CATEGORY_PRO",
            }
            with patch.object(
                web_relay_client, "start_background_turn", return_value={"task_id": "task_canned1", "status": "running"}
            ), patch.object(smart_router, "_wait_until_terminal", return_value=task), patch.object(
                smart_router, "validate_plan_with_helper"
            ) as m_val:
                res = smart_router.run_collab_job(
                    {
                        "session_key": "canned-plan",
                        "purpose": "plan",
                        "debate_enabled": False,
                        "prompt": "fix bug",
                        "collab_dir": str(cdir),
                        "relay_dir": str(rdir),
                    }
                )
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "failed")
            self.assertFalse(m_val.called)
            board = collab_blackboard.load_blackboard("canned-plan", base_dir=cdir)
            self.assertEqual(board["plan_consensus"], "none")
            self.assertEqual(board["plan_negotiation_round"], 0)
            self.assertEqual(board["reviewer_plan_vote"], "pending")
            self.assertTrue(board["escalation_flag"])

    def test_mid_task_check_logs_router_source_and_clean_web_model(self) -> None:
        from unittest.mock import patch
        from frostbyte import collab_blackboard, smart_router, web_relay_client, web_relay_store

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir = base / "collab"
            rdir = base / "web_relay"
            collab_blackboard.update_blackboard("mid-log-sid", {"goal_summary": "audit"}, base_dir=cdir)
            task = {
                "task_id": "task_mid_log_1",
                "status": "completed",
                "display_text": "ON_TRACK: checks align cleanly.",
                "text": "ON_TRACK: checks align cleanly.",
                "model": "fast",
                "model_display": "MODE_CATEGORY_FAST",
            }
            with patch.object(
                web_relay_client, "start_background_turn", return_value={"task_id": "task_mid_log_1", "status": "running"}
            ), patch.object(smart_router, "_wait_until_terminal", return_value=task):
                res = smart_router.run_collab_job(
                    {
                        "session_key": "mid-log-sid",
                        "purpose": "mid_task_check",
                        "prompt": "diff",
                        "model": "fast",
                        "collab_dir": str(cdir),
                        "relay_dir": str(rdir),
                    }
                )
            self.assertTrue(res["ok"])
            logs = web_relay_store.list_auto_route_logs(limit=5, base_dir=rdir)
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0]["route"], "mid_task_check")
            self.assertEqual(logs[0]["router_source"], "mid_task_watchdog")
            self.assertEqual(logs[0]["web_model"], "fast")
            self.assertEqual(logs[0]["model"], "fast")

    def test_hook_primary_goal_updates_on_long_oke_prefixed_new_directive(self) -> None:
        from unittest.mock import patch
        from frostbyte import collab_blackboard, hook, smart_router, web_relay_store

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir = base / "collab"
            rdir = base / "web_relay"
            sid = "goal-oke-sid"
            old_goal = "sebelum kalian kerjakan, jelaskan dampak 4 temuan live"
            collab_blackboard.update_blackboard(sid, {"primary_goal": old_goal, "goal_summary": old_goal}, base_dir=cdir)
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart", "auto_route_model": "smart"},
                base_dir=rdir,
            )

            def _run_prompt(text: str) -> dict[str, Any]:
                payload = {
                    "hookEventName": "PreInvocation",
                    "conversationId": sid,
                    "lastUserInput": text,
                    "workspacePath": str(base),
                    "invocationNum": 0,
                }
                fake_dec = {
                    "route": "tools",
                    "web_model": "fast",
                    "effort": "low",
                    "router_source": "helper_llm",
                    "router_model": "gemini-3.5-flash-lite",
                    "reason": "test",
                    "requires_post_review": False,
                    "router_ms": 5,
                }
                with patch.dict(
                    os.environ,
                    {"FROSTBYTE_COLLAB_DIR": "", "FROSTBYTE_WEB_RELAY_DIR": ""},
                    clear=False,
                ), patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_dec), patch.object(
                    smart_router, "compute_git_diff_hash", return_value=""
                ):
                    hook.handle_pre_invocation(payload, config=Config(data_dir=base), relay_base_dir=rdir)
                return collab_blackboard.load_blackboard(sid, base_dir=cdir)

            b1 = _run_prompt("oke, kerjakan perbaikanya")
            self.assertEqual(b1["primary_goal"], old_goal)

            new_audit = (
                "oke, saya ingin kalian jujur. Sekarang audit hasil perbaikan itu, "
                "amati apa yang terjadi di server, tangkap output anomali, lalu laporkan."
            )
            b2 = _run_prompt(new_audit)
            self.assertEqual(b2["primary_goal"], " ".join(new_audit.split())[:280])

    def test_hook_primary_goal_released_after_readonly_constraint(self) -> None:
        from unittest.mock import patch
        from frostbyte import collab_blackboard, hook, smart_router, web_relay_store

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir = base / "collab"
            rdir = base / "web_relay"
            sid = "goal-readonly-release"
            old_goal = (
                "sudah saya restart, audit jujur, pantau server, ambil kejanggalan, "
                "diskusikan, dan laporkan ke saya. jangan edit file dulu"
            )
            collab_blackboard.update_blackboard(
                sid,
                {
                    "primary_goal": old_goal,
                    "goal_summary": old_goal,
                    "plan_consensus": "rejected",
                    "helper_plan_vote": "object",
                    "reviewer_plan_vote": "agree",
                    "plan_negotiation_round": 1,
                    "modified_files": ["src/old.py"],
                },
                base_dir=cdir,
            )
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart", "auto_route_model": "smart"},
                base_dir=rdir,
            )
            fake_dec = {
                "route": "tools",
                "web_model": "fast",
                "effort": "low",
                "router_source": "helper_llm",
                "router_model": "gemini-3.5-flash-lite",
                "reason": "test",
                "requires_post_review": False,
                "router_ms": 5,
            }
            with patch.dict(
                os.environ,
                {"FROSTBYTE_COLLAB_DIR": "", "FROSTBYTE_WEB_RELAY_DIR": ""},
                clear=False,
            ), patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_dec), patch.object(
                smart_router, "compute_git_diff_hash", return_value=""
            ):
                hook.handle_pre_invocation(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": sid,
                        "lastUserInput": "oke, perbaiki semuanya",
                        "workspacePath": str(base),
                        "invocationNum": 0,
                    },
                    config=Config(data_dir=base),
                    relay_base_dir=rdir,
                )
            board = collab_blackboard.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(board["primary_goal"], "oke, perbaiki semuanya")
            self.assertNotIn("jangan edit", board["primary_goal"])
            self.assertEqual(board["plan_negotiation_round"], 0)
            self.assertEqual(board["helper_plan_vote"], "pending")
            self.assertEqual(board["reviewer_plan_vote"], "pending")
            self.assertEqual(board["executor_plan_vote"], "pending")
            self.assertEqual(board["modified_files"], [])

            # Even with an active audit plan and pure-apply phrasing ("kerjakan semua"),
            # an explicit execution directive must release prev_locked ("jangan edit file dulu").
            collab_blackboard.update_blackboard(
                sid,
                {
                    "primary_goal": old_goal,
                    "goal_summary": old_goal,
                    "plan_consensus": "approved",
                    "helper_plan_vote": "agree",
                    "reviewer_plan_vote": "agree",
                    "executor_plan_vote": "agree",
                    "plan_negotiation_round": 1,
                },
                base_dir=cdir,
            )
            collab_blackboard.set_last_audit_plan(
                sid,
                text="FIX_PLAN: patch hook.py",
                model="pro",
                task_id="task_p1",
                purpose="plan",
                ttl_sec=600.0,
                base_dir=cdir,
            )
            with patch.dict(
                os.environ,
                {"FROSTBYTE_COLLAB_DIR": "", "FROSTBYTE_WEB_RELAY_DIR": ""},
                clear=False,
            ), patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_dec), patch.object(
                smart_router, "compute_git_diff_hash", return_value=""
            ):
                hook.handle_pre_invocation(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": sid,
                        "lastUserInput": "kerjakan semua",
                        "workspacePath": str(base),
                        "invocationNum": 0,
                    },
                    config=Config(data_dir=base),
                    relay_base_dir=rdir,
                )
            board2 = collab_blackboard.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(board2["primary_goal"], "kerjakan semua")
            self.assertNotIn("jangan edit", board2["primary_goal"])
            self.assertEqual(board2["plan_consensus"], "approved")

    def test_stale_last_exec_summary_cleared_and_guarded_in_brief(self) -> None:
        from frostbyte import collab_blackboard, hook, smart_router, web_relay_store
        from frostbyte.config import Config

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cdir = base / "collab"
            rdir = base / "web_relay"
            sid = "conv-stale-lex"
            collab_blackboard.update_blackboard(
                sid,
                {
                    "primary_goal": "fix old bug",
                    "goal_summary": "fix old bug",
                    "modified_files": ["old_file.py"],
                    "last_exec_summary": {
                        "goal": "fix old bug",
                        "files_changed": ["old_file.py"],
                        "diff_hash": "abc123",
                        "review_triggered": False,
                    },
                },
                base_dir=cdir,
            )
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart", "auto_route_model": "smart"},
                base_dir=rdir,
            )

            # pack_collab_brief must omit Last Exec Summary when goal mismatches
            collab_blackboard.update_blackboard(
                sid,
                {"primary_goal": "audit live server only", "goal_summary": "audit live server only"},
                base_dir=cdir,
            )
            brief = smart_router.pack_collab_brief(
                session_key=sid,
                include_logs=True,
                collab_dir=cdir,
                relay_dir=rdir,
            )
            self.assertNotIn("old_file.py", brief)
            self.assertNotIn("Last Exec Summary:", brief)

            # hook must clear last_exec_summary & modified_files on negative edit constraint ("jangan edit file dulu")
            collab_blackboard.update_blackboard(
                sid,
                {
                    "primary_goal": "fix old bug",
                    "goal_summary": "fix old bug",
                    "modified_files": ["old_file.py"],
                    "last_exec_summary": {"goal": "fix old bug", "files_changed": ["old_file.py"], "diff_hash": "abc123"},
                },
                base_dir=cdir,
            )
            payload = {
                "hookEventName": "PreInvocation",
                "conversationId": sid,
                "lastUserInput": "jangan edit file dulu",
                "workspacePath": str(base),
                "invocationNum": 0,
            }
            fake_dec = {
                "route": "tools",
                "web_model": "fast",
                "effort": "low",
                "router_source": "helper_llm",
                "router_model": "gemini-3.5-flash-lite",
                "reason": "test",
                "requires_post_review": False,
                "router_ms": 5,
            }
            with (
                patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": "", "FROSTBYTE_WEB_RELAY_DIR": ""}, clear=False),
                patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_dec),
                patch.object(smart_router, "compute_git_diff_hash", return_value=""),
            ):
                hook.handle_pre_invocation(payload, config=Config(data_dir=base), relay_base_dir=rdir)
            b_after = collab_blackboard.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(b_after.get("last_exec_summary"), {})
            self.assertEqual(b_after.get("modified_files"), [])

    def test_plan_job_need_context_exhaustion_locks_gate(self) -> None:
        import os
        from frostbyte import hook

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cdir = tp / "collab"
            rdir = tp / "relay"
            sid = "plan-needsctx-lock"
            needs = "NEEDS_CONTEXT: src/frostbyte/mitm_pipeline.py:760-860"
            task = {
                "task_id": "task_aaaaaaaaaaaa",
                "status": "completed",
                "conversation_id": "c1",
                "request_id": "r1",
                "response_id": "rc1",
                "model_display": "MODE_CATEGORY_FAST",
                "display_text": needs,
                "text": needs,
            }
            with patch.object(smart_router, "_wait_until_terminal", return_value=task):
                res = smart_router.run_collab_job(
                    {
                        "session_key": sid,
                        "purpose": "plan",
                        "debate_enabled": False,
                        "prompt": "fix things",
                        "task_id": "task_aaaaaaaaaaaa",
                        "debate_enabled": False,
                        "max_hops": 1,
                        "collab_dir": str(cdir),
                        "relay_dir": str(rdir),
                    }
                )
            self.assertTrue(res["ok"])
            board = collab_blackboard.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(board["plan_negotiation_round"], 1)
            self.assertEqual(board["plan_consensus"], "none")
            self.assertEqual(board["helper_plan_vote"], "pending")
            self.assertEqual(board["reviewer_plan_vote"], "pending")
            self.assertEqual(board["executor_plan_vote"], "pending")
            self.assertEqual(board["last_audit_plan"], {})
            note = collab_blackboard.pop_next_advisory_note(sid, base_dir=cdir)
            self.assertIsNotNone(note)
            self.assertIn("Plan Incomplete", note["text"])
            with patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": str(cdir)}):
                deny = hook._check_collab_write_lock(sid)
            self.assertIsNotNone(deny)
            self.assertEqual(deny["decision"], "deny")

    def test_plan_job_dynamic_hops_extends_within_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            (tp / "src").mkdir()
            (tp / "src" / "a.py").write_text("print(1)\n", encoding="utf-8")
            cdir = tp / "collab"
            rdir = tp / "relay"
            sid = "plan-dyn-hops"
            t1 = {
                "task_id": "task_aaaaaaaaaaaa",
                "status": "completed",
                "conversation_id": "c1",
                "request_id": "r1",
                "response_id": "rc1",
                "model_display": "MODE_CATEGORY_FAST",
                "display_text": "NEEDS_CONTEXT: src/a.py:1-5",
                "text": "NEEDS_CONTEXT: src/a.py:1-5",
            }
            t2 = {
                "task_id": "task_bbbbbbbbbbbb",
                "status": "completed",
                "conversation_id": "c1",
                "request_id": "r2",
                "response_id": "rc2",
                "model_display": "MODE_CATEGORY_FAST",
                "display_text": "FIX_PLAN: patch src/a.py | Verify: pytest -q",
                "text": "FIX_PLAN: patch src/a.py | Verify: pytest -q",
            }
            with patch.object(smart_router, "_wait_until_terminal", side_effect=[t1, t2]), patch.object(
                web_relay_client,
                "start_background_turn",
                return_value={"task_id": "task_bbbbbbbbbbbb", "status": "running"},
            ) as m_start, patch.object(
                smart_router,
                "resolve_needs_context_with_helper",
                return_value=("### File: src/a.py\nprint(1)", ["src/a.py"], ["src/a.py:1-5"], False),
            ) as m_ctx:
                res = smart_router.run_collab_job(
                    {
                        "session_key": sid,
                        "purpose": "plan",
                        "prompt": "fix a.py",
                        "task_id": "task_aaaaaaaaaaaa",
                        "debate_enabled": False,
                        "max_hops": 1,
                        "max_hops_cap": 3,
                        "dynamic_max_hops": True,
                        "timeout": 30,
                        "collab_dir": str(cdir),
                        "relay_dir": str(rdir),
                        "cwd": str(tp),
                    }
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res["hops_used"], 2)
            self.assertEqual(m_start.call_count, 1)
            self.assertEqual(m_ctx.call_count, 1)
            board = collab_blackboard.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(board["plan_negotiation_round"], 1)
            self.assertEqual(board["reviewer_plan_vote"], "agree")
            self.assertEqual(board["helper_plan_vote"], "agree")
            self.assertEqual(board["executor_plan_vote"], "pending")
            self.assertEqual(board["plan_consensus"], "negotiating")
            self.assertTrue(board["plan_hash"])

    def test_circuit_breaker_exempts_readonly_goal_and_mcp_introspection(self) -> None:
        import os
        from frostbyte import collab_blackboard, hook, smart_router

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cdir = root / "collab"
            cdir.mkdir()
            cfg = Config(data_dir=root / "data", guard_tool_loops=True, guard_max_no_diff_turns=2)
            sid = "conv-readonly-audit"
            collab_blackboard.update_blackboard(
                sid,
                {
                    "goal_summary": "audit jujur, laporkan kejanggalan. jangan edit file dulu",
                    "primary_goal": "audit jujur, laporkan kejanggalan. jangan edit file dulu",
                    "last_route": "web_relay",
                    "task_active": False,
                },
                base_dir=cdir,
            )
            with patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": str(cdir)}, clear=False), patch.object(
                smart_router, "compute_git_diff_hash", return_value="same-hash"
            ):
                for idx in range(4):
                    res = hook.process_hook_payload(
                        {
                            "hookEventName": "PreToolUse",
                            "conversationId": sid,
                            "cwd": str(root),
                            "toolCall": {"name": "run_command", "args": {"CommandLine": f"echo audit-{idx}"}},
                        },
                        config=cfg,
                    )
                    self.assertEqual(res["decision"], "allow", msg=res)

                sid_mcp = "conv-mcp-introspect"
                for idx in range(4):
                    res = hook.process_hook_payload(
                        {
                            "hookEventName": "PreToolUse",
                            "conversationId": sid_mcp,
                            "cwd": str(root),
                            "toolCall": {
                                "name": "call_mcp_tool",
                                "args": {
                                    "ServerName": '"frostbyte"',
                                    "ToolName": '"fb_execute"',
                                    "Arguments": json.dumps({"code": f"print({idx})"}),
                                },
                            },
                        },
                        config=cfg,
                    )
                    self.assertEqual(res["decision"], "allow", msg=res)

                sid_mut = "conv-mcp-mutation"
                for idx in range(2):
                    allowed = hook.process_hook_payload(
                        {
                            "hookEventName": "PreToolUse",
                            "conversationId": sid_mut,
                            "cwd": str(root),
                            "toolCall": {
                                "name": "call_mcp_tool",
                                "args": {
                                    "ServerName": '"frostbyte"',
                                    "ToolName": '"fb_execute"',
                                    "Arguments": json.dumps({"code": f"open('out{idx}.py','w').write('x')"}),
                                },
                            },
                        },
                        config=cfg,
                    )
                    self.assertEqual(allowed["decision"], "allow", msg=allowed)
                denied = hook.process_hook_payload(
                    {
                        "hookEventName": "PreToolUse",
                        "conversationId": sid_mut,
                        "cwd": str(root),
                        "toolCall": {
                            "name": "call_mcp_tool",
                            "args": {
                                "ServerName": '"frostbyte"',
                                "ToolName": '"fb_execute"',
                                "Arguments": json.dumps({"code": "open('out2.py','w').write('x')"}),
                            },
                        },
                    },
                    config=cfg,
                )
                self.assertEqual(denied["decision"], "deny")
                self.assertIn("Circuit breaker", denied["reason"])

    def test_task_active_follows_real_diff_and_resets_when_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cdir = root / "collab"
            cdir.mkdir()
            cfg = Config(data_dir=root / "data", guard_tool_loops=True, guard_max_no_diff_turns=8)
            sid = "conv-task-active"
            collab_blackboard.update_blackboard(
                sid,
                {
                    "goal_summary": "fix dashboard cache tracking",
                    "primary_goal": "fix dashboard cache tracking",
                    "last_route": "tools",
                    "workspace_cwd": str(root),
                    "baseline_diff_hash": "",
                    "requires_post_review": True,
                    "consensus": "pending",
                    "modified_files": [],
                    "task_active": True,
                },
                base_dir=cdir,
            )

            call_idx = [0]

            def _call(diff: str):
                call_idx[0] += 1
                with patch.dict(os.environ, {"FROSTBYTE_COLLAB_DIR": str(cdir)}, clear=False), patch.object(
                    smart_router, "compute_git_diff_hash", return_value=diff
                ):
                    res = process_hook_payload(
                        {
                            "hookEventName": "PreToolUse",
                            "conversationId": sid,
                            "cwd": str(root),
                            "toolCall": {"name": "run_command", "args": {"CommandLine": f"echo check-{call_idx[0]}"}},
                        },
                        config=cfg,
                    )
                return res, collab_blackboard.load_blackboard(sid, base_dir=cdir)

            res, board = _call("")
            self.assertEqual(res["decision"], "allow", msg=res)
            self.assertFalse(board["task_active"])
            self.assertTrue(board["requires_post_review"])

            res, board = _call("diff-real")
            self.assertEqual(res["decision"], "allow", msg=res)
            self.assertTrue(board["task_active"])
            self.assertEqual(board["last_observed_diff_hash"], "diff-real")
            self.assertTrue(board["requires_post_review"])

            res, board = _call("")
            self.assertEqual(res["decision"], "allow", msg=res)
            self.assertFalse(board["task_active"])
            self.assertTrue(board["requires_post_review"])

            collab_blackboard.update_blackboard(sid, {"modified_files": ["src/a.py"]}, base_dir=cdir)
            res, board = _call("")
            self.assertEqual(res["decision"], "allow", msg=res)
            self.assertTrue(board["task_active"])

            collab_blackboard.update_blackboard(sid, {"modified_files": []}, base_dir=cdir)
            res, board = _call("")
            self.assertEqual(res["decision"], "allow", msg=res)
            self.assertFalse(board["task_active"])

    def test_run_collab_job_waiter_timeout_marks_timed_out_and_clears_pending(self) -> None:
        from frostbyte import collab_blackboard, smart_router, web_relay_store

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cdir = root / "collab"
            rdir = root / "relay"
            rdir.mkdir(parents=True)
            sid = "job-waiter-timeout"
            task = web_relay_store.create_task(prompt="audit server", relay_id="ws_test", base_dir=rdir)
            tid = task["task_id"]
            running = {**task, "task_id": tid, "status": "running"}
            with patch.object(smart_router, "_wait_until_terminal", return_value=running):
                res = smart_router.run_collab_job(
                    {
                        "session_key": sid,
                        "purpose": "qa",
                        "prompt": "audit server",
                        "task_id": tid,
                        "max_hops": 1,
                        "timeout": 20,
                        "suppress_advisory": True,
                        "collab_dir": str(cdir),
                        "relay_dir": str(rdir),
                    }
                )
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "timed_out")
            board = collab_blackboard.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(board["pending_web_task"], {})
            task_after = web_relay_store.load_task(tid, base_dir=rdir)
            self.assertEqual(task_after["status"], "timed_out")
            self.assertTrue(task_after["timed_out"])

    def test_post_fix_and_mid_check_incomplete_need_context_no_raw_advisory(self) -> None:
        from frostbyte import collab_blackboard, smart_router, web_relay_store

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cdir = root / "collab"
            rdir = root / "relay"
            rdir.mkdir(parents=True)
            needs = "NEEDS_CONTEXT: src/a.py:1-5"

            for sid, purpose in (("review-incomplete", "post_fix_review"), ("mid-incomplete", "mid_task_check")):
                task = web_relay_store.create_task(prompt="review diff", relay_id="ws_test", base_dir=rdir)
                tid = task["task_id"]
                web_relay_store.update_task(
                    tid,
                    {"status": "completed", "display_text": needs, "text": needs},
                    base_dir=rdir,
                )
                done = web_relay_store.load_task(tid, base_dir=rdir)
                with patch.object(smart_router, "_wait_until_terminal", return_value=done):
                    res = smart_router.run_collab_job(
                        {
                            "session_key": sid,
                            "purpose": purpose,
                            "prompt": "review diff",
                            "task_id": tid,
                            "diff_hash": "diff-1",
                            "max_hops": 1,
                            "timeout": 20,
                            "collab_dir": str(cdir),
                            "relay_dir": str(rdir),
                        }
                    )
                self.assertTrue(res["ok"])
                board = collab_blackboard.load_blackboard(sid, base_dir=cdir)
                notes = [str(n.get("text") or "") for n in board.get("advisory_notes") or []]
                if purpose == "post_fix_review":
                    self.assertEqual(board["consensus"], "pending")
                    self.assertEqual(board["reviewer_signoff"], "pending")
                    self.assertEqual(board["last_audit_plan"], {})
                    self.assertTrue(any("Review Incomplete" in n for n in notes))
                else:
                    self.assertTrue(any("Mid-Check Incomplete" in n for n in notes))
                self.assertFalse(any("NEEDS_CONTEXT:" in n for n in notes))


    def test_web_relay_max_hydrogen_thinking_high_alias_and_effort_cap(self) -> None:
        state = {
            "max_web_model": "hydrogen-thinking",
            "max_web_effort": "high",
            "min_web_model": "fast",
            "min_web_effort": "high",
            "available_models": [
                {"id": "1", "name": "4 Hydrogen", "mode_category": "MODE_CATEGORY_FAST"},
                {"id": "2", "name": "4 Neon", "mode_category": "MODE_CATEGORY_PRO"},
            ],
        }
        self.assertEqual(web_relay_store.clamp_web_model_and_effort("pro", "max", state), ("fast", "high"))
        self.assertEqual(web_relay_store.clamp_web_model_and_effort("thinking", "max", state), ("fast", "high"))
        self.assertEqual(web_relay_store.clamp_web_model_and_effort("fast", "max", state), ("fast", "high"))
        self.assertEqual(web_relay_store.clamp_web_model_and_effort("auto", "high", state), ("auto", "high"))
        self.assertEqual(
            smart_router.pick_smart_web_model(
                "Analisis mendalam race condition", preferred_model="pro", state=state
            ),
            ("fast", "high"),
        )

    def test_pending_web_task_race_reconciled_after_pre_dispatch_completion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cdir = base / "collab"
            rdir = base / "web_relay"
            cdir.mkdir(parents=True, exist_ok=True)
            rdir.mkdir(parents=True, exist_ok=True)

            t = web_relay_store.create_task(prompt="check", model="fast", relay_id="r1", collab_managed=True, base_dir=rdir)
            tid = t["task_id"]
            web_relay_store.update_task(tid, {"status": "completed", "text": "done", "collab_done": True}, base_dir=rdir)

            # 1) set_pending_web_task must not mark an already-completed pre-dispatched task as running
            board = collab_blackboard.set_pending_web_task(
                "sess-race",
                task_id=tid,
                purpose="qa",
                status="running",
                base_dir=cdir,
            )
            self.assertEqual(board["pending_web_task"], {})

            # 2) If a stale running entry existed on disk (e.g. from prespin or pre-completion write),
            # list_blackboards and summarize_collab_stats reconcile it cleanly.
            collab_blackboard.update_blackboard(
                "sess-race",
                {
                    "pending_web_task": {
                        "task_id": tid,
                        "purpose": "qa",
                        "status": "running",
                        "created_at": time.time(),
                    }
                },
                base_dir=cdir,
            )
            boards = collab_blackboard.list_blackboards(limit=10, base_dir=cdir)
            self.assertEqual(boards[0]["pending_web_task"], {})
            stats = collab_blackboard.summarize_collab_stats(base_dir=cdir)
            self.assertEqual(stats["pending_tasks"], 0)

            # 3) clear_pending_web_task(task_id=...) only clears matching/prespin tasks, never a newer task
            t2 = web_relay_store.create_task(prompt="newer", model="fast", relay_id="r1", collab_managed=True, base_dir=rdir)
            tid2 = t2["task_id"]
            collab_blackboard.set_pending_web_task("sess-race", task_id=tid2, purpose="qa", status="running", base_dir=cdir)
            collab_blackboard.clear_pending_web_task("sess-race", task_id=tid, base_dir=cdir)
            loaded = collab_blackboard.load_blackboard("sess-race", base_dir=cdir)
            self.assertEqual(loaded["pending_web_task"]["task_id"], tid2)
            collab_blackboard.clear_pending_web_task("sess-race", task_id=tid2, base_dir=cdir)
            loaded2 = collab_blackboard.load_blackboard("sess-race", base_dir=cdir)
            self.assertEqual(loaded2["pending_web_task"], {})

            # 4) run_collab_job clears pending_web_task in finally even if post-processing raises
            t3 = web_relay_store.create_task(prompt="boom", model="fast", relay_id="r1", collab_managed=True, base_dir=rdir)
            tid3 = t3["task_id"]
            web_relay_store.update_task(tid3, {"status": "completed", "text": "FIX_PLAN: test"}, base_dir=rdir)
            with patch.object(smart_router, "validate_plan_with_helper", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    smart_router.run_collab_job(
                        {
                            "session_key": "sess-race-boom",
                            "task_id": tid3,
                            "purpose": "plan",
                            "debate_enabled": False,
                            "model": "fast",
                            "relay_id": "r1",
                            "prompt": "make plan",
                            "collab_managed": True,
                            "collab_dir": str(cdir),
                            "relay_dir": str(rdir),
                        }
                    )
            b_boom = collab_blackboard.load_blackboard("sess-race-boom", base_dir=cdir)
            self.assertEqual(b_boom["pending_web_task"], {})
            t3_after = web_relay_store.load_task(tid3, base_dir=rdir)
            self.assertTrue(t3_after["collab_done"])

            # 5) Canned Gemini error in run_collab_job syncs root task status='failed' and collab_done=True
            t4 = web_relay_store.create_task(prompt="canned", model="pro", relay_id="r1", collab_managed=True, base_dir=rdir)
            tid4 = t4["task_id"]
            canned = "I encountered an error doing what you asked. Could you try again?"
            web_relay_store.update_task(tid4, {"status": "completed", "display_text": canned, "text": canned}, base_dir=rdir)
            res4 = smart_router.run_collab_job(
                {
                    "session_key": "sess-race-canned",
                    "task_id": tid4,
                    "purpose": "hybrid_pack",
                    "debate_enabled": False,
                    "model": "pro",
                    "relay_id": "r1",
                    "prompt": "help",
                    "collab_managed": True,
                    "collab_dir": str(cdir),
                    "relay_dir": str(rdir),
                }
            )
            self.assertFalse(res4["ok"])
            t4_after = web_relay_store.load_task(tid4, base_dir=rdir)
            self.assertEqual(t4_after["status"], "failed")
            self.assertTrue(t4_after["collab_done"])


if __name__ == "__main__":
    unittest.main()
