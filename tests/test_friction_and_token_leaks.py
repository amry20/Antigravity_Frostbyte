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
