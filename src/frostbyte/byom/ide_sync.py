"""Safe Antigravity IDE & CLI settings sync for FrostByte BYOM.

Adopts agy-byom's safety invariants:
- Parses JSONC (comments + trailing commas) without choking on annotated VS Code settings.
- Creates a one-time ``.frostbyte-byom.bak`` backup before first mutation.
- Never overwrites a real user-provided ``GEMINI_API_KEY`` or non-loopback ``GOOGLE_GEMINI_BASE_URL``.
- Records owned keys in ``byom_sync_state.json`` so ``remove_sync()`` rolls back cleanly.
"""

from __future__ import annotations

import contextlib
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator

from . import BYOM_DEFAULT_HOST, BYOM_DEFAULT_PORT, BYOM_LOCAL_API_KEY
from .config import BYOMConfig

IDE_LS_ENV_KEY = "codeiumDev.languageServerEnv"
IDE_DISABLE_ONE_LS_KEY = "codeiumDev.disableOneLS"
VSCODE_EXT_BASE_URL_KEY = "google.google-antigravity.apiBaseUrl"
VSCODE_EXT_ENV_KEY = "google.google-antigravity.languageServerEnv"
BACKUP_SUFFIX = ".frostbyte-byom.bak"
SYNC_STATE_FILENAME = "byom_sync_state.json"


@contextlib.contextmanager
def _settings_file_lock(target_path: Path, *, timeout_sec: float = 10.0) -> Iterator[None]:
    """Cross-process file lock protecting read-modify-write of settings.json."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target_path.parent / (target_path.name + ".frostbyte-byom.lock")
    fh = lock_path.open("a+b")
    locked = False
    deadline = time.monotonic() + max(0.5, float(timeout_sec))
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out acquiring settings lock: {lock_path}")
                time.sleep(0.05)
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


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


def _atomic_write_text(path: Path, text: str) -> bool:
    """Atomically write *text* only if on-disk bytes actually differ. Returns True if written."""
    new_bytes = text.encode("utf-8")
    if path.is_file():
        try:
            if path.read_bytes() == new_bytes:
                return False
        except OSError:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".fb_sync_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(new_bytes)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return True


def _atomic_write_json(path: Path, data: dict[str, Any]) -> bool:
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    return _atomic_write_text(path, text)


def _has_jsonc_comments(raw: str) -> bool:
    in_str = False
    escaped = False
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if in_str:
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
            i += 1
            continue
        if ch == "/" and i + 1 < n and raw[i + 1] in {"/", "*"}:
            return True
        i += 1
    return False


def _find_top_level_key_span(raw: str, key: str) -> tuple[int, int, int, int] | None:
    """Locate ``(key_start, val_start, val_end, entry_end)`` for a top-level JSONC object key."""
    n = len(raw)
    i = 0
    depth = 0
    in_str = False
    escaped = False

    def skip_ws_and_comments(pos: int) -> int:
        while pos < n:
            if raw[pos].isspace():
                pos += 1
            elif raw[pos] == "/" and pos + 1 < n and raw[pos + 1] == "/":
                pos += 2
                while pos < n and raw[pos] != "\n":
                    pos += 1
            elif raw[pos] == "/" and pos + 1 < n and raw[pos + 1] == "*":
                pos += 2
                while pos + 1 < n and not (raw[pos] == "*" and raw[pos + 1] == "/"):
                    pos += 1
                pos += 2
            else:
                break
        return pos

    def skip_string(pos: int) -> int:
        pos += 1
        esc = False
        while pos < n:
            c = raw[pos]
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                return pos + 1
            pos += 1
        return n

    def skip_value(pos: int) -> int:
        pos = skip_ws_and_comments(pos)
        if pos >= n:
            return n
        ch = raw[pos]
        if ch == '"':
            return skip_string(pos)
        if ch in "{[":
            close_ch = "}" if ch == "{" else "]"
            d = 1
            pos += 1
            while pos < n and d > 0:
                pos = skip_ws_and_comments(pos)
                if pos >= n:
                    break
                c = raw[pos]
                if c == '"':
                    pos = skip_string(pos)
                    continue
                if c == ch:
                    d += 1
                elif c == close_ch:
                    d -= 1
                pos += 1
            return pos
        while pos < n and raw[pos] not in ",}\r\n":
            if raw[pos] == "/" and pos + 1 < n and raw[pos + 1] in {"/", "*"}:
                break
            pos += 1
        return pos

    while i < n:
        if in_str:
            if escaped:
                escaped = False
            elif raw[i] == "\\":
                escaped = True
            elif raw[i] == '"':
                in_str = False
            i += 1
            continue
        if raw[i] == "/" and i + 1 < n and raw[i + 1] == "/":
            i += 2
            while i < n and raw[i] != "\n":
                i += 1
            continue
        if raw[i] == "/" and i + 1 < n and raw[i + 1] == "*":
            i += 2
            while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                i += 1
            i += 2
            continue
        ch = raw[i]
        if ch == "{":
            depth += 1
            i += 1
            continue
        if ch == "}":
            depth -= 1
            i += 1
            continue
        if ch == '"' and depth == 1:
            k_start = i
            k_end = skip_string(i)
            try:
                decoded_key = json.loads(raw[k_start:k_end])
            except Exception:
                decoded_key = ""
            colon = skip_ws_and_comments(k_end)
            if colon < n and raw[colon] == ":":
                v_start = skip_ws_and_comments(colon + 1)
                v_end = skip_value(v_start)
                if decoded_key == key:
                    after = skip_ws_and_comments(v_end)
                    entry_end = after + 1 if (after < n and raw[after] == ",") else v_end
                    return (k_start, v_start, v_end, entry_end)
                i = v_end
                continue
            i = k_end
            continue
        if ch == '"':
            in_str = True
        i += 1
    return None


def _patch_jsonc_top_level(raw: str, updates: dict[str, Any], removals: set[str] | None = None) -> str | None:
    """Edit top-level keys in a JSONC object in place while preserving user comments."""
    text = raw
    for rem_key in removals or ():
        span = _find_top_level_key_span(text, rem_key)
        if span is None:
            continue
        k_start, _, _, entry_end = span
        # Expand to leading spaces on the same line and trailing newline if clean.
        line_start = text.rfind("\n", 0, k_start)
        start = line_start + 1 if (line_start >= 0 and text[line_start + 1:k_start].strip() == "") else k_start
        end = entry_end
        if end < len(text) and text[end] == "\r":
            end += 1
        if end < len(text) and text[end] == "\n":
            end += 1
        text = text[:start] + text[end:]

    for key, val in updates.items():
        val_json = json.dumps(val, indent=2, ensure_ascii=False)
        indented_val = val_json.replace("\n", "\n  ")
        span = _find_top_level_key_span(text, key)
        if span is not None:
            _, v_start, v_end, _ = span
            text = text[:v_start] + indented_val + text[v_end:]
        else:
            close_idx = text.rfind("}")
            if close_idx < 0:
                return None
            before = text[:close_idx].rstrip()
            needs_comma = bool(before) and not before.endswith(("{", ","))
            sep = "," if needs_comma else ""
            entry = f'{sep}\n  {json.dumps(key)}: {indented_val}\n'
            text = before + entry + text[close_idx:]

    # Validate result parses cleanly as JSONC.
    try:
        parsed = json.loads(_strip_jsonc(text))
        if not isinstance(parsed, dict):
            return None
    except Exception:
        return None
    return text


def _probe_agy_cli_prefers_object() -> bool:
    """Return True if installed ``agy`` CLI is >= 1.5.30 (label-keyed object format) or unknown."""
    try:
        proc = subprocess.run(
            ["agy", "--version"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        out = (proc.stdout or "") + " " + (proc.stderr or "")
        m = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
        if m:
            ver = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return ver >= (1, 5, 30)
    except Exception:
        pass
    return True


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


def default_vscode_settings_path() -> Path | None:
    """Default VS Code user settings.json for opt-in google.google-antigravity extension routing."""
    home = Path.home()
    sys_name = platform.system().lower()
    if sys_name == "windows":
        appdata = Path(os.environ.get("APPDATA") or (home / "AppData" / "Roaming"))
        return appdata / "Code" / "User" / "settings.json"
    if sys_name == "darwin":
        return home / "Library" / "Application Support" / "Code" / "User" / "settings.json"
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
    return xdg / "Code" / "User" / "settings.json"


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
    vscode_settings_path: Path | None = None,
) -> dict[str, Any]:
    gw_url = _gateway_url(cfg)
    ide_path = ide_settings_path if ide_settings_path is not None else default_ide_settings_path()
    cli_path = cli_settings_path if cli_settings_path is not None else default_cli_settings_path()
    vscode_path = vscode_settings_path if vscode_settings_path is not None else default_vscode_settings_path()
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
            has_key = isinstance(ls_env, dict) and bool(ls_env.get("GEMINI_API_KEY") or ls_env.get("GOOGLE_API_KEY"))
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

    vscode_status: dict[str, Any] = {
        "installed": bool(vscode_path and vscode_path.parent.parent.exists()),
        "path": str(vscode_path) if vscode_path else "",
        "in_sync": False,
        "state": "missing",
        "owned_keys": list(state.get("vscode_owned_keys") or []),
    }
    if vscode_path is not None:
        vdoc, vst = _read_settings_dict(vscode_path)
        vscode_status["state"] = vst
        if vdoc is not None:
            v_env = vdoc.get(VSCODE_EXT_ENV_KEY)
            has_v_url = vdoc.get(VSCODE_EXT_BASE_URL_KEY) == gw_url or (
                isinstance(v_env, dict) and v_env.get("GOOGLE_GEMINI_BASE_URL") == gw_url
            )
            vscode_status["in_sync"] = bool(has_v_url)
            if vscode_status["in_sync"]:
                vscode_status["state"] = "in-sync"
            elif vst == "ok":
                vscode_status["state"] = "not-in-sync"

    return {
        "gateway_url": gw_url,
        "ide": ide_status,
        "cli": cli_status,
        "vscode": vscode_status,
    }


def apply_sync(
    cfg: BYOMConfig,
    *,
    mitm_dir: Path,
    ide_settings_path: Path | None = None,
    cli_settings_path: Path | None = None,
    vscode_settings_path: Path | None = None,
    sync_vscode_extension: bool = False,
    omit_gemini_api_key: bool = False,
) -> dict[str, Any]:
    """Safely sync BYOM gateway settings into Antigravity IDE, CLI, and optional VS Code extension."""
    gw_url = _gateway_url(cfg)
    ide_path = ide_settings_path if ide_settings_path is not None else default_ide_settings_path()
    cli_path = cli_settings_path if cli_settings_path is not None else default_cli_settings_path()
    vscode_path = vscode_settings_path if vscode_settings_path is not None else default_vscode_settings_path()
    state = _load_sync_state(mitm_dir)
    ide_owned = set(state.get("ide_owned_keys") or [])
    vscode_owned = set(state.get("vscode_owned_keys") or [])
    changed_files: list[str] = []
    warnings: list[str] = []

    # 1. Antigravity IDE settings.json (only if IDE user-data dir exists or path explicitly given)
    if ide_path is not None and (ide_settings_path is not None or ide_path.parent.parent.exists()):
        with _settings_file_lock(ide_path):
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

                if omit_gemini_api_key:
                    existing_gkey = str(ls_env.get("GOOGLE_API_KEY") or "").strip()
                    if not existing_gkey or existing_gkey == BYOM_LOCAL_API_KEY:
                        ls_env["GOOGLE_API_KEY"] = BYOM_LOCAL_API_KEY
                        ide_owned.add("GOOGLE_API_KEY")
                    if "GEMINI_API_KEY" in ide_owned and ls_env.get("GEMINI_API_KEY") == BYOM_LOCAL_API_KEY:
                        ls_env.pop("GEMINI_API_KEY", None)
                        ide_owned.discard("GEMINI_API_KEY")
                else:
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

                wrote = False
                if ide_path.is_file():
                    raw_ide = ide_path.read_text(encoding="utf-8", errors="replace")
                    if _has_jsonc_comments(raw_ide):
                        patched = _patch_jsonc_top_level(
                            raw_ide,
                            {IDE_LS_ENV_KEY: ls_env, IDE_DISABLE_ONE_LS_KEY: True},
                        )
                        if patched is not None:
                            wrote = _atomic_write_text(ide_path, patched)
                        else:
                            wrote = _atomic_write_json(ide_path, doc)
                    else:
                        wrote = _atomic_write_json(ide_path, doc)
                else:
                    wrote = _atomic_write_json(ide_path, doc)
                if wrote:
                    changed_files.append(str(ide_path))

    # 2. Antigravity CLI settings.json (only if CLI dir exists or path explicitly given)
    if cli_settings_path is not None or cli_path.parent.exists():
        with _settings_file_lock(cli_path):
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
                use_list = isinstance(existing_cm, list) or (existing_cm is None and not _probe_agy_cli_prefers_object())
                if use_list:
                    base_list = existing_cm if isinstance(existing_cm, list) else []
                    kept = [v for v in base_list if not (isinstance(v, dict) and v.get("_managedBy") == "frostbyte-byom")]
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

                if _atomic_write_json(cli_path, cli_doc):
                    changed_files.append(str(cli_path))

    # 3. Opt-in VS Code Antigravity Extension routing (google.google-antigravity)
    if (sync_vscode_extension or vscode_settings_path is not None) and vscode_path is not None:
        if vscode_settings_path is not None or vscode_path.parent.parent.exists():
            with _settings_file_lock(vscode_path):
                vdoc, _vst = _read_settings_dict(vscode_path)
                if vdoc is None:
                    warnings.append(f"VS Code settings malformed; left untouched: {vscode_path}")
                else:
                    if vscode_path.is_file():
                        bak = Path(str(vscode_path) + BACKUP_SUFFIX)
                        if not bak.exists():
                            shutil.copy2(vscode_path, bak)
                    existing_vurl = str(vdoc.get(VSCODE_EXT_BASE_URL_KEY) or "").strip()
                    updates_v: dict[str, Any] = {}
                    if not existing_vurl or _is_loopback_url(existing_vurl):
                        vdoc[VSCODE_EXT_BASE_URL_KEY] = gw_url
                        updates_v[VSCODE_EXT_BASE_URL_KEY] = gw_url
                        vscode_owned.add(VSCODE_EXT_BASE_URL_KEY)
                    else:
                        warnings.append("Preserved user-owned non-loopback VS Code extension base URL.")
                    v_env = dict(vdoc.get(VSCODE_EXT_ENV_KEY) or {}) if isinstance(vdoc.get(VSCODE_EXT_ENV_KEY), dict) else {}
                    ev_url = str(v_env.get("GOOGLE_GEMINI_BASE_URL") or "").strip()
                    if not ev_url or _is_loopback_url(ev_url):
                        v_env["GOOGLE_GEMINI_BASE_URL"] = gw_url
                        vscode_owned.add("GOOGLE_GEMINI_BASE_URL")
                    ev_key = str(v_env.get("GOOGLE_API_KEY") or "").strip()
                    if not ev_key or ev_key == BYOM_LOCAL_API_KEY:
                        v_env["GOOGLE_API_KEY"] = BYOM_LOCAL_API_KEY
                        vscode_owned.add("GOOGLE_API_KEY")
                    vdoc[VSCODE_EXT_ENV_KEY] = v_env
                    updates_v[VSCODE_EXT_ENV_KEY] = v_env
                    wrote_v = False
                    if vscode_path.is_file():
                        raw_v = vscode_path.read_text(encoding="utf-8", errors="replace")
                        if _has_jsonc_comments(raw_v):
                            patched_v = _patch_jsonc_top_level(raw_v, updates_v)
                            wrote_v = _atomic_write_text(vscode_path, patched_v) if patched_v is not None else _atomic_write_json(vscode_path, vdoc)
                        else:
                            wrote_v = _atomic_write_json(vscode_path, vdoc)
                    else:
                        wrote_v = _atomic_write_json(vscode_path, vdoc)
                    if wrote_v:
                        changed_files.append(str(vscode_path))

    state["ide_owned_keys"] = sorted(ide_owned)
    state["vscode_owned_keys"] = sorted(vscode_owned)
    _save_sync_state(mitm_dir, state)

    return {
        "ok": True,
        "changed_files": changed_files,
        "settings_changed": bool(changed_files),
        "warnings": warnings,
        "status": get_sync_status(
            cfg,
            mitm_dir=mitm_dir,
            ide_settings_path=ide_settings_path,
            cli_settings_path=cli_settings_path,
            vscode_settings_path=vscode_settings_path,
        ),
    }


def remove_sync(
    cfg: BYOMConfig,
    *,
    mitm_dir: Path,
    ide_settings_path: Path | None = None,
    cli_settings_path: Path | None = None,
    vscode_settings_path: Path | None = None,
) -> dict[str, Any]:
    """Remove only keys owned by FrostByte BYOM from IDE, CLI, and VS Code extension settings."""
    ide_path = ide_settings_path if ide_settings_path is not None else default_ide_settings_path()
    cli_path = cli_settings_path if cli_settings_path is not None else default_cli_settings_path()
    vscode_path = vscode_settings_path if vscode_settings_path is not None else default_vscode_settings_path()
    state = _load_sync_state(mitm_dir)
    ide_owned = set(state.get("ide_owned_keys") or [])
    vscode_owned = set(state.get("vscode_owned_keys") or [])
    changed_files: list[str] = []

    if ide_path is not None and ide_path.is_file():
        with _settings_file_lock(ide_path):
            doc, _ = _read_settings_dict(ide_path)
            if doc is not None:
                ls_env = doc.get(IDE_LS_ENV_KEY)
                updates: dict[str, Any] = {}
                removals: set[str] = set()
                if isinstance(ls_env, dict):
                    for k in ("GOOGLE_GEMINI_BASE_URL", "GEMINI_API_BASE_URL", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
                        if k in ide_owned:
                            ls_env.pop(k, None)
                    if not ls_env:
                        doc.pop(IDE_LS_ENV_KEY, None)
                        removals.add(IDE_LS_ENV_KEY)
                    else:
                        updates[IDE_LS_ENV_KEY] = ls_env
                if IDE_DISABLE_ONE_LS_KEY in ide_owned:
                    doc.pop(IDE_DISABLE_ONE_LS_KEY, None)
                    removals.add(IDE_DISABLE_ONE_LS_KEY)
                raw_ide = ide_path.read_text(encoding="utf-8", errors="replace")
                if _has_jsonc_comments(raw_ide):
                    patched = _patch_jsonc_top_level(raw_ide, updates, removals)
                    wrote = _atomic_write_text(ide_path, patched) if patched is not None else _atomic_write_json(ide_path, doc)
                else:
                    wrote = _atomic_write_json(ide_path, doc)
                if wrote:
                    changed_files.append(str(ide_path))

    if cli_path.is_file():
        with _settings_file_lock(cli_path):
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
                    if _atomic_write_json(cli_path, cli_doc):
                        changed_files.append(str(cli_path))

    if vscode_path is not None and vscode_path.is_file() and vscode_owned:
        with _settings_file_lock(vscode_path):
            vdoc, _ = _read_settings_dict(vscode_path)
            if vdoc is not None:
                updates_v: dict[str, Any] = {}
                removals_v: set[str] = set()
                if VSCODE_EXT_BASE_URL_KEY in vscode_owned:
                    vdoc.pop(VSCODE_EXT_BASE_URL_KEY, None)
                    removals_v.add(VSCODE_EXT_BASE_URL_KEY)
                v_env = vdoc.get(VSCODE_EXT_ENV_KEY)
                if isinstance(v_env, dict):
                    for k in ("GOOGLE_GEMINI_BASE_URL", "GOOGLE_API_KEY"):
                        if k in vscode_owned:
                            v_env.pop(k, None)
                    if not v_env:
                        vdoc.pop(VSCODE_EXT_ENV_KEY, None)
                        removals_v.add(VSCODE_EXT_ENV_KEY)
                    else:
                        updates_v[VSCODE_EXT_ENV_KEY] = v_env
                raw_v = vscode_path.read_text(encoding="utf-8", errors="replace")
                if _has_jsonc_comments(raw_v):
                    patched_v = _patch_jsonc_top_level(raw_v, updates_v, removals_v)
                    wrote_v = _atomic_write_text(vscode_path, patched_v) if patched_v is not None else _atomic_write_json(vscode_path, vdoc)
                else:
                    wrote_v = _atomic_write_json(vscode_path, vdoc)
                if wrote_v:
                    changed_files.append(str(vscode_path))

    state["ide_owned_keys"] = []
    state["vscode_owned_keys"] = []
    _save_sync_state(mitm_dir, state)
    return {
        "ok": True,
        "changed_files": changed_files,
        "settings_changed": bool(changed_files),
        "status": get_sync_status(
            cfg,
            mitm_dir=mitm_dir,
            ide_settings_path=ide_settings_path,
            cli_settings_path=cli_settings_path,
            vscode_settings_path=vscode_settings_path,
        ),
    }
