"""Shared Session Blackboard for 3-Tier (Main Model + Helper + Web Relay) collaboration."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .web_relay_store import file_flock

SESSION_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
DEFAULT_BOARD_TTL_SECONDS = 7200.0
DEFAULT_ADVISORY_TTL_SECONDS = 180.0
DEFAULT_PENDING_TASK_TTL_SECONDS = 600.0
MAX_ADVISORY_NOTES = 8
MAX_ADVISORY_CHARS = 1600
MAX_RECENT_TURNS = 6


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_collab_dir(base_dir: Path | str | None = None) -> Path:
    if base_dir is not None:
        return Path(base_dir).expanduser().resolve()
    env_dir = (os.environ.get("FROSTBYTE_COLLAB_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            return (Path(local) / "frostbyte" / "collab").resolve()
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return (Path(xdg) / "frostbyte" / "collab").resolve()
    return (Path.home() / ".local" / "share" / "frostbyte" / "collab").resolve()


def validate_session_key(raw: str | None) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(raw or "").strip()).strip(".-")
    if not cleaned:
        return "default"
    cleaned = cleaned[:64]
    return cleaned if SESSION_KEY_RE.fullmatch(cleaned) else "default"


def _board_paths(session_key: str, base_dir: Path | str | None = None) -> tuple[Path, Path]:
    sk = validate_session_key(session_key)
    cdir = resolve_collab_dir(base_dir)
    return cdir / f"{sk}.json", cdir / f".{sk}.lock"


def _empty_board(session_key: str) -> dict[str, Any]:
    now = time.time()
    return {
        "session_key": session_key,
        "created_at": now,
        "updated_at": now,
        "updated_at_iso": _utc_now_iso(),
        "goal_summary": "",
        "primary_goal": "",
        "recent_turns": [],
        "last_user_step": "",
        "workspace_cwd": "",
        "baseline_diff_hash": "",
        "last_review_diff_hash": "",
        "requires_post_review": False,
        "last_exec_summary": {},
        "pending_web_task": {},
        "advisory_notes": [],
        "last_audit_plan": {},
        "tool_error_streak": 0,
        "high_thoughts_streak": 0,
        "last_consult_at": 0.0,
        "last_review_at": 0.0,
        "consult_count": 0,
        "tools_turn_count": 0,
        "last_peer_check_at": 0.0,
        "last_peer_check_turn": 0,
        "last_peer_check_diff_hash": "",
        "no_diff_tool_turns": 0,
        "last_observed_diff_hash": "",
        "task_active": False,
        "modified_files": [],
        "escalation_flag": False,
        "last_escalation_reason": "",
        "consensus": "none",
        "executor_verified": False,
        "reviewer_signoff": "pending",
        "helper_signoff": "pending",
        "approved_diff_hash": "",
        "review_round": 0,
        "signoff_note": "",
        "signoff_model": "",
        "signoff_task_id": "",
        "helper_summary": "",
        "reviewer_summary": "",
        "last_test_summary": {},
        "last_error_excerpt": "",
        "plan_consensus": "none",
        "helper_plan_vote": "pending",
        "reviewer_plan_vote": "pending",
        "executor_plan_vote": "pending",
        "plan_negotiation_round": 0,
        "plan_hash": "",
        "approved_plan_hash": "",
        "plan_objection_note": "",
        "plan_debate_log": [],
    }


def _read_json_unlocked(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_json_unlocked(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(payload)
    os.replace(tmp, path)


def _prune_notes(notes: Any, *, now: float) -> list[dict[str, Any]]:
    if not isinstance(notes, list):
        return []
    kept: list[dict[str, Any]] = []
    for item in notes:
        if not isinstance(item, dict):
            continue
        created = float(item.get("created_at") or 0.0)
        ttl = float(item.get("ttl_sec") or DEFAULT_ADVISORY_TTL_SECONDS)
        if created <= 0.0 or (now - created) > ttl:
            continue
        kept.append(item)
    return kept[-MAX_ADVISORY_NOTES:]


def _resolve_sibling_relay_dir(base_dir: Path | str | None = None) -> Path | None:
    if base_dir is not None:
        sibling = Path(base_dir).expanduser().resolve().parent / "web_relay"
        if sibling.is_dir():
            return sibling
    if (os.environ.get("FROSTBYTE_WEB_RELAY_DIR") or "").strip():
        return None
    if base_dir is not None:
        return Path(base_dir).expanduser().resolve().parent / "web_relay"
    return None


def _reconcile_pending_web_task(board: dict[str, Any], *, base_dir: Path | str | None = None) -> bool:
    """Clear stale or already-terminal pending_web_task from an in-memory board dict.

    Returns True if pending_web_task was cleared.
    """
    pt = board.get("pending_web_task")
    if not isinstance(pt, dict) or pt.get("status") != "running":
        return False
    created = float(pt.get("created_at") or 0.0)
    stale = created <= 0.0 or (time.time() - created) > DEFAULT_PENDING_TASK_TTL_SECONDS
    if not stale:
        tid = str(pt.get("task_id") or "").strip()
        if tid and tid != "prespin_pending":
            try:
                from . import web_relay_store

                relay_dir = _resolve_sibling_relay_dir(base_dir)
                t_rec = web_relay_store.load_task(tid, base_dir=relay_dir)
                if isinstance(t_rec, dict):
                    t_st = str(t_rec.get("status") or "")
                    if t_st in ("failed", "error", "cancelled", "timed_out"):
                        stale = True
                    elif t_st == "completed" and bool(t_rec.get("collab_done", True)):
                        stale = True
                    elif t_rec.get("next_task_id"):
                        next_rec = web_relay_store.load_task(str(t_rec.get("next_task_id") or ""), base_dir=relay_dir)
                        if isinstance(next_rec, dict):
                            nt_st = str(next_rec.get("status") or "")
                            if nt_st in ("failed", "error", "cancelled", "timed_out"):
                                stale = True
                            elif nt_st == "completed" and bool(next_rec.get("collab_done", True)) and bool(t_rec.get("collab_done", True)):
                                stale = True
            except Exception:
                pass
    if stale:
        board["pending_web_task"] = {}
        return True
    return False


def _persist_reconciled_pending_web_task(session_key: str, *, base_dir: Path | str | None = None) -> None:
    """Persist cleared pending_web_task to disk under file lock when raw board is stale."""
    try:
        sk = validate_session_key(session_key)
        bpath, lpath = _board_paths(sk, base_dir)
        if not bpath.is_file():
            return
        with file_flock(lpath):
            cur = _read_json_unlocked(bpath)
            if cur and _reconcile_pending_web_task(cur, base_dir=base_dir):
                cur["updated_at"] = time.time()
                cur["updated_at_iso"] = _utc_now_iso()
                _write_json_unlocked(bpath, cur)
    except (ValueError, OSError):
        pass


def load_blackboard(session_key: str, *, base_dir: Path | str | None = None) -> dict[str, Any]:
    sk = validate_session_key(session_key)
    bpath, lpath = _board_paths(sk, base_dir)
    if not bpath.is_file():
        return _empty_board(sk)
    with file_flock(lpath):
        raw = _read_json_unlocked(bpath)
    if not raw:
        return _empty_board(sk)
    merged = {**_empty_board(sk), **raw, "session_key": sk}
    merged["advisory_notes"] = _prune_notes(merged.get("advisory_notes"), now=time.time())
    merged["review_round"] = max(0, int(merged.get("review_round") or 0))
    if str(merged.get("consensus") or "none").lower() not in ("none", "pending", "approved", "rejected", "disputed", "error"):
        merged["consensus"] = "none"
    if not isinstance(merged.get("last_test_summary"), dict):
        merged["last_test_summary"] = {}
    if not isinstance(merged.get("modified_files"), list):
        merged["modified_files"] = []
    merged["no_diff_tool_turns"] = max(0, int(merged.get("no_diff_tool_turns") or 0))
    merged["task_active"] = bool(merged.get("task_active", False))
    if _reconcile_pending_web_task(merged, base_dir=base_dir):
        _persist_reconciled_pending_web_task(sk, base_dir=base_dir)
    return merged


def update_blackboard(
    session_key: str,
    updates: dict[str, Any],
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    sk = validate_session_key(session_key)
    bpath, lpath = _board_paths(sk, base_dir)
    now = time.time()
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        merged = {**_empty_board(sk), **cur, **updates, "session_key": sk}
        merged["updated_at"] = now
        merged["updated_at_iso"] = _utc_now_iso()
        merged["advisory_notes"] = _prune_notes(merged.get("advisory_notes"), now=now)
        _write_json_unlocked(bpath, merged)
        return merged


def append_recent_turn(
    session_key: str,
    *,
    role: str,
    text: str,
    route: str = "",
    source: str = "",
    max_turns: int = MAX_RECENT_TURNS,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Append a concise turn summary into the blackboard sliding window under file lock."""
    cleaned = " ".join(str(text or "").split())[:220]
    if not cleaned:
        return load_blackboard(session_key, base_dir=base_dir)
    sk = validate_session_key(session_key)
    bpath, lpath = _board_paths(sk, base_dir)
    now = time.time()
    cap = max(1, min(12, int(max_turns)))
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        merged = {**_empty_board(sk), **cur, "session_key": sk}
        turns = list(merged.get("recent_turns") or []) if isinstance(merged.get("recent_turns"), list) else []
        turns.append(
            {
                "role": str(role or "user").strip()[:24],
                "route": str(route or "").strip()[:24],
                "source": str(source or "").strip()[:32],
                "text": cleaned,
                "ts": now,
            }
        )
        merged["recent_turns"] = turns[-cap:]
        merged["updated_at"] = now
        merged["updated_at_iso"] = _utc_now_iso()
        _write_json_unlocked(bpath, merged)
        return merged


def is_diff_approved(board: dict[str, Any], diff_hash: str = "") -> bool:
    """Return True if Stage-2 consensus is approved for the current/given diff_hash."""
    if not isinstance(board, dict):
        return False
    if str(board.get("consensus") or "") != "approved":
        return False
    approved_hash = str(board.get("approved_diff_hash") or "").strip()
    if not approved_hash:
        return False
    if diff_hash and diff_hash != approved_hash:
        return False
    return True


def compute_plan_hash(plan_text: str) -> str:
    """Return short SHA-256 digest binding pre-execution consensus votes to a specific plan revision."""
    import hashlib

    norm = " ".join(str(plan_text or "").split())
    if not norm:
        return ""
    return hashlib.sha256(norm.encode("utf-8", errors="replace")).hexdigest()[:16]


def compute_plan_consensus(board: dict[str, Any]) -> str:
    """Compute pre-execution 3-party plan consensus ('none'|'negotiating'|'approved'|'rejected')."""
    if not isinstance(board, dict):
        return "none"
    votes = (
        str(board.get("helper_plan_vote") or "pending").strip().lower(),
        str(board.get("reviewer_plan_vote") or "pending").strip().lower(),
        str(board.get("executor_plan_vote") or "pending").strip().lower(),
    )
    if any(v in ("object", "rejected") for v in votes):
        return "rejected"
    if all(v == "agree" for v in votes):
        p_hash = str(board.get("plan_hash") or "").strip()
        a_hash = str(board.get("approved_plan_hash") or "").strip()
        if p_hash and a_hash != p_hash:
            return "negotiating"
        return "approved"
    if any(v == "agree" for v in votes):
        return "negotiating"
    return "none"


def is_plan_approved(board: dict[str, Any], plan_hash: str = "") -> bool:
    """Return True when all 3 parties agreed on the plan (and optional plan_hash matches)."""
    if compute_plan_consensus(board) != "approved":
        return False
    if plan_hash:
        a_hash = str(board.get("approved_plan_hash") or "").strip()
        if a_hash and a_hash != plan_hash:
            return False
    return True


def reset_plan_consensus(
    session_key: str,
    *,
    plan_hash: str = "",
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Reset pre-execution plan votes for a new task or revised plan."""
    sid = validate_session_key(session_key)
    cdir = resolve_collab_dir(base_dir)
    bpath, lpath = _board_paths(sid, cdir)
    with file_flock(lpath):
        b = {**_empty_board(sid), **_read_json_unlocked(bpath), "session_key": sid}
        b["plan_consensus"] = "none"
        b["helper_plan_vote"] = "pending"
        b["reviewer_plan_vote"] = "pending"
        b["executor_plan_vote"] = "pending"
        b["plan_negotiation_round"] = 0
        b["plan_hash"] = str(plan_hash or "").strip()
        b["approved_plan_hash"] = ""
        b["plan_objection_note"] = ""
        b["plan_debate_log"] = []
        b["updated_at_iso"] = _utc_now_iso()
        _write_json_unlocked(bpath, b)
        return b


def record_plan_vote(
    session_key: str,
    *,
    helper_vote: str | None = None,
    reviewer_vote: str | None = None,
    executor_vote: str | None = None,
    negotiation_round: int | None = None,
    plan_hash: str | None = None,
    objection_note: str | None = None,
    actor_role: str | None = None,
    debate_note: str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Atomically record pre-execution plan votes, append debate log, and recompute `plan_consensus`."""
    sid = validate_session_key(session_key)
    cdir = resolve_collab_dir(base_dir)
    bpath, lpath = _board_paths(sid, cdir)
    with file_flock(lpath):
        b = {**_empty_board(sid), **_read_json_unlocked(bpath), "session_key": sid}
        if plan_hash is not None:
            new_h = str(plan_hash).strip()
            old_h = str(b.get("plan_hash") or "").strip()
            if new_h and old_h and new_h != old_h:
                b["helper_plan_vote"] = "pending"
                b["reviewer_plan_vote"] = "pending"
                b["executor_plan_vote"] = "pending"
                b["approved_plan_hash"] = ""
            b["plan_hash"] = new_h
        if helper_vote is not None:
            b["helper_plan_vote"] = str(helper_vote).strip().lower() or "pending"
        if reviewer_vote is not None:
            b["reviewer_plan_vote"] = str(reviewer_vote).strip().lower() or "pending"
        if executor_vote is not None:
            b["executor_plan_vote"] = str(executor_vote).strip().lower() or "pending"
        if negotiation_round is not None:
            b["plan_negotiation_round"] = max(0, int(negotiation_round))
        if objection_note is not None:
            b["plan_objection_note"] = str(objection_note).strip()[:400]
        raw_log = b.get("plan_debate_log")
        debate_log = [dict(x) for x in raw_log if isinstance(x, dict)] if isinstance(raw_log, list) else []
        eff_role = str(actor_role or "").strip().lower()
        if not eff_role:
            if executor_vote is not None and helper_vote is None and reviewer_vote is None:
                eff_role = "executor"
            elif helper_vote is not None and reviewer_vote is None and executor_vote is None:
                eff_role = "helper"
            elif reviewer_vote is not None and helper_vote is None and executor_vote is None:
                eff_role = "reviewer"
            elif objection_note:
                eff_role = "helper" if b.get("helper_plan_vote") == "object" else "reviewer"
        if eff_role in ("helper", "reviewer", "executor"):
            eff_vote = str(b.get(f"{eff_role}_plan_vote") or "pending")
            eff_note = str(debate_note if debate_note is not None else (objection_note or "")).strip()[:280]
            if eff_vote != "pending" or eff_note:
                entry = {
                    "round": int(b.get("plan_negotiation_round") or 0),
                    "role": eff_role,
                    "vote": eff_vote,
                    "note": eff_note,
                    "plan_hash": str(b.get("plan_hash") or ""),
                    "ts": _utc_now_iso(),
                }
                last_e = debate_log[-1] if debate_log else None
                if (
                    not isinstance(last_e, dict)
                    or last_e.get("round") != entry["round"]
                    or last_e.get("role") != entry["role"]
                    or last_e.get("vote") != entry["vote"]
                    or last_e.get("note") != entry["note"]
                    or last_e.get("plan_hash") != entry["plan_hash"]
                ):
                    debate_log.append(entry)
                    if len(debate_log) > 12:
                        debate_log = debate_log[-12:]
        b["plan_debate_log"] = debate_log
        if (
            b.get("helper_plan_vote") == "agree"
            and b.get("reviewer_plan_vote") == "agree"
            and b.get("executor_plan_vote") == "agree"
        ):
            b["approved_plan_hash"] = str(b.get("plan_hash") or "").strip()
        b["plan_consensus"] = compute_plan_consensus(b)
        b["updated_at_iso"] = _utc_now_iso()
        _write_json_unlocked(bpath, b)
        return b


def format_plan_debate_log(board: dict[str, Any], *, max_entries: int = 6) -> str:
    """Format recent 3-party pre-execution debate turns for shared peer context."""
    raw = board.get("plan_debate_log") if isinstance(board, dict) else None
    if not isinstance(raw, list) or not raw:
        return ""
    lines: list[str] = []
    for item in raw[-max(1, int(max_entries)):]:
        if not isinstance(item, dict):
            continue
        rnd = int(item.get("round") or 0)
        role = str(item.get("role") or "?").strip()
        vote = str(item.get("vote") or "pending").strip()
        note = str(item.get("note") or "").strip()[:180]
        ph = str(item.get("plan_hash") or "")[:8]
        line = f"- [R{rnd}] {role} ({vote}" + (f", hash={ph}" if ph else "") + ")"
        if note:
            line += f": {note}"
        lines.append(line)
    return "\n".join(lines)


def set_pending_web_task(
    session_key: str,
    *,
    task_id: str,
    purpose: str = "qa",
    model: str = "auto",
    relay_id: str = "",
    prompt_preview: str = "",
    hops_used: int = 0,
    max_hops: int = 5,
    status: str = "running",
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    tid = str(task_id or "").strip()
    st = str(status or "running").strip()
    if st == "running" and tid and tid != "prespin_pending":
        try:
            from . import web_relay_store

            relay_dir = _resolve_sibling_relay_dir(base_dir)
            t_rec = web_relay_store.load_task(tid, base_dir=relay_dir)
            if isinstance(t_rec, dict):
                t_st = str(t_rec.get("status") or "")
                if t_st in ("failed", "error", "cancelled", "timed_out") or (
                    t_st == "completed" and bool(t_rec.get("collab_done", True))
                ):
                    return clear_pending_web_task(session_key, task_id=tid, base_dir=base_dir)
        except Exception:
            pass
    pending = {
        "task_id": tid,
        "purpose": str(purpose or "qa").strip(),
        "model": str(model or "auto").strip(),
        "relay_id": str(relay_id or "").strip(),
        "prompt_preview": " ".join(str(prompt_preview or "").split())[:160],
        "hops_used": max(0, int(hops_used)),
        "max_hops": max(1, int(max_hops)),
        "status": st,
        "created_at": time.time(),
    }
    return update_blackboard(session_key, {"pending_web_task": pending}, base_dir=base_dir)


def clear_pending_web_task(
    session_key: str,
    *,
    task_id: str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    if not task_id:
        return update_blackboard(session_key, {"pending_web_task": {}}, base_dir=base_dir)
    sk = validate_session_key(session_key)
    bpath, lpath = _board_paths(sk, base_dir)
    now = time.time()
    target_tid = str(task_id).strip()
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        merged = {**_empty_board(sk), **cur, "session_key": sk}
        pt = merged.get("pending_web_task")
        if isinstance(pt, dict) and pt:
            cur_tid = str(pt.get("task_id") or "").strip()
            if cur_tid in ("", "prespin_pending", target_tid):
                merged["pending_web_task"] = {}
                merged["updated_at"] = now
                merged["updated_at_iso"] = _utc_now_iso()
                _write_json_unlocked(bpath, merged)
        return merged


def set_last_audit_plan(
    session_key: str,
    *,
    text: str,
    model: str = "",
    task_id: str = "",
    purpose: str = "hybrid_pack",
    ttl_sec: float = 600.0,
    plan_hash: str = "",
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    cleaned = str(text or "").strip()
    if not cleaned:
        return {}
    if len(cleaned) > 1800:
        cleaned = cleaned[:1786].rstrip() + "\n...[truncated]"
    plan = {
        "task_id": str(task_id or "")[:32],
        "purpose": str(purpose or "hybrid_pack")[:32],
        "model": str(model or "")[:48],
        "text": cleaned,
        "plan_hash": str(plan_hash or "").strip()[:32],
        "ttl_sec": max(60.0, float(ttl_sec)),
        "created_at": time.time(),
        "consumed_by_main": False,
    }
    update_blackboard(session_key, {"last_audit_plan": plan}, base_dir=base_dir)
    return plan


def pop_last_audit_plan(
    session_key: str,
    *,
    now: float | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """Return and mark consumed an unexpired audit/fix plan handed off from Web Relay."""
    sk = validate_session_key(session_key)
    bpath, lpath = _board_paths(sk, base_dir)
    if not bpath.is_file():
        return None
    ts_now = time.time() if now is None else float(now)
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        plan = cur.get("last_audit_plan") if isinstance(cur, dict) else None
        if not isinstance(plan, dict) or not plan.get("text") or plan.get("consumed_by_main"):
            return None
        created = float(plan.get("created_at") or 0.0)
        ttl = float(plan.get("ttl_sec") or 600.0)
        if created <= 0.0 or (ts_now - created) > ttl:
            cur["last_audit_plan"] = {}
            _write_json_unlocked(bpath, cur)
            return None
        out = dict(plan)
        plan["consumed_by_main"] = True
        plan["consumed_at"] = ts_now
        cur["last_audit_plan"] = plan
        cur["updated_at"] = ts_now
        cur["updated_at_iso"] = _utc_now_iso()
        _write_json_unlocked(bpath, cur)
        return out


def add_advisory_note(
    session_key: str,
    *,
    source: str,
    text: str,
    purpose: str = "consult",
    model: str = "",
    ttl_sec: float = DEFAULT_ADVISORY_TTL_SECONDS,
    task_id: str = "",
    base_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    cleaned = str(text or "").strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_ADVISORY_CHARS:
        cleaned = cleaned[: MAX_ADVISORY_CHARS - 14].rstrip() + "\n...[truncated]"
    sk = validate_session_key(session_key)
    bpath, lpath = _board_paths(sk, base_dir)
    now = time.time()
    note = {
        "id": f"adv_{uuid.uuid4().hex[:10]}",
        "source": str(source or "web_relay")[:32],
        "purpose": str(purpose or "consult")[:32],
        "model": str(model or "")[:48],
        "task_id": str(task_id or "")[:32],
        "text": cleaned,
        "ttl_sec": max(15.0, float(ttl_sec)),
        "created_at": now,
        "consumed": False,
    }
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        merged = {**_empty_board(sk), **cur, "session_key": sk}
        notes = _prune_notes(merged.get("advisory_notes"), now=now)
        # Supersede earlier unconsumed note with identical purpose to avoid noise
        notes = [n for n in notes if not (not n.get("consumed") and n.get("purpose") == note["purpose"])]
        notes.append(note)
        merged["advisory_notes"] = notes[-MAX_ADVISORY_NOTES:]
        merged["updated_at"] = now
        merged["updated_at_iso"] = _utc_now_iso()
        _write_json_unlocked(bpath, merged)
    return note


def compute_tri_consensus(board: dict[str, Any]) -> str:
    """Compute 3-engineer consensus across Executor, Reviewer, and Helper.

    Returns 'approved' ONLY when executor_verified is True and both
    reviewer_signoff and helper_signoff are 'approved'; returns 'disputed'
    on objection, 'rejected' on Reviewer rejection, or 'pending'/'none'.
    """
    if not isinstance(board, dict):
        return "none"
    rev = str(board.get("reviewer_signoff") or "pending").strip().lower()
    hlp = str(board.get("helper_signoff") or "pending").strip().lower()
    exe = bool(board.get("executor_verified"))
    if rev == "rejected":
        return "rejected"
    if rev == "objected" or hlp == "objected":
        return "disputed"
    if exe and rev == "approved" and hlp == "approved":
        return "approved"
    if rev == "approved" or hlp == "approved" or exe or str(board.get("consensus") or "") == "pending":
        return "pending"
    return str(board.get("consensus") or "none")


def format_consensus_badge(board: dict[str, Any] | None) -> str:
    """Format a single-line read-only summary badge of the 3-role consensus state."""
    b = board if isinstance(board, dict) else {}
    cons = compute_tri_consensus(b) if isinstance(board, dict) else "none"
    exe_lbl = "verified" if bool(b.get("executor_verified")) else "unverified"
    rev = str(b.get("reviewer_signoff") or "pending").strip().lower() or "pending"
    hlp = str(b.get("helper_signoff") or "pending").strip().lower() or "pending"
    return f"[Consensus: {cons} | Executor={exe_lbl} | Reviewer={rev} | Helper={hlp}]"


def set_consensus_state(
    session_key: str,
    *,
    consensus: str,
    approved_diff_hash: str = "",
    signoff_note: str = "",
    review_round: int | None = None,
    model: str = "",
    task_id: str = "",
    executor_verified: bool | None = None,
    reviewer_signoff: str | None = None,
    helper_signoff: str | None = None,
    helper_summary: str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Record explicit 3-engineer consensus verdict (`none|pending|approved|rejected|disputed|error`)."""
    val = str(consensus or "none").strip().lower()
    if val not in ("none", "pending", "approved", "rejected", "disputed", "error"):
        val = "none"
    sk = validate_session_key(session_key)
    bpath, lpath = _board_paths(sk, base_dir)
    now = time.time()
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        merged = {**_empty_board(sk), **cur, "session_key": sk}
        if executor_verified is not None:
            merged["executor_verified"] = bool(executor_verified)
        if reviewer_signoff is not None:
            rs = str(reviewer_signoff or "pending").strip().lower()
            if rs in ("pending", "approved", "objected", "rejected"):
                merged["reviewer_signoff"] = rs
        if helper_signoff is not None:
            hs = str(helper_signoff or "pending").strip().lower()
            if hs in ("pending", "approved", "objected"):
                merged["helper_signoff"] = hs
        if helper_summary is not None:
            merged["helper_summary"] = str(helper_summary or "").strip()[:420]
        merged["consensus"] = val
        if val == "approved":
            merged["approved_diff_hash"] = str(approved_diff_hash or "")[:64]
        elif val in ("pending", "rejected", "disputed", "none", "error"):
            merged["approved_diff_hash"] = ""
        if signoff_note:
            merged["signoff_note"] = str(signoff_note).strip()[:600]
        elif val == "pending":
            merged["signoff_note"] = ""
        if review_round is not None:
            merged["review_round"] = max(0, int(review_round))
        if model:
            merged["signoff_model"] = str(model)[:48]
        if task_id:
            merged["signoff_task_id"] = str(task_id)[:32]
        lex = merged.get("last_exec_summary")
        if isinstance(lex, dict) and lex:
            lex_copy = dict(lex)
            lex_copy["verdict"] = val
            if val in ("approved", "rejected"):
                lex_copy["review_triggered"] = True
            merged["last_exec_summary"] = lex_copy
        merged["updated_at"] = now
        merged["updated_at_iso"] = _utc_now_iso()
        _write_json_unlocked(bpath, merged)
        return merged


def try_claim_post_fix_review(
    session_key: str,
    *,
    diff_hash: str,
    cooldown_sec: float = 90.0,
    ignore_cooldown: bool = False,
    files_changed: list[str] | None = None,
    base_dir: Path | str | None = None,
) -> bool:
    """Atomically claim Stage-2 Post-Fix Review for ``diff_hash`` under file_flock."""
    sk = validate_session_key(session_key)
    dhash = str(diff_hash or "").strip()[:64]
    if not dhash:
        return False
    bpath, lpath = _board_paths(sk, base_dir)
    now = time.time()
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        merged = {**_empty_board(sk), **cur, "session_key": sk}
        if int(merged.get("review_round") or 0) >= 2:
            return False
        if dhash == str(merged.get("baseline_diff_hash") or ""):
            return False
        if dhash == str(merged.get("last_review_diff_hash") or ""):
            return False
        if dhash == str(merged.get("approved_diff_hash") or ""):
            return False
        pending = merged.get("pending_web_task")
        if (
            isinstance(pending, dict)
            and str(pending.get("status") or "") == "running"
            and str(pending.get("purpose") or "") == "post_fix_review"
            and (now - float(pending.get("created_at") or now)) < 300.0
        ):
            return False
        if (not ignore_cooldown) and (now - float(merged.get("last_review_at") or 0.0)) < float(cooldown_sec):
            return False

        merged["last_review_at"] = now
        merged["last_review_diff_hash"] = dhash
        merged["consensus"] = "pending"
        merged["approved_diff_hash"] = ""
        merged["consult_count"] = int(merged.get("consult_count") or 0) + 1
        merged["last_exec_summary"] = {
            "goal": str(merged.get("goal_summary") or "")[:160],
            "files_changed": [str(f) for f in (files_changed or [])[:8]],
            "diff_hash": dhash,
            "review_triggered": True,
            "verdict": "pending",
            "updated_at_iso": _utc_now_iso(),
        }
        merged["updated_at"] = now
        merged["updated_at_iso"] = _utc_now_iso()
        _write_json_unlocked(bpath, merged)
        return True


def record_test_evidence(
    session_key: str,
    *,
    command: str,
    summary: str = "",
    exit_code: int | None = None,
    error_excerpt: str = "",
    base_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """Record latest verification/test command on an existing session blackboard."""
    sk = validate_session_key(session_key)
    bpath, lpath = _board_paths(sk, base_dir)
    if not bpath.is_file():
        return None
    now = time.time()
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        if not cur:
            return None
        merged = {**_empty_board(sk), **cur, "session_key": sk}
        cleaned_err = str(error_excerpt or "").strip()[:600]
        entry: dict[str, Any] = {
            "command": str(command or "").strip()[:200],
            "summary": str(summary or "").strip()[:300],
            "updated_at_iso": _utc_now_iso(),
        }
        if exit_code is not None:
            entry["exit_code"] = int(exit_code)
            entry["verified"] = (int(exit_code) == 0)
            merged["executor_verified"] = (int(exit_code) == 0)
            if int(exit_code) == 0:
                merged["last_error_excerpt"] = ""
            elif cleaned_err:
                entry["error_excerpt"] = cleaned_err
                merged["last_error_excerpt"] = cleaned_err
        else:
            entry["verified"] = False
            merged["executor_verified"] = False
            if cleaned_err:
                entry["error_excerpt"] = cleaned_err
                merged["last_error_excerpt"] = cleaned_err
        merged["last_test_summary"] = entry
        merged["updated_at"] = now
        merged["updated_at_iso"] = _utc_now_iso()
        _write_json_unlocked(bpath, merged)
        return merged


def pop_next_advisory_note(
    session_key: str,
    *,
    now: float | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """Return and mark consumed the oldest unexpired unconsumed advisory note (<25ms path)."""
    sk = validate_session_key(session_key)
    bpath, lpath = _board_paths(sk, base_dir)
    if not bpath.is_file():
        return None
    ts_now = time.time() if now is None else float(now)
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        if not cur:
            return None
        raw_notes = cur.get("advisory_notes")
        orig_len = len(raw_notes) if isinstance(raw_notes, list) else 0
        notes = _prune_notes(raw_notes, now=ts_now)
        chosen: dict[str, Any] | None = None
        for note in notes:
            if not note.get("consumed"):
                note["consumed"] = True
                note["consumed_at"] = ts_now
                chosen = dict(note)
                break
        if chosen is None:
            if len(notes) != orig_len:
                cur["advisory_notes"] = notes
                cur["updated_at"] = ts_now
                cur["updated_at_iso"] = _utc_now_iso()
                _write_json_unlocked(bpath, cur)
            return None
        cur["advisory_notes"] = notes
        if chosen.get("purpose") == "plan" and chosen.get("task_id"):
            cur_plan = cur.get("last_audit_plan")
            if isinstance(cur_plan, dict) and cur_plan.get("task_id") == chosen.get("task_id"):
                cur["last_audit_plan"] = {}
        cur["updated_at"] = ts_now
        cur["updated_at_iso"] = _utc_now_iso()
        _write_json_unlocked(bpath, cur)
        return chosen


def record_telemetry_signal(
    session_key: str,
    *,
    turn_kind: str = "",
    high_thoughts: bool = False,
    is_helper: bool = False,
    consult_cooldown_sec: float = 90.0,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Update error/thought streaks from MITM telemetry and determine if stuck consult is due."""
    if is_helper:
        return {"tool_error_streak": 0, "high_thoughts_streak": 0, "stuck_reason": "", "can_consult": False}
    sk = validate_session_key(session_key)
    bpath, lpath = _board_paths(sk, base_dir)
    now = time.time()
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        merged = {**_empty_board(sk), **cur, "session_key": sk}
        err_streak = int(merged.get("tool_error_streak") or 0)
        th_streak = int(merged.get("high_thoughts_streak") or 0)
        if turn_kind == "tool_error":
            err_streak += 1
        elif turn_kind in ("routine_tool", "reasoning"):
            err_streak = 0
        if high_thoughts:
            th_streak += 1
        else:
            th_streak = 0
        merged["tool_error_streak"] = err_streak
        merged["high_thoughts_streak"] = th_streak
        tools_turns = int(merged.get("tools_turn_count") or 0)
        if turn_kind in ("routine_tool", "tool_error") and str(merged.get("last_route") or "") == "tools":
            tools_turns += 1
        merged["tools_turn_count"] = tools_turns
        merged["advisory_notes"] = _prune_notes(merged.get("advisory_notes"), now=now)
        merged["updated_at"] = now
        merged["updated_at_iso"] = _utc_now_iso()

        stuck_reason = ""
        if err_streak >= 2:
            stuck_reason = f"tool_error_streak={err_streak}"
        elif th_streak >= 3:
            stuck_reason = f"high_thoughts_streak={th_streak}"

        last_consult = float(merged.get("last_consult_at") or 0.0)
        has_pending_consult = bool(
            isinstance(merged.get("pending_web_task"), dict)
            and merged["pending_web_task"].get("purpose") == "consult"
            and merged["pending_web_task"].get("status") == "running"
        )
        can_consult = bool(
            stuck_reason
            and not has_pending_consult
            and (now - last_consult) >= consult_cooldown_sec
        )
        _write_json_unlocked(bpath, merged)
        return {
            "tool_error_streak": err_streak,
            "high_thoughts_streak": th_streak,
            "tools_turn_count": tools_turns,
            "last_peer_check_at": float(merged.get("last_peer_check_at") or 0.0),
            "last_peer_check_turn": int(merged.get("last_peer_check_turn") or 0),
            "last_peer_check_diff_hash": str(merged.get("last_peer_check_diff_hash") or ""),
            "stuck_reason": stuck_reason,
            "can_consult": can_consult,
        }


def list_blackboards(limit: int = 30, *, base_dir: Path | str | None = None) -> list[dict[str, Any]]:
    cdir = resolve_collab_dir(base_dir)
    if not cdir.is_dir():
        return []
    files = sorted(
        (p for p in cdir.glob("*.json") if not p.name.startswith(".")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    out: list[dict[str, Any]] = []
    now = time.time()
    for p in files[: max(1, int(limit))]:
        data = _read_json_unlocked(p)
        if data:
            data["advisory_notes"] = _prune_notes(data.get("advisory_notes"), now=now)
            if _reconcile_pending_web_task(data, base_dir=cdir):
                _persist_reconciled_pending_web_task(str(data.get("session_key") or p.stem), base_dir=cdir)
            out.append(data)
    return out


def summarize_collab_stats(*, base_dir: Path | str | None = None) -> dict[str, Any]:
    boards = list_blackboards(limit=50, base_dir=base_dir)
    pending = 0
    unconsumed = 0
    consults = 0
    escalations = 0
    now = time.time()
    for b in boards:
        pt = b.get("pending_web_task")
        if isinstance(pt, dict) and pt.get("task_id") and pt.get("status") == "running":
            created = float(pt.get("created_at") or 0.0)
            if created > 0.0 and (now - created) <= DEFAULT_PENDING_TASK_TTL_SECONDS:
                pending += 1
        for n in b.get("advisory_notes") or []:
            if isinstance(n, dict) and not n.get("consumed"):
                unconsumed += 1
        consults += int(b.get("consult_count") or 0)
        if b.get("escalation_flag"):
            escalations += 1
    return {
        "active_boards": len(boards),
        "pending_tasks": pending,
        "unconsumed_advisories": unconsumed,
        "total_consults": consults,
        "escalations": escalations,
    }


def cleanup_stale_blackboards(
    ttl_seconds: float = DEFAULT_BOARD_TTL_SECONDS,
    *,
    base_dir: Path | str | None = None,
) -> int:
    cdir = resolve_collab_dir(base_dir)
    if not cdir.is_dir():
        return 0
    now = time.time()
    removed = 0
    for p in list(cdir.glob("*.json")):
        if p.name.startswith("."):
            continue
        try:
            if (now - p.stat().st_mtime) < ttl_seconds:
                continue
            sk = validate_session_key(p.stem)
            bpath, lpath = _board_paths(sk, cdir)
            with file_flock(lpath):
                bpath.unlink(missing_ok=True)
                removed += 1
            lpath.unlink(missing_ok=True)
        except OSError:
            continue
    return removed
