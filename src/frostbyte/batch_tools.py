"""BatchTools: concurrent run_checks, batch_search, and sub-250ms session_snapshot."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from .output_budget import (
    INLINE_BYTE_CAP,
    SNAPSHOT_BYTE_CAP,
    slice_utf8_bytes,
    strip_ansi,
    truncate_head_tail_utf8,
    water_fill_budgets,
)

_UNWRAP_ALLOWLIST = frozenset({
    "git",
    "pytest",
    "python",
    "python3",
    "py",
    "node",
    "npm",
    "npx",
    "rg",
    "cargo",
    "go",
    "ruff",
    "mypy",
})

_SAFE_GIT_SUBCOMMANDS = frozenset({
    "status",
    "diff",
    "log",
    "show",
    "branch",
    "rev-parse",
    "ls-files",
    "blame",
    "shortlog",
    "describe",
    "tag",
    "remote",
})

_BLOCKED_GIT_FLAGS = frozenset({
    "--output", "--ext-diff", "--exec", "--upload-pack", "-c", "--git-dir", "--work-tree",
})
_BLOCKED_BRANCH_FLAGS = frozenset({
    "-d", "-D", "-m", "-M", "-c", "-C", "-f", "--delete", "--move", "--copy",
    "--force", "--edit-description", "--set-upstream-to", "--unset-upstream",
    "--track", "--create-reflog",
})
_READONLY_TAG_FLAGS = frozenset({
    "-l", "--list", "-v", "--verify", "--contains", "--no-contains", "--merged", "--no-merged",
})
_READONLY_REMOTE_ACTIONS = frozenset({"show", "get-url", "-v", "--verbose"})


def _validate_readonly_git_args(parts: list[str]) -> str | None:
    """Return an error reason if git args are not strictly read-only, else None."""
    if not parts:
        return "(blocked non-readonly git subcommand: '')"
    subcmd = parts[0].lower()
    if subcmd not in _SAFE_GIT_SUBCOMMANDS:
        return f"(blocked non-readonly git subcommand: {subcmd!r})"
    rest = parts[1:]
    for tok in rest:
        if tok == "--":
            break
        flag = tok.split("=", 1)[0]
        if flag in _BLOCKED_GIT_FLAGS:
            return f"(blocked unsafe git flag: {flag!r})"
        if subcmd == "branch" and (flag in _BLOCKED_BRANCH_FLAGS or tok.startswith("-u")):
            return f"(blocked mutating git branch flag: {flag!r})"
    if subcmd == "branch":
        branch_readonly_flags = {"-l", "--list", "--contains", "--no-contains", "--merged", "--no-merged"}
        has_list_filter = False
        positionals = 0
        skip_next = False
        for tok in rest:
            if tok == "--":
                break
            if skip_next:
                skip_next = False
                continue
            if tok.startswith("-"):
                flag = tok.split("=", 1)[0]
                if flag in branch_readonly_flags:
                    has_list_filter = True
                    if "=" not in tok and flag in {"--contains", "--no-contains", "--merged", "--no-merged"}:
                        skip_next = True
            else:
                positionals += 1
        if positionals > 0 and not has_list_filter:
            return "(blocked mutating git branch creation)"
    if subcmd == "tag":
        has_readonly_flag = False
        positionals = 0
        for tok in rest:
            if tok == "--":
                break
            if tok.startswith("-"):
                flag = tok.split("=", 1)[0]
                if flag in _READONLY_TAG_FLAGS:
                    has_readonly_flag = True
                elif flag in {"-d", "-f", "-a", "-s", "-u", "-m", "-F", "--delete", "--force", "--annotate", "--sign", "--local-user", "--message", "--file", "--cleanup", "--create-reflog"}:
                    return f"(blocked mutating git tag flag: {flag!r})"
            else:
                positionals += 1
        if positionals > 0 and not has_readonly_flag:
            return "(blocked mutating git tag creation)"
    if subcmd == "remote":
        for tok in rest:
            if tok == "--":
                break
            if tok not in _READONLY_REMOTE_ACTIONS and not tok.startswith("-"):
                return f"(blocked non-readonly git remote action: {tok!r})"
    return None

_SKIP_DIRS = frozenset({
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    "dist",
    "build",
    ".tox",
})

_PWSH_WRAP_RE = re.compile(
    r"^\s*(?:powershell(?:\.exe)?|pwsh(?:\.exe)?)\s+(?:-\w+\s+)*-(?:Command|c)\s+(.+?)\s*$",
    re.IGNORECASE,
)


def unwrap_windows_shell_wrapper(cmd: str) -> str:
    """Unwrap trivial `powershell -Command "<allowlisted_bin> ..."` to skip cold-start overhead."""
    m = _PWSH_WRAP_RE.match(cmd or "")
    if not m:
        return cmd
    inner = m.group(1).strip()
    if len(inner) >= 2 and inner[0] == inner[-1] and inner[0] in ('"', "'"):
        inner = inner[1:-1].strip()
    # Do not unwrap if pipelines, redirections, or shell chaining exist
    if any(tok in inner for tok in ("|", ">", "<", ";", "&&", "||", "`", "$(")):
        return cmd
    first = inner.split(None, 1)[0].lower()
    base = Path(first).stem.lower()
    if base in _UNWRAP_ALLOWLIST:
        return inner
    return cmd


def _run_one_check(
    idx: int,
    spec: str | dict[str, Any],
    *,
    default_cwd: str | None,
    default_timeout: int,
    compact: bool,
) -> dict[str, Any]:
    if isinstance(spec, str):
        raw_cmd = spec.strip()
        cwd = default_cwd
        timeout = default_timeout
    else:
        raw_cmd = str(spec.get("command") or spec.get("cmd") or "").strip()
        cwd = str(spec.get("cwd") or default_cwd or "") or None
        timeout = max(1, min(150, int(spec.get("timeout") or default_timeout)))

    if not raw_cmd:
        return {
            "index": idx,
            "command": raw_cmd,
            "returncode": 2,
            "elapsed_ms": 0,
            "text": "[FAIL(rc=2)] (empty command) (0ms)",
        }

    effective_cmd = unwrap_windows_shell_wrapper(raw_cmd) if os.name == "nt" else raw_cmd
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            effective_cmd,
            shell=True,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        rc = proc.returncode
        combined = strip_ansi((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
    except subprocess.TimeoutExpired:
        rc = 124
        combined = f"TIMEOUT after {timeout}s"
    except Exception as exc:
        rc = 1
        combined = f"ERROR: {exc}"
    elapsed_ms = int((time.perf_counter() - t0) * 1000)

    if compact and rc == 0:
        last_line = combined.splitlines()[-1].strip() if combined else "ok"
        summary = f"[PASS] {raw_cmd} ({elapsed_ms}ms) — {slice_utf8_bytes(last_line, 120)}"
        return {"index": idx, "command": raw_cmd, "returncode": rc, "elapsed_ms": elapsed_ms, "text": summary}

    body, _ = truncate_head_tail_utf8(combined, max_bytes=3500)
    status = "PASS" if rc == 0 else f"FAIL(rc={rc})"
    text = f"[{status}] {raw_cmd} ({elapsed_ms}ms)\n{body}" if body else f"[{status}] {raw_cmd} ({elapsed_ms}ms)"
    return {"index": idx, "command": raw_cmd, "returncode": rc, "elapsed_ms": elapsed_ms, "text": text}


def run_checks(
    commands: list[str | dict[str, Any]],
    *,
    cwd: str | None = None,
    concurrency: int = 4,
    timeout_sec: int = 60,
    compact: bool = True,
    max_bytes: int = INLINE_BYTE_CAP,
) -> dict[str, Any]:
    """Run up to 12 independent checks concurrently with Head-Tail folding and <=8.8 KB cap."""
    cmds = list(commands[:12])
    if not cmds:
        return {"passed": 0, "failed": 0, "results": [], "text": "No commands provided."}
    workers = max(1, min(8, concurrency, len(cmds)))
    results: list[dict[str, Any]] = [{}] * len(cmds)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {
            pool.submit(
                _run_one_check,
                i,
                spec,
                default_cwd=cwd,
                default_timeout=max(1, min(150, timeout_sec)),
                compact=compact,
            ): i
            for i, spec in enumerate(cmds)
        }
        for fut in as_completed(futs):
            res = fut.result()
            results[res["index"]] = res

    passed = sum(1 for r in results if r.get("returncode") == 0)
    failed = len(results) - passed
    header = f"[run_checks: {passed}/{len(results)} passed, {failed} failed]"
    joined = header + "\n" + "\n\n".join(r["text"] for r in results)
    capped, truncated = truncate_head_tail_utf8(joined, max_bytes=max_bytes)
    return {
        "passed": passed,
        "failed": failed,
        "truncated": truncated,
        "results": results,
        "text": capped,
    }


def _iter_repo_files(root: Path, limit: int = 4000, *, base_root: Path | None = None) -> list[Path]:
    if root.is_file():
        return [root]
    from .composite_tools import _IgnoreMatcher, _find_ignore_root

    ignore_root = _find_ignore_root(root, base_root=base_root)
    matcher = _IgnoreMatcher(ignore_root)
    matcher.load_ancestors(root)
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        cur_dir = Path(dirpath)
        matcher.load_dir(cur_dir)
        dirnames[:] = [
            d
            for d in sorted(dirnames)
            if d not in _SKIP_DIRS and not matcher.is_ignored(cur_dir / d, is_dir=True)
        ]
        for fn in sorted(filenames):
            fpath = cur_dir / fn
            if matcher.is_ignored(fpath, is_dir=False):
                continue
            out.append(fpath)
            if len(out) >= limit:
                return out
    return out


def _split_git_args(pattern: str) -> list[str]:
    """Tokenize git subcommand arguments while preserving Windows backslashes."""
    tokens: list[str] = []
    buf: list[str] = []
    in_quote: str | None = None
    has_token = False
    for ch in pattern:
        if in_quote is not None:
            if ch == in_quote:
                in_quote = None
            else:
                buf.append(ch)
        elif ch in ('"', "'"):
            in_quote = ch
            has_token = True
        elif ch.isspace():
            if has_token:
                tokens.append("".join(buf))
                buf.clear()
                has_token = False
        else:
            buf.append(ch)
            has_token = True
    if in_quote is not None:
        raise ValueError("No closing quotation")
    if has_token:
        tokens.append("".join(buf))
    return tokens


def _run_one_search(idx: int, q: dict[str, Any], default_root: Path) -> tuple[int, str, str]:
    qtype = str(q.get("type") or "text").lower()
    pattern = str(q.get("pattern") or "").strip()
    target_path = Path(q["path"]) if q.get("path") else default_root
    if not target_path.is_absolute():
        target_path = (default_root / target_path).resolve()
    limit = max(1, min(50, int(q.get("limit") or 20)))
    header = f"## [{idx + 1}] {qtype}: {pattern}"

    if not pattern:
        return idx, header, "(empty pattern)"
    if not target_path.exists():
        return idx, header, f"(path not found: {q.get('path')})"

    if qtype == "git":
        try:
            parts = _split_git_args(pattern)
        except ValueError as exc:
            return idx, header, f"(invalid git query: {exc})"
        git_err = _validate_readonly_git_args(parts)
        if git_err:
            return idx, header, git_err
        git_cwd = target_path.parent if target_path.is_file() else target_path
        try:
            proc = subprocess.run(
                ["git", *parts],
                cwd=str(git_cwd),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            out = strip_ansi((proc.stdout or "") + (proc.stderr or "")).strip()
            return idx, header, "\n".join(out.splitlines()[:limit]) or "(clean/empty)"
        except Exception as exc:
            return idx, header, f"(git error: {exc})"

    if qtype == "glob":
        from .composite_tools import _IgnoreMatcher, _find_ignore_root

        ignore_root = _find_ignore_root(target_path, base_root=default_root)
        matcher = _IgnoreMatcher(ignore_root)
        matcher.load_ancestors(target_path.parent if target_path.is_file() else target_path)
        matches = []
        try:
            for p in target_path.rglob(pattern):
                if any(part in _SKIP_DIRS for part in p.parts):
                    continue
                if matcher.is_path_ignored(p, is_dir=p.is_dir(), stop_at=target_path):
                    continue
                matches.append(p.relative_to(target_path).as_posix())
                if len(matches) >= limit:
                    break
        except (OSError, ValueError) as exc:
            return idx, header, f"(glob error: {exc})"
        return idx, header, "\n".join(matches) or "(no matches)"

    if qtype == "fuzzy":
        needle = pattern.lower().replace(" ", "")
        scored: list[tuple[int, str]] = []
        for p in _iter_repo_files(target_path, base_root=default_root):
            rel = p.name if p == target_path else p.relative_to(target_path).as_posix()
            low = rel.lower()
            pos = 0
            for ch in needle:
                found = low.find(ch, pos)
                if found < 0:
                    pos = -1
                    break
                pos = found + 1
            if pos >= 0:
                scored.append((len(rel), rel))
        scored.sort()
        return idx, header, "\n".join(r for _, r in scored[:limit]) or "(no matches)"

    # text / regex search: prefer rg if available
    rg_bin = shutil.which("rg")
    if rg_bin:
        from .composite_tools import _collect_cbmignore_files, _find_ignore_root

        ignore_root = _find_ignore_root(target_path, base_root=default_root)
        cbm_files = _collect_cbmignore_files(target_path, ignore_root)
        args = [rg_bin, "--no-heading", "--line-number", "-H", "--no-require-git", "--max-count", "3"]
        for cbm_file in cbm_files:
            args.extend(["--ignore-file", str(cbm_file)])
        if qtype == "text":
            args.append("-F")
        args.extend(["--", pattern, str(target_path)])
        try:
            proc = subprocess.run(
                args,
                cwd=str(ignore_root),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            if proc.returncode == 2 and not (proc.stdout or "").strip() and proc.stderr:
                err_lines = [ln.strip() for ln in proc.stderr.splitlines() if ln.strip()]
                err_line = next((ln for ln in err_lines if ln.startswith("error:")), err_lines[0])[:180]
                err_kind = "invalid regex" if qtype == "regex" else "search error"
                return idx, header, f"({err_kind}: {err_line})"
            lines = (proc.stdout or "").splitlines()[:limit]
            rel_lines = []
            base_prefix = target_path.parent if target_path.is_file() else target_path
            prefix = str(base_prefix) + os.sep
            for ln in lines:
                rel_lines.append(ln[len(prefix):] if ln.startswith(prefix) else ln)
            return idx, header, "\n".join(rel_lines) or "(no matches)"
        except Exception:
            pass

    # Pure-Python fallback
    try:
        rx = re.compile(re.escape(pattern) if qtype == "text" else pattern)
    except re.error as exc:
        return idx, header, f"(invalid regex: {exc})"
    hits: list[str] = []
    _bin_exts = {
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz",
        ".tar", ".exe", ".dll", ".so", ".dylib", ".bin", ".db", ".sqlite",
        ".pyc", ".pyo", ".whl", ".woff", ".woff2", ".ttf",
    }
    for p in _iter_repo_files(target_path):
        if p.suffix.lower() in _bin_exts:
            continue
        try:
            raw = p.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:1024]:
            continue
        text = raw.decode("utf-8", errors="ignore")
        rel = p.name if p == target_path else p.relative_to(target_path).as_posix()
        for lno, ln in enumerate(text.splitlines(), 1):
            if rx.search(ln):
                hits.append(f"{rel}:{lno}:{ln.strip()[:120]}")
                if len(hits) >= limit:
                    return idx, header, "\n".join(hits)
    return idx, header, "\n".join(hits) or "(no matches)"


def batch_search(
    queries: list[dict[str, Any]],
    *,
    root: str = ".",
    max_bytes: int = INLINE_BYTE_CAP,
) -> dict[str, Any]:
    """Execute up to 20 mixed queries concurrently with water-filled <=8.8 KB output."""
    items = list(queries[:20])
    if not items:
        return {"count": 0, "text": "No queries provided."}
    root_path = Path(root).resolve()
    raw_results: list[tuple[int, str, str]] = [(0, "", "")] * len(items)
    workers = max(1, min(6, len(items)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_run_one_search, i, q, root_path) for i, q in enumerate(items)]
        for fut in as_completed(futs):
            idx, header, body = fut.result()
            raw_results[idx] = (idx, header, body)

    bodies = [b for _, _, b in raw_results]
    sizes = [len(b.encode("utf-8")) for b in bodies]
    header_overhead = sum(len(h.encode("utf-8")) + 4 for _, h, _ in raw_results) + 40
    budgets = water_fill_budgets(sizes, max(256, max_bytes - header_overhead))

    sections: list[str] = []
    for (_, header, body), bcap in zip(raw_results, budgets):
        clipped, _ = truncate_head_tail_utf8(body, max_bytes=max(80, bcap))
        sections.append(f"{header}\n{clipped}")

    full_text, truncated = truncate_head_tail_utf8("\n\n".join(sections), max_bytes=max_bytes)
    return {"count": len(items), "truncated": truncated, "text": full_text}


def _detect_workspace_stack(
    root_path: Path,
    top_files: list[str],
    top_dirs: list[tuple[str, list[str]]],
    deadline: float,
) -> str:
    """Cheaply detect a 1-line workspace stack/entrypoint summary from root markers without subprocesses."""
    if not top_files and not top_dirs:
        return ""
    files_lower = {f.lower(): f for f in top_files}
    dir_names_lower = {d.lower(): d for d, _ in top_dirs}
    tags: list[str] = []

    # Load optional root .cbmignore directory exclusions so vendored/ignored folders don't pollute Stack
    skip_sub_dirs = {
        ".git",
        "node_modules",
        "bin",
        "obj",
        ".vs",
        "packages",
        "wwwroot",
        "vendor",
        "third_party",
        "external",
        "docs",
        "test",
        "tests",
        "scripts",
        "backup",
    }
    cbmignore = root_path / ".cbmignore"
    if cbmignore.is_file() and time.perf_counter() < deadline:
        try:
            for raw_ln in cbmignore.read_text(encoding="utf-8", errors="ignore")[:4096].splitlines():
                ln = raw_ln.strip()
                if not ln or ln.startswith("#"):
                    continue
                first_seg = ln.strip("/\\").split("/", 1)[0].split("\\", 1)[0].lower()
                if first_seg and "*" not in first_seg and "?" not in first_seg:
                    skip_sub_dirs.add(first_seg)
        except OSError:
            pass

    sub_scan_dirs = [d for d, _ in top_dirs[:12] if d.lower() not in skip_sub_dirs]

    def _find_manifest(candidates: tuple[str, ...]) -> tuple[Path | None, str]:
        """Find first matching manifest in root, else in 1st-level non-ignored subdirs."""
        for name in candidates:
            low = name.lower()
            if low in files_lower:
                actual = files_lower[low]
                return root_path / actual, actual
        if time.perf_counter() >= deadline:
            return None, ""
        for dname in sub_scan_dirs:
            if time.perf_counter() >= deadline:
                break
            dpath = root_path / dname
            for name in candidates:
                p = dpath / name
                try:
                    if p.is_file():
                        return p, f"{dname}/{name}"
                except OSError:
                    pass
        return None, ""

    # 1. .NET solutions / projects
    sln_files = [f for f in top_files if f.lower().endswith((".sln", ".slnx"))]
    csproj_files = [f for f in top_files if f.lower().endswith(".csproj")]
    if sln_files or csproj_files:
        probe_candidates: list[Path] = [root_path / "Directory.Build.props"]
        seen_probe: set[Path] = {root_path / "Directory.Build.props"}
        for f in csproj_files[:8]:
            p = root_path / f
            if p not in seen_probe:
                seen_probe.add(p)
                probe_candidates.append(p)
        skip_dotnet_dirs = {".git", "node_modules", "bin", "obj", ".vs", "packages", "wwwroot"}
        if time.perf_counter() < deadline:
            for dname, _ in top_dirs[:12]:
                if dname.lower() in skip_dotnet_dirs or time.perf_counter() >= deadline:
                    continue
                dpath = root_path / dname
                try:
                    for sub_cs in dpath.glob("*.csproj"):
                        if sub_cs not in seen_probe:
                            seen_probe.add(sub_cs)
                            probe_candidates.append(sub_cs)
                        if len(probe_candidates) >= 16:
                            break
                    if len(probe_candidates) < 16:
                        for child in dpath.iterdir():
                            if (
                                not child.is_dir()
                                or child.name.lower() in skip_dotnet_dirs
                                or time.perf_counter() >= deadline
                            ):
                                continue
                            for nested_cs in child.glob("*.csproj"):
                                if nested_cs not in seen_probe:
                                    seen_probe.add(nested_cs)
                                    probe_candidates.append(nested_cs)
                                if len(probe_candidates) >= 16:
                                    break
                            if len(probe_candidates) >= 16:
                                break
                except OSError:
                    pass
                if len(probe_candidates) >= 16:
                    break
        tfm_versions: set[int] = set()
        for p in probe_candidates:
            if time.perf_counter() >= deadline:
                break
            try:
                if p.is_file():
                    chunk = p.read_text(encoding="utf-8", errors="ignore")[:8192]
                    for tag_body in re.findall(
                        r"<TargetFrameworks?>([^<]+)</TargetFrameworks?>",
                        chunk,
                        re.IGNORECASE,
                    ):
                        for ver_str in re.findall(r"\bnet(\d+)(?:\.\d+)?\b", tag_body, re.IGNORECASE):
                            try:
                                tfm_versions.add(int(ver_str))
                            except ValueError:
                                pass
            except OSError:
                pass
        entry = sln_files[0] if sln_files else csproj_files[0]
        if tfm_versions:
            ordered = sorted(tfm_versions, reverse=True)[:3]
            tfm_label = " / ".join(f".NET {v}" for v in ordered)
            tags.append(f"{tfm_label} ({entry})")
        else:
            tags.append(f".NET ({entry})")

    # 2. Embedded / Earthworm / Ringserver / C & C++
    has_earthworm = (
        any("earthworm" in k for k in dir_names_lower)
        or "makefile.nt" in files_lower
        or "makefile.unix" in files_lower
        or any(k.startswith("ew_") for k in files_lower)
    )
    if has_earthworm:
        tags.append("Earthworm C")
    if any("ringserver" in k for k in dir_names_lower) or any("ringserver" in k for k in files_lower):
        tags.append("Ringserver")
    pio_path, pio_rel = _find_manifest(("platformio.ini",))
    cmake_path, cmake_rel = _find_manifest(("CMakeLists.txt", "cmakelists.txt"))
    if pio_path is not None:
        tags.append(f"PlatformIO ({pio_rel})" if "/" in pio_rel else "PlatformIO")
    elif cmake_path is not None:
        cmake_dir = cmake_path.parent
        has_sdkcfg = (cmake_dir / "sdkconfig").is_file() or (cmake_dir / "sdkconfig.defaults").is_file()
        if has_sdkcfg:
            tags.append(f"ESP-IDF C/C++ ({cmake_rel})")
        else:
            tags.append(f"C/C++ ({cmake_rel})")
    elif "makefile" in files_lower and not has_earthworm:
        tags.append(f"Make ({files_lower['makefile']})")

    # 3. Python
    py_path, py_rel = _find_manifest(("pyproject.toml", "setup.py", "requirements.txt"))
    if py_path is not None:
        py_ver = ""
        if py_path.name.lower() == "pyproject.toml" and time.perf_counter() < deadline:
            try:
                py_chunk = py_path.read_text(encoding="utf-8", errors="ignore")[:8192]
                m_py = re.search(r'requires-python\s*=\s*["\']([^"\']+)["\']', py_chunk)
                if m_py:
                    py_ver = f" {m_py.group(1).strip()}"
            except OSError:
                pass
        tags.append(f"Python{py_ver} ({py_rel})")

    # 4. Node / TypeScript / bundlers
    has_esbuild_file = any(k.startswith("esbuild.") for k in files_lower)
    has_vite_file = any(k.startswith("vite.config.") for k in files_lower)
    pkg_path, pkg_rel = _find_manifest(("package.json",))
    if pkg_path is not None:
        pkg_dir = pkg_path.parent
        bundlers: list[str] = []
        if has_esbuild_file or any(pkg_dir.glob("esbuild.*")):
            bundlers.append("esbuild")
        if has_vite_file or any(pkg_dir.glob("vite.config.*")):
            bundlers.append("Vite")
        if time.perf_counter() < deadline:
            try:
                pkg_raw = pkg_path.read_text(encoding="utf-8", errors="ignore")[:16384]
                if "esbuild" in pkg_raw and "esbuild" not in bundlers:
                    bundlers.append("esbuild")
                if '"vite"' in pkg_raw and "Vite" not in bundlers:
                    bundlers.append("Vite")
                if '"next"' in pkg_raw:
                    bundlers.append("Next.js")
            except OSError:
                pass
        lang = "Node/TS" if (pkg_dir / "tsconfig.json").is_file() else "Node"
        extra = f" + {', '.join(bundlers)}" if bundlers else ""
        tags.append(f"{lang} ({pkg_rel}{extra})")
    elif has_esbuild_file:
        tags.append("esbuild")

    # 5. Rust / Go / Java / Dart
    cargo_path, cargo_rel = _find_manifest(("Cargo.toml",))
    if cargo_path is not None:
        rust_ed = ""
        if time.perf_counter() < deadline:
            try:
                cargo_chunk = cargo_path.read_text(encoding="utf-8", errors="ignore")[:4096]
                m_ed = re.search(r'^\s*edition\s*=\s*["\'](\d{4})["\']', cargo_chunk, re.MULTILINE)
                if m_ed:
                    rust_ed = f" {m_ed.group(1)}"
            except OSError:
                pass
        tags.append(f"Rust{rust_ed} ({cargo_rel})")

    gomod_path, gomod_rel = _find_manifest(("go.mod",))
    if gomod_path is not None:
        go_ver = ""
        if time.perf_counter() < deadline:
            try:
                go_chunk = gomod_path.read_text(encoding="utf-8", errors="ignore")[:2048]
                m_go = re.search(r"^\s*go\s+(\d+\.\d+(?:\.\d+)?)", go_chunk, re.MULTILINE)
                if m_go:
                    go_ver = f" {m_go.group(1)}"
            except OSError:
                pass
        tags.append(f"Go{go_ver} ({gomod_rel})")

    java_path, java_rel = _find_manifest(("pom.xml", "build.gradle.kts", "build.gradle"))
    if java_path is not None:
        jlabel = "Kotlin/Gradle" if java_path.name.lower().endswith(".kts") else (
            "Java/Gradle" if "gradle" in java_path.name.lower() else "Java"
        )
        tags.append(f"{jlabel} ({java_rel})")

    pubspec_path, pubspec_rel = _find_manifest(("pubspec.yaml",))
    if pubspec_path is not None:
        dlabel = "Dart"
        if time.perf_counter() < deadline:
            try:
                if "flutter:" in pubspec_path.read_text(encoding="utf-8", errors="ignore")[:4096]:
                    dlabel = "Flutter/Dart"
            except OSError:
                pass
        tags.append(f"{dlabel} ({pubspec_rel})")

    return " | ".join(tags[:6])


def session_snapshot(
    root: str = ".",
    *,
    max_bytes: int = SNAPSHOT_BYTE_CAP,
    timeout_ms: int = 250,
) -> str:
    """Build a workspace snapshot (git, complete top-level tree, scripts) without silent mid-tree drops."""
    root_path = Path(root).resolve()
    deadline = time.perf_counter() + (timeout_ms / 1000.0)
    header_lines: list[str] = [f"[Workspace Snapshot: {root_path.name}]"]

    # 1. Git branch + short status
    if time.perf_counter() < deadline:
        try:
            proc = subprocess.run(
                ["git", "status", "-sb"],
                cwd=str(root_path),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(0.05, deadline - time.perf_counter()),
            )
            if proc.returncode == 0 and proc.stdout.strip():
                st_lines = proc.stdout.strip().splitlines()
                branch = st_lines[0]
                dirty = len(st_lines) - 1
                header_lines.append(f"Git: {branch} (dirty={dirty})")
        except Exception:
            pass

    # 2. Complete top-level directories + adaptive 2-level detail
    top_dirs: list[tuple[str, list[str]]] = []
    top_files: list[str] = []
    scan_complete = True
    if time.perf_counter() < deadline:
        try:
            for entry in sorted(root_path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
                if entry.name in _SKIP_DIRS or entry.name.startswith("."):
                    continue
                if time.perf_counter() >= deadline:
                    scan_complete = False
                    break
                if entry.is_dir():
                    subs: list[str] = []
                    try:
                        subs = [
                            s.name
                            for s in sorted(entry.iterdir(), key=lambda p: p.name.lower())
                            if s.is_dir() and s.name not in _SKIP_DIRS and not s.name.startswith(".")
                        ]
                    except OSError:
                        subs = []
                    top_dirs.append((entry.name, subs))
                else:
                    top_files.append(entry.name)
        except OSError:
            pass

    # 3. Cheap 1-line detected stack / entrypoint summary + package / Python scripts
    stack_summary = _detect_workspace_stack(root_path, top_files, top_dirs, deadline)
    if stack_summary:
        header_lines.append(f"Stack: {stack_summary}")

    footer_lines: list[str] = []
    pkg = root_path / "package.json"
    if pkg.is_file() and time.perf_counter() < deadline:
        try:
            data = json.loads(pkg.read_text(encoding="utf-8", errors="ignore"))
            scripts = list((data.get("scripts") or {}).keys())[:10]
            if scripts:
                footer_lines.append("npm scripts: " + ", ".join(scripts))
        except Exception:
            pass

    pyproj = root_path / "pyproject.toml"
    if pyproj.is_file() and time.perf_counter() < deadline:
        try:
            txt = pyproj.read_text(encoding="utf-8", errors="ignore")
            eps = re.findall(r'^([A-Za-z0-9_-]+)\s*=\s*"[^"]+"', txt, flags=re.MULTILINE)[:8]
            if eps:
                footer_lines.append("pyproject entries: " + ", ".join(eps))
        except Exception:
            pass

    def _render_tree(sub_cap: int, file_cap: int, dir_cap: int | None = None) -> str:
        if not top_dirs and not top_files:
            return ""
        shown_dirs = top_dirs if dir_cap is None else top_dirs[:dir_cap]
        items: list[str] = []
        for dname, subs in shown_dirs:
            if sub_cap > 0 and subs:
                shown_subs = subs[:sub_cap]
                extra_subs = len(subs) - len(shown_subs)
                suffix = f", +{extra_subs} subdirs" if extra_subs > 0 else ""
                items.append(f"{dname}/ ({', '.join(shown_subs)}{suffix})")
            elif sub_cap == 0 and subs and dir_cap is None:
                items.append(f"{dname}/ ({len(subs)} subdirs)")
            else:
                items.append(f"{dname}/")
        hidden_dirs = len(top_dirs) - len(shown_dirs)
        if hidden_dirs > 0:
            items.append(f"(+{hidden_dirs} more top-level dirs — run Get-ChildItem -Directory -Name for full list)")
        shown_files = top_files[: max(0, file_cap)]
        items.extend(shown_files)
        hidden_files = len(top_files) - len(shown_files)
        if hidden_files > 0:
            items.append(f"(+{hidden_files} more root files)")
        if not scan_complete:
            items.append("(partial scan: 250ms timeout)")
        if hidden_dirs == 0 and scan_complete:
            label = f"Tree (all {len(top_dirs)} top-level dirs): "
        else:
            label = f"Tree (showing {len(shown_dirs)}/{len(top_dirs)} top-level dirs): "
        return label + " | ".join(items)

    def _assemble(tree_line: str, include_footer: bool = True) -> str:
        parts = list(header_lines)
        if tree_line:
            parts.append(tree_line)
        if include_footer:
            parts.extend(footer_lines)
        return "\n".join(parts)

    candidate = ""
    if not top_dirs and not top_files:
        candidate = _assemble("")
    else:
        for sub_cap, file_cap in ((6, 16), (4, 12), (2, 8), (1, 5), (0, 5), (0, 2), (0, 0)):
            cand = _assemble(_render_tree(sub_cap, file_cap))
            if len(cand.encode("utf-8")) <= max_bytes:
                candidate = cand
                break
        if not candidate:
            # Drop optional script footers before ever trimming top-level directory names
            cand_no_footer = _assemble(_render_tree(0, 0), include_footer=False)
            if len(cand_no_footer.encode("utf-8")) <= max_bytes:
                candidate = cand_no_footer
            else:
                for dcap in range(len(top_dirs) - 1, 0, -1):
                    cand_d = _assemble(_render_tree(0, 0, dir_cap=dcap), include_footer=False)
                    if len(cand_d.encode("utf-8")) <= max_bytes:
                        candidate = cand_d
                        break
                if not candidate:
                    candidate = cand_no_footer

    # Optional reuse-first symbol map (only fills spare room inside max_bytes)
    spare_bytes = max_bytes - len(candidate.encode("utf-8"))
    if spare_bytes >= 260 and time.perf_counter() < deadline:
        try:
            from .ponytail_tools import build_reuse_symbol_map

            rem_ms = max(40, int((deadline - time.perf_counter()) * 1000))
            reuse_map = build_reuse_symbol_map(
                root_path,
                max_chars=min(1200, spare_bytes - 4),
                timeout_ms=rem_ms,
            )
            if reuse_map:
                cand_with_map = f"{candidate}\n{reuse_map}"
                if len(cand_with_map.encode("utf-8")) <= max_bytes:
                    candidate = cand_with_map
        except Exception:
            pass

    snapshot, _ = truncate_head_tail_utf8(candidate, max_bytes=max_bytes)
    return snapshot
