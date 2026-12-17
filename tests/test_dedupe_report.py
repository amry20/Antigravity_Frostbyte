"""Regression tests for read-only `frostbyte dedupe-report`."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from frostbyte import cli, dedupe_report
from frostbyte.config import Config


def _read_dir(data_dir: Path) -> Path:
    return data_dir / "cache" / "read_sessions"


def _guard_dir(data_dir: Path) -> Path:
    return data_dir / "cache" / "guard_sessions"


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
    rep = dedupe_report.build_dedupe_report(data_dir=missing_dir)

    assert not missing_dir.exists()
    assert rep["exit_code"] == 0
    assert rep["summary"]["total_sessions"] == 0
    assert rep["sessions"] == []

    rc_json = cli.main(["dedupe-report", "--data-dir", str(missing_dir), "--json"])
    assert rc_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["summary"]["total_sessions"] == 0
    assert not missing_dir.exists()

    rc_txt = cli.main(["dedupe-report", "--data-dir", str(missing_dir)])
    assert rc_txt == 0
    txt = capsys.readouterr().out
    assert "FrostByte Dedupe & Failure Report" in txt
    assert "No hook read-dedup or ledger session state found." in txt
    assert not missing_dir.exists()


def test_sorting_by_frequency_limit_and_hook_schema(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    now = 1_700_000_000.0
    cfg = Config(data_dir=data_dir)

    # _compact_epoch.json must be ignored as a session
    _write_json(_read_dir(data_dir) / "_compact_epoch.json", {"ts": now - 1000.0}, mtime=now - 1000.0)

    # Session A: 1 warned_once (0 retries) -> warn only, total_incidents=1
    _write_json(
        _read_dir(data_dir) / "sess-low.json",
        {
            "entries": {
                "a.py|1:10:None": {
                    "path": "a.py",
                    "mtime_ns": 1,
                    "size": 100,
                    "ts": now - 10.0,
                    "step_idx": 1,
                    "compact_epoch": 0.0,
                    "warned_once": True,
                    "retry_allows": 0,
                }
            }
        },
        mtime=now - 10.0,
    )

    # Session B: 2 collisions (1 retry) + 2 consecutive failures -> total_incidents=4 (highest)
    _write_json(
        _read_dir(data_dir) / "sess-high.json",
        {
            "entries": {
                "b.py|1:20:None": {
                    "path": "b.py",
                    "mtime_ns": 2,
                    "size": 200,
                    "ts": now - 5.0,
                    "step_idx": 2,
                    "compact_epoch": 0.0,
                    "warned_once": True,
                    "retry_allows": 1,
                },
                "c.py|None:None:None": {
                    "path": "c.py",
                    "mtime_ns": 3,
                    "size": 300,
                    "ts": now - 4.0,
                    "step_idx": 3,
                    "compact_epoch": 0.0,
                    "warned_once": True,
                    "retry_allows": 0,
                },
            }
        },
        mtime=now - 4.0,
    )

    # Session C: 0 collisions, 2 consecutive failures -> total_incidents=2 (middle)
    _write_json(_guard_dir(data_dir) / "sess-mid.json", {"ledger_offset": 0, "last_edit_ts": 0.0}, mtime=now - 3.0)
    _write_json(_guard_dir(data_dir) / "sess-high.json", {"ledger_offset": 0, "last_edit_ts": 0.0}, mtime=now - 3.0)

    ledger_path = data_dir / "ledger.jsonl"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_lines = [
        json.dumps({"session_id": "sess-mid", "cmd": "pytest -q", "exit_code": 1, "ts": now - 20.0}),
        json.dumps({"session_id": "sess-mid", "cmd": "pytest -q", "exit_code": 0, "ts": now - 15.0}),
        json.dumps({"session_id": "sess-mid", "cmd": "pytest -q", "exit_code": 1, "ts": now - 10.0}),
        json.dumps({"session_id": "sess-mid", "cmd": "pytest -q", "exit_code": 1, "ts": now - 5.0}),
        json.dumps({"session_id": "sess-high", "cmd": "ruff check", "exit_code": 2, "ts": now - 8.0}),
        json.dumps({"session_id": "sess-high", "cmd": "ruff check", "exit_code": 2, "ts": now - 2.0}),
    ]
    ledger_path.write_text("\n".join(ledger_lines) + "\n", encoding="utf-8")

    before = _snapshot_tree(data_dir)
    rep = dedupe_report.build_dedupe_report(data_dir=data_dir, cfg=cfg, limit=2, now=now)
    after = _snapshot_tree(data_dir)

    assert before == after
    assert rep["exit_code"] == 1
    assert rep["thresholds"]["guard_repeat_failures"] == 2
    assert rep["summary"]["total_sessions"] == 3
    assert rep["summary"]["returned_sessions"] == 2
    assert rep["summary"]["total_read_dedup_collisions"] == 3
    assert rep["summary"]["total_read_dedup_retries"] == 1
    assert rep["summary"]["max_consecutive_failures"] == 2
    assert rep["summary"]["sessions_over_failure_threshold"] == 2

    # Sorted most frequent first: sess-high (4), sess-mid (2); sess-low (1) capped by limit=2
    assert [s["session_id"] for s in rep["sessions"]] == ["sess-high", "sess-mid"]
    assert rep["sessions"][0]["total_incidents"] == 4
    assert rep["sessions"][0]["read_dedup_collisions"] == 2
    assert rep["sessions"][0]["read_dedup_retries"] == 1
    assert rep["sessions"][0]["consecutive_failures"] == 2
    assert rep["sessions"][0]["consecutive_failure_cmd"] == "ruff check"
    assert rep["sessions"][1]["total_incidents"] == 2

    # CLI --json & --limit
    rc = cli.main(["dedupe-report", "--data-dir", str(data_dir), "--limit", "1", "--json"])
    assert rc == 1
    cli_rep = json.loads(capsys.readouterr().out)
    assert cli_rep["summary"]["total_sessions"] == 3
    assert len(cli_rep["sessions"]) == 1
    assert cli_rep["sessions"][0]["session_id"] == "sess-high"


def test_corrupt_truncated_and_partial_state_is_safe_and_readonly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "corrupt_data"
    now = time.time()

    # Corrupt JSON, NaN JSON, and partial .tmp file
    rd = _read_dir(data_dir)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "sess-bad.json").write_text("{corrupt", encoding="utf-8")
    (rd / "sess-nan.json").write_text('{"entries": {"x": {"ts": NaN}}}', encoding="utf-8")
    (rd / ".sess-half.json.tmp.1234").write_text('{"entries": {', encoding="utf-8")

    gd = _guard_dir(data_dir)
    gd.mkdir(parents=True, exist_ok=True)
    (gd / "sess-guardbad.json").write_text("[]", encoding="utf-8")

    # Truncated / corrupt ledger.jsonl mixed with valid line
    ledger_path = data_dir / "ledger.jsonl"
    ledger_path.write_text(
        '{"session_id": "sess-ok", "cmd": "pytest", "exit_code": 1, "ts": ' + str(now - 5.0) + "}\n"
        '{"session_id": "sess-ok", "cmd": "trunc\n',
        encoding="utf-8",
    )

    before = _snapshot_tree(data_dir)
    rc = cli.main(["dedupe-report", "--data-dir", str(data_dir), "--json"])
    after = _snapshot_tree(data_dir)

    assert before == after
    assert rc == 1
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["summary"]["corrupt_files"] >= 3
    assert parsed["summary"]["partial_files"] == 1
    assert parsed["summary"]["corrupt_ledger_lines"] == 1


def test_clean_warn_and_invalid_limit_exit_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "warn_data"
    now = 1_700_000_000.0
    _write_json(
        _read_dir(data_dir) / "sess-warn.json",
        {
            "entries": {
                "x.py|None:None:None": {
                    "path": "x.py",
                    "ts": now - 5.0,
                    "warned_once": True,
                    "retry_allows": 0,
                }
            }
        },
        mtime=now - 5.0,
    )

    rep = dedupe_report.build_dedupe_report(data_dir=data_dir, now=now)
    assert rep["sessions"][0]["status"] == "warn"
    assert rep["exit_code"] == 0

    rc_bad = cli.main(["dedupe-report", "--data-dir", str(data_dir), "--limit", "0"])
    assert rc_bad == 2
    assert "--limit must be >= 1" in capsys.readouterr().err
