from pathlib import Path

import pytest

from frostbyte import headshot


def test_detect_external_workspace_paths_and_current_workspace_alias(tmp_path: Path) -> None:
    ws = tmp_path / "Super RTK"
    ext = tmp_path / "Formulatrix" / "DPLL_Ultrasonic_Frequency_Tracking"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "app.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    ext.mkdir(parents=True)

    prompt = (
        "iya, susun rencana uji headshot untuk real edit. maksimal 10 run (5 pasang). tulis di caht. "
        f"project edit yang digunakan ada di {ext} . tulis di chat"
    )
    assert headshot._detect_external_workspace_paths(prompt, ws) == [ext.as_posix()]

    # Current workspace path (even with spaces/trailing punctuation) must never count as external.
    assert headshot._detect_external_workspace_paths(f"workspace={ws.as_posix()} sid=74192eeb", ws) == []
    assert headshot._detect_external_workspace_paths(f"edit {ws / 'src' / 'app.py'} sekarang", ws) == []

    # Forward slashes / backslashes / duplicates are normalized and deduped.
    mixed = f"target {ext.as_posix()} dan {str(ext).replace('/', chr(92))} ."
    assert headshot._detect_external_workspace_paths(mixed, ws) == [ext.as_posix()]


def test_external_workspace_prompt_abstains_honestly_without_llm(tmp_path: Path) -> None:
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

    def _router(_prompt: str, **_kw: object) -> dict[str, object]:
        calls.append(_prompt)
        return {"action": "skip", "targets": [], "reason": "User is asking for a discussion/plan"}

    pack = headshot.build_headshot_pack(
        prompt,
        ws,
        auto_index_cbm=False,
        tier2_caller=_router,
        tier2_cache_dir=tmp_path / "cache_ext",
    )

    assert calls == [], "external-workspace limitation must be deterministic (0 LLM)"
    assert pack.targets == []
    assert pack.has_content is False
    assert pack.skipped_reason == "abstained_external_workspace"
    tel = pack.inferred_telemetry
    assert tel.get("mode") == "deterministic_external_workspace"
    assert tel.get("tier2_attempted") is False
    assert tel.get("abstained") is True
    assert tel.get("abstain_reason") == "external_workspace_not_in_workspace"
    assert ext.as_posix() in str(tel.get("external_workspace"))
    reason = str(tel.get("tier2_reason") or "")
    assert reason.startswith("external_workspace_not_in_workspace:")
    assert "external project" in reason
    assert "discussion" not in reason.lower()
    assert "inspect" in reason.lower()

    outcome = headshot.classify_headshot_outcome(
        injected=False,
        reused=False,
        target_count=0,
        candidate_count=0,
        test_count=0,
        skipped_reason=pack.skipped_reason,
        abstained=bool(tel.get("abstained")),
        inferred_mode=str(tel.get("mode") or ""),
    )
    assert outcome == "abstained"

    rec = headshot._build_headshot_event_record(
        prompt=prompt,
        workspace=ws,
        sid="sid-ext-ws",
        injected=False,
        pack_hash="",
        source="none",
        latency_ms=pack.latency_ms,
        targets=[],
        candidates=[],
        tests=[],
        abstained=True,
        abstain_reason=str(tel.get("abstain_reason") or ""),
        skipped_reason=pack.skipped_reason,
        action="skip",
        reason=reason,
        inferred_mode=str(tel.get("mode") or ""),
        tier2={
            "attempted": False,
            "status": "",
            "action": "skip",
            "reason": reason,
            "provider": "deterministic",
            "model": "",
        },
    )
    assert rec["outcome"] == "abstained"
    assert rec["abstain_reason"] == "external_workspace_not_in_workspace"
    assert rec["skipped_reason"] == "abstained_external_workspace"
    assert str(rec["reason"]).startswith("external_workspace_not_in_workspace:")
    assert "discussion" not in str(rec["reason"]).lower()


def test_current_workspace_planning_prompt_still_reaches_router_with_inspection_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "Super RTK"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    seen: list[str] = []

    def _router(prompt_text: str, **_kw: object) -> dict[str, object]:
        seen.append(prompt_text)
        return {
            "action": "skip",
            "targets": [],
            "reason": "planning skipped by mock",
            "provider": "native",
            "model": "mock",
        }

    pack = headshot.build_headshot_pack(
        "susun rencana uji untuk real edit fitur ini dan tulis di chat",
        ws,
        auto_index_cbm=False,
        tier2_caller=_router,
        tier2_cache_dir=tmp_path / "cache_plan",
    )
    assert len(seen) == 1
    assert "Inspection-based planning / test-strategy / verification-plan / roadmap" in seen[0]
    assert "external_workspace_not_in_workspace" in seen[0]
    assert pack.inferred_telemetry.get("mode") == "llm_router"
    assert pack.skipped_reason != "abstained_external_workspace"

    # Cache epoch busts any pre-fix cached skip entry (old keys had no epoch prefix).
    cache_file = tmp_path / "cache_plan" / "headshot_tier2_cache.json"
    if cache_file.is_file():
        import json

        entries = json.loads(cache_file.read_text(encoding="utf-8"))
        assert entries
        assert all(k.startswith(headshot._TIER2_CACHE_EPOCH + "::") for k in entries)


def test_missing_external_project_abstains_honestly_without_fake_targets(tmp_path: Path) -> None:
    ws = tmp_path / "Super RTK"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    missing = tmp_path / "MissingRepoDoesNotExist"

    pack = headshot.build_headshot_pack(
        f"susun rencana edit untuk project {missing} lalu tulis di chat",
        ws,
        auto_index_cbm=False,
        tier2_caller=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("router must not run")),
        tier2_cache_dir=tmp_path / "cache_missing",
    )
    assert pack.targets == []
    assert pack.has_content is False
    tel = pack.inferred_telemetry
    assert tel.get("abstained") is True
    assert tel.get("abstain_reason") == "external_workspace_not_in_workspace"
    assert "inspect" in str(tel.get("tier2_reason") or "").lower()


def test_quoted_example_external_path_does_not_become_external_workspace_intent(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "Super RTK"
    ext = tmp_path / "ExtRepo"
    (ws / "src" / "frostbyte").mkdir(parents=True)
    (ws / "src" / "frostbyte" / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    ext.mkdir()
    prompt = (
        'Saya butuh second opinion metodologi uji. Contoh prompt: '
        f'"audit kode di {ext} dan laporkan masalahnya". Bagaimana evaluasinya?'
    )
    called: list[str] = []

    def _misbehaving(_prompt: str, **_kw: object) -> dict[str, object]:
        called.append(_prompt)
        return {
            "action": "read",
            "targets": [{"path": "src/frostbyte/app.py", "mode": "tail", "reason": "example"}],
            "reason": "quoted example",
        }

    pack = headshot.build_headshot_pack(
        prompt,
        ws,
        auto_index_cbm=False,
        tier2_caller=_misbehaving,
        tier2_cache_dir=tmp_path / "cache_quoted",
    )
    assert len(called) == 1
    assert pack.targets == [], "quoted/example path must not become an anchor or workspace intent"
    assert pack.inferred_telemetry.get("mode") != "deterministic_external_workspace"
    assert pack.inferred_telemetry.get("abstain_reason") == "meta_second_opinion"
    assert pack.inferred_telemetry.get("abstain_reason") != "external_workspace_not_in_workspace"
