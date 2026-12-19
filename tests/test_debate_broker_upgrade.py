"""Regression tests: broker/packet/gate upgrades from the challenger feedback round.

1. Module-level constants resolve in one symbol hop (no header fallback).
2. GREP reference search: `path:GREP:name` splits and slices usage lines.
3. what_if_risks minimum is per-stance (propose >=5, later turns >=1 delta).
4. Shared slices: fetched slices reach every actor's packet, and unverified
   claims whose files are shared ground truth no longer block the gate.
5. Zero-hop pre-fetch: round 1 is seeded with goal-derived slices.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine, smart_router
from frostbyte.debate_providers import DebateTurnResult


def _wi(n: int) -> list[dict]:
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
        "plan_hash": "pkg-v1",
        "summary": "summary",
        "reasoning": ["independent analysis"],
        "evidence": [],
        "assumptions": [],
        "what_if_risks": _wi(5),
        "objections": [],
        "responses": [],
        "proposed_changes": [{"file": "a.py", "symbol": "f", "change": "x", "verify": "pytest"}],
        "verification": {"commands": ["pytest -q"], "expected": ["pass"], "evidence": []},
        "confidence": 0.9,
    }
    base.update(kw)
    return base


class ConstantSymbolSpanTests(unittest.TestCase):
    def test_module_constant_resolves(self) -> None:
        src = "import os\n\n_SESSION_GUARD_MAX_ENTRIES = 64\n_LIMIT: int = 3\n\ndef foo():\n    pass\n"
        self.assertEqual(smart_router._py_symbol_span(src, "_SESSION_GUARD_MAX_ENTRIES"), (3, 3))
        self.assertEqual(smart_router._py_symbol_span(src, "_LIMIT"), (4, 4))
        self.assertEqual(smart_router._py_symbol_span(src, "foo"), (6, 7))


class GrepSliceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        self.f = self.ws / "src" / "mod.py"
        self.f.parent.mkdir(parents=True)
        self.f.write_text(
            "TOP = 1\n"
            "_SESSION_GUARD_MAX_ENTRIES = 64\n"
            "def use_it():\n"
            "    return _SESSION_GUARD_MAX_ENTRIES - 1\n"
            "OTHER = 2\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_split_path_spec_grep(self) -> None:
        self.assertEqual(
            smart_router._split_path_spec("src/mod.py:GREP:_SESSION_GUARD"),
            ("src/mod.py", "GREP:_SESSION_GUARD"),
        )

    def test_slice_by_grep_finds_usage_lines(self) -> None:
        label, snippet = smart_router._slice_file_by_spec(self.f, "src/mod.py", "GREP:_SESSION_GUARD", 2000, root=self.ws)
        self.assertIn("GREP", label)
        self.assertIn("L2:", snippet)
        self.assertIn("L4:", snippet)
        self.assertNotIn("OTHER = 2", snippet.split("L4")[0])

    def test_grep_no_match_reports_cleanly(self) -> None:
        label, snippet = smart_router._slice_file_by_spec(self.f, "src/mod.py", "GREP:nonexistent_key", 2000, root=self.ws)
        self.assertIn("no matches", snippet)

    def test_extract_context_requests_accepts_grep_and_multi(self) -> None:
        turn = {
            "summary": "NEEDS_CONTEXT: src/mod.py:GREP:_SESSION and src/other.py:10-40",
            "reasoning": [],
        }
        out = debate_engine._extract_context_requests(turn)
        self.assertIn("src/mod.py:GREP:_SESSION", out)
        self.assertIn("src/other.py:10-40", out)


class WhatIfStanceTests(unittest.TestCase):
    def test_propose_still_requires_five(self) -> None:
        errs = cb.validate_debate_turn(_turn("challenger", "propose", what_if_risks=_wi(3)))
        self.assertIn("what_if_risks_insufficient", errs)

    def test_counter_accept_need_only_delta_one(self) -> None:
        for stance in ("counter", "accept", "revise"):
            turn = _turn(
                "challenger",
                stance,
                what_if_risks=[{"id": "wi-d1", "scenario": "new delta risk", "trigger": "t", "impact": "i", "mitigation": "m"}],
            )
            if stance == "counter":
                turn["objections"] = [
                    {
                        "severity": "major",
                        "claim": "schema mismatch",
                        "evidence_ref": "src/f.py:1-9",
                        "requested_change": "align schema",
                    }
                ]
            errs = cb.validate_debate_turn(turn)
            self.assertNotIn("what_if_risks_insufficient", errs, stance)

    def test_zero_what_if_still_fails(self) -> None:
        errs = cb.validate_debate_turn(_turn("challenger", "revise", what_if_risks=[]))
        self.assertIn("what_if_risks_insufficient", errs)


class SharedSlicesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cdir = Path(self._tmp.name)
        self.sid = "shared-slices-test"
        self.ws = Path(self._tmp.name) / "ws"
        (self.ws / "src").mkdir(parents=True)
        (self.ws / "src" / "ledger.py").write_text("X = 1\n", encoding="utf-8")
        cb.update_blackboard(
            self.sid,
            {
                "goal_summary": "test",
                "workspace_cwd": str(self.ws),
                "plan_hash": "pkg-v1",
                "debate_status": "running",
                "debate_actor_confidence": {"helper": 0.9, "challenger": 0.9, "main": 0.9},
                "debate_quality": {"grounded_ratio": 1.0},
                "debate_shared_slices": [
                    {"ref": "src/ledger.py:1-20", "content": "X = 1\nY = 2"}
                ],
            },
            base_dir=self.cdir,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_claim_on_shared_file_no_longer_blocks_gate(self) -> None:
        b = cb.load_blackboard(self.sid, base_dir=self.cdir)
        b["debate_unverified_claims"] = {"helper": ["Skema di src/ledger.py belum diverifikasi langsung."]}
        self.assertEqual(cb.compute_debate_quality_gate(b), "ok")

    def test_claim_on_unshared_file_still_blocks(self) -> None:
        (self.ws / "src" / "other.py").write_text("Q = 9\n", encoding="utf-8")
        b = cb.load_blackboard(self.sid, base_dir=self.cdir)
        b["debate_unverified_claims"] = {"helper": ["Skema di src/other.py belum diverifikasi langsung."]}
        self.assertEqual(cb.compute_debate_quality_gate(b), "unverified_claims")

    def test_packet_renders_shared_slices(self) -> None:
        b = cb.load_blackboard(self.sid, base_dir=self.cdir)
        packet = cb.format_debate_packet(b)
        self.assertIn("Shared slices", packet)
        self.assertIn("src/ledger.py:1-20", packet)
        self.assertIn("Y = 2", packet)

    def test_step_debate_records_fetched_slice_as_shared(self) -> None:
        board = cb.load_blackboard(self.sid, base_dir=self.cdir)
        board["plan_hash"] = "pkg-v1"
        cb.update_blackboard(self.sid, {"plan_hash": "pkg-v1", "debate_shared_slices": []}, base_dir=self.cdir)
        board = cb.load_blackboard(self.sid, base_dir=self.cdir)

        class _Fake:
            def __init__(self) -> None:
                self.calls = 0

            def run_turn(self, prompt: str, *, actor: str = "", packet=None) -> DebateTurnResult:  # noqa: ANN001, ANN002, ANN003
                self.calls += 1
                if self.calls == 1:
                    return DebateTurnResult(
                        ok=True,
                        provider="fake",
                        turn=_turn("challenger", "need_context", summary="NEEDS_CONTEXT: src/ledger.py:1-10"),
                    )
                return DebateTurnResult(ok=True, provider="fake", turn=_turn("challenger", "propose"))

        fake = _Fake()
        # make first provider turn a propose to skip pre-fetch interference: goal has no
        # matching keywords for ledger.py? "test" is <5 chars so no pre-fetch happens.
        res = debate_engine.step_debate(
            self.sid,
            providers={"challenger": fake},
            actor="challenger",
            base_dir=self.cdir,
        )
        b2 = cb.load_blackboard(self.sid, base_dir=self.cdir)
        shared = b2.get("debate_shared_slices") or []
        self.assertTrue(any("ledger" in str(s.get("ref") or "") for s in shared), shared)
        self.assertEqual(fake.calls, 2)
        self.assertIsNotNone(res)


class PrefetchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        (self.ws / "src" / "frostbyte").mkdir(parents=True)
        (self.ws / "src" / "frostbyte" / "guard_store.py").write_text(
            "GUARD_MAX = 5\n\ndef load_guard():\n    pass\n", encoding="utf-8"
        )
        (self.ws / "src" / "frostbyte" / "unrelated.py").write_text("Z = 1\n", encoding="utf-8")
        self.cdir = Path(self._tmp.name) / "collab"
        self.sid = "prefetch-test"
        cb.update_blackboard(
            self.sid,
            {
                "goal_summary": "buat laporan frostbyte guard session breaker state",
                "workspace_cwd": str(self.ws),
                "plan_hash": "pf-v1",
                "debate_status": "running",
            },
            base_dir=self.cdir,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_prefetch_seeds_shared_slices_from_goal(self) -> None:
        cfg = debate_engine.debate_config_from_env()
        board = cb.load_blackboard(self.sid, base_dir=self.cdir)
        out = debate_engine._maybe_prefetch_goal_context(self.sid, board, cfg, base_dir=self.cdir)
        shared = out.get("debate_shared_slices") or []
        self.assertTrue(any("guard_store" in str(s.get("ref") or "") for s in shared), shared)
        ctx = out.get("debate_context_budget") or {}
        self.assertGreaterEqual(int(ctx.get("slices_used") or 0), 1)
        packet = cb.format_debate_packet(out)
        self.assertIn("GUARD_MAX", packet)

    def test_prefetch_skipped_once_debate_has_log_or_budget(self) -> None:
        cb.update_blackboard(
            self.sid,
            {"plan_debate_log": [{"round": 0, "role": "reviewer", "vote": "agree", "note": "x"}]},
            base_dir=self.cdir,
        )
        cfg = debate_engine.debate_config_from_env()
        board = cb.load_blackboard(self.sid, base_dir=self.cdir)
        out = debate_engine._maybe_prefetch_goal_context(self.sid, board, cfg, base_dir=self.cdir)
        self.assertFalse(out.get("debate_shared_slices"))


if __name__ == "__main__":
    unittest.main()
