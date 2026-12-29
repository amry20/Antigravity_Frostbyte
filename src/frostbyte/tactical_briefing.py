"""Deterministic Tactical Pointer Briefing + Scout hint verification.

Resolves explicit prompt anchors and optional flash-lite Scout lookup hints
against real workspace files and AST symbols on disk so the main AI receives
exact, zero-hallucination coordinates (``file::symbol (Lstart-Lend)``,
matching tests, narrow ``VERIFY`` command, and relevant ``MEMORY.md``
invariants) on Turn 1 without burning 2-4 blind search turns.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
import re
import time
from typing import Any, Mapping, Sequence

from .symbol_reader import build_index_from_bytes, get_or_build_index

_CODE_EXTS = frozenset({
    ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".go", ".rs", ".cs", ".java", ".kt", ".c", ".cc", ".cpp", ".h", ".hpp",
})
_MAX_SCAN_FILE_BYTES = 524_288
_MAX_FAST_SCAN_FILES = 320
_MAX_TEST_SCAN_FILES = 90
_MAX_AST_FILES = 12

_BACKTICK_TOK_RE = re.compile(r"`([^`\n]{2,120})`")
_FILE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_@%/\\])([A-Za-z0-9_./\\-]+\.(?:py|pyi|ts|tsx|js|jsx|go|rs|cs|java|c|cpp|h|json|toml|yaml|yml|md))(?:::\w+)?(?![A-Za-z0-9_])"
)
_QUAL_SYM_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_./\\-]*\.py)::([A-Za-z_][A-Za-z0-9_.]*)\b")
_SNAKE_IDENT_RE = re.compile(r"\b([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\b")
_CAMEL_IDENT_RE = re.compile(r"\b([A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*)\b")
_WORD_RE = re.compile(r"[A-Za-z0-9_]{3,}")

_IDENT_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "when", "where",
    "what", "why", "how", "are", "was", "were", "not", "but", "all", "can", "will",
    "true", "false", "none", "null", "auto", "main", "json", "jsonl", "http", "https",
    "yang", "dan", "untuk", "dengan", "dari", "pada", "tidak", "jangan", "bisa",
    "akan", "sudah", "belum", "masih", "kalau", "jika", "atau", "juga", "saja",
    "harus", "perlu", "kenapa", "mengapa", "apakah", "gimana", "bagaimana",
    "tolong", "coba", "buat", "buatkan", "cek", "periksa", "perbaiki", "ubah",
    "tambah", "tambahkan", "hapus", "audit", "semua", "setiap", "sekarang",
    "file", "code", "kode", "repo", "project", "proyek", "test", "tests", "pytest",
    "error", "errors", "bug", "fix", "issue", "token", "tokens", "turn", "turns",
    "prompt", "frostbyte", "read_only", "dry_run",
    "routine_tool", "tool_error", "high_think", "cache_drop", "prompt_tokens",
    "cached_tokens", "output_tokens", "uncached", "shaped", "stripped", "reasoning",
})

_GENERIC_SYM_TOKENS = frozenset({
    "model", "mode", "load", "save", "check", "get", "set", "run", "read", "write",
    "data", "config", "path", "line", "lines", "status", "info", "name", "value",
    "item", "items", "list", "dict", "text", "body", "make", "build", "parse", "init",
})


@dataclass
class TacticalBriefing:
    targets: list[dict[str, Any]] = field(default_factory=list)
    tests: list[dict[str, Any]] = field(default_factory=list)
    verify_cmd: str = ""
    invariants: list[str] = field(default_factory=list)
    focus: str = ""
    source: str = "none"  # "local_fast_path" | "scout_resolved" | "none"
    scout_terms_used: list[str] = field(default_factory=list)
    scout_terms_dropped: list[str] = field(default_factory=list)
    latency_ms: int = 0
    rendered: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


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


def _is_code_rel(rel: str) -> bool:
    return Path(rel).suffix.lower() in _CODE_EXTS


def _split_ident_tokens(text: str) -> list[str]:
    """Split camelCase/snake_case/path text into meaningful lowercase tokens."""
    expanded = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", text)
    raw = re.split(r"[^A-Za-z0-9]+", expanded.lower())
    out: list[str] = []
    seen: set[str] = set()
    for tok in raw:
        if len(tok) < 3 or tok in _IDENT_STOPWORDS:
            continue
        if tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


def _resolve_disk_rel(root: Path, candidate: str) -> str | None:
    """Resolve a workspace-relative path on disk even when ``known_files`` truncated it."""
    cand = str(candidate or "").strip().strip("`'\"()[]{}").replace("\\", "/").lstrip("./")
    if not cand or cand.startswith("/") or ".." in cand.split("/"):
        return None
    try:
        target = (root / cand).resolve()
        rel = target.relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return None
    if target.is_file() and (_is_code_rel(rel) or rel.lower().endswith(".md")):
        return rel
    return None


def _match_known_file(
    candidate: str,
    known_files: Sequence[str],
    *,
    root: Path | None = None,
) -> str | None:
    """Resolve a path or basename to an exact entry in ``known_files`` (0 hallucinations)."""
    cand = str(candidate or "").strip().strip("`'\"()[]{}").replace("\\", "/").lstrip("./")
    if not cand:
        return None
    cand_low = cand.lower()
    for fp in known_files:
        norm = fp.replace("\\", "/")
        if norm.lower() == cand_low:
            return norm
    suffix_hits = [
        fp.replace("\\", "/")
        for fp in known_files
        if fp.replace("\\", "/").lower().endswith("/" + cand_low)
    ]
    if len(suffix_hits) == 1:
        return suffix_hits[0]
    base_low = Path(cand_low).name
    if "." in base_low:
        base_hits = [
            fp.replace("\\", "/")
            for fp in known_files
            if Path(fp.replace("\\", "/")).name.lower() == base_low
        ]
        if len(base_hits) == 1:
            return base_hits[0]
        src_hits = [h for h in base_hits if not _is_test_rel(h)]
        if len(src_hits) == 1:
            return src_hits[0]
    if root is not None:
        return _resolve_disk_rel(root, cand)
    return None


def extract_explicit_code_anchors(
    prompt: str,
    known_files: Sequence[str],
) -> tuple[list[str], list[str]]:
    """Extract real workspace files and concrete code symbols explicitly named in ``prompt``."""
    text = str(prompt or "")
    matched_files: list[str] = []
    seen_files: set[str] = set()
    symbols: list[str] = []
    seen_syms: set[str] = set()

    def _add_file(raw_f: str) -> None:
        resolved = _match_known_file(raw_f, known_files)
        if resolved and resolved not in seen_files:
            seen_files.add(resolved)
            matched_files.append(resolved)

    def _add_sym(raw_s: str) -> None:
        clean = raw_s.strip().strip("()`'\".,:;").split("(", 1)[0]
        if not clean or len(clean) < 3 or len(clean) > 80:
            return
        if clean.lower() in _IDENT_STOPWORDS:
            return
        if "/" in clean or "\\" in clean or clean.endswith((".py", ".json", ".jsonl", ".md", ".toml")):
            return
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_.]*$", clean):
            return
        low = clean.lower()
        if low not in seen_syms:
            seen_syms.add(low)
            symbols.append(clean)

    for m in _QUAL_SYM_RE.finditer(text):
        _add_file(m.group(1))
        _add_sym(m.group(2))

    for m in _FILE_TOKEN_RE.finditer(text):
        _add_file(m.group(1))

    for m in _BACKTICK_TOK_RE.finditer(text):
        tok = m.group(1).strip()
        if "::" in tok:
            f_part, s_part = tok.split("::", 1)
            _add_file(f_part)
            _add_sym(s_part)
        elif "." in tok and _match_known_file(tok, known_files):
            _add_file(tok)
        elif " " not in tok:
            _add_sym(tok)

    text_no_files = _FILE_TOKEN_RE.sub(" ", _QUAL_SYM_RE.sub(" ", text))
    matched_stems = {Path(f).stem.lower() for f in matched_files}
    for m in _SNAKE_IDENT_RE.finditer(text_no_files):
        if m.group(1).lower() not in matched_stems:
            _add_sym(m.group(1))
    for m in _CAMEL_IDENT_RE.finditer(text_no_files):
        if m.group(1).lower() not in matched_stems:
            _add_sym(m.group(1))

    return matched_files, symbols


def has_strong_local_anchors(prompt: str, known_files: Sequence[str]) -> bool:
    """Return True when ``prompt`` explicitly names at least one repo file or code symbol."""
    files, syms = extract_explicit_code_anchors(prompt, known_files)
    return bool(files or syms)


def _trim_line(text: str, limit: int) -> str:
    s = " ".join(str(text or "").split()).strip()
    if len(s) <= limit:
        return s
    cut = s[: limit - 1]
    sp = cut.rfind(" ")
    if sp > int(limit * 0.6):
        cut = cut[:sp]
    return cut.rstrip(" ,;:-") + "…"


def _safe_read_bytes(path: Path) -> bytes | None:
    try:
        st = path.stat()
        if st.st_size <= 0 or st.st_size > _MAX_SCAN_FILE_BYTES:
            return None
        raw = path.read_bytes()
        if b"\x00" in raw[:4096]:
            return None
        return raw
    except OSError:
        return None


def _find_files_defining_symbols(
    cwd: Path,
    source_files: Sequence[str],
    symbols: Sequence[str],
    *,
    already: set[str],
    limit: int = 6,
) -> list[str]:
    """Fast bounded byte search for repo files defining explicit/scout symbols."""
    clean_syms = [s.split(".")[-1] for s in symbols if len(s.split(".")[-1]) >= 3][:12]
    if not clean_syms:
        return []
    needles = [
        (sym, re.compile(rf"(?m)^[ \t]*(?:async[ \t]+)?(?:def|class|function|func|fn)\s+{re.escape(sym)}\b".encode("utf-8")))
        for sym in clean_syms
    ]
    found: list[str] = []
    seen = set(already)
    ordered = sorted(source_files, key=lambda p: (0 if p.startswith("src/") else 1, len(p)))
    for rel in ordered[:_MAX_FAST_SCAN_FILES]:
        if rel in seen:
            continue
        raw = _safe_read_bytes(cwd / rel)
        if not raw:
            continue
        for _sym, pat in needles:
            if pat.search(raw):
                seen.add(rel)
                found.append(rel)
                break
        if len(found) >= limit:
            break
    return found


def build_tactical_briefing(
    prompt: str,
    *,
    cwd: Path | str,
    known_files: Sequence[str],
    memory_facts: Sequence[str] = (),
    memory_constraints: Sequence[str] = (),
    scout_hints: Mapping[str, Any] | None = None,
    max_targets: int = 4,
    max_tests: int = 2,
    max_invariants: int = 2,
    max_chars: int = 750,
    one_line: bool = False,
) -> TacticalBriefing:
    """Resolve prompt + optional Scout hints into a compact, 100% disk-verified briefing."""
    t0 = time.perf_counter()
    root = Path(cwd).resolve()
    if not root.is_dir() or not known_files:
        return TacticalBriefing(latency_ms=int((time.perf_counter() - t0) * 1000))

    norm_files = [fp.replace("\\", "/") for fp in known_files]
    source_files = [fp for fp in norm_files if _is_code_rel(fp) and not _is_test_rel(fp)]
    test_files = [fp for fp in norm_files if _is_code_rel(fp) and _is_test_rel(fp)]

    explicit_files, explicit_symbols = extract_explicit_code_anchors(prompt, norm_files)
    prompt_tokens = _split_ident_tokens(prompt)
    try:
        from .prompt_improve import _extract_goal_keywords

        for kw in sorted(_extract_goal_keywords(prompt)):
            for tok in _split_ident_tokens(kw):
                if tok not in prompt_tokens:
                    prompt_tokens.append(tok)
    except Exception:
        pass

    scout_files_verified: list[str] = []
    scout_symbols: list[str] = []
    scout_terms: list[str] = []
    scout_used: list[str] = []
    scout_dropped: list[str] = []
    scout_focus = ""
    has_scout = False

    if isinstance(scout_hints, Mapping):
        raw_s_files = scout_hints.get("target_files") or []
        raw_s_syms = scout_hints.get("target_symbols") or []
        raw_s_terms = scout_hints.get("lookup_terms") or []
        scout_focus = _trim_line(str(scout_hints.get("focus") or ""), 150)

        for item in raw_s_files if isinstance(raw_s_files, list) else []:
            cand = str(item or "").strip()
            if not cand:
                continue
            has_scout = True
            resolved = _match_known_file(cand, norm_files, root=root)
            if resolved:
                if resolved not in scout_files_verified:
                    scout_files_verified.append(resolved)
                if cand not in scout_used:
                    scout_used.append(cand)
            else:
                if cand not in scout_dropped:
                    scout_dropped.append(cand)

        for item in raw_s_syms if isinstance(raw_s_syms, list) else []:
            cand = str(item or "").strip().strip("()`'\"")
            if not cand or len(cand) < 3 or not re.match(r"^[A-Za-z_][A-Za-z0-9_.]*$", cand):
                continue
            has_scout = True
            if cand not in scout_symbols:
                scout_symbols.append(cand)

        for item in raw_s_terms if isinstance(raw_s_terms, list) else []:
            for tok in _split_ident_tokens(str(item or "")):
                has_scout = True
                if tok not in scout_terms:
                    scout_terms.append(tok)

    for sf in scout_files_verified:
        if sf not in norm_files:
            norm_files.append(sf)
        if _is_code_rel(sf):
            if _is_test_rel(sf):
                if sf not in test_files:
                    test_files.append(sf)
            elif sf not in source_files:
                source_files.append(sf)

    all_keywords = list(dict.fromkeys(prompt_tokens + scout_terms))
    all_symbols = list(dict.fromkeys(explicit_symbols + scout_symbols))
    all_sym_tokens = list(dict.fromkeys(t for s in all_symbols for t in _split_ident_tokens(s)))
    explicit_file_set = set(explicit_files)
    scout_file_set = set(scout_files_verified)
    explicit_sym_low = {s.lower() for s in explicit_symbols}
    scout_sym_low = {s.lower() for s in scout_symbols}
    explicit_leaf_low = {s.split(".")[-1].lower() for s in explicit_symbols}
    scout_leaf_low = {s.split(".")[-1].lower() for s in scout_symbols}

    scored_files: list[tuple[int, str]] = []
    for rel in source_files:
        sc = 0
        is_src_core = rel.startswith("src/")
        if rel in explicit_file_set:
            sc += 14
        if rel in scout_file_set:
            sc += 10 if is_src_core else 5
        stem_tokens = set(_split_ident_tokens(Path(rel).stem))
        path_low = rel.lower()
        for tok in all_sym_tokens:
            if tok in stem_tokens:
                sc += 4
            elif tok in path_low:
                sc += 2
        for kw in all_keywords:
            if kw in stem_tokens:
                sc += 3
            elif kw in path_low:
                sc += 1
        if sc > 0 and is_src_core:
            sc += 2
        if sc > 0:
            scored_files.append((sc, rel))

    scored_files.sort(key=lambda pair: (-pair[0], len(pair[1]), pair[1]))
    cand_files = [rel for _, rel in scored_files[:_MAX_AST_FILES]]
    file_score_map = dict((rel, sc) for sc, rel in scored_files)

    if all_symbols and len(cand_files) < _MAX_AST_FILES:
        extra_def_files = _find_files_defining_symbols(
            root,
            source_files,
            all_symbols,
            already=set(cand_files),
            limit=_MAX_AST_FILES - len(cand_files),
        )
        for ef in extra_def_files:
            cand_files.append(ef)
            file_score_map.setdefault(ef, 8)

    sym_candidates: list[tuple[int, dict[str, Any]]] = []
    resolved_scout_syms: set[str] = set()

    for rel in cand_files[:_MAX_AST_FILES]:
        fpath = root / rel
        raw = _safe_read_bytes(fpath)
        if not raw:
            continue
        try:
            syms = build_index_from_bytes(str(fpath), raw).symbols
        except (ValueError, RecursionError):
            syms = []
        f_sc = file_score_map.get(rel, 0)
        best_in_file = 0

        for sym in syms:
            name_low = sym.name.lower()
            qual_low = sym.qualname.lower()
            sym_toks = set(_split_ident_tokens(sym.qualname))
            sig_toks = set(_split_ident_tokens(getattr(sym, "sig", "") or ""))
            sc = 0
            if name_low in explicit_sym_low or qual_low in explicit_sym_low or name_low in explicit_leaf_low:
                sc += 24
            if name_low in scout_sym_low or qual_low in scout_sym_low or name_low in scout_leaf_low:
                sc += 18
                resolved_scout_syms.add(name_low)
                resolved_scout_syms.add(qual_low)
            for tok in all_sym_tokens:
                if tok in sym_toks:
                    sc += 1 if tok in _GENERIC_SYM_TOKENS else 5
            for kw in all_keywords:
                if kw in sym_toks:
                    sc += 1 if kw in _GENERIC_SYM_TOKENS else 3
                elif len(kw) >= 4 and kw in sig_toks:
                    sc += 1 if kw in _GENERIC_SYM_TOKENS else 2
            if sc >= 4 and f_sc >= 10:
                sc += 4
            if sc >= 6:
                best_in_file = max(best_in_file, sc)
                sym_candidates.append((
                    sc,
                    {
                        "path": rel,
                        "qualname": sym.qualname,
                        "start_line": int(sym.start_line),
                        "end_line": int(sym.end_line),
                        "kind": str(sym.kind),
                        "score": sc,
                    },
                ))

        if best_in_file == 0 and (rel in explicit_file_set or (rel in scout_file_set and rel.startswith("src/"))):
            total_lines = raw.count(b"\n") + 1
            sym_candidates.append((
                max(5, min(f_sc, 8)),
                {
                    "path": rel,
                    "qualname": "",
                    "start_line": 1,
                    "end_line": min(total_lines, 120),
                    "kind": "file",
                    "score": max(5, min(f_sc, 8)),
                },
            ))

    for s in scout_symbols:
        s_low = s.lower()
        if s_low in resolved_scout_syms or s_low.split(".")[-1] in resolved_scout_syms:
            if s not in scout_used:
                scout_used.append(s)
        else:
            if s not in scout_dropped:
                scout_dropped.append(s)

    sym_candidates.sort(key=lambda item: (-item[0], item[1]["path"], item[1]["start_line"]))
    top_sym_score = sym_candidates[0][0] if sym_candidates else 0
    min_keep_score = max(12, top_sym_score // 2) if top_sym_score >= 24 else 5
    pinned_keys: set[tuple[str, str]] = set()
    for _sc, tgt in sym_candidates:
        if not tgt["qualname"]:
            continue
        low_q = tgt["qualname"].lower()
        low_n = low_q.split(".")[-1]
        if (
            low_q in explicit_sym_low
            or low_n in explicit_leaf_low
            or low_q in scout_sym_low
            or low_n in scout_leaf_low
        ):
            pinned_keys.add((tgt["path"], tgt["qualname"]))
    targets: list[dict[str, Any]] = []
    seen_target_keys: set[tuple[str, str]] = set()
    per_file_count: dict[str, int] = {}

    def _take_target(tgt: dict[str, Any]) -> bool:
        key = (tgt["path"], tgt["qualname"])
        if key in seen_target_keys or per_file_count.get(tgt["path"], 0) >= 2:
            return False
        seen_target_keys.add(key)
        per_file_count[tgt["path"]] = per_file_count.get(tgt["path"], 0) + 1
        targets.append(tgt)
        return len(targets) >= max_targets

    for _sc, tgt in sym_candidates:
        if (tgt["path"], tgt["qualname"]) in pinned_keys and _take_target(tgt):
            break
    if len(targets) < max_targets:
        for sc, tgt in sym_candidates:
            if sc < min_keep_score:
                break
            if _take_target(tgt):
                break

    target_stems = {Path(t["path"]).stem.lower() for t in targets}
    target_sym_names = [t["qualname"].split(".")[-1] for t in targets if t["qualname"]]
    # Always include direct disk test_<stem>.py files and tests/ directory even if repo_map truncated known_files
    test_pool_set = set(test_files)
    for st in target_stems:
        for rel_cand in (f"tests/test_{st}.py", f"tests/{st}_test.py"):
            if rel_cand not in test_pool_set and (root / rel_cand).is_file():
                test_pool_set.add(rel_cand)
                test_files.append(rel_cand)
    tests_dir = root / "tests"
    if tests_dir.is_dir() and len(test_files) < _MAX_TEST_SCAN_FILES:
        for tf in sorted(tests_dir.glob("test_*.py"))[:_MAX_TEST_SCAN_FILES]:
            rel_tf = f"tests/{tf.name}"
            if rel_tf not in test_pool_set:
                test_pool_set.add(rel_tf)
                test_files.append(rel_tf)

    scored_tests: list[tuple[int, str]] = []
    has_direct_stem_test = False
    for trel in test_files:
        sc = 0
        if trel in explicit_file_set:
            sc += 18
        if trel in scout_file_set:
            sc += 12
        tstem = Path(trel).stem.lower()
        tstem_core = tstem.removeprefix("test_").removesuffix("_test")
        if tstem_core in target_stems:
            sc += 16
            has_direct_stem_test = True
        t_tokens = set(_split_ident_tokens(tstem))
        for st in target_stems:
            if st in t_tokens or any(part in t_tokens for part in st.split("_") if len(part) >= 4):
                sc += 5
        for kw in all_keywords:
            if kw in t_tokens:
                sc += 2
        if sc > 0:
            scored_tests.append((sc, trel))

    if not has_direct_stem_test and target_sym_names:
        scan_needles = [s.encode("utf-8") for s in target_sym_names[:4] if len(s) >= 5]
        existing_test_scores = {trel: sc for sc, trel in scored_tests}
        for trel in test_files[:_MAX_TEST_SCAN_FILES]:
            raw = _safe_read_bytes(root / trel)
            if not raw:
                continue
            hits = sum(1 for nd in scan_needles if nd in raw)
            if hits > 0:
                existing_test_scores[trel] = existing_test_scores.get(trel, 0) + hits * 10
        scored_tests = [(sc, trel) for trel, sc in existing_test_scores.items()]

    scored_tests.sort(key=lambda pair: (-pair[0], len(pair[1]), pair[1]))
    top_test_score = scored_tests[0][0] if scored_tests else 0
    if top_test_score >= 10:
        scored_tests = [(sc, trel) for sc, trel in scored_tests if sc >= max(6, top_test_score // 2)]
    tests: list[dict[str, Any]] = []
    verify_test_files: list[str] = []
    for _sc, trel in scored_tests[: max(max_tests, 3)]:
        tpath = root / trel
        raw = _safe_read_bytes(tpath)
        if not raw:
            continue
        if trel not in verify_test_files:
            verify_test_files.append(trel)
        matched_test_sym = None
        try:
            tsyms = build_index_from_bytes(str(tpath), raw).symbols
        except (ValueError, RecursionError):
            tsyms = []
        best_tsc = 0
        for tsym in tsyms:
            if not tsym.name.startswith("test_"):
                continue
            ttoks = set(_split_ident_tokens(tsym.name))
            tsc = 0
            for sname in target_sym_names:
                for tok in _split_ident_tokens(sname):
                    if tok in ttoks:
                        tsc += 4
            for kw in all_keywords:
                if kw in ttoks:
                    tsc += 2
            if tsc > best_tsc:
                best_tsc = tsc
                matched_test_sym = tsym
        if len(tests) < max_tests:
            if matched_test_sym is not None and best_tsc >= 4:
                tests.append({
                    "path": trel,
                    "qualname": matched_test_sym.qualname,
                    "start_line": int(matched_test_sym.start_line),
                    "end_line": int(matched_test_sym.end_line),
                })
            else:
                tests.append({
                    "path": trel,
                    "qualname": "",
                    "start_line": 0,
                    "end_line": 0,
                })

    verify_cmd = ""
    if verify_test_files:
        verify_cmd = "python -m pytest -q " + " ".join(verify_test_files[:2])

    inv_tokens = set(all_keywords) | target_stems | {s.lower() for s in target_sym_names}
    inv_scored: list[tuple[int, str]] = []
    seen_inv: set[str] = set()
    for is_constraint, pool in ((True, memory_constraints), (False, memory_facts)):
        for raw_line in pool:
            clean = _trim_line(raw_line, 130)
            if not clean:
                continue
            low = clean.lower()
            if low in seen_inv:
                continue
            sc = 0
            if any(st and len(st) >= 4 and st in low for st in target_stems):
                sc += 6
            if any(sn and len(sn) >= 5 and sn.lower() in low for sn in target_sym_names):
                sc += 8
            kw_hits = sum(1 for kw in inv_tokens if len(kw) >= 4 and kw in low)
            if kw_hits >= 2:
                sc += kw_hits * 2
            if is_constraint and sc > 0:
                sc += 2
            if sc >= 6:
                seen_inv.add(low)
                inv_scored.append((sc, clean))
    inv_scored.sort(key=lambda pair: -pair[0])
    invariants = [ln for _, ln in inv_scored[:max_invariants]]

    if not targets and not tests:
        return TacticalBriefing(
            source="none",
            scout_terms_used=scout_used,
            scout_terms_dropped=scout_dropped,
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )

    source = "scout_resolved" if (has_scout and scout_used) else "local_fast_path"
    if one_line:
        segments: list[str] = []
        if targets:
            t_strs = [
                f"{t['path']}::{t['qualname']} (L{t['start_line']}-L{t['end_line']})"
                if t["qualname"]
                else f"{t['path']} (L{t['start_line']}-L{t['end_line']})"
                for t in targets[:3]
            ]
            segments.append(f"TARGETS ({source}): " + "; ".join(t_strs))
        if scout_focus:
            segments.append(f"FOCUS: {scout_focus}")
        if tests:
            ts_strs = [
                f"{t['path']}::{t['qualname']} (L{t['start_line']}-L{t['end_line']})"
                if t["qualname"]
                else t["path"]
                for t in tests[:2]
            ]
            segments.append("TESTS: " + "; ".join(ts_strs))
        if verify_cmd:
            segments.append(f"VERIFY: {verify_cmd}")
        if invariants:
            segments.append("INVARIANTS: " + _trim_line(invariants[0], 110))
        joined = " | ".join(segments)
        rendered = _trim_line(joined, max_chars) if joined else ""
    else:
        lines: list[str] = [f"[Briefing Koordinat | {source}, non-eksklusif]"]
        if scout_focus:
            lines.append(f"FOCUS: {scout_focus}")
        if targets:
            lines.append("TARGETS:")
            for t in targets:
                if t["qualname"]:
                    lines.append(f"- {t['path']}::{t['qualname']} (L{t['start_line']}-L{t['end_line']})")
                else:
                    lines.append(f"- {t['path']} (L{t['start_line']}-L{t['end_line']})")
        if tests:
            lines.append("TESTS:")
            for t in tests:
                if t["qualname"]:
                    lines.append(f"- {t['path']}::{t['qualname']} (L{t['start_line']}-L{t['end_line']})")
                else:
                    lines.append(f"- {t['path']}")
        if verify_cmd:
            lines.append(f"VERIFY: {verify_cmd}")
        if invariants:
            lines.append("INVARIANTS:")
            for inv in invariants:
                lines.append(f"- {inv}")

        kept: list[str] = []
        used_chars = 0
        for ln in lines:
            add = len(ln) + (1 if kept else 0)
            if used_chars + add > max_chars:
                break
            kept.append(ln)
            used_chars += add
        rendered = "\n".join(kept) if len(kept) >= 2 else ""

    return TacticalBriefing(
        targets=targets,
        tests=tests,
        verify_cmd=verify_cmd,
        invariants=invariants,
        focus=scout_focus,
        source=source if rendered else "none",
        scout_terms_used=scout_used,
        scout_terms_dropped=scout_dropped,
        latency_ms=int((time.perf_counter() - t0) * 1000),
        rendered=rendered,
    )


_MODULE_DOC_RE = re.compile(
    r'\s*(?:#[^\n]*\n\s*)*(?:[rRuUbB]{0,2})("""|\'\'\')(.*?)\1',
    re.DOTALL,
)


def _module_doc_hint(raw: bytes) -> str:
    """Return a one-line module docstring hint so Scout understands each file's purpose."""
    head = raw[:4096].decode("utf-8", errors="replace").lstrip("\ufeff")
    m = _MODULE_DOC_RE.match(head)
    if not m:
        return ""
    doc = " ".join(m.group(2).split())
    return _trim_line(doc, 72)


def _symbol_catalog_label(sym: Any, limit: int = 40) -> str:
    """Compact ``name(args) -> ret`` label for the Scout catalog (no full body)."""
    q = str(getattr(sym, "qualname", "") or "")
    sig = " ".join(str(getattr(sym, "sig", "") or "").split())
    sig = re.sub(r"^async\s+", "", sig)
    sig = re.sub(r"^(?:def|func|fn|function|class|struct|interface|type)\s+", "", sig)
    sig = re.sub(r"\(\s+", "(", sig)
    leaf = q.split(".")[-1]
    if sig.startswith(leaf) and len(sig) > len(leaf):
        label = q[: -len(leaf)] + sig
    elif sig.startswith("(") and not q.endswith(")"):
        label = q + sig
    else:
        label = q
    return _trim_line(label, limit)


def build_scout_symbol_catalog(
    cwd: Path | str,
    candidate_files: Sequence[str],
    *,
    all_known_files: Sequence[str] = (),
    prompt: str = "",
    extra_keywords: Sequence[str] = (),
    max_files: int = 10,
    max_syms_per_file: int = 8,
    max_chars: int = 14000,
) -> str:
    """Build a compact semantic AST catalog giving the Scout LLM real repo visibility.

    Each row carries the module purpose (docstring) plus function/class signatures so
    Scout can map Indonesian symptom descriptions to real symbols by meaning, not just
    by filename. Every entry is 100% disk-verified AST; Scout only selects from it.

    1. Top ``candidate_files`` (relevance-ranked) get up to ``max_syms_per_file`` symbols.
    2. Remaining core ``src/`` files get up to 4 top public symbols each so pure
       non-English / Indonesian prompts never leave the Scout blind to core modules.
    """
    root = Path(cwd).resolve()
    if not root.is_dir():
        return ""
    prompt_toks = set(_split_ident_tokens(prompt))
    for kw in extra_keywords:
        raw_kw = str(kw or "").strip()
        if len(raw_kw) >= 3:
            prompt_toks.add(raw_kw.lower())
        prompt_toks.update(_split_ident_tokens(raw_kw))

    primary_indexed = [
        (idx, fp.replace("\\", "/"))
        for idx, fp in enumerate(candidate_files)
        if _is_code_rel(fp) and not _is_test_rel(fp)
    ]
    primary_indexed.sort(key=lambda pair: (0 if pair[1].startswith("src/") else 1, pair[0]))
    primary_files = [p for _, p in primary_indexed][:max_files]
    seen_files = set(primary_files)

    extra_src: list[str] = []
    for fp in all_known_files:
        norm = fp.replace("\\", "/")
        if norm not in seen_files and norm.startswith("src/") and _is_code_rel(norm) and not _is_test_rel(norm):
            seen_files.add(norm)
            extra_src.append(norm)
    src_root = root / "src"
    if src_root.is_dir():
        for p in sorted(src_root.rglob("*.py")):
            try:
                norm = p.relative_to(root).as_posix()
            except ValueError:
                continue
            if norm not in seen_files and not _is_test_rel(norm) and not p.name.startswith("__"):
                seen_files.add(norm)
                extra_src.append(norm)

    lines: list[str] = []
    used = 0

    def _emit_file(rel: str, sym_limit: int, row_cap: int) -> bool:
        nonlocal used
        fpath = root / rel
        raw = _safe_read_bytes(fpath)
        if not raw:
            return True
        try:
            syms = get_or_build_index(fpath).symbols
        except (ValueError, OSError, RecursionError):
            return True
        if not syms:
            return True
        scored_syms: list[tuple[int, int, str]] = []
        seen_names: set[str] = set()
        for sym in syms:
            q = sym.qualname
            if q in seen_names:
                continue
            seen_names.add(q)
            stoks = set(_split_ident_tokens(q)) | set(
                _split_ident_tokens(getattr(sym, "sig", "") or "")
            )
            sc = sum(3 for t in prompt_toks if t in stoks)
            if not sym.name.startswith("_"):
                sc += 3
            if sym.kind in ("def", "async_def", "method", "function", "class"):
                sc += 1
            scored_syms.append((sc, int(sym.start_line), _symbol_catalog_label(sym)))
        scored_syms.sort(key=lambda item: (-item[0], item[1]))
        picked: list[str] = []
        seen_labels: set[str] = set()
        for _, _, label in scored_syms:
            if label in seen_labels:
                continue
            seen_labels.add(label)
            picked.append(label)
            if len(picked) >= sym_limit:
                break
        if not picked:
            return True
        doc = _module_doc_hint(raw) if rel.lower().endswith((".py", ".pyi")) else ""
        base = f"- {rel}" + (f" | {doc}" if doc else "") + " :: "
        if len(base) > row_cap:
            row = _trim_line(base.rstrip(" :"), row_cap)
        else:
            parts: list[str] = []
            for label in picked:
                trial = base + ", ".join([*parts, label])
                if len(trial) > row_cap and parts:
                    break
                parts.append(label)
            row = base + ", ".join(parts)
        add = len(row) + (1 if lines else 0)
        if used + add > max_chars:
            return False
        lines.append(row)
        used += add
        return True

    for rel in primary_files:
        if not _emit_file(rel, max_syms_per_file, 420):
            break
    for rel in sorted(extra_src, key=lambda p: (p.count("/"), 1 if Path(p).name.startswith("_") else 0, p)):
        if not _emit_file(rel, 4, 190):
            break
    return "\n".join(lines)
