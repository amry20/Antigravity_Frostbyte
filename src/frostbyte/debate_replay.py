"""Deterministic offline debate-replay & consistency harness for FrostByte.

Replays recorded JSONL debate transcripts through the production reducer
(`collab_blackboard.record_debate_turn`, `compute_debate_convergence`) and
scheduler (`debate_engine.select_next_actor`, `_phase_move_hint`) inside an
isolated temporary directory. Makes ZERO LLM calls and leaves zero side
effects on live collab state.
"""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path
from typing import Any

from . import collab_blackboard, debate_engine

REPLAY_SCHEMA = "fb.debate.replay.v1"
_PHASE_RE = re.compile(r"^PHASE=([A-Z-]+)\b")


def _extract_phase_name(hint: str) -> str:
    m = _PHASE_RE.match(str(hint or "").strip())
    return m.group(1) if m else ""


def _count_closed_objections(board: dict[str, Any]) -> int:
    return sum(
        1
        for o in (board.get("plan_open_objections") or [])
        if isinstance(o, dict)
        and str(o.get("status") or "open") in collab_blackboard.DEBATE_CLOSED_OBJECTION_STATUSES
    )


def load_transcript_turns(
    source: str | Path,
    *,
    base_dir: Path | str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Load all JSONL DebateTurn dicts from a session key or explicit .jsonl path.

    Returns `(turns, io_stats)` where `io_stats` records exact read cost.
    """
    cand = Path(str(source))
    if cand.suffix.lower() == ".jsonl" or cand.is_file():
        tpath = cand
        sid = cand.stem
    else:
        sid = collab_blackboard.validate_session_key(str(source))
        tpath = collab_blackboard._debate_transcript_path(sid, base_dir)

    if not tpath.is_file():
        raise FileNotFoundError(f"Debate transcript not found: {tpath}")

    raw_bytes = tpath.read_bytes()
    text = raw_bytes.decode("utf-8", errors="replace")
    turns: list[dict[str, Any]] = []
    malformed_lines: list[int] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            malformed_lines.append(lineno)
            continue
        if isinstance(obj, dict):
            turns.append(obj)
        else:
            malformed_lines.append(lineno)

    io_stats = {
        "session_key": sid,
        "transcript_path": str(tpath),
        "files_read": 1,
        "bytes_read": len(raw_bytes),
        "lines_parsed": len(turns),
        "malformed_lines": malformed_lines,
    }
    return turns, io_stats


def replay_debate_turns(
    turns: list[dict[str, Any]],
    *,
    session_key: str = "replay",
    workspace_cwd: str = "",
) -> dict[str, Any]:
    """Purely replay *turns* through the production reducer in an isolated temp dir.

    Zero LLM calls, zero mutations to live collab files, and zero time/random/
    dict-order leakage in the returned arc signature.
    """
    sid = collab_blackboard.validate_session_key(session_key)
    arc_turns: list[dict[str, Any]] = []
    prev_raised = 0
    prev_resolved = 0
    valid_turns = 0
    last_board: dict[str, Any] = collab_blackboard._empty_board(sid)
    if workspace_cwd:
        last_board["workspace_cwd"] = str(workspace_cwd)

    with tempfile.TemporaryDirectory(prefix="fb_replay_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        if workspace_cwd:
            collab_blackboard.update_blackboard(
                sid,
                {"workspace_cwd": str(workspace_cwd)},
                base_dir=tmp_path,
            )

        for idx, raw_turn in enumerate(turns, start=1):
            turn_payload = dict(raw_turn) if isinstance(raw_turn, dict) else {}
            # Tolerate missing or placeholder plan_hash deterministically;
            # record_debate_turn derives plan-<sha256[:10]> for propose/revise.
            turn_payload["plan_hash"] = collab_blackboard._normalize_plan_hash(
                turn_payload.get("plan_hash")
            )
            board = collab_blackboard.record_debate_turn(
                sid,
                turn_payload,
                base_dir=tmp_path,
            )
            last_board = board
            err = str(board.get("debate_last_error") or "")
            if not err:
                valid_turns += 1

            raised_cum = int(board.get("debate_objections_raised") or 0)
            resolved_cum = _count_closed_objections(board)
            revise_cum = int(board.get("debate_revise_count") or 0)
            actor = str(turn_payload.get("actor") or "").strip().lower()
            stance = str(turn_payload.get("stance") or "").strip().lower()
            gate = collab_blackboard.compute_debate_convergence(board)
            next_actor = debate_engine.select_next_actor(board)
            phase = _extract_phase_name(debate_engine._phase_move_hint(board))

            arc_turns.append(
                {
                    "index": idx,
                    "actor": actor,
                    "stance": stance,
                    "plan_hash": str(board.get("plan_hash") or ""),
                    "objections_raised": max(0, raised_cum - prev_raised),
                    "objections_resolved": max(0, resolved_cum - prev_resolved),
                    "revised": stance == "revise" and not err,
                    "cumulative": {
                        "objections_raised": raised_cum,
                        "objections_resolved": resolved_cum,
                        "revise_count": revise_cum,
                    },
                    "gate": gate,
                    "plan_consensus": str(board.get("plan_consensus") or "none"),
                    "next_actor": next_actor,
                    "phase": phase,
                    "error": err,
                }
            )
            prev_raised = raised_cum
            prev_resolved = resolved_cum

    final_gate = (
        collab_blackboard.compute_debate_convergence(last_board)
        if turns
        else "idle"
    )
    final_turn_index = int(last_board.get("debate_turn_index") or 0)

    return {
        "schema": REPLAY_SCHEMA,
        "session_key": sid,
        "turn_count": len(arc_turns),
        "turns": arc_turns,
        "objections_raised_total": int(last_board.get("debate_objections_raised") or 0),
        "objections_resolved_total": _count_closed_objections(last_board),
        "revise_count": int(last_board.get("debate_revise_count") or 0),
        "final_gate": final_gate,
        "final_convergence_reason": final_gate,
        "final_plan_consensus": str(last_board.get("plan_consensus") or "none"),
        "final_plan_hash": str(last_board.get("plan_hash") or ""),
        "transcript_turn_parity": valid_turns == final_turn_index,
    }


def replay_session(
    source: str | Path,
    *,
    base_dir: Path | str | None = None,
    workspace_cwd: str = "",
) -> dict[str, Any]:
    """Load transcript for *source* (sid or .jsonl path) and replay offline."""
    turns, io_stats = load_transcript_turns(source, base_dir=base_dir)
    sig = replay_debate_turns(
        turns,
        session_key=io_stats["session_key"],
        workspace_cwd=workspace_cwd,
    )
    sig["io_stats"] = {
        "files_read": io_stats["files_read"],
        "bytes_read": io_stats["bytes_read"],
        "malformed_lines": list(io_stats["malformed_lines"]),
    }
    return sig


def format_arc_signature_json(signature: dict[str, Any]) -> str:
    """Serialize *signature* canonically for byte-identical determinism."""
    return json.dumps(signature, sort_keys=True, ensure_ascii=False, indent=2)


def diff_arc_signatures(sig_a: dict[str, Any], sig_b: dict[str, Any]) -> dict[str, Any]:
    """Diff two arc signatures and classify divergence.

    Classification:
    - ``gate_outcome_differs``: (c) final gate outcome differs
    - ``depth_differs``: (b) turn count, objection counts, or revise count differs
    - ``same_arc``: (a) identical structural arc (or actor/stance/gate parity)
    """
    turns_a = list(sig_a.get("turns") or [])
    turns_b = list(sig_b.get("turns") or [])

    gate_a = str(sig_a.get("final_gate") or "")
    gate_b = str(sig_b.get("final_gate") or "")

    tc_a, tc_b = int(sig_a.get("turn_count") or 0), int(sig_b.get("turn_count") or 0)
    ob_a, ob_b = (
        int(sig_a.get("objections_raised_total") or 0),
        int(sig_b.get("objections_raised_total") or 0),
    )
    res_a, res_b = (
        int(sig_a.get("objections_resolved_total") or 0),
        int(sig_b.get("objections_resolved_total") or 0),
    )
    rev_a, rev_b = int(sig_a.get("revise_count") or 0), int(sig_b.get("revise_count") or 0)

    gates_a = [str(t.get("gate") or "") for t in turns_a]
    gates_b = [str(t.get("gate") or "") for t in turns_b]
    seq_a = [(str(t.get("actor") or ""), str(t.get("stance") or "")) for t in turns_a]
    seq_b = [(str(t.get("actor") or ""), str(t.get("stance") or "")) for t in turns_b]

    if gate_a != gate_b:
        classification = "gate_outcome_differs"
        label = "(c) gate outcome differs"
    elif (tc_a != tc_b) or (ob_a != ob_b) or (res_a != res_b) or (rev_a != rev_b) or (seq_a != seq_b) or (gates_a != gates_b):
        classification = "depth_differs"
        label = "(b) depth differs (missing revise/objection)"
    else:
        classification = "same_arc"
        label = "(a) same arc"

    return {
        "classification": classification,
        "label": label,
        "left_session": str(sig_a.get("session_key") or ""),
        "right_session": str(sig_b.get("session_key") or ""),
        "turn_count": {"left": tc_a, "right": tc_b, "delta": tc_b - tc_a},
        "objections_raised": {"left": ob_a, "right": ob_b, "delta": ob_b - ob_a},
        "objections_resolved": {"left": res_a, "right": res_b, "delta": res_b - res_a},
        "revise_count": {"left": rev_a, "right": rev_b, "delta": rev_b - rev_a},
        "final_gate": {"left": gate_a, "right": gate_b},
        "gate_sequence": {"left": gates_a, "right": gates_b},
        "actor_stance_sequence": {
            "left": [f"{a}:{s}" for a, s in seq_a],
            "right": [f"{a}:{s}" for a, s in seq_b],
        },
    }


def format_arc_signature_text(sig: dict[str, Any]) -> str:
    """Format an arc signature for human-readable CLI output."""
    lines = [
        f"Session: {sig.get('session_key')} | turns={sig.get('turn_count')} | "
        f"obj_raised={sig.get('objections_raised_total')} | "
        f"obj_resolved={sig.get('objections_resolved_total')} | "
        f"revise={sig.get('revise_count')} | "
        f"final_gate={sig.get('final_gate')} | "
        f"parity={sig.get('transcript_turn_parity')}"
    ]
    for t in sig.get("turns") or []:
        flags = []
        if t.get("objections_raised"):
            flags.append(f"+obj={t['objections_raised']}")
        if t.get("objections_resolved"):
            flags.append(f"res={t['objections_resolved']}")
        if t.get("revised"):
            flags.append("revised")
        if t.get("error"):
            flags.append(f"err={t['error']}")
        flag_str = f" ({', '.join(flags)})" if flags else ""
        lines.append(
            f"  [{t['index']}] {t['actor']}:{t['stance']}{flag_str} -> "
            f"gate={t['gate']} next={t['next_actor']} phase={t['phase']}"
        )
    io = sig.get("io_stats")
    if isinstance(io, dict):
        lines.append(
            f"I/O: files_read={io.get('files_read', 0)} bytes_read={io.get('bytes_read', 0)}"
        )
    return "\n".join(lines)


def format_arc_diff_text(diff: dict[str, Any]) -> str:
    """Format a diff report for human-readable CLI output."""
    tc = diff["turn_count"]
    ob = diff["objections_raised"]
    res = diff["objections_resolved"]
    rev = diff["revise_count"]
    fg = diff["final_gate"]
    lines = [
        f"Diff: {diff['left_session']} vs {diff['right_session']}",
        f"Classification: {diff['label']}",
        f"  turns: {tc['left']} -> {tc['right']} (delta={tc['delta']:+d})",
        f"  objections_raised: {ob['left']} -> {ob['right']} (delta={ob['delta']:+d})",
        f"  objections_resolved: {res['left']} -> {res['right']} (delta={res['delta']:+d})",
        f"  revise_count: {rev['left']} -> {rev['right']} (delta={rev['delta']:+d})",
        f"  final_gate: {fg['left']} -> {fg['right']}",
    ]
    return "\n".join(lines)
