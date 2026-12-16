"""Regression tests for streaming, read-only `frostbyte ledger-report`."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import threading
import time
from typing import Any
from unittest import mock

import pytest

from frostbyte import cli, ledger_report
from frostbyte.ledger import SavingsLedger


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_missing_ledger_is_readonly_and_useful(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "does_not_exist" / "ledger.jsonl"
    report = ledger_report.build_ledger_report(missing)

    assert not missing.exists()
    assert not missing.parent.exists()
    assert report["exists"] is False
    assert report["status"] == "missing"
    assert report["total_entries"] == 0
    assert report["time_range"]["oldest_ts"] is None
    assert report["time_range"]["newest_ts"] is None

    rc = cli.main(["ledger-report", "--path", str(missing), "--json"])
    assert rc == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["status"] == "missing"

    rc_text = cli.main(["ledger-report", "--path", str(missing)])
    assert rc_text == 0
    out_text = capsys.readouterr().out
    assert "does not exist yet" in out_text


def test_empty_and_whitespace_ledger(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    empty_file = tmp_path / "ledger.jsonl"
    empty_file.write_text("", encoding="utf-8")

    rep1 = ledger_report.build_ledger_report(empty_file)
    assert rep1["exists"] is True
    assert rep1["status"] == "empty"
    assert rep1["total_entries"] == 0

    empty_file.write_text("\n   \n\t\n", encoding="utf-8")
    rep2 = ledger_report.build_ledger_report(empty_file)
    assert rep2["status"] == "empty"
    assert rep2["blank_lines"] == 3

    rc = cli.main(["ledger-report", "--path", str(empty_file)])
    assert rc == 0
    assert "empty (0 entries)" in capsys.readouterr().out


def test_savings_ledger_aggregation_categories_commands_and_timerange(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lpath = tmp_path / "ledger.jsonl"
    sl = SavingsLedger(lpath)
    sl.record(
        cmd="pytest -q",
        cwd=str(tmp_path),
        raw_bytes=4000,
        out_bytes=1000,
        est_tokens_saved=750,
        exit_code=0,
        cached=False,
        strategy="clean",
        ts="2026-12-15T10:00:00Z",
    )
    sl.record(
        cmd="git status",
        cwd=str(tmp_path),
        raw_bytes=800,
        out_bytes=200,
        est_tokens_saved=150,
        exit_code=0,
        cached=True,
        strategy="clean",
        ts="2026-12-15T10:05:00Z",
    )
    sl.record(
        cmd="frostbyte refs Foo",
        cwd=str(tmp_path),
        raw_bytes=2000,
        out_bytes=500,
        est_tokens_saved=375,
        exit_code=0,
        cached=False,
        strategy="refs_scan",
        ts="2026-12-15T09:50:00Z",
    )
    # Entry without strategy -> uncategorized
    lpath.open("a", encoding="utf-8").write(
        json.dumps(
            {
                "ts": "2026-12-15T10:10:00Z",
                "cmd": "custom_tool",
                "raw_bytes": 1000,
                "out_bytes": 400,
                "est_tokens_saved": 150,
            }
        )
        + "\n"
    )

    before_hash = _sha256(lpath)
    rc = cli.main(["ledger-report", "--path", str(lpath), "--json"])
    assert rc == 0
    assert _sha256(lpath) == before_hash

    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "ok"
    assert data["total_entries"] == 4
    assert data["cache_hits"] == 1
    assert data["total_raw_bytes"] == 7800
    assert data["total_out_bytes"] == 2100
    assert data["total_bytes_saved"] == 5700
    assert data["total_est_tokens_saved"] == 1425
    assert data["time_range"]["oldest_ts"] == "2026-12-15T09:50:00Z"
    assert data["time_range"]["newest_ts"] == "2026-12-15T10:10:00Z"
    assert data["time_range"]["span_seconds"] == 1200.0

    cats = {c["category"]: c for c in data["by_category"]}
    assert cats["clean"]["entries"] == 2
    assert cats["clean"]["est_tokens_saved"] == 900
    assert cats["refs_scan"]["entries"] == 1
    assert cats["uncategorized"]["entries"] == 1

    # Human-readable output
    rc_txt = cli.main(["ledger-report", "--path", str(lpath)])
    assert rc_txt == 0
    txt = capsys.readouterr().out
    assert "AntigravityFrostByte Ledger Report (ok)" in txt
    assert "2026-12-15T09:50:00Z .. 2026-12-15T10:10:00Z" in txt
    assert "By category:" in txt
    assert "Top commands" in txt


def test_mitm_ledger_schema_supported_without_misleading_tokens(tmp_path: Path) -> None:
    lpath = tmp_path / "mitm_ledger.jsonl"
    rows = [
        {
            "ts": 1700000000.0,
            "host": "generativelanguage.googleapis.com",
            "stage": "tail_only",
            "raw_chars": 5000,
            "out_chars": 1200,
            "prefix_saved_chars": 300,
        },
        {
            "ts": 1700000060.0,
            "host": "chatgpt.com",
            "stage": "compact",
            "raw_chars": 3000,
            "out_chars": 1000,
        },
    ]
    lpath.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    rep = ledger_report.build_ledger_report(lpath)
    assert rep["status"] == "ok"
    assert rep["total_entries"] == 2
    assert rep["total_raw_bytes"] == 8000
    assert rep["total_out_bytes"] == 2200
    assert rep["total_bytes_saved"] == 6100  # (5000-1200+300) + (3000-1000)
    assert rep["total_est_tokens_saved"] == 0  # not fabricated when absent
    assert rep["time_range"]["span_seconds"] == 60.0
    cats = {c["category"]: c for c in rep["by_category"]}
    assert "tail_only" in cats
    assert "compact" in cats


def test_corrupt_json_non_finite_and_incomplete_tail_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lpath = tmp_path / "ledger.jsonl"
    content = "\n".join(
        [
            json.dumps({"ts": "2026-12-15T01:00:00Z", "cmd": "ok1", "strategy": "clean", "raw_bytes": 1000, "out_bytes": 200, "est_tokens_saved": 200}),
            "{corrupt json in middle",
            "[1, 2, 3]",
            '{"ts": "2026-12-15T02:00:00Z", "cmd": "nan_row", "raw_bytes": NaN, "out_bytes": 100}',
            json.dumps({"ts": "2026-12-15T03:00:00Z", "cmd": "ok2", "strategy": "clean", "raw_bytes": 500, "out_bytes": 100, "est_tokens_saved": 100}),
            '{"ts": "2026-12-15T04:00:00Z", "cmd": "truncated_tail"',  # no trailing newline
        ]
    )
    lpath.write_bytes(content.encode("utf-8"))
    before_hash = _sha256(lpath)

    rc = cli.main(["ledger-report", "--path", str(lpath), "--json"])
    assert rc == 0
    assert _sha256(lpath) == before_hash

    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "partial"
    assert data["total_entries"] == 2
    assert data["corrupt_lines"] == 4
    assert data["corrupt_sample_lines"] == [2, 3, 4, 6]
    assert data["incomplete_tail_line"] is True
    assert data["total_bytes_saved"] == 1200
    assert data["total_est_tokens_saved"] == 300
    assert any("incomplete trailing line" in w for w in data["warnings"])


def test_limit_behavior_exact_and_truncated(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lpath = tmp_path / "ledger.jsonl"
    lines = [
        json.dumps(
            {
                "ts": f"2026-12-15T00:0{i}:00Z",
                "cmd": f"cmd_{i}",
                "strategy": "clean",
                "raw_bytes": 1000,
                "out_bytes": 500,
                "est_tokens_saved": 125,
            }
        )
        for i in range(5)
    ]
    lpath.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Exact limit == 5 -> all 5 scanned, limit_reached is False
    rep_exact = ledger_report.build_ledger_report(lpath, limit=5)
    assert rep_exact["scanned_lines"] == 5
    assert rep_exact["total_entries"] == 5
    assert rep_exact["limit_reached"] is False
    assert rep_exact["status"] == "ok"

    # Limit < 5 -> stops after 3 non-empty lines, limit_reached is True
    rep_trunc = ledger_report.build_ledger_report(lpath, limit=3)
    assert rep_trunc["scanned_lines"] == 3
    assert rep_trunc["total_entries"] == 3
    assert rep_trunc["limit_reached"] is True
    assert rep_trunc["status"] == "partial"
    assert rep_trunc["total_est_tokens_saved"] == 375
    assert any("--limit 3" in w for w in rep_trunc["warnings"])

    # Invalid limits rejected with exit code 2
    assert cli.main(["ledger-report", "--path", str(lpath), "--limit", "0"]) == 2
    assert cli.main(["ledger-report", "--path", str(lpath), "--limit", "-3"]) == 2
    assert cli.main(["ledger-report", "--path", str(lpath), "--top", "0"]) == 2
    _ = capsys.readouterr()


def test_streaming_does_not_read_whole_file_when_limited(tmp_path: Path) -> None:
    lpath = tmp_path / "large_ledger.jsonl"
    with lpath.open("w", encoding="utf-8") as fh:
        for i in range(5000):
            fh.write(
                json.dumps(
                    {
                        "ts": "2026-12-15T12:00:00Z",
                        "cmd": "bulk",
                        "strategy": "clean",
                        "raw_bytes": 100,
                        "out_bytes": 20,
                        "est_tokens_saved": 20,
                    }
                )
                + "\n"
            )

    orig_open = Path.open
    lines_iterated = 0

    class _CountingFile:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __enter__(self) -> "_CountingFile":
            self._inner.__enter__()
            return self

        def __exit__(self, *args: Any) -> Any:
            return self._inner.__exit__(*args)

        def __iter__(self) -> "_CountingFile":
            return self

        def __next__(self) -> str:
            nonlocal lines_iterated
            line = next(self._inner)
            lines_iterated += 1
            return line

    def _wrapped_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        fh = orig_open(self, *args, **kwargs)
        if self == lpath:
            return _CountingFile(fh)
        return fh

    with mock.patch.object(Path, "open", _wrapped_open):
        rep = ledger_report.build_ledger_report(lpath, limit=5)

    assert rep["limit_reached"] is True
    assert rep["total_entries"] == 5
    # Only 6 lines read (5 within limit + 1st line past limit to detect truncation)
    assert lines_iterated == 6


def test_concurrent_writer_and_oserror_resilience(tmp_path: Path) -> None:
    lpath = tmp_path / "concurrent_ledger.jsonl"
    sl = SavingsLedger(lpath)
    sl.record(
        cmd="seed",
        cwd=str(tmp_path),
        raw_bytes=500,
        out_bytes=100,
        est_tokens_saved=100,
        exit_code=0,
        strategy="clean",
    )

    stop_flag = threading.Event()
    writer_errors: list[Exception] = []

    def _writer() -> None:
        try:
            for i in range(40):
                if stop_flag.is_set():
                    break
                sl.record(
                    cmd=f"worker_{i}",
                    cwd=str(tmp_path),
                    raw_bytes=400,
                    out_bytes=100,
                    est_tokens_saved=75,
                    exit_code=0,
                    strategy="clean",
                )
                time.sleep(0.002)
        except Exception as exc:  # pragma: no cover
            writer_errors.append(exc)

    t = threading.Thread(target=_writer, daemon=True)
    t.start()
    try:
        for _ in range(15):
            rep = ledger_report.build_ledger_report(lpath)
            assert rep["status"] in {"ok", "partial"}
            assert rep["total_entries"] >= 1
            time.sleep(0.002)
    finally:
        stop_flag.set()
        t.join(timeout=2.0)

    assert not writer_errors

    # Simulate PermissionError / OSError on open
    with mock.patch.object(Path, "open", side_effect=PermissionError("locked by another process")):
        rep_err = ledger_report.build_ledger_report(lpath)
    assert rep_err["status"] == "unreadable"
    assert rep_err["total_entries"] == 0
    assert "locked by another process" in (rep_err["error"] or "")
    assert "unable to read ledger" in ledger_report.format_ledger_report(rep_err)


def test_default_config_ledger_path_via_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "fb_data"
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(data_dir))
    sl = SavingsLedger(data_dir / "ledger.jsonl")
    sl.record(
        cmd="echo hi",
        cwd=str(tmp_path),
        raw_bytes=200,
        out_bytes=50,
        est_tokens_saved=37,
        exit_code=0,
        strategy="clean",
    )

    rc = cli.main(["ledger-report", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["total_entries"] == 1
    assert out["total_est_tokens_saved"] == 37
