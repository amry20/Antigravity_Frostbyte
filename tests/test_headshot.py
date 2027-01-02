"""Unit & integration tests for Head-Shot Target Pack v2 (hook + MITM parity + Graphify advisory)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import time
from unittest import mock

import pytest

from frostbyte import cbm_bridge, collab_blackboard, headshot, hook, prompt_improve, smart_router
from frostbyte.config import Config
from frostbyte.mitm_pipeline import MitmPipeline


def _create_fake_cbm_db(
    db_dir: Path,
    root: Path,
    *,
    project: str = "demo-proj",
    nodes: list[tuple[int, str, str, str, str, int, int]] = (),
    edges: list[tuple[int, int, str]] = (),
) -> Path:
    db_dir.mkdir(parents=True, exist_ok=True)
    db_path = db_dir / f"{project}.db"
    con = sqlite3.connect(str(db_path))
    try:
        con.executescript(
            """
            CREATE TABLE projects (name TEXT, root_path TEXT);
            CREATE TABLE nodes (
                id INTEGER PRIMARY KEY,
                project TEXT,
                name TEXT,
                qualified_name TEXT,
                label TEXT,
                file_path TEXT,
                start_line INTEGER,
                end_line INTEGER
            );
            CREATE TABLE edges (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project TEXT,
                source_id INTEGER,
                target_id INTEGER,
                type TEXT
            );
            """
        )
        con.execute("INSERT INTO projects (name, root_path) VALUES (?, ?)", (project, str(root.resolve())))
        for nid, name, qn, label, fp, sl, el in nodes:
            con.execute(
                "INSERT INTO nodes (id, project, name, qualified_name, label, file_path, start_line, end_line) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (nid, project, name, qn, label, fp, sl, el),
            )
        for src_id, dst_id, etype in edges:
            con.execute(
                "INSERT INTO edges (project, source_id, target_id, type) VALUES (?, ?, ?, ?)",
                (project, src_id, dst_id, etype),
            )
        con.commit()
    finally:
        con.close()
    cbm_bridge.invalidate_cbm_db_cache()
    return db_path


def _make_sample_repo(base: Path) -> Path:
    repo = base / "space repo"
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\nversion = '0.1.0'\n", encoding="utf-8")
    (repo / "src" / "app").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)

    (repo / "src" / "app" / "calc.py").write_text(
        "\n".join(
            [
                "def helper_norm(x: int) -> int:",
                "    return max(0, x)",
                "",
                "def compute_total(items: list[int]) -> int:",
                "    total = 0",
                "    for val in items:",
                "        total += helper_norm(val)",
                "    return total",
                "",
                "def format_receipt(total: int) -> str:",
                "    return f'TOTAL={total}'",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (repo / "src" / "app" / "billing.py").write_text(
        "\n".join(
            [
                "from .calc import compute_total",
                "",
                "def charge_invoice(items: list[int]) -> int:",
                "    return compute_total(items)",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (repo / "tests" / "test_calc.py").write_text(
        "\n".join(
            [
                "from src.app.calc import compute_total",
                "",
                "def test_compute_total_basic():",
                "    assert compute_total([1, 2, 3]) == 6",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (repo / ".env").write_text("OPENAI_API_KEY=sk-secret-1234567890abcdef1234567890\n", encoding="utf-8")
    (repo / "MEMORY.md").write_text(
        "# Memory\n- Invariant: `compute_total` must never return negative totals for billing invoices.\n",
        encoding="utf-8",
    )
    return repo


def test_explicit_line_anchors_include_tests_and_windows_spaces(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_sample_repo(tmp_path)
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(tmp_path / "empty_cbm"))
    cbm_bridge.invalidate_cbm_db_cache()

    # Long prompt (>1500 chars) with anchors placed well past char 1400
    padding = "Catatan konteks panjang untuk audit menyeluruh. " * 36
    prompt = (
        f"{padding}\n"
        "Periksa bug di calc.py:4-8 dan test eksplisit tests/test_calc.py:3."
    )
    assert len(prompt) > 1500

    pack = headshot.build_headshot_pack(prompt, repo, auto_index_cbm=False)
    assert pack.has_content
    assert pack.source == "ast"
    paths = [t["path"] for t in pack.targets]
    assert "src/app/calc.py" in paths
    assert "tests/test_calc.py" in paths
    assert any(t["path"] == "src/app/calc.py" and t["start_line"] == 4 and t["end_line"] == 8 for t in pack.targets)
    assert pack.verify_cmd == "python -m pytest -q tests/test_calc.py"
    assert pack.read_next_requests
    assert "fb_read_slices(requests=" in pack.rendered
    assert "BELUM mengkredit Gate #1" in pack.rendered
    assert "ready to edit" not in pack.rendered.lower()
    # Excerpts are OFF by default
    assert "EXCERPTS" not in pack.rendered


def test_cbm_include_tests_disk_verification_and_line_shift(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_sample_repo(tmp_path)
    db_dir = tmp_path / "cbm_db"
    _create_fake_cbm_db(
        db_dir,
        repo,
        nodes=[
            # Intentionally shifted line numbers (says L50-L55, real is L4-L8) -> must re-verify on disk!
            (1, "compute_total", "demo-proj.src.app.calc.compute_total", "Function", "src/app/calc.py", 50, 55),
            # Deleted/phantom symbol not on disk -> must be rejected!
            (2, "ghost_symbol", "demo-proj.src.app.calc.ghost_symbol", "Function", "src/app/calc.py", 1, 3),
            # Explicit test file node -> included when include_tests=True!
            (3, "test_compute_total_basic", "demo-proj.tests.test_calc.test_compute_total_basic", "Function", "tests/test_calc.py", 3, 4),
            # Neighbor caller for Graphify DNA 1-hop advisory
            (4, "charge_invoice", "demo-proj.src.app.billing.charge_invoice", "Function", "src/app/billing.py", 3, 4),
        ],
        edges=[
            (4, 1, "CALLS"),
            (3, 1, "TESTS"),
        ],
    )
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(db_dir))
    cbm_bridge.invalidate_cbm_db_cache()

    pack = headshot.build_headshot_pack(
        "Audit `compute_total`, `ghost_symbol`, dan tests/test_calc.py",
        repo,
        auto_index_cbm=False,
    )
    assert pack.has_content
    qnames = {(t["path"], t["qualname"]): (t["start_line"], t["end_line"]) for t in pack.targets}
    assert ("src/app/calc.py", "compute_total") in qnames
    # Line shift corrected from disk AST (4..8), not stale 50..55
    assert qnames[("src/app/calc.py", "compute_total")] == (4, 8)
    assert ("src/app/calc.py", "ghost_symbol") not in qnames
    assert any(t["path"] == "tests/test_calc.py" for t in pack.targets)
    # Graphify 1-hop advisory populated but neighbor NOT promoted into READ_NEXT
    assert pack.graph_expanded is True
    assert "charge_invoice" in pack.graph_advisory["rendered"]
    assert all(req["path"] != "src/app/billing.py" for req in pack.read_next_requests)


def test_inferred_candidates_strictly_separated_from_extracted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Step-2 LLM router verifies symbol targets on disk and never falls back to BM25 when disabled."""
    repo = _make_sample_repo(tmp_path)
    db_dir = tmp_path / "cbm_db"
    _create_fake_cbm_db(
        db_dir,
        repo,
        nodes=[
            (1, "charge_invoice", "demo-proj.src.app.billing.charge_invoice", "Function", "src/app/billing.py", 3, 4),
            (2, "compute_total", "demo-proj.src.app.calc.compute_total", "Function", "src/app/calc.py", 4, 8),
        ],
        edges=[(1, 2, "CALLS")],
    )
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(db_dir))
    cbm_bridge.invalidate_cbm_db_cache()

    # With LLM disabled under pytest (no caller) -> 0 targets, NO BM25 heuristic fallback
    pack_off = headshot.build_headshot_pack(
        "kenapa perhitungan billing invoice terasa aneh?",
        repo,
        auto_index_cbm=False,
    )
    assert pack_off.targets == []
    assert pack_off.candidates == []
    assert pack_off.rendered == ""

    # With Step-2 LLM router returning verified symbol -> TARGETS [VERIFIED] + READ_NEXT
    pack = headshot.build_headshot_pack(
        "kenapa perhitungan billing invoice terasa aneh?",
        repo,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_kw: {
            "action": "read",
            "targets": [{"path": "src/app/billing.py", "symbol": "charge_invoice", "mode": "symbol"}],
            "reason": "billing invoice calculation",
        },
        tier2_cache_dir=tmp_path / "cache_sep",
    )
    assert len(pack.targets) == 1
    assert pack.targets[0]["path"] == "src/app/billing.py"
    assert pack.targets[0]["qualname"] == "charge_invoice"
    assert pack.targets[0]["confidence"] == "LLM_VERIFIED"
    assert pack.read_next_requests == [{"path": "src/app/billing.py", "symbol": "charge_invoice"}]
    assert "eksistensi terverifikasi" in pack.rendered
    assert "fb_read_slices(requests=" in pack.rendered


def test_inferred_uses_full_prompt_not_first_16_and_ignores_git_meta_noise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Long blind design prompt passes full scrubbed prompt & manifest to Step-2 LLM router without commit noise."""
    repo = _make_sample_repo(tmp_path)
    fb = repo / "src" / "frostbyte"
    fb.mkdir(parents=True, exist_ok=True)
    (fb / "hook.py").write_text(
        "def process_hook_payload():\n    return 1\n\ndef handle_pre_invocation():\n    return 2\n",
        encoding="utf-8",
    )
    (fb / "cie_wake.py").write_text("def scan_and_wake():\n    return 1\n", encoding="utf-8")
    (fb / "supervisor.py").write_text("def run_supervisor():\n    return 1\n", encoding="utf-8")
    (fb / "cost_governor.py").write_text(
        "class CostGovernor:\n    def commit(self):\n        return 1\n", encoding="utf-8"
    )
    db_dir = tmp_path / "cbm_db"
    _create_fake_cbm_db(
        db_dir,
        repo,
        nodes=[
            (1, "process_hook_payload", "demo-proj.src.frostbyte.hook.process_hook_payload", "Function", "src/frostbyte/hook.py", 1, 2),
            (2, "handle_pre_invocation", "demo-proj.src.frostbyte.hook.handle_pre_invocation", "Function", "src/frostbyte/hook.py", 4, 5),
            (3, "scan_and_wake", "demo-proj.src.frostbyte.cie_wake.scan_and_wake", "Function", "src/frostbyte/cie_wake.py", 1, 2),
            (4, "run_supervisor", "demo-proj.src.frostbyte.supervisor.run_supervisor", "Function", "src/frostbyte/supervisor.py", 1, 2),
            (5, "commit", "demo-proj.src.frostbyte.cost_governor.CostGovernor.commit", "Method", "src/frostbyte/cost_governor.py", 2, 3),
        ],
        edges=[(4, 3, "CALLS"), (1, 3, "CALLS")],
    )
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(db_dir))
    cbm_bridge.invalidate_cbm_db_cache()

    prompt = (
        "[PROMPT UJI — READ ONLY, JANGAN UBAH FILE/REPO] "
        "Konteks: repo ini baseline commit 08c4322, working tree bersih, saya sedang merancang fitur "
        "Reviewer Chat Bus + Pre-Task Ide Exchange. Main ditahan sebentar sampai Kernet memberi ide, "
        "batas waktu <120 detik; Kernet dipilih dari Web UI dan bisa BYOM; gunakan hook pre-invocation, "
        "supervisor dan auto-wake background worker. Jangan membuat commit atau mengubah file. "
        + "Catatan konteks tambahan untuk memastikan prompt panjang tidak terpotong. " * 12
    )
    assert len(prompt) > 1000
    seen_inputs: list[str] = []

    def _caller(llm_prompt: str, **_kw: object) -> dict[str, object]:
        seen_inputs.append(llm_prompt)
        return {
            "action": "read",
            "targets": [
                {"path": "src/frostbyte/hook.py", "symbol": "handle_pre_invocation", "mode": "symbol"},
                {"path": "src/frostbyte/cie_wake.py", "symbol": "scan_and_wake", "mode": "symbol"},
            ],
            "reason": "Pre-invocation hook and auto-wake worker",
        }

    pack = headshot.build_headshot_pack(
        prompt,
        repo,
        auto_index_cbm=False,
        tier2_caller=_caller,
        tier2_cache_dir=tmp_path / "cache_blind",
    )
    assert len(seen_inputs) == 1
    assert "auto-wake background worker" in seen_inputs[0]
    assert pack.source == "cbm"
    assert len(pack.targets) == 2
    t_paths = {t["path"] for t in pack.targets}
    assert "src/frostbyte/hook.py" in t_paths
    assert "src/frostbyte/cie_wake.py" in t_paths
    assert "src/frostbyte/cost_governor.py" not in t_paths
    assert all("commit" not in str(t.get("qualname") or "").lower() for t in pack.targets)
    assert "fb_read_slices(requests=" in pack.rendered

def test_sensitive_and_traversal_blocked_and_optin_excerpts_scrubbed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_sample_repo(tmp_path)
    outside = tmp_path / "outside.py"
    outside.write_text("def secret_fn():\n    return 1\n", encoding="utf-8")
    # Put a fake secret inside calc.py to verify opt-in excerpt scrubbing
    (repo / "src" / "app" / "calc.py").write_text(
        "TOKEN = 'sk-proj-abcdefghijklmnopqrstuvwxyz1234567890'\ndef compute_total(x):\n    return x\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(tmp_path / "none"))
    cbm_bridge.invalidate_cbm_db_cache()

    pack_sens = headshot.build_headshot_pack(
        "cek .env:1 dan ../outside.py:1",
        repo,
        auto_index_cbm=False,
    )
    assert pack_sens.targets == []

    pack_exc = headshot.build_headshot_pack(
        "cek calc.py:1-3",
        repo,
        excerpts_enabled=True,
        auto_index_cbm=False,
    )
    assert pack_exc.has_content
    assert "EXCERPTS (opt-in, scrubbed):" in pack_exc.rendered
    assert "sk-proj-abcdefghijklmnopqrstuvwxyz" not in pack_exc.rendered


def test_per_section_budget_keeps_read_next_and_gate_disclaimer_intact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_sample_repo(tmp_path)
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(tmp_path / "none"))
    cbm_bridge.invalidate_cbm_db_cache()

    pack = headshot.build_headshot_pack(
        "cek calc.py:4-8 dan tests/test_calc.py:3",
        repo,
        max_bytes=680,
        excerpts_enabled=True,
        auto_index_cbm=False,
    )
    assert len(pack.rendered.encode("utf-8")) <= 680
    assert "fb_read_slices(requests=" in pack.rendered
    assert "Suggested verification, not executed: python -m pytest -q tests/test_calc.py" in pack.rendered
    assert "BELUM mengkredit Gate #1" in pack.rendered
    # Optional excerpts dropped first to preserve locked sections
    assert "EXCERPTS" not in pack.rendered


def test_pre_invocation_route_matrix_followup_reuse_and_fail_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_sample_repo(tmp_path)
    cdir = tmp_path / "collab"
    mdir = tmp_path / "mitm"
    mdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FROSTBYTE_COLLAB_DIR", str(cdir))
    monkeypatch.setenv("FROSTBYTE_MITM_DIR", str(mdir))
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(tmp_path / "no_cbm"))
    monkeypatch.setenv("FROSTBYTE_AUTO_ROUTE", "smart")
    cbm_bridge.invalidate_cbm_db_cache()
    cfg = Config(data_dir=tmp_path / "data")

    def _msg(out: dict) -> str:
        steps = out.get("injectSteps") or []
        return steps[0]["systemMessage"]["systemMessage"] if steps else ""

    # 1. hybrid_pack with bg_verifier_enabled=False MUST still inject Head-Shot pack
    monkeypatch.setenv("FROSTBYTE_BG_VERIFIER", "0")
    dec_hybrid = {
        "route": "hybrid_pack",
        "reason": "audit",
        "router_source": "heuristic",
        "router_ms": 1,
        "target_hints": ["src/app/calc.py"],
    }
    with mock.patch.object(smart_router, "classify_prompt_hybrid", return_value=dec_hybrid):
        out_hp = hook.handle_pre_invocation(
            {
                "conversationId": "sid-hp-nobg",
                "workspacePath": str(repo),
                "prompt": "Audit bug di calc.py:4-8",
            },
            config=cfg,
        )
    assert "[FrostByte Head-Shot Target Pack" in _msg(out_hp)

    # 2. auto / decide route injects Head-Shot pack alongside decide policy
    dec_auto = {
        "route": "auto",
        "reason": "ambiguous",
        "router_source": "heuristic",
        "router_ms": 1,
    }
    with mock.patch.object(smart_router, "classify_prompt_hybrid", return_value=dec_auto):
        out_auto = hook.handle_pre_invocation(
            {
                "conversationId": "sid-auto",
                "workspacePath": str(repo),
                "prompt": "Tolong lihat calc.py:4-8",
            },
            config=cfg,
        )
    m_auto = _msg(out_auto)
    assert "[FrostByte Routing | mode=decide" in m_auto
    assert "[FrostByte Head-Shot Target Pack" in m_auto

    # 3. FROSTBYTE_AUTO_ROUTE=0 still injects Head-Shot when FROSTBYTE_HEADSHOT is ON
    with mock.patch.dict(os.environ, {"FROSTBYTE_AUTO_ROUTE": "0", "FROSTBYTE_HEADSHOT": "1"}):
        out_off = hook.handle_pre_invocation(
            {
                "conversationId": "sid-route-off",
                "workspacePath": str(repo),
                "prompt": "Periksa calc.py:4-8",
            },
            config=cfg,
        )
    assert "[FrostByte Head-Shot Target Pack" in _msg(out_off)

    # 4. parent_cid subagent & helper_direct skip Head-Shot
    out_sub = hook.handle_pre_invocation(
        {
            "conversationId": "sid-sub",
            "parentConversationId": "sid-parent",
            "workspacePath": str(repo),
            "prompt": "Periksa calc.py:4-8",
        },
        config=cfg,
    )
    assert out_sub == {}

    dec_hd = {
        "route": "helper_direct",
        "reason": "standalone",
        "router_source": "helper",
        "router_ms": 2,
        "helper_note": "Jawaban langsung",
    }
    with mock.patch.object(smart_router, "classify_prompt_hybrid", return_value=dec_hd):
        out_hd = hook.handle_pre_invocation(
            {
                "conversationId": "sid-hd",
                "workspacePath": str(repo),
                "prompt": "Periksa calc.py:4-8",
            },
            config=cfg,
        )
    assert "[FrostByte Helper Direct" in _msg(out_hd)
    assert "[FrostByte Head-Shot Target Pack" not in _msg(out_hd)

    # 5. Fail-open: builder crash preserves original hook response (NOT {})
    with (
        mock.patch.object(smart_router, "classify_prompt_hybrid", return_value=dec_auto),
        mock.patch.object(headshot, "build_headshot_pack", side_effect=RuntimeError("boom")),
    ):
        out_fail = hook.handle_pre_invocation(
            {
                "conversationId": "sid-failopen",
                "workspacePath": str(repo),
                "prompt": "Tolong lihat calc.py:4-8",
            },
            config=cfg,
        )
    assert "[FrostByte Routing | mode=decide" in _msg(out_fail)

    # 6. Follow-up reuse past 280-char goal truncation + disk line-shift re-resolve!
    dec_tools = {
        "route": "tools",
        "reason": "explicit_edit",
        "router_source": "heuristic",
        "router_ms": 1,
        "requires_post_review": False,
        "plan_prespin": False,
    }
    long_prefix = "Audit poin 1 dan poin 2 secara menyeluruh untuk modul kalkulasi. " * 6
    assert len(long_prefix) > 300
    turn1_prompt = f"{long_prefix}\nTarget ada di calc.py:4-8 (`compute_total`) dan tests/test_calc.py:3."
    with mock.patch.object(smart_router, "classify_prompt_hybrid", return_value=dec_tools):
        out_t1 = hook.handle_pre_invocation(
            {
                "conversationId": "sid-followup",
                "workspacePath": str(repo),
                "prompt": turn1_prompt,
                "userStepId": "step-1",
            },
            config=cfg,
        )
        assert "src/app/calc.py" in _msg(out_t1)

        # Follow-up Turn 2 (short, no anchors) MUST NOT carry over stale last_headshot_pack when LLM is off
        out_t2 = hook.handle_pre_invocation(
            {
                "conversationId": "sid-followup",
                "workspacePath": str(repo),
                "prompt": "1 dan 2, kerjakan secara sempurna",
                "userStepId": "step-2",
            },
            config=cfg,
        )
        assert headshot.HEADSHOT_MARKER not in _msg(out_t2)

        # Turn 3 with explicit anchor re-resolves shifted line numbers fresh from disk
        orig = (repo / "src" / "app" / "calc.py").read_text(encoding="utf-8")
        (repo / "src" / "app" / "calc.py").write_text("# shift1\n# shift2\n# shift3\n" + orig, encoding="utf-8")
        out_t3 = hook.handle_pre_invocation(
            {
                "conversationId": "sid-followup",
                "workspacePath": str(repo),
                "prompt": "lanjutkan fix compute_total di src/app/calc.py",
                "userStepId": "step-3",
            },
            config=cfg,
        )
        assert "src/app/calc.py" in _msg(out_t3)

    # Verify additive headshot telemetry fields logged in auto_route.jsonl
    log_path = cdir / "auto_route.jsonl"
    records = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    fup_recs = [r for r in records if r.get("conversation_id") == "sid-followup"]
    assert len(fup_recs) >= 2
    for key in (
        "headshot_hash",
        "headshot_targets",
        "headshot_candidates",
        "headshot_tests",
        "headshot_bytes",
        "headshot_ms",
        "headshot_source",
        "headshot_reused",
        "headshot_graph_expanded",
        "headshot_skipped_reason",
    ):
        assert key in fup_recs[-1]

def test_mitm_dedupe_trusted_and_anti_spoof_and_prompt_improve_line_fast_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_sample_repo(tmp_path)
    import subprocess
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(tmp_path / "no_cbm"))
    monkeypatch.setenv("FROSTBYTE_PROMPT_IMPROVE", "auto")
    cbm_bridge.invalidate_cbm_db_cache()

    # 1. prompt_improve fast-path skips helper on explicit file:line-line WITHOUT symbol name
    helper_calls: list[str] = []

    def _fake_helper(p: str) -> dict:
        helper_calls.append(p)
        return {"text": "{}"}

    res_pi = prompt_improve.improve_prompt(
        "perbaiki bug di calc.py:4-8",
        cwd=repo,
        slot_filler=_fake_helper,
        use_helper=True,
        compact=True,
        fast_path_skip_helper=True,
    )
    assert helper_calls == []
    assert res_pi.status == "improved"

    # 2. Trusted dedupe helper still records and matches prompt/repo accurately
    headshot.record_headshot_dedupe(repo, "perbaiki calc.py:4-8", "abc1234567890def")
    assert headshot.has_recent_headshot_dedupe(repo, "perbaiki calc.py:4-8") is True

    # 3. MITM Auto Prompt Polish runs ORTHOGONALLY alongside Head-Shot (never invokes legacy improve_prompt/Scout)
    pipe = MitmPipeline(mitm_dir=tmp_path / "mitm")
    pipe._prompt_improve_mode_override = "auto"

    def _fake_polish(*args, **kwargs):
        return {
            "text": json.dumps({
                "needs_polish": True,
                "polished": "Perbaiki bug pada calc.py:4-8",
                "typo_fixes": ["perbaki -> perbaiki"],
            }),
            "prompt_tokens": 90,
            "output_tokens": 25,
            "latency_ms": 40,
        }

    contents_with_hs = [
        {"role": "user", "parts": [{"text": "<USER_REQUEST>\nperbaki bug di calc.py:4-8\n</USER_REQUEST>"}]},
        {
            "role": "user",
            "parts": [
                {
                    "text": (
                        "<SYSTEM_MESSAGE>\n"
                        "[FrostByte Head-Shot Target Pack | source=ast | targets=1]\n"
                        "</SYSTEM_MESSAGE>"
                    )
                }
            ],
        },
    ]
    with (
        mock.patch("frostbyte.prompt_improve.improve_prompt") as m_imp,
        mock.patch("frostbyte.prompt_improve.call_prompt_polish_helper", side_effect=_fake_polish) as m_pol,
    ):
        changed = pipe._apply_prompt_improve_supplement(
            contents_with_hs,
            method="POST",
            host="example.test",
            path="/v1:streamGenerateContent",
            pretty_url="https://example.test/v1:streamGenerateContent",
            headers={},
            body={},
            wrapper={},
            session_key=("s_hs_ortho",),
            fb_sid="s_hs_ortho",
            workspace_cwd=str(repo),
        )
        assert changed is True
        m_imp.assert_not_called()
        assert m_pol.call_count == 1
        assert len(contents_with_hs[0]["parts"]) == 2
        assert prompt_improve.PROMPT_POLISH_HEADER in contents_with_hs[0]["parts"][1]["text"]
        assert len(contents_with_hs[1]["parts"]) == 1


def test_baseline_replay_on_live_repo() -> None:
    """Replay a >4 KB 02:15-style baseline prompt against this repo and assert precision + speed."""
    repo_root = Path(__file__).resolve().parent.parent
    padding = (
        "Catatan analisis panjang terkait throughput, latensi, dan pricing catatan di ledger.py "
        "hanya sebagai referensi biaya token historis tanpa perubahan implementasi. "
    ) * 32
    assert len(padding) > 4200
    replay_prompt = (
        "Audit 5 masalah sekaligus:\n"
        "1. Cek dashboard.py:1255-1282 soal route handling.\n"
        "2. Cek edit_guards.py:162-184 untuk ReadTracker.\n"
        f"\n{padding}\n"
        "3. Cek composite_tools.py:167-178 dan composite_tools.py:832-837 untuk cap_utf8_bytes.\n"
        "4. Cek test di tests/test_ai_feedback_fixes.py:235."
    )
    assert len(replay_prompt) > 4400
    pack = headshot.build_headshot_pack(replay_prompt, repo_root, auto_index_cbm=False)
    assert pack.has_content
    assert len(pack.rendered.encode("utf-8")) <= 3200
    assert pack.latency_ms <= 1500
    target_paths = {t["path"] for t in pack.targets}
    assert "src/frostbyte/dashboard.py" in target_paths
    assert "src/frostbyte/edit_guards.py" in target_paths
    assert "src/frostbyte/composite_tools.py" in target_paths
    assert "tests/test_ai_feedback_fixes.py" in target_paths
    # Both tail line-range anchors past 4 KB must be present and never starved
    comp_ranges = [
        (t["start_line"], t["end_line"])
        for t in pack.targets
        if t["path"] == "src/frostbyte/composite_tools.py"
    ]
    assert (167, 178) in comp_ranges
    assert (832, 837) in comp_ranges
    # Low-value noise symbols must NOT enter targets or READ_NEXT
    bad_quals = ("__init__", "log_message", "_utc_now_iso", ".valid")
    for t in pack.targets:
        q = str(t.get("qualname") or "")
        assert not any(b in q for b in bad_quals), f"noise target leaked: {t}"
    rn_paths = {str(r.get("path") or "") for r in pack.read_next_requests}
    assert "src/frostbyte/ledger.py" not in rn_paths
    assert pack.tests
    assert pack.verify_cmd.startswith("python -m pytest -q ")
    assert "fb_read_slices(requests=" in pack.rendered
    assert "BELUM mengkredit Gate #1" in pack.rendered


def test_conversational_prompt_skips_inferred_injection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    conv_prompt = "sudah saya restart. Tetap pakai Reviewer Chat.md untuk diskusi dengan deepseek. Next apa ?"
    pack = headshot.build_headshot_pack(
        conv_prompt,
        repo_root,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_kw: {"action": "skip", "targets": [], "reason": "conversational_or_low_signal"},
        tier2_cache_dir=tmp_path / "cache_conv",
    )
    assert pack.targets == []
    assert pack.candidates == []
    assert pack.rendered == ""
    assert pack.skipped_reason == "conversational_or_low_signal"
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    cfg = Config.from_env()
    dec_tools = {
        "route": "tools",
        "reason": "explicit_edit",
        "router_source": "heuristic",
        "router_ms": 1,
        "requires_post_review": False,
        "plan_prespin": False,
    }
    with mock.patch.object(smart_router, "classify_prompt_hybrid", return_value=dec_tools):
        out = hook.handle_pre_invocation(
            {
                "conversationId": "sid-conv-skip",
                "workspacePath": str(repo_root),
                "prompt": conv_prompt,
            },
            config=cfg,
        )
    steps = out.get("injectSteps") or []
    joined = "\n".join(str((s.get("systemMessage") or {}).get("systemMessage") or "") for s in steps)
    assert "[FrostByte Head-Shot Target Pack" not in joined


def test_transcript_full_jsonl_fallback_recovers_tail_anchors_past_4kb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    logs_dir = tmp_path / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)

    filler = ("Ringkasan konteks panjang untuk audit komponen inti FrostByte. ") * 80
    assert len(filler) > 4200
    full_prompt = (
        f"Audit tail anchors:\n{filler}\n"
        "Target akhir: composite_tools.py:167-178 dan composite_tools.py:832-837."
    )
    full_content = f"<USER_REQUEST>\n{full_prompt}\n</USER_REQUEST>"
    trunc_content = full_content[:4096]
    assert "composite_tools.py:167-178" not in trunc_content

    compact_rec = {
        "step_index": 7,
        "source": "USER_EXPLICIT",
        "created_at": "2026-12-30T13:00:00Z",
        "content": trunc_content,
        "truncated_fields": ["content"],
    }
    full_rec = {
        "step_index": 7,
        "source": "USER_EXPLICIT",
        "created_at": "2026-12-30T13:00:00Z",
        "content": full_content,
    }
    compact_path = logs_dir / "transcript.jsonl"
    full_path = logs_dir / "transcript_full.jsonl"
    compact_path.write_text(json.dumps(compact_rec) + "\n", encoding="utf-8")
    full_path.write_text(json.dumps(full_rec) + "\n", encoding="utf-8")

    step_val, extracted, latest_src, has_post = hook._extract_transcript_turn_info(str(compact_path))
    assert step_val == "7"
    assert latest_src == "USER_EXPLICIT"
    assert has_post is False
    assert "composite_tools.py:167-178" in extracted
    assert "composite_tools.py:832-837" in extracted
    assert extracted == full_prompt

    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    cfg = Config.from_env()
    dec_tools = {
        "route": "tools",
        "reason": "explicit_edit",
        "router_source": "heuristic",
        "router_ms": 1,
        "requires_post_review": False,
        "plan_prespin": False,
    }
    with mock.patch.object(smart_router, "classify_prompt_hybrid", return_value=dec_tools):
        out = hook.handle_pre_invocation(
            {
                "conversationId": "sid-full-tr",
                "workspacePath": str(repo_root),
                "transcriptPath": str(compact_path),
            },
            config=cfg,
        )
    steps = out.get("injectSteps") or []
    msg = "\n".join(str((s.get("systemMessage") or {}).get("systemMessage") or "") for s in steps)
    assert "composite_tools.py" in msg
    assert "L167-L178" in msg
    assert "L832-L837" in msg
    # Dedupe record must hash the SAME full prompt (not the 4 KB truncated snippet)
    assert headshot.has_recent_headshot_dedupe(repo_root, full_prompt) is True


def test_render_pack_overflow_preserves_locked_sections_and_valid_json() -> None:
    long_targets = [
        {
            "path": f"src/very_deep_package_namespace_{i}/sub_module_alpha_beta_gamma/component_impl_{i}.py",
            "qualname": f"VeryLongComponentOrchestratorClass_{i}.execute_deterministic_pipeline_step_{i}",
            "start_line": 10 + i * 20,
            "end_line": 25 + i * 20,
            "confidence": "EXTRACTED",
            "explicit_line_range": True,
        }
        for i in range(10)
    ]
    read_next = [
        {"path": t["path"], "start_line": t["start_line"], "end_line": t["end_line"]}
        for t in long_targets[:6]
    ]
    tests = [
        {"path": f"tests/test_very_deep_component_impl_{i}.py", "qualname": "", "start_line": 0, "end_line": 0}
        for i in range(3)
    ]
    verify_cmd = "python -m pytest -q tests/test_very_deep_component_impl_0.py"
    rendered, truncated = headshot._render_pack(
        sid="sid-overflow",
        source="mixed",
        targets=long_targets,
        candidates=[],
        tests=tests,
        verify_cmd=verify_cmd,
        read_next_requests=read_next,
        graph_advisory={"rendered": "FLOW: a -> b | NEIGHBORS: c, d"},
        invariants=["Invariant A " * 12],
        excerpts=["--- excerpt ---\n" + ("x" * 400)],
        max_bytes=1200,
    )
    assert truncated is True
    assert len(rendered.encode("utf-8")) <= 1200
    assert rendered.rstrip().endswith(
        "Pack ini BELUM mengkredit Gate #1 (ReadTracker) — panggil `fb_read_slices` di atas sebelum edit."
    )
    assert f"Suggested verification, not executed: {verify_cmd}" in rendered
    for ln in rendered.splitlines():
        if "fb_read_slices(requests=" in ln:
            prefix = "fb_read_slices(requests="
            idx = ln.find(prefix)
            assert idx > 0 and ln.endswith(")")
            payload = ln[idx + len(prefix) : -1]
            parsed = json.loads(payload)
            assert isinstance(parsed, list) and len(parsed) >= 1


def test_graph_advisory_truncates_on_token_boundary() -> None:
    sample = (
        "FLOW: dashboard.py -[imports]-> server_inspector.py | "
        "NEIGHBORS: server_inspector.py, composite_tools.py, edit_guards.py, ledger.py"
    )
    cut = cbm_bridge._truncate_advisory_boundary(sample, 78)
    assert len(cut) <= 78
    assert cut.endswith("…")
    # Must NOT chop mid-token like "server_inspecto…"
    assert "server_inspecto…" not in cut
    assert "composite_tool…" not in cut
    assert cut.endswith("server_inspector.py…") or cut.endswith("NEIGHBORS…") or cut.endswith("dashboard.py…") or "…" in cut
    stem_before_ellipsis = cut[:-1].rsplit(" ", 1)[-1].rstrip(",;|:")
    assert stem_before_ellipsis in {
        "dashboard.py",
        "server_inspector.py",
        "composite_tools.py",
        "edit_guards.py",
        "ledger.py",
        "NEIGHBORS",
        "FLOW",
    }


def _init_git_repo_for_headshot(repo: Path) -> None:
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)


def test_session_active_goal_and_diff_next_apa_returns_code_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reviewer 3 Test #1: active Head-Shot goal + diff in headshot.py/cbm_bridge.py + 'Next apa?' -> targets, NOT 0."""
    from frostbyte import collab_blackboard, hook, smart_router
    from frostbyte.config import Config

    repo = tmp_path / "repo_active"
    (repo / "src" / "frostbyte").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    hs_file = repo / "src" / "frostbyte" / "headshot.py"
    cbm_file = repo / "src" / "frostbyte" / "cbm_bridge.py"
    hs_file.write_text(
        "def build_headshot_pack(prompt: str):\n    return {'targets': []}\n",
        encoding="utf-8",
    )
    cbm_file.write_text(
        "def query_cbm_inferred_candidates(cwd, terms):\n    return []\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_headshot.py").write_text(
        "def test_ok():\n    assert True\n",
        encoding="utf-8",
    )
    _init_git_repo_for_headshot(repo)

    # Create real git diff inside build_headshot_pack and query_cbm_inferred_candidates
    hs_file.write_text(
        "def build_headshot_pack(prompt: str):\n    # session-aware edit\n    return {'targets': ['ok']}\n",
        encoding="utf-8",
    )
    cbm_file.write_text(
        "def query_cbm_inferred_candidates(cwd, terms):\n    # token-boundary guard\n    return list(terms)\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FROSTBYTE_COLLAB_DIR", str(tmp_path / "collab"))
    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(tmp_path / "no_cbm"))
    cdir = tmp_path / "collab"
    collab_blackboard.update_blackboard(
        "sid-active-next",
        {
            "primary_goal": "Implement Head-Shot Target Pack precision guard",
            "goal_summary": "Implement Head-Shot Target Pack precision guard",
            "workspace_cwd": str(repo),
            "task_active": True,
        },
        base_dir=cdir,
    )

    monkeypatch.setenv("FROSTBYTE_HEADSHOT_LLM", "1")
    cfg = Config.from_env()
    dec = {
        "route": "tools",
        "reason": "followup",
        "router_source": "heuristic",
        "router_ms": 1,
        "requires_post_review": False,
        "plan_prespin": False,
    }
    seen_llm_prompt: list[str] = []

    def _fake_helper(p_txt: str, **_kw: object) -> dict[str, object]:
        seen_llm_prompt.append(p_txt)
        return {
            "action": "read",
            "targets": [
                {"path": "src/frostbyte/headshot.py", "symbol": "build_headshot_pack", "mode": "symbol"},
                {"path": "src/frostbyte/cbm_bridge.py", "symbol": "query_cbm_inferred_candidates", "mode": "symbol"},
            ],
            "reason": "active git diff targets for continuation",
        }

    with mock.patch.object(smart_router, "classify_prompt_hybrid", return_value=dec), mock.patch.object(
        smart_router, "call_helper_llm_json", side_effect=_fake_helper
    ):
        out = hook.handle_pre_invocation(
            {
                "conversationId": "sid-active-next",
                "workspacePath": str(repo),
                "prompt": "Next apa?",
            },
            config=cfg,
        )
    msg = "\n".join(
        str((s.get("systemMessage") or {}).get("systemMessage") or "")
        for s in (out.get("injectSteps") or [])
    )
    assert seen_llm_prompt and "ACTIVE_DIFF:" in seen_llm_prompt[0]
    assert "src/frostbyte/headshot.py" in seen_llm_prompt[0]
    assert headshot.HEADSHOT_MARKER in msg
    assert "src/frostbyte/headshot.py::build_headshot_pack" in msg
    assert "src/frostbyte/cbm_bridge.py::query_cbm_inferred_candidates" in msg
    assert "fb_read_slices(requests=" in msg
def test_clean_session_without_goal_or_diff_next_apa_injects_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reviewer 3 Test #2: brand-new clean session without goal/diff + 'Next apa?' -> 0 injection."""
    from frostbyte import hook, smart_router
    from frostbyte.config import Config

    repo = tmp_path / "repo_clean"
    (repo / "src" / "byom").mkdir(parents=True)
    (repo / "src" / "byom" / "chatgpt_auth.py").write_text(
        "class ChatGPTAccount:\n    def next_token(self):\n        return 'x'\n",
        encoding="utf-8",
    )
    _init_git_repo_for_headshot(repo)

    db_dir = tmp_path / "cbm_db"
    _create_fake_cbm_db(
        db_dir,
        repo,
        nodes=[
            (1, "ChatGPTAccount", "src.byom.chatgpt_auth.ChatGPTAccount", "Class", "src/byom/chatgpt_auth.py", 1, 3),
            (2, "next_token", "src.byom.chatgpt_auth.ChatGPTAccount.next_token", "Method", "src/byom/chatgpt_auth.py", 2, 3),
        ],
    )
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FROSTBYTE_COLLAB_DIR", str(tmp_path / "collab"))
    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(db_dir))
    cbm_bridge.invalidate_cbm_db_cache()

    cfg = Config.from_env()
    dec = {
        "route": "tools",
        "reason": "clean_chat",
        "router_source": "heuristic",
        "router_ms": 1,
        "requires_post_review": False,
        "plan_prespin": False,
    }
    with mock.patch.object(smart_router, "classify_prompt_hybrid", return_value=dec):
        out = hook.handle_pre_invocation(
            {
                "conversationId": "sid-brand-new-clean",
                "workspacePath": str(repo),
                "prompt": "Next apa?",
            },
            config=cfg,
        )
    msg = "\n".join(
        str((s.get("systemMessage") or {}).get("systemMessage") or "")
        for s in (out.get("injectSteps") or [])
    )
    assert headshot.HEADSHOT_MARKER not in msg
    assert "ChatGPTAccount" not in msg


def test_session_active_cek_chat_uses_goal_and_diff_not_chatgpt_noise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hardening contract: active session + 'cek chat' -> 0 target skipped (no stale carry-over, no ChatGPTAccount noise)."""
    from frostbyte import collab_blackboard, hook, smart_router
    from frostbyte.config import Config

    repo = tmp_path / "repo_cek_chat"
    (repo / "src" / "frostbyte").mkdir(parents=True)
    (repo / "src" / "byom").mkdir(parents=True)
    hs_file = repo / "src" / "frostbyte" / "headshot.py"
    hs_file.write_text(
        "def build_headshot_pack(prompt: str):\n    return {}\n",
        encoding="utf-8",
    )
    (repo / "src" / "byom" / "chatgpt_auth.py").write_text(
        "class ChatGPTAccount:\n    def check_chat(self):\n        return True\n",
        encoding="utf-8",
    )
    (repo / "src" / "byom" / "openai_chat.py").write_text(
        "def translate_chat_request(body):\n    return body\n",
        encoding="utf-8",
    )
    _init_git_repo_for_headshot(repo)

    # Edit headshot.py in working tree
    hs_file.write_text(
        "def build_headshot_pack(prompt: str):\n    # active session diff\n    return {'verified': True}\n",
        encoding="utf-8",
    )

    db_dir = tmp_path / "cbm_db_chat"
    _create_fake_cbm_db(
        db_dir,
        repo,
        nodes=[
            (1, "ChatGPTAccount", "src.byom.chatgpt_auth.ChatGPTAccount", "Class", "src/byom/chatgpt_auth.py", 1, 3),
            (2, "translate_chat_request", "src.byom.openai_chat.translate_chat_request", "Function", "src/byom/openai_chat.py", 1, 2),
            (3, "build_headshot_pack", "src.frostbyte.headshot.build_headshot_pack", "Function", "src/frostbyte/headshot.py", 1, 3),
        ],
    )
    ddir = tmp_path / "data"
    cdir = tmp_path / "collab"
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(ddir))
    monkeypatch.setenv("FROSTBYTE_COLLAB_DIR", str(cdir))
    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(db_dir))
    cbm_bridge.invalidate_cbm_db_cache()

    collab_blackboard.update_blackboard(
        "sid-active-cek-chat",
        {
            "primary_goal": "Audit Head-Shot Target Pack in headshot.py",
            "goal_summary": "Audit Head-Shot Target Pack in headshot.py",
            "workspace_cwd": str(repo),
            "task_active": True,
        },
        base_dir=cdir,
    )

    cfg = Config.from_env()
    dec = {
        "route": "tools",
        "reason": "followup_chat",
        "router_source": "heuristic",
        "router_ms": 1,
        "requires_post_review": False,
        "plan_prespin": False,
    }
    with mock.patch.object(smart_router, "classify_prompt_hybrid", return_value=dec):
        out = hook.handle_pre_invocation(
            {
                "conversationId": "sid-active-cek-chat",
                "workspacePath": str(repo),
                "prompt": "cek chat",
            },
            config=cfg,
        )
    msg = "\n".join(
        str((s.get("systemMessage") or {}).get("systemMessage") or "")
        for s in (out.get("injectSteps") or [])
    )
    assert headshot.HEADSHOT_MARKER not in msg
    assert "READ_NEXT" not in msg
    assert "ChatGPTAccount" not in msg
    assert "openai_chat" not in msg
    loaded = headshot.load_headshot_log(data_dir=ddir, collab_dir=cdir)
    evs = [e for e in loaded["events"] if e.get("sid") == "sid-active-cek-chat"]
    assert evs
    assert evs[-1]["outcome"] == "skipped"
    assert evs[-1]["action"] == "skip"
    assert evs[-1]["targets"] == []
    assert evs[-1]["rendered"] == ""

def test_followup_invocation_refreshes_headshot_when_diff_changes_and_skips_when_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reviewer 3 Point #4: inv_num>0 refreshes pack when workspace diff changes, then stays quiet (no spam)."""
    from frostbyte import collab_blackboard, hook
    from frostbyte.config import Config

    repo = tmp_path / "repo_midtask"
    (repo / "src").mkdir(parents=True)
    f1 = repo / "src" / "alpha.py"
    f2 = repo / "src" / "beta.py"
    f1.write_text("def compute_alpha(x):\n    return x + 1\n", encoding="utf-8")
    f2.write_text("def compute_beta(y):\n    return y * 2\n", encoding="utf-8")
    _init_git_repo_for_headshot(repo)

    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FROSTBYTE_COLLAB_DIR", str(tmp_path / "collab"))
    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(tmp_path / "no_cbm"))
    cdir = tmp_path / "collab"
    collab_blackboard.update_blackboard(
        "sid-midtask",
        {
            "primary_goal": "Refactor compute_alpha and compute_beta",
            "goal_summary": "Refactor compute_alpha and compute_beta",
            "workspace_cwd": str(repo),
            "task_active": True,
            "headshot_last_diff_sig": "old-sig-before-edit",
        },
        base_dir=cdir,
    )

    # Mid-task edit introduces a diff in beta.py
    f2.write_text("def compute_beta(y):\n    # mid-task change\n    return y * 3\n", encoding="utf-8")

    cfg = Config.from_env()
    out1 = hook.handle_pre_invocation(
        {
            "conversationId": "sid-midtask",
            "workspacePath": str(repo),
            "invocationNum": 1,
            "prompt": "Refactor compute_alpha and compute_beta",
        },
        config=cfg,
    )
    msg1 = "\n".join(
        str((s.get("systemMessage") or {}).get("systemMessage") or "")
        for s in (out1.get("injectSteps") or [])
    )
    assert headshot.HEADSHOT_MARKER in msg1
    assert "src/beta.py::compute_beta" in msg1

    # Next invocation with UNCHANGED diff -> zero spam (no headshot injected)
    out2 = hook.handle_pre_invocation(
        {
            "conversationId": "sid-midtask",
            "workspacePath": str(repo),
            "invocationNum": 2,
            "prompt": "Refactor compute_alpha and compute_beta",
        },
        config=cfg,
    )
    msg2 = "\n".join(
        str((s.get("systemMessage") or {}).get("systemMessage") or "")
        for s in (out2.get("injectSteps") or [])
    )
    assert headshot.HEADSHOT_MARKER not in msg2

    # Editing a non-code .md file must NOT trigger mid-task refresh spam
    notes = repo / "Reviewer Chat.md"
    notes.write_text("# chat update\n", encoding="utf-8")
    out_md = hook.handle_pre_invocation(
        {
            "conversationId": "sid-midtask",
            "workspacePath": str(repo),
            "invocationNum": 3,
            "prompt": "Refactor compute_alpha and compute_beta",
        },
        config=cfg,
    )
    msg_md = "\n".join(
        str((s.get("systemMessage") or {}).get("systemMessage") or "")
        for s in (out_md.get("injectSteps") or [])
    )
    assert headshot.HEADSHOT_MARKER not in msg_md

    # Re-editing an ALREADY-COVERED target file (beta.py) with line shift + new hunk
    # MUST invalidate cached file_sigs and trigger mid-task refresh with updated coordinates.
    f2.write_text(
        "# header line 1\n"
        "# header line 2\n"
        "# header line 3\n"
        "# header line 4\n"
        "def helper_beta(z):\n"
        "    return z + 10\n\n"
        "def compute_beta(y):\n"
        "    # mid-task shifted change\n"
        "    return helper_beta(y) * 3\n",
        encoding="utf-8",
    )
    out3 = hook.handle_pre_invocation(
        {
            "conversationId": "sid-midtask",
            "workspacePath": str(repo),
            "invocationNum": 4,
            "prompt": "Refactor compute_alpha and compute_beta",
        },
        config=cfg,
    )
    msg3 = "\n".join(
        str((s.get("systemMessage") or {}).get("systemMessage") or "")
        for s in (out3.get("injectSteps") or [])
    )
    assert headshot.HEADSHOT_MARKER in msg3
    assert "src/beta.py::compute_beta (L8-L10)" in msg3 or "src/beta.py::helper_beta" in msg3

    # Subsequent invocation without further edits -> zero spam again
    out4 = hook.handle_pre_invocation(
        {
            "conversationId": "sid-midtask",
            "workspacePath": str(repo),
            "invocationNum": 5,
            "prompt": "Refactor compute_alpha and compute_beta",
        },
        config=cfg,
    )
    msg4 = "\n".join(
        str((s.get("systemMessage") or {}).get("systemMessage") or "")
        for s in (out4.get("injectSteps") or [])
    )
    assert headshot.HEADSHOT_MARKER not in msg4


def _make_biased_i8_vec(signal_dims: dict[int, int], *, base: int = -40) -> bytes:
    """Create a 768-byte signed int8 vector with strong negative bias (mimicking real CBM anisotropy)."""
    import struct

    vals = [base] * 768
    for idx, delta in signal_dims.items():
        vals[idx % 768] = max(-120, min(120, base + delta))
    return struct.pack("<768b", *vals)


def _create_hybrid_cbm_db(
    db_dir: Path,
    root: Path,
    *,
    project: str = "hybrid-proj",
    nodes: list[tuple[int, str, str, str, str, int, int, str]] = (),
    edges: list[tuple[int, int, str]] = (),
    node_vectors: dict[int, bytes] | None = None,
    token_vectors: dict[str, tuple[int, bytes]] | None = None,
) -> Path:
    db_dir.mkdir(parents=True, exist_ok=True)
    db_path = db_dir / f"{project}.db"
    con = sqlite3.connect(str(db_path))
    try:
        con.executescript(
            """
            CREATE TABLE projects (name TEXT, root_path TEXT);
            CREATE TABLE nodes (
                id INTEGER PRIMARY KEY,
                project TEXT,
                name TEXT,
                qualified_name TEXT,
                label TEXT,
                file_path TEXT,
                start_line INTEGER,
                end_line INTEGER
            );
            CREATE VIRTUAL TABLE nodes_fts USING fts5(
                name, qualified_name, label, file_path, body,
                content='',
                tokenize='unicode61 remove_diacritics 2'
            );
            CREATE TABLE edges (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project TEXT,
                source_id INTEGER,
                target_id INTEGER,
                type TEXT
            );
            CREATE TABLE node_vectors (
                node_id INTEGER PRIMARY KEY,
                project TEXT NOT NULL,
                vector BLOB NOT NULL
            );
            CREATE TABLE token_vectors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project TEXT NOT NULL,
                token TEXT NOT NULL,
                vector BLOB NOT NULL,
                idf INTEGER NOT NULL
            );
            """
        )
        con.execute("INSERT INTO projects (name, root_path) VALUES (?, ?)", (project, str(root)))
        for nid, name, qn, label, fp, sl, el, body in nodes:
            con.execute(
                "INSERT INTO nodes (id, project, name, qualified_name, label, file_path, start_line, end_line) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (nid, project, name, qn, label, fp, sl, el),
            )
            con.execute(
                "INSERT INTO nodes_fts (rowid, name, qualified_name, label, file_path, body) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (nid, name, qn, label, fp, body),
            )
        for src_id, dst_id, etype in edges:
            con.execute(
                "INSERT INTO edges (project, source_id, target_id, type) VALUES (?, ?, ?, ?)",
                (project, src_id, dst_id, etype),
            )
        for nid, blob in (node_vectors or {}).items():
            con.execute(
                "INSERT INTO node_vectors (node_id, project, vector) VALUES (?, ?, ?)",
                (nid, project, blob),
            )
        for tok, (idf_val, blob) in (token_vectors or {}).items():
            con.execute(
                "INSERT INTO token_vectors (project, token, vector, idf) VALUES (?, ?, ?, ?)",
                (project, tok, blob, idf_val),
            )
        con.commit()
    finally:
        con.close()
    return db_path


def test_tier1_hybrid_fts_centered_vectors_graph_coherence_and_note_hygiene(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tier-1 hybrid uses FTS5 BM25 + mean-centered 768B vectors + graph coherence and clean NOTE text."""
    repo = _make_sample_repo(tmp_path)
    fb = repo / "src" / "frostbyte"
    fb.mkdir(parents=True, exist_ok=True)
    (fb / "hook.py").write_text(
        "def handle_pre_invocation():\n    # pre invocation hook dispatch\n    return 1\n",
        encoding="utf-8",
    )
    (fb / "cie_wake.py").write_text(
        "def scan_and_wake():\n    # auto wake background worker\n    return 1\n",
        encoding="utf-8",
    )
    (fb / "supervisor.py").write_text(
        "class SupervisorDaemon:\n    def tick(self):\n        return 1\n",
        encoding="utf-8",
    )
    (fb / "cost_governor.py").write_text(
        "class CostGovernor:\n    def commit(self):\n        return 1\n",
        encoding="utf-8",
    )

    # Anisotropic 768B int8 vectors: all share strong -40 bias so raw cosine > 0.90,
    # while mean-centered cosine aligns hook/wake with query tokens and opposes commit noise.
    v_subsys = _make_biased_i8_vec({0: 60, 1: 60, 2: 50, 3: 50})
    v_noise = _make_biased_i8_vec({100: 60, 101: 60, 102: 50, 103: 50})
    db_dir = tmp_path / "cbm_hybrid"
    _create_hybrid_cbm_db(
        db_dir,
        repo,
        nodes=[
            (1, "handle_pre_invocation", "hybrid-proj.src.frostbyte.hook.handle_pre_invocation", "Function", "src/frostbyte/hook.py", 1, 3, "hook pre invocation dispatch supervisor wake"),
            (2, "scan_and_wake", "hybrid-proj.src.frostbyte.cie_wake.scan_and_wake", "Function", "src/frostbyte/cie_wake.py", 1, 3, "auto wake background worker idle supervisor"),
            # Class node intentionally has NO row in node_vectors -> must be treated neutrally!
            (3, "SupervisorDaemon", "hybrid-proj.src.frostbyte.supervisor.SupervisorDaemon", "Class", "src/frostbyte/supervisor.py", 1, 3, "supervisor daemon background worker wake"),
            (4, "commit", "hybrid-proj.src.frostbyte.cost_governor.CostGovernor.commit", "Method", "src/frostbyte/cost_governor.py", 2, 3, "commit ledger budget"),
        ],
        edges=[
            (1, 2, "CALLS"),
            (3, 2, "IMPORTS"),
            (1, 3, "FILE_CHANGES_WITH"),
        ],
        node_vectors={
            1: v_subsys,
            2: v_subsys,
            4: v_noise,
        },
        token_vectors={
            "hook": (3800, v_subsys),
            "invocation": (4400, v_subsys),
            "wake": (4800, v_subsys),
            "supervisor": (5200, v_subsys),
            "worker": (4200, v_subsys),
            "commit": (3000, v_noise),
        },
    )
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(db_dir))
    monkeypatch.setenv("FROSTBYTE_CBM_INDEX_DATA_DIR", str(tmp_path / "data_cache"))
    cbm_bridge.invalidate_cbm_db_cache()

    prompt = (
        "Konteks baseline commit 08c4322: desain pre-invocation hook bersama supervisor "
        "dan auto-wake background worker agar tetap responsif saat idle."
    )
    telem: dict[str, Any] = {}
    cands = cbm_bridge.query_cbm_inferred_candidates(
        repo,
        ["hook", "invocation", "supervisor", "wake", "worker"],
        limit=3,
        prompt_text=prompt,
        telemetry_out=telem,
    )
    assert 2 <= len(cands) <= 3
    cand_paths = {c["path"] for c in cands}
    assert "src/frostbyte/hook.py" in cand_paths
    assert "src/frostbyte/cie_wake.py" in cand_paths or "src/frostbyte/supervisor.py" in cand_paths
    assert "src/frostbyte/cost_governor.py" not in cand_paths
    assert telem["mode"] == "hybrid_fts_vec_graph"
    assert telem["capabilities"]["vector_bytes"] == 768
    assert telem["abstained"] is False

def test_tier1_hybrid_abstention_fts5_sanitization_and_malformed_vector_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Abstention gate returns 0 on weak/orphan/off-topic prompts; FTS5 operators & bad BLOBs fail-open."""
    repo = _make_sample_repo(tmp_path)
    db_dir = tmp_path / "cbm_abstain"
    v_a = _make_biased_i8_vec({5: 50})
    v_b = _make_biased_i8_vec({15: 50})
    v_c = _make_biased_i8_vec({25: 50})
    _create_hybrid_cbm_db(
        db_dir,
        repo,
        nodes=[
            (1, "charge_invoice", "hybrid-proj.src.app.billing.charge_invoice", "Function", "src/app/billing.py", 3, 4, "invoice billing helper note generic"),
            (2, "compute_total", "hybrid-proj.src.app.calc.compute_total", "Function", "src/app/calc.py", 4, 8, "calc total helper note generic"),
            (3, "render_view", "hybrid-proj.src.app.billing.render_view", "Function", "src/app/billing.py", 1, 2, "view generic"),
        ],
        edges=[],
        node_vectors={1: v_a, 2: v_b, 3: v_c},
        token_vectors={
            "billing": (5000, v_a),
            "invoice": (5200, v_a),
            "generic": (2000, v_b),
        },
    )
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(db_dir))
    monkeypatch.setenv("FROSTBYTE_CBM_INDEX_DATA_DIR", str(tmp_path / "data_cache2"))
    cbm_bridge.invalidate_cbm_db_cache()

    # 1. Off-topic prompt with FTS5 operators -> must NOT raise sqlite3.OperationalError and must abstain cleanly
    t_ops: dict[str, Any] = {}
    c_ops = cbm_bridge.query_cbm_inferred_candidates(
        repo,
        ["cuaca", "jakarta"],
        limit=3,
        prompt_text='kenapa error "foo:bar" NOT OR NEAR/3 cuaca* --- jakarta?',
        telemetry_out=t_ops,
    )
    assert c_ops == []
    assert t_ops.get("abstained") is True

    # 2. Orphan body-only weak term with 0 name/stem match and 0 edges -> must abstain cleanly
    t_orphan: dict[str, Any] = {}
    c_orphan = cbm_bridge.query_cbm_inferred_candidates(
        repo,
        ["generic"],
        limit=3,
        prompt_text="kenapa bug pada generic terjadi?",
        telemetry_out=t_orphan,
    )
    assert c_orphan == []
    assert t_orphan.get("abstained") is True

    # 3. Genuine billing/invoice vague prompt STILL succeeds (no over-abstention)
    t_bill: dict[str, Any] = {}
    c_bill = cbm_bridge.query_cbm_inferred_candidates(
        repo,
        ["billing", "invoice"],
        limit=3,
        prompt_text="kenapa perhitungan billing invoice terasa aneh?",
        telemetry_out=t_bill,
    )
    assert len(c_bill) >= 1
    assert c_bill[0]["path"] == "src/app/billing.py"

    # 4. Corrupt/non-768 BLOB in node_vectors -> capability probe disables vectors & falls back to FTS+graph cleanly
    db_bad = tmp_path / "cbm_bad_blob"
    _create_hybrid_cbm_db(
        db_bad,
        repo,
        nodes=[
            (1, "charge_invoice", "hybrid-proj.src.app.billing.charge_invoice", "Function", "src/app/billing.py", 3, 4, "invoice billing"),
        ],
        node_vectors={1: b"\x00" * 16},
        token_vectors={"billing": (5000, b"\x00" * 16)},
    )
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(db_bad))
    cbm_bridge.invalidate_cbm_db_cache()
    t_bad: dict[str, Any] = {}
    c_bad = cbm_bridge.query_cbm_inferred_candidates(
        repo,
        ["billing", "invoice"],
        limit=3,
        prompt_text="kenapa billing invoice gagal?",
        telemetry_out=t_bad,
    )
    assert len(c_bad) == 1
    assert t_bad["capabilities"]["fts5"] is True
    assert t_bad["capabilities"]["node_vectors"] is False
    assert t_bad["mode"] == "hybrid_fts_graph"
def test_filter_inferred_keywords_preserves_domain_and_alpha_hex_words() -> None:
    """Hex hash filter drops commit hashes/numbers while keeping real words like facade/decade/scrub/secret."""
    got = headshot._filter_inferred_keywords(
        ["08c4322", "123456", "deadbeef", "facade", "decade", "scrub", "secret", "cursor", "hook"]
    )
    assert "08c4322" not in got
    assert "123456" not in got
    assert "facade" in got
    assert "decade" in got
    assert "scrub" in got
    assert "secret" in got
    assert "cursor" in got
    assert "hook" in got


def test_tier1_hardening_corrupt_disk_mean_cache_and_test_heavy_pool_no_starvation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hardening: invalid disk mean cache is rejected & re-probed; 160+ test hits cannot starve pool."""
    repo = _make_sample_repo(tmp_path)
    db_dir = tmp_path / "cbm_hardening"
    data_dir = tmp_path / "data_hardening"

    v_bill = _make_biased_i8_vec({11: 50, 12: 45})
    v_other = _make_biased_i8_vec({40: 50, 41: 45})
    nodes: list[tuple[int, str, str, str, str, int, int, str]] = []
    nvecs: dict[int, bytes] = {}
    # Create 160 high-BM25 test nodes that would easily exceed old LIMIT 120
    for i in range(1, 161):
        nodes.append(
            (
                i,
                f"test_billing_invoice_case_{i}",
                f"hybrid-proj.tests.test_calc.test_billing_invoice_case_{i}",
                "Function",
                f"tests/test_billing_{i}.py",
                1,
                5,
                "billing invoice billing invoice billing invoice",
            )
        )
        nvecs[i] = v_other if (i % 2 == 0) else v_bill
    # Single real production node ranked below the 160 test nodes if SQL didn't filter tests
    nodes.append(
        (
            200,
            "charge_invoice",
            "hybrid-proj.src.app.billing.charge_invoice",
            "Function",
            "src/app/billing.py",
            3,
            4,
            "billing invoice",
        )
    )
    nvecs[200] = v_bill

    db_path = _create_hybrid_cbm_db(
        db_dir,
        repo,
        nodes=nodes,
        edges=[],
        node_vectors=nvecs,
        token_vectors={
            "billing": (5000, v_bill),
            "invoice": (5200, v_bill),
            "other": (3000, v_other),
        },
    )
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(db_dir))
    monkeypatch.setenv("FROSTBYTE_CBM_INDEX_DATA_DIR", str(data_dir))
    cbm_bridge.invalidate_cbm_db_cache()

    # Corrupt disk mean cache with matching fingerprint (truncated node_mean of len 3 instead of 768)
    fp = cbm_bridge._db_file_fingerprint(db_path)
    import hashlib

    ckey = hashlib.sha256(
        f"{cbm_bridge._norm_path_key(db_path)}|hybrid-proj".encode("utf-8")
    ).hexdigest()[:24]
    data_dir.mkdir(parents=True, exist_ok=True)
    cache_file = data_dir / "cbm_hybrid_mean_cache.json"
    cache_file.write_text(
        json.dumps(
            {
                ckey: {
                    "fp": list(fp),
                    "caps": {
                        "fts5": True,
                        "node_vectors": True,
                        "token_vectors": True,
                        "vector_bytes": 768,
                        "node_mean": [1.0, 2.0, 3.0],
                        "token_mean": ["bad", None],
                    },
                    "ts": time.time(),
                }
            }
        ),
        encoding="utf-8",
    )

    # Must NOT raise IndexError/TypeError; must reject invalid cache, re-probe DB, and find real node
    t_corrupt: dict[str, Any] = {}
    c_corrupt = cbm_bridge.query_cbm_inferred_candidates(
        repo,
        ["billing", "invoice"],
        limit=3,
        prompt_text="kenapa perhitungan billing invoice gagal?",
        telemetry_out=t_corrupt,
    )
    assert len(c_corrupt) == 1
    assert c_corrupt[0]["path"] == "src/app/billing.py"
    assert c_corrupt[0]["qualname"] == "charge_invoice"
    assert t_corrupt.get("mode") == "hybrid_fts_vec_graph"
    rendered_no_rn, _ = headshot._render_pack(
        sid="s1",
        source="cbm",
        targets=[{"path": "src/app/billing.py", "qualname": "charge_invoice", "start_line": 3, "end_line": 4}],
        candidates=[],
        tests=[],
        verify_cmd="",
        read_next_requests=[],
        graph_advisory={},
        invariants=[],
        excerpts=[],
        max_bytes=2000,
    )
    assert "Koordinat terverifikasi disk" in rendered_no_rn
    assert "Kandidat awal" not in rendered_no_rn
    assert "fb_read_slices` di atas" not in rendered_no_rn


def test_tier2_flash_lite_conceptual_select_cache_and_hallucination_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier-2 Flash Lite resolves pure Indonesian conceptual prompt, rejects hallucinations, and caches."""
    repo = _make_sample_repo(tmp_path)
    db_dir = tmp_path / "cbm_t2"
    cache_dir = tmp_path / "t2_cache"
    v_a = _make_biased_i8_vec({4: 50})
    _create_hybrid_cbm_db(
        db_dir,
        repo,
        nodes=[
            (1, "charge_invoice", "hybrid-proj.src.app.billing.charge_invoice", "Function", "src/app/billing.py", 3, 4, "invoice billing"),
            (2, "compute_total", "hybrid-proj.src.app.calc.compute_total", "Function", "src/app/calc.py", 4, 8, "calc total"),
        ],
        edges=[(1, 2, "CALLS")],
        node_vectors={1: v_a, 2: v_a},
        token_vectors={"billing": (5000, v_a), "invoice": (5000, v_a)},
    )
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(db_dir))
    monkeypatch.setenv("FROSTBYTE_CBM_INDEX_DATA_DIR", str(cache_dir))
    cbm_bridge.invalidate_cbm_db_cache()

    calls: list[dict[str, object]] = []

    def _mock_caller(prompt_text: str, **kwargs: object) -> dict[str, object]:
        calls.append({"prompt": prompt_text, "kwargs": dict(kwargs)})
        return {
            "action": "select",
            "targets": [
                {"path": "src/app/ghost_hallucinated.py", "qualname": "do_magic"},
                {"path": "src/app/calc.py", "qualname": "nonexistent_symbol_xyz"},
                {"path": "tests/test_calc.py", "qualname": "test_compute_total_basic"},
                {"path": "src/app/billing.py", "qualname": "charge_invoice"},
            ],
            "reason": "Tagihan maps to billing charge_invoice",
        }

    prompt = "kenapa layanan tagihan macet tidak mau hitung otomatis?"
    pack1 = headshot.build_headshot_pack(
        prompt,
        repo,
        auto_index_cbm=False,
        tier2_caller=_mock_caller,
        tier2_cache_dir=cache_dir,
    )
    assert len(calls) == 1
    assert "MODULES:" in str(calls[0]["prompt"])
    assert "src/app/billing.py" in str(calls[0]["prompt"])
    assert len(pack1.targets) == 1
    assert pack1.targets[0]["path"] == "src/app/billing.py"
    assert pack1.targets[0]["qualname"] == "charge_invoice"
    assert pack1.targets[0]["confidence"] == "LLM_VERIFIED"
    assert pack1.read_next_requests == [{"path": "src/app/billing.py", "symbol": "charge_invoice"}]
    assert "eksistensi terverifikasi" in pack1.rendered
    assert "fb_read_slices(requests=" in pack1.rendered
    assert pack1.inferred_telemetry.get("mode") == "llm_router"
    assert pack1.inferred_telemetry.get("tier2_status") == "accepted"
    assert pack1.inferred_telemetry.get("tier2_accepted") == 1
    assert pack1.inferred_telemetry.get("tier2_rejected") == 2
    assert any(t["path"] == "tests/test_calc.py" for t in pack1.tests)
    assert pack1.inferred_telemetry.get("abstained") is False

    # Second call with same prompt -> served from LLM disk cache (0 additional LLM calls)
    pack2 = headshot.build_headshot_pack(
        prompt,
        repo,
        auto_index_cbm=False,
        tier2_caller=_mock_caller,
        tier2_cache_dir=cache_dir,
    )
    assert len(calls) == 1
    assert len(pack2.targets) == 1
    assert pack2.targets[0]["path"] == "src/app/billing.py"
    assert pack2.inferred_telemetry.get("tier2_status") == "cache_hit"

def test_tier2_flash_lite_failure_modes_and_strict_gating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tier-2 fails open on timeout/malformed/all-hallucinated/abstain, and NEVER triggers on explicit/session/conversational/confident Tier-1."""
    repo = _make_sample_repo(tmp_path)
    db_dir = tmp_path / "cbm_t2_fail"
    cache_dir = tmp_path / "t2_fail_cache"
    v_a = _make_biased_i8_vec({7: 50})
    _create_hybrid_cbm_db(
        db_dir,
        repo,
        nodes=[
            (1, "charge_invoice", "hybrid-proj.src.app.billing.charge_invoice", "Function", "src/app/billing.py", 3, 4, "invoice billing"),
            (2, "compute_total", "hybrid-proj.src.app.calc.compute_total", "Function", "src/app/calc.py", 4, 8, "calc total"),
        ],
        edges=[(1, 2, "CALLS")],
        node_vectors={1: v_a, 2: v_a},
        token_vectors={"billing": (5000, v_a), "invoice": (5000, v_a)},
    )
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(db_dir))
    monkeypatch.setenv("FROSTBYTE_CBM_INDEX_DATA_DIR", str(cache_dir))
    cbm_bridge.invalidate_cbm_db_cache()

    conceptual_p = "kenapa sistem macet tidak mau bangun sendiri saat diam?"

    # 1. Timeout -> fail-open abstain, NOT cached
    def _timeout_caller(_p: str, **kw: object) -> None:
        err_out = kw.get("error_out")
        if isinstance(err_out, dict):
            err_out["error"] = "timeout"
        return None

    p_to = headshot.build_headshot_pack(
        conceptual_p, repo, auto_index_cbm=False, tier2_caller=_timeout_caller, tier2_cache_dir=cache_dir
    )
    assert p_to.targets == [] and p_to.candidates == []
    assert p_to.inferred_telemetry.get("tier2_status") == "timeout"
    assert p_to.inferred_telemetry.get("tier2_action") == "skip"

    # 2. Malformed JSON / wrong schema -> fail-open 0 targets
    def _bad_schema_caller(_p: str, **_kw: object) -> dict[str, object]:
        return {"unexpected_key": "garbage"}

    p_mal = headshot.build_headshot_pack(
        conceptual_p, repo, auto_index_cbm=False, tier2_caller=_bad_schema_caller, tier2_cache_dir=cache_dir
    )
    assert p_mal.targets == [] and p_mal.candidates == []
    assert p_mal.inferred_telemetry.get("tier2_status") == "malformed_json"

    # 3. All hallucinated targets -> fail-open 0 targets, rejected count tracked
    def _halluc_caller(_p: str, **_kw: object) -> dict[str, object]:
        return {
            "action": "read",
            "targets": [
                {"path": "src/app/does_not_exist.py", "symbol": "foo", "mode": "symbol"},
                {"path": "src/app/billing.py", "symbol": "fake_fn", "mode": "symbol"},
            ],
        }

    p_hal = headshot.build_headshot_pack(
        conceptual_p, repo, auto_index_cbm=False, tier2_caller=_halluc_caller, tier2_cache_dir=cache_dir
    )
    assert p_hal.targets == [] and p_hal.candidates == []
    assert p_hal.inferred_telemetry.get("tier2_status") == "all_rejected"
    assert p_hal.inferred_telemetry.get("tier2_rejected") == 2

    # 4. Explicit LLM skip -> cached on 2nd call
    skip_calls = 0

    def _abstain_caller(_p: str, **_kw: object) -> dict[str, object]:
        nonlocal skip_calls
        skip_calls += 1
        return {"action": "skip", "targets": [], "reason": "no matching module"}

    p_ab1 = headshot.build_headshot_pack(
        conceptual_p, repo, auto_index_cbm=False, tier2_caller=_abstain_caller, tier2_cache_dir=cache_dir
    )
    assert p_ab1.targets == [] and p_ab1.candidates == []
    assert p_ab1.inferred_telemetry.get("tier2_status") == "skipped_by_llm"
    assert skip_calls == 1

    p_ab2 = headshot.build_headshot_pack(
        conceptual_p, repo, auto_index_cbm=False, tier2_caller=_abstain_caller, tier2_cache_dir=cache_dir
    )
    assert p_ab2.targets == [] and p_ab2.candidates == []
    assert p_ab2.inferred_telemetry.get("tier2_status") == "cache_hit_skip"
    assert skip_calls == 1

    # 5. Step-1 fast path MUST NOT invoke LLM for explicit anchors, slash commands, or nonexistent explicit path:line
    forbidden_calls = 0

    def _must_not_call(_p: str, **_kw: object) -> dict[str, object]:
        nonlocal forbidden_calls
        forbidden_calls += 1
        return {"action": "skip", "targets": []}

    p_exp = headshot.build_headshot_pack(
        "perbaiki src/app/billing.py charge_invoice", repo, auto_index_cbm=False, tier2_caller=_must_not_call
    )
    assert len(p_exp.targets) >= 1
    p_slash = headshot.build_headshot_pack("/compact", repo, auto_index_cbm=False, tier2_caller=_must_not_call)
    assert p_slash.targets == [] and p_slash.skipped_reason == "slash_command"
    p_missing = headshot.build_headshot_pack(
        "cek bug di src/app/missing_ghost_file.py:42", repo, auto_index_cbm=False, tier2_caller=_must_not_call
    )
    assert p_missing.targets == [] and p_missing.skipped_reason == "explicit_anchor_not_found"
    assert forbidden_calls == 0
def test_tier2_hook_telemetry_and_mitm_dedupe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When PreInvocation resolves via Tier-2 Flash Lite, hook records dedupe and exposes Tier-2 telemetry."""
    repo = _make_sample_repo(tmp_path)
    db_dir = tmp_path / "cbm_t2_hook"
    data_dir = tmp_path / "data_t2_hook"
    v_a = _make_biased_i8_vec({9: 50})
    _create_hybrid_cbm_db(
        db_dir,
        repo,
        nodes=[
            (1, "charge_invoice", "hybrid-proj.src.app.billing.charge_invoice", "Function", "src/app/billing.py", 3, 4, "invoice billing"),
        ],
        edges=[],
        node_vectors={1: v_a},
        token_vectors={"billing": (5000, v_a)},
    )
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(db_dir))
    monkeypatch.setenv("FROSTBYTE_CBM_INDEX_DATA_DIR", str(data_dir))
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_TIER2", "1")
    cbm_bridge.invalidate_cbm_db_cache()

    prompt = "kenapa tagihan bulanan macet tidak mau hitung otomatis?"
    with mock.patch.object(
        smart_router,
        "call_helper_llm_json",
        return_value={
            "action": "select",
            "targets": [{"path": "src/app/billing.py", "qualname": "charge_invoice"}],
            "reason": "billing",
        },
    ):
        blk, telem, phash = hook._resolve_pre_invocation_headshot(
            prompt=prompt,
            ws_cwd=repo,
            rid="sid-t2-test",
            cdir=tmp_path / "collab",
            prev_board={},
            is_followup_msg=False,
            primary_goal_now=prompt,
            prev_primary="",
            user_step="u1",
            explicit_cwd=True,
            is_pytest=True,
            mitm_dir=tmp_path / "mitm",
        )
    assert blk and "src/app/billing.py::charge_invoice" in blk
    assert phash
    assert telem["headshot_inferred_mode"] == "llm_router"
    assert telem["headshot_tier2_status"] == "accepted"
    assert telem["headshot_tier2_accepted"] == 1
    assert telem["headshot_tier2_rejected"] == 0

    headshot.record_headshot_dedupe(repo, prompt, phash, data_dir=data_dir)
    assert headshot.has_recent_headshot_dedupe(repo, prompt, data_dir=data_dir) is True

def test_tier2_manifest_covers_large_repo_and_pure_conceptual_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expanded Tier-2 manifest covers >60 non-test modules (incl. cie_wake/supervisor) with zero Tier-1 hints."""
    repo = tmp_path / "large_repo"
    pkg = repo / "src" / "frostbyte"
    pkg.mkdir(parents=True)

    nodes: list[tuple[int, str, str, str, str, int, int, str]] = []
    nid = 1
    # Create 65 higher-ranked filler modules (2 functions + long docstring each) to exceed old 56-mod/4.6KB cap
    for i in range(65):
        rel = f"src/frostbyte/mod_{i:03d}.py"
        fpath = repo / rel
        fn1 = f"handle_alpha_{i:03d}"
        fn2 = f"handle_beta_{i:03d}"
        fpath.write_text(
            f'def {fn1}(x: int) -> int:\n'
            f'    """Process stage alpha pipeline item number {i:03d} deterministically."""\n'
            f'    return x + {i}\n\n'
            f'def {fn2}(y: int) -> int:\n'
            f'    """Process stage beta pipeline item number {i:03d} deterministically."""\n'
            f'    return y + {i}\n',
            encoding="utf-8",
        )
        nodes.append((nid, fn1, f"large-proj.src.frostbyte.mod_{i:03d}.{fn1}", "Function", rel, 1, 3, f"alpha {i}"))
        nid += 1
        nodes.append((nid, fn2, f"large-proj.src.frostbyte.mod_{i:03d}.{fn2}", "Function", rel, 5, 7, f"beta {i}"))
        nid += 1

    # Create target conceptual modules with 1 function each (would rank at tail under old 4.6KB cap)
    (pkg / "cie_wake.py").write_text(
        'def wake_watch_loop() -> None:\n'
        '    """Watch idle services and wake them automatically."""\n'
        '    return None\n',
        encoding="utf-8",
    )
    (pkg / "supervisor.py").write_text(
        'def run_supervisor() -> None:\n'
        '    """Supervise background proxy and service lifecycle."""\n'
        '    return None\n',
        encoding="utf-8",
    )
    nodes.append(
        (nid, "wake_watch_loop", "large-proj.src.frostbyte.cie_wake.wake_watch_loop", "Function", "src/frostbyte/cie_wake.py", 1, 3, "watch idle wake")
    )
    nid += 1
    nodes.append(
        (nid, "run_supervisor", "large-proj.src.frostbyte.supervisor.run_supervisor", "Function", "src/frostbyte/supervisor.py", 1, 3, "supervise lifecycle")
    )

    db_dir = tmp_path / "cbm_large"
    cache_dir = tmp_path / "cache_large"
    v_a = _make_biased_i8_vec({3: 50})
    _create_hybrid_cbm_db(
        db_dir,
        repo,
        nodes=nodes,
        edges=[],
        node_vectors={1: v_a, nid: v_a},
        token_vectors={"alpha": (5000, v_a)},
    )
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(db_dir))
    monkeypatch.setenv("FROSTBYTE_CBM_INDEX_DATA_DIR", str(cache_dir))
    cbm_bridge.invalidate_cbm_db_cache()

    # 1. Default manifest includes cie_wake.py and supervisor.py even with zero Tier-1 hints
    manifest_txt, manifest_hash = cbm_bridge.build_cbm_tier2_manifest(repo)
    assert manifest_hash
    assert "src/frostbyte/cie_wake.py" in manifest_txt
    assert "src/frostbyte/supervisor.py" in manifest_txt
    assert len(manifest_txt) <= 14000

    # 2. Adaptive compaction under tighter budget still covers all 67 modules without dropping tail modules
    compact_txt, _ = cbm_bridge.build_cbm_tier2_manifest(repo, max_chars=2600)
    assert len(compact_txt) <= 2600
    assert "src/frostbyte/cie_wake.py" in compact_txt
    assert "src/frostbyte/supervisor.py" in compact_txt

    # 3. Pure Indonesian conceptual prompt (0 FTS matches -> tier1_hints=[]) reaches Tier-2 with both modules visible
    seen_prompts: list[str] = []

    def _mock_conceptual_caller(llm_prompt: str, **_kw: object) -> dict[str, object]:
        seen_prompts.append(llm_prompt)
        return {
            "action": "select",
            "targets": [
                {"path": "src/frostbyte/cie_wake.py", "qualname": "wake_watch_loop"},
                {"path": "src/frostbyte/supervisor.py", "qualname": "run_supervisor"},
                {"path": "src/frostbyte/mod_000.py", "qualname": "handle_alpha_000"},
            ],
            "reason": "Idle auto-wake and service supervision",
        }

    pack = headshot.build_headshot_pack(
        "kenapa layanan macet tidak mau bangun sendiri?",
        repo,
        auto_index_cbm=False,
        tier2_caller=_mock_conceptual_caller,
        tier2_cache_dir=cache_dir,
    )
    assert len(seen_prompts) == 1
    assert "src/frostbyte/cie_wake.py" in seen_prompts[0]
    assert "src/frostbyte/supervisor.py" in seen_prompts[0]
    assert pack.inferred_telemetry.get("mode") == "llm_router"
    assert pack.inferred_telemetry.get("tier2_status") == "accepted"
    assert 2 <= len(pack.targets) <= 5
    assert "src/frostbyte/cie_wake.py" in [t["path"] for t in pack.targets]
    assert "src/frostbyte/supervisor.py" in [t["path"] for t in pack.targets]
    assert len(pack.read_next_requests) <= 3
def test_headshot_event_log_writer_rotation_redaction_and_fail_open(tmp_path: Path) -> None:
    """Verify bounded rotation/trim, secret redaction, rendered cap, and fail-open behavior."""
    ddir = tmp_path / "fb_data"
    jwt_tok = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"

    # 1. Secret redaction + >_EVENT_RENDERED_MAX_BYTES rendered truncation + home path scrubbing
    big_rendered = (
        "[FrostByte Head-Shot Target Pack]\n"
        + ("A" * (headshot._EVENT_RENDERED_MAX_BYTES + 1000))
        + f"\nAuthorization: Basic dXNlcjpwYXNz\n{jwt_tok}"
    )
    rec = headshot.append_headshot_event(
        prompt=f"Check sk-ant-secret1234567890 and https://api.test/v1?token=myquerytok and {jwt_tok}",
        workspace=Path.home() / "projects" / "demo-repo",
        sid="sid-redact",
        injected=True,
        pack_hash="h_big",
        source="cbm",
        latency_ms=15.5,
        targets=[{"path": "src/a.py", "qualname": "fn", "start_line": 1, "end_line": 10, "excerpt": "RAW_CODE_MUST_BE_DROPPED"}],
        rendered=big_rendered,
        data_dir=ddir,
    )
    assert rec is not None
    assert "sk-ant-secret1234567890" not in rec["prompt_preview"]
    assert "myquerytok" not in rec["prompt_preview"]
    assert jwt_tok not in rec["prompt_preview"]
    assert rec["rendered_truncated"] is True
    assert len(rec["rendered"].encode("utf-8")) <= headshot._EVENT_RENDERED_MAX_BYTES
    assert "dXNlcjpwYXNz" not in rec["rendered"]
    assert "RAW_CODE_MUST_BE_DROPPED" not in json.dumps(rec)
    assert rec["workspace"] == "demo-repo"
    assert rec["workspace_path"].startswith("~/")

    # 2. Rotation/trim by max_events and max_bytes
    rot_dir = tmp_path / "rot_data"
    for i in range(12):
        headshot.append_headshot_event(
            prompt=f"event number {i}",
            workspace=tmp_path / "repo",
            sid=f"sid-{i}",
            injected=True,
            pack_hash=f"hash_{i}",
            source="cbm",
            latency_ms=10 + i,
            rendered=f"pack-{i}-" + ("x" * 200),
            ts=f"2026-12-30T10:00:{i:02d}Z",
            data_dir=rot_dir,
            max_events=5,
            max_bytes=50_000,
        )
    ev_path, _ = headshot.resolve_headshot_events_paths(rot_dir)
    kept_lines = [ln for ln in ev_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(kept_lines) == 5
    kept_hashes = [json.loads(ln)["pack_hash"] for ln in kept_lines]
    assert kept_hashes == ["hash_7", "hash_8", "hash_9", "hash_10", "hash_11"]

    # 3. Fail-open when data_dir points to an existing regular file instead of a directory
    bad_file = tmp_path / "not_a_dir"
    bad_file.write_text("blocker", encoding="utf-8")
    res_fail = headshot.append_headshot_event(
        prompt="fail open check",
        workspace=tmp_path,
        sid="sid-fail",
        injected=False,
        skipped_reason="disabled",
        data_dir=bad_file,
    )
    assert res_fail is None


def test_headshot_event_log_hook_emission_and_legacy_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify _resolve_pre_invocation_headshot writes headshot_events.jsonl and merges legacy auto_route."""
    from frostbyte import hook

    repo = tmp_path / "demo_repo"
    (repo / "src" / "app").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "app" / "billing.py").write_text(
        "def charge_invoice(amount: int) -> int:\n    return amount * 2\n",
        encoding="utf-8",
    )
    ddir = tmp_path / "fb_data"
    cdir = ddir / "collab"
    cdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_TIER2", "0")
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(ddir))

    # Trigger hook resolution on explicit file prompt
    rendered, telem, phash = hook._resolve_pre_invocation_headshot(
        prompt="Perbaiki fungsi charge_invoice di src/app/billing.py",
        ws_cwd=repo,
        rid="sid-hook-1",
        cdir=cdir,
        prev_board={},
        is_followup_msg=False,
        primary_goal_now="Perbaiki fungsi charge_invoice",
        prev_primary="",
        user_step="1",
        explicit_cwd=True,
        is_pytest=True,
        invocation_num=1,
        data_dir=ddir,
    )
    assert rendered
    assert phash
    assert telem["headshot_targets"] >= 1

    # Also trigger conversational skip
    r_skip, _, _ = hook._resolve_pre_invocation_headshot(
        prompt="oke lanjut",
        ws_cwd=repo,
        rid="sid-hook-2",
        cdir=cdir,
        prev_board={},
        is_followup_msg=False,
        primary_goal_now="oke lanjut",
        prev_primary="",
        user_step="1",
        explicit_cwd=True,
        is_pytest=True,
        invocation_num=2,
        data_dir=ddir,
    )
    assert r_skip == ""

    loaded = headshot.load_headshot_log(data_dir=ddir, collab_dir=cdir)
    assert loaded["ok"] is True
    assert loaded["summary"]["total_events"] == 2
    outcomes = {e["sid"]: e["outcome"] for e in loaded["events"]}
    assert outcomes["sid-hook-1"] == "injected_extracted"
    assert outcomes["sid-hook-2"] == "skipped"
    ev_inj = next(e for e in loaded["events"] if e["sid"] == "sid-hook-1")
    assert any(t["path"] == "src/app/billing.py" for t in ev_inj["targets"])
    assert ev_inj["rendered"]
    ev_skp = next(e for e in loaded["events"] if e["sid"] == "sid-hook-2")
    assert ev_skp["rendered"] == ""


def test_session_carryover_opt_in_continuation_vs_chat_and_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hardening regressions (a), (b), (e):
    - Chat/meta prompts in active session (even with cached prev_hs & git diff) -> 0 TARGETS [EXTRACTED] / skipped.
    - Explicit work continuations ('Next apa?', 'lanjut', 'kerjakan', 'fix yang tadi') -> session-aware targets.
    - New domain tasks ('fix login timeout error', 'perbaiki perhitungan billing invoice') do NOT match continuation.
    - Event log records skipped with 0 targets.
    """
    from frostbyte import collab_blackboard, hook, smart_router
    from frostbyte.config import Config

    for yes_prompt in (
        "Next apa?",
        "lanjut",
        "lanjutkan",
        "lanjut ke tahap berikutnya",
        "kerjakan",
        "fix yang tadi",
        "perbaiki",
        "perbaiki semua",
        "ya",
        "oke",
        "oke lanjut",
        "gas",
        "1 dan 2, kerjakan secara sempurna",
        "lanjutkan fix nomor 1",
    ):
        assert headshot.is_session_continuation_prompt(yes_prompt) is True, f"expected continuation: {yes_prompt!r}"

    for no_prompt in (
        "cek chat",
        "baca chat",
        "cek chat terbaru",
        "cek chaat terbaru",
        "kembali ke chat reviewer",
        "oke, biarkan begini saja. sekarang cek chaat terbaru",
        "oh iya ding, aman berarti. sekarang kembali ke chat reviewer",
        "yakiin headshoot sudah tepat sasaran dan efektif untuk AI ?",
        "oke, intinya apa yang kalian kembangkan",
        "kalau saya typo, auto correct kan ?",
        "perbaiki perhitungan billing invoice yang aneh",
        "fix login timeout error",
        "/compact",
    ):
        assert headshot.is_session_continuation_prompt(no_prompt) is False, f"expected non-continuation: {no_prompt!r}"

    repo = tmp_path / "repo_hardening_gate"
    (repo / "src" / "frostbyte").mkdir(parents=True)
    hs_file = repo / "src" / "frostbyte" / "headshot.py"
    hs_file.write_text(
        "def build_headshot_pack(prompt: str):\n    return {}\n",
        encoding="utf-8",
    )
    (repo / "Reviewer Chat.md").write_text("# Reviewer Chat\n", encoding="utf-8")
    _init_git_repo_for_headshot(repo)

    # Active working tree diff in headshot.py + Reviewer Chat.md
    hs_file.write_text(
        "def build_headshot_pack(prompt: str):\n    # edited in active session\n    return {'ok': True}\n",
        encoding="utf-8",
    )
    (repo / "Reviewer Chat.md").write_text("# Reviewer Chat\nnew reply\n", encoding="utf-8")

    ddir = tmp_path / "data_gate"
    cdir = tmp_path / "collab_gate"
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(ddir))
    monkeypatch.setenv("FROSTBYTE_COLLAB_DIR", str(cdir))
    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_TIER2", "0")
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(tmp_path / "no_cbm_gate"))
    cbm_bridge.invalidate_cbm_db_cache()

    # Seed an active session WITH a cached last_headshot_pack (tests hook can_reuse_prev guard too!)
    seed_pack = headshot.build_headshot_pack(
        "Audit build_headshot_pack di src/frostbyte/headshot.py",
        repo,
        auto_index_cbm=False,
    )
    assert seed_pack.targets
    git_act = headshot.collect_workspace_git_activity(repo)
    seed_rec = seed_pack.to_board_record(str(repo), headshot.normalize_prompt_hash("seed"))
    seed_rec["session_diff_sig"] = git_act["diff_sig"]
    collab_blackboard.update_blackboard(
        "sid-hardening",
        {
            "primary_goal": "Audit build_headshot_pack di src/frostbyte/headshot.py",
            "goal_summary": "Audit build_headshot_pack di src/frostbyte/headshot.py",
            "workspace_cwd": str(repo),
            "task_active": True,
            "last_headshot_pack": seed_rec,
        },
        base_dir=cdir,
    )

    cfg = Config.from_env()
    dec = {
        "route": "tools",
        "reason": "followup",
        "router_source": "heuristic",
        "router_ms": 1,
        "requires_post_review": False,
        "plan_prespin": False,
    }

    def _extract_msg(out: dict) -> str:
        return "\n".join(
            str((s.get("systemMessage") or {}).get("systemMessage") or "")
            for s in (out.get("injectSteps") or [])
        )

    with mock.patch.object(smart_router, "classify_prompt_hybrid", return_value=dec):
        # (a) Chat/meta prompts in active session MUST NOT reuse or carry over stale pack
        for idx, chat_prompt in enumerate(
            (
                "cek chat",
                "baca chat",
                "cek chaat terbaru",
                "kembali ke chat reviewer",
                "oke, biarkan begini saja. sekarang cek chaat terbaru",
            ),
            start=1,
        ):
            out = hook.handle_pre_invocation(
                {
                    "conversationId": "sid-hardening",
                    "workspacePath": str(repo),
                    "prompt": chat_prompt,
                    "userStepId": f"step-chat-{idx}",
                },
                config=cfg,
            )
            msg = _extract_msg(out)
            assert headshot.HEADSHOT_MARKER not in msg, f"unexpected injection for {chat_prompt!r}"
            assert "READ_NEXT" not in msg

        # Meta/opinion question -> MUST NOT swallow stale TARGETS [EXTRACTED]
        out_meta = hook.handle_pre_invocation(
            {
                "conversationId": "sid-hardening",
                "workspacePath": str(repo),
                "prompt": "yakiin headshoot sudah tepat sasaran dan efektif untuk AI ?",
                "userStepId": "step-meta-1",
            },
            config=cfg,
        )
        msg_meta = _extract_msg(out_meta)
        assert "TARGETS [EXTRACTED]" not in msg_meta

        # (b) Even with stale last_headshot_pack in blackboard, LLM-off MUST NOT carry over stale targets
        for idx, cont_prompt in enumerate(("Next apa?", "lanjut", "kerjakan", "fix yang tadi"), start=1):
            out_cont = hook.handle_pre_invocation(
                {
                    "conversationId": "sid-hardening",
                    "workspacePath": str(repo),
                    "prompt": cont_prompt,
                    "userStepId": f"step-cont-{idx}",
                },
                config=cfg,
            )
            msg_cont = _extract_msg(out_cont)
            assert headshot.HEADSHOT_MARKER not in msg_cont, f"stale carry-over leaked for {cont_prompt!r}"

    # (e) Event log recorded skipped events with 0 targets and action='skip'
    loaded = headshot.load_headshot_log(data_dir=ddir, collab_dir=cdir)
    chat_events = [
        e for e in loaded["events"]
        if e.get("sid") == "sid-hardening" and e.get("prompt_preview", "").startswith(("cek chat", "baca chat", "cek chaat", "kembali ke chat"))
    ]
    assert len(chat_events) >= 4
    for ev in chat_events:
        assert ev["outcome"] == "skipped"
        assert ev["action"] == "skip"
        assert ev["targets"] == []
        assert ev["rendered"] == ""
def test_nested_private_test_helper_excluded_and_impl_prioritized_in_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hardening regressions (c) and (d):
    - Nested private helpers in test files (e.g. test_engine_flow._fake_helper) NEVER enter TARGETS [EXTRACTED].
    - Top-level test function is preserved when test file is explicitly referenced.
    - Session carry-over prioritizes src/ implementation files in TARGETS and routes modified tests to TESTS/VERIFY.
    """
    repo = tmp_path / "repo_nested_helper"
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    impl_file = repo / "src" / "app" / "engine.py"
    test_file = repo / "tests" / "test_engine.py"
    extra_test = repo / "tests" / "test_extra.py"

    impl_file.write_text(
        "def compute_score(val: int) -> int:\n    return val + 1\n",
        encoding="utf-8",
    )
    test_file.write_text(
        "def test_engine_flow():\n"
        "    def _fake_helper(x):\n"
        "        return x + 1\n"
        "    assert _fake_helper(1) == 2\n",
        encoding="utf-8",
    )
    extra_test.write_text(
        "def test_extra_case():\n    assert True\n",
        encoding="utf-8",
    )
    _init_git_repo_for_headshot(repo)

    # Modify both impl and test files (editing inside _fake_helper in test_engine.py!)
    impl_file.write_text(
        "def compute_score(val: int) -> int:\n    # updated impl\n    return val + 2\n",
        encoding="utf-8",
    )
    test_file.write_text(
        "def test_engine_flow():\n"
        "    def _fake_helper(x):\n"
        "        # edited inside nested private helper\n"
        "        return x + 2\n"
        "    assert _fake_helper(1) == 3\n",
        encoding="utf-8",
    )
    extra_test.write_text(
        "def test_extra_case():\n    # edited extra test\n    assert 1 == 1\n",
        encoding="utf-8",
    )

    db_dir = tmp_path / "cbm_db_nested"
    _create_fake_cbm_db(
        db_dir,
        repo,
        nodes=[
            (1, "compute_score", "src.app.engine.compute_score", "Function", "src/app/engine.py", 1, 3),
            (2, "test_engine_flow", "tests.test_engine.test_engine_flow", "Function", "tests/test_engine.py", 1, 5),
            (3, "_fake_helper", "tests.test_engine.test_engine_flow._fake_helper", "Function", "tests/test_engine.py", 2, 4),
        ],
    )
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(db_dir))
    cbm_bridge.invalidate_cbm_db_cache()

    # (c) Explicit reference to line inside _fake_helper resolves to top-level test_engine_flow, NEVER ._fake_helper
    pack_explicit = headshot.build_headshot_pack(
        "Periksa tests/test_engine.py:3 dan src/app/engine.py",
        repo,
        auto_index_cbm=False,
    )
    assert pack_explicit.targets
    assert all("._" not in str(t.get("qualname") or "") for t in pack_explicit.targets)
    test_targets = [t for t in pack_explicit.targets if t["path"] == "tests/test_engine.py"]
    assert test_targets
    assert test_targets[0]["qualname"] == "test_engine_flow"
    assert any(t["path"] == "src/app/engine.py" for t in pack_explicit.targets)
    # (d) Step-2 LLM router on ('kerjakan') with active diff in impl + tests:
    # impl file occupies TARGETS; test files route to TESTS/VERIFY and ._fake_helper is strictly rejected!
    git_act = headshot.collect_workspace_git_activity(repo)
    pack_sess = headshot.build_headshot_pack(
        "kerjakan",
        repo,
        auto_index_cbm=False,
        session_context={
            "sid": "sid-nested",
            "recent_turns": [
                {"role": "assistant", "text": "Rencana: perbarui compute_score di src/app/engine.py lalu jalankan tests/test_engine.py."}
            ],
            "modified_files": git_act["modified_files"],
            "diff_hunks": git_act["diff_hunks"],
            "diff_sig": git_act["diff_sig"],
        },
        tier2_caller=lambda _p, **_kw: {
            "action": "read",
            "targets": [
                {"path": "tests/test_engine.py", "symbol": "test_engine_flow._fake_helper", "mode": "symbol"},
                {"path": "tests/test_engine.py", "symbol": "test_engine_flow", "mode": "symbol"},
                {"path": "src/app/engine.py", "symbol": "compute_score", "mode": "symbol"},
            ],
            "reason": "implement plan in engine.py",
        },
        tier2_cache_dir=tmp_path / "cache_nested",
    )
    assert pack_sess.targets
    assert any(t["path"] == "src/app/engine.py" and t["qualname"] == "compute_score" for t in pack_sess.targets)
    assert all(not t["path"].startswith("tests/") for t in pack_sess.targets)
    assert all("._" not in str(t.get("qualname") or "") for t in pack_sess.targets)
    test_paths = [t["path"] for t in pack_sess.tests]
    assert "tests/test_engine.py" in test_paths
    assert "tests/test_engine.py" in pack_sess.verify_cmd


def test_headshot_3step_continuation_plan_vs_opinion_and_cek_chat_tail_and_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reviewer 3 & 4 mandatory tests:
    - 'kerjakan' with recent assistant plan from transcript -> concrete src/ target, NO .md leak, NO stale pack.
    - 'lanjut' after pure discussion/opinion -> action='skip' + reason in headshot_events.jsonl.
    - 'cek chat' with Reviewer Chat.md -> 1 target mode='tail' (60..100 lines), READ_NEXT range valid.
    - 'cek chat' when Reviewer Chat.md absent/empty -> action='skip', 0 targets.
    - Pure discussion -> action='skip' + reason logged.
    """
    from frostbyte import collab_blackboard, hook, smart_router
    from frostbyte.config import Config

    repo = tmp_path / "repo_3step"
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "app" / "router.py").write_text(
        "def route_request(req: dict) -> str:\n    return str(req.get('kind', 'default'))\n",
        encoding="utf-8",
    )
    (repo / "src" / "app" / "stale_old.py").write_text(
        "def old_stale_fn() -> int:\n    return 0\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_router.py").write_text("def test_route():\n    assert True\n", encoding="utf-8")
    chat_lines = [f"line {i}: diskusi reviewer" for i in range(1, 141)]
    (repo / "Reviewer Chat.md").write_text("\n".join(chat_lines) + "\n", encoding="utf-8")
    (repo / "NOTES.md").write_text("# Unrelated notes\nhello\n", encoding="utf-8")
    _init_git_repo_for_headshot(repo)

    ddir = tmp_path / "data_3s"
    cdir = tmp_path / "collab_3s"
    mdir = ddir / "mitm"
    mdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(ddir))
    monkeypatch.setenv("FROSTBYTE_COLLAB_DIR", str(cdir))
    monkeypatch.setenv("FROSTBYTE_MITM_DIR", str(mdir))
    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_LLM", "1")
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(tmp_path / "no_cbm_3s"))
    cbm_bridge.invalidate_cbm_db_cache()

    # Seed a STALE last_headshot_pack pointing to stale_old.py (must NEVER leak!)
    seed_pack = headshot.build_headshot_pack("Audit src/app/stale_old.py old_stale_fn", repo, auto_index_cbm=False)
    collab_blackboard.update_blackboard(
        "sid-3step",
        {
            "primary_goal": "Audit stale_old.py",
            "workspace_cwd": str(repo),
            "last_headshot_pack": seed_pack.to_board_record(str(repo), headshot.normalize_prompt_hash("seed")),
        },
        base_dir=cdir,
    )

    tr_path = tmp_path / "transcript.jsonl"
    tr_entries = [
        {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>rencanakan perbaikan router</USER_REQUEST>"},
        {"step_index": 2, "source": "MODEL", "type": "GENERIC", "content": "HUGE TOOL DUMP SHOULD BE IGNORED"},
        {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Rencana: perbarui route_request di src/app/router.py untuk validasi input."},
        {"step_index": 4, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>kerjakan</USER_REQUEST>"},
    ]
    tr_path.write_text("\n".join(json.dumps(e) for e in tr_entries) + "\n", encoding="utf-8")

    captured_prompts: list[str] = []

    def _plan_llm(prompt_txt: str, **_kw: object) -> dict[str, object]:
        captured_prompts.append(prompt_txt)
        return {
            "action": "read",
            "targets": [
                {"path": "NOTES.md", "symbol": "", "mode": "lines", "start_line": 1, "end_line": 2},
                {"path": "src/app/router.py", "symbol": "route_request", "mode": "symbol"},
            ],
            "reason": "execute planned edit on route_request",
        }

    cfg = Config.from_env()
    dec = {"route": "tools", "reason": "test", "router_source": "heuristic", "router_ms": 1, "requires_post_review": False, "plan_prespin": False}
    with mock.patch.object(smart_router, "classify_prompt_hybrid", return_value=dec), mock.patch.object(
        smart_router, "call_helper_llm_json", side_effect=_plan_llm
    ):
        out_k = hook.handle_pre_invocation(
            {
                "conversationId": "sid-3step",
                "workspacePath": str(repo),
                "prompt": "kerjakan",
                "userStepId": "4",
                "transcriptPath": str(tr_path),
            },
            config=cfg,
        )
    msg_k = "\n".join(str((s.get("systemMessage") or {}).get("systemMessage") or "") for s in (out_k.get("injectSteps") or []))
    assert "src/app/router.py::route_request" in msg_k
    assert "stale_old.py" not in msg_k
    assert "NOTES.md" not in msg_k
    assert "fb_read_slices(requests=" in msg_k
    # Even concrete historical proposals require semantic routing, not implicit approval.
    assert captured_prompts
    assert "route_request" in captured_prompts[0]

    # Conceptual plan (no explicit path/symbol in recent turns) -> falls through to Step 2 LLM Router
    tr_concept = tmp_path / "transcript_concept.jsonl"
    tr_concept.write_text(
        "\n".join(
            json.dumps(e)
            for e in [
                {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>tolong perbaiki validasi input di router</USER_REQUEST>"},
                {"step_index": 2, "source": "MODEL", "type": "GENERIC", "content": "HUGE TOOL DUMP " * 200},
                {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Rencana: tambahkan validasi input ketat pada jalur routing utama."},
                {"step_index": 4, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>kerjakan</USER_REQUEST>"},
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    with mock.patch.object(smart_router, "classify_prompt_hybrid", return_value=dec), mock.patch.object(
        smart_router, "call_helper_llm_json", side_effect=_plan_llm
    ):
        out_c = hook.handle_pre_invocation(
            {
                "conversationId": "sid-3step-concept",
                "workspacePath": str(repo),
                "prompt": "kerjakan",
                "userStepId": "4",
                "transcriptPath": str(tr_concept),
            },
            config=cfg,
        )
    msg_c = "\n".join(str((s.get("systemMessage") or {}).get("systemMessage") or "") for s in (out_c.get("injectSteps") or []))
    assert "src/app/router.py::route_request" in msg_c
    assert "NOTES.md" not in msg_c
    assert captured_prompts
    p0 = next(p for p in captured_prompts if "validasi input ketat pada jalur routing utama" in p)
    assert p0.index("USER_PROMPT:") < p0.index("RECENT_TURNS:") < p0.index("REPO_MANIFEST:") < p0.index("ACTIVE_DIFF:")
    assert "HUGE TOOL DUMP" not in p0
    assert "validasi input ketat pada jalur routing utama" in p0
    tr_opinion = tmp_path / "transcript_opinion.jsonl"
    tr_opinion.write_text(
        "\n".join(
            json.dumps(e)
            for e in [
                {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>menurutmu arsitektur ini bagus?</USER_REQUEST>"},
                {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Secara konseptual bagus karena sederhana."},
                {"step_index": 3, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>lanjut</USER_REQUEST>"},
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    with mock.patch.object(smart_router, "classify_prompt_hybrid", return_value=dec), mock.patch.object(
        smart_router,
        "call_helper_llm_json",
        return_value={"action": "skip", "targets": [], "reason": "last turn was opinion discussion without concrete plan"},
    ):
        out_op = hook.handle_pre_invocation(
            {
                "conversationId": "sid-opinion",
                "workspacePath": str(repo),
                "prompt": "lanjut",
                "userStepId": "3",
                "transcriptPath": str(tr_opinion),
            },
            config=cfg,
        )
    msg_op = "\n".join(str((s.get("systemMessage") or {}).get("systemMessage") or "") for s in (out_op.get("injectSteps") or []))
    assert headshot.HEADSHOT_MARKER not in msg_op
    loaded_op = headshot.load_headshot_log(data_dir=ddir, collab_dir=cdir)
    ev_op = next(e for e in loaded_op["events"] if e.get("sid") == "sid-opinion")
    assert ev_op["action"] == "skip"
    assert "opinion" in ev_op["reason"]

    pack_chat = headshot.build_headshot_pack(
        "cek chat",
        repo,
        auto_index_cbm=False,
        tier2_caller=lambda p_txt, **_kw: {
            "action": "read",
            "targets": [{"path": "Reviewer Chat.md", "symbol": "", "mode": "tail", "reason": "read latest chat"}],
            "reason": "user asked to check chat",
        }
        if "Reviewer Chat.md (140 lines)" in p_txt
        else {"action": "skip", "targets": [], "reason": "chat file missing"},
        tier2_cache_dir=tmp_path / "cache_chat_tail",
    )
    assert len(pack_chat.targets) == 1
    t_chat = pack_chat.targets[0]
    assert t_chat["path"] == "Reviewer Chat.md"
    assert t_chat["mode"] == "tail"
    assert t_chat["end_line"] == 140
    assert 60 <= (t_chat["end_line"] - t_chat["start_line"] + 1) <= 100
    assert pack_chat.read_next_requests == [
        {"path": "Reviewer Chat.md", "start_line": t_chat["start_line"], "end_line": 140}
    ]
    assert pack_chat.tests == []

    (repo / "Reviewer Chat.md").write_text("   \n\n", encoding="utf-8")
    pack_empty_chat = headshot.build_headshot_pack(
        "cek chat",
        repo,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_kw: {
            "action": "read",
            "targets": [{"path": "Reviewer Chat.md", "symbol": "", "mode": "tail"}],
            "reason": "attempt tail on empty file",
        },
        tier2_cache_dir=tmp_path / "cache_chat_empty",
    )
    assert pack_empty_chat.targets == []
    assert pack_empty_chat.rendered == ""
    (repo / "Reviewer Chat.md").unlink()
    pack_absent_chat = headshot.build_headshot_pack(
        "cek chat",
        repo,
        auto_index_cbm=False,
        tier2_caller=lambda p_txt, **_kw: {
            "action": "skip",
            "targets": [],
            "reason": "Reviewer Chat.md not in manifest",
        }
        if "Reviewer Chat.md" not in p_txt
        else {"action": "read", "targets": [{"path": "Reviewer Chat.md", "mode": "tail"}]},
        tier2_cache_dir=tmp_path / "cache_chat_absent",
    )
    assert pack_absent_chat.targets == []
    assert pack_absent_chat.rendered == ""


def test_headshot_byom_selector_config_env_fallback_provider_down_and_plaintext_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reviewer 3 & 4 mandatory BYOM + resilience + security tests."""
    import threading
    import urllib.error
    import urllib.request
    from frostbyte.byom.config import BYOMConfig, BYOMModelConfig, BYOMProviderConfig, save_byom_config
    from frostbyte.config import Config
    from frostbyte.dashboard import ThreadingHTTPServer, make_handler

    repo = _make_sample_repo(tmp_path)
    (repo / ".env").write_text("OPENAI_API_KEY=sk-live-secret-999999999999\n", encoding="utf-8")
    ddir = tmp_path / "fb_byom_data"
    mdir = ddir / "mitm"
    mdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(ddir))
    monkeypatch.setenv("FROSTBYTE_MITM_DIR", str(mdir))
    monkeypatch.delenv("FROSTBYTE_HEADSHOT_MODEL", raising=False)
    monkeypatch.delenv("FROSTBYTE_HEADSHOT_TIER2_MODEL", raising=False)

    bcfg = BYOMConfig(
        enabled=True,
        host="127.0.0.1",
        port=19876,
        providers=[
            BYOMProviderConfig(
                id="openrouter",
                name="OpenRouter",
                dialect="openai-compatible",
                base_url="https://openrouter.ai/api/v1",
                enabled=True,
                models=[
                    BYOMModelConfig(id="deepseek/deepseek-chat", name="DeepSeek Chat", enabled=True),
                    BYOMModelConfig(id="qwen/qwen-2.5:free", name="Qwen Free", enabled=True),
                ],
            )
        ],
    )
    save_byom_config(bcfg, mdir)

    cfg = Config.from_env()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, mitm_dir=mdir, mitm_port=59999))
    port = srv.server_port
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base_url}/api/headshot/config", timeout=3) as r:
            get1 = json.loads(r.read().decode("utf-8"))
        assert get1["ok"] is True
        assert get1["ref"] == f"native:{headshot.HEADSHOT_DEFAULT_MODEL}"
        refs = [item["ref"] for item in get1["catalog"]]
        assert "openrouter:deepseek/deepseek-chat" in refs
        assert "openrouter:qwen/qwen-2.5:free" in refs

        req_save = urllib.request.Request(
            f"{base_url}/api/headshot/config",
            data=json.dumps({"ref": "openrouter:qwen/qwen-2.5:free"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_save, timeout=3) as r:
            post_ok = json.loads(r.read().decode("utf-8"))
        assert post_ok["ok"] is True
        assert post_ok["provider"] == "openrouter"
        assert post_ok["model"] == "qwen/qwen-2.5:free"
        assert (ddir / "config.json").is_file()
        assert not (mdir / "shaping_config.json").exists()

        req_bad = urllib.request.Request(
            f"{base_url}/api/headshot/config",
            data=json.dumps({"ref": "openrouter:nonexistent-model"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_bad, timeout=3)
        assert exc_info.value.code == 400
    finally:
        srv.shutdown()
        srv.server_close()

    pack_down = headshot.build_headshot_pack(
        "kenapa perhitungan billing invoice terasa aneh?",
        repo,
        auto_index_cbm=False,
        mitm_dir=mdir,
        tier2_cache_dir=ddir,
        enable_tier2=True,
        tier2_timeout_sec=0.5,
    )
    assert pack_down.targets == [] and pack_down.candidates == []
    assert pack_down.rendered == ""
    assert pack_down.inferred_telemetry.get("tier2_status") in {"byom_unavailable", "timeout"}
    assert pack_down.inferred_telemetry.get("tier2_provider") == "openrouter"
    assert pack_down.inferred_telemetry.get("tier2_model") == "qwen/qwen-2.5:free"

    save_byom_config(BYOMConfig(enabled=True, host="127.0.0.1", port=19876, providers=[]), mdir)
    resolved_fb = headshot.resolve_headshot_model_config(data_dir=ddir, mitm_dir=mdir)
    assert resolved_fb["provider"] == "native"
    assert resolved_fb["model"] == headshot.HEADSHOT_DEFAULT_MODEL
    assert resolved_fb["fallback_reason"] == "model_missing"

    save_byom_config(bcfg, mdir)
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_MODEL", "openrouter:deepseek/deepseek-chat")
    resolved_env = headshot.resolve_headshot_model_config(data_dir=ddir, mitm_dir=mdir)
    assert resolved_env["source"] == "env"
    assert resolved_env["provider"] == "openrouter"
    assert resolved_env["model"] == "deepseek/deepseek-chat"
    monkeypatch.delenv("FROSTBYTE_HEADSHOT_MODEL", raising=False)

    attempt = 0
    seen_retry_prompts: list[str] = []

    def _schema_fail_then_prose(p_txt: str, **kw: object) -> Any:
        nonlocal attempt
        attempt += 1
        seen_retry_prompts.append(p_txt)
        if attempt == 1:
            err_o = kw.get("error_out")
            if isinstance(err_o, dict):
                err_o["error"] = "http_400"
            return None
        return {
            "text": 'Here is the JSON:\n```json\n{"action":"read","targets":[{"path":"src/app/billing.py","symbol":"charge_invoice","mode":"symbol"}],"reason":"billing"}\n```'
        }

    pack_retry = headshot.build_headshot_pack(
        "kenapa tagihan dengan sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456 gagal?",
        repo,
        auto_index_cbm=False,
        mitm_dir=mdir,
        tier2_cache_dir=tmp_path / "cache_retry",
        tier2_caller=_schema_fail_then_prose,
    )
    assert attempt == 2
    assert len(pack_retry.targets) == 1
    assert pack_retry.targets[0]["path"] == "src/app/billing.py"
    assert "plain_text_retry" in str(pack_retry.inferred_telemetry.get("tier2_fallback_reason") or "")
    assert "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456" not in seen_retry_prompts[0]
    assert ".env" not in seen_retry_prompts[0]
    assert "<UNTRUSTED_DATA>" in seen_retry_prompts[0]


def test_headshot_dense_tail_byte_budget_and_long_assistant_plan_tail(
    tmp_path: Path,
) -> None:
    """Dense markdown tail shrinks to <=5KB so 1 fb_read_slices call fits without [PARTIAL],
    and long assistant replies preserve their trailing plan for 'kerjakan' continuation."""
    from frostbyte import hook

    repo = tmp_path / "repo_dense"
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "src" / "app" / "worker.py").write_text(
        "def wake_worker() -> bool:\n    return True\n",
        encoding="utf-8",
    )
    # 120 lines x ~260 bytes/line (~31 KB total; last 80 lines would be ~21 KB > 6 KB fb_read_slices cap)
    dense_lines = [f"L{i:03d}: " + ("diskusi_panjang_" * 15) for i in range(1, 121)]
    (repo / "Reviewer Chat.md").write_text("\n".join(dense_lines) + "\n", encoding="utf-8")

    pack_dense = headshot.build_headshot_pack(
        "cek chat",
        repo,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_kw: {
            "action": "read",
            "targets": [{"path": "Reviewer Chat.md", "symbol": "", "mode": "tail"}],
            "reason": "read latest chat",
        },
        tier2_cache_dir=tmp_path / "cache_dense",
    )
    assert len(pack_dense.targets) == 1
    t = pack_dense.targets[0]
    assert t["end_line"] == 120
    # Must shrink below 80 lines to fit safely under 6 KB, while respecting >= 20 line floor
    span = t["end_line"] - t["start_line"] + 1
    assert 20 <= span < 60
    sliced_bytes = sum(
        len(dense_lines[i - 1].encode("utf-8")) + 8
        for i in range(t["start_line"], t["end_line"] + 1)
    )
    assert sliced_bytes <= 5600
    assert "JANGAN baca mulai L1" in pack_dense.rendered

    # Long assistant reply with concrete plan in its tail + repeated duplicate user prompt
    tr_path = tmp_path / "tr_long_plan.jsonl"
    long_reply = (
        "Ringkasan pembuka: " + ("evaluasi panjang " * 45)
        + "\nRencana aksi konkret: 1) perbaiki wake_worker di src/app/worker.py, 2) jalankan verifikasi."
    )
    entries = [
        {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>baca chat</USER_REQUEST>"},
        {"step_index": 2, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>baca chat</USER_REQUEST>"},
        {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": long_reply},
        {"step_index": 4, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>kerjakan</USER_REQUEST>"},
    ]
    tr_path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    turns = hook._extract_recent_transcript_turns(
        str(tr_path), current_user_step="4", current_prompt="kerjakan", max_turns=4
    )
    # Duplicate 'baca chat' collapsed, current 'kerjakan' excluded, trailing plan preserved
    assert [x["role"] for x in turns] == ["user", "assistant"]
    assert "wake_worker di src/app/worker.py" in turns[1]["text"]
    block, _ = headshot._build_recent_turns_block({"recent_turns": turns})
    assert "wake_worker di src/app/worker.py" in block


def test_long_plan_middle_preservation_and_deterministic_recent_plan_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reviewer 3 & 4: long assistant plan (>980 chars, key file/line refs in middle) is preserved and
    resolved deterministically in 0 LLM calls on continuation prompts without leaking across sids."""
    from frostbyte import hook

    repo = tmp_path / "repo_long_plan"
    (repo / "src" / "byom" / "translators").mkdir(parents=True)
    (repo / "src" / "byom" / "translators" / "_protocol.py").write_text(
        "\n".join(
            [
                "class UpstreamProtocolError(Exception):",
                "    pass",
                "",
                "class UpstreamStreamError(UpstreamProtocolError):",
                "    def __init__(self, status_code: int, code: str) -> None:",
                "        self.status_code = status_code",
                "        self.code = code",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (repo / "src" / "byom" / "gateway.py").write_text(
        "\n".join(
            [
                "def make_byom_handler(cfg):",
                "    def handle_request(body):",
                "        return {'ok': True, 'body': body}",
                "    return handle_request",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    long_plan = (
        "Analisis pembuka panjang: " + ("penjelasan latar belakang sistem " * 35)
        + "\n### Langkah Perbaikan Inti\n"
        + "- Tambah subclass error di `src/byom/translators/_protocol.py:4-7` (`UpstreamStreamError`).\n"
        + "- Update retry & failover loop di `src/byom/gateway.py::make_byom_handler`.\n"
        + "\nPenutup panjang: " + ("catatan verifikasi dan fallback tambahan " * 35)
    )
    assert len(long_plan) > 2000

    # 1. compress_long_turn_text MUST keep middle file/symbol refs intact (no 340+620 middle drop)
    compressed = headshot.compress_long_turn_text(long_plan, role="ASSISTANT", max_chars=1800)
    assert "src/byom/translators/_protocol.py:4-7" in compressed
    assert "src/byom/gateway.py::make_byom_handler" in compressed

    # 2. _extract_recent_transcript_turns preserves the middle plan refs too
    tr_path = tmp_path / "tr_mid_plan.jsonl"
    tr_path.write_text(
        "\n".join(
            json.dumps(e)
            for e in [
                {"step_index": 1, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>kenapa BYOM unavailable?</USER_REQUEST>"},
                {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": long_plan},
                {"step_index": 3, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>ya kerjakan semuanya</USER_REQUEST>"},
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    turns = hook._extract_recent_transcript_turns(str(tr_path), current_user_step="3", current_prompt="ya kerjakan semuanya", max_turns=4)
    assert len(turns) == 2
    assert "src/byom/translators/_protocol.py:4-7" in turns[1]["text"]

    # 3. Historical targets reach the semantic router; its abstention must win.
    llm_called = False

    def _fail_if_called(*_a: object, **_kw: object) -> dict[str, object]:
        nonlocal llm_called
        llm_called = True
        return {"action": "skip", "targets": []}

    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    pack = headshot.build_headshot_pack(
        "ya kerjakan. dan pastikan semua fitur masuk.",
        repo,
        sid="sid-long-1",
        explicit_workspace=True,
        auto_index_cbm=False,
        session_context={"sid": "sid-long-1", "recent_turns": turns},
        tier2_caller=_fail_if_called,
        tier2_cache_dir=tmp_path / "cache_long",
    )
    assert llm_called is True
    assert pack.inferred_telemetry.get("mode") == "llm_router"
    assert not pack.targets
    assert pack.inferred_telemetry.get("tier2_status") == "skipped_by_llm"

    # 4. Different sid MUST NOT leak targets from sid-long-1
    pack_other = headshot.build_headshot_pack(
        "ya kerjakan",
        repo,
        sid="sid-other-2",
        explicit_workspace=True,
        auto_index_cbm=False,
        session_context={"sid": "sid-long-1", "recent_turns": turns},
        enable_tier2=False,
    )
    assert not pack_other.targets


def test_cbm_manifest_exposes_key_entry_points_and_docs_not_single_decoys() -> None:
    """Reviewer 3 (a): manifest must emit 2-3 key symbols + 1-line doc per module (not 1 decoy symbol)."""
    from frostbyte import cbm_bridge

    repo_root = Path(__file__).resolve().parents[1]
    if cbm_bridge.find_cbm_db(repo_root) is None:
        pytest.skip("CBM DB not indexed on this machine")

    m_txt, _ = headshot._build_stable_repo_manifest(repo_root, [])
    assert m_txt
    by_mod = {}
    for ln in m_txt.splitlines():
        if ln.startswith("- src/frostbyte/") and ":" in ln:
            mod, rest = ln[2:].split(":", 1)
            by_mod[mod.strip()] = rest.strip()

    assert "src/frostbyte/byom/optimizer.py" in by_mod
    assert "optimize" in by_mod["src/frostbyte/byom/optimizer.py"]
    assert "total_saved_chars" not in by_mod["src/frostbyte/byom/optimizer.py"]

    assert "src/frostbyte/mitm_pipeline.py" in by_mod
    assert "_apply_prompt_improve_supplement" in by_mod["src/frostbyte/mitm_pipeline.py"]

    assert "src/frostbyte/prompt_improve.py" in by_mod
    assert "call_prompt_polish_helper" in by_mod["src/frostbyte/prompt_improve.py"]

    assert "src/frostbyte/headshot.py" in by_mod
    assert "build_headshot_pack" in by_mod["src/frostbyte/headshot.py"]
    assert "has_content" not in by_mod["src/frostbyte/headshot.py"]

    assert "src/frostbyte/byom/gateway.py" in by_mod
    assert "detect_local_runtimes" not in by_mod["src/frostbyte/byom/gateway.py"]


def test_router_search_first_and_hard_wall_clock_deadline(tmp_path: Path) -> None:
    """Reviewer 3 (c)+(d) & Reviewer 4 #4: action='search' abstains cleanly without decoy targets,
    and hard wall-clock deadline aborts hung LLM calls promptly."""
    import time as _time

    repo = tmp_path / "repo_router"
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "src" / "app" / "core.py").write_text("def run_core():\n    return 1\n", encoding="utf-8")

    # 1. action='search' returns 0 targets, logs action='search' + search_queries, and caches cleanly
    calls = 0

    def _search_caller(_p: str, **_kw: object) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {
            "action": "search",
            "targets": [],
            "search_queries": ["byom optimizer", "prompt polish"],
            "reason": "broad cross-module architecture task",
        }

    pack_s = headshot.build_headshot_pack(
        "usahakan semua modul mendapatkan arsitektur plugin lintas subsistem",
        repo,
        sid="sid-search-1",
        explicit_workspace=True,
        auto_index_cbm=False,
        tier2_caller=_search_caller,
        tier2_cache_dir=tmp_path / "cache_search",
    )
    assert pack_s.has_content is True
    assert pack_s.targets == []
    assert "No verified targets yet" in pack_s.rendered
    assert "byom optimizer" in pack_s.rendered
    assert pack_s.inferred_telemetry.get("tier2_action") == "search"
    assert pack_s.inferred_telemetry.get("tier2_status") == "search_first"
    assert pack_s.inferred_telemetry.get("tier2_search_queries") == ["byom optimizer", "prompt polish"]
    assert calls == 1

    # Cache hit on same prompt preserves search_first and search plan without calling LLM again
    pack_s2 = headshot.build_headshot_pack(
        "usahakan semua modul mendapatkan arsitektur plugin lintas subsistem",
        repo,
        sid="sid-search-1",
        explicit_workspace=True,
        auto_index_cbm=False,
        tier2_caller=_search_caller,
        tier2_cache_dir=tmp_path / "cache_search",
    )
    assert calls == 1
    assert pack_s2.has_content is True
    assert pack_s2.targets == []
    assert "No verified targets yet" in pack_s2.rendered
    assert pack_s2.inferred_telemetry.get("tier2_status") == "cache_hit_search"
    assert pack_s2.inferred_telemetry.get("tier2_action") == "search"
    # 2. Hard wall-clock deadline aborts a blocked/hung caller within budget (never waiting 5s!)
    import threading as _threading

    release_evt = _threading.Event()

    def _hung_caller(_p: str, **_kw: object) -> dict[str, object]:
        release_evt.wait(timeout=5.0)
        return {"action": "read", "targets": [{"path": "src/app/core.py", "symbol": "run_core", "mode": "symbol"}]}

    t0 = _time.perf_counter()
    try:
        pack_to = headshot.build_headshot_pack(
            "kenapa worker arsitektur ini lambat sekali?",
            repo,
            sid="sid-timeout-1",
            explicit_workspace=True,
            auto_index_cbm=False,
            tier2_timeout_sec=0.35,
            tier2_caller=_hung_caller,
            tier2_cache_dir=tmp_path / "cache_timeout",
        )
    finally:
        release_evt.set()
    elapsed = _time.perf_counter() - t0
    assert elapsed < 1.2, f"hard deadline breached: took {elapsed:.2f}s for 0.35s timeout"
    assert not pack_to.has_content
    assert pack_to.inferred_telemetry.get("tier2_status") == "timeout"
    assert pack_to.skipped_reason == "llm_timeout"

def test_normalized_target_set_dedupe_and_pack_used_miss_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reviewer 3 (d)+B.4 & Reviewer 4 #4: order-invariant target-set signature dedupes reordered
    mid-task refreshes, and pack_used/MISS telemetry joins cleanly onto Head-Shot Log events."""
    from frostbyte import hook

    # 1. Order-invariant signature
    t_a = {"path": "src/a.py", "qualname": "func_a", "start_line": 1, "end_line": 10}
    t_b = {"path": "src/b.py", "qualname": "func_b", "start_line": 5, "end_line": 20}
    sig_ab = headshot.compute_target_set_signature([t_a, t_b])
    sig_ba = headshot.compute_target_set_signature([t_b, t_a])
    assert sig_ab and sig_ab == sig_ba

    # 2. Normalized target-set dedupe blocks reordered mid_task_refresh
    repo = tmp_path / "repo_usage"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "alpha.py").write_text("def func_a():\n    return 1\n", encoding="utf-8")
    (repo / "src" / "beta.py").write_text("def func_b():\n    return 2\n", encoding="utf-8")
    (repo / "src" / "other.py").write_text("def func_other():\n    return 3\n", encoding="utf-8")

    ddir = tmp_path / "fb_data"
    cdir = ddir / "collab"
    cdir.mkdir(parents=True)
    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_TIER2", "0")
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(ddir))

    r1, _, ph1 = hook._resolve_pre_invocation_headshot(
        prompt="Periksa func_a di src/alpha.py dan func_b di src/beta.py",
        ws_cwd=repo,
        rid="sid-used-1",
        cdir=cdir,
        prev_board={},
        is_followup_msg=False,
        primary_goal_now="Periksa func_a",
        prev_primary="",
        user_step="10",
        explicit_cwd=True,
        is_pytest=True,
        invocation_num=0,
        data_dir=ddir,
    )
    assert r1 and ph1

    # Re-running mid_task_refresh with reversed prompt order -> deduped via target_set_sig!
    r_dup, t_dup, _ = hook._resolve_pre_invocation_headshot(
        prompt="Periksa func_b di src/beta.py dan func_a di src/alpha.py",
        ws_cwd=repo,
        rid="sid-used-1",
        cdir=cdir,
        prev_board={},  # even with stale prev_board, live blackboard re-read catches it!
        is_followup_msg=True,
        primary_goal_now="Periksa func_a",
        prev_primary="Periksa func_a",
        user_step="10",
        explicit_cwd=True,
        is_pytest=True,
        mid_task_refresh=True,
        invocation_num=2,
        data_dir=ddir,
    )
    assert r_dup == ""
    assert t_dup["headshot_skipped_reason"] == "already_injected"

    # 3. Tool call reading src/alpha.py marks sid-used-1 pack as USED
    res_u = headshot.observe_headshot_tool_usage(
        sid="sid-used-1",
        tool_name="fb_read_slices",
        args={"requests": [{"path": "src/alpha.py", "symbol": "func_a"}]},
        data_dir=ddir,
    )
    assert res_u is not None and res_u["pack_used"] is True

    # 4. Second session where AI ignores pack for 4 tool calls -> marked MISS
    r2, _, ph2 = hook._resolve_pre_invocation_headshot(
        prompt="Periksa func_a di src/alpha.py",
        ws_cwd=repo,
        rid="sid-miss-2",
        cdir=cdir,
        prev_board={},
        is_followup_msg=False,
        primary_goal_now="Periksa func_a",
        prev_primary="",
        user_step="1",
        explicit_cwd=True,
        is_pytest=True,
        invocation_num=0,
        data_dir=ddir,
    )
    assert r2 and ph2
    for idx in range(4):
        obs = headshot.observe_headshot_tool_usage(
            sid="sid-miss-2",
            tool_name="fb_read_slices",
            args={"requests": [{"path": "src/other.py", "start_line": 1, "end_line": 5}]},
            data_dir=ddir,
        )
        if idx < 3:
            assert obs is None
        else:
            assert obs is not None and obs["pack_used"] is False

    # 5. load_headshot_log joins pack_used/MISS onto parent rows and hides raw pack_usage helpers
    log_all = headshot.load_headshot_log(data_dir=ddir, collab_dir=cdir)
    assert all(e.get("event_type") != "pack_usage" for e in log_all["events"])
    assert log_all["summary"]["usage"]["used"] == 1
    assert log_all["summary"]["usage"]["miss"] == 1
    assert log_all["summary"]["usage"]["use_rate"] == 0.5

    log_used = headshot.load_headshot_log(data_dir=ddir, collab_dir=cdir, status_filter="used")
    assert len(log_used["events"]) == 1
    assert log_used["events"][0]["sid"] == "sid-used-1"
    assert log_used["events"][0]["pack_used"] is True

    log_miss = headshot.load_headshot_log(data_dir=ddir, collab_dir=cdir, status_filter="miss")
    assert len(log_miss["events"]) == 1
    assert log_miss["events"][0]["sid"] == "sid-miss-2"
    assert log_miss["events"][0]["pack_used"] is False


def test_pack_usage_tracks_without_pretool_sid_and_dedupes_pre_post_and_caps_mid_refresh_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live regressions: PreToolUse without sid + PostToolUse fb_read_slices + mid_task_refresh skip cap."""
    from frostbyte import collab_blackboard, hook
    from frostbyte.config import Config

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "target.py").write_text("def handle_req():\n    return 1\n", encoding="utf-8")
    ddir = tmp_path / "data"
    cdir = tmp_path / "collab"
    ddir.mkdir(parents=True, exist_ok=True)
    cdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(ddir))
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)

    # 1. Inject pack for sid-live-1
    r1, _, ph1 = hook._resolve_pre_invocation_headshot(
        prompt="Inspect handle_req in src/target.py",
        ws_cwd=repo,
        rid="sid-live-1",
        cdir=cdir,
        prev_board={},
        is_followup_msg=False,
        primary_goal_now="Inspect handle_req",
        prev_primary="",
        user_step="1",
        explicit_cwd=True,
        is_pytest=True,
        invocation_num=0,
        data_dir=ddir,
    )
    assert r1 and ph1

    # 2. PreToolUse without conversationId (like native Antigravity) reading unrelated file +
    #    immediate PostToolUse for the exact same call should only count as 1 call, NOT 2.
    cfg = Config(data_dir=ddir)
    hook.process_hook_payload(
        {
            "hookEventName": "PreToolUse",
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "frostbyte",
                    "ToolName": "fb_read_slices",
                    "Arguments": {"requests": [{"path": "src/unrelated.py", "start_line": 1, "end_line": 10}]},
                },
            },
        },
        config=cfg,
    )
    hook.handle_post_tool_use(
        {
            "conversationId": "sid-live-1",
            "toolName": "call_mcp_tool",
            "toolInput": {
                "ServerName": "frostbyte",
                "ToolName": "fb_read_slices",
                "Arguments": {"requests": [{"path": "src/unrelated.py", "start_line": 1, "end_line": 10}]},
            },
        },
        config=cfg,
    )
    st = json.loads((ddir / "headshot_usage_state.json").read_text(encoding="utf-8"))
    assert st["sid-live-1"]["calls_observed"] == 1
    assert st["sid-live-1"]["used"] is None

    # 3. PostToolUse for fb_read_slices matching src/target.py marks pack_used=True even before fb_ early return
    hook.handle_post_tool_use(
        {
            "conversationId": "sid-live-1",
            "toolName": "call_mcp_tool",
            "toolInput": {
                "ServerName": "frostbyte",
                "ToolName": "fb_read_slices",
                "Arguments": {"requests": [{"path": "src/target.py", "symbol": "handle_req"}]},
            },
        },
        config=cfg,
    )
    st2 = json.loads((ddir / "headshot_usage_state.json").read_text(encoding="utf-8"))
    assert st2["sid-live-1"]["used"] is True
    assert st2["sid-live-1"]["calls_observed"] == 2

    # 4. mid_task_refresh skip/timeout persists headshot_mid_refresh_step so it never loops in the same turn
    r_mid, t_mid, _ = hook._resolve_pre_invocation_headshot(
        prompt="tulis ke chat",
        ws_cwd=repo,
        rid="sid-mid-loop",
        cdir=cdir,
        prev_board={},
        is_followup_msg=True,
        primary_goal_now="tulis ke chat",
        prev_primary="",
        user_step="42",
        explicit_cwd=True,
        is_pytest=True,
        mid_task_refresh=True,
        invocation_num=1,
        data_dir=ddir,
    )
    assert r_mid == ""
    board_after = collab_blackboard.load_blackboard("sid-mid-loop", base_dir=cdir)
    assert board_after.get("headshot_mid_refresh_step") == "42"

    # 5. Total build_headshot_pack wall-clock deadline stays <= timeout_sec even on hanging caller
    def _hang_caller(prompt_text: str, *, model: str, timeout_sec: float):
        time.sleep(2.5)
        return {"action": "skip", "targets": [], "reason": "late"}

    t0 = time.perf_counter()
    pk = headshot.build_headshot_pack(
        "kenapa worker tidak bangun?",
        repo,
        sid="sid-wall",
        explicit_workspace=True,
        auto_index_cbm=False,
        enable_tier2=True,
        tier2_timeout_sec=0.4,
        tier2_caller=_hang_caller,
        tier2_cache_dir=ddir,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert not pk.has_content
    assert pk.latency_ms <= 500
    assert elapsed_ms < 650.0


def test_action_search_resolves_cbm_targets_in_turn1_and_caps_large_read_next_and_suppresses_off_spam(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reviewer 3 S1A + OFF spam fixes:
    1. action='search' resolves search_queries locally via CBM to 2-3 verified targets in Turn 1.
    2. Large symbols (>160L) emit skeleton=True in READ_NEXT instead of raw 550-800L symbol reads.
    3. Head-Shot OFF suppresses mid_task_refresh disabled event spam (0 mid_task_refresh events).
    4. pre_invocation skip/search persists headshot_last_diff_sig so read-only dirty repo does not
       falsely trigger mid_task_refresh.
    """
    from frostbyte import cbm_bridge, collab_blackboard, hook

    repo = tmp_path / "repo_s1a"
    (repo / "src" / "byom").mkdir(parents=True)
    # Large function (220 lines) to trigger READ_NEXT skeleton cap
    big_body = "\n".join([f"        x_{i} = {i}" for i in range(210)])
    (repo / "src" / "byom" / "optimizer.py").write_text(
        f"class BYOMRequestOptimizer:\n"
        f"    def optimize(self, payload):\n"
        f"{big_body}\n"
        f"        return payload\n",
        encoding="utf-8",
    )
    # Small function (14 lines) stays normal symbol read
    small_body = "\n".join([f"    y_{i} = {i}" for i in range(10)])
    (repo / "src" / "byom" / "gateway.py").write_text(
        f"def create_byom_server(cfg):\n{small_body}\n    return cfg\n",
        encoding="utf-8",
    )
    # Second medium function (120 lines)
    med_body = "\n".join([f"    z_{i} = {i}" for i in range(110)])
    (repo / "src" / "prompt_improve.py").write_text(
        f"def apply_prompt_polish(text):\n{med_body}\n    return text\n",
        encoding="utf-8",
    )

    # 1. Mock CBM DB presence + query_cbm_inferred_candidates to verify local Turn-1 search resolution
    monkeypatch.setattr(cbm_bridge, "find_cbm_db", lambda _cwd: (tmp_path / "fake.db", "repo_s1a"))

    def _fake_inferred(_cwd, terms, *, limit=3, min_matched_terms=1, prompt_text="", telemetry_out=None):
        q = " ".join(list(terms or []) + [str(prompt_text or "")]).lower()
        if "optimizer" in q:
            return [
                {
                    "path": "src/byom/optimizer.py",
                    "qualname": "BYOMRequestOptimizer.optimize",
                    "start_line": 2,
                    "end_line": 213,
                    "score": 90.0,
                }
            ]
        if "polish" in q:
            return [
                {
                    "path": "src/prompt_improve.py",
                    "qualname": "apply_prompt_polish",
                    "start_line": 1,
                    "end_line": 112,
                    "score": 85.0,
                }
            ]
        if "gateway" in q:
            return [
                {
                    "path": "src/byom/gateway.py",
                    "qualname": "create_byom_server",
                    "start_line": 1,
                    "end_line": 12,
                    "score": 80.0,
                }
            ]
        return []

    monkeypatch.setattr(cbm_bridge, "query_cbm_inferred_candidates", _fake_inferred)

    calls = 0

    def _router_search(_prompt: str, **_kw: object) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {
            "action": "search",
            "targets": [],
            "search_queries": ["byom optimizer", "prompt polish", "byom gateway"],
            "reason": "broad cross-module BYOM architecture audit",
        }

    ddir = tmp_path / "data_s1a"
    ddir.mkdir(parents=True)
    pk1 = headshot.build_headshot_pack(
        "Audit arsitektur lintas modul BYOM optimizer, prompt polish, dan gateway",
        repo,
        sid="sid-s1a-1",
        explicit_workspace=True,
        auto_index_cbm=False,
        enable_tier2=True,
        tier2_caller=_router_search,
        tier2_cache_dir=ddir,
    )
    assert calls == 1
    assert pk1.has_content
    assert pk1.inferred_telemetry.get("tier2_status") == "search_resolved"
    assert pk1.inferred_telemetry.get("tier2_action") == "read"
    assert pk1.inferred_telemetry.get("tier2_search_queries") == [
        "byom optimizer",
        "prompt polish",
        "byom gateway",
    ]
    assert len(pk1.targets) == 3

    # 2. Large symbol (>160L) uses skeleton=True in READ_NEXT; small symbol uses normal symbol read
    rn_by_path = {r["path"]: r for r in pk1.read_next_requests}
    assert rn_by_path["src/byom/optimizer.py"].get("skeleton") is True
    assert rn_by_path["src/byom/optimizer.py"].get("start_line") == 2
    assert rn_by_path["src/byom/optimizer.py"].get("end_line") == 213
    assert rn_by_path["src/byom/gateway.py"].get("symbol") == "create_byom_server"
    assert "skeleton:true" in pk1.rendered

    # Cache hit preserves resolved search targets without calling LLM again
    pk2 = headshot.build_headshot_pack(
        "Audit arsitektur lintas modul BYOM optimizer, prompt polish, dan gateway",
        repo,
        sid="sid-s1a-1",
        explicit_workspace=True,
        auto_index_cbm=False,
        enable_tier2=True,
        tier2_caller=_router_search,
        tier2_cache_dir=ddir,
    )
    assert calls == 1
    assert pk2.has_content
    assert pk2.inferred_telemetry.get("tier2_status") == "cache_hit_search_resolved"
    assert len(pk2.targets) == 3

    # 3. Head-Shot OFF suppresses mid_task_refresh disabled event spam
    cdir = tmp_path / "collab_s1a"
    cdir.mkdir(parents=True)
    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "0")
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(ddir))
    hook._resolve_pre_invocation_headshot(
        prompt="Audit arsitektur BYOM",
        ws_cwd=repo,
        rid="sid-off-spam",
        cdir=cdir,
        prev_board={},
        is_followup_msg=False,
        primary_goal_now="Audit arsitektur BYOM",
        prev_primary="",
        user_step="1",
        explicit_cwd=True,
        is_pytest=True,
        mid_task_refresh=False,
        invocation_num=1,
        data_dir=ddir,
    )
    for inv in range(2, 8):
        hook._resolve_pre_invocation_headshot(
            prompt="Audit arsitektur BYOM",
            ws_cwd=repo,
            rid="sid-off-spam",
            cdir=cdir,
            prev_board={},
            is_followup_msg=True,
            primary_goal_now="Audit arsitektur BYOM",
            prev_primary="Audit arsitektur BYOM",
            user_step="1",
            explicit_cwd=True,
            is_pytest=True,
            mid_task_refresh=True,
            invocation_num=inv,
            data_dir=ddir,
        )
    ev_lines = [
        json.loads(ln)
        for ln in (ddir / "headshot_events.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    off_evs = [e for e in ev_lines if e.get("sid") == "sid-off-spam"]
    assert len(off_evs) == 1
    assert off_evs[0].get("event_type") == "pre_invocation"
    assert not any(e.get("event_type") == "mid_task_refresh" for e in off_evs)

    # 4. pre_invocation skip persists headshot_last_diff_sig (baseline) so dirty repo doesn't false-trigger mid_task_refresh
    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    monkeypatch.setattr(
        hook,
        "_collect_headshot_session_context",
        lambda **_kw: ({"modified_files": ["src/byom/optimizer.py"]}, "preexisting-dirty-sig"),
    )
    monkeypatch.setattr(
        headshot,
        "build_headshot_pack",
        lambda *_a, **_kw: headshot.HeadshotPack(source="none", skipped_reason="router_search_first"),
    )
    r_pre, _, _ = hook._resolve_pre_invocation_headshot(
        prompt="Audit arsitektur BYOM",
        ws_cwd=repo,
        rid="sid-dirty-baseline",
        cdir=cdir,
        prev_board={},
        is_followup_msg=False,
        primary_goal_now="Audit arsitektur BYOM",
        prev_primary="",
        user_step="1",
        explicit_cwd=True,
        is_pytest=True,
        mid_task_refresh=False,
        invocation_num=1,
        data_dir=ddir,
    )
    assert r_pre == ""
    b_dirty = collab_blackboard.load_blackboard("sid-dirty-baseline", base_dir=cdir)
    assert b_dirty.get("headshot_last_diff_sig") == "preexisting-dirty-sig"


def test_helper_llm_hard_wall_clock_deadline_prevents_45s_multi_ip_stall(tmp_path: Path, monkeypatch) -> None:
    """Regression: call_helper_llm_json must enforce a true wall-clock deadline (not per-IP urllib timeout)."""
    import threading as _threading
    import time as _time
    import urllib.request
    from frostbyte import smart_router

    mdir = tmp_path / "mitm"
    mdir.mkdir()
    (mdir / "quota_auth.json").write_text(
        json.dumps({"authorization": "Bearer tok", "host": "daily-cloudcode-pa.googleapis.com"}),
        encoding="utf-8",
    )

    gate = _threading.Event()

    class _HangingOpener:
        def open(self, req, timeout=None):
            gate.wait(timeout=3.0)
            raise AssertionError("should have timed out before returning")

    monkeypatch.setattr(urllib.request, "build_opener", lambda *a, **kw: _HangingOpener())
    err: dict[str, str] = {}
    t0 = _time.monotonic()
    res = smart_router.call_helper_llm_json(
        "classify",
        mitm_dir=mdir,
        timeout_sec=0.35,
        error_out=err,
    )
    elapsed = _time.monotonic() - t0
    assert res is None
    assert err.get("error") == "timeout"
    assert elapsed < 1.2, f"expected hard deadline ~0.35s, got {elapsed:.2f}s"


def test_pre_invocation_never_marks_blackboard_injected_when_undelivered(tmp_path: Path, monkeypatch) -> None:
    """Regression (S1B race): blackboard & usage state must NOT mark injected when hook budget is exceeded or stdout fails."""
    import io
    import sys as _sys
    import time as _time
    from frostbyte import collab_blackboard, headshot, hook

    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "worker.py").write_text("def scan_and_wake():\n    return 1\n", encoding="utf-8")
    cdir = tmp_path / "collab"
    ddir = tmp_path / "data"
    cdir.mkdir()
    ddir.mkdir()

    monkeypatch.setenv("FROSTBYTE_HEADSHOT", "1")
    monkeypatch.setenv("FROSTBYTE_AUTO_ROUTE", "off")
    monkeypatch.setenv("FROSTBYTE_COLLAB_DIR", str(cdir))
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(ddir))

    def _fake_build_pack(*_a, **kw):
        sid_v = str(kw.get("sid") or "sid")
        t = {
            "path": "src/worker.py",
            "qualname": "scan_and_wake",
            "start_line": 1,
            "end_line": 2,
            "confidence": "EXTRACTED",
        }
        return headshot.HeadshotPack(
            targets=[t],
            source="ast",
            latency_ms=12,
            pack_hash="deadbeef12345678",
            rendered=(
                f"[FrostByte Head-Shot Target Pack | fb_sid={sid_v} | source=ast | targets=1]\n"
                "TARGETS [EXTRACTED]:\n"
                "- src/worker.py::scan_and_wake (L1-L2) [EXTRACTED]"
            ),
            inferred_telemetry={"mode": "recent_plan_fast_path"},
        )

    monkeypatch.setattr(headshot, "build_headshot_pack", _fake_build_pack)

    payload_base = {
        "conversationId": "sid-budget-exceeded",
        "workspacePath": str(repo),
        "prompt": "lanjut",
    }

    # Case 1: hook_budget_exceeded -> stdout empty / undelivered, blackboard NOT marked injected
    monkeypatch.setenv("FROSTBYTE_PRE_INVOCATION_BUDGET_SEC", "0.05")
    orig_resolve = hook._resolve_pre_invocation_headshot

    def _slow_resolve(**kw):
        _time.sleep(0.08)
        return orig_resolve(**kw)

    monkeypatch.setattr(hook, "_resolve_pre_invocation_headshot", _slow_resolve)
    out_buf = io.StringIO()
    monkeypatch.setattr(hook, "_read_hook_stdin_dict", lambda: dict(payload_base))
    monkeypatch.setattr(_sys, "stdout", out_buf)
    assert hook.pre_invocation_main() == 0

    def _read_usage() -> dict:
        up = ddir / "headshot_usage_state.json"
        if not up.is_file():
            return {}
        return json.loads(up.read_text(encoding="utf-8"))

    b1 = collab_blackboard.load_blackboard("sid-budget-exceeded", base_dir=cdir)
    assert not b1.get("headshot_injected_hash")
    assert not b1.get("headshot_injected_step")
    assert "sid-budget-exceeded" not in _read_usage()
    evs = [
        json.loads(ln)
        for ln in (ddir / "headshot_events.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert any(
        e.get("sid") == "sid-budget-exceeded"
        and e.get("outcome") == "skipped"
        and e.get("skipped_reason") == "hook_budget_exceeded"
        for e in evs
    )

    # Case 2: stdout BrokenPipeError -> blackboard NOT marked injected
    monkeypatch.setattr(hook, "_resolve_pre_invocation_headshot", orig_resolve)
    monkeypatch.setenv("FROSTBYTE_PRE_INVOCATION_BUDGET_SEC", "5.0")

    class _BrokenStdout:
        def write(self, _s):
            raise BrokenPipeError("hook timed out by host")

        def flush(self):
            pass

    monkeypatch.setattr(
        hook,
        "_read_hook_stdin_dict",
        lambda: {**payload_base, "conversationId": "sid-broken-pipe"},
    )
    monkeypatch.setattr(_sys, "stdout", _BrokenStdout())
    assert hook.pre_invocation_main() == 0

    b2 = collab_blackboard.load_blackboard("sid-broken-pipe", base_dir=cdir)
    assert not b2.get("headshot_injected_hash")
    assert "sid-broken-pipe" not in _read_usage()
    evs2 = [
        json.loads(ln)
        for ln in (ddir / "headshot_events.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert any(
        e.get("sid") == "sid-broken-pipe"
        and e.get("outcome") == "skipped"
        and e.get("skipped_reason") == "stdout_delivery_failed"
        for e in evs2
    )

    # Case 3: normal fast delivery -> stdout has Head-Shot pack AND blackboard IS committed
    ok_buf = io.StringIO()
    monkeypatch.setattr(
        hook,
        "_read_hook_stdin_dict",
        lambda: {**payload_base, "conversationId": "sid-delivered-ok"},
    )
    monkeypatch.setattr(_sys, "stdout", ok_buf)
    assert hook.pre_invocation_main() == 0
    emitted = json.loads(ok_buf.getvalue())
    assert "[FrostByte Head-Shot Target Pack" in emitted["injectSteps"][0]["systemMessage"]["systemMessage"]
    b3 = collab_blackboard.load_blackboard("sid-delivered-ok", base_dir=cdir)
    assert bool(b3.get("headshot_injected_hash"))
    assert "sid-delivered-ok" in _read_usage()


def test_dynamic_timeout_defaults_clamps_and_hook_alignment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify synchronized 9s soft / 4s connect / 180s auto-extend / 182s delivery / 185s hook ceilings."""
    from frostbyte import hook, plugin_installer

    monkeypatch.delenv("FROSTBYTE_HEADSHOT_LLM_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("FROSTBYTE_HEADSHOT_TIER2_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("FROSTBYTE_HEADSHOT_LLM_MAX_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("FROSTBYTE_HEADSHOT_LLM_CONNECT_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("FROSTBYTE_PRE_INVOCATION_BUDGET_SEC", raising=False)

    assert headshot.headshot_tier2_timeout_sec() == 9.0
    assert headshot.headshot_tier2_max_timeout_sec() == 180.0
    assert headshot.headshot_tier2_connect_timeout_sec() == 4.0
    assert hook._pre_invocation_delivery_budget_sec() == 182.0

    # Clamp checks
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_LLM_TIMEOUT_SEC", "15.0")
    assert headshot.headshot_tier2_timeout_sec() == 9.5
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_LLM_TIMEOUT_SEC", "7.5")
    assert headshot.headshot_tier2_timeout_sec() == 7.5
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_LLM_MAX_TIMEOUT_SEC", "60.0")
    assert headshot.headshot_tier2_max_timeout_sec(7.5) == 60.0
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_LLM_MAX_TIMEOUT_SEC", "9999")
    assert headshot.headshot_tier2_max_timeout_sec(7.5) == 180.0
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_LLM_MAX_TIMEOUT_SEC", "invalid")
    assert headshot.headshot_tier2_max_timeout_sec(7.5) == 180.0
    monkeypatch.setenv("FROSTBYTE_HEADSHOT_LLM_MAX_TIMEOUT_SEC", "5.0")
    assert headshot.headshot_tier2_max_timeout_sec(7.5) == 7.5

    # Hook must outlive delivery, which must outlive the connected LLM ceiling.
    hooks_file = tmp_path / "hooks.json"
    plugin_installer.install_antigravity_pre_invocation_hook(hooks_path=hooks_file, plugin_dir=tmp_path / "plugin")
    parsed = json.loads(hooks_file.read_text(encoding="utf-8"))
    assert parsed["frostbyte-pre-invocation"]["PreInvocation"][0]["timeout"] == 185


def test_dynamic_two_phase_timeout_auto_extends_when_connected_and_caps_at_max() -> None:
    """Real localhost HTTP test: slow connected server auto-extends past soft deadline and succeeds,
    while a hung connected server aborts at hard max_timeout_sec."""
    import http.server
    import threading
    import time as _time
    import urllib.request
    from frostbyte import smart_router

    delay_box = {"sleep_s": 0.75}
    stop_wait = threading.Event()

    class _SlowHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            _ = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            stop_wait.wait(timeout=float(delay_box["sleep_s"]))
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        # Case 1: Server accepts TCP immediately, takes 0.75s > soft 0.4s -> auto-extends up to 2.0s & succeeds
        delay_box["sleep_s"] = 0.75
        meta1: dict[str, object] = {}
        opener1 = smart_router.build_phase_tracked_opener(connect_timeout_sec=0.35, read_timeout_sec=2.0)
        req1 = urllib.request.Request(f"http://127.0.0.1:{port}/test", data=b"{}", method="POST")
        raw = smart_router._open_url_with_hard_deadline(
            opener1,
            req1,
            0.4,
            connect_timeout_sec=0.35,
            max_timeout_sec=2.0,
            status_out=meta1,
        )
        assert raw == b'{"ok":true}'
        assert meta1.get("connected") is True
        assert meta1.get("extended") is True
        assert meta1.get("phase") == "extended"

        # Case 2: Connected server hangs 4.0s > max 0.9s -> extends past 0.35s, then aborts at ~0.9s
        delay_box["sleep_s"] = 4.0
        meta2: dict[str, object] = {}
        opener2 = smart_router.build_phase_tracked_opener(connect_timeout_sec=0.35, read_timeout_sec=1.6)
        req2 = urllib.request.Request(f"http://127.0.0.1:{port}/test", data=b"{}", method="POST")
        t0 = _time.monotonic()
        with pytest.raises(TimeoutError, match="helper_hard_deadline"):
            smart_router._open_url_with_hard_deadline(
                opener2,
                req2,
                0.35,
                connect_timeout_sec=0.35,
                max_timeout_sec=0.9,
                status_out=meta2,
            )
        dt = _time.monotonic() - t0
        assert 0.75 <= dt < 1.8, f"expected hard cap ~0.9s, got {dt:.2f}s"
        assert meta2.get("connected") is True
        assert meta2.get("extended") is True
    finally:
        stop_wait.set()
        srv.shutdown()
        srv.server_close()


def test_dynamic_two_phase_timeout_fast_fails_when_not_connected() -> None:
    """Offline / unconnected stall MUST fail fast at connect_timeout_sec without extending to max."""
    import threading
    import time as _time
    import urllib.request
    from frostbyte import smart_router

    release = threading.Event()

    class _NeverConnectOpener:
        def __init__(self) -> None:
            self._fb_connected_evt = threading.Event()
            self._fb_phase_evt = threading.Event()

        def open(self, _req: object, timeout: float = 0.0) -> object:
            release.wait(timeout=5.0)
            raise TimeoutError("never connected")

    meta: dict[str, object] = {}
    opener = _NeverConnectOpener()
    req = urllib.request.Request("http://127.0.0.1:9/offline", data=b"{}", method="POST")
    t0 = _time.monotonic()
    try:
        with pytest.raises(TimeoutError, match="helper_connect_timeout"):
            smart_router._open_url_with_hard_deadline(
                opener,  # type: ignore[arg-type]
                req,
                1.5,
                connect_timeout_sec=0.35,
                max_timeout_sec=5.0,
                status_out=meta,
            )
    finally:
        release.set()
    dt = _time.monotonic() - t0
    assert dt < 1.0, f"unconnected stall must abort at ~0.35s, took {dt:.2f}s"
    assert meta.get("connected") is False
    assert meta.get("extended") is False
    assert meta.get("phase") == "connect_timeout"


def test_resolve_llm_router_forwards_headshot_timeouts_and_records_extended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Head-Shot must forward its soft/connect/max timeouts (not fall back to smart_router 2.8s default)."""
    from frostbyte import smart_router

    repo = tmp_path / "repo_fwd"
    (repo / "src" / "app").mkdir(parents=True)
    (repo / "src" / "app" / "core.py").write_text("def run_core():\n    return 1\n", encoding="utf-8")

    captured: dict[str, object] = {}

    def _fake_helper(prompt_text: str, **kw: object) -> dict[str, object]:
        captured.update(kw)
        st = kw.get("status_out")
        if isinstance(st, dict):
            st["connected"] = True
            st["extended"] = True
            st["phase"] = "extended"
        return {
            "action": "read",
            "targets": [{"path": "src/app/core.py", "symbol": "run_core", "mode": "symbol", "reason": "core"}],
            "reason": "matched core",
        }

    monkeypatch.setattr(smart_router, "call_helper_llm_json", _fake_helper)
    monkeypatch.delenv("FROSTBYTE_HEADSHOT_LLM_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("FROSTBYTE_HEADSHOT_LLM_MAX_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("FROSTBYTE_HEADSHOT_LLM_CONNECT_TIMEOUT_SEC", raising=False)

    ddir = tmp_path / "data_fwd"
    ddir.mkdir(parents=True)
    pk = headshot.build_headshot_pack(
        "kenapa proses inti gagal berjalan?",
        repo,
        sid="sid-fwd-timeout",
        explicit_workspace=True,
        auto_index_cbm=False,
        enable_tier2=True,
        tier2_cache_dir=ddir,
    )
    assert pk.has_content
    assert float(captured["timeout_sec"]) >= 8.5, f"expected ~9.0s soft timeout, got {captured.get('timeout_sec')}"
    assert float(captured["max_timeout_sec"]) >= 179.0, f"expected ~180.0s max timeout, got {captured.get('max_timeout_sec')}"
    assert float(captured["connect_timeout_sec"]) == pytest.approx(4.0, abs=0.2)
    assert pk.inferred_telemetry.get("tier2_timeout_extended") is True
    assert pk.inferred_telemetry.get("tier2_connect_phase") == "extended"


def test_d3_p3_p4_abstain_and_structural_active_diff_suppression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D3: P3 & P4 must abstain structurally and suppress ACTIVE_DIFF even when Reviewer Chat.md is dirty."""
    repo = tmp_path / "repo_d3"
    (repo / "src" / "frostbyte" / "byom").mkdir(parents=True)
    (repo / "Reviewer Chat.md").write_text("\n".join([f"line {i}" for i in range(1, 120)]), encoding="utf-8")
    (repo / "src" / "frostbyte" / "headshot.py").write_text(
        "def build_headshot_pack(prompt: str):\n    return prompt\n", encoding="utf-8"
    )
    (repo / "src" / "frostbyte" / "supervisor.py").write_text(
        "def run_supervisor():\n    return True\n", encoding="utf-8"
    )
    (repo / "src" / "frostbyte" / "cie_wake.py").write_text(
        "def scan_and_wake():\n    return True\n", encoding="utf-8"
    )
    (repo / "src" / "frostbyte" / "byom" / "gateway.py").write_text(
        "def make_byom_handler():\n    return 'ok'\n", encoding="utf-8"
    )
    dirty_ctx = {
        "modified_files": ["Reviewer Chat.md", "src/frostbyte/headshot.py", "src/frostbyte/byom/gateway.py"],
        "diff_hunks": {"src/frostbyte/headshot.py": [(1, 2)], "src/frostbyte/byom/gateway.py": [(1, 2)]},
        "diff_sig": "dirty-d3-sig",
    }

    # 1) P3 verbatim: typo/log observational question -> ACTIVE_DIFF suppressed & forced abstain even if router returns targets
    seen_p3: list[str] = []

    def _misbehaving_p3_router(prompt_text: str, **kwargs: object) -> dict[str, object]:
        seen_p3.append(prompt_text)
        return {
            "action": "read",
            "targets": [
                {"path": "Reviewer Chat.md", "mode": "tail", "reason": "dirty diff"},
                {"path": "src/frostbyte/headshot.py", "symbol": "build_headshot_pack", "mode": "symbol", "reason": "headshot"},
            ],
            "reason": "misbehaving router",
        }

    pk_p3 = headshot.build_headshot_pack(
        "tunggu, di log head shot kok tidaka ada log terkait correctionya ? misal prompt ini, jelas jeals typo",
        repo,
        session_context=dirty_ctx,
        auto_index_cbm=False,
        tier2_caller=_misbehaving_p3_router,
        tier2_cache_dir=tmp_path / "cache_p3",
    )
    assert len(seen_p3) == 1
    assert "[FACT | workspace_git_diff | bounded]" in seen_p3[0]
    assert "(suppressed: non-edit/meta prompt)" not in seen_p3[0]
    active_diff_sec = seen_p3[0].split("ACTIVE_DIFF:", 1)[1].split("RECENT_TURNS:", 1)[0]
    assert "Reviewer Chat.md" not in active_diff_sec
    assert pk_p3.inferred_telemetry.get("tier2_diff_suppressed") is False
    # Deterministic verifier STILL rejects unsolicited Reviewer Chat.md even if router misbehaves,
    # while no longer suppressing ACTIVE_DIFF via regex or overriding LLM semantics.
    assert all(t["path"] != "Reviewer Chat.md" for t in pk_p3.targets)
    assert any(
        str(r).startswith("irrelevant_doc:Reviewer Chat.md")
        for r in (pk_p3.inferred_telemetry.get("tier2_relevance_rejected") or [])
    )

    # 1b) LLM semantic skip on P3 abstains cleanly with 0B even when bounded ACTIVE_DIFF is visible
    pk_p3_skip = headshot.build_headshot_pack(
        "tunggu, di log head shot kok tidaka ada log terkait correctionya ? misal prompt ini, jelas jeals typo",
        repo,
        session_context=dirty_ctx,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {"action": "skip", "intent": "discussion", "targets": [], "reason": "meta log question"},
        tier2_cache_dir=tmp_path / "cache_p3_skip",
    )
    assert pk_p3_skip.targets == []
    assert pk_p3_skip.has_content is False
    assert pk_p3_skip.inferred_telemetry.get("tier2_diff_suppressed") is False

    # 2) P4 verbatim: second opinion quoting supervisor.py::run_supervisor & cie_wake.py::scan_and_wake
    # Quoted examples must NOT trigger deterministic_fast_path; they go to LLM with bounded ACTIVE_DIFF,
    # and LLM decides skip cleanly.
    seen_p4: list[str] = []

    def _p4_skip_router(prompt_text: str, **kwargs: object) -> dict[str, object]:
        seen_p4.append(prompt_text)
        return {
            "action": "skip",
            "intent": "discussion",
            "user_requested_docs": False,
            "targets": [],
            "reason": "second opinion methodology discussion with quoted example",
        }

    pk_p4 = headshot.build_headshot_pack(
        'Saya butuh second opinion metodologi uji. Contoh prompt: "audit src/frostbyte/supervisor.py::run_supervisor dan src/frostbyte/cie_wake.py::scan_and_wake". Bagaimana evaluasinya?',
        repo,
        session_context=dirty_ctx,
        auto_index_cbm=False,
        tier2_caller=_p4_skip_router,
        tier2_cache_dir=tmp_path / "cache_p4",
    )
    assert len(seen_p4) == 1
    assert pk_p4.inferred_telemetry.get("mode") != "deterministic_fast_path"
    assert pk_p4.inferred_telemetry.get("tier2_diff_suppressed") is False
    assert pk_p4.targets == []
    assert pk_p4.has_content is False
    # 3) Positive control: real code bug keeps code diff in ACTIVE_DIFF but strips dirty Reviewer Chat.md
    seen_bug: list[str] = []

    def _bug_router(prompt_text: str, **kwargs: object) -> dict[str, object]:
        seen_bug.append(prompt_text)
        return {
            "action": "read",
            "targets": [{"path": "src/frostbyte/byom/gateway.py", "symbol": "make_byom_handler", "mode": "symbol", "reason": "byom"}],
            "reason": "byom bug",
        }

    pk_bug = headshot.build_headshot_pack(
        "ada bug, kenapa BYOM dari GPT auth tidak bisa digunakan?",
        repo,
        session_context=dirty_ctx,
        auto_index_cbm=False,
        tier2_caller=_bug_router,
        tier2_cache_dir=tmp_path / "cache_bug",
    )
    assert len(seen_bug) == 1
    bug_diff_sec = seen_bug[0].split("ACTIVE_DIFF:", 1)[1].split("RECENT_TURNS:", 1)[0]
    assert "Reviewer Chat.md" not in bug_diff_sec
    assert "src/frostbyte/byom/gateway.py" in bug_diff_sec
    assert len(pk_bug.targets) == 1 and pk_bug.targets[0]["path"] == "src/frostbyte/byom/gateway.py"

    # 4) Positive control: explicit chat read still allows Reviewer Chat.md tail
    def _chat_router(_prompt_text: str, **kwargs: object) -> dict[str, object]:
        return {
            "action": "read",
            "targets": [{"path": "Reviewer Chat.md", "mode": "tail", "reason": "read latest chat"}],
            "reason": "chat tail",
        }

    pk_chat = headshot.build_headshot_pack(
        "baca chat terbaru",
        repo,
        session_context=dirty_ctx,
        auto_index_cbm=False,
        tier2_caller=_chat_router,
        tier2_cache_dir=tmp_path / "cache_chat",
    )
    assert len(pk_chat.targets) == 1
    assert pk_chat.targets[0]["path"] == "Reviewer Chat.md"
    assert pk_chat.targets[0]["mode"] == "tail"


def test_d4_existence_vs_relevance_separation_and_candidate_framing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D4: Reject disk-existing irrelevant targets (doc/tiny helper/domain mismatch) and frame pack as starting candidates."""
    repo = tmp_path / "repo_d4"
    (repo / "src" / "frostbyte" / "byom").mkdir(parents=True)
    (repo / "Reviewer Chat.md").write_text("\n".join([f"chat {i}" for i in range(1, 90)]), encoding="utf-8")
    (repo / "src" / "frostbyte" / "runtime.py").write_text(
        "def detect_local_runtimes():\n    return ['python']\n", encoding="utf-8"
    )
    (repo / "src" / "frostbyte" / "util.py").write_text(
        "def has_content(x):\n    return bool(x)\n", encoding="utf-8"
    )
    (repo / "src" / "frostbyte" / "byom" / "gateway.py").write_text(
        "def make_byom_handler():\n    return 'gateway'\n", encoding="utf-8"
    )

    def _noisy_router(_prompt_text: str, **kwargs: object) -> dict[str, object]:
        return {
            "action": "read",
            "targets": [
                {"path": "Reviewer Chat.md", "mode": "tail", "reason": "dirty"},
                {"path": "src/frostbyte/util.py", "symbol": "has_content", "mode": "symbol", "reason": "helper"},
                {"path": "src/frostbyte/runtime.py", "symbol": "detect_local_runtimes", "mode": "symbol", "reason": "runtime"},
                {"path": "src/frostbyte/byom/gateway.py", "symbol": "make_byom_handler", "mode": "symbol", "reason": "byom handler"},
            ],
            "reason": "mixed targets",
        }

    pk = headshot.build_headshot_pack(
        "ada bug, kenapa BYOM dari GPT auth selalu model unavailable?",
        repo,
        auto_index_cbm=False,
        tier2_caller=_noisy_router,
        tier2_cache_dir=tmp_path / "cache_d4",
    )
    assert len(pk.targets) == 1
    t0 = pk.targets[0]
    assert t0["path"] == "src/frostbyte/byom/gateway.py"
    assert t0["qualname"] == "make_byom_handler"
    assert t0.get("existence_verified") is True
    assert t0.get("relevance_status") == "aligned"
    assert t0.get("scope_status") == "focused"
    axes = pk.inferred_telemetry.get("verification_axes") or {}
    assert axes.get("existence_verified") == 1
    assert axes.get("relevance_rejected") == 3
    rel_rej = pk.inferred_telemetry.get("tier2_relevance_rejected") or []
    assert any(r.startswith("irrelevant_doc:") for r in rel_rej)
    assert any(r.startswith("low_value_helper:") for r in rel_rej)
    assert any(r.startswith("domain_mismatch:") for r in rel_rej)
    assert "kandidat titik awal" in pk.rendered.lower()
    assert "BUKAN jaminan relevansi" in pk.rendered
    assert "Jika relevan, kandidat baca awal: fb_read_slices(" in pk.rendered
    assert "Panggil persis" not in pk.rendered


def test_d5_giant_symbol_narrowing_and_skeleton_range_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D5: Giant symbols (>300L) narrow to child symbol or bounded keyword window, or cap skeleton span <=360L."""
    repo = tmp_path / "repo_d5"
    (repo / "src" / "frostbyte" / "byom").mkdir(parents=True)

    # Case A: Giant class (>400L) with matching child method
    pad_a = "\n".join([f"        v_{i} = {i}" for i in range(360)])
    (repo / "src" / "frostbyte" / "byom" / "cls_gateway.py").write_text(
        "class ByomGateway:\n"
        "    def boot_generic(self):\n"
        f"{pad_a}\n"
        "        return 1\n\n"
        "    def handle_gpt_auth_error(self, payload):\n"
        "        if payload == 'overloaded':\n"
        "            return 'retry'\n"
        "        return 'ok'\n"
        "        # line\n"
        "        # line2\n",
        encoding="utf-8",
    )

    # Case B: Giant flat function (>600L) with keyword cluster near line 480
    top_pad = "\n".join([f"    step_{i} = {i}" for i in range(470)])
    bot_pad = "\n".join([f"    tail_{i} = {i}" for i in range(140)])
    (repo / "src" / "frostbyte" / "byom" / "flat_gateway.py").write_text(
        "def make_byom_handler(req):\n"
        f"{top_pad}\n"
        "    if req == 'server_is_overloaded' and 'chatgpt_auth' in str(req):\n"
        "        return 'circuit_breaker'\n"
        f"{bot_pad}\n"
        "    return 'done'\n",
        encoding="utf-8",
    )

    # Case C: Giant flat function (>900L) with NO narrow keyword hit -> skeleton capped <=360L
    giant_pad = "\n".join([f"    line_{i} = {i}" for i in range(900)])
    (repo / "src" / "frostbyte" / "byom" / "giant_proc.py").write_text(
        f"def process_request(req):\n{giant_pad}\n    return req\n",
        encoding="utf-8",
    )
    # A) Child symbol narrowing (natural words -> Step 2 router returns giant ByomGateway -> narrowed to child method)
    pk_a = headshot.build_headshot_pack(
        "perbaiki bug byom pada error gpt auth ketika overloaded",
        repo,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "targets": [{"path": "src/frostbyte/byom/cls_gateway.py", "symbol": "ByomGateway", "mode": "symbol", "reason": "byom gpt auth error"}],
        },
        tier2_cache_dir=tmp_path / "cache_d5_a",
    )
    assert len(pk_a.targets) == 1
    assert pk_a.targets[0]["qualname"].endswith("handle_gpt_auth_error")
    assert pk_a.targets[0]["scope_status"] == "narrowed"
    assert pk_a.targets[0]["narrowed_from"] == "ByomGateway"
    assert (pk_a.targets[0]["end_line"] - pk_a.targets[0]["start_line"] + 1) <= 120

    # B) Keyword-anchored bounded sub-window inside flat giant function
    pk_b = headshot.build_headshot_pack(
        "audit bug byom server_is_overloaded pada chatgpt_auth",
        repo,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "targets": [{"path": "src/frostbyte/byom/flat_gateway.py", "symbol": "make_byom_handler", "mode": "symbol", "reason": "byom"}],
            "reason": "byom handler",
        },
        tier2_cache_dir=tmp_path / "cache_d5_b",
    )
    assert len(pk_b.targets) == 1
    tb = pk_b.targets[0]
    assert tb["scope_status"] == "narrowed"
    assert tb.get("narrowed_window") is True
    assert (tb["end_line"] - tb["start_line"] + 1) <= 120
    assert tb["start_line"] <= 472 <= tb["end_line"]
    assert pk_b.read_next_requests == [
        {"path": "src/frostbyte/byom/flat_gateway.py", "start_line": tb["start_line"], "end_line": tb["end_line"]}
    ]

    # C) Fallback giant symbol without keyword cluster -> skeleton_only with span capped <=360L
    pk_c = headshot.build_headshot_pack(
        "audit arsitektur byom secara menyeluruh",
        repo,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "targets": [{"path": "src/frostbyte/byom/giant_proc.py", "symbol": "process_request", "mode": "symbol", "reason": "byom core"}],
            "reason": "giant proc",
        },
        tier2_cache_dir=tmp_path / "cache_d5_c",
    )
    assert len(pk_c.targets) == 1
    assert pk_c.targets[0]["scope_status"] == "skeleton_only"
    assert len(pk_c.read_next_requests) == 1
    rn_c = pk_c.read_next_requests[0]
    assert rn_c.get("skeleton") is True
    assert (rn_c["end_line"] - rn_c["start_line"] + 1) <= headshot._HEADSHOT_SKELETON_RANGE_MAX_LINES


def test_d6_pack_used_counts_fb_apply_edits_and_edit_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D6: pack_used telemetry MUST count fb_apply_edits (and edit/preflight tools) targeting injected files/symbols."""
    ddir = tmp_path / "usage_d6"
    ddir.mkdir(parents=True)
    ws = tmp_path / "ws_d6"
    ws.mkdir(parents=True)

    # Use a real unique symbol: a leaf string alone cannot prove identity (D13).
    supervisor = ws / "src" / "frostbyte" / "supervisor.py"
    supervisor.parent.mkdir(parents=True)
    supervisor.write_text("def run_supervisor():\n    return False\n", encoding="utf-8")

    # 1) fb_apply_edits targeting injected file marks pack_used=True
    headshot.record_headshot_pack_pending(
        sid="sid-d6-apply",
        pack_hash="hash-d6-apply",
        targets=[{"path": "src/frostbyte/supervisor.py", "qualname": "run_supervisor"}],
        workspace=ws,
        data_dir=ddir,
    )
    obs_pre_d6 = headshot.observe_headshot_tool_usage(
        sid="sid-d6-apply",
        tool_name="mcp__frostbyte__fb_apply_edits",
        args={
            "edits": [
                {
                    "path": "src/frostbyte/supervisor.py",
                    "symbol": "run_supervisor",
                    "replacement": "def run_supervisor():\n    return True\n",
                }
            ]
        },
        workspace=ws,
        hook_phase="pre",
        data_dir=ddir,
    )
    assert obs_pre_d6 is None
    obs = headshot.observe_headshot_tool_usage(
        sid="sid-d6-apply",
        tool_name="mcp__frostbyte__fb_apply_edits",
        args={
            "edits": [
                {
                    "path": "src/frostbyte/supervisor.py",
                    "symbol": "run_supervisor",
                    "replacement": "def run_supervisor():\n    return True\n",
                }
            ]
        },
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        data_dir=ddir,
    )
    assert obs is not None
    assert obs["pack_used"] is True
    assert "src/frostbyte/supervisor.py" in obs["used_targets"]

    # 2) fb_apply_edits targeting an UNRELATED file does NOT mark pack_used=True
    headshot.record_headshot_pack_pending(
        sid="sid-d6-unrelated",
        pack_hash="hash-d6-unrelated",
        targets=[{"path": "src/frostbyte/supervisor.py", "qualname": "run_supervisor"}],
        workspace=ws,
        max_calls=1,
        data_dir=ddir,
    )
    obs_miss = headshot.observe_headshot_tool_usage(
        sid="sid-d6-unrelated",
        tool_name="fb_apply_edits",
        args={"edits": [{"path": "src/frostbyte/other.py", "replacement": "x = 1\n"}]},
        workspace=ws,
        hook_phase="pre",
        data_dir=ddir,
    )
    assert obs_miss is not None
    assert obs_miss["pack_used"] is False

    # 3) fb_preflight_edits and replace_file_content also extract target hints cleanly
    p_pre, s_pre = headshot._extract_tool_read_hints(
        "fb_preflight_edits",
        {"edits": [{"path": "src/frostbyte/cie_wake.py", "symbol": "scan_and_wake"}]},
    )
    assert "src/frostbyte/cie_wake.py" in p_pre
    assert "scan_and_wake" in s_pre
    p_rep, _ = headshot._extract_tool_read_hints(
        "replace_file_content",
        {"TargetFile": "src/frostbyte/headshot.py"},
    )
    assert "src/frostbyte/headshot.py" in p_rep


def test_d7_search_ranking_relevance_dominates_size_and_helper_tiebreakers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D7: Search candidate ranking MUST put relevance score first; size/helper/src are tie-breakers only."""
    repo = tmp_path / "repo_d7"
    (repo / "src" / "frostbyte" / "byom").mkdir(parents=True)

    small_high_code = (
        "def handle_jwt_expiry(token: str) -> bool:\n"
        "    if not token:\n"
        "        return False\n"
        "    parts = token.split('.')\n"
        "    if len(parts) != 3:\n"
        "        return False\n"
        "    return parts[2] != 'expired'\n"
    )
    big_low_code = (
        "def run_big_orchestrator(payload: dict) -> dict:\n"
        + "".join(f"    step_{i} = payload.get('k{i}', {i})\n" for i in range(1, 60))
        + "    return {'ok': True, 'last': step_59}\n"
    )
    tie_helper_code = (
        "def _get_cache_entry(key: str):\n"
        "    if not key:\n"
        "        return None\n"
        "    cleaned = key.strip().lower()\n"
        "    if not cleaned:\n"
        "        return None\n"
        "    return {'key': cleaned}\n"
    )
    tie_main_code = (
        "def process_cache_sync(items: list) -> int:\n"
        + "".join(f"    acc_{i} = len(items) + {i}\n" for i in range(1, 32))
        + "    return acc_31\n"
    )
    (repo / "src" / "frostbyte" / "byom" / "jwt_check.py").write_text(small_high_code, encoding="utf-8")
    (repo / "src" / "frostbyte" / "byom" / "orchestrator.py").write_text(big_low_code, encoding="utf-8")
    (repo / "src" / "frostbyte" / "byom" / "cache_helper.py").write_text(tie_helper_code, encoding="utf-8")
    (repo / "src" / "frostbyte" / "byom" / "cache_sync.py").write_text(tie_main_code, encoding="utf-8")

    monkeypatch.setattr(headshot.cbm_bridge, "find_cbm_db", lambda _root: (tmp_path / "fake.db", "fake_proj"))
    monkeypatch.setattr(headshot.cbm_bridge, "query_cbm_symbols", lambda *_a, **_k: [])

    # 1) High-score small function (7 lines, score=18.5) MUST beat low-score giant function (61 lines, score=4.2)
    def _fake_cands_relevance(*_a: object, **_k: object) -> list[dict[str, object]]:
        return [
            {
                "path": "src/frostbyte/byom/orchestrator.py",
                "qualname": "run_big_orchestrator",
                "start_line": 1,
                "end_line": 61,
                "score": 4.2,
            },
            {
                "path": "src/frostbyte/byom/jwt_check.py",
                "qualname": "handle_jwt_expiry",
                "start_line": 1,
                "end_line": 7,
                "score": 18.5,
            },
        ]

    monkeypatch.setattr(headshot.cbm_bridge, "query_cbm_inferred_candidates", _fake_cands_relevance)
    verified, _, _ = headshot._resolve_search_queries_to_targets(
        repo,
        ["jwt expiry"],
        prompt_text="fix bug handle_jwt_expiry pada byom",
        max_items=1,
    )
    assert len(verified) == 1
    assert verified[0]["path"] == "src/frostbyte/byom/jwt_check.py"
    assert verified[0]["qualname"] == "handle_jwt_expiry"

    # 2) Equal relevance score: substantial non-helper wins tie-breaker over small _get_* helper
    def _fake_cands_tie(*_a: object, **_k: object) -> list[dict[str, object]]:
        return [
            {
                "path": "src/frostbyte/byom/cache_helper.py",
                "qualname": "_get_cache_entry",
                "start_line": 1,
                "end_line": 7,
                "score": 10.0,
            },
            {
                "path": "src/frostbyte/byom/cache_sync.py",
                "qualname": "process_cache_sync",
                "start_line": 1,
                "end_line": 33,
                "score": 10.0,
            },
        ]

    monkeypatch.setattr(headshot.cbm_bridge, "query_cbm_inferred_candidates", _fake_cands_tie)
    verified_tie, _, _ = headshot._resolve_search_queries_to_targets(
        repo,
        ["cache sync"],
        prompt_text="audit cache sync pada byom",
        max_items=1,
    )
    assert len(verified_tie) == 1
    assert verified_tie[0]["path"] == "src/frostbyte/byom/cache_sync.py"
    assert verified_tie[0]["qualname"] == "process_cache_sync"


def test_d8_pack_used_requires_relevant_range_or_symbol_not_path_only(
    tmp_path: Path,
) -> None:
    """D8: USED telemetry MUST require relevant symbol or overlapping line range, not bare path coincidence."""
    ddir = tmp_path / "usage_d8"
    ddir.mkdir(parents=True)
    ws = tmp_path / "ws_d8"
    ws.mkdir(parents=True)

    # A) Negative controls on symbol+range target: wrong range, wrong symbol, outline, search, wrong edit range -> MISS
    headshot.record_headshot_pack_pending(
        sid="sid-d8-neg",
        pack_hash="hash-d8-neg",
        targets=[
            {
                "path": "src/frostbyte/headshot.py",
                "qualname": "_resolve_search_queries_to_targets",
                "start_line": 3240,
                "end_line": 3377,
                "mode": "symbol",
            }
        ],
        workspace=ws,
        max_calls=6,
        data_dir=ddir,
    )
    neg_calls = [
        ("fb_read_slices", {"requests": [{"path": "src/frostbyte/headshot.py", "start_line": 1, "end_line": 80}]}),
        ("fb_read_slices", {"requests": [{"path": "src/frostbyte/headshot.py", "symbol": "build_headshot_pack"}]}),
        ("fb_read_slices", {"requests": [{"path": "src/frostbyte/headshot.py"}]}),
        ("fb_read_slices", {"requests": [{"path": "src/frostbyte/headshot.py", "outline": True}]}),
        ("fb_batch_search", {"queries": [{"path": "src/frostbyte/headshot.py", "pattern": "score"}]}),
        (
            "fb_apply_edits",
            {"edits": [{"path": "src/frostbyte/headshot.py", "start_line": 10, "end_line": 20, "replacement": "x=1\n"}]},
        ),
    ]
    last_obs = None
    for idx, (tname, targs) in enumerate(neg_calls):
        obs = headshot.observe_headshot_tool_usage(
            sid="sid-d8-neg",
            tool_name=tname,
            args=targs,
            workspace=ws,
            hook_phase="pre",
            data_dir=ddir,
        )
        last_obs = obs
        if idx < len(neg_calls) - 1:
            assert obs is None, f"Call #{idx + 1} ({tname}) must NOT mark pack_used=True"
    assert last_obs is not None and last_obs["pack_used"] is False

    # B) Negative & positive control on tail target (Reviewer Chat.md L32-L61)
    headshot.record_headshot_pack_pending(
        sid="sid-d8-tail",
        pack_hash="hash-d8-tail",
        targets=[{"path": "Reviewer Chat.md", "start_line": 32, "end_line": 61, "mode": "tail"}],
        workspace=ws,
        max_calls=3,
        data_dir=ddir,
    )
    obs_wrong_range = headshot.observe_headshot_tool_usage(
        sid="sid-d8-tail",
        tool_name="fb_read_slices",
        args={"requests": [{"path": "Reviewer Chat.md", "start_line": 1, "end_line": 20}]},
        workspace=ws,
        hook_phase="pre",
        data_dir=ddir,
    )
    assert obs_wrong_range is None
    obs_hit_tail = headshot.observe_headshot_tool_usage(
        sid="sid-d8-tail",
        tool_name="fb_read_slices",
        args={"requests": [{"path": "Reviewer Chat.md", "start_line": 32, "end_line": 61}]},
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        data_dir=ddir,
    )
    assert obs_hit_tail is not None and obs_hit_tail["pack_used"] is True
    assert obs_hit_tail.get("match_basis") == "range"

    # C) Positive: overlapping fb_apply_edits line range marks USED
    headshot.record_headshot_pack_pending(
        sid="sid-d8-edit-range",
        pack_hash="hash-d8-edit-range",
        targets=[
            {
                "path": "src/frostbyte/headshot.py",
                "qualname": "_resolve_search_queries_to_targets",
                "start_line": 3240,
                "end_line": 3377,
                "mode": "symbol",
            }
        ],
        workspace=ws,
        data_dir=ddir,
    )
    obs_edit_range = headshot.observe_headshot_tool_usage(
        sid="sid-d8-edit-range",
        tool_name="fb_apply_edits",
        args={"edits": [{"path": "src/frostbyte/headshot.py", "start_line": 3284, "end_line": 3294, "replacement": "# ok\n"}]},
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        data_dir=ddir,
    )
    assert obs_edit_range is not None and obs_edit_range["pack_used"] is True
    assert obs_edit_range.get("match_basis") == "range"

    # D) Positive: pathless get_code_snippet with matching qualified_name marks USED via symbol
    symbol_file = ws / "src" / "frostbyte" / "headshot.py"
    symbol_file.parent.mkdir(parents=True)
    symbol_file.write_text("def _resolve_search_queries_to_targets():\n    return []\n", encoding="utf-8")
    headshot.record_headshot_pack_pending(
        sid="sid-d8-sym",
        pack_hash="hash-d8-sym",
        targets=[
            {
                "path": "src/frostbyte/headshot.py",
                "qualname": "_resolve_search_queries_to_targets",
                "start_line": 3240,
                "end_line": 3377,
                "mode": "symbol",
            }
        ],
        workspace=ws,
        data_dir=ddir,
    )
    obs_sym = headshot.observe_headshot_tool_usage(
        sid="sid-d8-sym",
        tool_name="get_code_snippet",
        args={"qualified_name": "frostbyte.headshot._resolve_search_queries_to_targets"},
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        data_dir=ddir,
    )
    assert obs_sym is not None and obs_sym["pack_used"] is True
    assert obs_sym.get("match_basis") == "symbol"

    # E) Positive: fb_apply_edits with target text proven inside target range marks USED via edit_target
    sample_file = ws / "src" / "frostbyte" / "headshot.py"
    sample_file.parent.mkdir(parents=True, exist_ok=True)
    sample_file.write_text(
        "\n".join(
            [
                "def unrelated():",
                "    return 0",
                "",
                "def _resolve_search_queries_to_targets():",
                "    ranked = []",
                "    ranked.sort()",
                "    return ranked",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    headshot.record_headshot_pack_pending(
        sid="sid-d8-edit-target",
        pack_hash="hash-d8-edit-target",
        targets=[
            {
                "path": "src/frostbyte/headshot.py",
                "qualname": "_resolve_search_queries_to_targets",
                "start_line": 4,
                "end_line": 7,
                "mode": "symbol",
            }
        ],
        workspace=ws,
        data_dir=ddir,
    )
    obs_edit_target = headshot.observe_headshot_tool_usage(
        sid="sid-d8-edit-target",
        tool_name="fb_apply_edits",
        args={"edits": [{"path": "src/frostbyte/headshot.py", "target": "    ranked.sort()", "replacement": "    ranked.sort()\n"}]},
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        data_dir=ddir,
    )
    assert obs_edit_target is not None and obs_edit_target["pack_used"] is True
    assert obs_edit_target.get("match_basis") == "edit_target"

def test_d3_false_abstain_gate_code_eval_and_fresh_prompt_matrix(
    tmp_path: Path,
) -> None:
    """D3 hardening: code-work signals outside quotes MUST override meta/eval words; fresh non-code prompts still abstain."""
    # 1) Anti-false-abstain negative tests (5 real code audit/evaluation prompts MUST NOT abstain)
    legit_code_eval_prompts = [
        "tolong evaluasi arsitektur byom, ada bug tidak?",
        "menurutmu di mana kode yang menyebabkan traceback timeout di translator?",
        "beri rekomendasi perbaikan error di gateway.py",
        "pendapatmu tentang audit keamanan supervisor.py, tolong cek kode apakah ada race condition",
        "tolong evaluasi implementasi headshot.py, apakah ada bug di ranking?",
        "halo, tolong cek kenapa src/frostbyte/byom/gateway.py timeout",
    ]
    for p in legit_code_eval_prompts:
        assert headshot._detect_non_code_abstain_reason(p) == "", f"False abstain on legitimate code prompt: {p!r}"

    # Verify end-to-end build_headshot_pack does NOT abstain on 'tolong evaluasi arsitektur byom, ada bug tidak?'
    repo = tmp_path / "repo_eval_ok"
    (repo / "src" / "frostbyte" / "byom").mkdir(parents=True)
    (repo / "src" / "frostbyte" / "byom" / "gateway.py").write_text(
        "def make_byom_handler():\n" + "    x = 1\n" * 25 + "    return x\n",
        encoding="utf-8",
    )
    pk_eval = headshot.build_headshot_pack(
        "tolong evaluasi arsitektur byom, ada bug tidak?",
        repo,
        auto_index_cbm=False,
        tier2_caller=lambda _p, **_k: {
            "action": "read",
            "targets": [{"path": "src/frostbyte/byom/gateway.py", "symbol": "make_byom_handler", "mode": "symbol", "reason": "byom arch"}],
            "reason": "byom audit",
        },
        tier2_cache_dir=tmp_path / "cache_eval_ok",
    )
    assert pk_eval.inferred_telemetry.get("abstained") is not True
    assert len(pk_eval.targets) == 1
    assert pk_eval.targets[0]["path"] == "src/frostbyte/byom/gateway.py"

    # 2) Fresh non-code / meta / quoted-example prompts (beyond P3/P4) MUST still abstain
    fresh_abstain_cases = [
        (
            'Saya butuh second opinion metodologi uji. Contoh prompt: "audit src/frostbyte/supervisor.py::run_supervisor dan src/frostbyte/cie_wake.py::scan_and_wake". Bagaimana evaluasinya?',
            "meta_second_opinion",
        ),
        (
            'Explain the example "fix src/app.py:10" in this evaluation rubric',
            "meta_second_opinion",
        ),
        (
            "menurutmu metodologi A/B testing mana yang lebih objektif untuk benchmark ini?",
            "meta_second_opinion",
        ),
        (
            "kalau saya typo di prompt, apakah sistem auto-correct mencatat ke log?",
            "meta_log_behavior_question",
        ),
        (
            "kamu paham maksud pertanyaanku tadi?",
            "meta_conversational_check",
        ),
        (
            "terima kasih banyak ya, sudah jelas",
            "meta_conversational_check",
        ),
        (
            "do you understand what I meant earlier?",
            "meta_conversational_check",
        ),
    ]
    for p, expected_reason in fresh_abstain_cases:
        got = headshot._detect_non_code_abstain_reason(p)
        assert got == expected_reason, f"Expected {expected_reason!r} for {p!r}, got {got!r}"


def test_d4_trivial_helper_force_include_when_explicitly_named(tmp_path: Path) -> None:
    """D4 note: small get_*/is_* helper <=20L MUST be accepted when explicitly named in prompt, rejected otherwise."""
    repo = tmp_path / "repo_helper_fi"
    (repo / "src" / "frostbyte" / "byom").mkdir(parents=True)
    (repo / "src" / "frostbyte" / "byom" / "routes.py").write_text(
        "def get_active_route(routes: dict, model: str) -> str:\n"
        "    if not model:\n"
        "        return 'default'\n"
        "    return str(routes.get(model, 'default'))\n",
        encoding="utf-8",
    )

    # 1) Explicitly named in prompt -> force-included (NOT rejected)
    assert headshot._is_trivial_llm_helper_symbol("get_active_route", 4, "cek perilaku get_active_route pada byom") is False
    v_pos, _, _ = headshot._verify_llm_router_targets(
        repo,
        [{"path": "src/frostbyte/byom/routes.py", "symbol": "get_active_route", "mode": "symbol", "reason": "named"}],
        prompt_text="cek perilaku get_active_route pada byom",
        max_items=3,
    )
    assert len(v_pos) == 1
    assert v_pos[0]["qualname"] == "get_active_route"

    # 2) Not named in prompt -> rejected as low_value_helper
    rel_rej: list[str] = []
    assert headshot._is_trivial_llm_helper_symbol("get_active_route", 4, "audit arsitektur byom") is True
    v_neg, _, _ = headshot._verify_llm_router_targets(
        repo,
        [{"path": "src/frostbyte/byom/routes.py", "symbol": "get_active_route", "mode": "symbol", "reason": "byom"}],
        prompt_text="audit arsitektur byom",
        max_items=3,
        relevance_rejected_out=rel_rej,
    )
    assert v_neg == []
    assert any(r.startswith("low_value_helper:") for r in rel_rej)


def test_d9_pack_used_separates_pre_attempt_from_post_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D9 (Option A): PreToolUse arg-match records used_attempted only; USED requires PostToolUse tool success."""
    from frostbyte import hook
    from frostbyte.config import Config

    ddir = tmp_path / "usage_d9"
    ddir.mkdir(parents=True)
    ws = tmp_path / "ws_d9"
    ws.mkdir(parents=True)
    target = {
        "path": "src/frostbyte/headshot.py",
        "qualname": "_resolve_search_queries_to_targets",
        "start_line": 3240,
        "end_line": 3377,
        "mode": "symbol",
    }
    matching_args = {"requests": [{"path": "src/frostbyte/headshot.py", "start_line": 3260, "end_line": 3310}]}

    # 1) PreToolUse match -> attempted only (NOT used=True yet); PostToolUse failure -> pack_used=False
    headshot.record_headshot_pack_pending(
        sid="sid-d9-fail",
        pack_hash="hash-d9-fail",
        targets=[target],
        workspace=ws,
        max_calls=1,
        data_dir=ddir,
    )
    obs_pre = headshot.observe_headshot_tool_usage(
        sid="sid-d9-fail",
        tool_name="fb_read_slices",
        args=matching_args,
        workspace=ws,
        hook_phase="pre",
        data_dir=ddir,
    )
    assert obs_pre is None, "PreToolUse must NOT finalize pack_used=True before tool execution succeeds"
    st_pre = json.loads((ddir / "headshot_usage_state.json").read_text(encoding="utf-8"))
    assert st_pre["sid-d9-fail"]["used"] is None
    assert st_pre["sid-d9-fail"]["used_attempted"] is True

    obs_post_fail = headshot.observe_headshot_tool_usage(
        sid="sid-d9-fail",
        tool_name="fb_read_slices",
        args=matching_args,
        workspace=ws,
        hook_phase="post",
        tool_ok=False,
        data_dir=ddir,
    )
    assert obs_post_fail is not None
    assert obs_post_fail["pack_used"] is False
    assert obs_post_fail["used_attempted"] is True
    assert obs_post_fail["used_success"] is False
    assert obs_post_fail["calls_checked"] == 1

    # 2) PreToolUse match -> PostToolUse success -> pack_used=True, used_attempted=True, used_success=True, calls_checked=1
    headshot.record_headshot_pack_pending(
        sid="sid-d9-ok",
        pack_hash="hash-d9-ok",
        targets=[target],
        workspace=ws,
        max_calls=4,
        data_dir=ddir,
    )
    assert (
        headshot.observe_headshot_tool_usage(
            sid="sid-d9-ok",
            tool_name="fb_read_slices",
            args=matching_args,
            workspace=ws,
            hook_phase="pre",
            data_dir=ddir,
        )
        is None
    )
    obs_post_ok = headshot.observe_headshot_tool_usage(
        sid="sid-d9-ok",
        tool_name="fb_read_slices",
        args=matching_args,
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        data_dir=ddir,
    )
    assert obs_post_ok is not None
    assert obs_post_ok["pack_used"] is True
    assert obs_post_ok["used_attempted"] is True
    assert obs_post_ok["used_success"] is True
    assert obs_post_ok["calls_checked"] == 1
    assert obs_post_ok["match_basis"] == "range"

    # 3) PreToolUse match without PostToolUse (e.g. denied/hung tool) flushed on next pack -> pack_used=False, used_attempted=True
    headshot.record_headshot_pack_pending(
        sid="sid-d9-denied",
        pack_hash="hash-d9-denied-1",
        targets=[target],
        workspace=ws,
        max_calls=4,
        data_dir=ddir,
    )
    assert (
        headshot.observe_headshot_tool_usage(
            sid="sid-d9-denied",
            tool_name="fb_read_slices",
            args=matching_args,
            workspace=ws,
            hook_phase="pre",
            data_dir=ddir,
        )
        is None
    )
    headshot.record_headshot_pack_pending(
        sid="sid-d9-denied",
        pack_hash="hash-d9-denied-2",
        targets=[target],
        workspace=ws,
        max_calls=4,
        data_dir=ddir,
    )
    events_raw = [
        json.loads(line)
        for line in (ddir / "headshot_events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    denied_ev = [e for e in events_raw if e.get("pack_hash") == "hash-d9-denied-1"]
    assert len(denied_ev) == 1
    assert denied_ev[0]["pack_used"] is False
    assert denied_ev[0]["used_attempted"] is True
    assert denied_ev[0]["used_success"] is False

    # 4) End-to-end hook.process_hook_payload (PreToolUse) + hook.handle_post_tool_use with isError=True vs normal output
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(ddir))
    cfg = Config.from_env()
    headshot.record_headshot_pack_pending(
        sid="sid-d9-hook",
        pack_hash="hash-d9-hook",
        targets=[target],
        workspace=ws,
        max_calls=2,
        data_dir=ddir,
    )
    hook.process_hook_payload(
        {
            "hookEventName": "PreToolUse",
            "conversationId": "sid-d9-hook",
            "workspacePath": str(ws),
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {"ServerName": "frostbyte", "ToolName": "fb_read_slices", "Arguments": matching_args},
            },
        },
        config=cfg,
    )
    st_h1 = json.loads((ddir / "headshot_usage_state.json").read_text(encoding="utf-8"))
    assert st_h1["sid-d9-hook"]["used"] is None
    assert st_h1["sid-d9-hook"]["used_attempted"] is True

    # Failed PostToolUse (isError=True) -> MUST NOT mark used=True; stays pending for retry (<max_calls)
    hook.handle_post_tool_use(
        {
            "conversationId": "sid-d9-hook",
            "workspacePath": str(ws),
            "toolName": "call_mcp_tool",
            "toolInput": {"ServerName": "frostbyte", "ToolName": "fb_read_slices", "Arguments": matching_args},
            "toolResponse": {"isError": True, "output": "Error: file not found"},
        },
        config=cfg,
    )
    st_h2 = json.loads((ddir / "headshot_usage_state.json").read_text(encoding="utf-8"))
    assert st_h2["sid-d9-hook"]["used"] is None
    assert st_h2["sid-d9-hook"]["used_attempted"] is True
    assert st_h2["sid-d9-hook"]["used_success"] is False

    # Retry succeeds -> marks used=True, used_success=True
    hook.handle_post_tool_use(
        {
            "conversationId": "sid-d9-hook",
            "workspacePath": str(ws),
            "toolName": "call_mcp_tool",
            "toolInput": {"ServerName": "frostbyte", "ToolName": "fb_read_slices", "Arguments": matching_args},
            "toolResponse": {"output": "### src/frostbyte/headshot.py:3260-3310\n3260:     raw_picked = []"},
        },
        config=cfg,
    )
    st_h3 = json.loads((ddir / "headshot_usage_state.json").read_text(encoding="utf-8"))
    assert st_h3["sid-d9-hook"]["used"] is True
    assert st_h3["sid-d9-hook"]["used_attempted"] is True
    assert st_h3["sid-d9-hook"]["used_success"] is True

    # 5) _infer_post_tool_success rejects explicit tool errors but never false-positives on code containing 'error'
    assert hook._infer_post_tool_success({"toolResponse": "Read-before-edit gate: lines 1-10 not read"}) is False
    assert hook._infer_post_tool_success({"toolResponse": {"exit_code": 1, "output": "boom"}}) is False
    assert hook._infer_post_tool_success({"toolResponse": "### src/foo.py:1-10\n1: def handle_error():\n2:     return 'error'"}) is True


def test_slow_file_discovery_does_not_drop_explicit_line_anchors_into_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: slow file discovery (>300ms) MUST NOT pre-exhaust deadline_ms and drop explicit anchors to skip."""
    from frostbyte import tactical_briefing

    repo = _make_sample_repo(tmp_path)
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(tmp_path / "empty_cbm"))
    cbm_bridge.invalidate_cbm_db_cache()

    # 1) Empty fake .git/ directory (no HEAD) must NOT spawn git ls-files
    with mock.patch("frostbyte.tactical_briefing.subprocess.run") as m_git:
        files = tactical_briefing.discover_known_files_fast(repo)
    assert m_git.call_count == 0
    assert "src/app/calc.py" in files

    # 2) Even if discover_known_files_fast takes 500ms (> 300ms deadline), explicit line anchors MUST still resolve
    orig_discover = headshot.discover_known_files_fast
    fake_now = [100.0]

    def _fake_perf_counter() -> float:
        return fake_now[0]

    def _slow_discover(*args: object, **kwargs: object) -> list[str]:
        res = orig_discover(*args, **kwargs)
        fake_now[0] += 0.50  # simulate 500ms slow git/disk discovery
        return res

    monkeypatch.setattr(headshot.time, "perf_counter", _fake_perf_counter)
    monkeypatch.setattr(headshot, "discover_known_files_fast", _slow_discover)
    padding = "Catatan konteks panjang untuk audit menyeluruh. " * 36
    prompt = f"{padding}\nPeriksa bug di calc.py:4-8 dan test eksplisit tests/test_calc.py:3."
    pack = headshot.build_headshot_pack(prompt, repo, auto_index_cbm=False, deadline_ms=300.0)
    assert pack.has_content is True
    assert pack.source == "ast"
    assert pack.inferred_telemetry.get("tier2_action") == "read"
    paths = [t["path"] for t in pack.targets]
    assert "src/app/calc.py" in paths
    assert "tests/test_calc.py" in paths


def test_d10_post_tool_structured_content_block_errors_rejected_without_source_false_positives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D10: Structured MCP content blocks with explicit error prefixes or nested error flags MUST mark tool_ok=False."""
    from frostbyte import hook
    from frostbyte.config import Config

    # 1) Negative cases: structured content-block and nested-result errors -> False
    assert (
        hook._infer_post_tool_success(
            {"toolResponse": {"content": [{"type": "text", "text": "Error: file not found"}]}}
        )
        is False
    )
    assert (
        hook._infer_post_tool_success(
            {"toolResponse": [{"type": "text", "text": "Error: file not found"}]}
        )
        is False
    )
    assert (
        hook._infer_post_tool_success(
            {"toolResponse": {"result": {"content": [{"type": "text", "text": "Error: permission denied"}]}}}
        )
        is False
    )
    assert (
        hook._infer_post_tool_success(
            {"toolResponse": {"result": {"isError": True, "content": [{"type": "text", "text": "normal text"}]}}}
        )
        is False
    )
    assert (
        hook._infer_post_tool_success(
            {"toolResponse": {"content": [{"type": "text", "isError": True, "text": "blocked"}]}}
        )
        is False
    )
    assert (
        hook._infer_post_tool_success(
            {"toolResponse": {"content": [{"type": "text", "text": "Read-before-edit gate: lines 10-20 not read"}]}}
        )
        is False
    )

    # 2) Positive controls: source code containing 'error' identifiers/literals MUST remain True
    assert (
        hook._infer_post_tool_success(
            {
                "toolResponse": {
                    "content": [
                        {
                            "type": "text",
                            "text": "### src/app.py:1-5\n1: def error_handler():\n2:     return 'Error: sample'",
                        }
                    ]
                }
            }
        )
        is True
    )
    assert (
        hook._infer_post_tool_success(
            {"toolResponse": {"content": [{"type": "text", "text": "def error_handler():\n    return 'error'"}]}}
        )
        is True
    )
    assert (
        hook._infer_post_tool_success(
            {"toolResponse": {"result": {"content": [{"type": "text", "text": "Applied 1 edit(s) to src/app.py"}]}}}
        )
        is True
    )

    # 3) End-to-end PreToolUse -> PostToolUse with content-block error -> used_success=False, pack_used=False
    ddir = tmp_path / "usage_d10"
    ddir.mkdir(parents=True)
    ws = tmp_path / "ws_d10"
    ws.mkdir(parents=True)
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(ddir))
    cfg = Config.from_env()
    target = {
        "path": "src/example.py",
        "qualname": "important",
        "start_line": 100,
        "end_line": 120,
        "mode": "symbol",
    }
    read_args = {"requests": [{"path": "src/example.py", "start_line": 100, "end_line": 120}]}

    headshot.record_headshot_pack_pending(
        sid="sid-d10-err",
        pack_hash="hash-d10-err",
        targets=[target],
        workspace=ws,
        max_calls=1,
        data_dir=ddir,
    )
    hook.process_hook_payload(
        {
            "hookEventName": "PreToolUse",
            "conversationId": "sid-d10-err",
            "workspacePath": str(ws),
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {"ServerName": "frostbyte", "ToolName": "fb_read_slices", "Arguments": read_args},
            },
        },
        config=cfg,
    )
    hook.handle_post_tool_use(
        {
            "conversationId": "sid-d10-err",
            "workspacePath": str(ws),
            "toolName": "call_mcp_tool",
            "toolInput": {"ServerName": "frostbyte", "ToolName": "fb_read_slices", "Arguments": read_args},
            "toolResponse": {"content": [{"type": "text", "text": "Error: file not found"}]},
        },
        config=cfg,
    )
    st = json.loads((ddir / "headshot_usage_state.json").read_text(encoding="utf-8"))
    assert st["sid-d10-err"]["used"] is False
    assert st["sid-d10-err"]["used_attempted"] is True
    assert st["sid-d10-err"]["used_success"] is False

    events = [
        json.loads(line)
        for line in (ddir / "headshot_events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    err_ev = [e for e in events if e.get("pack_hash") == "hash-d10-err"]
    assert len(err_ev) == 1
    assert err_ev[0]["pack_used"] is False
    assert err_ev[0]["used_attempted"] is True
    assert err_ev[0]["used_success"] is False

    # 4) End-to-end positive control: content-block returning source code containing error_handler -> used_success=True
    headshot.record_headshot_pack_pending(
        sid="sid-d10-ok",
        pack_hash="hash-d10-ok",
        targets=[target],
        workspace=ws,
        max_calls=1,
        data_dir=ddir,
    )
    hook.process_hook_payload(
        {
            "hookEventName": "PreToolUse",
            "conversationId": "sid-d10-ok",
            "workspacePath": str(ws),
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {"ServerName": "frostbyte", "ToolName": "fb_read_slices", "Arguments": read_args},
            },
        },
        config=cfg,
    )
    hook.handle_post_tool_use(
        {
            "conversationId": "sid-d10-ok",
            "workspacePath": str(ws),
            "toolName": "call_mcp_tool",
            "toolInput": {"ServerName": "frostbyte", "ToolName": "fb_read_slices", "Arguments": read_args},
            "toolResponse": {
                "content": [
                    {"type": "text", "text": "### src/example.py:100-120\n100: def error_handler():\n101:     return 'error'"}
                ]
            },
        },
        config=cfg,
    )
    st_ok = json.loads((ddir / "headshot_usage_state.json").read_text(encoding="utf-8"))
    assert st_ok["sid-d10-ok"]["used"] is True
    assert st_ok["sid-d10-ok"]["used_attempted"] is True
    assert st_ok["sid-d10-ok"]["used_success"] is True


def test_d11_text_targeted_edit_requires_proven_overlap_with_target_not_same_file_coincidence(
    tmp_path: Path,
) -> None:
    """D11: Text-targeted edits on coordinated targets MUST prove on-disk overlap (respecting pre-edit & line shifts)."""
    # 1) Direct helper reproducer: bare path + has_target_text without proven span MUST fail on coordinated target
    call_bare = {
        "path": "src/example.py",
        "kind": "edit",
        "symbol": "",
        "start_line": 0,
        "end_line": 0,
        "has_target_text": True,
    }
    target_coord = {
        "path": "src/example.py",
        "symbols": ["important"],
        "start_line": 100,
        "end_line": 120,
    }
    assert headshot._match_usage_spec_to_target(call_bare, target_coord) == (False, "", [])

    ddir = tmp_path / "usage_d11"
    ddir.mkdir(parents=True)
    ws = tmp_path / "ws_d11"
    example_py = ws / "src" / "example.py"
    example_py.parent.mkdir(parents=True, exist_ok=True)
    base_lines = [
        "def unrelated():",
        "    x = 0",
        "    return 1",
        "",
    ] + [f"# spacer {i}" for i in range(1, 16)] + [
        "def important():",
        "    x = 0",
        "    return 100",
        "",
    ]
    # unrelated: L1-L3; important: L20-L22
    example_py.write_text("\n".join(base_lines), encoding="utf-8")
    target_important = {
        "path": "src/example.py",
        "qualname": "important",
        "start_line": 20,
        "end_line": 22,
        "mode": "symbol",
    }

    # 2) Negative: pack targets important (A), edit targets unrelated (B) in same file -> MUST NOT mark USED
    headshot.record_headshot_pack_pending(
        sid="sid-d11-neg-fn-b",
        pack_hash="hash-d11-neg-fn-b",
        targets=[target_important],
        workspace=ws,
        max_calls=1,
        data_dir=ddir,
    )
    edit_b_args = {
        "edits": [
            {
                "path": "src/example.py",
                "target": "def unrelated():\n    x = 0\n    return 1",
                "replacement": "def unrelated():\n    x = 0\n    return 2",
            }
        ]
    }
    obs_b_pre = headshot.observe_headshot_tool_usage(
        sid="sid-d11-neg-fn-b",
        tool_name="fb_apply_edits",
        args=edit_b_args,
        workspace=ws,
        hook_phase="pre",
        data_dir=ddir,
    )
    assert obs_b_pre is not None and obs_b_pre["pack_used"] is False
    assert obs_b_pre["used_success"] is False

    # Same negative case with max_calls=2 so PostToolUse also runs after actual disk edit
    headshot.record_headshot_pack_pending(
        sid="sid-d11-neg-fn-b-post",
        pack_hash="hash-d11-neg-fn-b-post",
        targets=[target_important],
        workspace=ws,
        max_calls=2,
        data_dir=ddir,
    )
    assert (
        headshot.observe_headshot_tool_usage(
            sid="sid-d11-neg-fn-b-post",
            tool_name="fb_apply_edits",
            args=edit_b_args,
            workspace=ws,
            hook_phase="pre",
            data_dir=ddir,
        )
        is None
    )
    # Apply the edit to disk so target text changes
    example_py.write_text(
        example_py.read_text(encoding="utf-8").replace("return 1\n", "return 2\n", 1),
        encoding="utf-8",
    )
    obs_b_post = headshot.observe_headshot_tool_usage(
        sid="sid-d11-neg-fn-b-post",
        tool_name="fb_apply_edits",
        args=edit_b_args,
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        data_dir=ddir,
    )
    assert obs_b_post is None
    st_b = json.loads((ddir / "headshot_usage_state.json").read_text(encoding="utf-8"))
    assert st_b["sid-d11-neg-fn-b-post"]["used"] is None
    assert not st_b["sid-d11-neg-fn-b-post"].get("used_success")
    assert not st_b["sid-d11-neg-fn-b-post"].get("used_attempted")

    # 3) Positive: pack targets important (A), edit targets A; pre-edit proof survives disk replacement at PostToolUse
    example_py.write_text("\n".join(base_lines), encoding="utf-8")
    headshot.record_headshot_pack_pending(
        sid="sid-d11-pos-fn-a",
        pack_hash="hash-d11-pos-fn-a",
        targets=[target_important],
        workspace=ws,
        max_calls=2,
        data_dir=ddir,
    )
    edit_a_args = {
        "edits": [
            {
                "path": "src/example.py",
                "target": "    return 100",
                "replacement": "    val = 200\n    return val",
            }
        ]
    }
    assert (
        headshot.observe_headshot_tool_usage(
            sid="sid-d11-pos-fn-a",
            tool_name="fb_apply_edits",
            args=edit_a_args,
            workspace=ws,
            hook_phase="pre",
            data_dir=ddir,
        )
        is None
    )
    # Simulate real edit mutation on disk BEFORE PostToolUse (target text no longer exists on disk)
    example_py.write_text(
        example_py.read_text(encoding="utf-8").replace("    return 100", "    val = 200\n    return val", 1),
        encoding="utf-8",
    )
    obs_a_post = headshot.observe_headshot_tool_usage(
        sid="sid-d11-pos-fn-a",
        tool_name="fb_apply_edits",
        args=edit_a_args,
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        data_dir=ddir,
    )
    assert obs_a_post is not None
    assert obs_a_post["pack_used"] is True
    assert obs_a_post["used_attempted"] is True
    assert obs_a_post["used_success"] is True
    assert obs_a_post["match_basis"] == "edit_target"

    # 4) Line shift resilience: prepend 18 lines so unrelated now sits at L19-21 (stale range!) and important shifts to L38-40
    shifted_lines = [f"# header {i}" for i in range(1, 19)] + base_lines
    example_py.write_text("\n".join(shifted_lines), encoding="utf-8")
    headshot.record_headshot_pack_pending(
        sid="sid-d11-shift",
        pack_hash="hash-d11-shift",
        targets=[target_important],  # still carries stale L20-L22 + symbol 'important'
        workspace=ws,
        max_calls=3,
        data_dir=ddir,
    )
    # Editing unrelated (now occupying stale L19-21!) MUST NOT falsely match 'important'
    assert (
        headshot.observe_headshot_tool_usage(
            sid="sid-d11-shift",
            tool_name="fb_apply_edits",
            args=edit_b_args,
            workspace=ws,
            hook_phase="pre",
            data_dir=ddir,
        )
        is None
    )
    assert (
        headshot.observe_headshot_tool_usage(
            sid="sid-d11-shift",
            tool_name="fb_apply_edits",
            args=edit_b_args,
            workspace=ws,
            hook_phase="post",
            tool_ok=True,
            data_dir=ddir,
        )
        is None
    )
    # Editing important (now shifted to L38-40) MUST match via live AST symbol range
    assert (
        headshot.observe_headshot_tool_usage(
            sid="sid-d11-shift",
            tool_name="fb_apply_edits",
            args=edit_a_args,
            workspace=ws,
            hook_phase="pre",
            data_dir=ddir,
        )
        is None
    )
    example_py.write_text(
        example_py.read_text(encoding="utf-8").replace("    return 100", "    return 300", 1),
        encoding="utf-8",
    )
    obs_shift_ok = headshot.observe_headshot_tool_usage(
        sid="sid-d11-shift",
        tool_name="fb_apply_edits",
        args=edit_a_args,
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        data_dir=ddir,
    )
    assert obs_shift_ok is not None
    assert obs_shift_ok["pack_used"] is True
    assert obs_shift_ok["match_basis"] == "edit_target"

    # 5) Negative: ambiguous target text appearing in both unrelated & important without replace_all -> NOT USED
    example_py.write_text("\n".join(base_lines), encoding="utf-8")
    headshot.record_headshot_pack_pending(
        sid="sid-d11-ambig",
        pack_hash="hash-d11-ambig",
        targets=[target_important],
        workspace=ws,
        max_calls=1,
        data_dir=ddir,
    )
    obs_ambig = headshot.observe_headshot_tool_usage(
        sid="sid-d11-ambig",
        tool_name="fb_apply_edits",
        args={"edits": [{"path": "src/example.py", "target": "    x = 0", "replacement": "    x = 1"}]},
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        data_dir=ddir,
    )
    assert obs_ambig is not None
    assert obs_ambig["pack_used"] is False
    assert obs_ambig["used_success"] is False

    # 6) Negative: missing/unreadable file (no proof available) -> NOT USED
    headshot.record_headshot_pack_pending(
        sid="sid-d11-missing",
        pack_hash="hash-d11-missing",
        targets=[{"path": "src/missing.py", "qualname": "important", "start_line": 10, "end_line": 20, "mode": "symbol"}],
        workspace=ws,
        max_calls=1,
        data_dir=ddir,
    )
    obs_missing = headshot.observe_headshot_tool_usage(
        sid="sid-d11-missing",
        tool_name="fb_apply_edits",
        args={"edits": [{"path": "src/missing.py", "target": "return 1", "replacement": "return 2"}]},
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        data_dir=ddir,
    )
    assert obs_missing is not None
    assert obs_missing["pack_used"] is False
    assert obs_missing["used_success"] is False

    # 7) Positive controls: whole-file target & explicit overlapping range remain valid
    headshot.record_headshot_pack_pending(
        sid="sid-d11-whole",
        pack_hash="hash-d11-whole",
        targets=[{"path": "src/example.py", "start_line": 0, "end_line": 0, "mode": "file"}],
        workspace=ws,
        max_calls=1,
        data_dir=ddir,
    )
    obs_whole = headshot.observe_headshot_tool_usage(
        sid="sid-d11-whole",
        tool_name="fb_apply_edits",
        args={"edits": [{"path": "src/example.py", "target": "    return 1", "replacement": "    return 2"}]},
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        data_dir=ddir,
    )
    assert obs_whole is not None and obs_whole["pack_used"] is True
    assert obs_whole["match_basis"] == "edit_path"

    headshot.record_headshot_pack_pending(
        sid="sid-d11-range",
        pack_hash="hash-d11-range",
        targets=[target_important],
        workspace=ws,
        max_calls=1,
        data_dir=ddir,
    )
    obs_range = headshot.observe_headshot_tool_usage(
        sid="sid-d11-range",
        tool_name="fb_apply_edits",
        args={"edits": [{"path": "src/example.py", "start_line": 21, "end_line": 22, "replacement": "    return 9\n"}]},
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        data_dir=ddir,
    )
    assert obs_range is not None and obs_range["pack_used"] is True
    assert obs_range["match_basis"] == "range"


def test_pack_usage_complementary_verbatim_gap_no_false_miss(tmp_path: Path) -> None:
    from frostbyte import headshot_anti_reread

    ws = tmp_path / "dpll_ws"
    ddir = tmp_path / "data"
    (ws / "src").mkdir(parents=True)
    main_cpp = ws / "src" / "main.cpp"
    lines = [f"int v{i} = {i};" for i in range(1, 101)]
    main_cpp.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _deliver_verbatim(sid_v: str, ph_v: str) -> None:
        from frostbyte import edit_guards

        sig = edit_guards._file_sig(main_cpp)
        blk1 = "\n".join(f"{i}: {lines[i-1]}" for i in range(20, 41))
        blk2 = "\n".join(f"{i}: {lines[i-1]}" for i in range(60, 81))
        rec = headshot_anti_reread.record_delivered_headshot_evidence(
            sid=sid_v,
            pack_hash=ph_v,
            verified_render_slices=[
                {
                    "path": "src/main.cpp",
                    "abs_path": str(main_cpp.resolve()),
                    "start_line": 20,
                    "end_line": 40,
                    "total_lines": len(lines),
                    "read_sig": sig,
                    "credit_eligible": True,
                    "block": blk1,
                },
                {
                    "path": "src/main.cpp",
                    "abs_path": str(main_cpp.resolve()),
                    "start_line": 60,
                    "end_line": 80,
                    "total_lines": len(lines),
                    "read_sig": sig,
                    "credit_eligible": True,
                    "block": blk2,
                },
            ],
            verify_payload=blk1 + "\n\n" + blk2,
            workspace=ws,
            data_dir=ddir,
        )
        assert len(rec) == 2

    # 1. Positive: unchanged delivered verbatim L20-L40 & L60-L80; model reads uncovered gap L41-L59
    #    -> honestly classified as complementary_read_observed (pack_used=None, NOT inflated to used=True, NOT miss!)
    _deliver_verbatim("sid-comp-ok", "hash-comp-ok")
    headshot.append_headshot_event(
        prompt="Jelaskan sweep pada main.cpp",
        workspace=ws,
        sid="sid-comp-ok",
        event_type="pre_invocation",
        injected=True,
        pack_hash="hash-comp-ok",
        source="inferred_t2",
        inferred_mode="llm_search_resolver",
        target_count=2,
        verbatim_slice_count=2,
        credited_slices_count=2,
        data_dir=ddir,
    )
    headshot.record_headshot_pack_pending(
        sid="sid-comp-ok",
        pack_hash="hash-comp-ok",
        targets=[
            {"path": "src/main.cpp", "start_line": 20, "end_line": 40, "mode": "range"},
            {"path": "src/main.cpp", "start_line": 60, "end_line": 80, "mode": "range"},
        ],
        delivered_verbatim_slices=[
            {"path": "src/main.cpp", "start_line": 20, "end_line": 40, "credit_eligible": True},
            {"path": "src/main.cpp", "start_line": 60, "end_line": 80, "credit_eligible": True},
        ],
        workspace=ws,
        max_calls=2,
        data_dir=ddir,
    )
    gap_args = {"requests": [{"path": "src/main.cpp", "start_line": 41, "end_line": 59}]}
    assert headshot.observe_headshot_tool_usage(
        sid="sid-comp-ok",
        tool_name="fb_read_slices",
        args=gap_args,
        workspace=ws,
        hook_phase="pre",
        data_dir=ddir,
    ) is None
    post_obs = headshot.observe_headshot_tool_usage(
        sid="sid-comp-ok",
        tool_name="fb_read_slices",
        args=gap_args,
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        tool_response_text="### src/main.cpp:41-59 (of 100)\n41: int v41 = 41;\n42: int v42 = 42;\n",
        data_dir=ddir,
    )
    assert post_obs is not None
    assert post_obs["pack_used"] is None
    assert post_obs["pack_usage_status"] == "complementary_read_observed"
    assert post_obs["delivered_verbatim"] is True
    assert post_obs["tool_overlap_verified"] is False
    assert post_obs["complementary_read_observed"] is True
    assert post_obs["answer_contribution"] == "unreviewed"
    assert post_obs["match_basis"] == "complementary_verbatim_gap"

    loaded = headshot.load_headshot_log(data_dir=ddir, limit=20)
    ev_ok = next(e for e in loaded["events"] if e.get("sid") == "sid-comp-ok")
    assert ev_ok["pack_used"] is None
    assert ev_ok["pack_usage_status"] == "complementary_read_observed"
    assert ev_ok["delivered_verbatim"] is True
    assert ev_ok["tool_overlap_verified"] is False
    assert ev_ok["complementary_read_observed"] is True
    assert ev_ok["answer_contribution"] == "unreviewed"
    assert loaded["summary"]["usage"]["used"] == 0
    assert loaded["summary"]["usage"]["complementary_read_observed"] == 1
    assert loaded["summary"]["usage"]["miss"] == 0

    # 2. Negative (different SID): evidence delivered to sid-other must NOT credit sid-diff
    _deliver_verbatim("sid-other-owner", "hash-other-owner")
    headshot.record_headshot_pack_pending(
        sid="sid-diff",
        pack_hash="hash-diff",
        targets=[{"path": "src/main.cpp", "start_line": 20, "end_line": 40, "mode": "range"}],
        delivered_verbatim_slices=[{"path": "src/main.cpp", "start_line": 20, "end_line": 40, "credit_eligible": True}],
        workspace=ws,
        max_calls=1,
        data_dir=ddir,
    )
    diff_obs = headshot.observe_headshot_tool_usage(
        sid="sid-diff",
        tool_name="fb_read_slices",
        args=gap_args,
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        tool_response_text="### src/main.cpp:41-59 (of 100)\n41: int v41 = 41;\n",
        data_dir=ddir,
    )
    assert diff_obs is not None
    assert diff_obs["pack_used"] is None
    assert diff_obs["pack_usage_status"] == "not_observed"
    assert diff_obs["complementary_read_observed"] is False

    # 3. Negative (disk content mutated after delivery): must NOT count as complementary_read_observed
    _deliver_verbatim("sid-mutated", "hash-mutated")
    headshot.record_headshot_pack_pending(
        sid="sid-mutated",
        pack_hash="hash-mutated",
        targets=[{"path": "src/main.cpp", "start_line": 20, "end_line": 40, "mode": "range"}],
        delivered_verbatim_slices=[{"path": "src/main.cpp", "start_line": 20, "end_line": 40, "credit_eligible": True}],
        workspace=ws,
        max_calls=1,
        data_dir=ddir,
    )
    main_cpp.write_text("\n".join(f"int v{i} = {i + 1};" for i in range(1, 101)) + "\n", encoding="utf-8")
    mut_obs = headshot.observe_headshot_tool_usage(
        sid="sid-mutated",
        tool_name="fb_read_slices",
        args=gap_args,
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        tool_response_text="### src/main.cpp:41-59 (of 100)\n41: int v41 = 42;\n",
        data_dir=ddir,
    )
    assert mut_obs is not None
    assert mut_obs["pack_used"] is None
    assert mut_obs["pack_usage_status"] == "not_observed"
    assert mut_obs["complementary_read_observed"] is False
    # Restore original content for subsequent checks
    main_cpp.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 4. Negative: error response / search / outline / unrelated file -> not_observed (NOT used=True, NOT complementary!)
    _deliver_verbatim("sid-comp-neg", "hash-comp-neg")
    headshot.record_headshot_pack_pending(
        sid="sid-comp-neg",
        pack_hash="hash-comp-neg",
        targets=[{"path": "src/main.cpp", "start_line": 20, "end_line": 40, "mode": "range"}],
        delivered_verbatim_slices=[{"path": "src/main.cpp", "start_line": 20, "end_line": 40, "credit_eligible": True}],
        workspace=ws,
        max_calls=4,
        data_dir=ddir,
    )
    assert headshot.observe_headshot_tool_usage(
        sid="sid-comp-neg",
        tool_name="fb_read_slices",
        args=gap_args,
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        tool_response_text="### src/main.cpp\n[error: file not found]\n",
        data_dir=ddir,
    ) is None
    assert headshot.observe_headshot_tool_usage(
        sid="sid-comp-neg",
        tool_name="fb_batch_search",
        args={"queries": [{"path": "src/main.cpp", "pattern": "v41"}]},
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        tool_response_text="src/main.cpp:41:int v41 = 41;\n",
        data_dir=ddir,
    ) is None
    assert headshot.observe_headshot_tool_usage(
        sid="sid-comp-neg",
        tool_name="fb_read_slices",
        args={"requests": [{"path": "src/main.cpp", "outline": True}]},
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        tool_response_text="### src/main.cpp (outline)\n[OUTLINE — NAVIGATION ONLY]\n",
        data_dir=ddir,
    ) is None
    unobs_end = headshot.observe_headshot_tool_usage(
        sid="sid-comp-neg",
        tool_name="fb_read_slices",
        args={"requests": [{"path": "src/other.cpp", "start_line": 1, "end_line": 20}]},
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        tool_response_text="### src/other.cpp:1-20 (of 20)\n1: int z = 0;\n",
        data_dir=ddir,
    )
    assert unobs_end is not None
    assert unobs_end["pack_used"] is None
    assert unobs_end["pack_usage_status"] == "not_observed"
    assert unobs_end["complementary_read_observed"] is False
    assert unobs_end["tool_overlap_verified"] is False

    # 5. Negative: duplicate delivered read on verbatim pack STILL marks miss (duplicate_delivered_read)
    _deliver_verbatim("sid-dup-verb", "hash-dup-verb")
    headshot.record_headshot_pack_pending(
        sid="sid-dup-verb",
        pack_hash="hash-dup-verb",
        targets=[{"path": "src/main.cpp", "start_line": 20, "end_line": 40, "mode": "range"}],
        delivered_verbatim_slices=[{"path": "src/main.cpp", "start_line": 20, "end_line": 40, "credit_eligible": True}],
        workspace=ws,
        max_calls=1,
        data_dir=ddir,
    )
    dup_obs = headshot.observe_headshot_tool_usage(
        sid="sid-dup-verb",
        tool_name="fb_read_slices",
        args={"requests": [{"path": "src/main.cpp", "start_line": 20, "end_line": 40}]},
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        tool_response_text="[REUSED — ALREADY IN ACTIVE HEAD-SHOT CONTEXT]",
        data_dir=ddir,
    )
    assert dup_obs is not None and dup_obs["pack_used"] is False
    assert dup_obs["match_basis"] == "duplicate_delivered_read"

    # 6. Negative: WITHOUT delivered_verbatim_slices, non-overlapping gap read remains miss (D8 preserved)
    headshot.record_headshot_pack_pending(
        sid="sid-no-verbatim",
        pack_hash="hash-no-verbatim",
        targets=[{"path": "src/main.cpp", "start_line": 20, "end_line": 40, "mode": "range"}],
        workspace=ws,
        max_calls=1,
        data_dir=ddir,
    )
    no_verb_obs = headshot.observe_headshot_tool_usage(
        sid="sid-no-verbatim",
        tool_name="fb_read_slices",
        args=gap_args,
        workspace=ws,
        hook_phase="post",
        tool_ok=True,
        tool_response_text="### src/main.cpp:41-59 (of 100)\n41: int v41 = 41;\n",
        data_dir=ddir,
    )
    assert no_verb_obs is not None and no_verb_obs["pack_used"] is False
    assert no_verb_obs.get("pack_usage_status") == "miss"

