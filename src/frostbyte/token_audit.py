"""Read-only token/char consumption audit across FrostByte collab boards and Web Relay logs."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
from typing import Any

from .collab_blackboard import SESSION_KEY_RE, format_debate_packet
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
from .relay_audit import _resolve_relay_dir_readonly

_FB_SID_RE = re.compile(r"\bfb_sid=([A-Za-z0-9_.:-]+)")
_FB_DEBATE_RE = re.compile(r"\[fb-debate\s+([A-Za-z0-9_.:-]+)\]")
_PLAN_HASH_RE = re.compile(r"\bplan_hash=([A-Za-z0-9_.:-]+)")

EXIT_OK = 0
EXIT_INVALID_ARGS = 2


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


def _json_len(value: Any) -> int:
    if not value:
        return 0
    try:
        return len(json.dumps(value, ensure_ascii=False))
    except (TypeError, ValueError):
        return len(str(value))


def _classify_relay_prompt(prompt: str, purpose: str) -> str:
    p = str(prompt or "")
    pur = str(purpose or "").strip().lower()
    head = p.lstrip()[:200]
    if head.startswith("[FrostByte Debate | DELTA turn") or "| DELTA turn |" in head:
        return "delta_turn"
    if head.startswith("[Local Context Broker hop"):
        return "context_broker_hop"
    if head.startswith("You are the Web Relay") or (
        "Repo Map (" in p and "[FrostByte Debate Packet" in p and "DELTA turn" not in head
    ):
        return "initial_packet"
    if pur in ("plan", "debate", ""):
        if "[FrostByte Debate Packet" in p:
            return "initial_packet"
    return "other_relay"


def _scan_relay_tasks_readonly(
    relay_dir: Path,
    *,
    limit: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    """Read Web Relay tasks/*.json without mutating anything. Returns (tasks, corrupt_count)."""
    tasks_dir = relay_dir / "tasks"
    if not tasks_dir.is_dir():
        return [], 0
    entries: list[tuple[float, Path]] = []
    try:
        with os.scandir(tasks_dir) as it:
            for de in it:
                name = de.name
                if not name.endswith(".json") or name.startswith(".") or not de.is_file():
                    continue
                try:
                    mtime = float(de.stat().st_mtime)
                except OSError:
                    continue
                entries.append((mtime, Path(de.path)))
    except OSError:
        return [], 0
    entries.sort(key=lambda item: item[0], reverse=True)
    if limit > 0:
        entries = entries[:limit]
    tasks: list[dict[str, Any]] = []
    corrupt = 0
    for mtime, path in entries:
        data, err = _read_json_safe(path)
        if data is None:
            corrupt += 1
            continue
        prompt = str(data.get("prompt") or "")
        text = str(data.get("text") or "")
        thoughts = str(data.get("thoughts") or "")
        purpose = str(data.get("purpose") or "").strip()
        m_sid = _FB_SID_RE.search(prompt) or _FB_DEBATE_RE.search(prompt)
        m_ph = _PLAN_HASH_RE.search(prompt)
        tasks.append(
            {
                "task_id": str(data.get("task_id") or path.stem),
                "purpose": purpose,
                "model": str(data.get("model") or ""),
                "status": str(data.get("status") or ""),
                "relay_id": str(data.get("relay_id") or ""),
                "created_at": _safe_float(data.get("created_at")) or mtime,
                "fb_sid": m_sid.group(1) if m_sid else "",
                "plan_hash": (m_ph.group(1) if m_ph and m_ph.group(1) != "n/a" else ""),
                "kind": _classify_relay_prompt(prompt, purpose),
                "prompt_chars": len(prompt),
                "output_chars": len(text),
                "thoughts_chars": len(thoughts),
            }
        )
    return tasks, corrupt


def _match_session_tasks(
    session_key: str,
    board: dict[str, Any] | None,
    all_tasks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    plan_hash = str((board or {}).get("plan_hash") or "").strip()
    if plan_hash == "n/a":
        plan_hash = ""
    sidecar_sid = str((board or {}).get("debate_sidecar_session_id") or "").strip()
    board_relay_id = sidecar_sid.split(":", 1)[0] if ":" in sidecar_sid else sidecar_sid
    reneg_relay_id = str((board or {}).get("reneg_relay_id") or "").strip()
    relay_ids = {r for r in (board_relay_id, reneg_relay_id) if r}
    budget = (board or {}).get("debate_budget") if isinstance((board or {}).get("debate_budget"), dict) else {}
    started_at = _safe_float(budget.get("started_at"))
    updated_at = _safe_float((board or {}).get("updated_at"))

    matched: list[dict[str, Any]] = []
    for t in all_tasks:
        if t["fb_sid"] == session_key:
            matched.append(t)
            continue
        if plan_hash and t["plan_hash"] == plan_hash:
            matched.append(t)
            continue
        if relay_ids and t["relay_id"] in relay_ids and t["kind"] != "other_relay":
            if started_at is not None and updated_at is not None:
                if (started_at - 30.0) <= float(t["created_at"]) <= (updated_at + 600.0):
                    matched.append(t)
                    continue
            elif started_at is None:
                matched.append(t)
    return matched


def _summarize_session_tokens(
    session_key: str,
    board_path: Path | None,
    transcript_path: Path | None,
    all_tasks: list[dict[str, Any]],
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

    missing_fields: list[str] = []
    if isinstance(board, dict):
        for req in ("debate_budget", "debate_context_budget", "debate_repo_map", "plan_debate_log"):
            if req not in board:
                missing_fields.append(req)

    turns: list[dict[str, Any]] = list(transcript.get("valid_turns") or [])
    if not turns and isinstance(board, dict) and isinstance(board.get("plan_debate_log"), list):
        turns = [x for x in board.get("plan_debate_log") or [] if isinstance(x, dict)]
    turns_count = len(turns)

    matched_tasks = _match_session_tasks(session_key, board, all_tasks)
    initial_packet_relay_chars = sum(t["prompt_chars"] for t in matched_tasks if t["kind"] == "initial_packet")
    delta_turn_chars = sum(t["prompt_chars"] for t in matched_tasks if t["kind"] == "delta_turn")
    broker_hop_prompt_chars = sum(t["prompt_chars"] for t in matched_tasks if t["kind"] == "context_broker_hop")

    board_packet_estimate_chars = 0
    if isinstance(board, dict):
        repo_map_chars = len(str(board.get("debate_repo_map") or ""))
        try:
            packet_chars = len(format_debate_packet(board))
        except Exception:
            packet_chars = 0
        board_packet_estimate_chars = repo_map_chars + packet_chars

    initial_packet_chars = initial_packet_relay_chars if initial_packet_relay_chars > 0 else board_packet_estimate_chars

    ctx_budget = (board or {}).get("debate_context_budget") if isinstance((board or {}).get("debate_context_budget"), dict) else {}
    ctx_chars_budget = _safe_int(ctx_budget.get("chars_used"))
    if ctx_chars_budget is not None:
        context_slices_chars = ctx_chars_budget
    elif isinstance(board, dict) and isinstance(board.get("debate_shared_slices"), list):
        context_slices_chars = sum(
            len(str(s.get("content") or ""))
            for s in board.get("debate_shared_slices") or []
            if isinstance(s, dict)
        )
    else:
        context_slices_chars = 0
    if context_slices_chars == 0 and broker_hop_prompt_chars > 0:
        context_slices_chars = broker_hop_prompt_chars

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

    categories = {
        "initial_packet_chars": int(initial_packet_chars),
        "delta_turn_chars": int(delta_turn_chars),
        "context_slices_chars": int(context_slices_chars),
        "what_if_risks_chars": int(what_if_risks_chars),
        "contract_chars": int(contract_chars),
        "reasoning_chars": int(reasoning_chars),
    }
    total_chars = sum(categories.values())
    avg_chars_per_turn = _finite_float(total_chars / turns_count, 1) if turns_count > 0 else 0.0

    relay_tasks_count = len(matched_tasks)
    relay_prompt_chars = sum(t["prompt_chars"] for t in matched_tasks)
    relay_output_chars = sum(t["output_chars"] for t in matched_tasks)
    avg_relay_prompt_chars = _finite_float(relay_prompt_chars / relay_tasks_count, 1) if relay_tasks_count > 0 else 0.0

    dbudget = (board or {}).get("debate_budget") if isinstance((board or {}).get("debate_budget"), dict) else {}
    board_budget_chars_used = _safe_int(dbudget.get("chars_used")) or 0
    board_provider_calls = _safe_int(dbudget.get("provider_calls")) or 0

    goal_full = ""
    if isinstance(board, dict):
        goal_full = str(board.get("goal_summary") or board.get("primary_goal") or "").strip()

    row = {
        "session_key": session_key,
        "board_status": board_status,
        "board_error": board_error,
        "transcript_present": bool(transcript.get("present")),
        "transcript_corrupt_lines": int(transcript.get("corrupt_lines") or 0),
        "missing_fields": missing_fields,
        "updated_at": sort_ts if sort_ts > 0.0 else None,
        "updated_at_iso": updated_at_iso or None,
        "goal": _compact_text(goal_full, 64),
        "debate_status": str((board or {}).get("debate_status") or "unknown") if isinstance(board, dict) else "unknown",
        "turns_count": turns_count,
        "relay_tasks_count": relay_tasks_count,
        "relay_prompt_chars": relay_prompt_chars,
        "relay_output_chars": relay_output_chars,
        "avg_relay_prompt_chars_per_task": avg_relay_prompt_chars,
        "board_budget_chars_used": board_budget_chars_used,
        "board_provider_calls": board_provider_calls,
        "initial_packet_source": "relay_tasks" if initial_packet_relay_chars > 0 else "board_estimate",
        "categories": categories,
        "total_chars": total_chars,
        "avg_chars_per_turn": avg_chars_per_turn,
    }
    return sort_ts, row


def build_token_audit_report(
    *,
    collab_dir: Path | str | None = None,
    relay_dir: Path | str | None = None,
    data_dir: Path | str | None = None,
    limit: int = DEFAULT_LIMIT,
    session: str | None = None,
) -> dict[str, Any]:
    """Build a strictly read-only token/char consumption audit across collab + Web Relay logs."""
    if data_dir is not None and collab_dir is None:
        collab_dir = Path(data_dir).expanduser() / "collab"
    if data_dir is not None and relay_dir is None:
        relay_dir = Path(data_dir).expanduser() / "web_relay"

    cdir = _resolve_collab_dir_readonly(collab_dir)
    rdir = _resolve_relay_dir_readonly(relay_dir, data_dir=data_dir)
    debate_dir = cdir / "debate"

    all_tasks, corrupt_relay_tasks = _scan_relay_tasks_readonly(rdir, limit=max(200, int(limit) * 20))

    discovered: dict[str, tuple[Path | None, Path | None]] = {}
    if session:
        bpath = cdir / f"{session}.json"
        tpath = debate_dir / f"{session}.jsonl"
        if bpath.is_file() or tpath.is_file():
            discovered[session] = (bpath if bpath.is_file() else None, tpath if tpath.is_file() else None)
    else:
        if cdir.is_dir():
            try:
                for p in cdir.glob("*.json"):
                    if not p.is_file() or p.name.startswith("."):
                        continue
                    sid = p.stem
                    if not SESSION_KEY_RE.fullmatch(sid):
                        continue
                    tpath = debate_dir / f"{sid}.jsonl"
                    discovered[sid] = (p, tpath if tpath.is_file() else None)
            except OSError:
                pass
        if debate_dir.is_dir():
            try:
                for p in debate_dir.glob("*.jsonl"):
                    if not p.is_file() or p.name.startswith("."):
                        continue
                    sid = p.stem
                    if not SESSION_KEY_RE.fullmatch(sid):
                        continue
                    if sid not in discovered:
                        bpath = cdir / f"{sid}.json"
                        discovered[sid] = (bpath if bpath.is_file() else None, p)
            except OSError:
                pass

    scored: list[tuple[float, str, dict[str, Any]]] = []
    for sid, (bpath, tpath) in discovered.items():
        sort_ts, row = _summarize_session_tokens(sid, bpath, tpath, all_tasks)
        scored.append((sort_ts, sid, row))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    selected = [item[2] for item in scored[: max(1, int(limit))]]

    totals_by_category = {
        "initial_packet_chars": 0,
        "delta_turn_chars": 0,
        "context_slices_chars": 0,
        "what_if_risks_chars": 0,
        "contract_chars": 0,
        "reasoning_chars": 0,
    }
    corrupt_boards = 0
    corrupt_transcript_lines = 0
    total_turns = 0
    total_chars = 0
    for row in selected:
        if row["board_status"] == "corrupt":
            corrupt_boards += 1
        corrupt_transcript_lines += int(row.get("transcript_corrupt_lines") or 0)
        total_turns += int(row.get("turns_count") or 0)
        total_chars += int(row.get("total_chars") or 0)
        cats = row.get("categories") or {}
        for k in totals_by_category:
            totals_by_category[k] += int(cats.get(k) or 0)

    avg_chars_per_turn = _finite_float(total_chars / total_turns, 1) if total_turns > 0 else 0.0

    debate_tasks = [t for t in all_tasks if t["kind"] in ("initial_packet", "delta_turn", "context_broker_hop")]
    debate_prompt_chars = sum(t["prompt_chars"] for t in debate_tasks)
    debate_output_chars = sum(t["output_chars"] for t in debate_tasks)
    relay_summary = {
        "total_tasks_scanned": len(all_tasks),
        "corrupt_tasks": corrupt_relay_tasks,
        "debate_tasks_count": len(debate_tasks),
        "initial_packet_tasks": sum(1 for t in debate_tasks if t["kind"] == "initial_packet"),
        "delta_turn_tasks": sum(1 for t in debate_tasks if t["kind"] == "delta_turn"),
        "context_broker_hop_tasks": sum(1 for t in debate_tasks if t["kind"] == "context_broker_hop"),
        "debate_prompt_chars": debate_prompt_chars,
        "debate_output_chars": debate_output_chars,
        "avg_prompt_chars_per_debate_task": (
            _finite_float(debate_prompt_chars / len(debate_tasks), 1) if debate_tasks else 0.0
        ),
        "avg_output_chars_per_debate_task": (
            _finite_float(debate_output_chars / len(debate_tasks), 1) if debate_tasks else 0.0
        ),
    }

    return {
        "collab_dir": str(cdir),
        "relay_dir": str(rdir),
        "collab_dir_exists": cdir.is_dir(),
        "relay_dir_exists": rdir.is_dir(),
        "session_filter": session,
        "limit": int(limit),
        "sessions_scanned": len(selected),
        "corrupt_boards": corrupt_boards,
        "corrupt_transcript_lines": corrupt_transcript_lines,
        "totals_by_category": totals_by_category,
        "total_chars": total_chars,
        "total_turns": total_turns,
        "avg_chars_per_turn": avg_chars_per_turn,
        "relay_summary": relay_summary,
        "sessions": selected,
        "exit_code": EXIT_OK,
    }


def format_token_audit_report(report: dict[str, Any]) -> str:
    cats = report.get("totals_by_category") or {}
    rs = report.get("relay_summary") or {}
    lines = [
        "FrostByte Token Audit (read-only)",
        f"Collab dir: {report.get('collab_dir', '')} (exists={bool(report.get('collab_dir_exists'))})",
        f"Relay dir:  {report.get('relay_dir', '')} (exists={bool(report.get('relay_dir_exists'))})",
        (
            f"Summary: sessions={report.get('sessions_scanned', 0)} | "
            f"turns={report.get('total_turns', 0)} | "
            f"total_chars={report.get('total_chars', 0):,} | "
            f"avg_chars/turn={report.get('avg_chars_per_turn', 0.0):,.1f} | "
            f"corrupt_boards={report.get('corrupt_boards', 0)} | "
            f"corrupt_transcript_lines={report.get('corrupt_transcript_lines', 0)}"
        ),
        (
            "Categories (chars): "
            f"initial_packet={cats.get('initial_packet_chars', 0):,} | "
            f"delta_turn={cats.get('delta_turn_chars', 0):,} | "
            f"context_slices={cats.get('context_slices_chars', 0):,} | "
            f"what_if_risks={cats.get('what_if_risks_chars', 0):,} | "
            f"contract={cats.get('contract_chars', 0):,} | "
            f"reasoning={cats.get('reasoning_chars', 0):,}"
        ),
        (
            "Relay debate tasks: "
            f"count={rs.get('debate_tasks_count', 0)} "
            f"(initial={rs.get('initial_packet_tasks', 0)}, "
            f"delta={rs.get('delta_turn_tasks', 0)}, "
            f"broker_hop={rs.get('context_broker_hop_tasks', 0)}) | "
            f"avg_prompt_chars={rs.get('avg_prompt_chars_per_debate_task', 0.0):,.1f} | "
            f"avg_output_chars={rs.get('avg_output_chars_per_debate_task', 0.0):,.1f}"
        ),
    ]
    sessions = report.get("sessions") or []
    if sessions:
        lines.append("Sessions:")
        for s in sessions:
            c = s.get("categories") or {}
            lines.append(
                f"  - {s.get('session_key')} [{s.get('debate_status')}] "
                f"turns={s.get('turns_count', 0)} total={s.get('total_chars', 0):,} "
                f"avg/turn={s.get('avg_chars_per_turn', 0.0):,.1f} "
                f"(init={c.get('initial_packet_chars', 0):,}, delta={c.get('delta_turn_chars', 0):,}, "
                f"ctx={c.get('context_slices_chars', 0):,}, wi={c.get('what_if_risks_chars', 0):,}, "
                f"contract={c.get('contract_chars', 0):,}, reason={c.get('reasoning_chars', 0):,})"
            )
    else:
        lines.append("Sessions: (none)")
    return "\n".join(lines)
