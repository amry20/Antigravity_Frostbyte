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
    monkeypatch.setenv("FROSTBYTE_CIE_WAKE_MAX_CONCURRENT", "4")
    cfg = cie_wake.wake_config()
    assert cfg["idle_sec"] == 45.0
    assert cfg["approval_mode"] == "auto_edit"
    assert cfg["max_concurrent"] == 4


def test_scan_and_wake_kills_worker_and_releases_lock_on_dispatch_error(monkeypatch, tmp_path: Path) -> None:
    cdir = _seed(tmp_path, "disperr1", ws=tmp_path, hb_age=999)
    killed: list[object] = []

    def _boom(*_a, **_kw):
        raise RuntimeError("blackboard write failed")

    monkeypatch.setattr(cie_wake, "_dispatch", _boom)
    monkeypatch.setattr(cie_wake, "_kill_tree", lambda p: killed.append(p))

    res = cie_wake.scan_and_wake(cdir, popen=lambda *a: FakeProc())
    assert len(res) == 1
    assert res[0]["spawned"] is False
    assert "dispatch_error:blackboard write failed" in res[0]["reason"]
    assert len(killed) == 1
    assert not cie_wake._lock_path("disperr1", cdir).exists()
    assert "disperr1" not in cie_wake._ACTIVE_WORKERS


def test_scan_and_wake_overrides_stale_lock_when_worker_pid_dead(monkeypatch, tmp_path: Path) -> None:
    cdir = _seed(tmp_path, "deadpid1", ws=tmp_path, hb_age=999)
    lk = cie_wake._lock_path("deadpid1", cdir)
    lk.write_text('{"pid": 1, "worker_pid": 999999, "ts": %s}' % time.time(), encoding="utf-8")

    monkeypatch.setattr(cie_wake, "_is_pid_alive", lambda _pid: False)
    res = cie_wake.scan_and_wake(cdir, popen=lambda *a: FakeProc())
    assert res and res[0]["spawned"] is True


def test_scan_and_wake_respects_live_worker_pid_lock(monkeypatch, tmp_path: Path) -> None:
    cdir = _seed(tmp_path, "livepid1", ws=tmp_path, hb_age=999)
    lk = cie_wake._lock_path("livepid1", cdir)
    lk.write_text('{"pid": 1, "worker_pid": 12345, "ts": %s}' % time.time(), encoding="utf-8")

    monkeypatch.setattr(cie_wake, "_is_pid_alive", lambda _pid: True)
    res = cie_wake.scan_and_wake(cdir, popen=lambda *a: FakeProc())
    assert res and res[0]["spawned"] is False and res[0]["reason"] == "lock_held"


def test_scan_and_wake_enforces_global_max_concurrent(monkeypatch, tmp_path: Path) -> None:
    import threading

    monkeypatch.setenv("FROSTBYTE_CIE_WAKE_MAX_CONCURRENT", "1")
    cdir = _seed(tmp_path, "conc1", ws=tmp_path, hb_age=999)
    _seed(tmp_path, "conc2", ws=tmp_path, hb_age=999)

    release = threading.Event()

    class BlockingProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def poll(self) -> int | None:
            return 0 if release.is_set() else None

        def wait(self, timeout: float | None = None) -> int:
            release.wait(timeout=timeout or 5.0)
            return 0

    pids = iter([5001, 5002])
    try:
        res = cie_wake.scan_and_wake(cdir, popen=lambda *a: BlockingProc(next(pids)))
        by_sid = {r["sid"]: r for r in res}
        assert by_sid["conc1"]["spawned"] is True
        assert by_sid["conc2"]["spawned"] is False
        assert by_sid["conc2"]["reason"] == "max_concurrent"
    finally:
        release.set()

    # Wait briefly for monitor thread to clean up active worker & lock
    deadline = time.time() + 2.0
    while "conc1" in cie_wake._ACTIVE_WORKERS and time.time() < deadline:
        time.sleep(0.02)

    res2 = cie_wake.scan_and_wake(cdir, popen=lambda *a: FakeProc())
    assert res2 and res2[0]["sid"] == "conc2" and res2[0]["spawned"] is True


def test_scan_and_wake_atomic_lock_prevents_concurrent_double_spawn(tmp_path: Path) -> None:
    import os
    import threading

    cdir = _seed(tmp_path, "race1", ws=tmp_path, hb_age=999)
    barrier = threading.Barrier(2)
    release = threading.Event()
    spawn_count = 0
    count_lock = threading.Lock()

    class SlowProc:
        pid = os.getpid()

        def poll(self) -> int | None:
            return 0 if release.is_set() else None

        def wait(self, timeout: float | None = None) -> int:
            release.wait(timeout=timeout or 5.0)
            return 0

    def _popen(*_a):
        nonlocal spawn_count
        with count_lock:
            spawn_count += 1
        return SlowProc()

    outputs: list[list[dict]] = []

    def _worker():
        barrier.wait(timeout=3.0)
        outputs.append(cie_wake.scan_and_wake(cdir, popen=_popen))

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    try:
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        assert spawn_count == 1
        flat = [item for sub in outputs for item in sub]
        assert sum(1 for r in flat if r.get("spawned") is True) == 1
    finally:
        release.set()
        deadline = time.time() + 2.0
        while "race1" in cie_wake._ACTIVE_WORKERS and time.time() < deadline:
            time.sleep(0.02)


def test_monitor_logs_nonzero_exit_and_releases_lock(caplog, tmp_path: Path) -> None:
    import logging

    class FailingProc:
        pid = 7001

        def wait(self, timeout: float | None = None) -> int:  # noqa: ARG002
            return 2

    lk = tmp_path / ".wake-fail1.lock"
    lk.write_text('{"pid": 1, "worker_pid": 7001, "ts": 1}', encoding="utf-8")
    proc = FailingProc()
    cie_wake._ACTIVE_WORKERS["fail1"] = proc
    with caplog.at_level(logging.WARNING, logger="frostbyte.cie_wake"):
        cie_wake._monitor(proc, lk, timeout=5.0, session_key="fail1")  # type: ignore[arg-type]
    assert not lk.exists()
    assert "fail1" not in cie_wake._ACTIVE_WORKERS
    assert any("exited non-zero" in rec.message for rec in caplog.records)


def test_wake_watch_loop_logs_exception_and_stays_alive(monkeypatch, caplog) -> None:
    import logging
    import threading

    stop = threading.Event()
    calls = 0

    def _flaky_scan(*_a, **_kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient scan boom")
        stop.set()
        return []

    monkeypatch.setattr(cie_wake, "scan_and_wake", _flaky_scan)
    with caplog.at_level(logging.WARNING, logger="frostbyte.cie_wake"):
        cie_wake.wake_watch_loop(stop, interval=0.01)
    assert calls >= 2
    assert any("watcher tick failed" in rec.message for rec in caplog.records)
