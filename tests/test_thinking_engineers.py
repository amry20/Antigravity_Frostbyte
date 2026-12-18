"""Tests for Thinking Engineers: DebateTurn schema, debate engine, fuses, CLI, composite I/O."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine, debate_providers
from frostbyte.composite_tools import _search_python_fallback, apply_edits, read_slices


def _turn(**kw):
    base = {
        "schema": cb.DEBATE_TURN_SCHEMA,
        "round": 1,
        "actor": "web_relay",
        "model": "test",
        "stance": "propose",
        "plan_hash": "h1",
        "summary": "summary",
        "reasoning": ["reason"],
        "evidence": [],
        "assumptions": [],
        "what_if_risks": [
            {"id": "wi-1", "scenario": "empty input", "trigger": "null payload", "impact": "crash", "mitigation": "guard"},
            {"id": "wi-2", "scenario": "timeout", "trigger": "slow upstream", "impact": "stall", "mitigation": "deadline"},
            {"id": "wi-3", "scenario": "corrupt json", "trigger": "truncated file", "impact": "decode err", "mitigation": "fallback"},
            {"id": "wi-4", "scenario": "concurrent write", "trigger": "two writers", "impact": "race", "mitigation": "flock"},
            {"id": "wi-5", "scenario": "schema drift", "trigger": "missing key", "impact": "keyerror", "mitigation": "defaults"},
        ],
        "objections": [],
        "responses": [],
        "proposed_changes": [{"file": "a.py", "symbol": "f", "change": "do x", "verify": "pytest"}],
        "verification": {"commands": ["pytest -q"], "expected": ["pass"], "evidence": []},
        "confidence": 0.9,
    }
    base.update(kw)
    return base


class DebateSchemaTests(unittest.TestCase):
    def test_accept_requires_responses_for_open_blockers(self) -> None:
        open_obs = [{"id": "obj-001", "severity": "blocker", "claim": "x", "status": "open"}]
        turn = cb.normalize_debate_turn(
            _turn(actor="main", stance="accept", proposed_changes=[], verification={})
        )
        errs = cb.validate_debate_turn(turn, open_objections=open_obs)
        self.assertIn("accept_missing_response:obj-001", errs)

    def test_main_accept_requires_non_empty_reasoning(self) -> None:
        turn = cb.normalize_debate_turn(
            _turn(actor="main", stance="accept", reasoning=[], proposed_changes=[], verification={})
        )
        errs = cb.validate_debate_turn(turn)
        self.assertIn("main_reasoning_empty", errs)

    def test_substantive_turns_require_at_least_5_what_if_risks(self) -> None:
        # propose carries the full risk surface (>= 5)
        turn_0 = cb.normalize_debate_turn(_turn(stance="propose", what_if_risks=[]))
        self.assertIn("what_if_risks_insufficient", cb.validate_debate_turn(turn_0))
        turn_4 = cb.normalize_debate_turn(_turn(stance="propose", what_if_risks=["r1", "r2", "r3", "r4"]))
        self.assertIn("what_if_risks_insufficient", cb.validate_debate_turn(turn_4))
        turn_5 = cb.normalize_debate_turn(_turn(stance="propose", what_if_risks=["r1", "r2", "r3", "r4", "r5"]))
        self.assertNotIn("what_if_risks_insufficient", cb.validate_debate_turn(turn_5))
        # later rounds need >= 1 NEW delta risk (no more copy-pasted five). An ACCEPT is a sign-off
        # of the already-vetted plan and must NOT be forced to re-supply risks (that rejected
        # reviewer sign-off turns and deadlocked the debate).
        for stance in ("revise", "counter"):
            kw = {"stance": stance}
            if stance == "counter":
                kw["objections"] = [
                    {"severity": "major", "claim": "c", "evidence_ref": "a.py:1", "requested_change": "fix"}
                ]
            turn_none = cb.normalize_debate_turn(_turn(**kw, what_if_risks=[]))
            self.assertIn("what_if_risks_insufficient", cb.validate_debate_turn(turn_none))
            turn_one = cb.normalize_debate_turn(_turn(**kw, what_if_risks=["delta-risk-1"]))
            self.assertNotIn("what_if_risks_insufficient", cb.validate_debate_turn(turn_one))

    def test_abstain_and_verify_do_not_require_what_if_risks(self) -> None:
        # accept (contract sign-off) joins the no-risks-required group: a bare sign-off must validate.
        for stance in ("abstain", "verify", "need_context", "accept"):
            turn = cb.normalize_debate_turn(_turn(stance=stance, what_if_risks=[]))
            self.assertNotIn("what_if_risks_insufficient", cb.validate_debate_turn(turn))

    def test_build_debate_prompt_includes_what_if_risks_requirement(self) -> None:
        prompt = debate_engine.build_debate_prompt({"goal_summary": "test goal"}, "web_relay")
        self.assertIn("what_if_risks", prompt)
        self.assertIn(">= 5", prompt)
        self.assertIn("delta", prompt)

    def test_counter_requires_objection_with_evidence(self) -> None:
        turn = cb.normalize_debate_turn(
            _turn(
                stance="counter",
                objections=[{"severity": "major", "claim": "c", "requested_change": "ch"}],
            )
        )
        errs = cb.validate_debate_turn(turn)
        self.assertIn("objection_evidence_missing", errs)

    def test_propose_requires_verification(self) -> None:
        turn = cb.normalize_debate_turn(_turn(stance="propose", verification={}))
        errs = cb.validate_debate_turn(turn)
        self.assertIn("propose_requires_verification", errs)

    def test_abstain_requires_reason(self) -> None:
        turn = cb.normalize_debate_turn(_turn(stance="abstain", reasoning=[], proposed_changes=[], verification={}))
        errs = cb.validate_debate_turn(turn)
        self.assertIn("abstain_requires_reason", errs)

    def test_extract_turn_from_fenced_json(self) -> None:
        raw = 'prefix\n```json\n{"schema":"fb.debate.turn.v1","actor":"helper","stance":"verify"}\n```\nsuffix'
        turn = cb.extract_debate_turn(raw)
        self.assertIsInstance(turn, dict)
        self.assertEqual(turn["actor"], "helper")


class DebateBlackboardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name) / "collab"
        self.sid = "debate-sess"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_record_turn_writes_full_transcript_and_jsonl(self) -> None:
        long_reason = "R" * 900
        turn = _turn(reasoning=[long_reason])
        board = cb.record_debate_turn(self.sid, turn, base_dir=self.cdir)
        self.assertEqual(board["reviewer_plan_vote"], "agree")
        self.assertEqual(board["plan_consensus"], "negotiating")
        self.assertTrue(board["debate_verification"].get("commands"))
        tpath = self.cdir / "debate" / f"{self.sid}.jsonl"
        self.assertTrue(tpath.is_file())
        rows = cb.load_debate_transcript(self.sid, base_dir=self.cdir)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reasoning"], [long_reason])
        self.assertIn(long_reason, tpath.read_text(encoding="utf-8"))

    def test_main_accept_without_responses_is_fail_closed(self) -> None:
        # Web Relay raises a blocker objection.
        counter = _turn(
            stance="counter",
            objections=[
                {
                    "id": "obj-001",
                    "severity": "blocker",
                    "claim": "stale snapshot",
                    "evidence_ref": "a.py:1-5",
                    "requested_change": "add TTL check",
                }
            ],
        )
        cb.record_debate_turn(self.sid, counter, base_dir=self.cdir)
        # Main tries to accept with empty reasoning/responses → rejected, vote stays pending.
        bad_accept = cb.normalize_debate_turn(
            _turn(actor="main", stance="accept", reasoning=[], responses=[], proposed_changes=[], verification={})
        )
        errs = cb.validate_debate_turn(
            bad_accept, open_objections=cb.load_blackboard(self.sid, base_dir=self.cdir)["plan_open_objections"]
        )
        self.assertTrue(errs)
        cb.record_debate_turn(self.sid, bad_accept, base_dir=self.cdir)
        board = cb.load_blackboard(self.sid, base_dir=self.cdir)
        self.assertNotEqual(board["executor_plan_vote"], "agree")
        self.assertTrue(board["debate_last_error"])

    def test_converges_when_all_votes_agree_and_objections_resolved(self) -> None:
        cb.update_blackboard(
            self.sid,
            {
                "plan_hash": "h1",
                "plan_negotiation_round": 1,
                "debate_verification": {"commands": ["pytest -q"], "expected": ["pass"]},
            },
            base_dir=self.cdir,
        )
        cb.record_debate_turn(self.sid, _turn(actor="helper", stance="accept", reasoning=["verified"]), base_dir=self.cdir)
        cb.record_debate_turn(self.sid, _turn(actor="web_relay", stance="accept", reasoning=["ok"]), base_dir=self.cdir)
        board = cb.record_debate_turn(
            self.sid,
            _turn(actor="main", stance="accept", reasoning=["independent analysis"], responses=[]),
            base_dir=self.cdir,
        )
        self.assertEqual(board["plan_consensus"], "approved")
        self.assertEqual(cb.compute_debate_convergence(board), "converged")
        self.assertEqual(board["debate_status"], "converged")

    def test_format_debate_packet_shows_objections_without_truncation(self) -> None:
        counter = _turn(
            stance="counter",
            objections=[
                {
                    "id": "obj-007",
                    "severity": "blocker",
                    "claim": "C" * 300,
                    "evidence_ref": "x.py:1",
                    "requested_change": "fix it",
                }
            ],
        )
        board = cb.record_debate_turn(self.sid, counter, base_dir=self.cdir)
        packet = cb.format_debate_packet(board)
        self.assertIn("obj-007", packet)
        self.assertIn("C" * 300, packet)


class DebateEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name) / "collab"
        self.sid = "engine-sess"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_step_records_provider_turn_and_schedules_main_next(self) -> None:
        class FakeProvider:
            name = "web_relay"

            def __init__(self):
                self.calls = 0

            def run_turn(self, prompt, *, actor="", packet=None):
                self.calls += 1
                stance = "propose" if self.calls == 1 else "accept"
                return debate_providers.DebateTurnResult(
                    ok=True, provider="web_relay", turn=_turn(actor="web_relay", stance=stance)
                )

        prov = FakeProvider()
        board = debate_engine.step_debate(
            self.sid, providers={"web_relay": prov}, actor="web_relay", base_dir=self.cdir
        )
        self.assertEqual(board["reviewer_plan_vote"], "agree")
        self.assertEqual(int(board["debate_turn_index"]), 1)

        # Next step: independent CHALLENGER turn for web_relay before helper/main.
        board2 = debate_engine.step_debate(self.sid, providers={"web_relay": prov}, actor="web_relay", base_dir=self.cdir)
        self.assertEqual(board2["debate_actor_stance"].get("web_relay"), "accept")
        self.assertEqual(int(board2["debate_turn_index"]), 2)

        # Then Main gets the floor → engine sets waiting_main without calling a provider.
        board3 = debate_engine.step_debate(self.sid, providers={"web_relay": prov}, actor="main", base_dir=self.cdir)
        self.assertEqual(board3["debate_status"], "waiting_main")
        self.assertEqual(board3["debate_waiting_for"], "main")

    def test_provider_failure_becomes_abstain_not_accept(self) -> None:
        class FailingProvider:
            name = "web_relay"

            def run_turn(self, prompt, *, actor="", packet=None):
                return debate_providers.DebateTurnResult(ok=False, provider="web_relay", error="timeout")

        board = debate_engine.step_debate(
            self.sid, providers={"web_relay": FailingProvider()}, actor="web_relay", base_dir=self.cdir
        )
        self.assertEqual(board["debate_actor_stance"].get("web_relay"), "abstain")
        self.assertNotEqual(board["reviewer_plan_vote"], "agree")

    def test_fuses(self) -> None:
        cfg = debate_engine.DebateConfig(no_progress_window=3, budget_calls=2, provider_failure_fuse=2)
        self.assertEqual(
            debate_engine.check_debate_fuses({"debate_budget": {"deadline_at": time.time() - 5}}, cfg),
            "budget_exhausted",
        )
        self.assertEqual(
            debate_engine.check_debate_fuses({"debate_budget": {"provider_calls": 3}}, cfg),
            "budget_exhausted",
        )
        self.assertEqual(
            debate_engine.check_debate_fuses(
                {"debate_progress_history": ["same", "same", "same"], "plan_open_objections": []}, cfg
            ),
            "no_progress",
        )
        self.assertEqual(
            debate_engine.check_debate_fuses(
                {
                    "debate_progress_history": ["same", "same", "same"],
                    "plan_open_objections": [
                        {"id": "obj-1", "severity": "blocker", "status": "open"},
                        {"id": "obj-2", "severity": "major", "status": "open"},
                    ],
                },
                cfg,
            ),
            "deadlocked",
        )
        self.assertEqual(
            debate_engine.check_debate_fuses(
                {
                    "plan_debate_log": [
                        {"stance": "abstain", "note": "provider_error:x"},
                        {"stance": "abstain", "note": "provider_error:y"},
                    ]
                },
                cfg,
            ),
            "escalated",
        )


class CliPlanVoteDebateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name) / "collab"
        self.sid = "cli-debate"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_accept_with_response_to_resolves_objection_and_approves(self) -> None:
        from frostbyte import cli as fb_cli

        cb.update_blackboard(
            self.sid,
            {
                "plan_hash": "h1",
                "plan_negotiation_round": 1,
                "helper_plan_vote": "agree",
                "reviewer_plan_vote": "agree",
                "executor_plan_vote": "pending",
                "plan_open_objections": [
                    {"id": "obj-001", "severity": "major", "claim": "c", "status": "open"}
                ],
                "debate_verification": {"commands": ["pytest -q"], "expected": ["pass"]},
            },
            base_dir=self.cdir,
        )
        with patch.dict("os.environ", {"FROSTBYTE_COLLAB_DIR": str(self.cdir)}, clear=False):
            rc = fb_cli.main(
                [
                    "plan-vote",
                    "--sid",
                    self.sid,
                    "--vote",
                    "agree",
                    "--stance",
                    "accept",
                    "--response-to",
                    "obj-001",
                    "--reason",
                    "verified locally",
                ]
            )
        self.assertEqual(rc, 0)
        board = cb.load_blackboard(self.sid, base_dir=self.cdir)
        self.assertEqual(board["executor_plan_vote"], "agree")
        self.assertEqual(board["plan_consensus"], "approved")
        obs = board["plan_open_objections"]
        self.assertEqual(obs[0]["status"], "resolved")

    def test_accept_without_response_to_is_rejected_incomplete(self) -> None:
        from frostbyte import cli as fb_cli

        cb.update_blackboard(
            self.sid,
            {
                "plan_hash": "h1",
                "plan_negotiation_round": 1,
                "helper_plan_vote": "agree",
                "reviewer_plan_vote": "agree",
                "executor_plan_vote": "pending",
                "plan_open_objections": [
                    {"id": "obj-001", "severity": "blocker", "claim": "c", "status": "open"}
                ],
            },
            base_dir=self.cdir,
        )
        with patch.dict("os.environ", {"FROSTBYTE_COLLAB_DIR": str(self.cdir)}, clear=False):
            rc = fb_cli.main(["plan-vote", "--sid", self.sid, "--vote", "agree"])
        self.assertEqual(rc, 0)
        board = cb.load_blackboard(self.sid, base_dir=self.cdir)
        self.assertNotEqual(board["executor_plan_vote"], "agree")
        self.assertIn("main_accept_without_responses", board["debate_last_error"])


class CompositeToolsOptimizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_read_slices_same_file_multiple_slices(self) -> None:
        f = self.root / "a.py"
        f.write_text("\n".join(f"line{i}" for i in range(1, 40)), encoding="utf-8")
        out = read_slices(
            [
                {"path": "a.py", "start_line": 1, "end_line": 3},
                {"path": "a.py", "start_line": 10, "end_line": 12},
            ],
            root=self.root,
        )
        self.assertIn("1: line1", out)
        self.assertIn("10: line10", out)
        self.assertIn("12: line12", out)

    def test_apply_edits_aborts_on_concurrent_modification(self) -> None:
        f = self.root / "c.py"
        f.write_bytes(b"A = 1\n")
        real_read = Path.read_bytes
        state = {"calls": 0}

        def flaky_read(self_path: Path) -> bytes:
            if self_path.name == "c.py":
                state["calls"] += 1
                if state["calls"] >= 2:
                    return b"CHANGED = 9\n"
            return real_read(self_path)

        with patch.object(Path, "read_bytes", flaky_read):
            res = apply_edits(
                [{"path": "c.py", "target": "A = 1", "replacement": "A = 2"}], root=self.root
            )
        self.assertEqual(res["applied"], 0)
        self.assertIn("concurrent modification", res["error"])
        self.assertEqual(f.read_bytes(), b"A = 1\n")

    def test_fallback_search_reports_skipped_large_files(self) -> None:
        (self.root / "small.txt").write_text("needle here\n", encoding="utf-8")
        (self.root / "large.txt").write_text("needle " + "x" * 5000, encoding="utf-8")
        hits = _search_python_fallback(
            "needle", self.root, is_regex=False, limit=10, max_file_bytes=1000
        )
        joined = "\n".join(hits)
        self.assertIn("small.txt", joined)
        self.assertIn("skipped 1 file(s)", joined)


class DebateWiringAndSchedulingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name) / "collab"
        self.rdir = Path(self._tmp.name) / "relay"
        self.sid = "wire-sess"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_select_next_actor_runs_helper_before_main_and_routes_web_relay_blocker(self) -> None:
        board = {
            "plan_consensus": "pending",
            "plan_debate_log": [{"actor": "web_relay", "stance": "propose", "note": "plan"}],
            "debate_actor_stance": {"web_relay": "propose"},
            "plan_open_objections": [],
        }
        # After a Web Relay proposal, an independent CHALLENGER turn comes first.
        self.assertEqual(
            debate_engine.select_next_actor(board, available_actors={"web_relay", "helper", "main"}),
            "web_relay",
        )
        board["plan_debate_log"].append({"actor": "web_relay", "stance": "accept", "note": "challenged"})
        board["debate_actor_stance"]["web_relay"] = "accept"
        self.assertEqual(
            debate_engine.select_next_actor(board, available_actors={"web_relay", "helper", "main"}),
            "helper",
        )
        board["plan_open_objections"] = [
            {"id": "obj-001", "severity": "blocker", "status": "open", "raised_by": "web_relay"}
        ]
        self.assertEqual(
            debate_engine.select_next_actor(board, available_actors={"web_relay", "helper", "main"}),
            "helper",
        )
        board["helper_plan_vote"] = "agree"
        self.assertEqual(
            debate_engine.select_next_actor(board, available_actors={"web_relay", "helper", "main"}),
            "main",
        )
        # Non-web_relay proposer triggers CHALLENGER turn for web_relay.
        board_cc = {
            "plan_consensus": "negotiating",
            "plan_debate_log": [{"actor": "main", "stance": "propose", "note": "alt plan"}],
            "debate_actor_stance": {"main": "propose"},
            "plan_open_objections": [],
        }
        self.assertEqual(
            debate_engine.select_next_actor(board_cc, available_actors={"web_relay", "helper", "main"}),
            "web_relay",
        )
        board["plan_open_objections"] = [
            {"id": "obj-002", "severity": "blocker", "status": "open", "raised_by": "helper"}
        ]
        self.assertEqual(
            debate_engine.select_next_actor(board, available_actors={"web_relay", "helper", "main"}),
            "web_relay",
        )

    def test_helper_provider_uses_4096_max_tokens(self) -> None:
        captured: dict[str, object] = {}

        def fake_helper_json(prompt, **kwargs):
            captured.update(kwargs)
            return _turn(actor="helper", stance="verify")

        with patch("frostbyte.smart_router.call_helper_llm_json", side_effect=fake_helper_json):
            prov = debate_providers.HelperDebateProvider(mitm_dir=self.cdir)
            res = prov.run_turn("check claims", actor="helper")
        self.assertTrue(res.ok)
        self.assertEqual(captured.get("max_tokens"), 4096)

    def test_run_collab_job_wires_debate_engine_when_enabled(self) -> None:
        from frostbyte import smart_router

        class FakeWebProvider:
            name = "web_relay"

            def __init__(self):
                self.calls = 0

            def run_turn(self, prompt, *, actor="", packet=None):
                self.calls += 1
                stance = "propose" if self.calls == 1 else "accept"
                return debate_providers.DebateTurnResult(
                    ok=True, provider="web_relay", turn=_turn(actor="web_relay", stance=stance)
                )

        class FakeHelperProvider:
            name = "helper"

            def run_turn(self, prompt, *, actor="", packet=None):
                return debate_providers.DebateTurnResult(
                    ok=True, provider="helper", turn=_turn(actor="helper", stance="accept")
                )

        res = smart_router.run_collab_job(
            {
                "session_key": self.sid,
                "purpose": "plan",
                "prompt": "Audit and fix debate wiring",
                "collab_dir": str(self.cdir),
                "relay_dir": str(self.rdir),
                "debate_enabled": True,
                "debate_providers": {
                    "web_relay": FakeWebProvider(),
                    "helper": FakeHelperProvider(),
                },
            }
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["debate_status"], "waiting_main")
        # Flow inversion: no plan of record exists yet, so the executor authors it
        # first; remote/helper providers must not pre-approve a plan nobody wrote.
        self.assertEqual(res["board"]["helper_plan_vote"], "pending")
        self.assertEqual(res["board"]["reviewer_plan_vote"], "pending")

    def test_run_collab_job_hybrid_pack_wires_debate_without_write_lock(self) -> None:
        from frostbyte import collab_blackboard as cb, smart_router

        class FakeWebProvider:
            name = "web_relay"

            def __init__(self):
                self.calls = 0

            def run_turn(self, prompt, *, actor="", packet=None):
                self.calls += 1
                stance = "propose" if self.calls == 1 else "accept"
                return debate_providers.DebateTurnResult(
                    ok=True, provider="web_relay", turn=_turn(actor="web_relay", stance=stance)
                )

        class FakeHelperProvider:
            name = "helper"

            def run_turn(self, prompt, *, actor="", packet=None):
                return debate_providers.DebateTurnResult(
                    ok=True, provider="helper", turn=_turn(actor="helper", stance="accept")
                )

        res = smart_router.run_collab_job(
            {
                "session_key": f"{self.sid}-hybrid",
                "purpose": "hybrid_pack",
                "prompt": "Analyze architecture options",
                "collab_dir": str(self.cdir),
                "relay_dir": str(self.rdir),
                "debate_providers": {"web_relay": FakeWebProvider(), "helper": FakeHelperProvider()},
            }
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["purpose"], "hybrid_pack")
        self.assertEqual(res["debate_status"], "waiting_main")
        # hybrid_pack must NOT activate the pre-execution file write-lock.
        b = cb.load_blackboard(f"{self.sid}-hybrid", base_dir=self.cdir)
        self.assertEqual(b["plan_consensus"], "none")
        self.assertEqual(b["plan_negotiation_round"], 0)
        # Flow inversion: remote providers do not author a plan; the job parks on
        # the executor until it proposes (zero remote turns recorded).
        self.assertEqual(list(b["plan_debate_log"]), [])

    def test_stream_gemini_turn_fails_fast_on_relay_lock_timeout(self) -> None:
        from frostbyte import web_relay_client

        with patch.object(web_relay_client, "_get_relay_lock", side_effect=TimeoutError("locked")):
            with self.assertRaises(TimeoutError) as ctx:
                web_relay_client.stream_gemini_turn(
                    prompt="hi",
                    relay_id="ws_busy",
                    timeout=60,
                    base_dir=self.rdir,
                )
        self.assertIn("relay_lock_busy:ws_busy", str(ctx.exception))

    def test_debate_enabled_defaults_true_and_honors_zero_override(self) -> None:
        import os
        from frostbyte import smart_router

        env_clean = {k: v for k, v in os.environ.items() if k != "FROSTBYTE_DEBATE_ENABLED"}
        with patch.dict(os.environ, env_clean, clear=True):
            self.assertTrue(debate_engine.debate_enabled())
        with patch.dict(os.environ, {"FROSTBYTE_DEBATE_ENABLED": "0"}):
            self.assertFalse(debate_engine.debate_enabled())

        class FakeWebProvider:
            name = "web_relay"

            def __init__(self):
                self.calls = 0

            def run_turn(self, prompt, *, actor="", packet=None):
                self.calls += 1
                stance = "propose" if self.calls == 1 else "accept"
                return debate_providers.DebateTurnResult(
                    ok=True, provider="web_relay", turn=_turn(actor="web_relay", stance=stance)
                )

        with patch.dict(os.environ, env_clean, clear=True):
            res = smart_router.run_collab_job(
                {
                    "session_key": f"{self.sid}-default",
                    "purpose": "plan",
                    "prompt": "Default debate loop check",
                    "collab_dir": str(self.cdir),
                    "relay_dir": str(self.rdir),
                    "debate_providers": {"web_relay": FakeWebProvider()},
                }
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["debate_status"], "waiting_main")

    def test_run_collab_job_hybrid_pack_wires_debate_without_write_lock(self) -> None:
        from frostbyte import collab_blackboard as cb, smart_router

        class FakeWebProvider:
            name = "web_relay"

            def __init__(self):
                self.calls = 0

            def run_turn(self, prompt, *, actor="", packet=None):
                self.calls += 1
                stance = "propose" if self.calls == 1 else "accept"
                return debate_providers.DebateTurnResult(
                    ok=True, provider="web_relay", turn=_turn(actor="web_relay", stance=stance)
                )

        class FakeHelperProvider:
            name = "helper"

            def run_turn(self, prompt, *, actor="", packet=None):
                return debate_providers.DebateTurnResult(
                    ok=True, provider="helper", turn=_turn(actor="helper", stance="accept")
                )

        res = smart_router.run_collab_job(
            {
                "session_key": f"{self.sid}-hybrid",
                "purpose": "hybrid_pack",
                "prompt": "Analyze architecture options",
                "collab_dir": str(self.cdir),
                "relay_dir": str(self.rdir),
                "debate_providers": {"web_relay": FakeWebProvider(), "helper": FakeHelperProvider()},
            }
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["purpose"], "hybrid_pack")
        self.assertEqual(res["debate_status"], "waiting_main")
        # hybrid_pack must NOT activate the pre-execution file write-lock.
        b = cb.load_blackboard(f"{self.sid}-hybrid", base_dir=self.cdir)
        self.assertEqual(b["plan_consensus"], "none")
        self.assertEqual(b["plan_negotiation_round"], 0)
        # Flow inversion: remote providers do not author a plan; the job parks on
        # the executor until it proposes (zero remote turns recorded).
        self.assertEqual(list(b["plan_debate_log"]), [])

    def test_stream_gemini_turn_fails_fast_on_relay_lock_timeout(self) -> None:
        from frostbyte import web_relay_client

        with patch.object(web_relay_client, "_get_relay_lock", side_effect=TimeoutError("locked")):
            with self.assertRaises(TimeoutError) as ctx:
                web_relay_client.stream_gemini_turn(
                    prompt="hi",
                    relay_id="ws_busy",
                    timeout=60,
                    base_dir=self.rdir,
                )
        self.assertIn("relay_lock_busy:ws_busy", str(ctx.exception))

    def test_hook_keeps_conceptual_hybrid_pack_and_tri_role_qa_in_debate_purpose(self) -> None:
        import os
        from frostbyte import collab_blackboard, hook, smart_router, web_relay_store
        from frostbyte.config import Config

        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            rdir = tp / "web_relay"
            cdir = tp / "collab"
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart", "auto_route_model": "smart"},
                base_dir=rdir,
            )
            dispatched: list[dict[str, object]] = []

            def fake_dispatch(job, *, timeout_sec=0.0):
                dispatched.append(dict(job))
                return {"task_id": "task_disp1", "status": "running"}

            fake_dec = {
                "route": "hybrid_pack",
                "reason": "arch_tradeoff",
                "web_model": "thinking",
                "effort": "high",
                "relay_topic": "arch",
                "needs_local_context": False,
                "needs_project_overview": False,
                "needs_runtime_brief": False,
                "needs_git_diff": False,
                "target_hints": [],
                "router_source": "helper_llm",
                "router_model": "gemini-3.5-flash-lite",
                "helper_error": "",
                "router_ms": 5,
                "plan_prespin": False,
                "addressed_to_all_three": True,
                "quota_low": False,
            }
            env_no_pytest = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
            with (
                patch.dict(os.environ, env_no_pytest, clear=True),
                patch.object(Config, "from_env", return_value=Config(data_dir=tp)),
                patch.object(web_relay_store, "resolve_web_relay_dir", return_value=rdir),
                patch.object(collab_blackboard, "resolve_collab_dir", return_value=cdir),
                patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_dec),
                patch.object(hook, "_try_dashboard_collab_dispatch", side_effect=fake_dispatch),
            ):
                hook.handle_pre_invocation(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "sess-concept",
                        "invocationNum": 0,
                        "workspacePath": str(tp),
                        "lastUserInput": "Bandingkan dua rancangan arsitektur state in-memory vs disk",
                    },
                    config=None,
                )
            self.assertEqual(len(dispatched), 1)
            self.assertEqual(dispatched[0]["purpose"], "hybrid_pack")


class AuditAnomalyFixTests(unittest.TestCase):
    def test_hyphenated_symbol_spec_preserved(self) -> None:
        from frostbyte import smart_router as sr

        self.assertEqual(
            sr._split_path_spec("src/frostbyte/cli.py:plan-vote"),
            ("src/frostbyte/cli.py", "plan-vote"),
        )
        hints = sr._extract_file_hints(
            "NEEDS_CONTEXT: src/frostbyte/cli.py:plan-vote", None, allow_bare_dirs=True
        )
        self.assertIn("src/frostbyte/cli.py:plan-vote", hints)
        self.assertNotIn("src/frostbyte/cli.py", hints)

    def test_symbol_query_resolves_to_real_symbol_not_guessed_range(self) -> None:
        from frostbyte import smart_router as sr

        repo_root = Path(__file__).resolve().parents[1]
        block, files, _ = sr.pack_local_context(
            "",
            ["src/frostbyte/smart_router.py:run_collab_job"],
            cwd=repo_root,
            max_files=1,
            max_file_bytes=4096,
            max_total_bytes=8192,
            allow_bare_dirs=True,
        )
        self.assertIn("smart_router.py", files[0])
        self.assertIn("def run_collab_job", block)
        self.assertNotIn("def call_helper_llm_json", block)

    def test_omitted_targets_get_explicit_notice(self) -> None:
        from frostbyte import smart_router as sr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
            (root / "b.py").write_text("def b():\n    return 2\n", encoding="utf-8")
            needs = "NEEDS_CONTEXT: a.py:1-2\nNEEDS_CONTEXT: b.py:1-2"
            block, files, _hints, _helper = sr.resolve_needs_context_with_helper(
                needs,
                None,
                cwd=root,
                mitm_dir=None,
                max_files=1,
                max_file_bytes=1024,
                max_total_bytes=2048,
            )
        self.assertTrue(files)
        self.assertIn("not yet delivered", block)
        self.assertIn("b.py:1-2", block)

    def test_hook_injects_debate_packet_when_waiting_main(self) -> None:
        import os
        from frostbyte import hook, smart_router, web_relay_store
        from frostbyte.config import Config

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir = base / "collab"
            rdir = base / "web_relay"
            sid = "hook-wait-main"
            prompt = "lanjutkan perbaikan"
            cb.update_blackboard(
                sid,
                {
                    "goal_summary": prompt,
                    "primary_goal": prompt,
                    "debate_status": "waiting_main",
                    "debate_waiting_for": "main",
                    "plan_hash": "h1",
                    "plan_open_objections": [
                        {"id": "obj-001", "severity": "blocker", "claim": "c", "status": "open"}
                    ],
                },
                base_dir=cdir,
            )
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart"},
                base_dir=rdir,
            )
            fake_dec = {
                "route": "tools",
                "web_model": "fast",
                "effort": "low",
                "router_source": "test",
                "router_ms": 1,
                "reason": "test",
                "requires_post_review": False,
            }
            with patch.dict(
                os.environ,
                {
                    "FROSTBYTE_COLLAB_DIR": str(cdir),
                    "FROSTBYTE_WEB_RELAY_DIR": str(rdir),
                    "FROSTBYTE_MITM_DIR": str(base / "mitm"),
                },
                clear=False,
            ), patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_dec), patch.object(
                smart_router, "compute_git_diff_hash", return_value=""
            ):
                out = hook.handle_pre_invocation(
                    {
                        "conversationId": sid,
                        "prompt": prompt,
                        "invocationNum": 0,
                        "workspacePath": str(base),
                    },
                    config=Config(data_dir=base / "data"),
                    relay_base_dir=rdir,
                )
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("FrostByte Execution Brief", msg)
        self.assertIn("Main IDE Turn", msg)
        self.assertIn("--response-to obj-001", msg)
        self.assertIn("OPEN objections to answer: obj-001", msg)
        self.assertIn("plan-debate-log", msg)

    def test_new_plan_hash_supersedes_old_objections_and_allows_consensus(self) -> None:
        from frostbyte import collab_blackboard

        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "collab"
            sid = "sess-supersede"
            collab_blackboard.record_plan_vote(
                sid,
                plan_hash="oldhash111111111",
                helper_vote="object",
                actor_role="helper",
                objection_note="truncated patch",
                base_dir=cdir,
            )
            collab_blackboard.update_blackboard(
                sid,
                {
                    "plan_open_objections": [
                        {
                            "id": "obj-old-1",
                            "owner": "helper",
                            "severity": "blocker",
                            "status": "open",
                            "message": "truncated patch",
                        }
                    ]
                },
                base_dir=cdir,
            )
            b_old = collab_blackboard.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(collab_blackboard.compute_plan_consensus(b_old), "rejected")

            # New plan_hash supersedes old votes and old open objections.
            collab_blackboard.record_plan_vote(
                sid,
                plan_hash="newhash222222222",
                reviewer_vote="agree",
                actor_role="reviewer",
                base_dir=cdir,
            )
            collab_blackboard.record_plan_vote(
                sid,
                plan_hash="newhash222222222",
                helper_vote="agree",
                actor_role="helper",
                base_dir=cdir,
            )
            b_final = collab_blackboard.record_plan_vote(
                sid,
                plan_hash="newhash222222222",
                executor_vote="agree",
                actor_role="executor",
                base_dir=cdir,
            )
            self.assertEqual(collab_blackboard.compute_plan_consensus(b_final), "approved")
            self.assertTrue(collab_blackboard.is_plan_approved(b_final, "newhash222222222"))
            self.assertEqual(b_final["plan_open_objections"][0]["status"], "superseded")

    def test_followup_tools_turn_resets_stale_rejected_prespin_without_active_plan(self) -> None:
        import os

        from frostbyte import collab_blackboard, hook, smart_router, web_relay_store
        from frostbyte.config import Config

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir = base / "collab"
            rdir = base / "relay"
            sid = "sess-stale-prespin"
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart"},
                base_dir=rdir,
            )
            collab_blackboard.update_blackboard(
                sid,
                {
                    "goal_summary": "Audit arsitektur",
                    "primary_goal": "Audit arsitektur",
                    "last_route": "web_relay",
                    "last_audit_plan": {},
                },
                base_dir=cdir,
            )
            collab_blackboard.record_plan_vote(
                sid,
                plan_hash="138cb1f72172024e",
                helper_vote="object",
                actor_role="helper",
                objection_note="prespin rejected",
                base_dir=cdir,
            )
            fake_dec = {
                "route": "tools",
                "web_model": "fast",
                "effort": "low",
                "router_source": "test",
                "router_ms": 1,
                "reason": "test",
                "requires_post_review": False,
            }
            with patch.dict(
                os.environ,
                {
                    "FROSTBYTE_COLLAB_DIR": str(cdir),
                    "FROSTBYTE_WEB_RELAY_DIR": str(rdir),
                    "FROSTBYTE_MITM_DIR": str(base / "mitm"),
                },
                clear=False,
            ), patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_dec), patch.object(
                smart_router, "compute_git_diff_hash", return_value=""
            ):
                hook.handle_pre_invocation(
                    {
                        "conversationId": sid,
                        "prompt": "saya setuju",
                        "invocationNum": 0,
                        "workspacePath": str(base),
                    },
                    config=Config(data_dir=base / "data"),
                    relay_base_dir=rdir,
                )
            board = collab_blackboard.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(collab_blackboard.compute_plan_consensus(board), "none")
            self.assertEqual(board.get("helper_plan_vote"), "pending")
            self.assertEqual(board.get("plan_hash"), "")

    def test_pre_dispatched_task_avoids_subagent_spawn_and_timed_out_prespin_fails_open(self) -> None:
        import os

        from frostbyte import collab_blackboard, hook, smart_router, web_relay_store
        from frostbyte.config import Config

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir = base / "collab"
            rdir = base / "relay"
            sid = "sess-anti-stall"
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart"},
                base_dir=rdir,
            )
            fake_dec = {
                "route": "web_relay",
                "web_model": "fast",
                "effort": "low",
                "router_source": "test",
                "router_ms": 1,
                "reason": "test",
                "addressed_to_all_three": True,
                "requires_post_review": False,
            }
            env_no_pytest = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
            env_no_pytest.update(
                {
                    "FROSTBYTE_COLLAB_DIR": str(cdir),
                    "FROSTBYTE_WEB_RELAY_DIR": str(rdir),
                    "FROSTBYTE_MITM_DIR": str(base / "mitm"),
                }
            )
            with patch.dict(
                os.environ,
                env_no_pytest,
                clear=True,
            ), patch.object(
                web_relay_store, "resolve_web_relay_dir", return_value=rdir
            ), patch.object(
                collab_blackboard, "resolve_collab_dir", return_value=cdir
            ), patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_dec), patch.object(
                hook, "_try_dashboard_collab_dispatch", return_value={"task_id": "task_pre_999", "status": "running"}
            ):
                out = hook.handle_pre_invocation(
                    {
                        "conversationId": sid,
                        "prompt": "Diskusikan arsitektur ini",
                        "invocationNum": 0,
                        "workspacePath": str(base),
                    },
                    config=Config(data_dir=base / "data"),
                )
            msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("pre_dispatched_task_id=task_pre_999", msg)
            self.assertIn("do NOT spawn a `fb-web-relay` subagent", msg)

            # Timed-out prespin task with pending votes must fail open on write-gate instead of deadlocking.
            collab_blackboard.set_pending_web_task(
                sid,
                task_id="task_prespin_timeout",
                purpose="plan",
                model="fast",
                relay_id="ws_test",
                status="running",
                base_dir=cdir,
            )
            collab_blackboard.update_blackboard(
                sid,
                {
                    "plan_negotiation_round": 1,
                    "helper_plan_vote": "pending",
                    "reviewer_plan_vote": "pending",
                },
                base_dir=cdir,
            )
            with patch.object(collab_blackboard, "resolve_collab_dir", return_value=cdir), patch.object(
                web_relay_store, "resolve_web_relay_dir", return_value=rdir
            ), patch.object(
                web_relay_store,
                "load_task",
                return_value={"task_id": "task_prespin_timeout", "status": "timed_out"},
            ):
                gate_res = hook._check_collab_write_lock(sid)
            self.assertIsNone(gate_res)

    def test_tools_turn0_prespin_activates_gate_and_running_debate_status(self) -> None:
        import os

        from frostbyte import collab_blackboard, hook, smart_router, web_relay_store
        from frostbyte.config import Config

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir = base / "collab"
            rdir = base / "relay"
            sid = "sess-tools-turn0"
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart"},
                base_dir=rdir,
            )
            fake_dec = {
                "route": "tools",
                "web_model": "fast",
                "effort": "low",
                "router_source": "test",
                "router_ms": 1,
                "reason": "test",
                "plan_prespin": True,
                "requires_post_review": True,
                "target_hints": [],
            }
            env_no_pytest = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
            env_no_pytest.update(
                {
                    "FROSTBYTE_COLLAB_DIR": str(cdir),
                    "FROSTBYTE_WEB_RELAY_DIR": str(rdir),
                    "FROSTBYTE_MITM_DIR": str(base / "mitm"),
                }
            )
            with patch.dict(
                os.environ,
                env_no_pytest,
                clear=True,
            ), patch.object(
                web_relay_store, "resolve_web_relay_dir", return_value=rdir
            ), patch.object(
                collab_blackboard, "resolve_collab_dir", return_value=cdir
            ), patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_dec), patch.object(
                hook, "_try_dashboard_collab_dispatch", return_value={"task_id": "task_prespin_1", "status": "running"}
            ):
                out = hook.handle_pre_invocation(
                    {
                        "conversationId": sid,
                        "prompt": "Audit dan perbaiki timeout di src/frostbyte/web_relay_client.py",
                        "invocationNum": 0,
                        "workspacePath": str(base),
                    },
                    config=Config(data_dir=base / "data"),
                )
            board = collab_blackboard.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(board.get("plan_negotiation_round"), 1)
            self.assertEqual(board.get("debate_status"), "running")
            msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Pre-Execution Gate: ACTIVE", msg)

    def test_brand_new_session_after_session_start_is_not_skipped_as_resumed_step(self) -> None:
        import json
        import os

        from frostbyte import collab_blackboard, hook, smart_router, web_relay_store
        from frostbyte.config import Config

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir = base / "collab"
            rdir = base / "relay"
            sid = "sess-brand-new-after-ss"
            tpath = base / "transcript.jsonl"
            tpath.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "step_index": 0,
                                "source": "USER_EXPLICIT",
                                "type": "USER_INPUT",
                                "content": "<USER_REQUEST>\nAudit koneksi putus di web_relay_client.py\n</USER_REQUEST>",
                            }
                        ),
                        json.dumps(
                            {
                                "step_index": 1,
                                "source": "SYSTEM_SDK",
                                "type": "SYSTEM_MESSAGE",
                                "content": "The following system message was injected by a SessionStart hook:\n[Workspace Snapshot]",
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart"},
                base_dir=rdir,
            )
            fake_dec = {
                "route": "tools",
                "web_model": "fast",
                "effort": "low",
                "router_source": "test",
                "router_ms": 1,
                "reason": "test",
                "plan_prespin": True,
                "requires_post_review": True,
                "target_hints": [],
            }
            env_no_pytest = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
            env_no_pytest.update(
                {
                    "FROSTBYTE_COLLAB_DIR": str(cdir),
                    "FROSTBYTE_WEB_RELAY_DIR": str(rdir),
                    "FROSTBYTE_MITM_DIR": str(base / "mitm"),
                }
            )
            with patch.dict(
                os.environ,
                env_no_pytest,
                clear=True,
            ), patch.object(
                web_relay_store, "resolve_web_relay_dir", return_value=rdir
            ), patch.object(
                collab_blackboard, "resolve_collab_dir", return_value=cdir
            ), patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_dec), patch.object(
                hook, "_try_dashboard_collab_dispatch", return_value={"task_id": "task_ss_1", "status": "running"}
            ):
                out = hook.handle_pre_invocation(
                    {
                        "conversationId": sid,
                        "transcriptPath": str(tpath),
                        "invocationNum": 0,
                        "workspacePath": str(base),
                    },
                    config=Config(data_dir=base / "data"),
                )
            self.assertIn("injectSteps", out)
            msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Pre-Execution Gate: ACTIVE", msg)


class TestWebRelayProviderRecovery(unittest.TestCase):
    def test_retries_3_times_with_cdp_recovery_and_1_to_2s_intervals_before_succeeding(self) -> None:
        from frostbyte import smart_router, web_relay_client, web_relay_store

        provider = debate_providers.WebRelayDebateProvider(relay_id="r1", timeout_sec=30)
        valid_turn = json.dumps(_turn(actor="web_relay", stance="propose"))
        outcomes = [
            {"status": "completed", "display_text": ""},
            {"status": "timed_out", "display_text": ""},
            {"status": "failed", "display_text": ""},
            {"status": "completed", "display_text": valid_turn},
        ]
        sleep_calls: list[float] = []
        cdp_calls: list[dict] = []

        def fake_start(**_kw):
            return {"task_id": f"t_{len(sleep_calls)}"}

        def fake_wait(_tid, **_kw):
            return outcomes.pop(0)

        def fake_recover(**kw):
            cdp_calls.append(kw)
            return {"triggered": True, "logged_in": True}

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(web_relay_store, "resolve_web_relay_dir", return_value=Path(tmp)),
            patch.object(web_relay_store, "get_active_account_id", return_value="acct_1"),
            patch.object(web_relay_client, "start_background_turn", side_effect=fake_start) as m_start,
            patch.object(smart_router, "_wait_until_terminal", side_effect=fake_wait),
            patch.object(web_relay_client, "_recover_cdp_session_with_backoff", side_effect=fake_recover),
            patch("time.sleep", side_effect=lambda s: sleep_calls.append(float(s))),
        ):
            res = provider.run_turn("review this", actor="web_relay")

        self.assertTrue(res.ok)
        self.assertIsNotNone(res.turn)
        self.assertEqual(m_start.call_count, 4)
        self.assertEqual(sleep_calls, [1.0, 1.5, 2.0])
        self.assertEqual(len(cdp_calls), 3)

    def test_exhausts_3_retries_and_returns_not_ok_without_approving(self) -> None:
        from frostbyte import smart_router, web_relay_client, web_relay_store

        provider = debate_providers.WebRelayDebateProvider(relay_id="r1", timeout_sec=30)
        sleep_calls: list[float] = []
        cdp_calls: list[dict] = []

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(web_relay_store, "resolve_web_relay_dir", return_value=Path(tmp)),
            patch.object(web_relay_store, "get_active_account_id", return_value="acct_1"),
            patch.object(web_relay_client, "start_background_turn", return_value={"task_id": "t_1"}) as m_start,
            patch.object(smart_router, "_wait_until_terminal", return_value={"status": "completed", "display_text": ""}),
            patch.object(
                web_relay_client,
                "_recover_cdp_session_with_backoff",
                side_effect=lambda **kw: cdp_calls.append(kw) or {"triggered": True, "logged_in": False},
            ),
            patch("time.sleep", side_effect=lambda s: sleep_calls.append(float(s))),
        ):
            res = provider.run_turn("review this", actor="web_relay")

        self.assertFalse(res.ok)
        self.assertEqual(res.error, "web_relay_empty")
        self.assertEqual(m_start.call_count, 4)
        self.assertEqual(sleep_calls, [1.0, 1.5, 2.0])
        self.assertEqual(len(cdp_calls), 3)

    def test_honors_zero_retries_and_tight_deadline_skips_cdp_recovery(self) -> None:
        from frostbyte import smart_router, web_relay_client, web_relay_store

        p0 = debate_providers.WebRelayDebateProvider(relay_id="r0", timeout_sec=30, max_retries=0)
        self.assertEqual(p0.max_retries, 0)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(web_relay_store, "resolve_web_relay_dir", return_value=Path(tmp)),
            patch.object(web_relay_store, "get_active_account_id", return_value="acct_1"),
            patch.object(web_relay_client, "start_background_turn", return_value={"task_id": "t_0"}) as m_start,
            patch.object(smart_router, "_wait_until_terminal", return_value={"status": "failed", "display_text": ""}),
            patch.object(web_relay_client, "_recover_cdp_session_with_backoff") as m_cdp,
            patch("time.sleep") as m_sleep,
        ):
            res0 = p0.run_turn("review this", actor="web_relay")

        self.assertFalse(res0.ok)
        self.assertEqual(res0.error, "web_relay_failed")
        self.assertEqual(m_start.call_count, 1)
        self.assertEqual(m_cdp.call_count, 0)
        self.assertEqual(m_sleep.call_count, 0)

        # Near deadline (<12s left): rem_fn(0) returns < 12 and cancels orphaned running task
        p1 = debate_providers.WebRelayDebateProvider(relay_id="r1", timeout_sec=15, max_retries=1, retry_intervals=(0.01,))
        self.assertEqual(p1.max_retries, 1)
        clock = {"t": 100.0}

        def fake_mono() -> float:
            return clock["t"]

        def fake_wait_seq(_tid, **_kw):
            if len(observed_rem) == 0 and _tid == "t_a":
                clock["t"] += 10.0  # only 5s left (< 12s CDP threshold)
                return {"status": "running", "display_text": ""}
            return {"status": "completed", "display_text": valid_turn}

        observed_rem: list[int] = []

        def fake_cdp(**kw):
            observed_rem.append(int(kw["rem_fn"](0)))
            return {"triggered": False, "status": "skipped", "logged_in": False}

        valid_turn = json.dumps(_turn(actor="web_relay", stance="propose"))
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(web_relay_store, "resolve_web_relay_dir", return_value=Path(tmp)),
            patch.object(web_relay_store, "get_active_account_id", return_value="acct_1"),
            patch.object(web_relay_client, "start_background_turn", side_effect=[{"task_id": "t_a"}, {"task_id": "t_b"}]),
            patch.object(smart_router, "_wait_until_terminal", side_effect=fake_wait_seq),
            patch.object(web_relay_client, "cancel_task") as m_cancel,
            patch.object(web_relay_client, "_recover_cdp_session_with_backoff", side_effect=fake_cdp),
            patch("time.monotonic", side_effect=fake_mono),
            patch("time.sleep"),
        ):
            res1 = p1.run_turn("review this", actor="web_relay")

        self.assertTrue(res1.ok)
        self.assertEqual(observed_rem, [5])
        m_cancel.assert_called_once()


class TriRoleNaturalFlowTests(unittest.TestCase):
    def test_prespin_pending_does_not_leak_to_fb_web_status_instruction(self) -> None:
        import os

        from frostbyte import collab_blackboard, hook, smart_router, web_relay_store
        from frostbyte.config import Config

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir = base / "collab"
            rdir = base / "relay"
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart"},
                base_dir=rdir,
            )
            fake_dec = {
                "route": "web_relay",
                "web_model": "fast",
                "effort": "low",
                "router_source": "test",
                "router_ms": 1,
                "reason": "test",
                "addressed_to_all_three": True,
                "requires_post_review": False,
                "helper_note": "Short helper note.",
            }
            env_no_pytest = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
            env_no_pytest.update(
                {
                    "FROSTBYTE_COLLAB_DIR": str(cdir),
                    "FROSTBYTE_WEB_RELAY_DIR": str(rdir),
                    "FROSTBYTE_MITM_DIR": str(base / "mitm"),
                }
            )
            with (
                patch.dict(os.environ, env_no_pytest, clear=True),
                patch.object(web_relay_store, "resolve_web_relay_dir", return_value=rdir),
                patch.object(collab_blackboard, "resolve_collab_dir", return_value=cdir),
                patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_dec),
                patch.object(
                    hook,
                    "_try_dashboard_collab_dispatch",
                    return_value={"ok": True, "task_id": "prespin_pending", "status": "running", "debate_managed": True},
                ),
            ):
                out = hook.handle_pre_invocation(
                    {
                        "conversationId": "sess-prespin-guard",
                        "prompt": "Kalian bertiga diskusikan opsi desain ini",
                        "invocationNum": 0,
                        "workspacePath": str(base),
                    },
                    config=Config(data_dir=base / "data"),
                )
            msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertNotIn("prespin_pending", msg)
            self.assertNotIn("fb_web_status(task_id=\"prespin_pending\"", msg)
            self.assertIn("fb-web-relay", msg)

    def test_helper_note_allows_1200_chars_for_addressed_to_all_three(self) -> None:
        import os

        from frostbyte import collab_blackboard, hook, smart_router, web_relay_store
        from frostbyte.config import Config

        long_note = " ".join(f"branch{i}" for i in range(180))  # > 1200 chars
        self.assertGreater(len(long_note), 1200)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir = base / "collab"
            rdir = base / "relay"
            mdir = base / "mitm"
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart"},
                base_dir=rdir,
            )
            fake_resp = {
                "route": "web_relay",
                "mutates_or_executes": False,
                "needs_project_overview": False,
                "needs_local_context": False,
                "needs_git_diff": False,
                "needs_runtime_brief": False,
                "meta_orchestrator_audit": False,
                "addressed_to_all_three": True,
                "target_hints": [],
                "web_model": "fast",
                "plan_prespin": False,
                "requires_post_review": False,
                "helper_note": long_note,
                "reason": "tri-role discussion",
            }
            with patch.object(smart_router, "call_helper_llm_json", return_value=fake_resp):
                dec = smart_router.classify_prompt_hybrid(
                    "Kalian bertiga bahas ide ini",
                    workspace_cwd=base,
                    mitm_dir=mdir,
                    web_state={"logged_in": True, "auto_route": True, "auto_route_policy": "smart"},
                )
            note = str(dec.get("helper_note") or "")
            self.assertGreater(len(note), 1000)
            self.assertLessEqual(len(note), 1200)

            seen_dispatch: list[dict] = []

            def fake_dispatch(payload, **kw):
                seen_dispatch.append(payload if isinstance(payload, dict) else {"prompt": payload, **kw})
                return None

            env_no_pytest = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
            with (
                patch.dict(os.environ, env_no_pytest, clear=True),
                patch.object(Config, "from_env", return_value=Config(data_dir=base / "data")),
                patch.object(web_relay_store, "resolve_web_relay_dir", return_value=rdir),
                patch.object(collab_blackboard, "resolve_collab_dir", return_value=cdir),
                patch.object(smart_router, "classify_prompt_hybrid", return_value=dec),
                patch.object(hook, "_try_dashboard_collab_dispatch", side_effect=fake_dispatch),
            ):
                hook.handle_pre_invocation(
                    {
                        "hookEventName": "PreInvocation",
                        "conversationId": "sess-helper-1200",
                        "invocationNum": 0,
                        "workspacePath": str(base),
                        "lastUserInput": "Kalian bertiga bahas ide ini",
                    },
                    config=None,
                )
            self.assertEqual(len(seen_dispatch), 1)
            self.assertIn(note, seen_dispatch[0]["prompt"])

    def test_pack_collab_brief_uses_natural_roundtable_for_tri_role_qa(self) -> None:
        from frostbyte import smart_router

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            tri_brief = smart_router.pack_collab_brief(
                session_key="sess-tri-brief",
                decision={"route": "hybrid_pack", "addressed_to_all_three": True, "web_model": "fast"},
                collab_dir=base / "collab",
            )
            self.assertIn("Roundtable Mode (Natural Root-Branching)", tri_brief)
            self.assertNotIn("fb.debate.turn.v1", tri_brief)
            self.assertNotIn("ALWAYS end with `NEEDS_LOCAL_TOOLS:", tri_brief)

            normal_brief = smart_router.pack_collab_brief(
                session_key="sess-normal-brief",
                decision={"route": "web_relay", "addressed_to_all_three": False, "web_model": "pro"},
                collab_dir=base / "collab",
            )
            self.assertIn("fb.debate.turn.v1", normal_brief)
            self.assertIn("ALWAYS end with `NEEDS_LOCAL_TOOLS:", normal_brief)

    def test_tri_role_qa_not_hijacked_when_answer_includes_fix_plan(self) -> None:
        import os
        from frostbyte import collab_blackboard, hook, smart_router, web_relay_store
        from frostbyte.config import Config

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir = base / "collab"
            rdir = base / "relay"
            web_relay_store.update_state(
                {"logged_in": True, "auto_route": True, "auto_route_policy": "smart"},
                base_dir=rdir,
            )
            fake_dec = {
                "route": "web_relay",
                "web_model": "fast",
                "effort": "low",
                "router_source": "test",
                "router_ms": 1,
                "reason": "test",
                "addressed_to_all_three": True,
                "requires_post_review": False,
                "helper_note": "[root] Check prompt framing.",
            }
            env_no_pytest = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
            env_no_pytest.update(
                {
                    "FROSTBYTE_COLLAB_DIR": str(cdir),
                    "FROSTBYTE_WEB_RELAY_DIR": str(rdir),
                    "FROSTBYTE_MITM_DIR": str(base / "mitm"),
                }
            )
            with (
                patch.dict(os.environ, env_no_pytest, clear=True),
                patch.object(web_relay_store, "resolve_web_relay_dir", return_value=rdir),
                patch.object(collab_blackboard, "resolve_collab_dir", return_value=cdir),
                patch.object(smart_router, "classify_prompt_hybrid", return_value=fake_dec),
                patch.object(
                    hook,
                    "_try_dashboard_collab_dispatch",
                    return_value={
                        "ok": True,
                        "task_id": "task_done_fix",
                        "status": "completed",
                        "text": "Good idea [branch-1].\nNEEDS_LOCAL_TOOLS: patch hook\nFIX_PLAN: hook.py",
                        "model_display": "gemini-4-hydrogen",
                    },
                ),
            ):
                out = hook.handle_pre_invocation(
                    {
                        "conversationId": "sess-tri-fixplan",
                        "prompt": "Kalian bertiga bahas ide ini",
                        "invocationNum": 0,
                        "workspacePath": str(base),
                    },
                    config=Config(data_dir=base / "data"),
                )
            msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("mode=tri_role_qa", msg)
            self.assertIn("[1. Helper - gemini-3.5-flash-lite]", msg)
            self.assertIn("[3. Main IDE Executor]", msg)
            self.assertIn("NEEDS_LOCAL_TOOLS", msg)

    def test_write_gate_reports_low_confidence_instead_of_plan_hash_mismatch(self) -> None:
        from frostbyte import collab_blackboard, hook

        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "collab"
            sid = "sess-low-conf-diag"
            collab_blackboard.update_blackboard(
                sid,
                {
                    "plan_hash": "h-strict",
                    "plan_negotiation_round": 1,
                    "plan_consensus": "negotiating",
                    "helper_plan_vote": "agree",
                    "reviewer_plan_vote": "agree",
                    "executor_plan_vote": "agree",
                    "debate_status": "low_confidence",
                    "debate_actor_confidence": {"web_relay": 0.82, "helper": 0.92, "main": 0.92},
                    "debate_quality": {"grounded_ratio": 1.0},
                    "debate_agreed_contract": [{"name": "c1"}],
                    "debate_contract_signoffs": {"helper": ["c1"], "web_relay": ["c1"], "main": ["c1"]},
                },
                base_dir=cdir,
            )
            with patch.object(collab_blackboard, "resolve_collab_dir", return_value=cdir):
                denial = hook._check_collab_write_lock(sid)
            self.assertIsNotNone(denial)
            reason = str(denial.get("reason") or "")
            self.assertIn("low_confidence", reason)
            self.assertIn("web_relay=0.82<0.85", reason)
            self.assertNotIn("plan_hash mismatch", reason)

    def test_plan_vote_agree_redispatches_bounded_when_low_confidence(self) -> None:
        from frostbyte import cli, collab_blackboard, smart_router, web_relay_store

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir = base / "collab"
            rdir = base / "relay"
            mdir = base / "mitm"
            sid = "sess-agree-wake"
            board = collab_blackboard.update_blackboard(
                sid,
                {
                    "workspace_cwd": str(base),
                    "plan_hash": "h-wake",
                    "plan_negotiation_round": 1,
                    "plan_consensus": "negotiating",
                    "helper_plan_vote": "agree",
                    "reviewer_plan_vote": "agree",
                    "executor_plan_vote": "agree",
                    "debate_status": "low_confidence",
                    "debate_actor_confidence": {"web_relay": 0.82, "helper": 0.92, "main": 0.92},
                    "debate_quality": {"grounded_ratio": 1.0},
                    "debate_agreed_contract": [{"name": "c1"}],
                    "debate_contract_signoffs": {"helper": ["c1"], "web_relay": ["c1"], "main": ["c1"]},
                },
                base_dir=cdir,
            )
            dispatched: list[dict] = []

            def _fake_trigger(job, **_kw):
                dispatched.append(dict(job))
                return True

            with (
                patch.object(collab_blackboard, "resolve_collab_dir", return_value=cdir),
                patch.object(web_relay_store, "resolve_web_relay_dir", return_value=rdir),
                patch.object(smart_router, "trigger_collab_job_async", side_effect=_fake_trigger),
            ):
                d1, g1, a1 = cli._maybe_redispatch_after_agree(sid, board, max_retries=2)
                b2 = collab_blackboard.load_blackboard(sid, base_dir=cdir)
                d2, g2, a2 = cli._maybe_redispatch_after_agree(sid, b2, max_retries=2)
                b3 = collab_blackboard.load_blackboard(sid, base_dir=cdir)
                d3, g3, a3 = cli._maybe_redispatch_after_agree(sid, b3, max_retries=2)
            self.assertTrue(d1)
            self.assertTrue(d2)
            self.assertFalse(d3)
            self.assertEqual(g1, "low_confidence")
            self.assertEqual(a1, "web_relay")
            self.assertEqual(len(dispatched), 2)
            self.assertEqual(collab_blackboard.compute_debate_quality_gate(b3), "low_confidence")

    def test_select_next_actor_unverified_claims_skips_nonblocking_claim(self) -> None:
        from frostbyte import debate_engine

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "src").mkdir()
            (ws / "src" / "shared.py").write_text("x = 1\n", encoding="utf-8")
            (ws / "src" / "missing_secret.py").write_text("secret = 1\n", encoding="utf-8")
            board = {
                "workspace_cwd": str(ws),
                "plan_hash": "h-unv",
                "plan_consensus": "negotiating",
                "helper_plan_vote": "agree",
                "reviewer_plan_vote": "agree",
                "executor_plan_vote": "agree",
                "debate_actor_stance": {"web_relay": "accept", "helper": "accept", "main": "accept"},
                "debate_actor_confidence": {"web_relay": 0.92, "helper": 0.92, "main": 0.92},
                "debate_shared_slices": [{"ref": "src/shared.py:1-1", "content": "x = 1"}],
                "debate_unverified_claims": {
                    "web_relay": ["src/shared.py:1 is already shared"],
                    "helper": ["src/missing_secret.py:99 needs verification"],
                },
                "plan_debate_log": [
                    {"role": "web_relay", "stance": "propose", "note": "p"},
                    {"role": "helper", "stance": "accept", "note": "ok"},
                ],
            }
            self.assertEqual(debate_engine.select_next_actor(board), "helper")

    def test_delta_prompt_and_pack_collab_brief_preserve_gate_constraints(self) -> None:
        from frostbyte import debate_engine, smart_router

        board = {
            "session_key": "sess-delta-cons",
            "plan_hash": "",
            "plan_negotiation_round": 2,
            "debate_actor_confidence": {"web_relay": 0.78, "helper": 0.92, "main": 0.92},
            "debate_agreed_contract": [{"name": "pytest", "type": "exit_code", "value": "0"}],
            "plan_debate_log": [{"role": "helper", "stance": "accept", "note": "ok"}],
            "debate_shared_slices": [],
            "plan_open_objections": [],
        }
        marker = {"log_len": 0, "slice_refs": [], "objection_sigs": [], "contract_items": [], "closed_objection_ids": []}
        dp = debate_engine._build_delta_prompt(board, "web_relay", marker)
        self.assertNotIn("plan_hash=n/a", dp)
        self.assertIn("contract_confirmed", dp)
        self.assertIn("what_if_risks", dp)
        self.assertIn("confidence>=0.85", dp)
        self.assertIn("low_confidence", dp)

        with tempfile.TemporaryDirectory() as tmp:
            brief = smart_router.pack_collab_brief(
                session_key="sess-brief-cons",
                decision={"route": "web_relay", "addressed_to_all_three": False},
                collab_dir=Path(tmp),
            )
        self.assertIn("what_if_risks[]", brief)
        self.assertIn("contract_confirmed[]", brief)
        self.assertIn("confidence >= 0.85", brief)

    def test_write_gate_reports_convergence_gate_instead_of_plan_hash_mismatch(self) -> None:
        from frostbyte import collab_blackboard, hook

        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "collab"
            sid = "sess-conv-diag"
            collab_blackboard.update_blackboard(
                sid,
                {
                    "plan_hash": "h-nochall",
                    "plan_negotiation_round": 1,
                    "plan_consensus": "negotiating",
                    "helper_plan_vote": "agree",
                    "reviewer_plan_vote": "agree",
                    "executor_plan_vote": "agree",
                    "debate_actor_confidence": {"web_relay": 0.92, "helper": 0.92, "main": 0.92},
                    "debate_quality": {"grounded_ratio": 1.0},
                    "debate_verification": {},
                },
                base_dir=cdir,
            )
            with patch.object(collab_blackboard, "resolve_collab_dir", return_value=cdir):
                denial = hook._check_collab_write_lock(sid)
            self.assertIsNotNone(denial)
            reason = str(denial.get("reason") or "")
            self.assertIn("convergence gate no_verification", reason)
            self.assertNotIn("plan_hash mismatch", reason)

    def test_plan_vote_agree_surfaces_redispatch_error_and_convergence(self) -> None:
        import io
        import json
        import os
        from contextlib import redirect_stdout
        from frostbyte import cli, collab_blackboard

        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "collab"
            sid = "sess-redispatch-err"
            collab_blackboard.update_blackboard(
                sid,
                {
                    "plan_hash": "h-err",
                    "plan_negotiation_round": 1,
                    "plan_consensus": "negotiating",
                    "helper_plan_vote": "agree",
                    "reviewer_plan_vote": "agree",
                    "debate_actor_confidence": {"web_relay": 0.92, "helper": 0.92},
                    "debate_quality": {"grounded_ratio": 1.0},
                },
                base_dir=cdir,
            )
            buf = io.StringIO()
            env_clean = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
            with (
                patch.dict(os.environ, env_clean, clear=True),
                patch.object(collab_blackboard, "resolve_collab_dir", return_value=cdir),
                patch.object(cli, "_maybe_redispatch_after_agree", side_effect=RuntimeError("boom")),
                redirect_stdout(buf),
            ):
                rc = cli.main(
                    [
                        "plan-vote",
                        "--sid",
                        sid,
                        "--vote",
                        "agree",
                        "--stance",
                        "accept",
                        "--reasoning",
                        "verified",
                        "--confidence",
                        "0.92",
                        "--plan-hash",
                        "h-err",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue().strip())
            self.assertIn("RuntimeError: boom", payload.get("redispatch_error") or "")
            self.assertTrue(payload.get("convergence"))

    def test_format_debate_packet_collapses_closed_objections_but_keeps_open_verbatim(self) -> None:
        from frostbyte import collab_blackboard as cb

        board = {
            "plan_hash": "opt-a-v1",
            "debate_status": "negotiating",
            "plan_open_objections": [
                {
                    "id": "obj-closed",
                    "severity": "major",
                    "status": "resolved",
                    "claim": "CLOSED_CLAIM_SHOULD_NOT_REPEAT",
                    "requested_change": "CLOSED_CHANGE_SHOULD_NOT_REPEAT",
                    "resolved_by": "helper",
                },
                {
                    "id": "obj-open",
                    "severity": "blocker",
                    "status": "open",
                    "claim": "OPEN_CLAIM_MUST_STAY",
                    "requested_change": "OPEN_CHANGE_MUST_STAY",
                },
            ],
        }
        pkt = cb.format_debate_packet(board)
        self.assertIn("obj-closed [major] resolved (by helper)", pkt)
        self.assertNotIn("CLOSED_CLAIM_SHOULD_NOT_REPEAT", pkt)
        self.assertIn("obj-open [blocker] open: OPEN_CLAIM_MUST_STAY", pkt)
        self.assertIn("OPEN_CHANGE_MUST_STAY", pkt)

    def test_full_debate_prompt_omits_duplicate_plan_text_when_in_recent_log(self) -> None:
        from frostbyte import debate_engine

        unique_plan = "UNIQUE_PLAN_BODY_9911"
        board = {
            "session_key": "sess-dedup-plan",
            "goal_summary": "test",
            "plan_hash": "opt-b-v1",
            "plan_debate_log": [
                {"round": 0, "role": "reviewer", "stance": "propose", "vote": "agree", "note": unique_plan}
            ],
        }
        prompt = debate_engine._build_full_debate_prompt(board, "helper")
        self.assertEqual(prompt.count(unique_plan), 1)
        self.assertNotIn("\nCurrent Plan:\n", prompt)

        fallback_board = {
            "session_key": "sess-fallback-plan",
            "goal_summary": "test",
            "plan_hash": "opt-b-v2",
            "last_audit_plan": {"text": "FALLBACK_PLAN_BODY_8822"},
            "plan_debate_log": [],
        }
        fb_prompt = debate_engine._build_full_debate_prompt(fallback_board, "helper")
        self.assertIn("Current Plan:\nFALLBACK_PLAN_BODY_8822", fb_prompt)

    def test_format_debate_packet_compacts_old_unreferenced_slices_and_keeps_byte_stable_prefix(self) -> None:
        from frostbyte import collab_blackboard as cb

        slices = [
            {"ref": f"src/old_{i}.py:1-10", "content": f"OLD_CONTENT_{i}_" + ("x" * 120)}
            for i in range(6)
        ]
        # Mark old_1.py as referenced by an open objection -> must stay expanded!
        board_t1 = {
            "plan_hash": "opt-c-v1",
            "goal_summary": "Keep cache prefix stable",
            "debate_status": "negotiating",
            "debate_waiting_for": "helper",
            "debate_agreed_contract": [
                {"type": "spec", "name": "b_item", "value": "2"},
                {"type": "flag", "name": "a_item", "value": "1"},
            ],
            "debate_contract_signoffs": {"web_relay": ["a_item"]},
            "plan_open_objections": [
                {"id": "obj-1", "severity": "major", "status": "open", "claim": "check old_1", "evidence_ref": "src/old_1.py:3"}
            ],
            "debate_shared_slices": slices,
            "debate_budget": {"provider_calls": 1, "chars_used": 500},
        }
        pkt1 = cb.format_debate_packet(board_t1)
        # old_0 is unreferenced -> sha256 handle only
        self.assertIn("src/old_0.py:1-10 [sha256:", pkt1)
        self.assertNotIn("OLD_CONTENT_0_", pkt1)
        # old_1 is referenced by the open objection -> kept in full (body budget)
        self.assertIn("OLD_CONTENT_1_", pkt1)
        # Unreferenced history is a handle, not a body: the relay re-requests on need.
        for idx in (2, 3, 4, 5):
            self.assertIn(f"src/old_{idx}.py:1-10 [sha256:", pkt1)
            self.assertNotIn(f"OLD_CONTENT_{idx}_", pkt1)

        # Mutate only dynamic counters (status, waiting_for, signoffs, budget) -> prefix before "Status:" must be byte-identical!
        board_t2 = dict(board_t1)
        board_t2["debate_status"] = "waiting_main"
        board_t2["debate_waiting_for"] = "main"
        board_t2["debate_contract_signoffs"] = {"web_relay": ["a_item", "b_item"], "helper": ["a_item", "b_item"]}
        board_t2["debate_budget"] = {"provider_calls": 3, "chars_used": 1800}
        pkt2 = cb.format_debate_packet(board_t2)

        prefix1 = pkt1.split("\nStatus: ", 1)[0]
        prefix2 = pkt2.split("\nStatus: ", 1)[0]
        self.assertEqual(prefix1, prefix2)

        compact_pkt = cb.format_debate_packet(board_t2, compact=True)
        self.assertIn("Shared slices (6):", compact_pkt)
        self.assertNotIn("OLD_CONTENT_5_", compact_pkt)


if __name__ == "__main__":
    unittest.main()
