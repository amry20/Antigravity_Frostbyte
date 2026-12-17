"""Regression tests for frostbyte savings-audit and relay context_slices_chars reduction."""

from __future__ import annotations

import json
from pathlib import Path
import time

import pytest

from frostbyte import cli, collab_blackboard, debate_engine
from frostbyte.debate_providers import DebateTurnResult
from frostbyte.savings_audit import (
    EXIT_OK,
    EXIT_UNREADABLE,
    EXIT_WASTE,
    build_savings_audit,
)


def _write_json(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def _write_jsonl(path: Path, rows: list[object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [r if isinstance(r, str) else json.dumps(r) for r in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_savings_audit_empty_dir_is_ok_and_readonly(tmp_path: Path) -> None:
    data_dir = tmp_path / "fb_empty"
    data_dir.mkdir()
    report = build_savings_audit(data_dir=data_dir, limit=5, category="all", now=1_700_000_000.0)
    assert report["exit_code"] == EXIT_OK
    assert report["status"] == "ok"
    assert report["condenser"]["cli_ledger"]["entries"] == 0
    assert report["condenser"]["mitm_condensation"]["entries"] == 0
    assert report["relay"]["sessions_scanned"] == 0
    assert list(data_dir.iterdir()) == []


def test_savings_audit_missing_dir_exits_2(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist"
    report = build_savings_audit(data_dir=missing)
    assert report["exit_code"] == EXIT_UNREADABLE
    assert report["status"] == "unreadable"


def test_savings_audit_invalid_args(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(ValueError):
        build_savings_audit(data_dir=tmp_path, limit=0)
    with pytest.raises(ValueError):
        build_savings_audit(data_dir=tmp_path, category="invalid")

    rc = cli.main(["savings-audit", "--data-dir", str(tmp_path), "--limit", "0"])
    assert rc == EXIT_UNREADABLE
    assert "--limit must be >= 1" in capsys.readouterr().err


def test_savings_audit_corrupt_files_exit_2_without_crash(tmp_path: Path) -> None:
    data_dir = tmp_path / "fb_corrupt"
    data_dir.mkdir()
    # 100% corrupt CLI ledger with NaN and truncated line
    (data_dir / "ledger.jsonl").write_text('{"raw_bytes": NaN}\n{"raw_bytes": 100', encoding="utf-8")

    report = build_savings_audit(data_dir=data_dir, category="condenser")
    assert report["exit_code"] == EXIT_UNREADABLE
    assert report["condenser"]["cli_ledger"]["entries"] == 0
    assert report["condenser"]["cli_ledger"]["corrupt_lines"] == 2
    assert report["condenser"]["cli_ledger"]["incomplete_tail_line"] is True

    # 100% corrupt collab board
    collab_dir = data_dir / "collab"
    collab_dir.mkdir()
    (collab_dir / "bad_session.json").write_text("{truncated", encoding="utf-8")
    relay_rep = build_savings_audit(data_dir=data_dir, category="relay")
    assert relay_rep["exit_code"] == EXIT_UNREADABLE


def test_savings_audit_healthy_condenser_and_relay_cli_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "fb_healthy"
    data_dir.mkdir()

    # CLI ledger (bytes) with 1 cache hit and 1 cache miss
    _write_jsonl(
        data_dir / "ledger.jsonl",
        [
            {
                "ts": "2026-12-17T01:00:00Z",
                "cmd": "git status",
                "raw_bytes": 10000,
                "out_bytes": 1000,
                "est_tokens_saved": 2250,
                "cached": True,
                "strategy": "clean",
            },
            {
                "ts": "2026-12-17T01:01:00Z",
                "cmd": "pytest -q",
                "raw_bytes": 20000,
                "out_bytes": 2000,
                "est_tokens_saved": 4500,
                "cached": False,
                "strategy": "head_tail",
            },
        ],
    )
    # Layer-1 cache entry
    _write_json(
        data_dir / "cache" / "abc123.json",
        {
            "cmd": "git status",
            "cwd": ".",
            "output": "ok",
            "exit_code": 0,
            "raw_bytes": 10000,
            "out_bytes": 1000,
            "strategy": "clean",
            "ts": time.time(),
        },
    )
    # MITM ledger (chars)
    _write_jsonl(
        data_dir / "mitm" / "ledger.jsonl",
        [
            {
                "ts": "2026-12-17T01:02:00Z",
                "stage": "frozen_hit",
                "raw_chars": 5000,
                "out_chars": 1000,
                "prefix_saved_chars": 4000,
            }
        ],
    )
    # Healthy collab board
    _write_json(
        data_dir / "collab" / "sess1.json",
        {
            "session_key": "sess1",
            "goal_summary": "Test healthy relay",
            "debate_status": "converged",
            "debate_repo_map": "src/a.py: foo",
            "debate_budget": {"provider_calls": 2, "chars_used": 3000, "tokens_est": 750},
            "debate_context_budget": {"slices_used": 1, "chars_used": 800},
            "debate_shared_slices": [{"ref": "src/a.py:1-20", "content": "def foo(): pass"}],
        },
    )

    rc = cli.main(["savings-audit", "--data-dir", str(data_dir), "--category", "all", "--json"])
    assert rc == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    cond = payload["condenser"]
    assert cond["cli_ledger"]["unit"] == "bytes"
    assert cond["cli_ledger"]["cache_hits"] == 1
    assert cond["cli_ledger"]["cache_misses"] == 1
    assert cond["cli_ledger"]["bytes_saved"] == 27000
    assert cond["mitm_condensation"]["unit"] == "chars"
    assert cond["mitm_condensation"]["frozen_hits"] == 1
    assert cond["mitm_condensation"]["chars_saved"] == 4000
    assert cond["mitm_condensation"]["prefix_saved_chars"] == 4000
    relay = payload["relay"]
    assert relay["unit"] == "chars"
    assert relay["total_calls"] == 2
    assert relay["avg_turn_chars_per_call"] == 1500.0
    assert relay["per_turn_avg_by_part"]["context_slices_chars"] == 400.0


def test_savings_audit_waste_above_threshold_exits_1(tmp_path: Path) -> None:
    data_dir = tmp_path / "fb_waste"
    data_dir.mkdir()
    _write_jsonl(
        data_dir / "ledger.jsonl",
        [
            {
                "ts": "2026-12-17T01:00:00Z",
                "cmd": "cat big.log",
                "raw_bytes": 50000,
                "out_bytes": 49500,
                "est_tokens_saved": 125,
                "cached": False,
                "strategy": "passthrough",
            }
        ],
    )
    cond_rep = build_savings_audit(data_dir=data_dir, category="condenser")
    assert cond_rep["exit_code"] == EXIT_WASTE
    assert cond_rep["status"] == "waste_above_threshold"


class _NeedContextThenAcceptProvider:
    name = "web_relay"

    def __init__(self, target_file: str) -> None:
        self.target_file = target_file
        self.prompts: list[str] = []

    def run_turn(self, prompt: str, *, actor: str, packet: dict) -> DebateTurnResult:
        self.prompts.append(prompt)
        if len(self.prompts) == 1:
            return DebateTurnResult(
                ok=True,
                turn={
                    "schema": "fb.debate.turn.v1",
                    "actor": "web_relay",
                    "stance": "need_context",
                    "plan_hash": "p1",
                    "summary": f"NEEDS_CONTEXT: {self.target_file}:1-400",
                },
            )
        return DebateTurnResult(
            ok=True,
            turn={
                "schema": "fb.debate.turn.v1",
                "actor": "web_relay",
                "stance": "propose",
                "plan_hash": "p1",
                "summary": "Proposed after bounded slice",
                "reasoning": ["Checked bounded file slice with line numbers"],
                "evidence": [{"kind": "file", "ref": f"{self.target_file}:1-20", "claim": "verified", "verified": True}],
                "what_if_risks": [
                    {"id": f"wi-{i}", "scenario": "s", "trigger": "t", "impact": "i", "mitigation": "m"}
                    for i in range(5)
                ],
                "verification": {"commands": ["python -m pytest -q"], "expected": ["0"]},
                "contract": [{"type": "flag", "name": "--limit", "value": "10"}],
                "confidence": 0.9,
            },
        )


def test_relay_context_slices_chars_capped_and_measured(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    # Create a >16 KB file so an unbounded hop would have hit 12,288 chars
    big_lines = [f"def fn_{i}():\n    return 'payload_{i}_' + 'x' * 50\n" for i in range(250)]
    (ws / "src" / "big_mod.py").write_text("".join(big_lines), encoding="utf-8")

    data_dir = tmp_path / "fb_data"
    collab_dir = data_dir / "collab"
    collab_blackboard.update_blackboard(
        "s_ctx",
        {"goal_summary": "Inspect big_mod", "workspace_cwd": str(ws)},
        base_dir=collab_dir,
    )
    provider = _NeedContextThenAcceptProvider("src/big_mod.py")
    board = debate_engine.step_debate(
        "s_ctx",
        providers={"web_relay": provider},
        actor="web_relay",
        base_dir=collab_dir,
    )

    ctx_chars = int((board.get("debate_context_budget") or {}).get("chars_used") or 0)
    # Previously hop_cap was 12,288; now bounded to <= 4,096 per hop (+ <=600*2 prefetch if any)
    assert 0 < ctx_chars <= 5300
    for sl in board.get("debate_shared_slices") or []:
        assert len(str(sl.get("content") or "")) <= 600

    # Grounding & contract pinning remain intact
    assert len(board.get("debate_agreed_contract") or []) == 1
    assert len(provider.prompts) == 2
    assert "Newly delivered slices:" in provider.prompts[1]

    # Measure via savings-audit
    audit = build_savings_audit(data_dir=data_dir, category="relay")
    assert audit["relay"]["totals_by_part"]["context_slices_chars"] == ctx_chars
