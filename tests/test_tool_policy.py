"""Unit tests for ToolPolicy unwrapping, range keys, and curated-call checks."""

from __future__ import annotations

from frostbyte.tool_policy import (
    CONTENT_READ_TOOLS,
    FILE_READ_TOOLS,
    MITM_READ_TOOLS,
    is_curated_frostbyte_call,
    is_presend_condense_tool,
    read_range_key,
    unwrap_tool_call,
)


def test_unwrap_tool_call_handles_direct_and_mcp_envelopes() -> None:
    assert unwrap_tool_call("read_file", {"AbsolutePath": "a.py"}) == ("read_file", {"AbsolutePath": "a.py"}, False)
    assert unwrap_tool_call(
        "call_mcp_tool",
        {"ToolName": "sqz_read_file", "Arguments": '{"path": "b.py", "offset": 1, "limit": 20}'},
    ) == ("sqz_read_file", {"path": "b.py", "offset": 1, "limit": 20}, True)
    assert unwrap_tool_call("call_mcp_tool", {}) == ("call_mcp_tool", {}, True)


def test_read_range_key_normalizes_sqz_and_line_ranges() -> None:
    assert read_range_key("view_file", {"StartLine": 10, "EndLine": 50}) == "10:50:None"
    assert read_range_key("sqz_read_file", {"offset": 10, "limit": 20}) == "10:29:None"
    assert read_range_key("sqz_read_file", {"offset": 0, "limit": 20}) == "sqz:0:20"


def test_is_curated_frostbyte_call_exempts_curated_cli_and_non_condense_mcp() -> None:
    assert is_curated_frostbyte_call("run_command", {"CommandLine": "frostbyte read src/app.py"}) is True
    assert is_curated_frostbyte_call("run_command", {"CommandLine": "python -m frostbyte map src"}) is True
    assert is_curated_frostbyte_call("run_command", {"CommandLine": "pytest -q"}) is False
    assert is_curated_frostbyte_call("call_mcp_tool", {"ToolName": "ctx_execute"}) is False
    assert is_curated_frostbyte_call("call_mcp_tool", {"ToolName": "custom_read_tool"}) is True
    for curated_mcp in ("fb_search", "fb_batch_search", "fb_read_slices", "get_code_snippet"):
        assert is_curated_frostbyte_call("call_mcp_tool", {"ToolName": curated_mcp}) is True
    for condense_mcp in (
        "fb_fetch",
        "search_graph",
        "trace_path",
        "query_graph",
        "get_file_outline",
        "get_architecture",
        "search_code",
    ):
        assert is_curated_frostbyte_call("call_mcp_tool", {"ToolName": condense_mcp}) is False
        assert is_presend_condense_tool(condense_mcp) is True
    for local_tool in ("grep_search", "find_by_name", "list_dir", "search_web", "bash"):
        assert is_curated_frostbyte_call(local_tool, {}) is False
        assert is_presend_condense_tool(local_tool) is True


def test_tool_sets_stay_consistent() -> None:
    assert {"read_file", "view_file", "sqz_read_file"} <= FILE_READ_TOOLS
    assert {"read_file", "view_file", "sqz_read_file", "get_code_snippet"} <= MITM_READ_TOOLS
    assert MITM_READ_TOOLS <= CONTENT_READ_TOOLS
