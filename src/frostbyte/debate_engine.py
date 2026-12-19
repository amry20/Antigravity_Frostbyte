"""Deterministic multi-round debate engine for FrostByte Thinking Engineers.

FrostByte (this module) owns the state machine, scheduling, reducer hand-off, and
termination fuses. Providers are one-shot; Main IDE turns are requested via the
hook/CLI (`debate_status=waiting_main`), never executed here.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import collab_blackboard


@dataclass
class DebateConfig:
    timeout_sec: float = 900.0
    budget_chars: int = 400000
    budget_calls: int = 40
    no_progress_window: int = 5
    max_steps: int = 12
    provider_failure_fuse: int = 3
    step_lease_ttl_sec: float = 240.0
    context_max_hops: int = 3
    context_max_chars: int = 24000
    context_max_slices: int = 6
    main_grace_sec: float = 240.0


def debate_config_from_env() -> DebateConfig:
    def _f(name: str, default: float) -> float:
        try:
            return float(os.environ.get(name) or default)
        except (TypeError, ValueError):
            return default

    def _i(name: str, default: int) -> int:
        try:
            return int(os.environ.get(name) or default)
        except (TypeError, ValueError):
            return default

    qm = collab_blackboard.quality_mode()
    return DebateConfig(
        timeout_sec=_f("FROSTBYTE_DEBATE_TIMEOUT_SEC", 1800.0 if qm else 900.0),
        budget_chars=_i("FROSTBYTE_DEBATE_BUDGET_CHARS", 600000 if qm else 400000),
        budget_calls=_i("FROSTBYTE_DEBATE_BUDGET_CALLS", 60 if qm else 40),
        no_progress_window=_i("FROSTBYTE_DEBATE_NO_PROGRESS_WINDOW", 5),
        step_lease_ttl_sec=_f("FROSTBYTE_DEBATE_STEP_LEASE_TTL", 240.0),
        # Quality Mode: an 8-hop / 96k-char / 16-slice evidence pack instead of the
        # lean 24k / 6 / 3, so the debaters can actually reach root cause.
        context_max_hops=_i("FROSTBYTE_DEBATE_CONTEXT_MAX_HOPS", 8 if qm else 3),
        context_max_chars=_i("FROSTBYTE_DEBATE_CONTEXT_MAX_CHARS", 96000 if qm else 24000),
        context_max_slices=_i("FROSTBYTE_DEBATE_CONTEXT_MAX_SLICES", 16 if qm else 6),
        main_grace_sec=_f("FROSTBYTE_DEBATE_MAIN_GRACE_SEC", 240.0),
    )


def debate_enabled() -> bool:
    return (os.environ.get("FROSTBYTE_DEBATE_ENABLED", "1").strip().lower() in {"1", "true", "yes", "on"})


def init_debate_budget(board: dict[str, Any], config: DebateConfig, *, now: float | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    budget = dict(board.get("debate_budget") or {})
    if not budget.get("started_at"):
        budget["started_at"] = now
    if not budget.get("deadline_at"):
        budget["deadline_at"] = now + max(1.0, float(config.timeout_sec))
    budget["timeout_sec"] = float(config.timeout_sec)
    budget.setdefault("chars_used", 0)
    budget.setdefault("provider_calls", 0)
    budget.setdefault("tokens_est", 0)
    # Dynamic budget ceilings (not a fixed wall). The configured calls/chars caps
    # become the STARTING effective ceiling; every turn of genuine progress raises
    # them (see record_debate_turn) so a productive debate is never frozen by a
    # static number. A stalled/looping debate stops growing and still hits the
    # no_progress / deadline / repetition fuses. Steps = one extra budget unit per
    # progress turn.
    _bc = max(1, int(getattr(config, "budget_calls", 0) or 0))
    _bch = max(1, int(getattr(config, "budget_chars", 0) or 0))
    budget.setdefault("calls_step", _bc)
    budget.setdefault("chars_step", _bch)
    if not budget.get("effective_calls_limit"):
        budget["effective_calls_limit"] = max(_bc, int(budget.get("provider_calls") or 0))
    if not budget.get("effective_chars_limit"):
        budget["effective_chars_limit"] = max(_bch, int(budget.get("chars_used") or 0))
    return budget


def _open_blockers(board: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        o
        for o in (board.get("plan_open_objections") or [])
        if isinstance(o, dict)
        and str(o.get("severity") or "") in ("blocker", "major")
        and str(o.get("status") or "open") not in collab_blackboard.DEBATE_CLOSED_OBJECTION_STATUSES
    ]


def _relay_degraded(log: list[Any]) -> bool:
    """True when the remote Reviewer cannot carry the debate: >=2 consecutive
    provider-error/lock failures, OR >=4 reviewer turns that never produced a
    propose/revise (hop-thrashing on an aging chat while the plan hangs)."""
    streak = 0
    relay_turns = 0
    relay_proposed = False
    for item in log:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or item.get("actor") or "").strip().lower()
        if role not in ("reviewer", "web_relay"):
            continue
        relay_turns += 1
        stance = str(item.get("stance") or "").strip().lower()
        note = str(item.get("note") or "")
        if stance in ("propose", "revise"):
            relay_proposed = True
    if relay_turns >= 4 and not relay_proposed:
        return True
    for item in reversed(log):
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or item.get("actor") or "").strip().lower()
        if role not in ("reviewer", "web_relay"):
            continue
        stance = str(item.get("stance") or "").strip().lower()
        note = str(item.get("note") or "")
        if stance == "abstain" and (
            note.startswith("provider_error") or note.startswith("relay_lock_busy")
        ):
            streak += 1
        else:
            break
    return streak >= 2


def _actor_is_exhausted(
    board: dict[str, Any],
    actor: str,
    *,
    available_actors: set[str] | None = None,
) -> bool:
    """True when *actor* has no usable turns left (unavailable or error-streaked)."""
    a = str(actor or "").strip().lower()
    if not a:
        return True
    if available_actors is not None and a not in available_actors:
        return True
    if a == "web_relay":
        log = list(board.get("plan_debate_log") or [])
        return (
            str(board.get("debate_preflight") or "") == "failed"
            or bool(board.get("debate_relay_degraded"))
            or _relay_degraded(log)
            or collab_blackboard._actor_provider_error_streak(board, "reviewer") >= 2
        )
    if a == "helper":
        return collab_blackboard._actor_provider_error_streak(board, "helper") >= 2
    return False


def select_next_actor(
    board: dict[str, Any],
    *,
    available_actors: set[str] | None = None,
) -> str:
    """Pick the next actor; degrade to local actors while the relay is failing."""
    choice = _select_next_actor_raw(board, available_actors=available_actors)
    if (
        choice == "web_relay"
        and collab_blackboard.plan_author(board) == "main"
        and int(board.get("debate_challenge_rounds") or 0) >= collab_blackboard.max_challenge_rounds()
    ):
        # Bounded challenger: its window/budget is spent; the executor proceeds
        # with the dissent recorded instead of looping remote rounds forever.
        return "main"
    if choice == "web_relay":
        helper_avail = available_actors is None or ("helper" in available_actors)
        log = list(board.get("plan_debate_log") or [])
        degraded = str(board.get("debate_preflight") or "") == "failed" or _relay_degraded(log)
        if helper_avail and degraded and not _actor_is_exhausted(board, "helper", available_actors=available_actors):
            # u21 fix: hand the floor to Helper ONCE (to author the plan); after
            # Helper has spoken, a degraded relay's turns go to Main instead of
            # ping-ponging the same actor in a loop. If Main has already accepted,
            # route back to Helper for any remaining local action (challenge/revise/signoff).
            helper_spoke = any(
                isinstance(x, dict)
                and str(x.get("role") or x.get("actor") or "").strip().lower() == "helper"
                and str(x.get("stance") or "") in ("propose", "revise", "accept")
                for x in log
            )
            stances = board.get("debate_actor_stance") if isinstance(board.get("debate_actor_stance"), dict) else {}
            main_done = (
                str(board.get("executor_plan_vote") or "").strip().lower() == "agree"
                or str(stances.get("main") or "").strip().lower() == "accept"
            )
            if helper_spoke and not main_done:
                return "main"
            return "helper"
        if degraded:
            return "main"
    if choice == "helper" and _actor_is_exhausted(board, "helper", available_actors=available_actors):
        if not _actor_is_exhausted(board, "web_relay", available_actors=available_actors):
            return "web_relay"
        return "main"
    return choice


def _select_next_actor_raw(
    board: dict[str, Any],
    *,
    available_actors: set[str] | None = None,
) -> str:
    """Pick the next actor that has the floor given current board state."""
    log = board.get("plan_debate_log") or []
    plan_cons = str(board.get("plan_consensus") or "none")
    stances = board.get("debate_actor_stance") if isinstance(board.get("debate_actor_stance"), dict) else {}
    helper_avail = available_actors is None or ("helper" in available_actors)
    # Quality Mode: one independent relay read BEFORE the executor's plan exists,
    # so the first proposal is not the anchor for everyone else. Runs once.
    if (
        collab_blackboard.quality_mode()
        and collab_blackboard.plan_author(board) != "main"
        and not board.get("blind_analysis")
        and not any(
            isinstance(item, dict)
            and str(item.get("role") or item.get("actor") or "").strip().lower() in ("reviewer", "web_relay")
            and str(item.get("stance") or "").strip().lower() in ("verify", "abstain")
            for item in log
        )
    ):
        return "web_relay"
    # No plan of record → the Main IDE proposes. It is the only actor with live
    # workspace truth; remote/helper actors may only challenge what it authored.
    if not log and plan_cons in ("none", ""):
        return "main"
    # No propose/revise ever recorded and no real plan_hash → still waiting for
    # the proposer. Never let helper/main spin on verification without a plan
    # (e.g. when earlier proposer turns were rejected by validation). Skipped for
    # legacy logs without stances and when all votes already agree (quality-gate
    # routing owns that state).
    has_proposal = any(
        isinstance(item, dict) and str(item.get("stance") or "").strip().lower() in ("propose", "revise")
        for item in log
    )
    has_debate_entries = any(isinstance(item, dict) and str(item.get("stance") or "").strip() for item in log)
    votes_agree_now = all(
        str(board.get(f"{r}_plan_vote") or "").strip().lower() == "agree"
        for r in ("helper", "reviewer", "executor")
    )
    if (
        has_debate_entries
        and not has_proposal
        and not votes_agree_now
        and str(board.get("plan_hash") or "").strip() in ("", "n/a")
    ):
        return "main"
    # Open blocker/major objections -> route to the actor that needs to respond/revise.
    open_blockers = _open_blockers(board)
    if open_blockers:
        # Capability-aware routing: the remote Reviewer cannot read local files,
        # so blockers demanding local verification get stuck in 'partially_resolved'
        # revise loops. After 2 stalled attempts hand the floor to Helper (native
        # repo access); if Helper also stalls, Main arbitrates (resolve locally or
        # explicitly accept the risk).
        open_ids = {str(o.get("id") or "") for o in open_blockers}

        def _stalled_partials(role: str) -> int:
            n = 0
            for item in log:
                if not isinstance(item, dict) or str(item.get("role") or "").strip().lower() != role:
                    continue
                for resp in item.get("responses") or []:
                    if (
                        isinstance(resp, dict)
                        and str(resp.get("objection_id") or "") in open_ids
                        and str(resp.get("disposition") or "").strip().lower() == "partially_resolved"
                    ):
                        n += 1
                        break
            return n

        if _stalled_partials("reviewer") >= 2:
            if helper_avail and _stalled_partials("helper") < 2:
                return "helper"
            return "main"
        # Targeted objection: the author explicitly aimed it at one actor - that
        # actor answers directly instead of the generic raised_by routing.
        tgt = str(open_blockers[-1].get("target_actor") or "").strip().lower()
        if tgt in ("helper", "web_relay", "main"):
            if tgt == "helper" and not helper_avail:
                pass
            else:
                return tgt
        raised_by = str(open_blockers[-1].get("raised_by") or "").strip().lower()
        if raised_by == "web_relay":
            if helper_avail and str(board.get("helper_plan_vote") or "pending").strip().lower() != "agree":
                return "helper"
            return "main"
        return "web_relay"
    # Fast-track re-poll: all blocker/major objections resolved and every vote
    # already agrees - give the floor to the actor that has not updated its own
    # stance/confidence yet (e.g. still `counter` or confidence < threshold) so
    # consensus is not held by one actor's stale state. This preempts stale
    # re-vote / challenger scheduling on a settled board.
    if votes_agree_now:
        confs = board.get("debate_actor_confidence") if isinstance(board.get("debate_actor_confidence"), dict) else {}
        min_conf = collab_blackboard._debate_thresholds()[0]

        def _conf(a: str) -> float:
            try:
                return float(confs.get(a))
            except (TypeError, ValueError):
                return 0.0

        weak = [a for a in ("web_relay", "helper", "main") if str(stances.get(a) or "").strip().lower() not in ("accept", "propose", "revise") or _conf(a) < min_conf]
        if weak:
            if "helper" in weak and not helper_avail:
                weak = [a for a in weak if a != "helper"]
            if weak:
                return min(weak, key=_conf)
    # Unfulfilled need_context from the remote Reviewer (read budget exhausted
    # or unresolvable path): local verification belongs to Helper, not another
    # remote round.
    last_entry = log[-1] if log else None
    if (
        isinstance(last_entry, dict)
        and str(last_entry.get("actor") or last_entry.get("role") or "").strip().lower() in ("web_relay", "reviewer")
        and str(last_entry.get("stance") or "").strip().lower() == "need_context"
    ):
        return "helper" if helper_avail else "main"
    # All objections resolved but the reviewer vote is still a stale `object`
    # (e.g. the executor requested a re-vote): give Web Relay the floor to
    # re-vote instead of bouncing back to Main, which stalls the revision round.
    if str(board.get("reviewer_plan_vote") or "").strip().lower() == "object":
        return "web_relay"
    # One independent CHALLENGER turn after each Web Relay proposal/revision,
    # before helper fact-check or Main sign-off (design §5.1 step 2). Web Relay
    # first red-teams its OWN proposal (adds objections/what_if_risks), then
    # accepts; helper/main engage afterward. This self-challenger step is intended.
    last_entry = log[-1] if log else None
    if isinstance(last_entry, dict) and str(last_entry.get("actor") or last_entry.get("role") or "").strip().lower() in ("web_relay", "reviewer"):
        last_stance = str(last_entry.get("stance") or "").strip().lower()
        if last_stance == "propose" or (
            last_stance == "revise" and int(board.get("debate_objections_raised") or 0) < 1
        ):
            return "web_relay"
    # If a non-web_relay actor proposed/revised last, give web_relay a CHALLENGER turn before helper/main.
    last_proposer = ""
    for item in reversed(log):
        if isinstance(item, dict) and str(item.get("stance") or "") in ("propose", "revise"):
            last_proposer = str(item.get("actor") or item.get("role") or "").strip().lower()
            if last_proposer == "reviewer":
                last_proposer = "web_relay"
            break
    if (
        last_proposer
        and last_proposer != "web_relay"
        and str(stances.get("web_relay") or "").strip().lower() not in ("accept", "counter", "reject")
    ):
        return "web_relay"
    # Helper fact-check BEFORE Main sign-off when helper is available.
    # Quality Mode: helper is retrieval-only, so it never gets the floor just to sign.
    if (
        not collab_blackboard.quality_mode()
        and helper_avail
        and str(board.get("helper_plan_vote") or "pending").strip().lower() != "agree"
    ):
        return "helper"
    # Confidence & Evidence-Grounding Gate: votes may agree while confidence or
    # grounding is still below threshold. Route a targeted extra turn to the
    # weakest actor instead of converging prematurely.
    votes_agree = all(
        str(board.get(f"{r}_plan_vote") or "").strip().lower() == "agree"
        for r in ("helper", "reviewer", "executor")
    )
    if votes_agree:
        gate = collab_blackboard.compute_debate_quality_gate(board)
        if gate == "ungrounded_evidence":
            if helper_avail and not _actor_is_exhausted(board, "helper", available_actors=available_actors):
                return "helper"
            if not _actor_is_exhausted(board, "web_relay", available_actors=available_actors):
                return "web_relay"
            return "main"
        if gate == "unverified_claims":
            unv = board.get("debate_unverified_claims") if isinstance(board.get("debate_unverified_claims"), dict) else {}
            ws_raw = str(board.get("workspace_cwd") or "").strip()
            workspace = Path(ws_raw) if ws_raw and Path(ws_raw).is_dir() else None
            shared_files = {
                str(sl.get("ref") or "").replace("\\", "/").strip("/").split(":")[0].strip()
                for sl in (board.get("debate_shared_slices") or [])
                if isinstance(sl, dict)
                and str(sl.get("ref") or "").strip()
                and "outline only" not in str(sl.get("content") or "").lower()
            }
            for a in ("web_relay", "helper", "main"):
                if a == "helper" and not helper_avail:
                    continue
                if _actor_is_exhausted(board, a, available_actors=available_actors):
                    continue
                claims = unv.get(a)
                if isinstance(claims, list) and any(
                    str(c).strip() and collab_blackboard.debate_claim_blocks_gate(c, workspace, shared_files)
                    for c in claims
                ):
                    return a
        if gate == "low_confidence":
            confs = board.get("debate_actor_confidence") if isinstance(board.get("debate_actor_confidence"), dict) else {}

            def _conf(a: str) -> float:
                try:
                    return float(confs.get(a))
                except (TypeError, ValueError):
                    return 0.0

            cands = [
                a for a in ("web_relay", "helper", "main")
                if not _actor_is_exhausted(board, a, available_actors=available_actors)
            ] or ["main"]
            return min(cands, key=_conf)
        # Contract sign-off gap: votes agree but an actor has NOT confirmed every
        # pinned contract item -> convergence holds on contract_unconfirmed. Route to
        # the unsigned actor so it accepts with contract_confirmed. Fixes the deadlock
        # where the debate waited on the wrong actor (waiting_for=main) while HELPER
        # never signed off, so Main hit the write-lock and asked the user to open it.
        contract_names = [
            str(c.get("name") or "").strip()
            for c in (board.get("debate_agreed_contract") or [])
            if isinstance(c, dict) and str(c.get("name") or "").strip()
        ]
        if contract_names:
            quorum_pre = collab_blackboard._degraded_quorum_check(board)
            waived = {str(quorum_pre.get("actor") or "")} if quorum_pre else set()
            signoffs = board.get("debate_contract_signoffs") if isinstance(board.get("debate_contract_signoffs"), dict) else {}
            for a in ("helper", "web_relay", "main"):
                if a in waived:
                    continue
                if a == "helper" and not helper_avail:
                    continue
                if _actor_is_exhausted(board, a, available_actors=available_actors):
                    continue
                confirmed = {str(x).strip() for x in (signoffs.get(a) or [])}
                if any(cn not in confirmed for cn in contract_names):
                    return a
    # Adversarial-depth routing (production): everyone agreed but nobody ever
    # objected -> rubber stamp. Convergence gate holds on no_challenge; send the
    # floor back to a challenger to raise at least one grounded objection first.
    if (
        votes_agree
        and collab_blackboard._require_challenge()
        and int(board.get("debate_objections_raised") or 0) < 1
    ):
        return "web_relay"
    # Evolution routing (production): objections raised but the plan was never REVISED
    # -> convergence holds on no_evolution. Send the floor back to the last PROPOSER to
    # fold the critique into a revised plan, so the debate actually develops ideas.
    if (
        votes_agree
        and collab_blackboard._require_evolution()
        and int(board.get("debate_objections_raised") or 0) >= 1
        and int(board.get("debate_revise_count") or 0) < 1
    ):
        _last_prop = ""
        for item in reversed(board.get("plan_debate_log") or []):
            if isinstance(item, dict) and str(item.get("stance") or "") in ("propose", "revise"):
                _last_prop = str(item.get("actor") or item.get("role") or "").strip().lower()
                if _last_prop == "reviewer":
                    _last_prop = "web_relay"
                break
        if _last_prop in ("web_relay", "helper", "main"):
            if _last_prop == "helper" and not helper_avail:
                return "web_relay"
            return _last_prop
        return "web_relay"
    # Plan present, no objections, main hasn't accepted -> Main gets the floor.
    if str(stances.get("main") or "").strip().lower() != "accept":
        return "main"
    # Main already accepted, but another actor still owes a vote -> never park on Main.
    if helper_avail and not _actor_is_exhausted(board, "helper", available_actors=available_actors):
        if str(board.get("helper_plan_vote") or "pending").strip().lower() != "agree":
            return "helper"
    if not _actor_is_exhausted(board, "web_relay", available_actors=available_actors):
        if str(board.get("reviewer_plan_vote") or "pending").strip().lower() != "agree":
            return "web_relay"
    return "main"


def _phase_move_hint(board: dict[str, Any]) -> str:
    """Debate Protocol v2: explicit move guidance derived from board state.
    The arbiter stays deterministic; this only tells the actor which MOVE of
    the conversation this turn is, and how short it must be."""
    log = [x for x in (board.get("plan_debate_log") or []) if isinstance(x, dict)]
    has_plan = any(str(x.get("stance") or "") in ("propose", "revise") for x in log)
    open_obs = [
        o
        for o in (board.get("plan_open_objections") or [])
        if isinstance(o, dict)
        and str(o.get("status") or "open") not in collab_blackboard.DEBATE_CLOSED_OBJECTION_STATUSES
    ]
    if not has_plan:
        return (
            "PHASE=SKETCH: sketch the core idea naturally (keep summary concise, <=3 initial proposed_changes, "
            "contract entries only for settled decisions) and sprout 2-3 optional root-anchored `branches[]` "
            "(id, parent_id='root', angle, idea, status='open') exploring adjacent angles beyond the immediate prompt "
            "(e.g., UX/workflow, failure recovery, observability, or unexpected leverage), plus 5 real failure modes/"
            "what_if_risks tied to the actual code paths. Do NOT write the full artifact yet."
        )
    if open_obs:
        ids = ", ".join(str(o.get("id") or "") for o in open_obs[:4])
        return (
            f"PHASE=QA: open objections [{ids}]. Talk like peers at a whiteboard ('Yes, and...' / 'What if we branch from X?'): "
            "address AT MOST ONE open thread this turn with concrete evidence, build on or prune open `branches[]`, or raise a sharper "
            "follow-up if something still feels off."
        )
    if collab_blackboard._require_challenge() and int(board.get("debate_objections_raised") or 0) < 1:
        # Round 12: surface WHY blind and plan diverge (if they do) so the
        # adversary attacks the actual gap, not a generic checklist. The
        # production challenge stays mandatory; the trigger only focuses it.
        _blind = board.get("blind_analysis") if isinstance(
            board.get("blind_analysis"), dict) else {}
        _blind_text = " ".join(
            str(_blind.get(k) or "") for k in ("summary", "analysis")).strip()
        _plan_text = ""
        for _item in reversed(log):
            if str(_item.get("stance") or "") in ("propose", "revise"):
                _plan_text = str(_item.get("note") or _item.get("summary") or "")
                break
        _focus = ""
        if _blind_text and _plan_text:
            _trig = blind_plan_disagreement(_blind_text, _plan_text)
            if _trig["triggered"]:
                _focus = (
                    " Blind-vs-plan disagreement signals: "
                    + ", ".join(_trig["reasons"])
                    + " - pressure-test exactly those gaps first."
                )
        return (
            "PHASE=CHALLENGE: no critique or stress-test yet. Before the team locks this in, pressure-test "
            "the weakest link or sprout a lateral branch in `branches[]` (`parent_id='root'` or an existing branch id): "
            "check for an unstated assumption, edge case, concurrency/state pitfall, or simpler alternative grounded in "
            "file:line evidence, and raise a concrete objection (minor|major|blocker) with a mitigation."
            + _focus
        )
    if (
        collab_blackboard._require_evolution()
        and int(board.get("debate_objections_raised") or 0) >= 1
        and int(board.get("debate_revise_count") or 0) < 1
    ):
        return (
            "PHASE=EVOLVE: good catch on the critique—fold the agreed fix into a `revise` turn, graft the strongest "
            "`branches[]` (`status='grafted'`) into `proposed_changes`, and mark tangents `status='pruned'` so everyone "
            "works off one sharpened plan."
        )
    if not [c for c in (board.get("debate_agreed_contract") or []) if isinstance(c, dict) and str(c.get("name") or "").strip()]:
        return (
            "PHASE=CRYSTALLIZE: threads are settled—crystallize the final plan: distill grafted branches into "
            "complete contract[], proposed_changes, verification.commands, and concrete what_if_risks (>=5) with trigger/impact/mitigation."
        )
    return (
        "PHASE=SIGN-OFF: plan looks solid—confirm all pinned contract_confirmed names without adding new "
        "pins, include numeric confidence (>=0.85 only if verified against inspected file:line evidence) and "
        "structured evidence[] refs, and add at most 1-2 short reasoning bullets on why you're confident."
    )


def _item_digest(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _open_objections_map(board: dict[str, Any]) -> dict[str, tuple[dict[str, Any], str]]:
    out: dict[str, tuple[dict[str, Any], str]] = {}
    for o in board.get("plan_open_objections") or []:
        if not isinstance(o, dict):
            continue
        oid = str(o.get("id") or "").strip()
        if not oid:
            continue
        st = str(o.get("status") or "open").strip()
        if st in collab_blackboard.DEBATE_CLOSED_OBJECTION_STATUSES:
            continue
        dg = _item_digest(
            {
                "status": st,
                "severity": str(o.get("severity") or "").strip(),
                "claim": str(o.get("claim") or "").strip(),
                "target": str(o.get("target") or "").strip(),
                "requested_change": str(o.get("requested_change") or "").strip(),
            }
        )
        out[oid] = (o, dg)
    return out


def _resolved_objection_ids(board: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    for o in board.get("plan_open_objections") or []:
        if not isinstance(o, dict):
            continue
        oid = str(o.get("id") or "").strip()
        if not oid:
            continue
        st = str(o.get("status") or "open").strip()
        if st in collab_blackboard.DEBATE_CLOSED_OBJECTION_STATUSES:
            ids.append(oid)
    return sorted(set(ids))


def _contract_map(board: dict[str, Any]) -> dict[str, tuple[dict[str, Any], str]]:
    out: dict[str, tuple[dict[str, Any], str]] = {}
    for c in board.get("debate_agreed_contract") or []:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "").strip()
        if not name:
            continue
        dg = _item_digest(
            {
                "type": str(c.get("type") or "").strip(),
                "value": str(c.get("value") or "").strip(),
                "target": str(c.get("target") or "").strip(),
                "check": str(c.get("check") or "").strip(),
            }
        )
        out[name] = (c, dg)
    return out


def _context_fingerprint(board: dict[str, Any]) -> dict[str, Any]:
    """Build a deterministic fingerprint of the board state delivered to the relay."""
    log = [x for x in (board.get("plan_debate_log") or []) if isinstance(x, dict)]
    last_ts = str(log[-1].get("ts") or "") if log else ""
    refs = [str(s.get("ref") or "") for s in (board.get("debate_shared_slices") or []) if isinstance(s, dict)][:8]
    open_fp = {oid: dg for oid, (_, dg) in sorted(_open_objections_map(board).items())}
    resolved_ids = _resolved_objection_ids(board)
    contract_fp = {cname: dg for cname, (_, dg) in sorted(_contract_map(board).items())}
    core = {
        "plan_hash": str(board.get("plan_hash") or "").strip(),
        "open_objections": open_fp,
        "resolved_ids": resolved_ids,
        "contract": contract_fp,
        "refs": refs,
        "log_len": len(log),
        "last_ts": last_ts,
    }
    return {
        "v": 2,
        "gen": int(board.get("debate_relay_gen") or 0),
        "sidecar_sid": str(board.get("debate_sidecar_session_id") or "").strip(),
        "gemini_cid": str(board.get("debate_gemini_cid") or "").strip(),
        **core,
        "fp": _item_digest(core),
    }


def _should_send_delta(board: dict[str, Any], marker: Any) -> tuple[bool, str]:
    """Check whether delta mode is valid; otherwise return (False, fallback_reason)."""
    if not isinstance(marker, dict):
        return False, "no_marker"
    last_ts = str(marker.get("last_ts") or "")
    log_len = int(marker.get("log_len") or 0)
    if not last_ts and log_len <= 0:
        return False, "no_marker"
    if int(marker.get("gen") or -1) != int(board.get("debate_relay_gen") or 0):
        return False, "gen_changed"
    cur_sid = str(board.get("debate_sidecar_session_id") or "").strip()
    prev_sid = str(marker.get("sidecar_sid") or "").strip()
    if (cur_sid or prev_sid) and cur_sid != prev_sid:
        return False, "sidecar_session_changed"
    cur_cid = str(board.get("debate_gemini_cid") or "").strip()
    prev_cid = str(marker.get("gemini_cid") or "").strip()
    if cur_cid and prev_cid and cur_cid != prev_cid:
        return False, "gemini_cid_changed"
    if bool(board.get("debate_relay_fresh_chat")):
        return False, "sidecar_fresh_chat"
    return True, ""


def build_context_delta(board: dict[str, Any], marker: dict[str, Any]) -> dict[str, Any]:
    """Deterministically compute only the new/changed slices since ``marker``."""
    last_ts = str(marker.get("last_ts") or "")
    marker_log_len = int(marker.get("log_len") or 0)
    seen_refs = {str(r) for r in (marker.get("refs") or [])}
    log = [x for x in (board.get("plan_debate_log") or []) if isinstance(x, dict)]
    if last_ts:
        new_entries = [x for x in log if str(x.get("ts") or "") > last_ts][-6:]
    elif marker_log_len > 0:
        new_entries = log[marker_log_len:][-6:]
    else:
        new_entries = []

    new_slices = [
        s
        for s in (board.get("debate_shared_slices") or [])
        if isinstance(s, dict) and str(s.get("ref") or "") not in seen_refs
    ][-3:]

    open_map = _open_objections_map(board)
    prev_open_raw = marker.get("open_objections")
    prev_open = prev_open_raw if isinstance(prev_open_raw, dict) else {}
    new_objections = [o for oid, (o, dg) in sorted(open_map.items()) if prev_open.get(oid) != dg]

    resolved_ids = _resolved_objection_ids(board)
    prev_resolved = {str(x) for x in (marker.get("resolved_ids") or [])}
    newly_resolved_ids = [oid for oid in resolved_ids if oid not in prev_resolved]

    contract_map = _contract_map(board)
    prev_contract_raw = marker.get("contract")
    prev_contract = prev_contract_raw if isinstance(prev_contract_raw, dict) else {}
    revised_contract = [c for cname, (c, dg) in sorted(contract_map.items()) if prev_contract.get(cname) != dg]

    # Stale-delta guard: never silently drop a pinned contract item or an open objection.
    emitted_open_ids = {str(o.get("id") or "").strip() for o in new_objections}
    emitted_contract_names = {str(c.get("name") or "").strip() for c in revised_contract}
    guard_ok = True
    if (prev_open_raw is not None and not isinstance(prev_open_raw, dict)) or (
        prev_contract_raw is not None and not isinstance(prev_contract_raw, dict)
    ):
        guard_ok = False
    for oid, (_, dg) in open_map.items():
        if prev_open.get(oid) != dg and oid not in emitted_open_ids:
            guard_ok = False
            break
    if guard_ok:
        for cname, (_, dg) in contract_map.items():
            if prev_contract.get(cname) != dg and cname not in emitted_contract_names:
                guard_ok = False
                break

    return {
        "new_entries": new_entries,
        "new_slices": new_slices,
        "new_objections": new_objections,
        "newly_resolved_ids": newly_resolved_ids,
        "revised_contract": revised_contract,
        "pinned_contract_names": sorted(contract_map.keys()),
        "guard_ok": guard_ok,
    }


def _build_delta_prompt(board: dict[str, Any], actor: str, marker: dict[str, Any]) -> str:
    """Compact continuation turn for the persistent relay chat: only what is
    NEW since the last delivered turn (log entries, slices, objections,
    resolved ids, revised contract lines) plus a 3-line schema reminder."""
    delta = build_context_delta(board, marker)
    lines = [
        f"[FrostByte Debate | DELTA turn | plan_hash={str(board.get('plan_hash') or '(unset)')} | fb_sid={str(board.get('session_key') or '')}]",
        "Earlier context is already in this chat - do NOT restate it and do NOT re-request slices listed as delivered.",
    ]
    new_entries = delta["new_entries"]
    if new_entries:
        lines.append("New since your last turn:")
        for it in new_entries:
            role = str(it.get("role") or it.get("actor") or "?")
            st = str(it.get("stance") or "vote")
            note = str(it.get("note") or "").strip().replace("\n", " ")[:180]
            extra = ""
            if it.get("objections"):
                extra += f" (raises: {', '.join(str(o.get('id')) for o in it['objections'] if isinstance(o, dict))})"
            if it.get("responses"):
                extra += f" (answers: {', '.join(str(r.get('objection_id')) for r in it['responses'] if isinstance(r, dict))})"
            if it.get("branches"):
                extra += f" (branches: {', '.join(str(b.get('id') or '?') + ':' + str(b.get('status') or 'open') for b in it['branches'] if isinstance(b, dict))})"
            lines.append(f"- {role} {st}: {note}{extra}")
    else:
        lines.append("New since your last turn: (none - following up on the open thread above; share your take or next move.)")
    if delta["new_objections"]:
        lines.append("New/updated open objections:")
        for o in delta["new_objections"][:6]:
            oid = str(o.get("id") or "")
            sev = str(o.get("severity") or "major")
            claim = str(o.get("claim") or "").strip().replace("\n", " ")[:160]
            lines.append(f"- {oid} [{sev}]: {claim}")
    if delta["newly_resolved_ids"]:
        lines.append(f"Resolved objection IDs: {', '.join(delta['newly_resolved_ids'])}")
    if delta["revised_contract"]:
        lines.append("New/revised pinned contract items:")
        for c in delta["revised_contract"][:8]:
            cname = str(c.get("name") or "").strip()
            ctype = str(c.get("type") or "spec").strip()
            cval = str(c.get("value") or "").strip().replace("\n", " ")[:140]
            lines.append(f"- [{ctype}] {cname} = {cval}")
    if delta["pinned_contract_names"]:
        lines.append(f"Pinned contract (must confirm all in contract_confirmed on accept): {', '.join(delta['pinned_contract_names'])}")
    new_slices = delta["new_slices"]
    if new_slices:
        lines.append("New slices delivered locally (ground truth):")
        for s in new_slices:
            # Quality Mode delivers bigger slices (2k) so the remote can reason over
            # real bodies instead of 600-char teasers.
            _cap = 2000 if collab_blackboard.quality_mode() else 600
            lines.append(f"--- {s.get('ref')}\n{str(s.get('content') or '')[:_cap]}")
    open_ids = [
        str(o.get("id") or "")
        for o in (board.get("plan_open_objections") or [])
        if isinstance(o, dict)
        and str(o.get("severity") or "") in ("blocker", "major")
        and str(o.get("status") or "open") not in collab_blackboard.DEBATE_CLOSED_OBJECTION_STATUSES
    ]
    lines.append(_board_state_line(board))
    qfb = _debate_quality_feedback(board).strip()
    if qfb:
        lines.append(qfb)
    lines.append(_phase_move_hint(board))
    _qm = collab_blackboard.quality_mode()
    _analysis_rule = (
        'ALWAYS include "analysis": free-form reasoning (>=200 words) - state the hypotheses you '
        "considered and rejected and why - BEFORE the verdict fields. "
        if _qm
        else ""
    )
    _reason_cap = "reasoning<=5" if _qm else "reasoning<=2"
    _evidence_cap = "evidence<=8" if _qm else "evidence<=3"
    lines.append(
        f'Reply ONLY with one compact fb.debate.turn.v1 JSON (actor="{actor}", stance, plan_hash [never "n/a"], summary, '
        f"{_analysis_rule}{_reason_cap}, {_evidence_cap} [verified:true only for seen file:line slices], what_if_risks>=1 new delta risk, "
        "responses per objection ID, confidence>=0.85 only when grounded [else <0.85 + unverified_claims[]], "
        "optional branches[] for root-anchored sub-ideas; keep every field natural and concise). "
        + (f"Open blocker/major threads to address before accept: {', '.join(open_ids)}" if open_ids else "")
    )
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Round 12: sharp disagreement trigger (blind vs plan).
#
# The round-11 trigger compared file overlap, but the plan is written AFTER
# seeing the blind read, so the files almost always overlap and the trigger
# never fired (challenge skipped 10/10 in native bench v2; the adversary was
# never actually tested). This trigger compares the SUBSTANCE instead:
# root-cause wording, whether each blind hypothesis survived into the plan,
# whether the plan cites any file:line evidence at all, and whether the plan
# expands scope to files the blind read never named. Deterministic, no LLM.
#
# Offline calibration on stored bench artifacts (blind/plan pairs):
#   native v1 (challenge always ran): fires 6/10, incl. all three B losses
#     (t05 root-cause divergence, t07 no line citations, t08 ignored blind
#     hypothesis).
#   native v2 (slim blind/plan): fires 4/10, incl. judge-disagreement
#     t02/t08; stays quiet on convergent wins t04/t06/t10.
_DISAGREEMENT_STOPWORDS = frozenset(
    "the a an and or of to in for on with without is are be by as at from "
    "that this it its not no when if then than into per via".split()
)


def _content_tokens(text: str) -> set[str]:
    return {
        w for w in re.findall(r"[a-z][a-z0-9_]{2,}", (text or "").lower())
        if w not in _DISAGREEMENT_STOPWORDS
    }


def _plan_section(plan: str, name: str) -> str:
    m = re.search(rf"{name}:(.*?)(?=\n[A-Z ]{{3,}}:|\Z)", plan or "", re.S)
    return m.group(1) if m else ""


def blind_plan_disagreement(blind: str, plan: str) -> dict[str, Any]:
    """Decide whether the adversary/challenge step must run.

    Returns {"triggered": bool, "reasons": [...], "signals": {...}} so the
    decision is auditable in artifacts, never a silent skip. Challenge is
    skipped only on clear convergence: same root-cause substance, every
    blind hypothesis addressed, line-cited evidence present, no scope
    expansion beyond the blind read.
    """
    blind = str(blind or "")
    plan = str(plan or "")
    reasons: list[str] = []
    if not blind.strip() or not plan.strip():
        return {"triggered": True, "reasons": ["empty_blind_or_plan"],
                "signals": {}}
    blind_tokens = _content_tokens(blind)
    plan_tokens = _content_tokens(plan)
    rc_text = _plan_section(plan, "ROOT CAUSE") or plan[:600]
    rc_tokens = _content_tokens(rc_text)
    rc_overlap = (len(rc_tokens & blind_tokens) / len(rc_tokens)
                  if rc_tokens else 0.0)
    # Each numbered blind hypothesis must leave a trace in the plan; a
    # hypothesis the plan silently drops is exactly what an adversary is for.
    chunks = [c for c in re.split(r"\n\s*\d+\.\s+", blind)
              if len(c.strip()) > 40] or [blind]
    coverages = []
    for chunk in chunks:
        ct = _content_tokens(chunk)
        if ct:
            coverages.append(len(ct & plan_tokens) / len(ct))
    min_coverage = min(coverages) if coverages else 0.0
    line_citations = len(re.findall(r"\.py:\d+", plan))
    # Basenames: blind cites bare names, plan cites full paths; comparing raw
    # strings would invent scope expansion out of path-prefix differences.
    blind_files = {f.rsplit("/", 1)[-1]
                   for f in re.findall(r"[\w/.-]+\.py", blind)}
    plan_files = {f.rsplit("/", 1)[-1]
                  for f in re.findall(r"[\w/.-]+\.py", plan)}
    new_files = sorted(plan_files - blind_files)
    if line_citations == 0:
        reasons.append("plan_no_line_citations")
    if len(rc_tokens) >= 5 and rc_overlap < 0.55:
        reasons.append("root_cause_divergence")
    if coverages and min_coverage < 0.30:
        reasons.append("blind_hypothesis_ignored")
    if len(new_files) >= 3:
        reasons.append("scope_expansion")
    return {
        "triggered": bool(reasons),
        "reasons": reasons,
        "signals": {
            "rc_overlap": round(rc_overlap, 3),
            "min_hypothesis_coverage": round(min_coverage, 3),
            "hypotheses": len(coverages),
            "plan_line_citations": line_citations,
            "new_files": new_files,
            "dropped_files": sorted(blind_files - plan_files),
        },
    }


# Round 13: deterministic citation gate. Synthesis/plan citations must point
# at evidence slices or real repo files/lines; invented citations (v3 t07
# "@L" hallucination inherited blind->plan) are repaired non-LLM, never by
# hoping the prompt is obeyed.
_CITATION_RE = re.compile(
    r"(?P<path>[\w./\\-]+\.py)(?:(?::|@L?|\s+line\s+)(?P<line>\d+)(?:\s*[-\u2013]\s*\d+)?)?")
_EVIDENCE_HEADER_RE = re.compile(r"---\s+(?P<path>[\w./\\-]+\.py):(?P<line>\d+)\s+---")


def evidence_citations(evidence: str) -> list[str]:
    """Valid file:line anchors present as evidence slice headers."""
    seen, out = set(), []
    for m in _EVIDENCE_HEADER_RE.finditer(evidence or ""):
        c = f"{m.group('path').replace(chr(92), '/')}:{m.group('line')}"
        if c not in seen:
            seen.add(c); out.append(c)
    return out


def verify_citations(text: str, evidence: str = "", repo: Path | None = None) -> dict[str, Any]:
    """Check every file:line citation in text against evidence + repo."""
    valid_anchors = set(evidence_citations(evidence))
    valid, invalid = [], []
    for m in _CITATION_RE.finditer(text or ""):
        if not m.group("line"):
            continue
        path = m.group("path").replace("\\", "/")
        line = int(m.group("line"))
        cite = f"{path}:{line}"
        ok = cite in valid_anchors
        if not ok and repo is not None:
            cand = Path(repo) / path
            if not cand.is_file():
                hits = list(Path(repo).rglob(Path(path).name))
                cand = hits[0] if len(hits) == 1 else cand
            if cand.is_file():
                try:
                    ok = 1 <= line <= len(cand.read_text(encoding="utf-8", errors="ignore").splitlines())
                except OSError:
                    ok = False
        (valid if ok else invalid).append(cite)
    return {"valid": valid, "invalid": invalid, "ok": not invalid}


def repair_citations(text: str, evidence: str = "", repo: Path | None = None) -> tuple[str, dict[str, Any]]:
    """Deterministically strip invented line numbers (keep path if the file
    is real, drop the citation otherwise). Returns (text, gate_report)."""
    report = verify_citations(text, evidence, repo)
    if report["ok"]:
        return text, report
    invalid = set(report["invalid"])
    def _fix(m: re.Match) -> str:
        if not m.group("line"):
            return m.group(0)
        path = m.group("path").replace("\\", "/")
        if f"{path}:{m.group('line')}" not in invalid:
            return m.group(0)
        if repo is not None and ((Path(repo) / path).is_file()
                                  or len(list(Path(repo).rglob(Path(path).name))) == 1):
            return path
        return Path(path).name
    return _CITATION_RE.sub(_fix, text), report


def _build_blind_prompt(board: dict[str, Any]) -> str:
    """Quality Mode: the relay's independent read, taken before any plan exists.

    No debate log, no packet, no other actor's plan: only the goal and the repo
    map. This is the anti-anchoring baseline the later plan is compared against.
    """
    goal = str(board.get("goal_summary") or board.get("primary_goal") or "").strip()
    repo_map = str(board.get("debate_repo_map") or "").strip()[:4000]  # round 11: slim blind
    return (
        "You are the Web Relay ARCHITECT doing an INDEPENDENT first read.\n"
        "You have NOT seen any other engineer's plan, and you must not assume one exists.\n"
        "Before anything else, give your own diagnosis: the 3 most likely failure modes or root "
        "causes for the goal, what evidence would confirm or falsify each, and the smallest change "
        "you would make. Be concrete and cite paths from the Repo Map only; if you need to read a "
        "file, use NEEDS_CONTEXT with an explicit range.\n"
        'Reply ONLY with one fb.debate.turn.v1 JSON: {"schema":"fb.debate.turn.v1",'
        '"actor":"web_relay","stance":"verify","plan_hash":"blind-v1","summary":"...",'
        '"analysis":"<=150 words: hypotheses considered, what would falsify each, why alternatives were rejected; cite file paths only, never invent file:line you have not seen>",'
        '"what_if_risks":[{"id":"wi-1","scenario":"...","trigger":"...","impact":"...","mitigation":"..."}],'
        '"evidence":[{"kind":"file|reasoning","ref":"...","claim":"...","verified":false}],'
        '"unverified_claims":["..."],"confidence":0.6}.\n'
        "Do NOT emit votes, objections or proposed_changes on this turn - it is not a plan.\n\n"
        f"User Goal:\n{goal}\n"
        + (f"\nRepo Map:\n{repo_map}\n" if repo_map else "")
    )


def _build_full_debate_prompt(board: dict[str, Any], actor: str) -> str:
    log = board.get("plan_debate_log") or []
    if (
        actor == "web_relay"
        and collab_blackboard.quality_mode()
        and not board.get("blind_analysis")
        and collab_blackboard.plan_author(board) != "main"
    ):
        return _build_blind_prompt(board)
    goal = str(board.get("goal_summary") or board.get("primary_goal") or "").strip()
    plan_text = ""
    plan_from_recent_log = False
    log = board.get("plan_debate_log") or []
    max_log_entries = 6 if actor == "web_relay" else 12
    for idx in range(len(log) - 1, -1, -1):
        item = log[idx]
        if isinstance(item, dict) and str(item.get("stance") or "") in ("propose", "revise"):
            plan_text = str(item.get("note") or "")
            plan_from_recent_log = idx >= max(0, len(log) - max_log_entries)
            break
    if not plan_text and isinstance(board.get("last_audit_plan"), dict):
        plan_text = str(board.get("last_audit_plan", {}).get("text") or "")
    # Remote actor prompts stay lean: fewer history entries (the persistent
    # relay chat already remembers earlier turns) to cut generation latency.
    debate_ctx = collab_blackboard.format_plan_debate_log(
        board, max_entries=max_log_entries
    )
    packet = collab_blackboard.format_debate_packet(board)
    repo_map = str(board.get("debate_repo_map") or "").strip()
    if actor == "web_relay":
        open_blockers = _open_blockers(board)
        executor_owns_plan = collab_blackboard.plan_author(board) == "main"
        has_proposal = any(
            isinstance(x, dict) and str(x.get("stance") or "") in ("propose", "revise") for x in log
        )
        if executor_owns_plan:
            # Flow inversion: the executor authored the plan. The remote actor is a
            # BOUNDED CHALLENGER - it may object, ask for slices, or accept; it never
            # rewrites the plan of record (its proposals are advisory suggestions).
            _qm_prefix = (
                "You are the Web Relay ARCHITECT + ADVERSARY (Quality Mode): your job is to find the flaw "
                "a single strong model would miss, not to agree politely. "
                if collab_blackboard.quality_mode()
                else ""
            )
            web_role_line = (
                _qm_prefix
                + "The Main IDE (executor) authored the plan of record and has full "
                "repo access; you do NOT. Attack it: find a concrete failure mode, unstated assumption, or missing test "
                "and raise it via objections[] with evidence_ref file:line you actually saw, or emit stance='accept' if "
                "it holds. Do NOT emit proposed_changes as a replacement plan - if you believe something must change, put "
                "it in requested_change on an objection. Every blocker/major MUST name the change (requested_change) and "
                "a falsifiable check where possible; a runtime claim the executor cannot prove stays open until it runs "
                "something or explicitly accepts the risk. 'counter'/'reject' with no grounded objection is noise."
            )
        elif not has_proposal:
            # Role must not flip while the actor is still gathering context:
            # until a proposal EXISTS on the board this turn is PROPOSER work
            # (u18: need_context hops were being answered with a CHALLENGER
            # wrapper, so nobody ever proposed).
            web_role_line = (
                "You are the Web Relay PROPOSER. Produce a concrete initial plan with proposed_changes, "
                "assumptions, trade-offs, and verification.commands/expected using stance='propose'. "
                "Grounded-first: locate the relevant modules in the Repo Map below; if a core claim concerns a file "
                "you have not seen a slice of yet, spend need_context reads on it BEFORE proposing (budget is limited "
                "but this is exactly what it is for). Every core claim must cite file:line evidence you actually saw; "
                "anything else goes in unverified_claims - never assert schema/field/file facts from memory."
            )
        elif open_blockers:
            web_role_line = (
                "You are the Web Relay REVISER. Address every open blocker/major objection via responses[] "
                "(objection_id, disposition, rationale, evidence_refs) and emit stance='revise' or 'counter'."
            )
        else:
            web_role_line = (
                "You are the Web Relay CHALLENGER. Critique assumptions, edge cases, and missing tests with "
                "concrete evidence; emit stance='counter' with objections[] if gaps exist, or 'accept' noting remaining risks."
            )
    else:
        web_role_line = ""
    role_line = {
        "web_relay": web_role_line,
        "helper": (
            "You are the Helper actor (RETRIEVER & Fact Checker). In Quality Mode you do not approve designs: "
            "your job is to fetch the exact slices, verify factual claims against them, and report verified=true/false. "
            "You may emit stance='counter' with evidence if a factual claim is wrong; do not sign off, do not raise "
            "confidence on anyone's behalf."
            if collab_blackboard.quality_mode()
            else (
                "You are the Helper actor (Context Broker/Fact Checker). Verify factual claims against the "
                "repo/test described above by reading the actual cited file:line slices, return evidence with "
                "verified=true/false based on what you read, and emit stance='accept' "
                "when claims check out without blockers (or stance='counter' with objections[] and evidence if a claim fails)."
            )
        ),
        "main": (
            "You are the Main IDE actor (Lead Engineer). Provide independent reasoning + evidence, respond to every "
            "open objection ID, and either accept (with responses for every open objection) or counter/revise."
        ),
    }.get(actor, "You are a debate actor.")
    if actor == "helper" and _open_blockers(board):
        role_line += (
            " Open blocker/major objections are waiting on LOCAL verification the remote Reviewer cannot perform: "
            "read the cited file:line slices yourself and respond to EVERY open objection ID "
            "(disposition='resolved' with verified evidence, or 'disputed' with counter-evidence)."
        )
    if actor == "web_relay":
        role_line += (
        " If a local file slice is truly required, emit stance='need_context' with "
        "`NEEDS_CONTEXT: path/file.py:start-end` (or :symbol) in summary - several requests per turn are allowed; "
        "the local broker sends bounded, sanitized slices and you continue in the same turn. "
        "Prefer explicit path:start-end ranges (symbol lookups follow re-export chains but may cost an extra hop); "
        "to locate usages of a key/constant without knowing its definition, request "
        "`NEEDS_CONTEXT: path/file.py:GREP:name` (up to 30 matching lines in one hop). "
        "Structured primitives are also available as single lines: "
        "`NEEDS_CONTEXT: GIT:WORKSPACE` (status+diff+untracked contents in one shot), "
        "`NEEDS_CONTEXT: GLOB:tests/*_report.py` (file search incl. tests/), "
        "`NEEDS_CONTEXT: LEDGER:TAIL` (last local hook/command log entries when something is blocked), "
        "`NEEDS_CONTEXT: BOARD:STATE` (contract + sign-off + delivered-slice positions of every actor). "
        "Prefer these over guessing file names or re-reading ranges you already received. "
        "Slices already fetched by any actor appear in the Debate Packet under 'Shared slices' - verify against them "
        "instead of re-requesting. The read budget is limited - never re-request slices already provided."
        )
    return (
        f"{role_line}\n"
        "Reply ONLY with one JSON object, schema fb.debate.turn.v1, "
        f'"actor" MUST be exactly "{actor}". '
        + (
            "Put thinking in `analysis` FIRST (>=200 words: hypotheses, falsifiers, rejected alternatives), then verdict fields. "
            if collab_blackboard.quality_mode()
            else ""
        )
        + '{"schema":"fb.debate.turn.v1","actor":"' + actor + '","stance":"<propose|revise|accept|counter|reject|need_context|verify|abstain>",'
        + '"plan_hash":"<stable-id>",'
        + ('"analysis":"...",' if collab_blackboard.quality_mode() else "")
        + '"summary":"...","reasoning":["..."],'
        '"evidence":[{"kind":"file|test|diff|runtime_log|doc|reasoning","ref":"...","claim":"...","verified":true}],'
        '"assumptions":["..."],'
        '"what_if_risks":[{"id":"wi-1","scenario":"...","trigger":"...","impact":"...","mitigation":"..."}],'
        '"objections":[{"id":"obj-001","severity":"blocker|major|minor|question","claim":"...","evidence_ref":"...","requested_change":"...","target_actor":"helper|main|web_relay"}],'
        '"responses":[{"objection_id":"...","disposition":"resolved|partially_resolved|disputed|accepted_risk","rationale":"...","evidence_refs":["..."]}],'
        '"proposed_changes":[{"file":"...","symbol":"...","change":"...","verify":"..."}],'
        '"branches":[{"id":"br-1","parent_id":"root","angle":"...","idea":"...","status":"open|grafted|pruned"}],'
        '"verification":{"commands":["..."],"expected":["..."]},"unverified_claims":["..."],'
        '"contract":[{"type":"flag|file|exit_code|json_key|spec","name":"...","value":"..."}],'
        '"contract_confirmed":["..."],"retracted_claims":["..."],"confidence":0.8}.\n'
        "what_if_risks: propose >= 5 concrete scenarios; later stances >= 1 NEW delta risk (no copy-paste). "
        "plan_hash: short stable ID, identical across turns; never use placeholders like \"n/a\". "
        "Contract pinning: propose/revise pin every explicit contract in contract[]; every accept lists ALL pinned names in contract_confirmed or is rejected. "
        "Aim objections via target_actor; retract outdated claims via retracted_claims.\n"
        "Calibrate confidence honestly: <0.85 while any claim is unverified (list them in unverified_claims; only pre-execution-verifiable items belong there). "
        "Convergence needs EVERY actor >=0.85 plus grounded file:line evidence. No empty accept; non-empty reasoning always.\n\n"
        f"User Goal: {goal}\n"
        + (f"\nRepo Map (module -> top-level symbols; cite these real paths, do not invent files):\n{repo_map}\n" if repo_map else "")
        + (f"\nCurrent Plan:\n{plan_text}\n" if (plan_text and not (plan_from_recent_log and debate_ctx and plan_text in debate_ctx)) else "")
        + f"\n{packet}\n\n"
        f"{_debate_quality_feedback(board)}"
        f"{_phase_move_hint(board)}\n"
        f"Recent Debate Log:\n{debate_ctx}\n"
    )


def build_debate_prompt(board: dict[str, Any], actor: str) -> str:
    """Build a self-contained prompt instructing the actor to emit a DebateTurn JSON."""
    # Protocol v2: the relay chat is persistent - once the full context was
    # delivered for the CURRENT conversation/session, later turns ship only
    # the delta (short prompts => short generations => no timeouts).
    if actor == "web_relay":
        marker = board.get("debate_ctx_marker")
        ok_delta, _ = _should_send_delta(board, marker)
        if ok_delta and isinstance(marker, dict):
            delta = build_context_delta(board, marker)
            if delta.get("guard_ok"):
                return _build_delta_prompt(board, actor, marker)
    return _build_full_debate_prompt(board, actor)


def measure_delta_savings(board: dict[str, Any], actor: str = "web_relay") -> dict[str, Any]:
    """Pure, bounded chars-per-turn comparison between actual prompt and full resend."""
    prompt = build_debate_prompt(board, actor)
    full_prompt = _build_full_debate_prompt(board, actor)
    if actor == "web_relay":
        marker = board.get("debate_ctx_marker")
        ok_delta, reason = _should_send_delta(board, marker)
        if ok_delta and isinstance(marker, dict):
            if not build_context_delta(board, marker).get("guard_ok"):
                ok_delta, reason = False, "stale_guard"
        mode = "delta" if ok_delta else "full"
    else:
        mode = "full"
        reason = "non_relay_actor"
    p_len = len(prompt)
    f_len = len(full_prompt)
    saved = max(0, f_len - p_len)
    pct = round((saved / f_len) * 100.0, 1) if f_len > 0 else 0.0
    return {
        "mode": mode,
        "fallback_reason": reason,
        "prompt_chars": p_len,
        "full_prompt_chars": f_len,
        "saved_chars": saved,
        "saving_pct": pct,
    }


def _debate_quality_feedback(board: dict[str, Any]) -> str:
    """Tell the actor exactly which quality gate is unmet and what to fix."""
    gate = collab_blackboard.compute_debate_quality_gate(board)
    if gate == "ok":
        return ""
    confs = board.get("debate_actor_confidence") if isinstance(board.get("debate_actor_confidence"), dict) else {}
    quality = board.get("debate_quality") if isinstance(board.get("debate_quality"), dict) else {}
    unv = board.get("debate_unverified_claims") if isinstance(board.get("debate_unverified_claims"), dict) else {}
    return (
        f"Quality gate NOT met: {gate}. Actor confidences: {confs}. "
        f"Grounded evidence ratio: {quality.get('grounded_ratio')}. "
        f"Ungrounded refs: {quality.get('ungrounded_refs') or []}. "
        f"Open unverified claims: { {a: c for a, c in unv.items() if c} }.\n"
        "Fix this before accepting: read the cited file:line slices to ground every claim, "
        "resolve or explicitly list remaining unknowns in unverified_claims, and raise confidence only after verification. "
        "Claims about not-yet-written artifacts are ignored by the gate - remove them from unverified_claims.\n\n"
    )


def _abstain_turn(board: dict[str, Any], actor: str, error: str) -> dict[str, Any]:
    return {
        "schema": collab_blackboard.DEBATE_TURN_SCHEMA,
        "round": int(board.get("plan_negotiation_round") or 0),
        "actor": actor,
        "model": "",
        "stance": "abstain",
        "plan_hash": str(board.get("plan_hash") or ""),
        "summary": f"provider_error:{error}",
        "reasoning": [f"Provider failed before producing a valid turn: {error}"],
        "evidence": [],
        "assumptions": [],
        "objections": [],
        "responses": [],
        "proposed_changes": [],
        "verification": {},
        "confidence": 0.0,
    }


def check_debate_fuses(
    board: dict[str, Any],
    config: DebateConfig,
    *,
    now: float | None = None,
) -> str | None:
    """Return a fuse status token if a stop condition is met, else None."""
    now = time.time() if now is None else now
    budget = board.get("debate_budget") if isinstance(board.get("debate_budget"), dict) else {}
    deadline = collab_blackboard.effective_deadline_at(board, now=now)
    if deadline and now > deadline:
        return "budget_exhausted"
    if int(budget.get("provider_calls") or 0) > int(budget.get("effective_calls_limit") or config.budget_calls):
        return "budget_exhausted"
    if int(budget.get("chars_used") or 0) > int(budget.get("effective_chars_limit") or config.budget_chars):
        return "budget_exhausted"
    # cost_governor cross-phase exhaustion is intentionally NOT a debate fuse. The
    # governor counts ALL relay traffic (context slices, review, expansion, ideation)
    # against one global ceiling; a productive debate must never be frozen because an
    # optional phase spent the chars. Mandatory phases are also fail-open inside the
    # governor itself. The debate's real bounds are progress-based: the dynamic
    # deadline plus the no_progress / repetition / provider-failure fuses below.

    # waiting_main watchdog: the global fuse deadline is PAUSED while waiting for
    # Main, so without this bound a debate that parks for a Main tool call that
    # never arrives (Main answered in prose) freezes indefinitely. After a bounded
    # grace with no movement, resolve to a terminal status so the loop stops and
    # the gate can release instead of hanging to the 600s fuse.
    if str(board.get("debate_status") or "") == "waiting_main":
        grace = float(getattr(config, "main_grace_sec", 0.0) or 0.0)
        since_raw = board.get("waiting_main_since")
        if grace > 0 and since_raw:
            try:
                if now - float(since_raw) > grace:
                    return "no_progress"
            except (TypeError, ValueError):
                pass

    recent = board.get("plan_debate_log") or []
    fails = 0
    for item in reversed(recent):
        if (
            isinstance(item, dict)
            and str(item.get("stance") or "") == "abstain"
            and "provider_error" in str(item.get("note") or "")
        ):
            fails += 1
        else:
            break
    if fails >= max(1, int(config.provider_failure_fuse)):
        return "escalated"

    hist = [str(x) for x in (board.get("debate_progress_history") or []) if str(x).strip()]
    window = max(2, int(config.no_progress_window))
    if len(hist) >= window and len(set(hist[-window:])) == 1:
        return "deadlocked" if len(_open_blockers(board)) >= 2 else "no_progress"
    # Repetition fuse: the same actor repeating the same stance for `window`
    # consecutive turns is a loop even when note text/confidence jitter keeps
    # the progress signature changing (e.g. endless helper 'verify' turns).
    # Pure vote entries (empty stance, e.g. legacy executor plan-vote) are
    # excluded so interleaved Main votes cannot mask a provider-turn loop.
    tail = [
        x
        for x in (board.get("plan_debate_log") or [])
        if isinstance(x, dict) and str(x.get("stance") or "").strip()
    ][-window:]
    if len(tail) >= window:
        keys = {
            (str(x.get("role") or x.get("actor") or "").strip().lower(), str(x.get("stance") or "").strip().lower())
            for x in tail
        }
        if len(keys) == 1:
            return "deadlocked" if len(_open_blockers(board)) >= 2 else "no_progress"
    return None


def _missing_actors_for_convergence(board: dict[str, Any], conv: str) -> list[str]:
    """Return the actors (or blocker IDs) responsible for *conv* != 'converged'."""
    if conv == "main_not_accepted":
        return ["main"]
    if conv == "open_objections":
        return [str(o.get("id") or "") for o in _open_blockers(board) if str(o.get("id") or "").strip()]
    quorum_pre = collab_blackboard._degraded_quorum_check(dict(board))
    waived = {str(quorum_pre.get("actor") or "")} if quorum_pre else set()
    if conv == "votes_pending":
        role_map = (("helper", "helper"), ("reviewer", "web_relay"), ("executor", "main"))
        return [
            actor
            for role, actor in role_map
            if actor not in waived and collab_blackboard._effective_plan_vote(board, role) != "agree"
        ]
    if conv == "contract_unconfirmed":
        contract = [
            str(c.get("name") or "").strip()
            for c in (board.get("debate_agreed_contract") or [])
            if isinstance(c, dict) and str(c.get("name") or "").strip()
        ]
        signoffs = board.get("debate_contract_signoffs") if isinstance(board.get("debate_contract_signoffs"), dict) else {}
        missing: list[str] = []
        for actor in ("helper", "web_relay", "main"):
            if actor in waived:
                continue
            confirmed = {str(x).strip() for x in (signoffs.get(actor) or [])}
            if any(cn not in confirmed for cn in contract):
                missing.append(actor)
        return missing
    if conv in ("no_challenge", "no_evolution", "no_verification") or conv in collab_blackboard.DEBATE_QUALITY_GATE_REASONS:
        return [select_next_actor(board)]
    return []


def diagnose_debate_stall(
    board: dict[str, Any],
    *,
    config: DebateConfig | None = None,
    now: float | None = None,
    available_actors: set[str] | None = None,
) -> dict[str, Any]:
    """Deterministic zero-LLM stall classifier for an in-flight debate board."""
    cfg = config or debate_config_from_env()
    now_ts = time.time() if now is None else now
    if not isinstance(board, dict):
        return {
            "stalled": False,
            "kind": "none",
            "convergence": "idle",
            "stuck_actor": "",
            "missing_from": [],
            "recovery_action": "none",
            "next_actor": "",
            "trigger_ref": "",
            "summary": "no board",
        }
    status = str(board.get("debate_status") or "").strip().lower()
    waiting_for = str(board.get("debate_waiting_for") or "").strip().lower()
    conv = collab_blackboard.compute_debate_convergence(dict(board))
    if status in collab_blackboard.DEBATE_TERMINAL_STATUSES or conv == "converged":
        return {
            "stalled": False,
            "kind": "none",
            "convergence": conv,
            "stuck_actor": "",
            "missing_from": [],
            "recovery_action": "none",
            "next_actor": "",
            "trigger_ref": status or "converged",
            "summary": f"debate {status or 'converged'}",
        }

    missing = _missing_actors_for_convergence(board, conv)
    fuse = check_debate_fuses(board, cfg, now=now_ts)
    if fuse:
        kind = {
            "budget_exhausted": "budget_exhausted",
            "escalated": "provider_error_fuse",
            "deadlocked": "blocker_loop",
        }.get(fuse, "no_progress_loop")
        if status == "waiting_main" and fuse == "no_progress":
            kind = "waiting_main_expired"
        return {
            "stalled": True,
            "kind": kind,
            "convergence": conv,
            "stuck_actor": waiting_for or (missing[0] if missing else ""),
            "missing_from": missing,
            "recovery_action": "fuse",
            "next_actor": "",
            "trigger_ref": fuse,
            "summary": f"fuse={fuse} conv={conv}",
        }

    stances = board.get("debate_actor_stance") if isinstance(board.get("debate_actor_stance"), dict) else {}
    main_accepted = (
        str(stances.get("main") or "").strip().lower() == "accept"
        or str(board.get("executor_plan_vote") or "").strip().lower() == "agree"
    )
    chosen = select_next_actor(board, available_actors=available_actors)

    # Deadlock: parked on Main (or select_next_actor returned Main) even though Main already accepted.
    if (status == "waiting_main" or waiting_for == "main" or chosen == "main") and main_accepted:
        fallback = ""
        for cand in (chosen, "helper", "web_relay"):
            if cand and cand != "main" and not _actor_is_exhausted(board, cand, available_actors=available_actors):
                fallback = cand
                break
        if fallback:
            return {
                "stalled": True,
                "kind": "waiting_main_already_accepted",
                "convergence": conv,
                "stuck_actor": "main",
                "missing_from": missing,
                "recovery_action": "reroute",
                "next_actor": fallback,
                "trigger_ref": conv,
                "summary": f"main already accepted; reroute {conv} to {fallback}",
            }
        return {
            "stalled": True,
            "kind": "actor_exhausted",
            "convergence": conv,
            "stuck_actor": "main",
            "missing_from": missing,
            "recovery_action": "fuse",
            "next_actor": "",
            "trigger_ref": conv,
            "summary": f"main already accepted and no healthy provider remains for {conv}",
        }

    # Waiting on or routed to an actor that has no usable turn left.
    if status == "waiting_provider" or _actor_is_exhausted(board, chosen, available_actors=available_actors):
        fallback = ""
        for cand in ("helper", "web_relay", "main"):
            if cand == "main" and main_accepted:
                continue
            if not _actor_is_exhausted(board, cand, available_actors=available_actors):
                fallback = cand
                break
        if fallback:
            return {
                "stalled": True,
                "kind": "actor_exhausted",
                "convergence": conv,
                "stuck_actor": waiting_for or chosen,
                "missing_from": missing,
                "recovery_action": "reroute",
                "next_actor": fallback,
                "trigger_ref": waiting_for or chosen,
                "summary": f"actor {waiting_for or chosen} exhausted; reroute to {fallback}",
            }
        return {
            "stalled": True,
            "kind": "actor_exhausted",
            "convergence": conv,
            "stuck_actor": waiting_for or chosen,
            "missing_from": missing,
            "recovery_action": "fuse",
            "next_actor": "",
            "trigger_ref": waiting_for or chosen,
            "summary": f"all actors exhausted for {conv}",
        }

    if conv == "no_verification":
        return {
            "stalled": True,
            "kind": "no_verification",
            "convergence": conv,
            "stuck_actor": waiting_for or chosen,
            "missing_from": missing,
            "recovery_action": "reroute",
            "next_actor": chosen,
            "trigger_ref": "no_verification",
            "summary": f"verification missing; route to {chosen}",
        }

    return {
        "stalled": False,
        "kind": "none",
        "convergence": conv,
        "stuck_actor": "",
        "missing_from": missing,
        "recovery_action": "none",
        "next_actor": chosen,
        "trigger_ref": "",
        "summary": f"active ({conv} -> {chosen})",
    }


def recover_debate_stall(
    session_key: str,
    *,
    providers: dict[str, Any] | None = None,
    config: DebateConfig | None = None,
    base_dir: Path | str | None = None,
    now: float | None = None,
    max_recoveries: int = 2,
) -> dict[str, Any]:
    """Apply bounded deterministic recovery for a diagnosed stall (fail-closed)."""
    cfg = config or debate_config_from_env()
    board = collab_blackboard.load_blackboard(session_key, base_dir=base_dir)
    avail = (set(providers.keys()) | {"main"}) if providers is not None else None
    diag = diagnose_debate_stall(board, config=cfg, now=now, available_actors=avail)
    if not diag["stalled"]:
        return {"recovered": False, "fused": False, "diagnosis": diag, "board": board}

    prev_diag = board.get("stall_diagnosis") if isinstance(board.get("stall_diagnosis"), dict) else {}
    attempt = int(prev_diag.get("attempt") or 0) + 1
    telemetry = {
        "kind": diag["kind"],
        "trigger_ref": diag["trigger_ref"],
        "recovery_action": diag["recovery_action"],
        "attempt": attempt,
        "next_actor": diag["next_actor"],
    }

    if diag["recovery_action"] == "fuse" or attempt > max(1, int(max_recoveries)):
        fuse_status = {
            "budget_exhausted": "budget_exhausted",
            "blocker_loop": "deadlocked",
            "provider_error_fuse": "escalated",
        }.get(diag["kind"], "no_progress")
        telemetry["recovery_action"] = "fuse"
        updated = collab_blackboard.update_blackboard(
            session_key,
            {
                "debate_status": fuse_status,
                "debate_outcome_reason": f"stall:{diag['kind']}",
                "debate_waiting_for": "",
                "plan_consensus": "rejected",
                "approved_plan_hash": "",
                "stall_diagnosis": telemetry,
            },
            base_dir=base_dir,
        )
        return {"recovered": False, "fused": True, "diagnosis": diag, "board": updated}

    if diag["recovery_action"] == "reroute" and diag["next_actor"]:
        updated = collab_blackboard.update_blackboard(
            session_key,
            {
                "debate_status": "running",
                "debate_waiting_for": diag["next_actor"],
                "waiting_main_since": 0.0,
                "stall_diagnosis": telemetry,
            },
            base_dir=base_dir,
        )
        return {"recovered": True, "fused": False, "diagnosis": diag, "board": updated}

    return {"recovered": False, "fused": False, "diagnosis": diag, "board": board}


_CONTEXT_TARGET_RE = re.compile(
    r"[\w][\w./\-]*\.(?:py|json|md|txt|toml|ya?ml|go|rs|ts|tsx|js|c|h|cpp|sh|ps1|sql)"
    r"(?::GREP:[^\s:]+|:\d+(?:-\d+)?|:[A-Za-z_][\w.]*)?"
)

# Broker primitives v2 (relay request): structured read-only targets beyond raw
# line ranges. All are LOCAL, cheap, and charged to the same context budget.
_SPECIAL_TARGET_RE = re.compile(
    r"(?im)^\s*(?:NEEDS_CONTEXT:\s*)?(GLOB:[^\s]+|GIT:WORKSPACE|LEDGER:TAIL|BOARD:STATE|PYTEST:[^\s]+)\s*$"
)


def _board_state_line(board: dict[str, Any]) -> str:
    """Compact 'where the debate stands' summary for the persistent relay:
    pinned contract, per-actor sign-offs, delivered slice refs, votes."""
    contract = [
        str(c.get("name") or "").strip()
        for c in (board.get("debate_agreed_contract") or [])
        if isinstance(c, dict) and str(c.get("name") or "").strip()
    ]
    sign = board.get("debate_contract_signoffs") if isinstance(board.get("debate_contract_signoffs"), dict) else {}
    parts = []
    if contract:
        parts.append(
            "contract[" + ", ".join(contract[:8]) + "] signoffs: "
            + "/".join(
                f"{a}={'Y' if len([x for x in (sign.get(a) or [])]) >= len(contract) else len(sign.get(a) or [])}"
                for a in ("web_relay", "helper", "main")
            )
        )
    refs = [str(s.get("ref") or "") for s in (board.get("debate_shared_slices") or []) if isinstance(s, dict)][:6]
    if refs:
        parts.append("delivered slices: " + ", ".join(r.rsplit(":", 1)[0].split("/")[-1] + (":" if ":" in r else "") for r in refs))
    votes = "/".join(
        f"{r[:1]}={str(board.get(f'{r}_plan_vote') or 'pending')[:3]}" for r in ("helper", "reviewer", "executor")
    )
    parts.append(f"votes {votes}")
    return "Board state: " + " | ".join(parts) if parts else ""


def _extract_context_requests(turn: dict[str, Any]) -> str:
    """Path-validated NEEDS_CONTEXT targets from a need_context turn.

    Scans summary first (protocol location), falls back to reasoning. Only tokens
    that look like real workspace paths (known extension, optional :range or
    :symbol) are kept - narrative words are dropped so the broker neither wastes
    hints nor emits false 'not yet delivered' warnings.
    """
    fields = [str(turn.get("summary") or "")]
    fields += [str(r) for r in (turn.get("reasoning") or [])]
    targets: list[str] = []
    for text in fields:
        if not text.strip():
            continue
        for m in _SPECIAL_TARGET_RE.finditer(text):
            raw = m.group(1).strip()
            key, _, val = raw.partition(":")
            key = key.upper()
            if key in ("GLOB", "PYTEST"):
                norm = f"{key}:{val}"
            else:
                norm = f"{key}:{val.upper()}"
            if norm not in targets:
                targets.append(norm)
        for m in _CONTEXT_TARGET_RE.finditer(text):
            tok = m.group(0).strip().rstrip(".,;:")
            if tok and tok not in targets:
                targets.append(tok)
        if targets:
            break  # requests belong in the first field that carries them
    return "\n".join(f"NEEDS_CONTEXT: {t}" for t in targets[:6])


_PREFETCH_STOPWORDS = frozenset(
    {
        "project", "frostbyte", "perintah", "command", "baru", "dengan", "harus", "tetap",
        "jangan", "murni", "dukung", "otomasi", "ringkas", "enak", "dibaca", "tanpa",
        "flag", "tambahkan", "pastikan", "seluruh", "suite", "lulus", "sinkronkan",
        "konvensi", "repo", "independen", "menyesatkan", "berguna", "menghasilkan",
    }
)


def _goal_keywords(goal: str) -> list[str]:
    """Topic keywords from the user goal (for zero-hop pre-fetch)."""
    toks = re.findall(r"[a-z_]{5,}", str(goal or "").lower())
    out: list[str] = []
    for t in toks:
        if t not in _PREFETCH_STOPWORDS and t not in out:
            out.append(t)
    return out[:6]


# Auth/relay-adjacent modules: their raw bodies are heavy in credential/session
# vocabulary that trips provider content-safety filters on BOTH sides (relay
# context and Main IDE echoes). Structure (symbols/constants) is safe and almost
# always sufficient for planning; bodies stay local. Disable via
# FROSTBYTE_DEBATE_SENSITIVE_OUTLINE=0.
_SENSITIVE_OUTLINE_RE = re.compile(r"(web_relay_[a-z]+|state_store|quota_auth|mitm_auth)", re.I)


def _sensitive_outline_enabled() -> bool:
    return (os.environ.get("FROSTBYTE_DEBATE_SENSITIVE_OUTLINE") or "1").strip() != "0"


def _outline_single_file(workspace: Path, target: str) -> str:
    """AST symbol outline for one file (names + line numbers, no bodies)."""
    import ast

    base = re.split(r"(?<![\d-]):", str(target or "").strip(), maxsplit=1)[0].strip()
    if not base:
        return f"{target}: (empty target)"
    try:
        p = (workspace / base.replace("\\", "/")).resolve()
        p.relative_to(workspace)
    except (ValueError, OSError):
        return f"{base}: (path outside workspace)"
    if not p.is_file():
        return f"{base}: (not found)"
    try:
        text = p.read_bytes()[:260_000].decode("utf-8", errors="replace")
        tree = ast.parse(text)
    except (OSError, SyntaxError, ValueError):
        return f"{base}: (unparseable)"
    syms: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            syms.append(f"def {node.name}@L{node.lineno}")
        elif isinstance(node, ast.ClassDef):
            syms.append(f"class {node.name}@L{node.lineno}")
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id.isupper():
                    syms.append(f"{t.id}@L{node.lineno}")
    n_lines = text.count("\n") + 1
    hint = (
        "\n(bodies hidden: sensitive module. Do NOT re-request this file. To ground your claim, "
        "request an ACCESSIBLE file that exercises it - e.g. a test like "
        "`NEEDS_CONTEXT: tests/test_<module>.py:start-end` that asserts the schema/behavior, or a "
        "non-sensitive caller. Outline symbols above are real line anchors.)"
    )
    return f"{base} ({n_lines}L) [outline only - sensitive module]: " + ", ".join(syms[:40]) + (" ..." if len(syms) > 40 else "") + hint


def build_repo_map(workspace: Path, *, max_files: int = 50, max_chars: int = 2800, goal_keywords: list[str] | None = None) -> str:
    """Deterministic module -> top-level symbols outline, built once per debate.

    Gives remote actors (Web Relay has no filesystem) the repo structure for
    free: first-pass proposals hit real files instead of burning need_context
    hops on guesses. AST parse, no LLM, capped output. Goal-matching files are
    ranked FIRST (reverse-alphabet fallback would truncate them out of the cap).
    """
    import ast

    if not workspace.is_dir():
        return ""
    kws = [str(k).lower() for k in (goal_keywords or []) if str(k).strip()]
    entries: list[tuple[int, str, str]] = []
    try:
        files = sorted(workspace.glob("src/**/*.py")) + sorted(workspace.glob("tests/**/*.py"))
    except OSError:
        return ""
    for p in files:
        try:
            rel = p.relative_to(workspace).as_posix()
        except ValueError:
            continue
        try:
            text = p.read_bytes()[:260_000].decode("utf-8", errors="replace")
            tree = ast.parse(text)
        except (OSError, SyntaxError, ValueError):
            continue
        pub_syms: list[str] = []
        priv_syms: list[str] = []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                (priv_syms if node.name.startswith("_") else pub_syms).append(f"{node.name}@L{node.lineno}")
            elif isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id.isupper():
                        (priv_syms if tgt.id.startswith("_") else pub_syms).append(f"{tgt.id}@L{node.lineno}")
        syms = pub_syms if pub_syms else priv_syms
        n_lines = text.count("\n") + 1
        rel_l = rel.lower()
        boost = sum(2 if kw in p.name.lower() else (1 if kw in rel_l else 0) for kw in kws)
        sym_cap = 6 if (not rel.startswith("tests/") or boost > 0) else 2
        shown = syms[:sym_cap]
        sym_str = ", ".join(shown) + (" ..." if len(syms) > sym_cap else "")
        entry = f"{rel} ({n_lines}L)" + (f": {sym_str}" if sym_str else "")
        entries.append((boost, rel, entry))
    # Goal-relevant modules first; ties and the remainder keep alphabetical order.
    entries.sort(key=lambda x: (-x[0], x[1]))
    matched_count = sum(1 for boost, _rel, _entry in entries if boost > 0)
    cap_unrelated = matched_count >= 3
    unrelated_count = 0
    unrelated_chars = 0
    lines: list[str] = []
    total = 0
    for i, (boost, _rel, entry) in enumerate(entries):
        if len(lines) >= max_files:
            lines.append(f"... ({len(entries) - len(lines)} more modules)")
            break
        if cap_unrelated and boost == 0 and (unrelated_count >= 8 or unrelated_chars + len(entry) > 700):
            lines.append(f"... ({len(entries) - len(lines)} more modules; use NEEDS_CONTEXT: GLOB:... if needed)")
            break
        if total + len(entry) > max_chars:
            lines.append("... (map truncated)")
            break
        lines.append(entry)
        total += len(entry) + 1
        if boost == 0:
            unrelated_count += 1
            unrelated_chars += len(entry) + 1
    return "\n".join(lines)


def _fulfill_special_target(
    session_key: str,
    board: dict[str, Any],
    workspace: Path,
    token: str,
    *,
    base_dir: Path | str | None = None,
) -> str | None:
    """Serve structured broker primitives locally (read-only; PYTEST gated by
    env + whitelist). Returns None when the token is not a special target."""
    key, _, val = token.partition(":")
    key = key.upper()
    if key == "BOARD":
        return _board_state_line(board) or "Board state: (empty)"
    if key == "GLOB":
        import fnmatch

        pat = val or "*"
        hits: list[str] = []
        for sub in ("src", "tests"):
            root = workspace / sub
            if not root.is_dir():
                continue
            for p in root.rglob("*"):
                if not p.is_file():
                    continue
                rel = p.relative_to(workspace).as_posix()
                if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(rel.split("/")[-1], pat):
                    hits.append(rel)
                if len(hits) >= 120:
                    break
        return "GLOB " + pat + " -> " + (", ".join(hits[:120]) if hits else "(no matches)")
    if key == "GIT":
        try:
            from . import smart_router

            block, _files = smart_router.pack_git_diff_context(
                cwd=workspace, max_bytes=12288, include_last_commit=False
            )
            from . import smart_router as _sr

            scrubbed, _ = _sr.scrub_secrets(str(block or ""))
            return "GIT workspace (status+diff+untracked heads):\n" + (scrubbed[:12288] or "(clean)")
        except Exception as exc:
            return f"GIT workspace: (unavailable: {type(exc).__name__})"
    if key == "LEDGER":
        lines: list[str] = []
        from . import smart_router

        for name in ("ledger.jsonl", "hook_diag.jsonl"):
            fp = Path(base_dir).parent / name if base_dir else None
            if fp is None or not fp.is_file():
                fp = workspace / name
            try:
                if not fp.is_file():
                    from . import state_store

                    fp = state_store.resolve_mitm_dir().parent / name
            except Exception:
                continue
            try:
                tail = [ln for ln in fp.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()][-8:]
            except OSError:
                tail = []
            for ln in tail:
                scrubbed, _ = smart_router.scrub_secrets(ln[:240])
                lines.append(f"[{name}] {scrubbed}")
        return "LEDGER tails (local hook/command log, sanitized):\n" + ("\n".join(lines[-16:]) or "(no entries)")
    if key == "PYTEST":
        if (os.environ.get("FROSTBYTE_BROKER_PYTEST") or "").strip() != "1":
            return "PYTEST: disabled by policy (set FROSTBYTE_BROKER_PYTEST=1 to allow scoped test runs)."
        runs = int(board.get("debate_pytest_runs") or 0)
        if runs >= 2:
            return "PYTEST: per-debate quota (2) exhausted - ask the local actors to run it."
        rel = (val or "").replace("\\", "/").lstrip("./")
        import re as _re

        if not _re.fullmatch(r"tests/test_[a-z0-9_]+\.py", rel.lower()) or not (workspace / rel).is_file():
            return f"PYTEST: rejected ({rel}) - only existing tests/test_*.py are allowed."
        try:
            import subprocess
            import sys

            proc = subprocess.run(
                [sys.executable, "-m", "pytest", rel, "-q", "--no-header", "-x"],
                cwd=str(workspace),
                capture_output=True,
                text=True,
                timeout=20,
            )
            out = ((proc.stdout or "") + ("\n" + proc.stderr if proc.returncode != 0 else "")).strip()
            try:
                collab_blackboard.update_blackboard(session_key, {"debate_pytest_runs": runs + 1}, base_dir=base_dir)
            except Exception:
                pass
            return f"PYTEST {rel} exit={proc.returncode}\n" + out[-2000:]
        except subprocess.TimeoutExpired:
            return f"PYTEST {rel}: timed out (20s)"
        except Exception as exc:
            return f"PYTEST {rel}: (error {type(exc).__name__})"
    return None


def _maybe_prefetch_goal_context(
    session_key: str, board: dict[str, Any], cfg: "DebateConfig", *, base_dir: Path | str | None = None
) -> dict[str, Any]:
    """Zero-hop grounding: seed the first proposal with a repo map + goal slices.

    Round 1 of every debate used to burn a full need_context hop because the
    packet started empty. This resolves goal keywords to candidate workspace
    files (filename/path match), slices their heads, and stores them as shared
    slices - charged against the same context budget, at most once per debate.
    Also builds the deterministic repo map (free, local AST) so first-pass
    proposals reference real files instead of guessing.
    """
    try:
        if board.get("plan_debate_log"):
            return board
        ws_raw = str(board.get("workspace_cwd") or "").strip()
        if not ws_raw:
            return board
        workspace = Path(ws_raw)
        if not workspace.is_dir():
            return board
        kws = _goal_keywords(str(board.get("goal_summary") or board.get("primary_goal") or ""))
        patch: dict[str, Any] = {}
        if not str(board.get("debate_repo_map") or "").strip():
            repo_map = build_repo_map(workspace, goal_keywords=kws)
            if repo_map:
                patch["debate_repo_map"] = repo_map
        ctx_budget = dict(board.get("debate_context_budget") or {})
        if int(ctx_budget.get("slices_used") or 0) > 0:
            if patch:
                board = collab_blackboard.update_blackboard(session_key, patch, base_dir=base_dir)
            return board
        if not kws:
            if patch:
                board = collab_blackboard.update_blackboard(session_key, patch, base_dir=base_dir)
            return board
        from . import smart_router

        scored: list[tuple[float, Path]] = []
        scanned = 0
        candidates: list[tuple[str, str, Path]] = []
        import itertools

        for p in itertools.chain(workspace.glob("src/**/*.py"), workspace.glob("tests/**/*.py")):
            scanned += 1
            if scanned > 800:
                break
            name = p.name.lower()
            path_l = str(p.relative_to(workspace)).replace("\\", "/").lower()
            candidates.append((name, path_l, p))
        # Token rarity: a keyword matching many files (e.g. "report" across
        # *_report.py CLIs) is a weak signal; rare tokens (e.g. "cache") win.
        freq = {kw: sum(1 for name, _pl, _p in candidates if kw in name or kw in _pl) for kw in kws}
        for name, path_l, p in candidates:
            score = sum(((3 if kw in name else 0) + (1 if kw in path_l else 0)) / max(1, freq.get(kw, 1)) for kw in kws)
            if score > 0:
                scored.append((score, p))
        scored.sort(key=lambda x: (-x[0], str(x[1])))
        shared = [s for s in (board.get("debate_shared_slices") or []) if isinstance(s, dict)]
        fetched = 0
        for _score, cand in scored[:2]:
            try:
                rel = cand.relative_to(workspace).as_posix()
                if _sensitive_outline_enabled() and _SENSITIVE_OUTLINE_RE.search(rel):
                    label = rel
                    snippet = _outline_single_file(workspace, rel)
                else:
                    label, snippet = smart_router._slice_file_by_spec(cand, rel, "", 1200, root=workspace)
            except OSError:
                continue
            if not str(snippet or "").strip():
                continue
            shared.append({"ref": label, "content": str(snippet)[:600]})
            fetched += 1
        if not fetched:
            if patch:
                board = collab_blackboard.update_blackboard(session_key, patch, base_dir=base_dir)
            return board
        ctx_budget["slices_used"] = int(ctx_budget.get("slices_used") or 0) + fetched
        ctx_budget["chars_used"] = int(ctx_budget.get("chars_used") or 0) + sum(
            len(str(s.get("content") or "")) for s in shared[-fetched:]
        )
        patch.update(
            {
                "debate_context_budget": ctx_budget,
                "debate_shared_slices": shared[-6:],
            }
        )
        board = collab_blackboard.update_blackboard(session_key, patch, base_dir=base_dir)
        return board
    except Exception:
        return board


def _relay_preflight(
    session_key: str, board: dict[str, Any], providers: dict[str, Any], *, base_dir: Path | str | None = None
) -> dict[str, Any]:
    """Cheap 15s PING before the first REAL relay turn of a debate (user idea,
    post-u21): a throttled Gemini account answers even fresh chats with canned
    errors - better to learn that for 1 small call than to burn a 13k prompt +
    retries. Marked once per debate; failure degrades the relay up front."""
    if str(board.get("debate_preflight") or ""):
        return board
    prov = providers.get("web_relay") if isinstance(providers, dict) else None
    rid = str(getattr(prov, "relay_id", "") or "").strip()
    if not rid:
        return collab_blackboard.update_blackboard(session_key, {"debate_preflight": "skipped"}, base_dir=base_dir)
    ok = False
    from .cost_governor import CostGovernor

    gov = CostGovernor(session_key, collab_dir=base_dir)
    try:
        from . import web_relay_client, web_relay_cdp

        # Transport host: make sure the relay browser exists so the PING (and
        # every later relay call) runs in a real browser context (u22 fix).
        # The sidecar and plain-HTTP transports need no browser at all.
        try:
            if web_relay_client._relay_transport_mode() not in ("http", "sidecar"):
                web_relay_cdp.ensure_relay_browser(getattr(prov, "relay_dir", None))
        except Exception:
            pass

        res = None
        ping_prompt = "Reply with exactly one word: PONG"
        for _attempt in range(3):
            dec = gov.check_and_reserve(
                "debate",
                estimated_prompt_chars=len(ping_prompt),
                model="fast",
            )
            if not dec.allowed:
                return collab_blackboard.update_blackboard(
                    session_key,
                    {
                        "debate_preflight": "budget_exhausted",
                        "debate_relay_degraded": True,
                        "debate_status": "budget_exhausted",
                        "debate_outcome_reason": f"cost_governor:{dec.reason}",
                    },
                    base_dir=base_dir,
                )
            res_ok = False
            res_chars = 0
            sent_m = "fast"
            try:
                res = web_relay_client.stream_gemini_turn(
                    prompt=ping_prompt,
                    relay_id=rid,
                    model="fast",
                    effort="low",
                    timeout=40,
                    purpose="preflight",
                    base_dir=getattr(prov, "relay_dir", None),
                )
                summ0 = (res or {}).get("summary") if isinstance(res, dict) else None
                txt0 = str(
                    (res or {}).get("display_text")
                    or (res or {}).get("text")
                    or (summ0 or {}).get("display_text")
                    or (summ0 or {}).get("text")
                    or ""
                ) if isinstance(res, dict) else ""
                res_chars = len(txt0)
                if isinstance(res, dict):
                    sent_m = str(res.get("sent_model") or (summ0 or {}).get("sent_model") or "fast")
                res_ok = bool(txt0) and "pong" in txt0.lower()[:40] and not web_relay_client.is_canned_gemini_error_text(txt0)
            finally:
                gov.commit(
                    dec.reservation_id,
                    phase="debate",
                    prompt_chars=len(ping_prompt),
                    response_chars=res_chars,
                    model=sent_m,
                    ok=res_ok,
                )
            if res_ok:
                break
            # A single transient sidecar restart (reload/crash) must NOT permanently degrade the
            # whole debate - back off briefly and re-probe before giving up.
            if _attempt < 2:
                time.sleep(4)
        summ = (res or {}).get("summary") if isinstance(res, dict) else None
        text = str(
            (res or {}).get("display_text")
            or (res or {}).get("text")
            or (summ or {}).get("display_text")
            or (summ or {}).get("text")
            or ""
        ) if isinstance(res, dict) else ""
        ok = bool(text) and "pong" in text.lower()[:40] and not web_relay_client.is_canned_gemini_error_text(text)
    except Exception:
        ok = False
    patch: dict[str, Any] = {"debate_preflight": "ok" if ok else "failed"}
    if not ok:
        patch["debate_relay_degraded"] = True
    try:
        budget = dict(board.get("debate_budget") or {})
        budget["provider_calls"] = int(budget.get("provider_calls") or 0) + 1
        patch["debate_budget"] = budget
    except (TypeError, ValueError):
        pass
    return collab_blackboard.update_blackboard(session_key, patch, base_dir=base_dir)


def _sync_relay_chat(session_key: str, board: dict[str, Any], providers: dict[str, Any], *, base_dir: Path | str | None = None) -> dict[str, Any]:
    """Protocol v2 transport hygiene: track the relay conversation generation
    and start every NEW debate on a fresh chat. Aged conversations are the
    main cause of slow/timed-out relay turns (user's manual chats are fast
    precisely because they are new)."""
    prov = providers.get("web_relay") if isinstance(providers, dict) else None
    rid = str(getattr(prov, "relay_id", "") or "").strip()
    if not rid:
        return board
    try:
        from . import web_relay_store

        rdir = getattr(prov, "relay_dir", None)
        rel = web_relay_store.load_relay(rid, rdir)
        gen = int(rel.get("generation") or 0)
    except Exception:
        return board
    patch: dict[str, Any] = {}
    prev_gen = int(board.get("debate_relay_gen") or -1)
    if gen != prev_gen:
        patch["debate_relay_gen"] = gen
        patch["debate_ctx_marker"] = {}  # new conversation: delta history invalid
    relay_has_turn = any(
        isinstance(x, dict) and str(x.get("role") or x.get("actor") or "").strip().lower() in ("reviewer", "web_relay")
        for x in (board.get("plan_debate_log") or [])
    )
    if not relay_has_turn and int(board.get("debate_start_gen") or -1) != gen:
        patch["debate_start_gen"] = gen
        eff_gen = gen
        try:
            goal_txt = str(board.get("goal_summary") or board.get("primary_goal") or "")[:1200]
            rel2 = web_relay_store.rotate_relay_session(
                rid,
                summary=f"[fb-debate {session_key}] A new pre-execution plan debate starts now (fresh chat by design). Goal: {goal_txt}",
                reason="debate_start",
                base_dir=rdir,
            )
            if isinstance(rel2, dict):
                eff_gen = int(rel2.get("generation") or gen)
                patch["debate_relay_gen"] = eff_gen
        except Exception:
            pass
        patch["debate_sidecar_session_id"] = f"{rid}:{eff_gen}"
    elif not str(board.get("debate_sidecar_session_id") or "").strip():
        patch["debate_sidecar_session_id"] = f"{rid}:{gen}"
    if patch:
        board = collab_blackboard.update_blackboard(session_key, patch, base_dir=base_dir)
    return board


def _mark_relay_ctx(session_key: str, board: dict[str, Any], *, base_dir: Path | str | None = None) -> dict[str, Any]:
    """Record a deterministic context fingerprint of what the relay chat now
    contains so the next turn can ship a delta instead of the whole world."""
    try:
        fp = _context_fingerprint(board)
        if not fp.get("last_ts") and int(fp.get("log_len") or 0) <= 0:
            return board
        return collab_blackboard.update_blackboard(
            session_key,
            {"debate_ctx_marker": fp, "debate_relay_fresh_chat": False},
            base_dir=base_dir,
        )
    except Exception:
        return board


_SLICE_RANGE_RE = re.compile(r"^(.+?):[lL]?(\d+)\s*-\s*[lL]?(\d+)$")


def _parse_slice_range(ref: str) -> tuple[str, int, int] | None:
    s = str(ref or "").replace("\\", "/").strip()
    m = _SLICE_RANGE_RE.match(s)
    if not m:
        return None
    try:
        a, b = int(m.group(2)), int(m.group(3))
    except ValueError:
        return None
    if a <= 0 or b < a:
        return None
    return m.group(1).strip().lstrip("./"), a, b


def _norm_slice_ref(ref: str) -> str:
    return str(ref or "").replace("\\", "/").strip().lstrip("./")


def _range_covered(req_ref: str, delivered_refs: list[str]) -> bool:
    req_norm = _norm_slice_ref(req_ref)
    if not req_norm:
        return False
    req_rng = _parse_slice_range(req_norm)
    for d in delivered_refs:
        d_norm = _norm_slice_ref(d)
        if not d_norm:
            continue
        if req_norm == d_norm:
            return True
        if req_rng is not None:
            d_rng = _parse_slice_range(d_norm)
            if d_rng is not None and d_rng[0] == req_rng[0] and d_rng[1] <= req_rng[1] and req_rng[2] <= d_rng[2]:
                return True
    return False


def step_debate(
    session_key: str,
    *,
    providers: dict[str, Any] | None = None,
    config: DebateConfig | None = None,
    actor: str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Run one debate step (schedule one actor), record its turn, and apply fuses."""
    cfg = config or debate_config_from_env()
    providers = providers or {}
    board = collab_blackboard.load_blackboard(session_key, base_dir=base_dir)
    budget = init_debate_budget(board, cfg)
    collab_blackboard.update_blackboard(session_key, {"debate_budget": budget}, base_dir=base_dir)
    board["debate_budget"] = budget

    # Mutual exclusion: concurrent jobs (initial plan dispatch + renegotiation)
    # must not schedule duplicate provider turns for the same session.
    holder = uuid.uuid4().hex
    if not collab_blackboard.try_acquire_debate_step_lease(
        session_key, holder, ttl_sec=cfg.step_lease_ttl_sec, base_dir=base_dir
    ):
        board["debate_step_skipped"] = "lease_held"
        return board
    try:
        fuse = check_debate_fuses(board, cfg)
        if fuse:
            return collab_blackboard.update_blackboard(
                session_key,
                {"debate_status": fuse, "debate_outcome_reason": fuse},
                base_dir=base_dir,
            )

        # Zero-hop grounding before round 1: seed shared slices from the goal.
        board = _maybe_prefetch_goal_context(session_key, board, cfg, base_dir=base_dir)
        board = _sync_relay_chat(session_key, board, providers, base_dir=base_dir)
        if "web_relay" in providers and str(board.get("debate_preflight") or "") == "" and not any(
            isinstance(x, dict)
            and str(x.get("role") or x.get("actor") or "").strip().lower() in ("reviewer", "web_relay")
            for x in (board.get("plan_debate_log") or [])
        ):
            board = _relay_preflight(session_key, board, providers, base_dir=base_dir)

        chosen = str(actor or select_next_actor(board, available_actors=set(providers.keys()) | {"main"})).strip().lower()
        if chosen == "helper" and _relay_degraded(list(board.get("plan_debate_log") or [])):
            collab_blackboard.update_blackboard(session_key, {"debate_relay_degraded": True}, base_dir=base_dir)
        elif chosen == "web_relay" and board.get("debate_relay_degraded"):
            collab_blackboard.update_blackboard(session_key, {"debate_relay_degraded": False}, base_dir=base_dir)
        if chosen == "main":
            stances_now = board.get("debate_actor_stance") if isinstance(board.get("debate_actor_stance"), dict) else {}
            main_accepted = (
                str(stances_now.get("main") or "").strip().lower() == "accept"
                or str(board.get("executor_plan_vote") or "").strip().lower() == "agree"
            )
            if main_accepted and collab_blackboard.compute_debate_convergence(dict(board)) != "converged":
                rec = recover_debate_stall(session_key, providers=providers, config=cfg, base_dir=base_dir)
                if rec.get("fused"):
                    return rec["board"]
                if rec.get("recovered") and rec["diagnosis"]["next_actor"] in providers:
                    board = rec["board"]
                    chosen = rec["diagnosis"]["next_actor"]
                else:
                    return rec["board"]
            else:
                prev_status = str(board.get("debate_status") or "")
                park_since = (
                    board.get("waiting_main_since")
                    if (prev_status == "waiting_main" and board.get("waiting_main_since"))
                    else time.time()
                )
                collab_blackboard.update_blackboard(
                    session_key,
                    {
                        "debate_status": "waiting_main",
                        "debate_waiting_for": "main",
                        "waiting_main_since": park_since,
                    },
                    base_dir=base_dir,
                )
                return collab_blackboard.sync_plan_votes_from_stances(session_key, base_dir=base_dir)
        provider = providers.get(chosen)
        if provider is None:
            rec = recover_debate_stall(session_key, providers=providers, config=cfg, base_dir=base_dir)
            if rec.get("fused"):
                return rec["board"]
            if rec.get("recovered") and rec["diagnosis"]["next_actor"] in providers:
                board = rec["board"]
                chosen = rec["diagnosis"]["next_actor"]
                provider = providers.get(chosen)
            if provider is None:
                return collab_blackboard.update_blackboard(
                    session_key,
                    {"debate_last_error": f"no_provider:{chosen}", "debate_status": "waiting_provider", "debate_waiting_for": chosen},
                    base_dir=base_dir,
                )
        prompt = build_debate_prompt(board, chosen)
        if chosen == "web_relay":
            try:
                m_snap = measure_delta_savings(board, chosen)
                prev_m = dict(board.get("debate_delta_metrics") or {})
                turns = int(prev_m.get("turns") or 0) + 1
                delta_turns = int(prev_m.get("delta_turns") or 0) + (1 if m_snap["mode"] == "delta" else 0)
                full_turns = int(prev_m.get("full_turns") or 0) + (1 if m_snap["mode"] == "full" else 0)
                tot_sent = int(prev_m.get("total_sent_chars") or 0) + int(m_snap["prompt_chars"])
                tot_full = int(prev_m.get("total_full_equiv_chars") or 0) + int(m_snap["full_prompt_chars"])
                saved = max(0, tot_full - tot_sent)
                board = collab_blackboard.update_blackboard(
                    session_key,
                    {
                        "debate_delta_metrics": {
                            "turns": turns,
                            "delta_turns": delta_turns,
                            "full_turns": full_turns,
                            "total_sent_chars": tot_sent,
                            "total_full_equiv_chars": tot_full,
                            "avg_chars_before": round(tot_full / turns, 1),
                            "avg_chars_after": round(tot_sent / turns, 1),
                            "saved_chars": saved,
                            "saving_pct": round((saved / tot_full) * 100.0, 1) if tot_full > 0 else 0.0,
                        }
                    },
                    base_dir=base_dir,
                )
            except Exception:
                pass
        from .cost_governor import CostGovernor

        gov = CostGovernor(session_key, collab_dir=base_dir)
        turn_model = str(getattr(provider, "web_model", "") or getattr(provider, "name", "") or chosen)
        dec_turn = gov.check_and_reserve(
            "debate",
            estimated_prompt_chars=len(prompt),
            model=turn_model,
        )
        if not dec_turn.allowed:
            return collab_blackboard.update_blackboard(
                session_key,
                {
                    "debate_status": "budget_exhausted",
                    "debate_outcome_reason": f"cost_governor:{dec_turn.reason}",
                    "debate_waiting_for": "",
                    "plan_consensus": "rejected",
                    "approved_plan_hash": "",
                },
                base_dir=base_dir,
            )
        try:
            result = provider.run_turn(prompt, actor=chosen, packet={"session_key": session_key, "board": board})
        finally:
            _smeta0 = getattr(locals().get("result", None), "session_meta", None) or {}
            _t0 = getattr(locals().get("result", None), "turn", None)
            _rc0 = len(json.dumps(_t0, ensure_ascii=False)) if isinstance(_t0, dict) else 0
            gov.commit(
                dec_turn.reservation_id,
                phase="debate",
                prompt_chars=len(prompt),
                response_chars=_rc0,
                model=str(_smeta0.get("sent_model") or turn_model),
                ok=bool(getattr(locals().get("result", None), "ok", False)),
            )
        # Local context broker: fulfill web_relay need_context requests with
        # bounded, secret-redacted workspace slices (reuses the legacy
        # NEEDS_CONTEXT machinery), within a per-debate read budget. When the
        # budget is exhausted or a path is unresolvable, the need_context turn
        # is recorded as-is and the scheduler routes local verification to
        # Helper (capability-aware fallback).
        ctx_hops = 0
        ctx_budget_init = dict(board.get("debate_context_budget") or {})
        delivered_refs: list[str] = []
        for _r in list(ctx_budget_init.get("delivered_refs") or []):
            _rs = _norm_slice_ref(str(_r or ""))
            if _rs and _rs not in delivered_refs:
                delivered_refs.append(_rs)
        for _sl in list(board.get("debate_shared_slices") or []):
            if isinstance(_sl, dict):
                _rs = _norm_slice_ref(str(_sl.get("ref") or ""))
                if _rs and _rs not in delivered_refs:
                    delivered_refs.append(_rs)
        seen_ctx: set[str] = set(delivered_refs)
        seen_reqs: set[str] = set()
        while (
            chosen == "web_relay"
            and getattr(result, "ok", False)
            and isinstance(getattr(result, "turn", None), dict)
            and str(result.turn.get("stance") or "").strip().lower() == "need_context"
            and ctx_hops < max(0, int(cfg.context_max_hops))
        ):
            req_turn = result.turn
            req_text = _extract_context_requests(req_turn)
            if not req_text:
                break  # no path-validated target: record + let scheduler route to Helper
            req_sig = " ".join(req_text.split()).lower()[:400]
            if req_sig in seen_reqs:
                break  # identical re-request: no new context to deliver
            seen_reqs.add(req_sig)
            ws_raw = str(board.get("workspace_cwd") or "").strip()
            workspace = Path(ws_raw) if ws_raw else None
            ctx_budget = dict(board.get("debate_context_budget") or {})
            used_chars = int(ctx_budget.get("chars_used") or 0)
            used_slices = int(ctx_budget.get("slices_used") or 0)
            rem_chars = int(cfg.context_max_chars) - used_chars
            rem_slices = int(cfg.context_max_slices) - used_slices
            if (
                workspace is None
                or not workspace.is_dir()
                or rem_chars <= 0
                or rem_slices <= 0
            ):
                break
            hop_cap = min(4096, rem_chars)
            from . import smart_router

            # Sensitive-module policy: auth/relay files return structure only.
            _lines = [ln.strip() for ln in str(req_text or "").splitlines() if ln.strip()]
            special_blocks: list[str] = []
            file_lines: list[str] = []
            for ln in _lines:
                _tgt = ln.replace("NEEDS_CONTEXT:", "").strip()
                if re.match(r"(?i)^(GLOB|GIT|LEDGER|BOARD|PYTEST):", _tgt):
                    blk = _fulfill_special_target(session_key, board, workspace, _tgt, base_dir=base_dir)
                    if blk:
                        special_blocks.append(blk)
                elif not _range_covered(_tgt, delivered_refs):
                    file_lines.append(ln)
            _lines = file_lines
            sens_lines = [ln for ln in _lines if _sensitive_outline_enabled() and _SENSITIVE_OUTLINE_RE.search(ln)] if _lines else []
            norm_lines = [ln for ln in _lines if ln not in sens_lines]
            outline_parts: list[str] = []
            for ln in sens_lines[:3]:
                outline_parts.append(_outline_single_file(workspace, ln.replace("NEEDS_CONTEXT:", "").strip()))
            ctx_block, files_added, eff_hints = "", [], []
            if norm_lines:
                ctx_block, files_added, eff_hints, _ = smart_router.resolve_needs_context_with_helper(
                    "\n".join(norm_lines),
                    None,
                    cwd=workspace,
                    purpose="plan",
                    seen_ctx=seen_ctx,
                    max_files=max(1, min(3, rem_slices)),
                    max_file_bytes=min(3072, hop_cap),
                    max_total_bytes=hop_cap,
                )
                seen_ctx.update(eff_hints)
                seen_ctx.update(files_added)
            combined = "\n".join(
                x
                for x in (
                    ("\n".join(special_blocks) if special_blocks else ""),
                    ("\n".join(outline_parts) if outline_parts else ""),
                    str(ctx_block or ""),
                )
                if x
            )
            # Hard per-hop cap: strictly respect remaining per-debate budget
            # including any truncation notice so a single hop never overshoots.
            if len(combined) > hop_cap:
                trunc_note = "\n[truncated - request a narrower range if needed]"
                if hop_cap > len(trunc_note):
                    combined = combined[: hop_cap - len(trunc_note)] + trunc_note
                else:
                    combined = combined[:hop_cap]
            if not combined:
                break
            ctx_block = combined
            # Record the request turn for transcript transparency, then continue
            # the same actor with the slices appended.
            board = collab_blackboard.record_debate_turn(session_key, req_turn, base_dir=base_dir)
            ctx_budget["chars_used"] = used_chars + len(ctx_block)
            ctx_budget["slices_used"] = used_slices + max(1, len(files_added))
            for _dr in [*eff_hints, *files_added]:
                _drs = _norm_slice_ref(str(_dr or ""))
                if _drs and _drs not in delivered_refs:
                    delivered_refs.append(_drs)
            first_ref = str(req_text.splitlines()[0].replace("NEEDS_CONTEXT:", "").strip())[:120]
            _frs = _norm_slice_ref(first_ref)
            if _frs and _frs not in delivered_refs and not re.match(r"(?i)^(GLOB|GIT|LEDGER|BOARD|PYTEST):", _frs):
                delivered_refs.append(_frs)
            ctx_budget["delivered_refs"] = delivered_refs[-48:]
            # Shared ground truth: every actor's Debate Packet now carries the
            # fetched slices, so others verify instead of re-requesting.
            shared = [
                s for s in (board.get("debate_shared_slices") or []) if isinstance(s, dict)
            ]
            first_ref = str(req_text.splitlines()[0].replace("NEEDS_CONTEXT:", "").strip())[:120]
            shared.append({"ref": first_ref, "content": str(ctx_block)[:600]})
            board = collab_blackboard.update_blackboard(
                session_key,
                {
                    "debate_context_budget": ctx_budget,
                    "debate_shared_slices": shared[-6:],
                },
                base_dir=base_dir,
            )
            ctx_hops += 1
            # Renew the step lease: context hops can outlast the original TTL.
            collab_blackboard.try_acquire_debate_step_lease(
                session_key, holder, ttl_sec=cfg.step_lease_ttl_sec, base_dir=base_dir
            )
            prompt = (
                f"[Local Context Broker hop {ctx_hops}/{int(cfg.context_max_hops)} "
                f"| plan_hash={str(board.get('plan_hash') or 'n/a')}]\n"
                "Your earlier turns and the previously delivered slices are already in this chat - do NOT restate or re-request them.\n"
                "Newly delivered slices:\n"
                + ctx_block
                + "\n"
                + _phase_move_hint(board)
                + "\nReply with your substantive DebateTurn JSON now. For stance propose/revise you MUST include at "
                "least one reasoning item AND a verification object (commands+expected), otherwise the turn is rejected. "
                "Keep it compact: summary <=300 chars, reasoning 1-2 items, evidence refs only for what these slices prove; "
                "only emit another need_context if a listed target above was NOT delivered. "
                'Shape: {"schema":"fb.debate.turn.v1","actor":"web_relay","stance":"propose|revise|counter|accept",'
                '"plan_hash":"...","summary":"...","reasoning":["..."],"evidence":[],"responses":[],'
                '"verification":{"commands":["python -m pytest -q"],"expected":["..."]},"confidence":0.0}'
            )
            dec_hop = gov.check_and_reserve(
                "debate",
                estimated_prompt_chars=len(prompt),
                model=turn_model,
            )
            if not dec_hop.allowed:
                break
            try:
                result = provider.run_turn(prompt, actor=chosen, packet={"session_key": session_key, "board": board})
            finally:
                _smeta_h = getattr(locals().get("result", None), "session_meta", None) or {}
                _th = getattr(locals().get("result", None), "turn", None)
                _rch = len(json.dumps(_th, ensure_ascii=False)) if isinstance(_th, dict) else 0
                gov.commit(
                    dec_hop.reservation_id,
                    phase="debate",
                    prompt_chars=len(prompt),
                    response_chars=_rch,
                    model=str(_smeta_h.get("sent_model") or turn_model),
                    ok=bool(getattr(locals().get("result", None), "ok", False)),
                )
        if not getattr(result, "ok", False) or not getattr(result, "turn", None):
            err = str(getattr(result, "error", "") or "provider_error")
            turn = _abstain_turn(board, chosen, err)
        else:
            turn = result.turn
            if not turn.get("plan_hash"):
                turn["plan_hash"] = str(board.get("plan_hash") or "")
        board = collab_blackboard.record_debate_turn(session_key, turn, base_dir=base_dir)
        if chosen == "web_relay" and getattr(result, "ok", False) and getattr(result, "turn", None):
            smeta = getattr(result, "session_meta", None) or {}
            new_cid = str(smeta.get("gemini_cid") or "").strip()
            prev_cid = str(board.get("debate_gemini_cid") or "").strip()
            fresh_chat = bool(smeta.get("rollover")) or (bool(prev_cid) and bool(new_cid) and new_cid != prev_cid)
            if new_cid and new_cid != prev_cid:
                board = collab_blackboard.update_blackboard(
                    session_key, {"debate_gemini_cid": new_cid}, base_dir=base_dir
                )
            if fresh_chat:
                board = collab_blackboard.update_blackboard(
                    session_key,
                    {"debate_ctx_marker": {}, "debate_relay_fresh_chat": True},
                    base_dir=base_dir,
                )
            else:
                # The relay chat now contains everything up to this turn: arm the
                # delta mode for the next relay turn (Protocol v2).
                board = _mark_relay_ctx(session_key, board, base_dir=base_dir)
        fuse = check_debate_fuses(board, cfg)
        if fuse:
            board = collab_blackboard.update_blackboard(
                session_key,
                {"debate_status": fuse, "debate_outcome_reason": fuse},
                base_dir=base_dir,
            )
        if (
            str(board.get("debate_status") or "") in ("converged", "waiting_main")
            and not str(board.get("debate_main_memo") or "").strip()
        ):
            board = _generate_main_memo(session_key, board, base_dir=base_dir)
        board = collab_blackboard.sync_plan_votes_from_stances(session_key, base_dir=base_dir)
        return board
    finally:
        collab_blackboard.release_debate_step_lease(session_key, holder, base_dir=base_dir)


def _generate_main_memo(session_key: str, board: dict[str, Any], *, base_dir: Path | str | None = None) -> dict[str, Any]:
    """One cheap native Helper call: crystallize the debate into a handoff memo.

    Content-only (never rules): the memo + focus hint are advisory text rendered
    into the Main IDE execution brief. Any failure silently skips the memo.
    """
    try:
        from . import smart_router, state_store

        try:
            mitm_dir = state_store.resolve_mitm_dir()
        except Exception:
            mitm_dir = None
        if mitm_dir is None:
            return board
        brief = collab_blackboard.format_execution_brief(board, max_chars=1400)
        log_txt = collab_blackboard.format_plan_debate_log(board, max_entries=6)
        prompt = (
            "You are the Helper writing a handoff for the Main IDE executor who did NOT follow this debate.\n"
            f"Execution brief:\n{brief}\n\nRecent debate log:\n{log_txt}\n\n"
            'Reply ONLY JSON {"memo":"<=320 chars: key design decisions already settled by Web Relay so the executor can apply directly without re-thinking",'
            '"focus":"<=140 chars: the single most likely weak point the executor should watch during implementation, or none"}.'
        )
        from .cost_governor import CostGovernor

        memo_model = getattr(smart_router, "DEFAULT_HELPER_CONTEXT_MODEL", "gemini-3.5-flash-lite")
        gov = CostGovernor(session_key, collab_dir=base_dir)
        dec_memo = gov.check_and_reserve("debate", estimated_prompt_chars=len(prompt), model=memo_model)
        if not dec_memo.allowed:
            return board
        try:
            res = smart_router.call_helper_llm_json(
                prompt,
                mitm_dir=mitm_dir,
                timeout_sec=8.0,
                helper_model=memo_model,
                max_tokens=512,
                response_schema=None,
            )
        finally:
            _rcm = len(json.dumps(locals().get("res", None), ensure_ascii=False)) if isinstance(locals().get("res", None), dict) else 0
            gov.commit(
                dec_memo.reservation_id,
                phase="debate",
                prompt_chars=len(prompt),
                response_chars=_rcm,
                model=memo_model,
                ok=isinstance(locals().get("res", None), dict),
            )
        if not isinstance(res, dict):
            try:
                collab_blackboard.update_blackboard(session_key, {"debate_memo_error": "helper_no_json"}, base_dir=base_dir)
            except Exception:
                pass
            return board
        memo = str(res.get("memo") or "").strip()[:400]
        focus = str(res.get("focus") or "").strip()[:180]
        if not memo:
            try:
                collab_blackboard.update_blackboard(session_key, {"debate_memo_error": "helper_empty_memo"}, base_dir=base_dir)
            except Exception:
                pass
            return board
        patch: dict[str, Any] = {"debate_main_memo": memo, "debate_memo_error": ""}
        if focus and focus.lower() != "none":
            patch["debate_main_focus"] = focus
        return collab_blackboard.update_blackboard(session_key, patch, base_dir=base_dir)
    except Exception as exc:
        try:
            collab_blackboard.update_blackboard(session_key, {"debate_memo_error": type(exc).__name__[:60]}, base_dir=base_dir)
        except Exception:
            pass
        return board


def run_debate_loop(
    session_key: str,
    *,
    providers: dict[str, Any] | None = None,
    config: DebateConfig | None = None,
    max_steps: int | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Drive the debate until convergence, a fuse triggers, or Main gets the floor."""
    cfg = config or debate_config_from_env()
    steps = max(1, int(max_steps if max_steps is not None else cfg.max_steps))
    board = collab_blackboard.load_blackboard(session_key, base_dir=base_dir)
    for _ in range(steps):
        board = step_debate(session_key, providers=providers, config=cfg, base_dir=base_dir)
        if str(board.get("debate_step_skipped") or "") == "lease_held":
            # Another process owns the debate for this session; do not spin.
            break
        status = str(board.get("debate_status") or "")
        if status == "waiting_main":
            avail = (set(providers.keys()) | {"main"}) if providers is not None else None
            diag = diagnose_debate_stall(board, config=cfg, available_actors=avail)
            if diag.get("stalled") and diag.get("recovery_action") in ("reroute", "fuse"):
                rec = recover_debate_stall(session_key, providers=providers, config=cfg, base_dir=base_dir)
                board = rec["board"]
                if rec.get("recovered"):
                    continue
                break
        if status in ("converged", "waiting_main", "waiting_provider", "deadlocked", "no_progress", "budget_exhausted", "escalated"):
            break
    return board
