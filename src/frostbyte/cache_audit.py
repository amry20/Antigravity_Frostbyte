"""Read-only audit of persisted Layer-1 CommandCache state in FrostByte's data directory."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .cache_report import (
    _format_age,
    _format_bytes,
    _utc_iso,
    build_cache_report,
)
from .config import Config

DEFAULT_LIMIT = 20
DEFAULT_STALE_THRESHOLD = 0


def _compute_savings_pct(raw_bytes: int, saved_bytes: int) -> float:
    if raw_bytes <= 0:
        return 0.0
    return round((max(0, saved_bytes) / raw_bytes) * 100.0, 2)


def _summarize_entry_slice(entries: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(entries)
    live = sum(1 for e in entries if not e.get("expired"))
    expired = total - live
    file_b = sum(int(e.get("file_bytes", 0) or 0) for e in entries)
    raw_b = sum(int(e.get("raw_bytes", 0) or 0) for e in entries)
    out_b = sum(int(e.get("out_bytes", 0) or 0) for e in entries)
    saved_b = sum(int(e.get("bytes_saved", 0) or 0) for e in entries)

    oldest_ts: float | None = None
    newest_ts: float | None = None
    oldest_age: float | None = None
    newest_age: float | None = None
    for e in entries:
        ts_val = e.get("ts")
        age_val = e.get("age_seconds")
        if isinstance(ts_val, (int, float)):
            if oldest_ts is None or ts_val < oldest_ts:
                oldest_ts = float(ts_val)
                oldest_age = float(age_val) if isinstance(age_val, (int, float)) else None
            if newest_ts is None or ts_val > newest_ts:
                newest_ts = float(ts_val)
                newest_age = float(age_val) if isinstance(age_val, (int, float)) else None

    return {
        "total_entries": total,
        "live_entries": live,
        "expired_entries": expired,
        "total_file_bytes": file_b,
        "total_raw_bytes": raw_b,
        "total_out_bytes": out_b,
        "total_bytes_saved": saved_b,
        "savings_pct": _compute_savings_pct(raw_b, saved_b),
        "oldest_ts": oldest_ts,
        "oldest_ts_iso": _utc_iso(oldest_ts),
        "oldest_age_seconds": oldest_age,
        "newest_ts": newest_ts,
        "newest_ts_iso": _utc_iso(newest_ts),
        "newest_age_seconds": newest_age,
    }


def build_cache_audit(
    *,
    data_dir: Path | None = None,
    cfg: Config | None = None,
    limit: int = DEFAULT_LIMIT,
    category: str | None = None,
    ttl_seconds: int | None = None,
    stale_threshold: int = DEFAULT_STALE_THRESHOLD,
    now: float | None = None,
) -> dict[str, Any]:
    """Audit persisted Layer-1 CommandCache files without mutating state.

    Exit codes:
      0: healthy (cache missing, empty, or expired_entries <= stale_threshold and no unreadable/corrupt data)
      1: stale entries above threshold (expired_entries > stale_threshold, no unreadable/corrupt data)
      2: unreadable/corrupt cache data or invalid directory state
    """
    if limit <= 0:
        raise ValueError("--limit must be >= 1")
    if ttl_seconds is not None and ttl_seconds < 0:
        raise ValueError("--ttl must be >= 0")
    if stale_threshold < 0:
        raise ValueError("--stale-threshold must be >= 0")

    cat_filter: str | None = None
    if category is not None:
        cat_filter = str(category).strip().lower()
        if not cat_filter:
            raise ValueError("--category must be non-empty")

    base_report = build_cache_report(
        data_dir=data_dir,
        cfg=cfg,
        top=1,
        show_all=True,
        ttl_seconds=ttl_seconds,
        now=now,
    )

    summary = dict(base_report["summary"])
    summary["savings_pct"] = _compute_savings_pct(
        int(summary.get("total_raw_bytes", 0) or 0),
        int(summary.get("total_bytes_saved", 0) or 0),
    )

    all_entries: list[dict[str, Any]] = list(base_report.get("entries") or [])
    all_categories: list[dict[str, Any]] = list(base_report.get("by_category") or [])
    all_corrupt: list[dict[str, Any]] = list(base_report.get("corrupt_entries") or [])
    all_partial: list[dict[str, Any]] = list(base_report.get("partial_entries") or [])
    warnings: list[str] = list(base_report.get("warnings") or [])

    if cat_filter is not None:
        matched_entries = [
            e for e in all_entries if str(e.get("category") or "uncategorized").lower() == cat_filter
        ]
        matched_categories = [
            c for c in all_categories if str(c.get("category") or "").lower() == cat_filter
        ]
        filtered_summary: dict[str, Any] | None = _summarize_entry_slice(matched_entries)
    else:
        matched_entries = all_entries
        matched_categories = all_categories
        filtered_summary = None

    cache_dir_exists = bool(base_report.get("cache_dir_exists"))
    cache_dir_is_dir = bool(base_report.get("cache_dir_is_dir"))
    corrupt_count = int(summary.get("corrupt_entries", 0) or 0)
    unreadable_count = int(summary.get("unreadable_entries", 0) or 0)
    expired_count = int(summary.get("expired_entries", 0) or 0)

    has_unreadable = (
        (cache_dir_exists and not cache_dir_is_dir)
        or corrupt_count > 0
        or unreadable_count > 0
        or len(warnings) > 0
    )
    has_stale = expired_count > int(stale_threshold)

    if has_unreadable:
        exit_code = 2
        status = "unreadable"
    elif has_stale:
        exit_code = 1
        status = "stale"
    else:
        exit_code = 0
        status = "healthy"

    return {
        "schema_version": 1,
        "generated_at": base_report.get("generated_at"),
        "data_dir": base_report.get("data_dir"),
        "cache_dir": base_report.get("cache_dir"),
        "cache_dir_exists": cache_dir_exists,
        "cache_dir_is_dir": cache_dir_is_dir,
        "ttl_seconds": base_report.get("ttl_seconds"),
        "ttl_enabled": base_report.get("ttl_enabled"),
        "stale_threshold": int(stale_threshold),
        "limit": int(limit),
        "category_filter": cat_filter,
        "status": status,
        "exit_code": exit_code,
        "summary": summary,
        "filtered_summary": filtered_summary,
        "category_data_available": bool(base_report.get("category_data_available")),
        "total_categories": len(matched_categories),
        "by_category": matched_categories[:limit],
        "total_matching_entries": len(matched_entries),
        "entries": matched_entries[:limit],
        "corrupt_entries": all_corrupt[:limit],
        "partial_entries": all_partial[:limit],
        "warnings": warnings,
    }


def format_cache_audit(report: dict[str, Any]) -> str:
    """Format Layer-1 CommandCache audit into concise human-readable text."""
    summary = report.get("summary") or {}
    ttl_sec = int(report.get("ttl_seconds", 0) or 0)
    ttl_label = f"{ttl_sec}s" if report.get("ttl_enabled") else "disabled(0)"
    stale_thresh = int(report.get("stale_threshold", 0) or 0)
    status = str(report.get("status") or "unknown")

    lines: list[str] = [
        f"FrostByte Layer-1 Cache Audit ({report.get('cache_dir', '')}) [status={status}]",
        (
            f"TTL: {ttl_label} | "
            f"Entries: total={summary.get('total_entries', 0)}, "
            f"live={summary.get('live_entries', 0)}, "
            f"expired={summary.get('expired_entries', 0)} (threshold={stale_thresh}) | "
            f"Disk size: {_format_bytes(int(summary.get('total_file_bytes', 0) or 0))} "
            f"({summary.get('total_file_bytes', 0)} B)"
        ),
    ]

    corrupt_count = int(summary.get("corrupt_entries", 0) or 0)
    partial_count = int(summary.get("partial_entries", 0) or 0)
    unreadable_count = int(summary.get("unreadable_entries", 0) or 0)
    if corrupt_count or partial_count or unreadable_count:
        lines.append(
            f"Issues: corrupt={corrupt_count}, partial_tmp={partial_count}, unreadable={unreadable_count}"
        )

    for w in report.get("warnings") or []:
        lines.append(f"Warning: {w}")

    if not report.get("cache_dir_exists"):
        lines.append("No cache directory found yet (0 entries).")
        return "\n".join(lines)

    if not report.get("cache_dir_is_dir"):
        return "\n".join(lines)

    total_entries = int(summary.get("total_entries", 0) or 0)
    if total_entries == 0 and corrupt_count == 0 and partial_count == 0:
        lines.append("Cache is empty (0 entries).")
        return "\n".join(lines)

    if total_entries > 0:
        oldest_age = _format_age(summary.get("oldest_age_seconds"))
        newest_age = _format_age(summary.get("newest_age_seconds"))
        oldest_iso = summary.get("oldest_ts_iso") or "unknown"
        newest_iso = summary.get("newest_ts_iso") or "unknown"
        lines.append(
            f"Time range: oldest={oldest_age} ({oldest_iso}) | newest={newest_age} ({newest_iso})"
        )
        raw_b = int(summary.get("total_raw_bytes", 0) or 0)
        out_b = int(summary.get("total_out_bytes", 0) or 0)
        saved_b = int(summary.get("total_bytes_saved", 0) or 0)
        pct = summary.get("savings_pct", 0.0)
        lines.append(
            f"Bytes: in={raw_b} B, out={out_b} B, saved={saved_b} B ({pct}%)"
        )

    cat_filter = report.get("category_filter")
    filtered = report.get("filtered_summary")
    if cat_filter is not None and isinstance(filtered, dict):
        lines.append(
            f"Filter category={cat_filter}: "
            f"entries={filtered.get('total_entries', 0)} "
            f"(live={filtered.get('live_entries', 0)}, expired={filtered.get('expired_entries', 0)}) | "
            f"in={filtered.get('total_raw_bytes', 0)} B, out={filtered.get('total_out_bytes', 0)} B, "
            f"saved={filtered.get('total_bytes_saved', 0)} B ({filtered.get('savings_pct', 0.0)}%)"
        )

    by_category = report.get("by_category") or []
    if report.get("category_data_available") and by_category:
        lines.append("By category:")
        for cat in by_category:
            c_raw = int(cat.get("raw_bytes", 0) or 0)
            c_out = int(cat.get("out_bytes", 0) or 0)
            c_saved = int(cat.get("bytes_saved", 0) or 0)
            lines.append(
                f"- {cat.get('category')}: entries={cat.get('entries', 0)} "
                f"(live={cat.get('live_entries', 0)}, expired={cat.get('expired_entries', 0)}) | "
                f"in={c_raw} B, out={c_out} B, saved={c_saved} B"
            )
        total_cats = int(report.get("total_categories", len(by_category)) or 0)
        if total_cats > len(by_category):
            lines.append(
                f"... showing {len(by_category)} of {total_cats} categories (use --limit to view more)"
            )
    elif cat_filter is not None:
        lines.append(f"By category: no entries matching '{cat_filter}'")
    elif total_entries > 0:
        lines.append("By category: unavailable (no 'cmd' metadata in cached entries)")

    for c in report.get("corrupt_entries") or []:
        lines.append(
            f"- [CORRUPT] {c.get('file_name')}: size={c.get('file_bytes', 0)} B | {c.get('error')}"
        )

    for p in report.get("partial_entries") or []:
        lines.append(
            f"- [PARTIAL] {p.get('file_name')}: size={p.get('size_bytes', 0)} B | {p.get('error')}"
        )

    return "\n".join(lines)
