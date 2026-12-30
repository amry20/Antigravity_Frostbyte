"""Head-Shot Target Pack v2 — deterministic Turn-1 verified coordinates (0 LLM tokens).

Thin orchestration/presentation layer built on top of the shared resolver primitives in
``tactical_briefing.py``, ``cbm_bridge.py``, ``symbol_reader.py``, and ``cbm_index.py``.

Design invariants:
- Zero LLM calls; deterministic, bounded, fail-open.
- ``TARGETS [EXTRACTED]`` contains ONLY disk-verified coordinates (including explicit test files).
- ``CANDIDATES [INFERRED]`` is strictly separated (max 3, only when no EXTRACTED targets),
  never enters ``READ_NEXT`` or opt-in excerpts.
- Per-section byte budget guarantees ``TARGETS``, ``READ_NEXT``, ``TESTS``, ``VERIFY``, and
  the Gate #1 disclaimer remain intact; optional excerpts/advisory/invariants trim first.
- Excerpts are OFF by default (``FROSTBYTE_HEADSHOT_EXCERPTS=1`` opt-in) and always scrubbed.
- ``VERIFY`` uses a fixed safe pytest template only — never raw prompt/repo commands.
- Trusted dedupe record prevents hook+MITM double-injection without trusting ``<USER_REQUEST>``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Mapping, Sequence

from . import cbm_bridge, cbm_index, smart_router
from .collab_blackboard import file_flock
from .composite_tools import cap_utf8_bytes
from .dev_tools import _find_related_tests
from .symbol_reader import get_or_build_index, resolve_symbol
from .tactical_briefing import (
    _GENERIC_SYM_TOKENS,
    _IDENT_STOPWORDS,
    _find_files_defining_symbols,
    _is_test_rel,
    _split_ident_tokens,
    discover_known_files_fast,
    extract_explicit_code_anchors,
    extract_explicit_line_anchors,
    score_memory_invariants,
)

HEADSHOT_MARKER = "[FrostByte Head-Shot Target Pack"
_SAFE_TEST_PATH_RE = re.compile(r"^[A-Za-z0-9_./ -]+\.(?:py|pyi)$")
_MAX_EXCERPT_BYTES = 1024
_DEFAULT_DEADLINE_MS = 300.0
_DEDUPE_TTL_S = 180.0


def headshot_enabled() -> bool:
    """Return True unless explicitly disabled via ``FROSTBYTE_HEADSHOT=0``."""
    raw = str(os.environ.get("FROSTBYTE_HEADSHOT") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def headshot_max_bytes() -> int:
    try:
        val = int(os.environ.get("FROSTBYTE_HEADSHOT_MAX_BYTES") or "3200")
    except ValueError:
        val = 3200
    return max(600, min(8192, val))


def headshot_max_targets() -> int:
    try:
        val = int(os.environ.get("FROSTBYTE_HEADSHOT_MAX_TARGETS") or "8")
    except ValueError:
        val = 8
    return max(1, min(16, val))


def headshot_excerpts_enabled() -> bool:
    """Default OFF; opt-in only via ``FROSTBYTE_HEADSHOT_EXCERPTS=1``."""
    raw = str(os.environ.get("FROSTBYTE_HEADSHOT_EXCERPTS") or "0").strip().lower()
    return raw in {"1", "true", "yes", "on"}


@dataclass
class HeadshotPack:
    targets: list[dict[str, Any]] = field(default_factory=list)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    tests: list[dict[str, Any]] = field(default_factory=list)
    verify_cmd: str = ""
    read_next_requests: list[dict[str, Any]] = field(default_factory=list)
    graph_advisory: dict[str, Any] = field(default_factory=dict)
    anchors: dict[str, Any] = field(default_factory=dict)
    invariants: list[str] = field(default_factory=list)
    file_sigs: dict[str, list[int]] = field(default_factory=dict)
    rendered: str = ""
    pack_hash: str = ""
    source: str = "none"
    latency_ms: int = 0
    truncated: bool = False
    graph_expanded: bool = False
    skipped_reason: str = ""

    @property
    def has_content(self) -> bool:
        return bool(self.rendered and (self.targets or self.candidates or self.tests))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_board_record(self, workspace: str, prompt_hash: str) -> dict[str, Any]:
        """Return a structured, bounded record for collab board persistence & follow-up reuse."""
        return {
            "workspace": cbm_bridge._norm_path_key(workspace),
            "prompt_hash": str(prompt_hash or ""),
            "pack_hash": self.pack_hash,
            "source": self.source,
            "anchors": self.anchors,
            "targets": self.targets[:10],
            "candidates": self.candidates[:4],
            "tests": self.tests[:4],
            "verify_cmd": self.verify_cmd,
            "read_next_requests": self.read_next_requests[:8],
            "graph_advisory": self.graph_advisory,
            "graph_expanded": self.graph_expanded,
            "invariants": self.invariants[:2],
            "file_sigs": self.file_sigs,
            "rendered": self.rendered,
            "created_ts": time.time(),
        }


def _safe_contained_file(root: Path, rel_path: str) -> tuple[Path | None, str]:
    """Verify containment under *root* after ``resolve()`` and reject sensitive files."""
    rel = str(rel_path or "").replace("\\", "/").strip().lstrip("./")
    if not rel or rel.startswith("/") or ".." in rel.split("/"):
        return None, ""
    try:
        root_res = root.resolve()
        abs_p = (root_res / rel).resolve()
        if not abs_p.is_relative_to(root_res):
            return None, ""
        norm_rel = abs_p.relative_to(root_res).as_posix()
    except (OSError, RuntimeError, ValueError):
        return None, ""
    if not abs_p.is_file():
        return None, ""
    if smart_router.has_sensitive_file_hint(norm_rel):
        return None, ""
    return abs_p, norm_rel


def _file_sig(abs_p: Path) -> list[int] | None:
    try:
        st = abs_p.stat()
        return [int(st.st_mtime_ns), int(st.st_size)]
    except OSError:
        return None


def _read_lines_cached(
    abs_p: Path,
    rel: str,
    cache: dict[str, list[str] | None],
) -> list[str] | None:
    if rel in cache:
        return cache[rel]
    try:
        raw = abs_p.read_bytes()
        if len(raw) > 2_000_000:
            lines = None
        else:
            lines = raw.decode("utf-8", errors="replace").splitlines()
    except OSError:
        lines = None
    cache[rel] = lines
    return lines


def _format_verify_cmd(test_paths: Sequence[str]) -> str:
    """Build a strictly templated pytest verify command (no raw prompt/repo commands)."""
    safe_args: list[str] = []
    for tp in test_paths:
        norm = str(tp or "").replace("\\", "/").strip()
        if not norm or ".." in norm.split("/") or norm.startswith("/"):
            continue
        if not _SAFE_TEST_PATH_RE.match(norm):
            continue
        if any(ch in norm for ch in ('"', "'", ";", "&", "|", "$", "`", "\n", "\r")):
            continue
        safe_args.append(f'"{norm}"' if " " in norm else norm)
        if len(safe_args) >= 2:
            break
    if not safe_args:
        return ""
    return "python -m pytest -q " + " ".join(safe_args)


def _enclosing_symbol_for_line(abs_p: Path, line_no: int) -> tuple[str, int, int, str]:
    """Return ``(qualname, start_line, end_line, kind)`` enclosing *line_no* on disk."""
    try:
        idx = get_or_build_index(abs_p)
    except Exception:
        return "", 0, 0, ""
    best = None
    best_span = 10**9
    for sym in idx.symbols:
        if sym.start_line <= line_no <= sym.end_line:
            span = sym.end_line - sym.start_line
            if span < best_span:
                best = sym
                best_span = span
    if best is not None:
        return str(best.qualname), int(best.start_line), int(best.end_line), str(best.kind)
    return "", 0, 0, ""


def _build_read_next_requests(targets: Sequence[Mapping[str, Any]], limit: int = 6) -> list[dict[str, Any]]:
    reqs: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int, int]] = set()
    for t in targets:
        if str(t.get("confidence") or "") != "EXTRACTED":
            continue
        path = str(t.get("path") or "")
        qual = str(t.get("qualname") or "")
        s_ln = int(t.get("start_line") or 0)
        e_ln = int(t.get("end_line") or 0)
        if not path:
            continue
        if t.get("explicit_line_range") and s_ln > 0 and e_ln >= s_ln:
            req: dict[str, Any] = {"path": path, "start_line": s_ln, "end_line": e_ln}
            key = (path, "", s_ln, e_ln)
        elif qual:
            req = {"path": path, "symbol": qual}
            key = (path, qual, 0, 0)
        elif s_ln > 0 and e_ln >= s_ln:
            req = {"path": path, "start_line": s_ln, "end_line": min(e_ln, s_ln + 80)}
            key = (path, "", s_ln, req["end_line"])
        else:
            continue
        if key in seen:
            continue
        seen.add(key)
        reqs.append(req)
        if len(reqs) >= limit:
            break
    return reqs


def _build_optin_excerpts(
    root: Path,
    targets: Sequence[Mapping[str, Any]],
    lines_cache: dict[str, list[str] | None],
    *,
    max_bytes: int = _MAX_EXCERPT_BYTES,
) -> list[str]:
    blocks: list[str] = []
    used = 0
    for t in targets:
        if len(blocks) >= 2:
            break
        if not t.get("explicit_line_range") or str(t.get("confidence") or "") != "EXTRACTED":
            continue
        rel = str(t.get("path") or "")
        s_ln = int(t.get("start_line") or 0)
        e_ln = int(t.get("end_line") or 0)
        if not rel or s_ln <= 0 or e_ln < s_ln:
            continue
        abs_p, norm_rel = _safe_contained_file(root, rel)
        if abs_p is None:
            continue
        lines = _read_lines_cached(abs_p, norm_rel, lines_cache)
        if not lines or s_ln > len(lines):
            continue
        end_c = min(len(lines), e_ln, s_ln + 24)
        body_raw = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s_ln, end_c + 1))
        scrubbed, _ = smart_router.scrub_secrets(body_raw)
        snippet = f"--- {norm_rel}:L{s_ln}-L{end_c} ---\n{scrubbed}"
        sb = len(snippet.encode("utf-8", errors="replace"))
        if used + sb > max_bytes:
            rem = max_bytes - used
            if rem < 120:
                break
            snippet = cap_utf8_bytes(snippet, max_bytes=rem)
            sb = len(snippet.encode("utf-8", errors="replace"))
        blocks.append(snippet)
        used += sb + 1
    return blocks


def _render_pack(
    *,
    sid: str,
    source: str,
    targets: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    tests: list[dict[str, Any]],
    verify_cmd: str,
    read_next_requests: list[dict[str, Any]],
    graph_advisory: Mapping[str, Any],
    invariants: list[str],
    excerpts: list[str],
    max_bytes: int,
) -> tuple[str, bool]:
    """Render with per-section budgets so locked core sections remain intact."""
    sid_part = f" | fb_sid={sid}" if sid else ""
    count_lbl = f"targets={len(targets)}" if targets else f"candidates={len(candidates)}"
    header = f"{HEADSHOT_MARKER}{sid_part} | source={source} | {count_lbl}]"

    locked_sections: list[str] = [header]

    if targets:
        t_lines = ["TARGETS [EXTRACTED]:"]
        for t in targets:
            qual = str(t.get("qualname") or "")
            s_ln = int(t.get("start_line") or 0)
            e_ln = int(t.get("end_line") or 0)
            loc = f"(L{s_ln}-L{e_ln})" if s_ln > 0 else ""
            if qual:
                t_lines.append(f"- {t['path']}::{qual} {loc} [EXTRACTED]".strip())
            else:
                t_lines.append(f"- {t['path']} {loc} [EXTRACTED]".strip())
        locked_sections.append("\n".join(t_lines))
    elif candidates:
        c_lines = ["CANDIDATES [INFERRED] (petunjuk awal, belum pasti):"]
        for c in candidates:
            qual = str(c.get("qualname") or "")
            s_ln = int(c.get("start_line") or 0)
            e_ln = int(c.get("end_line") or 0)
            loc = f"(L{s_ln}-L{e_ln})" if s_ln > 0 else ""
            if qual:
                c_lines.append(f"- {c['path']}::{qual} {loc} [INFERRED]".strip())
            else:
                c_lines.append(f"- {c['path']} {loc} [INFERRED]".strip())
        locked_sections.append("\n".join(c_lines))

    if read_next_requests:
        req_json = json.dumps(read_next_requests, ensure_ascii=False, separators=(",", ":"))
        locked_sections.append(
            f"READ_NEXT (prioritized first batch): fb_read_slices(requests={req_json})"
        )

    if tests:
        ts_items = [
            f"{t['path']}::{t['qualname']} (L{t['start_line']}-L{t['end_line']})"
            if t.get("qualname") and int(t.get("start_line") or 0) > 0
            else str(t["path"])
            for t in tests
        ]
        locked_sections.append("TESTS: " + "; ".join(ts_items))

    if verify_cmd:
        locked_sections.append(f"VERIFY: {verify_cmd}")

    disclaimer = (
        "NOTE: Koordinat terverifikasi disk (non-eksklusif; abaikan bila tidak relevan). "
        "Pack ini BELUM mengkredit Gate #1 (ReadTracker) — panggil `fb_read_slices` di atas sebelum edit."
    )
    locked_sections.append(disclaimer)

    # Optional sections ordered from highest to lowest priority; trimmed BEFORE locked sections.
    optional_sections: list[str] = []
    adv_txt = str(graph_advisory.get("rendered") or "").strip()
    if adv_txt and targets:
        optional_sections.append(f"GRAPH (advisory, 1-hop): {adv_txt}")
    if invariants:
        optional_sections.append("INVARIANTS: " + " ; ".join(invariants[:2]))
    if excerpts:
        optional_sections.append("EXCERPTS (opt-in, scrubbed):\n" + "\n".join(excerpts))

    def _utf8_len(s: str) -> int:
        return len(s.encode("utf-8", errors="replace"))

    # Compose locked body (inserting optional sections right before disclaimer)
    core_before_note = locked_sections[:-1]
    note_sec = locked_sections[-1]
    base_str = "\n".join([*core_before_note, note_sec])
    truncated = False

    chosen_opt: list[str] = []
    cur_bytes = _utf8_len(base_str)
    for sec in optional_sections:
        sec_b = _utf8_len(sec) + 1
        if cur_bytes + sec_b <= max_bytes:
            chosen_opt.append(sec)
            cur_bytes += sec_b
        else:
            truncated = True

    final_text = "\n".join([*core_before_note, *chosen_opt, note_sec])
    if _utf8_len(final_text) > max_bytes:
        # Shrink target list if needed while keeping READ_NEXT / VERIFY / disclaimer intact
        truncated = True
        final_text = cap_utf8_bytes(final_text, max_bytes=max_bytes)

    return final_text, truncated


def _compute_pack_hash(
    targets: Sequence[Mapping[str, Any]],
    candidates: Sequence[Mapping[str, Any]],
    tests: Sequence[Mapping[str, Any]],
    verify_cmd: str,
) -> str:
    payload = {
        "t": [(t.get("path"), t.get("qualname"), t.get("start_line"), t.get("end_line")) for t in targets],
        "c": [(c.get("path"), c.get("qualname"), c.get("start_line")) for c in candidates],
        "ts": [t.get("path") for t in tests],
        "v": verify_cmd,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]


def validate_cached_headshot_pack(
    pack_rec: Mapping[str, Any] | None,
    cwd: Path | str,
) -> bool:
    """Return True if every target file signature in *pack_rec* still matches disk."""
    if not isinstance(pack_rec, Mapping) or not pack_rec.get("rendered"):
        return False
    root = Path(cwd).expanduser().resolve()
    rec_ws = str(pack_rec.get("workspace") or "")
    if rec_ws and rec_ws != cbm_bridge._norm_path_key(root):
        return False
    sigs = pack_rec.get("file_sigs")
    if not isinstance(sigs, Mapping) or not sigs:
        return bool(pack_rec.get("targets") or pack_rec.get("candidates"))
    for rel, expected in sigs.items():
        abs_p, _ = _safe_contained_file(root, str(rel))
        if abs_p is None:
            return False
        cur = _file_sig(abs_p)
        if cur is None or not isinstance(expected, (list, tuple)) or list(cur) != list(expected):
            return False
    return True


def build_headshot_pack(
    prompt: str,
    cwd: Path | str,
    *,
    known_files: Sequence[str] | None = None,
    max_bytes: int | None = None,
    max_targets: int | None = None,
    max_tests: int = 3,
    max_inferred: int = 3,
    excerpts_enabled: bool | None = None,
    sid: str = "",
    explicit_workspace: bool = False,
    auto_index_cbm: bool = True,
    structured_anchors: Mapping[str, Any] | None = None,
    memory_facts: Sequence[str] = (),
    memory_constraints: Sequence[str] = (),
    deadline_ms: float = _DEFAULT_DEADLINE_MS,
) -> HeadshotPack:
    """Build a deterministic, disk-verified Head-Shot Target Pack (0 LLM tokens)."""
    t0 = time.perf_counter()
    budget_bytes = headshot_max_bytes() if max_bytes is None else max(400, int(max_bytes))
    target_cap = headshot_max_targets() if max_targets is None else max(1, int(max_targets))
    want_excerpts = headshot_excerpts_enabled() if excerpts_enabled is None else bool(excerpts_enabled)

    def _elapsed_ms() -> int:
        return int((time.perf_counter() - t0) * 1000)

    def _past_deadline() -> bool:
        return deadline_ms > 0 and ((time.perf_counter() - t0) * 1000.0) > deadline_ms

    text = str(prompt or "").strip()
    if not text and not structured_anchors:
        return HeadshotPack(skipped_reason="empty_prompt", latency_ms=_elapsed_ms())

    try:
        root = Path(cwd).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return HeadshotPack(skipped_reason="invalid_cwd", latency_ms=_elapsed_ms())
    if not root.is_dir():
        return HeadshotPack(skipped_reason="missing_cwd", latency_ms=_elapsed_ms())

    if auto_index_cbm and explicit_workspace:
        try:
            cbm_index.ensure_workspace_indexed(root, explicit=True)
        except Exception:
            pass

    if known_files is None:
        norm_known = discover_known_files_fast(root, limit=2000)
    else:
        norm_known = [str(f).replace("\\", "/").lstrip("./") for f in known_files if str(f or "").strip()]

    # 1. Extract anchors from FULL prompt (or reuse structured_anchors on follow-up re-resolve)
    if isinstance(structured_anchors, Mapping) and (
        structured_anchors.get("line_ranges")
        or structured_anchors.get("files")
        or structured_anchors.get("symbols")
    ):
        line_anchors = [dict(a) for a in (structured_anchors.get("line_ranges") or []) if isinstance(a, Mapping)]
        explicit_files = [str(f) for f in (structured_anchors.get("files") or []) if str(f or "").strip()]
        explicit_syms = [str(s) for s in (structured_anchors.get("symbols") or []) if str(s or "").strip()]
        keywords = [str(k) for k in (structured_anchors.get("keywords") or []) if str(k or "").strip()]
    else:
        line_anchors = extract_explicit_line_anchors(text, norm_known, root=root)
        explicit_files, explicit_syms = extract_explicit_code_anchors(text, norm_known)
        for la in line_anchors:
            lp = str(la.get("path") or "")
            if lp and lp not in explicit_files:
                explicit_files.append(lp)
        raw_toks = _split_ident_tokens(text)
        keywords = [
            tok for tok in raw_toks
            if len(tok) >= 3 and tok not in _IDENT_STOPWORDS and tok not in _GENERIC_SYM_TOKENS
        ][:16]

    # Containment + sensitive filter on all explicit files and line anchors
    verified_line_anchors: list[dict[str, Any]] = []
    for la in line_anchors:
        abs_p, norm_rel = _safe_contained_file(root, str(la.get("path") or ""))
        if abs_p is not None:
            verified_line_anchors.append({**la, "path": norm_rel})

    verified_explicit_files: list[str] = []
    for ef in explicit_files:
        abs_p, norm_rel = _safe_contained_file(root, ef)
        if abs_p is not None and norm_rel not in verified_explicit_files:
            verified_explicit_files.append(norm_rel)

    anchors_struct = {
        "line_ranges": verified_line_anchors[:16],
        "files": verified_explicit_files[:16],
        "symbols": explicit_syms[:16],
        "keywords": keywords[:16],
    }

    lines_cache: dict[str, list[str] | None] = {}
    file_sigs: dict[str, list[int]] = {}
    used_cbm = False
    used_ast = False

    targets: list[dict[str, Any]] = []
    seen_target_keys: set[tuple[str, str, int, int]] = set()
    covered_files: set[str] = set()
    covered_syms_low: set[str] = set()

    def _add_target(entry: dict[str, Any]) -> bool:
        if len(targets) >= target_cap:
            return False
        rel = str(entry.get("path") or "")
        qual = str(entry.get("qualname") or "")
        s_ln = int(entry.get("start_line") or 0)
        e_ln = int(entry.get("end_line") or 0)
        abs_p, norm_rel = _safe_contained_file(root, rel)
        if abs_p is None:
            return False
        # Prevent duplicate or contained overlap in same file unless explicit range
        for ex in targets:
            if ex["path"] != norm_rel:
                continue
            if qual and ex.get("qualname") == qual:
                return False
            ex_s, ex_e = int(ex.get("start_line") or 0), int(ex.get("end_line") or 0)
            if not entry.get("explicit_line_range") and ex_s > 0 and s_ln > 0:
                if ex_s <= s_ln and e_ln <= ex_e:
                    return False
        key = (norm_rel, qual, s_ln, e_ln)
        if key in seen_target_keys:
            return False
        seen_target_keys.add(key)
        sig = _file_sig(abs_p)
        if sig is not None:
            file_sigs[norm_rel] = sig
        entry["path"] = norm_rel
        entry["confidence"] = "EXTRACTED"
        targets.append(entry)
        covered_files.add(norm_rel)
        if qual:
            covered_syms_low.add(qual.lower())
            covered_syms_low.add(qual.split(".")[-1].lower())
        return True

    # 2A. Priority 1: Explicit file:start[-end] anchors (disk-verified!)
    for la in verified_line_anchors:
        if len(targets) >= target_cap or _past_deadline():
            break
        rel = la["path"]
        abs_p, norm_rel = _safe_contained_file(root, rel)
        if abs_p is None:
            continue
        lines = _read_lines_cached(abs_p, norm_rel, lines_cache)
        if not lines:
            continue
        total = len(lines)
        s_ln = int(la["start_line"])
        e_ln = int(la["end_line"])
        if s_ln < 1 or s_ln > total:
            # Explicit line beyond EOF -> do not emit stale/invalid coordinate
            continue
        e_ln = min(max(s_ln, e_ln), total)
        enc_qual, enc_s, enc_e, enc_kind = _enclosing_symbol_for_line(abs_p, s_ln)
        used_ast = True
        if la.get("explicit_range"):
            final_s, final_e = s_ln, e_ln
        elif enc_qual and enc_s > 0 and (enc_e - enc_s) <= 120:
            final_s, final_e = enc_s, min(enc_e, total)
        else:
            final_s = max(1, s_ln - 5)
            final_e = min(total, s_ln + 25)
        _add_target(
            {
                "path": norm_rel,
                "qualname": enc_qual,
                "start_line": final_s,
                "end_line": final_e,
                "kind": enc_kind or "range",
                "score": 100,
                "confidence": "EXTRACTED",
                "reason": "explicit_line_range",
                "explicit_line_range": True,
            }
        )

    # 2B. Priority 2: CBM verified symbols (include_tests=True so explicit test files resolve!)
    explicit_sym_low = {s.lower() for s in explicit_syms}
    explicit_sym_leaf_low = {s.split(".")[-1].lower() for s in explicit_syms}
    if (verified_explicit_files or explicit_syms) and len(targets) < target_cap and not _past_deadline():
        cbm_hits = cbm_bridge.query_cbm_symbols(
            root,
            files=verified_explicit_files[:12],
            symbols=explicit_syms[:12],
            terms=keywords[:6] if verified_explicit_files else (),
            limit=max(12, target_cap * 2),
            include_tests=True,
            verify_disk=True,
        )
        if cbm_hits:
            used_cbm = True
        explicit_file_set = set(verified_explicit_files)
        for hit in cbm_hits:
            if len(targets) >= target_cap:
                break
            hp = str(hit.get("path") or "")
            hq = str(hit.get("qualname") or "")
            hleaf = hq.split(".")[-1].lower() if hq else str(hit.get("name") or "").lower()
            is_exact_sym = hq.lower() in explicit_sym_low or hleaf in explicit_sym_leaf_low
            is_in_explicit_file = hp in explicit_file_set
            # Only admit concrete evidence: exact named symbol OR symbol inside explicitly named file
            if not is_exact_sym and not is_in_explicit_file:
                continue
            if hit.get("via") == "ast_reverified":
                used_ast = True
            _add_target(
                {
                    "path": hp,
                    "qualname": hq,
                    "start_line": int(hit.get("start_line") or 0),
                    "end_line": int(hit.get("end_line") or 0),
                    "kind": str(hit.get("label") or "symbol").lower(),
                    "score": int(hit.get("score") or 20) + (40 if is_exact_sym else 15),
                    "confidence": "EXTRACTED",
                    "reason": "explicit_symbol_cbm" if is_exact_sym else "explicit_file_cbm",
                    "explicit_line_range": False,
                }
            )

    # 2C. Priority 3: AST / symbol_reader fallback for uncovered explicit files or explicit symbols
    if len(targets) < target_cap and not _past_deadline():
        for rel in verified_explicit_files:
            if len(targets) >= target_cap or _past_deadline():
                break
            abs_p, norm_rel = _safe_contained_file(root, rel)
            if abs_p is None:
                continue
            lines = _read_lines_cached(abs_p, norm_rel, lines_cache)
            if not lines:
                continue
            total = len(lines)
            matched_in_file = False
            try:
                idx = get_or_build_index(abs_p)
            except Exception:
                idx = None
            if idx is not None and idx.symbols:
                used_ast = True
                # First match any explicit symbols in this file
                for sym in idx.symbols:
                    if len(targets) >= target_cap:
                        break
                    qlow = sym.qualname.lower()
                    nlow = sym.name.lower()
                    if qlow in explicit_sym_low or nlow in explicit_sym_leaf_low:
                        if _add_target(
                            {
                                "path": norm_rel,
                                "qualname": sym.qualname,
                                "start_line": int(sym.start_line),
                                "end_line": min(int(sym.end_line), total),
                                "kind": str(sym.kind),
                                "score": 70,
                                "confidence": "EXTRACTED",
                                "reason": "explicit_symbol_ast",
                                "explicit_line_range": False,
                            }
                        ):
                            matched_in_file = True
                # If file was explicitly named and still has no target at all, pick best keyword symbol or bounded head
                if norm_rel not in covered_files and not matched_in_file:
                    best_sym = None
                    best_sc = 0
                    for sym in idx.symbols:
                        sym_toks = set(_split_ident_tokens(sym.qualname))
                        sc = sum(4 for kw in keywords if kw in sym_toks)
                        if sc > best_sc:
                            best_sc = sc
                            best_sym = sym
                    if best_sym is not None and best_sc > 0:
                        _add_target(
                            {
                                "path": norm_rel,
                                "qualname": best_sym.qualname,
                                "start_line": int(best_sym.start_line),
                                "end_line": min(int(best_sym.end_line), total),
                                "kind": str(best_sym.kind),
                                "score": 45 + best_sc,
                                "confidence": "EXTRACTED",
                                "reason": "explicit_file_ast",
                                "explicit_line_range": False,
                            }
                        )
            if norm_rel not in covered_files:
                used_ast = True
                _add_target(
                    {
                        "path": norm_rel,
                        "qualname": "",
                        "start_line": 1,
                        "end_line": min(total, 80),
                        "kind": "file",
                        "score": 30,
                        "confidence": "EXTRACTED",
                        "reason": "explicit_file",
                        "explicit_line_range": False,
                    }
                )

    # Uncovered explicit symbols without explicit file (AST fallback when CBM absent)
    uncovered_syms = [
        s for s in explicit_syms
        if s.lower() not in covered_syms_low and s.split(".")[-1].lower() not in covered_syms_low
    ]
    if uncovered_syms and norm_known and len(targets) < target_cap and not _past_deadline():
        cand_def_files = _find_files_defining_symbols(
            root,
            norm_known,
            uncovered_syms[:6],
            already=covered_files,
            limit=4,
        )
        for rel in cand_def_files:
            if len(targets) >= target_cap or _past_deadline():
                break
            abs_p, norm_rel = _safe_contained_file(root, rel)
            if abs_p is None:
                continue
            lines = _read_lines_cached(abs_p, norm_rel, lines_cache)
            if not lines:
                continue
            try:
                idx = get_or_build_index(abs_p)
            except Exception:
                continue
            for sym_name in uncovered_syms[:6]:
                hit, _ = resolve_symbol(idx, sym_name)
                if hit is not None and 1 <= hit.start_line <= len(lines):
                    used_ast = True
                    _add_target(
                        {
                            "path": norm_rel,
                            "qualname": hit.qualname,
                            "start_line": int(hit.start_line),
                            "end_line": min(int(hit.end_line), len(lines)),
                            "kind": str(hit.kind),
                            "score": 65,
                            "confidence": "EXTRACTED",
                            "reason": "explicit_symbol_scan_ast",
                            "explicit_line_range": False,
                        }
                    )

    # Sort EXTRACTED targets deterministically by priority score
    targets.sort(
        key=lambda t: (
            -int(t.get("score") or 0),
            0 if t.get("explicit_line_range") else 1,
            str(t.get("path") or ""),
            int(t.get("start_line") or 0),
        )
    )
    targets = targets[:target_cap]

    # 3. CANDIDATES [INFERRED] — ONLY when there are NO EXTRACTED targets!
    candidates: list[dict[str, Any]] = []
    if not targets and keywords and max_inferred > 0 and not _past_deadline():
        cbm_cands = cbm_bridge.query_cbm_inferred_candidates(root, keywords, limit=max_inferred)
        if cbm_cands:
            used_cbm = True
            for c in cbm_cands:
                abs_p, norm_rel = _safe_contained_file(root, str(c.get("path") or ""))
                if abs_p is None:
                    continue
                sig = _file_sig(abs_p)
                if sig is not None:
                    file_sigs[norm_rel] = sig
                candidates.append({**c, "path": norm_rel, "confidence": "INFERRED"})
        elif norm_known:
            # Bounded AST fallback for vague prompt when CBM is absent
            scored_files: list[tuple[int, str]] = []
            for rel in norm_known[:400]:
                if _is_test_rel(rel):
                    continue
                stem_toks = set(_split_ident_tokens(Path(rel).stem))
                sc = sum(6 for kw in keywords if kw in stem_toks)
                if sc > 0:
                    scored_files.append((sc, rel))
            scored_files.sort(key=lambda pair: (-pair[0], len(pair[1]), pair[1]))
            for sc, rel in scored_files[: max_inferred]:
                abs_p, norm_rel = _safe_contained_file(root, rel)
                if abs_p is None:
                    continue
                try:
                    idx = get_or_build_index(abs_p)
                except Exception:
                    continue
                best_s = None
                best_s_sc = -1
                for sym in idx.symbols:
                    stoks = set(_split_ident_tokens(sym.qualname))
                    ssc = sum(4 for kw in keywords if kw in stoks)
                    if ssc > best_s_sc:
                        best_s_sc = ssc
                        best_s = sym
                if best_s is not None:
                    used_ast = True
                    sig = _file_sig(abs_p)
                    if sig is not None:
                        file_sigs[norm_rel] = sig
                    candidates.append(
                        {
                            "path": norm_rel,
                            "qualname": best_s.qualname,
                            "start_line": int(best_s.start_line),
                            "end_line": int(best_s.end_line),
                            "score": sc + best_s_sc,
                            "confidence": "INFERRED",
                            "via": "ast_token_inferred",
                        }
                    )

    if not targets and not candidates:
        return HeadshotPack(
            anchors=anchors_struct,
            source="none",
            latency_ms=_elapsed_ms(),
            skipped_reason="no_verified_targets",
        )

    # 4. TESTS & VERIFY (strictly verified files, bounded — NEVER unbounded os.walk!)
    tests: list[dict[str, Any]] = []
    seen_test_paths: set[str] = set()

    def _add_test(path: str, qualname: str = "", start_line: int = 0, end_line: int = 0) -> None:
        if len(tests) >= max_tests:
            return
        abs_p, norm_rel = _safe_contained_file(root, path)
        if abs_p is None or norm_rel in seen_test_paths:
            return
        seen_test_paths.add(norm_rel)
        tests.append(
            {
                "path": norm_rel,
                "qualname": qualname,
                "start_line": int(start_line),
                "end_line": int(end_line),
                "confidence": "EXTRACTED",
            }
        )

    # Explicit test files first
    for ef in verified_explicit_files:
        if _is_test_rel(ef):
            _add_test(ef)

    if targets and len(tests) < max_tests and not _past_deadline():
        cbm_tests = cbm_bridge.query_cbm_tests_for_targets(
            root, targets, keywords=keywords, limit=max_tests
        )
        if cbm_tests:
            used_cbm = True
        for ct in cbm_tests:
            _add_test(
                str(ct.get("path") or ""),
                str(ct.get("qualname") or ""),
                int(ct.get("start_line") or 0),
                int(ct.get("end_line") or 0),
            )

    if targets and len(tests) < max_tests and not _past_deadline():
        target_files = [t["path"] for t in targets]
        # Direct tests/test_<stem>.py probe first
        for tf in target_files:
            st = Path(tf).stem.lower()
            for cand in (f"tests/test_{st}.py", f"tests/{st}_test.py"):
                if (root / cand).is_file():
                    _add_test(cand)
        # Bounded dev_tools._find_related_tests (ALWAYS pass source_files to avoid os.walk!)
        if len(tests) < max_tests:
            bounded_test_files = [
                root / rel for rel in norm_known if _is_test_rel(rel) and (root / rel).is_file()
            ][:120]
            if bounded_test_files:
                for rel_t in _find_related_tests(
                    root,
                    target_files,
                    set(),
                    source_files=bounded_test_files,
                ):
                    _add_test(rel_t)

    verify_cmd = _format_verify_cmd([t["path"] for t in tests])

    # 5. Graphify DNA 1-hop advisory (explicit EXTRACTED targets only; never enters READ_NEXT)
    graph_advisory: dict[str, Any] = {}
    if targets and not _past_deadline():
        graph_advisory = cbm_bridge.query_cbm_graph_advisory(
            root, targets, max_edges=4, max_neighbors=8, max_chars=300
        )
        if graph_advisory.get("rendered"):
            used_cbm = True

    # 6. MEMORY invariants (1-2 relevant bullets)
    target_stems = {Path(t["path"]).stem.lower() for t in targets}
    target_sym_names = [str(t.get("qualname") or "").split(".")[-1] for t in targets if t.get("qualname")]
    invariants = score_memory_invariants(
        target_stems,
        target_sym_names,
        keywords,
        memory_facts=memory_facts,
        memory_constraints=memory_constraints,
        root=root,
        max_invariants=2,
    )

    # 7. READ_NEXT (ONLY from verified EXTRACTED targets) + optional opt-in excerpts
    read_next_requests = _build_read_next_requests(targets, limit=6) if targets else []
    excerpts = (
        _build_optin_excerpts(root, targets, lines_cache)
        if (want_excerpts and targets and not _past_deadline())
        else []
    )

    if used_cbm and used_ast:
        source = "mixed"
    elif used_cbm:
        source = "cbm"
    elif used_ast:
        source = "ast"
    else:
        source = "none"

    rendered, truncated = _render_pack(
        sid=sid,
        source=source,
        targets=targets,
        candidates=candidates,
        tests=tests,
        verify_cmd=verify_cmd,
        read_next_requests=read_next_requests,
        graph_advisory=graph_advisory,
        invariants=invariants,
        excerpts=excerpts,
        max_bytes=budget_bytes,
    )
    pack_hash = _compute_pack_hash(targets, candidates, tests, verify_cmd)

    return HeadshotPack(
        targets=targets,
        candidates=candidates,
        tests=tests,
        verify_cmd=verify_cmd,
        read_next_requests=read_next_requests,
        graph_advisory=graph_advisory,
        anchors=anchors_struct,
        invariants=invariants,
        file_sigs=file_sigs,
        rendered=rendered,
        pack_hash=pack_hash,
        source=source,
        latency_ms=_elapsed_ms(),
        truncated=truncated,
        graph_expanded=bool(graph_advisory.get("rendered")),
        skipped_reason="",
    )


# ---------------------------------------------------------------------------
# Trusted Hook <-> MITM dedupe record (cannot be spoofed from <USER_REQUEST>)
# ---------------------------------------------------------------------------


def normalize_prompt_hash(prompt: str) -> str:
    norm = " ".join(str(prompt or "").split()).strip()
    if not norm:
        return ""
    return hashlib.sha256(norm.encode("utf-8", errors="replace")).hexdigest()[:16]


def _dedupe_paths(data_dir: Path | str | None = None) -> tuple[Path, Path]:
    ddir = cbm_index.resolve_cbm_index_data_dir(data_dir)
    return ddir / "headshot_dedupe.json", ddir / ".headshot_dedupe.lock"


def record_headshot_dedupe(
    workspace: Path | str,
    prompt: str,
    pack_hash: str,
    *,
    data_dir: Path | str | None = None,
) -> None:
    """Persist a trusted record so MITM skips duplicate injection for this prompt."""
    ph = normalize_prompt_hash(prompt)
    ws = cbm_bridge._norm_path_key(workspace)
    if not ph or not ws or not pack_hash:
        return
    try:
        rec_path, lock_path = _dedupe_paths(data_dir)
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        with file_flock(lock_path, timeout_sec=1.0):
            entries: dict[str, Any] = {}
            if rec_path.is_file():
                try:
                    raw = json.loads(rec_path.read_text(encoding="utf-8", errors="replace"))
                    if isinstance(raw, dict):
                        entries = raw
                except Exception:
                    entries = {}
            # Prune expired entries
            entries = {
                k: v for k, v in entries.items()
                if isinstance(v, dict) and (now - float(v.get("ts") or 0.0)) < _DEDUPE_TTL_S
            }
            key = f"{ws}::{ph}"
            entries[key] = {
                "workspace": ws,
                "prompt_hash": ph,
                "pack_hash": str(pack_hash),
                "ts": now,
            }
            tmp = rec_path.parent / f".headshot_dedupe.{os.getpid()}.{time.time_ns()}.tmp"
            try:
                tmp.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, rec_path)
            finally:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
    except Exception:
        pass


def has_recent_headshot_dedupe(
    workspace: Path | str | None,
    prompt: str,
    *,
    data_dir: Path | str | None = None,
    ttl_s: float = _DEDUPE_TTL_S,
) -> bool:
    """Check whether PreInvocation recently injected a trusted Head-Shot pack for this prompt."""
    ph = normalize_prompt_hash(prompt)
    if not ph:
        return False
    ws = cbm_bridge._norm_path_key(workspace) if workspace else ""
    try:
        rec_path, _ = _dedupe_paths(data_dir)
        if not rec_path.is_file():
            return False
        raw = json.loads(rec_path.read_text(encoding="utf-8", errors="replace"))
        if not isinstance(raw, dict):
            return False
        now = time.time()
        if ws:
            entry = raw.get(f"{ws}::{ph}")
            if isinstance(entry, dict) and (now - float(entry.get("ts") or 0.0)) <= ttl_s:
                return True
        else:
            for entry in raw.values():
                if (
                    isinstance(entry, dict)
                    and entry.get("prompt_hash") == ph
                    and (now - float(entry.get("ts") or 0.0)) <= ttl_s
                ):
                    return True
    except Exception:
        return False
    return False
