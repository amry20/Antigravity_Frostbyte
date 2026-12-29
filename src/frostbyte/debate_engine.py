"""Deterministic multi-round debate engine for FrostByte Thinking Engineers.

FrostByte (this module) owns the state machine, scheduling, reducer hand-off, and
termination fuses. Providers are one-shot; Main IDE turns are requested via the
hook/CLI (`debate_status=waiting_main`), never executed here.
"""

from __future__ import annotations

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


def architecture_mode() -> str:
    return collab_blackboard.architecture_mode()


def collaboration_enabled() -> bool:
    return collab_blackboard.collaboration_enabled()


# Shared output contract, ported verbatim from the benchmark arm C that
# won v14-v16 (scripts/bench_quality_live.py CONTRACT). Plan and verifier
# use the SAME contract; v13's B-only rubric instructions were unfair
# and must never return.
DECISION_CONTRACT = (
    "Reply with exactly these sections, <=350 words total (standalone; no meta-language "
    "about hypotheses, independent reads, rejected files, or Evidence headers):\n"
    "ROOT CAUSE: ...\n"
    "EVIDENCE: `path:line` (never `Symbol@L`) + symbol/behavior discriminating hypotheses\n"
    "DECISION: concrete minimal change (exact function, constant, lock, or snippet)\n"
    "RISKS: concurrency, backward-compatibility, or edge-case failures\n"
    "VERIFY: one targeted `pytest <test_file> -k <pattern>` command (never bare pytest) + expected\n"
)


def build_plan_prompt(goal: str, evidence: str) -> str:
    """Architecture C step 1: one plan, purely from full evidence.

    No blind read is injected (blind anchoring was proven harmful in
    v8/v9); evidence is the compact repo map plus keyword slices.
    """
    return (
        "You are a senior engineer working alone. Produce the best decision you can.\n"
        + DECISION_CONTRACT
        + f"\nGoal: {goal}\n\nEvidence:\n{evidence}\n"
    )


_VERIFIER_EV_CAP = 3600
_VERIFIER_CHUNK_SPLIT_RE = re.compile(r"(?=^--- |\n--- )")
_VERIFIER_PY_PATH_RE = re.compile(r"[\w./\\-]+\.py\b")


def _compact_verifier_evidence(evidence: str, plan: str, *, max_chars: int = _VERIFIER_EV_CAP) -> str:
    """Keep Repo map intact, byte-per-byte dedupe chunks, order matched-first."""
    if not evidence or max_chars <= 0:
        return ""
    if "\n--- " not in evidence and not evidence.lstrip().startswith("--- "):
        return evidence[:max_chars]
    if evidence.lstrip().startswith("--- "):
        repo_map = ""
        chunk_region = evidence
    else:
        repo_map, rest = evidence.split("\n--- ", 1)
        repo_map = repo_map.rstrip()
        chunk_region = "--- " + rest
    raw_chunks = [p.lstrip("\n") for p in _VERIFIER_CHUNK_SPLIT_RE.split(chunk_region) if p.lstrip().startswith("--- ")]
    if not raw_chunks:
        return evidence[:max_chars]
    seen: set[str] = set()
    uniq: list[str] = []
    for ch in raw_chunks:
        if ch not in seen:
            seen.add(ch)
            cleaned = "\n".join(ln.rstrip() for ln in ch.splitlines())
            cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
            uniq.append(cleaned)
    cited = {m.group(0).replace("\\", "/").lower() for m in _VERIFIER_PY_PATH_RE.finditer(plan or "")}
    cited_names = {c.rsplit("/", 1)[-1] for c in cited}
    matched, fallback = [], []
    for ch in uniq:
        header = ch.splitlines()[0].replace("\\", "/").lower()
        if cited and (any(c in header for c in cited) or any(n in header for n in cited_names)):
            matched.append(ch)
        else:
            fallback.append(ch)
    parts: list[str] = []
    used = 0
    if repo_map:
        parts.append(repo_map)
        used = len(repo_map)
    for ch in matched + fallback:
        sep = "\n\n" if parts else ""
        if used + len(sep) + len(ch) > max_chars:
            if not parts:
                return ch[:max_chars]
            continue
        parts.append(ch)
        used += len(sep) + len(ch)
    return "\n\n".join(parts)[:max_chars]


def build_verifier_prompt(goal: str, evidence: str, plan: str) -> str:
    """Architecture C step 2: evidence-backed verifier (DECISION_CONTRACT intact).

    Keeps DECISION_CONTRACT verbatim (`path:line (never Symbol@L)`), trims
    only preamble (-97 chars), deduplicates/orders evidence matched-first
    with Repo map intact (<=3600 chars), and outputs the corrected final
    decision only.
    """
    ev = _compact_verifier_evidence(evidence, plan, max_chars=_VERIFIER_EV_CAP)
    return (
        "Verifier: check file:line, assumptions, risks, verify cmd vs Evidence. "
        "Output CORRECTED final decision only.\n"
        + DECISION_CONTRACT
        + f"\nGoal: {goal}\n\nPlan:\n{plan[:3000]}\n\nEvidence:\n{ev}\n"
    )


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


def _challenger_degraded(log: list[Any]) -> bool:
    """True when the challenger cannot carry the debate: >=2 consecutive
    provider-error failures, OR >=4 challenger turns that never produced a
    propose/revise (thrashing while the plan hangs). Legacy log entries
    (role "reviewer" / actor alias) count via _log_actor()."""
    streak = 0
    turns = 0
    proposed = False
    for item in log:
        if not isinstance(item, dict) or _log_actor(item) != "challenger":
            continue
        turns += 1
        if str(item.get("stance") or "").strip().lower() in ("propose", "revise"):
            proposed = True
    if turns >= 4 and not proposed:
        return True
    for item in reversed(log):
        if not isinstance(item, dict) or _log_actor(item) != "challenger":
            continue
        stance = str(item.get("stance") or "").strip().lower()
        note = str(item.get("note") or "")
        if stance == "abstain" and note.startswith("provider_error"):
            streak += 1
        else:
            break
    return streak >= 2


def _broker_recent_log(board: dict[str, Any], *, max_entries: int = 6) -> str:
    """Compact debate-log headers for a broker hop prompt.

    The hop prompt is stateless, so it needs continuity (who said what,
    stance, plan hash) - but NOT the full reasoning/what_if narrative.
    Echoing that prose back wastes tokens and lets narrative words from a
    need_context turn masquerade as context targets; the delivered slices
    below are the ground truth for this hop.
    """
    raw = board.get("plan_debate_log") if isinstance(board, dict) else None
    if not isinstance(raw, list) or not raw:
        return ""
    lines: list[str] = []
    for item in [x for x in raw[-max(1, int(max_entries)):] if isinstance(x, dict)]:
        actor = _log_actor(item) or str(item.get("role") or "?").strip() or "?"
        stance = str(item.get("stance") or item.get("vote") or "pending").strip()
        note = " ".join(str(item.get("note") or item.get("summary") or "").split())[:200]
        ph = str(item.get("plan_hash") or "").strip()[:8]
        line = f"- [R{int(item.get('round') or 0)}] {actor} ({stance}" + (f", hash={ph}" if ph else "") + ")"
        if note:
            line += f": {note}"
        lines.append(line)
    return "\n".join(lines)


def _log_actor(item: dict[str, Any]) -> str:
    """Canonical actor for a debate-log entry, tolerating legacy names.

    Entries carry role ("reviewer"/"helper"/"executor") and sometimes actor;
    pre-removal boards used the legacy challenger name, mapped by
    collab_blackboard's alias table.
    """
    actor = collab_blackboard._normalize_debate_actor(item.get("actor"))
    if actor in collab_blackboard.DEBATE_ACTORS:
        return actor
    return collab_blackboard._ROLE_TO_ACTOR.get(
        str(item.get("role") or "").strip().lower(), ""
    )


def _actor_is_exhausted(
    board: dict[str, Any],
    actor: str,
    *,
    available_actors: set[str] | None = None,
) -> bool:
    """True when *actor* has no usable turns left (unavailable or error-streaked)."""
    a = collab_blackboard._normalize_debate_actor(actor)
    if not a:
        return True
    if available_actors is not None and a not in {
        collab_blackboard._normalize_debate_actor(x) for x in available_actors
    }:
        return True
    if a == "challenger":
        log = list(board.get("plan_debate_log") or [])
        return (
            _challenger_degraded(log)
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
    """Pick the next actor; degrade to local actors while the challenger is failing."""
    if available_actors is not None:
        available_actors = {
            collab_blackboard._normalize_debate_actor(a) for a in available_actors
        }
    choice = _select_next_actor_raw(board, available_actors=available_actors)
    if choice == "challenger" and not collaboration_enabled():
        # Architecture C: the plan comes first, purely from evidence.
        # The flash actor only ever verifies an existing plan; it never
        # blind-reads, proposes, or attacks before a plan exists.
        _log = board.get("plan_debate_log") or []
        _has_plan = any(
            isinstance(x, dict)
            and str(x.get("stance") or "") in ("propose", "revise", "accept", "counter", "reject")
            for x in _log
        ) or bool(
            str(board.get("plan_hash") or "").strip()
            or str(board.get("approved_plan_hash") or "").strip()
            or board.get("executor_plan")
            or board.get("last_audit_plan")
        )
        if not _has_plan:
            return "main"
    if (
        choice == "challenger"
        and collab_blackboard.plan_author(board) == "main"
        and int(board.get("debate_challenge_rounds") or 0) >= collab_blackboard.max_challenge_rounds()
    ):
        # Bounded challenger: its window/budget is spent; the executor proceeds
        # with the dissent recorded instead of looping remote rounds forever.
        return "main"
    if choice == "challenger":
        helper_avail = available_actors is None or ("helper" in available_actors)
        log = list(board.get("plan_debate_log") or [])
        degraded = _challenger_degraded(log)
        if helper_avail and degraded and not _actor_is_exhausted(board, "helper", available_actors=available_actors):
            # u21 fix: hand the floor to Helper ONCE (to author the plan); after
            # Helper has spoken, a degraded challenger's turns go to Main instead of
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
        if not _actor_is_exhausted(board, "challenger", available_actors=available_actors):
            return "challenger"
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
    # Quality Mode: one independent challenger read BEFORE the executor's plan exists,
    # so the first proposal is not the anchor for everyone else. Runs once.
    if (
        collab_blackboard.quality_mode()
        and collaboration_enabled()
        and collab_blackboard.plan_author(board) != "main"
        and not board.get("blind_analysis")
        and not any(
            isinstance(item, dict)
            and _log_actor(item) == "challenger"
            and str(item.get("stance") or "").strip().lower() in ("verify", "abstain")
            for item in log
        )
    ):
        return "challenger"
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
        tgt = collab_blackboard._normalize_debate_actor(open_blockers[-1].get("target_actor"))
        if tgt in ("helper", "challenger", "main"):
            if tgt == "helper" and not helper_avail:
                pass
            else:
                return tgt
        raised_by = collab_blackboard._normalize_debate_actor(open_blockers[-1].get("raised_by"))
        if raised_by == "challenger":
            if (
                not (
                    os.environ.get("FROSTBYTE_QM_HELPER_RETRIEVAL_ONLY", "1") != "0"
                    and collab_blackboard.quality_mode()
                )
                and helper_avail
                and str(board.get("helper_plan_vote") or "pending").strip().lower() != "agree"
            ):
                return "helper"
            return "main"
        return "challenger"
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

        weak = [a for a in ("challenger", "helper", "main") if str(stances.get(a) or "").strip().lower() not in ("accept", "propose", "revise") or _conf(a) < min_conf]
        if weak:
            if "helper" in weak and not helper_avail:
                weak = [a for a in weak if a != "helper"]
            if weak:
                return min(weak, key=_conf)
    # Unfulfilled need_context from the challenger (read budget exhausted
    # or unresolvable path): local verification belongs to Helper, not another
    # challenger round.
    last_entry = log[-1] if log else None
    if (
        isinstance(last_entry, dict)
        and _log_actor(last_entry) == "challenger"
        and str(last_entry.get("stance") or "").strip().lower() == "need_context"
    ):
        return "helper" if helper_avail else "main"
    # All objections resolved but the reviewer vote is still a stale `object`
    # (e.g. the executor requested a re-vote): give Challenger the floor to
    # re-vote instead of bouncing back to Main, which stalls the revision round.
    if str(board.get("reviewer_plan_vote") or "").strip().lower() == "object":
        return "challenger"
    # One independent CHALLENGER turn after each Challenger proposal/revision,
    # before helper fact-check or Main sign-off (design §5.1 step 2). Challenger
    # first red-teams its OWN proposal (adds objections/what_if_risks), then
    # accepts; helper/main engage afterward. This self-challenger step is intended.
    last_entry = log[-1] if log else None
    if isinstance(last_entry, dict) and _log_actor(last_entry) == "challenger":
        last_stance = str(last_entry.get("stance") or "").strip().lower()
        if last_stance == "propose" or (
            last_stance == "revise" and int(board.get("debate_objections_raised") or 0) < 1
        ):
            return "challenger"
    # If a non-challenger actor proposed/revised last, give challenger a CHALLENGER turn before helper/main.
    last_proposer = ""
    for item in reversed(log):
        if isinstance(item, dict) and str(item.get("stance") or "") in ("propose", "revise"):
            last_proposer = _log_actor(item)
            break
    if (
        last_proposer
        and last_proposer != "challenger"
        and str(stances.get("challenger") or "").strip().lower() not in ("accept", "counter", "reject")
    ):
        return "challenger"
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
            if not _actor_is_exhausted(board, "challenger", available_actors=available_actors):
                return "challenger"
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
            for a in ("challenger", "helper", "main"):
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
                a for a in ("challenger", "helper", "main")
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
            for a in ("helper", "challenger", "main"):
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
        return "challenger"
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
                _last_prop = _log_actor(item)
                break
        if _last_prop in ("challenger", "helper", "main"):
            if _last_prop == "helper" and not helper_avail:
                return "challenger"
            return _last_prop
        return "challenger"
    # Plan present, no objections, main hasn't accepted -> Main gets the floor.
    if str(stances.get("main") or "").strip().lower() != "accept":
        return "main"
    # Main already accepted, but another actor still owes a vote -> never park on Main.
    # Quality Mode: helper is retrieval-only (not a signatory); rollback via
    # FROSTBYTE_QM_HELPER_RETRIEVAL_ONLY=0.
    if (
        not (
            os.environ.get("FROSTBYTE_QM_HELPER_RETRIEVAL_ONLY", "1") != "0"
            and collab_blackboard.quality_mode()
        )
        and helper_avail
        and not _actor_is_exhausted(board, "helper", available_actors=available_actors)
    ):
        if str(board.get("helper_plan_vote") or "pending").strip().lower() != "agree":
            return "helper"
    if not _actor_is_exhausted(board, "challenger", available_actors=available_actors):
        if str(board.get("reviewer_plan_vote") or "pending").strip().lower() != "agree":
            return "challenger"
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


def blind_plan_disagreement(blind: str, plan: str, evidence: str = "") -> dict[str, Any]:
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
    evidence_files = {c.rsplit(":", 1)[0].rsplit("/", 1)[-1] for c in evidence_citations(evidence)} if evidence else set()
    new_files = sorted(plan_files - blind_files - evidence_files)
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
    """Quality Mode: the challenger's independent read, taken before any plan exists.

    No debate log, no packet, no other actor's plan: only the goal and the repo
    map. This is the anti-anchoring baseline the later plan is compared against.
    """
    goal = str(board.get("goal_summary") or board.get("primary_goal") or "").strip()
    repo_map = str(board.get("debate_repo_map") or "").strip()[:4000]  # round 11: slim blind
    return (
        "You are the Challenger ARCHITECT doing an INDEPENDENT first read.\n"
        "You have NOT seen any other engineer's plan, and you must not assume one exists.\n"
        "Before anything else, give your own diagnosis: the 3 most likely failure modes or root "
        "causes for the goal, what evidence would confirm or falsify each, and the smallest change "
        "you would make. Be concrete and cite paths from the Repo Map only; if you need to read a "
        "file, use NEEDS_CONTEXT with an explicit range.\n"
        'Reply ONLY with one fb.debate.turn.v1 JSON: {"schema":"fb.debate.turn.v1",'
        '"actor":"challenger","stance":"verify","plan_hash":"blind-v1","summary":"...",'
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
        actor == "challenger"
        and collab_blackboard.quality_mode()
        and collaboration_enabled()
        and not board.get("blind_analysis")
        and collab_blackboard.plan_author(board) != "main"
    ):
        return _build_blind_prompt(board)
    goal = str(board.get("goal_summary") or board.get("primary_goal") or "").strip()
    plan_text = ""
    plan_from_recent_log = False
    log = board.get("plan_debate_log") or []
    max_log_entries = 6 if actor == "challenger" else 12
    for idx in range(len(log) - 1, -1, -1):
        item = log[idx]
        if isinstance(item, dict) and str(item.get("stance") or "") in ("propose", "revise"):
            plan_text = str(item.get("note") or "")
            plan_from_recent_log = idx >= max(0, len(log) - max_log_entries)
            break
    if not plan_text and isinstance(board.get("last_audit_plan"), dict):
        plan_text = str(board.get("last_audit_plan", {}).get("text") or "")
    # Challenger prompts stay lean: fewer history entries to cut latency;
    # the packet + recent log carry the state (providers are one-shot).
    debate_ctx = collab_blackboard.format_plan_debate_log(
        board, max_entries=max_log_entries
    )
    packet = collab_blackboard.format_debate_packet(board)
    repo_map = str(board.get("debate_repo_map") or "").strip()
    if actor == "challenger":
        open_blockers = _open_blockers(board)
        executor_owns_plan = collab_blackboard.plan_author(board) == "main"
        has_proposal = any(
            isinstance(x, dict) and str(x.get("stance") or "") in ("propose", "revise") for x in log
        )
        if executor_owns_plan or (has_proposal and not collaboration_enabled()):
            # Architecture C (default): the flash actor is an evidence-based
            # VERIFIER of the existing plan, whoever authored it. The legacy
            # aggressive adversary only returns in collaboration mode with
            # FROSTBYTE_VERIFIER_CHALLENGER=0.
            _verifier_env = os.environ.get("FROSTBYTE_VERIFIER_CHALLENGER")
            _use_verifier = (
                True
                if not collaboration_enabled()
                else (
                    collab_blackboard.quality_mode()
                    if (_verifier_env is None or not _verifier_env.strip())
                    else _verifier_env.strip().lower() not in ("0", "false", "off", "no")
                )
            )
            if _use_verifier:
                challenger_role_line = (
                    "Challenger VERIFIER (Quality Mode): verify claims against seen file:line evidence — "
                    "flag wrong file:line, unstated assumptions, missing risks, or unrunnable verification via "
                    "objections[] (with seen file:line evidence_ref + requested_change + falsifiable check; no "
                    "replacement proposed_changes). Do not attack sound decisions generally or expand scope; emit "
                    "stance='accept' when evidence supports the plan. Unproven runtime claims stay open until "
                    "executed or accepted_risk."
                )
            else:
                _qm_prefix = (
                    "Challenger ARCHITECT + ADVERSARY (Quality Mode): find flaws a single model misses, never agree politely. "
                    if collab_blackboard.quality_mode()
                    else ""
                )
                challenger_role_line = (
                    _qm_prefix
                    + "Main IDE owns the plan & repo access. Raise concrete failures/assumptions/missing tests via "
                    "objections[] (with seen file:line evidence_ref + requested_change + falsifiable check; no replacement "
                    "proposed_changes), or emit stance='accept'. Unproven runtime claims stay open until executed or "
                    "accepted_risk. Groundless counter/reject is noise."
                )
        elif not has_proposal:
            # Role must not flip while the actor is still gathering context:
            # until a proposal EXISTS on the board this turn is PROPOSER work
            # (u18: need_context hops were being answered with a CHALLENGER
            # wrapper, so nobody ever proposed).
            challenger_role_line = (
                "You are the Challenger PROPOSER. Emit stance='propose' with proposed_changes, assumptions, "
                "trade-offs, and verification.commands/expected. Grounded-first: use Repo Map below; fetch unseen "
                "files via need_context BEFORE proposing. Cite seen file:line evidence; put anything unseen in "
                "unverified_claims (never assert from memory)."
            )
        elif open_blockers:
            challenger_role_line = (
                "Challenger REVISER: resolve every open blocker/major via responses[] "
                "(objection_id, disposition, rationale, evidence_refs) with stance='revise'|'counter'."
            )
        else:
            challenger_role_line = (
                "Challenger ADVERSARY: critique assumptions/edge cases/tests with evidence; emit "
                "stance='counter'+objections[] or 'accept' noting risks."
            )
    else:
        challenger_role_line = ""
    role_line = {
        "challenger": challenger_role_line,
        "helper": (
            "Helper (RETRIEVER & Fact Checker, Quality Mode): fetch exact slices, verify claims (verified=true/false), "
            "counter with evidence if wrong; never sign off or raise others' confidence."
            if collab_blackboard.quality_mode()
            else (
                "Helper (Fact Checker): verify cited file:line slices against repo/tests (verified=true/false); "
                "emit stance='accept' if clear, or 'counter'+objections[] with evidence."
            )
        ),
        "main": (
            "Main IDE (Lead Engineer): give independent reasoning+evidence, answer every open objection ID, "
            "then accept or counter/revise."
        ),
    }.get(actor, "You are a debate actor.")
    if actor == "helper" and _open_blockers(board):
        role_line += (
            " Open blockers need LOCAL verification: read cited file:line slices and answer EVERY open "
            "objection_id (disposition='resolved'|'disputed' + evidence)."
        )
    if actor == "challenger":
        role_line += (
            " Context reads: emit stance='need_context' with `NEEDS_CONTEXT: path/file.py:start-end` (or :symbol, "
            ":GREP:name) in summary (multi-line ok; broker returns bounded sanitized slices in-turn). "
            "Prefer explicit path:start-end ranges (symbol lookups follow re-export chains, +1 hop). "
            "Primitives: `GIT:WORKSPACE`, `GLOB:tests/*_report.py`, `LEDGER:TAIL`, `BOARD:STATE`. "
            "Check 'Shared slices' in Debate Packet first; never re-request provided slices (budget limited)."
        )
    _schema_tail = (
        '"proposed_changes":[{"file":"...","symbol":"...","change":"...","verify":"..."}],'
        '"branches":[{"id":"br-1","parent_id":"root","angle":"...","idea":"...","status":"open|grafted|pruned"}],'
        '"verification":{"commands":["..."],"expected":["..."]},'
        if actor != "helper"
        else ""
    )
    return (
        f"{role_line}\n"
        "Reply ONLY with 1 JSON object (schema fb.debate.turn.v1), "
        f'"actor" MUST be exactly "{actor}". '
        + (
            "Write `analysis` FIRST (>=200w: hypotheses, falsifiers, rejected alts), then verdict. "
            if collab_blackboard.quality_mode()
            else ""
        )
        + '{"schema":"fb.debate.turn.v1","actor":"' + actor + '","stance":"<propose|revise|accept|counter|reject|need_context|verify|abstain>",'
        + '"plan_hash":"<id>",'
        + ('"analysis":"...",' if collab_blackboard.quality_mode() else "")
        + '"summary":"...","reasoning":["..."],'
        '"evidence":[{"kind":"file|test|diff|runtime_log|doc|reasoning","ref":"...","claim":"...","verified":true}],'
        '"assumptions":["..."],'
        '"what_if_risks":[{"id":"wi-1","scenario":"...","trigger":"...","impact":"...","mitigation":"..."}],'
        '"objections":[{"id":"obj-001","severity":"blocker|major|minor|question","claim":"...","evidence_ref":"...","requested_change":"...","target_actor":"helper|main|challenger"}],'
        '"responses":[{"objection_id":"...","disposition":"resolved|partially_resolved|disputed|accepted_risk","rationale":"...","evidence_refs":["..."]}],'
        + _schema_tail +
        '"unverified_claims":["..."],"contract":[{"type":"flag|file|exit_code|json_key|spec","name":"...","value":"..."}],'
        '"contract_confirmed":["..."],"retracted_claims":["..."],"confidence":0.8}.\n'
        "Rules: what_if_risks (propose >= 5; later >= 1 NEW delta risk). "
        "plan_hash: stable ID across turns (never use placeholders like \"n/a\"). "
        "Contracts: propose/revise pin in contract[]; accept must list ALL names in contract_confirmed. "
        "Calibrate confidence honestly (<0.85 if unverified_claims non-empty); convergence needs >=0.85 + file:line evidence + non-empty reasoning.\n\n"
        f"User Goal: {goal}\n"
        + (f"\nRepo Map (module -> top-level symbols; cite these real paths, do not invent files):\n{repo_map}\n" if repo_map else "")
        + (f"\nCurrent Plan:\n{plan_text}\n" if (plan_text and not (plan_from_recent_log and debate_ctx and plan_text in debate_ctx)) else "")
        + f"\n{packet}\n\n"
        f"{_debate_quality_feedback(board)}"
        f"{_phase_move_hint(board)}\n"
        f"Recent Debate Log:\n{debate_ctx}\n"
    )


def build_debate_prompt(board: dict[str, Any], actor: str) -> str:
    """Build a self-contained prompt instructing the actor to emit a DebateTurn JSON.

    Providers are one-shot/stateless (native flash by default), so every
    turn ships the full packet; there is no persistent-chat delta mode.
    Legacy actor names are normalized to the canonical actor.
    """
    return _build_full_debate_prompt(
        board, collab_blackboard._normalize_debate_actor(actor)
    )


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
    # governor counts ALL provider traffic (context slices, review, expansion, ideation)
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
        role_map = (("helper", "helper"), ("reviewer", "challenger"), ("executor", "main"))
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
        for actor in ("helper", "challenger", "main"):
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
    waiting_for = collab_blackboard._normalize_debate_actor(board.get("debate_waiting_for"))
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
        for cand in (chosen, "helper", "challenger"):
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
        for cand in ("helper", "challenger", "main"):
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

# Broker primitives v2 (challenger request): structured read-only targets beyond raw
# line ranges. All are LOCAL, cheap, and charged to the same context budget.
_SPECIAL_TARGET_RE = re.compile(
    r"(?im)^\s*(?:NEEDS_CONTEXT:\s*)?(GLOB:[^\s]+|GIT:WORKSPACE|LEDGER:TAIL|BOARD:STATE|PYTEST:[^\s]+)\s*$"
)


def _board_state_line(board: dict[str, Any]) -> str:
    """Compact 'where the debate stands' summary for the challenger:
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
                for a in ("challenger", "helper", "main")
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


_SHORT_DOMAIN_KEYWORDS = frozenset({"hook", "cli", "diff", "gate", "lean", "cost", "cap", "mitm", "mcp", "git"})


def _goal_keywords(goal: str) -> list[str]:
    """Topic keywords from the user goal (for zero-hop pre-fetch)."""
    toks = re.findall(r"[a-z_]{3,}", str(goal or "").lower())
    out: list[str] = []
    for t in toks:
        if (len(t) >= 5 or t in _SHORT_DOMAIN_KEYWORDS) and t not in _PREFETCH_STOPWORDS and t not in out:
            out.append(t)
    return out[:8]


# Auth-adjacent modules: their raw bodies are heavy in credential/session
# vocabulary that trips provider content-safety filters on BOTH sides
# (provider context and Main IDE echoes). Structure (symbols/constants) is safe and almost
# always sufficient for planning; bodies stay local. Disable via
# FROSTBYTE_DEBATE_SENSITIVE_OUTLINE=0.
_SENSITIVE_OUTLINE_RE = re.compile(r"(state_store|quota_auth|mitm_auth)", re.I)


def _sensitive_outline_enabled() -> bool:
    return (os.environ.get("FROSTBYTE_DEBATE_SENSITIVE_OUTLINE") or "1").strip() != "0"


def _outline_single_file(workspace: Path, target: str) -> str:
    """AST symbol outline for one file (names + line numbers, no bodies)."""
    import ast

    base = re.split(r"(?<![\d-]):", str(target or "").strip(), maxsplit=1)[0].strip()
    if not base:
        return f"{target}: (empty target)"
    try:
        root = workspace.resolve()
        p = (root / base.replace("\\", "/")).resolve()
        p.relative_to(root)
    except (ValueError, OSError):
        return f"{base}: (path outside workspace)"
    if not p.is_file():
        return f"{base}: (not found)"
    try:
        text = p.read_bytes()[:260_000].decode("utf-8", errors="replace")
        tree = ast.parse(text.removeprefix("\ufeff"))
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


def compact_repo_map_enabled() -> bool:
    """Toggle compact repo map (default ON; opt-out via FROSTBYTE_COMPACT_REPO_MAP=0)."""
    raw = os.environ.get("FROSTBYTE_COMPACT_REPO_MAP")
    if raw is None:
        return True
    return raw.strip().lower() not in ("", "0", "false", "off", "no")


def repo_map_max_chars(*, compact: bool | None = None) -> int:
    """Default repo map char budget: ~1400 in compact mode, 2800 in legacy mode."""
    is_compact = compact_repo_map_enabled() if compact is None else bool(compact)
    default_cap = 1400 if is_compact else 2800
    raw = os.environ.get("FROSTBYTE_REPO_MAP_MAX_CHARS")
    if raw is None or not raw.strip():
        return default_cap
    try:
        val = int(raw.strip())
    except ValueError:
        return default_cap
    return max(200, min(8000, val))


def build_repo_map(
    workspace: Path,
    *,
    max_files: int = 50,
    max_chars: int | None = None,
    goal_keywords: list[str] | None = None,
) -> str:
    """Deterministic module -> top-level symbols outline, built once per debate.

    Gives provider actors (no filesystem access) the repo structure for
    free: first-pass proposals hit real files instead of burning need_context
    hops on guesses. AST parse, no LLM, capped output. Goal-matching src/
    files are ranked FIRST so evidence-pack budget goes to real code slices.
    """
    import ast

    if not workspace.is_dir():
        return ""
    compact = compact_repo_map_enabled()
    eff_max_chars = repo_map_max_chars(compact=compact) if max_chars is None else int(max_chars)
    kws = [str(k).lower() for k in (goal_keywords or []) if str(k).strip()]
    entries: list[tuple[int, int, str, str, bool]] = []
    try:
        files = sorted(workspace.glob("src/**/*.py")) + sorted(workspace.glob("tests/**/*.py"))
    except OSError:
        return ""
    for fpath in files:
        try:
            rel = fpath.relative_to(workspace).as_posix()
        except ValueError:
            continue
        try:
            raw_text = fpath.read_bytes()[:260_000].decode("utf-8", errors="replace")
            tree = ast.parse(raw_text.removeprefix("\ufeff"))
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
        n_lines = raw_text.count("\n") + 1
        rel_l = rel.lower()
        is_test = rel.startswith("tests/")
        fname_l = fpath.name.lower()
        syms_l = " ".join(pub_syms + priv_syms).lower()
        raw_l = raw_text.lower() if kws else ""
        boost = 0
        for kw in kws:
            if kw in fname_l:
                boost += 3
            elif kw in rel_l:
                boost += 2
            elif kw in syms_l:
                boost += 2
            elif ("_" in kw or len(kw) >= 8) and kw in raw_l:
                boost += 1
        if compact:
            if is_test:
                # Keep test paths anchored without burning budget on verbose test names.
                short_syms = [s for s in syms if len(s) <= 36]
                shown = short_syms[:1]
                sym_str = ", ".join(shown) + (" ..." if len(syms) > len(shown) and shown else "")
            else:
                sym_cap = 4 if boost > 0 else (3 if not kws else 2)
                shown = syms[:sym_cap]
                sym_str = ", ".join(shown) + (" ..." if len(syms) > sym_cap else "")
            entry = f"{rel}: {sym_str}" if sym_str else rel
            # Priority tiers: 0=src boost>0, 1=tests boost>0, 2=src boost==0, 3=tests boost==0
            tier = (0 if not is_test else 1) if boost > 0 else (2 if not is_test else 3)
        else:
            sym_cap = 6 if (not is_test or boost > 0) else 2
            shown = syms[:sym_cap]
            sym_str = ", ".join(shown) + (" ..." if len(syms) > sym_cap else "")
            entry = f"{rel} ({n_lines}L)" + (f": {sym_str}" if sym_str else "")
            tier = 0
        entries.append((tier, boost, rel, entry, is_test))
    # Goal-relevant modules first; in compact mode src/ boost>0 always precedes tests/.
    entries.sort(key=lambda x: (x[0], -x[1], x[2]))
    matched_count = sum(1 for _t, boost, _rel, _entry, _it in entries if boost > 0)
    cap_unrelated = matched_count >= (2 if compact else 3)
    max_unrelated_count = 4 if compact else 8
    max_unrelated_chars = 350 if compact else 700
    max_test_files = 2 if compact else max_files
    unrelated_count = 0
    unrelated_chars = 0
    test_count = 0
    lines: list[str] = []
    total = 0
    for _tier, boost, _rel, entry, is_test in entries:
        if is_test and test_count >= max_test_files:
            continue
        if len(lines) >= max_files:
            lines.append(f"... ({len(entries) - len(lines)} more modules)")
            break
        if cap_unrelated and boost == 0 and (unrelated_count >= max_unrelated_count or unrelated_chars + len(entry) > max_unrelated_chars):
            lines.append(f"... ({len(entries) - len(lines)} more modules; use NEEDS_CONTEXT: GLOB:... if needed)")
            break
        if total + len(entry) > eff_max_chars:
            lines.append("... (map truncated)")
            break
        lines.append(entry)
        total += len(entry) + 1
        if is_test:
            test_count += 1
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
    # Normalize provider keys so a caller still keying the challenger by its
    # legacy name lands on the canonical actor.
    providers = {
        collab_blackboard._normalize_debate_actor(k): v
        for k, v in (providers or {}).items()
    }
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

        chosen = collab_blackboard._normalize_debate_actor(
            actor or select_next_actor(board, available_actors=set(providers.keys()) | {"main"})
        )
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
        from .cost_governor import CostGovernor

        gov = CostGovernor(session_key, collab_dir=base_dir)
        turn_model = str(getattr(provider, "model", "") or "" or getattr(provider, "name", "") or chosen)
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
        # Local context broker: fulfill challenger need_context requests with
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
            chosen == "challenger"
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

            # Sensitive-module policy: auth files return structure only.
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
            # One-shot provider: no chat memory, so the hop prompt must be
            # self-contained (goal + compact log headers + delivered slices).
            _broker_ph = collab_blackboard._normalize_plan_hash(board.get("plan_hash"))
            prompt = (
                f"[Local Context Broker hop {ctx_hops}/{int(cfg.context_max_hops)}"
                + (f" | plan_hash={_broker_ph}" if _broker_ph else "")
                + "]\n"
                "You are the Challenger in a pre-execution plan debate. "
                f"Goal: {str(board.get('goal_summary') or board.get('primary_goal') or '').strip()[:600]}\n"
                "Recent debate log:\n"
                + (_broker_recent_log(board, max_entries=6) or "(none yet)")
                + "\nNewly delivered slices (ground truth; do not re-request them):\n"
                + ctx_block
                + "\n"
                + _phase_move_hint(board)
                + "\nReply with your substantive DebateTurn JSON now. For stance propose/revise you MUST include at "
                "least one reasoning item AND a verification object (commands+expected), otherwise the turn is rejected. "
                "Keep it compact: summary <=300 chars, reasoning 1-2 items, evidence refs only for what these slices prove; "
                "only emit another need_context if a listed target above was NOT delivered. "
                'Shape: {"schema":"fb.debate.turn.v1","actor":"challenger","stance":"propose|revise|counter|accept",'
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
            'Reply ONLY JSON {"memo":"<=320 chars: key design decisions already settled by the debate so the executor can apply directly without re-thinking",'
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
