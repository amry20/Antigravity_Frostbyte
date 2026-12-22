"""High-ROI developer intelligence tools: fb_diagnose, fb_impact, and fb_doc_drift."""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from .batch_tools import unwrap_windows_shell_wrapper
from .composite_tools import (
    _IgnoreMatcher,
    _ancestor_chain,
    _find_ignore_root,
    cap_utf8_bytes,
    is_vendored_or_backup_dir,
)
from .condenser import condense, strip_ansi
from .context_store import ContextStore
from .refs import _iter_source_files, find_references
from .symbol_reader import get_or_build_index

# Error location extractors ordered from most specific to general
_LOC_PATTERNS: tuple[re.Pattern[str], ...] = (
    # MSBuild / dotnet: [1>]path\File.cs(123,45[,123,50]): error CS1002: ; expected [Proj.csproj]
    re.compile(
        r"^\s*(?:\d+>)?([A-Za-z]:[^(\r\n]+|[^(\s\r\n][^\r\n(]*?)\((\d+)(?:,\d+){0,3}\)\s*:\s*((?:fatal\s+)?error\b.*)$",
        re.IGNORECASE,
    ),
    # .NET stack trace: at Foo.Bar() in C:\path\File.cs:line 123
    re.compile(r"\bin\s+([A-Za-z]:[^:\r\n]+|[^\s:\r\n]+\.(?:cs|fs|vb)):line\s+(\d+)\b", re.IGNORECASE),
    # Python traceback: File "path/to/file.py", line 123, in func
    re.compile(r'^\s*File\s+"([^"]+)",\s+line\s+(\d+)(?:,\s*(.*))?$'),
    # gcc/clang/ruff/mypy/pytest/go/rust: path/file.ext:123:45: error: ...  or  tests/x.py:42: AssertionError
    re.compile(
        r"^\s*([A-Za-z]:[^:\r\n]+|[^\s:\r\n]+?\.(?:py|cs|c|cc|cpp|cxx|h|hh|hpp|hxx|ts|tsx|js|jsx|rs|go|java)):(\d+)(?::\d+)?\s*:\s*(.*)$"
    ),
)
_MSBUILD_PROJ_TRAILER_RE = re.compile(
    r"\[([^\[\]]+\.(?:csproj|vbproj|fsproj|vcxproj|props|targets))\]\s*$",
    re.IGNORECASE,
)

_SKIP_EXTERNAL_LOC_RE = re.compile(
    r"(?:site-packages|dist-packages|[/\\]Lib[/\\]|[/\\]_pytest[/\\]|[/\\]pluggy[/\\]|[/\\]usr[/\\]include)",
    re.IGNORECASE,
)

_GIT_DIFF_FILE_RE = re.compile(r"^\+\+\+\s+b/(.+)$")
_GIT_DIFF_HUNK_RE = re.compile(r"^@@\s+-\d+(?:,\d+)?\s+\+(\d+)(?:,(\d+))?\s+@@")

_TEST_FILE_PATTERNS = (
    re.compile(r"^test_.+\.py$", re.IGNORECASE),
    re.compile(r"^.+_test\.py$", re.IGNORECASE),
    re.compile(r"^.+Tests?\.cs$", re.IGNORECASE),
    re.compile(r"^.+_test\.(?:c|cc|cpp|cxx|go|rs)$", re.IGNORECASE),
    re.compile(r"^test_.+\.(?:c|cc|cpp|cxx)$", re.IGNORECASE),
    re.compile(r"^.+\.(?:test|spec)\.(?:ts|tsx|js|jsx)$", re.IGNORECASE),
)

_DOC_TEST_CLAIM_RE = re.compile(r"\b(\d[\d,]*)\s+(?:tests?\s+passed|passed|tests?(?!\s+files?\b))\b", re.IGNORECASE)
_DOC_NET_VER_RE = re.compile(r"(?:^|[\s(`])(?:\.NET\s+|net)(\d+)(?:\.0)?\b", re.IGNORECASE)
_DOC_BACKTICK_PATH_RE = re.compile(
    r"`((?:src|plugin|scripts|tools|tests|docs)/[A-Za-z0-9_./-]+\.[A-Za-z0-9]+)`"
)
_CSPROJ_TFM_RE = re.compile(r"<TargetFrameworks?>([^<]+)</TargetFrameworks?>", re.IGNORECASE)


def _resolve_error_path(
    raw_path: str,
    base_dir: Path,
    extra_base_dirs: list[Path] | None = None,
) -> Path | None:
    cleaned = raw_path.strip().strip('"').strip("'")
    if not cleaned:
        return None
    p = Path(cleaned)
    if p.is_absolute():
        return p if p.is_file() else None
    for root_cand in (base_dir, *(extra_base_dirs or ())):
        try:
            cand = (root_cand / p).resolve()
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def _extract_error_locations(
    raw_text: str,
    *,
    base_dir: Path,
    max_locations: int = 6,
) -> list[tuple[Path, int, str]]:
    """Extract unique repo-local (file, line, detail) tuples from compiler/test output."""
    found: list[tuple[Path, int, str]] = []
    seen: set[tuple[str, int]] = set()
    lines = raw_text.splitlines()

    for idx, ln in enumerate(lines):
        for pat in _LOC_PATTERNS:
            m = pat.match(ln) or (pat.search(ln) if "in\\s+" in pat.pattern else None)
            if not m:
                continue
            raw_p = m.group(1)
            try:
                lineno = int(m.group(2))
            except (TypeError, ValueError):
                continue
            if lineno <= 0:
                continue
            detail = (m.group(3) or "").strip() if m.lastindex and m.lastindex >= 3 else ""
            # Skip noisy non-error matches on generic `path:line: text` unless error-like
            if pat is _LOC_PATTERNS[-1] and detail:
                low = detail.lower()
                if low.startswith("warning:") or low.startswith("note:"):
                    break
                if not any(
                    tok in low
                    for tok in (
                        "error", "fail", "assert", "exception", "traceback",
                        "undefined", "syntax", "typeerror", "valueerror", "keyerror",
                        "nameerror", "attributeerror", "importerror", "e ", "e1", "e2", "e3", "e4", "e5", "f4", "f8",
                    )
                ):
                    # Also accept pytest failure line if followed by `E   ` within 3 lines
                    nxt_window = "\n".join(lines[idx + 1 : idx + 4])
                    if "E   " not in nxt_window and "AssertionError" not in nxt_window:
                        break
            if _SKIP_EXTERNAL_LOC_RE.search(raw_p):
                break
            extra_bases: list[Path] = []
            m_proj = _MSBUILD_PROJ_TRAILER_RE.search(ln)
            if m_proj:
                proj_p = Path(m_proj.group(1).strip())
                if not proj_p.is_absolute():
                    proj_p = (base_dir / proj_p).resolve()
                if proj_p.parent.is_dir():
                    extra_bases.append(proj_p.parent)
            resolved = _resolve_error_path(raw_p, base_dir, extra_base_dirs=extra_bases)
            if resolved is None:
                break
            key = (str(resolved).lower(), lineno)
            if key not in seen:
                seen.add(key)
                found.append((resolved, lineno, detail[:140]))
                if len(found) >= max_locations:
                    return found
            break
    return found


def _render_error_slice(path: Path, lineno: int, *, context_lines: int, base_dir: Path) -> str:
    try:
        file_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return f"### {path.name}:{lineno}\n[error reading file: {exc}]"
    total = len(file_lines)
    if total == 0:
        return f"### {path.name}:{lineno}\n(empty file)"
    start = max(1, lineno - context_lines)
    end = min(total, lineno + context_lines)
    try:
        rel = path.relative_to(base_dir).as_posix()
    except ValueError:
        rel = str(path)
    rendered = [f"### {rel}:{start}-{end} (error at L{lineno} of {total})"]
    for i in range(start, end + 1):
        prefix = ">>>" if i == lineno else "   "
        rendered.append(f"{prefix} {i}: {file_lines[i - 1]}")
    return "\n".join(rendered)


def diagnose_command(
    command: str,
    *,
    cwd: str | None = None,
    context_lines: int = 8,
    timeout_ms: int = 60_000,
    max_bytes: int = 8400,
    store: ContextStore | None = None,
) -> str:
    """Run a build/test command, condense errors, and auto-bundle code slices around failing lines."""
    raw_cmd = str(command or "").strip()
    if not raw_cmd:
        return "[frostbyte diagnose: empty command]"

    base_dir = Path(cwd).resolve() if cwd else Path.cwd().resolve()
    if not base_dir.is_dir():
        return f"[frostbyte diagnose: directory not found: {base_dir}]"

    ctx = max(1, min(20, int(context_lines)))
    timeout_s = max(1.0, min(300.0, float(timeout_ms) / 1000.0))
    eff_cmd = unwrap_windows_shell_wrapper(raw_cmd) if os.name == "nt" else raw_cmd

    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            eff_cmd,
            shell=True,
            cwd=str(base_dir),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
        rc = proc.returncode
        combined = strip_ansi((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
    except subprocess.TimeoutExpired:
        rc = 124
        combined = f"TIMEOUT after {timeout_s:.1f}s"
    except Exception as exc:
        rc = 1
        combined = f"ERROR: {exc}"
    elapsed_ms = int((time.perf_counter() - t0) * 1000)

    source_note = ""
    if store is not None and combined:
        try:
            idx = store.index_text(
                f"diagnose:{raw_cmd[:60]}",
                combined,
                source_type="log",
            )
            source_note = f" | source_id={idx.source_id}"
        except Exception:
            source_note = ""

    raw_bytes = len(combined.encode("utf-8", errors="replace"))
    status = "PASS" if rc == 0 else f"FAIL(rc={rc})"
    header = f"[fb_diagnose {status} | {elapsed_ms}ms | raw={raw_bytes:,} B{source_note}]\ncmd: {raw_cmd}"

    if rc == 0:
        tail_lines = combined.splitlines()[-12:] if combined else ["(no output)"]
        return cap_utf8_bytes(f"{header}\n\n" + "\n".join(tail_lines), max_bytes=max_bytes)

    # Condense diagnostics into ~45% of budget, reserve remainder for auto-sliced source code
    diag_budget = max(1200, int(max_bytes * 0.45))
    cond = condense(combined, max_bytes=diag_budget)
    locs = _extract_error_locations(combined, base_dir=base_dir, max_locations=6)

    parts = [header, "\n## Diagnostics\n" + cond.text]
    if locs:
        parts.append(f"\n## Auto-Sliced Error Context ({len(locs)} location(s), ±{ctx} lines)")
        used = len("\n".join(parts).encode("utf-8", errors="replace"))
        for fpath, lineno, detail in locs:
            block = _render_error_slice(fpath, lineno, context_lines=ctx, base_dir=base_dir)
            if detail:
                block = f"{block}\n    ^ {detail}"
            b_len = len(block.encode("utf-8", errors="replace"))
            if used + b_len + 64 > max_bytes:
                parts.append("[... additional error slices omitted at byte cap]")
                break
            parts.append(block)
            used += b_len
    else:
        parts.append("\n## Auto-Sliced Error Context\n(no local file:line error locations parsed from output)")

    return cap_utf8_bytes("\n".join(parts), max_bytes=max_bytes)


def _git_changed_file_lines(root: Path) -> tuple[dict[str, list[int]], str | None]:
    """Return {rel_path: [changed_line_numbers]} from git diff HEAD (or unstaged diff)."""
    for args in (["git", "diff", "-U0", "HEAD"], ["git", "diff", "-U0"]):
        try:
            proc = subprocess.run(
                args,
                cwd=str(root),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {}, f"git diff unavailable: {exc}"
        if proc.returncode == 0:
            changed: dict[str, list[int]] = {}
            cur_file: str | None = None
            for ln in (proc.stdout or "").splitlines():
                mf = _GIT_DIFF_FILE_RE.match(ln)
                if mf:
                    cur_file = mf.group(1).strip()
                    changed.setdefault(cur_file, [])
                    continue
                mh = _GIT_DIFF_HUNK_RE.match(ln)
                if mh and cur_file is not None:
                    start = int(mh.group(1))
                    count = int(mh.group(2)) if mh.group(2) is not None else 1
                    if count == 0:
                        changed[cur_file].append(max(1, start))
                    else:
                        changed[cur_file].extend(range(start, start + min(count, 200)))
            return changed, None
    return {}, "git diff failed (not a git repository or no commits)"


def _git_untracked_files(root: Path) -> list[str]:
    """Return sorted relative paths of untracked non-ignored files in a git repo."""
    try:
        proc = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard"],
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    return sorted(
        ln.strip().replace("\\", "/")
        for ln in (proc.stdout or "").splitlines()
        if ln.strip()
    )


def _git_status_entries(root: Path) -> list[tuple[str, str]]:
    """Return [(status_code, rel_path)] from `git status --porcelain`."""
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    entries: list[tuple[str, str]] = []
    for ln in (proc.stdout or "").splitlines():
        if len(ln) < 4:
            continue
        code = ln[:2].strip() or "M"
        rel = ln[3:].strip().replace("\\", "/")
        if rel:
            entries.append((code, rel))
    return entries


def _is_test_file(path: Path) -> bool:
    name = path.name
    return any(p.match(name) for p in _TEST_FILE_PATTERNS)


def _find_related_tests(
    root: Path,
    changed_files: list[str],
    ref_files: set[str],
    *,
    source_files: list[Path] | None = None,
) -> list[str]:
    """Discover test files matching changed module stems or referencing changed symbols."""
    candidates: list[str] = []
    seen: set[str] = set()

    for rf in sorted(ref_files):
        p = Path(rf)
        if _is_test_file(p) and rf not in seen:
            seen.add(rf)
            candidates.append(rf)

    stems = {Path(cf).stem.lower() for cf in changed_files if not _is_test_file(Path(cf))}
    if stems:
        if source_files is not None:
            for fp in source_files:
                if not _is_test_file(fp):
                    continue
                low = fp.name.lower()
                if any(st and len(st) >= 3 and st in low for st in stems):
                    try:
                        rel = fp.relative_to(root).as_posix()
                    except ValueError:
                        rel = str(fp)
                    if rel not in seen:
                        seen.add(rel)
                        candidates.append(rel)
                        if len(candidates) >= 16:
                            return candidates
            return candidates
        skip_dirs = {".git", "node_modules", ".venv", "venv", "__pycache__", "bin", "obj", ".backup", "dist", "build"}
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in skip_dirs and not d.startswith(".")]
            for fn in filenames:
                fp = Path(dirpath) / fn
                if not _is_test_file(fp):
                    continue
                low = fn.lower()
                if any(st and len(st) >= 3 and st in low for st in stems):
                    rel = fp.relative_to(root).as_posix()
                    if rel not in seen:
                        seen.add(rel)
                        candidates.append(rel)
                        if len(candidates) >= 16:
                            return candidates
    return candidates


_REF_LINE_RE = re.compile(r"^\[(def|ref)\]\s+([^\s:|]+):(\d+)\|(.*)$")
_CSHARP_TS_IFACE_BASES_RE = re.compile(
    r"\b(?:class|record|struct)\s+([A-Za-z_]\w*)(?:<[^>]+>)?\s*(?::|implements)\s*([^{;]+)"
)
_PY_IFACE_BASES_RE = re.compile(r"\bclass\s+([A-Za-z_]\w*)\s*\(([^)]+)\)\s*:")
_DI_REG_RE = re.compile(
    r"\bAdd(?:Singleton|Scoped|Transient|KeyedSingleton|KeyedScoped|KeyedTransient)\s*<\s*([A-Za-z_]\w*)\s*,\s*([A-Za-z_]\w*)\s*>"
)


def _parse_ref_hits(ref_text: str) -> list[tuple[str, str, int, str]]:
    """Parse `[def|ref] rel_path:line|snippet` rows from `find_references` output."""
    out: list[tuple[str, str, int, str]] = []
    for ln in ref_text.splitlines():
        m = _REF_LINE_RE.match(ln.strip())
        if not m:
            continue
        tag, rel, lineno_s, snippet = m.group(1), m.group(2).replace("\\", "/"), m.group(3), m.group(4)
        try:
            lineno = int(lineno_s)
        except ValueError:
            continue
        out.append((tag, rel, lineno, snippet))
    return out


_CONTAINER_SYMBOL_KINDS = frozenset({
    "class",
    "struct",
    "record",
    "record_class",
    "record_struct",
    "interface",
    "enum",
    "enum_class",
    "trait",
    "impl",
    "namespace",
    "top_level",
    "module",
    "type",
})


def _resolve_enclosing_symbol(
    root_path: Path,
    rel_path: str,
    line_no: int,
    *,
    allow_container_fallback: bool = False,
    index_dir: Path | None = None,
) -> str | None:
    """Resolve the innermost enclosing callable symbol at `rel_path:line_no`.

    Avoids falling back to broad container classes/structs during transitive caller
    hops (which would otherwise fan out to unrelated lexical references of the class).
    """
    fpath = root_path / rel_path
    if not fpath.is_file() or _is_test_file(fpath):
        return None
    try:
        idx = get_or_build_index(fpath, index_dir=index_dir)
    except (OSError, ValueError):
        return None
    best_callable: tuple[int, str] | None = None
    best_container: tuple[int, str] | None = None
    for sym in idx.symbols:
        if sym.kind in {"namespace", "top_level"}:
            continue
        if sym.start_line <= line_no <= sym.end_line:
            span = sym.end_line - sym.start_line
            if sym.kind not in _CONTAINER_SYMBOL_KINDS:
                if best_callable is None or span < best_callable[0]:
                    best_callable = (span, sym.qualname)
            elif allow_container_fallback:
                if best_container is None or span < best_container[0]:
                    best_container = (span, sym.qualname)
    if best_callable is not None:
        return best_callable[1]
    if best_container is not None:
        return best_container[1]
    return None


def _discover_interface_di_relations(
    root_path: Path,
    sym: str,
    hits: list[tuple[str, str, int, str]],
) -> list[tuple[str, str]]:
    """Heuristically discover interface/implementation or DI companion symbols (bounded, non-LSP)."""
    related: list[tuple[str, str]] = []
    seen: set[str] = {sym}
    cls_part, method_part = (sym.rsplit(".", 1)[0], sym.rsplit(".", 1)[1]) if "." in sym else (sym, "")
    cls_leaf = cls_part.rsplit(".", 1)[-1]

    # 1. Inspect class definitions in files where `sym` is defined to find base interfaces (e.g. `class Foo : IFoo`)
    def_files = {rel for tag, rel, _, _ in hits if tag == "def"}
    for rel in sorted(def_files)[:3]:
        fpath = root_path / rel
        if not fpath.is_file():
            continue
        try:
            text = fpath.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for m in _CSHARP_TS_IFACE_BASES_RE.finditer(text):
            if m.group(1) != cls_leaf:
                continue
            for base in re.findall(r"\b(I[A-Z][A-Za-z0-9_]*)\b", m.group(2)):
                cand = f"{base}.{method_part}" if method_part else base
                if cand not in seen:
                    seen.add(cand)
                    related.append((cand, f"interface of {cls_leaf}"))
        for m in _PY_IFACE_BASES_RE.finditer(text):
            if m.group(1) != cls_leaf:
                continue
            for base in re.findall(r"\b([A-Za-z_]\w*)\b", m.group(2)):
                if re.match(r"^I[A-Z]", base) or base.endswith(("Interface", "Protocol")):
                    cand = f"{base}.{method_part}" if method_part else base
                    if cand not in seen:
                        seen.add(cand)
                        related.append((cand, f"interface of {cls_leaf}"))

    # 2. If `sym` looks like an interface (`IFoo` or `IFoo.Bar`), discover implementations & DI registrations from hits
    if re.match(r"^I[A-Z][A-Za-z0-9_]*$", cls_leaf):
        for _, _, _, snippet in hits:
            for m in _DI_REG_RE.finditer(snippet):
                iface, impl = m.group(1), m.group(2)
                if iface == cls_leaf:
                    cand = f"{impl}.{method_part}" if method_part else impl
                    if cand not in seen:
                        seen.add(cand)
                        related.append((cand, f"DI impl of {cls_leaf}"))
            m_cls = _CSHARP_TS_IFACE_BASES_RE.search(snippet)
            if m_cls and re.search(rf"\b{re.escape(cls_leaf)}\b", m_cls.group(2)):
                impl = m_cls.group(1)
                cand = f"{impl}.{method_part}" if method_part else impl
                if cand not in seen:
                    seen.add(cand)
                    related.append((cand, f"impl of {cls_leaf}"))

    return related[:4]


def analyze_impact(
    *,
    root: str = ".",
    symbols: list[str] | None = None,
    include_tests: bool = True,
    depth: int = 2,
    max_bytes: int = 8400,
    index_dir: Path | None = None,
) -> str:
    """Analyze git diff (or explicit symbols) -> changed symbols, cross-file callers (bounded hops + DI/interface), and related tests."""
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        return f"[fb_impact: directory not found: {root_path}]"

    eff_depth = max(1, min(3, int(depth)))
    target_symbols: list[str] = [str(s).strip() for s in (symbols or []) if str(s).strip()]
    changed_files: list[str] = []
    changed_sym_lines: list[str] = []

    if not target_symbols:
        changed_map, err = _git_changed_file_lines(root_path)
        if err:
            return f"[fb_impact: {err}; pass explicit symbols=[...] to analyze without git]"
        untracked_files = _git_untracked_files(root_path)
        if not changed_map and not untracked_files:
            status_entries = _git_status_entries(root_path)
            if status_entries:
                preview_items = [f"{p} ({st})" for st, p in status_entries[:8]]
                if len(status_entries) > 8:
                    preview_items.append(f"+{len(status_entries) - 8} more")
                preview = ", ".join(preview_items)
                return (
                    f"[fb_impact: working tree has {len(status_entries)} dirty git entry(ies) "
                    f"without text hunk diffs (e.g. deleted/binary/mode-only/submodule): {preview}; "
                    "pass symbols=[...] to inspect specific symbols]"
                )
            return "[fb_impact: working tree clean (no modified or untracked files); pass symbols=[...] to inspect specific symbols]"
        changed_files = sorted(set(changed_map.keys()) | set(untracked_files))
        seen_syms: set[str] = set()
        for rel in sorted(changed_map.keys()):
            fpath = root_path / rel
            if not fpath.is_file():
                continue
            line_set = set(changed_map[rel])
            try:
                idx = get_or_build_index(fpath, index_dir=index_dir)
            except (OSError, ValueError):
                continue
            file_syms: list[str] = []
            for sym in idx.symbols:
                if any(sym.start_line <= ln <= sym.end_line for ln in line_set):
                    # Prefer innermost symbol (method/function) over broad namespace
                    if sym.kind == "namespace":
                        continue
                    file_syms.append(f"{sym.qualname} ({sym.kind} L{sym.start_line}-{sym.end_line})")
                    if sym.qualname not in seen_syms and len(target_symbols) < 12:
                        seen_syms.add(sym.qualname)
                        target_symbols.append(sym.qualname)
            if file_syms:
                changed_sym_lines.append(f"- `{rel}`: {', '.join(file_syms[:6])}")
            else:
                changed_sym_lines.append(f"- `{rel}`: (no enclosing code symbols)")
        for rel in untracked_files[:20]:
            if rel in changed_map:
                continue
            fpath = root_path / rel
            if not fpath.is_file():
                changed_sym_lines.append(f"- `{rel}` (untracked)")
                continue
            file_syms = []
            try:
                idx = get_or_build_index(fpath, index_dir=index_dir)
            except (OSError, ValueError):
                idx = None
            if idx is not None and idx.lang != "text":
                for sym in idx.symbols:
                    if sym.kind in {"namespace", "top_level"}:
                        continue
                    file_syms.append(f"{sym.qualname} ({sym.kind} L{sym.start_line}-{sym.end_line})")
                    if sym.qualname not in seen_syms and len(target_symbols) < 12:
                        seen_syms.add(sym.qualname)
                        target_symbols.append(sym.qualname)
                    if len(file_syms) >= 6:
                        break
            if file_syms:
                changed_sym_lines.append(f"- `{rel}` (untracked): {', '.join(file_syms)}")
            else:
                changed_sym_lines.append(f"- `{rel}` (untracked)")

    parts: list[str] = [
        f"[fb_impact: root={root_path.name} | depth={eff_depth} | mode=lexical+enclosing-symbol (heuristic DI/interface, non-LSP)]"
    ]
    if changed_sym_lines:
        parts.append("\n## Changed Files & Symbols")
        parts.extend(changed_sym_lines[:20])

    ref_files: set[str] = set()
    visited_syms: set[str] = set(target_symbols[:10])
    hop_frontier: list[tuple[str, str]] = []  # (caller_sym, via_sym)
    di_notes: list[str] = []
    di_extra_syms: list[tuple[str, str]] = []
    shared_code_files = _iter_source_files(root_path, code_only=True) if target_symbols else []
    shared_file_cache: dict[Path, bytes] = {}

    parts.append("\n## Callers / References (hop 1)")
    if not target_symbols:
        parts.append("(no symbols identified)")
    else:
        hop1_budget = int((max_bytes - 1600) * (0.62 if eff_depth > 1 else 1.0))
        per_sym_budget = max(512, hop1_budget // max(1, min(len(target_symbols), 8)))
        for sym in target_symbols[:10]:
            _, ref_text, _, _, _ = find_references(
                sym,
                root_path,
                limit=10,
                max_bytes=min(1400, per_sym_budget),
                index_dir=index_dir,
                code_only=True,
                truncation_hint="use fb_refs(symbol=..., limit=...) for full list",
                source_files=shared_code_files,
                file_cache=shared_file_cache,
            )
            parts.append(f"### `{sym}`\n{ref_text}")
            hits = _parse_ref_hits(ref_text)
            for tag, rel, lineno, _ in hits:
                ref_files.add(rel)
                if tag == "ref" and eff_depth > 1:
                    enclosing = _resolve_enclosing_symbol(root_path, rel, lineno, index_dir=index_dir)
                    if enclosing and enclosing not in visited_syms and len(hop_frontier) < 8:
                        visited_syms.add(enclosing)
                        hop_frontier.append((enclosing, sym))
            for rel_sym, reason in _discover_interface_di_relations(root_path, sym, hits):
                di_notes.append(f"- `{sym}` ↔ `{rel_sym}` ({reason})")
                if rel_sym not in visited_syms and len(di_extra_syms) < 4:
                    visited_syms.add(rel_sym)
                    di_extra_syms.append((rel_sym, sym))

    if di_notes:
        parts.append("\n## Interface / DI Relations")
        parts.extend(di_notes[:8])
        for rel_sym, via_sym in di_extra_syms:
            _, ref_text, _, _, _ = find_references(
                rel_sym,
                root_path,
                limit=6,
                max_bytes=900,
                index_dir=index_dir,
                code_only=True,
                truncation_hint="use fb_refs(symbol=..., limit=...) for full list",
                source_files=shared_code_files,
                file_cache=shared_file_cache,
            )
            parts.append(f"### `{rel_sym}` (via `{via_sym}`)\n{ref_text}")
            for tag, rel, lineno, _ in _parse_ref_hits(ref_text):
                ref_files.add(rel)
                if tag == "ref" and eff_depth > 1:
                    enclosing = _resolve_enclosing_symbol(root_path, rel, lineno, index_dir=index_dir)
                    if enclosing and enclosing not in visited_syms and len(hop_frontier) < 8:
                        visited_syms.add(enclosing)
                        hop_frontier.append((enclosing, rel_sym))

    # Bounded transitive caller hops (hop 2..eff_depth)
    cur_frontier = hop_frontier
    for hop in range(2, eff_depth + 1):
        if not cur_frontier:
            break
        parts.append(f"\n## Transitive Callers (hop {hop})")
        next_frontier: list[tuple[str, str]] = []
        per_hop_budget = max(512, min(900, 2200 // max(1, len(cur_frontier))))
        for caller_sym, via_sym in cur_frontier[:6]:
            _, ref_text, _, _, _ = find_references(
                caller_sym,
                root_path,
                limit=6,
                max_bytes=per_hop_budget,
                index_dir=index_dir,
                code_only=True,
                truncation_hint="use fb_refs(symbol=..., limit=...) for full list",
                source_files=shared_code_files,
                file_cache=shared_file_cache,
            )
            parts.append(f"### `{caller_sym}` (calls `{via_sym}`)\n{ref_text}")
            for tag, rel, lineno, _ in _parse_ref_hits(ref_text):
                ref_files.add(rel)
                if tag == "ref" and hop < eff_depth:
                    enclosing = _resolve_enclosing_symbol(root_path, rel, lineno, index_dir=index_dir)
                    if enclosing and enclosing not in visited_syms and len(next_frontier) < 6:
                        visited_syms.add(enclosing)
                        next_frontier.append((enclosing, caller_sym))
        cur_frontier = next_frontier

    if include_tests:
        rel_tests = _find_related_tests(
            root_path,
            changed_files,
            ref_files,
            source_files=shared_code_files if shared_code_files else None,
        )
        parts.append("\n## Suggested Tests")
        if rel_tests:
            for tf in rel_tests[:12]:
                parts.append(f"- `{tf}`")
        else:
            parts.append("(no matching test files found)")

    return cap_utf8_bytes("\n".join(parts), max_bytes=max_bytes)


def _detect_repo_net_versions(root: Path) -> list[int]:
    versions: set[int] = set()
    skip_dirs = {".git", "node_modules", ".venv", "venv", "bin", "obj", ".backup"}
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs and not d.startswith(".")]
        for fn in filenames:
            if not fn.lower().endswith(".csproj"):
                continue
            scanned += 1
            try:
                txt = (Path(dirpath) / fn).read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for m in _CSPROJ_TFM_RE.finditer(txt):
                for part in m.group(1).split(";"):
                    vm = re.search(r"net(\d+)\.0", part.strip(), re.IGNORECASE)
                    if vm:
                        versions.add(int(vm.group(1)))
            if scanned >= 24:
                break
        if scanned >= 24:
            break
    return sorted(versions, reverse=True)


_DOC_SKIP_DIRS_LOWER = frozenset({
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "bin",
    "obj",
    "packages",
    "target",
    "dist",
    "build",
    ".frostbyte",
    ".gemini",
    ".vs",
    ".idea",
    "reports",
})

_CANONICAL_ROOT_DOCS = (
    "README.md",
    "Architecture.md",
    "MEMORY.md",
    "GLOSSARY.md",
    "AGENTS.md",
    "CLAUDE.md",
)


def _discover_repo_docs(
    root_path: Path,
    *,
    max_docs: int = 60,
    include_vendored: bool = False,
) -> dict[str, list[str]]:
    """Discover active markdown docs across root and subdirectories (respecting ignore & vendored rules)."""
    ignore_root = _find_ignore_root(root_path)
    matcher = _IgnoreMatcher(ignore_root)
    for anc in _ancestor_chain(ignore_root, root_path):
        matcher.load_dir(anc)

    candidates: list[tuple[int, str, Path]] = []
    seen_rel: set[str] = set()
    canonical_order = {name.lower(): idx for idx, name in enumerate(_CANONICAL_ROOT_DOCS)}

    for dirpath, dirnames, filenames in os.walk(root_path):
        cur_dir = Path(dirpath)
        matcher.load_dir(cur_dir)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            dl = d.lower()
            if (
                dl in _DOC_SKIP_DIRS_LOWER
                or d.startswith(".")
                or is_vendored_or_backup_dir(d, dir_path=cur_dir / d, include_vendored=include_vendored)
            ):
                continue
            if matcher.is_ignored(cur_dir / d, is_dir=True):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fn in sorted(filenames):
            if not fn.lower().endswith(".md"):
                continue
            p = cur_dir / fn
            if matcher.is_ignored(p, is_dir=False):
                continue
            try:
                if p.stat().st_size > 512_000:
                    continue
                rel = p.relative_to(root_path).as_posix()
            except (OSError, ValueError):
                continue
            if rel in seen_rel:
                continue
            seen_rel.add(rel)
            parts_low = [seg.lower() for seg in Path(rel).parts]
            if len(parts_low) == 1 and parts_low[0] in canonical_order:
                prio = canonical_order[parts_low[0]]
            elif len(parts_low) == 1:
                prio = 10
            elif parts_low[0] in {"docs", "doc", "documentation"}:
                prio = 20
            else:
                prio = 30
            candidates.append((prio, rel.lower(), p))

    candidates.sort(key=lambda item: (item[0], item[1]))
    docs: dict[str, list[str]] = {}
    for _, _, p in candidates[:max_docs]:
        try:
            rel = p.relative_to(root_path).as_posix()
            docs[rel] = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except (OSError, ValueError):
            continue
    return docs


_DOC_PATH_EXTS = frozenset({
    "cs", "csproj", "sln", "py", "pyi", "js", "jsx", "mjs", "cjs", "ts", "tsx",
    "c", "h", "cpp", "hpp", "cc", "go", "rs", "java", "kt", "swift", "rb", "php",
    "sh", "bash", "ps1", "psm1", "bat", "cmd", "md", "txt", "json", "yaml", "yml",
    "toml", "xml", "ini", "cfg", "conf", "sql", "html", "htm", "css", "scss",
    "razor", "cshtml", "proto", "cmake", "service", "env",
})
_DOC_INLINE_BACKTICK_RE = re.compile(r"`([^`\r\n]+)`")
_DOC_MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
_DOC_REL_PATH_RE = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.([A-Za-z0-9]+)$")
_DOC_PATH_ANCHOR_RE = re.compile(r"(?:#[^\s]*|:L?\d+(?:-L?\d+)?|:[A-Za-z_][A-Za-z0-9_.]*)$")


def _collect_doc_path_roots(root_path: Path) -> tuple[set[str], dict[str, list[Path]]]:
    """Collect top-level and 2nd-level project directory prefixes for doc path verification."""
    top_prefixes: set[str] = {"src", "plugin", "scripts", "tools", "tests", "docs"}
    sub_prefix_map: dict[str, list[Path]] = {}
    try:
        for child in root_path.iterdir():
            if not child.is_dir():
                continue
            name = child.name
            if name.startswith(".") or name.lower() in _DOC_SKIP_DIRS_LOWER or is_vendored_or_backup_dir(name, dir_path=child):
                continue
            if re.fullmatch(r"[A-Za-z0-9_.-]+", name):
                top_prefixes.add(name)
            try:
                for sub in child.iterdir():
                    if not sub.is_dir():
                        continue
                    sname = sub.name
                    if sname.startswith(".") or sname.lower() in _DOC_SKIP_DIRS_LOWER or is_vendored_or_backup_dir(sname, dir_path=sub):
                        continue
                    if re.fullmatch(r"[A-Za-z0-9_.-]+", sname):
                        sub_prefix_map.setdefault(sname, []).append(child)
            except OSError:
                pass
    except OSError:
        pass
    return top_prefixes, sub_prefix_map


def _normalize_doc_path_candidate(raw: str) -> str | None:
    s = raw.strip()
    if not s or " " in s or "\t" in s or "://" in s:
        return None
    if any(ch in s for ch in ("*", "?", "<", ">", "{", "}", "$", "|")):
        return None
    if s.startswith(("/", "\\", "~", "#")) or (len(s) >= 2 and s[1] == ":" and s[0].isalpha()):
        return None
    s = s.replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    s = _DOC_PATH_ANCHOR_RE.sub("", s)
    m = _DOC_REL_PATH_RE.match(s)
    if not m:
        return None
    if m.group(1).lower() not in _DOC_PATH_EXTS:
        return None
    return s


def _extract_doc_path_refs(
    line: str,
    top_prefixes: set[str],
    sub_prefix_map: dict[str, list[Path]],
) -> list[str]:
    """Extract normalized repo-relative file paths from inline backticks and markdown links."""
    found: list[str] = []
    seen: set[str] = set()
    for regex in (_DOC_INLINE_BACKTICK_RE, _DOC_MD_LINK_RE):
        for m in regex.finditer(line):
            norm = _normalize_doc_path_candidate(m.group(1))
            if not norm or norm in seen:
                continue
            first_seg = norm.split("/", 1)[0]
            if first_seg in top_prefixes or first_seg in sub_prefix_map:
                seen.add(norm)
                found.append(norm)
    return found


def detect_doc_drift(
    *,
    root: str = ".",
    max_bytes: int = 8000,
    max_docs: int = 60,
    include_vendored: bool = False,
) -> dict[str, Any]:
    """Deterministically detect stale/contradictory claims across active repository markdown docs."""
    root_path = Path(root).resolve()
    findings: list[dict[str, str]] = []
    if not root_path.is_dir():
        return {"ok": False, "findings": [{"kind": "error", "detail": f"directory not found: {root_path}"}], "rendered": f"[fb_doc_drift: directory not found: {root_path}]"}

    docs = _discover_repo_docs(root_path, max_docs=max_docs, include_vendored=include_vendored)
    top_prefixes, sub_prefix_map = _collect_doc_path_roots(root_path)
    paths_checked = 0
    test_claims_checked = 0
    framework_refs_checked = 0
    retired_tokens_checked = 0

    # 1. Cross-doc test count contradictions & comparison with tests/ file count
    test_claims: dict[str, list[tuple[int, int, str]]] = {}
    for dn, lines in docs.items():
        for idx, ln in enumerate(lines, start=1):
            for m in _DOC_TEST_CLAIM_RE.finditer(ln):
                try:
                    val = int(m.group(1).replace(",", ""))
                except ValueError:
                    continue
                if val > 0:
                    test_claims.setdefault(dn, []).append((idx, val, ln.strip()[:100]))
                    test_claims_checked += 1

    max_claim = max((val for lst in test_claims.values() for _, val, _ in lst), default=0)
    if max_claim >= 20:
        for dn, claims in test_claims.items():
            for lineno, val, snippet in claims:
                if val < max_claim * 0.5:
                    findings.append({
                        "kind": "test_count_drift",
                        "location": f"{dn}:{lineno}",
                        "detail": f"claims {val} tests/passed while another doc reports {max_claim}: {snippet}",
                    })
                    break

    # 2. TargetFramework (.NET) drift against .csproj files
    net_vers = _detect_repo_net_versions(root_path)
    if net_vers:
        highest = net_vers[0]
        for dn, lines in docs.items():
            mentioned: set[int] = set()
            first_line = 0
            for idx, ln in enumerate(lines, start=1):
                for m in _DOC_NET_VER_RE.finditer(ln):
                    v = int(m.group(1))
                    if 5 <= v <= 20:
                        mentioned.add(v)
                        framework_refs_checked += 1
                        if not first_line:
                            first_line = idx
            if mentioned and highest not in mentioned and max(mentioned) < highest:
                findings.append({
                    "kind": "framework_drift",
                    "location": f"{dn}:{first_line}",
                    "detail": f"mentions .NET {sorted(mentioned)} but repo .csproj targets .NET {highest} ({net_vers})",
                })

    # 3. Backticked / markdown-linked repo file paths that no longer exist
    for dn, lines in docs.items():
        doc_dir = (root_path / dn).parent
        missing_in_doc = 0
        in_fence = False
        for idx, ln in enumerate(lines, start=1):
            stripped_ln = ln.lstrip()
            if stripped_ln.startswith(("```", "~~~")):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            prose_low = re.sub(r"`[^`]*`", "", ln).lower()
            if any(
                w in prose_low
                for w in (
                    "removed",
                    "deleted",
                    "dibuang",
                    "dihapus",
                    "deprecated",
                    "tergantikan",
                    "rename ",
                    "renamed ",
                    "copy ",
                )
            ):
                continue
            for rel in _extract_doc_path_refs(ln, top_prefixes, sub_prefix_map):
                paths_checked += 1
                first_seg = rel.split("/", 1)[0]
                candidates = [root_path / rel, doc_dir / rel]
                if doc_dir != root_path and doc_dir.parent != root_path:
                    candidates.append(doc_dir.parent / rel)
                for sub_parent in sub_prefix_map.get(first_seg, ()):
                    candidates.append(sub_parent / rel)
                if not any(cand.exists() for cand in candidates):
                    findings.append({
                        "kind": "missing_path",
                        "location": f"{dn}:{idx}",
                        "detail": f"references `{rel}` which does not exist on disk",
                    })
                    missing_in_doc += 1
                    if missing_in_doc >= 5:
                        break
            if missing_in_doc >= 5:
                break

    # 4. Retired features listed in MEMORY.md still advertised in README.md / Architecture.md
    retired_tokens: list[str] = []
    if "MEMORY.md" in docs:
        in_retired = False
        for ln in docs["MEMORY.md"]:
            if re.match(r"^##\s+.*(?:dibuang|removed|deprecated|retired)", ln, re.IGNORECASE):
                in_retired = True
                continue
            if in_retired and ln.startswith("## "):
                in_retired = False
            if in_retired:
                for tok in re.findall(r"`([A-Za-z0-9_./-]{4,40})`", ln):
                    if tok not in retired_tokens and not tok.startswith(("git ", "python", "FROSTBYTE_")):
                        retired_tokens.append(tok)
    retired_tokens_checked = len(retired_tokens[:12])
    if retired_tokens:
        for dn, lines in docs.items():
            dn_base = Path(dn).name.lower()
            if dn_base in {"memory.md", "changelog.md"}:
                continue
            for idx, ln in enumerate(lines, start=1):
                prose_low = re.sub(r"`[^`]*`", "", ln).lower()
                if any(w in prose_low for w in ("removed", "deleted", "dibuang", "dihapus", "deprecated")):
                    continue
                for tok in retired_tokens[:12]:
                    if tok in ln:
                        findings.append({
                            "kind": "retired_feature_mention",
                            "location": f"{dn}:{idx}",
                            "detail": f"still mentions retired `{tok}` (listed as removed in MEMORY.md)",
                        })
                        break

    # 5. Ignore hygiene check for heavy directories in repo root
    heavy_present = [
        d for d in ("node_modules", "bin", "obj", ".backup", "dist", "build")
        if (root_path / d).is_dir()
    ]
    if heavy_present:
        ignore_text = ""
        for ig in (".gitignore", ".cbmignore"):
            p = root_path / ig
            if p.is_file():
                try:
                    ignore_text += "\n" + p.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    pass
        unignored = [d for d in heavy_present if d not in ignore_text]
        if unignored:
            findings.append({
                "kind": "ignore_hygiene",
                "location": ".cbmignore/.gitignore",
                "detail": f"heavy directory(ies) present without ignore entry: {', '.join(unignored)}",
            })

    ordered_docs = sorted(docs.keys(), key=lambda dn: (0 if "/" not in dn else 1, dn.lower()))
    preview_limit = 12
    audited_preview = ", ".join(ordered_docs[:preview_limit])
    if len(ordered_docs) > preview_limit:
        audited_preview += f" (+{len(ordered_docs) - preview_limit} more)"

    checks_summary = (
        f"Verified: {paths_checked} path ref(s), {test_claims_checked} test claim(s), "
        f"{framework_refs_checked} framework ref(s), {retired_tokens_checked} retired token(s)"
    )
    header = f"[fb_doc_drift: {len(findings)} finding(s) across {len(docs)} doc(s)]"
    if not findings:
        rendered = (
            f"{header}\n"
            f"Audited docs: {audited_preview}\n"
            f"{checks_summary}\n"
            "No contradictions or stale doc references detected."
        )
    else:
        rows = [header, f"Audited docs: {audited_preview}", checks_summary]
        for f in findings[:25]:
            rows.append(f"- [{f['kind']}] `{f['location']}` — {f['detail']}")
        if len(findings) > 25:
            rows.append(f"... +{len(findings) - 25} more findings omitted")
        rendered = cap_utf8_bytes("\n".join(rows), max_bytes=max_bytes)

    return {
        "ok": len(findings) == 0,
        "docs_checked": sorted(docs.keys()),
        "checks": {
            "paths_checked": paths_checked,
            "test_claims_checked": test_claims_checked,
            "framework_refs_checked": framework_refs_checked,
            "retired_tokens_checked": retired_tokens_checked,
        },
        "findings": findings,
        "rendered": rendered,
    }
