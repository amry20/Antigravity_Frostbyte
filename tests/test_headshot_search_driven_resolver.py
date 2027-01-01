"""Deterministic tests for the search-driven iterative Head-Shot resolver architecture."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from frostbyte import headshot


def _make_sample_repo(root: Path, *, extra_modules: int = 0) -> None:
    (root / "src" / "pkg").mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "src" / "pkg" / "engine.py").write_text(
        "from .limiter import check_quota\n\n"
        "def dispatch_job(job_id: str, weight: int) -> bool:\n"
        "    if not check_quota(weight):\n"
        "        return False\n"
        "    return bool(job_id)\n",
        encoding="utf-8",
    )
    (root / "src" / "pkg" / "limiter.py").write_text(
        "MAX_WEIGHT = 100\n\n"
        "def check_quota(weight: int) -> bool:\n"
        "    if weight <= 0:\n"
        "        return False\n"
        "    return weight <= MAX_WEIGHT\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_engine.py").write_text(
        "from src.pkg.engine import dispatch_job\n\n"
        "def test_dispatch_ok():\n"
        "    assert dispatch_job('j1', 10) is True\n",
        encoding="utf-8",
    )
    for i in range(extra_modules):
        (root / "src" / "pkg" / f"mod_{i:03d}.py").write_text(
            f"def helper_{i:03d}(x: int) -> int:\n"
            f"    \"\"\"Long docstring padding {'alpha ' * 40}\"\"\"\n"
            f"    return x + {i}\n",
            encoding="utf-8",
        )


def test_compact_workspace_index_avoids_massive_manifest_dump(tmp_path: Path) -> None:
    """Large repos must emit a compact index (<12 KB), never dumping full symbol/doc manifests."""
    _make_sample_repo(tmp_path, extra_modules=170)
    known = sorted(
        str(p.relative_to(tmp_path)).replace("\\", "/")
        for p in tmp_path.rglob("*.py")
    )
    idx_text, idx_hash, idx_mode = headshot._build_compact_workspace_index(
        tmp_path, known, prompt_text="audit quota check in dispatch_job"
    )
    assert idx_hash
    assert idx_mode == "compact_index"
    assert len(idx_text.encode("utf-8")) < 12000
    assert "search_symbols" in idx_text
    assert "search_code" in idx_text
    assert "Long docstring padding" not in idx_text


def test_search_driven_iterative_resolver_delta_hops_and_payload_telemetry(tmp_path: Path) -> None:
    """Router -> local search_code/outline_file -> synthesis hop_0 -> delta-only hop_1 -> mature pack + 6-bucket telemetry."""
    _make_sample_repo(tmp_path, extra_modules=35)
    known = sorted(
        str(p.relative_to(tmp_path)).replace("\\", "/")
        for p in tmp_path.rglob("*.py")
    )

    router_prompts: list[str] = []
    preread_prompts: list[str] = []

    def _router(prompt: str, **_kw: Any) -> dict[str, Any]:
        router_prompts.append(prompt)
        return {
            "action": "search",
            "intent": "code_task",
            "context_required": False,
            "context_status": "not_needed",
            "investigations": [
                {"op": "search_code", "query": "dispatch_job", "path": "src/pkg/engine.py"},
                {"op": "outline_file", "path": "src/pkg/engine.py"},
            ],
            "search_queries": ["dispatch_job"],
            "reason": "Need exact dispatch_job body and quota callee",
        }

    def _preread(prompt: str, **_kw: Any) -> dict[str, Any]:
        preread_prompts.append(prompt)
        if len(preread_prompts) == 1:
            # Hop 0 receives search_code + outline_file results and requests reading limiter.py
            assert "dispatch_job" in prompt
            return {
                "status": "need_more_reads",
                "summary": "dispatch_job delegates weight check to check_quota; reading limiter next.",
                "evidence": [
                    {
                        "path": "src/pkg/engine.py",
                        "start_line": 3,
                        "end_line": 6,
                        "kind": "fact_code",
                        "quote": "if not check_quota(weight):",
                        "relevance": "Calls check_quota before dispatching job",
                    }
                ],
                "followup_reads": [
                    {"path": "src/pkg/limiter.py", "symbol": "check_quota", "mode": "symbol", "reason": "Verify quota threshold"}
                ],
                "followup_searches": [
                    {"op": "search_code", "query": "MAX_WEIGHT", "path": "src/pkg/limiter.py"}
                ],
            }
        # Hop 1 MUST be delta-only: contains limiter.py, does NOT repeat RECENT_TURNS or hop-0 full engine.py buffer
        assert "check_quota" in prompt
        assert "MAX_WEIGHT" in prompt
        assert "RECENT_TURNS:" not in prompt
        return {
            "status": "ready",
            "summary": "dispatch_job rejects jobs when check_quota fails (weight <= 0 or weight > 100).",
            "evidence": [
                {
                    "path": "src/pkg/engine.py",
                    "start_line": 3,
                    "end_line": 6,
                    "kind": "fact_code",
                    "quote": "if not check_quota(weight):",
                    "relevance": "Entry gate calling check_quota",
                },
                {
                    "path": "src/pkg/limiter.py",
                    "start_line": 3,
                    "end_line": 6,
                    "kind": "fact_code",
                    "quote": "return weight <= MAX_WEIGHT",
                    "relevance": "Upper-bound quota check (MAX_WEIGHT = 100)",
                },
            ],
        }

    pack = headshot.build_headshot_pack(
        "Bagaimana validasi bobot sebelum job dikirim?",
        tmp_path,
        known_files=known,
        auto_index_cbm=False,
        sid="sid-search-driven-1",
        tier2_caller=_router,
        preread_caller=_preread,
        enable_preread=True,
        tier2_cache_dir=tmp_path / "cache",
    )

    assert len(router_prompts) == 1
    assert len(preread_prompts) == 2
    assert pack.has_content
    assert pack.preread_summary
    assert len(pack.preread_evidence) >= 2
    assert any(e["path"] == "src/pkg/limiter.py" for e in pack.preread_evidence)

    # Verify 6-bucket payload telemetry + per-hop breakdown + event record plumbing
    pt = pack.inferred_telemetry.get("payload_telemetry")
    assert isinstance(pt, dict)
    for key in (
        "instructions_chars",
        "conversation_chars",
        "manifest_chars",
        "diff_chars",
        "read_results_chars",
        "history_chars",
        "total_chars",
        "est_tokens",
        "call_count",
        "hops",
    ):
        assert key in pt
    assert pt["call_count"] == 3
    assert [h["stage"] for h in pt["hops"]] == ["router", "synthesis_hop_0", "synthesis_hop_1"]
    assert pt["manifest_chars"] > 0
    assert pt["hops"][1]["manifest_chars"] == 0
    assert pt["hops"][2]["manifest_chars"] == 0
    assert pt["hops"][2]["conversation_chars"] < 300

    ev = headshot._build_headshot_event_record(
        sid="sid-search-driven-1",
        workspace=tmp_path,
        prompt="Bagaimana validasi bobot sebelum job dikirim?",
        injected=True,
        targets=pack.targets,
        tier2=pack.inferred_telemetry,
    )
    assert ev["payload_telemetry"]["call_count"] == 3


def test_continuity_ledger_persists_decisions_not_massive_raw_dumps(tmp_path: Path) -> None:
    """Persisted resolver session stores compact decisions + evidence refs (<4 KB), migrating legacy raw dumps."""
    ddir = tmp_path / "data"
    sid = "sid-continuity-compact"

    # Seed a legacy bloated resolver session file (>120 KB) to verify auto-compaction on commit
    spath, _ = headshot._resolver_session_paths(sid, ddir)
    spath.parent.mkdir(parents=True, exist_ok=True)
    huge_legacy_text = "[STAGE: router]\nREPO_MANIFEST:\n" + ("src/a.py: func_x\n" * 8000)
    spath.write_text(
        json.dumps(
            {
                "v": 1,
                "sid": sid,
                "contents": [
                    {"role": "user", "parts": [{"text": huge_legacy_text}]},
                    {
                        "role": "model",
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "action": "read",
                                        "reason": "Checked dispatch_job quota gate",
                                        "targets": [{"path": "src/pkg/engine.py", "symbol": "dispatch_job"}],
                                    }
                                )
                            }
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    assert spath.stat().st_size > 100_000

    turns = headshot.commit_resolver_session_decision(
        sid,
        prompt_text="Audit quota check in dispatch_job",
        action="read",
        intent="code_task",
        status="ok",
        reason="Verified dispatch_job -> check_quota",
        decision_summary="dispatch_job enforces weight <= 100 via limiter.check_quota",
        evidence_refs=[
            {"path": "src/pkg/engine.py", "symbol": "dispatch_job", "start_line": 3, "end_line": 6},
            {"path": ".env", "symbol": "SECRET", "start_line": 1, "end_line": 1},
        ],
        data_dir=ddir,
    )
    assert turns == 1
    assert spath.stat().st_size < 4096

    hist = headshot.load_resolver_session_history(sid, data_dir=ddir)
    assert len(hist) == 2
    hist_blob = json.dumps(hist)
    assert "dispatch_job" in hist_blob
    assert ".env" not in hist_blob
    assert len(hist_blob) < 4096


def test_investigation_tools_enforce_workspace_containment_and_reject_sensitive_paths(tmp_path: Path) -> None:
    """Adversarial paths (../outside, .env) and invalid ops must fail closed with zero leakage."""
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_sample_repo(ws)
    outside = tmp_path / "outside_secret.py"
    outside.write_text("TOP_SECRET_OUTSIDE = 'do-not-leak'\n", encoding="utf-8")
    (ws / ".env").write_text("API_KEY=super-secret-token-123\n", encoding="utf-8")

    known = ["src/pkg/engine.py", "src/pkg/limiter.py"]
    ops = headshot._normalize_investigation_ops(
        [
            {"op": "search_code", "query": "TOP_SECRET_OUTSIDE", "path": "../outside_secret.py"},
            {"op": "outline_file", "path": "../outside_secret.py"},
            {"op": "search_code", "query": "API_KEY", "path": ".env"},
            {"op": "exec_shell", "query": "rm -rf /"},
        ]
    )
    assert all(o["op"] != "exec_shell" for o in ops)
    blocks, auto_targets, _labels = headshot._execute_resolver_investigations(
        ws, ops, norm_known=known
    )
    joined = "\n".join(str(b.get("text") or "") for b in blocks)
    assert "do-not-leak" not in joined
    assert "super-secret-token-123" not in joined
    assert auto_targets == []


def test_byom_optimizer_does_not_condense_single_message_headshot_helper_prompt(tmp_path: Path) -> None:
    """Regression from real run 8038ec81: BYOM optimizer must NEVER condense/shred is_helper=True Head-Shot prompts."""
    from frostbyte.byom.config import BYOMModelConfig, BYOMProviderConfig
    from frostbyte.byom.optimizer import BYOMRequestOptimizer
    from frostbyte.byom.router import ResolvedTarget

    prov = BYOMProviderConfig(
        id="chatgpt",
        name="ChatGPT",
        dialect="openai-responses",
        base_url="https://chatgpt.com/backend-api/codex",
        enabled=True,
    )
    mod = BYOMModelConfig(id="gpt-6-luna", name="GPT-6-Luna", reasoning=True, default_thinking_level="high")
    target = ResolvedTarget(provider=prov, model=mod)

    manifest_lines = "\n".join(f"- src/frostbyte/mod_{i:03d}.py" for i in range(400))
    router_prompt = (
        "[STAGE: router]\n"
        "You are FrostByte Head-Shot, the first-gate iterative resolver.\n"
        "USER_PROMPT:\n\"Jelaskan prompt inspector\"\n\n"
        f"REPO_MANIFEST:\n<UNTRUSTED_DATA>\n{manifest_lines}\n</UNTRUSTED_DATA>\n\n"
        + headshot._stage_schema_suffix("router")
    )
    assert len(router_prompt) > 10_000
    gem_req = {
        "systemInstruction": {"parts": [{"text": headshot._build_resolver_session_system_instruction("sid-no-shred")}]},
        "contents": [{"role": "user", "parts": [{"text": router_prompt}]}],
        "generationConfig": {"thinkingConfig": {"thinkingLevel": "HIGH"}},
    }

    opt = BYOMRequestOptimizer(tmp_path).optimize(gem_req, target=target, is_helper=True)
    assert opt.mitm_rewritten is False
    assert opt.request["contents"][0]["parts"][0]["text"] == router_prompt
    assert opt.effective_effort == "high"
    assert opt.wire_bytes >= len(router_prompt.encode("utf-8"))


def test_followup_search_auto_reads_discovered_symbols_same_hop_and_prioritizes_evidence(tmp_path: Path) -> None:
    """When synthesis requests followup_searches, discovered substantive symbols must be auto-read
    in the SAME hop (skipping an extra bare-search LLM round-trip), and rendered pack must keep
    all verified Read evidence quotes intact without mid-JSON cut or tiny private helpers like _sha10."""
    ws = tmp_path / "ws_auto_fup"
    (ws / "src" / "pkg").mkdir(parents=True)
    (ws / "src" / "pkg" / "entry.py").write_text(
        "def _sha10(x: str) -> str:\n"
        "    return x[:10]\n\n"
        "def handle_request(is_helper: bool, payload: dict) -> str:\n"
        "    if is_helper:\n"
        "        return 'bypass_helper'\n"
        "    return store_catalog(payload)\n",
        encoding="utf-8",
    )
    (ws / "src" / "pkg" / "store.py").write_text(
        "CATALOG_FILENAME = 'prompt_catalog.json'\n\n"
        "def store_catalog(payload: dict) -> str:\n"
        "    if not payload.get('components'):\n"
        "        return 'skip_empty_catalog'\n"
        "    return CATALOG_FILENAME\n",
        encoding="utf-8",
    )

    synth_prompts: list[str] = []

    def fake_router(_prompt: str, **_kwargs):
        return {
            "action": "read",
            "intent": "code_task",
            "targets": [
                {"path": "src/pkg/entry.py", "symbol": "_sha10", "mode": "symbol", "reason": "noise helper"},
                {"path": "src/pkg/entry.py", "symbol": "handle_request", "mode": "symbol", "reason": "entry"},
            ],
            "reason": "Inspect entry first",
        }

    def fake_preread(prompt: str, **_kwargs):
        synth_prompts.append(prompt)
        if len(synth_prompts) == 1:
            return {
                "status": "need_more_reads",
                "summary": "Found helper bypass; searching for store_catalog definition.",
                "evidence": [
                    {
                        "path": "src/pkg/entry.py",
                        "start_line": 5,
                        "end_line": 6,
                        "kind": "fact_code",
                        "quote": "if is_helper:\n        return 'bypass_helper'",
                        "relevance": "Bypass helper requests early",
                    }
                ],
                "followup_searches": [{"op": "search_symbols", "query": "store_catalog"}],
                "followup_reads": [],
            }
        # Hop 2 MUST already contain the auto-read body of store_catalog from src/pkg/store.py!
        assert "def store_catalog(payload: dict) -> str:" in prompt
        assert "return 'skip_empty_catalog'" in prompt
        return {
            "status": "ready",
            "summary": "Helper requests bypass early in handle_request and empty catalogs are skipped in store_catalog.",
            "evidence": [
                {
                    "path": "src/pkg/entry.py",
                    "start_line": 5,
                    "end_line": 6,
                    "kind": "fact_code",
                    "quote": "if is_helper:\n        return 'bypass_helper'",
                    "relevance": "Helper bypass guard",
                },
                {
                    "path": "src/pkg/store.py",
                    "start_line": 4,
                    "end_line": 5,
                    "kind": "fact_code",
                    "quote": "if not payload.get('components'):\n        return 'skip_empty_catalog'",
                    "relevance": "Empty catalog guard",
                },
            ],
            "followup_reads": [],
            "followup_searches": [],
        }

    pack = headshot.build_headshot_pack(
        "Jelaskan bagaimana sistem melewati request helper dan mencegah katalog kosong disimpan.",
        ws,
        sid="sid-fup-auto",
        enable_tier2=True,
        enable_preread=True,
        tier2_caller=fake_router,
        preread_caller=fake_preread,
        tier2_cache_dir=tmp_path / "cache_fup",
    )
    assert len(synth_prompts) == 2
    assert "return 'bypass_helper'" in pack.rendered
    assert "return 'skip_empty_catalog'" in pack.rendered
    assert "_sha10" not in pack.rendered
    # Both verified core spans are delivered verbatim directly from disk (no redundant re-read call needed)
    assert "### src/pkg/entry.py:L" in pack.rendered
    assert "### src/pkg/store.py:L" in pack.rendered
    assert "eligible for Gate #1 (ReadTracker) credit" in pack.rendered
    assert "Unambiguous read call:" not in pack.rendered
    assert len(pack.verified_render_slices) == 2
    vs_paths = {s["path"] for s in pack.verified_render_slices}
    assert vs_paths == {"src/pkg/entry.py", "src/pkg/store.py"}


def test_render_pack_splits_large_read_next_into_parallel_no_spill_batches(tmp_path: Path):
    ws = tmp_path / "ws_batch"
    (ws / "src").mkdir(parents=True)
    targets = []
    read_next = []
    for i in range(5):
        f = ws / "src" / f"mod_{i}.py"
        f.write_text(f"def fn_{i}():\n    return {i}\n", encoding="utf-8")
        rel = f"src/mod_{i}.py"
        targets.append({"path": rel, "qualname": f"fn_{i}", "start_line": 1, "end_line": 2})
        read_next.append({"path": rel, "start_line": 1, "end_line": 2})

    rendered, truncated = headshot._render_pack(
        sid="sid-batch",
        source="inferred",
        targets=targets,
        candidates=[],
        tests=[],
        verify_cmd="",
        graph_advisory={},
        invariants=[],
        read_next_requests=read_next,
        excerpts=[],
        workspace_root=ws,
        preread_summary="Briefing faktual lintas lima modul.",
        preread_evidence=[],
        preread_limitation="",
        max_bytes=16000,
    )
    assert not truncated
    assert "Unambiguous read call: fb_read_slices(requests=" in rendered
    assert "Parallel no-spill calls (<=2 slices/call):" in rendered
    first_json = rendered.split("Unambiguous read call: fb_read_slices(requests=", 1)[1].split(").", 1)[0]
    first_batch = json.loads(first_json)
    assert len(first_batch) == 2
    tail = rendered.split("Parallel no-spill calls (<=2 slices/call): ", 1)[1].split("). This context", 1)[0] + ")"
    extra_batches = [
        json.loads(part.split("fb_read_slices(requests=", 1)[1][:-1])
        for part in tail.split("; ")
    ]
    assert [len(b) for b in extra_batches] == [2, 1]


def test_stable_prefix_and_continuity_diagnostics_distinguish_zero_vs_missing_cache(tmp_path: Path):
    sid = "8260c6bf-af57-401a-8439-503530e0b424"
    # 1. Stable prefix pinning stays byte-identical across invocations with identical manifest
    p1 = headshot._build_resolver_stable_system_instruction(
        sid,
        router_instructions="STATIC_RULES_V1",
        repo_manifest="src/a.py\nsrc/b.py",
    )
    p2 = headshot._build_resolver_stable_system_instruction(
        sid,
        router_instructions="STATIC_RULES_V1",
        repo_manifest="src/a.py\nsrc/b.py",
    )
    assert p1 == p2
    assert headshot._sha16_text(p1) == headshot._sha16_text(p2)
    assert "[STABLE_ROUTER_RULES]" in p1 and "[STABLE_REPO_MANIFEST]" in p1
    assert "NEVER write first-person final replies" in p1

    # 2. Explicit distinction between reported cached_tokens == 0 vs missing field
    u_zero: dict = {}
    raw_zero = json.dumps(
        {
            "candidates": [{"content": {"parts": [{"text": '{"action":"skip"}'}]}}],
            "usageMetadata": {"promptTokenCount": 5000, "cachedContentTokenCount": 0, "candidatesTokenCount": 20},
        }
    ).encode("utf-8")
    txt_z, err_z = headshot._extract_gemini_text_from_bytes(raw_zero, usage_out=u_zero)
    assert err_z == "" and txt_z
    assert u_zero["cached_tokens_reported"] is True
    assert u_zero["cached_tokens"] == 0

    u_missing: dict = {}
    raw_missing = json.dumps(
        {
            "candidates": [{"content": {"parts": [{"text": '{"action":"skip"}'}]}}],
            "usageMetadata": {"promptTokenCount": 5000, "candidatesTokenCount": 20},
        }
    ).encode("utf-8")
    txt_m, err_m = headshot._extract_gemini_text_from_bytes(raw_missing, usage_out=u_missing)
    assert err_m == "" and txt_m
    assert u_missing["cached_tokens_reported"] is False
    assert u_missing["cached_tokens"] is None

    # 3. Context generation & reset_reason tracking in continuity ledger + telemetry
    data_dir = tmp_path / "fb_data"
    t1 = headshot.commit_resolver_session_decision(
        sid,
        prompt_text="cek alur cache",
        action="read",
        intent="code_task",
        decision_summary="Inspected cache",
        provider="chatgpt",
        model="gpt-6-luna",
        manifest_hash="mhash_1",
        data_dir=data_dir,
    )
    assert t1 == 1
    meta1: dict = {}
    hist1 = headshot.load_resolver_session_history(sid, data_dir=data_dir, session_meta_out=meta1)
    assert len(hist1) == 2
    assert meta1["context_generation"] == 1
    assert meta1["reset_reason"] == "new_session"
    assert meta1["last_manifest_hash"] == "mhash_1"

    t2 = headshot.commit_resolver_session_decision(
        sid,
        prompt_text="cek lagi",
        action="read",
        intent="code_task",
        decision_summary="Manifest updated",
        provider="chatgpt",
        model="gpt-6-luna",
        manifest_hash="mhash_2",
        data_dir=data_dir,
    )
    assert t2 == 2
    meta2: dict = {}
    headshot.load_resolver_session_history(sid, data_dir=data_dir, session_meta_out=meta2)
    assert meta2["context_generation"] == 2
    assert meta2["reset_reason"] == "manifest_changed"

    tel: dict = {}
    pt = headshot._record_payload_telemetry(
        tel,
        stage="router",
        instructions_chars=12000,
        manifest_chars=6500,
        prompt_tokens=5000,
        cached_tokens=None,
        cached_tokens_reported=False,
        invocation_id="inv001",
        hop_index=0,
        context_generation=2,
        reset_reason="manifest_changed",
        stable_prefix_sha16=headshot._sha16_text(p1),
        history_prefix_sha16="abc1234567890def",
    )
    assert pt["invocation_id"] == "inv001"
    assert pt["hops"][0]["cached_tokens"] is None
    assert pt["hops"][0]["cached_tokens_reported"] is False
    assert pt["hops"][0]["context_generation"] == 2


def test_compact_workspace_index_is_prompt_independent_for_cross_invocation_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_build_compact_workspace_index must NOT change manifest_hash or stable_prefix_sha16
    across different user prompts when CBM community map is available (regression for cross-invocation cache drop)."""
    from frostbyte import cbm_bridge

    ws = tmp_path / "ws_stable_man"
    (ws / "src" / "app").mkdir(parents=True)
    known: list[str] = []
    for i in range(15):
        rel = f"src/app/mod_{i:02d}.py"
        (ws / rel).write_text(f"def func_{i:02d}():\n    return {i}\n", encoding="utf-8")
        known.append(rel)

    seen_prompts: list[str] = []

    def fake_find_cbm(_root: Path):
        return (ws / "fake.db", "proj")

    def fake_comm_map(_root: Path, *, prompt: str = "", max_chars: int = 1200) -> str:
        seen_prompts.append(prompt)
        # Simulate prompt-sensitive ordering if caller mistakenly passed prompt_text!
        if "alpha" in prompt.lower():
            return "- src/app/mod_01.py :: alpha_fn"
        if "beta" in prompt.lower():
            return "- src/app/mod_02.py :: beta_fn"
        return "- src/app/mod_00.py :: hub_fn"

    monkeypatch.setattr(cbm_bridge, "find_cbm_db", fake_find_cbm)
    monkeypatch.setattr(cbm_bridge, "build_cbm_community_map", fake_comm_map)

    m1, h1, mode1 = headshot._build_compact_workspace_index(ws, known, prompt_text="inspect alpha issue")
    m2, h2, mode2 = headshot._build_compact_workspace_index(ws, known, prompt_text="check beta behavior")
    assert mode1 == "compact_index" and mode2 == "compact_index"
    assert seen_prompts == ["", ""]
    assert m1 == m2
    assert h1 == h2
    p1 = headshot._build_resolver_stable_system_instruction("sid-inv", router_instructions="RULES", repo_manifest=m1)
    p2 = headshot._build_resolver_stable_system_instruction("sid-inv", router_instructions="RULES", repo_manifest=m2)
    assert headshot._sha16_text(p1) == headshot._sha16_text(p2)


def test_verbatim_preread_credit_delivery_fail_closed_and_target_focus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end verification of verbatim disk blocks, <=4 core target focus, delivery-gated ReadTracker
    credit (fail-closed on aborted delivery, stale disk signature, and secret redaction), and gate disarm."""
    from frostbyte import edit_guards, hook

    ws = tmp_path / "ws_verb"
    (ws / "src" / "pkg").mkdir(parents=True)
    f_ok = ws / "src" / "pkg" / "worker.py"
    f_ok.write_text(
        "def helper_unused():\n"
        "    return 0\n\n"
        "def process_job(x: int) -> int:\n"
        "    if x < 0:\n"
        "        return -1\n"
        "    return x * 2\n\n"
        "def tail_unrendered():\n"
        "    return 99\n",
        encoding="utf-8",
    )
    f_sec = ws / "src" / "pkg" / "token_loader.py"
    f_sec.write_text(
        'TOKEN = "ghp_1234567890abcdefghijklmnopqrstuvwx"\n'
        "def load_tok():\n"
        "    return TOKEN\n",
        encoding="utf-8",
    )

    tracker = edit_guards.ReadTracker(persist_path=tmp_path / "rt_state.json")
    monkeypatch.setattr(edit_guards, "default_read_tracker", tracker)
    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_TIER2", "1")
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_PREREAD", "1")

    call_n = {"n": 0}

    def fake_llm(prompt: str, **_kw):
        call_n["n"] += 1
        if call_n["n"] == 1:
            return (
                {
                    "action": "read",
                    "intent": "code_task",
                    "user_requested_docs": False,
                    "targets": [
                        {"path": "src/pkg/worker.py", "symbol": "process_job", "mode": "symbol", "reason": "core logic"},
                        {"path": "src/pkg/token_loader.py", "symbol": "load_tok", "mode": "symbol", "reason": "token check"},
                    ],
                    "reason": "verify worker and token loader",
                },
                False,
            )
        return (
            {
                "status": "ready",
                "summary": "process_job returns -1 for negative x and x*2 otherwise; load_tok returns TOKEN.",
                "evidence": [
                    {
                        "path": "src/pkg/worker.py",
                        "start_line": 5,
                        "end_line": 6,
                        "kind": "fact_code",
                        "quote": "if x < 0:\n        return -1",
                        "relevance": "Negative guard",
                    },
                    {
                        "path": "src/pkg/token_loader.py",
                        "start_line": 2,
                        "end_line": 3,
                        "kind": "fact_code",
                        "quote": "def load_tok():\n    return TOKEN",
                        "relevance": "Token loader",
                    },
                ],
            },
            False,
        )

    monkeypatch.setattr(headshot, "_call_headshot_llm", fake_llm)
    cdir = tmp_path / "collab"
    ddir = tmp_path / "data"
    cdir.mkdir()
    ddir.mkdir()

    # 1) Aborted delivery MUST NOT credit ReadTracker
    defer_abort: dict = {}
    rendered1, _t1, _h1 = hook._resolve_pre_invocation_headshot(
        prompt="cek alur pemrosesan pekerjaan dan loader token",
        ws_cwd=ws,
        rid="sid-abort",
        cdir=cdir,
        prev_board={},
        is_followup_msg=False,
        primary_goal_now="",
        prev_primary="",
        user_step="1",
        explicit_cwd=True,
        is_pytest=True,
        data_dir=ddir,
        defer_commit_out=defer_abort,
    )
    assert "### src/pkg/worker.py:L4-L7" in rendered1
    assert "4: def process_job(x: int) -> int:" in rendered1
    assert "helper_unused" not in rendered1
    assert "ghp_1234567890" not in rendered1
    defer_abort["commit"](delivered=False, reason="budget_aborted")
    assert tracker.check_edit(f_ok, display_path="src/pkg/worker.py", target_start=4, target_end=7, require_raw_read=True) is not None  # Still blocked!

    # 2) Confirmed delivery credits ONLY clean verbatim range (worker.py:L4-L7), NOT unrendered L9-L10, NOT redacted token_loader.py
    call_n["n"] = 0
    defer_ok: dict = {}
    rendered2, _t2, _h2 = hook._resolve_pre_invocation_headshot(
        prompt="cek alur pemrosesan pekerjaan dan loader token sekarang",
        ws_cwd=ws,
        rid="sid-ok",
        cdir=cdir,
        prev_board={},
        is_followup_msg=False,
        primary_goal_now="",
        prev_primary="",
        user_step="2",
        explicit_cwd=True,
        is_pytest=True,
        data_dir=ddir,
        defer_commit_out=defer_ok,
    )
    defer_ok["commit"](delivered=True)
    assert tracker.check_edit(f_ok, display_path="src/pkg/worker.py", target_start=4, target_end=7, require_raw_read=True) is None  # Credited!
    assert tracker.check_edit(f_ok, display_path="src/pkg/worker.py", target_start=9, target_end=10, require_raw_read=True) is not None  # Outside verbatim slice -> still blocked!
    assert tracker.check_edit(f_sec, display_path="src/pkg/token_loader.py", target_start=1, target_end=3, require_raw_read=True) is not None  # Had secret redaction -> never credited!

    # 3) Stale disk signature (file modified before delivery) refuses credit fail-closed
    tracker2 = edit_guards.ReadTracker(persist_path=tmp_path / "rt_state2.json")
    monkeypatch.setattr(edit_guards, "default_read_tracker", tracker2)
    call_n["n"] = 0
    defer_stale: dict = {}
    hook._resolve_pre_invocation_headshot(
        prompt="cek alur pemrosesan pekerjaan lagi",
        ws_cwd=ws,
        rid="sid-stale",
        cdir=cdir,
        prev_board={},
        is_followup_msg=False,
        primary_goal_now="",
        prev_primary="",
        user_step="3",
        explicit_cwd=True,
        is_pytest=True,
        data_dir=ddir,
        defer_commit_out=defer_stale,
    )
    # Modify worker.py on disk BEFORE commit fires
    f_ok.write_text(f_ok.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
    defer_stale["commit"](delivered=True)
    assert tracker2.check_edit(f_ok, display_path="src/pkg/worker.py", target_start=4, target_end=7, require_raw_read=True) is not None  # Stale sig -> credit refused!


def test_preread_buffers_mark_eof_reached(tmp_path: Path) -> None:
    """_collect_preread_buffers records total_lines and eof_reached=True at EOF."""
    ws = tmp_path / "ws_eof"
    ws.mkdir()
    doc = ws / "Reviewer Chat.md"
    doc.write_text("line1\nline2\nline3\n", encoding="utf-8")
    recs, _ = headshot._collect_preread_buffers(
        ws,
        [{"path": "Reviewer Chat.md", "mode": "tail", "start_line": 1, "end_line": 3}],
    )
    assert len(recs) == 1
    assert recs[0]["total_lines"] == 3
    assert recs[0]["eof_reached"] is True
    assert recs[0]["complete_contiguous"] is True
    assert recs[0]["had_redaction"] is False
    assert isinstance(recs[0]["read_sig"], str) and recs[0]["read_sig"].startswith("sha256:") and len(recs[0]["read_sig"]) == 71


def test_preread_pack_preserves_more_than_four_verified_targets_and_over_24kb_without_truncation(
    tmp_path: Path,
) -> None:
    """Reviewer Note #1: Focus must prioritize core targets without amputating verified targets/evidence at 4 slices or 24 KB."""
    ws = tmp_path / "ws_unbounded_evidence"
    src_dir = ws / "src" / "mod"
    src_dir.mkdir(parents=True)
    files = []
    for i in range(1, 6):
        p = src_dir / f"part_{i}.py"
        # Each file ~6 KB so 5 files > 30 KB (> 24,000 B old cap)
        body_lines = [f"def run_part_{i}(x: int) -> int:"]
        for k in range(1, 90):
            body_lines.append(f"    v_{k} = x + {i * 1000 + k}  # verified-logic-marker-part-{i}-line-{k}")
        body_lines.append(f"    return v_89  # final-return-part-{i}")
        p.write_text("\n".join(body_lines) + "\n", encoding="utf-8")
        files.append(f"src/mod/part_{i}.py")

    pack = headshot.build_headshot_pack(
        "audit semua 5 modul part_1 sampai part_5 beserta relasinya",
        ws,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "intent": "code_task",
            "targets": [
                {"path": fp, "symbol": f"run_part_{idx}", "mode": "symbol", "reason": f"core part {idx}"}
                for idx, fp in enumerate(files, 1)
            ],
            "reason": "all 5 parts needed",
        },
        preread_caller=lambda _p, **_k: {
            "status": "ready",
            "summary": "All five modules verified from disk.",
            "evidence": [
                {
                    "path": fp,
                    "start_line": 2,
                    "end_line": 2,
                    "kind": "fact_code",
                    "quote": f"v_1 = x + {idx * 1000 + 1}  # verified-logic-marker-part-{idx}-line-1",
                    "relevance": f"entry step in part {idx}",
                }
                for idx, fp in enumerate(files, 1)
            ],
        },
        enable_preread=True,
        tier2_cache_dir=tmp_path / "cache_unbounded",
    )
    assert len(pack.targets) == 5
    assert len(pack.verified_render_slices) == 5
    assert len(pack.rendered.encode("utf-8")) > 24000
    assert pack.truncated is False
    for idx in range(1, 6):
        assert f"final-return-part-{idx}" in pack.rendered


def test_preread_pack_deduplicates_claim_only_and_long_evidence_quotes_covered_by_verbatim(
    tmp_path: Path,
) -> None:
    """Chat/claim-only reports with verbatim disk slices must not duplicate the full report text 3x."""
    ws = tmp_path / "ws_dedup_chat"
    ws.mkdir()
    unique_sentence = "Reviewer observasi unik L4-L6 anti duplikasi tiga kali dalam satu systemMessage."
    chat_file = ws / "Reviewer Chat.md"
    chat_file.write_text(
        "# Chat\n\n## [Independent Reviewer]\n"
        f"{unique_sentence}\n"
        "Catatan tambahan baris 5 yang juga panjang untuk memastikan tidak diulang tiga kali.\n"
        "Kesimpulan akhir baris 6.\n",
        encoding="utf-8",
    )

    pack = headshot.build_headshot_pack(
        "sudah ada tanggapan dari reviewer, baca chat",
        ws,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "intent": "chat_log",
            "user_requested_docs": True,
            "targets": [{"path": "Reviewer Chat.md", "mode": "tail", "start_line": 1, "end_line": 6, "reason": "read chat"}],
            "reason": "read latest reviewer chat",
        },
        preread_caller=lambda _p, **_k: {
            "status": "ready",
            "summary": "Reviewer left notes.",
            "evidence": [
                {
                    "path": "Reviewer Chat.md",
                    "start_line": 3,
                    "end_line": 6,
                    "kind": "claim_chat",
                    "quote": f"## [Independent Reviewer] {unique_sentence} Catatan tambahan baris 5 yang juga panjang untuk memastikan tidak diulang tiga kali. Kesimpulan akhir baris 6.",
                    "relevance": "Unverified report in Reviewer Chat.md",
                }
            ],
        },
        enable_preread=True,
        tier2_cache_dir=tmp_path / "cache_dedup",
    )
    assert pack.rendered.count(unique_sentence) == 1
    assert "shown verbatim below" in pack.rendered
    assert "### Reviewer Chat.md:L1-L6 of 6 [EOF]" in pack.rendered


def test_headshot_event_distinguishes_verbatim_delivery_from_read_tracker_credit(tmp_path: Path) -> None:
    """Reviewer Note #3: Event log separately records verbatim delivery vs actual ReadTracker credit count."""
    rec = headshot.append_headshot_event(
        prompt="cek fungsi x",
        workspace=tmp_path,
        sid="sid-telem-1",
        injected=True,
        pack_bytes=4200,
        targets=[{"path": "src/a.py", "start_line": 1, "end_line": 20}],
        verbatim_slice_count=2,
        verbatim_bytes=2800,
        credited_slices_count=1,
        gate_reason_off="verbatim_delivered",
        data_dir=tmp_path,
    )
    assert rec is not None
    assert rec["verbatim_slice_count"] == 2
    assert rec["verbatim_bytes"] == 2800
    assert rec["credited_slices_count"] == 1
    assert rec["gate_reason_off"] == "verbatim_delivered"


def test_mixed_slice_credit_only_excuses_credited_target_from_compliance_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reviewer Medium-Priority #1: When slice A is credited and slice B is stale (same size/mtime),
    only A is excused; B must remain in the compliance gate's active targets and per-slice event telemetry."""
    import json
    import os
    from frostbyte import edit_guards, hook

    ws = tmp_path / "ws_mixed_credit"
    pkg = ws / "src" / "pkg"
    pkg.mkdir(parents=True)
    f_alpha = pkg / "alpha.py"
    f_beta = pkg / "beta.py"
    f_alpha.write_text("def run_alpha(x: int) -> int:\n    return x + 10\n", encoding="utf-8")
    beta_orig = "def run_beta(x: int) -> int:\n    return x + 20\n"
    f_beta.write_text(beta_orig, encoding="utf-8")
    beta_st = f_beta.stat()

    tracker = edit_guards.ReadTracker(persist_path=tmp_path / "rt_mixed.json")
    monkeypatch.setattr(edit_guards, "default_read_tracker", tracker)
    monkeypatch.setenv("FROSTBYTE_SELF_HOST_BYPASS", "0")
    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_TIER2", "1")
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_PREREAD", "1")
    monkeypatch.setattr(hook, "_self_host_bypass_for_payload", lambda _p: False)

    call_n = {"n": 0}

    def fake_llm(prompt: str, **kwargs):
        call_n["n"] += 1
        if call_n["n"] == 1:
            return (
                {
                    "action": "read",
                    "intent": "code_task",
                    "targets": [
                        {"path": "src/pkg/alpha.py", "symbol": "run_alpha", "mode": "symbol", "reason": "alpha calc"},
                        {"path": "src/pkg/beta.py", "symbol": "run_beta", "mode": "symbol", "reason": "beta calc"},
                    ],
                    "reason": "need both alpha and beta",
                },
                False,
            )
        return (
            {
                "status": "ready",
                "summary": "Verified alpha and beta from disk.",
                "evidence": [
                    {
                        "path": "src/pkg/alpha.py",
                        "start_line": 1,
                        "end_line": 2,
                        "kind": "fact_code",
                        "quote": "return x + 10",
                        "relevance": "Alpha logic",
                    },
                    {
                        "path": "src/pkg/beta.py",
                        "start_line": 1,
                        "end_line": 2,
                        "kind": "fact_code",
                        "quote": "return x + 20",
                        "relevance": "Beta logic",
                    },
                ],
            },
            False,
        )

    monkeypatch.setattr(headshot, "_call_headshot_llm", fake_llm)
    cdir = tmp_path / "collab_mixed"
    ddir = tmp_path / "data_mixed"
    cdir.mkdir()
    ddir.mkdir()

    defer: dict = {}
    rendered, _telem, _phash = hook._resolve_pre_invocation_headshot(
        prompt="cek perhitungan alpha dan beta",
        ws_cwd=ws,
        rid="sid-mixed-credit",
        cdir=cdir,
        prev_board={},
        is_followup_msg=False,
        primary_goal_now="",
        prev_primary="",
        user_step="1",
        explicit_cwd=True,
        is_pytest=True,
        data_dir=ddir,
        defer_commit_out=defer,
    )
    assert "### src/pkg/alpha.py:L1-L2" in rendered
    assert "### src/pkg/beta.py:L1-L2" in rendered
    assert "eligible for Gate #1 (ReadTracker) credit" in rendered

    # Mutate beta.py with IDENTICAL size & RESTORED mtime_ns BEFORE commit fires; leave alpha.py untouched
    beta_mut = "def run_beta(x: int) -> int:\n    return x + 99\n"
    assert len(beta_mut.encode("utf-8")) == len(beta_orig.encode("utf-8"))
    f_beta.write_text(beta_mut, encoding="utf-8")
    os.utime(f_beta, ns=(beta_st.st_atime_ns, beta_st.st_mtime_ns))

    defer["commit"](delivered=True, delivered_text=rendered)

    # ReadTracker: alpha credited, beta rejected
    assert tracker.check_edit(f_alpha, display_path="src/pkg/alpha.py", target_start=1, target_end=2, require_raw_read=True) is None
    assert tracker.check_edit(f_beta, display_path="src/pkg/beta.py", target_start=1, target_end=2, require_raw_read=True) is not None

    # Compliance gate: MUST remain active for beta.py ONLY (alpha.py was actually credited)
    usage_state = json.loads((ddir / headshot._USAGE_STATE_FILENAME).read_text(encoding="utf-8"))
    st_rec = usage_state["sid-mixed-credit"]
    assert st_rec["gate_active"] is True
    assert st_rec["target_paths"] == ["src/pkg/beta.py"]

    # Event telemetry: per-slice credited_slices contains ONLY alpha.py
    ev_lines = (ddir / "headshot_events.jsonl").read_text(encoding="utf-8").strip().splitlines()
    last_ev = json.loads(ev_lines[-1])
    assert last_ev["verbatim_slice_count"] == 2
    assert last_ev["credited_slices_count"] == 1
    assert last_ev["credited_slices"] == [{"path": "src/pkg/alpha.py", "start_line": 1, "end_line": 2}]


def test_delivery_check_rejects_prefix_only_truncation_and_credits_from_final_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reviewer Medium-Priority #2: _response_contains_headshot must require complete block (never block[:80])
    and commit must verify slices against the final delivered payload."""
    from frostbyte import edit_guards, hook

    full_block = (
        "[FrostByte Head-Shot Target Pack | fb_sid=sid-trunc]\n"
        "Workspace root: D:/repo\n\n"
        "Summary of verified disk evidence.\n\n"
        "### src/pkg/core.py:L1-L2 of 2 [EOF]\n"
        "1: def core():\n"
        "2:     return 42\n"
    )
    prefix_only = full_block[:100]
    resp_truncated = {"injectSteps": [{"systemMessage": {"systemMessage": prefix_only}}]}
    resp_complete = {"injectSteps": [{"systemMessage": {"systemMessage": full_block + "\n\n[Live Git Notice]"}}]}

    assert hook._response_contains_headshot(resp_truncated, full_block) is False
    assert hook._response_contains_headshot(resp_complete, full_block) is True
    assert full_block in hook._extract_delivered_headshot_payload(resp_complete, full_block)

    # Also verify commit callback rejects truncated delivered_text fail-closed (no ReadTracker credit)
    ws = tmp_path / "ws_trunc_commit"
    pkg = ws / "src" / "pkg"
    pkg.mkdir(parents=True)
    f_core = pkg / "core.py"
    f_core.write_text("def core() -> int:\n    return 42\n", encoding="utf-8")

    tracker = edit_guards.ReadTracker(persist_path=tmp_path / "rt_trunc.json")
    monkeypatch.setattr(edit_guards, "default_read_tracker", tracker)
    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_TIER2", "1")
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_PREREAD", "1")

    call_n = {"n": 0}

    def fake_llm(prompt: str, **kwargs):
        call_n["n"] += 1
        if call_n["n"] == 1:
            return (
                {
                    "action": "read",
                    "intent": "code_task",
                    "targets": [{"path": "src/pkg/core.py", "symbol": "core", "mode": "symbol", "reason": "core fn"}],
                    "reason": "inspect core",
                },
                False,
            )
        return (
            {
                "status": "ready",
                "summary": "Core verified.",
                "evidence": [
                    {
                        "path": "src/pkg/core.py",
                        "start_line": 1,
                        "end_line": 2,
                        "kind": "fact_code",
                        "quote": "return 42",
                        "relevance": "Core return",
                    }
                ],
            },
            False,
        )

    monkeypatch.setattr(headshot, "_call_headshot_llm", fake_llm)
    cdir = tmp_path / "collab_trunc"
    ddir = tmp_path / "data_trunc"
    cdir.mkdir()
    ddir.mkdir()

    defer: dict = {}
    rendered, _telem, _phash = hook._resolve_pre_invocation_headshot(
        prompt="cek fungsi core",
        ws_cwd=ws,
        rid="sid-trunc-commit",
        cdir=cdir,
        prev_board={},
        is_followup_msg=False,
        primary_goal_now="",
        prev_primary="",
        user_step="1",
        explicit_cwd=True,
        is_pytest=True,
        data_dir=ddir,
        defer_commit_out=defer,
    )
    assert "### src/pkg/core.py:L1-L2" in rendered

    # Deliver only prefix (missing verbatim block) -> MUST fail closed and NOT credit ReadTracker
    defer["commit"](delivered=True, delivered_text=rendered[:100])
    assert tracker.check_edit(f_core, display_path="src/pkg/core.py", target_start=1, target_end=2, require_raw_read=True) is not None






