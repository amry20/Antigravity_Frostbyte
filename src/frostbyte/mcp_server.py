"""Minimal stdio JSON-RPC 2.0 MCP server for FrostByte Context Mode tools."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

from frostbyte import __version__
from frostbyte.config import Config
from frostbyte.codex_strip import MCP_TOOL_DENIED, mcp_tool_rule
from frostbyte.generation_shaper import load_shaping_config
from frostbyte.state_store import append_jsonl
from frostbyte.composite_tools import (
    SAFE_NO_SPILL_MAX_BYTES,
    _compute_default_slice_max_bytes,
    apply_edits,
    batch_search,
    cap_utf8_bytes,
    preflight_edits,
    read_slices,
)
from frostbyte.context_store import ContextStore, fetch_and_index
from frostbyte.dev_tools import analyze_impact, detect_doc_drift, diagnose_command
from frostbyte.edit_guards import ReadTracker, SNAP_FUNCTION_SLACK_BYTES, default_read_tracker
from frostbyte.ledger import SavingsLedger
from frostbyte.refs import find_references
from frostbyte.serena_tools import replace_in_files, restore_replacements
from frostbyte.repo_map import build_repo_map, default_map_path
from frostbyte.sandbox import execute_batch, execute_code
from frostbyte.thrash_guard import append_nudge_within_budget, check_thrash, record_thrash_success


_TURN_SLICE_BUDGET_LOCK = threading.Lock()
_TURN_SLICE_BUDGET_WINDOW_SEC = 4.0
_TURN_SLICE_BUDGET_STATE: dict[str, dict[str, float | int]] = {}

_RUNTIME_PID = os.getpid()
_RUNTIME_STARTED_AT_UTC = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
_RUNTIME_TRACKED_MODULES = (
    "mcp_server.py",
    "headshot_anti_reread.py",
    "composite_tools.py",
    "edit_guards.py",
)


def _file_sha256_hex(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _snapshot_module_sha256() -> dict[str, str]:
    pkg_dir = Path(__file__).resolve().parent
    return {name: _file_sha256_hex(pkg_dir / name) for name in _RUNTIME_TRACKED_MODULES}


_RUNTIME_LOADED_SHA256: dict[str, str] = _snapshot_module_sha256()


def _mcp_runtime_info() -> dict[str, Any]:
    """Return auditable MCP process identity and loaded vs. disk SHA-256 digests."""
    disk_sha = _snapshot_module_sha256()
    stale = any(
        _RUNTIME_LOADED_SHA256.get(k) != disk_sha.get(k)
        for k in _RUNTIME_TRACKED_MODULES
    )
    return {
        "pid": _RUNTIME_PID,
        "started_at_utc": _RUNTIME_STARTED_AT_UTC,
        "version": __version__,
        "module_dir": str(Path(__file__).resolve().parent),
        "loaded_sha256": dict(_RUNTIME_LOADED_SHA256),
        "disk_sha256": disk_sha,
        "stale_process": stale,
    }


def _reset_turn_slice_budget(scope_key: str | None = None) -> None:
    """Reset per-turn cumulative fb_read_slices budget state (used in tests)."""
    with _TURN_SLICE_BUDGET_LOCK:
        if scope_key is None:
            _TURN_SLICE_BUDGET_STATE.clear()
        else:
            _TURN_SLICE_BUDGET_STATE.pop(scope_key, None)


def _check_turn_slice_budget(cfg: Config, req_max_bytes: int, *, exempt: bool) -> tuple[int, bool]:
    """Return ``(effective_max_bytes, should_archive_stub)`` under cfg.guard_read_turn_max_bytes."""
    budget = int(getattr(cfg, "guard_read_turn_max_bytes", 0) or 0)
    if budget <= 0 or exempt:
        return req_max_bytes, False
    scope_key = str(cfg.data_dir)
    now = time.monotonic()
    with _TURN_SLICE_BUDGET_LOCK:
        st = _TURN_SLICE_BUDGET_STATE.get(scope_key)
        if st is None or (now - float(st.get("ts", 0.0))) > _TURN_SLICE_BUDGET_WINDOW_SEC:
            return req_max_bytes, False
        used = int(st.get("bytes", 0))
        if used <= 0:
            return req_max_bytes, False
        remaining = max(0, budget - used)
        if remaining >= req_max_bytes:
            return req_max_bytes, False
        if remaining >= 2048:
            return remaining, False
        return req_max_bytes, True


def _record_turn_slice_bytes(cfg: Config, out_bytes: int) -> None:
    if out_bytes <= 0:
        return
    scope_key = str(cfg.data_dir)
    now = time.monotonic()
    with _TURN_SLICE_BUDGET_LOCK:
        st = _TURN_SLICE_BUDGET_STATE.get(scope_key)
        if st is None or (now - float(st.get("ts", 0.0))) > _TURN_SLICE_BUDGET_WINDOW_SEC:
            _TURN_SLICE_BUDGET_STATE[scope_key] = {"ts": now, "bytes": int(out_bytes)}
        else:
            st["ts"] = now
            st["bytes"] = int(st.get("bytes", 0)) + int(out_bytes)


def _resolve_mcp_session_id(
    cfg: Config,
    cwd: str | Path,
    session_id: str | None = None,
) -> str:
    """Resolve active FrostByte session_id for MCP telemetry & blackboard correlation."""
    explicit = str(session_id or "").strip()
    if explicit:
        return explicit
    env_sid = (os.environ.get("FROSTBYTE_SESSION_ID") or "").strip()
    if env_sid:
        return env_sid
    try:
        from frostbyte import collab_blackboard

        env_collab = (os.environ.get("FROSTBYTE_COLLAB_DIR") or "").strip()
        collab_base = None if env_collab else (cfg.data_dir / "collab")
        found = collab_blackboard.find_latest_session_for_workspace(cwd, base_dir=collab_base)
        if found:
            return str(found).strip()
    except Exception:
        pass
    return ""


def _record_mcp_savings(
    cfg: Config,
    *,
    cmd: str,
    cwd: str,
    raw_bytes: int,
    out_bytes: int,
    strategy: str,
    cached: bool = False,
    exit_code: int = 0,
    session_id: str | None = None,
    record_passthrough: bool = True,
) -> None:
    """Best-effort ledger recording for MCP tool calls and token savings."""
    raw_b = max(0, int(raw_bytes))
    out_b = max(0, int(out_bytes))
    if raw_b == 0 and out_b == 0:
        return
    if not record_passthrough and raw_b <= out_b:
        return
    eff_sid = _resolve_mcp_session_id(cfg, cwd, session_id)
    try:
        SavingsLedger(cfg.ledger_path).record(
            cmd=cmd,
            cwd=cwd,
            raw_bytes=raw_b,
            out_bytes=out_b,
            est_tokens_saved=max(0, (raw_b - out_b) // 4),
            exit_code=int(exit_code),
            cached=bool(cached),
            strategy=strategy,
            session_id=eff_sid,
        )
    except Exception:
        pass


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
        "description": "Search indexed outputs/documents or session journal events in SQLite FTS5 with BM25+recency RRF ranking within a strict byte budget.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "queries": {"type": "array", "items": {"type": "string"}},
                "source_id": {"type": "integer"},
                "scope": {"type": "string", "enum": ["project", "session", "events"], "default": "project"},
                "sort": {"type": "string", "enum": ["relevance", "timeline"], "default": "relevance"},
                "recency_rrf": {"type": "boolean", "default": True},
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
        "description": "Read multiple line ranges, symbols (with optional auto-locate & 1-turn context bundle), file outlines, or ContextStore source_id slices in one call.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "requests": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string", "description": "File path (optional when symbol or source_id is set)"},
                            "source_id": {"type": "integer", "description": "Optional ContextStore source_id instead of path"},
                            "start_line": {"type": "integer"},
                            "end_line": {"type": "integer"},
                            "symbol": {"type": "string", "description": "Optional symbol name/qualname (auto-locates file if path omitted)"},
                            "bundle": {"type": "boolean", "description": "Set true for 1-turn context bundle: code + local helper/type signatures + top callers + related tests"},
                            "outline": {"type": "boolean", "description": "Set true to return file symbol outline"},
                            "signatures_only": {"type": "boolean"},
                            "skeleton": {"type": "boolean", "description": "Set true for 60-80% denser AST/logic digest (preserves signatures, control flow, constants, guards, and exact line numbers)"},
                            "query": {"type": "string", "description": "Optional topic/keyword filter returning only matching sections/entries with exact line numbers (ideal for MEMORY.md / docs / large configs)"},
                            "offset": {"type": "integer", "description": "Optional 0-based symbol offset for outline/signatures pagination"},
                            "limit": {"type": "integer", "description": "Optional max symbol count for outline/signatures pagination"},
                            "depth": {"type": "integer", "description": "Optional outline nesting depth (0=top-level classes/funcs with child counts, 1=direct members; combine with symbol+outline=true to drill into one class)"},
                            "include_info": {"type": "boolean", "description": "Set true with outline/signatures_only (or include_body=false) to append concise 1-line contract docstrings"},
                            "include_body": {"type": "boolean", "description": "Set false with symbol to preview signature+contract without full body"},
                            "max_lines": {"type": "integer", "description": "Optional line count to read from start_line (omit both end_line and max_lines to read from start_line up to the byte budget)"},
                            "max_bytes": {"type": "integer", "description": "Optional byte budget for this specific slice/file (256-10000). Overrides automatic fair-share split so you control how much of each file to read"},
                        },
                    },
                },
                "max_bytes": {"type": "integer", "description": "Total inline byte budget for this call (default 9600, max 10000; hard-capped at 10000 B so output NEVER spills to output.txt). Choose the budget you need; to read >10000 B in 1 turn without spilling, split across parallel fb_read_slices calls."},
            },
            "required": ["requests"],
        },
    },
    {
        "name": "fb_apply_edits",
        "description": "Atomically validate (syntax + Gate #2 local-import + Gate #5 typed-attr/kwarg + Gate #6 symtable/AST undefined-name, unreachable-code & duplicate-dict-key guards) and apply up to 50 literal (PREFER exact 'target' or 'symbol' over raw start_line/end_line to avoid clipping neighbor lines), line-range, granular symbol-level (replace/before/after/delete), create_if_missing edits, OR safe multi-file batch_replace with optional diagnose-grade verify in 1 turn. For multi-file/large batches run fb_preflight_edits first (no replacement payload). Default best_effort=true applies valid files and reports failed edits instead of rejecting the entire batch.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "edits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "symbol": {"type": "string", "description": "Optional symbol qualname or Class/method path for AST-checked edit"},
                            "position": {"type": "string", "enum": ["replace", "before", "after", "delete"], "description": "Granular symbol edit position (default 'replace'; use 'before'/'after' to insert sibling code or 'delete' to remove symbol)"},
                            "start_line": {"type": "integer", "description": "Optional 1-based inclusive start line (omit target to replace start_line..end_line directly, or include target to scope replacement; for multiple line-range edits to one file, order highest start_line first)"},
                            "end_line": {"type": "integer", "description": "Optional 1-based inclusive end line (defaults to start_line when start_line is set)"},
                            "target": {"type": "string", "description": "Literal snippet to replace (optional when start_line, symbol, or create_if_missing is set)"},
                            "replacement": {"type": "string"},
                            "replace_all": {"type": "boolean"},
                            "create_if_missing": {"type": "boolean", "description": "Create a brand-new file with 'replacement' (still runs syntax, import, and attr/kwarg AST guards)"},
                        },
                        "required": ["path"],
                    },
                },
                "batch_replace": {
                    "type": "object",
                    "description": "Safe multi-file pattern replace (alternative to 'edits'): supports dry_run numbered preview (occ_1..N), selective occurrence_ids, expected_count atomic abort, and full AST guards.",
                    "properties": {
                        "needle": {"type": "string", "description": "Literal string or regex pattern to replace"},
                        "repl": {"type": "string", "description": "Replacement text (supports regex backrefs when mode='regex')"},
                        "mode": {"type": "string", "enum": ["literal", "regex"], "description": "Match mode (default 'literal')"},
                        "path": {"type": "string", "description": "Optional subdirectory or file relative to workspace root"},
                        "include_glob": {"type": "string", "description": "Optional file glob filter (e.g. 'src/**/*.py')"},
                        "exclude_glob": {"type": "string", "description": "Optional exclude glob filter"},
                        "occurrence_ids": {"type": "array", "items": {"type": "string"}, "description": "Optional list of occurrence IDs from dry_run preview (e.g. ['occ_1', 'occ_3'])"},
                        "expected_count": {"type": "integer", "description": "Optional exact expected occurrence count; aborts atomically if actual count differs"},
                        "max_bytes": {"type": "integer", "description": "Hard byte cap for batch replacement preview"},
                    },
                    "required": ["needle", "repl"],
                },
                "verify": {"type": "string", "description": "Optional build/test/lint command to run immediately after edits succeed (auto-slices failing lines on error)"},
                "verify_timeout_ms": {"type": "integer", "description": "Optional verify timeout in ms (default 60000, max 300000)"},
                "context_lines": {"type": "integer", "description": "Optional ±N lines around failing error locations when verify fails (default 8)"},
                "check_syntax": {"type": "boolean", "description": "Validate .py/.json syntax before writing (default true)"},
                "rollback_on_verify_fail": {"type": "boolean", "description": "Atomically restore edited files if verify fails (default false)"},
                "best_effort": {"type": "boolean", "description": "Apply valid files and report failed edits per-file instead of rejecting the entire batch (default true in MCP)"},
                "dry_run": {"type": "boolean"},
            },
        },
    },
    {
        "name": "fb_preflight_edits",
        "description": "Cheap preflight for fb_apply_edits: validates path/symbol/target/line-range/Read-before-edit gate WITHOUT sending replacement text (tiny args). Returns per-edit ready|needs_read|ambiguous|not_found|range_invalid plus candidate line numbers/read hints so large edit payloads are generated only once.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "edits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "symbol": {"type": "string"},
                            "position": {"type": "string", "enum": ["replace", "before", "after", "delete"]},
                            "start_line": {"type": "integer"},
                            "end_line": {"type": "integer"},
                            "target": {"type": "string"},
                            "replace_all": {"type": "boolean"},
                            "create_if_missing": {"type": "boolean"},
                        },
                        "required": ["path"],
                    },
                },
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
                "head_lines": {"type": "integer", "default": 0, "minimum": 0, "maximum": 100, "description": "Leading lines to keep on large PASS output before the omitted marker (default 0, max 100)"},
                "tail_lines": {"type": "integer", "default": 12, "minimum": 1, "maximum": 200, "description": "Trailing lines to keep on large PASS output (default 12, max 200)"},
                "timeout_ms": {"type": "integer", "default": 120000, "description": "Timeout in ms (default 120000, max 300000)"},
                "max_bytes": {"type": "integer", "default": 8000},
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
                "max_bytes": {"type": "integer", "default": 6000},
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
                "query": {"type": "string", "description": "Optional file/symbol filter or task query"},
                "pack": {"type": "boolean", "default": False, "description": "Ranked task context, key source, references and tests under one budget; requires query"},
                "limit": {"type": "integer", "default": 40, "description": "Max files to display before omitting (1-120)"},
                "max_bytes": {"type": "integer", "default": 4096},
            },
        },
    },
    {
        "name": "byom_status",
        "description": "Read-only BYOM gateway, provider count, IDE/CLI sync, and ChatGPT OAuth pool status (no secrets, zero spend).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mitm_dir": {"type": "string", "description": "Optional override for MITM data directory"},
            },
        },
    },
    {
        "name": "byom_stats",
        "description": "Read-only aggregated BYOM token, cache-hit, estimated cost, service_tier, and fallback telemetry from usage.jsonl.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 200, "description": "Recent BYOM records to summarize (1-2000)"},
                "mitm_dir": {"type": "string", "description": "Optional override for MITM data directory"},
            },
        },
    },
    {
        "name": "byom_routes",
        "description": "Read-only BYOM routing rules, fallback order, role assignments, and circuit breaker/rate-limit policy.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mitm_dir": {"type": "string", "description": "Optional override for MITM data directory"},
            },
        },
    },
    {
        "name": "byom_models",
        "description": "Read-only list of configured BYOM providers and models (aliases, efforts, fast tier, context windows, pricing; secrets masked).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_disabled": {"type": "boolean", "default": False, "description": "Include disabled/hidden models"},
                "mitm_dir": {"type": "string", "description": "Optional override for MITM data directory"},
            },
        },
    },
]


_TOOL_BY_NAME: dict[str, dict[str, Any]] = {t["name"]: t for t in _TOOLS}

_NON_EMPTY_ARRAY_REQUIRED_TOOLS = frozenset({
    "fb_search",
    "fb_read_slices",
    "fb_apply_edits",
    "fb_preflight_edits",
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


# Client-wrapper metadata keys (e.g., Antigravity/IDE `call_mcp_tool` wrappers
# that require a `reason` field on every MCP call) are ignored when not part of
# a tool's own schema so strict validation never rejects valid calls.
_MCP_WRAPPER_METADATA_KEYS = frozenset({"reason"})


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

    unknown = [k for k in args if k not in props and k not in _MCP_WRAPPER_METADATA_KEYS]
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
            has_symbol = isinstance(item.get("symbol"), str) and bool(item["symbol"].strip())
            if not has_path and not has_sid and not has_symbol:
                raise ValueError(
                    f"requests[{idx}] for {tool_name} must include 'path', 'source_id', or 'symbol'. {item_hint}"
                )
            for int_k in ("max_bytes", "max_lines"):
                if int_k in item and item[int_k] is not None:
                    v = item[int_k]
                    if isinstance(v, bool):
                        raise ValueError(f"requests[{idx}].{int_k} must be an integer")
                    try:
                        int(v)
                    except (TypeError, ValueError) as exc:
                        raise ValueError(f"requests[{idx}].{int_k} must be an integer") from exc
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
        _req_meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        _meta_call_id = next(
            (
                str(_req_meta.get(k) or "").strip()
                for k in ("call_id", "tool_use_id", "toolCallId", "handoff_token")
                if str(_req_meta.get(k) or "").strip()
            ),
            "",
        )
        _meta_ws = next(
            (
                str(_req_meta.get(k) or "").strip()
                for k in ("workspace", "workspacePath", "workspace_path", "cwd", "root")
                if str(_req_meta.get(k) or "").strip()
            ),
            "",
        )

        def _valid_dir_path(raw_dir: str) -> Path | None:
            if not raw_dir:
                return None
            try:
                p = Path(raw_dir).expanduser().resolve()
                return p if p.is_dir() else None
            except OSError:
                return None

        def _resolve_handoff_workspace(tool_name_arg: str, tool_args: dict[str, Any]) -> tuple[Path | None, str, str]:
            meta_p = _valid_dir_path(_meta_ws)
            if meta_p is not None:
                return meta_p, "matched", "meta_workspace"
            try:
                from . import headshot_anti_reread as _hs_ar_ws_mcp

                h_res = _hs_ar_ws_mcp.resolve_mcp_tool_workspace_handoff(
                    tool_name=tool_name_arg,
                    args=tool_args,
                    call_id=_meta_call_id,
                    data_dir=cfg.data_dir,
                )
                st = str(h_res.get("status") or "missing")
                rsn = str(h_res.get("reason") or "")
                if st == "matched":
                    ws_p = _valid_dir_path(str(h_res.get("workspace") or "").strip())
                    if ws_p is not None:
                        return ws_p, "matched", rsn or "matched_handoff"
                if st == "ambiguous":
                    return None, "ambiguous", rsn or "ambiguous_concurrent_workspaces"
            except Exception:
                pass
            return None, "missing", "handoff_missing"

        def _is_abs_path_str(raw_p: Any) -> bool:
            s = str(raw_p or "").strip()
            if not s:
                return False
            try:
                return Path(s).expanduser().is_absolute()
            except OSError:
                return False

        def _ambiguous_ws_error(tool_name_arg: str) -> dict[str, Any]:
            msg = (
                f"[frostbyte: ambiguous concurrent workspaces for relative/default path in {tool_name_arg} — "
                "refusing silent fallback to shared MCP CWD. Pass an explicit absolute path/root/cwd or "
                "request metadata (_meta.workspace / _meta.call_id).]"
            )
            return {**_tool_text(msg, max_bytes=1200), "isError": True}

        def _resolve_tool_root(raw_root: Any, ws_root: Path | None) -> Path:
            base = ws_root if ws_root is not None else Path.cwd()
            raw_s = str(raw_root or "").strip()
            if not raw_s or raw_s == ".":
                return base.resolve()
            p = Path(raw_s).expanduser()
            return p.resolve() if p.is_absolute() else (base / p).resolve()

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
                _record_mcp_savings(
                    cfg,
                    cmd=f"fb_execute --lang {args['language']}",
                    cwd=str(Path.cwd()),
                    raw_bytes=res.raw_bytes,
                    out_bytes=res.returned_bytes,
                    strategy="ctx_sandbox",
                    exit_code=res.exit_code,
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
                _record_mcp_savings(
                    cfg,
                    cmd=f"fb_batch ({len(raw_cmds or [])} cmds)",
                    cwd=str(Path.cwd()),
                    raw_bytes=int(out.get("raw_bytes") or 0),
                    out_bytes=int(out.get("returned_bytes") or 0),
                    strategy="ctx_batch",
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
                rendered_index = (
                    f"Indexed source #{idx.source_id} ({idx.label}): {idx.chunks} chunks, "
                    f"{idx.raw_bytes} B, reused={idx.reused}"
                )
                _record_mcp_savings(
                    cfg,
                    cmd=f"fb_index {str(idx.label)[:60]}",
                    cwd=str(Path.cwd()),
                    raw_bytes=int(idx.raw_bytes or 0),
                    out_bytes=len(rendered_index.encode("utf-8", errors="replace")),
                    strategy="ctx_index",
                    cached=bool(idx.reused),
                )
                result = _tool_text(rendered_index)
            elif name == "fb_search":
                raw_sid = args.get("source_id")
                if isinstance(raw_sid, bool):
                    raise ValueError("source_id must be an integer")
                sid_val = int(raw_sid) if raw_sid is not None and str(raw_sid).strip() != "" else None
                raw_qs = args.get("queries")
                if raw_qs is not None and not isinstance(raw_qs, list):
                    raise ValueError("queries must be a list")
                search_scope = str(args.get("scope") or "project").strip().lower()
                search_sort = str(args.get("sort") or "relevance").strip().lower()
                use_rrf = bool(args.get("recency_rrf", True))
                search_sid = _resolve_mcp_session_id(cfg, str(Path.cwd())) if search_scope in {"session", "events"} else ""
                hits = _get_store().search(
                    [str(q) for q in (raw_qs or [])][:20],
                    source_id=sid_val,
                    session_id=search_sid or None,
                    scope=search_scope,
                    sort=search_sort,
                    recency_rrf=use_rrf,
                    limit=_opt_int(args, "limit", 6, minimum=1, maximum=50),
                    max_bytes=_opt_int(args, "max_bytes", 6000, minimum=256, maximum=8800),
                )
                if sid_val is not None:
                    try:
                        _get_store().record_ref_expand(sid_val, via="fb_search", session_id=search_sid)
                    except Exception:
                        pass
                if not hits:
                    rendered_search = "No matches found."
                else:
                    blocks = [
                        f"### [source #{h.source_id}] {h.label} — {h.title}\n{h.body}"
                        for h in hits
                    ]
                    rendered_search = "\n\n".join(blocks)
                search_out_b = len(rendered_search.encode("utf-8", errors="replace"))
                _record_mcp_savings(
                    cfg,
                    cmd=f"fb_search ({len(raw_qs or [])} qs)",
                    cwd=str(Path.cwd()),
                    raw_bytes=search_out_b,
                    out_bytes=search_out_b,
                    strategy="ctx_search",
                )
                result = _tool_text(rendered_search)
            elif name == "fb_stats":
                stats_payload = dict(_get_store().stats())
                stats_payload["mcp_runtime"] = _mcp_runtime_info()
                result = _tool_text(json.dumps(stats_payload, indent=2))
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
                rendered_fetch = "\n".join(lines)
                _record_mcp_savings(
                    cfg,
                    cmd=f"fb_fetch {str(res['url'])[:80]}",
                    cwd=str(Path.cwd()),
                    raw_bytes=int(res.get("raw_bytes") or 0),
                    out_bytes=len(rendered_fetch.encode("utf-8", errors="replace")),
                    strategy="ctx_fetch",
                )
                try:
                    _get_store().record_event(
                        "index",
                        f"fetched {res['url']} ({res['raw_bytes']:,} B -> {res['chunks']} chunks)",
                        session_id=_resolve_mcp_session_id(cfg, str(Path.cwd())),
                        tool_name="fb_fetch",
                        target=str(res["url"])[:160],
                        source_id=int(res["source_id"]),
                    )
                except Exception:
                    pass
                result = _tool_text(rendered_fetch)
            elif name == "fb_read_slices":
                raw_reqs = args.get("requests")
                if raw_reqs is not None and not isinstance(raw_reqs, list):
                    raise ValueError("requests must be a list")
                needs_store = any(
                    isinstance(r, dict) and r.get("source_id") is not None
                    for r in (raw_reqs or [])
                )
                default_slice_bytes = _compute_default_slice_max_bytes(raw_reqs or [])
                raw_max_arg = args.get("max_bytes")
                requested_max_bytes: int | None = None
                if raw_max_arg is not None and not (isinstance(raw_max_arg, str) and raw_max_arg.strip() == ""):
                    if isinstance(raw_max_arg, bool):
                        raise ValueError("max_bytes must be an integer")
                    try:
                        parsed_max = int(raw_max_arg)
                    except (TypeError, ValueError) as exc:
                        raise ValueError("max_bytes must be an integer") from exc
                    if parsed_max > SAFE_NO_SPILL_MAX_BYTES:
                        requested_max_bytes = parsed_max
                    eff_max_bytes = max(256, min(SAFE_NO_SPILL_MAX_BYTES, parsed_max))
                else:
                    eff_max_bytes = max(256, min(SAFE_NO_SPILL_MAX_BYTES, default_slice_bytes))
                slice_telemetry: dict[str, int] = {}
                _ar_sid = ""
                _ar_ws = _meta_ws
                _ar_ws_ambiguous = False
                _meta_sid = next(
                    (
                        str(_req_meta.get(k) or "").strip()
                        for k in ("session_id", "sessionId", "conversationId", "conversation_id")
                        if str(_req_meta.get(k) or "").strip()
                    ),
                    "",
                )
                if _meta_sid:
                    _ar_sid = _meta_sid
                if (not _ar_sid) or (not _ar_ws):
                    try:
                        from . import headshot_anti_reread as _hs_ar_mcp

                        _handoff = _hs_ar_mcp.resolve_mcp_read_handoff(
                            requests=list(raw_reqs or []),
                            max_bytes=raw_max_arg,
                            call_id=_meta_call_id,
                            data_dir=cfg.data_dir,
                        )
                        _h_status = str(_handoff.get("status") or "")
                        if _h_status == "matched":
                            if not _ar_sid:
                                _ar_sid = str(_handoff.get("sid") or "").strip()
                            if not _ar_ws:
                                _ar_ws = str(_handoff.get("workspace") or "").strip()
                        elif _h_status == "ambiguous":
                            # Ambiguous concurrent sessions: NEVER attribute another session's evidence
                            # and NEVER fall back to FROSTBYTE_SESSION_ID; emit auditable skip event.
                            _amb_ws = str(_handoff.get("shared_workspace") or "").strip()
                            if not _ar_ws and _amb_ws:
                                _ar_ws = _amb_ws
                            elif not _ar_ws:
                                _ar_ws_ambiguous = True
                            if not _ar_sid:
                                _ar_sid = ""
                                slice_telemetry["anti_reread_ambiguous_handoff"] = 1
                                _first_p = next(
                                    (
                                        str(r.get("path") or r.get("symbol") or "").strip()
                                        for r in (raw_reqs or [])
                                        if isinstance(r, dict) and (r.get("path") or r.get("symbol"))
                                    ),
                                    "",
                                )
                                _amb_ws_path = _valid_dir_path(_amb_ws)
                                _hs_ar_mcp.append_anti_reread_event(
                                    sid="ambiguous",
                                    tool_name="fb_read_slices",
                                    attempted_duplicate=False,
                                    intervened=False,
                                    action="skip_ambiguous_handoff",
                                    path=_first_p,
                                    legitimate_reread_reason=str(
                                        _handoff.get("reason") or "ambiguous_concurrent_sessions"
                                    ),
                                    workspace=_amb_ws_path if _amb_ws_path is not None else "",
                                    data_dir=cfg.data_dir,
                                )
                        elif not _ar_sid:
                            _ar_sid = (os.environ.get("FROSTBYTE_SESSION_ID") or "").strip()
                    except Exception:
                        if not _ar_sid:
                            _ar_sid = (os.environ.get("FROSTBYTE_SESSION_ID") or "").strip()
                _ar_ws_path = _valid_dir_path(_ar_ws)
                _has_rel_read_req = any(
                    isinstance(r, dict)
                    and r.get("source_id") is None
                    and bool(str(r.get("path") or "").strip())
                    and not _is_abs_path_str(r.get("path"))
                    for r in (raw_reqs or [])
                )
                if _ar_ws_ambiguous and _ar_ws_path is None and _has_rel_read_req:
                    result = _ambiguous_ws_error("fb_read_slices")
                else:
                    text = read_slices(
                        list(raw_reqs or []),
                        root=_ar_ws_path,
                        max_bytes=eff_max_bytes,
                        hard_max_bytes=SAFE_NO_SPILL_MAX_BYTES,
                        requested_max_bytes=requested_max_bytes,
                        context_store=_get_store() if needs_store else None,
                        index_dir=cfg.data_dir / "symbol_index",
                        telemetry=slice_telemetry,
                        session_id=_ar_sid or None,
                        data_dir=cfg.data_dir,
                    )
                    if needs_store:
                        for _req_item in raw_reqs or []:
                            if isinstance(_req_item, dict) and _req_item.get("source_id") is not None:
                                try:
                                    _get_store().record_ref_expand(int(_req_item["source_id"]), via="fb_read_slices")
                                except Exception:
                                    pass
                    out_bytes = len(text.encode("utf-8", errors="replace"))
                    _record_mcp_savings(
                        cfg,
                        cmd=f"fb_read_slices ({len(raw_reqs or [])} reqs)",
                        cwd=str(_ar_ws_path or Path.cwd()),
                        raw_bytes=slice_telemetry.get("raw_bytes", 0),
                        out_bytes=out_bytes,
                        strategy="mcp_read_slices",
                        cached=bool(slice_telemetry.get("cache_hits")),
                    )
                    result = _tool_text(text, max_bytes=SAFE_NO_SPILL_MAX_BYTES)
            elif name == "fb_preflight_edits":
                raw_edits = args.get("edits")
                if raw_edits is not None and not isinstance(raw_edits, list):
                    raise ValueError("edits must be a list")
                _pf_ws, _pf_ws_st, _ = _resolve_handoff_workspace("fb_preflight_edits", args)
                _pf_needs_ws = any(
                    isinstance(e, dict) and not _is_abs_path_str(e.get("path"))
                    for e in (raw_edits or [])
                )
                if _pf_ws_st == "ambiguous" and _pf_needs_ws:
                    result = _ambiguous_ws_error("fb_preflight_edits")
                else:
                    pf = preflight_edits(list(raw_edits or []), root=_pf_ws or Path.cwd(), require_raw_read=True)
                    pf_lines: list[str] = [
                        f"PREFLIGHT {'OK' if pf.get('ok') else 'NEEDS_FIX'}: {pf.get('summary') or ''}"
                    ]
                    for ent in pf.get("edits") or []:
                        span = ent.get("span")
                        span_txt = f" L{span[0]}-L{span[1]}" if isinstance(span, list) and len(span) == 2 else ""
                        status = "OK" if ent.get("ok") else str(ent.get("status") or "invalid").upper()
                        pf_line = f"- Edit #{ent.get('index')} {ent.get('path')}{span_txt}: {status}"
                        reason = str(ent.get("reason") or "").strip()
                        if reason:
                            pf_line += f" — {reason}"
                        pf_lines.append(pf_line)
                    result = _tool_text("\n".join(pf_lines), max_bytes=6000)
                    if not pf.get("ok"):
                        result["isError"] = True
            elif name == "fb_apply_edits":
                raw_edits = args.get("edits")
                raw_batch_replace = args.get("batch_replace")
                if raw_edits is not None and not isinstance(raw_edits, list):
                    raise ValueError("edits must be a list")
                if raw_batch_replace is not None and not isinstance(raw_batch_replace, dict):
                    raise ValueError("batch_replace must be an object")
                if raw_edits and raw_batch_replace:
                    raise ValueError("provide either 'edits' or 'batch_replace', not both")
                verify_cmd = args.get("verify")
                has_verify = isinstance(verify_cmd, str) and bool(verify_cmd.strip())
                verify_timeout_ms = _opt_int(args, "verify_timeout_ms", 60_000, minimum=1000, maximum=300_000)
                ctx_lines = _opt_int(args, "context_lines", 8, minimum=1, maximum=20)
                _edit_ws, _edit_ws_st, _ = _resolve_handoff_workspace("fb_apply_edits", args)
                _edit_needs_ws = (
                    (not _is_abs_path_str(raw_batch_replace.get("path")))
                    if raw_batch_replace is not None
                    else any(
                        isinstance(e, dict) and not _is_abs_path_str(e.get("path"))
                        for e in (raw_edits or [])
                    )
                )
                if _edit_ws_st == "ambiguous" and _edit_needs_ws:
                    result = _ambiguous_ws_error("fb_apply_edits")
                    return {"jsonrpc": "2.0", "id": req_id, "result": result}
                edit_root = _edit_ws or Path.cwd()
                edit_cwd = str(edit_root)
                edit_sid = _resolve_mcp_session_id(cfg, edit_cwd)
                edit_targets = (
                    [str(raw_batch_replace.get("path") or ".")]
                    if raw_batch_replace is not None else
                    [str(edit["path"]) for edit in raw_edits or [] if isinstance(edit, dict) and edit.get("path")]
                )
                edit_target_key = json.dumps(sorted(set(edit_targets)) or ["apply_edits"])

                def _edit_thrash_nudge(
                    text: str, rc: int, *, command: str, tool: str, output: str, budget: int, output_hash: str | None = None,
                ) -> str:
                    decision = check_thrash(
                        db_path=cfg.thrash_guard_db_path, tool_name=tool, command=command,
                        output=output, output_hash=output_hash, exit_code=rc, session_id=edit_sid, cwd=edit_cwd,
                        threshold=cfg.thrash_guard_threshold,
                    )
                    if not decision.nudge:
                        return text
                    text = cap_utf8_bytes(text, max_bytes=budget)
                    nudged = append_nudge_within_budget(text, decision.nudge, max_bytes=budget)
                    try:
                        _get_store().record_dna_metric(
                            "thrash_guard", "applied" if nudged != text else "skipped",
                            raw_chars=len(text), out_chars=len(nudged), reason=decision.kind,
                        )
                    except Exception:
                        pass
                    return nudged
                edit_dry = bool(args.get("dry_run", (raw_batch_replace or {}).get("dry_run", False)))
                if raw_batch_replace is not None:
                    br_dry = edit_dry
                    br_occ = raw_batch_replace.get("occurrence_ids")
                    if br_occ is not None and not isinstance(br_occ, list):
                        raise ValueError("batch_replace.occurrence_ids must be a list of strings")
                    br_exp = raw_batch_replace.get("expected_count")
                    br_exp_i = int(br_exp) if br_exp is not None and not isinstance(br_exp, bool) else None
                    res = replace_in_files(
                        str(raw_batch_replace.get("needle") or ""),
                        str(raw_batch_replace.get("repl") if raw_batch_replace.get("repl") is not None else ""),
                        mode=str(raw_batch_replace.get("mode") or "literal"),
                        root=edit_root,
                        relative_path=str(raw_batch_replace.get("path") or ""),
                        include_glob=str(raw_batch_replace.get("include_glob") or ""),
                        exclude_glob=str(raw_batch_replace.get("exclude_glob") or ""),
                        dry_run=br_dry,
                        occurrence_ids=br_occ,
                        expected_count=br_exp_i,
                        check_syntax=True,
                        require_raw_read=True,
                        max_bytes=int(raw_batch_replace.get("max_bytes", 6144)),
                        check_imports=True,
                        check_members=True,
                        check_scope=True,
                    )
                    if not res.get("error") and not res.get("dry_run") and has_verify and res.get("applied", 0) > 0:
                        v_tel: dict[str, Any] = {}
                        v_out = diagnose_command(
                            str(verify_cmd),
                            cwd=edit_cwd,
                            context_lines=ctx_lines,
                            timeout_ms=verify_timeout_ms,
                            store=_get_store(),
                            session_id=edit_sid or None,
                            telemetry=v_tel,
                        )
                        v_rc = int(v_tel.get("exit_code", 1))
                        res["verify"] = {
                            "exit_code": v_rc,
                            "passed": v_rc == 0,
                            "output": v_out,
                            "raw_bytes": int(v_tel.get("raw_bytes") or 0),
                            "raw_output_hash": v_tel.get("raw_output_hash"),
                        }
                        if v_rc != 0 and bool(args.get("rollback_on_verify_fail", False)):
                            rollback_errors = restore_replacements(res.get("backups") or {})
                            if rollback_errors:
                                res["error"] = "Verify failed and rollback was incomplete: " + "; ".join(rollback_errors)
                            else:
                                res["rolled_back"] = True
                else:
                    res = apply_edits(
                        list(raw_edits or []),
                        root=edit_root,
                        verify=verify_cmd,
                        verify_timeout=max(1, int(round(verify_timeout_ms / 1000.0))),
                        dry_run=bool(args.get("dry_run", False)),
                        check_syntax=True,
                        require_raw_read=True,
                        rollback_on_verify_fail=bool(args.get("rollback_on_verify_fail", False)),
                        context_lines=ctx_lines,
                        store=_get_store() if has_verify else None,
                        session_id=edit_sid or None,
                        index_dir=cfg.symbol_index_dir,
                        best_effort=bool(args.get("best_effort", True)),
                    )
                if res.get("error"):
                    err_text = str(res["error"])
                    err_b = len(err_text.encode("utf-8", errors="replace"))
                    _record_mcp_savings(
                        cfg,
                        cmd=f"fb_apply_edits ({len(raw_edits or [])} edits)",
                        cwd=edit_cwd,
                        raw_bytes=err_b,
                        out_bytes=err_b,
                        strategy="mcp_apply_edits",
                        exit_code=1,
                        session_id=edit_sid,
                    )
                    if cfg.thrash_guard_enabled and not edit_dry:
                        err_text = _edit_thrash_nudge(
                            err_text, 1, command=edit_target_key, tool="fb_apply_edits", output=err_text, budget=8800,
                        )
                    result = {**_tool_text(err_text), "isError": True}
                else:
                    if res.get("preview"):
                        prev_str = str(res["preview"])
                        if res.get("rolled_back"):
                            prev_str = prev_str.replace("[replace_in_files APPLIED:", "[replace_in_files ROLLED-BACK:", 1)
                        lines = [prev_str]
                        if res.get("rolled_back"):
                            lines.append("[rolled back on verify fail]")
                    else:
                        lines = [
                            f"Applied {res['applied']} edit(s) across {len(res['files'])} file(s)"
                            + (" [dry-run]" if res.get("dry_run") else "")
                            + (" [rolled back on verify fail]" if res.get("rolled_back") else "")
                            + f": {', '.join(res['files'])}"
                        ]
                    for cw in res.get("caller_warnings") or []:
                        lines.append(str(cw))
                    failed_edits_res = res.get("failed") or []
                    if failed_edits_res:
                        lines.append(
                            f"PARTIAL: {len(failed_edits_res)} edit(s) not applied — retry only these:"
                        )
                        for f in failed_edits_res[:8]:
                            why = str(f.get("reason") or "").strip()
                            why = why if len(why) <= 900 else why[:900] + "…"
                            lines.append(f"- Edit #{f.get('index')} ({f.get('path')}): {why}")
                    edit_rc = 0
                    verify_raw_b = 0
                    if res.get("verify"):
                        v = res["verify"]
                        edit_rc = int(v.get("exit_code", 0))
                        verify_raw_b = int(v.get("raw_bytes") or 0)
                        lines.append(f"verify exit={edit_rc}\n{v['output']}")
                    rendered_edit = "\n".join(lines)
                    edit_out_b = len(rendered_edit.encode("utf-8", errors="replace"))
                    _record_mcp_savings(
                        cfg,
                        cmd=f"fb_apply_edits ({len(raw_edits or [])} edits)",
                        cwd=edit_cwd,
                        raw_bytes=max(edit_out_b, verify_raw_b) if verify_raw_b > 0 else edit_out_b,
                        out_bytes=edit_out_b,
                        strategy="mcp_apply_edits",
                        exit_code=edit_rc,
                        session_id=edit_sid,
                    )
                    if not res.get("dry_run"):
                        try:
                            _get_store().record_event(
                                "error" if edit_rc != 0 else "edit",
                                f"applied {res['applied']} edit(s)" + (f" (verify exit={edit_rc})" if has_verify else ""),
                                session_id=edit_sid,
                                tool_name="fb_apply_edits",
                                target=", ".join(str(f) for f in res.get("files", [])[:4]),
                            )
                        except Exception:
                            pass
                    edit_budget = 12000 if has_verify else 8800
                    if cfg.thrash_guard_enabled and not res.get("dry_run"):
                        if edit_rc == 0:
                            record_thrash_success(
                                cfg.thrash_guard_db_path, session_id=edit_sid, cwd=edit_cwd,
                                command=verify_cmd if has_verify else None, edit_target=edit_target_key,
                            )
                        else:
                            rendered_edit = _edit_thrash_nudge(
                                rendered_edit, edit_rc, command=str(verify_cmd or edit_target_key), tool="cmd",
                                output=str((res.get("verify") or {}).get("output") or rendered_edit), budget=edit_budget,
                                output_hash=(res.get("verify") or {}).get("raw_output_hash"),
                            )
                    result = _tool_text(rendered_edit, max_bytes=edit_budget)
            elif name == "fb_batch_search":
                raw_qs = args.get("queries")
                if raw_qs is not None and not isinstance(raw_qs, list):
                    raise ValueError("queries must be a list")
                ctx_lines = _opt_int(args, "context_lines", 0, minimum=0, maximum=12)
                default_search_bytes = 5120
                req_max_bytes = _opt_int(args, "max_bytes", default_search_bytes, minimum=256, maximum=24576)
                search_telemetry: dict[str, int] = {}
                _search_ws, _search_ws_st, _ = _resolve_handoff_workspace("fb_batch_search", args)
                _search_needs_ws = any(
                    (not isinstance(q, dict)) or (not _is_abs_path_str(q.get("path")))
                    for q in (raw_qs or [])
                )
                if _search_ws_st == "ambiguous" and _search_needs_ws:
                    result = _ambiguous_ws_error("fb_batch_search")
                else:
                    text = batch_search(
                        list(raw_qs or []),
                        root=_search_ws,
                        max_results_per_query=_opt_int(args, "max_results_per_query", 20, minimum=1, maximum=100),
                        context_lines=ctx_lines,
                        strict_context=bool(args.get("strict_context", False)),
                        max_bytes=req_max_bytes,
                        telemetry=search_telemetry,
                    )
                    search_out_b = search_telemetry.get("out_bytes", len(text.encode("utf-8", errors="replace")))
                    _record_mcp_savings(
                        cfg,
                        cmd=f"fb_batch_search ({len(raw_qs or [])} qs)",
                        cwd=str(_search_ws or Path.cwd()),
                        raw_bytes=search_telemetry.get("raw_bytes", search_out_b),
                        out_bytes=search_out_b,
                        strategy="mcp_batch_search",
                    )
                    result = _tool_text(text, max_bytes=req_max_bytes)
            elif name == "fb_diagnose":
                req_max_bytes = _opt_int(args, "max_bytes", 10000, minimum=512, maximum=24576)
                _diag_ws, _diag_ws_st, _ = _resolve_handoff_workspace("fb_diagnose", args)
                if _diag_ws_st == "ambiguous" and not _is_abs_path_str(args.get("cwd")):
                    result = _ambiguous_ws_error("fb_diagnose")
                    return {"jsonrpc": "2.0", "id": req_id, "result": result}
                diag_root = _resolve_tool_root(args.get("cwd"), _diag_ws)
                diag_cwd = str(diag_root)
                diag_sid = _resolve_mcp_session_id(cfg, diag_cwd)
                diag_telemetry: dict[str, Any] = {}
                text = diagnose_command(
                    str(args["command"]),
                    cwd=diag_cwd if (args.get("cwd") or _diag_ws is not None) else None,
                    context_lines=_opt_int(args, "context_lines", 8, minimum=1, maximum=20),
                    head_lines=_opt_int(args, "head_lines", 0, minimum=0, maximum=100),
                    tail_lines=_opt_int(args, "tail_lines", 12, minimum=1, maximum=200),
                    timeout_ms=_opt_int(args, "timeout_ms", 120_000, minimum=1000, maximum=300_000),
                    max_bytes=req_max_bytes,
                    store=_get_store(),
                    session_id=diag_sid or None,
                    telemetry=diag_telemetry,
                )
                text = cap_utf8_bytes(text, max_bytes=req_max_bytes)
                diag_out_b = len(text.encode("utf-8", errors="replace"))
                if "verified_slices" in diag_telemetry:
                    default_read_tracker.record_verified_slices(diag_telemetry["verified_slices"], rendered=text, base_root=Path(diag_cwd))
                else:
                    default_read_tracker.record_search_output(text, base_root=Path(diag_cwd))
                diag_rc = int(diag_telemetry.get("exit_code", 1))
                _record_mcp_savings(
                    cfg,
                    cmd=f"fb_diagnose {str(args['command']).strip()[:80]}",
                    cwd=diag_cwd,
                    raw_bytes=int(diag_telemetry.get("raw_bytes", diag_out_b)),
                    out_bytes=diag_out_b,
                    strategy="mcp_diagnose",
                    exit_code=diag_rc,
                    session_id=diag_sid,
                )
                try:
                    _diag_first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")[:220]
                    _get_store().record_event(
                        "error" if diag_rc != 0 else "command",
                        f"exit={diag_rc}: {_diag_first}",
                        session_id=diag_sid,
                        tool_name="fb_diagnose",
                        target=str(args["command"]).strip()[:120],
                    )
                except Exception:
                    pass
                if cfg.thrash_guard_enabled and "exit_code" in diag_telemetry:
                    decision = check_thrash(
                        db_path=cfg.thrash_guard_db_path, tool_name="fb_diagnose", command=str(args["command"]),
                        output=text, output_hash=diag_telemetry.get("raw_output_hash"), exit_code=diag_rc,
                        session_id=diag_sid, cwd=diag_cwd, threshold=cfg.thrash_guard_threshold,
                    )
                    if decision.nudge:
                        original = text
                        text = append_nudge_within_budget(original, decision.nudge, max_bytes=req_max_bytes)
                        try:
                            _get_store().record_dna_metric(
                                "thrash_guard", "applied" if text != original else "skipped",
                                raw_chars=len(original), out_chars=len(text), reason=decision.kind,
                            )
                        except Exception:
                            pass
                result = _tool_text(text, max_bytes=req_max_bytes)
            elif name == "fb_impact":
                raw_syms = args.get("symbols")
                req_max_bytes = _opt_int(args, "max_bytes", 8000, minimum=512, maximum=24576)
                _impact_ws, _impact_ws_st, _ = _resolve_handoff_workspace("fb_impact", args)
                if _impact_ws_st == "ambiguous" and not _is_abs_path_str(args.get("root")):
                    result = _ambiguous_ws_error("fb_impact")
                    return {"jsonrpc": "2.0", "id": req_id, "result": result}
                impact_root = _resolve_tool_root(args.get("root"), _impact_ws)
                impact_telemetry: dict[str, int] = {}
                text = analyze_impact(
                    root=str(impact_root),
                    symbols=[str(s) for s in raw_syms] if isinstance(raw_syms, list) else None,
                    include_tests=bool(args.get("include_tests", True)),
                    depth=_opt_int(args, "depth", 2, minimum=1, maximum=3),
                    max_bytes=req_max_bytes,
                    index_dir=cfg.symbol_index_dir,
                    telemetry=impact_telemetry,
                )
                impact_out_b = impact_telemetry.get("out_bytes", len(text.encode("utf-8", errors="replace")))
                _record_mcp_savings(
                    cfg,
                    cmd=f"fb_impact {impact_root.name}",
                    cwd=str(impact_root),
                    raw_bytes=impact_telemetry.get("raw_bytes", impact_out_b),
                    out_bytes=impact_out_b,
                    strategy="refs_impact",
                )
                result = _tool_text(text, max_bytes=req_max_bytes)
            elif name == "fb_doc_drift":
                req_max_bytes = _opt_int(args, "max_bytes", 8000, minimum=512, maximum=24576)
                _drift_ws, _drift_ws_st, _ = _resolve_handoff_workspace("fb_doc_drift", args)
                if _drift_ws_st == "ambiguous" and not _is_abs_path_str(args.get("root")):
                    result = _ambiguous_ws_error("fb_doc_drift")
                    return {"jsonrpc": "2.0", "id": req_id, "result": result}
                drift_root = _resolve_tool_root(args.get("root"), _drift_ws)
                rep = detect_doc_drift(
                    root=str(drift_root),
                    include_vendored=bool(args.get("include_vendored", False)),
                    max_bytes=req_max_bytes,
                )
                rendered_drift = str(rep["rendered"])
                drift_out_b = len(rendered_drift.encode("utf-8", errors="replace"))
                _record_mcp_savings(
                    cfg,
                    cmd=f"fb_doc_drift {drift_root.name}",
                    cwd=str(drift_root),
                    raw_bytes=int(rep.get("raw_bytes") or drift_out_b),
                    out_bytes=drift_out_b,
                    strategy="mcp_doc_drift",
                    exit_code=0 if rep.get("ok") else 1,
                )
                result = _tool_text(rendered_drift, max_bytes=req_max_bytes)
            elif name == "fb_refs":
                _refs_ws, _refs_ws_st, _ = _resolve_handoff_workspace("fb_refs", args)
                if _refs_ws_st == "ambiguous" and not _is_abs_path_str(args.get("root")):
                    result = _ambiguous_ws_error("fb_refs")
                    return {"jsonrpc": "2.0", "id": req_id, "result": result}
                root_p = _resolve_tool_root(args.get("root"), _refs_ws)
                req_max_bytes = _opt_int(args, "max_bytes", 4096, minimum=512, maximum=24576)
                ref_rc, ref_out, ref_raw_b, ref_out_b, _ = find_references(
                    str(args["symbol"]),
                    root_p,
                    limit=_opt_int(args, "limit", 20, minimum=1, maximum=100),
                    max_bytes=req_max_bytes,
                    index_dir=cfg.symbol_index_dir,
                    code_only=bool(args.get("code_only", False)),
                    truncation_hint="use fb_refs(symbol=..., limit=..., code_only=true) for full list",
                )
                if ref_rc == 0:
                    _record_mcp_savings(
                        cfg,
                        cmd=f"fb_refs {args['symbol']}",
                        cwd=str(root_p if root_p.is_dir() else root_p.parent),
                        raw_bytes=ref_raw_b,
                        out_bytes=ref_out_b,
                        strategy="refs_scan",
                    )
                result = _tool_text(ref_out, max_bytes=req_max_bytes)
            elif name == "fb_map":
                _map_ws, _map_ws_st, _ = _resolve_handoff_workspace("fb_map", args)
                if _map_ws_st == "ambiguous" and not _is_abs_path_str(args.get("root")):
                    result = _ambiguous_ws_error("fb_map")
                    return {"jsonrpc": "2.0", "id": req_id, "result": result}
                root_p = _resolve_tool_root(args.get("root"), _map_ws)
                map_p = default_map_path(cfg.data_dir / "repo_maps", root_p)
                is_pack = bool(args.get("pack", False))
                map_telemetry: dict[str, Any] = {}
                req_max_bytes = _opt_int(args, "max_bytes", 8192 if is_pack else 4096, minimum=512, maximum=24576)
                map_rc, map_out, map_raw_b, map_out_b, cache_status = build_repo_map(
                    root_p,
                    map_path=map_p,
                    index_dir=cfg.symbol_index_dir,
                    query=str(args["query"]) if args.get("query") else None,
                    limit=_opt_int(args, "limit", 40, minimum=1, maximum=120),
                    max_bytes=req_max_bytes,
                    hint_style="mcp",
                    pack=is_pack,
                    telemetry=map_telemetry,
                )
                map_out = cap_utf8_bytes(map_out, max_bytes=req_max_bytes)
                if is_pack and map_rc == 0:
                    default_read_tracker.record_verified_slices(map_telemetry.get("verified_slices", []), rendered=map_out, base_root=root_p)
                if map_rc == 0:
                    _record_mcp_savings(
                        cfg,
                        cmd=f"fb_map {root_p.name}",
                        cwd=str(root_p),
                        raw_bytes=map_raw_b,
                        out_bytes=map_out_b,
                        strategy=f"repo_map_{cache_status}",
                        cached=(cache_status == "hit"),
                    )
                result = _tool_text(map_out, max_bytes=req_max_bytes)
                if map_rc != 0:
                    result["isError"] = True
            elif name in {"byom_status", "byom_stats", "byom_routes", "byom_models"}:
                from .byom.chatgpt_auth import ChatGPTAuthManager
                from .byom.config import load_byom_config
                from .byom.ide_sync import get_sync_status
                from .state_store import resolve_mitm_dir

                m_dir = Path(str(args["mitm_dir"])).expanduser() if args.get("mitm_dir") else resolve_mitm_dir()
                bcfg = load_byom_config(m_dir)
                if name == "byom_status":
                    sync_st = get_sync_status(bcfg, mitm_dir=m_dir)
                    cgpt_st = ChatGPTAuthManager(m_dir).status()
                    active_models = sum(
                        1 for p in bcfg.providers if p.enabled for m in p.models if m.enabled and not m.hidden
                    )
                    payload = {
                        "enabled": bcfg.enabled,
                        "gateway": f"http://{bcfg.host}:{bcfg.port}",
                        "providers": len(bcfg.providers),
                        "enabled_providers": sum(1 for p in bcfg.providers if p.enabled),
                        "active_models": active_models,
                        "proxy_configured": bool(bcfg.proxy_url),
                        "sync": sync_st,
                        "chatgpt_pool": {
                            "connected": cgpt_st.get("connected", False),
                            "pool_mode": cgpt_st.get("pool_mode", "priority"),
                            "account_count": cgpt_st.get("account_count", 0),
                            "available_count": cgpt_st.get("available_count", 0),
                        },
                    }
                    result = _tool_text(json.dumps(payload, indent=2, ensure_ascii=False))
                elif name == "byom_routes":
                    payload = {
                        "enabled": bcfg.enabled,
                        "routing": bcfg.routing.to_dict(),
                        "proxy_url": bcfg.to_dict(mask_secrets=True).get("proxy_url", ""),
                    }
                    result = _tool_text(json.dumps(payload, indent=2, ensure_ascii=False))
                elif name == "byom_models":
                    inc_dis = bool(args.get("include_disabled", False))
                    rows = []
                    for p in bcfg.providers:
                        if not inc_dis and not p.enabled:
                            continue
                        for m in p.models:
                            if not inc_dis and (not m.enabled or m.hidden):
                                continue
                            rows.append({
                                "ref": f"{p.id}/{m.id}",
                                "provider": p.id,
                                "dialect": p.dialect,
                                "id": m.id,
                                "alias": m.effective_alias(),
                                "enabled": m.enabled,
                                "hidden": m.hidden,
                                "reasoning": m.reasoning,
                                "thinking_efforts": list(m.thinking_efforts),
                                "default_thinking_level": m.default_thinking_level,
                                "fast": m.fast,
                                "context_window": m.context_window,
                                "max_tokens": m.max_tokens,
                                "pricing": {
                                    "input_per_m": m.input_per_m,
                                    "output_per_m": m.output_per_m,
                                    "cache_read_per_m": m.cache_read_per_m,
                                    "cache_create_per_m": m.cache_create_per_m,
                                },
                            })
                    result = _tool_text(json.dumps({"count": len(rows), "models": rows}, indent=2, ensure_ascii=False))
                else:  # byom_stats
                    limit = _opt_int(args, "limit", 200, minimum=1, maximum=2000)
                    usage_p = m_dir / "usage.jsonl"
                    byom_rows: list[dict[str, Any]] = []
                    if usage_p.is_file():
                        for line in usage_p.read_text(encoding="utf-8", errors="replace").splitlines():
                            if not line.strip():
                                continue
                            try:
                                rec = json.loads(line)
                            except Exception:
                                continue
                            if isinstance(rec, dict) and rec.get("transport") == "byom":
                                byom_rows.append(rec)
                    byom_rows = byom_rows[-limit:]
                    tot_in = sum(int(r.get("prompt_tokens") or 0) for r in byom_rows)
                    tot_cached = sum(int(r.get("cached_tokens") or 0) for r in byom_rows)
                    tot_out = sum(int(r.get("output_tokens") or r.get("candidates_tokens") or 0) for r in byom_rows)
                    est_cost = round(sum(float(r.get("estimated_cost_usd") or 0.0) for r in byom_rows), 6)
                    ref_cost = round(sum(float(r.get("reference_cost_usd") or 0.0) for r in byom_rows), 6)
                    errors = sum(1 for r in byom_rows if int(r.get("status_code") or 0) >= 400)
                    fallbacks = sum(1 for r in byom_rows if len(r.get("fallback_chain") or []) > 1)
                    tiers: dict[str, int] = {}
                    for r in byom_rows:
                        t = str(r.get("service_tier") or "").strip()
                        if t:
                            tiers[t] = tiers.get(t, 0) + 1
                    payload = {
                        "records": len(byom_rows),
                        "errors": errors,
                        "fallback_requests": fallbacks,
                        "prompt_tokens": tot_in,
                        "cached_tokens": tot_cached,
                        "cache_hit_pct": round((tot_cached / tot_in) * 100.0, 2) if tot_in > 0 else 0.0,
                        "output_tokens": tot_out,
                        "estimated_cost_usd": est_cost,
                        "reference_cost_usd": ref_cost,
                        "service_tiers": tiers,
                    }
                    result = _tool_text(json.dumps(payload, indent=2, ensure_ascii=False))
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
                if tool_name in {"fb_execute", "fb_batch", "fb_index", "fb_search", "fb_stats", "fb_fetch", "fb_read_slices", "fb_diagnose", "fb_apply_edits"}:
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
