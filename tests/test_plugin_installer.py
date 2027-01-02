"""Tests for plugin_installer sync and validation."""

from __future__ import annotations

import json
from pathlib import Path

from frostbyte.plugin_installer import (
    audit_gemini_hygiene,
    check_plugin_sync,
    install_mcp_config,
    install_plugin,
    validate_plugin_dir,
)


def _make_fake_repo(root: Path) -> Path:
    plugin = root / "plugin"
    (plugin / "rules").mkdir(parents=True)
    (plugin / "agents").mkdir(parents=True)
    (plugin / "scripts").mkdir(parents=True)
    (plugin / "plugin.json").write_text('{"name": "frostbyte"}', encoding="utf-8")
    (plugin / "hooks.json").write_text(json.dumps({"PreToolUse": []}), encoding="utf-8")
    (plugin / "rules" / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
    (plugin / "agents" / "fb-challenger.md").write_text("---\nname: fb-challenger\n---\n", encoding="utf-8")
    (plugin / "scripts" / "hook_entry.py").write_text("# entry\n", encoding="utf-8")

    pkg = root / "src" / "frostbyte"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text('__version__ = "0.1.0"\n', encoding="utf-8")
    (pkg / "hook.py").write_text("def run(): return 1\n", encoding="utf-8")
    return root


def test_install_and_sync_clean(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path / "repo")
    target = tmp_path / "installed"
    install_plugin(source_root=repo, target_dir=target)

    assert check_plugin_sync(target, source_root=repo) == []
    assert validate_plugin_dir(target, check_sync=True, source_root=repo) == []


def test_detects_plugin_and_pkg_drift(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path / "repo")
    target = tmp_path / "installed"
    install_plugin(source_root=repo, target_dir=target)

    # Modify repo plugin file, agent file, & pkg file
    (repo / "plugin" / "rules" / "AGENTS.md").write_text("# Updated Rules\n", encoding="utf-8")
    (repo / "plugin" / "agents" / "fb-challenger.md").write_text("---\nname: fb-challenger\n---\nupdated\n", encoding="utf-8")
    (repo / "src" / "frostbyte" / "hook.py").write_text("def run(): return 2\n", encoding="utf-8")

    issues = validate_plugin_dir(target, check_sync=True, source_root=repo)
    assert len(issues) == 1
    assert "out of sync" in issues[0]
    assert "plugin/rules/AGENTS.md" in issues[0]
    assert "plugin/agents/fb-challenger.md" in issues[0]
    assert "frostbyte/hook.py" in issues[0]


def test_install_mcp_config_preserves_existing_servers(tmp_path: Path) -> None:
    cfg = tmp_path / "mcp_config.json"
    cfg.write_text(
        json.dumps({"mcpServers": {"codebase-memory": {"command": "cbm", "args": []}}}),
        encoding="utf-8",
    )
    out = install_mcp_config(config_path=cfg, python_executable="python3")
    assert out == cfg
    loaded = json.loads(cfg.read_text(encoding="utf-8"))
    assert "codebase-memory" in loaded["mcpServers"]
    assert loaded["mcpServers"]["frostbyte"] == {
        "command": "python3",
        "args": ["-m", "frostbyte.cli", "mcp"],
    }


def test_audit_gemini_hygiene_detects_shadow_dups_and_oversized_rules(tmp_path: Path) -> None:
    gdir = tmp_path / ".gemini"
    (gdir / "config" / "plugins" / "my-plug.pre-2026").mkdir(parents=True)
    (gdir / "config" / "plugins" / "my-plug" / "rules").mkdir(parents=True)
    (gdir / "config" / "plugins" / "my-plug" / "rules" / "AGENTS.md").write_text("x" * 100, encoding="utf-8")
    (gdir / "config" / "skills" / "dup-skill").mkdir(parents=True)
    (gdir / "config" / "skills" / "dup-skill" / "SKILL.md").write_text("# skill\n", encoding="utf-8")
    (gdir / "antigravity" / "skills" / "dup-skill").mkdir(parents=True)
    (gdir / "antigravity" / "skills" / "dup-skill" / "SKILL.md").write_text("# skill\n", encoding="utf-8")
    (gdir / "GEMINI.md").write_text("r" * 9000, encoding="utf-8")

    rep = audit_gemini_hygiene(gdir, rule_warn_bytes=8192)
    assert len(rep["shadow_dirs"]) == 1
    assert "my-plug.pre-2026" in rep["shadow_dirs"][0]
    assert "dup-skill" in rep["duplicate_skills"]
    assert len(rep["oversized_rules"]) == 1
    assert rep["total_rule_bytes"] == 9100
    assert len(rep["warnings"]) == 3


def test_install_antigravity_pre_invocation_hook_merges_existing(tmp_path: Path) -> None:
    from frostbyte.plugin_installer import install_antigravity_pre_invocation_hook

    hooks_file = tmp_path / "hooks.json"
    hooks_file.write_text('{"custom-hook": {"PreToolUse": []}}\n', encoding="utf-8")
    pdir = tmp_path / "plugins" / "frostbyte"
    out = install_antigravity_pre_invocation_hook(
        hooks_path=hooks_file,
        plugin_dir=pdir,
        python_executable="python",
    )
    assert out == hooks_file
    parsed = json.loads(hooks_file.read_text(encoding="utf-8"))
    assert "custom-hook" in parsed
    assert "frostbyte-pre-invocation" in parsed
    cmd = parsed["frostbyte-pre-invocation"]["PreInvocation"][0]["command"]
    assert "--pre-invocation" in cmd
    assert "hook_entry.py" in cmd
    assert "frostbyte-pre-tool-use" in parsed
    pre_entry = parsed["frostbyte-pre-tool-use"]["PreToolUse"][0]
    assert "call_mcp_tool" in pre_entry["matcher"]
    assert "view_file" in pre_entry["matcher"]
    assert "hook_entry.py" in pre_entry["hooks"][0]["command"]
    assert "frostbyte-post-tool-use" in parsed
    ptu_entry = parsed["frostbyte-post-tool-use"]["PostToolUse"][0]
    assert "call_mcp_tool" in ptu_entry["matcher"]
    assert "--post-tool-use" in ptu_entry["hooks"][0]["command"]


def test_removes_stale_agents_when_repo_agents_dir_deleted(tmp_path: Path) -> None:
    import shutil

    repo = _make_fake_repo(tmp_path / "repo")
    target = tmp_path / "installed"
    install_plugin(source_root=repo, target_dir=target)
    assert (target / "agents" / "fb-challenger.md").is_file()

    shutil.rmtree(repo / "plugin" / "agents")
    drifted = check_plugin_sync(target, source_root=repo)
    assert len(drifted) == 1
    assert "plugin/agents/fb-challenger.md (stale)" in drifted[0]

    install_plugin(source_root=repo, target_dir=target)
    assert not (target / "agents").exists()
    assert check_plugin_sync(target, source_root=repo) == []
