"""Read-only report of persisted repo-map snapshots in FrostByte's data directory."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import time
from typing import Any

from .config import Config
from .repo_map import _MAX_MAP_FILE_BYTES, _compute_map_hash, _iter_code_files
from .state_store import resolve_data_dir

DEFAULT_LIMIT = 20
_DIFF_PREVIEW_LIMIT = 5
_TOP_FILES_LIMIT = 5


def resolve_map_dir_readonly(
    map_dir: Path | str | None = None,
    *,
    data_dir: Path | str | None = None,
    cfg: Config | None = None,
) -> Path:
    """Resolve the repo-map snapshot directory without creating directories or files."""
    if map_dir is not None:
        return Path(map_dir).expanduser()
    if data_dir is not None:
        return Path(data_dir).expanduser() / "maps"
    if cfg is not None:
        return cfg.map_dir
    return resolve_data_dir() / "maps"


def _utc_iso(ts: float | None) -> str | None:
    if ts is None or not math.isfinite(ts) or ts <= 0:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, OverflowError, ValueError):
        return None


def _format_age(seconds: float | None) -> str:
    if seconds is None or not math.isfinite(seconds):
        return "unknown"
    sec = max(0.0, float(seconds))
    if sec < 60:
        return f"{int(round(sec))}s"
    if sec < 3600:
        return f"{sec / 60.0:.1f}m"
    if sec < 86400:
        return f"{sec / 3600.0:.1f}h"
    return f"{sec / 86400.0:.1f}d"


def _format_bytes(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "unknown"
    val = max(0, int(num_bytes))
    if val < 1024:
        return f"{val} B"
    if val < 1024 * 1024:
        return f"{val / 1024.0:.1f} KB"
    if val < 1024 * 1024 * 1024:
        return f"{val / (1024.0 * 1024.0):.1f} MB"
    return f"{val / (1024.0 * 1024.0 * 1024.0):.1f} GB"


def _reject_non_finite(constant: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {constant}")


def _is_partial_temp_file(name: str) -> bool:
    return ".tmp." in name or name.endswith(".tmp") or (name.startswith(".") and ".tmp" in name)


def _safe_nonneg_int(raw: Any) -> tuple[int | None, bool]:
    """Return ``(value_or_none, ok)`` for a required/strict non-negative integer."""
    if isinstance(raw, bool):
        return None, False
    if isinstance(raw, int):
        return (raw, True) if raw >= 0 else (None, False)
    if isinstance(raw, float):
        if math.isfinite(raw) and raw >= 0 and raw.is_integer():
            return int(raw), True
        return None, False
    return None, False


def _safe_stat(path: Path) -> tuple[bool, int | None, float | None, str | None]:
    """Return ``(exists, size_bytes, mtime_ts, stat_error)`` without modifying disk."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return False, None, None, None
    except OSError as exc:
        return True, None, None, f"{type(exc).__name__}: {exc}"
    return True, int(st.st_size), float(st.st_mtime), None


def _validate_snapshot_payload(raw: Any) -> tuple[bool, dict[str, Any] | None, str | None]:
    """Validate repo_map snapshot JSON against ``repo_map._save_snapshot`` schema."""
    if not isinstance(raw, dict):
        return False, None, f"expected JSON object, got {type(raw).__name__}"

    if "schema_version" in raw or "version" in raw:
        ver = raw.get("schema_version", raw.get("version"))
        if ver not in (1, "1"):
            return False, None, f"unsupported snapshot schema version: {ver!r}"

    root_raw = raw.get("root")
    if not isinstance(root_raw, str) or not root_raw.strip():
        return False, None, "missing or invalid 'root' string"

    files_raw = raw.get("files")
    if not isinstance(files_raw, dict):
        return False, None, "missing or invalid 'files' object"

    map_hash_raw = raw.get("map_hash")
    if map_hash_raw is not None and not isinstance(map_hash_raw, str):
        return False, None, "invalid 'map_hash' type"

    validated_files: dict[str, dict[str, Any]] = {}
    for rel, entry in files_raw.items():
        if not isinstance(rel, str) or not rel.strip() or not isinstance(entry, dict):
            return False, None, f"invalid file entry for {rel!r}"
        size_val, size_ok = _safe_nonneg_int(entry.get("size"))
        mtime_val, mtime_ok = _safe_nonneg_int(entry.get("mtime_ns"))
        line_val, line_ok = _safe_nonneg_int(entry.get("line_count"))
        raw_bytes_val, raw_ok = _safe_nonneg_int(entry.get("raw_bytes"))
        sha_val = entry.get("sha256")
        lang_val = entry.get("lang")
        syms_val = entry.get("symbols")

        if not (size_ok and mtime_ok and line_ok and raw_ok):
            return False, None, f"invalid numeric metadata for {rel}"
        if not isinstance(sha_val, str) or not isinstance(lang_val, str) or not isinstance(syms_val, list):
            return False, None, f"invalid string/symbol metadata for {rel}"
        for sym in syms_val:
            if not isinstance(sym, dict):
                return False, None, f"invalid symbol entry for {rel}"
            start_line, sl_ok = _safe_nonneg_int(sym.get("start_line"))
            if not sl_ok or not isinstance(sym.get("qualname"), str) or not isinstance(sym.get("kind"), str):
                return False, None, f"invalid symbol fields for {rel}"
            _ = start_line

        validated_files[rel] = {
            "size": size_val,
            "mtime_ns": mtime_val,
            "sha256": sha_val,
            "lang": lang_val,
            "line_count": line_val,
            "raw_bytes": raw_bytes_val,
            "symbols": syms_val,
        }

    map_hash = str(map_hash_raw).strip() if isinstance(map_hash_raw, str) and map_hash_raw.strip() else _compute_map_hash(validated_files)
    return True, {
        "root": root_raw,
        "map_hash": map_hash,
        "files": validated_files,
    }, None


def _summarize_entries(files: dict[str, dict[str, Any]]) -> dict[str, Any]:
    lang_counts: Counter[str] = Counter()
    total_symbols = 0
    total_raw_bytes = 0
    ranked_files: list[tuple[int, int, str, str, int]] = []

    for rel, entry in files.items():
        lang = str(entry.get("lang") or "unknown")
        lang_counts[lang] += 1
        sym_count = len(entry.get("symbols") or [])
        raw_b = int(entry.get("raw_bytes") or 0)
        line_c = int(entry.get("line_count") or 0)
        total_symbols += sym_count
        total_raw_bytes += raw_b
        ranked_files.append((sym_count, raw_b, rel, lang, line_c))

    ranked_files.sort(key=lambda item: (-item[0], -item[1], item[2]))
    top_files = [
        {
            "path": rel,
            "lang": lang,
            "line_count": line_c,
            "symbol_count": sym_count,
        }
        for sym_count, _raw_b, rel, lang, line_c in ranked_files[:_TOP_FILES_LIMIT]
    ]
    return {
        "file_count": len(files),
        "symbol_count": total_symbols,
        "raw_bytes": total_raw_bytes,
        "languages": dict(sorted(lang_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
        "top_files": top_files,
    }


def _compute_snapshot_drift(root_path: Path, prev_files: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Compare snapshot against current filesystem state without writing anything."""
    try:
        is_dir = root_path.is_dir()
    except OSError:
        is_dir = False

    if not is_dir:
        return {
            "drift_status": "root_missing",
            "is_stale": True,
            "diff": None,
        }

    current = _iter_code_files(root_path)
    seen: set[str] = set()
    added: list[str] = []
    modified: list[str] = []

    for rel, fpath in current:
        try:
            st = fpath.stat()
        except OSError:
            continue
        if st.st_size > _MAX_MAP_FILE_BYTES:
            continue
        seen.add(rel)
        prev = prev_files.get(rel)
        if prev is None:
            added.append(rel)
            continue
        if prev.get("size") == st.st_size and prev.get("mtime_ns") == st.st_mtime_ns:
            continue
        try:
            sha = hashlib.sha256(fpath.read_bytes()).hexdigest()
        except OSError:
            continue
        if sha != prev.get("sha256"):
            modified.append(rel)

    deleted = sorted(rel for rel in prev_files if rel not in seen)
    added.sort()
    modified.sort()
    is_stale = bool(added or modified or deleted)
    return {
        "drift_status": "drifted" if is_stale else "fresh",
        "is_stale": is_stale,
        "diff": {
            "added_count": len(added),
            "modified_count": len(modified),
            "deleted_count": len(deleted),
            "total_changes": len(added) + len(modified) + len(deleted),
            "added_preview": added[:_DIFF_PREVIEW_LIMIT],
            "modified_preview": modified[:_DIFF_PREVIEW_LIMIT],
            "deleted_preview": deleted[:_DIFF_PREVIEW_LIMIT],
        },
    }


def _inspect_snapshot_file(path: Path, *, now_ts: float) -> dict[str, Any] | None:
    """Inspect a single snapshot JSON file read-only. Returns None if vanished mid-scan."""
    snap_id = path.stem
    exists, size_bytes, mtime_ts, stat_err = _safe_stat(path)
    if not exists:
        return None

    age_seconds = max(0.0, now_ts - mtime_ts) if mtime_ts is not None else None
    updated_at = _utc_iso(mtime_ts)
    age_str = _format_age(age_seconds)

    if stat_err is not None:
        return {
            "id": snap_id,
            "path": str(path),
            "status": "unreadable",
            "schema_ok": False,
            "root": None,
            "map_hash": None,
            "size_bytes": None,
            "updated_at": None,
            "age_seconds": None,
            "age": "unknown",
            "file_count": None,
            "symbol_count": None,
            "raw_bytes": None,
            "drift_status": "unknown",
            "is_stale": None,
            "diff": None,
            "entries_summary": None,
            "error": stat_err,
            "_mtime_ts": None,
        }

    try:
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        err_status = "corrupt" if isinstance(exc, UnicodeDecodeError) else "unreadable"
        return {
            "id": snap_id,
            "path": str(path),
            "status": err_status,
            "schema_ok": False,
            "root": None,
            "map_hash": None,
            "size_bytes": size_bytes,
            "updated_at": updated_at,
            "age_seconds": round(age_seconds, 3) if age_seconds is not None else None,
            "age": age_str,
            "file_count": None,
            "symbol_count": None,
            "raw_bytes": None,
            "drift_status": "unknown",
            "is_stale": None,
            "diff": None,
            "entries_summary": None,
            "error": f"{type(exc).__name__}: {exc}",
            "_mtime_ts": mtime_ts,
        }

    if not raw_text.strip():
        return {
            "id": snap_id,
            "path": str(path),
            "status": "corrupt",
            "schema_ok": False,
            "root": None,
            "map_hash": None,
            "size_bytes": size_bytes,
            "updated_at": updated_at,
            "age_seconds": round(age_seconds, 3) if age_seconds is not None else None,
            "age": age_str,
            "file_count": None,
            "symbol_count": None,
            "raw_bytes": None,
            "drift_status": "unknown",
            "is_stale": None,
            "diff": None,
            "entries_summary": None,
            "error": "empty snapshot file",
            "_mtime_ts": mtime_ts,
        }

    try:
        parsed = json.loads(raw_text, parse_constant=_reject_non_finite)
    except (json.JSONDecodeError, ValueError) as exc:
        return {
            "id": snap_id,
            "path": str(path),
            "status": "corrupt",
            "schema_ok": False,
            "root": None,
            "map_hash": None,
            "size_bytes": size_bytes,
            "updated_at": updated_at,
            "age_seconds": round(age_seconds, 3) if age_seconds is not None else None,
            "age": age_str,
            "file_count": None,
            "symbol_count": None,
            "raw_bytes": None,
            "drift_status": "unknown",
            "is_stale": None,
            "diff": None,
            "entries_summary": None,
            "error": f"{type(exc).__name__}: {exc}",
            "_mtime_ts": mtime_ts,
        }

    schema_ok, validated, schema_err = _validate_snapshot_payload(parsed)
    if not schema_ok or validated is None:
        return {
            "id": snap_id,
            "path": str(path),
            "status": "invalid_schema",
            "schema_ok": False,
            "root": parsed.get("root") if isinstance(parsed, dict) and isinstance(parsed.get("root"), str) else None,
            "map_hash": parsed.get("map_hash") if isinstance(parsed, dict) and isinstance(parsed.get("map_hash"), str) else None,
            "size_bytes": size_bytes,
            "updated_at": updated_at,
            "age_seconds": round(age_seconds, 3) if age_seconds is not None else None,
            "age": age_str,
            "file_count": None,
            "symbol_count": None,
            "raw_bytes": None,
            "drift_status": "unknown",
            "is_stale": None,
            "diff": None,
            "entries_summary": None,
            "error": schema_err or "schema mismatch",
            "_mtime_ts": mtime_ts,
        }

    entries_summary = _summarize_entries(validated["files"])
    drift = _compute_snapshot_drift(Path(validated["root"]), validated["files"])
    return {
        "id": snap_id,
        "path": str(path),
        "status": "ok",
        "schema_ok": True,
        "root": validated["root"],
        "map_hash": validated["map_hash"],
        "size_bytes": size_bytes,
        "updated_at": updated_at,
        "age_seconds": round(age_seconds, 3) if age_seconds is not None else None,
        "age": age_str,
        "file_count": entries_summary["file_count"],
        "symbol_count": entries_summary["symbol_count"],
        "raw_bytes": entries_summary["raw_bytes"],
        "drift_status": drift["drift_status"],
        "is_stale": drift["is_stale"],
        "diff": drift["diff"],
        "entries_summary": entries_summary,
        "error": None,
        "_mtime_ts": mtime_ts,
    }


def _match_snapshot_id(records: list[dict[str, Any]], target_id: str) -> tuple[list[dict[str, Any]], str | None]:
    q = target_id.strip()
    exact_id = [r for r in records if r["id"] == q]
    if exact_id:
        return exact_id, None
    exact_hash = [r for r in records if r.get("map_hash") == q]
    if len(exact_hash) == 1:
        return exact_hash, None
    if len(exact_hash) > 1:
        return [], f"ambiguous snapshot map_hash '{q}' matched {len(exact_hash)} snapshots"
    prefix_id = [r for r in records if r["id"].startswith(q)]
    if len(prefix_id) == 1:
        return prefix_id, None
    if len(prefix_id) > 1:
        return [], f"ambiguous snapshot id prefix '{q}' matched {len(prefix_id)} snapshots"
    return [], f"snapshot not found: {q}"


def build_snapshot_report(
    map_dir: Path | str | None = None,
    *,
    data_dir: Path | str | None = None,
    cfg: Config | None = None,
    snapshot_id: str | None = None,
    limit: int = DEFAULT_LIMIT,
    now: float | None = None,
) -> dict[str, Any]:
    """Inspect persisted repo-map snapshots in ``maps/`` without writing or mutating disk."""
    eff_limit = max(1, int(limit))
    now_ts = float(now) if now is not None else time.time()
    maps_dir = resolve_map_dir_readonly(map_dir, data_dir=data_dir, cfg=cfg)

    warnings: list[str] = []
    tmp_files: list[dict[str, Any]] = []
    snapshots_all: list[dict[str, Any]] = []
    total_snapshot_bytes = 0
    total_tmp_bytes = 0
    has_issues = False
    status = "ok"
    error_msg: str | None = None

    if not maps_dir.exists():
        status = "not_found" if snapshot_id else "missing"
        if snapshot_id:
            error_msg = f"snapshot not found: {snapshot_id.strip()} (maps directory missing: {maps_dir})"
            has_issues = True
        return {
            "schema": "frostbyte.snapshot_report.v1",
            "status": status,
            "exit_code": 1 if has_issues else 0,
            "generated_at": _utc_iso(now_ts),
            "maps_dir": str(maps_dir),
            "maps_dir_exists": False,
            "snapshot_id_filter": snapshot_id.strip() if snapshot_id else None,
            "limit": eff_limit,
            "error": error_msg,
            "warnings": warnings,
            "disk_usage": {
                "snapshot_files": 0,
                "snapshot_bytes": 0,
                "tmp_files_present": 0,
                "tmp_bytes": 0,
                "total_bytes": 0,
            },
            "summary": {
                "total_snapshots": 0,
                "valid_snapshots": 0,
                "fresh_snapshots": 0,
                "stale_snapshots": 0,
                "drifted_snapshots": 0,
                "root_missing_snapshots": 0,
                "corrupt_snapshots": 0,
                "invalid_schema_snapshots": 0,
                "unreadable_snapshots": 0,
                "shown_snapshots": 0,
                "truncated": False,
            },
            "tmp_files": [],
            "snapshots": [],
        }

    if not maps_dir.is_dir():
        return {
            "schema": "frostbyte.snapshot_report.v1",
            "status": "error",
            "exit_code": 1,
            "generated_at": _utc_iso(now_ts),
            "maps_dir": str(maps_dir),
            "maps_dir_exists": True,
            "snapshot_id_filter": snapshot_id.strip() if snapshot_id else None,
            "limit": eff_limit,
            "error": f"maps path is not a directory: {maps_dir}",
            "warnings": warnings,
            "disk_usage": {
                "snapshot_files": 0,
                "snapshot_bytes": 0,
                "tmp_files_present": 0,
                "tmp_bytes": 0,
                "total_bytes": 0,
            },
            "summary": {
                "total_snapshots": 0,
                "valid_snapshots": 0,
                "fresh_snapshots": 0,
                "stale_snapshots": 0,
                "drifted_snapshots": 0,
                "root_missing_snapshots": 0,
                "corrupt_snapshots": 0,
                "invalid_schema_snapshots": 0,
                "unreadable_snapshots": 0,
                "shown_snapshots": 0,
                "truncated": False,
            },
            "tmp_files": [],
            "snapshots": [],
        }

    try:
        entries = sorted(maps_dir.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        return {
            "schema": "frostbyte.snapshot_report.v1",
            "status": "unreadable",
            "exit_code": 1,
            "generated_at": _utc_iso(now_ts),
            "maps_dir": str(maps_dir),
            "maps_dir_exists": True,
            "snapshot_id_filter": snapshot_id.strip() if snapshot_id else None,
            "limit": eff_limit,
            "error": f"{type(exc).__name__}: {exc}",
            "warnings": warnings,
            "disk_usage": {
                "snapshot_files": 0,
                "snapshot_bytes": 0,
                "tmp_files_present": 0,
                "tmp_bytes": 0,
                "total_bytes": 0,
            },
            "summary": {
                "total_snapshots": 0,
                "valid_snapshots": 0,
                "fresh_snapshots": 0,
                "stale_snapshots": 0,
                "drifted_snapshots": 0,
                "root_missing_snapshots": 0,
                "corrupt_snapshots": 0,
                "invalid_schema_snapshots": 0,
                "unreadable_snapshots": 0,
                "shown_snapshots": 0,
                "truncated": False,
            },
            "tmp_files": [],
            "snapshots": [],
        }

    for entry in entries:
        try:
            if entry.is_dir():
                continue
        except OSError:
            continue
        name = entry.name
        if _is_partial_temp_file(name):
            exists, t_size, t_mtime, t_err = _safe_stat(entry)
            if not exists:
                continue
            if t_size is not None:
                total_tmp_bytes += t_size
            tmp_files.append(
                {
                    "name": name,
                    "path": str(entry),
                    "size_bytes": t_size,
                    "updated_at": _utc_iso(t_mtime),
                    "error": t_err,
                }
            )
            has_issues = True
            continue
        if not name.endswith(".json"):
            continue
        rec = _inspect_snapshot_file(entry, now_ts=now_ts)
        if rec is None:
            continue
        if rec.get("size_bytes") is not None:
            total_snapshot_bytes += int(rec["size_bytes"])
        snapshots_all.append(rec)

    if tmp_files:
        warnings.append(
            f"concurrent_write_in_progress: {len(tmp_files)} temporary snapshot file(s) present"
        )

    snapshots_all.sort(
        key=lambda r: (
            -(r["_mtime_ts"] if r.get("_mtime_ts") is not None else -1.0),
            r["id"],
        )
    )

    filtered = snapshots_all
    if snapshot_id is not None:
        filtered, match_err = _match_snapshot_id(snapshots_all, snapshot_id)
        if match_err is not None:
            status = "not_found"
            error_msg = match_err
            has_issues = True

    for rec in filtered:
        if rec["status"] in ("corrupt", "invalid_schema", "unreadable"):
            has_issues = True

    if not snapshots_all and status == "ok":
        status = "empty"

    valid_count = sum(1 for r in filtered if r["status"] == "ok")
    fresh_count = sum(1 for r in filtered if r["drift_status"] == "fresh")
    drifted_count = sum(1 for r in filtered if r["drift_status"] == "drifted")
    root_missing_count = sum(1 for r in filtered if r["drift_status"] == "root_missing")
    stale_count = drifted_count + root_missing_count
    corrupt_count = sum(1 for r in filtered if r["status"] == "corrupt")
    invalid_schema_count = sum(1 for r in filtered if r["status"] == "invalid_schema")
    unreadable_count = sum(1 for r in filtered if r["status"] == "unreadable")

    shown = filtered[:eff_limit]
    clean_shown: list[dict[str, Any]] = []
    for rec in shown:
        item = dict(rec)
        item.pop("_mtime_ts", None)
        clean_shown.append(item)

    return {
        "schema": "frostbyte.snapshot_report.v1",
        "status": status,
        "exit_code": 1 if has_issues else 0,
        "generated_at": _utc_iso(now_ts),
        "maps_dir": str(maps_dir),
        "maps_dir_exists": True,
        "snapshot_id_filter": snapshot_id.strip() if snapshot_id else None,
        "limit": eff_limit,
        "error": error_msg,
        "warnings": warnings,
        "disk_usage": {
            "snapshot_files": len(snapshots_all),
            "snapshot_bytes": total_snapshot_bytes,
            "tmp_files_present": len(tmp_files),
            "tmp_bytes": total_tmp_bytes,
            "total_bytes": total_snapshot_bytes + total_tmp_bytes,
        },
        "summary": {
            "total_snapshots": len(filtered),
            "valid_snapshots": valid_count,
            "fresh_snapshots": fresh_count,
            "stale_snapshots": stale_count,
            "drifted_snapshots": drifted_count,
            "root_missing_snapshots": root_missing_count,
            "corrupt_snapshots": corrupt_count,
            "invalid_schema_snapshots": invalid_schema_count,
            "unreadable_snapshots": unreadable_count,
            "shown_snapshots": len(clean_shown),
            "truncated": len(filtered) > eff_limit,
        },
        "tmp_files": tmp_files,
        "snapshots": clean_shown,
    }


def format_snapshot_report(report: dict[str, Any]) -> str:
    """Render a compact human-readable summary of persisted snapshots."""
    summary = report.get("summary") or {}
    disk = report.get("disk_usage") or {}
    status = str(report.get("status") or "unknown")
    maps_dir = str(report.get("maps_dir") or "")

    lines = [
        f"Snapshot Report (status={status}, dir={maps_dir})",
        (
            f"Snapshots: total={summary.get('total_snapshots', 0)} "
            f"(fresh={summary.get('fresh_snapshots', 0)}, "
            f"stale={summary.get('stale_snapshots', 0)} "
            f"[drifted={summary.get('drifted_snapshots', 0)}, root_missing={summary.get('root_missing_snapshots', 0)}], "
            f"corrupt={summary.get('corrupt_snapshots', 0)}, "
            f"invalid_schema={summary.get('invalid_schema_snapshots', 0)}, "
            f"unreadable={summary.get('unreadable_snapshots', 0)})"
        ),
        (
            f"Disk: {_format_bytes(disk.get('snapshot_bytes'))} across {disk.get('snapshot_files', 0)} file(s)"
            + (
                f", tmp={disk.get('tmp_files_present', 0)} ({_format_bytes(disk.get('tmp_bytes'))})"
                if disk.get("tmp_files_present", 0)
                else ""
            )
        ),
    ]

    if report.get("error"):
        lines.append(f"Error: {report['error']}")
    for warn in report.get("warnings") or []:
        lines.append(f"Warning: {warn}")

    snapshots = report.get("snapshots") or []
    if not snapshots and not report.get("error"):
        lines.append("No snapshots saved.")
        return "\n".join(lines)

    for snap in snapshots:
        snap_id = snap.get("id", "?")
        snap_status = snap.get("status", "unknown")
        drift_status = snap.get("drift_status", "unknown")
        age = snap.get("age", "unknown")
        size_str = _format_bytes(snap.get("size_bytes"))
        if snap_status != "ok":
            err = snap.get("error") or snap_status
            lines.append(
                f"- {snap_id} [{snap_status.upper()}] age={age} size={size_str} files=unknown error={err}"
            )
            continue

        f_count = snap.get("file_count")
        s_count = snap.get("symbol_count")
        root = snap.get("root") or "?"
        tag = drift_status.upper()
        diff = snap.get("diff")
        if diff is not None:
            diff_str = f"+{diff['added_count']} ~{diff['modified_count']} -{diff['deleted_count']}"
        else:
            diff_str = "n/a"
        lines.append(
            f"- {snap_id} [{tag}] age={age} size={size_str} files={f_count} syms={s_count} diff=({diff_str}) root={root}"
        )

        es = snap.get("entries_summary") or {}
        langs = es.get("languages") or {}
        if langs:
            lang_str = ", ".join(f"{k}:{v}" for k, v in list(langs.items())[:5])
            lines.append(f"  langs: {lang_str}")
        if diff is not None and diff.get("total_changes", 0) > 0:
            parts: list[str] = []
            for label, key in (("+", "added_preview"), ("~", "modified_preview"), ("-", "deleted_preview")):
                items = diff.get(key) or []
                if items:
                    parts.append(f"{label}[{', '.join(items)}]")
            if parts:
                lines.append(f"  diff_preview: {' '.join(parts)}")

    if summary.get("truncated"):
        shown = summary.get("shown_snapshots", len(snapshots))
        total = summary.get("total_snapshots", len(snapshots))
        lines.append(f"... showing {shown} of {total} snapshots (increase --limit to view more)")

    return "\n".join(lines)
