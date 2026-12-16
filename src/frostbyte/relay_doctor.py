"""Read-only diagnostics for the FrostByte Web Relay subsystem."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time
from typing import Any

from .config import resolve_data_dir
from .web_relay_cdp import find_cdp_browser, probe_cdp_endpoint
from .web_relay_client import check_cookie_health, cookie_to_dict
from .web_relay_store import (
    DEFAULT_ACCOUNT_ID,
    DEFAULT_ORPHAN_TASK_AGE_SECONDS,
    TASK_ID_RE,
    _has_live_task_thread,
)

if sys.platform != "win32":
    import fcntl
else:
    import msvcrt

SEVERITY_RANK = {"ok": 0, "warning": 1, "critical": 2}
EXIT_CODE_BY_SEVERITY = {"ok": 0, "warning": 1, "critical": 2}

DEFAULT_COOKIE_STALE_HOURS = 24.0
DEFAULT_STALE_LOCK_SECONDS = 180.0
DEFAULT_CDP_PORT = 9222


def _worst_severity(*severities: str) -> str:
    best = "ok"
    best_rank = 0
    for sev in severities:
        rank = SEVERITY_RANK.get(sev, 0)
        if rank > best_rank:
            best = sev
            best_rank = rank
    return best


def _resolve_relay_dir_readonly(
    base_dir: Path | str | None = None,
    *,
    data_dir: Path | None = None,
) -> Path:
    if base_dir is not None:
        return Path(base_dir).expanduser().resolve()
    override = (os.environ.get("FROSTBYTE_WEB_RELAY_DIR") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if data_dir is not None:
        return (Path(data_dir).expanduser() / "web_relay").resolve()
    return (resolve_data_dir() / "web_relay").resolve()


def _read_json_safe(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, None
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return None, f"read_error: {exc}"
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, f"corrupt_json: {exc.msg} (line {exc.lineno})"
    if not isinstance(parsed, dict):
        return None, f"invalid_schema: expected JSON object, got {type(parsed).__name__}"
    return parsed, None


def _parse_iso_epoch(raw: str) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _format_age(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    sec = max(0.0, float(seconds))
    if sec < 60:
        return f"{int(round(sec))}s"
    if sec < 3600:
        return f"{sec / 60.0:.1f}m"
    if sec < 86400:
        return f"{sec / 3600.0:.1f}h"
    return f"{sec / 86400.0:.1f}d"


def _check_account_and_cookie(
    relay_dir: Path,
    *,
    explicit_base_dir: bool,
    cookie_stale_seconds: float,
    now: float,
) -> tuple[dict[str, Any], dict[str, Any]]:
    env_cookie = "" if explicit_base_dir else (os.environ.get("FROSTBYTE_GEMINI_COOKIE") or "").strip()
    meta_path = relay_dir / "accounts_meta.json"
    meta, meta_err = _read_json_safe(meta_path)

    if meta_err:
        acct_check = {
            "name": "account",
            "severity": "critical",
            "summary": f"Corrupt accounts_meta.json ({meta_err})",
            "action": "Inspect or remove accounts_meta.json and re-login with 'frostbyte web-login'.",
            "details": {"meta_path": str(meta_path), "error": meta_err},
        }
        cookie_check = {
            "name": "cookie",
            "severity": "critical",
            "summary": "Cannot verify active account cookie due to corrupt accounts_meta.json",
            "action": "Fix accounts_meta.json or run 'frostbyte web-login'.",
            "details": {"freshness": "unknown", "has_cookie": bool(env_cookie)},
        }
        return acct_check, cookie_check

    accounts_map = meta.get("accounts") if isinstance(meta, dict) and isinstance(meta.get("accounts"), dict) else {}
    active_id = str(meta.get("active_account_id") or "").strip() if isinstance(meta, dict) else ""
    if not active_id and (accounts_map or (relay_dir / "accounts" / DEFAULT_ACCOUNT_ID).is_dir() or (relay_dir / "cookie.txt").is_file()):
        active_id = DEFAULT_ACCOUNT_ID

    if not active_id and not env_cookie:
        acct_check = {
            "name": "account",
            "severity": "critical",
            "summary": "No Web Relay account configured",
            "action": "Run 'frostbyte web-login' or sign in via the Web UI.",
            "details": {"active_account_id": "", "accounts_count": 0, "relay_dir_exists": relay_dir.is_dir()},
        }
        cookie_check = {
            "name": "cookie",
            "severity": "critical",
            "summary": "No cookie available (no active account)",
            "action": "Run 'frostbyte web-login' to capture fresh cookies.",
            "details": {"freshness": "missing", "has_cookie": False, "age_seconds": None},
        }
        return acct_check, cookie_check

    eff_id = active_id or DEFAULT_ACCOUNT_ID
    acct_dir = relay_dir / "accounts" / eff_id
    state_path = acct_dir / "state.json"
    if not state_path.is_file() and (relay_dir / "session_state.json").is_file():
        state_path = relay_dir / "session_state.json"

    state, state_err = _read_json_safe(state_path)
    if state_err:
        acct_check = {
            "name": "account",
            "severity": "critical",
            "summary": f"Active account '{eff_id}' has corrupt state.json ({state_err})",
            "action": f"Inspect or remove {state_path} and re-login with 'frostbyte web-login'.",
            "details": {"active_account_id": eff_id, "state_path": str(state_path), "error": state_err},
        }
        state_dict: dict[str, Any] = {}
    else:
        state_dict = state or {}
        rec = accounts_map.get(eff_id) if isinstance(accounts_map.get(eff_id), dict) else {}
        email = str(state_dict.get("account_email") or rec.get("label") or eff_id)
        logged_in = bool(state_dict.get("logged_in"))
        last_err = str(state_dict.get("last_error") or "").strip()
        if not logged_in and not env_cookie:
            acct_check = {
                "name": "account",
                "severity": "warning",
                "summary": f"Active account '{eff_id}' ({email}) is marked logged_in=false",
                "action": "Verify session or run 'frostbyte web-login'.",
                "details": {
                    "active_account_id": eff_id,
                    "account_email": email,
                    "logged_in": False,
                    "accounts_count": len(accounts_map),
                    "last_error": last_err,
                },
            }
        elif last_err:
            acct_check = {
                "name": "account",
                "severity": "warning",
                "summary": f"Active account '{eff_id}' ({email}) has last_error: {last_err[:80]}",
                "action": "Check Web Relay session or refresh login with 'frostbyte web-login'.",
                "details": {
                    "active_account_id": eff_id,
                    "account_email": email,
                    "logged_in": logged_in,
                    "accounts_count": len(accounts_map),
                    "last_error": last_err,
                },
            }
        else:
            acct_check = {
                "name": "account",
                "severity": "ok",
                "summary": f"Active account '{eff_id}' ({email}), logged_in={logged_in}",
                "action": "",
                "details": {
                    "active_account_id": eff_id,
                    "account_email": email,
                    "logged_in": logged_in,
                    "accounts_count": len(accounts_map),
                    "last_error": "",
                },
            }

    cookie_path = acct_dir / "cookie.txt"
    if not cookie_path.is_file() and (relay_dir / "cookie.txt").is_file():
        cookie_path = relay_dir / "cookie.txt"

    file_cookie = ""
    cookie_mtime: float | None = None
    if cookie_path.is_file():
        try:
            file_cookie = cookie_path.read_text(encoding="utf-8", errors="replace").strip()
            cookie_mtime = cookie_path.stat().st_mtime
        except OSError:
            file_cookie = ""

    cookie_val = env_cookie or file_cookie
    cookie_source = "env:FROSTBYTE_GEMINI_COOKIE" if env_cookie else (str(cookie_path) if file_cookie else "none")
    uses_since_refresh = int(state_dict.get("wr_uses_since_cdp_refresh") or 0) if state_dict else 0

    if not cookie_val:
        cookie_check = {
            "name": "cookie",
            "severity": "critical",
            "summary": f"Missing or empty cookie for active account '{eff_id}'",
            "action": "Run 'frostbyte web-login' to capture fresh cookies.",
            "details": {
                "freshness": "missing",
                "has_cookie": False,
                "source": cookie_source,
                "age_seconds": None,
                "uses_since_cdp_refresh": uses_since_refresh,
            },
        }
        return acct_check, cookie_check

    cookie_health = check_cookie_health(cookie_to_dict(cookie_val))
    if not cookie_health.get("has_session_cookie"):
        cookie_check = {
            "name": "cookie",
            "severity": "critical",
            "summary": f"Cookie for '{eff_id}' lacks valid Google session keys (__Secure-1PSID / __Secure-3PSID)",
            "action": "Run 'frostbyte web-login' to capture valid Google session cookies.",
            "details": {
                "freshness": "invalid",
                "has_cookie": True,
                "source": cookie_source,
                "age_seconds": None,
                "uses_since_cdp_refresh": uses_since_refresh,
                "cookie_health": cookie_health,
            },
        }
        return acct_check, cookie_check

    age_sec: float | None = None
    if not env_cookie:
        ref_ts = state_dict.get("last_cdp_refresh_at")
        if isinstance(ref_ts, (int, float)) and float(ref_ts) > 0:
            age_sec = max(0.0, now - float(ref_ts))
        else:
            synced_ts = _parse_iso_epoch(str(state_dict.get("synced_at") or ""))
            if synced_ts is not None:
                age_sec = max(0.0, now - synced_ts)
            elif cookie_mtime is not None:
                age_sec = max(0.0, now - cookie_mtime)

    if env_cookie:
        cookie_check = {
            "name": "cookie",
            "severity": "ok",
            "summary": "Cookie present via FROSTBYTE_GEMINI_COOKIE env override",
            "action": "",
            "details": {
                "freshness": "env_override",
                "has_cookie": True,
                "source": cookie_source,
                "age_seconds": None,
                "uses_since_cdp_refresh": uses_since_refresh,
            },
        }
    elif age_sec is not None and age_sec >= cookie_stale_seconds:
        cookie_check = {
            "name": "cookie",
            "severity": "warning",
            "summary": f"Cookie is stale ({_format_age(age_sec)} old, threshold {_format_age(cookie_stale_seconds)})",
            "action": "Refresh session with 'frostbyte web-login' or enable '--auto-cdp-login'.",
            "details": {
                "freshness": "stale",
                "has_cookie": True,
                "source": cookie_source,
                "age_seconds": round(age_sec, 1),
                "uses_since_cdp_refresh": uses_since_refresh,
            },
        }
    elif not cookie_health.get("core_ok"):
        missing = ", ".join(cookie_health.get("missing_core") or [])
        cookie_check = {
            "name": "cookie",
            "severity": "warning",
            "summary": f"Cookie for '{eff_id}' is missing core keys ({missing})",
            "action": "Refresh session with 'frostbyte web-login' if requests fail.",
            "details": {
                "freshness": "incomplete",
                "has_cookie": True,
                "source": cookie_source,
                "age_seconds": round(age_sec, 1) if age_sec is not None else None,
                "uses_since_cdp_refresh": uses_since_refresh,
                "cookie_health": cookie_health,
            },
        }
    else:
        age_label = _format_age(age_sec) if age_sec is not None else "unknown age"
        cookie_check = {
            "name": "cookie",
            "severity": "ok",
            "summary": f"Cookie present and fresh ({age_label} old, {uses_since_refresh} uses since refresh)",
            "action": "",
            "details": {
                "freshness": "fresh",
                "has_cookie": True,
                "source": cookie_source,
                "age_seconds": round(age_sec, 1) if age_sec is not None else None,
                "uses_since_cdp_refresh": uses_since_refresh,
                "cookie_health": cookie_health,
            },
        }

    return acct_check, cookie_check


def _check_cdp(*, cdp_port: int | None, timeout_sec: float) -> dict[str, Any]:
    port = cdp_port
    if port is None:
        raw_env = (os.environ.get("FROSTBYTE_CDP_PORT") or "").strip()
        if raw_env:
            try:
                port = int(raw_env)
            except ValueError:
                port = DEFAULT_CDP_PORT
        else:
            # Prefer the relay's ACTUAL live port (launcher uses ephemeral ports);
            # 9222 is only a fallback probe target.
            try:
                from . import web_relay_cdp

                port = int(web_relay_cdp.get_active_cdp_port() or DEFAULT_CDP_PORT)
            except Exception:
                port = DEFAULT_CDP_PORT

    probe = probe_cdp_endpoint(port=port, timeout_sec=timeout_sec)
    browser_bin = find_cdp_browser()
    browser_installed = f"{browser_bin[0]} ({browser_bin[1]})" if browser_bin else ""
    probe["browser_installed"] = browser_installed

    if probe.get("reachable"):
        browser_name = probe.get("browser") or "Chromium"
        return {
            "name": "cdp",
            "severity": "ok",
            "summary": f"CDP reachable at {probe['endpoint']} ({browser_name}, {probe['latency_ms']} ms)",
            "action": "",
            "details": probe,
        }

    if not browser_bin:
        return {
            "name": "cdp",
            "severity": "warning",
            "summary": f"CDP unreachable at {probe['endpoint']} and no Chromium/Edge binary detected",
            "action": "Install Chrome/Edge or launch a browser with '--remote-debugging-port' for CDP login.",
            "details": probe,
        }

    return {
        "name": "cdp",
        "severity": "warning",
        "summary": f"CDP unreachable at {probe['endpoint']} ({probe.get('error') or 'connection failed'})",
        "action": f"Start browser with '--remote-debugging-port={port}' or run 'frostbyte serve --auto-cdp-login' if live CDP is needed.",
        "details": probe,
    }


def _probe_existing_lock_file(lock_path: Path, *, stale_lock_seconds: float, now: float) -> dict[str, Any]:
    try:
        st = lock_path.stat()
        age_sec = max(0.0, now - st.st_mtime)
    except OSError as exc:
        return {
            "path": str(lock_path),
            "name": lock_path.name,
            "state": "error",
            "age_seconds": None,
            "error": str(exc),
        }

    fd: int | None = None
    try:
        try:
            fd = os.open(str(lock_path), os.O_RDWR)
        except PermissionError:
            if sys.platform != "win32":
                fd = os.open(str(lock_path), os.O_RDONLY)
            else:
                raise
        if sys.platform != "win32":
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        else:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return {
            "path": str(lock_path),
            "name": lock_path.name,
            "state": "idle",
            "age_seconds": round(age_sec, 1),
            "error": "",
        }
    except OSError as exc:
        state = "stale" if age_sec >= stale_lock_seconds else "held"
        return {
            "path": str(lock_path),
            "name": lock_path.name,
            "state": state,
            "age_seconds": round(age_sec, 1),
            "error": str(exc),
        }
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _iter_existing_lock_files(relay_dir: Path) -> list[Path]:
    found: list[Path] = []
    if not relay_dir.is_dir():
        return found
    acct_lock = relay_dir / ".accounts.lock"
    if acct_lock.is_file():
        found.append(acct_lock)
    for sub in (relay_dir / "relays", relay_dir / "tasks"):
        if not sub.is_dir():
            continue
        try:
            with os.scandir(sub) as it:
                for de in it:
                    if de.name.endswith(".lock") and de.is_file():
                        found.append(Path(de.path))
        except OSError:
            continue
    found.sort(key=lambda p: p.name)
    return found


def _check_relay_locks(
    relay_dir: Path,
    *,
    stale_lock_seconds: float,
    now: float,
) -> dict[str, Any]:
    lock_files = _iter_existing_lock_files(relay_dir)
    if not lock_files:
        return {
            "name": "locks",
            "severity": "ok",
            "summary": "No relay lockfiles present",
            "action": "",
            "details": {"total": 0, "idle": 0, "held": [], "stale": []},
        }

    idle_count = 0
    held: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []
    for lp in lock_files:
        res = _probe_existing_lock_file(lp, stale_lock_seconds=stale_lock_seconds, now=now)
        if res["state"] == "stale":
            stale.append(res)
        elif res["state"] == "held":
            held.append(res)
        else:
            idle_count += 1

    if stale:
        names = ", ".join(item["name"] for item in stale[:3])
        return {
            "name": "locks",
            "severity": "critical",
            "summary": f"{len(stale)} stale lock(s) held >= {_format_age(stale_lock_seconds)}: {names}",
            "action": "Check for hung frostbyte/relay processes and remove orphaned stale lockfile(s).",
            "details": {"total": len(lock_files), "idle": idle_count, "held": held, "stale": stale},
        }
    if held:
        names = ", ".join(item["name"] for item in held[:3])
        return {
            "name": "locks",
            "severity": "warning",
            "summary": f"{len(held)} active lock(s) currently held: {names}",
            "action": "Wait for the active relay turn to finish; if stuck, inspect the holding process.",
            "details": {"total": len(lock_files), "idle": idle_count, "held": held, "stale": stale},
        }
    return {
        "name": "locks",
        "severity": "ok",
        "summary": f"All {idle_count} existing lockfile(s) are idle",
        "action": "",
        "details": {"total": len(lock_files), "idle": idle_count, "held": held, "stale": stale},
    }


def _check_tasks(
    relay_dir: Path,
    *,
    stale_task_seconds: float,
    now: float,
) -> dict[str, Any]:
    tdir = relay_dir / "tasks"
    if not tdir.is_dir():
        return {
            "name": "tasks",
            "severity": "ok",
            "summary": "No Web Relay tasks directory yet (0 running tasks)",
            "action": "",
            "details": {"total_scanned": 0, "orphaned": [], "running_recent": [], "corrupt": []},
        }

    total_scanned = 0
    orphaned: list[dict[str, Any]] = []
    running_recent: list[dict[str, Any]] = []
    corrupt: list[dict[str, Any]] = []

    try:
        entries = list(os.scandir(tdir))
    except OSError as exc:
        return {
            "name": "tasks",
            "severity": "warning",
            "summary": f"Cannot scan tasks directory: {exc}",
            "action": "Check permissions on the Web Relay tasks directory.",
            "details": {"total_scanned": 0, "orphaned": [], "running_recent": [], "corrupt": []},
        }

    for de in entries:
        name = de.name
        if not (name.startswith("task_") and name.endswith(".json")):
            continue
        tid = name[:-5]
        if not TASK_ID_RE.fullmatch(tid):
            continue
        total_scanned += 1
        tpath = Path(de.path)
        data, err = _read_json_safe(tpath)
        if err:
            corrupt.append({"task_id": tid, "path": str(tpath), "error": err})
            continue
        if not data or str(data.get("status") or "") != "running":
            continue

        live = _has_live_task_thread(tid)
        ts = _parse_iso_epoch(str(data.get("updated_at") or "")) or _parse_iso_epoch(str(data.get("created_at") or ""))
        if ts is None:
            try:
                ts = de.stat().st_mtime
            except OSError:
                ts = now
        age_sec = max(0.0, now - ts)
        rec = {
            "task_id": tid,
            "relay_id": str(data.get("relay_id") or ""),
            "age_seconds": round(age_sec, 1),
            "live_thread": live,
        }
        if not live and age_sec >= stale_task_seconds:
            orphaned.append(rec)
        else:
            running_recent.append(rec)

    if orphaned:
        ids = ", ".join(item["task_id"] for item in orphaned[:3])
        return {
            "name": "tasks",
            "severity": "warning",
            "summary": f"{len(orphaned)} orphaned/stalled running task(s) (>= {_format_age(stale_task_seconds)}): {ids}",
            "action": "Start/restart 'frostbyte serve' or trigger task listing in Web UI to reap stalled tasks.",
            "details": {
                "total_scanned": total_scanned,
                "orphaned": orphaned,
                "running_recent": running_recent,
                "corrupt": corrupt,
            },
        }
    if corrupt:
        return {
            "name": "tasks",
            "severity": "warning",
            "summary": f"{len(corrupt)} corrupt task JSON file(s) found (0 orphaned running)",
            "action": "Inspect or remove corrupt task_*.json file(s) in the tasks directory.",
            "details": {
                "total_scanned": total_scanned,
                "orphaned": orphaned,
                "running_recent": running_recent,
                "corrupt": corrupt,
            },
        }
    return {
        "name": "tasks",
        "severity": "ok",
        "summary": f"0 orphaned running tasks ({len(running_recent)} recent running, {total_scanned} scanned)",
        "action": "",
        "details": {
            "total_scanned": total_scanned,
            "orphaned": orphaned,
            "running_recent": running_recent,
            "corrupt": corrupt,
        },
    }


def _check_sidecar(*, port: int, timeout_sec: float) -> dict[str, Any]:
    """Report sidecar (gemini-web2api) reachability when the sidecar transport is enabled."""
    try:
        from . import sidecar_manager

        healthy = sidecar_manager.health(port, timeout=timeout_sec)
    except Exception as exc:
        return {
            "name": "sidecar",
            "severity": "warn",
            "detail": f"sidecar check failed: {type(exc).__name__}: {exc}",
        }
    if healthy:
        return {"name": "sidecar", "severity": "ok", "detail": f"sidecar healthy on http://127.0.0.1:{port}"}
    return {"name": "sidecar", "severity": "warn", "detail": f"sidecar not responding on http://127.0.0.1:{port}"}


def build_relay_doctor_report(
    base_dir: Path | str | None = None,
    *,
    data_dir: Path | None = None,
    cdp_port: int | None = None,
    cdp_timeout_sec: float = 1.5,
    cookie_stale_hours: float = DEFAULT_COOKIE_STALE_HOURS,
    stale_lock_seconds: float = DEFAULT_STALE_LOCK_SECONDS,
    stale_task_seconds: float = DEFAULT_ORPHAN_TASK_AGE_SECONDS,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Run read-only Web Relay health diagnostics and return a structured report."""
    now = float(time.time() if now_ts is None else now_ts)
    relay_dir = _resolve_relay_dir_readonly(base_dir, data_dir=data_dir)
    explicit_base = base_dir is not None

    acct_check, cookie_check = _check_account_and_cookie(
        relay_dir,
        explicit_base_dir=explicit_base,
        cookie_stale_seconds=max(1.0, float(cookie_stale_hours) * 3600.0),
        now=now,
    )
    cdp_check = _check_cdp(cdp_port=cdp_port, timeout_sec=max(0.1, float(cdp_timeout_sec)))
    locks_check = _check_relay_locks(
        relay_dir,
        stale_lock_seconds=max(1.0, float(stale_lock_seconds)),
        now=now,
    )
    tasks_check = _check_tasks(
        relay_dir,
        stale_task_seconds=max(1.0, float(stale_task_seconds)),
        now=now,
    )

    checks = [acct_check, cookie_check, cdp_check, locks_check, tasks_check]
    try:
        from . import sidecar_manager

        if sidecar_manager.enabled():
            checks.append(
                _check_sidecar(port=sidecar_manager.sidecar_port(), timeout_sec=max(0.5, float(cdp_timeout_sec)))
            )
    except Exception:
        pass
    overall = _worst_severity(*(c["severity"] for c in checks))
    exit_code = EXIT_CODE_BY_SEVERITY.get(overall, 1)

    return {
        "relay_dir": str(relay_dir),
        "relay_dir_exists": relay_dir.is_dir(),
        "overall_severity": overall,
        "exit_code": exit_code,
        "checks": checks,
    }


def format_relay_doctor_report(report: dict[str, Any]) -> str:
    overall = str(report.get("overall_severity") or "unknown").upper()
    lines = [
        f"FrostByte Web Relay Doctor [{overall}]",
        f"Relay dir: {report.get('relay_dir', '')}",
    ]
    badge = {"ok": "OK  ", "warning": "WARN", "critical": "CRIT"}
    for chk in report.get("checks") or []:
        sev = str(chk.get("severity") or "warning")
        tag = badge.get(sev, sev.upper())
        name = str(chk.get("name") or "check")
        summary = str(chk.get("summary") or "")
        lines.append(f"[{tag}] {name}: {summary}")
        action = str(chk.get("action") or "").strip()
        if action and sev != "ok":
            lines.append(f"       Action: {action}")
    return "\n".join(lines)
