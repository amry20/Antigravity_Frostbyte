"""Plugin installer and diagnostics for AntigravityFrozenByte."""

from __future__ import annotations

import json
import shutil
from pathlib import Path


def default_plugin_target_dir() -> Path:
    """Return global Antigravity / Gemini CLI plugin directory for frozenbyte."""
    return Path.home() / ".gemini" / "config" / "plugins" / "frozenbyte"


def find_repo_root(start: Path | None = None) -> Path | None:
    """Locate project root containing `plugin/plugin.json` and `src/frozenbyte`."""
    cur = (start or Path(__file__).resolve()).resolve()
    for parent in [cur, *cur.parents]:
        if (parent / "plugin" / "plugin.json").is_file() and (parent / "src" / "frozenbyte").is_dir():
            return parent
    return None


def install_plugin(
    *,
    source_root: Path | None = None,
    target_dir: Path | None = None,
) -> Path:
    """Install a self-contained frozenbyte plugin bundle into ~/.gemini/config/plugins/frozenbyte/."""
    repo_root = source_root or find_repo_root()
    if repo_root is None:
        raise FileNotFoundError("Could not locate frozenbyte repository root containing plugin/ and src/frozenbyte/")

    plugin_src = repo_root / "plugin"
    pkg_src = repo_root / "src" / "frozenbyte"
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

    # Bundle a copy of frozenbyte inside scripts/_pkg so the plugin works even without global pip install
    bundled_pkg = scripts_dest / "_pkg" / "frozenbyte"
    if bundled_pkg.exists():
        shutil.rmtree(bundled_pkg)
    shutil.copytree(
        pkg_src,
        bundled_pkg,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    return dest


def validate_plugin_dir(plugin_dir: Path) -> list[str]:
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
    return errors
