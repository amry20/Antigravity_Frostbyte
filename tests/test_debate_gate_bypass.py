"""Regression tests: legacy plan-vote must not bypass an active Thinking Engineers debate.

Covers the observed live failure mode: web_relay propose -> helper accept ->
Main `plan-vote --vote agree` with empty reasoning opened the write-lock after
only 2 provider calls, with no challenger turn and no Main debate turn.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine, smart_router, web_relay_client
from frostbyte.config import Config
from frostbyte.dashboard import make_handler
from frostbyte.debate_providers import DebateTurnResult


def _wi(n: int = 5) -> list[dict]:
    return [
        {"id": f"wi-{i}", "scenario": f"risk {i}", "trigger": "t", "impact": "i", "mitigation": "m"}
        for i in range(1, n + 1)
    ]


def _turn(actor: str, stance: str, **kw) -> dict:
    base = {
        "schema": cb.DEBATE_TURN_SCHEMA,
        "round": 1,
        "actor": actor,
        "model": "test",
        "stance": stance,
        "plan_hash": "h1",
        "summary": "summary",
        "reasoning": ["independent analysis"],
        "evidence": [],
        "assumptions": [],
        "what_if_risks": _wi(),
        "objections": [],
        "responses": [],
        "proposed_changes": [{"file": "a.py", "symbol": "f", "change": "x", "verify": "pytest"}],
        "verification": {"commands": ["pytest -q"], "expected": ["pass"], "evidence": []},
        "confidence": 0.9,
    }
    base.update(kw)
    return base


class _FakeProvider:
    def __init__(self, turns: list[dict]):
        self.turns = list(turns)
        self.calls = 0

    def run_turn(self, prompt: str, *, actor: str = "", packet=None) -> DebateTurnResult:
        self.calls += 1
        if not self.turns:
            return DebateTurnResult(ok=False, provider="fake", error="exhausted")
        return DebateTurnResult(ok=True, provider="fake", turn=self.turns.pop(0), latency_ms=1)


class LegacyVoteGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name)
        self.sid = "gate-bypass-test"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_active_debate(self) -> None:
        cb.update_blackboard(
            self.sid,
            {
                "goal_summary": "test goal",
                "plan_hash": "h1",
                "plan_negotiation_round": 1,
                "debate_status": "waiting_main",
                "debate_waiting_for": "main",
                "debate_actor_confidence": {"helper": 0.9, "web_relay": 0.9},
                "debate_quality": {"grounded_ratio": 1.0},
                "debate_verification": {"commands": ["pytest -q"], "expected": ["pass"]},
            },
            base_dir=self.cdir,
        )
        cb.record_plan_vote(self.sid, helper_vote="agree", base_dir=self.cdir)
        cb.record_plan_vote(self.sid, reviewer_vote="agree", base_dir=self.cdir)

    def test_bare_executor_agree_rejected_while_debate_active(self) -> None:
        self._seed_active_debate()
        b = cb.record_plan_vote(self.sid, executor_vote="agree", plan_hash="h1", base_dir=self.cdir)
        self.assertEqual(b["executor_plan_vote"], "pending")
        self.assertEqual(b["debate_last_error"], "main_accept_without_reasoning")
        self.assertNotEqual(b["plan_consensus"], "approved")
        self.assertFalse(cb.is_plan_approved(b))

    def test_executor_agree_with_reasoning_opens_gate_and_marks_converged(self) -> None:
        self._seed_active_debate()
        b = cb.record_plan_vote(
            self.sid,
            executor_vote="agree",
            plan_hash="h1",
            stance="accept",
            reasoning=["Verified plan against local repo; tests cover the change."],
            confidence=0.9,
            base_dir=self.cdir,
        )
        self.assertEqual(b["executor_plan_vote"], "agree")
        self.assertEqual(b["plan_consensus"], "approved")
        self.assertEqual(b["debate_status"], "converged")
        self.assertEqual(b["debate_waiting_for"], "")

    def test_bare_agree_still_allowed_when_no_debate_active(self) -> None:
        # Backward compatibility: legacy single-round flow without a debate.
        cb.update_blackboard(self.sid, {"plan_hash": "h1", "plan_negotiation_round": 1}, base_dir=self.cdir)
        cb.record_plan_vote(self.sid, helper_vote="agree", base_dir=self.cdir)
        cb.record_plan_vote(self.sid, reviewer_vote="agree", base_dir=self.cdir)
        b = cb.record_plan_vote(self.sid, executor_vote="agree", plan_hash="h1", base_dir=self.cdir)
        self.assertEqual(b["executor_plan_vote"], "agree")
        self.assertEqual(b["plan_consensus"], "approved")


class ChallengerSchedulingTests(unittest.TestCase):
    def test_challenger_turn_scheduled_after_web_relay_propose(self) -> None:
        board = {
            "plan_consensus": "none",
            "plan_debate_log": [
                {"actor": "web_relay", "role": "reviewer", "stance": "propose", "note": "plan"}
            ],
            "debate_actor_stance": {"web_relay": "propose"},
            "helper_plan_vote": "pending",
        }
        self.assertEqual(debate_engine.select_next_actor(board), "web_relay")

    def test_after_challenger_accept_floor_goes_to_helper_then_main(self) -> None:
        log = [
            {"actor": "web_relay", "role": "reviewer", "stance": "propose", "note": "plan"},
            {"actor": "web_relay", "role": "reviewer", "stance": "accept", "note": "challenged, risks noted"},
        ]
        board = {
            "plan_consensus": "none",
            "plan_debate_log": log,
            "debate_actor_stance": {"web_relay": "accept"},
            "helper_plan_vote": "pending",
        }
        self.assertEqual(debate_engine.select_next_actor(board), "helper")
        board["helper_plan_vote"] = "agree"
        self.assertEqual(debate_engine.select_next_actor(board), "main")

    def test_legacy_log_entries_without_stance_do_not_trigger_challenger(self) -> None:
        board = {
            "plan_consensus": "negotiating",
            "plan_debate_log": [{"role": "reviewer", "vote": "agree", "note": "LGTM"}],
            "debate_actor_stance": {},
            "helper_plan_vote": "agree",
        }
        self.assertEqual(debate_engine.select_next_actor(board), "main")


class DebateLoopChallengerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name)
        self.sid = "loop-challenger-test"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_loop_parks_waiting_main_until_executor_proposes(self) -> None:
        cb.update_blackboard(self.sid, {"goal_summary": "test goal"}, base_dir=self.cdir)
        wr = _FakeProvider(
            [
                _turn("web_relay", "propose"),
                _turn("web_relay", "accept", proposed_changes=[], verification={}),
            ]
        )
        helper = _FakeProvider([_turn(
            "helper", "accept", proposed_changes=[],
            verification={"commands": ["python -m pytest -q"], "expected": ["pass"]},
            evidence=[{"kind": "file", "ref": "src/frostbyte/web_relay_store.py:330", "claim": "uses file_flock", "verified": True}],
        )])
        board = debate_engine.run_debate_loop(
            self.sid,
            providers={"web_relay": wr, "helper": helper},
            base_dir=self.cdir,
        )
        self.assertEqual(board["debate_status"], "waiting_main")
        # Flow inversion: no remote actor authors the plan. The loop parks on the
        # executor and burns zero provider calls until it proposes.
        self.assertEqual(wr.calls, 0, "Web Relay must not author the plan of record")
        self.assertEqual(helper.calls, 0)
        tpath = self.cdir / "debate" / f"{self.sid}.jsonl"
        lines = [ln for ln in tpath.read_text(encoding="utf-8").splitlines() if ln.strip()] if tpath.exists() else []
        self.assertEqual(len(lines), 0)


class StaleReviewerRevoteTests(unittest.TestCase):
    """Revision rounds must not stall when the reviewer vote is a stale `object`."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name)
        self.sid = "stale-revote-test"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_stale_board(self) -> None:
        cb.update_blackboard(
            self.sid,
            {
                "goal_summary": "test goal",
                "plan_hash": "h1",
                "plan_negotiation_round": 1,
                "helper_plan_vote": "agree",
                "reviewer_plan_vote": "object",
                "executor_plan_vote": "agree",
                "plan_consensus": "rejected",
                "debate_status": "waiting_main",
                "debate_actor_stance": {"web_relay": "counter", "helper": "accept", "main": "accept"},
                "debate_actor_confidence": {"helper": 0.9, "main": 0.9, "web_relay": 0.9},
                "debate_quality": {"grounded_ratio": 1.0},
                "debate_verification": {"commands": ["pytest -q"], "expected": ["pass"]},
                "plan_open_objections": [
                    {"id": "obj-001", "severity": "major", "status": "resolved", "raised_by": "web_relay"}
                ],
                "plan_debate_log": [
                    {"actor": "web_relay", "role": "reviewer", "stance": "propose", "note": "plan"},
                    {"actor": "web_relay", "role": "reviewer", "stance": "counter", "note": "gaps"},
                    {"actor": "helper", "role": "helper", "stance": "accept", "note": "verified"},
                    {"role": "executor", "stance": "accept", "vote": "agree", "note": ""},
                ],
            },
            base_dir=self.cdir,
        )

    def test_stale_reviewer_object_gives_web_relay_the_floor(self) -> None:
        self._seed_stale_board()
        board = cb.load_blackboard(self.sid, base_dir=self.cdir)
        self.assertEqual(debate_engine.select_next_actor(board), "web_relay")
        board["reviewer_plan_vote"] = "agree"
        # votes now all agree, but reviewer's own stance is still a stale
        # `counter` -> fast-track re-poll routes to web_relay (feature #4),
        # not back to Main.
        self.assertEqual(debate_engine.select_next_actor(board), "web_relay")
        board["debate_actor_stance"]["web_relay"] = "accept"
        self.assertEqual(debate_engine.select_next_actor(board), "main")

    def test_reneg_job_revotes_and_approves_without_orphan_task(self) -> None:
        self._seed_stale_board()

        class FakeWebProvider:
            name = "web_relay"

            def __init__(self):
                self.calls = 0

            def run_turn(self, prompt, *, actor="", packet=None):
                self.calls += 1
                return DebateTurnResult(
                    ok=True,
                    provider="web_relay",
                    turn=_turn(
                        "web_relay",
                        "accept",
                        proposed_changes=[],
                        verification={},
                        responses=[
                            {"objection_id": "obj-001", "disposition": "resolved", "rationale": "fixed"}
                        ],
                    ),
                )

        web = FakeWebProvider()
        res = smart_router.run_collab_job(
            {
                "session_key": self.sid,
                "purpose": "plan",
                "prompt": "[Executor Pre-Execution Objection | Round 2] re-vote please",
                "collab_dir": str(self.cdir),
                "debate_enabled": True,
                "debate_providers": {"web_relay": web},
            }
        )
        self.assertTrue(res["ok"])
        self.assertEqual(web.calls, 1, "revision round must schedule exactly one Web Relay re-vote")
        b = cb.load_blackboard(self.sid, base_dir=self.cdir)
        self.assertEqual(b["reviewer_plan_vote"], "agree")
        self.assertEqual(b["plan_consensus"], "approved")


class DashboardDebateDispatchTests(unittest.TestCase):
    """Plan debate jobs must not pre-create an orphan raw Web Relay task."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tp = Path(self._tmp.name)
        self.mitm_dir = self.tp / "mitm"
        self.mitm_dir.mkdir()
        (self.mitm_dir / "events.jsonl").write_text("", encoding="utf-8")
        (self.mitm_dir / "usage.jsonl").write_text("", encoding="utf-8")
        self.cfg = Config(data_dir=self.tp)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.cfg, mitm_dir=self.mitm_dir))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def _dispatch(self, payload: dict) -> dict:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/collab/dispatch",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_plan_debate_job_skips_raw_task_and_reports_marker(self) -> None:
        with (
            patch.object(web_relay_client, "start_background_turn") as sbt,
            patch.object(smart_router, "trigger_collab_job_thread") as tcj,
        ):
            body = self._dispatch(
                {
                    "session_key": "dash-debate-1",
                    "purpose": "plan",
                    "debate_enabled": True,
                    "prompt": "plan this change",
                    "collab_dir": str(self.tp / "collab"),
                    "relay_dir": str(self.tp / "web_relay"),
                }
            )
        self.assertTrue(body["ok"])
        self.assertEqual(body["task_id"], "prespin_pending")
        self.assertTrue(body.get("debate_managed"))
        sbt.assert_not_called()
        tcj.assert_called_once()

    def test_plan_job_with_debate_disabled_keeps_legacy_precreation(self) -> None:
        with (
            patch.object(web_relay_client, "start_background_turn", return_value={"task_id": "task_000011112222"}) as sbt,
            patch.object(smart_router, "trigger_collab_job_thread"),
        ):
            body = self._dispatch(
                {
                    "session_key": "dash-debate-2",
                    "purpose": "plan",
                    "debate_enabled": False,
                    "prompt": "plan this change",
                    "collab_dir": str(self.tp / "collab"),
                    "relay_dir": str(self.tp / "web_relay"),
                }
            )
        self.assertTrue(body["ok"])
        self.assertEqual(body["task_id"], "task_000011112222")
        sbt.assert_called_once()

    def test_hybrid_pack_debate_job_skips_raw_task(self) -> None:
        # hybrid_pack also routes to the debate loop (run_collab_job); pre-creating
        # a raw task would orphan it and leave the relay's NEEDS_CONTEXT unanswered.
        with (
            patch.object(web_relay_client, "start_background_turn") as sbt,
            patch.object(smart_router, "trigger_collab_job_thread") as tcj,
        ):
            body = self._dispatch(
                {
                    "session_key": "dash-debate-hp",
                    "purpose": "hybrid_pack",
                    "debate_enabled": True,
                    "prompt": "review this",
                    "collab_dir": str(self.tp / "collab"),
                    "relay_dir": str(self.tp / "web_relay"),
                }
            )
        self.assertTrue(body["ok"])
        self.assertEqual(body["task_id"], "prespin_pending")
        self.assertTrue(body.get("debate_managed"))
        sbt.assert_not_called()
        tcj.assert_called_once()

    def test_hybrid_pack_debate_disabled_keeps_legacy_precreation(self) -> None:
        with (
            patch.object(web_relay_client, "start_background_turn", return_value={"task_id": "task_hhp0001"}) as sbt,
            patch.object(smart_router, "trigger_collab_job_thread"),
        ):
            body = self._dispatch(
                {
                    "session_key": "dash-debate-hp2",
                    "purpose": "hybrid_pack",
                    "debate_enabled": False,
                    "prompt": "review this",
                    "collab_dir": str(self.tp / "collab"),
                    "relay_dir": str(self.tp / "web_relay"),
                }
            )
        self.assertTrue(body["ok"])
        self.assertEqual(body["task_id"], "task_hhp0001")
        sbt.assert_called_once()
