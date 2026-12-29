"""Post-Compact Continuity Bundle builder for FrostByte MITM.

When Antigravity IDE runs ``/compact``, it drops the entire conversation tail and
starts the next turn with only a short ``<CONTEXT_SUMMARY>`` (~10k total tokens
including system prompt + tools). That causes immediate working-memory amnesia and
forces 2-4 extra discovery turns.

This module builds a deterministic, byte-stable, secret-safe
``[FROSTBYTE_CONTINUITY_BUNDLE]`` (~13-15k tokens by default, bringing total
post-compact prompt to ~23-25k tokens) that is pinned once into
``native_cp_pins.json`` on the first turn after ``/compact`` so every subsequent
turn gets a 100% KV prefix cache hit.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

CONTINUITY_BUNDLE_MARKER = "[FROSTBYTE_CONTINUITY_BUNDLE"
CONTINUITY_BUNDLE_END_MARKER = "[/FROSTBYTE_CONTINUITY_BUNDLE]"
_CONTINUITY_BUNDLE_HEADER_RE = re.compile(
    r"(?m)^\[FROSTBYTE_CONTINUITY_BUNDLE\s+digest=[0-9a-fA-F]{6,}\s+chars=\d+\]\s*$"
)


def has_injected_continuity_bundle(text: str) -> bool:
    """Return True only when ``text`` contains an actual rendered Continuity Bundle header."""
    return find_injected_continuity_bundle_pos(text) >= 0


def find_injected_continuity_bundle_span(text: str) -> tuple[int, int] | None:
    """Return ``(start, end)`` of a complete injected Continuity Bundle outside summary/fences."""
    from frostbyte.native_summary import find_native_block_span

    return find_native_block_span(text, _CONTINUITY_BUNDLE_HEADER_RE, CONTINUITY_BUNDLE_END_MARKER)


def find_injected_continuity_bundle_pos(text: str) -> int:
    """Find a complete injected block outside summary text and code fences."""
    span = find_injected_continuity_bundle_span(text)
    return span[0] if span is not None else -1

DEFAULT_POST_COMPACT_BUNDLE_MAX_CHARS = 10_000
DEFAULT_POST_COMPACT_TAIL_TURNS = 3

_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL | re.IGNORECASE)
_STRIP_WRAPPER_RES = (
    re.compile(r"The following is a <SYSTEM_MESSAGE> not actually sent by the user\.[^\n]*", re.IGNORECASE),
    re.compile(r"<CONTEXT_SUMMARY>.*?</CONTEXT_SUMMARY>", re.DOTALL | re.IGNORECASE),
    re.compile(r"\[FROSTBYTE_EPOCH_MEMORY[^\]]*\].*?\[/FROSTBYTE_EPOCH_MEMORY\]", re.DOTALL),
    re.compile(r"\[FROSTBYTE_CONTINUITY_BUNDLE[^\]]*\].*?\[/FROSTBYTE_CONTINUITY_BUNDLE\]", re.DOTALL),
    re.compile(r"\[FROSTBYTE_PROMPT_IMPROVE\].*?\[/FROSTBYTE_PROMPT_IMPROVE\]", re.DOTALL),
    re.compile(r"\[FROSTBYTE_TACTICAL_BRIEFING[^\]]*\].*?\[/FROSTBYTE_TACTICAL_BRIEFING\]", re.DOTALL),
    re.compile(r"\[FrostByte\s+(?:Live\s+Git\s+State|Mini-Team)[^\]]*\][^\n]*", re.IGNORECASE),
    re.compile(r"<SYSTEM_MESSAGE>.*?</SYSTEM_MESSAGE>", re.DOTALL | re.IGNORECASE),
    re.compile(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", re.DOTALL | re.IGNORECASE),
)
_SECRET_LINE_RE = re.compile(
    r"(?i)(?:-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|"
    r"\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token|private[_-]?key|password|passwd|client[_-]?secret)\b\s*[:=]\s*['\"]?[^\s'\"]{8,}|"
    r"\bBearer\s+[A-Za-z0-9._\-]{16,}|"
    r"\b(?:sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z\-_]{25,}))"
)

_SOURCE_ID_RE = re.compile(r"(?:source_id\s*=\s*|source\s+#)(\d+)", re.IGNORECASE)

_IGNORED_DIFF_SUFFIXES = (
    ".lock",
    ".min.js",
    ".min.css",
    ".map",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".pdf",
    ".zip",
    ".bin",
    ".exe",
    ".dll",
    ".so",
    ".pyc",
)
_IGNORED_DIFF_NAMES = {
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "Cargo.lock",
    "poetry.lock",
    "uv.lock",
}


def redact_secrets(text: str) -> str:
    """Redact obvious secret/credential lines before persisting or injecting."""
    if not text:
        return ""
    out_lines: list[str] = []
    in_pem = False
    for ln in text.splitlines():
        if "-----BEGIN " in ln and "PRIVATE KEY-----" in ln:
            in_pem = True
            out_lines.append("[REDACTED_PRIVATE_KEY]")
            continue
        if in_pem:
            if "-----END " in ln and "PRIVATE KEY-----" in ln:
                in_pem = False
            continue
        if _SECRET_LINE_RE.search(ln):
            out_lines.append("[REDACTED_SECRET_LINE]")
        else:
            out_lines.append(ln)
    return "\n".join(out_lines)


def _trim_lines_head_tail(text: str, max_chars: int) -> str:
    """Trim text cleanly on line boundaries keeping both head and tail."""
    s = text.strip()
    if len(s) <= max_chars:
        return s
    if max_chars <= 80:
        return s[: max(0, max_chars - 3)] + "..."
    lines = s.splitlines()
    if len(lines) <= 2:
        half = max(20, (max_chars - 16) // 2)
        return s[:half].rstrip() + "\n... [trimmed] ...\n" + s[-half:].lstrip()
    head_budget = int(max_chars * 0.62)
    tail_budget = max_chars - head_budget - 32
    head: list[str] = []
    used = 0
    for ln in lines:
        add = len(ln) + 1
        if used + add > head_budget and head:
            break
        head.append(ln)
        used += add
    tail: list[str] = []
    t_used = 0
    for ln in reversed(lines[len(head) :]):
        add = len(ln) + 1
        if t_used + add > tail_budget and tail:
            break
        tail.append(ln)
        t_used += add
    tail.reverse()
    omitted = max(0, len(lines) - len(head) - len(tail))
    if omitted == 0:
        return "\n".join(lines)[:max_chars]
    marker = f"... [{omitted} line(s) omitted] ..."
    return "\n".join([*head, marker, *tail])


def _clean_user_text(raw: str) -> str:
    if not raw:
        return ""
    m = _USER_REQ_RE.search(raw)
    if m:
        cleaned = m.group(1).strip()
    else:
        cleaned = raw
        for rx in _STRIP_WRAPPER_RES:
            cleaned = rx.sub("", cleaned)
        cleaned = cleaned.strip()
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if not cleaned:
        return ""
    low = cleaned.lower()
    if low in {"/compact", "compact", "the following is a"}:
        return ""
    if low.startswith("the following is a summary of the conversation history"):
        return ""
    return redact_secrets(cleaned)


def _clean_model_text(raw: str) -> str:
    if not raw:
        return ""
    cleaned = raw
    for rx in _STRIP_WRAPPER_RES:
        cleaned = rx.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return redact_secrets(cleaned)


def _summarize_fc(fc: dict[str, Any]) -> str:
    name = str(fc.get("name") or "tool")
    args = fc.get("args")
    if not isinstance(args, dict) or not args:
        return f"CALL {name}()"
    # Unwrap MCP wrapper call_mcp_tool(ServerName, ToolName, Arguments)
    if name == "call_mcp_tool" and isinstance(args.get("ToolName"), str):
        name = str(args["ToolName"])
        inner = args.get("Arguments")
        if isinstance(inner, dict):
            args = inner
    highlights: list[str] = []
    for k in ("path", "file", "command", "CommandLine", "url", "symbol", "query", "verify"):
        v = args.get(k)
        if isinstance(v, str) and v.strip():
            s = v.strip().replace("\n", " ")
            if len(s) > 120:
                s = s[:117] + "..."
            highlights.append(f"{k}={s}")
    if "edits" in args and isinstance(args["edits"], list):
        paths = []
        for e in args["edits"][:8]:
            if isinstance(e, dict) and isinstance(e.get("path"), str):
                p = e["path"]
                if p not in paths:
                    paths.append(p)
        if paths:
            highlights.append(f"edits=[{', '.join(paths)}]")
    if "requests" in args and isinstance(args["requests"], list):
        paths = []
        for r in args["requests"][:8]:
            if isinstance(r, dict):
                p = r.get("path") or r.get("symbol") or r.get("source_id")
                if p is not None:
                    s = str(p)
                    if s not in paths:
                        paths.append(s)
        if paths:
            highlights.append(f"requests=[{', '.join(paths)}]")
    if "queries" in args and isinstance(args["queries"], list):
        q_items = []
        for q in args["queries"][:4]:
            if isinstance(q, str):
                q_items.append(q[:50])
            elif isinstance(q, dict):
                q_items.append(str(q.get("pattern") or "")[:50])
        if q_items:
            highlights.append(f"queries={q_items}")
    if not highlights:
        compact = json.dumps(args, ensure_ascii=False, separators=(",", ":"))
        if len(compact) > 140:
            compact = compact[:137] + "..."
        return f"CALL {name}({compact})"
    return f"CALL {name}({', '.join(highlights)})"


def _extract_fr_text(fr: dict[str, Any]) -> tuple[str, str]:
    name = str(fr.get("name") or "tool")
    resp = fr.get("response")
    if isinstance(resp, dict):
        for k in ("output", "result", "content", "stdout", "text", "error"):
            v = resp.get(k)
            if isinstance(v, str) and v.strip():
                return name, v
        return name, json.dumps(resp, ensure_ascii=False, separators=(",", ":"))
    if isinstance(resp, str):
        return name, resp
    return name, ""


def _summarize_fr(fr: dict[str, Any], *, max_chars: int = 900) -> str:
    name, raw = _extract_fr_text(fr)
    if not raw.strip():
        return ""
    cleaned = redact_secrets(raw)
    # Keep slightly more detail for errors, tests, or edit verification outputs
    low = cleaned.lower()
    is_high_signal = any(
        tok in low
        for tok in (
            "failed",
            "error",
            "traceback",
            "exception",
            "passed",
            "assertionerror",
            "applied ",
            "syntaxerror",
            "rejected",
        )
    )
    eff_cap = max_chars + 500 if is_high_signal else max_chars
    src_ids = sorted(set(_SOURCE_ID_RE.findall(cleaned)))
    body = _trim_lines_head_tail(cleaned, eff_cap)
    ptr = f" [indexed_sources={','.join('#' + s for s in src_ids[:4])}]" if src_ids else ""
    return f"RESULT {name}{ptr}:\n{body}"


def extract_touched_files_from_contents(contents: list[Any], *, max_files: int = 16) -> list[str]:
    """Extract recently edited/read file paths in recency order (newest first)."""
    seen: list[str] = []

    def _add(p: Any) -> None:
        if not isinstance(p, str):
            return
        s = p.strip().replace("\\", "/")
        if not s or len(s) > 220 or "\n" in s:
            return
        if s not in seen:
            seen.append(s)

    for msg in reversed(contents or []):
        if not isinstance(msg, dict):
            continue
        parts = msg.get("parts")
        if not isinstance(parts, list):
            continue
        for p in reversed(parts):
            if not isinstance(p, dict):
                continue
            fc = p.get("functionCall")
            if not isinstance(fc, dict):
                continue
            args = fc.get("args")
            if not isinstance(args, dict):
                continue
            if fc.get("name") == "call_mcp_tool" and isinstance(args.get("Arguments"), dict):
                args = args["Arguments"]
            for k in ("path", "file", "TargetFile", "AbsolutePath"):
                _add(args.get(k))
            for list_k in ("edits", "requests"):
                items = args.get(list_k)
                if isinstance(items, list):
                    for it in items:
                        if isinstance(it, dict):
                            _add(it.get("path"))
            if len(seen) >= max_files:
                return seen[:max_files]
    return seen[:max_files]


def extract_recent_working_tail(
    contents: list[Any],
    *,
    max_turns: int = DEFAULT_POST_COMPACT_TAIL_TURNS,
    max_chars: int = 30_800,
) -> str:
    """Extract the last ``max_turns`` clean conversational turns within ``max_chars``.

    Strips thoughts, base64 images, synthetic wrapper blocks, and oversized raw
    tool dumps while preserving recent user instructions, assistant replies,
    tool actions, and key error/test results.
    """
    if not isinstance(contents, list) or not contents or max_chars < 400:
        return ""

    turns: list[list[str]] = []
    current_turn: list[str] = []

    for msg in contents:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip().lower()
        parts = msg.get("parts")
        if not isinstance(parts, list):
            continue

        user_texts: list[str] = []
        model_texts: list[str] = []
        tool_lines: list[str] = []
        has_image = False

        for p in parts:
            if not isinstance(p, dict):
                continue
            if p.get("thought") is True:
                continue
            if "inlineData" in p or "fileData" in p:
                has_image = True
                continue
            txt = p.get("text")
            if isinstance(txt, str) and txt.strip():
                if role == "user":
                    cleaned = _clean_user_text(txt)
                    if cleaned:
                        user_texts.append(cleaned)
                else:
                    cleaned = _clean_model_text(txt)
                    if cleaned:
                        model_texts.append(cleaned)
            fc = p.get("functionCall")
            if isinstance(fc, dict):
                tool_lines.append(_summarize_fc(fc))
            fr = p.get("functionResponse")
            if isinstance(fr, dict):
                fr_sum = _summarize_fr(fr)
                if fr_sum:
                    tool_lines.append(fr_sum)

        if role == "user" and user_texts:
            if current_turn:
                turns.append(current_turn)
                current_turn = []
            u_joined = _trim_lines_head_tail("\n".join(user_texts), 2800)
            img_note = " [image attached]" if has_image else ""
            current_turn.append(f"USER{img_note}:\n{u_joined}")
            for tl in tool_lines:
                current_turn.append(tl)
        else:
            if not current_turn and (model_texts or tool_lines):
                current_turn = []
            if model_texts:
                m_joined = _trim_lines_head_tail("\n".join(model_texts), 3600)
                current_turn.append(f"ASSISTANT:\n{m_joined}")
            for tl in tool_lines:
                current_turn.append(tl)

    if current_turn:
        turns.append(current_turn)

    if not turns:
        return ""

    # Take up to max_turns newest turns, packing newest-first within max_chars
    eff_turns = max(1, min(12, int(max_turns)))
    candidates = turns[-eff_turns:]
    selected_rev: list[str] = []
    used = 0
    total = len(candidates)

    for offset, turn_items in enumerate(reversed(candidates)):
        turn_label = f"--- TURN -{offset + 1} ---"
        per_turn_cap = max(1800, max_chars // max(1, min(total, 3))) if offset < 2 else max(1200, max_chars // eff_turns)
        raw_block = "\n".join(turn_items)
        if len(raw_block) > per_turn_cap:
            raw_block = _trim_lines_head_tail(raw_block, per_turn_cap)
        formatted = f"{turn_label}\n{raw_block}"
        remaining = max_chars - used
        if len(formatted) + 2 > remaining:
            if not selected_rev and remaining >= 400:
                formatted = f"{turn_label}\n{_trim_lines_head_tail(raw_block, remaining - len(turn_label) - 10)}"
                selected_rev.append(formatted)
                used += len(formatted) + 2
            break
        selected_rev.append(formatted)
        used += len(formatted) + 2

    if not selected_rev:
        return ""
    selected_rev.reverse()
    return "\n\n".join(selected_rev)


def _is_ignored_diff_path(path_str: str) -> bool:
    norm = path_str.strip().replace("\\", "/")
    base = norm.rsplit("/", 1)[-1]
    if base in _IGNORED_DIFF_NAMES:
        return True
    low = norm.lower()
    return any(low.endswith(sfx) for sfx in _IGNORED_DIFF_SUFFIXES)


def _run_git_capture(cwd: Path, args: list[str], *, timeout: float = 2.0) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            return ""
        return proc.stdout or ""
    except Exception:
        return ""


def capture_working_set_snapshot(
    workspace_cwd: str,
    *,
    touched_files: list[str] | None = None,
    max_chars: int = 11_200,
) -> str:
    """Capture compact working-tree git diff or skeleton of recently touched files."""
    if max_chars < 400 or not workspace_cwd:
        return ""
    root = Path(workspace_cwd)
    if not root.exists() or not root.is_dir():
        return ""

    sections: list[str] = []
    used = 0

    status_out = _run_git_capture(root, ["status", "--short", "--branch", "--untracked-files=normal"])
    if status_out.strip():
        status_lines = [ln for ln in status_out.splitlines() if ln.strip()][:25]
        if len(status_lines) == 1 and status_lines[0].startswith("## "):
            status_lines.append("(working tree clean)")
        stat_block = "GIT STATUS:\n" + "\n".join(status_lines)
        stat_block = _trim_lines_head_tail(stat_block, min(1400, max_chars // 4))
        sections.append(stat_block)
        used += len(stat_block) + 2

    recent_commits = _run_git_capture(root, ["log", "-n", "3", "--oneline", "--decorate"])
    if recent_commits.strip() and used < max_chars - 500:
        safe_log = redact_secrets(recent_commits.strip())
        log_block = "GIT HEAD (LIVE AT COMPACT):\n" + _trim_lines_head_tail(
            safe_log, min(600, max_chars // 6)
        )
        sections.append(log_block)
        used += len(log_block) + 2
    diff_stat = _run_git_capture(root, ["diff", "--stat"])
    if diff_stat.strip() and used < max_chars - 500:
        ds_block = "GIT DIFF STAT:\n" + _trim_lines_head_tail(diff_stat.strip(), min(1400, max_chars // 4))
        sections.append(ds_block)
        used += len(ds_block) + 2

    staged_stat = _run_git_capture(root, ["diff", "--cached", "--stat"])
    if staged_stat.strip() and used < max_chars - 500:
        ss_block = "GIT STAGED DIFF STAT:\n" + _trim_lines_head_tail(staged_stat.strip(), min(1400, max_chars // 4))
        sections.append(ss_block)
        used += len(ss_block) + 2

    # Collect unstaged & staged tracked files for focused unified diff hunks
    changed_names_raw = _run_git_capture(root, ["diff", "--name-only"])
    changed_files = [
        ln.strip()
        for ln in changed_names_raw.splitlines()
        if ln.strip() and not _is_ignored_diff_path(ln.strip())
    ]
    staged_names_raw = _run_git_capture(root, ["diff", "--cached", "--name-only"])
    staged_files = [
        ln.strip()
        for ln in staged_names_raw.splitlines()
        if ln.strip() and not _is_ignored_diff_path(ln.strip())
    ]

    # Prioritize files recently touched in the conversation
    touched_norm = [f.replace("\\", "/").lstrip("./") for f in (touched_files or [])]
    if touched_norm:
        def _rank(p: str) -> tuple[int, str]:
            pn = p.replace("\\", "/").lstrip("./")
            for idx, t in enumerate(touched_norm):
                if pn == t or t.endswith("/" + pn) or pn.endswith("/" + t):
                    return (idx, pn)
            return (999, pn)

        if changed_files:
            changed_files.sort(key=_rank)
        if staged_files:
            staged_files.sort(key=_rank)

    def _collect_diff_hunks(files: list[str], *, cached: bool, budget: int) -> list[str]:
        parts: list[str] = []
        sub_used = 0
        git_args_base = ["diff", "--cached", "-U2", "--no-color", "--"] if cached else ["diff", "-U2", "--no-color", "--"]
        for rel in files[:6]:
            if sub_used >= budget - 200:
                break
            raw_diff = _run_git_capture(root, [*git_args_base, rel])
            if not raw_diff.strip():
                continue
            safe_diff = redact_secrets(raw_diff.strip())
            per_file_cap = min(max(900, budget // min(len(files[:6]), 4)), budget - sub_used)
            if len(safe_diff) > per_file_cap:
                safe_diff = _trim_lines_head_tail(safe_diff, per_file_cap)
            parts.append(safe_diff)
            sub_used += len(safe_diff) + 2
        return parts

    if (staged_files or changed_files) and used < max_chars - 600:
        total_diff_budget = min(2400, max_chars - used - 32)
        if staged_files:
            staged_budget = (total_diff_budget // 2) if changed_files else total_diff_budget
            staged_parts = _collect_diff_hunks(staged_files, cached=True, budget=staged_budget)
            if staged_parts:
                sblock = "ACTIVE STAGED DIFFS (READY TO COMMIT):\n" + "\n\n".join(staged_parts)
                sections.append(sblock)
                used += len(sblock) + 2
        if changed_files and used < max_chars - 600:
            unstaged_budget = min(2400, max_chars - used - 32)
            diff_parts = _collect_diff_hunks(changed_files, cached=False, budget=unstaged_budget)
            if diff_parts:
                block = "ACTIVE WORKING DIFFS (UNCOMMITTED):\n" + "\n\n".join(diff_parts)
                sections.append(block)
                used += len(block) + 2

    # Fallback when working tree has no tracked diffs (staged or unstaged): compact skeletons of recently touched files
    if not changed_files and not staged_files and touched_files and used < max_chars - 600:
        try:
            from frostbyte.skeleton import format_skeleton
        except Exception:
            format_skeleton = None  # type: ignore[assignment]
        if format_skeleton is not None:
            skel_budget = max_chars - used - 32
            skel_parts: list[str] = []
            skel_used = 0
            for raw_p in touched_files[:4]:
                if skel_used >= skel_budget - 250:
                    break
                p = Path(raw_p)
                if not p.is_absolute():
                    p = root / raw_p
                try:
                    resolved = p.resolve()
                    if not resolved.is_file() or resolved.stat().st_size > 256_000:
                        continue
                    # Stay inside workspace root
                    try:
                        rel_display = str(resolved.relative_to(root.resolve())).replace("\\", "/")
                    except ValueError:
                        continue
                    if _is_ignored_diff_path(rel_display):
                        continue
                    per_cap = min(2200, skel_budget - skel_used)
                    rc, skel, _raw_b, _out_b = format_skeleton(
                        resolved,
                        max_bytes=per_cap,
                        display_path=rel_display,
                    )
                    if rc != 0 or not skel or not skel.strip():
                        continue
                    safe_skel = redact_secrets(skel.strip())
                    if len(safe_skel) > per_cap:
                        safe_skel = _trim_lines_head_tail(safe_skel, per_cap)
                    skel_parts.append(f"### {rel_display} (skeleton)\n{safe_skel}")
                    skel_used += len(skel_parts[-1]) + 2
                except Exception:
                    continue
            if skel_parts:
                sections.append("ACTIVE FILE SKELETONS:\n" + "\n\n".join(skel_parts))

    return "\n\n".join(sections).strip()


def build_continuity_bundle(
    *,
    tail_text: str = "",
    working_set_text: str = "",
    ground_truth_text: str = "",
    resume_journal_text: str = "",
    max_chars: int = DEFAULT_POST_COMPACT_BUNDLE_MAX_CHARS,
) -> str:
    """Assemble a deterministic, byte-stable ``[FROSTBYTE_CONTINUITY_BUNDLE]``."""
    budget = max(2000, int(max_chars))
    sections: list[tuple[str, str]] = []
    if ground_truth_text and ground_truth_text.strip():
        sections.append(("VERIFIED GROUND TRUTH", ground_truth_text.strip()))
    if resume_journal_text and resume_journal_text.strip():
        sections.append(("SESSION EVENT JOURNAL", resume_journal_text.strip()))
    if working_set_text and working_set_text.strip():
        sections.append(("ACTIVE WORKING SET", working_set_text.strip()))
    if tail_text and tail_text.strip():
        sections.append(("RECENT WORKING TAIL (PRE-COMPACT)", tail_text.strip()))

    if not sections:
        return ""

    # Allocate strict sub-budgets in priority order so tail + working set fit cleanly
    rendered_parts: list[str] = []
    used = 120  # header + footer reserve

    # Small high-priority anchors first, then compact working set, then working tail gets remainder
    small_caps = {
        "VERIFIED GROUND TRUTH": min(3600, max(1800, int(budget * 0.25))),
        "SESSION EVENT JOURNAL": min(3200, max(1400, int(budget * 0.20))),
        "ACTIVE WORKING SET": min(3600, max(1200, int(budget * 0.24))),
    }

    for title, body in sections:
        remaining = budget - used - len(title) - 16
        if remaining < 250:
            continue
        cap = min(remaining, small_caps[title]) if title in small_caps else remaining
        clipped = _trim_lines_head_tail(body, cap) if len(body) > cap else body
        block = f"## {title}\n{clipped}"
        rendered_parts.append(block)
        used += len(block) + 2

    if not rendered_parts:
        return ""

    from frostbyte.native_summary import escape_native_footer_lines

    body_joined = escape_native_footer_lines("\n\n".join(rendered_parts), CONTINUITY_BUNDLE_END_MARKER)
    digest = hashlib.sha256(body_joined.encode("utf-8", errors="replace")).hexdigest()[:16]
    header = f"{CONTINUITY_BUNDLE_MARKER} digest={digest} chars={len(body_joined)}]"
    return f"{header}\n{body_joined}\n{CONTINUITY_BUNDLE_END_MARKER}"


def _reconcile_ground_truth_with_git_status(ground_truth_text: str, workspace_cwd: str) -> str:
    """Strip or filter stale WRITES_SINCE_LAST_COMMIT entries when live git status proves files are clean."""
    if not ground_truth_text or "WRITES_SINCE_LAST_COMMIT" not in ground_truth_text or not workspace_cwd:
        return ground_truth_text
    root = Path(workspace_cwd)
    if not root.exists() or not root.is_dir():
        return ground_truth_text
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=normal"],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
            check=False,
        )
        if proc.returncode != 0:
            return ground_truth_text
    except Exception:
        return ground_truth_text

    dirty_norm: set[str] = set()
    for ln in (proc.stdout or "").splitlines():
        if len(ln) >= 4:
            rel = ln[3:].strip().strip('"')
            if " -> " in rel:
                rel = rel.split(" -> ", 1)[-1].strip().strip('"')
            if rel:
                dirty_norm.add(rel.replace("\\", "/").lower())

    out_lines: list[str] = []
    in_uncommitted = False
    header_line = ""
    kept_items: list[str] = []
    for ln in ground_truth_text.splitlines():
        if ln.startswith("WRITES_SINCE_LAST_COMMIT"):
            in_uncommitted = True
            header_line = ln
            kept_items = []
            continue
        if in_uncommitted:
            if ln.startswith("  - [UNCOMMITTED] "):
                raw_p = ln[len("  - [UNCOMMITTED] "):].strip().replace("\\", "/").lower()
                if dirty_norm and any(raw_p == d or raw_p.endswith("/" + d) or d.endswith("/" + raw_p) for d in dirty_norm):
                    kept_items.append(ln)
                continue
            if kept_items:
                out_lines.append(header_line)
                out_lines.extend(kept_items)
            in_uncommitted = False
        out_lines.append(ln)
    if in_uncommitted and kept_items:
        out_lines.append(header_line)
        out_lines.extend(kept_items)
    return "\n".join(out_lines)


def capture_continuity_snapshot(
    contents: list[Any],
    *,
    workspace_cwd: str = "",
    ground_truth_text: str = "",
    resume_journal_text: str = "",
    max_turns: int = DEFAULT_POST_COMPACT_TAIL_TURNS,
    max_chars: int = DEFAULT_POST_COMPACT_BUNDLE_MAX_CHARS,
) -> dict[str, Any]:
    """Capture a compact, JSON-serializable pre-compaction continuity snapshot."""
    eff_budget = max(2000, int(max_chars))
    tail_budget = max(1200, int(eff_budget * 0.60))
    ws_budget = max(800, int(eff_budget * 0.24))

    reconciled_gt = _reconcile_ground_truth_with_git_status(ground_truth_text, workspace_cwd)
    touched = extract_touched_files_from_contents(contents)
    tail_text = extract_recent_working_tail(
        contents,
        max_turns=max_turns,
        max_chars=tail_budget,
    )
    working_set_text = capture_working_set_snapshot(
        workspace_cwd,
        touched_files=touched,
        max_chars=ws_budget,
    )
    bundle = build_continuity_bundle(
        tail_text=tail_text,
        working_set_text=working_set_text,
        ground_truth_text=reconciled_gt,
        resume_journal_text=resume_journal_text,
        max_chars=eff_budget,
    )
    return {
        "workspace_cwd": str(workspace_cwd or "").strip().lower().replace("\\", "/").rstrip("/"),
        "touched_files": touched,
        "bundle": bundle,
        "chars": len(bundle),
        "tail_chars": len(tail_text),
        "working_set_chars": len(working_set_text),
        "ground_truth_chars": len(reconciled_gt or ""),
        "journal_chars": len(resume_journal_text or ""),
    }


def is_native_compaction_summary_msg(msg: Any) -> bool:
    """Return True if ``msg`` is an Antigravity native post-compaction summary turn."""
    if not isinstance(msg, dict):
        return False
    parts = msg.get("parts")
    if not isinstance(parts, list):
        return False
    for p in parts:
        if not isinstance(p, dict) or p.get("thought") is True:
            continue
        txt = p.get("text")
        if not isinstance(txt, str) or not txt:
            continue
        low = txt.lower()
        if (
            "# resuming from a compaction" in low
            or "this summary was generated at " in low
            or "summary of the conversation history that has been truncated" in low
        ):
            return True
    return False


_JSON_LOCK_GUARD = threading.Lock()
_JSON_THREAD_LOCKS: dict[str, threading.Lock] = {}


def is_valid_pin_key(key: Any) -> bool:
    return isinstance(key, str) and key.startswith(("v2:", "v3:"))


def build_post_compact_pin_id(
    *,
    cwd_norm: str,
    orig_text: str,
    fb_sid: str = "",
    truth_key: str = "",
) -> str:
    """Build a session- and workspace-bound v3 pin key so identical summaries never leak across tabs."""
    req_sid = str(fb_sid or "").strip()
    req_tk = str(truth_key or "").strip()
    if not cwd_norm or (not req_sid and (
        not req_tk or req_tk in {"default", "anon"} or "msg0:" in req_tk
    )):
        return ""
    scope = f"sid:{req_sid}" if req_sid else f"tk:{req_tk}"
    pin_seed = json.dumps(["workspace-pin-v3", cwd_norm, scope, orig_text], ensure_ascii=False)
    return "v3:" + hashlib.sha256(pin_seed.encode("utf-8", errors="replace")).hexdigest()[:24]


@contextlib.contextmanager
def _locked_json_store(path: Path, timeout: float = 5.0):
    """Serialize read-merge-write on ``path`` across both threads and OS processes."""
    key = str(path.resolve())
    with _JSON_LOCK_GUARD:
        tlock = _JSON_THREAD_LOCKS.setdefault(key, threading.Lock())
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with tlock:
        fh = None
        locked = False
        try:
            fh = open(lock_path, "a+b")
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"0")
                fh.flush()
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fh.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out acquiring lock for {path}")
                    time.sleep(0.01)
            yield
        finally:
            if fh is not None:
                if locked:
                    try:
                        fh.seek(0)
                        if os.name == "nt":
                            import msvcrt

                            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl

                            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
                try:
                    fh.close()
                except OSError:
                    pass


def merge_save_json_dict(
    path: Path,
    updates: dict[str, Any],
    *,
    is_valid_entry: Callable[[Any, Any], bool],
    max_items: int,
) -> tuple[dict[str, Any], float]:
    """Cross-process locked read-merge-write for small JSON dict stores (pins / snapshots)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _locked_json_store(path):
        merged: dict[str, Any] = {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if is_valid_entry(k, v):
                        merged[str(k)] = v
        except Exception:
            pass
        for k, v in updates.items():
            if is_valid_entry(k, v):
                merged[str(k)] = v
        if len(merged) > max_items:
            keys = list(merged.keys())[-max_items:]
            merged = {k: merged[k] for k in keys}
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(merged, ensure_ascii=False), encoding="utf-8")
        try:
            for attempt in range(4):
                try:
                    tmp.replace(path)
                    break
                except PermissionError:
                    if attempt == 3:
                        raise
                    time.sleep(0.01 * (attempt + 1))
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        mtime = float(path.stat().st_mtime)
        return merged, mtime


def _is_valid_pin_entry(k: Any, v: Any) -> bool:
    return is_valid_pin_key(k) and isinstance(v, str) and bool(v.strip())


def _is_valid_snap_entry(k: Any, v: Any) -> bool:
    return isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("bundle"), str) and bool(v["bundle"].strip())


def _stat_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000))), int(st.st_size))
    except OSError:
        return None


class PostCompactContinuityStore:
    """Shared workspace-isolated Post-Compact Continuity & Epoch Memory coordinator.

    Uses the exact same ``continuity_snapshots.json``, ``native_cp_pins.json`` (v2
    workspace-scoped pins), and ``ContextStore`` Epoch Memory schema as
    ``MitmPipeline``, with mtime-aware reloads and atomic writes so native Gemini
    and BYOM pipelines share continuity cleanly without clobbering each other.
    """

    def __init__(self, mitm_dir: Path) -> None:
        from collections import OrderedDict

        self.mitm_dir = Path(mitm_dir)
        self._pins_path = self.mitm_dir / "native_cp_pins.json"
        self._snaps_path = self.mitm_dir / "continuity_snapshots.json"
        self._pins_mtime: float = -1.0
        self._snaps_mtime: float = -1.0
        self._pins: dict[str, str] = {}
        self._snaps: dict[str, dict[str, Any]] = {}
        self._last_main_contents: OrderedDict[str, tuple[list[Any], str, float]] = OrderedDict()

    @staticmethod
    def _norm_cwd(cwd: str) -> str:
        return str(cwd or "").strip().lower().replace("\\", "/").rstrip("/")

    @staticmethod
    def _ws_key(cwd_norm: str) -> str:
        return f"native_cp:ws:{hashlib.sha256(cwd_norm.encode('utf-8', errors='replace')).hexdigest()[:12]}"

    def _reload_pins(self) -> dict[str, str]:
        sig = _stat_sig(self._pins_path)
        if sig is None:
            return self._pins
        if sig == getattr(self, "_pins_sig", None):
            return self._pins
        try:
            raw = json.loads(self._pins_path.read_text(encoding="utf-8"))
        except Exception:
            return self._pins
        if isinstance(raw, dict):
            self._pins = {
                str(k): str(v)
                for k, v in list(raw.items())[-64:]
                if _is_valid_pin_entry(k, v)
            }
            self._pins_sig = sig
            self._pins_mtime = sig[0] / 1_000_000_000.0
        return self._pins

    def _save_pins(self, updates: dict[str, str] | None = None) -> None:
        try:
            src = updates if updates is not None else self._pins
            merged, mtime = merge_save_json_dict(
                self._pins_path,
                src,
                is_valid_entry=_is_valid_pin_entry,
                max_items=64,
            )
            self._pins = merged
            self._pins_mtime = mtime
            self._pins_sig = _stat_sig(self._pins_path)
        except Exception:
            pass

    def _reload_snaps(self) -> dict[str, dict[str, Any]]:
        sig = _stat_sig(self._snaps_path)
        if sig is None:
            return self._snaps
        if sig == getattr(self, "_snaps_sig", None):
            return self._snaps
        try:
            raw = json.loads(self._snaps_path.read_text(encoding="utf-8"))
        except Exception:
            return self._snaps
        if isinstance(raw, dict):
            self._snaps = {
                str(k): v
                for k, v in list(raw.items())[-16:]
                if _is_valid_snap_entry(k, v)
            }
            self._snaps_sig = sig
            self._snaps_mtime = sig[0] / 1_000_000_000.0
        return self._snaps

    def _save_snaps(self, updates: dict[str, dict[str, Any]] | None = None) -> None:
        try:
            src = updates if updates is not None else self._snaps
            merged, mtime = merge_save_json_dict(
                self._snaps_path,
                src,
                is_valid_entry=_is_valid_snap_entry,
                max_items=16,
            )
            self._snaps = merged
            self._snaps_mtime = mtime
            self._snaps_sig = _stat_sig(self._snaps_path)
        except Exception:
            pass

    def _split_candidate_keys(self, *, fb_sid: str, truth_key: str, cwd_norm: str) -> tuple[list[str], list[str]]:
        exact: list[str] = []
        if fb_sid:
            exact.append(f"native_cp:{fb_sid}")
        if truth_key:
            tk = f"native_cp:{truth_key}"
            if tk not in exact:
                exact.append(tk)
        ws: list[str] = []
        if cwd_norm:
            wk = self._ws_key(cwd_norm)
            if wk not in exact:
                ws.append(wk)
        return exact, ws

    def _candidate_keys(self, *, fb_sid: str, truth_key: str, cwd_norm: str) -> list[str]:
        exact, ws = self._split_candidate_keys(fb_sid=fb_sid, truth_key=truth_key, cwd_norm=cwd_norm)
        return exact + ws

    def record_main_contents(
        self,
        contents: list[Any],
        *,
        fb_sid: str,
        truth_key: str,
        request_cwd: str = "",
    ) -> None:
        if not contents or len(contents) < 2:
            return
        if len(contents) == 1 and is_native_compaction_summary_msg(contents[0]):
            return
        import time

        cwd_norm = self._norm_cwd(request_cwd)
        keys = self._candidate_keys(fb_sid=fb_sid, truth_key=truth_key, cwd_norm=cwd_norm)
        now = time.time()
        for k in keys:
            self._last_main_contents[k] = (contents, request_cwd or "", now)
            self._last_main_contents.move_to_end(k)
        while len(self._last_main_contents) > 16:
            self._last_main_contents.popitem(last=False)

    def capture_checkpoint(
        self,
        contents: list[Any],
        *,
        store: Any,
        fb_sid: str,
        truth_key: str,
        request_cwd: str = "",
        ground_truth_block: str = "",
        enabled: bool = True,
        max_chars: int = DEFAULT_POST_COMPACT_BUNDLE_MAX_CHARS,
        max_turns: int = DEFAULT_POST_COMPACT_TAIL_TURNS,
    ) -> dict[str, int]:
        """Capture deterministic Epoch Memory + Continuity Bundle before checkpoint slimming."""
        import time
        from frostbyte.epoch_memory import (
            extract_memory_from_contents,
            has_meaningful_memory,
            merge_epoch_memory,
        )

        stats = {"epoch_saved": 0, "bundle_chars": 0}
        if not contents:
            return stats
        source_slice = contents[:-1] if len(contents) > 1 else contents
        cwd_norm = self._norm_cwd(request_cwd)
        keys = self._candidate_keys(fb_sid=fb_sid, truth_key=truth_key, cwd_norm=cwd_norm)
        if not keys:
            return stats

        # 1. Epoch Memory -> ContextStore
        src_sid = str(fb_sid or "").strip()
        try:
            extracted = extract_memory_from_contents(source_slice)
            if has_meaningful_memory(extracted):
                if cwd_norm:
                    extracted["workspace_cwd"] = cwd_norm
                if src_sid:
                    extracted["source_sid"] = src_sid
                for k in keys:
                    existing = store.load_epoch_memory(k)
                    prev_mem = (existing or {}).get("memory") if isinstance(existing, dict) else None
                    merged = merge_epoch_memory(prev_mem, extracted)
                    if cwd_norm:
                        merged["workspace_cwd"] = cwd_norm
                    if src_sid:
                        merged["source_sid"] = src_sid
                    store.save_epoch_memory(k, merged)
                stats["epoch_saved"] = len(keys)
        except Exception:
            pass

        # 2. Continuity Bundle -> continuity_snapshots.json
        if not enabled or max_chars < 4000:
            return stats
        try:
            journal_text = ""
            try:
                journal_text = store.build_resume_state(fb_sid or "", max_bytes=2800)
            except Exception:
                journal_text = ""
            snap = capture_continuity_snapshot(
                source_slice,
                workspace_cwd=request_cwd,
                ground_truth_text=ground_truth_block,
                resume_journal_text=journal_text,
                max_turns=max_turns,
                max_chars=max_chars,
            )
            if snap.get("bundle"):
                snap["ts"] = time.time()
                if src_sid:
                    snap["source_sid"] = src_sid
                self._save_snaps({k: snap for k in keys})
                stats["bundle_chars"] = int(snap.get("chars") or 0)
        except Exception:
            pass
        return stats

    def apply_post_compact_injection(
        self,
        contents: list[Any],
        *,
        store: Any,
        fb_sid: str,
        truth_key: str,
        request_cwd: str = "",
        enabled: bool = True,
        max_chars: int = DEFAULT_POST_COMPACT_BUNDLE_MAX_CHARS,
        max_turns: int = DEFAULT_POST_COMPACT_TAIL_TURNS,
    ) -> tuple[bool, int, int]:
        """Inject byte-stable Epoch Memory + Continuity Bundle into a post-compact summary.

        Returns ``(injected, epoch_chars, continuity_chars)``.
        Fail-closed whenever workspace identity is missing or mismatches the snapshot.
        """
        import time
        from frostbyte.epoch_memory import (
            has_injected_epoch_memory,
            has_meaningful_memory,
            render_epoch_memory_block,
        )

        if not contents or not is_native_compaction_summary_msg(contents[0]):
            return False, 0, 0
        msg0 = contents[0]
        parts = msg0.get("parts")
        if not isinstance(parts, list):
            return False, 0, 0
        text_parts = [
            p for p in parts
            if isinstance(p, dict) and p.get("thought") is not True
            and isinstance(p.get("text"), str) and p["text"].strip()
        ]
        if not text_parts:
            return False, 0, 0
        target_part = text_parts[0]
        has_epoch = any(has_injected_epoch_memory(p["text"]) for p in text_parts)
        has_bundle = any(has_injected_continuity_bundle(p["text"]) for p in text_parts)
        if has_epoch and has_bundle:
            return False, 0, 0

        orig_text = target_part["text"]
        cur_cwd = self._norm_cwd(request_cwd)
        if not cur_cwd:
            return False, 0, 0

        pin_id = build_post_compact_pin_id(
            cwd_norm=cur_cwd,
            orig_text=orig_text,
            fb_sid=fb_sid,
            truth_key=truth_key,
        )
        if not pin_id:
            return False, 0, 0
        pins = self._reload_pins()
        pinned = pins.get(pin_id)
        if pinned:
            target_part["text"] = f"{orig_text.rstrip()}\n\n{pinned}"
            return True, 0, len(pinned)

        exact_keys, ws_keys = self._split_candidate_keys(
            fb_sid=fb_sid, truth_key=truth_key, cwd_norm=cur_cwd
        )
        exact_set = set(exact_keys)
        candidates = exact_keys + ws_keys
        req_sid = str(fb_sid or "").strip()

        def _sid_allowed(stored_sid: str, cand: str) -> bool:
            if cand in exact_set:
                return True
            s = str(stored_sid or "").strip()
            return bool(req_sid and s == req_sid)

        # 1. Resolve freshest workspace-matched Epoch Memory (block cross-tab source_sid mismatch)
        rec: dict[str, Any] | None = None
        best_rec_ts = -1.0
        for cand in candidates:
            loaded = store.load_epoch_memory(cand)
            if loaded is None or not has_meaningful_memory(loaded.get("memory")):
                continue
            mem_meta = loaded.get("memory") or {}
            rec_cwd = self._norm_cwd(mem_meta.get("workspace_cwd") or "")
            if rec_cwd != cur_cwd:
                continue
            if not _sid_allowed(str(mem_meta.get("source_sid") or ""), cand):
                continue
            cand_ts = float(loaded.get("updated_at") or 0.0)
            if rec is None or (cand_ts > best_rec_ts + 5.0):
                rec = loaded
                best_rec_ts = cand_ts

        epoch_block = ""
        if rec is not None and not has_epoch:
            mem_raw = rec.get("memory") or {}
            expanded = bool(enabled and max_chars >= 4000)
            compact_mem: dict[str, Any] = {
                "ideas": [
                    i for i in (mem_raw.get("ideas") or [])
                    if isinstance(i, dict) and i.get("status", "open") == "open"
                ][-(10 if expanded else 6):],
                "decisions": list(mem_raw.get("decisions") or [])[-(16 if expanded else 8):],
                "constraints": list(mem_raw.get("constraints") or [])[-(14 if expanded else 8):],
                "hashes": list(mem_raw.get("hashes") or [])[-(12 if expanded else 8):],
                "numbers": list(mem_raw.get("numbers") or [])[-(20 if expanded else 12):],
                "files": list(mem_raw.get("files") or [])[-(20 if expanded else 10):],
                "open_tasks": list(mem_raw.get("open_tasks") or [])[-(12 if expanded else 8):],
                "risks": list(mem_raw.get("risks") or [])[-(8 if expanded else 4):],
                "unverified": list(mem_raw.get("unverified") or [])[-(8 if expanded else 4):],
            }
            epoch_cap = (
                min(9000, max(4400, int(max_chars * 0.16)))
                if expanded
                else 4400
            )
            epoch_block = render_epoch_memory_block(
                compact_mem,
                revision=int(rec.get("revision") or 1),
                digest=str(rec.get("digest") or ""),
                max_chars=epoch_cap,
            )

        # 2. Resolve freshest workspace-matched Continuity Bundle (disk snapshot -> live main-turn fallback)
        continuity_block = ""
        if enabled and max_chars >= 4000 and not has_bundle:
            snaps = self._reload_snaps()
            best_bundle = ""
            best_ts = -1.0
            for cand in candidates:
                snap = snaps.get(cand)
                if not isinstance(snap, dict):
                    continue
                bundle = str(snap.get("bundle") or "").strip()
                if not bundle:
                    continue
                snap_cwd = self._norm_cwd(snap.get("workspace_cwd") or "")
                if snap_cwd != cur_cwd:
                    continue
                if not _sid_allowed(str(snap.get("source_sid") or ""), cand):
                    continue
                cand_ts = float(snap.get("ts") or 0.0)
                if not best_bundle or (cand_ts > best_ts + 5.0):
                    best_bundle = bundle
                    best_ts = cand_ts
            if best_bundle:
                continuity_block = best_bundle
            else:
                live_candidates = exact_keys + ([] if req_sid else ws_keys)
                for cand in live_candidates:
                    entry = self._last_main_contents.get(cand)
                    if entry is None:
                        continue
                    prev_contents, prev_cwd, prev_ts = entry
                    if (time.time() - prev_ts) > 1800.0:
                        continue
                    if self._norm_cwd(prev_cwd) != cur_cwd:
                        continue
                    journal_text = ""
                    try:
                        journal_text = store.build_resume_state(fb_sid or "", max_bytes=2800)
                    except Exception:
                        journal_text = ""
                    snap = capture_continuity_snapshot(
                        prev_contents,
                        workspace_cwd=prev_cwd,
                        resume_journal_text=journal_text,
                        max_turns=max_turns,
                        max_chars=max_chars,
                    )
                    if snap.get("bundle"):
                        continuity_block = str(snap["bundle"])
                        break

        combined_parts = [b for b in (epoch_block, continuity_block) if b]
        if not combined_parts:
            return False, 0, 0

        block = "\n\n".join(combined_parts)
        self._save_pins({pin_id: block})
        target_part["text"] = f"{orig_text.rstrip()}\n\n{block}"
        return True, len(epoch_block), len(continuity_block)
