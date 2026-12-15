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
                # Turn 7: 300s idle (>= 240s) WITH explicit cache_drop_reason -> real cache_drop, NOT ttl_expired
                {"ts": "2026-12-11T15:25:39Z", "model": "gemini-4-hydrogen", "context_config_hash": "sess1", "messages": 636, "prompt_tokens": 75_000, "cached_tokens": 0, "cache_drop_reason": "system_changed"},
            ]
            (mitm_dir / "usage.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            metrics = collect_metrics(cfg, mitm_dir=mitm_dir, mitm_port=59999)
            out_u = metrics["mitm"]["output_usage"]
            self.assertEqual(out_u["ttl_expired_turns"], 2)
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

    def test_web_relay_api_and_ui_round_trip(self) -> None:
        from unittest.mock import patch
        from frostbyte import web_relay_cdp, web_relay_client, web_relay_store

        with tempfile.TemporaryDirectory() as tmp_str:
            cfg, mitm_dir = self._seed_data(Path(tmp_str))
            relay_dir = Path(cfg.data_dir) / "web_relay"
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, mitm_dir=mitm_dir, mitm_port=59999))
            port = server.server_port
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                # 1. HTML includes Web Relay tab and browser-login + manual fallback controls
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as resp:
                    html = resp.read().decode("utf-8")
                    self.assertIn('data-tab="webrelay"', html)
                    self.assertIn('id="btn-wr-browser-login"', html)
                    self.assertIn('id="wr-cookie-input"', html)
                    self.assertIn('id="btn-wr-logout"', html)

                # 2. Initial GET /api/web-relay is clean and idle
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/web-relay", timeout=3) as resp:
                    st = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(st["ok"])
                    self.assertFalse(st["logged_in"])
                    self.assertFalse(st["has_cookie"])

                # 3. POST /api/web-relay/login accepts Copy as cURL, saves cookie, never leaks raw cookie in JSON
                def _fake_sync(cookie_str: str, authuser: str = "0", base_dir=None):
                    return web_relay_store.update_state(
                        {
                            "logged_in": True,
                            "authuser": authuser,
                            "account_email": "tester@gmail.com",
                            "account_locale": "en",
                            "available_models": [{"id": "3.0-pro", "label": "Gemini Pro", "is_default": True}],
                            "synced_at": "2026-12-14T10:00:00Z",
                            "cookie_health": {"has_1psid": True, "has_1psidts": True, "has_sid": True, "cookie_count": 3, "healthy": True},
                        },
                        base_dir=base_dir,
                    )

                curl_payload = "curl 'https://gemini.google.com/app' -H 'Cookie: SID=secret_sid; __Secure-1PSID=secret_1psid; __Secure-1PSIDTS=secret_ts'"
                with patch.object(web_relay_client, "sync_session", side_effect=_fake_sync):
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/web-relay/login",
                        data=json.dumps({"cookie": curl_payload, "authuser": "0", "verify": True}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=3) as resp:
                        raw_txt = resp.read().decode("utf-8")
                        self.assertNotIn("secret_1psid", raw_txt)
                        self.assertNotIn("secret_sid", raw_txt)
                        body = json.loads(raw_txt)
                        self.assertTrue(body["logged_in"])
                        self.assertTrue(body["has_cookie"])
                        self.assertEqual(body["account_email"], "tester@gmail.com")
                        self.assertEqual(len(body["models"]), 1)

                self.assertIn("__Secure-1PSID=secret_1psid", web_relay_store.load_cookie(base_dir=relay_dir))

                # 4. POST /api/web-relay/browser-login & browser-cancel delegate to web_relay_cdp
                with (
                    patch.object(web_relay_cdp, "start_browser_login", return_value={"status": "waiting_login", "active": True}) as m_start,
                    patch.object(web_relay_cdp, "cancel_browser_login", return_value={"status": "cancelled", "active": False}) as m_cancel,
                ):
                    breq = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/web-relay/browser-login",
                        data=json.dumps({"authuser": "1"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(breq, timeout=3) as resp:
                        self.assertEqual(resp.status, 200)
                    m_start.assert_called_once()
                    creq = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/web-relay/browser-cancel",
                        data=b"{}",
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(creq, timeout=3) as resp:
                        self.assertEqual(resp.status, 200)
                    m_cancel.assert_called_once()

                # 4b. POST /api/web-relay/auto-route toggles auto_route & model round-trip
                ar_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/web-relay/auto-route",
                    data=json.dumps({"auto_route": True, "auto_route_model": "pro"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(ar_req, timeout=3) as resp:
                    ar_body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(ar_body["auto_route"])
                    self.assertEqual(ar_body["auto_route_model"], "pro")
                ar_off_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/web-relay/auto-route",
                    data=json.dumps({"auto_route": False, "auto_route_model": "auto"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(ar_off_req, timeout=3) as resp:
                    ar_off_body = json.loads(resp.read().decode("utf-8"))
                    self.assertFalse(ar_off_body["auto_route"])
                    self.assertEqual(ar_off_body["auto_route_model"], "auto")

                # 4c. Auto-route logs exposed via GET /api/web-relay & cleared via POST /api/web-relay/auto-route/clear
                web_relay_store.append_auto_route_log(
                    {
                        "conversation_id": "conv-log-1",
                        "route": "web_relay",
                        "reason": "standalone_qa",
                        "model": "auto",
                        "injected": True,
                        "prompt_preview": "Apa beda MQTT dan CoAP?",
                    },
                    base_dir=relay_dir,
                )
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/web-relay", timeout=3) as resp:
                    st_logs = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(len(st_logs["auto_route_logs"]), 1)
                    self.assertEqual(st_logs["auto_route_logs"][0]["route"], "web_relay")
                clr_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/web-relay/auto-route/clear",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(clr_req, timeout=3) as resp:
                    clr_body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(clr_body["auto_route_logs"], [])

                # 4d. Multi-account CRUD + usage/quota status round-trip via /api/web-relay/accounts/*
                add_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/web-relay/accounts/add",
                    data=json.dumps({"account_id": "akun2", "label": "Work", "authuser": "1", "activate": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(add_req, timeout=3) as resp:
                    add_body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(add_body["active_account_id"], "akun2")
                    self.assertEqual(len(add_body["accounts"]), 2)
                web_relay_store.record_web_relay_usage(
                    model="fast",
                    status="completed",
                    prompt_chars=120,
                    output_chars=240,
                    http_status="200",
                    account_id="akun2",
                    base_dir=relay_dir,
                )
                sel_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/web-relay/accounts/select",
                    data=json.dumps({"account_id": "default"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(sel_req, timeout=3) as resp:
                    sel_body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(sel_body["active_account_id"], "default")
                    self.assertEqual(sel_body["usage_totals"]["total_requests"], 1)
                    self.assertEqual(sel_body["usage_totals"]["fast_requests"], 1)
                del_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/web-relay/accounts/delete",
                    data=json.dumps({"account_id": "akun2"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(del_req, timeout=3) as resp:
                    del_body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(del_body["active_account_id"], "default")
                    self.assertEqual(len(del_body["accounts"]), 1)

                # Dashboard HTML includes multi-account dropdown, usage/quota tiles, and group chat feed
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as resp:
                    html_txt = resp.read().decode("utf-8")
                    self.assertIn("wr-account-select", html_txt)
                    self.assertIn("wr-usage-summary", html_txt)
                    self.assertIn("wr-quota-status", html_txt)
                    self.assertIn("tbl-wr-accounts", html_txt)
                    self.assertIn("wr-group-chat-feed", html_txt)
                    self.assertIn("renderWrGroupChat", html_txt)
                    self.assertIn('data-tab="office3d"', html_txt)
                    self.assertIn("sec-office3d", html_txt)
                    self.assertIn("initOffice3d", html_txt)

                # /api/office-state returns telemetry-driven states, locations, and active_handover
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/office-state", timeout=3) as resp:
                    off_body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(off_body["ok"])
                self.assertIn("agents", off_body)
                self.assertIn("telemetry", off_body)
                self.assertIn("proxy_port", off_body["telemetry"])
                self.assertIn("active_handover", off_body)
                self.assertEqual(set(off_body["agents"].keys()), {"boss", "main_ide", "helper", "web_relay"})
                for ag in off_body["agents"].values():
                    self.assertIn("location", ag)
                self.assertIn(off_body["agents"]["web_relay"]["state"], ("disconnected", "standby", "reviewing", "verdict_sent"))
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

                # Group chat feed includes Web Relay responses + other engineer roles distinctly
                from frostbyte import collab_blackboard
                t_rec = web_relay_store.create_task(
                    prompt="Review auth flow",
                    model="fast",
                    effort="medium",
                    relay_id="post_fix_review",
                    collab_managed=True,
                    base_dir=relay_dir,
                )
                web_relay_store.update_task(
                    t_rec["task_id"],
                    {"status": "completed", "display_text": "LGTM: Auth flow verified."},
                    base_dir=relay_dir,
                )
                web_relay_store.append_auto_route_log(
                    {
                        "ts": "2026-12-14T19:00:00Z",
                        "route": "web_relay",
                        "reason": "complex_review",
                        "router_model": "gemini-3.5-flash-lite",
                        "model": "fast",
                        "prompt_preview": "Review auth flow",
                    },
                    base_dir=relay_dir,
                )
                collab_dir = Path(tmp_str) / "collab"
                collab_blackboard.update_blackboard(
                    "sess-chat-1",
                    {
                        "goal_summary": "Audit auth middleware",
                        "consensus": "approved",
                        "last_review_verdict": "LGTM: clean",
                    },
                    base_dir=collab_dir,
                )
                with patch("frostbyte.dashboard._collab_base_dir", return_value=collab_dir):
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/web-relay", timeout=3) as resp:
                        gc_body = json.loads(resp.read().decode("utf-8"))
                gc = gc_body.get("group_chat") or []
                self.assertLessEqual(len(gc), 15)
                self.assertGreaterEqual(len(gc), 4)
                self.assertGreaterEqual(float(gc[0]["ts"]), float(gc[-1]["ts"]))
                roles = {m.get("sender_role") for m in gc}
                self.assertIn("web_relay", roles)
                self.assertIn("helper_llm", roles)
                self.assertIn("main_engineer", roles)
                self.assertIn("orchestrator", roles)
                relay_msgs = [m for m in gc if m.get("sender_role") == "web_relay"]
                self.assertTrue(any("LGTM: Auth flow verified." in str(m.get("body") or "") for m in relay_msgs))

                # Older last_test_summary must keep its own updated_at_iso and NOT jump above newer relay messages
                collab_blackboard.update_blackboard(
                    "sess-chat-1",
                    {
                        "last_test_summary": {
                            "command": "python -m pytest -q",
                            "summary": "56 passed",
                            "exit_code": 0,
                            "verified": True,
                            "updated_at_iso": "2020-01-01T00:00:00Z",
                        },
                    },
                    base_dir=collab_dir,
                )
                with patch("frostbyte.dashboard._collab_base_dir", return_value=collab_dir):
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/web-relay", timeout=3) as resp:
                        gc_body2 = json.loads(resp.read().decode("utf-8"))
                gc2 = gc_body2.get("group_chat") or []
                test_msgs = [m for m in gc2 if m.get("purpose") == "test_evidence"]
                self.assertEqual(len(test_msgs), 1)
                self.assertEqual(test_msgs[0]["ts_iso"], "2020-01-01T00:00:00Z")
                self.assertNotEqual(gc2[0]["purpose"], "test_evidence")

                # 5. POST /api/web-relay/logout clears cookie & state cleanly (round-trip)
                lreq = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/web-relay/logout",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(lreq, timeout=3) as resp:
                    lbody = json.loads(resp.read().decode("utf-8"))
                    self.assertFalse(lbody["logged_in"])
                    self.assertFalse(lbody["has_cookie"])
                    self.assertEqual(lbody["models"], [])
                self.assertEqual(web_relay_store.load_cookie(base_dir=relay_dir), "")
            finally:
                server.shutdown()
                server.server_close()

    def test_overview_turn_log_includes_web_relay_turns_and_models(self) -> None:
        import os
        from unittest.mock import patch

        from frostbyte import web_relay_store
        from frostbyte.dashboard import collect_metrics, render_dashboard_html

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp_path = Path(tmp_str)
            cfg, mitm_dir = self._seed_data(tmp_path)
            relay_dir = tmp_path / "web_relay"
            (mitm_dir / "usage.jsonl").write_text(
                json.dumps({
                    "ts": "2026-12-14T10:00:04Z",
                    "session_id": "sess-wr-1",
                    "model": "gemini-4-hydrogen",
                    "prompt_tokens": 2000,
                    "cached_tokens": 1500,
                    "candidates_tokens": 80,
                    "thoughts_tokens": 10,
                    "output_tokens": 90,
                    "elapsed_ms": 1400,
                    "turn_kind": "reasoning",
                    "is_helper": False,
                }) + "\n",
                encoding="utf-8",
            )
            web_relay_store.append_auto_route_log(
                {
                    "ts": "2026-12-14T10:00:00Z",
                    "conversation_id": "conv-wr-1",
                    "route": "web_relay",
                    "reason": "standalone_qa",
                    "model": "pro",
                    "injected": True,
                    "prompt_preview": "Jelaskan gelombang P",
                },
                base_dir=relay_dir,
            )
            task = web_relay_store.create_task(
                prompt="Jelaskan gelombang P",
                model="pro",
                effort="high",
                relay_id="conv-wr-1",
                base_dir=relay_dir,
            )
            web_relay_store.update_task(
                task["task_id"],
                {
                    "created_at": "2026-12-14T10:00:02Z",
                    "status": "completed",
                    "model_display": "Gemini 3 Pro",
                    "elapsed": 6.2,
                    "display_text": "Gelombang P adalah gelombang primer.",
                    "text": "Gelombang P adalah gelombang primer.",
                },
                base_dir=relay_dir,
            )

            with patch.dict(os.environ, {"FROSTBYTE_WEB_RELAY_DIR": ""}, clear=False):
                metrics = collect_metrics(cfg, mitm_dir=mitm_dir)

            recent = metrics["mitm"]["output_usage"]["recent"]
            self.assertEqual(len(recent), 2)
            wr_row = next(r for r in recent if r.get("is_web_relay"))
            self.assertEqual(wr_row["provider"], "web_relay")
            self.assertEqual(wr_row["model"], "Gemini 3 Pro")
            self.assertEqual(wr_row["web_relay_requested_model"], "pro")
            self.assertEqual(wr_row["web_relay_effort"], "high")
            self.assertEqual(wr_row["web_relay_status"], "completed")
            self.assertTrue(wr_row["auto_routed"])
            self.assertEqual(wr_row["elapsed_ms"], 6200)
            self.assertEqual(wr_row["output_chars"], len("Gelombang P adalah gelombang primer."))

            gem_row = next(r for r in recent if not r.get("is_web_relay"))
            self.assertTrue(gem_row.get("web_relay_routed"))
            self.assertEqual(gem_row.get("web_relay_model"), "pro")
            self.assertEqual(gem_row.get("auto_route_reason"), "standalone_qa")

            html = render_dashboard_html()
            self.assertIn('data-uprov="web_relay"', html)
            self.assertIn("web_relay_routed", html)

    def test_web_relay_tab_hides_active_recent_relays_panel(self) -> None:
        from frostbyte.dashboard import render_dashboard_html

        html = render_dashboard_html()
        self.assertIn("Synced Gemini Web Models", html)
        self.assertIn("Engineer Group Chat &amp; Web Relay Response Print", html)
        self.assertNotIn("Active &amp; Recent Relays", html)
        self.assertNotIn("tbl-wr-relays", html)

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

            with patch.dict(os.environ, {"FROSTBYTE_WEB_RELAY_DIR": ""}, clear=False):
                metrics = collect_metrics(cfg, mitm_dir=mitm_dir)

            ou = metrics["mitm"]["output_usage"]
            self.assertEqual(ou["cache_drops"], 0)
            self.assertEqual(ou["http_errors"], 1)
            self.assertEqual(ou["upstream_errors"], 0)
            self.assertFalse(any(r.get("cache_drop") for r in ou["recent"]))

    def test_collect_metrics_counts_upstream_errors_and_normalizes_web_relay_rows(self) -> None:
        import os
        from unittest.mock import patch
        from frostbyte import web_relay_store

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg = Config(data_dir=base)
            mitm_dir = base / "mitm"
            relay_dir = base / "web_relay"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            relay_dir.mkdir(parents=True, exist_ok=True)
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
            task = web_relay_store.create_task(
                prompt="cek status",
                model="fast",
                effort="low",
                relay_id="ws_norm_1",
                base_dir=relay_dir,
            )
            web_relay_store.update_task(
                task["task_id"],
                {
                    "created_at": "2026-12-15T11:38:19Z",
                    "updated_at": "2026-12-15T11:38:19Z",
                    "status": "completed",
                    "display_text": "ok",
                },
                base_dir=relay_dir,
            )
            with patch.dict(os.environ, {"FROSTBYTE_WEB_RELAY_DIR": ""}, clear=False):
                metrics = collect_metrics(cfg, mitm_dir=mitm_dir)
            ou = metrics["mitm"]["output_usage"]
            self.assertEqual(ou["upstream_errors"], 1)
            self.assertEqual(ou["debug_upstream_errors"], 1)
            wr_row = next(r for r in ou["recent"] if r.get("is_web_relay"))
            self.assertEqual(wr_row["status_code"], 200)
            self.assertIs(wr_row["mitm_rewritten"], False)
            self.assertIs(wr_row["tail_rewritten"], False)

    def test_web_relay_running_status_code_and_mode_category_normalization(self) -> None:
        import os
        from unittest.mock import patch
        from frostbyte import web_relay_store
        from frostbyte.config import Config
        from frostbyte.dashboard import collect_metrics

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg = Config(data_dir=base)
            mitm_dir = base / "mitm"
            relay_dir = base / "web_relay"
            mitm_dir.mkdir(parents=True, exist_ok=True)
            relay_dir.mkdir(parents=True, exist_ok=True)

            t_run = web_relay_store.create_task(prompt="running task", model="fast", relay_id="r_run", base_dir=relay_dir)
            web_relay_store.update_task(
                t_run["task_id"],
                {"status": "running", "model_display": "MODE_CATEGORY_FAST", "updated_at": "2026-12-15T12:00:02Z"},
                base_dir=relay_dir,
            )
            t_req = web_relay_store.create_task(prompt="needs input", model="pro", relay_id="r_req", base_dir=relay_dir)
            web_relay_store.update_task(
                t_req["task_id"],
                {"status": "requires_input", "model_display": "MODE_CATEGORY_PRO", "updated_at": "2026-12-15T12:00:01Z"},
                base_dir=relay_dir,
            )
            t_fail = web_relay_store.create_task(prompt="failed task", model="fast", relay_id="r_fail", base_dir=relay_dir)
            web_relay_store.update_task(
                t_fail["task_id"],
                {"status": "failed", "model_display": "MODE_CATEGORY_FAST", "updated_at": "2026-12-15T12:00:00Z"},
                base_dir=relay_dir,
            )

            with patch.dict(os.environ, {"FROSTBYTE_WEB_RELAY_DIR": ""}, clear=False):
                metrics = collect_metrics(cfg, mitm_dir=mitm_dir)
            ou = metrics["mitm"]["output_usage"]
            self.assertEqual(ou["upstream_errors"], 0)
            by_id = {r["web_relay_task_id"]: r for r in ou["recent"] if r.get("is_web_relay")}
            self.assertIsNone(by_id[t_run["task_id"]]["status_code"])
            self.assertEqual(by_id[t_run["task_id"]]["model"], "fast")
            self.assertEqual(by_id[t_req["task_id"]]["status_code"], 200)
            self.assertEqual(by_id[t_req["task_id"]]["model"], "pro")
            self.assertEqual(by_id[t_fail["task_id"]]["status_code"], 0)
            self.assertEqual(by_id[t_fail["task_id"]]["model"], "fast")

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


if __name__ == "__main__":
    unittest.main()
