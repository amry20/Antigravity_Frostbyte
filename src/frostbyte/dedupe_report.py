"""Read-only report of hook-layer read-dedup collisions and consecutive command failures."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .config import Config
from .edit_audit_report import (
    _LEDGER_TAIL_MAX_BYTES,
    _SESSION_ID_RE,
    _analyze_guard_session,
    _analyze_read_session,
    _format_age,
    _parse_ts,
    _read_compact_epoch_ts,
    _read_json_dict_safe,
    _safe_nonneg_int,
    _scan_ledger_for_sessions,
    _scan_session_dir,
    _utc_iso,
)


def _extract_dedup_paths(path: Path) -> list[dict[str, Any]]:
    """Extract colliding read-dedup paths from a read_sessions/<sid>.json file (read-only)."""
    data, err = _read_json_dict_safe(path)
    if err is not None or data is None:
        return []
    entries = data.get("entries")
    if not isinstance(entries, dict):
        return []
    by_path: dict[str, dict[str, int]] = {}
    for key, val in entries.items():
        if not isinstance(val, dict):
            continue
        warned = bool(val.get("warned_once"))
        retries = _safe_nonneg_int(val.get("retry_allows"), default=0)
        if not warned and retries <= 0:
            continue
        raw_path = str(val.get("path") or "").strip()
        if not raw_path and isinstance(key, str):
            raw_path = key.split("|", 1)[0].strip()
        if not raw_path:
            raw_path = "<unknown>"
        rec = by_path.setdefault(raw_path, {"collisions": 0, "retries": 0})
        rec["collisions"] += 1
        rec["retries"] += retries
    out = [
        {"path": p, "collisions": stats["collisions"], "retries": stats["retries"]}
        for p, stats in by_path.items()
    ]
    out.sort(key=lambda item: (-int(item["collisions"]), -int(item["retries"]), str(item["path"])))
    return out


def build_dedupe_report(
    *,
    data_dir: Path | None = None,
    cfg: Config | None = None,
    limit: int = 20,
    now: float | None = None,
) -> dict[str, Any]:
    """Build a purely read-only summary of read-dedup collisions and consecutive failures per session."""
    import time

    resolved_cfg = cfg if cfg is not None else Config.from_env()
    base_data_dir = Path(data_dir) if data_dir is not None else resolved_cfg.data_dir
    cache_dir = base_data_dir / "cache"
    read_dir = cache_dir / "read_sessions"
    guard_dir = cache_dir / "guard_sessions"
    ledger_path = base_data_dir / "ledger.jsonl"

    now_ts = float(now) if now is not None else time.time()
    limit_val = max(1, int(limit))

    repeat_fail_threshold = max(2, int(resolved_cfg.guard_repeat_failures))
    session_ttl = max(0, int(resolved_cfg.guard_session_ttl_seconds))
    read_dedup_ttl = max(0, int(resolved_cfg.guard_read_dedup_ttl_seconds))
    ttl_cutoff = (now_ts - session_ttl) if session_ttl > 0 else 0.0

    read_files, read_partials = _scan_session_dir(read_dir, kind="read_sessions")
    guard_files, guard_partials = _scan_session_dir(guard_dir, kind="guard_sessions")

    corrupt_entries: list[dict[str, Any]] = []
    partial_entries: list[dict[str, Any]] = [*read_partials, *guard_partials]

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
    ledger_sessions, corrupt_ledger_lines, ledger_errors = _scan_ledger_for_sessions(
        ledger_path,
        target_session=None,
        session_offsets=session_offsets,
        compact_ts=compact_ts,
        ttl_cutoff=ttl_cutoff,
    )
    corrupt_entries.extend(ledger_errors)

    all_sids = sorted(set(read_files) | set(guard_files) | set(ledger_sessions))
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
                dedup_paths: list[dict[str, Any]] = []
            else:
                dedup_paths = _extract_dedup_paths(read_files[sid])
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
            dedup_paths = []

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

        linfo = ledger_sessions.get(sid)
        failing_commands: list[dict[str, Any]] = []
        if linfo is not None:
            sources_present.append("ledger")
            if linfo["last_ts"] is not None:
                timestamps.append(float(linfo["last_ts"]))
            active_consec_map = (
                linfo["consec_since_edit_by_cmd"]
                if ginfo["present"] and not ginfo["corrupt"]
                else linfo["consec_by_cmd"]
            )
            max_consec_cmd = ""
            max_consec_val = 0
            for cmd_str, cnt in active_consec_map.items():
                if cnt > 0:
                    failing_commands.append({"cmd": cmd_str, "consecutive_failures": int(cnt)})
                if cnt > max_consec_val:
                    max_consec_val = int(cnt)
                    max_consec_cmd = cmd_str
            failing_commands.sort(key=lambda item: (-int(item["consecutive_failures"]), str(item["cmd"])))
            ledger_cmds = int(linfo["commands"])
            ledger_fails = int(linfo["failures"])
        else:
            max_consec_val = 0
            max_consec_cmd = ""
            ledger_cmds = 0
            ledger_fails = 0

        dedup_collisions = int(rinfo["read_dedup_collisions"])
        dedup_retries = int(rinfo["read_dedup_retries"])
        total_incidents = dedup_collisions + max_consec_val

        last_activity_ts = max(timestamps) if timestamps else None
        age_seconds = max(0.0, now_ts - last_activity_ts) if last_activity_ts is not None else None
        stale = bool(session_ttl > 0 and age_seconds is not None and age_seconds > session_ttl)

        if len(corrupt_sources) > 0:
            status = "corrupt"
        elif max_consec_val >= repeat_fail_threshold or dedup_retries >= 1:
            status = "attention"
        elif dedup_collisions > 0 or max_consec_val > 0:
            status = "warn"
        else:
            status = "clean"

        session_records.append(
            {
                "session_id": sid,
                "status": status,
                "total_incidents": total_incidents,
                "read_dedup_collisions": dedup_collisions,
                "read_dedup_retries": dedup_retries,
                "dedup_paths": dedup_paths[:5],
                "read_entries": int(rinfo["read_entries"]),
                "files_read": int(rinfo["files_read"]),
                "consecutive_failures": max_consec_val,
                "consecutive_failure_cmd": max_consec_cmd or None,
                "failing_commands": failing_commands[:5],
                "ledger_commands": ledger_cmds,
                "ledger_failures": ledger_fails,
                "last_activity_ts": last_activity_ts,
                "last_activity_iso": _utc_iso(last_activity_ts),
                "age_seconds": round(age_seconds, 1) if age_seconds is not None else None,
                "age_human": _format_age(age_seconds),
                "stale": stale,
                "sources_present": sources_present,
                "corrupt_sources": corrupt_sources,
            }
        )

    # Sort descending by frequency of read-dedup collisions + consecutive failures
    session_records.sort(
        key=lambda s: (
            -int(s["total_incidents"]),
            -int(s["read_dedup_collisions"]),
            -int(s["consecutive_failures"]),
            -int(s["read_dedup_retries"]),
            -(float(s["last_activity_ts"]) if s.get("last_activity_ts") is not None else -1.0),
            str(s.get("session_id") or ""),
        )
    )

    total_collisions = sum(int(s["read_dedup_collisions"]) for s in session_records)
    total_retries = sum(int(s["read_dedup_retries"]) for s in session_records)
    max_consecutive = max((int(s["consecutive_failures"]) for s in session_records), default=0)
    sessions_with_collisions = sum(1 for s in session_records if int(s["read_dedup_collisions"]) > 0)
    sessions_over_fail_threshold = sum(
        1 for s in session_records if int(s["consecutive_failures"]) >= repeat_fail_threshold
    )
    attention_sessions = sum(1 for s in session_records if s["status"] in ("attention", "corrupt"))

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
        "data_dir": str(base_data_dir),
        "paths": {
            "read_sessions_dir": str(read_dir),
            "guard_sessions_dir": str(guard_dir),
            "ledger_path": str(ledger_path),
        },
        "thresholds": {
            "guard_read_dedup": bool(resolved_cfg.guard_read_dedup),
            "guard_read_dedup_ttl_seconds": read_dedup_ttl,
            "guard_repeat_failures": repeat_fail_threshold,
            "guard_session_ttl_seconds": session_ttl,
            "ledger_tail_max_bytes": _LEDGER_TAIL_MAX_BYTES,
        },
        "summary": {
            "total_sessions": len(session_records),
            "returned_sessions": min(len(session_records), limit_val),
            "attention_sessions": attention_sessions,
            "sessions_with_collisions": sessions_with_collisions,
            "sessions_over_failure_threshold": sessions_over_fail_threshold,
            "total_read_dedup_collisions": total_collisions,
            "total_read_dedup_retries": total_retries,
            "max_consecutive_failures": max_consecutive,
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


def format_dedupe_report(report: dict[str, Any]) -> str:
    """Format a dedupe_report dict into a concise human-readable CLI report."""
    summary = report.get("summary") or {}
    thresholds = report.get("thresholds") or {}
    sessions = report.get("sessions") or []
    corrupt_entries = report.get("corrupt_entries") or []
    partial_entries = report.get("partial_entries") or []

    lines: list[str] = [
        f"FrostByte Dedupe & Failure Report (data_dir={report.get('data_dir', '-')})",
        (
            f"Thresholds: read_dedup={'on' if thresholds.get('guard_read_dedup', True) else 'off'} "
            f"(ttl={thresholds.get('guard_read_dedup_ttl_seconds', 180)}s), "
            f"repeat_failures>={thresholds.get('guard_repeat_failures', 2)}, "
            f"session_ttl={thresholds.get('guard_session_ttl_seconds', 300)}s"
        ),
        (
            f"Summary: sessions={summary.get('total_sessions', 0)} "
            f"(showing {summary.get('returned_sessions', 0)}), "
            f"dedup_collisions={summary.get('total_read_dedup_collisions', 0)} "
            f"(retries={summary.get('total_read_dedup_retries', 0)}), "
            f"max_consec_failures={summary.get('max_consecutive_failures', 0)}, "
            f"attention={summary.get('attention_sessions', 0)}, "
            f"exit_code={report.get('exit_code', 0)}"
        ),
    ]

    if not sessions:
        lines.append("No hook read-dedup or ledger session state found.")
    else:
        lines.append("")
        lines.append("Sessions (sorted by incident frequency):")
        for s in sessions:
            cmd = s.get("consecutive_failure_cmd") or "-"
            if len(cmd) > 60:
                cmd = cmd[:57] + "..."
            lines.append(
                f"  - [{str(s.get('status', 'clean')).upper()}] {s.get('session_id')} | "
                f"incidents={s.get('total_incidents', 0)} "
                f"(dedup={s.get('read_dedup_collisions', 0)}, retries={s.get('read_dedup_retries', 0)}, "
                f"consec_fail={s.get('consecutive_failures', 0)}) | "
                f"age={s.get('age_human', '-')} | fail_cmd={cmd}"
            )

    if corrupt_entries or partial_entries or int(summary.get("corrupt_ledger_lines", 0) or 0) > 0:
        lines.append("")
        lines.append(
            f"State anomalies: corrupt_files={summary.get('corrupt_files', 0)}, "
            f"partial_files={summary.get('partial_files', 0)}, "
            f"corrupt_ledger_lines={summary.get('corrupt_ledger_lines', 0)}"
        )
        for item in corrupt_entries[:5]:
            lines.append(f"  - corrupt [{item.get('source', '?')}] {item.get('path', '?')}: {item.get('error', '?')}")
        for item in partial_entries[:5]:
            lines.append(f"  - partial [{item.get('source', '?')}] {item.get('path', '?')}: {item.get('error', '?')}")

    return "\n".join(lines)


__all__ = [
    "build_dedupe_report",
    "format_dedupe_report",
]
