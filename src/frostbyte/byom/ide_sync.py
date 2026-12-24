"""Safe Antigravity IDE & CLI settings sync for FrostByte BYOM.

Adopts agy-byom's safety invariants:
- Parses JSONC (comments + trailing commas) without choking on annotated VS Code settings.
- Creates a one-time ``.frostbyte-byom.bak`` backup before first mutation.
- Never overwrites a real user-provided ``GEMINI_API_KEY`` or non-loopback ``GOOGLE_GEMINI_BASE_URL``.
- Records owned keys in ``byom_sync_state.json`` so ``remove_sync()`` rolls back cleanly.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from . import BYOM_DEFAULT_HOST, BYOM_DEFAULT_PORT, BYOM_LOCAL_API_KEY
from .config import BYOMConfig

IDE_LS_ENV_KEY = "codeiumDev.languageServerEnv"
IDE_DISABLE_ONE_LS_KEY = "codeiumDev.disableOneLS"
BACKUP_SUFFIX = ".frostbyte-byom.bak"
SYNC_STATE_FILENAME = "byom_sync_state.json"


def _strip_jsonc(raw: str) -> str:
    """Strip ``//`` and ``/* ... */`` comments and trailing commas from JSONC."""
    out: list[str] = []
    i = 0
    n = len(raw)
    in_str = False
    escaped = False
    while i < n:
        ch = raw[i]
        if in_str:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "/":
            i += 2
            while i < n and raw[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] == "*":
            i += 2
            while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    no_comments = "".join(out)
    return re.sub(r",(\s*[}\]])", r"\1", no_comments)


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".fb_sync_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def default_ide_settings_path() -> Path | None:
    home = Path.home()
    sys_name = platform.system().lower()
    if sys_name == "windows":
        appdata = Path(os.environ.get("APPDATA") or (home / "AppData" / "Roaming"))
        return appdata / "Antigravity IDE" / "User" / "settings.json"
    if sys_name == "darwin":
        return home / "Library" / "Application Support" / "Antigravity IDE" / "User" / "settings.json"
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
    return xdg / "Antigravity IDE" / "User" / "settings.json"


def default_cli_settings_path() -> Path:
    return Path.home() / ".gemini" / "antigravity-cli" / "settings.json"


def _is_loopback_url(val: str) -> bool:
    low = (val or "").strip().lower()
    return low.startswith(("http://127.0.0.1", "http://localhost", "http://[::1]"))


def _read_settings_dict(path: Path) -> tuple[dict[str, Any] | None, str]:
    if not path.is_file():
        return {}, "missing"
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
        if not raw.strip():
            return {}, "ok"
        parsed = json.loads(_strip_jsonc(raw))
        if not isinstance(parsed, dict):
            return None, "malformed"
        return parsed, "ok"
    except Exception:
        return None, "malformed"


def _load_sync_state(mitm_dir: Path) -> dict[str, Any]:
    p = mitm_dir / SYNC_STATE_FILENAME
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_sync_state(mitm_dir: Path, state: dict[str, Any]) -> None:
    _atomic_write_json(mitm_dir / SYNC_STATE_FILENAME, state)


def _gateway_url(cfg: BYOMConfig) -> str:
    return f"http://{cfg.host or BYOM_DEFAULT_HOST}:{cfg.port or BYOM_DEFAULT_PORT}"


def get_sync_status(
    cfg: BYOMConfig,
    *,
    mitm_dir: Path,
    ide_settings_path: Path | None = None,
    cli_settings_path: Path | None = None,
) -> dict[str, Any]:
    gw_url = _gateway_url(cfg)
    ide_path = ide_settings_path if ide_settings_path is not None else default_ide_settings_path()
    cli_path = cli_settings_path if cli_settings_path is not None else default_cli_settings_path()
    state = _load_sync_state(mitm_dir)

    ide_status: dict[str, Any] = {
        "installed": bool(ide_path and ide_path.parent.parent.exists()),
        "path": str(ide_path) if ide_path else "",
        "in_sync": False,
        "state": "missing",
        "owned_keys": list(state.get("ide_owned_keys") or []),
    }
    if ide_path is not None:
        doc, st = _read_settings_dict(ide_path)
        ide_status["state"] = st
        if doc is not None:
            ls_env = doc.get(IDE_LS_ENV_KEY)
            has_url = isinstance(ls_env, dict) and ls_env.get("GOOGLE_GEMINI_BASE_URL") == gw_url
            has_key = isinstance(ls_env, dict) and bool(ls_env.get("GEMINI_API_KEY"))
            has_one_ls = doc.get(IDE_DISABLE_ONE_LS_KEY) is True
            ide_status["in_sync"] = bool(has_url and has_key and has_one_ls)
            if ide_status["in_sync"]:
                ide_status["state"] = "in-sync"
            elif st == "ok":
                ide_status["state"] = "not-in-sync"

    cli_status: dict[str, Any] = {
        "installed": cli_path.parent.exists(),
        "path": str(cli_path),
        "in_sync": False,
        "synced_models": 0,
    }
    cli_doc, cli_st = _read_settings_dict(cli_path)
    if cli_doc is not None:
        cm = (cli_doc.get("customModelsConfig") or {}).get("customModels")
        if isinstance(cm, dict):
            fb_models = [k for k, v in cm.items() if isinstance(v, dict) and gw_url in str(v.get("model", ""))]
            cli_status["synced_models"] = len(fb_models)
            cli_status["in_sync"] = len(fb_models) > 0 or not cfg.has_active_models()
        elif isinstance(cm, list):
            fb_models = [v for v in cm if isinstance(v, dict) and gw_url in str(v.get("model", ""))]
            cli_status["synced_models"] = len(fb_models)
            cli_status["in_sync"] = len(fb_models) > 0 or not cfg.has_active_models()

    return {
        "gateway_url": gw_url,
        "ide": ide_status,
        "cli": cli_status,
    }


def apply_sync(
    cfg: BYOMConfig,
    *,
    mitm_dir: Path,
    ide_settings_path: Path | None = None,
    cli_settings_path: Path | None = None,
) -> dict[str, Any]:
    """Safely sync BYOM gateway settings into Antigravity IDE and CLI settings."""
    gw_url = _gateway_url(cfg)
    ide_path = ide_settings_path if ide_settings_path is not None else default_ide_settings_path()
    cli_path = cli_settings_path if cli_settings_path is not None else default_cli_settings_path()
    state = _load_sync_state(mitm_dir)
    ide_owned = set(state.get("ide_owned_keys") or [])
    changed_files: list[str] = []
    warnings: list[str] = []

    # 1. Antigravity IDE settings.json (only if IDE user-data dir exists or path explicitly given)
    if ide_path is not None and (ide_settings_path is not None or ide_path.parent.parent.exists()):
        doc, st = _read_settings_dict(ide_path)
        if doc is None:
            warnings.append(f"IDE settings malformed; left untouched: {ide_path}")
        else:
            if ide_path.is_file():
                bak = Path(str(ide_path) + BACKUP_SUFFIX)
                if not bak.exists():
                    shutil.copy2(ide_path, bak)

            ls_env = dict(doc.get(IDE_LS_ENV_KEY) or {}) if isinstance(doc.get(IDE_LS_ENV_KEY), dict) else {}
            existing_url = str(ls_env.get("GOOGLE_GEMINI_BASE_URL") or "").strip()
            if not existing_url or _is_loopback_url(existing_url):
                ls_env["GOOGLE_GEMINI_BASE_URL"] = gw_url
                ls_env["GEMINI_API_BASE_URL"] = gw_url
                ide_owned.add("GOOGLE_GEMINI_BASE_URL")
                ide_owned.add("GEMINI_API_BASE_URL")
            else:
                warnings.append("Preserved user-owned non-loopback GOOGLE_GEMINI_BASE_URL in IDE settings.")

            existing_key = str(ls_env.get("GEMINI_API_KEY") or "").strip()
            if not existing_key or existing_key == BYOM_LOCAL_API_KEY:
                ls_env["GEMINI_API_KEY"] = BYOM_LOCAL_API_KEY
                ide_owned.add("GEMINI_API_KEY")
            else:
                warnings.append("Preserved user-owned GEMINI_API_KEY in IDE settings.")

            doc[IDE_LS_ENV_KEY] = ls_env
            if IDE_DISABLE_ONE_LS_KEY not in doc:
                ide_owned.add(IDE_DISABLE_ONE_LS_KEY)
            doc[IDE_DISABLE_ONE_LS_KEY] = True

            _atomic_write_json(ide_path, doc)
            changed_files.append(str(ide_path))

    # 2. Antigravity CLI settings.json (only if CLI dir exists or path explicitly given)
    if cli_settings_path is not None or cli_path.parent.exists():
        cli_doc, cli_st = _read_settings_dict(cli_path)
        if cli_doc is None:
            warnings.append(f"CLI settings malformed; left untouched: {cli_path}")
        else:
            if cli_path.is_file():
                bak = Path(str(cli_path) + BACKUP_SUFFIX)
                if not bak.exists():
                    shutil.copy2(cli_path, bak)

            cmc = cli_doc.get("customModelsConfig")
            if not isinstance(cmc, dict):
                cmc = {}
                cli_doc["customModelsConfig"] = cmc
            existing_cm = cmc.get("customModels")
            if isinstance(existing_cm, list):
                kept = [v for v in existing_cm if not (isinstance(v, dict) and v.get("_managedBy") == "frostbyte-byom")]
                for p in cfg.providers:
                    if not p.enabled:
                        continue
                    for m in p.models:
                        if not m.enabled or m.hidden:
                            continue
                        kept.append({
                            "label": f"byom/{m.effective_alias()}",
                            "model": f"gemini-api://{gw_url}/models/{p.id}/{m.id}",
                            "displayName": m.display_name(),
                            "_managedBy": "frostbyte-byom",
                        })
                cmc["customModels"] = kept
            else:
                cm_map = dict(existing_cm) if isinstance(existing_cm, dict) else {}
                for k in list(cm_map.keys()):
                    if isinstance(cm_map[k], dict) and cm_map[k].get("_managedBy") == "frostbyte-byom":
                        del cm_map[k]
                for p in cfg.providers:
                    if not p.enabled:
                        continue
                    for m in p.models:
                        if not m.enabled or m.hidden:
                            continue
                        key = f"byom/{m.effective_alias()}"
                        cm_map[key] = {
                            "model": f"gemini-api://{gw_url}/models/{p.id}/{m.id}",
                            "displayName": m.display_name(),
                            "_managedBy": "frostbyte-byom",
                        }
                cmc["customModels"] = cm_map

            _atomic_write_json(cli_path, cli_doc)
            changed_files.append(str(cli_path))

    state["ide_owned_keys"] = sorted(ide_owned)
    _save_sync_state(mitm_dir, state)

    return {
        "ok": True,
        "changed_files": changed_files,
        "warnings": warnings,
        "status": get_sync_status(
            cfg, mitm_dir=mitm_dir, ide_settings_path=ide_settings_path, cli_settings_path=cli_settings_path
        ),
    }


def remove_sync(
    cfg: BYOMConfig,
    *,
    mitm_dir: Path,
    ide_settings_path: Path | None = None,
    cli_settings_path: Path | None = None,
) -> dict[str, Any]:
    """Remove only keys owned by FrostByte BYOM from IDE & CLI settings."""
    ide_path = ide_settings_path if ide_settings_path is not None else default_ide_settings_path()
    cli_path = cli_settings_path if cli_settings_path is not None else default_cli_settings_path()
    state = _load_sync_state(mitm_dir)
    ide_owned = set(state.get("ide_owned_keys") or [])
    changed_files: list[str] = []

    if ide_path is not None and ide_path.is_file():
        doc, _ = _read_settings_dict(ide_path)
        if doc is not None:
            ls_env = doc.get(IDE_LS_ENV_KEY)
            if isinstance(ls_env, dict):
                for k in ("GOOGLE_GEMINI_BASE_URL", "GEMINI_API_BASE_URL", "GEMINI_API_KEY"):
                    if k in ide_owned:
                        ls_env.pop(k, None)
                if not ls_env:
                    doc.pop(IDE_LS_ENV_KEY, None)
            if IDE_DISABLE_ONE_LS_KEY in ide_owned:
                doc.pop(IDE_DISABLE_ONE_LS_KEY, None)
            _atomic_write_json(ide_path, doc)
            changed_files.append(str(ide_path))

    if cli_path.is_file():
        cli_doc, _ = _read_settings_dict(cli_path)
        if cli_doc is not None:
            cmc = cli_doc.get("customModelsConfig")
            if isinstance(cmc, dict):
                cm = cmc.get("customModels")
                if isinstance(cm, list):
                    cmc["customModels"] = [v for v in cm if not (isinstance(v, dict) and v.get("_managedBy") == "frostbyte-byom")]
                elif isinstance(cm, dict):
                    for k in list(cm.keys()):
                        if isinstance(cm[k], dict) and cm[k].get("_managedBy") == "frostbyte-byom":
                            del cm[k]
                _atomic_write_json(cli_path, cli_doc)
                changed_files.append(str(cli_path))

    state["ide_owned_keys"] = []
    _save_sync_state(mitm_dir, state)
    return {
        "ok": True,
        "changed_files": changed_files,
        "status": get_sync_status(
            cfg, mitm_dir=mitm_dir, ide_settings_path=ide_settings_path, cli_settings_path=cli_settings_path
        ),
    }
