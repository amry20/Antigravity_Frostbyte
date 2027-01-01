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
    # Unambiguous read call must be intact valid JSON (never mid-JSON truncated)
    assert "Unambiguous read call: fb_read_slices(requests=" in pack.rendered
    req_part = pack.rendered.split("Unambiguous read call: fb_read_slices(requests=", 1)[1].split(").", 1)[0]
    parsed_reqs = json.loads(req_part)
    assert isinstance(parsed_reqs, list) and len(parsed_reqs) >= 2
    paths_in_reqs = {r["path"].replace("\\", "/") for r in parsed_reqs}
    assert any(p.endswith("src/pkg/entry.py") for p in paths_in_reqs)
    assert any(p.endswith("src/pkg/store.py") for p in paths_in_reqs)


