"""Read-only collaboration session health report for FrostByte."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import time
from typing import Any

from .collab_blackboard import (
    DEBATE_CLOSED_OBJECTION_STATUSES,
    _normalize_debate_actor,
)

DEFAULT_LIMIT = 10
MAX_GOAL_CHARS = 100
_DEGRADED_DEBATE_STATUSES = frozenset({"deadlocked", "no_progress", "budget_exhausted", "escalated"})


def _utc_iso(ts: float | None = None) -> str:
    val = time.time() if ts is None else float(ts)
    return datetime.fromtimestamp(val, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_collab_dir_readonly(base_dir: Path | str | None = None) -> Path:
    if base_dir is not None:
        return Path(base_dir).expanduser().resolve()
    env_dir = (os.environ.get("FROSTBYTE_COLLAB_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if os.name == "nt":
        local = (os.environ.get("LOCALAPPDATA") or "").strip()
        if local:
            return (Path(local) / "frostbyte" / "collab").resolve()
    xdg = (os.environ.get("XDG_DATA_HOME") or "").strip()
    if xdg:
        return (Path(xdg) / "frostbyte" / "collab").resolve()
    return (Path.home() / ".local" / "share" / "frostbyte" / "collab").resolve()


def _compact_text(raw: Any, max_chars: int = MAX_GOAL_CHARS) -> str:
    text = " ".join(str(raw or "").split())
    if len(text) <= max_chars:
        return text
    return text[: max(1, max_chars - 1)].rstrip() + "…"


def _safe_int(raw: Any, default: int = 0) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _safe_float(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
        return val if math.isfinite(val) else None
    except (TypeError, ValueError):
        return None


def _reject_non_finite(constant: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {constant}")


def _read_json_safe(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, None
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


def _read_transcript_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {
            "present": False,
            "valid_turns": [],
            "valid_count": 0,
            "corrupt_lines": 0,
            "read_error": None,
        }
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {
            "present": True,
            "valid_turns": [],
            "valid_count": 0,
            "corrupt_lines": 0,
            "read_error": f"read_error: {exc}",
        }
    valid_turns: list[dict[str, Any]] = []
    corrupt_lines = 0
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            corrupt_lines += 1
            continue
        if isinstance(obj, dict):
            valid_turns.append(obj)
        else:
            corrupt_lines += 1
    return {
        "present": True,
        "valid_turns": valid_turns,
        "valid_count": len(valid_turns),
        "corrupt_lines": corrupt_lines,
        "read_error": None,
    }


def _extract_hanging_claims(
    board: dict[str, Any] | None,
    transcript_turns: list[dict[str, Any]],
) -> dict[str, Any]:
    open_objections: list[dict[str, str]] = []
    unverified_claims: list[dict[str, str]] = []
    seen_unverified: set[tuple[str, str]] = set()

    if isinstance(board, dict):
        raw_obs = board.get("plan_open_objections")
        if isinstance(raw_obs, list):
            for ob in raw_obs:
                if not isinstance(ob, dict):
                    continue
                status = str(ob.get("status") or "open").strip().lower()
                if status in DEBATE_CLOSED_OBJECTION_STATUSES:
                    continue
                open_objections.append(
                    {
                        "id": str(ob.get("id") or "").strip(),
                        "severity": str(ob.get("severity") or "").strip().lower(),
                        "status": status,
                        "claim": _compact_text(ob.get("claim") or "", 140),
                        "raised_by": str(ob.get("raised_by") or "").strip(),
                    }
                )

        raw_unv = board.get("debate_unverified_claims")
        if isinstance(raw_unv, dict):
            for actor_key, claims in raw_unv.items():
                actor = _normalize_debate_actor(actor_key)
                if not isinstance(claims, list):
                    continue
                for claim in claims:
                    text = _compact_text(claim, 140)
                    if not text:
                        continue
                    pair = (actor, text)
                    if pair not in seen_unverified:
                        seen_unverified.add(pair)
                        unverified_claims.append({"actor": actor, "claim": text})
        source = "board"
        known = True
    elif transcript_turns:
        latest_by_actor: dict[str, list[str]] = {}
        for turn in transcript_turns:
            actor = _normalize_debate_actor(turn.get("actor") or turn.get("role") or "")
            if not actor:
                continue
            raw_claims = turn.get("unverified_claims")
            if isinstance(raw_claims, list):
                latest_by_actor[actor] = [
                    _compact_text(c, 140) for c in raw_claims if str(c or "").strip()
                ]
        for actor, claims in latest_by_actor.items():
            for text in claims:
                pair = (actor, text)
                if pair not in seen_unverified:
                    seen_unverified.add(pair)
                    unverified_claims.append({"actor": actor, "claim": text})
        source = "transcript_fallback"
        known = True
    else:
        source = "unavailable"
        known = False

    return {
        "known": known,
        "source": source,
        "open_objections": open_objections,
        "unverified_claims": unverified_claims,
        "open_objections_count": len(open_objections) if known else None,
        "unverified_claims_count": len(unverified_claims) if known else None,
        "total_count": (len(open_objections) + len(unverified_claims)) if known else None,
    }


def _extract_budget(board: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(board, dict):
        return {
            "known": False,
            "provider_calls": None,
            "chars_used": None,
            "deadline_at": None,
        }
    raw_budget = board.get("debate_budget")
    if not isinstance(raw_budget, dict):
        return {
            "known": True,
            "provider_calls": 0,
            "chars_used": 0,
            "deadline_at": None,
        }
    return {
        "known": True,
        "provider_calls": max(0, _safe_int(raw_budget.get("provider_calls"), 0)),
        "chars_used": max(0, _safe_int(raw_budget.get("chars_used"), 0)),
        "deadline_at": _safe_float(raw_budget.get("deadline_at")),
    }


def _classify_session(
    *,
    board: dict[str, Any] | None,
    board_status: str,
    transcript: dict[str, Any],
    hanging_claims: dict[str, Any],
) -> tuple[str, str]:
    """Return (health, final_status) deterministically."""
    if board_status == "corrupt":
        return "corrupt", "corrupt_board"
    if board_status == "missing":
        if transcript["corrupt_lines"] > 0 and transcript["valid_count"] == 0:
            return "corrupt", "corrupt_transcript"
        return "degraded", "transcript_only"

    assert isinstance(board, dict)
    debate_status = str(board.get("debate_status") or "").strip().lower()
    plan_consensus = str(board.get("plan_consensus") or "").strip().lower()
    consensus = str(board.get("consensus") or "").strip().lower()
    outcome_reason = str(board.get("debate_outcome_reason") or "").strip().lower()
    last_error = str(board.get("debate_last_error") or "").strip()
    escalation_flag = bool(board.get("escalation_flag"))

    if debate_status and debate_status != "idle":
        final_status = debate_status
    elif plan_consensus and plan_consensus != "none":
        final_status = plan_consensus
    elif consensus and consensus != "none":
        final_status = consensus
    elif outcome_reason:
        final_status = outcome_reason
    else:
        final_status = "idle"

    if (
        transcript["corrupt_lines"] > 0
        or transcript["read_error"]
        or escalation_flag
        or debate_status in _DEGRADED_DEBATE_STATUSES
        or bool(last_error)
    ):
        return "degraded", final_status

    total_hanging = hanging_claims.get("total_count") or 0
    if debate_status == "converged" or plan_consensus == "approved":
        if total_hanging == 0:
            return "healthy", final_status
        return "degraded", final_status

    return "in_progress", final_status


def _summarize_session(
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

    # Determine sort timestamp (newest first) without fabricating values.
    sort_ts = 0.0
    if isinstance(board, dict):
        ts_val = _safe_float(board.get("updated_at"))
        if ts_val and ts_val > 0.0:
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

    goal = ""
    if isinstance(board, dict):
        goal = _compact_text(board.get("goal_summary") or board.get("primary_goal") or "", MAX_GOAL_CHARS)
    elif transcript["valid_turns"]:
        last_turn = transcript["valid_turns"][-1]
        goal = _compact_text(last_turn.get("summary") or "", MAX_GOAL_CHARS)

    board_turns: int | None = None
    if isinstance(board, dict):
        t_idx = max(0, _safe_int(board.get("debate_turn_index"), 0))
        log_len = len(board.get("plan_debate_log")) if isinstance(board.get("plan_debate_log"), list) else 0
        recent_len = len(board.get("recent_turns")) if isinstance(board.get("recent_turns"), list) else 0
        board_turns = max(t_idx, log_len, recent_len)

    if board_status == "ok" and board_turns is not None:
        turns_recorded: int | None = max(board_turns, transcript["valid_count"])
    elif transcript["present"]:
        turns_recorded = transcript["valid_count"]
    else:
        turns_recorded = None

    hanging_claims = _extract_hanging_claims(board, transcript["valid_turns"])
    budget = _extract_budget(board)
    health, final_status = _classify_session(
        board=board,
        board_status=board_status,
        transcript=transcript,
        hanging_claims=hanging_claims,
    )

    entry: dict[str, Any] = {
        "session_key": session_key,
        "health": health,
        "final_status": final_status,
        "goal": goal,
        "updated_at": sort_ts if sort_ts > 0.0 else None,
        "updated_at_iso": updated_at_iso,
        "board_present": board_present,
        "board_status": board_status,
        "board_error": board_error,
        "transcript_present": transcript["present"],
        "turns_recorded": turns_recorded,
        "board_turns": board_turns,
        "transcript_turns": transcript["valid_count"],
        "corrupt_transcript_lines": transcript["corrupt_lines"],
        "transcript_error": transcript["read_error"],
        "hanging_claims": hanging_claims,
        "budget": budget,
    }
    if isinstance(board, dict):
        entry["plan_consensus"] = str(board.get("plan_consensus") or "none")
        entry["debate_status"] = str(board.get("debate_status") or "idle")
        if board.get("debate_last_error"):
            entry["debate_last_error"] = str(board.get("debate_last_error"))
    return sort_ts, entry


def build_collab_report(
    *,
    base_dir: Path | str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    """Build a strictly read-only health summary of recent collaboration sessions."""
    cdir = _resolve_collab_dir_readonly(base_dir)
    effective_limit = max(1, int(limit))
    if not cdir.is_dir():
        return {
            "generated_at": _utc_iso(),
            "collab_dir": str(cdir),
            "collab_dir_exists": False,
            "limit": effective_limit,
            "total_sessions": 0,
            "returned_sessions": 0,
            "summary": {
                "healthy": 0,
                "in_progress": 0,
                "degraded": 0,
                "corrupt": 0,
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
    scored: list[tuple[float, str, dict[str, Any]]] = []
    for sk in all_keys:
        sort_ts, entry = _summarize_session(sk, board_map.get(sk), transcript_map.get(sk))
        scored.append((sort_ts, sk, entry))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    all_entries = [item[2] for item in scored]
    selected = all_entries[:effective_limit]

    counts = {"healthy": 0, "in_progress": 0, "degraded": 0, "corrupt": 0}
    for item in all_entries:
        h = item.get("health")
        if h in counts:
            counts[h] += 1

    return {
        "generated_at": _utc_iso(),
        "collab_dir": str(cdir),
        "collab_dir_exists": True,
        "limit": effective_limit,
        "total_sessions": len(all_entries),
        "returned_sessions": len(selected),
        "summary": counts,
        "sessions": selected,
    }


def format_collab_report(report: dict[str, Any]) -> str:
    """Format a compact, human-readable text report from `build_collab_report`."""
    cdir = str(report.get("collab_dir") or "")
    if not report.get("collab_dir_exists"):
        return (
            f"FrostByte Collab Report (dir={cdir})\n"
            "No collaboration directory found (0 sessions)."
        )

    total = int(report.get("total_sessions") or 0)
    shown = int(report.get("returned_sessions") or 0)
    summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
    lines = [
        f"FrostByte Collab Report | dir={cdir} | showing {shown}/{total} newest",
        (
            f"Health: healthy={summary.get('healthy', 0)} "
            f"in_progress={summary.get('in_progress', 0)} "
            f"degraded={summary.get('degraded', 0)} "
            f"corrupt={summary.get('corrupt', 0)}"
        ),
    ]
    sessions = report.get("sessions") if isinstance(report.get("sessions"), list) else []
    if not sessions:
        lines.append("No collaboration sessions recorded.")
        return "\n".join(lines)

    for s in sessions:
        sk = str(s.get("session_key") or "unknown")
        health = str(s.get("health") or "unknown").upper()
        status = str(s.get("final_status") or "unknown")
        goal = str(s.get("goal") or "").strip() or "(no goal)"
        turns = s.get("turns_recorded")
        turns_str = str(turns) if turns is not None else "unknown"
        if not s.get("transcript_present"):
            turns_detail = f"{turns_str} (no transcript)"
        elif int(s.get("corrupt_transcript_lines") or 0) > 0:
            turns_detail = f"{turns_str} ({s.get('corrupt_transcript_lines')} corrupt jsonl lines)"
        else:
            turns_detail = turns_str

        hc = s.get("hanging_claims") if isinstance(s.get("hanging_claims"), dict) else {}
        if not hc.get("known"):
            claims_str = "unknown"
        else:
            ob_cnt = int(hc.get("open_objections_count") or 0)
            unv_cnt = int(hc.get("unverified_claims_count") or 0)
            claims_str = f"{ob_cnt + unv_cnt} (obj={ob_cnt}, unverified={unv_cnt})"

        budget = s.get("budget") if isinstance(s.get("budget"), dict) else {}
        if not budget.get("known"):
            budget_str = "unknown"
        else:
            budget_str = f"{budget.get('provider_calls', 0)} calls / {budget.get('chars_used', 0)} chars"

        updated = str(s.get("updated_at_iso") or "unknown")
        lines.append(
            f"- [{health}] {sk} | status={status} | turns={turns_detail} | "
            f"claims={claims_str} | budget={budget_str} | updated={updated}"
        )
        lines.append(f"  goal: {goal}")
        if s.get("board_error"):
            lines.append(f"  board_error: {s.get('board_error')}")
        if hc.get("known") and (hc.get("open_objections") or hc.get("unverified_claims")):
            for ob in (hc.get("open_objections") or [])[:3]:
                lines.append(
                    f"  hanging_obj: {ob.get('id') or '?'} [{ob.get('severity') or '?'}] "
                    f"{ob.get('claim') or ''}"
                )
            for uc in (hc.get("unverified_claims") or [])[:3]:
                lines.append(f"  unverified[{uc.get('actor') or '?'}]: {uc.get('claim') or ''}")

    return "\n".join(lines)
