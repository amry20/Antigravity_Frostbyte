"""High-level token-saving and anti-hallucination tools powered by CodeGraph."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from frostbyte.codegraph import CodeGraph, default_codegraph_path
from frostbyte.composite_tools import cap_utf8_bytes


def open_codegraph(
    root: str | Path = ".",
    *,
    codegraph_dir: Path,
    index_dir: Path | None = None,
) -> CodeGraph:
    root_p = Path(root).resolve()
    db_p = default_codegraph_path(codegraph_dir, root_p)
    return CodeGraph(root_p, db_path=db_p, index_dir=index_dir)


def _coverage_badge(st: dict[str, Any]) -> str:
    if not st.get("indexed"):
        return "[UNINDEXED]"
    if st.get("cap_hit") or float(st.get("coverage_pct", 100.0)) < 99.5:
        skipped = st.get("skipped_detail") or f"skipped={st.get('skipped_non_ignored', 0)}"
        return f"[PARTIAL_COVERAGE {st.get('coverage_pct', 0)}% ({skipped})]"
    return f"[VERIFIED coverage={st.get('coverage_pct', 100.0)}%]"


def format_graph_status(
    *,
    root: str = ".",
    codegraph_dir: Path,
    index_dir: Path | None = None,
    refresh: bool = False,
    force: bool = False,
) -> str:
    cg = open_codegraph(root, codegraph_dir=codegraph_dir, index_dir=index_dir)
    if refresh or force or not cg.db_path.exists():
        stats = cg.refresh(force=force)
        st = cg.status()
        badge = _coverage_badge(st)
        lines = [
            f"[fb_graph_status {badge}] root={cg.root.name}",
            f"files={stats.indexed_files} (+{stats.reparsed_files} reparsed, -{stats.removed_files} removed) | "
            f"symbols={stats.total_symbols} | edges={stats.total_edges} | pins={stats.total_pins}",
            f"db={round(stats.db_bytes / (1024 * 1024), 2)} MB ({stats.db_bytes:,} B) | elapsed={stats.elapsed_ms} ms",
        ]
        if stats.skipped_reasons:
            sk = ", ".join(f"{k}={v}" for k, v in sorted(stats.skipped_reasons.items()))
            lines.append(f"skipped: {sk}")
        return "\n".join(lines)

    reparsed = cg.refresh_git_dirty()
    st = cg.status()
    badge = _coverage_badge(st)
    lines = [
        f"[fb_graph_status {badge}] root={cg.root.name}",
        f"files={st.get('files', 0)} (git_reparsed={reparsed}) | symbols={st.get('symbols', 0)} | "
        f"edges={st.get('edges', 0)} | pins={st.get('pins', 0)}",
        f"db={st.get('db_mb', 0.0)} MB ({st.get('db_bytes', 0):,} B) | path={st.get('db_path')}",
    ]
    if st.get("skipped_detail"):
        lines.append(f"skipped: {st['skipped_detail']}")
    return "\n".join(lines)


_GENERIC_METHOD_NOISE = frozenset({
    "get", "set", "pop", "add", "update", "clear", "copy", "items", "keys", "values",
    "append", "extend", "insert", "remove", "sort", "reverse", "count", "index",
    "strip", "lstrip", "rstrip", "split", "rsplit", "splitlines", "join", "replace",
    "lower", "upper", "startswith", "endswith", "encode", "decode", "format", "find",
    "read", "write", "close", "flush", "seek", "tell", "exists", "is_file", "is_dir",
    "mkdir", "unlink", "resolve", "relative_to", "as_posix", "stat", "read_text", "write_text",
})


def _is_generic_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def _fetch_callers(conn: sqlite3.Connection, sym_name: str, *, include_tests: bool = True, limit: int = 20) -> list[dict[str, Any]]:
    leaf = sym_name.split(".")[-1].split("::")[-1]
    if _is_generic_dunder(leaf):
        leaf = sym_name
    kinds = ("CALLS", "TESTS", "INHERITS") if include_tests else ("CALLS", "INHERITS")
    placeholders = ",".join("?" for _ in kinds)
    sql = f"""
        SELECT e.kind, e.confidence, e.line, f.rel_path,
               COALESCE(s.qualname, '<module>') AS caller_qualname,
               COALESCE(s.is_test, 0) AS caller_is_test
        FROM edges e
        JOIN files f ON f.id = e.src_file_id
        LEFT JOIN symbols s ON s.id = e.src_symbol_id
        WHERE (e.dst_name = ? OR e.dst_name = ?)
          AND e.kind IN ({placeholders})
        ORDER BY CASE e.confidence WHEN 'exact' THEN 0 ELSE 1 END, f.rel_path, e.line
        LIMIT ?
    """
    rows = conn.execute(sql, [sym_name, leaf, *kinds, limit]).fetchall()
    return [dict(r) for r in rows]


def _fetch_callees(conn: sqlite3.Connection, symbol_id: int, *, limit: int = 20) -> list[dict[str, Any]]:
    sql = """
        SELECT e.dst_name, e.kind, e.confidence, e.line
        FROM edges e
        WHERE e.src_symbol_id = ? AND e.kind IN ('CALLS', 'TESTS', 'INHERITS')
        ORDER BY e.line
        LIMIT ?
    """
    return [dict(r) for r in conn.execute(sql, (symbol_id, limit)).fetchall()]


def _fetch_related_tests(conn: sqlite3.Connection, sym_names: list[str], *, limit: int = 12) -> list[str]:
    if not sym_names:
        return []
    leaves = [
        s.split(".")[-1].split("::")[-1]
        for s in sym_names
        if s and not _is_generic_dunder(s.split(".")[-1].split("::")[-1])
    ]
    leaves = list(dict.fromkeys(leaves))
    if not leaves:
        return []
    placeholders = ",".join("?" for _ in leaves)
    sql = f"""
        SELECT DISTINCT f.rel_path, COALESCE(s.qualname, '') AS test_sym
        FROM edges e
        JOIN files f ON f.id = e.src_file_id
        LEFT JOIN symbols s ON s.id = e.src_symbol_id
        WHERE e.dst_name IN ({placeholders})
          AND (e.kind = 'TESTS' OR COALESCE(s.is_test, 0) = 1 OR f.rel_path LIKE 'tests/%' OR f.rel_path LIKE '%/tests/%')
        ORDER BY f.rel_path, test_sym
        LIMIT ?
    """
    rows = conn.execute(sql, [*leaves, limit]).fetchall()
    out: list[str] = []
    for r in rows:
        label = f"{r['rel_path']}::{r['test_sym']}" if r["test_sym"] else str(r["rel_path"])
        if label not in out:
            out.append(label)
    return out


def trace_symbol(
    symbol: str,
    *,
    root: str = ".",
    codegraph_dir: Path,
    index_dir: Path | None = None,
    direction: str = "both",
    depth: int = 2,
    limit: int = 15,
    max_bytes: int = 6000,
) -> str:
    """Trace callers and/or callees across 1-3 hops with live staleness and confidence labels."""
    cg = open_codegraph(root, codegraph_dir=codegraph_dir, index_dir=index_dir)
    cg.ensure_indexed()
    eff_depth = max(1, min(3, int(depth)))
    eff_dir = direction.strip().lower() if direction else "both"
    if eff_dir not in {"callers", "callees", "both"}:
        eff_dir = "both"

    matches = cg.search_symbols(symbol, limit=5)
    st = cg.status()
    badge = _coverage_badge(st)
    if not matches:
        return f"[fb_trace {badge}] Symbol `{symbol}` not found in codegraph."

    primary = matches[0]
    lines = [
        f"[fb_trace {badge}] {primary['qualname']} ({primary['kind']}) @ {primary['rel_path']}:L{primary['start_line']}-{primary['end_line']}",
        f"sig: {primary['signature']}",
    ]

    pins = cg.get_pins(rel_path=primary["rel_path"], symbol=primary["qualname"])
    for p in pins[:3]:
        lines.append(f"PIN [{p['kind']}]: {p['note']}")

    with cg._open() as conn:
        if eff_dir in {"callers", "both"}:
            lines.append("Callers:")
            frontier = [str(primary["qualname"])]
            visited: set[str] = {str(primary["qualname"])}
            found_any = False
            for hop in range(1, eff_depth + 1):
                next_frontier: list[str] = []
                hop_hits: list[str] = []
                for target in frontier[:8]:
                    for hit in _fetch_callers(conn, target, limit=limit):
                        cqual = str(hit["caller_qualname"])
                        tag = f"{hit['rel_path']}:L{hit['line']} {cqual} [{hit['kind']}/{hit['confidence']}]"
                        if tag not in hop_hits:
                            hop_hits.append(tag)
                            found_any = True
                        if cqual != "<module>" and cqual not in visited:
                            visited.add(cqual)
                            next_frontier.append(cqual)
                if hop_hits:
                    for h in hop_hits[:limit]:
                        lines.append(f"  hop{hop} <- {h}")
                frontier = next_frontier
                if not frontier:
                    break
            if not found_any:
                lines.append("  (none found)")

        if eff_dir in {"callees", "both"}:
            lines.append("Callees:")
            callees = _fetch_callees(conn, int(primary["id"]), limit=limit)
            if callees:
                seen_c: set[str] = set()
                for c in callees:
                    dname = str(c["dst_name"])
                    if dname in seen_c or dname in _GENERIC_METHOD_NOISE:
                        continue
                    seen_c.add(dname)
                    # Try resolving callee location in graph
                    loc_row = conn.execute(
                        "SELECT f.rel_path, s.start_line FROM symbols s JOIN files f ON f.id = s.file_id WHERE s.name = ? OR s.qualname = ? LIMIT 1",
                        (dname, dname),
                    ).fetchone()
                    loc = f" -> {loc_row['rel_path']}:L{loc_row['start_line']}" if loc_row else ""
                    lines.append(f"  L{c['line']} -> {dname} [{c['confidence']}]{loc}")
            else:
                lines.append("  (none found)")

        tests = _fetch_related_tests(conn, [str(primary["qualname"])], limit=8)
        if tests:
            lines.append("Related tests: " + ", ".join(tests[:6]))

    return cap_utf8_bytes("\n".join(lines), max_bytes=max_bytes)


def pack_context(
    query: str,
    *,
    root: str = ".",
    codegraph_dir: Path,
    index_dir: Path | None = None,
    limit: int = 8,
    max_bytes: int = 5500,
) -> str:
    """1-call budgeted context pack: top symbols, signatures, 1-hop callers/callees, tests, pins, and drill-down pointers."""
    cg = open_codegraph(root, codegraph_dir=codegraph_dir, index_dir=index_dir)
    cg.ensure_indexed()
    matches = cg.search_symbols(query, limit=max(1, min(20, limit)))
    st = cg.status()
    badge = _coverage_badge(st)

    if not matches:
        return f"[fb_pack {badge}] No symbols matched `{query}`. Try fb_batch_search for string literals or config files."

    lines = [
        f"[fb_pack {badge}] query=`{query}` hits={len(matches)} (db={st.get('db_mb', 0)}MB)",
        "Symbols:",
    ]
    top_names: list[str] = []
    drill_pointers: list[str] = []
    seen_pins: set[int] = set()
    pin_lines: list[str] = []

    with cg._open() as conn:
        for idx, m in enumerate(matches):
            qual = str(m["qualname"])
            rel = str(m["rel_path"])
            top_names.append(qual)
            lines.append(f"- {qual} ({m['kind']}) @ {rel}:L{m['start_line']}-{m['end_line']} | {m['signature']}")
            if idx < 3:
                drill_pointers.append(f'{{path: "{rel}", symbol: "{qual}"}}')
                callers = _fetch_callers(conn, qual, include_tests=False, limit=4)
                if callers:
                    c_str = ", ".join(f"{c['caller_qualname']}@{c['rel_path']}:L{c['line']}" for c in callers[:4])
                    lines.append(f"  callers: {c_str}")
                callees = _fetch_callees(conn, int(m["id"]), limit=12)
                if callees:
                    d_names = list(dict.fromkeys(str(c["dst_name"]) for c in callees if str(c["dst_name"]) not in _GENERIC_METHOD_NOISE))[:6]
                    if d_names:
                        lines.append(f"  callees: {', '.join(d_names)}")
            for p in cg.get_pins(rel_path=rel, symbol=qual):
                pid = int(p["id"])
                if pid not in seen_pins:
                    seen_pins.add(pid)
                    pin_lines.append(f"- [{p['kind']}] ({p['target_path'] or p['target_symbol']}): {p['note']}")

        tests = _fetch_related_tests(conn, top_names[:5], limit=8)

    if pin_lines:
        lines.append("Pins (invariants):")
        lines.extend(pin_lines[:5])
    if tests:
        lines.append("Auto Test Picker:")
        lines.append("  " + ", ".join(tests[:6]))
    if drill_pointers:
        lines.append(f"Drill-down: fb_read_slices(requests=[{', '.join(drill_pointers)}])")

    return cap_utf8_bytes("\n".join(lines), max_bytes=max_bytes)


def verify_refs(
    *,
    root: str = ".",
    codegraph_dir: Path,
    index_dir: Path | None = None,
    paths: list[str] | None = None,
    symbols: list[str] | None = None,
    calls: list[dict[str, Any]] | None = None,
    max_bytes: int = 4096,
) -> str:
    """Deterministic 0-LLM pre-edit grounding check: verifies paths, symbol existence, and Python call args."""
    cg = open_codegraph(root, codegraph_dir=codegraph_dir, index_dir=index_dir)
    cg.ensure_indexed()
    st = cg.status()
    badge = _coverage_badge(st)
    issues: list[str] = []
    verified: list[str] = []

    for raw_p in (paths or []):
        p_str = str(raw_p).strip()
        if not p_str:
            continue
        cand = Path(p_str)
        if not cand.is_absolute():
            cand = cg.root / p_str
        if cand.exists():
            verified.append(f"path:{p_str}")
        else:
            issues.append(f"MISSING_PATH: `{p_str}` does not exist")

    with cg._open() as conn:
        for raw_s in (symbols or []):
            s_name = str(raw_s).strip()
            if not s_name:
                continue
            row = conn.execute(
                "SELECT s.qualname, f.rel_path, s.start_line FROM symbols s JOIN files f ON f.id = s.file_id WHERE s.qualname = ? OR s.name = ? LIMIT 1",
                (s_name, s_name),
            ).fetchone()
            if row:
                verified.append(f"sym:{row['qualname']}@{row['rel_path']}:L{row['start_line']}")
            else:
                sugg = cg.search_symbols(s_name, limit=3)
                hint = ""
                if sugg:
                    hint = " (did you mean: " + ", ".join(str(x["qualname"]) for x in sugg) + "?)"
                issues.append(f"MISSING_SYMBOL: `{s_name}` not found{hint}")

        for call_spec in (calls or []):
            if not isinstance(call_spec, dict):
                continue
            cname = str(call_spec.get("symbol") or "").strip()
            if not cname:
                continue
            row = conn.execute(
                "SELECT s.qualname, s.params_json, s.signature, f.rel_path, s.start_line "
                "FROM symbols s JOIN files f ON f.id = s.file_id WHERE s.qualname = ? OR s.name = ? LIMIT 1",
                (cname, cname),
            ).fetchone()
            if not row:
                issues.append(f"CALL_MISSING_SYMBOL: `{cname}` not found")
                continue
            raw_params = str(row["params_json"] or "")
            if not raw_params:
                verified.append(f"call:{row['qualname']} (no param metadata)")
                continue
            defined = [p.strip() for p in raw_params.split(",") if p.strip()]
            has_varargs = any(p.startswith("*") for p in defined)
            has_kwargs = any(p.startswith("**") for p in defined)
            clean_defined = [p.lstrip("*") for p in defined if p not in {"self", "cls"}]
            kw_args = [str(k).strip() for k in (call_spec.get("kwargs") or []) if str(k).strip()]
            pos_count = call_spec.get("positional_count")

            call_ok = True
            if kw_args and not has_kwargs:
                unknown = [k for k in kw_args if k not in clean_defined]
                if unknown:
                    call_ok = False
                    issues.append(
                        f"CALL_BAD_KWARGS: `{cname}` unknown kwargs {unknown}; defined=({raw_params}) @ {row['rel_path']}:L{row['start_line']}"
                    )
            if isinstance(pos_count, int) and not has_varargs and pos_count > len(clean_defined):
                call_ok = False
                issues.append(
                    f"CALL_TOO_MANY_ARGS: `{cname}` got {pos_count} positional args, max {len(clean_defined)} ({raw_params}) @ {row['rel_path']}:L{row['start_line']}"
                )
            if call_ok:
                verified.append(f"call:{row['qualname']}({raw_params})")

    status_tag = "PASS" if not issues else f"FAIL ({len(issues)} issue(s))"
    lines = [f"[fb_verify_refs {status_tag} | {badge}] verified={len(verified)} issues={len(issues)}"]
    if issues:
        lines.append("Issues:")
        lines.extend(f"- {iss}" for iss in issues)
    if verified:
        lines.append("Verified: " + ", ".join(verified[:12]))
    return cap_utf8_bytes("\n".join(lines), max_bytes=max_bytes)


def manage_pins(
    *,
    action: str = "list",
    root: str = ".",
    codegraph_dir: Path,
    index_dir: Path | None = None,
    target_path: str = "",
    target_symbol: str = "",
    kind: str = "invariant",
    note: str = "",
    pin_id: int | None = None,
) -> str:
    """Add, list, or remove symbol-linked architectural invariants/pitfalls."""
    cg = open_codegraph(root, codegraph_dir=codegraph_dir, index_dir=index_dir)
    act = (action or "list").strip().lower()
    if act == "add":
        if not note.strip():
            return "[fb_pin error] `note` is required for action=add"
        if not target_path.strip() and not target_symbol.strip():
            return "[fb_pin error] Provide `target_path` and/or `target_symbol`"
        pid = cg.add_pin(note=note, target_path=target_path, target_symbol=target_symbol, kind=kind)
        return f"[fb_pin added #{pid}] [{kind}] target={target_path or '*'}:{target_symbol or '*'} | {note.strip()}"
    if act in {"remove", "delete", "del", "rm"}:
        if pin_id is None:
            return "[fb_pin error] `pin_id` is required for action=remove"
        ok = cg.remove_pin(int(pin_id))
        return f"[fb_pin removed #{pin_id}]" if ok else f"[fb_pin not found #{pin_id}]"
    if act not in {"list", "ls", "show"}:
        return f"[fb_pin error] Unknown action `{action}` (use add, list, or remove/delete)"

    pins = cg.get_pins(rel_path=target_path or None, symbol=target_symbol or None)
    if not pins:
        return "[fb_pin] No pins recorded."
    lines = [f"[fb_pin] {len(pins)} pin(s):"]
    for p in pins:
        tgt = f"{p['target_path'] or '*'}:{p['target_symbol'] or '*'}"
        lines.append(f"- #{p['id']} [{p['kind']}] {tgt} -> {p['note']}")
    return "\n".join(lines)
