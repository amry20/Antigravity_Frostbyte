"""Mechanical anti-hallucination hard gates for FrostByte MCP tools.

Implements zero-token/local-CPU guardrails:
1. ReadTracker (Read-Before-Edit gate): tracks raw lines seen via fb_read_slices,
   fb_batch_search, fb_diagnose, and prior fb_apply_edits; blocks editing files
   that were only seen via skeleton/outline or truncated [PARTIAL] ranges.
2. AST local-import guard: validates newly introduced local Python ``from ... import ...``
   symbols against target workspace ASTs (including staged multi-file edits) and
   suggests close real symbol names on mismatch.
3. Snap-to-Function boundary helper: lets fb_read_slices finish an enclosing function
   within a strict byte slack (default +3 KB) instead of chopping functions in half.
"""

from __future__ import annotations

import ast
from collections import OrderedDict
from contextlib import contextmanager
import difflib
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, Iterator

from ._edit_text import PYTHON_SOURCE_SUFFIXES

SNAP_FUNCTION_SLACK_BYTES = 1536

_SEARCH_HIT_LINE_RE = re.compile(r"^(?P<path>[^:\n]+?)[:\-](?P<line>\d+)[:\-]")
_DIAG_SLICE_HDR_RE = re.compile(r"^###\s+(?P<path>.+?):(?P<start>\d+)-(?P<end>\d+)\b")
_BRACE_LANG_EXTS = frozenset({
    ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".go", ".rs", ".c", ".h", ".cc", ".cpp", ".hpp",
    ".java", ".kt", ".cs", ".swift", ".php",
})
_BRACE_FN_HDR_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:public|private|protected|static|async|pub|inline|virtual|override|\s)*"
    r"(?:func|function|fn|def|class|struct|interface|impl)\s+([A-Za-z_][A-Za-z0-9_]*)"
)


def _norm_key(path: Path) -> str:
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    return os.path.normcase(str(resolved))


_FILE_SIG_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _file_sig(path: Path) -> str | None:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return f"sha256:{h.hexdigest()}"
    except OSError:
        return None


def self_host_bypass_enabled() -> bool:
    """Return True unless the self-host bypass is explicitly disabled."""
    raw = str(os.environ.get("FROSTBYTE_SELF_HOST_BYPASS", "1")).strip().lower()
    return raw not in ("0", "false", "no", "off")


def is_self_host_workspace(path: Path | str | None) -> bool:
    """Return True when *path* lives inside a FrostByte source checkout (own repo)."""
    if not path:
        return False
    try:
        p = Path(path).expanduser()
        if not p.is_absolute():
            return False
        try:
            cur = p.resolve()
        except OSError:
            cur = p
        if cur.suffix or (cur.exists() and cur.is_file()):
            cur = cur.parent
        if not cur.is_dir():
            cur = cur.parent
        for _ in range(128):
            if (cur / "src" / "frostbyte" / "edit_guards.py").is_file():
                return True
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
    except (OSError, RuntimeError, ValueError):
        return False
    return False


def _merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not ranges:
        return []
    ordered = sorted((min(a, b), max(a, b)) for a, b in ranges if a > 0 and b > 0)
    if not ordered:
        return []
    merged: list[tuple[int, int]] = [ordered[0]]
    for s, e in ordered[1:]:
        ps, pe = merged[-1]
        if s <= pe + 1:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def _ranges_cover(ranges: list[tuple[int, int]], start: int, end: int) -> bool:
    if not ranges or start <= 0 or end < start:
        return False
    for s, e in ranges:
        if s <= start and end <= e:
            return True
    return False


class _FileReadState:
    __slots__ = ("sig", "raw_ranges", "nav_only", "partial_cutoff")

    def __init__(self, sig: str | None) -> None:
        self.sig = sig
        self.raw_ranges: list[tuple[int, int]] = []
        self.nav_only: bool = False
        self.partial_cutoff: int | None = None


class ReadTracker:
    """Thread-safe bounded LRU tracker of raw source lines returned to the LLM."""

    def __init__(self, *, max_files: int = 512, persist_path: Path | None = None) -> None:
        self._lock = threading.Lock()
        self._max_files = max(32, int(max_files))
        self._persist_path = persist_path
        self._persist_sig: tuple[int, int, int] | None = None
        self._files: OrderedDict[str, _FileReadState] = OrderedDict()
        if persist_path is not None:
            self._sync_persisted_locked()

    def _sync_persisted_locked(self, *, force: bool = False) -> bool:
        """Replace persisted credit rather than resurrecting cleared or evicted ranges."""
        path = self._persist_path
        if path is None:
            return True
        try:
            disk = path.stat()
            signature = (disk.st_mtime_ns, disk.st_size, disk.st_ino)
            if not force and signature == self._persist_sig:
                return True
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("v") != 1 or not isinstance(data.get("files"), list):
                raise ValueError("invalid read tracker snapshot")
            entries = data["files"]
        except FileNotFoundError:
            signature, entries = None, []
        except (OSError, ValueError):
            logging.getLogger(__name__).warning("Could not read read-tracker snapshot", exc_info=True)
            return False

        refreshed: OrderedDict[str, _FileReadState] = OrderedDict()
        for item in entries[-self._max_files:]:
            if not isinstance(item, dict):
                continue
            key, sig, ranges = (item.get(field) for field in ("key", "sig", "raw_ranges"))
            if not isinstance(key, str) or not key or not is_valid_file_sig(sig) or not isinstance(ranges, list):
                continue
            valid = [(a, b) for r in ranges if isinstance(r, list) and len(r) == 2
                     for a, b in [r] if type(a) is int and type(b) is int and 0 < a <= b]
            if not valid:
                continue
            state = _FileReadState(sig)
            state.raw_ranges = _merge_ranges(valid)
            refreshed[key] = state
        # Navigation markers are local diagnostics, never a source of raw credit.
        for key, old in self._files.items():
            state = refreshed.get(key)
            if state is not None and state.sig == old.sig:
                state.nav_only, state.partial_cutoff = old.nav_only, old.partial_cutoff
            elif old.nav_only and not old.raw_ranges and state is None:
                refreshed[key] = old
        while len(refreshed) > self._max_files:
            refreshed.popitem(last=False)
        self._files = refreshed
        self._persist_sig = signature
        return True

    def _save_persisted_locked(self) -> None:
        path = self._persist_path
        if path is None:
            return
        items = [{"key": key, "sig": st.sig, "raw_ranges": st.raw_ranges}
                 for key, st in self._files.items() if is_valid_file_sig(st.sig) and st.raw_ranges][-128:]
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                             prefix=f".{path.name}.", suffix=".tmp", delete=False) as fh:
                tmp = Path(fh.name)
                json.dump({"v": 1, "files": items}, fh, separators=(",", ":"))
            for attempt in range(4):
                try:
                    os.replace(tmp, path)
                    self._persist_sig = None  # Reload authoritative credit before the next check.
                    break
                except PermissionError:
                    if os.name != "nt" or attempt == 3:
                        raise
                    time.sleep(0.01 * (attempt + 1))
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)

    @contextmanager
    def _mutation_locked(self, *, clear: bool = False) -> Iterator[bool]:
        with self._lock:
            if self._persist_path is None:
                yield True
                return
            from .post_compact_continuity import _locked_json_store

            started = False
            try:
                with _locked_json_store(self._persist_path, timeout=0.5):
                    if not clear and not self._sync_persisted_locked(force=True):
                        yield False
                        return
                    started = True
                    yield True
                    self._save_persisted_locked()
            except OSError:
                self._files.clear()
                self._persist_sig = None
                logging.getLogger(__name__).warning("Could not persist read-tracker update", exc_info=True)
                if not started:
                    yield False

    def clear(self) -> None:
        with self._mutation_locked(clear=True) as ready:
            if ready:
                self._files.clear()

    def _get_or_create_locked(self, key: str, sig: str | None) -> _FileReadState:
        st = self._files.get(key)
        if st is None:
            st = _FileReadState(sig)
            self._files[key] = st
            while len(self._files) > self._max_files:
                self._files.popitem(last=False)
        else:
            self._files.move_to_end(key)
            if sig is not None and st.sig is not None and st.sig != sig:
                # File changed externally since previous read: drop stale raw ranges.
                st.sig = sig
                st.raw_ranges = []
                st.nav_only = False
                st.partial_cutoff = None
            elif st.sig is None and sig is not None:
                st.sig = sig
        return st

    def record_raw(
        self,
        path: Path,
        start_line: int,
        end_line: int,
        *,
        partial_cutoff: int | None = None,
    ) -> None:
        if start_line <= 0 or end_line < start_line:
            return
        key = _norm_key(path)
        sig = _file_sig(path)
        with self._mutation_locked() as ready:
            if not ready or sig is None or _file_sig(path) != sig:
                return
            st = self._get_or_create_locked(key, sig)
            st.raw_ranges = _merge_ranges(st.raw_ranges + [(int(start_line), int(end_line))])
            if partial_cutoff is not None:
                if st.partial_cutoff is None or int(partial_cutoff) > st.partial_cutoff:
                    st.partial_cutoff = int(partial_cutoff)

    def record_nav_only(self, path: Path) -> None:
        key = _norm_key(path)
        sig = _file_sig(path)
        with self._lock:
            st = self._get_or_create_locked(key, sig)
            st.nav_only = True

    def record_written(self, path: Path, line_count: int) -> None:
        """Record a newly created file write so follow-up edits never false-reject."""
        key = _norm_key(path)
        sig = _file_sig(path)
        with self._mutation_locked() as ready:
            if not ready or sig is None or _file_sig(path) != sig:
                return
            st = self._get_or_create_locked(key, sig)
            st.raw_ranges = [(1, max(1, int(line_count)))]
            st.partial_cutoff = None
    def record_edited_ranges(
        self,
        path: Path,
        ranges: list[tuple[int, int]],
        *,
        line_delta: int = 0,
        created: bool = False,
        total_lines: int = 1,
    ) -> None:
        """Refresh file sig after our own write without promoting unseen lines.

        For newly created files, marks all authored lines ``(1, total_lines)``.
        For modified existing files, preserves prior raw ranges unaffected by line
        shifts and merges only the explicitly edited ranges so unseen lines remain
        guarded by Gate #1 while iterative follow-up edits work without re-reads.
        """
        if created:
            self.record_written(path, total_lines)
            return
        clean_ranges = [(max(1, int(s)), max(1, int(e))) for s, e in ranges if s > 0 and e >= s]
        key = _norm_key(path)
        sig = _file_sig(path)
        with self._mutation_locked() as ready:
            if not ready or sig is None or _file_sig(path) != sig:
                return
            st = self._files.get(key)
            if st is None:
                st = _FileReadState(sig)
                self._files[key] = st
                while len(self._files) > self._max_files:
                    self._files.popitem(last=False)
            else:
                self._files.move_to_end(key)
                st.sig = sig
            if line_delta == 0:
                kept = list(st.raw_ranges)
            elif clean_ranges:
                min_edit = min(s for s, _ in clean_ranges)
                max_old_end = max(e for _, e in clean_ranges) - line_delta
                kept = []
                for s, e in st.raw_ranges:
                    if s < min_edit:
                        kept.append((s, min(e, min_edit - 1)))
                    if e > max_old_end:
                        tail_s = max(s, max_old_end + 1) + line_delta
                        tail_e = e + line_delta
                        if tail_s >= 1 and tail_e >= tail_s:
                            kept.append((tail_s, tail_e))
            else:
                kept = []
            st.raw_ranges = _merge_ranges(kept + clean_ranges)

    def record_verified_slices_detailed(
        self,
        slices: list[tuple[Path, int, int, str | None, str]],
        *,
        rendered: str,
        base_root: Path,
    ) -> list[dict[str, Any]]:
        """Credit complete source blocks from trusted renderers and return accepted slice records.

        Uses ``_mutation_locked`` so cross-process credits (e.g. PreInvocation hook ->
        MCP server ``read_tracker_state.json``) reload, merge, and persist atomically.
        Validates each slice's SHA-256 content digest against current disk bytes and its
        verbatim presence in *rendered*.
        """
        root = base_root.resolve()
        accepted: list[tuple[str, Path, int, int, str]] = []
        for path, start, end, read_sig, block in slices:
            if start <= 0 or end < start or not is_valid_file_sig(read_sig) or not block:
                continue
            if f"\n{block}\n" not in f"\n{rendered}\n":
                continue
            try:
                candidate = path.resolve()
                if not candidate.is_relative_to(root) or not candidate.is_file():
                    continue
            except (OSError, RuntimeError, ValueError):
                continue
            accepted.append((_norm_key(candidate), candidate, int(start), int(end), str(read_sig)))
        if not accepted:
            return []
        credited_entries: list[dict[str, Any]] = []
        with self._mutation_locked() as ready:
            if not ready:
                return []
            for key, candidate, start, end, read_sig in accepted:
                if _file_sig(candidate) != read_sig:
                    continue
                state = self._get_or_create_locked(key, read_sig)
                state.raw_ranges = _merge_ranges(state.raw_ranges + [(start, end)])
                credited_entries.append(
                    {
                        "key": key,
                        "path": candidate,
                        "start_line": start,
                        "end_line": end,
                        "sig": read_sig,
                    }
                )
        return credited_entries

    def record_verified_slices(
        self,
        slices: list[tuple[Path, int, int, str | None, str]],
        *,
        rendered: str,
        base_root: Path,
    ) -> int:
        """Credit complete source blocks from trusted renderers, never diagnostic stdout.

        Returns the number of slices credited.
        """
        return len(
            self.record_verified_slices_detailed(
                slices,
                rendered=rendered,
                base_root=base_root,
            )
        )
    def record_search_output(self, rendered: str, *, base_root: Path) -> None:
        """Register matched and context lines actually returned by fb_batch_search or fb_diagnose."""
        if not rendered:
            return
        per_file: dict[Path, list[tuple[int, int]]] = {}
        lines = rendered.splitlines()
        for offset, ln in enumerate(lines):
            m_hdr = _DIAG_SLICE_HDR_RE.match(ln)
            if m_hdr:
                raw_p = m_hdr.group("path").strip()
                try:
                    s_ln = int(m_hdr.group("start"))
                    e_ln = int(m_hdr.group("end"))
                except ValueError:
                    continue
                cand = Path(raw_p)
                if not cand.is_absolute():
                    cand = (base_root / cand).resolve()
                count = e_ln - s_ln + 1
                body = lines[offset + 1:offset + 1 + count] if count > 0 else []
                if s_ln > 0 and count > 0 and len(body) == count and all(
                    re.match(rf"^\s*(?:>>>\s*)?{n}:", row)
                    for n, row in enumerate(body, s_ln)
                ) and cand.is_file():
                    per_file.setdefault(cand, []).append((s_ln, e_ln))
                continue

            m_hit = _SEARCH_HIT_LINE_RE.match(ln)
            if m_hit:
                raw_p = m_hit.group("path").strip()
                if not raw_p or raw_p.startswith(("[", "#", "http")):
                    continue
                try:
                    line_no = int(m_hit.group("line"))
                except ValueError:
                    continue
                cand = Path(raw_p)
                if not cand.is_absolute():
                    cand = (base_root / cand).resolve()
                if cand.is_file():
                    per_file.setdefault(cand, []).append((line_no, line_no))

        for fpath, rngs in per_file.items():
            merged = _merge_ranges(rngs)
            for s, e in merged:
                self.record_raw(fpath, s, e)

    def check_edit(
        self,
        path: Path,
        *,
        display_path: str,
        target_start: int,
        target_end: int,
        is_symbol_edit: bool = False,
        require_raw_read: bool = False,
    ) -> str | None:
        """Return a concise block message if editing unseen/skeleton/truncated lines, else None."""
        if self_host_bypass_enabled() and is_self_host_workspace(path):
            return None
        key = _norm_key(path)
        cur_sig = _file_sig(path)
        with self._lock:
            synced = self._sync_persisted_locked()
            st = self._files.get(key) if synced else None
            if st is not None and st.sig != cur_sig:
                # File changed externally since it was read: stale state.
                self._files.pop(key, None)
                st = None

            if st is not None and _ranges_cover(st.raw_ranges, target_start, target_end):
                return None

            s_hint = max(1, target_start - 5)
            e_hint = max(target_end + 10, s_hint + 20)
            read_cmd = (
                f'fb_read_slices(requests=[{{"path": "{display_path}", '
                f'"start_line": {s_hint}, "end_line": {e_hint}}}])'
            )

            # Always block editing a file that was ONLY viewed via skeleton/outline/signatures_only
            if st is not None and st.nav_only and not _ranges_cover(st.raw_ranges, target_start, target_end):
                return (
                    f"Read-before-edit gate: '{display_path}' lines {target_start}-{target_end} "
                    f"were only seen via skeleton/outline (navigation only), not raw lines. "
                    f"Read raw lines first: {read_cmd}"
                )

            # Always block editing lines past a [PARTIAL] truncation boundary
            if st is not None and st.partial_cutoff is not None and target_end > st.partial_cutoff:
                return (
                    f"Read-before-edit gate: '{display_path}' lines {target_start}-{target_end} "
                    f"fall outside the last raw line shown before [PARTIAL] cap (L{st.partial_cutoff}). "
                    f"Read omitted lines first: {read_cmd}"
                )

            # Always block symbol-scoped blind overwrites if the symbol's raw lines weren't read when gate is active
            if require_raw_read:
                if st is None or not st.raw_ranges:
                    kind = "symbol edit" if is_symbol_edit else "edit"
                    return (
                        f"Read-before-edit gate: '{display_path}' lines {target_start}-{target_end} "
                        f"have not been read raw in this session before {kind}. "
                        f"Read raw lines first: {read_cmd}"
                    )
                seen_desc = ", ".join(f"L{a}-{b}" for a, b in st.raw_ranges[:4])
                return (
                    f"Read-before-edit gate: '{display_path}' lines {target_start}-{target_end} "
                    f"not covered by raw lines read so far ({seen_desc}). "
                    f"Read raw lines first: {read_cmd}"
                )

        return None

    def snapshot(self) -> dict[str, Any]:
        """Return a normalized, thread-safe snapshot of tracked files in memory."""
        with self._lock:
            self._sync_persisted_locked()
            files_map: dict[str, dict[str, Any]] = {}
            for key, st in self._files.items():
                files_map[key] = {
                    "raw_ranges": [[int(s), int(e)] for s, e in st.raw_ranges],
                    "nav_only": bool(st.nav_only),
                    "partial_cutoff": int(st.partial_cutoff) if st.partial_cutoff is not None else None,
                    "sig": st.sig if is_valid_file_sig(st.sig) else None,
                }
            return {"v": 1, "count": len(files_map), "files": files_map}


def content_sig_from_bytes(raw: bytes) -> str:
    """Return canonical SHA-256 revision identity for raw file bytes."""
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def is_valid_file_sig(sig: Any) -> bool:
    """Return True iff *sig* is a canonical SHA-256 content-digest signature."""
    return isinstance(sig, str) and bool(_FILE_SIG_RE.match(sig))


def load_read_tracker_state_summary(persist_path: Path | str | None = None) -> dict[str, Any]:
    """Load and normalize ``read_tracker_state.json`` into ``{"v": 1, "count": N, "files": {key: ...}}``.

    Tolerates both the canonical persisted list format (``{"v": 1, "files": [{"key": ...}, ...]}``)
    and legacy/dict mappings (``{"v": 1, "files": {key: {...}}}``), failing safe on missing or
    malformed files.
    """
    import json

    empty: dict[str, Any] = {"v": 1, "count": 0, "files": {}}
    target: Path | None
    if persist_path is not None:
        target = Path(persist_path)
    else:
        try:
            from .config import default_data_dir

            target = default_data_dir() / "read_tracker_state.json"
        except Exception:
            target = None
    if target is None or not target.is_file():
        return empty
    try:
        data = json.loads(target.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError, TypeError):
        return empty
    if not isinstance(data, dict):
        return empty

    raw_ver = data.get("v")
    version = raw_ver if isinstance(raw_ver, int) and not isinstance(raw_ver, bool) and raw_ver > 0 else 1
    raw_files = data.get("files")
    pairs: list[tuple[str, dict[str, Any]]] = []
    if isinstance(raw_files, list):
        for item in raw_files:
            if isinstance(item, dict):
                key = str(item.get("key") or "").strip()
                if key:
                    pairs.append((key, item))
    elif isinstance(raw_files, dict):
        for k, item in raw_files.items():
            key = str(k or "").strip()
            if key and isinstance(item, dict):
                pairs.append((key, item))
    else:
        return {"v": version, "count": 0, "files": {}}

    files_map: dict[str, dict[str, Any]] = {}
    for key, item in pairs:
        rng_raw = item.get("raw_ranges")
        parsed_ranges: list[tuple[int, int]] = []
        if isinstance(rng_raw, list):
            for r in rng_raw:
                if isinstance(r, (list, tuple)) and len(r) == 2:
                    try:
                        s, e = int(r[0]), int(r[1])
                    except (TypeError, ValueError):
                        continue
                    if s > 0 and e >= s:
                        parsed_ranges.append((s, e))
        sig_raw = item.get("sig")
        sig_norm: str | list[int] | None = None
        if is_valid_file_sig(sig_raw):
            sig_norm = str(sig_raw)
        elif isinstance(sig_raw, (list, tuple)) and len(sig_raw) == 2:
            try:
                sig_norm = [int(sig_raw[0]), int(sig_raw[1])]
            except (TypeError, ValueError):
                sig_norm = None
        pc_raw = item.get("partial_cutoff")
        partial_cutoff = (
            int(pc_raw)
            if isinstance(pc_raw, int) and not isinstance(pc_raw, bool) and pc_raw > 0
            else None
        )
        nav_only = bool(item.get("nav_only", False))
        existing = files_map.get(key)
        if existing is not None:
            merged_in = [(int(a), int(b)) for a, b in existing["raw_ranges"]] + parsed_ranges
            existing["raw_ranges"] = [[s, e] for s, e in _merge_ranges(merged_in)]
            if sig_norm is not None:
                existing["sig"] = sig_norm
            existing["nav_only"] = bool(existing["nav_only"] or nav_only)
            if partial_cutoff is not None:
                existing["partial_cutoff"] = partial_cutoff
        else:
            files_map[key] = {
                "raw_ranges": [[s, e] for s, e in _merge_ranges(parsed_ranges)],
                "nav_only": nav_only,
                "partial_cutoff": partial_cutoff,
                "sig": sig_norm,
            }
    return {"v": version, "count": len(files_map), "files": files_map}


def _default_read_tracker_path() -> Path | None:
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("FROSTBYTE_DATA_DIR"):
        return None
    try:
        from .config import default_data_dir

        return default_data_dir() / "read_tracker_state.json"
    except Exception:
        return None


default_read_tracker = ReadTracker(persist_path=_default_read_tracker_path())

def locate_target_line_span(content: str, target: str) -> tuple[int, int] | None:
    """Return 1-based inclusive (start_line, end_line) of *target* in *content*."""
    if not target:
        return None
    idx = content.find(target)
    src = content
    needle = target
    if idx < 0:
        src = content.replace("\r\n", "\n").replace("\r", "\n")
        needle = target.replace("\r\n", "\n").replace("\r", "\n")
        idx = src.find(needle)
    if idx < 0:
        return None
    start_line = src.count("\n", 0, idx) + 1
    end_line = start_line + needle.count("\n")
    return (start_line, end_line)


# ---------------------------------------------------------------------------
# Gate 2: AST local-import sanity guard for edited Python files
# ---------------------------------------------------------------------------

_EXPORT_CACHE_LOCK = threading.Lock()
_EXPORT_CACHE: dict[str, tuple[str, set[str], bool]] = {}


def _extract_module_exports_from_tree(tree: ast.Module, module_path: Path) -> tuple[set[str], bool]:
    """Return ``(exported_names, is_dynamic)`` from a parsed Python module AST."""
    exports: set[str] = set()
    is_dynamic = False

    def _collect_stmts(stmts: list[ast.stmt]) -> None:
        nonlocal is_dynamic
        for node in stmts:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name == "__getattr__":
                    is_dynamic = True
                exports.add(node.name)
            elif isinstance(node, ast.ClassDef):
                exports.add(node.name)
            elif isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        exports.add(tgt.id)
                        if tgt.id == "__all__" and isinstance(node.value, (ast.List, ast.Tuple, ast.Set)):
                            for el in node.value.elts:
                                if isinstance(el, ast.Constant) and isinstance(el.value, str):
                                    exports.add(el.value)
                    elif isinstance(tgt, (ast.Tuple, ast.List)):
                        for el in tgt.elts:
                            if isinstance(el, ast.Name):
                                exports.add(el.id)
            elif isinstance(node, ast.AnnAssign):
                if isinstance(node.target, ast.Name):
                    exports.add(node.target.id)
            elif isinstance(node, ast.AugAssign):
                if isinstance(node.target, ast.Name):
                    exports.add(node.target.id)
                    if node.target.id == "__all__" and isinstance(node.value, (ast.List, ast.Tuple)):
                        for el in node.value.elts:
                            if isinstance(el, ast.Constant) and isinstance(el.value, str):
                                exports.add(el.value)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    bound = alias.asname or alias.name.split(".", 1)[0]
                    exports.add(bound)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name == "*":
                        is_dynamic = True
                    else:
                        exports.add(alias.asname or alias.name)
            elif isinstance(node, ast.If):
                _collect_stmts(node.body)
                _collect_stmts(node.orelse)
            elif isinstance(node, ast.Try):
                _collect_stmts(node.body)
                for h in node.handlers:
                    _collect_stmts(h.body)
                _collect_stmts(node.orelse)
                _collect_stmts(node.finalbody)
            elif isinstance(node, ast.With):
                _collect_stmts(node.body)

    _collect_stmts(tree.body)

    # Package __init__.py implicitly exposes sibling .py modules and subpackages
    if module_path.name == "__init__.py" and module_path.parent.is_dir():
        try:
            for entry in module_path.parent.iterdir():
                if entry.name.startswith(".") or entry.name == "__pycache__":
                    continue
                if entry.is_file() and entry.suffix in {".py", ".pyi"} and entry.stem != "__init__":
                    exports.add(entry.stem)
                elif entry.is_dir() and (entry / "__init__.py").is_file():
                    exports.add(entry.name)
        except OSError:
            pass

    return exports, is_dynamic


def _get_module_exports(
    module_path: Path,
    *,
    staged: dict[Path, str] | None = None,
) -> tuple[set[str], bool] | None:
    resolved = module_path.resolve()
    if staged and resolved in staged:
        try:
            tree = ast.parse(staged[resolved].removeprefix("\ufeff"))
        except SyntaxError:
            return None
        return _extract_module_exports_from_tree(tree, resolved)

    sig = _file_sig(resolved)
    if sig is None:
        return None
    key = _norm_key(resolved)
    with _EXPORT_CACHE_LOCK:
        cached = _EXPORT_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1], cached[2]

    try:
        src = resolved.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src.removeprefix("\ufeff"))
    except (OSError, SyntaxError):
        return None

    exports, is_dynamic = _extract_module_exports_from_tree(tree, resolved)
    with _EXPORT_CACHE_LOCK:
        if len(_EXPORT_CACHE) > 512:
            _EXPORT_CACHE.clear()
        _EXPORT_CACHE[key] = (sig, exports, is_dynamic)
    return exports, is_dynamic


def _candidate_pkg_roots(file_path: Path, root: Path | None) -> list[Path]:
    roots: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        try:
            rp = p.resolve()
        except OSError:
            return
        k = os.path.normcase(str(rp))
        if k not in seen and rp.is_dir():
            seen.add(k)
            roots.append(rp)

    if root is not None:
        _add(root)
        _add(root / "src")
    cwd = Path.cwd()
    _add(cwd)
    _add(cwd / "src")
    for parent in list(file_path.resolve().parents)[:5]:
        _add(parent)
        _add(parent / "src")
    return roots


def _resolve_local_module_file(
    file_path: Path,
    *,
    level: int,
    module: str | None,
    pkg_roots: list[Path],
) -> Path | None:
    rel_parts = [p for p in (module or "").split(".") if p]
    if level > 0:
        base = file_path.resolve().parent
        for _ in range(level - 1):
            base = base.parent
        target_base = base.joinpath(*rel_parts) if rel_parts else base
        py_file = target_base.with_suffix(".py") if rel_parts else None
        if py_file is not None and py_file.is_file():
            return py_file
        init_file = target_base / "__init__.py"
        if init_file.is_file():
            return init_file
        return None

    if not rel_parts:
        return None
    top = rel_parts[0]
    for r in pkg_roots:
        # Must be a local package/module under this workspace root
        top_pkg = r / top
        top_mod = r / f"{top}.py"
        if not (top_mod.is_file() or (top_pkg.is_dir() and (top_pkg / "__init__.py").is_file())):
            continue
        target_base = r.joinpath(*rel_parts)
        py_file = target_base.with_suffix(".py")
        if py_file.is_file():
            return py_file
        init_file = target_base / "__init__.py"
        if init_file.is_file():
            return init_file
    return None


def _collect_from_imports(text: str) -> list[tuple[int, str, str, int]]:
    """Return list of ``(level, module, imported_name, lineno)`` from Python source."""
    try:
        tree = ast.parse(text.removeprefix("\ufeff"))
    except SyntaxError:
        return []
    out: list[tuple[int, str, str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            lvl = int(node.level or 0)
            for alias in node.names:
                if alias.name == "*":
                    continue
                out.append((lvl, mod, alias.name, int(getattr(node, "lineno", 1))))
    return out


def _suggest_symbols(missing: str, exports: set[str], limit: int = 5) -> list[str]:
    public_or_all = sorted(exports)
    close = difflib.get_close_matches(missing, public_or_all, n=limit, cutoff=0.4)
    tokens = [t.lower() for t in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z]|$)|\d+", missing) if len(t) >= 3]
    scored: list[tuple[int, str]] = []
    for name in public_or_all:
        if name in close or name.startswith("__"):
            continue
        low = name.lower()
        hits = sum(1 for tok in tokens if tok in low)
        if hits > 0:
            scored.append((hits, name))
    scored.sort(key=lambda x: (-x[0], x[1]))
    suggestions = list(close)
    for _, name in scored:
        if len(suggestions) >= limit:
            break
        suggestions.append(name)
    return suggestions[:limit]


def check_python_local_imports(
    path: Path,
    new_text: str,
    orig_text: str,
    *,
    root: Path | None = None,
    display_name: str | None = None,
    staged: dict[Path, str] | None = None,
) -> list[str]:
    """Validate newly introduced local ``from ... import X`` symbols against target ASTs.

    Returns a list of concise ImportError guard messages (empty list when clean).
    """
    if path.suffix.lower() not in PYTHON_SOURCE_SUFFIXES:
        return []
    if self_host_bypass_enabled() and is_self_host_workspace(path):
        return []

    new_imports = _collect_from_imports(new_text)
    if not new_imports:
        return []
    orig_set = {(lvl, mod, name) for lvl, mod, name, _ in _collect_from_imports(orig_text)}
    added = [(lvl, mod, name, ln) for lvl, mod, name, ln in new_imports if (lvl, mod, name) not in orig_set]
    if not added:
        return []

    pkg_roots = _candidate_pkg_roots(path, root)
    label = display_name or str(path)
    base_root = (root or Path.cwd()).resolve()
    errors: list[str] = []

    for lvl, mod, name, lineno in added:
        target_file = _resolve_local_module_file(path, level=lvl, module=mod, pkg_roots=pkg_roots)
        if target_file is None:
            continue
        res = _get_module_exports(target_file, staged=staged)
        if res is None:
            continue
        exports, is_dynamic = res
        if is_dynamic or name in exports:
            continue

        # Also check if ``from pkg import submod`` resolves to a sibling module file/dir
        if target_file.name == "__init__.py":
            sub_py = target_file.parent / f"{name}.py"
            sub_pkg = target_file.parent / name / "__init__.py"
            if sub_py.is_file() or sub_pkg.is_file():
                continue

        try:
            rel_target = target_file.resolve().relative_to(base_root).as_posix()
        except ValueError:
            rel_target = str(target_file)
        suggestions = _suggest_symbols(name, exports)
        sug_tail = f" Similar available symbols: {', '.join(suggestions)}" if suggestions else ""
        errors.append(
            f"ImportError guard ({label}:{lineno}): '{name}' not found in {rel_target}.{sug_tail}"
        )

    return errors


# ---------------------------------------------------------------------------
# Gate 3: Snap-to-Function boundary helper for fb_read_slices
# ---------------------------------------------------------------------------

_PY_FUNC_SPANS_LOCK = threading.Lock()
_PY_FUNC_SPANS_CACHE: dict[str, tuple[str, list[tuple[int, int, str]]]] = {}


def _python_function_spans(path: Path, lines: list[str]) -> list[tuple[int, int, str]]:
    sig = _file_sig(path)
    key = _norm_key(path)
    if sig is not None:
        with _PY_FUNC_SPANS_LOCK:
            cached = _PY_FUNC_SPANS_CACHE.get(key)
            if cached is not None and cached[0] == sig:
                return cached[1]
    try:
        tree = ast.parse("\n".join(lines).removeprefix("\ufeff"))
    except SyntaxError:
        return []
    spans: list[tuple[int, int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            s = int(getattr(node, "lineno", 0))
            e = int(getattr(node, "end_lineno", 0) or 0)
            if s > 0 and e >= s:
                spans.append((s, e, node.name))
    spans.sort(key=lambda item: (item[1] - item[0], item[0]))
    if sig is not None:
        with _PY_FUNC_SPANS_LOCK:
            if len(_PY_FUNC_SPANS_CACHE) > 256:
                _PY_FUNC_SPANS_CACHE.clear()
            _PY_FUNC_SPANS_CACHE[key] = (sig, spans)
    return spans


def _brace_function_span(lines: list[str], cut_line: int) -> tuple[str, int] | None:
    total = len(lines)
    if cut_line < 1 or cut_line > total:
        return None
    # Scan up to 80 lines upward for nearest function header with opening brace
    hdr_idx = -1
    fn_name = ""
    for i in range(cut_line - 1, max(-1, cut_line - 81), -1):
        m = _BRACE_FN_HDR_RE.match(lines[i])
        if m:
            hdr_idx = i
            fn_name = m.group(1)
            break
    if hdr_idx < 0:
        return None
    depth = 0
    saw_open = False
    limit = min(total, cut_line + 120)
    for i in range(hdr_idx, limit):
        ln = lines[i]
        for ch in ln:
            if ch == "{":
                depth += 1
                saw_open = True
            elif ch == "}":
                depth -= 1
                if saw_open and depth <= 0:
                    end_ln = i + 1
                    if end_ln > cut_line:
                        return fn_name, end_ln
                    return None
    return None


def snap_end_line_to_function(
    path: Path,
    lines: list[str],
    *,
    cut_line: int,
    requested_end: int,
    slack_bytes: int = SNAP_FUNCTION_SLACK_BYTES,
) -> tuple[str, int] | None:
    """If *cut_line* slices mid-function, return ``(fn_name, snapped_end_line)`` if it fits within *slack_bytes*."""
    total = len(lines)
    if cut_line < 1 or cut_line >= total or slack_bytes <= 0:
        return None

    ext = path.suffix.lower()
    fn_name = ""
    fn_end = 0
    if ext in PYTHON_SOURCE_SUFFIXES:
        spans = _python_function_spans(path, lines)
        for s, e, name in spans:
            if s <= cut_line < e:
                fn_name, fn_end = name, e
                break
    elif ext in _BRACE_LANG_EXTS:
        res = _brace_function_span(lines, cut_line)
        if res is not None:
            fn_name, fn_end = res

    if not fn_name or fn_end <= cut_line:
        return None

    target_end = min(fn_end, requested_end, total)
    if target_end <= cut_line:
        return None

    extra_bytes = 0
    for idx in range(cut_line + 1, target_end + 1):
        extra_bytes += len(f"{idx}: {lines[idx - 1]}\n".encode("utf-8", errors="replace"))
        if extra_bytes > slack_bytes:
            return None
    return fn_name, target_end


from .ast_member_guard import check_python_members_and_kwargs  # noqa: E402,F401
from .ast_scope_guard import (  # noqa: E402,F401
    check_python_file_integrity,
    check_python_scope_and_control_flow,
)
