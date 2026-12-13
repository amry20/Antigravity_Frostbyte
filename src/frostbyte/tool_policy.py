"""Single source of truth for Antigravity / MCP tool unwrapping and classification."""

from __future__ import annotations

import json
import re
from typing import Any

FILE_READ_TOOLS = frozenset({"view_file", "read_file", "open_file", "sqz_read_file"})
MITM_READ_TOOLS = frozenset({"read_file", "view_file", "sqz_read_file", "get_code_snippet"})
WRITE_TOOLS = frozenset(
    {"write_file", "edit_file", "replace_file_content", "multi_replace_file_content", "write_to_file"}
)
DISCOVERY_TOOLS = frozenset(
    {"grep_search", "find_by_name", "list_dir", "search_code", "sqz_grep", "sqz_list_dir"}
)
MCP_DISCOVERY_TOOLS = frozenset(
    {"get_code_snippet", "get_file_outline", "search_graph", "trace_path", "query_graph", "get_architecture"}
)
MCP_SHELL_EXEC_TOOLS = frozenset({"ctx_execute", "ctx_batch", "fb_execute", "fb_batch"})
URL_TOOLS = frozenset({"read_url_content", "web_fetch", "fetch_url", "read_webpage", "fetch_webpage"})

EAGER_RESPONSE_TOOLS = frozenset({"run_command", "exec_command", "shell_command"})
CURATED_CHECK_TOOLS = EAGER_RESPONSE_TOOLS | frozenset({"call_mcp_tool"})
PRESEND_CONDENSE_MCP_TOOLS = frozenset(
    {
        "ctx_execute",
        "ctx_batch",
        "ctx_search",
        "sqz_grep",
        "sqz_list_dir",
        "sqz_recall",
        "search_graph",
        "query_graph",
        "trace_path",
        "get_file_outline",
        "get_architecture",
        "search_web",
    }
)
PRESEND_CONDENSE_TOOLS = EAGER_RESPONSE_TOOLS | frozenset(
    {"command_status", "read_url_content", "grep_search", "find_by_name", "list_dir", "call_mcp_tool"}
)
CONTENT_READ_TOOLS = frozenset(
    {
        "read_file",
        "view_file",
        "sqz_read_file",
        "sqz_grep",
        "sqz_list_dir",
        "sqz_recall",
        "get_code_snippet",
        "get_file_outline",
        "search_graph",
        "trace_path",
        "get_architecture",
        "ctx_search",
        "read_resource",
        "list_dir",
        "find_by_name",
        "grep_search",
    }
)

_CURATED_FROSTBYTE_CMD_RE = re.compile(
    r"""^\s*(?:&\s*)?(?:["']?(?:[^"'\s]*[/\\])?frostbyte(?:\.exe)?["']?|(?:["']?(?:[^"'\s]*[/\\])?(?:python(?:\d+(?:\.\d+)?)?|py)(?:\.exe)?["']?(?:\s+-\d+(?:\.\d+)?)?\s+-m\s+frostbyte))\s+(?:read|map|refs|bypass)\b""",
    re.IGNORECASE,
)


def unwrap_tool_call(tool_name: str, args: dict[str, Any]) -> tuple[str, dict[str, Any], bool]:
    """Unwrap Antigravity ``call_mcp_tool`` envelopes into ``(inner_tool_name, inner_args, is_mcp)``."""
    if tool_name != "call_mcp_tool":
        return tool_name, args, False
    inner_name = str(args.get("ToolName") or args.get("tool_name") or "").strip()
    if not inner_name:
        return tool_name, args, True
    raw_inner = args.get("Arguments") if args.get("Arguments") is not None else args.get("arguments")
    inner_args: dict[str, Any] = {}
    if isinstance(raw_inner, dict):
        inner_args = raw_inner
    elif isinstance(raw_inner, str) and raw_inner.strip():
        try:
            parsed = json.loads(raw_inner)
            if isinstance(parsed, dict):
                inner_args = parsed
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    return inner_name, inner_args, True


def read_range_key(tool_name: str, args: dict[str, Any]) -> str:
    """Build a canonical range-dedup key for file-read tool arguments."""
    start = args.get("StartLine") if args.get("StartLine") is not None else args.get("start_line")
    end = args.get("EndLine") if args.get("EndLine") is not None else args.get("end_line")
    byte_off = args.get("ByteOffset") if args.get("ByteOffset") is not None else args.get("byte_offset")
    if start is None and end is None and tool_name == "sqz_read_file":
        offset = args.get("offset")
        limit = args.get("limit")
        if (
            isinstance(offset, int)
            and not isinstance(offset, bool)
            and offset >= 1
            and isinstance(limit, int)
            and not isinstance(limit, bool)
            and limit > 0
        ):
            start = offset
            end = offset + limit - 1
        elif offset is not None or limit is not None:
            return f"sqz:{offset}:{limit}"
    return f"{start}:{end}:{byte_off}"


def is_curated_frostbyte_call(fc_name: str, args: dict[str, Any]) -> bool:
    """Return True when a tool call is already curated/exempt from eager response condensation."""
    if fc_name == "call_mcp_tool":
        tool_name = str(args.get("ToolName") or args.get("tool_name") or "").strip().lower()
        return tool_name not in PRESEND_CONDENSE_MCP_TOOLS
    if fc_name not in EAGER_RESPONSE_TOOLS:
        return False
    cmd = str(args.get("CommandLine") or args.get("command") or args.get("cmd") or "")
    return bool(cmd and _CURATED_FROSTBYTE_CMD_RE.match(cmd))
