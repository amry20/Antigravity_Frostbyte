"""Plugin installer and diagnostics for AntigravityFrostByte."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
import tomllib
from pathlib import Path
from typing import Any


def default_plugin_target_dir() -> Path:
    """Return global Antigravity / Gemini CLI plugin directory for frostbyte."""
    return Path.home() / ".gemini" / "config" / "plugins" / "frostbyte"


def default_mcp_config_path() -> Path:
    """Return global Antigravity / Gemini CLI MCP config file path."""
    return Path.home() / ".gemini" / "config" / "mcp_config.json"


def default_antigravity_hooks_path() -> Path:
    """Return global Antigravity / Gemini CLI hooks.json path."""
    return Path.home() / ".gemini" / "config" / "hooks.json"


def install_antigravity_pre_invocation_hook(
    *,
    hooks_path: Path | None = None,
    plugin_dir: Path | None = None,
    python_executable: str | None = None,
) -> Path:
    """Register FrostByte PreInvocation hook in global ~/.gemini/config/hooks.json (agy.exe skips plugin PreInvocation)."""
    target = hooks_path or default_antigravity_hooks_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {}
    if target.is_file():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError):
            data = {}
    pdir = plugin_dir or default_plugin_target_dir()
    entry = pdir / "scripts" / "hook_entry.py"
    py_exe = python_executable or sys.executable
    py_q = f'"{py_exe}"' if (" " in py_exe and not py_exe.startswith('"')) else py_exe
    entry_s = str(entry)
    entry_q = f'"{entry_s}"' if (" " in entry_s and not entry_s.startswith('"')) else entry_s
    data["frostbyte-pre-invocation"] = {
        "PreInvocation": [
            {
                "type": "command",
                "command": f"{py_q} {entry_q} --pre-invocation",
                "timeout": 185,
            }
        ]
    }
    data["frostbyte-pre-tool-use"] = {
        "PreToolUse": [
            {
                "matcher": (
                    "run_command|call_mcp_tool|view_file|read_file|open_file|sqz_read_file|"
                    "read_url_content|write_file|write_to_file|edit_file|replace_file_content|"
                    "multi_replace_file_content|grep_search|find_by_name|list_dir|search_code|"
                    "sqz_grep|sqz_list_dir|invoke_subagent|define_subagent"
                ),
                "hooks": [
                    {
                        "type": "command",
                        "command": f"{py_q} {entry_q}",
                        "timeout": 10,
                    }
                ],
            }
        ]
    }
    data["frostbyte-post-tool-use"] = {
        "PostToolUse": [
            {
                "matcher": "call_mcp_tool|mcp__codebase-memory-mcp__get_code_snippet|get_code_snippet|write_file|write_to_file|edit_file|replace_file_content|multi_replace_file_content|apply_patch",
                "hooks": [
                    {
                        "type": "command",
                        "command": f"{py_q} {entry_q} --post-tool-use",
                        "timeout": 5,
                    }
                ],
            }
        ]
    }
    target.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return target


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


def _sync_pkg_tree(pkg_src: Path, bundled_pkg: Path) -> None:
    """Sync *pkg_src* into *bundled_pkg* safely without deleting locked files."""
    bundled_pkg.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        pkg_src,
        bundled_pkg,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        dirs_exist_ok=True,
    )
    expected = {
        p.relative_to(pkg_src)
        for p in pkg_src.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
    }
    for existing in list(bundled_pkg.rglob("*")):
        if not existing.is_file():
            continue
        if "__pycache__" in existing.parts or existing.suffix == ".pyc":
            continue
        if existing.relative_to(bundled_pkg) not in expected:
            try:
                existing.unlink()
            except OSError:
                pass


def _remove_stale_agents_dir(agents_dst: Path) -> None:
    """Remove leftover installed agents/ tree when repo plugin/agents/ no longer exists."""
    for existing in sorted(agents_dst.rglob("*"), reverse=True):
        try:
            if existing.is_file() or existing.is_symlink():
                existing.unlink()
            elif existing.is_dir():
                existing.rmdir()
        except OSError:
            pass
    try:
        agents_dst.rmdir()
    except OSError:
        pass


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

    agents_src = plugin_src / "agents"
    agents_dst = dest / "agents"
    if agents_src.is_dir():
        _sync_pkg_tree(agents_src, agents_dst)
    elif agents_dst.is_dir():
        _remove_stale_agents_dir(agents_dst)

    scripts_dest = dest / "scripts"
    scripts_dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(plugin_src / "scripts" / "hook_entry.py", scripts_dest / "hook_entry.py")

    # Bundle a copy of frostbyte inside scripts/_pkg so the plugin works even without global pip install
    _sync_pkg_tree(pkg_src, scripts_dest / "_pkg" / "frostbyte")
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

    agents_src = plugin_src / "agents"
    agents_dst = plugin_dir / "agents"
    expected_agents: set[Path] = set()
    if agents_src.is_dir():
        for src_file in sorted(agents_src.rglob("*")):
            if not src_file.is_file():
                continue
            rel_agent = src_file.relative_to(agents_src)
            expected_agents.add(rel_agent)
            dst_file = agents_dst / rel_agent
            if not dst_file.is_file() or _file_sha256(src_file) != _file_sha256(dst_file):
                drifted.append(f"plugin/agents/{rel_agent.as_posix()}")
    if agents_dst.is_dir():
        for dst_file in sorted(agents_dst.rglob("*")):
            if not dst_file.is_file():
                continue
            rel_agent = dst_file.relative_to(agents_dst)
            if rel_agent not in expected_agents:
                drifted.append(f"plugin/agents/{rel_agent.as_posix()} (stale)")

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


_SHADOW_DIR_RE = re.compile(r"\.(?:pre-|bak|backup|old)", re.IGNORECASE)


def audit_gemini_hygiene(
    gemini_dir: Path | None = None,
    *,
    rule_warn_bytes: int = 8192,
) -> dict[str, Any]:
    """Read-only hygiene audit for shadow `.pre-*`/backup plugin/skill dirs, duplicate skills, and oversized rules."""
    base = gemini_dir or (Path.home() / ".gemini")
    shadow_dirs: list[str] = []
    skill_roots: dict[str, list[str]] = {}
    rule_files: list[dict[str, Any]] = []
    oversized_rules: list[dict[str, Any]] = []
    warnings: list[str] = []

    scan_dirs = [
        base / "config" / "plugins",
        base / "config" / "skills",
        base / "antigravity" / "skills",
    ]
    for root in scan_dirs:
        if not root.is_dir():
            continue
        try:
            entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir():
                continue
            if _SHADOW_DIR_RE.search(entry.name):
                shadow_dirs.append(str(entry))
                continue
            if (entry / "SKILL.md").is_file():
                skill_roots.setdefault(entry.name, []).append(str(entry))
            skills_sub = entry / "skills"
            if skills_sub.is_dir():
                try:
                    for sk in sorted(skills_sub.iterdir(), key=lambda p: p.name.lower()):
                        if sk.is_dir():
                            if _SHADOW_DIR_RE.search(sk.name):
                                shadow_dirs.append(str(sk))
                            elif (sk / "SKILL.md").is_file():
                                skill_roots.setdefault(sk.name, []).append(str(sk))
                except OSError:
                    pass

    duplicate_skills = {name: paths for name, paths in sorted(skill_roots.items()) if len(paths) > 1}

    candidate_rules: list[Path] = []
    for p in (base / "GEMINI.md", base / "AGENTS.md"):
        if p.is_file():
            candidate_rules.append(p)
    rules_dir = base / "config" / "rules"
    if rules_dir.is_dir():
        candidate_rules.extend(sorted(rules_dir.glob("*.md")))
    plugins_dir = base / "config" / "plugins"
    if plugins_dir.is_dir():
        try:
            for pdir in sorted(plugins_dir.iterdir(), key=lambda p: p.name.lower()):
                if not pdir.is_dir() or _SHADOW_DIR_RE.search(pdir.name):
                    continue
                rsub = pdir / "rules"
                if rsub.is_dir():
                    candidate_rules.extend(sorted(rsub.glob("*.md")))
        except OSError:
            pass

    seen_rules: set[Path] = set()
    total_rule_bytes = 0
    for rf in candidate_rules:
        resolved = rf.resolve()
        if resolved in seen_rules:
            continue
        seen_rules.add(resolved)
        try:
            size = rf.stat().st_size
        except OSError:
            continue
        total_rule_bytes += size
        item = {"path": str(rf), "bytes": size}
        rule_files.append(item)
        if size > rule_warn_bytes:
            oversized_rules.append(item)

    if shadow_dirs:
        warnings.append(f"Found {len(shadow_dirs)} shadow/backup plugin or skill dir(s) that may cause duplicate injection.")
    if duplicate_skills:
        warnings.append(f"Found {len(duplicate_skills)} duplicate skill name(s): {', '.join(list(duplicate_skills)[:5])}")
    if oversized_rules:
        warnings.append(f"Found {len(oversized_rules)} rule file(s) > {rule_warn_bytes} B.")

    return {
        "gemini_dir": str(base),
        "shadow_dirs": shadow_dirs,
        "duplicate_skills": duplicate_skills,
        "rule_files": rule_files,
        "oversized_rules": oversized_rules,
        "total_rule_bytes": total_rule_bytes,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# OpenAI Codex (CLI + Antigravity IDE Codex Extension) integration
# ---------------------------------------------------------------------------

_AGENTS_BEGIN = "<!-- FROSTBYTE:BEGIN -->"
_AGENTS_END = "<!-- FROSTBYTE:END -->"
_TOML_SECTION_RE = re.compile(r"^\[([^\]]+)\]\s*(?:#.*)?$")


def default_codex_home() -> Path:
    """Return global Codex configuration directory (~/.codex)."""
    return Path.home() / ".codex"


def default_agents_home() -> Path:
    """Return global Codex agent-plugins directory (~/.agents)."""
    return Path.home() / ".agents"


def _quote_cmd_arg(val: str) -> str:
    return '"' + val.replace("\\", "/") + '"'


def _quote_powershell_arg(value: str) -> str:
    escaped = value.replace("\\", "/").replace("'", "''")
    return f"'{escaped}'"


def _toml_str(val: str) -> str:
    escaped = val.replace("\\", "/").replace('"', '\\"')
    return f'"{escaped}"'


def _upsert_toml_section(
    raw_text: str,
    header_aliases: tuple[str, ...],
    canonical_header: str,
    kv_updates: dict[str, str],
    *,
    replace_section: bool = False,
) -> str:
    """Insert or update a TOML ``[section]`` block while preserving all other sections."""
    lines = raw_text.splitlines()
    norm_aliases = {h.strip() for h in header_aliases}
    start_idx: int | None = None
    end_idx: int = len(lines)

    for idx, line in enumerate(lines):
        m = _TOML_SECTION_RE.match(line.strip())
        if not m:
            continue
        sec_name = m.group(1).strip()
        if start_idx is None:
            if sec_name in norm_aliases:
                start_idx = idx
        else:
            end_idx = idx
            break

    kv_lines = [f"{k} = {v}" for k, v in kv_updates.items()]
    if start_idx is None:
        out_lines = list(lines)
        while out_lines and not out_lines[-1].strip():
            out_lines.pop()
        if out_lines:
            out_lines.append("")
        out_lines.append(f"[{canonical_header}]")
        out_lines.extend(kv_lines)
        return "\n".join(out_lines) + "\n"

    if replace_section:
        new_sec = [f"[{canonical_header}]", *kv_lines, ""]
    else:
        existing_body = lines[start_idx + 1 : end_idx]
        filtered_body: list[str] = []
        updated_keys = set(kv_updates.keys())
        for bl in existing_body:
            stripped = bl.strip()
            key_match = re.match(r"^([A-Za-z0-9_-]+)\s*=", stripped)
            if key_match and key_match.group(1) in updated_keys:
                continue
            filtered_body.append(bl)
        while filtered_body and not filtered_body[-1].strip():
            filtered_body.pop()
        new_sec = [lines[start_idx], *filtered_body, *kv_lines, ""]

    out_lines = [*lines[:start_idx], *new_sec, *lines[end_idx:]]
    return "\n".join(out_lines).rstrip() + "\n"


def _merge_codex_agents_md(existing: str, rules_md: str) -> str:
    block = f"{_AGENTS_BEGIN}\n{rules_md.strip()}\n{_AGENTS_END}"
    pattern = re.compile(
        re.escape(_AGENTS_BEGIN) + r".*?" + re.escape(_AGENTS_END),
        re.DOTALL,
    )
    if pattern.search(existing):
        return pattern.sub(block, existing, count=1).rstrip() + "\n"
    cleaned = existing.rstrip()
    return f"{cleaned}\n\n{block}\n" if cleaned else f"{block}\n"


def _merge_codex_hooks_json(
    existing: dict[str, Any],
    *,
    python_exe: str,
    hook_entry: Path,
) -> dict[str, Any]:
    data: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
    hooks_obj = data.get("hooks")
    hooks: dict[str, Any] = dict(hooks_obj) if isinstance(hooks_obj, dict) else {}
    legacy_entry = _quote_cmd_arg(str(hook_entry))
    if sys.platform == "win32":
        entry_arg = _quote_powershell_arg(str(hook_entry))
        command = f"& {_quote_powershell_arg(python_exe)} -X utf8 {entry_arg}"
    else:
        entry_arg = legacy_entry
        command = f"{_quote_cmd_arg(python_exe)} {entry_arg}"

    def user_groups(event: str) -> list[Any]:
        groups = []
        for group in hooks.get(event) or []:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                groups.append(group)
                continue
            retained = [
                item for item in group["hooks"]
                if not (
                    isinstance(item, dict)
                    and any(
                        entry in str(item.get("command") or "")
                        for entry in (legacy_entry, entry_arg)
                    )
                )
            ]
            if retained or not group["hooks"]:
                groups.append({**group, "hooks": retained})
        return groups

    ss_list = user_groups("SessionStart")
    ss_list.append({
        "hooks": [
            {
                "type": "command",
                "command": f"{command} --session-start",
                "timeout": 5,
            }
        ]
    })
    hooks["SessionStart"] = ss_list

    pre_list = user_groups("PreToolUse")
    pre_list.append({
        "matcher": ".*",
        "hooks": [
            {
                "type": "command",
                "command": command,
                "timeout": 5,
            }
        ],
    })
    hooks["PreToolUse"] = pre_list
    data["hooks"] = hooks
    return data


def _install_codex_local_plugin(
    repo_root: Path,
    codex_dir: Path,
    agents_dir: Path,
) -> Path:
    """Install self-contained Codex plugin bundle and register in ~/.agents/plugins/marketplace.json."""
    plugin_src = repo_root / "plugin"
    pkg_src = repo_root / "src" / "frostbyte"
    dest = codex_dir / "plugins" / "frostbyte"
    manifest_dir = dest / ".codex-plugin"
    manifest_dir.mkdir(parents=True, exist_ok=True)

    meta_src = json.loads((plugin_src / "plugin.json").read_text(encoding="utf-8"))
    version = str(meta_src.get("version") or "1.0.0")
    desc = str(meta_src.get("description") or "Token-saving CLI/MCP compressor and MITM prompt cache optimizer.")
    codex_manifest = {
        "name": "frostbyte",
        "version": version,
        "description": desc,
        "author": {"name": "FrostByte"},
        "interface": {
            "displayName": "Antigravity FrostByte",
            "shortDescription": "Token compression, context store, and prompt cache optimizer",
            "category": "Developer Tools",
            "capabilities": [],
        },
    }
    (manifest_dir / "plugin.json").write_text(json.dumps(codex_manifest, indent=2) + "\n", encoding="utf-8")

    rules_dest = dest / "rules"
    rules_dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(plugin_src / "rules" / "AGENTS.md", rules_dest / "AGENTS.md")

    agents_src = plugin_src / "agents"
    agents_dst = dest / "agents"
    if agents_src.is_dir():
        _sync_pkg_tree(agents_src, agents_dst)
    elif agents_dst.is_dir():
        _remove_stale_agents_dir(agents_dst)

    scripts_dest = dest / "scripts"
    scripts_dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(plugin_src / "scripts" / "hook_entry.py", scripts_dest / "hook_entry.py")
    _sync_pkg_tree(pkg_src, scripts_dest / "_pkg" / "frostbyte")

    mkt_path = agents_dir / "plugins" / "marketplace.json"
    mkt_path.parent.mkdir(parents=True, exist_ok=True)
    mkt_data: dict[str, Any] = {
        "name": "local",
        "interface": {"displayName": "Local Plugins"},
        "plugins": [],
    }
    if mkt_path.is_file():
        try:
            loaded = json.loads(mkt_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                mkt_data = loaded
        except (OSError, json.JSONDecodeError):
            pass
    plugins_list = mkt_data.get("plugins")
    if not isinstance(plugins_list, list):
        plugins_list = []
    plugins_list = [p for p in plugins_list if not (isinstance(p, dict) and p.get("name") == "frostbyte")]
    plugins_list.append({
        "name": "frostbyte",
        "source": {"source": "local", "path": "./.codex/plugins/frostbyte"},
        "policy": {"installation": "INSTALLED_BY_DEFAULT", "authentication": "ON_INSTALL"},
        "category": "Developer Tools",
    })
    mkt_data["plugins"] = plugins_list
    mkt_path.write_text(json.dumps(mkt_data, indent=2) + "\n", encoding="utf-8")
    return dest


def install_codex_integration(
    *,
    source_root: Path | None = None,
    codex_home: Path | None = None,
    agents_home: Path | None = None,
    python_executable: str | None = None,
    enable_mcp: bool = True,
    enable_plugin: bool = True,
) -> dict[str, Path]:
    """Install FrostByte hooks, AGENTS.md rules, MCP server, and local plugin for OpenAI Codex."""
    repo_root = source_root or find_repo_root()
    if repo_root is None:
        raise FileNotFoundError("Could not locate frostbyte repository root containing plugin/ and src/frostbyte/")

    codex_dir = codex_home or default_codex_home()
    agents_dir = agents_home or default_agents_home()
    codex_dir.mkdir(parents=True, exist_ok=True)
    py_exe = (python_executable or sys.executable).replace("\\", "/")

    plugin_dir = _install_codex_local_plugin(repo_root, codex_dir, agents_dir)
    hook_entry = plugin_dir / "scripts" / "hook_entry.py"

    # 1. ~/.codex/hooks.json
    hooks_path = codex_dir / "hooks.json"
    existing_hooks: dict[str, Any] = {}
    if hooks_path.is_file():
        try:
            loaded = json.loads(hooks_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                existing_hooks = loaded
        except (OSError, json.JSONDecodeError):
            existing_hooks = {}
    merged_hooks = _merge_codex_hooks_json(existing_hooks, python_exe=py_exe, hook_entry=hook_entry)
    hooks_path.write_text(json.dumps(merged_hooks, indent=2) + "\n", encoding="utf-8")

    # 2. ~/.codex/AGENTS.md
    agents_md_path = codex_dir / "AGENTS.md"
    existing_agents = agents_md_path.read_text(encoding="utf-8") if agents_md_path.is_file() else ""
    rules_md = (repo_root / "plugin" / "rules" / "AGENTS.md").read_text(encoding="utf-8")
    agents_md_path.write_text(_merge_codex_agents_md(existing_agents, rules_md), encoding="utf-8")

    # 3. ~/.codex/config.toml (MCP server + hooks feature + plugin enable)
    config_path = codex_dir / "config.toml"
    toml_text = config_path.read_text(encoding="utf-8") if config_path.is_file() else ""
    if enable_mcp:
        toml_text = _upsert_toml_section(
            toml_text,
            ("mcp_servers.frostbyte",),
            "mcp_servers.frostbyte",
            {
                "command": _toml_str(py_exe),
                "args": f"[{_toml_str(str(hook_entry))}, \"mcp\"]",
            },
            replace_section=True,
        )
    toml_text = _upsert_toml_section(
        toml_text,
        ("features",),
        "features",
        {"hooks": "true"},
        replace_section=False,
    )
    if enable_plugin:
        toml_text = _upsert_toml_section(
            toml_text,
            ('plugins."frostbyte@local"', "plugins.'frostbyte@local'"),
            'plugins."frostbyte@local"',
            {"enabled": "true"},
            replace_section=False,
        )
    tomllib.loads(toml_text)
    config_path.write_text(toml_text, encoding="utf-8")

    return {
        "codex_dir": codex_dir,
        "plugin_dir": plugin_dir,
        "hooks_path": hooks_path,
        "agents_md_path": agents_md_path,
        "config_path": config_path,
        "marketplace_path": agents_dir / "plugins" / "marketplace.json",
    }


def validate_codex_integration(
    codex_home: Path | None = None,
    *,
    agents_home: Path | None = None,
    require_mcp: bool = True,
) -> list[str]:
    """Validate Codex hooks, AGENTS.md, config.toml MCP/features, and local plugin."""
    codex_dir = codex_home or default_codex_home()
    agents_dir = agents_home or default_agents_home()
    errors: list[str] = []

    plugin_dir = codex_dir / "plugins" / "frostbyte"
    for req in (".codex-plugin/plugin.json", "rules/AGENTS.md", "scripts/hook_entry.py"):
        if not (plugin_dir / req).is_file():
            errors.append(f"Missing Codex plugin file: {req}")

    hooks_path = codex_dir / "hooks.json"
    if not hooks_path.is_file():
        errors.append("Missing ~/.codex/hooks.json")
    else:
        try:
            hdata = json.loads(hooks_path.read_text(encoding="utf-8-sig"))
            hooks_obj = hdata.get("hooks") if isinstance(hdata, dict) else None
            if not isinstance(hooks_obj, dict) or not hooks_obj.get("PreToolUse"):
                errors.append("Codex hooks.json missing PreToolUse hook")
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"Invalid Codex hooks.json: {exc}")

    agents_md = codex_dir / "AGENTS.md"
    if not agents_md.is_file() or _AGENTS_BEGIN not in agents_md.read_text(encoding="utf-8"):
        errors.append("Codex AGENTS.md missing FrostByte rule block")

    config_path = codex_dir / "config.toml"
    if not config_path.is_file():
        errors.append("Missing ~/.codex/config.toml")
    else:
        try:
            cfg = tomllib.loads(config_path.read_text(encoding="utf-8"))
            mcp = cfg.get("mcp_servers")
            if require_mcp and (not isinstance(mcp, dict) or "frostbyte" not in mcp):
                errors.append("Codex config.toml missing [mcp_servers.frostbyte]")
            features = cfg.get("features")
            if not isinstance(features, dict) or features.get("hooks") is not True:
                errors.append("Codex config.toml missing features.hooks = true")
        except Exception as exc:
            errors.append(f"Invalid Codex config.toml: {exc}")

    mkt_path = agents_dir / "plugins" / "marketplace.json"
    if not mkt_path.is_file():
        errors.append("Missing ~/.agents/plugins/marketplace.json")
    return errors
