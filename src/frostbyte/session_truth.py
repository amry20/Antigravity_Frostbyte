"""FrostShield :: Truth Anchor — passive deterministic session ground-truth tracker.

Passively tracks verified file writes, read-only inspected files, recent user requests,
and command/test outcomes per MITM session without adding inline LLM latency or mutating
active conversation turns. Only injected on Antigravity native checkpoint requests.
"""

from __future__ import annotations

from collections import OrderedDict
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any

from .tool_policy import (
    EAGER_RESPONSE_TOOLS,
    FILE_READ_TOOLS,
    MCP_SHELL_EXEC_TOOLS,
    WRITE_TOOLS,
    unwrap_tool_call,
)

_GROUND_TRUTH_START = "<frostbyte_verified_ground_truth>"
_GROUND_TRUTH_END = "</frostbyte_verified_ground_truth>"

_SYS_TAG_BLOCK_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|SYSTEM_MESSAGE|CONTEXT_SUMMARY|environment_context|frostbyte_verified_ground_truth|frostbyte_resume)\b[^>]*>.*?</(?:ADDITIONAL_METADATA|SYSTEM_MESSAGE|CONTEXT_SUMMARY|environment_context|frostbyte_verified_ground_truth|frostbyte_resume)>",
    re.DOTALL | re.IGNORECASE,
)
_FROSTBYTE_BLOCK_RE = re.compile(
    r"\[FROSTBYTE_(?:EPOCH_MEMORY|CONTINUITY_BUNDLE|PROMPT_IMPROVE)[^\]]*\].*?\[/FROSTBYTE_(?:EPOCH_MEMORY|CONTINUITY_BUNDLE|PROMPT_IMPROVE)\]",
    re.DOTALL | re.IGNORECASE,
)
_SYS_BANNER_RE = re.compile(
    r"The following is a <SYSTEM_MESSAGE> not actually sent by the user\.[^\n]*",
    re.IGNORECASE,
)
_USER_REQ_TAG_RE = re.compile(r"</?USER_REQUEST>", re.IGNORECASE)
_TRUNCATED_SUMMARY_PREFIX = "The following is a summary of the conversation history"
_PASS_FAIL_RE = re.compile(
    r"\b\d+\s+(?:passed|failed|skipped|errors?|warnings?)\b|Command exited with code\s+-?\d+|exit\s+code\s*[:=]?\s*-?\d+",
    re.IGNORECASE,
)
_EXPLICIT_OK_EXIT_RE = re.compile(
    r"(?:Command exited with code\s+0\b|^exit\s+0(?:\s|·|$)|\bverify\s+exit\s*=\s*0\b|\bexit_code\s*[:=]\s*0\b)",
    re.IGNORECASE,
)
_EXPLICIT_ERR_EXIT_RE = re.compile(
    r"(?:Command exited with code\s+[1-9]\d*\b|^exit\s+[1-9]\d*(?:\s|·|$)|\bverify\s+exit\s*=\s*[1-9]\d*\b|\bexit_code\s*[:=]\s*[1-9]\d*\b)",
    re.IGNORECASE,
)
_ERROR_LINE_RE = re.compile(
    r"(?:AssertionError|Traceback|FAILED\b|ERROR\b|SyntaxError|ImportError|error:\s|exited with code\s+[1-9])",
    re.IGNORECASE,
)
_TEST_CMD_HINT_RE = re.compile(
    r"(?:\bpytest\b|\bunittest\b|\bvitest\b|\bjest\b|\bcargo\s+test\b|\bgo\s+test\b|\bdotnet\s+test\b|\bnpm\s+test\b|\bfb_diagnose\b)",
    re.IGNORECASE,
)
_EXTRA_WRITE_TOOLS = WRITE_TOOLS | frozenset({"apply_patch", "patch_file"})
_EXTRA_READ_TOOLS = FILE_READ_TOOLS | frozenset({"fb_read_slices"})
_EXTRA_CMD_TOOLS = EAGER_RESPONSE_TOOLS | MCP_SHELL_EXEC_TOOLS | frozenset({"bash", "shell"})


def _clean_user_prompt(text: str) -> str:
    if not text:
        return ""
    cleaned = _SYS_BANNER_RE.sub(" ", text)
    cleaned = _SYS_TAG_BLOCK_RE.sub(" ", cleaned)
    cleaned = _FROSTBYTE_BLOCK_RE.sub(" ", cleaned)
    cleaned = _USER_REQ_TAG_RE.sub(" ", cleaned)
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned or cleaned.startswith(_TRUNCATED_SUMMARY_PREFIX):
        return ""
    if cleaned.lower() in {"/compact", "compact"}:
        return ""
    if cleaned.startswith("[FROSTBYTE_") or cleaned.startswith("[frostbyte"):
        return ""
    return cleaned[:400]


def _extract_paths(eff_name: str, eff_args: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in ("Path", "AbsolutePath", "TargetFile", "path", "file"):
        val = eff_args.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val.strip())
    if eff_name == "fb_apply_edits" and isinstance(eff_args.get("edits"), list):
        for item in eff_args["edits"]:
            if isinstance(item, dict):
                p = item.get("path") or item.get("Path")
                if isinstance(p, str) and p.strip():
                    paths.append(p.strip())
    elif eff_name == "fb_read_slices" and isinstance(eff_args.get("requests"), list):
        for item in eff_args["requests"]:
            if isinstance(item, dict):
                p = item.get("path") or item.get("Path")
                if isinstance(p, str) and p.strip():
                    paths.append(p.strip())
    # Deduplicate preserving order
    out: list[str] = []
    seen: set[str] = set()
    for p in paths:
        norm = p.replace("\\", "/").lower()
        if norm not in seen:
            seen.add(norm)
            out.append(p)
    return out


def _render_response_brief(resp: Any) -> tuple[bool, str]:
    if isinstance(resp, dict):
        err = resp.get("error")
        if err:
            return False, " ".join(str(err).split())[:160]
        if resp.get("ok") is False:
            msg = resp.get("output") or resp.get("message") or resp
            return False, " ".join(str(msg).split())[:160]
        txt = resp.get("output") or resp.get("content") or resp.get("result") or ""
        if not isinstance(txt, str):
            txt = json.dumps(resp, ensure_ascii=False)
    else:
        txt = str(resp or "")
    lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
    joined = " | ".join(lines[:3])
    is_err = False
    explicit_ok = False
    explicit_err = False
    for ln in lines:
        if _EXPLICIT_ERR_EXIT_RE.search(ln):
            explicit_err = True
            is_err = True
            break
        if _EXPLICIT_OK_EXIT_RE.search(ln):
            explicit_ok = True
    if not explicit_err and not explicit_ok:
        for ln in lines:
            if _ERROR_LINE_RE.search(ln):
                is_err = True
                break
    # Prefer informative summary/status line if present
    for ln in reversed(lines):
        if _PASS_FAIL_RE.search(ln):
            return (not is_err), ln[:160]
    return (not is_err), joined[:160]


def _extract_cmd_label(eff_name: str, eff_args: dict[str, Any]) -> str:
    if eff_name in {"run_command", "exec_command", "shell_command", "bash", "shell"}:
        cmd = str(eff_args.get("CommandLine") or eff_args.get("command") or eff_args.get("cmd") or "").strip()
        return " ".join(cmd.split())[:160] or eff_name
    intent = str(eff_args.get("intent") or "").strip()
    if intent:
        return f"{eff_name}: {intent[:120]}"
    return eff_name


def _push_unique(items: list[str], value: str, *, limit: int) -> None:
    if not value:
        return
    norm = value.replace("\\", "/").lower()
    items[:] = [x for x in items if x.replace("\\", "/").lower() != norm]
    items.append(value)
    if len(items) > limit:
        del items[: len(items) - limit]


class SessionTruthTracker:
    """Thread-safe passive ground-truth state tracker persisted per session."""

    def __init__(self, path: Path, *, max_sessions: int = 64) -> None:
        self.path = path
        self.max_sessions = max(8, int(max_sessions))
        self._lock = threading.Lock()
        self._sessions: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._dirty = False
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        for k, v in raw.items():
            if isinstance(k, str) and isinstance(v, dict):
                self._sessions[k] = v
        while len(self._sessions) > self.max_sessions:
            self._sessions.popitem(last=False)

    def _save_locked(self) -> None:
        if not self._dirty:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._sessions, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
            self._dirty = False
        except Exception:
            pass

    def observe_request(self, session_key: str, contents: list[Any]) -> dict[str, Any]:
        """Extract deterministic session ground-truth facts from outgoing Gemini contents."""
        if not session_key or not isinstance(contents, list) or not contents:
            return {}
        user_prompts: list[str] = []
        verified_writes: list[str] = []
        writes_since_last_commit: list[str] = []
        has_git_activity = False
        saw_git_commit_ok = False
        read_only_files: list[str] = []
        recent_cmds: list[dict[str, Any]] = []
        active_errors: list[str] = []

        pending_by_id: dict[str, tuple[str, dict[str, Any]]] = {}
        pending_by_name: dict[str, list[tuple[str, dict[str, Any]]]] = {}

        for msg in contents:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "")
            parts = msg.get("parts")
            if not isinstance(parts, list):
                continue

            if role == "user":
                text_chunks: list[str] = []
                for p in parts:
                    if isinstance(p, dict) and isinstance(p.get("text"), str):
                        text_chunks.append(p["text"])
                if text_chunks:
                    cleaned = _clean_user_prompt("\n".join(text_chunks))
                    if cleaned:
                        if not user_prompts or user_prompts[-1] != cleaned:
                            user_prompts.append(cleaned)
                            if len(user_prompts) > 8:
                                del user_prompts[: len(user_prompts) - 8]

            for p in parts:
                if not isinstance(p, dict):
                    continue
                fc = p.get("functionCall")
                if isinstance(fc, dict):
                    raw_name = str(fc.get("name") or "")
                    raw_args = fc.get("args") if isinstance(fc.get("args"), dict) else {}
                    eff_name, eff_args, _ = unwrap_tool_call(raw_name, raw_args)
                    fc_id = fc.get("id")
                    if isinstance(fc_id, str) and fc_id:
                        pending_by_id[fc_id] = (eff_name, eff_args)
                    else:
                        pending_by_name.setdefault(raw_name, []).append((eff_name, eff_args))
                    continue

                fr = p.get("functionResponse")
                if isinstance(fr, dict):
                    fr_name = str(fr.get("name") or "")
                    fr_id = fr.get("id")
                    matched: tuple[str, dict[str, Any]] | None = None
                    if isinstance(fr_id, str) and fr_id in pending_by_id:
                        matched = pending_by_id.pop(fr_id)
                    elif fr_name in pending_by_name and pending_by_name[fr_name]:
                        matched = pending_by_name[fr_name].pop(0)
                    else:
                        eff_name, eff_args, _ = unwrap_tool_call(fr_name, {})
                        matched = (eff_name, eff_args)

                    eff_name, eff_args = matched
                    ok, brief = _render_response_brief(fr.get("response"))
                    paths = _extract_paths(eff_name, eff_args)

                    if eff_name in _EXTRA_WRITE_TOOLS:
                        if ok:
                            for wp in paths:
                                _push_unique(verified_writes, wp, limit=32)
                                _push_unique(writes_since_last_commit, wp, limit=32)
                                norm_wp = wp.replace("\\", "/").lower()
                                read_only_files[:] = [
                                    r for r in read_only_files if r.replace("\\", "/").lower() != norm_wp
                                ]
                            write_pfx = f"{eff_name.lower()}:"
                            active_errors[:] = [
                                e for e in active_errors if not e.lower().startswith(write_pfx)
                            ]
                        elif brief:
                            _push_unique(active_errors, f"{eff_name}: {brief}", limit=4)
                    elif eff_name in _EXTRA_READ_TOOLS:
                        written_norms = {w.replace("\\", "/").lower() for w in verified_writes}
                        for rp in paths:
                            if rp.replace("\\", "/").lower() not in written_norms:
                                _push_unique(read_only_files, rp, limit=24)
                    elif eff_name in _EXTRA_CMD_TOOLS:
                        cmd_lbl = _extract_cmd_label(eff_name, eff_args)
                        if re.search(r"(?:^|[;&|]\s*)git\s+", cmd_lbl, re.IGNORECASE):
                            has_git_activity = True
                            if ok and re.search(r"\bgit\s+commit\b", cmd_lbl, re.IGNORECASE):
                                writes_since_last_commit.clear()
                                saw_git_commit_ok = True
                        recent_cmds.append({"cmd": cmd_lbl, "ok": ok, "brief": brief})
                        if len(recent_cmds) > 8:
                            del recent_cmds[: len(recent_cmds) - 8]
                        if not ok and brief:
                            _push_unique(active_errors, f"{cmd_lbl[:80]} -> {brief}", limit=4)
                        elif ok:
                            # Successful test/command clears prior stale command error of same prefix
                            head_tok = cmd_lbl.split(" ", 1)[0].rstrip(":").lower()
                            is_test_pass = bool(_TEST_CMD_HINT_RE.search(cmd_lbl)) or (
                                "passed" in brief.lower() and "failed" not in brief.lower()
                            )
                            cleaned_errs: list[str] = []
                            for e in active_errors:
                                el = e.lower()
                                if head_tok and el.startswith(head_tok):
                                    continue
                                if is_test_pass and (
                                    el.startswith("fb_apply_edits:")
                                    or "failed" in el
                                    or "pytest" in el
                                ):
                                    continue
                                cleaned_errs.append(e)
                            active_errors[:] = cleaned_errs

        with self._lock:
            prev = self._sessions.get(session_key) or {}
            # Merge monotonically across native checkpoints so earlier verified writes aren't forgotten
            merged_writes = list(prev.get("verified_writes") or [])
            for wp in verified_writes:
                _push_unique(merged_writes, wp, limit=32)
            written_norms = {w.replace("\\", "/").lower() for w in merged_writes}

            merged_reads = [
                r for r in (prev.get("read_only_files") or []) if r.replace("\\", "/").lower() not in written_norms
            ]
            for rp in read_only_files:
                if rp.replace("\\", "/").lower() not in written_norms:
                    _push_unique(merged_reads, rp, limit=24)

            merged_prompts = list(prev.get("user_prompts") or [])
            for up in user_prompts:
                if up not in merged_prompts:
                    merged_prompts.append(up)
            if len(merged_prompts) > 8:
                merged_prompts = merged_prompts[-8:]

            merged_cmds = recent_cmds if recent_cmds else list(prev.get("recent_commands") or [])
            merged_errs = active_errors if recent_cmds else list(prev.get("active_errors") or [])
            merged_has_git = bool(has_git_activity or prev.get("has_git_activity"))
            if saw_git_commit_ok:
                merged_uncommitted = list(writes_since_last_commit)
            else:
                merged_uncommitted = list(prev.get("writes_since_last_commit") or [])
                for wp in writes_since_last_commit:
                    _push_unique(merged_uncommitted, wp, limit=32)

            entry = {
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "messages_seen": len(contents),
                "user_prompts": merged_prompts,
                "verified_writes": merged_writes,
                "writes_since_last_commit": merged_uncommitted,
                "has_git_activity": merged_has_git,
                "read_only_files": merged_reads,
                "recent_commands": merged_cmds,
                "active_errors": merged_errs,
            }
            self._sessions[session_key] = entry
            self._sessions.move_to_end(session_key)
            while len(self._sessions) > self.max_sessions:
                self._sessions.popitem(last=False)
            self._dirty = True
            self._save_locked()
            return dict(entry)

    def render_anchor_block(self, session_key: str, *, max_chars: int = 6000) -> str:
        """Render a compact <frostbyte_verified_ground_truth> block for checkpoint calls."""
        with self._lock:
            entry = self._sessions.get(session_key)
            if not entry and self._sessions:
                # Fallback to most recently active session if key format shifted
                entry = next(reversed(self._sessions.values()))
        if not isinstance(entry, dict):
            return ""
        prompts = entry.get("user_prompts") or []
        writes = entry.get("verified_writes") or []
        reads = entry.get("read_only_files") or []
        cmds = entry.get("recent_commands") or []
        errs = entry.get("active_errors") or []
        if not (prompts or writes or reads or cmds or errs):
            return ""

        lines: list[str] = [
            _GROUND_TRUTH_START,
            "Verified session facts (authoritative; ONLY claim files under VERIFIED_WRITES were edited/created):",
        ]
        if prompts:
            lines.append("RECENT_USER_REQUESTS:")
            for idx, p in enumerate(prompts[-6:], 1):
                lines.append(f"  {idx}. {p}")
        if writes:
            lines.append("VERIFIED_WRITES:")
            for w in writes[-20:]:
                lines.append(f"  - [VERIFIED_WRITTEN] {w}")
        has_git = bool(entry.get("has_git_activity"))
        uncommitted = entry.get("writes_since_last_commit") or []
        if has_git and uncommitted:
            lines.append("WRITES_SINCE_LAST_COMMIT (UNCOMMITTED — do NOT claim working tree is clean):")
            for w in uncommitted[-20:]:
                lines.append(f"  - [UNCOMMITTED] {w}")
        elif not has_git and writes:
            lines.append("GIT_STATUS: no git commands observed in this session (do NOT invent git/commit claims).")
        if reads:
            lines.append("READ_ONLY_INSPECTED (do NOT label as edited unless also in VERIFIED_WRITES):")
            for r in reads[-12:]:
                lines.append(f"  - [READ_ONLY] {r}")
        if cmds:
            lines.append("RECENT_COMMAND_OUTCOMES:")
            for c in cmds[-6:]:
                tag = "CMD_OK" if c.get("ok") else "CMD_ERR"
                brief = f" -> {c['brief']}" if c.get("brief") else ""
                lines.append(f"  - [{tag}] {c.get('cmd', '')}{brief}")
        if errs:
            lines.append("UNRESOLVED_ERRORS:")
            for e in errs[-4:]:
                lines.append(f"  - {e}")
        lines.append(_GROUND_TRUTH_END)

        out = "\n".join(lines)
        if len(out) > max_chars:
            out = out[: max(200, max_chars - len(_GROUND_TRUTH_END) - 18)].rstrip() + "\n...[trimmed]\n" + _GROUND_TRUTH_END
        return out

    def get_summary(self) -> dict[str, Any]:
        with self._lock:
            sessions = list(self._sessions.values())
            total_writes = sum(len(s.get("verified_writes") or []) for s in sessions)
            total_cmds = sum(len(s.get("recent_commands") or []) for s in sessions)
            latest = sessions[-1] if sessions else {}
            return {
                "sessions_tracked": len(sessions),
                "verified_writes_tracked": total_writes,
                "commands_tracked": total_cmds,
                "latest_writes": len(latest.get("verified_writes") or []),
                "latest_prompts": len(latest.get("user_prompts") or []),
            }
