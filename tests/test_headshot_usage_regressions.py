"""Deterministic D12/D13 counterexamples; no live tools or model calls."""
import json
from pathlib import Path

import pytest

from frostbyte import headshot, hook
from frostbyte.config import Config


D12_FAILURES = [
    ["ok", "Timeout: server"],
    {"content": [{"type": "text", "text": "File: x.py\nError: file not found"}]},
    {"content": [{"type": "text", "text": "Reading requested slices..."},
                 {"type": "text", "text": "Error: file not found"}]},
    {"result": {"content": [{"type": "text", "text": "Header\nTimeout: server"}]}},
    {"output": "ok", "result": {"text": "Error: denied"}},
    {"content": [{"text": "ok"}, {"result": {"success": False}}]},
    {"content": [{"text": "ok"}, {"isError": True}]},
    {"content": [{"text": "ok"}, {"exit_code": 2}]},
    "Error: file 'x.py' not found",
    'Header\nError: "permission denied"',
    "Example:\n```text\nError: example\n```\nTimeout: server",
    {"content": [{"text": "ok"}, {"status": "failed"}]},
    "Header\n" + "info\n" * 50 + "Error: file not found",
]
D12_SUCCESSES = [
    "def error_handler():\n    return 'Error: sample'\n# Error: example",
    "### src/x.py:1-3\n1: def error_handler():\n2:     return 'Error: sample'",
    "Example:\n```python\n# Error: illustrative comment\nmessage = 'Timeout: sample'\n```",
    'message = """Example diagnostic:\nError: sample, not a tool failure\n"""',
    "Example:\n```text\nError: illustrative diagnostic\n```\nRead completed.",
    {"result": {"content": [{"type": "text", "text": "Read completed."}]}},
]


@pytest.mark.parametrize("response", D12_FAILURES)
def test_d12_helper_rejects_later_diagnostics(response: object) -> None:
    assert hook._infer_post_tool_success({"toolResponse": response}) is False


@pytest.mark.parametrize("response", D12_SUCCESSES)
def test_d12_helper_preserves_source_and_examples(response: object) -> None:
    assert hook._infer_post_tool_success({"toolResponse": response}) is True


@pytest.mark.parametrize("response,expected", [(r, False) for r in D12_FAILURES] +
                         [(r, True) for r in D12_SUCCESSES])
def test_d12_handler_finalizes_truthful_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, response: object, expected: bool,
) -> None:
    ddir = tmp_path / "data"
    ws = tmp_path / "workspace"
    ws.mkdir()
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(ddir))
    cfg = Config.from_env()
    args = {"requests": [{"path": "src/example.py", "start_line": 2, "end_line": 3}]}
    headshot.record_headshot_pack_pending(
        sid="d12", pack_hash="d12", targets=[{"path": "src/example.py", "start_line": 2,
        "end_line": 3, "mode": "lines"}], workspace=ws, max_calls=1, data_dir=ddir,
    )
    headshot.observe_headshot_tool_usage(sid="d12", tool_name="fb_read_slices", args=args,
                                       workspace=ws, hook_phase="pre", data_dir=ddir)
    before = json.loads((ddir / "headshot_usage_state.json").read_text(encoding="utf-8"))["d12"]
    assert before["used_attempted"] is True
    assert before["used_success"] is False
    hook.handle_post_tool_use({
        "conversationId": "d12", "workspacePath": str(ws), "toolName": "call_mcp_tool",
        "toolInput": {"ServerName": "frostbyte", "ToolName": "fb_read_slices", "Arguments": args},
        "toolResponse": response,
    }, config=cfg)
    after = json.loads((ddir / "headshot_usage_state.json").read_text(encoding="utf-8"))["d12"]
    assert after["used_attempted"] is True
    assert after["used_success"] is expected
    assert after["used"] is expected
    events = [json.loads(line) for line in (ddir / "headshot_events.jsonl").read_text(
        encoding="utf-8").splitlines() if line.strip()]
    assert len(events) == 1
    assert events[0]["pack_used"] is expected
    assert events[0]["used_success"] is expected


@pytest.mark.parametrize("symbol,expected", [("A.run", True), ("B.run", False), ("run", False)])
def test_d13_legacy_pre_match_requires_current_identity_proof(
    tmp_path: Path, symbol: str, expected: bool,
) -> None:
    source = tmp_path / "example.py"
    source.write_text("class A:\n    def run(self):\n        return 10\n\nclass B:\n    def run(self):\n        return 20\n", encoding="utf-8")
    ddir = tmp_path / "data"
    headshot.record_headshot_pack_pending(
        sid="old", pack_hash="old", targets=[{"path": str(source), "qualname": "A.run"}],
        workspace=tmp_path, max_calls=1, data_dir=ddir,
    )
    args = {"requests": [{"path": str(source), "symbol": symbol}]}
    headshot.observe_headshot_tool_usage(sid="old", tool_name="fb_read_slices", args=args,
        workspace=tmp_path, hook_phase="pre", data_dir=ddir)
    state_path = ddir / "headshot_usage_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    entry = state["old"]
    entry["used"] = None
    entry["target_specs"][0]["symbols"] = ["a.run", "run"]
    entry["target_symbols"] = ["a.run", "run"]
    entry["pre_match_targets"] = [str(source), "run"]
    entry["pre_match_basis"] = "symbol"
    entry.pop("pre_match_version", None)
    state_path.write_text(json.dumps(state), encoding="utf-8")
    headshot.observe_headshot_tool_usage(sid="old", tool_name="fb_read_slices", args=args,
        workspace=tmp_path, hook_phase="post", tool_ok=True, data_dir=ddir)
    after = json.loads(state_path.read_text(encoding="utf-8"))["old"]
    assert after["used_success"] is expected
    assert after["target_specs"][0]["symbols"] == ["a.run"]
    assert after["target_symbols"] == ["a.run"]


METHODS = "class A:\n    def run(self):\n        return 10\n\nclass B:\n    def run(self):\n        return 20\n"


@pytest.mark.parametrize("qualname,which,shift,legacy,expected", [
    ("A.run", "B", 0, False, False),
    ("A.run", "A", 0, False, True),
    ("A.run", "B", 4, False, False),
    ("A.run", "A", 4, False, True),
    ("run", "B", 0, False, False),
    ("run", "A", 0, False, False),
    ("A.run", "B", 0, True, False),
    ("A.run", "A", 4, True, True),
    ("A.run", "B", 4, True, False),
])
def test_d13_text_edit_preserves_owner_and_pre_edit_evidence(
    tmp_path: Path, qualname: str, which: str, shift: int, legacy: bool, expected: bool,
) -> None:
    ws = tmp_path / "workspace"
    source = ws / "src" / "example.py"
    source.parent.mkdir(parents=True)
    source.write_text(METHODS, encoding="utf-8")
    ddir = tmp_path / "data"
    headshot.record_headshot_pack_pending(
        sid="d13", pack_hash="d13", targets=[{"path": "src/example.py", "qualname": qualname,
        "start_line": 2, "end_line": 3, "mode": "symbol"}],
        workspace=ws, max_calls=1, data_dir=ddir,
    )
    state_path = ddir / "headshot_usage_state.json"
    if legacy:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["d13"]["target_specs"][0]["symbols"] = ["a.run", "run"]
        state["d13"]["target_symbols"] = ["a.run", "run"]
        state_path.write_text(json.dumps(state), encoding="utf-8")
    shifted = "# added line\n" * shift + METHODS
    source.write_text(shifted, encoding="utf-8")
    old = "        return 10" if which == "A" else "        return 20"
    new = old[:-1] + "1"
    args = {"edits": [{"path": "src/example.py", "target": old, "replacement": new}]}
    headshot.observe_headshot_tool_usage(sid="d13", tool_name="fb_apply_edits", args=args,
                                       workspace=ws, hook_phase="pre", data_dir=ddir)
    pre = json.loads(state_path.read_text(encoding="utf-8"))["d13"]
    source.write_text(shifted.replace(old, new), encoding="utf-8")
    headshot.observe_headshot_tool_usage(sid="d13", tool_name="fb_apply_edits", args=args,
                                       workspace=ws, hook_phase="post", tool_ok=True, data_dir=ddir)
    after = json.loads(state_path.read_text(encoding="utf-8"))["d13"]
    assert after["used_success"] is expected
    assert after["used"] is expected
    assert pre["used_attempted"] is expected
    if expected:
        assert after["match_basis"] == "edit_target"


@pytest.mark.parametrize("target,call,expected", [
    (["a.run"], "B.run", False),
    (["a.run", "run"], "B.run", False),
    (["a.run"], "A.run", True),
    (["a.run"], "pkg.example.A.run", True),
    (["a.run", "run"], "run", False),
    (["run"], "run", False),
    (["run"], "B.run", False),
    (["a.run"], "run", False),
])
@pytest.mark.parametrize("tool", ["fb_read_slices", "fb_apply_edits", "get_code_snippet"])
def test_d13_direct_symbol_read_edit_and_legacy_aliases(
    tmp_path: Path, target: list[str], call: str, expected: bool, tool: str,
) -> None:
    source = tmp_path / "example.py"
    source.write_text(METHODS, encoding="utf-8")
    args = ({"qualified_name": call} if tool == "get_code_snippet" else
            {"requests" if tool == "fb_read_slices" else "edits":
             [{"path": str(source), "symbol": call, "replacement": "pass"}]})
    specs = headshot._extract_tool_usage_specs(tool, args)
    headshot._enrich_edit_usage_specs(specs, tmp_path)
    result = headshot._match_usage_spec_to_target(specs[0], {
        "path": headshot._norm_usage_path(str(source)), "symbols": target, "start_line": 2, "end_line": 3,
    })
    assert result[0] is expected


def test_d13_ast_resolution_is_unique_and_owner_qualified(tmp_path: Path) -> None:
    source = tmp_path / "example.py"
    source.write_text(METHODS, encoding="utf-8")
    assert headshot._find_py_symbol_line_spans(source, ["a.run"]) == [(2, 3)]
    assert headshot._find_py_symbol_line_spans(source, ["a.run", "run"]) == [(2, 3)]
    assert headshot._find_py_symbol_line_spans(source, ["run"]) == []
    source.write_text("class A:\n    class Inner:\n        async def run(self):\n            return 10\n", encoding="utf-8")
    assert headshot._find_py_symbol_line_spans(source, ["a.inner.run"]) == [(3, 4)]
    assert headshot._find_py_symbol_line_spans(source, ["run"]) == [(3, 4)]


@pytest.mark.parametrize("call,expected", [("A.run", True), ("B.run", False), ("run", True)])
def test_d13_unique_leaf_requires_matching_owner(tmp_path: Path, call: str, expected: bool) -> None:
    source = tmp_path / "example.py"
    source.write_text("class A:\n    def run(self):\n        return 10\n", encoding="utf-8")
    specs = headshot._extract_tool_usage_specs("fb_read_slices", {
        "requests": [{"path": str(source), "symbol": call}],
    })
    headshot._enrich_edit_usage_specs(specs, tmp_path)
    assert headshot._match_usage_spec_to_target(specs[0], {
        "path": headshot._norm_usage_path(str(source)), "symbols": ["run"],
    })[0] is expected


D14_CONTRACT_NEGATIVE = [
    {"isError": True, "toolResponse": {"output": "ok"}},
    {"toolResponse": {"ok": False}},
    {"toolResponse": {"success": False}},
    {"toolResponse": {"status": "timeout"}},
    {"toolResponse": {"error": "x"}},
    {"toolResponse": {"exit_code": 1}},
    {"toolResponse": {"content": [{"type": "text", "text": "ok"}, {"isError": True}]}},
    {"toolResponse": {"content": [{"type": "text", "text": "ok"}, {"ok": False}]}},
    {"toolResponse": {"content": [{"type": "text", "text": "ok"}, {"success": False}]}},
    {"toolResponse": {"content": [{"type": "text", "text": "ok"}, {"status": "timeout"}]}},
    {"toolResponse": {"content": [{"type": "text", "text": "ok"}, {"error": "x"}]}},
    {"toolResponse": {"content": [{"type": "text", "text": "ok"}, {"exit_code": 1}]}},
    {"toolResponse": {"content": [
        {"type": "text", "text": "Read succeeded"},
        {"type": "text", "text": "Error: file not found"},
    ]}},
    {"toolResponse": {"output": "Header\nError: file not found"}},
    {"toolResponse": {"output": "Timeout: server"}},
    {"toolResponse": {"output": "Traceback (most recent call last):\n  File 'x.py', line 1"}},
    {"toolResponse": {"output": "Read-before-edit gate: lines 1-5 not read"}},
]

D14_CONTRACT_POSITIVE = [
    {"toolResponse": {"output": "Read succeeded"}},
    {"toolResponse": {"output": "def error_handler():\n    return 'error'\n"}},
    {"toolResponse": {"output": "error: str = ''\ndef f():\n    return error\n"}},
    {"toolResponse": {"output": "timeout: int = 30\nprint(timeout)\n"}},
    {"toolResponse": {"output": "name: x\nerror: null\ntimeout: 30\n"}},
    {"toolResponse": {"output": 'def f():\n    """Docstring\n    Error: sample\n    """\n    return 1\n'}},
    {"toolResponse": {"output": "Notes:\n```yaml\nerror: null\nError: sample\n```\n"}},
    {"toolResponse": {"output": "# error: not a tool failure\nx = 1\n"}},
    {"toolResponse": {"output": "timed out note\nfailed to match prose\n"}},
]


@pytest.mark.parametrize("payload", D14_CONTRACT_NEGATIVE)
def test_d14_frozen_contract_negative_cases(payload: dict) -> None:
    assert hook._infer_post_tool_success(payload) is False


@pytest.mark.parametrize("payload", D14_CONTRACT_POSITIVE)
def test_d14_frozen_contract_positive_cases(payload: dict) -> None:
    assert hook._infer_post_tool_success(payload) is True


@pytest.mark.parametrize("output", [
    "error: str = ''\ndef f():\n    return error\n",
    "timeout: int = 30\nprint(timeout)\n",
    "name: x\nerror: null\ntimeout: 30\n",
])
def test_d14_handler_marks_used_success_on_annotations_and_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str,
) -> None:
    ddir = tmp_path / "data"
    ws = tmp_path / "workspace"
    ws.mkdir()
    monkeypatch.setenv("FROSTBYTE_DATA_DIR", str(ddir))
    cfg = Config.from_env()
    args = {"requests": [{"path": "src/example.py", "start_line": 1, "end_line": 3}]}
    headshot.record_headshot_pack_pending(
        sid="d14", pack_hash="d14", targets=[{"path": "src/example.py", "start_line": 1,
        "end_line": 3, "mode": "lines"}], workspace=ws, max_calls=1, data_dir=ddir,
    )
    headshot.observe_headshot_tool_usage(
        sid="d14", tool_name="fb_read_slices", args=args,
        workspace=ws, hook_phase="pre", data_dir=ddir,
    )
    hook.handle_post_tool_use({
        "conversationId": "d14",
        "workspacePath": str(ws),
        "toolName": "call_mcp_tool",
        "toolInput": {"ServerName": "frostbyte", "ToolName": "fb_read_slices", "Arguments": args},
        "toolResponse": {"output": output},
    }, config=cfg)
    after = json.loads((ddir / "headshot_usage_state.json").read_text(encoding="utf-8"))["d14"]
    assert after["used_attempted"] is True
    assert after["used_success"] is True
    assert after["used"] is True
    events = [json.loads(line) for line in (ddir / "headshot_events.jsonl").read_text(
        encoding="utf-8").splitlines() if line.strip()]
    assert len(events) == 1
    assert events[0]["pack_used"] is True
    assert events[0]["used_success"] is True
