"""Regression tests for read-only `frostbyte cache-report`."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from frostbyte import cache_report, cli
from frostbyte.cache import CommandCache, cache_key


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


def test_missing_cache_dir_is_readonly_and_useful(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing_data = tmp_path / "missing_data"
    rep = cache_report.build_cache_report(data_dir=missing_data, now=1000.0)

    assert not missing_data.exists()
    assert rep["cache_dir_exists"] is False
    assert rep["cache_dir_is_dir"] is False
    assert rep["exit_code"] == 0
    assert rep["summary"]["total_entries"] == 0
    assert rep["summary"]["live_entries"] == 0
    assert rep["summary"]["expired_entries"] == 0
    assert rep["summary"]["total_file_bytes"] == 0
    assert rep["summary"]["oldest_age_seconds"] is None
    assert rep["summary"]["newest_age_seconds"] is None

    rc_json = cli.main(["cache-report", "--data-dir", str(missing_data), "--json"])
    assert rc_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["cache_dir_exists"] is False
    assert parsed["summary"]["total_entries"] == 0

    rc_txt = cli.main(["cache-report", "--data-dir", str(missing_data)])
    assert rc_txt == 0
    out = capsys.readouterr().out
    assert "No cache directory found yet (0 entries)." in out
    assert not missing_data.exists()


def test_empty_cache_dir_reports_zero_entries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    _cache_dir(data_dir).mkdir(parents=True)

    rc = cli.main(["cache-report", "--data-dir", str(data_dir)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Cache is empty (0 entries)." in out


def test_ttl_live_vs_expired_ages_bytes_and_categories(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    cdir = _cache_dir(data_dir)
    cache = CommandCache(cdir, ttl_seconds=300)

    # 3 live entries, 2 expired entries at now=2000.0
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
        now=1800.0,  # age=200s (live)
    )
    assert cache.put(
        "ls -la",
        str(tmp_path),
        output="files",
        exit_code=0,
        raw_bytes=400,
        out_bytes=200,
        strategy="condense",
        now=1700.0,  # age=300s (boundary: 2000-1700 == 300, NOT > 300 -> live)
    )
    assert cache.put(
        "cat README.md",
        str(tmp_path),
        output="readme",
        exit_code=0,
        raw_bytes=800,
        out_bytes=300,
        strategy="condense",
        now=1699.0,  # age=301s (>300 -> expired)
    )
    assert cache.put(
        "python --version",
        str(tmp_path),
        output="Python 3.11",
        exit_code=0,
        raw_bytes=50,
        out_bytes=50,
        strategy="raw",
        now=1000.0,  # age=1000s (oldest, expired)
    )

    # Subdirectories inside cache_dir (hook session dirs) must be ignored.
    (cdir / "guard_sessions").mkdir()
    (cdir / "guard_sessions" / "sess1.json").write_text('{"no_diff_tool_turns": 2}', encoding="utf-8")
    (cdir / "read_sessions").mkdir()
    (cdir / "read_sessions" / "sess1.json").write_text('{"reads": 1}', encoding="utf-8")

    # Snapshot hashes and mtimes to verify strict read-only behavior.
    json_files = sorted(cdir.glob("*.json"))
    assert len(json_files) == 5
    before_hashes = {p.name: _sha256(p) for p in json_files}

    rep = cache_report.build_cache_report(data_dir=data_dir, ttl_seconds=300, now=2000.0)
    assert rep["exit_code"] == 0
    summary = rep["summary"]
    assert summary["total_entries"] == 5
    assert summary["live_entries"] == 3
    assert summary["expired_entries"] == 2
    assert summary["corrupt_entries"] == 0
    assert summary["partial_entries"] == 0
    assert summary["total_file_bytes"] == sum(p.stat().st_size for p in json_files)
    assert summary["total_raw_bytes"] == 1000 + 500 + 400 + 800 + 50
    assert summary["total_out_bytes"] == 100 + 150 + 200 + 300 + 50
    assert summary["total_bytes_saved"] == 900 + 350 + 200 + 500 + 0
    assert summary["oldest_ts"] == 1000.0
    assert summary["newest_ts"] == 1990.0
    assert summary["oldest_age_seconds"] == 1000.0
    assert summary["newest_age_seconds"] == 10.0

    assert rep["category_data_available"] is True
    cats = {c["category"]: c for c in rep["by_category"]}
    assert set(cats.keys()) == {"git", "search", "filesystem", "read", "version"}
    assert cats["git"]["live_entries"] == 1
    assert cats["read"]["expired_entries"] == 1

    # Expired files must NOT be unlinked or modified.
    after_hashes = {p.name: _sha256(p) for p in sorted(cdir.glob("*.json"))}
    assert after_hashes == before_hashes

    # With ttl=0, all entries are treated as expired (matches CommandCache.get).
    rep_disabled = cache_report.build_cache_report(data_dir=data_dir, ttl_seconds=0, now=2000.0)
    assert rep_disabled["ttl_enabled"] is False
    assert rep_disabled["summary"]["live_entries"] == 0
    assert rep_disabled["summary"]["expired_entries"] == 5


def test_top_and_all_flags_preserve_full_summary_totals(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    cdir = _cache_dir(data_dir)
    cache = CommandCache(cdir, ttl_seconds=300)

    cmds = [
        "git status",
        "rg alpha",
        "ls -la",
        "cat a.py",
        "which python",
        "python --version",
    ]
    for i, cmd in enumerate(cmds):
        assert cache.put(
            cmd,
            str(tmp_path),
            output=f"out-{i}",
            exit_code=0,
            raw_bytes=200,
            out_bytes=50,
            strategy="condense",
            now=1950.0 + i,
        )

    rc = cli.main(["cache-report", "--data-dir", str(data_dir), "--top", "2", "--json"])
    assert rc == 0
    rep_top = json.loads(capsys.readouterr().out)
    assert rep_top["summary"]["total_entries"] == 6
    assert rep_top["total_categories"] == 6
    assert len(rep_top["by_category"]) == 2
    assert len(rep_top["entries"]) == 2
    assert rep_top["top"] == 2
    assert rep_top["show_all"] is False

    rc_all = cli.main(["cache-report", "--data-dir", str(data_dir), "--top", "2", "--all", "--json"])
    assert rc_all == 0
    rep_all = json.loads(capsys.readouterr().out)
    assert len(rep_all["by_category"]) == 6
    assert len(rep_all["entries"]) == 6
    assert rep_all["top"] is None
    assert rep_all["show_all"] is True


def test_corrupt_nonfinite_and_partial_tmp_files_do_not_crash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    cdir = _cache_dir(data_dir)
    cache = CommandCache(cdir, ttl_seconds=300)
    assert cache.put(
        "git log -n 1",
        str(tmp_path),
        output="commit abc",
        exit_code=0,
        raw_bytes=120,
        out_bytes=40,
        strategy="condense",
        now=1995.0,
    )

    _write_raw_cache_file(data_dir, "bad_json.json", "{broken")
    _write_raw_cache_file(data_dir, "nan_ts.json", '{"cmd": "git status", "ts": NaN}')
    _write_raw_cache_file(data_dir, "missing_ts.json", '{"cmd": "git status", "output": "ok"}')
    _write_raw_cache_file(data_dir, "not_obj.json", "[1, 2, 3]")
    _write_raw_cache_file(data_dir, f"{cache_key('ls', '.')}.tmp", '{"cmd": "ls"')

    rc = cli.main(["cache-report", "--data-dir", str(data_dir), "--json"])
    assert rc == 1
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["summary"]["total_entries"] == 1
    assert parsed["summary"]["corrupt_entries"] == 4
    assert parsed["summary"]["partial_entries"] == 1

    rc_txt = cli.main(["cache-report", "--data-dir", str(data_dir)])
    assert rc_txt == 1
    out = capsys.readouterr().out
    assert "Issues: corrupt=4, partial_tmp=1" in out
    assert "[CORRUPT]" in out
    assert "[PARTIAL]" in out


def test_category_unavailable_when_cmd_metadata_missing(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    _write_raw_cache_file(
        data_dir,
        "legacy.json",
        json.dumps({"ts": 1990.0, "raw_bytes": 100, "out_bytes": 20}),
    )

    rep = cache_report.build_cache_report(data_dir=data_dir, ttl_seconds=300, now=2000.0)
    assert rep["exit_code"] == 0
    assert rep["summary"]["total_entries"] == 1
    assert rep["category_data_available"] is False
    assert rep["by_category"] == []
    txt = cache_report.format_cache_report(rep)
    assert "By category: unavailable" in txt


def test_concurrent_file_vanished_mid_scan_is_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    p = _write_raw_cache_file(
        data_dir,
        "vanish.json",
        json.dumps({"cmd": "git status", "ts": 1990.0, "raw_bytes": 100, "out_bytes": 20}),
    )

    orig_read_text = Path.read_text

    def _mock_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == p:
            raise FileNotFoundError("concurrently evicted")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _mock_read_text)
    rep = cache_report.build_cache_report(data_dir=data_dir, ttl_seconds=300, now=2000.0)
    assert rep["exit_code"] == 0
    assert rep["summary"]["total_entries"] == 0
    assert rep["summary"]["corrupt_entries"] == 0


def test_invalid_cli_args_return_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc_top = cli.main(["cache-report", "--data-dir", str(tmp_path), "--top", "0"])
    assert rc_top == 2
    assert "--top must be >= 1" in capsys.readouterr().err

    rc_ttl = cli.main(["cache-report", "--data-dir", str(tmp_path), "--ttl", "-5"])
    assert rc_ttl == 2
    assert "--ttl must be >= 0" in capsys.readouterr().err


def test_cache_report_ignores_post_invocation_state_file(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    cache_dir = data_dir / "cache"
    cache_dir.mkdir(parents=True)
    (cache_dir / "post_invocation_state.json").write_text('{"sess-1": 1}', encoding="utf-8")
    rep = cache_report.build_cache_report(data_dir=data_dir, ttl_seconds=300, now=2000.0)
    assert rep["exit_code"] == 0
    assert rep["summary"]["corrupt_entries"] == 0
    assert rep["summary"]["total_entries"] == 0
