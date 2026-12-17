"""FrostByte Continuous Ideation Engine (CIE / "exploration mode").

Runs an OPEN-ENDED ideation loop: round after round the Web Relay (and the novelty
constraint built from already-collected ideas) proposes NEW adjacent improvements,
which are quality/dedup-filtered and accumulated, until the USER stops it (a stop
file) or a hard round cap is hit. Unlike the one-shot expansion review, CIE does NOT
terminate on the first "good enough" plan or on the fuse - it keeps generating ideas.

Design notes:
- The relay call is INJECTED (``call_relay``) so the loop is unit-testable without a
  live sidecar, and so callers can wire the real ``web_relay_client.stream_gemini_turn``.
- Empty/failed relay rounds are RETRIED (resilient to the intermittent relay availability
  we observed: 401-flapping / slow / empty bodies), never treated as a stop signal.
- Novelty: every round's prompt lists already-accepted idea titles and forbids repeats;
  accepted ideas are also deduped again on ingest (defence in depth).
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

from . import collab_blackboard

DEFAULT_MAX_ROUNDS = 1000
_MAX_EMPTY_STREAK_BEFORE_BACKOFF = 3  # after this many empty rounds, back off harder (but keep going)


def stop_file_path(session_key: str, base_dir: Path | str | None = None) -> Path:
    return collab_blackboard.resolve_collab_dir(base_dir) / f"{session_key}.stop"


def _extract_json_object(text: str) -> dict[str, Any] | None:
    m = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except (json.JSONDecodeError, ValueError):
        return None


def _norm_title(t: str) -> str:
    return re.sub(r"\s+", " ", str(t or "").strip().lower())[:120]


def build_exploration_prompt(goal: str, known_titles: list[str], focus: str = "") -> str:
    known_block = "\n".join(f"- {t}" for t in known_titles[:40]) or "(none yet)"
    return (
        "FrostByte CONTINUOUS IDEATION. You are the Senior Reviewer. Original goal: "
        f"{(goal or 'general engineering quality')[:600]}\n"
        f"Focus this round: {(focus or 'token efficiency and reliability of the FrostByte debate/relay pipeline')[:200]}\n\n"
        "Already-collected ideas (DO NOT repeat or trivially reword these):\n"
        f"{known_block}\n\n"
        "Propose AT MOST 3 GENUINELY NEW adjacent improvements the user did not ask for but will likely "
        "need - grounded in cross-module consistency, missing wiring/registration, hardcoded-vs-config, "
        "cost/latency, or missing regression tests. NO unrelated features, no refactors for taste. "
        "Each: title (<=8 words), why (<=2 sentences), files (exact repo paths, <=2). "
        'Reply ONLY JSON: {"proposals":[{"title":"...","why":"...","files":["src/..."]}]}'
    )


def _load_known_titles(board: dict[str, Any]) -> set[str]:
    known: set[str] = set()
    for it in (board.get("exploration_ideas") or []):
        if isinstance(it, dict):
            known.add(_norm_title(it.get("title")))
    for q in (board.get("expansion_queue") or []):
        if isinstance(q, dict):
            known.add(_norm_title(q.get("title")))
    for h in (board.get("expansion_history") or []):
        if isinstance(h, dict):
            known.add(_norm_title(h.get("title")))
    known.discard("")
    return known


def run_exploration_loop(
    session_key: str,
    *,
    collab_dir: Path | str | None,
    goal: str,
    call_relay: Callable[[str], str],
    stop_path: Path | str | None = None,
    focus: str = "",
    max_rounds: int = DEFAULT_MAX_ROUNDS,
    sleep_fn: Callable[[float], None] = time.sleep,
    round_pause: float = 2.0,
    critique: Callable[[str, list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
    orchestrate: Callable[[str, list[dict[str, Any]]], str] | None = None,
    governor: Any = None,
) -> dict[str, Any]:
    """Loop generating ideas until the stop file appears or max_rounds is reached.

    ``call_relay(prompt) -> str`` returns the raw reply text ("" on failure/empty).
    Returns a summary dict {rounds, added, empty_rounds, stopped_by, ideas, budget}.
    """
    from .cost_governor import CostGovernor

    gov = governor if governor is not None else CostGovernor(session_key, collab_dir=collab_dir)
    stop = Path(stop_path) if stop_path else stop_file_path(session_key, collab_dir)
    board = collab_blackboard.load_blackboard(session_key, base_dir=collab_dir)
    known = _load_known_titles(board)
    ideas = list(board.get("exploration_ideas") or [])
    rounds = 0
    added = 0
    empty_rounds = 0
    empty_streak = 0
    stopped_by = "max_rounds"
    while rounds < max_rounds:
        if stop.exists():
            stopped_by = "stop_file"
            break
        # Helper-orchestrated focus: the idle flash-lite model decides what to explore NEXT given
        # the goal + ideas already collected (falls back to the static focus when not provided or on
        # error). This makes Helper the "brain" sequencing the ideation, not just a critic.
        round_focus = focus
        if orchestrate is not None:
            try:
                _rf = str(orchestrate(goal, ideas) or "").strip()
                if _rf:
                    round_focus = _rf
            except Exception:
                round_focus = focus
        prompt = build_exploration_prompt(goal, sorted(known), round_focus)
        dec = gov.check_and_reserve("exploration", estimated_prompt_chars=len(prompt))
        if not dec.allowed:
            stopped_by = "budget_exhausted"
            break
        rounds += 1
        text = ""
        call_ok = False
        try:
            text = str(call_relay(prompt) or "")
            call_ok = bool(text.strip())
        except Exception:
            text = ""
        finally:
            gov.commit(
                dec.reservation_id,
                phase="exploration",
                prompt_chars=len(prompt),
                response_chars=len(text),
                ok=call_ok,
            )
        obj = _extract_json_object(text)
        proposals = (obj or {}).get("proposals") if isinstance(obj, dict) else None
        if isinstance(proposals, list):
            # Collect this round's NEW candidates (deduped against known) first...
            candidates: list[dict[str, Any]] = []
            for p in proposals:
                if not isinstance(p, dict):
                    continue
                title = str(p.get("title") or "").strip()[:120]
                key = _norm_title(title)
                if not title or key in known:
                    continue
                files = [str(f).strip().replace("\\", "/")[:140] for f in (p.get("files") or []) if str(f).strip()][:4]
                candidates.append({"title": title, "why": str(p.get("why") or "").strip()[:240], "files": files, "round": rounds})
            # ...then optionally run an adversarial critique gate (e.g. Helper weighs each idea for
            # value/grounding) and keep only the ideas it passes. Fail-open if the critique relay
            # errors, so a flaky critique never silently drops every idea (the loop's purpose is
            # to SURFACE ideas; the queue still marks small vs deferred for the user to approve).
            if candidates and critique is not None:
                try:
                    kept = critique(goal, candidates)
                    if isinstance(kept, list):
                        keep_keys = {_norm_title(str(k.get("title") or "")) for k in kept if isinstance(k, dict)}
                        candidates = [c for c in candidates if _norm_title(c["title"]) in keep_keys]
                except Exception:
                    pass  # fail-open: keep all candidates if critique is unavailable
            for c in candidates:
                ideas.append(c)
                known.add(_norm_title(c["title"]))
                added += 1
            # Feed accepted ideas into the expansion queue so the EXISTING hook "build now"
            # force-continue makes Main actually IMPLEMENT them (not just list them). Dedup +
            # small/deferred classification are handled by record_expansion_proposals itself.
            if candidates:
                try:
                    collab_blackboard.record_expansion_proposals(
                        session_key, {"proposals": candidates}, base_dir=collab_dir,
                    )
                except Exception:
                    pass
            # persist incrementally so a crash/stop does not lose collected ideas
            collab_blackboard.update_blackboard(
                session_key, {"exploration_ideas": ideas, "exploration_status": "running",
                              "exploration_rounds": rounds}, base_dir=collab_dir,
            )
        if not text.strip():
            empty_rounds += 1
            empty_streak += 1
            # Resilient to intermittent relay emptiness: keep going, but back off harder
            # after a streak so a down relay does not busy-spin.
            sleep_fn(min(30.0, round_pause * (2 ** min(empty_streak, 4))) if empty_streak >= _MAX_EMPTY_STREAK_BEFORE_BACKOFF else round_pause)
            continue
        empty_streak = 0
        sleep_fn(round_pause)
    collab_blackboard.update_blackboard(
        session_key, {"exploration_ideas": ideas, "exploration_status": "stopped",
                      "exploration_rounds": rounds, "exploration_stopped_by": stopped_by},
        base_dir=collab_dir,
    )
    return {"rounds": rounds, "added": added, "empty_rounds": empty_rounds,
            "stopped_by": stopped_by, "total_ideas": len(ideas), "budget": gov.snapshot()}
