"""Minimal stdio JSON-RPC 2.0 MCP server for FrostByte Context Mode tools."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from frostbyte import __version__
from frostbyte.config import Config
from frostbyte.codex_strip import MCP_TOOL_DENIED, mcp_tool_rule
from frostbyte.generation_shaper import load_shaping_config
from frostbyte.state_store import append_jsonl
from frostbyte.composite_tools import (
    SAFE_INLINE_OUTLINE_MAX_BYTES,
    _is_outline_only_requests,
    apply_edits,
    batch_search,
    cap_utf8_bytes,
    read_slices,
)
from frostbyte.codegraph_tools import (
    arch_summary,
    diff_impact,
    find_unused_symbols,
    format_graph_status,
    manage_pins,
    pack_context,
    trace_symbol,
    verify_refs,
)
from frostbyte.context_store import ContextStore, fetch_and_index
from frostbyte.dev_tools import analyze_impact, detect_doc_drift, diagnose_command
from frostbyte.refs import find_references
from frostbyte.repo_map import build_repo_map, default_map_path
from frostbyte.sandbox import execute_batch, execute_code


_TOOLS = [
    {
        "name": "fb_execute",
        "description": (
            "Run Python, shell/PowerShell, or Node code in an isolated local sandbox. "
            "Large outputs are automatically indexed into SQLite FTS5 so only a compact summary enters context."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "language": {"type": "string", "description": "python, shell, powershell, bash, or javascript"},
                "code": {"type": "string", "description": "Script source code to execute"},
                "intent": {"type": "string", "description": "Short label of what you are extracting"},
                "timeout_ms": {"type": "integer", "default": 30000},
            },
            "required": ["language", "code"],
        },
    },
    {
        "name": "fb_batch",
        "description": (
            "Run multiple shell commands concurrently, index all outputs into SQLite FTS5, "
            "and return only BM25 search matches for your queries."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "commands": {"type": "array", "items": {"type": "string"}},
                "queries": {"type": "array", "items": {"type": "string"}},
                "timeout_ms": {"type": "integer", "default": 30000},
            },
            "required": ["commands", "queries"],
        },
    },
    {
        "name": "fb_index",
        "description": "Index raw text or a file into the local SQLite FTS5 archive for later BM25 search.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "label": {"type": "string"},
                "content": {"type": "string"},
                "path": {"type": "string"},
                "source_type": {"type": "string", "default": "auto"},
            },
            "required": ["label"],
        },
    },
    {
        "name": "fb_search",
        "description": "Search indexed outputs/documents in SQLite FTS5 with BM25 ranking within a strict byte budget.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "queries": {"type": "array", "items": {"type": "string"}},
                "source_id": {"type": "integer"},
                "limit": {"type": "integer", "default": 6},
                "max_bytes": {"type": "integer", "default": 6000},
            },
            "required": ["queries"],
        },
    },
    {
        "name": "fb_stats",
        "description": "Return FrostByte ContextStore archive and token-savings statistics.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "fb_fetch",
        "description": (
            "Fetch a public HTTP(S) URL, convert HTML to clean Markdown, index it into SQLite FTS5, "
            "and return a compact preview or BM25 search hits."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Public HTTP(S) URL to fetch"},
                "label": {"type": "string", "description": "Optional source label"},
                "query": {"type": "string", "description": "Optional BM25 query to return relevant sections immediately"},
                "max_bytes": {"type": "integer", "description": "Max response bytes for query hits (default 4000)"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "fb_read_slices",
        "description": "Read multiple line ranges, symbols, file outlines, or ContextStore source_id slices in one call (default 24 KB, max 32 KB cap).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "requests": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "source_id": {"type": "integer", "description": "Optional ContextStore source_id instead of path"},
                            "start_line": {"type": "integer"},
                            "end_line": {"type": "integer"},
                            "symbol": {"type": "string", "description": "Optional symbol name/qualname instead of line range"},
                            "outline": {"type": "boolean", "description": "Set true to return file symbol outline"},
                            "signatures_only": {"type": "boolean"},
                            "offset": {"type": "integer", "description": "Optional 0-based symbol offset for outline/signatures pagination"},
                            "limit": {"type": "integer", "description": "Optional max symbol count for outline/signatures pagination"},
                        },
                    },
                },
                "max_bytes": {"type": "integer", "description": "Total response byte budget (default 7500, max 32768). Prefer targeted ranges/symbols; large overrides may spill to disk."},
            },
            "required": ["requests"],
        },
    },
    {
        "name": "fb_apply_edits",
        "description": "Atomically validate and apply up to 50 literal or symbol-level edits across files, with optional verify.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "edits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "symbol": {"type": "string", "description": "Optional symbol qualname for AST-checked full or scoped edit"},
                            "target": {"type": "string", "description": "Literal snippet to replace (optional when symbol is set)"},
                            "replacement": {"type": "string"},
                            "replace_all": {"type": "boolean"},
                        },
                        "required": ["path", "replacement"],
                    },
                },
                "verify": {"type": "string", "description": "Optional shell command to run after all edits succeed"},
                "dry_run": {"type": "boolean"},
            },
            "required": ["edits"],
        },
    },
    {
        "name": "fb_batch_search",
        "description": "Run up to 20 code searches (ripgrep or Python fallback) in a single MCP call.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "queries": {
                    "type": "array",
                    "items": {"type": ["string", "object"]},
                    "description": "List of patterns or {pattern, path?, regex?} objects",
                },
                "max_results_per_query": {"type": "integer", "default": 20, "description": "Max matches per query (default 20, max 100)"},
                "context_lines": {"type": "integer", "description": "Optional ±N context lines around each match (0..12)"},
                "strict_context": {"type": "boolean", "default": False, "description": "Keep full ±context_lines without auto-trimming (omits trailing hit groups instead)"},
                "max_bytes": {"type": "integer"},
            },
            "required": ["queries"],
        },
    },
    {
        "name": "fb_diagnose",
        "description": (
            "Run a build/test command (dotnet, pytest, ruff, cmake/idf.py), condense errors, "
            "and auto-bundle ±N lines of code around each failing file:line in 1 call."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Build/test/lint command to execute"},
                "cwd": {"type": "string", "description": "Optional working directory"},
                "context_lines": {"type": "integer", "default": 8},
                "timeout_ms": {"type": "integer", "default": 120000, "description": "Timeout in ms (default 120000, max 300000)"},
                "max_bytes": {"type": "integer", "default": 12000},
            },
            "required": ["command"],
        },
    },
    {
        "name": "fb_impact",
        "description": (
            "Analyze git diff (or explicit symbols) to list changed symbols, cross-file callers/references "
            "(bounded transitive hops + heuristic interface/DI relations), and suggested related test files in 1 call."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "root": {"type": "string", "description": "Optional repo root directory (default cwd)"},
                "symbols": {"type": "array", "items": {"type": "string"}, "description": "Optional explicit symbols instead of git diff"},
                "include_tests": {"type": "boolean", "default": True},
                "depth": {"type": "integer", "default": 2, "minimum": 1, "maximum": 3, "description": "Transitive caller hop depth (1=direct, 2=callers-of-callers, max 3)"},
                "max_bytes": {"type": "integer", "default": 12000},
            },
        },
    },
    {
        "name": "fb_doc_drift",
        "description": (
            "Deterministically detect contradictions and stale claims across active repo markdown docs "
            "against actual repo state (test counts, .NET TargetFramework, missing paths, retired features). "
            "Excludes vendored/third-party and backup directories by default."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "root": {"type": "string", "description": "Optional repo root directory (default cwd)"},
                "include_vendored": {"type": "boolean", "default": False, "description": "Include vendored/third-party subdirectories in drift scan"},
                "max_bytes": {"type": "integer", "default": 12000},
            },
        },
    },
    {
        "name": "fb_refs",
        "description": "Find cross-file references and callers for a symbol in the repository without spawning a shell.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Symbol name or qualname (e.g. Class.Method)"},
                "root": {"type": "string", "description": "Optional repo root directory (default cwd)"},
                "code_only": {"type": "boolean", "default": False, "description": "Exclude markdown/doc files from references"},
                "limit": {"type": "integer", "default": 20},
                "max_bytes": {"type": "integer", "default": 4096},
            },
            "required": ["symbol"],
        },
    },
    {
        "name": "fb_map",
        "description": "Build or query the compact structural repository symbol map without spawning a shell.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "root": {"type": "string", "description": "Optional repo root directory (default cwd)"},
                "query": {"type": "string", "description": "Optional filter keyword for files/symbols"},
                "limit": {"type": "integer", "default": 40, "description": "Max files to display before omitting (1-120)"},
                "max_bytes": {"type": "integer", "default": 4096},
            },
        },
    },
    {
        "name": "fb_graph_status",
        "description": "Show/refresh FrostByte SQLite codegraph, or run mode=diff_impact|unused|arch.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "root": {"type": "string", "description": "Optional repo root directory (default cwd)"},
                "mode": {"type": "string", "default": "status", "description": "status, diff_impact, unused, or arch"},
                "refresh": {"type": "boolean", "default": False, "description": "Run incremental mtime/size refresh"},
                "force": {"type": "boolean", "default": False, "description": "Force full re-index"},
                "base_ref": {"type": "string", "description": "Optional git ref for mode=diff_impact"},
                "limit": {"type": "integer", "default": 20},
                "max_bytes": {"type": "integer", "default": 3200},
            },
        },
    },
    {
        "name": "fb_pack",
        "description": "1-call budgeted context pack: top matching symbols with signatures, 1-hop callers/callees, Auto Test Picker, symbol pins, and fb_read_slices pointers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Symbol name, concept, or file keyword"},
                "root": {"type": "string", "description": "Optional repo root directory (default cwd)"},
                "limit": {"type": "integer", "default": 6, "description": "Max matching symbols (1-20)"},
                "max_bytes": {"type": "integer", "default": 3200},
            },
            "required": ["query"],
        },
    },
    {
        "name": "fb_trace",
        "description": "Trace multi-hop callers and/or callees for a symbol with live staleness verification, exact/heuristic confidence, and related tests.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Symbol name or qualname"},
                "root": {"type": "string", "description": "Optional repo root directory (default cwd)"},
                "direction": {"type": "string", "default": "both", "description": "callers, callees, or both"},
                "depth": {"type": "integer", "default": 2, "description": "Max hop depth (1-3)"},
                "limit": {"type": "integer", "default": 10},
                "max_bytes": {"type": "integer", "default": 3200},
            },
            "required": ["symbol"],
        },
    },
    {
        "name": "fb_verify_refs",
        "description": "Deterministic 0-LLM pre-edit grounding check: verify file paths, symbol existence, and Python call kwargs/arity before editing.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "root": {"type": "string", "description": "Optional repo root directory (default cwd)"},
                "paths": {"type": "array", "items": {"type": "string"}, "description": "File paths to verify"},
                "symbols": {"type": "array", "items": {"type": "string"}, "description": "Symbol names to verify"},
                "calls": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "symbol": {"type": "string"},
                            "kwargs": {"type": "array", "items": {"type": "string"}},
                            "positional_count": {"type": "integer"},
                        },
                    },
                    "description": "Optional call signatures to validate against indexed params",
                },
                "max_bytes": {"type": "integer", "default": 2400},
            },
        },
    },
    {
        "name": "fb_pin",
        "description": "Add, list, remove, export, or import symbol/file-linked architectural invariants/pitfalls.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "default": "list", "description": "add, list, remove/delete, export, or import"},
                "root": {"type": "string", "description": "Optional repo root directory (default cwd)"},
                "target_path": {"type": "string", "description": "Relative file path (or JSON path for export/import)"},
                "target_symbol": {"type": "string", "description": "Symbol name or qualname"},
                "kind": {"type": "string", "default": "invariant", "description": "invariant, pitfall, or decision"},
                "note": {"type": "string", "description": "Short 1-line invariant or warning"},
                "pin_id": {"type": "integer", "description": "Pin ID for action=remove/delete"},
            },
        },
    },
]


_TOOL_BY_NAME: dict[str, dict[str, Any]] = {t["name"]: t for t in _TOOLS}

_NON_EMPTY_ARRAY_REQUIRED_TOOLS = frozenset({
    "fb_search",
    "fb_read_slices",
    "fb_apply_edits",
    "fb_batch_search",
})


def _format_expected_params(tool_name: str, schema: dict[str, Any]) -> str:
    props = schema.get("properties") or {}
    if not props:
        return f"Expected parameters for {tool_name}: none."
    req = set(schema.get("required") or [])
    parts: list[str] = []
    for k, spec in props.items():
        t = spec.get("type", "any")
        if isinstance(t, list):
            t = "|".join(str(x) for x in t)
        suffix = ", required" if k in req else ""
        parts.append(f"{k} ({t}{suffix})")
    return f"Expected parameters for {tool_name}: {', '.join(parts)}."


def _validate_tool_args(tool_name: str, args: dict[str, Any]) -> None:
    """Strictly validate MCP tool arguments against ``_TOOLS`` schema.

    Raises ``ValueError`` with explicit parameter names and expected schema on
    unknown keys, missing required keys, empty required strings/lists, or
    invalid types so agents never receive silent empty/no-op responses.
    """
    tool = _TOOL_BY_NAME.get(tool_name)
    if tool is None:
        return
    schema = tool.get("inputSchema") or {}
    props: dict[str, Any] = schema.get("properties") or {}
    required: list[str] = list(schema.get("required") or [])
    hint = _format_expected_params(tool_name, schema)

    unknown = [k for k in args if k not in props]
    if unknown:
        raise ValueError(f"Unknown parameter(s) for {tool_name}: {', '.join(unknown)}. {hint}")

    for req_key in required:
        if req_key not in args or args[req_key] is None:
            raise ValueError(f"Missing required parameter '{req_key}' for {tool_name}. {hint}")

    for key, val in args.items():
        if val is None:
            continue
        spec = props.get(key) or {}
        expected_type = spec.get("type")
        if expected_type == "string":
            if not isinstance(val, str):
                raise ValueError(f"Parameter '{key}' for {tool_name} must be a string. {hint}")
            if key in required and not val.strip():
                raise ValueError(f"Parameter '{key}' for {tool_name} must be a non-empty string. {hint}")
        elif expected_type == "array":
            if not isinstance(val, list):
                raise ValueError(f"Parameter '{key}' for {tool_name} must be a list. {hint}")
            if key in required and tool_name in _NON_EMPTY_ARRAY_REQUIRED_TOOLS and len(val) == 0:
                raise ValueError(f"Parameter '{key}' for {tool_name} must be a non-empty list. {hint}")
        elif expected_type == "boolean":
            if not isinstance(val, bool):
                raise ValueError(f"Parameter '{key}' for {tool_name} must be a boolean. {hint}")
        elif expected_type == "integer":
            if isinstance(val, bool):
                raise ValueError(f"{key} must be an integer")
            if isinstance(val, str) and val.strip() == "":
                continue
            if not isinstance(val, int):
                try:
                    int(val)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"{key} must be an integer") from exc

    # Item-level validation for composite array-of-object tools
    if tool_name == "fb_read_slices":
        item_props = ((props.get("requests") or {}).get("items") or {}).get("properties") or {}
        item_hint = f"Expected item keys: {', '.join(item_props.keys())}."
        for idx, item in enumerate(args.get("requests") or []):
            if not isinstance(item, dict):
                raise ValueError(f"requests[{idx}] for {tool_name} must be an object. {item_hint}")
            bad_keys = [k for k in item if k not in item_props]
            if bad_keys:
                raise ValueError(
                    f"Unknown key(s) in requests[{idx}] for {tool_name}: {', '.join(bad_keys)}. {item_hint}"
                )
            has_path = isinstance(item.get("path"), str) and bool(item["path"].strip())
            has_sid = item.get("source_id") is not None
            if not has_path and not has_sid:
                raise ValueError(
                    f"requests[{idx}] for {tool_name} must include 'path' or 'source_id'. {item_hint}"
                )
    elif tool_name == "fb_apply_edits":
        item_props = ((props.get("edits") or {}).get("items") or {}).get("properties") or {}
        item_hint = f"Expected item keys: {', '.join(item_props.keys())}."
        for idx, item in enumerate(args.get("edits") or []):
            if not isinstance(item, dict):
                raise ValueError(f"edits[{idx}] for {tool_name} must be an object. {item_hint}")
            bad_keys = [k for k in item if k not in item_props]
            if bad_keys:
                raise ValueError(
                    f"Unknown key(s) in edits[{idx}] for {tool_name}: {', '.join(bad_keys)}. {item_hint}"
                )
    elif tool_name == "fb_batch_search":
        allowed_q_keys = ("pattern", "query", "path", "regex")
        item_hint = f"Expected string pattern or object with keys: {', '.join(allowed_q_keys)}."
        for idx, item in enumerate(args.get("queries") or []):
            if isinstance(item, str):
                if not item.strip():
                    raise ValueError(f"queries[{idx}] for {tool_name} must be a non-empty string. {item_hint}")
            elif isinstance(item, dict):
                bad_keys = [k for k in item if k not in allowed_q_keys]
                if bad_keys:
                    raise ValueError(
                        f"Unknown key(s) in queries[{idx}] for {tool_name}: {', '.join(bad_keys)}. {item_hint}"
                    )
                pat = item.get("pattern") if item.get("pattern") is not None else item.get("query")
                if not isinstance(pat, str) or not pat.strip():
                    raise ValueError(
                        f"queries[{idx}] for {tool_name} must include a non-empty 'pattern'. {item_hint}"
                    )
            else:
                raise ValueError(f"queries[{idx}] for {tool_name} must be a string or object. {item_hint}")


def _tool_text(text: str, *, max_bytes: int = 8800) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": cap_utf8_bytes(text, max_bytes=max_bytes)}]}


def _opt_int(args: dict[str, Any], key: str, default: int, *, minimum: int, maximum: int) -> int:
    val = args.get(key)
    if val is None or val == "":
        num = default
    elif isinstance(val, bool):
        raise ValueError(f"{key} must be an integer")
    else:
        num = int(val)
    return max(minimum, min(maximum, num))


def _max_stdio_line_bytes() -> int:
    try:
        raw = int(os.environ.get("FROSTBYTE_MCP_MAX_LINE_BYTES") or (4 * 1024 * 1024))
    except (TypeError, ValueError):
        raw = 4 * 1024 * 1024
    return max(65_536, min(64 * 1024 * 1024, raw))


def handle_mcp_request(
    req: dict[str, Any],
    cfg: Config,
    *,
    store: ContextStore | None = None,
) -> dict[str, Any] | None:
    """Handle a single JSON-RPC 2.0 MCP request; returns None for notifications."""
    if not isinstance(req, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request: expected JSON object"},
        }
    raw_method = req.get("method")
    req_id = req.get("id")
    if not isinstance(raw_method, str) or not raw_method.strip():
        return {
            "jsonrpc": "2.0",
            "id": req_id if isinstance(req_id, (str, int)) and not isinstance(req_id, bool) else None,
            "error": {"code": -32600, "message": "Invalid Request: expected string method"},
        }
    method = raw_method
    raw_params = req.get("params")
    if raw_params is not None and not isinstance(raw_params, dict):
        if "id" not in req or (req_id is None and method.startswith("notifications/")):
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": "Invalid params: expected object"},
        }
    params = raw_params or {}

    # Notifications have no id
    if "id" not in req or (req_id is None and method.startswith("notifications/")):
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "frostbyte", "version": __version__},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method in {"tools/list", "tools/call"}:
        mitm_dir = cfg.data_dir / "mitm"
        disabled = set(load_shaping_config(mitm_dir)["disabled_prompt_components"])
        raw_excl = os.environ.get("FROSTBYTE_MCP_EXCLUDE_TOOLS", "")
        excluded = {t.strip() for t in raw_excl.split(",") if t.strip()}
        if method == "tools/list":
            tools = [
                t for t in _TOOLS
                if t["name"] not in excluded and not mcp_tool_rule(t["name"], "frostbyte", disabled)
            ]
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}

    if method == "tools/call":
        name = params.get("name", "")
        if isinstance(name, str):
            name = name.removeprefix("mcp__frostbyte__")
            if name in _TOOL_BY_NAME and (name in excluded or mcp_tool_rule(name, "frostbyte", disabled)):
                reason = "mcp_tool_excluded" if name in excluded else MCP_TOOL_DENIED
                append_jsonl(mitm_dir / "strip_audit.jsonl", {"event": reason, "surface": "frostbyte_mcp"})
                result = _tool_text(reason)
                return {"jsonrpc": "2.0", "id": req_id, "result": {**result, "isError": True}}
        raw_args = params.get("arguments")
        if raw_args is not None and not isinstance(raw_args, dict):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params: arguments must be an object"},
            }
        args = raw_args or {}

        def _get_store() -> ContextStore:
            nonlocal store
            if store is None:
                store = ContextStore(cfg.context_db_path)
            return store

        try:
            if name not in _TOOL_BY_NAME:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                }
            _validate_tool_args(name, args)

            if name == "fb_execute":
                res = execute_code(
                    str(args["language"]),
                    str(args["code"]),
                    timeout_ms=_opt_int(args, "timeout_ms", 30_000, minimum=500, maximum=300_000),
                    store=_get_store(),
                    intent=str(args.get("intent") or ""),
                )
                header = f"exit {res.exit_code} · {res.returned_bytes} B (raw {res.raw_bytes} B, {res.elapsed_ms}ms)"
                result = _tool_text(f"{header}\n{res.output}")
            elif name == "fb_batch":
                raw_cmds = args.get("commands")
                raw_qs = args.get("queries")
                if raw_cmds is not None and not isinstance(raw_cmds, list):
                    raise ValueError("commands must be a list")
                if raw_qs is not None and not isinstance(raw_qs, list):
                    raise ValueError("queries must be a list")
                out = execute_batch(
                    [str(c) for c in (raw_cmds or [])],
                    [str(q) for q in (raw_qs or [])][:20],
                    timeout_ms=_opt_int(args, "timeout_ms", 30_000, minimum=500, maximum=300_000),
                    store=_get_store(),
                )
                result = _tool_text(out["rendered"])
            elif name == "fb_index":
                st = _get_store()
                if args.get("path"):
                    idx = st.index_file(
                        Path(str(args["path"])),
                        label=str(args.get("label") or args["path"]),
                        source_type=str(args.get("source_type") or "auto"),
                    )
                elif args.get("content") is not None:
                    idx = st.index_text(
                        str(args.get("label") or "untitled"),
                        str(args.get("content") or ""),
                        source_type=str(args.get("source_type") or "auto"),
                    )
                else:
                    raise ValueError("Either 'content' or 'path' must be provided")
                result = _tool_text(
                    f"Indexed source #{idx.source_id} ({idx.label}): {idx.chunks} chunks, "
                    f"{idx.raw_bytes} B, reused={idx.reused}"
                )
            elif name == "fb_search":
                raw_sid = args.get("source_id")
                if isinstance(raw_sid, bool):
                    raise ValueError("source_id must be an integer")
                sid_val = int(raw_sid) if raw_sid is not None and str(raw_sid).strip() != "" else None
                raw_qs = args.get("queries")
                if raw_qs is not None and not isinstance(raw_qs, list):
                    raise ValueError("queries must be a list")
                hits = _get_store().search(
                    [str(q) for q in (raw_qs or [])][:20],
                    source_id=sid_val,
                    limit=_opt_int(args, "limit", 6, minimum=1, maximum=50),
                    max_bytes=_opt_int(args, "max_bytes", 6000, minimum=256, maximum=8800),
                )
                if not hits:
                    result = _tool_text("No matches found.")
                else:
                    blocks = [
                        f"### [source #{h.source_id}] {h.label} — {h.title}\n{h.body}"
                        for h in hits
                    ]
                    result = _tool_text("\n\n".join(blocks))
            elif name == "fb_stats":
                result = _tool_text(json.dumps(_get_store().stats(), indent=2))
            elif name == "fb_fetch":
                res = fetch_and_index(
                    str(args.get("url") or ""),
                    _get_store(),
                    label=str(args.get("label") or ""),
                    query=str(args.get("query") or ""),
                    max_search_bytes=_opt_int(args, "max_bytes", 4000, minimum=256, maximum=8800),
                )
                lines = [
                    f"Fetched & indexed {res['url']} as source #{res['source_id']} "
                    f"({res['raw_bytes']:,} B raw -> {res['markdown_bytes']:,} B md, {res['chunks']} chunks)."
                ]
                if res["hits"]:
                    lines.append("")
                    for h in res["hits"]:
                        lines.append(f"### {h['title']}\n{h['snippet']}")
                elif res["preview"]:
                    lines.append(f"\n{res['preview']}")
                lines.append(
                    f"\nSearch further with fb_search(source_id={res['source_id']}, queries=[...])."
                )
                result = _tool_text("\n".join(lines))
            elif name == "fb_read_slices":
                raw_reqs = args.get("requests")
                if raw_reqs is not None and not isinstance(raw_reqs, list):
                    raise ValueError("requests must be a list")
                needs_store = any(
                    isinstance(r, dict) and r.get("source_id") is not None
                    for r in (raw_reqs or [])
                )
                default_slice_bytes = (
                    SAFE_INLINE_OUTLINE_MAX_BYTES
                    if _is_outline_only_requests(raw_reqs or [])
                    else 7500
                )
                req_max_bytes = _opt_int(args, "max_bytes", default_slice_bytes, minimum=256, maximum=32768)
                text = read_slices(
                    list(raw_reqs or []),
                    max_bytes=req_max_bytes,
                    context_store=_get_store() if needs_store else None,
                    index_dir=cfg.data_dir / "symbol_index",
                    codegraph_dir=cfg.codegraph_dir,
                )
                result = _tool_text(text, max_bytes=req_max_bytes)
            elif name == "fb_apply_edits":
                raw_edits = args.get("edits")
                if raw_edits is not None and not isinstance(raw_edits, list):
                    raise ValueError("edits must be a list")
                res = apply_edits(
                    list(raw_edits or []),
                    verify=args.get("verify"),
                    dry_run=bool(args.get("dry_run", False)),
                )
                if res.get("error"):
                    result = {**_tool_text(str(res["error"])), "isError": True}
                else:
                    lines = [
                        f"Applied {res['applied']} edit(s) across {len(res['files'])} file(s)"
                        + (" [dry-run]" if res.get("dry_run") else "")
                        + f": {', '.join(res['files'])}"
                    ]
                    if res.get("verify"):
                        v = res["verify"]
                        lines.append(f"verify exit={v['exit_code']}\n{v['output']}")
                    result = _tool_text("\n".join(lines))
            elif name == "fb_batch_search":
                raw_qs = args.get("queries")
                if raw_qs is not None and not isinstance(raw_qs, list):
                    raise ValueError("queries must be a list")
                ctx_lines = _opt_int(args, "context_lines", 0, minimum=0, maximum=12)
                default_search_bytes = 7500
                req_max_bytes = _opt_int(args, "max_bytes", default_search_bytes, minimum=256, maximum=24576)
                text = batch_search(
                    list(raw_qs or []),
                    max_results_per_query=_opt_int(args, "max_results_per_query", 20, minimum=1, maximum=100),
                    context_lines=ctx_lines,
                    strict_context=bool(args.get("strict_context", False)),
                    max_bytes=req_max_bytes,
                )
                result = _tool_text(text, max_bytes=req_max_bytes)
            elif name == "fb_diagnose":
                req_max_bytes = _opt_int(args, "max_bytes", 12000, minimum=512, maximum=24576)
                text = diagnose_command(
                    str(args["command"]),
                    cwd=str(args["cwd"]) if args.get("cwd") else None,
                    context_lines=_opt_int(args, "context_lines", 8, minimum=1, maximum=20),
                    timeout_ms=_opt_int(args, "timeout_ms", 120_000, minimum=1000, maximum=300_000),
                    max_bytes=req_max_bytes,
                    store=_get_store(),
                )
                result = _tool_text(text, max_bytes=req_max_bytes)
            elif name == "fb_impact":
                raw_syms = args.get("symbols")
                req_max_bytes = _opt_int(args, "max_bytes", 12000, minimum=512, maximum=24576)
                text = analyze_impact(
                    root=str(args.get("root") or "."),
                    symbols=[str(s) for s in raw_syms] if isinstance(raw_syms, list) else None,
                    include_tests=bool(args.get("include_tests", True)),
                    depth=_opt_int(args, "depth", 2, minimum=1, maximum=3),
                    max_bytes=req_max_bytes,
                    index_dir=cfg.symbol_index_dir,
                )
                result = _tool_text(text, max_bytes=req_max_bytes)
            elif name == "fb_doc_drift":
                req_max_bytes = _opt_int(args, "max_bytes", 12000, minimum=512, maximum=24576)
                rep = detect_doc_drift(
                    root=str(args.get("root") or "."),
                    include_vendored=bool(args.get("include_vendored", False)),
                    max_bytes=req_max_bytes,
                )
                result = _tool_text(str(rep["rendered"]), max_bytes=req_max_bytes)
            elif name == "fb_refs":
                root_p = Path(str(args.get("root") or ".")).resolve()
                req_max_bytes = _opt_int(args, "max_bytes", 4096, minimum=512, maximum=24576)
                _, ref_out, _, _, _ = find_references(
                    str(args["symbol"]),
                    root_p,
                    limit=_opt_int(args, "limit", 20, minimum=1, maximum=100),
                    max_bytes=req_max_bytes,
                    index_dir=cfg.symbol_index_dir,
                    code_only=bool(args.get("code_only", False)),
                    truncation_hint="use fb_refs(symbol=..., limit=..., code_only=true) for full list",
                )
                result = _tool_text(ref_out, max_bytes=req_max_bytes)
            elif name == "fb_map":
                root_p = Path(str(args.get("root") or ".")).resolve()
                map_p = default_map_path(cfg.data_dir / "repo_maps", root_p)
                req_max_bytes = _opt_int(args, "max_bytes", 4096, minimum=512, maximum=24576)
                _, map_out, _, _, _ = build_repo_map(
                    root_p,
                    map_path=map_p,
                    index_dir=cfg.symbol_index_dir,
                    query=str(args["query"]) if args.get("query") else None,
                    limit=_opt_int(args, "limit", 40, minimum=1, maximum=120),
                    max_bytes=req_max_bytes,
                    hint_style="mcp",
                )
                result = _tool_text(map_out, max_bytes=req_max_bytes)
            elif name == "fb_graph_status":
                g_mode = str(args.get("mode") or "status").strip().lower()
                req_max_bytes = _opt_int(args, "max_bytes", 3200, minimum=512, maximum=24576)
                if g_mode == "diff_impact":
                    text = diff_impact(
                        root=str(args.get("root") or "."),
                        codegraph_dir=cfg.codegraph_dir,
                        index_dir=cfg.symbol_index_dir,
                        base_ref=str(args.get("base_ref") or ""),
                        max_bytes=req_max_bytes,
                    )
                elif g_mode == "unused":
                    text = find_unused_symbols(
                        root=str(args.get("root") or "."),
                        codegraph_dir=cfg.codegraph_dir,
                        index_dir=cfg.symbol_index_dir,
                        limit=_opt_int(args, "limit", 30, minimum=1, maximum=100),
                        max_bytes=req_max_bytes,
                    )
                elif g_mode == "arch":
                    text = arch_summary(
                        root=str(args.get("root") or "."),
                        codegraph_dir=cfg.codegraph_dir,
                        index_dir=cfg.symbol_index_dir,
                        limit=_opt_int(args, "limit", 20, minimum=1, maximum=50),
                        max_bytes=req_max_bytes,
                    )
                else:
                    text = format_graph_status(
                        root=str(args.get("root") or "."),
                        codegraph_dir=cfg.codegraph_dir,
                        index_dir=cfg.symbol_index_dir,
                        refresh=bool(args.get("refresh", False)),
                        force=bool(args.get("force", False)),
                    )
                result = _tool_text(text, max_bytes=req_max_bytes)
            elif name == "fb_pack":
                req_max_bytes = _opt_int(args, "max_bytes", 3200, minimum=512, maximum=24576)
                text = pack_context(
                    str(args["query"]),
                    root=str(args.get("root") or "."),
                    codegraph_dir=cfg.codegraph_dir,
                    index_dir=cfg.symbol_index_dir,
                    limit=_opt_int(args, "limit", 6, minimum=1, maximum=20),
                    max_bytes=req_max_bytes,
                )
                result = _tool_text(text, max_bytes=req_max_bytes)
            elif name == "fb_trace":
                req_max_bytes = _opt_int(args, "max_bytes", 3200, minimum=512, maximum=24576)
                text = trace_symbol(
                    str(args["symbol"]),
                    root=str(args.get("root") or "."),
                    codegraph_dir=cfg.codegraph_dir,
                    index_dir=cfg.symbol_index_dir,
                    direction=str(args.get("direction") or "both"),
                    depth=_opt_int(args, "depth", 2, minimum=1, maximum=3),
                    limit=_opt_int(args, "limit", 10, minimum=1, maximum=50),
                    max_bytes=req_max_bytes,
                )
                result = _tool_text(text, max_bytes=req_max_bytes)
            elif name == "fb_verify_refs":
                req_max_bytes = _opt_int(args, "max_bytes", 2400, minimum=512, maximum=24576)
                text = verify_refs(
                    root=str(args.get("root") or "."),
                    codegraph_dir=cfg.codegraph_dir,
                    index_dir=cfg.symbol_index_dir,
                    paths=list(args.get("paths") or []) if isinstance(args.get("paths"), list) else None,
                    symbols=list(args.get("symbols") or []) if isinstance(args.get("symbols"), list) else None,
                    calls=list(args.get("calls") or []) if isinstance(args.get("calls"), list) else None,
                    max_bytes=req_max_bytes,
                )
                result = _tool_text(text, max_bytes=req_max_bytes)
            elif name == "fb_pin":
                raw_pid = args.get("pin_id")
                text = manage_pins(
                    action=str(args.get("action") or "list"),
                    root=str(args.get("root") or "."),
                    codegraph_dir=cfg.codegraph_dir,
                    index_dir=cfg.symbol_index_dir,
                    target_path=str(args.get("target_path") or ""),
                    target_symbol=str(args.get("target_symbol") or ""),
                    kind=str(args.get("kind") or "invariant"),
                    note=str(args.get("note") or ""),
                    pin_id=int(raw_pid) if raw_pid is not None else None,
                )
                result = _tool_text(text)
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                }
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {**_tool_text(f"Error: {exc}"), "isError": True},
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio(cfg: Config) -> int:
    """Run blocking stdio JSON-RPC loop with bounded line reads and error isolation."""
    max_line_bytes = _max_stdio_line_bytes()
    shared_store: ContextStore | None = None

    def _emit(payload: dict[str, Any]) -> bool:
        try:
            sys.stdout.write(json.dumps(payload) + "\n")
            sys.stdout.flush()
            return True
        except (BrokenPipeError, OSError):
            return False

    while True:
        try:
            raw_line = sys.stdin.readline(max_line_bytes + 1)
        except UnicodeDecodeError:
            if not _emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error: invalid UTF-8"}}):
                break
            continue
        except OSError:
            break
        if not raw_line:
            break
        if len(raw_line) > max_line_bytes and not raw_line.endswith("\n"):
            # Drain remainder of oversized line so framing stays synchronized.
            while True:
                try:
                    chunk = sys.stdin.readline(65_536)
                except (UnicodeDecodeError, OSError):
                    break
                if not chunk or chunk.endswith("\n"):
                    break
            if not _emit(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": -32600,
                        "message": f"Invalid Request: line exceeds {max_line_bytes} char limit",
                    },
                }
            ):
                break
            continue

        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            if not _emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}):
                break
            continue

        try:
            if shared_store is None and isinstance(req, dict) and req.get("method") == "tools/call":
                params = req.get("params") if isinstance(req.get("params"), dict) else {}
                tool_name = str(params.get("name") or "")
                if tool_name in {"fb_execute", "fb_batch", "fb_index", "fb_search", "fb_stats", "fb_fetch", "fb_read_slices", "fb_diagnose"}:
                    try:
                        shared_store = ContextStore(cfg.context_db_path)
                    except Exception:
                        # Let handle_mcp_request surface tool error cleanly inside try/except
                        shared_store = None
            resp = handle_mcp_request(req, cfg, store=shared_store)
        except Exception as exc:
            req_id = req.get("id") if isinstance(req, dict) else None
            if not isinstance(req_id, (str, int)) or isinstance(req_id, bool):
                req_id = None
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": f"Internal error: {exc}"},
            }
        if resp is not None:
            if not _emit(resp):
                break
    return 0
