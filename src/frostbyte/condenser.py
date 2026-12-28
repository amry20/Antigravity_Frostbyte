"""Level 1 deterministic output condenser for AntigravityFrostByte."""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from typing import Any

from .headroom_transforms import (
    build_relevance_query,
    densify_json_arrays,
    elide_dense_lines,
    extract_omitted_symbols,
    fold_repeated_blocks,
    format_omitted_symbols_note,
    relevance_split_text,
)
from .safe_mode import detect_safe_mode, safe_mode_signal_indices
from .sqz_filters import (
    MIN_NET_WIN_BYTES,
    compact_aligned_table,
    compact_json_bookkeeping,
    meets_net_win_gate,
)

# CSI, OSC, and 2-byte ESC sequences
_ANSI_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[@-Z\\-_]"
)

# PowerShell CLIXML stream pattern
_CLIXML_HEADER_RE = re.compile(r"^#<\s*CLIXML\b", re.IGNORECASE)
_CLIXML_INLINE_HEADER_RE = re.compile(r"#<\s*CLIXML\b", re.IGNORECASE)
_CLIXML_OBJS_OPEN_RE = re.compile(
    r'<Objs\b[^>]*\bVersion="[^"]+"[^>]*>',
    re.IGNORECASE,
)
_CLIXML_TAG_RE = re.compile(r"<[^>]+>")
_CLIXML_HEX_ESCAPE_RE = re.compile(r"_x[0-9a-fA-F]{4}_")


_SIGNAL_RE = re.compile(
    r"(?i)"
    r"(?:\b(?:error|err|fatal|panic|exception|traceback|failed|failure|assert(?:ion)?error|"
    r"syntaxerror|typeerror|valueerror|keyerror|importerror|modulenotfounderror|"
    r"exit\s+(?:code|status)\s*:?\s*-?\d+|exited\s+with(?:\s+code)?\s+-?\d+|"
    r"command\s+failed|segmentation\s+fault|core\s+dumped)\b"
    r"|^\s*(?:E\s+|!+\s|FAIL\b|ERROR\b|FATAL\b|WARN(?:ING)?\b|Caused by:|File \"[^\"]+\", line \d+)"
    r"|^(?:diff --git\s+\S+\s+\S+|---\s+(?:a/\S+|\S+\t)|\+\+\+\s+(?:b/\S+|\S+\t)|@@\s+-\d+(?:,\d+)?\s+\+\d+(?:,\d+)?\s+@@)"
    r"|(?:\(\d+(?:,\d+)?\)|:\d+(?::\d+)?)\s*:\s*(?:fatal\s+)?(?:error|warning)\b"
    r"|^\s*-->\s+\S+:\d+:\d+"
    r"|\b\d+\s+(?:passed|failed|skipped|errors?|warnings?|xfailed|xpassed)\b"
    r"|\bRan\s+\d+\s+tests?\s+in\b"
    r"|\bTests?\s*:\s*\d+)"
)

_HIGH_PRIORITY_ERR_RE = re.compile(
    r"(?i)"
    r"(?:\b(?:fatal|panic|exception|traceback|assert(?:ion)?error|"
    r"syntaxerror|typeerror|valueerror|keyerror|importerror|modulenotfounderror|"
    r"command\s+failed|segmentation\s+fault|core\s+dumped)\b"
    r"|^\s*(?:E\s+|!+\s|FAIL\b|FAILED\b|ERROR\b|FATAL\b|Caused by:|File \"[^\"]+\", line \d+|\[(?:dotnet|c/cpp) errors:)"
    r"|(?:\(\d+(?:,\d+){0,3}\)|:\d+(?::\d+)?)\s*:\s*(?:fatal\s+)?error(?:\s+[A-Z0-9_]+)?\s*:"
    r"|:\s*(?:fatal\s+)?error(?:\s+[A-Z0-9_]+)?\s*:"
    r"|^Build FAILED\."
    r"|^Found\s+[1-9]\d*\s+errors?"
    r"|\b[1-9]\d*\s+(?:Error\(s\)|problems?\b))"
)

_ERROR_KEY_RE = re.compile(
    r"(?i)^(?:err(?:or)?s?|exception|traceback|stack|fail(?:ed|ure|ures)?|warn(?:ing)?s?|status|exit_?code|code)$"
)

_DEPENDENCY_NOISE_PATH_RE = re.compile(
    r"(?:^|[\s'\"(\[/\\])(?:"
    r"node_modules"
    r"|wwwroot[/\\]assets[/\\]libs"
    r"|wwwroot[/\\]lib"
    r"|bower_components"
    r"|__pycache__"
    r"|\.git[/\\]objects"
    r"|obj[/\\](?:Debug|Release)"
    r")[/\\]",
    re.IGNORECASE,
)

_NOISE_SIGNAL_KEEP_RE = re.compile(
    r"(?i)\b(?:error|exception|traceback|fatal|failed|failure|panic|segfault)\b"
)

_DOTNET_DETECT_RE = re.compile(
    r"(?:MSBuild version|Determining projects to restore|Build (?:FAILED|succeeded)\.|"
    r"(?:Passed|Failed)!\s*-\s*Failed:\s*\d+|:\s*(?:error|warning)\s+(?:CS|MSB|NETSDK|NU)\d+)",
    re.IGNORECASE,
)
_DOTNET_ERR_RE = re.compile(
    r":\s*(?:fatal\s+)?error(?:\s+[A-Z0-9_]+)?\s*:|^\s*Failed\s+\S+",
    re.IGNORECASE,
)
_DOTNET_WARN_RE = re.compile(r":\s*warning\s+[A-Z]+\d+\s*:", re.IGNORECASE)
_DOTNET_WARN_PARSE_RE = re.compile(
    r"^(?P<loc>.*?):\s*warning\s+(?P<code>[A-Z]+\d+)\s*:\s*(?P<msg>.*?)"
    r"(?:\s*(?P<proj>\[[^\]]+\.(?:csproj|vbproj|fsproj|vcxproj|props|targets)\]))?\s*$",
    re.IGNORECASE,
)
_DOTNET_SUMMARY_RE = re.compile(
    r"(?:^Build (?:FAILED|succeeded)\.|^\s*\d+\s+(?:Warning|Error)\(s\)|^Time Elapsed|"
    r"^(?:Passed|Failed)!\s*-\s*Failed:|^\s*Total tests:|^\s*Passed:|^\s*Failed:)",
    re.IGNORECASE,
)

_PYTEST_DETECT_RE = re.compile(
    r"(?:={3,}\s*(?:FAILURES|ERRORS|short test summary info|test session starts)\s*={3,}|"
    r"^\s*FAILED\s+\S+::\S+)"
)
_PYTEST_FRAMEWORK_FRAME_RE = re.compile(
    r"(?:site-packages|dist-packages|_pytest[/\\]|pluggy[/\\]|importlib|unittest[/\\]case\.py)",
    re.IGNORECASE,
)

_CPP_BUILD_DETECT_RE = re.compile(
    r"(?:^\[\s*\d+%\]\s+(?:Building|Linking)|^ninja:\s|CMake Error|idf\.py|"
    r"[^\s:]+\.(?:c|cc|cpp|cxx|h|hh|hpp|hxx):\d+(?::\d+)?:\s*(?:fatal\s+)?(?:error|warning):|"
    r"undefined reference to\s)",
    re.IGNORECASE,
)
_CPP_ERR_RE = re.compile(
    r"(?:[^\s:]+\.(?:c|cc|cpp|cxx|h|hh|hpp|hxx):\d+(?::\d+)?:\s*(?:fatal\s+)?error:|"
    r"CMake Error|undefined reference to\s|collect2:\s*error:|ninja:\s*build stopped|make(?:\[\d+\])?:\s*\*\*\*)",
    re.IGNORECASE,
)
_CPP_WARN_RE = re.compile(
    r"[^\s:]+\.(?:c|cc|cpp|cxx|h|hh|hpp|hxx):\d+(?::\d+)?:\s*warning:",
    re.IGNORECASE,
)


def _common_suffix_len(a: str, b: str) -> int:
    i = 0
    la, lb = len(a), len(b)
    limit = min(la, lb)
    while i < limit and a[la - 1 - i] == b[lb - 1 - i]:
        i += 1
    return i


def _common_prefix_len(a: str, b: str) -> int:
    i = 0
    limit = min(len(a), len(b))
    while i < limit and a[i] == b[i]:
        i += 1
    return i


def _compact_repeated_dotnet_warnings(warnings: list[str]) -> list[str]:
    """Collapse repeated verbose MSBuild warning boilerplate (e.g. MSB3106) after the 1st sample."""
    first_msg_by_code: dict[str, str] = {}
    compacted: list[str] = []
    for line in warnings:
        m = _DOTNET_WARN_PARSE_RE.match(line)
        if not m:
            compacted.append(line)
            continue
        loc = m.group("loc")
        code = m.group("code").upper()
        msg = m.group("msg").strip()
        proj = m.group("proj") or ""
        proj_tail = f" {proj}" if proj else ""

        first_msg = first_msg_by_code.get(code)
        if first_msg is None:
            first_msg_by_code[code] = msg
            compacted.append(line)
            continue

        if len(msg) <= 120:
            compacted.append(line)
            continue

        if msg == first_msg:
            compacted.append(f"{loc}: warning {code}: (same {code} message as above){proj_tail}")
            continue

        suf = _common_suffix_len(first_msg, msg)
        if suf >= 60:
            cut = len(msg) - suf
            # Snap forward past any partial token/quoted path (e.g. `.dll"`) so filenames stay intact
            while cut < len(msg) and not msg[cut].isspace():
                cut += 1
            if len(msg) - cut >= 60:
                head = msg[:cut].rstrip(" ,;:-")
                if len(head) > 160:
                    pre = _common_prefix_len(first_msg, head)
                    if pre >= 60:
                        diff = head[pre:].lstrip(" ,;:-")
                        head = f"... {diff}" if diff else head[:140] + "..."
                if head:
                    compacted.append(f"{loc}: warning {code}: {head} ... (same {code} detail){proj_tail}")
                else:
                    compacted.append(f"{loc}: warning {code}: (same {code} detail as above){proj_tail}")
                continue

        pre = _common_prefix_len(first_msg, msg)
        if pre >= 60:
            tail = msg[pre:].lstrip(" ,;:-")
            if len(tail) > 160:
                tail = tail[:157].rstrip() + "..."
            if tail:
                compacted.append(f"{loc}: warning {code}: ... {tail} (same {code} prefix){proj_tail}")
            else:
                compacted.append(f"{loc}: warning {code}: (same {code} message as above){proj_tail}")
            continue

        compacted.append(line)
    return compacted


def _condense_dotnet_output(lines: list[str], *, body_budget: int | None = None) -> list[str] | None:
    """Condense verbose MSBuild / dotnet build & test output to errors, unique warnings, and summary."""
    errors: list[str] = []
    seen_errors: dict[str, int] = {}
    warnings: list[str] = []
    seen_warnings: set[str] = set()
    summary: list[str] = []
    failed_blocks: list[str] = []

    i = 0
    n = len(lines)
    while i < n:
        ln = lines[i]
        s = ln.strip()
        if not s:
            i += 1
            continue
        if s.startswith("Failed ") and " [" in s:
            failed_blocks.append(ln)
            # Capture up to 6 detail lines (Error Message / Stack Trace)
            j = i + 1
            captured = 0
            while j < n and captured < 6:
                nxt = lines[j]
                ns = nxt.strip()
                if ns.startswith(("Failed ", "Passed ", "Skipped ", "Failed!", "Passed!")):
                    break
                if ns:
                    failed_blocks.append(nxt)
                    captured += 1
                j += 1
            i = j
            continue
        if _DOTNET_ERR_RE.search(ln):
            key = re.sub(r"\[[^\]]+\.csproj\]\s*$", "", s).strip()
            if key not in seen_errors:
                seen_errors[key] = 1
                errors.append(ln)
            else:
                seen_errors[key] += 1
        elif _DOTNET_WARN_RE.search(ln):
            key = re.sub(r"\[[^\]]+\.csproj\]\s*$", "", s).strip()
            if key not in seen_warnings:
                seen_warnings.add(key)
                if len(warnings) < 8:
                    warnings.append(ln)
        elif _DOTNET_SUMMARY_RE.search(s):
            summary.append(ln)
        i += 1

    if not errors and not failed_blocks and not summary:
        return None

    err_section: list[str] = []
    if errors:
        err_section.append(f"[dotnet errors: {len(errors)} unique]")
        for e in errors[:25]:
            key = re.sub(r"\[[^\]]+\.csproj\]\s*$", "", e.strip()).strip()
            cnt = seen_errors.get(key, 1)
            err_section.append(f"{e} (x{cnt})" if cnt > 1 else e)
        if len(errors) > 25:
            err_section.append(f"... +{len(errors) - 25} more unique errors omitted")
    if failed_blocks:
        err_section.append("[dotnet failed tests]")
        err_section.extend(failed_blocks[:40])

    summary_section: list[str] = []
    if summary:
        summary_section.append("[dotnet summary]")
        summary_section.extend(summary[-8:])

    # Reserve budget for errors + failed tests + summary so verbose warnings (e.g. MSB3106)
    # never crowd out or trigger truncation of root-cause build errors.
    warn_section: list[str] = []
    if warnings:
        warnings = _compact_repeated_dotnet_warnings(warnings)
        if body_budget is not None and (errors or failed_blocks):
            reserved_bytes = len("\n".join(err_section + summary_section).encode("utf-8", errors="replace"))
            warn_budget = body_budget - reserved_bytes - 96
            kept_warnings: list[str] = []
            used_w = 0
            for w in warnings:
                wb = len((w + "\n").encode("utf-8", errors="replace"))
                if warn_budget > 0 and used_w + wb <= warn_budget:
                    kept_warnings.append(w)
                    used_w += wb
                else:
                    break
            warn_section.append(f"[dotnet warnings: {len(seen_warnings)} unique]")
            warn_section.extend(kept_warnings)
            omitted_w = len(seen_warnings) - len(kept_warnings)
            if omitted_w > 0:
                warn_section.append(f"... +{omitted_w} unique warnings omitted (errors prioritized)")
        else:
            extra_w = len(seen_warnings) - len(warnings)
            warn_section.append(f"[dotnet warnings: {len(seen_warnings)} unique]")
            warn_section.extend(warnings)
            if extra_w > 0:
                warn_section.append(f"... +{extra_w} more unique warnings omitted")

    return err_section + warn_section + summary_section


def _condense_pytest_output(lines: list[str]) -> list[str] | None:
    """Condense pytest tracebacks by stripping third-party/framework frames while preserving repo frames."""
    has_framework = any(_PYTEST_FRAMEWORK_FRAME_RE.search(ln) for ln in lines)
    has_failures = any("FAILURES" in ln or "short test summary info" in ln or ln.lstrip().startswith("FAILED ") for ln in lines)
    if not (has_framework or has_failures):
        return None

    out: list[str] = []
    in_framework_frame = False
    skipped_fw_lines = 0

    def _flush_fw() -> None:
        nonlocal skipped_fw_lines
        if skipped_fw_lines > 0:
            out.append(f"  ... [{skipped_fw_lines} framework/site-packages traceback lines omitted]")
            skipped_fw_lines = 0

    for ln in lines:
        s = ln.strip()
        if s.startswith(("===", "___", "FAILED ", "ERROR ", "E   ")):
            _flush_fw()
            in_framework_frame = False
            out.append(ln)
            continue
        if _PYTEST_FRAMEWORK_FRAME_RE.search(ln):
            in_framework_frame = True
            skipped_fw_lines += 1
            continue
        if in_framework_frame:
            # Stay skipping framework frame body until next file/header/assertion line
            if re.match(r"^\S+:\d+:", s) or s.startswith(("File ", "> ", "E ")):
                _flush_fw()
                in_framework_frame = False
                out.append(ln)
            else:
                skipped_fw_lines += 1
            continue
        out.append(ln)
    _flush_fw()
    return out if len(out) < len(lines) else None


def _condense_cpp_build_output(lines: list[str]) -> list[str] | None:
    """Condense verbose C/C++ / CMake / ESP-IDF build logs to root-cause errors and unique warnings."""
    errors: list[str] = []
    seen_errors: set[str] = set()
    warnings: list[str] = []
    seen_warnings: set[str] = set()
    tail_summary: list[str] = []

    for idx, ln in enumerate(lines):
        s = ln.strip()
        if not s:
            continue
        if _CPP_ERR_RE.search(ln):
            if s not in seen_errors:
                seen_errors.add(s)
                errors.append(ln)
                if idx + 1 < len(lines) and lines[idx + 1].strip() and not _CPP_ERR_RE.search(lines[idx + 1]):
                    nxt = lines[idx + 1]
                    if len(nxt) <= 180:
                        errors.append(nxt)
        elif _CPP_WARN_RE.search(ln):
            if s not in seen_warnings:
                seen_warnings.add(s)
                if len(warnings) < 8:
                    warnings.append(ln)
        elif any(tok in s.lower() for tok in ("build failed", "build complete", "errors generated", "ninja: build stopped")):
            tail_summary.append(ln)

    if not errors and not warnings:
        return None
    out: list[str] = []
    if errors:
        out.append(f"[c/cpp errors: {len(seen_errors)} unique]")
        out.extend(errors[:40])
    if warnings:
        extra_w = len(seen_warnings) - len(warnings)
        out.append(f"[c/cpp warnings: {len(seen_warnings)} unique]")
        out.extend(warnings)
        if extra_w > 0:
            out.append(f"... +{extra_w} more unique warnings omitted")
    if tail_summary:
        out.extend(tail_summary[-4:])
    return out


_SIZE_TABLE_REPORT_RE = re.compile(
    r"(?:Total sizes:|Used static DRAM|Per-archive contributions|Archive File\s+\||Component Name\s+\|)",
    re.IGNORECASE,
)


_GIT_STATUS_DETECT_RE = re.compile(
    r"(?:^On branch\s+\S|^HEAD detached at\s+|Changes to be committed:|Changes not staged for commit:|Untracked files:)",
    re.MULTILINE,
)
_GIT_LOG_DETECT_RE = re.compile(
    r"^commit\s+[0-9a-f]{7,40}\b.*\nAuthor:\s+.+\nDate:\s+.+",
    re.MULTILINE,
)
_GIT_DIFF_DETECT_RE = re.compile(r"^diff --git a/\S+ b/\S+", re.MULTILINE)
_RUFF_MYPY_DETECT_RE = re.compile(
    r"(?:^[^\s:]+\.py:\d+(?::\d+)?:\s*(?:(?:error|warning|note):|[A-Z]{1,4}\d{3,4}\b)|^Found\s+\d+\s+errors?\s+(?:in\s+\d+\s+files?)?)",
    re.MULTILINE,
)
_TSC_DETECT_RE = re.compile(r"^[^\s(]+\(\d+,\d+\):\s*(?:error|warning)\s+TS\d+:", re.MULTILINE)
_ESLINT_DETECT_RE = re.compile(
    r"^\s+\d+:\d+\s+(?:error|warning)\s+.+\s+[@a-z0-9_/-]+\s*$",
    re.MULTILINE,
)


def _condense_git_output(lines: list[str]) -> tuple[list[str], str] | None:
    """Deterministic sqz-style formatters for git status, git log, and git diff."""
    sample = "\n".join(lines[:80])
    # 1. git status: strip `(use "git ...")` hints & blank padding while keeping every file
    if _GIT_STATUS_DETECT_RE.search(sample):
        out: list[str] = []
        for ln in lines:
            s = ln.strip()
            if not s:
                continue
            if s.startswith('(use "git ') or s.startswith("nothing added to commit"):
                continue
            out.append(ln.rstrip())
        if len(out) < len(lines) - 2 and out:
            return out, "git_status"

    # 2. git log: collapse multi-line commit/Author/Date blocks into crisp 1-line entries
    if _GIT_LOG_DETECT_RE.search(sample):
        out = []
        i = 0
        n = len(lines)
        while i < n:
            ln = lines[i]
            m = re.match(r"^commit\s+([0-9a-f]{7,40})(.*)$", ln)
            if not m:
                if ln.strip():
                    out.append(ln.rstrip())
                i += 1
                continue
            sha = m.group(1)[:8]
            ref_tail = m.group(2).strip()
            author = ""
            date_s = ""
            subject = ""
            i += 1
            while i < n and not re.match(r"^commit\s+[0-9a-f]{7,40}\b", lines[i]):
                cur = lines[i].strip()
                if cur.startswith("Author:"):
                    author = cur[7:].split("<", 1)[0].strip()
                elif cur.startswith("Date:"):
                    # Keep compact date portion
                    date_parts = cur[5:].strip().split()
                    date_s = " ".join(date_parts[:4]) if len(date_parts) >= 4 else cur[5:].strip()
                elif cur and not subject and not cur.startswith("Merge:"):
                    subject = cur
                i += 1
            meta = f"{sha}"
            if ref_tail:
                meta += f" {ref_tail}"
            if date_s:
                meta += f" ({date_s})"
            if author:
                meta += f" <{author}>"
            out.append(f"{meta}: {subject}" if subject else meta)
        if out and len(out) < len(lines):
            return out, "git_log"

    # 3. git diff: keep every file header, hunk header, and +/- line; collapse long unchanged runs
    if _GIT_DIFF_DETECT_RE.search(sample):
        out = []
        unchanged_run: list[str] = []

        def _flush_unchanged() -> None:
            nonlocal unchanged_run
            if not unchanged_run:
                return
            if len(unchanged_run) <= 2:
                out.extend(unchanged_run)
            else:
                out.append(unchanged_run[0])
                out.append(f"  ... ({len(unchanged_run) - 2} unchanged context lines)")
                out.append(unchanged_run[-1])
            unchanged_run = []

        for ln in lines:
            if ln.startswith(("diff --git ", "--- ", "+++ ", "@@ ", "+", "-", "index ", "new file", "deleted file", "rename ")):
                _flush_unchanged()
                if ln.startswith("index "):
                    continue
                out.append(ln)
            else:
                unchanged_run.append(ln)
        _flush_unchanged()
        if out and len(out) < len(lines) - 2:
            return out, "git_diff"
    return None


def _condense_ruff_mypy_output(lines: list[str]) -> list[str] | None:
    """Keep every ruff/mypy file:line diagnostic + summary; strip ASCII code-quote art."""
    diag_re = re.compile(r"^[^\s:]+\.py:\d+(?::\d+)?:\s*")
    summary_re = re.compile(r"^(?:Found\s+\d+|Success:\s+|All checks passed|Checked\s+\d+)", re.IGNORECASE)
    art_re = re.compile(r"^\s*(?:\d*\s*\|\s*.*|\^+\s*.*|=\s*help:|-->\s+)")
    out: list[str] = []
    diag_count = 0
    for ln in lines:
        s = ln.rstrip()
        if not s.strip():
            continue
        if diag_re.match(s):
            out.append(s)
            diag_count += 1
        elif summary_re.match(s.strip()):
            out.append(s.strip())
        elif art_re.match(s):
            continue
        elif re.match(r"^[A-Z]{1,4}\d{3,4}\s+", s.strip()):
            out.append(s.strip())
            diag_count += 1
    if diag_count > 0 and len(out) < len(lines) - 1:
        return out
    return None


def _condense_tsc_eslint_output(lines: list[str]) -> tuple[list[str], str] | None:
    """Keep every tsc/eslint diagnostic + summary; drop blank padding and repeated hint boilerplate."""
    sample = "\n".join(lines[:100] + lines[-20:])
    if _TSC_DETECT_RE.search(sample):
        out: list[str] = []
        summaries: list[str] = []
        hint_counts: dict[str, int] = {}
        err_count = 0
        for ln in lines:
            s = ln.rstrip()
            if not s.strip():
                continue
            if _TSC_DETECT_RE.match(s):
                out.append(s)
                err_count += 1
            elif s.startswith(("  ", "\t")):
                key = s.strip()[:80]
                hint_counts[key] = hint_counts.get(key, 0) + 1
                if hint_counts[key] <= 2:
                    out.append(s)
            elif re.match(r"^Found\s+\d+\s+errors?", s.strip(), re.IGNORECASE):
                summaries.append(s.strip())
        if err_count > 0 and len(out) + len(summaries) < len(lines) - 1:
            return (summaries + out), "tsc"

    if _ESLINT_DETECT_RE.search(sample):
        out = []
        cur_file = ""
        diag_count = 0
        for ln in lines:
            s = ln.rstrip()
            st = s.strip()
            if not st:
                continue
            if _ESLINT_DETECT_RE.match(s):
                if cur_file:
                    out.append(cur_file)
                    cur_file = ""
                out.append(re.sub(r"\s{2,}", "  ", st))
                diag_count += 1
            elif st.startswith(("✖", "×", "X ")) or re.search(r"\b\d+\s+problems?\b", st):
                out.append(st)
            elif not s.startswith(" ") and ("/" in st or "\\" in st or "." in st):
                cur_file = st
        if diag_count > 0 and len(out) < len(lines) - 1:
            return out, "eslint"
    return None


def _try_condense_toolchain_output(
    lines: list[str],
    *,
    body_budget: int | None = None,
) -> tuple[list[str], str] | None:
    """Detect and apply specialized condensation for .NET, pytest, C/C++, git, ruff/mypy, and tsc/eslint."""
    sample = "\n".join(lines[:120] + lines[-40:])
    if _DOTNET_DETECT_RE.search(sample):
        res = _condense_dotnet_output(lines, body_budget=body_budget)
        if res:
            return res, "dotnet_msbuild"
    if _PYTEST_DETECT_RE.search(sample):
        res = _condense_pytest_output(lines)
        if res:
            return res, "pytest_traceback"
    if _CPP_BUILD_DETECT_RE.search(sample) and not _SIZE_TABLE_REPORT_RE.search(sample):
        res = _condense_cpp_build_output(lines)
        if res:
            return res, "cpp_cmake"
    git_res = _condense_git_output(lines)
    if git_res is not None:
        return git_res
    if _RUFF_MYPY_DETECT_RE.search(sample):
        rm_res = _condense_ruff_mypy_output(lines)
        if rm_res:
            return rm_res, "ruff_mypy"
    te_res = _condense_tsc_eslint_output(lines)
    if te_res is not None:
        return te_res
    return None


def _filter_dependency_noise_lines(lines: list[str]) -> tuple[list[str], int]:
    """Filter bulk third-party/generated path noise lines before head/tail truncation."""
    noise_indices: list[int] = []
    buckets: list[str] = []
    seen_buckets: set[str] = set()
    for idx, ln in enumerate(lines):
        m = _DEPENDENCY_NOISE_PATH_RE.search(ln)
        if m and not _NOISE_SIGNAL_KEEP_RE.search(ln):
            noise_indices.append(idx)
            raw_bucket = m.group(0).strip(" '\"([/\\").replace("\\", "/").lower()
            if raw_bucket not in seen_buckets:
                seen_buckets.add(raw_bucket)
                buckets.append(raw_bucket)
    if len(noise_indices) < 5:
        return lines, 0
    noise_set = set(noise_indices)
    first_noise_idx = noise_indices[0]
    bucket_label = ", ".join(buckets[:4])
    marker = f"... [filtered {len(noise_indices)} dependency/asset noise lines: {bucket_label}] ..."
    filtered: list[str] = []
    inserted = False
    for idx, ln in enumerate(lines):
        if idx in noise_set:
            if not inserted and idx == first_noise_idx:
                filtered.append(marker)
                inserted = True
            continue
        filtered.append(ln)
    return filtered, len(noise_indices)


@dataclass(frozen=True)
class CondenseResult:
    """Output and metrics produced by condensing raw text."""

    text: str
    raw_bytes: int
    out_bytes: int
    raw_lines: int
    out_lines: int
    omitted_lines: int
    est_tokens_saved: int
    strategy: str
    condensed: bool


def _decode_clixml_escapes(match: re.Match[str]) -> str:
    code = int(match.group(0)[2:6], 16)
    return chr(code)


def strip_clixml(text: str) -> str:
    """Extract human-readable error/output streams from PowerShell CLIXML XML wrappers."""
    if (
        "#< CLIXML" not in text
        and "#<CLIXML" not in text
        and 'xmlns="http://schemas.microsoft.com/powershell/' not in text
        and '<Objs Version="' not in text
    ):
        return text

    # Normalize mid-line `#< CLIXML` or inline `<Objs Version="...">` onto its own line
    normalized = _CLIXML_INLINE_HEADER_RE.sub("\n#< CLIXML\n", text)
    normalized = _CLIXML_OBJS_OPEN_RE.sub(lambda m: f"\n#< CLIXML\n{m.group(0)}", normalized)

    lines: list[str] = []
    in_clixml = False
    for line in normalized.splitlines():
        if _CLIXML_HEADER_RE.match(line.strip()):
            in_clixml = True
            continue
        if in_clixml:
            stripped = line.strip()
            if not stripped:
                continue
            ends_clixml = "</Objs>" in line
            xml_part = line
            trailing_plain = ""
            if ends_clixml:
                idx = line.rfind("</Objs>")
                xml_part = line[: idx + len("</Objs>")]
                trailing_plain = line[idx + len("</Objs>") :]
                in_clixml = False
            # Drop serialized InformationRecord / ProgressRecord XML objects
            # (PowerShell 5.1 emits these on stderr alongside stdout Write-Host,
            # and partial lines would otherwise leak System.Management.Automation.*).
            xml_clean = re.sub(
                r'<Obj\s+S="(?:information|progress)"[^>]*>.*?</Obj>',
                "",
                xml_part,
                flags=re.IGNORECASE | re.DOTALL,
            )
            # Extract text from error/warning/info/output strings <S S="Error">...</S>
            error_matches = re.findall(
                r'<S\s+S="(?:Error|Warning|Information|Output|Verbose)">([^<]*)</S>',
                xml_clean,
                re.IGNORECASE,
            )
            if error_matches:
                for chunk in error_matches:
                    decoded = html.unescape(_CLIXML_HEX_ESCAPE_RE.sub(_decode_clixml_escapes, chunk))
                    for sub in decoded.splitlines():
                        if sub.strip():
                            lines.append(sub.strip())
                if trailing_plain.strip():
                    lines.append(trailing_plain.strip())
                continue
            # If line is purely XML tags, progress/information records, or CLIXML metadata fragments, discard
            if (
                not xml_clean.strip()
                or (xml_clean.strip().startswith("<") and xml_clean.strip().endswith(">"))
                or any(
                    tok in xml_clean
                    for tok in (
                        "<TNRef",
                        "<TN ",
                        "System.Management.Automation.",
                        "<Obj ",
                        "</Obj>",
                        "<Props>",
                        "</Props>",
                        "<Objs ",
                        "</Objs>",
                    )
                )
            ):
                if trailing_plain.strip():
                    lines.append(trailing_plain.strip())
                continue
            # Strip residual tags if any mixed content
            cleaned = _CLIXML_TAG_RE.sub("", xml_clean).strip()
            if cleaned:
                decoded = html.unescape(_CLIXML_HEX_ESCAPE_RE.sub(_decode_clixml_escapes, cleaned))
                lines.append(decoded)
            if trailing_plain.strip():
                lines.append(trailing_plain.strip())
        else:
            lines.append(line)

    return "\n".join(lines)


def strip_ansi(text: str) -> str:
    """Strip ANSI escape sequences and collapse carriage-return progress overwrites."""
    text = strip_clixml(text)
    no_ansi = _ANSI_RE.sub("", text)
    normalized = no_ansi.replace("\r\n", "\n")
    if "\r" not in normalized:
        return normalized
    lines: list[str] = []
    for line in normalized.split("\n"):
        if "\r" in line:
            parts = [p for p in line.split("\r") if p]
            lines.append(parts[-1] if parts else "")
        else:
            lines.append(line)
    return "\n".join(lines)


def _collapse_whitespace_and_dedup(lines: list[str]) -> list[str]:
    """Strip trailing spaces, collapse excessive blank lines, and dedup consecutive lines."""
    out: list[str] = []
    blank_run = 0
    prev_line: str | None = None
    repeat_count = 0

    def _flush_repeats() -> None:
        nonlocal repeat_count
        if repeat_count >= 2:
            out.append(f"  … (repeated {repeat_count} more times)")
        elif repeat_count == 1 and prev_line is not None:
            out.append(prev_line)
        repeat_count = 0

    for raw in lines:
        line = raw.rstrip()
        if not line:
            _flush_repeats()
            prev_line = None
            blank_run += 1
            if blank_run <= 1:
                out.append("")
            continue

        blank_run = 0
        if line == prev_line:
            repeat_count += 1
        else:
            _flush_repeats()
            out.append(line)
            prev_line = line
    _flush_repeats()
    return out


def _contains_error_signal(value: Any, depth: int = 0) -> bool:
    """Detect whether a parsed JSON value carries error/failure signals."""
    if depth > 4:
        return False
    if isinstance(value, dict):
        for k, v in value.items():
            if _ERROR_KEY_RE.match(str(k)) and v not in (None, False, 0, "", [], {}):
                if str(k).lower() == "status" and str(v).lower() in {"ok", "success", "passed", "healthy"}:
                    continue
                if str(k).lower() in {"code", "exit_code", "exitcode"} and v == 0:
                    continue
                return True
            if _contains_error_signal(v, depth + 1):
                return True
        return False
    if isinstance(value, list):
        return any(_contains_error_signal(item, depth + 1) for item in value[:50])
    if isinstance(value, str):
        return bool(_SIGNAL_RE.search(value))
    return False


def _truncate_str(value: str, limit: int = 160) -> str:
    if len(value) <= limit:
        return value
    return value[: limit - 1] + "…"


def _format_table_cell(val: Any, limit: int = 80) -> str:
    if val is None:
        return ""
    if isinstance(val, (dict, list)):
        raw = json.dumps(val, ensure_ascii=False, separators=(",", ":"))
    else:
        raw = str(val)
    cleaned = raw.replace("\r", " ").replace("\n", " ").replace("|", "/")
    return _truncate_str(cleaned, limit)


def _format_compact_table(
    rows: list[Any],
    *,
    max_rows: int = 15,
    max_cols: int = 10,
    cell_limit: int = 80,
) -> list[str] | None:
    """Encode uniform dict rows into a MUNCH-style pipe-delimited compact table."""
    dict_rows = [r for r in rows if isinstance(r, dict)]
    if len(dict_rows) < 2 or len(dict_rows) != len(rows):
        return None

    cols: list[str] = []
    seen: set[str] = set()
    for row in dict_rows[:25]:
        for k in row.keys():
            ks = str(k)
            if ks not in seen:
                seen.add(ks)
                cols.append(ks)
                if len(cols) >= max_cols:
                    break
        if len(cols) >= max_cols:
            break
    if not cols:
        return None

    chosen = dict_rows[:max_rows]
    out = [f"#TABLE rows={len(dict_rows)} showing={len(chosen)} cols={'|'.join(cols)}"]
    for row in chosen:
        out.append("|".join(_format_table_cell(row.get(c), cell_limit) for c in cols))
    if len(dict_rows) > len(chosen):
        out.append(f"  … +{len(dict_rows) - len(chosen)} more rows")
    return out


def _summarize_json_value(value: Any, max_error_entries: int = 8) -> list[str] | None:
    """Summarize large JSON into keys/counts while preserving error entries."""
    lines: list[str] = []
    if isinstance(value, dict):
        keys = list(value.keys())
        lines.append(f"JSON object ({len(keys)} keys): {', '.join(str(k) for k in keys[:25])}")
        if len(keys) > 25:
            lines.append(f"  … +{len(keys) - 25} more keys")
        error_lines: list[str] = []
        for k, v in value.items():
            if _ERROR_KEY_RE.match(str(k)) or _contains_error_signal(v):
                if isinstance(v, list):
                    err_items = [item for item in v if _contains_error_signal(item)]
                    chosen = err_items[:max_error_entries] if err_items else v[:3]
                    error_lines.append(f"  {k} (list[{len(v)}], showing {len(chosen)}):")
                    table = _format_compact_table(chosen, max_rows=max_error_entries)
                    if table is not None:
                        error_lines.extend(f"    {ln}" for ln in table)
                    else:
                        for item in chosen:
                            error_lines.append(f"    - {_truncate_str(json.dumps(item, ensure_ascii=False), 240)}")
                else:
                    rendered = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
                    error_lines.append(f"  {k}: {_truncate_str(rendered, 240)}")
            elif isinstance(v, list):
                lines.append(f"  {k}: array[{len(v)}]")
            elif isinstance(v, dict):
                lines.append(f"  {k}: object[{len(v)} keys]")
        if error_lines:
            lines.append("Preserved error/status fields:")
            lines.extend(error_lines[:30])
        return lines

    if isinstance(value, list):
        lines.append(f"JSON array ({len(value)} items)")
        err_items = [item for item in value if _contains_error_signal(item)]
        if err_items:
            lines.append(f"Preserved error entries ({len(err_items)} matching, showing {min(len(err_items), max_error_entries)}):")
            table = _format_compact_table(err_items[:max_error_entries], max_rows=max_error_entries)
            if table is not None:
                lines.extend(f"  {ln}" for ln in table)
            else:
                for item in err_items[:max_error_entries]:
                    lines.append(f"  - {_truncate_str(json.dumps(item, ensure_ascii=False), 240)}")
        elif value:
            table = _format_compact_table(value, max_rows=12)
            if table is not None:
                lines.extend(table)
            else:
                lines.append(f"First item: {_truncate_str(json.dumps(value[0], ensure_ascii=False), 200)}")
                if len(value) > 1:
                    lines.append(f"Last item: {_truncate_str(json.dumps(value[-1], ensure_ascii=False), 200)}")
        return lines

    return None


_BOOKKEEPING_KEYS = frozenset(
    {
        "trace_id",
        "request_id",
        "x_request_id",
        "correlation_id",
        "debug_info",
        "internal_id",
        "__v",
        "etag",
    }
)


def strip_json_bookkeeping(value: Any) -> Any:
    """Recursively drop null/empty values and noisy transport bookkeeping keys."""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            if str(k).lower() in _BOOKKEEPING_KEYS:
                continue
            sub = strip_json_bookkeeping(v)
            if sub is None or sub == "" or sub == [] or sub == {}:
                continue
            cleaned[k] = sub
        return cleaned
    if isinstance(value, list):
        cleaned_list = []
        for item in value:
            sub = strip_json_bookkeeping(item)
            if sub is None or sub == "" or sub == [] or sub == {}:
                continue
            cleaned_list.append(sub)
        return cleaned_list
    return value


def _try_summarize_json_or_jsonl(text: str, *, body_budget: int | None = None) -> tuple[list[str], str] | None:
    stripped = text.strip()
    if not stripped:
        return None

    # 1. Single JSON document
    if (stripped.startswith("{") and stripped.endswith("}")) or (
        stripped.startswith("[") and stripped.endswith("]")
    ):
        try:
            parsed = json.loads(stripped)
            cleaned_json = strip_json_bookkeeping(parsed)
            if body_budget is not None:
                compact = json.dumps(cleaned_json, ensure_ascii=False, separators=(",", ":"))
                if len(compact.encode("utf-8")) <= body_budget:
                    return [compact], "json_clean"
            summary = _summarize_json_value(cleaned_json)
            if summary:
                return summary, "json"
        except json.JSONDecodeError:
            pass

    # 2. JSONL stream
    raw_lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    if len(raw_lines) >= 6 and all(ln.startswith("{") and ln.endswith("}") for ln in raw_lines[:6]):
        parsed_rows: list[dict[str, Any]] = []
        all_keys: list[str] = []
        seen_keys: set[str] = set()
        for ln in raw_lines:
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError:
                return None
            if not isinstance(obj, dict):
                return None
            parsed_rows.append(obj)
            for k in obj.keys():
                ks = str(k)
                if ks not in seen_keys:
                    seen_keys.add(ks)
                    all_keys.append(ks)

        out: list[str] = [
            f"JSONL stream ({len(parsed_rows)} records); keys: {', '.join(all_keys[:20])}"
        ]
        if len(all_keys) > 20:
            out.append(f"  … +{len(all_keys) - 20} more keys")
        err_rows = [row for row in parsed_rows if _contains_error_signal(row)]
        if err_rows:
            out.append(f"Preserved error/warning records ({len(err_rows)} total, showing {min(len(err_rows), 10)}):")
            table = _format_compact_table(err_rows[:10], max_rows=10)
            if table is not None:
                out.extend(f"  {ln}" for ln in table)
            else:
                for row in err_rows[:10]:
                    out.append(f"  - {_truncate_str(json.dumps(row, ensure_ascii=False), 240)}")
        else:
            table = _format_compact_table(parsed_rows, max_rows=12)
            if table is not None:
                out.extend(table)
            else:
                out.append(f"First record: {_truncate_str(json.dumps(parsed_rows[0], ensure_ascii=False), 200)}")
                out.append(f"Last record: {_truncate_str(json.dumps(parsed_rows[-1], ensure_ascii=False), 200)}")
        return out, "jsonl"

    return None


def _select_head_signal_tail(
    lines: list[str],
    budget_bytes: int,
    *,
    priority_indices: list[int] | None = None,
    max_signals: int = 40,
) -> tuple[list[str], int]:
    """Keep head, high-signal lines, and tail within budget_bytes."""
    n = len(lines)
    if n == 0:
        return [], 0

    head_count = min(n, min(20, max(5, n // 5)))
    tail_count = min(n, min(30, max(8, n // 4)))

    selected: set[int] = set(range(0, head_count))
    selected.update(range(max(0, n - tail_count), n))

    # Preserve signal lines across the whole output (including indices that may be
    # trimmed from head/tail when shrinking) so errors/tracebacks are never dropped.
    # Prioritize hard error lines ahead of warning-only signal lines.
    all_sig_set: set[int] = set()
    err_sig_set: set[int] = set()
    prio_mid: list[int] = []
    err_mid: list[int] = []
    other_mid: list[int] = []
    seen_sig: set[int] = set()
    mid_end = max(head_count, n - tail_count)
    if priority_indices:
        for idx in priority_indices:
            if 0 <= idx < n and idx not in seen_sig:
                all_sig_set.add(idx)
                err_sig_set.add(idx)
                if head_count <= idx < mid_end:
                    prio_mid.append(idx)
                seen_sig.add(idx)
    for idx in range(0, n):
        if idx in seen_sig:
            continue
        ln = lines[idx]
        if _HIGH_PRIORITY_ERR_RE.search(ln):
            all_sig_set.add(idx)
            err_sig_set.add(idx)
            if head_count <= idx < mid_end:
                err_mid.append(idx)
            seen_sig.add(idx)
        elif _SIGNAL_RE.search(ln):
            all_sig_set.add(idx)
            if head_count <= idx < mid_end:
                other_mid.append(idx)
            seen_sig.add(idx)
    signal_indices = (prio_mid + err_mid + other_mid)[:max_signals]
    for idx in signal_indices:
        selected.add(idx)

    def _render(indices: set[int]) -> tuple[list[str], int]:
        sorted_idx = sorted(indices)
        rendered: list[str] = []
        omitted = 0
        prev = -1
        for idx in sorted_idx:
            if prev != -1 and idx > prev + 1:
                gap = idx - prev - 1
                omitted += gap
                rendered.append(f"… {gap} lines omitted …")
            rendered.append(lines[idx])
            prev = idx
        return rendered, omitted

    rendered, omitted = _render(selected)
    total_bytes = len("\n".join(rendered).encode("utf-8"))
    if total_bytes <= budget_bytes:
        # Fill remaining budget by expanding head/tail inward instead of omitting
        # useful middle lines when plenty of budget_bytes is still available.
        if omitted > 0 and total_bytes < budget_bytes:
            lo = head_count
            hi = max(0, n - tail_count) - 1
            take_lo = True
            added_extras: list[int] = []
            while lo <= hi:
                cand = lo if take_lo else hi
                if take_lo:
                    lo += 1
                else:
                    hi -= 1
                take_lo = not take_lo
                if cand in selected:
                    continue
                line_cost = len(lines[cand].encode("utf-8")) + 1
                if total_bytes + line_cost > budget_bytes:
                    break
                selected.add(cand)
                added_extras.append(cand)
                total_bytes += line_cost
            rendered, omitted = _render(selected)
            while added_extras and len("\n".join(rendered).encode("utf-8")) > budget_bytes:
                selected.discard(added_extras.pop())
                rendered, omitted = _render(selected)
        return rendered, omitted

    # Progressively trim non-signal middle/head/tail lines until within budget_bytes
    head_idx = list(range(0, head_count))
    tail_idx = list(range(max(0, n - tail_count), n))
    sig_set = set(signal_indices) | (all_sig_set & selected)

    # Shrink head from the end and tail from the start, keeping at least 3 head & 5 tail
    while total_bytes > budget_bytes and (len(head_idx) > 3 or len(tail_idx) > 5):
        if len(head_idx) > 3:
            removed = head_idx.pop()
            if removed not in sig_set and removed not in tail_idx:
                selected.discard(removed)
        if len(tail_idx) > 5:
            removed = tail_idx.pop(0)
            if removed not in sig_set and removed not in head_idx:
                selected.discard(removed)
        rendered, omitted = _render(selected)
        total_bytes = len("\n".join(rendered).encode("utf-8"))

    # If still over budget (e.g. many or very long signal lines), drop non-error signals
    # (such as warnings) first, and only drop error signals as a last resort while keeping
    # at least the first & last error lines so root causes aren't lost.
    if total_bytes > budget_bytes and len(sig_set) > 2:
        low_prio_sigs = sorted(sig_set - err_sig_set)
        for idx in low_prio_sigs:
            selected.discard(idx)
            rendered, omitted = _render(selected)
            total_bytes = len("\n".join(rendered).encode("utf-8"))
            if total_bytes <= budget_bytes:
                break
    if total_bytes > budget_bytes and len(sig_set & selected) > 2:
        rem_sigs = sorted(sig_set & selected)
        for idx in rem_sigs[1:-1]:
            selected.discard(idx)
            rendered, omitted = _render(selected)
            total_bytes = len("\n".join(rendered).encode("utf-8"))
            if total_bytes <= budget_bytes:
                break

    # Final hard character clamp on individual lines if still oversized.
    # Cap per-line length first so one huge head line never breaks early and drops signal/tail lines.
    if total_bytes > budget_bytes:
        per_line_cap = max(80, budget_bytes // max(4, min(len(rendered), 12)))
        clamped: list[str] = []
        running = 0
        for line in rendered:
            line_bytes = line.encode("utf-8")
            if len(line_bytes) > per_line_cap:
                line = line_bytes[: max(40, per_line_cap - 4)].decode("utf-8", errors="ignore") + "…"
            line_b = len((line + "\n").encode("utf-8"))
            if running + line_b > budget_bytes:
                remaining = max(40, budget_bytes - running - 4)
                truncated = line.encode("utf-8")[:remaining].decode("utf-8", errors="ignore") + "…"
                clamped.append(truncated)
                break
            clamped.append(line)
            running += line_b
        omitted = max(omitted, n - len(clamped))
        return clamped, omitted

    return rendered, omitted


def _format_with_header(body: str, raw_bytes: int, *, omitted_lines: int = 0) -> tuple[str, int, int]:
    """Prepend the frostbyte summary header and compute exact out_bytes and est_tokens_saved."""
    body_bytes = len(body.encode("utf-8"))
    omit_tag = (
        f"; {omitted_lines} lines omitted — partial view; baca baris asli sebelum edit atau klaim pasti"
        if omitted_lines > 0
        else ""
    )
    # Two-pass header measurement so header byte count reflects final out_bytes
    est_saved = max(0, (raw_bytes - body_bytes) // 4)
    header = f"[frostbyte: condensed {raw_bytes}→{body_bytes} bytes (~{est_saved} tokens saved{omit_tag})]"
    for _ in range(2):
        full = f"{header}\n{body}" if body else header
        out_bytes = len(full.encode("utf-8"))
        est_saved = max(0, (raw_bytes - out_bytes) // 4)
        header = f"[frostbyte: condensed {raw_bytes}→{out_bytes} bytes (~{est_saved} tokens saved{omit_tag})]"
    full = f"{header}\n{body}" if body else header
    out_bytes = len(full.encode("utf-8"))
    est_saved = max(0, (raw_bytes - out_bytes) // 4)
    return full, out_bytes, est_saved


def condense(
    text: str,
    max_bytes: int = 2048,
    *,
    safe_max_bytes: int = 32768,
    relevance_query: str = "",
) -> CondenseResult:
    """Condense raw tool/command text deterministically while preserving signals."""
    raw_bytes = len(text.encode("utf-8"))
    raw_lines_list = text.splitlines()
    raw_lines = len(raw_lines_list)

    if raw_bytes == 0:
        return CondenseResult(
            text="",
            raw_bytes=0,
            out_bytes=0,
            raw_lines=0,
            out_lines=0,
            omitted_lines=0,
            est_tokens_saved=0,
            strategy="passthrough",
            condensed=False,
        )

    cleaned = strip_ansi(text)
    safe = detect_safe_mode(cleaned)
    if safe.matched:
        cleaned_out_bytes = len(cleaned.encode("utf-8"))
        eff_safe_max = max(max_bytes, safe_max_bytes)
        if cleaned_out_bytes <= eff_safe_max:
            return CondenseResult(
                text=cleaned,
                raw_bytes=raw_bytes,
                out_bytes=cleaned_out_bytes,
                raw_lines=raw_lines,
                out_lines=len(cleaned.splitlines()),
                omitted_lines=0,
                est_tokens_saved=0,
                strategy=f"safe_mode:{','.join(safe.reasons)}",
                condensed=False,
            )
        # Hard ceiling for oversized safe_mode outputs (e.g., 45MB rg dump matching PEM)
        safe_lines = cleaned.splitlines()
        safe_budget = max(512, eff_safe_max - 80)
        prio = safe_mode_signal_indices(safe_lines, context_lines=2)
        window_lines, safe_omitted = _select_head_signal_tail(
            safe_lines,
            safe_budget,
            priority_indices=prio,
            max_signals=120,
        )
        safe_body = "\n".join(window_lines)
        safe_text, safe_out_bytes, safe_saved = _format_with_header(safe_body, raw_bytes)
        return CondenseResult(
            text=safe_text,
            raw_bytes=raw_bytes,
            out_bytes=safe_out_bytes,
            raw_lines=raw_lines,
            out_lines=len(safe_text.splitlines()),
            omitted_lines=safe_omitted,
            est_tokens_saved=safe_saved,
            strategy=f"safe_mode:{','.join(safe.reasons)}+capped",
            condensed=True,
        )

    # Pre-pass deterministic compactors: dense-line elision, JSON bookkeeping + lossless
    # csv-schema array densification, repeated-block folding, and aligned CLI tables.
    q_tokens = build_relevance_query(relevance_query) if relevance_query else set()
    pre_strategies: list[str] = []

    dense_text, dense_cnt = elide_dense_lines(cleaned)
    if dense_cnt > 0:
        cleaned = dense_text
        pre_strategies.append("dense_elide")

    stripped_head = cleaned.lstrip()
    is_json_like = bool(stripped_head and stripped_head[0] in "{[" and cleaned.rstrip()[-1:] in "}]")

    if is_json_like:
        json_text, json_changed = compact_json_bookkeeping(cleaned)
        if json_changed:
            cleaned = json_text
            pre_strategies.append("json_clean" if raw_bytes > max_bytes else "json_compact")
        csv_text, csv_changed, csv_mode = densify_json_arrays(
            cleaned,
            allow_lossy=False,
            skip_if_over_max_lossless=(raw_bytes > max_bytes),
            query_tokens=q_tokens or None,
        )
        if csv_changed and len(csv_text.encode("utf-8")) <= max_bytes:
            cleaned = csv_text
            pre_strategies.append(csv_mode)
    else:
        folded_text, folded_changed = fold_repeated_blocks(cleaned)
        if folded_changed:
            cleaned = folded_text
            pre_strategies.append("block_fold")

        table_text, table_changed = compact_aligned_table(cleaned)
        if table_changed:
            cleaned = table_text
            pre_strategies.append("table_compact")

    pre_strategy = "+".join(pre_strategies)
    if pre_strategy:
        pre_out_bytes = len(cleaned.encode("utf-8"))
        if pre_out_bytes <= max_bytes and meets_net_win_gate(raw_bytes, pre_out_bytes):
            return CondenseResult(
                text=cleaned,
                raw_bytes=raw_bytes,
                out_bytes=pre_out_bytes,
                raw_lines=raw_lines,
                out_lines=len(cleaned.splitlines()),
                omitted_lines=0,
                est_tokens_saved=max(0, (raw_bytes - pre_out_bytes) // 4),
                strategy=pre_strategy,
                condensed=True,
            )

    cleaned_lines = _collapse_whitespace_and_dedup(cleaned.split("\n"))
    cleaned_body = "\n".join(cleaned_lines)
    cleaned_bytes = len(cleaned_body.encode("utf-8"))

    # Passthrough when already within max_bytes unless substantial duplicate/whitespace/CLIXML spam
    had_clixml = (
        "#< CLIXML" in text
        or "#<CLIXML" in text
        or 'xmlns="http://schemas.microsoft.com/powershell/' in text
        or '<Objs Version="' in text
    )
    passthrough_floor = raw_bytes // 2 if raw_bytes <= 4096 else int(raw_bytes * 0.75)
    if raw_bytes <= max_bytes and not had_clixml and (
        cleaned_bytes >= raw_bytes - 32
        or cleaned_bytes > passthrough_floor
    ):
        return CondenseResult(
            text=text,
            raw_bytes=raw_bytes,
            out_bytes=raw_bytes,
            raw_lines=raw_lines,
            out_lines=raw_lines,
            omitted_lines=0,
            est_tokens_saved=0,
            strategy="passthrough",
            condensed=False,
        )
    if raw_bytes <= max_bytes and had_clixml and cleaned_body.strip():
        clean_out_b = len(cleaned.encode("utf-8"))
        return CondenseResult(
            text=cleaned,
            raw_bytes=raw_bytes,
            out_bytes=clean_out_b,
            raw_lines=raw_lines,
            out_lines=len(cleaned.splitlines()),
            omitted_lines=0,
            est_tokens_saved=max(0, (raw_bytes - clean_out_b) // 4),
            strategy="clean_clixml",
            condensed=False,
        )

    strategy = "clean"
    omitted = max(0, raw_lines - len(cleaned_lines))
    candidate_lines = cleaned_lines

    header_reserve = 160
    body_budget = max(128, max_bytes - header_reserve)

    if cleaned_bytes > max_bytes:
        json_summary = None
        if is_json_like:
            csv_lossy_text, csv_lossy_changed, csv_lossy_mode = densify_json_arrays(
                cleaned,
                allow_lossy=True,
                query_tokens=q_tokens or None,
            )
            _use_csv_lossy = (
                csv_lossy_changed
                and len(csv_lossy_text.encode("utf-8")) <= body_budget
                and (
                    stripped_head.startswith("{")
                    or bool(q_tokens)
                    or csv_lossy_mode == "csv_schema_lossless"
                    or " kept=8]" not in csv_lossy_text
                )
            )
            if _use_csv_lossy:
                json_summary = (csv_lossy_text.splitlines(), f"json_{csv_lossy_mode}")
        if json_summary is None:
            json_summary = _try_summarize_json_or_jsonl(cleaned, body_budget=body_budget)
        if json_summary is not None:
            candidate_lines, strategy = json_summary
            omitted = max(0, raw_lines - len(candidate_lines))
        else:
            tc_summary = _try_condense_toolchain_output(candidate_lines, body_budget=body_budget)
            if tc_summary is not None:
                candidate_lines, strategy = tc_summary
                omitted = max(0, raw_lines - len(candidate_lines))
            else:
                filtered_lines, noise_dropped = _filter_dependency_noise_lines(candidate_lines)
                if noise_dropped > 0:
                    candidate_lines = filtered_lines
                    omitted = max(omitted, noise_dropped)
                    strategy = "noise_filter"
                else:
                    strategy = "head_tail"

    candidate_body = "\n".join(candidate_lines)

    if len(candidate_body.encode("utf-8")) > body_budget:
        rel_applied = False
        if q_tokens:
            rel_body, rel_ok = relevance_split_text(
                candidate_body,
                q_tokens,
                max_chars=body_budget,
            )
            if rel_ok and len(rel_body.encode("utf-8")) <= body_budget:
                candidate_body = rel_body
                omitted = max(omitted, max(0, len(candidate_lines) - len(rel_body.splitlines())))
                strategy = "relevance_split" if strategy in {"clean", "head_tail"} else f"{strategy}+relevance_split"
                rel_applied = True
        if not rel_applied:
            has_diff_headers = any(
                ln.startswith(("diff --git ", "@@ -", "--- a/", "+++ b/"))
                for ln in candidate_lines[:120]
            )
            sig_cap = 80 if has_diff_headers else 50
            truncated_lines, trunc_omitted = _select_head_signal_tail(
                candidate_lines,
                body_budget,
                max_signals=sig_cap,
            )
            if trunc_omitted > 0:
                kept_set = set(truncated_lines)
                dropped_lines = [ln for ln in candidate_lines if ln not in kept_set]
                dropped_syms = extract_omitted_symbols(dropped_lines)
                sym_note = format_omitted_symbols_note(dropped_syms)
                if sym_note and len(("\n".join(truncated_lines) + "\n" + sym_note).encode("utf-8")) <= body_budget:
                    truncated_lines = [*truncated_lines, sym_note]
            candidate_body = "\n".join(truncated_lines)
            if strategy in {"clean", "head_tail"}:
                strategy = "head_tail"
                omitted = max(omitted, trunc_omitted)
            else:
                strategy = f"{strategy}+head_tail"
                omitted = max(omitted, trunc_omitted)

    if not candidate_body.strip():
        candidate_body = "(no printable output after stripping ANSI/CLIXML)"

    final_text, out_bytes, est_saved = _format_with_header(
        candidate_body,
        raw_bytes,
        omitted_lines=omitted if "head_tail" in strategy else 0,
    )
    if out_bytes > max_bytes and max_bytes >= 256:
        header_only_bytes = max(80, out_bytes - len(candidate_body.encode("utf-8")))
        tight_budget = max(64, max_bytes - header_only_bytes - 4)
        truncated_lines, trunc_omitted = _select_head_signal_tail(
            candidate_lines,
            tight_budget,
            max_signals=50,
        )
        candidate_body = "\n".join(truncated_lines) or candidate_body[:tight_budget]
        if "head_tail" not in strategy:
            strategy = "head_tail" if strategy == "clean" else f"{strategy}+head_tail"
        omitted = max(omitted, trunc_omitted)
        final_text, out_bytes, est_saved = _format_with_header(
            candidate_body,
            raw_bytes,
            omitted_lines=omitted,
        )
    if out_bytes >= raw_bytes or (
        raw_bytes >= 256
        and not meets_net_win_gate(raw_bytes, out_bytes)
        and cleaned_bytes <= max_bytes + MIN_NET_WIN_BYTES
    ):
        # Never expand output beyond raw input or condense >=256 B outputs below 16-token net-win gate
        return CondenseResult(
            text=text,
            raw_bytes=raw_bytes,
            out_bytes=raw_bytes,
            raw_lines=raw_lines,
            out_lines=raw_lines,
            omitted_lines=0,
            est_tokens_saved=0,
            strategy="passthrough",
            condensed=False,
        )

    out_lines = len(final_text.splitlines())
    return CondenseResult(
        text=final_text,
        raw_bytes=raw_bytes,
        out_bytes=out_bytes,
        raw_lines=raw_lines,
        out_lines=out_lines,
        omitted_lines=omitted,
        est_tokens_saved=est_saved,
        strategy=strategy,
        condensed=True,
    )
