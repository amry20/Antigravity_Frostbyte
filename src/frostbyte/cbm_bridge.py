"""Read-only bridge to the local codebase-memory-mcp SQLite knowledge graph.

Provides fast (<10ms), fail-open structural queries against an existing
``codebase-memory-mcp`` project database without spawning subprocesses or
requiring external packages (stdlib ``sqlite3`` only):

- ``find_cbm_db(cwd)`` — locate the indexed project SQLite DB for a workspace
- ``query_cbm_symbols(...)`` — resolve real AST/HTML/JS/Route symbols with lines
- ``query_cbm_tests_for_targets(...)`` — real ``TESTS`` / ``IMPORTS`` graph edges
- ``query_cbm_call_chain(...)`` — 1-hop budgeted call subgraph (Graphify DNA)
- ``build_cbm_community_map(...)`` — compact hub/community map for Scout
- ``parse_cbm_snippet_output(...)`` — extract ``(path, start, end)`` from
  ``get_code_snippet`` output so Gate #1 ``ReadTracker`` credits CBM reads
"""

from __future__ import annotations

from collections import Counter
import hashlib
import json
import math
import os
import re
import sqlite3
import struct
import textwrap
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

_DB_CACHE: dict[str, tuple[float, tuple[Path, str] | None, tuple[float, ...]]] = {}
_HYBRID_CAP_CACHE: dict[str, tuple[tuple[int, int, int, int], dict[str, Any]]] = {}
_HYBRID_VEC_DIM = 768
_HYBRID_UNPACK_I8 = struct.Struct("<768b").unpack
_DB_CACHE_TTL_S = 15.0
_DB_NEG_CACHE_TTL_S = 2.0
_SKIP_DB_NAMES = frozenset({"_config.db", "activity.db"})
_BUILTIN_FILE_MARKERS = ("<", "builtins", "node_modules/", ".venv/", "site-packages/")
_SNIPPET_FILE_RE = re.compile(r'^\s*file_path\s*:\s*"?([^"\r\n]+?)"?\s*$', re.MULTILINE)
_SNIPPET_START_RE = re.compile(r"^\s*start_line\s*:\s*(\d+)\s*$", re.MULTILINE)
_SNIPPET_END_RE = re.compile(r"^\s*end_line\s*:\s*(\d+)\s*$", re.MULTILINE)
_SNIPPET_MODE_RE = re.compile(r"^\s*source_mode\s*:\s*([A-Za-z0-9_-]+)\s*$", re.MULTILINE)
_SNIPPET_HAS_SOURCE_RE = re.compile(r"^\s*source\s*:\s*", re.MULTILINE)
_SNIPPET_YAML_BLOCK_SOURCE_RE = re.compile(r"^([ \t]*)source\s*:\s*[|>][-+]?\d*\s*$")
_SNIPPET_YAML_INLINE_SOURCE_RE = re.compile(r"^[ \t]*source\s*:\s*(.+?)\s*$")


def _norm_path_key(p: Path | str) -> str:
    raw = str(p or "").strip().strip('"').strip("'").replace("\\", "/")
    if not raw:
        return ""
    try:
        raw = str(Path(raw).resolve()).replace("\\", "/")
    except (OSError, RuntimeError, ValueError):
        pass
    raw = raw.rstrip("/")
    return raw.lower() if os.name == "nt" else raw


def _cbm_candidate_dirs() -> list[Path]:
    dirs: list[Path] = []
    override = str(os.environ.get("FROSTBYTE_CBM_DB_DIR") or "").strip()
    if override:
        dirs.append(Path(override))
        return dirs
    home = Path.home()
    dirs.append(home / ".cache" / "codebase-memory-mcp")
    dirs.append(home / ".local" / "share" / "codebase-memory-mcp")
    local_app = str(os.environ.get("LOCALAPPDATA") or "").strip()
    if local_app:
        dirs.append(Path(local_app) / "codebase-memory-mcp")
    return dirs


def _open_ro(db_path: Path) -> sqlite3.Connection | None:
    try:
        uri = f"file:{db_path.as_posix()}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=0.25)
        con.execute("PRAGMA query_only = ON")
        return con
    except sqlite3.Error:
        return None


def _cbm_dirs_mtime_sig() -> tuple[float, ...]:
    sig: list[float] = []
    for base in _cbm_candidate_dirs():
        try:
            sig.append(base.stat().st_mtime if base.is_dir() else 0.0)
        except OSError:
            sig.append(0.0)
    return tuple(sig)


def invalidate_cbm_db_cache(cwd: Path | str | None = None) -> None:
    """Clear in-process ``find_cbm_db`` and hybrid capability caches."""
    if cwd is None:
        _DB_CACHE.clear()
        _HYBRID_CAP_CACHE.clear()
        return
    cwd_key = _norm_path_key(cwd)
    if not cwd_key:
        _DB_CACHE.clear()
        _HYBRID_CAP_CACHE.clear()
        return
    for k in list(_DB_CACHE.keys()):
        if k.endswith("|" + cwd_key):
            _DB_CACHE.pop(k, None)
    _HYBRID_CAP_CACHE.clear()


def find_cbm_db(cwd: Path | str | None) -> tuple[Path, str] | None:
    """Locate ``(db_path, project_name)`` whose ``root_path`` contains *cwd*."""
    if not cwd:
        return None
    cwd_key = _norm_path_key(cwd)
    if not cwd_key:
        return None

    now = time.monotonic()
    env_override = str(os.environ.get("FROSTBYTE_CBM_DB_DIR") or "").strip()
    cache_key = f"{env_override}|{cwd_key}"
    cached = _DB_CACHE.get(cache_key)
    dir_sig: tuple[float, ...] | None = None
    if cached is not None:
        ts, res, cached_sig = cached
        if res is not None:
            if (now - ts) < _DB_CACHE_TTL_S and res[0].is_file():
                return res
        else:
            if (now - ts) < _DB_NEG_CACHE_TTL_S:
                dir_sig = _cbm_dirs_mtime_sig()
                if dir_sig == cached_sig:
                    return None

    if dir_sig is None:
        dir_sig = _cbm_dirs_mtime_sig()

    best: tuple[int, Path, str] | None = None
    for base in _cbm_candidate_dirs():
        if not base.is_dir():
            continue
        try:
            db_files = sorted(base.glob("*.db"))
        except OSError:
            continue
        for dbp in db_files:
            low = dbp.name.lower()
            if low in _SKIP_DB_NAMES or low.endswith(".adr.db"):
                continue
            con = _open_ro(dbp)
            if con is None:
                continue
            try:
                rows = con.execute("SELECT name, root_path FROM projects").fetchall()
            except sqlite3.Error:
                rows = []
            finally:
                con.close()
            for proj_name, root_path in rows:
                if not root_path or not str(root_path).strip() or "::" in str(proj_name or ""):
                    continue
                rkey = _norm_path_key(root_path)
                if not rkey:
                    continue
                if cwd_key == rkey or cwd_key.startswith(rkey + "/"):
                    rank = len(rkey)
                    if best is None or rank > best[0]:
                        best = (rank, dbp, str(proj_name))

    found = (best[1], best[2]) if best is not None else None
    _DB_CACHE[cache_key] = (now, found, dir_sig)
    return found

def _is_test_rel(rel: str) -> bool:
    norm = rel.replace("\\", "/")
    parts = [p.lower() for p in norm.split("/") if p]
    if not parts:
        return False
    name = parts[-1]
    stem = Path(name).stem.lower()
    if name.startswith("test_") or stem.endswith(("_test", ".test", ".spec")):
        return True
    return any(p in {"tests", "test", "__tests__"} for p in parts[:-1])


def _is_real_repo_file(root: Path, file_path: str) -> bool:
    fp = str(file_path or "").replace("\\", "/").strip()
    if not fp or any(m in fp for m in _BUILTIN_FILE_MARKERS):
        return False
    if fp.startswith("/") or ".." in fp.split("/"):
        return False
    try:
        root_resolved = root.resolve()
        target = (root_resolved / fp).resolve()
        if not target.is_relative_to(root_resolved):
            return False
        return target.is_file()
    except (OSError, RuntimeError, ValueError):
        return False

def _short_qualname(project: str, file_path: str, qualified_name: str, name: str) -> str:
    """Turn CBM full qualified_name into a concise module-relative qualname."""
    qn = str(qualified_name or "").strip()
    nm = str(name or "").strip()
    if not qn:
        return nm
    prefix = f"{project}."
    if qn.startswith(prefix):
        qn = qn[len(prefix) :]
    mod_parts = list(Path(file_path.replace("\\", "/")).with_suffix("").parts)
    mod_prefix = ".".join(mod_parts) + "."
    if mod_prefix and qn.startswith(mod_prefix):
        tail = qn[len(mod_prefix) :]
        if tail and tail != "__file__":
            return tail
    return nm or qn.rsplit(".", 1)[-1]


def query_cbm_symbols(
    cwd: Path | str,
    *,
    files: Sequence[str] = (),
    symbols: Sequence[str] = (),
    terms: Sequence[str] = (),
    limit: int = 12,
    include_tests: bool = False,
    verify_disk: bool = False,
) -> list[dict[str, Any]]:
    """Query indexed Function/Method/Class/Route nodes (including HTML/JS)."""
    found = find_cbm_db(cwd)
    if found is None:
        return []
    db_path, project = found
    root = Path(cwd).resolve()

    norm_files = [f.replace("\\", "/").lstrip("./") for f in files if f]
    sym_lows = {s.split(".")[-1].lower() for s in symbols if s}
    term_lows = [t.lower() for t in terms if len(t) >= 3]
    if not norm_files and not sym_lows and not term_lows:
        return []

    con = _open_ro(db_path)
    if con is None:
        return []
    candidates: list[tuple[int, dict[str, Any]]] = []
    seen: set[tuple[str, str, int]] = set()
    try:
        rows: list[tuple[Any, ...]] = []
        if norm_files:
            placeholders = ",".join("?" for _ in norm_files[:16])
            rows.extend(
                con.execute(
                    f"""
                    SELECT name, qualified_name, label, file_path, start_line, end_line
                    FROM nodes
                    WHERE project = ?
                      AND label IN ('Function', 'Method', 'Class', 'Route')
                      AND file_path IN ({placeholders})
                    LIMIT 250
                    """,
                    [project, *norm_files[:16]],
                ).fetchall()
            )
        if sym_lows:
            sym_list = sorted(sym_lows)[:12]
            placeholders = ",".join("?" for _ in sym_list)
            rows.extend(
                con.execute(
                    f"""
                    SELECT name, qualified_name, label, file_path, start_line, end_line
                    FROM nodes
                    WHERE project = ?
                      AND label IN ('Function', 'Method', 'Class', 'Route')
                      AND lower(name) IN ({placeholders})
                    LIMIT 120
                    """,
                    [project, *sym_list],
                ).fetchall()
            )
        if term_lows and len(rows) < 60:
            for t in term_lows[:5]:
                like = f"%{t}%"
                rows.extend(
                    con.execute(
                        """
                        SELECT name, qualified_name, label, file_path, start_line, end_line
                        FROM nodes
                        WHERE project = ?
                          AND label IN ('Function', 'Method', 'Class', 'Route')
                          AND (lower(name) LIKE ? OR lower(file_path) LIKE ?)
                        LIMIT 40
                        """,
                        (project, like, like),
                    ).fetchall()
                )
    except sqlite3.Error:
        return []
    finally:
        con.close()

    file_set = set(norm_files)
    pre_ranked: list[tuple[int, str, str, str, str, int, int]] = []
    for name, qn, label, fp, s_ln, e_ln in rows:
        fp_s = str(fp or "").replace("\\", "/")
        if not fp_s or (not include_tests and _is_test_rel(fp_s)):
            continue
        start_i = int(s_ln or 0)
        end_i = int(e_ln or start_i)
        if start_i <= 0:
            continue
        short_q = _short_qualname(project, fp_s, str(qn or ""), str(name or ""))
        dedup_k = (fp_s, short_q, start_i)
        if dedup_k in seen:
            continue
        seen.add(dedup_k)

        nm_low = str(name or "").lower()
        fp_low = fp_s.lower()
        sc = 0
        if fp_s in file_set:
            sc += 10
        if nm_low in sym_lows or short_q.lower() in sym_lows:
            sc += 24
        for t in term_lows:
            if t in nm_low:
                sc += 6
            elif t in fp_low:
                sc += 2
        if fp_s.endswith((".html", ".htm", ".js", ".ts")) and sc > 0:
            sc += 3
        span = max(1, end_i - start_i + 1)
        if span > 1500:
            sc -= 12
        elif span > 500:
            sc -= 5
        if sc <= 0:
            continue
        pre_ranked.append((sc, fp_s, short_q, str(name or ""), str(label or ""), start_i, end_i))

    pre_ranked.sort(key=lambda r: (-r[0], r[6] - r[5], r[1]))
    target_limit = max(1, int(limit))
    file_lines_cache: dict[str, list[str] | None] = {}
    real_file_cache: dict[str, bool] = {}
    for sc, fp_s, short_q, name_s, label_s, start_i, end_i in pre_ranked:
        if len(candidates) >= target_limit:
            break
        is_real = real_file_cache.get(fp_s)
        if is_real is None:
            is_real = _is_real_repo_file(root, fp_s)
            real_file_cache[fp_s] = is_real
        if not is_real:
            continue
        if verify_disk:
            ok_disk, v_start, v_end, v_via = verify_cbm_symbol_on_disk(
                root,
                fp_s,
                short_q or name_s,
                start_i,
                end_i,
                _file_cache=file_lines_cache,
            )
            if not ok_disk:
                continue
            start_i, end_i = v_start, v_end
            via_lbl = v_via
        else:
            via_lbl = "cbm_graph"
        candidates.append(
            (
                sc,
                {
                    "path": fp_s,
                    "qualname": short_q,
                    "name": name_s,
                    "label": label_s,
                    "start_line": start_i,
                    "end_line": end_i,
                    "score": sc,
                    "confidence": "EXTRACTED",
                    "via": via_lbl,
                },
            )
        )

    candidates.sort(key=lambda pair: (-pair[0], pair[1]["end_line"] - pair[1]["start_line"], pair[1]["path"]))
    return [item for _, item in candidates[:target_limit]]

def query_cbm_tests_for_targets(
    cwd: Path | str,
    targets: Sequence[Mapping[str, Any]],
    *,
    keywords: Sequence[str] = (),
    limit: int = 4,
) -> list[dict[str, Any]]:
    """Return real test functions/files connected via CBM ``TESTS`` / ``IMPORTS`` edges."""
    found = find_cbm_db(cwd)
    if found is None or not targets:
        return []
    db_path, project = found
    root = Path(cwd).resolve()

    target_files = list(dict.fromkeys(str(t.get("path") or "").replace("\\", "/") for t in targets if t.get("path")))
    target_names = list(
        dict.fromkeys(
            str(t.get("qualname") or "").split(".")[-1]
            for t in targets
            if t.get("qualname")
        )
    )
    if not target_files:
        return []
    kw_lows = {str(k).lower() for k in keywords if len(str(k)) >= 3}

    con = _open_ro(db_path)
    if con is None:
        return []
    scored: dict[str, tuple[int, dict[str, Any]]] = {}
    try:
        fp_ph = ",".join("?" for _ in target_files[:8])
        tgt_nodes = con.execute(
            f"""
            SELECT id, file_path, name
            FROM nodes
            WHERE project = ?
              AND file_path IN ({fp_ph})
            LIMIT 400
            """,
            [project, *target_files[:8]],
        ).fetchall()
        tgt_node_map = {int(nid): (str(fp or ""), str(nm or "")) for nid, fp, nm in tgt_nodes}
        if not tgt_node_map:
            return []
        nid_list = list(tgt_node_map.keys())[:300]
        nid_ph = ",".join("?" for _ in nid_list)
        t_rows = con.execute(
            f"""
            SELECT n1.file_path, n1.name, n1.qualified_name, n1.start_line, n1.end_line,
                   e.target_id, e.type
            FROM edges e
            JOIN nodes n1 ON n1.id = e.source_id
            WHERE e.project = ?
              AND e.type IN ('TESTS', 'IMPORTS')
              AND e.target_id IN ({nid_ph})
            LIMIT 300
            """,
            [project, *nid_list],
        ).fetchall()

        target_name_lows = {n.lower() for n in target_names if n}
        target_stems = {Path(fp).stem.lower() for fp in target_files}
        real_cache: dict[str, bool] = {}
        for tfp, tname, tqn, ts_ln, te_ln, target_id, etype in t_rows:
            tfp_s = str(tfp or "").replace("\\", "/")
            if not _is_test_rel(tfp_s):
                continue
            is_real = real_cache.get(tfp_s)
            if is_real is None:
                is_real = _is_real_repo_file(root, tfp_s)
                real_cache[tfp_s] = is_real
            if not is_real:
                continue
            _sfp, sname = tgt_node_map.get(int(target_id), ("", ""))
            if etype == "TESTS":
                sc = 18
                if str(sname or "").lower() in target_name_lows:
                    sc += 18
                tstem_core = Path(tfp_s).stem.lower().removeprefix("test_").removesuffix("_test")
                if tstem_core in target_stems:
                    sc += 14
                tname_low = str(tname or "").lower()
                sc += sum(2 for kw in kw_lows if kw in tname_low)
                short_q = _short_qualname(project, tfp_s, str(tqn or ""), str(tname or ""))
                entry = {
                    "path": tfp_s,
                    "qualname": short_q if int(ts_ln or 0) > 0 else "",
                    "start_line": int(ts_ln or 0),
                    "end_line": int(te_ln or 0),
                    "confidence": "EXTRACTED",
                    "via": "cbm_tests_edge",
                }
            else:
                sc = 12
                if str(sname or "").lower() in target_name_lows:
                    sc += 10
                tstem_core = Path(tfp_s).stem.lower().removeprefix("test_").removesuffix("_test")
                if tstem_core in target_stems:
                    sc += 14
                entry = {
                    "path": tfp_s,
                    "qualname": "",
                    "start_line": 0,
                    "end_line": 0,
                    "confidence": "EXTRACTED",
                    "via": "cbm_imports_edge",
                }
            prev = scored.get(tfp_s)
            if prev is None or sc > prev[0]:
                scored[tfp_s] = (sc, entry)
    except sqlite3.Error:
        return []
    finally:
        con.close()

    ranked = sorted(scored.values(), key=lambda pair: (-pair[0], len(pair[1]["path"]), pair[1]["path"]))
    return [entry for _, entry in ranked[: max(1, int(limit))]]


def query_cbm_call_chain(
    cwd: Path | str,
    targets: Sequence[Mapping[str, Any]],
    *,
    max_edges: int = 3,
    max_chars: int = 240,
) -> list[str]:
    """Return a budgeted 1-hop cross-file call subgraph around *targets* (Graphify DNA)."""
    found = find_cbm_db(cwd)
    if found is None or not targets:
        return []
    db_path, project = found
    root = Path(cwd).resolve()

    target_pairs = [
        (str(t.get("path") or "").replace("\\", "/"), str(t.get("qualname") or "").split(".")[-1])
        for t in targets[:3]
        if t.get("path") and t.get("qualname")
    ]
    if not target_pairs:
        return []

    con = _open_ro(db_path)
    if con is None:
        return []
    edges_out: list[str] = []
    seen_edges: set[str] = set()
    used_chars = 0
    try:
        for tfp, tname in target_pairs:
            rows = con.execute(
                """
                SELECT n1.file_path, n1.name, n2.file_path, n2.name
                FROM edges e
                JOIN nodes n1 ON n1.id = e.source_id
                JOIN nodes n2 ON n2.id = e.target_id
                WHERE e.project = ?
                  AND e.type = 'CALLS'
                  AND (
                    (n1.file_path = ? AND n1.name = ?)
                    OR (n2.file_path = ? AND n2.name = ?)
                  )
                  AND n1.file_path != n2.file_path
                LIMIT 24
                """,
                (project, tfp, tname, tfp, tname),
            ).fetchall()
            for fp1, nm1, fp2, nm2 in rows:
                p1, p2 = str(fp1 or "").replace("\\", "/"), str(fp2 or "").replace("\\", "/")
                if _is_test_rel(p1) or _is_test_rel(p2):
                    continue
                if not _is_real_repo_file(root, p1) or not _is_real_repo_file(root, p2):
                    continue
                lbl = f"{Path(p1).name}::{nm1} -> {Path(p2).name}::{nm2}"
                if lbl in seen_edges:
                    continue
                if used_chars + len(lbl) + 3 > max_chars and edges_out:
                    break
                seen_edges.add(lbl)
                edges_out.append(lbl)
                used_chars += len(lbl) + 3
                if len(edges_out) >= max_edges:
                    break
            if len(edges_out) >= max_edges:
                break
    except sqlite3.Error:
        return []
    finally:
        con.close()
    return edges_out


def build_cbm_community_map(
    cwd: Path | str,
    *,
    prompt: str = "",
    max_chars: int = 1200,
) -> str:
    """Build a compact hub/community graph map from CBM SQLite (Graphify DNA)."""
    found = find_cbm_db(cwd)
    if found is None:
        return ""
    db_path, project = found
    root = Path(cwd).resolve()
    prompt_toks = {t.lower() for t in re.findall(r"[A-Za-z0-9_]{3,}", prompt or "")}

    con = _open_ro(db_path)
    if con is None:
        return ""
    try:
        rows = con.execute(
            """
            SELECT n.file_path, n.name, n.label, COUNT(e.id) AS deg
            FROM nodes n
            LEFT JOIN edges e ON (e.source_id = n.id OR e.target_id = n.id) AND e.type IN ('CALLS', 'TESTS', 'IMPORTS')
            WHERE n.project = ?
              AND n.label IN ('Function', 'Method', 'Class')
              AND n.file_path != ''
            GROUP BY n.id
            ORDER BY deg DESC
            LIMIT 400
            """,
            (project,),
        ).fetchall()
    except sqlite3.Error:
        return ""
    finally:
        con.close()

    by_file: dict[str, list[tuple[int, str]]] = {}
    file_deg: dict[str, int] = {}
    for fp, nm, _lbl, deg in rows:
        fp_s = str(fp or "").replace("\\", "/")
        if _is_test_rel(fp_s) or not _is_real_repo_file(root, fp_s):
            continue
        nm_s = str(nm or "").strip()
        if not nm_s or nm_s.startswith("__"):
            continue
        d_i = int(deg or 0)
        by_file.setdefault(fp_s, []).append((d_i, nm_s))
        file_deg[fp_s] = file_deg.get(fp_s, 0) + d_i

    if not by_file:
        return ""

    def _file_rank(fp: str) -> tuple[int, int, str]:
        fp_low = fp.lower()
        syms = by_file[fp]
        p_hit = sum(4 for t in prompt_toks if t in fp_low)
        for _d, nm in syms[:10]:
            nm_low = nm.lower()
            p_hit += sum(2 for t in prompt_toks if t in nm_low)
        return (-p_hit, -file_deg.get(fp, 0), fp)

    lines: list[str] = []
    used = 0
    for fp in sorted(by_file.keys(), key=_file_rank)[:14]:
        syms_sorted = sorted(
            by_file[fp],
            key=lambda pair: (
                -sum(1 for t in prompt_toks if t in pair[1].lower()),
                -pair[0],
                pair[1],
            ),
        )
        names: list[str] = []
        seen_n: set[str] = set()
        for _d, nm in syms_sorted:
            if nm not in seen_n:
                seen_n.add(nm)
                names.append(nm)
            if len(names) >= 5:
                break
        if not names:
            continue
        row = f"- {fp} :: {', '.join(names)}"
        if used + len(row) + 1 > max_chars and lines:
            break
        lines.append(row)
        used += len(row) + 1
    return "\n".join(lines)


_ADVISORY_IDENT_RE = re.compile(r"[^A-Za-z0-9_./:-]+")
_ADVISORY_GENERIC_NAMES = frozenset({
    "main", "init", "__init__", "run", "get", "set", "load", "save", "read", "write",
    "check", "parse", "build", "make", "config", "data", "info", "status", "name",
    "value", "item", "items", "list", "dict", "text", "body", "path", "line", "lines",
    "model", "mode", "error", "errors", "result", "helper", "handler", "index",
})


def _sanitize_advisory_ident(raw: str, max_len: int = 48) -> str:
    cleaned = _ADVISORY_IDENT_RE.sub("", str(raw or "").strip())
    return cleaned[:max_len]


def verify_cbm_symbol_on_disk(
    root: Path | str,
    rel_path: str,
    qualname: str,
    start_line: int,
    end_line: int,
    *,
    _file_cache: dict[str, list[str] | None] | None = None,
) -> tuple[bool, int, int, str]:
    """Verify that a CBM symbol coordinate still matches the live file on disk.

    If CBM line numbers drifted after local edits, falls back to ``symbol_reader``
    on disk and returns the verified ``(start, end)``. Returns ``(False, 0, 0, "")``
    if the symbol cannot be verified on disk.
    """
    root_p = Path(root).resolve()
    rel = str(rel_path or "").replace("\\", "/").strip()
    if not _is_real_repo_file(root_p, rel):
        return False, 0, 0, ""

    abs_p = (root_p / rel).resolve()
    lines: list[str] | None
    if _file_cache is not None and rel in _file_cache:
        lines = _file_cache[rel]
    else:
        try:
            raw = abs_p.read_bytes()
            if len(raw) > 2_000_000:
                lines = None
            else:
                lines = raw.decode("utf-8", errors="replace").splitlines()
        except OSError:
            lines = None
        if _file_cache is not None:
            _file_cache[rel] = lines

    if not lines:
        return False, 0, 0, ""

    total = len(lines)
    leaf = str(qualname or "").split(".")[-1].strip()
    s_i = int(start_line or 0)
    e_i = int(end_line or s_i)
    if 1 <= s_i <= total and s_i <= e_i <= total:
        if not leaf:
            return True, s_i, e_i, "cbm_verified"
        lo = max(0, s_i - 2)
        hi = min(total, s_i + 3)
        window = "\n".join(lines[lo:hi])
        if re.search(rf"\b{re.escape(leaf)}\b", window):
            return True, s_i, e_i, "cbm_verified"

    # Line shifted on disk -> try local AST/symbol_reader exact resolution
    if leaf:
        try:
            from .symbol_reader import get_or_build_index, resolve_symbol

            idx = get_or_build_index(abs_p)
            hit, _ = resolve_symbol(idx, qualname)
            if hit is None:
                hit, _ = resolve_symbol(idx, leaf)
            if hit is not None and 1 <= hit.start_line <= hit.end_line <= total:
                return True, int(hit.start_line), int(hit.end_line), "ast_reverified"
        except Exception:
            pass
    return False, 0, 0, ""


def query_cbm_known_files(cwd: Path | str, *, limit: int = 2000) -> list[str]:
    """Return distinct indexed relative file paths from CBM SQLite (fast, no os.walk)."""
    found = find_cbm_db(cwd)
    if found is None:
        return []
    db_path, project = found
    root = Path(cwd).resolve()
    con = _open_ro(db_path)
    if con is None:
        return []
    out: list[str] = []
    seen: set[str] = set()
    try:
        rows = con.execute(
            """
            SELECT DISTINCT file_path
            FROM nodes
            WHERE project = ?
              AND file_path != ''
            LIMIT ?
            """,
            (project, max(1, int(limit))),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()

    root_str = str(root)
    for (fp,) in rows:
        fp_s = str(fp or "").replace("\\", "/").strip()
        if not fp_s or fp_s in seen or fp_s.startswith("/") or ".." in fp_s.split("/"):
            continue
        if any(m in fp_s for m in _BUILTIN_FILE_MARKERS):
            continue
        if os.path.isfile(os.path.join(root_str, fp_s)):
            seen.add(fp_s)
            out.append(fp_s)
    return out


def query_cbm_graph_advisory(
    cwd: Path | str,
    targets: Sequence[Mapping[str, Any]],
    *,
    max_edges: int = 4,
    max_neighbors: int = 8,
    max_chars: int = 300,
) -> dict[str, Any]:
    """Return bounded 1-hop Graphify-style advisory (CALLS/IMPORTS/TESTS/REFERENCES_FILE).

    Advisory only: callers must NOT promote neighbors into ``READ_NEXT``.
    """
    empty = {"edges": [], "neighbors": [], "impact_tests": 0, "rendered": ""}
    found = find_cbm_db(cwd)
    if found is None or not targets:
        return empty
    db_path, project = found
    root = Path(cwd).resolve()

    target_pairs: list[tuple[str, str]] = []
    target_files: set[str] = set()
    for t in targets[:4]:
        fp = str(t.get("path") or "").replace("\\", "/").strip()
        qn = str(t.get("qualname") or "").split(".")[-1].strip()
        if fp:
            target_files.add(fp)
            if qn:
                target_pairs.append((fp, qn))
    if not target_files:
        return empty

    con = _open_ro(db_path)
    if con is None:
        return empty

    edges_out: list[str] = []
    seen_edges: set[str] = set()
    neighbors: list[str] = []
    seen_neighbors: set[str] = set()
    test_files: set[str] = set()
    used_chars = 0

    real_cache: dict[str, bool] = {}

    def _real(fp: str) -> bool:
        val = real_cache.get(fp)
        if val is None:
            val = _is_real_repo_file(root, fp)
            real_cache[fp] = val
        return val

    try:
        sym_node_ids: list[int] = []
        for tfp, tname in target_pairs:
            n_rows = con.execute(
                "SELECT id FROM nodes WHERE project = ? AND file_path = ? AND name = ? LIMIT 8",
                (project, tfp, tname),
            ).fetchall()
            sym_node_ids.extend(int(r[0]) for r in n_rows)

        if sym_node_ids:
            id_ph = ",".join("?" for _ in sym_node_ids[:32])
            s_ids = sym_node_ids[:32]
            rows = con.execute(
                f"""
                SELECT e.type, n1.file_path, n1.name, n2.file_path, n2.name
                FROM edges e
                JOIN nodes n1 ON n1.id = e.source_id
                JOIN nodes n2 ON n2.id = e.target_id
                WHERE e.project = ?
                  AND e.type IN ('CALLS', 'TESTS', 'IMPORTS', 'REFERENCES_FILE')
                  AND e.source_id IN ({id_ph})
                  AND n1.file_path != n2.file_path
                LIMIT 36
                """,
                [project, *s_ids],
            ).fetchall()
            rows.extend(
                con.execute(
                    f"""
                    SELECT e.type, n1.file_path, n1.name, n2.file_path, n2.name
                    FROM edges e
                    JOIN nodes n1 ON n1.id = e.source_id
                    JOIN nodes n2 ON n2.id = e.target_id
                    WHERE e.project = ?
                      AND e.type IN ('CALLS', 'TESTS', 'IMPORTS', 'REFERENCES_FILE')
                      AND e.target_id IN ({id_ph})
                      AND n1.file_path != n2.file_path
                    LIMIT 36
                    """,
                    [project, *s_ids],
                ).fetchall()
            )
            for etype, fp1, nm1, fp2, nm2 in rows:
                p1 = str(fp1 or "").replace("\\", "/").strip()
                p2 = str(fp2 or "").replace("\\", "/").strip()
                if not p1 or not p2:
                    continue
                if not _real(p1) or not _real(p2):
                    continue
                if etype == "TESTS" or _is_test_rel(p1) or _is_test_rel(p2):
                    if _is_test_rel(p1):
                        test_files.add(p1)
                    if _is_test_rel(p2):
                        test_files.add(p2)
                    continue
                s_nm1 = _sanitize_advisory_ident(str(nm1 or ""))
                s_nm2 = _sanitize_advisory_ident(str(nm2 or ""))
                if not s_nm1 or not s_nm2:
                    continue
                if s_nm1.lower() in _ADVISORY_GENERIC_NAMES and s_nm2.lower() in _ADVISORY_GENERIC_NAMES:
                    continue
                f1_lbl = _sanitize_advisory_ident(Path(p1).name)
                f2_lbl = _sanitize_advisory_ident(Path(p2).name)
                if not f1_lbl or not f2_lbl:
                    continue
                arrow = "->" if etype == "CALLS" else f"-[{etype.lower()}]->"
                lbl = f"{f1_lbl}::{s_nm1} {arrow} {f2_lbl}::{s_nm2}"
                if lbl not in seen_edges and len(edges_out) < max_edges:
                    if used_chars + len(lbl) + 3 <= max_chars or not edges_out:
                        seen_edges.add(lbl)
                        edges_out.append(lbl)
                        used_chars += len(lbl) + 3
                other_fp = p2 if p1 in target_files else p1
                other_nm = s_nm2 if p1 in target_files else s_nm1
                if (
                    other_fp not in target_files
                    and other_nm.lower() not in _ADVISORY_GENERIC_NAMES
                    and len(neighbors) < max_neighbors
                ):
                    n_lbl = f"{_sanitize_advisory_ident(Path(other_fp).name)}::{other_nm}"
                    if n_lbl not in seen_neighbors:
                        seen_neighbors.add(n_lbl)
                        neighbors.append(n_lbl)

        if len(edges_out) < max_edges:
            fp_list = sorted(target_files)[:4]
            ph = ",".join("?" for _ in fp_list)
            f_node_ids = [
                int(r[0])
                for r in con.execute(
                    f"SELECT id FROM nodes WHERE project = ? AND file_path IN ({ph}) LIMIT 160",
                    [project, *fp_list],
                ).fetchall()
            ]
            if f_node_ids:
                fid_ph = ",".join("?" for _ in f_node_ids)
                f_rows = con.execute(
                    f"""
                    SELECT DISTINCT e.type, n1.file_path, n2.file_path
                    FROM edges e
                    JOIN nodes n1 ON n1.id = e.source_id
                    JOIN nodes n2 ON n2.id = e.target_id
                    WHERE e.project = ?
                      AND e.type IN ('IMPORTS', 'REFERENCES_FILE', 'TESTS')
                      AND e.source_id IN ({fid_ph})
                      AND n1.file_path != n2.file_path
                    LIMIT 24
                    """,
                    [project, *f_node_ids],
                ).fetchall()
                f_rows.extend(
                    con.execute(
                        f"""
                        SELECT DISTINCT e.type, n1.file_path, n2.file_path
                        FROM edges e
                        JOIN nodes n1 ON n1.id = e.source_id
                        JOIN nodes n2 ON n2.id = e.target_id
                        WHERE e.project = ?
                          AND e.type IN ('IMPORTS', 'REFERENCES_FILE', 'TESTS')
                          AND e.target_id IN ({fid_ph})
                          AND n1.file_path != n2.file_path
                        LIMIT 24
                        """,
                        [project, *f_node_ids],
                    ).fetchall()
                )
                for etype, fp1, fp2 in f_rows:
                    p1 = str(fp1 or "").replace("\\", "/").strip()
                    p2 = str(fp2 or "").replace("\\", "/").strip()
                    if not p1 or not p2 or not _real(p1) or not _real(p2):
                        continue
                    if etype == "TESTS" or _is_test_rel(p1) or _is_test_rel(p2):
                        if _is_test_rel(p1):
                            test_files.add(p1)
                        if _is_test_rel(p2):
                            test_files.add(p2)
                        continue
                    other_fp = p2 if p1 in target_files else p1
                    if other_fp not in target_files and len(neighbors) < max_neighbors:
                        n_lbl = _sanitize_advisory_ident(Path(other_fp).name)
                        if n_lbl and n_lbl not in seen_neighbors:
                            seen_neighbors.add(n_lbl)
                            neighbors.append(n_lbl)
                    if len(edges_out) < max_edges:
                        f1_lbl = _sanitize_advisory_ident(Path(p1).name)
                        f2_lbl = _sanitize_advisory_ident(Path(p2).name)
                        lbl = f"{f1_lbl} -[{etype.lower()}]-> {f2_lbl}"
                        if lbl not in seen_edges and (used_chars + len(lbl) + 3 <= max_chars or not edges_out):
                            seen_edges.add(lbl)
                            edges_out.append(lbl)
                            used_chars += len(lbl) + 3
    except sqlite3.Error:
        return empty
    finally:
        con.close()

    if not edges_out and not neighbors:
        return empty

    def _join_advisory(e_list: list[str], n_list: list[str]) -> str:
        segs: list[str] = []
        if e_list:
            segs.append("FLOW: " + "; ".join(e_list))
        if n_list:
            segs.append("NEIGHBORS: " + ", ".join(n_list))
        if test_files:
            segs.append(f"IMPACT_TESTS: {len(test_files)}")
        return " | ".join(segs)

    kept_edges = list(edges_out)
    kept_neighbors = list(neighbors[:max_neighbors])
    rendered = _join_advisory(kept_edges, kept_neighbors)
    while len(rendered) > max_chars and len(kept_neighbors) > 1:
        kept_neighbors.pop()
        rendered = _join_advisory(kept_edges, kept_neighbors)
    while len(rendered) > max_chars and len(kept_edges) > 1:
        kept_edges.pop()
        rendered = _join_advisory(kept_edges, kept_neighbors)
    if len(rendered) > max_chars and kept_neighbors:
        kept_neighbors = []
        rendered = _join_advisory(kept_edges, kept_neighbors)
    if len(rendered) > max_chars:
        rendered = _truncate_advisory_boundary(rendered, max_chars)
    return {
        "edges": kept_edges,
        "neighbors": kept_neighbors,
        "impact_tests": len(test_files),
        "rendered": rendered,
    }


_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])|([A-Z]+)([A-Z][a-z])")
_IDENT_PART_RE = re.compile(r"[a-z0-9]+")
_INFERRED_BOILERPLATE_NAMES = frozenset(
    {
        "__init__",
        "__repr__",
        "__str__",
        "__eq__",
        "__hash__",
        "__enter__",
        "__exit__",
        "log_message",
        "valid",
        "inner",
        "wrapper",
        "_utc_now_iso",
        "_now_iso",
    }
)
# Grammatical / conversational stopwords only (EN + ID).
# Domain/code terms are weighted adaptively per repo via CBM FTS5 BM25 + token_vectors.idf.
_INFERRED_STOPWORDS = frozenset(
    {
        # Common EN function & conversational words
        "the", "and", "for", "with", "from", "into", "onto", "about", "after", "before",
        "that", "this", "these", "those", "there", "here", "then", "than", "when", "where",
        "which", "what", "who", "whom", "whose", "why", "how", "are", "was", "were", "been",
        "being", "have", "has", "had", "does", "did", "doing", "will", "would", "shall",
        "should", "could", "might", "must", "can", "may", "not", "but", "yet", "nor", "all",
        "any", "both", "each", "few", "more", "most", "other", "some", "such", "only", "own",
        "same", "too", "very", "just", "also", "still", "already", "now", "today", "please",
        "thanks", "thank", "yes", "nah", "nope", "okay", "sure", "hello", "hey", "hi",
        "you", "your", "yours", "they", "them", "their", "our", "ours", "its", "his", "her",
        "she", "him", "next", "continue", "proceed", "done", "ready", "need", "want",
        "help", "make", "give", "take", "use", "using", "used", "keep", "stay", "look",
        "non", "per", "chat", "talk", "discuss", "discussion", "restart", "restarted",
        "start", "stop", "open", "close", "good", "best", "better", "new", "old",
        "first", "last", "check", "read", "write", "edit", "send", "move", "show",
        "list", "find", "work", "working", "task", "plan", "step", "steps", "status",
        "update", "review", "reviewer", "deepseek", "file", "files", "code", "repo",
        "project", "folder", "line", "lines", "test", "tests",
        # Common ID function & conversational words
        "yang", "dan", "atau", "dari", "untuk", "dengan", "pada", "dalam", "oleh", "jika",
        "bila", "kalau", "karena", "agar", "supaya", "sehingga", "namun", "tetapi", "tapi",
        "serta", "maka", "bahwa", "sebagai", "seperti", "antara", "tanpa", "melalui",
        "terhadap", "tentang", "selama", "sejak", "sampai", "hingga", "sebelum", "sesudah",
        "setelah", "ketika", "saat", "sementara", "meski", "walaupun", "sudah", "udah",
        "belum", "belom", "masih", "akan", "sedang", "telah", "pernah", "harus", "wajib",
        "perlu", "mesti", "boleh", "bisa", "dapat", "mau", "ingin", "tidak", "tak", "bukan",
        "jangan", "nggak", "enggak", "gak", "hanya", "cuma", "saja", "aja", "juga", "pun",
        "lagi", "pula", "sangat", "paling", "lebih", "kurang", "semua", "semuanya", "seluruh",
        "setiap", "tiap", "banyak", "beberapa", "satu", "dua", "tiga", "pertama", "kedua",
        "ini", "itu", "sini", "situ", "sana", "apa", "siapa", "mana", "dimana", "kapan",
        "kenapa", "mengapa", "bagaimana", "gimana", "berapa", "saya", "aku", "kamu", "anda",
        "kita", "kami", "mereka", "kalian", "nya", "lah", "kah", "dong", "deh", "nih", "kan",
        "kok", "sih", "iya", "oke", "halo", "hai", "tolong", "mohon", "silakan", "coba",
        "lanjut", "lanjutkan", "tetap", "pakai", "memakai", "sekarang", "nanti", "dulu",
        "lalu", "kemudian", "secara", "adalah", "ialah", "yaitu", "yakni", "ada", "jadi",
        "menjadi", "punya", "memiliki", "sama", "lain", "baru", "lama", "sendiri", "bersama",
        "baik", "benar", "salah", "susah", "bagian", "hasil", "tahu", "tau", "ingat",
        "pikir", "rasa", "kira", "bilang", "kata", "tanya", "jawab", "pesan", "kirim",
        "terima", "muat", "ulang", "balas", "dibalas", "diskusi", "bahas", "obrol",
        "rencana", "cek", "lihat", "baca", "tulis", "buat", "ubah", "ganti", "hapus",
        "tambah", "kode", "baris", "bantu", "suka",
    }
)
# Small fallback-only guard used ONLY when CBM DB lacks nodes_fts (legacy lexical fallback).
_LEGACY_LEXICAL_META_STOPWORDS = frozenset(
    {
        "commit", "baseline", "working", "tree", "readonly", "read_only", "branch",
        "dirty", "clean", "existing", "current", "actual", "design", "prompt",
        "output", "input", "konteks", "rancangan", "merancang", "analisis", "fitur",
    }
)
_FTS5_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_]+$")
_HEX_HASH_RE = re.compile(r"^[0-9a-f]{6,}$")
_HYBRID_EDGE_WEIGHTS: dict[str, float] = {
    "CALLS": 1.0,
    "IMPORTS": 1.2,
    "FILE_CHANGES_WITH": 1.0,
    "CONFIGURES": 0.9,
    "SEMANTICALLY_RELATED": 0.8,
    "SIMILAR_TO": 0.5,
}


def _truncate_advisory_boundary(text: str, max_chars: int) -> str:
    """Truncate *text* to <= *max_chars* on a token/separator boundary (never mid-token)."""
    if len(text) <= max_chars:
        return text
    limit = max(16, int(max_chars) - 1)
    head = text[:limit]
    best = -1
    for sep in (" | ", "; ", ", ", " "):
        idx = head.rfind(sep)
        if idx >= 16 and idx > best:
            best = idx
    if best >= 16:
        cut = head[:best].rstrip(" ,;|:-")
        if cut:
            return cut + "…"
    return head.rstrip(" ,;|:-") + "…"


def _split_cbm_ident_tokens(text: str) -> list[str]:
    """Split camelCase / snake_case / path text into lowercase identifier tokens."""
    if not text:
        return []
    spaced = _CAMEL_BOUNDARY_RE.sub(r"\1\3 \2\4", str(text))
    return _IDENT_PART_RE.findall(spaced.lower())


def _db_file_fingerprint(db_path: Path) -> tuple[int, int, int, int]:
    """Return ``(mtime_ns, size, wal_mtime_ns, wal_size)`` for cache invalidation."""
    try:
        st = db_path.stat()
        m1, s1 = int(st.st_mtime_ns), int(st.st_size)
    except OSError:
        return (0, 0, 0, 0)
    wal = db_path.with_name(db_path.name + "-wal")
    try:
        wst = wal.stat()
        m2, s2 = int(wst.st_mtime_ns), int(wst.st_size)
    except OSError:
        m2, s2 = 0, 0
    return (m1, s1, m2, s2)


def _mean_cache_file() -> Path | None:
    try:
        from . import cbm_index

        return cbm_index.resolve_cbm_index_data_dir() / "cbm_hybrid_mean_cache.json"
    except Exception:
        return None


def _validate_hybrid_mean_vec(vec: Any) -> list[float] | None:
    if not isinstance(vec, list) or len(vec) != _HYBRID_VEC_DIM:
        return None
    out: list[float] = []
    for x in vec:
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            return None
        fx = float(x)
        if not math.isfinite(fx):
            return None
        out.append(fx)
    return out


def _validate_hybrid_caps(caps: Any) -> dict[str, Any] | None:
    if not isinstance(caps, dict):
        return None
    fts5 = caps.get("fts5")
    has_nv = caps.get("node_vectors")
    has_tv = caps.get("token_vectors")
    if not (isinstance(fts5, bool) and isinstance(has_nv, bool) and isinstance(has_tv, bool)):
        return None
    vbytes_raw = caps.get("vector_bytes", 0)
    if isinstance(vbytes_raw, bool) or not isinstance(vbytes_raw, int) or vbytes_raw < 0:
        return None
    node_mean: list[float] | None = None
    tok_mean: list[float] | None = None
    if has_nv:
        node_mean = _validate_hybrid_mean_vec(caps.get("node_mean"))
        if node_mean is None:
            return None
    elif caps.get("node_mean") is not None:
        return None
    if has_tv:
        tok_mean = _validate_hybrid_mean_vec(caps.get("token_mean"))
        if tok_mean is None:
            return None
    elif caps.get("token_mean") is not None:
        return None
    return {
        "fts5": fts5,
        "node_vectors": has_nv,
        "token_vectors": has_tv,
        "vector_bytes": vbytes_raw,
        "node_mean": node_mean,
        "token_mean": tok_mean,
    }


def _load_disk_mean_cache(cache_key: str, fp: tuple[int, int, int, int]) -> dict[str, Any] | None:
    cpath = _mean_cache_file()
    if cpath is None or not cpath.is_file():
        return None
    try:
        raw = json.loads(cpath.read_text(encoding="utf-8", errors="replace"))
        if not isinstance(raw, dict):
            return None
        entry = raw.get(cache_key)
        if not isinstance(entry, dict):
            return None
        if tuple(entry.get("fp") or ()) != fp:
            return None
        return _validate_hybrid_caps(entry.get("caps"))
    except Exception:
        return None
def _save_disk_mean_cache(cache_key: str, fp: tuple[int, int, int, int], caps: dict[str, Any]) -> None:
    cpath = _mean_cache_file()
    if cpath is None:
        return
    try:
        cpath.parent.mkdir(parents=True, exist_ok=True)
        existing: dict[str, Any] = {}
        if cpath.is_file():
            try:
                raw = json.loads(cpath.read_text(encoding="utf-8", errors="replace"))
                if isinstance(raw, dict):
                    existing = raw
            except Exception:
                existing = {}
        existing[cache_key] = {"fp": list(fp), "caps": caps, "ts": time.time()}
        if len(existing) > 12:
            keys_sorted = sorted(
                existing.keys(),
                key=lambda k: float((existing.get(k) or {}).get("ts") or 0.0),
            )
            for old_k in keys_sorted[:-12]:
                existing.pop(old_k, None)
        tmp = cpath.parent / f".cbm_mean.{os.getpid()}.{time.time_ns()}.tmp"
        try:
            tmp.write_text(json.dumps(existing, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, cpath)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
    except Exception:
        pass


def _compute_mean_i8(blobs: Sequence[bytes]) -> list[float] | None:
    """Compute corpus mean over 768-dim signed int8 BLOBs (numpy fast-path or stdlib fallback)."""
    valid = [b for b in blobs if isinstance(b, (bytes, bytearray)) and len(b) == _HYBRID_VEC_DIM]
    if not valid:
        return None
    if len(valid) > 6000:
        step = max(1, len(valid) // 2048)
        valid = valid[::step]
    try:
        import numpy as np  # optional speedup only

        arr = np.frombuffer(b"".join(valid), dtype=np.int8).reshape(-1, _HYBRID_VEC_DIM)
        return [round(float(x), 4) for x in arr.mean(axis=0).tolist()]
    except Exception:
        pass
    vecs = [_HYBRID_UNPACK_I8(b) for b in valid]
    n = float(len(vecs))
    return [round(s / n, 4) for s in map(sum, zip(*vecs))]


def probe_cbm_hybrid_capabilities(
    db_path: Path,
    project: str,
    con: sqlite3.Connection,
) -> dict[str, Any]:
    """Probe CBM SQLite schema for FTS5 + 768-byte int8 vectors and cache corpus means."""
    fp = _db_file_fingerprint(db_path)
    cache_key = hashlib.sha256(f"{_norm_path_key(db_path)}|{project}".encode("utf-8", errors="replace")).hexdigest()[:24]
    mem = _HYBRID_CAP_CACHE.get(cache_key)
    if mem is not None and mem[0] == fp:
        return mem[1]

    disk_caps = _load_disk_mean_cache(cache_key, fp)
    if disk_caps is not None:
        _HYBRID_CAP_CACHE[cache_key] = (fp, disk_caps)
        return disk_caps

    caps: dict[str, Any] = {
        "fts5": False,
        "node_vectors": False,
        "token_vectors": False,
        "vector_bytes": 0,
        "node_mean": None,
        "token_mean": None,
    }
    try:
        tbls = {
            str(name): str(sql or "")
            for name, sql in con.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        fts_sql = tbls.get("nodes_fts", "").lower()
        if "fts5" in fts_sql and all(
            col in fts_sql for col in ("name", "qualified_name", "label", "file_path", "body")
        ):
            caps["fts5"] = True

        has_nv_tbl = "node_vectors" in tbls
        has_tv_tbl = "token_vectors" in tbls
        if has_nv_tbl and has_tv_tbl:
            nv_sample = con.execute(
                "SELECT vector FROM node_vectors WHERE project = ? LIMIT 1", (project,)
            ).fetchone()
            tv_sample = con.execute(
                "SELECT vector, idf FROM token_vectors WHERE project = ? LIMIT 1", (project,)
            ).fetchone()
            if (
                nv_sample
                and tv_sample
                and isinstance(nv_sample[0], (bytes, bytearray))
                and isinstance(tv_sample[0], (bytes, bytearray))
                and len(nv_sample[0]) == _HYBRID_VEC_DIM
                and len(tv_sample[0]) == _HYBRID_VEC_DIM
            ):
                nv_blobs = [
                    r[0]
                    for r in con.execute(
                        "SELECT vector FROM node_vectors WHERE project = ?", (project,)
                    ).fetchall()
                ]
                tv_blobs = [
                    r[0]
                    for r in con.execute(
                        "SELECT vector FROM token_vectors WHERE project = ?", (project,)
                    ).fetchall()
                ]
                node_mean = _compute_mean_i8(nv_blobs)
                token_mean = _compute_mean_i8(tv_blobs)
                if node_mean is not None and token_mean is not None:
                    caps["node_vectors"] = True
                    caps["token_vectors"] = True
                    caps["vector_bytes"] = _HYBRID_VEC_DIM
                    caps["node_mean"] = node_mean
                    caps["token_mean"] = token_mean
    except sqlite3.Error:
        pass

    _HYBRID_CAP_CACHE[cache_key] = (fp, caps)
    if fp != (0, 0, 0, 0):
        _save_disk_mean_cache(cache_key, fp, caps)
    return caps


def _extract_inferred_token_tf(
    terms: Sequence[str],
    prompt_text: str = "",
) -> tuple[list[str], Counter[str]]:
    """Extract sanitized lowercase tokens + TF counts, excluding grammatical stopwords and hashes."""
    blocked = _ADVISORY_GENERIC_NAMES | _INFERRED_STOPWORDS
    tf: Counter[str] = Counter()
    order: list[str] = []

    def _push_raw(raw_item: str) -> None:
        raw_s = str(raw_item or "").strip()
        if not raw_s:
            return
        parts = _split_cbm_ident_tokens(raw_s)
        low_raw = raw_s.lower()
        if _FTS5_SAFE_TOKEN_RE.match(low_raw) and low_raw not in parts:
            parts = [low_raw] + parts
        for p in parts:
            if len(p) < 3 or p in blocked:
                continue
            if not _FTS5_SAFE_TOKEN_RE.match(p):
                continue
            if p.isdigit() or (_HEX_HASH_RE.match(p) and any(ch.isdigit() for ch in p)):
                continue
            if p not in tf:
                order.append(p)
            tf[p] += 1

    if prompt_text:
        for rt in re.findall(r"[A-Za-z0-9_]+", prompt_text):
            _push_raw(rt)
    for raw_t in terms:
        _push_raw(str(raw_t or ""))
    return order, tf


def _query_cbm_inferred_hybrid(
    root: Path,
    project: str,
    con: sqlite3.Connection,
    caps: dict[str, Any],
    order: list[str],
    tf: Counter[str],
    *,
    limit: int,
    min_matched_terms: int,
    telemetry: dict[str, Any],
) -> list[dict[str, Any]]:
    """Tier-1 Hybrid retrieval: Weighted FTS5 BM25 + IDF-centered CBM vectors + Graph Coherence + Abstention."""
    t_fts0 = time.perf_counter()
    cand_toks = order[:300]
    has_vecs = bool(caps.get("node_vectors") and caps.get("token_vectors"))
    node_mean: list[float] | None = caps.get("node_mean") if has_vecs else None
    tok_mean: list[float] | None = caps.get("token_mean") if has_vecs else None

    tv_map: dict[str, tuple[int, tuple[int, ...]]] = {}
    unknown_ratio = 0.0
    if has_vecs and cand_toks:
        try:
            ph = ",".join("?" for _ in cand_toks)
            tv_rows = con.execute(
                f"SELECT token, idf, vector FROM token_vectors WHERE project = ? AND token IN ({ph})",
                [project, *cand_toks],
            ).fetchall()
            for tok, idf_val, blob in tv_rows:
                if isinstance(blob, (bytes, bytearray)) and len(blob) == _HYBRID_VEC_DIM:
                    tv_map[str(tok)] = (int(idf_val or 0), _HYBRID_UNPACK_I8(blob))
        except sqlite3.Error:
            tv_map = {}
            has_vecs = False
        unknown_ratio = round(1.0 - (len(tv_map) / max(1, len(cand_toks))), 4)

    def _tok_weight(t: str) -> float:
        if t not in tv_map:
            return 1.0
        eff_idf = min(tv_map[t][0], 6000) / 1000.0
        return (1.0 + 0.5 * math.log(max(1, tf[t]))) * max(0.2, eff_idf)

    if tv_map:
        order_idx = {t: i for i, t in enumerate(order)}
        known_good = [t for t in tv_map if tv_map[t][0] >= 1200]
        if not known_good:
            known_good = list(tv_map.keys())
        selected = sorted(known_good, key=lambda t: (-_tok_weight(t), order_idx.get(t, 9999)))[:64]
    else:
        selected = cand_toks[:40]

    safe_fts = [f'"{t}"' for t in selected if _FTS5_SAFE_TOKEN_RE.match(t)]
    telemetry["query_terms_count"] = len(safe_fts)
    telemetry["unknown_token_ratio"] = unknown_ratio
    if not safe_fts:
        telemetry["abstained"] = True
        telemetry["abstain_reason"] = "no_query_tokens"
        telemetry["mode"] = "abstained"
        return []

    fts_q = " OR ".join(safe_fts)
    # Column order in nodes_fts: (name, qualified_name, label, file_path, body)
    # Weights strictly enforce name > qualified_name > file_path > label > body
    # Exclude obvious test paths in SQL + use generous LIMIT 360 so test-heavy
    # repos cannot starve the 60-item non-test candidate pool.
    try:
        fts_rows = con.execute(
            """
            SELECT n.id, n.name, n.qualified_name, n.label, n.file_path, n.start_line, n.end_line,
                   bm25(nodes_fts, 4.0, 3.0, 1.2, 2.5, 1.0) AS rank
            FROM nodes_fts
            JOIN nodes n ON n.id = nodes_fts.rowid
            WHERE nodes_fts MATCH ?
              AND n.project = ?
              AND n.label IN ('Function', 'Method', 'Class', 'Route')
              AND n.file_path != ''
              AND lower(n.file_path) NOT LIKE 'tests/%'
              AND lower(n.file_path) NOT LIKE '%/tests/%'
              AND lower(n.file_path) NOT LIKE 'test_%'
              AND lower(n.file_path) NOT LIKE '%/test_%'
            ORDER BY rank ASC
            LIMIT 360
            """,
            (fts_q, project),
        ).fetchall()
    except sqlite3.Error:
        telemetry["fts_error"] = True
        return []
    telemetry["fts_ms"] = round((time.perf_counter() - t_fts0) * 1000.0, 2)

    pool: list[dict[str, Any]] = []
    for nid, nm, qn, lbl, fp, s_ln, e_ln, rank in fts_rows:
        fp_s = str(fp or "").replace("\\", "/").strip()
        nm_s = str(nm or "").strip()
        if not fp_s or not nm_s or _is_test_rel(fp_s):
            continue
        nm_low = nm_s.lower()
        if nm_low in _ADVISORY_GENERIC_NAMES or nm_low in _INFERRED_BOILERPLATE_NAMES:
            continue
        if nm_low.startswith("__") and nm_low.endswith("__"):
            continue
        if not _is_real_repo_file(root, fp_s):
            continue
        short_q = _short_qualname(project, fp_s, str(qn or ""), nm_s)
        if short_q.count(".") >= 2:
            continue
        pool.append(
            {
                "id": int(nid),
                "name": nm_s,
                "qualname": short_q,
                "label": str(lbl or ""),
                "path": fp_s,
                "start_line": int(s_ln or 0),
                "end_line": int(e_ln or s_ln or 0),
                "bm25": max(0.0, -float(rank or 0.0)),
            }
        )
        if len(pool) >= 60:
            break

    telemetry["fts_hits"] = len(pool)
    if not pool:
        if not has_vecs:
            telemetry["unknown_token_ratio"] = 1.0
        telemetry["abstained"] = True
        telemetry["abstain_reason"] = "no_fts_matches"
        telemetry["mode"] = "abstained"
        return []

    t_vec0 = time.perf_counter()
    vec_scores: dict[int, float] = {}
    if (
        has_vecs
        and isinstance(node_mean, list)
        and isinstance(tok_mean, list)
        and len(node_mean) == _HYBRID_VEC_DIM
        and len(tok_mean) == _HYBRID_VEC_DIM
        and tv_map
    ):
        try:
            q_vec = [0.0] * _HYBRID_VEC_DIM
            w_sum = 0.0
            for t in selected:
                if t in tv_map:
                    _, vec = tv_map[t]
                    w = _tok_weight(t)
                    for i in range(_HYBRID_VEC_DIM):
                        q_vec[i] += w * (vec[i] - tok_mean[i])
                    w_sum += w
            q_norm = math.sqrt(sum(x * x for x in q_vec)) if w_sum > 0.0 else 0.0
            if q_norm > 1e-9:
                cids = [c["id"] for c in pool]
                cph = ",".join("?" for _ in cids)
                nv_rows = con.execute(
                    f"SELECT node_id, vector FROM node_vectors WHERE project = ? AND node_id IN ({cph})",
                    [project, *cids],
                ).fetchall()
                for nid, blob in nv_rows:
                    if isinstance(blob, (bytes, bytearray)) and len(blob) == _HYBRID_VEC_DIM:
                        nv = _HYBRID_UNPACK_I8(blob)
                        dot = 0.0
                        nn = 0.0
                        for i in range(_HYBRID_VEC_DIM):
                            dv = nv[i] - node_mean[i]
                            dot += q_vec[i] * dv
                            nn += dv * dv
                        vec_scores[int(nid)] = dot / (q_norm * math.sqrt(nn)) if nn > 1e-9 else 0.0
        except (sqlite3.Error, ValueError, TypeError, IndexError):
            vec_scores = {}
    telemetry["vec_reranked"] = len(vec_scores)
    telemetry["vec_ms"] = round((time.perf_counter() - t_vec0) * 1000.0, 2)

    t_g0 = time.perf_counter()
    cand_files = list({c["path"] for c in pool})
    cids = [c["id"] for c in pool]
    cid_set = set(cids)
    file_coh: dict[str, float] = {fp: 0.0 for fp in cand_files}
    node_coh: dict[int, float] = {cid: 0.0 for cid in cids}
    edge_count = 0
    if len(cand_files) >= 2:
        fph = ",".join("?" for _ in cand_files)
        try:
            erows = con.execute(
                f"""
                SELECT n1.file_path, n2.file_path, e.source_id, e.target_id, e.type
                FROM edges e
                JOIN nodes n1 ON n1.id = e.source_id
                JOIN nodes n2 ON n2.id = e.target_id
                WHERE e.project = ?
                  AND e.type IN ('CALLS', 'IMPORTS', 'SEMANTICALLY_RELATED', 'SIMILAR_TO', 'FILE_CHANGES_WITH', 'CONFIGURES')
                  AND n1.file_path IN ({fph})
                  AND n2.file_path IN ({fph})
                  AND n1.file_path != n2.file_path
                LIMIT 400
                """,
                [project, *cand_files, *cand_files],
            ).fetchall()
            seen_pair: set[tuple[str, str, str]] = set()
            for fp1, fp2, s_id, t_id, et in erows:
                p1 = str(fp1 or "").replace("\\", "/")
                p2 = str(fp2 or "").replace("\\", "/")
                et_s = str(et or "")
                pair = (min(p1, p2), max(p1, p2), et_s)
                if pair in seen_pair:
                    continue
                seen_pair.add(pair)
                w = _HYBRID_EDGE_WEIGHTS.get(et_s, 0.5)
                file_coh[p1] = file_coh.get(p1, 0.0) + w
                file_coh[p2] = file_coh.get(p2, 0.0) + w
                if int(s_id) in cid_set and int(t_id) in cid_set:
                    node_coh[int(s_id)] = node_coh.get(int(s_id), 0.0) + w * 1.5
                    node_coh[int(t_id)] = node_coh.get(int(t_id), 0.0) + w * 1.5
                edge_count += 1
        except sqlite3.Error:
            pass
    telemetry["graph_edges"] = edge_count
    telemetry["graph_ms"] = round((time.perf_counter() - t_g0) * 1000.0, 2)

    k_rrf = 30.0
    bm25_rank = {c["id"]: idx + 1 for idx, c in enumerate(pool)}
    pos_vec = sorted([(nid, sc) for nid, sc in vec_scores.items() if sc > 0.0], key=lambda kv: -kv[1])
    vec_rank = {nid: idx + 1 for idx, (nid, _) in enumerate(pos_vec)}
    neutral_vec_rank = (len(pos_vec) + 1) / 2.0 if pos_vec else 30.0

    comb_g = {c["id"]: node_coh.get(c["id"], 0.0) * 1.5 + file_coh.get(c["path"], 0.0) * 0.7 for c in pool}
    g_sorted = sorted([(cid, sc) for cid, sc in comb_g.items() if sc > 0.0], key=lambda kv: -kv[1])
    g_rank = {nid: idx + 1 for idx, (nid, _) in enumerate(g_sorted)}

    sel_set = set(selected)
    for c in pool:
        cid = c["id"]
        r_bm25 = 1.2 / (k_rrf + bm25_rank[cid])
        if cid in vec_scores:
            r_vec = (1.0 / (k_rrf + vec_rank[cid])) if cid in vec_rank else 0.0
        elif vec_scores:
            r_vec = 1.0 / (k_rrf + neutral_vec_rank)
        else:
            r_vec = 0.0
        r_graph = (0.65 / (k_rrf + g_rank[cid])) if cid in g_rank else 0.0
        name_toks = set(_split_cbm_ident_tokens(c["name"]))
        ns_toks = name_toks | set(_split_cbm_ident_tokens(Path(c["path"]).stem))
        c["ns_hits"] = len(ns_toks & sel_set)
        c["vcos"] = vec_scores.get(cid)
        c["g_coh"] = comb_g.get(cid, 0.0)
        rrf_val = r_bm25 + r_vec + r_graph
        span_lines = max(0, int(c["end_line"] or 0) - int(c["start_line"] or 0) + 1)
        if c["name"].startswith("_") and 0 < span_lines <= 10:
            rrf_val *= 0.85
        c["rrf"] = rrf_val

    pool.sort(key=lambda x: (-float(x["rrf"]), -float(x["bm25"]), x["path"], x["start_line"]))

    unique_files: list[dict[str, Any]] = []
    seen_files: set[str] = set()
    for c in pool:
        if c["path"] in seen_files:
            continue
        seen_files.add(c["path"])
        unique_files.append(c)

    top1 = unique_files[0]
    top2 = unique_files[1] if len(unique_files) >= 2 else None
    med_rrf = float(unique_files[len(unique_files) // 2]["rrf"]) if len(unique_files) >= 3 else 0.0
    top1_rrf = float(top1["rrf"])
    margin_med = round((top1_rrf - med_rrf) / top1_rrf, 4) if top1_rrf > 0.0 else 0.0
    connected_files = sum(1 for c in unique_files if float(c["g_coh"]) > 0.0)

    telemetry["top_score"] = round(top1_rrf, 4)
    telemetry["second_score"] = round(float(top2["rrf"]), 4) if top2 else 0.0
    telemetry["margin"] = margin_med
    telemetry["cluster_size"] = connected_files
    telemetry["top_ns_hits"] = int(top1["ns_hits"])
    telemetry["top_vcos"] = round(float(top1["vcos"]), 4) if top1["vcos"] is not None else None
    telemetry["top_g_coh"] = round(float(top1["g_coh"]), 2)
    telemetry["tier1_hints"] = [
        {
            "path": c["path"],
            "qualname": c["qualname"],
            "start_line": int(c["start_line"] or 0),
            "end_line": int(c["end_line"] or 0),
        }
        for c in unique_files[:8]
    ]

    req_terms = max(1, int(min_matched_terms))
    top_ns = int(top1["ns_hits"])
    top_g = float(top1["g_coh"])
    top_vcos = top1["vcos"]

    confident = False
    abstain_reason = "weak_margin_and_no_anchor"
    if top_ns >= req_terms and (len(unique_files) <= 2 or margin_med >= 0.12 or top_g >= 2.0):
        confident = True
    elif (
        len(selected) >= 2
        and top_g >= 2.0
        and (top_vcos is None or float(top_vcos) >= 0.15)
        and margin_med >= 0.15
    ):
        confident = True
    elif len(unique_files) <= 2 and top_ns >= 1 and (top_vcos is None or float(top_vcos) >= 0.15):
        confident = True
    else:
        if top_ns == 0 and top_g <= 0.0:
            abstain_reason = "orphan_no_name_match"
        elif margin_med < 0.12 and len(unique_files) >= 3:
            abstain_reason = "flat_score_margin"
        elif top_ns < req_terms:
            abstain_reason = "insufficient_term_match"

    if not confident:
        telemetry["abstained"] = True
        telemetry["abstain_reason"] = abstain_reason
        telemetry["mode"] = "abstained"
        return []
    t_disk0 = time.perf_counter()
    file_cache: dict[str, list[str] | None] = {}
    out: list[dict[str, Any]] = []
    mode_tag = "hybrid_fts_vec_graph" if vec_scores else "hybrid_fts_graph"
    for idx, item in enumerate(unique_files):
        if len(out) >= max(1, int(limit)):
            break
        if idx > 0:
            v_ok = item["vcos"] is None or float(item["vcos"]) > 0.0
            if int(item["ns_hits"]) == 0 and float(item["g_coh"]) <= 0.0 and not v_ok:
                continue
            if float(item["rrf"]) < top1_rrf * 0.55 and int(item["ns_hits"]) == 0:
                continue
        ok_disk, v_start, v_end, _ = verify_cbm_symbol_on_disk(
            root,
            item["path"],
            item["qualname"],
            int(item["start_line"] or 0),
            int(item["end_line"] or item["start_line"] or 0),
            _file_cache=file_cache,
        )
        if not ok_disk:
            continue
        out.append(
            {
                "path": item["path"],
                "qualname": item["qualname"],
                "name": item["name"],
                "label": item["label"],
                "start_line": v_start,
                "end_line": v_end,
                "score": round(float(item["rrf"]) * 1000.0, 2),
                "confidence": "INFERRED",
                "via": f"cbm_{mode_tag}",
            }
        )
    telemetry["disk_ms"] = round((time.perf_counter() - t_disk0) * 1000.0, 2)
    telemetry["abstained"] = not bool(out)
    telemetry["abstain_reason"] = "" if out else "disk_verify_empty"
    telemetry["mode"] = mode_tag if out else "abstained"
    return out


def _query_cbm_inferred_lexical_fallback(
    root: Path,
    project: str,
    con: sqlite3.Connection,
    order: list[str],
    *,
    limit: int,
    min_matched_terms: int,
    telemetry: dict[str, Any],
) -> list[dict[str, Any]]:
    """Legacy fallback when CBM DB lacks ``nodes_fts`` (older schema or minimal test DB)."""
    clean_terms = [t for t in order if t not in _LEGACY_LEXICAL_META_STOPWORDS]
    telemetry["query_terms_count"] = len(clean_terms)
    telemetry["mode"] = "lexical_fallback"
    if not clean_terms:
        telemetry["abstained"] = True
        telemetry["abstain_reason"] = "no_query_tokens"
        return []
    try:
        rows = con.execute(
            """
            SELECT n.name, n.qualified_name, n.label, n.file_path, n.start_line, n.end_line,
                   COUNT(e.id) AS deg
            FROM nodes n
            LEFT JOIN edges e ON (e.source_id = n.id OR e.target_id = n.id)
                             AND e.type IN ('CALLS', 'IMPORTS', 'TESTS')
            WHERE n.project = ?
              AND n.label IN ('Function', 'Method', 'Class', 'Route')
              AND n.file_path != ''
            GROUP BY n.id
            ORDER BY deg DESC
            LIMIT 450
            """,
            (project,),
        ).fetchall()
    except sqlite3.Error:
        return []

    scored: list[tuple[float, dict[str, Any]]] = []
    file_cache: dict[str, list[str] | None] = {}
    for name, qn, label, fp, s_ln, e_ln, deg in rows:
        fp_s = str(fp or "").replace("\\", "/").strip()
        nm = str(name or "").strip()
        if not fp_s or not nm or _is_test_rel(fp_s):
            continue
        nm_low = nm.lower()
        if nm_low in _ADVISORY_GENERIC_NAMES or nm_low in _INFERRED_BOILERPLATE_NAMES:
            continue
        if nm_low.startswith("__") and nm_low.endswith("__"):
            continue
        if not _is_real_repo_file(root, fp_s):
            continue
        short_q = _short_qualname(project, fp_s, str(qn or ""), nm)
        if short_q.count(".") >= 2:
            continue

        nm_toks = set(_split_cbm_ident_tokens(nm))
        stem_toks = set(_split_cbm_ident_tokens(Path(fp_s).stem))
        path_toks = set(_split_cbm_ident_tokens(fp_s))

        tok_score = 0.0
        exact_hit = False
        matched_terms: set[str] = set()
        name_or_stem_terms: set[str] = set()
        for t in clean_terms[:96]:
            if t == nm_low and len(t) >= 4:
                tok_score += 16.0
                matched_terms.add(t)
                exact_hit = True
                name_or_stem_terms.add(t)
            elif t in nm_toks:
                tok_score += 8.0
                matched_terms.add(t)
                name_or_stem_terms.add(t)
            if t in stem_toks:
                tok_score += 12.0
                matched_terms.add(t)
                name_or_stem_terms.add(t)
            elif t in path_toks:
                tok_score += 4.0
                matched_terms.add(t)

        req_terms = max(1, int(min_matched_terms))
        has_specific_single = req_terms <= 1 and any(len(t) >= 4 for t in name_or_stem_terms)
        if len(matched_terms) < req_terms:
            continue
        if not (exact_hit or len(matched_terms) >= max(2, req_terms) or has_specific_single):
            continue

        hub_bonus = min(3.0, float(deg or 0) * 0.4)
        ok_disk, v_start, v_end, _ = verify_cbm_symbol_on_disk(
            root,
            fp_s,
            short_q,
            int(s_ln or 0),
            int(e_ln or s_ln or 0),
            _file_cache=file_cache,
        )
        if not ok_disk:
            continue
        scored.append(
            (
                tok_score + hub_bonus,
                {
                    "path": fp_s,
                    "qualname": short_q,
                    "name": nm,
                    "label": str(label or ""),
                    "start_line": v_start,
                    "end_line": v_end,
                    "score": round(tok_score + hub_bonus, 2),
                    "confidence": "INFERRED",
                    "via": "cbm_hub_inferred",
                },
            )
        )

    scored.sort(key=lambda pair: (-pair[0], pair[1]["path"], pair[1]["start_line"]))
    out: list[dict[str, Any]] = []
    seen_files: set[str] = set()
    seen_stem_terms: set[str] = set()
    clean_term_set = set(clean_terms[:96])
    for _, item in scored:
        if item["path"] in seen_files:
            continue
        stem_toks = set(_split_cbm_ident_tokens(Path(item["path"]).stem))
        matched_stem = stem_toks & clean_term_set
        if matched_stem & seen_stem_terms:
            continue
        seen_files.add(item["path"])
        seen_stem_terms.update(matched_stem)
        out.append(item)
        if len(out) >= max(1, int(limit)):
            break
    telemetry["abstained"] = not bool(out)
    telemetry["abstain_reason"] = "" if out else "lexical_no_match"
    return out


def query_cbm_inferred_candidates(
    cwd: Path | str,
    terms: Sequence[str],
    *,
    limit: int = 3,
    min_matched_terms: int = 1,
    prompt_text: str = "",
    telemetry_out: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Rank vague-prompt candidates via CBM Tier-1 Hybrid (FTS5 BM25 + vectors + graph) or lexical fallback."""
    t_total = time.perf_counter()
    telem: dict[str, Any] = {
        "mode": "empty",
        "capabilities": {},
        "query_terms_count": 0,
        "fts_hits": 0,
        "vec_reranked": 0,
        "graph_edges": 0,
        "top_score": 0.0,
        "second_score": 0.0,
        "margin": 0.0,
        "unknown_token_ratio": 0.0,
        "cluster_size": 0,
        "abstained": False,
        "abstain_reason": "",
        "latency_ms": 0.0,
    }
    try:
        found = find_cbm_db(cwd)
        if found is None:
            telem["abstain_reason"] = "no_cbm_db"
            return []
        order, tf = _extract_inferred_token_tf(terms, prompt_text=prompt_text)
        if not order:
            telem["abstained"] = True
            telem["abstain_reason"] = "no_query_tokens"
            telem["mode"] = "abstained"
            return []

        db_path, project = found
        root = Path(cwd).resolve()
        con = _open_ro(db_path)
        if con is None:
            telem["abstain_reason"] = "db_open_failed"
            return []
        try:
            t_probe = time.perf_counter()
            caps = probe_cbm_hybrid_capabilities(db_path, project, con)
            telem["probe_ms"] = round((time.perf_counter() - t_probe) * 1000.0, 2)
            telem["capabilities"] = {
                "fts5": bool(caps.get("fts5")),
                "node_vectors": bool(caps.get("node_vectors")),
                "token_vectors": bool(caps.get("token_vectors")),
                "vector_bytes": int(caps.get("vector_bytes") or 0),
            }
            if caps.get("fts5"):
                out = _query_cbm_inferred_hybrid(
                    root,
                    project,
                    con,
                    caps,
                    order,
                    tf,
                    limit=limit,
                    min_matched_terms=min_matched_terms,
                    telemetry=telem,
                )
                if not telem.get("fts_error"):
                    return out
            return _query_cbm_inferred_lexical_fallback(
                root,
                project,
                con,
                order,
                limit=limit,
                min_matched_terms=min_matched_terms,
                telemetry=telem,
            )
        finally:
            con.close()
    finally:
        telem["latency_ms"] = round((time.perf_counter() - t_total) * 1000.0, 2)
        if telemetry_out is not None:
            telemetry_out.clear()
            telemetry_out.update(telem)


def resolve_cbm_snippet_range(
    cwd: Path | str | None,
    *,
    qualified_name: str = "",
    project_hint: str = "",
) -> tuple[Path, int, int] | None:
    """Resolve ``(abs_path, start_line, end_line)`` for a CBM ``qualified_name``."""
    qn = str(qualified_name or "").strip()
    if not qn:
        return None
    found = find_cbm_db(cwd) if cwd else None
    candidates: list[tuple[Path, str]] = []
    if found is not None:
        candidates.append(found)
    elif project_hint:
        for base in _cbm_candidate_dirs():
            p = base / f"{project_hint}.db"
            if p.is_file():
                candidates.append((p, project_hint))
    for db_path, proj in candidates:
        con = _open_ro(db_path)
        if con is None:
            continue
        try:
            proj_row = con.execute("SELECT root_path FROM projects WHERE name = ?", (proj,)).fetchone()
            root = Path(str(proj_row[0])).resolve() if proj_row and proj_row[0] else (Path(cwd).resolve() if cwd else None)
            if root is None:
                continue
            row = con.execute(
                "SELECT file_path, start_line, end_line FROM nodes WHERE project = ? AND qualified_name = ? LIMIT 1",
                (proj, qn),
            ).fetchone()
            if not row:
                continue
            fp_s, s_ln, e_ln = str(row[0] or ""), int(row[1] or 0), int(row[2] or 0)
            if not fp_s or s_ln <= 0 or e_ln < s_ln:
                continue
            target = Path(fp_s)
            if not target.is_absolute():
                target = (root / fp_s).resolve()
            if target.is_file():
                return (target, s_ln, e_ln)
        except sqlite3.Error:
            continue
        finally:
            con.close()
    return None


def _normalize_code_block_lines(lines: Sequence[str]) -> list[str]:
    """Normalize BOM, line endings, trailing horizontal space, and uniform block indent."""
    cleaned: list[str] = []
    for idx, raw_ln in enumerate(lines):
        ln = str(raw_ln)
        if idx == 0:
            ln = ln.lstrip("\ufeff")
        cleaned.append(ln.rstrip(" \t"))
    while cleaned and cleaned[-1] == "":
        cleaned.pop()
    if not cleaned:
        return []
    dedented = textwrap.dedent("\n".join(cleaned)).split("\n")
    return [ln.rstrip(" \t") for ln in dedented]


def extract_cbm_snippet_source(raw_text: str) -> str | None:
    """Extract raw source text from a ``get_code_snippet`` JSON or YAML response."""
    text = str(raw_text or "")
    if not text.strip():
        return None

    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
        except (ValueError, TypeError):
            return None
        if not isinstance(obj, dict):
            return None
        src = obj.get("source")
        if isinstance(src, str) and src.strip():
            return src
        return None

    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = norm.split("\n")
    for idx, line in enumerate(lines):
        m_block = _SNIPPET_YAML_BLOCK_SOURCE_RE.match(line)
        if m_block:
            key_indent = len(m_block.group(1))
            block_lines: list[str] = []
            for sub in lines[idx + 1 :]:
                if sub.strip() == "":
                    block_lines.append("")
                    continue
                sub_indent = len(sub) - len(sub.lstrip(" \t"))
                if sub_indent > key_indent:
                    block_lines.append(sub)
                else:
                    break
            while block_lines and block_lines[-1] == "":
                block_lines.pop()
            if not block_lines:
                return None
            non_empty_indents = [len(ln) - len(ln.lstrip(" \t")) for ln in block_lines if ln.strip()]
            if not non_empty_indents:
                return None
            min_indent = min(non_empty_indents)
            dedented = [ln[min_indent:] if len(ln) >= min_indent else "" for ln in block_lines]
            return "\n".join(dedented)

        m_inline = _SNIPPET_YAML_INLINE_SOURCE_RE.match(line)
        if m_inline:
            val = m_inline.group(1).strip()
            if not val or val[0] in ("|", ">"):
                return None
            if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
                try:
                    decoded = json.loads(val)
                    return decoded if isinstance(decoded, str) and decoded.strip() else None
                except (ValueError, TypeError):
                    return val[1:-1] or None
            if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
                inner = val[1:-1].replace("''", "'")
                return inner if inner.strip() else None
            return val if val.strip() else None
    return None


def verify_cbm_snippet_matches_disk(
    raw_text: str,
    path: Path | str,
    start_line: int,
    end_line: int,
) -> bool:
    """Return True iff the snippet's extracted source matches ``path`` lines ``[start_line..end_line]`` on disk."""
    if start_line <= 0 or end_line < start_line:
        return False
    snippet_src = extract_cbm_snippet_source(raw_text)
    if snippet_src is None:
        return False
    target = Path(path)
    if not target.is_file():
        return False
    try:
        disk_text = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    disk_lines = disk_text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    if end_line > len(disk_lines):
        return False
    disk_slice = disk_lines[start_line - 1 : end_line]
    snip_lines = snippet_src.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    norm_snip = _normalize_code_block_lines(snip_lines)
    norm_disk = _normalize_code_block_lines(disk_slice)
    if not norm_snip or not norm_disk:
        return False
    return norm_snip == norm_disk


def parse_cbm_snippet_output(
    raw_text: str,
    *,
    tool_input: Mapping[str, Any] | None = None,
    cwd: Path | str | None = None,
) -> tuple[Path, int, int] | None:
    """Parse ``(abs_path, start_line, end_line)`` from ``get_code_snippet`` output.

    Fail-closed: only returns a range when the snippet delivered ``source_mode: full``
    AND its extracted source block matches the current file contents on disk.
    """
    text = str(raw_text or "")
    if not text.strip():
        return None

    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                src = str(obj.get("source") or "")
                mode = str(obj.get("source_mode") or "full").lower()
                fp = str(obj.get("file_path") or "").strip()
                s_ln = int(obj.get("start_line") or 0)
                e_ln = int(obj.get("end_line") or 0)
                if src and mode == "full" and fp and s_ln > 0 and e_ln >= s_ln:
                    cand = Path(fp)
                    if not cand.is_absolute() and cwd:
                        cand = (Path(cwd) / cand).resolve()
                    if cand.is_file() and verify_cbm_snippet_matches_disk(text, cand, s_ln, e_ln):
                        return (cand.resolve(), s_ln, e_ln)
        except (ValueError, TypeError):
            pass
        return None

    mode_m = _SNIPPET_MODE_RE.search(text)
    if mode_m and mode_m.group(1).lower() != "full":
        return None
    if not _SNIPPET_HAS_SOURCE_RE.search(text):
        return None

    fm = _SNIPPET_FILE_RE.search(text)
    sm = _SNIPPET_START_RE.search(text)
    em = _SNIPPET_END_RE.search(text)
    if fm and sm and em:
        fp = fm.group(1).strip()
        s_ln = int(sm.group(1))
        e_ln = int(em.group(1))
        if fp and s_ln > 0 and e_ln >= s_ln:
            cand = Path(fp)
            if not cand.is_absolute() and cwd:
                cand = (Path(cwd) / cand).resolve()
            if cand.is_file() and verify_cbm_snippet_matches_disk(text, cand, s_ln, e_ln):
                return (cand.resolve(), s_ln, e_ln)
        return None

    if isinstance(tool_input, Mapping):
        qn = str(tool_input.get("qualified_name") or "").strip()
        proj = str(tool_input.get("project") or "").strip()
        if qn:
            resolved = resolve_cbm_snippet_range(cwd, qualified_name=qn, project_hint=proj)
            if resolved is not None and verify_cbm_snippet_matches_disk(text, resolved[0], resolved[1], resolved[2]):
                return resolved
    return None


def _clean_one_line_doc(raw_doc: Any, max_len: int = 72) -> str:
    txt = str(raw_doc or "").strip()
    if not txt:
        return ""
    for quote in ('"""', "'''", '"', "'"):
        if txt.startswith(quote):
            txt = txt[len(quote):]
        if txt.endswith(quote):
            txt = txt[:-len(quote)]
    first = ""
    for ln in txt.splitlines():
        s = " ".join(ln.split()).strip()
        if s:
            first = s
            break
    if len(first) > max_len:
        first = first[: max_len - 1].rstrip() + "…"
    return first


def build_cbm_tier2_manifest(
    cwd: Path | str,
    *,
    max_modules: int = 180,
    max_symbols_per_module: int = 2,
    top_hints: Sequence[Mapping[str, Any]] | None = None,
    max_chars: int = 14000,
) -> tuple[str, str]:
    """Build a compact, deterministic repo module manifest from CBM (read-only) for Tier-2 Flash Lite.

    Covers up to ``max_modules`` non-test modules (default 180) inside ``max_chars`` (default 14 KB),
    adaptively compacting tail entries (2 symbols+doc -> 1 symbol -> path-only) so large repos do not
    silently drop key modules when Tier-1 has zero lexical hints.

    Returns ``(manifest_text, manifest_hash)``. Fail-open -> ``("", "")``.
    """
    found = find_cbm_db(cwd)
    if found is None:
        return "", ""
    db_path, project = found
    root = Path(cwd).resolve()
    con = _open_ro(db_path)
    if con is None:
        return "", ""
    try:
        cols = {str(r[1]).lower() for r in con.execute("PRAGMA table_info(nodes)").fetchall()}
        has_props = "properties" in cols
        if has_props:
            rows = con.execute(
                """
                SELECT file_path, name, qualified_name, label, start_line, end_line, properties
                FROM nodes
                WHERE project = ?
                  AND label IN ('Function', 'Method', 'Class', 'Route')
                  AND file_path != ''
                  AND lower(file_path) NOT LIKE 'tests/%'
                  AND lower(file_path) NOT LIKE '%/tests/%'
                  AND lower(file_path) NOT LIKE 'test_%'
                  AND lower(file_path) NOT LIKE '%/test_%'
                LIMIT 12000
                """,
                (project,),
            ).fetchall()
        else:
            rows = [
                (*r, None)
                for r in con.execute(
                    """
                    SELECT file_path, name, qualified_name, label, start_line, end_line
                    FROM nodes
                    WHERE project = ?
                      AND label IN ('Function', 'Method', 'Class', 'Route')
                      AND file_path != ''
                    LIMIT 12000
                    """,
                    (project,),
                ).fetchall()
            ]
    except sqlite3.Error:
        return "", ""
    finally:
        con.close()

    by_file: dict[str, list[tuple[float, str, str, int, int]]] = {}
    real_cache: dict[str, bool] = {}
    for fp, nm, qn, lbl, s_ln, e_ln, props_raw in rows:
        fp_s = str(fp or "").replace("\\", "/").strip()
        nm_s = str(nm or "").strip()
        if not fp_s or not nm_s or _is_test_rel(fp_s):
            continue
        nm_low = nm_s.lower()
        if nm_low in _ADVISORY_GENERIC_NAMES or nm_low in _INFERRED_BOILERPLATE_NAMES:
            continue
        if nm_low.startswith("__") and nm_low.endswith("__"):
            continue
        ok_real = real_cache.get(fp_s)
        if ok_real is None:
            ok_real = _is_real_repo_file(root, fp_s)
            real_cache[fp_s] = ok_real
        if not ok_real:
            continue
        short_q = _short_qualname(project, fp_s, str(qn or ""), nm_s)
        if short_q.count(".") >= 2:
            continue

        imp = 0.0
        doc = ""
        is_entry = False
        is_pub = not nm_s.startswith("_")
        span = max(1, int(e_ln or s_ln or 1) - int(s_ln or 1) + 1)
        if props_raw:
            try:
                pobj = json.loads(props_raw) if isinstance(props_raw, str) else props_raw
                if isinstance(pobj, dict):
                    imp = float(pobj.get("importance") or 0.0)
                    is_entry = bool(pobj.get("is_entry_point"))
                    if "is_exported" in pobj:
                        is_pub = bool(pobj.get("is_exported"))
                    doc = _clean_one_line_doc(pobj.get("docstring"), max_len=160)
            except Exception:
                pass
        lbl_s = str(lbl or "").strip()
        leaf_low = short_q.rsplit(".", 1)[-1].lower()
        owner_low = short_q.rsplit(".", 1)[0].lower() if "." in short_q else ""
        is_data_container = any(
            (owner_low or leaf_low).endswith(sfx)
            for sfx in ("result", "outcome", "pack", "config", "event", "record", "stats", "summary", "metrics", "snapshot")
        )
        is_trivial_getter = (
            span <= 8
            or leaf_low.startswith(("has_", "is_", "total_", "to_dict", "from_dict", "as_dict", "to_board"))
            or (owner_low and is_data_container and span < 25)
        )
        is_core_orchestrator = span >= 15 and (
            leaf_low in {"optimize", "main", "serve", "dispatch", "process", "handle", "route", "resolve"}
            or leaf_low.startswith(
                (
                    "build_",
                    "handle_",
                    "serve_",
                    "run_",
                    "call_",
                    "apply_",
                    "resolve_",
                    "process_",
                    "dispatch_",
                    "route_",
                    "render_",
                    "extract_",
                    "verify_",
                    "load_",
                    "save_",
                    "check_",
                    "scan_",
                    "open_",
                    "pack_",
                    "_apply_",
                    "_handle_",
                    "_resolve_",
                    "_call_",
                    "_build_",
                )
            )
        )
        if lbl_s == "Class":
            # Prefer real service/orchestrator classes over small dataclasses/DTOs.
            class_base = 2.0 * math.log1p(span) if span >= 40 else -5.0
            if is_data_container and span < 80:
                class_base -= 6.0
            rank_sc = (
                (6.0 if is_entry else 0.0)
                + (2.0 if is_pub else 0.0)
                + min(2.0, math.log1p(max(0.0, imp)))
                + (2.0 if doc else 0.0)
                + class_base
            )
        else:
            # Functions / Methods / Routes: strongly prefer substantial entry points & orchestrators.
            rank_sc = (
                (8.0 if is_entry else 0.0)
                + (3.0 if is_pub else (1.5 if span >= 60 and is_core_orchestrator else 0.0))
                + (5.5 if is_core_orchestrator else 0.0)
                + min(2.5, math.log1p(max(0.0, imp)))
                + (3.0 if doc else 0.0)
                + (3.5 * math.log1p(span))
                - (9.0 if is_trivial_getter else 0.0)
            )
        s_ln_i = int(s_ln or 0)
        e_ln_i = int(e_ln or s_ln_i or 0)
        by_file.setdefault(fp_s, []).append((rank_sc, short_q, doc, s_ln_i, e_ln_i))

    if not by_file:
        return "", ""

    hint_paths: list[str] = []
    hint_lines: list[str] = []
    for h in (top_hints or ()):
        hp = str(h.get("path") or "").replace("\\", "/").strip()
        hq = str(h.get("qualname") or "").strip()
        if hp and hp not in hint_paths:
            hint_paths.append(hp)
        if hp:
            hint_lines.append(f"- {hp}::{hq}" if hq else f"- {hp}")

    file_entries: list[tuple[int, float, str, list[tuple[float, str, str, int, int]]]] = []
    hint_set = set(hint_paths)
    for fp_s, syms in by_file.items():
        syms.sort(key=lambda item: (-item[0], item[1]))
        dedup_syms: list[tuple[float, str, str, int, int]] = []
        seen_q: set[str] = set()
        for item in syms:
            if item[1] in seen_q:
                continue
            seen_q.add(item[1])
            dedup_syms.append(item)
            if len(dedup_syms) >= max(1, int(max_symbols_per_module)):
                break
        # Rank files by combined top-symbol centrality + module richness (breaks alphabetical ties)
        file_sc = sum(item[0] for item in dedup_syms) + 2.0 * math.log1p(len(syms))
        file_entries.append((1 if fp_s in hint_set else 0, file_sc, fp_s, dedup_syms))

    file_entries.sort(key=lambda item: (-item[0], -item[1], item[2]))
    selected = file_entries[: max(1, int(max_modules))]
    hint_budget = min(420, max_chars // 4) if hint_lines else 0
    mod_budget = max(256, int(max_chars) - hint_budget)

    lines: list[str] = ["MODULES:"]
    cur_len = len(lines[0]) + 1
    total_sel = len(selected)
    for idx_m, (_, _, fp_s, syms) in enumerate(selected):
        rem_mods = max(1, total_sel - idx_m)
        rem_chars = mod_budget - cur_len
        if rem_chars <= 0:
            break
        # Reserve enough room so tail modules still fit at least path-only without collapsing
        # the entire manifest to 1 symbol/module when total modules > 100.
        tail_reserve = max(0, rem_mods - 1) * 34

        full_parts: list[str] = []
        multi_doc = int(max_chars) >= 64000
        doc_attached = False
        for _, sq, doc, s_i, e_i in syms:
            loc = f" L{s_i}-{e_i}" if (s_i > 0 and e_i >= s_i) else ""
            if doc and (multi_doc or not doc_attached):
                full_parts.append(f"{sq}{loc} ({doc})")
                doc_attached = True
            else:
                full_parts.append(f"{sq}{loc}")
        full_ln = f"- {fp_s}: " + ", ".join(full_parts)
        med_ln = f"- {fp_s}: " + ", ".join(sq for _, sq, _, _, _ in syms[:3]) if syms else f"- {fp_s}"
        compact_ln = f"- {fp_s}: {syms[0][1]}" if syms else f"- {fp_s}"
        path_ln = f"- {fp_s}"

        chosen: str | None = None
        if cur_len + len(full_ln) + 1 + tail_reserve <= mod_budget:
            chosen = full_ln
        elif cur_len + len(med_ln) + 1 + tail_reserve <= mod_budget:
            chosen = med_ln
        elif cur_len + len(compact_ln) + 1 + tail_reserve <= mod_budget:
            chosen = compact_ln
        elif cur_len + len(full_ln) + 1 <= mod_budget and rem_mods <= 2:
            chosen = full_ln
        elif cur_len + len(path_ln) + 1 <= mod_budget:
            chosen = path_ln
        elif cur_len + len(compact_ln) + 1 <= mod_budget:
            chosen = compact_ln

        if chosen is None:
            break
        lines.append(chosen)
        cur_len += len(chosen) + 1
    if hint_lines:
        hdr = "TOP_BM25_HINTS:"
        if cur_len + len(hdr) + 1 <= max_chars:
            lines.append(hdr)
            cur_len += len(hdr) + 1
            for hl in hint_lines[:6]:
                if cur_len + len(hl) + 1 > max_chars:
                    break
                lines.append(hl)
                cur_len += len(hl) + 1

    manifest_text = "\n".join(lines)
    manifest_hash = hashlib.sha256(manifest_text.encode("utf-8", errors="replace")).hexdigest()[:16]
    return manifest_text, manifest_hash


def resolve_cbm_symbol_target(
    cwd: Path | str,
    rel_path: str,
    qualname: str = "",
) -> dict[str, Any] | None:
    """Resolve and disk-verify a specific ``rel_path`` (+ optional ``qualname``) via CBM (read-only).

    Rejects hallucinated paths or nonexistent symbols (returns ``None``).
    """
    norm_rel = str(rel_path or "").replace("\\", "/").lstrip("./").strip()
    if not norm_rel:
        return None
    found = find_cbm_db(cwd)
    if found is None:
        return None
    db_path, project = found
    root = Path(cwd).resolve()
    if not _is_real_repo_file(root, norm_rel):
        return None
    con = _open_ro(db_path)
    if con is None:
        return None
    try:
        rows = con.execute(
            """
            SELECT name, qualified_name, start_line, end_line
            FROM nodes
            WHERE project = ?
              AND file_path = ?
              AND label IN ('Function', 'Method', 'Class', 'Route')
            LIMIT 400
            """,
            (project, norm_rel),
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        con.close()

    if not rows:
        return None

    q_req = str(qualname or "").strip()
    q_low = q_req.lower()
    matched: list[tuple[int, str, int, int]] = []
    for nm, qn, s_ln, e_ln in rows:
        nm_s = str(nm or "").strip()
        if not nm_s:
            continue
        short_q = _short_qualname(project, norm_rel, str(qn or ""), nm_s)
        s_i = int(s_ln or 0)
        e_i = int(e_ln or s_i or 0)
        if q_req:
            if short_q == q_req:
                prio = 0
            elif nm_s == q_req:
                prio = 1
            elif short_q.endswith("." + q_req):
                prio = 2
            elif short_q.lower() == q_low or nm_s.lower() == q_low:
                prio = 3
            else:
                continue
        else:
            if nm_s.startswith("__") and nm_s.endswith("__"):
                continue
            prio = 0 if not nm_s.startswith("_") else 1
        matched.append((prio, short_q, s_i, e_i))

    if not matched:
        return None

    matched.sort(key=lambda item: (item[0], item[2], item[1]))
    file_cache: dict[str, list[str] | None] = {}
    for _, short_q, s_i, e_i in matched[:5]:
        ok_disk, v_start, v_end, _ = verify_cbm_symbol_on_disk(
            root,
            norm_rel,
            short_q,
            s_i,
            e_i,
            _file_cache=file_cache,
        )
        if ok_disk:
            return {
                "path": norm_rel,
                "qualname": short_q,
                "start_line": int(v_start),
                "end_line": int(v_end),
                "confidence": "INFERRED",
                "via": "cbm_tier2_verified",
            }
    return None
