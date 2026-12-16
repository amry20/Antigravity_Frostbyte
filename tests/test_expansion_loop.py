"""Regression for Ronde B (Expansion Loop / Value Ratchet): post-LGTM arming,
deterministic proposal filtering (small auto-run, large deferred), isolated
budget + stop rules, re-arm cycle, and the per-hop broker hard cap."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine
from frostbyte import smart_router
from frostbyte.debate_providers import DebateTurnResult


class ArmTriggerTests(unittest.TestCase):
    def test_approved_consensus_arms_expansion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "arm1"
            cb.update_blackboard(sid, {"goal_summary": "g", "plan_consensus": "approved"}, base_dir=cdir)
            b = cb.set_consensus_state(sid, consensus="approved", approved_diff_hash="d1", base_dir=cdir)
            self.assertTrue(b.get("expansion_due"))
            self.assertEqual(b.get("expansion_state"), "armed")

    def test_proposed_state_rearms_after_next_lgtm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "arm2"
            cb.update_blackboard(
                sid, {"goal_summary": "g", "expansion_state": "proposed", "expansion_active": {"title": "x", "files": []}},
                base_dir=cdir,
            )
            b = cb.set_consensus_state(sid, consensus="approved", base_dir=cdir)
            self.assertTrue(b.get("expansion_due"))
            self.assertEqual(b.get("expansion_state"), "armed")

    def test_done_state_never_rearms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "arm3"
            cb.update_blackboard(sid, {"goal_summary": "g", "expansion_state": "done", "expansion_report": "r"}, base_dir=cdir)
            b = cb.set_consensus_state(sid, consensus="approved", base_dir=cdir)
            self.assertFalse(b.get("expansion_due"))


class ProposalFilterTests(unittest.TestCase):
    def _board(self, cdir: Path, sid: str) -> None:
        cb.update_blackboard(sid, {"goal_summary": "g", "expansion_state": "reviewing"}, base_dir=cdir)

    def test_small_approved_large_deferred(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "prop1"
            self._board(cdir, sid)
            payload = {
                "proposals": [
                    {"title": "Wire CLI dispatch", "why": "subparser exists, no branch", "files": ["src/frostbyte/cli.py"]},
                    {"title": "Big rewrite", "why": "trust me", "files": ["src/a.py", "src/b.py", "src/c.py"]},
                    {"title": "Outside repo", "why": "?", "files": ["../windows/x.py"]},
                ],
                "nothing_above_value": False,
            }
            b = cb.record_expansion_proposals(sid, payload, response_chars=500, base_dir=cdir)
            q = {p["title"]: p["status"] for p in b["expansion_queue"]}
            self.assertEqual(q["Wire CLI dispatch"], "approved")
            self.assertEqual(q["Big rewrite"], "deferred")
            self.assertEqual(q["Outside repo"], "deferred")
            self.assertEqual(b["expansion_budget"]["calls"], 1)
            self.assertEqual(b["expansion_budget"]["chars"], 500)
            self.assertEqual(b["expansion_state"], "queued")

    def test_dedup_against_history(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "prop2"
            self._board(cdir, sid)
            p = {"proposals": [{"title": "Same idea", "why": "w", "files": ["src/x.py"]}]}
            cb.record_expansion_proposals(sid, p, base_dir=cdir)
            item = cb.pop_next_expansion(sid, base_dir=cdir)
            self.assertEqual(item["title"], "Same idea")
            # second round proposes the same title -> ignored, streak grows
            cb.update_blackboard(sid, {"expansion_state": "reviewing"}, base_dir=cdir)
            b = cb.record_expansion_proposals(sid, p, base_dir=cdir)
            self.assertEqual(int(b.get("expansion_no_value_streak") or 0), 1)

    def test_nothing_above_value_twice_finishes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "prop3"
            self._board(cdir, sid)
            b = cb.record_expansion_proposals(sid, {"proposals": [], "nothing_above_value": True}, base_dir=cdir)
            self.assertEqual(b["expansion_state"], "done")  # queue empty -> done with report
            self.assertIn("Expansion loop finished", b["expansion_report"])

    def test_call_budget_stop_rule(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "prop4"
            cb.update_blackboard(
                sid,
                {
                    "goal_summary": "g",
                    "expansion_state": "reviewing",
                    "expansion_budget": {"calls": 11, "chars": 0},
                    "expansion_queue": [{"title": "later", "why": "w", "files": ["src/y.py"], "status": "approved"}],
                },
                base_dir=cdir,
            )
            b = cb.record_expansion_proposals(
                sid, {"proposals": [{"title": "new idea", "why": "w", "files": ["src/z.py"]}]}, base_dir=cdir
            )
            self.assertEqual(b["expansion_state"], "done")
            self.assertIn("expansion_budget_calls", b["expansion_report"])

    def test_pop_sets_active_and_queue_drains(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "prop5"
            cb.update_blackboard(
                sid,
                {
                    "expansion_state": "queued",
                    "expansion_queue": [
                        {"title": "one", "why": "", "files": ["src/a.py"], "status": "approved"},
                        {"title": "big", "why": "", "files": ["src/1.py", "src/2.py", "src/3.py"], "status": "deferred"},
                    ],
                },
                base_dir=cdir,
            )
            item = cb.pop_next_expansion(sid, base_dir=cdir)
            self.assertEqual(item["title"], "one")
            b = cb.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(b["expansion_state"], "proposed")
            self.assertEqual(b["expansion_active"]["title"], "one")
            # only deferred left -> done + report mentions deferred
            b2 = cb.pop_next_expansion(sid, base_dir=cdir)
            self.assertIsNone(b2)
            b3 = cb.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(b3["expansion_state"], "done")
            self.assertIn("Deferred", b3["expansion_report"])


class MidCheckScopeTests(unittest.TestCase):
    def test_sanctioned_scope_line_present(self) -> None:
        p = smart_router.build_mid_task_check_prompt("diff", sanctioned_scope="Wire CLI dispatch src/frostbyte/cli.py")
        self.assertIn("Sanctioned scope (expansion loop, NOT drift)", p)
        self.assertIn("Wire CLI dispatch", p)
        p2 = smart_router.build_mid_task_check_prompt("diff")
        self.assertNotIn("Sanctioned scope", p2)


class HopCapTests(unittest.TestCase):
    def test_hop_block_hard_capped(self) -> None:
        from frostbyte import debate_engine as de
        from frostbyte.debate_providers import DebateTurnResult

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cdir = root / "collab"
            cdir.mkdir()
            ws = root / "ws"
            src = ws / "src" / "frostbyte"
            src.mkdir(parents=True)
            (src / "big.py").write_text("def f():\n    return '" + "x" * 60 + "'\n" + ("    # " + "y" * 60 + "\n" * 1) * 600, encoding="utf-8")
            sid = "hopcap"
            cb.update_blackboard(
                sid,
                {"goal_summary": "rangkum big", "workspace_cwd": str(ws), "plan_consensus": "none", "debate_status": "idle"},
                base_dir=cdir,
            )
            prompts: list[str] = []

            class FakeWeb:
                name = "web_relay"
                relay_id = ""
                relay_dir = None

                def run_turn(self, prompt, *, actor="", packet=None):
                    prompts.append(prompt)
                    if len(prompts) == 1:
                        return DebateTurnResult(
                            ok=True,
                            provider="web_relay",
                            turn={
                                "schema": "fb.debate.turn.v1",
                                "actor": "web_relay",
                                "stance": "need_context",
                                "plan_hash": "",
                                "summary": "NEEDS_CONTEXT: src/frostbyte/big.py:1-600",
                                "reasoning": ["butuh semua"],
                                "confidence": 0.4,
                            },
                        )
                    return DebateTurnResult(
                        ok=True,
                        provider="web_relay",
                        turn={
                            "schema": "fb.debate.turn.v1",
                            "actor": "web_relay",
                            "stance": "propose",
                            "plan_hash": "hop-v1",
                            "summary": "plan",
                            "reasoning": ["r"],
                            "confidence": 0.9,
                            "contract": [{"type": "flag", "name": "--x"}],
                            "what_if_risks": [
                                {"id": f"wi-{i}", "scenario": f"s{i}", "trigger": f"t{i}", "impact": f"i{i}", "mitigation": f"m{i}"}
                                for i in range(5)
                            ],
                        },
                    )

            board0 = cb.load_blackboard(sid, base_dir=cdir)
            board0 = de._maybe_prefetch_goal_context(sid, board0, de.DebateConfig(), base_dir=cdir)
            cb.update_blackboard(sid, {"debate_ctx_marker": {}}, base_dir=cdir)
            de.step_debate(sid, providers={"web_relay": FakeWeb()}, config=de.DebateConfig(), base_dir=cdir)
            self.assertGreaterEqual(len(prompts), 2)
            self.assertLessEqual(len(prompts[1]), 13500)  # hop cap + header/shape
            self.assertIn("truncated", prompts[1])


if __name__ == "__main__":
    unittest.main()
