"""Read-only report of persisted Layer-1 CommandCache state in FrostByte's data directory."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import shlex
import time
from typing import Any

from .config import Config, default_data_dir

DEFAULT_TOP = 10

_GIT_RE = re.compile(r"^\s*git(?:\s|$)", re.IGNORECASE)
_SEARCH_RE = re.compile(r"^\s*(?:rg|grep|findstr|Select-String)(?:\s|$)", re.IGNORECASE)
_FS_RE = re.compile(r"^\s*(?:ls|dir|pwd|Get-ChildItem|gci|Get-Location)(?:\s|$)", re.IGNORECASE)
_READ_RE = re.compile(r"^\s*(?:cat|head|tail|Get-Content)(?:\s|$)", re.IGNORECASE)
_LOOKUP_RE = re.compile(r"^\s*(?:which|where(?:\.exe)?)(?:\s|$)", re.IGNORECASE)
_VERSION_RE = re.compile(
    r"^\s*(?:python|python3|node|uv|rtk|frostbyte|git|rustc|cargo|go)\s+--version(?:\s|$)",
    re.IGNORECASE,
)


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


def _format_bytes(num_bytes: int) -> str:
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


def _safe_nonneg_int(raw: Any, default: int = 0) -> int:
    if raw is None or isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        return max(0, raw)
    if isinstance(raw, float):
        return max(0, int(raw)) if math.isfinite(raw) else default
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return default
        try:
            val = float(s)
            return max(0, int(val)) if math.isfinite(val) else default
        except ValueError:
            return default
    return default


def _parse_valid_ts(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool) or raw == "":
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    return val


def _is_partial_temp_file(name: str) -> bool:
    return ".tmp." in name or name.endswith(".tmp")


def _categorize_command(cmd: str | None) -> str | None:
    if cmd is None:
        return None
    stripped = str(cmd).strip()
    if not stripped:
        return None
    if _VERSION_RE.match(stripped):
        return "version"
    if _GIT_RE.match(stripped):
        return "git"
    if _SEARCH_RE.match(stripped):
        return "search"
    if _FS_RE.match(stripped):
        return "filesystem"
    if _READ_RE.match(stripped):
        return "read"
    if _LOOKUP_RE.match(stripped):
        return "lookup"
    try:
        tokens = shlex.split(stripped, posix=False)
    except ValueError:
        tokens = stripped.split()
    if tokens:
        head = Path(tokens[0].strip("\"'")).name.lower()
        if head in {"git", "git.exe"}:
            return "git"
    return "other"


def _compact_cmd(raw_cmd: Any, max_chars: int = 80) -> str:
    text = " ".join(str(raw_cmd or "").split())
    if not text:
        return "(unknown)"
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip() + "..."


def _read_cache_json_safe(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
    except FileNotFoundError:
        return None, "vanished_during_scan"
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


def build_cache_report(
    *,
    data_dir: Path | None = None,
    cfg: Config | None = None,
    top: int = DEFAULT_TOP,
    show_all: bool = False,
    ttl_seconds: int | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Inspect persisted Layer-1 CommandCache files without mutating state."""
    if top <= 0:
        raise ValueError("--top must be >= 1")
    if ttl_seconds is not None and ttl_seconds < 0:
        raise ValueError("--ttl must be >= 0")

    base_data_dir = (
        Path(data_dir).expanduser()
        if data_dir is not None
        else (cfg.data_dir if cfg is not None else default_data_dir())
    )
    cache_dir = base_data_dir / "cache"

    if ttl_seconds is not None:
        effective_ttl = int(ttl_seconds)
    elif cfg is not None:
        effective_ttl = max(0, int(cfg.cache_ttl_seconds))
    else:
        effective_ttl = max(0, int(Config.from_env().cache_ttl_seconds))

    now_ts = time.time() if now is None else float(now)
    cache_dir_exists = cache_dir.exists()
    cache_dir_is_dir = cache_dir.is_dir() if cache_dir_exists else False

    warnings: list[str] = []
    valid_entries: list[dict[str, Any]] = []
    corrupt_entries: list[dict[str, Any]] = []
    partial_entries: list[dict[str, Any]] = []
    unreadable_count = 0

    total_file_bytes = 0
    total_raw_bytes = 0
    total_out_bytes = 0
    total_bytes_saved = 0
    live_count = 0
    expired_count = 0
    category_hits = 0

    oldest_ts: float | None = None
    newest_ts: float | None = None

    cat_buckets: dict[str, dict[str, int]] = defaultdict(
        lambda: {
            "entries": 0,
            "live_entries": 0,
            "expired_entries": 0,
            "file_bytes": 0,
            "raw_bytes": 0,
            "out_bytes": 0,
            "bytes_saved": 0,
        }
    )

    if cache_dir_exists and not cache_dir_is_dir:
        warnings.append(f"cache path exists but is not a directory: {cache_dir}")
    elif cache_dir_is_dir:
        try:
            items = sorted(cache_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            warnings.append(f"failed to list cache directory: {exc}")
            items = []

        for p in items:
            try:
                if p.is_dir():
                    continue
            except OSError:
                continue

            name = p.name
            if _is_partial_temp_file(name):
                try:
                    st = p.stat()
                    size_b = max(0, int(st.st_size))
                    mtime_val: float | None = float(st.st_mtime)
                except FileNotFoundError:
                    # Concurrent writer completed tmp -> json rename; skip cleanly.
                    continue
                except OSError:
                    size_b = 0
                    mtime_val = None
                partial_entries.append(
                    {
                        "file_name": name,
                        "size_bytes": size_b,
                        "mtime": mtime_val,
                        "mtime_iso": _utc_iso(mtime_val),
                        "error": "partial_tmp: concurrent or interrupted cache write",
                    }
                )
                continue

            if not name.endswith(".json") or name == "post_invocation_state.json":
                continue

            try:
                st = p.stat()
                file_bytes = max(0, int(st.st_size))
            except FileNotFoundError:
                continue
            except OSError as exc:
                unreadable_count += 1
                corrupt_entries.append(
                    {
                        "key": p.stem,
                        "file_name": name,
                        "file_bytes": 0,
                        "error": f"stat_error: {exc}",
                    }
                )
                continue

            parsed, err = _read_cache_json_safe(p)
            if parsed is None:
                if err == "vanished_during_scan":
                    continue
                if err and err.startswith("read_error:"):
                    unreadable_count += 1
                corrupt_entries.append(
                    {
                        "key": p.stem,
                        "file_name": name,
                        "file_bytes": file_bytes,
                        "error": err or "unreadable",
                    }
                )
                continue

            ts_val = _parse_valid_ts(parsed.get("ts"))
            if ts_val is None:
                corrupt_entries.append(
                    {
                        "key": p.stem,
                        "file_name": name,
                        "file_bytes": file_bytes,
                        "error": "invalid_schema: missing or invalid 'ts' timestamp",
                    }
                )
                continue

            age_sec = max(0.0, now_ts - ts_val)
            is_expired = effective_ttl <= 0 or (now_ts - ts_val) > effective_ttl

            raw_cmd = parsed.get("cmd")
            cmd_str = str(raw_cmd) if isinstance(raw_cmd, str) and raw_cmd.strip() else None
            category = _categorize_command(cmd_str)
            if category is not None:
                category_hits += 1

            raw_bytes = _safe_nonneg_int(parsed.get("raw_bytes"), 0)
            out_bytes = _safe_nonneg_int(parsed.get("out_bytes"), 0)
            bytes_saved = max(0, raw_bytes - out_bytes)
            strategy = str(parsed.get("strategy") or "unknown")

            total_file_bytes += file_bytes
            total_raw_bytes += raw_bytes
            total_out_bytes += out_bytes
            total_bytes_saved += bytes_saved
            if is_expired:
                expired_count += 1
            else:
                live_count += 1

            if oldest_ts is None or ts_val < oldest_ts:
                oldest_ts = ts_val
            if newest_ts is None or ts_val > newest_ts:
                newest_ts = ts_val

            cat_key = category or "uncategorized"
            bucket = cat_buckets[cat_key]
            bucket["entries"] += 1
            if is_expired:
                bucket["expired_entries"] += 1
            else:
                bucket["live_entries"] += 1
            bucket["file_bytes"] += file_bytes
            bucket["raw_bytes"] += raw_bytes
            bucket["out_bytes"] += out_bytes
            bucket["bytes_saved"] += bytes_saved

            valid_entries.append(
                {
                    "key": p.stem,
                    "file_name": name,
                    "cmd": _compact_cmd(cmd_str) if cmd_str is not None else None,
                    "category": category,
                    "strategy": strategy,
                    "ts": ts_val,
                    "ts_iso": _utc_iso(ts_val),
                    "age_seconds": round(age_sec, 3),
                    "expired": is_expired,
                    "file_bytes": file_bytes,
                    "raw_bytes": raw_bytes,
                    "out_bytes": out_bytes,
                    "bytes_saved": bytes_saved,
                }
            )

    valid_entries.sort(key=lambda e: (-float(e["ts"]), str(e["key"])))

    category_data_available = category_hits > 0
    by_category_all: list[dict[str, Any]] = []
    if category_data_available:
        for cat_name, stats in sorted(
            cat_buckets.items(),
            key=lambda kv: (-kv[1]["entries"], -kv[1]["file_bytes"], kv[0]),
        ):
            by_category_all.append(
                {
                    "category": cat_name,
                    "entries": stats["entries"],
                    "live_entries": stats["live_entries"],
                    "expired_entries": stats["expired_entries"],
                    "file_bytes": stats["file_bytes"],
                    "raw_bytes": stats["raw_bytes"],
                    "out_bytes": stats["out_bytes"],
                    "bytes_saved": stats["bytes_saved"],
                }
            )

    oldest_age = round(max(0.0, now_ts - oldest_ts), 3) if oldest_ts is not None else None
    newest_age = round(max(0.0, now_ts - newest_ts), 3) if newest_ts is not None else None

    has_issues = (
        (cache_dir_exists and not cache_dir_is_dir)
        or len(corrupt_entries) > 0
        or len(partial_entries) > 0
        or unreadable_count > 0
        or len(warnings) > 0
    )
    exit_code = 1 if has_issues else 0

    slice_limit = None if show_all else int(top)
    returned_categories = by_category_all if slice_limit is None else by_category_all[:slice_limit]
    returned_entries = valid_entries if slice_limit is None else valid_entries[:slice_limit]
    returned_corrupt = corrupt_entries if slice_limit is None else corrupt_entries[:slice_limit]
    returned_partial = partial_entries if slice_limit is None else partial_entries[:slice_limit]

    return {
        "schema_version": 1,
        "generated_at": _utc_iso(now_ts),
        "data_dir": str(base_data_dir),
        "cache_dir": str(cache_dir),
        "cache_dir_exists": cache_dir_exists,
        "cache_dir_is_dir": cache_dir_is_dir,
        "ttl_seconds": effective_ttl,
        "ttl_enabled": effective_ttl > 0,
        "summary": {
            "total_entries": len(valid_entries),
            "live_entries": live_count,
            "expired_entries": expired_count,
            "corrupt_entries": len(corrupt_entries),
            "partial_entries": len(partial_entries),
            "unreadable_entries": unreadable_count,
            "total_file_bytes": total_file_bytes,
            "total_raw_bytes": total_raw_bytes,
            "total_out_bytes": total_out_bytes,
            "total_bytes_saved": total_bytes_saved,
            "oldest_ts": oldest_ts,
            "oldest_ts_iso": _utc_iso(oldest_ts),
            "oldest_age_seconds": oldest_age,
            "newest_ts": newest_ts,
            "newest_ts_iso": _utc_iso(newest_ts),
            "newest_age_seconds": newest_age,
        },
        "category_data_available": category_data_available,
        "top": slice_limit,
        "show_all": bool(show_all),
        "total_categories": len(by_category_all),
        "by_category": returned_categories,
        "entries": returned_entries,
        "corrupt_entries": returned_corrupt,
        "partial_entries": returned_partial,
        "warnings": warnings,
        "exit_code": exit_code,
    }


def format_cache_report(report: dict[str, Any]) -> str:
    """Format Layer-1 CommandCache report into concise human-readable text."""
    summary = report.get("summary") or {}
    ttl_sec = int(report.get("ttl_seconds", 0) or 0)
    ttl_label = f"{ttl_sec}s" if report.get("ttl_enabled") else "disabled(0)"

    lines: list[str] = [
        f"FrostByte Layer-1 Cache Report ({report.get('cache_dir', '')})",
        (
            f"TTL: {ttl_label} | "
            f"Entries: total={summary.get('total_entries', 0)}, "
            f"live={summary.get('live_entries', 0)}, "
            f"expired={summary.get('expired_entries', 0)} | "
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
            f"Age range: oldest={oldest_age} ({oldest_iso}) | newest={newest_age} ({newest_iso})"
        )
        raw_b = int(summary.get("total_raw_bytes", 0) or 0)
        out_b = int(summary.get("total_out_bytes", 0) or 0)
        saved_b = int(summary.get("total_bytes_saved", 0) or 0)
        lines.append(
            f"Payload bytes: raw={raw_b} B, out={out_b} B, saved={saved_b} B"
        )

    by_category = report.get("by_category") or []
    if report.get("category_data_available") and by_category:
        lines.append("By category:")
        for cat in by_category:
            lines.append(
                f"- {cat.get('category')}: entries={cat.get('entries', 0)} "
                f"(live={cat.get('live_entries', 0)}, expired={cat.get('expired_entries', 0)}) | "
                f"disk={cat.get('file_bytes', 0)} B | saved={cat.get('bytes_saved', 0)} B"
            )
        total_cats = int(report.get("total_categories", len(by_category)) or 0)
        if total_cats > len(by_category):
            lines.append(
                f"... showing {len(by_category)} of {total_cats} categories (use --top or --all to view more)"
            )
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
