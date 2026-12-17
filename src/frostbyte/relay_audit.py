"""Read-only Web Relay lifecycle & failure/skip audit for FrostByte.

Strictly non-mutating: reads `tasks/*.json`, `relays/*.lock`, `session_state.json`,
`accounts.json`, and `auto_route.jsonl` directly without creating directories,
reaping orphaned tasks, or acquiring/creating lock files.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import web_relay_client, web_relay_store
from .state_store import resolve_data_dir

ADVISORY_PURPOSES = frozenset({"mid_task_check", "consult"})


def _resolve_relay_dir_readonly(
    base_dir: Path | str | None = None,
    *,
    data_dir: Path | str | None = None,
) -> Path:
    if base_dir is not None:
        return Path(base_dir).expanduser().resolve()
    env_dir = (os.environ.get("FROSTBYTE_WEB_RELAY_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if data_dir is not None:
        return (Path(data_dir).expanduser().resolve() / "web_relay").resolve()
    return (resolve_data_dir() / "web_relay").resolve()


def _read_json_readonly(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}


def _parse_iso_ts(raw: Any) -> float | None:
    s = str(raw or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def _extract_error_text(task: dict[str, Any]) -> str:
    parts: list[str] = []
    errs = task.get("errors")
    if isinstance(errs, list):
        for err in errs:
            if isinstance(err, dict):
                msg = str(err.get("message") or err.get("error") or "").strip()
                if msg:
                    parts.append(msg)
            elif str(err or "").strip():
                parts.append(str(err).strip())
    stderr = str(task.get("stderr") or "").strip()
    if stderr:
        parts.append(stderr)
    return " | ".join(parts)


def classify_relay_task(
    task: dict[str, Any],
    *,
    stale_seconds: float = float(web_relay_store.DEFAULT_ORPHAN_TASK_AGE_SECONDS),
    now: float | None = None,
    mtime: float | None = None,
) -> dict[str, Any]:
    """Classify a single Web Relay task record into a strict audit category.

    Distinguishes `skipped_advisory_busy` (expected lock-contention skip for
    advisory turns) from `failed_gemini_sidecar` (real Gemini/sidecar/timeout/
    canned-error failures), `cancelled`, `completed`, `requires_input`,
    `running_active`, and `running_orphaned`.
    """
    cur_now = float(now if now is not None else time.time())
    status = str(task.get("status") or "").strip().lower()
    purpose = str(task.get("purpose") or "").strip().lower() or "unspecified"
    err_text = _extract_error_text(task)
    err_low = err_text.lower()
    out_text = str(task.get("display_text") or task.get("text") or "").strip()

    ts_ref = (
        _parse_iso_ts(task.get("updated_at"))
        or _parse_iso_ts(task.get("created_at"))
        or (float(mtime) if mtime is not None else None)
    )
    age_sec = round(max(0.0, cur_now - ts_ref), 1) if ts_ref is not None else None

    is_advisory_busy = status == "skipped" or (
        purpose in ADVISORY_PURPOSES
        and ("advisory_skip" in err_low or "relay_lock_busy" in err_low)
    )

    owner_pid = 0
    try:
        owner_pid = int(task.get("owner_pid") or 0)
    except (TypeError, ValueError):
        owner_pid = 0

    recoverable = False
    classification = "other"
    reason = ""

    if is_advisory_busy:
        classification = "skipped_advisory_busy"
        reason = err_text or "relay_lock_busy:advisory_skip"
    elif status == "cancelled" or bool(task.get("cancelled")):
        classification = "cancelled"
        reason = err_text or "cancelled"
    elif status == "timed_out" or bool(task.get("timed_out")):
        classification = "failed_gemini_sidecar"
        reason = err_text or "timed_out"
    elif status == "failed":
        classification = "failed_gemini_sidecar"
        reason = err_text or "failed"
    elif status == "completed":
        if out_text and web_relay_client.is_canned_gemini_error_text(out_text):
            classification = "failed_gemini_sidecar"
            reason = f"canned_error_completed: {out_text[:120]}"
        else:
            classification = "completed"
    elif status == "requires_input":
        classification = "requires_input"
    elif status == "running":
        pid_alive = web_relay_store._is_pid_alive(owner_pid) if owner_pid > 0 else False
        is_stale = age_sec is not None and age_sec >= max(1.0, float(stale_seconds))
        recoverable = web_relay_store._has_recoverable_task_result(task)
        if not pid_alive or is_stale:
            classification = "running_orphaned"
            if not pid_alive:
                reason = f"dead_owner_pid:{owner_pid}" if owner_pid > 0 else "missing_owner_pid"
            else:
                reason = f"stale_running:{age_sec}s"
        else:
            classification = "running_active"
    else:
        classification = "failed_gemini_sidecar" if err_text else "other"
        reason = err_text or f"unknown_status:{status or 'empty'}"

    return {
        "task_id": str(task.get("task_id") or ""),
        "status": status or "unknown",
        "classification": classification,
        "purpose": purpose,
        "account_id": str(task.get("account_id") or "").strip() or "default",
        "model": str(task.get("model_display") or task.get("model") or "").strip() or "auto",
        "relay_id": str(task.get("relay_id") or "").strip(),
        "collab_managed": bool(task.get("collab_managed", False)),
        "collab_done": bool(task.get("collab_done", True)),
        "owner_pid": owner_pid,
        "age_seconds": age_sec,
        "output_chars": len(out_text),
        "timed_out": bool(task.get("timed_out")) or status == "timed_out",
        "canned_error": classification == "failed_gemini_sidecar" and status == "completed",
        "recoverable": recoverable,
        "reason": reason[:240],
        "created_at": str(task.get("created_at") or ""),
        "updated_at": str(task.get("updated_at") or ""),
    }


def _empty_bucket() -> dict[str, int]:
    return {
        "total": 0,
        "completed": 0,
        "requires_input": 0,
        "skipped_advisory_busy": 0,
        "failed_gemini_sidecar": 0,
        "timed_out": 0,
        "canned_error_completed": 0,
        "cancelled": 0,
        "running_active": 0,
        "running_orphaned": 0,
        "other": 0,
    }


def _bump_bucket(bucket: dict[str, int], item: dict[str, Any]) -> None:
    bucket["total"] += 1
    cls = str(item.get("classification") or "other")
    if cls in bucket:
        bucket[cls] += 1
    else:
        bucket["other"] += 1
    if item.get("timed_out"):
        bucket["timed_out"] += 1
    if item.get("canned_error"):
        bucket["canned_error_completed"] += 1


def _read_auto_route_summary(relay_dir: Path, *, limit: int = 500) -> dict[str, Any]:
    apath = relay_dir / "auto_route.jsonl"
    if not apath.is_file():
        return {"exists": False, "total_entries": 0, "by_outcome": {}, "advisory_skip_count": 0, "failed_count": 0}
    try:
        lines = apath.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"exists": True, "total_entries": 0, "by_outcome": {}, "advisory_skip_count": 0, "failed_count": 0}
    if limit > 0 and len(lines) > limit:
        lines = lines[-limit:]
    by_outcome: dict[str, int] = {}
    advisory_skip = 0
    failed = 0
    total = 0
    for line in lines:
        s = line.strip()
        if not s:
            continue
        try:
            row = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        total += 1
        outcome = str(row.get("outcome") or "unknown").strip().lower() or "unknown"
        reason = str(row.get("reason") or "").strip().lower()
        by_outcome[outcome] = by_outcome.get(outcome, 0) + 1
        if outcome in ("skipped", "advisory_skip") or "advisory_skip" in reason or "relay_lock_busy" in reason:
            advisory_skip += 1
        elif outcome in ("failed", "error", "timed_out"):
            failed += 1
    return {
        "exists": True,
        "total_entries": total,
        "by_outcome": by_outcome,
        "advisory_skip_count": advisory_skip,
        "failed_count": failed,
    }


def _read_usage_snapshot(relay_dir: Path) -> dict[str, Any]:
    state = _read_json_readonly(relay_dir / "session_state.json")
    accounts_meta = _read_json_readonly(relay_dir / "accounts.json")
    usage = state.get("usage") if isinstance(state.get("usage"), dict) else {}
    out: dict[str, Any] = {
        "active_account_id": str(accounts_meta.get("active_account_id") or state.get("account_id") or "default"),
        "total_requests": int(usage.get("total_requests") or 0),
        "completed_requests": int(usage.get("completed_requests") or 0),
        "skipped_requests": int(usage.get("skipped_requests") or 0),
        "failed_requests": int(usage.get("failed_requests") or 0),
        "rate_limited_count": int(usage.get("rate_limited_count") or 0),
        "rate_limited_until": float(usage.get("rate_limited_until") or 0.0),
        "last_rate_limit_error": str(usage.get("last_rate_limit_error") or ""),
        "last_status": str(usage.get("last_status") or ""),
        "sidecar": {
            "sidecar_url": str(state.get("sidecar_url") or ""),
            "sidecar_port": int(state.get("sidecar_port") or 0),
            "sidecar_default_model": str(state.get("sidecar_default_model") or ""),
        },
    }
    try:
        from . import sidecar_manager

        out["sidecar"]["enabled"] = bool(sidecar_manager.enabled())
    except Exception:
        out["sidecar"]["enabled"] = False
    return out


def _read_lock_snapshot(relay_dir: Path, *, stale_seconds: float, now: float) -> dict[str, Any]:
    rdir = relay_dir / "relays"
    if not rdir.is_dir():
        return {"turn_locks": 0, "stale_locks": []}
    locks: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []
    try:
        for p in sorted(rdir.glob(".*.turn.lock")):
            try:
                st = p.stat()
            except OSError:
                continue
            age = round(max(0.0, now - st.st_mtime), 1)
            entry = {"file": p.name, "age_seconds": age, "size": int(st.st_size)}
            locks.append(entry)
            if age >= max(1.0, float(stale_seconds)):
                stale.append(entry)
    except OSError:
        pass
    return {"turn_locks": len(locks), "stale_locks": stale}


def build_relay_audit_report(
    *,
    base_dir: Path | str | None = None,
    data_dir: Path | str | None = None,
    limit: int = 200,
    recent: int = 10,
    stale_seconds: float = float(web_relay_store.DEFAULT_ORPHAN_TASK_AGE_SECONDS),
    strict: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Build a read-only audit report of Web Relay tasks, skips vs failures, and usage."""
    cur_now = float(now if now is not None else time.time())
    relay_dir = _resolve_relay_dir_readonly(base_dir, data_dir=data_dir)
    tasks_dir = relay_dir / "tasks"

    task_entries: list[tuple[str, Path, float]] = []
    if tasks_dir.is_dir():
        try:
            with os.scandir(tasks_dir) as it:
                for de in it:
                    name = de.name
                    if not name.endswith(".json") or name.startswith("."):
                        continue
                    if not de.is_file():
                        continue
                    tid = name[:-5]
                    try:
                        mtime = de.stat().st_mtime
                    except OSError:
                        continue
                    task_entries.append((tid, Path(de.path), mtime))
        except OSError:
            task_entries = []

    task_entries.sort(key=lambda item: item[2], reverse=True)
    if limit > 0:
        task_entries = task_entries[: int(limit)]

    totals = _empty_bucket()
    by_purpose: dict[str, dict[str, int]] = {}
    by_account: dict[str, dict[str, int]] = {}
    by_model: dict[str, dict[str, int]] = {}

    recent_skipped: list[dict[str, Any]] = []
    recent_failures: list[dict[str, Any]] = []
    orphaned_tasks: list[dict[str, Any]] = []
    recent_cap = max(0, int(recent))

    for _tid, p, mtime in task_entries:
        raw = _read_json_readonly(p)
        if not raw:
            continue
        item = classify_relay_task(raw, stale_seconds=stale_seconds, now=cur_now, mtime=mtime)
        _bump_bucket(totals, item)

        for group_map, key in (
            (by_purpose, item["purpose"]),
            (by_account, item["account_id"]),
            (by_model, item["model"]),
        ):
            bucket = group_map.get(key)
            if bucket is None:
                bucket = _empty_bucket()
                group_map[key] = bucket
            _bump_bucket(bucket, item)

        cls = item["classification"]
        if cls == "skipped_advisory_busy" and len(recent_skipped) < recent_cap:
            recent_skipped.append(item)
        elif cls == "failed_gemini_sidecar" and len(recent_failures) < recent_cap:
            recent_failures.append(item)
        elif cls == "running_orphaned" and len(orphaned_tasks) < recent_cap:
            orphaned_tasks.append(item)

    advisory_total = sum(
        by_purpose.get(p, {}).get("total", 0) for p in ADVISORY_PURPOSES
    )
    advisory_skipped = totals["skipped_advisory_busy"]
    advisory_skip_rate_pct = (
        round((advisory_skipped / advisory_total) * 100.0, 1) if advisory_total > 0 else 0.0
    )

    real_terminal = totals["completed"] + totals["requires_input"] + totals["failed_gemini_sidecar"]
    real_failure_rate_pct = (
        round((totals["failed_gemini_sidecar"] / real_terminal) * 100.0, 1)
        if real_terminal > 0
        else 0.0
    )

    usage_snap = _read_usage_snapshot(relay_dir)
    auto_route_snap = _read_auto_route_summary(relay_dir)
    locks_snap = _read_lock_snapshot(relay_dir, stale_seconds=stale_seconds, now=cur_now)

    has_real_issues = totals["failed_gemini_sidecar"] > 0 or totals["running_orphaned"] > 0
    if not relay_dir.is_dir():
        audit_status = "empty"
    elif totals["running_orphaned"] > 0 or real_failure_rate_pct >= 20.0:
        audit_status = "warn"
    elif has_real_issues or advisory_skipped > 0:
        audit_status = "warn"
    else:
        audit_status = "ok"

    exit_code = 1 if (strict and has_real_issues) else 0

    return {
        "relay_dir": str(relay_dir),
        "relay_dir_exists": relay_dir.is_dir(),
        "audit_status": audit_status,
        "exit_code": exit_code,
        "summary": {
            **totals,
            "advisory_total": advisory_total,
            "advisory_skip_rate_pct": advisory_skip_rate_pct,
            "real_failure_rate_pct": real_failure_rate_pct,
        },
        "by_purpose": by_purpose,
        "by_account": by_account,
        "by_model": by_model,
        "usage_counters": usage_snap,
        "auto_route": auto_route_snap,
        "locks": locks_snap,
        "recent_skipped": recent_skipped,
        "recent_failures": recent_failures,
        "orphaned_tasks": orphaned_tasks,
    }


def format_relay_audit_report(report: dict[str, Any]) -> str:
    s = report.get("summary") or {}
    u = report.get("usage_counters") or {}
    ar = report.get("auto_route") or {}
    sc = u.get("sidecar") or {}
    locks = report.get("locks") or {}

    lines = [
        f"FrostByte Web Relay Audit [{str(report.get('audit_status') or 'ok').upper()}]",
        f"Relay dir: {report.get('relay_dir', '')} (exists={bool(report.get('relay_dir_exists'))})",
        (
            "Tasks: "
            f"total={s.get('total', 0)} | "
            f"completed={s.get('completed', 0)} | "
            f"requires_input={s.get('requires_input', 0)} | "
            f"skipped(advisory_busy)={s.get('skipped_advisory_busy', 0)} ({s.get('advisory_skip_rate_pct', 0.0)}% of advisory) | "
            f"failed(gemini/sidecar)={s.get('failed_gemini_sidecar', 0)} ({s.get('real_failure_rate_pct', 0.0)}%, "
            f"timed_out={s.get('timed_out', 0)}, canned={s.get('canned_error_completed', 0)}) | "
            f"cancelled={s.get('cancelled', 0)} | "
            f"running={s.get('running_active', 0)} | "
            f"orphaned={s.get('running_orphaned', 0)}"
        ),
        (
            "Usage counters: "
            f"account={u.get('active_account_id', 'default')} | "
            f"total={u.get('total_requests', 0)} | "
            f"completed={u.get('completed_requests', 0)} | "
            f"skipped={u.get('skipped_requests', 0)} | "
            f"failed={u.get('failed_requests', 0)} | "
            f"rate_limited={u.get('rate_limited_count', 0)}"
        ),
        (
            "Sidecar & locks: "
            f"sidecar_enabled={bool(sc.get('enabled'))} | "
            f"sidecar_url={sc.get('sidecar_url') or 'none'} | "
            f"turn_locks={locks.get('turn_locks', 0)} | "
            f"stale_locks={len(locks.get('stale_locks') or [])} | "
            f"auto_route_entries={ar.get('total_entries', 0)} "
            f"(advisory_skip={ar.get('advisory_skip_count', 0)}, failed={ar.get('failed_count', 0)})"
        ),
    ]

    by_purpose = report.get("by_purpose") or {}
    if by_purpose:
        lines.append("By purpose:")
        for purpose in sorted(by_purpose):
            b = by_purpose[purpose]
            lines.append(
                f"  - {purpose}: total={b['total']} completed={b['completed']} "
                f"skipped_advisory_busy={b['skipped_advisory_busy']} "
                f"failed_gemini_sidecar={b['failed_gemini_sidecar']} "
                f"cancelled={b['cancelled']} orphaned={b['running_orphaned']}"
            )

    for label, key in (
        ("Recent skipped (advisory busy)", "recent_skipped"),
        ("Recent failed (Gemini/sidecar)", "recent_failures"),
        ("Orphaned running tasks", "orphaned_tasks"),
    ):
        items = report.get(key) or []
        if items:
            lines.append(f"{label}:")
            for it in items:
                lines.append(
                    f"  - {it.get('task_id')} [{it.get('purpose')}] "
                    f"acct={it.get('account_id')} model={it.get('model')} "
                    f"age={it.get('age_seconds')}s reason={it.get('reason')}"
                )

    return "\n".join(lines)
