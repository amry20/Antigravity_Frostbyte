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
                        "native_checkpoint_max_tokens": 90000,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(prio_req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    pbody = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(pbody["shaping_config"]["compactor_priority"], "native_first")
                    self.assertEqual(pbody["shaping_config"]["native_checkpoint_max_tokens"], 90000)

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
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
