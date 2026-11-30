"""Tests for the live monitoring web dashboard and /api/metrics endpoint."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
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
        (mitm_dir / "usage.jsonl").write_text(
            json.dumps({
                "ts": "2026-11-30T15:00:05Z",
                "host": "daily-cloudcode-pa.googleapis.com",
                "path": "/v1internal:streamGenerateContent",
                "model": "gemini-2.5-pro",
                "status_code": 200,
                "elapsed_ms": 950,
                "turn_kind": "routine_tool",
                "budget_shaped": True,
                "prompt_tokens": 10000,
                "cached_tokens": 8000,
                "candidates_tokens": 200,
                "thoughts_tokens": 600,
                "output_tokens": 800,
                "total_tokens": 10800,
                "finish_reason": "STOP",
            }) + "\n",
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
            self.assertEqual(len(metrics["cli"]["recent"]), 1)
            self.assertEqual(len(metrics["mitm"]["debug_tail"]), 1)
            out_u = metrics["mitm"]["output_usage"]
            self.assertEqual(out_u["turns"], 1)
            self.assertEqual(out_u["output_tokens"], 800)
            self.assertEqual(out_u["thoughts_tokens"], 600)
            self.assertEqual(out_u["thoughts_share_pct"], 75.0)
            self.assertEqual(out_u["cache_hit_pct"], 80.0)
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

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/metrics", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    data = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(data["totals"]["est_tokens_saved"], 10000)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
