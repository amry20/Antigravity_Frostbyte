"""Tests for the live monitoring web dashboard and /api/metrics endpoint."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import tests._path  # noqa: F401
from frostbyte.config import Config
from frostbyte.dashboard import collect_metrics, make_handler
from frostbyte.ledger import SavingsLedger


class TestDashboard(unittest.TestCase):
    def _seed_data(self, tmp: Path) -> tuple[Config, Path]:
        cfg = Config(data_dir=tmp)
        ledger = SavingsLedger(cfg.ledger_path)
        ledger.record(
            cmd="pytest -v",
            cwd=str(tmp),
            raw_bytes=10000,
            out_bytes=2000,
            est_tokens_saved=2000,
            exit_code=0,
            cached=False,
            strategy="head_tail",
        )
        mitm_dir = tmp / "mitm"
        mitm_dir.mkdir(parents=True, exist_ok=True)
        (mitm_dir / "ledger.jsonl").write_text(
            json.dumps({
                "ts": "2026-11-30T15:00:00Z",
                "host": "daily-cloudcode-pa.googleapis.com",
                "path": "/v1internal:streamGenerateContent",
                "messages": 40,
                "boundary": 28,
                "fresh": True,
                "extended": False,
                "raw_chars": 40000,
                "out_chars": 8000,
            }) + "\n",
            encoding="utf-8",
        )
        (mitm_dir / "debug.jsonl").write_text("22:00:00 POST test :: ok\n", encoding="utf-8")
        (mitm_dir / "frozen_prefixes.json").write_text(json.dumps({"abc": {"len": 28, "messages": []}}), encoding="utf-8")
        (mitm_dir / "prompt_catalog.json").write_text(
            json.dumps({
                "updated_at": "2026-11-30T15:00:05Z",
                "model": "gemini-4-hydrogen",
                "raw_sys_hash": "1111aaaa",
                "raw_tools_hash": "2222bbbb",
                "eff_sys_hash": "1111aaaa",
                "eff_tools_hash": "2222bbbb",
                "total_raw_chars": 4000,
                "total_raw_est_tokens": 1000,
                "total_eff_chars": 4000,
                "total_eff_est_tokens": 1000,
                "counts": {"total": 1, "builtin_tool": 1},
                "components": [
                    {
                        "id": "tool:run_command",
                        "category": "builtin_tool",
                        "name": "run_command",
                        "source": "tools",
                        "parent": "",
                        "chars": 400,
                        "est_tokens": 100,
                        "hash": "abc1234567",
                        "description": "Execute command",
                        "removable": True,
                        "drift_count": 0,
                        "last_changed_ts": "",
                        "share_pct": 10.0,
                    }
                ],
            }),
            encoding="utf-8",
        )
        (mitm_dir / "usage.jsonl").write_text(
            "\n".join([
                json.dumps({
                    "ts": "2026-11-30T15:00:05Z",
                    "host": "daily-cloudcode-pa.googleapis.com",
                    "path": "/v1internal:streamGenerateContent",
                    "model": "gemini-4-hydrogen",
                    "messages": 20,
                    "status_code": 200,
                    "elapsed_ms": 950,
                    "turn_kind": "routine_tool",
                    "budget_shaped": True,
                    "prompt_tokens": 20000,
                    "cached_tokens": 18000,
                    "candidates_tokens": 200,
                    "thoughts_tokens": 600,
                    "output_tokens": 800,
                    "total_tokens": 20800,
                    "finish_reason": "STOP",
                }),
                json.dumps({
                    "ts": "2026-11-30T15:00:06Z",
                    "host": "daily-cloudcode-pa.googleapis.com",
                    "path": "/v1internal:streamGenerateContent",
                    "model": "gemini-3.5-flash-lite",
                    "messages": 1,
                    "thinking_level_req": "MINIMAL",
                    "status_code": 200,
                    "elapsed_ms": 500,
                    "turn_kind": "reasoning",
                    "budget_shaped": False,
                    "prompt_tokens": 2000,
                    "cached_tokens": 0,
                    "candidates_tokens": 40,
                    "thoughts_tokens": 0,
                    "output_tokens": 40,
                    "total_tokens": 2040,
                    "finish_reason": "STOP",
                }),
                json.dumps({
                    "ts": "2026-11-30T15:00:10Z",
                    "host": "daily-cloudcode-pa.googleapis.com",
                    "path": "/v1internal:streamGenerateContent",
                    "model": "gemini-4-hydrogen",
                    "messages": 25,
                    "status_code": 200,
                    "elapsed_ms": 1100,
                    "turn_kind": "reasoning",
                    "budget_shaped": False,
                    "prompt_tokens": 20000,
                    "cached_tokens": 4000,
                    "candidates_tokens": 160,
                    "thoughts_tokens": 200,
                    "output_tokens": 360,
                    "total_tokens": 20360,
                    "finish_reason": "STOP",
                }),
            ]) + "\n",
            encoding="utf-8",
        )
        return cfg, mitm_dir

    def test_collect_metrics_combines_cli_and_mitm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            cfg, mitm_dir = self._seed_data(Path(tmp_str))
            metrics = collect_metrics(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            self.assertEqual(metrics["totals"]["cli_tokens_saved"], 2000)
            self.assertEqual(metrics["totals"]["mitm_tokens_saved"], 8000)
            self.assertEqual(metrics["totals"]["est_tokens_saved"], 10000)
            self.assertEqual(metrics["mitm"]["requests"], 1)
            self.assertEqual(metrics["mitm"]["frozen_prefixes"], 1)
            (mitm_dir / "compact_epochs.json").write_text(
                json.dumps({"epoch1": {"len": 40, "messages": []}}),
                encoding="utf-8",
            )
            metrics_with_epoch = collect_metrics(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            self.assertEqual(metrics_with_epoch["mitm"]["frozen_prefixes"], 2)
            self.assertEqual(len(metrics["cli"]["recent"]), 1)
            self.assertEqual(len(metrics["mitm"]["debug_tail"]), 1)
            out_u = metrics["mitm"]["output_usage"]
            self.assertEqual(out_u["turns"], 3)
            self.assertEqual(out_u["helper_turns"], 1)
            self.assertEqual(out_u["main"]["turns"], 2)
            self.assertEqual(out_u["main"]["cache_hit_pct"], 55.0)
            self.assertEqual(out_u["main"]["uncached_tokens"], 18000)
            self.assertEqual(out_u["uncached_tokens"], 20000)
            self.assertEqual(out_u["recent"][0]["uncached_tokens"], 16000)
            self.assertEqual(out_u["cache_drops"], 1)
            self.assertEqual(out_u["high_thought_turns"], 1)
            self.assertEqual(out_u["output_tokens"], 1200)
            self.assertEqual(out_u["thoughts_tokens"], 800)
            self.assertEqual(out_u["budget_shaped_turns"], 1)

    def test_http_server_serves_html_and_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            cfg, mitm_dir = self._seed_data(Path(tmp_str))
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, mitm_dir=mitm_dir, mitm_port=59999))
            port = server.server_port
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    html = resp.read().decode("utf-8")
                    self.assertIn("AntigravityFrostByte Monitor", html)
                    self.assertIn('href="#main"', html)
                    self.assertIn("Savings Breakdown", html)
                    self.assertIn("Recent CLI Savings Pulse", html)
                    self.assertIn("Uncached Input / Cache Read", html)
                    self.assertIn('id="cli-filter"', html)
                    self.assertIn('id="log-filter"', html)
                    self.assertIn('role="tablist"', html)
                    self.assertIn('id="btn-theme"', html)
                    self.assertIn('class="grid-12"', html)
                    self.assertIn("prefers-reduced-motion", html)
                    self.assertIn('aria-live="polite"', html)
                    self.assertIn("Number(mitm.raw_chars || 0) + Number(mitm.tail_raw_chars || 0)", html)
                    self.assertIn("[CACHE HIT]", html)
                    self.assertIn('id="panel-output-usage"', html)
                    self.assertIn('id="tbl-usage"', html)
                    self.assertIn('id="u-output-tok"', html)
                    self.assertIn('id="u-think-tok"', html)
                    self.assertIn('data-usage="main"', html)
                    self.assertIn('data-usage="anomalies"', html)
                    self.assertIn('id="btn-shaping"', html)
                    self.assertIn("toggleShaping()", html)
                    self.assertIn('id="btn-frostshield"', html)
                    self.assertIn("toggleFrostShield()", html)
                    self.assertIn('id="btn-prune-skills"', html)
                    self.assertIn("togglePruneSkills()", html)
                    self.assertIn('id="cfg-fs-cp-keep-tail"', html)
                    self.assertIn('id="cfg-fs-cp-min-chars"', html)

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/metrics", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(data["totals"]["est_tokens_saved"], 10000)
                    self.assertEqual(data["mitm"]["prompt_catalog"]["model"], "gemini-4-hydrogen")
                    self.assertEqual(len(data["mitm"]["prompt_catalog"]["components"]), 1)
            finally:
                server.shutdown()
                server.server_close()

    def test_post_api_shaping_toggles_live_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            cfg, mitm_dir = self._seed_data(Path(tmp_str))
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, mitm_dir=mitm_dir, mitm_port=59999))
            port = server.server_port
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                for expected in (False, True):
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/shaping",
                        data=json.dumps({"adaptive_thinking": expected}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=3) as resp:
                        self.assertEqual(resp.status, 200)
                        body = json.loads(resp.read().decode("utf-8"))
                        self.assertTrue(body["ok"])
                        self.assertEqual(body["shaping_config"]["adaptive_thinking"], expected)

                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/metrics", timeout=3) as resp:
                        metrics = json.loads(resp.read().decode("utf-8"))
                        self.assertEqual(
                            metrics["mitm"]["output_usage"]["shaping_config"]["adaptive_thinking"],
                            expected,
                        )
                    self.assertTrue((mitm_dir / "shaping_config.json").is_file())

                bad_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=b"{not-json",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_req, timeout=3)
                self.assertEqual(ctx.exception.code, 400)

                # Toggle auto_compact cleanly without disturbing adaptive_thinking
                compact_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"auto_compact": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(compact_req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    cbody = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(cbody["shaping_config"]["auto_compact"])
                    self.assertTrue(cbody["shaping_config"]["adaptive_thinking"])

                bad_compact = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"auto_compact": "invalid"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    urllib.request.urlopen(bad_compact, timeout=3)
                self.assertEqual(ctx2.exception.code, 400)

                bad_thresh = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"compact_min_messages": 2}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx3:
                    urllib.request.urlopen(bad_thresh, timeout=3)
                self.assertEqual(ctx3.exception.code, 400)

                mode_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"compact_mode": "llm_fallback"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(mode_req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    mbody = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(mbody["shaping_config"]["compact_mode"], "llm_fallback")

                bad_mode = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"compact_mode": "unknown_mode"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx4:
                    urllib.request.urlopen(bad_mode, timeout=3)
                self.assertEqual(ctx4.exception.code, 400)

                prio_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({
                        "compactor_priority": "native_first",
                        "native_checkpoint_model": "MODEL_GOOGLE_GEMINI_2_5_FLASH_LITE",
                        "native_checkpoint_thinking": "low",
                        "native_checkpoint_max_tokens": 90000,
                        "native_checkpoint_strip_snapshots": False,
                        "ambient_skill_desc_max_chars": 200,
                        "compact_keep_recent_turns": 0,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(prio_req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    pbody = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(pbody["shaping_config"]["compactor_priority"], "native_first")
                    self.assertEqual(pbody["shaping_config"]["native_checkpoint_thinking"], "low")
                    self.assertEqual(pbody["shaping_config"]["native_checkpoint_max_tokens"], 90000)
                    self.assertFalse(pbody["shaping_config"]["native_checkpoint_strip_snapshots"])
                    self.assertEqual(pbody["shaping_config"]["ambient_skill_desc_max_chars"], 200)
                    self.assertEqual(pbody["shaping_config"]["compact_keep_recent_turns"], 0)

                bad_ambient = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"ambient_skill_desc_max_chars": 20}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_amb:
                    urllib.request.urlopen(bad_ambient, timeout=3)
                self.assertEqual(ctx_amb.exception.code, 400)

                bad_think = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"native_checkpoint_thinking": "high"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_think:
                    urllib.request.urlopen(bad_think, timeout=3)
                self.assertEqual(ctx_think.exception.code, 400)

                bad_keep = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"compact_keep_recent_turns": -1}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_keep:
                    urllib.request.urlopen(bad_keep, timeout=3)
                self.assertEqual(ctx_keep.exception.code, 400)

                bad_prio = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"compactor_priority": "invalid_priority"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx5:
                    urllib.request.urlopen(bad_prio, timeout=3)
                self.assertEqual(ctx5.exception.code, 400)

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as resp:
                    html = resp.read().decode("utf-8")
                    self.assertIn('data-tab="config"', html)
                    self.assertIn('id="sec-config"', html)
                    self.assertIn('id="btn-frostshield"', html)
                    self.assertIn('id="cfg-frostshield-preslim"', html)
                    self.assertIn('id="cfg-native-profile"', html)
                    self.assertIn('id="cfg-native-thinking"', html)
                    self.assertIn('id="cfg-defer-components"', html)
                    self.assertIn('id="cfg-fs-cp-keep-tail"', html)
                    self.assertIn('data-tab="prompt"', html)
                    self.assertIn('id="sec-prompt"', html)
                    self.assertIn('id="tbl-prompt"', html)
                    self.assertIn('id="btn-prompt-apply"', html)

                # Update disabled_prompt_components via /api/shaping
                strip_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({
                        "disabled_prompt_components": ["sys:featured_plugins", "skill:caveman", "sys:featured_plugins"]
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(strip_req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    sbody = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(
                        sbody["shaping_config"]["disabled_prompt_components"],
                        ["sys:featured_plugins", "skill:caveman"],
                    )

                bad_strip = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"disabled_prompt_components": ["", 123]}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx6:
                    urllib.request.urlopen(bad_strip, timeout=3)
                self.assertEqual(ctx6.exception.code, 400)

                min_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"minify_tool_schemas": True, "tool_desc_max_chars": 96}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(min_req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    mbody = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(mbody["shaping_config"]["minify_tool_schemas"])
                    self.assertEqual(mbody["shaping_config"]["tool_desc_max_chars"], 96)

                mc_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({
                        "model_condense_enabled": True,
                        "model_condense_mode": "llm_fallback",
                        "model_condense_llm_model": "gemini-2.5-flash-lite",
                        "model_condense_thinking_budget": 512,
                        "model_condense_min_chars": 1500,
                        "model_condense_budget": 700,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(mc_req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    mcbody = json.loads(resp.read().decode("utf-8"))
                    sc = mcbody["shaping_config"]
                    self.assertTrue(sc["model_condense_enabled"])
                    self.assertEqual(sc["model_condense_llm_model"], "gemini-2.5-flash-lite")
                    self.assertEqual(sc["model_condense_thinking_budget"], 512)
                    self.assertEqual(sc["model_condense_min_chars"], 1500)
                    self.assertEqual(sc["model_condense_budget"], 700)

                bad_mc = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"model_condense_min_chars": 100}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx7:
                    urllib.request.urlopen(bad_mc, timeout=3)
                self.assertEqual(ctx7.exception.code, 400)

                fs_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({
                        "frostshield_enabled": True,
                        "frostshield_checkpoint_preslim": True,
                        "frostshield_ground_truth": False,
                        "frostshield_archive_tool_args": True,
                        "frostshield_auto_slice_read": False,
                        "frostshield_checkpoint_keep_tail_msgs": 12,
                        "frostshield_checkpoint_min_chars": 80_000,
                        "frostshield_archive_tool_args_min_chars": 1200,
                        "frostshield_archive_tool_args_keep_tail_msgs": 24,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(fs_req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    fsbody = json.loads(resp.read().decode("utf-8"))
                    fsc = fsbody["shaping_config"]
                    self.assertTrue(fsc["frostshield_enabled"])
                    self.assertFalse(fsc["frostshield_ground_truth"])
                    self.assertFalse(fsc["frostshield_auto_slice_read"])
                    self.assertEqual(fsc["frostshield_checkpoint_keep_tail_msgs"], 12)
                    self.assertEqual(fsc["frostshield_checkpoint_min_chars"], 80_000)
                    self.assertEqual(fsc["frostshield_archive_tool_args_min_chars"], 1200)
                    self.assertEqual(fsc["frostshield_archive_tool_args_keep_tail_msgs"], 24)

                bad_fs = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"frostshield_checkpoint_keep_tail_msgs": 2}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx8:
                    urllib.request.urlopen(bad_fs, timeout=3)
                self.assertEqual(ctx8.exception.code, 400)

                # Regression: saving prompt_improve_model must return 200 (not drop connection with UnboundLocalError mcm)
                pm_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"prompt_improve_model": "byom/chatgpt/gpt-6-luna"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(pm_req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    pm_body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(pm_body["ok"])
                    self.assertEqual(pm_body["shaping_config"]["prompt_improve_model"], "byom/chatgpt/gpt-6-luna")

                bad_pm = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"prompt_improve_model": "   "}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx9:
                    urllib.request.urlopen(bad_pm, timeout=3)
                self.assertEqual(ctx9.exception.code, 400)

                # Regression: model_condense_mode validation and /api/epoch-memory route remain intact
                bad_mcm = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"model_condense_mode": "invalid_mode"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx10:
                    urllib.request.urlopen(bad_mcm, timeout=3)
                self.assertEqual(ctx10.exception.code, 400)

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/epoch-memory", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
            finally:
                server.shutdown()
                server.server_close()

    def test_dashboard_html_exposes_frostshield_controls(self) -> None:
        from frostbyte.dashboard import render_dashboard_html

        html = render_dashboard_html()
        for elem_id in (
            "btn-frostshield",
            "cfg-frostshield-preslim",
            "cfg-frostshield-ground-truth",
            "cfg-frostshield-arg-vault",
            "cfg-frostshield-auto-slice",
            "cfg-fs-cp-keep-tail",
            "cfg-fs-cp-min-chars",
            "cfg-fs-vault-min-chars",
            "cfg-fs-vault-keep-tail",
            "cfg-pin-system",
        ):
            self.assertIn(f'id="{elem_id}"', html)
        for removed_id in (
            "btn-compact",
            "cfg-compactor-priority",
            "cfg-compact-mode",
            "btn-idle-compact",
            "cfg-model-condense-enabled",
            "cfg-model-condense-mode",
        ):
            self.assertNotIn(f'id="{removed_id}"', html)
        # Regression: Head-Shot Log tab replaced Composer and retired Briefing + Scout controls
        self.assertIn("_headshotLogItems = Array.isArray(data.events) ? data.events : [];", html)
        self.assertIn('data-tab="headshot"', html)
        self.assertIn('id="sec-headshot"', html)
        for retired_id in ("sec-composer", "btn-pi-toggle", "pi-mode-select", "pi-model-select"):
            self.assertNotIn(f'id="{retired_id}"', html)
    def test_cache_drop_ignores_compaction_epoch_and_shrunk_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg = Config(data_dir=tmp)
            mitm_dir = tmp / "mitm"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            rows = [
                # Pre-compact steady cache
                {"ts": "2026-12-02T20:20:00Z", "model": "gemini-4-hydrogen", "messages": 220, "prompt_tokens": 86_000, "cached_tokens": 82_000, "compact_boundary": 180},
                # Real cache drop (same prompt size, cached_tokens=0) -> MUST count
                {"ts": "2026-12-02T20:20:10Z", "model": "gemini-4-hydrogen", "messages": 222, "prompt_tokens": 86_500, "cached_tokens": 0, "compact_boundary": 180},
                # Cache recovers
                {"ts": "2026-12-02T20:20:20Z", "model": "gemini-4-hydrogen", "messages": 224, "prompt_tokens": 88_000, "cached_tokens": 86_000, "compact_boundary": 180},
                # Intentional epoch compaction shrinks prompt & resets cached_tokens=0 -> NOT cache drop
                {"ts": "2026-12-02T20:21:00Z", "model": "gemini-4-hydrogen", "messages": 256, "prompt_tokens": 11_400, "cached_tokens": 0, "compacted": True, "compact_boundary": 255, "compact_new_epoch": True},
                # Post-compaction turn hits 9,385 / 12,751 (~74%) -> NOT cache drop
                {"ts": "2026-12-02T20:21:10Z", "model": "gemini-4-hydrogen", "messages": 258, "prompt_tokens": 12_751, "cached_tokens": 9_385, "compacted": True, "compact_boundary": 255, "compact_new_epoch": False},
                # Legacy shrunk prompt without compact_new_epoch flag -> NOT cache drop, resets baseline
                {"ts": "2026-12-02T20:22:00Z", "model": "gemini-4-hydrogen", "messages": 300, "prompt_tokens": 50_000, "cached_tokens": 45_000},
                {"ts": "2026-12-02T20:22:10Z", "model": "gemini-4-hydrogen", "messages": 302, "prompt_tokens": 11_000, "cached_tokens": 0},
                {"ts": "2026-12-02T20:22:20Z", "model": "gemini-4-hydrogen", "messages": 304, "prompt_tokens": 12_000, "cached_tokens": 10_500},
            ]
            (mitm_dir / "usage.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            metrics = collect_metrics(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            out_u = metrics["mitm"]["output_usage"]
            self.assertEqual(out_u["cache_drops"], 1)
            drops = [r["ts"] for r in out_u["recent"] if r["cache_drop"]]
            self.assertEqual(drops, ["2026-12-02T20:20:10Z"])

    def test_cache_drop_isolated_per_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg = Config(data_dir=tmp)
            mitm_dir = tmp / "mitm"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            rows = [
                {"ts": "2026-12-05T10:00:00Z", "model": "gemini-4-hydrogen", "context_config_hash": "sessA", "messages": 40, "prompt_tokens": 50_000, "cached_tokens": 45_000},
                # Different session starting fresh -> NOT a cache drop
                {"ts": "2026-12-05T10:00:10Z", "model": "gemini-4-hydrogen", "context_config_hash": "sessB", "messages": 10, "prompt_tokens": 40_000, "cached_tokens": 0},
                # Session A continues with cache intact -> NOT a cache drop
                {"ts": "2026-12-05T10:00:20Z", "model": "gemini-4-hydrogen", "context_config_hash": "sessA", "messages": 42, "prompt_tokens": 51_000, "cached_tokens": 46_000},
            ]
            (mitm_dir / "usage.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            metrics = collect_metrics(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            self.assertEqual(metrics["mitm"]["output_usage"]["cache_drops"], 0)
            self.assertEqual(metrics["mitm"]["output_usage"]["ttl_expired_turns"], 0)

    def test_ttl_expired_separated_from_cache_drop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg = Config(data_dir=tmp)
            mitm_dir = tmp / "mitm"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            rows = [
                # Turn 1: steady cache
                {"ts": "2026-12-11T15:07:57Z", "model": "gemini-4-hydrogen", "context_config_hash": "sess1", "messages": 624, "prompt_tokens": 70_000, "cached_tokens": 67_000},
                # Helper turn right before main turn must NOT reset main idle timer
                {"ts": "2026-12-11T15:15:14Z", "model": "gemini-2.5-flash-lite", "is_helper": True, "messages": 1, "prompt_tokens": 2_000, "cached_tokens": 0},
                # Turn 2: 437s idle (>= 240s) + cached_tokens=0 -> ttl_expired, NOT cache_drop
                {"ts": "2026-12-11T15:15:14Z", "model": "gemini-4-hydrogen", "context_config_hash": "sess1", "messages": 626, "prompt_tokens": 70_205, "cached_tokens": 0},
                # Turn 3: 5s later cache recovers
                {"ts": "2026-12-11T15:15:19Z", "model": "gemini-4-hydrogen", "context_config_hash": "sess1", "messages": 628, "prompt_tokens": 71_000, "cached_tokens": 68_000},
                # Turn 4: 15s later (< 240s) + cached_tokens=0 -> real cache_drop
                {"ts": "2026-12-11T15:15:34Z", "model": "gemini-4-hydrogen", "context_config_hash": "sess1", "messages": 630, "prompt_tokens": 72_000, "cached_tokens": 0},
                # Turn 5: 5s later recovers again
                {"ts": "2026-12-11T15:15:39Z", "model": "gemini-4-hydrogen", "context_config_hash": "sess1", "messages": 632, "prompt_tokens": 73_000, "cached_tokens": 70_000},
                # Turn 6: 300s idle (>= 240s) + partial cached_tokens > 0 (no explicit drop_reason) -> partial ttl_expired, NOT cache_drop
                {"ts": "2026-12-11T15:20:39Z", "model": "gemini-4-hydrogen", "context_config_hash": "sess1", "messages": 634, "prompt_tokens": 74_000, "cached_tokens": 10_000},
                # Turn 7: 300s idle (>= 240s) WITH local/explicit cache_drop_reason -> real cache_drop, NOT ttl_expired
                {"ts": "2026-12-11T15:25:39Z", "model": "gemini-4-hydrogen", "context_config_hash": "sess1", "messages": 636, "prompt_tokens": 75_000, "cached_tokens": 0, "cache_drop_reason": "system_changed"},
                # Turn 8: recovers
                {"ts": "2026-12-11T15:25:44Z", "model": "gemini-4-hydrogen", "context_config_hash": "sess1", "messages": 638, "prompt_tokens": 76_000, "cached_tokens": 73_000},
                # Turn 9: 299s idle (>= 240s) WITH upstream_eviction -> ttl_expired, NOT cache_drop
                {"ts": "2026-12-11T15:30:43Z", "model": "gemini-4-hydrogen", "context_config_hash": "sess1", "messages": 640, "prompt_tokens": 77_000, "cached_tokens": 0, "cache_drop_reason": "upstream_eviction"},
            ]
            (mitm_dir / "usage.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            metrics = collect_metrics(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            out_u = metrics["mitm"]["output_usage"]
            self.assertEqual(out_u["ttl_expired_turns"], 3)
            self.assertEqual(out_u["cache_drops"], 2)
            by_ts = {r["ts"]: r for r in out_u["recent"] if not r["is_helper"]}
            self.assertTrue(by_ts["2026-12-11T15:15:14Z"]["ttl_expired"])
            self.assertFalse(by_ts["2026-12-11T15:15:14Z"]["cache_drop"])
            self.assertEqual(by_ts["2026-12-11T15:15:14Z"]["idle_sec"], 437.0)
            self.assertFalse(by_ts["2026-12-11T15:15:34Z"]["ttl_expired"])
            self.assertTrue(by_ts["2026-12-11T15:15:34Z"]["cache_drop"])
            self.assertTrue(by_ts["2026-12-11T15:20:39Z"]["ttl_expired"])
            self.assertFalse(by_ts["2026-12-11T15:20:39Z"]["cache_drop"])
            self.assertFalse(by_ts["2026-12-11T15:25:39Z"]["ttl_expired"])
            self.assertTrue(by_ts["2026-12-11T15:25:39Z"]["cache_drop"])
            self.assertTrue(by_ts["2026-12-11T15:30:43Z"]["ttl_expired"])
            self.assertFalse(by_ts["2026-12-11T15:30:43Z"]["cache_drop"])
            self.assertEqual(out_u["upstream_cache_drops"], 0)

    def test_helium_idle_152s_classified_as_ttl_expired_not_upstream_drop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg = Config(data_dir=tmp / "data")
            mitm_dir = tmp / "mitm"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            rows = [
                {"ts": "2026-12-23T01:51:32Z", "model": "gemini-4-helium", "session_id": "s-hel", "prompt_tokens": 144_203, "cached_tokens": 141_600},
                {"ts": "2026-12-23T01:54:04Z", "model": "gemini-4-helium", "session_id": "s-hel", "prompt_tokens": 146_504, "cached_tokens": 0, "cache_drop_reason": "upstream_eviction", "wire_identical": True},
            ]
            (mitm_dir / "usage.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            metrics = collect_metrics(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            out_u = metrics["mitm"]["output_usage"]
            self.assertEqual(out_u["ttl_expired_turns"], 1)
            self.assertEqual(out_u["cache_drops"], 0)
            self.assertEqual(out_u["upstream_cache_drops"], 0)

    def test_helium_idle_expiry_compact_classified_as_ttl_expired(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg = Config(data_dir=tmp / "data")
            mitm_dir = tmp / "mitm"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            rows = [
                {"ts": "2026-12-23T09:29:04Z", "model": "gemini-4-helium", "session_id": "s-exp", "prompt_tokens": 31_040, "cached_tokens": 28_676},
                {"ts": "2026-12-23T09:31:02Z", "model": "gemini-4-helium", "session_id": "s-exp", "prompt_tokens": 26_909, "cached_tokens": 0, "cache_drop_reason": "msg[5]_expiry_compact"},
            ]
            (mitm_dir / "usage.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            metrics = collect_metrics(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            out_u = metrics["mitm"]["output_usage"]
            self.assertEqual(out_u["ttl_expired_turns"], 1)
            self.assertEqual(out_u["cache_drops"], 0)

    def test_dashboard_html_renders_ttl_expired_pill(self) -> None:
        from frostbyte.dashboard import render_dashboard_html

        html = render_dashboard_html()
        self.assertIn("r.ttl_expired", html)
        self.assertIn("ttl expired", html)
        self.assertIn("ttl_expired_turns", html)
        self.assertIn(".pill.muted", html)

    def test_cache_drop_isolated_by_session_id_and_tracks_upstream_vs_local(self) -> None:
        from frostbyte.dashboard import render_dashboard_html

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg = Config(data_dir=tmp)
            mitm_dir = tmp / "mitm"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            rows = [
                # Two distinct sessions sharing the same context_config_hash, differentiated only by session_id
                {"ts": "2026-12-15T09:58:00Z", "model": "gemini-4-hydrogen", "session_id": "sess-1", "context_config_hash": "shared-cfg", "messages": 20, "prompt_tokens": 50_000, "cached_tokens": 45_000},
                {"ts": "2026-12-15T09:58:05Z", "model": "gemini-4-hydrogen", "session_id": "sess-2", "context_config_hash": "shared-cfg", "messages": 10, "prompt_tokens": 42_000, "cached_tokens": 0},
                # Upstream drop in sess-1
                {"ts": "2026-12-15T09:58:10Z", "model": "gemini-4-hydrogen", "session_id": "sess-1", "context_config_hash": "shared-cfg", "messages": 22, "prompt_tokens": 52_000, "cached_tokens": 0, "cache_drop_reason": "upstream_eviction"},
                # Recovers then local mutation drop in sess-1
                {"ts": "2026-12-15T09:58:15Z", "model": "gemini-4-hydrogen", "session_id": "sess-1", "context_config_hash": "shared-cfg", "messages": 24, "prompt_tokens": 54_000, "cached_tokens": 51_998},
                {"ts": "2026-12-15T09:58:20Z", "model": "gemini-4-hydrogen", "session_id": "sess-1", "context_config_hash": "shared-cfg", "messages": 26, "prompt_tokens": 56_000, "cached_tokens": 0, "cache_drop_reason": "msg[2]_changed"},
            ]
            (mitm_dir / "usage.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            metrics = collect_metrics(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            out_u = metrics["mitm"]["output_usage"]
            self.assertEqual(out_u["cache_drops"], 2)
            self.assertEqual(out_u["upstream_cache_drops"], 1)
            self.assertEqual(out_u["local_cache_drops"], 1)
            html = render_dashboard_html()
            self.assertIn("cache drop · upstream", html)
            self.assertIn("upstream_cache_drops", html)

    def test_shaping_relocate_dynamic_sys_tags_toggle_and_cache_diffs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = Config(data_dir=tmp_path / "data")
            mitm_dir = tmp_path / "mitm"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            (mitm_dir / "prompt_catalog.json").write_text(
                json.dumps(
                    {
                        "updated_at": "2026-12-03T19:00:00Z",
                        "model": "gemini-4",
                        "components": [],
                        "cache_diffs": [
                            {"ts": "2026-12-03T19:00:00Z", "model": "gemini-4", "summary": "sys:aaaa->bbbb"}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, mitm_dir=mitm_dir, mitm_port=59999))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"relocate_dynamic_sys_tags": False}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as resp:
                    status = resp.status
                    data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(status, 200)
                self.assertFalse(data["shaping_config"]["relocate_dynamic_sys_tags"])

                bad_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"relocate_dynamic_sys_tags": "yes"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_req, timeout=3)
                self.assertEqual(ctx.exception.code, 400)

                metrics = collect_metrics(cfg, mitm_dir=mitm_dir, mitm_port=59999)
                self.assertEqual(len(metrics["mitm"]["prompt_catalog"]["cache_diffs"]), 1)
            finally:
                server.shutdown()
                server.server_close()

    def test_dashboard_exposes_antigravity_5h_and_1w_quota_meters(self) -> None:
        from frostbyte.dashboard import render_dashboard_html
        from frostbyte.mitm_telemetry import save_quota_state

        html = render_dashboard_html()
        for elem_id in (
            "sec-quota",
            "quota-5h-val",
            "quota-5h-fill",
            "quota-5h-reset",
            "quota-1w-val",
            "quota-1w-fill",
            "quota-1w-reset",
            "quota-buckets-list",
            "renderQuotaMeters",
        ):
            self.assertIn(elem_id, html)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = Config(data_dir=tmp_path / "data")
            mitm_dir = tmp_path / "mitm"
            save_quota_state(
                mitm_dir,
                {
                    "updated_at": "2026-12-03T16:30:00+00:00",
                    "sources_seen": ["retrieveUserQuotaSummary", "loadCodeAssist"],
                    "tier": {"id": "pro", "name": "Google AI Pro", "credits_remaining": 500.0},
                    "five_hour": {"available": True, "remaining_pct": 72.5, "used_pct": 27.5, "reset_at": "2026-12-03T20:00:00Z", "label": "Gemini"},
                    "one_week": {"available": True, "remaining_pct": 91.0, "used_pct": 9.0, "reset_at": "2026-12-09T00:00:00Z", "label": "Weekly"},
                    "groups": [],
                    "models": [],
                },
            )
            metrics = collect_metrics(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            q = metrics["mitm"]["quota"]
            self.assertEqual(q["five_hour"]["remaining_pct"], 72.5)
            self.assertEqual(q["one_week"]["remaining_pct"], 91.0)
            self.assertEqual(q["tier"]["name"], "Google AI Pro")

    def test_quota_auth_capture_and_active_refresh(self) -> None:
        import asyncio
        import io
        from unittest.mock import patch
        from frostbyte.mitm_pipeline import MitmPipeline
        from frostbyte.quota_tracker import load_quota_auth, refresh_antigravity_quota

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = Config(data_dir=tmp_path / "data")
            mitm_dir = tmp_path / "mitm"
            pipeline = MitmPipeline(mitm_dir=mitm_dir)

            asyncio.run(
                pipeline.process_request(
                    host="daily-cloudcode-pa.googleapis.com",
                    path="/v1internal:generateContent",
                    method="POST",
                    headers={
                        "authorization": "Bearer secret-tok-123",
                        "content-type": "application/json",
                        "user-agent": "Antigravity/1.0",
                    },
                    raw_text=json.dumps({
                        "project": "my-proj-42",
                        "request": {"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
                    }),
                )
            )
            auth = load_quota_auth(mitm_dir)
            self.assertEqual(auth["host"], "daily-cloudcode-pa.googleapis.com")
            self.assertEqual(auth["authorization"], "Bearer secret-tok-123")
            self.assertEqual(auth["project"], "my-proj-42")

            metrics = collect_metrics(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            self.assertTrue(metrics["mitm"]["quota_refresh_available"])
            self.assertNotIn("secret-tok-123", json.dumps(metrics))

            class _FakeResp:
                def __init__(self, body: dict) -> None:
                    self.status = 200
                    self._buf = io.BytesIO(json.dumps(body).encode("utf-8"))

                def read(self) -> bytes:
                    return self._buf.read()

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            class _FakeOpener:
                def open(self, req, timeout=6.0):
                    self.last_url = req.full_url
                    if "retrieveUserQuotaSummary" in req.full_url:
                        return _FakeResp({
                            "groups": [{
                                "groupName": "Gemini",
                                "buckets": [{
                                    "bucketId": "g-5h",
                                    "displayName": "Gemini 5h",
                                    "remainingFraction": 0.85,
                                    "resetTime": "2099-01-01T05:00:00Z",
                                }],
                            }]
                        })
                    return _FakeResp({"models": {}})

            res = refresh_antigravity_quota(mitm_dir, opener=_FakeOpener())
            self.assertTrue(res["ok"])
            self.assertIn("/v1internal:retrieveUserQuotaSummary", res["refreshed_endpoints"])
            self.assertEqual(res["quota"]["five_hour"]["remaining_pct"], 85.0)

    def test_post_api_quota_refresh_endpoint(self) -> None:
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer
        from unittest.mock import patch
        from frostbyte.dashboard import make_handler, render_dashboard_html
        from frostbyte.quota_tracker import save_quota_auth

        self.assertIn("btn-quota-refresh", render_dashboard_html())
        self.assertIn("/api/quota/refresh", render_dashboard_html())

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = Config(data_dir=tmp_path / "data")
            mitm_dir = tmp_path / "mitm"
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, mitm_dir=mitm_dir, mitm_port=59999))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/quota/refresh", data=b"", method="POST")
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 409)

                save_quota_auth(mitm_dir, {"host": "daily-cloudcode-pa.googleapis.com", "authorization": "Bearer x"})
                fake_res = {"ok": True, "quota": {"five_hour": {"remaining_pct": 90.0}}, "refreshed_endpoints": ["/v1internal:retrieveUserQuotaSummary"]}
                with patch("frostbyte.dashboard.refresh_antigravity_quota", return_value=fake_res):
                    req2 = urllib.request.Request(f"http://127.0.0.1:{port}/api/quota/refresh", data=b"", method="POST")
                    with urllib.request.urlopen(req2, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        body = json.loads(resp.read().decode("utf-8"))
                        self.assertTrue(body["ok"])
                        self.assertEqual(body["quota"]["five_hour"]["remaining_pct"], 90.0)
            finally:
                server.shutdown()
                server.server_close()

    def test_quota_history_persists_across_restarts_and_computes_first_hour(self) -> None:
        from datetime import datetime, timezone
        from frostbyte.dashboard import render_dashboard_html
        from frostbyte.quota_tracker import (
            load_quota_history,
            save_quota_state,
            summarize_quota_history,
        )

        html = render_dashboard_html()
        for elem_id in (
            "panel-quota-history",
            "quota-history-svg",
            "qh-first-hour",
            "qh-tooltip",
            "qh-tog-5h",
            "qh-tog-1w",
            "qh-tog-proj",
            "setQuotaChartOpt",
            "toggleQuotaSeries",
            "renderQuotaHistory",
        ):
            self.assertIn(elem_id, html)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = Config(data_dir=tmp_path / "data")
            mitm_dir = tmp_path / "mitm"
            reset_at = "2026-12-04T15:00:00+00:00"  # window_start = 10:00:00Z

            # Simulate snapshots across a laptop sleep gap (10:50 -> 11:30)
            for ts, rem_5h, rem_1w in (
                ("2026-12-04T10:15:00+00:00", 92.0, 88.0),
                ("2026-12-04T10:50:00+00:00", 78.0, 87.5),
                ("2026-12-04T11:30:00+00:00", 72.0, 87.0),
                ("2026-12-04T12:30:00+00:00", 60.0, 86.0),
            ):
                save_quota_state(
                    mitm_dir,
                    {
                        "updated_at": ts,
                        "five_hour": {"available": True, "remaining_pct": rem_5h, "used_pct": 100.0 - rem_5h, "reset_at": reset_at},
                        "one_week": {"available": True, "remaining_pct": rem_1w, "used_pct": 100.0 - rem_1w, "reset_at": "2026-12-10T00:00:00Z"},
                        "tier": {"credits_remaining": None},
                    },
                )

            hist = load_quota_history(mitm_dir)
            self.assertEqual(len(hist), 4)

            now_dt = datetime(2026, 12, 4, 12, 30, 0, tzinfo=timezone.utc)
            summary = summarize_quota_history(
                hist,
                {"five_hour": {"remaining_pct": 60.0, "reset_at": reset_at}},
                now_ts=now_dt,
            )
            self.assertEqual(summary["count"], 4)
            self.assertTrue(summary["first_hour_after_reset"]["available"])
            # 100 - 78.0 = 22.0% used in first hour [10:00, 11:00]
            self.assertEqual(summary["first_hour_after_reset"]["used_pct"], 22.0)
            self.assertFalse(summary["first_hour_after_reset"]["ongoing"])
            # Last 1h: 11:30 (72%) -> 12:30 (60%) = 12.0%
            self.assertEqual(summary["last_1h_used_pct"], 12.0)
            # 40% used over 2.5h = 16.0%/hr
            self.assertEqual(summary["since_reset"]["burn_rate_per_hour"], 16.0)
            # Offline gap detected between 10:50 and 11:30 (40 min)
            self.assertEqual(summary["points"][2]["gap_minutes"], 40.0)

            metrics = collect_metrics(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            self.assertEqual(metrics["mitm"]["quota_history"]["count"], 4)

    def test_idle_compact_and_prune_idle_skills(self) -> None:
        from frostbyte.epoch_compactor import build_compaction_pair, prune_idle_skill_messages
        from frostbyte.generation_shaper import default_shaping_config

        cfg_defaults = default_shaping_config()
        self.assertTrue(cfg_defaults["prune_idle_skills"])

        msgs = [
            {
                "role": "model",
                "parts": [
                    {"functionCall": {"id": "c1", "name": "read_file", "args": {"Path": "C:/skills/caveman/SKILL.md"}}},
                    {"functionCall": {"id": "c2", "name": "read_file", "args": {"Path": "C:/skills/plugin/SKILL.md"}}},
                ],
            },
            {
                "role": "user",
                "parts": [
                    {"functionResponse": {"id": "c1", "name": "read_file", "response": {"output": "x" * 600}}},
                    {"functionResponse": {"id": "c2", "name": "read_file", "response": {"output": "y" * 600}}},
                ],
            },
            {"role": "user", "parts": [{"text": "Let's work on the plugin manifest now."}]},
            {"role": "model", "parts": [{"text": "Updating plugin manifest."}]},
        ]
        pruned, names = prune_idle_skill_messages(msgs)
        self.assertEqual(names, ["caveman"])
        resp_parts = pruned[1]["parts"]
        self.assertIn("Pruned idle skill 'caveman'", resp_parts[0]["functionResponse"]["response"]["output"])
        self.assertEqual(resp_parts[1]["functionResponse"]["response"]["output"], "y" * 600)

        pair_pruned, _ = build_compaction_pair(msgs, prune_idle_skills=True)
        pair_kept, _ = build_compaction_pair(msgs, prune_idle_skills=False)
        self.assertNotIn("caveman/SKILL.md", pair_pruned[0]["parts"][0]["text"])
        self.assertIn("caveman/SKILL.md", pair_kept[0]["parts"][0]["text"])

        with tempfile.TemporaryDirectory() as tmp_str:
            cfg, mitm_dir = self._seed_data(Path(tmp_str))
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, mitm_dir=mitm_dir, mitm_port=59999))
            port = server.server_port
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"idle_compact_ttl_sec": 0, "prune_idle_skills": False}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(body["shaping_config"]["idle_compact_ttl_sec"], 0)
                    self.assertFalse(body["shaping_config"]["prune_idle_skills"])
            finally:
                server.shutdown()
                server.server_close()

    def test_provider_breakdown_gemini_vs_codex(self) -> None:
        from frostbyte.dashboard import render_dashboard_html

        with tempfile.TemporaryDirectory() as tmp_str:
            cfg, mitm_dir = self._seed_data(Path(tmp_str))
            with (mitm_dir / "ledger.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps({
                        "ts": "2026-12-10T09:17:30Z",
                        "host": "chatgpt.com",
                        "path": "/backend-api/codex/responses",
                        "messages": 225,
                        "boundary": 217,
                        "fresh": True,
                        "extended": False,
                        "raw_chars": 400000,
                        "out_chars": 280000,
                    })
                    + "\n"
                )
            with (mitm_dir / "usage.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps({
                        "ts": "2026-12-10T09:17:34Z",
                        "host": "chatgpt.com",
                        "path": "/backend-api/codex/responses",
                        "model": "gpt-6.2-sol",
                        "messages": 225,
                        "status_code": 200,
                        "elapsed_ms": 3344,
                        "turn_kind": "reasoning",
                        "prompt_tokens": 80000,
                        "cached_tokens": 72000,
                        "candidates_tokens": 200,
                        "thoughts_tokens": 100,
                        "output_tokens": 300,
                        "total_tokens": 80300,
                    })
                    + "\n"
                )

            metrics = collect_metrics(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            by_prov = metrics["mitm"]["by_provider"]
            self.assertIn("gemini", by_prov)
            self.assertIn("codex", by_prov)

            codex = by_prov["codex"]
            self.assertEqual(codex["requests"], 1)
            self.assertEqual(codex["chars_saved"], 120000)
            self.assertEqual(codex["est_tokens_saved"], 30000)
            self.assertEqual(codex["turns"], 1)
            self.assertEqual(codex["main_turns"], 1)
            self.assertEqual(codex["prompt_tokens"], 80000)
            self.assertEqual(codex["cached_tokens"], 72000)
            self.assertEqual(codex["uncached_tokens"], 8000)
            self.assertEqual(codex["output_tokens"], 300)
            self.assertEqual(codex["cache_hit_pct"], 90.0)
            self.assertEqual(codex["models"], ["gpt-6.2-sol"])

            gemini = by_prov["gemini"]
            self.assertEqual(gemini["requests"], 1)
            self.assertEqual(gemini["chars_saved"], 32000)
            self.assertGreaterEqual(gemini["turns"], 2)
            self.assertIn("gemini-4-hydrogen", gemini["models"])

            self.assertEqual(metrics["mitm"]["recent"][0]["provider"], "codex")
            self.assertEqual(metrics["mitm"]["output_usage"]["recent"][0]["provider"], "codex")

            html = render_dashboard_html()
            self.assertIn("prov-gemini-mitm", html)
            self.assertIn("prov-codex-mitm", html)
            self.assertIn("u-prov-gemini", html)
            self.assertIn("u-prov-codex", html)
            self.assertIn("setUsageProvider", html)

    def test_codex_llm_helper_dropdown_and_shaping_api(self) -> None:
        from frostbyte.dashboard import render_dashboard_html

        html = render_dashboard_html()
        for expected in (
            'id="cfg-codex-chain-enabled"',
            'id="cfg-codex-chain-llm-enabled"',
            'id="cfg-codex-chain-summary-model"',
            'id="cfg-codex-chain-summary-custom"',
            'id="cfg-codex-chain-token-threshold"',
            'id="cfg-codex-chain-min-turns"',
            'value="gpt-5.4-mini"',
            'value="gpt-5.1-codex-mini"',
            'value="gpt-4.1-mini"',
            'value="gpt-6-luna"',
            'value="__custom__"',
        ):
            self.assertIn(expected, html)

        with tempfile.TemporaryDirectory() as tmp:
            cfg, mitm_dir = self._seed_data(Path(tmp))
            handler = make_handler(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            port = server.server_port
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps(
                        {
                            "codex_chain_reset_enabled": True,
                            "codex_chain_reset_llm_enabled": False,
                            "codex_chain_reset_summary_model": "gpt-5.1-codex-mini",
                            "codex_chain_reset_token_threshold": 95000,
                            "codex_chain_reset_min_delta_turns": 16,
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                    sc = body["shaping_config"]
                    self.assertTrue(sc["codex_chain_reset_enabled"])
                    self.assertFalse(sc["codex_chain_reset_llm_enabled"])
                    self.assertEqual(sc["codex_chain_reset_summary_model"], "gpt-5.1-codex-mini")
                    self.assertEqual(sc["codex_chain_reset_token_threshold"], 95000)
                    self.assertEqual(sc["codex_chain_reset_min_delta_turns"], 16)

                bad_model = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"codex_chain_reset_summary_model": "   "}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_model:
                    urllib.request.urlopen(bad_model, timeout=3)
                self.assertEqual(ctx_model.exception.code, 400)

                bad_thresh = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"codex_chain_reset_token_threshold": 5000}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_thresh:
                    urllib.request.urlopen(bad_thresh, timeout=3)
                self.assertEqual(ctx_thresh.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()

    def test_shaping_prefix_change_warns_on_active_fat_session(self) -> None:
        import time
        with tempfile.TemporaryDirectory() as tmp_str:
            cfg, mitm_dir = self._seed_data(Path(tmp_str))
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            (mitm_dir / "usage.jsonl").write_text(
                json.dumps({
                    "ts": now_iso,
                    "session_id": "fat_sess_1",
                    "model": "gemini-4-hydrogen",
                    "prompt_tokens": 95000,
                    "cached_tokens": 90000,
                    "turn_kind": "routine_tool",
                }) + "\n",
                encoding="utf-8",
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, mitm_dir=mitm_dir, mitm_port=59999))
            port = server.server_port
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shaping",
                    data=json.dumps({"disabled_prompt_components": ["skill:demo"]}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertIn("cache_warning", body)
                    self.assertEqual(body["cache_warning"]["max_prompt_tokens"], 95000)
                    self.assertTrue(body["cache_warning"]["deferred"])
                    self.assertIn("disabled_prompt_components", body["cache_warning"]["changed_keys"])
            finally:
                server.shutdown()
                server.server_close()

    def test_office_state_and_collab_status_round_trip(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp_str:
            cfg, mitm_dir = self._seed_data(Path(tmp_str))
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, mitm_dir=mitm_dir, mitm_port=59999))
            port = server.server_port
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                # HTML includes the 3D office tab; collab status/budget APIs answer.
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as resp:
                    html_txt = resp.read().decode("utf-8")
                self.assertIn('data-tab="office3d"', html_txt)
                self.assertIn("sec-office3d", html_txt)
                self.assertIn("initOffice3d", html_txt)
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/collab/status", timeout=3) as resp:
                    st = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(st["ok"])
                self.assertIn("stats", st)
                self.assertIn("boards", st)
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/collab/budget", timeout=3) as resp:
                    budget = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(budget["ok"])

                # /api/office-state returns telemetry-driven states, locations, and active_handover
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/office-state", timeout=3) as resp:
                    off_body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(off_body["ok"])
                self.assertIn("agents", off_body)
                self.assertIn("telemetry", off_body)
                self.assertIn("proxy_port", off_body["telemetry"])
                self.assertIn("active_handover", off_body)
                self.assertEqual(set(off_body["agents"].keys()), {"boss", "main_ide", "helper", "challenger"})
                for ag in off_body["agents"].values():
                    self.assertIn("location", ag)
                self.assertIn(off_body["agents"]["challenger"]["state"], ("disconnected", "standby", "reviewing", "verdict_sent"))
                self.assertIn("Workshop", html_txt)
                self.assertIn("active_handover", html_txt)
                self.assertIn("rest_room", html_txt)
                self.assertIn("file_cabinet", html_txt)
                self.assertIn("office3d-telemetry-bar", html_txt)
                self.assertIn("office3d-sound-btn", html_txt)
                self.assertIn("toggleOffice3dSound", html_txt)
                self.assertIn("_addDoorway", html_txt)
                self.assertIn("_createLiveCanvasScreen", html_txt)
                self.assertNotIn("Helper LLM (flash-lite)", html_txt)

                # Pre-restart / stale historical events must start clean at standby/idle in rest_room (no stale handover or bubbles)
                import time as _time
                from frostbyte import dashboard as _dash_mod
                with patch.object(_dash_mod, "_SERVER_STARTED_AT", _time.time() + 60.0):
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/office-state", timeout=3) as resp:
                        boot_off = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(boot_off["agents"]["boss"]["location"], "boss_room")
                self.assertEqual(boot_off["agents"]["main_ide"]["state"], "idle")
                self.assertEqual(boot_off["agents"]["main_ide"]["location"], "rest_room")
                self.assertEqual(boot_off["agents"]["main_ide"]["bubble"], "Standby · Relaxing")
                self.assertEqual(boot_off["agents"]["main_ide"]["model"], "gemini-4-hydrogen")
                self.assertEqual(boot_off["agents"]["main_ide"]["tokens_total"], 20360)
                self.assertEqual(boot_off["agents"]["main_ide"]["cache_ratio"], 0.2)
                self.assertEqual(boot_off["agents"]["helper"]["model"], "gemini-3.5-flash-lite")
                self.assertEqual(boot_off["telemetry"]["proxy_port"], 59999)
                self.assertEqual(boot_off["agents"]["helper"]["state"], "idle")
                self.assertEqual(boot_off["agents"]["helper"]["location"], "rest_room")
                self.assertEqual(boot_off["agents"]["helper"]["bubble"], "Standby · Ready")
                self.assertEqual(boot_off["agents"]["main_ide"]["rest_activity"], "lounge")
                self.assertEqual(boot_off["agents"]["main_ide"]["idle_seconds"], 0.0)
                self.assertFalse(boot_off["active_handover"]["active"])

                # Prolonged idle (>18s) triggers realistic bored rest_activity (desk_check/coffee/notes) while keeping state='idle'
                with patch.object(_dash_mod, "_SERVER_STARTED_AT", _time.time() - 25.0):
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/office-state", timeout=3) as resp:
                        bored_off = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(bored_off["agents"]["main_ide"]["state"], "idle")
                self.assertEqual(bored_off["agents"]["main_ide"]["rest_activity"], "desk_check")
                self.assertGreaterEqual(bored_off["agents"]["main_ide"]["idle_seconds"], 24.0)

                # Fresh verified test completion triggers Boss presentation/report in boss_room
                from datetime import datetime, timezone
                from frostbyte import collab_blackboard
                rep_dir = Path(tmp_str) / "collab_report"
                rep_iso = datetime.fromtimestamp(_time.time() - 8.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                collab_blackboard.update_blackboard(
                    "report_sess",
                    {
                        "last_test_summary": {
                            "command": "pytest -q",
                            "exit_code": 0,
                            "verified": True,
                            "summary": "56 passed",
                            "updated_at_iso": rep_iso,
                        },
                    },
                    base_dir=rep_dir,
                )
                with patch("frostbyte.dashboard._collab_base_dir", return_value=rep_dir), patch.object(_dash_mod, "_SERVER_STARTED_AT", _time.time() - 30.0):
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/office-state", timeout=3) as resp:
                        rep_off = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(rep_off["agents"]["main_ide"]["state"], "reporting")
                self.assertEqual(rep_off["agents"]["main_ide"]["location"], "boss_room")
                self.assertEqual(rep_off["agents"]["boss"]["state"], "reviewing_report")
                self.assertTrue(rep_off["active_handover"]["active"])
                self.assertEqual(rep_off["active_handover"]["to"], "boss")
                self.assertEqual(rep_off["active_handover"]["kind"], "report_presentation")

            finally:
                server.shutdown()
                server.server_close()

    def test_non_200_zero_token_turn_not_counted_as_cache_drop(self) -> None:
        import os
        from unittest.mock import patch
        from frostbyte.config import Config
        from frostbyte.dashboard import collect_metrics

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            cfg = Config(data_dir=tp / "data")
            mitm_dir = tp / "mitm"
            mitm_dir.mkdir(parents=True)
            usage_path = mitm_dir / "usage.jsonl"
            events = [
                {
                    "ts": "2026-12-14T21:57:29Z",
                    "host": "daily-cloudcode-pa.googleapis.com",
                    "path": "/v1internal:streamGenerateContent",
                    "model": "gemini-4-hydrogen",
                    "status_code": 200,
                    "session_key": "s1",
                    "prompt_tokens": 135214,
                    "cached_tokens": 132877,
                    "candidates_tokens": 1484,
                    "thoughts_tokens": 89,
                    "output_tokens": 1573,
                    "total_tokens": 136787,
                },
                {
                    "ts": "2026-12-14T21:57:35Z",
                    "host": "daily-cloudcode-pa.googleapis.com",
                    "path": "/v1internal:streamGenerateContent",
                    "model": "gemini-4-hydrogen-medium",
                    "status_code": 503,
                    "session_key": "s1",
                    "prompt_tokens": 0,
                    "cached_tokens": 0,
                    "candidates_tokens": 0,
                    "thoughts_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                },
            ]
            usage_path.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

            metrics = collect_metrics(cfg, mitm_dir=mitm_dir)

            ou = metrics["mitm"]["output_usage"]
            self.assertEqual(ou["cache_drops"], 0)
            self.assertEqual(ou["http_errors"], 1)
            self.assertEqual(ou["upstream_errors"], 0)
            self.assertFalse(any(r.get("cache_drop") for r in ou["recent"]))

    def test_collect_metrics_counts_upstream_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg = Config(data_dir=base)
            mitm_dir = base / "mitm"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            (mitm_dir / "debug.jsonl").write_text(
                "18:36:44 GET aicode.googleapis.com/v1alpha:fetchConfig :: UPSTREAM-ERROR status=0 err=Client disconnected.\n",
                encoding="utf-8",
            )
            (mitm_dir / "usage.jsonl").write_text(
                json.dumps(
                    {
                        "ts": "2026-12-15T11:36:44Z",
                        "host": "daily-cloudcode-pa.googleapis.com",
                        "path": "/v1internal:streamGenerateContent",
                        "model": "gemini-4-hydrogen",
                        "status_code": 0,
                        "error": "Server disconnected",
                        "prompt_tokens": None,
                        "cached_tokens": None,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            metrics = collect_metrics(cfg, mitm_dir=mitm_dir)
            ou = metrics["mitm"]["output_usage"]
            self.assertEqual(ou["upstream_errors"], 1)
            self.assertEqual(ou["debug_upstream_errors"], 1)

    def test_read_jsonl_incremental_cache_append_and_truncate(self) -> None:
        from frostbyte.dashboard import _read_jsonl

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "usage.jsonl"
            p.write_text('{"n": 1}\n{"n": 2}\n', encoding="utf-8")
            self.assertEqual(_read_jsonl(p), [{"n": 1}, {"n": 2}])
            with p.open("a", encoding="utf-8") as fh:
                fh.write('{"n": 3}\n')
            self.assertEqual(_read_jsonl(p), [{"n": 1}, {"n": 2}, {"n": 3}])
            # Overwrite with smaller content forces full re-read
            p.write_text('{"n": 99}\n', encoding="utf-8")
            self.assertEqual(_read_jsonl(p), [{"n": 99}])

    def test_by_provider_exposes_cache_drops_and_incremental_collect_metrics(self) -> None:
        from frostbyte.config import Config
        from frostbyte.dashboard import collect_metrics

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg = Config(data_dir=base)
            mitm_dir = base / "mitm"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            rows = [
                {"ts": "2026-12-15T10:00:00Z", "model": "gemini-4-hydrogen", "session_id": "s1", "prompt_tokens": 50_000, "cached_tokens": 45_000},
                {"ts": "2026-12-15T10:00:10Z", "model": "gemini-4-hydrogen", "session_id": "s1", "prompt_tokens": 52_000, "cached_tokens": 0, "cache_drop_reason": "upstream_eviction"},
                {"ts": "2026-12-15T10:00:20Z", "model": "gemini-4-hydrogen", "session_id": "s1", "prompt_tokens": 54_000, "cached_tokens": 51_000},
                {"ts": "2026-12-15T10:00:30Z", "model": "gemini-4-hydrogen", "session_id": "s1", "prompt_tokens": 56_000, "cached_tokens": 0, "cache_drop_reason": "msg[2]_changed"},
                {"ts": "2026-12-15T10:01:00Z", "host": "chatgpt.com", "model": "gpt-6.2-sol", "session_id": "c1", "prompt_tokens": 60_000, "cached_tokens": 55_000},
                {"ts": "2026-12-15T10:01:10Z", "host": "chatgpt.com", "model": "gpt-6.2-sol", "session_id": "c1", "prompt_tokens": 62_000, "cached_tokens": 0, "cache_drop_reason": "local_prefix"},
            ]
            usage_p = mitm_dir / "usage.jsonl"
            usage_p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

            m1 = collect_metrics(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            gp = m1["mitm"]["by_provider"]["gemini"]
            cp = m1["mitm"]["by_provider"]["codex"]
            self.assertEqual(gp["cache_drops"], 2)
            self.assertEqual(gp["upstream_cache_drops"], 1)
            self.assertEqual(gp["local_cache_drops"], 1)
            self.assertEqual(cp["cache_drops"], 1)
            self.assertEqual(cp["upstream_cache_drops"], 0)
            self.assertEqual(cp["local_cache_drops"], 1)

            # Append 1 codex upstream drop and verify incremental cache updates accurately
            with usage_p.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"ts": "2026-12-15T10:01:20Z", "host": "chatgpt.com", "model": "gpt-6.2-sol", "session_id": "c1", "prompt_tokens": 64_000, "cached_tokens": 60_000}) + "\n")
                fh.write(json.dumps({"ts": "2026-12-15T10:01:30Z", "host": "chatgpt.com", "model": "gpt-6.2-sol", "session_id": "c1", "prompt_tokens": 66_000, "cached_tokens": 0, "cache_drop_reason": "upstream_eviction"}) + "\n")

            m2 = collect_metrics(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            cp2 = m2["mitm"]["by_provider"]["codex"]
            self.assertEqual(cp2["cache_drops"], 2)
            self.assertEqual(cp2["upstream_cache_drops"], 1)
            self.assertEqual(cp2["local_cache_drops"], 1)
            self.assertEqual(m2["mitm"]["output_usage"]["cache_drops"], 4)
            self.assertEqual(m2["mitm"]["output_usage"]["upstream_cache_drops"], 2)
            self.assertEqual(m2["mitm"]["output_usage"]["local_cache_drops"], 2)

    def test_upstream_replica_drift_and_peak_baseline_preservation(self) -> None:
        from frostbyte.config import Config
        from frostbyte.dashboard import collect_metrics, render_dashboard_html

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg = Config(data_dir=base)
            mitm_dir = base / "mitm"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            rows = [
                # Turn 1: Pool A warm (60,406 prompt tokens)
                {"ts": "2026-12-15T13:57:49Z", "model": "gemini-4-hydrogen", "session_id": "s1", "prompt_tokens": 60_406, "cached_tokens": 56_188},
                # Turn 2: Pool A climbs to 129,138 cached
                {"ts": "2026-12-15T14:02:26Z", "model": "gemini-4-hydrogen", "session_id": "s1", "prompt_tokens": 132_357, "cached_tokens": 129_138},
                # Turn 3: Pool B returns stale snapshot (60,404 == 60,406 - 2), logged as upstream_eviction -> reclassified to upstream_replica_drift
                {"ts": "2026-12-15T14:02:32Z", "model": "gemini-4-hydrogen", "session_id": "s1", "prompt_tokens": 133_632, "cached_tokens": 60_404, "cache_drop_reason": "upstream_eviction"},
                # Turn 4: Subsequent miss (0) after Pool-B drift still detects drop against preserved Pool-A peak (129,138)
                {"ts": "2026-12-15T14:02:36Z", "model": "gemini-4-hydrogen", "session_id": "s1", "prompt_tokens": 134_000, "cached_tokens": 0, "cache_drop_reason": "upstream_eviction"},
            ]
            (mitm_dir / "usage.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            metrics = collect_metrics(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            out_u = metrics["mitm"]["output_usage"]
            self.assertEqual(out_u["cache_drops"], 2)
            self.assertEqual(out_u["upstream_cache_drops"], 2)
            self.assertEqual(out_u["replica_drift_drops"], 1)
            self.assertEqual(out_u["local_cache_drops"], 0)
            by_ts = {r["ts"]: r for r in out_u["recent"]}
            self.assertEqual(by_ts["2026-12-15T14:02:32Z"]["cache_drop_reason"], "upstream_replica_drift")
            self.assertTrue(by_ts["2026-12-15T14:02:32Z"]["replica_drift"])
            html = render_dashboard_html()
            self.assertIn("upstream_replica_drift", html)
            self.assertIn("replica_drift_drops", html)

    def test_cache_resilience_report_and_http_endpoint(self) -> None:
        from frostbyte.dashboard import build_cache_resilience_report, render_dashboard_html

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg = Config(data_dir=tmp)
            mitm_dir = tmp / "mitm"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            rows = [
                # Session 1 (gemini-4-helium): warm -> 135s drop with companion auth_changed -> warm -> 210s TTL drop
                {"ts": "2026-12-20T10:00:00Z", "status_code": 200, "model": "gemini-4-helium", "session_id": "s1", "prompt_tokens": 80_000, "cached_tokens": 75_000, "authorization": "Bearer SECRET_SHOULD_NOT_LEAK"},
                {"ts": "2026-12-20T10:02:15Z", "status_code": 200, "model": "gemini-4-helium", "session_id": "s1", "prompt_tokens": 82_000, "cached_tokens": 0, "cache_drop_reason": "upstream_eviction", "auth_changed": True, "wire_identical": True},
                {"ts": "2026-12-20T10:02:30Z", "status_code": 200, "model": "gemini-4-helium", "session_id": "s1", "prompt_tokens": 83_000, "cached_tokens": 80_000},
                {"ts": "2026-12-20T10:06:00Z", "status_code": 200, "model": "gemini-4-helium", "session_id": "s1", "prompt_tokens": 85_000, "cached_tokens": 0},
                # Session 2 (gemini-4-hydrogen): warm -> 190s hit (survival)
                {"ts": "2026-12-18T08:00:00Z", "status_code": 200, "model": "gemini-4-hydrogen", "session_id": "s2", "prompt_tokens": 100_000, "cached_tokens": 95_000},
                {"ts": "2026-12-18T08:03:10Z", "status_code": 200, "model": "gemini-4-hydrogen", "session_id": "s2", "prompt_tokens": 102_000, "cached_tokens": 99_000},
            ]
            usage_path = mitm_dir / "usage.jsonl"
            usage_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

            rep = build_cache_resilience_report(usage_path, max_days=7)
            raw_json = json.dumps(rep)
            self.assertNotIn("SECRET_SHOULD_NOT_LEAK", raw_json)
            self.assertEqual(rep["total_events"], 3)
            self.assertEqual(len(rep["drops_by_day"]), 1)
            day = rep["drops_by_day"][0]
            self.assertEqual(day["day"], "2026-12-20")
            self.assertEqual(day["total_drops"], 2)
            self.assertEqual(day["total_uncached"], 167_000)
            self.assertEqual(day["auth_changed_companion"], 1)
            self.assertEqual(day["by_label"]["upstream_eviction"]["count"], 1)
            self.assertEqual(day["by_label"]["ttl_idle"]["count"], 1)

            surv = rep["survival_by_model_bucket"]
            self.assertIn("gemini-4-helium", surv)
            self.assertIn("gemini-4-hydrogen", surv)
            h_210 = next(r for r in surv["gemini-4-helium"] if r["bucket"] == "210-240")
            self.assertEqual(h_210["drop_rate_pct"], 100.0)
            self.assertGreater(h_210["breakeven_r40_per_call"], 0)
            hy_180 = next(r for r in surv["gemini-4-hydrogen"] if r["bucket"] == "180-210")
            self.assertEqual(hy_180["hit_rate_pct"], 100.0)
            self.assertLess(hy_180["breakeven_r40_per_call"], 0)

            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, mitm_dir=mitm_dir, mitm_port=59999))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_port
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/cache-resilience?days=7", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    api_data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(api_data["ok"])
                self.assertEqual(api_data["total_events"], 3)
                self.assertNotIn("SECRET_SHOULD_NOT_LEAK", json.dumps(api_data))
            finally:
                server.shutdown()
                server.server_close()

            html = render_dashboard_html()
            self.assertIn("panel-cache-resilience", html)
            self.assertIn("/api/cache-resilience", html)

    def test_cache_resilience_excludes_native_compact_resets_byom_checkpoints_and_compacted_hits(self) -> None:
        from frostbyte.dashboard import build_cache_resilience_report

        with tempfile.TemporaryDirectory() as tmp_str:
            usage_path = Path(tmp_str) / "usage.jsonl"
            rows = [
                # 1. Native /compact reset (188 -> 3 msgs): NOT a cache drop
                {"ts": "2026-12-29T10:00:00Z", "status_code": 200, "model": "gemini-4-neon", "session_id": "s1", "messages": 188, "prompt_tokens": 290_000, "cached_tokens": 287_000, "wire_root_msg_hash": "r1"},
                {"ts": "2026-12-29T10:01:30Z", "status_code": 200, "model": "gemini-4-neon", "session_id": "s1", "messages": 3, "prompt_tokens": 36_000, "cached_tokens": 0, "wire_root_msg_hash": "r2"},
                # 2. Mid-session wire_root_msg_hash mutation (178 -> 180 msgs, 17s gap): labeled msg[0]_changed
                {"ts": "2026-12-29T11:00:00Z", "status_code": 200, "model": "gemini-4-neon", "session_id": "s2", "messages": 178, "prompt_tokens": 257_000, "cached_tokens": 254_000, "wire_root_msg_hash": "rA"},
                {"ts": "2026-12-29T11:00:17Z", "status_code": 200, "model": "gemini-4-neon", "session_id": "s2", "messages": 180, "prompt_tokens": 258_000, "cached_tokens": 0, "wire_root_msg_hash": "rB"},
                # 3. BYOM compacted turn with 95.7% cache hit (100k -> 49k): NOT a cache drop
                {"ts": "2026-12-29T12:00:00Z", "status_code": 200, "model": "byom/chatgpt/gpt-6.2-sol", "session_id": "s3", "messages": 81, "prompt_tokens": 100_774, "cached_tokens": 100_648},
                {"ts": "2026-12-29T12:00:30Z", "status_code": 200, "model": "byom/chatgpt/gpt-6.2-sol", "session_id": "s3", "messages": 83, "prompt_tokens": 49_635, "cached_tokens": 47_483, "compacted": True},
                # 4. BYOM turn_kind=checkpoint with is_checkpoint=None: skipped completely
                {"ts": "2026-12-29T13:00:00Z", "status_code": 200, "model": "byom/chatgpt/gpt-6.2-sol", "session_id": "s4", "messages": 184, "prompt_tokens": 222_000, "cached_tokens": 220_000, "turn_kind": "tool_error"},
                {"ts": "2026-12-29T13:01:00Z", "status_code": 200, "model": "byom/chatgpt/gpt-6.2-sol", "session_id": "s4", "messages": 191, "prompt_tokens": 61_000, "cached_tokens": 0, "is_checkpoint": None, "turn_kind": "checkpoint"},
                # 5. Compacted turn with real partial cache miss (35% hit) -> labeled compacted (not unlabeled)
                {"ts": "2026-12-29T14:00:00Z", "status_code": 200, "model": "byom/chatgpt/gpt-6.2-sol", "session_id": "s5", "messages": 78, "prompt_tokens": 98_000, "cached_tokens": 97_000},
                {"ts": "2026-12-29T14:00:20Z", "status_code": 200, "model": "byom/chatgpt/gpt-6.2-sol", "session_id": "s5", "messages": 81, "prompt_tokens": 39_000, "cached_tokens": 13_000, "compacted": True},
            ]
            usage_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

            rep = build_cache_resilience_report(usage_path, max_days=7)
            self.assertEqual(len(rep["drops_by_day"]), 1)
            by_label = rep["drops_by_day"][0]["by_label"]
            self.assertNotIn("unlabeled", by_label)
            self.assertEqual(by_label["msg[0]_changed"]["count"], 1)
            self.assertEqual(by_label["msg[0]_changed"]["uncached_tokens"], 258_000)
            self.assertEqual(by_label["compacted"]["count"], 1)
            self.assertEqual(rep["drops_by_day"][0]["total_drops"], 2)
            self.assertEqual(rep["excluded_transitions"], {"session_reset_or_native_compact": 1})

    def test_cache_resilience_uses_mutations_and_recorded_ttl(self) -> None:
        from frostbyte.dashboard import build_cache_resilience_report

        cases = [
            (200, {"wire_root_msg_hash": "new"}, "msg[0]_changed"),
            (200, {"compacted": True}, "compacted"),
            (200, {"sys_hash": "new"}, "system_changed"),
            (200, {"tools_hash": "new"}, "tools_changed"),
            (299, {"sys_hash": ""}, "unlabeled"),
            (300, {}, "ttl_idle"),
            (300, {"cache_drop_reason": "upstream_eviction"}, "upstream_eviction"),
            (200, {"messages": 3, "cache_drop_reason": "upstream_eviction"}, None),
        ]
        with tempfile.TemporaryDirectory() as directory:
            for i, (gap, changes, label) in enumerate(cases):
                with self.subTest(label=label, gap=gap):
                    path = Path(directory) / f"{i}.jsonl"
                    prev = dict(ts=1000, status_code=200, model="gemini-4-neon", session_id="s",
                                prompt_tokens=70000, cached_tokens=60000, messages=15,
                                wire_root_msg_hash="root", sys_hash="sys", tools_hash="tools")
                    curr = prev | dict(ts=1000 + gap, cached_tokens=0, cache_ttl_sec=300) | changes
                    path.write_text("\n".join(map(json.dumps, (prev, curr))), encoding="utf-8")
                    report = build_cache_resilience_report(path)
                    if label is None:
                        self.assertEqual(report["excluded_transitions"]["session_reset_or_native_compact"], 1)
                        self.assertEqual(report["total_events"], 0)
                        self.assertEqual(report["drops_by_day"], [])
                    else:
                        self.assertEqual(list(report["drops_by_day"][0]["by_label"]), [label])

    def test_zero_token_unreported_rows_do_not_corrupt_cache_metrics_or_resilience(self) -> None:
        from frostbyte.config import Config
        from frostbyte.dashboard import (
            _collect_office_state,
            build_cache_resilience_report,
            collect_metrics,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            cfg = Config(data_dir=tpath / "data")
            mitm_dir = tpath / "mitm"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            rows = [
                {
                    "ts": "2026-12-27T16:00:00Z",
                    "host": "cloudcode-pa.googleapis.com",
                    "model": "gemini-4-neon",
                    "session_id": "s_mix",
                    "status_code": 200,
                    "prompt_tokens": 100_000,
                    "cached_tokens": 80_000,
                    "candidates_tokens": 500,
                    "output_tokens": 500,
                },
                {
                    "ts": "2026-12-27T16:00:20Z",
                    "host": "byom:Bariska",
                    "model": "byom/Bariska/deepseek-v4-1-flash-uncensored",
                    "session_id": "s_mix",
                    "transport": "byom",
                    "status_code": 200,
                    "usage_source": "provider_zero",
                    "upstream_req_bytes": 120_000,
                    "estimated_prompt_tokens": 30_000,
                    "estimated_output_tokens": 250,
                    "prompt_tokens": 0,
                    "cached_tokens": 0,
                    "candidates_tokens": 0,
                    "output_tokens": 0,
                },
                {
                    "ts": "2026-12-27T16:00:35Z",
                    "host": "byom:Bariska",
                    "model": "byom/Bariska/deepseek-v4.1-flash",
                    "session_id": "s_mix",
                    "transport": "byom",
                    "status_code": 502,
                    "prompt_tokens": 0,
                    "cached_tokens": 0,
                    "candidates_tokens": 0,
                    "output_tokens": 0,
                },
                {
                    "ts": "2026-12-27T16:00:50Z",
                    "host": "cloudcode-pa.googleapis.com",
                    "model": "gemini-4-neon",
                    "session_id": "s_mix",
                    "status_code": 200,
                    "prompt_tokens": 100_000,
                    "cached_tokens": 90_000,
                    "candidates_tokens": 700,
                    "output_tokens": 700,
                },
                {
                    "ts": "2026-12-27T16:01:05Z",
                    "host": "byom:Bariska",
                    "model": "byom/Bariska/deepseek-v4-1-flash-uncensored",
                    "session_id": "byom:s2",
                    "transport": "byom",
                    "status_code": 200,
                    "usage_source": "provider_zero",
                    "upstream_req_bytes": 80_000,
                    "estimated_prompt_tokens": 20_000,
                    "estimated_output_tokens": 100,
                    "prompt_tokens": 0,
                    "cached_tokens": 0,
                    "candidates_tokens": 0,
                    "output_tokens": 0,
                },
            ]
            usage_p = mitm_dir / "usage.jsonl"
            usage_p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

            m = collect_metrics(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            out_u = m["mitm"]["output_usage"]
            # Cache hit % uses only real reported tokens: (80k + 90k) / (100k + 100k) = 85.0%
            self.assertEqual(out_u["cache_hit_pct"], 85.0)
            self.assertEqual(out_u["main"]["cache_hit_pct"], 85.0)
            # avg_output_per_turn divides by 2 reported turns -> (500 + 700) // 2 = 600 (not diluted by 0/0/0 or 502)
            self.assertEqual(out_u["reported_turns"], 2)
            self.assertEqual(out_u["unreported_turns"], 2)
            self.assertEqual(out_u["avg_output_per_turn"], 600)
            self.assertEqual(out_u["main"]["avg_output_per_turn"], 600)
            self.assertEqual(out_u["cache_drops"], 0)
            recent_unrep = [r for r in out_u["recent"] if r.get("usage_unreported")]
            self.assertEqual(len(recent_unrep), 2)
            self.assertEqual(recent_unrep[0]["est_prompt_tokens"], 20_000)

            # Cache resilience report skips 0/0/0 rows instead of flagging them as fake cache drops
            rep = build_cache_resilience_report(usage_p, max_days=14)
            self.assertEqual(rep["total_events"], 1)
            self.assertEqual(rep["drops_by_day"], [])

            # Live office telemetry preserves last reported cache_ratio instead of collapsing to 0.0
            office = _collect_office_state(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            main_ide = office["agents"]["main_ide"]
            self.assertTrue(main_ide["usage_unreported"])
            self.assertEqual(main_ide["est_tokens_total"], 20_100)
            self.assertEqual(main_ide["cache_ratio"], 0.9)
            self.assertEqual(office["telemetry"]["cache_ratio"], 0.9)

    def test_byom_chatgpt_classified_as_codex_and_stripped_badge_present(self) -> None:
        from frostbyte.dashboard import _detect_provider

        self.assertEqual(
            _detect_provider(
                "byom:chatgpt",
                "/v1beta/models/chatgpt/gpt-6.2-sol",
                "byom/chatgpt/gpt-6.2-sol",
            ),
            "codex",
        )
        self.assertEqual(_detect_provider(model="byom/chatgpt/gpt-6.2-sol"), "codex")
        self.assertEqual(_detect_provider(model="byom/openai/o3-mini"), "codex")
        self.assertEqual(
            _detect_provider(
                "daily-cloudcode-pa.googleapis.com",
                "/v1internal:streamGenerateContent",
                "gemini-4-neon-high",
            ),
            "gemini",
        )

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg = Config(data_dir=tmp)
            mitm_dir = tmp / "mitm"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            ledger_rows = [
                {
                    "ts": "2026-12-28T18:41:02Z",
                    "host": "byom:chatgpt",
                    "path": "/v1beta/models/chatgpt/gpt-6.2-sol",
                    "model": "byom/chatgpt/gpt-6.2-sol",
                    "messages": 135,
                    "stage": "tail_only",
                    "tail_rewritten": True,
                    "tail_raw_chars": 482,
                    "tail_out_chars": 427,
                    "raw_chars": 482,
                    "out_chars": 427,
                    "thoughts_dropped_chars": 55,
                    "stripped_chars": 49563,
                },
                {
                    "ts": "2026-12-28T18:41:07Z",
                    "host": "byom:chatgpt",
                    "path": "/v1beta/models/chatgpt/gpt-6.2-sol",
                    "model": "byom/chatgpt/gpt-6.2-sol",
                    "messages": 137,
                    "stage": "rewritten",
                    "raw_chars": 569685,
                    "out_chars": 501027,
                    "stripped_chars": 49563,
                },
                {
                    "ts": "2026-12-28T18:42:37Z",
                    "host": "daily-cloudcode-pa.googleapis.com",
                    "path": "/v1internal:streamGenerateContent",
                    "model": "gemini-4-neon-high",
                    "messages": 21,
                    "stage": "rewritten",
                },
            ]
            usage_rows = [
                {
                    "ts": "2026-12-28T18:41:02Z",
                    "host": "byom:chatgpt",
                    "path": "/v1beta/models/chatgpt/gpt-6.2-sol",
                    "model": "byom/chatgpt/gpt-6.2-sol",
                    "status_code": 200,
                    "prompt_tokens": 135313,
                    "cached_tokens": 134515,
                    "output_tokens": 96,
                },
                {
                    "ts": "2026-12-28T18:42:37Z",
                    "host": "daily-cloudcode-pa.googleapis.com",
                    "path": "/v1internal:streamGenerateContent",
                    "model": "gemini-4-neon",
                    "status_code": 200,
                    "prompt_tokens": 46457,
                    "cached_tokens": 44330,
                    "output_tokens": 141,
                },
            ]
            (mitm_dir / "ledger.jsonl").write_text(
                "\n".join(json.dumps(r) for r in ledger_rows) + "\n", encoding="utf-8"
            )
            (mitm_dir / "usage.jsonl").write_text(
                "\n".join(json.dumps(r) for r in usage_rows) + "\n", encoding="utf-8"
            )
            m = collect_metrics(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            by_ts = {r["ts"]: r["provider"] for r in m["mitm"]["recent"]}
            self.assertEqual(by_ts["2026-12-28T18:41:02Z"], "codex")
            self.assertEqual(by_ts["2026-12-28T18:41:07Z"], "codex")
            self.assertEqual(by_ts["2026-12-28T18:42:37Z"], "gemini")
            self.assertEqual(m["mitm"]["by_provider"]["codex"]["requests"], 2)
            self.assertEqual(m["mitm"]["by_provider"]["gemini"]["requests"], 1)
            self.assertEqual(m["mitm"]["by_provider"]["codex"]["turns"], 1)
            self.assertEqual(m["mitm"]["by_provider"]["gemini"]["turns"], 1)
            u_by_ts = {r["ts"]: r["provider"] for r in m["mitm"]["output_usage"]["recent"]}
            self.assertEqual(u_by_ts["2026-12-28T18:41:02Z"], "codex")
            self.assertEqual(u_by_ts["2026-12-28T18:42:37Z"], "gemini")

        html = (Path(__file__).resolve().parents[1] / "src/frostbyte/static/dashboard.html").read_text(encoding="utf-8")
        self.assertIn("stage === 'byom_stripped' || strippedSaved > 0", html)
        self.assertIn("prompt stripped", html)

    def test_headshot_log_api_filters_summary_redaction_and_ui_escaping(self) -> None:
        from http.server import ThreadingHTTPServer
        import threading
        import urllib.request
        from frostbyte.headshot import append_headshot_event

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg = Config(data_dir=tmp)
            collab_dir = tmp / "collab"
            collab_dir.mkdir(parents=True, exist_ok=True)

            # 1. Native events: extracted, reused (same hash -> deduped in hit rate), tier2, abstained, skipped
            append_headshot_event(
                prompt="Fix billing.py Authorization: Bearer topsecret999 and https://x.test?api_key=leak888 <script>alert(1)</script>",
                workspace=tmp / "MyRepo",
                sid="sid-1",
                invocation_num=1,
                injected=True,
                reused=False,
                pack_hash="h_ext_1",
                source="cbm",
                latency_ms=42.0,
                pack_bytes=920,
                targets=[{"path": "src/billing.py", "qualname": "charge_invoice", "start_line": 10, "end_line": 25, "confidence": "EXTRACTED"}],
                tests=["tests/test_billing.py"],
                rendered="[FrostByte Head-Shot Target Pack]\nTARGETS: src/billing.py\nAuthorization: Bearer topsecret999",
                ts="2026-12-30T10:00:00Z",
                data_dir=tmp,
            )
            append_headshot_event(
                prompt="follow up on billing",
                workspace=tmp / "MyRepo",
                sid="sid-1",
                invocation_num=2,
                injected=True,
                reused=True,
                pack_hash="h_ext_1",
                source="cbm",
                latency_ms=0.0,
                pack_bytes=920,
                targets=[{"path": "src/billing.py", "qualname": "charge_invoice", "start_line": 10, "end_line": 25}],
                rendered="[FrostByte Head-Shot Target Pack]\nTARGETS: src/billing.py",
                ts="2026-12-30T10:00:20Z",
                data_dir=tmp,
            )
            append_headshot_event(
                prompt="kenapa layanan macet tidak mau bangun sendiri?",
                workspace=tmp / "OtherRepo",
                sid="sid-2",
                invocation_num=1,
                injected=True,
                reused=False,
                pack_hash="h_t2_1",
                source="tier2_flash_lite",
                latency_ms=1920.0,
                pack_bytes=640,
                candidates=[{"path": "src/cie_wake.py", "qualname": "wake_watch_loop", "start_line": 267, "end_line": 277}],
                inferred_mode="tier2_flash_lite",
                tier2={"attempted": True, "trigger": "zero_hits", "status": "ok", "model": "gemini-3.5-flash-lite", "ms": 1850.0, "accepted": 1, "rejected": 0},
                rendered="[FrostByte Head-Shot Target Pack]\nCANDIDATES: src/cie_wake.py::wake_watch_loop",
                ts="2026-12-30T10:01:00Z",
                data_dir=tmp,
            )
            append_headshot_event(
                prompt="topik acak tanpa simbol",
                workspace=tmp / "MyRepo",
                sid="sid-3",
                injected=False,
                source="none",
                latency_ms=35.0,
                abstained=True,
                abstain_reason="low_margin_abstain",
                skipped_reason="inferred_abstained",
                tier2={"attempted": True, "status": "timeout", "ms": 3000.0},
                rendered="MUST_NOT_BE_STORED_FOR_ABSTAINED",
                ts="2026-12-30T10:02:00Z",
                data_dir=tmp,
            )
            append_headshot_event(
                prompt="ok lanjut",
                workspace=tmp / "MyRepo",
                sid="sid-4",
                injected=False,
                source="none",
                latency_ms=5.0,
                skipped_reason="conversational_or_low_signal",
                rendered="MUST_NOT_BE_STORED_FOR_SKIPPED",
                ts="2026-12-30T10:03:00Z",
                data_dir=tmp,
            )

            # 2. Legacy auto_route.jsonl: 1 duplicate of h_ext_1 + 1 unique legacy event
            legacy_rows = [
                {
                    "ts": "2026-12-30T10:00:01Z",
                    "conversation_id": "sid-1",
                    "invocation_num": 1,
                    "prompt_preview": "Fix billing.py",
                    "headshot_hash": "h_ext_1",
                    "headshot_targets": 1,
                    "headshot_bytes": 920,
                    "headshot_ms": 42,
                    "headshot_source": "cbm",
                    "headshot_reused": False,
                    "headshot_skipped_reason": "",
                },
                {
                    "ts": "2026-12-30T09:00:00Z",
                    "conversation_id": "sid-legacy",
                    "invocation_num": 1,
                    "prompt_preview": "legacy hook check",
                    "headshot_hash": "h_legacy_99",
                    "headshot_targets": 2,
                    "headshot_bytes": 512,
                    "headshot_ms": 28,
                    "headshot_source": "cbm",
                    "headshot_reused": False,
                    "headshot_skipped_reason": "",
                },
            ]
            (collab_dir / "auto_route.jsonl").write_text(
                "\n".join(json.dumps(r) for r in legacy_rows) + "\n", encoding="utf-8"
            )

            handler_cls = make_handler(cfg, mitm_dir=tmp / "mitm", mitm_port=59999)
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                # Full fetch + server cap on limit
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/headshot/log?limit=9999", timeout=10) as resp:
                    raw_text = resp.read().decode("utf-8")
                    data = json.loads(raw_text)
                self.assertTrue(data["ok"])
                self.assertEqual(data["limit"], 500)
                # Secrets scrubbed everywhere
                self.assertNotIn("topsecret999", raw_text)
                self.assertNotIn("leak888", raw_text)
                self.assertNotIn("MUST_NOT_BE_STORED_FOR_ABSTAINED", raw_text)
                self.assertNotIn("MUST_NOT_BE_STORED_FOR_SKIPPED", raw_text)

                s = data["summary"]
                # 5 native + 1 unique legacy (duplicate suppressed) = 6 events
                self.assertEqual(s["total_events"], 6)
                self.assertEqual(s["legacy_count"], 1)
                # Reused h_ext_1 deduped -> 5 unique runs (3 injected: ext, t2, legacy; 1 abstained; 1 skipped)
                self.assertEqual(s["total_runs"], 5)
                self.assertEqual(s["injected_runs"], 3)
                self.assertAlmostEqual(s["hit_rate"], 0.6, places=4)
                self.assertEqual(s["outcomes"]["reused"], 1)
                self.assertEqual(s["outcomes"]["injected_inferred_t2"], 1)
                self.assertEqual(s["outcomes"]["abstained"], 1)
                self.assertEqual(s["outcomes"]["skipped"], 1)
                self.assertEqual(s["tier2"]["calls"], 2)
                self.assertEqual(s["tier2"]["timeout"], 1)
                self.assertEqual(s["distinct_workspaces"], 2)
                self.assertGreater(s["latency_ms"]["p95"], 0)
                self.assertGreaterEqual(len(s["top_reasons"]), 2)

                # Filter: tier2
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/headshot/log?filter=tier2", timeout=10) as resp:
                    t2_data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(t2_data["events"]), 2)

                # Filter + search q
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/headshot/log?filter=extracted&q=charge_invoice", timeout=10) as resp:
                    q_data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(q_data["events"]), 1)
                self.assertEqual(q_data["events"][0]["pack_hash"], "h_ext_1")
            finally:
                server.shutdown()
                server.server_close()

        # UI escaping & localStorage migration check
        html = (Path(__file__).resolve().parents[1] / "src/frostbyte/static/dashboard.html").read_text(encoding="utf-8")
        self.assertIn("if (tab === 'composer') tab = 'headshot';", html)
        self.assertIn("if (saved === 'composer')", html)
        # Ensure Head-Shot & Prompt Polish list/detail renderers never use innerHTML
        hs_start = html.index("function _renderHeadshotLogList()")
        hs_end = html.index("async function refreshQuotaNow()")
        hs_js = html[hs_start:hs_end]
        self.assertNotIn("innerHTML", hs_js)
        self.assertIn("textContent", hs_js)
        self.assertIn("replaceChildren", hs_js)
        self.assertIn("function _renderPolishLogList()", hs_js)
        self.assertIn("function selectPolishLog(", hs_js)
        self.assertIn("/api/prompt-polish/log", hs_js)

    def test_prompt_polish_log_api_filters_summary_redaction_and_legacy_isolation(self) -> None:
        from frostbyte.generation_shaper import save_shaping_config

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg = Config(data_dir=tmp)
            mitm_dir = tmp / "mitm"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            save_shaping_config(
                mitm_dir,
                {
                    "prompt_improve_mode": "auto",
                    "prompt_improve_model": "gemini-3.5-flash-lite",
                },
            )
            rows = [
                # Legacy briefing row (must be excluded by /api/prompt-polish/log)
                {
                    "ts": "2026-12-29T19:00:00Z",
                    "mode": "auto",
                    "status": "improved",
                    "model": "byom/chatgpt/gpt-6-luna",
                    "original": "legacy scout row",
                    "improved": "[Briefing Koordinat] ...",
                },
                # Polished row with secret token that must be redacted
                {
                    "ts": "2026-12-30T17:20:00Z",
                    "kind": "prompt_polish",
                    "polish_version": "polish-v1",
                    "mode": "auto",
                    "force_prefix": False,
                    "status": "polished",
                    "reason": "ok",
                    "needs_polish": True,
                    "model": "gemini-3.5-flash-lite",
                    "helper_used": True,
                    "prompt_tokens": 320,
                    "output_tokens": 80,
                    "latency_ms": 950,
                    "err_info": [],
                    "original": "perbaki tab headshoot Bearer sk-secretpolish999111222333",
                    "improved": "Perbaiki tab head-shot Bearer sk-secretpolish999111222333",
                    "typo_fixes": ["perbaki -> perbaiki", "headshoot -> head-shot"],
                },
                # No-change row
                {
                    "ts": "2026-12-30T17:21:00Z",
                    "kind": "prompt_polish",
                    "polish_version": "polish-v1",
                    "mode": "auto",
                    "force_prefix": False,
                    "status": "skipped",
                    "reason": "not_needed",
                    "needs_polish": False,
                    "model": "gemini-3.5-flash-lite",
                    "helper_used": True,
                    "prompt_tokens": 280,
                    "output_tokens": 40,
                    "latency_ms": 620,
                    "err_info": [],
                    "original": "Periksa status dashboard sekarang.",
                    "improved": "",
                    "typo_fixes": [],
                },
                # Guard rejected row
                {
                    "ts": "2026-12-30T17:22:00Z",
                    "kind": "prompt_polish",
                    "polish_version": "polish-v1",
                    "mode": "prefix",
                    "force_prefix": True,
                    "status": "skipped",
                    "reason": "guard:added_new_path",
                    "needs_polish": True,
                    "model": "gemini-3.5-flash-lite",
                    "helper_used": True,
                    "prompt_tokens": 310,
                    "output_tokens": 70,
                    "latency_ms": 810,
                    "err_info": [],
                    "original": "rapikan log polisher",
                    "improved": "",
                    "typo_fixes": [],
                },
                # Fallback timeout row
                {
                    "ts": "2026-12-30T17:23:00Z",
                    "kind": "prompt_polish",
                    "polish_version": "polish-v1",
                    "mode": "auto",
                    "force_prefix": False,
                    "status": "fallback",
                    "reason": "helper_error:TimeoutError",
                    "needs_polish": False,
                    "model": "gemini-3.5-flash-lite",
                    "helper_used": True,
                    "prompt_tokens": 0,
                    "output_tokens": 0,
                    "latency_ms": 3001,
                    "err_info": ["TimeoutError"],
                    "original": "cek latency polisher",
                    "improved": "",
                    "typo_fixes": [],
                },
            ]
            (mitm_dir / "prompt_improve_log.jsonl").write_text(
                "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
            )

            handler_cls = make_handler(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/prompt-polish/log?limit=9999", timeout=10
                ) as resp:
                    raw_text = resp.read().decode("utf-8")
                    data = json.loads(raw_text)
                self.assertTrue(data["ok"])
                self.assertEqual(data["limit"], 200)
                self.assertNotIn("sk-secretpolish999111222333", raw_text)
                self.assertNotIn("legacy scout row", raw_text)
                self.assertEqual(data["config"]["mode"], "auto")
                self.assertEqual(data["config"]["model"], "gemini-3.5-flash-lite")

                s = data["summary"]
                self.assertEqual(s["total_events"], 4)
                self.assertEqual(s["outcomes"]["polished"], 1)
                self.assertEqual(s["outcomes"]["no_change"], 1)
                self.assertEqual(s["outcomes"]["guard_rejected"], 1)
                self.assertEqual(s["outcomes"]["fallback"], 1)
                self.assertAlmostEqual(s["polish_rate"], 0.25, places=4)
                self.assertGreater(s["latency_ms"]["p95"], 0)
                self.assertGreater(s["avg_prompt_tokens"], 0)

                # Most recent first: fallback row is index 0
                self.assertEqual(data["events"][0]["outcome"], "fallback")

                # Filter: polished + rendered print block present
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/prompt-polish/log?filter=polished", timeout=10
                ) as resp:
                    pol = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(pol["events"]), 1)
                ev0 = pol["events"][0]
                self.assertIn("[Prompt Polish", ev0["rendered"])
                self.assertIn("headshoot -> head-shot", ev0["rendered"])

                # Filter + search q
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/prompt-polish/log?filter=guard_rejected&q=added_new_path",
                    timeout=10,
                ) as resp:
                    grd = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(grd["events"]), 1)
                self.assertTrue(grd["events"][0]["force_prefix"])
                self.assertEqual(grd["events"][0]["rendered"], "")
            finally:
                server.shutdown()
                server.server_close()

        html = (Path(__file__).resolve().parents[1] / "src/frostbyte/static/dashboard.html").read_text(encoding="utf-8")
        for elem_id in (
            "panel-polish-log",
            "polish-config-badge",
            "polish-log-meta",
            "polish-limit-select",
            "btn-polish-refresh",
            "polish-filter-bar",
            "polish-search-input",
            "polish-log-list",
            "polish-log-detail",
        ):
            self.assertIn(f'id="{elem_id}"', html)
if __name__ == "__main__":
    unittest.main()
