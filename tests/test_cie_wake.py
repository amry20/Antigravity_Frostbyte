"""Tests for the CIE wake-from-idle supervisor (bounded, idle-gated headless build worker)."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from frostbyte import cie_wake, collab_blackboard as cb


class FakeProc:
    def __init__(self) -> None:
        self.pid = 4242

    def wait(self, timeout: float | None = None) -> int:  # noqa: ARG002
        return 0


def _seed(tmp_path: Path, sid: str, *, pending=True, ws=None, hb_age=None,
          wake_runs=0, approved=2, extra=None) -> Path:
    cdir = tmp_path / "collab"
    queue = [{"title": f"idea {i}", "why": "w", "files": [f"src/frostbyte/a{i}.py"], "status": "approved"} for i in range(approved)]
    board = {
        "goal_summary": "improve pipeline",
        "cie_build_pending": pending,
        "expansion_state": "queued",
        "expansion_queue": queue,
        "wake_runs": wake_runs,
    }
    if ws is not None:
        board["workspace_cwd"] = str(ws)
    if hb_age is not None:
        board["last_agent_activity"] = time.time() - hb_age
    if extra:
        board.update(extra)
    cb.update_blackboard(sid, board, base_dir=cdir)
    return cdir


def test_should_wake_eligible(tmp_path: Path) -> None:
    cdir = _seed(tmp_path, "w1", ws=tmp_path, hb_age=999)
    b = cb.load_blackboard("w1", base_dir=cdir)
    ok, reason = cie_wake.should_wake(b, time.time(), cie_wake.wake_config())
    assert ok is True and reason == "eligible"


def test_should_wake_blocked_cases(tmp_path: Path) -> None:
    cfg = cie_wake.wake_config()
    now = time.time()
    # agent active (recent heartbeat)
    b = cb.load_blackboard("w2", base_dir=_seed(tmp_path, "w2", ws=tmp_path, hb_age=5))
    assert cie_wake.should_wake(b, now, cfg) == (False, "agent_active")
    # not pending
    b = cb.load_blackboard("w3", base_dir=_seed(tmp_path, "w3", ws=tmp_path, hb_age=999, pending=False))
    assert cie_wake.should_wake(b, now, cfg)[0] is False
    # max runs reached
    b = cb.load_blackboard("w4", base_dir=_seed(tmp_path, "w4", ws=tmp_path, hb_age=999, wake_runs=cfg["max_runs"]))
    assert cie_wake.should_wake(b, now, cfg) == (False, "max_runs")
    # no approved items
    b = cb.load_blackboard("w5", base_dir=_seed(tmp_path, "w5", ws=tmp_path, hb_age=999, approved=0))
    assert cie_wake.should_wake(b, now, cfg) == (False, "no_approved")


def test_scan_and_wake_spawns_when_idle(tmp_path: Path) -> None:
    cdir = _seed(tmp_path, "spawn1", ws=tmp_path, hb_age=999, approved=3)
    calls = []

    def _fake_popen(argv, cwd, env):
        calls.append({"argv": argv, "cwd": cwd})
        return FakeProc()

    res = cie_wake.scan_and_wake(cdir, popen=_fake_popen)
    assert res and res[0]["spawned"] is True and res[0]["items"] == 3
    assert len(calls) == 1
    assert calls[0]["cwd"] == str(tmp_path)
    assert "--approval-mode" in calls[0]["argv"]
    b = cb.load_blackboard("spawn1", base_dir=cdir)
    assert int(b["wake_runs"]) == 1
    assert b["expansion_queue"] == []  # handed items removed
    assert sum(1 for h in (b.get("expansion_history") or []) if str(h.get("status")) == "dispatched") == 3
    assert b.get("cie_build_pending") is False  # nothing left -> flag cleared


def test_scan_and_wake_skips_when_agent_active(tmp_path: Path) -> None:
    cdir = _seed(tmp_path, "active1", ws=tmp_path, hb_age=5)
    res = cie_wake.scan_and_wake(cdir, popen=lambda *a: FakeProc())
    assert res == []  # not eligible -> no result entry, nothing spawned


def test_scan_and_wake_lock_prevents_second(tmp_path: Path) -> None:
    cdir = _seed(tmp_path, "lock1", ws=tmp_path, hb_age=999)
    lk = cie_wake._lock_path("lock1", cdir)
    lk.write_text('{"pid": 1, "ts": %s}' % time.time(), encoding="utf-8")
    res = cie_wake.scan_and_wake(cdir, popen=lambda *a: FakeProc())
    assert res and res[0]["spawned"] is False and res[0]["reason"] == "lock_held"


def test_scan_and_wake_requires_workspace(tmp_path: Path) -> None:
    cdir = _seed(tmp_path, "nows", ws=None, hb_age=999)
    res = cie_wake.scan_and_wake(cdir, popen=lambda *a: FakeProc())
    assert res and res[0]["spawned"] is False and res[0]["reason"] == "no_workspace"
    assert cb.load_blackboard("nows", base_dir=cdir).get("wake_runs", 0) == 0


def test_scan_and_wake_max_runs_clears_flag(tmp_path: Path) -> None:
    cfg = cie_wake.wake_config()
    cdir = _seed(tmp_path, "cap1", ws=tmp_path, hb_age=999, wake_runs=cfg["max_runs"])
    res = cie_wake.scan_and_wake(cdir, popen=lambda *a: FakeProc())
    assert res == []
    assert cb.load_blackboard("cap1", base_dir=cdir).get("cie_build_pending") is False


def test_scan_and_wake_disabled(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FROSTBYTE_CIE_WAKE", "0")
    cdir = _seed(tmp_path, "off1", ws=tmp_path, hb_age=999)
    assert cie_wake.scan_and_wake(cdir, popen=lambda *a: FakeProc()) == []


def test_build_wake_prompt_lists_items() -> None:
    board = {"goal_summary": "cut latency", "expansion_queue": []}
    items = [{"title": "Clamp concurrency", "why": "guard", "files": ["src/a.py"]}]
    p = cie_wake.build_wake_prompt(board, items)
    assert "FrostByte CIE autonomous build" in p
    assert "Clamp concurrency" in p and "cut latency" in p


def test_config_env_overrides(monkeypatch) -> None:
    monkeypatch.setenv("FROSTBYTE_CIE_WAKE_IDLE_SEC", "45")
    monkeypatch.setenv("FROSTBYTE_CIE_WAKE_APPROVAL_MODE", "auto_edit")
    cfg = cie_wake.wake_config()
    assert cfg["idle_sec"] == 45.0
    assert cfg["approval_mode"] == "auto_edit"
