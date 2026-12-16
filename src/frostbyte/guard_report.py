"""Read-only circuit-breaker guard session report for FrostByte."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import time
from typing import Any

from .config import Config

DEFAULT_LIMIT = 20

_STATUS_ORDER = {
    "corrupt": 0,
    "tripped": 1,
    "warming": 2,
    "normal": 3,
}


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


def _reject_non_finite(constant: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {constant}")


def _safe_nonneg_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool) or raw == "":
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val < 0:
        return None
    return val


def _parse_nonneg_int_strict(raw: Any) -> tuple[int | None, str | None]:
    if raw is None:
        return None, "missing_field: no_diff_tool_turns"
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None, f"invalid_field: no_diff_tool_turns expected int, got {type(raw).__name__}"
    if raw < 0:
        return None, f"invalid_field: no_diff_tool_turns must be >= 0, got {raw}"
    return raw, None


def _classify_breaker_status(no_diff_turns: int, max_no_diff_turns: int) -> str:
    if max_no_diff_turns > 0:
        if no_diff_turns >= max_no_diff_turns:
            return "tripped"
        if no_diff_turns > 0:
            return "warming"
    return "normal"


def _read_guard_json_safe(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        return None, f"read_error: {exc}"
    if not raw.strip():
        return None, "corrupt_json: empty or truncated file"
    try:
        parsed = json.loads(raw, parse_constant=_reject_non_finite)
    except (json.JSONDecodeError, ValueError) as exc:
        detail = f"{exc.msg} (line {exc.lineno})" if isinstance(exc, json.JSONDecodeError) else str(exc)
        return None, f"corrupt_json: {detail}"
    if not isinstance(parsed, dict):
        return None, f"invalid_schema: expected JSON object, got {type(parsed).__name__}"
    return parsed, None


def _is_partial_temp_file(name: str) -> bool:
    return ".tmp." in name or name.endswith(".tmp")


def _extract_last_guard_ts(data: dict[str, Any], mtime: float | None) -> float | None:
    candidates: list[float] = []
    if mtime is not None and math.isfinite(mtime) and mtime > 0:
        candidates.append(mtime)
    for key in ("last_edit_ts", "last_tool_sig_epoch", "prev_tool_sig_epoch"):
        val = _safe_nonneg_float(data.get(key))
        if val is not None and val > 0:
            candidates.append(val)
    calls = data.get("discovery_calls")
    if isinstance(calls, dict):
        for entry in calls.values():
            if isinstance(entry, dict):
                ts_val = _safe_nonneg_float(entry.get("ts"))
                if ts_val is not None and ts_val > 0:
                    candidates.append(ts_val)
    if not candidates:
        return None
    return max(candidates)


def build_guard_report(
    *,
    data_dir: Path | str | None = None,
    cfg: Config | None = None,
    limit: int = DEFAULT_LIMIT,
    max_no_diff_turns: int | None = None,
    stale_seconds: int | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Build a purely read-only report of persisted per-session circuit-breaker states."""
    resolved_cfg = cfg if cfg is not None else Config.from_env()
    base_data_dir = Path(data_dir).expanduser().resolve() if data_dir is not None else resolved_cfg.data_dir.resolve()
    guard_dir = base_data_dir / "cache" / "guard_sessions"

    threshold = (
        max(0, int(max_no_diff_turns))
        if max_no_diff_turns is not None
        else max(0, int(resolved_cfg.guard_max_no_diff_turns))
    )
    stale_ttl = (
        max(0, int(stale_seconds))
        if stale_seconds is not None
        else max(0, int(resolved_cfg.guard_session_ttl_seconds))
    )
    now_ts = float(time.time() if now is None else now)
    limit_val = max(1, int(limit))

    sessions: list[dict[str, Any]] = []
    corrupt_entries: list[dict[str, Any]] = []
    partial_entries: list[dict[str, Any]] = []

    guard_dir_exists = guard_dir.is_dir()
    if guard_dir_exists:
        try:
            dir_entries = sorted(guard_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            dir_entries = []
            corrupt_entries.append(
                {
                    "session_id": "*",
                    "path": str(guard_dir),
                    "last_guard_ts": None,
                    "last_guard_iso": None,
                    "error": f"read_error: {exc}",
                }
            )

        for entry in dir_entries:
            if not entry.is_file():
                continue
            name = entry.name
            try:
                st = entry.stat()
                mtime = float(st.st_mtime) if math.isfinite(st.st_mtime) else None
                size_bytes = int(st.st_size)
            except OSError:
                mtime = None
                size_bytes = 0

            if _is_partial_temp_file(name):
                partial_entries.append(
                    {
                        "file_name": name,
                        "path": str(entry),
                        "size_bytes": size_bytes,
                        "last_guard_ts": mtime,
                        "last_guard_iso": _utc_iso(mtime),
                        "error": "half-written temp file",
                    }
                )
                continue

            if entry.suffix != ".json" or name.startswith("."):
                continue

            sid = entry.stem
            data, read_err = _read_guard_json_safe(entry)
            if read_err is not None or data is None:
                corrupt_entries.append(
                    {
                        "session_id": sid,
                        "path": str(entry),
                        "last_guard_ts": mtime,
                        "last_guard_iso": _utc_iso(mtime),
                        "error": read_err or "corrupt_json",
                    }
                )
                continue

            no_diff_turns, field_err = _parse_nonneg_int_strict(data.get("no_diff_tool_turns"))
            if field_err is not None or no_diff_turns is None:
                corrupt_entries.append(
                    {
                        "session_id": sid,
                        "path": str(entry),
                        "last_guard_ts": mtime,
                        "last_guard_iso": _utc_iso(mtime),
                        "error": field_err or "invalid_field: no_diff_tool_turns",
                    }
                )
                continue

            last_guard_ts = _extract_last_guard_ts(data, mtime)
            age_seconds = max(0.0, now_ts - last_guard_ts) if last_guard_ts is not None else None
            is_stale = bool(stale_ttl > 0 and age_seconds is not None and age_seconds > stale_ttl)
            status = _classify_breaker_status(no_diff_turns, threshold)
            last_edit_ts = _safe_nonneg_float(data.get("last_edit_ts"))
            if last_edit_ts is not None and last_edit_ts <= 0:
                last_edit_ts = None

            sessions.append(
                {
                    "session_id": sid,
                    "no_diff_tool_turns": no_diff_turns,
                    "status": status,
                    "stale": is_stale,
                    "age_seconds": round(age_seconds, 1) if age_seconds is not None else None,
                    "last_guard_ts": last_guard_ts,
                    "last_guard_iso": _utc_iso(last_guard_ts),
                    "last_edit_ts": last_edit_ts,
                    "last_edit_iso": _utc_iso(last_edit_ts),
                    "last_tool_step": (
                        data.get("last_tool_step")
                        if isinstance(data.get("last_tool_step"), int)
                        and not isinstance(data.get("last_tool_step"), bool)
                        else None
                    ),
                    "path": str(entry),
                }
            )

    sessions.sort(
        key=lambda s: (
            _STATUS_ORDER.get(str(s.get("status") or "normal"), 9),
            -(float(s["last_guard_ts"]) if s.get("last_guard_ts") is not None else -1.0),
            str(s.get("session_id") or ""),
        )
    )

    normal_count = sum(1 for s in sessions if s["status"] == "normal")
    warming_count = sum(1 for s in sessions if s["status"] == "warming")
    tripped_count = sum(1 for s in sessions if s["status"] == "tripped")
    stale_count = sum(1 for s in sessions if s["stale"])
    total_no_diff_turns = sum(int(s["no_diff_tool_turns"]) for s in sessions)

    has_issues = tripped_count > 0 or len(corrupt_entries) > 0 or len(partial_entries) > 0
    exit_code = 1 if has_issues else 0

    return {
        "schema_version": 1,
        "generated_at": _utc_iso(now_ts),
        "data_dir": str(base_data_dir),
        "guard_dir": str(guard_dir),
        "guard_dir_exists": guard_dir_exists,
        "thresholds": {
            "max_no_diff_turns": threshold,
            "stale_ttl_seconds": stale_ttl,
            "breaker_enabled": threshold > 0,
        },
        "summary": {
            "total_sessions": len(sessions),
            "normal_sessions": normal_count,
            "warming_sessions": warming_count,
            "tripped_sessions": tripped_count,
            "stale_sessions": stale_count,
            "corrupt_sessions": len(corrupt_entries),
            "partial_entries": len(partial_entries),
            "total_no_diff_turns": total_no_diff_turns,
        },
        "returned_sessions": min(len(sessions), limit_val),
        "limit": limit_val,
        "sessions": sessions[:limit_val],
        "corrupt_entries": corrupt_entries[:limit_val],
        "partial_entries": partial_entries[:limit_val],
        "exit_code": exit_code,
    }


def format_guard_report(report: dict[str, Any]) -> str:
    """Format guard report into concise human-readable text."""
    summary = report.get("summary") or {}
    thresholds = report.get("thresholds") or {}
    max_turns = int(thresholds.get("max_no_diff_turns", 0) or 0)
    stale_ttl = int(thresholds.get("stale_ttl_seconds", 0) or 0)
    thresh_label = f"{max_turns}" if max_turns > 0 else "disabled(0)"

    lines: list[str] = [
        f"FrostByte Guard Report ({report.get('guard_dir', '')})",
        (
            f"Thresholds: max_no_diff_turns={thresh_label}, stale_ttl={stale_ttl}s | "
            f"Sessions: total={summary.get('total_sessions', 0)}, "
            f"normal={summary.get('normal_sessions', 0)}, "
            f"warming={summary.get('warming_sessions', 0)}, "
            f"tripped={summary.get('tripped_sessions', 0)}, "
            f"stale={summary.get('stale_sessions', 0)} | "
            f"Total no-diff turns: {summary.get('total_no_diff_turns', 0)}"
        ),
    ]

    corrupt_count = int(summary.get("corrupt_sessions", 0) or 0)
    partial_count = int(summary.get("partial_entries", 0) or 0)
    if corrupt_count or partial_count:
        lines.append(f"Warnings: corrupt={corrupt_count}, partial_tmp={partial_count}")

    if not report.get("guard_dir_exists"):
        lines.append("No guard sessions directory found (0 sessions).")
        return "\n".join(lines)

    sessions = report.get("sessions") or []
    corrupt_entries = report.get("corrupt_entries") or []
    partial_entries = report.get("partial_entries") or []

    if not sessions and not corrupt_entries and not partial_entries:
        lines.append("No guard sessions recorded yet (0 sessions).")
        return "\n".join(lines)

    for s in sessions:
        status_tag = str(s.get("status") or "normal").upper()
        stale_tag = " [STALE]" if s.get("stale") else ""
        turns = s.get("no_diff_tool_turns")
        ts_str = s.get("last_guard_iso") or "unknown"
        age_str = _format_age(s.get("age_seconds"))
        lines.append(
            f"- [{status_tag}]{stale_tag} {s.get('session_id')}: "
            f"no_diff_turns={turns}/{thresh_label} | last_guard={ts_str} (age={age_str})"
        )

    total_valid = int(summary.get("total_sessions", 0) or 0)
    returned_valid = int(report.get("returned_sessions", len(sessions)) or 0)
    if total_valid > returned_valid:
        lines.append(f"... showing {returned_valid} of {total_valid} valid sessions (use --limit to view more)")

    for c in corrupt_entries:
        lines.append(
            f"- [CORRUPT] {c.get('session_id')}: no_diff_turns=unknown | "
            f"last_guard={c.get('last_guard_iso') or 'unknown'} | error={c.get('error')}"
        )

    for p in partial_entries:
        lines.append(
            f"- [PARTIAL] {p.get('file_name')}: size={p.get('size_bytes', 0)}B | "
            f"last_guard={p.get('last_guard_iso') or 'unknown'} | {p.get('error')}"
        )

    return "\n".join(lines)
