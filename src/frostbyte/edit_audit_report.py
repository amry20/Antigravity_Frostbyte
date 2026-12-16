"""Read-only audit report of per-session hook tool activity in FrostByte's data directory."""

from __future__ import annotations

import json
import math
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import Config

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_SAFE_SESSION_QUERY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_LEDGER_TAIL_MAX_BYTES = 4 * 1024 * 1024  # 4 MiB safety cap when scanning from start


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def _utc_iso(ts: float | None) -> str | None:
    if ts is None or not math.isfinite(ts) or ts < 0:
        return None
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if math.isfinite(fval) and fval > 0 else None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            fval = float(raw)
            return fval if math.isfinite(fval) and fval > 0 else None
        except ValueError:
            pass
        try:
            norm = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
            dt = datetime.fromisoformat(norm)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            fval = dt.timestamp()
            return fval if math.isfinite(fval) and fval > 0 else None
        except ValueError:
            return None
    return None


def _safe_nonneg_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        ival = int(value)
    except (TypeError, ValueError):
        return default
    return max(0, ival)


def _format_age(age_seconds: float | None) -> str:
    if age_seconds is None or not math.isfinite(age_seconds) or age_seconds < 0:
        return "-"
    if age_seconds < 60:
        return f"{int(round(age_seconds))}s"
    if age_seconds < 3600:
        return f"{age_seconds / 60.0:.1f}m"
    if age_seconds < 86400:
        return f"{age_seconds / 3600.0:.1f}h"
    return f"{age_seconds / 86400.0:.1f}d"


def _is_partial_temp_file(name: str) -> bool:
    return (name.startswith(".") and ".tmp." in name) or name.endswith(".tmp")


def _read_json_dict_safe(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"read_error: {exc}"
    if not raw.strip():
        return None, "empty_file"
    try:
        data = json.loads(raw, parse_constant=_reject_non_finite)
    except (json.JSONDecodeError, ValueError) as exc:
        return None, f"corrupt_json: {exc}"
    if not isinstance(data, dict):
        return None, f"invalid_root_type: {type(data).__name__}"
    return data, None


def _stat_mtime_size(path: Path) -> tuple[float | None, int]:
    try:
        st = path.stat()
        mtime = float(st.st_mtime) if math.isfinite(st.st_mtime) else None
        return mtime, int(st.st_size)
    except OSError:
        return None, 0


def validate_session_query(session: str) -> str | None:
    """Validate --session argument to prevent path traversal or empty values."""
    raw = str(session or "").strip()
    if not raw or ".." in raw or "/" in raw or "\\" in raw or "\x00" in raw:
        return None
    if not _SAFE_SESSION_QUERY_RE.match(raw):
        return None
    return raw


def _scan_session_dir(
    directory: Path,
    *,
    kind: str,
    target_session: str | None = None,
) -> tuple[dict[str, Path], list[dict[str, Any]]]:
    """Scan a session directory without creating or mutating anything."""
    found: dict[str, Path] = {}
    partial_entries: list[dict[str, Any]] = []
    if not directory.is_dir():
        return found, partial_entries

    try:
        entries = sorted(directory.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        partial_entries.append(
            {
                "source": kind,
                "file_name": "*",
                "path": str(directory),
                "size_bytes": 0,
                "mtime_iso": None,
                "error": f"dir_read_error: {exc}",
            }
        )
        return found, partial_entries

    for entry in entries:
        name = entry.name
        if not entry.is_file():
            continue
        if _is_partial_temp_file(name):
            mtime, size_bytes = _stat_mtime_size(entry)
            partial_entries.append(
                {
                    "source": kind,
                    "file_name": name,
                    "path": str(entry),
                    "size_bytes": size_bytes,
                    "mtime_iso": _utc_iso(mtime),
                    "error": "half-written temp file",
                }
            )
            continue
        if entry.suffix != ".json" or name.startswith(".") or name.startswith("_"):
            continue
        sid = entry.stem
        if not _SESSION_ID_RE.match(sid) and sid != target_session:
            continue
        if target_session is not None and sid != target_session:
            continue
        found[sid] = entry
    return found, partial_entries


def _read_compact_epoch_ts(read_dir: Path) -> float:
    epoch_path = read_dir / "_compact_epoch.json"
    if not epoch_path.is_file():
        return 0.0
    data, err = _read_json_dict_safe(epoch_path)
    if err or not data:
        return 0.0
    ts = _parse_ts(data.get("ts"))
    return ts if ts is not None else 0.0


def _scan_ledger_for_sessions(
    ledger_path: Path,
    *,
    target_session: str | None,
    session_offsets: dict[str, int],
    compact_ts: float,
    ttl_cutoff: float,
) -> tuple[dict[str, dict[str, Any]], int, list[dict[str, Any]]]:
    """Stream ledger.jsonl safely and compute per-session command/failure stats."""
    per_session: dict[str, dict[str, Any]] = {}
    corrupt_lines = 0
    ledger_errors: list[dict[str, Any]] = []

    if not ledger_path.is_file():
        return per_session, corrupt_lines, ledger_errors

    try:
        file_size = ledger_path.stat().st_size
    except OSError as exc:
        ledger_errors.append({"source": "ledger", "path": str(ledger_path), "error": f"stat_error: {exc}"})
        return per_session, corrupt_lines, ledger_errors

    if file_size <= 0:
        return per_session, corrupt_lines, ledger_errors

    seek_pos = max(0, file_size - _LEDGER_TAIL_MAX_BYTES)
    try:
        with ledger_path.open("rb") as fh:
            if seek_pos > 0:
                fh.seek(seek_pos)
                fh.readline()  # discard partial first line after seek
            while True:
                line_start_offset = fh.tell()
                raw_line = fh.readline()
                if not raw_line:
                    break
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    entry = json.loads(text, parse_constant=_reject_non_finite)
                except (json.JSONDecodeError, ValueError):
                    corrupt_lines += 1
                    continue
                if not isinstance(entry, dict):
                    corrupt_lines += 1
                    continue
                sid = str(entry.get("session_id") or "").strip()
                if not sid:
                    continue
                if target_session is not None and sid != target_session:
                    continue
                if not _SESSION_ID_RE.match(sid) and sid != target_session:
                    continue

                rec = per_session.setdefault(
                    sid,
                    {
                        "commands": 0,
                        "failures": 0,
                        "last_ts": None,
                        "consec_by_cmd": {},
                        "consec_since_edit_by_cmd": {},
                    },
                )
                rec["commands"] += 1
                exit_code = _safe_nonneg_int(entry.get("exit_code"), default=0)
                if exit_code != 0:
                    rec["failures"] += 1

                entry_ts = _parse_ts(entry.get("ts"))
                if entry_ts is not None:
                    if rec["last_ts"] is None or entry_ts > rec["last_ts"]:
                        rec["last_ts"] = entry_ts

                cmd_norm = " ".join(str(entry.get("cmd") or "").split())[:200]
                if not cmd_norm:
                    continue

                # Overall consecutive failures per command in ledger tail
                if exit_code == 0:
                    rec["consec_by_cmd"][cmd_norm] = 0
                else:
                    rec["consec_by_cmd"][cmd_norm] = rec["consec_by_cmd"].get(cmd_norm, 0) + 1

                # Hook-aligned consecutive failures since last edit + TTL + compact_ts
                offset_floor = session_offsets.get(sid, 0)
                if line_start_offset >= offset_floor:
                    if ttl_cutoff > 0 and entry_ts is not None and entry_ts < ttl_cutoff:
                        continue
                    if compact_ts > 0 and entry_ts is not None and entry_ts <= compact_ts:
                        continue
                    if exit_code == 0:
                        rec["consec_since_edit_by_cmd"][cmd_norm] = 0
                    else:
                        rec["consec_since_edit_by_cmd"][cmd_norm] = (
                            rec["consec_since_edit_by_cmd"].get(cmd_norm, 0) + 1
                        )
    except OSError as exc:
        ledger_errors.append({"source": "ledger", "path": str(ledger_path), "error": f"read_error: {exc}"})

    return per_session, corrupt_lines, ledger_errors


def _analyze_read_session(path: Path) -> tuple[dict[str, Any], str | None]:
    mtime, size_bytes = _stat_mtime_size(path)
    data, err = _read_json_dict_safe(path)
    if err is not None or data is None:
        return {
            "present": True,
            "corrupt": True,
            "error": err or "invalid_json",
            "mtime": mtime,
            "size_bytes": size_bytes,
            "files_read": 0,
            "read_entries": 0,
            "read_dedup_collisions": 0,
            "read_dedup_retries": 0,
            "last_ts": mtime,
        }, err or "invalid_json"

    entries = data.get("entries")
    if entries is None:
        entries = {}
    if not isinstance(entries, dict):
        return {
            "present": True,
            "corrupt": True,
            "error": f"invalid_entries_type: {type(entries).__name__}",
            "mtime": mtime,
            "size_bytes": size_bytes,
            "files_read": 0,
            "read_entries": 0,
            "read_dedup_collisions": 0,
            "read_dedup_retries": 0,
            "last_ts": mtime,
        }, f"invalid_entries_type: {type(entries).__name__}"

    unique_paths: set[str] = set()
    collisions = 0
    retries = 0
    max_ts: float | None = mtime

    for key, val in entries.items():
        if not isinstance(val, dict):
            continue
        raw_path = str(val.get("path") or "").strip()
        if not raw_path and isinstance(key, str):
            raw_path = key.split("|", 1)[0].strip()
        if raw_path:
            unique_paths.add(raw_path)

        warned = bool(val.get("warned_once"))
        retry_allows = _safe_nonneg_int(val.get("retry_allows"), default=0)
        if warned or retry_allows > 0:
            collisions += 1
        retries += retry_allows

        ets = _parse_ts(val.get("ts"))
        if ets is not None and (max_ts is None or ets > max_ts):
            max_ts = ets

    return {
        "present": True,
        "corrupt": False,
        "error": None,
        "mtime": mtime,
        "size_bytes": size_bytes,
        "files_read": len(unique_paths),
        "read_entries": len(entries),
        "read_dedup_collisions": collisions,
        "read_dedup_retries": retries,
        "last_ts": max_ts,
    }, None


def _analyze_guard_session(path: Path) -> tuple[dict[str, Any], str | None]:
    mtime, size_bytes = _stat_mtime_size(path)
    data, err = _read_json_dict_safe(path)
    if err is not None or data is None:
        return {
            "present": True,
            "corrupt": True,
            "error": err or "invalid_json",
            "mtime": mtime,
            "size_bytes": size_bytes,
            "last_edit_ts": None,
            "ledger_offset": 0,
            "no_diff_tool_turns": 0,
            "discovery_streak": 0,
            "discovery_calls": 0,
            "last_ts": mtime,
        }, err or "invalid_json"

    last_edit_ts = _parse_ts(data.get("last_edit_ts"))
    max_ts = mtime
    if last_edit_ts is not None and (max_ts is None or last_edit_ts > max_ts):
        max_ts = last_edit_ts

    return {
        "present": True,
        "corrupt": False,
        "error": None,
        "mtime": mtime,
        "size_bytes": size_bytes,
        "last_edit_ts": last_edit_ts,
        "ledger_offset": _safe_nonneg_int(data.get("ledger_offset"), default=0),
        "no_diff_tool_turns": _safe_nonneg_int(data.get("no_diff_tool_turns"), default=0),
        "discovery_streak": _safe_nonneg_int(data.get("discovery_streak"), default=0),
        "discovery_calls": _safe_nonneg_int(data.get("discovery_calls"), default=0),
        "last_ts": max_ts,
    }, None


def _analyze_collab_session(path: Path) -> tuple[dict[str, Any], str | None]:
    mtime, size_bytes = _stat_mtime_size(path)
    data, err = _read_json_dict_safe(path)
    if err is not None or data is None:
        return {
            "present": True,
            "corrupt": True,
            "error": err or "invalid_json",
            "mtime": mtime,
            "size_bytes": size_bytes,
            "files_edited": [],
            "files_edited_count": 0,
            "last_ts": mtime,
        }, err or "invalid_json"

    raw_modified = data.get("modified_files")
    files_edited: list[str] = []
    seen: set[str] = set()
    if isinstance(raw_modified, list):
        for item in raw_modified:
            fp = str(item or "").strip()
            if fp and fp not in seen:
                seen.add(fp)
                files_edited.append(fp)

    max_ts = mtime
    for ts_key in ("updated_at", "created_at"):
        pts = _parse_ts(data.get(ts_key))
        if pts is not None and (max_ts is None or pts > max_ts):
            max_ts = pts

    return {
        "present": True,
        "corrupt": False,
        "error": None,
        "mtime": mtime,
        "size_bytes": size_bytes,
        "files_edited": files_edited,
        "files_edited_count": len(files_edited),
        "last_ts": max_ts,
    }, None


def build_edit_audit_report(
    *,
    data_dir: Path | None = None,
    cfg: Config | None = None,
    session: str | None = None,
    limit: int = 10,
    now: float | None = None,
) -> dict[str, Any]:
    """Build a purely read-only audit report of per-session hook tool activity."""
    resolved_cfg = cfg if cfg is not None else Config.from_env()
    if data_dir is not None:
        base_data_dir = Path(data_dir).expanduser().resolve()
        cache_dir = base_data_dir / "cache"
        collab_dir = base_data_dir / "collab"
        ledger_path = base_data_dir / "ledger.jsonl"
    else:
        base_data_dir = resolved_cfg.data_dir.resolve()
        cache_dir = resolved_cfg.cache_dir.resolve()
        collab_dir = base_data_dir / "collab"
        ledger_path = resolved_cfg.ledger_path.resolve()

    read_dir = cache_dir / "read_sessions"
    guard_dir = cache_dir / "guard_sessions"

    now_ts = float(time.time() if now is None else now)
    limit_val = max(1, int(limit))
    target_session = session.strip() if session is not None else None

    repeat_fail_threshold = max(2, int(resolved_cfg.guard_repeat_failures))
    max_no_diff_turns = max(0, int(resolved_cfg.guard_max_no_diff_turns))
    session_ttl = max(0, int(resolved_cfg.guard_session_ttl_seconds))
    read_dedup_ttl = max(0, int(resolved_cfg.guard_read_dedup_ttl_seconds))

    read_files, read_partials = _scan_session_dir(read_dir, kind="read_sessions", target_session=target_session)
    guard_files, guard_partials = _scan_session_dir(guard_dir, kind="guard_sessions", target_session=target_session)
    collab_files, collab_partials = _scan_session_dir(collab_dir, kind="collab", target_session=target_session)

    partial_entries = read_partials + guard_partials + collab_partials
    corrupt_entries: list[dict[str, Any]] = []

    # Pre-read guard_sessions for ledger_offset when scanning ledger.jsonl
    guard_parsed: dict[str, dict[str, Any]] = {}
    session_offsets: dict[str, int] = {}
    for sid, gpath in guard_files.items():
        ginfo, gerr = _analyze_guard_session(gpath)
        guard_parsed[sid] = ginfo
        if gerr is not None:
            corrupt_entries.append({"session_id": sid, "source": "guard_sessions", "path": str(gpath), "error": gerr})
        else:
            session_offsets[sid] = int(ginfo["ledger_offset"])

    compact_ts = _read_compact_epoch_ts(read_dir)
    ttl_cutoff = (now_ts - session_ttl) if session_ttl > 0 else 0.0
    ledger_sessions, corrupt_ledger_lines, ledger_errors = _scan_ledger_for_sessions(
        ledger_path,
        target_session=target_session,
        session_offsets=session_offsets,
        compact_ts=compact_ts,
        ttl_cutoff=ttl_cutoff,
    )
    for lerr in ledger_errors:
        corrupt_entries.append({"session_id": "*", **lerr})

    all_sids = sorted(set(read_files) | set(guard_files) | set(collab_files) | set(ledger_sessions))

    # Pre-sort by file mtime / ledger timestamp descending so we only parse up to limit in multi-session mode
    # Wait: we still need accurate summary counts and corrupt_entries for recent/all?
    # Let's parse all discovered sessions if count is modest, or stat-sort first if huge.
    # Since hook TTL/cleanup keeps session dirs small, parsing all is fast, and we still cap returned sessions to limit_val.
    session_records: list[dict[str, Any]] = []
    for sid in all_sids:
        sources_present: list[str] = []
        corrupt_sources: list[str] = []
        timestamps: list[float] = []

        if sid in read_files:
            sources_present.append("read_sessions")
            rinfo, rerr = _analyze_read_session(read_files[sid])
            if rerr is not None:
                corrupt_sources.append("read_sessions")
                corrupt_entries.append(
                    {"session_id": sid, "source": "read_sessions", "path": str(read_files[sid]), "error": rerr}
                )
            if rinfo["last_ts"] is not None:
                timestamps.append(float(rinfo["last_ts"]))
        else:
            rinfo = {
                "present": False,
                "corrupt": False,
                "files_read": 0,
                "read_entries": 0,
                "read_dedup_collisions": 0,
                "read_dedup_retries": 0,
                "last_ts": None,
            }

        if sid in guard_parsed:
            sources_present.append("guard_sessions")
            ginfo = guard_parsed[sid]
            if ginfo["corrupt"]:
                corrupt_sources.append("guard_sessions")
            if ginfo["last_ts"] is not None:
                timestamps.append(float(ginfo["last_ts"]))
        else:
            ginfo = {
                "present": False,
                "corrupt": False,
                "last_edit_ts": None,
                "ledger_offset": 0,
                "no_diff_tool_turns": 0,
                "discovery_streak": 0,
                "discovery_calls": 0,
                "last_ts": None,
            }

        if sid in collab_files:
            sources_present.append("collab")
            cinfo, cerr = _analyze_collab_session(collab_files[sid])
            if cerr is not None:
                corrupt_sources.append("collab")
                corrupt_entries.append(
                    {"session_id": sid, "source": "collab", "path": str(collab_files[sid]), "error": cerr}
                )
            if cinfo["last_ts"] is not None:
                timestamps.append(float(cinfo["last_ts"]))
        else:
            cinfo = {
                "present": False,
                "corrupt": False,
                "files_edited": [],
                "files_edited_count": 0,
                "last_ts": None,
            }

        linfo = ledger_sessions.get(sid)
        if linfo is not None:
            sources_present.append("ledger")
            if linfo["last_ts"] is not None:
                timestamps.append(float(linfo["last_ts"]))
            consec_since_edit_map = linfo["consec_since_edit_by_cmd"]
            consec_all_map = linfo["consec_by_cmd"]
            # Use hook-aligned since-edit consecutive count when guard_sessions is present;
            # otherwise fall back to overall ledger consecutive count for incomplete old sessions.
            active_consec_map = consec_since_edit_map if ginfo["present"] and not ginfo["corrupt"] else consec_all_map
            max_consec_cmd = ""
            max_consec_val = 0
            for cmd_str, cnt in active_consec_map.items():
                if cnt > max_consec_val:
                    max_consec_val = cnt
                    max_consec_cmd = cmd_str
            ledger_cmds = int(linfo["commands"])
            ledger_fails = int(linfo["failures"])
        else:
            max_consec_val = 0
            max_consec_cmd = ""
            ledger_cmds = 0
            ledger_fails = 0

        last_activity_ts = max(timestamps) if timestamps else None
        age_seconds = max(0.0, now_ts - last_activity_ts) if last_activity_ts is not None else None
        stale = bool(session_ttl > 0 and age_seconds is not None and age_seconds > session_ttl)

        incomplete = len(corrupt_sources) > 0 or (
            not rinfo["present"] and not ginfo["present"] and not cinfo["present"]
        ) or (
            ginfo["present"] and ginfo["last_edit_ts"] is not None and not cinfo["present"]
        )

        # Determine status
        attention = (
            len(corrupt_sources) > 0
            or max_consec_val >= repeat_fail_threshold
            or (max_no_diff_turns > 0 and int(ginfo["no_diff_tool_turns"]) >= max_no_diff_turns)
        )
        if len(corrupt_sources) > 0:
            status = "corrupt"
        elif attention:
            status = "attention"
        elif int(rinfo["read_dedup_collisions"]) > 0 or int(ginfo["no_diff_tool_turns"]) > 0 or max_consec_val > 0:
            status = "warn"
        else:
            status = "clean"

        session_records.append(
            {
                "session_id": sid,
                "status": status,
                "files_read": int(rinfo["files_read"]),
                "read_entries": int(rinfo["read_entries"]),
                "files_edited": list(cinfo["files_edited"]) if target_session is not None else [],
                "files_edited_count": int(cinfo["files_edited_count"]),
                "has_edit_timestamp": ginfo["last_edit_ts"] is not None,
                "last_edit_iso": _utc_iso(ginfo["last_edit_ts"]),
                "read_dedup_collisions": int(rinfo["read_dedup_collisions"]),
                "read_dedup_retries": int(rinfo["read_dedup_retries"]),
                "consecutive_failures": int(max_consec_val),
                "consecutive_failure_cmd": max_consec_cmd or None,
                "ledger_commands": ledger_cmds,
                "ledger_failures": ledger_fails,
                "no_diff_tool_turns": int(ginfo["no_diff_tool_turns"]),
                "last_activity_ts": last_activity_ts,
                "last_activity_iso": _utc_iso(last_activity_ts),
                "age_seconds": round(age_seconds, 1) if age_seconds is not None else None,
                "age_human": _format_age(age_seconds),
                "stale": stale,
                "incomplete": incomplete,
                "sources_present": sources_present,
                "corrupt_sources": corrupt_sources,
            }
        )

    # Sort newest first by last_activity_ts descending, then session_id
    session_records.sort(
        key=lambda s: (
            -(float(s["last_activity_ts"]) if s.get("last_activity_ts") is not None else -1.0),
            str(s.get("session_id") or ""),
        )
    )

    total_files_read = sum(int(s["files_read"]) for s in session_records)
    total_files_edited = sum(int(s["files_edited_count"]) for s in session_records)
    total_dedup_collisions = sum(int(s["read_dedup_collisions"]) for s in session_records)
    max_consecutive_failures = max((int(s["consecutive_failures"]) for s in session_records), default=0)
    attention_sessions = sum(1 for s in session_records if s["status"] in ("attention", "corrupt"))

    if target_session is not None:
        found = len(session_records) > 0
        has_issues = (
            not found
            or len(corrupt_entries) > 0
            or len(partial_entries) > 0
            or attention_sessions > 0
        )
    else:
        found = len(session_records) > 0
        has_issues = (
            len(corrupt_entries) > 0
            or len(partial_entries) > 0
            or corrupt_ledger_lines > 0
            or attention_sessions > 0
        )

    exit_code = 1 if has_issues else 0

    return {
        "schema_version": 1,
        "generated_at": _utc_iso(now_ts),
        "mode": "single" if target_session is not None else "summary",
        "requested_session": target_session,
        "found": found,
        "data_dir": str(base_data_dir),
        "paths": {
            "read_sessions_dir": str(read_dir),
            "guard_sessions_dir": str(guard_dir),
            "collab_dir": str(collab_dir),
            "ledger_path": str(ledger_path),
        },
        "thresholds": {
            "guard_read_dedup": bool(resolved_cfg.guard_read_dedup),
            "guard_read_dedup_ttl_seconds": read_dedup_ttl,
            "guard_repeat_failures": repeat_fail_threshold,
            "guard_max_no_diff_turns": max_no_diff_turns,
            "guard_session_ttl_seconds": session_ttl,
        },
        "summary": {
            "total_sessions": len(session_records),
            "returned_sessions": min(len(session_records), limit_val),
            "attention_sessions": attention_sessions,
            "total_files_read": total_files_read,
            "total_files_edited": total_files_edited,
            "total_read_dedup_collisions": total_dedup_collisions,
            "max_consecutive_failures": max_consecutive_failures,
            "corrupt_files": len(corrupt_entries),
            "partial_files": len(partial_entries),
            "corrupt_ledger_lines": corrupt_ledger_lines,
        },
        "limit": limit_val,
        "sessions": session_records[:limit_val],
        "corrupt_entries": corrupt_entries[:limit_val],
        "partial_entries": partial_entries[:limit_val],
        "exit_code": exit_code,
    }


def format_edit_audit_report(report: dict[str, Any]) -> str:
    """Format edit-audit report into concise human-readable text."""
    mode = report.get("mode", "summary")
    summary = report.get("summary") or {}
    thresholds = report.get("thresholds") or {}
    sessions = report.get("sessions") or []
    corrupt_entries = report.get("corrupt_entries") or []
    partial_entries = report.get("partial_entries") or []

    lines: list[str] = []
    if mode == "single":
        req = report.get("requested_session") or ""
        if not report.get("found"):
            lines.append(f"FrostByte Edit Audit — session '{req}' not found (data_dir={report.get('data_dir')})")
            if partial_entries or corrupt_entries:
                lines.append(
                    f"Warnings: corrupt_files={summary.get('corrupt_files', 0)}, "
                    f"partial_files={summary.get('partial_files', 0)}"
                )
            return "\n".join(lines)

        s = sessions[0]
        lines.append(
            f"FrostByte Edit Audit — session {s['session_id']} "
            f"[{s['status'].upper()}] (age={s['age_human']}, stale={s['stale']})"
        )
        lines.append(
            f"Reads: {s['files_read']} files ({s['read_entries']} entries) | "
            f"Read-dedup collisions: {s['read_dedup_collisions']} (retries={s['read_dedup_retries']})"
        )
        edit_note = ""
        if s["files_edited_count"] == 0 and s["has_edit_timestamp"]:
            edit_note = f" (last_edit_ts={s['last_edit_iso']}, paths not recorded in collab)"
        lines.append(
            f"Edits: {s['files_edited_count']} files{edit_note} | "
            f"No-diff turns: {s['no_diff_tool_turns']}/{thresholds.get('guard_max_no_diff_turns', 4)}"
        )
        fail_cmd = f" ({s['consecutive_failure_cmd']})" if s.get("consecutive_failure_cmd") else ""
        lines.append(
            f"Consecutive failures: {s['consecutive_failures']}/{thresholds.get('guard_repeat_failures', 2)}{fail_cmd} | "
            f"Ledger cmds: {s['ledger_commands']} (failures={s['ledger_failures']})"
        )
        if s.get("files_edited"):
            shown = ", ".join(s["files_edited"][:10])
            extra = f" (+{len(s['files_edited']) - 10} more)" if len(s["files_edited"]) > 10 else ""
            lines.append(f"Edited files: {shown}{extra}")
        if s.get("incomplete"):
            lines.append(f"Note: incomplete state (sources={','.join(s.get('sources_present') or []) or 'none'})")
        if corrupt_entries or partial_entries:
            lines.append(
                f"Warnings: corrupt_files={summary.get('corrupt_files', 0)}, "
                f"partial_files={summary.get('partial_files', 0)}"
            )
        return "\n".join(lines)

    lines.append(
        f"FrostByte Edit Audit (data_dir={report.get('data_dir')}) — "
        f"{summary.get('total_sessions', 0)} sessions | "
        f"read_files={summary.get('total_files_read', 0)} | "
        f"edited_files={summary.get('total_files_edited', 0)} | "
        f"dedup_collisions={summary.get('total_read_dedup_collisions', 0)} | "
        f"max_consec_fail={summary.get('max_consecutive_failures', 0)}"
    )
    lines.append(
        f"Thresholds: repeat_fail>={thresholds.get('guard_repeat_failures', 2)}, "
        f"no_diff>={thresholds.get('guard_max_no_diff_turns', 4)}, "
        f"read_dedup_ttl={thresholds.get('guard_read_dedup_ttl_seconds', 180)}s, "
        f"session_ttl={thresholds.get('guard_session_ttl_seconds', 300)}s"
    )

    if not sessions:
        lines.append("No session hook state recorded yet.")
    else:
        lines.append("")
        lines.append(
            f"{'SESSION':<24} {'STATUS':<10} {'READ':>5} {'EDIT':>5} {'DEDUP':>6} {'FAIL':>5} {'AGE':>7} {'SOURCES'}"
        )
        lines.append("-" * 82)
        for s in sessions:
            sid_disp = str(s["session_id"])
            if len(sid_disp) > 23:
                sid_disp = sid_disp[:20] + "..."
            edit_disp = str(s["files_edited_count"])
            if s["files_edited_count"] == 0 and s["has_edit_timestamp"]:
                edit_disp = "0*"
            sources = ",".join(s.get("sources_present") or []) or "-"
            lines.append(
                f"{sid_disp:<24} {s['status']:<10} {s['files_read']:>5} {edit_disp:>5} "
                f"{s['read_dedup_collisions']:>6} {s['consecutive_failures']:>5} "
                f"{s['age_human']:>7} {sources}"
            )
        total_s = int(summary.get("total_sessions", 0))
        ret_s = int(summary.get("returned_sessions", len(sessions)))
        if total_s > ret_s:
            lines.append(f"... showing {ret_s} of {total_s} sessions (use --limit to view more)")

    if corrupt_entries or partial_entries or int(summary.get("corrupt_ledger_lines", 0)) > 0:
        lines.append(
            f"Warnings: corrupt_files={summary.get('corrupt_files', 0)}, "
            f"partial_files={summary.get('partial_files', 0)}, "
            f"corrupt_ledger_lines={summary.get('corrupt_ledger_lines', 0)}"
        )

    return "\n".join(lines)
