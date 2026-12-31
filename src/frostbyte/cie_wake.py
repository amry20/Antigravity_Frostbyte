"""FrostByte CIE wake-from-idle supervisor.

When the Continuous Ideation Engine finishes an idea tree, the queued sub-ideas are normally
built by the live agent through the hook pipeline (pre/post-invocation). But if the interactive
IDE is fully IDLE (no turn happening), nothing would kick off that build. This module - run as an
optional daemon thread inside the always-on supervisor - scans the collab boards for a ready tree
(``cie_build_pending``) and, ONLY when the agent is genuinely idle, spawns a single bounded
headless ``gemini`` build worker pointed at the workspace with the queued items written directly
into its prompt (the worker has its own session id and cannot read the CIE board's advisory queue).

Safety guards (this is a concurrent file-writer, so it is deliberately constrained):
- IDLE gate: only spawns when ``last_agent_activity`` (a hook heartbeat) is older than the idle
  threshold, so it never runs at the same time as the live agent editing files.
- SINGLE-INSTANCE lock per session: a fresh lock file blocks a second worker for the same board.
- CAP: at most ``max_runs`` wake workers per tree; then the pending flag is cleared.
- TIMEOUT: a watchdog kills the worker process tree if it overruns.
- One env var (``FROSTBYTE_CIE_WAKE=0``) disables the whole feature.

Everything is fail-open: any error is swallowed so the watcher can never crash the supervisor.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import collab_blackboard

DEFAULTS = {
    "idle_sec": 180.0,
    "max_runs": 3,
    "timeout_sec": 900.0,
    "max_items": 8,
    "interval_sec": 30.0,
    "approval_mode": "yolo",
    "bin": "gemini",
}


def _f(name: str, dflt: float) -> float:
    try:
        return max(1.0, float(os.environ.get("FROSTBYTE_CIE_WAKE_" + name.upper()) or dflt))
    except (TypeError, ValueError):
        return float(dflt)


def _s(name: str, dflt: str) -> str:
    return (os.environ.get("FROSTBYTE_CIE_WAKE_" + name.upper()) or dflt).strip() or dflt


def wake_enabled() -> bool:
    return (os.environ.get("FROSTBYTE_CIE_WAKE") or "1").strip() != "0"


def wake_config() -> dict[str, Any]:
    return {
        "idle_sec": _f("idle_sec", DEFAULTS["idle_sec"]),
        "max_runs": int(_f("max_runs", DEFAULTS["max_runs"])),
        "timeout_sec": _f("timeout_sec", DEFAULTS["timeout_sec"]),
        "max_items": int(_f("max_items", DEFAULTS["max_items"])),
        "interval_sec": _f("interval_sec", DEFAULTS["interval_sec"]),
        "approval_mode": _s("approval_mode", DEFAULTS["approval_mode"]),
        "bin": _s("bin", DEFAULTS["bin"]),
    }


def _lock_path(session_key: str, base_dir: Path | str | None = None) -> Path:
    sk = collab_blackboard.validate_session_key(session_key)
    return collab_blackboard.resolve_collab_dir(base_dir) / f".wake-{sk}.lock"


def _lock_held(path: Path, now: float, timeout: float) -> bool:
    try:
        if not path.is_file():
            return False
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
        ts = float(data.get("ts") or 0.0)
        if now - ts < timeout:
            return True
        return False  # stale lock -> override
    except Exception:
        return False


def _write_lock(path: Path, now: float) -> None:
    try:
        path.write_text(json.dumps({"pid": os.getpid(), "ts": now}), encoding="utf-8")
    except Exception:
        pass


def _release_lock(path: Path) -> None:
    try:
        if path.is_file():
            path.unlink()
    except Exception:
        pass


def _approved_items(board: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        q for q in (board.get("expansion_queue") or [])
        if isinstance(q, dict) and str(q.get("status") or "") == "approved" and str(q.get("title") or "").strip()
    ]


def should_wake(board: dict[str, Any], now: float, cfg: dict[str, Any]) -> tuple[bool, str]:
    """Decide whether this board is eligible for a headless wake worker."""
    if not board.get("cie_build_pending"):
        return False, "not_pending"
    if not _approved_items(board):
        return False, "no_approved"
    if collab_blackboard._expansion_stop_reason(board):
        return False, "stop_reason"
    if int(board.get("wake_runs") or 0) >= int(cfg["max_runs"]):
        return False, "max_runs"
    hb = board.get("last_agent_activity")
    try:
        hb_f = float(hb) if hb else 0.0
    except (TypeError, ValueError):
        hb_f = 0.0
    # A missing/zero heartbeat is treated as idle (agent never ticked); otherwise require the age
    # to exceed the idle threshold so we never race the live agent.
    if hb_f and (now - hb_f) < float(cfg["idle_sec"]):
        return False, "agent_active"
    return True, "eligible"


def build_wake_prompt(board: dict[str, Any], items: list[dict[str, Any]]) -> str:
    goal = str(board.get("goal_summary") or board.get("primary_goal") or "").strip()[:400]
    lines = []
    for it in items:
        files = ", ".join(str(f) for f in (it.get("files") or [])[:3]) or "choose minimal"
        lines.append(f"- \"{str(it.get('title'))[:120]}\": {str(it.get('why') or '').strip()[:200]} (files: {files})")
    return (
        "[FrostByte CIE autonomous build] The Continuous Ideation Engine produced this approved "
        f"idea tree for the goal: {goal or '(see repo)'}.\n"
        "Implement these queued improvements now, one by one, in this working directory. For each: "
        "follow existing code conventions, make the smallest correct change, add/adjust regression "
        "tests, and keep the test suite green. Do not ask for confirmation; proceed autonomously. "
        "Do not touch unrelated files.\n\nIdeas:\n" + "\n".join(lines)
    )[:4000]


def build_wake_argv(prompt: str, cfg: dict[str, Any]) -> list[str]:
    return [cfg["bin"], "-p", prompt, "--approval-mode", cfg["approval_mode"], "-o", "text"]


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
            )
        else:
            proc.kill()
    except Exception:
        pass


def _monitor(proc: subprocess.Popen, lock: Path, timeout: float) -> None:
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            proc.wait(timeout=30)
        except Exception:
            pass
    except Exception:
        pass
    finally:
        _release_lock(lock)


def _dispatch(board: dict[str, Any], items: list[dict[str, Any]], now: float, session_key: str,
              base_dir: Path | str | None) -> None:
    """Move handed items out of the queue (so they are not re-dispatched) and bump run counters."""
    handed = {str(it.get("title") or "").strip().lower() for it in items}
    remaining = [q for q in (board.get("expansion_queue") or [])
                 if isinstance(q, dict) and str(q.get("title") or "").strip().lower() not in handed]
    hist = [h for h in (board.get("expansion_history") or []) if isinstance(h, dict)]
    for it in items:
        hist.append({"title": str(it.get("title") or "")[:120], "why": str(it.get("why") or "")[:240],
                     "files": [str(f) for f in (it.get("files") or [])][:4], "status": "dispatched",
                     "dispatched_at": now})
    patch: dict[str, Any] = {
        "expansion_queue": remaining,
        "expansion_history": hist[-24:],
        "wake_runs": int(board.get("wake_runs") or 0) + 1,
        "last_wake_at": now,
    }
    if not _approved_items({**board, "expansion_queue": remaining}):
        patch["cie_build_pending"] = False
    collab_blackboard.update_blackboard(session_key, patch, base_dir=base_dir)


def _default_popen(argv: list[str], cwd: str, env: dict[str, str]) -> subprocess.Popen:
    kwargs: dict[str, Any] = {"cwd": cwd, "env": env, "stdin": subprocess.DEVNULL,
                              "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(argv, **kwargs)


def scan_and_wake(base_dir: Path | str | None = None, *, now: float | None = None,
                  popen: Callable[[list[str], str, dict[str, str]], Any] | None = None) -> list[dict[str, Any]]:
    """Scan all boards and spawn a bounded headless build worker for each eligible idle tree."""
    if not wake_enabled():
        return []
    cfg = wake_config()
    now = now if now is not None else time.time()
    popen = popen or _default_popen
    cdir = collab_blackboard.resolve_collab_dir(base_dir)
    results: list[dict[str, Any]] = []
    try:
        boards = sorted(p for p in cdir.glob("*.json") if p.is_file())
    except Exception:
        return results
    for bp in boards:
        try:
            board = collab_blackboard.load_blackboard(bp.stem, base_dir=cdir)
        except Exception:
            continue
        ok, reason = should_wake(board, now, cfg)
        if not ok:
            if reason in ("stop_reason", "max_runs", "no_approved") and board.get("cie_build_pending"):
                collab_blackboard.update_blackboard(bp.stem, {"cie_build_pending": False}, base_dir=cdir)
            continue
        items = _approved_items(board)[: int(cfg["max_items"])]
        ws = str(board.get("workspace_cwd") or "").strip()
        if not ws or not Path(ws).is_dir():
            results.append({"sid": bp.stem, "spawned": False, "reason": "no_workspace"})
            continue
        lock = _lock_path(bp.stem, cdir)
        if _lock_held(lock, now, float(cfg["timeout_sec"])):
            results.append({"sid": bp.stem, "spawned": False, "reason": "lock_held"})
            continue
        _write_lock(lock, now)
        prompt = build_wake_prompt(board, items)
        argv = build_wake_argv(prompt, cfg)
        env = os.environ.copy()
        spawned = False
        try:
            proc = popen(argv, ws, env)
            spawned = True
            _dispatch(board, items, now, bp.stem, cdir)
            threading.Thread(
                target=_monitor, args=(proc, lock, float(cfg["timeout_sec"])),
                name=f"cie-wake-mon-{bp.stem[:12]}", daemon=True,
            ).start()
            results.append({"sid": bp.stem, "spawned": True, "items": len(items), "pid": getattr(proc, "pid", None)})
        except Exception as exc:
            _release_lock(lock)
            results.append({"sid": bp.stem, "spawned": False, "reason": f"spawn_error:{exc}"})
    return results


def wake_watch_loop(stop_event: threading.Event, base_dir: Path | str | None = None,
                    interval: float | None = None, *, popen: Callable | None = None) -> None:
    """Long-running watcher: periodically wake idle CIE trees until ``stop_event`` is set."""
    cfg = wake_config()
    interval = float(interval if interval is not None else cfg["interval_sec"])
    while not stop_event.is_set():
        try:
            scan_and_wake(base_dir, popen=popen)
        except Exception:
            pass
        stop_event.wait(interval)
