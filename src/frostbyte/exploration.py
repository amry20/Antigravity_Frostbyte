"""FrostByte Continuous Ideation Engine (CIE / "exploration mode").

Runs an OPEN-ENDED, BRANCHING ideation loop: an injected native/bridge/API model call
(with a Helper fallback so a failed call does not zero out the run) proposes NEW adjacent
improvements, and each
accepted idea is DRILLED DOWN into concrete sub-ideas (a tree that "spreads like roots and
branches"), quality/dedup-filtered and accumulated, until the USER stops it (a stop file) or a
hard round cap is hit. Unlike the one-shot expansion review, CIE does NOT terminate on the
first "good enough" plan or on the fuse - it keeps generating and branching ideas.

Design notes:
- The model call is INJECTED (``call_model``; native/bridge/API backend chosen by the
  caller) so the loop is unit-testable; ``call_helper`` (optional) is a local fallback
  used when the primary call returns empty.
- Empty/failed rounds are RETRIED (resilient to intermittent backend availability:
  slow / empty bodies), never treated as a stop signal.
- Novelty: every call's prompt lists already-accepted idea titles and forbids repeats; accepted
  ideas are also deduped again on ingest (defence in depth).
- Branching (``branch=True``): each accepted idea spawns up to ``branch_top`` children per level,
  recursing until ``max_depth``. Children carry ``depth`` and ``parent`` so the result is a tree.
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
        f"Focus this round: {(focus or 'token efficiency and reliability of the FrostByte debate pipeline')[:200]}\n\n"
        "Already-collected ideas (DO NOT repeat or trivially reword these):\n"
        f"{known_block}\n\n"
        "Propose AT MOST 3 GENUINELY NEW adjacent improvements the user did not ask for but will likely "
        "need - grounded in cross-module consistency, missing wiring/registration, hardcoded-vs-config, "
        "cost/latency, or missing regression tests. NO unrelated features, no refactors for taste. "
        "Each: title (<=8 words), why (<=2 sentences), files (exact repo paths, <=2). "
        'Reply ONLY JSON: {"proposals":[{"title":"...","why":"...","files":["src/..."]}]}'
    )


def build_branch_prompt(goal: str, parent: dict[str, Any], known_titles: list[str]) -> str:
    known_block = "\n".join(f"- {t}" for t in known_titles[:40]) or "(none yet)"
    ptitle = str(parent.get("title") or "")[:120]
    pwhy = str(parent.get("why") or "")[:240]
    pfiles = ", ".join(str(f) for f in (parent.get("files") or [])[:4]) or "infer from repo"
    return (
        "FrostByte IDEATION BRANCHING. Grow the idea tree one level deeper. Original goal: "
        f"{(goal or 'general engineering quality')[:500]}\n"
        f"PARENT idea: {ptitle} ({pwhy}) touching: {pfiles}\n\n"
        "Already-collected ideas (DO NOT repeat these):\n" + known_block + "\n\n"
        f"Propose AT MOST 3 concrete SUB-improvements that BRANCH from the parent idea - the specific "
        "next steps, edge cases, guards, or tests that make the parent real. Each must be narrower and "
        "more actionable than the parent, not a rephrase. NO unrelated ideas. "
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
    call_model: Callable[[str], str],
    stop_path: Path | str | None = None,
    focus: str = "",
    max_rounds: int = DEFAULT_MAX_ROUNDS,
    sleep_fn: Callable[[float], None] = time.sleep,
    round_pause: float = 2.0,
    critique: Callable[[str, list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
    orchestrate: Callable[[str, list[dict[str, Any]]], str] | None = None,
    governor: Any = None,
    call_helper: Callable[[str], str] | None = None,
    branch: bool = False,
    max_depth: int = 2,
    branch_top: int = 2,
    idea_cap: int | None = None,
) -> dict[str, Any]:
    """Loop generating + branching ideas until the stop file appears or max_rounds is reached.

    ``call_model(prompt) -> str`` returns raw reply text ("" on failure/empty); the
    caller wires it to a native/bridge/API backend.
    ``call_helper(prompt) -> str`` (optional) is a local fallback used when it is empty.
    Returns a summary dict {rounds, added, empty_rounds, stopped_by, total_ideas, max_depth, budget}.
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
    max_seen_depth = 0
    stopped_by = "max_rounds"

    def _persist(status: str = "running") -> None:
        collab_blackboard.update_blackboard(
            session_key,
            {"exploration_ideas": ideas, "exploration_status": status,
             "exploration_rounds": rounds, "exploration_max_depth": max_seen_depth},
            base_dir=collab_dir,
        )

    def _gen(prompt: str) -> str:
        # Primary model first; on empty/failure fall back to the local Helper so a
        # flaky backend no longer zeroes out the whole ideation run.
        t = ""
        try:
            t = str(call_model(prompt) or "")
        except Exception:
            t = ""
        if not t.strip() and call_helper is not None:
            try:
                t = str(call_helper(prompt) or "")
            except Exception:
                t = ""
        return t

    def _call(prompt: str) -> str | None:
        """Reserve budget, run _gen, commit. Returns text, or None if the budget denied the call."""
        dec = gov.check_and_reserve("exploration", estimated_prompt_chars=len(prompt))
        if not dec.allowed:
            return None
        text = _gen(prompt)
        gov.commit(
            dec.reservation_id,
            phase="exploration",
            prompt_chars=len(prompt),
            response_chars=len(text),
            ok=bool(text.strip()),
        )
        return text

    def _parse(text: str, depth: int, parent: str) -> list[dict[str, Any]]:
        obj = _extract_json_object(text)
        proposals = (obj or {}).get("proposals") if isinstance(obj, dict) else None
        out: list[dict[str, Any]] = []
        if not isinstance(proposals, list):
            return out
        for p in proposals:
            if not isinstance(p, dict):
                continue
            title = str(p.get("title") or "").strip()[:120]
            key = _norm_title(title)
            if not title or key in known:
                continue
            files = [str(f).strip().replace("\\", "/")[:140] for f in (p.get("files") or []) if str(f).strip()][:4]
            out.append({
                "title": title,
                "why": str(p.get("why") or "").strip()[:240],
                "files": files,
                "depth": depth,
                "parent": parent,
                "round": rounds,
            })
        return out

    def _apply_critique(cands: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if cands and critique is not None:
            try:
                kept = critique(goal, cands)
                if isinstance(kept, list):
                    keep_keys = {_norm_title(str(k.get("title") or "")) for k in kept if isinstance(k, dict)}
                    return [c for c in cands if _norm_title(c["title"]) in keep_keys]
            except Exception:
                pass  # fail-open: keep all candidates if critique is unavailable
        return cands

    def _ingest(cands: list[dict[str, Any]]) -> None:
        nonlocal added, max_seen_depth
        for c in cands:
            ideas.append(c)
            known.add(_norm_title(c["title"]))
            added += 1
            max_seen_depth = max(max_seen_depth, int(c.get("depth") or 0))
        if cands:
            try:
                collab_blackboard.record_expansion_proposals(
                    session_key, {"proposals": cands}, base_dir=collab_dir, count_round=False,
                )
            except Exception:
                pass

    def _expand(node: dict[str, Any], depth: int) -> None:
        """Recursively drill a node one level deeper (bounded by max_depth and branch_top)."""
        if not branch or depth >= max_depth:
            return
        bp = build_branch_prompt(goal, node, sorted(known))
        text = _call(bp)
        if text is None:  # budget exhausted
            return
        kids = _apply_critique(_parse(text, depth + 1, str(node.get("title") or "")))
        if kids:
            _ingest(kids)
            _persist()
            for k in kids[:branch_top]:
                _expand(k, depth + 1)

    while rounds < max_rounds:
        if idea_cap is not None and added >= max(0, int(idea_cap)):
            # Quality Mode idea lane: bounded side exploration (max 3 ideas,
            # separate from the execution contract) so ideation never eats
            # the session budget meant for the main task.
            stopped_by = "idea_lane_cap"
            break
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
        text = _call(prompt)
        if text is None:
            stopped_by = "budget_exhausted"
            break
        rounds += 1
        if not text.strip():
            empty_rounds += 1
            empty_streak += 1
            sleep_fn(min(30.0, round_pause * (2 ** min(empty_streak, 4))) if empty_streak >= _MAX_EMPTY_STREAK_BEFORE_BACKOFF else round_pause)
            continue
        empty_streak = 0
        cands = _apply_critique(_parse(text, 0, ""))
        if cands:
            _ingest(cands)
            _persist()
            # Branch: drill each newly-accepted top-level idea into a subtree.
            for c in cands[:branch_top]:
                _expand(c, 0)
        sleep_fn(round_pause)

    _persist("stopped")
    collab_blackboard.update_blackboard(
        session_key, {"exploration_stopped_by": stopped_by}, base_dir=collab_dir,
    )
    # Signal a ready build tree so the agent picks it up at the EARLIEST hook (pre-invocation,
    # before the next tool-call), not only after one. Only when there are approved (small) items
    # queued and the expansion budget/rounds are not exhausted.
    try:
        _brd = collab_blackboard.load_blackboard(session_key, base_dir=collab_dir)
        _appr = [
            x for x in (_brd.get("expansion_queue") or [])
            if isinstance(x, dict) and str(x.get("status") or "") == "approved"
        ]
        if _appr and collab_blackboard.expansion_enabled() and not collab_blackboard._expansion_stop_reason(_brd):
            collab_blackboard.update_blackboard(
                session_key, {"cie_build_pending": True, "expansion_due": True}, base_dir=collab_dir,
            )
    except Exception:
        pass
    return {"rounds": rounds, "added": added, "empty_rounds": empty_rounds,
            "stopped_by": stopped_by, "total_ideas": len(ideas),
            "max_depth": max_seen_depth, "budget": gov.snapshot()}
