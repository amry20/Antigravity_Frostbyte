"""High-level token-saving and anti-hallucination tools powered by CodeGraph."""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

from frostbyte.codegraph import CodeGraph, _norm_rel_path, default_codegraph_path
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

    reparsed = max(0, cg.refresh_git_dirty())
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
    "sub", "match", "search", "compile", "group", "groups", "span",
    "execute", "executemany", "executescript", "fetchone", "fetchall", "fetchmany",
    "commit", "rollback", "perf_counter", "monotonic", "sleep", "dumps", "loads",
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
    fixture_names: list[str] = []
    for r in rows:
        rel = str(r["rel_path"])
        tsym = str(r["test_sym"] or "")
        if rel.endswith("conftest.py") and tsym:
            fixture_names.append(tsym.split(".")[-1])
            continue
        label = f"{rel}::{tsym}" if tsym else rel
        if label not in out:
            out.append(label)

    # Follow 1-hop pytest fixture indirection from conftest.py -> test functions taking fixture as param
    if fixture_names and len(out) < limit:
        test_rows = conn.execute(
            "SELECT f.rel_path, s.qualname, s.params_json FROM symbols s JOIN files f ON f.id = s.file_id "
            "WHERE s.is_test = 1 AND f.rel_path NOT LIKE '%conftest.py' AND s.params_json != ''"
        ).fetchall()
        fset = set(fixture_names)
        for tr in test_rows:
            if len(out) >= limit:
                break
            pjson = str(tr["params_json"] or "")
            if any(f'"{fn}"' in pjson or f",{fn}," in f",{pjson}," for fn in fset):
                label = f"{tr['rel_path']}::{tr['qualname']}"
                if label not in out:
                    out.append(label)
    if not out and fixture_names:
        for r in rows[:limit]:
            label = f"{r['rel_path']}::{r['test_sym']}" if r["test_sym"] else str(r["rel_path"])
            if label not in out:
                out.append(label)
    return out


def _resolve_callee_loc(
    conn: sqlite3.Connection,
    src_file_id: int,
    dname: str,
    src_imports: set[str],
) -> str:
    """Resolve callee location safely: same-file -> imported module -> unique repo symbol -> ambiguous."""
    cands = conn.execute(
        "SELECT s.file_id, f.rel_path, s.start_line FROM symbols s JOIN files f ON f.id = s.file_id "
        "WHERE s.name = ? OR s.qualname = ? LIMIT 10",
        (dname, dname),
    ).fetchall()
    if not cands:
        return ""
    # 1) Same file
    for c in cands:
        if int(c["file_id"]) == src_file_id:
            return f" -> {c['rel_path']}:L{c['start_line']}"
    # 2) Imported module match
    if src_imports:
        for c in cands:
            stem = Path(str(c["rel_path"])).stem
            rel_mod = str(c["rel_path"]).rsplit(".", 1)[0].replace("/", ".")
            if any(imp == stem or imp.endswith(f".{stem}") or imp in rel_mod or rel_mod.endswith(imp) for imp in src_imports):
                return f" -> {c['rel_path']}:L{c['start_line']}"
    # 3) Unique definition in repo
    if len(cands) == 1:
        c = cands[0]
        return f" -> {c['rel_path']}:L{c['start_line']}"
    return f" [ambiguous: {len(cands)}+ defs]"


def _compact_sig(sig: str, max_len: int = 120) -> str:
    s = " ".join(str(sig or "").split())
    if len(s) <= max_len:
        return s
    return s[: max_len - 1].rstrip() + "…"


def _parse_params_meta(raw_params: str, qualname: str) -> dict[str, Any] | None:
    """Parse structured JSON params_json (or legacy comma-separated fallback)."""
    raw = (raw_params or "").strip()
    if not raw:
        return None
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                posonly = [str(x) for x in (obj.get("posonly") or [])]
                args = [str(x) for x in (obj.get("args") or [])]
                kwonly = [str(x) for x in (obj.get("kwonly") or [])]
                vararg = str(obj["vararg"]) if obj.get("vararg") else None
                kwarg = str(obj["kwarg"]) if obj.get("kwarg") else None
                req_pos = int(obj.get("req_pos", len(posonly) + len(args)))
                req_kwonly = [str(x) for x in (obj.get("req_kwonly") or [])]
                # Strip bound receiver (self/cls) for class methods
                is_method = "." in qualname
                if is_method:
                    if posonly and posonly[0] in {"self", "cls"}:
                        posonly = posonly[1:]
                        req_pos = max(0, req_pos - 1)
                    elif not posonly and args and args[0] in {"self", "cls"}:
                        args = args[1:]
                        req_pos = max(0, req_pos - 1)
                return {
                    "posonly": posonly,
                    "args": args,
                    "kwonly": kwonly,
                    "vararg": vararg,
                    "kwarg": kwarg,
                    "req_pos": req_pos,
                    "req_kwonly": req_kwonly,
                }
        except Exception:
            pass
    # Legacy comma-separated fallback
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    vararg = None
    kwarg = None
    clean: list[str] = []
    for p in parts:
        if p.startswith("**"):
            kwarg = p[2:]
        elif p.startswith("*"):
            vararg = p[1:]
        elif p not in {"self", "cls"}:
            clean.append(p)
    return {
        "posonly": [],
        "args": clean,
        "kwonly": [],
        "vararg": vararg,
        "kwarg": kwarg,
        "req_pos": 0,  # unknown defaults in legacy format
        "req_kwonly": [],
    }


def _format_params_human(meta: dict[str, Any]) -> str:
    parts: list[str] = []
    if meta["posonly"]:
        parts.extend(meta["posonly"])
        parts.append("/")
    parts.extend(meta["args"])
    if meta["vararg"]:
        parts.append(f"*{meta['vararg']}")
    elif meta["kwonly"]:
        parts.append("*")
    parts.extend(meta["kwonly"])
    if meta["kwarg"]:
        parts.append(f"**{meta['kwarg']}")
    return ", ".join(parts)


def trace_symbol(
    symbol: str,
    *,
    root: str = ".",
    codegraph_dir: Path,
    index_dir: Path | None = None,
    direction: str = "both",
    depth: int = 2,
    limit: int = 10,
    max_bytes: int = 3200,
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
        f"sig: {_compact_sig(str(primary['signature']))}",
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
                # Group duplicate call lines from the same caller to save tokens & limit slots
                grouped: dict[tuple[str, str, str, str], list[int]] = {}
                for target in frontier[:8]:
                    for hit in _fetch_callers(conn, target, limit=limit * 3):
                        cqual = str(hit["caller_qualname"])
                        gkey = (str(hit["rel_path"]), cqual, str(hit["kind"]), str(hit["confidence"]))
                        ln_list = grouped.setdefault(gkey, [])
                        ln_val = int(hit["line"])
                        if ln_val not in ln_list:
                            ln_list.append(ln_val)
                        found_any = True
                        if cqual != "<module>" and cqual not in visited:
                            visited.add(cqual)
                            next_frontier.append(cqual)
                if grouped:
                    for (rel_p, cqual, kind_s, conf_s), lns in list(grouped.items())[:limit]:
                        lns_str = ",".join(str(x) for x in sorted(lns)[:5])
                        if len(lns) > 5:
                            lns_str += f",+{len(lns) - 5}"
                        lines.append(f"  hop{hop} <- {rel_p}:L{lns_str} {cqual} [{kind_s}/{conf_s}]")
                frontier = next_frontier
                if not frontier:
                    break
            if not found_any:
                lines.append("  (none found)")

        if eff_dir in {"callees", "both"}:
            lines.append("Callees:")
            callees = _fetch_callees(conn, int(primary["id"]), limit=limit * 2)
            if callees:
                src_fid_row = conn.execute("SELECT file_id FROM symbols WHERE id = ?", (int(primary["id"]),)).fetchone()
                src_fid = int(src_fid_row["file_id"]) if src_fid_row else -1
                src_imports = {
                    str(r["dst_name"])
                    for r in conn.execute(
                        "SELECT dst_name FROM edges WHERE src_file_id = ? AND kind = 'IMPORTS'",
                        (src_fid,),
                    ).fetchall()
                }
                seen_c: set[str] = set()
                shown_c = 0
                for c in callees:
                    dname = str(c["dst_name"])
                    if dname in seen_c or dname in _GENERIC_METHOD_NOISE:
                        continue
                    seen_c.add(dname)
                    loc = _resolve_callee_loc(conn, src_fid, dname, src_imports)
                    lines.append(f"  L{c['line']} -> {dname} [{c['confidence']}]{loc}")
                    shown_c += 1
                    if shown_c >= limit:
                        break
                if shown_c == 0:
                    lines.append("  (none found)")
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
    limit: int = 6,
    max_bytes: int = 3200,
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
            lines.append(f"- {qual} ({m['kind']}) @ {rel}:L{m['start_line']}-{m['end_line']} | {_compact_sig(str(m['signature']))}")
            if idx < 3:
                drill_pointers.append(f'{{path: "{rel}", symbol: "{qual}"}}')
                callers = _fetch_callers(conn, qual, include_tests=False, limit=12)
                if callers:
                    # Group duplicate lines per caller
                    c_grp: dict[tuple[str, str], list[int]] = {}
                    for c in callers:
                        k = (str(c["caller_qualname"]), str(c["rel_path"]))
                        lns = c_grp.setdefault(k, [])
                        if int(c["line"]) not in lns:
                            lns.append(int(c["line"]))
                    c_str = ", ".join(
                        f"{cq}@{rp}:L{','.join(str(x) for x in sorted(lns)[:3])}"
                        for (cq, rp), lns in list(c_grp.items())[:4]
                    )
                    lines.append(f"  callers: {c_str}")
                callees = _fetch_callees(conn, int(m["id"]), limit=12)
                if callees:
                    d_names = list(dict.fromkeys(str(c["dst_name"]) for c in callees if str(c["dst_name"]) not in _GENERIC_METHOD_NOISE))[:6]
                    if d_names:
                        lines.append(f"  callees: {', '.join(d_names)}")
            for p in cg.get_pins(rel_path=rel, symbol=qual, conn=conn):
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
    max_bytes: int = 2400,
) -> str:
    """Deterministic 0-LLM pre-edit grounding check: verifies paths, symbol existence, and Python call args."""
    cg = open_codegraph(root, codegraph_dir=codegraph_dir, index_dir=index_dir)
    cg.ensure_indexed()

    # Live staleness check on explicitly verified paths + candidate symbol files
    cand_rel_paths: list[str] = []
    for raw_p in (paths or []):
        p_str = str(raw_p).strip()
        if p_str:
            try:
                p_obj = Path(p_str)
                if p_obj.is_absolute():
                    cand_rel_paths.append(p_obj.resolve().relative_to(cg.root).as_posix())
                else:
                    cand_rel_paths.append(_norm_rel_path(p_str))
            except Exception:
                pass
    sym_names_to_check = [str(s).strip() for s in (symbols or []) if str(s).strip()]
    for cspec in (calls or []):
        if isinstance(cspec, dict) and str(cspec.get("symbol") or "").strip():
            sym_names_to_check.append(str(cspec["symbol"]).strip())
    if sym_names_to_check:
        with cg._open() as conn:
            for s_name in sym_names_to_check[:30]:
                for r in conn.execute(
                    "SELECT DISTINCT f.rel_path FROM symbols s JOIN files f ON f.id = s.file_id "
                    "WHERE s.qualname = ? OR s.name = ? LIMIT 5",
                    (s_name, s_name),
                ).fetchall():
                    cand_rel_paths.append(str(r["rel_path"]))
    if cand_rel_paths:
        cg.check_and_reparse_files(list(dict.fromkeys(cand_rel_paths)))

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
            rows = conn.execute(
                "SELECT s.qualname, f.rel_path, s.start_line FROM symbols s JOIN files f ON f.id = s.file_id "
                "WHERE s.qualname = ? OR s.name = ? "
                "ORDER BY CASE WHEN s.qualname = ? THEN 0 ELSE 1 END, s.is_test ASC LIMIT 5",
                (s_name, s_name, s_name),
            ).fetchall()
            if rows:
                r0 = rows[0]
                amb = f" [+{len(rows) - 1} defs]" if len(rows) > 1 and r0["qualname"] != s_name else ""
                verified.append(f"sym:{r0['qualname']}@{r0['rel_path']}:L{r0['start_line']}{amb}")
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
            rows = conn.execute(
                "SELECT s.qualname, s.params_json, s.signature, f.rel_path, s.start_line "
                "FROM symbols s JOIN files f ON f.id = s.file_id "
                "WHERE s.qualname = ? OR s.name = ? "
                "ORDER BY CASE WHEN s.qualname = ? THEN 0 ELSE 1 END, s.is_test ASC LIMIT 5",
                (cname, cname, cname),
            ).fetchall()
            if not rows:
                issues.append(f"CALL_MISSING_SYMBOL: `{cname}` not found")
                continue

            kw_args = [str(k).strip() for k in (call_spec.get("kwargs") or []) if str(k).strip()]
            pos_count = call_spec.get("positional_count")

            def _check_row(r: sqlite3.Row) -> tuple[list[str], str]:
                raw_params = str(r["params_json"] or "")
                meta = _parse_params_meta(raw_params, str(r["qualname"]))
                if meta is None:
                    return [], "(no param metadata)"
                human_sig = _format_params_human(meta)
                row_issues: list[str] = []
                allowed_kw = set(meta["args"]) | set(meta["kwonly"])
                posonly_set = set(meta["posonly"])
                max_pos = len(meta["posonly"]) + len(meta["args"])
                loc = f"{r['rel_path']}:L{r['start_line']}"

                if kw_args and meta["kwarg"] is None:
                    posonly_bad = [k for k in kw_args if k in posonly_set]
                    unknown = [k for k in kw_args if k not in allowed_kw]
                    if unknown:
                        detail = f" (posonly: {posonly_bad})" if posonly_bad else ""
                        row_issues.append(
                            f"CALL_BAD_KWARGS: `{cname}` unknown kwargs {unknown}{detail}; defined=({human_sig}) @ {loc}"
                        )
                if isinstance(pos_count, int):
                    if meta["vararg"] is None and pos_count > max_pos:
                        row_issues.append(
                            f"CALL_TOO_MANY_ARGS: `{cname}` got {pos_count} positional args, max {max_pos} ({human_sig}) @ {loc}"
                        )
                    # Check required positional args (accounting for positional params supplied via kwargs)
                    pos_supplied_by_kw = sum(1 for k in kw_args if k in meta["args"])
                    if (pos_count + pos_supplied_by_kw) < meta["req_pos"]:
                        row_issues.append(
                            f"CALL_TOO_FEW_ARGS: `{cname}` got {pos_count + pos_supplied_by_kw} arg(s), min {meta['req_pos']} ({human_sig}) @ {loc}"
                        )
                    # Check missing required kwonly args
                    missing_kw = [k for k in meta["req_kwonly"] if k not in kw_args]
                    if missing_kw:
                        row_issues.append(
                            f"CALL_MISSING_KWONLY: `{cname}` missing required kwonly {missing_kw} ({human_sig}) @ {loc}"
                        )
                return row_issues, f"({human_sig})"

            # If multiple definitions share the same short name, pass if ANY matches cleanly
            exact_rows = [r for r in rows if str(r["qualname"]) == cname]
            candidates = exact_rows if exact_rows else list(rows)
            matched_row: tuple[sqlite3.Row, str] | None = None
            best_issues: list[str] = []
            for idx_r, r in enumerate(candidates):
                r_issues, h_sig = _check_row(r)
                if not r_issues:
                    matched_row = (r, h_sig)
                    break
                if idx_r == 0:
                    best_issues = r_issues
            if matched_row is not None:
                mr, h_sig = matched_row
                amb = f" [ambiguous:{len(candidates)}]" if len(candidates) > 1 else ""
                verified.append(f"call:{mr['qualname']}{h_sig}{amb}")
            else:
                issues.extend(best_issues)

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
    """Add, list, remove, export, or import symbol-linked architectural invariants/pitfalls."""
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
    if act == "export":
        dest = Path(target_path) if target_path.strip() else (cg.root / ".frostbyte" / "pins.json")
        if not dest.is_absolute():
            dest = cg.root / dest
        count = cg.export_pins(dest)
        return f"[fb_pin exported] {count} pin(s) -> {dest}"
    if act == "import":
        src = Path(target_path) if target_path.strip() else (cg.root / ".frostbyte" / "pins.json")
        if not src.is_absolute():
            src = cg.root / src
        if not src.exists():
            return f"[fb_pin error] File not found: {src}"
        added, skipped = cg.import_pins(src)
        return f"[fb_pin imported] added={added} skipped={skipped} <- {src}"
    if act not in {"list", "ls", "show"}:
        return f"[fb_pin error] Unknown action `{action}` (use add, list, remove, export, or import)"

    pins = cg.get_pins(rel_path=target_path or None, symbol=target_symbol or None)
    if not pins:
        return "[fb_pin] No pins recorded."
    lines = [f"[fb_pin] {len(pins)} pin(s):"]
    for p in pins:
        tgt = f"{p['target_path'] or '*'}:{p['target_symbol'] or '*'}"
        lines.append(f"- #{p['id']} [{p['kind']}] {tgt} -> {p['note']}")
    return "\n".join(lines)


def diff_impact(
    *,
    root: str = ".",
    codegraph_dir: Path,
    index_dir: Path | None = None,
    base_ref: str = "",
    max_bytes: int = 3200,
) -> str:
    """Compute impacted callers & recommended tests for all files modified in git diff."""
    cg = open_codegraph(root, codegraph_dir=codegraph_dir, index_dir=index_dir)
    cg.ensure_indexed()
    changed_files: list[str] = []
    try:
        if base_ref.strip():
            cmd = ["git", "diff", "--name-only", base_ref.strip()]
            res = subprocess.run(cmd, cwd=str(cg.root), capture_output=True, text=True, timeout=8)
            if res.returncode == 0:
                changed_files.extend(_norm_rel_path(ln.strip()) for ln in res.stdout.splitlines() if ln.strip())
        else:
            res = subprocess.run(
                ["git", "status", "--porcelain", "-uall"],
                cwd=str(cg.root),
                capture_output=True,
                text=True,
                timeout=8,
            )
            if res.returncode == 0:
                for ln in res.stdout.splitlines():
                    if len(ln) < 4:
                        continue
                    raw_p = ln[3:].strip()
                    if " -> " in raw_p:
                        raw_p = raw_p.split(" -> ", 1)[1].strip()
                    raw_p = raw_p.strip('"')
                    if raw_p:
                        changed_files.append(_norm_rel_path(raw_p))
    except Exception as exc:
        return f"[fb_diff_impact] git error: {exc}"

    changed_files = list(dict.fromkeys(changed_files))
    if not changed_files:
        return "[fb_diff_impact] No modified files detected in git."

    cg.check_and_reparse_files(changed_files)
    st = cg.status()
    badge = _coverage_badge(st)

    lines = [f"[fb_diff_impact {badge}] changed_files={len(changed_files)}"]
    changed_syms: list[str] = []
    impacted_callers: dict[str, set[str]] = {}
    with cg._open() as conn:
        for rel in changed_files[:25]:
            rows = conn.execute(
                "SELECT s.qualname FROM symbols s JOIN files f ON f.id = s.file_id "
                "WHERE f.rel_path = ? ORDER BY s.start_line LIMIT 30",
                (rel,),
            ).fetchall()
            f_syms = [str(r["qualname"]) for r in rows if not _is_generic_dunder(str(r["qualname"]))]
            changed_syms.extend(f_syms)
            for sym in f_syms[:12]:
                for hit in _fetch_callers(conn, sym, include_tests=False, limit=10):
                    rp = str(hit["rel_path"])
                    if rp not in changed_files:
                        impacted_callers.setdefault(rp, set()).add(f"{hit['caller_qualname']}->{sym}")
        tests = _fetch_related_tests(conn, changed_syms[:25], limit=12)

    lines.append("Modified: " + ", ".join(changed_files[:15]) + (f" (+{len(changed_files) - 15})" if len(changed_files) > 15 else ""))
    if impacted_callers:
        lines.append(f"Impacted external callers ({len(impacted_callers)} file(s)):")
        for rp, refs in sorted(impacted_callers.items())[:12]:
            lines.append(f"- {rp}: {', '.join(sorted(refs)[:4])}")
    else:
        lines.append("Impacted external callers: (none found)")
    if tests:
        lines.append("Recommended tests: " + ", ".join(tests[:10]))
    return cap_utf8_bytes("\n".join(lines), max_bytes=max_bytes)


def find_unused_symbols(
    *,
    root: str = ".",
    codegraph_dir: Path,
    index_dir: Path | None = None,
    limit: int = 30,
    max_bytes: int = 3200,
) -> str:
    """Find non-test, non-dunder symbols with zero incoming CALLS/INHERITS edges in the codegraph."""
    cg = open_codegraph(root, codegraph_dir=codegraph_dir, index_dir=index_dir)
    cg.ensure_indexed()
    st = cg.status()
    badge = _coverage_badge(st)
    eff_limit = max(1, min(100, int(limit)))
    ignore_names = {"main", "run", "setup", "teardown", "activate", "deactivate"}

    with cg._open() as conn:
        rows = conn.execute(
            """
            SELECT s.qualname, s.name, s.kind, f.rel_path, s.start_line
            FROM symbols s
            JOIN files f ON f.id = s.file_id
            WHERE s.is_test = 0
              AND s.kind IN ('def', 'function', 'class', 'method', 'const_fn')
              AND NOT EXISTS (
                  SELECT 1 FROM edges e
                  WHERE e.kind IN ('CALLS', 'INHERITS', 'REFERENCES')
                    AND (e.dst_name = s.qualname OR e.dst_name = s.name)
              )
            ORDER BY f.rel_path ASC, s.start_line ASC
            LIMIT ?
            """,
            (eff_limit * 3,),
        ).fetchall()

    filtered: list[str] = []
    for r in rows:
        name = str(r["name"])
        qual = str(r["qualname"])
        if _is_generic_dunder(qual) or name.lower() in ignore_names or name.startswith("test_") or name.startswith("Test"):
            continue
        filtered.append(f"- {qual} ({r['kind']}) @ {r['rel_path']}:L{r['start_line']}")
        if len(filtered) >= eff_limit:
            break

    lines = [f"[fb_unused {badge}] candidates={len(filtered)} (heuristic: excludes dynamic/reflection/CLI entrypoints)"]
    if filtered:
        lines.extend(filtered)
    else:
        lines.append("(none found)")
    return cap_utf8_bytes("\n".join(lines), max_bytes=max_bytes)


def arch_summary(
    *,
    root: str = ".",
    codegraph_dir: Path,
    index_dir: Path | None = None,
    limit: int = 20,
    max_bytes: int = 3200,
) -> str:
    """Compact module/directory architecture overview: file & symbol counts + top hub files."""
    cg = open_codegraph(root, codegraph_dir=codegraph_dir, index_dir=index_dir)
    cg.ensure_indexed()
    st = cg.status()
    badge = _coverage_badge(st)

    with cg._open() as conn:
        dir_rows = conn.execute(
            """
            SELECT
                CASE WHEN instr(f.rel_path, '/') > 0
                     THEN substr(f.rel_path, 1, instr(f.rel_path, '/') - 1)
                     ELSE '.' END AS top_dir,
                COUNT(DISTINCT f.id) AS file_cnt,
                COUNT(s.id) AS sym_cnt
            FROM files f
            LEFT JOIN symbols s ON s.file_id = f.id
            GROUP BY top_dir
            ORDER BY sym_cnt DESC, file_cnt DESC
            LIMIT ?
            """,
            (max(1, min(50, int(limit))),),
        ).fetchall()

        hub_rows = conn.execute(
            """
            SELECT f.rel_path, COUNT(DISTINCT e.src_file_id) AS in_files, COUNT(e.id) AS in_edges
            FROM symbols s
            JOIN files f ON f.id = s.file_id
            JOIN edges e ON (e.dst_name = s.qualname OR e.dst_name = s.name)
            WHERE e.kind IN ('CALLS', 'INHERITS') AND e.src_file_id != f.id AND s.is_test = 0
            GROUP BY f.id
            ORDER BY in_files DESC, in_edges DESC
            LIMIT 10
            """
        ).fetchall()

    lines = [
        f"[fb_arch {badge}] root={cg.root.name} files={st.get('files', 0)} symbols={st.get('symbols', 0)} edges={st.get('edges', 0)}",
        "Modules:",
    ]
    for r in dir_rows:
        lines.append(f"- {r['top_dir']}/: {r['file_cnt']} files, {r['sym_cnt']} symbols")
    if hub_rows:
        lines.append("Top Hub Files (most referenced):")
        for r in hub_rows:
            lines.append(f"- {r['rel_path']} ({r['in_files']} caller files, {r['in_edges']} edges)")
    return cap_utf8_bytes("\n".join(lines), max_bytes=max_bytes)
