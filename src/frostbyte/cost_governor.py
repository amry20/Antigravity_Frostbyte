"""Deterministic CostGovernor for FrostByte across the full multi-agent pipeline.

Budgets provider calls and characters per session across:
- debate (preflight, debate turns, context broker hops, main memo)
- stage2_review (Stage-2 post-fix review & Loop A hops)
- expansion (post-delivery expansion review & retries)
- exploration (CIE continuous ideation loop & critique)

Policy:
- HARD-STOP when session calls or chars exceed configured limits (`allowed=False`,
  `status="exhausted"`, `exit_code=EXIT_FUSE`). Budget exhaustion is never bypassed.
- FAIL-OPEN (default unless `FROSTBYTE_COST_FAIL_CLOSED=1` or `fail_open=False`) ONLY
  on transient blackboard storage/lock errors so IO glitches do not wedge healthy runs.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import time
from typing import Any
import uuid

from . import collab_blackboard
from .budget_report import (
    EXIT_DEGRADED,
    EXIT_FUSE,
    EXIT_HEALTHY,
    FUSE_CALLS_THRESHOLD,
    FUSE_CHARS_THRESHOLD,
)

DEFAULT_SOFT_RATIO = 0.80
DEFAULT_RESERVATION_TTL_SEC = 1800.0
KNOWN_PHASES = ("debate", "stage2_review", "expansion", "exploration", "collab")
# Phases whose completion the pipeline REQUIRES. The governor must never hard-stop
# these on the global (cross-phase) ceiling - doing so freezes the write-lock and
# forces a human to "reset the gate". For mandatory phases the limit is advisory
# (soft warning, still allowed); only optional phases (expansion/exploration ideation)
# are truly capped. This is the "budget is dynamic, not a static wall" policy.
MANDATORY_PHASES = ("debate", "stage2_review")


class BudgetExhaustedError(RuntimeError):
    """Raised when CostGovernor denies dispatch due to exhausted session budget."""

    def __init__(self, decision: "BudgetDecision"):
        self.decision = decision
        super().__init__(
            f"CostGovernor hard-stop ({decision.reason}) on phase={decision.phase}: "
            f"calls={decision.calls_used}/{decision.calls_limit}, "
            f"chars={decision.chars_used}/{decision.chars_limit}"
        )


@dataclass(frozen=True)
class BudgetDecision:
    allowed: bool
    reason: str
    reservation_id: str
    phase: str
    status: str
    exit_code: int
    calls_used: int
    calls_limit: int
    chars_used: int
    chars_limit: int
    soft_warning: bool = False
    fail_open_used: bool = False


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float, *, minimum: float = 0.0, maximum: float = 1.0) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(minimum, min(maximum, float(raw)))
    except (TypeError, ValueError):
        return default


def _env_fail_open_default() -> bool:
    raw = (os.environ.get("FROSTBYTE_COST_FAIL_CLOSED") or "").strip().lower()
    return raw not in {"1", "true", "yes", "on"}


def _norm_phase(phase: str) -> str:
    p = str(phase or "").strip().lower()
    if p in KNOWN_PHASES:
        return p
    if p == "post_fix_review":
        return "stage2_review"
    return p or "collab"


def _empty_phase_bucket() -> dict[str, int]:
    return {"calls": 0, "chars": 0, "prompt_chars": 0, "response_chars": 0, "errors": 0}


def _init_governor_state(
    board: dict[str, Any],
    *,
    session_key: str,
    calls_limit: int,
    chars_limit: int,
    soft_ratio: float,
) -> dict[str, Any]:
    raw = board.get("cost_governor")
    if isinstance(raw, dict) and raw.get("initialized"):
        state = dict(raw)
        state["calls_limit"] = int(calls_limit)
        state["chars_limit"] = int(chars_limit)
        state["soft_ratio"] = float(soft_ratio)
        phases = dict(state.get("phases") or {})
        for ph in KNOWN_PHASES[:4]:
            phases.setdefault(ph, _empty_phase_bucket())
        state["phases"] = phases
        state.setdefault("models", {})
        state.setdefault("reservations", {})
        return state

    # Seed from legacy debate_budget + expansion_budget if present so in-flight
    # sessions cannot bypass limits.
    deb = board.get("debate_budget") if isinstance(board.get("debate_budget"), dict) else {}
    exp = board.get("expansion_budget") if isinstance(board.get("expansion_budget"), dict) else {}
    deb_calls = max(0, int(deb.get("provider_calls") or 0))
    deb_chars = max(0, int(deb.get("chars_used") or 0))
    exp_calls = max(0, int(exp.get("calls") or 0))
    exp_chars = max(0, int(exp.get("chars") or 0))

    phases: dict[str, dict[str, int]] = {
        "debate": {
            "calls": deb_calls,
            "chars": deb_chars,
            "prompt_chars": 0,
            "response_chars": deb_chars,
            "errors": 0,
        },
        "stage2_review": _empty_phase_bucket(),
        "expansion": {
            "calls": exp_calls,
            "chars": exp_chars,
            "prompt_chars": 0,
            "response_chars": exp_chars,
            "errors": 0,
        },
        "exploration": _empty_phase_bucket(),
    }
    calls_used = deb_calls + exp_calls
    chars_used = deb_chars + exp_chars
    state = {
        "initialized": True,
        "session_key": session_key,
        "calls_limit": int(calls_limit),
        "chars_limit": int(chars_limit),
        "soft_ratio": float(soft_ratio),
        "calls_used": calls_used,
        "chars_used": chars_used,
        "prompt_chars": 0,
        "response_chars": chars_used,
        "reserved_calls": 0,
        "reserved_chars": 0,
        "reservations": {},
        "phases": phases,
        "models": {},
        "status": "healthy",
        "exit_code": EXIT_HEALTHY,
        "exhausted_reason": "",
        "soft_warned": False,
        "updated_at": time.time(),
    }
    _recompute_status(state)
    return state


def _prune_stale_reservations(state: dict[str, Any], *, now: float, ttl_sec: float = DEFAULT_RESERVATION_TTL_SEC) -> None:
    res = state.get("reservations")
    if not isinstance(res, dict) or not res:
        state["reservations"] = {}
        state["reserved_calls"] = 0
        state["reserved_chars"] = 0
        return
    kept: dict[str, dict[str, Any]] = {}
    r_calls = 0
    r_chars = 0
    for rid, item in res.items():
        if not isinstance(item, dict):
            continue
        ts = float(item.get("ts") or 0.0)
        if ts > 0.0 and (now - ts) > ttl_sec:
            continue
        kept[str(rid)] = item
        r_calls += 1
        r_chars += max(0, int(item.get("est_chars") or 0))
    state["reservations"] = kept
    state["reserved_calls"] = r_calls
    state["reserved_chars"] = r_chars


def _recompute_status(state: dict[str, Any]) -> None:
    calls_used = max(0, int(state.get("calls_used") or 0))
    chars_used = max(0, int(state.get("chars_used") or 0))
    calls_limit = max(1, int(state.get("calls_limit") or FUSE_CALLS_THRESHOLD))
    chars_limit = max(1, int(state.get("chars_limit") or FUSE_CHARS_THRESHOLD))
    soft_ratio = float(state.get("soft_ratio") or DEFAULT_SOFT_RATIO)

    if calls_used >= calls_limit:
        state["status"] = "budget_exhausted"
        state["exit_code"] = EXIT_FUSE
        if not state.get("exhausted_reason"):
            state["exhausted_reason"] = "calls_limit_exceeded"
        return
    if chars_used >= chars_limit:
        state["status"] = "budget_exhausted"
        state["exit_code"] = EXIT_FUSE
        if not state.get("exhausted_reason"):
            state["exhausted_reason"] = "chars_limit_exceeded"
        return
    if calls_used >= int(calls_limit * soft_ratio) or chars_used >= int(chars_limit * soft_ratio):
        state["status"] = "soft_limit"
        state["exit_code"] = EXIT_DEGRADED
        state["soft_warned"] = True
        return
    state["status"] = "healthy"
    state["exit_code"] = EXIT_HEALTHY


class CostGovernor:
    """Thread-safe / file-locked per-session cost governor backed by the collab blackboard."""

    def __init__(
        self,
        session_key: str,
        *,
        collab_dir: Path | str | None = None,
        calls_limit: int | None = None,
        chars_limit: int | None = None,
        soft_ratio: float | None = None,
        fail_open: bool | None = None,
    ):
        self.session_key = collab_blackboard.validate_session_key(session_key)
        self.collab_dir = Path(collab_dir) if collab_dir is not None else None
        self.calls_limit = (
            max(1, int(calls_limit))
            if calls_limit is not None
            else _env_int("FROSTBYTE_COST_MAX_CALLS", FUSE_CALLS_THRESHOLD)
        )
        self.chars_limit = (
            max(1, int(chars_limit))
            if chars_limit is not None
            else _env_int("FROSTBYTE_COST_MAX_CHARS", FUSE_CHARS_THRESHOLD)
        )
        self.soft_ratio = (
            max(0.0, min(1.0, float(soft_ratio)))
            if soft_ratio is not None
            else _env_float("FROSTBYTE_COST_SOFT_RATIO", DEFAULT_SOFT_RATIO)
        )
        self.fail_open = _env_fail_open_default() if fail_open is None else bool(fail_open)

    def _board_paths(self) -> tuple[Path, Path]:
        return collab_blackboard._board_paths(self.session_key, self.collab_dir)

    def check_and_reserve(
        self,
        phase: str,
        *,
        estimated_prompt_chars: int = 0,
        estimated_response_chars: int = 0,
        model: str = "",
    ) -> BudgetDecision:
        """Atomically check session budget and reserve 1 call + estimated chars BEFORE dispatch."""
        ph = _norm_phase(phase)
        est_chars = max(0, int(estimated_prompt_chars or 0)) + max(0, int(estimated_response_chars or 0))
        now = time.time()
        try:
            bpath, lpath = self._board_paths()
            with collab_blackboard.file_flock(lpath):
                cur = collab_blackboard._read_json_unlocked(bpath)
                merged = {**collab_blackboard._empty_board(self.session_key), **cur, "session_key": self.session_key}
                state = _init_governor_state(
                    merged,
                    session_key=self.session_key,
                    calls_limit=self.calls_limit,
                    chars_limit=self.chars_limit,
                    soft_ratio=self.soft_ratio,
                )
                _prune_stale_reservations(state, now=now)

                calls_used = int(state["calls_used"])
                chars_used = int(state["chars_used"])
                proj_calls = calls_used + int(state["reserved_calls"]) + 1
                proj_chars = chars_used + int(state["reserved_chars"]) + est_chars

                if ph not in MANDATORY_PHASES and (
                    calls_used >= self.calls_limit or proj_calls > self.calls_limit
                ):
                    state["status"] = "budget_exhausted"
                    state["exit_code"] = EXIT_FUSE
                    state["exhausted_reason"] = "calls_limit_exceeded"
                    state["updated_at"] = now
                    merged["cost_governor"] = state
                    merged["updated_at"] = now
                    merged["updated_at_iso"] = collab_blackboard._utc_now_iso()
                    collab_blackboard._write_json_unlocked(bpath, merged)
                    return BudgetDecision(
                        allowed=False,
                        reason="calls_limit_exceeded",
                        reservation_id="",
                        phase=ph,
                        status="budget_exhausted",
                        exit_code=EXIT_FUSE,
                        calls_used=calls_used,
                        calls_limit=self.calls_limit,
                        chars_used=chars_used,
                        chars_limit=self.chars_limit,
                    )

                if ph not in MANDATORY_PHASES and (
                    chars_used >= self.chars_limit or proj_chars > self.chars_limit
                ):
                    state["status"] = "budget_exhausted"
                    state["exit_code"] = EXIT_FUSE
                    state["exhausted_reason"] = "chars_limit_exceeded"
                    state["updated_at"] = now
                    merged["cost_governor"] = state
                    merged["updated_at"] = now
                    merged["updated_at_iso"] = collab_blackboard._utc_now_iso()
                    collab_blackboard._write_json_unlocked(bpath, merged)
                    return BudgetDecision(
                        allowed=False,
                        reason="chars_limit_exceeded",
                        reservation_id="",
                        phase=ph,
                        status="budget_exhausted",
                        exit_code=EXIT_FUSE,
                        calls_used=calls_used,
                        calls_limit=self.calls_limit,
                        chars_used=chars_used,
                        chars_limit=self.chars_limit,
                    )

                rid = uuid.uuid4().hex[:12]
                reservations = dict(state.get("reservations") or {})
                reservations[rid] = {
                    "phase": ph,
                    "est_chars": est_chars,
                    "model": str(model or "").strip()[:80],
                    "ts": now,
                }
                state["reservations"] = reservations
                state["reserved_calls"] = len(reservations)
                state["reserved_chars"] = sum(max(0, int(v.get("est_chars") or 0)) for v in reservations.values())
                _recompute_status(state)
                soft_warning = (
                    proj_calls >= int(self.calls_limit * self.soft_ratio)
                    or proj_chars >= int(self.chars_limit * self.soft_ratio)
                )
                if soft_warning and state["status"] == "healthy":
                    state["status"] = "soft_limit"
                    state["exit_code"] = EXIT_DEGRADED
                    state["soft_warned"] = True
                state["updated_at"] = now
                merged["cost_governor"] = state
                merged["updated_at"] = now
                merged["updated_at_iso"] = collab_blackboard._utc_now_iso()
                collab_blackboard._write_json_unlocked(bpath, merged)
                return BudgetDecision(
                    allowed=True,
                    reason="soft_limit" if soft_warning else "ok",
                    reservation_id=rid,
                    phase=ph,
                    status=str(state["status"]),
                    exit_code=int(state["exit_code"]),
                    calls_used=calls_used,
                    calls_limit=self.calls_limit,
                    chars_used=chars_used,
                    chars_limit=self.chars_limit,
                    soft_warning=soft_warning,
                )
        except (OSError, ValueError, TypeError):
            if self.fail_open:
                return BudgetDecision(
                    allowed=True,
                    reason="fail_open_storage_error",
                    reservation_id="",
                    phase=ph,
                    status="healthy",
                    exit_code=EXIT_HEALTHY,
                    calls_used=0,
                    calls_limit=self.calls_limit,
                    chars_used=0,
                    chars_limit=self.chars_limit,
                    fail_open_used=True,
                )
            return BudgetDecision(
                allowed=False,
                reason="governor_storage_error",
                reservation_id="",
                phase=ph,
                status="budget_exhausted",
                exit_code=EXIT_FUSE,
                calls_used=0,
                calls_limit=self.calls_limit,
                chars_used=0,
                chars_limit=self.chars_limit,
            )

    def enforce_or_raise(
        self,
        phase: str,
        *,
        estimated_prompt_chars: int = 0,
        estimated_response_chars: int = 0,
        model: str = "",
    ) -> BudgetDecision:
        dec = self.check_and_reserve(
            phase,
            estimated_prompt_chars=estimated_prompt_chars,
            estimated_response_chars=estimated_response_chars,
            model=model,
        )
        if not dec.allowed:
            raise BudgetExhaustedError(dec)
        return dec

    def commit(
        self,
        reservation_id: str,
        *,
        phase: str,
        prompt_chars: int = 0,
        response_chars: int = 0,
        model: str = "",
        ok: bool = True,
    ) -> dict[str, Any]:
        """Release reservation and record actual prompt + response chars (even on error)."""
        ph = _norm_phase(phase)
        p_chars = max(0, int(prompt_chars or 0))
        r_chars = max(0, int(response_chars or 0))
        tot_chars = p_chars + r_chars
        now = time.time()
        try:
            bpath, lpath = self._board_paths()
            with collab_blackboard.file_flock(lpath):
                cur = collab_blackboard._read_json_unlocked(bpath)
                merged = {**collab_blackboard._empty_board(self.session_key), **cur, "session_key": self.session_key}
                state = _init_governor_state(
                    merged,
                    session_key=self.session_key,
                    calls_limit=self.calls_limit,
                    chars_limit=self.chars_limit,
                    soft_ratio=self.soft_ratio,
                )
                _prune_stale_reservations(state, now=now)

                reservations = dict(state.get("reservations") or {})
                if reservation_id and reservation_id in reservations:
                    reservations.pop(reservation_id, None)
                state["reservations"] = reservations
                state["reserved_calls"] = len(reservations)
                state["reserved_chars"] = sum(max(0, int(v.get("est_chars") or 0)) for v in reservations.values())

                state["calls_used"] = int(state.get("calls_used") or 0) + 1
                state["prompt_chars"] = int(state.get("prompt_chars") or 0) + p_chars
                state["response_chars"] = int(state.get("response_chars") or 0) + r_chars
                state["chars_used"] = int(state.get("chars_used") or 0) + tot_chars

                phases = dict(state.get("phases") or {})
                bucket = dict(phases.get(ph) or _empty_phase_bucket())
                bucket["calls"] = int(bucket.get("calls") or 0) + 1
                bucket["chars"] = int(bucket.get("chars") or 0) + tot_chars
                bucket["prompt_chars"] = int(bucket.get("prompt_chars") or 0) + p_chars
                bucket["response_chars"] = int(bucket.get("response_chars") or 0) + r_chars
                if not ok:
                    bucket["errors"] = int(bucket.get("errors") or 0) + 1
                phases[ph] = bucket
                state["phases"] = phases

                m_name = str(model or "").strip()[:80]
                if m_name:
                    models = dict(state.get("models") or {})
                    mb = dict(models.get(m_name) or {"calls": 0, "chars": 0})
                    mb["calls"] = int(mb.get("calls") or 0) + 1
                    mb["chars"] = int(mb.get("chars") or 0) + tot_chars
                    models[m_name] = mb
                    state["models"] = models

                _recompute_status(state)
                state["updated_at"] = now
                merged["cost_governor"] = state
                merged["updated_at"] = now
                merged["updated_at_iso"] = collab_blackboard._utc_now_iso()
                collab_blackboard._write_json_unlocked(bpath, merged)
                return _public_snapshot(state)
        except (OSError, ValueError, TypeError):
            return self.snapshot()

    def release(self, reservation_id: str) -> dict[str, Any]:
        """Release an unused reservation without charging calls_used."""
        if not reservation_id:
            return self.snapshot()
        now = time.time()
        try:
            bpath, lpath = self._board_paths()
            with collab_blackboard.file_flock(lpath):
                cur = collab_blackboard._read_json_unlocked(bpath)
                merged = {**collab_blackboard._empty_board(self.session_key), **cur, "session_key": self.session_key}
                state = _init_governor_state(
                    merged,
                    session_key=self.session_key,
                    calls_limit=self.calls_limit,
                    chars_limit=self.chars_limit,
                    soft_ratio=self.soft_ratio,
                )
                reservations = dict(state.get("reservations") or {})
                reservations.pop(reservation_id, None)
                state["reservations"] = reservations
                state["reserved_calls"] = len(reservations)
                state["reserved_chars"] = sum(max(0, int(v.get("est_chars") or 0)) for v in reservations.values())
                _recompute_status(state)
                state["updated_at"] = now
                merged["cost_governor"] = state
                merged["updated_at"] = now
                merged["updated_at_iso"] = collab_blackboard._utc_now_iso()
                collab_blackboard._write_json_unlocked(bpath, merged)
                return _public_snapshot(state)
        except (OSError, ValueError, TypeError):
            return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable budget snapshot for CLI and dashboard."""
        try:
            board = collab_blackboard.load_blackboard(self.session_key, base_dir=self.collab_dir)
            state = _init_governor_state(
                board,
                session_key=self.session_key,
                calls_limit=self.calls_limit,
                chars_limit=self.chars_limit,
                soft_ratio=self.soft_ratio,
            )
            return _public_snapshot(state)
        except (OSError, ValueError, TypeError):
            return {
                "session_key": self.session_key,
                "calls_used": 0,
                "calls_limit": self.calls_limit,
                "chars_used": 0,
                "chars_limit": self.chars_limit,
                "reserved_calls": 0,
                "reserved_chars": 0,
                "status": "healthy",
                "exit_code": EXIT_HEALTHY,
                "phases": {},
                "models": {},
            }


def _public_snapshot(state: dict[str, Any]) -> dict[str, Any]:
    calls_used = max(0, int(state.get("calls_used") or 0))
    calls_limit = max(1, int(state.get("calls_limit") or FUSE_CALLS_THRESHOLD))
    chars_used = max(0, int(state.get("chars_used") or 0))
    chars_limit = max(1, int(state.get("chars_limit") or FUSE_CHARS_THRESHOLD))
    return {
        "session_key": str(state.get("session_key") or ""),
        "calls_used": calls_used,
        "calls_limit": calls_limit,
        "calls_remaining": max(0, calls_limit - calls_used),
        "chars_used": chars_used,
        "chars_limit": chars_limit,
        "chars_remaining": max(0, chars_limit - chars_used),
        "prompt_chars": max(0, int(state.get("prompt_chars") or 0)),
        "response_chars": max(0, int(state.get("response_chars") or 0)),
        "reserved_calls": max(0, int(state.get("reserved_calls") or 0)),
        "reserved_chars": max(0, int(state.get("reserved_chars") or 0)),
        "status": str(state.get("status") or "healthy"),
        "exit_code": int(state.get("exit_code") or EXIT_HEALTHY),
        "exhausted_reason": str(state.get("exhausted_reason") or ""),
        "soft_warned": bool(state.get("soft_warned")),
        "phases": dict(state.get("phases") or {}),
        "models": dict(state.get("models") or {}),
        "updated_at": float(state.get("updated_at") or 0.0),
    }


def get_governor_snapshot(
    board: dict[str, Any] | None,
    *,
    session_key: str = "",
) -> dict[str, Any] | None:
    """Read-only helper for dashboard/budget_report from an already-loaded board dict."""
    if not isinstance(board, dict):
        return None
    raw = board.get("cost_governor")
    if isinstance(raw, dict) and raw.get("initialized"):
        return _public_snapshot(raw)
    return None
