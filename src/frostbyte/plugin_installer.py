"""Plugin installer and diagnostics for AntigravityFrostByte."""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path


def default_plugin_target_dir() -> Path:
    """Return global Antigravity / Gemini CLI plugin directory for frostbyte."""
    return Path.home() / ".gemini" / "config" / "plugins" / "frostbyte"


def default_mcp_config_path() -> Path:
    """Return global Antigravity / Gemini CLI MCP config file path."""
    return Path.home() / ".gemini" / "config" / "mcp_config.json"


def install_mcp_config(
    *,
    config_path: Path | None = None,
    python_executable: str | None = None,
) -> Path:
    """Register or update the ``frostbyte`` stdio MCP server in ``mcp_config.json``."""
    target = config_path or default_mcp_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    data: dict = {}
    if target.is_file():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError):
            data = {}
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers
    servers["frostbyte"] = {
        "command": python_executable or sys.executable,
        "args": ["-m", "frostbyte.cli", "mcp"],
    }
    target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return target


def find_repo_root(start: Path | None = None) -> Path | None:
    """Locate project root containing `plugin/plugin.json` and `src/frostbyte`."""
    cur = (start or Path(__file__).resolve()).resolve()
    for parent in [cur, *cur.parents]:
        if (parent / "plugin" / "plugin.json").is_file() and (parent / "src" / "frostbyte").is_dir():
            return parent
    return None


def install_plugin(
    *,
    source_root: Path | None = None,
    target_dir: Path | None = None,
) -> Path:
    """Install a self-contained frostbyte plugin bundle into ~/.gemini/config/plugins/frostbyte/."""
    repo_root = source_root or find_repo_root()
    if repo_root is None:
        raise FileNotFoundError("Could not locate frostbyte repository root containing plugin/ and src/frostbyte/")

    plugin_src = repo_root / "plugin"
    pkg_src = repo_root / "src" / "frostbyte"
    dest = target_dir or default_plugin_target_dir()

    dest.mkdir(parents=True, exist_ok=True)
    for rel in ("plugin.json", "hooks.json"):
        shutil.copy2(plugin_src / rel, dest / rel)

    rules_dest = dest / "rules"
    rules_dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(plugin_src / "rules" / "AGENTS.md", rules_dest / "AGENTS.md")

    scripts_dest = dest / "scripts"
    scripts_dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(plugin_src / "scripts" / "hook_entry.py", scripts_dest / "hook_entry.py")

    # Bundle a copy of frostbyte inside scripts/_pkg so the plugin works even without global pip install
    bundled_pkg = scripts_dest / "_pkg" / "frostbyte"
    if bundled_pkg.exists():
        shutil.rmtree(bundled_pkg)
    shutil.copytree(
        pkg_src,
        bundled_pkg,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    return dest


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def check_plugin_sync(plugin_dir: Path, source_root: Path | None = None) -> list[str]:
    """Check if installed plugin bundle matches repo plugin/ and src/frostbyte/."""
    repo_root = source_root or find_repo_root()
    if repo_root is None:
        return []

    drifted: list[str] = []
    plugin_src = repo_root / "plugin"
    for rel in ("plugin.json", "hooks.json", "rules/AGENTS.md", "scripts/hook_entry.py"):
        src_file = plugin_src / rel
        dst_file = plugin_dir / rel
        if not src_file.is_file():
            continue
        if not dst_file.is_file() or _file_sha256(src_file) != _file_sha256(dst_file):
            drifted.append(f"plugin/{rel}")

    pkg_src = repo_root / "src" / "frostbyte"
    bundled_pkg = plugin_dir / "scripts" / "_pkg" / "frostbyte"
    if pkg_src.is_dir():
        if not bundled_pkg.is_dir():
            drifted.append("scripts/_pkg/frostbyte (missing)")
        else:
            for src_file in pkg_src.rglob("*"):
                if not src_file.is_file():
                    continue
                if "__pycache__" in src_file.parts or src_file.suffix == ".pyc":
                    continue
                rel_pkg = src_file.relative_to(pkg_src)
                dst_file = bundled_pkg / rel_pkg
                if not dst_file.is_file() or _file_sha256(src_file) != _file_sha256(dst_file):
                    drifted.append(f"frostbyte/{rel_pkg.as_posix()}")

    if not drifted:
        return []
    preview = ", ".join(drifted[:5])
    extra = f" (+{len(drifted) - 5} more)" if len(drifted) > 5 else ""
    return [f"Plugin out of sync with repo ({len(drifted)} file(s): {preview}{extra}). Run: frostbyte install-plugin"]


def validate_plugin_dir(
    plugin_dir: Path,
    *,
    check_sync: bool = False,
    source_root: Path | None = None,
) -> list[str]:
    """Validate structural compliance with Antigravity plugin & hook specs."""
    errors: list[str] = []
    for req in ("plugin.json", "hooks.json", "rules/AGENTS.md", "scripts/hook_entry.py"):
        if not (plugin_dir / req).is_file():
            errors.append(f"Missing required plugin file: {req}")

    hooks_path = plugin_dir / "hooks.json"
    if hooks_path.is_file():
        try:
            data = json.loads(hooks_path.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as exc:
            errors.append(f"Invalid hooks.json: {exc}")
        else:
            if not isinstance(data, dict) or not data:
                errors.append("hooks.json must be a non-empty JSON object")
            elif "hooks" in data and isinstance(data["hooks"], list):
                errors.append("hooks.json uses top-level list under 'hooks'; must be named hook object")

    if check_sync and not errors:
        errors.extend(check_plugin_sync(plugin_dir, source_root=source_root))
    return errors
