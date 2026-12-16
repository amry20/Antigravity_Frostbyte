"""Regression tests for read-only `frostbyte snapshot-report` CLI and module."""

from __future__ import annotations

import json
import os
from pathlib import Path

import _path  # noqa: F401

from frostbyte import cli  # noqa: E402
from frostbyte.repo_map import build_repo_map, default_map_path  # noqa: E402


def _build_sample_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "alpha.py").write_text(
        "class Alpha:\n    def run(self):\n        return 1\n",
        encoding="utf-8",
    )
    (root / "beta.py").write_text(
        "def beta():\n    return 2\n",
        encoding="utf-8",
    )


def test_snapshot_report_missing_dir_is_strictly_readonly(tmp_path: Path, capsys) -> None:
    data_dir = tmp_path / "fb_data"
    maps_dir = data_dir / "maps"
    assert not data_dir.exists()

    rc = cli.main(["snapshot-report", "--data-dir", str(data_dir), "--json"])
    out = capsys.readouterr().out
    rep = json.loads(out)

    assert rc == 0
    assert rep["exit_code"] == 0
    assert rep["status"] == "missing"
    assert rep["maps_dir_exists"] is False
    assert rep["summary"]["total_snapshots"] == 0
    assert rep["snapshots"] == []
    assert not data_dir.exists()
    assert not maps_dir.exists()

    rc_txt = cli.main(["snapshot-report", "--data-dir", str(data_dir)])
    txt = capsys.readouterr().out
    assert rc_txt == 0
    assert "Snapshot Report (status=missing" in txt
    assert "No snapshots saved." in txt
    assert not data_dir.exists()


def test_snapshot_report_fresh_drifted_and_root_missing(tmp_path: Path, capsys) -> None:
    data_dir = tmp_path / "fb_data"
    maps_dir = data_dir / "maps"
    idx_dir = data_dir / "symbol_index"

    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    _build_sample_repo(repo_a)
    _build_sample_repo(repo_b)

    map_a = default_map_path(maps_dir, repo_a)
    map_b = default_map_path(maps_dir, repo_b)
    assert build_repo_map(repo_a, map_path=map_a, index_dir=idx_dir)[0] == 0
    assert build_repo_map(repo_b, map_path=map_b, index_dir=idx_dir)[0] == 0

    # Set distinct mtimes so ordering is deterministic (repo_b newer than repo_a)
    os.utime(map_a, (1_750_000_000.0, 1_750_000_000.0))
    os.utime(map_b, (1_750_000_100.0, 1_750_000_100.0))

    # Introduce drift in repo_b: modify alpha.py, add gamma.py, delete beta.py
    (repo_b / "alpha.py").write_text(
        "class Alpha:\n    def run(self):\n        return 99\n",
        encoding="utf-8",
    )
    (repo_b / "gamma.py").write_text("def gamma():\n    return 3\n", encoding="utf-8")
    (repo_b / "beta.py").unlink()

    rc = cli.main(["snapshot-report", "--data-dir", str(data_dir), "--json"])
    rep = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert rep["status"] == "ok"
    assert rep["summary"]["total_snapshots"] == 2
    assert rep["summary"]["fresh_snapshots"] == 1
    assert rep["summary"]["drifted_snapshots"] == 1
    assert rep["summary"]["stale_snapshots"] == 1

    by_id = {s["id"]: s for s in rep["snapshots"]}
    snap_a = by_id[map_a.stem]
    snap_b = by_id[map_b.stem]

    assert snap_a["drift_status"] == "fresh"
    assert snap_a["is_stale"] is False
    assert snap_a["file_count"] == 2
    assert snap_a["symbol_count"] == 3
    assert snap_a["diff"] == {
        "added_count": 0,
        "modified_count": 0,
        "deleted_count": 0,
        "total_changes": 0,
        "added_preview": [],
        "modified_preview": [],
        "deleted_preview": [],
    }

    assert snap_b["drift_status"] == "drifted"
    assert snap_b["is_stale"] is True
    assert snap_b["diff"]["added_count"] == 1
    assert snap_b["diff"]["modified_count"] == 1
    assert snap_b["diff"]["deleted_count"] == 1
    assert snap_b["diff"]["added_preview"] == ["gamma.py"]
    assert snap_b["diff"]["modified_preview"] == ["alpha.py"]
    assert snap_b["diff"]["deleted_preview"] == ["beta.py"]
    assert "files" not in snap_b  # compact summary, not a full dump

    # Test --limit=1 (newest first -> map_b)
    rc_lim = cli.main(["snapshot-report", "--data-dir", str(data_dir), "--limit", "1", "--json"])
    rep_lim = json.loads(capsys.readouterr().out)
    assert rc_lim == 0
    assert rep_lim["summary"]["total_snapshots"] == 2
    assert rep_lim["summary"]["shown_snapshots"] == 1
    assert rep_lim["summary"]["truncated"] is True
    assert rep_lim["snapshots"][0]["id"] == map_b.stem

    # Test --id for a single snapshot (and ensure read-only: snapshot mtime/content unchanged)
    before_bytes = map_b.read_bytes()
    rc_id = cli.main(["snapshot-report", "--data-dir", str(data_dir), "--id", map_b.stem])
    txt_id = capsys.readouterr().out
    assert rc_id == 0
    assert map_b.stem in txt_id
    assert "[DRIFTED]" in txt_id
    assert "+1 ~1 -1" in txt_id
    assert map_b.read_bytes() == before_bytes

    # Unknown --id -> exit code 1
    rc_miss = cli.main(["snapshot-report", "--data-dir", str(data_dir), "--id", "nonexistent-id", "--json"])
    rep_miss = json.loads(capsys.readouterr().out)
    assert rc_miss == 1
    assert rep_miss["status"] == "not_found"


def test_snapshot_report_corrupt_truncated_nan_and_old_schema(tmp_path: Path, capsys) -> None:
    maps_dir = tmp_path / "maps"
    maps_dir.mkdir(parents=True)

    # 1) Truncated mid-write JSON
    (maps_dir / "truncated1.json").write_text('{"root": "/tmp/x", "files": {', encoding="utf-8")
    # 2) Non-finite NaN constant
    (maps_dir / "nan1.json").write_text('{"root": "/tmp/x", "files": {}, "bad": NaN}', encoding="utf-8")
    # 3) Empty whitespace file
    (maps_dir / "empty1.json").write_text("   \n", encoding="utf-8")
    # 4) Old/mismatched schema (wrong types / unsupported schema_version)
    (maps_dir / "legacy1.json").write_text(
        json.dumps(
            {
                "schema_version": 99,
                "root": "/tmp/legacy",
                "files": {"a.py": {"size": "not-an-int"}},
            }
        ),
        encoding="utf-8",
    )

    rc = cli.main(["snapshot-report", "--map-dir", str(maps_dir), "--json"])
    rep = json.loads(capsys.readouterr().out)

    assert rc == 1
    assert rep["exit_code"] == 1
    assert rep["summary"]["corrupt_snapshots"] == 3
    assert rep["summary"]["invalid_schema_snapshots"] == 1
    for snap in rep["snapshots"]:
        assert snap["schema_ok"] is False
        assert snap["file_count"] is None
        assert snap["symbol_count"] is None
        assert snap["raw_bytes"] is None
        assert snap["drift_status"] == "unknown"
        assert snap["is_stale"] is None

    rc_txt = cli.main(["snapshot-report", "--map-dir", str(maps_dir)])
    txt = capsys.readouterr().out
    assert rc_txt == 1
    assert "[CORRUPT]" in txt
    assert "[INVALID_SCHEMA]" in txt
    assert "files=unknown" in txt


def test_snapshot_report_concurrent_tmp_write_detected_readonly(tmp_path: Path, capsys) -> None:
    data_dir = tmp_path / "fb_data"
    maps_dir = data_dir / "maps"
    idx_dir = data_dir / "symbol_index"
    repo = tmp_path / "repo"
    _build_sample_repo(repo)
    map_path = default_map_path(maps_dir, repo)
    assert build_repo_map(repo, map_path=map_path, index_dir=idx_dir)[0] == 0

    tmp_file = map_path.with_suffix(".json.tmp")
    tmp_file.write_text('{"root": "partial', encoding="utf-8")

    rc = cli.main(["snapshot-report", "--data-dir", str(data_dir), "--json"])
    rep = json.loads(capsys.readouterr().out)

    assert rc == 1
    assert rep["disk_usage"]["tmp_files_present"] == 1
    assert rep["disk_usage"]["tmp_bytes"] == tmp_file.stat().st_size
    assert any("concurrent_write_in_progress" in w for w in rep["warnings"])
    assert tmp_file.exists()


def test_snapshot_report_cli_arg_validation(tmp_path: Path, capsys) -> None:
    rc_lim = cli.main(["snapshot-report", "--map-dir", str(tmp_path), "--limit", "0"])
    err_lim = capsys.readouterr().err
    assert rc_lim == 2
    assert "--limit" in err_lim

    rc_id = cli.main(["snapshot-report", "--map-dir", str(tmp_path), "--id", "   "])
    err_id = capsys.readouterr().err
    assert rc_id == 2
    assert "--id" in err_id
