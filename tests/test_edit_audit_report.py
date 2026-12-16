"""Regression tests for read-only `frostbyte edit-audit`."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from frostbyte import cli, edit_audit_report
from frostbyte.config import Config


def _read_dir(data_dir: Path) -> Path:
    return data_dir / "cache" / "read_sessions"


def _guard_dir(data_dir: Path) -> Path:
    return data_dir / "cache" / "guard_sessions"


def _collab_dir(data_dir: Path) -> Path:
    return data_dir / "collab"


def _write_json(path: Path, payload: Any, *, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _snapshot_tree(root: Path) -> dict[str, tuple[str, int]]:
    snap: dict[str, tuple[str, int]] = {}
    if not root.exists():
        return snap
    for p in sorted(root.rglob("*")):
        if p.is_file():
            digest = hashlib.sha256(p.read_bytes()).hexdigest()
            snap[str(p.relative_to(root))] = (digest, p.stat().st_mtime_ns)
    return snap


def test_missing_data_dir_is_readonly_and_useful(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing_dir = tmp_path / "no_such_data_dir"
    rep = edit_audit_report.build_edit_audit_report(data_dir=missing_dir)

    assert not missing_dir.exists()
    assert rep["exit_code"] == 0
    assert rep["summary"]["total_sessions"] == 0
    assert rep["sessions"] == []

    rc_json = cli.main(["edit-audit", "--data-dir", str(missing_dir), "--json"])
    assert rc_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["summary"]["total_sessions"] == 0
    assert not missing_dir.exists()

    rc_txt = cli.main(["edit-audit", "--data-dir", str(missing_dir)])
    assert rc_txt == 0
    out_txt = capsys.readouterr().out
    assert "No session hook state recorded yet." in out_txt
    assert not missing_dir.exists()


def test_multi_session_summary_limit_default_10_and_metrics(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    now = 1_700_000_000.0

    # Create 12 clean sessions with increasing mtime so newest-first ordering is deterministic
    for idx in range(12):
        sid = f"sess_{idx:02d}"
        ts = now - (12 - idx) * 10.0
        _write_json(
            _read_dir(data_dir) / f"{sid}.json",
            {
                "entries": {
                    f"/repo/file_{idx}.py|1:20:None": {
                        "path": f"/repo/file_{idx}.py",
                        "ts": ts,
                        "warned_once": idx == 11,
                        "retry_allows": 1 if idx == 11 else 0,
                    },
                    f"/repo/file_{idx}.py|21:40:None": {
                        "path": f"/repo/file_{idx}.py",
                        "ts": ts,
                        "warned_once": False,
                        "retry_allows": 0,
                    },
                    f"/repo/other_{idx}.py|None:None:None": {
                        "path": f"/repo/other_{idx}.py",
                        "ts": ts,
                        "warned_once": False,
                        "retry_allows": 0,
                    },
                }
            },
            mtime=ts,
        )
        _write_json(
            _guard_dir(data_dir) / f"{sid}.json",
            {
                "last_edit_ts": ts,
                "ledger_offset": 0,
                "no_diff_tool_turns": 0,
            },
            mtime=ts,
        )
        _write_json(
            _collab_dir(data_dir) / f"{sid}.json",
            {
                "modified_files": [f"src/mod_{idx}.py"],
                "updated_at": ts,
            },
            mtime=ts,
        )

    before_snap = _snapshot_tree(data_dir)

    # Default limit is 10
    rc_default = cli.main(["edit-audit", "--data-dir", str(data_dir), "--json"])
    assert rc_default == 0
    rep_default = json.loads(capsys.readouterr().out)
    assert rep_default["limit"] == 10
    assert rep_default["summary"]["total_sessions"] == 12
    assert rep_default["summary"]["returned_sessions"] == 10
    assert len(rep_default["sessions"]) == 10
    assert rep_default["sessions"][0]["session_id"] == "sess_11"
    assert rep_default["sessions"][0]["files_read"] == 2
    assert rep_default["sessions"][0]["read_entries"] == 3
    assert rep_default["sessions"][0]["files_edited_count"] == 1
    assert rep_default["sessions"][0]["read_dedup_collisions"] == 1
    assert rep_default["sessions"][0]["read_dedup_retries"] == 1

    # Explicit --limit 4
    rc_lim = cli.main(["edit-audit", "--data-dir", str(data_dir), "--limit", "4", "--json"])
    assert rc_lim == 0
    rep_lim = json.loads(capsys.readouterr().out)
    assert rep_lim["limit"] == 4
    assert len(rep_lim["sessions"]) == 4

    # Text mode shows truncation hint
    rc_txt = cli.main(["edit-audit", "--data-dir", str(data_dir)])
    assert rc_txt == 0
    txt = capsys.readouterr().out
    assert "showing 10 of 12 sessions" in txt
    assert "sess_11" in txt

    assert _snapshot_tree(data_dir) == before_snap


def test_single_session_ledger_consecutive_failures_and_thresholds(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    now = 1_700_005_000.0
    cfg = Config(
        data_dir=data_dir,
        guard_repeat_failures=2,
        guard_max_no_diff_turns=4,
        guard_session_ttl_seconds=300,
    )

    sid = "sess_fail_01"
    _write_json(
        _read_dir(data_dir) / f"{sid}.json",
        {
            "entries": {
                "/repo/a.py|None:None:None": {
                    "path": "/repo/a.py",
                    "ts": now - 20.0,
                    "warned_once": False,
                    "retry_allows": 0,
                }
            }
        },
        mtime=now - 20.0,
    )
    _write_json(
        _collab_dir(data_dir) / f"{sid}.json",
        {"modified_files": ["src/a.py", "src/b.py"], "updated_at": now - 15.0},
        mtime=now - 15.0,
    )

    # First ledger line is before ledger_offset (e.g. before last edit); next 2 are failures after offset
    line_old = json.dumps({"session_id": sid, "cmd": "pytest -q", "exit_code": 1, "ts": now - 50.0}) + "\n"
    line_new_1 = json.dumps({"session_id": sid, "cmd": "pytest -q", "exit_code": 1, "ts": now - 10.0}) + "\n"
    line_new_2 = json.dumps({"session_id": sid, "cmd": "pytest -q", "exit_code": 1, "ts": now - 5.0}) + "\n"
    ledger_path = data_dir / "ledger.jsonl"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text(line_old + line_new_1 + line_new_2, encoding="utf-8")

    offset = len(line_old.encode("utf-8"))
    _write_json(
        _guard_dir(data_dir) / f"{sid}.json",
        {"last_edit_ts": now - 15.0, "ledger_offset": offset, "no_diff_tool_turns": 1},
        mtime=now - 5.0,
    )

    rep = edit_audit_report.build_edit_audit_report(cfg=cfg, session=sid, now=now)
    assert rep["mode"] == "single"
    assert rep["found"] is True
    assert rep["exit_code"] == 1  # consecutive_failures (2) >= guard_repeat_failures (2)
    s = rep["sessions"][0]
    assert s["status"] == "attention"
    assert s["consecutive_failures"] == 2
    assert s["consecutive_failure_cmd"] == "pytest -q"
    assert s["files_edited"] == ["src/a.py", "src/b.py"]
    assert s["files_edited_count"] == 2

    txt = edit_audit_report.format_edit_audit_report(rep)
    assert f"session {sid} [ATTENTION]" in txt
    assert "Consecutive failures: 2/2 (pytest -q)" in txt
    assert "Edited files: src/a.py, src/b.py" in txt

    # Missing session in --session mode returns exit code 1
    rc_missing = cli.main(["edit-audit", "--data-dir", str(data_dir), "--session", "no_such_sid", "--json"])
    assert rc_missing == 1
    parsed_missing = json.loads(capsys.readouterr().out)
    assert parsed_missing["found"] is False
    assert parsed_missing["exit_code"] == 1


def test_corrupt_truncated_partial_and_incomplete_sessions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    now = 1_700_010_000.0

    # 1. Truncated JSON in read_sessions
    rdir = _read_dir(data_dir)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "sess_corrupt.json").write_text('{"entries": {"/a": ', encoding="utf-8")

    # 2. Half-written temp file from another process
    (rdir / ".sess_writing.json.tmp.9999").write_text('{"entries": {', encoding="utf-8")

    # 3. Incomplete old session: guard_sessions has last_edit_ts, but no collab file
    _write_json(
        _guard_dir(data_dir) / "sess_incomplete.json",
        {"last_edit_ts": now - 120.0, "ledger_offset": 0, "no_diff_tool_turns": 0},
        mtime=now - 120.0,
    )

    # 4. Corrupt line in ledger.jsonl
    ledger_path = data_dir / "ledger.jsonl"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text('{"session_id": "sess_incomplete", "cmd": "ls", "exit_code": 0}\n{truncated_line\n', encoding="utf-8")

    before_snap = _snapshot_tree(data_dir)

    rep = edit_audit_report.build_edit_audit_report(data_dir=data_dir, now=now)
    assert rep["exit_code"] == 1
    assert rep["summary"]["corrupt_files"] == 1
    assert rep["summary"]["partial_files"] == 1
    assert rep["summary"]["corrupt_ledger_lines"] == 1

    by_sid = {s["session_id"]: s for s in rep["sessions"]}
    assert by_sid["sess_corrupt"]["status"] == "corrupt"
    assert by_sid["sess_corrupt"]["files_read"] == 0
    assert by_sid["sess_incomplete"]["incomplete"] is True
    assert by_sid["sess_incomplete"]["has_edit_timestamp"] is True
    assert by_sid["sess_incomplete"]["files_edited_count"] == 0

    txt = edit_audit_report.format_edit_audit_report(rep)
    assert "0*" in txt
    assert "Warnings: corrupt_files=1, partial_files=1, corrupt_ledger_lines=1" in txt

    # CLI --json remains valid JSON (allow_nan=False)
    rc_json = cli.main(["edit-audit", "--data-dir", str(data_dir), "--json"])
    assert rc_json == 1
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["summary"]["corrupt_files"] == 1

    assert _snapshot_tree(data_dir) == before_snap


def test_cli_invalid_args_return_2(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["edit-audit", "--limit", "0"]) == 2
    assert cli.main(["edit-audit", "--limit", "-3"]) == 2
    assert cli.main(["edit-audit", "--session", ""]) == 2
    assert cli.main(["edit-audit", "--session", "../escape"]) == 2
    assert cli.main(["edit-audit", "--session", "a/b"]) == 2
    capsys.readouterr()
