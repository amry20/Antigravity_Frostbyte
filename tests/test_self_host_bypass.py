from pathlib import Path

import pytest

from frostbyte.config import Config
from frostbyte.edit_guards import (
    ReadTracker,
    check_python_local_imports,
    is_self_host_workspace,
    self_host_bypass_enabled,
)
from frostbyte.hook import process_hook_payload


def _make_fake_frostbyte_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "FrostByteRepo"
    pkg = repo / "src" / "frostbyte"
    pkg.mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname = "frostbyte"\n', encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "edit_guards.py").write_text("# marker\n", encoding="utf-8")
    (pkg / "headshot.py").write_text("x = 1\n", encoding="utf-8")
    (pkg / "helper.py").write_text("def real():\n    return 1\n", encoding="utf-8")
    return repo


def test_is_self_host_workspace_detection(tmp_path: Path) -> None:
    repo = _make_fake_frostbyte_repo(tmp_path)
    outside = tmp_path / "OtherProject"
    outside.mkdir()
    (outside / "app.py").write_text("x = 1\n", encoding="utf-8")

    assert is_self_host_workspace(repo) is True
    assert is_self_host_workspace(repo / "src" / "frostbyte" / "headshot.py") is True
    assert is_self_host_workspace(repo / "src" / "frostbyte") is True
    assert is_self_host_workspace(outside) is False
    assert is_self_host_workspace(outside / "app.py") is False
    assert is_self_host_workspace(None) is False


def test_self_host_bypasses_read_gate_but_other_projects_stay_guarded(tmp_path: Path) -> None:
    repo = _make_fake_frostbyte_repo(tmp_path)
    outside = tmp_path / "OtherProject"
    outside.mkdir()
    other_file = outside / "app.py"
    other_file.write_text("x = 1\n", encoding="utf-8")
    repo_file = repo / "src" / "frostbyte" / "headshot.py"

    tracker = ReadTracker(persist_path=tmp_path / "state.json")
    assert tracker.check_edit(
        repo_file, display_path="src/frostbyte/headshot.py",
        target_start=1, target_end=5, require_raw_read=True,
    ) is None
    assert tracker.check_edit(
        other_file, display_path="app.py",
        target_start=1, target_end=1, require_raw_read=True,
    ) is not None


def test_self_host_bypasses_import_member_scope_gates(tmp_path: Path) -> None:
    repo = _make_fake_frostbyte_repo(tmp_path)
    target = repo / "src" / "frostbyte" / "headshot.py"
    new_text = "from frostbyte.helper import missing_symbol\n"

    assert check_python_local_imports(
        target, new_text, "", root=repo, display_name="src/frostbyte/headshot.py"
    ) == []

    from frostbyte.ast_member_guard import check_python_members_and_kwargs
    from frostbyte.ast_scope_guard import check_python_scope_and_control_flow

    assert check_python_members_and_kwargs(
        target, "def f():\n    return 1\n", "", root=repo, display_name="src/frostbyte/headshot.py"
    ) == []
    assert check_python_scope_and_control_flow(
        target, "def f():\n    return missing_name\n", "", display_name="src/frostbyte/headshot.py"
    ) == []


def test_self_host_hook_payload_bypasses_deny_only_inside_frostbyte_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FROSTBYTE_SELF_HOST_BYPASS", raising=False)
    repo = _make_fake_frostbyte_repo(tmp_path)
    cfg = Config(data_dir=tmp_path / "data", guard_urls=True)
    url_args = {"url": "https://github.com/octocat/Hello-World/blob/main/README.md"}

    inside = process_hook_payload(
        {
            "conversationId": "cid-self-host",
            "hookEventName": "PreToolUse",
            "cwd": str(repo),
            "toolCall": {"name": "web_fetch", "args": url_args},
        },
        config=cfg,
    )
    assert inside == {"decision": "allow"}

    relative_edit = process_hook_payload(
        {
            "conversationId": "cid-self-host",
            "hookEventName": "PreToolUse",
            "cwd": str(repo),
            "toolCall": {"name": "edit_file", "args": {"Path": "src/frostbyte/headshot.py"}},
        },
        config=cfg,
    )
    assert relative_edit == {"decision": "allow"}

    denied = process_hook_payload(
        {
            "conversationId": "cid-other",
            "hookEventName": "PreToolUse",
            "cwd": str(tmp_path / "OtherProject"),
            "toolCall": {"name": "web_fetch", "args": url_args},
        },
        config=cfg,
    )
    assert denied["decision"] == "deny"


def test_self_host_bypass_can_be_disabled_by_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_fake_frostbyte_repo(tmp_path)
    repo_file = repo / "src" / "frostbyte" / "headshot.py"
    monkeypatch.setenv("FROSTBYTE_SELF_HOST_BYPASS", "0")
    assert self_host_bypass_enabled() is False
    tracker = ReadTracker(persist_path=tmp_path / "state.json")
    assert tracker.check_edit(
        repo_file, display_path="src/frostbyte/headshot.py",
        target_start=1, target_end=5, require_raw_read=True,
    ) is not None
