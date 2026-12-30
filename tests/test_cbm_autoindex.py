"""Unit & integration tests for CBM auto-enroll (cbm_index.py + SessionStart/PreInvocation)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from unittest import mock

import pytest

from frostbyte import cbm_bridge, cbm_index, headshot, hook
from frostbyte.config import Config


def _make_fake_cli_script(tmp_path: Path, db_dir: Path, *, fail: bool = False) -> Path:
    script = tmp_path / "fake_cbm_cli.py"
    code = f"""
import json, sqlite3, sys
from pathlib import Path

args = sys.argv[1:]
if {fail!r}:
    sys.stderr.write("mock index failure\\n")
    raise SystemExit(2)

# Parse JSON payload with repo_path (official codebase-memory-mcp CLI contract)
payload = json.loads(args[-1])
repo_path = Path(payload["repo_path"]).resolve()
db_dir = Path({str(db_dir)!r})
db_dir.mkdir(parents=True, exist_ok=True)
db_path = db_dir / "fake-auto.db"
con = sqlite3.connect(str(db_path))
con.executescript('''
    CREATE TABLE IF NOT EXISTS projects (name TEXT, root_path TEXT);
    CREATE TABLE IF NOT EXISTS nodes (
        id INTEGER PRIMARY KEY,
        project TEXT,
        name TEXT,
        qualified_name TEXT,
        label TEXT,
        file_path TEXT,
        start_line INTEGER,
        end_line INTEGER
    );
    CREATE TABLE IF NOT EXISTS edges (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project TEXT,
        source_id INTEGER,
        target_id INTEGER,
        type TEXT
    );
''')
con.execute("DELETE FROM projects")
con.execute("INSERT INTO projects (name, root_path) VALUES (?, ?)", ("fake-auto", str(repo_path)))
con.execute("DELETE FROM nodes")
con.execute(
    "INSERT INTO nodes (id, project, name, qualified_name, label, file_path, start_line, end_line) "
    "VALUES (1, 'fake-auto', 'alpha_fn', 'fake-auto.app.alpha_fn', 'Function', 'app.py', 1, 2)"
)
con.commit()
con.close()
print(json.dumps({{"status": "ok", "repo_path": str(repo_path)}}))
"""
    script.write_text(code.strip() + "\n", encoding="utf-8")
    return script


def _make_workspace(tmp_path: Path, name: str = "proj") -> Path:
    ws = tmp_path / name
    (ws / ".git").mkdir(parents=True, exist_ok=True)
    (ws / "app.py").write_text("def alpha_fn(x):\n    return x + 1\n", encoding="utf-8")
    return ws


def test_safe_workspace_validation_rejects_home_root_and_no_marker(tmp_path: Path) -> None:
    ok_home, r_home, _ = cbm_index.is_safe_indexable_workspace(Path.home())
    assert ok_home is False
    assert r_home == "home_or_ancestor"

    root_dir = Path(tmp_path.anchor)
    ok_root, r_root, _ = cbm_index.is_safe_indexable_workspace(root_dir)
    assert ok_root is False
    assert r_root in {"filesystem_root", "home_or_ancestor"}

    unmarked = tmp_path / "plain_dir"
    unmarked.mkdir()
    ok_unm, r_unm, _ = cbm_index.is_safe_indexable_workspace(unmarked)
    assert ok_unm is False
    assert r_unm == "no_project_marker"

    marked = _make_workspace(tmp_path, "valid_proj")
    ok_m, r_m, res_p = cbm_index.is_safe_indexable_workspace(marked)
    assert ok_m is True
    assert r_m == "ok"
    assert res_p == marked.resolve()


def test_detached_spawn_kwargs_close_stdio_and_prevent_windows_hang() -> None:
    kw = cbm_index._detached_spawn_kwargs()
    assert kw["stdin"] == subprocess.DEVNULL
    assert kw["stdout"] == subprocess.DEVNULL
    assert kw["stderr"] == subprocess.DEVNULL
    assert kw["close_fds"] is True
    assert kw["shell"] is False
    if os.name == "nt":
        assert kw["creationflags"] & subprocess.CREATE_NO_WINDOW
        assert kw["creationflags"] & subprocess.DETACHED_PROCESS
        assert kw["creationflags"] & subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        assert kw.get("start_new_session") is True


def test_build_index_command_uses_official_cli_and_repo_path_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _make_workspace(tmp_path)
    fake_bin = tmp_path / "codebase-memory-mcp.exe"
    fake_bin.write_text("stub", encoding="utf-8")
    monkeypatch.delenv("FROSTBYTE_CBM_INDEX_CMD", raising=False)
    monkeypatch.setenv("FROSTBYTE_CBM_BIN", str(fake_bin))

    argv = cbm_index.build_index_command(ws)
    assert argv is not None
    assert argv[0] == str(fake_bin.resolve())
    assert argv[1:5] == ["cli", "--quiet", "--json", "index_repository"]
    parsed = json.loads(argv[5])
    assert parsed == {"repo_path": str(ws)}


def test_auto_index_end_to_end_session_start_negative_cache_and_ast_to_cbm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _make_workspace(tmp_path, "fresh_ws")
    db_dir = tmp_path / "cbm_dbs"
    data_dir = tmp_path / "fb_data"
    cli_script = _make_fake_cli_script(tmp_path, db_dir)

    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(db_dir))
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(data_dir))
    monkeypatch.setenv("FROSTBYTE_CBM_AUTO_INDEX", "1")
    monkeypatch.setenv(
        "FROSTBYTE_CBM_INDEX_CMD",
        json.dumps([sys.executable, str(cli_script), "cli", "--quiet", "--json", "index_repository", "{json_args}"]),
    )
    cbm_bridge.invalidate_cbm_db_cache()

    # Before DB exists: find_cbm_db returns None and headshot falls back to AST
    assert cbm_bridge.find_cbm_db(ws) is None
    pack_ast = headshot.build_headshot_pack("cek `alpha_fn` di app.py", ws, auto_index_cbm=False)
    assert pack_ast.source == "ast"

    # Trigger via SessionStart with explicit workspacePaths -> non-blocking detached worker
    t0 = time.perf_counter()
    res_ss = hook.handle_session_start(
        {"workspacePaths": [str(ws)], "conversationId": "sid-autoidx"},
        config=Config(data_dir=data_dir),
    )
    elapsed = time.perf_counter() - t0
    assert isinstance(res_ss, dict)
    assert elapsed < 4.5  # never blocks or hangs SessionStart 5s timeout

    # Wait up to 8s for detached worker to finish and create fake DB
    deadline = time.monotonic() + 8.0
    found = None
    while time.monotonic() < deadline:
        found = cbm_bridge.find_cbm_db(ws)
        if found is not None:
            break
        time.sleep(0.1)

    assert found is not None, "Detached worker DB should become visible promptly (short negative cache + mtime)"
    # Next turn automatically uses CBM!
    pack_cbm = headshot.build_headshot_pack("cek `alpha_fn` di app.py", ws, auto_index_cbm=False)
    assert pack_cbm.source in {"cbm", "mixed"}
    assert any(t["qualname"] == "alpha_fn" for t in pack_cbm.targets)

    # State and log files written cleanly
    state = json.loads((data_dir / "cbm_index_state.json").read_text(encoding="utf-8"))
    ws_key = cbm_index._workspace_key(ws.resolve())
    assert state["workspaces"][ws_key]["status"] == "done"
    log_lines = [json.loads(ln) for ln in (data_dir / "cbm_index_log.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert any(r["status"] == "done" and r["ws_key"] == ws_key for r in log_lines)


def test_implicit_cwd_does_not_trigger_and_kill_switch_and_concurrency_and_stale_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _make_workspace(tmp_path, "guard_ws")
    db_dir = tmp_path / "empty_dbs"
    data_dir = tmp_path / "fb_data"
    cli_script = _make_fake_cli_script(tmp_path, db_dir)
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(db_dir))
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(data_dir))
    monkeypatch.setenv("FROSTBYTE_CBM_AUTO_INDEX", "1")
    monkeypatch.setenv(
        "FROSTBYTE_CBM_INDEX_CMD",
        json.dumps([sys.executable, str(cli_script), "{json_args}"]),
    )
    cbm_bridge.invalidate_cbm_db_cache()

    # 1. Implicit cwd must NOT trigger indexing
    r_imp = cbm_index.ensure_workspace_indexed(ws, explicit=False, data_dir=data_dir)
    assert r_imp["status"] == "skipped"
    assert r_imp["reason"] == "implicit_cwd"

    # 2. Kill switch disables indexing
    with mock.patch.dict(os.environ, {"FROSTBYTE_CBM_AUTO_INDEX": "0"}):
        r_off = cbm_index.ensure_workspace_indexed(ws, explicit=True, data_dir=data_dir)
    assert r_off["status"] == "disabled"

    # 3. Single-flight: in-flight running state prevents duplicate spawn
    ws_key = cbm_index._workspace_key(ws.resolve())
    cbm_index._update_workspace_state(
        data_dir,
        ws_key,
        {"root": str(ws.resolve()), "status": "running", "started_at": time.time(), "updated_at": time.time(), "pid": 99999},
    )
    with mock.patch("subprocess.Popen") as m_popen:
        r_dup = cbm_index.ensure_workspace_indexed(ws, explicit=True, data_dir=data_dir)
        assert r_dup["status"] == "running"
        assert r_dup["reason"] == "already_in_flight"
        m_popen.assert_not_called()

    # 4. Stale running (> timeout + grace) self-heals and spawns again
    cbm_index._update_workspace_state(
        data_dir,
        ws_key,
        {"root": str(ws.resolve()), "status": "running", "started_at": time.time() - 500.0, "updated_at": time.time() - 500.0, "pid": 99999},
    )
    fake_proc = mock.MagicMock(pid=43210)
    with mock.patch("subprocess.Popen", return_value=fake_proc) as m_popen:
        r_heal = cbm_index.ensure_workspace_indexed(ws, explicit=True, data_dir=data_dir)
        assert r_heal["status"] == "spawned"
        assert m_popen.call_count == 1

    # 5. Failed worker sets cooldown
    fail_script = _make_fake_cli_script(tmp_path, db_dir, fail=True)
    monkeypatch.setenv(
        "FROSTBYTE_CBM_INDEX_CMD",
        json.dumps([sys.executable, str(fail_script), "{json_args}"]),
    )
    rec_fail = cbm_index.run_index_worker(ws, data_dir=data_dir)
    assert rec_fail["status"] == "failed"
    r_cool = cbm_index.ensure_workspace_indexed(ws, explicit=True, data_dir=data_dir)
    assert r_cool["status"] == "cooldown"
    assert r_cool["reason"] == "recent_failure"


def test_detached_worker_passes_pythonpath_without_editable_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    ws = _make_workspace(tmp_path, "pypath_ws")
    db_dir = tmp_path / "empty_dbs"
    data_dir = tmp_path / "fb_data"
    cli_script = _make_fake_cli_script(tmp_path, db_dir)
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(db_dir))
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(data_dir))
    monkeypatch.setenv("FROSTBYTE_CBM_AUTO_INDEX", "1")
    monkeypatch.setenv(
        "FROSTBYTE_CBM_INDEX_CMD",
        json.dumps([sys.executable, str(cli_script), "{json_args}"]),
    )
    monkeypatch.delenv("PYTHONPATH", raising=False)
    cbm_bridge.invalidate_cbm_db_cache()

    expected_pkg_parent = str(Path(cbm_index.__file__).resolve().parent.parent)
    fake_proc = mock.MagicMock(pid=54321)
    with mock.patch("subprocess.Popen", return_value=fake_proc) as m_popen:
        res = cbm_index.ensure_workspace_indexed(ws, explicit=True, data_dir=data_dir)
        assert res["status"] == "spawned"
        assert m_popen.call_count == 1
        kwargs = m_popen.call_args.kwargs
        assert kwargs.get("cwd") == str(data_dir.resolve())
        env = kwargs.get("env") or {}
        py_parts = str(env.get("PYTHONPATH") or "").split(os.pathsep)
        assert expected_pkg_parent in py_parts

    # Real subprocess with -S (no site-packages / no editable install) imports frostbyte.cbm_index via worker env
    proc = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            "import os, sys; sys.path[:0] = os.environ['PYTHONPATH'].split(os.pathsep); "
            "import frostbyte.cbm_index as m; print(m.__name__)",
        ],
        env=cbm_index._worker_env(),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert "frostbyte.cbm_index" in proc.stdout
