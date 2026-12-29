"""Command-line interface for AntigravityFrostByte."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import __version__
from .cache import CommandCache
from .config import Config
from .dashboard import serve_dashboard
from .hook import main as hook_main
from .supervisor import run_supervisor
from .ledger import SavingsLedger, format_stats_report
from .plugin_installer import (
    audit_gemini_hygiene,
    default_codex_home,
    default_plugin_target_dir,
    install_codex_integration,
    install_plugin,
    validate_codex_integration,
    validate_plugin_dir,
)
from .refs import find_references
from .repo_map import build_repo_map, check_repo_map, default_map_path
from .runner import (
    condense_file,
    decode_command_b64,
    run_bypass_command,
    run_wrapped_command,
)
from .symbol_editor import edit_symbol


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="frostbyte",
        description="AntigravityFrostByte: token-saving PreToolUse condenser, cache, and savings ledger.",
    )
    parser.add_argument("--version", action="version", version=f"frostbyte {__version__}")

    sub = parser.add_subparsers(dest="subcommand")

    sub.add_parser("hook", help="Run as Antigravity PreToolUse hook (stdin/stdout JSON)")

    p_exec = sub.add_parser("exec", help="Execute a command and condense its output")
    p_exec.add_argument("--b64", help="Base64-encoded UTF-8 command line")
    p_exec.add_argument("--cmd-file", help="Path to temporary UTF-8 file containing command line (deleted after read)")
    p_exec.add_argument("--cwd", help="Working directory override")
    p_exec.add_argument("--shell", default="auto", help="Shell mode: auto, powershell, pwsh, cmd, sh")
    p_exec.add_argument("--sid", default="", help="Session/conversation ID for ledger")
    p_exec.add_argument("cmd", nargs=argparse.REMAINDER, help="Command tokens to execute")

    p_bypass = sub.add_parser("bypass", help="Execute command directly without condensation")
    p_bypass.add_argument("--b64", help="Base64-encoded UTF-8 command line")
    p_bypass.add_argument("--cmd-file", help="Path to temporary UTF-8 file containing command line (deleted after read)")
    p_bypass.add_argument("--cwd", help="Working directory override")
    p_bypass.add_argument("--shell", default="auto", help="Shell mode")
    p_bypass.add_argument("--sid", default="", help="Session/conversation ID for ledger")
    p_bypass.add_argument("cmd", nargs=argparse.REMAINDER, help="Command tokens to execute")

    p_read = sub.add_parser("read", help="Read and condense a file, or extract symbol outline/body")
    p_read.add_argument("path", help="Path to file")
    p_read.add_argument("--start", type=int, help="1-based start line")
    p_read.add_argument("--end", type=int, help="1-based end line")
    p_read_mode = p_read.add_mutually_exclusive_group()
    p_read_mode.add_argument("--outline", action="store_true", help="List AST/structural symbol outline")
    p_read_mode.add_argument("--symbol", help="Extract a single symbol by name or Class.method")
    p_read.add_argument(
        "--signatures-only",
        "--sig-only",
        action="store_true",
        dest="signatures_only",
        help="Return only symbol signatures/lines (for --symbol or --outline)",
    )
    p_read.add_argument("--max-bytes", type=int, help="Override max output bytes")
    p_read.add_argument("--sid", default="", help="Session ID for ledger")

    p_refs = sub.add_parser("refs", help="Find bounded [def]/[ref] symbol occurrences across files")
    p_refs.add_argument("symbol", help="Symbol name or Class.method")
    p_refs.add_argument("path", nargs="?", default=".", help="File or directory to scan (default: .)")
    p_refs.add_argument("--limit", type=int, default=20, help="Max matches to display (default: 20)")
    p_refs.add_argument("--max-bytes", type=int, help="Override max output bytes")
    p_refs.add_argument("--sid", default="", help="Session ID for ledger")

    p_edit = sub.add_parser("edit", help="Edit a single symbol in place with syntax validation")
    p_edit.add_argument("path", help="Path to file")
    p_edit.add_argument("--symbol", required=True, help="Symbol name or Class.method to edit")
    p_edit.add_argument("--content", help="Full replacement text for the symbol")
    p_edit.add_argument("--file", dest="content_file", help="Read full replacement text from file")
    p_edit.add_argument("--stdin", action="store_true", dest="from_stdin", help="Read replacement text from stdin")
    p_edit.add_argument("--target", help="Exact substring inside the symbol to replace")
    p_edit.add_argument("--replacement", help="Replacement string for --target")
    p_edit.add_argument("--all", action="store_true", dest="replace_all", help="Replace all occurrences of --target inside symbol")
    p_edit.add_argument("--dry-run", action="store_true", help="Validate and preview diff without writing file")
    p_edit.add_argument("--diff", action="store_true", help="Include compact unified diff in output")
    p_edit.add_argument("--sid", default="", help="Session ID for ledger")

    p_map = sub.add_parser("map", help="Build or drift-check compact incremental repository symbol map")
    p_map.add_argument("path", nargs="?", default=".", help="Workspace root directory (default: .)")
    p_map.add_argument("--check", action="store_true", help="Check for drift against saved snapshot without rewriting")
    p_map.add_argument("--refresh", action="store_true", help="Force full re-index of all files")
    p_map.add_argument("--query", help="Filter map entries or describe a task")
    p_map.add_argument("--pack", action="store_true", help="Emit one-call task context (requires --query)")
    p_map.add_argument("--limit", type=int, default=40, help="Max files shown (default: 40)")
    p_map.add_argument("--max-bytes", type=int, help="Override max output bytes")
    p_map.add_argument("--map-file", help="Custom path for map snapshot JSON")
    p_map.add_argument("--no-save", action="store_true", help="Do not write updated snapshot to disk")
    p_map.add_argument("--sid", default="", help="Session ID for ledger")

    p_stats = sub.add_parser("stats", help="Show token savings aggregated from ledger")
    p_stats.add_argument("--top", type=int, default=10, help="Number of top commands to list")
    p_stats.add_argument("--dna", action="store_true", help="Show wire prefix stability and per-DNA ROI baseline")
    p_stats.add_argument("--days", type=int, default=7, help="Lookback window in days for --dna ROI report")
    p_stats.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON summary")

    sub.add_parser("flush", help="Clear cached command outputs")

    p_install = sub.add_parser("install-plugin", help="Install frostbyte plugin for Antigravity and/or OpenAI Codex")
    p_install.add_argument("--target", help="Custom Antigravity plugin destination directory")
    p_install.add_argument("--no-mcp", action="store_true", help="Skip registering frostbyte MCP server")
    p_install.add_argument("--codex", action="store_true", help="Install Codex integration (~/.codex) only")
    p_install.add_argument("--all", action="store_true", help="Install both Antigravity and OpenAI Codex integrations")

    p_doctor = sub.add_parser("doctor", help="Check frostbyte environment and plugin status")
    p_doctor.add_argument("--doc-drift", action="store_true", help="Also run deterministic doc-drift audit on current workspace")
    p_doctor.add_argument("--root", default=".", help="Workspace root for --doc-drift (default: current directory)")

    p_debt = sub.add_parser("debt", help="Harvest shortcut: deferred-debt comments into a ledger")
    p_debt.add_argument("--root", default=".", help="Workspace root to scan (default: current directory)")
    p_debt.add_argument("--marker", default="shortcut", help="Comment marker word to harvest (default: shortcut)")
    p_debt.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON debt ledger")

    p_rt = sub.add_parser("read-tracker", help="Inspect persisted Gate #1 ReadTracker state (read-only)")
    p_rt.add_argument("--json", action="store_true", dest="as_json", help="Emit normalized JSON summary")
    p_rt.add_argument("--path", default="", help="Optional custom read_tracker_state.json path")

    p_plan_vote = sub.add_parser("plan-vote", help="Record pre-execution 3-party plan consensus vote")
    p_plan_vote.add_argument("--sid", required=True, help="Collab blackboard session key")
    p_plan_vote.add_argument("--vote", required=True, choices=["agree", "object"], help="Vote value")
    p_plan_vote.add_argument("--role", default="executor", choices=["executor", "helper", "reviewer"], help="Voter role (helper/reviewer require the supervisor env marker)")
    p_plan_vote.add_argument("--reason", default="", help="Objection or approval note")
    p_plan_vote.add_argument("--plan-hash", default="", help="Optional plan hash to bind vote")
    p_plan_vote.add_argument("--stance", default="", help="DebateTurn stance (propose|revise|accept|counter|reject|need_context|verify|abstain)")
    p_plan_vote.add_argument("--evidence", action="append", default=[], help="Evidence ref (repeatable)")
    p_plan_vote.add_argument("--reasoning", action="append", default=[], help="Reasoning bullet (repeatable)")
    p_plan_vote.add_argument("--response-to", action="append", default=[], help="Objection ID being responded to (repeatable)")
    p_plan_vote.add_argument("--confidence", type=float, default=None, help="Calibrated certainty 0.0-1.0 (>=0.85 required to converge while a debate is active)")
    p_plan_vote.add_argument("--contract-confirmed", dest="contract_confirmed", action="append", default=[], help="Pinned contract name being signed off (repeatable; accept must confirm ALL contract items)")
    p_plan_vote.add_argument("--verify", dest="verify", action="append", default=[], help="Verification command proving the plan (repeatable; required for a plan of record)")
    p_plan_vote.add_argument("--json", dest="json_payload", default="", help="Raw DebateTurn JSON payload")

    p_pdl = sub.add_parser("plan-debate-log", help="Print the full debate log + execution brief for a session (pull channel)")
    p_pdl.add_argument("--sid", required=True, help="Collab blackboard session key")
    p_pdl.add_argument("--json", dest="json_out", action="store_true", help="Machine-readable output")

    p_adv = sub.add_parser("advisory", help="Pull stored advisory notes (e.g. the mid-task helper check) on demand")
    p_adv.add_argument("--sid", required=True, help="Collab blackboard session key")
    p_adv.add_argument("--purpose", default="mid_task_check", help="Filter by purpose (default: mid_task_check; empty = all)")
    p_adv.add_argument("--keep", action="store_true", help="Do not mark the notes as consumed")
    p_adv.add_argument("--json", dest="json_out", action="store_true", help="Machine-readable output")

    p_bench = sub.add_parser("bench", help="Dry-run prompt/token budget benchmark per task (no LLM calls)")
    p_bench.add_argument("--tasks", required=True, help="JSON file: {\"tasks\":[{\"id\":\"t1\",\"goal\":\"...\"}]} or a list")
    p_bench.add_argument("--repo", default="", help="Workspace root used for the repo map (default: cwd)")
    p_bench.add_argument("--out", default="reports/bench_report.json", help="Where to write the JSON report")
    p_bench.add_argument("--limit", type=int, default=0, help="Max tasks (0 = all)")

    p_verify = sub.add_parser("verify", help="Run an external verification command and record the REAL result on the board")
    p_verify.add_argument("--sid", required=True, help="Collab blackboard session key")
    p_verify.add_argument("--cmd", required=True, help="Command to run (external verifier)")
    p_verify.add_argument("--timeout", default="", help="Unused placeholder; the runner applies its own caps")
    p_verify.add_argument("--json", dest="json_out", action="store_true", help="Machine-readable output")

    p_accept = sub.add_parser("accept", help="Definition-of-done verifier: approved plan + REAL passing tests, then mark accepted")
    p_accept.add_argument("--sid", required=True, help="Collab blackboard session key")
    p_accept.add_argument("--manifest", default="", help="Optional acceptance manifest JSON (tests.cmd, changes[])")
    p_accept.add_argument("--tests-cmd", default="", help="Test command to actually run (overrides manifest)")
    p_accept.add_argument("--json", dest="json_out", action="store_true", help="Machine-readable output")

    p_replay = sub.add_parser("replay", help="Deterministically replay a debate transcript offline (zero LLM calls) and optionally diff two sessions")
    p_replay.add_argument("sid", help="Session key or path to .jsonl debate transcript")
    p_replay.add_argument("--diff", dest="diff_sid", default="", help="Second session key or .jsonl path to diff against")
    p_replay.add_argument("--base-dir", dest="base_dir", default="", help="Optional collab base directory override")
    p_replay.add_argument("--workspace-cwd", dest="workspace_cwd", default="", help="Optional workspace path for quality gate grounding")
    p_replay.add_argument("--json", dest="json_out", action="store_true", help="Machine-readable JSON output")

    p_explore = sub.add_parser("explore", help="Continuous Ideation Engine: keep generating NEW quality-gated ideas until a stop file appears (does not stop on converge/fuse)")
    p_explore.add_argument("sid", help="Session key (board goal_summary is the ideation seed)")
    p_explore.add_argument("--max-rounds", dest="max_rounds", type=int, default=1000, help="Hard round cap (default 1000; real stop is the stop file)")
    p_explore.add_argument("--focus", default="", help="Optional focus hint for this exploration run")
    p_explore.add_argument("--no-critique", dest="critique", action="store_false", default=True, help="Disable the per-idea adversarial critique gate (on by default)")
    p_explore.add_argument("--no-branch", dest="branch", action="store_false", default=True, help="Disable tree branching (drill each idea into sub-ideas). On by default")
    p_explore.add_argument("--max-depth", dest="max_depth", type=int, default=2, help="How deep to drill sub-ideas per branch (default 2 levels)")
    p_explore.add_argument("--branch-top", dest="branch_top", type=int, default=2, help="Max accepted ideas per round to expand into children (default 2)")
    p_explore.add_argument("--background", dest="background", action="store_true", help="Run detached in the background (non-blocking); stop with `frostbyte stop <sid>`")
    p_explore.add_argument("--base-dir", dest="base_dir", default="", help="Optional collab base directory override")

    p_stop = sub.add_parser("stop", help="Signal a running explore/CIE loop to stop (writes <sid>.stop)")
    p_stop.add_argument("sid", help="Session key to stop")
    p_stop.add_argument("--base-dir", dest="base_dir", default="", help="Optional collab base directory override")

    p_ui = sub.add_parser("ui", help="Launch local web UI dashboard for live monitoring")
    p_ui.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_ui.add_argument("--port", type=int, default=8787, help="Bind port (default: 8787)")
    p_ui.add_argument("--mitm-port", type=int, default=8082, help="MITM proxy port to probe (default: 8082)")
    p_ui.add_argument("--no-open", action="store_true", help="Do not automatically open browser")

    p_serve = sub.add_parser("serve", help="Run MITM proxy + Web UI in a single window (kills children on close)")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=8787, help="Web UI port (default: 8787)")
    p_serve.add_argument("--mitm-port", type=int, default=8082, help="MITM proxy port (default: 8082)")
    p_serve.add_argument("--no-open", action="store_true", help="Do not automatically open browser")
    p_serve.add_argument("--launch-ide", action="store_true", help="Launch Antigravity IDE with proxy env")
    p_serve.add_argument(
        "--kill-ide-on-exit",
        action="store_true",
        help="Also terminate launched Antigravity IDE when supervisor exits",
    )
    p_checks = sub.add_parser("checks", help="Run independent commands concurrently with <=8.8 KB cap")
    p_checks.add_argument("commands", nargs="+", help="Commands to run concurrently")
    p_checks.add_argument("--cwd", default=None, help="Working directory")
    p_checks.add_argument("--concurrency", type=int, default=4, help="Max concurrent workers (1-8)")
    p_checks.add_argument("--timeout", type=int, default=60, help="Per-command timeout in seconds")
    p_checks.add_argument("--no-compact", action="store_true", help="Do not collapse passing commands")

    p_search = sub.add_parser("search", help="Run mixed text/regex/glob/fuzzy/git queries concurrently")
    p_search.add_argument("--root", default=".", help="Workspace root directory")
    p_search.add_argument("--queries-json", required=True, help="JSON array of {type, pattern, path?, limit?}")

    p_snap = sub.add_parser("snapshot", help="Emit <=1.5 KB workspace snapshot (git, tree, scripts)")
    p_snap.add_argument("--root", default=".", help="Workspace root directory")

    p_cidx = sub.add_parser("ctx-index", help="Index a file or stdin into local SQLite FTS5 archive")
    p_cidx.add_argument("path", help="File path or '-' to read from stdin")
    p_cidx.add_argument("--label", help="Custom source label")
    p_cidx.add_argument("--type", default="auto", dest="source_type", help="auto|markdown|html|json|text")

    p_csearch = sub.add_parser("ctx-search", help="Search local SQLite FTS5 archive with BM25 ranking")
    p_csearch.add_argument("queries", nargs="+", help="One or more search queries")
    p_csearch.add_argument("--source", type=int, default=None, help="Restrict search to source ID")
    p_csearch.add_argument("--limit", type=int, default=6, help="Max hits (default: 6)")
    p_csearch.add_argument("--max-bytes", type=int, default=6000, help="Max output bytes (default: 6000)")
    p_csearch.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON hits")

    p_cexec = sub.add_parser("ctx-exec", help="Run a script in Code Mode sandbox and auto-index large output")
    p_cexec.add_argument("--lang", default="python", help="python|shell|powershell|bash|javascript")
    p_cexec.add_argument("--code", default="", help="Inline script code (or omit to read stdin)")
    p_cexec.add_argument("--file", dest="script_file", help="Read script from file")
    p_cexec.add_argument("--timeout", type=int, default=30, help="Timeout in seconds (default: 30)")
    p_cexec.add_argument("--max-bytes", type=int, default=8192, help="Output cap before indexing (default: 8192)")
    p_cexec.add_argument("--intent", default="", help="Short description of what is extracted")
    p_cexec.add_argument("--cwd", help="Working directory")

    p_cbatch = sub.add_parser("ctx-batch", help="Run commands in parallel, index outputs, and BM25 search")
    p_cbatch.add_argument("--cmd", action="append", required=True, help="Shell command (repeatable)")
    p_cbatch.add_argument("--query", action="append", required=True, help="Search query (repeatable)")
    p_cbatch.add_argument("--timeout", type=int, default=30, help="Per-command timeout in seconds")
    p_cbatch.add_argument("--cwd", help="Working directory")

    p_cstats = sub.add_parser("ctx-stats", help="Show SQLite FTS5 ContextStore statistics")
    p_cstats.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON stats")

    p_cprune = sub.add_parser(
        "ctx-prune",
        aliases=["prune-db"],
        help="Prune stale SQLite FTS5 ContextStore sources and VACUUM disk space",
    )
    p_cprune.add_argument("--days", type=float, default=14.0, help="Delete sources unaccessed for N days (default: 14)")
    p_cprune.add_argument("--max-sources", type=int, default=2000, help="Keep at most N most-recent sources (default: 2000)")
    p_cprune.add_argument("--no-vacuum", action="store_true", help="Skip SQLite VACUUM after pruning")
    p_cprune.add_argument("--force-vacuum", action="store_true", help="Run SQLite VACUUM even if 0 rows were deleted")
    p_cprune.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON summary")

    p_mem = sub.add_parser("memory", help="Inspect and update structured epoch memory (ideas, decisions, hashes)")
    mem_sub = p_mem.add_subparsers(dest="memory_action", required=True)
    p_mem_list = mem_sub.add_parser("list", help="List persisted epoch memory sessions")
    p_mem_list.add_argument("--limit", type=int, default=20, help="Max sessions (default: 20)")
    p_mem_list.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON")
    p_mem_show = mem_sub.add_parser("show", help="Show structured epoch memory for a session")
    p_mem_show.add_argument("--sid", required=True, help="Session key in epoch_memory table")
    p_mem_show.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON")
    p_mem_set = mem_sub.add_parser("set-idea", help="Update idea lifecycle status (open|done|discarded)")
    p_mem_set.add_argument("--sid", required=True, help="Session key in epoch_memory table")
    p_mem_set.add_argument("--idea", required=True, help="Idea ID or unique text substring")
    p_mem_set.add_argument("--status", required=True, choices=("open", "done", "discarded"), help="New idea status")
    p_mem_set.add_argument("--reason", default="", help="Optional status reason")
    p_mem_set.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON")

    p_prompt = sub.add_parser("prompt", help="Improve a short free-form prompt using grounded evidence (Tahap 1)")
    p_prompt.add_argument("text", help="Short prompt text to improve")
    p_prompt.add_argument("--cwd", default=None, help="Repository directory override")
    p_prompt.add_argument("--sid", default="", help="Optional epoch memory session key")
    p_prompt.add_argument("--no-helper", action="store_true", help="Deterministic assembly only (no helper call)")
    p_prompt.add_argument("--width", type=int, default=100, help="Side-by-side display width (default: 100)")
    p_prompt.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON result")

    p_cfetch = sub.add_parser("ctx-fetch", help="Fetch URL, convert HTML to Markdown, and index into FTS5")
    p_cfetch.add_argument("url", help="Public HTTP(S) URL to fetch")
    p_cfetch.add_argument("--label", default="", help="Custom source label")
    p_cfetch.add_argument("--query", default="", help="Optional BM25 query to return relevant sections")
    p_cfetch.add_argument("--max-bytes", type=int, default=4000, help="Max search output bytes (default: 4000)")

    p_bench = sub.add_parser("benchmark", help="Analyze local Antigravity transcript.jsonl files")
    p_bench.add_argument("--path", help="Transcript file or root directory (default: ~/.gemini/antigravity/brain)")
    p_bench.add_argument("--limit", type=int, default=50, help="Max transcripts to scan (default: 50)")
    p_bench.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")

    sub.add_parser("mcp", help="Run FrostByte stdio JSON-RPC 2.0 MCP server")

    p_qrep = sub.add_parser("quota-report", help="Show Gemini IDE quota status from MITM capture")
    p_qrep.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON quota report")
    p_qrep.add_argument("--mitm-dir", default=None, help="Override MITM quota directory")
    p_qrep.add_argument("--stale-hours", type=float, default=6.0, help="Hours before quota snapshot is marked stale (default: 6.0)")

    p_crep = sub.add_parser("collab-report", help="Summarize health of recent collaboration sessions (read-only)")
    p_crep.add_argument("--limit", type=int, default=10, help="Maximum recent sessions to show (default: 10)")
    p_crep.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")
    p_crep.add_argument("--collab-dir", default=None, help="Override collaboration persistence directory")

    p_brep = sub.add_parser("budget-report", help="Summarize provider budget usage across debate sessions (read-only)")
    p_brep.add_argument("--session", default=None, help="Show detailed budget breakdown for a single session ID")
    p_brep.add_argument("--limit", type=int, default=10, help="Maximum recent sessions to show (default: 10)")
    p_brep.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")
    p_brep.add_argument("--collab-dir", default=None, help="Override collaboration persistence directory")

    p_taudit = sub.add_parser("token-audit", help="Audit token/char consumption across collab boards (read-only)")
    p_taudit.add_argument("--session", default=None, help="Filter audit to a single session ID")
    p_taudit.add_argument("--limit", type=int, default=10, help="Maximum recent sessions to scan (default: 10)")
    p_taudit.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")
    p_taudit.add_argument("--data-dir", default=None, help="Override FrostByte data directory (contains collab/)")
    p_taudit.add_argument("--collab-dir", default=None, help="Override collaboration persistence directory")

    p_crep2 = sub.add_parser("cost-report", help="Summarize provider usage and prompt-part breakdown across collab boards (read-only)")
    p_crep2.add_argument("--session", default=None, help="Filter report to a single session ID")
    p_crep2.add_argument("--limit", type=int, default=10, help="Maximum recent sessions to show (default: 10)")
    p_crep2.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")
    p_crep2.add_argument("--data-dir", default=None, help="Override FrostByte data directory (contains collab/)")
    p_crep2.add_argument("--collab-dir", default=None, help="Override collaboration persistence directory")

    p_saudit = sub.add_parser(
        "savings-audit",
        help="Audit condensation savings from persisted data dir (read-only)",
    )
    p_saudit.add_argument("--limit", type=int, default=10, help="Maximum sessions/commands to show (default: 10)")
    p_saudit.add_argument(
        "--category",
        choices=("condenser", "all"),
        default="all",
        help="Audit category: condenser or all (default: all)",
    )
    p_saudit.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")
    p_saudit.add_argument("--data-dir", default=None, help="Override FrostByte data directory")

    p_versions = sub.add_parser("versions", help="List recorded plan versions for a collaboration session")
    p_versions.add_argument("--sid", default="default", help="Session key (default: default)")
    p_versions.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    p_versions.add_argument("--data-dir", default=None, help="Override FrostByte data directory (contains collab/)")
    p_versions.add_argument("--collab-dir", default=None, help="Override collaboration persistence directory")

    p_rollback = sub.add_parser("rollback", help="Revert tracked files to a prior approved plan version using git")
    p_rollback.add_argument("target", help="Target plan_hash or 'last' for the most recent version")
    p_rollback.add_argument("--sid", default="default", help="Session key (default: default)")
    p_rollback.add_argument("--cwd", default=None, help="Git repository working directory override")
    p_rollback.add_argument("--goal", default="", help="Expected goal summary/text for cross-goal guard")
    p_rollback.add_argument("--force", action="store_true", help="Allow rollback even if working tree has uncommitted changes")
    p_rollback.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    p_rollback.add_argument("--data-dir", default=None, help="Override FrostByte data directory (contains collab/)")
    p_rollback.add_argument("--collab-dir", default=None, help="Override collaboration persistence directory")

    p_lrep = sub.add_parser(
        "ledger-report",
        help="Stream-summarize condensation ledger entries, savings, categories, and time range (read-only)",
    )
    p_lrep.add_argument(
        "--path",
        default=None,
        help="Override ledger JSONL path (default: config ledger_path)",
    )
    p_lrep.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Stop after scanning N non-empty lines from the start of the file (partial prefix when limit_reached=true)",
    )
    p_lrep.add_argument(
        "--top",
        type=int,
        default=10,
        help="Number of top commands to include (default: 10)",
    )
    p_lrep.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")

    p_erep = sub.add_parser(
        "epoch-report",
        help="Summarize persisted MITM epoch, compaction, savings, and frozen-prefix state (read-only)",
    )
    p_erep.add_argument(
        "--mitm-dir",
        default=None,
        help="Override MITM persistence directory (default: %LOCALAPPDATA%\\frostbyte\\mitm)",
    )
    p_erep.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Maximum conversations to display (default: 20)",
    )
    p_erep.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")

    p_grep = sub.add_parser(
        "guard-report",
        help="Summarize per-session circuit-breaker guard state (read-only)",
    )
    p_grep.add_argument(
        "--data-dir",
        default=None,
        help="Override FrostByte data directory (default: config data_dir)",
    )
    p_grep.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Maximum sessions to display (default: 20; aggregations scan all sessions)",
    )
    p_grep.add_argument(
        "--max-no-diff-turns",
        type=int,
        default=None,
        help="Override max_no_diff_turns breaker threshold (default: config guard_max_no_diff_turns)",
    )
    p_grep.add_argument(
        "--stale-seconds",
        type=int,
        default=None,
        help="Override guard session stale TTL in seconds (default: config guard_session_ttl_seconds)",
    )
    p_grep.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")

    p_hstats = sub.add_parser(
        "hook-stats",
        help="Summarize hook layer effectiveness: routes, gates, advisories, expansion, and condensation (read-only)",
    )
    p_hstats.add_argument(
        "--data-dir",
        default=None,
        help="Override FrostByte data directory (default: config data_dir)",
    )
    p_hstats.add_argument(
        "--limit",
        "--recent",
        type=int,
        default=5,
        help="Maximum recent route entries and issues to display (default: 5)",
    )
    p_hstats.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")

    p_eaudit = sub.add_parser(
        "edit-audit",
        help="Summarize per-session hook tool activity (reads, edits, read-dedup collisions, consecutive failures) (read-only)",
    )
    p_eaudit.add_argument(
        "--data-dir",
        default=None,
        help="Override FrostByte data directory (default: config data_dir)",
    )
    p_eaudit.add_argument(
        "--session",
        default=None,
        help="Inspect a single session ID (default: summarize recent sessions)",
    )
    p_eaudit.add_argument(
        "--limit",
        type=int,
        default=10,
        help="Maximum recent sessions to display (default: 10)",
    )
    p_eaudit.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")

    p_drep = sub.add_parser(
        "dedupe-report",
        help="Summarize hook read-dedup collisions and consecutive failures per session (read-only)",
    )
    p_drep.add_argument(
        "--data-dir",
        default=None,
        help="Override FrostByte data directory (default: config data_dir)",
    )
    p_drep.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Maximum sessions to display (default: 20; aggregations scan all sessions)",
    )
    p_drep.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")

    p_crep = sub.add_parser(
        "codex-report",
        help="Summarize persisted Codex chain state (read-only)",
    )
    p_crep.add_argument(
        "--mitm-dir",
        default=None,
        help="Override MITM persistence directory (default: %%LOCALAPPDATA%%\\frostbyte\\mitm)",
    )
    p_crep.add_argument(
        "--data-dir",
        default=None,
        help="Override FrostByte data directory (uses <data-dir>/mitm when --mitm-dir is omitted)",
    )
    p_crep.add_argument(
        "--conversation",
        default=None,
        help="Inspect a single Codex conversation/chain ID (default: summarize all chains)",
    )
    p_crep.add_argument(
        "--rollout",
        type=Path,
        help="Attribute model usage in a Codex rollout JSONL file to proxy telemetry by response ID",
    )
    p_crep.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Maximum chains or rollout turns to display (default: 20)",
    )
    p_crep.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")

    p_cacherep = sub.add_parser(
        "cache-report",
        help="Summarize persisted Layer-1 CommandCache entries, size, TTL status, and categories (read-only)",
    )
    p_cacherep.add_argument(
        "--data-dir",
        default=None,
        help="Override FrostByte data directory (default: config data_dir)",
    )
    p_cacherep.add_argument(
        "--top",
        type=int,
        default=10,
        help="Maximum categories/entries to include (default: 10)",
    )
    p_cacherep.add_argument(
        "--all",
        action="store_true",
        help="Include all categories and entries without --top truncation",
    )
    p_cacherep.add_argument(
        "--ttl",
        "--ttl-seconds",
        dest="ttl_seconds",
        type=int,
        default=None,
        help="Override cache TTL in seconds (default: config cache_ttl_seconds)",
    )
    p_cacherep.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")

    p_cacheaudit = sub.add_parser(
        "cache-audit",
        help="Audit persisted Layer-1 CommandCache entries, savings, TTL status, and categories (read-only)",
    )
    p_cacheaudit.add_argument(
        "--data-dir",
        default=None,
        help="Override FrostByte data directory (default: config data_dir)",
    )
    p_cacheaudit.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Maximum categories/entries to include (default: 20)",
    )
    p_cacheaudit.add_argument(
        "--category",
        default=None,
        help="Filter entries/categories by command category (e.g. git, search, filesystem, read, lookup, version, other)",
    )
    p_cacheaudit.add_argument(
        "--ttl",
        "--ttl-seconds",
        dest="ttl_seconds",
        type=int,
        default=None,
        help="Override cache TTL in seconds (default: config cache_ttl_seconds)",
    )
    p_cacheaudit.add_argument(
        "--stale-threshold",
        type=int,
        default=0,
        help="Maximum expired entries allowed before exiting with code 1 (default: 0)",
    )
    p_cacheaudit.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")

    p_snaprep = sub.add_parser(
        "snapshot-report",
        help="Summarize persisted repo-map snapshots, age, size, entries/diff, and staleness (read-only)",
    )
    p_snaprep.add_argument(
        "--data-dir",
        default=None,
        help="Override FrostByte data directory (uses <data-dir>/maps when --map-dir is omitted)",
    )
    p_snaprep.add_argument(
        "--map-dir",
        default=None,
        help="Override repo-map snapshot directory (default: config map_dir)",
    )
    p_snaprep.add_argument(
        "--id",
        dest="snapshot_id",
        default=None,
        help="Inspect a single snapshot by ID (or unique ID prefix / map_hash)",
    )
    p_snaprep.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Maximum snapshots to display (default: 20; aggregations scan all snapshots)",
    )
    p_snaprep.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")

    # BYOM Provider Gateway subcommands
    p_byom = sub.add_parser("byom", help="Manage FrostByte BYOM provider gateway (Ollama, OpenAI-compatible, Anthropic)")
    byom_sub = p_byom.add_subparsers(dest="byom_cmd", required=True)

    pb_status = byom_sub.add_parser("status", help="Show BYOM gateway & sync status")
    pb_status.add_argument("--mitm-dir", default=None, help="Override MITM data directory")
    pb_status.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON")

    pb_presets = byom_sub.add_parser("presets", help="List built-in provider presets")
    pb_presets.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON")

    pb_detect = byom_sub.add_parser("detect-local", help="Detect local Ollama and LM Studio runtimes")
    pb_detect.add_argument("--add", action="store_true", help="Add detected runtimes/models to BYOM config")
    pb_detect.add_argument("--sync", action="store_true", help="Also sync Antigravity IDE/CLI settings")
    pb_detect.add_argument("--mitm-dir", default=None, help="Override MITM data directory")
    pb_detect.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON")

    pb_add = byom_sub.add_parser("add-provider", help="Add or update a BYOM provider")
    pb_add.add_argument("--preset", default="", help="Preset ID (ollama, lmstudio, openrouter, deepseek, groq, openai, openai-responses, gemini, anthropic, ...)")
    pb_add.add_argument("--id", default="", help="Provider ID (defaults to preset)")
    pb_add.add_argument("--dialect", default="", choices=["", "openai-compatible", "anthropic-messages", "openai-responses"], help="API dialect")
    pb_add.add_argument("--base-url", default="", help="Upstream base URL")
    pb_add.add_argument("--api-key-env", default="", help="Environment variable holding the API key")
    pb_add.add_argument("--model", action="append", default=[], help="Model ID to register (repeatable)")
    pb_add.add_argument("--reasoning", action="store_true", help="Enable reasoning / thinking effort variants")
    pb_add.add_argument("--efforts", default="", help="Comma-separated thinking efforts (e.g. low,medium,high)")
    pb_add.add_argument("--default-effort", default="high", help="Default thinking effort level")
    pb_add.add_argument("--hidden", action="store_true", help="Hide registered model(s) from picker")
    pb_add.add_argument("--fast", action="store_true", help="Enable opt-in Fast switch (service_tier: priority for gpt-* models)")
    pb_add.add_argument("--sync", action="store_true", help="Also sync Antigravity IDE/CLI settings")
    pb_add.add_argument("--mitm-dir", default=None, help="Override MITM data directory")
    pb_add.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON")

    pb_probe = byom_sub.add_parser("probe", help="Run a live probe against a configured BYOM model")
    pb_probe.add_argument("--provider", required=True, help="Provider ID")
    pb_probe.add_argument("--model", required=True, help="Model ID")
    pb_probe.add_argument("--mitm-dir", default=None, help="Override MITM data directory")
    pb_probe.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON")

    pb_sync = byom_sub.add_parser("sync", help="Sync BYOM gateway settings to Antigravity IDE & CLI")
    pb_sync.add_argument("--unlock-orchestrator", action="store_true", default=None, help="Enable Orchestrator & /swarm unlock")
    pb_sync.add_argument("--vscode-extension", action="store_true", help="Also sync opt-in VS Code google.google-antigravity extension settings")
    pb_sync.add_argument("--omit-gemini-api-key", action="store_true", help="Inject GOOGLE_API_KEY instead of GEMINI_API_KEY in IDE languageServerEnv")
    pb_sync.add_argument("--mitm-dir", default=None, help="Override MITM data directory")
    pb_sync.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON")

    pb_unsync = byom_sub.add_parser("unsync", help="Remove FrostByte BYOM entries from Antigravity IDE & CLI")
    pb_unsync.add_argument("--mitm-dir", default=None, help="Override MITM data directory")
    pb_unsync.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON")

    pb_export = byom_sub.add_parser("export-config", help="Export redacted BYOM config JSON (secrets masked)")
    pb_export.add_argument("--output", "-o", default="", help="Optional output file path (stdout if omitted)")
    pb_export.add_argument("--mitm-dir", default=None, help="Override MITM data directory")

    pb_import = byom_sub.add_parser("import-config", help="Import BYOM config JSON while preserving existing secrets")
    pb_import.add_argument("file", help="Path to BYOM config JSON file")
    pb_import.add_argument("--mitm-dir", default=None, help="Override MITM data directory")
    pb_import.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON")

    pb_verify = byom_sub.add_parser("verify", help="Verify BYOM gateway health, catalog fetches, config integrity, and sync state")
    pb_verify.add_argument("--mitm-dir", default=None, help="Override MITM data directory")
    pb_verify.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON")

    pb_fix = byom_sub.add_parser("fix", help="Safely auto-repair orphan fallback refs, vault permissions, and IDE/CLI sync")
    pb_fix.add_argument("--no-sync", action="store_true", help="Skip re-syncing IDE/CLI settings")
    pb_fix.add_argument("--mitm-dir", default=None, help="Override MITM data directory")
    pb_fix.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON")

    pb_env = byom_sub.add_parser("env", help="Emit shell environment variables for plain agy CLI (GOOGLE_API_KEY without GEMINI_API_KEY)")
    pb_env.add_argument("--shell", default="", choices=["", "sh", "powershell", "fish", "json"], help="Target shell format")
    pb_env.add_argument("--mitm-dir", default=None, help="Override MITM data directory")

    pb_settings = byom_sub.add_parser("settings", help="Inspect or update BYOM gateway and pool settings")
    pb_settings.add_argument("--proxy-url", default=None, help="Set outbound proxy URL (http/https/socks5/socks5h)")
    pb_settings.add_argument("--clear-proxy", action="store_true", help="Clear configured outbound proxy URL")
    pb_settings.add_argument("--pool-mode", default=None, choices=["priority", "round_robin"], help="ChatGPT multi-account pool mode")
    pb_settings.add_argument("--unlock-orchestrator", default=None, choices=["true", "false"], help="Toggle Orchestrator unlock")
    pb_settings.add_argument("--enabled", default=None, choices=["true", "false"], help="Toggle BYOM enabled state")
    pb_settings.add_argument("--mitm-dir", default=None, help="Override MITM data directory")
    pb_settings.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON")

    pb_report = byom_sub.add_parser("report", help="Export a redacted Markdown diagnostic report for BYOM")
    pb_report.add_argument("--output", "-o", default="", help="Optional output Markdown file path (stdout if omitted)")
    pb_report.add_argument("--mitm-dir", default=None, help="Override MITM data directory")

    return parser


_SHELL_OPERATORS = frozenset({";", "&&", "||", "|", ">", ">>", "<", "2>&1", "1>&2"})


def _quote_token_for_shell(tok: str, *, shell_mode: str = "auto") -> str:
    if not tok or tok in _SHELL_OPERATORS:
        return tok
    if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in {"'", '"'}:
        return tok
    if not any(ch.isspace() or ch in {'"', "'"} for ch in tok):
        return tok
    if os.name == "nt":
        if shell_mode == "cmd":
            return subprocess.list2cmdline([tok])
        return "'" + tok.replace("'", "''") + "'"
    return shlex.quote(tok)


def _join_remainder(tokens: list[str], *, shell_mode: str = "auto") -> str:
    if tokens and tokens[0] == "--":
        tokens = tokens[1:]
    if not tokens:
        return ""
    if len(tokens) == 1:
        return tokens[0].strip()
    quoted = [_quote_token_for_shell(t, shell_mode=shell_mode) for t in tokens]
    if os.name == "nt" and shell_mode != "cmd" and quoted[0].startswith(("'", '"')):
        quoted.insert(0, "&")
    return " ".join(quoted).strip()


def _force_utf8_stdio() -> None:
    """Reconfigure stdio streams to UTF-8 so non-ASCII markers survive Windows cp1252 consoles."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if reconf:
            try:
                reconf(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def _maybe_redispatch_after_agree(
    sid: str,
    board: dict[str, Any],
    *,
    max_retries: int = 2,
) -> tuple[bool, str, str]:
    """Wake the debate when unanimous agree still fails strict quality gates.

    Returns (dispatched, gate, next_actor). Keeps min_conf=0.85 and all blockers
    intact, bounding retries per plan_hash so it never loops endlessly.
    """
    from . import collab_blackboard, debate_engine, smart_router, state_store

    gate = collab_blackboard.compute_debate_quality_gate(board)
    needs_quality = collab_blackboard.debate_needs_redispatch(board)
    needs_challenge = collab_blackboard.debate_needs_challenge(board)
    if not (needs_quality or needs_challenge):
        return (False, gate, "")
    if collab_blackboard.apply_debate_deadline_if_expired(board):
        collab_blackboard.update_blackboard(
            sid,
            {
                "debate_status": board.get("debate_status"),
                "debate_outcome_reason": board.get("debate_outcome_reason"),
                "debate_waiting_for": "",
                "plan_consensus": "rejected",
                "approved_plan_hash": "",
            },
        )
        return (False, "fused", "")
    next_actor = debate_engine.select_next_actor(board)
    if next_actor in ("", "main", "main_ide", "executor", "boss"):
        return (False, gate, next_actor)
    cur_hash = str(board.get("plan_hash") or "").strip()
    retry_map = dict(board.get("gate_hold_redispatch_counts") or {})
    retry_key = f"{cur_hash}:{next_actor}:{'challenge' if needs_challenge and not needs_quality else 'quality'}"
    used = int(retry_map.get(retry_key) or 0)
    if used >= max_retries:
        return (False, gate, next_actor)

    ws_raw = str(board.get("workspace_cwd") or "").strip()
    ws_cwd = Path(ws_raw) if ws_raw else Path.cwd()
    job = {
        "session_key": sid,
        "purpose": "plan",
        "debate_enabled": True,
        "prompt": (
            (
                f"[Executor Plan Authored | Next Actor: {next_actor}]\n"
                "The Main IDE (executor) authored the plan of record. Run ONE bounded challenger turn: "
                "attack the plan with grounded file:line objections (or accept it). Do not author a "
                "replacement plan - your proposal is advisory only."
            )
            if needs_challenge and not needs_quality
            else (
                f"[Quality Gate Hold: {gate} | Next Actor: {next_actor}]\n"
                "All roles agreed, but strict quality thresholds are not yet met. "
                "Do NOT simply bump confidence: inspect/request the missing file:line evidence "
                "to resolve open unverified_claims or ground your verification before raising confidence >= 0.85."
            )
        ),
        "max_hops": 4,
        "max_hops_cap": 6,
        "dynamic_max_hops": True,
        "max_loop_seconds": 150,
        "timeout": 90,
        "collab_dir": str(collab_blackboard.resolve_collab_dir()),
        "mitm_dir": str(state_store.resolve_mitm_dir()),
        "cwd": str(ws_cwd),
    }
    dispatched = bool(smart_router.trigger_collab_job_async(job, allow_subprocess=True))
    if dispatched:
        retry_map[retry_key] = used + 1
        collab_blackboard.update_blackboard(sid, {"gate_hold_redispatch_counts": retry_map})
    return (dispatched, gate, next_actor)


def _audit_shaping_efficiency(data_dir: Path) -> list[str]:
    """Return non-blocking warnings when shaping_config.json drifts above token-saving ceilings."""
    shaping_path = data_dir / "mitm" / "shaping_config.json"
    if not shaping_path.is_file():
        return []
    try:
        raw = json.loads(shaping_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return []
    if not isinstance(raw, dict):
        return []
    warnings: list[str] = []
    tool_desc = raw.get("tool_desc_max_chars")
    if isinstance(tool_desc, (int, float)) and int(tool_desc) > 320:
        warnings.append(
            f"tool_desc_max_chars={int(tool_desc)} (>320); lower to 240-280 to keep tool-schema prefix lean"
        )
    cp_max = raw.get("native_checkpoint_max_tokens")
    if isinstance(cp_max, (int, float)) and int(cp_max) > 180000:
        warnings.append(
            f"native_checkpoint_max_tokens={int(cp_max)} (>180000); lower to ~140000 to bound context bloat and TTL drop risk"
        )
    ext_min = raw.get("externalize_min_bytes")
    if isinstance(ext_min, (int, float)) and int(ext_min) > 24576:
        warnings.append(
            f"externalize_min_bytes={int(ext_min)} (>24576); lower to ~20480 (latest output stays preserved when externalize_preserve_latest=true)"
        )
    return warnings


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdio()
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not args.subcommand:
        parser.print_help()
        return 0

    if args.subcommand == "hook":
        return hook_main()

    cfg = Config.from_env()

    if args.subcommand == "exec":
        if getattr(args, "cmd_file", None):
            cmd_path = Path(args.cmd_file)
            try:
                cmd = cmd_path.read_text(encoding="utf-8")
            except OSError as exc:
                sys.stderr.write(f"frostbyte exec: failed to read --cmd-file: {exc}\n")
                return 2
            finally:
                try:
                    cmd_path.unlink(missing_ok=True)
                except OSError:
                    pass
        elif args.b64:
            try:
                cmd = decode_command_b64(args.b64)
            except ValueError as exc:
                sys.stderr.write(f"frostbyte exec: {exc}\n")
                return 2
        else:
            cmd = _join_remainder(args.cmd, shell_mode=args.shell)
        if not cmd:
            sys.stderr.write("frostbyte exec: no command provided\n")
            return 2
        exit_code, output = run_wrapped_command(
            cmd,
            config=cfg,
            cwd=args.cwd,
            shell_mode=args.shell,
            session_id=args.sid,
        )
        if output:
            sys.stdout.write(output)
            if not output.endswith("\n"):
                sys.stdout.write("\n")
            sys.stdout.flush()
        return exit_code

    if args.subcommand == "bypass":
        if getattr(args, "cmd_file", None):
            cmd_path = Path(args.cmd_file)
            try:
                cmd = cmd_path.read_text(encoding="utf-8")
            except OSError as exc:
                sys.stderr.write(f"frostbyte bypass: failed to read --cmd-file: {exc}\n")
                return 2
            finally:
                try:
                    cmd_path.unlink(missing_ok=True)
                except OSError:
                    pass
        elif args.b64:
            try:
                cmd = decode_command_b64(args.b64)
            except ValueError as exc:
                sys.stderr.write(f"frostbyte bypass: {exc}\n")
                return 2
        else:
            cmd = _join_remainder(args.cmd, shell_mode=args.shell)
        if not cmd:
            sys.stderr.write("frostbyte bypass: no command provided\n")
            return 2
        rc = run_bypass_command(cmd, cwd=args.cwd, shell_mode=args.shell)
        SavingsLedger(cfg.ledger_path).record(
            cmd=cmd,
            cwd=str(Path(args.cwd).resolve()) if args.cwd else str(Path.cwd()),
            raw_bytes=0,
            out_bytes=0,
            est_tokens_saved=0,
            exit_code=rc,
            cached=False,
            strategy="bypass",
            session_id=args.sid,
        )
        return rc

    if args.subcommand == "read":
        exit_code, output = condense_file(
            Path(args.path),
            config=cfg,
            start_line=args.start,
            end_line=args.end,
            outline=args.outline,
            symbol=args.symbol,
            signatures_only=args.signatures_only,
            max_bytes=args.max_bytes,
            session_id=args.sid,
        )
        sys.stdout.write(output)
        if output and not output.endswith("\n"):
            sys.stdout.write("\n")
        return exit_code

    if args.subcommand == "refs":
        eff_max = args.max_bytes if args.max_bytes and args.max_bytes > 0 else cfg.max_bytes
        target_root = Path(args.path)
        exit_code, output, raw_b, out_b, match_count = find_references(
            args.symbol,
            target_root,
            limit=args.limit,
            max_bytes=eff_max,
            index_dir=cfg.symbol_index_dir,
        )
        if exit_code == 0 and raw_b > out_b:
            SavingsLedger(cfg.ledger_path).record(
                cmd=f"frostbyte refs {args.symbol}",
                cwd=str(target_root.resolve() if target_root.is_dir() else target_root.resolve().parent),
                raw_bytes=raw_b,
                out_bytes=out_b,
                est_tokens_saved=max(0, (raw_b - out_b) // 4),
                exit_code=0,
                cached=False,
                strategy="refs_scan",
                session_id=args.sid,
            )
        sys.stdout.write(output)
        if output and not output.endswith("\n"):
            sys.stdout.write("\n")
        return exit_code

    if args.subcommand == "edit":
        content = args.content
        if args.content_file:
            cf = Path(args.content_file)
            if not cf.is_file():
                sys.stderr.write(f"frostbyte edit: --file not found: {cf}\n")
                return 1
            content = cf.read_text(encoding="utf-8", errors="replace")
        elif args.from_stdin:
            content = sys.stdin.read()
        target_file = Path(args.path)
        exit_code, output, raw_b, out_b = edit_symbol(
            target_file,
            args.symbol,
            content=content,
            target=args.target,
            replacement=args.replacement,
            replace_all=args.replace_all,
            dry_run=args.dry_run,
            show_diff=args.diff,
            index_dir=cfg.symbol_index_dir,
        )
        if exit_code == 0 and not args.dry_run:
            SavingsLedger(cfg.ledger_path).record(
                cmd=f"frostbyte edit {target_file.name} --symbol {args.symbol}",
                cwd=str(target_file.resolve().parent),
                raw_bytes=raw_b,
                out_bytes=out_b,
                est_tokens_saved=max(0, (raw_b - out_b) // 4),
                exit_code=0,
                cached=False,
                strategy="symbol_edit",
                session_id=args.sid,
            )
        stream = sys.stdout if exit_code == 0 else sys.stderr
        stream.write(output)
        if output and not output.endswith("\n"):
            stream.write("\n")
        return exit_code

    if args.subcommand == "map":
        root = Path(args.path)
        snap_path = Path(args.map_file) if args.map_file else default_map_path(cfg.map_dir, root)
        if args.check:
            exit_code, output, _ = check_repo_map(root, map_path=snap_path)
            sys.stdout.write(output)
            if output and not output.endswith("\n"):
                sys.stdout.write("\n")
            return exit_code
        eff_max = args.max_bytes if args.max_bytes and args.max_bytes > 0 else (8192 if args.pack else max(cfg.max_bytes, 3072))
        exit_code, output, raw_b, out_b, cache_status = build_repo_map(
            root,
            map_path=snap_path,
            index_dir=cfg.symbol_index_dir,
            query=args.query,
            limit=args.limit,
            max_bytes=eff_max,
            refresh=args.refresh,
            no_save=args.no_save,
            pack=args.pack,
        )
        if exit_code == 0 and raw_b > out_b:
            SavingsLedger(cfg.ledger_path).record(
                cmd=f"frostbyte map {root.resolve().name}",
                cwd=str(root.resolve()),
                raw_bytes=raw_b,
                out_bytes=out_b,
                est_tokens_saved=max(0, (raw_b - out_b) // 4),
                exit_code=0,
                cached=(cache_status == "hit"),
                strategy=f"repo_map_{cache_status}",
                session_id=args.sid,
            )
        sys.stdout.write(output)
        if output and not output.endswith("\n"):
            sys.stdout.write("\n")
        return exit_code

    if args.subcommand == "stats":
        if getattr(args, "dna", False):
            from .context_store import ContextStore
            from .dna_telemetry import summarize_wire_cache_stability

            days = max(1, int(getattr(args, "days", 7) or 7))
            from .state_store import resolve_mitm_dir

            store = ContextStore(cfg.context_db_path)
            report = {
                "wire_cache": summarize_wire_cache_stability(resolve_mitm_dir() / "usage.jsonl"),
                "dna_roi": store.dna_roi_summary(days=days),
                "regret": store.regret_summary(days=days),
            }
            if args.as_json:
                sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
            else:
                wc = report["wire_cache"]
                dr = report["dna_roi"]
                lines_out = [
                    f"=== FrostByte DNA ROI ({days}d) & Wire Cache (latest 2,000 usage rows) ===",
                    f"Wire cache: observed={wc['observed_turns']} turns across {wc['sessions']} sessions | "
                    f"prefix_drifts={wc['prefix_drifts']}/{wc['prefix_comparisons']} "
                    f"(static={wc['static_drifts']}, root={wc['root_msg_drifts']}) | "
                    f"reasoning_drifts={wc['reasoning_drifts']}/{wc['reasoning_comparisons']}",
                ]
                for prov, pstats in sorted((wc.get("by_provider") or {}).items()):
                    lines_out.append(
                        f"  [{prov}] turns={pstats['observed_turns']} "
                        f"prefix_drifts={pstats['prefix_drifts']}/{pstats['prefix_comparisons']} "
                        f"reasoning_drifts={pstats['reasoning_drifts']}/{pstats['reasoning_comparisons']} "
                        f"efforts={pstats.get('reasoning_values', {})}"
                    )
                tot = dr.get("totals") or {}
                lines_out.append(
                    f"DNA ROI totals: eligible={tot.get('eligible', 0)} applied={tot.get('applied', 0)} "
                    f"skipped={tot.get('skipped', 0)} net_saved={tot.get('net_saved_chars', 0):,}c "
                    f"recoverable={tot.get('recoverable_applied', 0)} rereads={tot.get('rereads', 0)}"
                )
                for dname, drow in sorted((dr.get("by_dna") or {}).items()):
                    lines_out.append(
                        f"  - {dname}: eligible={drow['eligible']} applied={drow['applied']} "
                        f"skipped={drow['skipped']} saved={drow['net_saved_chars']:,}c "
                        f"rec={drow['recoverable_applied']} rereads={drow['rereads']} ({drow['reread_rate_pct']}%)"
                    )
                sys.stdout.write("\n".join(lines_out) + "\n")
            return 0
        summary = SavingsLedger(cfg.ledger_path).summarize(top_n=args.top)
        if args.as_json:
            sys.stdout.write(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
        else:
            sys.stdout.write(format_stats_report(summary) + "\n")
        return 0

    if args.subcommand == "flush":
        removed = CommandCache(cfg.cache_dir, ttl_seconds=cfg.cache_ttl_seconds).flush()
        sys.stdout.write(f"frostbyte flush: removed {removed} cached entries from {cfg.cache_dir}\n")
        return 0

    if args.subcommand == "install-plugin":
        only_codex = bool(getattr(args, "codex", False)) and not bool(getattr(args, "all", False))
        do_antigravity = not only_codex
        do_codex = bool(getattr(args, "codex", False)) or bool(getattr(args, "all", False))
        if do_antigravity:
            target = Path(args.target).expanduser() if args.target else None
            dest = install_plugin(target_dir=target)
            issues = validate_plugin_dir(dest)
            if issues:
                sys.stderr.write("Plugin validation errors:\n" + "\n".join(f"- {i}" for i in issues) + "\n")
                return 1
            sys.stdout.write(f"Installed frostbyte plugin to {dest}\n")
            if target is None:
                from .plugin_installer import install_antigravity_pre_invocation_hook

                hooks_cfg = install_antigravity_pre_invocation_hook(plugin_dir=dest)
                sys.stdout.write(f"Registered frostbyte Antigravity hooks in {hooks_cfg}\n")
            if not getattr(args, "no_mcp", False):
                from .plugin_installer import install_mcp_config

                mcp_path = install_mcp_config()
                sys.stdout.write(f"Registered frostbyte MCP server in {mcp_path}\n")
        if do_codex:
            res = install_codex_integration(enable_mcp=not getattr(args, "no_mcp", False))
            c_issues = validate_codex_integration(require_mcp=not getattr(args, "no_mcp", False))
            if c_issues:
                sys.stderr.write("Codex integration errors:\n" + "\n".join(f"- {i}" for i in c_issues) + "\n")
                return 1
            sys.stdout.write(
                f"Installed frostbyte Codex integration to {res['codex_dir']} "
                f"(hooks={res['hooks_path']}, mcp+plugin={res['config_path']})\n"
            )
        return 0

    if args.subcommand == "checks":
        from .batch_tools import run_checks

        res = run_checks(
            args.commands,
            cwd=args.cwd,
            concurrency=args.concurrency,
            timeout_sec=args.timeout,
            compact=not args.no_compact,
        )
        sys.stdout.write(res["text"] + "\n")
        return 0 if res["failed"] == 0 else 1

    if args.subcommand == "search":
        from .batch_tools import batch_search

        try:
            queries = json.loads(args.queries_json)
            if not isinstance(queries, list):
                raise ValueError("queries-json must be a JSON array")
        except Exception as exc:
            sys.stderr.write(f"frostbyte search: invalid --queries-json: {exc}\n")
            return 2
        res = batch_search(queries, root=args.root)
        sys.stdout.write(res["text"] + "\n")
        return 0

    if args.subcommand == "snapshot":
        from .batch_tools import session_snapshot

        sys.stdout.write(session_snapshot(args.root) + "\n")
        return 0

    if args.subcommand == "explore":
        from . import exploration
        from . import collab_blackboard as _cb
        from . import debate_providers as _dp
        import re as _re

        bdir = args.base_dir or None
        sid = args.sid

        if getattr(args, "background", False):
            # Re-invoke this command detached (without --background) so the loop runs autonomously
            # in the background; the user stops it via `frostbyte stop <sid>` (stop file).
            import subprocess
            child = [sys.executable, "-m", "frostbyte.cli", "explore", sid,
                     "--max-rounds", str(args.max_rounds)]
            if args.focus:
                child += ["--focus", args.focus]
            if bdir:
                child += ["--base-dir", str(bdir)]
            if not getattr(args, "critique", True):
                child += ["--no-critique"]
            if not getattr(args, "branch", True):
                child += ["--no-branch"]
            child += ["--max-depth", str(getattr(args, "max_depth", 2))]
            child += ["--branch-top", str(getattr(args, "branch_top", 2))]
            log_dir = _cb.resolve_collab_dir(bdir)
            log_path = log_dir / f"explore-{sid}.log"
            flags = 0
            if os.name == "nt":
                flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            with open(log_path, "ab") as lf:
                proc = subprocess.Popen(child, stdout=lf, stderr=lf, stdin=subprocess.DEVNULL,
                                        creationflags=flags, close_fds=True)
            _cb.update_blackboard(sid, {"exploration_status": "running", "exploration_pid": proc.pid}, base_dir=bdir)
            sys.stdout.write(json.dumps({"started": True, "pid": proc.pid, "log": str(log_path),
                                         "stop_with": f"frostbyte stop {sid}"}, ensure_ascii=False) + "\n")
            return 0

        board = _cb.load_blackboard(sid, base_dir=bdir)
        goal = str(board.get("goal_summary") or board.get("primary_goal") or "")
        try:
            exp_model = str(_dp.debate_flash_model() or "gemini-3-flash")
        except Exception:
            exp_model = "gemini-3-flash"

        def _call_native(prompt: str) -> str:
            # Idea generation runs on the native debate backend
            # (gemini-3-flash; bridge/API only when explicitly opted in
            # via debate_providers). Empty string on failure.
            try:
                from . import smart_router as _srf
                from .state_store import resolve_mitm_dir as _rmdf

                res = _srf.call_helper_llm_json(
                    prompt,
                    mitm_dir=_rmdf(),
                    timeout_sec=_dp.debate_flash_timeout_sec(),
                    helper_model=_dp.debate_flash_model(),
                    max_tokens=_dp.debate_flash_max_tokens(),
                    thinking_level=_dp.debate_flash_thinking_level(),
                )
                if isinstance(res, dict):
                    return json.dumps(res, ensure_ascii=False)
            except Exception:
                pass
            return ""

        def _call_helper(prompt: str) -> str:
            # Local Helper (flash-lite via MITM) fallback for idea GENERATION
            # when the native call returns nothing. Returns JSON text shaped
            # like the native reply.
            try:
                from . import smart_router as _srh
                from .state_store import resolve_mitm_dir as _rmdh
                res = _srh.call_helper_llm_json(prompt, mitm_dir=_rmdh(), max_tokens=1024)
                if isinstance(res, dict) and isinstance(res.get("proposals"), list):
                    return json.dumps(res, ensure_ascii=False)
            except Exception:
                pass
            return ""

        def _critique(_goal: str, cands: list) -> list:
            # Adversarial per-idea gate run by the LOCAL Helper (cheap, offline-ish) first; falls
            # back to the native debate model if Helper is unavailable; fail-open (keep all) if both fail.
            listing = "\n".join(f"- {c.get('title')}: {c.get('why')}" for c in cands)
            cprompt = (
                "You are a strict Senior Engineer reviewing candidate improvements for a Python "
                "multi-agent debate system. KEEP only ideas that are concrete, grounded in real code, "
                "and genuinely useful; DROP vague, duplicate, cosmetic, or taste-based ones. "
                'Reply ONLY JSON: {"keep":["<exact title>", ...]}.\n\n' + listing
            )
            from .cost_governor import CostGovernor

            _cg = CostGovernor(sid, collab_dir=bdir)
            keep = None
            try:
                from . import smart_router as _sr
                from .state_store import resolve_mitm_dir as _rmd
                mitm = _rmd()
                _d_help = _cg.check_and_reserve("exploration", estimated_prompt_chars=len(cprompt), model="helper")
                if _d_help.allowed:
                    res = None
                    try:
                        res = _sr.call_helper_llm_json(cprompt, mitm_dir=mitm, max_tokens=512)
                    finally:
                        _cg.commit(
                            _d_help.reservation_id,
                            phase="exploration",
                            prompt_chars=len(cprompt),
                            response_chars=len(json.dumps(res, ensure_ascii=False)) if isinstance(res, dict) else 0,
                            model="helper",
                            ok=isinstance(res, dict),
                        )
                    if isinstance(res, dict) and isinstance(res.get("keep"), list):
                        keep = set(str(x).strip().lower() for x in res["keep"])
            except Exception:
                keep = None
            if keep is None:  # Helper unavailable -> ask the native model
                _d_nat = _cg.check_and_reserve("exploration", estimated_prompt_chars=len(cprompt), model=exp_model)
                if _d_nat.allowed:
                    txt = ""
                    try:
                        txt = _call_native(cprompt)
                    finally:
                        _cg.commit(
                            _d_nat.reservation_id,
                            phase="exploration",
                            prompt_chars=len(cprompt),
                            response_chars=len(txt),
                            model=exp_model,
                            ok=bool(txt.strip()),
                        )
                    m = _re.search(r"\{.*\}", txt or "", _re.DOTALL)
                    if m:
                        try:
                            keep = set(str(x).strip().lower() for x in (json.loads(m.group(0)).get("keep") or []))
                        except Exception:
                            keep = None
            if keep is None:
                return cands  # fail-open: never silently drop everything
            kept = [c for c in cands if str(c.get("title") or "").strip().lower() in keep]
            return kept or cands

        def _orchestrate(_goal: str, collected: list) -> str:
            # Helper (gemini-3.5-flash-lite) is the orchestrator: given the goal + ideas collected
            # so far, it picks the NEXT focus / under-explored angle for this round. Empty -> static.
            have = ", ".join(sorted({str(c.get("title") or "")[:40] for c in collected})[:20]) or "(none yet)"
            op = (
                f"Goal: {(_goal or 'improve this system')[:400]}\nIdeas already collected: {have[:800]}\n"
                "In ONE short sentence, name the next under-explored angle to ideate on for token "
                "efficiency / reliability / test coverage of the FrostByte debate pipeline. "
                "Avoid the collected ones. Reply ONLY JSON: {\"focus\":\"...\"}"
            )
            try:
                from . import smart_router as _sr
                from .state_store import resolve_mitm_dir as _rmd
                res = _sr.call_helper_llm_json(op, mitm_dir=_rmd(), max_tokens=128)
                if isinstance(res, dict):
                    return str(res.get("focus") or "").strip()[:200]
            except Exception:
                pass
            return ""

        try:
            summary = exploration.run_exploration_loop(
                sid, collab_dir=bdir, goal=goal, call_model=_call_native,
                max_rounds=args.max_rounds, focus=args.focus or "",
                critique=(_critique if getattr(args, "critique", True) else None),
                orchestrate=_orchestrate,
                call_helper=_call_helper,
                branch=getattr(args, "branch", True),
                max_depth=getattr(args, "max_depth", 2),
                branch_top=getattr(args, "branch_top", 2),
                idea_cap=(3 if collab_blackboard.quality_mode() else None),
            )
            sys.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
            return 0
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"explore: {exc}\n")
            return 2

    if args.subcommand == "stop":
        from . import exploration

        bdir = args.base_dir or None
        p = exploration.stop_file_path(args.sid, bdir)
        p.write_text("stop\n", encoding="utf-8")
        sys.stdout.write(f"wrote stop signal: {p}\n")
        return 0

    if args.subcommand == "replay":
        from . import debate_replay

        bdir = args.base_dir or None
        try:
            sig_a = debate_replay.replay_session(
                args.sid,
                base_dir=bdir,
                workspace_cwd=args.workspace_cwd or "",
            )
            if args.diff_sid:
                sig_b = debate_replay.replay_session(
                    args.diff_sid,
                    base_dir=bdir,
                    workspace_cwd=args.workspace_cwd or "",
                )
                diff = debate_replay.diff_arc_signatures(sig_a, sig_b)
                if getattr(args, "json_out", False):
                    sys.stdout.write(
                        json.dumps(
                            {"left": sig_a, "right": sig_b, "diff": diff},
                            sort_keys=True,
                            ensure_ascii=False,
                            indent=2,
                        )
                        + "\n"
                    )
                else:
                    sys.stdout.write(debate_replay.format_arc_diff_text(diff) + "\n")
                return 0
            if getattr(args, "json_out", False):
                sys.stdout.write(debate_replay.format_arc_signature_json(sig_a) + "\n")
            else:
                sys.stdout.write(debate_replay.format_arc_signature_text(sig_a) + "\n")
            return 0
        except (FileNotFoundError, ValueError) as exc:
            sys.stderr.write(f"replay: {exc}\n")
            return 2

    if args.subcommand == "advisory":
        from . import collab_blackboard

        notes = collab_blackboard.pull_advisory_notes(
            args.sid,
            purpose=str(getattr(args, "purpose", "") or ""),
            consume=not bool(getattr(args, "keep", False)),
        )
        if getattr(args, "json_out", False):
            sys.stdout.write(json.dumps({"session_key": args.sid, "notes": notes}, ensure_ascii=False) + "\n")
            return 0
        if not notes:
            sys.stdout.write("(no live advisory notes)\n")
            return 0
        for n in notes:
            sys.stdout.write(
                f"[{n.get('purpose') or '?'} | source={n.get('source') or '?'} | model={n.get('model') or 'auto'}]\n"
                f"{n.get('text') or ''}\n\n"
            )
        return 0

    if args.subcommand == "accept":
        from . import collab_blackboard, debate_engine

        board = collab_blackboard.load_blackboard(args.sid)
        ws = str(board.get("workspace_cwd") or "").strip() or str(Path.cwd())
        checks: list[dict[str, object]] = []

        def _check(name: str, ok: bool, detail: str = "") -> None:
            checks.append({"name": name, "ok": bool(ok), "detail": detail[:300]})

        if collab_blackboard.has_plan(board) and collab_blackboard.architecture_mode() == "collaboration":
            approved = collab_blackboard.compute_plan_consensus(board) == "approved"
            _check("plan_approved", approved, str(board.get("plan_consensus") or ""))
        else:
            _check("plan_approved", True, "no_plan_or_verifier_architecture")
        fresh = collab_blackboard.active_open_objections(board)
        _check("no_fresh_objections", not fresh, ",".join(str(o.get("id")) for o in fresh))
        manifest: dict = {}
        if args.manifest:
            try:
                manifest = json.loads(Path(args.manifest).expanduser().read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError) as exc:
                _check("manifest_readable", False, str(exc))
        if manifest:
            missing = [k for k in ("tests", "changes", "unfinished") if k not in manifest]
            _check("manifest_keys", not missing, ",".join(missing))
        cite_parts: list[str] = []
        ep = board.get("executor_plan")
        if isinstance(ep, dict):
            if ep.get("note"):
                cite_parts.append(str(ep.get("note")))
            for r in (ep.get("reasoning") or []):
                cite_parts.append(str(r))
        for k in ("reviewer_summary", "helper_summary", "signoff_note"):
            if board.get(k):
                cite_parts.append(str(board.get(k)))
        if isinstance(manifest.get("changes"), list):
            for item in manifest["changes"]:
                cite_parts.append(json.dumps(item, ensure_ascii=False) if not isinstance(item, str) else item)
        evidence_text = str(board.get("debate_repo_map") or "")
        repo_path = Path(ws) if Path(ws).is_dir() else None
        cite_report = debate_engine.verify_citations("\n".join(cite_parts), evidence=evidence_text, repo=repo_path)
        _check(
            "citations_clean",
            bool(cite_report["ok"]),
            f"valid={len(cite_report['valid'])}" if cite_report["ok"] else ",".join(cite_report["invalid"][:5]),
        )
        tests_cmd = str(args.tests_cmd or ((manifest.get("tests") or {}).get("cmd") if isinstance(manifest.get("tests"), dict) else "") or "")
        _check("tests_cmd_present", bool(tests_cmd.strip()), tests_cmd[:120])
        tests_ok = False
        if tests_cmd.strip():
            from .runner import destructive_command_reason
            refusal = destructive_command_reason(tests_cmd)
            _check("tests_cmd_safe", not refusal, refusal)
            if refusal:
                exit_code, output = 126, refusal
            else:
                # fresh=True: a cached exit 0 is not proof tests ran now.
                exit_code, output = run_wrapped_command(
                    tests_cmd, config=cfg, cwd=ws, session_id=args.sid, fresh=True)
            tests_ok = int(exit_code) == 0
            _check("tests_pass", tests_ok, f"exit={exit_code} tail={str(output or '')[-160:]}")
        accepted = all(c["ok"] for c in checks)
        warnings: list[str] = []
        if repo_path is not None:
            from .prompt_improve import check_memory_md_warning

            mem_warn = check_memory_md_warning(repo_path)
            if mem_warn:
                warnings.append(mem_warn)
        report = {
            "sid": args.sid,
            "accepted": accepted,
            "checks": checks,
            "warnings": warnings,
            "tests_cmd": tests_cmd,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        patch: dict = {"accept_report": report}
        if accepted:
            patch["accepted_at"] = report["ts"]
        else:
            # A failed accept revokes any earlier PASS: stale accepted_at
            # must not keep blessing the session.
            patch["accepted_at"] = ""
        collab_blackboard.update_blackboard(args.sid, patch)
        if getattr(args, "json_out", False):
            sys.stdout.write(json.dumps(report, ensure_ascii=False) + "\n")
        else:
            sys.stdout.write(f"accept: {'PASS' if accepted else 'FAIL'}\n")
            for c in checks:
                sys.stdout.write(f"  [{'ok' if c['ok'] else 'FAIL'}] {c['name']} {c['detail']}\n")
            for w in warnings:
                sys.stdout.write(f"  [warn] memory_md_stale {w}\n")
        return 0 if accepted else 1

    if args.subcommand == "verify":
        from . import collab_blackboard

        board = collab_blackboard.load_blackboard(args.sid)
        ws = str(board.get("workspace_cwd") or "").strip() or str(Path.cwd())
        exit_code, output = run_wrapped_command(
            args.cmd,
            config=cfg,
            cwd=ws,
            session_id=args.sid,
        )
        rec = {
            "cmd": str(args.cmd),
            "cwd": ws,
            "exit_code": int(exit_code),
            "ok": int(exit_code) == 0,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "tail": str(output or "")[-2000:],
        }
        collab_blackboard.update_blackboard(args.sid, {"external_verification": rec})
        if getattr(args, "json_out", False):
            sys.stdout.write(json.dumps(rec, ensure_ascii=False) + "\n")
        else:
            sys.stdout.write(
                f"external verification: {'PASS' if rec['ok'] else 'FAIL'} (exit={rec['exit_code']})\n"
                f"cmd: {rec['cmd']}\n"
            )
            if rec["tail"]:
                sys.stdout.write(rec["tail"][-1200:] + ("\n" if not rec["tail"].endswith("\n") else ""))
        return 0 if rec["ok"] else 1

    if args.subcommand == "bench":
        from . import collab_blackboard, debate_engine, hook

        tasks_path = Path(args.tasks).expanduser()
        raw_tasks = json.loads(tasks_path.read_text(encoding="utf-8-sig"))
        tasks = raw_tasks.get("tasks") if isinstance(raw_tasks, dict) else raw_tasks
        if not isinstance(tasks, list):
            sys.stderr.write("bench: tasks file must be a list or {\"tasks\": [...]}\n")
            return 2
        repo = Path(args.repo).expanduser() if args.repo else Path.cwd()
        rows = []
        for idx, t in enumerate(tasks):
            if not isinstance(t, dict):
                continue
            if args.limit and idx >= int(args.limit):
                break
            goal = str(t.get("goal") or "").strip()
            if not goal:
                continue
            board = {
                "goal_summary": goal,
                "workspace_cwd": str(repo),
                "debate_repo_map": debate_engine.build_repo_map(
                    repo, goal_keywords=debate_engine._goal_keywords(goal)
                ),
                "plan_hash": "bench-plan",
                "plan_author": "main",
                "executor_plan": {
                    "note": goal[:400],
                    "reasoning": ["bench fixture"],
                    "verification": {"commands": ["python -m pytest -q"]},
                    "plan_hash": "bench-plan",
                },
                "debate_verification": {"commands": ["python -m pytest -q"]},
                "debate_status": "converged",
            }
            with tempfile.TemporaryDirectory() as td:
                cdir = Path(td)
                sid = f"bench{idx}"
                (cdir / f"{sid}.json").write_text(json.dumps({**board, "session_key": sid}), encoding="utf-8")
                gate1 = hook._plan_gate_instruction(sid, cdir=cdir)
                gate2 = hook._plan_gate_instruction(sid, cdir=cdir)
            rows.append(
                {
                    "id": str(t.get("id") or f"t{idx}"),
                    "repo_map_chars": len(board["debate_repo_map"]),
                    "blind_prompt_chars": len(debate_engine._build_blind_prompt(board)),
                    "challenger_full_prompt_chars": len(debate_engine._build_full_debate_prompt(board, "challenger")),
                    "brief_chars": len(collab_blackboard.format_execution_brief(board)),
                    "gate_first_chars": len(gate1),
                    "gate_repeat_chars": len(gate2),
                }
            )
        report = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "quality_mode": collab_blackboard.quality_mode(),
            "tasks": rows,
            "totals": {
                k: (round(sum(r[k] for r in rows) / len(rows), 1) if rows else 0)
                for k in (
                    "repo_map_chars",
                    "blind_prompt_chars",
                    "challenger_full_prompt_chars",
                    "brief_chars",
                    "gate_first_chars",
                    "gate_repeat_chars",
                )
            },
        }
        out = Path(args.out).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        sys.stdout.write(json.dumps({"out": str(out), "tasks": len(rows), "totals": report["totals"]}, ensure_ascii=False) + "\n")
        return 0

    if args.subcommand == "plan-debate-log":
        from . import collab_blackboard

        b = collab_blackboard.load_blackboard(args.sid)
        if getattr(args, "json_out", False):
            sys.stdout.write(
                json.dumps(
                    {
                        "session_key": b.get("session_key"),
                        "plan_hash": b.get("plan_hash"),
                        "debate_status": b.get("debate_status"),
                        "plan_consensus": b.get("plan_consensus"),
                        "brief": collab_blackboard.format_execution_brief(b),
                        "log": b.get("plan_debate_log") or [],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n"
            )
        else:
            sys.stdout.write(collab_blackboard.format_execution_brief(b) + "\n\n")
            # Pull/audit channel: never compact - a human reading this must see
            # every reasoning line, change and risk, even for old turns.
            sys.stdout.write(
                collab_blackboard.format_plan_debate_log(b, max_entries=50, compact=False) + "\n"
            )
        return 0

    if args.subcommand == "plan-vote":
        from . import collab_blackboard, smart_router, state_store

        raw_payload = str(getattr(args, "json_payload", "") or "").strip()
        if raw_payload:
            b = collab_blackboard.record_debate_turn(args.sid, raw_payload)
            sys.stdout.write(
                json.dumps(
                    {
                        "session_key": b.get("session_key"),
                        "plan_consensus": b.get("plan_consensus"),
                        "debate_status": b.get("debate_status"),
                        "debate_last_error": b.get("debate_last_error"),
                        "plan_open_objections": b.get("plan_open_objections") or [],
                        "helper_plan_vote": b.get("helper_plan_vote"),
                        "reviewer_plan_vote": b.get("reviewer_plan_vote"),
                        "executor_plan_vote": b.get("executor_plan_vote"),
                        "plan_negotiation_round": int(b.get("plan_negotiation_round") or 0),
                        "plan_hash": b.get("plan_hash"),
                        "plan_debate_log": list(b.get("plan_debate_log") or [])[-5:],
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            return 0

        kw: dict[str, Any] = {}
        if args.role in ("helper", "reviewer") and (os.environ.get("FROSTBYTE_INTERNAL_VOTE") or "").strip() != "1":
            sys.stderr.write(
                "plan-vote: only the executor may vote via CLI. Helper/Reviewer votes are cast by the "
                "debate engine from their own turns - forging them breaks the 3-party gate.\n"
            )
            return 2
        if args.role == "helper":
            kw["helper_vote"] = args.vote
        elif args.role == "reviewer":
            kw["reviewer_vote"] = args.vote
        else:
            kw["executor_vote"] = args.vote
        if args.plan_hash:
            kw["plan_hash"] = args.plan_hash
        if args.reason:
            kw["objection_note"] = args.reason
            kw["debate_note"] = args.reason
        stance = str(getattr(args, "stance", "") or "").strip().lower()
        if stance:
            kw["stance"] = stance
        reasoning = [str(x).strip() for x in (getattr(args, "reasoning", None) or []) if str(x).strip()]
        if args.reason and args.reason not in reasoning:
            reasoning.append(args.reason)
        if reasoning:
            kw["reasoning"] = reasoning
        ev_refs = [str(x).strip() for x in (getattr(args, "evidence", None) or []) if str(x).strip()]
        if ev_refs:
            kw["evidence"] = [{"kind": "file", "ref": ref, "claim": "", "verified": False} for ref in ev_refs]
        response_to = [str(x).strip() for x in (getattr(args, "response_to", None) or []) if str(x).strip()]
        if response_to:
            kw["response_to"] = response_to
            kw["responses"] = [
                {
                    "objection_id": oid,
                    "disposition": "resolved" if args.vote == "agree" else "disputed",
                    "rationale": args.reason or ("accepted" if args.vote == "agree" else "objected"),
                }
                for oid in response_to
            ]
        kw["actor_role"] = args.role
        if getattr(args, "confidence", None) is not None:
            kw["confidence"] = args.confidence
        cc_list = [str(x).strip() for x in (getattr(args, "contract_confirmed", None) or []) if str(x).strip()]
        if cc_list:
            kw["contract_confirmed"] = cc_list
        verify_list = [str(x).strip() for x in (getattr(args, "verify", None) or []) if str(x).strip()]
        if verify_list:
            kw["verify_commands"] = verify_list
        b = collab_blackboard.record_plan_vote(args.sid, **kw)
        renegotiated = False
        reneg_session_key = ""
        quality_gate = collab_blackboard.compute_debate_quality_gate(b)
        convergence = collab_blackboard.compute_debate_convergence(dict(b))
        next_actor = ""
        redispatch_error = ""
        if args.vote == "agree" and args.role == "executor" and not os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                renegotiated, quality_gate, next_actor = _maybe_redispatch_after_agree(args.sid, b)
                if renegotiated:
                    reneg_session_key = args.sid
            except Exception as exc:
                redispatch_error = f"{type(exc).__name__}: {exc}"[:240]
        if args.vote == "object" and args.role == "executor" and not os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                from . import debate_engine

                ws_raw = str(b.get("workspace_cwd") or "").strip()
                ws_cwd = Path(ws_raw) if ws_raw else Path.cwd()
                reneg_session_key = args.sid
                obj_txt = str(args.reason or "Executor objected; revise plan for feasibility.")[:350]
                next_round = int(b.get("plan_negotiation_round") or 1) + 1
                debate_ctx = collab_blackboard.format_plan_debate_log(b)
                debate_sec = f"\n\nRecent 3-Party Debate Log:\n{debate_ctx}" if debate_ctx else ""
                use_debate = debate_engine.debate_enabled() or (
                    str(b.get("debate_status") or "").strip().lower() not in ("", "idle")
                )
                reneg_job = {
                    "session_key": args.sid,
                    "purpose": "plan",
                    "debate_enabled": use_debate,
                    "prompt": (
                        f"[Executor Pre-Execution Objection | Round {next_round}]\n"
                        f"Executor objected:\n{obj_txt}\n"
                        f"{debate_sec}\n\n"
                        "Respond to this objection directly: resolve it with grounded file:line evidence, or dispute it. "
                        "The executor owns the plan of record - do not rewrite it."
                    ),
                    "max_hops": 4,
                    "max_hops_cap": 8,
                    "dynamic_max_hops": True,
                    "max_loop_seconds": 150,
                    "timeout": 90,
                    "negotiation_round": next_round,
                    "collab_dir": str(collab_blackboard.resolve_collab_dir()),
                    "mitm_dir": str(state_store.resolve_mitm_dir()),
                    "cwd": str(ws_cwd),
                }
                renegotiated = bool(smart_router.trigger_collab_job_async(reneg_job, allow_subprocess=True))
            except Exception:
                renegotiated = False
        sys.stdout.write(
            json.dumps(
                {
                    "session_key": b.get("session_key"),
                    "plan_consensus": b.get("plan_consensus"),
                    "helper_plan_vote": b.get("helper_plan_vote"),
                    "reviewer_plan_vote": b.get("reviewer_plan_vote"),
                    "executor_plan_vote": b.get("executor_plan_vote"),
                    "plan_negotiation_round": int(b.get("plan_negotiation_round") or 0),
                    "plan_hash": b.get("plan_hash"),
                    "plan_open_objections": b.get("plan_open_objections") or [],
                    "debate_status": b.get("debate_status"),
                    "debate_last_error": b.get("debate_last_error"),
                    "plan_debate_log": list(b.get("plan_debate_log") or [])[-5:],
                    "renegotiated": renegotiated,
                    "reneg_session_key": reneg_session_key,
                    "quality_gate": quality_gate,
                    "convergence": convergence,
                    "next_actor": next_actor,
                    "redispatch_error": redispatch_error,
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        return 0

    if args.subcommand == "debt":
        from .ponytail_tools import format_shortcut_debt_report, scan_shortcut_debt

        report = scan_shortcut_debt(args.root, marker=args.marker)
        if args.as_json:
            sys.stdout.write(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        else:
            sys.stdout.write(format_shortcut_debt_report(report) + "\n")
        return 0

    if args.subcommand == "read-tracker":
        from .edit_guards import load_read_tracker_state_summary

        rt_path = Path(args.path).expanduser() if args.path else (cfg.data_dir / "read_tracker_state.json")
        summary = load_read_tracker_state_summary(rt_path)
        if args.as_json:
            sys.stdout.write(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
        else:
            files_map = summary.get("files") or {}
            sys.stdout.write(f"ReadTracker ({summary.get('count', 0)} file(s)) [{rt_path}]\n")
            for key, info in files_map.items():
                rngs = ", ".join(f"L{r[0]}-{r[1]}" for r in (info.get("raw_ranges") or [])) or "none"
                extra = []
                if info.get("nav_only"):
                    extra.append("nav_only")
                if info.get("partial_cutoff") is not None:
                    extra.append(f"partial>{info['partial_cutoff']}")
                suffix = f" ({', '.join(extra)})" if extra else ""
                sys.stdout.write(f"  {key}: {rngs}{suffix}\n")
        return 0

    if args.subcommand == "doctor":
        target = default_plugin_target_dir()
        installed = target.is_dir()
        issues = validate_plugin_dir(target, check_sync=True) if installed else ["Plugin not yet installed"]
        codex_dir = default_codex_home()
        codex_installed = (codex_dir / "plugins" / "frostbyte").is_dir()
        codex_issues = validate_codex_integration(codex_dir) if codex_installed else ["Codex integration not yet installed"]
        ctx_db_bytes = cfg.context_db_path.stat().st_size if cfg.context_db_path.is_file() else 0
        report = {
            "version": __version__,
            "python": sys.version.split()[0],
            "frostbyte_on_path": bool(shutil.which("frostbyte")),
            "data_dir": str(cfg.data_dir),
            "ledger_exists": cfg.ledger_path.is_file(),
            "context_db_bytes": ctx_db_bytes,
            "plugin_target": str(target),
            "plugin_installed": installed,
            "plugin_issues": issues,
            "codex_home": str(codex_dir),
            "codex_installed": codex_installed,
            "codex_issues": codex_issues,
            "hygiene": audit_gemini_hygiene(),
        }
        if ctx_db_bytes >= 50 * 1024 * 1024:
            report["context_db_warning"] = (
                f"context.db is {ctx_db_bytes / (1024 * 1024):.1f} MB; run 'frostbyte ctx-prune' to reclaim space"
            )
        eff_warnings = _audit_shaping_efficiency(cfg.data_dir)
        if eff_warnings:
            report["efficiency_warnings"] = eff_warnings
        if getattr(args, "doc_drift", False):
            from .dev_tools import detect_doc_drift

            report["doc_drift"] = detect_doc_drift(root=str(getattr(args, "root", ".") or "."))
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
        return 0

    if args.subcommand == "ui":
        return serve_dashboard(
            cfg,
            host=args.host,
            port=args.port,
            mitm_port=args.mitm_port,
            open_browser=not args.no_open,
        )

    if args.subcommand == "serve":
        return run_supervisor(
            cfg,
            host=args.host,
            ui_port=args.port,
            mitm_port=args.mitm_port,
            open_browser=not args.no_open,
            launch_ide=args.launch_ide,
            kill_ide_on_exit=args.kill_ide_on_exit,
        )

    if args.subcommand in ("ctx-prune", "prune-db"):
        from .context_store import ContextStore

        store = ContextStore(cfg.context_db_path)
        res = store.prune_db(
            older_than_days=args.days,
            max_sources=args.max_sources,
            vacuum=not args.no_vacuum,
            force_vacuum=args.force_vacuum,
        )
        if args.as_json:
            sys.stdout.write(json.dumps(res, indent=2) + "\n")
        else:
            mb_before = res["db_bytes_before"] / (1024 * 1024)
            mb_after = res["db_bytes_after"] / (1024 * 1024)
            mb_saved = res["bytes_reclaimed"] / (1024 * 1024)
            sys.stdout.write(
                f"frostbyte ctx-prune: deleted {res['sources_deleted']} sources "
                f"({res['sources_remaining']} remaining), {res['slot_cache_deleted']} slot_cache, "
                f"{res['epoch_memory_deleted']} epoch_memory; "
                f"db {mb_before:.1f} MB -> {mb_after:.1f} MB (reclaimed {mb_saved:.1f} MB, vacuumed={res['vacuumed']})\n"
            )
        return 0

    if args.subcommand == "ctx-index":
        from .context_store import ContextStore

        store = ContextStore(cfg.context_db_path)
        try:
            if args.path == "-":
                text = sys.stdin.read()
                idx = store.index_text(args.label or "stdin", text, source_type=args.source_type)
            else:
                p = Path(args.path)
                if not p.is_file():
                    sys.stderr.write(f"frostbyte ctx-index: file not found: {p}\n")
                    return 1
                idx = store.index_file(p, label=args.label, source_type=args.source_type)
        except (ValueError, OSError) as exc:
            sys.stderr.write(f"frostbyte ctx-index: {exc}\n")
            return 1
        sys.stdout.write(
            f"Indexed source #{idx.source_id} ({idx.label}): {idx.chunks} chunks, "
            f"{idx.raw_bytes:,} B, type={idx.source_type}, reused={idx.reused}\n"
        )
        return 0

    if args.subcommand == "ctx-search":
        from .context_store import ContextStore

        store = ContextStore(cfg.context_db_path)
        hits = store.search(
            args.queries,
            source_id=args.source,
            limit=args.limit,
            max_bytes=args.max_bytes,
        )
        if args.as_json:
            sys.stdout.write(
                json.dumps(
                    [
                        {
                            "source_id": h.source_id,
                            "label": h.label,
                            "title": h.title,
                            "snippet": h.snippet,
                            "body": h.body,
                            "score": h.score,
                        }
                        for h in hits
                    ],
                    indent=2,
                    ensure_ascii=False,
                )
                + "\n"
            )
        elif not hits:
            sys.stdout.write("No matches found.\n")
        else:
            for h in hits:
                sys.stdout.write(f"### [source #{h.source_id}] {h.label} — {h.title}\n{h.body}\n\n")
        return 0

    if args.subcommand == "ctx-exec":
        from .context_store import ContextStore
        from .sandbox import execute_code

        code = args.code
        if args.script_file:
            code = Path(args.script_file).read_text(encoding="utf-8", errors="replace")
        elif not code:
            code = sys.stdin.read()
        store = ContextStore(cfg.context_db_path)
        res = execute_code(
            args.lang,
            code,
            timeout_ms=args.timeout * 1000,
            cwd=Path(args.cwd) if args.cwd else None,
            max_output_bytes=args.max_bytes,
            store=store,
            intent=args.intent,
        )
        if res.raw_bytes > res.returned_bytes:
            SavingsLedger(cfg.ledger_path).record(
                cmd=f"frostbyte ctx-exec --lang {args.lang}",
                cwd=str(Path(args.cwd).resolve() if args.cwd else Path.cwd()),
                raw_bytes=res.raw_bytes,
                out_bytes=res.returned_bytes,
                est_tokens_saved=max(0, (res.raw_bytes - res.returned_bytes) // 4),
                exit_code=res.exit_code,
                cached=False,
                strategy="ctx_sandbox",
            )
        sys.stdout.write(res.output + ("\n" if res.output and not res.output.endswith("\n") else ""))
        return res.exit_code

    if args.subcommand == "ctx-batch":
        from .context_store import ContextStore
        from .sandbox import execute_batch

        store = ContextStore(cfg.context_db_path)
        out = execute_batch(
            args.cmd,
            args.query,
            timeout_ms=args.timeout * 1000,
            cwd=Path(args.cwd) if args.cwd else None,
            store=store,
        )
        if out["raw_bytes"] > out["returned_bytes"]:
            SavingsLedger(cfg.ledger_path).record(
                cmd=f"frostbyte ctx-batch ({len(args.cmd)} cmds)",
                cwd=str(Path(args.cwd).resolve() if args.cwd else Path.cwd()),
                raw_bytes=out["raw_bytes"],
                out_bytes=out["returned_bytes"],
                est_tokens_saved=max(0, (out["raw_bytes"] - out["returned_bytes"]) // 4),
                exit_code=0,
                cached=False,
                strategy="ctx_batch",
            )
        sys.stdout.write(out["rendered"] + "\n")
        return 0

    if args.subcommand == "prompt":
        from .prompt_improve import format_side_by_side, improve_prompt

        res = improve_prompt(
            args.text,
            cwd=args.cwd,
            context_db_path=cfg.context_db_path,
            sid=args.sid,
            use_helper=not args.no_helper,
        )
        if args.as_json:
            sys.stdout.write(json.dumps({"ok": True, **res.to_dict()}, indent=2, ensure_ascii=False) + "\n")
            return 0
        sys.stdout.write(format_side_by_side(res, width=args.width) + "\n")
        return 0

    if args.subcommand == "memory":
        from .context_store import ContextStore

        store = ContextStore(cfg.context_db_path)
        if args.memory_action == "list":
            rows = store.list_epoch_memories(limit=args.limit)
            if args.as_json:
                sys.stdout.write(json.dumps({"ok": True, "sessions": rows}, indent=2, ensure_ascii=False) + "\n")
                return 0
            if not rows:
                sys.stdout.write("No persisted epoch memory records.\n")
                return 0
            for r in rows:
                c = r["counts"]
                sys.stdout.write(
                    f"{r['session_key']}  rev={r['revision']} digest={r['digest']} "
                    f"ideas(open={c['ideas_open']},done={c['ideas_done']},discarded={c['ideas_discarded']}) "
                    f"decisions={c['decisions']} hashes={c['hashes']}\n"
                )
            return 0
        if args.memory_action == "show":
            rec = store.load_epoch_memory(args.sid)
            if rec is None:
                sys.stderr.write(f"frostbyte memory show: session not found: {args.sid}\n")
                return 1
            if args.as_json:
                sys.stdout.write(json.dumps({"ok": True, **rec}, indent=2, ensure_ascii=False) + "\n")
                return 0
            from .epoch_memory import render_epoch_memory_block

            sys.stdout.write(
                render_epoch_memory_block(rec["memory"], revision=rec["revision"], digest=rec["digest"]) + "\n"
            )
            return 0
        if args.memory_action == "set-idea":
            updated = store.update_epoch_idea_status(
                args.sid,
                args.idea,
                args.status,
                reason=args.reason,
            )
            if updated is None:
                sys.stderr.write(f"frostbyte memory set-idea: session or idea not found ({args.sid} / {args.idea})\n")
                return 1
            if args.as_json:
                sys.stdout.write(json.dumps({"ok": True, **updated}, indent=2, ensure_ascii=False) + "\n")
                return 0
            sys.stdout.write(
                f"Updated idea '{args.idea}' -> {args.status} (session={args.sid} rev={updated['revision']} digest={updated['digest']})\n"
            )
            return 0

    if args.subcommand == "ctx-fetch":
        from .context_store import ContextStore, fetch_and_index

        store = ContextStore(cfg.context_db_path)
        try:
            res = fetch_and_index(
                args.url,
                store,
                label=args.label,
                query=args.query,
                max_search_bytes=args.max_bytes,
            )
        except (ValueError, OSError) as exc:
            sys.stderr.write(f"frostbyte ctx-fetch: {exc}\n")
            return 1
        sys.stdout.write(
            f"Fetched & indexed source #{res['source_id']} ({res['label']}): "
            f"{res['raw_bytes']:,} B raw -> {res['markdown_bytes']:,} B md, {res['chunks']} chunks\n"
        )
        for h in res["hits"]:
            sys.stdout.write(f"\n### {h['title']}\n{h['snippet']}\n")
        return 0

    if args.subcommand == "ctx-stats":
        from .context_store import ContextStore

        stats = ContextStore(cfg.context_db_path).stats()
        if args.as_json:
            sys.stdout.write(json.dumps(stats, indent=2) + "\n")
        else:
            sys.stdout.write(
                f"ContextStore: {stats['sources']} sources · {stats['chunks']} chunks · "
                f"{stats['raw_bytes_indexed']:,} B indexed · {stats['searches']} searches · "
                f"~{stats['est_tokens_avoided']:,} tokens avoided\n"
            )
        return 0

    if args.subcommand == "benchmark":
        from .benchmark import find_transcripts, format_benchmark_report, run_benchmark

        root = Path(args.path).expanduser() if args.path else None
        paths = find_transcripts(root=root, limit=args.limit)
        report = run_benchmark(paths)
        if args.as_json:
            sys.stdout.write(json.dumps(report, indent=2) + "\n")
        else:
            sys.stdout.write(format_benchmark_report(report) + "\n")
        return 0

    if args.subcommand == "mcp":
        from .mcp_server import serve_stdio

        return serve_stdio(cfg)

    if args.subcommand == "quota-report":
        from .quota_tracker import build_quota_report, format_quota_report

        env_mitm = (os.environ.get("FROSTBYTE_MITM_DIR") or "").strip()
        if args.mitm_dir:
            mdir = Path(args.mitm_dir).expanduser()
        elif env_mitm:
            mdir = Path(env_mitm).expanduser()
        else:
            mdir = cfg.data_dir / "mitm"
        stale_sec = max(1.0, float(args.stale_hours) * 3600.0)
        report = build_quota_report(
            mdir,
            stale_after_seconds=stale_sec,
        )
        if args.as_json:
            sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        else:
            sys.stdout.write(format_quota_report(report) + "\n")
        return 0

    if args.subcommand == "collab-report":
        from .collab_report import build_collab_report, format_collab_report

        if int(args.limit) <= 0:
            sys.stderr.write("error: --limit must be >= 1\n")
            return 2
        cdir: Path | None = Path(args.collab_dir).expanduser() if args.collab_dir else None
        report = build_collab_report(base_dir=cdir, limit=int(args.limit))
        if args.as_json:
            sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        else:
            sys.stdout.write(format_collab_report(report) + "\n")
        return 0

    if args.subcommand == "budget-report":
        from .budget_report import build_budget_report, format_budget_report, validate_session_arg

        if int(args.limit) <= 0:
            sys.stderr.write("error: --limit must be >= 1\n")
            return 2
        validated_session: str | None = None
        if args.session is not None:
            validated_session = validate_session_arg(args.session)
            if validated_session is None:
                sys.stderr.write("error: --session must be a safe non-empty session ID\n")
                return 2
        cdir_b: Path | None = Path(args.collab_dir).expanduser() if args.collab_dir else None
        report = build_budget_report(
            base_dir=cdir_b,
            limit=int(args.limit),
            session=validated_session,
        )
        if args.as_json:
            sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        else:
            sys.stdout.write(format_budget_report(report) + "\n")
        return int(report.get("exit_code", 0))

    if args.subcommand == "token-audit":
        from .token_audit import build_token_audit_report, format_token_audit_report, validate_session_arg

        if int(args.limit) <= 0:
            sys.stderr.write("error: --limit must be >= 1\n")
            return 2
        validated_session_t: str | None = None
        if args.session is not None:
            validated_session_t = validate_session_arg(args.session)
            if validated_session_t is None:
                sys.stderr.write("error: --session must be a safe non-empty session ID\n")
                return 2
        ddir_t: Path | None = Path(args.data_dir).expanduser() if args.data_dir else None
        cdir_t: Path | None = Path(args.collab_dir).expanduser() if args.collab_dir else None
        report = build_token_audit_report(
            collab_dir=cdir_t,
            data_dir=ddir_t if (ddir_t is not None or cdir_t is None) else None,
            limit=int(args.limit),
            session=validated_session_t,
        )
        if args.as_json:
            sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        else:
            sys.stdout.write(format_token_audit_report(report) + "\n")
        return int(report.get("exit_code", 0))

    if args.subcommand == "cost-report":
        from .cost_report import build_cost_report, format_cost_report, validate_session_arg

        if int(args.limit) <= 0:
            sys.stderr.write("error: --limit must be >= 1\n")
            return 2
        validated_session_c: str | None = None
        if args.session is not None:
            validated_session_c = validate_session_arg(args.session)
            if validated_session_c is None:
                sys.stderr.write("error: --session must be a safe non-empty session ID\n")
                return 2
        ddir_c: Path | None = Path(args.data_dir).expanduser() if args.data_dir else None
        cdir_c: Path | None = Path(args.collab_dir).expanduser() if args.collab_dir else None
        report = build_cost_report(
            collab_dir=cdir_c,
            data_dir=ddir_c if (ddir_c is not None or cdir_c is None) else None,
            limit=int(args.limit),
            session=validated_session_c,
        )
        if args.as_json:
            sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        else:
            sys.stdout.write(format_cost_report(report) + "\n")
        return int(report.get("exit_code", 0))

    if args.subcommand == "savings-audit":
        from .savings_audit import build_savings_audit, format_savings_audit

        if int(args.limit) <= 0:
            sys.stderr.write("error: --limit must be >= 1\n")
            return 2
        ddir_sa: Path | None = Path(args.data_dir).expanduser() if args.data_dir else None
        report = build_savings_audit(
            data_dir=ddir_sa,
            limit=int(args.limit),
            category=str(args.category),
        )
        if args.as_json:
            sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        else:
            sys.stdout.write(format_savings_audit(report) + "\n")
        return int(report.get("exit_code", 0))

    if args.subcommand == "ledger-report":
        from .ledger_report import build_ledger_report, format_ledger_report

        if args.limit is not None and int(args.limit) <= 0:
            sys.stderr.write("error: --limit must be >= 1\n")
            return 2
        if int(args.top) <= 0:
            sys.stderr.write("error: --top must be >= 1\n")
            return 2
        lpath = Path(args.path).expanduser() if args.path else cfg.ledger_path
        report = build_ledger_report(
            lpath,
            limit=int(args.limit) if args.limit is not None else None,
            top_n=int(args.top),
        )
        if args.as_json:
            sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        else:
            sys.stdout.write(format_ledger_report(report) + "\n")
        return 0

    if args.subcommand == "epoch-report":
        from .epoch_report import build_epoch_report, format_epoch_report

        if int(args.limit) <= 0:
            sys.stderr.write("error: --limit must be >= 1\n")
            return 2
        mdir_override: Path | None = Path(args.mitm_dir).expanduser() if args.mitm_dir else None
        report = build_epoch_report(mdir_override, limit=int(args.limit))
        if args.as_json:
            sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        else:
            sys.stdout.write(format_epoch_report(report) + "\n")
        return 0

    if args.subcommand == "guard-report":
        from .guard_report import build_guard_report, format_guard_report

        if int(args.limit) <= 0:
            sys.stderr.write("error: --limit must be >= 1\n")
            return 2
        if args.max_no_diff_turns is not None and int(args.max_no_diff_turns) < 0:
            sys.stderr.write("error: --max-no-diff-turns must be >= 0\n")
            return 2
        if args.stale_seconds is not None and int(args.stale_seconds) < 0:
            sys.stderr.write("error: --stale-seconds must be >= 0\n")
            return 2
        ddir_override: Path | None = Path(args.data_dir).expanduser() if args.data_dir else None
        report = build_guard_report(
            data_dir=ddir_override,
            cfg=cfg,
            limit=int(args.limit),
            max_no_diff_turns=args.max_no_diff_turns,
            stale_seconds=args.stale_seconds,
        )
        if args.as_json:
            sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        else:
            sys.stdout.write(format_guard_report(report) + "\n")
        return int(report.get("exit_code", 0))

    if args.subcommand == "hook-stats":
        from .hook_stats_report import build_hook_stats_report, format_hook_stats_report

        if int(args.limit) <= 0:
            sys.stderr.write("error: --limit must be >= 1\n")
            return 2
        ddir_override: Path | None = Path(args.data_dir).expanduser() if args.data_dir else None
        report = build_hook_stats_report(
            data_dir=ddir_override,
            cfg=cfg,
            limit=int(args.limit),
        )
        if args.as_json:
            sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        else:
            sys.stdout.write(format_hook_stats_report(report) + "\n")
        return int(report.get("exit_code", 0))

    if args.subcommand == "edit-audit":
        from .edit_audit_report import (
            build_edit_audit_report,
            format_edit_audit_report,
            validate_session_query,
        )

        if int(args.limit) <= 0:
            sys.stderr.write("error: --limit must be >= 1\n")
            return 2
        validated_session: str | None = None
        if args.session is not None:
            validated_session = validate_session_query(args.session)
            if validated_session is None:
                sys.stderr.write("error: --session must be a safe non-empty session ID\n")
                return 2
        ddir_override: Path | None = Path(args.data_dir).expanduser() if args.data_dir else None
        report = build_edit_audit_report(
            data_dir=ddir_override,
            cfg=cfg,
            session=validated_session,
            limit=int(args.limit),
        )
        if args.as_json:
            sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        else:
            sys.stdout.write(format_edit_audit_report(report) + "\n")
        return int(report.get("exit_code", 0))

    if args.subcommand == "dedupe-report":
        from .dedupe_report import build_dedupe_report, format_dedupe_report

        if int(args.limit) <= 0:
            sys.stderr.write("error: --limit must be >= 1\n")
            return 2
        ddir_override: Path | None = Path(args.data_dir).expanduser() if args.data_dir else None
        report = build_dedupe_report(
            data_dir=ddir_override,
            cfg=cfg,
            limit=int(args.limit),
        )
        if args.as_json:
            sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        else:
            sys.stdout.write(format_dedupe_report(report) + "\n")
        return int(report.get("exit_code", 0))

    if args.subcommand == "codex-report":
        from .codex_report import (
            build_codex_report,
            build_codex_rollout_report,
            format_codex_report,
            resolve_mitm_dir_readonly,
        )

        if int(args.limit) <= 0:
            sys.stderr.write("error: --limit must be >= 1\n")
            return 2
        if args.conversation is not None and not str(args.conversation).strip():
            sys.stderr.write("error: --conversation must be non-empty\n")
            return 2
        mdir_override: Path | None = Path(args.mitm_dir).expanduser() if args.mitm_dir else None
        ddir_override: Path | None = Path(args.data_dir).expanduser() if args.data_dir else None
        if args.rollout is not None:
            if args.conversation is not None:
                sys.stderr.write("error: --rollout and --conversation are mutually exclusive\n")
                return 2
            usage_path = resolve_mitm_dir_readonly(mdir_override, data_dir=ddir_override) / "usage.jsonl"
            report = build_codex_rollout_report(
                args.rollout.expanduser(), usage_path, limit=int(args.limit)
            )
        else:
            report = build_codex_report(
                mdir_override,
                data_dir=ddir_override,
                conversation=args.conversation,
                limit=int(args.limit),
            )
        if args.as_json:
            sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        else:
            sys.stdout.write(format_codex_report(report) + "\n")
        return int(report.get("exit_code", 0))

    if args.subcommand == "cache-report":
        from .cache_report import build_cache_report, format_cache_report

        if int(args.top) <= 0:
            sys.stderr.write("error: --top must be >= 1\n")
            return 2
        if args.ttl_seconds is not None and int(args.ttl_seconds) < 0:
            sys.stderr.write("error: --ttl must be >= 0\n")
            return 2
        ddir_override: Path | None = Path(args.data_dir).expanduser() if args.data_dir else None
        report = build_cache_report(
            data_dir=ddir_override,
            cfg=cfg,
            top=int(args.top),
            show_all=bool(args.all),
            ttl_seconds=int(args.ttl_seconds) if args.ttl_seconds is not None else None,
        )
        if args.as_json:
            sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        else:
            sys.stdout.write(format_cache_report(report) + "\n")
        return int(report.get("exit_code", 0))

    if args.subcommand == "cache-audit":
        from .cache_audit import build_cache_audit, format_cache_audit

        if int(args.limit) <= 0:
            sys.stderr.write("error: --limit must be >= 1\n")
            return 2
        if args.ttl_seconds is not None and int(args.ttl_seconds) < 0:
            sys.stderr.write("error: --ttl must be >= 0\n")
            return 2
        if int(args.stale_threshold) < 0:
            sys.stderr.write("error: --stale-threshold must be >= 0\n")
            return 2
        if args.category is not None and not str(args.category).strip():
            sys.stderr.write("error: --category must be non-empty\n")
            return 2
        ddir_override = Path(args.data_dir).expanduser() if args.data_dir else None
        report = build_cache_audit(
            data_dir=ddir_override,
            cfg=cfg,
            limit=int(args.limit),
            category=args.category,
            ttl_seconds=int(args.ttl_seconds) if args.ttl_seconds is not None else None,
            stale_threshold=int(args.stale_threshold),
        )
        if args.as_json:
            sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        else:
            sys.stdout.write(format_cache_audit(report) + "\n")
        return int(report.get("exit_code", 0))

    if args.subcommand == "snapshot-report":
        from .snapshot_report import build_snapshot_report, format_snapshot_report

        if int(args.limit) <= 0:
            sys.stderr.write("error: --limit must be >= 1\n")
            return 2
        if args.snapshot_id is not None and not str(args.snapshot_id).strip():
            sys.stderr.write("error: --id must be non-empty\n")
            return 2
        mdir_override: Path | None = Path(args.map_dir).expanduser() if args.map_dir else None
        ddir_override: Path | None = Path(args.data_dir).expanduser() if args.data_dir else None
        report = build_snapshot_report(
            mdir_override,
            data_dir=ddir_override,
            cfg=cfg,
            snapshot_id=args.snapshot_id,
            limit=int(args.limit),
        )
        if args.as_json:
            sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        else:
            sys.stdout.write(format_snapshot_report(report) + "\n")
        return int(report.get("exit_code", 0))

    if args.subcommand == "byom":
        from .byom.config import (
            PROVIDER_PRESETS,
            BYOMModelConfig,
            BYOMProviderConfig,
            load_byom_config,
            save_byom_config,
        )
        from .byom.gateway import detect_local_runtimes, probe_model
        from .byom.ide_sync import apply_sync, get_sync_status, remove_sync
        from .dashboard import _is_port_open
        from .state_store import resolve_mitm_dir

        m_dir = Path(getattr(args, "mitm_dir", None)).expanduser() if getattr(args, "mitm_dir", None) else resolve_mitm_dir()
        bcmd = args.byom_cmd
        as_json = bool(getattr(args, "as_json", False))

        if bcmd == "presets":
            if as_json:
                sys.stdout.write(json.dumps({"ok": True, "presets": PROVIDER_PRESETS}, indent=2) + "\n")
            else:
                for pid, pinfo in PROVIDER_PRESETS.items():
                    sys.stdout.write(f"{pid:12s}  {pinfo['dialect']:18s}  {pinfo['base_url']}\n")
            return 0

        cfg_b = load_byom_config(m_dir)
        if bcmd == "status":
            running = _is_port_open(cfg_b.host, cfg_b.port, timeout=0.2)
            st = get_sync_status(cfg_b, mitm_dir=m_dir)
            out = {
                "ok": True,
                "gateway_running": running,
                "gateway_url": f"http://{cfg_b.host}:{cfg_b.port}",
                "config": cfg_b.to_dict(mask_secrets=True),
                "sync": st,
            }
            if as_json:
                sys.stdout.write(json.dumps(out, indent=2) + "\n")
            else:
                sys.stdout.write(
                    f"[BYOM Gateway] {'Running' if running else 'Stopped'} at {out['gateway_url']} "
                    f"(enabled={cfg_b.enabled}, providers={len(cfg_b.providers)}, unlock_orchestrator={cfg_b.unlock_orchestrator})\n"
                )
                sys.stdout.write(
                    f"[Sync] IDE in_sync={st['ide']['in_sync']} | CLI synced_models={st['cli']['synced_models']}\n"
                )
            return 0

        if bcmd == "detect-local":
            runtimes = detect_local_runtimes()
            if args.add and runtimes:
                for rt in runtimes:
                    models = [BYOMModelConfig(id=m, name=m, alias=m) for m in (rt.get("models") or [])]
                    prov = BYOMProviderConfig(
                        id=rt["id"], name=rt["name"], dialect=rt["dialect"], base_url=rt["base_url"], models=models
                    )
                    cfg_b.providers = [p for p in cfg_b.providers if p.id != prov.id] + [prov]
                save_byom_config(cfg_b, m_dir)
                if args.sync:
                    apply_sync(cfg_b, mitm_dir=m_dir)
            if as_json:
                sys.stdout.write(json.dumps({"ok": True, "runtimes": runtimes}, indent=2) + "\n")
            else:
                if not runtimes:
                    sys.stdout.write("No local Ollama or LM Studio detected.\n")
                for rt in runtimes:
                    sys.stdout.write(f"{rt['name']} ({rt['base_url']}): {', '.join(rt.get('models') or []) or '(no models)'}\n")
            return 0

        if bcmd == "add-provider":
            preset = PROVIDER_PRESETS.get((args.preset or "").strip().lower(), {})
            pid = (args.id or preset.get("id") or "").strip()
            dialect = (args.dialect or preset.get("dialect") or "openai-compatible").strip()
            base_url = (args.base_url or preset.get("base_url") or "").strip()
            if not pid or not base_url:
                sys.stderr.write("error: --preset or both --id and --base-url are required\n")
                return 2
            efforts_list = [e.strip().lower() for e in str(getattr(args, "efforts", "") or "").split(",") if e.strip()]
            default_eff = str(getattr(args, "default_effort", "high") or "high").strip().lower()
            models = [
                BYOMModelConfig(
                    id=m.strip(),
                    name=m.strip(),
                    alias=m.strip(),
                    reasoning=bool(args.reasoning or efforts_list),
                    thinking_efforts=efforts_list,
                    default_thinking_level=default_eff,
                    hidden=bool(getattr(args, "hidden", False)),
                    fast=bool(getattr(args, "fast", False)),
                )
                for m in (args.model or [])
                if m.strip()
            ]
            prov = BYOMProviderConfig(
                id=pid,
                name=preset.get("name") or pid,
                dialect=dialect,
                base_url=base_url,
                api_key_env=(args.api_key_env or "").strip(),
                models=models,
            )
            cfg_b.providers = [p for p in cfg_b.providers if p.id != pid] + [prov]
            save_byom_config(cfg_b, m_dir)
            sync_res = apply_sync(cfg_b, mitm_dir=m_dir) if args.sync else None
            if as_json:
                sys.stdout.write(json.dumps({"ok": True, "config": cfg_b.to_dict(mask_secrets=True), "sync": sync_res}, indent=2) + "\n")
            else:
                sys.stdout.write(f"Saved BYOM provider '{pid}' ({len(models)} model(s)) at {base_url}\n")
            return 0

        if bcmd == "probe":
            prov = next((p for p in cfg_b.providers if p.id == args.provider), None)
            if prov is None:
                sys.stderr.write(f"error: provider '{args.provider}' not found\n")
                return 1
            mod = next((m for m in prov.models if m.id == args.model), None) or BYOMModelConfig(id=args.model)
            res = probe_model(prov, mod)
            if as_json:
                sys.stdout.write(json.dumps({"ok": bool(res.get("ok")), "probe": res}, indent=2) + "\n")
            else:
                sys.stdout.write(f"Probe {prov.id}/{mod.id}: {'OK' if res.get('ok') else 'FAIL'} ({res.get('elapsed_ms')}ms)\n")
            return 0 if res.get("ok") else 1

        if bcmd == "sync":
            if args.unlock_orchestrator:
                cfg_b.unlock_orchestrator = True
                save_byom_config(cfg_b, m_dir)
            res = apply_sync(
                cfg_b,
                mitm_dir=m_dir,
                sync_vscode_extension=bool(getattr(args, "vscode_extension", False)),
                omit_gemini_api_key=bool(getattr(args, "omit_gemini_api_key", False)),
            )
            if as_json:
                sys.stdout.write(json.dumps(res, indent=2) + "\n")
            else:
                sys.stdout.write(f"Synced BYOM settings ({len(res['changed_files'])} file(s)). Restart Antigravity to apply.\n")
            return 0

        if bcmd == "unsync":
            res = remove_sync(cfg_b, mitm_dir=m_dir)
            if as_json:
                sys.stdout.write(json.dumps(res, indent=2) + "\n")
            else:
                sys.stdout.write(f"Removed FrostByte BYOM entries from {len(res['changed_files'])} file(s).\n")
            return 0

        if bcmd == "export-config":
            text = json.dumps(cfg_b.to_dict(mask_secrets=True), indent=2, ensure_ascii=False) + "\n"
            if args.output:
                Path(args.output).expanduser().write_text(text, encoding="utf-8")
                sys.stdout.write(f"Exported redacted BYOM config to {args.output}\n")
            else:
                sys.stdout.write(text)
            return 0

        if bcmd == "import-config":
            from .byom.config import BYOMConfig, MASKED_SECRET

            src = Path(args.file).expanduser()
            raw_in = json.loads(src.read_text(encoding="utf-8-sig"))
            if not isinstance(raw_in, dict):
                sys.stderr.write("error: imported BYOM config must be a JSON object\n")
                return 2
            imported = BYOMConfig.from_dict(raw_in)
            existing_by_id = {p.id: p for p in cfg_b.providers}
            for p in imported.providers:
                prev = existing_by_id.get(p.id)
                if prev is not None:
                    if p.api_key == MASKED_SECRET or (not p.api_key and prev.api_key):
                        p.api_key = prev.api_key
                    if p.custom_headers:
                        for hk, hv in list(p.custom_headers.items()):
                            if hv == MASKED_SECRET and hk in prev.custom_headers:
                                p.custom_headers[hk] = prev.custom_headers[hk]
            if MASKED_SECRET in (imported.proxy_url or "") and cfg_b.proxy_url:
                imported.proxy_url = cfg_b.proxy_url
            save_byom_config(imported, m_dir)
            if as_json:
                sys.stdout.write(json.dumps({"ok": True, "providers": len(imported.providers)}, indent=2) + "\n")
            else:
                sys.stdout.write(f"Imported BYOM config ({len(imported.providers)} provider(s)).\n")
            return 0

        if bcmd == "verify":
            import urllib.request
            from .byom.chatgpt_auth import ChatGPTAuthManager

            gw_url = f"http://{cfg_b.host}:{cfg_b.port}"
            valid_refs = {f"{p.id}/{m.id}" for p in cfg_b.providers for m in p.models}
            orphan_fallbacks = [r for r in cfg_b.routing.fallback_order if r not in valid_refs]
            sync_st = get_sync_status(cfg_b, mitm_dir=m_dir)
            health_ok = False
            health_doc: dict[str, Any] = {}
            catalog_fetches: list[dict[str, Any]] = []
            try:
                with urllib.request.urlopen(f"{gw_url}/healthz", timeout=2.0) as resp:
                    health_doc = json.loads(resp.read(65536).decode("utf-8", errors="replace"))
                    health_ok = bool(health_doc.get("ok"))
            except Exception:
                health_ok = False
            if health_ok:
                try:
                    with urllib.request.urlopen(f"{gw_url}/api/v1/catalog/fetches", timeout=2.0) as resp:
                        cf_doc = json.loads(resp.read(131072).decode("utf-8", errors="replace"))
                        if isinstance(cf_doc, dict) and isinstance(cf_doc.get("fetches"), list):
                            catalog_fetches = cf_doc["fetches"]
                except Exception:
                    pass
            cgpt_st = ChatGPTAuthManager(m_dir).status()
            issues: list[str] = []
            if not health_ok:
                issues.append(f"BYOM gateway not reachable at {gw_url}/healthz")
            if orphan_fallbacks:
                issues.append(f"Orphan fallback_order entries: {', '.join(orphan_fallbacks)}")
            if health_ok and not catalog_fetches:
                issues.append("No catalog fetch recorded yet (language_server/agy has not pulled /models since gateway start)")
            report_doc = {
                "ok": len(issues) == 0,
                "gateway_url": gw_url,
                "gateway_healthy": health_ok,
                "health": health_doc,
                "catalog_fetch_count": len(catalog_fetches),
                "recent_catalog_fetches": catalog_fetches[-5:],
                "orphan_fallbacks": orphan_fallbacks,
                "sync": sync_st,
                "chatgpt_pool": {
                    "connected": cgpt_st.get("connected", False),
                    "pool_mode": cgpt_st.get("pool_mode", "priority"),
                    "account_count": cgpt_st.get("account_count", 0),
                    "available_count": cgpt_st.get("available_count", 0),
                },
                "issues": issues,
            }
            if as_json:
                sys.stdout.write(json.dumps(report_doc, indent=2, ensure_ascii=False) + "\n")
            else:
                sys.stdout.write(
                    f"BYOM verify: {'OK' if report_doc['ok'] else 'WARN'} | gateway={'UP' if health_ok else 'DOWN'} "
                    f"| catalog_fetches={len(catalog_fetches)} | orphans={len(orphan_fallbacks)}\n"
                )
                for iss in issues:
                    sys.stdout.write(f"  - {iss}\n")
            return 0 if report_doc["ok"] else 1

        if bcmd == "fix":
            from .byom.config import byom_config_path
            from .byom.chatgpt_auth import ChatGPTAuthManager

            valid_refs = {f"{p.id}/{m.id}" for p in cfg_b.providers for m in p.models}
            removed_orphans = [r for r in cfg_b.routing.fallback_order if r not in valid_refs]
            if removed_orphans:
                cfg_b.routing.fallback_order = [r for r in cfg_b.routing.fallback_order if r in valid_refs]
            cleaned_roles: list[str] = []
            for role_field in (
                "default_model",
                "background_model",
                "multimodal_model",
            ):
                cur_val = str(getattr(cfg_b.routing, role_field, "") or "").strip()
                if cur_val and cur_val not in valid_refs:
                    setattr(cfg_b.routing, role_field, "")
                    cleaned_roles.append(f"{role_field}={cur_val}")
            for map_name in ("tier_map", "subagent_routes"):
                rmap = getattr(cfg_b.routing, map_name, None)
                if isinstance(rmap, dict):
                    for mk, mv in list(rmap.items()):
                        if mv and mv not in valid_refs:
                            del rmap[mk]
                            cleaned_roles.append(f"{map_name}.{mk}={mv}")
            if removed_orphans or cleaned_roles:
                save_byom_config(cfg_b, m_dir)

            fixed_perms: list[str] = []
            for secret_p in (byom_config_path(m_dir), ChatGPTAuthManager(m_dir).store_path):
                if secret_p.is_file():
                    try:
                        os.chmod(secret_p, 0o600)
                        fixed_perms.append(str(secret_p))
                    except OSError:
                        pass

            sync_res = None if getattr(args, "no_sync", False) else apply_sync(cfg_b, mitm_dir=m_dir)
            out_doc = {
                "ok": True,
                "removed_orphan_fallbacks": removed_orphans,
                "cleaned_roles": cleaned_roles,
                "permissions_checked": fixed_perms,
                "sync": sync_res,
            }
            if as_json:
                sys.stdout.write(json.dumps(out_doc, indent=2, ensure_ascii=False) + "\n")
            else:
                sys.stdout.write(
                    f"BYOM fix complete: removed {len(removed_orphans)} orphan fallback(s), "
                    f"cleaned {len(cleaned_roles)} role ref(s), checked {len(fixed_perms)} vault file(s).\n"
                )
            return 0

        if bcmd == "env":
            from .byom import BYOM_LOCAL_API_KEY

            gw_url = f"http://{cfg_b.host}:{cfg_b.port}"
            # Intentionally emit GOOGLE_API_KEY (NOT GEMINI_API_KEY) so native agy Orchestrator stays intact.
            env_map = {
                "GOOGLE_GEMINI_BASE_URL": gw_url,
                "GEMINI_API_BASE_URL": gw_url,
                "GOOGLE_API_KEY": BYOM_LOCAL_API_KEY,
            }
            shell = str(getattr(args, "shell", "") or "").strip().lower()
            if not shell:
                shell = "powershell" if os.name == "nt" else "sh"
            if shell == "json":
                sys.stdout.write(json.dumps(env_map, indent=2) + "\n")
            elif shell == "powershell":
                for k, v in env_map.items():
                    sys.stdout.write(f'$env:{k} = "{v}"\n')
            elif shell == "fish":
                for k, v in env_map.items():
                    sys.stdout.write(f'set -gx {k} "{v}"\n')
            else:
                for k, v in env_map.items():
                    sys.stdout.write(f'export {k}="{v}"\n')
            return 0

        if bcmd == "settings":
            from .byom.chatgpt_auth import ChatGPTAuthManager
            from .byom.config import validate_proxy_url

            changed = False
            if getattr(args, "clear_proxy", False):
                cfg_b.proxy_url = ""
                changed = True
            elif getattr(args, "proxy_url", None) is not None:
                cfg_b.proxy_url = validate_proxy_url(args.proxy_url)
                changed = True
            if getattr(args, "unlock_orchestrator", None) is not None:
                cfg_b.unlock_orchestrator = args.unlock_orchestrator == "true"
                changed = True
            if getattr(args, "enabled", None) is not None:
                cfg_b.enabled = args.enabled == "true"
                changed = True
            if changed:
                save_byom_config(cfg_b, m_dir)
            cgpt = ChatGPTAuthManager(m_dir)
            if getattr(args, "pool_mode", None) is not None:
                cgpt.set_pool_mode(args.pool_mode)
            masked = cfg_b.to_dict(mask_secrets=True)
            out_doc = {
                "ok": True,
                "enabled": cfg_b.enabled,
                "gateway": f"http://{cfg_b.host}:{cfg_b.port}",
                "unlock_orchestrator": cfg_b.unlock_orchestrator,
                "proxy_url": masked.get("proxy_url", ""),
                "chatgpt_pool_mode": cgpt.pool_mode,
            }
            if as_json:
                sys.stdout.write(json.dumps(out_doc, indent=2, ensure_ascii=False) + "\n")
            else:
                for k, v in out_doc.items():
                    if k != "ok":
                        sys.stdout.write(f"{k}: {v}\n")
            return 0

        if bcmd == "report":
            from .byom.chatgpt_auth import ChatGPTAuthManager

            sync_st = get_sync_status(cfg_b, mitm_dir=m_dir)
            cgpt_st = ChatGPTAuthManager(m_dir).status()
            masked = cfg_b.to_dict(mask_secrets=True)
            lines = [
                "# FrostByte BYOM Diagnostic Report",
                "",
                f"- **Gateway**: `http://{cfg_b.host}:{cfg_b.port}` (enabled=`{cfg_b.enabled}`)",
                f"- **Proxy**: `{masked.get('proxy_url') or '(none)'}`",
                f"- **Unlock Orchestrator**: `{cfg_b.unlock_orchestrator}`",
                f"- **Providers**: `{len(cfg_b.providers)}`",
                f"- **ChatGPT Pool**: connected=`{cgpt_st.get('connected')}`, mode=`{cgpt_st.get('pool_mode')}`, "
                f"accounts=`{cgpt_st.get('account_count')}`, available=`{cgpt_st.get('available_count')}`",
                f"- **IDE Sync**: `{sync_st.get('ide', {}).get('state')}` | **CLI Sync**: `{sync_st.get('cli', {}).get('in_sync')}` "
                f"| **VS Code Ext Sync**: `{sync_st.get('vscode', {}).get('state')}`",
                "",
                "## Configured Providers & Models (Secrets Redacted)",
            ]
            for p in cfg_b.providers:
                lines.append(f"- `{p.id}` ({p.dialect}, `{p.base_url}`, enabled=`{p.enabled}`)")
                for m in p.models:
                    flags = []
                    if m.reasoning:
                        flags.append(f"reasoning({','.join(m.thinking_efforts) or m.default_thinking_level})")
                    if m.fast:
                        flags.append("fast")
                    if m.hidden:
                        flags.append("hidden")
                    flag_s = f" [{', '.join(flags)}]" if flags else ""
                    lines.append(f"  - `{m.id}` (alias=`{m.effective_alias()}`, ctx=`{m.context_window}`, max=`{m.max_tokens}`){flag_s}")
            md_text = "\n".join(lines) + "\n"
            if getattr(args, "output", ""):
                Path(args.output).expanduser().write_text(md_text, encoding="utf-8")
                sys.stdout.write(f"Wrote BYOM diagnostic report to {args.output}\n")
            else:
                sys.stdout.write(md_text)
            return 0

    if args.subcommand == "versions":
        from . import plan_versions

        cdir_v: Path | None = (
            Path(args.collab_dir).expanduser()
            if args.collab_dir
            else (Path(args.data_dir).expanduser() / "collab" if args.data_dir else None)
        )
        vers = plan_versions.list_plan_versions(args.sid, base_dir=cdir_v)
        if args.as_json:
            sys.stdout.write(
                json.dumps(
                    {"ok": True, "session_key": args.sid, "count": len(vers), "versions": vers},
                    ensure_ascii=False,
                    indent=2,
                    allow_nan=False,
                )
                + "\n"
            )
        else:
            if not vers:
                sys.stdout.write(f"No plan versions recorded for session '{args.sid}'.\n")
            else:
                for v in vers:
                    files_str = ", ".join(v.get("files") or []) or "(none)"
                    sys.stdout.write(
                        f"{v.get('plan_hash')}  [{v.get('status')}]  "
                        f"head={str(v.get('delivered_head') or v.get('baseline_head') or '-')[:10]}  "
                        f"files={files_str}\n"
                    )
        return 0

    if args.subcommand == "rollback":
        from . import plan_versions

        cdir_r: Path | None = (
            Path(args.collab_dir).expanduser()
            if args.collab_dir
            else (Path(args.data_dir).expanduser() / "collab" if args.data_dir else None)
        )
        res = plan_versions.rollback_plan_version(
            args.sid,
            args.target,
            cwd=args.cwd,
            expected_goal=args.goal,
            force=bool(args.force),
            base_dir=cdir_r,
        )
        if args.as_json:
            sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
        else:
            if res.get("ok"):
                sys.stdout.write(
                    f"Rolled back session '{res.get('session_key')}' to {res.get('plan_hash')} "
                    f"(ref={str(res.get('target_ref') or '')[:10]}, "
                    f"reverted={len(res.get('reverted_files') or [])}, "
                    f"removed={len(res.get('removed_files') or [])}).\n"
                )
            else:
                sys.stderr.write(f"rollback error [{res.get('rollback_status')}]: {res.get('error')}\n")
        return 0 if res.get("ok") else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
