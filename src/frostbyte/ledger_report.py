"""Streaming, read-only ledger summary report for AntigravityFrostByte."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import json
import math
from pathlib import Path
from typing import Any

DEFAULT_TOP = 10
MAX_CMD_CHARS = 80


def _reject_non_finite(constant: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {constant}")


def _safe_int(raw: Any, default: int = 0) -> int:
    if raw is None or isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw) if math.isfinite(raw) else default
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return default
        try:
            val = float(s)
            return int(val) if math.isfinite(val) else default
        except ValueError:
            return default
    return default


def _parse_ts(raw: Any) -> tuple[float | None, str | None]:
    if raw is None or isinstance(raw, bool):
        return None, None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val):
            return None, None
        try:
            iso = datetime.fromtimestamp(val, tz=timezone.utc).isoformat(timespec="seconds")
            return val, iso
        except (OSError, OverflowError, ValueError):
            return None, None
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None, None
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp(), s
        except (ValueError, OverflowError):
            return None, None
    return None, None


def _compact_cmd(raw_cmd: Any) -> str:
    text = " ".join(str(raw_cmd or "").split())
    if not text:
        return "(unknown)"
    if len(text) <= MAX_CMD_CHARS:
        return text
    return text[: MAX_CMD_CHARS - 1].rstrip() + "…"


def _extract_category(obj: dict[str, Any]) -> str:
    for key in ("strategy", "category", "stage"):
        val = obj.get(key)
        if val is not None:
            s = str(val).strip()
            if s:
                return s
    return "uncategorized"


def _extract_cmd(obj: dict[str, Any]) -> str:
    for key in ("cmd", "path", "host"):
        val = obj.get(key)
        if val is not None:
            s = _compact_cmd(val)
            if s != "(unknown)":
                return s
    return "(unknown)"


def _extract_metrics(obj: dict[str, Any]) -> tuple[int, int, int, int]:
    """Return (raw_units, out_units, saved_units, est_tokens_saved)."""
    if "raw_bytes" in obj or "out_bytes" in obj:
        raw_u = max(0, _safe_int(obj.get("raw_bytes"), 0))
        out_u = max(0, _safe_int(obj.get("out_bytes"), 0))
        saved_u = max(0, raw_u - out_u)
    elif "raw_chars" in obj or "out_chars" in obj:
        raw_u = max(0, _safe_int(obj.get("raw_chars"), 0))
        out_u = max(0, _safe_int(obj.get("out_chars"), 0))
        prefix_saved = max(0, _safe_int(obj.get("prefix_saved_chars"), 0))
        saved_u = max(0, raw_u - out_u) + prefix_saved
    else:
        raw_u = 0
        out_u = 0
        saved_u = max(0, _safe_int(obj.get("chars_saved"), 0))

    if obj.get("est_tokens_saved") is not None:
        tok_saved = max(0, _safe_int(obj.get("est_tokens_saved"), 0))
    elif obj.get("tokens_saved") is not None:
        tok_saved = max(0, _safe_int(obj.get("tokens_saved"), 0))
    else:
        tok_saved = 0

    return raw_u, out_u, saved_u, tok_saved


def _empty_report(
    path: Path,
    *,
    exists: bool,
    status: str,
    limit: int | None,
    blank_lines: int = 0,
    error: str | None = None,
) -> dict[str, Any]:
    warnings: list[str] = []
    if error:
        warnings.append(error)
    return {
        "ledger_path": str(path),
        "exists": exists,
        "status": status,
        "error": error,
        "limit": limit,
        "limit_reached": False,
        "scanned_lines": 0,
        "total_entries": 0,
        "corrupt_lines": 0,
        "corrupt_sample_lines": [],
        "incomplete_tail_line": False,
        "blank_lines": blank_lines,
        "cache_hits": 0,
        "total_raw_bytes": 0,
        "total_out_bytes": 0,
        "total_bytes_saved": 0,
        "savings_percent": 0.0,
        "total_est_tokens_saved": 0,
        "time_range": {
            "oldest_ts": None,
            "newest_ts": None,
            "span_seconds": None,
            "entries_with_valid_ts": 0,
            "entries_without_valid_ts": 0,
        },
        "by_category": [],
        "top_commands": [],
        "total_unique_commands": 0,
        "warnings": warnings,
    }


def build_ledger_report(
    ledger_path: Path,
    *,
    limit: int | None = None,
    top_n: int = DEFAULT_TOP,
) -> dict[str, Any]:
    """Stream-read a JSONL condensation ledger and return a read-only summary report.

    When ``limit`` is provided, scanning stops after ``limit`` non-empty lines
    from the start of the file. ``limit_reached`` is ``True`` only if at least
    one additional non-empty line remained unread.
    """
    if limit is not None and limit <= 0:
        raise ValueError("--limit must be >= 1")
    if top_n <= 0:
        raise ValueError("--top must be >= 1")

    if not ledger_path.exists():
        return _empty_report(ledger_path, exists=False, status="missing", limit=limit)
    if ledger_path.is_dir():
        return _empty_report(
            ledger_path,
            exists=True,
            status="unreadable",
            limit=limit,
            error=f"path is a directory, not a ledger file: {ledger_path}",
        )

    scanned_lines = 0
    total_entries = 0
    corrupt_lines = 0
    corrupt_sample_lines: list[int] = []
    incomplete_tail_line = False
    blank_lines = 0
    limit_reached = False

    cache_hits = 0
    total_raw_bytes = 0
    total_out_bytes = 0
    total_bytes_saved = 0
    total_est_tokens_saved = 0

    oldest_sec: float | None = None
    oldest_ts: str | None = None
    newest_sec: float | None = None
    newest_ts: str | None = None
    entries_with_valid_ts = 0
    entries_without_valid_ts = 0

    by_category: dict[str, dict[str, int]] = defaultdict(
        lambda: {"entries": 0, "raw_bytes": 0, "out_bytes": 0, "bytes_saved": 0, "est_tokens_saved": 0}
    )
    by_command: dict[str, dict[str, int]] = defaultdict(
        lambda: {"entries": 0, "raw_bytes": 0, "out_bytes": 0, "bytes_saved": 0, "est_tokens_saved": 0}
    )

    try:
        with ledger_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line_no, raw_line in enumerate(fh, start=1):
                stripped = raw_line.strip()
                if not stripped:
                    blank_lines += 1
                    continue

                if limit is not None and scanned_lines >= limit:
                    limit_reached = True
                    break

                scanned_lines += 1
                try:
                    obj = json.loads(stripped, parse_constant=_reject_non_finite)
                except (json.JSONDecodeError, ValueError):
                    corrupt_lines += 1
                    if len(corrupt_sample_lines) < 5:
                        corrupt_sample_lines.append(line_no)
                    if not raw_line.endswith(("\n", "\r")):
                        incomplete_tail_line = True
                    continue

                if not isinstance(obj, dict):
                    corrupt_lines += 1
                    if len(corrupt_sample_lines) < 5:
                        corrupt_sample_lines.append(line_no)
                    continue

                total_entries += 1
                raw_u, out_u, saved_u, tok_saved = _extract_metrics(obj)
                total_raw_bytes += raw_u
                total_out_bytes += out_u
                total_bytes_saved += saved_u
                total_est_tokens_saved += tok_saved

                if bool(obj.get("cached", False)):
                    cache_hits += 1

                ts_sec, ts_str = _parse_ts(obj.get("ts") if "ts" in obj else obj.get("timestamp"))
                if ts_sec is not None and ts_str is not None:
                    entries_with_valid_ts += 1
                    if oldest_sec is None or ts_sec < oldest_sec:
                        oldest_sec = ts_sec
                        oldest_ts = ts_str
                    if newest_sec is None or ts_sec > newest_sec:
                        newest_sec = ts_sec
                        newest_ts = ts_str
                else:
                    entries_without_valid_ts += 1

                cat = _extract_category(obj)
                c_bucket = by_category[cat]
                c_bucket["entries"] += 1
                c_bucket["raw_bytes"] += raw_u
                c_bucket["out_bytes"] += out_u
                c_bucket["bytes_saved"] += saved_u
                c_bucket["est_tokens_saved"] += tok_saved

                cmd = _extract_cmd(obj)
                cmd_bucket = by_command[cmd]
                cmd_bucket["entries"] += 1
                cmd_bucket["raw_bytes"] += raw_u
                cmd_bucket["out_bytes"] += out_u
                cmd_bucket["bytes_saved"] += saved_u
                cmd_bucket["est_tokens_saved"] += tok_saved
    except OSError as exc:
        return _empty_report(
            ledger_path,
            exists=True,
            status="unreadable",
            limit=limit,
            error=f"read_error: {exc}",
        )

    if scanned_lines == 0:
        return _empty_report(
            ledger_path,
            exists=True,
            status="empty",
            limit=limit,
            blank_lines=blank_lines,
        )

    savings_pct = (total_bytes_saved / total_raw_bytes * 100.0) if total_raw_bytes > 0 else 0.0
    span_seconds = (
        round(max(0.0, newest_sec - oldest_sec), 3)
        if oldest_sec is not None and newest_sec is not None
        else None
    )

    cat_rows = []
    for cat, vals in sorted(
        by_category.items(),
        key=lambda kv: (kv[1]["est_tokens_saved"], kv[1]["bytes_saved"], kv[1]["entries"], kv[0]),
        reverse=True,
    ):
        cat_pct = (vals["bytes_saved"] / vals["raw_bytes"] * 100.0) if vals["raw_bytes"] > 0 else 0.0
        cat_rows.append(
            {
                "category": cat,
                **vals,
                "savings_percent": round(cat_pct, 1),
            }
        )

    cmd_rows = []
    for cmd, vals in sorted(
        by_command.items(),
        key=lambda kv: (kv[1]["est_tokens_saved"], kv[1]["bytes_saved"], kv[1]["entries"], kv[0]),
        reverse=True,
    )[:top_n]:
        cmd_pct = (vals["bytes_saved"] / vals["raw_bytes"] * 100.0) if vals["raw_bytes"] > 0 else 0.0
        cmd_rows.append(
            {
                "cmd": cmd,
                **vals,
                "savings_percent": round(cmd_pct, 1),
            }
        )

    warnings: list[str] = []
    if corrupt_lines > 0:
        sample = ", ".join(str(n) for n in corrupt_sample_lines)
        msg = f"skipped {corrupt_lines} corrupt/non-JSON line(s) (sample line numbers: {sample})"
        if incomplete_tail_line:
            msg += "; incomplete trailing line detected (possible concurrent write)"
        warnings.append(msg)
    if limit_reached:
        warnings.append(
            f"scan stopped at --limit {limit} non-empty lines; newer entries after the prefix were not scanned"
        )

    status = "partial" if (corrupt_lines > 0 or limit_reached) else "ok"

    return {
        "ledger_path": str(ledger_path),
        "exists": True,
        "status": status,
        "error": None,
        "limit": limit,
        "limit_reached": limit_reached,
        "scanned_lines": scanned_lines,
        "total_entries": total_entries,
        "corrupt_lines": corrupt_lines,
        "corrupt_sample_lines": corrupt_sample_lines,
        "incomplete_tail_line": incomplete_tail_line,
        "blank_lines": blank_lines,
        "cache_hits": cache_hits,
        "total_raw_bytes": total_raw_bytes,
        "total_out_bytes": total_out_bytes,
        "total_bytes_saved": total_bytes_saved,
        "savings_percent": round(savings_pct, 1),
        "total_est_tokens_saved": total_est_tokens_saved,
        "time_range": {
            "oldest_ts": oldest_ts,
            "newest_ts": newest_ts,
            "span_seconds": span_seconds,
            "entries_with_valid_ts": entries_with_valid_ts,
            "entries_without_valid_ts": entries_without_valid_ts,
        },
        "by_category": cat_rows,
        "top_commands": cmd_rows,
        "total_unique_commands": len(by_command),
        "warnings": warnings,
    }


def _format_span(span_seconds: float | None) -> str:
    if span_seconds is None:
        return "n/a"
    secs = int(span_seconds)
    if secs < 60:
        return f"{secs}s"
    mins, rem_s = divmod(secs, 60)
    if mins < 60:
        return f"{mins}m {rem_s}s"
    hours, rem_m = divmod(mins, 60)
    if hours < 24:
        return f"{hours}h {rem_m}m"
    days, rem_h = divmod(hours, 24)
    return f"{days}d {rem_h}h"


def format_ledger_report(report: dict[str, Any]) -> str:
    """Format a ledger report dict as a compact, human-readable text summary."""
    path = report.get("ledger_path", "")
    status = report.get("status", "unknown")

    if status == "missing":
        return f"frostbyte ledger-report: ledger does not exist yet ({path})"
    if status == "unreadable":
        return f"frostbyte ledger-report: unable to read ledger ({path}): {report.get('error') or 'unknown error'}"
    if status == "empty":
        return f"frostbyte ledger-report: ledger is empty (0 entries) ({path})"

    tr = report.get("time_range") or {}
    oldest = tr.get("oldest_ts") or "unavailable"
    newest = tr.get("newest_ts") or "unavailable"
    span_str = _format_span(tr.get("span_seconds"))

    lines = [
        f"AntigravityFrostByte Ledger Report ({status})",
        f"  Path     : {path}",
        f"  Entries  : {report['total_entries']} valid (scanned: {report['scanned_lines']}, "
        f"corrupt skipped: {report['corrupt_lines']}, cache hits: {report['cache_hits']})",
        f"  Bytes    : {report['total_raw_bytes']} -> {report['total_out_bytes']} "
        f"(saved {report['total_bytes_saved']} bytes/chars, {report['savings_percent']}%)",
        f"  Tokens   : ~{report['total_est_tokens_saved']} est. tokens saved",
        f"  Window   : {oldest} .. {newest} (span: {span_str})",
    ]

    if report.get("limit_reached"):
        lines.append(
            f"  Limit    : stopped at --limit {report.get('limit')} non-empty lines (partial prefix)"
        )

    by_cat = report.get("by_category") or []
    if by_cat:
        lines.append("By category:")
        for row in by_cat:
            lines.append(
                f"  {row['category']}: {row['entries']} entries, "
                f"saved {row['bytes_saved']} B ({row['savings_percent']}%), "
                f"~{row['est_tokens_saved']} tok"
            )

    top_cmds = report.get("top_commands") or []
    if top_cmds:
        lines.append(f"Top commands (showing {len(top_cmds)} of {report.get('total_unique_commands', len(top_cmds))}):")
        for row in top_cmds:
            lines.append(
                f"  [{row['entries']}x] saved {row['bytes_saved']} B, ~{row['est_tokens_saved']} tok | {row['cmd']}"
            )

    warnings = report.get("warnings") or []
    if warnings:
        lines.append("Warnings:")
        for w in warnings:
            lines.append(f"  - {w}")

    return "\n".join(lines)
