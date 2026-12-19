"""Regression tests: actor alias normalization, no-plan scheduling, repetition
fuse, and cumulative plan-scoped evidence grounding.

This is the intentional legacy-migration suite: boards/transcripts written
before the web-relay removal named the challenger actor "web_relay" (and
variants). Those names are read-only aliases onto "challenger" now; nothing
emits them. Live session 5048e1bd showed three failure modes:
1. The reviewer returned actor='web_relay_proposer'/'reviewer' -> every turn
   was rejected as bad_actor, so no proposal was ever recorded.
2. With no proposal recorded, the scheduler kept handing the floor to Helper,
   producing 13 consecutive 'verify' turns that the signature-based no-progress
   fuse never caught (note text/confidence jitter kept signatures distinct).
3. Per-turn quality let a hallucinated file ref in turn 1 be masked by a clean
   later turn (grounded_ratio overwritten to 1.0).
"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine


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
        "proposed_changes": [],
        "verification": {"commands": ["pytest -q"], "expected": ["pass"], "evidence": []},
        "confidence": 0.9,
    }
    base.update(kw)
    return base


class ActorAliasTests(unittest.TestCase):
    def test_legacy_relay_aliases_normalize_to_challenger(self) -> None:
        for alias in (
            "web_relay_proposer",
            "web_relay_challenger",
            "web_relay_reviser",
            "reviewer",
            "senior_reviewer",
            "web-relay",
            "WebRelay",
        ):
            norm = cb.normalize_debate_turn(_turn(alias, "propose"))
            self.assertEqual(norm["actor"], "challenger", alias)

    def test_main_and_helper_aliases_normalize(self) -> None:
        for alias in ("executor", "main_ide", "lead_engineer", "ide"):
            self.assertEqual(cb.normalize_debate_turn(_turn(alias, "accept"))["actor"], "main", alias)
        for alias in ("fact_checker", "context_broker", "helper_model"):
            self.assertEqual(cb.normalize_debate_turn(_turn(alias, "accept"))["actor"], "helper", alias)

    def test_case_whitespace_and_separators(self) -> None:
        norm = cb.normalize_debate_turn(_turn("  Web_Relay_Proposer  ", "propose"))
        self.assertEqual(norm["actor"], "challenger")
        norm2 = cb.normalize_debate_turn(_turn("Senior Reviewer", "accept"))
        self.assertEqual(norm2["actor"], "challenger")

    def test_unknown_actor_stays_invalid(self) -> None:
        norm = cb.normalize_debate_turn(_turn("robot", "accept"))
        self.assertEqual(norm["actor"], "robot")
        self.assertIn("bad_actor", cb.validate_debate_turn(norm))

    def test_alias_turn_passes_validation(self) -> None:
        norm = cb.normalize_debate_turn(_turn("web_relay_proposer", "propose"))
        errors = cb.validate_debate_turn(norm)
        self.assertNotIn("bad_actor", errors)

    def test_prompt_names_exact_actor_value(self) -> None:
        board = {"goal_summary": "test goal", "plan_debate_log": []}
        for actor in ("challenger", "helper", "main"):
            prompt = debate_engine.build_debate_prompt(board, actor)
            self.assertIn(f'"actor":"{actor}"', prompt)
            self.assertIn(f'MUST be exactly "{actor}"', prompt)


class LegacyBoardMigrationTests(unittest.TestCase):
    """Pre-removal boards on disk must load as canonical challenger state."""

    def test_legacy_board_keys_and_actor_migrate_on_read(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            board = {
                "session_key": "legacy-1",
                "debate_actor_stance": {"web_relay": "counter", "helper": "accept"},
                "debate_actor_confidence": {"web_relay": 0.9},
                "debate_waiting_for": "web_relay",
                "plan_author": "web_relay",
                "plan_debate_log": [
                    {"actor": "web_relay", "role": "reviewer", "stance": "counter", "note": "n"}
                ],
                "plan_open_objections": [
                    {"id": "obj-001", "raised_by": "web_relay", "target_actor": "main",
                     "also_raised_by": ["web_relay_proposer"]}
                ],
                "debate_preflight": "failed",
                "debate_relay_degraded": True,
                "debate_sidecar_session_id": "stale",
                "pending_web_task": {"status": "running", "relay_id": "ws_old"},
            }
            (cdir / "legacy-1.json").write_text(json.dumps(board), encoding="utf-8")
            loaded = cb.load_blackboard("legacy-1", base_dir=cdir)
        self.assertEqual(loaded["debate_actor_stance"], {"challenger": "counter", "helper": "accept"})
        self.assertEqual(loaded["debate_actor_confidence"], {"challenger": 0.9})
        self.assertEqual(loaded["debate_waiting_for"], "challenger")
        self.assertEqual(loaded["plan_author"], "challenger")
        self.assertEqual(loaded["plan_debate_log"][0]["actor"], "challenger")
        self.assertEqual(loaded["plan_open_objections"][0]["raised_by"], "challenger")
        self.assertEqual(loaded["plan_open_objections"][0]["also_raised_by"], ["challenger"])
        for key in ("debate_preflight", "debate_relay_degraded", "debate_sidecar_session_id"):
            self.assertNotIn(key, loaded)
        self.assertNotIn("relay_id", loaded.get("pending_web_task") or {})


class NoPlanSchedulingTests(unittest.TestCase):
    # Flow inversion: with no plan of record the floor goes to the Main IDE
    # (the only actor with live workspace truth), never to the remote proposer.
    def test_verify_loop_without_proposal_routes_to_executor_author(self) -> None:
        board = {
            "plan_consensus": "none",
            "plan_hash": "n/a",
            "plan_debate_log": [
                {"role": "helper", "stance": "verify", "vote": "pending", "note": f"verify {i}"}
                for i in range(3)
            ],
            "debate_actor_stance": {"helper": "verify"},
            "helper_plan_vote": "pending",
            "reviewer_plan_vote": "pending",
            "executor_plan_vote": "pending",
            "plan_open_objections": [],
        }
        self.assertEqual(debate_engine.select_next_actor(board), "main")

    def test_empty_plan_hash_also_routes_to_executor_author(self) -> None:
        board = {
            "plan_consensus": "none",
            "plan_debate_log": [{"role": "helper", "stance": "verify", "vote": "pending", "note": "v"}],
            "debate_actor_stance": {"helper": "verify"},
            "plan_open_objections": [],
        }
        self.assertEqual(debate_engine.select_next_actor(board), "main")

    def test_recorded_proposal_ends_proposer_priority(self) -> None:
        board = {
            "plan_consensus": "negotiating",
            "plan_hash": "h1",
            "plan_debate_log": [
                {"role": "reviewer", "stance": "propose", "vote": "agree", "note": "plan"},
                {"role": "helper", "stance": "verify", "vote": "pending", "note": "v"},
            ],
            "debate_actor_stance": {"challenger": "propose", "helper": "verify"},
            "helper_plan_vote": "pending",
            "reviewer_plan_vote": "agree",
            "executor_plan_vote": "pending",
            "plan_open_objections": [],
        }
        # Proposer exists; helper fact-check is pending -> helper, not proposer.
        self.assertEqual(debate_engine.select_next_actor(board), "helper")


class RepetitionFuseTests(unittest.TestCase):
    def _board(self, entries: list[dict]) -> dict:
        return {
            "debate_budget": {"deadline_at": time.time() + 600, "provider_calls": 0, "chars_used": 0},
            "plan_debate_log": entries,
            "plan_open_objections": [],
            # Distinct signatures every turn: jitter must not defeat the fuse.
            "debate_progress_history": [f"sig-{i}" for i in range(len(entries))],
        }

    def test_five_consecutive_same_actor_stance_fuses(self) -> None:
        entries = [
            {"role": "helper", "stance": "verify", "vote": "pending", "note": f"verify {i}"}
            for i in range(5)
        ]
        self.assertEqual(debate_engine.check_debate_fuses(self._board(entries), debate_engine.DebateConfig()), "no_progress")

    def test_four_repetitions_do_not_fuse_yet(self) -> None:
        entries = [
            {"role": "helper", "stance": "verify", "vote": "pending", "note": f"verify {i}"}
            for i in range(4)
        ]
        self.assertIsNone(debate_engine.check_debate_fuses(self._board(entries), debate_engine.DebateConfig()))

    def test_mixed_stances_do_not_fuse(self) -> None:
        entries = [
            {"role": "helper", "stance": "verify" if i % 2 == 0 else "accept", "vote": "pending", "note": f"n{i}"}
            for i in range(6)
        ]
        self.assertIsNone(debate_engine.check_debate_fuses(self._board(entries), debate_engine.DebateConfig()))

    def test_repetition_with_open_blockers_is_deadlock(self) -> None:
        entries = [
            {"role": "helper", "stance": "verify", "vote": "pending", "note": f"verify {i}"}
            for i in range(5)
        ]
        board = self._board(entries)
        board["plan_open_objections"] = [
            {"id": "obj-001", "severity": "major", "status": "open"},
            {"id": "obj-002", "severity": "blocker", "status": "open"},
        ]
        self.assertEqual(debate_engine.check_debate_fuses(board, debate_engine.DebateConfig()), "deadlocked")


class CumulativeGroundingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        (self.ws / "a.py").write_text("\n".join(f"line{i}" for i in range(1, 11)), encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_hallucinated_ref_in_plan_survives_clean_later_turn(self) -> None:
        board = {
            "workspace_cwd": str(self.ws),
            "plan_debate_log": [
                {
                    "role": "reviewer",
                    "stance": "propose",
                    "evidence": [{"kind": "file", "ref": "missing.py:1", "claim": "c", "verified": True}],
                },
                {
                    "role": "helper",
                    "stance": "accept",
                    "evidence": [{"kind": "file", "ref": "a.py:1-5", "claim": "c", "verified": True}],
                },
            ],
        }
        incoming = _turn("helper", "accept", evidence=[{"kind": "file", "ref": "a.py:1-5", "claim": "c"}])
        q = cb.compute_debate_quality(board, incoming)
        self.assertAlmostEqual(q["grounded_ratio"], 0.5, places=2)
        self.assertIn("missing.py:1", q["ungrounded_refs"])

    def test_fresh_revise_supersedes_old_plan_evidence(self) -> None:
        board = {
            "workspace_cwd": str(self.ws),
            "plan_debate_log": [
                {
                    "role": "reviewer",
                    "stance": "propose",
                    "evidence": [{"kind": "file", "ref": "missing.py:1", "claim": "c", "verified": True}],
                },
            ],
        }
        incoming = _turn("challenger", "revise", evidence=[{"kind": "file", "ref": "a.py:1-5", "claim": "c"}])
        q = cb.compute_debate_quality(board, incoming)
        self.assertEqual(q["grounded_ratio"], 1.0)
        self.assertEqual(q["ungrounded_refs"], [])

    def test_duplicate_refs_counted_once(self) -> None:
        board = {
            "workspace_cwd": str(self.ws),
            "plan_debate_log": [
                {
                    "role": "reviewer",
                    "stance": "propose",
                    "evidence": [{"kind": "file", "ref": "a.py:1-5", "claim": "c", "verified": True}],
                },
            ],
        }
        incoming = _turn("helper", "accept", evidence=[{"kind": "file", "ref": "a.py:1-5", "claim": "c"}])
        q = cb.compute_debate_quality(board, incoming)
        self.assertEqual(q["grounded_ratio"], 1.0)

    def test_pre_plan_hallucination_excluded_after_revision(self) -> None:
        board = {
            "workspace_cwd": str(self.ws),
            "plan_debate_log": [
                {
                    "role": "helper",
                    "stance": "verify",
                    "evidence": [{"kind": "file", "ref": "cmd/frostbyte/main.go:1", "claim": "c", "verified": True}],
                },
                {
                    "role": "helper",
                    "stance": "revise",
                    "evidence": [{"kind": "file", "ref": "a.py:1-5", "claim": "c", "verified": True}],
                },
            ],
        }
        incoming = _turn("challenger", "accept", evidence=[{"kind": "file", "ref": "a.py:1-5", "claim": "c"}])
        q = cb.compute_debate_quality(board, incoming)
        self.assertEqual(q["grounded_ratio"], 1.0)
        self.assertEqual(q["ungrounded_refs"], [])


if __name__ == "__main__":
    unittest.main()