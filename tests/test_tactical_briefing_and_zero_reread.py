from __future__ import annotations

import json
from pathlib import Path
import sys

from frostbyte.composite_tools import apply_edits
from frostbyte.edit_guards import ReadTracker
from frostbyte.epoch_memory import extract_structured_memory, render_epoch_memory_block
from frostbyte.post_compact_continuity import _STRIP_WRAPPER_RES
from frostbyte.prompt_improve import improve_prompt, should_trigger_tactical_briefing
from frostbyte.tactical_briefing import build_tactical_briefing

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_zero_reread_verify_fail_attaches_failing_test_and_unlocks_gate1(tmp_path: Path) -> None:
    """When fb_apply_edits(verify=...) fails, the failing test body is auto-attached and
    registered in ReadTracker so the immediate next fix edit passes Gate #1 without re-read."""
    src_dir = tmp_path / "src"
    tst_dir = tmp_path / "tests"
    src_dir.mkdir()
    tst_dir.mkdir()

    calc_py = src_dir / "calc.py"
    calc_py.write_text("def double(x: int) -> int:\n    return x * 2\n", encoding="utf-8")
    test_py = tst_dir / "test_calc.py"
    test_py.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))\n"
        "from calc import double\n\n"
        "def test_double() -> None:\n"
        "    assert double(3) == 6\n",
        encoding="utf-8",
    )

    tracker = ReadTracker()
    # Agent read ONLY src/calc.py beforehand — NEVER read tests/test_calc.py!
    tracker.record_raw(calc_py, 1, 2)

    py_exe = f'"{sys.executable}"'
    res_fail = apply_edits(
        [{"path": "src/calc.py", "target": "return x * 2", "replacement": "return x * 3"}],
        root=tmp_path,
        read_tracker=tracker,
        require_raw_read=True,
        verify=f"{py_exe} -m pytest -q tests/test_calc.py",
    )
    assert res_fail["applied"] == 1
    assert res_fail["verify"]["passed"] is False
    diag_out = res_fail["verify"]["output"]
    assert "tests/test_calc.py" in diag_out
    assert "def test_double" in diag_out

    # Immediately edit tests/test_calc.py WITHOUT any extra fb_read_slices call -> Gate #1 MUST pass!
    res_fix = apply_edits(
        [{"path": "tests/test_calc.py", "target": "assert double(3) == 6", "replacement": "assert double(3) == 9"}],
        root=tmp_path,
        read_tracker=tracker,
        require_raw_read=True,
        verify=f"{py_exe} -m pytest -q tests/test_calc.py",
    )
    assert res_fix.get("error") is None
    assert res_fix["applied"] == 1
    assert res_fix["verify"]["passed"] is True


def test_epoch_memory_filters_hook_noise_tables_questions_and_bare_ms_dumps() -> None:
    """Live Git State hooks, Mini-Team headers, markdown tables, rhetorical questions, and
    pasted telemetry latency tables must not pollute Epoch Memory while real facts survive."""
    noisy_report = "\n".join([
        "[FrostByte Live Git State | fb_sid=abc] LIVE NOW: 70c9524 (main, +0/-0, clean). STRICT RULE: Prior-turn git/working-tree status is STALE. NEVER claim uncommitted.",
        "[FrostByte Live Git State | fb_sid=abc] LIVE NOW: 4457aeb (main, +0/-0, clean). STRICT RULE: Do NOT assert git/working-tree from earlier turns.",
        "[FrostByte Mini-Team | Gather -> Execute -> Verify | prespin=none | fb_sid=abc]",
        "| **#2 Continuity** | 5.943 vs 55.941 | Keputusan belum final |",
        "Mau saya lanjutkan dengan keputusan Tahap 1 sekarang?",
        "16:04:48\troutine_tool shaped\t170,404\t17,657ms",
        "16:05:07\troutine_tool shaped\t160,327\t40,937ms",
        "16:05:49\ttool_error shaped\t147,058\t29,687ms",
        "16:06:21\troutine_tool shaped\t137,305\t29,782ms",
        "DECISION: Gunakan Tactical Pointer Briefing lokal + Scout AST-verified.",
        "CONSTRAINTS: Jangan ubah thinkingConfig mid-session karena merusak prefix cache.",
        "Commit 7b40506 verified on src/frostbyte/tactical_briefing.py with 91.42% cache hit and 520 passed.",
    ])

    mem = extract_structured_memory(noisy_report, source="model_reply")
    joined_constraints = "\n".join(mem["constraints"])
    joined_decisions = "\n".join(mem["decisions"])

    assert "Live Git State" not in joined_constraints
    assert "STRICT RULE" not in joined_constraints
    assert "Mini-Team" not in joined_constraints
    assert "| **#2" not in joined_decisions
    assert "Mau saya lanjutkan" not in joined_decisions
    assert "17,657ms" not in mem["numbers"]
    assert "40,937ms" not in mem["numbers"]

    # All 5 protected fact classes survive
    assert any("Tactical Pointer Briefing" in d for d in mem["decisions"])
    assert any("thinkingConfig" in c for c in mem["constraints"])
    assert "7b40506" in mem["hashes"]
    assert "src/frostbyte/tactical_briefing.py" in mem["files"]
    assert any("91.42%" in n or "520 passed" in n for n in mem["numbers"])

    block = render_epoch_memory_block(mem, revision=1, max_chars=2500)
    assert "Live Git State" not in block
    assert "Tactical Pointer Briefing" in block

    # Continuity wrapper strip also cleans Live Git State / Mini-Team lines
    sample = "Hello\n[FrostByte Live Git State | fb_sid=abc] LIVE NOW: 7b40506\nWorld"
    stripped = sample
    for rx in _STRIP_WRAPPER_RES:
        stripped = rx.sub("", stripped)
    assert "Live Git State" not in stripped
    assert "Hello" in stripped and "World" in stripped


def test_tactical_briefing_fast_path_resolves_real_symbol_tests_and_skips_llm() -> None:
    """Prompt naming a real repo symbol resolves exact AST lines, tests, VERIFY cmd, and
    MEMORY.md invariants in fast_path with 0 LLM calls."""
    called = {"n": 0}

    def _should_not_be_called(_p: str) -> dict:
        called["n"] += 1
        return {"text": "{}"}

    prompt = "Perbaiki classify_turn_kind di generation_shaper.py agar exit 0 tidak dilabeli tool_error"
    res = improve_prompt(
        prompt,
        cwd=REPO_ROOT,
        slot_filler=_should_not_be_called,
        use_helper=True,
        compact=True,
        fast_path_skip_helper=True,
    )
    assert res.status == "improved"
    assert called["n"] == 0
    assert res.helper_used is False
    assert res.metrics["briefing_source"] == "local_fast_path"
    assert res.metrics["briefing_targets"] >= 1
    assert any(
        t["path"] == "src/frostbyte/generation_shaper.py" and t["qualname"] == "classify_turn_kind"
        for t in res.briefing["targets"]
    )
    assert "generation_shaper.py::classify_turn_kind" in res.improved
    assert "VERIFY:" in res.improved
    assert len(res.improved) < 1400


def test_tactical_briefing_scout_combination_verifies_on_disk_and_drops_hallucinations() -> None:
    """Conceptual Indonesian prompt uses Scout lookup hints, verifies every target on disk AST,
    and drops hallucinated files/symbols so 0 fabricated coordinates leak into the briefing."""
    def _mock_scout(_p: str) -> dict:
        return {
            "text": json.dumps({
                "should_improve": True,
                "skip_reason": "",
                "tujuan": "Telusuri kenapa AI kehilangan status git setelah compaction.",
                "konteks": [],
                "batasan": [],
                "tugas": ["Periksa post_compact_continuity.py dan epoch_memory.py."],
                "bukti_lulus": ["Tes continuity dan epoch memory lulus via pytest."],
                "keraguan_typo": [],
                "lookup_terms": ["compact", "continuity", "epoch"],
                "target_files": [
                    "src/frostbyte/epoch_memory.py",
                    "src/frostbyte/post_compact_continuity.py",
                    "src/frostbyte/nonexistent_ghost_module.py",
                ],
                "target_symbols": [
                    "extract_structured_memory",
                    "build_continuity_bundle",
                    "hallucinated_symbol_xyz",
                ],
                "needs_tests": True,
            }),
            "prompt_tokens": 180,
            "output_tokens": 90,
            "latency_ms": 110,
        }

    prompt = "Tolong cek dan perbaiki kenapa AI suka lupa status git setelah compact dan konteks jadi penuh sampah"
    res = improve_prompt(
        prompt,
        cwd=REPO_ROOT,
        slot_filler=_mock_scout,
        use_helper=True,
        compact=True,
        fast_path_skip_helper=True,
    )
    assert res.status == "improved"
    assert res.helper_used is True
    assert res.metrics["briefing_source"] == "scout_resolved"
    assert "src/frostbyte/nonexistent_ghost_module.py" in res.briefing["scout_terms_dropped"]
    assert "hallucinated_symbol_xyz" in res.briefing["scout_terms_dropped"]
    assert "nonexistent_ghost_module" not in res.improved
    assert "hallucinated_symbol_xyz" not in res.improved
    assert any(t["qualname"] == "extract_structured_memory" for t in res.briefing["targets"])
    assert "VERIFY: python -m pytest -q" in res.improved
    compact_lines = [ln for ln in res.improved.splitlines() if ln.strip()]
    assert 1 <= len(compact_lines) <= 4
    assert len(res.improved) < 1400


def test_tactical_briefing_silent_on_casual_chat_and_confirmations() -> None:
    """Casual chat, confirmations, critiques, and pure conceptual questions get 0 bytes & 0 calls."""
    casual_prompts = [
        "ya",
        "lanjut",
        "yakin ini jaminan mutu dan hemat token ?",
        "apa yang bisa membuat AI hanya butuh sedikit turn?",
    ]
    for p in casual_prompts:
        ok, _reason = should_trigger_tactical_briefing(p, ["src/frostbyte/hook.py"])
        assert ok is False, f"Expected silent skip for casual prompt: {p!r}"


def test_build_tactical_briefing_returns_empty_when_nothing_matches(tmp_path: Path) -> None:
    """If neither prompt nor Scout matches any real disk symbol/file, emit 0 bytes."""
    (tmp_path / "app.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    b = build_tactical_briefing(
        "totally unrelated quantum astrophysics query",
        cwd=tmp_path,
        known_files=["app.py"],
        scout_hints={"target_files": ["ghost.py"], "target_symbols": ["ghost_fn"]},
    )
    assert b.source == "none"
    assert b.rendered == ""
    assert "ghost.py" in b.scout_terms_dropped
    assert "ghost_fn" in b.scout_terms_dropped


def test_classify_turn_kind_never_marks_exit_zero_inspection_as_tool_error() -> None:
    """Successful exit-0 fb_execute / fb_apply_edits verify PASS outputs that inspect
    traceback/SyntaxError/AssertionError text must stay routine_tool, while real exit-1
    failures still classify as tool_error."""
    from frostbyte.generation_shaper import classify_turn_kind

    benign_outputs = [
        "exit 0 · 220 B\nTraceback (most recent call last):\nValueError: simulated in log audit",
        "exit 0 · 180 B\nSyntaxError: matched in test_foo.py",
        "exit 0 · 180 B\nAssertionError: old log line",
        "Applied 1 edit(s) across 1 file(s)\nverify exit=0\n[fb_apply_edits verify PASS | 500ms]\nAssertionError test passed",
        "[fb_diagnose PASS | 100ms]\nSyntaxError regression test passed",
    ]
    for out_txt in benign_outputs:
        contents = [
            {"role": "model", "parts": [{"functionCall": {"name": "call_mcp_tool", "id": "c1", "args": {"ToolName": "fb_execute"}}}]},
            {"role": "user", "parts": [{"functionResponse": {"name": "call_mcp_tool", "id": "c1", "response": {"output": out_txt}}}]},
        ]
        assert classify_turn_kind(contents) == "routine_tool", f"False-positive tool_error on: {out_txt!r}"

    # Real exit-1 traceback MUST still classify as tool_error
    real_fail = [
        {"role": "model", "parts": [{"functionCall": {"name": "call_mcp_tool", "id": "c2", "args": {"ToolName": "fb_execute"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "call_mcp_tool", "id": "c2", "response": {"output": "exit 1 · 120 B\nTraceback (most recent call last):\nValueError: boom"}}}]},
    ]
    assert classify_turn_kind(real_fail) == "tool_error"


def test_scout_prompt_includes_ast_symbol_catalog_and_full_composer_renders_briefing() -> None:
    """Scout prompt must include real AST SYMBOL_CATALOG (so Scout is not blind), and
    full Composer mode (compact=False) must embed BRIEFING KOORDINAT."""
    from frostbyte.prompt_improve import build_prompt_improve_slot_prompt, collect_prompt_evidence

    ev = collect_prompt_evidence(REPO_ROOT)
    scout_prompt = build_prompt_improve_slot_prompt(
        "Audit dan perbaiki masalah tool error serta boros token di frostbyte",
        ev,
    )
    assert "SYMBOL_CATALOG" in scout_prompt
    assert "classify_turn_kind" in scout_prompt

    res_full = improve_prompt(
        "Perbaiki classify_turn_kind di generation_shaper.py agar exit 0 tidak dilabeli tool_error",
        cwd=REPO_ROOT,
        use_helper=False,
        compact=False,
    )
    assert res_full.status == "improved"
    assert "BRIEFING KOORDINAT (TERVERIFIKASI AST):" in res_full.improved
    assert "src/frostbyte/generation_shaper.py::classify_turn_kind" in res_full.improved
    assert res_full.briefing["source"] == "local_fast_path"
    assert res_full.briefing["verify_cmd"].startswith("python -m pytest -q ")


def test_read_tracker_persists_across_restart_and_invalidates_on_external_change(tmp_path: Path, monkeypatch) -> None:
    """Persisted ReadTracker avoids Gate #1 amnesia after MCP restart while still
    blocking edits if the file changed externally on disk."""
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    state_file = tmp_path / "read_tracker_state.json"
    target = tmp_path / "sample.py"
    target.write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")

    t1 = ReadTracker(persist_path=state_file)
    t1.record_raw(target, 1, 3)
    assert state_file.is_file()

    # Simulate MCP server restart with a brand-new ReadTracker loading state_file
    t2 = ReadTracker(persist_path=state_file)
    assert t2.check_edit(target, display_path="sample.py", target_start=1, target_end=3, require_raw_read=True) is None

    # External disk edit changes size/mtime -> Gate #1 MUST block again!
    target.write_text("a = 1\nb = 999999\nc = 3\nd = 4\n", encoding="utf-8")
    block = t2.check_edit(target, display_path="sample.py", target_start=1, target_end=3, require_raw_read=True)
    assert block is not None and "Read-before-edit gate" in block


def test_fast_path_only_skips_pasted_telemetry_without_exact_code_anchor() -> None:
    """Pasted usage logs containing routine_tool/tool_error must NEVER trigger a bogus
    fast_path_only briefing pointing at unrelated files like tool_policy.py."""
    pasted = (
        "sudah saya restart. tool error masiih terjadi, efektifitas frostbyte masih lemah:\n"
        "17:25:51\troutine_tool shaped -13,580 stripped\tgemini-4-neon\t289,267\n"
        "17:24:58\ttool_error shaped -13,580 stripped\tgemini-4-neon\t286,180\n"
    )
    res = improve_prompt(
        pasted,
        cwd=REPO_ROOT,
        use_helper=False,
        compact=True,
        fast_path_only=True,
    )
    assert res.status == "skipped"
    assert res.improved == pasted.strip()


def test_opsi_b_full_src_catalog_visibility_and_meta_restart_skip() -> None:
    """Opsi B: Scout prompt exposes all core src/ modules even for pure Indonesian prompts,
    and meta post-restart evaluation prompts skip calling Scout."""
    from frostbyte.prompt_improve import (
        build_prompt_improve_slot_prompt,
        collect_prompt_evidence,
        should_trigger_auto_improve,
    )

    ev = collect_prompt_evidence(REPO_ROOT)
    for prompt, expected_file in (
        ("Tolong perbaiki kenapa ringkasan memori setelah compact masih penuh teks hook", "src/frostbyte/epoch_memory.py"),
        ("Tolong perbaiki logika agar perintah sukses mencetak teks error tidak dianggap gagal", "src/frostbyte/generation_shaper.py"),
        ("Tolong buat pelacak baca file tetap ingat setelah server restart", "src/frostbyte/edit_guards.py"),
    ):
        sp = build_prompt_improve_slot_prompt(prompt, ev)
        assert expected_file in sp, f"Missing {expected_file} in Scout SYMBOL_CATALOG for {prompt!r}"

    ok, cls = should_trigger_auto_improve("udah saya restart, coba kamu test sendiri hasilnya apakah frostbyyte sudah efektif")
    assert ok is False
    assert cls.reason == "meta_restart_evaluation"


def test_byom_scout_helper_routes_to_loopback_gateway_and_saves_shaping_model(tmp_path: Path) -> None:
    """BYOM Scout models (e.g. byom/chatgpt/gpt-6-luna) route to local loopback BYOM gateway
    without responseMimeType, parse Gemini candidates, and persist in shaping_config.json."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    from frostbyte.generation_shaper import load_shaping_config, save_shaping_config
    from frostbyte.prompt_improve import call_prompt_slot_fill_helper

    captured: dict[str, object] = {}

    class _MockBYOM(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            captured["path"] = self.path
            captured["body"] = json.loads(raw.decode("utf-8"))
            resp_obj = {
                "candidates": [{
                    "content": {"role": "model", "parts": [{"text": json.dumps({
                        "should_improve": True,
                        "skip_reason": "",
                        "tujuan": "Perbaiki klasifikasi tool_error untuk perintah exit 0.",
                        "konteks": [],
                        "batasan": [],
                        "tugas": ["Periksa classify_turn_kind di src/frostbyte/generation_shaper.py."],
                        "bukti_lulus": ["Tes pytest lulus."],
                        "keraguan_typo": [],
                        "lookup_terms": ["tool_error", "classify_turn_kind"],
                        "target_files": ["src/frostbyte/generation_shaper.py"],
                        "target_symbols": ["classify_turn_kind"],
                        "needs_tests": True,
                    })}]}
                }],
                "usageMetadata": {"promptTokenCount": 950, "candidatesTokenCount": 140},
            }
            out = json.dumps(resp_obj).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, format: str, *args) -> None:
            return

    srv = HTTPServer(("127.0.0.1", 0), _MockBYOM)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        (tmp_path / "byom_config.json").write_text(
            json.dumps({"enabled": True, "host": "127.0.0.1", "port": port, "providers": []}),
            encoding="utf-8",
        )
        res = call_prompt_slot_fill_helper(
            "Test scout prompt",
            model="byom/chatgpt/gpt-6-luna",
            mitm_dir=tmp_path,
            timeout_sec=5.0,
        )
        assert res["prompt_tokens"] == 950
        assert res["output_tokens"] == 140
        assert "classify_turn_kind" in res["text"]
        assert "/v1beta/models/byom%2Fchatgpt%2Fgpt-6-luna:generateContent" == captured["path"]
        gc = captured["body"]["generationConfig"]  # type: ignore[index]
        assert "responseMimeType" not in gc

        save_shaping_config(tmp_path, {"prompt_improve_model": "byom/chatgpt/gpt-6-luna"})
        loaded = load_shaping_config(tmp_path)
        assert loaded["prompt_improve_model"] == "byom/chatgpt/gpt-6-luna"
    finally:
        srv.shutdown()
        srv.server_close()


def test_scout_truncated_json_still_recovers_hints_and_focus_into_briefing() -> None:
    """Truncated Scout output must keep the early hint fields (hints come first in schema)."""
    def _truncated_scout(_p: str) -> dict:
        return {
            "text": (
                '{"should_improve": true, "skip_reason": "", '
                '"tujuan": "Perbaiki kehilangan status git setelah compact.", '
                '"lookup_terms": ["compact", "epoch", "continuity"], '
                '"target_files": ["src/frostbyte/epoch_memory.py"], '
                '"target_symbols": ["extract_structured_memory"], '
                '"needs_tests": true, "konteks": ["terpotong'
            ),
            "prompt_tokens": 10,
            "output_tokens": 10,
            "latency_ms": 1,
        }

    res = improve_prompt(
        "Tolong perbaiki kenapa AI lupa status git setelah compact",
        cwd=REPO_ROOT,
        slot_filler=_truncated_scout,
        use_helper=True,
        compact=True,
        fast_path_skip_helper=True,
    )
    assert res.status == "improved"
    assert res.helper_used is True
    assert res.metrics["briefing_source"] == "scout_resolved"
    assert any(t["qualname"] == "extract_structured_memory" for t in res.briefing["targets"])
    assert "FOCUS:" in res.briefing["rendered"]
    assert "status git" in res.briefing["rendered"]


def test_scout_file_outside_known_files_resolves_on_disk(tmp_path: Path) -> None:
    """A real workspace file omitted from repo_map/known_files must not be dropped as hallucination."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "mod.py").write_text("def handler() -> int:\n    return 1\n", encoding="utf-8")

    b = build_tactical_briefing(
        "perbaiki handler",
        cwd=tmp_path,
        known_files=["README.md"],
        scout_hints={
            "focus": "Perbaiki handler.",
            "target_files": ["src/mod.py"],
            "target_symbols": ["handler"],
        },
    )
    assert b.source == "scout_resolved"
    assert any(t["path"] == "src/mod.py" and t["qualname"] == "handler" for t in b.targets)
    assert "FOCUS: Perbaiki handler." in b.rendered


def test_feature_map_and_content_search_bridge_gray_prompt_to_ui_and_api(tmp_path: Path) -> None:
    """Gray symptom prompts must find UI/API entrypoints via Feature Map + real content search."""
    from frostbyte.tactical_briefing import build_feature_map, search_workspace_content

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "app.py").write_text(
        'LOG_FILE = "briefing_log.jsonl"\n'
        "def serve():\n"
        '    if path == "/api/briefing/log":\n'
        "        return load_briefing_log()\n"
        "def load_briefing_log():\n"
        "    return []\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "ui.html").write_text(
        "<h2>Tactical Briefing Log</h2>\n"
        '<button id="btn-log-refresh" onclick="loadBriefingLog()">Refresh Log</button>\n'
        '<div id="briefing-log-panel"></div>\n'
        "<script>async function loadBriefingLog() { const items = []; }</script>\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "catalog.py").write_text("# unrelated catalog module\nX = 1\n", encoding="utf-8")
    (tmp_path / "tests" / "test_app.py").write_text(
        "from src.app import load_briefing_log\n\n"
        "def test_load_briefing_log():\n    assert load_briefing_log() == []\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_output_budget.py").write_text(
        "def test_output_token():\n    assert True\n", encoding="utf-8"
    )
    known = [
        "src/app.py",
        "src/ui.html",
        "src/catalog.py",
        "tests/test_app.py",
        "tests/test_output_budget.py",
    ]
    prompt = "saya tidak bisa melihat log output dari briefing"
    fm = build_feature_map(tmp_path, known, prompt=prompt)
    assert "src/ui.html" in fm and "loadBriefingLog" in fm
    assert "/api/briefing/log" in fm

    hits = search_workspace_content(prompt, tmp_path, known)
    hit_paths = [h["path"] for h in hits]
    assert "src/ui.html" in hit_paths
    assert "src/app.py" in hit_paths
    assert "src/catalog.py" not in hit_paths  # "log" must not match "catalog"

    b = build_tactical_briefing(prompt, cwd=tmp_path, known_files=known, search_hits=hits)
    assert any(t["path"] == "src/ui.html" for t in b.targets)
    assert any(t["path"] == "src/app.py" for t in b.targets)
    test_paths = [tt["path"] for tt in b.tests]
    assert "tests/test_app.py" in test_paths
    assert "tests/test_output_budget.py" not in test_paths


def test_planner_prompt_uses_feature_map_and_search_without_prose_slots() -> None:
    from frostbyte.prompt_improve import build_briefing_planner_prompt, collect_prompt_evidence

    ev = collect_prompt_evidence(REPO_ROOT)
    planner = build_briefing_planner_prompt(
        "saya tidak bisa melihat log output dari briefing scout", ev
    )
    assert '"should_improve": bool' in planner
    assert "FEATURE_MAP" in planner
    assert "SEARCH_HITS" in planner
    assert "dashboard.html" in planner
    assert '"tugas"' not in planner
    assert "BUKTI LULUS" not in planner


def test_auto_briefing_only_returns_compact_coordinates_without_prose() -> None:
    def _planner(_p: str) -> dict:
        return {
            "text": json.dumps({
                "should_improve": True,
                "skip_reason": "",
                "focus": "Perbaiki panel log riwayat briefing Scout di dashboard Composer.",
                "lookup_terms": ["briefing", "composer", "log"],
                "queries": ["prompt-improve/log", "loadPromptImproveLog", "_composerLogItems"],
                "target_files": [],
                "target_symbols": [],
                "needs_tests": True,
            }),
            "prompt_tokens": 100,
            "output_tokens": 60,
            "latency_ms": 50,
        }

    res = improve_prompt(
        "saya tidak bisa melihat log output dari briefing scout",
        cwd=REPO_ROOT,
        slot_filler=_planner,
        use_helper=True,
        compact=True,
        briefing_only=True,
        fast_path_skip_helper=True,
    )
    assert res.status == "improved"
    assert "BUKTI LULUS" not in res.improved
    assert "TUJUAN" not in res.improved
    assert "dashboard.html" in res.improved
    assert "VERIFY:" in res.improved
    assert len([ln for ln in res.improved.splitlines() if ln.strip()]) == 1


