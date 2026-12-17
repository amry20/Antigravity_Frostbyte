"""Read-only provider budget summary report across FrostByte debate sessions."""

from __future__ import annotations

from pathlib import Path
import time
from typing import Any

from .collab_blackboard import SESSION_KEY_RE, effective_deadline_at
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

FUSE_CALLS_THRESHOLD = 40
FUSE_CHARS_THRESHOLD = 400000
MAX_TABLE_GOAL_CHARS = 48
MAX_DETAIL_GOAL_CHARS = 160

EXIT_HEALTHY = 0
EXIT_DEGRADED = 1
EXIT_FUSE = 2

_FUSE_STATUSES = frozenset({"fused", "budget_exhausted"})
_DEGRADED_STATUSES = frozenset({"deadlocked", "no_progress", "escalated"})
_ACTIVE_STATUSES = frozenset({"running", "waiting_main", "waiting_provider"})


def validate_session_arg(raw: str | None) -> str | None:
    """Validate --session strictly without normalizing away path traversal."""
    val = str(raw or "").strip()
    if not val or not SESSION_KEY_RE.fullmatch(val):
        return None
    return val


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


def _format_chars(val: int | None) -> str:
    if val is None:
        return "-"
    return f"{val:,}"


def _format_calls(val: int | None) -> str:
    if val is None:
        return "-"
    return str(val)


def _summarize_budget_session(
    session_key: str,
    board_path: Path | None,
    transcript_path: Path | None,
    *,
    now: float | None = None,
) -> tuple[float, dict[str, Any]]:
    now_ts = time.time() if now is None else float(now)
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

    goal_full = ""
    if isinstance(board, dict):
        goal_full = _compact_text(
            board.get("goal_summary") or board.get("primary_goal") or "",
            MAX_DETAIL_GOAL_CHARS,
        )
    elif transcript["valid_turns"]:
        last_turn = transcript["valid_turns"][-1]
        goal_full = _compact_text(last_turn.get("summary") or "", MAX_DETAIL_GOAL_CHARS)
    goal_compact = _compact_text(goal_full, MAX_TABLE_GOAL_CHARS)

    raw_debate = board.get("debate_budget") if isinstance(board, dict) else None
    raw_ctx = board.get("debate_context_budget") if isinstance(board, dict) else None
    debate_populated = isinstance(raw_debate, dict) and len(raw_debate) > 0
    ctx_populated = isinstance(raw_ctx, dict) and len(raw_ctx) > 0
    budget_populated = (board_status == "ok") and (debate_populated or ctx_populated)

    provider_calls: int | None = None
    turn_chars: int | None = None
    context_chars: int | None = None
    total_chars: int | None = None
    tokens_est: int | None = None
    context_slices: int | None = None
    started_at: float | None = None
    deadline_at: float | None = None
    duration_sec: float | None = None

    if budget_populated:
        assert isinstance(board, dict)
        provider_calls = max(0, _safe_int(raw_debate.get("provider_calls"), 0)) if debate_populated else 0
        turn_chars = max(0, _safe_int(raw_debate.get("chars_used"), 0)) if debate_populated else 0
        context_chars = max(0, _safe_int(raw_ctx.get("chars_used"), 0)) if ctx_populated else 0
        total_chars = turn_chars + context_chars
        tokens_est = max(0, _safe_int(raw_debate.get("tokens_est"), 0)) if debate_populated else 0
        context_slices = max(0, _safe_int(raw_ctx.get("slices_used"), 0)) if ctx_populated else 0

        if debate_populated:
            s_val = _safe_float(raw_debate.get("started_at"))
            if s_val is not None and s_val > 0.0:
                started_at = s_val
            d_val = _safe_float(raw_debate.get("deadline_at"))
            if d_val is not None and d_val > 0.0:
                deadline_at = d_val

        if started_at is not None and sort_ts > 0.0:
            duration_sec = round(max(0.0, sort_ts - started_at), 3)

    debate_status = ""
    plan_consensus = ""
    consensus = ""
    outcome_reason = ""
    last_error = ""
    if isinstance(board, dict):
        debate_status = str(board.get("debate_status") or "").strip().lower()
        plan_consensus = str(board.get("plan_consensus") or "").strip().lower()
        consensus = str(board.get("consensus") or "").strip().lower()
        outcome_reason = str(board.get("debate_outcome_reason") or "").strip().lower()
        last_error = str(board.get("debate_last_error") or "").strip()

    if board_status == "corrupt":
        final_status = "corrupt_board"
    elif board_status == "missing":
        if transcript["corrupt_lines"] > 0 and transcript["valid_count"] == 0:
            final_status = "corrupt_transcript"
        else:
            final_status = "transcript_only"
    elif debate_status in _FUSE_STATUSES or debate_status in _DEGRADED_STATUSES or debate_status == "converged":
        final_status = debate_status
    elif plan_consensus == "rejected":
        final_status = "rejected"
    elif debate_status and debate_status != "idle":
        final_status = debate_status
    elif plan_consensus and plan_consensus != "none":
        final_status = plan_consensus
    elif consensus and consensus != "none":
        final_status = consensus
    elif outcome_reason:
        final_status = outcome_reason
    else:
        final_status = "idle"

    fuse_reasons: list[str] = []
    if provider_calls is not None and provider_calls >= FUSE_CALLS_THRESHOLD:
        fuse_reasons.append(f"calls>={FUSE_CALLS_THRESHOLD}")
    if (turn_chars is not None and turn_chars >= FUSE_CHARS_THRESHOLD) or (
        total_chars is not None and total_chars >= FUSE_CHARS_THRESHOLD
    ):
        fuse_reasons.append(f"chars>={FUSE_CHARS_THRESHOLD}")

    if board_status == "ok":
        assert isinstance(board, dict)
        eff_deadline = effective_deadline_at(board, now=now_ts)
        deadline_hit = (
            "deadline" in outcome_reason
            or (debate_status in _ACTIVE_STATUSES and eff_deadline > 0.0 and now_ts > eff_deadline)
            or (
                debate_status == "fused"
                and deadline_at is not None
                and deadline_at > 0.0
                and sort_ts > deadline_at
            )
        )
        if deadline_hit:
            fuse_reasons.append("deadline")
        if debate_status == "fused" and "deadline" not in fuse_reasons:
            fuse_reasons.append("status=fused")
        if debate_status == "budget_exhausted":
            fuse_reasons.append("status=budget_exhausted")

    raw_gov = board.get("cost_governor") if isinstance(board, dict) else None
    gov_snapshot: dict[str, Any] | None = None
    if isinstance(raw_gov, dict) and raw_gov.get("initialized"):
        gov_calls = max(0, _safe_int(raw_gov.get("calls_used"), 0))
        gov_chars = max(0, _safe_int(raw_gov.get("chars_used"), 0))
        gov_calls_lim = max(1, _safe_int(raw_gov.get("calls_limit"), FUSE_CALLS_THRESHOLD))
        gov_chars_lim = max(1, _safe_int(raw_gov.get("chars_limit"), FUSE_CHARS_THRESHOLD))
        gov_status = str(raw_gov.get("status") or "healthy").strip().lower()
        gov_snapshot = {
            "calls_used": gov_calls,
            "calls_limit": gov_calls_lim,
            "calls_remaining": max(0, gov_calls_lim - gov_calls),
            "chars_used": gov_chars,
            "chars_limit": gov_chars_lim,
            "chars_remaining": max(0, gov_chars_lim - gov_chars),
            "status": gov_status,
            "exit_code": _safe_int(raw_gov.get("exit_code"), EXIT_HEALTHY),
            "exhausted_reason": str(raw_gov.get("exhausted_reason") or ""),
            "phases": dict(raw_gov.get("phases") or {}),
            "models": dict(raw_gov.get("models") or {}),
        }
        if gov_status in ("exhausted", "budget_exhausted") and "cost_governor_exhausted" not in fuse_reasons:
            fuse_reasons.append("cost_governor_exhausted")

    fuse_hit = len(fuse_reasons) > 0

    degraded_reasons: list[str] = []
    if board_status == "corrupt":
        degraded_reasons.append("corrupt_board")
    elif board_status == "missing":
        degraded_reasons.append("corrupt_transcript" if final_status == "corrupt_transcript" else "transcript_only")
    if transcript["corrupt_lines"] > 0:
        degraded_reasons.append("corrupt_transcript_lines")
    if transcript["read_error"]:
        degraded_reasons.append("transcript_read_error")
    if board_status == "ok":
        assert isinstance(board, dict)
        if debate_status in _DEGRADED_STATUSES:
            degraded_reasons.append(f"status={debate_status}")
        if plan_consensus == "rejected":
            degraded_reasons.append("plan_rejected")
        if bool(board.get("escalation_flag")):
            degraded_reasons.append("escalation_flag")
        if last_error:
            degraded_reasons.append("debate_last_error")
        if bool(board.get("debate_relay_degraded")) or str(board.get("debate_preflight") or "").strip().lower() == "failed":
            degraded_reasons.append("relay_degraded")

    degraded = len(degraded_reasons) > 0

    if fuse_hit:
        state = "fused"
    elif degraded:
        state = "degraded"
    elif final_status in ("converged", "approved"):
        state = "healthy"
    else:
        state = "active" if debate_status in _ACTIVE_STATUSES else "idle"

    raw_exp = board.get("expansion_budget") if isinstance(board, dict) else None
    exp_calls: int | None = None
    exp_chars: int | None = None
    if isinstance(raw_exp, dict) and (raw_exp.get("calls") or raw_exp.get("chars")):
        exp_calls = max(0, _safe_int(raw_exp.get("calls"), 0))
        exp_chars = max(0, _safe_int(raw_exp.get("chars"), 0))

    entry: dict[str, Any] = {
        "session_key": session_key,
        "state": state,
        "final_status": final_status,
        "goal": goal_compact,
        "goal_full": goal_full,
        "fuse_hit": fuse_hit,
        "fuse_reasons": fuse_reasons,
        "degraded": degraded,
        "degraded_reasons": degraded_reasons,
        "budget_populated": budget_populated,
        "provider_calls": provider_calls,
        "turn_chars": turn_chars,
        "context_chars": context_chars,
        "total_chars": total_chars,
        "tokens_est": tokens_est,
        "context_slices": context_slices,
        "expansion_calls": exp_calls,
        "expansion_chars": exp_chars,
        "duration_sec": duration_sec,
        "started_at": started_at,
        "started_at_iso": _utc_iso(started_at) if started_at is not None else "",
        "deadline_at": deadline_at,
        "deadline_at_iso": _utc_iso(deadline_at) if deadline_at is not None else "",
        "updated_at": sort_ts if sort_ts > 0.0 else None,
        "updated_at_iso": updated_at_iso,
        "board_present": board_present,
        "board_status": board_status,
        "board_error": board_error,
        "transcript_present": transcript["present"],
        "transcript_turns": transcript["valid_count"],
        "corrupt_transcript_lines": transcript["corrupt_lines"],
        "transcript_error": transcript["read_error"],
        "debate_outcome_reason": outcome_reason,
        "debate_last_error": last_error,
        "cost_governor": gov_snapshot,
    }
    return sort_ts, entry


def _compute_exit_code(sessions: list[dict[str, Any]]) -> int:
    if any(bool(s.get("fuse_hit")) for s in sessions):
        return EXIT_FUSE
    if any(bool(s.get("degraded")) for s in sessions):
        return EXIT_DEGRADED
    return EXIT_HEALTHY


def build_budget_report(
    *,
    base_dir: Path | str | None = None,
    limit: int = DEFAULT_LIMIT,
    session: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Scan persisted collab boards & transcripts (strictly read-only) and summarize budget usage."""
    cdir = _resolve_collab_dir_readonly(base_dir)
    effective_limit = max(1, int(limit))
    thresholds = {
        "fuse_calls": FUSE_CALLS_THRESHOLD,
        "fuse_chars": FUSE_CHARS_THRESHOLD,
    }

    if not cdir.is_dir():
        return {
            "generated_at": _utc_iso(now),
            "collab_dir": str(cdir),
            "collab_dir_exists": False,
            "limit": effective_limit,
            "session_filter": session,
            "session_found": False if session else None,
            "thresholds": thresholds,
            "total_sessions": 0,
            "returned_sessions": 0,
            "exit_code": EXIT_HEALTHY,
            "summary": {
                "healthy": 0,
                "degraded": 0,
                "fused": 0,
                "unpopulated_budget": 0,
                "total_provider_calls": 0,
                "total_chars": 0,
            },
            "sessions": [],
        }

    board_map: dict[str, Path] = {}
    try:
        for p in cdir.iterdir():
            if p.is_file() and p.suffix == ".json" and not p.name.startswith("."):
                board_map[p.stem] = p
    except OSError:
        board_map = {}

    transcript_map: dict[str, Path] = {}
    debate_dir = cdir / "debate"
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
                "generated_at": _utc_iso(now),
                "collab_dir": str(cdir),
                "collab_dir_exists": True,
                "limit": effective_limit,
                "session_filter": session,
                "session_found": False,
                "thresholds": thresholds,
                "total_sessions": len(all_keys),
                "returned_sessions": 0,
                "exit_code": EXIT_HEALTHY,
                "summary": {
                    "healthy": 0,
                    "degraded": 0,
                    "fused": 0,
                    "unpopulated_budget": 0,
                    "total_provider_calls": 0,
                    "total_chars": 0,
                },
                "sessions": [],
            }
        target_keys = [session]
    else:
        target_keys = all_keys

    scored: list[tuple[float, str, dict[str, Any]]] = []
    for sk in target_keys:
        sort_ts, entry = _summarize_budget_session(
            sk,
            board_map.get(sk),
            transcript_map.get(sk),
            now=now,
        )
        scored.append((sort_ts, sk, entry))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    selected = [item[2] for item in scored[:effective_limit]] if session is None else [item[2] for item in scored]

    fused_cnt = sum(1 for s in selected if s.get("fuse_hit"))
    degraded_cnt = sum(1 for s in selected if s.get("degraded") and not s.get("fuse_hit"))
    healthy_cnt = sum(1 for s in selected if not s.get("fuse_hit") and not s.get("degraded"))
    unpop_cnt = sum(1 for s in selected if not s.get("budget_populated"))
    total_calls = sum(int(s["provider_calls"]) for s in selected if s.get("provider_calls") is not None)
    total_chars = sum(int(s["total_chars"]) for s in selected if s.get("total_chars") is not None)

    return {
        "generated_at": _utc_iso(now),
        "collab_dir": str(cdir),
        "collab_dir_exists": True,
        "limit": effective_limit,
        "session_filter": session,
        "session_found": True if session is not None else None,
        "thresholds": thresholds,
        "total_sessions": len(all_keys),
        "returned_sessions": len(selected),
        "exit_code": _compute_exit_code(selected),
        "summary": {
            "healthy": healthy_cnt,
            "degraded": degraded_cnt,
            "fused": fused_cnt,
            "unpopulated_budget": unpop_cnt,
            "total_provider_calls": total_calls,
            "total_chars": total_chars,
        },
        "sessions": selected,
    }


def _format_session_detail(s: dict[str, Any], *, cdir: str) -> str:
    sk = str(s.get("session_key") or "unknown")
    flags: list[str] = []
    if s.get("fuse_hit"):
        flags.append(f"FUSE({','.join(s.get('fuse_reasons') or [])})")
    if s.get("degraded"):
        flags.append(f"DEGRADED({','.join(s.get('degraded_reasons') or [])})")
    flag_str = " ".join(flags) if flags else "OK"

    if s.get("provider_calls") is not None:
        calls_pct = (float(s["provider_calls"]) / float(FUSE_CALLS_THRESHOLD)) * 100.0
        calls_str = f"{s['provider_calls']}/{FUSE_CALLS_THRESHOLD} ({calls_pct:.1f}%)"
    else:
        calls_str = "unpopulated"
    if s.get("total_chars") is not None:
        chars_pct = (float(s["total_chars"]) / float(FUSE_CHARS_THRESHOLD)) * 100.0
        chars_str = (
            f"{s['total_chars']:,}/{FUSE_CHARS_THRESHOLD:,} ({chars_pct:.1f}%) "
            f"[turn={s['turn_chars']:,}, ctx={s['context_chars']:,}]"
        )
    else:
        chars_str = "unpopulated"

    lines = [
        f"FrostByte Budget Detail | session={sk} | dir={cdir}",
        f"Status: {s.get('final_status', 'unknown')} | Flags: {flag_str}",
        f"Goal: {s.get('goal_full') or '(no goal)'}",
        f"Provider Calls: {calls_str}",
        f"Total Chars: {chars_str}",
        f"Context Slices: {s['context_slices'] if s.get('context_slices') is not None else '-'} | Tokens Est: {s['tokens_est'] if s.get('tokens_est') is not None else '-'}",
        f"Duration: {_format_duration(s.get('duration_sec'))} | Started: {s.get('started_at_iso') or '-'} | Updated: {s.get('updated_at_iso') or '-'}",
        f"Board: {s.get('board_status')} | Transcript: {'present' if s.get('transcript_present') else 'missing'} (turns={s.get('transcript_turns', 0)}, corrupt_lines={s.get('corrupt_transcript_lines', 0)})",
    ]
    if s.get("expansion_calls") is not None or s.get("expansion_chars") is not None:
        lines.append(
            f"Expansion Budget (isolated): calls={s.get('expansion_calls') or 0} chars={int(s.get('expansion_chars') or 0):,}"
        )
    if s.get("deadline_at_iso"):
        lines.append(f"Deadline: {s['deadline_at_iso']}")
    if s.get("debate_outcome_reason"):
        lines.append(f"Outcome Reason: {s['debate_outcome_reason']}")
    if s.get("debate_last_error"):
        lines.append(f"Last Error: {s['debate_last_error']}")
    if s.get("board_error"):
        lines.append(f"Board Error: {s['board_error']}")
    return "\n".join(lines)


def format_budget_report(report: dict[str, Any]) -> str:
    """Format a compact table (or single-session detail) from `build_budget_report`."""
    cdir = str(report.get("collab_dir") or "")
    if not report.get("collab_dir_exists"):
        return (
            f"FrostByte Budget Report (dir={cdir})\n"
            "No collaboration directory found (0 sessions)."
        )

    session_filter = report.get("session_filter")
    sessions = report.get("sessions") if isinstance(report.get("sessions"), list) else []
    if session_filter is not None:
        if not report.get("session_found") or not sessions:
            return (
                f"FrostByte Budget Report (dir={cdir})\n"
                f"Session '{session_filter}' not found."
            )
        return _format_session_detail(sessions[0], cdir=cdir)

    total = int(report.get("total_sessions") or 0)
    shown = int(report.get("returned_sessions") or 0)
    summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
    lines = [
        f"FrostByte Budget Report | dir={cdir} | showing {shown}/{total} newest",
        (
            f"Summary: healthy={summary.get('healthy', 0)} "
            f"degraded={summary.get('degraded', 0)} "
            f"fused={summary.get('fused', 0)} "
            f"unpopulated={summary.get('unpopulated_budget', 0)} | "
            f"calls={summary.get('total_provider_calls', 0)} "
            f"chars={int(summary.get('total_chars', 0)):,}"
        ),
    ]
    if not sessions:
        lines.append("No debate sessions recorded.")
        return "\n".join(lines)

    rows: list[tuple[str, str, str, str, str, str, str]] = []
    for s in sessions:
        sk = str(s.get("session_key") or "unknown")
        status = str(s.get("final_status") or "unknown")
        flags: list[str] = []
        if s.get("fuse_hit"):
            flags.append("FUSE")
        if s.get("degraded"):
            flags.append("DEGRADED")
        flag_str = ",".join(flags) if flags else "-"
        calls_str = _format_calls(s.get("provider_calls"))
        if s.get("total_chars") is not None:
            chars_str = f"{_format_chars(s.get('total_chars'))} ({_format_chars(s.get('turn_chars'))}+{_format_chars(s.get('context_chars'))})"
        else:
            chars_str = "-"
        dur_str = _format_duration(s.get("duration_sec"))
        goal = str(s.get("goal") or "").strip() or "(no goal)"
        rows.append((sk, status, flag_str, calls_str, chars_str, dur_str, goal))

    headers = ("SESSION", "STATUS", "FLAGS", "CALLS", "CHARS(T+C)", "DUR", "GOAL")
    widths = [len(h) for h in headers]
    for r in rows:
        for i in range(6):
            widths[i] = max(widths[i], len(r[i]))

    def _fmt_row(r: tuple[str, str, str, str, str, str, str]) -> str:
        return (
            f"{r[0]:<{widths[0]}}  {r[1]:<{widths[1]}}  {r[2]:<{widths[2]}}  "
            f"{r[3]:>{widths[3]}}  {r[4]:>{widths[4]}}  {r[5]:>{widths[5]}}  {r[6]}"
        )

    lines.append(_fmt_row(headers))
    lines.append("-" * min(120, sum(widths[:6]) + 12 + 12))
    for r in rows:
        lines.append(_fmt_row(r))
    return "\n".join(lines)
