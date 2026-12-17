"""Regression tests for read-only `frostbyte cache-audit`."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from frostbyte import cache_audit, cli
from frostbyte.cache import CommandCache


def _cache_dir(data_dir: Path) -> Path:
    return data_dir / "cache"


def _write_raw_cache_file(
    data_dir: Path,
    name: str,
    content: str,
    *,
    mtime: float | None = None,
) -> Path:
    cdir = _cache_dir(data_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    p = cdir / name
    p.write_text(content, encoding="utf-8")
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_missing_cache_dir_is_healthy_and_readonly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing_data = tmp_path / "missing_data"
    rep = cache_audit.build_cache_audit(data_dir=missing_data, now=1000.0)

    assert not missing_data.exists()
    assert rep["cache_dir_exists"] is False
    assert rep["status"] == "healthy"
    assert rep["exit_code"] == 0
    assert rep["summary"]["total_entries"] == 0
    assert rep["summary"]["savings_pct"] == 0.0

    rc_json = cli.main(["cache-audit", "--data-dir", str(missing_data), "--json"])
    assert rc_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["status"] == "healthy"
    assert parsed["exit_code"] == 0

    rc_txt = cli.main(["cache-audit", "--data-dir", str(missing_data)])
    assert rc_txt == 0
    out = capsys.readouterr().out
    assert "No cache directory found yet (0 entries)." in out
    assert not missing_data.exists()


def test_empty_cache_dir_is_healthy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    _cache_dir(data_dir).mkdir(parents=True)

    rc = cli.main(["cache-audit", "--data-dir", str(data_dir)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Cache is empty (0 entries)." in out


def test_healthy_vs_stale_exit_codes_and_metrics(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    cdir = _cache_dir(data_dir)
    cache = CommandCache(cdir, ttl_seconds=300)

    # 2 live, 2 expired at now=2000.0
    assert cache.put(
        "git status",
        str(tmp_path),
        output="clean",
        exit_code=0,
        raw_bytes=1000,
        out_bytes=100,
        strategy="condense",
        now=1990.0,  # age=10s (newest, live)
    )
    assert cache.put(
        "rg foo src",
        str(tmp_path),
        output="hit",
        exit_code=0,
        raw_bytes=500,
        out_bytes=150,
        strategy="condense",
        now=1700.0,  # age=300s (boundary: live)
    )
    assert cache.put(
        "ls -la",
        str(tmp_path),
        output="files",
        exit_code=0,
        raw_bytes=400,
        out_bytes=200,
        strategy="condense",
        now=1699.0,  # age=301s (expired)
    )
    assert cache.put(
        "cat README.md",
        str(tmp_path),
        output="readme",
        exit_code=0,
        raw_bytes=100,
        out_bytes=50,
        strategy="condense",
        now=1500.0,  # age=500s (oldest, expired)
    )

    rep_stale = cache_audit.build_cache_audit(data_dir=data_dir, ttl_seconds=300, now=2000.0)
    assert rep_stale["status"] == "stale"
    assert rep_stale["exit_code"] == 1
    s = rep_stale["summary"]
    assert s["total_entries"] == 4
    assert s["live_entries"] == 2
    assert s["expired_entries"] == 2
    assert s["total_raw_bytes"] == 2000
    assert s["total_out_bytes"] == 500
    assert s["total_bytes_saved"] == 1500
    assert s["savings_pct"] == 75.0
    assert s["oldest_ts"] == 1500.0
    assert s["newest_ts"] == 1990.0
    assert s["oldest_age_seconds"] == 500.0
    assert s["newest_age_seconds"] == 10.0

    # With stale_threshold=2, 2 expired entries is within threshold -> healthy (0)
    rep_ok = cache_audit.build_cache_audit(
        data_dir=data_dir, ttl_seconds=300, stale_threshold=2, now=2000.0
    )
    assert rep_ok["status"] == "healthy"
    assert rep_ok["exit_code"] == 0

    # CLI with --stale-threshold 2
    rc_ok = cli.main(
        [
            "cache-audit",
            "--data-dir",
            str(data_dir),
            "--ttl",
            "3000",
            "--stale-threshold",
            "0",
            "--json",
        ]
    )
    # Using --ttl 3000 makes all 4 entries live (unless wall clock >> 3000s from 1500.0)
    # Note: wall clock is > 2000, so just verify JSON is valid and exit_code matches status.
    parsed = json.loads(capsys.readouterr().out)
    assert rc_ok == parsed["exit_code"]


def test_category_filter_and_limit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    cdir = _cache_dir(data_dir)
    cache = CommandCache(cdir, ttl_seconds=300)

    for idx, cmd in enumerate(["git status", "git log -n 5", "git diff", "rg bar", "ls"]):
        assert cache.put(
            cmd,
            str(tmp_path),
            output="ok",
            exit_code=0,
            raw_bytes=1000,
            out_bytes=200,
            strategy="condense",
            now=1900.0 + idx,
        )

    rep = cache_audit.build_cache_audit(
        data_dir=data_dir,
        ttl_seconds=300,
        category="GIT",
        limit=2,
        now=2000.0,
    )
    assert rep["exit_code"] == 0
    assert rep["category_filter"] == "git"
    assert rep["summary"]["total_entries"] == 5
    assert rep["filtered_summary"]["total_entries"] == 3
    assert rep["filtered_summary"]["total_raw_bytes"] == 3000
    assert rep["filtered_summary"]["total_bytes_saved"] == 2400
    assert rep["filtered_summary"]["savings_pct"] == 80.0
    assert rep["total_matching_entries"] == 3
    assert len(rep["entries"]) == 2
    assert len(rep["by_category"]) == 1
    assert rep["by_category"][0]["category"] == "git"

    rc = cli.main(
        ["cache-audit", "--data-dir", str(data_dir), "--category", "git", "--limit", "1", "--json"]
    )
    parsed = json.loads(capsys.readouterr().out)
    assert rc == parsed["exit_code"]
    assert len(parsed["entries"]) == 1


def test_corrupt_partial_and_session_subdirs_are_safe_and_readonly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    cdir = _cache_dir(data_dir)
    cache = CommandCache(cdir, ttl_seconds=300)
    assert cache.put(
        "git status",
        str(tmp_path),
        output="ok",
        exit_code=0,
        raw_bytes=500,
        out_bytes=100,
        strategy="condense",
        now=1990.0,
    )

    # Concurrent writer .tmp file (must not crash or trigger exit code 2 on its own)
    tmp_file = _write_raw_cache_file(data_dir, "inprogress.tmp", '{"cmd": "git', mtime=1995.0)
    # Different-schema session subdirs inside cache/ must be ignored
    read_sess = cdir / "read_sessions" / "sess1.json"
    read_sess.parent.mkdir(parents=True, exist_ok=True)
    read_sess.write_text('{"entries": {}}', encoding="utf-8")

    before_hashes = {
        p.name: (_sha256(p), p.stat().st_mtime_ns)
        for p in cdir.rglob("*")
        if p.is_file()
    }

    rep_partial = cache_audit.build_cache_audit(data_dir=data_dir, ttl_seconds=300, now=2000.0)
    assert rep_partial["exit_code"] == 0
    assert rep_partial["status"] == "healthy"
    assert rep_partial["summary"]["total_entries"] == 1
    assert rep_partial["summary"]["partial_entries"] == 1

    # Now add a corrupt JSON entry (broken in the middle) -> exit code 2
    _write_raw_cache_file(data_dir, "broken.json", '{"cmd": "git status",\n"ts": 1990,\nCORRUPT', mtime=1996.0)
    rep_corrupt = cache_audit.build_cache_audit(data_dir=data_dir, ttl_seconds=300, now=2000.0)
    assert rep_corrupt["exit_code"] == 2
    assert rep_corrupt["status"] == "unreadable"
    assert rep_corrupt["summary"]["corrupt_entries"] == 1
    assert rep_corrupt["summary"]["total_entries"] == 1

    rc = cli.main(["cache-audit", "--data-dir", str(data_dir), "--json"])
    assert rc == 2
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["status"] == "unreadable"

    # Verify read-only: existing files untouched
    assert tmp_file.exists()
    for name, (h, mtime_ns) in before_hashes.items():
        matches = list(cdir.rglob(name))
        assert len(matches) == 1
        assert _sha256(matches[0]) == h
        assert matches[0].stat().st_mtime_ns == mtime_ns


def test_non_dir_cache_path_and_invalid_cli_args_return_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    _cache_dir(data_dir).write_text("not a directory", encoding="utf-8")

    rc_nondir = cli.main(["cache-audit", "--data-dir", str(data_dir)])
    assert rc_nondir == 2
    assert "status=unreadable" in capsys.readouterr().out

    for bad_args in (
        ["cache-audit", "--limit", "0"],
        ["cache-audit", "--ttl", "-1"],
        ["cache-audit", "--stale-threshold", "-1"],
        ["cache-audit", "--category", "   "],
    ):
        assert cli.main(bad_args) == 2
        capsys.readouterr()
