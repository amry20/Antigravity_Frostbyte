"""Regression: relay CDP port persistence (launcher uses ephemeral ports; blind
9222 probes caused keepalive churn and false "dead relay" reports) and the
relay-degradation circuit breaker in the debate scheduler."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from frostbyte import debate_engine
from frostbyte import web_relay_cdp


class CdpPortStateTests(unittest.TestCase):
    def test_write_and_resolve_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "web_relay").mkdir()
            web_relay_cdp._write_cdp_state(54321, "Nguyen", base_dir=base / "web_relay")
            with patch.object(web_relay_cdp, "probe_cdp_endpoint", return_value={"reachable": True}):
                self.assertEqual(web_relay_cdp.get_active_cdp_port(base_dir=base / "web_relay"), 54321)
            with patch.object(web_relay_cdp, "probe_cdp_endpoint", return_value={"reachable": False}):
                self.assertEqual(web_relay_cdp.get_active_cdp_port(base_dir=base / "web_relay"), 0)

    def test_missing_file_returns_zero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(web_relay_cdp.get_active_cdp_port(base_dir=Path(td)), 0)

    def test_corrupt_file_returns_zero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "web_relay").mkdir()
            (base / "web_relay" / "cdp_state.json").write_text("{corrupt", encoding="utf-8")
            self.assertEqual(web_relay_cdp.get_active_cdp_port(base_dir=base / "web_relay"), 0)

    def test_state_written_on_launch_shape(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "web_relay").mkdir()
            web_relay_cdp._write_cdp_state(9222, "acct", base_dir=base / "web_relay")
            raw = json.loads((base / "web_relay" / "cdp_state.json").read_text(encoding="utf-8"))
            self.assertEqual(raw["port"], 9222)
            self.assertEqual(raw["account_id"], "acct")


class RelayDegradationTests(unittest.TestCase):
    def _abstain(self, note: str) -> dict:
        return {"role": "reviewer", "stance": "abstain", "note": note, "confidence": 0.0}

    def test_two_provider_errors_degrade(self) -> None:
        log = [
            {"role": "reviewer", "stance": "propose", "note": "p"},
            self._abstain("provider_error:web_relay_timed_out"),
            self._abstain("provider_error:web_relay_timed_out"),
        ]
        self.assertTrue(debate_engine._relay_degraded(log))

    def test_single_error_not_degraded(self) -> None:
        log = [{"role": "reviewer", "stance": "propose", "note": "p"}, self._abstain("provider_error:x")]
        self.assertFalse(debate_engine._relay_degraded(log))

    def test_success_resets_streak(self) -> None:
        log = [
            self._abstain("provider_error:x"),
            self._abstain("provider_error:x"),
            {"role": "reviewer", "stance": "accept", "note": "ok", "confidence": 0.9},
        ]
        self.assertFalse(debate_engine._relay_degraded(log))

    def test_lock_busy_counts(self) -> None:
        log = [self._abstain("relay_lock_busy:ws_x:waited_25s"), self._abstain("provider_error:y")]
        self.assertTrue(debate_engine._relay_degraded(log))

    def test_scheduler_overrides_web_relay_with_helper(self) -> None:
        # raw routing: stale reviewer `object` vote -> web_relay re-vote...
        board = {
            "plan_debate_log": [
                {"role": "reviewer", "stance": "propose", "note": "p"},
                self._abstain("provider_error:web_relay_timed_out"),
                self._abstain("provider_error:web_relay_timed_out"),
            ],
            "plan_consensus": "negotiating",
            "plan_hash": "h1",
            "plan_open_objections": [],
            "helper_plan_vote": "agree",
            "reviewer_plan_vote": "object",
            "executor_plan_vote": "agree",
            "debate_actor_stance": {"web_relay": "counter", "helper": "accept", "main": "accept"},
            "debate_actor_confidence": {"web_relay": 0.9, "helper": 0.9, "main": 0.9},
            "debate_quality": {"grounded_ratio": 1.0},
            "debate_verification": {"commands": ["pytest"]},
        }
        self.assertEqual(debate_engine._select_next_actor_raw(board), "web_relay")
        self.assertEqual(debate_engine.select_next_actor(board), "helper")
        # no helper available -> stays web_relay (nothing better to do)
        self.assertEqual(debate_engine.select_next_actor(board, available_actors={"web_relay", "main"}), "web_relay")


if __name__ == "__main__":
    unittest.main()
