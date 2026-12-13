import json
from pathlib import Path

from frostbyte.batch_tools import (
    batch_search,
    run_checks,
    session_snapshot,
    unwrap_windows_shell_wrapper,
)
from frostbyte.hook import handle_hook_stdin, handle_session_start
from frostbyte.output_budget import INLINE_BYTE_CAP, SNAPSHOT_BYTE_CAP


def test_unwrap_windows_shell_wrapper() -> None:
    assert unwrap_windows_shell_wrapper('powershell -NoProfile -Command "pytest -q"') == "pytest -q"
    assert unwrap_windows_shell_wrapper("pwsh -c 'git status --short'") == "git status --short"
    # Pipelines or non-allowlisted cmdlets stay wrapped
    assert unwrap_windows_shell_wrapper('powershell -Command "Get-ChildItem | Select-Object -First 3"').startswith("powershell")


def test_run_checks_concurrent_compact_and_budget() -> None:
    res = run_checks(
        [
            'python -c "print(\'ok-one\')"',
            'python -c "import sys; print(\'boom\'); sys.exit(2)"',
        ],
        concurrency=2,
        compact=True,
    )
    assert res["passed"] == 1
    assert res["failed"] == 1
    assert "[PASS]" in res["text"]
    assert "[FAIL(rc=2)]" in res["text"]
    assert len(res["text"].encode("utf-8")) <= INLINE_BYTE_CAP


def test_batch_search_mixed_queries(tmp_path: Path) -> None:
    (tmp_path / "alpha.py").write_text("def target_symbol():\n    return 42\n", encoding="utf-8")
    (tmp_path / "beta.txt").write_text("hello world\n", encoding="utf-8")
    res = batch_search(
        [
            {"type": "text", "pattern": "target_symbol"},
            {"type": "glob", "pattern": "*.txt"},
            {"type": "fuzzy", "pattern": "alp"},
        ],
        root=str(tmp_path),
    )
    assert res["count"] == 3
    assert "alpha.py" in res["text"]
    assert "beta.txt" in res["text"]
    assert len(res["text"].encode("utf-8")) <= INLINE_BYTE_CAP


def test_session_snapshot_respects_size_cap() -> None:
    snap = session_snapshot(".")
    assert "[Workspace Snapshot:" in snap
    assert len(snap.encode("utf-8")) <= SNAPSHOT_BYTE_CAP


def test_session_start_hook_inject_steps(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    out = handle_session_start({"workspacePaths": [str(tmp_path)]})
    steps = out.get("injectSteps", [])
    assert len(steps) == 1
    msg = steps[0]["systemMessage"]["systemMessage"]
    assert "[Workspace Snapshot:" in msg
    assert "[FrostByte Tool Policy]" in msg
    assert "codebase-memory-mcp" in msg
    assert "frostbyte read" in msg
    assert "frostbyte edit" in msg
    assert len(msg.encode("utf-8")) <= SNAPSHOT_BYTE_CAP

    raw = handle_hook_stdin(json.dumps({"hookEventName": "SessionStart", "cwd": str(tmp_path)}))
    parsed = json.loads(raw)
    assert parsed["injectSteps"][0]["systemMessage"]["systemMessage"].startswith("[Workspace Snapshot:")


def test_plugin_hooks_json_has_session_start() -> None:
    hooks_path = Path("plugin/hooks.json")
    data = json.loads(hooks_path.read_text(encoding="utf-8"))
    ss = data["frostbyte"]["SessionStart"]
    assert isinstance(ss, list) and ss
    assert "--session-start" in ss[0]["command"]


def test_split_git_args_preserves_windows_backslashes_and_unquotes() -> None:
    from frostbyte.batch_tools import _split_git_args

    assert _split_git_args(r"log -n 5 -- src\frostbyte\cli.py") == [
        "log",
        "-n",
        "5",
        "--",
        r"src\frostbyte\cli.py",
    ]
    assert _split_git_args(r'log --grep="fix bug" -- "src\my dir\cli.py"') == [
        "log",
        "--grep=fix bug",
        "--",
        r"src\my dir\cli.py",
    ]


def test_batch_search_git_unmatched_quote_and_single_file(tmp_path: Path) -> None:
    target = tmp_path / "only.py"
    target.write_text("needle = 123\n", encoding="utf-8")
    res = batch_search(
        [
            {"type": "git", "pattern": 'log --grep="unclosed'},
            {"type": "text", "pattern": "needle", "path": "only.py"},
            {"type": "regex", "pattern": "[unclosed", "path": "only.py"},
        ],
        root=str(tmp_path),
    )
    assert "(invalid git query:" in res["text"]
    assert "only.py:1:needle = 123" in res["text"]
    assert "(invalid regex:" in res["text"]
