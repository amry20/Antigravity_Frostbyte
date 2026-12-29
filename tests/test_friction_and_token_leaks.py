"""Regression tests for FrostByte self-inflicted token leaks and guard friction."""

from __future__ import annotations

from pathlib import Path

from frostbyte import hook, subagent_lock
from frostbyte.composite_tools import apply_edits
from frostbyte.config import Config
from frostbyte.context_store import ContextStore
from frostbyte.edit_guards import ReadTracker
from frostbyte.mitm_summarizer import _should_skip_presend_condense
from frostbyte.post_compact_continuity import (
    DEFAULT_POST_COMPACT_BUNDLE_MAX_CHARS,
    DEFAULT_POST_COMPACT_TAIL_TURNS,
    build_continuity_bundle,
)
from frostbyte.prompt_improve import should_trigger_auto_improve


def test_subagent_lock_allows_readonly_python_with_comparisons_and_blocks_mutations() -> None:
    readonly_py = (
        'from pathlib import Path\n'
        'p = Path(r"C:\\logs\\transcript.jsonl")\n'
        'lines = p.read_text(encoding="utf-8").splitlines()\n'
        'out = [ln.replace("a", "b") for i, ln in enumerate(lines) if i > 0]\n'
        'print(len(out))\n'
    )
    assert subagent_lock.check_subagent_lock_tamper(
        "fb_execute",
        {"language": "python", "code": readonly_py},
    ) is None

    for bad_py in (
        'Path("transcript.jsonl").write_text("tamper")',
        'open("transcript.jsonl", "a").write("x")',
        'import os; os.remove("transcript.jsonl")',
        'import subprocess; subprocess.run(["cmd", "/c", "del transcript.jsonl"])',
    ):
        res = subagent_lock.check_subagent_lock_tamper(
            "fb_execute",
            {"language": "python", "code": bad_py},
        )
        assert res is not None and res["decision"] == "deny", f"Expected deny for: {bad_py}"

    res_sh = subagent_lock.check_subagent_lock_tamper(
        "run_command",
        {"CommandLine": 'echo hijack >> "C:\\logs\\transcript.jsonl"'},
    )
    assert res_sh is not None and res_sh["decision"] == "deny"


def test_bm25_strips_metadata_from_query_hint_and_tops_up_tiny_hits(tmp_path: Path) -> None:
    store = ContextStore(tmp_path / "ctx.db")
    body_lines = [f"metric_{i}: turns={i} tokens={i * 100}" for i in range(1, 220)]
    body_lines.append("...ETADATA>\\nThe current local time is 2026-12-29")
    raw = "\n".join(body_lines)
    res = store.replace_output_with_bm25_chunks(
        raw,
        query_hint="<ADDITIONAL_METADATA>\nThe current local time is: 2026-12-29\n</ADDITIONAL_METADATA>\n",
        label="presend:call_mcp_tool",
        trigger_bytes=1024,
        return_budget=900,
    )
    assert res is not None
    assert "metric_1: turns=1 tokens=100" in res["text"]
    assert len(res["text"]) >= 250


def test_presend_condense_preserves_bounded_fb_execute_output() -> None:
    sample = "exit 0 · 8,000 B (raw 8,000 B, 145ms)\n" + ("row=ok\n" * 600)
    part = {"functionResponse": {"name": "call_mcp_tool", "response": {"output": sample}}}
    assert _should_skip_presend_condense("call_mcp_tool", "", sample, part) is True


def test_post_compact_bundle_default_is_lean_and_preserves_anchors() -> None:
    assert DEFAULT_POST_COMPACT_BUNDLE_MAX_CHARS == 10_000
    assert DEFAULT_POST_COMPACT_TAIL_TURNS == 3
    bundle = build_continuity_bundle(
        ground_truth_text="DECISION: never drop cache\nCOMMIT: d57bc3b\nFILE: src/frostbyte/hook.py",
        resume_journal_text="- #1 [edit] src/frostbyte/hook.py",
        working_set_text="GIT STATUS:\n## main\n" + ("diff line\n" * 1000),
        tail_text="USER: fix leaks\n" + ("assistant detail\n" * 1000),
    )
    assert len(bundle) <= 10_200
    assert "d57bc3b" in bundle
    assert "never drop cache" in bundle


def test_prompt_improve_auto_skips_critiques_and_anaphoric_followups() -> None:
    ok1, cls1 = should_trigger_auto_improve(
        "saya melihat ironi yang nyata untuk penghematan token. "
        "Hanya untuk tambah hook terkait pengingat cek git, kamu banyak melakukan turn, ini jelas pemborosan token nyata."
    )
    assert ok1 is False
    assert cls1.reason == "observational_critique"

    ok2, cls2 = should_trigger_auto_improve(
        "perbaiki semuanya. saya tidak suka cara kerja kalian yang membuat frostbyte ini malah jadi rusak dan boros token"
    )
    assert ok2 is False
    assert cls2.reason == "anaphoric_followup"

    # Genuine critique followed by an explicit imperative edit sentence still triggers.
    ok3, _ = should_trigger_auto_improve(
        "saya melihat bug di parser. Tolong perbaiki fungsi parse_header di src/frostbyte/hook.py"
    )
    assert ok3 is True


def test_pre_invocation_banner_is_compact_without_collab_boilerplate(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FROSTBYTE_HYBRID_PACK", "0")
    cfg = Config(data_dir=tmp_path / "data")
    payload = {
        "hook_event_name": "PreInvocation",
        "session_id": "lean-banner-sid",
        "cwd": str(tmp_path),
        "prompt": "Periksa fungsi foo di app.py",
    }
    res = hook.handle_pre_invocation(payload, config=cfg)
    steps = res.get("injectSteps") or []
    if steps:
        msg = steps[0].get("systemMessage", {}).get("systemMessage", "")
        assert "Verifier (default architecture C)" not in msg
        if "[FrostByte" in msg:
            assert "fb_sid=lean-banner-sid" in msg
            assert len(msg) < 120


def test_rollback_preserves_read_tracker_signature_without_reread_turn(tmp_path: Path) -> None:
    f = tmp_path / "sample.py"
    f.write_text("VALUE = 1\n", encoding="utf-8")
    tracker = ReadTracker()
    tracker.record_raw(f, 1, 1)

    res1 = apply_edits(
        [{"path": str(f), "target": "VALUE = 1", "replacement": "VALUE = 2"}],
        verify="python -c \"import sys; sys.exit(1)\"",
        rollback_on_verify_fail=True,
        require_raw_read=True,
        read_tracker=tracker,
    )
    assert res1.get("rolled_back") is True
    assert f.read_text(encoding="utf-8") == "VALUE = 1\n"

    # Retrying the edit immediately without a wasted re-read turn must NOT trip the read-before-edit gate.
    res2 = apply_edits(
        [{"path": str(f), "target": "VALUE = 1", "replacement": "VALUE = 3"}],
        verify="python -c \"import sys; sys.exit(0)\"",
        rollback_on_verify_fail=True,
        require_raw_read=True,
        read_tracker=tracker,
    )
    assert res2.get("error") is None
    assert res2.get("applied") == 1
    assert f.read_text(encoding="utf-8") == "VALUE = 3\n"


def test_apply_edits_multi_line_ranges_same_file_bottom_up_no_line_shift(tmp_path: Path) -> None:
    f = tmp_path / "multi.py"
    f.write_text(
        "def first() -> int:\n"
        "    return 1\n"
        "\n"
        "def second() -> int:\n"
        "    return 2\n",
        encoding="utf-8",
    )
    tracker = ReadTracker()
    tracker.record_raw(f, 1, 5)

    # Edit #1 inserts +3 lines above Edit #2; bottom-up application must avoid line-shift corruption.
    res = apply_edits(
        [
            {
                "path": str(f),
                "start_line": 1,
                "end_line": 2,
                "replacement": "def first() -> int:\n    a = 10\n    b = 20\n    c = 30\n    return a + b + c",
            },
            {
                "path": str(f),
                "start_line": 4,
                "end_line": 5,
                "replacement": "def second() -> int:\n    return 200",
            },
        ],
        check_syntax=True,
        require_raw_read=True,
        read_tracker=tracker,
    )
    assert res.get("error") is None
    assert res.get("applied") == 2
    txt = f.read_text(encoding="utf-8")
    assert "return a + b + c" in txt
    assert "return 200" in txt

    # Overlapping line ranges on the same file must fail cleanly before touching disk.
    tracker.record_raw(f, 1, 10)
    res_overlap = apply_edits(
        [
            {"path": str(f), "start_line": 1, "end_line": 3, "replacement": "# a"},
            {"path": str(f), "start_line": 3, "end_line": 5, "replacement": "# b"},
        ],
        require_raw_read=True,
        read_tracker=tracker,
    )
    assert res_overlap.get("applied") == 0
    assert "overlapping line ranges" in str(res_overlap.get("error") or "")


def test_mcp_fb_apply_edits_defaults_to_no_rollback_on_verify_fail(tmp_path: Path) -> None:
    from frostbyte.edit_guards import default_read_tracker
    from frostbyte.mcp_server import handle_mcp_request

    f = tmp_path / "keep_on_verify_fail.py"
    f.write_text("X = 1\n", encoding="utf-8")
    default_read_tracker.record_raw(f, 1, 1)

    cfg = Config(data_dir=tmp_path / "data")
    resp = handle_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "fb_apply_edits",
                "arguments": {
                    "edits": [{"path": str(f), "target": "X = 1", "replacement": "X = 2"}],
                    "verify": "python -c \"import sys; sys.exit(1)\"",
                },
            },
        },
        cfg=cfg,
    )
    assert resp is not None
    # File stays updated on disk (default rollback_on_verify_fail=False) so caller only fixes the 1 failing item.
    assert f.read_text(encoding="utf-8") == "X = 2\n"
    txt = str(resp.get("result", {}).get("content", [{}])[0].get("text", ""))
    assert "rolled back on verify fail" not in txt


def test_shaping_config_migrates_legacy_v1_defaults_but_preserves_custom(tmp_path: Path) -> None:
    import json
    from frostbyte.generation_shaper import (
        SHAPING_CONFIG_FILENAME,
        SHAPING_CONFIG_SCHEMA_VERSION,
        load_shaping_config,
    )

    legacy = {
        "post_compact_bundle_max_chars": 56000,
        "post_compact_tail_turns": 5,
        "presend_condense_min_chars": 4096,
        "thinking_budget_cap": 2048,
    }
    (tmp_path / SHAPING_CONFIG_FILENAME).write_text(json.dumps(legacy), encoding="utf-8")
    cfg = load_shaping_config(tmp_path)
    assert cfg["config_schema_version"] == SHAPING_CONFIG_SCHEMA_VERSION
    assert cfg["post_compact_bundle_max_chars"] == 10000
    assert cfg["post_compact_tail_turns"] == 3
    assert cfg["presend_condense_min_chars"] == 12288
    assert cfg["thinking_budget_cap"] == 2048

    v2 = {"config_schema_version": 2, "post_compact_bundle_max_chars": 20000}
    (tmp_path / SHAPING_CONFIG_FILENAME).write_text(json.dumps(v2), encoding="utf-8")
    cfg2 = load_shaping_config(tmp_path)
    assert cfg2["post_compact_bundle_max_chars"] == 20000


def test_presend_condense_skips_bounded_frostbyte_mcp_outputs() -> None:
    sample_slices = "### src/frostbyte/hook.py:1-80 (of 5676)\n" + ("1: x = 1\n" * 600)
    assert _should_skip_presend_condense("call_mcp_tool", "", sample_slices, None) is True
    sample_search = "## `needle` (3 hits)\n" + ("src/a.py:1: needle\n" * 300)
    assert _should_skip_presend_condense("call_mcp_tool", "", sample_search, None) is True


def test_continuity_reconciles_stale_uncommitted_writes_on_clean_git_repo(tmp_path: Path) -> None:
    import subprocess
    from frostbyte.post_compact_continuity import _reconcile_ground_truth_with_git_status

    subprocess.run(["git", "init"], cwd=str(tmp_path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(tmp_path), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(tmp_path), check=True, capture_output=True)
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.py"], cwd=str(tmp_path), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(tmp_path), check=True, capture_output=True)

    stale_gt = (
        "VERIFIED_WRITES:\n"
        "  - [VERIFIED_WRITTEN] a.py\n"
        "WRITES_SINCE_LAST_COMMIT (UNCOMMITTED — do NOT claim working tree is clean):\n"
        "  - [UNCOMMITTED] a.py\n"
        "RECENT_COMMAND_OUTCOMES:\n"
        "  - [CMD_OK] pytest\n"
    )
    reconciled = _reconcile_ground_truth_with_git_status(stale_gt, str(tmp_path))
    assert "WRITES_SINCE_LAST_COMMIT" not in reconciled
    assert "[UNCOMMITTED] a.py" not in reconciled
    assert "[VERIFIED_WRITTEN] a.py" in reconciled
    assert "[CMD_OK] pytest" in reconciled


def test_sandbox_execute_code_sets_utf8_on_windows() -> None:
    from frostbyte.sandbox import execute_code

    res = execute_code("python", "print('ok \\ufffd \\u2192 \\u2713')")
    assert res.exit_code == 0
    assert "ok" in res.output


def test_prompt_improve_skips_skeptical_doubt_statement_without_imperative() -> None:
    from frostbyte.prompt_improve import classify_prompt

    res = classify_prompt(
        "saya belum yakin tool_error dan boros token, serta AI tidak efektif dan efisien masih terjadi frostbyte."
    )
    assert res.action == "skip_pure_question"
    res_imp = classify_prompt("saya belum yakin, tolong perbaiki tool_error di frostbyte")
    assert res_imp.action == "improve"


def test_read_slices_symbol_mode_unlocks_gate1_without_redundant_reread(tmp_path: Path) -> None:
    from frostbyte.composite_tools import read_slices
    from frostbyte.edit_guards import ReadTracker

    f = tmp_path / "sym_unlock.py"
    f.write_text("def greet(name: str) -> str:\n    return f'hi {name}'\n", encoding="utf-8")
    tracker = ReadTracker()
    out = read_slices(
        [{"path": str(f), "symbol": "greet"}],
        read_tracker=tracker,
    )
    assert "[frostbyte symbol: greet L1-L2" in out
    res = apply_edits(
        [{"path": str(f), "target": "return f'hi {name}'", "replacement": "return f'hello {name}'"}],
        require_raw_read=True,
        read_tracker=tracker,
    )
    assert res.get("error") is None
    assert res.get("applied") == 1
    assert "hello" in f.read_text(encoding="utf-8")


def test_hook_drops_noop_smart_collab_advisory(tmp_path: Path, monkeypatch) -> None:
    from frostbyte import collab_blackboard, hook

    cdir = tmp_path / "collab"
    ws = tmp_path / "ws"
    ws.mkdir()
    sid = "sess-noop-advisory"
    collab_blackboard.add_advisory_note(
        sid,
        text="No intervention needed - continue current task.",
        purpose="consult",
        source="reviewer",
        model="gemini-3-flash",
        base_dir=cdir,
    )
    monkeypatch.setenv("FROSTBYTE_ARCHITECTURE", "verifier")
    monkeypatch.setattr(collab_blackboard, "resolve_collab_dir", lambda: cdir)
    res = hook.handle_pre_invocation(
        {
            "conversationId": sid,
            "invocationNumber": 1,
            "prompt": "lanjut",
            "cwd": str(ws),
        }
    )
    injected = "\n".join(
        str(s.get("systemMessage", {}).get("systemMessage", ""))
        for s in (res.get("injectSteps") or [])
        if isinstance(s, dict)
    )
    assert "No intervention needed" not in injected
    assert "FrostByte Smart Collab Advisory" not in injected


def test_gate1_preserves_shifted_raw_ranges_after_line_inserting_multifile_edit(tmp_path: Path) -> None:
    from frostbyte.edit_guards import ReadTracker

    f1 = tmp_path / "alpha.py"
    f2 = tmp_path / "beta.py"
    f1.write_text("\n".join(f"X_{i} = {i}" for i in range(1, 21)) + "\n", encoding="utf-8")
    f2.write_text("B = 1\n", encoding="utf-8")

    tracker = ReadTracker()
    tracker.record_raw(f1, 1, 4)
    tracker.record_raw(f1, 16, 20)
    tracker.record_raw(f2, 1, 1)

    r1 = apply_edits(
        [
            {"path": str(f1), "target": "X_2 = 2", "replacement": "X_2 = 2\nX_2A = 21\nX_2B = 22"},
            {"path": str(f2), "target": "B = 1", "replacement": "B = 2"},
        ],
        require_raw_read=True,
        read_tracker=tracker,
    )
    assert r1.get("error") is None and r1.get("applied") == 2

    r2 = apply_edits(
        [{"path": str(f1), "target": "X_18 = 18", "replacement": "X_18 = 180"}],
        require_raw_read=True,
        read_tracker=tracker,
    )
    assert r2.get("error") is None and r2.get("applied") == 1

    r3 = apply_edits(
        [{"path": str(f1), "target": "X_10 = 10", "replacement": "X_10 = 100"}],
        require_raw_read=True,
        read_tracker=tracker,
    )
    assert r3.get("applied") == 0
    assert "Read-before-edit gate" in str(r3.get("error") or "")


def test_mitm_watchdog_respects_bg_verifier_disabled_in_verifier_mode(tmp_path: Path, monkeypatch) -> None:
    import json
    from unittest.mock import patch
    from frostbyte import collab_blackboard, smart_router
    from frostbyte.generation_shaper import SHAPING_CONFIG_FILENAME
    from frostbyte.mitm_pipeline import MitmPipeline

    mitm_dir = tmp_path / "mitm"
    mitm_dir.mkdir()
    (mitm_dir / SHAPING_CONFIG_FILENAME).write_text(
        json.dumps({"config_schema_version": 2, "bg_verifier_enabled": False}),
        encoding="utf-8",
    )
    monkeypatch.setenv("FROSTBYTE_ARCHITECTURE", "verifier")
    monkeypatch.setenv("FROSTBYTE_COLLAB_DIR", str(tmp_path / "collab"))
    pipe = MitmPipeline(mitm_dir=mitm_dir)

    with patch.object(smart_router, "auto_route_policy", return_value=(True, "smart")), \
         patch.object(collab_blackboard, "record_telemetry_signal", return_value={"can_consult": True, "stuck_reason": "tool_error_streak"}), \
         patch.object(smart_router, "trigger_collab_job_thread") as m_thr:
        pipe._maybe_trigger_collab_watchdog(
            {"session_id": "s-nobg", "turn_kind": "tool_error", "output_tokens": 500, "thoughts_tokens": 100}
        )
        m_thr.assert_not_called()
