"""Regression tests for the waiting_main watchdog.

The global debate fuse deadline is paused while waiting for Main, so a debate
parked at waiting_main (because Main answered in prose instead of calling a
tool) would freeze indefinitely. The watchdog bounds that wait so the loop
resolves instead of hanging to the 600s fuse.
"""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import patch

from frostbyte import collab_blackboard, debate_engine


def _cfg(grace: float) -> debate_engine.DebateConfig:
    return debate_engine.DebateConfig(main_grace_sec=grace, timeout_sec=600.0, budget_calls=40, budget_chars=400000)


def _board(status: str, since: float | None, now: float) -> dict:
    return {
        "debate_status": status,
        "waiting_main_since": since,
        "debate_budget": {"started_at": now, "deadline_at": now + 600, "provider_calls": 3, "chars_used": 5000},
        "plan_debate_log": [],
        "debate_progress_history": [],
    }


def test_watchdog_fires_after_grace() -> None:
    now = 1000.0
    board = _board("waiting_main", now - 300, now)
    assert debate_engine.check_debate_fuses(board, _cfg(240.0), now=now) == "no_progress"


def test_watchdog_within_grace_is_none() -> None:
    now = 1000.0
    board = _board("waiting_main", now - 10, now)
    assert debate_engine.check_debate_fuses(board, _cfg(240.0), now=now) is None


def test_watchdog_disabled_when_grace_zero() -> None:
    now = 1000.0
    board = _board("waiting_main", now - 100000, now)
    assert debate_engine.check_debate_fuses(board, _cfg(0.0), now=now) is None


def test_watchdog_ignores_non_waiting_main() -> None:
    now = 1000.0
    board = _board("running", now - 100000, now)
    assert debate_engine.check_debate_fuses(board, _cfg(240.0), now=now) is None


def test_step_debate_stamps_waiting_main_since(tmp_path: Path) -> None:
    session = "wd-stamp-1"
    with (
        patch.object(debate_engine, "_maybe_prefetch_goal_context", lambda sk, b, cfg, base_dir=None: b),
        patch.object(debate_engine, "_sync_relay_chat", lambda sk, b, prov, base_dir=None: b),
    ):
        board = debate_engine.step_debate(
            session, providers={}, actor="main", base_dir=tmp_path, config=_cfg(240.0)
        )
    assert board.get("debate_status") == "waiting_main"
    assert board.get("waiting_main_since")
    assert board["waiting_main_since"] <= time.time()


def test_step_debate_preserves_original_park_time(tmp_path: Path) -> None:
    session = "wd-stamp-2"
    collab_blackboard.update_blackboard(
        session,
        {"debate_status": "waiting_main", "waiting_main_since": 100.0},
        base_dir=tmp_path,
    )
    with (
        patch.object(debate_engine, "_maybe_prefetch_goal_context", lambda sk, b, cfg, base_dir=None: b),
        patch.object(debate_engine, "_sync_relay_chat", lambda sk, b, prov, base_dir=None: b),
    ):
        board = debate_engine.step_debate(
            session, providers={}, actor="main", base_dir=tmp_path, config=_cfg(240.0)
        )
    # Re-parking without leaving waiting_main keeps the original timer.
    assert board.get("waiting_main_since") == 100.0
