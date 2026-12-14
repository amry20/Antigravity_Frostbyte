"""Tests for Tri-Tier Smart Model Collaboration (Helper + Web Relay + Main Model)."""

from __future__ import annotations

import json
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
from frostbyte.hook import handle_pre_invocation  # noqa: E402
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
            self.assertTrue(s2["can_consult"])
            self.assertEqual(s2["stuck_reason"], "tool_error_streak=2")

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
            self.assertIn("FrostByte 3-Tier Collaboration Mode", brief)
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


if __name__ == "__main__":
    unittest.main()
