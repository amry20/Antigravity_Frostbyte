from __future__ import annotations

import json
from pathlib import Path

from frostbyte import collab_blackboard, exploration


def _seed(tmp_path: Path, sid: str) -> Path:
    cdir = tmp_path / "collab"
    collab_blackboard.update_blackboard(
        sid, {"goal_summary": "harden token savings", "debate_status": "converged"}, base_dir=cdir
    )
    return cdir


def _model_returning(rounds_payloads: list[object]):
    """call_model that yields a canned reply per invocation (cycles if exhausted)."""
    state = {"i": 0}

    def _call(_prompt: str) -> str:
        i = state["i"]
        state["i"] += 1
        if i >= len(rounds_payloads):
            return ""
        p = rounds_payloads[i]
        if p is None:
            return ""
        if isinstance(p, str):
            return p
        return json.dumps(p)

    return _call


def test_exploration_accumulates_and_dedupes(tmp_path: Path) -> None:
    cdir = _seed(tmp_path, "exp-1")
    r1 = {"proposals": [{"title": "Cache audit wiring", "why": "reuse", "files": ["src/frostbyte/a.py"]}]}
    r2 = {"proposals": [
        {"title": "Cache audit wiring", "why": "dup", "files": ["src/frostbyte/a.py"]},  # duplicate -> skipped
        {"title": "Delta context pack", "why": "cheaper", "files": ["src/frostbyte/b.py"]},
    ]}
    res = exploration.run_exploration_loop(
        "exp-1", collab_dir=cdir, goal="token savings",
        call_model=_model_returning([r1, r2]), max_rounds=2, sleep_fn=lambda _s: None, round_pause=0,
    )
    assert res["added"] == 2  # 1 + 1 (dup removed)
    assert res["rounds"] == 2
    board = collab_blackboard.load_blackboard("exp-1", base_dir=cdir)
    titles = [i["title"] for i in board.get("exploration_ideas") or []]
    assert titles == ["Cache audit wiring", "Delta context pack"]


def test_exploration_stops_on_stop_file(tmp_path: Path) -> None:
    cdir = _seed(tmp_path, "exp-2")
    stop = exploration.stop_file_path("exp-2", cdir)
    stop.write_text("stop", encoding="utf-8")
    res = exploration.run_exploration_loop(
        "exp-2", collab_dir=cdir, goal="g",
        call_model=_model_returning([{"proposals": [{"title": "X", "why": "y", "files": ["src/a.py"]}]}]),
        max_rounds=50, sleep_fn=lambda _s: None, round_pause=0,
    )
    assert res["stopped_by"] == "stop_file"
    assert res["rounds"] == 0


def test_exploration_applies_critique_gate(tmp_path: Path) -> None:
    cdir = _seed(tmp_path, "exp-4")
    r1 = {"proposals": [
        {"title": "Good idea", "why": "grounded", "files": ["src/frostbyte/a.py"]},
        {"title": "Weak idea", "why": "taste", "files": ["src/frostbyte/b.py"]},
    ]}
    # critique keeps only "Good idea"
    def _critique(_goal, cands):
        return [c for c in cands if c["title"] == "Good idea"]
    res = exploration.run_exploration_loop(
        "exp-4", collab_dir=cdir, goal="g",
        call_model=_model_returning([r1]), critique=_critique,
        max_rounds=1, sleep_fn=lambda _s: None, round_pause=0,
    )
    assert res["added"] == 1
    board = collab_blackboard.load_blackboard("exp-4", base_dir=cdir)
    assert [i["title"] for i in board.get("exploration_ideas") or []] == ["Good idea"]


def test_exploration_critique_fail_open_on_error(tmp_path: Path) -> None:
    cdir = _seed(tmp_path, "exp-5")
    r1 = {"proposals": [{"title": "Idea", "why": "w", "files": ["src/a.py"]}]}
    def _boom(_goal, cands):
        raise RuntimeError("critique model down")
    res = exploration.run_exploration_loop(
        "exp-5", collab_dir=cdir, goal="g",
        call_model=_model_returning([r1]), critique=_boom,
        max_rounds=1, sleep_fn=lambda _s: None, round_pause=0,
    )
    assert res["added"] == 1  # fail-open: idea kept despite critique error


def test_exploration_orchestrate_focuses_and_feeds_queue(tmp_path: Path) -> None:
    cdir = _seed(tmp_path, "exp-6")
    r1 = {"proposals": [{"title": "Grounded idea", "why": "real", "files": ["src/frostbyte/a.py"]}]}
    seen_focus = []

    def _model(prompt: str) -> str:
        seen_focus.append(prompt)
        return json.dumps(r1)

    def _orchestrate(_goal, collected):
        return "focus on reviewer retries"

    res = exploration.run_exploration_loop(
        "exp-6", collab_dir=cdir, goal="g", call_model=_model,
        orchestrate=_orchestrate, max_rounds=1, sleep_fn=lambda _s: None, round_pause=0,
    )
    assert res["added"] == 1
    # orchestrator's focus reached the prompt
    assert "focus on reviewer retries" in seen_focus[0]
    # accepted idea was fed to the expansion queue (so "build now" can implement it)
    board = collab_blackboard.load_blackboard("exp-6", base_dir=cdir)
    qtitles = [str(q.get("title") or "") for q in (board.get("expansion_queue") or []) if isinstance(q, dict)]
    assert "Grounded idea" in qtitles


def test_exploration_is_resilient_to_empty_rounds(tmp_path: Path) -> None:
    cdir = _seed(tmp_path, "exp-3")
    good = {"proposals": [{"title": "Real idea", "why": "w", "files": ["src/frostbyte/c.py"]}]}
    res = exploration.run_exploration_loop(
        "exp-3", collab_dir=cdir, goal="g",
        call_model=_model_returning(["", "", good, ""]),  # empties then a good round
        max_rounds=4, sleep_fn=lambda _s: None, round_pause=0,
    )
    assert res["empty_rounds"] >= 1  # empties counted, loop continued
    assert res["added"] == 1  # the good round's idea landed
    assert res["stopped_by"] == "max_rounds"  # empties did NOT stop the loop


def test_exploration_branches_subideas(tmp_path: Path) -> None:
    cdir = _seed(tmp_path, "exp-7")

    def _model(prompt: str) -> str:
        if "IDEATION BRANCHING" in prompt:
            return json.dumps({"proposals": [
                {"title": "Child one", "why": "step", "files": ["src/frostbyte/a.py"]},
                {"title": "Child two", "why": "step", "files": ["src/frostbyte/a.py"]},
            ]})
        return json.dumps({"proposals": [{"title": "Parent idea", "why": "root", "files": ["src/frostbyte/a.py"]}]})

    res = exploration.run_exploration_loop(
        "exp-7", collab_dir=cdir, goal="g", call_model=_model,
        max_rounds=1, branch=True, max_depth=1, branch_top=2,
        sleep_fn=lambda _s: None, round_pause=0,
    )
    assert res["added"] >= 3  # parent + 2 children
    assert res.get("max_depth", 0) >= 1
    board = collab_blackboard.load_blackboard("exp-7", base_dir=cdir)
    by = {i["title"]: i for i in (board.get("exploration_ideas") or [])}
    assert {"Parent idea", "Child one", "Child two"} <= set(by)
    assert by["Child one"].get("depth") == 1 and by["Child one"].get("parent") == "Parent idea"


def test_exploration_helper_fallback_when_model_empty(tmp_path: Path) -> None:
    cdir = _seed(tmp_path, "exp-8")

    def _model(_p: str) -> str:
        return ""  # model down (empty reply)

    def _helper(_p: str) -> str:
        return json.dumps({"proposals": [{"title": "Helper idea", "why": "w", "files": ["src/frostbyte/a.py"]}]})

    res = exploration.run_exploration_loop(
        "exp-8", collab_dir=cdir, goal="g", call_model=_model, call_helper=_helper,
        max_rounds=1, branch=False, sleep_fn=lambda _s: None, round_pause=0,
    )
    assert res["added"] == 1  # idea came from the Helper fallback, not lost to model emptiness
    assert res["empty_rounds"] == 0  # a helper reply counts as a successful round


def test_exploration_feeds_build_queue_without_consuming_expansion_budget(tmp_path: Path) -> None:
    cdir = _seed(tmp_path, "exp-9")

    def _model(prompt: str) -> str:
        if "IDEATION BRANCHING" in prompt:
            return json.dumps({"proposals": [{"title": "Child step", "why": "s", "files": ["src/frostbyte/a.py"]}]})
        return json.dumps({"proposals": [{"title": "Parent step", "why": "p", "files": ["src/frostbyte/a.py"]}]})

    exploration.run_exploration_loop(
        "exp-9", collab_dir=cdir, goal="g", call_model=_model,
        max_rounds=1, branch=True, max_depth=1, branch_top=2,
        sleep_fn=lambda _s: None, round_pause=0,
    )
    board = collab_blackboard.load_blackboard("exp-9", base_dir=cdir)
    # CIE ideas are queued as buildable (small -> approved), so each sub-idea can be implemented
    q = [x for x in (board.get("expansion_queue") or []) if isinstance(x, dict)]
    assert any(x.get("status") == "approved" for x in q)
    # ...but the one-shot expansion budget/round is NOT consumed by ideation, so the build
    # nudge (gated on _expansion_stop_reason) still fires for the queued tree.
    assert int(board.get("expansion_round") or 0) == 0
    assert int((board.get("expansion_budget") or {}).get("calls") or 0) == 0
    assert board.get("expansion_state") == "queued"
    # CIE flags a ready build tree so the earliest hook (pre-invocation) surfaces it
    assert board.get("cie_build_pending") is True
    assert board.get("expansion_due") is True
    # drain promotes the first approved item into expansion_active for the agent to build now
    drained = collab_blackboard.drain_next_expansion_to_active("exp-9", base_dir=cdir)
    assert isinstance(drained.get("expansion_active"), dict)
    assert str(drained["expansion_active"].get("title") or "").strip() in {"Parent step", "Child step"}
