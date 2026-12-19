"""Regression tests: context-request extraction hygiene and untracked-file
inclusion in the git diff context packet.

Challenger feedback (epoch-report session):
1. The broker fed the whole need_context payload (summary + narrative reasoning)
   into the hint extractor, producing false "requested target(s) not yet
   delivered: Perlu, membaca, bagaimana, state, MITM..." warnings and wasted
   budget. The broker now extracts only path-validated targets.
2. Stage-2 review packets were blind to new untracked modules (git diff only
   shows tracked files), forcing 3-4 sequential NEEDS_CONTEXT hops to read one
   new file. Untracked code files now ship with symbol outline + head.
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine
from frostbyte import smart_router
from frostbyte.debate_providers import DebateTurnResult


def _wi(n: int = 3) -> list[dict]:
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
        "proposed_changes": [],
        "verification": {"commands": ["pytest -q"], "expected": ["pass"], "evidence": []},
        "confidence": 0.9,
    }
    base.update(kw)
    return base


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


class ContextExtractionTests(unittest.TestCase):
    def test_paths_only_from_summary(self) -> None:
        turn = _turn(
            "challenger",
            "need_context",
            summary="NEEDS_CONTEXT: src/frostbyte/cli.py:244-260",
            reasoning=[
                "Perlu membaca bagaimana state MITM dan epoch/kompaksi",
                "Executor harus memeriksa codex_chain_state.json lebih dulu",
            ],
        )
        out = debate_engine._extract_context_requests(turn)
        self.assertEqual(out, "NEEDS_CONTEXT: src/frostbyte/cli.py:244-260")

    def test_falls_back_to_reasoning(self) -> None:
        turn = _turn(
            "challenger",
            "need_context",
            summary="butuh baca file",
            reasoning=["Lihat src/frostbyte/mitm_summarizer.py:FrozenPrefixStore ya"],
        )
        out = debate_engine._extract_context_requests(turn)
        self.assertIn("mitm_summarizer.py:FrozenPrefixStore", out)

    def test_prose_only_returns_empty(self) -> None:
        turn = _turn("challenger", "need_context", summary="NEEDS_CONTEXT: bagaimana state MITM epoch/kompaksi")
        self.assertEqual(debate_engine._extract_context_requests(turn), "")

    def test_trailing_punctuation_stripped(self) -> None:
        turn = _turn("challenger", "need_context", summary="baca src/a.py:1-5, lalu src/b.json.")
        out = debate_engine._extract_context_requests(turn)
        self.assertIn("src/a.py:1-5", out)
        self.assertIn("src/b.json", out)
        self.assertNotIn("src/a.py:1-5,", out)

    def test_caps_at_six(self) -> None:
        paths = "\n".join(f"NEEDS_CONTEXT: f{i}.py:1-2" for i in range(9))
        turn = _turn("challenger", "need_context", summary=paths)
        out = debate_engine._extract_context_requests(turn)
        self.assertEqual(len(out.splitlines()), 6)


class BrokerHygieneIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.ws = self.base / "ws"
        self.ws.mkdir()
        (self.ws / "a.py").write_text("\n".join(f"line{i}" for i in range(30)), encoding="utf-8")
        self.cdir = self.base / "collab"
        self.sid = "hygiene-test"
        cb.update_blackboard(
            self.sid,
            {"goal_summary": "test goal", "workspace_cwd": str(self.ws)},
            base_dir=self.cdir,
        )
        # Flow inversion: the executor authors the plan first; reviewer turns are challenger turns.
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

    def test_narrative_words_never_reach_hint_extractor(self) -> None:
        prov = _CapturingProvider(
            [
                _turn(
                    "challenger",
                    "need_context",
                    summary="NEEDS_CONTEXT: a.py:1-10",
                    reasoning=["Perlu membaca bagaimana state MITM dan epoch/kompaksi", "Executor"],
                ),
                _turn("challenger", "propose"),
            ]
        )
        debate_engine.step_debate(self.sid, providers={"challenger": prov}, base_dir=self.cdir)
        self.assertEqual(prov.calls, 2)
        self.assertIn("L1: line0", prov.prompts[1])
        self.assertNotIn("not yet delivered", prov.prompts[1])
        broker_sec = prov.prompts[1].split("[Local Context Broker", 1)[1]
        self.assertIn("### File: a.py:1-10", broker_sec)
        self.assertNotIn("bagaimana", broker_sec)

    def test_prose_only_request_breaks_without_extra_call(self) -> None:
        prov = _CapturingProvider(
            [_turn("challenger", "need_context", summary="NEEDS_CONTEXT: bagaimana state MITM epoch/kompaksi")]
        )
        board = debate_engine.step_debate(self.sid, providers={"challenger": prov}, base_dir=self.cdir)
        self.assertEqual(prov.calls, 1)
        self.assertEqual(board.get("debate_actor_stance", {}).get("challenger"), "need_context")
        self.assertEqual(debate_engine.select_next_actor(board), "helper")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=15, check=True)


class UntrackedDiffContextTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        _git(self.repo, "init", "-q")
        (self.repo / "base.py").write_text("BASE = 1\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "c1")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _commit_base(self) -> None:
        (self.repo / "base.py").write_text("BASE = 2\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "c2")
        (self.repo / "base.py").write_text("BASE = 3\n", encoding="utf-8")

    def test_untracked_new_module_included(self) -> None:
        self._commit_base()
        body = "\n".join(f"TAIL_{i} = {i}" for i in range(300))
        (self.repo / "newmod.py").write_text(
            f"class NewReport:\n    def build(self):\n        return 1\n\n\n{body}\n",
            encoding="utf-8",
        )
        block, files = smart_router.pack_git_diff_context(cwd=self.repo, max_bytes=6144)
        self.assertIn("New files (untracked", block)
        self.assertIn("#### New file: newmod.py", block)
        self.assertIn("class NewReport", block)
        self.assertIn("NewReport@L1", block)  # symbol outline
        self.assertIn("newmod.py", files)

    def test_purely_new_file_still_packs(self) -> None:
        # tracked tree clean, only an untracked new file, fallback disabled
        (self.repo / "only_new.py").write_text("def only():\n    return 42\n", encoding="utf-8")
        block, files = smart_router.pack_git_diff_context(cwd=self.repo, max_bytes=4096, include_last_commit=False)
        self.assertIn("#### New file: only_new.py", block)
        self.assertIn("only_new.py", files)

    def test_non_code_and_sensitive_excluded(self) -> None:
        self._commit_base()
        (self.repo / "notes.txt").write_text("scratch\n", encoding="utf-8")
        (self.repo / ".env").write_text("API_KEY=sk-plainsecret999\n", encoding="utf-8")
        (self.repo / "keys.py").write_text('API_KEY = "sk-anothersecret888"\n\ndef load():\n    return 1\n', encoding="utf-8")
        block, files = smart_router.pack_git_diff_context(cwd=self.repo, max_bytes=6144)
        self.assertNotIn("notes.txt", files)
        self.assertNotIn("sk-plainsecret999", block)
        self.assertNotIn("sk-anothersecret888", block)
        if "keys.py" in files:
            self.assertIn("[REDACTED", block)

    def test_budget_respected(self) -> None:
        self._commit_base()
        for i in range(6):
            (self.repo / f"mod{i}.py").write_text("\n".join(f"X_{i}_{j} = {j}" for j in range(200)), encoding="utf-8")
        block, _files = smart_router.pack_git_diff_context(cwd=self.repo, max_bytes=2048)
        self.assertLessEqual(len(block), 2048 + 40)
        self.assertIn("not expanded", block)


if __name__ == "__main__":
    unittest.main()