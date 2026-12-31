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

import ctypes
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import collab_blackboard

log = logging.getLogger(__name__)

DEFAULTS = {
    "idle_sec": 180.0,
    "max_runs": 3,
    "timeout_sec": 900.0,
    "max_items": 8,
    "max_concurrent": 2,
    "interval_sec": 30.0,
    "approval_mode": "yolo",
    "bin": "gemini",
}

_ACTIVE_LOCK = threading.Lock()
_LOCK_GUARD = threading.Lock()
_ACTIVE_WORKERS: dict[str, Any] = {}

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
        "max_concurrent": int(_f("max_concurrent", DEFAULTS["max_concurrent"])),
        "interval_sec": _f("interval_sec", DEFAULTS["interval_sec"]),
        "approval_mode": _s("approval_mode", DEFAULTS["approval_mode"]),
        "bin": _s("bin", DEFAULTS["bin"]),
    }


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return kernel32.GetLastError() == 5  # ERROR_ACCESS_DENIED -> process exists
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == STILL_ACTIVE
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _lock_path(session_key: str, base_dir: Path | str | None = None) -> Path:
    sk = collab_blackboard.validate_session_key(session_key)
    return collab_blackboard.resolve_collab_dir(base_dir) / f".wake-{sk}.lock"


def _lock_held(path: Path, now: float, timeout: float) -> bool:
    try:
        if not path.is_file():
            return False
        raw = path.read_text(encoding="utf-8").strip()
        if not raw:
            # Newly created lock file still being written by another process
            return (now - path.stat().st_mtime) < min(5.0, timeout)
        data = json.loads(raw)
        worker_pid = data.get("worker_pid")
        if isinstance(worker_pid, int) and worker_pid > 0 and not _is_pid_alive(worker_pid):
            return False  # worker exited without releasing lock -> stale
        ts = float(data.get("ts") or 0.0)
        if now - ts < timeout:
            return True
        return False  # stale lock -> override
    except Exception as exc:
        log.debug("cie_wake lock read failed (%s): %s", path, exc)
        return False


def _write_lock(path: Path, now: float, *, worker_pid: int | None = None) -> None:
    payload: dict[str, Any] = {"pid": os.getpid(), "ts": now}
    if worker_pid is not None:
        payload["worker_pid"] = int(worker_pid)
    try:
        path.write_text(json.dumps(payload), encoding="utf-8")
    except Exception as exc:
        log.warning("cie_wake lock write failed (%s): %s", path, exc)


def _try_acquire_lock(path: Path, now: float, timeout: float) -> bool:
    """Atomically acquire per-session wake lock, clearing stale locks first."""
    payload = json.dumps({"pid": os.getpid(), "ts": now}).encode("utf-8")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    with _LOCK_GUARD:
        for _attempt in range(2):
            try:
                fd = os.open(str(path), flags)
            except FileExistsError:
                if _lock_held(path, now, timeout):
                    return False
                _release_lock(path)
                continue
            except Exception as exc:
                log.warning("cie_wake lock acquire failed (%s): %s", path, exc)
                return False
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            return True
        return False


def _release_lock(path: Path) -> None:
    try:
        if path.is_file():
            path.unlink()
    except Exception as exc:
        log.warning("cie_wake lock release failed (%s): %s", path, exc)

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
            pid = getattr(proc, "pid", None)
            if pid and hasattr(os, "killpg") and hasattr(os, "getpgid"):
                try:
                    os.killpg(os.getpgid(int(pid)), signal.SIGKILL)
                    return
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            proc.kill()
    except Exception as exc:
        log.warning("cie_wake kill_tree failed (pid=%s): %s", getattr(proc, "pid", None), exc)


def _prune_active_workers() -> int:
    """Remove already-terminated processes from active tracking and return active count."""
    with _ACTIVE_LOCK:
        stale_keys = []
        for sk, proc in _ACTIVE_WORKERS.items():
            poll_fn = getattr(proc, "poll", None)
            if callable(poll_fn):
                try:
                    if poll_fn() is not None:
                        stale_keys.append(sk)
                except Exception:
                    pass
        for sk in stale_keys:
            _ACTIVE_WORKERS.pop(sk, None)
        return len(_ACTIVE_WORKERS)


def _monitor(proc: subprocess.Popen, lock: Path, timeout: float, *, session_key: str = "") -> None:
    pid = getattr(proc, "pid", None)
    try:
        rc = proc.wait(timeout=timeout)
        if isinstance(rc, int) and rc != 0:
            log.warning("cie_wake worker exited non-zero (sid=%s pid=%s rc=%s)", session_key, pid, rc)
    except subprocess.TimeoutExpired:
        log.warning("cie_wake worker timed out after %.1fs; killing tree (sid=%s pid=%s)", timeout, session_key, pid)
        _kill_tree(proc)
        try:
            proc.wait(timeout=30)
        except Exception as exc:
            log.warning("cie_wake worker wait after kill failed (sid=%s pid=%s): %s", session_key, pid, exc)
    except Exception as exc:
        log.warning("cie_wake worker monitor error (sid=%s pid=%s): %s", session_key, pid, exc)
    finally:
        if session_key:
            with _ACTIVE_LOCK:
                if _ACTIVE_WORKERS.get(session_key) is proc:
                    _ACTIVE_WORKERS.pop(session_key, None)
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
    except Exception as exc:
        log.warning("cie_wake board scan failed (%s): %s", cdir, exc)
        return results
    max_concurrent = int(cfg["max_concurrent"])
    for bp in boards:
        try:
            board = collab_blackboard.load_blackboard(bp.stem, base_dir=cdir)
        except Exception as exc:
            log.warning("cie_wake failed loading board %s: %s", bp.stem, exc)
            continue
        ok, reason = should_wake(board, now, cfg)
        if not ok:
            if reason in ("stop_reason", "max_runs", "no_approved") and board.get("cie_build_pending"):
                try:
                    collab_blackboard.update_blackboard(bp.stem, {"cie_build_pending": False}, base_dir=cdir)
                except Exception as exc:
                    log.warning("cie_wake failed clearing pending flag for %s: %s", bp.stem, exc)
            continue
        items = _approved_items(board)[: int(cfg["max_items"])]
        ws = str(board.get("workspace_cwd") or "").strip()
        if not ws or not Path(ws).is_dir():
            results.append({"sid": bp.stem, "spawned": False, "reason": "no_workspace"})
            continue
        if _prune_active_workers() >= max_concurrent:
            results.append({"sid": bp.stem, "spawned": False, "reason": "max_concurrent"})
            continue
        lock = _lock_path(bp.stem, cdir)
        if not _try_acquire_lock(lock, now, float(cfg["timeout_sec"])):
            results.append({"sid": bp.stem, "spawned": False, "reason": "lock_held"})
            continue
        prompt = build_wake_prompt(board, items)
        argv = build_wake_argv(prompt, cfg)
        env = os.environ.copy()
        try:
            proc = popen(argv, ws, env)
        except Exception as exc:
            log.warning("cie_wake spawn failed (sid=%s): %s", bp.stem, exc)
            _release_lock(lock)
            results.append({"sid": bp.stem, "spawned": False, "reason": f"spawn_error:{exc}"})
            continue
        worker_pid = getattr(proc, "pid", None)
        if isinstance(worker_pid, int) and worker_pid > 0:
            _write_lock(lock, now, worker_pid=worker_pid)
        with _ACTIVE_LOCK:
            _ACTIVE_WORKERS[bp.stem] = proc
        try:
            _dispatch(board, items, now, bp.stem, cdir)
            threading.Thread(
                target=_monitor,
                args=(proc, lock, float(cfg["timeout_sec"])),
                kwargs={"session_key": bp.stem},
                name=f"cie-wake-mon-{bp.stem[:12]}",
                daemon=True,
            ).start()
            log.info("cie_wake spawned worker (sid=%s pid=%s items=%d)", bp.stem, worker_pid, len(items))
            results.append({"sid": bp.stem, "spawned": True, "items": len(items), "pid": worker_pid})
        except Exception as exc:
            log.warning("cie_wake post-spawn dispatch/monitor failed; terminating worker (sid=%s pid=%s): %s",
                        bp.stem, worker_pid, exc)
            _kill_tree(proc)
            with _ACTIVE_LOCK:
                if _ACTIVE_WORKERS.get(bp.stem) is proc:
                    _ACTIVE_WORKERS.pop(bp.stem, None)
            _release_lock(lock)
            results.append({"sid": bp.stem, "spawned": False, "reason": f"dispatch_error:{exc}"})
    return results


def wake_watch_loop(stop_event: threading.Event, base_dir: Path | str | None = None,
                    interval: float | None = None, *, popen: Callable | None = None) -> None:
    """Long-running watcher: periodically wake idle CIE trees until ``stop_event`` is set."""
    cfg = wake_config()
    interval = float(interval if interval is not None else cfg["interval_sec"])
    while not stop_event.is_set():
        try:
            scan_and_wake(base_dir, popen=popen)
        except Exception as exc:
            log.warning("cie_wake watcher tick failed: %s", exc, exc_info=True)
        stop_event.wait(interval)
