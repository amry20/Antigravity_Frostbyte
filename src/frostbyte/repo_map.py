"""Drift-checked incremental repository symbol map for cold-start token savings."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .composite_tools import (
    _IgnoreMatcher,
    _ancestor_chain,
    _find_ignore_root,
    is_vendored_asset_file,
    is_vendored_or_backup_dir,
)
from .refs import SKIP_DIRS
from .symbol_reader import _CODE_EXT_LANG, _INDEX_PARSER_VERSION, get_or_build_index

_MAX_MAP_FILE_BYTES = 1_048_576  # 1 MiB

_MAP_SKIP_DIRS_LOWER = frozenset(
    {d.lower() for d in SKIP_DIRS}
    | {
        "bin",
        "obj",
        "packages",
        "target",
        "out",
        ".vs",
        ".idea",
    }
)

_MAP_DOC_SEGMENTS_LOWER = frozenset({"docs", "doc", "documentation", "reports"})
_MAP_AUX_SEGMENTS_LOWER = frozenset({"tests", "test", "scripts", "tools", "examples", "samples"})


@dataclass(frozen=True)
class DriftReport:
    """Result of comparing workspace files against saved repo map snapshot."""

    status: str  # "fresh", "drifted", "missing"
    added: tuple[str, ...]
    modified: tuple[str, ...]
    deleted: tuple[str, ...]
    total_files: int
    total_symbols: int
    map_hash: str


def default_map_path(map_dir: Path, root: Path) -> Path:
    resolved = str(root.resolve())
    key = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]
    return map_dir / f"{key}.json"


def _iter_code_files(root: Path) -> list[tuple[str, Path]]:
    items: list[tuple[str, Path]] = []
    ignore_root = _find_ignore_root(root)
    matcher = _IgnoreMatcher(ignore_root)
    for anc in _ancestor_chain(ignore_root, root):
        matcher.load_dir(anc)

    for dirpath, dirnames, filenames in os.walk(root):
        cur_dir = Path(dirpath)
        matcher.load_dir(cur_dir)
        cur_rel_low = ""
        try:
            cur_rel_low = cur_dir.relative_to(root).as_posix().lower()
        except ValueError:
            cur_rel_low = ""

        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            dl = d.lower()
            if (
                dl in _MAP_SKIP_DIRS_LOWER
                or d.startswith(".git")
                or is_vendored_or_backup_dir(d, dir_path=cur_dir / d)
            ):
                continue
            # Skip vendored web libs under wwwroot/lib, wwwroot/assets/libs, or wwwroot/assets/plugins
            if dl in {"lib", "libs", "plugins"} and (cur_rel_low == "wwwroot" or cur_rel_low.endswith("/wwwroot") or cur_rel_low.endswith("wwwroot/assets")):
                continue
            if matcher.is_ignored(cur_dir / d, is_dir=True):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            p = cur_dir / fname
            if p.suffix.lower() not in _CODE_EXT_LANG:
                continue
            if is_vendored_asset_file(fname, rel_dir_low=cur_rel_low):
                continue
            if matcher.is_ignored(p, is_dir=False):
                continue
            try:
                rel = str(p.relative_to(root)).replace("\\", "/")
            except ValueError:
                rel = str(p).replace("\\", "/")
            items.append((rel, p))
    items.sort(key=lambda pair: pair[0])
    return items


def _entry_rank(rel: str, entry: dict[str, Any], *, query: str = "") -> tuple[int, int, str]:
    """Rank active application source code ahead of tests/scripts/docs and prioritize direct query path prefixes."""
    low = rel.lower()
    parts = [seg for seg in low.split("/") if seg]
    lang = str(entry.get("lang") or "")
    if lang == "markdown" or low.endswith(".md") or any(seg in _MAP_DOC_SEGMENTS_LOWER for seg in parts[:-1]):
        tier = 2
    elif lang in {"shell", "powershell"} or any(seg in _MAP_AUX_SEGMENTS_LOWER for seg in parts[:-1]):
        tier = 1
    else:
        tier = 0

    match_tier = 0
    if query:
        if low.startswith(query) or (parts and parts[0].startswith(query)):
            match_tier = 0
        elif query in low:
            match_tier = 1
        else:
            match_tier = 2
    return (tier, match_tier, low)


def _summarize_omitted_dirs(
    omitted_entries: list[tuple[str, dict[str, Any]]],
    *,
    max_dirs: int = 6,
    max_bytes: int = 340,
) -> str:
    """Summarize hidden directories by total lines/file count + largest file so agents can narrow query in 1 hop."""
    if not omitted_entries:
        return ""
    stats: dict[str, dict[str, Any]] = {}
    for rel, entry in omitted_entries:
        parent = rel.rsplit("/", 1)[0] + "/" if "/" in rel else "./"
        fname = rel.rsplit("/", 1)[-1]
        lines = int(entry.get("line_count", 0))
        bucket = stats.get(parent)
        if bucket is None:
            stats[parent] = {
                "count": 1,
                "total_lines": lines,
                "largest_lines": lines,
                "largest_file": fname,
            }
        else:
            bucket["count"] += 1
            bucket["total_lines"] += lines
            if lines > bucket["largest_lines"]:
                bucket["largest_lines"] = lines
                bucket["largest_file"] = fname

    ranked = sorted(
        stats.items(),
        key=lambda item: (-item[1]["total_lines"], -item[1]["count"], item[0]),
    )
    chunks: list[str] = []
    prefix = "Omitted dirs: "
    used = len(prefix.encode("utf-8"))
    for dname, info in ranked[:max_dirs]:
        unit = "file" if info["count"] == 1 else "files"
        seg = f"{dname} ({info['count']} {unit}, largest: {info['largest_file']} {info['largest_lines']}L)"
        add_len = len(((", " if chunks else "") + seg).encode("utf-8"))
        if chunks and used + add_len + 16 > max_bytes:
            break
        chunks.append(seg)
        used += add_len
    if not chunks:
        return ""
    extra_dirs = len(ranked) - len(chunks)
    suffix = f", +{extra_dirs} more dirs" if extra_dirs > 0 else ""
    return prefix + ", ".join(chunks) + suffix


def _load_snapshot(map_path: Path) -> dict[str, Any] | None:
    if not map_path.is_file():
        return None
    try:
        data = json.loads(map_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("files"), dict):
            return data
    except (OSError, ValueError, TypeError):
        return None
    return None


def _save_snapshot(map_path: Path, payload: dict[str, Any]) -> None:
    try:
        map_path.parent.mkdir(parents=True, exist_ok=True)
        map_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _summarize_file_symbols(symbols: list[dict[str, Any]], max_items: int = 6) -> str:
    if not symbols:
        return "(no symbols)"
    top = [s for s in symbols if "." not in str(s.get("qualname", ""))]
    if not top:
        top = symbols
    child_counts: dict[str, int] = {}
    for s in symbols:
        q = str(s.get("qualname", ""))
        if "." in q:
            parent = q.split(".", 1)[0]
            child_counts[parent] = child_counts.get(parent, 0) + 1

    labels: list[str] = []
    for s in top[:max_items]:
        q = str(s.get("qualname", ""))
        if s.get("kind") == "class" and child_counts.get(q, 0) > 0:
            labels.append(f"{q}({child_counts[q]}m)")
        else:
            labels.append(q)
    extra = len(top) - len(labels)
    if extra > 0:
        labels.append(f"+{extra}")
    return ", ".join(labels)


def _compute_map_hash(files_dict: dict[str, dict[str, Any]]) -> str:
    h = hashlib.sha256()
    for rel in sorted(files_dict):
        entry = files_dict[rel]
        h.update(f"{rel}:{entry.get('sha256', '')}\n".encode("utf-8"))
    return h.hexdigest()[:12]


def check_repo_map(
    root: Path,
    *,
    map_path: Path,
) -> tuple[int, str, DriftReport]:
    """Compare current workspace files against saved snapshot without rewriting it."""
    if not root.is_dir():
        msg = f"frostbyte map: directory not found: {root}"
        rep = DriftReport("missing", (), (), (), 0, 0, "")
        return 1, msg, rep

    snap = _load_snapshot(map_path)
    if snap is None:
        msg = f"[frostbyte map: missing snapshot for {root.name} (run `frostbyte map` to build)]"
        rep = DriftReport("missing", (), (), (), 0, 0, "")
        return 1, msg, rep

    prev_files: dict[str, dict[str, Any]] = snap["files"]
    current = _iter_code_files(root)
    seen: set[str] = set()
    added: list[str] = []
    modified: list[str] = []

    for rel, fpath in current:
        try:
            st = fpath.stat()
        except OSError:
            continue
        if st.st_size > _MAX_MAP_FILE_BYTES:
            continue
        seen.add(rel)
        prev = prev_files.get(rel)
        if prev is None:
            added.append(rel)
            continue
        if prev.get("size") == st.st_size and prev.get("mtime_ns") == st.st_mtime_ns:
            continue
        try:
            sha = hashlib.sha256(fpath.read_bytes()).hexdigest()
        except OSError:
            continue
        if sha != prev.get("sha256"):
            modified.append(rel)

    deleted = sorted(rel for rel in prev_files if rel not in seen)
    total_symbols = sum(len(v.get("symbols", [])) for v in prev_files.values())
    map_hash = str(snap.get("map_hash") or _compute_map_hash(prev_files))

    if not added and not modified and not deleted:
        rep = DriftReport("fresh", (), (), (), len(prev_files), total_symbols, map_hash)
        msg = f"[frostbyte map: fresh ({len(prev_files)} files, {total_symbols} symbols, hash={map_hash})]"
        return 0, msg, rep

    rep = DriftReport(
        "drifted",
        tuple(added),
        tuple(modified),
        tuple(deleted),
        len(seen),
        total_symbols,
        map_hash,
    )
    lines = [
        f"[frostbyte map: drifted (+{len(added)} ~{len(modified)} -{len(deleted)}, run `frostbyte map` to refresh)]"
    ]
    for prefix, bucket in (("+ added", added), ("~ modified", modified), ("- deleted", deleted)):
        if bucket:
            preview = ", ".join(bucket[:10])
            extra = f" (+{len(bucket) - 10} more)" if len(bucket) > 10 else ""
            lines.append(f"{prefix}: {preview}{extra}")
    return 1, "\n".join(lines), rep


def build_repo_map(
    root: Path,
    *,
    map_path: Path,
    index_dir: Path | None = None,
    query: str | None = None,
    limit: int = 40,
    max_bytes: int = 3072,
    refresh: bool = False,
    no_save: bool = False,
) -> tuple[int, str, int, int, str]:
    """Incrementally build/refresh repo map and render compact cold-start overview.

    Returns (exit_code, output, raw_bytes, out_bytes, cache_status).
    """
    if not root.is_dir():
        msg = f"frostbyte map: directory not found: {root}"
        return 1, msg, 0, len(msg.encode("utf-8")), "miss"

    snap = None if refresh else _load_snapshot(map_path)
    if snap is not None and snap.get("parser_version") != _INDEX_PARSER_VERSION:
        snap = None
    prev_files: dict[str, dict[str, Any]] = snap["files"] if snap else {}

    current = _iter_code_files(root)
    new_files: dict[str, dict[str, Any]] = {}
    drifted_count = 0
    reused_count = 0

    for rel, fpath in current:
        try:
            st = fpath.stat()
        except OSError:
            continue
        if st.st_size > _MAX_MAP_FILE_BYTES:
            continue

        prev = prev_files.get(rel)
        if (
            not refresh
            and prev is not None
            and prev.get("size") == st.st_size
            and prev.get("mtime_ns") == st.st_mtime_ns
        ):
            new_files[rel] = prev
            reused_count += 1
            continue

        try:
            # Avoid thousands of redundant per-file cache writes during bulk map indexing;
            # build_repo_map persists the consolidated snapshot directly to map_path.
            idx = get_or_build_index(fpath, index_dir=None)
        except OSError:
            continue

        if prev is None or prev.get("sha256") != idx.sha256:
            drifted_count += 1
        else:
            reused_count += 1

        new_files[rel] = {
            "size": st.st_size,
            "mtime_ns": st.st_mtime_ns,
            "sha256": idx.sha256,
            "lang": idx.lang,
            "line_count": idx.line_count,
            "raw_bytes": idx.raw_bytes,
            "symbols": [
                {"qualname": s.qualname, "kind": s.kind, "start_line": s.start_line}
                for s in idx.symbols
            ],
        }

    deleted_count = sum(1 for rel in prev_files if rel not in new_files)
    drifted_total = drifted_count + deleted_count
    map_hash = _compute_map_hash(new_files)

    if not no_save and (snap is None or drifted_total > 0 or refresh):
        _save_snapshot(
            map_path,
            {
                "parser_version": _INDEX_PARSER_VERSION,
                "root": str(root.resolve()),
                "map_hash": map_hash,
                "files": new_files,
            },
        )

    if snap is None or refresh:
        cache_status = "miss"
    elif drifted_total == 0:
        cache_status = "hit"
    else:
        cache_status = "partial"

    total_files = len(new_files)
    total_symbols = sum(len(v.get("symbols", [])) for v in new_files.values())
    total_raw_bytes = sum(int(v.get("raw_bytes", 0)) for v in new_files.values())

    q = (query or "").strip().lower()
    entries: list[tuple[str, dict[str, Any]]] = []
    for rel in sorted(new_files, key=lambda r: _entry_rank(r, new_files[r], query=q)):
        entry = new_files[rel]
        if q:
            in_path = q in rel.lower()
            in_syms = any(q in str(s.get("qualname", "")).lower() for s in entry.get("symbols", []))
            if not in_path and not in_syms:
                continue
        entries.append((rel, entry))

    if not entries:
        msg = f"[frostbyte map: {root.name or str(root)} (0/{total_files} files matched query '{query}')]"
        return 0, msg, total_raw_bytes, len(msg.encode("utf-8")), cache_status

    cap = max(1, limit)
    budget = max(512, max_bytes)
    header_probe = (
        f"[frostbyte map: {root.name or str(root)} ({len(entries)}/{total_files} files, "
        f"{total_symbols} symbols, drifted={drifted_total}, cache={cache_status}, hash={map_hash}, ~999999 tokens saved)]"
    )
    rollup_reserve = 340 if len(entries) > 1 else 0
    footer_probe = f"\n… +{len(entries)} more files omitted (use --query, --limit, or --max-bytes)"
    avail = budget - len(header_probe.encode("utf-8")) - len(footer_probe.encode("utf-8")) - rollup_reserve - 16
    if avail < 256:
        rollup_reserve = 0
        avail = max(128, budget - len(header_probe.encode("utf-8")) - len(footer_probe.encode("utf-8")) - 16)

    rows: list[str] = []
    running = 0
    for rel, entry in entries[:cap]:
        sym_summary = _summarize_file_symbols(entry.get("symbols", []))
        row = f"{rel} ({entry.get('line_count', 0)}L): {sym_summary}"
        row_b = len((row + "\n").encode("utf-8"))
        if rows and running + row_b > avail:
            break
        rows.append(row)
        running += row_b

    shown = len(rows)
    omitted = len(entries) - shown
    est_saved = max(0, (total_raw_bytes - (running + len(header_probe.encode("utf-8")))) // 4)
    header = (
        f"[frostbyte map: {root.name or str(root)} ({shown}/{total_files} files, "
        f"{total_symbols} symbols, drifted={drifted_total}, cache={cache_status}, hash={map_hash}, ~{est_saved} tokens saved)]"
    )
    parts = [header, *rows]
    if omitted > 0:
        parts.append(f"… +{omitted} more files omitted (use --query, --limit, or --max-bytes)")
        rem_budget = budget - len("\n".join(parts).encode("utf-8")) - 8
        if rem_budget >= 80:
            rollup = _summarize_omitted_dirs(entries[shown:], max_bytes=min(340, rem_budget))
            if rollup:
                parts.append(rollup)
    output = "\n".join(parts)
    return 0, output, total_raw_bytes, len(output.encode("utf-8")), cache_status
