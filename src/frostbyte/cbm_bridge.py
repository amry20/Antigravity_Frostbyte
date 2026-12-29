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

import json
import os
import re
import sqlite3
import textwrap
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

_DB_CACHE: dict[str, tuple[float, tuple[Path, str] | None]] = {}
_DB_CACHE_TTL_S = 15.0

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
    if cached is not None and (now - cached[0]) < _DB_CACHE_TTL_S:
        res = cached[1]
        if res is None or res[0].is_file():
            return res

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
                rkey = _norm_path_key(root_path)
                if not rkey:
                    continue
                if cwd_key == rkey or cwd_key.startswith(rkey + "/"):
                    rank = len(rkey)
                    if best is None or rank > best[0]:
                        best = (rank, dbp, str(proj_name))

    found = (best[1], best[2]) if best is not None else None
    _DB_CACHE[cache_key] = (now, found)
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
        return (root / fp).is_file()
    except OSError:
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
                      AND label IN ('Function', 'Method', 'Class')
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
                      AND label IN ('Function', 'Method', 'Class')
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
                          AND label IN ('Function', 'Method', 'Class')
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
    for name, qn, label, fp, s_ln, e_ln in rows:
        fp_s = str(fp or "").replace("\\", "/")
        if not fp_s or _is_test_rel(fp_s) or not _is_real_repo_file(root, fp_s):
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
        candidates.append(
            (
                sc,
                {
                    "path": fp_s,
                    "qualname": short_q,
                    "name": str(name or ""),
                    "label": str(label or ""),
                    "start_line": start_i,
                    "end_line": end_i,
                    "score": sc,
                    "confidence": "EXTRACTED",
                    "via": "cbm_graph",
                },
            )
        )

    candidates.sort(key=lambda pair: (-pair[0], pair[1]["end_line"] - pair[1]["start_line"], pair[1]["path"]))
    return [item for _, item in candidates[: max(1, int(limit))]]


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
        t_rows = con.execute(
            f"""
            SELECT n1.file_path, n1.name, n1.qualified_name, n1.start_line, n1.end_line,
                   n2.file_path, n2.name
            FROM edges e
            JOIN nodes n1 ON n1.id = e.source_id
            JOIN nodes n2 ON n2.id = e.target_id
            WHERE e.project = ?
              AND e.type = 'TESTS'
              AND n2.file_path IN ({fp_ph})
            LIMIT 250
            """,
            [project, *target_files[:8]],
        ).fetchall()

        target_name_lows = {n.lower() for n in target_names if n}
        target_stems = {Path(fp).stem.lower() for fp in target_files}
        for tfp, tname, tqn, ts_ln, te_ln, _sfp, sname in t_rows:
            tfp_s = str(tfp or "").replace("\\", "/")
            if not _is_test_rel(tfp_s) or not _is_real_repo_file(root, tfp_s):
                continue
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
            prev = scored.get(tfp_s)
            if prev is None or sc > prev[0]:
                scored[tfp_s] = (sc, entry)

        i_rows = con.execute(
            f"""
            SELECT DISTINCT n1.file_path, n2.file_path, n2.name
            FROM edges e
            JOIN nodes n1 ON n1.id = e.source_id
            JOIN nodes n2 ON n2.id = e.target_id
            WHERE e.project = ?
              AND e.type = 'IMPORTS'
              AND n2.file_path IN ({fp_ph})
            LIMIT 120
            """,
            [project, *target_files[:8]],
        ).fetchall()
        for tfp, _sfp, sname in i_rows:
            tfp_s = str(tfp or "").replace("\\", "/")
            if not _is_test_rel(tfp_s) or not _is_real_repo_file(root, tfp_s):
                continue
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
