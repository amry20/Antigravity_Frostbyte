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
        max_bytes=1850,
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


# ---------------------------------------------------------------------------
# Gate 5: AST Typed-Attribute & Keyword-Argument Guard + create_if_missing
# ---------------------------------------------------------------------------


def _setup_typed_pkg(tmp_path: Path) -> tuple[Path, Path]:
    pkg = tmp_path / "mypkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    models_py = pkg / "models.py"
    models_py.write_text(
        "from dataclasses import dataclass, field\n\n"
        "@dataclass\n"
        "class ProviderCfg:\n"
        "    id: str\n"
        "    base_url: str\n"
        "    enabled: bool = True\n\n"
        "    def compute(self, timeout: float = 5.0) -> str:\n"
        "        return self.base_url\n\n"
        "@dataclass\n"
        "class RoutingCfg:\n"
        "    default_model: str = ''\n"
        "    background_model: str = ''\n"
        "    fallback_order: list[str] = field(default_factory=list)\n\n"
        "@dataclass\n"
        "class Target:\n"
        "    provider: ProviderCfg\n"
        "    providers: list[ProviderCfg] = field(default_factory=list)\n\n"
        "def helper(url: str, *, retries: int = 2) -> str:\n"
        "    return url\n\n"
        "def flexible_fn(url: str, **kwargs) -> str:\n"
        "    return url\n\n"
        "class DynamicObj:\n"
        "    def __getattr__(self, name: str):\n"
        "        return name\n",
        encoding="utf-8",
    )
    app_py = pkg / "app.py"
    app_py.write_text(
        "from .models import ProviderCfg, RoutingCfg, Target, helper, flexible_fn, DynamicObj\n\n"
        "def run(provider: ProviderCfg, target: Target) -> str:\n"
        "    return provider.id\n",
        encoding="utf-8",
    )
    return models_py, app_py


def test_gate5_blocks_hallucinated_attr_chain_and_loop(tmp_path: Path) -> None:
    _, app_py = _setup_typed_pkg(tmp_path)
    tracker = ReadTracker()
    read_slices([{"path": str(app_py), "start_line": 1, "end_line": 20}], read_tracker=tracker)

    # 1. Direct typed attribute hallucination (e.g. provider.preset)
    r1 = apply_edits(
        [{"path": str(app_py), "target": "return provider.id", "replacement": "return provider.preset"}],
        root=tmp_path, require_raw_read=True, read_tracker=tracker,
    )
    assert r1["applied"] == 0
    assert "AttrError guard" in r1["error"]
    assert "ProviderCfg" in r1["error"] and "preset" in r1["error"]

    # 2. Chained attribute hallucination (target.provider.preset)
    r2 = apply_edits(
        [{"path": str(app_py), "target": "return provider.id", "replacement": "return target.provider.preset"}],
        root=tmp_path, require_raw_read=True, read_tracker=tracker,
    )
    assert r2["applied"] == 0
    assert "AttrError guard" in r2["error"] and "preset" in r2["error"]

    # 3. Loop variable over list[ProviderCfg]
    r3 = apply_edits(
        [{
            "path": str(app_py),
            "target": "return provider.id",
            "replacement": "for p in target.providers:\n        _ = p.preset\n    return provider.id",
        }],
        root=tmp_path, require_raw_read=True, read_tracker=tracker,
    )
    assert r3["applied"] == 0
    assert "AttrError guard" in r3["error"] and "preset" in r3["error"]


def test_gate5_blocks_hallucinated_dataclass_func_and_method_kwargs(tmp_path: Path) -> None:
    _, app_py = _setup_typed_pkg(tmp_path)
    tracker = ReadTracker()
    read_slices([{"path": str(app_py), "start_line": 1, "end_line": 20}], read_tracker=tracker)

    # 1. Dataclass constructor bad kwarg (RoutingCfg(fast_model=...))
    r1 = apply_edits(
        [{"path": str(app_py), "target": "return provider.id", "replacement": "rc = RoutingCfg(fast_model='x')\n    return rc.default_model"}],
        root=tmp_path, require_raw_read=True, read_tracker=tracker,
    )
    assert r1["applied"] == 0
    assert "KwargError guard" in r1["error"] and "fast_model" in r1["error"]

    # 2. Local function bad kwarg
    r2 = apply_edits(
        [{"path": str(app_py), "target": "return provider.id", "replacement": "return helper('x', retri=3)"}],
        root=tmp_path, require_raw_read=True, read_tracker=tracker,
    )
    assert r2["applied"] == 0
    assert "KwargError guard" in r2["error"] and "retri" in r2["error"] and "retries" in r2["error"]

    # 3. Method bad kwarg on typed object
    r3 = apply_edits(
        [{"path": str(app_py), "target": "return provider.id", "replacement": "return provider.compute(timeot=1.0)"}],
        root=tmp_path, require_raw_read=True, read_tracker=tracker,
    )
    assert r3["applied"] == 0
    assert "KwargError guard" in r3["error"] and "timeot" in r3["error"] and "timeout" in r3["error"]


def test_gate5_staged_multifile_and_zero_false_positives(tmp_path: Path) -> None:
    models_py, app_py = _setup_typed_pkg(tmp_path)
    tracker = ReadTracker()
    read_slices(
        [{"path": str(models_py), "start_line": 1, "end_line": 40}, {"path": str(app_py), "start_line": 1, "end_line": 20}],
        read_tracker=tracker,
    )

    # Multi-file staged: adding preset field to ProviderCfg + using provider.preset in same batch PASSES
    r_staged = apply_edits(
        [
            {"path": str(models_py), "target": "    enabled: bool = True", "replacement": "    enabled: bool = True\n    preset: str = ''"},
            {"path": str(app_py), "target": "return provider.id", "replacement": "d = DynamicObj()\n    _ = d.anything_dynamic\n    _ = flexible_fn('u', arbitrary_kw=1)\n    return provider.preset"},
        ],
        root=tmp_path, require_raw_read=True, read_tracker=tracker,
    )
    assert r_staged.get("error") is None
    assert r_staged["applied"] == 2


def test_apply_edits_create_if_missing_runs_gate2_and_gate5_and_rollbacks(tmp_path: Path) -> None:
    _setup_typed_pkg(tmp_path)
    new_file = tmp_path / "mypkg" / "brand_new.py"

    # Without create_if_missing -> rejected
    r_no = apply_edits([{"path": str(new_file), "replacement": "x = 1\n"}], root=tmp_path)
    assert r_no["applied"] == 0 and "file not found" in r_no["error"]
    assert not new_file.exists()

    # With create_if_missing=True + bad import -> Gate #2 rejects, file not created
    r_imp = apply_edits(
        [{"path": str(new_file), "replacement": "from .models import MissingSymbol\n", "create_if_missing": True}],
        root=tmp_path, require_raw_read=True,
    )
    assert r_imp["applied"] == 0 and "ImportError guard" in r_imp["error"]
    assert not new_file.exists()

    # With create_if_missing=True + bad kwarg -> Gate #5 rejects, file not created
    r_kw = apply_edits(
        [{"path": str(new_file), "replacement": "from .models import RoutingCfg\nc = RoutingCfg(fast_model='bad')\n", "create_if_missing": True}],
        root=tmp_path, require_raw_read=True,
    )
    assert r_kw["applied"] == 0 and "KwargError guard" in r_kw["error"]
    assert not new_file.exists()

    # Valid new file with failing verify + rollback_on_verify_fail -> unlinks newly created file!
    r_rb = apply_edits(
        [{"path": str(new_file), "replacement": "from .models import RoutingCfg\nc = RoutingCfg(default_model='ok')\n", "create_if_missing": True}],
        root=tmp_path, require_raw_read=True, verify="python -c \"import sys; sys.exit(1)\"", rollback_on_verify_fail=True,
    )
    assert r_rb.get("rolled_back") is True
    assert not new_file.exists()

    # Valid new file -> created cleanly
    r_ok = apply_edits(
        [{"path": str(new_file), "replacement": "from .models import RoutingCfg\nc = RoutingCfg(default_model='ok')\n", "create_if_missing": True}],
        root=tmp_path, require_raw_read=True,
    )
    assert r_ok.get("error") is None and r_ok["applied"] == 1
    assert new_file.is_file()


def test_read_slices_multi_slice_fairness_does_not_drop_second_slice(tmp_path: Path) -> None:
    f1 = tmp_path / "first.py"
    f2 = tmp_path / "second.py"
    f1.write_text("\n".join(f"a_{i} = {i}  # first file line" for i in range(90)), encoding="utf-8")
    f2.write_text("\n".join(f"b_{i} = {i}  # second file line" for i in range(180)), encoding="utf-8")

    # Under 8192 B cap, f1 uses ~2.6 KB -> f2 gets remaining ~5.5 KB as clean partial instead of being dropped!
    out = read_slices(
        [{"path": str(f1), "start_line": 1, "end_line": 90}, {"path": str(f2), "start_line": 1, "end_line": 180}],
        max_bytes=8192,
    )
    assert "### " in out and "first.py" in out and "second.py" in out
    assert "b_0 = 0" in out
    assert "[PARTIAL:" in out


def test_read_tracker_snapshot_and_state_summary_list_dict_malformed_and_cli(
    tmp_path: Path, capsys
) -> None:
    import json
    from frostbyte.cli import main as cli_main
    from frostbyte.edit_guards import load_read_tracker_state_summary

    f1 = tmp_path / "alpha.py"
    f2 = tmp_path / "beta.py"
    f1.write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    f2.write_text("x = 1\ny = 2\n", encoding="utf-8")
    persist = tmp_path / "read_tracker_state.json"

    # 1. In-memory snapshot + canonical persisted list format
    tracker = ReadTracker(persist_path=persist)
    tracker.record_raw(f1, 1, 3, partial_cutoff=3)
    tracker.record_nav_only(f2)
    snap = tracker.snapshot()
    assert snap["v"] == 1
    assert snap["count"] == 2
    assert any(k.endswith("alpha.py") and v["raw_ranges"] == [[1, 3]] and v["partial_cutoff"] == 3 for k, v in snap["files"].items())
    assert any(k.endswith("beta.py") and v["nav_only"] is True for k, v in snap["files"].items())

    # Persisted format remains backward-compatible list schema
    raw_disk = json.loads(persist.read_text(encoding="utf-8"))
    assert isinstance(raw_disk["files"], list)
    summary_list = load_read_tracker_state_summary(persist)
    assert summary_list["v"] == 1
    assert summary_list["count"] == 1
    assert isinstance(summary_list["files"], dict)
    only_entry = next(iter(summary_list["files"].values()))
    assert only_entry["raw_ranges"] == [[1, 3]]
    assert isinstance(only_entry["sig"], str) and only_entry["sig"].startswith("sha256:") and len(only_entry["sig"]) == 71

    # 2. Dict format tolerance
    dict_path = tmp_path / "dict_state.json"
    dict_path.write_text(
        json.dumps({
            "v": 1,
            "files": {
                "src/foo.py": {"raw_ranges": [[10, 20], [21, 30]], "nav_only": False, "partial_cutoff": 30, "sig": [100, 50]},
            },
        }),
        encoding="utf-8",
    )
    summary_dict = load_read_tracker_state_summary(dict_path)
    assert summary_dict["count"] == 1
    assert summary_dict["files"]["src/foo.py"]["raw_ranges"] == [[10, 30]]
    assert summary_dict["files"]["src/foo.py"]["partial_cutoff"] == 30

    # 3. Malformed / missing file fail-safe
    bad_path = tmp_path / "bad_state.json"
    bad_path.write_text("{not valid json", encoding="utf-8")
    assert load_read_tracker_state_summary(bad_path) == {"v": 1, "count": 0, "files": {}}
    assert load_read_tracker_state_summary(tmp_path / "missing.json") == {"v": 1, "count": 0, "files": {}}

    # 4. CLI frostbyte read-tracker --json and plain text output
    rc_json = cli_main(["read-tracker", "--json", "--path", str(persist)])
    assert rc_json == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["v"] == 1
    assert cli_out["count"] == 1
    assert any(k.endswith("alpha.py") for k in cli_out["files"])

    rc_txt = cli_main(["read-tracker", "--path", str(persist)])
    assert rc_txt == 0
    txt_out = capsys.readouterr().out
    assert "ReadTracker (1 file(s))" in txt_out
    assert "L1-3" in txt_out


def test_read_slices_elastic_bounded_multi_slice_avoids_reread_while_guarding_unbounded(
    tmp_path: Path,
) -> None:
    # 3 short explicit ranges (~2.8 KB each = ~8.4 KB total): elastic cap (11,264 B) completes in 1 turn
    files = []
    for idx in range(3):
        p = tmp_path / f"part_{idx}.py"
        lines = [f"v_{idx}_{i} = {i}  # " + ("x" * 35) for i in range(1, 51)]
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        files.append(p)

    tracker = ReadTracker()
    out = read_slices(
        [{"path": str(p), "start_line": 1, "end_line": 50} for p in files],
        read_tracker=tracker,
    )
    assert "[PARTIAL:" not in out
    for idx, p in enumerate(files):
        assert f"v_{idx}_50 = 50" in out
        assert tracker.check_edit(p, display_path=p.name, target_start=45, target_end=50, require_raw_read=True) is None

    # Whole-file multi-slice fits cleanly within SAFE_NO_SPILL_MAX_BYTES (10,000 B) without spilling
    out_unbounded = read_slices([{"path": str(p)} for p in files])
    assert len(out_unbounded.encode("utf-8")) <= 10000
    assert "[PARTIAL:" not in out_unbounded

    # Wide multi-slice (>10 KB total) stays strictly within SAFE_NO_SPILL_MAX_BYTES (10,000 B) and emits concise [PARTIAL:]
    wide_a = tmp_path / "wide_a.py"
    wide_b = tmp_path / "wide_b.py"
    wide_a.write_text("\n".join(f"wa_{i} = {i}  # " + ("w" * 35) for i in range(1, 161)) + "\n", encoding="utf-8")
    wide_b.write_text("\n".join(f"wb_{i} = {i}  # " + ("w" * 35) for i in range(1, 161)) + "\n", encoding="utf-8")
    out_wide = read_slices([
        {"path": str(wide_a), "start_line": 1, "end_line": 150},
        {"path": str(wide_b), "start_line": 1, "end_line": 150},
    ])
    assert len(out_wide.encode("utf-8")) <= 10000
    assert "[PARTIAL:" in out_wide
    # Verify compact [PARTIAL:] notice stays concise (excluding absolute path length) and retains skeleton=true hint
    partial_line = next(ln for ln in out_wide.splitlines() if ln.startswith("[PARTIAL:"))
    assert (len(partial_line) - len(str(wide_a))) < 180
    assert "start_line=" in partial_line
    assert "skeleton=true" in partial_line


def test_read_slices_sibling_tail_finish_avoids_tiny_chop(tmp_path: Path) -> None:
    # With max_bytes=4096 and 2 slices: sibling_floor=1600 -> item_limit=2496.
    # Slice 1 is ~2750 B (only ~254 B over item_limit <= 512 B) and Slice 2 is ~800 B -> both finish cleanly!
    s1 = tmp_path / "s1.py"
    s2 = tmp_path / "s2.py"
    s1.write_text("\n".join(f"s1_{i:02d} = {i}  # " + ("a" * 36) for i in range(1, 51)) + "\n", encoding="utf-8")
    s2.write_text("\n".join(f"s2_{i:02d} = {i}  # short" for i in range(1, 21)) + "\n", encoding="utf-8")

    out = read_slices(
        [
            {"path": str(s1), "start_line": 1, "end_line": 50},
            {"path": str(s2), "start_line": 1, "end_line": 20},
        ],
        max_bytes=4096,
    )
    assert "[PARTIAL:" not in out
    assert "s1_50 = 50" in out
    assert "s2_20 = 20" in out
    assert len(out.encode("utf-8")) <= 4096


def test_mcp_fb_read_slices_applies_elastic_bounded_multi_slice_cap(tmp_path: Path) -> None:
    """End-to-end MCP regression: fb_read_slices must use _compute_default_slice_max_bytes instead of hardcoded 6 KB."""
    from frostbyte.config import Config
    from frostbyte.context_store import ContextStore
    from frostbyte.mcp_server import _reset_turn_slice_budget, handle_mcp_request

    files = []
    for idx in range(3):
        p = tmp_path / f"mcp_part_{idx}.py"
        lines = [f"m_{idx}_{i} = {i}  # " + ("k" * 35) for i in range(1, 51)]
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        files.append(p)

    cfg = Config(data_dir=tmp_path / "data")
    store = ContextStore(cfg.context_db_path)
    _reset_turn_slice_budget()
    resp = handle_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 42,
            "method": "tools/call",
            "params": {
                "name": "fb_read_slices",
                "arguments": {
                    "requests": [{"path": str(p), "start_line": 1, "end_line": 50} for p in files],
                },
            },
        },
        cfg,
        store=store,
    )
    txt = resp["result"]["content"][0]["text"]
    assert len(txt.encode("utf-8")) > 6144
    assert len(txt.encode("utf-8")) <= 11264
    assert "[PARTIAL:" not in txt
    for idx in range(3):
        assert f"m_{idx}_50 = 50" in txt


def test_read_tracker_persist_keeps_low_line_ranges_with_many_high_ranges(tmp_path: Path) -> None:
    """Regression: persisted raw_ranges must not drop low-line credit when >32 high ranges exist."""
    f = tmp_path / "big.py"
    f.write_text("\n".join(f"x{i} = {i}" for i in range(1, 5001)) + "\n", encoding="utf-8")
    persist = tmp_path / "read_tracker_state.json"

    tracker = ReadTracker(persist_path=persist)
    for i in range(32):
        start = 1000 + i * 100
        tracker.record_raw(f, start, start + 9)
    tracker.record_raw(f, 54, 76)

    assert tracker.check_edit(
        f, display_path="big.py", target_start=54, target_end=76, require_raw_read=True
    ) is None

    reloaded = ReadTracker(persist_path=persist)
    assert reloaded.check_edit(
        f, display_path="big.py", target_start=54, target_end=76, require_raw_read=True
    ) is None
    assert reloaded.check_edit(
        f, display_path="big.py", target_start=1000, target_end=1009, require_raw_read=True
    ) is None
    assert reloaded.check_edit(
        f, display_path="big.py", target_start=90, target_end=95, require_raw_read=True
    ) is not None

    ReadTracker(persist_path=persist).clear()
    assert reloaded.check_edit(
        f, display_path="big.py", target_start=54, target_end=76, require_raw_read=True
    ) is not None


def test_read_tracker_rejects_same_size_same_mtime_content_change(tmp_path: Path) -> None:
    """Reviewer High-Priority: revision identity must hash file bytes, not rely on (mtime_ns, size)."""
    import json
    import os
    from frostbyte.edit_guards import content_sig_from_bytes

    f = tmp_path / "same_meta.py"
    original = "value = 111\nother = 222\n"
    f.write_text(original, encoding="utf-8")
    st_before = f.stat()
    persist = tmp_path / "rt_digest.json"

    tracker = ReadTracker(persist_path=persist)
    tracker.record_raw(f, 1, 2)
    assert tracker.check_edit(f, display_path="same_meta.py", target_start=1, target_end=2, require_raw_read=True) is None

    # Mutate content with IDENTICAL byte size and RESTORED exact mtime_ns
    mutated = "value = 999\nother = 222\n"
    assert len(mutated.encode("utf-8")) == len(original.encode("utf-8"))
    f.write_text(mutated, encoding="utf-8")
    os.utime(f, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
    st_after = f.stat()
    assert st_after.st_size == st_before.st_size
    assert st_after.st_mtime_ns == st_before.st_mtime_ns

    # Must detect content change fail-closed despite identical (mtime_ns, size)
    assert tracker.check_edit(f, display_path="same_meta.py", target_start=1, target_end=2, require_raw_read=True) is not None

    # record_verified_slices_detailed must also reject stale digest with identical (mtime_ns, size)
    old_sig = content_sig_from_bytes(original.encode("utf-8"))
    block = "1: value = 111\n2: other = 222"
    accepted_stale = tracker.record_verified_slices_detailed(
        [(f, 1, 2, old_sig, block)],
        rendered=block,
        base_root=tmp_path,
    )
    assert accepted_stale == []

    # Legacy 2-int [mtime_ns, size] signature must be rejected fail-closed in persisted snapshots
    legacy_persist = tmp_path / "rt_legacy.json"
    legacy_persist.write_text(
        json.dumps({"v": 1, "files": [{"key": str(f.resolve()).lower(), "sig": [st_after.st_mtime_ns, st_after.st_size], "raw_ranges": [[1, 2]]}]}),
        encoding="utf-8",
    )
    legacy_tracker = ReadTracker(persist_path=legacy_persist)
    assert legacy_tracker.check_edit(f, display_path="same_meta.py", target_start=1, target_end=2, require_raw_read=True) is not None




