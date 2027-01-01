"""ChatGPT Codex OAuth ("Sign in with ChatGPT") & ~/.codex/auth.json importer.

Mirrors agy-byom's Codex OAuth flow:
  - Browser PKCE OAuth on 127.0.0.1:1455/auth/callback (works on Free/Plus/Pro)
  - 1-click import of existing Codex CLI login (~/.codex/auth.json)
  - Automatic access-token refresh before expiry / on upstream 401
  - Model catalog discovery via https://chatgpt.com/backend-api/codex/models
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import secrets
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from frostbyte.collab_blackboard import file_flock
from frostbyte.state_store import resolve_mitm_dir

from .config import (
    BYOMModelConfig,
    BYOMProviderConfig,
    load_byom_config,
    save_byom_config,
    validate_codex_base_url,
    validate_provider_base_url,
)
from .transport import open_provider_request

CHATGPT_AUTH_FILENAME = "byom_chatgpt_auth.json"
CHATGPT_QUOTA_FILENAME = "byom_chatgpt_quota.json"

CODEX_OAUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
CODEX_CALLBACK_HOST = "127.0.0.1"
CODEX_CALLBACK_PORT = 1455
CODEX_REDIRECT_URI = "http://localhost:1455/auth/callback"
DEFAULT_OPENAI_ISSUER = "https://auth.openai.com"
DEFAULT_CODEX_BASE_URL = "https://chatgpt.com/backend-api/codex"
DEFAULT_CHATGPT_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CODEX_CLI_VERSION = "0.177.3"
CODEX_ORIGINATOR = "codex_cli_rs"
CLOCK_SKEW_MS = 5 * 60 * 1000  # refresh 5 minutes before expiry


_STORE_LOCKS: dict[str, Any] = {}
_STORE_LOCKS_GUARD = threading.Lock()


@contextmanager
def _account_store_lock(path: Path):
    """Serialize account writes/refresh/logout across instances and processes.

    The persistent sidecar uses documented stdlib advisory locks: flock on
    POSIX and a one-byte msvcrt.locking lock on Windows. Never unlink the lock
    file (waiters must keep sharing the same inode). Unsupported platforms
    retain in-process synchronization; lock acquisition errors fail closed.
    """
    key = os.path.normcase(str(path.resolve()))
    with _STORE_LOCKS_GUARD:
        lock = _STORE_LOCKS.setdefault(key, threading.RLock())
    with lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_suffix(path.suffix + ".lock")
        if lock_path.is_symlink():
            raise ValueError("Refusing symlink account lock")
        with lock_path.open("a+b") as fh:
            if os.name == "nt":
                import msvcrt
                if fh.seek(0, os.SEEK_END) == 0:
                    fh.write(b"\0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            elif os.name == "posix":
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                elif os.name == "posix":
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _approved_endpoint(url: str, expected: str) -> str:
    clean = validate_provider_base_url(url, allow_http_local=False)
    parsed, approved = urllib.parse.urlparse(clean), urllib.parse.urlparse(expected)
    if (parsed.scheme.lower(), parsed.hostname, parsed.port or 443, parsed.path) != ("https", approved.hostname, 443, approved.path):
        raise ValueError(f"ChatGPT credentials require {expected}")
    return expected


def _b64url_no_pad(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def make_pkce_pair() -> tuple[str, str]:
    """Generate ``(verifier, s256_challenge)`` for OAuth 2.0 PKCE."""
    verifier = _b64url_no_pad(secrets.token_bytes(32))
    challenge = _b64url_no_pad(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def extract_openai_jwt_claims(token: str) -> dict[str, Any]:
    """Decode JWT payload for metadata only (email, plan, chatgpt_account_id, exp)."""
    parts = (token or "").strip().split(".")
    if len(parts) != 3:
        return {}
    payload_b64 = parts[1]
    pad = "=" * ((4 - len(payload_b64) % 4) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload_b64 + pad)
        doc = json.loads(raw.decode("utf-8", errors="replace"))
    except Exception:
        return {}
    if not isinstance(doc, dict):
        return {}
    auth_ns = doc.get("https://api.openai.com/auth") or {}
    profile_ns = doc.get("https://api.openai.com/profile") or {}
    if not isinstance(auth_ns, dict):
        auth_ns = {}
    if not isinstance(profile_ns, dict):
        profile_ns = {}
    return {
        "sub": str(doc.get("sub") or ""),
        "email": str(doc.get("email") or profile_ns.get("email") or ""),
        "name": str(doc.get("name") or profile_ns.get("name") or ""),
        "chatgpt_account_id": str(auth_ns.get("chatgpt_account_id") or ""),
        "plan_type": str(auth_ns.get("chatgpt_plan_type") or ""),
        "exp": int(doc.get("exp") or 0),
    }


def apply_codex_headers(headers: dict[str, str], account_id: str = "", session_id: str = "") -> dict[str, str]:
    """Stamp headers expected by the ChatGPT Codex backend."""
    headers["originator"] = CODEX_ORIGINATOR
    headers["User-Agent"] = f"{CODEX_ORIGINATOR}/{CODEX_CLI_VERSION}"
    headers["version"] = CODEX_CLI_VERSION
    if session_id:
        headers["session_id"] = session_id
    if account_id:
        headers["ChatGPT-Account-ID"] = account_id
    return headers


def _epoch_to_iso_utc(ts: int | float) -> str:
    if not ts or ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return ""


def _build_quota_window(
    raw: dict[str, Any] | None,
    *,
    default_label: str,
    now_ts: int,
) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    used_raw = raw.get("used_percent")
    if used_raw is None:
        return None
    try:
        used_pct = max(0.0, min(100.0, float(used_raw)))
    except (TypeError, ValueError):
        return None
    rem_pct = round(max(0.0, 100.0 - used_pct), 2)
    rem_frac = round(rem_pct / 100.0, 4)
    win_sec = int(raw.get("limit_window_seconds") or 0)
    reset_at = int(raw.get("reset_at") or 0)
    reset_after = int(raw.get("reset_after_seconds") or 0)
    if reset_at > 0 and reset_after <= 0:
        reset_after = max(0, reset_at - now_ts)
    elif reset_after > 0 and reset_at <= 0:
        reset_at = now_ts + reset_after
    label = default_label
    if win_sec >= 86400 * 5:
        label = "Weekly"
    elif win_sec > 0 and win_sec <= 86400:
        hrs = max(1, round(win_sec / 3600))
        label = f"{hrs}-Hour"
    return {
        "label": label,
        "used_percent": round(used_pct, 2),
        "remaining_percent": rem_pct,
        "remaining_fraction": rem_frac,
        "limit_window_seconds": win_sec,
        "reset_after_seconds": max(0, reset_after),
        "reset_at": reset_at,
        "reset_time_iso": _epoch_to_iso_utc(reset_at),
    }


def parse_chatgpt_quota(doc: Any, *, now_ts: int | None = None) -> dict[str, Any]:
    """Normalize ``chatgpt.com/backend-api/wham/usage`` payload into 5-hour & weekly quota."""
    now = int(now_ts if now_ts is not None else time.time())
    if not isinstance(doc, dict):
        doc = {}
    rl = doc.get("rate_limit") if isinstance(doc.get("rate_limit"), dict) else {}
    primary = _build_quota_window(rl.get("primary_window"), default_label="5-Hour", now_ts=now)
    secondary = _build_quota_window(rl.get("secondary_window"), default_label="Weekly", now_ts=now)
    credits_raw = doc.get("credits") if isinstance(doc.get("credits"), dict) else {}
    return {
        "fetched_at": now,
        "source": "wham/usage",
        "email": str(doc.get("email") or ""),
        "plan_type": str(doc.get("plan_type") or ""),
        "allowed": bool(rl.get("allowed", True)),
        "limit_reached": bool(rl.get("limit_reached", False)),
        "primary": primary,
        "secondary": secondary,
        "credits": {
            "has_credits": bool(credits_raw.get("has_credits", False)),
            "unlimited": bool(credits_raw.get("unlimited", False)),
            "balance": credits_raw.get("balance"),
        },
    }


def parse_codex_quota_headers(
    headers: Any,
    existing: dict[str, Any] | None = None,
    *,
    now_ts: int | None = None,
) -> dict[str, Any] | None:
    """Extract live ``x-codex-primary-*`` / ``x-codex-secondary-*`` headers if present."""
    if headers is None:
        return None
    hmap: dict[str, str] = {}
    try:
        items = headers.items() if hasattr(headers, "items") else []
        for k, v in items:
            kl = str(k).strip().lower()
            if kl.startswith("x-codex-"):
                hmap[kl] = str(v).strip()
    except Exception:
        return None
    if not hmap:
        return None

    now = int(now_ts if now_ts is not None else time.time())

    def _from_prefix(prefix: str, default_label: str) -> dict[str, Any] | None:
        used_s = hmap.get(f"x-codex-{prefix}-used-percent")
        if used_s is None:
            return None
        raw_w: dict[str, Any] = {"used_percent": used_s}
        win_min = hmap.get(f"x-codex-{prefix}-window-minutes")
        if win_min:
            try:
                raw_w["limit_window_seconds"] = int(float(win_min) * 60)
            except ValueError:
                pass
        reset_after = hmap.get(f"x-codex-{prefix}-reset-after-seconds")
        if reset_after:
            try:
                raw_w["reset_after_seconds"] = int(float(reset_after))
            except ValueError:
                pass
        reset_at = hmap.get(f"x-codex-{prefix}-reset-at")
        if reset_at:
            try:
                raw_w["reset_at"] = int(float(reset_at))
            except ValueError:
                pass
        return _build_quota_window(raw_w, default_label=default_label, now_ts=now)

    prim = _from_prefix("primary", "5-Hour")
    sec = _from_prefix("secondary", "Weekly")
    if prim is None and sec is None:
        return None

    base = dict(existing) if isinstance(existing, dict) else {
        "email": "",
        "plan_type": "",
        "allowed": True,
        "limit_reached": False,
        "primary": None,
        "secondary": None,
        "credits": {"has_credits": False, "unlimited": False, "balance": None},
    }
    if prim is not None:
        base["primary"] = prim
    if sec is not None:
        base["secondary"] = sec
    p_rem = (base.get("primary") or {}).get("remaining_percent", 100.0)
    s_rem = (base.get("secondary") or {}).get("remaining_percent", 100.0)
    base["limit_reached"] = bool(p_rem <= 0 or s_rem <= 0)
    base["allowed"] = not base["limit_reached"]
    base["fetched_at"] = now
    base["source"] = "codex-headers"
    return base


def _refresh_window_countdowns(quota: dict[str, Any], *, now_ts: int | None = None) -> dict[str, Any]:
    """Recompute ``reset_after_seconds`` against current wall clock."""
    now = int(now_ts if now_ts is not None else time.time())
    out = dict(quota)
    for key in ("primary", "secondary"):
        win = out.get(key)
        if isinstance(win, dict):
            wcopy = dict(win)
            reset_at = int(wcopy.get("reset_at") or 0)
            if reset_at > 0:
                wcopy["reset_after_seconds"] = max(0, reset_at - now)
                if not wcopy.get("reset_time_iso"):
                    wcopy["reset_time_iso"] = _epoch_to_iso_utc(reset_at)
            out[key] = wcopy
    return out


def _parse_reasoning_efforts(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        val = ""
        if isinstance(item, str):
            val = item.strip().lower()
        elif isinstance(item, dict):
            val = str(item.get("effort") or "").strip().lower()
        if val and val not in out:
            out.append(val)
    return out


def parse_chatgpt_models(doc: Any) -> list[dict[str, Any]]:
    """Normalize ChatGPT Codex ``/models`` or OpenAI ``/v1/models`` response."""
    if not isinstance(doc, dict):
        return []
    seen: set[str] = set()
    out: list[dict[str, Any]] = []

    for m in doc.get("models") or []:
        if not isinstance(m, dict):
            continue
        vis = str(m.get("visibility") or "").strip().lower()
        if vis in {"hide", "hidden"}:
            continue
        mid = str(m.get("slug") or m.get("id") or "").strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        name = str(m.get("display_name") or m.get("name") or mid).strip()
        ctx = int(m.get("context_window") or 200000)
        max_out = int(m.get("max_output_tokens") or m.get("max_tokens") or 65536)
        efforts = _parse_reasoning_efforts(m.get("supported_reasoning_efforts"))
        if not efforts:
            efforts = _parse_reasoning_efforts(m.get("supported_reasoning_levels"))
        default_effort = str(m.get("default_reasoning_level") or "").strip().lower()
        reasoning = bool(efforts or default_effort)
        if not default_effort and efforts:
            default_effort = efforts[-1]
        modalities = [str(x).strip().lower() for x in (m.get("input_modalities") or [])]
        supports_images = ("image" in modalities) if modalities else True
        out.append({
            "id": mid,
            "name": name,
            "context_window": max(1024, ctx),
            "max_tokens": max(256, max_out),
            "reasoning": reasoning,
            "thinking_efforts": efforts,
            "default_thinking_level": default_effort or "high",
            "supports_images": supports_images,
        })

    for m in doc.get("data") or []:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "").strip()
        low = mid.lower()
        if not mid or mid in seen:
            continue
        if not (low.startswith("gpt-") or low.startswith("o3") or low.startswith("o4") or "codex" in low):
            continue
        seen.add(mid)
        name = str(m.get("display_name") or m.get("name") or mid).strip()
        out.append({
            "id": mid,
            "name": name,
            "context_window": 200000,
            "max_tokens": 65536,
            "reasoning": True,
            "thinking_efforts": ["low", "medium", "high"],
            "default_thinking_level": "high",
            "supports_images": True,
        })

    return out


@dataclass
class ChatGPTAccount:
    id: str
    email: str = ""
    name: str = ""
    subject: str = ""
    chatgpt_account_id: str = ""
    plan_type: str = ""
    access_token: str = ""
    refresh_token: str = ""
    expires_at_ms: int = 0
    updated_at: float = field(default_factory=time.time)
    enabled: bool = True
    cooldown_until: float = 0.0
    cooldown_reason: str = ""
    last_used_at: float = 0.0
    supported_models: list[str] = field(default_factory=list)

    def is_in_cooldown(self, now: float | None = None) -> bool:
        t = time.time() if now is None else float(now)
        return self.cooldown_until > t

    def summary(self) -> dict[str, Any]:
        now = time.time()
        in_cd = self.is_in_cooldown(now)
        return {
            "id": self.id,
            "email": self.email,
            "name": self.name,
            "chatgpt_account_id": self.chatgpt_account_id,
            "plan_type": self.plan_type or "chatgpt",
            "expires_at_ms": self.expires_at_ms,
            "has_refresh_token": bool(self.refresh_token),
            "updated_at": self.updated_at,
            "enabled": self.enabled,
            "in_cooldown": in_cd,
            "cooldown_until": self.cooldown_until if in_cd else 0.0,
            "cooldown_remaining_sec": max(0, int(self.cooldown_until - now)) if in_cd else 0,
            "cooldown_reason": self.cooldown_reason if in_cd else "",
            "last_used_at": self.last_used_at,
            "supported_models": list(self.supported_models),
            "model_count": len(self.supported_models),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "email": self.email,
            "name": self.name,
            "subject": self.subject,
            "chatgpt_account_id": self.chatgpt_account_id,
            "plan_type": self.plan_type,
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at_ms": self.expires_at_ms,
            "updated_at": self.updated_at,
            "enabled": self.enabled,
            "cooldown_until": self.cooldown_until,
            "cooldown_reason": self.cooldown_reason,
            "last_used_at": self.last_used_at,
            "supported_models": list(self.supported_models),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ChatGPTAccount":
        raw_models = raw.get("supported_models") or []
        supported_models = (
            [str(m).strip() for m in raw_models if str(m).strip()]
            if isinstance(raw_models, list)
            else []
        )
        return cls(
            id=str(raw.get("id") or "chatgpt-codex"),
            email=str(raw.get("email") or ""),
            name=str(raw.get("name") or ""),
            subject=str(raw.get("subject") or ""),
            chatgpt_account_id=str(raw.get("chatgpt_account_id") or ""),
            plan_type=str(raw.get("plan_type") or ""),
            access_token=str(raw.get("access_token") or ""),
            refresh_token=str(raw.get("refresh_token") or ""),
            expires_at_ms=int(raw.get("expires_at_ms") or 0),
            updated_at=float(raw.get("updated_at") or 0.0),
            enabled=bool(raw.get("enabled", True)),
            cooldown_until=float(raw.get("cooldown_until") or 0.0),
            cooldown_reason=str(raw.get("cooldown_reason") or ""),
            last_used_at=float(raw.get("last_used_at") or 0.0),
            supported_models=supported_models,
        )


def _discover_oidc_endpoints(issuer: str = DEFAULT_OPENAI_ISSUER, timeout: float = 8.0) -> tuple[str, str]:
    base = _approved_endpoint(issuer, DEFAULT_OPENAI_ISSUER)
    default_auth = f"{base}/oauth/authorize"
    default_token = f"{base}/oauth/token"
    try:
        req = urllib.request.Request(
            f"{base}/.well-known/openid-configuration",
            headers={"Accept": "application/json"},
            method="GET",
        )
        with open_provider_request(req, timeout=timeout) as resp:
            doc = json.loads(resp.read(256 * 1024).decode("utf-8", errors="replace"))
        auth_ep = str(doc.get("authorization_endpoint") or default_auth).strip()
        tok_ep = str(doc.get("token_endpoint") or default_token).strip()
        return (
            _approved_endpoint(auth_ep, default_auth),
            _approved_endpoint(tok_ep, default_token),
        )
    except Exception:
        return default_auth, default_token


def _post_form_json(url: str, form: dict[str, str], timeout: float = 15.0) -> dict[str, Any]:
    url = _approved_endpoint(url, f"{DEFAULT_OPENAI_ISSUER}/oauth/token")
    encoded = urllib.parse.urlencode(form).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=encoded,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with open_provider_request(req, timeout=timeout) as resp:
            raw = resp.read(512 * 1024).decode("utf-8", errors="replace")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read(1024).decode("utf-8", errors="replace")
        except Exception:
            pass
        raise RuntimeError(f"OAuth token exchange HTTP {exc.code}: {body[:200]}") from exc


class ChatGPTAuthManager:
    """Manages ChatGPT Codex OAuth login, token persistence, refresh, and model discovery."""

    def __init__(
        self,
        mitm_dir: Path | None = None,
        *,
        issuer: str = DEFAULT_OPENAI_ISSUER,
        codex_base_url: str = DEFAULT_CODEX_BASE_URL,
    ) -> None:
        self.mitm_dir = Path(mitm_dir) if mitm_dir is not None else resolve_mitm_dir()
        self.issuer = _approved_endpoint(issuer, DEFAULT_OPENAI_ISSUER)
        self.codex_base_url = validate_codex_base_url(codex_base_url)
        self._lock = threading.Lock()
        self._login_in_progress = False
        self._login_url = ""
        self._last_error = ""
        self._callback_server: ThreadingHTTPServer | None = None
        self._sticky_sessions: dict[str, str] = {}

    @property
    def store_path(self) -> Path:
        return self.mitm_dir / CHATGPT_AUTH_FILENAME

    def _load_pool_doc(self) -> dict[str, Any]:
        path = self.store_path
        default = {"version": 2, "pool_mode": "priority", "rr_index": 0, "accounts": []}
        if not path.is_file():
            return default
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default
        if not isinstance(doc, dict):
            return default
        if isinstance(doc.get("accounts"), list):
            mode = str(doc.get("pool_mode") or "priority").strip().lower()
            if mode not in {"priority", "round_robin"}:
                mode = "priority"
            accounts = [
                a for a in doc.get("accounts", [])
                if isinstance(a, dict) and str(a.get("access_token") or "").strip()
            ]
            return {
                "version": 2,
                "pool_mode": mode,
                "rr_index": max(0, int(doc.get("rr_index") or 0)),
                "accounts": accounts,
            }
        # Legacy v1 single-account format
        if doc.get("access_token"):
            return {
                "version": 2,
                "pool_mode": "priority",
                "rr_index": 0,
                "accounts": [doc],
            }
        return default

    def _save_pool_doc_unlocked(self, doc: dict[str, Any]) -> None:
        self.mitm_dir.mkdir(parents=True, exist_ok=True)
        if self.store_path.is_symlink():
            raise ValueError("Refusing symlink ChatGPT account store")
        path = self.store_path
        payload = json.dumps(doc, indent=2, ensure_ascii=False)
        fd, tmp_name = tempfile.mkstemp(prefix=".byom_cgpt_", suffix=".tmp", dir=str(self.mitm_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            for attempt in range(4):
                try:
                    os.replace(tmp_name, path)
                    break
                except PermissionError as exc:
                    # Windows can block replacement while another reader has the file open.
                    if getattr(exc, "winerror", None) not in {5, 32, 33} or attempt == 3:
                        raise
                    time.sleep(0.01 * (attempt + 1))
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def list_accounts(self) -> list[ChatGPTAccount]:
        doc = self._load_pool_doc()
        return [ChatGPTAccount.from_dict(a) for a in doc["accounts"]]

    @property
    def pool_mode(self) -> str:
        return str(self._load_pool_doc().get("pool_mode") or "priority")

    def set_pool_mode(self, mode: str) -> str:
        clean = (mode or "priority").strip().lower().replace("-", "_")
        if clean not in {"priority", "round_robin"}:
            raise ValueError(f"Unsupported pool_mode: {mode!r} (expected 'priority' or 'round_robin')")
        with _account_store_lock(self.store_path):
            doc = self._load_pool_doc()
            doc["pool_mode"] = clean
            self._save_pool_doc_unlocked(doc)
        return clean

    def load_account(self, account_id: str = "") -> ChatGPTAccount | None:
        accounts = self.list_accounts()
        if not accounts:
            return None
        if account_id:
            for acc in accounts:
                if acc.id == account_id:
                    return acc
            return None
        now = time.time()
        for acc in accounts:
            if acc.enabled and not acc.is_in_cooldown(now):
                return acc
        for acc in accounts:
            if acc.enabled:
                return acc
        return accounts[0]

    def save_account(self, account: ChatGPTAccount) -> None:
        with _account_store_lock(self.store_path):
            self._save_account_unlocked(account)

    def _save_account_unlocked(self, account: ChatGPTAccount) -> None:
        doc = self._load_pool_doc()
        existing = [ChatGPTAccount.from_dict(a) for a in doc["accounts"]]
        replaced = False
        new_list: list[dict[str, Any]] = []
        for cur in existing:
            same = (
                cur.id == account.id
                or (bool(account.subject) and cur.subject == account.subject)
                or (bool(account.email) and cur.email.lower() == account.email.lower()
                    and cur.chatgpt_account_id == account.chatgpt_account_id)
            )
            if same and not replaced:
                # Preserve existing id and discovered model catalog on token refresh / re-login
                merged = ChatGPTAccount.from_dict(account.to_dict())
                merged.id = cur.id if not account.id else account.id
                if not merged.supported_models and cur.supported_models:
                    merged.supported_models = list(cur.supported_models)
                new_list.append(merged.to_dict())
                replaced = True
            elif not same:
                new_list.append(cur.to_dict())
        if not replaced:
            new_list.append(account.to_dict())
        doc["accounts"] = new_list
        self._save_pool_doc_unlocked(doc)

    @staticmethod
    def _filter_accounts_for_model(
        all_accounts: list[ChatGPTAccount],
        candidates: list[ChatGPTAccount],
        model: str,
    ) -> list[ChatGPTAccount]:
        """Filter *candidates* to accounts compatible with *model*.

        Accounts that explicitly list *model* in ``supported_models`` take precedence,
        followed by accounts with unknown/unfetched capabilities. If another enabled
        account in the pool explicitly supports *model* while all remaining candidates
        explicitly exclude it, returns ``[]`` so callers do not send a Plus-only model
        to a Free account. When no enabled account lists *model* (e.g. stale catalog
        or brand-new slug), falls back to *candidates*.
        """
        req_model = (model or "").strip().lower()
        if not req_model or not candidates:
            return list(candidates)

        explicit_avail = [
            a for a in candidates
            if a.supported_models and req_model in {m.strip().lower() for m in a.supported_models}
        ]
        if explicit_avail:
            return explicit_avail

        unknown_avail = [a for a in candidates if not a.supported_models]
        if unknown_avail:
            return unknown_avail

        explicit_in_pool = any(
            a.enabled and a.supported_models and req_model in {m.strip().lower() for m in a.supported_models}
            for a in all_accounts
        )
        if explicit_in_pool:
            return []
        return list(candidates)

    def select_account(
        self,
        *,
        session_key: str = "",
        exclude_ids: set[str] | None = None,
        model: str = "",
    ) -> ChatGPTAccount | None:
        """Select an enabled non-cooldown account using sticky session + pool mode."""
        excluded = exclude_ids or set()
        req_model = (model or "").strip().lower()
        sticky_key = f"{session_key}::{req_model}" if (session_key and req_model) else session_key
        now = time.time()
        with _account_store_lock(self.store_path), self._lock:
            doc = self._load_pool_doc()
            accounts = [ChatGPTAccount.from_dict(a) for a in doc["accounts"]]
            available = [
                a for a in accounts
                if a.enabled and not a.is_in_cooldown(now) and a.id not in excluded
            ]
            if req_model:
                available = self._filter_accounts_for_model(accounts, available, req_model)
            if not available:
                return None

            chosen: ChatGPTAccount | None = None
            if sticky_key:
                pinned_id = self._sticky_sessions.get(sticky_key)
                if pinned_id:
                    for acc in available:
                        if acc.id == pinned_id:
                            chosen = acc
                            break

            if chosen is None:
                mode = doc.get("pool_mode", "priority")
                if mode == "round_robin":
                    rr = int(doc.get("rr_index") or 0)
                    chosen = available[rr % len(available)]
                    doc["rr_index"] = (rr + 1) % max(1, len(accounts))
                else:
                    chosen = available[0]

            chosen.last_used_at = now
            for item in doc["accounts"]:
                if item.get("id") == chosen.id:
                    item["last_used_at"] = now
                    break
            self._save_pool_doc_unlocked(doc)

            if sticky_key:
                if len(self._sticky_sessions) >= 512:
                    self._sticky_sessions.pop(next(iter(self._sticky_sessions)))
                self._sticky_sessions[sticky_key] = chosen.id
            return chosen

    def mark_account_cooldown(
        self,
        account_id: str,
        *,
        duration_sec: float = 60.0,
        reason: str = "rate_limited",
    ) -> bool:
        """Put a specific pool account into temporary cooldown and clear its sticky pins."""
        until = time.time() + max(1.0, float(duration_sec))
        found = False
        with _account_store_lock(self.store_path), self._lock:
            doc = self._load_pool_doc()
            for item in doc["accounts"]:
                if item.get("id") == account_id:
                    item["cooldown_until"] = until
                    item["cooldown_reason"] = str(reason or "rate_limited")[:120]
                    found = True
                    break
            if found:
                self._save_pool_doc_unlocked(doc)
                stale_keys = [k for k, v in self._sticky_sessions.items() if v == account_id]
                for k in stale_keys:
                    self._sticky_sessions.pop(k, None)
        return found

    def has_available_account(
        self,
        *,
        exclude_ids: set[str] | None = None,
        model: str = "",
    ) -> bool:
        excluded = exclude_ids or set()
        now = time.time()
        accounts = self.list_accounts()
        available = [
            a for a in accounts
            if a.enabled and not a.is_in_cooldown(now) and a.id not in excluded
        ]
        if model:
            available = self._filter_accounts_for_model(accounts, available, model)
        return bool(available)

    def is_account_pool_cooldown(
        self,
        *,
        exclude_ids: set[str] | None = None,
        model: str = "",
    ) -> bool:
        """Return True when a multi-account pool still has another account to fail over to."""
        enabled = [a for a in self.list_accounts() if a.enabled]
        if len(enabled) < 2:
            return False
        return self.has_available_account(exclude_ids=exclude_ids, model=model)

    def set_account_enabled(self, account_id: str, enabled: bool) -> bool:
        with _account_store_lock(self.store_path), self._lock:
            doc = self._load_pool_doc()
            for item in doc["accounts"]:
                if item.get("id") == account_id:
                    item["enabled"] = bool(enabled)
                    self._save_pool_doc_unlocked(doc)
                    if not enabled:
                        for k in [k for k, v in self._sticky_sessions.items() if v == account_id]:
                            self._sticky_sessions.pop(k, None)
                    return True
        return False

    def reorder_accounts(self, account_ids: list[str]) -> list[str]:
        with _account_store_lock(self.store_path), self._lock:
            doc = self._load_pool_doc()
            by_id = {str(a.get("id")): a for a in doc["accounts"]}
            ordered: list[dict[str, Any]] = []
            seen: set[str] = set()
            for aid in account_ids:
                if aid in by_id and aid not in seen:
                    ordered.append(by_id[aid])
                    seen.add(aid)
            for a in doc["accounts"]:
                aid = str(a.get("id"))
                if aid not in seen:
                    ordered.append(a)
                    seen.add(aid)
            doc["accounts"] = ordered
            self._save_pool_doc_unlocked(doc)
            self._sticky_sessions.clear()
            return [str(a.get("id")) for a in ordered]

    def reset_account_cooldown(self, account_id: str = "") -> int:
        reset_count = 0
        with _account_store_lock(self.store_path):
            doc = self._load_pool_doc()
            for item in doc["accounts"]:
                if not account_id or item.get("id") == account_id:
                    if float(item.get("cooldown_until") or 0.0) > 0:
                        item["cooldown_until"] = 0.0
                        item["cooldown_reason"] = ""
                        reset_count += 1
            if reset_count:
                self._save_pool_doc_unlocked(doc)
        return reset_count

    def remove_account(self, account_id: str) -> bool:
        with _account_store_lock(self.store_path), self._lock:
            doc = self._load_pool_doc()
            before = len(doc["accounts"])
            doc["accounts"] = [a for a in doc["accounts"] if a.get("id") != account_id]
            if len(doc["accounts"]) == before:
                return False
            for k in [k for k, v in self._sticky_sessions.items() if v == account_id]:
                self._sticky_sessions.pop(k, None)
            if doc["accounts"]:
                self._save_pool_doc_unlocked(doc)
            else:
                for p in (self.store_path, self.quota_cache_path):
                    try:
                        if p.exists():
                            p.unlink()
                    except OSError:
                        pass
            return True

    def logout(self, account_id: str = "") -> None:
        if account_id:
            self.remove_account(account_id)
            return
        with _account_store_lock(self.store_path), self._lock:
            self._last_error = ""
            self._sticky_sessions.clear()
            for p in (self.store_path, self.quota_cache_path):
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass

    @property
    def quota_cache_path(self) -> Path:
        return self.mitm_dir / CHATGPT_QUOTA_FILENAME

    def load_cached_quota(self) -> dict[str, Any] | None:
        path = self.quota_cache_path
        if not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(raw, dict):
            return None
        return _refresh_window_countdowns(raw)

    def save_cached_quota(self, quota: dict[str, Any]) -> None:
        with file_flock(self.quota_cache_path.with_suffix(".lock")):
            existing = self.load_cached_quota()
            if isinstance(existing, dict):
                ex_ts = float(existing.get("fetched_at") or 0)
                new_ts = float(quota.get("fetched_at") or 0)
                ex_email = str(existing.get("email") or "").strip().lower()
                new_email = str(quota.get("email") or "").strip().lower()
                ex_plan = str(existing.get("plan_type") or "").strip().lower()
                new_plan = str(quota.get("plan_type") or "").strip().lower()
                same_acct = (
                    (not ex_email or not new_email or ex_email == new_email)
                    and (not ex_plan or not new_plan or ex_plan == new_plan)
                )
                if same_acct and ex_ts > 0 and new_ts > 0 and new_ts < ex_ts:
                    return
            self.mitm_dir.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(quota, ensure_ascii=False, indent=2) + "\n"
            fd, tmp = tempfile.mkstemp(prefix=".byom_cgpt_quota_", suffix=".tmp", dir=str(self.mitm_dir))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                os.replace(tmp, self.quota_cache_path)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            try:
                from frostbyte.quota_tracker import sync_codex_quota_from_byom

                sync_codex_quota_from_byom(self.mitm_dir, quota, force_overwrite=True)
            except Exception:
                pass
    def update_quota_from_headers(self, headers: Any) -> dict[str, Any] | None:
        existing = self.load_cached_quota()
        updated = parse_codex_quota_headers(headers, existing=existing)
        if updated is not None:
            try:
                self.save_cached_quota(updated)
            except Exception:
                pass
        return updated

    def status(self) -> dict[str, Any]:
        doc = self._load_pool_doc()
        accounts = [ChatGPTAccount.from_dict(a) for a in doc["accounts"]]
        acc = self.load_account()
        quota = self.load_cached_quota() if acc is not None else None
        now = time.time()
        available_count = sum(1 for a in accounts if a.enabled and not a.is_in_cooldown(now))
        with self._lock:
            return {
                "connected": acc is not None,
                "account": acc.summary() if acc else None,
                "pool_mode": doc.get("pool_mode", "priority"),
                "accounts": [a.summary() for a in accounts],
                "account_count": len(accounts),
                "available_count": available_count,
                "quota": quota,
                "login_in_progress": self._login_in_progress,
                "login_url": self._login_url if self._login_in_progress else "",
                "last_error": self._last_error,
            }

    def _build_account_from_tokens(
        self,
        *,
        access_token: str,
        refresh_token: str = "",
        id_token: str = "",
        account_id: str = "",
        expires_in: int = 0,
    ) -> ChatGPTAccount:
        claims = extract_openai_jwt_claims(access_token)
        id_claims = extract_openai_jwt_claims(id_token)
        subject = claims.get("sub") or id_claims.get("sub") or ""
        email = claims.get("email") or id_claims.get("email") or ""
        name = claims.get("name") or id_claims.get("name") or ""
        cgpt_acc = account_id or claims.get("chatgpt_account_id") or id_claims.get("chatgpt_account_id") or ""
        plan = claims.get("plan_type") or id_claims.get("plan_type") or ""
        now_ms = int(time.time() * 1000)
        exp_unix = claims.get("exp") or id_claims.get("exp") or 0
        if exp_unix > 0:
            expires_at_ms = int(exp_unix) * 1000
        elif expires_in > 0:
            expires_at_ms = now_ms + int(expires_in) * 1000
        else:
            expires_at_ms = now_ms + 55 * 60 * 1000
        hash_key = subject or cgpt_acc or email or access_token
        short_id = hashlib.sha256(hash_key.encode("utf-8")).hexdigest()[:10]
        return ChatGPTAccount(
            id=f"chatgpt-codex-{short_id}",
            email=email,
            name=name,
            subject=subject,
            chatgpt_account_id=cgpt_acc,
            plan_type=plan,
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at_ms=expires_at_ms,
            updated_at=time.time(),
        )

    def import_codex_auth_file(self, path: Path | None = None) -> ChatGPTAccount:
        """Import an existing Codex CLI login from ``~/.codex/auth.json``."""
        target = path if path is not None else (Path.home() / ".codex" / "auth.json")
        if not target.exists():
            raise FileNotFoundError(
                f"Tidak ditemukan login Codex CLI di {target}. Jalankan `codex login` atau klik Sign in with ChatGPT."
            )
        if target.is_symlink():
            raise ValueError(f"Refusing symlink Codex auth file: {target}")
        if not target.is_file() or target.stat().st_size > 1024 * 1024:
            raise ValueError(f"Unexpected Codex auth file: {target}")
        doc = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            raise ValueError("Invalid JSON in ~/.codex/auth.json")
        tokens = doc.get("tokens") if isinstance(doc.get("tokens"), dict) else {}
        access_token = str(tokens.get("access_token") or doc.get("access_token") or "").strip()
        refresh_token = str(tokens.get("refresh_token") or doc.get("refresh_token") or "").strip()
        id_token = str(tokens.get("id_token") or doc.get("id_token") or "").strip()
        account_id = str(tokens.get("account_id") or doc.get("account_id") or "").strip()
        if not access_token:
            if str(doc.get("OPENAI_API_KEY") or "").strip():
                raise ValueError(
                    "File ~/.codex/auth.json memakai mode OPENAI_API_KEY (bukan ChatGPT OAuth). Klik Sign in with ChatGPT."
                )
            raise ValueError("Tidak ada ChatGPT OAuth access_token di ~/.codex/auth.json.")
        acc = self._build_account_from_tokens(
            access_token=access_token,
            refresh_token=refresh_token,
            id_token=id_token,
            account_id=account_id,
        )
        self.save_account(acc)
        with self._lock:
            self._last_error = ""
        return acc

    def get_valid_token(
        self,
        *,
        force_refresh: bool = False,
        account_id: str = "",
        session_key: str = "",
        exclude_ids: set[str] | None = None,
        model: str = "",
    ) -> tuple[str, str]:
        """Return ``(access_token, chatgpt_account_id)``, refreshing if near expiry."""
        token, cgpt_id, _acc_id = self.get_valid_token_with_account(
            force_refresh=force_refresh,
            account_id=account_id,
            session_key=session_key,
            exclude_ids=exclude_ids,
            model=model,
        )
        return token, cgpt_id

    def get_valid_token_with_account(
        self,
        *,
        force_refresh: bool = False,
        account_id: str = "",
        session_key: str = "",
        exclude_ids: set[str] | None = None,
        model: str = "",
    ) -> tuple[str, str, str]:
        """Return ``(access_token, chatgpt_account_id, pool_account_id)`` with pool selection."""
        target_id = account_id
        if not target_id:
            selected = self.select_account(
                session_key=session_key,
                exclude_ids=exclude_ids,
                model=model,
            )
            if selected is not None:
                target_id = selected.id
            elif model:
                excluded = exclude_ids or set()
                all_accs = self.list_accounts()
                enabled_non_excl = [a for a in all_accs if a.enabled and a.id not in excluded]
                compat = self._filter_accounts_for_model(all_accs, enabled_non_excl, model)
                if compat:
                    target_id = compat[0].id
                elif excluded:
                    raise RuntimeError(f"No remaining ChatGPT account supports model '{model}'.")
        observed = self.load_account(target_id)
        with _account_store_lock(self.store_path):
            # Another instance/process may already have rotated this token.
            acc = self.load_account(target_id)
            if force_refresh and observed is not None and acc is not None and acc.to_dict() != observed.to_dict():
                force_refresh = False
            if acc is None or not acc.access_token:
                raise RuntimeError("ChatGPT account not connected. Sign in with ChatGPT in BYOM Studio.")
            now_ms = int(time.time() * 1000)
            needs_refresh = force_refresh or (acc.expires_at_ms > 0 and now_ms + CLOCK_SKEW_MS >= acc.expires_at_ms)
            if not needs_refresh:
                return acc.access_token, acc.chatgpt_account_id, acc.id
            if not acc.refresh_token:
                if force_refresh:
                    raise RuntimeError("ChatGPT token expired and no refresh_token available. Please sign in again.")
                return acc.access_token, acc.chatgpt_account_id, acc.id
            _, token_ep = _discover_oidc_endpoints(self.issuer)
            tok = _post_form_json(
                token_ep,
                {
                    "grant_type": "refresh_token",
                    "client_id": CODEX_OAUTH_CLIENT_ID,
                    "refresh_token": acc.refresh_token,
                },
            )
            new_access = str(tok.get("access_token") or "").strip()
            if not new_access:
                raise RuntimeError("ChatGPT refresh response missing access_token")
            new_refresh = str(tok.get("refresh_token") or acc.refresh_token).strip()
            new_id = str(tok.get("id_token") or "").strip()
            expires_in = int(tok.get("expires_in") or 0)
            updated = self._build_account_from_tokens(
                access_token=new_access,
                refresh_token=new_refresh,
                id_token=new_id,
                account_id=acc.chatgpt_account_id,
                expires_in=expires_in,
            )
            updated.id = acc.id
            updated.enabled = acc.enabled
            updated.cooldown_until = acc.cooldown_until
            updated.cooldown_reason = acc.cooldown_reason
            updated.last_used_at = acc.last_used_at
            updated.supported_models = list(acc.supported_models)
            self._save_account_unlocked(updated)
            return updated.access_token, updated.chatgpt_account_id, updated.id

    def start_browser_login(self, *, open_browser: bool = True, timeout_sec: float = 300.0) -> dict[str, Any]:
        """Start browser PKCE OAuth flow on ``127.0.0.1:1455/auth/callback``."""
        with self._lock:
            if self._login_in_progress and self._login_url:
                return {"ok": True, "login_url": self._login_url, "already_in_progress": True}

        auth_ep, token_ep = _discover_oidc_endpoints(self.issuer)
        verifier, challenge = make_pkce_pair()
        state = _b64url_no_pad(secrets.token_bytes(24))
        params = {
            "client_id": CODEX_OAUTH_CLIENT_ID,
            "response_type": "code",
            "redirect_uri": CODEX_REDIRECT_URI,
            "scope": "openid profile email offline_access",
            "state": state,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
            "id_token_add_organizations": "true",
            "codex_cli_simplified_flow": "true",
            "originator": CODEX_ORIGINATOR,
        }
        login_url = f"{auth_ep}?{urllib.parse.urlencode(params)}"
        done_evt = threading.Event()
        manager = self

        class _CallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_html(self, status: int, title: str, message: str) -> None:
                body = (
                    "<!doctype html><html><head><meta charset='utf-8'>"
                    f"<title>{html.escape(title)}</title>"
                    "<style>body{font-family:system-ui,sans-serif;background:#0b1220;color:#e2e8f0;"
                    "display:grid;place-items:center;min-height:100vh;margin:0}"
                    ".box{max-width:460px;padding:28px;border-radius:12px;background:#111a2e;"
                    "border:1px solid #24324d;text-align:center}h2{margin:0 0 10px}p{color:#94a3b8;line-height:1.5}</style>"
                    f"</head><body><div class='box'><h2>{html.escape(title)}</h2>"
                    f"<p>{html.escape(message)}</p></div></body></html>"
                ).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != "/auth/callback":
                    self._send_html(404, "Not Found", "Invalid OAuth callback path.")
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                err = (qs.get("error") or [""])[0]
                if err:
                    desc = (qs.get("error_description") or [err])[0]
                    with manager._lock:
                        manager._last_error = f"ChatGPT OAuth error: {desc}"
                    self._send_html(400, "Sign-in Failed", desc)
                    done_evt.set()
                    return
                cb_state = (qs.get("state") or [""])[0]
                code = (qs.get("code") or [""])[0]
                if not code or not secrets.compare_digest(cb_state, state):
                    with manager._lock:
                        manager._last_error = "Invalid OAuth state or missing code."
                    self._send_html(400, "Invalid Callback", "State mismatch or missing authorization code.")
                    done_evt.set()
                    return
                try:
                    tok = _post_form_json(
                        token_ep,
                        {
                            "grant_type": "authorization_code",
                            "code": code,
                            "client_id": CODEX_OAUTH_CLIENT_ID,
                            "code_verifier": verifier,
                            "redirect_uri": CODEX_REDIRECT_URI,
                        },
                    )
                    access_token = str(tok.get("access_token") or "").strip()
                    if not access_token:
                        raise RuntimeError("Missing access_token in OAuth token response")
                    acc = manager._build_account_from_tokens(
                        access_token=access_token,
                        refresh_token=str(tok.get("refresh_token") or "").strip(),
                        id_token=str(tok.get("id_token") or "").strip(),
                        expires_in=int(tok.get("expires_in") or 0),
                    )
                    manager.save_account(acc)
                    # Best-effort auto-fetch & register ChatGPT models right after sign-in
                    try:
                        models = manager.fetch_models()
                        if models:
                            sync_chatgpt_provider_models(manager.mitm_dir, models)
                    except Exception:
                        pass
                    with manager._lock:
                        manager._last_error = ""
                    label = acc.email or acc.id
                    self._send_html(
                        200,
                        "ChatGPT Connected!",
                        f"Signed in as {label}. You can close this tab and return to FrostByte BYOM Studio.",
                    )
                except Exception as exc:
                    with manager._lock:
                        manager._last_error = str(exc)
                    self._send_html(500, "Token Exchange Failed", str(exc))
                finally:
                    done_evt.set()

        try:
            srv = ThreadingHTTPServer((CODEX_CALLBACK_HOST, CODEX_CALLBACK_PORT), _CallbackHandler)
            srv.timeout = 1.0
        except OSError as exc:
            raise RuntimeError(
                f"Port {CODEX_CALLBACK_PORT} sedang dipakai proses lain ({exc}). Tutup `codex login` yang masih berjalan lalu coba lagi."
            ) from exc

        with self._lock:
            self._login_in_progress = True
            self._login_url = login_url
            self._last_error = ""
            self._callback_server = srv

        def _serve_until_done() -> None:
            deadline = time.monotonic() + timeout_sec
            try:
                while not done_evt.is_set() and time.monotonic() < deadline:
                    srv.handle_request()
            finally:
                try:
                    srv.server_close()
                except Exception:
                    pass
                with manager._lock:
                    manager._login_in_progress = False
                    manager._callback_server = None

        threading.Thread(target=_serve_until_done, name="byom-chatgpt-oauth", daemon=True).start()

        if open_browser:
            try:
                webbrowser.open(login_url)
            except Exception:
                pass

        return {"ok": True, "login_url": login_url}

    def _fetch_models_for_account(
        self,
        *,
        account_id: str = "",
        timeout: float = 15.0,
    ) -> list[dict[str, Any]]:
        """Fetch models from ``chatgpt.com/backend-api/codex/models`` for one account."""
        base = validate_codex_base_url(self.codex_base_url)
        access_token, cgpt_account_id = self.get_valid_token(
            force_refresh=False,
            account_id=account_id,
        )
        endpoint = f"{base}/models?client_version={CODEX_CLI_VERSION}"

        def _do(tok: str, acc_id: str) -> tuple[int, bytes]:
            headers: dict[str, str] = {
                "Authorization": f"Bearer {tok}",
                "Accept": "application/json",
            }
            apply_codex_headers(headers, acc_id)
            req = urllib.request.Request(endpoint, headers=headers, method="GET")
            try:
                with open_provider_request(req, timeout=timeout) as resp:
                    return int(resp.status), resp.read(2 * 1024 * 1024)
            except urllib.error.HTTPError as exc:
                return int(exc.code), exc.read(4096)

        status, body = _do(access_token, cgpt_account_id)
        if status == 401:
            access_token, cgpt_account_id = self.get_valid_token(
                force_refresh=True,
                account_id=account_id,
            )
            status, body = _do(access_token, cgpt_account_id)
        if status >= 400:
            snippet = body.decode("utf-8", errors="replace")[:200]
            raise RuntimeError(f"ChatGPT models HTTP {status}: {snippet}")
        doc = json.loads(body.decode("utf-8", errors="replace"))
        return parse_chatgpt_models(doc)

    def _update_accounts_supported_models(self, per_account_models: dict[str, list[str]]) -> None:
        if not per_account_models:
            return
        with _account_store_lock(self.store_path), self._lock:
            doc = self._load_pool_doc()
            changed = False
            for item in doc["accounts"]:
                aid = str(item.get("id") or "")
                if aid in per_account_models:
                    item["supported_models"] = list(per_account_models[aid])
                    changed = True
            if changed:
                self._save_pool_doc_unlocked(doc)

    def fetch_models(
        self,
        *,
        timeout: float = 15.0,
        account_id: str = "",
    ) -> list[dict[str, Any]]:
        """Fetch available models from ``chatgpt.com/backend-api/codex/models``.

        When *account_id* is omitted and multiple enabled accounts are connected,
        queries every enabled account in priority order, persists each account's
        ``supported_models`` for model-aware routing, and returns the deduplicated
        union so higher-tier models on lower-priority accounts remain visible.
        """
        if account_id:
            models = self._fetch_models_for_account(account_id=account_id, timeout=timeout)
            self._update_accounts_supported_models({account_id: [m["id"] for m in models]})
            return models

        enabled_accounts = [a for a in self.list_accounts() if a.enabled]
        if not enabled_accounts:
            return self._fetch_models_for_account(account_id="", timeout=timeout)

        merged_order: list[str] = []
        merged_by_id: dict[str, dict[str, Any]] = {}
        per_account_models: dict[str, list[str]] = {}
        errors: list[str] = []

        for acc in enabled_accounts:
            try:
                acc_models = self._fetch_models_for_account(account_id=acc.id, timeout=timeout)
            except Exception as exc:
                errors.append(f"{acc.email or acc.id}: {exc}")
                continue

            per_account_models[acc.id] = [m["id"] for m in acc_models]
            for item in acc_models:
                mid = str(item.get("id") or "").strip()
                if not mid:
                    continue
                if mid not in merged_by_id:
                    merged_order.append(mid)
                    merged_by_id[mid] = dict(item)
                else:
                    cur = merged_by_id[mid]
                    if int(item.get("context_window") or 0) > int(cur.get("context_window") or 0):
                        cur["context_window"] = int(item["context_window"])
                    if int(item.get("max_tokens") or 0) > int(cur.get("max_tokens") or 0):
                        cur["max_tokens"] = int(item["max_tokens"])
                    eff_cur = list(cur.get("thinking_efforts") or [])
                    eff_new = list(item.get("thinking_efforts") or [])
                    if eff_new:
                        for eff in eff_new:
                            if eff not in eff_cur:
                                eff_cur.append(eff)
                        cur["thinking_efforts"] = eff_cur
                        cur["reasoning"] = True
                    if item.get("supports_images") and not cur.get("supports_images"):
                        cur["supports_images"] = True

        if per_account_models:
            self._update_accounts_supported_models(per_account_models)
            return [merged_by_id[mid] for mid in merged_order]

        raise RuntimeError(errors[0] if errors else "ChatGPT models fetch failed")

    def fetch_quota(
        self,
        *,
        force: bool = False,
        max_age_sec: float = 60.0,
        timeout: float = 12.0,
        usage_url: str = DEFAULT_CHATGPT_USAGE_URL,
    ) -> dict[str, Any]:
        """Fetch live 5-hour & weekly quota from ``chatgpt.com/backend-api/wham/usage``."""
        usage_url = _approved_endpoint(usage_url, DEFAULT_CHATGPT_USAGE_URL)
        if not force:
            cached = self.load_cached_quota()
            if cached is not None:
                age = time.time() - float(cached.get("fetched_at") or 0)
                if 0 <= age < max_age_sec:
                    return cached

        access_token, account_id = self.get_valid_token(force_refresh=False)

        def _do(tok: str, acc_id: str) -> tuple[int, bytes]:
            headers: dict[str, str] = {
                "Authorization": f"Bearer {tok}",
                "Accept": "application/json",
            }
            apply_codex_headers(headers, acc_id)
            req = urllib.request.Request(usage_url, headers=headers, method="GET")
            try:
                with open_provider_request(req, timeout=timeout) as resp:
                    return int(resp.status), resp.read(512 * 1024)
            except urllib.error.HTTPError as exc:
                return int(exc.code), exc.read(4096)

        status, body = _do(access_token, account_id)
        if status == 401:
            access_token, account_id = self.get_valid_token(force_refresh=True)
            status, body = _do(access_token, account_id)
        if status >= 400:
            snippet = body.decode("utf-8", errors="replace")[:200]
            raise RuntimeError(f"ChatGPT quota HTTP {status}: {snippet}")
        doc = json.loads(body.decode("utf-8", errors="replace"))
        quota = parse_chatgpt_quota(doc)
        try:
            self.save_cached_quota(quota)
        except Exception:
            pass
        return quota


def sync_chatgpt_provider_models(mitm_dir: Path, models: list[dict[str, Any]]) -> BYOMProviderConfig:
    """Upsert the ``chatgpt`` provider in ``byom_config.json`` with fetched Codex models."""
    cfg = load_byom_config(mitm_dir)
    existing = next((p for p in cfg.providers if p.id.lower() == "chatgpt"), None)
    existing_by_id = {m.id: m for m in (existing.models if existing else [])}

    new_models: list[BYOMModelConfig] = []
    for item in models:
        mid = str(item.get("id") or "").strip()
        if not mid:
            continue
        prev = existing_by_id.get(mid)
        new_models.append(
            BYOMModelConfig(
                id=mid,
                name=str(item.get("name") or mid),
                alias=prev.alias if prev else mid,
                enabled=prev.enabled if prev is not None else True,
                hidden=prev.hidden if prev is not None else False,
                reasoning=bool(item.get("reasoning", True)),
                thinking_efforts=list(item.get("thinking_efforts") or []),
                default_thinking_level=str(item.get("default_thinking_level") or "high"),
                context_window=int(item.get("context_window") or 200000),
                max_tokens=int(item.get("max_tokens") or 65536),
                supports_images=bool(item.get("supports_images", True)),
            )
        )

    provider = BYOMProviderConfig(
        id="chatgpt",
        name="ChatGPT (Codex OAuth)",
        dialect="openai-responses",
        base_url=DEFAULT_CODEX_BASE_URL,
        auth_mode="chatgpt-codex",
        enabled=True,
        models=new_models,
    )
    cfg.providers = [p for p in cfg.providers if p.id.lower() != "chatgpt"]
    cfg.providers.insert(0, provider)
    save_byom_config(cfg, mitm_dir)
    return provider
