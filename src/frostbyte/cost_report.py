"""Read-only provider cost and prompt-component breakdown report across FrostByte collab boards."""

from __future__ import annotations

import json
import math
from pathlib import Path
import time
from typing import Any

from .collab_blackboard import SESSION_KEY_RE, estimate_delta_turn_chars, format_debate_packet
from .collab_report import (
    DEFAULT_LIMIT,
    _compact_text,
    _read_json_safe,
    _read_transcript_safe,
    _resolve_collab_dir_readonly,
    _safe_float,
    _safe_int,
    _utc_iso,
)
from .debate_engine import DebateConfig

_DEFAULT_CFG = DebateConfig()
BUDGET_CALLS_THRESHOLD = int(_DEFAULT_CFG.budget_calls)
BUDGET_CHARS_THRESHOLD = int(_DEFAULT_CFG.budget_chars)
TIMEOUT_SEC_THRESHOLD = float(_DEFAULT_CFG.timeout_sec)
CONTEXT_MAX_HOPS_THRESHOLD = int(_DEFAULT_CFG.context_max_hops)
CONTEXT_MAX_CHARS_THRESHOLD = int(_DEFAULT_CFG.context_max_chars)
CONTEXT_MAX_SLICES_THRESHOLD = int(_DEFAULT_CFG.context_max_slices)

EXIT_OK = 0
EXIT_DEGRADED = 1
EXIT_INVALID_ARGS = 2

_FUSE_STATUSES = frozenset({"fused", "budget_exhausted"})
_DEGRADED_STATUSES = frozenset({"deadlocked", "no_progress", "escalated"})


def validate_session_arg(raw: str | None) -> str | None:
    """Validate --session strictly without normalizing away path traversal."""
    val = str(raw or "").strip()
    if not val or not SESSION_KEY_RE.fullmatch(val):
        return None
    return val


def _finite_float(val: float, digits: int = 1) -> float:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(f):
        return 0.0
    return round(f, digits)


def _json_len(obj: Any) -> int:
    if obj is None:
        return 0
    if isinstance(obj, str):
        return len(obj)
    try:
        return len(json.dumps(obj, ensure_ascii=False))
    except (TypeError, ValueError):
        return len(str(obj))


def _format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    sec = max(0.0, float(seconds))
    if sec < 60.0:
        return f"{sec:.1f}s"
    total_s = int(round(sec))
    mins, rem_s = divmod(total_s, 60)
    hours, rem_m = divmod(mins, 60)
    if hours > 0:
        return f"{hours}h{rem_m:02d}m{rem_s:02d}s"
    return f"{mins}m{rem_s:02d}s"


def _summarize_cost_session(
    session_key: str,
    board_path: Path | None,
    transcript_path: Path | None,
) -> tuple[float, dict[str, Any]]:
    board_present = bool(board_path and board_path.is_file())
    board: dict[str, Any] | None = None
    board_error: str | None = None
    if board_present and board_path is not None:
        board, board_error = _read_json_safe(board_path)
        board_status = "ok" if board is not None else "corrupt"
    else:
        board_status = "missing"

    if transcript_path is not None:
        transcript = _read_transcript_safe(transcript_path)
    else:
        transcript = {
            "present": False,
            "valid_turns": [],
            "valid_count": 0,
            "corrupt_lines": 0,
            "read_error": None,
        }

    sort_ts = 0.0
    if isinstance(board, dict):
        ts_val = _safe_float(board.get("updated_at"))
        if ts_val is not None and ts_val > 0.0:
            sort_ts = ts_val
    if sort_ts <= 0.0 and board_present and board_path is not None:
        try:
            sort_ts = float(board_path.stat().st_mtime)
        except OSError:
            sort_ts = 0.0
    if sort_ts <= 0.0 and transcript["present"] and transcript_path is not None:
        try:
            sort_ts = float(transcript_path.stat().st_mtime)
        except OSError:
            sort_ts = 0.0

    updated_at_iso = ""
    if isinstance(board, dict):
        updated_at_iso = str(board.get("updated_at_iso") or "").strip()
    if not updated_at_iso and sort_ts > 0.0:
        updated_at_iso = _utc_iso(sort_ts)

    raw_debate = board.get("debate_budget") if isinstance(board, dict) else None
    raw_ctx = board.get("debate_context_budget") if isinstance(board, dict) else None
    debate_populated = isinstance(raw_debate, dict) and len(raw_debate) > 0
    ctx_populated = isinstance(raw_ctx, dict) and len(raw_ctx) > 0

    provider_calls = max(0, _safe_int(raw_debate.get("provider_calls"), 0)) if debate_populated else 0
    turn_chars = max(0, _safe_int(raw_debate.get("chars_used"), 0)) if debate_populated else 0
    tokens_est = max(0, _safe_int(raw_debate.get("tokens_est"), 0)) if debate_populated else 0
    context_slices = max(0, _safe_int(raw_ctx.get("slices_used"), 0)) if ctx_populated else 0

    started_at: float | None = None
    duration_sec: float | None = None
    if debate_populated:
        s_val = _safe_float(raw_debate.get("started_at"))
        if s_val is not None and s_val > 0.0:
            started_at = s_val
    if started_at is not None and sort_ts > 0.0:
        duration_sec = _finite_float(max(0.0, sort_ts - started_at), 3)

    if ctx_populated and _safe_int(raw_ctx.get("chars_used"), -1) >= 0:
        context_slices_chars = max(0, _safe_int(raw_ctx.get("chars_used"), 0))
        context_source = "debate_context_budget"
    elif isinstance(board, dict) and isinstance(board.get("debate_shared_slices"), list):
        context_slices_chars = sum(
            len(str(s.get("content") or ""))
            for s in board.get("debate_shared_slices") or []
            if isinstance(s, dict)
        )
        context_source = "debate_shared_slices"
    else:
        context_slices_chars = 0
        context_source = "none"

    turns: list[dict[str, Any]] = list(transcript.get("valid_turns") or [])
    if not turns and isinstance(board, dict) and isinstance(board.get("plan_debate_log"), list):
        turns = [x for x in board.get("plan_debate_log") or [] if isinstance(x, dict)]
    turns_count = len(turns)

    initial_packet_chars = 0
    repo_map_chars = 0
    delta_turn_chars = 0
    if isinstance(board, dict):
        repo_map_chars = len(str(board.get("debate_repo_map") or ""))
        try:
            initial_packet_chars = len(format_debate_packet(board))
        except Exception:
            initial_packet_chars = 0
        delta_turn_chars = estimate_delta_turn_chars(board, turns)

    if not delta_turn_chars and turns:
        delta_turn_chars = estimate_delta_turn_chars(board, turns)

    what_if_risks_chars = sum(_json_len(t.get("what_if_risks")) for t in turns if t.get("what_if_risks"))
    contract_turn_chars = sum(
        (_json_len(t.get("contract")) if t.get("contract") else 0)
        + (_json_len(t.get("contract_confirmed")) if t.get("contract_confirmed") else 0)
        for t in turns
    )
    agreed_contract_chars = (
        _json_len(board.get("debate_agreed_contract"))
        if isinstance(board, dict) and board.get("debate_agreed_contract")
        else 0
    )
    contract_chars = contract_turn_chars + agreed_contract_chars
    reasoning_chars = sum(_json_len(t.get("reasoning")) for t in turns if t.get("reasoning"))

    breakdown = {
        "initial_packet_chars": int(initial_packet_chars),
        "repo_map_chars": int(repo_map_chars),
        "delta_turn_chars": int(delta_turn_chars),
        "context_slices_chars": int(context_slices_chars),
        "what_if_risks_chars": int(what_if_risks_chars),
        "contract_chars": int(contract_chars),
        "reasoning_chars": int(reasoning_chars),
    }
    breakdown_total_chars = sum(breakdown.values())
    breakdown_pct = {
        k: _finite_float((v / breakdown_total_chars) * 100.0, 1) if breakdown_total_chars > 0 else 0.0
        for k, v in breakdown.items()
    }
    largest_part = (
        max(breakdown.items(), key=lambda kv: (kv[1], kv[0]))[0]
        if breakdown_total_chars > 0
        else "none"
    )

    debate_status = str((board or {}).get("debate_status") or "").strip().lower() if isinstance(board, dict) else ""
    plan_consensus = str((board or {}).get("plan_consensus") or "").strip().lower() if isinstance(board, dict) else ""
    status = debate_status or plan_consensus or ("corrupt_board" if board_status == "corrupt" else "idle")
    degraded = (
        board_status == "corrupt"
        or int(transcript.get("corrupt_lines") or 0) > 0
        or bool(transcript.get("read_error"))
        or status in _FUSE_STATUSES
        or status in _DEGRADED_STATUSES
        or provider_calls >= BUDGET_CALLS_THRESHOLD
        or turn_chars >= BUDGET_CHARS_THRESHOLD
        or context_slices_chars >= CONTEXT_MAX_CHARS_THRESHOLD
    )

    goal_full = ""
    if isinstance(board, dict):
        goal_full = str(board.get("goal_summary") or board.get("primary_goal") or "").strip()

    row = {
        "session_key": session_key,
        "board_status": board_status,
        "board_error": board_error,
        "status": status,
        "degraded": bool(degraded),
        "transcript_present": bool(transcript.get("present")),
        "transcript_corrupt_lines": int(transcript.get("corrupt_lines") or 0),
        "updated_at": sort_ts if sort_ts > 0.0 else None,
        "updated_at_iso": updated_at_iso or None,
        "goal": _compact_text(goal_full, 64),
        "turns_count": turns_count,
        "provider_calls": provider_calls,
        "turn_chars": turn_chars,
        "context_chars": context_slices_chars,
        "context_source": context_source,
        "context_slices": context_slices,
        "tokens_est": tokens_est,
        "duration_sec": duration_sec,
        "avg_turn_chars_per_call": _finite_float(turn_chars / provider_calls, 1) if provider_calls > 0 else 0.0,
        "breakdown": breakdown,
        "breakdown_pct": breakdown_pct,
        "breakdown_total_chars": breakdown_total_chars,
        "largest_part": largest_part,
    }
    return sort_ts, row


def build_cost_report(
    *,
    collab_dir: Path | str | None = None,
    data_dir: Path | str | None = None,
    limit: int = DEFAULT_LIMIT,
    session: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Build a strictly read-only provider cost and prompt-component breakdown report."""
    now_ts = time.time() if now is None else float(now)
    if data_dir is not None and collab_dir is None:
        collab_dir = Path(data_dir).expanduser() / "collab"
    cdir = _resolve_collab_dir_readonly(collab_dir)
    debate_dir = cdir / "debate"

    effective_limit = max(1, int(limit))
    thresholds = {
        "budget_calls": BUDGET_CALLS_THRESHOLD,
        "budget_chars": BUDGET_CHARS_THRESHOLD,
        "timeout_sec": TIMEOUT_SEC_THRESHOLD,
        "context_max_hops": CONTEXT_MAX_HOPS_THRESHOLD,
        "context_max_chars": CONTEXT_MAX_CHARS_THRESHOLD,
        "context_max_slices": CONTEXT_MAX_SLICES_THRESHOLD,
    }

    board_map: dict[str, Path] = {}
    if cdir.is_dir():
        try:
            for p in cdir.iterdir():
                if p.is_file() and p.suffix == ".json" and not p.name.startswith("."):
                    board_map[p.stem] = p
        except OSError:
            board_map = {}

    transcript_map: dict[str, Path] = {}
    if debate_dir.is_dir():
        try:
            for p in debate_dir.iterdir():
                if p.is_file() and p.suffix == ".jsonl" and not p.name.startswith("."):
                    transcript_map[p.stem] = p
        except OSError:
            transcript_map = {}

    all_keys = sorted(set(board_map) | set(transcript_map))
    if session is not None:
        if session not in board_map and session not in transcript_map:
            return {
                "generated_at": _utc_iso(now_ts),
                "collab_dir": str(cdir),
                "collab_dir_exists": cdir.is_dir(),
                "limit": effective_limit,
                "session_filter": session,
                "session_found": False,
                "thresholds": thresholds,
                "total_sessions": len(all_keys),
                "sessions_scanned": 0,
                "corrupt_boards": 0,
                "corrupt_transcript_lines": 0,
                "total_calls": 0,
                "total_turn_chars": 0,
                "total_context_chars": 0,
                "total_duration_sec": 0.0,
                "totals_by_part": {
                    "initial_packet_chars": 0,
                    "repo_map_chars": 0,
                    "delta_turn_chars": 0,
                    "context_slices_chars": 0,
                    "what_if_risks_chars": 0,
                    "contract_chars": 0,
                    "reasoning_chars": 0,
                },
                "totals_pct": {
                    "initial_packet_chars": 0.0,
                    "repo_map_chars": 0.0,
                    "delta_turn_chars": 0.0,
                    "context_slices_chars": 0.0,
                    "what_if_risks_chars": 0.0,
                    "contract_chars": 0.0,
                    "reasoning_chars": 0.0,
                },
                "largest_part": "none",
                "exit_code": EXIT_DEGRADED,
                "sessions": [],
            }
        target_keys = [session]
    else:
        target_keys = all_keys

    scored: list[tuple[float, str, dict[str, Any]]] = []
    for sk in target_keys:
        ts, row = _summarize_cost_session(sk, board_map.get(sk), transcript_map.get(sk))
        scored.append((ts, sk, row))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    selected = [item[2] for item in scored[:effective_limit]] if session is None else [item[2] for item in scored]

    part_keys = (
        "initial_packet_chars",
        "repo_map_chars",
        "delta_turn_chars",
        "context_slices_chars",
        "what_if_risks_chars",
        "contract_chars",
        "reasoning_chars",
    )
    totals_by_part = {k: sum(int(s["breakdown"][k]) for s in selected) for k in part_keys}
    grand_breakdown = sum(totals_by_part.values())
    totals_pct = {
        k: _finite_float((v / grand_breakdown) * 100.0, 1) if grand_breakdown > 0 else 0.0
        for k, v in totals_by_part.items()
    }
    largest_part = (
        max(totals_by_part.items(), key=lambda kv: (kv[1], kv[0]))[0]
        if grand_breakdown > 0
        else "none"
    )

    corrupt_boards = sum(1 for s in selected if s["board_status"] == "corrupt")
    corrupt_lines = sum(int(s["transcript_corrupt_lines"]) for s in selected)
    any_degraded = any(bool(s.get("degraded")) for s in selected)

    return {
        "generated_at": _utc_iso(now_ts),
        "collab_dir": str(cdir),
        "collab_dir_exists": cdir.is_dir(),
        "limit": effective_limit,
        "session_filter": session,
        "session_found": True if session is not None else None,
        "thresholds": thresholds,
        "total_sessions": len(all_keys),
        "sessions_scanned": len(selected),
        "corrupt_boards": corrupt_boards,
        "corrupt_transcript_lines": corrupt_lines,
        "total_calls": sum(int(s["provider_calls"]) for s in selected),
        "total_turn_chars": sum(int(s["turn_chars"]) for s in selected),
        "total_context_chars": sum(int(s["context_chars"]) for s in selected),
        "total_duration_sec": _finite_float(
            sum(float(s["duration_sec"]) for s in selected if s.get("duration_sec") is not None),
            1,
        ),
        "totals_by_part": totals_by_part,
        "totals_pct": totals_pct,
        "largest_part": largest_part,
        "exit_code": EXIT_DEGRADED if any_degraded else EXIT_OK,
        "sessions": selected,
    }


def format_cost_report(report: dict[str, Any]) -> str:
    """Format cost-report output as a concise plain-text table + breakdown."""
    cdir = str(report.get("collab_dir") or "-")
    if not report.get("collab_dir_exists", True):
        return f"FrostByte Cost Report (read-only)\nCollab dir: {cdir} (exists=False)\nNo collaboration directory found (0 sessions)."
    if report.get("session_filter") and report.get("session_found") is False:
        return f"FrostByte Cost Report (read-only)\nCollab dir: {cdir}\nSession not found: {report['session_filter']}"

    totals = report.get("totals_by_part") or {}
    pcts = report.get("totals_pct") or {}
    lines = [
        "FrostByte Cost Report (read-only)",
        f"Collab dir: {cdir} | showing {report.get('sessions_scanned', 0)}/{report.get('total_sessions', 0)} newest",
        (
            f"Summary: calls={int(report.get('total_calls') or 0)} | "
            f"turn_chars={int(report.get('total_turn_chars') or 0):,} | "
            f"ctx_chars={int(report.get('total_context_chars') or 0):,} | "
            f"dur={_format_duration(report.get('total_duration_sec'))} | "
            f"largest={report.get('largest_part', 'none')} | "
            f"corrupt_boards={report.get('corrupt_boards', 0)}"
        ),
        (
            "Breakdown: "
            f"init_pkt={int(totals.get('initial_packet_chars', 0)):,} ({pcts.get('initial_packet_chars', 0.0)}%), "
            f"repo_map={int(totals.get('repo_map_chars', 0)):,} ({pcts.get('repo_map_chars', 0.0)}%), "
            f"delta={int(totals.get('delta_turn_chars', 0)):,} ({pcts.get('delta_turn_chars', 0.0)}%), "
            f"ctx={int(totals.get('context_slices_chars', 0)):,} ({pcts.get('context_slices_chars', 0.0)}%), "
            f"what_if={int(totals.get('what_if_risks_chars', 0)):,} ({pcts.get('what_if_risks_chars', 0.0)}%), "
            f"contract={int(totals.get('contract_chars', 0)):,} ({pcts.get('contract_chars', 0.0)}%), "
            f"reason={int(totals.get('reasoning_chars', 0)):,} ({pcts.get('reasoning_chars', 0.0)}%)"
        ),
    ]
    sessions = report.get("sessions") or []
    if not sessions:
        lines.append("No sessions recorded.")
        return "\n".join(lines)

    lines.append("Sessions:")
    for s in sessions:
        bd = s.get("breakdown") or {}
        lines.append(
            f"  - {s['session_key']} [{s['status']}] calls={s['provider_calls']} "
            f"turn={s['turn_chars']:,} ctx={s['context_chars']:,} dur={_format_duration(s.get('duration_sec'))} "
            f"largest={s['largest_part']} "
            f"(init={bd.get('initial_packet_chars', 0):,}, map={bd.get('repo_map_chars', 0):,}, "
            f"delta={bd.get('delta_turn_chars', 0):,}, ctx={bd.get('context_slices_chars', 0):,}, "
            f"wi={bd.get('what_if_risks_chars', 0):,}, ctr={bd.get('contract_chars', 0):,}, rsn={bd.get('reasoning_chars', 0):,})"
        )
    return "\n".join(lines)
