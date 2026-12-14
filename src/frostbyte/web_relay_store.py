"""Thread- and process-safe persistence store for FrostByte Gemini Web Relay.

Isolated from the MITM proxy/summarizer pipeline. Stores sanitized cookies,
session metadata, named relay conversation coordinates, and async task state
under ``<data_dir>/web_relay`` (or ``FROSTBYTE_WEB_RELAY_DIR``).
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .state_store import resolve_data_dir

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

TASK_ID_RE = re.compile(r"^task_[0-9a-f]{8,32}$")
RELAY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
DEFAULT_TASK_TTL_SECONDS = 86_400

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.RLock] = {}
_LOCK_DEPTH_LOCAL = threading.local()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_web_relay_dir(base_dir: Path | str | None = None) -> Path:
    """Resolve the Web Relay persistence directory."""
    if base_dir is not None:
        root = Path(base_dir).expanduser().resolve()
    else:
        override = (os.environ.get("FROSTBYTE_WEB_RELAY_DIR") or "").strip()
        if override:
            root = Path(override).expanduser().resolve()
        else:
            root = (resolve_data_dir() / "web_relay").resolve()
    root.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        try:
            os.chmod(root, 0o700)
        except OSError:
            pass
    return root


def cookie_file_path(base_dir: Path | str | None = None) -> Path:
    return resolve_web_relay_dir(base_dir) / "cookie.txt"


def state_file_path(base_dir: Path | str | None = None) -> Path:
    return resolve_web_relay_dir(base_dir) / "session_state.json"


def relays_dir_path(base_dir: Path | str | None = None) -> Path:
    d = resolve_web_relay_dir(base_dir) / "relays"
    d.mkdir(parents=True, exist_ok=True)
    return d


def tasks_dir_path(base_dir: Path | str | None = None) -> Path:
    d = resolve_web_relay_dir(base_dir) / "tasks"
    d.mkdir(parents=True, exist_ok=True)
    return d


def validate_task_id(task_id: str) -> str:
    tid = str(task_id or "").strip()
    if not TASK_ID_RE.fullmatch(tid):
        raise ValueError(f"Invalid task_id: {task_id!r}")
    return tid


def validate_relay_id(relay_id: str) -> str:
    rid = str(relay_id or "").strip()
    if not RELAY_ID_RE.fullmatch(rid) or ".." in rid:
        raise ValueError(f"Invalid relay_id: {relay_id!r}")
    return rid


def _get_thread_lock(lock_path: Path) -> threading.RLock:
    resolved = lock_path.resolve()
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[resolved] = lock
        return lock


def _lock_fd(fd: int) -> None:
    if sys.platform != "win32":
        fcntl.flock(fd, fcntl.LOCK_EX)
        return
    deadline = time.monotonic() + 15.0
    delay = 0.01
    last_err: OSError | None = None
    while True:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            last_err = exc
            if time.monotonic() >= deadline:
                break
            time.sleep(delay)
            delay = min(0.15, delay * 1.5)
    if last_err is not None:
        raise last_err


def _unlock_fd(fd: int) -> None:
    if sys.platform != "win32":
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except OSError:
        pass


@contextmanager
def file_flock(lock_path: Path) -> Iterator[None]:
    """Reentrant intra-process RLock + cross-process exclusive file lock."""
    resolved = lock_path.resolve()
    tlock = _get_thread_lock(resolved)
    depths: dict[Path, int] | None = getattr(_LOCK_DEPTH_LOCAL, "depths", None)
    if depths is None:
        depths = {}
        _LOCK_DEPTH_LOCAL.depths = depths

    with tlock:
        depth = depths.get(resolved, 0)
        fd: int | None = None
        if depth == 0:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(resolved), os.O_CREAT | os.O_RDWR, 0o600)
            if sys.platform != "win32":
                try:
                    os.chmod(resolved, 0o600)
                except OSError:
                    pass
            _lock_fd(fd)
        depths[resolved] = depth + 1
        try:
            yield
        finally:
            new_depth = depths.get(resolved, 1) - 1
            if new_depth <= 0:
                depths.pop(resolved, None)
            else:
                depths[resolved] = new_depth
            if fd is not None:
                try:
                    _unlock_fd(fd)
                finally:
                    os.close(fd)


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
    tmp_path = path.parent / tmp_name
    try:
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        if sys.platform != "win32":
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
        os.replace(tmp_path, path)
        if sys.platform != "win32":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _read_json_unlocked(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}


def _write_json_unlocked(path: Path, data: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def load_cookie(base_dir: Path | str | None = None) -> str:
    env_cookie = (os.environ.get("FROSTBYTE_GEMINI_COOKIE") or "").strip()
    if env_cookie and base_dir is None:
        return env_cookie
    cpath = cookie_file_path(base_dir)
    if not cpath.is_file():
        return ""
    try:
        return cpath.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def save_cookie(cookie_str: str, base_dir: Path | str | None = None) -> Path:
    cpath = cookie_file_path(base_dir)
    lock_path = cpath.parent / ".cookie.lock"
    with file_flock(lock_path):
        _atomic_write_text(cpath, cookie_str.strip() + "\n")
    return cpath


def clear_cookie(base_dir: Path | str | None = None) -> None:
    cpath = cookie_file_path(base_dir)
    lock_path = cpath.parent / ".cookie.lock"
    with file_flock(lock_path):
        try:
            cpath.unlink(missing_ok=True)
        except OSError:
            pass


def load_state(base_dir: Path | str | None = None) -> dict[str, Any]:
    spath = state_file_path(base_dir)
    lock_path = spath.parent / ".session_state.lock"
    with file_flock(lock_path):
        return _read_json_unlocked(spath)


def save_state(state: dict[str, Any], base_dir: Path | str | None = None) -> Path:
    spath = state_file_path(base_dir)
    lock_path = spath.parent / ".session_state.lock"
    with file_flock(lock_path):
        _write_json_unlocked(spath, dict(state))
    return spath


def update_state(updates: dict[str, Any], base_dir: Path | str | None = None) -> dict[str, Any]:
    spath = state_file_path(base_dir)
    lock_path = spath.parent / ".session_state.lock"
    with file_flock(lock_path):
        cur = _read_json_unlocked(spath)
        cur.update(updates)
        _write_json_unlocked(spath, cur)
        return cur


def _relay_paths(relay_id: str, base_dir: Path | str | None = None) -> tuple[Path, Path]:
    rid = validate_relay_id(relay_id)
    rdir = relays_dir_path(base_dir)
    return rdir / f"{rid}.json", rdir / f".{rid}.lock"


def load_relay(relay_id: str, base_dir: Path | str | None = None) -> dict[str, Any]:
    rpath, lpath = _relay_paths(relay_id, base_dir)
    with file_flock(lpath):
        return _read_json_unlocked(rpath)


def save_relay(relay_id: str, data: dict[str, Any], base_dir: Path | str | None = None) -> dict[str, Any]:
    rid = validate_relay_id(relay_id)
    rpath, lpath = _relay_paths(rid, base_dir)
    with file_flock(lpath):
        cur = _read_json_unlocked(rpath)
        merged = {**cur, **data, "relay_id": rid, "updated_at": _utc_now_iso()}
        merged.setdefault("created_at", _utc_now_iso())
        _write_json_unlocked(rpath, merged)
        return merged


def list_relays(base_dir: Path | str | None = None) -> list[dict[str, Any]]:
    rdir = relays_dir_path(base_dir)
    out: list[dict[str, Any]] = []
    for p in sorted(rdir.glob("*.json")):
        if p.name.startswith("."):
            continue
        data = _read_json_unlocked(p)
        if data:
            out.append(data)
    return out


def new_task_id() -> str:
    return f"task_{uuid.uuid4().hex[:12]}"


def _task_paths(task_id: str, base_dir: Path | str | None = None) -> tuple[Path, Path]:
    tid = validate_task_id(task_id)
    tdir = tasks_dir_path(base_dir)
    return tdir / f"{tid}.json", tdir / f".{tid}.lock"


def create_task(
    *,
    prompt: str,
    model: str | None = None,
    effort: str | None = None,
    relay_id: str = "",
    conversation_id: str = "",
    parent_request_id: str = "",
    parent_response_id: str = "",
    task_id: str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    tid = validate_task_id(task_id) if task_id else new_task_id()
    tpath, lpath = _task_paths(tid, base_dir)
    now = _utc_now_iso()
    record: dict[str, Any] = {
        "task_id": tid,
        "status": "running",
        "created_at": now,
        "updated_at": now,
        "prompt": prompt,
        "model": model or "",
        "effort": effort or "",
        "relay_id": relay_id,
        "conversation_id": conversation_id,
        "parent_request_id": parent_request_id,
        "parent_response_id": parent_response_id,
        "request_id": "",
        "response_id": "",
        "model_display": "",
        "phases": [],
        "thoughts": [],
        "status_updates": [],
        "text": "",
        "display_text": "",
        "interactive_prompts": [],
        "errors": [],
        "timed_out": False,
        "cancelled": False,
        "elapsed": 0.0,
    }
    with file_flock(lpath):
        _write_json_unlocked(tpath, record)
    return record


def load_task(task_id: str, base_dir: Path | str | None = None) -> dict[str, Any] | None:
    tpath, lpath = _task_paths(task_id, base_dir)
    with file_flock(lpath):
        data = _read_json_unlocked(tpath)
        return data or None


def update_task(
    task_id: str,
    updates: dict[str, Any],
    base_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    tpath, lpath = _task_paths(task_id, base_dir)
    with file_flock(lpath):
        cur = _read_json_unlocked(tpath)
        if not cur:
            return None
        cur.update(updates)
        cur["updated_at"] = _utc_now_iso()
        _write_json_unlocked(tpath, cur)
        return cur


def list_tasks(limit: int = 20, base_dir: Path | str | None = None) -> list[dict[str, Any]]:
    tdir = tasks_dir_path(base_dir)
    files = sorted(
        (p for p in tdir.glob("task_*.json") if TASK_ID_RE.fullmatch(p.stem)),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    out: list[dict[str, Any]] = []
    for p in files[: max(1, int(limit))]:
        data = _read_json_unlocked(p)
        if data:
            out.append(data)
    return out


def cleanup_stale_tasks(
    ttl_seconds: int = DEFAULT_TASK_TTL_SECONDS,
    base_dir: Path | str | None = None,
) -> int:
    tdir = tasks_dir_path(base_dir)
    now = time.time()
    removed = 0
    for p in list(tdir.glob("task_*.json")):
        tid = p.stem
        if not TASK_ID_RE.fullmatch(tid):
            continue
        try:
            st = p.stat()
            if (now - st.st_mtime) < ttl_seconds:
                continue
            tpath, lpath = _task_paths(tid, base_dir)
            with file_flock(lpath):
                data = _read_json_unlocked(tpath)
                if data and data.get("status") == "running":
                    continue
                tpath.unlink(missing_ok=True)
                removed += 1
            lpath.unlink(missing_ok=True)
        except OSError:
            continue
    return removed


def auto_route_log_path(base_dir: Path | str | None = None) -> Path:
    return resolve_web_relay_dir(base_dir) / "auto_route.jsonl"


def append_auto_route_log(
    entry: dict[str, Any],
    *,
    base_dir: Path | str | None = None,
    max_entries: int = 500,
) -> None:
    lpath = auto_route_log_path(base_dir)
    lock_path = lpath.with_name(".auto_route.lock")
    record = {
        "ts": str(entry.get("ts") or _utc_now_iso()),
        "conversation_id": str(entry.get("conversation_id") or "")[:64],
        "invocation_num": int(entry.get("invocation_num", 0) or 0),
        "route": str(entry.get("route") or "")[:32],
        "reason": str(entry.get("reason") or "")[:64],
        "model": str(entry.get("model") or "")[:48],
        "injected": bool(entry.get("injected", False)),
        "prompt_preview": " ".join(str(entry.get("prompt_preview") or "").split())[:160],
    }
    for opt_str, max_len in (
        ("router_source", 32),
        ("router_model", 48),
        ("helper_error", 32),
        ("web_model", 48),
        ("task_id", 32),
        ("outcome", 32),
        ("relay_id", 64),
    ):
        if entry.get(opt_str):
            record[opt_str] = str(entry[opt_str])[:max_len]
    if entry.get("router_ms") is not None:
        try:
            record["router_ms"] = max(0, int(entry["router_ms"]))
        except (TypeError, ValueError):
            pass
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    with file_flock(lock_path):
        lpath.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        if lpath.is_file():
            try:
                lines = [ln for ln in lpath.read_text(encoding="utf-8-sig", errors="replace").splitlines() if ln.strip()]
            except OSError:
                lines = []
        lines.append(line)
        cap = max(10, int(max_entries))
        if len(lines) > cap:
            lines = lines[-cap:]
        payload = "\n".join(lines) + "\n"
        tmp = lpath.with_name(f".{lpath.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp, lpath)


def list_auto_route_logs(limit: int = 30, base_dir: Path | str | None = None) -> list[dict[str, Any]]:
    lpath = auto_route_log_path(base_dir)
    if not lpath.is_file():
        return []
    lock_path = lpath.with_name(".auto_route.lock")
    with file_flock(lock_path):
        try:
            raw_lines = lpath.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        except OSError:
            return []
    out: list[dict[str, Any]] = []
    lim = max(1, int(limit))
    for ln in reversed(raw_lines):
        s = ln.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
            if len(out) >= lim:
                break
    return out


def clear_auto_route_logs(base_dir: Path | str | None = None) -> None:
    lpath = auto_route_log_path(base_dir)
    lock_path = lpath.with_name(".auto_route.lock")
    with file_flock(lock_path):
        lpath.unlink(missing_ok=True)
