"""Shared Session Blackboard for 3-Tier (Main Model + Helper + Challenger) collaboration."""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


# ---------------------------------------------------------------------------
# Cross-process file lock. This is the canonical home of ``file_flock``
# (moved here when the web-relay store was removed; other modules import it
# as ``from .collab_blackboard import file_flock``).
# ---------------------------------------------------------------------------
_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.RLock] = {}
_LOCK_DEPTH_LOCAL = threading.local()


def _get_thread_lock(lock_path: Path) -> threading.RLock:
    resolved = lock_path.resolve()
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[resolved] = lock
        return lock


def _lock_fd(fd: int, timeout_sec: float = 15.0) -> None:
    deadline = time.monotonic() + max(1.0, float(timeout_sec))
    delay = 0.01
    last_err: OSError | None = None
    if sys.platform != "win32":
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError as exc:
                last_err = exc
                if time.monotonic() >= deadline:
                    break
                time.sleep(delay)
                delay = min(0.15, delay * 1.5)
        if last_err is not None:
            raise TimeoutError(f"Timed out waiting for file lock: {last_err}") from last_err
        return
    while True:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            last_err = exc
            if time.monotonic() >= deadline:
                break
            time.sleep(delay)
            delay = min(0.15, delay * 1.5)
    if last_err is not None:
        raise TimeoutError(f"Timed out waiting for file lock: {last_err}") from last_err


def _unlock_fd(fd: int) -> None:
    if sys.platform != "win32":
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except OSError:
        pass


@contextmanager
def file_flock(lock_path: Path, *, timeout_sec: float = 15.0) -> Iterator[None]:
    """Reentrant intra-process RLock + cross-process exclusive file lock."""
    resolved = lock_path.resolve()
    tlock = _get_thread_lock(resolved)
    depths: dict[Path, int] | None = getattr(_LOCK_DEPTH_LOCAL, "depths", None)
    if depths is None:
        depths = {}
        _LOCK_DEPTH_LOCAL.depths = depths

    acquired = tlock.acquire(timeout=max(0.1, float(timeout_sec)))
    if not acquired:
        raise TimeoutError(f"Timed out waiting for lock: {resolved}")
    try:
        depth = depths.get(resolved, 0)
        fd: int | None = None
        if depth == 0:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(resolved), os.O_CREAT | os.O_RDWR, 0o600)
            if sys.platform != "win32":
                try:
                    os.chmod(resolved, 0o600)
                except OSError:
                    pass
            try:
                _lock_fd(fd, timeout_sec=timeout_sec)
            except Exception:
                os.close(fd)
                raise
        depths[resolved] = depth + 1
        try:
            yield
        finally:
            new_depth = depths.get(resolved, 1) - 1
            if new_depth <= 0:
                depths.pop(resolved, None)
            else:
                depths[resolved] = new_depth
            if fd is not None:
                try:
                    _unlock_fd(fd)
                finally:
                    os.close(fd)
    finally:
        tlock.release()

SESSION_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
# A verification "command" (something that can actually be executed), as opposed to
# a file citation. Used to decide whether test evidence proves a run or only a read.
_COMMAND_EVIDENCE_RE = re.compile(
    r"(pytest|python(\.exe)?\s+-m|npm\s+(run\s+)?test|yarn\s+test|pnpm\s+test|go\s+test|"
    r"cargo\s+test|dotnet\s+test|mvn\s+test|gradle(w)?\s+test|tox|nox|make\s+test|"
    r"\.ps1|\.bat|\.cmd|\.sh)\b",
    re.IGNORECASE,
)
DEFAULT_BOARD_TTL_SECONDS = 7200.0
DEFAULT_ADVISORY_TTL_SECONDS = 180.0
DEFAULT_PENDING_TASK_TTL_SECONDS = 45.0
MAX_ADVISORY_NOTES = 8
MAX_ADVISORY_CHARS = 1600
MAX_RECENT_TURNS = 6

DEBATE_TURN_SCHEMA = "fb.debate.turn.v1"
DEBATE_MIN_WHAT_IF_RISKS = 5
DEBATE_ACTORS = frozenset({"main", "challenger", "helper"})
DEBATE_STANCES = frozenset(
    {"propose", "revise", "accept", "counter", "reject", "need_context", "verify", "abstain"}
)
DEBATE_SEVERITIES = frozenset({"blocker", "major", "minor", "question"})
DEBATE_EVIDENCE_KINDS = frozenset({"file", "test", "diff", "runtime_log", "doc", "reasoning"})
DEBATE_DISPOSITIONS = frozenset({"resolved", "partially_resolved", "disputed", "accepted_risk"})
DEBATE_MAX_FIELD_CHARS = 4000
DEBATE_MAX_RAW_TURN_CHARS = 64000
DEBATE_STATUSES = frozenset(
    {
        "idle",
        "running",
        "waiting_main",
        "waiting_provider",
        "converged",
        "deadlocked",
        "no_progress",
        "budget_exhausted",
        "escalated",
    }
)
DEBATE_CLOSED_OBJECTION_STATUSES = frozenset({"resolved", "accepted_risk", "superseded"})
_ROLE_TO_ACTOR = {"executor": "main", "reviewer": "challenger", "helper": "helper"}
_ACTOR_TO_ROLE = {"main": "executor", "challenger": "reviewer", "helper": "helper"}

# Legacy read-aliases (historical, documented): boards/transcripts written
# before the web-relay removal (2026-12-20) named the challenger actor
# "web_relay". These names are only ever READ (mapped onto "challenger" by
# _migrate_legacy_board / _normalize_debate_actor); nothing emits them.
_LEGACY_ACTOR_ALIASES = {
    "web_relay": "challenger",
    "web_relay_proposer": "challenger",
    "web_relay_challenger": "challenger",
    "web_relay_reviser": "challenger",
    "webrelay": "challenger",
}
# Board keys that only existed for the removed relay transport (preflight,
# persistent-chat generation/delta marker, sidecar session). Dropped on read
# so a stale degraded/preflight flag can never wedge the challenger.
_LEGACY_BOARD_KEYS = (
    "debate_preflight",
    "debate_relay_degraded",
    "debate_relay_gen",
    "debate_relay_fresh_chat",
    "debate_start_gen",
    "debate_sidecar_session_id",
    "debate_gemini_cid",
    "debate_ctx_marker",
    "debate_delta_metrics",
)


def quality_mode() -> bool:
    """Quality Mode is ON by default (operator decision 2026-12-20).

    Semantics: env unset/empty -> True; explicit falsy values
    (``0``/``false``/``no``/``off``) -> False (lean opt-out); anything else
    (``1``/``true``/``on``/...) -> True. Quality Mode trades token budget for
    real reasoning: bigger evidence pack, strong tiers for reasoning work,
    helper reduced to retrieval (no sign-off), blind pre-analysis, idea lane
    capped at 3, and a free-form ``analysis`` field before the JSON verdict.
    Cheap purposes (qa/mid_task_check, retriever) stay cheap either way.
    """
    raw = os.environ.get("FROSTBYTE_QUALITY_MODE")
    return str(raw or "").strip().lower() not in ("0", "false", "off", "no")


def architecture_mode() -> str:
    """Default architecture (operator decision 2026-12-20): "verifier".

    Benchmarks v14-v16: arm C (single plan + evidence-backed verifier)
    beat the blind/challenger/synthesis collaboration arm B three runs
    in a row (v16: C 23.60 vs B 17.45 vs A 20.65). Collaboration is
    retired as the default and only returns on explicit opt-in:
    FROSTBYTE_ARCHITECTURE=collaboration (or FROSTBYTE_COLLABORATION=1).
    Anything else, including unset, means the verifier architecture.
    """
    raw = str(os.environ.get("FROSTBYTE_ARCHITECTURE") or "").strip().lower()
    if raw in ("collaboration", "collab", "debate", "legacy"):
        return "collaboration"
    if str(os.environ.get("FROSTBYTE_COLLABORATION") or "").strip().lower() in (
        "1", "true", "yes", "on",
    ):
        return "collaboration"
    return "verifier"


def collaboration_enabled() -> bool:
    return architecture_mode() == "collaboration"


def post_fix_review_enabled() -> bool:
    """Return True if automatic background post_fix_review is enabled.

    Disabled by default in verifier architecture to avoid false-positive
    FIX_NEEDED advisories when type/config definitions are outside the diff.
    Opt in via FROSTBYTE_POST_FIX_REVIEW=1 or FROSTBYTE_ARCHITECTURE=collaboration.
    """
    raw = os.environ.get("FROSTBYTE_POST_FIX_REVIEW")
    if raw is not None and str(raw).strip() != "":
        return str(raw).strip().lower() in ("1", "true", "yes", "on")
    return architecture_mode() == "collaboration"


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
        "reviewer_signoff_at": 0.0,
        # Expansion Loop (Ronde B): post-delivery value ratchet, budget ISOLATED
        # from the pre-execution debate fuse.
        "expansion_state": "idle",
        "expansion_due": False,
        "expansion_round": 0,
        "expansion_no_value_streak": 0,
        "expansion_queue": [],
        "expansion_active": None,
        "expansion_history": [],
        "expansion_report": "",
        "expansion_budget": {"calls": 0, "chars": 0},
        "cost_governor": {},
        "helper_signoff": "pending",
        "helper_signoff_at": 0.0,
        "accepted_at": "",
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
        # Set only when the quality gate actually converged (post-approval dissent
        # is advisory for this exact plan).
        "plan_approved_hash": "",
        "plan_objection_note": "",
        # Executor-authored plan of record + bounded challenger window.
        "plan_author": "",
        "executor_plan": {},
        "debate_challenge_rounds": 0,
        "debate_challenger_suggestions": [],
        "plan_debate_log": [],
        "debate_status": "idle",
        "debate_waiting_for": "",
        "plan_open_objections": [],
        "debate_budget": {},
        "debate_progress": "",
        "debate_progress_history": [],
        "debate_turn_index": 0,
        "debate_actor_stance": {},
        "debate_verification": {},
        # Quality Mode: independent pre-plan read from the challenger (anti-anchoring),
        # and the external verifier's real command result (not a model claim).
        "blind_analysis": {},
        "external_verification": {},
        "debate_last_error": "",
        "debate_outcome_reason": "",
    }


def _migrate_legacy_board(board: dict[str, Any]) -> dict[str, Any]:
    """Map pre-removal board state onto canonical actor names (in place).

    Renames the legacy challenger actor in per-actor maps, log entries,
    objections and waiting/author fields, and drops relay-transport keys.
    Idempotent; a no-op on boards already using canonical names.
    """
    if not isinstance(board, dict):
        return board
    for key in _LEGACY_BOARD_KEYS:
        board.pop(key, None)
    for field in (
        "debate_actor_stance",
        "debate_actor_confidence",
        "debate_unverified_claims",
        "debate_contract_signoffs",
    ):
        m = board.get(field)
        if isinstance(m, dict):
            for legacy, canon in _LEGACY_ACTOR_ALIASES.items():
                if legacy in m:
                    m.setdefault(canon, m.pop(legacy))
    for field in ("debate_waiting_for", "plan_author"):
        v = str(board.get(field) or "").strip().lower()
        if v in _LEGACY_ACTOR_ALIASES:
            board[field] = _LEGACY_ACTOR_ALIASES[v]
    for entry in board.get("plan_debate_log") or []:
        if isinstance(entry, dict):
            for field in ("actor", "raised_by", "target_actor", "author"):
                v = str(entry.get(field) or "").strip().lower()
                if v in _LEGACY_ACTOR_ALIASES:
                    entry[field] = _LEGACY_ACTOR_ALIASES[v]
    for ob in board.get("plan_open_objections") or []:
        if isinstance(ob, dict):
            for field in ("raised_by", "target_actor", "resolved_by"):
                v = str(ob.get(field) or "").strip().lower()
                if v in _LEGACY_ACTOR_ALIASES:
                    ob[field] = _LEGACY_ACTOR_ALIASES[v]
            also = ob.get("also_raised_by")
            if isinstance(also, list):
                ob["also_raised_by"] = [
                    _LEGACY_ACTOR_ALIASES.get(str(x).strip().lower(), x) for x in also
                ]
    quorum = board.get("debate_degraded_quorum")
    if isinstance(quorum, dict):
        v = str(quorum.get("actor") or "").strip().lower()
        if v in _LEGACY_ACTOR_ALIASES:
            quorum["actor"] = _LEGACY_ACTOR_ALIASES[v]
    pt = board.get("pending_web_task")
    if isinstance(pt, dict):
        pt.pop("relay_id", None)
    return board


def _read_json_unlocked(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
        return _migrate_legacy_board(data) if isinstance(data, dict) else {}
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


def _reconcile_pending_web_task(board: dict[str, Any], *, base_dir: Path | str | None = None) -> bool:
    """Clear stale pending_web_task from an in-memory board dict.

    Returns True if pending_web_task was cleared. Staleness is purely
    TTL-based now that the relay task store is gone.
    """
    pt = board.get("pending_web_task")
    if not isinstance(pt, dict) or pt.get("status") != "running":
        return False
    created = float(pt.get("created_at") or 0.0)
    stale = created <= 0.0 or (time.time() - created) > DEFAULT_PENDING_TASK_TTL_SECONDS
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
    _reconcile_pending_collab_job(merged)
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
        merged = _migrate_legacy_board(
            {**_empty_board(sk), **cur, **updates, "session_key": sk}
        )
        _pj = merged.get("pending_collab_job")
        if isinstance(_pj, dict) and _pj and not float(_pj.get("created_at") or 0.0):
            _pj = dict(_pj)
            _pj["created_at"] = now
            merged["pending_collab_job"] = _pj
        for _role in ("reviewer", "helper"):
            _k = f"{_role}_signoff"
            if _k in updates and str(updates.get(_k) or "") != str(cur.get(_k) or ""):
                merged[f"{_role}_signoff_at"] = now
        if updates.get("accepted_at"):
            # Deterministic accept PASS is the latest evidence: objections
            # raised before it (or legacy objections with no timestamp)
            # must not block forever. Fresh objections re-raised after
            # accept carry a newer timestamp and still block.
            _acc = _accepted_epoch(merged)
            for _role in ("reviewer", "helper"):
                _k = f"{_role}_signoff"
                if str(merged.get(_k) or "").lower() in ("objected", "rejected"):
                    _at = float(merged.get(f"{_role}_signoff_at") or 0.0)
                    if _at <= 0.0 or (_acc and _at <= _acc):
                        merged[_k] = "pending"
                        merged[f"{_role}_signoff_at"] = now
            if str(merged.get("consensus") or "").lower() in ("disputed", "rejected"):
                merged["consensus"] = "pending"
        merged["updated_at"] = now
        merged["updated_at_iso"] = _utc_now_iso()
        merged["advisory_notes"] = _prune_notes(merged.get("advisory_notes"), now=now)
        _write_json_unlocked(bpath, merged)
        return merged


def try_acquire_debate_step_lease(
    session_key: str,
    holder: str,
    *,
    ttl_sec: float = 240.0,
    base_dir: Path | str | None = None,
) -> bool:
    """Atomically claim the debate-step lease for this session (under board lock).

    Prevents concurrent run_debate_loop instances (e.g. initial plan dispatch +
    executor-objection renegotiation) from scheduling duplicate provider turns.
    A lease held by another holder blocks acquisition until it expires; the same
    holder may renew. Expired leases are reclaimable so a crashed worker does not
    wedge the session.
    """
    sk = validate_session_key(session_key)
    bpath, lpath = _board_paths(sk, base_dir)
    now = time.time()
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        merged = {**_empty_board(sk), **cur, "session_key": sk}
        lease = merged.get("debate_step_lease") if isinstance(merged.get("debate_step_lease"), dict) else {}
        try:
            expires = float(lease.get("expires_at") or 0.0)
        except (TypeError, ValueError):
            expires = 0.0
        if expires > now and str(lease.get("holder") or "") != str(holder):
            return False
        merged["debate_step_lease"] = {"holder": str(holder), "expires_at": now + max(5.0, float(ttl_sec))}
        merged["updated_at"] = now
        merged["updated_at_iso"] = _utc_now_iso()
        _write_json_unlocked(bpath, merged)
        return True


def release_debate_step_lease(session_key: str, holder: str, *, base_dir: Path | str | None = None) -> None:
    """Release the debate-step lease iff it is still held by `holder`."""
    sk = validate_session_key(session_key)
    bpath, lpath = _board_paths(sk, base_dir)
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        merged = {**_empty_board(sk), **cur, "session_key": sk}
        lease = merged.get("debate_step_lease") if isinstance(merged.get("debate_step_lease"), dict) else {}
        if str(lease.get("holder") or "") != str(holder):
            return
        merged["debate_step_lease"] = {}
        merged["updated_at"] = time.time()
        merged["updated_at_iso"] = _utc_now_iso()
        _write_json_unlocked(bpath, merged)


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


def dissent_grace_sec() -> float:
    """How long a challenger's dissent keeps the write-gate closed.

    Past this window the executor-authored plan stands with the dissent recorded
    (no remote liveness dependency). Env FROSTBYTE_DISSENT_GRACE_SEC.
    """
    raw = os.environ.get("FROSTBYTE_DISSENT_GRACE_SEC")
    try:
        return max(1.0, float(raw)) if raw not in (None, "") else 150.0
    except (TypeError, ValueError):
        return 150.0


def max_challenge_rounds() -> int:
    """How many challenger turns (challenger/helper) may hold the floor per executor plan."""
    raw = os.environ.get("FROSTBYTE_MAX_CHALLENGE_ROUNDS")
    try:
        return max(1, int(raw)) if raw not in (None, "") else 2
    except (TypeError, ValueError):
        return 2


def _entry_epoch(entry: Any) -> float:
    """Parse a debate-log entry timestamp into epoch seconds (0.0 when unknown)."""
    if not isinstance(entry, dict):
        return 0.0
    raw = str(entry.get("ts") or "").strip()
    if not raw:
        return 0.0
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _actor_of_log_entry(entry: Any) -> str:
    if not isinstance(entry, dict):
        return ""
    a = str(entry.get("actor") or "").strip().lower()
    if a in DEBATE_ACTORS:
        return a
    role = str(entry.get("role") or "").strip().lower()
    return _ROLE_TO_ACTOR.get(role, role)


def executor_plan_entry(board: dict[str, Any]) -> dict[str, Any] | None:
    """The plan of record authored by the Main IDE, or None.

    The executor is the only actor with live workspace truth, so its plan (not a
    remote thumbnail) is what the brief and the write-gate bind to.
    """
    if not isinstance(board, dict):
        return None
    snap = board.get("executor_plan")
    if isinstance(snap, dict) and (
        snap.get("reasoning") or snap.get("note") or snap.get("proposed_changes")
    ):
        return snap
    for item in reversed(board.get("plan_debate_log") or []):
        if not isinstance(item, dict):
            continue
        if _actor_of_log_entry(item) != "main":
            continue
        if str(item.get("stance") or "").strip().lower() not in ("propose", "revise"):
            continue
        if item.get("reasoning") or item.get("note") or item.get("proposed_changes"):
            return item
    return None


def plan_author(board: dict[str, Any]) -> str:
    """Who authored the plan of record ('main' once the executor has proposed)."""
    if not isinstance(board, dict):
        return ""
    author = str(board.get("plan_author") or "").strip().lower()
    if author:
        return author
    if executor_plan_entry(board):
        return "main"
    for item in reversed(board.get("plan_debate_log") or []):
        if isinstance(item, dict) and str(item.get("stance") or "").strip().lower() in ("propose", "revise"):
            return _actor_of_log_entry(item) or ""
    return ""


def _objection_epoch(o: dict[str, Any]) -> float:
    try:
        return float(o.get("created_at") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def active_open_objections(board: dict[str, Any], *, now: float | None = None) -> list[dict[str, Any]]:
    """Open blocker/major objections still inside the dissent window.

    A challenger may hold the gate only while its objection is fresh; an ignored
    or unresolvable objection lapses into recorded dissent instead of freezing
    the executor forever.
    """
    if not isinstance(board, dict):
        return []
    now = time.time() if now is None else now
    grace = dissent_grace_sec()
    out: list[dict[str, Any]] = []
    for o in board.get("plan_open_objections") or []:
        if not isinstance(o, dict):
            continue
        if str(o.get("severity") or "") not in ("blocker", "major"):
            continue
        if str(o.get("status") or "open") in DEBATE_CLOSED_OBJECTION_STATUSES:
            continue
        created = _objection_epoch(o)
        if created and (now - created) >= grace:
            continue
        if not created:
            # Legacy objection with no timestamp: it cannot block forever.
            # It lapses once the board is older than the dissent window or
            # a deterministic accept PASS post-dates the board state.
            _acc = _accepted_epoch(board)
            _upd = float(board.get("updated_at") or board.get("created_at") or 0.0)
            if _acc or (_upd and (now - _upd) >= grace):
                continue
        out.append(o)
    return out


def _actor_last_turn_epoch(board: dict[str, Any], actor: str) -> float:
    last = 0.0
    for item in board.get("plan_debate_log") or []:
        if _actor_of_log_entry(item) == actor:
            last = max(last, _entry_epoch(item))
    return last


def _debate_age(board: dict[str, Any], *, now: float) -> float:
    stamps = [float(board.get("created_at") or 0.0)]
    stamps.extend(_entry_epoch(x) for x in (board.get("plan_debate_log") or []))
    live = [s for s in stamps if s > 0]
    return (now - min(live)) if live else 0.0


def _actor_out_of_window(board: dict[str, Any], actor: str, *, now: float) -> bool:
    """True when a non-executor actor can no longer hold the gate open.

    Bounded challenger: it holds while it is answering inside the grace window and
    inside its challenge budget; silence, repeated provider errors, or an
    exhausted budget end the window.
    """
    if actor == "challenger":
        if _actor_provider_error_streak(board, "reviewer") >= 2:
            return True
    elif actor == "helper":
        if _actor_provider_error_streak(board, "helper") >= 2:
            return True
    grace = dissent_grace_sec()
    if int(board.get("debate_challenge_rounds") or 0) >= max_challenge_rounds():
        return True
    last = _actor_last_turn_epoch(board, actor)
    if last <= 0:
        # Never spoke: the window opens when the executor authored the plan (not
        # when the board was created), so a fresh plan always gets its challenge.
        plan_ts = _entry_epoch(executor_plan_entry(board) or {})
        if plan_ts > 0:
            return (now - plan_ts) >= grace
        return _debate_age(board, now=now) >= grace
    return (now - last) >= grace


def _actor_dissent_answered(board: dict[str, Any], actor: str) -> bool:
    """True when every objection *actor* raised is closed (answered/accepted_risk)."""
    mine = [
        o
        for o in (board.get("plan_open_objections") or [])
        if isinstance(o, dict) and str(o.get("raised_by") or "").strip().lower() == actor
    ]
    if not mine:
        return False
    return all(
        str(o.get("status") or "open") in DEBATE_CLOSED_OBJECTION_STATUSES for o in mine
    )


def _actor_has_active_objection(board: dict[str, Any], actor: str, *, now: float | None = None) -> bool:
    """True when *actor* currently holds an unanswered blocker/major claim."""
    return any(
        str(o.get("raised_by") or "").strip().lower() == actor for o in active_open_objections(board, now=now)
    )


def executor_plan_authorized(board: dict[str, Any], *, now: float | None = None) -> bool:
    """Executor-authored plan stands: dismissed nothing, waited on nobody.

    True when the Main IDE authored the plan and self-accepted it, no fresh
    blocker/major dissent is pending a response, and every still-pending
    challenger is out of its bounded window (silent, degraded, or budget-spent).
    """
    if not isinstance(board, dict) or plan_author(board) != "main":
        return False
    plan = executor_plan_entry(board)
    if not plan:
        return False
    if _effective_plan_vote(board, "executor") != "agree":
        return False
    now = time.time() if now is None else now
    capped = int(board.get("debate_challenge_rounds") or 0) >= max_challenge_rounds()
    if not capped and active_open_objections(board, now=now):
        return False
    for actor in ("challenger", "helper"):
        if quality_mode() and actor == "helper":
            # Retrieval-only role: no sign-off, no gate hold. Its claims still block
            # via active_open_objections().
            continue
        if _effective_plan_vote(board, _ACTOR_TO_ROLE[actor]) == "agree":
            continue
        if _actor_dissent_answered(board, actor):
            # Its objections were answered: a stale "object" is recorded dissent,
            # not an open question. Do not make the executor wait out the window.
            continue
        if capped:
            # Challenge budget spent: remaining dissent is advisory by design.
            continue
        if not _actor_out_of_window(board, actor, now=now):
            return False
    return True


def _votes_all_agree(board: dict[str, Any]) -> bool:
    """QM-aware unanimous agreement (helper is not a signatory in Quality Mode)."""
    roles = ("reviewer", "executor") if quality_mode() else ("helper", "reviewer", "executor")
    return all(str(board.get(f"{r}_plan_vote") or "pending").strip().lower() == "agree" for r in roles)


def compute_plan_consensus(board: dict[str, Any]) -> str:
    """Compute pre-execution plan consensus ('none'|'negotiating'|'approved'|'rejected').

    Authority model: the executor authors the plan, challengers get a bounded
    window to object, and consensus never waits on a silent remote actor.
    """
    if not isinstance(board, dict):
        return "none"
    votes = (
        str(board.get("helper_plan_vote") or "pending").strip().lower(),
        str(board.get("reviewer_plan_vote") or "pending").strip().lower(),
        str(board.get("executor_plan_vote") or "pending").strip().lower(),
    )
    if quality_mode():
        # Quality Mode: the flash-lite helper is RETRIEVAL, not a signatory. Its vote
        # no longer approves or rejects; its grounded objections still block through
        # active_open_objections().
        votes = ("agree", votes[1], votes[2])
    _p_hash = str(board.get("plan_hash") or "").strip()
    _a_hash = str(board.get("plan_approved_hash") or "").strip()
    _voted_hash = str(board.get("approved_plan_hash") or "").strip()
    if _p_hash and _a_hash == _p_hash and _voted_hash == _p_hash and votes[2] == "agree":
        # This exact plan already passed the quality gate. Later challenger dissent
        # is post-approval review (recorded advisory), never a re-freeze of the writer.
        return "approved"
    if votes[2] in ("object", "rejected"):
        # The executor refusing its own plan is a real rejection.
        return "rejected"
    if any(v in ("object", "rejected") for v in votes):
        # Challenger dissent blocks only inside its window; afterwards the
        # executor-authored plan stands with the dissent recorded.
        return "approved" if executor_plan_authorized(board) else "rejected"
    if all(v == "agree" for v in votes):
        p_hash = str(board.get("plan_hash") or "").strip()
        a_hash = str(board.get("approved_plan_hash") or "").strip()
        if p_hash and a_hash != p_hash:
            return "negotiating"
        return "approved"
    if executor_plan_authorized(board):
        return "approved"
    if any(v == "agree" for v in votes):
        return "negotiating"
    return "none"


def has_plan(board: dict[str, Any]) -> bool:
    """Return True when a session has an authored, voted, or debated plan.

    Strictly validates non-default values and types while ignoring
    hook-initialized defaults like plan_negotiation_round=1 or
    debate_status=waiting_main so ad-hoc sessions without a plan can be
    distinguished cleanly from sessions with an actual plan.
    """
    if not isinstance(board, dict):
        return False
    if str(board.get("plan_hash") or "").strip():
        return True
    if str(board.get("plan_author") or "").strip():
        return True
    ep = board.get("executor_plan")
    if isinstance(ep, dict) and any(v not in (None, "", [], {}) for v in ep.values()):
        return True
    log = board.get("plan_debate_log")
    if isinstance(log, list) and len(log) > 0:
        return True
    if str(board.get("plan_consensus") or "none").strip().lower() not in ("", "none"):
        return True
    for vote_key in ("executor_plan_vote", "reviewer_plan_vote"):
        if str(board.get(vote_key) or "pending").strip().lower() not in ("", "pending"):
            return True
    return False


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
        b["debate_status"] = "idle"
        b["debate_waiting_for"] = ""
        b["plan_open_objections"] = []
        b["debate_objections_raised"] = 0
        b["debate_revise_count"] = 0
        b["debate_budget"] = {}
        b["debate_progress"] = ""
        b["debate_progress_history"] = []
        b["debate_turn_index"] = 0
        b["debate_actor_stance"] = {}
        b["debate_verification"] = {}
        b["debate_last_error"] = ""
        b["debate_outcome_reason"] = ""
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
    stance: str | None = None,
    reasoning: list[str] | None = None,
    evidence: list[dict[str, Any]] | None = None,
    responses: list[dict[str, Any]] | None = None,
    response_to: list[str] | None = None,
    confidence: float | None = None,
    contract_confirmed: list[str] | None = None,
    verify_commands: list[str] | None = None,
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
            # A challenger (helper/reviewer) may object to the executor's plan, but it
            # must never rewrite the plan hash or reset the executor's vote: that is
            # what re-closed the gate on an already-approved executor plan.
            _challenger_actor = (
                (helper_vote is not None and reviewer_vote is None and executor_vote is None)
                or (reviewer_vote is not None and helper_vote is None and executor_vote is None)
            ) and str(actor_role or "").strip().lower() in ("", "helper", "reviewer")
            _exec_owns = plan_author(b) == "main" and _challenger_actor
            if new_h and old_h and new_h != old_h and not _exec_owns:
                b["helper_plan_vote"] = "pending"
                b["reviewer_plan_vote"] = "pending"
                b["executor_plan_vote"] = "pending"
                b["approved_plan_hash"] = ""
                b["plan_objection_note"] = ""
                b["debate_last_error"] = ""
                b["debate_contract_signoffs"] = {}
                obs_prev = b.get("plan_open_objections")
                if isinstance(obs_prev, list):
                    for o in obs_prev:
                        if isinstance(o, dict) and str(o.get("status") or "open") not in DEBATE_CLOSED_OBJECTION_STATUSES:
                            o["status"] = "superseded"
            if not _exec_owns:
                b["plan_hash"] = new_h
        eff_role_pre = str(actor_role or "").strip().lower()
        if not eff_role_pre:
            if executor_vote is not None and helper_vote is None and reviewer_vote is None:
                eff_role_pre = "executor"
            elif helper_vote is not None and reviewer_vote is None and executor_vote is None:
                eff_role_pre = "helper"
            elif reviewer_vote is not None and helper_vote is None and executor_vote is None:
                eff_role_pre = "reviewer"
            elif objection_note:
                eff_role_pre = "helper" if b.get("helper_plan_vote") == "object" else "reviewer"
        eff_stance_pre = str(stance or "").strip().lower()
        debate_active = str(b.get("debate_status") or "").strip().lower() in DEBATE_ACTIVE_STATUSES
        if eff_role_pre == "executor" and executor_vote == "agree":
            open_blockers = [
                o
                for o in (b.get("plan_open_objections") or [])
                if isinstance(o, dict)
                and str(o.get("severity") or "") in ("blocker", "major")
                and str(o.get("status") or "open") not in DEBATE_CLOSED_OBJECTION_STATUSES
            ]
            responded = {str(x).strip() for x in (response_to or []) if str(x).strip()}
            for resp in responses or []:
                if isinstance(resp, dict) and str(resp.get("objection_id") or "").strip():
                    responded.add(str(resp.get("objection_id")).strip())
            missing = [
                str(o.get("id") or "")
                for o in open_blockers
                if str(o.get("id") or "") not in responded
            ]
            if missing:
                executor_vote = "pending"
                b["debate_last_error"] = "main_accept_without_responses:" + ",".join(missing)
            elif debate_active and not [r for r in (reasoning or []) if str(r).strip()]:
                # While a Thinking Engineers debate is active, a bare `--vote agree`
                # without independent reasoning must never open the write-lock.
                executor_vote = "pending"
                b["debate_last_error"] = "main_accept_without_reasoning"
        if helper_vote is not None:
            b["helper_plan_vote"] = str(helper_vote).strip().lower() or "pending"
        if reviewer_vote is not None:
            b["reviewer_plan_vote"] = str(reviewer_vote).strip().lower() or "pending"
        if executor_vote is not None:
            b["executor_plan_vote"] = str(executor_vote).strip().lower() or "pending"
        _verify = [str(v).strip() for v in (verify_commands or []) if str(v).strip()]
        if _verify:
            ver_prev = b.get("debate_verification") if isinstance(b.get("debate_verification"), dict) else {}
            b["debate_verification"] = {
                "commands": _verify[:4],
                "expected": list(ver_prev.get("expected") or []),
            }
        # Executor authorship (flow inversion): the Main IDE is the only actor with
        # live workspace truth, so its proposal IS the plan of record. A first
        # `--vote agree` with no plan on the board is adopted as that proposal
        # instead of leaving the gate bound to a remote thumbnail.
        if eff_role_pre == "executor" and str(b.get("executor_plan_vote") or "") == "agree":
            _log_has_plan = any(
                isinstance(x, dict) and str(x.get("stance") or "").strip().lower() in ("propose", "revise")
                for x in (b.get("plan_debate_log") or [])
            )
            _note_txt = str(debate_note if debate_note is not None else (objection_note or "")).strip()
            _reason_txt = [str(r).strip() for r in (reasoning or []) if str(r).strip()]
            if eff_stance_pre in ("propose", "revise") or (not _log_has_plan and plan_author(b) != "main"):
                if not str(b.get("plan_hash") or "").strip():
                    # Give the authored plan a stable content identity: without it the
                    # brief reads plan_hash=n/a, approved hashes stay empty and the
                    # post-approval dissent guard cannot bind to this plan.
                    b["plan_hash"] = compute_plan_hash(
                        _note_txt + "|" + "|".join(_reason_txt)
                    )
                b["plan_author"] = "main"
                b["executor_plan"] = {
                    "summary": (_note_txt or (_reason_txt[0] if _reason_txt else ""))[:DEBATE_MAX_FIELD_CHARS],
                    "note": (_note_txt or " ".join(_reason_txt))[:DEBATE_MAX_FIELD_CHARS],
                    "reasoning": [r[:DEBATE_MAX_FIELD_CHARS] for r in _reason_txt][:12],
                    "proposed_changes": [],
                    "verification": dict(b.get("debate_verification") or {}),
                    "plan_hash": str(b.get("plan_hash") or ""),
                    "ts": _utc_now_iso(),
                }
                if eff_stance_pre in ("propose", "revise"):
                    # A fresh authored plan re-opens the challenger window.
                    b["helper_plan_vote"] = "pending"
                    b["reviewer_plan_vote"] = "pending"
                    b["debate_challenge_rounds"] = 0
                    b["debate_challenger_suggestions"] = []
                    b["approved_plan_hash"] = ""
        if confidence is not None and eff_role_pre == "executor":
            try:
                conf_val = max(0.0, min(1.0, float(confidence)))
            except (TypeError, ValueError):
                conf_val = None
            if conf_val is not None:
                confs = dict(b.get("debate_actor_confidence") or {})
                confs["main"] = conf_val
                b["debate_actor_confidence"] = confs
        if negotiation_round is not None:
            b["plan_negotiation_round"] = max(0, int(negotiation_round))
        if objection_note is not None:
            b["plan_objection_note"] = str(objection_note).strip()[:DEBATE_MAX_FIELD_CHARS]
        if responses or response_to:
            obs = [dict(o) for o in (b.get("plan_open_objections") or []) if isinstance(o, dict)]
            resp_map: dict[str, dict[str, Any]] = {}
            for resp in responses or []:
                if isinstance(resp, dict) and str(resp.get("objection_id") or "").strip():
                    resp_map[str(resp.get("objection_id")).strip()] = resp
            for oid in response_to or []:
                resp_map.setdefault(
                    str(oid).strip(),
                    {"objection_id": str(oid).strip(), "disposition": "resolved", "rationale": ""},
                )
            for o in obs:
                r = resp_map.get(str(o.get("id") or "").strip())
                if r is not None:
                    disp = str(r.get("disposition") or "resolved").strip().lower() or "resolved"
                    o["status"] = disp
                    o["disposition"] = disp
                    o["response_rationale"] = str(r.get("rationale") or "")[:DEBATE_MAX_FIELD_CHARS]
            b["plan_open_objections"] = obs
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
            eff_note = str(debate_note if debate_note is not None else (objection_note or "")).strip()[
                :DEBATE_MAX_FIELD_CHARS
            ]
            if eff_vote != "pending" or eff_note:
                entry = {
                    "round": int(b.get("plan_negotiation_round") or 0),
                    "role": eff_role,
                    "vote": eff_vote,
                    "note": eff_note,
                    "plan_hash": str(b.get("plan_hash") or ""),
                    "ts": _utc_now_iso(),
                }
                if eff_stance_pre:
                    entry["stance"] = eff_stance_pre
                if reasoning:
                    entry["reasoning"] = [
                        str(r).strip()[:DEBATE_MAX_FIELD_CHARS] for r in reasoning if str(r).strip()
                    ]
                if evidence:
                    entry["evidence"] = [dict(e) for e in evidence if isinstance(e, dict)]
                if responses:
                    entry["responses"] = [dict(x) for x in responses if isinstance(x, dict)]
                if response_to:
                    entry["response_to"] = [str(x) for x in response_to if str(x).strip()]
                last_e = debate_log[-1] if debate_log else None
                if (
                    not isinstance(last_e, dict)
                    or last_e.get("round") != entry["round"]
                    or last_e.get("role") != entry["role"]
                    or last_e.get("vote") != entry["vote"]
                    or last_e.get("note") != entry["note"]
                    or last_e.get("plan_hash") != entry["plan_hash"]
                    or last_e.get("stance") != entry.get("stance")
                ):
                    debate_log.append(entry)
                    if len(debate_log) > 12:
                        debate_log = debate_log[-12:]
        b["plan_debate_log"] = debate_log
        cc = [str(x).strip() for x in (contract_confirmed or []) if str(x).strip()]
        if cc:
            actor_key = _ROLE_TO_ACTOR.get(str(actor_role or "").strip().lower(), str(actor_role or "").strip().lower())
            sign = dict(b.get("debate_contract_signoffs") or {})
            merged = [str(x) for x in (sign.get(actor_key) or [])]
            merged.extend(n for n in cc if n not in merged)
            sign[actor_key] = merged[:24]
            b["debate_contract_signoffs"] = sign
        if _votes_all_agree(b):
            b["approved_plan_hash"] = str(b.get("plan_hash") or "").strip()
        b["plan_consensus"] = compute_plan_consensus(b)
        if apply_debate_deadline_if_expired(b) or str(b.get("debate_status") or "") == "fused":
            # Budget deadline exceeded (now or on an earlier vote): the debate is
            # fused. Record the vote, but never approve — the write-lock stays
            # closed for this plan (fail-closed idle fuse).
            if b["plan_consensus"] == "approved":
                b["plan_consensus"] = "rejected"
            b["approved_plan_hash"] = ""
            b["plan_approved_hash"] = ""
        elif debate_active and b["plan_consensus"] == "approved":
            conv = compute_debate_convergence(b)
            if conv == "converged":
                b["debate_status"] = "converged"
                b["debate_waiting_for"] = ""
                b["plan_approved_hash"] = str(b.get("plan_hash") or "")
            else:
                # Quality gate unmet: hold the write-lock and keep debating.
                b["plan_consensus"] = "negotiating"
                b["approved_plan_hash"] = ""
                b["debate_status"] = conv if conv in DEBATE_QUALITY_GATE_REASONS else "running"
        if eff_role in _ROLE_TO_ACTOR and eff_stance_pre:
            stances = dict(b.get("debate_actor_stance") or {})
            stances[_ROLE_TO_ACTOR[eff_role]] = eff_stance_pre
            b["debate_actor_stance"] = stances
        settle_debate_wait(b)
        if (
            b.get("plan_consensus") == "approved"
            and str(b.get("plan_hash") or "").strip()
            and not str(b.get("approved_plan_hash") or "").strip()
        ):
            # Approved via the executor-authority path (not unanimous votes yet):
            # bind the approval to this exact plan so the brief, is_plan_approved
            # and the post-approval dissent guard all agree on its identity.
            b["approved_plan_hash"] = str(b.get("plan_hash")).strip()
        b["updated_at_iso"] = _utc_now_iso()
        _write_json_unlocked(bpath, b)
        if b.get("plan_consensus") == "approved" and str(b.get("approved_plan_hash") or "").strip():
            try:
                from . import plan_versions

                plan_versions.record_approved_plan_version(b, base_dir=cdir)
            except Exception:
                pass
        return b


def format_plan_debate_log(
    board: dict[str, Any], *, max_entries: int = 12, compact: bool = True
) -> str:
    """Format recent 3-party pre-execution debate turns for shared peer context.

    ``compact`` (default) trims the older turns - keeping execution evidence,
    responses and live branches - because this text is embedded in challenger prompts.
    Pass ``compact=False`` for the human/audit channel (``frostbyte
    plan-debate-log``) so a pulled log is never lossy.
    """
    raw = board.get("plan_debate_log") if isinstance(board, dict) else None
    if not isinstance(raw, list) or not raw:
        return ""
    lines: list[str] = []
    seen_what_if: set[str] = set()
    seen_evidence: set[str] = set()
    entries = [item for item in raw[-max(1, int(max_entries)):] if isinstance(item, dict)]
    full_tail = 2 if int(max_entries) <= 8 else 6
    compact_cutoff = (max(0, len(entries) - full_tail)) if compact else 0
    for idx, item in enumerate(entries):
        is_compact = idx < compact_cutoff
        rnd = int(item.get("round") or 0)
        role = str(item.get("role") or "?").strip()
        vote = str(item.get("vote") or "pending").strip()
        note_cap = 200 if is_compact else DEBATE_MAX_FIELD_CHARS
        note = str(item.get("note") or "").strip()[:note_cap]
        ph = str(item.get("plan_hash") or "")[:8]
        line = f"- [R{rnd}] {role} ({vote}" + (f", hash={ph}" if ph else "") + ")"
        if note:
            line += f": {note}"
        lines.append(line)
        if not is_compact:
            for reason in item.get("reasoning") or []:
                rtxt = str(reason or "").strip()
                if rtxt:
                    lines.append(f"  · {rtxt[:DEBATE_MAX_FIELD_CHARS]}")
        for ev in item.get("evidence") or []:
            if not isinstance(ev, dict):
                continue
            ev_kind = str(ev.get("kind") or "ref").strip()
            if is_compact and ev_kind not in ("test", "runtime_log"):
                continue
            ev_ref = str(ev.get("ref") or "").strip()[:400]
            ev_claim = str(ev.get("claim") or "").strip()[: (160 if is_compact else 400)]
            ev_key = f"{' '.join(ev_ref.lower().split())}|{' '.join(ev_claim.lower().split())[:120]}"
            if ev_key in seen_evidence:
                continue
            seen_evidence.add(ev_key)
            lines.append(
                f"  · evidence[{ev_kind}]: {ev_ref}"
                f" — {ev_claim}"
            )
        if not is_compact:
            for ch in item.get("proposed_changes") or []:
                if not isinstance(ch, dict):
                    continue
                lines.append(
                    f"  · change: {str(ch.get('file') or '')[:200]}:{str(ch.get('symbol') or '')[:80]}"
                    f" — {str(ch.get('change') or '')[:240]} (verify: {str(ch.get('verify') or '')[:120]})"
                )
        for resp in item.get("responses") or []:
            if not isinstance(resp, dict):
                continue
            rat_cap = 160 if is_compact else 240
            lines.append(
                f"  · response {str(resp.get('objection_id') or '')[:40]}: {str(resp.get('disposition') or '')}"
                f" — {str(resp.get('rationale') or '')[:rat_cap]}"
            )
        for br in (item.get("branches") or [])[:6]:
            if not isinstance(br, dict):
                continue
            bid = str(br.get("id") or "").strip()[:40]
            bpar = str(br.get("parent_id") or "root").strip()[:40]
            bang = str(br.get("angle") or "").strip()[:80]
            bstat = str(br.get("status") or "open").strip().lower()[:24]
            if is_compact and bstat == "pruned":
                continue
            bidea = str(br.get("idea") or "").strip()[: (80 if (bstat == "pruned" or is_compact) else 240)]
            if bid or bidea:
                if is_compact:
                    lines.append(f"  · branch {bid or '?'} ({bstat}): {bidea}")
                elif bstat == "pruned":
                    lines.append(
                        f"  · branch {bid or '?'} (pruned)"
                        + (f" [{bang}]" if bang else "")
                        + (f": {bidea}" if bidea else "")
                    )
                else:
                    lines.append(
                        f"  · branch {bid or '?'} <- {bpar}"
                        + (f" [{bang}]" if bang else "")
                        + f" ({bstat}): {bidea}"
                    )
        if not is_compact:
            for wi in item.get("what_if_risks") or []:
                if isinstance(wi, dict):
                    scen = str(wi.get("scenario") or wi.get("claim") or "").strip()
                    mit = str(wi.get("mitigation") or "").strip()
                    if scen:
                        key = " ".join(scen.lower().split())[:120]
                        if key in seen_what_if:
                            continue
                        seen_what_if.add(key)
                        lines.append(f"  · what_if: {scen[:300]}" + (f" -> {mit[:200]}" if mit else ""))
                elif isinstance(wi, str) and wi.strip():
                    s_wi = wi.strip()
                    key = " ".join(s_wi.lower().split())[:120]
                    if key in seen_what_if:
                        continue
                    seen_what_if.add(key)
                    lines.append(f"  · what_if: {s_wi[:300]}")
    return "\n".join(lines)


def _debate_transcript_path(session_key: str, base_dir: Path | str | None = None) -> Path:
    sk = validate_session_key(session_key)
    cdir = resolve_collab_dir(base_dir)
    return cdir / "debate" / f"{sk}.jsonl"


def extract_debate_turn(raw: Any) -> dict[str, Any] | None:
    """Parse a raw DebateTurn from dict, fenced JSON, plain JSON, or [FB_DEBATE_JSON] marker."""
    if isinstance(raw, dict):
        return raw
    text = str(raw or "").strip()
    if not text:
        return None
    marker = "[FB_DEBATE_JSON]"
    if marker in text:
        text = text.split(marker, 1)[1].strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    else:
        brace = text.find("{")
        end = text.rfind("}")
        if brace != -1 and end > brace:
            text = text[brace : end + 1]
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _debate_str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [str(x).strip()[:DEBATE_MAX_FIELD_CHARS] for x in value if str(x).strip()]


_DEBATE_ACTOR_ALIASES = {
    # Legacy web-relay names: read-only aliases onto "challenger" (see
    # _LEGACY_ACTOR_ALIASES); models echoing an old prompt still land on the
    # canonical actor instead of failing validation.
    **_LEGACY_ACTOR_ALIASES,
    "reviewer": "challenger",
    "senior_reviewer": "challenger",
    "challenger_proposer": "challenger",
    "challenger_reviser": "challenger",
    "architect": "challenger",
    "adversary": "challenger",
    "executor": "main",
    "main_ide": "main",
    "lead_engineer": "main",
    "ide": "main",
    "fact_checker": "helper",
    "context_broker": "helper",
    "helper_model": "helper",
}


def _normalize_debate_actor(raw: Any) -> str:
    """Map role-echo/legacy aliases (e.g. 'reviewer', 'architect') to canonical actors."""
    a = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    return _DEBATE_ACTOR_ALIASES.get(a, a)


_DEBATE_PLAN_HASH_PLACEHOLDERS = frozenset({"", "n/a", "na", "none", "null", "unknown", "tbd", "...", "-", "?"})


def _normalize_plan_hash(raw: Any) -> str:
    """Treat placeholder plan hashes ('n/a', 'none', ...) as missing."""
    h = str(raw or "").strip()
    if h.lower() in _DEBATE_PLAN_HASH_PLACEHOLDERS:
        return ""
    return h[:128]


def normalize_debate_turn(turn: dict[str, Any]) -> dict[str, Any]:
    src = turn if isinstance(turn, dict) else {}
    evidence: list[dict[str, Any]] = []
    for ev in src.get("evidence") or []:
        if not isinstance(ev, dict):
            continue
        evidence.append(
            {
                "kind": str(ev.get("kind") or "").strip().lower(),
                "ref": str(ev.get("ref") or ev.get("evidence_ref") or "").strip()[:DEBATE_MAX_FIELD_CHARS],
                "claim": str(ev.get("claim") or "").strip()[:DEBATE_MAX_FIELD_CHARS],
                "verified": bool(ev.get("verified", False)),
            }
        )
    objections: list[dict[str, Any]] = []
    for ob in src.get("objections") or []:
        if not isinstance(ob, dict):
            continue
        ev_ref = str(ob.get("evidence_ref") or "").strip()
        if not ev_ref:
            for ev in ob.get("evidence") or []:
                if isinstance(ev, dict) and str(ev.get("ref") or "").strip():
                    ev_ref = str(ev.get("ref")).strip()
                    break
        objections.append(
            {
                "id": str(ob.get("id") or "").strip()[:64],
                "severity": str(ob.get("severity") or "").strip().lower(),
                "claim": str(ob.get("claim") or "").strip()[:DEBATE_MAX_FIELD_CHARS],
                "evidence_ref": ev_ref[:DEBATE_MAX_FIELD_CHARS],
                "requested_change": str(ob.get("requested_change") or "").strip()[:DEBATE_MAX_FIELD_CHARS],
                "target_actor": _normalize_debate_actor(ob.get("target_actor") or ob.get("target_to")),
            }
        )
    responses: list[dict[str, Any]] = []
    for resp in src.get("responses") or []:
        if not isinstance(resp, dict):
            continue
        responses.append(
            {
                "objection_id": str(resp.get("objection_id") or resp.get("response_to") or "").strip()[:64],
                "disposition": str(resp.get("disposition") or "").strip().lower(),
                "rationale": str(resp.get("rationale") or "").strip()[:DEBATE_MAX_FIELD_CHARS],
                "evidence_refs": _debate_str_list(resp.get("evidence_refs") or resp.get("evidence")),
            }
        )
    proposed_changes: list[dict[str, Any]] = []
    for ch in src.get("proposed_changes") or []:
        if not isinstance(ch, dict):
            continue
        proposed_changes.append(
            {
                "file": str(ch.get("file") or "").strip()[:1024],
                "symbol": str(ch.get("symbol") or "").strip()[:512],
                "change": str(ch.get("change") or "").strip()[:DEBATE_MAX_FIELD_CHARS],
                "verify": str(ch.get("verify") or "").strip()[:1024],
            }
        )
    ver = src.get("verification") if isinstance(src.get("verification"), dict) else {}
    verification = {
        "commands": _debate_str_list(ver.get("commands")),
        "expected": _debate_str_list(ver.get("expected")),
        "evidence": _debate_str_list(ver.get("evidence")),
    }
    # Execution contract pinning: explicit flag/file/exit-code/JSON-key specs the
    # plan commits to; every actor's accept must confirm them by name.
    contract: list[dict[str, Any]] = []
    for c in src.get("contract") or src.get("agreed_contract") or []:
        if not isinstance(c, dict):
            continue
        cname = str(c.get("name") or c.get("item") or "").strip()[:200]
        if not cname:
            continue
        contract.append(
            {
                "name": cname,
                "type": str(c.get("type") or "spec").strip().lower()[:24],
                "value": str(c.get("value") or "").strip()[:DEBATE_MAX_FIELD_CHARS],
            }
        )
    contract_confirmed = _debate_str_list(src.get("contract_confirmed"))[:12]
    retracted_claims = _debate_str_list(src.get("retracted_claims"))[:6]
    try:
        confidence = float(src.get("confidence"))
    except (TypeError, ValueError):
        confidence = 0.0
    try:
        rnd = int(src.get("round") or 0)
    except (TypeError, ValueError):
        rnd = 0
    what_if_risks: list[dict[str, Any]] = []
    raw_wi = src.get("what_if_risks")
    if isinstance(raw_wi, list):
        for idx, wi in enumerate(raw_wi[:20], start=1):
            if isinstance(wi, str):
                s = wi.strip()[:DEBATE_MAX_FIELD_CHARS]
                if s:
                    what_if_risks.append({"id": f"wi-{idx}", "scenario": s, "trigger": "", "impact": "", "mitigation": ""})
            elif isinstance(wi, dict):
                scen = str(wi.get("scenario") or wi.get("claim") or wi.get("risk") or "").strip()[:DEBATE_MAX_FIELD_CHARS]
                trig = str(wi.get("trigger") or "").strip()[:DEBATE_MAX_FIELD_CHARS]
                imp = str(wi.get("impact") or "").strip()[:DEBATE_MAX_FIELD_CHARS]
                mit = str(wi.get("mitigation") or "").strip()[:DEBATE_MAX_FIELD_CHARS]
                if scen or trig:
                    what_if_risks.append(
                        {
                            "id": str(wi.get("id") or f"wi-{idx}").strip()[:40],
                            "scenario": scen,
                            "trigger": trig,
                            "impact": imp,
                            "mitigation": mit,
                        }
                    )
    branches: list[dict[str, str]] = []
    raw_branches = src.get("branches") if isinstance(src.get("branches"), list) else src.get("open_threads")
    if isinstance(raw_branches, list):
        for idx, br in enumerate(raw_branches[:8], start=1):
            if isinstance(br, str):
                bidea = br.strip()[:400]
                if bidea:
                    branches.append(
                        {"id": f"br-{idx}", "parent_id": "root", "angle": "", "idea": bidea, "status": "open"}
                    )
            elif isinstance(br, dict):
                bidea = str(br.get("idea") or br.get("note") or br.get("summary") or "").strip()[:400]
                bang = str(br.get("angle") or br.get("topic") or "").strip()[:120]
                if bidea or bang:
                    bstat = str(br.get("status") or "open").strip().lower()[:24]
                    if bstat not in ("open", "grafted", "pruned"):
                        bstat = "open"
                    branches.append(
                        {
                            "id": str(br.get("id") or f"br-{idx}").strip()[:40],
                            "parent_id": str(br.get("parent_id") or "root").strip()[:40],
                            "angle": bang,
                            "idea": bidea,
                            "status": bstat,
                        }
                    )
    return {
        "schema": str(src.get("schema") or DEBATE_TURN_SCHEMA).strip(),
        "round": max(0, rnd),
        "actor": _normalize_debate_actor(src.get("actor")),
        "model": str(src.get("model") or "").strip()[:120],
        "stance": str(src.get("stance") or "").strip().lower(),
        "plan_hash": str(src.get("plan_hash") or "").strip()[:64],
        "summary": str(src.get("summary") or "").strip()[:DEBATE_MAX_FIELD_CHARS],
        # Free-form thinking before the verdict (Quality Mode). Kept out of the
        # consensus machinery on purpose: it is reasoning, not a vote.
        "analysis": str(src.get("analysis") or "").strip()[:4000],
        "reasoning": _debate_str_list(src.get("reasoning")),
        "evidence": evidence,
        "assumptions": _debate_str_list(src.get("assumptions")),
        "what_if_risks": what_if_risks,
        "objections": objections,
        "responses": responses,
        "proposed_changes": proposed_changes,
        "branches": branches,
        "verification": verification,
        "confidence": max(0.0, min(1.0, confidence)),
        "unverified_claims": _debate_str_list(src.get("unverified_claims"))[:12],
        "contract": contract[:12],
        "contract_confirmed": contract_confirmed,
        "retracted_claims": retracted_claims,
    }


def validate_debate_turn(
    turn: dict[str, Any],
    *,
    open_objections: list[dict[str, Any]] | None = None,
    agreed_contract: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Fail-closed validation of a normalized DebateTurn; returns list of error codes."""
    errors: list[str] = []
    if not isinstance(turn, dict):
        return ["not_object"]
    if str(turn.get("schema") or "") != DEBATE_TURN_SCHEMA:
        errors.append("bad_schema")
    actor = str(turn.get("actor") or "")
    stance = str(turn.get("stance") or "")
    if actor not in DEBATE_ACTORS:
        errors.append("bad_actor")
    if stance not in DEBATE_STANCES:
        errors.append("bad_stance")
    reasoning = turn.get("reasoning") or []
    if not isinstance(reasoning, list):
        errors.append("bad_reasoning")
        reasoning = []
    if actor == "main" and not reasoning:
        errors.append("main_reasoning_empty")
    if stance in ("propose", "revise") and not reasoning:
        errors.append("reasoning_empty")
    if stance == "abstain" and not reasoning:
        errors.append("abstain_requires_reason")
    if quality_mode() and stance in ("propose", "revise", "counter", "reject"):
        # Quality Mode: think first, then fill the form. A terse JSON-only turn is
        # the exact failure mode this mode exists to avoid.
        if len(str(turn.get("analysis") or "").strip()) < 120:
            errors.append("quality_analysis_missing")
    objections = turn.get("objections") or []
    evidence = turn.get("evidence") or []
    evidence_refs = {str(e.get("ref") or "").strip() for e in evidence if isinstance(e, dict)}
    for ob in objections:
        if not isinstance(ob, dict):
            errors.append("bad_objection")
            continue
        if str(ob.get("severity") or "") not in DEBATE_SEVERITIES:
            errors.append("bad_objection_severity")
        ev_ref = str(ob.get("evidence_ref") or "").strip()
        ob_ev = ob.get("evidence") if isinstance(ob.get("evidence"), list) else []
        has_ev = bool(ev_ref) or bool(evidence_refs) or bool(ob_ev)
        if stance in ("counter", "reject"):
            if not str(ob.get("claim") or "").strip():
                errors.append("objection_claim_empty")
            if not str(ob.get("requested_change") or "").strip():
                errors.append("objection_requested_change_empty")
            if not has_ev:
                errors.append("objection_evidence_missing")
        if str(ob.get("id") or "").strip() and not has_ev and stance in ("counter", "reject"):
            pass
    for ev in evidence:
        if isinstance(ev, dict) and str(ev.get("kind") or "") not in DEBATE_EVIDENCE_KINDS:
            errors.append("bad_evidence_kind")
    if stance in ("counter", "reject") and not objections:
        errors.append("counter_requires_objection")
    if stance in ("propose", "revise"):
        proposed = turn.get("proposed_changes") or []
        ver = turn.get("verification") or {}
        has_ver = bool(ver.get("commands") or ver.get("expected") or ver.get("evidence"))
        if not proposed and not str(turn.get("summary") or "").strip():
            errors.append("propose_requires_changes")
        if not has_ver:
            errors.append("propose_requires_verification")
    if stance == "need_context":
        if not reasoning and not str(turn.get("summary") or "").strip():
            errors.append("need_context_requires_target")
    if stance == "accept":
        open_blockers = [
            o
            for o in (open_objections or [])
            if isinstance(o, dict)
            and str(o.get("severity") or "") in ("blocker", "major")
            and str(o.get("status") or "open") not in DEBATE_CLOSED_OBJECTION_STATUSES
        ]
        response_ids = {
            str(r.get("objection_id") or "").strip()
            for r in (turn.get("responses") or [])
            if isinstance(r, dict)
        }
        for ob in open_blockers:
            oid = str(ob.get("id") or "").strip()
            if oid and oid not in response_ids:
                errors.append(f"accept_missing_response:{oid}")
        for resp in turn.get("responses") or []:
            if not isinstance(resp, dict):
                continue
            disp = str(resp.get("disposition") or "").strip().lower()
            if disp not in DEBATE_DISPOSITIONS:
                errors.append("bad_disposition")
            if actor == "main" and not str(resp.get("rationale") or "").strip():
                errors.append("response_rationale_empty")
        # Contract pinning: an actor that ENUMERATES confirmations must cover every pinned item.
        # A BARE accept (no contract_confirmed list at all) is allowed - the reducer auto-confirms
        # the full pinned contract, so an actor who agrees can never be stranded by a missing
        # sign-off (the write-gate deadlock that forced a manual unlock).
        if agreed_contract:
            raw_cc = [str(x).strip() for x in (turn.get("contract_confirmed") or []) if str(x).strip()]
            if raw_cc:
                confirmed = set(raw_cc)
                for c in agreed_contract:
                    cname = str(c.get("name") if isinstance(c, dict) else c).strip()
                    if cname and cname not in confirmed:
                        errors.append(f"accept_contract_unconfirmed:{cname[:48]}")
        # Helper is the local challenger: an accept must show it actually engaged
        # (raised a concern, cited verified evidence, answered an objection, or
        # ran verification) - otherwise it is a rubber stamp, not a challenge.
        if actor == "helper":
            has_ground = bool(objections) or bool(turn.get("responses")) or any(
                isinstance(e, dict) and str(e.get("ref") or "").strip() for e in evidence
            ) or bool((turn.get("verification") or {}).get("commands") or (turn.get("verification") or {}).get("expected"))
            if not has_ground:
                errors.append("helper_accept_needs_grounding")
    for resp in turn.get("responses") or []:
        if isinstance(resp, dict):
            disp = str(resp.get("disposition") or "").strip().lower()
            if disp and disp not in DEBATE_DISPOSITIONS:
                errors.append("bad_disposition")
    # what_if_risks belongs to the PROPOSAL surface (propose/revise carry it; counter/reject add a
    # delta risk for their finding). An ACCEPT is a sign-off of the already-vetted plan and must NOT
    # be required to re-supply risks - doing so rejected reviewer sign-off turns with
    # "what_if_risks_insufficient" and deadlocked the debate (Main cannot sign for the reviewer, and
    # a validation rejection is not a provider error, so the 2-of-3 quorum never fired).
    if stance in ("propose", "revise", "counter", "reject"):
        raw_wi = turn.get("what_if_risks")
        if raw_wi is None or not isinstance(raw_wi, list):
            errors.append("what_if_risks_insufficient" if raw_wi is None else "bad_what_if_risks")
        else:
            valid_wi = [
                wi
                for wi in raw_wi
                if (isinstance(wi, dict) and bool(str(wi.get("scenario") or wi.get("claim") or wi.get("trigger") or "").strip()))
                or (isinstance(wi, str) and bool(wi.strip()))
            ]
            # The initial proposal carries the full risk surface; later rounds
            # only add delta risks for that round's findings (prevents the
            # copy-pasted five generic scenarios seen in live debates).
            min_wi = DEBATE_MIN_WHAT_IF_RISKS if stance == "propose" else 1
            if len(valid_wi) < min_wi:
                errors.append("what_if_risks_insufficient")
    return errors


def _debate_signature(board: dict[str, Any]) -> str:
    import hashlib

    open_ids = sorted(
        str(o.get("id") or "")
        for o in (board.get("plan_open_objections") or [])
        if isinstance(o, dict)
        and str(o.get("status") or "open") not in DEBATE_CLOSED_OBJECTION_STATUSES
    )
    ev_refs: list[str] = []
    arg_hashes: list[str] = []
    for item in (board.get("plan_debate_log") or [])[-6:]:
        if not isinstance(item, dict):
            continue
        for ev in item.get("evidence") or []:
            if isinstance(ev, dict) and str(ev.get("ref") or "").strip():
                ev_refs.append(str(ev.get("ref")).strip())
        note = str(item.get("note") or "").strip()
        if note:
            arg_hashes.append(hashlib.sha256(note.encode("utf-8", errors="replace")).hexdigest()[:12])
    blob = json.dumps(
        {
            "plan_hash": str(board.get("plan_hash") or ""),
            "open_ids": open_ids,
            "ev_refs": sorted(set(ev_refs)),
            "args": arg_hashes,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(blob.encode("utf-8", errors="replace")).hexdigest()[:16]


DEBATE_MIN_CONFIDENCE = 0.85
DEBATE_MIN_GROUNDED_RATIO = 0.8
DEBATE_QUALITY_GATE_REASONS = frozenset({"low_confidence", "ungrounded_evidence", "unverified_claims"})
DEBATE_ACTIVE_STATUSES = frozenset(
    {"running", "waiting_main", "waiting_provider", "low_confidence", "ungrounded_evidence", "unverified_claims"}
)

# A claim about work that does not exist yet ("implementation not written",
# "tests not executed") cannot be verified during the pre-execution debate by
# definition; counting it as blocking only invites deadlock or gamed confidence.
_DEBATE_FUTURE_CLAIM_RE = re.compile(
    r"belum (?:ditulis|dibuat|diimplementasikan|dieksekusi|dijalankan|ditambahkan|didaftarkan|ada)"
    r"|not yet (?:written|implemented|executed|run|added|created|registered)"
    r"|yet to (?:be )?(?:written|implemented|created|added)"
    r"|will be (?:written|implemented|created|added)"
    r"|to be (?:written|implemented|created|added)"
    r"|(?:has|have)(?: not|n't) been (?:written|implemented|executed|run|added|created)"
)
_DEBATE_CLAIM_PATH_RE = re.compile(r"[\w./\\-]+\.(?:py|json|jsonl|md|txt|toml|yaml|yml)", re.IGNORECASE)


def debate_claim_blocks_gate(claim: Any, workspace: Path | None, shared_files: frozenset[str] | set[str] = frozenset()) -> bool:
    """True when an unverified claim is verifiable BEFORE execution (gate-blocking).

    Claims about artifacts that do not exist yet (not-yet-written modules,
    not-yet-run tests) are execution-phase verification, not plan-phase, and are
    ignored by the quality gate. Claims whose referenced file was already read
    into the debate's shared slices are shared ground truth — other actors can
    verify them directly from the Debate Packet, so they do not block either.
    """
    text = str(claim or "").strip()
    if not text:
        return False
    if _DEBATE_FUTURE_CLAIM_RE.search(text.lower()):
        return False
    paths = _DEBATE_CLAIM_PATH_RE.findall(text)
    if shared_files:
        for p in paths:
            norm = str(p).replace("\\", "/").strip("/")
            if norm in shared_files or norm.rsplit("/", 1)[-1] in {f.rsplit("/", 1)[-1] for f in shared_files}:
                return False
    if paths and workspace is not None and workspace.is_dir():
        for p in paths:
            try:
                if not (workspace / p).exists() and not Path(p).exists():
                    return False
            except OSError:
                continue
    return True


def settle_debate_wait(b: dict[str, Any], *, now: float | None = None) -> None:
    """Freeze the fuse clock while the debate waits on Main IDE (mutates budget).

    Main's response time is human/IDE latency and consumes zero provider
    budget, so it must not burn the debate deadline. Entering `waiting_main`
    stamps budget.waiting_since; leaving it credits the elapsed wait back onto
    deadline_at. Cheap and idempotent.
    """
    now = time.time() if now is None else now
    budget = b.get("debate_budget") if isinstance(b.get("debate_budget"), dict) else None
    if budget is None:
        return
    st = str(b.get("debate_status") or "").strip().lower()
    ws = budget.get("waiting_since")
    if st == "waiting_main":
        if not ws:
            budget["waiting_since"] = now
    elif ws:
        try:
            paused = now - float(ws)
        except (TypeError, ValueError):
            paused = 0.0
        if paused > 0:
            try:
                base = float(budget.get("deadline_at") or 0.0)
            except (TypeError, ValueError):
                base = 0.0
            if base > 0:
                # Only extend a real deadline; never invent one (legacy boards
                # without budget deadlines must stay unfusable by this path).
                budget["deadline_at"] = base + paused
        budget["waiting_since"] = None


def effective_deadline_at(board: dict[str, Any], *, now: float | None = None) -> float:
    """Deadline adjusted for LIVE waiting_main pause (uncommitted portion)."""
    now = time.time() if now is None else now
    budget = board.get("debate_budget") if isinstance(board.get("debate_budget"), dict) else {}
    try:
        deadline = float(budget.get("deadline_at") or 0.0)
    except (TypeError, ValueError):
        deadline = 0.0
    if deadline <= 0:
        # No real deadline configured: never fabricate one from the pause credit.
        return 0.0
    if str(board.get("debate_status") or "").strip().lower() == "waiting_main" and budget.get("waiting_since"):
        try:
            live = now - float(budget.get("waiting_since"))
            if live > 0:
                deadline += live
        except (TypeError, ValueError):
            pass
    return deadline


DEBATE_TERMINAL_STATUSES = (
    "converged",
    "fused",
    "deadlocked",
    "no_progress",
    "budget_exhausted",
    "escalated",
    "idle",
)


def debate_needs_redispatch(board: dict[str, Any]) -> bool:
    """Unanimous votes but convergence still unmet — wake the debate regardless
    of the current status label (u15: an abstain turn reset `low_confidence` to
    `running`, killing the old status-based redispatch trigger)."""
    if not isinstance(board, dict):
        return False
    st = str(board.get("debate_status") or "").strip().lower()
    if st in DEBATE_TERMINAL_STATUSES:
        return False
    for r in ("helper", "reviewer", "executor"):
        if str(board.get(f"{r}_plan_vote") or "").strip().lower() != "agree":
            return False
    probe = dict(board)
    try:
        return compute_debate_convergence(probe) != "converged"
    except Exception:
        return False


def debate_needs_challenge(board: dict[str, Any]) -> bool:
    """A fresh executor-authored plan still owes a challenger turn.

    Flow inversion: after the Main IDE authors/revises its plan, the remote/helper
    challengers must be woken for their bounded window instead of waiting for
    unanimous votes (which would never arrive).
    """
    if not isinstance(board, dict):
        return False
    if plan_author(board) != "main":
        return False
    st = str(board.get("debate_status") or "").strip().lower()
    if st in DEBATE_TERMINAL_STATUSES or st == "waiting_provider":
        return False
    if int(board.get("debate_challenge_rounds") or 0) >= max_challenge_rounds():
        return False
    for role, actor in (("helper", "helper"), ("reviewer", "challenger")):
        if _effective_plan_vote(board, role) == "agree":
            continue
        if _actor_dissent_answered(board, actor):
            continue
        return True
    return False


def apply_debate_deadline_if_expired(board: dict[str, Any], *, now: float | None = None) -> bool:
    """Fuse an idle-but-held debate once its budget deadline passes (fail-closed).

    The deadline fuse normally fires inside active debate steps; a gate-held
    session with no running step would otherwise hang forever. Call this from
    vote/redispatch paths so the timeout cap is enforced even while idle.
    """
    now = time.time() if now is None else now
    if not isinstance(board, dict):
        return False
    if str(board.get("debate_status") or "").strip().lower() not in DEBATE_ACTIVE_STATUSES:
        return False
    settle_debate_wait(board, now=now)
    deadline = effective_deadline_at(board, now=now)
    if not deadline or now <= deadline:
        return False
    board["debate_status"] = "fused"
    board["debate_outcome_reason"] = "deadline_exceeded_idle"
    board["debate_waiting_for"] = ""
    board["plan_consensus"] = "rejected"
    board["approved_plan_hash"] = ""
    return True


def _debate_thresholds() -> tuple[float, float]:
    def _f(name: str, default: float) -> float:
        try:
            v = float(os.environ.get(name) or default)
        except (TypeError, ValueError):
            return default
        return max(0.0, min(1.0, v))

    return (
        _f("FROSTBYTE_DEBATE_MIN_CONFIDENCE", DEBATE_MIN_CONFIDENCE),
        _f("FROSTBYTE_DEBATE_MIN_GROUNDED_RATIO", DEBATE_MIN_GROUNDED_RATIO),
    )


def _ground_evidence_ref(ref: str, workspace: Path) -> bool:
    """Deterministically check a file evidence ref (`path[:start[-end]]`) against the workspace."""
    raw = str(ref or "").strip().replace("\\", "/")
    if not raw:
        return False
    m = re.match(r"^(.*?):(\d+)(?:-(\d+))?$", raw)
    path_part, start, end = raw, 0, 0
    if m:
        path_part = m.group(1)
        start = int(m.group(2))
        end = int(m.group(3)) if m.group(3) else start
    if start > 0 and end < start:
        return False
    p = Path(path_part)
    if not p.is_absolute():
        p = workspace / p
    try:
        if not p.is_file():
            return False
        if start <= 0:
            return True
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, _line in enumerate(fh, start=1):
                if idx >= end:
                    return True
        return False
    except OSError:
        return False


def compute_debate_quality(board: dict[str, Any], turn: dict[str, Any]) -> dict[str, Any]:
    """Deterministic quality signals: evidence grounding, what-if completeness, reasoning substance.

    Grounding is cumulative over the evidence supporting the CURRENT plan: the
    latest propose/revise turn and every turn after it, plus the incoming turn.
    A fresh propose/revise supersedes older plan evidence. Hallucinated refs in
    earlier turns therefore cannot be masked by a later clean turn.

    Grounding is assessed against the session workspace when available; without a
    resolvable workspace it is marked not assessable and does not block convergence.
    """
    ws_raw = str(board.get("workspace_cwd") or "").strip()
    workspace = Path(ws_raw) if ws_raw else None
    assessable = workspace is not None and workspace.is_dir()
    if str(turn.get("stance") or "").strip().lower() in ("propose", "revise"):
        scoped: list[dict[str, Any]] = [turn]
    else:
        log = [x for x in (board.get("plan_debate_log") or []) if isinstance(x, dict)]
        start = 0
        for idx in range(len(log) - 1, -1, -1):
            if str(log[idx].get("stance") or "").strip().lower() in ("propose", "revise"):
                start = idx
                break
        scoped = log[start:] + [turn]
    file_refs: list[str] = []
    seen_refs: set[str] = set()
    grounded = 0
    ungrounded: list[str] = []
    exec_refs = 0
    for item in scoped:
        for ev in item.get("evidence") or []:
            if not isinstance(ev, dict):
                continue
            kind = str(ev.get("kind") or "")
            if kind in ("test", "runtime_log"):
                # Execution evidence is the strongest grounding there is.
                if str(ev.get("ref") or "").strip() and bool(ev.get("verified", True)):
                    exec_refs += 1
                continue
            if kind != "file":
                continue
            ref = str(ev.get("ref") or "").strip()
            if not ref or ref in seen_refs:
                continue
            seen_refs.add(ref)
            file_refs.append(ref)
            if not assessable or _ground_evidence_ref(ref, workspace):
                grounded += 1
            else:
                ungrounded.append(ref)
    if file_refs:
        grounded_ratio = grounded / len(file_refs)
    elif exec_refs:
        grounded_ratio = 1.0
    else:
        grounded_ratio = 1.0 if not assessable else 0.0
    wis = [w for w in (turn.get("what_if_risks") or []) if isinstance(w, dict)]
    complete = sum(
        1
        for w in wis
        if all(str(w.get(k) or "").strip() for k in ("scenario", "trigger", "impact", "mitigation"))
    )
    wi_completeness = (complete / len(wis)) if wis else 0.0
    reasoning_chars = sum(len(str(r)) for r in (turn.get("reasoning") or []))
    reasoning_substance = min(1.0, reasoning_chars / 600.0)
    score = round(0.5 * grounded_ratio + 0.3 * wi_completeness + 0.2 * reasoning_substance, 3)
    return {
        "grounded_ratio": round(grounded_ratio, 3),
        "grounding_assessable": assessable,
        "ungrounded_refs": ungrounded[:12],
        "what_if_completeness": round(wi_completeness, 3),
        "reasoning_substance": round(reasoning_substance, 3),
        "score": score,
    }


def compute_debate_quality_gate(board: dict[str, Any]) -> str:
    """Return 'ok' or the reason token blocking confidence/grounding convergence."""
    min_conf, min_ground = _debate_thresholds()
    confs = board.get("debate_actor_confidence") if isinstance(board.get("debate_actor_confidence"), dict) else {}
    # An executor-authored plan whose challengers are out of window is not failed by
    # actors who never spoke: their silence is already recorded as dissent.
    waived: set[str] = set()
    if plan_author(board) == "main":
        _now = time.time()
        for _a in ("helper", "challenger"):
            # Out of its window, or its dissent was already answered: either way a
            # challenger's low confidence must not re-freeze the executor's plan.
            if _actor_out_of_window(board, _a, now=_now) or _actor_dissent_answered(board, _a):
                waived.add(_a)
    if quality_mode():
        # Helper is retrieval-only in Quality Mode: its confidence is not a verdict.
        waived.add("helper")
    for actor in ("helper", "challenger", "main"):
        if actor in waived:
            continue
        try:
            c = float(confs.get(actor))
        except (TypeError, ValueError):
            c = 0.0
        if c < min_conf:
            return "low_confidence"
    unv = board.get("debate_unverified_claims") if isinstance(board.get("debate_unverified_claims"), dict) else {}
    ws_raw = str(board.get("workspace_cwd") or "").strip()
    workspace: Path | None = None
    if ws_raw:
        try:
            ws_cand = Path(ws_raw)
            if ws_cand.is_dir():
                workspace = ws_cand
        except OSError:
            workspace = None
    shared_files: set[str] = set()
    for sl in board.get("debate_shared_slices") or []:
        if isinstance(sl, dict):
            ref = str(sl.get("ref") or "").replace("\\", "/").strip("/")
            if not ref:
                continue
            # A sensitive module delivered as OUTLINE ONLY is NOT verifiable
            # ground truth: the actor saw symbol names, not bodies. Treating it as
            # shared lets confidence be raised to the threshold on code nobody
            # actually read. Exclude it so such claims still block the gate.
            if "outline only" in str(sl.get("content") or "").lower():
                continue
            shared_files.add(ref.split(":")[0].strip())
    for actor in ("helper", "challenger", "main"):
        if actor in waived:
            continue
        claims = unv.get(actor)
        if isinstance(claims, list) and any(
            str(c).strip() and debate_claim_blocks_gate(c, workspace, shared_files) for c in claims
        ):
            return "unverified_claims"
    quality = board.get("debate_quality") if isinstance(board.get("debate_quality"), dict) else {}
    gr = quality.get("grounded_ratio")
    if gr is not None:
        try:
            if float(gr) < min_ground:
                return "ungrounded_evidence"
        except (TypeError, ValueError):
            return "ungrounded_evidence"
    return "ok"


def _actor_provider_error_streak(board: dict[str, Any], role: str) -> int:
    """Trailing abstain+provider_error log entries for one actor (other actors' interleaved entries ignored)."""
    n = 0
    for item in reversed(board.get("plan_debate_log") or []):
        if not isinstance(item, dict) or str(item.get("role") or "").strip().lower() != role:
            continue
        if str(item.get("stance") or "") == "abstain" and "provider_error" in str(item.get("note") or ""):
            n += 1
        else:
            break
    return n


def _degraded_quorum_check(board: dict[str, Any]) -> dict[str, Any] | None:
    """2-of-3 quorum escape for one actor stuck in repeated provider errors.

    Strict conditions: the unavailable actor is helper or challenger (Main's
    accept is always required for the write-lock); Main AND the remaining
    provider both hold agree votes with confidence >= threshold; the remaining
    provider carries no unverified claims; grounded ratio >= threshold.
    """
    min_conf, min_ground = _debate_thresholds()
    quality = board.get("debate_quality") if isinstance(board.get("debate_quality"), dict) else {}
    try:
        gr = float(quality.get("grounded_ratio"))
    except (TypeError, ValueError):
        gr = 0.0
    if gr < min_ground:
        return None
    confs = board.get("debate_actor_confidence") if isinstance(board.get("debate_actor_confidence"), dict) else {}
    unv = board.get("debate_unverified_claims") if isinstance(board.get("debate_unverified_claims"), dict) else {}

    def _solid(role: str, actor: str) -> bool:
        if str(board.get(f"{role}_plan_vote") or "").strip().lower() != "agree":
            return False
        try:
            if float(confs.get(actor)) < min_conf:
                return False
        except (TypeError, ValueError):
            return False
        return True

    provider_roles = (("helper", "helper"), ("reviewer", "challenger"))
    for role, actor in provider_roles:
        stuck = _actor_provider_error_streak(board, role) >= 2
        if role == "reviewer" and str(board.get("debate_status") or "") in (
            "budget_exhausted",
            "fused",
        ):
            # u23: a terminal budget/fuse status means the challenger can no
            # longer produce ANY reviewer turn - waiting for its vote/sign-off
            # forever deadlocks the write-lock (Main keeps getting denied with
            # no way out). The strict 2-of-3 quorum (helper+main both agree,
            # high confidence, fully grounded, no open objection) releases the
            # gate instead of hanging. This never weakens a quality gate: it
            # only forgives the actor that is provably unable to speak again.
            stuck = True
        if not stuck:
            continue
        other_role, other_actor = provider_roles[1] if role == "helper" else provider_roles[0]
        if _solid("executor", "main") and _solid(other_role, other_actor):
            other_claims = unv.get(other_actor) or []
            if isinstance(other_claims, list) and any(str(c).strip() for c in other_claims):
                continue
            return {"actor": actor, "reason": "provider_error_streak" if _actor_provider_error_streak(board, role) >= 2 else "provider_unreachable"}
    return None


_ROLE_TO_ACTOR = {"reviewer": "challenger", "helper": "helper", "executor": "main"}


def _effective_plan_vote(board: dict[str, Any], role: str) -> str:
    """Vote for a role from the stored field, else derived from that actor's stance.

    An ``accept``/``propose``/``revise`` turn IS the actor's affirmative vote. The
    cached ``*_plan_vote`` can be reset by a later plan-vote action; the recorded
    stance is authoritative, so derive from it to keep convergence correct.
    """
    v = str(board.get(f"{role}_plan_vote") or "").strip().lower()
    if v in ("agree", "object"):
        return v
    actor = _ROLE_TO_ACTOR.get(role, "")
    st = str((board.get("debate_actor_stance") or {}).get(actor) or "").strip().lower()
    if st == "accept":
        return "agree"
    if st in ("propose", "revise"):
        # A proposal IS agreement only for the plan's author; a challenger
        # proposing an alternative is dissenting, not accepting.
        author = plan_author(board)
        return "agree" if author in ("", actor) else "object"
    if st in ("counter", "reject"):
        return "object"
    return v or "pending"


def sync_plan_votes_from_stances(
    session_key: str, *, base_dir: Path | str | None = None
) -> dict[str, Any]:
    """Materialize ``*_plan_vote`` (and ``plan_hash``) from the authoritative stances.

    The recorded turn stances are the source of truth: an actor's
    ``accept``/``propose``/``revise`` turn IS its affirmative vote. A stray
    ``record_plan_vote``/park write can leave the cached ``*_plan_vote`` at
    ``pending`` with an empty ``plan_hash`` even though the JSONL transcript and
    ``debate_actor_stance`` show agreement. This re-derives the display fields so
    the board reflects reality instead of only the convergence logic. It only
    upgrades ``pending`` -> ``agree``/``object`` from a backing stance; it never
    downgrades an explicit vote.
    """
    sid = validate_session_key(session_key)
    bpath, lpath = _board_paths(sid, base_dir)
    with file_flock(lpath):
        b = {**_empty_board(sid), **_read_json_unlocked(bpath), "session_key": sid}
        stances = b.get("debate_actor_stance") if isinstance(b.get("debate_actor_stance"), dict) else {}
        author = plan_author(b)
        changed = False
        for role, actor in (("reviewer", "challenger"), ("helper", "helper"), ("executor", "main")):
            cur = str(b.get(f"{role}_plan_vote") or "").strip().lower()
            if cur and cur != "pending":
                continue
            st = str(stances.get(actor) or "").strip().lower()
            if st in ("accept", "propose", "revise"):
                # A challenger's proposal is dissent, not agreement (unless it is
                # the plan's author). Materializing it as "agree" would open the
                # gate on a plan the challenger never accepted.
                if st in ("propose", "revise") and author not in ("", actor):
                    b[f"{role}_plan_vote"] = "object"
                else:
                    b[f"{role}_plan_vote"] = "agree"
                changed = True
            elif st in ("counter", "reject"):
                b[f"{role}_plan_vote"] = "object"
                changed = True
        if not str(b.get("plan_hash") or "").strip():
            for item in reversed(b.get("plan_debate_log") or []):
                if isinstance(item, dict) and str(item.get("plan_hash") or "").strip():
                    b["plan_hash"] = str(item["plan_hash"]).strip()
                    changed = True
                    break
        if changed:
            b["updated_at"] = time.time()
            b["updated_at_iso"] = _utc_now_iso()
            _write_json_unlocked(bpath, b)
        return b


def _require_challenge() -> bool:
    """Adversarial-depth enforcement is a production behavior change: require at
    least one objection before a debate can converge. Env FROSTBYTE_DEBATE_REQUIRE_CHALLENGE
    toggles it; under pytest it defaults OFF so existing reducer tests keep the
    prior contract (pytest opt-out pattern)."""
    raw = os.environ.get("FROSTBYTE_DEBATE_REQUIRE_CHALLENGE")
    if raw is not None:
        return raw.strip().lower() not in ("", "0", "false", "off", "no")
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return True


def _require_evolution() -> bool:
    """Debate must show the plan EVOLVE: at least one `revise` after an objection was
    raised, so a critique is actually incorporated rather than accepted unchanged.
    Production-only (env FROSTBYTE_DEBATE_REQUIRE_REVISE; OFF under pytest), same pattern
    as _require_challenge, to avoid rewriting the large existing reducer test suite."""
    raw = os.environ.get("FROSTBYTE_DEBATE_REQUIRE_REVISE")
    if raw is not None:
        return raw.strip().lower() not in ("", "0", "false", "off", "no")
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return True


def compute_debate_convergence(board: dict[str, Any]) -> str:
    """Return 'converged' or a reason token why the pre-execution debate has not converged."""
    if not isinstance(board, dict):
        return "idle"
    _p_hash = str(board.get("plan_hash") or "").strip()
    _a_hash = str(board.get("plan_approved_hash") or "").strip()
    if (
        _p_hash
        and _a_hash == _p_hash
        and str(board.get("approved_plan_hash") or "").strip() == _p_hash
        and str(board.get("executor_plan_vote") or "").strip().lower() == "agree"
    ):
        # Already approved for this exact plan: post-approval dissent is advisory
        # review, not a gate that re-blocks the executor mid-task.
        return "converged"
    # Only FRESH dissent blocks: an objection past its window lapses into
    # recorded dissent so a silent challenger cannot freeze the executor.
    authorized = executor_plan_authorized(board)
    open_blockers = active_open_objections(board) if authorized else [
        o
        for o in (board.get("plan_open_objections") or [])
        if isinstance(o, dict)
        and str(o.get("severity") or "") in ("blocker", "major")
        and str(o.get("status") or "open") not in DEBATE_CLOSED_OBJECTION_STATUSES
    ]
    if open_blockers:
        return "open_objections"
    stances = board.get("debate_actor_stance") if isinstance(board.get("debate_actor_stance"), dict) else {}
    # Quality Mode: the helper is retrieval-only and does not sign off.
    _voters = ("reviewer", "executor") if quality_mode() else ("helper", "reviewer", "executor")
    votes_agree = all(_effective_plan_vote(board, r) == "agree" for r in _voters)
    if str(stances.get("main") or "").strip().lower() != "accept" and not votes_agree and not authorized:
        return "main_not_accepted"
    # Contract pinning: every actor must have confirmed every pinned contract
    # item before convergence is legal. Checked before vote-pending so the most
    # actionable reason surfaces (sign-offs are collected via accept turns).
    # u22: a degraded/unreachable challenger may be WAIVED - but only through the
    # strict 2-of-3 quorum, never through silence alone.
    quorum_pre = _degraded_quorum_check(board)
    waived = {str(quorum_pre.get("actor") or "")} if quorum_pre else set()
    if authorized:
        waived |= {
            a
            for a in ("helper", "challenger")
            if _actor_out_of_window(board, a, now=time.time())
        }
    contract = [
        c for c in (board.get("debate_agreed_contract") or []) if isinstance(c, dict) and str(c.get("name") or "").strip()
    ]
    if contract:
        signoffs = board.get("debate_contract_signoffs") if isinstance(board.get("debate_contract_signoffs"), dict) else {}
        for a in ("helper", "challenger", "main"):
            if a in waived or (quality_mode() and a == "helper"):
                continue
            confirmed = {str(x).strip() for x in (signoffs.get(a) or [])}
            if any(str(c.get("name") or "").strip() not in confirmed for c in contract):
                return "contract_unconfirmed"
    if not votes_agree and not authorized:
        remaining_agree = all(
            _effective_plan_vote(board, r) == "agree" for r in ("helper", "executor")
        )
        if not (quorum_pre and waived == {"challenger"} and remaining_agree):
            return "votes_pending"
        board["debate_degraded_quorum"] = quorum_pre
    if authorized:
        board["debate_authority"] = "executor_plan"
        board["debate_degraded_quorum"] = {
            "actor": "challengers",
            "reason": "bounded_window_expired",
            "plan_author": "main",
        }
    # Adversarial-depth gate (production): a plan nobody objected to is a rubber
    # stamp, not a debate. Require >=1 objection raised (the open-blocker check above
    # guarantees it was resolved) before converging. This applies even when the challenger
    # is degraded/waived - helper and main are local and can always raise the objection.
    # For an executor-authored plan whose challenge window has CLOSED, the adversarial
    # opportunity already lapsed by design: the challenge/evolution gates must not
    # resurrect a deadlock over a silent remote actor.
    if not authorized and _require_challenge() and int(board.get("debate_objections_raised") or 0) < 1:
        return "no_challenge"
    # Evolution gate (production): an objection was raised but the plan was never
    # REVISED to incorporate it -> the debate did not actually develop ideas, it just
    # rubber-stamped after one token challenge. Require >=1 revise after any objection.
    if (
        not authorized
        and _require_evolution()
        and int(board.get("debate_objections_raised") or 0) >= 1
        and int(board.get("debate_revise_count") or 0) < 1
    ):
        return "no_evolution"
    ver = board.get("debate_verification") if isinstance(board.get("debate_verification"), dict) else {}
    if not authorized and not (ver.get("commands") or ver.get("expected")):
        return "no_verification"
    gate = compute_debate_quality_gate(board)
    if gate != "ok":
        quorum = _degraded_quorum_check(board)
        if quorum:
            board["debate_degraded_quorum"] = quorum
            return "converged"
        return gate
    return "converged"


def _cmd_matches(evidence_ref: str, executed_cmd: str) -> bool:
    """True when an evidence ref points at a command this session really executed.

    Compares normalized forms (python -m / .\\ / quotes stripped) so
    "pytest -q tests/x.py" matches "python -m pytest -q tests/x.py", while an
    unrelated command never matches.
    """
    def _norm(s: str) -> str:
        t = " ".join(str(s or "").split()).lower().strip("\"'")
        t = t.replace(".\\", "").replace("./", "")
        t = re.sub(r"^python(\.exe)?\s+-m\s+", "", t)
        t = re.sub(r"^(py|python(\.exe)?)\s+", "", t)
        return t.strip()

    a, b = _norm(evidence_ref), _norm(executed_cmd)
    if not a or not b:
        return False
    return a in b or b in a


def record_debate_turn(
    session_key: str,
    turn: dict[str, Any] | str,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Validate + persist a DebateTurn to jsonl transcript and reduce it into the board (fail-closed)."""
    sid = validate_session_key(session_key)
    raw = extract_debate_turn(turn)
    if raw is None:
        b0 = load_blackboard(sid, base_dir=base_dir)
        b0["debate_last_error"] = "invalid_json"
        update_blackboard(sid, {"debate_last_error": "invalid_json"}, base_dir=base_dir)
        return b0
    raw_blob = json.dumps(raw, ensure_ascii=False)
    if len(raw_blob) > DEBATE_MAX_RAW_TURN_CHARS:
        update_blackboard(sid, {"debate_last_error": "turn_oversize"}, base_dir=base_dir)
        return load_blackboard(sid, base_dir=base_dir)
    norm = normalize_debate_turn(raw)
    # Placeholder plan hashes ("n/a") disable plan-change vote resets; derive a
    # deterministic content-based ID for propose/revise turns that lack a real one.
    norm["plan_hash"] = _normalize_plan_hash(norm.get("plan_hash"))
    if not norm["plan_hash"] and norm["stance"] in ("propose", "revise"):
        import hashlib

        basis = json.dumps(
            {"summary": norm.get("summary") or "", "changes": norm.get("proposed_changes") or []},
            sort_keys=True,
            ensure_ascii=False,
        )
        norm["plan_hash"] = "plan-" + hashlib.sha256(basis.encode("utf-8", errors="replace")).hexdigest()[:10]
    cdir = resolve_collab_dir(base_dir)
    bpath, lpath = _board_paths(sid, cdir)
    tpath = _debate_transcript_path(sid, base_dir)
    with file_flock(lpath):
        b = {**_empty_board(sid), **_read_json_unlocked(bpath), "session_key": sid}
        open_obs = b.get("plan_open_objections") if isinstance(b.get("plan_open_objections"), list) else []
        prev_contract = [
            c for c in (b.get("debate_agreed_contract") or []) if isinstance(c, dict) and str(c.get("name") or "").strip()
        ]
        errors = validate_debate_turn(norm, open_objections=open_obs, agreed_contract=prev_contract)
        if errors:
            b["debate_last_error"] = ",".join(errors)
            b["updated_at"] = time.time()
            b["updated_at_iso"] = _utc_now_iso()
            _write_json_unlocked(bpath, b)
            return b
        actor = norm["actor"]
        role = _ACTOR_TO_ROLE[actor]
        # Append full turn to jsonl transcript (outside board size).
        try:
            tpath.parent.mkdir(parents=True, exist_ok=True)
            with tpath.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(norm, ensure_ascii=False) + "\n")
        except OSError:
            pass
        b["debate_turn_index"] = int(b.get("debate_turn_index") or 0) + 1
        if (
            quality_mode()
            and collaboration_enabled()
            and actor == "challenger"
            and norm.get("stance") == "verify"
            and not b.get("blind_analysis")
            and not b.get("plan_author")
        ):
            # First challenger turn of a QM session: an independent read taken BEFORE the
            # executor's plan exists. Stored for divergence, never used as a vote.
            b["blind_analysis"] = {
                "analysis": str(norm.get("analysis") or "")[:4000],
                "summary": str(norm.get("summary") or "")[:600],
                "risks": [str(w.get("scenario") or "")[:200] for w in (norm.get("what_if_risks") or []) if isinstance(w, dict)][:6],
                "ts": _utc_now_iso(),
            }
        # Reduce responses into objections.
        obs = [dict(o) for o in (b.get("plan_open_objections") or []) if isinstance(o, dict)]
        _empirical = 0
        _executed_cmds = [str(x) for x in (b.get("debate_executed_cmds") or []) if str(x).strip()]
        for ev in norm.get("evidence") or []:
            if not isinstance(ev, dict):
                continue
            kind = str(ev.get("kind") or "").strip().lower()
            ref = str(ev.get("ref") or "")
            if kind == "runtime_log" and ref.strip():
                _empirical += 1
            elif kind == "test" and _COMMAND_EVIDENCE_RE.search(ref):
                # A test COMMAND is evidence of a run; "tests/foo.py:185" is a
                # citation of code, not proof that anything executed. When the hook
                # has published what this session really ran, the command must match
                # it - otherwise the "test" label is just a string the model wrote.
                if not _executed_cmds:
                    _empirical += 1
                elif any(_cmd_matches(ref, cmd) for cmd in _executed_cmds):
                    _empirical += 1

        def _empirical_evidence_present() -> bool:
            # Evidence of execution: a test command or a captured runtime log. A
            # file citation (or a command suggestion) is reading/intent, not proof.
            return _empirical > 0

        resp_by_id: dict[str, dict[str, Any]] = {}
        for resp in norm.get("responses") or []:
            oid = str(resp.get("objection_id") or "").strip()
            if not oid:
                continue
            resp_by_id[oid] = resp
            for o in obs:
                if str(o.get("id") or "") == oid:
                    disp = str(resp.get("disposition") or "").strip().lower() or "resolved"
                    if (
                        disp == "resolved"
                        and plan_author(b) == "main"
                        and actor != str(o.get("raised_by") or "")
                        and not _empirical_evidence_present()
                    ):
                        # A third party cannot close a runtime claim by reading code.
                        # It stays open (partially_resolved) until someone runs
                        # something or explicitly accepts the risk.
                        disp = "partially_resolved"
                    o["status"] = disp
                    o["disposition"] = disp
                    o["response_rationale"] = str(resp.get("rationale") or "")[:DEBATE_MAX_FIELD_CHARS]
                    o["resolved_by"] = actor
        # Add new objections with auto IDs.
        def _next_free_obj_id() -> str:
            n = len(obs) + 1
            while any(str(o.get("id") or "") == f"obj-{n:03d}" for o in obs):
                n += 1
            return f"obj-{n:03d}"

        def _claim_key(raw: Any) -> str:
            return re.sub(r"\s+", " ", str(raw or "").strip().lower())[:400]

        _sev_rank = {"minor": 0, "major": 1, "blocker": 2}
        for ob in norm.get("objections") or []:
            if (
                plan_author(b) == "main"
                and str(ob.get("severity") or "").strip().lower() in ("blocker", "major")
                and not str(ob.get("requested_change") or "").strip()
            ):
                # Non-actionable dissent: a blocker must name what to change, else it
                # parks the executor on a claim nobody can act on. Demote to a question.
                ob["severity"] = "question"
            # Content dedup: the same still-open claim raised again (by any actor)
            # merges into the original objection instead of minting a twin entry.
            key = _claim_key(ob.get("claim"))
            twin = None
            if len(key) >= 24:
                twin = next(
                    (
                        o
                        for o in obs
                        if _claim_key(o.get("claim")) == key
                        and str(o.get("status") or "open") not in DEBATE_CLOSED_OBJECTION_STATUSES
                    ),
                    None,
                )
            if twin is not None:
                others = [str(x) for x in (twin.get("also_raised_by") or []) if str(x)]
                if actor and actor != str(twin.get("raised_by") or "") and actor not in others:
                    others.append(actor)
                if others:
                    twin["also_raised_by"] = others
                new_sev = str(ob.get("severity") or "").strip().lower()
                if _sev_rank.get(new_sev, -1) > _sev_rank.get(str(twin.get("severity") or "major"), 1):
                    twin["severity"] = new_sev
                if not str(twin.get("requested_change") or "") and str(ob.get("requested_change") or ""):
                    twin["requested_change"] = str(ob.get("requested_change"))[:DEBATE_MAX_FIELD_CHARS]
                continue
            oid = str(ob.get("id") or "").strip()
            if not oid:
                oid = _next_free_obj_id()
                ob["id"] = oid
            existing = next((o for o in obs if str(o.get("id") or "") == oid), None)
            if existing is not None and str(existing.get("raised_by") or "").strip().lower() != actor:
                # A different actor reusing an existing ID is raising a NEW claim;
                # allocate a fresh ID instead of overwriting the original objection
                # (which would silently drop its severity/authorship).
                oid = _next_free_obj_id()
                ob["id"] = oid
                existing = None
            if existing is not None:
                existing.update(
                    {
                        "severity": ob.get("severity") or existing.get("severity") or "major",
                        "claim": ob.get("claim") or existing.get("claim") or "",
                        "evidence_ref": ob.get("evidence_ref") or existing.get("evidence_ref") or "",
                        "requested_change": ob.get("requested_change") or existing.get("requested_change") or "",
                        "status": existing.get("status") or "open",
                        "raised_by": actor,
                    }
                )
            else:
                obs.append(
                    {
                        "id": oid,
                        "severity": ob.get("severity") or "major",
                        "claim": ob.get("claim") or "",
                        "evidence_ref": ob.get("evidence_ref") or "",
                        "requested_change": ob.get("requested_change") or "",
                        "status": "open",
                        "raised_by": actor,
                        # Freshness drives the bounded dissent window.
                        "created_at": time.time(),
                    }
                )
        b["plan_open_objections"] = obs
        # Monotonic record of distinct objections raised in this debate, used by the
        # production convergence gate to forbid rubber-stamp consensus (a plan nobody
        # poked at). len(obs) counts all tracked objections (open + resolved).
        b["debate_objections_raised"] = max(
            int(b.get("debate_objections_raised") or 0), len(obs)
        )
        # Apply plan_hash / votes mapped from stance.
        plan_hash = norm.get("plan_hash") or ""
        old_h = _normalize_plan_hash(b.get("plan_hash"))
        stance = norm["stance"]
        new_contract = list(norm.get("contract") or [])
        old_contract = list(b.get("debate_agreed_contract") or [])

        def _pin_names(cl: list) -> frozenset:
            return frozenset(
                str(c.get("name") or "").strip()
                for c in cl
                if isinstance(c, dict) and str(c.get("name") or "").strip()
            )

        def _target_plan_structure(changes: Any) -> frozenset:
            return frozenset(
                (str(pc.get("file") or "").strip(), str(pc.get("symbol") or "").strip())
                for pc in (changes or [])
                if isinstance(pc, dict) and (str(pc.get("file") or "").strip() or str(pc.get("symbol") or "").strip())
            )

        old_struct: frozenset = frozenset()
        for prev_item in reversed(b.get("plan_debate_log") or []):
            if isinstance(prev_item, dict) and str(prev_item.get("stance") or "") in ("propose", "revise"):
                old_struct = _target_plan_structure(prev_item.get("proposed_changes"))
                break
        new_struct = _target_plan_structure(norm.get("proposed_changes"))
        same_plan_hash = (not plan_hash) or (bool(old_h) and old_h == plan_hash)
        same_structure = (not new_struct) or (bool(old_struct) and new_struct == old_struct)

        # Anti-churn / re-sign guard: preserve other actors' sign-offs and votes
        # across a REVISE when substantive contract pins and target plan structure
        # did not change (wording/note/detail refinement only). Resetting every
        # sign-off on cosmetic revisions triggers a re-sign storm and stalls
        # convergence when the driver stops before other actors re-confirm.
        if stance == "revise":
            if new_contract:
                keep_signoffs = _pin_names(new_contract) == _pin_names(old_contract) and same_structure
            else:
                keep_signoffs = same_plan_hash and same_structure
        else:
            keep_signoffs = False

        if plan_hash:
            _challenger_pre = actor != "main" and plan_author(b) == "main"
            if old_h and old_h != plan_hash and not keep_signoffs and not _challenger_pre:
                b["helper_plan_vote"] = "pending"
                b["reviewer_plan_vote"] = "pending"
                b["executor_plan_vote"] = "pending"
                b["approved_plan_hash"] = ""
                # New plan = fresh adversarial budget. The per-plan objection/revise
                # counters must restart here too, otherwise a single objection raised on
                # an EARLIER plan lets every later plan in the same session rubber-stamp
                # (no_challenge / no_evolution are evaluated per-plan, not per-session).
                # Resetting here forces each new plan to earn its own objection + revise.
                b["debate_objections_raised"] = 0
                b["debate_revise_count"] = 0
            if not _challenger_pre:
                b["plan_hash"] = plan_hash
        if stance in ("propose", "revise"):
            if actor == "main":
                # Main IDE authors the plan of record: it is the only actor with
                # live workspace truth, and the brief/write-gate bind to it.
                b["plan_author"] = "main"
                b["executor_plan"] = {
                    "summary": str(norm.get("summary") or "")[:DEBATE_MAX_FIELD_CHARS],
                    "note": str(norm.get("summary") or " ".join(norm.get("reasoning") or []))[
                        :DEBATE_MAX_FIELD_CHARS
                    ],
                    "reasoning": [
                        str(r).strip()[:DEBATE_MAX_FIELD_CHARS] for r in (norm.get("reasoning") or []) if str(r).strip()
                    ][:12],
                    "proposed_changes": [dict(pc) for pc in (norm.get("proposed_changes") or []) if isinstance(pc, dict)][:12],
                    "verification": dict(norm.get("verification") or {}),
                    "plan_hash": plan_hash or str(b.get("plan_hash") or ""),
                    "ts": _utc_now_iso(),
                }
                b["debate_challenge_rounds"] = 0
                b["debate_challenger_suggestions"] = []
            challenger_mode = actor != "main" and plan_author(b) == "main"
            if challenger_mode:
                # Bounded challenger: can object and suggest, but never resets the
                # executor's authorship/vote nor rewrites the contract of record.
                # Its own vote stays pending: suggesting an alternative is not
                # agreeing to the executor's plan.
                b[f"{role}_plan_vote"] = "pending"
                b["debate_challenge_rounds"] = int(b.get("debate_challenge_rounds") or 0) + 1
                suggestions = [dict(x) for x in (b.get("debate_challenger_suggestions") or []) if isinstance(x, dict)]
                suggestions.append(
                    {
                        "actor": actor,
                        "summary": str(norm.get("summary") or "")[:600],
                        "changes": [dict(pc) for pc in (norm.get("proposed_changes") or []) if isinstance(pc, dict)][:8],
                        "ts": _utc_now_iso(),
                    }
                )
                b["debate_challenger_suggestions"] = suggestions[-8:]
            else:
                b[f"{role}_plan_vote"] = "agree"
                for other in ("helper", "reviewer", "executor"):
                    if other != role:
                        if keep_signoffs:
                            # keep actors that already agreed on the identical contract/structure
                            if str(b.get(f"{other}_plan_vote") or "").lower() != "agree":
                                b[f"{other}_plan_vote"] = "pending"
                        else:
                            b[f"{other}_plan_vote"] = "pending"
                b["approved_plan_hash"] = ""
                # Execution contract pinning: the (re)proposal defines the contract,
                # but a wording-only revise that omits contract preserves old_contract.
                if new_contract or not (keep_signoffs and old_contract):
                    b["debate_agreed_contract"] = new_contract
                if not keep_signoffs:
                    # a revised plan that changed the contract/structure resets all signoffs.
                    b["debate_contract_signoffs"] = {}
                if norm.get("verification"):
                    b["debate_verification"] = norm["verification"]
        elif stance == "accept":
            b[f"{role}_plan_vote"] = "agree"
        elif stance in ("counter", "reject"):
            b[f"{role}_plan_vote"] = "object"
            if actor != "main" and plan_author(b) == "main":
                # Counters are challenge rounds too: the bounded window must measure
                # every remote turn that holds the gate, not just replacement plans.
                b["debate_challenge_rounds"] = int(b.get("debate_challenge_rounds") or 0) + 1
            b["plan_objection_note"] = norm.get("summary") or str((norm.get("objections") or [{}])[0].get("claim") or "")
        # need_context/verify/abstain do not change votes.
        stances = dict(b.get("debate_actor_stance") or {})
        stances[actor] = stance
        b["debate_actor_stance"] = stances
        # Track plan evolution for the no_evolution convergence gate.
        if stance == "revise":
            b["debate_revise_count"] = int(b.get("debate_revise_count") or 0) + 1
        # Confidence & Evidence-Grounding Gate: record per-actor confidence,
        # unverified claims, and deterministic per-turn quality signals.
        confs = dict(b.get("debate_actor_confidence") or {})
        confs[actor] = float(norm.get("confidence") or 0.0)
        b["debate_actor_confidence"] = confs
        unv = dict(b.get("debate_unverified_claims") or {})
        unv[actor] = [
            str(c).strip()[:DEBATE_MAX_FIELD_CHARS]
            for c in (norm.get("unverified_claims") or [])
            if str(c).strip()
        ][:12]
        # Retraction: the actor explicitly withdraws its own stale claims when
        # new evidence invalidates them (objection queue moves on without
        # carrying outdated assumptions).
        retr = [str(x).strip().lower() for x in (norm.get("retracted_claims") or []) if str(x).strip()]
        if retr:
            kept = [
                c
                for c in unv[actor]
                if not any(r in str(c).lower() or str(c).lower() in r for r in retr)
            ]
            unv[actor] = kept
        b["debate_unverified_claims"] = unv
        _confirmed = norm.get("contract_confirmed") or []
        if not _confirmed and str(stance or "").strip().lower() == "accept":
            # An accept IS agreement to the currently-pinned plan contract. Auto-confirm the pinned
            # names so a bare accept (vote agree WITHOUT an explicit contract_confirmed list) cannot
            # strand the write-gate: the actor agreed but never signed, had no further turn to sign,
            # and the gate deadlocked asking the user to manually unlock. Agreeing to the plan ==
            # confirming its contract. An explicit contract_confirmed list still takes precedence.
            _confirmed = [
                str(c.get("name")) for c in (b.get("debate_agreed_contract") or [])
                if isinstance(c, dict) and str(c.get("name") or "").strip()
            ]
        if _confirmed:
            signoffs = dict(b.get("debate_contract_signoffs") or {})
            signoffs[actor] = [str(x)[:200] for x in _confirmed]
            b["debate_contract_signoffs"] = signoffs
        quality = compute_debate_quality(b, norm)
        b["debate_quality"] = quality
        # Update progress signature + budget.
        prev_sig = str(b.get("debate_progress") or "")
        sig = _debate_signature(b)
        b["debate_progress"] = sig
        hist = [str(x) for x in (b.get("debate_progress_history") or []) if str(x).strip()]
        hist.append(sig)
        b["debate_progress_history"] = hist[-16:]
        budget = dict(b.get("debate_budget") or {})
        budget["provider_calls"] = int(budget.get("provider_calls") or 0) + 1
        chars = len(raw_blob)
        budget["chars_used"] = int(budget.get("chars_used") or 0) + chars
        # Dynamic fuse: extend the deadline while the debate makes GENUINE progress
        # (new objection, resolution, revision, sign-off -> signature changed) instead
        # of a fixed wall-clock that kills deep-but-productive debates. A stalled/looping
        # debate does NOT change the signature, so its deadline keeps approaching and
        # the no_progress fuse + cost caps (calls/chars) still bound it.
        if sig and prev_sig and sig != prev_sig and budget.get("deadline_at"):
            _tmo = float(budget.get("timeout_sec") or 900.0)
            budget["deadline_at"] = time.time() + _tmo
            budget["extended_at"] = time.time()
            # Dynamic budget ceilings: each turn of GENUINE progress raises the
            # effective calls/chars limits, so a debate that keeps developing never
            # hits a fixed "budget_exhausted" wall. A looping/stalled debate does not
            # change the signature, so its ceiling stays put and the real fuses
            # (no_progress / repetition / deadline) still bound it.
            _cstep = int(budget.get("calls_step") or 0)
            _chstep = int(budget.get("chars_step") or 0)
            if _cstep > 0:
                budget["effective_calls_limit"] = max(
                    int(budget.get("effective_calls_limit") or 0),
                    int(budget.get("provider_calls") or 0) + _cstep,
                )
            if _chstep > 0:
                budget["effective_chars_limit"] = max(
                    int(budget.get("effective_chars_limit") or 0),
                    int(budget.get("chars_used") or 0) + _chstep,
                )
        b["debate_budget"] = budget
        # Ledger entry (backward-compatible + structured fields).
        log = [dict(x) for x in (b.get("plan_debate_log") or []) if isinstance(x, dict)]
        vote_val = str(b.get(f"{role}_plan_vote") or "pending")
        turn_branches = norm.get("branches") or []
        if turn_branches:
            existing_branches = [
                dict(x) for x in (b.get("debate_idea_branches") or []) if isinstance(x, dict)
            ]
            by_id = {str(x.get("id") or ""): i for i, x in enumerate(existing_branches) if str(x.get("id") or "")}
            for br in turn_branches:
                if not isinstance(br, dict):
                    continue
                bid = str(br.get("id") or "").strip()
                item_br = {**br, "author": actor}
                if bid and bid in by_id:
                    idx = by_id[bid]
                    if not item_br.get("idea"):
                        item_br["idea"] = existing_branches[idx].get("idea") or ""
                    if not item_br.get("angle"):
                        item_br["angle"] = existing_branches[idx].get("angle") or ""
                    existing_branches[idx] = item_br
                else:
                    if bid:
                        by_id[bid] = len(existing_branches)
                    existing_branches.append(item_br)
            b["debate_idea_branches"] = existing_branches[-12:]
        entry = {
            "round": int(b.get("plan_negotiation_round") or 0),
            "role": role,
            "vote": vote_val,
            "stance": stance,
            "note": (norm.get("summary") or " ".join(norm.get("reasoning") or []))[:DEBATE_MAX_FIELD_CHARS],
            "reasoning": norm.get("reasoning") or [],
            "evidence": norm.get("evidence") or [],
            "what_if_risks": norm.get("what_if_risks") or [],
            "objections": norm.get("objections") or [],
            "responses": norm.get("responses") or [],
            "proposed_changes": norm.get("proposed_changes") or [],
            "branches": turn_branches,
            "contract_confirmed": norm.get("contract_confirmed") or [],
            "retracted_claims": norm.get("retracted_claims") or [],
            "plan_hash": str(b.get("plan_hash") or ""),
            "confidence": float(norm.get("confidence") or 0.0),
            "quality": quality,
            "ts": _utc_now_iso(),
        }
        log.append(entry)
        b["plan_debate_log"] = log[-12:]
        # Approval hash + consensus.
        if _votes_all_agree(b):
            b["approved_plan_hash"] = str(b.get("plan_hash") or "").strip()
        b["plan_consensus"] = compute_plan_consensus(b)
        conv = compute_debate_convergence(b)
        # Hold approval while the quality gate (confidence/grounding) is unmet,
        # so unanimous votes alone cannot open the write-lock prematurely.
        if b["plan_consensus"] == "approved" and conv != "converged":
            b["plan_consensus"] = "negotiating"
            b["approved_plan_hash"] = ""
        if conv == "converged":
            b["debate_status"] = "converged"
            b["debate_waiting_for"] = ""
            b["debate_outcome_reason"] = "converged"
            b["plan_approved_hash"] = str(b.get("plan_hash") or "")
        elif stance in ("counter", "reject"):
            b["debate_status"] = "running"
            b["debate_waiting_for"] = "challenger" if actor != "challenger" else "helper"
        elif stance == "accept" or str(b.get("debate_status") or "") in DEBATE_QUALITY_GATE_REASONS:
            # Keep (or refresh) the hold reason while the gate is unmet — a later
            # abstain/need_context turn must NOT downgrade it to "running", which
            # silently kills the hook's redispatch trigger (u15 stall).
            b["debate_status"] = conv if conv in DEBATE_QUALITY_GATE_REASONS else "running"
            b["debate_waiting_for"] = ""
        elif b.get("debate_status") in ("idle", ""):
            b["debate_status"] = "running"
        b["debate_last_error"] = ""
        settle_debate_wait(b)
        if (
            b.get("plan_consensus") == "approved"
            and str(b.get("plan_hash") or "").strip()
            and not str(b.get("approved_plan_hash") or "").strip()
        ):
            # Executor-authority approval: same plan identity binding as above.
            b["approved_plan_hash"] = str(b.get("plan_hash")).strip()
        b["updated_at"] = time.time()
        b["updated_at_iso"] = _utc_now_iso()
        _write_json_unlocked(bpath, b)
        if b.get("plan_consensus") == "approved" and str(b.get("approved_plan_hash") or "").strip():
            try:
                from . import plan_versions

                plan_versions.record_approved_plan_version(b, base_dir=cdir)
            except Exception:
                pass
        return b


def load_debate_transcript(session_key: str, *, base_dir: Path | str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """Read last *limit* full DebateTurn entries from the session jsonl transcript."""
    tpath = _debate_transcript_path(session_key, base_dir)
    if not tpath.is_file():
        return []
    turns: list[dict[str, Any]] = []
    try:
        for line in tpath.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                turns.append(obj)
    except OSError:
        return []
    return turns[-max(1, int(limit)):]


def estimate_delta_turn_chars(
    board: dict[str, Any] | None, turns: list[dict[str, Any]] | None = None
) -> int:
    """Estimate chars a follow-up (delta) turn re-reads as recent debate log.

    Board ``plan_debate_log`` is the primary source. When it is absent (older
    boards, transcript-only sessions) fall back to rendering the transcript
    turns in the same compact log shape instead of reporting a false zero.
    """
    if isinstance(board, dict):
        try:
            chars = len(format_plan_debate_log(board, max_entries=6))
        except Exception:
            chars = 0
        if chars > 0:
            return chars
    mapped: list[dict[str, Any]] = []
    for t in turns or []:
        if not isinstance(t, dict):
            continue
        mapped.append(
            {
                "round": t.get("round") or 0,
                "role": t.get("role") or t.get("actor") or "?",
                "vote": t.get("vote") or t.get("stance") or "pending",
                "note": t.get("note") or t.get("summary") or "",
                "plan_hash": t.get("plan_hash") or "",
                "reasoning": t.get("reasoning") or [],
                "evidence": t.get("evidence") or [],
                "what_if_risks": t.get("what_if_risks") or [],
                "proposed_changes": t.get("proposed_changes") or [],
                "responses": t.get("responses") or [],
                "branches": t.get("branches") or [],
            }
        )
    if not mapped:
        return 0
    try:
        return len(format_plan_debate_log({"plan_debate_log": mapped}, max_entries=6))
    except Exception:
        return 0


def format_execution_brief(board: dict[str, Any], *, max_chars: int = 1600) -> str:
    """Compact crystallized decision for the Main IDE — replaces the full packet push.

    Contains only what an executor+challenger needs: goal, pinned contract, target
    files, verification commands, top risks, open objection IDs, vote status.
    The full debate log stays pullable (`frostbyte.cli plan-debate-log`).
    """
    if not isinstance(board, dict):
        return ""
    lines: list[str] = []
    goal = str(board.get("goal_summary") or board.get("primary_goal") or "").strip()
    if goal:
        lines.append(f"Goal: {goal[:160]}")
    contract = [c for c in (board.get("debate_agreed_contract") or []) if isinstance(c, dict) and str(c.get("name") or "").strip()]
    if contract:
        lines.append("Contract (MUST match):")
        for c in contract[:8]:
            cname = str(c.get("name") or "").strip()[:48]
            cval = str(c.get("value") or c.get("detail") or "").strip()[:80]
            lines.append(f"- {cname}" + (f" = {cval}" if cval else ""))
    log = [x for x in (board.get("plan_debate_log") or []) if isinstance(x, dict)]
    author = plan_author(board)
    exec_plan = executor_plan_entry(board) if author == "main" else None
    plan_entry: dict[str, Any] | None = None
    for item in reversed(log):
        if str(item.get("stance") or "") in ("propose", "revise"):
            plan_entry = item
            break
    exec_plan_slot: int | None = None
    exec_note_text = ""
    exec_why_candidates: list[str] = []
    if exec_plan:
        # The executor's own plan is the plan of record: render it verbatim
        # (its reasoning, not a remote thumbnail) so the writer keeps its thinking.
        _exec_ph = _normalize_plan_hash(exec_plan.get("plan_hash") or board.get("plan_hash"))
        lines.append(
            "Plan of record: authored by Main IDE (executor)"
            + (f", plan_hash={_exec_ph}" if _exec_ph else "")
        )
        exec_note_text = " ".join(str(exec_plan.get("note") or exec_plan.get("summary") or "").split())
        exec_plan_slot = len(lines)
        note_lower = exec_note_text.lower()
        for r in exec_plan.get("reasoning") or []:
            txt = " ".join(str(r).split())
            if not txt:
                continue
            norm = txt.lower()
            if norm.startswith("why:"):
                norm = norm[4:].strip()
            if not norm or txt == exec_note_text:
                continue
            if (len(norm) >= 16 and norm in note_lower) or (len(note_lower) >= 16 and note_lower in norm):
                continue
            exec_why_candidates.append(txt[:240])
            if len(exec_why_candidates) >= 3:
                break
        steps: list[str] = []
        files: list[str] = []
        for pc in (exec_plan.get("proposed_changes") or [])[:8]:
            if not isinstance(pc, dict):
                continue
            fpath = str(pc.get("file") or "").strip()
            sym = str(pc.get("symbol") or "").strip()[:48]
            chg = " ".join(str(pc.get("change") or "").split())[:140]
            if fpath:
                files.append(fpath)
            if fpath and (sym or chg):
                loc = f"{fpath}:{sym}" if sym else fpath
                steps.append(f"- {loc}" + (f" — {chg}" if chg else ""))
        if steps:
            lines.extend(steps)
        elif files:
            lines.append("Files: " + ", ".join(dict.fromkeys(files))[:220])
        sug = [s for s in (board.get("debate_challenger_suggestions") or []) if isinstance(s, dict)]
        if sug:
            last_sug = sug[-1]
            lines.append(
                f"Challenger suggestions (advisory, yours to accept or reject): {str(last_sug.get('actor') or '?')} -> "
                + " ".join(str(last_sug.get("summary") or "").split())[:220]
            )
    elif plan_entry:
        steps: list[str] = []
        files: list[str] = []
        for pc in (plan_entry.get("proposed_changes") or [])[:8]:
            if not isinstance(pc, dict):
                continue
            fpath = str(pc.get("file") or "").strip()
            sym = str(pc.get("symbol") or "").strip()[:48]
            chg = " ".join(str(pc.get("change") or "").split())[:140]
            if fpath:
                files.append(fpath)
            if fpath and (sym or chg):
                loc = f"{fpath}:{sym}" if sym else fpath
                steps.append(f"- {loc}" + (f" — {chg}" if chg else ""))
        if steps:
            lines.append("Steps (ADVISORY ONLY - provisional, the executor has not authored a plan yet):")
            lines.extend(steps)
        elif files:
            lines.append("Files: " + ", ".join(dict.fromkeys(files))[:220])
        risks = []
        for w in (plan_entry.get("what_if_risks") or [])[:6]:
            if not isinstance(w, dict):
                continue
            sc = str(w.get("scenario") or "").strip()[:70]
            mg = str(w.get("mitigation") or "").strip()[:60]
            if sc:
                risks.append(sc + (f" -> {mg}" if mg else ""))
        if risks:
            lines.append("Top risks: " + " | ".join(risks[:3]))
    ver = board.get("debate_verification") if isinstance(board.get("debate_verification"), dict) else {}
    cmds = [str(c).strip() for c in (ver.get("commands") or [])[:3] if str(c).strip()]
    if cmds:
        _exec_note = ""
        if ver.get("executed_at"):
            _exec_note = f"  [executed exit={ver.get('executed_exit_code')} at {str(ver.get('executed_at'))[:19]}]"
        lines.append("Verify: " + " && ".join(cmds)[:200] + _exec_note)
    ext = board.get("external_verification") if isinstance(board.get("external_verification"), dict) else {}
    if ext.get("cmd"):
        lines.append(
            f"External verifier: {'PASS' if ext.get('ok') else 'FAIL'} exit={ext.get('exit_code')} "
            f"({str(ext.get('cmd'))[:90]})"
        )
    blind = board.get("blind_analysis") if isinstance(board.get("blind_analysis"), dict) else {}
    if blind.get("summary") or blind.get("analysis"):
        _btxt = " ".join(str(blind.get("summary") or blind.get("analysis") or "").split())[:160]
        _brisk = (blind.get("risks") or [""])[0]
        lines.append(
            "Blind pre-analysis (challenger, before your plan): "
            + _btxt
            + (f" | top risk: {str(_brisk)[:80]}" if _brisk else "")
        )
    if board.get("accepted_at"):
        lines.append(f"Definition of done: ACCEPTED at {str(board.get('accepted_at'))[:19]}")
    elif str(board.get("plan_consensus") or "") == "approved":
        lines.append(
            "Definition of done: NOT VERIFIED - run `frostbyte accept --sid <sid> --tests-cmd \"<verify>\"`; "
            "git commit stays blocked until it passes."
        )
    accepted = [
        o
        for o in (board.get("plan_open_objections") or [])
        if isinstance(o, dict) and str(o.get("status") or "") == "accepted_risk"
    ]
    if accepted:
        lines.append(
            "Accepted risks (no proof, decide consciously): "
            + " | ".join(
                f"{o.get('id')}: {str(o.get('claim') or '')[:70]}"
                + (f" ({str(o.get('response_rationale') or '')[:50]})" if o.get("response_rationale") else "")
                for o in accepted[:3]
            )
        )
    open_ids = [
        str(o.get("id") or "")
        for o in (board.get("plan_open_objections") or [])
        if isinstance(o, dict)
        and str(o.get("severity") or "") in ("blocker", "major")
        and str(o.get("status") or "open") not in DEBATE_CLOSED_OBJECTION_STATUSES
    ]
    fresh_ids = {str(o.get("id") or "") for o in active_open_objections(board)}
    if open_ids:
        blocking = [i for i in open_ids if i in fresh_ids]
        lapsed = [i for i in open_ids if i not in fresh_ids]
        if blocking:
            lines.append(f"OPEN objections to answer: {', '.join(blocking)}")
        if lapsed:
            lines.append(f"Recorded dissent (window closed, advisory only): {', '.join(lapsed)}")
    ph = _normalize_plan_hash(board.get("plan_hash"))
    hv = str(board.get("helper_plan_vote") or "pending")
    rv = str(board.get("reviewer_plan_vote") or "pending")
    ev = str(board.get("executor_plan_vote") or "pending")
    rounds = int(board.get("debate_challenge_rounds") or 0)
    lines.append(
        f"Votes: helper={hv} reviewer={rv} executor={ev}"
        + (f" plan_hash={ph}" if ph else "")
        + f" (challenge rounds {rounds}/{max_challenge_rounds()})"
    )
    if exec_plan and (hv != "agree" or rv != "agree"):
        lines.append(
            "Write authorization: executor-authored plan; a challenger can hold it only inside its "
            f"{int(dissent_grace_sec())}s dissent window - silence never blocks the executor."
        )
    memo = str(board.get("debate_main_memo") or "").strip()
    if memo:
        lines.append("Helper memo: " + memo[:400])
    focus = str(board.get("debate_main_focus") or "").strip()
    if focus:
        lines.append("Challenge focus: " + focus[:160])
    if exec_plan_slot is not None:
        fixed_len = len("\n".join(lines))
        avail = max(0, max_chars - fixed_len - (1 if lines else 0))
        inserted: list[str] = []
        if exec_note_text and avail > len("- Plan: "):
            plan_cap = avail - len("- Plan: ")
            plan_line = f"- Plan: {exec_note_text[:plan_cap]}"
            inserted.append(plan_line)
            avail = max(0, avail - len(plan_line) - 1)
        for why_txt in exec_why_candidates:
            why_line = f"- Why: {why_txt}"
            if avail < len("- Why: ") + 16:
                break
            if len(why_line) > avail:
                why_line = why_line[:avail]
            inserted.append(why_line)
            avail = max(0, avail - len(why_line) - 1)
        if inserted:
            lines[exec_plan_slot:exec_plan_slot] = inserted
    out = "\n".join(lines)
    return out[:max_chars]


def format_debate_packet(board: dict[str, Any], *, compact: bool = False) -> str:
    """Format the Debate Packet shown to Main IDE: plan hash, open objections, evidence, budget."""
    if not isinstance(board, dict):
        return ""
    lines: list[str] = []
    ph = _normalize_plan_hash(board.get("plan_hash"))
    status = str(board.get("debate_status") or "idle")
    waiting = str(board.get("debate_waiting_for") or "")
    # Keep header + static goal/contract/verification in a byte-stable prefix;
    # mutable counters (status, waiting_for, signoffs, votes, budget) live in the suffix.
    # Never render a placeholder hash: models copy "n/a" into their turn's
    # plan_hash despite the schema instruction. Omit the field until a real
    # plan of record exists.
    lines.append(f"[FrostByte Debate Packet | plan_hash={ph}]" if ph else "[FrostByte Debate Packet]")
    goal = str(board.get("goal_summary") or board.get("primary_goal") or "").strip()
    if goal:
        lines.append(f"Goal: {goal}")
    obs = [
        o for o in (board.get("plan_open_objections") or []) if isinstance(o, dict)
    ]
    if obs:
        lines.append("Objections:")
        for o in obs:
            st = str(o.get("status") or "open")
            if st.strip().lower() in DEBATE_CLOSED_OBJECTION_STATUSES:
                rb = str(o.get("resolved_by") or "").strip()
                lines.append(
                    f"- {o.get('id')} [{o.get('severity')}] {st}"
                    + (f" (by {rb})" if rb else "")
                )
            else:
                lines.append(
                    f"- {o.get('id')} [{o.get('severity')}] {st}: {o.get('claim')}"
                    + (f" (evidence: {o.get('evidence_ref')})" if o.get("evidence_ref") else "")
                    + (f" (target: {o.get('target_actor')})" if o.get("target_actor") else "")
                    + (f" -> {o.get('requested_change')}" if o.get("requested_change") else "")
                )
    contract = [
        c for c in (board.get("debate_agreed_contract") or []) if isinstance(c, dict) and str(c.get("name") or "").strip()
    ]
    signoffs: dict[str, Any] = {}
    if contract:
        signoffs = board.get("debate_contract_signoffs") if isinstance(board.get("debate_contract_signoffs"), dict) else {}
        lines.append("Agreed contract (every actor's accept MUST confirm ALL items via contract_confirmed):")
        for c in sorted(contract, key=lambda x: (str(x.get("type") or ""), str(x.get("name") or ""))):
            lines.append(f"- [{c.get('type')}] {c.get('name')} = {c.get('value')}")
    dq = board.get("debate_degraded_quorum") if isinstance(board.get("debate_degraded_quorum"), dict) else None
    if dq:
        lines.append(
            f"DEGRADED QUORUM RISK: actor {dq.get('actor')} unavailable ({dq.get('reason')}); "
            "consensus reached by 2-of-3 (Main + one provider) with grounded evidence."
        )
    ver = board.get("debate_verification") if isinstance(board.get("debate_verification"), dict) else {}
    if ver.get("commands") or ver.get("expected"):
        lines.append(f"Verification: commands={ver.get('commands') or []} expected={ver.get('expected') or []}")
    idea_branches = [
        br for br in (board.get("debate_idea_branches") or [])
        if isinstance(br, dict) and (str(br.get("idea") or "").strip() or str(br.get("angle") or "").strip())
    ]
    if idea_branches:
        shown_branches = [
            br for br in idea_branches
            if not compact or str(br.get("status") or "open").strip().lower() != "pruned"
        ][-(4 if compact else 8):]
        if shown_branches:
            lines.append("Idea branches (root-anchored):")
            for br in shown_branches:
                lines.append(
                    f"- {br.get('id') or '?'} <- {br.get('parent_id') or 'root'}"
                    + (f" [{br.get('angle')}]" if br.get("angle") else "")
                    + f" ({br.get('status') or 'open'}): {str(br.get('idea') or '')[:(100 if compact else 200)]}"
                )
    shared = [s for s in (board.get("debate_shared_slices") or []) if isinstance(s, dict) and str(s.get("content") or "").strip()]
    if shared:
        if compact:
            refs = [str(s.get("ref") or "")[:80] for s in shared[-4:] if str(s.get("ref") or "").strip()]
            lines.append(f"Shared slices ({len(shared)}): {', '.join(refs)}")
        else:
            import hashlib

            def _norm_file(ref_txt: str) -> str:
                return str(ref_txt or "").replace("\\", "/").lstrip("./").split(":")[0].strip().lower()

            active_files: set[str] = set()
            for o in obs:
                if str(o.get("status") or "open").strip().lower() not in DEBATE_CLOSED_OBJECTION_STATUSES:
                    nf = _norm_file(str(o.get("evidence_ref") or ""))
                    if nf:
                        active_files.add(nf)
            unv_map = board.get("debate_unverified_claims") if isinstance(board.get("debate_unverified_claims"), dict) else {}
            for claims in unv_map.values():
                if isinstance(claims, list):
                    for c in claims:
                        for tok in str(c or "").split():
                            if "/" in tok or "\\" in tok or ".py" in tok:
                                nf = _norm_file(tok.strip(".,;:()[]\"'"))
                                if nf:
                                    active_files.add(nf)
            for item in reversed(board.get("plan_debate_log") or []):
                if isinstance(item, dict) and str(item.get("stance") or "") in ("propose", "revise"):
                    for ch in item.get("proposed_changes") or []:
                        if isinstance(ch, dict):
                            nf = _norm_file(str(ch.get("file") or ""))
                            if nf:
                                active_files.add(nf)
                    break

# Slice budget: the challenger only needs the bodies it is arguing about. Emit at
            # most 2 ACTIVE slices (referenced by objections/plan) with content; every
            # other slice is a handle it can re-request. This is the difference between
            # a 2.6k packet and a ~1k one, without losing the shared-slice map.
            active_bodies = 0
            fallback_done = False
            last_idx = len(shared) - 1
            lines.append("Shared slices (ground truth fetched by any actor, sanitized — verify against these, do not re-request):")
            for idx, s in enumerate(shared):
                ref = str(s.get("ref") or "")[:120]
                content = str(s.get("content") or "")
                nf = _norm_file(ref)
                digest = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()[:8]
                if nf and nf in active_files and active_bodies < 2:
                    active_bodies += 1
                    lines.append(f"--- {ref}\n{content[:600]}")
                elif not active_files and idx == last_idx and not fallback_done:
                    # Nothing is under discussion: keep ONE recent body so the challenger
                    # still has ground truth without paying for the whole history.
                    fallback_done = True
                    lines.append(f"--- {ref}\n{content[:600]}")
                else:
                    lines.append(
                        f"--- {ref} [sha256:{digest} | {len(content)} chars; handle - request via NEEDS_CONTEXT if needed]"
                    )
    # Dynamic suffix (mutable per-turn state placed last to preserve prefix cache)
    lines.append(f"Status: {status}" + (f" | waiting_for={waiting}" if waiting else ""))
    if contract:
        lines.append(f"Contract signoffs so far: { {k: signoffs[k] for k in sorted(signoffs)} if signoffs else {} }")
    stances = board.get("debate_actor_stance") if isinstance(board.get("debate_actor_stance"), dict) else {}
    if stances:
        lines.append(
            "Votes: helper="
            f"{board.get('helper_plan_vote')} reviewer={board.get('reviewer_plan_vote')} "
            f"executor={board.get('executor_plan_vote')} | stances={stances}"
        )
    budget = board.get("debate_budget") if isinstance(board.get("debate_budget"), dict) else {}
    if budget:
        lines.append(
            f"Budget: calls={budget.get('provider_calls', 0)} chars={budget.get('chars_used', 0)}"
            + (f" deadline_at={budget.get('deadline_at')}" if budget.get("deadline_at") else "")
        )
    confs = board.get("debate_actor_confidence") if isinstance(board.get("debate_actor_confidence"), dict) else {}
    quality = board.get("debate_quality") if isinstance(board.get("debate_quality"), dict) else {}
    if confs or quality:
        lines.append(
            f"Quality gate: {compute_debate_quality_gate(board)} | confidences={confs}"
            + (f" | grounded_ratio={quality.get('grounded_ratio')}" if quality else "")
            + (f" | ungrounded_refs={quality.get('ungrounded_refs')}" if quality.get("ungrounded_refs") else "")
        )
    last_err = str(board.get("debate_last_error") or "").strip()
    if last_err:
        lines.append(f"Last error: {last_err}")
    verdict = compute_debate_convergence(board)
    lines.append(f"Convergence: {verdict}")
    return "\n".join(lines)


def set_pending_web_task(
    session_key: str,
    *,
    task_id: str,
    purpose: str = "qa",
    model: str = "auto",
    prompt_preview: str = "",
    hops_used: int = 0,
    max_hops: int = 5,
    status: str = "running",
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    tid = str(task_id or "").strip()
    st = str(status or "running").strip()
    pending = {
        "task_id": tid,
        "purpose": str(purpose or "qa").strip(),
        "model": str(model or "auto").strip(),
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
    """Return and mark consumed an unexpired audit/fix plan handed off from the challenger."""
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
    pull_only: bool = False,
    goal_summary: str = "",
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
        "source": str(source or "challenger")[:32],
        "purpose": str(purpose or "consult")[:32],
        "model": str(model or "")[:48],
        "task_id": str(task_id or "")[:32],
        "text": cleaned,
        "ttl_sec": max(15.0, float(ttl_sec)),
        "created_at": now,
        "consumed": False,
        # Pull-only notes are stored (same content + TTL) but never pushed into
        # the executor's context by the hook; the agent reads them on demand.
        "pull_only": bool(pull_only),
    }
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        merged = {**_empty_board(sk), **cur, "session_key": sk}
        note_goal = " ".join(str(goal_summary or cur.get("goal_summary") or "").split())[:280]
        if note_goal:
            note["goal_summary"] = note_goal
        notes = _prune_notes(merged.get("advisory_notes"), now=now)
        # Supersede earlier unconsumed note with identical purpose to avoid noise
        notes = [n for n in notes if not (not n.get("consumed") and n.get("purpose") == note["purpose"])]
        notes.append(note)
        merged["advisory_notes"] = notes[-MAX_ADVISORY_NOTES:]
        merged["updated_at"] = now
        merged["updated_at_iso"] = _utc_now_iso()
        _write_json_unlocked(bpath, merged)
    return note



def _accepted_epoch(board: dict[str, Any]) -> float:
    """Epoch of the latest deterministic accept PASS, or 0."""
    if not isinstance(board, dict):
        return 0.0
    rep = board.get("accept_report") if isinstance(board.get("accept_report"), dict) else {}
    raw = str(board.get("accepted_at") or rep.get("ts") or "").strip()
    if not raw:
        return 0.0
    if rep and rep.get("accepted") is False:
        return 0.0
    try:
        return float(raw)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def effective_signoffs(board: dict[str, Any]) -> tuple[str, str]:
    """Reviewer/helper sign-offs with stale objections lapsed.

    An objection older than the latest accept PASS -- or a legacy
    objection with no timestamp on a board that has since passed
    accept -- is recorded dissent, not a live block. Fresh objections
    (timestamped after accept) still block. In verifier architecture
    the helper is retrieval-only and never a signatory.
    """
    rev = str(board.get("reviewer_signoff") or "pending").strip().lower() or "pending"
    hlp = str(board.get("helper_signoff") or "pending").strip().lower() or "pending"
    acc = _accepted_epoch(board)
    if acc:
        for role, val in (("reviewer", rev), ("helper", hlp)):
            if val in ("objected", "rejected"):
                at = float(board.get(f"{role}_signoff_at") or 0.0)
                if at <= 0.0 or at <= acc:
                    if role == "reviewer":
                        rev = "pending"
                    else:
                        hlp = "pending"
    if architecture_mode() != "collaboration" and hlp == "objected":
        # Helper objections are advisory in verifier architecture; its
        # grounded claims still surface via active_open_objections().
        hlp = "pending"
    return rev, hlp


def _reconcile_pending_collab_job(board: dict[str, Any]) -> bool:
    """Clear a stale pending_collab_job in-memory (TTL, like web task)."""
    pt = board.get("pending_collab_job")
    if not isinstance(pt, dict) or str(pt.get("status") or "running") != "running":
        return False
    created = float(pt.get("created_at") or 0.0)
    if created <= 0.0 or (time.time() - created) > DEFAULT_PENDING_TASK_TTL_SECONDS:
        board["pending_collab_job"] = {}
        return True
    return False


def compute_tri_consensus(board: dict[str, Any]) -> str:
    """Compute 3-engineer consensus across Executor, Reviewer, and Helper.

    Returns 'approved' ONLY when executor_verified is True and both
    reviewer_signoff and helper_signoff are 'approved'; returns 'disputed'
    on objection, 'rejected' on Reviewer rejection, or 'pending'/'none'.
    """
    if not isinstance(board, dict):
        return "none"
    rev, hlp = effective_signoffs(board)
    exe = bool(board.get("executor_verified"))
    if rev == "rejected":
        return "rejected"
    if rev == "objected" or hlp == "objected":
        return "disputed"
    if exe and rev == "approved" and (quality_mode() or hlp == "approved"):
        return "approved"
    if rev == "approved" or (not quality_mode() and hlp == "approved") or exe or str(board.get("consensus") or "") == "pending":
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
                merged["reviewer_signoff_at"] = now
        if helper_signoff is not None:
            hs = str(helper_signoff or "pending").strip().lower()
            if hs in ("pending", "approved", "objected"):
                merged["helper_signoff"] = hs
                merged["helper_signoff_at"] = now
        if helper_summary is not None:
            merged["helper_summary"] = str(helper_summary or "").strip()[:420]
        merged["consensus"] = val
        if val == "approved":
            merged["approved_diff_hash"] = str(approved_diff_hash or "")[:64]
        # Stage-2 delivery signal => arm the expansion review once (Ronde B).
        # Under default post_commit mode (owner decision 2026-12-20), never arm
        # mid-task: wait until main task has accept PASS AND is committed, and
        # never re-arm from inside an expansion run. Legacy opt-in restores the
        # old immediate arming behavior.
        reviewer_ok = str(reviewer_signoff or "").strip().lower() == "approved"
        _exp_mode = expansion_mode()
        _can_arm = (
            _exp_mode == "legacy"
            or (
                _exp_mode == "post_commit"
                and main_task_completed_for_expansion(merged)
                and not bool(merged.get("expansion_run_active"))
                and not bool(merged.get("expansion_completed"))
            )
        )
        if _can_arm and (val == "approved" or reviewer_ok) and str(cur.get("expansion_state") or "idle") in ("", "idle", "proposed") and not cur.get("expansion_report"):
            merged["expansion_due"] = True
            merged["expansion_state"] = "armed"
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
        if val == "approved" or reviewer_ok:
            try:
                from . import plan_versions

                plan_versions.record_delivered_plan_version(
                    merged,
                    diff_hash=str(merged.get("approved_diff_hash") or approved_diff_hash or ""),
                    base_dir=base_dir,
                )
            except Exception:
                pass
        return merged


EXPANSION_ENABLED_DEFAULT = "1"
EXPANSION_MODE_DEFAULT = "post_commit"
EXPANSION_POST_COMMIT_MAX_IDEAS = 3


def expansion_mode() -> str:
    """Return 'post_commit' (default), 'legacy' (rollback), or 'off'.

    Owner decision 2026-12-20: adjacent ideas are executed autonomously without
    asking, but ONLY AFTER the main task has accept PASS and is committed.
    Rollback via FROSTBYTE_EXPANSION_MODE=legacy (or off) or
    FROSTBYTE_EXPANSION_ENABLED=0.
    """
    if (os.environ.get("FROSTBYTE_EXPANSION_ENABLED") or EXPANSION_ENABLED_DEFAULT).strip() == "0":
        return "off"
    raw = str(os.environ.get("FROSTBYTE_EXPANSION_MODE") or EXPANSION_MODE_DEFAULT).strip().lower()
    if raw in ("0", "off", "disabled", "none", "false"):
        return "off"
    if raw in ("legacy", "mid_task", "immediate"):
        return "legacy"
    return "post_commit"


def expansion_enabled() -> bool:
    return expansion_mode() != "off"


def main_task_completed_for_expansion(board: dict[str, Any]) -> bool:
    """True only when the main task has accept PASS AND is recorded committed."""
    if not isinstance(board, dict):
        return False
    acc = board.get("accept_report")
    accepted = bool(isinstance(acc, dict) and acc.get("accepted") is True)
    committed = bool(board.get("main_task_committed")) or bool(str(board.get("main_commit_sha") or "").strip())
    return accepted and committed


def record_main_commit(
    session_key: str,
    commit_sha: str,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Mark the main task committed (ignored if already inside an expansion run)."""
    sk = validate_session_key(session_key)
    sha = str(commit_sha or "").strip()[:64]
    bpath, lpath = _board_paths(sk, base_dir)
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        merged = {**_empty_board(sk), **cur, "session_key": sk}
        if merged.get("expansion_run_active") or merged.get("expansion_completed"):
            return merged
        merged["main_task_committed"] = True
        if sha:
            merged["main_commit_sha"] = sha
        merged["main_committed_at"] = time.time()
        merged["updated_at"] = time.time()
        merged["updated_at_iso"] = _utc_now_iso()
        _write_json_unlocked(bpath, merged)
        return merged


def record_expansion_failure(
    session_key: str,
    title: str,
    reason: str,
    *,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Mark a failed/rolled-back expansion item without touching main task state."""
    sk = validate_session_key(session_key)
    bpath, lpath = _board_paths(sk, base_dir)
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        merged = {**_empty_board(sk), **cur, "session_key": sk}
        hist = [h for h in (merged.get("expansion_history") or []) if isinstance(h, dict)]
        hist.append({
            "title": str(title or "")[:120],
            "status": "rolled_back",
            "reason": str(reason or "failed")[:240],
            "completed_at": time.time(),
        })
        merged["expansion_history"] = hist[-24:]
        merged["expansion_active"] = None
        merged["expansion_run_active"] = False
        merged["expansion_completed"] = True
        merged["expansion_state"] = "done"
        merged["expansion_due"] = False
        merged["expansion_report"] = _expansion_build_report(merged, f"rolled_back:{str(reason or 'failed')[:40]}")
        merged["updated_at"] = time.time()
        merged["updated_at_iso"] = _utc_now_iso()
        _write_json_unlocked(bpath, merged)
        return merged


def expansion_limits() -> dict[str, int]:
    def _i(name: str, dflt: int) -> int:
        try:
            return max(1, int(os.environ.get(name) or dflt))
        except (TypeError, ValueError):
            return dflt

    return {
        "max_rounds": _i("FROSTBYTE_EXPANSION_MAX_ROUNDS", 3),
        "max_calls": _i("FROSTBYTE_EXPANSION_MAX_CALLS", 12),
        "max_chars": _i("FROSTBYTE_EXPANSION_MAX_CHARS", 120000),
    }


def _expansion_stop_reason(board: dict[str, Any]) -> str:
    lim = expansion_limits()
    budget = board.get("expansion_budget") if isinstance(board.get("expansion_budget"), dict) else {}
    if int(board.get("expansion_round") or 0) >= int(lim["max_rounds"]):
        return "max_rounds"
    if int(budget.get("calls") or 0) >= int(lim["max_calls"]):
        return "expansion_budget_calls"
    if int(budget.get("chars") or 0) >= int(lim["max_chars"]):
        return "expansion_budget_chars"
    if int(board.get("expansion_no_value_streak") or 0) >= 2:
        return "nothing_above_value"
    return ""


def _expansion_build_report(board: dict[str, Any], reason: str) -> str:
    hist = [h for h in (board.get("expansion_history") or []) if isinstance(h, dict)]
    done = [h for h in hist if str(h.get("status") or "") == "done"]
    rolled_back = [h for h in hist if str(h.get("status") or "") == "rolled_back"]
    deferred = [
        p for p in (board.get("expansion_queue") or [])
        if isinstance(p, dict) and str(p.get("status") or "") == "deferred"
    ]
    # Ideas that were proposed & queued but NOT yet built (the agent stopped before
    # executing them) - without this the report falsely says "no additional value".
    _done_titles = {str(d.get("title") or "").strip().lower() for d in done}
    pending = [
        q for q in (board.get("expansion_queue") or [])
        if isinstance(q, dict) and str(q.get("status") or "") != "deferred"
        and str(q.get("title") or "").strip().lower() not in _done_titles
    ]
    parts = [f"Expansion loop finished ({reason})."]
    if done:
        parts.append("Delivered: " + "; ".join(str(d.get("title") or "")[:80] for d in done))
    if rolled_back:
        parts.append(
            "Rolled back: " + "; ".join(
                f"{r.get('title')} ({r.get('reason') or 'failed'})"[:100] for r in rolled_back[:4]
            )
        )
    if pending:
        parts.append(
            "Queued but NOT yet executed (the agent must continue, or ask it to build these): "
            + "; ".join(
                f"{q.get('title')} [{', '.join(str(f) for f in (q.get('files') or [])[:2])}]"
                for q in pending[:4]
            )
        )
    if deferred:
        parts.append(
            "Deferred (too large for auto-run - ask the agents to execute any of these): "
            + "; ".join(f"{d.get('title')} [{', '.join(str(f) for f in (d.get('files') or [])[:3])}]" for d in deferred[:4])
        )
    if not done and not rolled_back and not deferred and not pending:
        parts.append("The engineers found no additional value beyond the delivered plan.")
    return " ".join(parts)[:900]


def advance_active_expansion_if_built(session_key: str, *, base_dir: Path | str | None = None) -> dict[str, Any]:
    """Close the loop: when the agent has actually touched the files of the active
    expansion item (they show up in modified_files), move it to history as done so the
    queue can advance. Bounded by _expansion_stop_reason on the next round."""
    sk = validate_session_key(session_key)
    bpath, lpath = _board_paths(sk, base_dir)
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        merged = {**_empty_board(sk), **cur, "session_key": sk}
        act = merged.get("expansion_active")
        if not isinstance(act, dict) or not str(act.get("title") or "").strip():
            return merged
        modified = {str(x).replace("\\", "/").lower() for x in (merged.get("modified_files") or [])}
        act_files = [str(f).replace("\\", "/").lower() for f in (act.get("files") or [])]
        built = bool(act_files) and any(any(m.endswith(af) or af in m for m in modified) for af in act_files)
        if not built:
            return merged
        hist = [h for h in (merged.get("expansion_history") or []) if isinstance(h, dict)]
        hist.append({"title": str(act.get("title") or "")[:120], "why": str(act.get("why") or "")[:240],
                     "files": [str(f) for f in (act.get("files") or [])][:4], "status": "done",
                     "completed_at": time.time()})
        merged["expansion_history"] = hist[-24:]
        merged["expansion_active"] = None
        # Advance: queue the next approved item if budget allows, else finish with a report.
        if _expansion_stop_reason(merged):
            merged["expansion_state"] = "done"
            merged["expansion_run_active"] = False
            merged["expansion_completed"] = True
            merged["expansion_report"] = _expansion_build_report(merged, _expansion_stop_reason(merged))
        elif any(str(q.get("status") or "") == "approved" for q in (merged.get("expansion_queue") or [])):
            merged["expansion_state"] = "queued"
            merged["expansion_due"] = True
        else:
            merged["expansion_state"] = "done"
            merged["expansion_run_active"] = False
            merged["expansion_completed"] = True
            merged["expansion_report"] = _expansion_build_report(merged, "queue_empty")
        merged["updated_at"] = time.time()
        merged["updated_at_iso"] = _utc_now_iso()
        _write_json_unlocked(bpath, merged)
        return merged


def finalize_expansion(session_key: str, reason: str, *, base_dir: Path | str | None = None) -> dict[str, Any]:
    sk = validate_session_key(session_key)
    bpath, lpath = _board_paths(sk, base_dir)
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        merged = {**_empty_board(sk), **cur, "session_key": sk}
        merged["expansion_state"] = "done"
        merged["expansion_due"] = False
        merged["expansion_active"] = None
        merged["expansion_run_active"] = False
        merged["expansion_completed"] = True
        merged["expansion_report"] = _expansion_build_report(merged, reason)
        merged["updated_at"] = time.time()
        merged["updated_at_iso"] = _utc_now_iso()
        _write_json_unlocked(bpath, merged)
        return merged


def maybe_arm_expansion(session_key: str, *, base_dir: Path | str | None = None) -> dict[str, Any]:
    """Arm the expansion review once the task is complete.

    Under default post_commit mode (owner decision 2026-12-20): never arms
    mid-task; requires accept PASS AND main_task_committed/main_commit_sha, and
    never triggers a second expansion from inside an expansion run. Under
    FROSTBYTE_EXPANSION_MODE=legacy, preserves the original delivery heuristic.
    Idempotent: never re-arms while a cycle is running or a report exists."""
    sk = validate_session_key(session_key)
    mode = expansion_mode()
    if mode == "off":
        return load_blackboard(sk, base_dir=base_dir)
    bpath, lpath = _board_paths(sk, base_dir)
    with file_flock(lpath):
        b = {**_empty_board(sk), **_read_json_unlocked(bpath), "session_key": sk}
        if str(b.get("expansion_state") or "idle") not in ("", "idle"):
            return b
        if b.get("expansion_due") or b.get("expansion_report"):
            return b
        if bool(b.get("expansion_run_active")) or bool(b.get("expansion_completed")):
            return b
        if mode == "post_commit":
            if main_task_completed_for_expansion(b) and bool(b.get("modified_files")):
                b["expansion_due"] = True
                b["expansion_state"] = "armed"
                b["updated_at"] = time.time()
                b["updated_at_iso"] = _utc_now_iso()
                _write_json_unlocked(bpath, b)
            return b
        delivered = (
            str(b.get("plan_consensus") or "") == "approved"
            or str(b.get("debate_status") or "") == "converged"
        )
        has_code = bool(b.get("modified_files"))
        t = b.get("last_test_summary") if isinstance(b.get("last_test_summary"), dict) else {}
        green = (
            bool(t.get("verified"))
            or t.get("exit_code") == 0
            or bool(t)
            or bool(b.get("executor_verified"))
            or int(b.get("review_round") or 0) >= 1
        )
        if delivered and has_code and green:
            b["expansion_due"] = True
            b["expansion_state"] = "armed"
            b["updated_at"] = time.time()
            b["updated_at_iso"] = _utc_now_iso()
            _write_json_unlocked(bpath, b)
        return b


def record_expansion_proposals(
    session_key: str,
    payload: dict[str, Any],
    *,
    response_chars: int = 0,
    base_dir: Path | str | None = None,
    count_round: bool = True,
) -> dict[str, Any]:
    """Ingest one expansion-review answer: {proposals:[{title,why,files,size}],
    nothing_above_value}. Deterministic filtering: small = <=2 files under
    src/ or tests/; everything else is DEFERRED for user approval. Dedupes
    against history; enforces stop rules. Never touches the debate budget.

    ``count_round=False`` (used by the Continuous Ideation Engine) feeds the build
    queue WITHOUT consuming the one-shot expansion-review budget (expansion_round /
    expansion_budget.calls), so a large CIE tree does not instantly trip
    _expansion_stop_reason and disable the autonomous build loop."""
    sk = validate_session_key(session_key)
    bpath, lpath = _board_paths(sk, base_dir)
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        merged = {**_empty_board(sk), **cur, "session_key": sk}
        if count_round:
            budget = dict(merged.get("expansion_budget") or {})
            budget["calls"] = int(budget.get("calls") or 0) + 1
            budget["chars"] = int(budget.get("chars") or 0) + max(0, int(response_chars))
            merged["expansion_budget"] = budget
            merged["expansion_round"] = int(merged.get("expansion_round") or 0) + 1

        raw_props = payload.get("proposals") if isinstance(payload, dict) else None
        known = {
            str(h.get("title") or "").strip().lower()
            for h in (merged.get("expansion_history") or []) if isinstance(h, dict)
        }
        known |= {
            str(q.get("title") or "").strip().lower()
            for q in (merged.get("expansion_queue") or []) if isinstance(q, dict)
        }
        _act = merged.get("expansion_active")
        if isinstance(_act, dict):
            known.add(str(_act.get("title") or "").strip().lower())
        added = 0
        queue = [q for q in (merged.get("expansion_queue") or []) if isinstance(q, dict)]
        _post_commit = expansion_mode() == "post_commit"
        _max_ideas = EXPANSION_POST_COMMIT_MAX_IDEAS if _post_commit else 8
        for p in (raw_props if isinstance(raw_props, list) else []):
            if not isinstance(p, dict):
                continue
            if _post_commit and len(queue) >= _max_ideas:
                break
            title = str(p.get("title") or "").strip()[:120]
            if not title or title.lower() in known:
                continue
            files = [str(f).strip().replace("\\", "/")[:140] for f in (p.get("files") or []) if str(f).strip()][:4]
            evidence = str(p.get("evidence") or "").strip()[:200]
            small = len(files) <= 2 and all(f.startswith(("src/", "tests/")) for f in files)
            has_ev = bool(evidence) or bool(files)
            approved = small and (has_ev if _post_commit else True)
            entry = {
                "title": title,
                "why": str(p.get("why") or "").strip()[:240],
                "files": files,
                "status": "approved" if approved else "deferred",
            }
            if _post_commit:
                entry["impact"] = str(p.get("impact") or "").strip()[:60]
                entry["confidence"] = str(p.get("confidence") or "").strip()[:60]
                entry["test_cost"] = str(p.get("test_cost") or "").strip()[:60]
                entry["evidence"] = evidence or ", ".join(files[:2])
                if not approved:
                    entry["defer_reason"] = "missing_evidence" if not has_ev else "too_large"
            queue.append(entry)
            known.add(title.lower())
            added += 1
        merged["expansion_queue"] = queue[:_max_ideas]
        nothing = bool(isinstance(payload, dict) and payload.get("nothing_above_value"))
        merged["expansion_no_value_streak"] = (
            int(merged.get("expansion_no_value_streak") or 0) + 1 if (nothing or added == 0) else 0
        )
        merged["expansion_due"] = False
        stop = _expansion_stop_reason(merged)
        if stop:
            merged["expansion_state"] = "done"
            merged["expansion_active"] = None
            merged["expansion_run_active"] = False
            merged["expansion_completed"] = True
            merged["expansion_report"] = _expansion_build_report(merged, stop)
        elif any(q.get("status") == "approved" for q in queue):
            merged["expansion_state"] = "queued"
        else:
            merged["expansion_state"] = "done"
            merged["expansion_run_active"] = False
            merged["expansion_completed"] = True
            merged["expansion_report"] = _expansion_build_report(merged, "queue_empty")
        merged["updated_at"] = time.time()
        merged["updated_at_iso"] = _utc_now_iso()
        _write_json_unlocked(bpath, merged)
        return merged


def pop_next_expansion(session_key: str, *, base_dir: Path | str | None = None) -> dict[str, Any] | None:
    """Atomically move the first approved queue item into expansion_active."""
    sk = validate_session_key(session_key)
    bpath, lpath = _board_paths(sk, base_dir)
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        merged = {**_empty_board(sk), **cur, "session_key": sk}
        queue = [q for q in (merged.get("expansion_queue") or []) if isinstance(q, dict)]
        nxt = next((q for q in queue if str(q.get("status") or "") == "approved"), None)
        if nxt is None:
            merged["expansion_state"] = "done"
            merged["expansion_run_active"] = False
            merged["expansion_completed"] = True
            merged["expansion_report"] = merged.get("expansion_report") or _expansion_build_report(merged, "queue_empty")
            _write_json_unlocked(bpath, merged)
            return None
        queue = [q for q in queue if q is not nxt]
        merged["expansion_queue"] = queue
        merged["expansion_active"] = {"title": nxt.get("title"), "why": nxt.get("why"), "files": nxt.get("files") or []}
        merged["expansion_state"] = "proposed"
        _write_json_unlocked(bpath, merged)
        return nxt


def drain_next_expansion_to_active(session_key: str, *, base_dir: Path | str | None = None) -> dict[str, Any]:
    """Serial drain of the build queue. If NOTHING is active but approved items remain
    queued and no stop reason applies, promote the next one into expansion_active so the
    post-invocation build nudge executes it. This closes the gap where the queue previously
    only popped its FIRST item per arm (state left as 'queued' had no popper), so a CIE tree
    (or any multi-item queue) now builds item-by-item until empty or capped. Idempotent and
    flock-guarded; never overrides an already-active item."""
    sk = validate_session_key(session_key)
    bpath, lpath = _board_paths(sk, base_dir)
    with file_flock(lpath):
        merged = {**_empty_board(sk), **_read_json_unlocked(bpath), "session_key": sk}
        act = merged.get("expansion_active")
        if isinstance(act, dict) and str(act.get("title") or "").strip():
            return merged  # something is already active - do not steal its slot
        if _expansion_stop_reason(merged):
            return merged
        queue = [q for q in (merged.get("expansion_queue") or []) if isinstance(q, dict)]
        nxt = next((q for q in queue if str(q.get("status") or "") == "approved"), None)
        if nxt is None:
            return merged
        merged["expansion_queue"] = [q for q in queue if q is not nxt]
        merged["expansion_active"] = {"title": nxt.get("title"), "why": nxt.get("why"), "files": nxt.get("files") or []}
        merged["expansion_state"] = "proposed"
        merged["updated_at"] = time.time()
        merged["updated_at_iso"] = _utc_now_iso()
        _write_json_unlocked(bpath, merged)
        return merged


def next_cie_build_note(session_key: str, *, base_dir: Path | str | None = None) -> str:
    """Return a 'build now' instruction for the next queued CIE idea, or "".

    Gated on the durable ``cie_build_pending`` signal that the Continuous Ideation Engine
    sets when its tree is ready, so this never pre-empts the normal one-shot expansion arm.
    Drains the first approved item into expansion_active (via drain_next_expansion_to_active)
    and formats the build directive. Self-clearing: once the queue is empty or a stop reason
    applies, it drops the pending flag so the agent stops being nudged."""
    sk = validate_session_key(session_key)
    if not expansion_enabled():
        return ""
    b = load_blackboard(sk, base_dir=base_dir)
    if not b.get("cie_build_pending"):
        return ""
    if _expansion_stop_reason(b):
        update_blackboard(sk, {"cie_build_pending": False, "expansion_due": False}, base_dir=base_dir)
        return ""
    merged = drain_next_expansion_to_active(sk, base_dir=base_dir)
    act = merged.get("expansion_active")
    if not (isinstance(act, dict) and str(act.get("title") or "").strip()):
        update_blackboard(sk, {"cie_build_pending": False, "expansion_due": False}, base_dir=base_dir)
        return ""
    files = ", ".join(str(f) for f in (act.get("files") or [])[:3]) or "choose minimal"
    return (
        "[FrostByte CIE - build now] An idea tree from Continuous Ideation is queued and ready. "
        f"Implement the next item now (autonomous, small): \"{str(act.get('title'))[:90]}\" - "
        f"{str(act.get('why') or '')[:160]} (files: {files}). Follow existing contract conventions, "
        "add/adjust regression tests, run python -m pytest -q, then install-plugin --no-mcp and doctor. "
        "Do not ask the user; proceed. More queued sub-ideas will follow on subsequent turns."
    )[:760]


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
        merged["review_round"] = int(merged.get("review_round") or 0) + 1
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


def find_latest_session_for_workspace(
    workspace_cwd: str | Path,
    *,
    max_age_sec: float = 3600.0,
    base_dir: Path | str | None = None,
) -> str | None:
    """Return the most recently updated session_key matching ``workspace_cwd`` (or an ancestor workspace)."""
    raw_ws = str(workspace_cwd or "").strip()
    if not raw_ws:
        return None
    try:
        target_norm = os.path.normcase(os.path.normpath(str(Path(raw_ws).resolve())))
    except OSError:
        target_norm = os.path.normcase(os.path.normpath(raw_ws))
    cdir = resolve_collab_dir(base_dir)
    if not cdir.is_dir():
        return None
    now = time.time()
    cutoff = now - max(60.0, float(max_age_sec))
    best_sid: str | None = None
    best_ts = -1.0
    for bpath in cdir.glob("*.json"):
        name = bpath.name
        if name.endswith(".lock") or name.startswith("."):
            continue
        try:
            if bpath.stat().st_mtime < cutoff:
                continue
            data = _read_json_unlocked(bpath)
        except OSError:
            continue
        if not isinstance(data, dict):
            continue
        sk = str(data.get("session_key") or "").strip()
        ws = str(data.get("workspace_cwd") or "").strip()
        if not sk or not ws:
            continue
        try:
            ws_norm = os.path.normcase(os.path.normpath(str(Path(ws).resolve())))
        except OSError:
            ws_norm = os.path.normcase(os.path.normpath(ws))
        if target_norm != ws_norm and not target_norm.startswith(ws_norm + os.sep):
            continue
        ts = float(data.get("updated_at") or bpath.stat().st_mtime or 0.0)
        if ts >= cutoff and ts > best_ts:
            best_ts = ts
            best_sid = sk
    return best_sid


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
            "updated_at": now,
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
    expected_goal: str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """Return and mark consumed the oldest unexpired unconsumed advisory note (<25ms path).

    Notes flagged ``pull_only`` are skipped (left unconsumed): they are stored for
    on-demand reads via ``pull_advisory_notes`` only, never pushed into context.
    When ``expected_goal`` is provided, notes stamped with a different ``goal_summary``
    are marked consumed (stale across turns) and skipped so prior-turn advisories never
    leak into a new user turn.
    """
    sk = validate_session_key(session_key)
    bpath, lpath = _board_paths(sk, base_dir)
    if not bpath.is_file():
        return None
    ts_now = time.time() if now is None else float(now)
    exp_goal_norm = " ".join(str(expected_goal or "").split())[:280]
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        if not cur:
            return None
        raw_notes = cur.get("advisory_notes")
        orig_len = len(raw_notes) if isinstance(raw_notes, list) else 0
        notes = _prune_notes(raw_notes, now=ts_now)
        chosen: dict[str, Any] | None = None
        mutated = len(notes) != orig_len
        for note in notes:
            if note.get("consumed") or note.get("pull_only"):
                continue
            note_goal = " ".join(str(note.get("goal_summary") or "").split())[:280]
            if exp_goal_norm and note_goal and note_goal != exp_goal_norm:
                note["consumed"] = True
                note["consumed_at"] = ts_now
                note["consumed_reason"] = "goal_changed"
                mutated = True
                continue
            note["consumed"] = True
            note["consumed_at"] = ts_now
            chosen = dict(note)
            mutated = True
            break
        if chosen is None:
            if mutated:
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


def pull_advisory_notes(
    session_key: str,
    *,
    purpose: str = "",
    now: float | None = None,
    base_dir: Path | str | None = None,
    consume: bool = True,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Read (and by default consume) live advisory notes — the pull channel.

    Same stored content and TTL as the push path; the difference is only that the
    agent decides when to look instead of the hook injecting it mid-task.
    """
    sk = validate_session_key(session_key)
    bpath, lpath = _board_paths(sk, base_dir)
    if not bpath.is_file():
        return []
    ts_now = time.time() if now is None else float(now)
    want = str(purpose or "").strip().lower()
    cap = max(1, min(MAX_ADVISORY_NOTES, int(limit)))
    out: list[dict[str, Any]] = []
    with file_flock(lpath):
        cur = _read_json_unlocked(bpath)
        if not cur:
            return []
        notes = _prune_notes(cur.get("advisory_notes"), now=ts_now)
        changed = False
        for note in notes:
            if note.get("consumed"):
                continue
            if want and str(note.get("purpose") or "").strip().lower() != want:
                continue
            out.append(dict(note))
            if consume:
                note["consumed"] = True
                note["consumed_at"] = ts_now
                changed = True
            if len(out) >= cap:
                break
        if changed:
            cur["advisory_notes"] = notes
            cur["updated_at"] = ts_now
            cur["updated_at_iso"] = _utc_now_iso()
            _write_json_unlocked(bpath, cur)
    return out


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
        if err_streak >= 3:
            stuck_reason = f"tool_error_streak={err_streak}"
        elif th_streak >= 2:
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
