"""Regression: gate-hold status survives non-accept turns (u15 stall), broad
redispatch condition, and sensitive-module outline policy in the broker."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine
from frostbyte.debate_providers import DebateTurnResult


def _turn(actor: str, stance: str, **kw) -> dict:
    t = {
        "schema": "fb.debate.turn.v1",
        "actor": actor,
        "stance": stance,
        "plan_hash": kw.pop("plan_hash", "h1"),
        "summary": kw.pop("summary", f"{actor} {stance}"),
        "reasoning": kw.pop("reasoning", ["karena " + stance]),
        "confidence": kw.pop("confidence", 0.9),
    }
    t.update(kw)
    return t


class HoldStatusSurvivalTests(unittest.TestCase):
    def _seed_held(self, cdir: Path, sid: str) -> None:
        cb.update_blackboard(
            sid,
            {
                "goal_summary": "g",
                "plan_hash": "h1",
                "plan_negotiation_round": 1,
                "helper_plan_vote": "agree",
                "reviewer_plan_vote": "agree",
                "executor_plan_vote": "agree",
                "plan_consensus": "negotiating",
                "debate_status": "low_confidence",
                "debate_actor_confidence": {"challenger": 0.6, "helper": 0.9, "main": 0.9},
                "debate_quality": {"grounded_ratio": 1.0},
                "debate_verification": {"commands": ["pytest"]},
                "plan_debate_log": [
                    {"role": "reviewer", "stance": "propose", "note": "p", "confidence": 0.6, "contract": [{"name": "--x"}]},
                ],
                "debate_agreed_contract": [{"name": "--x"}],
                "debate_contract_signoffs": {"challenger": ["--x"], "helper": ["--x"], "main": ["--x"]},
            },
            base_dir=cdir,
        )

    def test_need_context_turn_keeps_hold_reason(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "holds1"
            self._seed_held(cdir, sid)
            b = cb.record_debate_turn(
                sid,
                _turn("challenger", "need_context", summary="NEEDS_CONTEXT: src/frostbyte/cli.py:1-10", reasoning=["butuh cli"], confidence=0.6),
                base_dir=cdir,
            )
            self.assertEqual(b.get("debate_status"), "low_confidence")
            self.assertTrue(cb.debate_needs_redispatch(b))

    def test_abstain_turn_keeps_hold_reason(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "holds2"
            self._seed_held(cdir, sid)
            b = cb.record_debate_turn(
                sid,
                _turn("challenger", "abstain", summary="skip", reasoning=["provider error"], confidence=0.0),
                base_dir=cdir,
            )
            self.assertEqual(b.get("debate_status"), "low_confidence")

    def test_redispatch_false_when_converged_or_votes_split_or_terminal(self) -> None:
        base = {
            "helper_plan_vote": "agree",
            "reviewer_plan_vote": "agree",
            "executor_plan_vote": "agree",
            "debate_status": "running",
            "debate_actor_confidence": {"challenger": 0.6, "helper": 0.9, "main": 0.9},
            "debate_quality": {"grounded_ratio": 1.0},
            "debate_verification": {"commands": ["pytest"]},
            "plan_debate_log": [{"role": "reviewer", "stance": "propose", "note": "p", "confidence": 0.6}],
            "plan_open_objections": [],
        }
        # unanimous votes, gate unmet (challenger 0.6), status label "running" ->
        # the u15 stall case: redispatch must fire on substance, not label
        self.assertTrue(cb.debate_needs_redispatch(dict(base)))
        b1 = dict(base)
        b1["debate_actor_confidence"] = {"challenger": 0.9, "helper": 0.9, "main": 0.9}
        b1["plan_debate_log"] = [{"role": "reviewer", "stance": "propose", "note": "p", "confidence": 0.9}]
        self.assertFalse(cb.debate_needs_redispatch(b1))  # converged -> no
        b2 = dict(base)
        b2["debate_status"] = "fused"
        self.assertFalse(cb.debate_needs_redispatch(b2))
        b3 = dict(base)
        b3["executor_plan_vote"] = "object"
        self.assertFalse(cb.debate_needs_redispatch(b3))


class SensitiveOutlineTests(unittest.TestCase):
    def _ws(self, root: Path) -> None:
        src = root / "src" / "frostbyte"
        src.mkdir(parents=True)
        (src / "state_store.py").write_text(
            "COOKIE_HEADER = 'session-cookie-aaaabbbbcccc'\n\n\ndef load_cookie(base_dir):\n    return 'raw-cookie-value-xyz'\n",
            encoding="utf-8",
        )
        (src / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")

    def test_outline_only_names(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._ws(root)
            out = debate_engine._outline_single_file(root / "src" / "..", "src/frostbyte/state_store.py:1-20")
            self.assertIn("outline only - sensitive module", out)
            self.assertIn("load_cookie@L4", out)
            self.assertNotIn("raw-cookie-value", out)
            self.assertNotIn("aaaabbbbcccc", out)

    def test_outside_workspace_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._ws(root)
            out = debate_engine._outline_single_file(root, "../../Windows/win.ini")
            self.assertIn("outside workspace", out)

    def test_broker_delivers_outline_not_body(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._ws(root)
            cdir = root / "collab"
            cdir.mkdir()
            sid = "brok1"
            cb.update_blackboard(
                sid,
                {
                    "goal_summary": "rangkum state",
                    "workspace_cwd": str(root),
                    "plan_hash": "",
                    "plan_consensus": "none",
                    "debate_status": "idle",
                },
                base_dir=cdir,
            )
            prompts: list[str] = []

            class FakeWeb:
                name = "challenger"

                def run_turn(self, prompt, *, actor="", packet=None):
                    prompts.append(prompt)
                    if len(prompts) == 1:
                        return DebateTurnResult(
                            ok=True,
                            provider="native_flash",
                            turn=_turn(
                                "challenger",
                                "need_context",
                                plan_hash="",
                                summary="NEEDS_CONTEXT: src/frostbyte/state_store.py:1-10\nNEEDS_CONTEXT: src/frostbyte/app.py:1-5",
                                reasoning=["butuh"],
                                confidence=0.5,
                            ),
                        )
                    return DebateTurnResult(
                        ok=True,
                        provider="native_flash",
                        turn=_turn(
                            "challenger",
                            "propose",
                            plan_hash="p1",
                            summary="plan",
                            reasoning=["r1", "r2"],
                            confidence=0.9,
                            contract=[{"type": "flag", "name": "--limit"}],
                            what_if_risks=[
                                {"id": f"wi-{i}", "scenario": f"s{i}", "trigger": f"t{i}", "impact": f"i{i}", "mitigation": f"m{i}"}
                                for i in range(5)
                            ],
                        ),
                    )

            board = cb.load_blackboard(sid, base_dir=cdir)
            board = debate_engine._maybe_prefetch_goal_context(
                sid, board, debate_engine.DebateConfig(), base_dir=cdir
            )
            debate_engine.step_debate(
                sid,
                providers={"challenger": FakeWeb()},
                config=debate_engine.DebateConfig(),
                actor="challenger",
                base_dir=cdir,
            )
            self.assertTrue(len(prompts) >= 2, "hop lanjutan harus terjadi")
            follow = prompts[1]
            self.assertIn("outline only - sensitive module", follow)
            self.assertNotIn("raw-cookie-value", follow)
            self.assertIn("run()", follow)  # file normal tetap terkirim isinya


if __name__ == "__main__":
    unittest.main()
