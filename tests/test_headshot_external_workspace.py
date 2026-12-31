import json
from pathlib import Path
from unittest.mock import patch

import pytest

from frostbyte import headshot
from frostbyte.config import Config
from frostbyte.hook import handle_pre_invocation


def _hook_injected_text(resp: dict) -> str:
    steps = resp.get("injectSteps") or []
    parts: list[str] = []
    for st in steps:
        msg = (st.get("systemMessage") or {}).get("systemMessage") or ""
        if msg:
            parts.append(str(msg))
    return "\n".join(parts)


def test_detect_external_workspace_paths_and_current_workspace_alias(tmp_path: Path) -> None:
    ws = tmp_path / "National Seismic Instrument" / "AI" / "Super RTK"
    ext = tmp_path / "Formulatrix" / "DPLL_Ultrasonic_Frequency_Tracking"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "app.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    ext.mkdir(parents=True)

    prompt = (
        "iya, susun rencana uji headshot untuk real edit. maksimal 10 run (5 pasang). tulis di caht. "
        f"project edit yang digunakan ada di {ext} . tulis di chat"
    )
    assert headshot._detect_external_workspace_paths(prompt, ws) == [ext.as_posix()]

    # Current workspace path (even with spaces/trailing punctuation) must never count as external.
    assert headshot._detect_external_workspace_paths(f"workspace={ws.as_posix()} sid=74192eeb", ws) == []
    assert headshot._detect_external_workspace_paths(f"edit {ws / 'src' / 'frostbyte' / 'app.py'} sekarang", ws) == []

    # Celah #1: New or missing file INSIDE a spaced active workspace must NEVER truncate or count as external.
    new_internal = ws / "src" / "frostbyte" / "new_module.py"
    missing_internal = ws / "new_pkg" / "sub" / "tidak_ada.py"
    assert headshot._detect_external_workspace_paths(f"buat file baru {new_internal} sekarang", ws) == []
    assert headshot._detect_external_workspace_paths(f"cek file {missing_internal} sekarang", ws) == []

    # Forward slashes / backslashes / drive-case / .. duplicates are normalized and deduped.
    ext_posix = ext.as_posix()
    ext_lower_drive = ext_posix[0].lower() + ext_posix[1:]
    ext_dotdot = f"{ext.parent.as_posix()}/dummy/../{ext.name}"
    mixed = f"target {ext_posix} dan {str(ext).replace('/', chr(92))} lalu {ext_lower_drive} dan {ext_dotdot} ."
    assert headshot._detect_external_workspace_paths(mixed, ws) == [ext_posix]


def test_external_workspace_prompt_routes_through_llm_and_delivers_honest_plan(tmp_path: Path) -> None:
    """LLM-primary contract: external workspace prompt is grounded with canonical path & disk status,
    routed to the LLM (not vetoed pre-LLM), and delivers an honest non-target plan without active-repo targets."""
    ws = tmp_path / "Super RTK"
    ext = tmp_path / "Formulatrix" / "DPLL_Ultrasonic_Frequency_Tracking"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    ext.mkdir(parents=True)

    prompt = (
        "iya, susun rencana uji headshot untuk real edit. maksimal 10 run (5 pasang). tulis di caht. "
        f"project edit yang digunakan ada di {ext} . tulis di chat"
    )
    calls: list[str] = []

    def _router(llm_prompt: str, **_kw: object) -> dict[str, object]:
        calls.append(llm_prompt)
        return {
            "action": "plan",
            "intent": "external_workspace",
            "user_requested_docs": False,
            "targets": [],
            "plan_steps": [
                f"Inspect repository layout and git HEAD inside {ext.as_posix()} directly.",
                "Identify build/test commands in the external repo before planning edits.",
            ],
            "limitation": "External project is outside active workspace; no external files were pre-verified.",
            "reason": f"external_workspace_not_in_workspace: user targets {ext.as_posix()}",
        }

    pack = headshot.build_headshot_pack(
        prompt,
        ws,
        sid="sid-ext-ws",
        auto_index_cbm=False,
        tier2_caller=_router,
        tier2_cache_dir=tmp_path / "cache_ext",
    )

    assert len(calls) == 1, "LLM must be the primary semantic decider for external workspace mentions"
    assert "[FACT | external_path_mentions" in calls[0]
    assert f"canonical={ext.as_posix()}" in calls[0]
    assert "disk_status=exists_dir" in calls[0]
    assert pack.targets == []
    assert pack.candidates == []
    assert pack.tests == []
    assert pack.read_next_requests == []
    assert pack.has_content is True, "assistant must receive a visible non-target context note, not 0B"
    assert pack.context_note
    assert pack.pack_hash
    assert headshot.HEADSHOT_MARKER in pack.rendered
    assert "targets=0" in pack.rendered
    assert ext.as_posix() in pack.rendered
    assert "Possible read-only investigation" in pack.rendered
    assert "0 verified targets" in pack.rendered
    assert "src/frostbyte/app.py" not in pack.rendered
    assert pack.skipped_reason == ""

    tel = pack.inferred_telemetry
    assert tel.get("mode") == "llm_router"
    assert tel.get("tier2_attempted") is True
    assert tel.get("tier2_action") == "search"
    assert tel.get("tier2_intent") == "external_workspace"
    assert tel.get("external_workspace_status") == "outside_active_workspace"
    assert ext.as_posix() in str(tel.get("external_workspace"))
    reason = str(tel.get("tier2_reason") or "")
    assert reason.startswith("external_workspace_not_in_workspace:")
    assert "discussion" not in reason.lower()

    outcome = headshot.classify_headshot_outcome(
        injected=True,
        reused=False,
        target_count=0,
        candidate_count=0,
        test_count=0,
        skipped_reason="",
        abstained=False,
        inferred_mode=str(tel.get("mode") or ""),
        source=pack.source,
    )
    assert outcome == "injected_inferred_t2"


def test_hook_delivers_external_workspace_context_note_and_dedupes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_TIER2", "1")
    ws = tmp_path / "Super RTK"
    ext = tmp_path / "Formulatrix" / "DPLL_Ultrasonic_Frequency_Tracking"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    ext.mkdir(parents=True)
    data_dir = tmp_path / "fb_data"
    cfg = Config(data_dir=data_dir)

    prompt = (
        "iya, susun rencana uji headshot untuk real edit. maksimal 10 run (5 pasang). tulis di caht. "
        f"project edit yang digunakan ada di {ext} . tulis di chat"
    )
    fake_llm_resp = (
        {
            "action": "plan",
            "intent": "external_workspace",
            "user_requested_docs": False,
            "targets": [],
            "plan_steps": [f"Inspect layout and git status in {ext.as_posix()} directly."],
            "limitation": "Outside active workspace; 0 external files pre-verified.",
            "reason": f"external_workspace_not_in_workspace: {ext.as_posix()}",
        },
        False,
    )
    with patch("frostbyte.smart_router.auto_route_policy", return_value=(False, "off")), patch(
        "frostbyte.headshot._call_headshot_llm", return_value=fake_llm_resp
    ) as mock_llm:
        out = handle_pre_invocation(
            {"conversationId": "sid-hook-ext", "cwd": str(ws), "lastUserInput": prompt},
            config=cfg,
        )
        assert mock_llm.call_count == 1
        msg = _hook_injected_text(out)
        assert headshot.HEADSHOT_MARKER in msg
        assert ext.as_posix() in msg
        assert "Possible read-only investigation" in msg
        assert "0 verified targets" in msg
        assert "targets=0" in msg
        assert "app.py" not in msg, "must not leak active workspace targets for external project"

        # Same prompt in same session without refresh must not double-inject.
        out_dup = handle_pre_invocation(
            {"conversationId": "sid-hook-ext", "cwd": str(ws), "lastUserInput": prompt},
            config=cfg,
        )
        assert headshot.HEADSHOT_MARKER not in _hook_injected_text(out_dup)

        # Non-target note must not register a pending pack_used entry that causes false MISS.
        usage_file = data_dir / "headshot_usage_state.json"
        assert not usage_file.exists() or "sid-hook-ext" not in usage_file.read_text(encoding="utf-8")


def test_spaced_active_workspace_new_file_never_becomes_external_workspace(tmp_path: Path) -> None:
    (tmp_path / "National").mkdir()
    ws = tmp_path / "National Seismic Instrument" / "AI" / "Super RTK"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    new_file = ws / "src" / "frostbyte" / "new_module.py"
    seen: list[str] = []

    def _router(prompt_text: str, **_kw: object) -> dict[str, object]:
        seen.append(prompt_text)
        return {"action": "skip", "intent": "discussion", "targets": [], "reason": "mock"}

    pack = headshot.build_headshot_pack(
        f"buat file baru {new_file} untuk helper parsing",
        ws,
        auto_index_cbm=False,
        tier2_caller=_router,
        tier2_cache_dir=tmp_path / "cache_spaced_new",
    )
    assert pack.inferred_telemetry.get("mode") != "deterministic_external_workspace"
    assert pack.skipped_reason != "abstained_external_workspace"
    assert "National" not in str(pack.inferred_telemetry.get("external_workspace") or "")
    assert len(seen) == 1
    assert "[FACT | external_path_mentions" not in seen[0]


def test_current_workspace_planning_prompt_reaches_router_with_llm_primary_rules(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "Super RTK"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    seen: list[str] = []

    def _router(prompt_text: str, **_kw: object) -> dict[str, object]:
        seen.append(prompt_text)
        return {
            "action": "read",
            "intent": "code_task",
            "user_requested_docs": False,
            "targets": [{"path": "src/frostbyte/app.py", "symbol": "main", "mode": "symbol", "reason": "plan against app"}],
            "reason": "code-based planning task",
        }

    pack = headshot.build_headshot_pack(
        "susun rencana uji untuk real edit fitur ini dan tulis di chat",
        ws,
        auto_index_cbm=False,
        tier2_caller=_router,
        tier2_cache_dir=tmp_path / "cache_plan",
    )
    assert len(seen) == 1
    assert "Inspection-based planning, test strategy, audit, or roadmap" in seen[0]
    assert "external_path_mentions" in seen[0]
    assert pack.inferred_telemetry.get("mode") == "llm_router"
    assert [t["path"] for t in pack.targets] == ["src/frostbyte/app.py"]

    cache_file = tmp_path / "cache_plan" / "headshot_tier2_cache.json"
    assert cache_file.is_file()
    entries = json.loads(cache_file.read_text(encoding="utf-8"))
    assert entries
    assert all(k.startswith(headshot._TIER2_CACHE_EPOCH + "::") for k in entries)


def test_missing_inaccessible_and_fallback_external_project_preserve_honesty_and_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_TIER2", "1")
    ws = tmp_path / "Super RTK"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    missing = tmp_path / "MissingRepoDoesNotExist"
    data_dir = tmp_path / "fb_data_missing"
    cfg = Config(data_dir=data_dir)

    seen_missing: list[str] = []

    def _fake_call_missing(prompt_text: str, **_kw: object):
        seen_missing.append(prompt_text)
        return (
            {
                "action": "plan",
                "intent": "external_workspace",
                "user_requested_docs": False,
                "targets": [],
                "plan_steps": [f"Confirm path {missing.as_posix()} with the user because it is missing on disk."],
                "limitation": "External path is missing_or_not_found on disk; do NOT invent files.",
                "reason": "external_workspace_not_in_workspace: missing on disk",
            },
            False,
        )

    with patch("frostbyte.smart_router.auto_route_policy", return_value=(False, "off")), patch(
        "frostbyte.headshot._call_headshot_llm", side_effect=_fake_call_missing
    ):
        out = handle_pre_invocation(
            {
                "conversationId": "sid-hook-missing",
                "cwd": str(ws),
                "lastUserInput": f"susun rencana edit untuk project {missing} lalu tulis di chat",
            },
            config=cfg,
        )
    assert len(seen_missing) == 1
    assert "disk_status=missing_or_not_found" in seen_missing[0]
    msg = _hook_injected_text(out)
    assert headshot.HEADSHOT_MARKER in msg
    assert "targets=0" in msg
    assert "missing" in msg.lower() or "not found" in msg.lower()
    assert "app.py" not in msg

    # Inaccessible path + LLM technical failure -> safe deterministic fallback PRESERVES tier2_attempted=True & timeout telemetry!
    locked = tmp_path / "LockedExternalRepo"
    real_exists = Path.exists

    def _deny_locked(self: Path) -> bool:
        if "LockedExternalRepo" in str(self):
            raise PermissionError("access denied")
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", _deny_locked)

    def _timeout_router(_p: str, **_k: object) -> dict[str, object]:
        raise TimeoutError("simulated upstream stall")

    pack_locked = headshot.build_headshot_pack(
        f"susun rencana edit untuk project {locked} lalu tulis di chat",
        ws,
        auto_index_cbm=False,
        tier2_caller=_timeout_router,
        tier2_cache_dir=tmp_path / "cache_locked",
    )
    assert pack_locked.targets == []
    assert pack_locked.has_content is True
    assert pack_locked.inferred_telemetry.get("external_workspace_status") == "inaccessible"
    assert pack_locked.inferred_telemetry.get("mode") == "deterministic_external_workspace_fallback"
    assert pack_locked.inferred_telemetry.get("tier2_attempted") is True
    assert pack_locked.inferred_telemetry.get("tier2_status") == "timeout"
    assert "inaccessible" in pack_locked.rendered.lower()
    assert "app.py" not in pack_locked.rendered


def test_quoted_ordinary_terms_vs_quoted_examples_decided_by_llm_without_regex_veto(tmp_path: Path) -> None:
    ws = tmp_path / "Super RTK"
    ext = tmp_path / "Formulatrix" / "DPLL_Ultrasonic_Frequency_Tracking"
    ext_spaced = tmp_path / "Some External Folder" / "Proj App"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    ext.mkdir(parents=True)
    ext_spaced.mkdir(parents=True)

    # 1) Real external prompts with ordinary quoted terms / trailing 'contoh' / quoted direct spaced path:
    #    reaches LLM with appears_quoted_example=no and delivers honest plan.
    real_prompts = [
        f'susun rencana "real edit" untuk project {ext} tulis di chat',
        f"susun rencana edit di {ext} beri contoh skenario uji",
        f'susun rencana edit di "{ext_spaced}" sekarang',
    ]
    for idx, prompt in enumerate(real_prompts):
        seen: list[str] = []

        def _plan_router(llm_p: str, **_kw: object) -> dict[str, object]:
            seen.append(llm_p)
            return {
                "action": "plan",
                "intent": "external_workspace",
                "targets": [],
                "plan_steps": ["Inspect external repo directly before editing."],
                "reason": "external_workspace_not_in_workspace: real external target",
            }

        pack = headshot.build_headshot_pack(
            prompt,
            ws,
            auto_index_cbm=False,
            tier2_caller=_plan_router,
            tier2_cache_dir=tmp_path / f"cache_real_{idx}",
        )
        assert len(seen) == 1
        assert "appears_quoted_example=no" in seen[0]
        assert pack.targets == []
        assert pack.has_content is True
        assert pack.inferred_telemetry.get("mode") == "llm_router"
        assert pack.inferred_telemetry.get("tier2_attempted") is True
        assert "Possible read-only investigation" in pack.rendered

    # 2) Quoted example / meta prompts: reaches LLM with appears_quoted_example=yes;
    #    when LLM returns skip/discussion, output is silent 0B (no forced external note, no fake targets).
    meta_prompts = [
        f'Saya butuh second opinion metodologi uji. Contoh prompt: "audit kode di {ext} dan laporkan masalahnya". Bagaimana evaluasinya?',
        f"evaluasi prompt ini: 'audit kode di {ext} sekarang'",
        f"menurutmu gimana? misalnya user kirim path {ext}",
    ]
    for idx, prompt in enumerate(meta_prompts):
        seen_meta: list[str] = []

        def _skip_router(llm_p: str, **_kw: object) -> dict[str, object]:
            seen_meta.append(llm_p)
            return {
                "action": "skip",
                "intent": "discussion",
                "user_requested_docs": False,
                "targets": [],
                "reason": "meta evaluation quoting an example path",
            }

        pack = headshot.build_headshot_pack(
            prompt,
            ws,
            auto_index_cbm=False,
            tier2_caller=_skip_router,
            tier2_cache_dir=tmp_path / f"cache_meta_{idx}",
        )
        assert len(seen_meta) == 1
        assert "appears_quoted_example=yes" in seen_meta[0]
        assert pack.targets == []
        assert pack.has_content is False
        assert pack.inferred_telemetry.get("tier2_action") == "skip"
        assert pack.inferred_telemetry.get("tier2_intent") == "discussion"


def test_periksa_chat_and_synonyms_accepted_semantically_while_unsolicited_md_rejected(tmp_path: Path) -> None:
    """Reviewer 3 #1 & Reviewer 4 #3: 'periksa chat dan langsung kerjakan' (and synonyms not in old verb whitelist)
    must be accepted via semantic authorization, while unsolicited Reviewer Chat.md remains rejected."""
    ws = tmp_path / "Super RTK"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "headshot.py").write_text("def build_headshot_pack():\n    return 1\n", encoding="utf-8")
    (ws / "Reviewer Chat.md").write_text("\n".join(f"line {i}" for i in range(1, 50)) + "\n", encoding="utf-8")

    # Case 1: 'periksa chat dan langsung kerjakan apa yang diminta' with explicit user_requested_docs=True
    pack_periksa = headshot.build_headshot_pack(
        "periksa chat dan langsung kerjakan apa yang diminta",
        ws,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "intent": "chat_read",
            "user_requested_docs": True,
            "targets": [{"path": "Reviewer Chat.md", "mode": "tail", "reason": "Permintaan eksplisit memeriksa chat"}],
            "reason": "Permintaan eksplisit membaca chat koordinasi",
        },
        tier2_cache_dir=tmp_path / "cache_periksa_1",
    )
    assert [t["path"] for t in pack_periksa.targets] == ["Reviewer Chat.md"]
    assert pack_periksa.targets[0]["mode"] == "tail"
    assert pack_periksa.has_content is True

    # Case 2: Legacy LLM payload (without user_requested_docs boolean, matching sid 355b3a41 real response)
    pack_legacy = headshot.build_headshot_pack(
        "tinjau obrolan reviewer terbaru dan tanggapi",
        ws,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "targets": [
                {
                    "path": "Reviewer Chat.md",
                    "mode": "tail",
                    "reason": "Permintaan eksplisit membaca chat koordinasi: pilih hanya Reviewer Chat.md",
                }
            ],
            "reason": "User asked to inspect reviewer chat",
        },
        tier2_cache_dir=tmp_path / "cache_periksa_2",
    )
    assert [t["path"] for t in pack_legacy.targets] == ["Reviewer Chat.md"]
    assert pack_legacy.targets[0]["mode"] == "tail"

    # Case 3: Negative control — unsolicited Reviewer Chat.md MUST still be rejected!
    pack_unsolicited = headshot.build_headshot_pack(
        "tolong perbaiki timeout di headshot",
        ws,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "intent": "code_task",
            "user_requested_docs": False,
            "targets": [
                {"path": "Reviewer Chat.md", "mode": "tail", "reason": "dirty"},
                {"path": "src/frostbyte/headshot.py", "symbol": "build_headshot_pack", "mode": "symbol", "reason": "timeout"},
            ],
            "reason": "fix timeout",
        },
        tier2_cache_dir=tmp_path / "cache_unsolicited",
    )
    assert [t["path"] for t in pack_unsolicited.targets] == ["src/frostbyte/headshot.py"]
    assert any(
        str(r).startswith("irrelevant_doc:Reviewer Chat.md")
        for r in (pack_unsolicited.inferred_telemetry.get("tier2_relevance_rejected") or [])
    )


def test_combined_hybrid_chat_and_external_workspace_delivers_local_target_plus_external_note(tmp_path: Path) -> None:
    ws = tmp_path / "Super RTK"
    ext = tmp_path / "Formulatrix" / "DPLL_Ultrasonic_Frequency_Tracking"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    (ws / "Reviewer Chat.md").write_text("line 1\nline 2\nlatest decision\n", encoding="utf-8")
    ext.mkdir(parents=True)

    called: list[str] = []

    def _router_hybrid(llm_p: str, **_kw: object) -> dict[str, object]:
        called.append(llm_p)
        return {
            "action": "read",
            "intent": "hybrid",
            "user_requested_docs": True,
            "targets": [{"path": "Reviewer Chat.md", "mode": "tail", "reason": "user asked to read chat"}],
            "limitation": f"External project {ext.as_posix()} was not pre-verified.",
            "reason": "read Reviewer Chat.md tail and note external project",
        }

    pack = headshot.build_headshot_pack(
        f"periksa chat lalu rencanakan uji di {ext}",
        ws,
        auto_index_cbm=False,
        tier2_caller=_router_hybrid,
        tier2_cache_dir=tmp_path / "cache_combo",
    )
    assert len(called) == 1
    assert [t["path"] for t in pack.targets] == ["Reviewer Chat.md"]
    assert pack.targets[0].get("mode") == "tail"
    assert pack.has_content is True
    assert "EXTERNAL_WORKSPACE_NOTE:" in pack.rendered
    assert ext.as_posix() in pack.rendered


def test_history_continuation_context_plumbing_and_goal_blocker_cache_invalidation(tmp_path: Path) -> None:
    """Reviewer 4 #2 & #7: goals, decisions, blockers, and tool outcomes MUST be plumbed even when recent_turns exist,
    and changing goal/blocker MUST invalidate a previously cached skip for the same continuation prompt."""
    from frostbyte import hook

    ws = tmp_path / "Super RTK"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "headshot.py").write_text(
        "def build_headshot_pack():\n    return 'ok'\n", encoding="utf-8"
    )
    tr_path = tmp_path / "transcript.jsonl"
    tr_path.write_text(
        "\n".join(
            json.dumps(r)
            for r in [
                {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>ubah headshot jadi LLM-primary</USER_REQUEST>"},
                {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Siap, menunggu keputusan arah dari reviewer."},
                {"step_index": 3, "type": "TOOL_RESULT", "tool_name": "fb_diagnose", "command": "pytest tests/test_headshot.py", "status": "passed"},
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Verify hook._collect_headshot_session_context plumbs goals, decisions, blockers, and tool outcomes
    collected_ctx, _ = hook._collect_headshot_session_context(
        ws_cwd=ws,
        prev_board={
            "primary_goal": "diskusi awal tanpa edit",
            "latest_user_decision": "User menyetujui arah LLM-primary penuh",
            "plan_open_objections": [{"reason": "HOLD: hapus veto regex pre-LLM"}],
            "last_test_summary": "232 passed",
        },
        primary_goal_now="Implementasi LLM-primary di headshot",
        prev_primary="diskusi awal tanpa edit",
        explicit_cwd=True,
        ws_norm=str(ws).lower(),
        rid="sid-hist-1",
        transcript_path=str(tr_path),
        current_user_step="4",
        current_prompt="lanjut kerjakan sekarang",
    )
    assert collected_ctx["active_goal"] == "Implementasi LLM-primary di headshot"
    assert collected_ctx["prior_goal"] == "diskusi awal tanpa edit"
    assert "LLM-primary" in collected_ctx["latest_user_decision"]
    assert any("HOLD" in b for b in collected_ctx["open_blockers"])
    assert any("fb_diagnose" in t for t in collected_ctx["recent_tool_outcomes"])
    assert len(collected_ctx["recent_turns"]) == 2

    # Cache invalidation test:
    # Turn A: Goal = pure discussion -> LLM returns skip (cached).
    # Turn B: SAME short prompt 'lanjut' + SAME recent_turns, but active_goal & blocker changed -> MUST miss cache!
    cache_dir = tmp_path / "cache_goal_shift"
    seen_prompts: list[str] = []

    def _context_aware_router(llm_p: str, **_kw: object) -> dict[str, object]:
        seen_prompts.append(llm_p)
        if "Implementasi LLM-primary di headshot" in llm_p:
            return {
                "action": "read",
                "intent": "continuation",
                "user_requested_docs": False,
                "targets": [
                    {"path": "src/frostbyte/headshot.py", "symbol": "build_headshot_pack", "mode": "symbol", "reason": "implement LLM-primary"}
                ],
                "reason": "active goal switched to LLM-primary implementation",
            }
        return {
            "action": "skip",
            "intent": "discussion",
            "user_requested_docs": False,
            "targets": [],
            "reason": "pure discussion phase",
        }

    ctx_before = {
        "sid": "sid-hist-1",
        "active_goal": "diskusi konseptual saja tanpa edit",
        "recent_turns": [{"role": "user", "text": "kita ngobrol konsep dulu"}],
    }
    p_before = headshot.build_headshot_pack(
        "lanjut",
        ws,
        sid="sid-hist-1",
        session_context=ctx_before,
        auto_index_cbm=False,
        tier2_caller=_context_aware_router,
        tier2_cache_dir=cache_dir,
    )
    assert len(seen_prompts) == 1
    assert p_before.has_content is False
    assert p_before.inferred_telemetry.get("tier2_status") == "skipped_by_llm"

    # Now goal + latest_user_decision + blocker changed, while prompt & recent_turns stay identical!
    ctx_after = {
        "sid": "sid-hist-1",
        "active_goal": "Implementasi LLM-primary di headshot",
        "prior_goal": "diskusi konseptual saja tanpa edit",
        "latest_user_decision": "User menyetujui implementasi LLM-primary sekarang",
        "open_blockers": ["HOLD: hapus veto regex pre-LLM"],
        "recent_tool_outcomes": ["fb_diagnose(pytest) -> passed"],
        "recent_turns": [{"role": "user", "text": "kita ngobrol konsep dulu"}],
    }
    p_after = headshot.build_headshot_pack(
        "lanjut",
        ws,
        sid="sid-hist-1",
        session_context=ctx_after,
        auto_index_cbm=False,
        tier2_caller=_context_aware_router,
        tier2_cache_dir=cache_dir,
    )
    assert len(seen_prompts) == 2, "goal/blocker change MUST invalidate prior cached skip"
    assert "[DERIVED_WORK_STATE | unverified_cache_not_user_authority]" in seen_prompts[1]
    assert "[BLOCKERS_AND_OPEN_WORK" in seen_prompts[1]
    assert "[RECENT_TOOL_OUTCOMES" in seen_prompts[1]
    assert "User menyetujui implementasi LLM-primary sekarang" in seen_prompts[1]
    assert [t["path"] for t in p_after.targets] == ["src/frostbyte/headshot.py"]
    assert p_after.has_content is True


def test_technical_failures_reported_as_technical_never_discussion(tmp_path: Path) -> None:
    ws = tmp_path / "Super RTK"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")

    # Timeout
    p_to = headshot.build_headshot_pack(
        "tolong audit modul app",
        ws,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: (_ for _ in ()).throw(TimeoutError("upstream timeout")),
        tier2_cache_dir=tmp_path / "cache_tech_to",
    )
    assert p_to.inferred_telemetry.get("tier2_status") == "timeout"
    assert p_to.skipped_reason == "llm_timeout"
    assert "discussion" not in p_to.skipped_reason.lower()

    # Malformed schema
    p_bad = headshot.build_headshot_pack(
        "tolong audit modul app",
        ws,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {"action": "invalid_enum", "targets": "not_a_list"},
        tier2_cache_dir=tmp_path / "cache_tech_bad",
    )
    assert p_bad.inferred_telemetry.get("tier2_status") == "malformed_json"
    assert "discussion" not in p_bad.skipped_reason.lower()


def test_pure_opinion_hook_remains_zero_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_TIER2", "1")
    ws = tmp_path / "Super RTK"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    cfg = Config(data_dir=tmp_path / "fb_data_chat")

    with patch("frostbyte.smart_router.auto_route_policy", return_value=(False, "off")), patch(
        "frostbyte.headshot._call_headshot_llm",
        return_value=({"action": "skip", "intent": "discussion", "targets": [], "reason": "pure conversational check"}, False),
    ) as mock_llm:
        out = handle_pre_invocation(
            {"conversationId": "sid-hook-opinion", "cwd": str(ws), "lastUserInput": "kamu paham kan apa gunanya headshot?"},
            config=cfg,
        )
    assert mock_llm.call_count == 1
    assert headshot.HEADSHOT_MARKER not in _hook_injected_text(out)
