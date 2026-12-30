"""Auto-enroll workspaces into ``codebase-memory-mcp`` via its official CLI.

Design invariants:
- Non-blocking and fail-open: hooks (SessionStart 5s / PreInvocation 12s) must never hang.
- Explicit canonical workspace only: never index fallback ``Path.cwd()`` or system/home dirs.
- Official CLI: ``codebase-memory-mcp cli --quiet --json index_repository '{"repo_path": ...}'``
  run inside a detached worker with all stdio redirected to DEVNULL (Windows anti-hang).
- Cross-process single-flight state in ``data_dir/cbm_index_state.json`` with ``file_flock``
  and atomic unique-temp replacement.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from . import cbm_bridge
from .collab_blackboard import file_flock

_PROJECT_ROOT_MARKERS = (
    ".git",
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "CMakeLists.txt",
    "Makefile",
    "setup.py",
    "composer.json",
    "Gemfile",
    ".codebase-memory",
)

_WINDOWS_FORBIDDEN_DIRS = frozenset({
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
    "system32",
    "syswow64",
    "appdata",
})

_POSIX_FORBIDDEN_PREFIXES = (
    "/etc",
    "/usr",
    "/var",
    "/bin",
    "/sbin",
    "/opt",
    "/proc",
    "/sys",
    "/dev",
    "/system",
    "/library",
)

DEFAULT_INDEX_TIMEOUT_S = 120.0
DEFAULT_RUNNING_GRACE_S = 30.0
DEFAULT_FAILED_COOLDOWN_S = 300.0
DEFAULT_DONE_RECHECK_S = 15.0


def cbm_auto_index_enabled() -> bool:
    """Return True unless explicitly disabled via ``FROSTBYTE_CBM_AUTO_INDEX=0``."""
    raw = str(os.environ.get("FROSTBYTE_CBM_AUTO_INDEX") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def resolve_cbm_index_data_dir(data_dir: Path | str | None = None) -> Path:
    """Return FrostByte state directory for CBM auto-index state/logs."""
    if data_dir is not None:
        return Path(data_dir).expanduser().resolve()
    env_dir = str(os.environ.get("FROSTBYTE_DATA_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if os.name == "nt":
        local = str(os.environ.get("LOCALAPPDATA") or "").strip()
        if local:
            return (Path(local) / "frostbyte").resolve()
    xdg = str(os.environ.get("XDG_DATA_HOME") or "").strip()
    if xdg:
        return (Path(xdg) / "frostbyte").resolve()
    return (Path.home() / ".local" / "share" / "frostbyte").resolve()


def _workspace_key(root: Path) -> str:
    norm = cbm_bridge._norm_path_key(root)
    return hashlib.sha256(norm.encode("utf-8", errors="replace")).hexdigest()[:16]


def _has_project_marker(root: Path) -> bool:
    for marker in _PROJECT_ROOT_MARKERS:
        try:
            if (root / marker).exists():
                return True
        except OSError:
            continue
    try:
        for entry in root.iterdir():
            name = entry.name.lower()
            if name.endswith((".sln", ".csproj")):
                return True
    except OSError:
        pass
    return False


def is_safe_indexable_workspace(cwd: Path | str | None) -> tuple[bool, str, Path | None]:
    """Validate that *cwd* is a canonical, non-system project root safe to auto-index."""
    if not cwd:
        return False, "empty_cwd", None
    try:
        root = Path(cwd).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return False, "invalid_path", None
    if not root.is_dir():
        return False, "not_a_directory", None
    if root == root.parent:
        return False, "filesystem_root", None

    try:
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        home = None
    if home is not None:
        if root == home or home.is_relative_to(root):
            return False, "home_or_ancestor", None

    try:
        tmp_root = Path(tempfile.gettempdir()).resolve()
        if root == tmp_root:
            return False, "temp_root", None
    except (OSError, RuntimeError):
        pass

    norm = str(root).replace("\\", "/").rstrip("/")
    low = norm.lower()
    parts_low = [p.lower() for p in root.parts if p and p not in ("\\", "/")]

    if os.name == "nt":
        # Allow subdirectories inside the OS temp dir (for pytest tmp_path) when they have a project marker,
        # while blocking Windows system dirs and user AppData outside temp.
        in_temp = False
        try:
            in_temp = root.is_relative_to(Path(tempfile.gettempdir()).resolve())
        except (OSError, RuntimeError, ValueError):
            in_temp = False
        if not in_temp:
            if len(parts_low) >= 2 and parts_low[1] in _WINDOWS_FORBIDDEN_DIRS:
                return False, "system_dir", None
            if any(p in {"appdata", "windows", "programdata"} for p in parts_low[:4]):
                return False, "system_or_appdata", None
    else:
        for pref in _POSIX_FORBIDDEN_PREFIXES:
            if low == pref or low.startswith(pref + "/"):
                return False, "system_dir", None

    if not _has_project_marker(root):
        return False, "no_project_marker", None

    return True, "ok", root


def _read_cbm_from_mcp_config(cfg_path: Path) -> str | None:
    try:
        if not cfg_path.is_file():
            return None
        raw = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
        if not isinstance(raw, dict):
            return None
        servers = raw.get("mcpServers")
        if not isinstance(servers, dict):
            return None
        entry = servers.get("codebase-memory-mcp")
        if not isinstance(entry, dict):
            return None
        cmd = str(entry.get("command") or "").strip()
        if not cmd:
            return None
        p = Path(cmd).expanduser()
        if p.is_file():
            return str(p.resolve())
        return shutil.which(cmd)
    except Exception:
        return None


def discover_cbm_binary() -> str | None:
    """Locate the ``codebase-memory-mcp`` binary without hardcoding user paths."""
    env_bin = str(os.environ.get("FROSTBYTE_CBM_BIN") or "").strip()
    if env_bin:
        p = Path(env_bin).expanduser()
        if p.is_file():
            return str(p.resolve())
        found = shutil.which(env_bin)
        if found:
            return found

    home = Path.home()
    for cfg_path in (
        home / ".gemini" / "config" / "mcp_config.json",
        home / ".claude.json",
    ):
        found = _read_cbm_from_mcp_config(cfg_path)
        if found:
            return found

    which_hit = shutil.which("codebase-memory-mcp")
    if which_hit:
        return which_hit

    if os.name == "nt":
        local_app = str(os.environ.get("LOCALAPPDATA") or "").strip()
        if local_app:
            cand = Path(local_app) / "Programs" / "codebase-memory-mcp" / "codebase-memory-mcp.exe"
            if cand.is_file():
                return str(cand.resolve())
    else:
        cand = home / ".local" / "bin" / "codebase-memory-mcp"
        if cand.is_file():
            return str(cand.resolve())

    return None


def _parse_override_cmd(raw_cmd: str, root: Path) -> list[str]:
    text = str(raw_cmd or "").strip()
    if not text:
        return []
    json_payload = json.dumps({"repo_path": str(root)}, ensure_ascii=False)
    tokens: list[str]
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list) and parsed:
                tokens = [str(x) for x in parsed]
            else:
                tokens = []
        except Exception:
            tokens = []
    else:
        tokens = shlex.split(text, posix=(os.name != "nt"))
    if not tokens:
        return []
    replaced = False
    out: list[str] = []
    for tok in tokens:
        nt = tok
        if "{repo_path}" in nt:
            nt = nt.replace("{repo_path}", str(root))
            replaced = True
        if "{json_args}" in nt:
            nt = nt.replace("{json_args}", json_payload)
            replaced = True
        out.append(nt)
    if not replaced:
        out.extend(["cli", "--quiet", "--json", "index_repository", json_payload])
    return out


def build_index_command(root: Path) -> list[str] | None:
    """Build argv list (never shell-interpolated) for indexing *root*."""
    override = str(os.environ.get("FROSTBYTE_CBM_INDEX_CMD") or "").strip()
    if override:
        cmd = _parse_override_cmd(override, root)
        return cmd or None
    cbm_bin = discover_cbm_binary()
    if not cbm_bin:
        return None
    json_payload = json.dumps({"repo_path": str(root)}, ensure_ascii=False)
    return [cbm_bin, "cli", "--quiet", "--json", "index_repository", json_payload]


def _state_paths(data_dir: Path) -> tuple[Path, Path, Path]:
    return (
        data_dir / "cbm_index_state.json",
        data_dir / ".cbm_index.lock",
        data_dir / "cbm_index_log.jsonl",
    )


def _load_state_unlocked(state_path: Path) -> dict[str, Any]:
    if not state_path.is_file():
        return {"v": 1, "workspaces": {}}
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8", errors="replace"))
        if isinstance(raw, dict) and isinstance(raw.get("workspaces"), dict):
            return raw
    except Exception:
        pass
    return {"v": 1, "workspaces": {}}


def _save_state_atomic_unlocked(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.parent / f".cbm_index_state.{os.getpid()}.{time.time_ns()}.tmp"
    payload = json.dumps(state, ensure_ascii=False, indent=2)
    try:
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, state_path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _append_index_log(log_path: Path, record: dict[str, Any]) -> None:
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def _worker_env() -> dict[str, str]:
    """Return child environment with ``PYTHONPATH`` containing the ``frostbyte`` package parent.

    Ensures detached workers succeed in packaged plugin installs (``plugin/scripts/_pkg``)
    where ``frostbyte`` is not editable-installed in global ``site-packages``.
    """
    env = dict(os.environ)
    pkg_parent = str(Path(__file__).resolve().parent.parent)
    existing = str(env.get("PYTHONPATH") or "").strip()
    parts = [p for p in existing.split(os.pathsep) if p] if existing else []
    if pkg_parent not in parts:
        parts.insert(0, pkg_parent)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def _detached_spawn_kwargs() -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "shell": False,
        "env": _worker_env(),
    }
    if os.name == "nt":
        flags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    return kwargs

def _update_workspace_state(
    data_dir: Path,
    ws_key: str,
    patch: dict[str, Any],
) -> None:
    state_path, lock_path, _ = _state_paths(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    with file_flock(lock_path, timeout_sec=3.0):
        st = _load_state_unlocked(state_path)
        ws_map = st.setdefault("workspaces", {})
        cur = ws_map.get(ws_key) if isinstance(ws_map.get(ws_key), dict) else {}
        cur.update(patch)
        ws_map[ws_key] = cur
        _save_state_atomic_unlocked(state_path, st)


def run_index_worker(
    root: Path | str,
    *,
    data_dir: Path | str | None = None,
    timeout_s: float = DEFAULT_INDEX_TIMEOUT_S,
) -> dict[str, Any]:
    """Execute the actual CBM CLI indexing call and update state/log (called in detached worker)."""
    t0 = time.perf_counter()
    resolved_root = Path(root).expanduser().resolve()
    ddir = resolve_cbm_index_data_dir(data_dir)
    ws_key = _workspace_key(resolved_root)
    _, _, log_path = _state_paths(ddir)

    cmd = build_index_command(resolved_root)
    if not cmd:
        dur_ms = int((time.perf_counter() - t0) * 1000)
        _update_workspace_state(
            ddir,
            ws_key,
            {
                "root": str(resolved_root),
                "status": "failed",
                "updated_at": time.time(),
                "pid": os.getpid(),
                "duration_ms": dur_ms,
                "error": "cbm_not_found",
            },
        )
        rec = {
            "ts": time.time(),
            "workspace": str(resolved_root),
            "ws_key": ws_key,
            "status": "failed",
            "duration_ms": dur_ms,
            "error": "cbm_not_found",
        }
        _append_index_log(log_path, rec)
        return rec

    _update_workspace_state(
        ddir,
        ws_key,
        {
            "root": str(resolved_root),
            "status": "running",
            "started_at": time.time(),
            "updated_at": time.time(),
            "pid": os.getpid(),
            "error": "",
        },
    )

    run_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": max(5.0, float(timeout_s)),
        "shell": False,
        "cwd": str(ddir),
    }
    if os.name == "nt":
        run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    status = "failed"
    err_msg = ""
    rc: int | None = None
    try:
        proc = subprocess.run(cmd, **run_kwargs)
        rc = int(proc.returncode)
        if rc == 0:
            status = "done"
        else:
            err_tail = (proc.stderr or proc.stdout or "").strip()
            err_msg = f"exit={rc}: {err_tail[:240]}" if err_tail else f"exit={rc}"
    except subprocess.TimeoutExpired:
        status = "failed"
        err_msg = f"timeout_after_{int(timeout_s)}s"
    except Exception as exc:
        status = "failed"
        err_msg = f"{type(exc).__name__}: {str(exc)[:200]}"

    dur_ms = int((time.perf_counter() - t0) * 1000)
    _update_workspace_state(
        ddir,
        ws_key,
        {
            "root": str(resolved_root),
            "status": status,
            "updated_at": time.time(),
            "pid": os.getpid(),
            "duration_ms": dur_ms,
            "error": err_msg,
        },
    )
    cbm_bridge.invalidate_cbm_db_cache(resolved_root)
    rec = {
        "ts": time.time(),
        "workspace": str(resolved_root),
        "ws_key": ws_key,
        "status": status,
        "returncode": rc,
        "duration_ms": dur_ms,
        "error": err_msg,
    }
    _append_index_log(log_path, rec)
    return rec


def ensure_workspace_indexed(
    cwd: Path | str | None,
    *,
    explicit: bool = True,
    data_dir: Path | str | None = None,
    timeout_s: float = DEFAULT_INDEX_TIMEOUT_S,
    grace_s: float = DEFAULT_RUNNING_GRACE_S,
    failed_cooldown_s: float = DEFAULT_FAILED_COOLDOWN_S,
) -> dict[str, Any]:
    """Ensure *cwd* is enrolled in ``codebase-memory-mcp`` without blocking the caller.

    Returns a compact status dict (never raises).
    """
    try:
        if not cbm_auto_index_enabled():
            return {"status": "disabled", "reason": "kill_switch"}
        # Never spawn the user's real CBM binary against temp dirs during unrelated pytest runs
        # (even if a test pops PYTEST_CURRENT_TEST) unless the test explicitly opts in via
        # FROSTBYTE_CBM_INDEX_CMD / FROSTBYTE_CBM_BIN / FROSTBYTE_CBM_AUTO_INDEX.
        if (
            (os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules)
            and not os.environ.get("FROSTBYTE_CBM_INDEX_CMD")
            and not os.environ.get("FROSTBYTE_CBM_BIN")
            and "FROSTBYTE_CBM_AUTO_INDEX" not in os.environ
        ):
            return {"status": "skipped", "reason": "pytest_guard"}
        if not explicit:
            return {"status": "skipped", "reason": "implicit_cwd"}

        safe, reason, root = is_safe_indexable_workspace(cwd)
        if not safe or root is None:
            return {"status": "skipped", "reason": reason}

        found = cbm_bridge.find_cbm_db(root)
        if found is not None:
            return {"status": "already_indexed", "db": str(found[0]), "project": found[1]}

        if build_index_command(root) is None:
            return {"status": "unavailable", "reason": "cbm_not_found"}

        ddir = resolve_cbm_index_data_dir(data_dir)
        state_path, lock_path, log_path = _state_paths(ddir)
        ws_key = _workspace_key(root)
        now = time.time()

        ddir.mkdir(parents=True, exist_ok=True)
        with file_flock(lock_path, timeout_sec=1.0):
            st = _load_state_unlocked(state_path)
            ws_map = st.setdefault("workspaces", {})
            cur = ws_map.get(ws_key) if isinstance(ws_map.get(ws_key), dict) else {}
            cur_status = str(cur.get("status") or "")
            started_at = float(cur.get("started_at") or cur.get("updated_at") or 0.0)
            updated_at = float(cur.get("updated_at") or 0.0)

            if cur_status in ("pending", "running") and (now - started_at) < (timeout_s + grace_s):
                return {"status": cur_status, "reason": "already_in_flight", "ws_key": ws_key}

            if cur_status == "failed" and (now - updated_at) < failed_cooldown_s:
                return {"status": "cooldown", "reason": "recent_failure", "ws_key": ws_key}

            if cur_status == "done" and (now - updated_at) < DEFAULT_DONE_RECHECK_S:
                return {"status": "done_recent", "reason": "awaiting_db_visibility", "ws_key": ws_key}

            ws_map[ws_key] = {
                "root": str(root),
                "status": "pending",
                "started_at": now,
                "updated_at": now,
                "pid": 0,
                "error": "",
            }
            _save_state_atomic_unlocked(state_path, st)

        worker_argv = [
            sys.executable,
            "-m",
            "frostbyte.cbm_index",
            "--worker",
            "--root",
            str(root),
            "--data-dir",
            str(ddir),
            "--timeout",
            str(int(max(5.0, float(timeout_s)))),
        ]
        try:
            proc = subprocess.Popen(worker_argv, cwd=str(ddir), **_detached_spawn_kwargs())
        except Exception as exc:
            err_s = f"spawn_failed:{type(exc).__name__}"
            _update_workspace_state(
                ddir,
                ws_key,
                {
                    "root": str(root),
                    "status": "failed",
                    "updated_at": time.time(),
                    "pid": 0,
                    "error": err_s,
                },
            )
            _append_index_log(
                log_path,
                {
                    "ts": time.time(),
                    "workspace": str(root),
                    "ws_key": ws_key,
                    "status": "failed",
                    "duration_ms": 0,
                    "error": err_s,
                },
            )
            return {"status": "failed", "reason": err_s, "ws_key": ws_key}

        _update_workspace_state(
            ddir,
            ws_key,
            {
                "root": str(root),
                "status": "running",
                "started_at": now,
                "updated_at": time.time(),
                "pid": int(proc.pid or 0),
            },
        )
        return {"status": "spawned", "pid": int(proc.pid or 0), "ws_key": ws_key}
    except Exception as exc:
        return {"status": "error", "reason": f"{type(exc).__name__}"}


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="FrostByte CBM auto-index worker")
    parser.add_argument("--worker", action="store_true", help="Run indexing worker")
    parser.add_argument("--root", required=True, help="Canonical workspace root path")
    parser.add_argument("--data-dir", default=None, help="FrostByte data dir for state/log")
    parser.add_argument("--timeout", type=float, default=DEFAULT_INDEX_TIMEOUT_S)
    args = parser.parse_args(argv)
    if args.worker:
        res = run_index_worker(args.root, data_dir=args.data_dir, timeout_s=args.timeout)
        return 0 if res.get("status") == "done" else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
