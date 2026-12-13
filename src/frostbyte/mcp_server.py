"""Minimal stdio JSON-RPC 2.0 MCP server for FrostByte Context Mode tools."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from frostbyte import __version__
from frostbyte.config import Config
from frostbyte.composite_tools import apply_edits, batch_search, cap_utf8_bytes, read_slices
from frostbyte.context_store import ContextStore, fetch_and_index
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
        "description": "Read multiple line ranges, symbols, or file outlines across files in one call (<= 8.8 KB cap).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "requests": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "start_line": {"type": "integer"},
                            "end_line": {"type": "integer"},
                            "symbol": {"type": "string", "description": "Optional symbol name/qualname instead of line range"},
                            "outline": {"type": "boolean", "description": "Set true to return file symbol outline"},
                            "signatures_only": {"type": "boolean"},
                        },
                        "required": ["path"],
                    },
                },
                "max_bytes": {"type": "integer", "description": "Max response bytes (default 8000)"},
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
                "max_results_per_query": {"type": "integer"},
                "max_bytes": {"type": "integer"},
            },
            "required": ["queries"],
        },
    },
]


def _tool_text(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": cap_utf8_bytes(text, max_bytes=8800)}]}


def handle_mcp_request(req: dict[str, Any], cfg: Config) -> dict[str, Any] | None:
    """Handle a single JSON-RPC 2.0 MCP request; returns None for notifications."""
    method = req.get("method", "")
    req_id = req.get("id")
    params = req.get("params") or {}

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

    if method == "tools/list":
        raw_excl = os.environ.get("FROSTBYTE_MCP_EXCLUDE_TOOLS", "")
        excluded = {t.strip() for t in raw_excl.split(",") if t.strip()}
        tools = [t for t in _TOOLS if t["name"] not in excluded] if excluded else _TOOLS
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}

    if method == "tools/call":
        name = params.get("name", "")
        args = params.get("arguments") or {}
        store = ContextStore(cfg.context_db_path)
        try:
            if name == "fb_execute":
                res = execute_code(
                    str(args.get("language") or "python"),
                    str(args.get("code") or ""),
                    timeout_ms=int(args.get("timeout_ms") or 30_000),
                    store=store,
                    intent=str(args.get("intent") or ""),
                )
                header = f"exit {res.exit_code} · {res.returned_bytes} B (raw {res.raw_bytes} B, {res.elapsed_ms}ms)"
                result = _tool_text(f"{header}\n{res.output}")
            elif name == "fb_batch":
                out = execute_batch(
                    [str(c) for c in (args.get("commands") or [])],
                    [str(q) for q in (args.get("queries") or [])],
                    timeout_ms=int(args.get("timeout_ms") or 30_000),
                    store=store,
                )
                result = _tool_text(out["rendered"])
            elif name == "fb_index":
                if args.get("path"):
                    idx = store.index_file(
                        Path(str(args["path"])),
                        label=str(args.get("label") or args["path"]),
                        source_type=str(args.get("source_type", "auto")),
                    )
                else:
                    idx = store.index_text(
                        str(args.get("label", "untitled")),
                        str(args.get("content", "")),
                        source_type=str(args.get("source_type", "auto")),
                    )
                result = _tool_text(
                    f"Indexed source #{idx.source_id} ({idx.label}): {idx.chunks} chunks, "
                    f"{idx.raw_bytes} B, reused={idx.reused}"
                )
            elif name == "fb_search":
                raw_sid = args.get("source_id")
                sid_val = int(raw_sid) if raw_sid is not None and str(raw_sid).strip() != "" else None
                hits = store.search(
                    [str(q) for q in (args.get("queries") or [])],
                    source_id=sid_val,
                    limit=int(args.get("limit") or 6),
                    max_bytes=int(args.get("max_bytes") or 6000),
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
                result = _tool_text(json.dumps(store.stats(), indent=2))
            elif name == "fb_fetch":
                res = fetch_and_index(
                    str(args.get("url", "")),
                    store,
                    label=str(args.get("label") or ""),
                    query=str(args.get("query") or ""),
                    max_search_bytes=int(args.get("max_bytes") or 4000),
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
                text = read_slices(
                    list(args.get("requests") or []),
                    max_bytes=min(8800, int(args.get("max_bytes") or 8000)),
                )
                result = _tool_text(text)
            elif name == "fb_apply_edits":
                res = apply_edits(
                    list(args.get("edits") or []),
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
                text = batch_search(
                    list(args.get("queries") or []),
                    max_results_per_query=int(args.get("max_results_per_query") or 12),
                    max_bytes=min(8800, int(args.get("max_bytes") or 8000)),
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
    """Run blocking stdio JSON-RPC loop."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        resp = handle_mcp_request(req, cfg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
    return 0
