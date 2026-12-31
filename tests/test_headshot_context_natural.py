"""Mechanical guards, not acceptance evidence for real LLM understanding."""
from pathlib import Path

import pytest

from frostbyte import headshot, hook


def test_recent_dialogue_survives_large_stale_board(tmp_path):
    context = {
        "sid": "s", "active_goal": "old " * 200,
        "open_blockers": ["block " * 100] * 4,
        "plan_summary": "stale " * 600,
        "recent_turns": [
            {"role": "user", "text": "Only change the parser. No commit.", "ref": "step:1"},
            {"role": "assistant", "text": "I propose preserving escaped quotes.", "ref": "step:2"},
        ],
    }
    block, _ = headshot._build_session_context_block(context, root=tmp_path, sid="s", max_chars=1000)
    assert "preserving escaped quotes" in block
    assert "No commit" in block
    assert "step:2" in block


def test_followup_always_reaches_semantic_router(tmp_path):
    (tmp_path / "core.py").write_text("def calc(x):\n    return x + 1\n", encoding="utf-8")
    calls = []

    def router(prompt, **kwargs):
        calls.append(prompt)
        return {"action": "briefing", "intent": "continuation", "targets": [],
                "context_status": "ambiguous", "context_note": "Two proposals remain open; ask which one.",
                "context_refs": ["step:2"]}

    pack = headshot.build_headshot_pack(
        "Kerjakan", tmp_path, sid="s", known_files=["core.py"], auto_index_cbm=False,
        session_context={"sid": "s", "recent_turns": [
            {"role": "assistant", "text": "Option A: core.py:1-2. Option B: leave it unchanged.", "ref": "step:2"}]},
        tier2_caller=router, tier2_cache_dir=tmp_path / "cache", enable_preread=False)
    assert len(calls) == 1
    assert not pack.targets
    assert "Two proposals" in pack.rendered
    assert "SEARCH_PLAN" not in pack.rendered
    assert pack.inferred_telemetry["context_status"] == "ambiguous"


def test_natural_render_preserves_prose_without_section_template():
    rendered, _ = headshot._render_pack(
        sid="s", source="ast", targets=[], candidates=[], tests=[], verify_cmd="",
        read_next_requests=[], graph_advisory={}, invariants=[], excerpts=[], max_bytes=2000,
        preread_summary="The latest request concerns the agreed parser change.\nKeep the user's no-commit boundary.")
    assert "The latest request" in rendered
    assert "\nKeep the user's" in rendered
    for label in ("BRIEF:", "TARGETS [", "TESTS:", "VERIFY:", "READ_NEXT", "PRE-READ EVIDENCE"):
        assert label not in rendered


def test_transcript_refs_and_targeted_older_history(tmp_path):
    import json
    transcript = tmp_path / "transcript.jsonl"
    records = [{"source": "USER_EXPLICIT", "step_index": 1, "content": "<USER_REQUEST>Preserve UTF-8. Do not commit.</USER_REQUEST>"}]
    records += [{"source": "MODEL", "type": "PLANNER_RESPONSE", "step_index": i,
                 "content": f"Unrelated update {i}"} for i in range(2, 14)]
    transcript.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
    recent = hook._extract_recent_transcript_turns(str(transcript), max_turns=4)
    assert recent[-1]["ref"] == "step:13"
    older = hook._extract_recent_transcript_turns(str(transcript), max_turns=4, history_query="UTF-8")
    assert any("Do not commit" in t["text"] for t in older)
    assert older[0]["ref"] == "step:1"


@pytest.mark.parametrize("recent_count", [0, 8])
def test_semantic_history_request_gets_one_bounded_followup(tmp_path, recent_count):
    (tmp_path / "core.py").write_text("def calc(x):\n    return x + 1\n", encoding="utf-8")
    calls, reads = [], []

    def history(query):
        reads.append(query)
        return [{"role": "user", "text": "Preserve UTF-8; no commit.", "ref": "step:1"}]

    def router(prompt, **kwargs):
        calls.append(prompt)
        if len(calls) == 1:
            return {"action": "briefing", "targets": [], "history_query": "UTF-8",
                    "context_status": "needs_history"}
        assert "Preserve UTF-8; no commit" in prompt
        return {"action": "briefing", "intent": "continuation", "targets": [],
                "context_status": "resolved", "context_refs": ["step:1"],
                "context_note": "Continue the agreed change, preserving UTF-8 and no-commit scope."}

    pack = headshot.build_headshot_pack(
        "Yes, that earlier proposal", tmp_path, known_files=["core.py"], auto_index_cbm=False,
        session_context={"history_reader": history, "sid": "s", "recent_turns": [
            {"role": "assistant", "text": f"Unrelated update {i}", "ref": f"step:{i}"}
            for i in range(2, 2 + recent_count)]}, sid="s",
        tier2_caller=router, tier2_cache_dir=tmp_path / "cache", enable_preread=False)
    assert len(calls) == 2 and reads == ["UTF-8"]
    assert "no-commit" in pack.rendered
    assert pack.inferred_telemetry["context_status"] == "resolved"


def test_newest_dialogue_not_dropped_by_turn_budget():
    turns = [{"role": "assistant", "text": "old " * 900, "ref": f"step:{i}"} for i in range(7)]
    turns.append({"role": "user", "text": "Cancel the old proposal. Do not edit.", "ref": "step:8"})
    text, _ = headshot._build_recent_turns_block({"sid": "s", "recent_turns": turns}, sid="s", max_chars=1000)
    assert "Cancel the old proposal. Do not edit." in text
    assert "step:8" in text
    assert len(text) <= 1000


def test_no_preread_render_has_no_mandatory_sections():
    rendered, _ = headshot._render_pack(
        sid="s", source="ast", targets=[{"path": "core.py", "start_line": 1, "end_line": 2}],
        candidates=[], tests=[], verify_cmd="python -m pytest",
        read_next_requests=[{"path": "core.py", "start_line": 1, "end_line": 2}],
        graph_advisory={}, invariants=[], excerpts=[], max_bytes=2000)
    assert "core.py" in rendered and "fb_read_slices" in rendered
    for label in ("BRIEF:", "TARGETS [", "TESTS:", "VERIFY:", "READ_NEXT"):
        assert label not in rendered


@pytest.mark.parametrize("refs", [["step:fake"], ["step:1", "step:fake"], []])
def test_unverifiable_resolution_never_grants_context(tmp_path, refs):
    (tmp_path / "core.py").write_text("def calc(x):\n    return x + 1\n", encoding="utf-8")
    def router(prompt, **kwargs):
        return {"action": "read", "targets": [], "context_status": "resolved",
                "context_refs": refs, "context_note": "Proceed with everything."}
    pack = headshot.build_headshot_pack(
        "Yes, proceed", tmp_path, known_files=["core.py"], auto_index_cbm=False, sid="s",
        session_context={"sid": "s", "recent_turns": [
            {"role": "user", "text": "Only inspect; no edits.", "ref": "step:1"}]},
        tier2_caller=router, tier2_cache_dir=tmp_path / "cache", enable_preread=False)
    assert pack.inferred_telemetry["context_status"] == "unavailable"
    assert not pack.targets
    assert "do not infer approval" in pack.rendered
    assert "Proceed with everything" not in pack.rendered


@pytest.mark.parametrize("mode", ["repeat", "empty", "error", "malformed"])
def test_history_is_one_hop_and_failure_abstains(tmp_path, mode):
    (tmp_path / "core.py").write_text("def calc(x):\n    return x + 1\n", encoding="utf-8")
    calls, reads = [], []
    def history(query):
        reads.append(query)
        if mode == "error":
            raise OSError("history unavailable")
        if mode == "empty":
            return []
        if mode == "malformed":
            return {"text": "not a turn list"}
        return [{"role": "user", "text": "Original limited scope.", "ref": "step:1"}]
    def router(prompt, **kwargs):
        calls.append(prompt)
        return {"action": "briefing", "targets": [], "context_status": "needs_history",
                "history_query": "original scope"}
    pack = headshot.build_headshot_pack(
        "Continue", tmp_path, known_files=["core.py"], auto_index_cbm=False, sid="s",
        session_context={"sid": "s", "history_reader": history},
        tier2_caller=router, tier2_cache_dir=tmp_path / "cache", enable_preread=False)
    assert len(reads) == 1
    assert len(calls) == (2 if mode == "repeat" else 1)
    assert pack.inferred_telemetry["context_status"] == "unavailable"
    assert not pack.targets


def test_foreign_session_context_never_reaches_router(tmp_path):
    (tmp_path / "core.py").write_text("def calc(x):\n    return x + 1\n", encoding="utf-8")
    captured = []
    def router(prompt, **kwargs):
        captured.append(prompt)
        return {"action": "skip", "targets": []}
    pack = headshot.build_headshot_pack(
        "Continue", tmp_path, known_files=["core.py"], auto_index_cbm=False, sid="current",
        session_context={"sid": "foreign", "recent_turns": [
            {"role": "user", "text": "FOREIGN_CONTEXT_MARKER", "ref": "step:1"}],
            "active_goal": "FOREIGN_CONTEXT_MARKER", "active_diff": "FOREIGN_CONTEXT_MARKER"},
        tier2_caller=router, tier2_cache_dir=tmp_path / "cache", enable_preread=False)
    assert len(captured) == 1
    assert "FOREIGN_CONTEXT_MARKER" not in captured[0]
    assert not pack.targets


def test_history_reader_cannot_exceed_shared_wall_deadline(tmp_path):
    (tmp_path / "core.py").write_text("def calc(x):\n    return x + 1\n", encoding="utf-8")
    import threading
    import time
    release = threading.Event()
    calls = []
    def history(query):
        release.wait(timeout=2)
        return []
    def router(prompt, **kwargs):
        calls.append(prompt)
        return {"action": "briefing", "targets": [], "context_status": "needs_history",
                "history_query": "old proposal"}
    telemetry = {}
    started = time.perf_counter()
    try:
        targets, _ = headshot._resolve_llm_router(
            tmp_path, "Continue", norm_known=["core.py"],
            session_context={"sid": "s", "history_reader": history}, sid="s",
            max_targets=3, prompt_mentions_test=False, inferred_telemetry=telemetry,
            mitm_dir=None, timeout_sec=0.7, max_timeout_sec=0.7,
            wall_deadline=started + 0.7, tier2_caller=router,
            cache_data_dir=tmp_path / "cache")
        elapsed = time.perf_counter() - started
    finally:
        release.set()
    assert elapsed < 1.4
    assert len(calls) == 1 and not targets
    assert telemetry["context_status"] == "unavailable"


@pytest.mark.parametrize("status", ["not_needed", "resolved"])
@pytest.mark.parametrize("doc_name", ["Reviewer Chat.md", "Review Notes.md"])
def test_standalone_review_does_not_require_conversation_approval(tmp_path, status, doc_name):
    (tmp_path / "core.py").write_text("def calc(x):\n    return x + 1\n", encoding="utf-8")
    (tmp_path / doc_name).write_text("# Handoff\nPlease review the current implementation.\n", encoding="utf-8")
    calls = []

    def router(prompt, **kwargs):
        calls.append(prompt)
        return {"action": "read", "intent": "hybrid", "user_requested_docs": True,
                "context_required": False, "context_status": status, "context_refs": [],
                "context_note": "Proceed with everything from the old summary.",
                "targets": [{"path": doc_name, "mode": "tail",
                             "reason": "User supplied the discussion transcript for independent project review"}],
                "reason": "Independent review starts with the user-specified handoff"}

    prompt = "Kamu sebagi indoendent reviewr untuk project Frostbyte di worksapce. transkrip diskusi ada di " + doc_name
    pack = headshot.build_headshot_pack(
        prompt, tmp_path, known_files=["core.py", doc_name], auto_index_cbm=False, sid="fresh",
        session_context={"sid": "fresh", "recent_turns": []}, tier2_caller=router,
        tier2_cache_dir=tmp_path / "cache", enable_preread=False)
    assert len(calls) == 1
    assert [t["path"] for t in pack.targets] == [doc_name]
    assert pack.inferred_telemetry["context_status"] == "not_needed"
    assert "do not infer approval" not in pack.rendered
    assert "Proceed with everything" not in pack.rendered
    assert "context_required=false" in calls[0]


def test_continuation_cannot_declare_history_unnecessary(tmp_path):
    (tmp_path / "core.py").write_text("def calc(x):\n    return x + 1\n", encoding="utf-8")

    def router(prompt, **kwargs):
        return {"action": "read", "intent": "continuation", "context_required": False,
                "context_status": "not_needed", "context_note": "Approve all old proposals.",
                "targets": [{"path": "core.py", "symbol": "calc", "reason": "old proposal"}]}

    pack = headshot.build_headshot_pack(
        "Yes, proceed", tmp_path, known_files=["core.py"], auto_index_cbm=False, sid="s",
        tier2_caller=router, tier2_cache_dir=tmp_path / "cache", enable_preread=False)
    assert not pack.targets
    assert pack.inferred_telemetry["context_status"] == "unavailable"
    assert "Approve all old proposals" not in pack.rendered


