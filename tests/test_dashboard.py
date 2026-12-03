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
                    self.assertIn("[CACHE HIT]", html)
                    self.assertIn('id="panel-output-usage"', html)
                    self.assertIn('id="tbl-usage"', html)
                    self.assertIn('id="u-output-tok"', html)
                    self.assertIn('id="u-think-tok"', html)
                    self.assertIn('data-usage="main"', html)
                    self.assertIn('data-usage="anomalies"', html)
                    self.assertIn('id="btn-shaping"', html)
                    self.assertIn("toggleShaping()", html)
                    self.assertIn('id="btn-compact"', html)
                    self.assertIn("toggleCompact()", html)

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
                    self.assertEqual(pbody["shaping_config"]["compact_keep_recent_turns"], 0)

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
                    self.assertIn('id="cfg-compactor-priority"', html)
                    self.assertIn('id="cfg-native-profile"', html)
                    self.assertIn('id="cfg-native-thinking"', html)
                    self.assertIn('id="cfg-compact-keep-recent"', html)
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
            finally:
                server.shutdown()
                server.server_close()

    def test_dashboard_html_exposes_model_condense_controls(self) -> None:
        from frostbyte.dashboard import render_dashboard_html

        html = render_dashboard_html()
        for elem_id in (
            "cfg-model-condense-enabled",
            "cfg-model-condense-mode",
            "cfg-model-condense-model",
            "cfg-model-condense-thinking",
            "cfg-model-condense-min-chars",
            "cfg-model-condense-budget",
            "cfg-pin-system",
        ):
            self.assertIn(elem_id, html)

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


if __name__ == "__main__":
    unittest.main()
