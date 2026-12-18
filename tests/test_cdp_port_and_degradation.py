"""Regression: relay CDP port persistence (launcher uses ephemeral ports; blind
9222 probes caused keepalive churn and false "dead relay" reports) and the
relay-degradation circuit breaker in the debate scheduler."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from frostbyte import collab_blackboard as cb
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

    def test_helper_first_once_then_main(self) -> None:
        # u21: after Helper already authored the plan, a still-degraded relay
        # must NOT get ping-ponged back to Helper - the floor goes to Main.
        board = {
            "plan_debate_log": [
                {"role": "reviewer", "stance": "abstain", "note": "provider_error:x"},
                {"role": "reviewer", "stance": "abstain", "note": "provider_error:y"},
                {"role": "helper", "stance": "propose", "note": "plan lokal"},
                {"role": "helper", "stance": "accept", "note": "ok"},
            ],
            "plan_consensus": "negotiating",
            "plan_hash": "h1",
            "plan_open_objections": [],
            "helper_plan_vote": "agree",
            "reviewer_plan_vote": "pending",
            "executor_plan_vote": "pending",
            "debate_actor_stance": {"helper": "accept"},
            "debate_actor_confidence": {"helper": 0.95},
            "debate_quality": {"grounded_ratio": 1.0},
            "debate_verification": {"commands": ["pytest"]},
        }
        # raw routing with reviewer pending would ask web_relay again; override:
        self.assertEqual(debate_engine.select_next_actor(board), "main")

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
        # relay degraded + helper unavailable: proceed with Main (executor) rather than
        # looping on a dead relay - the stall-recovery behavior (was: stay web_relay).
        self.assertEqual(debate_engine.select_next_actor(board, available_actors={"web_relay", "main"}), "main")


class RelayPreflightTests(unittest.TestCase):
    class Prov:
        relay_id = "ws_pre1"
        relay_dir = None

    def _board(self, cdir: Path, sid: str) -> dict:
        cb.update_blackboard(sid, {"goal_summary": "g"}, base_dir=cdir)
        return cb.load_blackboard(sid, base_dir=cdir)

    def test_pong_marks_ok_and_relay_usable(self) -> None:
        from frostbyte import web_relay_client

        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "pre1"
            board = self._board(cdir, sid)
            orig = web_relay_client.stream_gemini_turn
            try:
                web_relay_client.stream_gemini_turn = lambda **kw: {"text": "PONG"}
                out = debate_engine._relay_preflight(sid, board, {"web_relay": self.Prov()}, base_dir=cdir)
                self.assertEqual(out.get("debate_preflight"), "ok")
                self.assertNotEqual(out.get("debate_relay_degraded"), True)
            finally:
                web_relay_client.stream_gemini_turn = orig

    def test_canned_answer_degrades_relay(self) -> None:
        from frostbyte import web_relay_client

        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "pre2"
            board = self._board(cdir, sid)
            orig = web_relay_client.stream_gemini_turn
            try:
                web_relay_client.stream_gemini_turn = lambda **kw: {
                    "text": "I'm having a hard time fulfilling your request. Can I help you with something else instead?"
                }
                out = debate_engine._relay_preflight(sid, board, {"web_relay": self.Prov()}, base_dir=cdir)
                self.assertEqual(out.get("debate_preflight"), "failed")
                self.assertTrue(out.get("debate_relay_degraded"))
            finally:
                web_relay_client.stream_gemini_turn = orig

    def test_exception_degrades_and_counts_once(self) -> None:
        from frostbyte import web_relay_client

        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "pre3"
            board = self._board(cdir, sid)
            orig = web_relay_client.stream_gemini_turn
            calls = {"n": 0}

            def boom(**kw):
                calls["n"] += 1
                raise RuntimeError("net")

            try:
                web_relay_client.stream_gemini_turn = boom
                out = debate_engine._relay_preflight(sid, board, {"web_relay": self.Prov()}, base_dir=cdir)
                self.assertEqual(out.get("debate_preflight"), "failed")
                self.assertEqual(int(out["debate_budget"]["provider_calls"]), 1)
                again = debate_engine._relay_preflight(sid, out, {"web_relay": self.Prov()}, base_dir=cdir)
                self.assertEqual(calls["n"], 1)  # probed once per debate
                self.assertEqual(again.get("debate_preflight"), "failed")
            finally:
                web_relay_client.stream_gemini_turn = orig

    def test_scheduler_routes_around_failed_preflight(self) -> None:
        board = {
            "plan_debate_log": [],
            "plan_consensus": "none",
            "debate_preflight": "failed",
        }
        self.assertEqual(debate_engine.select_next_actor(board), "helper")
        board["plan_debate_log"] = [{"role": "helper", "stance": "propose", "note": "p"}]
        self.assertEqual(debate_engine.select_next_actor(board), "main")


class PreflightQuorumTests(unittest.TestCase):
    def test_degraded_relay_waived_by_quorum(self) -> None:
        # u22: preflight failed (no abstain entries) + helper & main solid with
        # full contract sign-offs -> 2-of-3 quorum must converge, not hang.
        board = {
            "plan_debate_log": [
                {"role": "helper", "stance": "accept", "note": "verified", "confidence": 0.92, "contract_confirmed": ["--json"]},
            ],
            "plan_open_objections": [],
            "debate_actor_stance": {"helper": "accept", "main": "accept"},
            "helper_plan_vote": "agree",
            "reviewer_plan_vote": "pending",
            "executor_plan_vote": "agree",
            "debate_agreed_contract": [{"name": "--json"}],
            "debate_contract_signoffs": {"helper": ["--json"], "main": ["--json"]},
            "debate_actor_confidence": {"helper": 0.92, "main": 0.92},
            "debate_unverified_claims": {"helper": [], "main": []},
            "debate_quality": {"grounded_ratio": 1.0},
            "debate_verification": {"commands": ["pytest"]},
            "debate_preflight": "failed",
        }
        conv = cb.compute_debate_convergence(board)
        self.assertEqual(conv, "converged")
        self.assertEqual((board.get("debate_degraded_quorum") or {}).get("actor"), "web_relay")

    def test_no_waiver_without_preflight_signal(self) -> None:
        board = {
            "plan_debate_log": [{"role": "helper", "stance": "accept", "note": "v", "confidence": 0.92}],
            "plan_open_objections": [],
            "debate_actor_stance": {"helper": "accept", "main": "accept"},
            "helper_plan_vote": "agree",
            "reviewer_plan_vote": "pending",
            "executor_plan_vote": "agree",
            "debate_agreed_contract": [{"name": "--json"}],
            "debate_contract_signoffs": {"helper": ["--json"], "main": ["--json"]},
            "debate_actor_confidence": {"helper": 0.92, "main": 0.92},
            "debate_quality": {"grounded_ratio": 1.0},
            "debate_verification": {"commands": ["pytest"]},
        }
        # reviewer merely silent (no error streak, no preflight failure) -> NO
        # waiver: its contract sign-off is still demanded (fail-closed).
        self.assertEqual(cb.compute_debate_convergence(dict(board)), "contract_unconfirmed")


if __name__ == "__main__":
    unittest.main()
