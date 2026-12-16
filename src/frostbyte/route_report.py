"""Read-only Web Relay auto-routing decision summary report for FrostByte."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
from typing import Any

from .state_store import resolve_data_dir
from .web_relay_client import normalize_mode_display
from .web_relay_store import TASK_ID_RE

AUTO_ROUTE_FILE = "auto_route.jsonl"
SESSION_STATE_FILE = "session_state.json"


def _resolve_relay_dir_readonly(base_dir: Path | str | None = None) -> Path:
    """Resolve the Web Relay directory without creating any directories."""
    if base_dir is not None:
        return Path(base_dir).expanduser().resolve()
    override = (os.environ.get("FROSTBYTE_WEB_RELAY_DIR") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return (resolve_data_dir() / "web_relay").resolve()


def _safe_iso_epoch(raw: Any) -> tuple[float | None, str | None]:
    text = str(raw or "").strip()
    if not text:
        return None, None
    try:
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt_utc = dt.astimezone(timezone.utc)
        return dt_utc.timestamp(), dt_utc.isoformat(timespec="seconds").replace("+00:00", "Z")
    except ValueError:
        return None, text


def _safe_nonneg_float(raw: Any) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val < 0:
        return None
    return val


def _read_session_config_readonly(path: Path, issues: list[str]) -> dict[str, Any]:
    if not path.is_file():
        return {"present": False}
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError) as exc:
        issues.append(f"{SESSION_STATE_FILE}: {exc}")
        return {"present": True, "error": str(exc)}
    if not isinstance(data, dict):
        issues.append(f"{SESSION_STATE_FILE}: expected JSON object")
        return {"present": True, "error": "invalid_schema"}
    return {
        "present": True,
        "auto_route": data.get("auto_route"),
        "auto_route_policy": data.get("auto_route_policy"),
        "auto_route_model": data.get("auto_route_model"),
        "max_web_model": data.get("max_web_model"),
        "max_web_effort": data.get("max_web_effort"),
    }


def _select_entry_model(obj: dict[str, Any]) -> str:
    """Return normalized selected model without mixing router_model."""
    route = str(obj.get("route") or "").strip().lower()
    web_model = str(obj.get("web_model") or "").strip()
    model = str(obj.get("model") or "").strip()
    if route in ("web_relay", "hybrid_pack"):
        raw = web_model or model
    else:
        raw = model or web_model
    if not raw:
        return "(none)"
    return normalize_mode_display(raw, fallback=raw) or "(none)"


def _counter_breakdown(counter: Counter[str], total: int, key_name: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for name, count in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0])):
        pct = round((count / total) * 100.0, 1) if total > 0 else 0.0
        items.append({key_name: name, "count": count, "pct": pct})
    return items


def build_route_report(
    base_dir: Path | str | None = None,
    *,
    limit: int = 15,
) -> dict[str, Any]:
    """Build a read-only summary of Web Relay auto-routing decisions."""
    relay_dir = _resolve_relay_dir_readonly(base_dir)
    log_path = relay_dir / AUTO_ROUTE_FILE
    state_path = relay_dir / SESSION_STATE_FILE
    issues: list[str] = []

    if not relay_dir.exists():
        return {
            "relay_dir": str(relay_dir),
            "relay_dir_exists": False,
            "log_path": str(log_path),
            "log_present": False,
            "status": "missing",
            "session_config": {"present": False},
            "summary": {
                "total_entries": 0,
                "corrupt_lines": 0,
                "unique_conversations": 0,
                "injected_count": 0,
                "helper_error_count": 0,
                "first_ts": None,
                "last_ts": None,
            },
            "routes": [],
            "selected_models": [],
            "outcomes": [],
            "router_sources": [],
            "router_models": [],
            "router_latency_ms": {"count": 0, "avg_ms": None, "p95_ms": None, "max_ms": None},
            "helper_errors": [],
            "deduplication": {
                "valid_task_id_entries": 0,
                "unique_task_ids": 0,
                "duplicate_task_id_hits": 0,
                "explicit_dedup_hits": 0,
                "total_dedup_hits": 0,
                "placeholder_task_ids": {},
                "duplicate_task_ids": [],
            },
            "recent_entries": [],
            "issues": [],
        }

    session_config = _read_session_config_readonly(state_path, issues)

    if not log_path.is_file():
        return {
            "relay_dir": str(relay_dir),
            "relay_dir_exists": True,
            "log_path": str(log_path),
            "log_present": False,
            "status": "no_logs",
            "session_config": session_config,
            "summary": {
                "total_entries": 0,
                "corrupt_lines": 0,
                "unique_conversations": 0,
                "injected_count": 0,
                "helper_error_count": 0,
                "first_ts": None,
                "last_ts": None,
            },
            "routes": [],
            "selected_models": [],
            "outcomes": [],
            "router_sources": [],
            "router_models": [],
            "router_latency_ms": {"count": 0, "avg_ms": None, "p95_ms": None, "max_ms": None},
            "helper_errors": [],
            "deduplication": {
                "valid_task_id_entries": 0,
                "unique_task_ids": 0,
                "duplicate_task_id_hits": 0,
                "explicit_dedup_hits": 0,
                "total_dedup_hits": 0,
                "placeholder_task_ids": {},
                "duplicate_task_ids": [],
            },
            "recent_entries": [],
            "issues": issues,
        }

    route_counts: Counter[str] = Counter()
    model_counts: Counter[str] = Counter()
    outcome_counts: Counter[str] = Counter()
    source_counts: Counter[str] = Counter()
    router_model_counts: Counter[str] = Counter()
    helper_error_counts: Counter[str] = Counter()
    valid_task_id_counts: Counter[str] = Counter()
    placeholder_task_ids: Counter[str] = Counter()
    conversations: set[str] = set()
    latencies: list[float] = []
    valid_entries: list[dict[str, Any]] = []

    corrupt_lines = 0
    injected_count = 0
    explicit_dedup_hits = 0
    dedup_union_hits = 0
    seen_task_ids: set[str] = set()
    first_ts_val: float | None = None
    first_ts_iso: str | None = None
    last_ts_val: float | None = None
    last_ts_iso: str | None = None

    try:
        with log_path.open("r", encoding="utf-8-sig", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    corrupt_lines += 1
                    continue
                if not isinstance(obj, dict):
                    corrupt_lines += 1
                    continue

                valid_entries.append(obj)
                route = str(obj.get("route") or "").strip() or "(unknown)"
                route_counts[route] += 1

                selected_model = _select_entry_model(obj)
                model_counts[selected_model] += 1

                outcome = str(obj.get("outcome") or "").strip() or "(none)"
                outcome_counts[outcome] += 1

                r_src = str(obj.get("router_source") or "").strip() or "(none)"
                source_counts[r_src] += 1

                r_mdl = str(obj.get("router_model") or "").strip()
                if r_mdl:
                    router_model_counts[r_mdl] += 1

                h_err = str(obj.get("helper_error") or "").strip()
                if h_err:
                    helper_error_counts[h_err] += 1

                if bool(obj.get("injected")):
                    injected_count += 1

                cid = str(obj.get("conversation_id") or "").strip()
                if cid:
                    conversations.add(cid)

                ms_val = _safe_nonneg_float(obj.get("router_ms"))
                if ms_val is not None:
                    latencies.append(ms_val)

                ts_val, ts_iso = _safe_iso_epoch(obj.get("ts"))
                if ts_val is not None:
                    if first_ts_val is None or ts_val < first_ts_val:
                        first_ts_val = ts_val
                        first_ts_iso = ts_iso
                    if last_ts_val is None or ts_val > last_ts_val:
                        last_ts_val = ts_val
                        last_ts_iso = ts_iso
                elif ts_iso:
                    if first_ts_iso is None:
                        first_ts_iso = ts_iso
                    last_ts_iso = ts_iso

                tid = str(obj.get("task_id") or "").strip()
                reason_lower = str(obj.get("reason") or "").strip().lower()
                is_explicit_dedup = (
                    obj.get("deduplicated") is True
                    or outcome.lower() == "deduplicated"
                    or "dedup" in reason_lower
                )
                if is_explicit_dedup:
                    explicit_dedup_hits += 1

                is_dup_tid = False
                if tid:
                    if TASK_ID_RE.match(tid):
                        valid_task_id_counts[tid] += 1
                        if tid in seen_task_ids:
                            is_dup_tid = True
                        else:
                            seen_task_ids.add(tid)
                    else:
                        placeholder_task_ids[tid] += 1

                if is_dup_tid or is_explicit_dedup:
                    dedup_union_hits += 1
    except OSError as exc:
        issues.append(f"{AUTO_ROUTE_FILE}: read_error: {exc}")
        return {
            "relay_dir": str(relay_dir),
            "relay_dir_exists": True,
            "log_path": str(log_path),
            "log_present": True,
            "status": "unreadable",
            "session_config": session_config,
            "summary": {
                "total_entries": 0,
                "corrupt_lines": 0,
                "unique_conversations": 0,
                "injected_count": 0,
                "helper_error_count": 0,
                "first_ts": None,
                "last_ts": None,
            },
            "routes": [],
            "selected_models": [],
            "outcomes": [],
            "router_sources": [],
            "router_models": [],
            "router_latency_ms": {"count": 0, "avg_ms": None, "p95_ms": None, "max_ms": None},
            "helper_errors": [],
            "deduplication": {
                "valid_task_id_entries": 0,
                "unique_task_ids": 0,
                "duplicate_task_id_hits": 0,
                "explicit_dedup_hits": 0,
                "total_dedup_hits": 0,
                "placeholder_task_ids": {},
                "duplicate_task_ids": [],
            },
            "recent_entries": [],
            "issues": issues,
        }

    if corrupt_lines > 0:
        issues.append(f"{AUTO_ROUTE_FILE}: {corrupt_lines} corrupt or non-object line(s) skipped")

    total = len(valid_entries)
    if total == 0 and corrupt_lines > 0:
        status = "corrupt"
    elif total == 0:
        status = "empty"
    else:
        status = "ok"

    if latencies:
        lat_sorted = sorted(latencies)
        p95_idx = min(len(lat_sorted) - 1, max(0, math.ceil(0.95 * len(lat_sorted)) - 1))
        latency_summary = {
            "count": len(lat_sorted),
            "avg_ms": round(sum(lat_sorted) / len(lat_sorted), 1),
            "p95_ms": round(lat_sorted[p95_idx], 1),
            "max_ms": round(lat_sorted[-1], 1),
        }
    else:
        latency_summary = {"count": 0, "avg_ms": None, "p95_ms": None, "max_ms": None}

    valid_tid_total = sum(valid_task_id_counts.values())
    unique_tids = len(valid_task_id_counts)
    dup_tid_hits = valid_tid_total - unique_tids
    dup_tids_list = [
        {"task_id": tid, "count": cnt}
        for tid, cnt in sorted(valid_task_id_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        if cnt > 1
    ]

    recent_slice = valid_entries[-limit:] if limit > 0 else []
    recent_entries: list[dict[str, Any]] = []
    for obj in reversed(recent_slice):
        recent_entries.append(
            {
                "ts": str(obj.get("ts") or ""),
                "route": str(obj.get("route") or ""),
                "model": _select_entry_model(obj),
                "outcome": str(obj.get("outcome") or ""),
                "reason": str(obj.get("reason") or ""),
                "task_id": str(obj.get("task_id") or ""),
                "conversation_id": str(obj.get("conversation_id") or ""),
                "injected": bool(obj.get("injected")),
                "router_source": str(obj.get("router_source") or ""),
                "router_ms": _safe_nonneg_float(obj.get("router_ms")),
            }
        )

    return {
        "relay_dir": str(relay_dir),
        "relay_dir_exists": True,
        "log_path": str(log_path),
        "log_present": True,
        "status": status,
        "session_config": session_config,
        "summary": {
            "total_entries": total,
            "corrupt_lines": corrupt_lines,
            "unique_conversations": len(conversations),
            "injected_count": injected_count,
            "helper_error_count": sum(helper_error_counts.values()),
            "first_ts": first_ts_iso,
            "last_ts": last_ts_iso,
        },
        "routes": _counter_breakdown(route_counts, total, "route"),
        "selected_models": _counter_breakdown(model_counts, total, "model"),
        "outcomes": _counter_breakdown(outcome_counts, total, "outcome"),
        "router_sources": _counter_breakdown(source_counts, total, "source"),
        "router_models": _counter_breakdown(router_model_counts, total, "router_model"),
        "router_latency_ms": latency_summary,
        "helper_errors": _counter_breakdown(helper_error_counts, total, "error"),
        "deduplication": {
            "valid_task_id_entries": valid_tid_total,
            "unique_task_ids": unique_tids,
            "duplicate_task_id_hits": dup_tid_hits,
            "explicit_dedup_hits": explicit_dedup_hits,
            "total_dedup_hits": dedup_union_hits,
            "placeholder_task_ids": dict(sorted(placeholder_task_ids.items())),
            "duplicate_task_ids": dup_tids_list,
        },
        "recent_entries": recent_entries,
        "issues": issues,
    }


def format_route_report(report: dict[str, Any]) -> str:
    """Format a route report dict into a human-readable CLI summary."""
    status = str(report.get("status") or "unknown")
    relay_dir = str(report.get("relay_dir") or "")
    lines = [
        f"FrostByte Auto-Route Report [{status}]",
        f"Relay Dir: {relay_dir}",
    ]

    if status == "missing":
        lines.append("Status: Web Relay directory does not exist yet (no auto-routing logs).")
        return "\n".join(lines)

    if status == "no_logs":
        lines.append(f"Status: No {AUTO_ROUTE_FILE} found yet.")
        return "\n".join(lines)

    sc = report.get("session_config") or {}
    if sc.get("present") and not sc.get("error"):
        lines.append(
            "Session Config: "
            f"auto_route={sc.get('auto_route')}, "
            f"policy={sc.get('auto_route_policy')}, "
            f"model={sc.get('auto_route_model')}, "
            f"max_web={sc.get('max_web_model')}/{sc.get('max_web_effort')}"
        )

    s = report.get("summary") or {}
    total = int(s.get("total_entries") or 0)
    lines.append(
        "Summary: "
        f"entries={total}, "
        f"conversations={int(s.get('unique_conversations') or 0)}, "
        f"injected={int(s.get('injected_count') or 0)}, "
        f"helper_errors={int(s.get('helper_error_count') or 0)}, "
        f"corrupt_lines={int(s.get('corrupt_lines') or 0)}"
    )
    if s.get("first_ts") or s.get("last_ts"):
        lines.append(f"Window: {s.get('first_ts') or '?'} -> {s.get('last_ts') or '?'}")

    def _fmt_dist(title: str, items: list[dict[str, Any]], key: str) -> None:
        if not items:
            return
        lines.append(f"{title}:")
        for it in items:
            lines.append(f"  - {it[key]}: {it['count']} ({it['pct']}%)")

    _fmt_dist("Routes", report.get("routes") or [], "route")
    _fmt_dist("Selected Models", report.get("selected_models") or [], "model")
    _fmt_dist("Outcomes", report.get("outcomes") or [], "outcome")
    _fmt_dist("Router Sources", report.get("router_sources") or [], "source")

    lat = report.get("router_latency_ms") or {}
    if int(lat.get("count") or 0) > 0:
        lines.append(
            f"Router Latency: n={lat['count']}, avg={lat['avg_ms']}ms, "
            f"p95={lat['p95_ms']}ms, max={lat['max_ms']}ms"
        )

    dedup = report.get("deduplication") or {}
    lines.append(
        "Dispatch Deduplication: "
        f"total_dedup_hits={int(dedup.get('total_dedup_hits') or 0)} "
        f"(duplicate_task_id_hits={int(dedup.get('duplicate_task_id_hits') or 0)}, "
        f"explicit_dedup_hits={int(dedup.get('explicit_dedup_hits') or 0)}, "
        f"valid_task_ids={int(dedup.get('unique_task_ids') or 0)}/{int(dedup.get('valid_task_id_entries') or 0)})"
    )
    if dedup.get("duplicate_task_ids"):
        top_dups = ", ".join(f"{d['task_id']}x{d['count']}" for d in dedup["duplicate_task_ids"][:5])
        lines.append(f"  Repeated Task IDs: {top_dups}")
    if dedup.get("placeholder_task_ids"):
        ph = ", ".join(f"{k}={v}" for k, v in dedup["placeholder_task_ids"].items())
        lines.append(f"  Placeholders (excluded): {ph}")

    recent = report.get("recent_entries") or []
    if recent:
        lines.append(f"Recent Entries (last {len(recent)}):")
        for entry in recent:
            tid_part = f" task={entry['task_id']}" if entry.get("task_id") else ""
            ms_part = f" {entry['router_ms']:.0f}ms" if entry.get("router_ms") is not None else ""
            lines.append(
                f"  - [{entry.get('ts') or '?'}] route={entry.get('route')} "
                f"model={entry.get('model')} outcome={entry.get('outcome') or '(none)'}"
                f"{tid_part}{ms_part} reason={entry.get('reason') or ''}"
            )

    issues = report.get("issues") or []
    if issues:
        lines.append("Issues:")
        for iss in issues:
            lines.append(f"  - {iss}")

    return "\n".join(lines)
