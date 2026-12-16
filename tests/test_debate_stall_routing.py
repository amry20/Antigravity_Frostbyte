"""Regression tests: capability-aware stall routing, provider-turn repetition
fuse, and the Main arbitration escape hatch (accepted_risk).

Live session c9114add showed a partially_resolved loop: blockers demanded local
file verification, the remote Web Relay could only promise 'will verify at
execution', partially_resolved never closes an objection, and the scheduler kept
routing back to the same remote reviser (5 identical revises). Interleaved Main
vote entries masked the loop from the repetition fuse.
"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine
from frostbyte import hook


def _blocker(oid: str, raised_by: str, status: str = "partially_resolved") -> dict:
    return {
        "id": oid,
        "severity": "blocker",
        "claim": "ledger writer schema not read directly",
        "evidence_ref": "src/frostbyte/cli.py:1",
        "requested_change": "read the local module",
        "status": status,
        "raised_by": raised_by,
    }


def _revise_entry(role: str, oid: str, disposition: str = "partially_resolved") -> dict:
    return {
        "role": role,
        "stance": "revise",
        "vote": "agree",
        "note": f"{role} revise {oid}",
        "responses": [{"objection_id": oid, "disposition": disposition, "rationale": "scheduled"}],
    }


def _board(**kw) -> dict:
    base = {
        "plan_consensus": "negotiating",
        "plan_hash": "ledger-report-v1",
        "plan_debate_log": [
            {"role": "reviewer", "stance": "propose", "vote": "agree", "note": "plan"},
        ],
        "debate_actor_stance": {"web_relay": "revise"},
        "helper_plan_vote": "pending",
        "reviewer_plan_vote": "agree",
        "executor_plan_vote": "pending",
        "plan_open_objections": [_blocker("obj-001", "web_relay"), _blocker("obj-003", "helper")],
        "debate_budget": {"deadline_at": time.time() + 600, "provider_calls": 0, "chars_used": 0},
        "debate_progress_history": [f"sig-{i}" for i in range(8)],
    }
    base.update(kw)
    return base


class StalledRoutingTests(unittest.TestCase):
    def test_two_stalled_revises_route_to_helper(self) -> None:
        log = _board()["plan_debate_log"] + [
            _revise_entry("reviewer", "obj-001"),
            _revise_entry("reviewer", "obj-003"),
        ]
        b = _board(plan_debate_log=log)
        self.assertEqual(debate_engine.select_next_actor(b), "helper")

    def test_single_stalled_revise_keeps_normal_routing(self) -> None:
        log = _board()["plan_debate_log"] + [_revise_entry("reviewer", "obj-001")]
        b = _board(plan_debate_log=log)
        # Last blocker raised_by=helper -> normal rule sends to web_relay.
        self.assertEqual(debate_engine.select_next_actor(b), "web_relay")

    def test_helper_also_stalled_routes_to_main(self) -> None:
        log = _board()["plan_debate_log"] + [
            _revise_entry("reviewer", "obj-001"),
            _revise_entry("reviewer", "obj-003"),
            _revise_entry("helper", "obj-001"),
            _revise_entry("helper", "obj-003"),
        ]
        b = _board(plan_debate_log=log)
        self.assertEqual(debate_engine.select_next_actor(b), "main")

    def test_helper_unavailable_routes_to_main(self) -> None:
        log = _board()["plan_debate_log"] + [
            _revise_entry("reviewer", "obj-001"),
            _revise_entry("reviewer", "obj-003"),
        ]
        b = _board(plan_debate_log=log)
        self.assertEqual(
            debate_engine.select_next_actor(b, available_actors={"web_relay", "main"}),
            "main",
        )

    def test_resolved_blockers_exit_stall_routing(self) -> None:
        log = _board()["plan_debate_log"] + [
            _revise_entry("reviewer", "obj-001"),
            _revise_entry("reviewer", "obj-003"),
        ]
        b = _board(
            plan_debate_log=log,
            plan_open_objections=[
                _blocker("obj-001", "web_relay", status="resolved"),
                _blocker("obj-003", "helper", status="accepted_risk"),
            ],
        )
        # No open blockers -> stall rule inert; normal challenger-after-revise flow.
        self.assertEqual(debate_engine.select_next_actor(b), "web_relay")

    def test_helper_prompt_mentions_local_verification_when_blockers_open(self) -> None:
        b = _board()
        b["goal_summary"] = "test goal"
        prompt = debate_engine.build_debate_prompt(b, "helper")
        self.assertIn("LOCAL verification", prompt)
        b2 = _board(plan_open_objections=[])
        b2["goal_summary"] = "test goal"
        self.assertNotIn("LOCAL verification", debate_engine.build_debate_prompt(b2, "helper"))


class ProviderRepetitionFuseTests(unittest.TestCase):
    def test_interleaved_votes_do_not_mask_revise_loop(self) -> None:
        log: list[dict] = []
        for i in range(5):
            log.append(_revise_entry("reviewer", "obj-001"))
            log.append({"role": "executor", "stance": "", "vote": "object" if i % 2 == 0 else "agree", "note": "vote"})
        b = _board(plan_debate_log=log, plan_open_objections=[_blocker("obj-001", "web_relay")])
        self.assertEqual(debate_engine.check_debate_fuses(b, debate_engine.DebateConfig()), "no_progress")

    def test_four_revises_do_not_fuse_yet(self) -> None:
        log: list[dict] = []
        for i in range(4):
            log.append(_revise_entry("reviewer", "obj-001"))
            log.append({"role": "executor", "stance": "", "vote": "agree", "note": "vote"})
        b = _board(plan_debate_log=log, plan_open_objections=[_blocker("obj-001", "web_relay")])
        self.assertIsNone(debate_engine.check_debate_fuses(b, debate_engine.DebateConfig()))

    def test_pure_vote_entries_are_not_turns(self) -> None:
        log = [{"role": "executor", "stance": "", "vote": "agree", "note": f"v{i}"} for i in range(6)]
        b = _board(plan_debate_log=log, plan_open_objections=[])
        self.assertIsNone(debate_engine.check_debate_fuses(b, debate_engine.DebateConfig()))

    def test_revise_loop_with_two_blockers_is_deadlock(self) -> None:
        log = [_revise_entry("reviewer", "obj-001") for _ in range(5)]
        b = _board(plan_debate_log=log)
        self.assertEqual(debate_engine.check_debate_fuses(b, debate_engine.DebateConfig()), "deadlocked")


class MainArbitrationInstructionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name)
        self.sid = "arbitration-test"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_gate_banner_offers_accepted_risk_escape(self) -> None:
        cb.update_blackboard(
            self.sid,
            {
                "plan_consensus": "negotiating",
                "plan_hash": "ledger-report-v1",
                "helper_plan_vote": "pending",
                "reviewer_plan_vote": "agree",
                "executor_plan_vote": "pending",
                "plan_open_objections": [_blocker("obj-001", "web_relay")],
            },
            base_dir=self.cdir,
        )
        txt = hook._plan_gate_instruction(self.sid, cdir=self.cdir, plan_hash="ledger-report-v1")
        self.assertIn("accepted_risk", txt)
        self.assertIn("partially_resolved", txt)
        self.assertIn("do NOT loop revision rounds", txt)


if __name__ == "__main__":
    unittest.main()