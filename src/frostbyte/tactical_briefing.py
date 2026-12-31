"""Deterministic Tactical Pointer Briefing + Scout hint verification.

Resolves explicit prompt anchors and optional flash-lite Scout lookup hints
against real workspace files and AST symbols on disk so the main AI receives
exact, zero-hallucination coordinates (``file::symbol (Lstart-Lend)``,
matching tests, narrow ``VERIFY`` command, and relevant ``MEMORY.md``
invariants) on Turn 1 without burning 2-4 blind search turns.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import asdict, dataclass, field
from pathlib import Path
import os
import re
import subprocess
import time
from typing import Any, Mapping, Sequence
from .symbol_reader import build_index_from_bytes, get_or_build_index

_CODE_EXTS = frozenset({
    ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".html", ".htm",
    ".go", ".rs", ".cs", ".java", ".kt", ".c", ".cc", ".cpp", ".h", ".hpp",
})
_UI_EXTS = frozenset({".html", ".htm", ".js", ".jsx", ".ts", ".tsx"})
_SEARCH_EXTS = _CODE_EXTS | frozenset({".json"})
_MAX_SCAN_FILE_BYTES = 524_288
_MAX_FAST_SCAN_FILES = 320
_MAX_TEST_SCAN_FILES = 90
_MAX_AST_FILES = 12

_BACKTICK_TOK_RE = re.compile(r"`([^`\n]{2,120})`")
_FILE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_@%/\\])([A-Za-z0-9_./\\-]+\.(?:py|pyi|ts|tsx|js|jsx|html|htm|go|rs|cs|java|c|cpp|h|json|toml|yaml|yml|md))(?:::\w+)?(?![A-Za-z0-9_])"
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
    call_chain: list[str] = field(default_factory=list)
    focus: str = ""
    source: str = "none"  # "local_fast_path" | "scout_resolved" | "none"
    scout_terms_used: list[str] = field(default_factory=list)
    scout_terms_dropped: list[str] = field(default_factory=list)
    latency_ms: int = 0
    rendered: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _normalize_scout_symbol(raw: Any) -> str:
    """Strip call signatures, return annotations, file prefixes, and ellipsis from Scout symbols."""
    s = str(raw or "").strip().strip("`'\"")
    if not s:
        return ""
    if "::" in s:
        s = s.rsplit("::", 1)[-1].strip()
    paren_idx = s.find("(")
    if paren_idx > 0:
        s = s[:paren_idx]
    arrow_idx = s.find("->")
    if arrow_idx > 0:
        s = s[:arrow_idx]
    s = s.strip().rstrip("….").strip("()`'\"")
    if len(s) < 3 or not re.match(r"^[A-Za-z_][A-Za-z0-9_.]*$", s):
        return ""
    return s


def _extract_html_js_symbols(raw: bytes) -> list[dict[str, Any]]:
    """Fallback extractor for <script> JS functions inside HTML when CBM DB is unavailable."""
    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, ln in enumerate(lines, start=1):
        m = _JS_FUNC_RE.search(ln) or _JS_ARROW_RE.search(ln)
        if not m:
            continue
        name = m.group(1)
        if name in seen:
            continue
        seen.add(name)
        end_ln = min(len(lines), idx + 35)
        out.append({
            "name": name,
            "qualname": name,
            "start_line": idx,
            "end_line": end_ln,
            "kind": "function",
        })
    return out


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
    if target.is_file() and (
        _is_code_rel(rel)
        or Path(rel).suffix.lower() in (_UI_EXTS | {".json", ".md"})
    ):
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


_LINE_RANGE_ANCHOR_RE = re.compile(
    r"(?<![A-Za-z0-9_@%/\\])"
    r"([A-Za-z0-9_./\\-]+\.(?:py|pyi|ts|tsx|js|jsx|html|htm|go|rs|cs|java|c|cpp|h|json|toml|yaml|yml|md))"
    r"(?:"
    r":(\d{1,6})(?:[-–](\d{1,6}))?"
    r"|#L(\d{1,6})(?:[-–]L?(\d{1,6}))?"
    r"|\s*\(L(\d{1,6})(?:[-–]L?(\d{1,6}))?\)"
    r")",
    re.IGNORECASE,
)


def extract_explicit_line_anchors(
    prompt: str,
    known_files: Sequence[str],
    *,
    root: Path | None = None,
) -> list[dict[str, Any]]:
    """Extract verified ``file:start[-end]`` / ``file#Lstart-Lend`` anchors from full *prompt*."""
    text = str(prompt or "")
    if not text:
        return []
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, int, int]] = set()
    for m in _LINE_RANGE_ANCHOR_RE.finditer(text):
        raw_file = m.group(1)
        s_raw = m.group(2) or m.group(4) or m.group(6)
        e_raw = m.group(3) or m.group(5) or m.group(7)
        if not s_raw:
            continue
        try:
            start_i = int(s_raw)
            end_i = int(e_raw) if e_raw else start_i
        except ValueError:
            continue
        if start_i <= 0:
            continue
        if end_i < start_i:
            start_i, end_i = end_i, start_i
        resolved = _match_known_file(raw_file, known_files, root=root)
        if not resolved:
            continue
        key = (resolved, start_i, end_i)
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "path": resolved,
                "start_line": start_i,
                "end_line": end_i,
                "explicit_range": bool(e_raw),
            }
        )
        if len(out) >= 16:
            break
    return out


_KNOWN_SKIP_DIRS = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "venv",
    ".mypy_cache", ".pytest_cache", "dist", "build", ".next",
})


def discover_known_files_fast(
    root: Path | str,
    *,
    limit: int = 2000,
    timeout_s: float = 0.8,
) -> list[str]:
    """Fast, bounded workspace file list (CBM SQLite -> git ls-files -> shallow fallback)."""
    root_p = Path(root).expanduser().resolve()
    if not root_p.is_dir():
        return []
    try:
        from .cbm_bridge import query_cbm_known_files

        cbm_files = query_cbm_known_files(root_p, limit=limit)
        if cbm_files:
            return cbm_files
    except Exception:
        pass

    git_marker = root_p / ".git"
    has_real_git = git_marker.is_file() or (git_marker.is_dir() and (git_marker / "HEAD").is_file())
    if has_real_git:
        try:
            kw: dict[str, Any] = {
                "cwd": str(root_p),
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.DEVNULL,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "timeout": max(0.1, float(timeout_s)),
                "shell": False,
            }
            if os.name == "nt":
                kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            proc = subprocess.run(["git", "ls-files"], **kw)
            if proc.returncode == 0 and proc.stdout:
                files = [
                    ln.strip().replace("\\", "/")
                    for ln in proc.stdout.splitlines()
                    if ln.strip()
                ]
                if files:
                    return files[:limit]
        except Exception:
            pass

    # Bounded shallow scan (depth <= 3, capped at limit) for non-git temp workspaces
    out: list[str] = []
    root_depth = len(root_p.parts)
    try:
        for dirpath, dirnames, filenames in os.walk(root_p):
            dp = Path(dirpath)
            depth = len(dp.parts) - root_depth
            dirnames[:] = [
                d for d in sorted(dirnames)
                if d not in _KNOWN_SKIP_DIRS and not d.startswith(".") and depth < 3
            ]
            for fn in sorted(filenames):
                fp = dp / fn
                try:
                    rel = fp.resolve().relative_to(root_p).as_posix()
                except (OSError, ValueError):
                    continue
                out.append(rel)
                if len(out) >= limit:
                    return out
    except OSError:
        pass
    return out


def _read_local_memory_bullets(root: Path, max_bytes: int = 16384) -> list[str]:
    mem_p = root / "MEMORY.md"
    if not mem_p.is_file():
        return []
    try:
        raw = mem_p.read_bytes()[:max_bytes].decode("utf-8", errors="replace")
    except OSError:
        return []
    bullets: list[str] = []
    for ln in raw.splitlines():
        s = ln.strip()
        if s.startswith(("- ", "* ")) and len(s) >= 12:
            bullets.append(s[2:].strip())
    return bullets


def score_memory_invariants(
    target_stems: set[str],
    target_sym_names: Sequence[str],
    keywords: Sequence[str],
    *,
    memory_facts: Sequence[str] = (),
    memory_constraints: Sequence[str] = (),
    root: Path | None = None,
    max_invariants: int = 2,
) -> list[str]:
    """Select 1-2 relevant MEMORY invariants matching resolved targets/symbols."""
    facts_pool = list(memory_facts)
    constraints_pool = list(memory_constraints)
    if not facts_pool and not constraints_pool and root is not None:
        facts_pool = _read_local_memory_bullets(root)
    if not facts_pool and not constraints_pool:
        return []

    inv_tokens = set(keywords) | target_stems | {str(s).lower() for s in target_sym_names if s}
    inv_scored: list[tuple[int, str]] = []
    seen_inv: set[str] = set()
    for is_constraint, pool in ((True, constraints_pool), (False, facts_pool)):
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
            if any(sn and len(sn) >= 5 and str(sn).lower() in low for sn in target_sym_names):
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
    return [str(ln).strip() for _, ln in inv_scored[: max(0, int(max_invariants))] if str(ln or "").strip()]
_SECTION_HEADING_RE = re.compile(
    r"^\s{0,3}(?:#{1,6}\s+(.+?)|(?:\*\*|__)(.{3,100}?)(?:\*\*|__)\s*:?)\s*$"
)
_BACKGROUND_SECTION_RE = re.compile(
    r"\b(?:baseline|ringkasan|sudah\s+selesai|telah\s+selesai|completed|"
    r"already\s+(?:done|fixed|completed)|previous|sebelumnya|terdahulu|"
    r"history|riwayat|konteks|context|background|latar\s+belakang|"
    r"referensi|reference|aturan\s+kerja|working\s+rules|recap|changelog|"
    r"summary|status\s+sebelumnya|catatan\s+baseline)\b",
    re.IGNORECASE,
)
_ACTIVE_SECTION_RE = re.compile(
    r"\b(?:fokus|focus|tugas|task|tasks|todo|next\s+step|next\s+steps|"
    r"lanjut|perbaik|fix|implement|target|tujuan|objective|request|"
    r"permintaan|aktif|active|action|rencana|plan)\b",
    re.IGNORECASE,
)


def _split_prompt_active_vs_background(prompt: str) -> tuple[str, str]:
    """Split a multi-section handoff prompt into active-request vs background/baseline text."""
    lines = str(prompt or "").splitlines()
    active_lines: list[str] = []
    bg_lines: list[str] = []
    in_bg = False
    for line in lines:
        m = _SECTION_HEADING_RE.match(line)
        if m:
            heading = (m.group(1) or m.group(2) or "").strip()
            in_bg = bool(_BACKGROUND_SECTION_RE.search(heading) and not _ACTIVE_SECTION_RE.search(heading))
        if in_bg:
            bg_lines.append(line)
        else:
            active_lines.append(line)
    return "\n".join(active_lines).strip(), "\n".join(bg_lines).strip()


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
    search_hits: Sequence[Mapping[str, Any]] | None = None,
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

    active_prompt, background_prompt = _split_prompt_active_vs_background(prompt)
    has_active_split = bool(active_prompt and background_prompt)
    if has_active_split:
        active_files, active_symbols = extract_explicit_code_anchors(active_prompt, norm_files)
        bg_files, bg_symbols = extract_explicit_code_anchors(background_prompt, norm_files)
        explicit_files = list(dict.fromkeys([*active_files, *bg_files]))
        explicit_symbols = list(dict.fromkeys([*active_symbols, *bg_symbols]))
        active_tokens = set(_split_ident_tokens(active_prompt))
        prompt_tokens = _split_ident_tokens(active_prompt)
        for tok in _split_ident_tokens(background_prompt):
            if tok not in prompt_tokens:
                prompt_tokens.append(tok)
    else:
        explicit_files, explicit_symbols = extract_explicit_code_anchors(prompt, norm_files)
        active_files = list(explicit_files)
        active_symbols = list(explicit_symbols)
        active_tokens = set()
        prompt_tokens = _split_ident_tokens(prompt)
    try:
        from .prompt_improve import _extract_goal_keywords

        kw_source = active_prompt if has_active_split else prompt
        for kw in sorted(_extract_goal_keywords(kw_source)):
            for tok in _split_ident_tokens(kw):
                if has_active_split:
                    active_tokens.add(tok)
                if tok not in prompt_tokens:
                    prompt_tokens.append(tok)
    except Exception:
        pass

    search_files_set: set[str] = set()
    search_symbols: list[str] = []
    search_targets_raw: list[dict[str, Any]] = []
    if search_hits:
        for h in search_hits:
            if not isinstance(h, Mapping):
                continue
            hp = str(h.get("path") or "").replace("\\", "/").strip()
            if not hp:
                continue
            resolved = _match_known_file(hp, norm_files, root=root) or _resolve_disk_rel(root, hp)
            hp_norm = resolved or hp
            if not (root / hp_norm).is_file():
                continue
            if hp_norm not in norm_files:
                norm_files.append(hp_norm)
                if _is_code_rel(hp_norm):
                    if _is_test_rel(hp_norm):
                        if hp_norm not in test_files:
                            test_files.append(hp_norm)
                    elif hp_norm not in source_files:
                        source_files.append(hp_norm)
            search_files_set.add(hp_norm)
            sym = str(h.get("symbol") or "").strip()
            if sym and sym not in search_symbols:
                search_symbols.append(sym)
            try:
                line = int(h.get("line") or 0)
            except (TypeError, ValueError):
                line = 0
            if line > 0:
                search_targets_raw.append({
                    "path": hp_norm,
                    "qualname": sym,
                    "line": line,
                    "score": int(h.get("score") or 0),
                })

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
            cand = _normalize_scout_symbol(item)
            if not cand:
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
    all_symbols = list(dict.fromkeys(explicit_symbols + scout_symbols + search_symbols))
    all_sym_tokens = list(dict.fromkeys(t for s in all_symbols for t in _split_ident_tokens(s)))
    explicit_file_set = set(explicit_files)
    active_file_set = set(active_files)
    scout_file_set = set(scout_files_verified)
    explicit_sym_low = {s.lower() for s in explicit_symbols}
    active_sym_low = {s.lower() for s in active_symbols}
    scout_sym_low = {s.lower() for s in scout_symbols}
    search_sym_low = {s.lower() for s in search_symbols}
    explicit_leaf_low = {s.split(".")[-1].lower() for s in explicit_symbols}
    active_leaf_low = {s.split(".")[-1].lower() for s in active_symbols}
    scout_leaf_low = {s.split(".")[-1].lower() for s in scout_symbols}
    search_leaf_low = {s.split(".")[-1].lower() for s in search_symbols}
    active_sym_tokens = {t for s in active_symbols for t in _split_ident_tokens(s)}
    use_active_weighting = bool(has_active_split and (active_file_set or active_sym_low or active_tokens))

    scored_files: list[tuple[int, str]] = []
    for rel in source_files:
        sc = 0
        is_src_core = rel.startswith("src/")
        if rel in explicit_file_set:
            if use_active_weighting and active_file_set and rel not in active_file_set:
                sc += 5
            else:
                sc += 16 if use_active_weighting else 14
        if rel in scout_file_set:
            sc += 10 if is_src_core else 5
        if rel in search_files_set:
            sc += 8 if is_src_core else 5
        stem_tokens = set(_split_ident_tokens(Path(rel).stem))
        path_low = rel.lower()
        for tok in all_sym_tokens:
            bg_only_tok = bool(use_active_weighting and active_sym_tokens and tok not in active_sym_tokens)
            if tok in stem_tokens:
                sc += 1 if bg_only_tok else 4
            elif tok in path_low:
                sc += 0 if bg_only_tok else 2
        for kw in all_keywords:
            bg_only_kw = bool(use_active_weighting and active_tokens and kw not in active_tokens)
            if kw in stem_tokens:
                sc += 1 if bg_only_kw else 3
            elif kw in path_low:
                sc += 0 if bg_only_kw else 1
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
        is_html = rel.lower().endswith((".html", ".htm"))
        syms: list[Any] = []
        if not is_html:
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
            is_extracted = False
            if name_low in explicit_sym_low or qual_low in explicit_sym_low or name_low in explicit_leaf_low:
                if use_active_weighting and (active_sym_low or active_file_set):
                    if name_low in active_sym_low or qual_low in active_sym_low or name_low in active_leaf_low:
                        sc += 28
                    else:
                        sc += 10
                else:
                    sc += 24
                is_extracted = True
            if name_low in scout_sym_low or qual_low in scout_sym_low or name_low in scout_leaf_low:
                sc += 18
                resolved_scout_syms.add(name_low)
                resolved_scout_syms.add(qual_low)
            if name_low in search_sym_low or qual_low in search_sym_low or name_low in search_leaf_low:
                sc += 14
                is_extracted = True
            for tok in all_sym_tokens:
                if tok in sym_toks:
                    bg_only_tok = bool(use_active_weighting and active_sym_tokens and tok not in active_sym_tokens)
                    sc += 1 if (tok in _GENERIC_SYM_TOKENS or bg_only_tok) else 5
            for kw in all_keywords:
                bg_only_kw = bool(use_active_weighting and active_tokens and kw not in active_tokens)
                if kw in sym_toks:
                    sc += 1 if (kw in _GENERIC_SYM_TOKENS or bg_only_kw) else 3
                elif len(kw) >= 4 and kw in sig_toks:
                    sc += 1 if (kw in _GENERIC_SYM_TOKENS or bg_only_kw) else 2
            if sc >= 4 and f_sc >= 10:
                sc += 4
            if sc >= 4 and use_active_weighting and rel in active_file_set:
                sc += 6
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
                        "confidence": "EXTRACTED" if is_extracted else "INFERRED",
                    },
                ))

        if is_html:
            html_syms: list[dict[str, Any]] = []
            try:
                from .cbm_bridge import query_cbm_symbols

                html_syms = [
                    s
                    for s in query_cbm_symbols(
                        root,
                        files=[rel],
                        symbols=all_symbols,
                        terms=all_keywords,
                        limit=24,
                    )
                    if str(s.get("path") or "") == rel
                ]
            except Exception:
                html_syms = []
            if not html_syms:
                html_syms = _extract_html_js_symbols(raw)
            for hsym in html_syms:
                hname = str(hsym.get("name") or hsym.get("qualname") or "")
                hqual = str(hsym.get("qualname") or hname)
                if not hname:
                    continue
                name_low = hname.lower()
                qual_low = hqual.lower()
                sym_toks = set(_split_ident_tokens(hqual))
                sc = 0
                is_extracted = bool(hsym.get("via") == "cbm_graph")
                if name_low in explicit_sym_low or qual_low in explicit_sym_low:
                    if use_active_weighting and (active_sym_low or active_file_set):
                        if name_low in active_sym_low or qual_low in active_sym_low:
                            sc += 28
                        else:
                            sc += 10
                    else:
                        sc += 24
                    is_extracted = True
                if name_low in scout_sym_low or qual_low in scout_sym_low:
                    sc += 18
                    resolved_scout_syms.add(name_low)
                    resolved_scout_syms.add(qual_low)
                if name_low in search_sym_low or qual_low in search_sym_low:
                    sc += 14
                    is_extracted = True
                for tok in all_sym_tokens:
                    if tok in sym_toks:
                        bg_only_tok = bool(use_active_weighting and active_sym_tokens and tok not in active_sym_tokens)
                        sc += 1 if (tok in _GENERIC_SYM_TOKENS or bg_only_tok) else 5
                for kw in all_keywords:
                    if kw in sym_toks:
                        bg_only_kw = bool(use_active_weighting and active_tokens and kw not in active_tokens)
                        sc += 1 if (kw in _GENERIC_SYM_TOKENS or bg_only_kw) else 3
                if sc >= 4 and f_sc >= 10:
                    sc += 4
                if sc >= 4 and use_active_weighting and rel in active_file_set:
                    sc += 6
                if sc >= 6:
                    best_in_file = max(best_in_file, sc)
                    sym_candidates.append((
                        sc,
                        {
                            "path": rel,
                            "qualname": hqual,
                            "start_line": int(hsym.get("start_line") or 1),
                            "end_line": int(hsym.get("end_line") or 1),
                            "kind": str(hsym.get("kind") or "function"),
                            "score": sc,
                            "confidence": "EXTRACTED" if is_extracted else "INFERRED",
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
                    "confidence": "EXTRACTED" if rel in explicit_file_set else "INFERRED",
                },
            ))

    try:
        from .cbm_bridge import query_cbm_symbols

        cbm_files = [*(active_files if (use_active_weighting and active_files) else explicit_files), *scout_files_verified]
        cbm_syms = list(dict.fromkeys([
            *(active_symbols if (use_active_weighting and active_symbols) else explicit_symbols),
            *scout_symbols,
            *search_symbols,
        ]))
        cbm_hits = query_cbm_symbols(
            root,
            files=cbm_files,
            symbols=cbm_syms,
            terms=all_keywords[:6],
            limit=8,
        )
        existing_keys = {(t["path"], t["qualname"]) for _, t in sym_candidates}
        for item in cbm_hits:
            ckey = (item["path"], item["qualname"])
            if ckey in existing_keys:
                continue
            nm_l = item["name"].lower()
            ql_l = item["qualname"].lower()
            if nm_l in scout_sym_low or ql_l in scout_sym_low or nm_l in scout_leaf_low:
                resolved_scout_syms.add(nm_l)
                resolved_scout_syms.add(ql_l)
            sc = int(item.get("score") or 0)
            if sc >= 10:
                existing_keys.add(ckey)
                sym_candidates.append((
                    sc,
                    {
                        "path": item["path"],
                        "qualname": item["qualname"],
                        "start_line": int(item["start_line"]),
                        "end_line": int(item["end_line"]),
                        "kind": str(item.get("label") or "function").lower(),
                        "score": sc,
                        "confidence": "EXTRACTED",
                    },
                ))
    except Exception:
        pass

    for s in scout_symbols:
        s_low = s.lower()
        if s_low in resolved_scout_syms or s_low.split(".")[-1] in resolved_scout_syms:
            if s not in scout_used:
                scout_used.append(s)
        else:
            if s not in scout_dropped:
                scout_dropped.append(s)

    sym_candidates.sort(
        key=lambda item: (
            -item[0],
            max(0, int(item[1]["end_line"]) - int(item[1]["start_line"])),
            item[1]["path"],
            item[1]["start_line"],
        )
    )
    top_sym_score = sym_candidates[0][0] if sym_candidates else 0
    min_keep_score = max(12, top_sym_score // 2) if top_sym_score >= 24 else 5
    pinned_priority: list[dict[str, Any]] = []
    seen_pin: set[tuple[str, str]] = set()
    pin_tiers = (
        (
            (active_sym_low, active_leaf_low),
            (scout_sym_low, scout_leaf_low),
            (search_sym_low, search_leaf_low),
        )
        if use_active_weighting and (active_sym_low or active_file_set)
        else (
            (explicit_sym_low, explicit_leaf_low),
            (scout_sym_low, scout_leaf_low),
            (search_sym_low, search_leaf_low),
        )
    )
    for sym_low, leaf_low in pin_tiers:
        for _sc, tgt in sym_candidates:
            if not tgt["qualname"]:
                continue
            low_q = tgt["qualname"].lower()
            low_n = low_q.split(".")[-1]
            if not (low_q in sym_low or low_n in leaf_low):
                continue
            key = (tgt["path"], tgt["qualname"])
            if key in seen_pin:
                continue
            seen_pin.add(key)
            pinned_priority.append(tgt)
    targets: list[dict[str, Any]] = []
    seen_target_keys: set[tuple[str, str]] = set()
    per_file_count: dict[str, int] = {}

    def _take_target(tgt: dict[str, Any]) -> bool:
        key = (tgt["path"], tgt["qualname"])
        if key in seen_target_keys or per_file_count.get(tgt["path"], 0) >= 2:
            return False
        t_start = int(tgt.get("start_line") or 0)
        t_end = int(tgt.get("end_line") or 0)
        if t_start > 0 and t_end >= t_start:
            for ex in targets:
                if ex["path"] != tgt["path"]:
                    continue
                ex_start = int(ex.get("start_line") or 0)
                ex_end = int(ex.get("end_line") or 0)
                if ex_start <= 0 or ex_end < ex_start:
                    continue
                # Deduplicate child contained in parent or enclosing parent of an already-selected child
                if (ex_start <= t_start and t_end <= ex_end) or (t_start <= ex_start and ex_end <= t_end):
                    return False
        seen_target_keys.add(key)
        per_file_count[tgt["path"]] = per_file_count.get(tgt["path"], 0) + 1
        targets.append(tgt)
        return len(targets) >= max_targets

    if search_targets_raw:
        has_strong_hints = bool(
            explicit_symbols or explicit_files or scout_files_verified or scout_symbols
        )
        search_cap = 1 if has_strong_hints else max(2, max_targets - 1)
        added_sr = 0
        sr_paths: set[str] = set()
        for ht in sorted(search_targets_raw, key=lambda x: (-x["score"], len(x["path"]), x["path"], x["line"])):
            if added_sr >= search_cap:
                break
            hp = ht["path"]
            qual = str(ht["qualname"] or "")
            if hp in sr_paths or (hp, qual) in seen_target_keys:
                continue
            raw = _safe_read_bytes(root / hp)
            if not raw:
                continue
            total_lines = raw.count(b"\n") + 1
            line = int(ht["line"])
            if line < 1 or line > total_lines:
                continue
            tgt = {
                "path": hp,
                "qualname": qual,
                "start_line": max(1, line - 1),
                "end_line": min(total_lines, line + 7),
                "kind": "search_hit",
                "score": 16 + min(int(ht["score"] or 0), 20),
                "confidence": "EXTRACTED",
            }
            sr_paths.add(hp)
            added_sr += 1
            if _take_target(tgt):
                break

    for tgt in pinned_priority:
        if len(targets) >= max_targets:
            break
        if _take_target(tgt):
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

    target_mod_needles = [st.encode("utf-8") for st in sorted(target_stems) if len(st) >= 4]
    target_sym_needles = [s.encode("utf-8") for s in target_sym_names if len(s) >= 4]
    test_ref: dict[str, tuple[bool, int]] = {}
    for trel in test_files[:_MAX_TEST_SCAN_FILES]:
        raw_t = _safe_read_bytes(root / trel)
        if not raw_t:
            test_ref[trel] = (False, 0)
            continue
        low_t = raw_t.lower()
        mod_hit = any(st in low_t for st in target_mod_needles)
        sym_hits = sum(1 for nd in target_sym_needles if nd in raw_t)
        test_ref[trel] = (mod_hit, sym_hits)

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
        direct_stem = tstem_core in target_stems
        if direct_stem:
            sc += 16
            has_direct_stem_test = True
        mod_ref, sym_hits = test_ref.get(trel, (False, 0))
        if mod_ref:
            sc += 12
        if sym_hits:
            sc += min(sym_hits, 4) * 10
        t_tokens = set(_split_ident_tokens(tstem))
        for st in target_stems:
            if st in t_tokens or any(part in t_tokens for part in st.split("_") if len(part) >= 4):
                sc += 4
        for kw in all_keywords:
            if kw in t_tokens:
                sc += 1
        if not (mod_ref or sym_hits or direct_stem or trel in explicit_file_set or trel in scout_file_set):
            continue
        if sc > 0:
            scored_tests.append((sc, trel))

    scored_tests.sort(key=lambda pair: (-pair[0], len(pair[1]), pair[1]))
    top_test_score = scored_tests[0][0] if scored_tests else 0
    if top_test_score >= 10:
        scored_tests = [(sc, trel) for sc, trel in scored_tests if sc >= max(6, top_test_score // 2)]
    tests: list[dict[str, Any]] = []
    verify_test_files: list[str] = []
    seen_test_paths: set[str] = set()

    if targets:
        try:
            from .cbm_bridge import query_cbm_tests_for_targets

            cbm_tests = query_cbm_tests_for_targets(
                root,
                targets,
                keywords=all_keywords,
                limit=max(max_tests, 3),
            )
            for ct in cbm_tests:
                trel = str(ct.get("path") or "")
                if not trel or trel in seen_test_paths:
                    continue
                seen_test_paths.add(trel)
                if trel not in verify_test_files:
                    verify_test_files.append(trel)
                if len(tests) < max_tests:
                    tests.append({
                        "path": trel,
                        "qualname": str(ct.get("qualname") or ""),
                        "start_line": int(ct.get("start_line") or 0),
                        "end_line": int(ct.get("end_line") or 0),
                        "confidence": "EXTRACTED",
                    })
        except Exception:
            pass

    for _sc, trel in scored_tests[: max(max_tests, 3)]:
        if trel in seen_test_paths:
            continue
        tpath = root / trel
        raw = _safe_read_bytes(tpath)
        if not raw:
            continue
        seen_test_paths.add(trel)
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
            mod_ref_flag, sym_hits_cnt = test_ref.get(trel, (False, 0))
            t_conf = "EXTRACTED" if (mod_ref_flag or sym_hits_cnt > 0 or trel in explicit_file_set) else "INFERRED"
            if matched_test_sym is not None and best_tsc >= 4:
                tests.append({
                    "path": trel,
                    "qualname": matched_test_sym.qualname,
                    "start_line": int(matched_test_sym.start_line),
                    "end_line": int(matched_test_sym.end_line),
                    "confidence": t_conf,
                })
            else:
                tests.append({
                    "path": trel,
                    "qualname": "",
                    "start_line": 0,
                    "end_line": 0,
                    "confidence": t_conf,
                })

    call_chain: list[str] = []
    if targets:
        try:
            from .cbm_bridge import query_cbm_call_chain

            call_chain = query_cbm_call_chain(root, targets, max_edges=3, max_chars=220)
        except Exception:
            call_chain = []

    verify_cmd = ""
    if verify_test_files:
        verify_cmd = "python -m pytest -q " + " ".join(verify_test_files[:2])

    invariants = score_memory_invariants(
        target_stems,
        target_sym_names,
        all_keywords,
        memory_facts=memory_facts,
        memory_constraints=memory_constraints,
        max_invariants=max_invariants,
    )
    if not targets and not tests:
        return TacticalBriefing(
            source="none",
            scout_terms_used=scout_used,
            scout_terms_dropped=scout_dropped,
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )

    source = "scout_resolved" if (has_scout and (scout_used or scout_terms)) else "local_fast_path"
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
        if call_chain:
            segments.append("FLOW: " + "; ".join(call_chain[:2]))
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
                conf = str(t.get("confidence") or "")
                badge = f" [{conf}]" if conf in ("EXTRACTED", "INFERRED") else ""
                if t["qualname"]:
                    lines.append(f"- {t['path']}::{t['qualname']} (L{t['start_line']}-L{t['end_line']}){badge}")
                else:
                    lines.append(f"- {t['path']} (L{t['start_line']}-L{t['end_line']}){badge}")
        if call_chain:
            lines.append("FLOW: " + "; ".join(call_chain[:3]))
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
        while kept and kept[-1].strip() in ("TARGETS:", "TESTS:", "INVARIANTS:"):
            kept.pop()
        rendered = "\n".join(kept) if len(kept) >= 2 else ""

    return TacticalBriefing(
        targets=targets,
        tests=tests,
        verify_cmd=verify_cmd,
        invariants=invariants,
        call_chain=call_chain,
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
    """Return a compact one-line module docstring hint so Scout understands each file's purpose."""
    head = raw[:4096].decode("utf-8", errors="replace").lstrip("\ufeff")
    m = _MODULE_DOC_RE.match(head)
    if not m:
        return ""
    doc = " ".join(m.group(2).split())
    return _trim_line(doc, 40)


def _symbol_catalog_label(sym: Any, limit: int = 36) -> str:
    """Compact plain symbol qualname (without verbose/truncated signatures that break matching)."""
    q = str(getattr(sym, "qualname", "") or "").strip()
    return _trim_line(q, limit)


def build_scout_symbol_catalog(
    cwd: Path | str,
    candidate_files: Sequence[str],
    *,
    all_known_files: Sequence[str] = (),
    prompt: str = "",
    extra_keywords: Sequence[str] = (),
    max_files: int = 8,
    max_syms_per_file: int = 6,
    max_chars: int = 7200,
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

    def _emit_file(rel: str, sym_limit: int, row_cap: int, include_doc: bool = True) -> bool:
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
        doc = _module_doc_hint(raw) if (include_doc and rel.lower().endswith((".py", ".pyi"))) else ""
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
        if not _emit_file(rel, max_syms_per_file, 220, include_doc=True):
            break
    for rel in sorted(extra_src, key=lambda p: (p.count("/"), 1 if Path(p).name.startswith("_") else 0, p)):
        if not _emit_file(rel, 5, 130, include_doc=False):
            break
    return "\n".join(lines)


_FEATURE_DATA_CACHE: dict[tuple[str, tuple[tuple[str, int, int], ...]], list[dict[str, Any]]] = {}

_HTML_ID_RE = re.compile(r'\bid=["\']([A-Za-z0-9_-]{2,60})["\']')
_HTML_LABEL_RE = re.compile(
    r"<(button|label|option|h[1-4]|th)\b[^>]*>([^<>{}]{2,60})</\1>",
    re.IGNORECASE,
)
_HTML_ONCLICK_RE = re.compile(
    r'\bon(?:click|change|input|submit)\s*=\s*["\'][^"\']*?\b([A-Za-z_][A-Za-z0-9_]{2,})\s*\(',
    re.IGNORECASE,
)
_JS_FUNC_RE = re.compile(r"(?:async\s+)?function\s+([A-Za-z_][A-Za-z0-9_]{2,})\s*\(")
_JS_ARROW_RE = re.compile(
    r"(?:const|let|var)\s+([A-Za-z_][A-Za-z0-9_]{2,})\s*=\s*(?:async\s*)?"
    r"(?:\([^)]*\)|[A-Za-z_][A-Za-z0-9_]*)\s*=>"
)
_ROUTE_LIT_RE = re.compile(r"""["'](/(?:api|v1|v1beta)/[A-Za-z0-9_./{}:-]{2,90})["']""")
_SUBCMD_LIT_RE = re.compile(r"""add_parser\(\s*["']([A-Za-z0-9_-]{2,30})["']""")
_ARTIFACT_LIT_RE = re.compile(r"""["']([A-Za-z0-9_./-]{2,60}\.(?:jsonl|json|log|db|sqlite))["']""")

_STRUCT_LINE_RE = re.compile(
    r'(?:id|onclick|onchange|class)\s*=|<\s*(?:button|label|option|h[1-4]|th)\b|'
    r'/api/|add_parser\s*\(|\b(?:async\s+)?def\s+|\bclass\s+|\bfunction\s+|'
    r'\b(?:const|let|var)\s+\w+\s*=|path\s*==|startswith\s*\(',
    re.IGNORECASE,
)
_SYMBOL_LINE_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\("),
    re.compile(r"^\s*class\s+([A-Za-z_][A-Za-z0-9_]*)"),
    re.compile(r"\bfunction\s+([A-Za-z_][A-Za-z0-9_]*)\s*\("),
    re.compile(r"\b(?:const|let|var)\s+([A-Za-z_][A-Za-z0-9_]*)\s*="),
    re.compile(
        r"""\bon(?:click|change|input|submit)\s*=\s*["'][^"']*?\b([A-Za-z_][A-Za-z0-9_]{2,})\s*\(""",
        re.IGNORECASE,
    ),
    re.compile(r"""\bid=["']([A-Za-z0-9_-]{2,60})["']"""),
)
_SEARCH_IMPORTANT_WORDS = frozenset({
    "prompt", "token", "error", "bug", "fix", "test", "tests", "file", "code",
    "tool", "log", "briefing", "scout", "composer", "config", "output",
})
_SEARCH_EXTRA_STOPWORDS = frozenset({
    "saya", "kami", "kita", "kamu", "anda", "melihat", "lihat", "tampil", "muncul",
    "terjadi", "seperti", "masih", "sama", "buat", "tidak", "bisa", "akan", "dari",
    "untuk", "dengan", "pada", "yang", "dan", "atau", "juga", "saja", "sudah",
    "lagi", "saat", "ini", "itu", "ada", "kok", "sih", "deh", "punya", "bagi",
})
_GENERIC_SEARCH_TERMS = frozenset({
    "output", "log", "error", "tool", "code", "file", "test", "tests", "token",
    "prompt", "debug", "result", "data", "value", "name", "line", "text", "state",
    "config", "true", "false", "none", "null", "http", "https", "json",
})


def _rank_unique(items: Sequence[str], prompt_toks: set[str], limit: int) -> list[str]:
    uniq: list[str] = []
    seen: set[str] = set()
    for it in items:
        s = " ".join(str(it or "").split()).strip()
        if not s or s.lower() in seen:
            continue
        seen.add(s.lower())
        uniq.append(s)

    def _score(pair: tuple[int, str]) -> tuple[int, int]:
        idx, s = pair
        low = s.lower()
        return (-sum(1 for t in prompt_toks if t in low), idx)

    return [s for _, s in sorted(enumerate(uniq), key=_score)[:limit]]


def _collect_feature_data(root: Path, rels: Sequence[str]) -> list[dict[str, Any]]:
    stats: list[tuple[str, int, int]] = []
    eligible: list[str] = []
    for rel in rels:
        norm = str(rel or "").replace("\\", "/").strip()
        if not norm:
            continue
        ext = Path(norm).suffix.lower()
        if ext not in _UI_EXTS and ext != ".py":
            continue
        fp = root / norm
        try:
            st = fp.stat()
        except OSError:
            continue
        if st.st_size <= 0 or st.st_size > 600_000:
            continue
        stats.append((norm, int(st.st_mtime_ns), int(st.st_size)))
        eligible.append(norm)
    key = (str(root), tuple(sorted(stats)))
    cached = _FEATURE_DATA_CACHE.get(key)
    if cached is not None:
        return cached
    rows: list[dict[str, Any]] = []
    for rel in sorted(eligible):
        raw = _safe_read_bytes(root / rel)
        if not raw:
            continue
        text = raw[: min(len(raw), 600_000)].decode("utf-8", errors="replace")
        ext = Path(rel).suffix.lower()
        if ext in _UI_EXTS:
            labels = [m.group(2) for m in _HTML_LABEL_RE.finditer(text)]
            ids = _HTML_ID_RE.findall(text)
            funcs = (
                _HTML_ONCLICK_RE.findall(text)
                + _JS_FUNC_RE.findall(text)
                + _JS_ARROW_RE.findall(text)
            )
            if labels or ids or funcs:
                rows.append({
                    "rel": rel,
                    "kind": "ui",
                    "labels": labels,
                    "ids": ids,
                    "funcs": funcs,
                })
        elif ext == ".py":
            routes = _ROUTE_LIT_RE.findall(text)
            cli = _SUBCMD_LIT_RE.findall(text)
            artifacts = _ARTIFACT_LIT_RE.findall(text)
            if routes or cli or artifacts:
                rows.append({
                    "rel": rel,
                    "kind": "py",
                    "routes": routes,
                    "cli": cli,
                    "artifacts": artifacts,
                })
    if len(_FEATURE_DATA_CACHE) >= 6:
        _FEATURE_DATA_CACHE.clear()
    _FEATURE_DATA_CACHE[key] = rows
    return rows


def build_feature_map(
    cwd: Path | str,
    known_files: Sequence[str],
    *,
    prompt: str = "",
    max_chars: int = 2400,
) -> str:
    """Extract a generic UI/API/CLI/artifact map so symptom-language prompts can find entrypoints."""
    root = Path(cwd).resolve()
    if not root.is_dir():
        return ""
    rels = [str(fp or "").replace("\\", "/") for fp in known_files if str(fp or "").strip()]
    if not rels:
        try:
            for p in sorted(root.rglob("*"))[:2000]:
                if p.is_file() and p.suffix.lower() in (_UI_EXTS | {".py"}):
                    rels.append(p.relative_to(root).as_posix())
                    if len(rels) >= 160:
                        break
        except OSError:
            pass
    rows = _collect_feature_data(root, rels)
    if not rows:
        return ""
    prompt_toks = set(_split_ident_tokens(prompt))
    lines: list[str] = []
    for row in rows:
        rel = str(row["rel"])
        parts: list[str] = []
        if row["kind"] == "ui":
            funcs = _rank_unique(row["funcs"], prompt_toks, 10)
            ids = _rank_unique(row["ids"], prompt_toks, 8)
            labels = _rank_unique(row["labels"], prompt_toks, 8)
            if funcs:
                parts.append("funcs=" + ", ".join(funcs))
            if ids:
                parts.append("ids=" + ", ".join(ids))
            if labels:
                parts.append("labels=" + ", ".join(labels))
            if parts:
                lines.append(f"UI {rel} | " + " | ".join(parts))
        else:
            routes = _rank_unique(row["routes"], prompt_toks, 10)
            cli = _rank_unique(row["cli"], prompt_toks, 8)
            artifacts = _rank_unique(row["artifacts"], prompt_toks, 6)
            if routes:
                parts.append("routes=" + ", ".join(routes))
            if cli:
                parts.append("cli=" + ", ".join(cli))
            if artifacts:
                parts.append("artifacts=" + ", ".join(artifacts))
            if parts:
                lines.append(f"SURFACE {rel} | " + " | ".join(parts))

    def _row_score(pair: tuple[int, str]) -> tuple[int, int, int]:
        idx, line = pair
        low = line.lower()
        hits = sum(1 for t in prompt_toks if t in low)
        return (0 if line.startswith("UI ") else 1, -hits, idx)

    ranked = [line for _, line in sorted(enumerate(lines), key=_row_score)]
    out: list[str] = []
    used = 0
    for line in ranked:
        trimmed = _trim_line(line, 420)
        add = len(trimmed) + (1 if out else 0)
        if used + add > max_chars:
            continue
        out.append(trimmed)
        used += add
    return "\n".join(out)


def _expand_search_terms(prompt: str, extra_terms: Sequence[str] = ()) -> list[str]:
    toks: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        for t in _split_ident_tokens(str(raw or "")):
            if t in _SEARCH_EXTRA_STOPWORDS:
                continue
            if t not in seen:
                seen.add(t)
                toks.append(t)

    text = str(prompt or "")
    _add(text)
    for w in re.findall(r"[A-Za-z][A-Za-z0-9_]{2,}", text.lower()):
        if w in _SEARCH_IMPORTANT_WORDS and w not in seen:
            seen.add(w)
            toks.append(w)
    for e in extra_terms:
        _add(str(e or ""))
        s = str(e or "").strip().lower()
        if len(s) >= 3 and s not in seen:
            seen.add(s)
            toks.append(s)
    try:
        from .prompt_improve import _extract_goal_keywords

        for kw in sorted(_extract_goal_keywords(text)):
            _add(kw)
    except Exception:
        pass
    return toks[:32]


def _symbol_from_hit_line(line: str) -> str:
    for rx in _SYMBOL_LINE_RES:
        m = rx.search(line)
        if m:
            return m.group(1)
    return ""


def search_workspace_content(
    prompt: str,
    cwd: Path | str,
    known_files: Sequence[str],
    *,
    extra_terms: Sequence[str] = (),
    max_hits: int = 16,
    max_files: int = 260,
) -> list[dict[str, Any]]:
    """Local deterministic grep over real code/UI/JSON content for symptom-language prompts."""
    root = Path(cwd).resolve()
    if not root.is_dir():
        return []
    terms = _expand_search_terms(prompt, extra_terms)
    if not terms:
        return []
    exact_terms: list[str] = []
    for e in [*extra_terms, *re.findall(r"`([^`\n]{4,60})`", str(prompt or ""))]:
        s = str(e or "").strip().strip("`'\"()[]{}")
        if 4 <= len(s) <= 80 and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_./-]*", s):
            low = s.lower()
            if low not in exact_terms:
                exact_terms.append(low)
    term_weights = {t: (1 if t in _GENERIC_SEARCH_TERMS else 3) for t in terms}
    for et in exact_terms:
        term_weights[et] = 4
    skip_parts = {
        ".git", ".hg", ".svn", "node_modules", "dist", "build", "coverage",
        "reports", "__pycache__", ".pytest_cache", ".mypy_cache", ".venv", "venv",
    }
    seen_paths: set[str] = set()
    candidates: list[str] = []
    for fp in known_files:
        norm = str(fp or "").replace("\\", "/").strip()
        if not norm or norm in seen_paths or _is_test_rel(norm):
            continue
        parts = [p for p in norm.split("/") if p]
        if any(p.startswith(".") or p.lower() in skip_parts for p in parts[:-1]):
            continue
        if Path(norm).suffix.lower() not in _SEARCH_EXTS:
            continue
        seen_paths.add(norm)
        candidates.append(norm)
        if len(candidates) >= max_files:
            break
    hits: list[dict[str, Any]] = []
    term_bytes = [t.encode("utf-8") for t in [*terms, *exact_terms]]
    for rel in candidates:
        rel_low = rel.lower()
        path_terms = [
            t for t in terms
            if re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", rel_low)
        ]
        path_terms.extend(et for et in exact_terms if et in rel_low)
        raw = _safe_read_bytes(root / rel)
        if not raw:
            continue
        raw_low = raw.lower()
        if not path_terms and not any(tb in raw_low for tb in term_bytes):
            continue
        text = raw.decode("utf-8", errors="replace")
        is_ui = Path(rel).suffix.lower() in _UI_EXTS
        raw_lines = text.splitlines(keepends=True)
        starts: list[int] = []
        pos = 0
        for rl in raw_lines:
            starts.append(pos)
            pos += len(rl)
        text_low = text.lower()
        line_terms: dict[int, set[str]] = {}
        for t in terms:
            tl = t.lower()
            start = 0
            while True:
                idx = text_low.find(tl, start)
                if idx < 0:
                    break
                start = idx + len(tl)
                before = text_low[idx - 1] if idx > 0 else ""
                after = text_low[idx + len(tl)] if (idx + len(tl)) < len(text_low) else ""
                if before.isalnum() or after.isalnum():
                    continue
                li = bisect_right(starts, idx) - 1
                if 0 <= li < len(raw_lines):
                    line_terms.setdefault(li, set()).add(tl)
        for et in exact_terms:
            start = 0
            while True:
                idx = text_low.find(et, start)
                if idx < 0:
                    break
                start = idx + len(et)
                li = bisect_right(starts, idx) - 1
                if 0 <= li < len(raw_lines):
                    line_terms.setdefault(li, set()).add(et)
        per_file_hits: list[dict[str, Any]] = []
        for li in sorted(line_terms):
            stripped = raw_lines[li].rstrip("\r\n").strip()
            if not stripped or len(stripped) > 1200:
                continue
            found_set = line_terms[li]
            uniq_found = sorted(found_set)
            sc = sum(term_weights.get(f, 3) for f in found_set)
            if _STRUCT_LINE_RE.search(stripped):
                sc += 3
            if is_ui:
                sc += 2
            if path_terms:
                sc += 4 + sum(min(term_weights.get(t, 3), 3) for t in path_terms)
            per_file_hits.append({
                "path": rel,
                "line": li + 1,
                "snippet": _trim_line(stripped, 140),
                "score": sc + (4 if _symbol_from_hit_line(stripped) else 0),
                "terms": uniq_found[:4],
                "symbol": _symbol_from_hit_line(stripped),
            })
        best_hits = per_file_hits
        if not best_hits and path_terms:
            first_line = next((ln.strip() for ln in raw_lines if ln.strip()), rel)
            best_hits.append({
                "path": rel,
                "line": 1,
                "snippet": _trim_line(first_line, 140),
                "score": 6 + min(len(path_terms), 4),
                "terms": path_terms[:4],
                "symbol": "",
            })
        if best_hits:
            best_hits.sort(key=lambda h: -h["score"])
            hits.extend(best_hits[:4])
    hits.sort(key=lambda h: (-h["score"], len(h["path"]), h["path"], h["line"]))
    out: list[dict[str, Any]] = []
    per_path: dict[str, int] = {}
    for h in hits:
        p = h["path"]
        if per_path.get(p, 0) >= 3:
            continue
        per_path[p] = per_path.get(p, 0) + 1
        out.append(h)
        if len(out) >= max_hits:
            break
    return out


def render_search_hits(
    hits: Sequence[Mapping[str, Any]] | None,
    *,
    max_chars: int = 2400,
) -> str:
    if not hits:
        return ""
    lines: list[str] = []
    used = 0
    for h in hits:
        if not isinstance(h, Mapping):
            continue
        path = str(h.get("path") or "").strip()
        try:
            line = int(h.get("line") or 0)
        except (TypeError, ValueError):
            line = 0
        snippet = str(h.get("snippet") or "").strip()
        sym = str(h.get("symbol") or "").strip()
        if not path:
            continue
        sym_tag = f" [{sym}]" if sym else ""
        row = _trim_line(f"- {path}:{line}{sym_tag}: {snippet}", 220)
        add = len(row) + (1 if lines else 0)
        if used + add > max_chars:
            break
        lines.append(row)
        used += add
    return "\n".join(lines)
