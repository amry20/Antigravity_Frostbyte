"""Read-only consistency audit across all FrostByte report/audit/doctor CLI subcommands."""

from __future__ import annotations

import ast
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

REPORT_SUFFIXES = ("-report", "-doctor", "-audit")

_CRITICAL_GAP_CODES = frozenset(
    {
        "missing_module",
        "module_syntax_error",
        "missing_parser",
        "missing_dispatcher",
        "read_path_write_violation",
        "missing_json_flag",
    }
)

_WRITE_ATTRS = frozenset(
    {
        "mkdir",
        "makedirs",
        "write_text",
        "write_bytes",
        "touch",
        "unlink",
        "rmdir",
        "rename",
        "rmtree",
        "move",
        "copy",
        "copy2",
        "copyfile",
    }
)

_WRITE_HELPER_NAMES = frozenset(
    {
        "atomic_write_json",
        "append_jsonl",
        "save_state",
    }
)

_DATETIME_REPLACE_KWARGS = frozenset(
    {"year", "month", "day", "hour", "minute", "second", "microsecond", "tzinfo", "fold"}
)


def resolve_repo_root_readonly(repo_root: Path | str | None = None) -> Path:
    """Resolve the repository root without creating directories or files."""
    if repo_root is not None:
        return Path(repo_root).expanduser().resolve()
    pkg_root = Path(__file__).resolve().parents[2]
    if (pkg_root / "src" / "frostbyte" / "cli.py").is_file():
        return pkg_root
    return Path.cwd().resolve()


def _is_report_subcommand(name: str) -> bool:
    return any(name.endswith(sfx) for sfx in REPORT_SUFFIXES)


def _has_readonly_claim(text: str | None) -> bool:
    if not text:
        return False
    low = text.lower()
    return ("read-only" in low) or ("read only" in low) or ("readonly" in low)


def _const_str(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _parse_cli(cli_path: Path) -> dict[str, Any]:
    """Inspect cli.py AST for report parsers, --json flags, dispatchers, and exit codes."""
    result: dict[str, Any] = {
        "exists": cli_path.is_file(),
        "parse_error": None,
        "parsers": {},
        "dispatchers": {},
    }
    if not cli_path.is_file():
        return result
    try:
        src = cli_path.read_text(encoding="utf-8")
        tree = ast.parse(src.removeprefix("\ufeff"), filename=str(cli_path))
    except (OSError, SyntaxError, UnicodeDecodeError) as exc:
        result["parse_error"] = f"{type(exc).__name__}: {exc}"
        return result

    parsers: dict[str, dict[str, Any]] = {}
    parser_vars: dict[str, str] = {}

    # Pass 1: find sub.add_parser("<name>", ...) and variable bindings
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            call = node.value
            if isinstance(call.func, ast.Attribute) and call.func.attr == "add_parser":
                cmd_name = _const_str(call.args[0]) if call.args else None
                if cmd_name and _is_report_subcommand(cmd_name):
                    help_text = ""
                    for kw in call.keywords:
                        if kw.arg == "help":
                            help_text = _const_str(kw.value) or ""
                    parsers[cmd_name] = {
                        "line": node.lineno,
                        "help": help_text,
                        "has_json_arg": False,
                        "claims_read_only": _has_readonly_claim(help_text),
                    }
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name):
                            parser_vars[tgt.id] = cmd_name
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            call = node.value
            if isinstance(call.func, ast.Attribute) and call.func.attr == "add_parser":
                cmd_name = _const_str(call.args[0]) if call.args else None
                if cmd_name and _is_report_subcommand(cmd_name):
                    help_text = ""
                    for kw in call.keywords:
                        if kw.arg == "help":
                            help_text = _const_str(kw.value) or ""
                    parsers[cmd_name] = {
                        "line": node.lineno,
                        "help": help_text,
                        "has_json_arg": False,
                        "claims_read_only": _has_readonly_claim(help_text),
                    }

    # Pass 2: find <parser_var>.add_argument("--json", ...)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "add_argument" and isinstance(node.func.value, ast.Name):
                cmd_name = parser_vars.get(node.func.value.id)
                if cmd_name and cmd_name in parsers:
                    for arg in node.args:
                        if _const_str(arg) == "--json":
                            parsers[cmd_name]["has_json_arg"] = True

    # Pass 3: find dispatcher `if args.subcommand == "<name>":`
    dispatchers: dict[str, dict[str, Any]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
            cmp = node.test
            if (
                isinstance(cmp.left, ast.Attribute)
                and cmp.left.attr == "subcommand"
                and isinstance(cmp.left.value, ast.Name)
                and cmp.left.value.id == "args"
                and len(cmp.ops) == 1
                and isinstance(cmp.ops[0], ast.Eq)
                and len(cmp.comparators) == 1
            ):
                cmd_name = _const_str(cmp.comparators[0])
                if not cmd_name:
                    continue
                if not _is_report_subcommand(cmd_name) and cmd_name not in parsers:
                    continue
                dispatchers[cmd_name] = _analyze_dispatcher_body(node.body, node.lineno)

    result["parsers"] = parsers
    result["dispatchers"] = dispatchers
    return result


def _is_meaningful_return_expr(expr: ast.AST | None) -> bool:
    """Return True if return expression is not a constant 0/2 arg-error."""
    if expr is None:
        return False
    if isinstance(expr, ast.Constant) and isinstance(expr.value, int):
        return False
    # e.g. int(report.get("exit_code", 0)), report.get("exit_code"), 0 if ... else 1
    return True


def _analyze_dispatcher_body(body: list[ast.stmt], line: int) -> dict[str, Any]:
    module_name: str | None = None
    uses_json = False
    has_meaningful_exit = False
    returns: list[str] = []

    for stmt in body:
        for node in ast.walk(stmt):
            if isinstance(node, ast.ImportFrom) and node.level >= 1 and node.module:
                # Prefer report/tracker/doctor module over stdlib
                if module_name is None or any(
                    k in node.module for k in ("report", "doctor", "audit", "quota")
                ):
                    module_name = f"{node.module}.py"
            elif isinstance(node, ast.Attribute) and node.attr in ("as_json", "json"):
                if isinstance(node.value, ast.Name) and node.value.id == "args":
                    uses_json = True
            elif isinstance(node, ast.Return):
                try:
                    returns.append(ast.unparse(node.value) if node.value else "None")
                except Exception:
                    returns.append("?")
                if _is_meaningful_return_expr(node.value):
                    has_meaningful_exit = True

    return {
        "line": line,
        "module": module_name,
        "uses_json": uses_json,
        "meaningful_exit_code": has_meaningful_exit,
        "returns": returns,
    }


def _is_read_path_write_call(node: ast.Call) -> str | None:
    """Return description if Call node performs a filesystem write/mkdir."""
    if isinstance(node.func, ast.Attribute):
        attr = node.func.attr
        if attr in _WRITE_ATTRS:
            return f".{attr}()"
        if attr == "replace":
            kw_names = {kw.arg for kw in node.keywords if kw.arg}
            if kw_names & _DATETIME_REPLACE_KWARGS:
                return None
            # str.replace(old, new[, count]) takes 2 or 3 args; Path.replace(target) takes 1.
            if len(node.args) == 1 and not kw_names:
                return ".replace()"
            return None
    elif isinstance(node.func, ast.Name):
        fn_name = node.func.id
        if fn_name in _WRITE_HELPER_NAMES or fn_name.startswith(("save_", "write_")):
            return f"{fn_name}()"
        if fn_name == "open":
            mode = "r"
            if len(node.args) >= 2:
                m = _const_str(node.args[1])
                if m is not None:
                    mode = m
            for kw in node.keywords:
                if kw.arg == "mode":
                    m = _const_str(kw.value)
                    if m is not None:
                        mode = m
            if any(ch in mode for ch in ("w", "a", "x", "+")):
                return f"open(mode={mode!r})"
    return None


def _analyze_module(mod_path: Path) -> dict[str, Any]:
    """Inspect a report module's AST for docstrings, builders, and read-path writes."""
    info: dict[str, Any] = {
        "exists": mod_path.is_file(),
        "parse_error": None,
        "is_report_module": False,
        "claims_read_only": False,
        "builders": [],
        "formatters": [],
        "read_path_writes": [],
        "read_only_verified": None,
    }
    if not mod_path.is_file():
        return info

    try:
        src = mod_path.read_text(encoding="utf-8")
        tree = ast.parse(src.removeprefix("\ufeff"), filename=str(mod_path))
    except (OSError, SyntaxError, UnicodeDecodeError) as exc:
        info["parse_error"] = f"{type(exc).__name__}: {exc}"
        return info

    mod_doc = ast.get_docstring(tree) or ""
    claims_ro = _has_readonly_claim(mod_doc)

    funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs[node.name] = node
            if node.name.startswith("build_") and node.name.endswith(("_report", "_audit")):
                info["builders"].append(node.name)
                if _has_readonly_claim(ast.get_docstring(node)):
                    claims_ro = True
            elif node.name.startswith("format_") and node.name.endswith(("_report", "_audit")):
                info["formatters"].append(node.name)

    info["claims_read_only"] = claims_ro
    info["is_report_module"] = bool(
        info["builders"]
        or mod_path.stem.endswith(("_report", "_doctor", "_audit"))
        or mod_path.stem == "quota_tracker"
    )

    # Build intra-module call graph to trace only the read path
    call_graph: dict[str, set[str]] = {}
    for fname, fnode in funcs.items():
        callees: set[str] = set()
        for sub in ast.walk(fnode):
            if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
                if sub.func.id in funcs:
                    callees.add(sub.func.id)
        call_graph[fname] = callees

    seeds = list(info["builders"]) + list(info["formatters"])
    if not seeds:
        seeds = list(funcs.keys())

    visited: set[str] = set()
    queue = list(seeds)
    while queue:
        cur = queue.pop(0)
        if cur in visited or cur not in funcs:
            continue
        visited.add(cur)
        for nxt in call_graph.get(cur, ()):
            if nxt not in visited:
                queue.append(nxt)

    writes: list[dict[str, Any]] = []
    for fname in sorted(visited):
        fnode = funcs[fname]
        for sub in ast.walk(fnode):
            if isinstance(sub, ast.Call):
                hit = _is_read_path_write_call(sub)
                if hit:
                    writes.append({"function": fname, "line": sub.lineno, "call": hit})

    info["read_path_writes"] = writes
    info["read_only_verified"] = len(writes) == 0
    return info


def _scan_tests(tests_dir: Path) -> dict[str, str]:
    """Read all test_*.py files once without failing on unreadable files."""
    contents: dict[str, str] = {}
    if not tests_dir.is_dir():
        return contents
    for p in sorted(tests_dir.glob("test_*.py")):
        try:
            contents[p.name] = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return contents


def _match_tests(
    subcommand: str,
    module_name: str | None,
    test_contents: dict[str, str],
) -> list[str]:
    cmd_under = subcommand.replace("-", "_")
    mod_stem = Path(module_name).stem if module_name else ""
    matched: list[str] = []
    for fname, txt in test_contents.items():
        stem = Path(fname).stem
        if stem == f"test_{cmd_under}" or (mod_stem and stem == f"test_{mod_stem}"):
            matched.append(fname)
            continue
        if (mod_stem and f"frostbyte.{mod_stem}" in txt) or (
            mod_stem and f"import {mod_stem}" in txt
        ) or (f'"{subcommand}"' in txt) or (f"'{subcommand}'" in txt):
            matched.append(fname)
    return matched


def _infer_subcommand_from_module(mod_name: str) -> str:
    stem = Path(mod_name).stem
    return stem.replace("_", "-")


def _severity_rank(severity: str) -> int:
    if severity == "critical":
        return 0
    if severity == "warn":
        return 1
    return 2


def build_pipeline_audit_report(
    repo_root: Path | str | None = None,
    *,
    only: str | None = None,
    fail_on_gap: bool = False,
) -> dict[str, Any]:
    """Audit all FrostByte report subcommands, modules, conventions, and regression tests."""
    root = resolve_repo_root_readonly(repo_root)
    src_dir = root / "src" / "frostbyte"
    cli_path = src_dir / "cli.py"
    tests_dir = root / "tests"

    cli_info = _parse_cli(cli_path)
    parsers = cli_info["parsers"]
    dispatchers = cli_info["dispatchers"]

    # Scan src/frostbyte/*.py for report modules
    mod_infos: dict[str, dict[str, Any]] = {}
    if src_dir.is_dir():
        for p in sorted(src_dir.glob("*.py")):
            if p.name in ("__init__.py", "__main__.py", "cli.py"):
                continue
            minfo = _analyze_module(p)
            if minfo["is_report_module"] or minfo["parse_error"]:
                mod_infos[p.name] = minfo

    # Map subcommands <-> modules from CLI dispatchers first (no uniform naming assumed)
    cmd_to_mod: dict[str, str | None] = {}
    claimed_mods: set[str] = set()
    all_cli_cmds = sorted(set(parsers) | set(dispatchers))
    for cmd in all_cli_cmds:
        disp = dispatchers.get(cmd)
        mod = disp.get("module") if disp else None
        if not mod:
            # Check if a matching module exists by stem
            cand_under = cmd.replace("-", "_")
            for suffix_cand in (f"{cand_under}.py", f"{cand_under}_report.py"):
                if (src_dir / suffix_cand).is_file():
                    mod = suffix_cand
                    break
        cmd_to_mod[cmd] = mod
        if mod:
            claimed_mods.add(mod)

    # Add discovered report modules that are NOT wired in CLI (e.g. shaper_report.py)
    for mod_name, minfo in sorted(mod_infos.items()):
        if mod_name not in claimed_mods and minfo.get("is_report_module"):
            inferred_cmd = _infer_subcommand_from_module(mod_name)
            if inferred_cmd not in cmd_to_mod:
                cmd_to_mod[inferred_cmd] = mod_name

    test_contents = _scan_tests(tests_dir)

    rows: list[dict[str, Any]] = []
    for cmd in sorted(cmd_to_mod):
        mod_name = cmd_to_mod[cmd]
        p_info = parsers.get(cmd)
        d_info = dispatchers.get(cmd)
        m_info = mod_infos.get(mod_name) if mod_name else None
        if mod_name and m_info is None and (src_dir / mod_name).is_file():
            m_info = _analyze_module(src_dir / mod_name)

        has_parser = p_info is not None
        has_dispatcher = d_info is not None
        has_module = bool(m_info and m_info.get("exists") and not m_info.get("parse_error"))
        supports_json = bool(
            (p_info and p_info.get("has_json_arg"))
            and (d_info and d_info.get("uses_json"))
        )
        meaningful_exit = bool(d_info and d_info.get("meaningful_exit_code"))
        claims_ro = bool(
            (p_info and p_info.get("claims_read_only"))
            or (m_info and m_info.get("claims_read_only"))
        )
        ro_verified = m_info.get("read_only_verified") if m_info else None
        read_writes = list(m_info.get("read_path_writes") or []) if m_info else []
        matched_tests = _match_tests(cmd, mod_name, test_contents)
        has_tests = len(matched_tests) > 0

        gaps: list[dict[str, str]] = []
        if not mod_name or not (m_info and m_info.get("exists")):
            gaps.append(
                {
                    "code": "missing_module",
                    "severity": "critical",
                    "detail": f"Implementation module missing ({mod_name or 'unmapped'})",
                }
            )
        elif m_info and m_info.get("parse_error"):
            gaps.append(
                {
                    "code": "module_syntax_error",
                    "severity": "critical",
                    "detail": f"Module parse error in {mod_name}: {m_info['parse_error']}",
                }
            )

        if not has_parser:
            gaps.append(
                {
                    "code": "missing_parser",
                    "severity": "critical",
                    "detail": f"Subcommand '{cmd}' is not registered in cli.py parser",
                }
            )
        if not has_dispatcher:
            gaps.append(
                {
                    "code": "missing_dispatcher",
                    "severity": "critical",
                    "detail": f"Subcommand '{cmd}' has no execution dispatcher in cli.py",
                }
            )
        if ro_verified is False:
            calls_desc = ", ".join(f"{w['function']}:{w['line']}{w['call']}" for w in read_writes)
            gaps.append(
                {
                    "code": "read_path_write_violation",
                    "severity": "critical",
                    "detail": f"Read path invokes write/mkdir calls: {calls_desc}",
                }
            )
        if not supports_json:
            gaps.append(
                {
                    "code": "missing_json_flag",
                    "severity": "critical",
                    "detail": f"Subcommand '{cmd}' lacks --json parser/dispatcher support",
                }
            )
        if not has_tests:
            gaps.append(
                {
                    "code": "missing_regression_test",
                    "severity": "warn",
                    "detail": f"No regression test file found in tests/ for '{cmd}'",
                }
            )
        if has_dispatcher and not meaningful_exit:
            gaps.append(
                {
                    "code": "constant_exit_zero",
                    "severity": "warn",
                    "detail": f"Dispatcher for '{cmd}' always returns 0 instead of report exit_code",
                }
            )
        if not claims_ro:
            gaps.append(
                {
                    "code": "missing_readonly_claim",
                    "severity": "warn",
                    "detail": f"Neither CLI help nor {mod_name or 'module'} explicitly declares read-only",
                }
            )

        gaps.sort(key=lambda g: (_severity_rank(g["severity"]), g["code"]))
        crit_cnt = sum(1 for g in gaps if g["severity"] == "critical")
        warn_cnt = sum(1 for g in gaps if g["severity"] == "warn")
        row_status = "critical" if crit_cnt > 0 else ("warn" if warn_cnt > 0 else "ok")

        rows.append(
            {
                "subcommand": cmd,
                "status": row_status,
                "parser_registered": has_parser,
                "dispatcher_wired": has_dispatcher,
                "module": mod_name,
                "module_exists": has_module,
                "regression_tests": matched_tests,
                "has_regression_test": has_tests,
                "supports_json": supports_json,
                "meaningful_exit_code": meaningful_exit,
                "claims_read_only": claims_ro,
                "read_only_verified": ro_verified,
                "read_path_writes": read_writes,
                "critical_gaps": crit_cnt,
                "warn_gaps": warn_cnt,
                "gaps": gaps,
            }
        )

    # Filter if --only is requested
    only_clean = only.strip() if only else None
    if only_clean:
        filtered = [r for r in rows if r["subcommand"] == only_clean]
        if not filtered:
            return {
                "status": "error",
                "error": f"Unknown report subcommand: {only_clean}",
                "available_subcommands": [r["subcommand"] for r in rows],
                "repo_root": str(root),
                "only": only_clean,
                "exit_code": 2,
            }
        rows = filtered

    # Sort gap-first: critical -> warn -> ok, then most gaps first
    rows.sort(
        key=lambda r: (
            _severity_rank(r["status"]),
            -r["critical_gaps"],
            -r["warn_gaps"],
            r["subcommand"],
        )
    )

    gap_findings: list[dict[str, Any]] = []
    for r in rows:
        for g in r["gaps"]:
            gap_findings.append(
                {
                    "subcommand": r["subcommand"],
                    "severity": g["severity"],
                    "code": g["code"],
                    "detail": g["detail"],
                }
            )
    gap_findings.sort(
        key=lambda g: (_severity_rank(g["severity"]), g["subcommand"], g["code"])
    )

    total = len(rows)
    crit_rows = sum(1 for r in rows if r["status"] == "critical")
    warn_rows = sum(1 for r in rows if r["status"] == "warn")
    ok_rows = sum(1 for r in rows if r["status"] == "ok")
    total_crit_gaps = sum(r["critical_gaps"] for r in rows)
    total_warn_gaps = sum(r["warn_gaps"] for r in rows)

    overall_status = "critical" if crit_rows > 0 else ("warn" if warn_rows > 0 else "ok")
    exit_code = 1 if (fail_on_gap and total_crit_gaps > 0) else 0

    return {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "repo_root": str(root),
        "cli_exists": cli_info["exists"],
        "cli_parse_error": cli_info["parse_error"],
        "status": overall_status,
        "only": only_clean,
        "fail_on_gap": bool(fail_on_gap),
        "has_critical_gaps": total_crit_gaps > 0,
        "summary": {
            "total": total,
            "critical_subcommands": crit_rows,
            "warn_subcommands": warn_rows,
            "ok_subcommands": ok_rows,
            "critical_gaps": total_crit_gaps,
            "warn_gaps": total_warn_gaps,
        },
        "gaps": gap_findings,
        "matrix": rows,
        "exit_code": exit_code,
    }


def _yn(val: bool | None) -> str:
    if val is None:
        return "?"
    return "YES" if val else "NO"


def _format_single_line(row: dict[str, Any]) -> str:
    tag = {"critical": "CRIT", "warn": "WARN", "ok": "OK  "}.get(row["status"], "INFO")
    tests_str = str(len(row["regression_tests"])) if row["has_regression_test"] else "NO"
    gap_codes = ",".join(g["code"] for g in row["gaps"]) if row["gaps"] else "none"
    mod_str = row["module"] or "-"
    return (
        f"[{tag}] {row['subcommand']} | "
        f"parser={_yn(row['parser_registered'])} "
        f"dispatch={_yn(row['dispatcher_wired'])} "
        f"mod={mod_str} "
        f"tests={tests_str} | "
        f"json={_yn(row['supports_json'])} "
        f"exit={_yn(row['meaningful_exit_code'])} "
        f"ro=claim:{_yn(row['claims_read_only'])}/clean:{_yn(row['read_only_verified'])} | "
        f"gaps={gap_codes}"
    )


def format_pipeline_audit_report(report: dict[str, Any]) -> str:
    """Format pipeline-audit report with gap-first ordering (or single line for --only)."""
    if report.get("status") == "error":
        return f"error: {report.get('error', 'pipeline-audit failed')}"

    matrix = list(report.get("matrix") or [])
    if report.get("only") and len(matrix) == 1:
        return _format_single_line(matrix[0])

    s = report.get("summary") or {}
    status_label = str(report.get("status") or "ok").upper()
    lines = [
        (
            f"FrostByte Pipeline Audit [{status_label}] | root={report.get('repo_root')} | "
            f"subcommands={s.get('total', 0)} "
            f"(crit={s.get('critical_subcommands', 0)}, "
            f"warn={s.get('warn_subcommands', 0)}, "
            f"ok={s.get('ok_subcommands', 0)})"
        )
    ]

    if report.get("cli_parse_error"):
        lines.append(f"[CRIT] cli.py parse error: {report['cli_parse_error']}")

    gaps = list(report.get("gaps") or [])
    lines.append("")
    if not gaps:
        lines.append("Gaps: none")
    else:
        lines.append(f"Gaps ({len(gaps)} total, critical -> warn):")
        for g in gaps:
            tag = "CRIT" if g["severity"] == "critical" else "WARN"
            lines.append(f"- [{tag}] {g['subcommand']} ({g['code']}): {g['detail']}")

    lines.append("")
    lines.append("Matrix:")
    for row in matrix:
        lines.append(f"  {_format_single_line(row)}")

    return "\n".join(lines)
