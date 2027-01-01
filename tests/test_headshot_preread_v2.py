"""Deterministic regression tests for F1, F2, and Head-Shot v2 Pre-Read Evidence + Material-Delta Mid-Refresh."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from frostbyte import collab_blackboard, headshot, hook


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# F1 — Antigravity actual compact transcript schema + honest tool outcomes
# ---------------------------------------------------------------------------


def test_f1_antigravity_compact_transcript_outcomes_and_prompt_plumbing(tmp_path: Path) -> None:
    """F1: _extract_recent_tool_outcomes must parse PLANNER_RESPONSE.tool_calls[] + GENERIC.content,
    distinguish pass/fail/error/partial/unknown/pending, scrub secrets, and never default presence to ok."""
    ws = tmp_path / "ws_f1"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "hook.py").write_text("def run_hook():\n    return True\n", encoding="utf-8")

    transcript = tmp_path / "transcript.jsonl"
    _write_jsonl(
        transcript,
        [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [
                    {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": '"frostbyte"',
                            "ToolName": '"fb_diagnose"',
                            "Arguments": json.dumps({"command": "python -m pytest -q tests/test_hook.py"}),
                        },
                    },
                    {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": '"frostbyte"',
                            "ToolName": '"fb_diagnose"',
                            "Arguments": json.dumps({"command": "python -m pytest -q tests/test_fail.py"}),
                        },
                    },
                    {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": '"frostbyte"',
                            "ToolName": '"fb_read_slices"',
                            "Arguments": json.dumps({"requests": [{"path": "Reviewer Chat.md", "start_line": 1, "end_line": 40}]}),
                        },
                    },
                    {
                        "name": "run_command",
                        "args": {"CommandLine": "echo opaque ghp_1234567890abcdefghijklmnopqrstuvwx"},
                    },
                    {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": '"frostbyte"',
                            "ToolName": '"fb_apply_edits"',
                            "Arguments": json.dumps({"edits": [{"path": "src/frostbyte/hook.py"}]}),
                        },
                    },
                ],
            },
            # 1) Passed pytest
            {
                "step_index": 2,
                "type": "GENERIC",
                "status": "DONE",
                "content": "Created At: 2026-12-31T22:00:00+07:00\nCompleted At: 2026-12-31T22:00:01+07:00\nexit 0\n12 passed in 0.40s",
            },
            # 2) Failed pytest
            {
                "step_index": 3,
                "type": "GENERIC",
                "status": "DONE",
                "content": "Created At: 2026-12-31T22:00:02+07:00\nCompleted At: 2026-12-31T22:00:03+07:00\nexit 1\nFAILED: 1 failed, 0 passed",
            },
            # 3) Partial read whose text happens to mention 'failed' -> MUST be partial (not false failed!)
            {
                "step_index": 4,
                "type": "GENERIC",
                "status": "DONE",
                "content": "Created At: 2026-12-31T22:00:04+07:00\n### Reviewer Chat.md:1-40\n1: 1 failed mentioned in prose\n[PARTIAL: capped at 6144 B]",
            },
            # 4) Opaque command output without exit/pass/fail -> MUST be unknown (NOT ok!)
            {
                "step_index": 5,
                "type": "GENERIC",
                "status": "DONE",
                "content": "Created At: 2026-12-31T22:00:05+07:00\nCompleted At: 2026-12-31T22:00:06+07:00\nsome opaque output without status",
            },
            # 5) Edit tool error status
            {
                "step_index": 6,
                "type": "GENERIC",
                "status": "ERROR",
                "content": "Created At: 2026-12-31T22:00:07+07:00\nEncountered error in step execution: Edit validation failed",
            },
            # 6) Trailing unpaired tool call -> MUST be pending (NOT ok!)
            {
                "step_index": 7,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [
                    {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": '"frostbyte"',
                            "ToolName": '"fb_diagnose"',
                            "Arguments": json.dumps({"command": "python -m pytest -q tests/test_pending.py"}),
                        },
                    }
                ],
            },
        ],
    )

    outcomes = hook._extract_recent_tool_outcomes(str(transcript), max_items=8)
    assert len(outcomes) == 6
    assert any("fb_diagnose(python -m pytest -q tests/test_hook.py) -> passed(12 passed)" in o for o in outcomes)
    assert any("fb_diagnose(python -m pytest -q tests/test_fail.py) -> failed(exit=1, 1 failed)" in o for o in outcomes)
    assert any("fb_read_slices(Reviewer Chat.md:L1-40) -> partial" in o for o in outcomes)
    assert any("run_command(" in o and o.endswith("-> unknown") for o in outcomes)
    assert not any("ghp_1234567890abcdefghijklmnopqrstuvwx" in o for o in outcomes)
    assert any("fb_apply_edits(src/frostbyte/hook.py) -> error" in o for o in outcomes)
    assert any("fb_diagnose(python -m pytest -q tests/test_pending.py) -> pending" in o for o in outcomes)

    # Reviewer 4 exact synthetic TOOL_RESULT reproducer: MUST NOT claim -> ok!
    flat_tr = tmp_path / "flat_tool_result.jsonl"
    _write_jsonl(
        flat_tr,
        [
            {"type": "TOOL_RESULT", "tool_name": "fb_diagnose", "content": "FAILED: 1 failed, 0 passed"},
            {"type": "TOOL_RESULT", "tool_name": "custom_tool", "content": "opaque reply"},
        ],
    )
    flat_out = hook._extract_recent_tool_outcomes(str(flat_tr), max_items=4)
    assert any("fb_diagnose -> failed" == o for o in flat_out)
    assert any("custom_tool -> unknown" == o for o in flat_out)
    assert not any(o.endswith("-> ok") for o in flat_out)

    # End-to-end through _collect_headshot_session_context -> build_headshot_pack router prompt
    sctx, _ = hook._collect_headshot_session_context(
        ws_cwd=ws,
        prev_board={"primary_goal": "Tutup F1 dan F2"},
        primary_goal_now="Tutup F1 dan F2",
        prev_primary="Tutup F1 dan F2",
        explicit_cwd=True,
        ws_norm=str(ws).lower(),
        rid="sid-f1",
        transcript_path=str(transcript),
        current_prompt="lanjut perbaiki test gagal",
    )
    assert any("failed(exit=1, 1 failed)" in x for x in sctx["recent_tool_outcomes"])
    seen_prompts: list[str] = []
    headshot.build_headshot_pack(
        "lanjut perbaiki test gagal",
        ws,
        auto_index_cbm=False,
        session_context=sctx,
        tier2_caller=lambda p, **_k: (seen_prompts.append(p) or {"action": "skip", "intent": "discussion", "targets": []}),
        tier2_cache_dir=tmp_path / "cache_f1",
    )
    assert len(seen_prompts) == 1
    assert "[RECENT_TOOL_OUTCOMES]" in seen_prompts[0]
    assert "failed(exit=1, 1 failed)" in seen_prompts[0]
    assert "-> unknown" in seen_prompts[0]


# ---------------------------------------------------------------------------
# F2 — Explicit doc filename mention MUST NOT override user_requested_docs=False
# ---------------------------------------------------------------------------


def test_f2_user_requested_docs_false_rejects_named_coordination_doc_and_hook_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F2 (Reviewer 4 + Reviewer 3 #1): mentioning Reviewer Chat.md as a prohibition, example,
    or write destination MUST be rejected when LLM sets user_requested_docs=False."""
    ws = tmp_path / "ws_f2"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "hook.py").write_text("def _extract_recent_tool_outcomes():\n    return []\n", encoding="utf-8")
    (ws / "Reviewer Chat.md").write_text("\n".join(f"line {i}" for i in range(1, 50)) + "\n", encoding="utf-8")

    # Case 1: Reviewer 4 exact F2 probe (prohibition naming Reviewer Chat.md)
    pack_prohibit = headshot.build_headshot_pack(
        "Perbaiki source hook. Reviewer Chat.md hanya contoh nama; jangan baca dokumen itu.",
        ws,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "intent": "code_task",
            "user_requested_docs": False,
            "targets": [
                {"path": "Reviewer Chat.md", "mode": "tail", "reason": "named in prompt"},
                {"path": "src/frostbyte/hook.py", "symbol": "_extract_recent_tool_outcomes", "mode": "symbol", "reason": "fix hook"},
            ],
            "reason": "fix hook source",
        },
        tier2_cache_dir=tmp_path / "cache_f2_1",
    )
    assert [t["path"] for t in pack_prohibit.targets] == ["src/frostbyte/hook.py"]
    assert any("irrelevant_doc:Reviewer Chat.md" in r for r in (pack_prohibit.inferred_telemetry.get("tier2_relevance_rejected") or []))

    # Case 2: Reviewer 3 Celah #1 probe through hook (write destination, ONLY Reviewer Chat.md returned -> 0B hook output)
    cdir = tmp_path / "collab_f2"
    cdir.mkdir()
    ddir = tmp_path / "data_f2"
    ddir.mkdir()
    with monkeypatch.context() as mp:
        mp.setenv("FROSTBYTE_HEADSHOT", "1")
        mp.setenv("FROSTBYTE_HEADSHOT_TIER2", "1")
        mp.setenv("FROSTBYTE_HEADSHOT_PREREAD", "0")
        mp.setattr(
            headshot,
            "_call_headshot_llm",
            lambda *_a, **_kw: (
                {
                    "action": "read",
                    "intent": "discussion",
                    "user_requested_docs": False,
                    "targets": [{"path": "Reviewer Chat.md", "mode": "tail", "reason": "destination"}],
                    "reason": "write destination only",
                },
                False,
            ),
        )
        rendered_hook, telem_hook, _ = hook._resolve_pre_invocation_headshot(
            prompt="tulis laporan hasil kerja di Reviewer Chat.md",
            ws_cwd=ws,
            rid="sid-f2-hook",
            cdir=cdir,
            prev_board={},
            is_followup_msg=False,
            primary_goal_now="tulis laporan",
            prev_primary="",
            user_step="1",
            explicit_cwd=True,
            is_pytest=True,
            data_dir=ddir,
        )
        assert rendered_hook == ""
        assert telem_hook["headshot_targets"] == 0

    # Case 3: Positive control — 'periksa chat' with user_requested_docs=True remains accepted
    pack_pos = headshot.build_headshot_pack(
        "periksa chat dan langsung kerjakan",
        ws,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "intent": "chat_read",
            "user_requested_docs": True,
            "targets": [{"path": "Reviewer Chat.md", "mode": "tail", "reason": "user asked to inspect chat"}],
            "reason": "check chat",
        },
        tier2_cache_dir=tmp_path / "cache_f2_pos",
    )
    assert [t["path"] for t in pack_pos.targets] == ["Reviewer Chat.md"]


# ---------------------------------------------------------------------------
# Head-Shot v2 — Always-On Bounded ACTIVE_DIFF + Two-Stage LLM Pre-Read Evidence
# ---------------------------------------------------------------------------


def test_v2_verification_prompt_sees_active_diff_without_regex_suppression(tmp_path: Path) -> None:
    """Reviewer 3 Akar 1 & Reviewer 4 #2: 'Eksekutor selesai, verifikasi' MUST receive bounded ACTIVE_DIFF."""
    ws = tmp_path / "ws_v2_diff"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "headshot.py").write_text("def gate_docs(flag: bool):\n    return flag\n", encoding="utf-8")
    (ws / "Reviewer Chat.md").write_text("Executor report: fixed gate_docs\n", encoding="utf-8")

    seen: list[str] = []
    pack = headshot.build_headshot_pack(
        "Eksekutor selesai, verifikasi",
        ws,
        auto_index_cbm=False,
        session_context={
            "modified_files": ["src/frostbyte/headshot.py", "Reviewer Chat.md"],
            "diff_hunks": {"src/frostbyte/headshot.py": [(1, 2)]},
            "diff_sig": "diff_abc123",
        },
        tier2_caller=lambda p, **_k: (
            seen.append(p)
            or {
                "action": "read",
                "intent": "hybrid",
                "user_requested_docs": True,
                "targets": [
                    {"path": "Reviewer Chat.md", "mode": "tail", "reason": "read executor claims"},
                    {"path": "src/frostbyte/headshot.py", "symbol": "gate_docs", "mode": "symbol", "reason": "verify diff"},
                ],
                "reason": "verify executor claims against modified source",
            }
        ),
        tier2_cache_dir=tmp_path / "cache_v2_diff",
    )
    assert len(seen) == 1
    assert "(suppressed: non-edit/meta prompt)" not in seen[0]
    assert "[FACT | workspace_git_diff | bounded]" in seen[0]
    assert "src/frostbyte/headshot.py" in seen[0]
    assert pack.inferred_telemetry.get("tier2_diff_suppressed") is False
    assert {t["path"] for t in pack.targets} == {"Reviewer Chat.md", "src/frostbyte/headshot.py"}


def test_v2_two_stage_preread_chat_followup_code_and_hook_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reviewer 4 v2 acceptance: Stage-1 picks chat -> helper reads chat on disk -> Stage-2 sees chat claims,
    requests bounded followup read of workspace source -> helper reads source -> Stage-2 synthesizes
    distinguished [CLAIM:chat] + [FACT:code] evidence delivered through hook._resolve_pre_invocation_headshot."""
    ws = tmp_path / "ws_v2_2stage"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "headshot.py").write_text(
        "def gate_docs(user_requested_docs: bool | None) -> bool:\n"
        "    if user_requested_docs is False:\n"
        "        return False\n"
        "    return True\n",
        encoding="utf-8",
    )
    (ws / "Reviewer Chat.md").write_text(
        "## Executor Report\n"
        "Executor claims: F2 closed in src/frostbyte/headshot.py::gate_docs and 234 tests passed.\n"
        "Status: awaiting independent reviewer verification.\n",
        encoding="utf-8",
    )

    cdir = tmp_path / "collab_v2"
    cdir.mkdir()
    ddir = tmp_path / "data_v2"
    ddir.mkdir()
    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_TIER2", "1")
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_PREREAD", "1")

    llm_prompts_seen: list[str] = []

    def _fake_llm_call(llm_prompt: str, **kwargs: Any) -> tuple[dict[str, Any], bool]:
        llm_prompts_seen.append(llm_prompt)
        n = len(llm_prompts_seen)
        if n == 1:
            # Stage 1: initially picks only Reviewer Chat.md tail (reproducing live failure mode!)
            return (
                {
                    "action": "read",
                    "intent": "hybrid",
                    "user_requested_docs": True,
                    "targets": [{"path": "Reviewer Chat.md", "mode": "tail", "reason": "read executor handoff"}],
                    "reason": "inspect executor report first",
                },
                False,
            )
        if n == 2:
            # Stage 2 hop 0: MUST receive ACTUAL disk contents of Reviewer Chat.md!
            assert "PREREAD_EVIDENCE_BUFFERS:" in llm_prompt
            assert "Executor claims: F2 closed in src/frostbyte/headshot.py::gate_docs" in llm_prompt
            # Requests 1 bounded follow-up read of the referenced code symbol
            return (
                {
                    "status": "need_more_reads",
                    "summary": "Chat contains executor claim about gate_docs; need to read source code.",
                    "evidence": [
                        {
                            "path": "Reviewer Chat.md",
                            "kind": "claim_chat",
                            "quote": "Executor claims: F2 closed in src/frostbyte/headshot.py::gate_docs and 234 tests passed.",
                            "relevance": "Executor handoff claim requiring verification",
                        }
                    ],
                    "followup_reads": [
                        {"path": "src/frostbyte/headshot.py", "symbol": "gate_docs", "mode": "symbol", "reason": "verify F2 branch"}
                    ],
                },
                False,
            )
        # Stage 2 hop 1: MUST now receive BOTH chat AND real disk contents of src/frostbyte/headshot.py!
        assert "if user_requested_docs is False:" in llm_prompt
        return (
            {
                "status": "ready",
                "summary": "Executor claims F2 closed in gate_docs; source shows explicit False early-return branch; tests not yet run independently.",
                "evidence": [
                    {
                        "path": "Reviewer Chat.md",
                        "kind": "claim_chat",
                        "quote": "Executor claims: F2 closed in src/frostbyte/headshot.py::gate_docs and 234 tests passed.",
                        "relevance": "Unverified executor claim from chat",
                    },
                    {
                        "path": "src/frostbyte/headshot.py",
                        "kind": "fact_code",
                        "quote": "if user_requested_docs is False:",
                        "relevance": "Directly read branch enforcing F2 rejection",
                    },
                ],
                "claims_to_verify": ["Executor claims 234 tests passed (not independently run by helper)"],
                "next_verification_steps": ["Run pytest independently on F2 negative probe"],
            },
            False,
        )

    monkeypatch.setattr(headshot, "_call_headshot_llm", _fake_llm_call)
    rendered_hook, telem_hook, phash = hook._resolve_pre_invocation_headshot(
        prompt="Eksekutor selesai, verifikasi",
        ws_cwd=ws,
        rid="sid-v2-verify",
        cdir=cdir,
        prev_board={},
        is_followup_msg=False,
        primary_goal_now="Verifikasi pekerjaan eksekutor",
        prev_primary="",
        user_step="1",
        explicit_cwd=True,
        is_pytest=True,
        data_dir=ddir,
    )

    assert len(llm_prompts_seen) == 3  # Stage 1 + Stage 2 hop 0 (chat) + Stage 2 hop 1 (chat + code)
    assert rendered_hook and phash
    assert "PRE-READ EVIDENCE" not in rendered_hook
    assert "Unverified report (Reviewer Chat.md:" in rendered_hook
    assert "Read evidence (src/frostbyte/headshot.py:L2-L2)" in rendered_hook
    assert "if user_requested_docs is False:" in rendered_hook
    assert "CLAIMS_TO_VERIFY:" not in rendered_hook
    assert "NEXT_VERIFICATION:" not in rendered_hook
    assert "eligible for Gate #1 (ReadTracker) credit" in rendered_hook
    assert "Other locations/ranges not shown verbatim above are NOT credited" in rendered_hook
    assert "### src/frostbyte/headshot.py:L" in rendered_hook
    assert telem_hook["headshot_targets"] == 2  # Both chat AND follow-up code target recorded


def test_v2_preread_rejects_hallucinated_quotes_unread_paths_forbidden_docs_and_scrubs_secrets(
    tmp_path: Path,
) -> None:
    """Deterministic post-synthesis guard: drops hallucinated quotes & unread paths, blocks forbidden docs
    in followup_reads, and scrubs secrets before Stage-2 prompt and output."""
    ws = tmp_path / "ws_v2_guard"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "core.py").write_text(
        'API_KEY = "ghp_1234567890abcdefghijklmnopqrstuvwx"\n'
        "def verify_token(tok: str) -> bool:\n"
        "    return bool(tok and len(tok) > 8)\n",
        encoding="utf-8",
    )
    (ws / "src" / "frostbyte" / "unread.py").write_text("def hidden_fn():\n    return 42\n", encoding="utf-8")
    (ws / "Reviewer Chat.md").write_text("secret chat note\n", encoding="utf-8")

    stage2_prompts: list[str] = []

    def _stage2_misbehaving(p: str, **_kw: Any) -> dict[str, Any]:
        stage2_prompts.append(p)
        return {
            "status": "need_more_reads",
            "summary": "Checked verify_token logic.",
            "evidence": [
                {
                    "path": "src/frostbyte/core.py",
                    "kind": "fact_code",
                    "quote": "return bool(tok and len(tok) > 8)",
                    "relevance": "Real verbatim line read on disk",
                },
                {
                    "path": "src/frostbyte/core.py",
                    "kind": "fact_code",
                    "quote": "return tok.startswith('FABRICATED_LINE')",
                    "relevance": "Hallucinated quote not on disk",
                },
                {
                    "path": "src/frostbyte/unread.py",
                    "kind": "fact_code",
                    "quote": "return 42",
                    "relevance": "From unread file — must be dropped!",
                },
            ],
            "followup_reads": [
                {"path": "Reviewer Chat.md", "mode": "lines", "start_line": 1, "end_line": 5, "reason": "unsolicited doc"}
            ],
        }

    pack = headshot.build_headshot_pack(
        "periksa logika verify_token di core",
        ws,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "intent": "code_task",
            "user_requested_docs": False,
            "targets": [{"path": "src/frostbyte/core.py", "symbol": "verify_token", "mode": "symbol", "reason": "core"}],
            "reason": "read core",
        },
        preread_caller=_stage2_misbehaving,
        enable_preread=True,
        tier2_cache_dir=tmp_path / "cache_v2_guard",
    )

    assert len(stage2_prompts) == 1  # Forbidden Reviewer Chat.md followup rejected -> no hop 1!
    assert "ghp_1234567890abcdefghijklmnopqrstuvwx" not in stage2_prompts[0]
    assert "ghp_1234567890abcdefghijklmnopqrstuvwx" not in pack.rendered
    assert len(pack.preread_evidence) == 1
    assert pack.preread_evidence[0]["quote"] == "return bool(tok and len(tok) > 8)"
    assert pack.inferred_telemetry.get("preread_rejected_quotes") == 2
    assert "FABRICATED_LINE" not in pack.rendered
    assert "unread.py" not in pack.rendered
    assert "Reviewer Chat.md" not in pack.rendered


def test_v2_preread_honest_degradation_on_timeout_without_retry(tmp_path: Path) -> None:
    """When Stage-2 provider times out, NO retry occurs, NO evidence is fabricated, and honest limitation is rendered."""
    ws = tmp_path / "ws_v2_to"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "core.py").write_text("def compute():\n    return 7\n", encoding="utf-8")

    s2_calls = {"n": 0}

    def _timeout_s2(_p: str, **_kw: Any) -> dict[str, Any]:
        s2_calls["n"] += 1
        raise TimeoutError("provider timeout")

    pack = headshot.build_headshot_pack(
        "audit fungsi compute",
        ws,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "intent": "code_task",
            "user_requested_docs": False,
            "targets": [{"path": "src/frostbyte/core.py", "symbol": "compute", "mode": "symbol", "reason": "compute"}],
            "reason": "read compute",
        },
        preread_caller=_timeout_s2,
        enable_preread=True,
        tier2_cache_dir=tmp_path / "cache_v2_to",
    )
    assert s2_calls["n"] == 1  # No timeout retry!
    assert pack.preread_evidence == []
    assert pack.inferred_telemetry.get("preread_status") == "timeout"
    assert pack.preread_limitation
    assert pack.preread_limitation in pack.rendered
    assert "timeout" in pack.rendered.lower()
    assert "src/frostbyte/core.py" in pack.rendered  # Verified Stage-1 coordinates still preserved


# ---------------------------------------------------------------------------
# Head-Shot v2 — Material-Delta Mid-Refresh & Dedupe
# ---------------------------------------------------------------------------


def test_v2_mid_refresh_skips_chat_tail_shift_and_delivers_real_code_or_test_deltas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reviewer 4 L640-650:
    1) Chat tail shifts lines with NO material new claims/evidence -> mid-refresh skipped (0B).
    2) Same code file edited IN PLACE (same line range, different content) -> mid-refresh delivers DELTA_UPDATE.
    3) New failed test in Antigravity transcript -> mid-refresh delivers DELTA_UPDATE."""
    ws = tmp_path / "ws_v2_mid"
    (ws / "src" / "app").mkdir(parents=True)
    core_file = ws / "src" / "app" / "core.py"
    core_file.write_text(
        "def calc(x: int) -> int:\n"
        "    return x + 1\n",
        encoding="utf-8",
    )
    chat_file = ws / "Reviewer Chat.md"
    chat_file.write_text(
        "\n".join(f"old line {i}" for i in range(1, 35))
        + "\nExecutor claim: calc returns x + 1.\n",
        encoding="utf-8",
    )

    cdir = tmp_path / "collab_mid"
    cdir.mkdir()
    ddir = tmp_path / "data_mid"
    ddir.mkdir()
    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_TIER2", "1")
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_PREREAD", "1")

    # --- Scenario 1: Chat tail shifts without material new claims/evidence -> MUST SKIP ---
    mode = {"scenario": "chat_shift"}

    def _fake_llm_mid(llm_prompt: str, **_kw: Any) -> tuple[dict[str, Any], bool]:
        is_stage2 = "PREREAD_EVIDENCE_BUFFERS:" in llm_prompt
        if mode["scenario"] == "chat_shift":
            if not is_stage2:
                return (
                    {
                        "action": "read",
                        "intent": "chat_read",
                        "user_requested_docs": True,
                        "targets": [{"path": "Reviewer Chat.md", "mode": "tail", "reason": "check chat"}],
                        "reason": "chat tail",
                    },
                    False,
                )
            return (
                {
                    "status": "ready",
                    "summary": "Executor claims calc returns x + 1.",
                    "evidence": [
                        {
                            "path": "Reviewer Chat.md",
                            "kind": "claim_chat",
                            "quote": "Executor claim: calc returns x + 1.",
                            "relevance": "Primary claim",
                        }
                    ],
                    "claims_to_verify": ["calc returns x + 1"],
                },
                False,
            )
        # Code scenario
        if not is_stage2:
            return (
                {
                    "action": "read",
                    "intent": "code_task",
                    "user_requested_docs": False,
                    "targets": [{"path": "src/app/core.py", "symbol": "calc", "mode": "symbol", "reason": "check calc"}],
                    "reason": "read calc",
                },
                False,
            )
        q_line = "return x * 2" if "return x * 2" in llm_prompt else "return x + 1"
        return (
            {
                "status": "ready",
                "summary": f"calc currently executes {q_line}",
                "evidence": [
                    {
                        "path": "src/app/core.py",
                        "kind": "fact_code",
                        "quote": q_line,
                        "relevance": "Current calc implementation",
                    }
                ],
            },
            False,
        )

    monkeypatch.setattr(headshot, "_call_headshot_llm", _fake_llm_mid)

    # Initial chat turn
    r1, _, h1 = hook._resolve_pre_invocation_headshot(
        prompt="periksa chat terbaru",
        ws_cwd=ws,
        rid="sid-mid-chat",
        cdir=cdir,
        prev_board={},
        is_followup_msg=False,
        primary_goal_now="periksa chat",
        prev_primary="",
        user_step="1",
        explicit_cwd=True,
        is_pytest=True,
        data_dir=ddir,
    )
    assert r1 and h1

    # Chat grows by harmless trailing whitespace/lines shifting tail line numbers ONLY (same claim!)
    chat_file.write_text(
        "\n".join(f"old line {i}" for i in range(1, 55))
        + "\nExecutor claim: calc returns x + 1.\n",
        encoding="utf-8",
    )
    b_chat = collab_blackboard.load_blackboard("sid-mid-chat", base_dir=cdir)
    r2, t2, _ = hook._resolve_pre_invocation_headshot(
        prompt="periksa chat terbaru",
        ws_cwd=ws,
        rid="sid-mid-chat",
        cdir=cdir,
        prev_board=b_chat,
        is_followup_msg=True,
        primary_goal_now="periksa chat",
        prev_primary="periksa chat",
        user_step="1",
        explicit_cwd=True,
        is_pytest=True,
        mid_task_refresh=True,
        data_dir=ddir,
    )
    assert r2 == ""
    assert t2["headshot_skipped_reason"] == "already_injected"

    # --- Scenario 2: Same file & same line range (L1-L2) edited materially -> MUST DELIVER DELTA_UPDATE ---
    mode["scenario"] = "code_edit"
    r_c1, _, _ = hook._resolve_pre_invocation_headshot(
        prompt="audit fungsi calc",
        ws_cwd=ws,
        rid="sid-mid-code",
        cdir=cdir,
        prev_board={},
        is_followup_msg=False,
        primary_goal_now="audit calc",
        prev_primary="",
        user_step="1",
        explicit_cwd=True,
        is_pytest=True,
        data_dir=ddir,
    )
    assert "return x + 1" in r_c1

    # Edit core.py IN PLACE (exact same 2 lines L1-L2, different logic!)
    core_file.write_text(
        "def calc(x: int) -> int:\n"
        "    return x * 2\n",
        encoding="utf-8",
    )
    b_code = collab_blackboard.load_blackboard("sid-mid-code", base_dir=cdir)
    r_c2, t_c2, _ = hook._resolve_pre_invocation_headshot(
        prompt="audit fungsi calc",
        ws_cwd=ws,
        rid="sid-mid-code",
        cdir=cdir,
        prev_board=b_code,
        is_followup_msg=True,
        primary_goal_now="audit calc",
        prev_primary="audit calc",
        user_step="1",
        explicit_cwd=True,
        is_pytest=True,
        mid_task_refresh=True,
        data_dir=ddir,
    )
    assert r_c2.startswith(headshot.HEADSHOT_DELTA_MARKER)
    assert "DELTA_UPDATE:" not in r_c2
    assert "source_changed(src/app/core.py)" in r_c2
    assert "return x * 2" in r_c2
    assert t_c2["headshot_skipped_reason"] == ""

    # --- Scenario 3: New failed test outcome in Antigravity transcript -> MUST DELIVER DELTA_UPDATE ---
    tr_fail = tmp_path / "tr_mid_fail.jsonl"
    _write_jsonl(
        tr_fail,
        [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [
                    {
                        "name": "call_mcp_tool",
                        "args": {
                            "ServerName": '"frostbyte"',
                            "ToolName": '"fb_diagnose"',
                            "Arguments": json.dumps({"command": "python -m pytest -q tests/test_core.py"}),
                        },
                    }
                ],
            },
            {
                "step_index": 2,
                "type": "GENERIC",
                "status": "DONE",
                "content": "Created At: 2026-12-31T22:10:00+07:00\nexit 1\nFAILED: 1 failed, 0 passed",
            },
        ],
    )
    b_code2 = collab_blackboard.load_blackboard("sid-mid-code", base_dir=cdir)
    r_c3, t_c3, _ = hook._resolve_pre_invocation_headshot(
        prompt="audit fungsi calc",
        ws_cwd=ws,
        rid="sid-mid-code",
        cdir=cdir,
        prev_board=b_code2,
        is_followup_msg=True,
        primary_goal_now="audit calc",
        prev_primary="audit calc",
        user_step="1",
        explicit_cwd=True,
        is_pytest=True,
        mid_task_refresh=True,
        transcript_path=str(tr_fail),
        data_dir=ddir,
    )
    assert r_c3.startswith(headshot.HEADSHOT_DELTA_MARKER)
    assert "DELTA_UPDATE:" not in r_c3
    assert "new_test_or_tool_failure" in r_c3
    assert t_c3["headshot_skipped_reason"] == ""


# ---------------------------------------------------------------------------
# Head-Shot v2 — Reviewer 3 & Reviewer 4 Findings (#1, #2, #3) Regressions
# ---------------------------------------------------------------------------


def test_v2_preread_calibrates_claim_only_and_declaration_only_overclaims_with_positive_controls(
    tmp_path: Path,
) -> None:
    """Finding #1 (Reviewer 4 L722-727, L782; Reviewer 3 L750, L752):
    - Chat-only claims cannot emit unbacked verification verdicts in BRIEF or relevance.
    - Declaration/constant-only quotes cannot claim algorithm/behavior verification.
    - Code FACT without observed tool outcome does NOT prove test execution.
    - Positive control backed by executable code logic + observed tool outcome preserves summary & relevance."""
    ws = tmp_path / "ws_v2_calib"
    (ws / "src" / "app").mkdir(parents=True)
    (ws / "Reviewer Chat.md").write_text(
        "## Report\nExecutor claims: 318 tests passed.\n",
        encoding="utf-8",
    )
    (ws / "src" / "app" / "core.py").write_text(
        '_CACHE_EPOCH = "hs-router-v5-preread-evidence"\n'
        "_NOISY_TOOLS = frozenset(\n"
        '    {"read_file"}\n'
        ")\n"
        "def gate(flag: bool) -> bool:\n"
        "    if flag is False:\n"
        "        return False\n"
        "    return True\n",
        encoding="utf-8",
    )

    # A) Negative: claim_only overclaim probe (exact Reviewer 4 L782 scenario)
    pack_claim = headshot.build_headshot_pack(
        "baca chat dan tanggapi laporan",
        ws,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "intent": "chat_read",
            "user_requested_docs": True,
            "targets": [{"path": "Reviewer Chat.md", "mode": "tail", "reason": "read chat"}],
            "reason": "read chat",
        },
        preread_caller=lambda _p, **_k: {
            "status": "ready",
            "summary": "All 318 tests independently verified passing; implementation robust.",
            "evidence": [
                {
                    "path": "Reviewer Chat.md",
                    "start_line": 2,
                    "end_line": 2,
                    "kind": "fact_test_outcome",
                    "quote": "Executor claims: 318 tests passed.",
                    "relevance": "Tests independently verified.",
                }
            ],
        },
        enable_preread=True,
        tier2_cache_dir=tmp_path / "cache_claim",
    )
    # Note: fact_test_outcome against empty tool outcomes is rejected; test with kind=claim_chat directly too
    pack_claim2 = headshot.build_headshot_pack(
        "baca chat dan tanggapi laporan",
        ws,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "intent": "chat_read",
            "user_requested_docs": True,
            "targets": [{"path": "Reviewer Chat.md", "mode": "tail", "reason": "read chat"}],
            "reason": "read chat",
        },
        preread_caller=lambda _p, **_k: {
            "status": "ready",
            "summary": "All 318 tests independently verified passing; implementation robust.",
            "evidence": [
                {
                    "path": "Reviewer Chat.md",
                    "start_line": 2,
                    "end_line": 2,
                    "kind": "fact_code",  # downgraded to claim_chat because doc
                    "quote": "Executor claims: 318 tests passed.",
                    "relevance": "Tests independently verified.",
                }
            ],
        },
        enable_preread=True,
        tier2_cache_dir=tmp_path / "cache_claim2",
    )
    assert pack_claim.inferred_telemetry.get("preread_status") == "unverified_quotes"
    assert "All 318 tests independently verified" not in pack_claim.rendered

    assert pack_claim2.inferred_telemetry.get("preread_status") == "claim_only"
    assert pack_claim2.inferred_telemetry.get("preread_support_level") == "claim_only"
    assert pack_claim2.inferred_telemetry.get("preread_summary_calibrated") is True
    assert "All 318 tests independently verified" not in pack_claim2.preread_summary
    assert "All 318 tests independently verified" not in pack_claim2.rendered
    assert "Tests independently verified." not in pack_claim2.rendered
    assert "unverified" in pack_claim2.preread_summary.lower()
    assert pack_claim2.preread_evidence[0]["kind"] == "claim_chat"
    assert "unverified" in pack_claim2.preread_evidence[0]["relevance"].lower()
    assert pack_claim2.preread_limitation
    assert pack_claim2.preread_limitation in pack_claim2.rendered

    # B) Negative: declaration/constant-only quotes cannot claim verified algorithm
    pack_decl = headshot.build_headshot_pack(
        "audit algoritma core",
        ws,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "intent": "code_task",
            "user_requested_docs": False,
            "targets": [{"path": "src/app/core.py", "mode": "lines", "start_line": 1, "end_line": 8, "reason": "core"}],
            "reason": "read core",
        },
        preread_caller=lambda _p, **_k: {
            "status": "ready",
            "summary": "Material-delta dedupe and parser algorithm fully verified robust.",
            "evidence": [
                {
                    "path": "src/app/core.py",
                    "start_line": 1,
                    "end_line": 1,
                    "kind": "fact_code",
                    "quote": '_CACHE_EPOCH = "hs-router-v5-preread-evidence"',
                    "relevance": "Proves dedupe cache works accurately.",
                },
                {
                    "path": "src/app/core.py",
                    "start_line": 2,
                    "end_line": 2,
                    "kind": "fact_code",
                    "quote": "_NOISY_TOOLS = frozenset(",
                    "relevance": "Proves transcript outcome parser is exact.",
                },
            ],
        },
        enable_preread=True,
        tier2_cache_dir=tmp_path / "cache_decl",
    )
    assert pack_decl.inferred_telemetry.get("preread_status") == "declaration_only"
    assert pack_decl.inferred_telemetry.get("preread_support_level") == "declaration_only"
    assert pack_decl.inferred_telemetry.get("preread_summary_calibrated") is True
    assert "fully verified robust" not in pack_decl.preread_summary
    assert "fully verified robust" not in pack_decl.rendered
    assert "Proves dedupe cache works accurately" not in pack_decl.rendered
    assert "Declaration only; executable behavior unverified (src/app/core.py:L1-L1)" in pack_decl.rendered
    assert "Declaration only; executable behavior unverified (src/app/core.py:L2-L2)" in pack_decl.rendered
    assert pack_decl.preread_limitation
    assert pack_decl.preread_limitation in pack_decl.rendered

    # C) Mixed code logic + chat claim WITHOUT tool outcome: code FACT != test verification
    pack_mixed = headshot.build_headshot_pack(
        "verifikasi laporan dan kode gate",
        ws,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "intent": "hybrid",
            "user_requested_docs": True,
            "targets": [
                {"path": "Reviewer Chat.md", "mode": "tail", "reason": "chat"},
                {"path": "src/app/core.py", "symbol": "gate", "mode": "symbol", "reason": "gate"},
            ],
            "reason": "verify",
        },
        preread_caller=lambda _p, **_k: {
            "status": "ready",
            "summary": "Source shows gate returns False on False flag; chat claims 318 tests passed.",
            "evidence": [
                {
                    "path": "src/app/core.py",
                    "start_line": 6,
                    "end_line": 7,
                    "kind": "fact_code",
                    "quote": "if flag is False: return False",
                    "relevance": "Explicit False guard branch",
                },
                {
                    "path": "Reviewer Chat.md",
                    "start_line": 2,
                    "end_line": 2,
                    "kind": "claim_chat",
                    "quote": "Executor claims: 318 tests passed.",
                    "relevance": "Tests independently verified.",
                },
            ],
        },
        enable_preread=True,
        tier2_cache_dir=tmp_path / "cache_mixed",
    )
    assert pack_mixed.inferred_telemetry.get("preread_support_level") == "code_logic_only"
    assert "Tests independently verified." not in pack_mixed.rendered
    assert "no test/tool execution was observed" in pack_mixed.rendered
    assert pack_mixed.preread_limitation
    assert pack_mixed.preread_limitation in pack_mixed.rendered

    # D) Positive control: executable logic + observed tool outcome preserves grounded summary & relevance
    pack_pos = headshot.build_headshot_pack(
        "verifikasi hasil test gate",
        ws,
        session_context={"recent_tool_outcomes": ["fb_diagnose(pytest tests/test_core.py) -> passed(12 passed)"]},
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "intent": "code_task",
            "user_requested_docs": False,
            "targets": [{"path": "src/app/core.py", "symbol": "gate", "mode": "symbol", "reason": "gate"}],
            "reason": "verify gate",
        },
        preread_caller=lambda _p, **_k: {
            "status": "ready",
            "summary": "gate enforces False early-return and pytest observed 12 passed.",
            "evidence": [
                {
                    "path": "src/app/core.py",
                    "start_line": 6,
                    "end_line": 7,
                    "kind": "fact_code",
                    "quote": "if flag is False: return False",
                    "relevance": "Explicit False guard branch in gate",
                },
                {
                    "path": "session_tools",
                    "start_line": 0,
                    "end_line": 0,
                    "kind": "fact_test_outcome",
                    "quote": "fb_diagnose(pytest tests/test_core.py) -> passed(12 passed)",
                    "relevance": "Observed pytest pass in session tool outcomes",
                },
            ],
        },
        enable_preread=True,
        tier2_cache_dir=tmp_path / "cache_pos",
    )
    assert pack_pos.inferred_telemetry.get("preread_status") == "ok"
    assert pack_pos.inferred_telemetry.get("preread_support_level") == "logic_and_tool"
    assert pack_pos.inferred_telemetry.get("preread_summary_calibrated") is False
    assert "gate enforces False early-return and pytest observed 12 passed." in pack_pos.rendered
    assert "BRIEF:" not in pack_pos.rendered
    assert "Explicit False guard branch in gate" in pack_pos.rendered
    assert "Observed pytest pass in session tool outcomes" in pack_pos.rendered


def test_v2_preread_followup_hop1_timeout_error_and_budget_reported_honestly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #2 (Reviewer 3 #2 L751; Reviewer 4 #2 L783):
    When hop-0 succeeds with need_more_reads and hop-1 fails (TimeoutError / RuntimeError / wall budget),
    hop-0 valid evidence and follow-up coordinates may be preserved, NO timeout retry occurs,
    and telemetry + EVIDENCE_LIMITATION MUST honestly report the follow-up failure."""
    ws = tmp_path / "ws_v2_hop1"
    (ws / "src" / "app").mkdir(parents=True)
    (ws / "Reviewer Chat.md").write_text("Executor claims: gate fixed in src/app/core.py.\n", encoding="utf-8")
    (ws / "src" / "app" / "core.py").write_text(
        "def gate(flag: bool) -> bool:\n    return bool(flag)\n",
        encoding="utf-8",
    )

    def _stage1_chat(_p: str, **_k: Any) -> dict[str, Any]:
        return {
            "action": "read",
            "intent": "hybrid",
            "user_requested_docs": True,
            "targets": [{"path": "Reviewer Chat.md", "mode": "tail", "reason": "chat"}],
            "reason": "read chat first",
        }

    # A) Hop-1 TimeoutError
    hop1_prompts_to: list[str] = []

    def _s2_hop1_timeout(p: str, **_k: Any) -> dict[str, Any]:
        hop1_prompts_to.append(p)
        if len(hop1_prompts_to) == 1:
            return {
                "status": "need_more_reads",
                "summary": "Need source to check report.",
                "evidence": [
                    {
                        "path": "Reviewer Chat.md",
                        "kind": "claim_chat",
                        "quote": "Executor claims: gate fixed in src/app/core.py.",
                        "relevance": "Chat report",
                    }
                ],
                "followup_reads": [
                    {"path": "src/app/core.py", "symbol": "gate", "mode": "symbol", "reason": "check gate"}
                ],
            }
        assert "return bool(flag)" in p  # follow-up source WAS actually read & passed to hop-1
        raise TimeoutError("hop-1 provider timeout")

    pack_to = headshot.build_headshot_pack(
        "verifikasi klaim chat",
        ws,
        auto_index_cbm=False,
        tier2_caller=_stage1_chat,
        preread_caller=_s2_hop1_timeout,
        enable_preread=True,
        tier2_cache_dir=tmp_path / "cache_hop1_to",
    )
    assert len(hop1_prompts_to) == 2  # hop-0 + hop-1; NO timeout retry!
    assert pack_to.inferred_telemetry.get("preread_status") == "partial_timeout"
    assert pack_to.inferred_telemetry.get("preread_error") == "followup_timeout"
    assert pack_to.inferred_telemetry.get("preread_followup_failed") is True
    assert pack_to.preread_limitation
    assert pack_to.preread_limitation in pack_to.rendered
    assert "follow-up synthesis unavailable" in pack_to.rendered.lower()
    assert len(pack_to.preread_evidence) == 1  # Valid hop-0 evidence preserved
    assert "src/app/core.py" in pack_to.rendered  # Follow-up target preserved for direct read

    # B) Hop-1 RuntimeError
    calls_err = {"n": 0}

    def _s2_hop1_err(_p: str, **_k: Any) -> dict[str, Any]:
        calls_err["n"] += 1
        if calls_err["n"] == 1:
            return {
                "status": "need_more_reads",
                "summary": "Need source to check report.",
                "evidence": [
                    {
                        "path": "Reviewer Chat.md",
                        "kind": "claim_chat",
                        "quote": "Executor claims: gate fixed in src/app/core.py.",
                        "relevance": "Chat report",
                    }
                ],
                "followup_reads": [
                    {"path": "src/app/core.py", "symbol": "gate", "mode": "symbol", "reason": "check gate"}
                ],
            }
        raise RuntimeError("upstream 502")

    pack_err = headshot.build_headshot_pack(
        "verifikasi klaim chat",
        ws,
        auto_index_cbm=False,
        tier2_caller=_stage1_chat,
        preread_caller=_s2_hop1_err,
        enable_preread=True,
        tier2_cache_dir=tmp_path / "cache_hop1_err",
    )
    assert calls_err["n"] == 2
    assert pack_err.inferred_telemetry.get("preread_status") == "partial_error"
    assert pack_err.inferred_telemetry.get("preread_error") == "followup_error:RuntimeError"
    assert pack_err.inferred_telemetry.get("preread_followup_failed") is True
    assert pack_err.preread_limitation
    assert pack_err.preread_limitation in pack_err.rendered

    # C) Hop-1 wall-budget exhaustion (deterministic simulated clock jump after hop-0)
    real_perf = headshot.time.perf_counter
    clock_offset = {"sec": 0.0}
    monkeypatch.setattr(headshot.time, "perf_counter", lambda: real_perf() + clock_offset["sec"])
    calls_bud = {"n": 0}

    def _s2_hop1_budget(_p: str, **_k: Any) -> dict[str, Any]:
        calls_bud["n"] += 1
        clock_offset["sec"] += 29.9  # Exhaust remaining wall deadline before hop-1 starts
        return {
            "status": "need_more_reads",
            "summary": "Need source to check report.",
            "evidence": [
                {
                    "path": "Reviewer Chat.md",
                    "kind": "claim_chat",
                    "quote": "Executor claims: gate fixed in src/app/core.py.",
                    "relevance": "Chat report",
                }
            ],
            "followup_reads": [
                {"path": "src/app/core.py", "symbol": "gate", "mode": "symbol", "reason": "check gate"}
            ],
        }

    pack_bud = headshot.build_headshot_pack(
        "verifikasi klaim chat",
        ws,
        auto_index_cbm=False,
        tier2_caller=_stage1_chat,
        preread_caller=_s2_hop1_budget,
        enable_preread=True,
        tier2_max_timeout_sec=10.0,
        tier2_cache_dir=tmp_path / "cache_hop1_bud",
    )
    assert calls_bud["n"] == 1  # Hop-1 skipped cleanly before provider call
    assert pack_bud.inferred_telemetry.get("preread_status") == "partial_budget_exhausted"
    assert pack_bud.inferred_telemetry.get("preread_error") == "followup_budget_exhausted"
    assert pack_bud.inferred_telemetry.get("preread_followup_failed") is True
    assert pack_bud.preread_limitation
    assert pack_bud.preread_limitation in pack_bud.rendered
    assert "budget" in pack_bud.rendered.lower()


def test_v2_preread_derives_exact_line_numbers_ignoring_wrong_model_lines_duplicates_and_omitted_slices(
    tmp_path: Path,
) -> None:
    """Finding #3 (Reviewer 4 #3 L784):
    Line numbers MUST come from actual read content line-map, never blindly trusting model-proposed
    start_line/end_line just because they fall inside the buffer bounds. Covers:
    - wrong in-bounds line number (Reviewer 4 exact 2-line probe)
    - correct line number
    - duplicate quote disambiguation using model hint (and snapping wrong hint to actual match)
    - head/tail sliced buffer (>65 lines) preserving exact tail line numbers & rejecting cross-gap quotes
    - multi-line quote exact span."""
    ws = tmp_path / "ws_v2_lines"
    (ws / "src").mkdir(parents=True)

    # A & B: Exact Reviewer 4 2-line probe (wrong in-bounds L1 vs actual L2)
    (ws / "src" / "core.py").write_text(
        "def gate(flag):\n"
        "    return bool(flag)\n",
        encoding="utf-8",
    )
    pack_wrong_ln = headshot.build_headshot_pack(
        "audit gate",
        ws,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "intent": "code_task",
            "user_requested_docs": False,
            "targets": [{"path": "src/core.py", "mode": "lines", "start_line": 1, "end_line": 2, "reason": "core"}],
            "reason": "read core",
        },
        preread_caller=lambda _p, **_k: {
            "status": "ready",
            "summary": "gate converts flag to bool.",
            "evidence": [
                {
                    "path": "src/core.py",
                    "start_line": 1,  # WRONG (in-bounds, actually def gate(flag):)
                    "end_line": 1,
                    "kind": "fact_code",
                    "quote": "return bool(flag)",
                    "relevance": "Coerces flag to bool",
                }
            ],
        },
        enable_preread=True,
        tier2_cache_dir=tmp_path / "cache_ln_wrong",
    )
    assert len(pack_wrong_ln.preread_evidence) == 1
    assert pack_wrong_ln.preread_evidence[0]["start_line"] == 2
    assert pack_wrong_ln.preread_evidence[0]["end_line"] == 2
    assert "src/core.py:L2-L2" in pack_wrong_ln.rendered
    assert "src/core.py:L1-L1" not in pack_wrong_ln.rendered

    # C: Duplicate quotes + multi-line quote
    (ws / "src" / "dup.py").write_text(
        "def first(flag):\n"        # L1
        "    return bool(flag)\n"   # L2
        "def middle(x):\n"          # L3
        "    if x > 0:\n"           # L4
        "        return x * 2\n"    # L5
        "    return 0\n"            # L6
        "def second(flag):\n"       # L7
        "    return bool(flag)\n",  # L8
        encoding="utf-8",
    )
    pack_dup = headshot.build_headshot_pack(
        "audit dup",
        ws,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "intent": "code_task",
            "user_requested_docs": False,
            "targets": [{"path": "src/dup.py", "mode": "lines", "start_line": 1, "end_line": 8, "reason": "dup"}],
            "reason": "read dup",
        },
        preread_caller=lambda _p, **_k: {
            "status": "ready",
            "summary": "Checked duplicate return and middle branch.",
            "evidence": [
                {
                    "path": "src/dup.py",
                    "start_line": 7,  # Wrong line (closer to L8 duplicate -> must snap to L8, NEVER L7!)
                    "end_line": 7,
                    "kind": "fact_code",
                    "quote": "return bool(flag)",
                    "relevance": "Second duplicate return",
                },
                {
                    "path": "src/dup.py",
                    "start_line": 1,  # Wrong line for multi-line L4-L5 quote
                    "end_line": 1,
                    "kind": "fact_code",
                    "quote": "if x > 0: return x * 2",
                    "relevance": "Positive branch in middle",
                },
            ],
        },
        enable_preread=True,
        tier2_cache_dir=tmp_path / "cache_ln_dup",
    )
    ev_by_q = {e["quote"]: (e["start_line"], e["end_line"]) for e in pack_dup.preread_evidence}
    assert ev_by_q["return bool(flag)"] == (8, 8)
    assert ev_by_q["if x > 0: return x * 2"] == (4, 5)
    assert "src/dup.py:L7-L7" not in pack_dup.rendered
    assert "src/dup.py:L8-L8" in pack_dup.rendered
    assert "src/dup.py:L4-L5" in pack_dup.rendered

    # D: Head/tail sliced buffer (>65 lines -> L1..L45 head + omission gap + L81..L100 tail)
    big_lines = [f"def fn_{i}(v): return v + {i}" for i in range(1, 101)]
    (ws / "src" / "big.py").write_text("\n".join(big_lines) + "\n", encoding="utf-8")

    pack_sliced = headshot.build_headshot_pack(
        "audit big tail logic",
        ws,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "intent": "code_task",
            "user_requested_docs": False,
            "targets": [{"path": "src/big.py", "mode": "lines", "start_line": 1, "end_line": 100, "reason": "big"}],
            "reason": "read big",
        },
        preread_caller=lambda _p, **_k: {
            "status": "ready",
            "summary": "Checked tail function fn_95.",
            "evidence": [
                {
                    "path": "src/big.py",
                    "start_line": 50,  # Wrong in-bounds line number (in omitted middle!)
                    "end_line": 50,
                    "kind": "fact_code",
                    "quote": "def fn_95(v): return v + 95",
                    "relevance": "Tail function at real L95",
                },
                {
                    "path": "src/big.py",
                    "start_line": 45,
                    "end_line": 81,
                    "kind": "fact_code",
                    # Fabricated quote stitched across the L45..L81 omission gap -> MUST be rejected!
                    "quote": "def fn_45(v): return v + 45 def fn_81(v): return v + 81",
                    "relevance": "Cross-gap quote must be rejected",
                },
            ],
        },
        enable_preread=True,
        tier2_cache_dir=tmp_path / "cache_ln_sliced",
    )
    assert len(pack_sliced.preread_evidence) == 1
    assert pack_sliced.preread_evidence[0]["start_line"] == 95
    assert pack_sliced.preread_evidence[0]["end_line"] == 95
    assert "src/big.py:L95-L95" in pack_sliced.rendered
    assert "src/big.py:L50-L50" not in pack_sliced.rendered
    assert pack_sliced.inferred_telemetry.get("preread_rejected_quotes") == 1


def test_v3_adaptive_preinvocation_omits_tests_verify_invariants_when_llm_declines_and_mid_refresh_is_delta_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reviewer 3 L841-860 & Reviewer 4 L865-876:
    1) Pre-invocation with process_coordination / include_tests=False / include_verify=False / include_invariants=False
       MUST NOT auto-stuff TESTS, VERIFY pytest, or INVARIANTS boilerplate.
    2) Mid-task refresh on real edit renders compact delta-only '[FrostByte Mid-Task Delta' WITHOUT
       repeating TARGETS, known READ_NEXT, TESTS, VERIFY, INVARIANTS, or NOTE.
    3) Anti-churn: LLM paraphrasing claims or picking another quote on an UNCHANGED file triggers 0B skip."""
    ws = tmp_path / "ws_v3_adapt"
    (ws / "src" / "app").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)
    core_file = ws / "src" / "app" / "core.py"
    core_file.write_text(
        "def calc(x: int) -> int:\n"
        "    if x < 0:\n"
        "        return 0\n"
        "    return x + 1\n",
        encoding="utf-8",
    )
    (ws / "tests" / "test_core.py").write_text("def test_calc(): assert True\n", encoding="utf-8")
    (ws / "MEMORY.md").write_text("# Memory\n- **core**: core invariant rule\n", encoding="utf-8")

    # 1) Adaptive pre-invocation: LLM explicitly declines TESTS/VERIFY/INVARIANTS
    pack_no_scaff = headshot.build_headshot_pack(
        "ubah cara verifikasi dari test sintetis ke sesi real",
        ws,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "intent": "process_coordination",
            "user_requested_docs": False,
            "include_tests": False,
            "include_verify": False,
            "include_invariants": False,
            "targets": [{"path": "src/app/core.py", "symbol": "calc", "mode": "symbol", "reason": "reference only"}],
            "reason": "process discussion",
        },
        preread_caller=lambda _p, **_k: {
            "status": "ready",
            "summary": "calc clamps negative input to 0.",
            "evidence": [
                {
                    "path": "src/app/core.py",
                    "start_line": 2,
                    "end_line": 3,
                    "kind": "fact_code",
                    "quote": "if x < 0: return 0",
                    "relevance": "Negative input guard",
                }
            ],
        },
        enable_preread=True,
        tier2_cache_dir=tmp_path / "cache_adapt",
    )
    assert "TESTS:" not in pack_no_scaff.rendered
    assert "VERIFY:" not in pack_no_scaff.rendered
    assert "INVARIANTS:" not in pack_no_scaff.rendered
    body_no_ws_root = "\n".join(
        ln for ln in pack_no_scaff.rendered.splitlines() if not ln.startswith("Workspace root:")
    )
    assert "pytest" not in body_no_ws_root.lower()

    # 2 & 3) Mid-task refresh: unchanged file re-quote / claim paraphrase -> 0B skip; real edit -> compact delta-only
    cdir = tmp_path / "collab_v3"
    cdir.mkdir()
    ddir = tmp_path / "data_v3"
    ddir.mkdir()
    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_TIER2", "1")
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_PREREAD", "1")

    step_mode = {"phase": "init"}

    def _fake_llm_v3(llm_prompt: str, **_kw: Any) -> tuple[dict[str, Any], bool]:
        is_s2 = "PREREAD_EVIDENCE_BUFFERS:" in llm_prompt
        if not is_s2:
            return (
                {
                    "action": "read",
                    "intent": "code_task",
                    "user_requested_docs": False,
                    "include_tests": True,
                    "include_verify": True,
                    "targets": [{"path": "src/app/core.py", "symbol": "calc", "mode": "symbol", "reason": "calc"}],
                    "reason": "code task",
                },
                False,
            )
        if step_mode["phase"] == "init":
            return (
                {
                    "status": "ready",
                    "summary": "calc returns x + 1 for non-negative x.",
                    "evidence": [
                        {
                            "path": "src/app/core.py",
                            "kind": "fact_code",
                            "quote": "return x + 1",
                            "relevance": "Positive branch",
                        }
                    ],
                    "claims_to_verify": ["Initial claim wording A"],
                },
                False,
            )
        if step_mode["phase"] == "churn":
            # Different quote from SAME UNCHANGED file + paraphrased claim -> MUST NOT interrupt!
            return (
                {
                    "status": "ready",
                    "summary": "calc guards negative x.",
                    "evidence": [
                        {
                            "path": "src/app/core.py",
                            "kind": "fact_code",
                            "quote": "if x < 0: return 0",
                            "relevance": "Negative guard on unchanged file",
                        }
                    ],
                    "claims_to_verify": ["Paraphrased claim wording B"],
                },
                False,
            )
        return (
            {
                "status": "ready",
                "summary": "calc now multiplies x by 3.",
                "evidence": [
                    {
                        "path": "src/app/core.py",
                        "kind": "fact_code",
                        "quote": "return x * 3",
                        "relevance": "Updated calculation logic",
                    }
                ],
            },
            False,
        )

    monkeypatch.setattr(headshot, "_call_headshot_llm", _fake_llm_v3)
    r_init, _, _ = hook._resolve_pre_invocation_headshot(
        prompt="audit fungsi calc",
        ws_cwd=ws,
        rid="sid-v3-delta",
        cdir=cdir,
        prev_board={},
        is_followup_msg=False,
        primary_goal_now="audit calc",
        prev_primary="",
        user_step="1",
        explicit_cwd=True,
        is_pytest=True,
        data_dir=ddir,
    )
    assert "[FrostByte Head-Shot Target Pack" in r_init
    assert "calc returns x + 1" in r_init
    assert "TESTS:" not in r_init

    # Churn on unchanged file -> MUST skip (0B)!
    step_mode["phase"] = "churn"
    b1 = collab_blackboard.load_blackboard("sid-v3-delta", base_dir=cdir)
    r_churn, t_churn, _ = hook._resolve_pre_invocation_headshot(
        prompt="audit fungsi calc",
        ws_cwd=ws,
        rid="sid-v3-delta",
        cdir=cdir,
        prev_board=b1,
        is_followup_msg=True,
        primary_goal_now="audit calc",
        prev_primary="audit calc",
        user_step="1",
        explicit_cwd=True,
        is_pytest=True,
        mid_task_refresh=True,
        data_dir=ddir,
    )
    assert r_churn == ""
    assert t_churn["headshot_skipped_reason"] == "already_injected"

    # Real code change -> compact delta-only pack WITHOUT repeated pre-invocation scaffold!
    step_mode["phase"] = "real_edit"
    core_file.write_text(
        "def calc(x: int) -> int:\n"
        "    if x < 0:\n"
        "        return 0\n"
        "    return x * 3\n",
        encoding="utf-8",
    )
    b2 = collab_blackboard.load_blackboard("sid-v3-delta", base_dir=cdir)
    r_delta, t_delta, _ = hook._resolve_pre_invocation_headshot(
        prompt="audit fungsi calc",
        ws_cwd=ws,
        rid="sid-v3-delta",
        cdir=cdir,
        prev_board=b2,
        is_followup_msg=True,
        primary_goal_now="audit calc",
        prev_primary="audit calc",
        user_step="1",
        explicit_cwd=True,
        is_pytest=True,
        mid_task_refresh=True,
        data_dir=ddir,
    )
    assert r_delta.startswith(headshot.HEADSHOT_DELTA_MARKER)
    assert "source_changed(src/app/core.py)" in r_delta
    assert "DELTA_UPDATE:" not in r_delta
    assert "return x * 3" in r_delta
    assert "TARGETS [VERIFIED]" not in r_delta
    assert "READ_NEXT (" not in r_delta
    assert "TESTS:" not in r_delta
    assert "VERIFY:" not in r_delta
    assert "INVARIANTS:" not in r_delta
    assert "BELUM mengkredit Gate #1" not in r_delta
    assert t_delta["headshot_skipped_reason"] == ""
