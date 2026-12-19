"""Regression tests: local context broker for challenger need_context turns.

Challenger feedback (post ledger-report session): the remote Reviewer cannot read
local files, so blockers demanding file verification looped in partially_resolved
revise rounds. The broker fulfills stance='need_context' requests with bounded,
secret-redacted workspace slices inside the same debate step, under a per-debate
read budget; when unfulfillable, the scheduler routes to Helper.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine
from frostbyte.debate_providers import DebateTurnResult, _parse_turn_result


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


def _need(req: str) -> dict:
    return _turn("challenger", "need_context", summary=req, reasoning=[req], what_if_risks=[], proposed_changes=[], verification={})


class _CapturingProvider:
    def __init__(self, turns: list[dict]):
        self.turns = list(turns)
        self.prompts: list[str] = []
        self.calls = 0

    def run_turn(self, prompt: str, *, actor: str = "", packet=None) -> DebateTurnResult:
        self.prompts.append(prompt)
        self.calls += 1
        if not self.turns:
            return DebateTurnResult(ok=False, provider="fake", error="exhausted")
        return DebateTurnResult(ok=True, provider="fake", turn=self.turns.pop(0), latency_ms=1)


class BrokerTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.ws = self.base / "ws"
        self.ws.mkdir()
        (self.ws / "a.py").write_text("\n".join(f"line{i}" for i in range(30)), encoding="utf-8")
        self.cdir = self.base / "collab"
        self.sid = "broker-test"
        cb.update_blackboard(
            self.sid,
            {"goal_summary": "test goal", "workspace_cwd": str(self.ws)},
            base_dir=self.cdir,
        )
        # Flow inversion: the executor authors the plan of record first, then remote
        # actors run as challengers (these tests exercise the challenger's broker turns).
        cb.record_plan_vote(
            self.sid,
            executor_vote="agree",
            actor_role="executor",
            stance="propose",
            plan_hash="seed-plan",
            debate_note="seed: executor plan",
            reasoning=["seed plan"],
            base_dir=self.cdir,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _transcript(self) -> list[dict]:
        import json

        p = self.cdir / "debate" / f"{self.sid}.jsonl"
        if not p.is_file():
            return []
        return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]


class BrokerFulfillmentTests(BrokerTestBase):
    def test_need_context_fulfilled_then_final_turn_recorded(self) -> None:
        prov = _CapturingProvider([_need("NEEDS_CONTEXT: a.py:1-10"), _turn("challenger", "propose")])
        board = debate_engine.step_debate(self.sid, providers={"challenger": prov}, base_dir=self.cdir)
        self.assertEqual(prov.calls, 2)
        self.assertIn("Local Context Broker", prov.prompts[1])
        self.assertIn("L1: line0", prov.prompts[1])
        turns = self._transcript()
        self.assertEqual([t["stance"] for t in turns], ["need_context", "propose"])
        budget = board.get("debate_context_budget") or {}
        self.assertGreater(int(budget.get("chars_used") or 0), 0)
        self.assertGreaterEqual(int(budget.get("slices_used") or 0), 1)
        # A challenger proposal must NOT hijack the executor's plan of record.
        self.assertEqual(board.get("plan_hash"), "seed-plan")

    def test_secrets_redacted_before_challenger(self) -> None:
        (self.ws / "a.py").write_text(
            "API_KEY=sk-supersecretvalue123456\n" + "\n".join(f"line{i}" for i in range(10)),
            encoding="utf-8",
        )
        prov = _CapturingProvider([_need("NEEDS_CONTEXT: a.py:1-5"), _turn("challenger", "propose")])
        debate_engine.step_debate(self.sid, providers={"challenger": prov}, base_dir=self.cdir)
        self.assertEqual(prov.calls, 2)
        self.assertNotIn("sk-supersecretvalue123456", prov.prompts[1])
        self.assertIn("[REDACTED", prov.prompts[1])

    def test_outside_workspace_request_not_fulfilled(self) -> None:
        outside = self.base / "outside.py"
        outside.write_text("secret-outside\n", encoding="utf-8")
        prov = _CapturingProvider([_need("NEEDS_CONTEXT: ../outside.py:1-5"), _turn("challenger", "propose")])
        board = debate_engine.step_debate(self.sid, providers={"challenger": prov}, base_dir=self.cdir)
        self.assertEqual(prov.calls, 1)
        self.assertNotIn("secret-outside", prov.prompts[0])
        self.assertEqual(board.get("debate_actor_stance", {}).get("challenger"), "need_context")
        self.assertEqual(debate_engine.select_next_actor(board), "helper")


class BrokerBudgetTests(BrokerTestBase):
    def test_exhausted_char_budget_routes_to_helper(self) -> None:
        cb.update_blackboard(
            self.sid,
            {"debate_context_budget": {"chars_used": 24000, "slices_used": 0}},
            base_dir=self.cdir,
        )
        prov = _CapturingProvider([_need("NEEDS_CONTEXT: a.py:1-10"), _turn("challenger", "propose")])
        board = debate_engine.step_debate(self.sid, providers={"challenger": prov}, base_dir=self.cdir)
        self.assertEqual(prov.calls, 1)
        self.assertEqual(board.get("debate_actor_stance", {}).get("challenger"), "need_context")
        self.assertEqual(debate_engine.select_next_actor(board), "helper")

    def test_exhausted_slice_budget_routes_to_helper(self) -> None:
        cb.update_blackboard(
            self.sid,
            {"debate_context_budget": {"chars_used": 0, "slices_used": 6}},
            base_dir=self.cdir,
        )
        prov = _CapturingProvider([_need("NEEDS_CONTEXT: a.py:1-10")])
        debate_engine.step_debate(self.sid, providers={"challenger": prov}, base_dir=self.cdir)
        self.assertEqual(prov.calls, 1)

    def test_hop_cap_stops_endless_requests(self) -> None:
        prov = _CapturingProvider(
            [
                _need("NEEDS_CONTEXT: a.py:1-5"),
                _need("NEEDS_CONTEXT: a.py:6-10"),
                _need("NEEDS_CONTEXT: a.py:11-15"),
                _need("NEEDS_CONTEXT: a.py:16-20"),
            ]
        )
        cfg = debate_engine.DebateConfig(context_max_hops=2)
        board = debate_engine.step_debate(self.sid, providers={"challenger": prov}, config=cfg, base_dir=self.cdir)
        self.assertEqual(prov.calls, 3)  # initial + 2 hops
        self.assertEqual(board.get("debate_actor_stance", {}).get("challenger"), "need_context")
        self.assertEqual(debate_engine.select_next_actor(board), "helper")

    def test_duplicate_request_not_refetched(self) -> None:
        prov = _CapturingProvider(
            [
                _need("NEEDS_CONTEXT: a.py:1-5"),
                _need("NEEDS_CONTEXT: a.py:1-5"),
                _turn("challenger", "propose"),
            ]
        )
        debate_engine.step_debate(self.sid, providers={"challenger": prov}, base_dir=self.cdir)
        # Second identical request is deduped by seen_ctx -> broker stops, final
        # need_context recorded; no infinite ping-pong.
        self.assertEqual(prov.calls, 2)

    def test_hard_cap_per_hop_respects_remaining_budget_strictly(self) -> None:
        (self.ws / "big.py").write_text(
            "\n".join(f"line_{i:03d}_" + ("x" * 40) for i in range(60)),
            encoding="utf-8",
        )
        cb.update_blackboard(
            self.sid,
            {"debate_context_budget": {"chars_used": 950, "slices_used": 0}},
            base_dir=self.cdir,
        )
        cfg = debate_engine.DebateConfig(context_max_chars=1200, context_max_slices=6, context_max_hops=3)
        prov = _CapturingProvider([_need("NEEDS_CONTEXT: big.py:1-50"), _turn("challenger", "propose")])
        board = debate_engine.step_debate(self.sid, providers={"challenger": prov}, config=cfg, base_dir=self.cdir)
        budget = board.get("debate_context_budget") or {}
        self.assertLessEqual(int(budget.get("chars_used") or 0), 1200)
        self.assertEqual(prov.calls, 2)

    def test_cross_turn_subrange_dedup_preserves_shared_grounding(self) -> None:
        prov1 = _CapturingProvider([_need("NEEDS_CONTEXT: a.py:1-20"), _turn("challenger", "propose")])
        board1 = debate_engine.step_debate(self.sid, providers={"challenger": prov1}, base_dir=self.cdir)
        self.assertEqual(prov1.calls, 2)
        self.assertTrue(board1.get("debate_shared_slices"))
        # Next step_debate call requesting a sub-range a.py:5-15 must not refetch.
        prov2 = _CapturingProvider([_need("NEEDS_CONTEXT: a.py:5-15"), _turn("challenger", "accept")])
        board2 = debate_engine.step_debate(self.sid, providers={"challenger": prov2}, base_dir=self.cdir)
        self.assertEqual(prov2.calls, 1)
        refs = [s.get("ref") for s in (board2.get("debate_shared_slices") or []) if isinstance(s, dict)]
        self.assertIn("a.py:1-20", refs)


class SchedulerAndPromptTests(BrokerTestBase):
    def test_need_context_last_entry_routes_helper_or_main(self) -> None:
        board = {
            "plan_consensus": "negotiating",
            "plan_hash": "h1",
            "plan_debate_log": [
                {"role": "reviewer", "stance": "propose", "vote": "agree", "note": "p"},
                {"role": "reviewer", "stance": "need_context", "vote": "agree", "note": "NEEDS_CONTEXT: a.py:1-5"},
            ],
            "debate_actor_stance": {"challenger": "need_context"},
            "helper_plan_vote": "agree",
            "reviewer_plan_vote": "agree",
            "executor_plan_vote": "pending",
            "plan_open_objections": [],
        }
        self.assertEqual(debate_engine.select_next_actor(board), "helper")
        self.assertEqual(
            debate_engine.select_next_actor(board, available_actors={"challenger", "main"}),
            "main",
        )

    def test_challenger_prompt_documents_broker(self) -> None:
        board = cb.load_blackboard(self.sid, base_dir=self.cdir)
        prompt = debate_engine.build_debate_prompt(board, "challenger")
        self.assertIn("need_context", prompt)
        self.assertIn("NEEDS_CONTEXT: path/file.py:start-end", prompt)
        self.assertIn("sanitized slices", prompt)
        helper_prompt = debate_engine.build_debate_prompt(board, "helper")
        self.assertNotIn("Local Context Broker", helper_prompt)


class RawNeedsContextParseTests(unittest.TestCase):
    def test_bare_needs_context_synthesizes_turn_for_challenger(self) -> None:
        res = _parse_turn_result("fake", "NEEDS_CONTEXT: a.py:1-10", actor="challenger")
        self.assertTrue(res.ok)
        self.assertEqual(res.turn["stance"], "need_context")
        self.assertIn("NEEDS_CONTEXT: a.py:1-10", res.turn["summary"])

    def test_bare_needs_context_from_other_actors_stays_malformed(self) -> None:
        res = _parse_turn_result("fake", "NEEDS_CONTEXT: a.py:1-10", actor="helper")
        self.assertFalse(res.ok)

    def test_garbage_text_still_malformed(self) -> None:
        res = _parse_turn_result("fake", "sorry I cannot answer", actor="challenger")
        self.assertFalse(res.ok)


if __name__ == "__main__":
    unittest.main()