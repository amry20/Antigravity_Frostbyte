"""Regression tests for codebase-memory-mcp integration, ReadTracker sync, and Scout/Briefing upgrades."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from frostbyte.cbm_bridge import (
    _DB_CACHE,
    build_cbm_community_map,
    find_cbm_db,
    parse_cbm_snippet_output,
    query_cbm_call_chain,
    query_cbm_symbols,
    query_cbm_tests_for_targets,
)
from frostbyte.config import Config
from frostbyte.edit_guards import ReadTracker
from frostbyte.hook import handle_post_tool_use
from frostbyte.prompt_improve import (
    build_briefing_planner_prompt,
    collect_prompt_evidence,
    should_trigger_auto_improve,
)
from frostbyte.tactical_briefing import (
    _normalize_scout_symbol,
    build_tactical_briefing,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_fake_cbm_db(db_dir: Path, repo_root: Path) -> Path:
    db_dir.mkdir(parents=True, exist_ok=True)
    db_path = db_dir / "fake-proj.db"
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        CREATE TABLE projects (name TEXT PRIMARY KEY, indexed_at TEXT NOT NULL, root_path TEXT NOT NULL);
        CREATE TABLE nodes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project TEXT NOT NULL,
            label TEXT NOT NULL,
            name TEXT NOT NULL,
            qualified_name TEXT NOT NULL,
            file_path TEXT DEFAULT '',
            start_line INTEGER DEFAULT 0,
            end_line INTEGER DEFAULT 0,
            properties TEXT DEFAULT '{}'
        );
        CREATE TABLE edges (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project TEXT NOT NULL,
            source_id INTEGER NOT NULL,
            target_id INTEGER NOT NULL,
            type TEXT NOT NULL,
            properties TEXT DEFAULT '{}'
        );
        """
    )
    proj = "fake-proj"
    con.execute(
        "INSERT INTO projects(name, indexed_at, root_path) VALUES (?, '2026-12-30T00:00:00Z', ?)",
        (proj, str(repo_root).replace("\\", "/")),
    )
    nodes = [
        (1, proj, "Function", "loadComposerLog", f"{proj}.src.app.static.dashboard.loadComposerLog", "src/app/static/dashboard.html", 4, 10),
        (2, proj, "Function", "make_handler", f"{proj}.src.app.dashboard.make_handler", "src/app/dashboard.py", 1, 8),
        (3, proj, "Function", "append_briefing_log", f"{proj}.src.app.briefing.append_briefing_log", "src/app/briefing.py", 1, 6),
        (4, proj, "Function", "test_composer_log_endpoint", f"{proj}.tests.test_dashboard.test_composer_log_endpoint", "tests/test_dashboard.py", 1, 5),
        (5, proj, "Function", "test_unrelated_output_budget", f"{proj}.tests.test_output_budget.test_unrelated_output_budget", "tests/test_output_budget.py", 1, 4),
    ]
    con.executemany(
        "INSERT INTO nodes(id, project, label, name, qualified_name, file_path, start_line, end_line) VALUES (?,?,?,?,?,?,?,?)",
        nodes,
    )
    edges = [
        (proj, 2, 3, "CALLS"),
        (proj, 4, 2, "TESTS"),
        (proj, 4, 3, "TESTS"),
    ]
    con.executemany(
        "INSERT INTO edges(project, source_id, target_id, type) VALUES (?,?,?,?)",
        edges,
    )
    con.commit()
    con.close()
    return db_path


def _make_mini_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "src" / "app" / "static").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "app" / "static" / "dashboard.html").write_text(
        "<html><body><div id='composer-log'></div>\n"
        "<script>\n"
        "// composer helpers\n"
        "async function loadComposerLog() {\n"
        "  const res = await fetch('/api/prompt-improve/log');\n"
        "  return res.json();\n"
        "}\n"
        "function renderScoutModelSelect(v) {\n"
        "  return v;\n"
        "}\n"
        "</script></body></html>\n",
        encoding="utf-8",
    )
    (repo / "src" / "app" / "dashboard.py").write_text(
        "def make_handler(config):\n"
        "    # serves /api/prompt-improve/log\n"
        "    return config\n\n"
        "def render_dashboard_html() -> str:\n"
        "    return '<html></html>'\n",
        encoding="utf-8",
    )
    (repo / "src" / "app" / "briefing.py").write_text(
        "def append_briefing_log(entry: dict) -> None:\n"
        "    pass\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_dashboard.py").write_text(
        "def test_composer_log_endpoint():\n"
        "    assert True\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_output_budget.py").write_text(
        "def test_unrelated_output_budget():\n"
        "    assert True\n",
        encoding="utf-8",
    )
    return repo


def test_normalize_scout_symbol_strips_signatures_and_ellipsis() -> None:
    assert _normalize_scout_symbol("make_handler(config: Config, *…") == "make_handler"
    assert _normalize_scout_symbol("render_dashboard_html() -> str") == "render_dashboard_html"
    assert _normalize_scout_symbol("src/frostbyte/dashboard.py::Foo.bar(x, y)") == "Foo.bar"
    assert _normalize_scout_symbol("`save_byom_config(cfg: BYOMConfig…`") == "save_byom_config"
    assert _normalize_scout_symbol("bad symbol with spaces") == ""


def test_cbm_bridge_symbols_tests_call_chain_and_community_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_mini_repo(tmp_path)
    db_dir = tmp_path / "cbm_cache"
    _make_fake_cbm_db(db_dir, repo)
    _DB_CACHE.clear()
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(db_dir))

    found = find_cbm_db(repo)
    assert found is not None
    assert found[1] == "fake-proj"

    # Subdirectory lookup also resolves the parent project
    found_sub = find_cbm_db(repo / "src" / "app")
    assert found_sub is not None and found_sub[1] == "fake-proj"

    # HTML/JS function resolved from CBM SQLite with EXTRACTED confidence
    syms = query_cbm_symbols(repo, files=["src/app/static/dashboard.html"], terms=["composer"])
    assert any(s["path"] == "src/app/static/dashboard.html" and s["qualname"] == "loadComposerLog" for s in syms)
    assert syms[0]["confidence"] == "EXTRACTED"

    # Real TESTS edge beats unrelated filename-similar test_output_budget.py
    tests = query_cbm_tests_for_targets(repo, [{"path": "src/app/dashboard.py", "qualname": "make_handler"}])
    assert tests and tests[0]["path"] == "tests/test_dashboard.py"
    assert tests[0]["qualname"] == "test_composer_log_endpoint"
    assert all(t["path"] != "tests/test_output_budget.py" for t in tests)

    # 1-hop budgeted call chain (Graphify DNA)
    chain = query_cbm_call_chain(repo, [{"path": "src/app/dashboard.py", "qualname": "make_handler"}])
    assert any("dashboard.py::make_handler -> briefing.py::append_briefing_log" in e for e in chain)

    # Compact hub/community map
    cmap = build_cbm_community_map(repo, prompt="composer dashboard log", max_chars=800)
    assert "src/app/dashboard.py" in cmap
    assert "make_handler" in cmap


def test_tactical_briefing_keeps_signature_stripped_scout_symbols_and_html_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_mini_repo(tmp_path)
    db_dir = tmp_path / "cbm_cache"
    _make_fake_cbm_db(db_dir, repo)
    _DB_CACHE.clear()
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(db_dir))

    known = [
        "src/app/static/dashboard.html",
        "src/app/dashboard.py",
        "src/app/briefing.py",
        "tests/test_dashboard.py",
        "tests/test_output_budget.py",
    ]
    tb = build_tactical_briefing(
        "saya tidak bisa melihat log output briefing di tab composer",
        cwd=repo,
        known_files=known,
        scout_hints={
            "target_files": ["src/app/static/dashboard.html", "src/app/dashboard.py"],
            "target_symbols": ["make_handler(config: Config, *…", "loadComposerLog()"],
            "lookup_terms": ["composer", "log"],
            "focus": "Perbaiki tampilan log Composer di dashboard",
        },
        one_line=False,
        max_chars=1200,
    )
    target_pairs = {(t["path"], t["qualname"]) for t in tb.targets}
    assert ("src/app/dashboard.py", "make_handler") in target_pairs
    assert ("src/app/static/dashboard.html", "loadComposerLog") in target_pairs
    # HTML target loop must never attach symbols belonging to Python files onto dashboard.html
    assert ("src/app/static/dashboard.html", "make_handler") not in target_pairs
    assert all(t.get("confidence") in ("EXTRACTED", "INFERRED") for t in tb.targets)
    assert tb.tests and tb.tests[0]["path"] == "tests/test_dashboard.py"
    assert all(t["path"] != "tests/test_output_budget.py" for t in tb.tests)
    assert tb.call_chain
    assert "FLOW:" in tb.rendered
    assert "[EXTRACTED]" in tb.rendered or "[INFERRED]" in tb.rendered


def test_tactical_briefing_html_js_fallback_without_cbm_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_mini_repo(tmp_path)
    _DB_CACHE.clear()
    monkeypatch.setenv("FROSTBYTE_CBM_DB_DIR", str(tmp_path / "nonexistent_cbm"))

    known = ["src/app/static/dashboard.html", "src/app/dashboard.py", "tests/test_dashboard.py"]
    tb = build_tactical_briefing(
        "perbaiki loadComposerLog di dashboard.html",
        cwd=repo,
        known_files=known,
        scout_hints={
            "target_files": ["src/app/static/dashboard.html"],
            "target_symbols": ["loadComposerLog"],
        },
    )
    assert any(t["path"] == "src/app/static/dashboard.html" and t["qualname"] == "loadComposerLog" for t in tb.targets)


def test_get_code_snippet_credits_gate1_read_tracker_across_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "sample.py"
    # Pad lines so L10-L15 exceeds 4KB (verifies PostToolUse skips BM25 while matching real disk content)
    pad = " " + ("# " + ("a" * 800))
    file_lines = [f"x_{i} = {i}{pad}" for i in range(1, 31)]
    src.write_text("\n".join(file_lines) + "\n", encoding="utf-8")
    persist = tmp_path / "read_tracker_state.json"

    # Simulated MCP server process (long-lived ReadTracker)
    server_tracker = ReadTracker(persist_path=persist)
    blocked_before = server_tracker.check_edit(
        src, display_path="sample.py", target_start=10, target_end=15, require_raw_read=True
    )
    assert blocked_before is not None

    # Simulated PostToolUse hook subprocess receiving codebase-memory-mcp get_code_snippet output
    hook_tracker = ReadTracker(persist_path=persist)
    import frostbyte.edit_guards as eg

    monkeypatch.setattr(eg, "default_read_tracker", hook_tracker)
    real_slice = "\n".join(f"  {ln}" for ln in file_lines[9:15]) + "\n"
    snippet_out = (
        "name: fn\n"
        "qualified_name: proj.sample.fn\n"
        "label: Function\n"
        f'file_path: "{src.as_posix()}"\n'
        "start_line: 10\n"
        "end_line: 15\n"
        "source_mode: full\n"
        "source: |\n"
        + real_slice
        + "callers: 1\n"
    )
    assert len(snippet_out) > 4096
    cfg = Config(data_dir=tmp_path / "fb_data")
    res = handle_post_tool_use(
        {
            "tool_name": "mcp__codebase-memory-mcp__get_code_snippet",
            "tool_input": {"qualified_name": "proj.sample.fn"},
            "tool_response": snippet_out,
            "cwd": str(tmp_path),
        },
        config=cfg,
    )
    # Must NOT replace/truncate raw code snippet output
    assert res == {}

    # Server tracker automatically reloads persisted state and allows editing L10-15
    assert (
        server_tracker.check_edit(
            src, display_path="sample.py", target_start=10, target_end=15, require_raw_read=True
        )
        is None
    )
    # Lines outside L10-15 remain protected by Gate #1
    assert (
        server_tracker.check_edit(
            src, display_path="sample.py", target_start=20, target_end=25, require_raw_read=True
        )
        is not None
    )

    # Outline-only snippet must NOT be credited
    outline_out = (
        f'file_path: "{src.as_posix()}"\n'
        "start_line: 20\n"
        "end_line: 25\n"
        "source_mode: outline\n"
        "source: |\n  ...\n"
    )
    assert parse_cbm_snippet_output(outline_out) is None


def test_external_url_study_skips_auto_improve_and_planner_prompt_stays_compact() -> None:
    ok, cls = should_trigger_auto_improve(
        "sambil menunggu, pelajari https://github.com/Graphify-Labs/graphify mungkin bisa meningkatkan efektifitas AI"
    )
    assert ok is False
    assert cls.reason == "external_url_study"

    # When user explicitly asks to implement something locally, it should still trigger
    ok_impl, _ = should_trigger_auto_improve(
        "pelajari https://github.com/Graphify-Labs/graphify lalu implementasikan di src/frostbyte/tactical_briefing.py"
    )
    assert ok_impl is True

    ev = collect_prompt_evidence(REPO_ROOT)
    planner = build_briefing_planner_prompt("saya tidak bisa melihat log output dari briefing scout", ev)
    assert len(planner) < 10_000, f"Planner prompt regressed to {len(planner)} chars"
    assert "RECENT_GIT_FILES" in planner

    agents_md = (REPO_ROOT / "plugin" / "rules" / "AGENTS.md").read_text(encoding="utf-8")
    assert "codebase-memory-mcp/get_code_snippet" in agents_md
    assert "ReadTracker" in agents_md


def test_post_tool_use_unwraps_call_mcp_tool_for_cbm_snippet_and_skips_bm25(
    tmp_path: Path, monkeypatch
) -> None:
    import json as _json
    import frostbyte.edit_guards as eg

    src = tmp_path / "wrapped_sample.py"
    pad = "  # " + ("w" * 700)
    file_lines = [f"line_{i} = {i}{pad}" for i in range(1, 51)]
    src.write_text("\n".join(file_lines) + "\n", encoding="utf-8")

    persist = tmp_path / "read_tracker_state.json"
    server_tracker = ReadTracker(persist_path=persist)
    hook_tracker = ReadTracker(persist_path=persist)
    monkeypatch.setattr(eg, "default_read_tracker", hook_tracker)

    snippet_out = (
        "name: target_fn\n"
        "qualified_name: proj.wrapped_sample.target_fn\n"
        "label: Function\n"
        f'file_path: "{src.as_posix()}"\n'
        "start_line: 12\n"
        "end_line: 18\n"
        "source_mode: full\n"
        "source: |\n"
        + "\n".join(f"  {ln}" for ln in file_lines[11:18])
        + "\n"
    )
    assert len(snippet_out) > 4096
    cfg = Config(data_dir=tmp_path / "fb_data")
    res = handle_post_tool_use(
        {
            "tool_name": "call_mcp_tool",
            "tool_input": {
                "ServerName": "codebase-memory-mcp",
                "ToolName": "get_code_snippet",
                "Arguments": {"qualified_name": "proj.wrapped_sample.target_fn"},
            },
            "tool_response": [{"type": "text", "text": snippet_out}],
            "cwd": str(tmp_path),
        },
        config=cfg,
    )
    assert res == {}
    assert (
        server_tracker.check_edit(
            src, display_path="wrapped_sample.py", target_start=12, target_end=18, require_raw_read=True
        )
        is None
    )
    assert (
        server_tracker.check_edit(
            src, display_path="wrapped_sample.py", target_start=30, target_end=35, require_raw_read=True
        )
        is not None
    )

    hooks_cfg = _json.loads((REPO_ROOT / "plugin" / "hooks.json").read_text(encoding="utf-8"))
    ptu = hooks_cfg["frostbyte"]["PostToolUse"][0]
    assert "call_mcp_tool" in ptu["matcher"]
    assert "--post-tool-use" in ptu["hooks"][0]["command"]


def test_mitm_fallback_credits_cbm_snippet_and_skips_presend_condense(
    tmp_path: Path, monkeypatch
) -> None:
    from collections import OrderedDict
    import frostbyte.edit_guards as eg
    from frostbyte.mitm_summarizer import (
        _credit_cbm_snippet_from_function_response,
        _should_skip_presend_condense,
    )

    src = tmp_path / "mitm_cbm.py"
    pad = "  # " + ("m" * 1600)
    file_lines = [f"val_{i} = {i}{pad}" for i in range(1, 61)]
    src.write_text("\n".join(file_lines) + "\n", encoding="utf-8")

    persist = tmp_path / "read_tracker_state.json"
    server_tracker = ReadTracker(persist_path=persist)
    mitm_tracker = ReadTracker(persist_path=persist)
    monkeypatch.setattr(eg, "default_read_tracker", mitm_tracker)

    full_yaml = (
        "name: compute\n"
        "qualified_name: proj.mitm_cbm.compute\n"
        "label: Function\n"
        f'file_path: "{src.as_posix()}"\n'
        "start_line: 20\n"
        "end_line: 28\n"
        "source_mode: full\n"
        "source: |\n"
        + "\n".join(f"  {ln}" for ln in file_lines[19:28])
        + "\ncallers: 2\n"
    )
    assert len(full_yaml) > 12_288  # >12 KB presend_condense_min_chars
    part = {"functionResponse": {"name": "call_mcp_tool", "response": {"output": full_yaml}}}

    # Presend BM25 must never shred raw CBM snippets or structured CBM graph results
    assert _should_skip_presend_condense("call_mcp_tool", "", full_yaml, part) is True
    graph_out = "results_refs: 2\nresults: 15\n" + ("  @0+fn Function\n" * 200)
    graph_part = {"functionResponse": {"name": "call_mcp_tool", "response": {"output": graph_out}}}
    assert _should_skip_presend_condense("call_mcp_tool", "", graph_out, graph_part) is True

    # MITM fallback credits full snippet once and deduplicates repeat turns
    seen: OrderedDict[str, None] = OrderedDict()
    assert _credit_cbm_snippet_from_function_response("call_mcp_tool", part, seen_hashes=seen) is True
    assert _credit_cbm_snippet_from_function_response("call_mcp_tool", part, seen_hashes=seen) is False
    assert (
        server_tracker.check_edit(
            src, display_path="mitm_cbm.py", target_start=20, target_end=28, require_raw_read=True
        )
        is None
    )

    # Outline-only snippet must NOT be credited via MITM fallback
    outline_yaml = (
        f'file_path: "{src.as_posix()}"\n'
        "start_line: 40\n"
        "end_line: 50\n"
        "source_mode: outline\n"
        "source: |\n  ...\n"
    )
    outline_part = {"functionResponse": {"name": "call_mcp_tool", "response": {"output": outline_yaml}}}
    assert _credit_cbm_snippet_from_function_response("call_mcp_tool", outline_part, seen_hashes=seen) is False
    assert (
        server_tracker.check_edit(
            src, display_path="mitm_cbm.py", target_start=40, target_end=50, require_raw_read=True
        )
        is not None
    )


def test_mitm_pipeline_logs_fast_path_ast_when_helper_not_used() -> None:
    src = (REPO_ROOT / "src" / "frostbyte" / "mitm_pipeline.py").read_text(encoding="utf-8")
    assert 'logged_pi_model = pi_model if res.helper_used else "fast-path-ast"' in src
    assert '"model": logged_pi_model,' in src


def test_cbm_snippet_disk_verification_json_yaml_and_stale_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json as _json
    from collections import OrderedDict
    import frostbyte.edit_guards as eg
    from frostbyte.cbm_bridge import extract_cbm_snippet_source, verify_cbm_snippet_matches_disk
    from frostbyte.mitm_summarizer import _credit_cbm_snippet_from_function_response

    src = tmp_path / "verified.py"
    original_code = (
        "class Worker:\n"
        "    def run(self, x: int) -> int:\n"
        "        # compute result\n"
        "\n"
        "        return x + 1\n"
    )
    # Write with UTF-8 BOM and CRLF to verify normalization tolerance
    src.write_bytes(b"\xef\xbb\xbf" + original_code.replace("\n", "\r\n").encode("utf-8"))

    # 1. Matching YAML snippet (method indented inside class, with internal blank line + trailing keys)
    yaml_snippet = (
        "name: run\n"
        f'file_path: "{src.as_posix()}"\n'
        "start_line: 2\n"
        "end_line: 5\n"
        "source_mode: full\n"
        "source: |\n"
        "      def run(self, x: int) -> int:\n"
        "          # compute result\n"
        "\n"
        "          return x + 1\n"
        "callers: 1\n"
        "callees: 0\n"
    )
    assert extract_cbm_snippet_source(yaml_snippet) is not None
    assert verify_cbm_snippet_matches_disk(yaml_snippet, src, 2, 5) is True
    assert parse_cbm_snippet_output(yaml_snippet) == (src.resolve(), 2, 5)

    # 2. Matching JSON snippet
    json_snippet = _json.dumps({
        "file_path": src.as_posix(),
        "start_line": 2,
        "end_line": 5,
        "source_mode": "full",
        "source": "def run(self, x: int) -> int:\n    # compute result\n\n    return x + 1\n",
    })
    assert extract_cbm_snippet_source(json_snippet) is not None
    assert verify_cbm_snippet_matches_disk(json_snippet, src, 2, 5) is True
    assert parse_cbm_snippet_output(json_snippet) == (src.resolve(), 2, 5)

    # 3. Unparseable / missing source block fails closed
    no_source_yaml = (
        f'file_path: "{src.as_posix()}"\n'
        "start_line: 2\n"
        "end_line: 5\n"
        "source_mode: full\n"
        "source: |\n"
        "callers: 1\n"
    )
    assert extract_cbm_snippet_source(no_source_yaml) is None
    assert parse_cbm_snippet_output(no_source_yaml) is None

    # 4. Mutate file on disk after snippet capture -> stale snippet rejected everywhere and Gate #1 stays blocked
    src.write_text(original_code.replace("return x + 1", "return x + 999"), encoding="utf-8")
    assert verify_cbm_snippet_matches_disk(yaml_snippet, src, 2, 5) is False
    assert parse_cbm_snippet_output(yaml_snippet) is None
    assert parse_cbm_snippet_output(json_snippet) is None

    persist = tmp_path / "read_tracker_state.json"
    server_tracker = ReadTracker(persist_path=persist)
    mitm_tracker = ReadTracker(persist_path=persist)
    monkeypatch.setattr(eg, "default_read_tracker", mitm_tracker)

    # Hook rejects stale snippet
    cfg = Config(data_dir=tmp_path / "fb_data")
    handle_post_tool_use(
        {
            "tool_name": "mcp__codebase-memory-mcp__get_code_snippet",
            "tool_input": {"qualified_name": "proj.verified.Worker.run"},
            "tool_response": yaml_snippet,
            "cwd": str(tmp_path),
        },
        config=cfg,
    )
    assert (
        server_tracker.check_edit(src, display_path="verified.py", target_start=2, target_end=5, require_raw_read=True)
        is not None
    )

    # MITM fallback rejects stale snippet AND caches rejected hash in seen_hashes
    stale_part = {"functionResponse": {"name": "call_mcp_tool", "response": {"output": yaml_snippet}}}
    seen: OrderedDict[str, None] = OrderedDict()
    assert _credit_cbm_snippet_from_function_response("call_mcp_tool", stale_part, seen_hashes=seen) is False
    assert len(seen) == 1
    assert (
        server_tracker.check_edit(src, display_path="verified.py", target_start=2, target_end=5, require_raw_read=True)
        is not None
    )

