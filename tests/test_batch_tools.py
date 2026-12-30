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
    assert "fb_map" in msg
    assert "fb_doc_drift" in msg
    assert "fb_impact" in msg
    assert "fb_diagnose" in msg
    assert "fb_read_slices(bundle=true)" in msg
    assert "fb_apply_edits" in msg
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
    target.write_text("needle = 123\nflag = '--no-heading'\n", encoding="utf-8")
    res = batch_search(
        [
            {"type": "git", "pattern": 'log --grep="unclosed'},
            {"type": "text", "pattern": "needle", "path": "only.py"},
            {"type": "text", "pattern": "--no-heading", "path": "only.py"},
            {"type": "regex", "pattern": "[unclosed", "path": "only.py"},
        ],
        root=str(tmp_path),
    )
    assert "(invalid git query:" in res["text"]
    assert "only.py:1:needle = 123" in res["text"]
    assert "only.py:2:flag = '--no-heading'" in res["text"]
    assert "(invalid regex:" in res["text"]


def test_batch_search_blocks_mutating_git_flags(tmp_path: Path) -> None:
    res = batch_search(
        [
            {"type": "git", "pattern": "branch -D main"},
            {"type": "git", "pattern": "branch new-branch"},
            {"type": "git", "pattern": "branch -v new-branch"},
            {"type": "git", "pattern": "tag -d v1.0"},
            {"type": "git", "pattern": "tag new-tag"},
            {"type": "git", "pattern": "remote add evil https://example.com/r.git"},
            {"type": "git", "pattern": "log --output=leak.txt"},
            {"type": "git", "pattern": "status", "path": "missing_dir"},
            {"type": "text", "pattern": "anything", "limit": None},
        ],
        root=str(tmp_path),
    )
    assert "(blocked mutating git branch flag:" in res["text"]
    assert "(blocked mutating git branch creation)" in res["text"]
    assert "(blocked mutating git tag flag:" in res["text"]
    assert "(blocked mutating git tag creation)" in res["text"]
    assert "(blocked non-readonly git remote action:" in res["text"]
    assert "(blocked unsafe git flag:" in res["text"]
    assert "(path not found: missing_dir)" in res["text"]

    from frostbyte.batch_tools import _validate_readonly_git_args

    assert _validate_readonly_git_args(["branch", "-a"]) is None
    assert _validate_readonly_git_args(["branch", "--list", "main"]) is None
    assert _validate_readonly_git_args(["branch", "--merged", "main"]) is None


def test_batch_search_missing_path_and_binary_skip_and_empty_check(tmp_path: Path) -> None:
    from unittest.mock import patch

    (tmp_path / "payload.bin").write_bytes(b"\x00\x01secret_token\x02")
    (tmp_path / "notes.txt").write_text("secret_token\n", encoding="utf-8")

    with patch("frostbyte.batch_tools.shutil.which", return_value=None):
        res = batch_search(
            [
                {"type": "regex", "pattern": "anything", "path": "missing_dir"},
                {"type": "text", "pattern": "secret_token"},
            ],
            root=str(tmp_path),
        )
    assert "(path not found: missing_dir)" in res["text"]
    assert "notes.txt:1:secret_token" in res["text"]
    assert "payload.bin" not in res["text"]

    chk = run_checks(["   "])
    assert chk["failed"] == 1
    assert "(empty command)" in chk["text"]


def test_session_snapshot_preserves_complete_top_level_dirs_without_midword_omission(
    tmp_path: Path,
) -> None:
    from frostbyte.batch_tools import session_snapshot

    expected_dirs = [f"Module_{i:02d}_SeismicCore" for i in range(18)]
    for d in expected_dirs:
        sub_root = tmp_path / d
        sub_root.mkdir()
        for j in range(6):
            (sub_root / f"SubComponent_{j:02d}_LongName").mkdir()
    for k in range(10):
        (tmp_path / f"root_config_{k:02d}.json").write_text("{}", encoding="utf-8")

    snap = session_snapshot(str(tmp_path), max_bytes=1536)
    assert len(snap.encode("utf-8")) <= 1536
    assert "omitted" not in snap
    assert f"Tree (all {len(expected_dirs)} top-level dirs):" in snap
    for d in expected_dirs:
        assert f"{d}/" in snap


def test_session_snapshot_detects_workspace_stack_markers(tmp_path: Path) -> None:
    (tmp_path / "SeismicApp.sln").write_text("", encoding="utf-8")
    (tmp_path / "Directory.Build.props").write_text(
        "<Project><PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup></Project>",
        encoding="utf-8",
    )
    (tmp_path / "makefile.nt").write_text("all:\n", encoding="utf-8")
    (tmp_path / "ringserver").mkdir()
    (tmp_path / "package.json").write_text(
        json.dumps({"devDependencies": {"esbuild": "^0.24.0"}}),
        encoding="utf-8",
    )
    (tmp_path / "tsconfig.json").write_text("{}", encoding="utf-8")

    snap = session_snapshot(str(tmp_path))
    assert "Stack: .NET 10 (SeismicApp.sln) | Earthworm C | Ringserver | Node/TS (package.json + esbuild)" in snap


def test_session_snapshot_detects_multiple_dotnet_target_frameworks(tmp_path: Path) -> None:
    (tmp_path / "NSI-AD24_NEO1_SYS.sln").write_text("", encoding="utf-8")
    # Alphabetically first utility project targets net8.0; main projects target net10.0
    (tmp_path / "A_Utility").mkdir()
    (tmp_path / "A_Utility" / "Utility.csproj").write_text(
        "<Project><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>",
        encoding="utf-8",
    )
    (tmp_path / "src" / "MainApi").mkdir(parents=True)
    (tmp_path / "src" / "MainApi" / "MainApi.csproj").write_text(
        "<Project><PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup></Project>",
        encoding="utf-8",
    )
    (tmp_path / "src" / "Worker").mkdir(parents=True)
    (tmp_path / "src" / "Worker" / "Worker.csproj").write_text(
        "<Project><PropertyGroup><TargetFrameworks>net10.0;net8.0</TargetFrameworks></PropertyGroup></Project>",
        encoding="utf-8",
    )

    snap = session_snapshot(str(tmp_path))
    assert "Stack: .NET 10 / .NET 8 (NSI-AD24_NEO1_SYS.sln)" in snap


def test_session_snapshot_detects_polyglot_monorepo_versions_and_respects_cbmignore(tmp_path: Path) -> None:
    (tmp_path / ".cbmignore").write_text("vendored_go/\n", encoding="utf-8")
    (tmp_path / "vendored_go").mkdir()
    (tmp_path / "vendored_go" / "go.mod").write_text("module vendored\n\ngo 1.21\n", encoding="utf-8")

    (tmp_path / "rust_core").mkdir()
    (tmp_path / "rust_core" / "Cargo.toml").write_text(
        '[package]\nname = "core"\nedition = "2024"\n', encoding="utf-8"
    )
    (tmp_path / "py_tools").mkdir()
    (tmp_path / "py_tools" / "pyproject.toml").write_text(
        '[project]\nname = "tools"\nrequires-python = ">=3.11"\n', encoding="utf-8"
    )
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "package.json").write_text(
        json.dumps({"devDependencies": {"vite": "^6.0.0"}}), encoding="utf-8"
    )
    (tmp_path / "web" / "tsconfig.json").write_text("{}", encoding="utf-8")
    (tmp_path / "firmware").mkdir()
    (tmp_path / "firmware" / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.16)\n", encoding="utf-8")
    (tmp_path / "firmware" / "sdkconfig").write_text("CONFIG_IDF_TARGET=\"esp32s3\"\n", encoding="utf-8")

    snap = session_snapshot(str(tmp_path))
    assert "ESP-IDF C/C++ (firmware/CMakeLists.txt)" in snap
    assert "Python >=3.11 (py_tools/pyproject.toml)" in snap
    assert "Node/TS (web/package.json + Vite)" in snap
    assert "Rust 2024 (rust_core/Cargo.toml)" in snap
    # Ignored in .cbmignore must NOT pollute Stack
    assert "Go 1.21" not in snap



