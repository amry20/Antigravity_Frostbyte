"""Read-only hook layer effectiveness summary report for AntigravityFrostByte."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import time
from typing import Any

from .collab_blackboard import DEBATE_ACTIVE_STATUSES, is_plan_approved
from .config import Config

DEFAULT_LIMIT = 20

_TOOLS_ROUTES = frozenset({"tools"})
_DEBATE_ROUTES = frozenset({"hybrid_pack", "mid_task_check"})
_HELPER_ROUTES = frozenset({"helper", "helper_direct", "mid_task_helper", "finish_gate_helper"})
_SKIP_ROUTES = frozenset({"skip", "auto"})
_HELD_DEBATE_STATUSES = frozenset(
    set(DEBATE_ACTIVE_STATUSES) | {"fused", "deadlocked", "no_progress", "budget_exhausted", "escalated"}
)
_NON_CONDENSED_STRATEGIES = frozenset({"bypass", "passthrough"})


def _utc_iso(ts: float | None = None) -> str:
    val = time.time() if ts is None else float(ts)
    return datetime.fromtimestamp(val, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def _safe_nonneg_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val < 0.0:
        return None
    return val


def _classify_route(raw_route: str) -> str:
    r = raw_route.strip().lower()
    if r in _TOOLS_ROUTES:
        return "tools"
    if r in _DEBATE_ROUTES:
        return "debate"
    if r in _HELPER_ROUTES:
        return "helper"
    if r in _SKIP_ROUTES:
        return "skip"
    return "other"


def _read_jsonl_safe(
    path: Path,
    issues: list[str],
    label: str,
) -> tuple[list[dict[str, Any]], int, bool]:
    """Stream JSONL file read-only; returns (records, corrupt_lines, file_present)."""
    if not path.is_file():
        return [], 0, False
    records: list[dict[str, Any]] = []
    corrupt_lines = 0
    try:
        with path.open("r", encoding="utf-8-sig", errors="replace") as fh:
            for idx, line in enumerate(fh, 1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped, parse_constant=_reject_non_finite)
                except (json.JSONDecodeError, ValueError):
                    corrupt_lines += 1
                    continue
                if not isinstance(obj, dict):
                    corrupt_lines += 1
                    continue
                records.append(obj)
    except OSError as exc:
        issues.append(f"{label}: read_error: {exc}")
        return records, corrupt_lines, True
    if corrupt_lines > 0:
        issues.append(f"{label}: {corrupt_lines} corrupt/truncated line(s) skipped")
    return records, corrupt_lines, True


def _read_json_dict_safe(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, None
    try:
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        return None, f"read_error: {exc}"
    if not raw.strip():
        return None, "corrupt_json: empty or truncated file"
    try:
        data = json.loads(raw, parse_constant=_reject_non_finite)
    except (json.JSONDecodeError, ValueError) as exc:
        return None, f"corrupt_json: {exc}"
    if not isinstance(data, dict):
        return None, "corrupt_json: expected JSON object"
    return data, None


def build_hook_stats_report(
    *,
    data_dir: Path | str | None = None,
    cfg: Config | None = None,
    limit: int = DEFAULT_LIMIT,
    now: float | None = None,
) -> dict[str, Any]:
    """Build a purely read-only summary of FrostByte hook layer effectiveness."""
    resolved_cfg = cfg if cfg is not None else Config.from_env()
    base_data_dir = (
        Path(data_dir).expanduser().resolve()
        if data_dir is not None
        else resolved_cfg.data_dir.resolve()
    )
    now_ts = float(time.time() if now is None else now)
    limit_val = max(1, int(limit))
    issues: list[str] = []
    corrupt_files = 0
    corrupt_lines = 0

    data_dir_exists = base_data_dir.is_dir()

    # 1. Route & finish-gate events from collab/auto_route.jsonl
    # (hook._append_auto_route_log writes routing decisions there).
    auto_route_path = base_data_dir / "collab" / "auto_route.jsonl"
    route_records, route_corrupt, auto_route_present = _read_jsonl_safe(
        auto_route_path, issues, "collab/auto_route.jsonl"
    )
    corrupt_lines += route_corrupt

    route_counts: dict[str, int] = {
        "tools": 0,
        "debate": 0,
        "helper": 0,
        "skip": 0,
        "other": 0,
    }
    raw_route_counter: Counter[str] = Counter()
    outcome_counter: Counter[str] = Counter()
    injected_advisories = 0
    finish_gate_blocked = 0
    finish_gate_approved = 0
    router_ms_values: list[float] = []
    recent_routes: list[dict[str, Any]] = []

    for rec in route_records:
        raw_route = str(rec.get("route") or "").strip()
        bucket = _classify_route(raw_route)
        route_counts[bucket] += 1
        raw_route_counter[raw_route or "(unknown)"] += 1
        outcome_val = str(rec.get("outcome") or "").strip().lower()
        if outcome_val:
            outcome_counter[outcome_val] += 1
        if bool(rec.get("injected", False)):
            injected_advisories += 1
        rms = _safe_nonneg_float(rec.get("router_ms"))
        if rms is not None:
            router_ms_values.append(rms)
        if raw_route.lower() == "finish_gate_helper":
            outcome = str(rec.get("outcome") or "").strip().lower()
            if outcome == "blocked":
                finish_gate_blocked += 1
            elif outcome == "approved":
                finish_gate_approved += 1

    for rec in route_records[-limit_val:][::-1]:
        recent_routes.append(
            {
                "ts": str(rec.get("ts") or ""),
                "conversation_id": str(rec.get("conversation_id") or "")[:64],
                "route": str(rec.get("route") or ""),
                "category": _classify_route(str(rec.get("route") or "")),
                "reason": str(rec.get("reason") or "")[:64],
                "outcome": str(rec.get("outcome") or "")[:32],
                "injected": bool(rec.get("injected", False)),
            }
        )

    avg_router_ms = (
        round(sum(router_ms_values) / len(router_ms_values), 1)
        if router_ms_values
        else None
    )

    # 2. Gate holds/releases, expansion advisories, and re-dispatches from collab/*.json
    collab_dir = base_data_dir / "collab"
    collab_dir_exists = collab_dir.is_dir()
    collab_boards_scanned = 0
    collab_boards_held = 0
    collab_boards_released = 0
    plan_consensus_counter: Counter[str] = Counter()
    debate_status_counter: Counter[str] = Counter()
    expansion_rounds = 0
    expansion_calls = 0
    expansion_chars = 0
    expansion_armed_or_active = 0
    expansion_done_boards = 0
    expansion_proposals_done = 0
    expansion_proposals_rolled_back = 0
    expansion_proposals_deferred = 0
    redispatches = 0
    advisory_notes_queued = 0

    if collab_dir_exists:
        try:
            board_files = sorted(
                (p for p in collab_dir.iterdir() if p.is_file() and p.suffix == ".json"),
                key=lambda p: p.name,
            )
        except OSError as exc:
            board_files = []
            corrupt_files += 1
            issues.append(f"collab: read_error: {exc}")

        for bpath in board_files:
            board, err = _read_json_dict_safe(bpath)
            if err is not None:
                corrupt_files += 1
                issues.append(f"collab/{bpath.name}: {err}")
                continue
            if board is None:
                continue
            collab_boards_scanned += 1

            plan_cons = str(board.get("plan_consensus") or "none").strip().lower() or "none"
            debate_st = str(board.get("debate_status") or "idle").strip().lower() or "idle"
            post_cons = str(board.get("consensus") or "none").strip().lower() or "none"
            plan_round = _safe_int(board.get("plan_negotiation_round"), 0)
            plan_consensus_counter[plan_cons] += 1
            debate_status_counter[debate_st] += 1

            approved = is_plan_approved(board)
            debate_log = board.get("plan_debate_log")
            has_debate_log = isinstance(debate_log, list) and len(debate_log) > 0
            requires_post_review = bool(board.get("requires_post_review", False))

            is_held = (
                not approved
                and (
                    plan_round >= 1
                    or plan_cons in ("negotiating", "pending", "rejected", "disputed")
                    or debate_st in _HELD_DEBATE_STATUSES
                    or has_debate_log
                )
            ) or (requires_post_review and post_cons != "approved")
            is_released = approved or post_cons == "approved"

            if is_held:
                collab_boards_held += 1
            if is_released:
                collab_boards_released += 1

            exp_round = max(0, _safe_int(board.get("expansion_round"), 0))
            expansion_rounds += exp_round
            exp_budget = board.get("expansion_budget")
            if isinstance(exp_budget, dict):
                expansion_calls += max(0, _safe_int(exp_budget.get("calls"), 0))
                expansion_chars += max(0, _safe_int(exp_budget.get("chars"), 0))

            exp_state = str(board.get("expansion_state") or "idle").strip().lower()
            if bool(board.get("expansion_due")) or exp_state in ("armed", "running"):
                expansion_armed_or_active += 1
            if exp_state == "done":
                expansion_done_boards += 1

            exp_hist = board.get("expansion_history")
            if isinstance(exp_hist, list):
                expansion_proposals_done += sum(
                    1
                    for item in exp_hist
                    if isinstance(item, dict) and str(item.get("status") or "").strip().lower() == "done"
                )
                expansion_proposals_rolled_back += sum(
                    1
                    for item in exp_hist
                    if isinstance(item, dict) and str(item.get("status") or "").strip().lower() == "rolled_back"
                )
            exp_queue = board.get("expansion_queue")
            if isinstance(exp_queue, list):
                expansion_proposals_deferred += sum(
                    1
                    for item in exp_queue
                    if isinstance(item, dict) and str(item.get("status") or "").strip().lower() == "deferred"
                )

            redisp_at = _safe_nonneg_float(board.get("debate_gate_redispatch_at"))
            if redisp_at is not None and redisp_at > 0.0:
                redispatches += 1

            notes = board.get("advisory_notes")
            if isinstance(notes, list):
                advisory_notes_queued += sum(1 for n in notes if isinstance(n, dict))

    # 3. Condensation savings from ledger.jsonl (exact SavingsLedger.summarize semantics)
    ledger_path = base_data_dir / "ledger.jsonl"
    ledger_records, ledger_corrupt, ledger_present = _read_jsonl_safe(
        ledger_path, issues, "ledger.jsonl"
    )
    corrupt_lines += ledger_corrupt

    total_raw_bytes = 0
    total_out_bytes = 0
    est_chars_saved = 0
    est_tokens_saved = 0
    condensed_events = 0
    cache_hits = 0

    for ev in ledger_records:
        raw_b = max(0, _safe_int(ev.get("raw_bytes"), 0))
        out_b = max(0, _safe_int(ev.get("out_bytes"), 0))
        saved_t = max(0, _safe_int(ev.get("est_tokens_saved"), 0))
        strategy = str(ev.get("strategy") or "").strip()
        cached = bool(ev.get("cached", False))

        total_raw_bytes += raw_b
        total_out_bytes += out_b
        est_tokens_saved += saved_t
        if cached:
            cache_hits += 1

        is_condensed = (
            out_b < raw_b
            and strategy not in _NON_CONDENSED_STRATEGIES
            and not strategy.startswith("safe_mode")
        )
        if is_condensed:
            condensed_events += 1
            est_chars_saved += max(0, raw_b - out_b)

    total_bytes_saved = max(0, total_raw_bytes - total_out_bytes)
    savings_pct = (
        round((est_chars_saved / total_raw_bytes) * 100.0, 1)
        if total_raw_bytes > 0
        else 0.0
    )

    # 4. Guard circuit-breaker sessions & hook_diag.jsonl (auxiliary read-only signals)
    guard_dir = base_data_dir / "cache" / "guard_sessions"
    guard_sessions_total = 0
    guard_sessions_tripped = 0
    guard_threshold = max(0, int(resolved_cfg.guard_max_no_diff_turns))
    if guard_dir.is_dir():
        try:
            gfiles = sorted(
                (p for p in guard_dir.iterdir() if p.is_file() and p.suffix == ".json"),
                key=lambda p: p.name,
            )
        except OSError as exc:
            gfiles = []
            corrupt_files += 1
            issues.append(f"cache/guard_sessions: read_error: {exc}")
        for gpath in gfiles:
            gdata, gerr = _read_json_dict_safe(gpath)
            if gerr is not None:
                corrupt_files += 1
                issues.append(f"cache/guard_sessions/{gpath.name}: {gerr}")
                continue
            if gdata is None:
                continue
            guard_sessions_total += 1
            no_diff = max(0, _safe_int(gdata.get("no_diff_tool_turns"), 0))
            if guard_threshold > 0 and no_diff >= guard_threshold:
                guard_sessions_tripped += 1

    diag_path = base_data_dir / "hook_diag.jsonl"
    diag_records, diag_corrupt, diag_present = _read_jsonl_safe(
        diag_path, issues, "hook_diag.jsonl"
    )
    corrupt_lines += diag_corrupt

    has_any_data = (
        bool(route_records)
        or collab_boards_scanned > 0
        or bool(ledger_records)
        or guard_sessions_total > 0
        or bool(diag_records)
    )
    has_corruption = corrupt_files > 0 or corrupt_lines > 0 or any("read_error:" in i for i in issues)
    status = "degraded" if has_corruption else ("ok" if has_any_data else "empty")
    exit_code = 1 if has_corruption else 0

    total_held = finish_gate_blocked + collab_boards_held
    total_released = finish_gate_approved + collab_boards_released
    total_advisories = injected_advisories + advisory_notes_queued + expansion_calls

    return {
        "schema_version": 1,
        "generated_at": _utc_iso(now_ts),
        "data_dir": str(base_data_dir),
        "data_dir_exists": data_dir_exists,
        "status": status,
        "limit": limit_val,
        "sources": {
            "auto_route_path": str(auto_route_path),
            "auto_route_present": auto_route_present,
            "collab_dir": str(collab_dir),
            "collab_dir_exists": collab_dir_exists,
            "ledger_path": str(ledger_path),
            "ledger_present": ledger_present,
            "hook_diag_present": diag_present,
            "hook_diag_events": len(diag_records),
        },
        "routes": {
            "total": len(route_records),
            "tools": route_counts["tools"],
            "debate": route_counts["debate"],
            "helper": route_counts["helper"],
            "skip": route_counts["skip"],
            "other": route_counts["other"],
            "by_raw_route": dict(sorted(raw_route_counter.items(), key=lambda kv: (-kv[1], kv[0]))),
            "by_outcome": dict(sorted(outcome_counter.items(), key=lambda kv: (-kv[1], kv[0]))),
            "avg_router_ms": avg_router_ms,
        },
        "gates": {
            "held": total_held,
            "released": total_released,
            "collab_boards_scanned": collab_boards_scanned,
            "collab_boards_held": collab_boards_held,
            "collab_boards_released": collab_boards_released,
            "finish_gate_blocked": finish_gate_blocked,
            "finish_gate_approved": finish_gate_approved,
            "guard_sessions_total": guard_sessions_total,
            "guard_sessions_tripped": guard_sessions_tripped,
            "plan_consensus_counts": dict(sorted(plan_consensus_counter.items())),
            "debate_status_counts": dict(sorted(debate_status_counter.items())),
        },
        "advisories": {
            "total": total_advisories,
            "injected_advisories": injected_advisories,
            "advisory_notes_queued": advisory_notes_queued,
            "expansion_calls": expansion_calls,
            "expansion_rounds": expansion_rounds,
            "expansion_chars": expansion_chars,
            "expansion_armed_or_active": expansion_armed_or_active,
            "expansion_done_boards": expansion_done_boards,
            "expansion_proposals_done": expansion_proposals_done,
            "expansion_proposals_rolled_back": expansion_proposals_rolled_back,
            "expansion_proposals_deferred": expansion_proposals_deferred,
            "redispatches": redispatches,
        },
        "condensation": {
            "total_events": len(ledger_records),
            "condensed_events": condensed_events,
            "cache_hits": cache_hits,
            "raw_bytes": total_raw_bytes,
            "out_bytes": total_out_bytes,
            "bytes_saved": total_bytes_saved,
            "est_chars_saved": est_chars_saved,
            "est_tokens_saved": est_tokens_saved,
            "savings_pct": savings_pct,
        },
        "recent_routes": recent_routes,
        "corrupt_files": corrupt_files,
        "corrupt_lines": corrupt_lines,
        "issues": issues[:limit_val],
        "exit_code": exit_code,
    }


def format_hook_stats_report(report: dict[str, Any]) -> str:
    """Format hook-stats report into concise human-readable text."""
    routes = report.get("routes") or {}
    gates = report.get("gates") or {}
    adv = report.get("advisories") or {}
    cond = report.get("condensation") or {}

    lines = [
        f"FrostByte Hook Stats (status={report.get('status', 'unknown')}, data_dir={report.get('data_dir', '')})",
        (
            f"Routes (total={int(routes.get('total', 0) or 0)}): "
            f"tools={int(routes.get('tools', 0) or 0)} "
            f"debate={int(routes.get('debate', 0) or 0)} "
            f"helper={int(routes.get('helper', 0) or 0)} "
            f"skip={int(routes.get('skip', 0) or 0)} "
            f"other={int(routes.get('other', 0) or 0)}"
            + (
                f" | avg_router_ms={routes['avg_router_ms']}"
                if routes.get("avg_router_ms") is not None
                else ""
            )
        ),
        (
            f"Gates: held={int(gates.get('held', 0) or 0)} "
            f"released={int(gates.get('released', 0) or 0)} "
            f"(boards={int(gates.get('collab_boards_scanned', 0) or 0)}, "
            f"finish_blocked={int(gates.get('finish_gate_blocked', 0) or 0)}, "
            f"finish_approved={int(gates.get('finish_gate_approved', 0) or 0)}, "
            f"guard_tripped={int(gates.get('guard_sessions_tripped', 0) or 0)}/{int(gates.get('guard_sessions_total', 0) or 0)})"
        ),
        (
            f"Advisories & Expansion: total={int(adv.get('total', 0) or 0)} "
            f"injected={int(adv.get('injected_advisories', 0) or 0)} "
            f"queued_notes={int(adv.get('advisory_notes_queued', 0) or 0)} "
            f"expansion_calls={int(adv.get('expansion_calls', 0) or 0)} "
            f"expansion_rounds={int(adv.get('expansion_rounds', 0) or 0)} "
            f"expansion_chars={int(adv.get('expansion_chars', 0) or 0):,} "
            f"redispatches={int(adv.get('redispatches', 0) or 0)}"
        ),
        (
            f"Condensation: events={int(cond.get('condensed_events', 0) or 0)}/{int(cond.get('total_events', 0) or 0)} "
            f"est_chars_saved={int(cond.get('est_chars_saved', 0) or 0):,} "
            f"est_tokens_saved={int(cond.get('est_tokens_saved', 0) or 0):,} "
            f"({float(cond.get('savings_pct', 0.0) or 0.0):.1f}%)"
        ),
    ]

    recent = report.get("recent_routes") or []
    if recent:
        lines.append(f"Recent Routes (showing {len(recent)}):")
        for item in recent:
            lines.append(
                f"  - [{item.get('category', '')}] {item.get('route', '')} "
                f"reason={item.get('reason') or '-'} "
                f"outcome={item.get('outcome') or '-'} "
                f"injected={bool(item.get('injected', False))}"
            )

    issues = report.get("issues") or []
    if issues:
        lines.append(f"Issues ({len(issues)}):")
        for iss in issues:
            lines.append(f"  ! {iss}")

    return "\n".join(lines)
