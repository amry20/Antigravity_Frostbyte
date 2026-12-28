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

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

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

DEFAULT_POST_COMPACT_BUNDLE_MAX_CHARS = 56_000
DEFAULT_POST_COMPACT_TAIL_TURNS = 5

_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL | re.IGNORECASE)
_STRIP_WRAPPER_RES = (
    re.compile(r"The following is a <SYSTEM_MESSAGE> not actually sent by the user\.[^\n]*", re.IGNORECASE),
    re.compile(r"<CONTEXT_SUMMARY>.*?</CONTEXT_SUMMARY>", re.DOTALL | re.IGNORECASE),
    re.compile(r"\[FROSTBYTE_EPOCH_MEMORY[^\]]*\].*?\[/FROSTBYTE_EPOCH_MEMORY\]", re.DOTALL),
    re.compile(r"\[FROSTBYTE_CONTINUITY_BUNDLE[^\]]*\].*?\[/FROSTBYTE_CONTINUITY_BUNDLE\]", re.DOTALL),
    re.compile(r"\[FROSTBYTE_PROMPT_IMPROVE\].*?\[/FROSTBYTE_PROMPT_IMPROVE\]", re.DOTALL),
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

    status_out = _run_git_capture(root, ["status", "--short", "--untracked-files=normal"])
    if status_out.strip():
        status_lines = [ln for ln in status_out.splitlines() if ln.strip()][:25]
        stat_block = "GIT STATUS:\n" + "\n".join(status_lines)
        stat_block = _trim_lines_head_tail(stat_block, min(1400, max_chars // 4))
        sections.append(stat_block)
        used += len(stat_block) + 2

    diff_stat = _run_git_capture(root, ["diff", "--stat"])
    if diff_stat.strip() and used < max_chars - 500:
        ds_block = "GIT DIFF STAT:\n" + _trim_lines_head_tail(diff_stat.strip(), min(1400, max_chars // 4))
        sections.append(ds_block)
        used += len(ds_block) + 2

    # Collect modified tracked files for focused unified diff hunks
    changed_names_raw = _run_git_capture(root, ["diff", "--name-only"])
    changed_files = [
        ln.strip()
        for ln in changed_names_raw.splitlines()
        if ln.strip() and not _is_ignored_diff_path(ln.strip())
    ]

    # Prioritize files recently touched in the conversation
    touched_norm = [f.replace("\\", "/").lstrip("./") for f in (touched_files or [])]
    if changed_files and touched_norm:
        def _rank(p: str) -> tuple[int, str]:
            pn = p.replace("\\", "/").lstrip("./")
            for idx, t in enumerate(touched_norm):
                if pn == t or t.endswith("/" + pn) or pn.endswith("/" + t):
                    return (idx, pn)
            return (999, pn)

        changed_files.sort(key=_rank)

    if changed_files and used < max_chars - 600:
        diff_budget = max_chars - used - 32
        diff_parts: list[str] = []
        diff_used = 0
        for rel in changed_files[:6]:
            if diff_used >= diff_budget - 200:
                break
            raw_diff = _run_git_capture(root, ["diff", "-U2", "--no-color", "--", rel])
            if not raw_diff.strip():
                continue
            safe_diff = redact_secrets(raw_diff.strip())
            per_file_cap = min(max(900, diff_budget // min(len(changed_files[:6]), 4)), diff_budget - diff_used)
            if len(safe_diff) > per_file_cap:
                safe_diff = _trim_lines_head_tail(safe_diff, per_file_cap)
            diff_parts.append(safe_diff)
            diff_used += len(safe_diff) + 2
        if diff_parts:
            block = "ACTIVE WORKING DIFFS (UNCOMMITTED):\n" + "\n\n".join(diff_parts)
            sections.append(block)
            used += len(block) + 2

    # Fallback when working tree has no tracked diffs: compact skeletons of recently touched files
    if not changed_files and touched_files and used < max_chars - 600:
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

    # Small high-priority anchors first, then working set, then working tail gets remainder
    small_caps = {
        "VERIFIED GROUND TRUTH": min(3600, int(budget * 0.08)),
        "SESSION EVENT JOURNAL": min(3200, int(budget * 0.08)),
        "ACTIVE WORKING SET": min(14_000, int(budget * 0.24)),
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
        ground_truth_text=ground_truth_text,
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
        "ground_truth_chars": len(ground_truth_text or ""),
        "journal_chars": len(resume_journal_text or ""),
    }
