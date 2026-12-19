"""Regression tests: plan_hash placeholder handling, objection ID collision
safety, and the per-session debate-step lease (duplicate dispatch prevention).

Live session c1272b07 showed three minor defects:
1. The proposer emitted plan_hash='n/a', disabling plan-change vote resets.
2. Two concurrent run_debate_loop instances scheduled duplicate provider turns
   (helper counter x2, challenger revise x2 with identical content).
3. Helper reusing the challenger's objection ID 'obj-001' overwrote the
   original blocker (severity + authorship silently lost).
"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine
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
        "reasoning": ["independent analysis of the change and its risks"],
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


def _obj(oid: str, severity: str, claim: str) -> dict:
    return {
        "id": oid,
        "severity": severity,
        "claim": claim,
        "evidence_ref": "a.py:1-5",
        "requested_change": "fix it",
    }


class _FakeProvider:
    def __init__(self, turns: list[dict]):
        self.turns = list(turns)
        self.calls = 0

    def run_turn(self, prompt: str, *, actor: str = "", packet=None) -> DebateTurnResult:
        self.calls += 1
        if not self.turns:
            return DebateTurnResult(ok=False, provider="fake", error="exhausted")
        return DebateTurnResult(ok=True, provider="fake", turn=self.turns.pop(0), latency_ms=1)


class PlanHashTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name)
        self.sid = "plan-hash-test"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_placeholder_hash_derives_deterministic_id(self) -> None:
        b = cb.record_debate_turn(self.sid, _turn("challenger", "propose", plan_hash="n/a"), base_dir=self.cdir)
        ph = str(b.get("plan_hash") or "")
        self.assertTrue(ph.startswith("plan-"), ph)
        self.assertEqual(len(ph), len("plan-") + 10)
        # Same content -> same derived ID.
        b2 = cb.record_debate_turn(self.sid, _turn("challenger", "revise", plan_hash="n/a"), base_dir=self.cdir)
        self.assertEqual(b2.get("plan_hash"), ph)

    def test_real_hash_preserved(self) -> None:
        b = cb.record_debate_turn(self.sid, _turn("challenger", "propose", plan_hash="collab-report-v1"), base_dir=self.cdir)
        self.assertEqual(b.get("plan_hash"), "collab-report-v1")

    def test_placeholder_on_accept_does_not_pollute_board(self) -> None:
        cb.record_debate_turn(self.sid, _turn("challenger", "propose", plan_hash="real-v1"), base_dir=self.cdir)
        b = cb.record_debate_turn(self.sid, _turn("helper", "accept", plan_hash="n/a"), base_dir=self.cdir)
        self.assertEqual(b.get("plan_hash"), "real-v1")

    def test_plan_change_resets_votes_after_placeholder_start(self) -> None:
        cb.record_debate_turn(self.sid, _turn("challenger", "propose", plan_hash="n/a"), base_dir=self.cdir)
        cb.update_blackboard(
            self.sid,
            {"helper_plan_vote": "agree", "reviewer_plan_vote": "agree", "executor_plan_vote": "agree"},
            base_dir=self.cdir,
        )
        b = cb.record_debate_turn(
            self.sid,
            _turn("challenger", "revise", plan_hash="different-v2", summary="changed plan"),
            base_dir=self.cdir,
        )
        self.assertEqual(b.get("plan_hash"), "different-v2")
        self.assertEqual(b.get("helper_plan_vote"), "pending")
        self.assertEqual(b.get("executor_plan_vote"), "pending")

    def test_prompt_forbids_placeholder_hash(self) -> None:
        prompt = debate_engine.build_debate_prompt({"goal_summary": "g"}, "challenger")
        self.assertIn('never use placeholders like "n/a"', prompt)


class ObjectionIdCollisionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name)
        self.sid = "obj-collision-test"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cross_actor_id_reuse_allocates_new_id(self) -> None:
        cb.record_debate_turn(
            self.sid,
            _turn("challenger", "counter", objections=[_obj("obj-001", "blocker", "schema unverified")]),
            base_dir=self.cdir,
        )
        b = cb.record_debate_turn(
            self.sid,
            _turn("helper", "counter", objections=[_obj("obj-001", "major", "health status undefined")]),
            base_dir=self.cdir,
        )
        obs = b.get("plan_open_objections") or []
        self.assertEqual(len(obs), 2)
        original = next(o for o in obs if o["id"] == "obj-001")
        self.assertEqual(original["severity"], "blocker")
        self.assertEqual(original["raised_by"], "challenger")
        self.assertEqual(original["claim"], "schema unverified")
        new = next(o for o in obs if o["id"] != "obj-001")
        self.assertEqual(new["severity"], "major")
        self.assertEqual(new["raised_by"], "helper")
        self.assertEqual(new["claim"], "health status undefined")

    def test_same_actor_id_reuse_updates_in_place(self) -> None:
        cb.record_debate_turn(
            self.sid,
            _turn("challenger", "counter", objections=[_obj("obj-001", "major", "first claim")]),
            base_dir=self.cdir,
        )
        b = cb.record_debate_turn(
            self.sid,
            _turn("challenger", "counter", objections=[_obj("obj-001", "blocker", "refined claim")]),
            base_dir=self.cdir,
        )
        obs = b.get("plan_open_objections") or []
        self.assertEqual(len(obs), 1)
        self.assertEqual(obs[0]["severity"], "blocker")
        self.assertEqual(obs[0]["claim"], "refined claim")

    def test_response_resolves_original_not_reidentified_claim(self) -> None:
        cb.record_debate_turn(
            self.sid,
            _turn("challenger", "counter", objections=[_obj("obj-001", "blocker", "schema unverified")]),
            base_dir=self.cdir,
        )
        cb.record_debate_turn(
            self.sid,
            _turn("helper", "counter", objections=[_obj("obj-001", "major", "health status undefined")]),
            base_dir=self.cdir,
        )
        b = cb.record_debate_turn(
            self.sid,
            _turn(
                "challenger",
                "revise",
                responses=[{"objection_id": "obj-001", "disposition": "resolved", "rationale": "verified schema"}],
            ),
            base_dir=self.cdir,
        )
        obs = {o["id"]: o for o in (b.get("plan_open_objections") or [])}
        self.assertEqual(obs["obj-001"]["status"], "resolved")
        self.assertEqual(obs["obj-001"]["raised_by"], "challenger")
        other = next(o for o in obs.values() if o["id"] != "obj-001")
        self.assertEqual(other["status"], "open")


class StepLeaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name)
        self.sid = "lease-test"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_acquire_blocks_other_holder_until_release(self) -> None:
        self.assertTrue(cb.try_acquire_debate_step_lease(self.sid, "h1", base_dir=self.cdir))
        self.assertFalse(cb.try_acquire_debate_step_lease(self.sid, "h2", base_dir=self.cdir))
        self.assertTrue(cb.try_acquire_debate_step_lease(self.sid, "h1", base_dir=self.cdir))  # renew
        cb.release_debate_step_lease(self.sid, "h1", base_dir=self.cdir)
        self.assertTrue(cb.try_acquire_debate_step_lease(self.sid, "h2", base_dir=self.cdir))

    def test_release_by_wrong_holder_is_noop(self) -> None:
        cb.try_acquire_debate_step_lease(self.sid, "h1", base_dir=self.cdir)
        cb.release_debate_step_lease(self.sid, "h2", base_dir=self.cdir)
        self.assertFalse(cb.try_acquire_debate_step_lease(self.sid, "h2", base_dir=self.cdir))

    def test_expired_lease_is_reclaimable(self) -> None:
        cb.try_acquire_debate_step_lease(self.sid, "h1", ttl_sec=5.0, base_dir=self.cdir)
        cb.update_blackboard(
            self.sid,
            {"debate_step_lease": {"holder": "h1", "expires_at": time.time() - 1}},
            base_dir=self.cdir,
        )
        self.assertTrue(cb.try_acquire_debate_step_lease(self.sid, "h2", base_dir=self.cdir))

    def test_step_debate_skips_when_lease_held(self) -> None:
        cb.update_blackboard(self.sid, {"goal_summary": "g"}, base_dir=self.cdir)
        cb.try_acquire_debate_step_lease(self.sid, "other-job", ttl_sec=240.0, base_dir=self.cdir)
        prov = _FakeProvider([_turn("challenger", "propose")])
        b = debate_engine.step_debate(self.sid, providers={"challenger": prov}, base_dir=self.cdir)
        self.assertEqual(b.get("debate_step_skipped"), "lease_held")
        self.assertEqual(prov.calls, 0)

    def test_run_debate_loop_stops_when_lease_held(self) -> None:
        cb.update_blackboard(self.sid, {"goal_summary": "g"}, base_dir=self.cdir)
        cb.try_acquire_debate_step_lease(self.sid, "other-job", ttl_sec=240.0, base_dir=self.cdir)
        prov = _FakeProvider([_turn("challenger", "propose")] * 5)
        debate_engine.run_debate_loop(self.sid, providers={"challenger": prov}, base_dir=self.cdir)
        self.assertEqual(prov.calls, 0)

    def test_step_debate_releases_lease_after_turn(self) -> None:
        cb.update_blackboard(self.sid, {"goal_summary": "g"}, base_dir=self.cdir)
        prov = _FakeProvider([_turn("challenger", "propose")])
        debate_engine.step_debate(self.sid, providers={"challenger": prov}, actor="challenger", base_dir=self.cdir)
        self.assertEqual(prov.calls, 1)
        b = cb.load_blackboard(self.sid, base_dir=self.cdir)
        lease = b.get("debate_step_lease") or {}
        self.assertFalse(lease.get("holder"))
        # A follow-up step can acquire the lease again.
        self.assertTrue(cb.try_acquire_debate_step_lease(self.sid, "next", base_dir=self.cdir))

    def test_step_debate_releases_lease_on_provider_error(self) -> None:
        cb.update_blackboard(self.sid, {"goal_summary": "g"}, base_dir=self.cdir)
        prov = _FakeProvider([])  # immediately exhausted -> abstain turn
        debate_engine.step_debate(self.sid, providers={"challenger": prov}, actor="challenger", base_dir=self.cdir)
        b = cb.load_blackboard(self.sid, base_dir=self.cdir)
        self.assertFalse((b.get("debate_step_lease") or {}).get("holder"))


if __name__ == "__main__":
    unittest.main()