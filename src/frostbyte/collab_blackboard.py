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
        "escalation_flag": False,
        "last_escalation_reason": "",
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
    pt = merged.get("pending_web_task")
    if isinstance(pt, dict) and pt.get("status") == "running":
        created = float(pt.get("created_at") or 0.0)
        if created <= 0.0 or (time.time() - created) > DEFAULT_PENDING_TASK_TTL_SECONDS:
            merged["pending_web_task"] = {}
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


def set_pending_web_task(
    session_key: str,
    *,
    task_id: str,
    purpose: str = "qa",
    model: str = "auto",
    relay_id: str = "",
    prompt_preview: str = "",
    hops_used: int = 0,
    max_hops: int = 2,
    status: str = "running",
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    pending = {
        "task_id": str(task_id or "").strip(),
        "purpose": str(purpose or "qa").strip(),
        "model": str(model or "auto").strip(),
        "relay_id": str(relay_id or "").strip(),
        "prompt_preview": " ".join(str(prompt_preview or "").split())[:160],
        "hops_used": max(0, int(hops_used)),
        "max_hops": max(1, int(max_hops)),
        "status": str(status or "running").strip(),
        "created_at": time.time(),
    }
    return update_blackboard(session_key, {"pending_web_task": pending}, base_dir=base_dir)


def clear_pending_web_task(session_key: str, *, base_dir: Path | str | None = None) -> dict[str, Any]:
    return update_blackboard(session_key, {"pending_web_task": {}}, base_dir=base_dir)


def set_last_audit_plan(
    session_key: str,
    *,
    text: str,
    model: str = "",
    task_id: str = "",
    purpose: str = "hybrid_pack",
    ttl_sec: float = 600.0,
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
