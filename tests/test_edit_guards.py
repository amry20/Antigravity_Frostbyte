"""Comprehensive unit & integration tests for the 4 mechanical anti-hallucination hard gates."""

from __future__ import annotations

from pathlib import Path

from frostbyte.composite_tools import apply_edits, batch_search, read_slices
from frostbyte.edit_guards import ReadTracker, SNAP_FUNCTION_SLACK_BYTES, check_python_local_imports


def test_gate1_blocks_edit_after_skeleton_or_outline_only(tmp_path: Path) -> None:
    target_file = tmp_path / "app.py"
    target_file.write_text(
        "def compute(x: int) -> int:\n"
        "    if x > 0:\n"
        "        return x + 1\n"
        "    return 0\n",
        encoding="utf-8",
    )
    tracker = ReadTracker()

    # 1. Inspect via skeleton=True -> labeled NAVIGATION ONLY and marks nav_only
    skel = read_slices([{"path": "app.py", "skeleton": True}], root=tmp_path, read_tracker=tracker)
    assert "SKELETON" in skel and "NAVIGATION ONLY" in skel

    # Attempting to edit immediately after skeleton-only MUST be blocked even when require_raw_read=False
    res_blocked = apply_edits(
        [{"path": "app.py", "target": "return x + 1", "replacement": "return x + 2"}],
        root=tmp_path,
        read_tracker=tracker,
    )
    assert res_blocked["applied"] == 0
    assert "Read-before-edit gate" in res_blocked["error"]
    assert "skeleton/outline" in res_blocked["error"]
    assert "return x + 1" in target_file.read_text(encoding="utf-8")

    # 2. Reading raw lines unlocks the edit cleanly
    raw = read_slices([{"path": "app.py", "start_line": 1, "end_line": 10}], root=tmp_path, read_tracker=tracker)
    assert "return x + 1" in raw

    res_ok = apply_edits(
        [{"path": "app.py", "target": "return x + 1", "replacement": "return x + 2"}],
        root=tmp_path,
        read_tracker=tracker,
        require_raw_read=True,
    )
    assert res_ok["applied"] == 1
    assert "return x + 2" in target_file.read_text(encoding="utf-8")

    # 3. Follow-up edit on the file we just wrote must NOT false-reject!
    res_followup = apply_edits(
        [{"path": "app.py", "target": "return x + 2", "replacement": "return x + 3"}],
        root=tmp_path,
        read_tracker=tracker,
        require_raw_read=True,
    )
    assert res_followup["applied"] == 1
    assert "return x + 3" in target_file.read_text(encoding="utf-8")


def test_gate1_blocks_edit_past_partial_truncation_and_allows_batch_search_coverage(tmp_path: Path) -> None:
    lines = [f"val_{i} = {i}  # padding text to fill byte budget nicely {i:04d}" for i in range(1, 140)]
    f = tmp_path / "big.py"
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tracker = ReadTracker()

    # Force a [PARTIAL] cap well before line 120
    partial_out = read_slices(
        [{"path": "big.py", "start_line": 1, "end_line": 135}],
        root=tmp_path,
        max_bytes=1200,
        read_tracker=tracker,
    )
    assert "[PARTIAL:" in partial_out

    # Editing line 125 (past partial cutoff) MUST be blocked!
    res_blocked = apply_edits(
        [{"path": "big.py", "target": lines[124], "replacement": "val_125 = 999"}],
        root=tmp_path,
        read_tracker=tracker,
    )
    assert res_blocked["applied"] == 0
    assert "Read-before-edit gate" in res_blocked["error"]
    assert "PARTIAL" in res_blocked["error"]

    # Reading line 125 via batch_search(context_lines=2) MUST satisfy ReadTracker (no false reject!)
    srch = batch_search(
        [{"pattern": "val_125", "path": "big.py"}],
        root=tmp_path,
        context_lines=2,
        read_tracker=tracker,
    )
    assert "val_125" in srch

    res_ok = apply_edits(
        [{"path": "big.py", "target": lines[124], "replacement": "val_125 = 999"}],
        root=tmp_path,
        read_tracker=tracker,
        require_raw_read=True,
    )
    assert res_ok["applied"] == 1


def test_gate1_invalidates_stale_read_after_external_disk_change(tmp_path: Path) -> None:
    f = tmp_path / "ext.py"
    f.write_text("x = 1\ny = 2\n", encoding="utf-8")
    tracker = ReadTracker()
    read_slices([{"path": "ext.py", "start_line": 1, "end_line": 5}], root=tmp_path, read_tracker=tracker)

    # Simulate external modification on disk (different size)
    f.write_text("x = 1\ny = 20000\nz = 3\n", encoding="utf-8")

    res_blocked = apply_edits(
        [{"path": "ext.py", "target": "y = 20000", "replacement": "y = 9"}],
        root=tmp_path,
        read_tracker=tracker,
        require_raw_read=True,
    )
    assert res_blocked["applied"] == 0
    assert "Read-before-edit gate" in res_blocked["error"]


def test_gate2_ast_local_import_guard_catches_hallucinated_symbol_and_allows_staged(tmp_path: Path) -> None:
    pkg = tmp_path / "mypkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "gateway.py").write_text(
        "class BYOMGatewayState:\n"
        "    pass\n\n"
        "def create_byom_server():\n"
        "    return None\n",
        encoding="utf-8",
    )
    (pkg / "dynamic_mod.py").write_text(
        "def __getattr__(name: str):\n"
        "    return name\n",
        encoding="utf-8",
    )
    caller = tmp_path / "test_caller.py"
    caller.write_text("import os\n", encoding="utf-8")

    # 1. Hallucinated symbol import is rejected atomically with real suggestions
    res_bad = apply_edits(
        [
            {
                "path": "test_caller.py",
                "target": "import os",
                "replacement": "import os\nfrom mypkg.gateway import BYOMGatewayServer",
            }
        ],
        root=tmp_path,
    )
    assert res_bad["applied"] == 0
    assert "ImportError guard" in res_bad["error"]
    assert "BYOMGatewayServer" in res_bad["error"]
    assert "BYOMGatewayState" in res_bad["error"] or "create_byom_server" in res_bad["error"]
    assert caller.read_text(encoding="utf-8") == "import os\n"

    # 2. Valid import passes cleanly
    res_good = apply_edits(
        [
            {
                "path": "test_caller.py",
                "target": "import os",
                "replacement": "import os\nfrom mypkg.gateway import create_byom_server",
            }
        ],
        root=tmp_path,
    )
    assert res_good["applied"] == 1

    # 3. Multi-file staged edit defining a new symbol in gateway.py and importing it in test_caller.py passes!
    res_staged = apply_edits(
        [
            {
                "path": "mypkg/gateway.py",
                "target": "def create_byom_server():\n    return None",
                "replacement": "def create_byom_server():\n    return None\n\ndef new_helper():\n    return 42",
            },
            {
                "path": "test_caller.py",
                "target": "from mypkg.gateway import create_byom_server",
                "replacement": "from mypkg.gateway import create_byom_server, new_helper",
            },
        ],
        root=tmp_path,
    )
    assert res_staged["applied"] == 2

    # 4. Dynamic module with __getattr__ does NOT cause false positives
    errs_dyn = check_python_local_imports(
        caller,
        "from mypkg.dynamic_mod import AnythingDynamic\n",
        "",
        root=tmp_path,
    )
    assert errs_dyn == []


def test_gate3_snap_to_function_boundary_finishes_small_func_and_caps_huge_func(tmp_path: Path) -> None:
    # Build a Python file where cap=1200 cuts right inside `medium_fn`, whose remaining lines are ~400 bytes (< 3 KB slack)
    parts = ["def filler_top():\n"]
    for i in range(18):
        parts.append(f"    v_{i} = 'xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'  # pad {i}\n")
    parts.append("    return v_0\n\n")
    parts.append("def medium_fn(a: int) -> int:\n")
    for i in range(12):
        parts.append(f"    step_{i} = a + {i}  # body line\n")
    parts.append("    return step_11\n\n")
    parts.append("def trailing_fn():\n")
    for i in range(20):
        parts.append(f"    t_{i} = 'yyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy'  # tail {i}\n")
    parts.append("    return 999\n")

    f = tmp_path / "funcs.py"
    f.write_text("".join(parts), encoding="utf-8")
    tracker = ReadTracker()

    out = read_slices(
        [{"path": "funcs.py", "start_line": 1, "end_line": 80}],
        root=tmp_path,
        max_bytes=2200,
        read_tracker=tracker,
    )
    # medium_fn MUST be snapped to its end (return step_11) instead of sliced mid-function!
    assert "return step_11" in out
    assert "snapped to end of 'medium_fn'" in out
    assert "return 999" not in out

    # Now build a giant 250-line function (> 10 KB) and ensure snap does NOT blow past SNAP_FUNCTION_SLACK_BYTES
    huge_lines = ["def giant_fn():\n"] + [f"    line_{i} = '{'z' * 60}'\n" for i in range(220)] + ["    return 0\n"]
    hf = tmp_path / "huge.py"
    hf.write_text("".join(huge_lines), encoding="utf-8")
    out_huge = read_slices(
        [{"path": "huge.py", "start_line": 1, "end_line": 230}],
        root=tmp_path,
        max_bytes=1200,
        read_tracker=tracker,
    )
    assert "[PARTIAL:" in out_huge
    assert "return 0" not in out_huge
    assert len(out_huge.encode("utf-8")) <= 1200 + SNAP_FUNCTION_SLACK_BYTES


def test_gate4_outline_and_skeleton_hard_labels(tmp_path: Path) -> None:
    f = tmp_path / "mod.py"
    f.write_text("def alpha(x: int) -> int:\n    return x * 2\n", encoding="utf-8")
    tracker = ReadTracker()

    out_outline = read_slices([{"path": "mod.py", "outline": True}], root=tmp_path, read_tracker=tracker)
    assert "OUTLINE \u2014 NAVIGATION ONLY" in out_outline

    out_skel = read_slices([{"path": "mod.py", "skeleton": True}], root=tmp_path, read_tracker=tracker)
    assert "SKELETON \u2014 NAVIGATION ONLY" in out_skel
