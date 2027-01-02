"""Deterministic regression guards for Head-Shot active-context anti-re-read.

Covers all criteria from Reviewer Chat.md (2027-01-02 02:25 WIB):
- edit failed due to whitespace even though verbatim tail is already delivered;
- repeated duplicate read calls (effective intervention, not bypassable warning);
- content mutation with identical size and identical mtime_ns (SHA-256 invalidation);
- partial overlap (fetches only uncovered segments without dropping context);
- lost context (compaction epoch & concurrent/different sessions);
- partial / truncated / redacted / unverified delivery payload;
- legitimate reads that MUST NOT be blocked (user re-read request, derived views,
  uncovered ranges, symbol coverage);
- telemetry separation (duplicate target read NEVER reported as pack_used savings).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from frostbyte import composite_tools, edit_guards, headshot, headshot_anti_reread, hook
from frostbyte.config import Config


def _make_verbatim_slice(path: Path, start_line: int, end_line: int, *, rel_path: str | None = None, **extra):
    lines = path.read_text(encoding="utf-8").splitlines()
    block = "\n".join(f"{ln}: {lines[ln - 1]}" for ln in range(start_line, end_line + 1))
    sig = edit_guards._file_sig(path)
    out = {
        "path": rel_path or path.name,
        "abs_path": str(path.resolve()),
        "start_line": start_line,
        "end_line": end_line,
        "total_lines": len(lines),
        "eof_reached": end_line >= len(lines),
        "read_sig": sig,
        "block": block,
        "credit_eligible": True,
    }
    out.update(extra)
    return out


def _read_anti_reread_events(data_dir: Path) -> list[dict]:
    ev_path = data_dir / "headshot_events.jsonl"
    if not ev_path.is_file():
        return []
    out = []
    for ln in ev_path.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        obj = json.loads(ln)
        if obj.get("event_type") == "anti_reread":
            out.append(obj)
    return out


def test_whitespace_edit_fail_then_duplicate_reread_intercepted_and_repeat_stays_effective(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    chat = ws / "Reviewer Chat.md"
    chat.write_text(
        "\n".join(
            [
                "# Reviewer Chat",
                "line 2",
                "line 3",
                "line 4",
                "line 5",
                "line 6",
                "line 7",
                "  - `mcp_server.py` `abc123`",
                "- **Belum terverifikasi:**",
                "  - Observasi runtime.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    ddir = tmp_path / "data"
    sid = "sid-reviewer-dup"
    vs = _make_verbatim_slice(chat, 1, 10)
    payload_text = f"[FrostByte Head-Shot Target Pack]\n### Reviewer Chat.md:L1-L10 of 10 [EOF]\n{vs['block']}\n"

    tracker = edit_guards.ReadTracker(persist_path=ddir / "rt.json")
    credited = tracker.record_verified_slices_detailed(
        [(chat, 1, 10, vs["read_sig"], vs["block"])],
        rendered=payload_text,
        base_root=ws,
    )
    assert len(credited) == 1

    recorded = headshot_anti_reread.record_delivered_headshot_evidence(
        sid=sid,
        pack_hash="pack123",
        verified_render_slices=[vs],
        verify_payload=payload_text,
        workspace=ws,
        data_dir=ddir,
    )
    assert len(recorded) == 1

    # 1. Edit fails because caller used 3 leading spaces instead of 2 (file unchanged on disk)
    err = composite_tools.apply_edits(
        [{"path": "Reviewer Chat.md", "target": "   - Observasi runtime.", "replacement": "  - Done."}],
        root=ws,
        read_tracker=tracker,
    )
    assert "target not found" in str(err.get("error") or "")

    # 2. Non-self-host PreToolUse MUST deny duplicate fb_read_slices (even with max_lines past EOF)
    cfg = Config(data_dir=ddir)
    pre_payload = {
        "hookEventName": "PreToolUse",
        "conversationId": sid,
        "workspacePath": str(ws),
        "toolCall": {
            "name": "call_mcp_tool",
            "args": {
                "ServerName": "frostbyte",
                "ToolName": "fb_read_slices",
                "Arguments": {
                    "max_bytes": 2400,
                    "requests": [{"path": "Reviewer Chat.md", "start_line": 8, "max_lines": 18}],
                },
            },
        },
    }
    res1 = hook.process_hook_payload(pre_payload, config=cfg)
    assert res1["decision"] == "deny"
    assert "Anti-Re-Read" in res1["reason"]
    assert "L1-L10" in res1["reason"]

    # 3. Repeating the exact same duplicate call MUST STILL deny (not a bypassable 1-shot warning!)
    res2 = hook.process_hook_payload(pre_payload, config=cfg)
    assert res2["decision"] == "deny"

    # 4. Denied non-self-host PreToolUse MUST NOT leave an orphan handoff entry behind;
    #    self-host delegation (where PreToolUse allows through to MCP) publishes the handoff for Layer 2.
    assert headshot_anti_reread.consume_mcp_read_handoff(
        requests=[{"path": "Reviewer Chat.md", "start_line": 8, "max_lines": 18}],
        max_bytes=2400,
        data_dir=ddir,
    ) == ("", "")
    sh_res = headshot_anti_reread.evaluate_pre_tool_anti_reread(
        sid=sid,
        tool_name="fb_read_slices",
        args={
            "max_bytes": 2400,
            "requests": [{"path": "Reviewer Chat.md", "start_line": 8, "max_lines": 18}],
        },
        workspace=ws,
        self_host=True,
        data_dir=ddir,
    )
    assert sh_res["action"] == "allow" and sh_res.get("delegated_to_tool_contract") is True
    hs_handoff_sid, _ = headshot_anti_reread.consume_mcp_read_handoff(
        requests=[{"path": "Reviewer Chat.md", "start_line": 8, "max_lines": 18}],
        max_bytes=2400,
        data_dir=ddir,
    )
    assert hs_handoff_sid == sid
    telem: dict[str, int] = {}
    out1 = composite_tools.read_slices(
        [{"path": "Reviewer Chat.md", "start_line": 8, "max_lines": 18}],
        root=ws,
        max_bytes=2400,
        telemetry=telem,
        read_tracker=tracker,
        session_id=sid,
        data_dir=ddir,
    )
    assert "[REUSED — ALREADY IN ACTIVE HEAD-SHOT CONTEXT]" in out1
    assert "Observasi runtime." not in out1
    assert telem.get("anti_reread_reused") == 1

    # Repeating Layer 2 call ALSO stays reused (zero duplicate disk content)
    out2 = composite_tools.read_slices(
        [{"path": "Reviewer Chat.md", "start_line": 8, "max_lines": 18}],
        root=ws,
        max_bytes=2400,
        read_tracker=tracker,
        session_id=sid,
        data_dir=ddir,
    )
    assert "[REUSED — ALREADY IN ACTIVE HEAD-SHOT CONTEXT]" in out2
    assert "Observasi runtime." not in out2

    events = _read_anti_reread_events(ddir)
    assert any(e["action"] == "deny_pre_tool" and e["attempted_duplicate"] and e["intervened"] for e in events)
    assert any(e["action"] == "reuse_tool_contract" and e["attempted_duplicate"] and e["intervened"] for e in events)


def test_content_mutation_same_size_and_mtime_invalidates_immediately(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    f = ws / "sample.py"
    f.write_text("alpha = 111\nbeta = 222\ngamma = 333\n", encoding="utf-8")
    st_before = f.stat()
    ddir = tmp_path / "data"
    sid = "sid-sha-mutate"
    vs = _make_verbatim_slice(f, 1, 3)
    payload_text = f"### sample.py:L1-L3\n{vs['block']}\n"
    headshot_anti_reread.record_delivered_headshot_evidence(
        sid=sid,
        pack_hash="pack-sha",
        verified_render_slices=[vs],
        verify_payload=payload_text,
        workspace=ws,
        data_dir=ddir,
    )

    # Mutate content keeping IDENTICAL byte size and IDENTICAL mtime_ns!
    f.write_text("alpha = 999\nbeta = 222\ngamma = 333\n", encoding="utf-8")
    os.utime(f, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
    st_after = f.stat()
    assert st_after.st_size == st_before.st_size
    assert st_after.st_mtime_ns == st_before.st_mtime_ns

    out = composite_tools.read_slices(
        [{"path": "sample.py", "start_line": 1, "end_line": 3}],
        root=ws,
        session_id=sid,
        data_dir=ddir,
    )
    assert "[REUSED — ALREADY IN ACTIVE HEAD-SHOT CONTEXT]" not in out
    assert "alpha = 999" in out
    events = _read_anti_reread_events(ddir)
    assert any(e["invalidation_reason"] == "content_changed" for e in events)


def test_partial_overlap_fetches_only_uncovered_lines_without_losing_context(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    f = ws / "mod.py"
    f.write_text("\n".join(f"line_{i} = {i}" for i in range(1, 31)) + "\n", encoding="utf-8")
    ddir = tmp_path / "data"
    sid = "sid-partial"
    vs = _make_verbatim_slice(f, 10, 20)
    payload_text = f"### mod.py:L10-L20\n{vs['block']}\n"
    headshot_anti_reread.record_delivered_headshot_evidence(
        sid=sid,
        pack_hash="pack-part",
        verified_render_slices=[vs],
        verify_payload=payload_text,
        workspace=ws,
        data_dir=ddir,
    )

    # 1. Trailing overlap: requested 15..28 -> covered 15..20, must fetch ONLY 21..28
    telem: dict[str, int] = {}
    out_tail = composite_tools.read_slices(
        [{"path": "mod.py", "start_line": 15, "end_line": 28}],
        root=ws,
        telemetry=telem,
        session_id=sid,
        data_dir=ddir,
    )
    assert "anti-re-read partial reuse" in out_tail
    assert "L15-L20" in out_tail
    assert "21: line_21 = 21" in out_tail
    assert "28: line_28 = 28" in out_tail
    assert "15: line_15 = 15" not in out_tail
    assert telem.get("anti_reread_narrowed") == 1

    # 2. Middle overlap: requested 5..25 -> must fetch BOTH 5..9 and 21..25 without dropping either
    out_mid = composite_tools.read_slices(
        [{"path": "mod.py", "start_line": 5, "end_line": 25}],
        root=ws,
        session_id=sid,
        data_dir=ddir,
    )
    assert "5: line_5 = 5" in out_mid
    assert "9: line_9 = 9" in out_mid
    assert "21: line_21 = 21" in out_mid
    assert "25: line_25 = 25" in out_mid
    assert "12: line_12 = 12" not in out_mid

    # 3. Native view_file single-remainder partial overlap in PreToolUse narrows via overwrite
    cfg = Config(data_dir=ddir)
    res_vf = hook.process_hook_payload(
        {
            "hookEventName": "PreToolUse",
            "conversationId": sid,
            "workspacePath": str(ws),
            "toolCall": {
                "name": "view_file",
                "args": {"AbsolutePath": str(f), "StartLine": 15, "EndLine": 28},
            },
        },
        config=cfg,
    )
    assert res_vf["decision"] == "allow"
    assert res_vf["overwrite"] == {"StartLine": 21, "EndLine": 28}


def test_context_compaction_and_session_isolation_allow_legitimate_reads(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    f = ws / "notes.md"
    f.write_text("a\nb\nc\nd\n", encoding="utf-8")
    ddir = tmp_path / "data"
    sid_a = "sid-session-a"
    sid_b = "sid-session-b"
    vs = _make_verbatim_slice(f, 1, 4)
    payload_text = f"### notes.md:L1-L4\n{vs['block']}\n"
    headshot_anti_reread.record_delivered_headshot_evidence(
        sid=sid_a,
        pack_hash="pack-iso",
        verified_render_slices=[vs],
        verify_payload=payload_text,
        workspace=ws,
        data_dir=ddir,
    )

    # Different session MUST NOT be blocked or falsely reused
    out_b = composite_tools.read_slices(
        [{"path": "notes.md", "start_line": 1, "end_line": 4}],
        root=ws,
        session_id=sid_b,
        data_dir=ddir,
    )
    assert "[REUSED — ALREADY IN ACTIVE HEAD-SHOT CONTEXT]" not in out_b
    assert "1: a" in out_b

    # Compaction on sid_a MUST invalidate active-context evidence
    hook.record_compaction_epoch(ddir / "cache", sid=sid_a)
    out_a_post = composite_tools.read_slices(
        [{"path": "notes.md", "start_line": 1, "end_line": 4}],
        root=ws,
        session_id=sid_a,
        data_dir=ddir,
    )
    assert "[REUSED — ALREADY IN ACTIVE HEAD-SHOT CONTEXT]" not in out_a_post
    assert "1: a" in out_a_post


def test_partial_truncated_redacted_or_unverified_payload_never_blocks(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    f = ws / "secret.py"
    f.write_text("x = 1\ny = 2\nz = 3\n", encoding="utf-8")
    ddir = tmp_path / "data"
    sid = "sid-partial-payload"
    vs = _make_verbatim_slice(f, 1, 3)

    # Case 1: unverified delivery (block truncated in final verify_payload)
    rec1 = headshot_anti_reread.record_delivered_headshot_evidence(
        sid=sid,
        pack_hash="p1",
        verified_render_slices=[vs],
        verify_payload="### secret.py\n1: x = 1\n[truncated]",
        workspace=ws,
        data_dir=ddir,
    )
    assert rec1 == []

    # Case 2: redacted / partial slice
    vs_red = dict(vs, had_redaction=True)
    rec2 = headshot_anti_reread.record_delivered_headshot_evidence(
        sid=sid,
        pack_hash="p2",
        verified_render_slices=[vs_red],
        verify_payload=vs["block"],
        workspace=ws,
        data_dir=ddir,
    )
    assert rec2 == []

    # Case 3: credit_eligible=False
    vs_inel = dict(vs, credit_eligible=False)
    rec3 = headshot_anti_reread.record_delivered_headshot_evidence(
        sid=sid,
        pack_hash="p3",
        verified_render_slices=[vs_inel],
        verify_payload=vs["block"],
        workspace=ws,
        data_dir=ddir,
    )
    assert rec3 == []

    # Subsequent read proceeds cleanly
    out = composite_tools.read_slices(
        [{"path": "secret.py", "start_line": 1, "end_line": 3}],
        root=ws,
        session_id=sid,
        data_dir=ddir,
    )
    assert "1: x = 1" in out
    assert "[REUSED" not in out


def test_legitimate_reads_user_reread_derived_view_and_symbol_coverage(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    f = ws / "calc.py"
    f.write_text(
        "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n",
        encoding="utf-8",
    )
    ddir = tmp_path / "data"
    sid = "sid-legit"
    # Deliver ONLY lines 1-3 (covers `add`, does NOT cover `mul`)
    vs = _make_verbatim_slice(f, 1, 3)
    headshot_anti_reread.record_delivered_headshot_evidence(
        sid=sid,
        pack_hash="pack-legit",
        verified_render_slices=[vs],
        verify_payload=vs["block"],
        workspace=ws,
        data_dir=ddir,
    )

    # 1. Symbol `add` IS 100% covered -> reused!
    out_add = composite_tools.read_slices(
        [{"path": "calc.py", "symbol": "add"}],
        root=ws,
        session_id=sid,
        data_dir=ddir,
    )
    assert "[REUSED — ALREADY IN ACTIVE HEAD-SHOT CONTEXT]" in out_add

    # 2. Symbol `mul` is NOT covered -> allowed!
    out_mul = composite_tools.read_slices(
        [{"path": "calc.py", "symbol": "mul"}],
        root=ws,
        session_id=sid,
        data_dir=ddir,
    )
    assert "[REUSED" not in out_mul
    assert "return a * b" in out_mul

    # 3. Derived views (outline / skeleton / query) MUST NOT be blocked
    out_outline = composite_tools.read_slices(
        [{"path": "calc.py", "outline": True}],
        root=ws,
        session_id=sid,
        data_dir=ddir,
    )
    assert "[REUSED" not in out_outline
    assert "add" in out_outline

    # 4. Explicit user re-read prompt allows fresh read with auditable reason
    assert headshot_anti_reread.set_session_reread_intent(
        sid=sid,
        prompt="tolong baca ulang calc.py dari disk",
        workspace=ws,
        data_dir=ddir,
    ) is True
    out_reread = composite_tools.read_slices(
        [{"path": "calc.py", "start_line": 1, "end_line": 3}],
        root=ws,
        session_id=sid,
        data_dir=ddir,
    )
    assert "[REUSED" not in out_reread
    assert "def add(a, b):" in out_reread


def test_usage_metrics_do_not_count_duplicate_target_read_as_savings_success(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    f = ws / "Reviewer Chat.md"
    f.write_text("\n".join(f"row {i}" for i in range(1, 11)) + "\n", encoding="utf-8")
    ddir = tmp_path / "data"
    sid = "sid-metrics"
    vs = _make_verbatim_slice(f, 1, 10)
    headshot_anti_reread.record_delivered_headshot_evidence(
        sid=sid,
        pack_hash="pack-m1",
        verified_render_slices=[vs],
        verify_payload=vs["block"],
        workspace=ws,
        data_dir=ddir,
    )
    headshot.record_headshot_pack_pending(
        sid=sid,
        pack_hash="pack-m1",
        targets=[{"path": "Reviewer Chat.md", "start_line": 1, "end_line": 10, "confidence": "LLM_VERIFIED"}],
        workspace=ws,
        max_calls=2,
        data_dir=ddir,
    )

    dup_args = {"requests": [{"path": "Reviewer Chat.md", "start_line": 8, "end_line": 10}]}
    headshot.observe_headshot_tool_usage(
        sid=sid,
        tool_name="fb_read_slices",
        args=dup_args,
        workspace=ws,
        hook_phase="pre",
        data_dir=ddir,
    )
    ev_after_dup = headshot.observe_headshot_tool_usage(
        sid=sid,
        tool_name="fb_read_slices",
        args=dup_args,
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        tool_response_text="### Reviewer Chat.md:8-10 [REUSED — ALREADY IN ACTIVE HEAD-SHOT CONTEXT]\n",
        data_dir=ddir,
    )
    # Must NOT celebrate a duplicate read as pack_used=True!
    assert ev_after_dup is None

    # Now if the model actually edits the file using Head-Shot's excerpt -> pack_used=True with duplicate_read_attempts=1!
    edit_args = {"edits": [{"path": "Reviewer Chat.md", "start_line": 10, "end_line": 10, "replacement": "row 10 edited"}]}
    headshot.observe_headshot_tool_usage(
        sid=sid,
        tool_name="fb_apply_edits",
        args=edit_args,
        workspace=ws,
        hook_phase="pre",
        data_dir=ddir,
    )
    ev_after_edit = headshot.observe_headshot_tool_usage(
        sid=sid,
        tool_name="fb_apply_edits",
        args=edit_args,
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        tool_response_text="Applied 1 edit(s) across 1 file(s): Reviewer Chat.md",
        data_dir=ddir,
    )
    assert isinstance(ev_after_edit, dict)
    assert ev_after_edit["pack_used"] is True
    assert ev_after_edit["duplicate_read_attempts"] == 1


def test_mixed_batch_codex_wrapper_and_get_code_snippet_paths(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    f1 = ws / "alpha.py"
    f1.write_text("def foo():\n    return 1\n", encoding="utf-8")
    f2 = ws / "beta.py"
    f2.write_text("def bar():\n    return 2\n", encoding="utf-8")
    ddir = tmp_path / "data"
    sid = "sid-batch-wrapper"
    vs1 = _make_verbatim_slice(f1, 1, 2)
    headshot_anti_reread.record_delivered_headshot_evidence(
        sid=sid,
        pack_hash="pack-bw",
        verified_render_slices=[vs1],
        verify_payload=vs1["block"],
        workspace=ws,
        data_dir=ddir,
    )
    cfg = Config(data_dir=ddir)

    # 1. Mixed batch [covered alpha.py, uncovered beta.py]: PreToolUse allows to tool contract,
    #    and read_slices reuses alpha.py while reading beta.py normally.
    reqs_mixed = [
        {"path": "alpha.py", "start_line": 1, "end_line": 2},
        {"path": "beta.py", "start_line": 1, "end_line": 2},
    ]
    pre_mixed = hook.process_hook_payload(
        {
            "hookEventName": "PreToolUse",
            "conversationId": sid,
            "workspacePath": str(ws),
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "frostbyte",
                    "ToolName": "fb_read_slices",
                    "Arguments": {"requests": reqs_mixed},
                },
            },
        },
        config=cfg,
    )
    assert pre_mixed["decision"] == "allow"
    hs_sid, _ = headshot_anti_reread.consume_mcp_read_handoff(requests=reqs_mixed, data_dir=ddir)
    assert hs_sid == sid
    out_mixed = composite_tools.read_slices(reqs_mixed, root=ws, session_id=hs_sid, data_dir=ddir)
    assert "[REUSED — ALREADY IN ACTIVE HEAD-SHOT CONTEXT]" in out_mixed
    assert "def bar():" in out_mixed
    assert "return 1" not in out_mixed

    # 2. Codex MCP wrapper for duplicate fb_read_slices MUST deny via permissionDecision
    codex_res = hook.process_hook_payload(
        {
            "hook_event_name": "PreToolUse",
            "session_id": sid,
            "cwd": str(ws),
            "tool_name": "mcp__frostbyte__fb_read_slices",
            "tool_input": {"requests": [{"path": "alpha.py", "start_line": 1, "end_line": 2}]},
        },
        config=cfg,
    )
    assert codex_res["hookSpecificOutput"]["permissionDecision"] == "deny"

    # 3. get_code_snippet on covered symbol `alpha.foo` MUST deny in PreToolUse
    cbm_res = hook.process_hook_payload(
        {
            "hookEventName": "PreToolUse",
            "conversationId": sid,
            "workspacePath": str(ws),
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "codebase-memory-mcp",
                    "ToolName": "get_code_snippet",
                    "Arguments": {"qualified_name": "alpha.foo"},
                },
            },
        },
        config=cfg,
    )
    assert cbm_res["decision"] == "deny"
    assert "Anti-Re-Read" in cbm_res["reason"]


def test_concurrent_two_sessions_identical_args_no_cross_attribution_any_order(
    tmp_path: Path, monkeypatch
) -> None:
    """Two sessions with identical fb_read_slices args must never cross-attribute under any consumption order."""
    from frostbyte import mcp_server

    ws = tmp_path / "repo"
    ws.mkdir()
    shared = ws / "shared.py"
    shared.write_text("alpha = 1\nbeta = 2\ngamma = 3\ndelta = 4\nepsilon = 5\n", encoding="utf-8")
    ddir = tmp_path / "data"
    sid_a = "session-A-with-evidence"
    sid_b = "session-B-no-evidence"

    # Only session-A has active Head-Shot verbatim evidence for shared.py:L1-L5
    vs_a = _make_verbatim_slice(shared, 1, 5)
    recorded = headshot_anti_reread.record_delivered_headshot_evidence(
        sid=sid_a,
        pack_hash="pack-sess-a",
        verified_render_slices=[vs_a],
        verify_payload=vs_a["block"],
        workspace=ws,
        data_dir=ddir,
    )
    assert len(recorded) == 1

    reqs = [{"path": "shared.py", "start_line": 1, "end_line": 5}]
    args = {"requests": reqs}
    cfg = Config(data_dir=ddir)
    monkeypatch.chdir(ws)
    # Deliberately set FROSTBYTE_SESSION_ID to session-A to prove ambiguous handoff NEVER falls back to env!
    monkeypatch.setenv("FROSTBYTE_SESSION_ID", sid_a)

    # 1. Direct reproduction of reviewer scenario: A registers, B registers, consume twice without call_id.
    #    Neither consumption may return session-A or session-B!
    headshot_anti_reread.record_mcp_read_handoff(args=args, sid=sid_a, workspace=ws, data_dir=ddir)
    headshot_anti_reread.record_mcp_read_handoff(args=args, sid=sid_b, workspace=ws, data_dir=ddir)
    r1 = headshot_anti_reread.resolve_mcp_read_handoff(requests=reqs, data_dir=ddir)
    r2 = headshot_anti_reread.resolve_mcp_read_handoff(requests=reqs, data_dir=ddir)
    assert r1["status"] == "ambiguous" and r1["ambiguous"] is True and r1["sid"] == ""
    assert r2["status"] == "ambiguous" and r2["ambiguous"] is True and r2["sid"] == ""

    # 2. End-to-end through MCP handle_mcp_request under collision (no call_id):
    #    Even with FROSTBYTE_SESSION_ID=session-A, NEITHER call may silently reuse session-A's evidence,
    #    and BOTH collisions must emit auditable skip_ambiguous_handoff telemetry.
    headshot_anti_reread.record_mcp_read_handoff(args=args, sid=sid_a, workspace=ws, data_dir=ddir)
    headshot_anti_reread.record_mcp_read_handoff(args=args, sid=sid_b, workspace=ws, data_dir=ddir)
    mcp_req = {
        "jsonrpc": "2.0",
        "id": 101,
        "method": "tools/call",
        "params": {"name": "fb_read_slices", "arguments": args},
    }
    resp_first = mcp_server.handle_mcp_request(mcp_req, cfg)
    resp_second = mcp_server.handle_mcp_request({**mcp_req, "id": 102}, cfg)
    txt_first = resp_first["result"]["content"][0]["text"]
    txt_second = resp_second["result"]["content"][0]["text"]
    assert "[REUSED — ALREADY IN ACTIVE HEAD-SHOT CONTEXT]" not in txt_first
    assert "[REUSED — ALREADY IN ACTIVE HEAD-SHOT CONTEXT]" not in txt_second
    assert "1: alpha = 1" in txt_first
    assert "1: alpha = 1" in txt_second
    amb_events = [e for e in _read_anti_reread_events(ddir) if e.get("action") == "skip_ambiguous_handoff"]
    assert len(amb_events) >= 2
    assert all(e.get("legitimate_reread_reason") == "ambiguous_concurrent_sessions" for e in amb_events)

    # 3. Official call_id correlation with OUT-OF-ORDER consumption:
    #    A registers call-A, B registers call-B; B is consumed FIRST, then A is consumed SECOND.
    #    B MUST read from disk (no cross-attribution), and A MUST STILL be protected (reuse_tool_contract)!
    headshot_anti_reread.record_mcp_read_handoff(
        args=args, sid=sid_a, workspace=ws, call_id="call-A-ooo", data_dir=ddir
    )
    headshot_anti_reread.record_mcp_read_handoff(
        args=args, sid=sid_b, workspace=ws, call_id="call-B-ooo", data_dir=ddir
    )
    resp_b_first = mcp_server.handle_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 201,
            "method": "tools/call",
            "params": {
                "name": "fb_read_slices",
                "arguments": args,
                "_meta": {"call_id": "call-B-ooo"},
            },
        },
        cfg,
    )
    resp_a_second = mcp_server.handle_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 202,
            "method": "tools/call",
            "params": {
                "name": "fb_read_slices",
                "arguments": args,
                "_meta": {"call_id": "call-A-ooo"},
            },
        },
        cfg,
    )
    txt_b = resp_b_first["result"]["content"][0]["text"]
    txt_a = resp_a_second["result"]["content"][0]["text"]
    assert "[REUSED — ALREADY IN ACTIVE HEAD-SHOT CONTEXT]" not in txt_b
    assert "1: alpha = 1" in txt_b
    assert "[REUSED — ALREADY IN ACTIVE HEAD-SHOT CONTEXT]" in txt_a
    assert "1: alpha = 1" not in txt_a

    # 4. Same session issuing two parallel identical calls MUST remain matched (no false ambiguity)
    headshot_anti_reread.record_mcp_read_handoff(args=args, sid=sid_a, workspace=ws, data_dir=ddir)
    headshot_anti_reread.record_mcp_read_handoff(args=args, sid=sid_a, workspace=ws, data_dir=ddir)
    same1 = headshot_anti_reread.resolve_mcp_read_handoff(requests=reqs, data_dir=ddir)
    same2 = headshot_anti_reread.resolve_mcp_read_handoff(requests=reqs, data_dir=ddir)
    assert same1["status"] == "matched" and same1["sid"] == sid_a
    assert same2["status"] == "matched" and same2["sid"] == sid_a

    # 5. PreToolUse deny on non-self-host MUST NOT leave an orphan handoff poisoning another session
    deny_res = hook.process_hook_payload(
        {
            "hookEventName": "PreToolUse",
            "conversationId": sid_a,
            "workspacePath": str(ws),
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {"ServerName": "frostbyte", "ToolName": "fb_read_slices", "Arguments": args},
            },
        },
        config=cfg,
    )
    assert deny_res["decision"] == "deny"
    # Now session-B issues the same call (allowed) -> must match cleanly as session-B, NOT ambiguous!
    allow_b = hook.process_hook_payload(
        {
            "hookEventName": "PreToolUse",
            "conversationId": sid_b,
            "workspacePath": str(ws),
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {"ServerName": "frostbyte", "ToolName": "fb_read_slices", "Arguments": args},
            },
        },
        config=cfg,
    )
    assert allow_b["decision"] == "allow"
    b_handoff = headshot_anti_reread.resolve_mcp_read_handoff(requests=reqs, data_dir=ddir)
    assert b_handoff["status"] == "matched" and b_handoff["sid"] == sid_b

    # 6. Direct consume_mcp_read_handoff() compatibility check on reviewer reproduction:
    #    session-A registers, session-B registers, consume twice -> BOTH return ("", ""), NEVER ("session-B", ws)
    headshot_anti_reread.record_mcp_read_handoff(args=args, sid=sid_a, workspace=ws, data_dir=ddir)
    headshot_anti_reread.record_mcp_read_handoff(args=args, sid=sid_b, workspace=ws, data_dir=ddir)
    c1 = headshot_anti_reread.consume_mcp_read_handoff(requests=reqs, data_dir=ddir)
    c2 = headshot_anti_reread.consume_mcp_read_handoff(requests=reqs, data_dir=ddir)
    assert c1 == ("", "")
    assert c2 == ("", "")

    # 7. Official MCP _meta.session_id directly isolates out-of-order concurrent sessions without handoff file
    resp_meta_b = mcp_server.handle_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 301,
            "method": "tools/call",
            "params": {
                "name": "fb_read_slices",
                "arguments": args,
                "_meta": {"session_id": sid_b},
            },
        },
        cfg,
    )
    resp_meta_a = mcp_server.handle_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 302,
            "method": "tools/call",
            "params": {
                "name": "fb_read_slices",
                "arguments": args,
                "_meta": {"session_id": sid_a},
            },
        },
        cfg,
    )
    assert "1: alpha = 1" in resp_meta_b["result"]["content"][0]["text"]
    assert "[REUSED — ALREADY IN ACTIVE HEAD-SHOT CONTEXT]" not in resp_meta_b["result"]["content"][0]["text"]
    assert "[REUSED — ALREADY IN ACTIVE HEAD-SHOT CONTEXT]" in resp_meta_a["result"]["content"][0]["text"]


def test_mcp_stats_exposes_runtime_process_identity_and_module_sha256(tmp_path: Path) -> None:
    import json as _json
    from frostbyte import mcp_server

    cfg = Config(data_dir=tmp_path / "data")
    resp = mcp_server.handle_mcp_request(
        {
            "jsonrpc": "2.0",
            "id": 77,
            "method": "tools/call",
            "params": {"name": "fb_stats", "arguments": {}},
        },
        cfg,
    )
    payload = _json.loads(resp["result"]["content"][0]["text"])
    rt = payload.get("mcp_runtime")
    assert isinstance(rt, dict)
    assert int(rt["pid"]) > 0
    assert rt["started_at_utc"]
    assert rt["stale_process"] is False
    for mod_name in ("mcp_server.py", "headshot_anti_reread.py", "composite_tools.py"):
        assert len(str(rt["loaded_sha256"].get(mod_name) or "")) == 64
        assert rt["loaded_sha256"][mod_name] == rt["disk_sha256"][mod_name]

