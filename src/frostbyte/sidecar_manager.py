"""Lifecycle manager for the gemini-web2api sidecar (upstream relay transport).

The sidecar is a mature Go binary that owns the fragile StreamGenerate / TLS /
model-discovery layer. FrostByte keeps its own relay contract and only uses the
sidecar as an HTTP upstream. This module generates its config from FrostByte
state, spawns it directly (bypassing the MITM proxy so gemini.google.com goes
out clean), health-checks it, restarts it if it dies, and stops it on shutdown.

Nothing here is imported unless the sidecar transport is enabled, so the default
CDP/HTTP relay path is unaffected.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

EXE_NAME = "gemini-web2api.exe" if os.name == "nt" else "gemini-web2api"
DEFAULT_PORT = 8081
DEFAULT_MODEL = "gemini-4-hydrogen"
# BL build label; refreshed by the sidecar itself on 400/405, this is only a seed.
DEFAULT_BL = "boq_gemini-web-uiserver_20261216.01_p0"


def enabled() -> bool:
    autostart = (os.environ.get("FROSTBYTE_SIDECAR_AUTOSTART") or "").strip().lower()
    if autostart in ("0", "false", "no", "off"):
        return False
    mode = (os.environ.get("FROSTBYTE_RELAY_TRANSPORT") or "").strip().lower()
    if mode == "sidecar" or autostart in ("1", "true", "yes", "on"):
        return True
    if mode in ("auto", "cdp", "http"):
        return False
    # Unset: default ON in production, OFF under tests (so existing relay/doctor
    # tests keep exercising the legacy path unless they opt in).
    return not os.environ.get("PYTEST_CURRENT_TEST")


def default_sidecar_dir() -> Path:
    env = (os.environ.get("FROSTBYTE_SIDECAR_DIR") or "").strip()
    if env:
        return Path(env)
    # repo root = .../src/frostbyte/supervisor.py -> parents[2] == repo root
    here = Path(__file__).resolve()
    repo_root = here.parents[2]
    return repo_root / "gemini-web2api"


def sidecar_port() -> int:
    try:
        return int(os.environ.get("FROSTBYTE_SIDECAR_PORT") or DEFAULT_PORT)
    except (TypeError, ValueError):
        return DEFAULT_PORT


def build_config(*, port: int, api_key: str, cookie_file: str, default_model: str = DEFAULT_MODEL, bl: str = DEFAULT_BL) -> dict[str, Any]:
    return {
        "port": int(port),
        "host": "127.0.0.1",
        "retry_attempts": 3,
        "retry_delay_sec": 2,
        "request_timeout_sec": 180,
        "gemini_bl": bl,
        "auth_user": "0",
        "xsrf_token": None,
        "default_model": default_model,
        "api_keys": [api_key],
        "cookie_file": cookie_file.replace("\\", "/"),
        "proxy": None,
        "log_requests": True,
        "impersonate": (os.environ.get("FROSTBYTE_SIDECAR_IMPERSONATE") or "").strip(),
        "temporary_chats": False,
        "session_enabled": True,
        "max_context_tokens": 1000000,
        "session_rollover_ratio": 0.85,
        "compress_threshold_ratio": 0.60,
        "keep_recent_messages": 6,
        "session_ttl_sec": 3600,
        "max_sessions": 1024,
    }


def write_config(sidecar_dir: Path, cfg: dict[str, Any]) -> Path:
    sidecar_dir.mkdir(parents=True, exist_ok=True)
    path = sidecar_dir / "config.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def health(port: int, timeout: float = 6.0) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"http://127.0.0.1:{int(port)}/"
    try:
        with opener.open(url, timeout=timeout) as resp:
            return int(resp.status) == 200
    except urllib.error.HTTPError as exc:
        return int(exc.code) < 500
    except Exception:
        return False


def _clean_env() -> dict[str, str]:
    env = os.environ.copy()
    # gemini.google.com must NOT be routed through the local MITM proxy.
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env[k] = ""
    return env


def start_process(*, sidecar_dir: Path | None = None, port: int | None = None, api_key: str | None = None, cookie_file: str | None = None, default_model: str = DEFAULT_MODEL, bl: str = DEFAULT_BL, on_spawn: Callable[[subprocess.Popen], None] | None = None) -> subprocess.Popen[bytes] | None:
    sidecar_dir = Path(sidecar_dir) if sidecar_dir else default_sidecar_dir()
    exe = sidecar_dir / EXE_NAME
    if not exe.is_file():
        raise FileNotFoundError(f"sidecar exe not found: {exe}")
    port = int(port if port is not None else sidecar_port())
    api_key = api_key or secrets.token_urlsafe(24)
    cfg = build_config(port=port, api_key=api_key, cookie_file=cookie_file or "", default_model=default_model, bl=bl)
    cfg_path = write_config(sidecar_dir, cfg)
    log_dir = sidecar_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    out = open(log_dir / "stdout.log", "ab")
    err = open(log_dir / "stderr.log", "ab")
    kwargs: dict[str, Any] = {
        "cwd": str(sidecar_dir),
        "env": _clean_env(),
        "stdin": subprocess.DEVNULL,
        "stdout": out,
        "stderr": err,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    proc = subprocess.Popen([str(exe), "--config", str(cfg_path)], **kwargs)  # noqa: S603
    proc._fb_sidecar_api_key = api_key  # type: ignore[attr-defined]
    proc._fb_sidecar_port = port  # type: ignore[attr-defined]
    if on_spawn is not None:
        # Bind the child to the supervisor's kill-on-close Job Object so it dies
        # with the bat window even if this thread is not joined cleanly.
        try:
            on_spawn(proc)
        except Exception:
            pass
    return proc


def stop_process(proc: subprocess.Popen[bytes] | None, *, grace: float = 4.0) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                proc.kill()
    except Exception:
        pass


def start_sidecar_supervisor(
    *,
    stop_event: threading.Event,
    cookie_file: str,
    on_log: Callable[[str], None] | None = None,
    sidecar_dir: Path | None = None,
    port: int | None = None,
    default_model: str = DEFAULT_MODEL,
    restart_cooldown: float = 5.0,
    on_spawn: Callable[[subprocess.Popen], None] | None = None,
) -> tuple[threading.Thread, dict[str, Any]]:
    """Spawn + monitor the sidecar in a daemon thread; state dict exposes live info.

    Returns (thread, state). `state` keys: proc, port, api_key, ready(bool),
    restarts(int). The thread restarts the sidecar if it dies and stops it when
    `stop_event` is set.
    """
    log = on_log or (lambda m: None)
    port = int(port if port is not None else sidecar_port())
    state: dict[str, Any] = {
        "proc": None,
        "port": port,
        "api_key": "",
        "ready": False,
        "restarts": 0,
        "reload_requested": False,
    }
    with _ACTIVE_SUPERVISORS_LOCK:
        _ACTIVE_SUPERVISORS[port] = {
            "state": state,
            "stop_event": stop_event,
            "reload_timestamps": [],
        }

    def _loop() -> None:
        proc = None
        try:
            proc = start_process(sidecar_dir=sidecar_dir, port=port, cookie_file=cookie_file, default_model=default_model, on_spawn=on_spawn)
        except Exception as exc:
            log(f"[warn] sidecar start failed: {exc}")
            state["proc"] = None
            return
        state["proc"] = proc
        state["api_key"] = getattr(proc, "_fb_sidecar_api_key", "")
        # Wait for readiness.
        for _ in range(20):
            if stop_event.is_set():
                break
            if proc.poll() is not None:
                break
            if health(port):
                state["ready"] = True
                log(f"[ok] sidecar healthy on http://127.0.0.1:{port}")
                break
            stop_event.wait(0.5)
        # Monitor loop: restart on death until stop_event.
        while not stop_event.is_set():
            if proc.poll() is not None:
                state["ready"] = False
                is_reload = bool(state.pop("reload_requested", False))
                log(f"[warn] sidecar exited (code {proc.returncode}); {'reloading' if is_reload else 'restarting'}")
                if not is_reload:
                    stop_event.wait(restart_cooldown)
                if stop_event.is_set():
                    break
                try:
                    proc = start_process(
                        sidecar_dir=sidecar_dir,
                        port=port,
                        api_key=state.get("api_key") or None,
                        cookie_file=cookie_file,
                        default_model=default_model,
                        on_spawn=on_spawn,
                    )
                    state["proc"] = proc
                    state["api_key"] = getattr(proc, "_fb_sidecar_api_key", "")
                    state["restarts"] = int(state["restarts"]) + 1
                except Exception as exc:
                    log(f"[warn] sidecar restart failed: {exc}")
                    stop_event.wait(restart_cooldown * 2)
                    continue
            else:
                stop_event.wait(2.0)
        stop_process(proc)
        state["ready"] = False
        with _ACTIVE_SUPERVISORS_LOCK:
            ent = _ACTIVE_SUPERVISORS.get(port)
            if ent is not None and ent.get("state") is state:
                _ACTIVE_SUPERVISORS.pop(port, None)

    th = threading.Thread(target=_loop, name="fb-sidecar", daemon=True)
    th.start()
    return th, state


_ACTIVE_SUPERVISORS_LOCK = threading.Lock()
_ACTIVE_SUPERVISORS: dict[int, dict[str, Any]] = {}


def reload_sidecar(
    port: int | None = None,
    *,
    timeout: float = 12.0,
    cooldown_sec: float = 60.0,
    max_reloads_per_window: int = 2,
    window_sec: float = 300.0,
) -> dict[str, Any]:
    """Bounded sidecar reload so gemini-web2api re-reads cookie.txt after 401/403 recovery.

    Stops the supervised sidecar process (triggering an immediate supervisor restart)
    subject to cooldown + sliding-window caps so a wedged session cannot cause an
    unbounded restart storm.
    """
    eff_port = int(port if port is not None else sidecar_port())
    now = time.monotonic()
    with _ACTIVE_SUPERVISORS_LOCK:
        ent = _ACTIVE_SUPERVISORS.get(eff_port)
        if not ent:
            return {"reloaded": False, "healthy": False, "reason": "no_active_supervisor"}
        st = ent["state"]
        stop_ev = ent["stop_event"]
        if stop_ev.is_set():
            return {"reloaded": False, "healthy": False, "reason": "supervisor_stopping"}
        recent = [ts for ts in ent.get("reload_timestamps", []) if (now - ts) < max(1.0, float(window_sec))]
        if recent and (now - recent[-1]) < max(0.0, float(cooldown_sec)):
            ent["reload_timestamps"] = recent
            return {"reloaded": False, "healthy": False, "reason": "reload_cooldown"}
        if len(recent) >= max(1, int(max_reloads_per_window)):
            ent["reload_timestamps"] = recent
            return {"reloaded": False, "healthy": False, "reason": "reload_window_cap"}
        recent.append(now)
        ent["reload_timestamps"] = recent
        proc = st.get("proc")
        st["reload_requested"] = True
        st["ready"] = False
    stop_process(proc, grace=3.0)
    deadline = time.monotonic() + max(1.0, float(timeout))
    healthy = False
    while time.monotonic() < deadline and not stop_ev.is_set():
        if st.get("ready") and health(eff_port, timeout=1.5):
            healthy = True
            break
        time.sleep(0.25)
    return {"reloaded": True, "healthy": healthy, "reason": "ok" if healthy else "reload_health_timeout"}
