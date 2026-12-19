"""Regression tests: review_round must advance on claim; identical objection claims merge.

Covers the uji 9 findings:
1. `try_claim_post_fix_review` checked `review_round >= 2` but never incremented it,
   so the two-round cap was dead (review_round stayed 0 after 4 review tasks).
2. Challenger and Helper raised the identical blocker claim and got two board entries
   (obj-001 == obj-002), double-counting open objections and diluting responses.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from frostbyte import collab_blackboard as cb


CLAIM_X = (
    "Exact nama berkas state session guard di data dir frostbyte, key schema "
    "(no-diff tool turns, timestamp guard terakhir), dan threshold penentu status "
    "normal / warming / tripped di src/frostbyte/hook.py belum dibaca dan diverifikasi."
)
CLAIM_Y = "Exit code contract untuk --json mode belum didefinisikan di plan guard-report."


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
        "plan_hash": "guard-h1",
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


def _obj(severity: str, claim: str) -> dict:
    return {
        "severity": severity,
        "claim": claim,
        "evidence_ref": "src/frostbyte/hook.py:137-149",
        "requested_change": "Read the guard module and cite exact keys and thresholds.",
    }


class ReviewRoundClaimTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name)
        self.sid = "rr-claim-test"
        cb.update_blackboard(self.sid, {"goal_summary": "test goal"}, base_dir=self.cdir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _round(self) -> int:
        b = cb.load_blackboard(self.sid, base_dir=self.cdir)
        return int(b.get("review_round") or 0)

    def test_claim_increments_round_and_caps_at_two(self) -> None:
        self.assertTrue(
            cb.try_claim_post_fix_review(self.sid, diff_hash="d1", ignore_cooldown=True, base_dir=self.cdir)
        )
        self.assertEqual(self._round(), 1)
        self.assertTrue(
            cb.try_claim_post_fix_review(self.sid, diff_hash="d2", ignore_cooldown=True, base_dir=self.cdir)
        )
        self.assertEqual(self._round(), 2)
        self.assertFalse(
            cb.try_claim_post_fix_review(self.sid, diff_hash="d3", ignore_cooldown=True, base_dir=self.cdir),
            "third dispatch must be blocked by the round cap",
        )
        self.assertEqual(self._round(), 2, "blocked claim must not advance the counter")

    def test_rejected_claim_does_not_increment(self) -> None:
        self.assertFalse(cb.try_claim_post_fix_review(self.sid, diff_hash="", base_dir=self.cdir))
        self.assertEqual(self._round(), 0)

    def test_round_reset_reopens_dispatch(self) -> None:
        cb.try_claim_post_fix_review(self.sid, diff_hash="d1", ignore_cooldown=True, base_dir=self.cdir)
        cb.try_claim_post_fix_review(self.sid, diff_hash="d2", ignore_cooldown=True, base_dir=self.cdir)
        self.assertFalse(
            cb.try_claim_post_fix_review(self.sid, diff_hash="d3", ignore_cooldown=True, base_dir=self.cdir)
        )
        # hook resets review_round on a brand-new user turn; dispatch must work again
        cb.update_blackboard(self.sid, {"review_round": 0}, base_dir=self.cdir)
        self.assertTrue(
            cb.try_claim_post_fix_review(self.sid, diff_hash="d4", ignore_cooldown=True, base_dir=self.cdir)
        )
        self.assertEqual(self._round(), 1)


class ObjectionContentDedupTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name)
        self.sid = "obj-dedup-test"
        cb.update_blackboard(
            self.sid,
            {"goal_summary": "test goal", "plan_hash": "guard-h1", "debate_status": "running"},
            base_dir=self.cdir,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _obs(self) -> list[dict]:
        b = cb.load_blackboard(self.sid, base_dir=self.cdir)
        return [o for o in (b.get("plan_open_objections") or []) if isinstance(o, dict)]

    def test_identical_claim_from_other_actor_merges(self) -> None:
        cb.record_debate_turn(
            self.sid,
            _turn("challenger", "counter", objections=[_obj("blocker", CLAIM_X)]),
            base_dir=self.cdir,
        )
        self.assertEqual(len(self._obs()), 1, "first claim must be recorded")
        # whitespace/case variance must still merge
        variant = "  " + CLAIM_X.upper() + "\n"
        res2 = cb.record_debate_turn(
            self.sid,
            _turn("helper", "counter", objections=[_obj("major", variant)]),
            base_dir=self.cdir,
        )
        self.assertFalse(res2.get("debate_last_error"), res2.get("debate_last_error"))
        obs = self._obs()
        self.assertEqual(len(obs), 1, "identical open claim must merge, not mint a twin")
        self.assertEqual(obs[0]["severity"], "blocker", "merge must not downgrade severity")
        self.assertIn("helper", obs[0].get("also_raised_by") or [])

    def test_different_claim_gets_its_own_entry(self) -> None:
        cb.record_debate_turn(
            self.sid,
            _turn("challenger", "counter", objections=[_obj("blocker", CLAIM_X)]),
            base_dir=self.cdir,
        )
        cb.record_debate_turn(
            self.sid,
            _turn("helper", "counter", objections=[_obj("major", CLAIM_Y)]),
            base_dir=self.cdir,
        )
        obs = self._obs()
        self.assertEqual(len(obs), 2)
        self.assertNotEqual(obs[0]["id"], obs[1]["id"])

    def test_severity_escalates_on_merge(self) -> None:
        cb.record_debate_turn(
            self.sid,
            _turn("helper", "counter", objections=[_obj("minor", CLAIM_Y)]),
            base_dir=self.cdir,
        )
        cb.record_debate_turn(
            self.sid,
            _turn("challenger", "counter", objections=[_obj("blocker", CLAIM_Y)]),
            base_dir=self.cdir,
        )
        obs = self._obs()
        self.assertEqual(len(obs), 1)
        self.assertEqual(obs[0]["severity"], "blocker")

    def test_resolved_claim_raised_again_stays_new(self) -> None:
        cb.record_debate_turn(
            self.sid,
            _turn("challenger", "counter", objections=[_obj("blocker", CLAIM_X)]),
            base_dir=self.cdir,
        )
        oid = self._obs()[0]["id"]
        cb.record_debate_turn(
            self.sid,
            _turn("challenger", "revise", responses=[{"objection_id": oid, "disposition": "resolved", "rationale": "done"}]),
            base_dir=self.cdir,
        )
        self.assertEqual(self._obs()[0]["status"], "resolved")
        # a genuine re-raise after resolution must NOT silently merge into the closed entry
        cb.record_debate_turn(
            self.sid,
            _turn("helper", "counter", objections=[_obj("blocker", CLAIM_X)]),
            base_dir=self.cdir,
        )
        obs = self._obs()
        self.assertEqual(len(obs), 2, "re-raise of a resolved claim opens a fresh objection")
        self.assertEqual(obs[1]["status"], "open")


if __name__ == "__main__":
    unittest.main()
