from __future__ import annotations

from pathlib import Path

from frostbyte.composite_tools import apply_edits, preflight_edits, read_slices
from frostbyte.config import Config
from frostbyte.edit_guards import ReadTracker
from frostbyte.generation_shaper import classify_turn_kind
from frostbyte.mcp_server import handle_mcp_request


def test_best_effort_applies_valid_files_and_reports_failed_edit_with_candidates(tmp_path: Path) -> None:
    good = tmp_path / "good.py"
    dup = tmp_path / "dup.py"
    good.write_text("A = 1\n", encoding="utf-8")
    dup.write_text("X = 1\nOTHER = 2\nX = 1\n", encoding="utf-8")

    edits = [
        {"path": "good.py", "target": "A = 1", "replacement": "A = 2"},
        {"path": "dup.py", "target": "X = 1", "replacement": "X = 9"},
    ]
    strict = apply_edits(edits, root=tmp_path)
    assert strict["applied"] == 0
    assert good.read_text(encoding="utf-8") == "A = 1\n"

    res = apply_edits(edits, root=tmp_path, best_effort=True)
    assert res["applied"] == 1
    assert res["files"] == ["good.py"]
    assert good.read_text(encoding="utf-8") == "A = 2\n"
    assert dup.read_text(encoding="utf-8") == "X = 1\nOTHER = 2\nX = 1\n"
    failed = res["failed"]
    assert len(failed) == 1
    assert failed[0]["index"] == 2
    assert "matched 2 times" in failed[0]["reason"]
    assert "occurrences: L1, L3" in failed[0]["reason"]


def test_best_effort_rolls_back_all_edits_for_a_failed_file_only(tmp_path: Path) -> None:
    bad = tmp_path / "bad.py"
    other = tmp_path / "other.py"
    bad.write_text("X = 1\nY = 2\nX = 1\n", encoding="utf-8")
    other.write_text("Z = 1\n", encoding="utf-8")

    res = apply_edits(
        [
            {"path": "bad.py", "target": "Y = 2", "replacement": "Y = 3"},
            {"path": "bad.py", "target": "X = 1", "replacement": "X = 9"},
            {"path": "other.py", "target": "Z = 1", "replacement": "Z = 2"},
        ],
        root=tmp_path,
        best_effort=True,
    )
    assert res["applied"] == 1
    assert res["files"] == ["other.py"]
    assert other.read_text(encoding="utf-8") == "Z = 2\n"
    assert bad.read_text(encoding="utf-8") == "X = 1\nY = 2\nX = 1\n"
    assert len(res["failed"]) == 2
    assert {f["index"] for f in res["failed"]} == {1, 2}


def test_gate_failure_returns_raw_lines_without_bypassing_tracker(tmp_path: Path) -> None:
    f = tmp_path / "gate.py"
    f.write_text("def compute(x):\n    return x + 1\n", encoding="utf-8")
    tracker = ReadTracker()
    tracker.record_nav_only(f)

    edit = [{"path": "gate.py", "target": "return x + 1", "replacement": "return x + 2"}]
    blocked = apply_edits(edit, root=tmp_path, read_tracker=tracker, require_raw_read=True)
    assert blocked["applied"] == 0
    assert "Read-before-edit gate" in blocked["error"]
    assert "Raw target lines" in blocked["error"]
    assert "return x + 1" in blocked["error"]
    assert "return x + 2" not in f.read_text(encoding="utf-8")

    # A blocked attempt must NOT silently credit raw reads (security invariant).
    still_blocked = apply_edits(edit, root=tmp_path, read_tracker=tracker, require_raw_read=True)
    assert still_blocked["applied"] == 0

    # Explicit raw read unlocks the retry.
    read_slices([{"path": "gate.py", "start_line": 1, "end_line": 2}], root=tmp_path, read_tracker=tracker)
    retried = apply_edits(edit, root=tmp_path, read_tracker=tracker, require_raw_read=True)
    assert retried.get("error") is None
    assert retried["applied"] == 1
    assert "return x + 2" in f.read_text(encoding="utf-8")


def test_preflight_edits_reports_ready_needs_read_ambiguous_and_missing(tmp_path: Path) -> None:
    f = tmp_path / "app.py"
    f.write_text("A = 1\nif True:\n    B = 2\n    B = 2\n", encoding="utf-8")
    tracker = ReadTracker()

    pf = preflight_edits(
        [
            {"path": "app.py", "target": "A = 1"},
            {"path": "app.py", "target": "B = 2"},
            {"path": "app.py", "symbol": "missing_symbol"},
            {"path": "app.py", "start_line": 90, "end_line": 95},
        ],
        root=tmp_path,
        require_raw_read=True,
        read_tracker=tracker,
    )
    assert pf["ok"] is False
    statuses = [e["status"] for e in pf["edits"]]
    assert statuses == ["needs_read", "ambiguous", "not_found", "range_invalid"]
    assert "occurrences: L3, L4" in pf["edits"][1]["reason"]
    assert "fb_read_slices(" in pf["edits"][0]["reason"]

    read_slices(
        [{"path": "app.py", "start_line": 1, "end_line": 5}],
        root=tmp_path,
        read_tracker=tracker,
    )
    pf2 = preflight_edits(
        [
            {"path": "app.py", "target": "A = 1"},
            {"path": "app.py", "target": "B = 2"},
        ],
        root=tmp_path,
        require_raw_read=True,
        read_tracker=tracker,
    )
    assert pf2["edits"][0]["ok"] is True
    assert pf2["edits"][0]["span"] == [1, 1]
    assert pf2["edits"][1]["status"] == "ambiguous"
    assert pf2["ok"] is False


def test_mcp_preflight_and_best_effort_partial(tmp_path: Path, monkeypatch) -> None:
    from frostbyte.edit_guards import default_read_tracker

    monkeypatch.chdir(tmp_path)
    good = tmp_path / "good.py"
    dup = tmp_path / "dup.py"
    good.write_text("A = 1\n", encoding="utf-8")
    dup.write_text("X = 1\nX = 1\n", encoding="utf-8")
    default_read_tracker.record_raw(good, 1, 1)
    default_read_tracker.record_raw(dup, 1, 2)

    cfg = Config(data_dir=tmp_path / "data")
    pf_resp = handle_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "fb_preflight_edits",
                "arguments": {
                    "edits": [
                        {"path": "good.py", "target": "A = 1"},
                        {"path": "dup.py", "target": "X = 1"},
                    ]
                },
            },
        },
        cfg,
    )
    assert pf_resp is not None
    pf_txt = pf_resp["result"]["content"][0]["text"]
    assert "PREFLIGHT NEEDS_FIX: 1/2 edit(s) ready" in pf_txt
    assert "AMBIGUOUS" in pf_txt
    assert "occurrences: L1, L2" in pf_txt

    apply_resp = handle_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "fb_apply_edits",
                "arguments": {
                    "edits": [
                        {"path": "good.py", "target": "A = 1", "replacement": "A = 2"},
                        {"path": "dup.py", "target": "X = 1", "replacement": "X = 9"},
                    ]
                },
            },
        },
        cfg,
    )
    assert apply_resp is not None
    apply_txt = apply_resp["result"]["content"][0]["text"]
    assert "Applied 1 edit(s)" in apply_txt
    assert "PARTIAL: 1 edit(s) not applied" in apply_txt
    assert "matched 2 times" in apply_txt
    assert good.read_text(encoding="utf-8") == "A = 2\n"
    assert dup.read_text(encoding="utf-8") == "X = 1\nX = 1\n"


def test_classify_turn_kind_treats_local_validation_rejections_as_routine() -> None:
    contents = [{
        "role": "user",
        "parts": [{
            "functionResponse": {
                "name": "fb_apply_edits",
                "response": {
                    "error": (
                        "Atomic validation failed (no files modified):\n"
                        "- Edit #3: Read-before-edit gate: 'src/app.py' lines 4-5 were only seen via skeleton/outline"
                    )
                },
            }
        }],
    }]
    assert classify_turn_kind(contents) == "routine_tool"

    ambiguous = [{
        "role": "user",
        "parts": [{
            "functionResponse": {
                "name": "fb_apply_edits",
                "response": {
                    "error": "Atomic validation failed: target matched 2 times; refine target"
                },
            }
        }],
    }]
    assert classify_turn_kind(ambiguous) == "routine_tool"

    # Real executor failures remain tool_error.
    real_fail = [{
        "role": "user",
        "parts": [{
            "functionResponse": {
                "name": "fb_apply_edits",
                "response": {"output": "Traceback (most recent call last):\nValueError: boom"},
            }
        }],
    }]
    assert classify_turn_kind(real_fail) == "tool_error"

    generic_not_found = [{
        "role": "user",
        "parts": [{
            "functionResponse": {
                "name": "run_command",
                "response": {"output": "AssertionError: target not found in registry"},
            }
        }],
    }]
    assert classify_turn_kind(generic_not_found) == "tool_error"
