"""Reuse-first codebase symbol map, out-of-diff breaking-caller guard, and shortcut debt ledger.

Inspired by DietrichGebert/ponytail, adapted for FrostByte's deterministic,
zero-LLM-call, prefix-cache-safe architecture:
1. ``build_reuse_symbol_map``: 1-line-per-folder map of existing public symbols
   (shared modules prioritized first) so agents reuse existing code without extra searches.
2. ``detect_breaking_signature_changes``: local Python AST diff on edited files
   that warns ONLY when a public function/class is removed/renamed or gains a new
   required parameter while untouched external callers still reference it.
3. ``scan_shortcut_debt`` / ``format_shortcut_debt_report``: harvests
   ``shortcut: <limit>, <when to upgrade>`` comments into an actionable debt ledger.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

_SRC_EXTS = frozenset(
    {
        ".py", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx",
        ".go", ".rs", ".rb", ".java", ".kt", ".php", ".swift", ".cs",
    }
)
_SKIP_DIR_RE = re.compile(
    r"(?:^|/)(?:node_modules|\.git|dist|build|out|vendor|venv|\.venv|__pycache__|"
    r"coverage|\.next|target|migrations|versions|fixtures|tests?|__tests__|spec)(?:/|$)",
    re.IGNORECASE,
)
_SKIP_FILE_RE = re.compile(
    r"(?:^|/)(?:test_[^/]*|[^/]*(?:_test|\.test|\.spec|\.gen|\.min|\.d)\.[a-z]+)$",
    re.IGNORECASE,
)
_SHARED_DIR_RE = re.compile(
    r"(?:util|helper|lib|common|shared|service|component|hook|core|model|schema|api)",
    re.IGNORECASE,
)
_EXPORT_NAME_RE = re.compile(r"^(?:type\s+)?(?:[\w$]+\s+as\s+)?([A-Za-z_$][\w$]*)$")

_LANG_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    ".py": (
        re.compile(r"^(?:async\s+)?def\s+([A-Za-z]\w*)", re.MULTILINE),
        re.compile(r"^class\s+([A-Za-z]\w*)", re.MULTILINE),
    ),
    ".js": (
        re.compile(
            r"^export\s+(?:default\s+)?(?:async\s+)?(?:function\*?|class|const|let|var|interface|type|enum)\s+([A-Za-z_$][\w$]*)",
            re.MULTILINE,
        ),
        re.compile(r"^export\s*\{([^}]*)\}", re.MULTILINE),
    ),
    ".go": (
        re.compile(r"^func\s+(?:\([^)]*\)\s*)?([A-Z]\w*)", re.MULTILINE),
        re.compile(r"^type\s+([A-Z]\w*)", re.MULTILINE),
    ),
    ".rs": (re.compile(r"^pub\s+(?:async\s+)?(?:fn|struct|enum|trait|type)\s+(\w+)", re.MULTILINE),),
    ".rb": (re.compile(r"^\s*(?:def|class|module)\s+([A-Za-z][\w.]*)", re.MULTILINE),),
    ".jvm": (
        re.compile(r"^\s*(?:public\s+)?(?:static\s+)?(?:final\s+)?(?:class|interface|enum|record)\s+(\w+)", re.MULTILINE),
    ),
}


def _lang_bucket(ext: str) -> str:
    e = ext.lower()
    if e in {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"}:
        return ".js"
    if e in {".java", ".kt", ".swift", ".cs", ".php"}:
        return ".jvm"
    return e


def _list_repo_files(root: Path, *, max_files: int = 2000, timeout_s: float = 0.8) -> list[str]:
    try:
        proc = subprocess.run(
            ["git", "ls-files"],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(0.08, timeout_s),
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return [ln.strip().replace("\\", "/") for ln in proc.stdout.splitlines() if ln.strip()][: max_files * 3]
    except Exception:
        pass

    out: list[str] = []
    deadline = time.perf_counter() + max(0.08, timeout_s)
    root_str = str(root)
    for dirpath, dirnames, filenames in os.walk(root_str):
        if time.perf_counter() >= deadline or len(out) >= max_files * 3:
            break
        rel_dir = os.path.relpath(dirpath, root_str).replace("\\", "/")
        if rel_dir == ".":
            rel_dir = ""
        # Prune ignored & dot directories in-place
        dirnames[:] = [
            d for d in sorted(dirnames)
            if not d.startswith(".") and not _SKIP_DIR_RE.search(f"{rel_dir}/{d}/" if rel_dir else f"{d}/")
        ]
        for fn in sorted(filenames):
            if fn.startswith("."):
                continue
            rel = f"{rel_dir}/{fn}" if rel_dir else fn
            out.append(rel)
            if len(out) >= max_files * 3:
                break
    return out


def _extract_public_names(ext: str, text: str) -> list[str]:
    bucket = _lang_bucket(ext)
    patterns = _LANG_PATTERNS.get(bucket)
    if not patterns:
        return []
    names: list[str] = []
    seen: set[str] = set()
    for rx in patterns:
        for m in rx.finditer(text):
            raw_group = m.group(1) or ""
            for token in raw_group.split(","):
                mm = _EXPORT_NAME_RE.match(token.strip())
                if not mm:
                    continue
                name = mm.group(1)
                if name.startswith("_") or name in seen:
                    continue
                seen.add(name)
                names.append(name)
    return names


def build_reuse_symbol_map(
    root: str | Path = ".",
    *,
    max_chars: int = 1200,
    timeout_ms: int = 200,
) -> str:
    """Build a compact 1-line-per-folder map of existing public symbols for reuse-first orientation."""
    if max_chars < 180:
        return ""
    root_path = Path(root).resolve()
    if not root_path.is_dir():
        return ""
    deadline = time.perf_counter() + max(0.05, timeout_ms / 1000.0)
    raw_files = _list_repo_files(root_path, timeout_s=max(0.06, (deadline - time.perf_counter()) * 0.6))
    src_files = [
        f for f in raw_files
        if Path(f).suffix.lower() in _SRC_EXTS
        and not _SKIP_DIR_RE.search(f)
        and not _SKIP_FILE_RE.search(f)
    ]
    if not src_files:
        return ""
    # Prioritize shared/helper/core modules first when budget is tight
    src_files.sort(key=lambda f: (0 if _SHARED_DIR_RE.search(f) else 1, f))

    by_dir: dict[str, list[list[str]]] = {}
    for rel in src_files[:600]:
        if time.perf_counter() >= deadline:
            break
        full = root_path / rel
        try:
            if not full.is_file():
                continue
            with full.open("r", encoding="utf-8", errors="ignore") as fh:
                chunk = fh.read(32_768)
        except OSError:
            continue
        names = _extract_public_names(full.suffix, chunk)
        if not names:
            continue
        parent = str(Path(rel).parent).replace("\\", "/")
        if parent in {"", "."}:
            parent = "."
        by_dir.setdefault(parent, []).append(names)

    if not by_dir:
        return ""

    header = "Reuse map (existing symbols by folder; reuse before writing new):"
    lines: list[str] = [header]
    used = len(header) + 1
    skipped = 0

    for folder, per_file_lists in by_dir.items():
        per_file_cap = 1 if len(per_file_lists) > 8 else 3
        uniq: list[str] = []
        seen: set[str] = set()
        for nl in per_file_lists:
            for n in nl[:per_file_cap]:
                if n not in seen:
                    seen.add(n)
                    uniq.append(n)
        if not uniq:
            continue
        shown = uniq[:24]
        suffix = ", ..." if len(uniq) > 24 else ""
        row = f"{folder}/: {', '.join(shown)}{suffix}"
        if used + len(row) + 1 > max_chars - 36:
            skipped += 1
            continue
        lines.append(row)
        used += len(row) + 1

    if len(lines) <= 1:
        return ""
    if skipped > 0:
        lines.append(f"(+{skipped} more folder(s))")
    return "\n".join(lines)


def _extract_python_public_sigs(source: str) -> dict[str, dict[str, Any]]:
    """Extract top-level public function & class signatures from Python source via AST."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    sigs: dict[str, dict[str, Any]] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("_"):
                continue
            args = node.args
            pos_all = [a.arg for a in args.posonlyargs] + [a.arg for a in args.args]
            n_req_pos = max(0, len(pos_all) - len(args.defaults))
            req_pos = set(pos_all[:n_req_pos])
            req_kw = {
                a.arg
                for a, d in zip(args.kwonlyargs, args.kw_defaults)
                if d is None
            }
            all_names = set(pos_all) | {a.arg for a in args.kwonlyargs}
            sigs[node.name] = {
                "kind": "def",
                "req_pos": req_pos,
                "req_kw": req_kw,
                "all_names": all_names,
                "has_vararg": args.vararg is not None,
                "has_kwarg": args.kwarg is not None,
            }
        elif isinstance(node, ast.ClassDef):
            if node.name.startswith("_"):
                continue
            sigs[node.name] = {"kind": "class"}
    return sigs


def _find_external_callers(
    root: Path,
    symbol: str,
    *,
    exclude_paths: set[Path],
    max_hits: int = 5,
    timeout_s: float = 0.25,
) -> list[str]:
    """Find untouched external files referencing ``symbol``."""
    hits: list[str] = []
    seen_files: set[str] = set()
    root_res = root.resolve()
    excl_norm = {p.resolve() for p in exclude_paths}

    try:
        proc = subprocess.run(
            ["git", "grep", "-n", "-w", "--", symbol, "*.py"],
            cwd=str(root_res),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(0.08, timeout_s),
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            for ln in proc.stdout.splitlines():
                parts = ln.split(":", 2)
                if len(parts) < 2:
                    continue
                rel, lineno = parts[0].replace("\\", "/"), parts[1]
                cand_path = (root_res / rel).resolve()
                if cand_path in excl_norm:
                    continue
                if rel in seen_files:
                    continue
                seen_files.add(rel)
                hits.append(f"{rel}:{lineno}")
                if len(hits) >= max_hits:
                    return hits
            return hits
    except Exception:
        pass

    # Non-git fallback: fast bounded scan of .py files
    word_re = re.compile(rf"\b{re.escape(symbol)}\b")
    deadline = time.perf_counter() + max(0.08, timeout_s)
    for rel in _list_repo_files(root_res, max_files=400, timeout_s=0.12):
        if time.perf_counter() >= deadline:
            break
        if not rel.endswith(".py"):
            continue
        cand_path = (root_res / rel).resolve()
        if cand_path in excl_norm or not cand_path.is_file():
            continue
        try:
            text = cand_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if symbol not in text:
            continue
        for idx, line in enumerate(text.splitlines(), 1):
            if word_re.search(line):
                hits.append(f"{rel}:{idx}")
                break
        if len(hits) >= max_hits:
            break
    return hits


def detect_breaking_signature_changes(
    staged: dict[Path, str],
    originals: dict[Path, bytes],
    created_files: set[Path],
    *,
    root: Path | None = None,
    display_names: dict[Path, str] | None = None,
) -> list[str]:
    """Detect removed/renamed public Python symbols or breaking parameter changes with untouched callers."""
    base_root = (root or Path.cwd()).resolve()
    edited_set = {p.resolve() for p in staged}
    warnings: list[str] = []

    for path, new_text in staged.items():
        if path in created_files or path.suffix.lower() != ".py":
            continue
        old_bytes = originals.get(path)
        if not old_bytes:
            continue
        old_text = old_bytes.decode("utf-8", errors="replace")
        old_sigs = _extract_python_public_sigs(old_text)
        if not old_sigs:
            continue
        new_sigs = _extract_python_public_sigs(new_text)
        disp = (display_names or {}).get(path, path.name)

        breaking: list[tuple[str, str]] = []
        for name, osig in old_sigs.items():
            nsig = new_sigs.get(name)
            if nsig is None:
                breaking.append((name, "removed/renamed"))
                continue
            if osig.get("kind") == "def" and nsig.get("kind") == "def":
                added_req = (nsig["req_pos"] - osig["req_pos"]) | (nsig["req_kw"] - osig["req_kw"])
                dropped_params = (osig["all_names"] - nsig["all_names"]) if not nsig["has_kwarg"] else set()
                reasons: list[str] = []
                if added_req:
                    reasons.append(f"new required param(s): {', '.join(sorted(added_req))}")
                if dropped_params:
                    reasons.append(f"removed param(s): {', '.join(sorted(dropped_params))}")
                if reasons:
                    breaking.append((name, "; ".join(reasons)))

        for sym, reason in breaking[:6]:
            callers = _find_external_callers(base_root, sym, exclude_paths=edited_set, max_hits=5)
            if callers:
                warnings.append(
                    f"[caller-risk] `{sym}` ({reason}) in {disp} — untouched caller(s): {', '.join(callers)}"
                )
    return warnings


_SHORTCUT_COMMENT_RE = re.compile(
    r"(?:^|\s)(?:#|//|/\*)\s*(?:(?P<marker>[A-Za-z_][A-Za-z0-9_-]*)):[ \t]*(?P<body>.+?)(?:\*/)?\s*$"
)


def scan_shortcut_debt(
    root: str | Path = ".",
    *,
    marker: str = "shortcut",
    max_entries: int = 200,
) -> dict[str, Any]:
    """Harvest ``shortcut: <limit>, <when to upgrade>`` comments across tracked repo files."""
    root_path = Path(root).resolve()
    eff_marker = (marker or "shortcut").strip().lower()
    accepted = {eff_marker, "ponytail"} if eff_marker == "shortcut" else {eff_marker}

    entries: list[dict[str, Any]] = []
    no_trigger = 0
    files = _list_repo_files(root_path, max_files=3000, timeout_s=2.0)

    for rel in files:
        if len(entries) >= max_entries:
            break
        if _SKIP_DIR_RE.search(rel):
            continue
        p = root_path / rel
        if p.suffix.lower() not in _SRC_EXTS and p.suffix.lower() not in {".c", ".h", ".cpp", ".hpp", ".sh", ".ps1"}:
            continue
        try:
            if not p.is_file() or p.stat().st_size > 512_000:
                continue
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        low_text = text.lower()
        if not any(f"{m}:" in low_text for m in accepted):
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            m = _SHORTCUT_COMMENT_RE.search(line)
            if not m:
                continue
            found_marker = (m.group("marker") or "").strip().lower()
            if found_marker not in accepted:
                continue
            body = (m.group("body") or "").strip()
            if not body:
                continue
            # Expected form: "<limit>, <when to upgrade>" (or "; " / " — " / " when ")
            has_trigger = ("," in body) or bool(re.search(r"(?i)\b(?:when|if|upgrade|before|once)\b", body))
            if not has_trigger:
                no_trigger += 1
            entries.append(
                {
                    "path": rel,
                    "line": lineno,
                    "marker": found_marker,
                    "text": body,
                    "has_trigger": has_trigger,
                }
            )
            if len(entries) >= max_entries:
                break

    return {
        "root": str(root_path),
        "marker": eff_marker,
        "count": len(entries),
        "no_trigger_count": no_trigger,
        "entries": entries,
    }


def format_shortcut_debt_report(report: dict[str, Any]) -> str:
    """Format a ``scan_shortcut_debt`` result into a compact human/LLM-readable ledger."""
    entries = report.get("entries") or []
    if not entries:
        return "No shortcut debt. Clean ledger."
    lines = ["[FrostByte Shortcut Debt Ledger]"]
    for e in entries:
        flag = "" if e.get("has_trigger") else " [NO TRIGGER]"
        lines.append(f"- {e['path']}:{e['line']} ({e['marker']}): {e['text']}{flag}")
    lines.append(f"{report['count']} markers, {report['no_trigger_count']} with no trigger.")
    return "\n".join(lines)
