"""Thread- and process-safe persistence store for FrostByte Gemini Web Relay.

Isolated from the MITM proxy/summarizer pipeline. Stores sanitized cookies,
session metadata, named relay conversation coordinates, and async task state
under ``<data_dir>/web_relay`` (or ``FROSTBYTE_WEB_RELAY_DIR``).
"""

from __future__ import annotations

import hashlib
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
ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")
DEFAULT_ACCOUNT_ID = "default"
DEFAULT_TASK_TTL_SECONDS = 86_400
DEFAULT_ORPHAN_TASK_AGE_SECONDS = 900.0
# Generation latency on Gemini Web degrades well BEFORE the hard 450k context
# cap (u12/u15 timeouts). Rotate proactively at softer budgets; handover summary
# is local/free, so earlier rotation costs nothing but keeps every turn fast.
DEFAULT_RELAY_MAX_TURNS = max(4, int(os.environ.get("FROSTBYTE_WEB_RELAY_MAX_TURNS", "120") or 120))
DEFAULT_RELAY_MAX_CHARS = max(20_000, int(os.environ.get("FROSTBYTE_WEB_RELAY_MAX_CHARS", "280000") or 280000))
DEFAULT_CDP_REFRESH_MAX_USES = max(1, int(os.environ.get("FROSTBYTE_WEB_RELAY_CDP_MAX_USES", "1") or 1))
_GLOBAL_STATE_KEYS = (
    "auto_route",
    "auto_route_policy",
    "auto_route_model",
    "max_web_model",
    "max_web_effort",
    "min_web_model",
    "min_web_effort",
)

_MODEL_RANK: dict[str, int] = {
    "flash-lite": 0,
    "fast": 1,
    "auto": 1,
    "fast-dynamic": 1,
    "flash-plus": 1,
    "pro": 2,
    "thinking": 3,
    "ultra": 4,
}
_EFFORT_RANK: dict[str, int] = {
    "": 0,
    "auto": 0,
    "unspecified": 0,
    "minimal": 1,
    "min": 1,
    "low": 2,
    "standard": 2,
    "medium": 3,
    "med": 3,
    "high": 4,
    "extended": 4,
    "max": 5,
    "xhigh": 5,
    "deep-think": 5,
}


def _normalize_model_alias(raw_model: str) -> tuple[str, str]:
    norm = re.sub(r"[\s_]+", "-", str(raw_model or "").strip().lower())
    if norm in ("hydrogen-low", "4-hydrogen-low"):
        return "fast", "low"
    if norm in ("hydrogen-thinking-medium", "4-hydrogen-thinking-medium"):
        return "fast", "medium"
    if norm in ("hydrogen-thinking", "4-hydrogen-thinking", "hydrogen-thinking-high", "4-hydrogen-thinking-high"):
        return "fast", "high"
    if norm in ("hydrogen", "4-hydrogen"):
        return "fast", ""
    if norm in ("4-neon", "neon"):
        return "pro", ""
    return (norm or "auto"), ""


def clamp_web_model_and_effort(
    model: str,
    effort: str,
    state: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Enforce min_web_model/min_web_effort floor and max_web_model/max_web_effort cap."""
    st_cap = state if isinstance(state, dict) else {}
    m_alias, implied_eff = _normalize_model_alias(model)
    eff = str(effort or "").strip().lower() or implied_eff or "auto"

    min_m_raw = str(st_cap.get("min_web_model") or os.environ.get("FROSTBYTE_MIN_WEB_MODEL") or "").strip()
    min_eff_raw = str(st_cap.get("min_web_effort") or os.environ.get("FROSTBYTE_MIN_WEB_EFFORT") or "").strip().lower()
    if min_m_raw:
        min_m, min_m_eff = _normalize_model_alias(min_m_raw)
        if not min_eff_raw and min_m_eff:
            min_eff_raw = min_m_eff
        if _MODEL_RANK.get(m_alias, 1) < _MODEL_RANK.get(min_m, 1):
            m_alias = min_m
    if min_eff_raw and min_eff_raw in _EFFORT_RANK:
        if _EFFORT_RANK.get(eff, 0) < _EFFORT_RANK[min_eff_raw]:
            eff = min_eff_raw

    max_m = str(st_cap.get("max_web_model") or os.environ.get("FROSTBYTE_MAX_WEB_MODEL") or "").strip().lower()
    max_eff_raw = str(st_cap.get("max_web_effort") or os.environ.get("FROSTBYTE_MAX_WEB_EFFORT") or "").strip().lower()
    max_eff = max_eff_raw or "high"
    if max_m and max_m not in ("auto", "smart"):
        max_m_alias, max_m_eff = _normalize_model_alias(max_m)
        if not max_eff_raw and max_m_eff:
            max_eff = max_m_eff
        if (
            max_m_alias in _MODEL_RANK
            and _MODEL_RANK.get(m_alias, 1) > _MODEL_RANK.get(max_m_alias, 1)
        ):
            m_alias = max_m_alias
            if eff != "low" and max_eff in _EFFORT_RANK:
                eff = max_eff
    if max_eff in _EFFORT_RANK and _EFFORT_RANK.get(eff, 0) > _EFFORT_RANK[max_eff]:
        eff = max_eff
    return m_alias, eff
_RATE_LIMIT_RE = re.compile(
    r"(?:rate[\s_-]*limit|too\s+many\s+requests|resource[\s_-]*exhausted|quota\s*(?:exceeded|limit|exhausted)|usage\s*limit|limit\s*reached|try\s+again\s+later|terlalu\s+banyak\s+permintaan|batas\s+penggunaan|\b429\b)",
    re.IGNORECASE,
)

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


def normalize_workspace_key(workspace_cwd: Path | str | None) -> str:
    """Return canonical workspace path string for deterministic workspace relay hashing."""
    raw = str(workspace_cwd or "").strip()
    if not raw:
        return ""
    try:
        resolved = Path(raw).expanduser().resolve()
        norm = resolved.as_posix().rstrip("/")
    except OSError:
        norm = raw.replace("\\", "/").rstrip("/")
    if not norm:
        return ""
    return norm.lower() if sys.platform == "win32" else norm


def build_workspace_relay_id(
    workspace_cwd: Path | str | None,
    *,
    fallback_id: str = "default",
    project_tag: str = "",
) -> str:
    """Return single deterministic Web Relay ID (`ws_<hash12>`) scoped to the active workspace."""
    norm = normalize_workspace_key(workspace_cwd)
    if not norm:
        fb = str(fallback_id or "").strip() or "default"
        return validate_relay_id(fb)
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]
    rid = f"ws_{digest}"
    slug = re.sub(r"[^a-z0-9]+", "-", str(project_tag or "").strip().lower()).strip("-")[:16]
    if slug:
        rid = f"{rid}__{slug}"
    return validate_relay_id(rid)


def validate_account_id(account_id: str) -> str:
    aid = str(account_id or "").strip()
    if not ACCOUNT_ID_RE.fullmatch(aid) or ".." in aid or "/" in aid or "\\" in aid:
        raise ValueError(f"Invalid account_id: {account_id!r}")
    return aid


def accounts_meta_path(base_dir: Path | str | None = None) -> Path:
    return resolve_web_relay_dir(base_dir) / "accounts_meta.json"


def accounts_dir_path(base_dir: Path | str | None = None) -> Path:
    d = resolve_web_relay_dir(base_dir) / "accounts"
    d.mkdir(parents=True, exist_ok=True)
    return d


def account_dir_path(account_id: str, base_dir: Path | str | None = None) -> Path:
    aid = validate_account_id(account_id)
    d = accounts_dir_path(base_dir) / aid
    d.mkdir(parents=True, exist_ok=True)
    return d


def resolve_account_browser_profile(
    account_id: str | None = None,
    base_dir: Path | str | None = None,
    *,
    ensure: bool = True,
) -> Path:
    aid = validate_account_id(account_id) if account_id else get_active_account_id(base_dir)
    if aid == DEFAULT_ACCOUNT_ID:
        p = (resolve_web_relay_dir(base_dir) / "browser_profile").resolve()
    else:
        p = (account_dir_path(aid, base_dir) / "browser_profile").resolve()
    if ensure:
        p.mkdir(parents=True, exist_ok=True)
    return p


def _get_thread_lock(lock_path: Path) -> threading.RLock:
    resolved = lock_path.resolve()
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[resolved] = lock
        return lock


def _lock_fd(fd: int, timeout_sec: float = 15.0) -> None:
    deadline = time.monotonic() + max(1.0, float(timeout_sec))
    delay = 0.01
    last_err: OSError | None = None
    if sys.platform != "win32":
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError as exc:
                last_err = exc
                if time.monotonic() >= deadline:
                    break
                time.sleep(delay)
                delay = min(0.15, delay * 1.5)
        if last_err is not None:
            raise TimeoutError(f"Timed out waiting for file lock: {last_err}") from last_err
        return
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
        raise TimeoutError(f"Timed out waiting for file lock: {last_err}") from last_err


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
def file_flock(lock_path: Path, *, timeout_sec: float = 15.0) -> Iterator[None]:
    """Reentrant intra-process RLock + cross-process exclusive file lock."""
    resolved = lock_path.resolve()
    tlock = _get_thread_lock(resolved)
    depths: dict[Path, int] | None = getattr(_LOCK_DEPTH_LOCAL, "depths", None)
    if depths is None:
        depths = {}
        _LOCK_DEPTH_LOCAL.depths = depths

    acquired = tlock.acquire(timeout=max(0.1, float(timeout_sec)))
    if not acquired:
        raise TimeoutError(f"Timed out waiting for lock: {resolved}")
    try:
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
            try:
                _lock_fd(fd, timeout_sec=timeout_sec)
            except Exception:
                os.close(fd)
                raise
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
    finally:
        tlock.release()


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
    tmp_path = path.parent / tmp_name
    try:
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        if sys.platform != "win32":
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
        for attempt in range(8):
            try:
                os.replace(tmp_path, path)
                break
            except PermissionError:
                if attempt >= 7:
                    raise
                time.sleep(min(0.05, 0.005 * (attempt + 1)))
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
    for attempt in range(3):
        if not path.is_file():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
            return raw if isinstance(raw, dict) else {}
        except (PermissionError, json.JSONDecodeError, UnicodeDecodeError):
            if attempt >= 2:
                return {}
            time.sleep(0.015)
        except OSError:
            return {}
    return {}


def _write_json_unlocked(path: Path, data: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _read_accounts_meta_unlocked(base_dir: Path | str | None = None) -> dict[str, Any]:
    mpath = accounts_meta_path(base_dir)
    meta = _read_json_unlocked(mpath)
    if meta and isinstance(meta.get("accounts"), dict) and meta["accounts"]:
        active = str(meta.get("active_account_id") or "").strip()
        if active not in meta["accounts"]:
            meta["active_account_id"] = next(iter(meta["accounts"]))
        if not isinstance(meta.get("global"), dict):
            meta["global"] = {}
        return meta

    now = _utc_now_iso()
    root_state = _read_json_unlocked(state_file_path(base_dir))
    global_cfg = {k: root_state[k] for k in _GLOBAL_STATE_KEYS if k in root_state}
    acct_state = {k: v for k, v in root_state.items() if k not in _GLOBAL_STATE_KEYS}

    def_dir = account_dir_path(DEFAULT_ACCOUNT_ID, base_dir)
    cpath = cookie_file_path(base_dir)
    def_cookie = def_dir / "cookie.txt"
    if cpath.is_file() and not def_cookie.is_file():
        try:
            txt = cpath.read_text(encoding="utf-8", errors="replace").strip()
            if txt:
                _atomic_write_text(def_cookie, txt + "\n")
        except OSError:
            pass

    def_state_file = def_dir / "state.json"
    if acct_state and not def_state_file.is_file():
        _write_json_unlocked(def_state_file, acct_state)

    meta = {
        "active_account_id": DEFAULT_ACCOUNT_ID,
        "global": global_cfg,
        "accounts": {
            DEFAULT_ACCOUNT_ID: {
                "account_id": DEFAULT_ACCOUNT_ID,
                "label": str(acct_state.get("account_email") or "Default"),
                "authuser": str(acct_state.get("authuser") or "0"),
                "created_at": now,
                "updated_at": now,
            }
        },
    }
    _write_json_unlocked(mpath, meta)
    return meta


def _sync_root_mirrors_unlocked(meta: dict[str, Any], base_dir: Path | str | None = None) -> None:
    aid = str(meta.get("active_account_id") or DEFAULT_ACCOUNT_ID)
    adir = account_dir_path(aid, base_dir)
    acookie = adir / "cookie.txt"
    root_cookie = cookie_file_path(base_dir)
    if acookie.is_file():
        try:
            txt = acookie.read_text(encoding="utf-8", errors="replace").strip()
            if txt:
                _atomic_write_text(root_cookie, txt + "\n")
            else:
                root_cookie.unlink(missing_ok=True)
        except OSError:
            pass
    else:
        try:
            root_cookie.unlink(missing_ok=True)
        except OSError:
            pass

    astate = _read_json_unlocked(adir / "state.json")
    global_cfg = meta.get("global") if isinstance(meta.get("global"), dict) else {}
    merged_root = {**astate, **global_cfg}
    _write_json_unlocked(state_file_path(base_dir), merged_root)


def get_active_account_id(base_dir: Path | str | None = None) -> str:
    mpath = accounts_meta_path(base_dir)
    lock_path = mpath.parent / ".accounts.lock"
    with file_flock(lock_path):
        meta = _read_accounts_meta_unlocked(base_dir)
        return str(meta.get("active_account_id") or DEFAULT_ACCOUNT_ID)


def create_or_update_account(
    account_id: str,
    *,
    label: str = "",
    authuser: str = "0",
    activate: bool = False,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    aid = validate_account_id(account_id)
    mpath = accounts_meta_path(base_dir)
    lock_path = mpath.parent / ".accounts.lock"
    with file_flock(lock_path):
        meta = _read_accounts_meta_unlocked(base_dir)
        accts = meta.setdefault("accounts", {})
        now = _utc_now_iso()
        existing = accts.get(aid) if isinstance(accts.get(aid), dict) else {}
        rec = {
            "account_id": aid,
            "label": str(label or existing.get("label") or aid).strip()[:80],
            "authuser": str(authuser or existing.get("authuser") or "0").strip() or "0",
            "created_at": str(existing.get("created_at") or now),
            "updated_at": now,
        }
        accts[aid] = rec
        account_dir_path(aid, base_dir)
        if activate:
            meta["active_account_id"] = aid
        _write_json_unlocked(mpath, meta)
        if activate or str(meta.get("active_account_id") or "") == aid:
            _sync_root_mirrors_unlocked(meta, base_dir)
        return rec


def set_active_account(account_id: str, base_dir: Path | str | None = None) -> dict[str, Any]:
    aid = validate_account_id(account_id)
    mpath = accounts_meta_path(base_dir)
    lock_path = mpath.parent / ".accounts.lock"
    with file_flock(lock_path):
        meta = _read_accounts_meta_unlocked(base_dir)
        accts = meta.get("accounts") or {}
        if aid not in accts:
            raise ValueError(f"Unknown Web Relay account: {aid!r}")
        meta["active_account_id"] = aid
        _write_json_unlocked(mpath, meta)
        _sync_root_mirrors_unlocked(meta, base_dir)
        return dict(accts[aid])


def delete_account(account_id: str, base_dir: Path | str | None = None) -> str:
    import shutil

    aid = validate_account_id(account_id)
    mpath = accounts_meta_path(base_dir)
    lock_path = mpath.parent / ".accounts.lock"
    with file_flock(lock_path):
        meta = _read_accounts_meta_unlocked(base_dir)
        accts = meta.get("accounts") or {}
        if aid not in accts:
            raise ValueError(f"Unknown Web Relay account: {aid!r}")
        if len(accts) <= 1:
            raise ValueError("Cannot delete the last remaining Web Relay account.")
        del accts[aid]
        if str(meta.get("active_account_id") or "") == aid:
            meta["active_account_id"] = next(iter(accts))
        _write_json_unlocked(mpath, meta)
        adir = accounts_dir_path(base_dir) / aid
        if adir.is_dir():
            shutil.rmtree(adir, ignore_errors=True)
        _sync_root_mirrors_unlocked(meta, base_dir)
        return str(meta["active_account_id"])


def detect_rate_limit_signal(
    *,
    http_status: str = "",
    errors: list[dict[str, Any]] | None = None,
    text: str = "",
    stderr: str = "",
) -> tuple[bool, str]:
    st = str(http_status or "").strip()
    if st in ("429", "503"):
        return True, f"HTTP {st}"
    for err in errors or []:
        if not isinstance(err, dict):
            continue
        code = err.get("code")
        msg = str(err.get("message") or "").strip()
        if code in (8, 429) or (msg and _RATE_LIMIT_RE.search(msg)):
            return True, (msg[:160] if msg else f"error code {code}")
    for blob in (text, stderr):
        s = str(blob or "").strip()
        if s and len(s) <= 800 and _RATE_LIMIT_RE.search(s):
            return True, s[:160]
    return False, ""


def summarize_account_usage(
    state_or_usage: dict[str, Any] | None,
    *,
    now_ts: float | None = None,
) -> dict[str, Any]:
    raw = state_or_usage if isinstance(state_or_usage, dict) else {}
    usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else raw
    if not isinstance(usage, dict):
        usage = {}
    now = float(now_ts if now_ts is not None else time.time())
    events = [ev for ev in (usage.get("recent_events") or []) if isinstance(ev, dict)]
    req_1h = 0
    pro_1h = 0
    req_24h = 0
    pro_24h = 0
    recent_rl_24h = 0
    for ev in events:
        try:
            ets = float(ev.get("ts") or 0.0)
        except (TypeError, ValueError):
            continue
        age = max(0.0, now - ets)
        m_key = str(ev.get("model") or "auto").lower()
        if age <= 86400.0:
            req_24h += 1
            if m_key == "pro":
                pro_24h += 1
            if ev.get("rate_limited"):
                recent_rl_24h += 1
        if age <= 3600.0:
            req_1h += 1
            if m_key == "pro":
                pro_1h += 1

    try:
        rl_until = float(usage.get("rate_limited_until") or 0.0)
    except (TypeError, ValueError):
        rl_until = 0.0
    cooldown_sec = max(0, int(round(rl_until - now)))
    rate_limit_active = cooldown_sec > 0

    if rate_limit_active:
        q_status = "rate_limited"
        q_reason = f"Rate limited (cooldown {max(1, (cooldown_sec + 59) // 60)}m)"
    elif pro_1h >= 10 or pro_24h >= 25 or recent_rl_24h > 0:
        q_status = "warning"
        if recent_rl_24h > 0:
            q_reason = f"Recent rate-limit hit ({recent_rl_24h}x/24h)"
        else:
            q_reason = f"High Pro (4 Neon) usage: {pro_1h}/1h, {pro_24h}/24h"
    else:
        q_status = "ok"
        q_reason = "Healthy"

    by_model = usage.get("by_model") if isinstance(usage.get("by_model"), dict) else {}
    return {
        "total_requests": int(usage.get("total_requests") or 0),
        "completed_requests": int(usage.get("completed_requests") or 0),
        "skipped_requests": int(usage.get("skipped_requests") or 0),
        "failed_requests": int(usage.get("failed_requests") or 0),
        "rate_limited_count": int(usage.get("rate_limited_count") or 0),
        "input_chars": int(usage.get("input_chars") or 0),
        "output_chars": int(usage.get("output_chars") or 0),
        "est_input_tokens": int(usage.get("est_input_tokens") or 0),
        "est_output_tokens": int(usage.get("est_output_tokens") or 0),
        "est_total_tokens": int(usage.get("est_total_tokens") or 0),
        "elapsed_sec_total": round(float(usage.get("elapsed_sec_total") or 0.0), 2),
        "by_model": by_model,
        "last_1h_requests": req_1h,
        "last_1h_pro_requests": pro_1h,
        "last_24h_requests": req_24h,
        "last_24h_pro_requests": pro_24h,
        "last_used_at": str(usage.get("last_used_at") or ""),
        "last_model": str(usage.get("last_model") or ""),
        "last_status": str(usage.get("last_status") or ""),
        "rate_limited_at": str(usage.get("rate_limited_at") or ""),
        "rate_limited_until": rl_until,
        "cooldown_remaining_sec": cooldown_sec,
        "rate_limit_active": rate_limit_active,
        "last_rate_limit_error": str(usage.get("last_rate_limit_error") or ""),
        "quota_status": q_status,
        "quota_reason": q_reason,
    }


def record_web_relay_usage(
    *,
    model: str = "auto",
    status: str = "completed",
    prompt_chars: int = 0,
    output_chars: int = 0,
    elapsed: float = 0.0,
    http_status: str = "",
    errors: list[dict[str, Any]] | None = None,
    stderr: str = "",
    text: str = "",
    account_id: str | None = None,
    base_dir: Path | str | None = None,
    cooldown_seconds: float = 900.0,
) -> dict[str, Any]:
    now = time.time()
    now_iso = _utc_now_iso()
    m_low = str(model or "auto").strip().lower()
    if "pro" in m_low or "neon" in m_low:
        m_bucket = "pro"
    elif "thinking" in m_low:
        m_bucket = "thinking"
    elif "fast" in m_low or "hydrogen" in m_low or "flash" in m_low:
        m_bucket = "fast"
    elif "ultra" in m_low:
        m_bucket = "ultra"
    else:
        m_bucket = "auto"

    in_c = max(0, int(prompt_chars))
    out_c = max(0, int(output_chars))
    est_in = (in_c + 3) // 4 if in_c else 0
    est_out = (out_c + 3) // 4 if out_c else 0
    is_rl, rl_reason = detect_rate_limit_signal(
        http_status=http_status,
        errors=errors,
        text=text,
        stderr=stderr,
    )

    cur_state = load_state(base_dir=base_dir, account_id=account_id)
    usage = dict(cur_state.get("usage") or {})
    usage["total_requests"] = int(usage.get("total_requests") or 0) + 1
    if status in ("completed", "requires_input"):
        usage["completed_requests"] = int(usage.get("completed_requests") or 0) + 1
        if not is_rl:
            usage["rate_limited_until"] = 0.0
    elif status == "skipped":
        usage["skipped_requests"] = int(usage.get("skipped_requests") or 0) + 1
    else:
        usage["failed_requests"] = int(usage.get("failed_requests") or 0) + 1
    if is_rl:
        usage["rate_limited_count"] = int(usage.get("rate_limited_count") or 0) + 1
        usage["rate_limited_at"] = now_iso
        usage["rate_limited_until"] = now + max(60.0, float(cooldown_seconds))
        usage["last_rate_limit_error"] = rl_reason

    usage["input_chars"] = int(usage.get("input_chars") or 0) + in_c
    usage["output_chars"] = int(usage.get("output_chars") or 0) + out_c
    usage["est_input_tokens"] = int(usage.get("est_input_tokens") or 0) + est_in
    usage["est_output_tokens"] = int(usage.get("est_output_tokens") or 0) + est_out
    usage["est_total_tokens"] = usage["est_input_tokens"] + usage["est_output_tokens"]
    usage["elapsed_sec_total"] = round(float(usage.get("elapsed_sec_total") or 0.0) + max(0.0, float(elapsed or 0.0)), 3)
    usage["last_used_at"] = now_iso
    usage["last_model"] = m_bucket
    usage["last_status"] = str(status or "completed")

    by_model = dict(usage.get("by_model") or {})
    mb = dict(by_model.get(m_bucket) or {})
    mb["requests"] = int(mb.get("requests") or 0) + 1
    if status == "skipped":
        mb["skipped"] = int(mb.get("skipped") or 0) + 1
    elif status not in ("completed", "requires_input"):
        mb["failed"] = int(mb.get("failed") or 0) + 1
    mb["est_tokens"] = int(mb.get("est_tokens") or 0) + est_in + est_out
    by_model[m_bucket] = mb
    usage["by_model"] = by_model

    events = [ev for ev in (usage.get("recent_events") or []) if isinstance(ev, dict)]
    events.append({
        "ts": round(now, 3),
        "ts_iso": now_iso,
        "model": m_bucket,
        "status": str(status or "completed"),
        "in_chars": in_c,
        "out_chars": out_c,
        "rate_limited": bool(is_rl),
        "http_status": str(http_status or ""),
    })
    usage["recent_events"] = events[-120:]

    update_state({"usage": usage}, base_dir=base_dir, account_id=account_id)
    return summarize_account_usage(usage, now_ts=now)


def list_accounts(base_dir: Path | str | None = None) -> list[dict[str, Any]]:
    mpath = accounts_meta_path(base_dir)
    lock_path = mpath.parent / ".accounts.lock"
    with file_flock(lock_path):
        meta = _read_accounts_meta_unlocked(base_dir)
        active_id = str(meta.get("active_account_id") or DEFAULT_ACCOUNT_ID)
        accts = meta.get("accounts") or {}
        items: list[tuple[str, dict[str, Any]]] = list(accts.items())
    out: list[dict[str, Any]] = []
    for aid, rec in items:
        st = load_state(base_dir=base_dir, account_id=aid)
        ck = load_cookie(base_dir=base_dir, account_id=aid)
        usage_sum = summarize_account_usage(st)
        out.append({
            "account_id": aid,
            "label": str((rec or {}).get("label") or st.get("account_email") or aid),
            "account_email": str(st.get("account_email") or ""),
            "authuser": str((rec or {}).get("authuser") or st.get("authuser") or "0"),
            "logged_in": bool(st.get("logged_in")),
            "auth_healthy": bool(st.get("auth_healthy", True)),
            "auth_invalid_reason": str(st.get("auth_invalid_reason") or ""),
            "has_cookie": bool(ck),
            "models_count": len(st.get("available_models") or []),
            "synced_at": str(st.get("synced_at") or ""),
            "last_error": str(st.get("last_error") or ""),
            "is_active": aid == active_id,
            "usage": usage_sum,
            "quota_status": usage_sum["quota_status"],
        })
    return out


def load_cookie(base_dir: Path | str | None = None, *, account_id: str | None = None) -> str:
    env_cookie = (os.environ.get("FROSTBYTE_GEMINI_COOKIE") or "").strip()
    if env_cookie and base_dir is None and account_id is None:
        return env_cookie
    mpath = accounts_meta_path(base_dir)
    lock_path = mpath.parent / ".accounts.lock"
    with file_flock(lock_path):
        meta = _read_accounts_meta_unlocked(base_dir)
        aid = validate_account_id(account_id) if account_id else str(meta.get("active_account_id") or DEFAULT_ACCOUNT_ID)
        cpath = account_dir_path(aid, base_dir) / "cookie.txt"
    if not cpath.is_file():
        return ""
    try:
        return cpath.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def save_cookie(cookie_str: str, base_dir: Path | str | None = None, *, account_id: str | None = None) -> Path:
    mpath = accounts_meta_path(base_dir)
    lock_path = mpath.parent / ".accounts.lock"
    with file_flock(lock_path):
        meta = _read_accounts_meta_unlocked(base_dir)
        aid = validate_account_id(account_id) if account_id else str(meta.get("active_account_id") or DEFAULT_ACCOUNT_ID)
        if aid not in (meta.get("accounts") or {}):
            meta.setdefault("accounts", {})[aid] = {
                "account_id": aid,
                "label": aid,
                "authuser": "0",
                "created_at": _utc_now_iso(),
                "updated_at": _utc_now_iso(),
            }
            _write_json_unlocked(mpath, meta)
        cpath = account_dir_path(aid, base_dir) / "cookie.txt"
        _atomic_write_text(cpath, cookie_str.strip() + "\n")
        spath = account_dir_path(aid, base_dir) / "state.json"
        if spath.is_file():
            cur_st = _read_json_unlocked(spath)
            if cur_st.get("auth_healthy") is False or cur_st.get("auth_invalid_reason"):
                cur_st["auth_healthy"] = True
                cur_st["auth_invalid_at"] = ""
                cur_st["auth_invalid_reason"] = ""
                _write_json_unlocked(spath, cur_st)
        if aid == str(meta.get("active_account_id") or DEFAULT_ACCOUNT_ID):
            _sync_root_mirrors_unlocked(meta, base_dir)
    return cpath


def clear_cookie(base_dir: Path | str | None = None, *, account_id: str | None = None) -> None:
    mpath = accounts_meta_path(base_dir)
    lock_path = mpath.parent / ".accounts.lock"
    with file_flock(lock_path):
        meta = _read_accounts_meta_unlocked(base_dir)
        aid = validate_account_id(account_id) if account_id else str(meta.get("active_account_id") or DEFAULT_ACCOUNT_ID)
        cpath = account_dir_path(aid, base_dir) / "cookie.txt"
        try:
            cpath.unlink(missing_ok=True)
        except OSError:
            pass
        if aid == str(meta.get("active_account_id") or DEFAULT_ACCOUNT_ID):
            _sync_root_mirrors_unlocked(meta, base_dir)


def load_state(base_dir: Path | str | None = None, *, account_id: str | None = None) -> dict[str, Any]:
    mpath = accounts_meta_path(base_dir)
    lock_path = mpath.parent / ".accounts.lock"
    with file_flock(lock_path):
        meta = _read_accounts_meta_unlocked(base_dir)
        aid = validate_account_id(account_id) if account_id else str(meta.get("active_account_id") or DEFAULT_ACCOUNT_ID)
        spath = account_dir_path(aid, base_dir) / "state.json"
        acct_state = _read_json_unlocked(spath)
        global_cfg = meta.get("global") if isinstance(meta.get("global"), dict) else {}
        return {**acct_state, **global_cfg}


def save_state(state: dict[str, Any], base_dir: Path | str | None = None, *, account_id: str | None = None) -> Path:
    mpath = accounts_meta_path(base_dir)
    lock_path = mpath.parent / ".accounts.lock"
    with file_flock(lock_path):
        meta = _read_accounts_meta_unlocked(base_dir)
        aid = validate_account_id(account_id) if account_id else str(meta.get("active_account_id") or DEFAULT_ACCOUNT_ID)
        if aid not in (meta.get("accounts") or {}):
            meta.setdefault("accounts", {})[aid] = {
                "account_id": aid,
                "label": str(state.get("account_email") or aid),
                "authuser": str(state.get("authuser") or "0"),
                "created_at": _utc_now_iso(),
                "updated_at": _utc_now_iso(),
            }
        g_cfg = meta.setdefault("global", {})
        for gk in _GLOBAL_STATE_KEYS:
            if gk in state:
                g_cfg[gk] = state[gk]
        acct_state = {k: v for k, v in state.items() if k not in _GLOBAL_STATE_KEYS}
        if acct_state.get("account_email"):
            meta["accounts"][aid]["label"] = str(acct_state["account_email"])[:80]
        if acct_state.get("authuser"):
            meta["accounts"][aid]["authuser"] = str(acct_state["authuser"])
        meta["accounts"][aid]["updated_at"] = _utc_now_iso()
        _write_json_unlocked(mpath, meta)
        spath = account_dir_path(aid, base_dir) / "state.json"
        _write_json_unlocked(spath, acct_state)
        if aid == str(meta.get("active_account_id") or DEFAULT_ACCOUNT_ID):
            _sync_root_mirrors_unlocked(meta, base_dir)
        return spath


def update_state(updates: dict[str, Any], base_dir: Path | str | None = None, *, account_id: str | None = None) -> dict[str, Any]:
    mpath = accounts_meta_path(base_dir)
    lock_path = mpath.parent / ".accounts.lock"
    with file_flock(lock_path):
        meta = _read_accounts_meta_unlocked(base_dir)
        aid = validate_account_id(account_id) if account_id else str(meta.get("active_account_id") or DEFAULT_ACCOUNT_ID)
        if aid not in (meta.get("accounts") or {}):
            meta.setdefault("accounts", {})[aid] = {
                "account_id": aid,
                "label": aid,
                "authuser": "0",
                "created_at": _utc_now_iso(),
                "updated_at": _utc_now_iso(),
            }
        g_cfg = meta.setdefault("global", {})
        spath = account_dir_path(aid, base_dir) / "state.json"
        cur = _read_json_unlocked(spath)
        for k, v in updates.items():
            if k in _GLOBAL_STATE_KEYS:
                g_cfg[k] = v
            else:
                cur[k] = v
        if cur.get("account_email"):
            meta["accounts"][aid]["label"] = str(cur["account_email"])[:80]
        if cur.get("authuser"):
            meta["accounts"][aid]["authuser"] = str(cur["authuser"])
        meta["accounts"][aid]["updated_at"] = _utc_now_iso()
        _write_json_unlocked(mpath, meta)
        _write_json_unlocked(spath, cur)
        if aid == str(meta.get("active_account_id") or DEFAULT_ACCOUNT_ID):
            _sync_root_mirrors_unlocked(meta, base_dir)
        return {**cur, **g_cfg}


def is_account_auth_healthy(
    state: dict[str, Any] | None = None,
    *,
    base_dir: Path | str | None = None,
    account_id: str | None = None,
) -> bool:
    """Return False when the account has been explicitly marked auth-unhealthy (401/403/logged-out).

    Unknown/unset ``auth_healthy`` (e.g. legacy state files or right after restart) returns True
    so sidecar/cookie-based dispatch still works until an auth failure is observed.
    """
    st = state if isinstance(state, dict) else load_state(base_dir=base_dir, account_id=account_id)
    if not isinstance(st, dict):
        return True
    return st.get("auth_healthy") is not False


def mark_account_auth_health(
    account_id: str | None = None,
    *,
    healthy: bool,
    reason: str = "",
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Persist per-account auth health so dead sessions are gated out without account failover."""
    if healthy:
        updates: dict[str, Any] = {
            "auth_healthy": True,
            "auth_invalid_at": "",
            "auth_invalid_reason": "",
        }
    else:
        msg = str(reason or "auth_unhealthy")[:200]
        updates = {
            "auth_healthy": False,
            "auth_invalid_at": _utc_now_iso(),
            "auth_invalid_reason": msg,
            "logged_in": False,
            "last_error": msg,
        }
    return update_state(updates, base_dir=base_dir, account_id=account_id)


def _relay_paths(relay_id: str, base_dir: Path | str | None = None) -> tuple[Path, Path]:
    rid = validate_relay_id(relay_id)
    rdir = relays_dir_path(base_dir)
    return rdir / f"{rid}.json", rdir / f".{rid}.lock"


@contextmanager
def relay_turn_lock(
    relay_id: str,
    base_dir: Path | str | None = None,
    *,
    timeout_sec: float = 120.0,
) -> Iterator[None]:
    """Serialize turns for the same relay across threads and processes (separate from metadata I/O lock)."""
    rid = validate_relay_id(relay_id)
    turn_lock_path = relays_dir_path(base_dir) / f".{rid}.turn.lock"
    with file_flock(turn_lock_path, timeout_sec=timeout_sec):
        yield


def relay_turn_lock_busy(relay_id: str, base_dir: Path | str | None = None) -> bool:
    """Best-effort non-blocking probe: is a turn currently holding this relay's lock?

    Used to skip advisory turns (mid_task_check) when the single persistent relay
    is busy with a (slow) sidecar debate turn, instead of queueing and then timing
    out. A brief acquire+release when free; returns True if it cannot get it.
    """
    try:
        rid = validate_relay_id(relay_id)
    except Exception:
        return False
    turn_lock_path = relays_dir_path(base_dir) / f".{rid}.turn.lock"
    try:
        with file_flock(turn_lock_path, timeout_sec=0.2):
            return False
    except TimeoutError:
        return True
    except Exception:
        return False


def _apply_acct_coords_view(out: dict[str, Any], coords: dict[str, Any], eff_acct: str) -> dict[str, Any]:
    out["account_id"] = eff_acct
    out["conversation_id"] = str(coords.get("conversation_id") or "")
    out["parent_request_id"] = str(coords.get("parent_request_id") or "")
    out["parent_response_id"] = str(coords.get("parent_response_id") or "")
    out["turn_count"] = max(0, int(coords.get("turn_count") or 0))
    out["approx_chars"] = max(0, int(coords.get("approx_chars") or 0))
    out["generation"] = max(1, int(coords.get("generation") or 1))
    out["handover_summary"] = str(coords.get("handover_summary") or "")
    out["pending_handover_inject"] = bool(coords.get("pending_handover_inject", False))
    out["rotated_from_cids"] = list(coords.get("rotated_from_cids") or [])
    out["seen_files"] = dict(coords.get("seen_files") or {}) if isinstance(coords.get("seen_files"), dict) else {}
    out["last_rotation_reason"] = str(coords.get("last_rotation_reason") or "")
    out["last_rotated_at"] = str(coords.get("last_rotated_at") or "")
    return out


def load_relay(relay_id: str, base_dir: Path | str | None = None, *, account_id: str | None = None) -> dict[str, Any]:
    rpath, lpath = _relay_paths(relay_id, base_dir)
    eff_acct = validate_account_id(account_id) if account_id else get_active_account_id(base_dir)
    with file_flock(lpath):
        data = _read_json_unlocked(rpath)
        if not data:
            return {}
        coords_map = data.get("account_coords")
        if isinstance(coords_map, dict):
            coords = coords_map.get(eff_acct) if isinstance(coords_map.get(eff_acct), dict) else {}
            return _apply_acct_coords_view(dict(data), coords, eff_acct)
        stored_acct = str(data.get("account_id") or "").strip()
        if not stored_acct and data.get("conversation_id"):
            stored_acct = DEFAULT_ACCOUNT_ID
        if stored_acct and stored_acct != eff_acct:
            return _apply_acct_coords_view(dict(data), {}, eff_acct)
        out = dict(data)
        out.setdefault("turn_count", 0)
        out.setdefault("approx_chars", 0)
        out.setdefault("generation", 1)
        out.setdefault("handover_summary", "")
        out.setdefault("pending_handover_inject", False)
        out.setdefault("rotated_from_cids", [])
        out.setdefault("seen_files", {})
        return out


_ACCT_COORD_KEYS = (
    "conversation_id",
    "parent_request_id",
    "parent_response_id",
    "turn_count",
    "approx_chars",
    "generation",
    "handover_summary",
    "pending_handover_inject",
    "rotated_from_cids",
    "seen_files",
    "last_rotation_reason",
    "last_rotated_at",
)


def save_relay(relay_id: str, data: dict[str, Any], base_dir: Path | str | None = None, *, account_id: str | None = None) -> dict[str, Any]:
    rid = validate_relay_id(relay_id)
    rpath, lpath = _relay_paths(rid, base_dir)
    eff_acct = validate_account_id(account_id) if account_id else get_active_account_id(base_dir)
    with file_flock(lpath):
        cur = _read_json_unlocked(rpath)
        coords_map = dict(cur.get("account_coords") or {}) if isinstance(cur.get("account_coords"), dict) else {}
        if not coords_map and cur.get("conversation_id"):
            legacy_acct = str(cur.get("account_id") or DEFAULT_ACCOUNT_ID)
            coords_map[legacy_acct] = {
                "conversation_id": str(cur.get("conversation_id") or ""),
                "parent_request_id": str(cur.get("parent_request_id") or ""),
                "parent_response_id": str(cur.get("parent_response_id") or ""),
                "turn_count": max(0, int(cur.get("turn_count") or 0)),
                "approx_chars": max(0, int(cur.get("approx_chars") or 0)),
                "generation": max(1, int(cur.get("generation") or 1)),
            }
        if any(k in data for k in _ACCT_COORD_KEYS):
            prev_c = dict(coords_map.get(eff_acct) or {})
            updated_c = dict(prev_c)
            updated_c["conversation_id"] = str(data.get("conversation_id") if "conversation_id" in data else prev_c.get("conversation_id") or "")
            updated_c["parent_request_id"] = str(data.get("parent_request_id") if "parent_request_id" in data else prev_c.get("parent_request_id") or "")
            updated_c["parent_response_id"] = str(data.get("parent_response_id") if "parent_response_id" in data else prev_c.get("parent_response_id") or "")
            for extra_k in _ACCT_COORD_KEYS[3:]:
                if extra_k in data:
                    updated_c[extra_k] = data[extra_k]
            coords_map[eff_acct] = updated_c
        merged = {**cur, **data, "relay_id": rid, "account_id": eff_acct, "account_coords": coords_map, "updated_at": _utc_now_iso()}
        merged.setdefault("created_at", _utc_now_iso())
        _write_json_unlocked(rpath, merged)
        return _apply_acct_coords_view(dict(merged), dict(coords_map.get(eff_acct) or {}), eff_acct)


def mark_cdp_refreshed(
    *,
    base_dir: Path | str | None = None,
    account_id: str | None = None,
    ts: float | None = None,
) -> dict[str, Any]:
    """Reset the per-account Web Relay usage counter after a CDP login/cookie refresh."""
    now_ts = float(time.time() if ts is None else ts)
    return update_state(
        {
            "wr_uses_since_cdp_refresh": 0,
            "last_cdp_refresh_at": round(now_ts, 3),
            "last_cdp_refresh_iso": _utc_now_iso(),
        },
        base_dir=base_dir,
        account_id=account_id,
    )


def record_cdp_relay_use(
    *,
    base_dir: Path | str | None = None,
    account_id: str | None = None,
) -> int:
    """Atomically increment and return `wr_uses_since_cdp_refresh` for the active/specified account."""
    mpath = accounts_meta_path(base_dir)
    lock_path = mpath.parent / ".accounts.lock"
    with file_flock(lock_path):
        meta = _read_accounts_meta_unlocked(base_dir)
        aid = validate_account_id(account_id) if account_id else str(meta.get("active_account_id") or DEFAULT_ACCOUNT_ID)
        if aid not in (meta.get("accounts") or {}):
            meta.setdefault("accounts", {})[aid] = {
                "account_id": aid,
                "label": aid,
                "authuser": "0",
                "created_at": _utc_now_iso(),
                "updated_at": _utc_now_iso(),
            }
        spath = account_dir_path(aid, base_dir) / "state.json"
        cur = _read_json_unlocked(spath)
        uses = max(0, int(cur.get("wr_uses_since_cdp_refresh") or 0)) + 1
        cur["wr_uses_since_cdp_refresh"] = uses
        cur["updated_at"] = _utc_now_iso()
        _write_json_unlocked(spath, cur)
        meta["accounts"][aid]["updated_at"] = _utc_now_iso()
        _write_json_unlocked(mpath, meta)
        if aid == str(meta.get("active_account_id") or DEFAULT_ACCOUNT_ID):
            _sync_root_mirrors_unlocked(meta, base_dir)
        return uses


def should_trigger_cdp_refresh(
    *,
    max_uses: int | None = None,
    base_dir: Path | str | None = None,
    account_id: str | None = None,
) -> tuple[bool, int, str]:
    """Return `(needs_cdp, uses_count, reason)` when never refreshed via CDP or uses >= max_uses (default 1 = every use)."""
    st = load_state(base_dir=base_dir, account_id=account_id)
    uses = max(0, int(st.get("wr_uses_since_cdp_refresh") or 0))
    last_cdp = float(st.get("last_cdp_refresh_at") or 0.0)
    limit = max(1, int(max_uses if max_uses is not None else DEFAULT_CDP_REFRESH_MAX_USES))
    if last_cdp <= 0.0:
        return True, uses, "never_cdp_refreshed"
    if limit <= 1:
        return True, uses, "every_use"
    if uses >= limit:
        return True, uses, f"use_limit:{uses}/{limit}"
    return False, uses, ""


def should_rotate_relay(
    relay_data: dict[str, Any] | None,
    *,
    max_turns: int | None = None,
    max_chars: int | None = None,
) -> tuple[bool, str]:
    """Return (True, reason) when an active relay conversation exceeds its context budget."""
    if not isinstance(relay_data, dict):
        return False, ""
    cid = str(relay_data.get("conversation_id") or "").strip()
    if not cid:
        return False, ""
    t_lim = max(2, int(max_turns if max_turns is not None else DEFAULT_RELAY_MAX_TURNS))
    c_lim = max(2_000, int(max_chars if max_chars is not None else DEFAULT_RELAY_MAX_CHARS))
    turns = max(0, int(relay_data.get("turn_count") or 0))
    chars = max(0, int(relay_data.get("approx_chars") or 0))
    if turns >= t_lim:
        return True, f"turn_limit:{turns}/{t_lim}"
    if chars >= c_lim:
        return True, f"char_limit:{chars}/{c_lim}"
    return False, ""


def rotate_relay_session(
    relay_id: str,
    *,
    summary: str,
    reason: str = "context_limit",
    base_dir: Path | str | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    """Rotate a relay to a fresh chat ONLY after storing a mandatory handover summary."""
    clean_summary = str(summary or "").strip()
    if not clean_summary:
        raise ValueError("Handover summary is required before rotating to a new Web Relay chat.")
    if len(clean_summary) > 6000:
        clean_summary = clean_summary[:5985].rstrip() + "\n...[truncated]"
    rid = validate_relay_id(relay_id)
    rpath, lpath = _relay_paths(rid, base_dir)
    eff_acct = validate_account_id(account_id) if account_id else get_active_account_id(base_dir)
    with file_flock(lpath):
        cur = _read_json_unlocked(rpath)
        coords_map = dict(cur.get("account_coords") or {}) if isinstance(cur.get("account_coords"), dict) else {}
        prev_c = dict(coords_map.get(eff_acct) or {})
        old_cid = str(prev_c.get("conversation_id") or cur.get("conversation_id") or "").strip()
        prev_cids = [str(x) for x in (prev_c.get("rotated_from_cids") or []) if str(x).strip()]
        if old_cid and old_cid not in prev_cids:
            prev_cids.append(old_cid)
        prev_cids = prev_cids[-10:]
        next_gen = max(1, int(prev_c.get("generation") or 1)) + 1
        now_iso = _utc_now_iso()
        coords_map[eff_acct] = {
            "conversation_id": "",
            "parent_request_id": "",
            "parent_response_id": "",
            "turn_count": 0,
            "approx_chars": 0,
            "generation": next_gen,
            "handover_summary": clean_summary,
            "pending_handover_inject": True,
            "rotated_from_cids": prev_cids,
            "seen_files": {},
            "last_rotation_reason": str(reason or "context_limit")[:80],
            "last_rotated_at": now_iso,
        }
        merged = {
            **cur,
            "relay_id": rid,
            "account_id": eff_acct,
            "account_coords": coords_map,
            "conversation_id": "",
            "parent_request_id": "",
            "parent_response_id": "",
            "generation": next_gen,
            "handover_summary": clean_summary,
            "pending_handover_inject": True,
            "updated_at": now_iso,
        }
        merged.setdefault("created_at", now_iso)
        _write_json_unlocked(rpath, merged)
        return _apply_acct_coords_view(dict(merged), coords_map[eff_acct], eff_acct)


def consume_relay_handover(
    relay_id: str,
    *,
    base_dir: Path | str | None = None,
    account_id: str | None = None,
) -> tuple[str, int]:
    """Return and clear pending handover summary once when starting the first turn of a rotated chat."""
    rid = validate_relay_id(relay_id)
    rpath, lpath = _relay_paths(rid, base_dir)
    eff_acct = validate_account_id(account_id) if account_id else get_active_account_id(base_dir)
    with file_flock(lpath):
        cur = _read_json_unlocked(rpath)
        if not cur:
            return "", 1
        coords_map = dict(cur.get("account_coords") or {}) if isinstance(cur.get("account_coords"), dict) else {}
        prev_c = dict(coords_map.get(eff_acct) or {})
        pending = bool(prev_c.get("pending_handover_inject", False))
        summary = str(prev_c.get("handover_summary") or "").strip()
        gen = max(1, int(prev_c.get("generation") or 1))
        if not pending or not summary:
            return "", gen
        prev_c["pending_handover_inject"] = False
        coords_map[eff_acct] = prev_c
        cur["account_coords"] = coords_map
        cur["pending_handover_inject"] = False
        cur["updated_at"] = _utc_now_iso()
        _write_json_unlocked(rpath, cur)
        return summary, gen


def record_relay_turn(
    relay_id: str,
    *,
    prompt_chars: int = 0,
    output_chars: int = 0,
    seen_files: dict[str, dict[str, Any]] | None = None,
    workspace_path: str = "",
    count_turn: bool = True,
    base_dir: Path | str | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    """Increment turn/char context counters and optionally merge seen_files for an active relay."""
    rid = validate_relay_id(relay_id)
    rpath, lpath = _relay_paths(rid, base_dir)
    eff_acct = validate_account_id(account_id) if account_id else get_active_account_id(base_dir)
    with file_flock(lpath):
        cur = _read_json_unlocked(rpath)
        coords_map = dict(cur.get("account_coords") or {}) if isinstance(cur.get("account_coords"), dict) else {}
        prev_c = dict(coords_map.get(eff_acct) or {})
        if count_turn:
            prev_c["turn_count"] = max(0, int(prev_c.get("turn_count") or 0)) + 1
        else:
            prev_c.setdefault("turn_count", 0)
        prev_c["approx_chars"] = max(0, int(prev_c.get("approx_chars") or 0)) + max(0, int(prompt_chars)) + max(0, int(output_chars))
        prev_c.setdefault("generation", 1)
        if seen_files:
            sf = dict(prev_c.get("seen_files") or {}) if isinstance(prev_c.get("seen_files"), dict) else {}
            for k, v in seen_files.items():
                if k and isinstance(v, dict):
                    sf[str(k)] = dict(v)
            if len(sf) > 80:
                sf = dict(list(sf.items())[-80:])
            prev_c["seen_files"] = sf
        coords_map[eff_acct] = prev_c
        merged = {**cur, "relay_id": rid, "account_id": eff_acct, "account_coords": coords_map, "updated_at": _utc_now_iso()}
        if workspace_path and not merged.get("workspace_path"):
            merged["workspace_path"] = str(workspace_path)
        merged.setdefault("created_at", _utc_now_iso())
        _write_json_unlocked(rpath, merged)
        return _apply_acct_coords_view(dict(merged), prev_c, eff_acct)


def mark_relay_seen_files(
    relay_id: str,
    seen_files: dict[str, dict[str, Any]],
    *,
    workspace_path: str = "",
    base_dir: Path | str | None = None,
    account_id: str | None = None,
) -> None:
    """Record read-only file fingerprints already sent in the current relay conversation."""
    if not relay_id or not seen_files:
        return
    rid = validate_relay_id(relay_id)
    rpath, lpath = _relay_paths(rid, base_dir)
    eff_acct = validate_account_id(account_id) if account_id else get_active_account_id(base_dir)
    with file_flock(lpath):
        cur = _read_json_unlocked(rpath)
        coords_map = dict(cur.get("account_coords") or {}) if isinstance(cur.get("account_coords"), dict) else {}
        prev_c = dict(coords_map.get(eff_acct) or {})
        sf = dict(prev_c.get("seen_files") or {}) if isinstance(prev_c.get("seen_files"), dict) else {}
        for k, v in seen_files.items():
            if k and isinstance(v, dict):
                sf[str(k)] = dict(v)
        if len(sf) > 80:
            sf = dict(list(sf.items())[-80:])
        prev_c["seen_files"] = sf
        coords_map[eff_acct] = prev_c
        merged = {**cur, "relay_id": rid, "account_id": eff_acct, "account_coords": coords_map, "updated_at": _utc_now_iso()}
        if workspace_path and not merged.get("workspace_path"):
            merged["workspace_path"] = str(workspace_path)
        merged.setdefault("created_at", _utc_now_iso())
        _write_json_unlocked(rpath, merged)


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
    collab_managed: bool = False,
    account_id: str | None = None,
    base_dir: Path | str | None = None,
    purpose: str = "",
) -> dict[str, Any]:
    tid = validate_task_id(task_id) if task_id else new_task_id()
    tpath, lpath = _task_paths(tid, base_dir)
    now = _utc_now_iso()
    eff_acct = validate_account_id(account_id) if account_id else get_active_account_id(base_dir)
    record: dict[str, Any] = {
        "task_id": tid,
        "status": "running",
        "owner_pid": os.getpid(),
        "account_id": eff_acct,
        "collab_managed": bool(collab_managed),
        "collab_done": not bool(collab_managed),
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
        "purpose": str(purpose or ""),
    }
    with file_flock(lpath):
        _write_json_unlocked(tpath, record)
    _mark_terminal_task_cache(tpath.parent, tid, None)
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
        _mark_terminal_task_cache(tpath.parent, task_id, None)
        return cur


_ORPHAN_REAP_COOLDOWN_SECONDS = 60.0
_LAST_ORPHAN_REAP_LOCK = threading.Lock()
_LAST_ORPHAN_REAP_TS: dict[Path, float] = {}
_TERMINAL_REAP_LOCK = threading.Lock()
_TERMINAL_REAP_SEEN: dict[Path, dict[str, float]] = {}


def _mark_terminal_task_cache(tdir: Path, tid: str, mtime: float | None) -> None:
    with _TERMINAL_REAP_LOCK:
        bucket = _TERMINAL_REAP_SEEN.get(tdir)
        if mtime is None:
            if bucket is not None:
                bucket.pop(tid, None)
            return
        if bucket is None:
            bucket = {}
            _TERMINAL_REAP_SEEN[tdir] = bucket
        if len(bucket) > 4096:
            bucket.clear()
        bucket[tid] = mtime


def _has_live_task_thread(task_id: str) -> bool:
    expected = f"fb-web-{task_id}"
    return any(t.is_alive() and t.name == expected for t in threading.enumerate())


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            ERROR_ACCESS_DENIED = 5
            # use_last_error=True is required for ctypes.get_last_error() to be
            # meaningful; with the default windll the value is unreliable and a
            # live-but-denied process could be misjudged as dead.
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.OpenProcess.argtypes = (ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong)
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
            if not handle:
                return ctypes.get_last_error() == ERROR_ACCESS_DENIED
            try:
                kernel32.GetExitCodeProcess.restype = ctypes.c_int
                kernel32.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong))
                code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return int(code.value) == STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _has_live_task_owner(
    task_id: str,
    data: dict[str, Any] | None,
    *,
    age_sec: float = 0.0,
) -> bool:
    if _has_live_task_thread(task_id):
        return True
    if not isinstance(data, dict):
        return False
    try:
        owner_pid = int(data.get("owner_pid") or 0)
    except (TypeError, ValueError):
        return False
    if owner_pid <= 0 or owner_pid == os.getpid():
        return False
    if age_sec >= DEFAULT_ORPHAN_TASK_AGE_SECONDS:
        return False
    return _is_pid_alive(owner_pid)


def _has_recoverable_task_result(data: dict[str, Any]) -> bool:
    if data.get("cancelled") or data.get("timed_out"):
        return False
    txt = str(data.get("display_text") or data.get("text") or "").strip()
    if not txt:
        return False
    if data.get("errors"):
        return False
    # Use the precise whole-answer canned detector (lazy import to avoid the
    # module-level cycle) so a legitimate answer that merely MENTIONS e.g.
    # "rate limit" is still recovered, not wrongly discarded.
    try:
        from . import web_relay_client

        if web_relay_client.is_canned_gemini_error_text(txt):
            return False
        return True
    except Exception:
        low = txt.lower()
        return not any(
            marker in low
            for marker in ("something went wrong", "there was an error", "too many requests", "i'm unable to help")
        )


def _iter_task_entries(tdir: Path) -> list[tuple[str, Path, float]]:
    entries: list[tuple[str, Path, float]] = []
    try:
        with os.scandir(tdir) as it:
            for de in it:
                name = de.name
                if not (name.startswith("task_") and name.endswith(".json")):
                    continue
                tid = name[:-5]
                if not TASK_ID_RE.fullmatch(tid):
                    continue
                try:
                    mtime = de.stat().st_mtime
                except OSError:
                    continue
                entries.append((tid, Path(de.path), mtime))
    except OSError:
        return []
    return entries


def list_tasks(limit: int = 20, base_dir: Path | str | None = None) -> list[dict[str, Any]]:
    tdir = tasks_dir_path(base_dir)
    now = time.monotonic()
    should_reap = False
    with _LAST_ORPHAN_REAP_LOCK:
        last_ts = _LAST_ORPHAN_REAP_TS.get(tdir, 0.0)
        if (now - last_ts) >= _ORPHAN_REAP_COOLDOWN_SECONDS:
            _LAST_ORPHAN_REAP_TS[tdir] = now
            should_reap = True
    if should_reap:
        reap_orphaned_running_tasks(
            max_age_seconds=DEFAULT_ORPHAN_TASK_AGE_SECONDS,
            base_dir=base_dir,
        )
    entries = _iter_task_entries(tdir)
    entries.sort(key=lambda item: item[2], reverse=True)
    out: list[dict[str, Any]] = []
    for _tid, p, _mtime in entries[: max(1, int(limit))]:
        data = _read_json_unlocked(p)
        if data:
            out.append(data)
    return out


def reap_orphaned_running_tasks(
    max_age_seconds: float = 1800.0,
    *,
    reason: str = "Task interrupted (server restarted or task stalled)",
    base_dir: Path | str | None = None,
) -> int:
    """Mark stale or pre-restart orphaned `running` tasks as `failed` so UI/blackboard do not hang."""
    tdir = tasks_dir_path(base_dir)
    now = time.time()
    reaped = 0
    with _TERMINAL_REAP_LOCK:
        seen_terminal = dict(_TERMINAL_REAP_SEEN.get(tdir) or {})
    new_terminal: dict[str, float] = {}
    for tid, tpath, mtime in _iter_task_entries(tdir):
        age_sec = max(0.0, now - mtime)
        if _has_live_task_thread(tid):
            continue
        if seen_terminal.get(tid) == mtime:
            continue
        if max_age_seconds > 0 and (now - mtime) < max_age_seconds:
            continue
        try:
            peek = _read_json_unlocked(tpath)
            if not peek or peek.get("status") != "running":
                new_terminal[tid] = mtime
                continue
            if _has_live_task_owner(tid, peek, age_sec=age_sec):
                continue
            lpath = tdir / f".{tid}.lock"
            with file_flock(lpath):
                data = _read_json_unlocked(tpath)
                if not data or data.get("status") != "running":
                    new_terminal[tid] = mtime
                    continue
                if _has_live_task_owner(tid, data, age_sec=age_sec):
                    continue
                now_iso = _utc_now_iso()
                if _has_recoverable_task_result(data):
                    data["status"] = "completed"
                    phases = list(data.get("phases") or [])
                    if "COMPLETED" not in phases:
                        phases.append("COMPLETED")
                    data["phases"] = phases
                    data["recovered_from_orphan"] = True
                else:
                    data["status"] = "failed"
                    data["error"] = reason
                    if not data.get("errors"):
                        data["errors"] = [{"message": reason}]
                data["updated_at"] = now_iso
                data["updated_at_iso"] = now_iso
                _write_json_unlocked(tpath, data)
                reaped += 1
        except OSError:
            continue
    if new_terminal:
        with _TERMINAL_REAP_LOCK:
            bucket = _TERMINAL_REAP_SEEN.setdefault(tdir, {})
            if len(bucket) > 4096:
                bucket.clear()
            bucket.update(new_terminal)
    return reaped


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
                if data and data.get("status") == "running" and (now - st.st_mtime) < max(float(ttl_seconds), 1800.0):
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
